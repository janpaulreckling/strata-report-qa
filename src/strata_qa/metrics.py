"""Pure-Python metric engine. This module is the only source of truth for numbers.

Rules:
- Every derived metric goes through `safe_div`, which returns None (never 0.0) when
  a denominator is zero or a input column is absent.
- Values are never rounded here. Rounding happens only at display or comparison time.
- Sums skip NaN but a column with no values at all yields None, not 0.
"""

from __future__ import annotations

import datetime as dt

import pandas as pd
from pydantic import BaseModel

from .models import MetricName, PeriodWindow

WINDOW_DAYS = 7

# Metrics whose value scales with the number of days. Week-over-week comparisons
# of these are only like-for-like when both periods have the same observed days.
ABSOLUTE_METRICS: frozenset[str] = frozenset(
    {"spend", "impressions", "clicks", "conversions", "revenue", "new_customers", "sqls", "pipeline_usd"}
)
# Metrics whose natural display unit is currency.
CURRENCY_METRICS: frozenset[str] = frozenset({"spend", "revenue", "pipeline_usd", "cpc", "cpa", "cac"})
COUNT_METRICS: frozenset[str] = frozenset({"impressions", "clicks", "conversions", "new_customers", "sqls"})

# Base columns each derived metric needs. Used to decide "metric not present in CSVs".
REQUIRED_COLUMNS: dict[str, tuple[str, ...]] = {
    "spend": ("spend",),
    "impressions": ("impressions",),
    "clicks": ("clicks",),
    "conversions": ("conversions",),
    "revenue": ("revenue",),
    "new_customers": ("new_customers",),
    "sqls": ("sqls",),
    "pipeline_usd": ("pipeline_usd",),
    "cpc": ("spend", "clicks"),
    "cpa": ("spend", "conversions"),
    "ctr": ("clicks", "impressions"),
    "roas": ("revenue", "spend"),
    "cac": ("spend", "new_customers"),
}


class MetricSet(BaseModel):
    """All metrics for one scope (overall or a set of channels) over one window."""

    row_count: int = 0
    spend: float | None = None
    impressions: float | None = None
    clicks: float | None = None
    conversions: float | None = None
    revenue: float | None = None
    new_customers: float | None = None
    sqls: float | None = None
    pipeline_usd: float | None = None
    cpc: float | None = None
    cpa: float | None = None
    ctr: float | None = None
    roas: float | None = None
    cac: float | None = None

    def value(self, metric: MetricName) -> float | None:
        return getattr(self, metric)


def safe_div(numerator: float | None, denominator: float | None) -> float | None:
    """Division that returns None instead of crashing or inventing a zero."""
    if numerator is None or denominator is None or denominator == 0:
        return None
    return numerator / denominator


def pct_change(current: float | None, prior: float | None) -> float | None:
    """Percentage change from prior to current, as a percent number (12.5 means +12.5%).

    Uses abs(prior) in the denominator so a negative baseline still gives the right sign."""
    if current is None or prior is None or prior == 0:
        return None
    return (current - prior) / abs(prior) * 100.0


def _column_total(frame: pd.DataFrame, column: str) -> float | None:
    if column not in frame.columns:
        return None
    values = pd.to_numeric(frame[column], errors="coerce")
    if values.notna().sum() == 0:
        return None
    return float(values.sum())


def compute_metric_set(frame: pd.DataFrame) -> MetricSet:
    totals = {col: _column_total(frame, col) for col in (
        "spend", "impressions", "clicks", "conversions", "revenue",
        "new_customers", "sqls", "pipeline_usd",
    )}
    return MetricSet(
        row_count=int(len(frame)),
        **totals,
        cpc=safe_div(totals["spend"], totals["clicks"]),
        cpa=safe_div(totals["spend"], totals["conversions"]),
        ctr=safe_div(totals["clicks"], totals["impressions"]),
        roas=safe_div(totals["revenue"], totals["spend"]),
        cac=safe_div(totals["spend"], totals["new_customers"]),
    )


def in_window(frame: pd.DataFrame, start: dt.date, end: dt.date) -> pd.DataFrame:
    mask = pd.Series([start <= d <= end for d in frame["date"]], index=frame.index, dtype=bool)
    return frame.loc[mask]


def days_observed(frame: pd.DataFrame, start: dt.date, end: dt.date) -> int:
    return len({d for d in frame["date"] if start <= d <= end})


def reporting_windows(frame: pd.DataFrame) -> tuple[PeriodWindow, PeriodWindow]:
    """Current window = last 7 days of data; prior window = the 7 days before that."""
    if frame.empty:
        raise ValueError("No valid rows: cannot define reporting windows.")
    end = max(frame["date"])
    current_start = end - dt.timedelta(days=WINDOW_DAYS - 1)
    prior_end = current_start - dt.timedelta(days=1)
    prior_start = prior_end - dt.timedelta(days=WINDOW_DAYS - 1)
    current = PeriodWindow(
        label="current",
        start=current_start,
        end=end,
        days_observed=days_observed(frame, current_start, end),
        days_expected=WINDOW_DAYS,
    )
    prior = PeriodWindow(
        label="prior",
        start=prior_start,
        end=prior_end,
        days_observed=days_observed(frame, prior_start, prior_end),
        days_expected=WINDOW_DAYS,
    )
    return current, prior


def metrics_by_scope(frame: pd.DataFrame) -> dict[str, MetricSet]:
    """Overall plus one MetricSet per channel, for a single (already windowed) frame."""
    scopes: dict[str, MetricSet] = {"overall": compute_metric_set(frame)}
    for channel in sorted(frame["channel"].unique()):
        scopes[str(channel)] = compute_metric_set(frame[frame["channel"] == channel])
    return scopes
