"""Exercise real Git worktrees and the public context command without a provider."""

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from repobrain_engine import _cli_entry
from repobrain_engine.hub import context_index
from repobrain_engine.hub._utils import run_git
from repobrain_engine.hub.context_pipeline import (
    _literal_hits,
    _normalized_file_path,
    _pack,
    _size,
    query_context,
)
from repobrain_engine.hub.project_pipeline import (
    project_status,
    refresh_project,
)
from repobrain_engine.hub.project_scope import resolve_scope
from repobrain_engine.hub.storage import (
    atomic_write_json,
    atomic_write_text,
    knowledge_root,
    read_current_pointer,
)


@pytest.mark.parametrize("schema", ["context.v1", "context.v2"])
@pytest.mark.parametrize(
    "hint", ["", "   ", "./", "././", "api:", "api:./", "api:   "]
)
def test_empty_file_hints_rejected_before_workspace_loading(tmp_path, schema, hint):
    with pytest.raises(ValueError, match="File hints must name a nonempty path"):
        query_context(tmp_path / "missing", task="refund", schema=schema, files=[hint])


def test_file_hint_normalization_preserves_valid_paths():
    assert _normalized_file_path("./src/a.py") == "src/a.py"
    assert _normalized_file_path("api:./src/my file.py") == "src/my file.py"


@pytest.fixture
def shop(tmp_path, commit_workspace):
    members = {
        "web": (
            "entry.ts",
            "export function submitRefund() {\n return fetch('/v2/refund', {method:'POST'});\n}",
        ),
        "api": (
            "main.py",
            "@app.post('/v2/refund')\ndef issue_refund():\n    publish('refund.approved.v2', order)\n",
        ),
        "worker": (
            "main.py",
            "@bus.subscribe('refund.approved.v2')\ndef credit():\n    gateway.credit(order)\n",
        ),
        "legacy": (
            "main.py",
            "@bus.subscribe('refund.approved.v1')\ndef credit():\n    pass\n",
        ),
    }
    for name, (file, source) in members.items():
        atomic_write_text(tmp_path / name / file, source)
        commit_workspace(tmp_path / name)
    atomic_write_json(
        tmp_path / ".repobrain/project.json",
        {"project": "shop", "members": [{"id": n, "root": n} for n in members]},
    )
    return tmp_path


def _links(doc):
    rows = doc["evidence"]
    return {
        (rows[e["source"]]["repo"], rows[e["target"]]["repo"], e["kind"])
        for e in doc["links"]
    }


def test_query_is_read_only_and_expansion_validates_current_source(shop):
    doc = query_context(shop, task="追踪退款", anchors=["submitRefund"])
    assert not doc["partial"]
    assert all(r["state"] == "source_only" for r in doc["repos"])
    assert _links(doc) == {("web", "api", "http"), ("api", "worker", "event")}
    assert all(e["confidence"] == "candidate" for e in doc["links"])
    assert not any((shop / r["id"] / ".repobrain").exists() for r in doc["repos"])
    refs = [e["ref"] for e in doc["evidence"] if e["repo"] in ("web", "worker")]
    expanded = query_context(shop, expand=refs)
    assert len(expanded["evidence"]) == len(refs)
    with pytest.raises(ValueError, match="out-of-scope"):
        query_context(shop, expand=refs, repos=["api"])
    atomic_write_text(shop / "worker/main.py", "def changed(): pass")
    with pytest.raises(ValueError, match="Stale"):
        query_context(shop, expand=refs)


def test_anchor_supplies_terms_for_a_question_in_another_language(shop):
    task = "退款通过后谁负责入账？"
    assert query_context(shop, task=task)["evidence"] == []

    doc = query_context(shop, task=task, anchors=["submitRefund"])
    assert _links(doc) == {("web", "api", "http"), ("api", "worker", "event")}
    assert all(e["confidence"] == "candidate" for e in doc["links"])
    assert "legacy" not in {row["repo"] for row in doc["evidence"]}
    assert all(r["state"] == "source_only" for r in doc["repos"])
    assert _links(query_context(shop, anchors=["/v2/refund"])) == _links(doc)

    downstream = query_context(shop, anchors=["gateway.credit"])
    assert {row["repo"] for row in downstream["evidence"]} == {"worker"}
    assert downstream["links"] == []


def test_indexed_dirty_deleted_and_untracked_overlays(shop, monkeypatch):
    result = refresh_project(shop, scan_only=True)
    assert not result["partial"], result

    extract = context_index.extract_relations
    inspected = []

    def tracked(path, text):
        inspected.append(text)
        return extract(path, text)

    with monkeypatch.context() as m:
        m.setattr(context_index, "extract_relations", tracked)
        doc = query_context(
            shop, anchors=["issue_refund"], files=["api:main.py"], impact=True
        )
    assert len(inspected) == 3  # Only reached contracts, once per file.
    assert all("approved.v1" not in text for text in inspected)
    assert all(r["state"] == "indexed" for r in doc["repos"])
    assert {doc["evidence"][e["index"]]["repo"] for e in doc["impact"]} == {
        "web",
        "worker",
    }
    worker = shop / "worker/main.py"
    atomic_write_text(worker, worker.read_text().replace("v2", "v3"))
    doc = query_context(shop, anchors=["submitRefund"])
    assert ("api", "worker", "event") not in _links(doc)
    assert any(e.get("gap") for e in doc["evidence"] if e["kind"] == "publisher")
    assert any(r["dirty"] and r["id"] == "worker" for r in doc["repos"])
    worker.unlink()
    atomic_write_text(
        shop / "worker/new.py",
        "@bus.subscribe('refund.approved.v2')\ndef apply(): pass\n",
    )
    doc = query_context(shop, anchors=["submitRefund"])
    assert ("api", "worker", "event") in _links(doc)
    assert [e["path"] for e in doc["evidence"] if e["repo"] == "worker"] == ["new.py"]
    for args in (["add", "-A", "--", "main.py", "new.py"], ["commit", "-qm", "move"]):
        run_git(args, cwd=shop / "worker").check_returncode()
    doc = query_context(shop, anchors=["submitRefund"])
    assert ("api", "worker", "event") in _links(doc)
    assert next(r for r in doc["repos"] if r["id"] == "worker")["state"] == "ancestor"


def test_indexed_and_source_only_links_agree_after_topic_rename(shop, monkeypatch):
    refreshed = refresh_project(shop, scan_only=True)
    assert not refreshed["partial"], refreshed
    # The shop fixture also has legacy/main.py, which subscribes to a different topic.
    members = ("web", "api", "worker", "legacy")

    def pointers():
        return {name: read_current_pointer(shop / name) for name in members}

    baseline = pointers()
    assert all(baseline.values())

    def normalized_links(doc):
        rows = doc["evidence"]
        return sorted(
            (
                rows[edge["source"]]["repo"],
                rows[edge["source"]]["path"],
                rows[edge["target"]]["repo"],
                rows[edge["target"]]["path"],
                edge["kind"],
                edge["key"],
                edge["confidence"],
            )
            for edge in doc["links"]
        )

    def assert_links(expected, worker_state):
        indexed = query_context(shop, anchors=["submitRefund"])
        assert pointers() == baseline
        with monkeypatch.context() as patch:
            patch.setattr(context_index, "_background", lambda root, head: ({}, False))
            fresh = query_context(shop, anchors=["submitRefund"])
        assert pointers() == baseline
        assert not indexed["partial"] and not fresh["partial"]
        assert {row["id"]: row["state"] for row in indexed["repos"]} == {
            name: worker_state if name == "worker" else "indexed" for name in members
        }
        assert {row["id"]: row["state"] for row in fresh["repos"]} == dict.fromkeys(
            members, "source_only"
        )
        assert normalized_links(indexed) == normalized_links(fresh) == sorted(expected)

    http = ("web", "entry.ts", "api", "main.py", "http", "POST /v2/refund", "candidate")

    def subscriber(path):
        return (
            "api", "main.py", "worker", path, "event", "refund.approved.v2", "candidate"
        )

    assert_links([http, subscriber("main.py")], "indexed")

    worker = shop / "worker"
    source = worker / "main.py"
    atomic_write_text(source, source.read_text(encoding="utf-8").replace("v2", "v3"))
    run_git(
        ["commit", "-qm", "rename refund topic", "--", "main.py"], cwd=worker
    ).check_returncode()
    assert_links([http], "ancestor")

    atomic_write_text(
        worker / "replacement.py",
        "@bus.subscribe('refund.approved.v2')\ndef apply(): pass\n",
    )
    assert_links([http, subscriber("replacement.py")], "ancestor")


