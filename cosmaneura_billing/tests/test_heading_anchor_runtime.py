"""Blank-line prefixes must not stall clinical evidence anchoring.

Problem qualification, risk qualification, and diagnosis anchoring each search
the note text before a verbatim quote. These tests are the spec for a linear
search: they fail while that search backtracks across long runs of blank
lines, and they keep requiring the quote to anchor.

The sizes below are smaller than the ad-hoc billing limit. A note of the
maximum accepted length takes the same path.
"""
import base64
import json
import time

import pytest

pytest.importorskip("fastapi")

from fastapi.testclient import TestClient

import cosmaneura_billing.api as api
from cosmaneura_billing.agents.coding import sanitize_facts
from cosmaneura_billing.knowledge.diagnosis_terms import anchor_context
from cosmaneura_billing.llm import MockLLM
from cosmaneura_billing.mdm_problems import qualify_problems
from cosmaneura_billing.mdm_risk import qualify_risk
from cosmaneura_billing.schemas import VisitBundle
from cosmaneura_billing.settings import Settings

PROBLEM_QUOTE = "Hematochezia - refer for diagnostic colonoscopy, FOBT today"
SIGNATURE = "When I eat spicy food, I poop blood"
RISK_QUOTE = "I will prescribe metformin 500 mg daily for diabetes."
_SMALL_LINES = 3_000
_LARGE_LINES = 12_000
_TENANT_ID = "11111111-1111-4111-8111-111111111111"
_PROVIDER_ID = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"


def _note(blank_lines: int, *lines: str) -> str:
    return ("\n" * blank_lines) + "\n".join(lines)


def _bundle(source: str, text: str) -> VisitBundle:
    fields = {"signed_note": "", "transcript": ""}
    fields[source] = text
    return VisitBundle(
        "ADHOC-1", 26, "M", "office_established", "11", **fields,
    )


def _elapsed(action) -> float:
    started = time.perf_counter()
    action()
    return time.perf_counter() - started


def _assert_linear(small: float, large: float) -> None:
    """A fourfold longer blank run stays near linear.

    A linear scan grows by at most four times. The multiline whitespace
    search grows by about sixteen. Six times leaves room for a linear scan
    and still fails the backtracking search. CPU speed changes both samples
    together, so the ratio keeps failing on a faster machine.
    """
    assert small > 0
    growth = large / small
    assert growth < 6, (
        "blank-line prefix stalled the anchor "
        f"({small:.3f}s at {_SMALL_LINES} lines, {large:.3f}s at {_LARGE_LINES}, "
        f"{growth:.1f}x)"
    )


def _problem_events(source: str, quote: str) -> list[dict]:
    # Same shape the offline mock returns for the demo problem, aimed at the
    # source under test. CodingAgent passes this list to qualify_problems.
    return [{
        "name": "Hematochezia",
        "source": source,
        "identity_quote": quote,
        "addressed_quote": quote,
        "status_quote": "",
    }]


def _assert_problem(source: str, quote: str, blank_lines: int) -> float:
    bundle = _bundle(source, _note(blank_lines, quote))

    def run():
        qualified = qualify_problems(_problem_events(source, quote), bundle)
        evidence = qualified.public["events"][0]["evidence"]
        assert {"source": source, "quote": quote} in evidence

    return _elapsed(run)


def _risk_events(source: str, quote: str) -> list[dict]:
    return [{
        "action": "medication_management",
        "subject": "metformin",
        "source": source,
        "action_quote": quote,
        "decision_quote": "",
        "qualification_quote": "",
    }]


def _assert_risk(source: str, quote: str, blank_lines: int) -> float:
    raw = _risk_events(source, quote)
    facts = sanitize_facts({
        "chief_complaint": "",
        "mdm_problem_events": [],
        "mdm_risk_events": raw,
        "mdm_data_events": [],
    })
    bundle = _bundle(source, _note(blank_lines, quote))

    def run():
        qualified = qualify_risk(facts["mdm_risk_events"], bundle)
        evidence = qualified.public["events"][0]["evidence"]
        assert {"source": source, "quote": quote} in evidence

    return _elapsed(run)


