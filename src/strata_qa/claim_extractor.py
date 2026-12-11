"""Turn the AI draft into typed claims.

Two extractors produce identical `Claim` objects:

- offline (default, CI and tests): deterministic regex parser. Free, reproducible.
- live: Gemini structured output via google-genai, used only when GEMINI_API_KEY is set.
  The model is asked to *extract* what the draft says. It is never asked to compute,
  and its output goes through the same deterministic verifier as offline claims.

Convention for drafts: each bullet (`- ...`) is one claim. Non-bullet text is ignored.
Bullets without a number and without a direction word are not claims.
"""

from __future__ import annotations

import json
import logging
import os
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Literal, get_args

from pydantic import BaseModel, Field

from .models import Claim, ClaimUnit, MetricName

logger = logging.getLogger("strata_qa.claim_extractor")

DEFAULT_GEMINI_MODEL = "gemini-3.5-flash-lite"

# Words that describe scope (no channel filter), not a dimension. They must never be reported
# as "dimension not present in source CSVs". Found in the live run of 2026-12-10.
SCOPE_WORDS: frozenset[str] = frozenset({"blended", "overall", "total", "all channels", "across channels", "combined"})

CHANNEL_ALIASES: dict[str, tuple[str, ...]] = {
    "google_ads": ("google ads",),
    "google_search": ("google search",),
    "meta_ads": ("meta ads", "meta"),
    "amazon_retail": ("amazon ads", "amazon"),
    "linkedin_ads": ("linkedin ads", "linkedin"),
    "paid_social": ("paid social",),
    "paid_search": ("paid search",),
}

# Dimensions a draft might invent. None of them is a channel in the synthetic data.
DIMENSION_TERMS: tuple[str, ...] = (
    "organic",
    "webinar",
    "referral",
    "affiliate",
    "email",
    "tiktok",
    "pinterest",
    "youtube",
    "partner",
)

_METRIC_PATTERNS: list[tuple[re.Pattern[str], MetricName]] = [
    (re.compile(r"\bcost per click\b|\bcpc\b", re.I), "cpc"),
    (re.compile(r"\bcost per (?:acquisition|purchase|conversion)\b|\bcpa\b", re.I), "cpa"),
    (re.compile(r"\bctr\b|\bclick[- ]through rate\b", re.I), "ctr"),
    (re.compile(r"\broas\b|\breturn on ad spend\b", re.I), "roas"),
    (re.compile(r"\bcac\b|\bcustomer acquisition cost\b", re.I), "cac"),
    (re.compile(r"\bspend\b", re.I), "spend"),
    (re.compile(r"\bimpressions?\b", re.I), "impressions"),
    (re.compile(r"\bclicks?\b", re.I), "clicks"),
    (re.compile(r"\bnew customers?\b", re.I), "new_customers"),
    (re.compile(r"\bsqls?\b", re.I), "sqls"),
    (re.compile(r"\bpipeline\b", re.I), "pipeline_usd"),
    (re.compile(r"\brevenue\b", re.I), "revenue"),
    (re.compile(r"\bpurchases?\b|\bconversions?\b", re.I), "conversions"),
]
_BULLET_RE = re.compile(r"^\s*(?:[-*]|\d+\.)\s+(?P<text>\S.*?)\s*$")
_NUMBER_RE = re.compile(r"(?<![\w.])[+-]?\$?\d[\d,]*(?:\.\d+)?(?:%|x\b)?", re.IGNORECASE)
_INCREASE_RE = re.compile(r"\b(increased|increase|rose|grew|up|higher|climbed|jumped|rise)\b", re.I)
_DECREASE_RE = re.compile(r"\b(decreased|decrease|dropped|drop|fell|down|lower|declined|decline|reduced)\b", re.I)
_WOW_RE = re.compile(r"\bwow\b|week[- ]over[- ]week|prior week|previous week", re.I)
_UNIQUE_RE = re.compile(r"\bunique\b", re.I)
_DEDUP_RE = re.compile(r"\bdeduplicated\b", re.I)


@dataclass
class ExtractionOutcome:
    claims: list[Claim]
    extractor: str
    notes: list[str] = field(default_factory=list)


# ---------------------------------------------------------------- offline parser

def _find_metric(text: str) -> tuple[MetricName, int] | None:
    """Earliest metric keyword in the sentence (longest match wins on ties)."""
    hits: list[tuple[int, int, MetricName, int]] = []
    for pattern, name in _METRIC_PATTERNS:
        for m in pattern.finditer(text):
            hits.append((m.start(), -(m.end() - m.start()), name, m.end()))
    if not hits:
        return None
    hits.sort()
    _, _, name, end = hits[0]
    return name, end


