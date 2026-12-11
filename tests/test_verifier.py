"""Tolerance boundaries, direction flips, attribution guardrail, unsupported-claim detection,
and the offline claim parser that feeds the verifier."""

from __future__ import annotations

import datetime as dt

import pytest

from strata_qa.claim_extractor import extract_offline, parse_bullet
from strata_qa.ingestion import rows_to_frame
from strata_qa.integrity import run_integrity
from strata_qa.models import CampaignRow, Claim, ReasonCode
from strata_qa.verifier import Tolerance, build_context, verify_claim

BASE = dt.date(2026, 11, 23)


def row(day: int, *, channel: str, campaign: str = "X1", spend=10.0, clicks=10.0, impressions=100.0,
        conversions=1.0, revenue=0.0, new_customers=None, deduplicated=False, line=None) -> CampaignRow:
    return CampaignRow(
        date=BASE + dt.timedelta(days=day),
        channel=channel,
        campaign_id=campaign,
        spend=spend,
        impressions=impressions,
        clicks=clicks,
        conversions=conversions,
        revenue=revenue,
        new_customers=new_customers,
        currency="USD",
        deduplicated=deduplicated,
        source_file=f"{channel}.csv",
        source_line=line or (day + 2),
    )


def make_context(rows: list[CampaignRow], known=None):
    integrity = run_integrity(rows_to_frame(rows))
    return build_context(integrity, known or {r.channel for r in rows})


def fortnight(channel: str, prior_spend: float, current_spend: float, *, prior_conv=1.0, current_conv=1.0,
              deduplicated=False, skip_prior=()):
    rows = []
    for d in range(7):
        if d in skip_prior:
            continue
        rows.append(row(d, channel=channel, spend=prior_spend / 7, conversions=prior_conv / 7,
                        clicks=10.0, deduplicated=deduplicated))
    for d in range(7, 14):
        rows.append(row(d, channel=channel, spend=current_spend / 7, conversions=current_conv / 7,
                        clicks=10.0, deduplicated=deduplicated))
    return rows


def claim(**kwargs) -> Claim:
    base = dict(claim_id="C01", source_line=1, raw_text="t", metric=None, channels=[], claimed_value=None,
                claimed_unit=None, comparison="none", direction=None, is_unique_total=False,
                unknown_dimensions=[], extractor="test")
    base.update(kwargs)
    return Claim(**base)


# ---------------------------------------------------------------- tolerance

@pytest.mark.parametrize(
    ("claimed", "expected", "ok"),
    [
        (100.5, 100.0, True),    # exactly +0.5% relative: inside (inclusive)
        (99.5, 100.0, True),     # exactly -0.5% relative
        (100.51, 100.0, False),  # just outside
        (0.505, 0.5, True),      # absolute 0.01 wins for small values
        (0.52, 0.5, False),      # 0.02 apart, beyond both bounds
        (0.51, 0.5, True),       # exactly 0.01 absolute: inclusive
    ],
)
def test_tolerance_boundaries(claimed, expected, ok):
    assert Tolerance().matches(claimed, expected) is ok


def test_tolerance_is_configurable():
    assert Tolerance(relative=0.05).matches(104.0, 100.0)
    assert not Tolerance(relative=0.001, absolute=0.0).matches(100.2, 100.0)


# ---------------------------------------------------------------- level claims

def test_level_claim_supported_within_rounding():
    rows = [row(d, channel="google_ads", spend=10.0, clicks=4.0, impressions=100.0, conversions=1.0)
            for d in range(14)]
    ctx = make_context(rows)
    res = verify_claim(claim(metric="cpc", channels=["google_ads"], claimed_value=2.5, claimed_unit="currency"), ctx)
    assert res.status == "SUPPORTED"
    assert res.expected_value == pytest.approx(2.5)


def test_level_claim_contradicted_outside_tolerance_with_lineage():
    rows = [row(d, channel="google_ads", spend=10.0, clicks=4.0, impressions=100.0, conversions=1.0,
                revenue=40.0) for d in range(14)]
    ctx = make_context(rows)
    res = verify_claim(claim(metric="roas", channels=["google_ads"], claimed_value=3.8, claimed_unit="ratio"), ctx)
    assert res.status == "CONTRADICTED"
    assert res.reason == ReasonCode.VALUE_MISMATCH
    assert res.expected_value == pytest.approx(4.0)
    assert any(line.startswith("sources=") and "google_ads.csv" in line for line in res.lineage)