def test_context_reports_staged_edits_without_using_staged_source(shop):
    root = shop / "web"
    source = root / "entry.ts"
    original = source.read_text()
    staged = original.replace("/v2/refund", "/staged/refund")

    def statuses(expected):
        status = project_status(shop, repos=["web"])
        doc = query_context(shop, anchors=["submitRefund"], repos=["web"])
        assert status["repos"][0]["dirty"] is expected
        assert doc["repos"][0]["dirty"] is expected
        return doc

    statuses(False)
    private_state = root / ".repobrain" / "report.txt"
    atomic_write_text(private_state, "only local tool metadata")
    run_git(["add", "-f", "--", ".repobrain/report.txt"], cwd=root).check_returncode()
    statuses(False)

    atomic_write_text(source, staged)
    run_git(["add", "--", "entry.ts"], cwd=root).check_returncode()
    atomic_write_text(source, original)
    assert "MM entry.ts" in run_git(["status", "--short"], cwd=root).stdout
    doc = statuses(True)
    assert any("/v2/refund" in row["text"] for row in doc["evidence"])
    assert not any("/staged/refund" in row["text"] for row in doc["evidence"])


def test_damage_is_visible_and_does_not_leak_another_repository(shop):
    assert not refresh_project(shop, repos=["worker"], scan_only=True)["partial"]
    snapshot = knowledge_root(shop / "worker") / "snapshot.json"
    atomic_write_text(snapshot, "{")
    result = query_context(shop, anchors=["submitRefund"])
    assert result["partial"]
    assert (
        next(r for r in result["repos"] if r["id"] == "worker")["state"]
        == "unavailable"
    )
    assert _links(result) == {("web", "api", "http")}


def test_cli_reports_partial_and_keeps_structured_evidence(shop, capsys):
    (shop / "worker").rename(shop / "missing")
    with pytest.raises(SystemExit) as exc:
        _cli_entry.engine_main(
            ["context", "--workspace", str(shop), "--anchor", "submitRefund"]
        )
    assert exc.value.code == 3
    payload = json.loads(capsys.readouterr().out)
    assert payload["partial"] and _links(payload) == {("web", "api", "http")}
    with pytest.raises(SystemExit) as exc:
        _cli_entry.refresh_main(["--status", "--workspace", str(shop)])
    assert exc.value.code == 3
    assert json.loads(capsys.readouterr().out)["partial"]
    with pytest.raises(SystemExit) as exc:
        _cli_entry.context_main(
            ["--workspace", str(shop), "--file", "web:../../outside.py"]
        )
    assert exc.value.code == 1
    assert "error" in json.loads(capsys.readouterr().err)


def test_budget_counts_whole_rows_and_preserves_endpoint_indices(shop):
    atomic_write_text(
        shop / "web/many.ts", "\n".join(f"submitRefund({i});" for i in range(700))
    )
    doc = query_context(shop, anchors=["submitRefund"], budget=2700)
    assert (
        doc["omitted"] > 0 and len(doc["evidence"]) + doc["omitted"] == doc["matches"]
    )
    assert len(json.dumps(doc, ensure_ascii=False, separators=(",", ":"))) <= 2700
    assert len(_links(doc)) == 2
    for row in doc["evidence"]:
        start, end = row["lines"]
        src = (shop / row["repo"] / row["path"]).read_text().splitlines()
        assert row["text"] == "\n".join(src[start - 1 : end])


def test_budget_remaps_links_and_impact_after_oversized_first_row():
    items = [{"text": "x" * 1000}, {"text": "A"}, {"text": "B"}]
    links = [{"source": 0, "target": 1}, {"source": 1, "target": 2}]
    impact = [{"via": 2, "index": 0}, {"via": 2, "index": 1}]
    doc = _pack({"matches": 3}, items, links, impact, 300)

    assert doc["evidence"] == items[1:]
    assert doc["links"] == [{"source": 0, "target": 1}]
    assert doc["impact"] == [{"via": 1, "index": 0}]
    assert (doc["omitted"], doc["omitted_links"], doc["omitted_impact"]) == (1, 1, 1)
    for field, keys, expected in (
        ("links", ("source", "target"), ["A", "B"]),
        ("impact", ("via", "index"), ["B", "A"]),
    ):
        row, = doc[field]
        assert [doc["evidence"][row[key]]["text"] for key in keys] == expected
    size = len(json.dumps(doc, ensure_ascii=False, separators=(",", ":")))
    assert size == 166
    assert size <= 300


def test_budget_keeps_first_evidence_row_that_fits_exactly():
    row = {"text": "x" * 402}
    doc = _pack({"matches": 1}, [row], [], [], 512)
    assert (doc["evidence"], doc["omitted"], _size(doc)) == ([row], 0, 512)
    doc = _pack({"matches": 1}, [row], [], [], 511)
    assert (doc["evidence"], doc["omitted"]) == ([], 1)
    assert _size(doc) <= 511


@pytest.mark.parametrize(
    ("field", "keys"), [("links", ("source", "target")), ("impact", ("via", "index"))]
)
def test_budget_keeps_first_relation_that_fits_exactly(field, keys):
    # The first row never fits, so the relation has to be remapped from 1, 2 to 0, 1.
    items = [{"text": "x" * 1000}, {"text": "A"}, {"text": "B"}]
    rows = {"links": [], "impact": []}
    rows[field] = [dict(zip(keys, (1, 2)))]

    def pack(budget):
        return _pack({"matches": 3}, items, rows["links"], rows["impact"], budget)

    full = pack(900)
    assert full["evidence"] == items[1:]
    assert full[field] == [dict(zip(keys, (0, 1)))]
    assert (full["omitted"], full["omitted_" + field]) == (1, 0)
    assert pack(_size(full)) == full
    clipped = pack(_size(full) - 1)
    assert clipped["evidence"] == items[1:]
    assert (clipped[field], clipped["omitted_" + field]) == ([], 1)
    assert _size(clipped) < _size(full)


def test_empty_file_seeds_do_not_create_evidence(tmp_path, commit_workspace):
    atomic_write_text(tmp_path / "empty.py", "")
    atomic_write_text(tmp_path / "main.py", "def run(): return 1")
    commit_workspace(tmp_path)

    empty = query_context(tmp_path, files=["empty.py"])
    assert empty["matches"] == empty["omitted"] == 0
    assert empty["evidence"] == []

    mixed = query_context(tmp_path, files=["empty.py", "main.py"])
    assert mixed["matches"] == 1
    assert mixed["omitted"] == 0
    (row,) = mixed["evidence"]
    assert row["path"] == "main.py"
    expanded = query_context(tmp_path, expand=[row["ref"]])
    assert expanded["evidence"][0]["text"] == "def run(): return 1"


def test_single_checkout_redaction_missing_terms_and_ignored_files(shop, monkeypatch):
    api = shop / "api"
    monkeypatch.setenv("RB_HOST_RUNNER", "invalid")
    atomic_write_text(api / ".gitignore", "ignored.py\n")
    atomic_write_text(api / "ignored.py", "needle_ignored")
    atomic_write_text(api / ".env", "needle_ignored")
    atomic_write_text(api / "secrets.json", "needle_ignored")
    atomic_write_text(
        api / "new.py", 'def run_test():\n    API_KEY = "sensitive-data"\n'
    )
    assert query_context(api, anchors=["needle_ignored"])["matches"] == 0
    assert query_context(api, task="谁调用了退款函数")["matches"] == 0
    doc = query_context(api, task="谁调用了run_test函数")
    assert doc["evidence"] and "sensitive-data" not in json.dumps(doc)
    for path in (".env", "missing.py"):
        with pytest.raises(ValueError, match="outside"):
            query_context(api, files=[path])
    with pytest.raises(ValueError):
        query_context(api, anchors=["\n"])


