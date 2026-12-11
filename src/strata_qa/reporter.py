"""End-to-end run for one client, plus the structured QA summary and corrected draft.

Pipeline: raw exports + Prism draft -> ingestion -> integrity -> metrics -> claim extraction
-> verification -> corrected draft (always behind the human-approval gate).

The corrected draft never becomes client-ready automatically. `QAReport.status` and
`QAReport.client_ready` are fixed to the draft/not-ready values in models.py.
"""

from __future__ import annotations

import re
from pathlib import Path

from .claim_extractor import _DECREASE_RE, _INCREASE_RE, _NUMBER_RE, extract_claims
from .ingestion import load_client
from .integrity import run_integrity
from .metrics import metrics_by_scope
from .models import QAReport, ReasonCode, VerificationResult
from .verifier import Tolerance, build_context, format_expected, verify_all

PROJECT_ROOT = Path(__file__).resolve().parents[2]
SYNTHETIC_ROOT = PROJECT_ROOT / "data" / "synthetic"
CLIENTS: tuple[str, ...] = ("voltgear", "panelverse", "kestrel")

HEADER_LINES = (
    "> **STATUS: DRAFT — REQUIRES HUMAN APPROVAL**",
    "> Corrected by strata-report-qa's deterministic checks. Not for client delivery until a human has reviewed and approved it.",
    "",
)


def _corrected_line(result: VerificationResult) -> str:
    claim = result.claim
    if result.status == "SUPPORTED":
        return claim.raw_text
    if result.status == "NEEDS_HUMAN_REVIEW":
        reason = result.reason.value if result.reason else "REVIEW"
        return f"{claim.raw_text}  [NEEDS HUMAN REVIEW: {reason}]"

    text = claim.raw_text
    if result.reason == ReasonCode.DIRECTION_MISMATCH and result.expected_value is not None:
        truth_word = "increased" if result.expected_value > 0 else "decreased"
        wrong = _INCREASE_RE.search(text) or _DECREASE_RE.search(text)
        if wrong is not None:
            text = text[: wrong.start()] + truth_word + text[wrong.end():]
    if result.expected_value is not None and claim.metric is not None:
        value = abs(result.expected_value) if claim.comparison == "wow" else result.expected_value
        replacement = format_expected(claim.metric, value, claim.comparison)
        text = _NUMBER_RE.sub(replacement, text, count=1)
    return f"{text}  [CORRECTED — was: \"{claim.raw_text}\"]"


def render_corrected_draft(draft_text: str, results: list[VerificationResult]) -> str:
    """Original draft with every claim line corrected, flagged, or left alone, plus the approval badge."""
    by_line = {r.claim.source_line: r for r in results}
    out: list[str] = list(HEADER_LINES)
    for line_no, line in enumerate(draft_text.splitlines(), start=1):
        result = by_line.get(line_no)
        if result is None:
            out.append(line)
            continue
        bullet = re.match(r"^(\s*)([-*]|\d+\.)\s+", line)
        prefix = (bullet.group(1) + "- ") if bullet else ""
        out.append(prefix + _corrected_line(result))
    return "\n".join(out) + "\n"


def count_statuses(results: list[VerificationResult], issues: list) -> dict[str, int]:
    counts = {"SUPPORTED": 0, "CONTRADICTED": 0, "NEEDS_HUMAN_REVIEW": 0}
    for r in results:
        counts[r.status] += 1
    counts["integrity_errors"] = sum(1 for i in issues if i.severity == "ERROR")
    counts["integrity_warnings"] = sum(1 for i in issues if i.severity == "WARNING")
    return counts


def run_client_qa(
    client_dir: Path,
    *,
    mode: str = "auto",
    tolerance: Tolerance | None = None,
) -> QAReport:
    """Run the whole pipeline for one client folder and return the report."""
    data = load_client(client_dir)
    integrity = run_integrity(data.frame, data.issues)
    known_channels = sorted({str(c) for c in data.frame["channel"].unique()})

    outcome = extract_claims(data.draft_text, known_channels, mode=mode)  # type: ignore[arg-type]
    ctx = build_context(integrity, known_channels, tolerance)
    results = verify_all(outcome.claims, ctx)

    tables: dict[str, dict[str, float | None]] = {}
    for label, frame in (
        ("current", ctx.current_frame),
        ("prior", ctx.prior_frame),
    ):
        for scope, metric_set in metrics_by_scope(frame).items():
            tables[f"{label}/{scope}"] = {
                k: v for k, v in metric_set.model_dump().items()
            }

    return QAReport(
        client=data.client,
        current=integrity.current,  # type: ignore[arg-type]
        prior=integrity.prior,  # type: ignore[arg-type]
        extractor=outcome.extractor,
        notes=outcome.notes,
        integrity_issues=integrity.issues,
        results=results,
        counts=count_statuses(results, integrity.issues),
        metric_tables=tables,  # type: ignore[arg-type]
        original_draft=data.draft_text,
        corrected_draft=render_corrected_draft(data.draft_text, results),
        extra={"source_files": data.source_files, "known_channels": known_channels},
    )


def run_all_synthetic(mode: str = "offline") -> dict[str, QAReport]:
    return {name: run_client_qa(SYNTHETIC_ROOT / name, mode=mode) for name in CLIENTS}
