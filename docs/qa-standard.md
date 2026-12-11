# AI Output & Reporting QA Standard

Owner: Measurement & QA, Strata AI (fictional agency Arbor Growth).
Applies to every AI-drafted report that leaves the agency, including Prism drafts.

## 1. Deterministic code and LLM synthesis are separate jobs

- **Numbers come only from code.** Every metric, delta, percentage and comparison is computed in pure Python (`metrics.py`) from the source exports. No model is asked to add, divide, round or compare.
- **LLMs may extract and phrase, never decide truth.** A model may turn prose into structured claims (`claim_extractor.py`) or draft wording. Whether a claim is true is decided by the deterministic verifier (`verifier.py`).
- **Model output is untrusted input.** It must validate against a closed schema (pydantic). Metric names, channels and units outside the vocabulary become "unsupported", not silently accepted.
- **Rounding happens once, at display time.** Intermediate values keep full precision. Comparisons use an explicit, documented tolerance.

## 2. Mandatory regression tests for every bug

- Every bug found in an AI-generated report or AI-generated code gets a regression test before the fix is merged. The test uses the failing input, such as the sentence or the CSV row that caused the problem.
- Planted-error holdout datasets (`tests/test_e2e_clients.py`) are the acceptance bar. Target: **0 false negatives** (every planted error caught with the right verdict and reason) and **0 false positives** (every valid claim `SUPPORTED`).
- A new client or new report template must add its own holdout scenario before it is used.

## 3. Offline vs. live LLM evaluation

| | Offline (default) | Live Gemini |
|---|---|---|
| Trigger | No `GEMINI_API_KEY`, CI, `pytest` | `GEMINI_API_KEY` set and `RUN_LIVE=1` for tests |
| Cost | Zero | Billed per call |
| Determinism | Fully reproducible | May vary between runs |
| CI | Required, blocks merges | Never runs in CI |
| Pass bar | Full answer key must pass | Same answer key; a miss is logged as a finding, not silently retried |

Rules:
1. Offline tests are the release gate. A change may not merge with failing offline tests.
2. Live runs are evaluation runs. Record the model name (`GEMINI_MODEL`), the extractor label in the report, and any mismatch against the answer key.
3. If a live extraction fails, the app falls back to offline and says so in the report notes. A silent fallback is not allowed.
4. Prompt or model changes must be re-evaluated live against the full answer key before they are adopted.

## 4. Human approval gate before client delivery

- Every corrected draft carries the banner `STATUS: DRAFT — REQUIRES HUMAN APPROVAL`.
- The report model fixes `client_ready = false`. No code path sets it to true.
- No workflow, script, scheduled job or agent may send, publish or mark a report as client-ready. Delivery requires a named human to review the original draft, the corrected draft, the verdicts and the evidence, and to approve it outside this tool.
- `NEEDS_HUMAN_REVIEW` items must be resolved by a person before the report goes out. They are not auto-corrected.

## 5. Verdict rules (summary)

- `CONTRADICTED`: a checkable claim is wrong. Direction flips are always contradictions, whatever the size.
- `NEEDS_HUMAN_REVIEW`: the claim cannot be checked safely. Unknown metric or dimension, cross-platform conversion sums presented as unique purchases, WoW on totals with unequal periods, or no baseline.
- `SUPPORTED`: the value is within tolerance (0.5% relative or 0.01 absolute) and the direction is right.

## 6. Data integrity comes first

- Duplicates are removed before metrics: exact duplicates are a WARNING, key conflicts are an ERROR.
- Missing days per channel and mismatched period day counts are ERRORs. They are reported in the report, not hidden.
- Negative or missing core values are excluded from metrics and reported.
- Mixed currencies are an ERROR until a conversion rule is defined.
