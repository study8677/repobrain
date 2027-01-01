"""Seeded inventory, graph, source and Git path regressions for Wave 1A."""
from __future__ import annotations

import random
from collections import Counter
from copy import deepcopy
from types import SimpleNamespace

import pytest
from repobrain_engine.hub import (
    agents,
    ask_tools,
    context_index,
    generation_snapshot,
    incremental_artifacts,
    knowledge_graph,
    refresh_state,
    scanner,
    semantic_index,
)
from repobrain_engine.hub._utils import run_git
from repobrain_engine.hub.fact_extraction import fact_prompt
from repobrain_engine.hub.language_adapters import get_language_adapter
from repobrain_engine.hub.module_grouping import load_module_files
from repobrain_engine.hub.storage import atomic_write_json, atomic_write_text


def test_target_graph_is_authoritative_across_limits_deletions_and_corruption(tmp_path, monkeypatch):
    """A1-03. Even an unchanged file can enter or leave the target graph."""
    rng = random.Random(103)
    for name in "abcdef":
        atomic_write_text(tmp_path / f"{name}.py", f"import os\ndef {name}(): pass\n")

    def build(limit):
        monkeypatch.setenv("RB_KNOWLEDGE_GRAPH_FILE_LIMIT", str(limit))
        report = scanner.full_scan(tmp_path)
        report.file_metadata = dict(sorted(report.file_metadata.items()))
        return knowledge_graph.build_knowledge_graph(tmp_path, report)

    path = tmp_path / ".repobrain/knowledge_graph.json"
    previous = build(1)
    assert "file:a.py" in {node["id"] for node in previous["nodes"]}
    (tmp_path / "a.py").unlink()
    for limit in [1, 0, *rng.choices(range(6), k=7)]:
        target = build(limit)
        expected = {n["id"] for n in target["nodes"]}
        assert {"file:b.py", "symbol:b.py:b"} <= expected
        damaged = deepcopy(target)
        damaged["nodes"] = [n for n in damaged["nodes"] if n["id"] != "file:b.py"]
        for old in (
            previous, damaged, {}, {"nodes": None}, {"nodes": [], "edges": []},
            dict(target, nodes=[None]), dict(target, edges=[{"from": []}]),
            dict(target, edges=None), dict(target, nodes=target["nodes"] * 2),
        ):
            atomic_write_json(path, old)
            if old is not previous:
                assert not refresh_state._refresh_artifact_valid(path)
            patched = incremental_artifacts._patch_knowledge_graph(path, target, {"a.py"})
            assert {n["id"] for n in patched["nodes"]} == expected
            assert patched["edges"] == target["edges"]
            assert all({e["from"], e["to"]} <= expected for e in patched["edges"])
        with pytest.raises(ValueError, match="endpoint"):
            incremental_artifacts._patch_knowledge_graph(path, damaged, set())
        previous = target

    target = build(0)
    for node in target["nodes"]:
        node["annotation"] = "previous"
    atomic_write_json(path, target)
    merged = incremental_artifacts._patch_knowledge_graph(path, build(0), {"b.py"})
    indexed = {node["id"]: node for node in merged["nodes"]}
    assert "annotation" not in indexed["file:b.py"]
    assert indexed["file:c.py"]["annotation"] == "previous"


def _check_ownership(root, expected):
    modules = scanner.discover_modules(root)
    names = [m.identifier for m in modules]
    assert len(set(names)) == len(names)
    assert Counter(p.as_posix() for m in modules for p in m.files) == Counter(expected)
    assert Counter(
        source.rel_path for module in modules
        for source in load_module_files(root / module.directory, root)
        if source.category != "test"
    ) == Counter(expected)
    inventory = generation_snapshot._group_inventory(root)
    assert set(inventory["file_to_group"]) == set(expected)
    groups = inventory["groups"]
    assert len({g["artifact_path"] for g in groups.values()}) == len(groups)
    ownership = {path: groups[key]["module"] for path, key in inventory["file_to_group"].items()}
    swarm = agents.build_refresh_module_swarm_v2("offline", root)
    scheduled = [(f.rel_path, mod) for mod, entries in swarm for _, g, _ in entries for f in g.files]
    assert Counter(scheduled) == Counter(ownership.items())
    return modules


