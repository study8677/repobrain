"""Offline, deterministic, zero-LLM-API benchmark for RepoBrain Living Knowledge.

Evaluates six core engineering guarantees across synthetic bilingual (EN + ZH)
Git workspaces inside ``tempfile.TemporaryDirectory()``:

- Suite A: Rule & Pitfall Recall Precision, Recall Rate, Top-Priority Ranking,
  and Zero Distractor Pollution (plus end-to-end ``rb-context`` injection when
  wired).
- Suite B: Post-Edit Anchor Drift Detection (unchanged/CRLF 0% false positives,
  modified/deleted 100% ``needs_review`` recall, and ``rebaseline_anchors``
  recovery + broken-anchor rejection).
- Suite C: Deterministic Expiry Detection (past, future, UTC end-of-day
  boundaries, timezone offsets, permanent ``None``, and 0% silent-fresh leaks).
- Suite D: 2-Hit Guardrail Escalation (1st hit stays ``active``, 2nd hit via
  exact ID or bilingual EN/ZH similarity escalates to ``graduated_to_guardrail``)
  and 100% Violation Interception with 0% Clean-Code False Positives.
- Suite E: Polyglot fix drafts and high-noise file-scoped reminders.
- Suite F: Independent drift, age and graduation precision and recall.
"""
from __future__ import annotations

import argparse
import json
import platform
import re
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter
from typing import Any

BENCH_DIR = Path(__file__).resolve().parent
REPO_ROOT = BENCH_DIR.parents[1]
for _candidate in (REPO_ROOT / "cli" / "src", REPO_ROOT / "engine"):
    _path_str = str(_candidate)
    if _path_str in sys.path:
        sys.path.remove(_path_str)
    sys.path.insert(0, _path_str)

from repobrain_engine.hub._utils import redact_secrets, run_git  # noqa: E402
from repobrain_engine.hub.context_pipeline import query_context  # noqa: E402
from repobrain_engine.hub.living_knowledge import (  # noqa: E402
    LEGACY_DECISIONS_RELPATH,
    RULES_FILENAME,
    check_guardrails,
    diagnose_living_knowledge,
    load_decisions,
    load_guardrails,
    load_legacy_decisions_md,
    load_pitfalls,
    query_living_knowledge,
    rebaseline_anchors,
    record_decision,
    record_pitfall,
    render_living_knowledge_markdown,
)
from repobrain_engine.hub.pitfall_extraction import extract_pitfalls  # noqa: E402
from repobrain_engine.hub.storage import (  # noqa: E402
    atomic_write_text,
    control_root,
)

CASES_PATH = BENCH_DIR / "cases.json"


@dataclass
class MetricRow:
    suite: str
    metric: str
    measured: float
    numerator: int
    denominator: int
    comparator: str  # ">=" | "==" | "<="
    target: float
    unit: str = "%"

    @property
    def passed(self) -> bool:
        if self.comparator == ">=":
            return self.measured + 1e-9 >= self.target
        if self.comparator == "<=":
            return self.measured - 1e-9 <= self.target
        return abs(self.measured - self.target) <= 1e-9

    def formatted_measured(self) -> str:
        if self.unit == "%":
            return f"{self.measured:.1f}% ({self.numerator}/{self.denominator})"
        return f"{self.measured:.2f} ({self.numerator}/{self.denominator})"

    def formatted_target(self) -> str:
        if self.unit == "%":
            return f"{self.comparator} {self.target:.1f}%"
        return f"{self.comparator} {self.target:.2f}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "suite": self.suite,
            "metric": self.metric,
            "measured": round(self.measured, 4),
            "numerator": self.numerator,
            "denominator": self.denominator,
            "comparator": self.comparator,
            "target": self.target,
            "unit": self.unit,
            "passed": self.passed,
        }


@dataclass
class SuiteOutcome:
    suite_id: str
    title: str
    elapsed_ms: float
    metrics: list[MetricRow] = field(default_factory=list)
    failures: list[str] = field(default_factory=list)
    details: dict[str, Any] = field(default_factory=dict)

    @property
    def passed(self) -> bool:
        return not self.failures and all(m.passed for m in self.metrics)


def _parse_utc(ts: str) -> datetime:
    raw = ts[:-1] + "+00:00" if ts.endswith(("Z", "z")) else ts
    dt = datetime.fromisoformat(raw)
    if dt.tzinfo is None:
        raise ValueError(f"Timestamp must include timezone: {ts!r}")
    return dt.astimezone(timezone.utc)


def _pct(num: int, den: int) -> float:
    if den == 0:
        raise ValueError("Benchmark denominator must not be zero.")
    return (num / den) * 100.0


def _init_git_workspace(root: Path, files: dict[str, str]) -> None:
    """Materialize a clean synthetic Git checkout inside ``root``."""
    root.mkdir(parents=True, exist_ok=True)
    result = run_git(["init", "-q", "--template="], cwd=root)
    if result.returncode:
        raise RuntimeError(redact_secrets(result.stderr))
    _commit_files(root, files, "seed synthetic workspace")


def _commit_files(root: Path, files: dict[str, str], subject: str) -> None:
    for rel_path, content in files.items():
        atomic_write_text(root / rel_path, content)
    git_steps = (
        ["add", "-f", "--", *sorted(files.keys())],
        [
            "-c",
            "user.name=RepoBrain Benchmark",
            "-c",
            "user.email=benchmark@repobrain.invalid",
            "-c",
            "commit.gpgSign=false",
            "-c",
            "core.hooksPath=.git/hooks",
            "commit",
            "-qm",
            subject,
        ],
    )
    for args in git_steps:
        res = run_git(args, cwd=root)
        if res.returncode != 0:
            detail = redact_secrets(res.stderr.strip() or res.stdout.strip())
            raise RuntimeError(f"Git setup failed ({args[0]}): {detail}")


# ---------------------------------------------------------------------------
# Suite A — Rule & Pitfall Recall Precision / Recall
# ---------------------------------------------------------------------------


