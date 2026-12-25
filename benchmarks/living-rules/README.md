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
- **End-to-end `rb-context` (`query_context`) top-priority injection (6 probes across `context.v1` & `context.v2`)**: verifies `living_knowledge` is packed first right after `schema` (`priority="highest"`) across file hints, symbol anchors, English tasks, pure-Chinese zero-code-hit tasks, and tight character budgets (`budget=3500` over 90 flooded code hits).

### Suite B — Post-Edit Drift Detection Accuracy
Anchors 4 pitfalls (including a graduated guardrail) and 3 decisions (including a multi-file decision) to source lines, symbols, quotes, and CRLF-normalized file SHA-256 digests:
- **Unchanged & CRLF checkout normalization**: 7 baseline anchored records + `\n` -> `\r\n` (`autocrlf`) conversion + 2 untouched records post-edit must remain `active` with **0.0% false drift**.
- **Modified anchor files**: benign refactor, symbol/quote-deleting refactor, and partial 1-of-2 anchor modification must immediately flip to `needs_review` with `reason="changed"` and surface `[NEEDS_REVIEW]` freshness warnings.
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

## Measured Results

Real output from running `python3 benchmarks/living-rules/run_benchmark.py`:

```markdown
# RepoBrain Living Knowledge & Anti-Recurrence Guardrails Benchmark

- **Verdict**: **PASS** (4/4 suites, 18/18 metrics)
- **Mode**: 100% Offline, Deterministic, Zero-LLM-API (`tempfile.TemporaryDirectory()`)
- **Environment**: Linux 6.12.115+ (x86_64) | Python 3.13.5 | Total runtime: 454.62 ms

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

## Suite Runtime Breakdown

| Suite | Title | Runtime (ms) | Status |
| --- | --- | ---: | :---: |
| `suite_a` | Suite A — Rule & Pitfall Recall Precision / Recall | 272.77 | PASS |
| `suite_b` | Suite B — Post-Edit Drift Detection Accuracy | 43.82 | PASS |
| `suite_c` | Suite C — Expiry Detection Accuracy | 31.95 | PASS |
| `suite_d` | Suite D — 2-Hit Guardrail Escalation & 100% Violation Interception | 94.14 | PASS |
```
