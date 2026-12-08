"""Preference rebuild must not materialize coder-review note text.

Opening a coder review, and every other billing route that resolves learned
preferences, rebuilds those preferences from saved feedback. The counts use
only the coder, code, action, and reason. These tests fail while that rebuild
still reads decision notes or overall notes, or still pulls one Python record
per stored decision.

A passing implementation returns the same full-history counts from an
aggregate that does not include note text, including after a new review
changes the feedback revision and invalidates the cache.

Not covered here, because they are not the preference view: the admin
``GET /api/feedback/summary`` read, file-store append/replay (the payload
hash includes the note), and the header-generation worker. The worker calls
``BillingOrchestrator.process``, which the billing and coder-view requests
below already run.
"""
from __future__ import annotations

import builtins
import hashlib
import os
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from uuid import uuid4

import pytest

from cosmaneura_billing.coder_feedback import (
    Action,
    CodeDecision,
    EncounterFeedback,
    FeedbackStore,
    Reason,
)
from cosmaneura_billing.preferences import PreferenceStore
from cosmaneura_billing.settings import Settings


SENTINEL = "preference-note-sentinel"
NOTE = (SENTINEL + "-") + ("n" * (4000 - len(SENTINEL) - 1))
STORED_DECISIONS_PER_REVIEW = 3
HISTORY_REVIEWS = 6


@dataclass
class LoadTrace:
    sentinel_hits: int = 0
    decision_rows: int = 0
    queries: list[str] = field(default_factory=list)
    _seen: set[str] = field(default_factory=set)

    def mark(self) -> tuple[int, int]:
        return (self.sentinel_hits, self.decision_rows)

    def add_text(self, data: str) -> None:
        digest = hashlib.sha256(data.encode("utf-8")).hexdigest()
        if digest in self._seen:
            return
        self._seen.add(digest)
        self.sentinel_hits += data.count(SENTINEL)
        for line in data.splitlines():
            line = line.strip()
            if not line.startswith("{"):
                continue
            self._add_value(_loads(line))

    def add_rows(self, rows) -> None:
        for row in rows:
            self._add_value(row)

    def _add_value(self, value) -> None:
        if isinstance(value, dict):
            if "action" in value and (
                "kind" in value or "engine_code" in value or "engineCode" in value
            ):
                self.decision_rows += 1
            for item in value.values():
                self._add_value(item)
        elif isinstance(value, (list, tuple)):
            for item in value:
                self._add_value(item)
        elif isinstance(value, str):
            self.sentinel_hits += value.count(SENTINEL)
        elif isinstance(value, (bytes, bytearray)):
            self.sentinel_hits += bytes(value).count(SENTINEL.encode("utf-8"))


def _loads(line: str):
    import json
    try:
        return json.loads(line)
    except ValueError:
        return None


def _same_file(candidate, expected: Path) -> bool:
    try:
        return Path(candidate).resolve() == expected.resolve()
    except (OSError, TypeError, ValueError):
        return False


@contextmanager
def trace_feedback_file(path: Path):
    """Count note text and decision records read from the feedback log."""
    trace = LoadTrace()
    expected = Path(path)
    real_read_text = Path.read_text
    real_read_bytes = Path.read_bytes
    real_open = builtins.open

    def read_text(self, *args, **kwargs):
        data = real_read_text(self, *args, **kwargs)
        if _same_file(self, expected):
            trace.add_text(data)
        return data

    def read_bytes(self, *args, **kwargs):
        data = real_read_bytes(self, *args, **kwargs)
        if _same_file(self, expected):
            trace.add_text(data.decode("utf-8", "replace"))
        return data

    def traced_open(file, *args, **kwargs):
        handle = real_open(file, *args, **kwargs)
        if not _same_file(file, expected):
            return handle
        return _TracingFile(handle, trace)

    Path.read_text = read_text
    Path.read_bytes = read_bytes
    builtins.open = traced_open
    try:
        yield trace
    finally:
        Path.read_text = real_read_text
        Path.read_bytes = real_read_bytes
        builtins.open = real_open


class _TracingFile:
    def __init__(self, handle, trace: LoadTrace):
        self._handle = handle
        self._trace = trace
        self._chunks: list[str] = []

    def read(self, *args, **kwargs):
        data = self._handle.read(*args, **kwargs)
        if isinstance(data, str):
            self._chunks.append(data)
        elif isinstance(data, (bytes, bytearray)):
            self._chunks.append(bytes(data).decode("utf-8", "replace"))
        return data

    def __iter__(self):
        for line in self._handle:
            text = line.decode("utf-8", "replace") if isinstance(line, bytes) else line
            self._chunks.append(text)
            yield line

    def __enter__(self):
        self._handle.__enter__()
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return self._handle.__exit__(exc_type, exc, tb)

    def close(self):
        if self._chunks:
            self._trace.add_text("".join(self._chunks))
            self._chunks.clear()
        return self._handle.close()

    def __getattr__(self, name):
        return getattr(self._handle, name)


