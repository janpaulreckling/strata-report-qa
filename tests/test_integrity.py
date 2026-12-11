"""Duplicates, missing dates, period mismatch, currency mismatch, invalid values, ingestion."""

from __future__ import annotations

import datetime as dt

from strata_qa.ingestion import read_campaign_csv, rows_to_frame
from strata_qa.integrity import run_integrity
from strata_qa.metrics import compute_metric_set
from strata_qa.models import CampaignRow, ReasonCode

BASE = dt.date(2026, 11, 23)


def row(day: int, *, channel="meta_ads", campaign="M1", spend=10.0, clicks=5.0, impressions=100.0,
        conversions=1.0, revenue=20.0, currency="USD", line=None) -> CampaignRow:
    return CampaignRow(
        date=BASE + dt.timedelta(days=day),
        channel=channel,
        campaign_id=campaign,
        spend=spend,
        impressions=impressions,
        clicks=clicks,
        conversions=conversions,
        revenue=revenue,
        currency=currency,
        deduplicated=False,
        source_file=f"{channel}.csv",
        source_line=line or (day + 2),
    )


def full_fortnight(channel="meta_ads") -> list[CampaignRow]:
    return [row(d, channel=channel) for d in range(14)]


def codes(result) -> list[ReasonCode]:
    return [i.code for i in result.issues]


def test_exact_duplicate_is_warning_and_removed_before_metrics():
    rows = full_fortnight()
    dup = row(13)  # identical content, same source line -> exact duplicate
    result = run_integrity(rows_to_frame(rows + [dup]))
    exact = [i for i in result.issues if i.code == ReasonCode.DUPLICATE_EXACT]
    assert len(exact) == 1
    assert exact[0].severity == "WARNING"
    assert len(result.frame) == 14
    assert compute_metric_set(result.frame).spend == 140.0  # not 150: the duplicate is gone


def test_key_duplicate_with_different_values_is_error_and_first_is_kept():
    rows = full_fortnight()
    conflict = row(13, spend=999.0, line=99)  # same date/channel/campaign, different spend
    result = run_integrity(rows_to_frame(rows + [conflict]))
    key = [i for i in result.issues if i.code == ReasonCode.DUPLICATE_KEY_CONFLICT]
    assert len(key) == 1 and key[0].severity == "ERROR"
    assert compute_metric_set(result.frame).spend == 140.0


def test_missing_day_per_channel_is_detected_with_its_date():
    rows = [r for r in full_fortnight("amazon_retail") if (r.date - BASE).days != 9]  # drop 2 Dec
    rows += full_fortnight("google_ads")
    result = run_integrity(rows_to_frame(rows))
    missing = [i for i in result.issues if i.code == ReasonCode.MISSING_DATE]
    assert len(missing) == 1
    assert missing[0].channel == "amazon_retail"
    assert missing[0].evidence == ["2026-12-02"]
    assert "6 of 7 days" in missing[0].message


def test_period_mismatch_when_prior_has_three_days():
    rows = [r for r in full_fortnight() if (r.date - BASE).days not in (0, 1, 2, 3)]
    result = run_integrity(rows_to_frame(rows))
    mismatch = [i for i in result.issues if i.code == ReasonCode.PERIOD_MISMATCH]
    assert len(mismatch) == 1
    assert mismatch[0].severity == "ERROR"
    assert "7 observed days" in mismatch[0].message and "prior period has 3" in mismatch[0].message
    assert result.period_mismatch is True


def test_no_period_mismatch_on_complete_data():
    result = run_integrity(rows_to_frame(full_fortnight()))
    assert ReasonCode.PERIOD_MISMATCH not in codes(result)
    assert result.period_mismatch is False


def test_currency_mismatch_is_flagged():
    rows = full_fortnight() + [row(3, channel="google_ads", campaign="G9", currency="EUR")]
    result = run_integrity(rows_to_frame(rows))
    cur = [i for i in result.issues if i.code == ReasonCode.CURRENCY_MISMATCH]
    assert len(cur) == 1 and cur[0].severity == "ERROR"
    assert "EUR" in cur[0].message and "USD" in cur[0].message


def test_single_currency_is_not_flagged():
    result = run_integrity(rows_to_frame(full_fortnight()))
    assert ReasonCode.CURRENCY_MISMATCH not in codes(result)


def test_negative_values_are_flagged_and_excluded_from_metrics():
    rows = full_fortnight() + [row(6, channel="meta_ads", campaign="NEG", spend=-500.0, line=77)]
    result = run_integrity(rows_to_frame(rows))
    invalid = [i for i in result.issues if i.code == ReasonCode.INVALID_VALUE]
    assert len(invalid) == 1
    assert "spend=-500.0" in invalid[0].message
    assert compute_metric_set(result.frame).spend == 140.0  # the negative row cannot distort totals


def test_negative_clicks_and_conversions_are_flagged():
    rows = full_fortnight() + [row(5, campaign="BAD", clicks=-3.0, conversions=-1.0, line=80)]
    result = run_integrity(rows_to_frame(rows))
    invalid = [i for i in result.issues if i.code == ReasonCode.INVALID_VALUE]
    assert len(invalid) == 1
    assert "clicks=-3.0" in invalid[0].message and "conversions=-1.0" in invalid[0].message


def test_missing_required_column_is_reported_not_raised(tmp_path):
    path = tmp_path / "broken.csv"
    path.write_text("date,channel,spend\n2026-11-30,google_ads,10\n", encoding="utf-8")
    rows, issues = read_campaign_csv(path)
    assert rows == []
    assert issues[0].code == ReasonCode.MISSING_COLUMN
    assert issues[0].severity == "ERROR"
    assert "impressions" in issues[0].message


def test_non_numeric_value_becomes_invalid_row_issue(tmp_path):
    header = "date,channel,campaign_id,spend,impressions,clicks,conversions,revenue,currency\n"
    good = "2026-11-30,google_ads,G1,10.0,100,5,1,20,USD\n"
    bad = "2026-11-30,google_ads,G2,ten,100,5,1,20,USD\n"
    path = tmp_path / "mixed.csv"
    path.write_text(header + good + bad, encoding="utf-8")
    rows, issues = read_campaign_csv(path)
    assert len(rows) == 1
    assert issues[0].code == ReasonCode.INVALID_ROW
    assert issues[0].evidence == ["mixed.csv:3"]
