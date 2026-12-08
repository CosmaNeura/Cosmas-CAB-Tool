"""Bounds for chase worklist, metrics, and detection history reads.

A signed-in coder, billing staff member, or admin can open the insurance
worklist or the chase metrics view. Those requests must not pull the practice's
chase history into the API process twice, and they must not materialize contact
notes or task payloads the response does not show.

The safe contract these tests lock in:

- One request materializes at most ``PAGE_LIMIT`` chase rows.
- Counts and metrics still describe the whole practice history.
- SQL for these reads does not select attempt notes or task payloads.
- ``rows`` and ``counts`` share one read; a worklist request does not load the
  history twice.

``PostgresChaseStore.get``, ``mutate``, and ``POST /api/chase/task`` are not
covered. They load the single chase the caller named, which is the task view.
The in-memory ``Worklist`` is not covered; production refuses that store.
"""
from __future__ import annotations

import base64
import json
import os
import re
from pathlib import Path
from uuid import uuid4

import pytest

psycopg = pytest.importorskip("psycopg")
from fastapi.testclient import TestClient

from cosmaneura_billing import api
from cosmaneura_billing.chase import Attempt, Channel, ChaseItem, Trigger
from cosmaneura_billing.chase.models import ChaseItem as ChaseItemModel
from cosmaneura_billing.settings import Settings


TEST_DSN = os.environ.get("COSMANEURA_TEST_DATABASE_URL", "")
pytestmark = pytest.mark.skipif(
    not TEST_DSN, reason="COSMANEURA_TEST_DATABASE_URL is not configured",
)

PAGE_LIMIT = 50
POPULATION = PAGE_LIMIT + 30
NOTE_SENTINEL = "CHASE-NOTE-SENTINEL-" + ("n" * 3979)
PAYLOAD_SENTINEL = "CHASE-PAYLOAD-SENTINEL-" + ("p" * 1974)
TENANT_ID = "11111111-1111-4111-8111-111111111111"
ORIGIN = "https://pilot.example.test"
_SQL_SPACE = re.compile(r"\s+")
_LIMIT_LITERAL = re.compile(r"\blimit\s+(\d+)\b")
_FETCH_FIRST = re.compile(r"\bfetch\s+first\s+(\d+)\s+rows\s+only\b")
_LIMIT_PLACEHOLDER = re.compile(r"\blimit\s+%s\b")
_PLACEHOLDER = re.compile(r"%s")
_AGGREGATE = re.compile(r"\b(?:count|sum|min|max|avg)\s*\(")


def _normalize(sql: str) -> str:
    return _SQL_SPACE.sub(" ", sql.strip().lower())


def _limit_of(sql: str, params) -> int | None:
    compact = _normalize(sql)
    match = _LIMIT_LITERAL.search(compact)
    if match:
        return int(match.group(1))
    match = _FETCH_FIRST.search(compact)
    if match:
        return int(match.group(1))
    match = _LIMIT_PLACEHOLDER.search(compact)
    if match is None or params is None:
        return None
    values = list(params)
    placeholder_at = [found.start() for found in _PLACEHOLDER.finditer(compact)]
    marker = compact.find("limit %s")
    token = marker + len("limit ")
    index = placeholder_at.index(token)
    value = values[index]
    return value if isinstance(value, int) else None


def _is_item_detail(sql: str) -> bool:
    compact = _normalize(sql)
    if "from chase_items" not in compact:
        return False
    if _AGGREGATE.search(compact):
        return False
    if compact.startswith("select 1"):
        return False
    return True


class _QueryLog:
    def __init__(self) -> None:
        self.statements: list[dict] = []

    def query(self, sql, params) -> None:
        self.statements.append({
            "sql": sql, "params": params, "fetched": 0, "sentinel": False,
        })

    def rows(self, fetched) -> None:
        # Batches from one statement count together, so a cursor loop that
        # pages through the whole history is still unbounded.
        statement = self.statements[-1]
        statement["fetched"] += len(fetched)
        if any(_contains_sentinel(row) for row in fetched):
            statement["sentinel"] = True


class _RecordingCursor:
    def __init__(self, cursor, log: _QueryLog) -> None:
        self._cursor = cursor
        self._log = log

    def __enter__(self):
        self._cursor.__enter__()
        return self

    def __exit__(self, exc_type, exc, tb):
        return self._cursor.__exit__(exc_type, exc, tb)

    def execute(self, query, params=None, **kwargs):
        self._log.query(query, params)
        self._cursor.execute(query, params, **kwargs)
        return self

    def fetchall(self):
        fetched = self._cursor.fetchall()
        self._log.rows(fetched)
        return fetched

    def fetchone(self):
        fetched = self._cursor.fetchone()
        self._log.rows([] if fetched is None else [fetched])
        return fetched

    def fetchmany(self, size=None):
        fetched = (
            self._cursor.fetchmany() if size is None else self._cursor.fetchmany(size)
        )
        self._log.rows(fetched)
        return fetched

    def __getattr__(self, name):
        return getattr(self._cursor, name)


