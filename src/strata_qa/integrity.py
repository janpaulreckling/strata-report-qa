"""Deterministic data-quality checks, run before any metric is calculated.

Order matters:
1. currency mix check (on the raw frame)
2. invalid values (negative / NaN) are excluded from metrics
3. duplicates are removed (exact duplicates WARNING, key conflicts ERROR)
4. missing days per channel and period day-count mismatch are reported
"""

from __future__ import annotations

import datetime as dt
import logging
from collections.abc import Sequence
from dataclasses import dataclass, field

import pandas as pd

from .metrics import in_window, reporting_windows
from .models import IntegrityIssue, PeriodWindow, ReasonCode

logger = logging.getLogger("strata_qa.integrity")

DEDUP_KEY: tuple[str, ...] = ("date", "channel", "campaign_id")
VALUE_COLUMNS: tuple[str, ...] = ("spend", "impressions", "clicks", "conversions", "revenue")
SOURCE_COLUMNS: tuple[str, ...] = ("source_file", "source_line")


@dataclass
class IntegrityResult:
    frame: pd.DataFrame
    issues: list[IntegrityIssue] = field(default_factory=list)
    current: PeriodWindow | None = None
    prior: PeriodWindow | None = None

    @property
    def period_mismatch(self) -> bool:
        return bool(self.current and self.prior and self.current.days_observed != self.prior.days_observed)


def _ref(row: pd.Series) -> str:
    return f"{row['source_file']}:{int(row['source_line'])}"


def check_currency(frame: pd.DataFrame) -> list[IntegrityIssue]:
    counts = frame["currency"].value_counts()
    if len(counts) <= 1:
        return []
    mix = ", ".join(f"{cur} ({n} rows)" for cur, n in counts.items())
    return [
        IntegrityIssue(
            code=ReasonCode.CURRENCY_MISMATCH,
            severity="ERROR",
            message=f"Mixed currencies without conversion: {mix}",
            evidence=[f"{cur}={n}" for cur, n in counts.items()],
        )
    ]


def remove_invalid_values(frame: pd.DataFrame) -> tuple[pd.DataFrame, list[IntegrityIssue]]:
    """Exclude rows with negative or missing core values. They would corrupt every sum."""
    issues: list[IntegrityIssue] = []
    bad = pd.Series(False, index=frame.index, dtype=bool)
    for idx, row in frame.iterrows():
        problems = [
            f"{col}={row[col]}"
            for col in VALUE_COLUMNS
            if pd.isna(row[col]) or float(row[col]) < 0
        ]
        if problems:
            bad.loc[idx] = True
            issue = IntegrityIssue(
                code=ReasonCode.INVALID_VALUE,
                severity="ERROR",
                message=f"Row excluded from metrics: {', '.join(problems)}",
                source=str(row["source_file"]),
                channel=str(row["channel"]),
                evidence=[_ref(row)],
            )
            issues.append(issue)
    return frame.loc[~bad].reset_index(drop=True), issues


def remove_duplicates(frame: pd.DataFrame) -> tuple[pd.DataFrame, list[IntegrityIssue]]:
    """Exact duplicates -> WARNING. Same (date, channel, campaign_id) with different values -> ERROR.
    In both cases the first occurrence is kept, so metrics are computed on one row per key."""
    issues: list[IntegrityIssue] = []
    content = [c for c in frame.columns if c not in SOURCE_COLUMNS]

    exact = frame.duplicated(subset=content, keep="first")
    for idx in frame.index[exact]:
        row = frame.loc[idx]
        issues.append(
            IntegrityIssue(
                code=ReasonCode.DUPLICATE_EXACT,
                severity="WARNING",
                message=f"Exact duplicate of an earlier row for {row['channel']} / {row['campaign_id']} on {row['date']}; removed before metrics",
                source=str(row["source_file"]),
                channel=str(row["channel"]),
                evidence=[_ref(row)],
            )
        )
    rest = frame.loc[~exact]

    key_dup = rest.duplicated(subset=list(DEDUP_KEY), keep="first")
    for idx in rest.index[key_dup]:
        row = rest.loc[idx]
        issues.append(
            IntegrityIssue(
                code=ReasonCode.DUPLICATE_KEY_CONFLICT,
                severity="ERROR",
                message=f"Key conflict for {row['channel']} / {row['campaign_id']} on {row['date']}: same key, different values; first occurrence kept",
                source=str(row["source_file"]),
                channel=str(row["channel"]),
                evidence=[_ref(row)],
            )
        )
    return rest.loc[~key_dup].reset_index(drop=True), issues


def check_missing_dates(frame: pd.DataFrame, windows: Sequence[PeriodWindow]) -> list[IntegrityIssue]:
    """Every channel should have a row on every expected day of each window."""
    issues: list[IntegrityIssue] = []
    channels = sorted(str(c) for c in frame["channel"].unique())
    for window in windows:
        expected = [window.start + dt.timedelta(days=i) for i in range(window.days_expected)]
        for channel in channels:
            present = set(frame.loc[frame["channel"] == channel, "date"])
            missing = [d for d in expected if d not in present]
            if missing:
                missing_txt = ", ".join(d.isoformat() for d in missing)
                issues.append(
                    IntegrityIssue(
                        code=ReasonCode.MISSING_DATE,
                        severity="ERROR",
                        message=(
                            f"{channel} has {len(expected) - len(missing)} of {len(expected)} days "
                            f"in the {window.label} window ({window.start}..{window.end}); missing {missing_txt}"
                        ),
                        channel=channel,
                        evidence=[d.isoformat() for d in missing],
                    )
                )
    return issues


def check_period_mismatch(current: PeriodWindow, prior: PeriodWindow) -> list[IntegrityIssue]:
    if current.days_observed == prior.days_observed:
        return []
    return [
        IntegrityIssue(
            code=ReasonCode.PERIOD_MISMATCH,
            severity="ERROR",
            message=(
                f"Current period has {current.days_observed} observed days but prior period has "
                f"{prior.days_observed}; week-over-week totals are not like-for-like"
            ),
            evidence=[f"current={current.days_observed}", f"prior={prior.days_observed}"],
        )
    ]


def run_integrity(frame: pd.DataFrame, ingestion_issues: Sequence[IntegrityIssue] = ()) -> IntegrityResult:
    """Run all checks, log them, and return the cleaned frame that metrics may use."""
    issues: list[IntegrityIssue] = list(ingestion_issues)
    if frame.empty:
        raise ValueError("No rows could be loaded for this client.")

    issues += check_currency(frame)
    cleaned, invalid = remove_invalid_values(frame)
    issues += invalid
    cleaned, dupes = remove_duplicates(cleaned)
    issues += dupes

    current, prior = reporting_windows(cleaned)
    issues += check_missing_dates(cleaned, [current, prior])
    issues += check_period_mismatch(current, prior)

    for issue in issues:
        if issue.severity == "ERROR":
            logger.error("%s: %s", issue.code.value, issue.message)
        else:
            logger.warning("%s: %s", issue.code.value, issue.message)

    return IntegrityResult(frame=cleaned, issues=issues, current=current, prior=prior)


def windowed(frame: pd.DataFrame, window: PeriodWindow) -> pd.DataFrame:
    return in_window(frame, window.start, window.end)
