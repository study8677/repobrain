# Living Knowledge & Anti-Recurrence Guardrails Benchmark (`living-rules`)

Offline, deterministic, **zero-LLM-API** benchmark suite evaluating RepoBrain's **hidden engineering constraints and anti-recurrence pitfalls** (`隐性工程约束与防复发踩坑`) engine across realistic bilingual (English + Chinese) engineering scenarios.

Every suite executes inside isolated synthetic Git checkouts under `tempfile.TemporaryDirectory()`, requires no API keys or model refresh, leaves zero files behind in the repository, and exits non-zero if any recall, freshness, graduation, or violation-interception metric regresses.

## How to Run

After [local setup](../../CONTRIBUTING.md#local-setup), run directly from the repository root (no manual `PYTHONPATH` required):

```bash
python3 benchmarks/living-rules/run_benchmark.py
python3 benchmarks/living-rules/run_benchmark.py --json
```

- Exit code `0`: all suites and metric thresholds pass.
- Exit code `1`: one or more recall, drift, expiry, escalation, or guardrail-interception assertions regressed.

## Benchmark Design & Suites

Fixtures live in [`cases.json`](cases.json) and model a multi-module service checkout (`src/payments/`, `src/runner/`, `src/storage/`, `src/mcp/`, `src/health/`) alongside unrelated distractor subsystems (`src/ui/`, `src/analytics/`, `src/notifications/`). All freshness and expiry checks run against fixed UTC timestamps (`now=...`) for 100% reproducibility.

### Suite A — Rule & Pitfall Recall Precision / Recall
Seeds `.repobrain/rules.md`, `.repobrain/pitfalls.jsonl` (active pitfalls, a 2-hit graduated guardrail, and unrelated module distractors), `.repobrain/decisions.jsonl`, and a legacy `.repobrain/decisions/log.md` entry. Evaluates 13 queries across five modalities plus a same-scope 4-tier priority ranking check:
- **Path-prefix queries** (`src/payments/refund.py`, `src/mcp/handlers.py`, `src/storage/state.py`)
- **Symbol queries** (`run_git_cmd`, `issue_refund` / `acquire_refund_lock`, `RequestContext` / `handle_tool_call`)
- **English keyword queries** (Windows `UnicodeDecodeError` + legacy `core.quotepath=false`, crash-safe `os.replace` checkpoints, asyncio `ContextVar` isolation)
- **Chinese keyword queries** (`退款结算金额浮点舍入失真与网关重试防重放幂等键约束`, `MCP 服务多租户串号与环境变量污染风险`, `状态快照原地覆写导致断电半截损坏`)
- **Unseeded clean-module negative query** (`src/health/ping.py` `liveness_probe`) verifying **0.0% distractor pollution**
- **Tier priority ordering**: verifies `graduated_to_guardrail` (`[GUARDRAIL]`) > `active` (`[PITFALL]`) > `needs_review` (`[NEEDS_REVIEW - SOURCE DRIFTED]`) > `expired` (`[EXPIRED]`).
- **End-to-end `rb-context` (`query_context`) top-priority injection (6 probes across `context.v1` & `context.v2`)** checks that one-off reports stay out of context. After a second observation of each report, including distractors, the probes verify that `living_knowledge` follows `schema` with `priority="highest"` across file hints, symbols, English and Chinese tasks, and a tight budget of 3,500 characters over 90 code hits.

### Suite B — Post-Edit Drift Detection Accuracy
Anchors 4 pitfalls (including a graduated guardrail) and 3 decisions (including a multi-file decision) to source lines, symbols, quotes, and CRLF-normalized file SHA-256 digests:
- **Unchanged declarations** must remain fresh after CRLF conversion and unrelated additions elsewhere in the file, with **0.0% false drift**.
- **Modified declarations** must trigger `needs_review` with `reason="changed"` and surface `[NEEDS_REVIEW]` freshness warnings. Cases cover changing a handler while retaining its quote, removing a symbol and quote, and changing one of two anchored declarations.
- **Deleted anchor files**: removed source files immediately flip anchored pitfalls and decisions to `needs_review` with `reason="missing"`.
- **Re-baselining (`rebaseline_anchors`)**: valid refactors restore `active` / `graduated_to_guardrail`, while broken symbol/quote spans and missing files deterministically raise `ValueError` / `FileNotFoundError`.

### Suite C — Deterministic Expiry Detection Accuracy
Evaluates pitfalls, decisions, and a drifted+expired temporary hotfix guardrail across deterministic UTC timestamps (`2026-07-15T12:00:00Z`, `2026-07-15T23:59:59Z`, `2026-07-16T00:00:00Z`, `2030-01-01T00:00:00Z`):
- **Expired cutoffs**: past `YYYY-MM-DD`, past UTC `Z` timestamp, exact `+08:00` timezone-offset instant (`2026-07-15T20:00:00+08:00 == 12:00:00Z`), next-day midnight UTC date rollover, and `expired > needs_review > graduated_to_guardrail` status precedence.
- **Active & permanent retention**: 1-second-remaining `+08:00` window, same-day `YYYY-MM-DD` through `23:59:59Z`, future dates, and `expires_at=None` permanent invariants.
- **Zero silent-fresh leaks**: expired rules always carry `status="expired"`, emit `[EXPIRED]` warnings, render as `[EXPIRED]` (never `[GUARDRAIL]`), and are skipped by `check_guardrails`.

### Suite D — 2-Hit Guardrail Escalation & 100% Violation Interception
Simulates recurring engineering mistakes and CI guardrail gating:
- **1st hit & distinct-bug specificity (7 checks)**: 5 first-time pitfalls plus 2 same-module distinct-bug pairs (shared title prefix with unrelated symptoms, and distinct explicit `pitfall_id`s) stay `active` (`recurrence_count=1`) without writing premature hard guardrails.
- **2nd hit auto-graduation (5 cases)**: exact-ID recurrence, English semantic similarity (`os.environ[` / `os.putenv(`), Chinese semantic similarity (`float(amount` / `round(float(`), bilingual storage overwrite similarity (`target.write_text(` / `open(target, "w")`), and 2nd-hit backtick pattern adoption (`pickle.loads(`) all escalate to `graduated_to_guardrail` and sync `.repobrain/guardrails.json`.
- **Violation interception & clean-code specificity**: applies 5 violating edit scenarios (9 exact `(guardrail_id, file, line)` violations, including nested subdirectories) and 3 clean/out-of-scope scenarios, requiring **100.0% exact file+line interception** and **0.0% clean-code false positives**.

### Suite E — Polyglot Git drafts and scoped reminders

A 17-commit history mixes fixes in Python, TypeScript, Go, Java and Rust
with test-only fixes and unrelated changes. Each fix replaces a production expression. The benchmark matches commit
IDs and anchors exactly, replays the draft regex against both versions,
checks that scopes exclude tests and verifies that previewing creates no store.

A separate retrieval check adds 50 similarly worded distractions and five
twice-observed prose lessons to the same checkout. They must remain advisory. Seven file queries check the
6,000-character response budget and the source of each reminder. For #427,
the new workspace command receives one home-expansion reminder. The
covered command and an unrelated edit receive none. This measures
retrieval from explicitly scoped reports. It does not infer test coverage.

### Suite F — Drift, age and two-hit graduation

The fixture crosses current, changed and missing files with ages of 0, 89,
90 and 180 days. It checks the exact record IDs and reasons for drift,
the 90-day decay boundary and the confidence of all 12 records.
Repeat observations then exercise graduation with stale and expired
controls. Three additional reports share identical wording across different
files and symbols. Only the repeated symbol should graduate. Precision and
recall compare the expected pitfall IDs with the persisted guardrail sources.

## Measured Results

Measured with `python3 benchmarks/living-rules/run_benchmark.py` on the
v1.1.0 synthetic fixtures. Runtime varies by machine.

```markdown
# RepoBrain Living Knowledge & Anti-Recurrence Guardrails Benchmark

- **Verdict**: **PASS** (6/6 suites, 29/29 metrics)
- **Mode**: 100% Offline, Deterministic, Zero-LLM-API (`tempfile.TemporaryDirectory()`)
- **Environment**: Linux 6.12.115+ (x86_64) | Python 3.13.5 | Total runtime: 1559.69 ms

## Measured Metrics Summary

| Suite | Metric | Measured | Target | Status |
| --- | --- | ---: | ---: | :---: |
| Suite A | Recall Precision | 100.0% (22/22) | == 100.0% | PASS |
| Suite A | Recall Rate | 100.0% (22/22) | == 100.0% | PASS |
| Suite A | Top-Priority Hit & Tier Order Rate | 100.0% (13/13) | == 100.0% | PASS |
| Suite A | Distractor Pollution Rate | 0.0% (0/13) | == 0.0% | PASS |
| Suite A | Project Rules (rules.md) Injection Rate | 100.0% (13/13) | == 100.0% | PASS |
| Suite A | End-to-End rb-context Top-Priority Injection Rate | 100.0% (6/6) | == 100.0% | PASS |
| Suite B | Unchanged & CRLF False-Drift Rate | 0.0% (0/9) | == 0.0% | PASS |
| Suite B | Modified-Anchor Drift Recall | 100.0% (3/3) | == 100.0% | PASS |
| Suite B | Deleted-Anchor Drift Recall | 100.0% (2/2) | == 100.0% | PASS |
| Suite B | Re-baseline Recovery & Guard Accuracy | 100.0% (4/4) | == 100.0% | PASS |
| Suite B | Overall Drift Classification Accuracy | 100.0% (18/18) | == 100.0% | PASS |
| Suite C | Expired Record Detection Recall | 100.0% (6/6) | == 100.0% | PASS |
| Suite C | Active & Boundary Retention Specificity | 100.0% (6/6) | == 100.0% | PASS |
| Suite C | Silent Fresh-Rule Leak Rate | 0.0% (0/4) | == 0.0% | PASS |
| Suite D | 1st-Hit & Distinct-Bug Non-Escalation Specificity | 100.0% (7/7) | == 100.0% | PASS |
| Suite D | 2nd-Hit Auto-Graduation Accuracy (ID + EN/ZH Similarity) | 100.0% (5/5) | == 100.0% | PASS |
| Suite D | Violation Interception Rate (Exact File & Line) | 100.0% (9/9) | == 100.0% | PASS |
| Suite D | Clean-Code False Positive Rate | 0.0% (0/3) | == 0.0% | PASS |
| Suite E | Git Draft Anchor Precision | 100.0% (5/5) | == 100.0% | PASS |
| Suite E | Git Draft Anchor Recall | 100.0% (5/5) | == 100.0% | PASS |
| Suite E | Noisy File Reminder Precision | 100.0% (5/5) | == 100.0% | PASS |
| Suite E | Noisy File Reminder Recall | 100.0% (5/5) | == 100.0% | PASS |
| Suite F | Stale Anchor Precision | 100.0% (8/8) | == 100.0% | PASS |
| Suite F | Stale Anchor Recall | 100.0% (8/8) | == 100.0% | PASS |
| Suite F | Age Decay Precision | 100.0% (6/6) | == 100.0% | PASS |
| Suite F | Age Decay Recall | 100.0% (6/6) | == 100.0% | PASS |
| Suite F | Drift-Adjusted Confidence Accuracy | 100.0% (12/12) | == 100.0% | PASS |
| Suite F | Two-Hit Graduation Precision | 100.0% (5/5) | == 100.0% | PASS |
| Suite F | Two-Hit Graduation Recall | 100.0% (5/5) | == 100.0% | PASS |

## Suite Runtime Breakdown

| Suite | Title | Runtime (ms) | Status |
| --- | --- | ---: | :---: |
| `suite_a` | Suite A — Rule & Pitfall Recall Precision / Recall | 447.85 | PASS |
| `suite_b` | Suite B — Post-Edit Drift Detection Accuracy | 74.90 | PASS |
| `suite_c` | Suite C — Expiry Detection Accuracy | 74.93 | PASS |
| `suite_d` | Suite D — 2-Hit Guardrail Escalation & 100% Violation Interception | 152.97 | PASS |
| `suite_e` | Suite E — Polyglot Git Drafts and Scoped Reminders | 569.48 | PASS |
| `suite_f` | Suite F — Anchor Drift, Age Decay and Two-Hit Graduation | 220.08 | PASS |
```