class _RecordingConnection:
    def __init__(self, connection, log: _QueryLog) -> None:
        self._connection = connection
        self._log = log

    def __enter__(self):
        self._connection.__enter__()
        return self

    def __exit__(self, exc_type, exc, tb):
        return self._connection.__exit__(exc_type, exc, tb)

    def execute(self, query, params=None, **kwargs):
        self._log.query(query, params)
        cursor = self._connection.execute(query, params, **kwargs)
        return _RecordingCursor(cursor, self._log)

    def cursor(self, *args, **kwargs):
        return _RecordingCursor(self._connection.cursor(*args, **kwargs), self._log)

    def __getattr__(self, name):
        return getattr(self._connection, name)


def _contains_sentinel(value) -> bool:
    if isinstance(value, str):
        return NOTE_SENTINEL in value or PAYLOAD_SENTINEL in value
    if isinstance(value, dict):
        return any(
            _contains_sentinel(key) or _contains_sentinel(item)
            for key, item in value.items()
        )
    if isinstance(value, (list, tuple)):
        return any(_contains_sentinel(item) for item in value)
    return False


def _assert_bounded(log: _QueryLog, materialized: list[ChaseItem]) -> None:
    assert len(materialized) <= PAGE_LIMIT
    assert not any(
        _contains_sentinel(attempt.note)
        or _contains_sentinel(item.pending_task)
        or _contains_sentinel(item.resolution)
        for item in materialized
        for attempt in item.attempts
    )
    detail_reads = 0
    for statement in log.statements:
        sql = statement["sql"]
        compact = _normalize(sql)
        assert "payload" not in compact
        assert not statement["sentinel"]
        assert statement["fetched"] <= PAGE_LIMIT
        if "chase_attempts" in compact:
            assert not re.search(r"\bnote\b", compact)
        if _is_item_detail(sql):
            detail_reads += 1
            limit = _limit_of(sql, statement["params"])
            assert limit is not None and 1 <= limit <= PAGE_LIMIT
    assert detail_reads <= 1


@pytest.fixture(scope="module", autouse=True)
def _schema():
    if not TEST_DSN:
        yield
        return
    with psycopg.connect(TEST_DSN, autocommit=True) as conn:
        if "test" not in (conn.info.dbname or "").lower():
            pytest.fail(
                "COSMANEURA_TEST_DATABASE_URL must name a disposable test database"
            )
        if conn.execute("SELECT to_regclass('public.chase_items')").fetchone()[0] is None:
            migrations = Path(__file__).resolve().parents[1] / "migrations"
            conn.execute(
                (migrations / "002_chase_persistence.up.sql").read_text(encoding="utf-8"),
                prepare=False,
            )
    yield


@pytest.fixture()
def history(tmp_path, monkeypatch):
    practice_id = "hist-" + uuid4().hex
    settings = Settings(
        environment="test",
        auth_mode="container_apps",
        entra_tenant_id=TENANT_ID,
        practice_id=practice_id,
        cors_origins=(ORIGIN,),
        feedback_path=str(tmp_path / "feedback.jsonl"),
        access_audit_path=str(tmp_path / "access-audit.jsonl"),
        chase_store="postgres",
        chase_database_url=TEST_DSN,
    )
    application = api.create_app(
        settings=settings, frontend_dist=tmp_path / "missing-frontend",
    )
    store = application.state.chase_context["store"]
    for index in range(POPULATION):
        item = ChaseItem(
            chase_id=f"chase-{index:04d}",
            patient_ref=f"SYN-{index:04d}",
            trigger=Trigger.NO_CARD_ON_FILE,
            detected_at=f"2026-08-17T09:00:{index:04d}+00:00",
            appointment_at="2026-08-18",
            priority=80,
            direct_contract={"is_direct_contract": False, "source": "test"},
            attempts=[Attempt(
                channel=Channel.PHONE,
                template_id="phone.call",
                at="2026-08-17T10:00:00+00:00",
                actor="cindy",
                outcome="reached",
                minutes_spent=2.0,
                note=NOTE_SENTINEL,
            )],
            pending_task={"channel": "phone", "body": PAYLOAD_SENTINEL},
            resolution={"outcome": "open", "text": PAYLOAD_SENTINEL},
        )
        store.upsert(item)
    materialized: list[ChaseItem] = []
    real_item = ChaseItemModel.from_dict.__func__

    def spy_item(cls, value):
        item = real_item(cls, value)
        materialized.append(item)
        return item

    monkeypatch.setattr(ChaseItemModel, "from_dict", classmethod(spy_item))
    log = _QueryLog()
    real_connect = store._connect

    def recording_connect(*args, **kwargs):
        return _RecordingConnection(real_connect(*args, **kwargs), log)

    store._connect = recording_connect
    with TestClient(application) as client:
        yield client, store, log, materialized
    api.get_chase_context.cache_clear()


