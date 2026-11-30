"""Chart-list and health reads must not copy every stored clinical document.

These tests exercise the signed-in HTTP paths. They fail while ``GET /api/health``
and ``GET /api/encounters`` still select ``intake_text``, ``transcript``, and
``signed_note`` for every encounter in the practice. A count query and a paged
metadata projection make them pass. ``POST /api/encounters/detail`` is the path
that may still read one chart.

``GET /api/ready`` and ``PostgresEncounterStore.healthcheck`` only probe
``SELECT 1 ... LIMIT 1``. They are not this bug and are not asserted here.
"""
from __future__ import annotations

import base64
import json
import os
from pathlib import Path
from uuid import uuid4

import pytest

psycopg = pytest.importorskip("psycopg")
pytest.importorskip("fastapi")
from psycopg.rows import dict_row
from fastapi.testclient import TestClient

from cosmaneura_billing.access_audit import MemoryAccessAuditStore
from cosmaneura_billing.api import create_app
from cosmaneura_billing.coder_feedback import FeedbackStore
from cosmaneura_billing.persistence import (
    PostgresContext,
    PostgresEncounterStore,
    PostgresMembershipStore,
)
from cosmaneura_billing.settings import Settings


TEST_DSN = os.environ.get("COSMANEURA_TEST_DATABASE_URL", "")
pytestmark = pytest.mark.skipif(
    not TEST_DSN,
    reason="COSMANEURA_TEST_DATABASE_URL is not configured",
)

# One list request may materialize at most this many encounter rows, even when
# the caller asks for more and even when the query string is omitted.
MAX_LIST_PAGE = 50
ENCOUNTER_COUNT = MAX_LIST_PAGE + 10
CHART_FIELD_CHARS = 12_000
# Larger than a page of metadata, smaller than one stored chart field.
METADATA_TEXT_BUDGET = 8_000
MARKER = "CHARTBODY-"
PRACTICE_ID = "chart-load-probe"
TENANT_ID = "22222222-2222-4222-8222-222222222222"
PROVIDER_ID = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaa01"
CODER_ID = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaa02"
ADMIN_ID = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaa03"
BILLING_ID = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaa04"
_ROLE_USERS = {
    "Provider": PROVIDER_ID,
    "Coder": CODER_ID,
    "Admin": ADMIN_ID,
    "BillingStaff": BILLING_ID,
}


class FetchTrace:
    def __init__(self) -> None:
        self.statements: list[str] = []
        self.rows: list[dict] = []

    def reset(self) -> None:
        self.statements.clear()
        self.rows.clear()

    def encounter_rows(self, ids: set[str]) -> int:
        matched = 0
        for row in self.rows:
            if any(isinstance(value, str) and value in ids for value in row.values()):
                matched += 1
        return matched

    def marker_fields(self) -> int:
        return sum(
            1
            for row in self.rows
            for value in row.values()
            if isinstance(value, str) and MARKER in value
        )

    def text_chars(self) -> int:
        return sum(
            len(value)
            for row in self.rows
            for value in row.values()
            if isinstance(value, str)
        )


class TracingContext(PostgresContext):
    """Real Postgres connections with the statements and fetched rows recorded."""

    def __init__(self, dsn: str, *, practice_id: str, trace: FetchTrace) -> None:
        super().__init__(dsn, practice_id=practice_id)
        self.trace = trace
        real = self.psycopg

        class _Module:
            Error = real.Error

            @staticmethod
            def connect(*args, **kwargs):
                connection = real.connect(*args, **kwargs)
                original = connection.execute

                def execute(query, params=None, **kw):
                    statement = query if isinstance(query, str) else str(query)
                    trace.statements.append(statement)
                    cursor = (
                        original(query, **kw)
                        if params is None
                        else original(query, params, **kw)
                    )
                    return _RecordingCursor(cursor, trace)

                connection.execute = execute
                return connection

        self.psycopg = _Module()