def run_suite_a(cases: dict[str, Any], scratch: Path) -> SuiteOutcome:
    t0 = perf_counter()
    ws = scratch / "suite_a_workspace"
    _init_git_workspace(ws, cases["workspace_files"])

    seed_now = _parse_utc(cases["reference_timestamps"]["seed_time"])
    eval_now = _parse_utc(cases["reference_timestamps"]["eval_time"])
    spec = cases["suite_a_recall"]

    # Seed .repobrain/rules.md and legacy .repobrain/decisions/log.md
    ctrl = control_root(ws)
    atomic_write_text(ctrl / RULES_FILENAME, spec["rules_md"])
    atomic_write_text(ctrl / LEGACY_DECISIONS_RELPATH, spec["legacy_decisions_log_md"])

    legacy_entries = load_legacy_decisions_md(ws)
    if len(legacy_entries) != 1:
        raise RuntimeError(f"Expected 1 legacy decision entry, got {len(legacy_entries)}.")
    legacy_id = legacy_entries[0]["id"]

    # Seed pitfalls (including 2-hit graduated guardrail + distractors)
    for p in spec["pitfalls"]:
        first = record_pitfall(
            ws,
            pitfall_id=p["pitfall_id"],
            title=p["title"],
            symptom=p["symptom"],
            root_cause=p.get("root_cause", ""),
            prevention_rule=p["prevention_rule"],
            scope=p.get("scope"),
            anchors=p.get("anchors"),
            terms=p.get("terms"),
            now=seed_now,
        )
        if p.get("graduate"):
            second = record_pitfall(
                ws,
                pitfall_id=p["pitfall_id"],
                title=p["title"],
                symptom=p["symptom"],
                prevention_rule=p["prevention_rule"],
                scope=p.get("scope"),
                now=seed_now,
            )
            if second["status"] != "graduated_to_guardrail":
                raise RuntimeError(f"Seeded pitfall {p['pitfall_id']} failed to graduate.")
        elif first["status"] != "active":
            raise RuntimeError(f"Seeded pitfall {p['pitfall_id']} expected active status.")

    # Seed structured decisions (without duplicating into log.md so legacy_id stays distinct)
    for d in spec["decisions"]:
        record_decision(
            ws,
            decision_id=d["decision_id"],
            title=d["title"],
            decision=d["decision"],
            rationale=d["rationale"],
            invariants=d.get("invariants"),
            scope=d.get("scope"),
            anchors=d.get("anchors"),
            also_append_log_md=False,
            now=seed_now,
        )

    distractor_ids = set(spec["distractor_ids"])
    total_tp = 0
    total_fp = 0
    total_fn = 0
    top_hits = 0
    top_den = 0
    polluted_queries = 0
    rules_Checks_ok = 0
    failures: list[str] = []
    per_query: list[dict[str, Any]] = []

    for q in spec["queries"]:
        expected_pitfalls = set(q["expected_pitfalls"])
        expected_decisions = {
            legacy_id if item == "__LEGACY_GIT_QUOTEPATH__" else item
            for item in q["expected_decisions"]
        }
        expected_all = expected_pitfalls | expected_decisions

        result = query_living_knowledge(
            ws,
            q["query"],
            paths=q.get("paths") or None,
            symbols=q.get("symbols") or None,
            max_pitfalls=5,
            max_decisions=5,
            include_rules=True,
            now=eval_now,
        )

        if result["rules"] is not None and "隐性工程约束" in result["rules"]["content"]:
            rules_Checks_ok += 1
        else:
            failures.append(f"{q['id']}: rules.md was not returned by query_living_knowledge.")

        returned_pitfalls = [item["id"] for item in result["pitfalls"]]
        returned_decisions = [item["id"] for item in result["decisions"]]
        returned_all = set(returned_pitfalls) | set(returned_decisions)

        tp = len(returned_all & expected_all)
        fp = len(returned_all - expected_all)
        fn = len(expected_all - returned_all)
        total_tp += tp
        total_fp += fp
        total_fn += fn

        if returned_all & distractor_ids:
            polluted_queries += 1
            failures.append(
                f"{q['id']}: distractor pollution detected: {sorted(returned_all & distractor_ids)}"
            )
        if fp > 0 or fn > 0:
            failures.append(
                f"{q['id']}: expected={sorted(expected_all)}, got={sorted(returned_all)}"
            )

        expected_top = q.get("expected_top_pitfall")
        if expected_top is not None:
            top_den += 1
            if returned_pitfalls and returned_pitfalls[0] == expected_top:
                top_hits += 1
            else:
                failures.append(
                    f"{q['id']}: expected top pitfall {expected_top!r}, got {returned_pitfalls[:1]}"
                )

        expect_guardrail_id = q.get("expect_guardrail_id")
        if expect_guardrail_id is not None:
            guardrail_ids = [g["id"] for g in result["guardrails"]]
            rendered = render_living_knowledge_markdown(result)
            if expect_guardrail_id not in guardrail_ids or "[GUARDRAIL]" not in rendered:
                failures.append(
                    f"{q['id']}: expected graduated guardrail {expect_guardrail_id!r} in output."
                )

        per_query.append(
            {
                "id": q["id"],
                "modality": q["modality"],
                "tp": tp,
                "fp": fp,
                "fn": fn,
                "returned_pitfalls": returned_pitfalls,
                "returned_decisions": returned_decisions,
            }
        )

    # Tier priority ordering check on same scope:
    # graduated_to_guardrail (tier 0) > active (tier 1) > needs_review (tier 2) > expired (tier 3)
    tier_ws = scratch / "suite_a_tier_order"
    _init_git_workspace(tier_ws, cases["workspace_files"])
    record_pitfall(
        tier_ws,
        pitfall_id="tier-expired",
        title="Temporary MCP migration freeze",
        symptom="Temporary freeze during MCP protocol v0 cutover",
        prevention_rule="Do not register v0 handlers during freeze window.",
        scope=["src/mcp"],
        expires_at="2026-07-10",
        now=seed_now,
    )
    record_pitfall(
        tier_ws,
        pitfall_id="tier-drifted",
        title="Drifted MCP handler constraint",
        symptom="Drifted anchor in MCP handler",
        prevention_rule="Keep REQUEST_CTX reset in finally block.",
        scope=["src/mcp"],
        anchors=[{"file": "src/mcp/handlers.py", "line": 3, "symbol": "handle_tool_call"}],
        now=seed_now,
    )
    record_pitfall(
        tier_ws,
        pitfall_id="tier-active",
        title="Active MCP logging constraint",
        symptom="Unredacted token logged in MCP debug trace",
        prevention_rule="Always redact tenant tokens before logging.",
        scope=["src/mcp"],
        now=seed_now,
    )
    for _ in range(2):
        record_pitfall(
            tier_ws,
            pitfall_id="tier-guardrail",
            title="Graduated MCP os.environ guardrail",
            symptom="Concurrent requests leak os.environ state",
            prevention_rule="Never mutate `os.environ[` in MCP handlers.",
            scope=["src/mcp"],
            now=seed_now,
        )
    # A comment outside the declaration must not demote the handler.
    handler = tier_ws / "src/mcp/handlers.py"
    source = handler.read_text(encoding="utf-8") + "\n# harmless edit\n"
    atomic_write_text(handler, source)
    if any(p["is_drifted"] for p in load_pitfalls(tier_ws, now=eval_now)):
        failures.append("tier_priority_order: unrelated comment caused symbol drift")
    atomic_write_text(handler, source.replace("REQUEST_CTX.reset(reset_tok)", "pass"))
    ranked = query_living_knowledge(tier_ws, paths=["src/mcp/handlers.py"], now=eval_now)
    tier_order = [p["id"] for p in ranked["pitfalls"]]
    expected_tier_order = ["tier-guardrail", "tier-active", "tier-drifted", "tier-expired"]
    top_den += 1
    if tier_order == expected_tier_order:
        top_hits += 1
    else:
        failures.append(
            f"tier_priority_order: expected {expected_tier_order}, got {tier_order}"
        )

    # End-to-End rb-context (query_context) top-priority injection across context.v1 & context.v2
    e2e_probes: list[tuple[str, dict[str, Any], set[str], set[str]]] = [
        (
            "e2e_v1_file_mcp_guardrail",
            {"files": ["src/mcp/handlers.py"], "schema": "context.v1"},
            {"pitfall-mcp-environ"},
            {"decision-mcp-contextvar"},
        ),
        (
            "e2e_v2_symbol_refund",
            {"anchors": ["issue_refund"], "schema": "context.v2"},
            {"pitfall-float-refund"},
            {"decision-refund-idempotency"},
        ),
        (
            "e2e_v2_en_runner_utf8",
            {
                "task": "Windows UnicodeDecodeError cp1252 quotepath in run_git_cmd",
                "schema": "context.v2",
            },
            {"pitfall-win-utf8"},
            {legacy_id},
        ),
        (
            "e2e_v1_zh_zero_code_hit_recall",
            {
                "task": "退款结算金额浮点舍入失真与网关重试防重放幂等键约束",
                "schema": "context.v1",
            },
            {"pitfall-float-refund"},
            {"decision-refund-idempotency"},
        ),
        (
            "e2e_v2_zh_storage_overwrite",
            {
                "task": "状态快照原地覆写导致断电半截损坏",
                "schema": "context.v2",
            },
            {"pitfall-non-atomic-write"},
            set(),
        ),
    ]
    e2e_ok = 0
    e2e_total = len(e2e_probes) + 1  # +1 for tight-budget flooded code evidence probe

    # Direct queries above include first reports. Context only surfaces
    # recurring reports and authorized guardrails. Exercise both states and
    # repeat distractors too, so they remain eligible for the pollution checks.
    single_ids = {p["pitfall_id"] for p in spec["pitfalls"] if not p.get("graduate")}
    for probe_id, kwargs, _, _ in e2e_probes:
        initial = query_context(ws, **kwargs).get("living_knowledge", {})
        if single_ids.intersection(p["id"] for p in initial.get("pitfalls", [])):
            failures.append(f"{probe_id}: context included a one-off pitfall")
    for p in spec["pitfalls"]:
        if p["pitfall_id"] in single_ids:
            record_pitfall(
                ws, pitfall_id=p["pitfall_id"], title=p["title"], symptom=p["symptom"],
                prevention_rule=p["prevention_rule"], scope=p.get("scope"), now=eval_now,
            )

    for probe_id, kwargs, exp_p, exp_d in e2e_probes:
        doc = query_context(ws, **kwargs)
        keys = list(doc.keys())
        lk = doc.get("living_knowledge")
        if (
            isinstance(lk, dict)
            and keys[:2] == ["schema", "living_knowledge"]
            and lk.get("priority") == "highest"
        ):
            got_p = {p["id"] for p in lk.get("pitfalls") or []}
            got_d = {d["id"] for d in lk.get("decisions") or []}
            leaked_distractors = (got_p | got_d) & distractor_ids
            if exp_p <= got_p and exp_d <= got_d and not leaked_distractors:
                e2e_ok += 1
            else:
                failures.append(
                    f"{probe_id}: expected pitfalls>={sorted(exp_p)} decisions>={sorted(exp_d)}, "
                    f"got pitfalls={sorted(got_p)} decisions={sorted(got_d)} distractors={sorted(leaked_distractors)}"
                )
        else:
            failures.append(f"{probe_id}: living_knowledge missing or not top-priority key ({keys[:4]})")

    # Tight-budget E2E probe: flood code evidence in a fresh checkout and ensure graduated guardrail survives first
    tight_ws = scratch / "suite_a_tight_budget_e2e"
    flooded_files = dict(cases["workspace_files"])
    flooded_files["src/mcp/bulk_calls.py"] = (
        "\n".join(
            f"def call_handler_{i}(tok: str) -> str:\n    return handle_tool_call(tok, '/ws/{i}')"
            for i in range(90)
        )
        + "\n"
    )
    _init_git_workspace(tight_ws, flooded_files)
    for _ in range(2):
        record_pitfall(
            tight_ws,
            pitfall_id="pitfall-mcp-environ",
            title="Concurrent MCP tenant credential leak via global environ",
            symptom="Mutating os.environ leaks tenant credentials across concurrent requests",
            prevention_rule="Never mutate `os.environ[` in MCP handlers; use `REQUEST_CTX`.",
            scope=["src/mcp"],
            now=seed_now,
        )
    tight_doc = query_context(
        tight_ws,
        anchors=["handle_tool_call"],
        budget=3500,
        schema="context.v2",
    )
    tight_lk = tight_doc.get("living_knowledge")
    if (
        isinstance(tight_lk, dict)
        and list(tight_doc.keys())[:2] == ["schema", "living_knowledge"]
        and tight_lk.get("priority") == "highest"
        and "pitfall-mcp-environ" in {p["id"] for p in tight_lk.get("pitfalls") or []}
        and len(json.dumps(tight_doc, ensure_ascii=False, separators=(",", ":"))) <= 3500
    ):
        e2e_ok += 1
    else:
        failures.append(f"e2e_v2_tight_budget_guardrail_survival failed: keys={list(tight_doc.keys())}")

    query_count = len(spec["queries"])
    metrics = [
        MetricRow(
            "Suite A",
            "Recall Precision",
            _pct(total_tp, total_tp + total_fp),
            total_tp,
            total_tp + total_fp,
            "==",
            100.0,
        ),
        MetricRow(
            "Suite A",
            "Recall Rate",
            _pct(total_tp, total_tp + total_fn),
            total_tp,
            total_tp + total_fn,
            "==",
            100.0,
        ),
        MetricRow(
            "Suite A",
            "Top-Priority Hit & Tier Order Rate",
            _pct(top_hits, top_den),
            top_hits,
            top_den,
            "==",
            100.0,
        ),
        MetricRow(
            "Suite A",
            "Distractor Pollution Rate",
            _pct(polluted_queries, query_count),
            polluted_queries,
            query_count,
            "==",
            0.0,
        ),
        MetricRow(
            "Suite A",
            "Project Rules (rules.md) Injection Rate",
            _pct(rules_Checks_ok, query_count),
            rules_Checks_ok,
            query_count,
            "==",
            100.0,
        ),
        MetricRow(
            "Suite A",
            "End-to-End rb-context Top-Priority Injection Rate",
            _pct(e2e_ok, e2e_total),
            e2e_ok,
            e2e_total,
            "==",
            100.0,
        ),
    ]
    return SuiteOutcome(
        suite_id="suite_a",
        title="Suite A — Rule & Pitfall Recall Precision / Recall",
        elapsed_ms=round((perf_counter() - t0) * 1000.0, 2),
        metrics=metrics,
        failures=failures,
        details={"queries": per_query, "tier_order": tier_order},
    )