@contextmanager
def trace_postgres(context):
    """Count note text and decision records returned to preference resolution."""
    trace = LoadTrace()
    original = context.connection

    @contextmanager
    def wrapped():
        with original() as conn:
            real_execute = conn.execute

            def execute(query, params=None, *, prepare=None, binary=False):
                cursor = real_execute(
                    query, params, prepare=prepare, binary=binary,
                )
                text = query if isinstance(query, str) else str(query)
                trace.queries.append(text)
                return _TracingCursor(cursor, trace)

            conn.execute = execute
            yield conn

    context.connection = wrapped
    try:
        yield trace
    finally:
        context.connection = original


class _TracingCursor:
    def __init__(self, cursor, trace: LoadTrace):
        self._cursor = cursor
        self._trace = trace

    def fetchall(self):
        rows = self._cursor.fetchall()
        self._trace.add_rows(rows)
        return rows

    def fetchone(self):
        row = self._cursor.fetchone()
        if row is not None:
            self._trace.add_rows([row])
        return row

    def fetchmany(self, size=0):
        rows = self._cursor.fetchmany(size)
        self._trace.add_rows(rows)
        return rows

    def __iter__(self):
        return iter(self.fetchall())

    def __enter__(self):
        enter = getattr(self._cursor, "__enter__", None)
        if enter is not None:
            enter()
        return self

    def __exit__(self, exc_type, exc, tb):
        exit_ = getattr(self._cursor, "__exit__", None)
        if exit_ is not None:
            return exit_(exc_type, exc, tb)
        return None

    def __getattr__(self, name):
        return getattr(self._cursor, name)


def _feedback(coder_id: str, tenant_id: str, encounter_id: str) -> EncounterFeedback:
    return EncounterFeedback(
        encounter_id=encounter_id,
        coder_id=coder_id,
        coder_tenant_id=tenant_id,
        engine_version="preference-load-test",
        submitted_em="99213",
        engine_em="99214",
        final_em="99213",
        decisions=[
            CodeDecision(
                "ICD10", "K59.00", Action.REJECT, None,
                Reason.DX_NOT_SUPPORTED, NOTE,
            ),
            CodeDecision(
                "ICD10", "R51.9", Action.MODIFY, "R51.0",
                Reason.DX_LOW_SPECIFICITY, NOTE,
            ),
            CodeDecision(
                "EM", "99214", Action.MODIFY, "99213",
                Reason.EM_SUPPORTS_LOWER, NOTE,
            ),
        ],
        overall_note=NOTE,
        encounter_version=1,
        review_id=str(uuid4()),
    )


def _settings(path: Path) -> Settings:
    settings = Settings(environment="test", feedback_path=str(path), cpt_auto_fetch=False)
    assert settings.preferences_enabled is True
    return settings


def _assert_bounded(trace: LoadTrace, stored_decisions: int, mark: tuple[int, int]) -> None:
    hits = trace.sentinel_hits - mark[0]
    rows = trace.decision_rows - mark[1]
    assert hits == 0 and rows < stored_decisions, (
        "preference resolution materialized historical feedback "
        f"note_hits={hits} decision_rows={rows} "
        f"stored_decisions={stored_decisions} queries={len(trace.queries)}"
    )


def _assert_learned(prefs, reviews: int, coder_id: str) -> None:
    assert prefs.suppress["K5900"].count == reviews
    assert prefs.suppress["K5900"].scope == "you"
    assert prefs.refine["R519"].count == reviews
    assert prefs.refine["R519"].to_code == "R51.0"
    assert any(
        f"re-leveled E/M lower {reviews}x" in note for note in prefs.em_notes
    )
    assert SENTINEL not in repr(prefs)
    assert coder_id


def _seed_file(path: Path, coder_id: str, reviews: int = HISTORY_REVIEWS) -> FeedbackStore:
    store = FeedbackStore(path)
    for _ in range(reviews):
        assert store.append(_feedback(coder_id, str(uuid4()), "ENC-PREF-LOAD"))
    return store