class _RecordingCursor:
    """Delegates to the real psycopg cursor and records rows the caller fetches.

    psycopg 3.3.9 cursors expose ``fetchall`` as a read-only attribute, so the
    recording has to sit in front of the cursor the store already uses.
    """

    def __init__(self, cursor, trace: FetchTrace) -> None:
        self._cursor = cursor
        self._trace = trace

    def fetchall(self):
        rows = self._cursor.fetchall()
        self._trace.rows.extend(_as_dicts(rows))
        return rows

    def fetchone(self):
        row = self._cursor.fetchone()
        if row is not None:
            self._trace.rows.extend(_as_dicts([row]))
        return row

    def fetchmany(self, size=0):
        rows = self._cursor.fetchmany(size)
        self._trace.rows.extend(_as_dicts(rows))
        return rows

    def __iter__(self):
        for row in self._cursor:
            self._trace.rows.extend(_as_dicts([row]))
            yield row

    def __getattr__(self, name):
        return getattr(self._cursor, name)


def _as_dicts(rows) -> list[dict]:
    converted = []
    for row in rows:
        if isinstance(row, dict):
            converted.append(dict(row))
        elif hasattr(row, "keys"):
            converted.append({key: row[key] for key in row.keys()})
        else:
            converted.append({"_": row})
    return converted


def _principal_header(user_id: str, role: str) -> dict[str, str]:
    payload = {
        "auth_typ": "aad",
        "claims": [
            {"typ": "oid", "val": user_id},
            {"typ": "tid", "val": TENANT_ID},
            {"typ": "roles", "val": role},
        ],
    }
    encoded = base64.b64encode(json.dumps(payload).encode()).decode()
    return {"X-MS-CLIENT-PRINCIPAL": encoded}


def _headers(role: str) -> dict[str, str]:
    return _principal_header(_ROLE_USERS[role], role)


def _relation_exists(connection, name: str) -> bool:
    return connection.execute(
        "SELECT to_regclass(%s) IS NOT NULL AS present",
        (f"public.{name}",),
    ).fetchone()["present"]


def _apply_pilot_schema(connection) -> None:
    if "test" not in (connection.info.dbname or "").lower():
        pytest.fail(
            "COSMANEURA_TEST_DATABASE_URL must name a disposable test database"
        )
    if _relation_exists(connection, "encounters"):
        return
    migrations = Path(__file__).resolve().parents[1] / "migrations"
    # 003 alters chase_items from 002. Apply that pair only when this database
    # has not already been migrated by the rest of the suite.
    if not _relation_exists(connection, "chase_items"):
        connection.execute(
            (migrations / "002_chase_persistence.up.sql").read_text(encoding="utf-8"),
            prepare=False,
        )
    connection.execute(
        (migrations / "003_pilot_persistence.up.sql").read_text(encoding="utf-8"),
        prepare=False,
    )


def _chart(encounter_id: str, field: str) -> str:
    stem = f"{MARKER}{encounter_id}:{field}:"
    return stem + ("x" * (CHART_FIELD_CHARS - len(stem)))