def test_ctr_percent_claim_is_compared_in_percent():
    rows = [row(d, channel="meta_ads", clicks=2.0, impressions=100.0) for d in range(14)]
    ctx = make_context(rows)
    assert verify_claim(claim(metric="ctr", channels=["meta_ads"], claimed_value=2.0, claimed_unit="percent"),
                        ctx).status == "SUPPORTED"
    assert verify_claim(claim(metric="ctr", channels=["meta_ads"], claimed_value=0.02, claimed_unit="percent"),
                        ctx).status == "CONTRADICTED"


def test_zero_denominator_is_not_computable_not_zero():
    rows = [row(d, channel="meta_ads", clicks=0.0) for d in range(14)]
    ctx = make_context(rows)
    res = verify_claim(claim(metric="cpc", channels=["meta_ads"], claimed_value=0.0, claimed_unit="currency"), ctx)
    assert res.status == "NEEDS_HUMAN_REVIEW"
    assert res.reason == ReasonCode.NOT_COMPUTABLE


# ---------------------------------------------------------------- direction flips

def test_direction_flip_is_contradicted_regardless_of_magnitude():
    rows = fortnight("google_ads", prior_spend=700.0, current_spend=770.0)  # +10%
    ctx = make_context(rows)
    tiny_claim = claim(metric="spend", channels=["google_ads"], comparison="wow", direction="decreased",
                       claimed_value=0.1, claimed_unit="percent")
    res = verify_claim(tiny_claim, ctx)
    assert res.status == "CONTRADICTED"
    assert res.reason == ReasonCode.DIRECTION_MISMATCH
    assert res.expected_value == pytest.approx(10.0)


def test_correct_direction_and_value_is_supported():
    rows = fortnight("google_ads", prior_spend=700.0, current_spend=770.0)
    ctx = make_context(rows)
    res = verify_claim(claim(metric="spend", channels=["google_ads"], comparison="wow", direction="increased",
                             claimed_value=10.0, claimed_unit="percent"), ctx)
    assert res.status == "SUPPORTED"


def test_wrong_magnitude_same_direction_is_value_mismatch():
    rows = fortnight("google_ads", prior_spend=700.0, current_spend=770.0)
    ctx = make_context(rows)
    res = verify_claim(claim(metric="spend", channels=["google_ads"], comparison="wow", direction="increased",
                             claimed_value=25.0, claimed_unit="percent"), ctx)
    assert res.status == "CONTRADICTED"
    assert res.reason == ReasonCode.VALUE_MISMATCH


def test_ratio_wow_direction_flip_is_contradicted_even_when_totals_would_need_review():
    # Prior period has only 3 observed days; CPA is a ratio, so it is still checkable.
    rows = fortnight("paid_social", prior_spend=3 * 10.0, current_spend=7 * 10.0, skip_prior=(0, 1, 2, 3))
    ctx = make_context(rows)
    assert ctx.period_mismatch
    res = verify_claim(claim(metric="cpa", channels=["paid_social"], comparison="wow", direction="decreased",
                             claimed_value=20.0, claimed_unit="percent"), ctx)
    assert res.status == "CONTRADICTED"
    assert res.reason == ReasonCode.DIRECTION_MISMATCH


def test_wow_on_absolute_total_with_period_mismatch_needs_review():
    rows = fortnight("paid_social", prior_spend=30.0, current_spend=70.0, skip_prior=(0, 1, 2, 3))
    ctx = make_context(rows)
    res = verify_claim(claim(metric="spend", channels=["paid_social"], comparison="wow", direction="increased",
                             claimed_value=148.0, claimed_unit="percent"), ctx)
    assert res.status == "NEEDS_HUMAN_REVIEW"
    assert res.reason == ReasonCode.PERIOD_MISMATCH


# ---------------------------------------------------------------- attribution guardrail

def test_unique_total_summing_non_deduplicated_platforms_needs_review():
    rows = fortnight("meta_ads", 70, 70, prior_conv=7, current_conv=14) + \
        fortnight("google_ads", 70, 70, prior_conv=7, current_conv=14)
    ctx = make_context(rows)
    res = verify_claim(claim(metric="conversions", channels=["google_ads", "meta_ads"], is_unique_total=True,
                             claimed_value=28.0, claimed_unit="number"), ctx)
    assert res.status == "NEEDS_HUMAN_REVIEW"
    assert res.reason == ReasonCode.ATTRIBUTION_DOUBLE_COUNTING


