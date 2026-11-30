"""Shared-number SMS replies must not be attributed to one of several patients.

An inbound text that matches zero or more than one current SMS route stays in
the unassigned inbox. Chase review does not list it from a historical or
sibling binding, and neither chase review nor the inbox records attribution
unless the selected chase is the only current snapshot whose SMS route equals
the sender. A second matching route that appears after the application read
and before the review insert commits still rejects the attribution.

These assertions fail while that fan-out is accepted.
"""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import time
from uuid import uuid4

import pytest
from psycopg.rows import dict_row

from cosmaneura_billing.chase.communications.event_review import CommunicationsEventReview, review_ref
from cosmaneura_billing.chase.communications.store import CommunicationsError
from test_chase_communications_postgres import SENDER, seed_case
from test_communications_dispatch import DSN, bind, lane, psycopg, receive, schema, foundation_schema

pytestmark = pytest.mark.skipif(not DSN, reason="disposable PostgreSQL is not configured")


@pytest.fixture(scope="module", autouse=True)
def ambiguous_schema(schema, foundation_schema):
    return schema

SHARED = "+12025550173"
OTHER = "+12025550174"
BODY = "Synthetic coverage reply member SYN-AMB-1"
# FastAPI framing in runtime.review_events, review_event, and
# review_unassigned_text forwards the staff decision to the methods below.
# Signature checks in front of receive_webhook are covered by receive().


def now_stamp():
    return datetime.now(timezone.utc).isoformat()


def ago(seconds):
    return (datetime.now(timezone.utc) - timedelta(seconds=seconds)).isoformat()


def reviewer(lane):
    return CommunicationsEventReview(lane.service)


def _owner(autocommit=False):
    return psycopg.connect(DSN, autocommit=autocommit, row_factory=dict_row)


def provider_event(lane):
    with _owner() as db:
        return db.execute("""SELECT event_id, body_hash, case_id, text FROM chase_communication_provider_events
            WHERE practice_id=%s AND kind='sms_inbound'""", (lane.practice,)).fetchone()


def legacy_event(lane):
    with _owner() as db:
        return db.execute("""SELECT event_id, body_hash, case_id, text FROM chase_communication_events
            WHERE practice_id=%s AND kind='inbound_sms'""", (lane.practice,)).fetchone()


def attribute_rows(lane):
    with _owner() as db:
        return [(row["case_id"], row["decision"]) for row in db.execute(
            """SELECT case_id, decision FROM chase_communication_event_reviews
               WHERE practice_id=%s AND decision='attribute'""", (lane.practice,)).fetchall()]


def review_items(lane, case):
    return reviewer(lane).read(case)["items"]


def assert_body_absent(lane, *cases):
    for case in cases:
        items = review_items(lane, case)
        leaked = [item["text"] for item in items if item["text"] == BODY]
        assert leaked == [], (case, items)
        assert reviewer(lane).counts([case])[case] == {"pending": 0, "held": 0}
        view = lane.service.case_view(case)
        assert all(event.get("text") != BODY for event in view["events"]), (case, view["events"])
        assert view["heldInboundCount"] == 0


def assert_not_attributed(lane, call):
    try:
        result = call()
    except CommunicationsError:
        result = None
    else:
        pytest.fail(f"attribution committed: {result!r}")
    assert attribute_rows(lane) == []
    return result


def current_snapshot(lane, case):
    with _owner() as db:
        return db.execute("""SELECT contact_snapshot_id::text AS id FROM chase_contact_snapshots
            WHERE practice_id=%s AND chase_id=%s
            ORDER BY verified_at DESC, created_at DESC, contact_snapshot_id DESC LIMIT 1""",
            (lane.practice, case)).fetchone()["id"]


def bind_current(lane, case, phone):
    snapshot = seed_case(lane, case=case, phone=phone, observed=now_stamp())
    bind(lane, case_id=case, contact_snapshot_id=snapshot)
    return snapshot


def two_current_bindings(lane):
    snap_a = bind_current(lane, lane.case, SHARED)
    snap_b = bind_current(lane, "case-b", SHARED)
    receive(lane, "sms_inbound", From=SHARED, Body=BODY)
    row = provider_event(lane)
    assert row["case_id"] is None and row["text"] == BODY
    return snap_a, snap_b, row


def inbox_item(lane):
    items = reviewer(lane).unassigned()["items"]
    match = [item for item in items if item["text"] == BODY]
    assert len(match) == 1, items
    return match[0]


def attribute_chase(lane, case, snapshot, source):
    return reviewer(lane).decide(case, action_id=str(uuid4()), event_ref=source["ref"],
        source_hash=source["source_hash"], decision="attribute", actor_tenant_id=lane.tenant,
        actor_id=lane.actor, contact_snapshot_id=snapshot)