def test_split_thresholds_preserve_all_files_and_schedule_each_once(tmp_path, monkeypatch):
    """A1-05. Include both direct residuals and files outside the inner package."""
    monkeypatch.setattr(agents, "create_agent", lambda **kwargs: SimpleNamespace(**kwargs))
    rng = random.Random(105)
    for i, threshold in enumerate([6, *rng.sample(range(2, 10), 5)]):
        monkeypatch.setenv("RB_AUTO_SPLIT_THRESHOLD", str(threshold))
        root = tmp_path / str(i)
        expected = ["services/router.py", "services/_internal/common.py"]
        for count in range(1, threshold + 2):
            expected.append(f"services/part_{count}/nested/main.py")
            if count < threshold - 1:
                continue
            for file in expected:
                atomic_write_text(root / file, "def dispatch(): pass\n")
            atomic_write_text(root / "services/tests/unused.py", "pass")
            modules = _check_ownership(root, expected)
            if count >= threshold:
                parent = next(m for m in modules if m.identifier == "services")
                assert {p.as_posix() for p in parent.files} == set(expected[:2])
    monkeypatch.setenv("RB_AUTO_SPLIT_THRESHOLD", "6")
    root = tmp_path / "deep"
    expected = ["engine/launch.py", "engine/pkg/__init__.py", "engine/scripts/run.py"]
    for count in range(1, 5):
        expected.append(f"engine/pkg/part{count}/main.py")
        for file in expected:
            atomic_write_text(root / file, "pass\n")
        modules = _check_ownership(root, expected)
        assert len(modules) == (count + 1 if count >= 3 else 1)


def test_split_identifiers_resolve_to_original_directories(tmp_path, monkeypatch):
    """A1-06. Exercise unrelated direct directories and ambiguous flattenings."""
    monkeypatch.setattr(agents, "create_agent", lambda **kwargs: SimpleNamespace(**kwargs))
    monkeypatch.setenv("RB_AUTO_SPLIT_THRESHOLD", "2")
    rng = random.Random(106)
    expected = []
    for prefix in ["a", *rng.sample(list("efghijk"), 3)]:
        for suffix in ("b", "b_c", "b/c", "x"):
            expected.append(f"{prefix}/{suffix}/main.py")
        expected.extend([f"{prefix}_b/c/main.py", f"{prefix}_b/x/main.py"])
        atomic_write_text(tmp_path / f"{prefix}_b/data.txt", "not source")
    for path in expected:
        atomic_write_text(tmp_path / path, "pass")
    assert scanner.resolve_module_path(tmp_path, "a_b") == tmp_path / "a/b"
    expected += ["a_b/main.py", "a_b_c/main.py"]
    for path in expected[-2:]:
        atomic_write_text(tmp_path / path, "pass")
    modules = _check_ownership(tmp_path, expected)
    assert scanner.detect_modules(tmp_path) == [m.identifier for m in modules]
    for module in modules:
        directory = scanner.resolve_module_path(tmp_path, module.identifier)
        assert directory == tmp_path / module.directory
        assert all((tmp_path / path).is_relative_to(directory) for path in module.files)


def test_history_uses_exact_pathspecs(tmp_path, monkeypatch, commit_workspace):
    """A1-07. Brackets in tracked filenames never expand to sibling names."""
    monkeypatch.setenv("RB_RETRIEVAL_MODE", "off")
    rng = random.Random(107)
    atomic_write_text(tmp_path / "readme.md", "start")
    commit_workspace(tmp_path)
    history = ask_tools.create_ask_tools(tmp_path)["git_file_history"]
    log = ask_tools.create_git_tools(tmp_path)["git_log"]
    for letter in rng.sample(list("abcdefghijklm"), 5):
        ordinary = f"pages/{letter}.ts"
        literal = f"pages/[{letter}].ts"
        for path, message in ((ordinary, "ordinary"), (literal, "bracketed")):
            atomic_write_text(tmp_path / path, "export const value = 1")
            run_git(["add", "--", f":(literal){path}"], cwd=tmp_path).check_returncode()
            run_git(["commit", "-qm", message], cwd=tmp_path).check_returncode()
            if path == ordinary:
                assert "No git history" in log(path=literal)
                assert "No git history" in history(literal)
        for result in (log(path=literal), history("./" + literal)):
            assert "bracketed" in result and "ordinary" not in result
        for result in (log(path=ordinary), history(ordinary)):
            assert "ordinary" in result and "bracketed" not in result