def _seed(connection) -> list[str]:
    connection.execute("DELETE FROM encounters WHERE practice_id = %s", (PRACTICE_ID,))
    connection.execute(
        "DELETE FROM practice_memberships WHERE practice_id = %s",
        (PRACTICE_ID,),
    )
    connection.execute(
        "DELETE FROM users WHERE tenant_id = %s::uuid",
        (TENANT_ID,),
    )
    connection.execute("DELETE FROM practices WHERE practice_id = %s", (PRACTICE_ID,))
    connection.execute(
        """INSERT INTO practices (practice_id, entra_tenant_id, display_name)
           VALUES (%s, %s::uuid, %s)""",
        (PRACTICE_ID, TENANT_ID, "Chart load probe"),
    )
    for role, user_id in _ROLE_USERS.items():
        connection.execute(
            """INSERT INTO users (tenant_id, user_id)
               VALUES (%s::uuid, %s::uuid)""",
            (TENANT_ID, user_id),
        )
        connection.execute(
            """INSERT INTO practice_memberships (
                   practice_id, tenant_id, user_id, roles
               ) VALUES (%s, %s::uuid, %s::uuid, %s)""",
            (PRACTICE_ID, TENANT_ID, user_id, [role]),
        )
    ids = [f"enc-{index:04d}" for index in range(ENCOUNTER_COUNT)]
    for encounter_id in ids:
        connection.execute(
            """INSERT INTO encounters (
                   practice_id, encounter_uid, external_id, patient_age,
                   patient_sex, encounter_type, place_of_service, intake_text,
                   transcript, signed_note, provider_specialty,
                   submitted_em_code, submitted_icd10, source, created_at, updated_at
               ) VALUES (
                   %s, %s::uuid, %s, 42, 'female', 'office_established', '11',
                   %s, %s, %s, 'FM', '99213', ARRAY[]::text[], 'explicit_import',
                   '2026-11-30T12:00:00Z', '2026-11-30T12:00:00Z'
               )""",
            (
                PRACTICE_ID,
                str(uuid4()),
                encounter_id,
                _chart(encounter_id, "intake"),
                _chart(encounter_id, "transcript"),
                _chart(encounter_id, "note"),
            ),
        )
    return ids


def _assert_no_chart_materialized(trace: FetchTrace, ids: list[str], *, max_rows: int) -> None:
    fetched = trace.encounter_rows(set(ids))
    assert trace.marker_fields() == 0, (
        f"fetched {trace.marker_fields()} clinical fields "
        f"({trace.text_chars()} text chars) via {trace.statements!r}"
    )
    assert trace.text_chars() < METADATA_TEXT_BUDGET, (
        f"transferred {trace.text_chars()} text chars via {trace.statements!r}"
    )
    assert fetched <= max_rows, (
        f"fetched {fetched} encounter rows via {trace.statements!r}"
    )


@pytest.fixture(scope="module")
def loaded(tmp_path_factory):
    trace = FetchTrace()
    with psycopg.connect(TEST_DSN, autocommit=True) as admin:
        if "test" not in (admin.info.dbname or "").lower():
            pytest.fail(
                "COSMANEURA_TEST_DATABASE_URL must name a disposable test database"
            )
    with psycopg.connect(TEST_DSN, autocommit=True, row_factory=dict_row) as admin:
        _apply_pilot_schema(admin)
        ids = _seed(admin)
    context = TracingContext(TEST_DSN, practice_id=PRACTICE_ID, trace=trace)
    settings = Settings(
        environment="test",
        auth_mode="container_apps",
        entra_tenant_id=TENANT_ID,
        practice_id=PRACTICE_ID,
        state_store="postgres",
        database_url=TEST_DSN,
        general_requests_per_minute=60,
    )
    feedback = tmp_path_factory.mktemp("chart-load") / "feedback.jsonl"
    app = create_app(
        settings=settings,
        frontend_dist=tmp_path_factory.mktemp("frontend-missing"),
        access_audit_store=MemoryAccessAuditStore(),
        feedback_store=FeedbackStore(feedback),
        encounter_store=PostgresEncounterStore(context),
        membership_store=PostgresMembershipStore(context, tenant_id=TENANT_ID),
    )
    client = TestClient(app)
    try:
        yield {"client": client, "trace": trace, "ids": ids}
    finally:
        with psycopg.connect(TEST_DSN, autocommit=True) as admin:
            admin.execute(
                "DELETE FROM encounters WHERE practice_id = %s", (PRACTICE_ID,),
            )
            admin.execute(
                "DELETE FROM practice_memberships WHERE practice_id = %s",
                (PRACTICE_ID,),
            )
            admin.execute(
                "DELETE FROM users WHERE tenant_id = %s::uuid", (TENANT_ID,),
            )
            admin.execute(
                "DELETE FROM practices WHERE practice_id = %s", (PRACTICE_ID,),
            )