# ---------------------------------------------------------------------------
# Suite B — Post-Edit Drift Detection Accuracy
# ---------------------------------------------------------------------------


def run_suite_b(cases: dict[str, Any], scratch: Path) -> SuiteOutcome:
    t0 = perf_counter()
    ws = scratch / "suite_b_workspace"
    _init_git_workspace(ws, cases["workspace_files"])
    seed_now = _parse_utc(cases["reference_timestamps"]["seed_time"])
    eval_now = _parse_utc(cases["reference_timestamps"]["eval_time"])
    failures: list[str] = []

    # Anchor 4 pitfalls + 3 decisions to real files
    record_pitfall(
        ws,
        pitfall_id="b-unchanged-pitfall",
        title="Unchanged runner UTF-8 constraint",
        symptom="UnicodeDecodeError without UTF-8",
        prevention_rule="Always pass encoding='utf-8' in run_git_cmd.",
        scope=["src/runner"],
        anchors=[
            {
                "file": "src/runner/proc.py",
                "line": 3,
                "end_line": 5,
                "symbol": "run_git_cmd",
                "quote": "encoding=\"utf-8\"",
            }
        ],
        now=seed_now,
    )
    record_decision(
        ws,
        decision_id="b-crlf-decision",
        title="CRLF-normalized anchor stability on Windows autocrlf",
        decision="Keep theme palette tokens deterministic across OS line endings.",
        rationale="CRLF conversion alone must never trigger false anchor drift.",
        scope=["src/ui"],
        anchors=[
            {
                "file": "src/ui/theme.py",
                "line": 1,
                "end_line": 4,
                "symbol": "compile_palette",
                "quote": "def compile_palette",
            }
        ],
        also_append_log_md=False,
        now=seed_now,
    )
    for _ in range(2):
        record_pitfall(
            ws,
            pitfall_id="b-modified-graduated",
            title="Graduated MCP ContextVar guardrail",
            symptom="os.environ leak across requests",
            prevention_rule="Never mutate `os.environ[` in MCP handlers.",
            scope=["src/mcp"],
            anchors=[
                {
                    "file": "src/mcp/handlers.py",
                    "line": 3,
                    "end_line": 9,
                    "symbol": "handle_tool_call",
                    "quote": "REQUEST_CTX.reset(reset_tok)",
                }
            ],
            now=seed_now,
        )
    record_pitfall(
        ws,
        pitfall_id="b-modified-symbol-removed",
        title="Refund rounding anchor with removed symbol",
        symptom="Float rounding loses 1 cent",
        prevention_rule="Use Decimal quantize in issue_refund.",
        scope=["src/payments"],
        anchors=[
            {
                "file": "src/payments/refund.py",
                "line": 6,
                "end_line": 9,
                "symbol": "issue_refund",
                "quote": "ROUND_HALF_UP",
            }
        ],
        now=seed_now,
    )
    record_decision(
        ws,
        decision_id="b-multi-anchor-partial-edit",
        title="Cross-module storage + notification checkpoint policy",
        decision="Flush storage checkpoint before scheduling digest notifications.",
        rationale="Avoid sending digests for uncommitted state.",
        scope=["src/storage", "src/notifications"],
        anchors=[
            {
                "file": "src/storage/state.py",
                "line": 4,
                "end_line": 7,
                "symbol": "save_checkpoint",
                "quote": "os.replace(tmp, target)",
            },
            {
                "file": "src/notifications/mailer.py",
                "line": 3,
                "end_line": 5,
                "symbol": "send_weekly_digest",
                "quote": "random.uniform",
            },
        ],
        also_append_log_md=False,
        now=seed_now,
    )
    record_pitfall(
        ws,
        pitfall_id="b-deleted-pitfall",
        title="Analytics CSV UTF-8 BOM pitfall",
        symptom="Excel BOM corrupts first DictReader header",
        prevention_rule="Use utf-8-sig when reading uploaded CSVs.",
        scope=["src/analytics"],
        anchors=[
            {
                "file": "src/analytics/export_csv.py",
                "line": 4,
                "end_line": 9,
                "symbol": "render_daily_csv",
            }
        ],
        now=seed_now,
    )
    record_decision(
        ws,
        decision_id="b-deleted-decision",
        title="Healthcheck endpoint liveness contract",
        decision="Return HTTP 204 from liveness_probe without DB queries.",
        rationale="Avoid cascading pod restarts on transient DB blips.",
        scope=["src/health"],
        anchors=[
            {
                "file": "src/health/ping.py",
                "line": 1,
                "end_line": 2,
                "symbol": "liveness_probe",
            }
        ],
        also_append_log_md=False,
        now=seed_now,
    )

    # Phase 1: Baseline + CRLF conversion (7 active/graduated records, 0 false positives expected)
    theme_bytes = (ws / "src/ui/theme.py").read_bytes().replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
    (ws / "src/ui/theme.py").write_bytes(theme_bytes)

    phase1_records = {
        r["id"]: r
        for r in [*load_pitfalls(ws, now=eval_now), *load_decisions(ws, now=eval_now)]
    }
    unchanged_fp = 0
    unchanged_total = len(phase1_records)
    for rec_id, rec in phase1_records.items():
        if rec["is_drifted"] or not rec["is_fresh"] or rec["status"] == "needs_review":
            unchanged_fp += 1
            failures.append(f"Phase 1 false drift on {rec_id}: {rec['drift_reasons']}")

    # Phase 2: Apply source edits & deletions
    # 1) Benign refactor on src/mcp/handlers.py (symbol & quote intact at lines 3-9, trailing helper added)
    handlers_src = (ws / "src/mcp/handlers.py").read_text(encoding="utf-8")
    atomic_write_text(
        ws / "src/mcp/handlers.py",
        handlers_src + "\ndef is_authenticated() -> bool:\n    return REQUEST_CTX.get() is not None\n",
    )
    storage_src = (ws / "src/storage/state.py").read_text(encoding="utf-8")
    atomic_write_text(ws / "src/storage/state.py", storage_src + "\nDEFAULT_SUFFIX = \".tmp\"\n")
    for rec in [*load_pitfalls(ws, now=eval_now), *load_decisions(ws, now=eval_now)]:
        if rec["id"] in ("b-modified-graduated", "b-multi-anchor-partial-edit"):
            unchanged_total += 1
            if not rec["is_fresh"]:
                unchanged_fp += 1
                failures.append(f"{rec['id']}: unrelated edit caused symbol drift")

    # Now change the handler itself while preserving its quoted reset call.
    atomic_write_text(ws / "src/mcp/handlers.py", handlers_src.replace("if ctx else", "if ctx and token else"))
    # 2) Breaking refactor on src/payments/refund.py (removes anchored symbol issue_refund & quote ROUND_HALF_UP)
    atomic_write_text(
        ws / "src/payments/refund.py",
        "def acquire_refund_lock(order_id: str, idempotency_key: str) -> str:\n"
        "    return f\"lock:{order_id}:{idempotency_key}\"\n"
        "\ndef execute_refund_v2(order_id: str, amount_cents: int) -> int:\n"
        "    return amount_cents\n",
    )
    # 3) Partial edit on multi-anchor decision (touch src/storage/state.py only, keep symbol/quote intact)
    atomic_write_text(ws / "src/storage/state.py", storage_src.replace('".tmp"', '".pending"'))
    # 4) Delete src/analytics/export_csv.py and src/health/ping.py
    (ws / "src/analytics/export_csv.py").unlink()
    (ws / "src/health/ping.py").unlink()

    phase2 = {
        r["id"]: r
        for r in [*load_pitfalls(ws, now=eval_now), *load_decisions(ws, now=eval_now)]
    }

    # Check untouched + CRLF stay active (2 records)
    for clean_id in ("b-unchanged-pitfall", "b-crlf-decision"):
        unchanged_total += 1
        rec = phase2[clean_id]
        if rec["is_drifted"] or rec["status"] != "active":
            unchanged_fp += 1
            failures.append(f"Phase 2 false drift on untouched {clean_id}: {rec}")

    # Check 3 modified records flipped to needs_review with reason == 'changed'
    modified_ids = (
        "b-modified-graduated",
        "b-modified-symbol-removed",
        "b-multi-anchor-partial-edit",
    )
    modified_hits = 0
    for mod_id in modified_ids:
        rec = phase2[mod_id]
        reasons = [d["reason"] for d in rec["drift"]]
        if rec["status"] == "needs_review" and rec["is_drifted"] and reasons == ["changed"]:
            if mod_id == "b-modified-symbol-removed" and "no longer present" not in rec["drift"][0]["detail"]:
                failures.append(f"{mod_id}: expected missing quote/symbol detail, got {rec['drift']}")
            else:
                modified_hits += 1
        else:
            failures.append(f"{mod_id}: failed modified-anchor drift check: {rec}")

    # Check 2 deleted records flipped to needs_review with reason == 'missing'
    deleted_ids = ("b-deleted-pitfall", "b-deleted-decision")
    deleted_hits = 0
    for del_id in deleted_ids:
        rec = phase2[del_id]
        reasons = [d["reason"] for d in rec["drift"]]
        if (
            rec["status"] == "needs_review"
            and rec["is_drifted"]
            and reasons == ["missing"]
            and rec["drift"][0]["actual_sha256"] is None
        ):
            deleted_hits += 1
        else:
            failures.append(f"{del_id}: failed deleted-anchor drift check: {rec}")

    # Verify query_living_knowledge surfaces [NEEDS_REVIEW] warnings & markdown tags (never silent active!)
    drifted_query = query_living_knowledge(ws, paths=["src/mcp/handlers.py"], now=eval_now)
    drifted_md = render_living_knowledge_markdown(drifted_query)
    if not any("[NEEDS_REVIEW]" in w for w in drifted_query["warnings"]) or (
        "[NEEDS_REVIEW - SOURCE DRIFTED]" not in drifted_md
    ):
        failures.append("query_living_knowledge failed to emit [NEEDS_REVIEW] warning/tag for drifted guardrail.")

    # Phase 3: Re-baseline valid refactors & reject broken/missing anchors (4 checks)
    rebaseline_ok = 0
    rebaseline_total = 4

    rb_grad = rebaseline_anchors(ws, "b-modified-graduated", kind="pitfall", now=eval_now)
    if rb_grad["status"] == "graduated_to_guardrail" and rb_grad["is_fresh"] and not rb_grad["is_drifted"]:
        rebaseline_ok += 1
    else:
        failures.append(f"rebaseline b-modified-graduated did not restore graduated_to_guardrail: {rb_grad}")

    rb_dec = rebaseline_anchors(ws, "b-multi-anchor-partial-edit", kind="decision", now=eval_now)
    if rb_dec["status"] == "active" and rb_dec["is_fresh"] and not rb_dec["is_drifted"]:
        rebaseline_ok += 1
    else:
        failures.append(f"rebaseline b-multi-anchor-partial-edit did not restore active: {rb_dec}")

    try:
        rebaseline_anchors(ws, "b-modified-symbol-removed", kind="pitfall", now=eval_now)
    except ValueError:
        rebaseline_ok += 1
    else:
        failures.append("rebaseline_anchors unexpectedly succeeded when anchored symbol/quote was deleted.")

    try:
        rebaseline_anchors(ws, "b-deleted-pitfall", kind="pitfall", now=eval_now)
    except FileNotFoundError:
        rebaseline_ok += 1
    else:
        failures.append("rebaseline_anchors unexpectedly succeeded when anchored file was deleted.")

    total_correct = (unchanged_total - unchanged_fp) + modified_hits + deleted_hits + rebaseline_ok
    total_checks = unchanged_total + len(modified_ids) + len(deleted_ids) + rebaseline_total

    metrics = [
        MetricRow(
            "Suite B",
            "Unchanged & CRLF False-Drift Rate",
            _pct(unchanged_fp, unchanged_total),
            unchanged_fp,
            unchanged_total,
            "==",
            0.0,
        ),
        MetricRow(
            "Suite B",
            "Modified-Anchor Drift Recall",
            _pct(modified_hits, len(modified_ids)),
            modified_hits,
            len(modified_ids),
            "==",
            100.0,
        ),
        MetricRow(
            "Suite B",
            "Deleted-Anchor Drift Recall",
            _pct(deleted_hits, len(deleted_ids)),
            deleted_hits,
            len(deleted_ids),
            "==",
            100.0,
        ),
        MetricRow(
            "Suite B",
            "Re-baseline Recovery & Guard Accuracy",
            _pct(rebaseline_ok, rebaseline_total),
            rebaseline_ok,
            rebaseline_total,
            "==",
            100.0,
        ),
        MetricRow(
            "Suite B",
            "Overall Drift Classification Accuracy",
            _pct(total_correct, total_checks),
            total_correct,
            total_checks,
            "==",
            100.0,
        ),
    ]
    return SuiteOutcome(
        suite_id="suite_b",
        title="Suite B — Post-Edit Drift Detection Accuracy",
        elapsed_ms=round((perf_counter() - t0) * 1000.0, 2),
        metrics=metrics,
        failures=failures,
        details={"total_checks": total_checks, "total_correct": total_correct},
    )