def test_unique_total_over_overall_scope_with_two_platforms_needs_review():
    rows = fortnight("meta_ads", 70, 70, current_conv=14) + fortnight("google_ads", 70, 70, current_conv=14)
    ctx = make_context(rows)
    res = verify_claim(claim(metric="conversions", channels=[], is_unique_total=True, claimed_value=28.0,
                             claimed_unit="number"), ctx)
    assert res.reason == ReasonCode.ATTRIBUTION_DOUBLE_COUNTING


def test_unique_total_is_allowed_when_source_is_deduplicated():
    rows = fortnight("meta_ads", 70, 70, current_conv=14, deduplicated=True) + \
        fortnight("google_ads", 70, 70, current_conv=14, deduplicated=True)
    ctx = make_context(rows)
    total = ctx.metrics((), "current").conversions
    res = verify_claim(claim(metric="conversions", channels=[], is_unique_total=True, claimed_value=total,
                             claimed_unit="number"), ctx)
    assert res.status == "SUPPORTED"


def test_unique_total_on_single_platform_is_not_an_attribution_issue():
    rows = fortnight("meta_ads", 70, 70, current_conv=14)
    ctx = make_context(rows)
    res = verify_claim(claim(metric="conversions", channels=["meta_ads"], is_unique_total=True,
                             claimed_value=14.0, claimed_unit="number"), ctx)
    assert res.status == "SUPPORTED"


# ---------------------------------------------------------------- unsupported evidence

def test_metric_absent_from_csvs_is_unsupported_evidence():
    rows = fortnight("meta_ads", 70, 70)  # no new_customers column values
    ctx = make_context(rows)
    res = verify_claim(claim(metric="cac", channels=["meta_ads"], claimed_value=50.0, claimed_unit="currency"), ctx)
    assert res.status == "NEEDS_HUMAN_REVIEW"
    assert res.reason == ReasonCode.UNSUPPORTED_EVIDENCE


def test_unknown_dimension_is_unsupported_evidence():
    rows = fortnight("meta_ads", 70, 70)
    ctx = make_context(rows)
    res = verify_claim(claim(metric="pipeline_usd", unknown_dimensions=["organic", "webinar"],
                             comparison="wow", direction="increased", claimed_value=35.0, claimed_unit="percent"),
                       ctx)
    assert res.status == "NEEDS_HUMAN_REVIEW"
    assert res.reason == ReasonCode.UNSUPPORTED_EVIDENCE
    assert "organic, webinar" in res.explanation


def test_unknown_channel_is_unsupported_evidence():
    rows = fortnight("meta_ads", 70, 70)
    ctx = make_context(rows)
    res = verify_claim(claim(metric="spend", channels=["tiktok_ads"], claimed_value=10.0, claimed_unit="currency"),
                       ctx)
    assert res.reason == ReasonCode.UNSUPPORTED_EVIDENCE


def test_unrecognized_metric_is_unsupported_evidence():
    rows = fortnight("meta_ads", 70, 70)
    ctx = make_context(rows)
    res = verify_claim(claim(metric=None, claimed_value=3.0), ctx)
    assert res.status == "NEEDS_HUMAN_REVIEW"
    assert res.reason == ReasonCode.UNSUPPORTED_EVIDENCE


# ---------------------------------------------------------------- offline parser

def test_parser_reads_direction_value_and_wow():
    c = parse_bullet("PanelVerse CPA dropped by 20% week over week.", 5, 1)
    assert c is not None
    assert c.metric == "cpa"
    assert c.direction == "decreased"
    assert c.claimed_value == 20.0
    assert c.claimed_unit == "percent"
    assert c.comparison == "wow"


def test_parser_reads_currency_ratio_and_channel():
    c = parse_bullet("Google Ads ROAS was 3.80x this week.", 2, 1)
    assert c.metric == "roas" and c.claimed_value == 3.8 and c.claimed_unit == "ratio"
    assert c.channels == ["google_ads"]
    c2 = parse_bullet("Paid search CPC was $0.57 this week.", 3, 2)
    assert c2.metric == "cpc" and c2.claimed_value == 0.57 and c2.claimed_unit == "currency"
    assert c2.channels == ["paid_search"]