def test_file_preference_resolution_omits_notes_after_each_new_review(tmp_path):
    coder_id = "coder-preference-load"
    path = tmp_path / "feedback.jsonl"
    store = _seed_file(path, coder_id)
    prefs = PreferenceStore(
        settings=_settings(path), feedback_store=store, min_count=3, global_min_users=3,
    )
    stored = HISTORY_REVIEWS * STORED_DECISIONS_PER_REVIEW

    with trace_feedback_file(path) as first_trace:
        first_mark = first_trace.mark()
        resolved = prefs.for_user(coder_id)
    _assert_learned(resolved, HISTORY_REVIEWS, coder_id)

    assert store.append(_feedback(coder_id, str(uuid4()), "ENC-PREF-LOAD"))
    with trace_feedback_file(path) as second_trace:
        second_mark = second_trace.mark()
        reloaded = prefs.for_user(coder_id)
    _assert_learned(reloaded, HISTORY_REVIEWS + 1, coder_id)
    _assert_bounded(second_trace, stored + STORED_DECISIONS_PER_REVIEW, second_mark)
    _assert_bounded(first_trace, stored, first_mark)


def test_uninjected_preference_store_omits_notes(tmp_path):
    coder_id = "coder-preference-fallback"
    path = tmp_path / "feedback.jsonl"
    _seed_file(path, coder_id)
    prefs = PreferenceStore(
        path, settings=_settings(path), min_count=3, global_min_users=3,
    )
    assert prefs._feedback_store is None

    with trace_feedback_file(path) as trace:
        mark = trace.mark()
        resolved = prefs.for_user(coder_id)
    _assert_learned(resolved, HISTORY_REVIEWS, coder_id)
    _assert_bounded(trace, HISTORY_REVIEWS * STORED_DECISIONS_PER_REVIEW, mark)


def _postgres_dsn() -> str:
    dsn = os.environ.get("COSMANEURA_TEST_DATABASE_URL", "")
    if not dsn or "test" not in dsn.lower():
        pytest.skip("COSMANEURA_TEST_DATABASE_URL is not configured")
    pytest.importorskip("psycopg")
    return dsn


def _ensure_preference_schema(dsn: str) -> None:
    import psycopg

    migrations = Path(__file__).resolve().parents[1] / "migrations"
    with psycopg.connect(dsn, autocommit=True) as conn:
        if "test" not in (conn.info.dbname or "").lower():
            pytest.fail("COSMANEURA_TEST_DATABASE_URL must name a disposable test database")
        exists = conn.execute(
            "SELECT to_regclass('public.coder_feedback')",
        ).fetchone()[0]
        if exists is not None:
            return
        for name in ("002_chase_persistence.up.sql", "003_pilot_persistence.up.sql"):
            conn.execute((migrations / name).read_text(encoding="utf-8"), prepare=False)


def _provision(dsn: str, practice_id: str, tenant_id: str, coder_id: str) -> None:
    import psycopg

    with psycopg.connect(dsn) as conn:
        conn.execute(
            "SELECT set_config('cosmaneura.practice_id', %s, true)", (practice_id,),
        )
        conn.execute(
            """INSERT INTO practices (practice_id, entra_tenant_id, display_name)
               VALUES (%s, %s::uuid, %s)""",
            (practice_id, tenant_id, "Synthetic preference load"),
        )
        conn.execute(
            """INSERT INTO users (tenant_id, user_id) VALUES (%s::uuid, %s::uuid)""",
            (tenant_id, coder_id),
        )
        conn.execute(
            """INSERT INTO practice_memberships (practice_id, tenant_id, user_id, roles)
               VALUES (%s, %s::uuid, %s::uuid, %s)""",
            (practice_id, tenant_id, coder_id, ["Coder"]),
        )


def _cleanup(dsn: str, practice_id: str, tenant_id: str) -> None:
    import psycopg

    assert practice_id.startswith("pref-load-")
    with psycopg.connect(dsn) as conn:
        conn.execute(
            "SELECT set_config('cosmaneura.practice_id', %s, true)", (practice_id,),
        )
        for statement in (
            "DELETE FROM coder_feedback_decisions WHERE practice_id = %s",
            "DELETE FROM coder_feedback WHERE practice_id = %s",
            "DELETE FROM encounters WHERE practice_id = %s",
            "DELETE FROM practice_memberships WHERE practice_id = %s",
            "DELETE FROM practices WHERE practice_id = %s",
        ):
            conn.execute(statement, (practice_id,))
        conn.execute(
            "DELETE FROM users WHERE tenant_id = %s::uuid", (tenant_id,),
        )


