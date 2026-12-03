"""Staff case picker must not return stored operational patient references.

The unassigned-text case list is the same staff surface as the chase worklist
and contact task. Those endpoints replace an operational patient reference
with a generic label. This test drives the signed inbound callback and the
authenticated case-list route, then requires every returned label to match
that redacted label. It fails while the case list copies chase_items.patient_ref
into patientLabel.

Not covered here: the React option text, which renders patientLabel from this
response and has no second lookup; the unused SQLite communications store.
"""
from uuid import uuid4

import psycopg
from fastapi.testclient import TestClient
import pytest

from test_chase_communications_postgres import seed_case
from test_communications_runtime import DSN, callback, lane, schema as foundation_schema
from test_communications_unassigned import UNKNOWN, inbound
from test_security import _auth_headers

pytestmark = pytest.mark.skipif(not DSN, reason="disposable runtime PostgreSQL is not configured")
BASE = "/api/chase/communications"
OTHER_PHONE = "+12025550188"
REDACTED_LABEL = "Patient record"


@pytest.fixture(scope="module", autouse=True)
def schema(foundation_schema):
    with psycopg.connect(DSN) as db:
        assert "test" in db.info.dbname
        assert db.execute(
            "SELECT to_regclass('public.chase_communication_unassigned_sources')"
        ).fetchone()[0]


def _staff(lane, roles):
    user_id = str(uuid4())
    with psycopg.connect(DSN) as db:
        db.execute(
            "INSERT INTO users(tenant_id,user_id) VALUES (%s,%s)",
            (lane.tenant, user_id),
        )
        db.execute(
            """INSERT INTO practice_memberships(practice_id,tenant_id,user_id,roles)
               VALUES (%s,%s,%s,%s)""",
            (lane.practice, lane.tenant, user_id, list(roles)),
        )
    return _auth_headers(user_id=user_id, tenant_id=lane.tenant, roles=roles)


def _retarget(lane, chase_id, patient_ref, state):
    with psycopg.connect(DSN) as db:
        updated = db.execute(
            """UPDATE chase_items SET patient_ref=%s, state=%s
                WHERE practice_id=%s AND chase_id=%s""",
            (patient_ref, state, lane.practice, chase_id),
        ).rowcount
    assert updated == 1


def _later_route(lane, chase_id, phone):
    snapshot = str(uuid4())
    with psycopg.connect(DSN) as db:
        db.execute(
            """INSERT INTO chase_contact_snapshots(practice_id,contact_snapshot_id,chase_id,source_system,
                   source_version,observed_at,verified_at,verification_method)
               VALUES (%s,%s,%s,'synthetic-test','2','2021-01-01T00:00:00Z','2021-01-01T00:00:00Z',
                       'authoritative_source')""",
            (lane.practice, snapshot, chase_id),
        )
        db.execute(
            """INSERT INTO chase_contact_routes(practice_id,contact_snapshot_id,channel,destination,consent_status)
               VALUES (%s,%s,'sms',%s,'unknown')""",
            (lane.practice, snapshot, phone),
        )


def _case_pages(client, headers, item):
    pages = []
    cursor = None
    for _ in range(3):
        body = {"eventRef": item["ref"], "sourceHash": item["sourceHash"], "limit": 20}
        if cursor:
            body["cursor"] = cursor
        response = client.post(BASE + "/unassigned-text-cases", headers=headers, json=body)
        assert response.status_code == 200, response.text
        page = response.json()
        pages.append((page, response.text))
        if not page["hasMore"]:
            return pages
        cursor = page["nextCursor"]
    pytest.fail("case list did not terminate")


def _labels_for(client, headers, chase_ids):
    worklist = client.post("/api/chase/worklist", headers=headers, json={})
    assert worklist.status_code == 200, worklist.text
    listed = {row["chaseId"]: row["patientLabel"] for row in worklist.json()["rows"]}
    labels = {}
    task_text = []
    for chase_id in chase_ids:
        task = client.post("/api/chase/task", headers=headers, json={"chaseId": chase_id})
        assert task.status_code == 200, task.text
        task_text.append(task.text)
        labels[chase_id] = task.json()["patientLabel"]
        if chase_id in listed:
            assert listed[chase_id] == task.json()["patientLabel"]
    return labels, worklist.text, "".join(task_text)


def test_unassigned_case_list_hides_operational_patient_references(lane):
    """A billing staff member opening a matching text must not receive chart references."""
    long_ref = "OPERATIONALREF-LONG-" + ("Z" * 180)
    assert len(long_ref) > 160
    offered = {}
    for index in range(21):
        chase_id = f"label-{index:02d}"
        if index == 0:
            patient_ref, state = "OPERATIONALREF-CLOSED-44109", "verified_closed"
        elif index == 1:
            patient_ref, state = long_ref, "in_progress"
        elif index == 2:
            patient_ref, state = "OPERATIONALREF-SCHED-20260817", "needs_review"
        else:
            patient_ref, state = f"OPERATIONALREF-PAGE-{index:02d}", "detected"
        seed_case(lane, case=chase_id, phone=UNKNOWN, consent="unknown", observed="2020-01-01T00:00:00Z")
        _retarget(lane, chase_id, patient_ref, state)
        offered[chase_id] = patient_ref
    seed_case(lane, case="label-stale", phone=UNKNOWN, consent="unknown", observed="2019-01-01T00:00:00Z")
    _retarget(lane, "label-stale", "OPERATIONALREF-STALE-PRIOR", "in_progress")
    _later_route(lane, "label-stale", OTHER_PHONE)
    seed_case(lane, case="label-other", phone=OTHER_PHONE, consent="unknown", observed="2020-01-01T00:00:00Z")
    _retarget(lane, "label-other", "OPERATIONALREF-OTHER-PHONE", "in_progress")
    hidden = {
        "label-stale": "OPERATIONALREF-STALE-PRIOR",
        "label-other": "OPERATIONALREF-OTHER-PHONE",
    }
    forbidden = [long_ref, long_ref[:160], *hidden.values(), *(
        ref for ref in offered.values() if ref != long_ref
    )]

    billing = _staff(lane, ("BillingStaff",))
    provider = _staff(lane, ("Provider",))
    with TestClient(lane.app) as client, TestClient(lane.callbacks) as callbacks:
        item = inbound(client, callbacks, lane, Body="Synthetic reply from a shared phone")
        inbox = client.post(
            BASE + "/unassigned-texts", headers=billing,
            json={"state": "pending", "limit": 50},
        )
        assert inbox.status_code == 200, inbox.text
        assert all(token not in inbox.text for token in forbidden)
        denied = client.post(
            BASE + "/unassigned-text-cases", headers=provider,
            json={"eventRef": item["ref"], "sourceHash": item["sourceHash"], "limit": 20},
        )
        assert denied.status_code == 403

        for headers in (billing, lane.headers):
            pages = _case_pages(client, headers, item)
            rows = [row for page, _text in pages for row in page["items"]]
            blob = "".join(text for _page, text in pages)
            assert [row["chaseId"] for row in rows] == sorted(offered)
            assert pages[0][0]["hasMore"] is True and len(pages) == 2
            labels, worklist_text, task_text = _labels_for(client, headers, offered)
            for row in rows:
                assert row["patientLabel"] == labels[row["chaseId"]] == REDACTED_LABEL
                assert row["patientLabel"] != offered[row["chaseId"]][:160]
            for token in forbidden:
                assert token not in blob
                assert token not in worklist_text
                assert token not in task_text
            assert "label-stale" not in blob and "label-other" not in blob
            assert all(row["chaseId"] in offered for row in rows)
    assert lane.vendor.requests == []