# ---------------------------------------------------------------------------
# Suite C — Expiry Detection Accuracy
# ---------------------------------------------------------------------------


def run_suite_c(cases: dict[str, Any], scratch: Path) -> SuiteOutcome:
    t0 = perf_counter()
    ws = scratch / "suite_c_workspace"
    _init_git_workspace(ws, cases["workspace_files"])
    ts = cases["reference_timestamps"]
    seed_now = _parse_utc(ts["seed_time"])
    eval_now = _parse_utc(ts["eval_time"])  # 2026-07-15T12:00:00Z
    eod_valid_now = _parse_utc(ts["eod_valid_time"])  # 2026-07-15T23:59:59Z
    eod_cutoff_now = _parse_utc(ts["eod_cutoff_time"])  # 2026-07-16T00:00:00Z
    far_future_now = _parse_utc(ts["far_future_time"])  # 2030-01-01T00:00:00Z
    failures: list[str] = []

    # Seed records covering past date, past UTC instant, exact +08:00 timezone boundary,
    # 1s-future +08:00 boundary, same-day YYYY-MM-DD, future date, None, and drifted+expired precedence
    record_pitfall(
        ws,
        pitfall_id="c-past-date",
        title="Temporary gateway v1 freeze (expired date)",
        symptom="Gateway v1 freeze expired last month",
        prevention_rule="Route refunds to standby gateway during June freeze.",
        scope=["src/payments"],
        expires_at="2026-06-30",
        now=seed_now,
    )
    record_decision(
        ws,
        decision_id="c-past-utc-instant",
        title="Maintenance window read-only lock (expired 1s ago)",
        decision="Reject checkpoint writes during maintenance window.",
        rationale="Database snapshot migration window.",
        scope=["src/storage"],
        expires_at="2026-07-15T11:59:59Z",
        also_append_log_md=False,
        now=seed_now,
    )
    record_pitfall(
        ws,
        pitfall_id="c-exact-tz-offset-cutoff",
        title="Exact +08:00 cutoff hotfix (20:00+08:00 == 12:00Z)",
        symptom="Temporary rate-limit hotfix expiring at 2026-07-15T20:00:00+08:00",
        prevention_rule="Throttle digest batch size to 10 until 20:00 CST.",
        scope=["src/notifications"],
        expires_at="2026-07-15T20:00:00+08:00",
        now=seed_now,
    )
    record_decision(
        ws,
        decision_id="c-1s-after-tz-offset",
        title="1-second-remaining +08:00 window (20:00:01+08:00 > 12:00:00Z)",
        decision="Hold canary rollout until 20:00:01+08:00.",
        rationale="Wait for telemetry flush.",
        scope=["src/notifications"],
        expires_at="2026-07-15T20:00:01+08:00",
        also_append_log_md=False,
        now=seed_now,
    )
    record_pitfall(
        ws,
        pitfall_id="c-same-day-date-only",
        title="Same-day date-only rule (valid through end of 2026-07-15 UTC)",
        symptom="Date-only expires_at must remain active through 23:59:59Z",
        prevention_rule="Keep legacy header compatibility through 2026-07-15.",
        scope=["src/mcp"],
        expires_at="2026-07-15",
        now=seed_now,
    )
    record_decision(
        ws,
        decision_id="c-future-date",
        title="Q4 compliance retention policy",
        decision="Retain audit checkpoints through end of 2026.",
        rationale="Annual audit window.",
        scope=["src/storage"],
        expires_at="2026-12-31",
        also_append_log_md=False,
        now=seed_now,
    )
    record_pitfall(
        ws,
        pitfall_id="c-permanent-no-expiry",
        title="Permanent UTF-8 subprocess invariant",
        symptom="Missing encoding='utf-8' breaks Windows CJK output permanently",
        prevention_rule="Always pass encoding='utf-8' to subprocess.run.",
        scope=["src/runner"],
        expires_at=None,
        now=seed_now,
    )
    for _ in range(2):
        record_pitfall(
            ws,
            pitfall_id="c-expired-drifted-guardrail",
            title="Expired + drifted temporary hotfix guardrail",
            symptom="Temporary forbid on `compile_palette` dark token during hotfix",
            prevention_rule="Do not call `compile_palette(\"legacy\")` during hotfix.",
            scope=["src/ui"],
            anchors=[{"file": "src/ui/theme.py", "line": 1, "symbol": "compile_palette"}],
            expires_at="2026-07-10",
            now=seed_now,
        )
    # Also drift src/ui/theme.py to verify precedence: expired > needs_review > graduated_to_guardrail
    atomic_write_text(
        ws / "src/ui/theme.py",
        (ws / "src/ui/theme.py").read_text(encoding="utf-8") + "\n# post-hotfix cleanup\n",
    )

    def _by_id(moment: datetime) -> dict[str, dict[str, Any]]:
        return {
            r["id"]: r
            for r in [*load_pitfalls(ws, now=moment), *load_decisions(ws, now=moment)]
        }

    at_eval = _by_id(eval_now)
    at_eod_valid = _by_id(eod_valid_now)
    at_eod_cutoff = _by_id(eod_cutoff_now)
    at_far_future = _by_id(far_future_now)

    expired_expectations: list[tuple[str, dict[str, Any]]] = [
        ("c-past-date@eval", at_eval["c-past-date"]),
        ("c-past-utc-instant@eval", at_eval["c-past-utc-instant"]),
        ("c-exact-tz-offset-cutoff@eval", at_eval["c-exact-tz-offset-cutoff"]),
        ("c-expired-drifted-guardrail@eval", at_eval["c-expired-drifted-guardrail"]),
        ("c-same-day-date-only@eod_cutoff", at_eod_cutoff["c-same-day-date-only"]),
        ("c-future-date@far_future", at_far_future["c-future-date"]),
    ]
    active_expectations: list[tuple[str, dict[str, Any]]] = [
        ("c-1s-after-tz-offset@eval", at_eval["c-1s-after-tz-offset"]),
        ("c-same-day-date-only@eval", at_eval["c-same-day-date-only"]),
        ("c-same-day-date-only@eod_valid_23:59:59Z", at_eod_valid["c-same-day-date-only"]),
        ("c-future-date@eval", at_eval["c-future-date"]),
        ("c-permanent-no-expiry@eval", at_eval["c-permanent-no-expiry"]),
        ("c-permanent-no-expiry@far_future_2030", at_far_future["c-permanent-no-expiry"]),
    ]

    expired_tp = 0
    for label, rec in expired_expectations:
        if rec["status"] == "expired" and rec["is_expired"] and not rec["is_fresh"]:
            expired_tp += 1
        else:
            failures.append(f"{label}: expected expired, got status={rec['status']} is_expired={rec['is_expired']}")

    active_tn = 0
    for label, rec in active_expectations:
        if rec["status"] == "active" and not rec["is_expired"] and rec["is_fresh"]:
            active_tn += 1
        else:
            failures.append(f"{label}: expected active, got status={rec['status']} is_expired={rec['is_expired']}")

    # Verify zero silent-fresh leaks across query_living_knowledge, Markdown rendering, and check_guardrails
    silent_leak_checks = 4
    silent_leaks = 0
    q_all = query_living_knowledge(ws, max_pitfalls=20, max_decisions=20, now=eval_now)
    returned_expired = [
        r for r in [*q_all["pitfalls"], *q_all["decisions"]] if r["id"] in {
            "c-past-date",
            "c-past-utc-instant",
            "c-exact-tz-offset-cutoff",
            "c-expired-drifted-guardrail",
        }
    ]
    # 1) Every expired item returned must carry status == 'expired' and is_fresh == False
    if any(r["status"] != "expired" or r["is_fresh"] for r in returned_expired) or len(returned_expired) != 4:
        silent_leaks += 1
        failures.append("Expired records leaked with non-expired status in query_living_knowledge.")
    # 2) Every expired item must emit an explicit [EXPIRED] warning
    expired_warnings = [w for w in q_all["warnings"] if w.startswith("[EXPIRED]")]
    if len(expired_warnings) != 4:
        silent_leaks += 1
        failures.append(f"Expected 4 [EXPIRED] warnings, got {expired_warnings}")
    # 3) Rendered markdown must tag expired items as [EXPIRED] and never [GUARDRAIL] for c-expired-drifted-guardrail
    rendered = render_living_knowledge_markdown(q_all)
    if "[GUARDRAIL] **Expired + drifted temporary hotfix guardrail**" in rendered or (
        "- [EXPIRED] **Expired + drifted temporary hotfix guardrail**" not in rendered
    ):
        silent_leaks += 1
        failures.append("Expired graduated guardrail was rendered as active [GUARDRAIL] instead of [EXPIRED].")
    # 4) check_guardrails must NOT enforce expired guardrails even if violating code exists
    atomic_write_text(
        ws / "src/ui/theme.py",
        (ws / "src/ui/theme.py").read_text(encoding="utf-8") + "\ncompile_palette(\"legacy\")\n",
    )
    gate = check_guardrails(ws, now=eval_now)
    if (gate["status"] != "no_executable_guardrails" or gate["passed"] or gate["exit_code"] != 0
            or gate["checked_guardrails"] != 0 or gate["violations"]):
        silent_leaks += 1
        failures.append(f"Expired guardrail was erroneously enforced by check_guardrails: {gate}")

    metrics = [
        MetricRow(
            "Suite C",
            "Expired Record Detection Recall",
            _pct(expired_tp, len(expired_expectations)),
            expired_tp,
            len(expired_expectations),
            "==",
            100.0,
        ),
        MetricRow(
            "Suite C",
            "Active & Boundary Retention Specificity",
            _pct(active_tn, len(active_expectations)),
            active_tn,
            len(active_expectations),
            "==",
            100.0,
        ),
        MetricRow(
            "Suite C",
            "Silent Fresh-Rule Leak Rate",
            _pct(silent_leaks, silent_leak_checks),
            silent_leaks,
            silent_leak_checks,
            "==",
            0.0,
        ),
    ]
    return SuiteOutcome(
        suite_id="suite_c",
        title="Suite C — Expiry Detection Accuracy",
        elapsed_ms=round((perf_counter() - t0) * 1000.0, 2),
        metrics=metrics,
        failures=failures,
        details={
            "expired_checks": len(expired_expectations),
            "active_checks": len(active_expectations),
            "expired_warnings_count": len(expired_warnings),
        },
    )