def test_rpc_declaration_is_distinct_from_a_runtime_call(shop):
    atomic_write_text(
        shop / "api/service.proto",
        "package billing.v1;\nservice Shop { rpc Credit (Order) returns (Result); }",
    )
    atomic_write_text(
        shop / "worker/use.py", "rpc = channel.unary_unary('/billing.v1.Shop/Credit')"
    )
    doc = query_context(shop, files=["api:service.proto"], impact=True)
    assert _links(doc) == {("worker", "api", "rpc")}
    assert "declaration" in doc["links"][0]["reason"]
    assert doc["evidence"][doc["impact"][0]["index"]]["repo"] == "worker"


def test_context_index_reuses_blobs_and_recomputes_changed_content(shop, monkeypatch):
    root = shop / "api"
    initial = context_index.build_context_index(root, {"main.py": "old"}, None)
    assert initial["records"]["main.py"]
    seen = []

    def extract(path, text):
        seen.append(path)
        return []

    monkeypatch.setattr(context_index, "extract_relations", extract)
    previous = {"context_index": initial, "file_hashes": {"main.py": "old"}}
    assert (
        context_index.build_context_index(root, {"main.py": "old"}, previous) == initial
    )
    assert not seen
    assert not context_index.build_context_index(root, {"main.py": "new"}, previous)[
        "records"
    ]
    assert seen == ["main.py"]


@pytest.mark.parametrize(
    "change",
    [
        {"line": 999, "end": 999},
        {"symbol": None},
        {"owner": "wrong"},
        {"key": "POST /other"},
    ],
)
def test_bad_cache_isolated_to_one_checkout(shop, change):
    assert not refresh_project(shop, repos=["api"], scan_only=True)["partial"]
    file = knowledge_root(shop / "api") / "snapshot.json"
    snapshot = json.loads(file.read_text())
    snapshot["context_index"]["records"]["main.py"][0].update(change)
    atomic_write_json(file, snapshot)
    doc = query_context(shop, anchors=["submitRefund", "issue_refund"])
    assert doc["partial"]
    assert next(r for r in doc["repos"] if r["id"] == "api")["state"] == "unavailable"
    assert not doc["links"]
    assert "web" in {e["repo"] for e in doc["evidence"]}


@pytest.mark.parametrize("separator", ["\f", "\u2028"])
def test_contract_lines_match_evidence_after_other_line_breaks(tmp_path, commit_workspace, separator):
    """A form feed is a common section break in Python and is a line to splitlines()."""
    source = (
        f"# Setup{separator}\n" * 4
        + "@app.post('/v2/refund')\ndef issue_refund():\n    pass\n"
    )
    atomic_write_text(tmp_path / "api/main.py", source)
    commit_workspace(tmp_path / "api")

    def read():
        doc = query_context(tmp_path / "api", anchors=["/v2/refund"])
        assert not doc["partial"], doc["repos"]
        row = next(e for e in doc["evidence"] if e.get("contract"))
        assert row["text"].startswith("@app.post('/v2/refund')")
        assert row["symbol"] == "issue_refund"
        return doc["evidence"]

    source_only = read()
    assert not refresh_project([tmp_path / "api"], scan_only=True)["partial"]
    assert read() == source_only


def test_json_and_quoted_values_are_redacted(shop):
    api = shop / "api"
    atomic_write_text(
        api / "sample.json", '{"mode":"needle_xyz","password":"private value 98"}'
    )
    atomic_write_text(api / "sample.py", "needle_xyz = 1\nAPI_KEY='private value 98'\n")
    result = query_context(api, anchors=["needle_xyz"])
    assert len(result["evidence"]) == 2
    for row in result["evidence"]:
        assert "<redacted>" in row["text"]
        assert "private value 98" not in row["text"]


def test_one_call_with_three_git_paths_without_manifest(shop, capsys):
    (shop / ".repobrain/project.json").unlink()
    args = [
        flag
        for name in ("web", "api", "worker")
        for flag in ("--workspace", str(shop / name))
    ]
    _cli_entry.context_main([*args, "--anchor", "submitRefund"])
    doc = json.loads(capsys.readouterr().out)
    assert _links(doc) == {("web", "api", "http"), ("api", "worker", "event")}
    _cli_entry.refresh_main([*args, "--scan-only", "--jobs", "2"])
    results = json.loads(capsys.readouterr().out)
    assert len(results["repos"]) == 3 and not results["partial"]
    _cli_entry.refresh_main([*args, "--status"])
    assert all(
        r["state"] == "indexed" for r in json.loads(capsys.readouterr().out)["repos"]
    )
    with pytest.raises(SystemExit) as e:
        _cli_entry.context_main(
            [*args, "--workspace", str(shop / "web"), "--anchor", "x"]
        )
    assert e.value.code == 1
    assert "distinct" in capsys.readouterr().err


def test_file_hint_accepts_leading_dot_slash_and_deduplicates(shop):
    api = shop / "api"
    plain = query_context(api, files=["main.py"])
    prefixed = query_context(api, files=["./main.py"])
    assert prefixed == plain
    assert prefixed["evidence"] and {row["path"] for row in prefixed["evidence"]} == {
        "main.py"
    }
    expanded = query_context(api, expand=[prefixed["evidence"][0]["ref"]])
    assert expanded["evidence"][0]["path"] == "main.py"

    web_plain = query_context(shop, files=["web:entry.ts"])
    web_prefixed = query_context(shop, files=["web:./entry.ts"])
    web_dedup = query_context(
        shop, files=["web:./entry.ts", "web:entry.ts", "web:././entry.ts"]
    )
    assert web_prefixed == web_plain
    assert web_dedup == web_plain
    web_rows = [row for row in web_prefixed["evidence"] if row["repo"] == "web"]
    assert web_rows and {row["path"] for row in web_rows} == {"entry.ts"}
    assert query_context(shop, expand=[web_rows[0]["ref"]])["evidence"]

    atomic_write_text(api / ".env", "SECRET=1\n")
    for bad in ("/etc/passwd", ".//main.py", "../outside.py", "./../outside.py", "./.env"):
        with pytest.raises(ValueError, match="outside"):
            query_context(api, files=[bad])
    for bad in ("web:/entry.ts", "web:./../outside.py"):
        with pytest.raises(ValueError, match="outside"):
            query_context(shop, files=[bad])
    with pytest.raises(ValueError, match="Unknown repository"):
        query_context(shop, files=["unknown:./entry.ts"])


def test_prefix_anchor_does_not_demote_a_matching_definition(tmp_path, commit_workspace):
    repo = tmp_path / "repo"
    atomic_write_text(repo / "calls.py", "refund()\n")
    atomic_write_text(repo / "orders.py", "def refund_order():\n    pass\n")
    commit_workspace(repo)

    for anchors in (["refund", "refund_order"], ["refund_order", "refund"]):
        doc = query_context(repo, anchors=anchors)
        assert [row["path"] for row in doc["evidence"]] == ["orders.py", "calls.py"]