def attribute_inbox(lane, case, snapshot, source):
    return reviewer(lane).decide_unassigned(action_id=str(uuid4()), event_ref=source["ref"],
        source_hash=source["source_hash"], decision="attribute", actor_tenant_id=lane.tenant,
        actor_id=lane.actor, case_id=case, contact_snapshot_id=snapshot)


def source_from_row(kind, lane, row):
    return {"ref": review_ref(kind, lane.account, row["event_id"]), "source_hash": row["body_hash"]}


def insert_waits(lane):
    with _owner(autocommit=True) as observer:
        return observer.execute("""SELECT count(*) FROM pg_stat_activity
            WHERE datname=current_database() AND usename=%s AND wait_event_type='Lock'
              AND query LIKE 'INSERT INTO chase_communication_event_reviews%%'""",
            (lane.role,)).fetchone()["count"]


def during_review_insert(lane, call):
    """Run call while its review insert waits on the selected chase.

    A second current route is committed only after that wait is visible, so a
    uniqueness read taken before the insert cannot be reused.
    """
    owner = _owner()
    try:
        owner.execute("SELECT 1 FROM chase_items WHERE practice_id=%s AND chase_id=%s FOR UPDATE",
                      (lane.practice, lane.case))
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(call)
            waiting = 0
            for _ in range(250):
                waiting = insert_waits(lane)
                if waiting or future.done():
                    break
                time.sleep(0.01)
            assert waiting == 1, "review insert did not wait on the selected chase"
            seed_case(lane, case="case-racer", phone=SHARED, observed=now_stamp())
            owner.commit()
            assert_not_attributed(lane, lambda: future.result(timeout=5))
    finally:
        owner.close()


def test_shared_current_number_does_not_place_inbound_text_on_each_chase(lane):
    two_current_bindings(lane)
    assert_body_absent(lane, lane.case, "case-b")
    assert inbox_item(lane)["text"] == BODY


def test_chase_review_rejects_attribution_when_two_current_routes_match(lane):
    snap_a, snap_b, row = two_current_bindings(lane)
    source = source_from_row("provider", lane, row)
    assert_not_attributed(lane, lambda: attribute_chase(lane, lane.case, snap_a, source))
    assert_not_attributed(lane, lambda: attribute_chase(lane, "case-b", snap_b, source))
    assert_body_absent(lane, lane.case, "case-b")


def test_inbox_rejects_attribution_when_two_current_routes_match(lane):
    snap_a, snap_b, row = two_current_bindings(lane)
    source = source_from_row("provider", lane, row)
    offered = reviewer(lane).unassigned_cases(event_ref=source["ref"], source_hash=source["source_hash"])
    assert {item["chaseId"] for item in offered["items"]} == {lane.case, "case-b"}
    assert_not_attributed(lane, lambda: attribute_inbox(lane, lane.case, snap_a, source))
    assert_not_attributed(lane, lambda: attribute_inbox(lane, "case-b", snap_b, source))
    assert inbox_item(lane)["reviewState"] == "pending"
    assert_body_absent(lane, lane.case, "case-b")


def test_replaced_number_does_not_keep_a_later_reply_on_the_chase(lane):
    old = seed_case(lane, case="case-h", phone=SHARED, observed=ago(3600))
    bind(lane, case_id="case-h", contact_snapshot_id=old)
    seed_case(lane, case="case-h", phone=OTHER, observed=now_stamp())
    receive(lane, "sms_inbound", From=SHARED, Body=BODY)
    row = provider_event(lane)
    assert row["case_id"] is None and row["text"] == BODY
    assert_body_absent(lane, "case-h")
    source = source_from_row("provider", lane, row)
    assert_not_attributed(lane, lambda: attribute_chase(lane, "case-h", current_snapshot(lane, "case-h"), source))
    assert_not_attributed(lane, lambda: attribute_inbox(lane, "case-h", current_snapshot(lane, "case-h"), source))


def test_historical_binding_is_not_a_third_copy_of_an_ambiguous_reply(lane):
    old = seed_case(lane, case="case-h", phone=SHARED, observed=ago(3600))
    bind(lane, case_id="case-h", contact_snapshot_id=old)
    seed_case(lane, case="case-h", phone=OTHER, observed=now_stamp())
    two_snap_b = bind_current(lane, "case-b", SHARED)
    two_snap_c = bind_current(lane, "case-c", SHARED)
    receive(lane, "sms_inbound", From=SHARED, Body=BODY)
    assert provider_event(lane)["case_id"] is None
    assert_body_absent(lane, "case-h", "case-b", "case-c")
    source = source_from_row("provider", lane, provider_event(lane))
    assert_not_attributed(lane, lambda: attribute_inbox(lane, "case-b", two_snap_b, source))
    assert_not_attributed(lane, lambda: attribute_inbox(lane, "case-c", two_snap_c, source))


