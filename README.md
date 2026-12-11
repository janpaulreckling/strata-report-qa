# strata-report-qa

Campaign Report QA & Verification prototype for **Arbor Growth**, a fictional NYC growth marketing agency, and its internal agentic OS **Strata AI**. It audits the weekly client reports that **Prism**, the measurement agent, drafts.

The tool checks AI-drafted numbers against the platform exports. Deterministic Python decides every number. An LLM is optional and only extracts claims from the draft text.

> **Disclaimer:** Arbor Growth, Strata AI, and all client accounts (VoltGear, PanelVerse, Kestrel Cloud) are fictional entities created with synthetic datasets to model real-world growth marketing reporting and QA workflows.

## Architecture

```
Raw Exports + Prism Draft
        │
        ▼
Integrity Checks        integrity.py   duplicates, missing days, period mismatch,
        │                              currency mix, negative / missing values
        ▼
Deterministic Metrics   metrics.py     spend, CPC, CPA, CTR, ROAS, CAC, WoW deltas
        │                              (pure Python, no rounding until display)
        ▼
Claim Extraction        claim_extractor.py   offline regex parser (default)
        │                                    or Gemini structured extraction (opt-in)
        ▼
Claim Verification      verifier.py    SUPPORTED / CONTRADICTED / NEEDS_HUMAN_REVIEW
        │                              with expected vs. claimed values and lineage
        ▼
Human Review            reporter.py    QA summary + corrected draft behind
                                       "STATUS: DRAFT — REQUIRES HUMAN APPROVAL"
```

Module map (`src/strata_qa/`):

| Module | Job |
|---|---|
| `models.py` | Pydantic schemas: `CampaignRow`, `IntegrityIssue`, `Claim`, `VerificationResult`, `QAReport` |
| `ingestion.py` | CSV loading, schema validation, invalid rows reported not crashed |
| `integrity.py` | Deterministic data-quality checks; dedupes before metrics |
| `metrics.py` | Metric engine; `None` (never `0.0`) on division by zero |
| `claim_extractor.py` | Offline parser and live Gemini extractor, same output type |
| `verifier.py` | Business rules: tolerance, direction flips, attribution guardrail, unsupported evidence |
| `reporter.py` | End-to-end run, QA summary, corrected draft and approval banner |

`app.py` is the Streamlit UI. `docs/qa-standard.md` is the team standard.

## Business rules (enforced in code)

1. **Integrity:** exact duplicates (WARNING) and key conflicts on `(date, channel, campaign_id)` (ERROR) are removed before metrics. Gaps in each channel's 7-day window, unequal observed-day counts between periods, mixed currencies and negative values are reported.
2. **Attribution guardrail:** platform-reported conversions from two or more platforms that are not `deduplicated=True` must not be summed into "unique purchases". Such a claim is `NEEDS_HUMAN_REVIEW` with `ATTRIBUTION_DOUBLE_COUNTING`.
3. **Tolerance:** a numeric claim passes within ±0.5% relative **or** ±0.01 absolute (configurable).
4. **Direction:** a WoW direction flip is always `CONTRADICTED`, regardless of size.
5. **Unsupported evidence:** metrics or dimensions absent from the CSVs are `NEEDS_HUMAN_REVIEW` (`UNSUPPORTED_EVIDENCE`).
6. **Approval gate:** the report model fixes `client_ready = false`. Nothing marks a report client-ready automatically.

## Quickstart

Requires **Python 3.11+**.

```bash
cd strata-report-qa
python3.12 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

pytest -v                 # offline, deterministic test suite (no API key needed)
ruff check src tests app.py

streamlit run app.py      # interactive demo: select client -> Run QA -> inspect
```

## Offline deterministic tests vs. live Gemini runs

### Offline deterministic tests (CI, default)

- Run with `pytest`. They need no network and no API key, and they give the same result every time.
- The tests call the offline extractor explicitly, so a set `GEMINI_API_KEY` does not change their results. `pytest` also runs with `-m "not live"` by default.
- The live Gemini code path is covered by offline tests with a fake client (`test_verifier.py`), so the mapping and fallback logic run without network access.
- `test_metrics.py`, `test_integrity.py` and `test_verifier.py` cover the math, data checks and verdict rules.
- `test_e2e_clients.py` is the holdout suite for VoltGear, PanelVerse and Kestrel. It asserts **0 false negatives** (every planted error caught with the expected verdict and reason) and **0 false positives** (every valid claim `SUPPORTED`).
- CI (`.github/workflows/ci.yml`) runs ruff and pytest on every push and pull request.

### Live Gemini runs (opt-in, billed)

- Set `GEMINI_API_KEY` to use Gemini for claim extraction. Optionally set `GEMINI_MODEL` (default `gemini-2.5-flash`).
- In the app, choose *Live Gemini*. If no key is set, the app uses the offline extractor and says so in the report notes. A failed live call also falls back to offline, with a note.
- Live tests are marked `live` and run only with `RUN_LIVE=1 GEMINI_API_KEY=... pytest -m live`. They are never part of CI.
- The model only extracts claims. It never computes numbers. Its output goes through the same verifier, so the verdicts stay deterministic once the claims are fixed.

