"""Acceptance cases for task-driven, read-only context across independent histories."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from repobrain_engine.config import use_workspace_settings
from repobrain_engine.hub.context_evidence import EvidenceSet
from repobrain_engine.hub.context_knowledge import _python_test_calls
from repobrain_engine.hub.context_packing import MAX_BUDGET
from repobrain_engine.hub.context_pipeline import _size, query_context
from repobrain_engine.hub.context_response import Page, pack_task
from repobrain_engine.hub.refresh_pipeline import refresh_pipeline
from repobrain_engine.hub.storage import (
    atomic_write_json,
    atomic_write_text,
    knowledge_root,
    read_current_pointer,
)

QUESTION = "退款通过后谁负责入账？"


def _claim(file, symbol, start, end, quote, statement, terms, kind="contract"):
    return {
        "file": file,
        "symbol": symbol,
        "start_line": start,
        "end_line": end,
        "quote": quote,
        "statement": statement,
        "kind": kind,
        "terms": terms,
    }


async def _build(root, claims, monkeypatch):
    from agents import Runner
    from repobrain_engine.hub import agents

    async def run(agent, *args, **kwargs):
        result = "# conventions"
        if agent.name.startswith("RefreshModule_"):
            assert "start_line" in agent.instructions
            result = json.dumps({"claims": claims}, ensure_ascii=False)
        elif agent.name == "ClaimReviewer":
            result = '{"supported":[0],"rejected":[]}'
        elif agent.name == "RefreshGitAgent":
            atomic_write_text(knowledge_root(root) / "modules/_git_insights.md", "# History")
        return SimpleNamespace(final_output=result)

    with monkeypatch.context() as m:
        m.setenv("RB_CONTEXT_FACTS", "1")
        m.setenv("RB_REFRESH_SCAN_ONLY", "0")
        m.setenv("RB_HOST_RUNNER", "")
        m.setenv("OPENAI_API_KEY", "local-test")
        m.setenv("OPENAI_BASE_URL", "")
        m.setattr(Runner, "run", run)
        m.setattr(agents, "create_model", lambda _: "test-model")
        with use_workspace_settings(root):
            result = await refresh_pipeline(root)
            assert result.overall_status == "success", result.failures
            assert (await refresh_pipeline(root)).mode == "noop"


def _query(workspace, **options):
    return query_context(workspace, schema="context.v2", **options)


@pytest.fixture
def members(tmp_path, commit_workspace):
    code = {
        "web": (
            "entry.ts",
            "export function submitRefund() {\n return fetch('/v2/refund', {method:'POST'});\n}\n",
        ),
        "api": (
            "main.py",
            "@app.post('/v2/refund')\ndef issue_refund():\n    publish('refund.approved.v2', order)\n",
        ),
        "worker": (
            "main.py",
            "@bus.subscribe('refund.approved.v2')\ndef credit():\n    gateway.credit(order)\n",
        ),
        "legacy": ("main.py", "@bus.subscribe('refund.approved.v1')\ndef credit():\n    pass\n"),
    }
    for name, (file, text) in code.items():
        atomic_write_text(tmp_path / name / file, text)
        commit_workspace(tmp_path / name)
    atomic_write_json(
        tmp_path / ".repobrain/project.json",
        {
            "project": "shop",
            "members": [{"id": name, "root": name} for name in code],
        },
    )
    return tmp_path


@pytest.mark.asyncio
async def test_model_knowledge_routes_unhinted_business_question_and_respects_scope(
    members, monkeypatch
):
    before = _query(members, task=QUESTION)
    assert before["evidence"] == [] and before["coverage"]["analysis"]["absent"] == 4
    await _build(
        members / "api",
        [
            _claim(
                "main.py",
                "issue_refund",
                1,
                3,
                "publish(",
                "issue_refund publishes approval v2.",
                ["退款通过", "发布事件"],
            )
        ],
        monkeypatch,
    )
    await _build(
        members / "worker",
        [
            _claim(
                "main.py",
                "credit",
                1,
                3,
                "gateway.credit(order)",
                "credit calls the gateway.",
                ["退款入账", "入账", "退款通过"],
            )
        ],
        monkeypatch,
    )
    await _build(
        members / "legacy",
        [
            _claim(
                "main.py",
                "credit",
                1,
                3,
                "credit()",
                "credit is a placeholder for v1 only.",
                ["旧版入账", "历史退款"],
            )
        ],
        monkeypatch,
    )
    pointers = {d: read_current_pointer(members / d) for d in ("api", "worker", "legacy")}
    from agents import Runner

    monkeypatch.setattr(Runner, "run", lambda *a, **kw: pytest.fail("context called a model"))
    doc = _query(members, task=QUESTION, impact=True)
    assert doc["schema"] == "context.v2" and not doc["partial"]
    assert _size(doc) <= 6000
    assert {row["key"] for row in doc["links"]} == {"POST /v2/refund", "refund.approved.v2"}
    assert all(row["confidence"] == "candidate" for row in doc["links"])
    assert {doc["evidence"][x["index"]]["repo"] for x in doc["impact"]} == {"web", "worker"}
    assert any(doc["evidence"][c["index"]]["repo"] == "worker" for c in doc["claims"])
    assert all(c["support"] == "source_located" for c in doc["claims"])
    assert "legacy" not in {doc["evidence"][c["index"]]["repo"] for c in doc["checks"]}
    assert pointers == {d: read_current_pointer(members / d) for d in pointers}
    restricted = _query(members, task=QUESTION, repos=["worker"])
    assert {r["repo"] for r in restricted["evidence"]} == {"worker"}
    assert "issue_refund" not in json.dumps(restricted)
    assert not restricted["links"]

    path = members / "worker/main.py"
    atomic_write_text(path, path.read_text(encoding="utf-8").replace(".v2", ".v3"))
    edited = _query(members, task=QUESTION, impact=True)
    assert "refund.approved.v2" not in {row["key"] for row in edited["links"]}
    assert "credit calls the gateway" not in json.dumps(edited)
    assert edited["coverage"]["analysis"]["stale"] == 1
    assert any("stale" in s.lower() for s in edited["limitations"])
    assert not (members / "web/.repobrain").exists()


@pytest.mark.asyncio
async def test_single_repository_rule_carries_conditions_exceptions_and_fresh_lines(
    tmp_path, commit_workspace, monkeypatch
):
    file = tmp_path / "policy.py"
    atomic_write_text(file, "def allow(mode):\n    if mode == 'manual': return True\n    return False\n")
    commit_workspace(tmp_path)
    claim = _claim(
        "policy.py",
        "allow",
        1,
        3,
        "mode == 'manual'",
        "allow permits manual writes.",
        ["手工修改", "写入策略"],
        "rule",
    )
    claim.update(condition="mode == manual", exceptions=["automatic not covered"])
    await _build(tmp_path, [claim], monkeypatch)
    doc = _query(tmp_path, task="手工修改有什么限制？")
    (rule,) = doc["claims"]
    assert rule["condition"] == "mode == manual"
    assert rule["exceptions"] == ["automatic not covered"]
    assert rule["reviewed"] is True
    assert doc["evidence"][rule["index"]]["lines"] == [1, 3]
    assert doc["checks"] and all(c["kind"] != "test" for c in doc["checks"])
    assert "verified" not in rule["support"]
    root = knowledge_root(tmp_path)
    original = (root / "facts.json").read_bytes()
    atomic_write_text(file, "def allow(mode): return False\n")
    stale = _query(tmp_path, task="手工修改有什么限制？")
    assert not stale["claims"]
    assert "manual writes" not in json.dumps(stale)
    assert (root / "facts.json").read_bytes() == original
    atomic_write_json(root / "facts.json", {"groups": {}})
    broken = _query(tmp_path, anchors=["allow"])
    assert broken["evidence"] and not broken["claims"]
    assert broken["coverage"]["analysis"]["invalid"] == 1
    assert broken["limitations"]


def test_member_pagination_is_bounded_and_bound_to_query_and_versions(members):
    doc = _query(members, anchors=["submitRefund"], budget=1800)
    assert _size(doc) <= 1800
    cursor = doc["continuations"]["repos"]
    page = _query(members, anchors=["submitRefund"], budget=1800, cursor=cursor)
    assert _size(page) <= 1800
    assert {r["id"] for r in page["repos"]} == {"web", "api", "worker", "legacy"}
    with pytest.raises(ValueError, match="continuation"):
        _query(members, anchors=["submitRefund"], repos=["web"], cursor=cursor)
    with pytest.raises(ValueError, match="continuation"):
        _query(members, anchors=["different"], cursor=cursor)
    atomic_write_text(members / "web/entry.ts", "// changed\n")
    with pytest.raises(ValueError, match="continuation"):
        _query(members, anchors=["submitRefund"], cursor=cursor)


def test_frequent_literal_only_materializes_the_current_page(tmp_path, commit_workspace, monkeypatch):
    from repobrain_engine.hub.context_index import Checkout

    atomic_write_text(tmp_path / "many.py", "# recurring_name\n" * 6000)
    commit_workspace(tmp_path)
    calls = []
    original = Checkout.reference

    def record(self, path, start, end):
        calls.append((start, end))
        return original(self, path, start, end)

    monkeypatch.setattr(Checkout, "reference", record)
    opts = {"anchors": ["recurring_name"], "budget": 2200}
    first = _query(tmp_path, **opts)
    assert first["matches"] == 2000
    assert len(calls) <= len(first["evidence"]) + 1
    calls.clear()
    second = _query(tmp_path, cursor=first["continuations"]["evidence"], **opts)
    assert second["matches"] == 2000 and len(calls) <= len(second["evidence"]) + 1
    assert first["evidence"][-1]["lines"][1] < second["evidence"][0]["lines"][0]


def test_final_evidence_page_drops_incomplete_notice(tmp_path, commit_workspace):
    notice = "Evidence page is incomplete. Use the continuation or increase --budget."
    opts = {"anchors": ["recurring_name"], "budget": 2200}

    atomic_write_text(tmp_path / "many.py", "# recurring_name\n" * 120)
    commit_workspace(tmp_path)
    page = _query(tmp_path, **opts)
    assert notice in page["limitations"] and "evidence" in page["continuations"]
    pages = 1
    while "evidence" in page["continuations"]:
        assert notice in page["limitations"]
        page = _query(tmp_path, cursor=page["continuations"]["evidence"], **opts)
        pages += 1
        assert _size(page) <= 2200
    assert pages > 2
    assert notice not in page["limitations"]

    single_dir = tmp_path / "single"
    single_dir.mkdir()
    atomic_write_text(single_dir / "small.py", "# recurring_name\n")
    commit_workspace(single_dir)
    single = _query(single_dir, **opts)
    assert "evidence" not in single["continuations"]
    assert notice not in single["limitations"]


def test_v2_scope_missing_checkout_and_limits_are_visible(members):
    (members / "worker").rename(members / "offline")
    doc = _query(members, task="issue_refund", impact=True)
    assert doc["partial"] and doc["coverage"]["inspected"] == 3
    assert any(r["id"] == "worker" and r["state"] == "unavailable" for r in doc["repos"])
    assert any("worker" in item for item in doc["limitations"])
    with pytest.raises(ValueError, match="Budget"):
        _query(members, task="issue_refund", budget=512)


@pytest.mark.asyncio
async def test_unhinted_rule_also_finds_current_test_call_without_claiming_coverage(
    tmp_path, commit_workspace, monkeypatch
):
    atomic_write_text(tmp_path / "policy.py", "def allow(mode):\n    return mode == 'manual'\n")
    commit_workspace(tmp_path)
    await _build(
        tmp_path,
        [
            _claim(
                "policy.py",
                "allow",
                1,
                2,
                "mode == 'manual'",
                "allow checks the mode.",
                ["准入规则"],
                "rule",
            )
        ],
        monkeypatch,
    )
    task = "准入规则"
    before = _query(tmp_path, task=task)
    assert before["coverage"]["test_locations"] == 0
    atomic_write_text(tmp_path / "tests/test_other.py", "def test_label():\n    assert 'allow()'\n")
    for imported, alias in [
        ("from policy import allow", "allow"),
        ("\ufefffrom policy import allow", "allow"),
        ("from policy import allow as check_mode", "check_mode"),
    ]:
        atomic_write_text(
            tmp_path / "tests/test_policy.py",
            f"{imported}\n\ndef test_manual():\n    assert {alias}('manual')\n",
        )
        after = _query(tmp_path, task=task)
        [row] = [after["evidence"][c["index"]] for c in after["checks"] if c["kind"] == "test"]
        assert (row["path"], row["symbol"], row["lines"]) == ("tests/test_policy.py", "allow", [2, 4])
        assert f"assert {alias}" in row["text"]
        assert after["coverage"]["test_locations"] == 1
    (tmp_path / "tests/test_policy.py").unlink()
    assert _query(tmp_path, task=task)["coverage"]["test_locations"] == 0


def test_explicit_test_import_alias_cites_call_not_import():
    source = "from billing import refund_order as run_refund\n\ndef test_refund():\n    run_refund()"
    assert _python_test_calls(source, {"refund_order"}) == {"refund_order": 4}


@pytest.mark.parametrize(
    "source",
    [
        "\ufeffdef broken(:\n    refund_order()",
        "\ufeff# refund_order()\nexample = 'refund_order()'",
        "from billing import void as run_refund\nrun_refund()",
        "from billing import void as refund_order\nrefund_order()",
        "def test_local():\n    from billing import refund_order as run_refund\n    run_refund()",
        "run_refund()\nfrom billing import refund_order as run_refund",
    ],
)
def test_test_calls_reject_malformed_examples_and_unrelated_imports(source):
    assert _python_test_calls(source, {"refund_order"}) == {}


@pytest.mark.parametrize(
    "body",
    [
        "# run_refund()\nexample = 'run_refund()'",
        "obj.run_refund()",
        "run_refund = other\nrun_refund()",
        "from other import fn as run_refund\nrun_refund()",
        "def test_shadow(run_refund):\n    run_refund()",
        "def run_refund(): pass\nrun_refund()",
    ],
)
def test_test_import_alias_requires_unambiguous_direct_call(body):
    source = "from billing import refund_order as run_refund\n" + body
    assert _python_test_calls(source, {"refund_order"}) == {}


def test_depth_continuation_exposes_third_hop(members, commit_workspace):
    atomic_write_text(
        members / "worker/main.py",
        "@bus.subscribe('refund.approved.v2')\ndef credit():\n    publish('credit.done', order)\n",
    )
    atomic_write_text(members / "notify/main.py", "@bus.subscribe('credit.done')\ndef notify(): pass\n")
    commit_workspace(members / "notify")
    roots = [members / repo for repo in ("web", "api", "worker", "notify")]
    doc = _query(roots, anchors=["submitRefund"])
    assert len(doc["links"]) == 2 and doc["coverage"]["depth_limited"]
    expanded = _query(roots, anchors=["submitRefund"], cursor=doc["continuations"]["depth"])
    assert len(expanded["links"]) == 3 and not expanded["coverage"]["depth_limited"]
    assert "credit.done" in {r["key"] for r in expanded["links"]}


@pytest.mark.asyncio
async def test_evidence_budget_prioritizes_connected_scoped_endpoints(
    tmp_path, commit_workspace, monkeypatch
):
    roots = []
    for repo, scope in (("decoy", "test"), ("pay", "live"), ("orders", "live")):
        root = tmp_path / repo
        roots.append(root)
        subscriber = repo != "orders"
        line = (
            f"@bus.subscribe('settled.v2', namespace='{scope}')\ndef handle(): pass\n"
            if subscriber
            else f"def handle():\n    publish('settled.v2', item, namespace='{scope}')\n"
        )
        atomic_write_text(root / "service.py", line)
        commit_workspace(root)
        rows = [
            _claim(
                "service.py",
                "handle",
                1,
                2,
                "settled.v2",
                f"handle uses the {scope} namespace for order settlement {i}." + "x" * 120,
                ["订单结算", "结算流程", "订单"] if repo == "decoy" else ["结算"],
            )
            for i in range(5)
        ]
        await _build(root, rows, monkeypatch)
    result = _query(roots, task="订单结算流程", impact=True, budget=3400)
    assert result["omitted_claims"] > 0
    assert {row.get("scope") for row in result["evidence"] if row["repo"] != "decoy"} == {"live"}
    assert {result["evidence"][item["index"]]["repo"] for item in result["checks"]} == {"pay", "orders"}
    assert {result["evidence"][claim["index"]]["repo"] for claim in result["claims"][:2]} == {
        "pay",
        "orders",
    }
    seen, covered = set(), set()
    while True:
        assert _size(result) <= 3400
        for item in result["claims"]:
            covered.add((result["evidence"][item["index"]]["repo"], item["statement"]))
        cursor = result["continuations"].get("evidence")
        if not cursor:
            break
        assert cursor not in seen and len(seen) < 15
        seen.add(cursor)
        result = _query(roots, task="订单结算流程", impact=True, budget=3400, cursor=cursor)
    assert len(covered) == 15


@pytest.mark.parametrize("budget", [6000, 100000])
@pytest.mark.parametrize("length", [99900, 120000])
@pytest.mark.parametrize("small", [True, False])
def test_row_no_page_can_hold_does_not_stop_the_query(tmp_path, commit_workspace, budget, length, small):
    """The long line comes before calls.py, which must still be reachable."""
    atomic_write_text(tmp_path / "bundle.js", f"parse_invoice('{'x' * length}')\n")
    if small:
        atomic_write_text(tmp_path / "calls.py", "def use():\n    parse_invoice(1)\n")
    commit_workspace(tmp_path)

    paths, notes, cursor = [], [], None
    for _ in range(4):
        page = _query(tmp_path, task="parse_invoice", budget=budget, cursor=cursor)
        assert _size(page) <= budget
        paths += [row["path"] for row in page["evidence"]]
        notes += [note for note in page["limitations"] if "no page can hold" in note]
        cursor = page["continuations"].get("evidence")
        if not cursor:
            break
    assert cursor is None
    assert paths == (["calls.py"] if small else [])
    assert len(notes) == 1
    assert page["omitted"] >= 1


def test_row_a_larger_budget_can_hold_still_asks_for_it(tmp_path, commit_workspace):
    atomic_write_text(tmp_path / "bundle.js", f"parse_invoice('{'x' * 9000}')\n")
    commit_workspace(tmp_path)
    with pytest.raises(ValueError, match="Increase --budget"):
        _query(tmp_path, task="parse_invoice", budget=6000)
    page = _query(tmp_path, task="parse_invoice", budget=20000)
    assert [row["path"] for row in page["evidence"]] == ["bundle.js"]


def _pages(sizes):
    """Pack rows with texts of the given sizes and follow every continuation."""
    states = [{"id": "app", "state": "live"}]
    items = [
        {"repo": "app", "path": f"{name}.js", "line": 1, "kind": "source", "text": "x" * size}
        for name, size in sizes
    ]
    pages, start = [], 0
    while True:
        page = Page("fingerprint", start=start, is_continuation=bool(pages))
        pages.append(pack_task(states, EvidenceSet(items), budget=MAX_BUDGET, page=page))
        cursor = pages[-1]["continuations"].get("evidence")
        if not cursor:
            return pages
        assert len(pages) < 5
        start = int(cursor.split(".")[2])


def test_near_limit_row_after_an_oversized_row_is_still_returned():
    """The notice about the oversized row must not cost the next row its place."""
    big, small = ("big", MAX_BUDGET), ("small", 5)
    limit = max(
        size
        for size in range(MAX_BUDGET - 700, MAX_BUDGET)
        if _pages([("near", size), big, small])[0]["evidence"][0]["path"] == "near.js"
    )
    for size, expected in [(limit, ["near.js", "small.js"]), (limit + 1, ["small.js"])]:
        pages = _pages([big, ("near", size), small])
        assert [row["path"] for page in pages for row in page["evidence"]] == expected
        assert all(_size(page) <= MAX_BUDGET for page in pages)
        assert all(page["omitted"] == 3 - len(page["evidence"]) for page in pages)
        assert sum("no page can hold" in note for page in pages for note in page["limitations"]) == 1


def test_add_test_locations_splits_matching_test_source_once(tmp_path: Path, commit_workspace, monkeypatch: pytest.MonkeyPatch) -> None:
    """PR #488: add_test_locations populates repo.matches at most once per matching test file."""
    from repobrain_engine.hub import context_knowledge
    from repobrain_engine.hub.context_index import Checkout

    repo_root = tmp_path / "app"
    (repo_root / "tests").mkdir(parents=True)
    test_file = repo_root / "tests" / "test_billing.py"
    source = (
        "\ufefffrom billing import compute_tax as ct, apply_discount\n"
        "def test_flow():\n"
        "    ct(10)\n"
        "    apply_discount(5)\n"
        "    ct(20)\n"
    )
    test_file.write_text(source, encoding="utf-8")
    (repo_root / "tests" / "test_noncall.py").write_text(
        "# compute_tax(1)\nTEXT = 'apply_discount(2)'\n",
        encoding="utf-8",
    )
    (repo_root / "tests" / "test_broken.py").write_text(
        "def test_bad(:\n    compute_tax(1)\n",
        encoding="utf-8",
    )

    commit_workspace(repo_root)

    split_calls: list[str] = []
    orig_read_source = context_knowledge.read_source

    class _TrackedStr(str):
        def splitlines(self, keepends: bool = False):
            split_calls.append(self)
            return super().splitlines(keepends=keepends)

    def _wrapped_read_source(root: Path, rel: str):
        text = orig_read_source(root, rel)
        return _TrackedStr(text) if text is not None else None

    monkeypatch.setattr(context_knowledge, "read_source", _wrapped_read_source)

    repo = Checkout(
        "app",
        repo_root,
        "deadbeef",
        {"tests/test_billing.py", "tests/test_noncall.py", "tests/test_broken.py"},
        False,
        {},
        True,
    )
    items = [
        {"repo": "app", "path": "billing.py", "line": 1, "kind": "source", "symbol": "compute_tax"},
        {"repo": "app", "path": "billing.py", "line": 5, "kind": "source", "symbol": "apply_discount"},
    ]

    context_knowledge.add_test_locations({"app": repo}, items)

    # Exactly one splitlines() call for the two matched symbols in test_billing.py
    assert len(split_calls) == 1
    assert "tests/test_billing.py" in repo.matches
    assert "tests/test_noncall.py" not in repo.matches
    assert "tests/test_broken.py" not in repo.matches
    test_rows = [row for row in items if row["kind"] == "test"]
    assert {row["symbol"] for row in test_rows} == {"compute_tax", "apply_discount"}

    # Pre-populated cache should not be re-split or overwritten
    cached_list = repo.matches["tests/test_billing.py"]
    split_calls.clear()
    items_cached = [
        {"repo": "app", "path": "billing.py", "line": 1, "kind": "source", "symbol": "compute_tax"},
        {"repo": "app", "path": "billing.py", "line": 5, "kind": "source", "symbol": "apply_discount"},
    ]
    context_knowledge.add_test_locations({"app": repo}, items_cached)
    assert len(split_calls) == 0
    assert repo.matches["tests/test_billing.py"] is cached_list