def _find_channels(text: str) -> list[str]:
    spans: list[tuple[int, int, str]] = []
    for canonical, aliases in CHANNEL_ALIASES.items():
        for alias in aliases:
            for m in re.finditer(rf"\b{re.escape(alias)}\b", text, re.I):
                spans.append((m.start(), m.end(), canonical))
    spans.sort(key=lambda s: (s[0], -(s[1] - s[0])))
    chosen: list[str] = []
    last_end = -1
    for start, end, canonical in spans:
        if start >= last_end:
            last_end = end
            if canonical not in chosen:
                chosen.append(canonical)
    return chosen


def _find_dimension_terms(text: str) -> list[str]:
    return [t for t in DIMENSION_TERMS if re.search(rf"\b{t}\b", text, re.I)]


def _direction(text: str) -> Literal["increased", "decreased"] | None:
    up = bool(_INCREASE_RE.search(text))
    down = bool(_DECREASE_RE.search(text))
    if up == down:  # neither, or both (ambiguous): no direction claimed
        return None
    return "increased" if up else "decreased"


def parse_number_token(token: str) -> tuple[float, ClaimUnit]:
    """'$1,234.50' -> (1234.5, 'currency'); '6.04%' -> (6.04, 'percent'); '3.8x' -> (3.8, 'ratio')."""
    unit: ClaimUnit = "number"
    text = token.strip()
    if text.startswith("$") or text.startswith("+$") or text.startswith("-$"):
        unit = "currency"
    if text.endswith("%"):
        unit = "percent"
    elif text.lower().endswith("x"):
        unit = "ratio"
    cleaned = re.sub(r"[$%x,+]", "", text, flags=re.IGNORECASE).rstrip(",")
    return float(cleaned), unit


def parse_bullet(text: str, source_line: int, claim_number: int) -> Claim | None:
    """Parse one bullet into a Claim, or return None if it states no checkable fact."""
    numbers = list(_NUMBER_RE.finditer(text))
    direction = _direction(text)
    if not numbers and direction is None:
        return None

    metric_hit = _find_metric(text)
    metric = metric_hit[0] if metric_hit else None
    metric_end = metric_hit[1] if metric_hit else None

    claimed_value: float | None = None
    claimed_unit: ClaimUnit | None = None
    if numbers:
        after = [m for m in numbers if metric_end is None or m.start() >= metric_end]
        chosen = (after or numbers)[0]
        claimed_value, claimed_unit = parse_number_token(chosen.group())
        if claimed_value < 0:
            claimed_value = abs(claimed_value)
            direction = direction or "decreased"

    comparison = "wow" if (direction is not None or _WOW_RE.search(text)) else "none"
    channels = _find_channels(text)
    is_unique_total = metric == "conversions" and bool(_UNIQUE_RE.search(text)) and not _DEDUP_RE.search(text)

    return Claim(
        claim_id=f"C{claim_number:02d}",
        source_line=source_line,
        raw_text=text,
        metric=metric,
        channels=channels,
        claimed_value=claimed_value,
        claimed_unit=claimed_unit,
        comparison=comparison,
        direction=direction,
        is_unique_total=is_unique_total,
        unknown_dimensions=_find_dimension_terms(text),
        extractor="offline",
    )


def extract_offline(text: str) -> list[Claim]:
    claims: list[Claim] = []
    for line_no, line in enumerate(text.splitlines(), start=1):
        match = _BULLET_RE.match(line)
        if not match:
            continue
        claim = parse_bullet(match.group("text"), line_no, len(claims) + 1)
        if claim is not None:
            claims.append(claim)
    return claims


# ---------------------------------------------------------------- live (Gemini)

class ClaimDraft(BaseModel):
    """Schema the Gemini model must fill. Mirrors Claim, but all fields are plain types."""

    source_line: int
    raw_text: str
    metric: str | None = None
    channels: list[str] = Field(default_factory=list)
    claimed_value: float | None = None
    claimed_unit: str | None = None
    comparison: Literal["none", "wow"] = "none"
    direction: str | None = None
    is_unique_total: bool = False
    unknown_dimensions: list[str] = Field(default_factory=list)


_VALID_UNITS: set[str] = {"percent", "currency", "ratio", "number"}