def _seed_postgres(store, coder_id: str, tenant_id: str, encounter_id: str, reviews: int):
    from cosmaneura_billing.persistence import PostgresEncounterStore
    from cosmaneura_billing.schemas import VisitBundle

    PostgresEncounterStore(store.context).upsert(
        VisitBundle(
            encounter_id=encounter_id,
            patient_age=44,
            patient_sex="female",
            encounter_type="office_established",
            place_of_service="11",
            intake_text="Synthetic intake only.",
            transcript="Synthetic transcript only.",
            signed_note="Synthetic preference-load encounter.",
            provider_specialty="Family Medicine",
            submitted_em_code="99213",
        ),
        source="synthetic",
    )
    for _ in range(reviews):
        assert store.append(_feedback(coder_id, tenant_id, encounter_id))


def test_postgres_preference_resolution_omits_notes_after_each_new_review(tmp_path):
    from cosmaneura_billing.persistence import PostgresContext, PostgresFeedbackStore

    dsn = _postgres_dsn()
    _ensure_preference_schema(dsn)
    suffix = uuid4().hex
    practice_id = f"pref-load-{suffix}"
    tenant_id = str(uuid4())
    coder_id = str(uuid4())
    encounter_id = f"SYNTHETIC-{suffix}"
    _provision(dsn, practice_id, tenant_id, coder_id)
    try:
        store = PostgresFeedbackStore(PostgresContext(dsn, practice_id=practice_id))
        _seed_postgres(store, coder_id, tenant_id, encounter_id, HISTORY_REVIEWS)
        prefs = PreferenceStore(
            settings=_settings(tmp_path / "unused.jsonl"),
            feedback_store=store,
            min_count=3,
            global_min_users=3,
        )
        stored = HISTORY_REVIEWS * STORED_DECISIONS_PER_REVIEW
        with trace_postgres(store.context) as first_trace:
            first_mark = first_trace.mark()
            resolved = prefs.for_user(coder_id)
        _assert_learned(resolved, HISTORY_REVIEWS, coder_id)

        assert store.append(_feedback(coder_id, tenant_id, encounter_id))
        with trace_postgres(store.context) as second_trace:
            second_mark = second_trace.mark()
            reloaded = prefs.for_user(coder_id)
        _assert_learned(reloaded, HISTORY_REVIEWS + 1, coder_id)
        _assert_bounded(
            second_trace, stored + STORED_DECISIONS_PER_REVIEW, second_mark,
        )
        _assert_bounded(first_trace, stored, first_mark)
    finally:
        _cleanup(dsn, practice_id, tenant_id)


