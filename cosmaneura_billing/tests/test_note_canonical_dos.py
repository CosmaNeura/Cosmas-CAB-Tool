"""Quadratic note canonicalization stalls the encounter lock.

These tests fail while ``cosmaneura_handoff_canonical`` appends the clinical
document one character at a time, and pass once that digest is linear in the
note length. Sizes stay inside the encounter limit (250,000 characters) and
the completed-note limit (131,072 characters).

Header generation actions ``status``, ``check``, ``start``, and ``claim`` all
digest the stored note inside ``cosmaneura_header_generation`` after the
encounter ``FOR SHARE``. Completed-note acceptance digests the submitted note
inside ``cosmaneura_commit_provider_handoff`` while the chart row is locked.

Not driven end to end here: ``cosmaneura_provider_model_source`` calls
``cosmaneura_handoff_source`` and therefore the same digest, but it does not
take the encounter lock. Athena registration and manifest/visit fingerprints
call the same function on small bounded documents, not on the note body.
``finish`` does not digest the note.
"""
from dataclasses import replace
from types import SimpleNamespace
import os
import threading
import time
from uuid import uuid4

import pytest

psycopg = pytest.importorskip("psycopg")
from psycopg.conninfo import make_conninfo
from psycopg.types.json import Jsonb

from cosmaneura_billing.access_audit import AccessAuditEvent
from cosmaneura_billing.billing_header import BillingHeaderError, HeaderActor, canonical, utc_now
from cosmaneura_billing.header_generation import GenerationStore, command_for
from cosmaneura_billing.migrations import _provision_runtime_role, apply_migrations
from cosmaneura_billing.persistence import (
    PersistenceUnavailable, PostgresAccessAuditStore, PostgresContext, PostgresEncounterStore,
)
from cosmaneura_billing.provider_admission_cli import register
from cosmaneura_billing.provider_handoff import HandoffRequest, prepare_handoff, sha256
from cosmaneura_billing.provider_handoff_store import PostgresHandoffStore
from cosmaneura_billing.schemas import VisitBundle
from cosmaneura_billing.settings import Settings
from provider_admission_support import registration, source_for

DSN = os.environ.get("COSMANEURA_TEST_DATABASE_URL", "")
pytestmark = pytest.mark.skipif(not DSN, reason="disposable PostgreSQL is not configured")

# Four times the length must stay well under the quadratic ratio (~16) and
# above a linear ratio (~4), including fixed query overhead.
_RATIO_LIMIT = 8
_LOCK_TIMEOUT_FACTOR = 6
_SHORT = 8_000
_LONG = 32_000
_RUNTIME_PASSWORD = "synthetic-disposable-only"
_POST_DIGEST = {
    "status": "unknown",
    "check": "generation owner mismatch",
    "start": "generation owner mismatch",
    "claim": "generation audit required",
}


@pytest.fixture(scope="module", autouse=True)
def schema():
    if not DSN:
        return
    with psycopg.connect(DSN) as db:
        assert "test" in db.info.dbname.casefold()
    apply_migrations(Settings(database_url=DSN, cpt_auto_fetch=False, environment="test"))


def _practice(role_name):
    practice, tenant, user = "dos-" + uuid4().hex[:12], str(uuid4()), str(uuid4())
    role = role_name + "_" + uuid4().hex[:12]
    runtime = make_conninfo(DSN, user=role, password=_RUNTIME_PASSWORD)
    settings = Settings(
        environment="test", auth_mode="container_apps", entra_tenant_id=tenant,
        practice_id=practice, state_store="postgres", chase_store="postgres",
        database_url=runtime, database_runtime_role=role,
        database_runtime_password=_RUNTIME_PASSWORD, billing_header_enabled=True,
        billing_header_async_enabled=True, provider_handoff_enabled=True, cpt_auto_fetch=False,
    )
    return SimpleNamespace(practice=practice, tenant=tenant, user=user, role=role,
                           runtime=runtime, settings=settings, owner=replace(settings, database_url=DSN))


def _member(world, role):
    with psycopg.connect(DSN) as db:
        db.execute("INSERT INTO practices(practice_id,entra_tenant_id) VALUES(%s,%s)",
                   (world.practice, world.tenant))
        db.execute("INSERT INTO users(tenant_id,user_id) VALUES(%s,%s)", (world.tenant, world.user))
        db.execute(
            "INSERT INTO practice_memberships(practice_id,tenant_id,user_id,roles) VALUES(%s,%s,%s,%s)",
            (world.practice, world.tenant, world.user, [role]),
        )
        _provision_runtime_role(db, world.settings)