```bash
RUN_LIVE=1 GEMINI_API_KEY=your-key pytest -m live -v
```

## Live Gemini Verification

This section records the most recent live run against the real Gemini API. It is separate from the offline suite and is not part of CI. The offline suite (74 tests) remains the release gate.

- **Date:** 2026-12-10
- **Command:** `RUN_LIVE=1 pytest -m live -v` (key read from the macOS Keychain for the run, not stored in the repo)
- **Model:** `gemini-3.5-flash-lite`, set via `GEMINI_MODEL`. The default in code, `gemini-2.5-flash`, returned `404 NOT_FOUND` ("no longer available to new users") on this key, so the default needs updating.
- **Pytest result:** `2 failed, 1 passed, 74 deselected`

| Client | Pytest | Valid claims `SUPPORTED` | Planted errors caught | Planted errors missed |
|---|---|---|---|---|
| VoltGear | PASS | 4 / 4 | 2 / 2 | none |
| PanelVerse | FAIL | 3 / 3 | 1 / 2 (`PERIOD_MISMATCH`) | "Blended CPA dropped by 20%": `NEEDS_HUMAN_REVIEW` / `UNSUPPORTED_EVIDENCE` instead of `CONTRADICTED` / `DIRECTION_MISMATCH` |
| Kestrel | FAIL | 3 / 3 | 1 / 2 (organic webinar: `UNSUPPORTED_EVIDENCE`) | "Blended CAC decreased by 18%": `NEEDS_HUMAN_REVIEW` / `UNSUPPORTED_EVIDENCE` instead of `CONTRADICTED` / `DIRECTION_MISMATCH` |

**Result: 0 false positives, 2 false negatives out of 6 planted errors.**

**Root cause of the two misses:** the model extracted "Blended" correctly as a scope word but put it into `unknown_dimensions`. The prompt lists unknown dimensions as "anything named that is not a channel", and "blended" fits that description. The verifier then correctly reports "dimension not present in source CSVs", so the claim is never checked for direction. The offline parser does not have this problem.

**Planned fix (not yet applied):** treat "blended", "overall", "total" and "all channels" as a scope with no channel filter. Apply this in the prompt and as a deterministic normalization in `draft_to_claim`. Add a regression test for the exact claim lines, then re-run the live suite.

**Not claimed:** these results show one live run on 2026-12-10 with one model. Model output can vary between runs, and a later run may differ.

## Synthetic data

| Client | Channels | Planted data issues | Planted report errors |
|---|---|---|---|
| VoltGear Accessories | google_ads, meta_ads, amazon_retail | 1 exact duplicate (meta_ads), 1 missing day (amazon_retail) | Sums Meta + Google conversions as unique purchases; wrong Google ROAS |
| PanelVerse Unlimited | paid_social, paid_search | Prior comparison period has 3 days, current has 7 | "Blended CPA dropped by 20%" when it rose |
| Kestrel Cloud | linkedin_ads, google_search | None (clean) | "Blended CAC decreased by 18%" when it rose; "organic webinar pipeline" not in any CSV |

The CSVs are generated from a fixed seed by `scripts/generate_synthetic_data.py` (re-running it reproduces the committed files byte for byte) and checked in as data. Prism's drafts are in each client folder as `draft_report.md`. Each bullet in a draft is one claim.

## Writing drafts the parser can read

- Each bullet (`- ...`) that states a number or a direction is one claim. Headings and prose are ignored.
- Name channels as they appear in the data (for example "Google Ads", "Meta Ads", "Paid search", "LinkedIn Ads").
- Use "week over week" or "WoW" for changes, and "rose" / "dropped" for direction. Avoid "up" or "down" unless you mean a change.
- Write numbers with two decimals. The tolerance is designed for that precision.

## Project layout

```
strata-report-qa/
├── .github/workflows/ci.yml
├── data/synthetic/{voltgear,panelverse,kestrel}/   CSV exports + draft_report.md
├── docs/qa-standard.md
├── scripts/generate_synthetic_data.py              reproducible synthetic CSVs
├── src/strata_qa/                                   models, ingestion, integrity, metrics,
│                                                    claim_extractor, verifier, reporter
├── tests/                                           test_metrics, test_integrity,
│                                                    test_verifier, test_e2e_clients
├── app.py
├── pyproject.toml
└── requirements.txt
```

## Limits (be honest about these)

- The offline parser is rule-based. It handles the draft conventions above, not arbitrary prose. Claims it cannot parse are not verified, so review drafts that stray from the conventions.
- Subset sums (for example "Meta + Google spend") are computed over the named channels. Overall claims without channel names use all channels.
- Currency conversion is not implemented. Mixed currencies are flagged as errors.
- Gemini output is not benchmarked beyond the three holdout clients.