# ---------------------------------------------------------------------------
# Suite D — 2-Hit Guardrail Escalation & 100% Violation Interception
# ---------------------------------------------------------------------------


def run_suite_d(cases: dict[str, Any], scratch: Path) -> SuiteOutcome:
    t0 = perf_counter()
    ws = scratch / "suite_d_workspace"
    baseline_files: dict[str, str] = dict(cases["workspace_files"])
    _init_git_workspace(ws, baseline_files)

    seed_now = _parse_utc(cases["reference_timestamps"]["seed_time"])
    eval_now = _parse_utc(cases["reference_timestamps"]["eval_time"])
    spec = cases["suite_d_guardrails"]
    failures: list[str] = []

    escalations = spec["pitfall_escalations"]
    hit1_ok = 0
    hit2_ok = 0
    case_to_guardrail_id: dict[str, str] = {}

    # Step 1: Record 1st hit for every pitfall -> must stay 'active', recurrence_count == 1, 0 guardrails
    for item in escalations:
        h1 = item["first_hit"]
        res1 = record_pitfall(
            ws,
            pitfall_id=h1.get("pitfall_id"),
            title=h1["title"],
            symptom=h1["symptom"],
            root_cause=h1.get("root_cause", ""),
            prevention_rule=h1["prevention_rule"],
            scope=h1.get("scope"),
            now=seed_now,
        )
        if (
            res1["status"] == "active"
            and res1["recurrence_count"] == 1
            and res1["guardrail"] is None
            and res1["recording"]["action"] == "created"
            and not res1["recording"]["escalated"]
        ):
            hit1_ok += 1
        else:
            failures.append(f"{item['case_id']} hit 1 unexpected state: {res1}")

    if load_guardrails(ws) != []:
        failures.append(f"Expected 0 persisted guardrails after 1st hits, got {load_guardrails(ws)}")

    pre_gate = check_guardrails(ws, now=eval_now)
    if (pre_gate["status"] != "no_executable_guardrails" or pre_gate["passed"] or pre_gate["exit_code"] != 0
            or pre_gate["checked_guardrails"] != 0 or pre_gate["violations"]):
        failures.append(f"1st-hit pitfalls must not be enforced as hard guardrails: {pre_gate}")

    # Step 2: Record 2nd hit (exact ID + EN similarity + ZH similarity + bilingual similarity)
    for item in escalations:
        h2 = item["second_hit"]
        res2 = record_pitfall(
            ws,
            pitfall_id=h2.get("pitfall_id"),
            title=h2["title"],
            symptom=h2["symptom"],
            prevention_rule=h2["prevention_rule"],
            scope=h2.get("scope"),
            now=eval_now,
        )
        guardrail = res2.get("guardrail")
        if (
            res2["status"] == "graduated_to_guardrail"
            and res2["recurrence_count"] == 2
            and res2["recording"]["action"] == "merged"
            and res2["recording"]["match"] == item["match_mode"]
            and res2["recording"]["escalated"] is True
            and guardrail is not None
            and bool(guardrail.get("forbidden_regex"))
        ):
            hit2_ok += 1
            case_to_guardrail_id[item["case_id"]] = guardrail["id"]
        else:
            failures.append(f"{item['case_id']} hit 2 failed escalation: {res2}")

    persisted_guardrails = load_guardrails(ws)
    if len(persisted_guardrails) != len(escalations):
        failures.append(
            f"Expected {len(escalations)} guardrails in .repobrain/guardrails.json, got {len(persisted_guardrails)}"
        )

    # Step 2b: Non-escalation specificity on distinct single-hit bugs in same module
    non_escalation_pairs = spec.get("non_escalation_pairs", [])
    non_esc_ok = 0
    for pair in non_escalation_pairs:
        r_first = record_pitfall(ws, now=seed_now, **pair["first"])
        r_second = record_pitfall(ws, now=eval_now, **pair["second"])
        if (
            r_first["status"] == "active"
            and r_second["status"] == "active"
            and r_first["recurrence_count"] == 1
            and r_second["recurrence_count"] == 1
            and r_second["recording"]["action"] == "created"
            and not r_second["recording"]["escalated"]
            and r_first["id"] != r_second["id"]
        ):
            non_esc_ok += 1
        else:
            failures.append(
                f"{pair['pair_id']}: distinct single-hit pitfalls unexpectedly merged/escalated: "
                f"first={r_first['id']}, second={r_second}"
            )
    if len(load_guardrails(ws)) != len(escalations):
        failures.append("Single-hit non-escalation pairs unexpectedly wrote extra guardrails.")

    # Helper to reset workspace source tree between isolated edit scenarios without touching .repobrain/
    def _apply_isolated_tree(edits: dict[str, str]) -> list[Path]:
        created_extra: list[Path] = []
        for rel, content in baseline_files.items():
            atomic_write_text(ws / rel, content)
        for rel, content in edits.items():
            target = ws / rel
            if rel not in baseline_files:
                created_extra.append(target)
            atomic_write_text(target, content)
        return created_extra

    def _cleanup_extras(paths: list[Path]) -> None:
        for p in paths:
            if p.exists():
                p.unlink()

    # Step 3: Violating code edits -> must intercept 100% with exact (guardrail_id, file, line)
    expected_total_violations = 0
    intercepted_exact = 0
    spurious_on_violation_runs = 0

    for scenario in spec["violation_scenarios"]:
        extras = _apply_isolated_tree(scenario["edits"])
        try:
            gate = check_guardrails(ws, now=eval_now)
            expected_set = {
                (case_to_guardrail_id[v["case_id"]], v["file"], int(v["line"]))
                for v in scenario["expected_violations"]
                if v["case_id"] in case_to_guardrail_id
            }
            actual_set = {
                (v["guardrail_id"], v["file"], int(v["line"])) for v in gate["violations"]
            }
            expected_total_violations += len(scenario["expected_violations"])
            matched = len(expected_set & actual_set)
            intercepted_exact += matched
            extra_unexpected = actual_set - expected_set
            spurious_on_violation_runs += len(extra_unexpected)

            if gate["passed"] or gate["exit_code"] != 1 or actual_set != expected_set:
                failures.append(
                    f"{scenario['scenario_id']}: expected violations {sorted(expected_set)}, "
                    f"got {sorted(actual_set)} (status={gate['status']})"
                )
        finally:
            _cleanup_extras(extras)

    # Step 4: Clean & out-of-scope edits -> must pass with 0% false positives
    clean_scenarios = spec["clean_scenarios"]
    clean_false_positives = 0
    clean_checked_files_total = 0

    for scenario in clean_scenarios:
        extras = _apply_isolated_tree(scenario["edits"])
        try:
            gate = check_guardrails(ws, now=eval_now)
            clean_checked_files_total += gate["checked_files"]
            if not gate["passed"] or gate["exit_code"] != 0 or gate["violations"]:
                clean_false_positives += max(1, len(gate["violations"]))
                failures.append(
                    f"{scenario['scenario_id']}: false-positive guardrail violations: {gate['violations']}"
                )
        finally:
            _cleanup_extras(extras)

    clean_den = len(clean_scenarios)
    total_fp = clean_false_positives + spurious_on_violation_runs

    hit1_total = len(escalations) + len(non_escalation_pairs)
    hit1_passed = hit1_ok + non_esc_ok
    metrics = [
        MetricRow(
            "Suite D",
            "1st-Hit & Distinct-Bug Non-Escalation Specificity",
            _pct(hit1_passed, hit1_total),
            hit1_passed,
            hit1_total,
            "==",
            100.0,
        ),
        MetricRow(
            "Suite D",
            "2nd-Hit Auto-Graduation Accuracy (ID + EN/ZH Similarity)",
            _pct(hit2_ok, len(escalations)),
            hit2_ok,
            len(escalations),
            "==",
            100.0,
        ),
        MetricRow(
            "Suite D",
            "Violation Interception Rate (Exact File & Line)",
            _pct(intercepted_exact, expected_total_violations),
            intercepted_exact,
            expected_total_violations,
            "==",
            100.0,
        ),
        MetricRow(
            "Suite D",
            "Clean-Code False Positive Rate",
            _pct(total_fp, clean_den),
            total_fp,
            clean_den,
            "==",
            0.0,
        ),
    ]
    return SuiteOutcome(
        suite_id="suite_d",
        title="Suite D — 2-Hit Guardrail Escalation & 100% Violation Interception",
        elapsed_ms=round((perf_counter() - t0) * 1000.0, 2),
        metrics=metrics,
        failures=failures,
        details={
            "persisted_guardrails": [g["id"] for g in persisted_guardrails],
            "clean_checked_files_total": clean_checked_files_total,
        },
    )


