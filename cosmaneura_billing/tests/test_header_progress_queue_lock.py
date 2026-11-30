"""Queue header progress must not write-lock charts or reread clinical notes.

GET /api/encounters, with billing headers enabled, asks PostgresBillingHeaderStore.progress
for every chart. That read currently runs inside the same transaction as
SELECT ... FROM encounters ... FOR UPDATE, so a header save or signoff on the
chart waits until the progress transaction commits.

These tests describe the repaired behavior. They fail while that lock is held.
Coder and Admin reach the same list handler through _require_view(..., "provider");
the lock is taken in the store, so one Provider refresh is enough to observe it.

Left untested, on purpose: MemoryBillingHeaderStore (not the PostgreSQL attack),
and single-chart reads that still take the encounter lock for one record
(latest, create/generation_replay, diagnosis catalog, header generation).
The encounter list's unlocked all() load is not this write-lock defect.
"""
from __future__ import annotations

import base64
import json
import os
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import replace
from pathlib import Path
from queue import Empty, Queue
from threading import Thread
from uuid import uuid4

import pytest

psycopg = pytest.importorskip("psycopg")
from fastapi.testclient import TestClient

from cosmaneura_billing import billing_header as header
from cosmaneura_billing.access_audit import AccessAuditEvent
from cosmaneura_billing.api import create_app
from cosmaneura_billing.billing_header_store import PostgresBillingHeaderStore
from cosmaneura_billing.persistence import (
    PersistenceUnavailable,
    PostgresAccessAuditStore,
    PostgresContext,
    PostgresEncounterStore,
    PostgresFeedbackStore,
)
from cosmaneura_billing.schemas import VisitBundle
from cosmaneura_billing.settings import Settings
from test_billing_header import NOW, generated
from test_billing_header_signoff import options

DSN = os.environ.get("COSMANEURA_TEST_DATABASE_URL", "")
pytestmark = pytest.mark.skipif(
    not DSN, reason="COSMANEURA_TEST_DATABASE_URL is not configured",
)

# Distinct from the eight-character evidence snippet stored on a header.
_NOTE = "SIGNED-PROGRESS-LOCK-NOTE-7f3c9a"
_TRANSCRIPT = "TRANSCRIPT-PROGRESS-LOCK-NOTE-7f3c9a"
_INTAKE = "INTAKE-PROGRESS-LOCK-NOTE-7f3c9a"
_MARKERS = (_NOTE, _TRANSCRIPT, _INTAKE)
_LOCK_CLAUSES = ("for update", "for no key update", "for share", "for key share")
_NOTE_COLUMNS = ("signed_note", "transcript", "intake_text")

_in_header_progress: ContextVar[bool] = ContextVar("header_progress_lock_probe", default=False)
_current_chart: ContextVar[str] = ContextVar("header_progress_chart", default="")


def _relation_exists(conn, name: str) -> bool:
    return conn.execute("SELECT to_regclass(%s)", (f"public.{name}",)).fetchone()[0] is not None


@pytest.fixture(scope="session", autouse=True)
def _header_schema():
    if not DSN:
        yield
        return
    migrations = Path(__file__).resolve().parents[1] / "migrations"
    with psycopg.connect(DSN, autocommit=True) as conn:
        if "test" not in (conn.info.dbname or "").lower():
            pytest.fail("COSMANEURA_TEST_DATABASE_URL must name a disposable test database")
        # Header progress, save, and signoff need these relations. Later
        # migrations are already present when another test applied them; do
        # not replay an applied file, because these scripts are not idempotent.
        for table, filename in (
            ("chase_items", "002_chase_persistence.up.sql"),
            ("encounters", "003_pilot_persistence.up.sql"),
            ("billing_headers", "011_billing_headers.up.sql"),
            ("billing_header_signoffs", "013_billing_header_signoffs.up.sql"),
        ):
            if not _relation_exists(conn, table):
                conn.execute((migrations / filename).read_text(encoding="utf-8"), prepare=False)
        if not _relation_exists(conn, "billing_header_signoffs"):
            pytest.fail("billing header schema did not apply")
    yield