@pytest.mark.parametrize(
    "suffix, definition",
    [
        ("js", "function computeTotal(order) { return 0; }"),
        ("ts", "export async function* computeTotal(order) {}"),
        ("ts", "export let computeTotal = null;"),
        ("js", "const { computeTotal } = data;"),
        ("js", "const { rate = tax(round(order)), computeTotal } = data;"),
        ("js", "const { order: { computeTotal } } = data;"),
        ("js", "const [rate = tax(order, 2), computeTotal] = data;"),
        ("js", "const a = 1, computeTotal = (order) => order.total;"),
        ("go", "func (s *Store) computeTotal(order Order) int { return 0 }"),
        ("c", "static const int computeTotal = 0;"),
        ("c", "struct Total *computeTotal(struct Order *order) {"),
        ("rb", "def self.computeTotal(order)"),
        ("ts", "export enum Step { round = 1, computeTotal }"),
    ],
)
def test_definition_ranks_above_calls_beside_another_declaration(
    tmp_path, commit_workspace, suffix, definition
):
    repo = tmp_path / "repo"
    calls = {
        "a_assigned.js": "const result = computeTotal(order);\n",
        "b_wrapped.js": "function wrap() { return computeTotal(order); }\n",
        "c_exported.js": "export default computeTotal(order);\n",
        "d_default.js": "const { total = computeTotal(order) } = data;\n",
        "e_nested.js": "const { total = round(2, computeTotal(order)) } = data;\n",
        "f_later_default.js": "const { a = tax(order), b = computeTotal(order) } = data;\n",
        "g_later_value.js": "const a = tax(order, 2), b = computeTotal(order);\n",
        "h_plain.js": "computeTotal(order);\n",
        "i_renamed.js": "const { computeTotal: renamed } = data;\n",
    }
    for name, text in calls.items():
        atomic_write_text(repo / name, text)
    path = f"z_definition.{suffix}"
    atomic_write_text(repo / path, definition + "\n")
    commit_workspace(repo)

    doc = query_context(repo, anchors=["computeTotal"])

    assert [row["path"] for row in doc["evidence"]] == [path, *calls]


def test_literal_hits_only_penalize_test_paths_and_markdown(tmp_path):
    production = [
        "src/normal.py", "src/latest.py", "src/contest.py", "src/protest.py",
        "src/attestation.py", "src/contest.ts", "src/protest.go", "latest/Contest.java",
        "contest/protests/service.py", "src/testimony.py",
    ]
    penalized = [
        "test/helper.py", "src/Tests/helper.py", "src/__tests__/helper.ts",
        "src/spec/helper.rb", "src/test_load.py", "src/load_test.go",
        "src/load.spec.ts", "src/load.test.jsx", "src/LoadTest.java",
        r"src\tests\helper.py", "docs/guide.md",
    ]
    matches = {path: ["load()"] for path in production + penalized}
    matches["comment.py"] = ["# load()"]
    repo = context_index.Checkout("app", tmp_path, "", set(matches), False, {}, False, matches=matches)

    hits = _literal_hits({"app": repo}, ["load"], set())

    assert hits == [
        *((25, ("app", path, 1)) for path in sorted(production)),
        (17, ("app", "comment.py", 1)),
        *((15, ("app", path, 1)) for path in sorted(penalized)),
    ]


def test_partial_identifier_does_not_mask_an_exact_call(tmp_path, commit_workspace):
    repo = tmp_path / "repo"
    atomic_write_text(repo / "payload_call.py", "payload = load()\n")
    atomic_write_text(repo / "plain_call.py", "data = load()\n")
    atomic_write_text(repo / "notes.md", "# load()\n")
    atomic_write_text(repo / "partial_only.py", "print(payload)\n")
    commit_workspace(repo)

    doc = query_context(repo, anchors=["load"])
    paths = [row["path"] for row in doc["evidence"]]

    # The "load" inside "payload" is a partial identifier; the real call later
    # on the same line must still rank like the unshadowed call, above the
    # comment. A line with only the partial identifier keeps its penalty.
    assert set(paths[:2]) == {"payload_call.py", "plain_call.py"}
    assert paths.index("notes.md") > 1
    assert "partial_only.py" in paths
    assert paths.index("partial_only.py") > paths.index("notes.md")


def test_definition_keyword_must_fully_precede_the_match(tmp_path, commit_workspace):
    repo = tmp_path / "repo"
    atomic_write_text(repo / "exact.js", "connect(port);\n")
    atomic_write_text(repo / "partial.js", 'export const name = "demo";\n')
    commit_workspace(repo)

    doc = query_context(repo, anchors=["port"])
    paths = [row["path"] for row in doc["evidence"]]

    # "port" inside "export" is a partial identifier and the definition
    # keyword does not precede it, so it must keep its penalty (-15) and
    # stay below the exact call (10).
    assert paths[0] == "exact.js"
    assert paths.index("partial.js") > 0


def test_dense_line_scores_the_strongest_occurrence(tmp_path, commit_workspace):
    repo = tmp_path / "repo"
    atomic_write_text(repo / "dense.js", "load;" * 2000 + "load()" + "\n")
    atomic_write_text(repo / "weak.js", "# load()\n")
    commit_workspace(repo)

    # A budget big enough that the packer does not clip the dense row.
    doc = query_context(repo, anchors=["load"], budget=100000)
    paths = [row["path"] for row in doc["evidence"]]

    # The call at the end of the dense line is its strongest hit, so the
    # dense file must outrank the commented call (score 17). Scoring only the
    # first occurrence would leave the dense line at 10 and lose.
    assert paths[0] == "dense.js"
    assert paths.index("weak.js") > 0


@pytest.mark.parametrize("schema", ["context.v1", "context.v2"])
def test_repeated_task_words_count_as_one_inferred_term(tmp_path, commit_workspace, schema):
    repo = tmp_path / "repo"
    atomic_write_text(repo / "main.py", "def loadItems():\n    pass\n")
    commit_workspace(repo)

    doc = query_context(repo, task="loadItems " * 33, schema=schema)
    assert [row["path"] for row in doc["evidence"]] == ["main.py"]


def test_v1_anchor_limit_counts_distinct_inferred_terms(tmp_path, commit_workspace):
    repo = tmp_path / "repo"
    atomic_write_text(repo / "main.py", "def term_0():\n    pass\n")
    commit_workspace(repo)
    words = [f"term_{i}" for i in range(33)]

    doc = query_context(repo, task=" ".join(words[:32] * 2))
    assert [row["path"] for row in doc["evidence"]] == ["main.py"]

    with pytest.raises(ValueError, match="at most 32"):
        query_context(repo, task=" ".join(words))
    # Explicit anchors keep their own limit, repeated or not.
    with pytest.raises(ValueError, match="at most 32"):
        query_context(repo, anchors=["term_0"] * 33)


def test_nonblank_task_without_usable_terms_suggests_exact_anchor(tmp_path, commit_workspace):
    repo = tmp_path / "repo"
    atomic_write_text(repo / "main.py", "ID = 1\ndef run(): return ID\n")
    commit_workspace(repo)

    for task in ("ID", "the and for"):
        with pytest.raises(ValueError) as raised:
            query_context(repo, task=task)
        message = str(raised.value)
        assert "--anchor" in message
        assert "anchors" in message
        assert task not in message

    with pytest.raises(ValueError, match="Supply a code anchor"):
        query_context(repo)

    doc = query_context(repo, anchors=["ID"])
    assert doc["matches"] > 0
    assert any(row["path"] == "main.py" for row in doc["evidence"])


@pytest.mark.parametrize("schema", ["context.v1", "context.v2"])
def test_task_words_keep_non_ascii_letters(tmp_path, commit_workspace, schema):
    repo = tmp_path / "repo"
    atomic_write_text(repo / "greet.py", "def grüße(name):\n    return name\n")
    atomic_write_text(
        repo / "orders.py", "def проверить_заказ(order):\n    return order\n"
    )
    commit_workspace(repo)

    for task, path in (
        ("grüße", "greet.py"),
        ("wo wird grüße aufgerufen", "greet.py"),
        ("проверить заказ", "orders.py"),
    ):
        doc = query_context(repo, task=task, schema=schema)
        assert [row["path"] for row in doc["evidence"]] == [path], task