def _classification(suite: str, name: str, expected: set, actual: set,
                    failures: list[str]) -> list[MetricRow]:
    """Compare exact identities so unrelated hits cannot compensate for misses."""
    if actual != expected:
        failures.append(f"{name} missed {sorted(expected - actual)} and added {sorted(actual - expected)}")
    hits = len(expected & actual)
    return [
        MetricRow(suite, f"{name} {label}", _pct(hits, total) if total else 0.0,
                  hits, total, "==", 100.0)
        for label, total in (("Precision", len(actual)), ("Recall", len(expected)))
    ]


def run_suite_e(cases: dict[str, Any], scratch: Path) -> SuiteOutcome:
    """Separate Git candidates from verified reminders in a noisy polyglot checkout."""
    t0 = perf_counter()
    ws = scratch / "suite_e"
    spec = cases["suite_e_polyglot"]
    now = _parse_utc(cases["reference_timestamps"]["eval_time"])
    failures = []
    _init_git_workspace(ws, {**spec["controls"], **spec["before"]})
    expected = set()
    for path, test, subject, body in spec["fixes"]:
        # The existing command has regression coverage, the new command lacks it.
        test_source = (
            "from pathlib import Path\nfrom cli.covered import covered\n"
            "def test_home(): assert covered('~/demo') == Path.home() / 'demo'\n"
            if path == "cli/new.py" else body
        )
        _commit_files(ws, {path: body, test: test_source}, subject)
        head = run_git(["rev-parse", "HEAD"], cwd=ws)
        if head.returncode:
            raise RuntimeError(redact_secrets(head.stderr))
        expected.add((head.stdout.strip(), path))
    for i in range(10):
        _commit_files(ws, {"tests/check.py": f"assert {i} >= 0\n"}, f"fix: test fixture {i}")
    _commit_files(ws, {"cli/covered.py": spec["controls"]["cli/covered.py"] + "# covered\n"},
                  "docs: explain fix flags")
    result = extract_pitfalls(ws)
    actual = {(d["commit"], a["file"]) for d in result["drafts"] for a in d["anchors"]}
    metrics = _classification("Suite E", "Git Draft Anchor", expected, actual, failures)
    if (len(result["drafts"]) != len(expected) or control_root(ws).exists()
            or any(d["scope"] != [a["file"] for a in d["anchors"]] for d in result["drafts"])):
        failures.append("Draft counts, scopes or read-only isolation differed from the fixture.")

    for draft in result["drafts"]:
        path = draft["scope"][0]
        pattern = re.compile(draft["candidate_forbidden_regex"])
        if (not draft["prevention_rule"].startswith("Never use ") or path not in spec["before"]
                or not pattern.search(spec["before"][path])
                or pattern.search((ws / path).read_text(encoding="utf-8"))):
            failures.append(f"Draft does not distinguish the corrected code in {path}")

    # Only reviewed reports enter the store. Identical wording in other modules
    # should not pollute a file-only lookup, even after repeated observations.
    report = {"title": "Workspace path expansion", "symptom": "Tilde resolves below cwd",
              "prevention_rule": "Expand the home directory before resolving a workspace."}
    for i in range(spec["noise_records"]):
        record_pitfall(ws, **report, scope=[f"plugins/{i}/workspace.py"],
                       pitfall_id=f"noise-{i}", now=now)
    wanted, returned = set(), set()
    for i, (path, _, subject, _) in enumerate(spec["fixes"]):
        key = f"lesson-{i}"
        lesson = report if path == "cli/new.py" else {
            "title": subject, "symptom": subject, "prevention_rule": f"Check the regression in {path}."}
        for _ in range(2):
            record_pitfall(ws, **lesson, pitfall_id=key, scope=[path], anchors=[path], now=now)
        wanted.add((path, key))
    for path in [row[0] for row in spec["fixes"]] + list(spec["controls"]):
        packet = query_context(ws, files=[path], budget=6000)
        knowledge = packet.get("living_knowledge") or {}
        lessons = knowledge.get("pitfalls", [])
        returned.update((path, item["id"]) for item in lessons)
        if (len(lessons) > 1 or any(item.get("status") != "advisory_reminder" or item.get("recurrence_count") != 2
                                    or not item.get("source")
                                    or not item["is_fresh"] for item in lessons)
                or knowledge.get("guardrails")
                or len(json.dumps(packet, ensure_ascii=False, separators=(",", ":"))) > 6000):
            failures.append(f"Unexpected reminder provenance, spillover or budget for {path}")
    metrics += _classification("Suite E", "Noisy File Reminder", wanted, returned, failures)
    return SuiteOutcome("suite_e", "Suite E — Polyglot Git Drafts and Scoped Reminders",
                        round((perf_counter() - t0) * 1000, 2), metrics, failures,
                        {"commits": result["scanned"], "noise_records": spec["noise_records"]})