def _note(length):
    return "n" * length


def _store_encounter(world, encounter_id, note):
    owner = PostgresContext(DSN, practice_id=world.practice)
    return PostgresEncounterStore(owner).upsert(VisitBundle(
        encounter_id, 40, "female", "office_established", "11",
        signed_note=note, transcript="synthetic transcript",
    ), source="synthetic")


def _elapsed(fn):
    started = time.perf_counter()
    try:
        value = fn()
    except Exception as exc:
        return SimpleNamespace(elapsed=time.perf_counter() - started, value=None, error=exc)
    return SimpleNamespace(elapsed=time.perf_counter() - started, value=value, error=None)


def _run_while_writer_waits(fn, writer, lock_timeout):
    box = {}

    def run():
        box["sample"] = _elapsed(fn)

    thread = threading.Thread(target=run)
    thread.start()
    time.sleep(0.05)
    blocked = False
    writer_error = None
    try:
        writer(lock_timeout)
    except psycopg.errors.LockNotAvailable:
        blocked = True
    except Exception as exc:
        writer_error = exc
    thread.join()
    sample = box["sample"]
    sample.blocked = blocked
    sample.writer_error = writer_error
    return sample


def _writer(runtime, practice, encounter_id):
    def update(lock_timeout):
        milliseconds = max(1, int(lock_timeout * 1000))
        with psycopg.connect(runtime) as conn:
            conn.execute("SELECT set_config('cosmaneura.practice_id', %s, true)", (practice,))
            conn.execute(f"SET LOCAL lock_timeout = '{milliseconds}ms'")
            updated = conn.execute(
                "UPDATE encounters SET updated_at = updated_at "
                "WHERE practice_id = %s AND external_id = %s",
                (practice, encounter_id),
            )
        assert updated.rowcount == 1

    return update


def _header_call(world, actor, stored, action):
    jobs = GenerationStore(PostgresContext(world.runtime, practice_id=world.practice))

    def call():
        try:
            return jobs.call(command_for(stored, actor, str(uuid4())), action)
        except PersistenceUnavailable as exc:
            return exc

    return call


def _header_outcome(action, sample):
    expected = _POST_DIGEST[action]
    if action == "status":
        assert sample.error is None and sample.value == {"status": "unknown"}
        return
    assert isinstance(sample.value, PersistenceUnavailable)
    assert expected in str(sample.value.__cause__)


@pytest.fixture
def header_world():
    world = _practice("dos_header")
    _member(world, "Coder")
    world.actor = HeaderActor(world.tenant, world.user, "Coder synthetic", "Coder")
    _header_call(world, world.actor, _store_encounter(world, "SYN-DOS-WARM", _note(100)), "status")()
    return world


@pytest.mark.parametrize("action", ["status", "check", "start", "claim"])
def test_header_generation_digest_stays_linear_under_the_encounter_lock(header_world, action):
    short = _store_encounter(header_world, f"SYN-DOS-S-{action}", _note(_SHORT))
    long = _store_encounter(header_world, f"SYN-DOS-L-{action}", _note(_LONG))
    short_sample = _elapsed(_header_call(header_world, header_world.actor, short, action))
    _header_outcome(action, short_sample)
    long_sample = _run_while_writer_waits(
        _header_call(header_world, header_world.actor, long, action),
        _writer(header_world.runtime, header_world.practice, long.bundle.encounter_id),
        max(0.2, short_sample.elapsed * _LOCK_TIMEOUT_FACTOR),
    )
    _header_outcome(action, long_sample)
    if action == "status":
        # The in-memory command still describes the note that was authorized.
        # The database row is a different note, so the locked compare must reject it.
        with psycopg.connect(DSN) as db:
            db.execute(
                "UPDATE encounters SET signed_note = signed_note || 'x' "
                "WHERE practice_id = %s AND external_id = %s",
                (header_world.practice, short.bundle.encounter_id),
            )
        tampered = _elapsed(_header_call(header_world, header_world.actor, short, action))
        assert isinstance(tampered.error, BillingHeaderError) and tampered.error.code == "source_changed"
    assert long_sample.writer_error is None
    assert long_sample.elapsed < short_sample.elapsed * _RATIO_LIMIT, (
        short_sample.elapsed, long_sample.elapsed)
    assert not long_sample.blocked