def test_expansion_skips_changed_file_queries(shop, monkeypatch):
    atomic_write_text(shop / "api/untracked.py", "VALUE = 1\n")  # dirty api
    scope = ["web", "api"]
    searched = query_context(shop, anchors=["submitRefund"], repos=scope)
    seen = {}
    for e in searched["evidence"]:
        seen.setdefault(e["repo"], e)
    assert set(seen) == set(scope)
    refs = [e["ref"] for e in seen.values()]

    calls = []
    original = context_index._git

    def spy(root, *args, **kwargs):
        calls.append(args)
        return original(root, *args, **kwargs)

    monkeypatch.setattr(context_index, "_git", spy)
    expanded = query_context(shop, expand=refs, repos=scope)

    assert not any(c[:3] == ("diff", "--no-renames", "--name-only") for c in calls)
    assert not any(
        c[:4] == ("ls-files", "-z", "--others", "--exclude-standard") for c in calls
    )
    assert any(c[:3] == ("ls-files", "-z", "--cached") for c in calls)

    by_ref = {e["ref"]: e["text"] for e in seen.values()}
    assert {e["ref"]: e["text"] for e in expanded["evidence"]} == by_ref
    assert {e["ref"] for e in expanded["evidence"]} == set(refs)
    assert {r["id"]: (r["state"], r["dirty"]) for r in expanded["repos"]} == {
        r["id"]: (r["state"], r["dirty"]) for r in searched["repos"]
    }
    assert {r["id"]: r["dirty"] for r in expanded["repos"]} == {
        "web": False,
        "api": True,
    }


def _load_pr_review_example():
    import importlib.util
    from pathlib import Path

    script = (
        Path(__file__).resolve().parents[2]
        / "docs/examples/pr_review_impact_summary.py"
    )
    spec = importlib.util.spec_from_file_location("pr_review_impact_summary", script)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return script, module


def test_pr_review_impact_summary_complete_partial_omitted_and_malformed(shop):
    import json
    import subprocess
    import sys

    script, mod = _load_pr_review_example()

    full_doc = query_context(shop, anchors=["issue_refund"], impact=True)
    assert full_doc["impact"]
    full_md = mod.render_impact_summary(full_doc)
    assert "**Coverage: No omissions reported**" in full_md
    assert str(shop) not in full_md
    for row in full_doc["evidence"]:
        assert row["ref"] not in full_md
        if row.get("text"):
            assert row["text"] not in full_md
    for item in full_doc["impact"]:
        target = full_doc["evidence"][item["index"]]
        via = full_doc["evidence"][item["via"]]
        assert (
            f"`{target['repo']}:{target['path']}:L{target['lines'][0]}-L{target['lines'][1]}`"
            in full_md
        )
        assert (
            f"`{via['repo']}:{via['path']}:L{via['lines'][0]}-L{via['lines'][1]}`"
            in full_md
        )
        assert item["confidence"] in full_md
        assert item["reason"] in full_md

    # CLI stdin/stdout smoke check on complete fixture
    proc = subprocess.run(
        [sys.executable, str(script)],
        input=json.dumps(full_doc),
        text=True,
        capture_output=True,
        check=False,
    )
    assert proc.returncode == 0
    assert proc.stdout == full_md

    # Escapes Markdown table delimiters and newlines
    escaped_doc = {
        **full_doc,
        "impact": [{**full_doc["impact"][0], "reason": "a | b\nc"}],
    }
    assert "a \\| b c" in mod.render_impact_summary(escaped_doc)

    # Omitted impact rows must visibly report limited coverage
    omitted_doc = {**full_doc, "impact": [], "omitted_impact": 2}
    omitted_md = mod.render_impact_summary(omitted_doc)
    assert "**Coverage: Limited**" in omitted_md
    assert "omitted_impact=2" in omitted_md
    assert "does not guarantee a safe merge" in omitted_md

    # Empty impact without omissions still never promises a safe merge
    empty_md = mod.render_impact_summary({**full_doc, "impact": []})
    assert "does not guarantee a safe merge" in empty_md
    assert "safe to merge" not in empty_md.lower()

    # Malformed index/via/schema/absolute path must be rejected
    bad_docs = [
        {**full_doc, "schema": "other.v1"},
        {**full_doc, "impact": [{**full_doc["impact"][0], "index": 999}]},
        {**full_doc, "impact": [{**full_doc["impact"][0], "via": -1}]},
        {**full_doc, "impact": [{**full_doc["impact"][0], "index": True}]},
        {
            **full_doc,
            "evidence": [
                {**full_doc["evidence"][0], "path": "/etc/passwd"},
                *full_doc["evidence"][1:],
            ],
        },
    ]
    for bad in bad_docs:
        with pytest.raises(ValueError):
            mod.render_impact_summary(bad)

    bad_proc = subprocess.run(
        [sys.executable, str(script)],
        input=json.dumps(bad_docs[1]),
        text=True,
        capture_output=True,
        check=False,
    )
    assert bad_proc.returncode != 0

    # Missing worker checkout reports limited coverage visibly
    (shop / "worker").rename(shop / "missing")
    partial_doc = query_context(shop, anchors=["issue_refund"], impact=True)
    partial_md = mod.render_impact_summary(partial_doc)
    assert "**Coverage: Limited**" in partial_md
    assert "partial=true" in partial_md
    assert "worker" in partial_md


_COVERAGE_KEYS = (
    "partial",
    "repos",
    "omitted",
    "omitted_links",
    "omitted_impact",
    "link_limit_reached",
)


def test_pr_review_impact_summary_reports_only_what_input_establishes(shop):
    _, mod = _load_pr_review_example()

    # Reviewer case: no coverage metadata at all must not read as verified.
    bare_md = mod.render_impact_summary(
        {"schema": "context.v1", "evidence": [], "impact": []}
    )
    assert "**Coverage: Unknown**" in bare_md
    assert "Complete" not in bare_md
    assert "verified" not in bare_md.lower()
    for key in _COVERAGE_KEYS:
        assert f"`{key}`" in bare_md

    full_doc = query_context(shop, anchors=["issue_refund"], impact=True)
    full_md = mod.render_impact_summary(full_doc)
    assert "**Coverage: No omissions reported**" in full_md
    assert "Complete" not in full_md
    assert "all scoped repositories verified" not in full_md
    assert "checked: api, legacy, web, worker." in full_md

    # Missing and null coverage fields are unknown, never assumed clean.
    for key in _COVERAGE_KEYS:
        missing = {k: v for k, v in full_doc.items() if k != key}
        for doc in (missing, {**full_doc, key: None}):
            md = mod.render_impact_summary(doc)
            assert "**Coverage: Unknown**" in md, key
            assert f"`{key}`" in md, key

    # Valid falsy values are reports, not gaps in the metadata.
    clean = {
        **full_doc,
        "partial": False,
        "link_limit_reached": False,
        "omitted": 0,
        "omitted_links": 0,
        "omitted_impact": 0,
    }
    assert "**Coverage: No omissions reported**" in mod.render_impact_summary(clean)

    # Repository metadata that names nothing checkable is unknown.
    for repos in ([], [{}], [{"id": "api"}], [{"id": "", "state": "indexed"}]):
        md = mod.render_impact_summary({**full_doc, "repos": repos})
        assert "**Coverage: Unknown**" in md, repos
    assert "Coverage: Limited" in mod.render_impact_summary(
        {**full_doc, "repos": [{"id": "api", "state": "unavailable"}]}
    )

    # Wrong types are rejected rather than coerced.
    bad = [
        *({"partial": v} for v in ("", 0, "false", [])),
        *({"link_limit_reached": v} for v in ("", 0, "false")),
        *({key: v} for key in ("omitted", "omitted_links", "omitted_impact")
          for v in ("", False, True, -1, "0", 1.5)),
        {"repos": "api"},
        {"repos": {}},
        {"repos": ["api"]},
    ]
    for override in bad:
        with pytest.raises(ValueError):
            mod.render_impact_summary({**full_doc, **override})


def test_pr_review_impact_summary_empty_impact_reminds_to_enable_impact(shop):
    _, mod = _load_pr_review_example()

    without = query_context(shop, anchors=["issue_refund"])
    assert without["impact"] == []
    md = mod.render_impact_summary(without)
    assert "| Target |" not in md
    assert "--impact" in md
    assert "does not guarantee a safe merge" in md

    with_impact = query_context(shop, anchors=["issue_refund"], impact=True)
    assert len(with_impact["impact"]) == 2
    md = mod.render_impact_summary(with_impact)
    assert sum(line.startswith("| `") for line in md.splitlines()) == 2
    assert "--impact" not in md