def run_suite_f(cases: dict[str, Any], scratch: Path) -> SuiteOutcome:
    """Cross age with drift, then compare persisted promotions to labeled recurrences."""
    t0 = perf_counter()
    ws = scratch / "suite_f"
    now = _parse_utc(cases["reference_timestamps"]["eval_time"])
    ages = cases["suite_f_decay_days"]
    failures = []
    report = {"title": "Retry duplicates", "symptom": "Retry sends twice",
              "prevention_rule": "Avoid `send_again(` on retries."}
    files = {f"{state}-{days}.py": "send()\n" for days in ages
             for state in ("changed", "missing", "current")}
    _init_git_workspace(ws, files)
    stale, decayed = set(), set()
    for name in files:
        key = Path(name).stem
        state, age = key.split("-")
        record_pitfall(ws, **report, pitfall_id=key, anchors=[name],
                       now=now - timedelta(days=int(age)))
        if state == "changed":
            atomic_write_text(ws / name, "send(1)\n")
        elif state == "missing":
            (ws / name).unlink()
        if state != "current":
            stale.add((key, state))
        if int(age) >= 90:
            decayed.add(key)
    health = diagnose_living_knowledge(ws, now=now)
    actual = {(item["id"], item["reason"]) for item in health["anchor_issues"]}
    metrics = _classification("Suite F", "Stale Anchor", stale, actual, failures)
    metrics += _classification("Suite F", "Age Decay", decayed,
                               {r["id"] for r in health["decayed"]}, failures)
    views = load_pitfalls(ws, now=now)
    correct = 0
    for view in views:
        key = view["id"]
        state, age = key.split("-")
        target = round((0.65 if state == "current" else 0.26) * 2 ** (-int(age) / 90), 6)
        if view["confidence"] == target:
            correct += 1
        else:
            failures.append(f"{key} expected confidence {target}, got {view['confidence']}")
    metrics.append(MetricRow("Suite F", "Drift-Adjusted Confidence Accuracy", _pct(correct, len(files)),
                             correct, len(files), "==", 100.0))

    # Repeat all reports without supplying new evidence. Stale reports must not
    # graduate just because the same ID was seen again.
    expected = {f"current-{days}" for days in ages}
    for name in files:
        record_pitfall(ws, **report, pitfall_id=Path(name).stem, now=now)
    for _ in range(2):
        record_pitfall(ws, **report, pitfall_id="expired", scope=["legacy"],
                       expires_at="2025-01-01", now=now)
    # Generated IDs collide on identical descriptions. Incompatible anchors
    # must stay distinct. Only the first symbol is actually repeated.
    for name in ("queue.py", "mailer.py"):
        atomic_write_text(ws / name, "send()\nretry()\n")
    observations = [("queue.py", "send"), ("queue.py", "retry"), ("mailer.py", "send")]
    ids = []
    for name, symbol in observations + [observations[0]]:
        row = record_pitfall(ws, **report, anchors=[{"file": name, "symbol": symbol}], now=now)
        ids.append(row["id"])
    if len(set(ids[:3])) != 3 or ids[0] != ids[-1] or ids[0] in expected:
        failures.append(f"Distinct source locations or repeated symbol misclassified: {ids}")
    expected.add(ids[0])
    promoted = {rule["pitfall_id"] for rule in load_guardrails(ws)}
    metrics += _classification("Suite F", "Two-Hit Graduation", expected, promoted, failures)
    for row in load_pitfalls(ws, now=now):
        if (row["status"] == "graduated_to_guardrail") != (row["id"] in promoted):
            failures.append(f"Guardrail store disagrees with status for {row['id']}")
        if row["id"] in promoted and (row["recurrence_count"] != 2 or not row["is_fresh"]):
            failures.append(f"Invalid graduation for {row['id']}")
    return SuiteOutcome("suite_f", "Suite F — Anchor Drift, Age Decay and Two-Hit Graduation",
                        round((perf_counter() - t0) * 1000, 2), metrics, failures)