def _auth(user: str, tenant: str, role: str) -> dict[str, str]:
    payload = {"auth_typ": "aad", "claims": [
        {"typ": "oid", "val": user},
        {"typ": "tid", "val": tenant},
        {"typ": "roles", "val": role},
    ]}
    return {"X-MS-CLIENT-PRINCIPAL": base64.b64encode(json.dumps(payload).encode()).decode()}


def _contains_marker(value) -> bool:
    if isinstance(value, str):
        return any(marker in value for marker in _MARKERS)
    if isinstance(value, dict):
        return any(_contains_marker(item) for item in value.values())
    if isinstance(value, (list, tuple)):
        return any(_contains_marker(item) for item in value)
    return False


class _RecordingCursor:
    def __init__(self, cursor, owner):
        self._cursor = cursor
        self._owner = owner

    def fetchone(self):
        row = self._cursor.fetchone()
        self._owner.observe(row)
        return row

    def fetchall(self):
        rows = self._cursor.fetchall()
        for row in rows:
            self._owner.observe(row)
        return rows

    def __iter__(self):
        for row in self._cursor:
            self._owner.observe(row)
            yield row

    def __getattr__(self, name):
        return getattr(self._cursor, name)


class _RecordingConnection:
    """Records progress SQL and whether a fetched value carried the clinical note."""

    def __init__(self, connection):
        self._connection = connection
        self.statements: list[str] = []
        self.saw_note = False

    def execute(self, query, params=None, **kwargs):
        self.statements.append(query if isinstance(query, str) else str(query))
        if params is None:
            cursor = self._connection.execute(query, **kwargs)
        else:
            cursor = self._connection.execute(query, params, **kwargs)
        return _RecordingCursor(cursor, self)

    def observe(self, row) -> None:
        if row is not None and _contains_marker(row):
            self.saw_note = True

    def __getattr__(self, name):
        return getattr(self._connection, name)


def _install_progress_gate(store, windows: Queue, releases: Queue):
    original = store.context.connection

    @contextmanager
    def gated():
        with original() as conn:
            if not _in_header_progress.get():
                conn.execute("SELECT set_config('lock_timeout', '250ms', true)")
                yield conn
                return
            recorder = _RecordingConnection(conn)
            try:
                yield recorder
            finally:
                # The transaction is still open. Commit happens when original() exits.
                windows.put({
                    "chart": _current_chart.get(),
                    "sql": list(recorder.statements),
                    "saw_note": recorder.saw_note,
                })
                try:
                    releases.get(timeout=20)
                except Empty:
                    raise RuntimeError("header-progress lock probe was not released") from None

    store.context.connection = gated


def _row_is_write_locked(practice: str, external_id: str) -> bool:
    with psycopg.connect(DSN) as conn:
        try:
            conn.execute("SELECT set_config('cosmaneura.practice_id', %s, true)", (practice,))
            conn.execute(
                "SELECT 1 FROM encounters WHERE practice_id=%s AND external_id=%s FOR UPDATE NOWAIT",
                (practice, external_id),
            )
        except psycopg.errors.LockNotAvailable:
            conn.rollback()
            return True
    return False


def _lock_timeout(exc: BaseException) -> bool:
    seen: list[BaseException] = []
    current: BaseException | None = exc
    while current is not None and current not in seen:
        seen.append(current)
        if isinstance(current, psycopg.errors.LockNotAvailable):
            return True
        current = current.__cause__ or current.__context__
    return False


def _sql_problem(statements: list[str]) -> str | None:
    compact = " ".join(" ".join(statements).split()).casefold()
    if any(clause in compact for clause in _LOCK_CLAUSES):
        return "progress SQL takes a row lock"
    if "select *" in compact.replace(" ", "") or any(column in compact for column in _NOTE_COLUMNS):
        return "progress SQL reads the clinical note"
    return None