def _run_pr_review_example(repo):
    script, _ = _load_pr_review_example()
    doc = {"schema": "context.v1", "evidence": [], "impact": [], "repos": [repo]}
    return subprocess.run(
        [sys.executable, str(script)],
        input=json.dumps(doc),
        text=True,
        capture_output=True,
        check=False,
        timeout=15,
    )


@pytest.mark.parametrize("state", [[], ["indexed"], {}, {"name": "indexed"}, 1, False])
@pytest.mark.parametrize("extra", [{}, {"error": "timeout"}])
def test_pr_review_impact_summary_cli_rejects_non_string_state(state, extra):
    proc = _run_pr_review_example({"id": "api", "state": state, **extra})
    assert proc.returncode == 1
    assert proc.stdout == ""
    assert proc.stderr == "Error: Field 'state' in each 'repos' entry must be a string or null.\n"


@pytest.mark.parametrize(
    ("repo", "expected"),
    [
        ({"id": "api"}, "without a recognised `id` and `state`: api."),
        ({"id": "api", "state": None}, "without a recognised `id` and `state`: api."),
        ({"id": "api", "state": "pending"}, "without a recognised `id` and `state`: api."),
        ({"id": "api", "state": "indexed"}, "Repositories reported as checked: api."),
        ({"id": "api", "state": "missing"}, "Unavailable repositories: api."),
    ],
)
def test_pr_review_impact_summary_cli_keeps_string_and_absent_states(repo, expected):
    proc = _run_pr_review_example(repo)
    assert proc.returncode == 0, proc.stderr
    assert expected in proc.stdout


_SEND_JSON = "const sendJson = (url: string, init: RequestInit) => fetch(url, init)\n"
_SAVE = "export function saveBook() {\n  return %s(\"/v1/books\", {method: \"POST\"})\n}\n"


def _book_workspace(tmp_path, commit_workspace, ui_source, extra=None):
    atomic_write_text(tmp_path / "api/main.py", '@app.post("/v1/books")\ndef add_book():\n    pass\n')
    atomic_write_text(tmp_path / "ui/books.ts", ui_source)
    for name, source in (extra or {}).items():
        atomic_write_text(tmp_path / "ui" / name, source)
    for name in ("ui", "api"):
        commit_workspace(tmp_path / name)
    atomic_write_json(
        tmp_path / ".repobrain/project.json",
        {"project": "books", "members": [{"id": n, "root": n} for n in ("ui", "api")]},
    )
    return query_context(tmp_path, anchors=["/v1/books"], impact=True)


def test_same_file_fetch_wrapper_matches_a_direct_call(tmp_path, commit_workspace):
    direct = _book_workspace(tmp_path / "d", commit_workspace, _SEND_JSON + _SAVE % "fetch")
    wrapped = _book_workspace(tmp_path / "w", commit_workspace, _SEND_JSON + _SAVE % "sendJson")
    for doc in (direct, wrapped):
        assert _links(doc) == {("ui", "api", "http")}
        assert len(doc["impact"]) == 1
        assert len(doc["links"]) == 1
        assert doc["links"][0]["confidence"] == "candidate"
        client = doc["evidence"][doc["links"][0]["source"]]
        assert doc["links"][0]["key"] == "POST /v1/books"
        assert (client["kind"], client["contract"]) == ("client", "POST /v1/books")
    call = wrapped["evidence"][wrapped["impact"][0]["index"]]
    assert (call["repo"], call["path"]) == ("ui", "books.ts")
    assert call["lines"][0] <= 3 <= call["lines"][1]


@pytest.mark.parametrize(
    "source",
    [
        "const sendJson = (url: string, init: RequestInit) => fetch('/v2' + url, init)\n",
        "const sendJson = (url: string, init: RequestInit) => fetch(init, url)\n",
        "const sendJson = (url: string, init: RequestInit) => other(url, init)\n",
        "const sendJson = (url: string, init: RequestInit) => { log(url); return fetch(url, init) }\n",
        "let sendJson = (url: string, init: RequestInit) => fetch(url, init)\n",
        _SEND_JSON + "function other(sendJson) { return sendJson('/x', {}) }\n",
        _SEND_JSON + "function other() { const sendJson = (a, b) => post(a, b) }\n",
        "import { sendJson } from './http'\n",
        "const sendJson = (, init) => fetch(url, init)\n",
        "const fetch = (u, i) => globalThis.fetch('/v2' + u, i)\n" + _SEND_JSON,
        "import fetch from './mock'\n" + _SEND_JSON,
        "const { fetch } = require('./mock')\n" + _SEND_JSON,
        "const mock = (u, i) => globalThis.fetch('/v2' + u, i), fetch = mock\n" + _SEND_JSON,
        "fetch = (u, i) => globalThis.fetch('/v2' + u, i)\n" + _SEND_JSON,
        "globalThis.fetch = mock;\n" + _SEND_JSON,
        "window.fetch = mock\n" + _SEND_JSON,
        "self.fetch = mock\n" + _SEND_JSON,
        "global.fetch = mock\n" + _SEND_JSON,
        "globalThis['fetch'] = mock\n" + _SEND_JSON,
        "globalThis.fetch &&= mock;\n" + _SEND_JSON,
        "globalThis.fetch ||= mock;\n" + _SEND_JSON,
        "globalThis.fetch ??= mock;\n" + _SEND_JSON,
        "globalThis[`fetch`] = mock;\n" + _SEND_JSON,
        "globalThis [ \"fetch\" ] ??= mock;\n" + _SEND_JSON,
        "function* fetch(a, b) { yield a; }\n" + _SEND_JSON,
        "function *fetch(a, b) { yield a; }\n" + _SEND_JSON,
        "async function fetch(a, b) { return a; }\n" + _SEND_JSON,
    ],
)
def test_fetch_wrapper_lookalikes_stay_unresolved(tmp_path, commit_workspace, source):
    doc = _book_workspace(tmp_path, commit_workspace, source + _SAVE % "sendJson")
    assert doc["links"] == [] and doc["impact"] == []


@pytest.mark.parametrize("call", ["$sendJson", "client.$sendJson", "client.sendJson"])
def test_fetch_wrapper_name_lookalike_calls_stay_unresolved(tmp_path, commit_workspace, call):
    doc = _book_workspace(tmp_path, commit_workspace, _SEND_JSON + _SAVE % call)
    assert doc["links"] == [] and doc["impact"] == []


def test_fetch_wrapper_in_another_file_stays_unresolved(tmp_path, commit_workspace):
    doc = _book_workspace(
        tmp_path, commit_workspace, _SAVE % "sendJson", {"http.ts": _SEND_JSON}
    )
    assert doc["links"] == [] and doc["impact"] == []


def test_evidence_handoff_requires_a_fresh_local_reference(tmp_path, commit_workspace):
    original = tmp_path / "original"
    recipient = tmp_path / "recipient"
    atomic_write_text(original / "entry.py", "def submitRefund(): return 1\n")
    commit_workspace(original)
    run_git(["clone", "--quiet", str(original), str(recipient)], cwd=tmp_path).check_returncode()
    for name, checkout in (("sender", original), ("receiver", recipient)):
        atomic_write_json(
            tmp_path / (name + ".json"),
            {"project": "shop", "members": [{"id": "web", "root": checkout.name}]},
        )
    sender = str(tmp_path / "sender.json")
    receiver = str(tmp_path / "receiver.json")
    first = query_context(tmp_path, project=sender, anchors=["submitRefund"])
    second = query_context(tmp_path, project=receiver, anchors=["submitRefund"])
    assert first["repos"][0]["head"] == second["repos"][0]["head"]
    a, b = first["evidence"][0], second["evidence"][0]
    assert (a["repo"], a["path"], a["lines"]) == (b["repo"], b["path"], b["lines"])
    assert a["ref"] != b["ref"]
    with pytest.raises(ValueError, match="Stale evidence reference"):
        query_context(tmp_path, project=receiver, expand=[a["ref"]])
    expanded = query_context(tmp_path, project=receiver, expand=[b["ref"]])
    assert expanded["evidence"][0]["text"] == a["text"]