def _handoff_body(text, **extra):
    return {
        "schemaVersion": "cab.completed-note-handoff.v1", "operationId": str(uuid4()),
        "sourceRecordId": "synthetic-record-1", "sourceRevision": 1, "expectedSource": None,
        "completion": {"status": "completed", "confirmedByProvider": True, "completedAt": "2026-09-30T12:00:00Z"},
        "note": {"id": "note-1", "version": "1", "text": text, "sha256": sha256(text)},
        "visit": {"patientAge": 30, "patientSex": "F", "encounterType": "office_established",
                  "placeOfService": "11", "providerSpecialty": "Family Medicine"},
        **extra,
    }


def test_completed_note_accept_stays_linear_under_the_encounter_lock():
    world = _practice("dos_handoff")
    _member(world, "Provider")
    actor = HeaderActor(world.tenant, world.user, "Provider synthetic", "Provider")
    ctx = PostgresContext(world.runtime, practice_id=world.practice)
    store = PostgresHandoffStore(ctx)
    admitted = source_for(actor)
    register(world.owner, "connection", admitted)

    def accept(text, revision, expected, completed_at):
        body = _handoff_body(text, sourceRevision=revision, expectedSource=expected)
        body["completion"]["completedAt"] = completed_at
        prepared = prepare_handoff(HandoffRequest.model_validate(body), world.practice)
        register(world.owner, "grant", registration(prepared, actor, admitted))
        event = AccessAuditEvent(
            str(uuid4()), utc_now(), world.practice, actor.tenant_id, actor.user_id,
            (actor.role,), "provider_handoff.accept", "", "/api/provider/encounters/handoff",
            "POST", 200, "allowed", "127.0.0.1",
        )
        PostgresAccessAuditStore(ctx).append(replace(event, outcome="attempted", status=0))

        def run():
            return store.accept(prepared, actor, audit_completion=event)

        return prepared, run

    _base_prepared, base_run = accept(
        "SYNTHETIC TEST NOTE. Completed office visit.", 1, None, "2026-09-30T12:00:00Z")
    base = base_run()
    assert base["receipt"]["encounterVersion"] == 1
    short_prepared, short_run = accept(
        _note(_SHORT), 2, base["receipt"]["headerSource"], "2026-09-30T13:00:00Z")
    short_sample = _elapsed(short_run)
    assert short_sample.error is None and short_sample.value["receipt"]["encounterVersion"] == 2
    long_prepared, long_run = accept(
        _note(_LONG), 3, short_sample.value["receipt"]["headerSource"], "2026-09-30T14:00:00Z")
    long_sample = _run_while_writer_waits(
        long_run,
        _writer(world.runtime, world.practice, base["receipt"]["encounterId"]),
        max(0.2, short_sample.elapsed * _LOCK_TIMEOUT_FACTOR),
    )
    assert long_sample.error is None, long_sample.error
    assert long_sample.value["receipt"]["encounterVersion"] == 3
    stored = PostgresEncounterStore(ctx).get(base["receipt"]["encounterId"])
    assert stored.bundle.signed_note == long_prepared.bundle.signed_note == _note(_LONG)
    assert stored.version == 3
    assert long_sample.writer_error is None
    assert long_sample.elapsed < short_sample.elapsed * _RATIO_LIMIT, (
        short_sample.elapsed, long_sample.elapsed)
    assert not long_sample.blocked
    assert short_prepared.bundle.signed_note == _note(_SHORT)


def test_handoff_canonical_matches_python_and_scales_linearly():
    sample = {"z": [1, True, None, "\t\n\r\"\\"], "é": "Café", "a": "\u007f", "n": 2}
    with psycopg.connect(DSN) as db:
        db.execute("SET statement_timeout = '30s'")
        assert db.execute(
            "SELECT public.cosmaneura_handoff_canonical(%s)", (Jsonb(sample),),
        ).fetchone()[0] == canonical(sample)
        db.execute("SELECT public.cosmaneura_handoff_canonical(%s)", (Jsonb(_note(100)),))

        def digest(length):
            text = _note(length)

            def run():
                row = db.execute(
                    "SELECT public.cosmaneura_handoff_canonical(%s)", (Jsonb(text),),
                ).fetchone()
                assert row[0] == canonical(text)

            return _elapsed(run)

        short = digest(_SHORT)
        long = digest(_LONG)
    assert short.error is None and long.error is None
    assert long.elapsed < short.elapsed * _RATIO_LIMIT, (short.elapsed, long.elapsed)
