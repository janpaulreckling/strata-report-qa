"""Holdout end-to-end tests on the three synthetic clients.

Each client has planted errors and valid claims, written down here as the answer key.
Pass criteria (offline, deterministic):
- every planted error is caught with the expected verdict and reason (0 false negatives)
- every valid claim is SUPPORTED (0 false positives)
- every planted data issue is reported by integrity checks

The live Gemini run is opt-in (RUN_LIVE=1 and GEMINI_API_KEY) because LLM output can vary.
"""

from __future__ import annotations

import os

import pytest

from strata_qa.reporter import SYNTHETIC_ROOT, run_client_qa

# Answer key. Keys are substrings that identify a draft claim line.
ANSWER_KEY = {
    "voltgear": {
        "planted": {
            "Google Ads ROAS was 10.40x": ("CONTRADICTED", "VALUE_MISMATCH"),
            "unique total purchases": ("NEEDS_HUMAN_REVIEW", "ATTRIBUTION_DOUBLE_COUNTING"),
        },
        "valid": [
            "Total spend across all channels was $6,893.45",
            "Meta Ads spend was $2,091.71",
            "Google Ads CPC was $0.28",
            "Google Ads spend rose 6.90%",
        ],
        "integrity": {"DUPLICATE_EXACT", "MISSING_DATE"},
    },
    "panelverse": {
        "planted": {
            "Blended CPA dropped by 20%": ("CONTRADICTED", "DIRECTION_MISMATCH"),
            "Paid social spend rose 148.73%": ("NEEDS_HUMAN_REVIEW", "PERIOD_MISMATCH"),
        },
        "valid": [
            "Paid search spend totaled $2,690.54",
            "Paid search CPC was $0.57",
            "Paid social CTR was 0.92%",
        ],
        "integrity": {"PERIOD_MISMATCH", "MISSING_DATE"},
    },
    "kestrel": {
        "planted": {
            "Blended CAC decreased by 18%": ("CONTRADICTED", "DIRECTION_MISMATCH"),
            "Organic webinar pipeline up 35%": ("NEEDS_HUMAN_REVIEW", "UNSUPPORTED_EVIDENCE"),
        },
        "valid": [
            "LinkedIn Ads spend was $4,927.31",
            "Google Search CPC was $0.33",
            "Google Search pipeline totaled $34,983.99",
        ],
        "integrity": set(),  # clean data, no planted data issues
    },
}


@pytest.fixture(scope="module")
def reports():
    return {name: run_client_qa(SYNTHETIC_ROOT / name, mode="offline") for name in ANSWER_KEY}


def _find(report, needle: str):
    matches = [r for r in report.results if needle in r.claim.raw_text]
    assert len(matches) == 1, f"expected exactly one claim containing {needle!r}, got {len(matches)}"
    return matches[0]


@pytest.mark.parametrize("client", list(ANSWER_KEY))
def test_every_planted_error_is_caught(reports, client):
    report = reports[client]
    missed = []
    for needle, (status, reason) in ANSWER_KEY[client]["planted"].items():
        res = _find(report, needle)
        got = (res.status, res.reason.value if res.reason else None)
        if got != (status, reason):
            missed.append(f"{needle!r}: expected {(status, reason)}, got {got}")
    assert not missed, "false negatives:\n" + "\n".join(missed)


@pytest.mark.parametrize("client", list(ANSWER_KEY))
def test_every_valid_claim_passes(reports, client):
    report = reports[client]
    failed = []
    for needle in ANSWER_KEY[client]["valid"]:
        res = _find(report, needle)
        if res.status != "SUPPORTED":
            failed.append(f"{needle!r}: {res.status} {res.reason} {res.explanation}")
    assert not failed, "false positives:\n" + "\n".join(failed)


@pytest.mark.parametrize("client", list(ANSWER_KEY))
def test_every_planted_data_issue_is_reported(reports, client):
    codes = {i.code.value for i in reports[client].integrity_issues}
    missing = ANSWER_KEY[client]["integrity"] - codes
    assert not missing, f"integrity checks missed: {missing}"