def test_binary_sources_excluded_before_facts_and_semantics(tmp_path):
    """A1-13. A source suffix must not bypass whole-payload validation."""
    rng = random.Random(113)
    atomic_write_text(tmp_path / "app/valid.py", "def café(): return 1\n")
    binary = []
    for ext in ("py", "ts", "go"):
        for i, offset in enumerate([0, 2047, 2048, 4097, *rng.choices(range(65536), k=4)]):
            name = f"app/binary{i}.{ext}"
            payload = rng.choice([b"\x00", b"\x00\xff", b"\xff\xfe", b"\x01\x02\x03"])
            (tmp_path / name).write_bytes(b" " * offset + payload + b"tail")
            binary.append(name)
    (tmp_path / "main.py").write_bytes(b"\0" + rng.randbytes(20))
    binary.append("main.py")
    (tmp_path / "app/large.py").write_bytes(b"a" * (2 * 1024 * 1024) + b"\0")
    binary.append("app/large.py")
    atomic_write_text(tmp_path / "alone/code.go", "package main\0")
    binary.append("alone/code.go")
    report = scanner.full_scan(tmp_path)
    assert report.binary_files == len(binary)
    assert not report.entry_points
    assert scanner.detect_modules(tmp_path) == ["app"]
    for name in binary:
        assert report.file_metadata[name]["type"] == "binary"
        assert report.file_metadata[name]["is_binary"]
        assert context_index.read_source(tmp_path, name) is None
    assert list(semantic_index.build_semantic_index(tmp_path).by_rel_path()) == ["app/valid.py"]
    group, = generation_snapshot._group_inventory(tmp_path)["_group_objects"].values()
    prompt = fact_prompt(tmp_path, group, 0)
    assert "café" in prompt and "binary" not in prompt
    (tmp_path / "app/valid.py").write_bytes(b"\x00")
    with pytest.raises(ValueError, match="Changed or ineligible"):
        fact_prompt(tmp_path, group, 0)


@pytest.mark.parametrize(("name", "source"), [
    ("app.py", "import os\ndef answer():\n    return 42\n"),
    ("app.go", 'package main\nimport "fmt"\nfunc main() { fmt.Println(42) }\n'),
    ("app.ts", "export function answer() { return 42; }\n"),
    ("app.sh", "echo hello\n"),
    ("lib.rs", "pub fn answer() -> i32 { 42 }\n"),
])
def test_bom_and_newlines_change_only_the_source_view(tmp_path, name, source):
    """A1-14. Preserve source bytes while all parser views stay equivalent."""
    path = tmp_path / name
    expected = semantic_index.analyze_source_file(tmp_path, path, content=source)
    if name == "app.py":
        assert expected.imports == ["os"] and expected.symbols[0].line == 2
    if name == "app.go":
        assert expected.package_name == "main" and expected.entrypoints
    rng = random.Random(114)
    for bom in ("", "\ufeff"):
        for newline in ("\n", "\r\n", None):
            text = bom + "".join(line + (newline or rng.choice(["\n", "\r\n"])) for line in source.splitlines())
            path.write_bytes(text.encode())
            assert semantic_index.analyze_source_file(tmp_path, path, content=text) == expected
            if name in {"app.py", "app.go"}:
                assert get_language_adapter(path).analyze(tmp_path, path, name, text) == expected
            assert semantic_index.analyze_source_file(tmp_path, path) == expected
            assert semantic_index.build_semantic_index(tmp_path).files == [expected]
            assert context_index.read_source(tmp_path, name) == text
            assert path.read_bytes() == text.encode()