def _manifest_consumers(workspace, package, repos=None):
    """Test-local prototype: exact root manifest declarations, not runtime imports."""
    producers = []
    consumers = []
    for repo, root in resolve_scope(workspace, repos=repos).items():
        text = context_index.read_source(root, "package.json")
        if text is None:
            continue
        manifest = json.loads(text)
        if manifest.get("name") == package:
            producers.append((repo, "package.json"))
        for section in ("dependencies", "devDependencies"):
            if package in manifest.get(section, {}):
                consumers.append((repo, "package.json", section))
    return {
        "producers": sorted(producers),
        "consumers": sorted(consumers),
        "ambiguous": len(producers) > 1,
    }


def test_npm_manifest_consumers_respect_exact_names_and_project_scope(
    tmp_path, commit_workspace
):
    package = "@shop/refunds"
    manifests = {
        "payments-client": {"name": package},
        "web": {"name": "web", "dependencies": {package: "^1.0.0"}},
        "test-tools": {"name": "test-tools", "devDependencies": {package: "^1.0.0"}},
        "refunds": {"name": "@shop/refunds-extra", "dependencies": {
            "@shop/refunds-extra": "^1.0.0"
        }},
    }
    for repo, manifest in manifests.items():
        atomic_write_json(tmp_path / repo / "package.json", manifest)
        if repo == "refunds":
            atomic_write_text(tmp_path / repo / "README.md", package)
            atomic_write_json(tmp_path / repo / "package-lock.json", {
                "packages": {"node_modules/" + package: {"version": "1.0.0"}}
            })
        commit_workspace(tmp_path / repo)
    atomic_write_json(
        tmp_path / ".repobrain/project.json",
        {"project": "shop", "members": [{"id": n, "root": n} for n in manifests]},
    )

    result = _manifest_consumers(tmp_path, package)
    assert result == {
        "producers": [("payments-client", "package.json")],
        "consumers": [
            ("test-tools", "package.json", "devDependencies"),
            ("web", "package.json", "dependencies"),
        ],
        "ambiguous": False,
    }
    assert _manifest_consumers(tmp_path, package, repos=["refunds"]) == {
        "producers": [], "consumers": [], "ambiguous": False,
    }
    assert _manifest_consumers(
        tmp_path, package, repos=["payments-client", "web"]
    ) == {
        "producers": [("payments-client", "package.json")],
        "consumers": [("web", "package.json", "dependencies")],
        "ambiguous": False,
    }

    atomic_write_json(tmp_path / "refunds/package.json", {"name": package})
    result = _manifest_consumers(tmp_path, package)
    assert result["ambiguous"]
    assert result["producers"] == [
        ("payments-client", "package.json"), ("refunds", "package.json"),
    ]
    assert result["consumers"] == [
        ("test-tools", "package.json", "devDependencies"),
        ("web", "package.json", "dependencies"),
    ]


def _compact_status(rows):
    """Opt-in test prototype: retain IDs, revisions and non-default states."""
    defaults = {"state": "source_only", "knowledge_head": None, "dirty": False,
                    "scan_only": False, "skipped": 0}
    return {
        "selected": len(rows),
        "defaults": defaults,
        "members": [
            dict(row) if row["state"] == "unavailable" else
            {key: value for key, value in row.items()
             if key not in defaults or value != defaults[key]}
            for row in rows
        ],
    }


def test_compact_status_preserves_exceptions_and_evidence_budget(tmp_path):
    rows = [
        context_index.Checkout(
            f"service-{i:02d}", tmp_path / str(i), f"{i:040x}",
            set(), False, {}, False,
        ).metadata()
        for i in range(39)
    ]
    rows[1]["dirty"] = True
    rows[2].update(state="ancestor", knowledge_head="a" * 40)
    rows[3]["skipped"] = 2
    rows.append({"id": "worker", "state": "unavailable", "error": "Missing checkout"})
    out = {"schema": "context.v1", "partial": True, "repos": rows, "matches": 4,
               "link_limit_reached": False}
    items = [
        {"repo": rows[i]["id"], "path": "entry.py", "lines": [1, 1],
             "kind": "source", "ref": f"example-{i}", "text": "def run(): pass"}
        for i in range(4)
    ]
    links = [
        {"source": 0, "target": 1, "kind": "http", "key": "GET /one", "confidence": "candidate"},
        {"source": 2, "target": 3, "kind": "http", "key": "GET /two", "confidence": "candidate"},
    ]
    with pytest.raises(ValueError, match="Budget too small"):
        _pack(dict(out), items, links, [], 6000)
    full = _pack(dict(out), items, links, [], 16000)
    assert _size(full) <= 16000
    assert len(full["evidence"]) == 4 and len(full["links"]) == 2
    compact = _compact_status(rows)
    # Unavailable members have no observed checkout metadata. Do not inflate
    # them with defaults that are only meaningful for available checkouts.
    decoded = [
        dict(row) if row.get("state") == "unavailable" else
        {**compact["defaults"], **row}
        for row in compact["members"]
    ]
    assert decoded == rows
    assert compact["selected"] == 40
    assert compact["members"][-1] == rows[-1]
    packed = _pack({**out, "repos": compact}, items, links, [], 6000)
    assert packed["partial"]
    assert len(packed["evidence"]) == 4 and len(packed["links"]) == 2
    assert _size(packed) <= 6000 < _size(full)
    # Oversized exception details must fail explicitly, not disappear.
    oversized = _compact_status([dict(rows[-1], error="x" * 7000)])
    with pytest.raises(ValueError, match="Budget too small"):
        _pack({**out, "repos": oversized}, items, links, [], 6000)


def test_ripgrep_literal_search_on_eligible_checkout_files(tmp_path, commit_workspace):
    rg = shutil.which("rg")
    if rg is None:
        pytest.skip("ripgrep is not installed")
    for name in ("web", "api"):
        root = tmp_path / name
        atomic_write_text(root / "tracked.py", "# Needle A+B\n")
        atomic_write_text(root / "space name.py", "# needle a+b\n")
        commit_workspace(root)
        atomic_write_text(root / ".gitignore", "tracked.py\nignored.py\n")
        atomic_write_text(root / "untracked.py", "# NEEDLE A+B\n")
        atomic_write_text(root / "ignored.py", "# Needle A+B\n")
        atomic_write_text(root / ".repobrain/local.py", "# Needle A+B\n")
        for anchor in ("needle", "A+B"):
            checkout = context_index.load_checkout(name, root, [anchor])
            eligible_paths = {"tracked.py", "space name.py", "untracked.py"}
            git_hits = {"space name.py", "untracked.py"}
            # ls-files retains tracked entries, but git grep --untracked
            # --exclude-standard omits a tracked file that is now ignored.
            assert checkout.files == eligible_paths
            assert set(checkout.matches) == git_hits
            assert checkout.files - set(checkout.matches) == {"tracked.py"}
            # Default rg honors ignore rules even for previously tracked files.
            raw = subprocess.run(
                [rg, "--files-with-matches", "--null", "--fixed-strings",
                 "--ignore-case", "--", anchor, "."],
                cwd=root, capture_output=True, text=True, check=False,
            )
            assert raw.returncode in (0, 1), raw.stderr
            raw_paths = {Path(p).as_posix() for p in raw.stdout.split("\0") if p}
            assert raw_paths == git_hits
            # Explicit eligible files bypass rg's traversal ignore rules.
            paths = sorted(p for p in checkout.files if context_index.read_source(root, p) is not None)
            result = subprocess.run(
                [rg, "--files-with-matches", "--null", "--fixed-strings",
                 "--ignore-case", "--", anchor, *paths],
                cwd=root, capture_output=True, text=True, check=False,
            )
            assert result.returncode in (0, 1), result.stderr
            actual = {Path(p).as_posix() for p in result.stdout.split("\0") if p}
            assert actual == eligible_paths
            assert actual - set(checkout.matches) == {"tracked.py"}


