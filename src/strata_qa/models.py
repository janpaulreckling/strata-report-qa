"""Pydantic schemas shared by every stage of the QA pipeline.

Everything that crosses a stage boundary (rows, integrity issues, claims,
verification results, the final report) is one of these models, so bad data
fails loudly instead of silently flowing downstream.
"""

from __future__ import annotations

import datetime as dt
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

MetricName = Literal[
    "spend",
    "impressions",
    "clicks",
    "conversions",
    "revenue",
    "new_customers",
    "sqls",
    "pipeline_usd",
    "cpc",
    "cpa",
    "ctr",
    "roas",
    "cac",
]
ClaimUnit = Literal["percent", "currency", "ratio", "number"]
Comparison = Literal["none", "wow"]
Direction = Literal["increased", "decreased"]
Verdict = Literal["SUPPORTED", "CONTRADICTED", "NEEDS_HUMAN_REVIEW"]
Severity = Literal["WARNING", "ERROR"]


class ReasonCode(StrEnum):
    """Machine-readable reason attached to every issue and every non-SUPPORTED verdict."""

    # Data integrity
    MISSING_COLUMN = "MISSING_COLUMN"
    INVALID_ROW = "INVALID_ROW"
    DUPLICATE_EXACT = "DUPLICATE_EXACT"
    DUPLICATE_KEY_CONFLICT = "DUPLICATE_KEY_CONFLICT"
    MISSING_DATE = "MISSING_DATE"
    PERIOD_MISMATCH = "PERIOD_MISMATCH"
    CURRENCY_MISMATCH = "CURRENCY_MISMATCH"
    INVALID_VALUE = "INVALID_VALUE"
    # Claim verification
    ATTRIBUTION_DOUBLE_COUNTING = "ATTRIBUTION_DOUBLE_COUNTING"
    UNSUPPORTED_EVIDENCE = "UNSUPPORTED_EVIDENCE"
    DIRECTION_MISMATCH = "DIRECTION_MISMATCH"
    VALUE_MISMATCH = "VALUE_MISMATCH"
    NOT_COMPUTABLE = "NOT_COMPUTABLE"


class CampaignRow(BaseModel):
    """One validated row of a platform export. Numeric sanity (e.g. negatives) is checked
    later in integrity.py, so that bad values are reported instead of crashing ingestion."""

    model_config = ConfigDict(extra="ignore", frozen=True)

    date: dt.date
    channel: str = Field(min_length=1)
    campaign_id: str = Field(min_length=1)
    campaign_name: str | None = None
    spend: float
    impressions: float
    clicks: float
    conversions: float
    revenue: float
    new_customers: float | None = None
    sqls: float | None = None
    pipeline_usd: float | None = None
    currency: str = Field(pattern=r"^[A-Z]{3}$")
    deduplicated: bool = False
    source_file: str
    source_line: int = Field(ge=1)


class IntegrityIssue(BaseModel):
    code: ReasonCode
    severity: Severity
    message: str
    source: str | None = None
    channel: str | None = None
    evidence: list[str] = Field(default_factory=list)


class PeriodWindow(BaseModel):
    label: Literal["current", "prior"]
    start: dt.date
    end: dt.date
    days_observed: int
    days_expected: int


class Claim(BaseModel):
    """A numeric/factual statement extracted from the draft, in typed form.

    Extractors (offline regex or live Gemini) only fill these fields; they never
    decide whether a claim is true. That is verifier.py's job."""

    claim_id: str
    source_line: int
    raw_text: str
    metric: MetricName | None = None
    channels: list[str] = Field(default_factory=list)
    claimed_value: float | None = None
    claimed_unit: ClaimUnit | None = None
    comparison: Comparison = "none"
    direction: Direction | None = None
    is_unique_total: bool = False
    unknown_dimensions: list[str] = Field(default_factory=list)
    extractor: str = "offline"


class VerificationResult(BaseModel):
    claim: Claim
    status: Verdict
    reason: ReasonCode | None = None
    expected_value: float | None = None
    expected_display: str | None = None
    explanation: str
    lineage: list[str] = Field(default_factory=list)


class QAReport(BaseModel):
    """Final QA output. `status` and `client_ready` are fixed by design: no code path
    can mark a report as client-ready. A human has to approve it outside this tool."""

    client: str
    status: Literal["STATUS: DRAFT — REQUIRES HUMAN APPROVAL"] = (
        "STATUS: DRAFT — REQUIRES HUMAN APPROVAL"
    )
    client_ready: Literal[False] = False
    current: PeriodWindow
    prior: PeriodWindow
    extractor: str
    notes: list[str] = Field(default_factory=list)
    integrity_issues: list[IntegrityIssue]
    results: list[VerificationResult]
    counts: dict[str, int]
    metric_tables: dict[str, dict[str, float | None]]
    original_draft: str
    corrected_draft: str
    extra: dict[str, Any] = Field(default_factory=dict)
