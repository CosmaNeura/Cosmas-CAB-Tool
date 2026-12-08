"""Transactional storage for the insurance-data chase.

The chase state machine remains deterministic Python. This module is the
transaction boundary beneath it: API replicas lock one row, apply one domain
transition, and persist the item plus its append-only contact log before the
lock is released.

``Worklist`` remains the zero-setup test/demo implementation. It is rejected in
production so a deployment cannot silently lose its rows on restart or split
them across Container Apps replicas.
"""
from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from contextlib import contextmanager
from typing import Any, Optional, Protocol

from .models import TERMINAL, Attempt, Channel, ChaseItem, ChaseRow, State
from .worklist import (
    BUCKETS, PAGE_LIMIT, ChaseActionConflict, Worklist, WorklistPage,
    page_bounds,
)
from ..settings import Settings


class ChaseStore(Protocol):
    """Storage surface consumed by the API and future scheduler.

    List, count, and metric views are bounded or aggregated by the store; no
    request path loads the practice's whole chase history.
    """

    def upsert(self, item: ChaseItem) -> ChaseItem: ...
    def extend(self, items: Iterable[ChaseItem], **kwargs) -> list[ChaseItem]: ...
    def get(self, chase_id: str) -> Optional[ChaseItem]: ...
    def mutate(
        self, chase_id: str, change: Callable[[ChaseItem], Any], **kwargs,
    ) -> Optional[ChaseItem]: ...
    def counts(self) -> dict[str, Any]: ...
    def worklist_page(self, **filters: Any) -> WorklistPage: ...
    def metrics_summary(self) -> dict[str, Any]: ...
    def healthcheck(self) -> None: ...


_TERMINAL_STATES = sorted(state.value for state in TERMINAL)
_OPEN_STATES = [state.value for state in State if state not in TERMINAL]
# ISO 8601 shapes the chase domain writes. Anything else, including strings
# PostgreSQL would accept such as 'now' or 'today', drops out of the median the
# same way ``metrics._days_between`` drops an unparseable pair.
_ISO_TIMESTAMP = (
    r"^\d{4}-\d{2}-\d{2}"
    r"([T ]\d{2}:\d{2}(:\d{2}(\.\d{1,6})?)?(Z|[+-]\d{2}:\d{2})?)?$"
)


def _timestamp_or_null(column: str) -> str:
    return (
        f"(CASE WHEN {column} ~ '{_ISO_TIMESTAMP}'"
        f" AND pg_input_is_valid({column}, 'timestamptz')"
        f" THEN {column}::timestamptz END)"
    )