def test_coder_and_provider_reviews_do_not_load_feedback_notes(tmp_path, monkeypatch):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from cosmaneura_billing import api
    from test_api import _accepted_feedback_payload, _principal_header
    from test_api import SMITH_ID, TENANT_ID, JONES_ID

    path = tmp_path / "feedback.jsonl"
    settings = Settings(
        environment="test",
        auth_mode="container_apps",
        entra_tenant_id=TENANT_ID,
        practice_id="pref-load-practice",
        feedback_path=str(path),
        cpt_auto_fetch=False,
    )
    assert settings.preferences_enabled is True
    calls = {"n": 0}
    real_for_user = PreferenceStore.for_user

    def counting_for_user(self, user_id):
        calls["n"] += 1
        return real_for_user(self, user_id)

    monkeypatch.setattr(PreferenceStore, "for_user", counting_for_user)
    coder = _principal_header(SMITH_ID, "Coder")
    provider = _principal_header(JONES_ID, "Provider")

    with TestClient(api.create_app(
        settings=settings, frontend_dist=tmp_path / "missing-frontend",
    )) as client:
        issued = client.post(
            "/api/encounters/coder-view",
            json={"encounterId": "ENC-100237"},
            headers=coder,
        )
        assert issued.status_code == 200, issued.text
        view = issued.json()
        reject = {
            "kind": "ICD10", "engine_code": "K59.00", "action": "reject",
            "final_code": None, "reason_code": "dx_not_supported_by_doc",
            "note": NOTE,
        }
        decisions = [
            reject if decision["engine_code"] == "K59.00" else decision
            for decision in _accepted_feedback_payload(view, review_id=str(uuid4()))["decisions"]
        ]
        assert any(decision["engine_code"] == "K59.00" for decision in decisions)
        per_review = len(decisions)

        def submit() -> None:
            payload = _accepted_feedback_payload(view, review_id=str(uuid4()))
            payload["decisions"] = decisions
            payload["overall_note"] = NOTE
            response = client.post("/api/feedback", json=payload, headers=coder)
            assert response.status_code == 200, response.text
            assert response.json()["replayed"] is False

        for _ in range(4):
            submit()

        windows = []

        def exercise(method_path: str, headers, body: dict, reviews: int):
            before = calls["n"]
            with trace_feedback_file(path) as trace:
                mark = trace.mark()
                response = client.post(method_path, json=body, headers=headers)
            assert response.status_code == 200, response.text
            assert calls["n"] > before
            windows.append((method_path, trace, mark, reviews * per_review))
            return response

        coder_view = exercise(
            "/api/encounters/coder-view", coder, {"encounterId": "ENC-100237"}, 4,
        )
        withheld = next(row for row in coder_view.json()["withheld"] if row["code"] == "K59.00")
        assert "declined K59.00 4x" in withheld["history"]
        assert SENTINEL not in coder_view.text

        submit()
        billing = exercise(
            "/api/encounters/billing", coder, {"encounterId": "ENC-100237"}, 5,
        )
        assert any(
            entry["action"] == "HOLD" and "declined K59.00 5x" in entry["detail"]
            for entry in billing.json()["audit"]
        )

        submit()
        tab = exercise(
            "/api/encounters/billing-tab",
            provider,
            {"encounterId": "ENC-100237", "generatedAt": "2026-08-01T00:00:00Z"},
            6,
        )
        assert tab.json()["visit_id"] == "ENC-100237"

        submit()
        adhoc = exercise(
            "/api/billing",
            provider,
            {
                "encounterId": "ADHOC-PREF",
                "intake": "Synthetic intake.",
                "transcript": "Synthetic transcript.",
                "signedNote": "Synthetic signed note for preference reload.",
                "encounterType": "office_established",
                "placeOfService": "11",
                "patientAge": 40,
                "patientSex": "female",
            },
            7,
        )
        assert adhoc.json()["encounterId"] == "ADHOC-PREF"

        submit()
        final = exercise(
            "/api/encounters/coder-view", coder, {"encounterId": "ENC-100237"}, 8,
        )
        withheld = next(row for row in final.json()["withheld"] if row["code"] == "K59.00")
        assert "declined K59.00 8x" in withheld["history"]
        failures = []
        for path_hit, trace, mark, stored in windows:
            hits = trace.sentinel_hits - mark[0]
            rows = trace.decision_rows - mark[1]
            if hits != 0 or rows >= stored:
                failures.append(
                    f"{path_hit} note_hits={hits} decision_rows={rows} stored={stored}"
                )
        assert not failures, "; ".join(failures)


def test_postgres_coder_view_omits_notes(tmp_path):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from cosmaneura_billing import api
    from cosmaneura_billing.persistence import PostgresContext, PostgresFeedbackStore
    from test_api import SMITH_ID, TENANT_ID, _principal_header

    dsn = _postgres_dsn()
    _ensure_preference_schema(dsn)
    suffix = uuid4().hex
    practice_id = f"pref-load-{suffix}"
    _provision(dsn, practice_id, TENANT_ID, SMITH_ID)
    try:
        store = PostgresFeedbackStore(PostgresContext(dsn, practice_id=practice_id))
        _seed_postgres(store, SMITH_ID, TENANT_ID, f"SYNTHETIC-{suffix}", 4)
        settings = Settings(
            environment="test",
            auth_mode="container_apps",
            entra_tenant_id=TENANT_ID,
            practice_id=practice_id,
            feedback_path=str(tmp_path / "unused.jsonl"),
            cpt_auto_fetch=False,
        )
        assert settings.preferences_enabled is True
        with TestClient(api.create_app(
            settings=settings,
            feedback_store=store,
            frontend_dist=tmp_path / "missing-frontend",
        )) as client:
            with trace_postgres(store.context) as trace:
                mark = trace.mark()
                response = client.post(
                    "/api/encounters/coder-view",
                    json={"encounterId": "ENC-100237"},
                    headers=_principal_header(SMITH_ID, "Coder"),
                )
            assert response.status_code == 200, response.text
            withheld = next(
                row for row in response.json()["withheld"] if row["code"] == "K59.00"
            )
            assert "declined K59.00 4x" in withheld["history"]
            assert SENTINEL not in response.text
            _assert_bounded(trace, 4 * STORED_DECISIONS_PER_REVIEW, mark)
    finally:
        _cleanup(dsn, practice_id, TENANT_ID)