def test_legacy_ambiguous_sms_follows_the_same_rule(lane):
    snap_a = bind_current(lane, lane.case, SHARED)
    snap_b = bind_current(lane, "case-b", SHARED)
    lane.store.receive_sms(account_sid=lane.account, provider_sid="SM" + uuid4().hex, sender=SHARED,
                           recipient=SENDER, text=BODY, event_id=uuid4().hex)
    row = legacy_event(lane)
    assert row["case_id"] is None and row["text"] == BODY
    source = source_from_row("legacy", lane, row)
    assert_not_attributed(lane, lambda: attribute_chase(lane, "case-b", snap_b, source))
    assert_not_attributed(lane, lambda: attribute_inbox(lane, lane.case, snap_a, source))
    assert_body_absent(lane, lane.case, "case-b")
    view = lane.store.case_view(lane.case)
    assert view["heldInboundCount"] == 0
    assert all(event.get("text") != BODY for event in view["events"])


def test_trigger_rejects_ambiguous_attribution_when_application_check_is_skipped(lane):
    _snap_a, snap_b, row = two_current_bindings(lane)
    source = source_from_row("provider", lane, row)
    with psycopg.connect(lane.dsn) as db:
        db.execute("SELECT set_config('cosmaneura.practice_id',%s,true)", (lane.practice,))
        try:
            db.execute("""INSERT INTO chase_communication_event_reviews
                (practice_id,action_id,case_id,source_ref,source_hash,decision,contact_snapshot_id,
                 actor_tenant_id,actor_id,body_hash)
                VALUES (%s,%s,%s,%s,%s,'attribute',%s,%s,%s,%s)""",
                (lane.practice, str(uuid4()), "case-b", source["ref"], source["source_hash"], snap_b,
                 lane.tenant, lane.actor, "a" * 64))
        except psycopg.Error as exc:
            assert exc.sqlstate == "23514", exc
        else:
            pytest.fail("trigger accepted attribution of a shared-number reply")
    assert attribute_rows(lane) == []


def test_inbox_attribution_rejects_a_second_route_that_appears_before_commit(lane):
    bind(lane)
    receive(lane, "sms_inbound", From=SHARED, Body=BODY)
    row = provider_event(lane)
    assert row["case_id"] is None and row["text"] == BODY
    snap = seed_case(lane, case=lane.case, phone=SHARED, observed=now_stamp())
    source = source_from_row("provider", lane, row)
    offered = reviewer(lane).unassigned_cases(event_ref=source["ref"], source_hash=source["source_hash"])
    assert [item["chaseId"] for item in offered["items"]] == [lane.case]
    during_review_insert(lane, lambda: attribute_inbox(lane, lane.case, snap, source))
    assert inbox_item(lane)["reviewState"] == "pending"
    assert_body_absent(lane, lane.case, "case-racer")


def test_chase_attribution_rejects_a_second_route_that_appears_before_commit(lane):
    bind(lane)
    receive(lane, "sms_inbound", From=SHARED, Body=BODY)
    assert provider_event(lane)["case_id"] is None
    snap = bind_current(lane, lane.case, SHARED)
    row = provider_event(lane)
    source = source_from_row("provider", lane, row)
    during_review_insert(lane, lambda: attribute_chase(lane, lane.case, snap, source))
    assert_body_absent(lane, lane.case, "case-racer")


def test_exactly_one_current_route_remains_attributable_from_the_inbox(lane):
    bind(lane)
    receive(lane, "sms_inbound", From=SHARED, Body=BODY)
    row = provider_event(lane)
    assert row["case_id"] is None and row["text"] == BODY
    snap = seed_case(lane, case="case-only", phone=SHARED, observed=now_stamp())
    source = source_from_row("provider", lane, row)
    # Chase review is not an attribution path for a text the webhook left unassigned.
    assert_not_attributed(lane, lambda: attribute_chase(lane, "case-only", snap, source))
    result = attribute_inbox(lane, "case-only", snap, source)
    assert result["receipt"]["decision"] == "attribute"
    assert result["receipt"]["chaseId"] == "case-only"
    assert [case_id for case_id, _decision in attribute_rows(lane)] == ["case-only"]
    assert provider_event(lane)["case_id"] is None
    assigned = review_items(lane, "case-only")
    assert any(item["text"] == BODY and item["reviewState"] == "attributed" for item in assigned)
    history = lane.service.case_view("case-only")
    assert any(event.get("text") == BODY for event in history["events"])
    assert_body_absent(lane, lane.case)
