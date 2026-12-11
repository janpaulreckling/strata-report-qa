"""CSV ingestion and schema validation.

Each CSV is read by pandas as *text* (nothing is silently coerced), then every row
is validated against `CampaignRow`. Rows that fail validation become INVALID_ROW
issues and are excluded; a file without the required columns becomes a
MISSING_COLUMN issue and is skipped. Ingestion never crashes on dirty data.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pandas as pd
from pydantic import ValidationError

from .models import CampaignRow, IntegrityIssue, ReasonCode

REQUIRED_COLUMNS: tuple[str, ...] = (
    "date",
    "channel",
    "campaign_id",
    "spend",
    "impressions",
    "clicks",
    "conversions",
    "revenue",
    "currency",
)


@dataclass
class ClientData:
    client: str
    frame: pd.DataFrame
    issues: list[IntegrityIssue] = field(default_factory=list)
    source_files: list[str] = field(default_factory=list)
    draft_text: str = ""


def _clean(value: Any) -> Any:
    if isinstance(value, str):
        stripped = value.strip()
        return stripped if stripped else None
    return value


def read_campaign_csv(path: Path) -> tuple[list[CampaignRow], list[IntegrityIssue]]:
    """Read one platform export into validated rows plus any ingestion issues."""
    issues: list[IntegrityIssue] = []
    df = pd.read_csv(path, dtype=str, keep_default_na=False)

    missing = [c for c in REQUIRED_COLUMNS if c not in df.columns]
    if missing:
        issues.append(
            IntegrityIssue(
                code=ReasonCode.MISSING_COLUMN,
                severity="ERROR",
                message=f"{path.name} lacks required columns: {', '.join(missing)}",
                source=path.name,
            )
        )
        return [], issues

    rows: list[CampaignRow] = []
    for idx, record in enumerate(df.to_dict(orient="records")):
        line = idx + 2  # header is line 1
        payload = {key: _clean(val) for key, val in record.items()}
        payload["source_file"] = path.name
        payload["source_line"] = line
        if payload.get("deduplicated") is None:
            payload.pop("deduplicated", None)
        try:
            rows.append(CampaignRow.model_validate(payload))
        except ValidationError as exc:
            first = exc.errors()[0]
            loc = ".".join(str(p) for p in first["loc"])
            issues.append(
                IntegrityIssue(
                    code=ReasonCode.INVALID_ROW,
                    severity="ERROR",
                    message=f"Row excluded: {loc}: {first['msg']}",
                    source=path.name,
                    channel=payload.get("channel"),
                    evidence=[f"{path.name}:{line}"],
                )
            )
    return rows, issues


def rows_to_frame(rows: list[CampaignRow]) -> pd.DataFrame:
    columns = list(CampaignRow.model_fields)
    frame = pd.DataFrame([r.model_dump() for r in rows], columns=columns)
    return frame.sort_values(
        ["date", "channel", "campaign_id", "source_file", "source_line"]
    ).reset_index(drop=True)


def load_client(client_dir: Path) -> ClientData:
    """Load every platform CSV and the draft report of one client folder."""
    all_rows: list[CampaignRow] = []
    issues: list[IntegrityIssue] = []
    files: list[str] = []
    for csv_path in sorted(client_dir.glob("*.csv")):
        files.append(csv_path.name)
        rows, file_issues = read_campaign_csv(csv_path)
        all_rows.extend(rows)
        issues.extend(file_issues)

    draft_path = client_dir / "draft_report.md"
    draft_text = draft_path.read_text(encoding="utf-8") if draft_path.exists() else ""
    return ClientData(
        client=client_dir.name,
        frame=rows_to_frame(all_rows),
        issues=issues,
        source_files=files,
        draft_text=draft_text,
    )