def _completion(context, stored, actor, action: str) -> AccessAuditEvent:
    event = AccessAuditEvent(
        str(uuid4()), NOW, context.practice_id, actor.tenant_id, actor.user_id,
        (actor.role,), action, stored.resource_id,
        "/api/billing-header/" + action.rsplit(".", 1)[-1], "POST", 200, "allowed", "127.0.0.1",
    )
    PostgresAccessAuditStore(context).append(replace(event, status=0, outcome="attempted"))
    return event


def test_queue_refresh_does_not_write_lock_charts_or_reread_notes(tmp_path):
    practice = "progress-lock-" + uuid4().hex
    tenant, provider, coder, admin = (str(uuid4()) for _ in range(4))
    context = PostgresContext(DSN, practice_id=practice)
    with context.connection() as conn:
        conn.execute(
            "INSERT INTO practices(practice_id, entra_tenant_id) VALUES (%s, %s)",
            (practice, tenant),
        )
        for user, role in ((provider, "Provider"), (coder, "Coder"), (admin, "Admin")):
            conn.execute(
                "INSERT INTO users(tenant_id, user_id) VALUES (%s::uuid, %s::uuid)",
                (tenant, user),
            )
            conn.execute(
                """INSERT INTO practice_memberships(practice_id, tenant_id, user_id, roles)
                   VALUES (%s, %s::uuid, %s::uuid, %s)""",
                (practice, tenant, user, [role]),
            )
    encounters = PostgresEncounterStore(context)
    charts = {}
    for external_id in ("chart-save", "chart-signoff", "chart-plain"):
        charts[external_id] = encounters.upsert(VisitBundle(
            external_id, 30, "female", "office_established", "11",
            intake_text=_INTAKE, transcript=_TRANSCRIPT, signed_note=_NOTE,
        ), source="synthetic")

    settings = Settings(
        environment="test", auth_mode="container_apps", entra_tenant_id=tenant,
        practice_id=practice, state_store="postgres", database_url=DSN,
        billing_header_enabled=True,
        review_context_signing_key="synthetic-header-progress-lock-test-only",
    )
    app = create_app(settings=settings, frontend_dist=tmp_path / "absent")
    windows: Queue = Queue()
    releases: Queue = Queue()
    store = app.state.billing_header_store
    assert isinstance(store, PostgresBillingHeaderStore)
    _install_progress_gate(store, windows, releases)
    coder_actor = header.HeaderActor(tenant, coder, "Synthetic Coder", "Coder")
    provider_actor = header.HeaderActor(tenant, provider, "Synthetic Provider", "Provider")
    views = {}
    for external_id in ("chart-save", "chart-signoff"):
        stored = charts[external_id]
        views[external_id], created = store.create(
            external_id, expected_source=header.source_snapshot(stored),
            generated=generated(stored), actor=provider_actor, operation_id=str(uuid4()),
            audit_completion=_completion(context, stored, provider_actor, "billing_header.compute"),
        )
        assert created and views[external_id]["revisionNumber"] == 0

    save_event = _completion(context, charts["chart-save"], coder_actor, "billing_header.save")
    sign_event = _completion(context, charts["chart-signoff"], coder_actor, "billing_header.signoff")
    save_view = views["chart-save"]
    sign_stored = charts["chart-signoff"]
    sign_request = options(sign_stored, coder_actor, views["chart-signoff"], PostgresFeedbackStore(context))
    sign_request["audit_completion"] = sign_event
    attempted = {"save": False, "signoff": False}
    failures: list[str] = []

    def evaluate(item: dict) -> None:
        chart = item["chart"]
        problem = _sql_problem(item["sql"])
        if problem:
            failures.append(f"{chart}: {problem}")
        if item["saw_note"]:
            failures.append(f"{chart}: progress fetched the clinical note while its transaction was open")
        if _row_is_write_locked(practice, chart):
            failures.append(
                f"{chart}: progress still held a write lock after reading the chart, "
                "so FOR UPDATE NOWAIT could not lock that encounter"
            )
        if chart == "chart-save" and not attempted["save"]:
            attempted["save"] = True
            draft = header.create_draft(save_view["header"], save_view["revision"])
            draft["note"] = "Coder review while the queue refreshes."
            try:
                saved, created_revision = store.save(
                    chart, header_id=save_view["header"]["headerId"],
                    expected_source=save_view["header"]["expectedSource"],
                    expected_revision=save_view["revisionNumber"], draft=draft,
                    reason="Review during queue refresh", actor=coder_actor,
                    operation_id=str(uuid4()), audit_completion=save_event,
                )
            except PersistenceUnavailable as exc:
                if _lock_timeout(exc):
                    failures.append("chart-save: header save waited on the progress write lock")
                else:
                    failures.append("chart-save: header save failed while progress was open")
            else:
                if not created_revision or saved["revisionNumber"] != 1:
                    failures.append("chart-save: header save did not record the next revision")
        if chart == "chart-signoff" and not attempted["signoff"]:
            attempted["signoff"] = True
            try:
                reviewed, created_signoff = store.signoff(chart, **sign_request)
            except PersistenceUnavailable as exc:
                if _lock_timeout(exc):
                    failures.append("chart-signoff: header signoff waited on the progress write lock")
                else:
                    failures.append("chart-signoff: header signoff failed while progress was open")
            else:
                if not created_signoff or reviewed["signoff"]["status"] != "recorded":
                    failures.append("chart-signoff: header signoff did not record")

    def compete() -> None:
        for _ in range(len(charts)):
            try:
                item = windows.get(timeout=60)
            except Empty:
                failures.append("queue refresh did not open a header-progress transaction per chart")
                return
            try:
                evaluate(item)
            finally:
                releases.put(True)

    real_progress = PostgresBillingHeaderStore.progress

    def marked_progress(self, encounter_id, *, expected_source, actor):
        chart_token = _current_chart.set(encounter_id)
        progress_token = _in_header_progress.set(True)
        try:
            return real_progress(self, encounter_id, expected_source=expected_source, actor=actor)
        finally:
            _in_header_progress.reset(progress_token)
            _current_chart.reset(chart_token)

    PostgresBillingHeaderStore.progress = marked_progress
    worker = Thread(target=compete, daemon=True)
    worker.start()
    try:
        with TestClient(app) as client:
            response = client.get("/api/encounters", headers=_auth(provider, tenant, "Provider"))
    finally:
        PostgresBillingHeaderStore.progress = real_progress
        worker.join(timeout=30)

    assert response.status_code == 200, response.text
    body = {row["id"]: row for row in response.json()}
    assert set(body) == set(charts)
    assert body["chart-plain"]["headerProgress"]["status"] == "not_generated"
    assert body["chart-save"]["headerProgress"]["status"] == "awaiting_review"
    assert body["chart-signoff"]["headerProgress"]["status"] == "awaiting_review"
    assert attempted == {"save": True, "signoff": True}
    assert worker.is_alive() is False
    assert not failures, "; ".join(failures)
    # The competing save and signoff must persist, which is only possible if
    # they were not rolled back by the progress transaction's lock.
    with context.connection() as conn:
        revisions = conn.execute(
            "SELECT count(*) AS n FROM billing_header_revisions WHERE practice_id=%s",
            (practice,),
        ).fetchone()["n"]
        signoffs = conn.execute(
            "SELECT count(*) AS n FROM billing_header_signoffs WHERE practice_id=%s",
            (practice,),
        ).fetchone()["n"]
    assert revisions == 1 and signoffs == 1
