"""Budget for the diagnosis-heading scan.

A signed-in provider can post a note whose text before a quoted diagnosis is a
long run of blank lines. ``anchor_context`` searches that prefix with a
multiline pattern whose first quantifier matches every remaining newline and
then gives it back one character at a time. The work grows with the square of
the run, and the search holds the interpreter lock for the whole call.

These budget tests fail while that search is in place. They pass when the same
calls finish inside the budget and still return the same anchor text. The small
heading cases lock that contract; they are already cheap because a real heading
lets the current pattern succeed on the first attempt.

Measured on CPython 3.12.3 at this commit, ``anchor_context`` on a unique quote
after N newlines and no heading took about 0.033s, 0.13s, and 0.53s for
N = 1_000, 2_000, and 4_000. N = 20_000 is therefore well over a second, and
still far under the 250_000-character note the ad-hoc billing request accepts.

Not covered here: ``mdm_problems._anchor`` and ``mdm_risk._anchor`` use the same
leading-whitespace multiline shape, but only after their own quote is found.
The mock extraction quotes those paths search for are absent from this note, so
this request never reaches them.
"""
from __future__ import annotations

import time

import pytest

pytest.importorskip("fastapi")

from fastapi.testclient import TestClient

import cosmaneura_billing.api as api
from cosmaneura_billing.agents.coding import CodingAgent
from cosmaneura_billing.agents.ta4h_coding import TA4HCodingAgent
from cosmaneura_billing.knowledge.diagnosis_terms import anchor_context
from cosmaneura_billing.knowledge.icd10_ccsr import ICD10CCSR
from cosmaneura_billing.llm import MockLLM
from cosmaneura_billing.schemas import CodeKind, VisitBundle
from cosmaneura_billing.settings import Settings
from cosmaneura_billing.ta4h import HealthEntity

# Square of this run is the failure mode; a line scan of it is noise.
BLANK_LINES = 20_000
BUDGET_SECONDS = 1.0
QUOTE = "When I eat spicy food, I poop blood"


def _elapsed(fn):
    started = time.perf_counter()
    value = fn()
    return time.perf_counter() - started, value


def _note(newlines: int, *, heading: str = "") -> str:
    prefix = ("\n" * newlines) + (f"{heading}\n" if heading else "")
    return prefix + QUOTE


def _bundle(**fields) -> VisitBundle:
    base = dict(
        encounter_id="ADHOC-1", patient_age=26, patient_sex="male",
        encounter_type="office_established", place_of_service="11",
    )
    base.update(fields)
    return VisitBundle(**base)


@pytest.fixture(scope="module")
def kb():
    catalog = ICD10CCSR()
    # First resolution pays for a lazy terminology index. Keep that out of the budget.
    CodingAgent(MockLLM(), catalog).run(_bundle(signed_note=QUOTE))
    return catalog


def test_blank_line_prefix_anchor_finishes_and_keeps_the_quote():
    elapsed, context = _elapsed(lambda: anchor_context(QUOTE, _note(BLANK_LINES)))
    assert elapsed < BUDGET_SECONDS
    assert context == QUOTE


@pytest.mark.parametrize("heading", [
    "History:",
    "HPI:",
    "Assessment and plan:",
    "Family history:",
    "FHx:",
    "PMH:",
    "Social history",
])
def test_section_heading_still_frames_the_quote(heading):
    context = anchor_context(QUOTE, f"{heading}\n{QUOTE}")
    assert context == f"{heading} {QUOTE}"


@pytest.mark.parametrize("field", ["signed_note", "transcript", "intake_text"])
def test_coding_agent_anchors_a_blank_line_prefix_in_every_source(kb, field):
    agent = CodingAgent(MockLLM(), kb)
    elapsed, suggestions = _elapsed(
        lambda: agent.run(_bundle(**{field: _note(BLANK_LINES)}))
    )
    assert elapsed < BUDGET_SECONDS
    diagnosis = next(
        item for item in suggestions
        if item.kind == CodeKind.ICD10 and item.evidence
        and item.evidence[0].quote == QUOTE
    )
    assert diagnosis.code == "K62.5"
    assert diagnosis.evidence[0].source == field


def test_secondary_coding_agent_anchors_the_same_blank_line_prefix():
    class _Code:
        code = "K62.5"
        description = "Hemorrhage of anus and rectum"
        ccsr_category = "SYM"
        ccsr_description = "Gastrointestinal signs and symptoms"

    class _Catalog:
        def __init__(self):
            self.contexts = []

        def get(self, linked):
            return _Code() if linked == "K62.5" else None

        def is_active(self, code):
            return code == "K62.5"

        def find_by_description(self, *_args, **_kwargs):
            return []

        def supports(self, code, context):
            self.contexts.append(context)
            return code == "K62.5"

    class _Client:
        mode = "fixture"

        def analyze(self, documents):
            text = documents["signed_note"]
            offset = text.find(QUOTE)
            return {"signed_note": [HealthEntity(
                text=QUOTE, category="Diagnosis", offset=offset, length=len(QUOTE),
                source="signed_note", confidence=0.91, name="Rectal hemorrhage",
                links={"ICD10CM": "K62.5"},
            )]}

    catalog = _Catalog()
    note = _note(BLANK_LINES)
    elapsed, (_facts, suggestions) = _elapsed(lambda: TA4HCodingAgent(_Client(), catalog).run(
        _bundle(signed_note=note)
    ))
    assert elapsed < BUDGET_SECONDS
    assert catalog.contexts == [QUOTE]
    assert suggestions and suggestions[0].code == "K62.5"
    assert suggestions[0].evidence[0].quote == QUOTE
    assert suggestions[0].evidence[0].source == "signed_note"


def _app(tmp_path, roles):
    settings = Settings(
        environment="test",
        practice_id="heading-redos",
        auth_mode="disabled",
        development_roles=roles,
        azure_openai_enabled=False,
        azure_openai_synthetic_only=False,
        azure_language_enabled=False,
        azure_language_shadow_enabled=False,
        preferences_enabled=False,
        cpt_auto_fetch=False,
        feedback_path=str(tmp_path / "feedback.jsonl"),
        access_audit_path=str(tmp_path / "audit.jsonl"),
    )
    return api.create_app(settings=settings, frontend_dist=tmp_path / "missing-frontend")


def test_provider_adhoc_billing_anchors_a_blank_line_note(tmp_path):
    with TestClient(_app(tmp_path, ("Provider",))) as client:
        warmup = client.post("/api/billing", json={
            "encounterId": "ADHOC-WARM", "signedNote": QUOTE,
        })
        assert warmup.status_code == 200
        started = time.perf_counter()
        response = client.post("/api/billing", json={
            "encounterId": "ADHOC-BLANK",
            "signedNote": _note(BLANK_LINES),
        })
        elapsed = time.perf_counter() - started
    assert elapsed < BUDGET_SECONDS
    assert response.status_code == 200
    body = response.json()
    assert QUOTE in response.text
    assert "K62.5" in response.text
    assert body["encounterId"] == "ADHOC-BLANK"


def test_billing_staff_cannot_post_adhoc_billing(tmp_path):
    with TestClient(_app(tmp_path, ("BillingStaff",))) as client:
        response = client.post("/api/billing", json={
            "encounterId": "ADHOC-STAFF", "signedNote": QUOTE,
        })
    assert response.status_code == 403
