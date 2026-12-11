"""Business rules and claim-vs-truth reconciliation. No LLM involved.

Verdicts:
- SUPPORTED: the claim matches the computed truth within tolerance.
- CONTRADICTED: the claim is checkable and wrong (value outside tolerance, or wrong direction).
- NEEDS_HUMAN_REVIEW: the claim cannot be checked safely. Reasons: unknown metric or
  dimension (UNSUPPORTED_EVIDENCE), cross-platform conversion sum presented as unique
  (ATTRIBUTION_DOUBLE_COUNTING), WoW on absolute totals with unequal periods
  (PERIOD_MISMATCH), or no baseline (NOT_COMPUTABLE).

Rules, in order:
1. Unknown channel/dimension or metric not present in the CSVs -> NEEDS_HUMAN_REVIEW.
2. Unique-purchase claim summing platform conversions that are not deduplicated -> NEEDS_HUMAN_REVIEW.
3. WoW claim: absolute totals with unequal observed days -> NEEDS_HUMAN_REVIEW.
4. WoW claim: direction must match the truth. A flip is always CONTRADICTED, whatever the size.
5. Numeric value compared with Tolerance (default: 0.5% relative OR 0.01 absolute).
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Literal

import pandas as pd

from .integrity import IntegrityResult, windowed
from .metrics import (
    ABSOLUTE_METRICS,
    COUNT_METRICS,
    CURRENCY_METRICS,
    REQUIRED_COLUMNS,
    MetricSet,
    compute_metric_set,
    pct_change,
)
from .models import Claim, PeriodWindow, ReasonCode, VerificationResult


@dataclass(frozen=True)
class Tolerance:
    """A value passes if |claimed - expected| <= max(absolute, relative * |expected|)."""

    relative: float = 0.005
    absolute: float = 0.01

    def matches(self, claimed: float, expected: float) -> bool:
        # 1e-9 absorbs float representation error (0.51 - 0.5 is 0.010000000000000009),
        # so the boundary stays inclusive as documented.
        bound = max(self.absolute, self.relative * abs(expected))
        return abs(claimed - expected) <= bound + 1e-9


@dataclass
class VerificationContext:
    current_frame: pd.DataFrame
    prior_frame: pd.DataFrame
    known_channels: tuple[str, ...]
    period_mismatch: bool
    current_window: PeriodWindow
    prior_window: PeriodWindow
    tolerance: Tolerance = field(default_factory=Tolerance)
    _cache: dict[tuple[tuple[str, ...], str], MetricSet] = field(default_factory=dict, repr=False)

    def _frame(self, period: Literal["current", "prior"], channels: tuple[str, ...]) -> pd.DataFrame:
        frame = self.current_frame if period == "current" else self.prior_frame
        if channels:
            frame = frame[frame["channel"].isin(channels)]
        return frame

    def metrics(self, channels: tuple[str, ...], period: Literal["current", "prior"]) -> MetricSet:
        key = (channels, period)
        if key not in self._cache:
            self._cache[key] = compute_metric_set(self._frame(period, channels))
        return self._cache[key]

    def metric_available(self, metric: str) -> bool:
        """True only if the CSVs carry every base column the metric needs, with real values."""
        return all(
            col in self.current_frame.columns and self.current_frame[col].notna().any()
            for col in REQUIRED_COLUMNS[metric]
        )

    def non_deduplicated_conversion_channels(self, channels: tuple[str, ...]) -> set[str]:
        frame = self._frame("current", channels)
        mask = (~frame["deduplicated"].astype(bool)) & (frame["conversions"].fillna(0) > 0)
        return {str(c) for c in frame.loc[mask, "channel"]}

    def sources(self, channels: tuple[str, ...]) -> list[str]:
        frame = self._frame("current", channels)
        return sorted({str(s) for s in frame["source_file"]})


def build_context(
    integrity: IntegrityResult,
    known_channels: Iterable[str],
    tolerance: Tolerance | None = None,
) -> VerificationContext:
    assert integrity.current is not None and integrity.prior is not None
    return VerificationContext(
        current_frame=windowed(integrity.frame, integrity.current),
        prior_frame=windowed(integrity.frame, integrity.prior),
        known_channels=tuple(sorted(set(known_channels))),
        period_mismatch=integrity.period_mismatch,
        current_window=integrity.current,
        prior_window=integrity.prior,
        tolerance=tolerance or Tolerance(),
    )


def format_expected(metric: str | None, value: float, comparison: str = "none") -> str:
    """Display format for a verified value. Rounding happens here and nowhere else."""
    if comparison == "wow":
        return f"{abs(value):.2f}%"
    if metric in CURRENCY_METRICS:
        return f"${value:,.2f}"
    if metric == "roas":
        return f"{value:.2f}x"
    if metric == "ctr":
        return f"{value:.2f}%"
    if metric in COUNT_METRICS:
        return f"{value:,.0f}"
    return f"{value:,.2f}"


def _lineage(ctx: VerificationContext, claim: Claim, cur: float | None, pri: float | None = None) -> list[str]:
    scope = "+".join(claim.channels) or "overall"
    cur_rows = ctx.metrics(tuple(claim.channels), "current").row_count
    lines = [
        f"metric={claim.metric}",
        f"scope={scope}",
        f"current={cur} ({cur_rows} rows, {ctx.current_window.start}..{ctx.current_window.end})",
        f"sources={', '.join(ctx.sources(tuple(claim.channels))) or 'none'}",
    ]
    if pri is not None or claim.comparison == "wow":
        lines.append(
            f"prior={pri} ({ctx.metrics(tuple(claim.channels), 'prior').row_count} rows, "
            f"{ctx.prior_window.start}..{ctx.prior_window.end})"
        )
    return lines


def _result(
    claim: Claim,
    status: str,
    reason: ReasonCode | None = None,
    expected: float | None = None,
    explanation: str = "",
    lineage: list[str] | None = None,
) -> VerificationResult:
    display = None
    if expected is not None and claim.metric is not None:
        display = format_expected(claim.metric, expected, claim.comparison)
    return VerificationResult(
        claim=claim,
        status=status,  # type: ignore[arg-type]
        reason=reason,
        expected_value=expected,
        expected_display=display,
        explanation=explanation,
        lineage=lineage or [],
    )


def _needs(claim: Claim, reason: ReasonCode, explanation: str) -> VerificationResult:
    return _result(claim, "NEEDS_HUMAN_REVIEW", reason, None, explanation)


def verify_claim(claim: Claim, ctx: VerificationContext) -> VerificationResult:
    # 1. Dimensions and metrics must exist in the source data.
    unknown = list(claim.unknown_dimensions) + [c for c in claim.channels if c not in ctx.known_channels]
    if unknown:
        return _needs(claim, ReasonCode.UNSUPPORTED_EVIDENCE,
                      f"Dimension(s) not present in source CSVs: {', '.join(unknown)}")
    if claim.metric is None:
        return _needs(claim, ReasonCode.UNSUPPORTED_EVIDENCE, "Metric is not in the source metric vocabulary.")
    if not ctx.metric_available(claim.metric):
        return _needs(claim, ReasonCode.UNSUPPORTED_EVIDENCE,
                      f"Metric '{claim.metric}' is not present in the source CSVs.")

    scope = tuple(claim.channels)

    # 2. Attribution guardrail: platform-reported conversions must not be summed as unique purchases.
    if claim.is_unique_total and claim.metric == "conversions":
        platforms = ctx.non_deduplicated_conversion_channels(scope)
        if len(platforms) >= 2:
            return _needs(
                claim,
                ReasonCode.ATTRIBUTION_DOUBLE_COUNTING,
                "Platform-reported conversions from "
                f"{', '.join(sorted(platforms))} overlap (deduplicated=False) and were summed as unique purchases.",
            )

    if claim.comparison == "wow":
        return _verify_wow(claim, ctx, scope)
    return _verify_level(claim, ctx, scope)


def _verify_wow(claim: Claim, ctx: VerificationContext, scope: tuple[str, ...]) -> VerificationResult:
    metric = claim.metric
    assert metric is not None

    # 3. Absolute totals are not like-for-like when the periods have different day counts.
    if metric in ABSOLUTE_METRICS and ctx.period_mismatch:
        return _needs(
            claim,
            ReasonCode.PERIOD_MISMATCH,
            f"Prior period has {ctx.prior_window.days_observed} observed days vs "
            f"{ctx.current_window.days_observed} in current; WoW change of a total is not like-for-like.",
        )

    cur = ctx.metrics(scope, "current").value(metric)
    pri = ctx.metrics(scope, "prior").value(metric)
    expected = pct_change(cur, pri)
    lineage = _lineage(ctx, claim, cur, pri)
    if expected is None:
        return _needs(claim, ReasonCode.NOT_COMPUTABLE,
                      "No like-for-like baseline: a value is missing or the prior value is zero.")

    truth = "increased" if expected > 0 else "decreased" if expected < 0 else "flat"

    # 4. Direction flip is always a contradiction, regardless of magnitude.
    if claim.direction is not None and claim.direction != truth:
        return _result(
            claim, "CONTRADICTED", ReasonCode.DIRECTION_MISMATCH, expected,
            f"Claimed {claim.direction}, but {metric} {truth} WoW ({expected:+.2f}%).",
            lineage,
        )

    # 5. Magnitude within tolerance.
    if claim.claimed_value is not None and not ctx.tolerance.matches(claim.claimed_value, abs(expected)):
        return _result(
            claim, "CONTRADICTED", ReasonCode.VALUE_MISMATCH, expected,
            f"Claimed {claim.claimed_value:g}% WoW, but {metric} changed {abs(expected):.2f}% ({truth}).",
            lineage,
        )

    return _result(claim, "SUPPORTED", None, expected,
                   f"{metric} changed {expected:+.2f}% WoW, consistent with the claim.", lineage)


def _verify_level(claim: Claim, ctx: VerificationContext, scope: tuple[str, ...]) -> VerificationResult:
    metric = claim.metric
    assert metric is not None
    cur = ctx.metrics(scope, "current").value(metric)
    lineage = _lineage(ctx, claim, cur)
    if cur is None:
        return _needs(claim, ReasonCode.NOT_COMPUTABLE,
                      f"{metric} has no computable value in the current period (no rows or zero denominator).")
    if claim.claimed_value is None:
        return _needs(claim, ReasonCode.NOT_COMPUTABLE, "Claim has no numeric value to verify.")

    expected = cur
    if metric == "ctr" and claim.claimed_unit != "ratio":
        expected = cur * 100.0  # CTR is stored as a ratio; reports say percent
    if not ctx.tolerance.matches(claim.claimed_value, expected):
        return _result(
            claim, "CONTRADICTED", ReasonCode.VALUE_MISMATCH, expected,
            f"Claimed {claim.claimed_value:g}, but {metric} is {format_expected(metric, expected)}.",
            lineage,
        )
    return _result(claim, "SUPPORTED", None, expected,
                   f"{metric} is {format_expected(metric, expected)}, consistent with the claim.", lineage)


def verify_all(claims: Iterable[Claim], ctx: VerificationContext) -> list[VerificationResult]:
    return [verify_claim(c, ctx) for c in claims]
