"""Streamlit demo: select client -> run QA -> inspect issues & evidence -> review corrected draft.

Run locally:  streamlit run app.py
Fictional agency (Arbor Growth), synthetic data only.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pandas as pd
import streamlit as st

sys.path.insert(0, str(Path(__file__).resolve().parent / "src"))

from strata_qa.models import QAReport  # noqa: E402
from strata_qa.reporter import CLIENTS, SYNTHETIC_ROOT, run_client_qa  # noqa: E402

CLIENT_LABELS = {
    "voltgear": "VoltGear Accessories (E-commerce)",
    "panelverse": "PanelVerse Unlimited (Subscription)",
    "kestrel": "Kestrel Cloud (B2B SaaS)",
}
VERDICT_STYLE = {
    "SUPPORTED": ("#1b7f3b", "✅ SUPPORTED"),
    "CONTRADICTED": ("#b42318", "❌ CONTRADICTED"),
    "NEEDS_HUMAN_REVIEW": ("#b54708", "⚠️ NEEDS HUMAN REVIEW"),
}
SEVERITY_STYLE = {"ERROR": "#b42318", "WARNING": "#b54708"}


def badge(text: str, color: str) -> str:
    return (
        f'<span style="background:{color};color:white;padding:3px 10px;border-radius:6px;'
        f'font-weight:600;font-size:0.85rem;">{text}</span>'
    )


def approval_banner(report: QAReport) -> None:
    st.markdown(
        badge(report.status, "#7a2e0e") + "&nbsp; "
        + badge("client_ready = false", "#344054"),
        unsafe_allow_html=True,
    )
    st.caption(
        "No automatic path marks this report as client-ready. A human must review and approve it outside this tool."
    )


def results_frame(report: QAReport) -> pd.DataFrame:
    rows = []
    for r in report.results:
        rows.append(
            {
                "Line": r.claim.source_line,
                "Verdict": VERDICT_STYLE[r.status][1],
                "Reason": r.reason.value if r.reason else "",
                "Claim (draft text)": r.claim.raw_text,
                "Expected (engine)": r.expected_display or "",
                "Explanation": r.explanation,
            }
        )
    return pd.DataFrame(rows)


def issues_frame(report: QAReport) -> pd.DataFrame:
    return pd.DataFrame(
        [
            {
                "Severity": i.severity,
                "Code": i.code.value,
                "Channel": i.channel or "",
                "Message": i.message,
                "Evidence": ", ".join(i.evidence),
            }
            for i in report.integrity_issues
        ]
    )


def render_report(report: QAReport) -> None:
    approval_banner(report)
    if report.notes:
        for note in report.notes:
            st.info(note)

    counts = report.counts
    c1, c2, c3, c4, c5 = st.columns(5)
    c1.metric("Supported", counts["SUPPORTED"])
    c2.metric("Contradicted", counts["CONTRADICTED"])
    c3.metric("Needs review", counts["NEEDS_HUMAN_REVIEW"])
    c4.metric("Integrity errors", counts["integrity_errors"])
    c5.metric("Integrity warnings", counts["integrity_warnings"])
    st.caption(
        f"Extractor: `{report.extractor}` · Current window {report.current.start} to {report.current.end} "
        f"({report.current.days_observed} days) · Prior window {report.prior.start} to {report.prior.end} "
        f"({report.prior.days_observed} days)"
    )

    tab_claims, tab_integrity, tab_evidence, tab_draft = st.tabs(
        ["Claims", "Data integrity", "Source evidence", "Draft review"]
    )

    with tab_claims:
        st.dataframe(results_frame(report), width="stretch", hide_index=True)
        st.markdown("**Per-claim evidence**")
        for r in report.results:
            color = VERDICT_STYLE[r.status][0]
            with st.expander(f"Line {r.claim.source_line}: {r.claim.raw_text}"):
                st.markdown(badge(VERDICT_STYLE[r.status][1], color), unsafe_allow_html=True)
                st.write(r.explanation)
                if r.lineage:
                    st.code("\n".join(r.lineage), language="text")

    with tab_integrity:
        if report.integrity_issues:
            frame = issues_frame(report)
            st.dataframe(frame, width="stretch", hide_index=True)
            for issue in report.integrity_issues:
                st.markdown(
                    badge(issue.severity, SEVERITY_STYLE[issue.severity]) + f" &nbsp;`{issue.code.value}`",
                    unsafe_allow_html=True,
                )
        else:
            st.success("No integrity issues found.")

    with tab_evidence:
        st.markdown("**Computed metrics (engine output, unrounded)**")
        table = pd.DataFrame(report.metric_tables).T
        st.dataframe(table, width="stretch")
        with st.expander("Raw source files (first rows)"):
            for csv_path in sorted((SYNTHETIC_ROOT / report.client).glob("*.csv")):
                st.markdown(f"`{csv_path.name}`")
                st.dataframe(pd.read_csv(csv_path).head(8), width="stretch", hide_index=True)

    with tab_draft:
        left, right = st.columns(2)
        with left:
            st.markdown("**Original (Prism draft)**")
            st.code(report.original_draft, language="markdown")
        with right:
            st.markdown("**Corrected draft (requires approval)**")
            st.markdown(report.corrected_draft)
        st.download_button(
            "Download corrected draft (DRAFT, requires approval)",
            data=report.corrected_draft,
            file_name=f"{report.client}_corrected_DRAFT_REQUIRES_APPROVAL.md",
            mime="text/markdown",
        )


def main() -> None:
    st.set_page_config(page_title="Strata AI · Report QA", layout="wide")
    st.title("Strata AI · Campaign Report QA")
    st.caption(
        "Arbor Growth (fictional) · Prism draft audit · Deterministic checks decide every number; "
        "the LLM (optional) only extracts claims. All data is synthetic."
    )

    key_set = bool(os.getenv("GEMINI_API_KEY", "").strip())
    with st.sidebar:
        st.header("Run")
        client = st.selectbox("Client", list(CLIENTS), format_func=lambda c: CLIENT_LABELS[c])
        mode_label = st.radio(
            "Claim extraction",
            ["Offline (deterministic, no API)", "Live Gemini (GEMINI_API_KEY)"],
            index=0,
            help="Live mode is used only when GEMINI_API_KEY is set; otherwise the app falls back to offline.",
        )
        st.caption(f"GEMINI_API_KEY: {'set' if key_set else 'not set'} · model: "
                   f"`{os.getenv('GEMINI_MODEL', 'gemini-3.5-flash-lite')}`")
        run = st.button("Run QA", type="primary", width="stretch")

    if run or "report" not in st.session_state or st.session_state.get("client") != client:
        mode = "auto" if mode_label.startswith("Live") else "offline"
        with st.spinner("Running integrity checks, metrics and claim verification..."):
            st.session_state["report"] = run_client_qa(SYNTHETIC_ROOT / client, mode=mode)
            st.session_state["client"] = client

    render_report(st.session_state["report"])


main()