# ---------------------------------------------------------------------------
# Runner & Formatting
# ---------------------------------------------------------------------------


def run_all_benchmarks() -> dict[str, Any]:
    cases = json.loads(CASES_PATH.read_text(encoding="utf-8"))
    started = perf_counter()
    with TemporaryDirectory(prefix="repobrain-living-rules-bench-") as tmp:
        scratch = Path(tmp)
        suites = [
            run_suite_a(cases, scratch),
            run_suite_b(cases, scratch),
            run_suite_c(cases, scratch),
            run_suite_d(cases, scratch),
            run_suite_e(cases, scratch),
            run_suite_f(cases, scratch),
        ]
    total_ms = round((perf_counter() - started) * 1000.0, 2)
    all_metrics = [m for s in suites for m in s.metrics]
    all_failures = [f"[{s.suite_id}] {msg}" for s in suites for msg in s.failures]
    overall_passed = all(s.passed for s in suites)
    return {
        "benchmark": "repobrain-living-rules",
        "benchmark_version": cases["benchmark_version"],
        "overall_passed": overall_passed,
        "total_elapsed_ms": total_ms,
        "environment": {
            "os": f"{platform.system()} {platform.release()} ({platform.machine()})",
            "python": platform.python_version(),
        },
        "summary": {
            "suites_passed": sum(1 for s in suites if s.passed),
            "suites_total": len(suites),
            "metrics_passed": sum(1 for m in all_metrics if m.passed),
            "metrics_total": len(all_metrics),
        },
        "suites": [
            {
                "suite_id": s.suite_id,
                "title": s.title,
                "passed": s.passed,
                "elapsed_ms": s.elapsed_ms,
                "metrics": [m.to_dict() for m in s.metrics],
                "failures": s.failures,
                "details": s.details,
            }
            for s in suites
        ],
        "failures": all_failures,
    }


def render_markdown_report(report: dict[str, Any]) -> str:
    env = report["environment"]
    summary = report["summary"]
    verdict = "PASS" if report["overall_passed"] else "FAIL"
    lines = [
        "# RepoBrain Living Knowledge & Anti-Recurrence Guardrails Benchmark",
        "",
        (f"- **Verdict**: **{verdict}** "
         f"({summary['suites_passed']}/{summary['suites_total']} suites, "
         f"{summary['metrics_passed']}/{summary['metrics_total']} metrics)"),
        "- **Mode**: 100% Offline, Deterministic, Zero-LLM-API (`tempfile.TemporaryDirectory()`)",
        f"- **Environment**: {env['os']} | Python {env['python']} | Total runtime: {report['total_elapsed_ms']:.2f} ms",
        "",
        "## Measured Metrics Summary",
        "",
        "| Suite | Metric | Measured | Target | Status |",
        "| --- | --- | ---: | ---: | :---: |",
    ]
    for suite in report["suites"]:
        for m_dict in suite["metrics"]:
            row = MetricRow(
                suite=m_dict["suite"],
                metric=m_dict["metric"],
                measured=m_dict["measured"],
                numerator=m_dict["numerator"],
                denominator=m_dict["denominator"],
                comparator=m_dict["comparator"],
                target=m_dict["target"],
                unit=m_dict["unit"],
            )
            status = "PASS" if row.passed else "FAIL"
            lines.append(
                f"| {row.suite} | {row.metric} | {row.formatted_measured()} | {row.formatted_target()} | {status} |"
            )

    lines.extend(
        [
            "",
            "## Suite Runtime Breakdown",
            "",
            "| Suite | Title | Runtime (ms) | Status |",
            "| --- | --- | ---: | :---: |",
        ]
    )
    for suite in report["suites"]:
        lines.append(
            f"| `{suite['suite_id']}` | {suite['title']} | {suite['elapsed_ms']:.2f} | "
            f"{'PASS' if suite['passed'] else 'FAIL'} |"
        )

    if report["failures"]:
        lines.extend(["", "## Regressions / Failures", ""])
        for failure in report["failures"]:
            lines.append(f"- {failure}")

    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit the complete benchmark report as JSON.",
    )
    args = parser.parse_args(argv)

    report = run_all_benchmarks()
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(render_markdown_report(report))

    return 0 if report["overall_passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