def test_vue_is_indexed_as_text_only_evidence_without_api_relations(tmp_path, commit_workspace):
    web, api = tmp_path / "web", tmp_path / "api"
    atomic_write_text(
        web / "src/Items.vue",
        "<template><p>fetch('/items')</p></template>\n"
        "<!-- fetch('/items') -->\n"
        "<script setup>\n"
        "fetch('/items')\n"
        "</script>\n",
    )
    atomic_write_text(
        web / "src/items.ts",
        "export function loadItems() {\n    return fetch('/items');\n}\n",
    )
    atomic_write_text(
        api / "main.py",
        "@app.get('/items')\ndef list_items():\n    return []\n",
    )
    commit_workspace(web)
    commit_workspace(api)

    assert context_index.eligible("src/Items.vue")
    assert context_index.eligible("src/items.ts")

    index = context_index.build_context_index(
        web, {"src/Items.vue": "blob-vue", "src/items.ts": "blob-ts"}, None
    )
    assert "src/Items.vue" not in index["records"]
    assert [(r["kind"], r["role"], r["key"]) for r in index["records"]["src/items.ts"]] == [
        ("http", "client", "GET /items")
    ]

    vue_doc = query_context([web, api], anchors=["/items"], files=["web:src/Items.vue"])
    assert not vue_doc["partial"]
    assert {(row["repo"], row["path"]) for row in vue_doc["evidence"]} == {
        ("web", "src/Items.vue")
    }
    assert vue_doc["links"] == []

    ts_doc = query_context([web, api], anchors=["/items"], files=["web:src/items.ts"])
    assert not ts_doc["partial"]
    assert _links(ts_doc) == {("web", "api", "http")}


def _response_field_changes(before, after, path, method="get"):
    """Test-local prototype: inline 200 JSON properties only, not an OpenAPI parser."""
    fields = []
    for spec in (before, after):
        response = spec["paths"][path][method]["responses"]["200"]
        schema = response["content"]["application/json"]["schema"]
        if "$ref" in schema:
            return {"unsupported": schema["$ref"]}
        fields.append(set(schema["properties"]))
    removed, added = fields[0] - fields[1], fields[1] - fields[0]
    return {
        "removed": sorted(removed),
        "added": sorted(added),
        # A hint for the reviewer: one name out and one in proves no compatibility.
        "possible_rename": len(removed) == len(added) == 1,
    }


def _json_body(*fields):
    schema = {"type": "object", "properties": {name: {"type": "string"} for name in fields}}
    return {"content": {"application/json": {"schema": schema}}}


def _users_api(user_id):
    """GET /users returns the field, POST /users only accepts it, GET /accounts keeps user_id."""
    return {
        "openapi": "3.0.3",
        "info": {"title": "users", "version": "1"},
        "paths": {
            "/users": {
                "get": {"responses": {"200": _json_body(user_id, "name")}},
                "post": {
                    "requestBody": _json_body(user_id),
                    "responses": {"200": _json_body("status")},
                },
            },
            "/accounts": {"get": {"responses": {"200": _json_body("user_id", "plan")}}},
        },
    }


def test_openapi_response_field_rename_is_separate_from_code_hits(tmp_path, commit_workspace):
    api, web = tmp_path / "api", tmp_path / "web"
    atomic_write_json(api / "openapi.before.json", _users_api("user_id"))
    atomic_write_json(api / "openapi.after.json", _users_api("userId"))
    for name in ("users", "accounts"):
        atomic_write_text(
            web / f"{name}.ts",
            "export async function load() {\n"
            f"  const row = await (await fetch('/{name}')).json();\n"
            "  return row.user_id;\n}\n",
        )
    commit_workspace(api)
    commit_workspace(web)

    before, after = (
        json.loads((api / f"openapi.{name}.json").read_text(encoding="utf-8"))
        for name in ("before", "after")
    )
    unchanged = {"removed": [], "added": [], "possible_rename": False}
    assert _response_field_changes(before, after, "/users") == {
        "removed": ["user_id"], "added": ["userId"], "possible_rename": True,
    }
    assert _response_field_changes(before, after, "/accounts") == unchanged
    # Only the request body of POST /users changed.
    assert _response_field_changes(before, after, "/users", "post") == unchanged

    # The field name alone also finds the endpoint that keeps it, and both schemas.
    hits = query_context([api, web], anchors=["user_id"])
    assert not hits["partial"]
    readers = {(row["repo"], row["path"]) for row in hits["evidence"]}
    assert readers == {
        ("api", "openapi.before.json"), ("api", "openapi.after.json"),
        ("web", "accounts.ts"), ("web", "users.ts"),
    }
    # Only a reader that also calls the changed endpoint needs a look.
    calls = query_context([api, web], anchors=["/users"])
    assert not calls["partial"]
    clients = {
        (row["repo"], row["path"])
        for row in calls["evidence"]
        if row.get("contract") == "GET /users"
    }
    assert readers & clients == {("web", "users.ts")}


@pytest.mark.parametrize("changed", ["before", "after"])
def test_openapi_unresolved_ref_is_unsupported_not_an_empty_schema(changed):
    specs = {"before": _users_api("user_id"), "after": _users_api("userId")}
    ref = "#/components/schemas/User"
    response = specs[changed]["paths"]["/users"]["get"]["responses"]["200"]
    response["content"]["application/json"]["schema"] = {"$ref": ref}
    assert _response_field_changes(specs["before"], specs["after"], "/users") == {"unsupported": ref}


def test_literal_hits_groups_scoped_paths_by_checkout(tmp_path: Path) -> None:
    """PR #489: scoped files are bucketed once by checkout with identical multi-repo semantics."""
    from repobrain_engine.hub.context_index import Checkout
    from repobrain_engine.hub.context_pipeline import _literal_hits

    repo_a = tmp_path / "repo_a"
    repo_b = tmp_path / "repo_b"
    repo_a.mkdir()
    repo_b.mkdir()
    (repo_a / "shared.py").write_text("def alpha_fn():\n    return 1\n", encoding="utf-8")
    (repo_a / "unselected.py").write_text("def alpha_fn():\n    return 99\n", encoding="utf-8")
    (repo_b / "shared.py").write_text("def beta_fn():\n    return 2\n", encoding="utf-8")
    (repo_b / "empty.py").write_text("", encoding="utf-8")

    checkouts = {
        "a": Checkout("a", repo_a, "deadbeef", {"shared.py", "unselected.py"}, False, {}, True),
        "b": Checkout("b", repo_b, "deadbeef", {"shared.py", "empty.py"}, False, {}, True),
    }
    # Pre-populate matches with an unselected file to ensure it remains excluded when files scope is set
    checkouts["a"].lines("unselected.py")

    class _CountingScope(set):
        def __init__(self, items):
            super().__init__(items)
            self.iter_count = 0

        def __iter__(self):
            self.iter_count += 1
            return super().__iter__()

    # 1. Zero terms: each non-empty scoped file yields a 100 hit; empty file & unknown checkout skipped
    scope_zero = _CountingScope([
        ("a", "shared.py"),
        ("b", "shared.py"),
        ("b", "empty.py"),
        ("missing", "shared.py"),
    ])
    zero_hits = _literal_hits(checkouts, [], scope_zero)
    assert scope_zero.iter_count == 1
    assert {(repo, path) for _, (repo, path, _) in zero_hits} == {("a", "shared.py"), ("b", "shared.py")}

    # 2. Overlapping terms: only scoped files are searched, unselected cached file excluded
    scope_terms = _CountingScope([("a", "shared.py"), ("b", "shared.py")])
    term_hits = _literal_hits(checkouts, ["alpha_fn", "alpha", "beta_fn"], scope_terms)
    assert scope_terms.iter_count == 1
    hit_files = {(repo, path) for _, (repo, path, _) in term_hits}
    assert hit_files == {("a", "shared.py"), ("b", "shared.py")}
    assert ("a", "unselected.py") not in hit_files

    # 3. Invalid path still raises through Checkout.lines
    with pytest.raises(ValueError):
        _literal_hits(checkouts, [], {("a", "../escape.py")})