def test_parser_handles_thousands_separators():
    c = parse_bullet("Total spend across all channels was $6,893.45 last week.", 1, 1)
    assert c.claimed_value == 6893.45 and c.channels == []


def test_parser_flags_unique_total_across_two_platforms():
    c = parse_bullet("Across Meta Ads and Google Ads we delivered 794 unique total purchases this week.", 1, 1)
    assert c.is_unique_total is True
    assert sorted(c.channels) == ["google_ads", "meta_ads"]
    assert c.metric == "conversions"


def test_parser_detects_unknown_dimensions():
    c = parse_bullet("Organic webinar pipeline rose 35% week over week.", 1, 1)
    assert c.unknown_dimensions == ["organic", "webinar"]
    assert c.direction == "increased"


def test_parser_ignores_bullets_without_facts_and_non_bullets():
    text = "# Heading\n\nSome prose with 3 numbers 1 2 3.\n- We are very happy with progress.\n- CPC was $1.00."
    claims = extract_offline(text)
    assert len(claims) == 1
    assert claims[0].source_line == 5
    assert claims[0].claim_id == "C01"


def test_parser_returns_none_for_plain_statement():
    assert parse_bullet("The team met on Tuesday.", 1, 1) is None


# ---------------------------------------------------------------- live path, exercised with a fake client

class _FakeResponse:
    def __init__(self, text: str):
        self.text = text


class _FakeModels:
    def __init__(self, payload: str | None = None, error: Exception | None = None):
        self._payload = payload
        self._error = error

    def generate_content(self, **kwargs):
        if self._error is not None:
            raise self._error
        return _FakeResponse(self._payload or "[]")


class _FakeClient:
    def __init__(self, payload=None, error=None, **_):
        self.models = _FakeModels(payload, error)


_LIVE_PAYLOAD = """[
  {"source_line": 3, "raw_text": "Google Ads ROAS was 10.40x this week.", "metric": "roas",
   "channels": ["google_ads"], "claimed_value": 10.4, "claimed_unit": "ratio", "comparison": "none",
   "direction": null, "is_unique_total": false, "unknown_dimensions": []},
  {"source_line": 4, "raw_text": "Time on site rose 9%.", "metric": "time_on_site", "channels": [],
   "claimed_value": 9.0, "claimed_unit": "percent", "comparison": "wow", "direction": "sideways",
   "is_unique_total": false, "unknown_dimensions": []}
]"""


def test_live_extractor_maps_json_onto_closed_vocabulary(monkeypatch):
    from google import genai

    from strata_qa import claim_extractor

    monkeypatch.setattr(genai, "Client", lambda **kw: _FakeClient(payload=_LIVE_PAYLOAD))
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    outcome = claim_extractor.extract_claims("- x", known_channels=["google_ads"], mode="live")
    assert outcome.extractor.startswith("gemini:")
    assert [c.source_line for c in outcome.claims] == [3, 4]
    roas, unknown = outcome.claims
    assert roas.metric == "roas" and roas.claimed_value == 10.4 and roas.channels == ["google_ads"]
    # Values outside the closed vocabulary are dropped to None, so the verifier flags them.
    assert unknown.metric is None
    assert unknown.direction is None
    assert unknown.claimed_unit == "percent"


def test_auto_mode_falls_back_to_offline_when_live_call_fails(monkeypatch):
    from google import genai

    from strata_qa import claim_extractor

    monkeypatch.setattr(genai, "Client", lambda **kw: _FakeClient(error=RuntimeError("quota exceeded")))
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    outcome = claim_extractor.extract_claims("- Google Ads CPC was $0.28 this week.", known_channels=[],
                                             mode="auto")
    assert outcome.extractor == "offline (fallback)"
    assert any("quota" in n or "RuntimeError" in n for n in outcome.notes)
    assert outcome.claims[0].metric == "cpc"


def test_live_mode_without_key_raises(monkeypatch):
    from strata_qa import claim_extractor

    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    with pytest.raises(RuntimeError, match="GEMINI_API_KEY"):
        claim_extractor.extract_claims("- CPC was $1.00.", known_channels=[], mode="live")