def _principal(role: str) -> dict[str, str]:
    payload = {
        "auth_typ": "aad",
        "claims": [
            {"typ": "oid", "val": str(uuid4())},
            {"typ": "tid", "val": TENANT_ID},
            {"typ": "roles", "val": role},
        ],
    }
    encoded = base64.b64encode(
        json.dumps(payload, separators=(",", ":")).encode("utf-8")
    ).decode("ascii")
    return {"X-MS-CLIENT-PRINCIPAL": encoded}


def _reset(log: _QueryLog, materialized: list[ChaseItem]) -> None:
    log.statements.clear()
    materialized.clear()


@pytest.mark.parametrize("role", ["Coder", "BillingStaff", "Admin"])
def test_worklist_materializes_one_bounded_page(history, role):
    client, _store, log, materialized = history
    _reset(log, materialized)
    response = client.post(
        "/api/chase/worklist", json={}, headers=_principal(role),
    )
    assert response.status_code == 200
    body = response.json()
    assert body["counts"]["open"] == POPULATION
    assert body["counts"]["by_bucket"]["missing"] == POPULATION
    assert body["counts"]["closed"] == 0
    assert len(body["rows"]) <= PAGE_LIMIT
    rendered = response.text
    assert NOTE_SENTINEL not in rendered
    assert PAYLOAD_SENTINEL not in rendered
    assert all("attempts" not in row for row in body["rows"])
    _assert_bounded(log, materialized)


def test_filtered_worklist_does_not_load_unmatched_history(history):
    client, _store, log, materialized = history
    _reset(log, materialized)
    response = client.post(
        "/api/chase/worklist",
        json={"bucket": "eligibility"},
        headers=_principal("Coder"),
    )
    assert response.status_code == 200
    body = response.json()
    assert body["rows"] == []
    assert body["counts"]["open"] == POPULATION
    assert body["counts"]["by_bucket"]["eligibility"] == 0
    assert NOTE_SENTINEL not in response.text
    assert PAYLOAD_SENTINEL not in response.text
    _assert_bounded(log, materialized)


@pytest.mark.parametrize("role", ["Coder", "BillingStaff", "Admin"])
def test_metrics_does_not_materialize_chase_history(history, role):
    client, _store, log, materialized = history
    _reset(log, materialized)
    response = client.post(
        "/api/chase/metrics", json={}, headers=_principal(role),
    )
    assert response.status_code == 200
    measured = response.json()["measured"]
    assert measured["chases"] == POPULATION
    assert measured["outstanding"] == POPULATION
    assert measured["staff_minutes_total"] == float(POPULATION * 2)
    assert measured["touches_by_channel"] == {"phone": POPULATION}
    assert NOTE_SENTINEL not in response.text
    assert PAYLOAD_SENTINEL not in response.text
    _assert_bounded(log, materialized)


def test_detect_does_not_reload_historical_notes(history):
    client, _store, log, materialized = history
    _reset(log, materialized)
    response = client.post(
        "/api/chase/detect",
        json={
            "today": "2026-08-17",
            "snapshots": [{
                "patient_ref": "SYN-NEW",
                "has_insurance_package": False,
                "email": "synthetic@example.invalid",
            }],
        },
        headers=_principal("BillingStaff"),
    )
    assert response.status_code == 200
    body = response.json()
    assert body["detected"] == 1
    assert body["counts"]["open"] == POPULATION + 1
    assert len(body["rows"]) <= PAGE_LIMIT
    assert NOTE_SENTINEL not in response.text
    assert PAYLOAD_SENTINEL not in response.text
    _assert_bounded(log, materialized)


def test_extend_and_snapshot_does_not_reload_historical_notes(history):
    _client, store, log, materialized = history
    _reset(log, materialized)
    payload = store.extend_and_snapshot([], audit_event=None)
    assert payload["counts"]["open"] == POPULATION
    assert len(payload["rows"]) <= PAGE_LIMIT
    rendered = json.dumps(payload)
    assert NOTE_SENTINEL not in rendered
    assert PAYLOAD_SENTINEL not in rendered
    _assert_bounded(log, materialized)