def test_clean_client_has_no_integrity_errors(reports):
    assert [i for i in reports["kestrel"].integrity_issues if i.severity == "ERROR"] == []


@pytest.mark.parametrize("client", list(ANSWER_KEY))
def test_approval_gate_is_never_open(reports, client):
    report = reports[client]
    assert report.status == "STATUS: DRAFT — REQUIRES HUMAN APPROVAL"
    assert report.client_ready is False
    assert "STATUS: DRAFT — REQUIRES HUMAN APPROVAL" in report.corrected_draft


def test_corrected_drafts_fix_contradicted_numbers_and_flag_review_items(reports):
    vg = reports["voltgear"].corrected_draft
    assert "Google Ads ROAS was 12.13x this week." in vg
    assert "[NEEDS HUMAN REVIEW: ATTRIBUTION_DOUBLE_COUNTING]" in vg

    pv = reports["panelverse"].corrected_draft
    assert "Blended CPA increased by 9.37% week over week." in pv

    ks = reports["kestrel"].corrected_draft
    assert "Blended CAC increased by 33.86% week over week." in ks
    assert "[NEEDS HUMAN REVIEW: UNSUPPORTED_EVIDENCE]" in ks


def test_offline_mode_is_used_without_api_key(monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    report = run_client_qa(SYNTHETIC_ROOT / "kestrel", mode="auto")
    assert report.extractor == "offline"


@pytest.mark.live
@pytest.mark.skipif(
    not (os.getenv("RUN_LIVE") == "1" and os.getenv("GEMINI_API_KEY")),
    reason="Live Gemini run is opt-in: set RUN_LIVE=1 and GEMINI_API_KEY.",
)
@pytest.mark.parametrize("client", list(ANSWER_KEY))
def test_live_gemini_still_catches_planted_errors(client):
    report = run_client_qa(SYNTHETIC_ROOT / client, mode="live")
    assert report.extractor.startswith("gemini:")
    for needle, (status, reason) in ANSWER_KEY[client]["planted"].items():
        res = _find(report, needle)
        assert (res.status, res.reason.value if res.reason else None) == (status, reason)


# Regression: live run of 2026-12-10. The model put "Blended" into unknown_dimensions, so the verifier
# reported "dimension not present" instead of checking the direction. Scope words must never be dimensions.

class _FakeResponse:
    def __init__(self, text):
        self.text = text


class _FakeModels:
    def __init__(self, payload):
        self._payload = payload

    def generate_content(self, **kwargs):
        return _FakeResponse(self._payload)


class _FakeClient:
    def __init__(self, payload, **_):
        self.models = _FakeModels(payload)


def _live_payload(line: int, raw: str, metric: str, value: float) -> str:
    import json

    return json.dumps([{
        "source_line": line, "raw_text": raw, "metric": metric, "channels": [],
        "claimed_value": value, "claimed_unit": "percent", "comparison": "wow",
        "direction": "decreased", "is_unique_total": False, "unknown_dimensions": ["blended"],
    }])


@pytest.mark.parametrize(
    ("client", "line", "raw", "metric", "value"),
    [
        ("panelverse", 11, "- Blended CPA dropped by 20% week over week.", "cpa", 20.0),
        ("kestrel", 11, "- Blended CAC decreased by 18% week over week.", "cac", 18.0),
    ],
)
def test_live_blended_scope_is_checked_not_treated_as_unknown_dimension(monkeypatch, client, line, raw, metric, value):
    from google import genai

    monkeypatch.setattr(genai, "Client", lambda **kw: _FakeClient(_live_payload(line, raw, metric, value)))
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    report = run_client_qa(SYNTHETIC_ROOT / client, mode="live")
    res = next(r for r in report.results if r.claim.source_line == line)
    assert res.claim.unknown_dimensions == []
    assert (res.status, res.reason.value if res.reason else None) == ("CONTRADICTED", "DIRECTION_MISMATCH")


def test_default_live_model_is_current(monkeypatch):
    from strata_qa.claim_extractor import DEFAULT_GEMINI_MODEL

    monkeypatch.delenv("GEMINI_MODEL", raising=False)
    assert DEFAULT_GEMINI_MODEL == "gemini-3.5-flash-lite"