def draft_to_claim(draft: ClaimDraft, claim_number: int, model_label: str) -> Claim:
    """Map LLM output onto the closed vocabulary. Anything outside it is dropped to None,
    which the verifier then reports as UNSUPPORTED_EVIDENCE rather than trusting it."""
    metric = draft.metric if draft.metric in _METRIC_NAMES else None
    unit = draft.claimed_unit if draft.claimed_unit in _VALID_UNITS else None
    direction = draft.direction if draft.direction in ("increased", "decreased") else None
    return Claim(
        claim_id=f"C{claim_number:02d}",
        source_line=draft.source_line,
        raw_text=draft.raw_text,
        metric=metric,  # type: ignore[arg-type]
        channels=list(draft.channels),
        claimed_value=draft.claimed_value,
        claimed_unit=unit,  # type: ignore[arg-type]
        comparison=draft.comparison,
        direction=direction,  # type: ignore[arg-type]
        is_unique_total=draft.is_unique_total,
        unknown_dimensions=[d for d in draft.unknown_dimensions if d.strip().lower() not in SCOPE_WORDS],
        extractor=model_label,
    )


_METRIC_NAMES: set[str] = set(get_args(MetricName))


def _gemini_prompt(text: str, known_channels: Sequence[str]) -> str:
    return (
        "You extract factual claims from a marketing report draft.\n"
        "Rules:\n"
        "- One output item per bullet line that states a number or a direction of change.\n"
        "- Copy numbers exactly as written. Do NOT calculate, convert or correct anything.\n"
        "- metric must be one of: spend, impressions, clicks, conversions, revenue, new_customers, "
        "sqls, pipeline_usd, cpc, cpa, ctr, roas, cac. Use null if none fits.\n"
        "- channels: use only these identifiers when named: " + ", ".join(known_channels) + ". "
        "Other named channels or dimensions go into unknown_dimensions.\n"
        "- Words such as 'blended', 'overall', 'total' or 'all channels' describe scope, not a dimension: "
        "leave channels empty and do NOT list them in unknown_dimensions.\n"
        "- comparison is 'wow' for week-over-week changes, otherwise 'none'.\n"
        "- direction is 'increased' or 'decreased' when the text states one.\n"
        "- is_unique_total is true only if the text presents a summed conversion count as unique/deduplicated.\n\n"
        "Draft (line numbers in brackets):\n"
        + "\n".join(f"[{i}] {line}" for i, line in enumerate(text.splitlines(), start=1))
    )


def extract_live(text: str, known_channels: Sequence[str], model: str, api_key: str) -> list[Claim]:
    from google import genai  # imported lazily so offline runs never need the SDK
    from google.genai import types

    client = genai.Client(api_key=api_key)
    response = client.models.generate_content(
        model=model,
        contents=_gemini_prompt(text, known_channels),
        config=types.GenerateContentConfig(
            response_mime_type="application/json",
            response_schema=list[ClaimDraft],
            temperature=0,
        ),
    )
    payload = json.loads(response.text or "[]")
    drafts = [ClaimDraft.model_validate(item) for item in payload]
    label = f"gemini:{model}"
    return [draft_to_claim(d, i + 1, label) for i, d in enumerate(drafts)]


# ---------------------------------------------------------------- entry point

def extract_claims(
    text: str,
    known_channels: Sequence[str],
    mode: Literal["auto", "offline", "live"] = "auto",
) -> ExtractionOutcome:
    """auto: live if GEMINI_API_KEY is set, otherwise offline (and on live failure).
    offline: always the regex parser. live: Gemini only, raises if no key is set."""
    if mode == "offline":
        return ExtractionOutcome(extract_offline(text), "offline")

    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    model = os.getenv("GEMINI_MODEL", DEFAULT_GEMINI_MODEL)
    if not api_key:
        if mode == "live":
            raise RuntimeError("Live mode requires GEMINI_API_KEY to be set.")
        return ExtractionOutcome(extract_offline(text), "offline", ["No GEMINI_API_KEY: offline extractor used."])

    try:
        claims = extract_live(text, known_channels, model, api_key)
        return ExtractionOutcome(claims, f"gemini:{model}")
    except Exception as exc:  # network, quota, malformed JSON, SDK missing
        if mode == "live":
            raise
        logger.warning("Live extraction failed, falling back to offline: %s", exc)
        return ExtractionOutcome(
            extract_offline(text),
            "offline (fallback)",
            [f"Live extraction failed ({type(exc).__name__}); offline extractor used."],
        )