class PostgresChaseStore:
    """Practice-scoped chase storage backed by PostgreSQL.

    Connections are intentionally short-lived. A deployment-side pool can be
    added later without changing the transaction semantics; correctness across
    replicas never depends on process memory.
    """

    def __init__(self, dsn: str, *, practice_id: str) -> None:
        if not dsn.strip():
            raise ValueError("Postgres chase storage requires a database URL")
        practice_id = practice_id.strip()
        if not practice_id or len(practice_id) > 128:
            raise ValueError(
                "Postgres chase storage requires COSMANEURA_PRACTICE_ID "
                "(1-128 characters)"
            )
        try:
            import psycopg
            from psycopg.rows import dict_row
            from psycopg.types.json import Jsonb
        except ImportError as exc:  # pragma: no cover - deployment wiring check
            raise RuntimeError(
                "Postgres chase storage requires the 'postgres' package extra"
            ) from exc

        self._dsn = dsn
        self.practice_id = practice_id
        self._connect = psycopg.connect
        self._database_error = psycopg.Error
        self._dict_row = dict_row
        self._jsonb = Jsonb

    def __repr__(self) -> str:
        return f"PostgresChaseStore(practice_id={self.practice_id!r}, dsn='<redacted>')"

    @contextmanager
    def _connection(self, *, read_snapshot: bool = False):
        try:
            with self._connect(
                self._dsn, row_factory=self._dict_row, connect_timeout=3,
            ) as conn:
                if read_snapshot:
                    # Counts and the page must describe the same history.
                    conn.execute(
                        "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"
                    )
                conn.execute(
                    "SELECT set_config('cosmaneura.practice_id', %s, true)",
                    (self.practice_id,),
                )
                yield conn
        except self._database_error as exc:
            from ..persistence import PersistenceUnavailable
            raise PersistenceUnavailable("Postgres chase storage is unavailable") from exc

    # --------------------------------------------------------------- loading #
    def _load_items(self, conn, chase_ids: list[str]) -> list[ChaseItem]:
        """Load the full contact log and payloads for the named chases only."""
        if not chase_ids:
            return []

        with conn.cursor() as cur:
            cur.execute(
                """SELECT chase_id, patient_ref, trigger, detected_at,
                          appointment_at, state, priority, bucket,
                          direct_contract, review_reason, assignee, closed_at
                     FROM chase_items
                    WHERE practice_id = %s AND chase_id = ANY(%s)
                    ORDER BY priority DESC, detected_at, patient_ref
                    LIMIT %s""",
                (self.practice_id, chase_ids, len(chase_ids)),
            )
            rows = cur.fetchall()
            if not rows:
                return []

            ids = [row["chase_id"] for row in rows]
            cur.execute(
                """SELECT chase_id, channel, template_id, attempted_at AS at,
                          actor, outcome, minutes_spent, note
                     FROM chase_attempts
                    WHERE practice_id = %s AND chase_id = ANY(%s)
                    ORDER BY chase_id, attempt_no""",
                (self.practice_id, ids),
            )
            attempts: dict[str, list[dict[str, Any]]] = {}
            for row in cur.fetchall():
                attempts.setdefault(row["chase_id"], []).append(dict(row))

            cur.execute(
                """SELECT chase_id, payload
                     FROM chase_pending_tasks
                    WHERE practice_id = %s AND chase_id = ANY(%s)""",
                (self.practice_id, ids),
            )
            pending = {row["chase_id"]: row["payload"] for row in cur.fetchall()}

            cur.execute(
                """SELECT chase_id, payload
                     FROM chase_resolutions
                    WHERE practice_id = %s AND chase_id = ANY(%s)""",
                (self.practice_id, ids),
            )
            resolutions = {
                row["chase_id"]: row["payload"] for row in cur.fetchall()
            }

        return [ChaseItem.from_dict({
            **dict(row),
            "attempts": attempts.get(row["chase_id"], []),
            "pending_task": pending.get(row["chase_id"]),
            "resolution": resolutions.get(row["chase_id"]),
        }) for row in rows]

    # ----------------------------------------------------------- list views #
    def _counts(
        self, conn, match: str = "", match_params: Iterable[Any] = (),
    ) -> tuple[dict[str, Any], int]:
        """Aggregate header counts, and how many rows ``match`` selects, in SQL."""
        columns = [
            "count(*) FILTER (WHERE state <> ALL(%s)) AS open",
            "count(*) FILTER (WHERE state = ANY(%s)) AS closed",
            "count(*) FILTER (WHERE state <> ALL(%s) AND assignee = '') AS unassigned",
        ]
        params: list[Any] = [_TERMINAL_STATES] * 3
        for index, bucket in enumerate(BUCKETS):
            columns.append(
                f"count(*) FILTER (WHERE state <> ALL(%s) AND bucket = %s) AS bucket_{index}"
            )
            params.extend([_TERMINAL_STATES, bucket])
        for index, state in enumerate(_OPEN_STATES):
            columns.append(f"count(*) FILTER (WHERE state = %s) AS state_{index}")
            params.append(state)
        columns.append(f"count(*) FILTER (WHERE {match or 'false'}) AS matched")
        params.extend(match_params)
        params.append(self.practice_id)
        row = conn.execute(
            f"""SELECT {', '.join(columns)}
                  FROM chase_items
                 WHERE practice_id = %s""",
            params,
        ).fetchone()
        counts = {
            "open": row["open"],
            "by_bucket": {
                bucket: row[f"bucket_{index}"] for index, bucket in enumerate(BUCKETS)
            },
            "by_state": {
                state: row[f"state_{index}"] for index, state in enumerate(_OPEN_STATES)
            },
            "needs_person": row[f"state_{_OPEN_STATES.index(State.NEEDS_REVIEW.value)}"],
            "unassigned": row["unassigned"],
            "closed": row["closed"],
        }
        return counts, row["matched"]

    @staticmethod
    def _page_filter(
        *, bucket: str, assignee: str, needs_person: bool,
    ) -> tuple[str, list[Any]]:
        clauses, params = ["state <> ALL(%s)"], [_TERMINAL_STATES]
        if bucket:
            clauses.append("bucket = %s")
            params.append(bucket)
        if assignee:
            clauses.append("assignee = %s")
            params.append(assignee)
        if needs_person:
            clauses.append("state = %s")
            params.append(State.NEEDS_REVIEW.value)
        return " AND ".join(clauses), params

    def _page(
        self, conn, *, bucket: str = "", assignee: str = "",
        needs_person: bool = False, offset: int = 0, limit: int = PAGE_LIMIT,
    ) -> WorklistPage:
        offset, limit = page_bounds(offset, limit)
        match, match_params = self._page_filter(
            bucket=bucket, assignee=assignee, needs_person=needs_person,
        )
        counts, matched = self._counts(conn, match, match_params)
        # Contact-log totals come from aggregates over this page only; attempt
        # notes and task/resolution payloads are never selected for a list.
        rows = conn.execute(
            f"""SELECT page.chase_id, page.patient_ref, page.trigger,
                       page.detected_at, page.appointment_at, page.state,
                       page.priority, page.bucket, page.direct_contract,
                       page.review_reason, page.assignee, page.closed_at,
                       COALESCE(contact.touches, 0) AS touches,
                       COALESCE(contact.staff_minutes, 0) AS staff_minutes,
                       EXISTS (
                           SELECT 1 FROM chase_pending_tasks AS pending
                            WHERE pending.practice_id = page.practice_id
                              AND pending.chase_id = page.chase_id
                       ) AS has_pending_task
                  FROM (
                        SELECT practice_id, chase_id, patient_ref, trigger,
                               detected_at, appointment_at, state, priority,
                               bucket, direct_contract, review_reason,
                               assignee, closed_at
                          FROM chase_items
                         WHERE practice_id = %s AND {match}
                         ORDER BY priority DESC, detected_at COLLATE "C",
                                  patient_ref COLLATE "C", chase_id COLLATE "C"
                         LIMIT %s OFFSET %s
                       ) AS page
                  LEFT JOIN LATERAL (
                        SELECT count(*) AS touches,
                               sum(attempt.minutes_spent) AS staff_minutes
                          FROM chase_attempts AS attempt
                         WHERE attempt.practice_id = page.practice_id
                           AND attempt.chase_id = page.chase_id
                       ) AS contact ON true
                 ORDER BY page.priority DESC, page.detected_at COLLATE "C",
                          page.patient_ref COLLATE "C", page.chase_id COLLATE "C"
            """,
            [self.practice_id, *match_params, limit, offset],
        ).fetchall()
        return WorklistPage(
            counts=counts, rows=[ChaseRow.from_dict(row) for row in rows],
            offset=offset, limit=limit, matched=matched,
        )

    def counts(self) -> dict[str, Any]:
        with self._connection() as conn:
            return self._counts(conn)[0]

    def worklist_page(self, **filters: Any) -> WorklistPage:
        with self._connection(read_snapshot=True) as conn:
            return self._page(conn, **filters)

    def metrics_summary(self) -> dict[str, Any]:
        """``metrics.summarize`` computed by PostgreSQL aggregates.

        Only one row per statement reaches Python, however long the history.
        """
        with self._connection(read_snapshot=True) as conn:
            # Naive timestamps are UTC, matching ``metrics._days_between``.
            conn.execute("SELECT set_config('TimeZone', 'UTC', true)")
            items = conn.execute(
                """SELECT count(*) AS chases,
                          count(*) FILTER (WHERE state <> ALL(%s)) AS outstanding,
                          count(*) FILTER (WHERE state = %s) AS verified_closed,
                          count(*) FILTER (WHERE state = %s) AS escalated,
                          count(*) FILTER (WHERE state = %s) AS unreachable,
                          count(*) FILTER (WHERE state = %s) AS needs_person
                     FROM chase_items
                    WHERE practice_id = %s""",
                (
                    _TERMINAL_STATES, State.VERIFIED_CLOSED.value,
                    State.ESCALATED.value, State.UNREACHABLE.value,
                    State.NEEDS_REVIEW.value, self.practice_id,
                ),
            ).fetchone()
            if not items["chases"]:
                return {"chases": 0}

            channels = [channel.value for channel in Channel]
            channel_columns = ", ".join(
                f"count(*) FILTER (WHERE channel = %s) AS channel_{index}"
                for index in range(len(channels))
            )
            contact = conn.execute(
                f"""SELECT count(*) AS touches,
                           count(*) FILTER (WHERE actor = 'system') AS system_touches,
                           {channel_columns}
                      FROM chase_attempts
                     WHERE practice_id = %s""",
                (*channels, self.practice_id),
            ).fetchone()
            # float8 round() ties to even, as Python's round() does for
            # ``ChaseItem.staff_minutes``; numeric round() would not.
            minutes = conn.execute(
                """SELECT COALESCE(sum(item_minutes), 0) AS staff_minutes
                     FROM (
                           SELECT round(sum(minutes_spent) * 100) / 100 AS item_minutes
                             FROM chase_attempts
                            WHERE practice_id = %s
                            GROUP BY chase_id
                          ) AS per_item""",
                (self.practice_id,),
            ).fetchone()
            detected = _timestamp_or_null("item.detected_at")
            closed = _timestamp_or_null("item.closed_at")
            medians = conn.execute(
                f"""SELECT percentile_cont(0.5) WITHIN GROUP (ORDER BY days)
                               AS median_days,
                           percentile_cont(0.5) WITHIN GROUP (ORDER BY touches)
                               AS median_touches
                      FROM (
                            SELECT round(
                                       extract(epoch FROM {closed} - {detected})::float8
                                       / 86400 * 100
                                   ) / 100 AS days,
                                   (SELECT count(*) FROM chase_attempts AS attempt
                                     WHERE attempt.practice_id = item.practice_id
                                       AND attempt.chase_id = item.chase_id
                                   ) AS touches
                              FROM chase_items AS item
                             WHERE item.practice_id = %s AND item.state = %s
                           ) AS verified""",
                (self.practice_id, State.VERIFIED_CLOSED.value),
            ).fetchone()

        verified = items["verified_closed"]
        resolved = items["chases"] - items["outstanding"]
        staff_minutes = float(minutes["staff_minutes"])
        touches = contact["touches"]
        return {
            "chases": items["chases"],
            "outstanding": items["outstanding"],
            "verified_closed": verified,
            "escalated": items["escalated"],
            "unreachable": items["unreachable"],
            "completion_rate": round(verified / resolved, 3) if resolved else None,
            "median_days_to_card": (
                round(medians["median_days"], 2)
                if medians["median_days"] is not None else None
            ),
            "median_touches_to_card": (
                round(medians["median_touches"], 2)
                if medians["median_touches"] is not None else None
            ),
            "staff_minutes_total": round(staff_minutes, 2),
            "staff_minutes_per_card": (
                round(staff_minutes / verified, 2) if verified else None
            ),
            "touches_by_channel": {
                channel: contact[f"channel_{index}"]
                for index, channel in enumerate(channels)
                if contact[f"channel_{index}"]
            },
            "automated_touch_share": (
                round(contact["system_touches"] / touches, 3) if touches else None
            ),
            "needs_person": items["needs_person"],
        }

    def healthcheck(self) -> None:
        """Prove the configured database and chase schema are reachable."""
        with self._connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT 1 FROM chase_items LIMIT 1")

    def get(self, chase_id: str) -> Optional[ChaseItem]:
        with self._connection() as conn:
            items = self._load_items(conn, [chase_id])
            return items[0] if items else None

    def audit_resource_id(self, chase_id: str) -> str:
        """Return the random DB identity; never audit the patient-derived ID."""
        with self._connection() as conn:
            row = conn.execute(
                """SELECT chase_uid FROM chase_items
                    WHERE practice_id = %s AND chase_id = %s""",
                (self.practice_id, chase_id),
            ).fetchone()
        return str(row["chase_uid"]) if row else ""

    # --------------------------------------------------------------- writing #
    def _item_values(self, item: ChaseItem) -> tuple[Any, ...]:
        return (
            item.patient_ref,
            item.trigger.value,
            item.detected_at,
            item.appointment_at,
            item.state.value,
            item.priority,
            item.bucket,
            self._jsonb(item.direct_contract),
            item.review_reason,
            item.assignee,
            item.closed_at,
        )

    def _update_item(self, conn, item: ChaseItem) -> None:
        with conn.cursor() as cur:
            cur.execute(
                """UPDATE chase_items
                      SET patient_ref = %s, trigger = %s, detected_at = %s,
                          appointment_at = %s, state = %s, priority = %s,
                          bucket = %s, direct_contract = %s,
                          review_reason = %s, assignee = %s, closed_at = %s,
                          version = version + 1, updated_at = now()
                    WHERE practice_id = %s AND chase_id = %s""",
                (*self._item_values(item), self.practice_id, item.chase_id),
            )
            if cur.rowcount != 1:
                raise RuntimeError("chase row disappeared during a locked update")

    def _sync_related(
        self, conn, item: ChaseItem, *, previous_attempts: list[Attempt],
    ) -> None:
        old = [attempt.to_dict() for attempt in previous_attempts]
        current_prefix = [attempt.to_dict() for attempt in item.attempts[:len(old)]]
        if current_prefix != old or len(item.attempts) < len(old):
            raise ValueError("the chase contact log is append-only")

        with conn.cursor() as cur:
            for index, attempt in enumerate(
                item.attempts[len(old):], start=len(old) + 1,
            ):
                cur.execute(
                    """INSERT INTO chase_attempts (
                           practice_id, chase_id, attempt_no, channel,
                           template_id, attempted_at, actor, outcome,
                           minutes_spent, note
                       ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                    (
                        self.practice_id, item.chase_id, index,
                        attempt.channel.value, attempt.template_id, attempt.at,
                        attempt.actor, attempt.outcome, attempt.minutes_spent,
                        attempt.note,
                    ),
                )

            if item.pending_task is None:
                cur.execute(
                    """DELETE FROM chase_pending_tasks
                        WHERE practice_id = %s AND chase_id = %s""",
                    (self.practice_id, item.chase_id),
                )
            else:
                cur.execute(
                    """INSERT INTO chase_pending_tasks
                           (practice_id, chase_id, payload, updated_at)
                       VALUES (%s, %s, %s, now())
                       ON CONFLICT (practice_id, chase_id) DO UPDATE
                           SET payload = EXCLUDED.payload, updated_at = now()""",
                    (self.practice_id, item.chase_id,
                     self._jsonb(item.pending_task)),
                )

            if item.resolution is None:
                cur.execute(
                    """DELETE FROM chase_resolutions
                        WHERE practice_id = %s AND chase_id = %s""",
                    (self.practice_id, item.chase_id),
                )
            else:
                cur.execute(
                    """INSERT INTO chase_resolutions
                           (practice_id, chase_id, payload, updated_at)
                       VALUES (%s, %s, %s, now())
                       ON CONFLICT (practice_id, chase_id) DO UPDATE
                           SET payload = EXCLUDED.payload, updated_at = now()""",
                    (self.practice_id, item.chase_id,
                     self._jsonb(item.resolution)),
                )

    def _upsert(self, conn, item: ChaseItem) -> ChaseItem:
        """Insert/refresh one item inside a caller-owned transaction."""
        with conn.cursor() as cur:
            cur.execute(
                """SELECT chase_id
                     FROM chase_items
                    WHERE practice_id = %s
                      AND patient_ref = %s AND trigger = %s
                    LIMIT 1
                    FOR UPDATE""",
                (self.practice_id, item.patient_ref, item.trigger.value),
            )
            existing = cur.fetchone()

        if existing is None:
            # A concurrent first detection can win after our SELECT. The
            # unique key makes that safe; retry the locked read on conflict.
            with conn.cursor() as cur:
                cur.execute(
                    """INSERT INTO chase_items (
                           practice_id, chase_id, patient_ref, trigger,
                           detected_at, appointment_at, state, priority,
                           bucket, direct_contract, review_reason, assignee,
                           closed_at
                       ) VALUES (
                           %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                           %s, %s, %s
                       )
                       ON CONFLICT (practice_id, patient_ref, trigger)
                       DO NOTHING
                       RETURNING chase_id""",
                    (
                        self.practice_id, item.chase_id,
                        *self._item_values(item),
                    ),
                )
                inserted = cur.fetchone()
            if inserted is not None:
                self._sync_related(conn, item, previous_attempts=[])
                return item
            with conn.cursor() as cur:
                cur.execute(
                    """SELECT chase_id FROM chase_items
                        WHERE practice_id = %s
                          AND patient_ref = %s AND trigger = %s
                        LIMIT 1
                        FOR UPDATE""",
                    (self.practice_id, item.patient_ref, item.trigger.value),
                )
                existing = cur.fetchone()

        if existing is None:  # defensive: unique conflict must resolve
            raise RuntimeError("could not resolve concurrent chase upsert")
        current = self._load_items(conn, [existing["chase_id"]])[0]
        if current.is_open:
            current.priority = item.priority
            current.appointment_at = item.appointment_at or current.appointment_at
            current.direct_contract = item.direct_contract or current.direct_contract
            self._update_item(conn, current)
        return current

    def _commit_audit(self, conn, event) -> None:
        if event is None:
            return
        if event.practice_id != self.practice_id or event.outcome != "allowed":
            raise ValueError("chase audit completion does not match the mutation")
        # Local import avoids coupling the deterministic chase domain to the
        # HTTP audit types while still sharing one database transaction.
        from ..persistence import PostgresAccessAuditStore
        PostgresAccessAuditStore._insert_completion(conn, event)

    def _claim_action(
        self, conn, *, chase_id: str, action_id: str, payload_hash: str,
    ) -> bool:
        """Return true for a new action and false for an exact replay."""
        row = conn.execute(
            """INSERT INTO chase_action_receipts (
                   practice_id, action_id, chase_id, payload_hash
               ) VALUES (%s, %s::uuid, %s, %s)
               ON CONFLICT (practice_id, action_id) DO NOTHING
               RETURNING action_id""",
            (self.practice_id, action_id, chase_id, payload_hash),
        ).fetchone()
        if row is not None:
            return True
        existing = conn.execute(
            """SELECT chase_id, payload_hash FROM chase_action_receipts
                WHERE practice_id = %s AND action_id = %s::uuid""",
            (self.practice_id, action_id),
        ).fetchone()
        if (
            existing is None
            or existing["chase_id"] != chase_id
            or existing["payload_hash"] != payload_hash
        ):
            raise ChaseActionConflict(
                "action ID conflicts with an existing staff action"
            )
        return False

    def upsert(self, item: ChaseItem) -> ChaseItem:
        """Atomically insert or refresh one patient/problem pair."""
        with self._connection() as conn:
            return self._upsert(conn, item)

    def extend(self, items: Iterable[ChaseItem], *, audit_event=None) -> list[ChaseItem]:
        """Commit one detection batch and its DECIDE audit completion together."""
        with self._connection() as conn:
            rows = [self._upsert(conn, item) for item in items]
            self._commit_audit(conn, audit_event)
            return rows

    def extend_and_snapshot(
        self, items: Iterable[ChaseItem], *, audit_event,
    ) -> dict[str, Any]:
        """Return the committed first worklist page without a post-audit DB read."""
        with self._connection() as conn:
            for item in items:
                self._upsert(conn, item)
            payload = self._page(conn).to_dict()
            self._commit_audit(conn, audit_event)
            return payload

    def mutate(
        self, chase_id: str, change: Callable[[ChaseItem], Any], *,
        audit_event=None, action_id: str | None = None,
        payload_hash: str | None = None,
        transaction_check: Callable[[Any], None] | None = None,
    ) -> Optional[ChaseItem]:
        """Lock, transition, and persist exactly one chase row."""
        with self._connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """SELECT chase_id FROM chase_items
                        WHERE practice_id = %s AND chase_id = %s
                        FOR UPDATE""",
                    (self.practice_id, chase_id),
                )
                if cur.fetchone() is None:
                    return None

            item = self._load_items(conn, [chase_id])[0]
            if action_id:
                if not payload_hash:
                    raise ValueError("an idempotent action requires a payload hash")
                if not self._claim_action(
                    conn, chase_id=chase_id, action_id=action_id,
                    payload_hash=payload_hash,
                ):
                    self._commit_audit(conn, audit_event)
                    return item
            if transaction_check is not None:
                transaction_check(conn)
            previous_attempts = list(item.attempts)
            change(item)
            self._update_item(conn, item)
            self._sync_related(conn, item, previous_attempts=previous_attempts)
            self._commit_audit(conn, audit_event)
            return item


def chase_store_from_settings(settings: Settings) -> ChaseStore:
    """Build a chase store from one validated application configuration."""
    if settings.chase_store == "memory":
        if settings.environment == "production":
            raise RuntimeError(
                "in-memory chase storage is forbidden in production; configure "
                "COSMANEURA_CHASE_STORE=postgres and DATABASE_URL"
            )
        return Worklist()
    return PostgresChaseStore(settings.chase_dsn, practice_id=settings.practice_id)


def chase_store_from_env(
    environ: Mapping[str, str] | None = None,
) -> ChaseStore:
    """Compatibility wrapper for CLI callers and focused configuration tests."""
    return chase_store_from_settings(Settings.from_env(environ))


__all__ = [
    "ChaseActionConflict", "ChaseStore", "PostgresChaseStore", "chase_store_from_env",
    "chase_store_from_settings",
]