@pytest.fixture()
def world(loaded):
    loaded["trace"].reset()
    return loaded


def test_health_count_does_not_load_chart_documents(world):
    response = world["client"].get("/api/health", headers=_headers("BillingStaff"))

    assert response.status_code == 200
    assert response.json()["encounters"] == ENCOUNTER_COUNT
    assert MARKER not in response.text
    _assert_no_chart_materialized(world["trace"], world["ids"], max_rows=0)


def test_repeated_health_within_general_rate_limit_does_not_load_charts(world):
    # The default general window allows 60 requests per user. Several health
    # checks inside that window must each stay a count, not a full chart copy.
    for _ in range(4):
        world["trace"].reset()
        response = world["client"].get("/api/health", headers=_headers("BillingStaff"))
        assert response.status_code == 200
        assert response.json()["encounters"] == ENCOUNTER_COUNT
        _assert_no_chart_materialized(world["trace"], world["ids"], max_rows=0)


@pytest.mark.parametrize("role", ["Provider", "Coder", "Admin"])
def test_encounter_list_omits_chart_documents_for_workspace_roles(world, role):
    response = world["client"].get("/api/encounters", headers=_headers(role))

    assert response.status_code == 200
    body = response.json()
    assert isinstance(body, list)
    assert MARKER not in response.text
    _assert_no_chart_materialized(
        world["trace"], world["ids"], max_rows=MAX_LIST_PAGE,
    )
    assert 0 < len(body) <= MAX_LIST_PAGE
    assert all(
        "id" in item and "signedNote" not in item and "intake" not in item
        and "transcript" not in item for item in body
    )


def test_encounter_list_caps_an_oversized_limit_and_pages_in_order(world):
    client, trace, ids = world["client"], world["trace"], world["ids"]
    seen: list[str] = []
    offset = 0
    while offset < ENCOUNTER_COUNT:
        trace.reset()
        response = client.get(
            "/api/encounters",
            params={"limit": 10_000, "offset": offset},
            headers=_headers("Provider"),
        )
        assert response.status_code == 200
        page = response.json()
        assert isinstance(page, list) and page
        assert MARKER not in response.text
        _assert_no_chart_materialized(trace, ids, max_rows=MAX_LIST_PAGE)
        assert len(page) <= MAX_LIST_PAGE
        seen.extend(item["id"] for item in page)
        offset += len(page)
        if len(page) < MAX_LIST_PAGE:
            break
    assert seen == ids


def test_billing_staff_list_is_refused_before_any_chart_read(world):
    response = world["client"].get(
        "/api/encounters", headers=_headers("BillingStaff"),
    )

    assert response.status_code == 403
    _assert_no_chart_materialized(world["trace"], world["ids"], max_rows=0)


def test_unauthenticated_health_does_not_read_charts(world):
    response = world["client"].get("/api/health")

    assert response.status_code == 401
    _assert_no_chart_materialized(world["trace"], world["ids"], max_rows=0)


def test_single_encounter_detail_still_reads_only_that_chart(world):
    encounter_id = world["ids"][0]
    response = world["client"].post(
        "/api/encounters/detail",
        json={"encounterId": encounter_id},
        headers=_headers("Provider"),
    )

    assert response.status_code == 200
    body = response.json()
    assert body["signedNote"] == _chart(encounter_id, "note")
    assert body["intake"] == _chart(encounter_id, "intake")
    assert body["transcript"] == _chart(encounter_id, "transcript")
    assert world["trace"].encounter_rows(set(world["ids"])) == 1
    assert world["trace"].marker_fields() == 3
    leaked = [
        other
        for other in world["ids"][1:]
        if any(
            isinstance(value, str) and other in value
            for row in world["trace"].rows
            for value in row.values()
        )
    ]
    assert leaked == []
