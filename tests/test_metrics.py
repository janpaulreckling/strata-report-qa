"""Exact math, division-by-zero handling, and WoW percentage change."""

from __future__ import annotations

import datetime as dt

import pytest

from strata_qa.ingestion import rows_to_frame
from strata_qa.metrics import (
    compute_metric_set,
    pct_change,
    reporting_windows,
    safe_div,
)
from strata_qa.models import CampaignRow

BASE = dt.date(2026, 11, 23)


def make_row(day: int, *, channel="google_ads", campaign="C1", spend=100.0, impressions=1000.0,
             clicks=50.0, conversions=5.0, revenue=250.0, new_customers=None) -> CampaignRow:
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
        deduplicated=False,
        source_file="test.csv",
        source_line=day + 2,
    )


def frame_of(*rows: CampaignRow):
    return rows_to_frame(list(rows))


def test_exact_derived_metrics():
    frame = frame_of(make_row(0, spend=100.0, impressions=1000.0, clicks=50.0, conversions=5.0, revenue=250.0),
                     make_row(1, spend=50.0, impressions=1000.0, clicks=25.0, conversions=5.0, revenue=125.0))
    m = compute_metric_set(frame)
    assert m.row_count == 2
    assert m.spend == 150.0
    assert m.clicks == 75.0
    assert m.impressions == 2000.0
    assert m.conversions == 10.0
    assert m.revenue == 375.0
    assert m.cpc == pytest.approx(2.0)          # 150 / 75
    assert m.cpa == pytest.approx(15.0)         # 150 / 10
    assert m.ctr == pytest.approx(0.0375)       # 75 / 2000
    assert m.roas == pytest.approx(2.5)         # 375 / 150


def test_no_rounding_inside_the_engine():
    frame = frame_of(make_row(0, spend=1.0, clicks=3.0, conversions=1.0, impressions=3.0, revenue=1.0))
    m = compute_metric_set(frame)
    assert m.cpc == pytest.approx(1 / 3, abs=1e-12)  # full precision kept for display later


def test_division_by_zero_returns_none_not_zero():
    assert safe_div(10.0, 0.0) is None
    assert safe_div(0.0, 0.0) is None
    assert safe_div(None, 5.0) is None
    assert safe_div(5.0, None) is None
    assert safe_div(0.0, 5.0) == 0.0  # a real zero numerator is still a real zero


def test_zero_conversions_gives_none_cpa_and_zero_spend_is_not_fabricated():
    frame = frame_of(make_row(0, spend=80.0, conversions=0.0))
    m = compute_metric_set(frame)
    assert m.cpa is None
    assert m.spend == 80.0


def test_cac_is_none_when_new_customers_column_is_absent():
    m = compute_metric_set(frame_of(make_row(0, new_customers=None)))
    assert m.new_customers is None
    assert m.cac is None


def test_cac_exact_when_new_customers_present():
    m = compute_metric_set(frame_of(make_row(0, spend=300.0, new_customers=6.0)))
    assert m.cac == pytest.approx(50.0)


def test_empty_frame_yields_none_everywhere():
    m = compute_metric_set(frame_of())
    assert m.row_count == 0
    assert m.spend is None
    assert m.cpc is None


@pytest.mark.parametrize(
    ("current", "prior", "expected"),
    [
        (120.0, 100.0, 20.0),
        (80.0, 100.0, -20.0),
        (100.0, 100.0, 0.0),
        (-25.0, -50.0, 50.0),   # negative baseline keeps the sign of the change
    ],
)
def test_pct_change_values(current, prior, expected):
    assert pct_change(current, prior) == pytest.approx(expected)


def test_pct_change_is_none_without_a_baseline():
    assert pct_change(10.0, 0.0) is None
    assert pct_change(None, 10.0) is None
    assert pct_change(10.0, None) is None


def test_reporting_windows_are_seven_days_each_ending_at_latest_date():
    rows = [make_row(d) for d in range(14)]  # 23 Nov .. 6 Dec
    current, prior = reporting_windows(frame_of(*rows))
    assert current.start == BASE + dt.timedelta(days=7)
    assert current.end == BASE + dt.timedelta(days=13)
    assert current.days_observed == 7
    assert prior.start == BASE
    assert prior.end == BASE + dt.timedelta(days=6)
    assert prior.days_observed == 7


def test_wow_change_on_real_totals():
    # current week spend 210, prior week spend 180 -> +16.67%
    current = [make_row(7 + d, spend=30.0) for d in range(7)]
    prior = [make_row(d, spend=180 / 7) for d in range(7)]
    cur_spend = compute_metric_set(frame_of(*current)).spend
    pri_spend = compute_metric_set(frame_of(*prior)).spend
    assert pct_change(cur_spend, pri_spend) == pytest.approx((210 - 180) / 180 * 100)