def _assert_scales(measure) -> None:
    measure(20)
    _assert_linear(measure(_SMALL_LINES), measure(_LARGE_LINES))


def test_problem_anchor_is_linear_for_a_signed_note():
    _assert_scales(lambda n: _assert_problem("signed_note", PROBLEM_QUOTE, n))


def test_problem_anchor_is_linear_for_a_transcript():
    quote = f"Provider: {PROBLEM_QUOTE}"
    _assert_scales(lambda n: _assert_problem("transcript", quote, n))


def test_risk_anchor_is_linear_for_a_signed_note():
    _assert_scales(lambda n: _assert_risk("signed_note", RISK_QUOTE, n))


def test_risk_anchor_is_linear_for_a_transcript():
    quote = f"Provider: {RISK_QUOTE}"
    _assert_scales(lambda n: _assert_risk("transcript", quote, n))


def test_diagnosis_anchor_is_linear_before_a_verbatim_quote():
    def measure(blank_lines: int) -> float:
        text = _note(blank_lines, PROBLEM_QUOTE, SIGNATURE)

        def run():
            context = anchor_context(SIGNATURE, text)
            assert context is not None and SIGNATURE in context

        return _elapsed(run)

    _assert_scales(measure)


def test_maximum_signed_note_still_reaches_problem_anchoring():
    """The billing field accepts the attack-sized note, and that length is inside the anchor gate."""
    suffix = f"{PROBLEM_QUOTE}\n{SIGNATURE}"
    blank_lines = 250_000 - len(suffix)
    prefixed = _note(blank_lines, PROBLEM_QUOTE, SIGNATURE)
    assert len(prefixed) == 250_000
    assert len(api.ProcessRequest(signedNote=prefixed).signedNote) == 250_000
    # The quote is first, so this checks the length gate without the blank-line search.
    leading = suffix + ("\n" * blank_lines)
    qualified = qualify_problems(
        _problem_events("signed_note", PROBLEM_QUOTE),
        _bundle("signed_note", leading),
    )
    assert {"source": "signed_note", "quote": PROBLEM_QUOTE} in (
        qualified.public["events"][0]["evidence"]
    )


def _provider_header() -> dict[str, str]:
    payload = {
        "auth_typ": "aad",
        "claims": [
            {"typ": "oid", "val": _PROVIDER_ID},
            {"typ": "tid", "val": _TENANT_ID},
            {"typ": "roles", "val": "Provider"},
        ],
    }
    encoded = base64.b64encode(json.dumps(payload).encode()).decode()
    return {"X-MS-CLIENT-PRINCIPAL": encoded}


def _evidence_quotes(body: dict) -> list[str]:
    quotes = []
    for row in body["captured"] + body["declined"]:
        for item in row.get("evidence") or []:
            quotes.append(item["quote"])
    return quotes


def test_provider_billing_request_anchors_without_stalling(tmp_path):
    """POST /api/billing as a provider, the route the blank-line note reaches."""
    settings = Settings(
        environment="test",
        auth_mode="container_apps",
        entra_tenant_id=_TENANT_ID,
        practice_id="practice-test",
        cpt_auto_fetch=False,
        feedback_path=str(tmp_path / "feedback.jsonl"),
    )
    client = TestClient(api.create_app(
        settings=settings, frontend_dist=tmp_path / "missing-frontend",
    ))
    headers = _provider_header()
    # The offline mock emits the problem and diagnosis quotes only when this
    # sentence is in the documentation it is given.
    assert MockLLM.supports(SIGNATURE)

    def measure(blank_lines: int) -> float:
        note = _note(blank_lines, PROBLEM_QUOTE, SIGNATURE)
        started = time.perf_counter()
        response = client.post(
            "/api/billing",
            json={"encounterId": "ADHOC-1", "signedNote": note},
            headers=headers,
        )
        elapsed = time.perf_counter() - started
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["inferenceMode"] == "mock"
        assert body["degraded"] is None
        assert SIGNATURE in _evidence_quotes(body)
        return elapsed

    _assert_scales(measure)
