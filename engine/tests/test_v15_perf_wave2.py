"""Deterministic equivalence and work counts for the second performance wave."""
from __future__ import annotations

import ast
import json
import os
import random
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from repobrain_engine.hub import (
    _git_blobs,
    _semantic_cache,
    _utils,
    context_index,
    incremental,
    knowledge_graph,
    scanner,
    semantic_index,
)
from repobrain_engine.hub import generation_snapshot as generation
from repobrain_engine.hub import module_grouping as grouping
from repobrain_engine.hub._guardrail_index import StagedFiles
from repobrain_engine.hub._providers import ProviderConfig, use_provider
from repobrain_engine.hub._utils import committed_inputs, redact_secrets, run_git
from repobrain_engine.hub.language_adapters import get_language_adapter
from repobrain_engine.hub.language_adapters.python_adapter import PythonLanguageAdapter
from repobrain_engine.hub.storage import atomic_write_text


def _git(root, *args):
    result = run_git(args, cwd=root)
    result.check_returncode()
    return result.stdout


def _snapshot(root, head, previous=None):
    result = incremental.build_workspace_snapshot(root, head, previous=previous)
    del result["created_at"]
    return result


@pytest.mark.parametrize("persist", [False, True])
def test_incremental_reuses_only_same_source_and_version(tmp_path, commit_workspace, monkeypatch, persist):
    files = {
        "src/stable.py": 'def stable(): return "private body"\n',
        "src/worker.py": "import stable\ndef work(): pass\n",
        "src/move.py": "def moved(): pass\n",
        "src/gone.py": "def deleted(): pass\n",
        "src/other.ts": "export function other() {}\n",
    }
    for name, content in files.items():
        atomic_write_text(tmp_path / name, content)
    old = _snapshot(tmp_path, commit_workspace(tmp_path))
    (tmp_path / "src/gone.py").unlink()
    (tmp_path / "lib").mkdir()
    (tmp_path / "src/move.py").rename(tmp_path / "lib/move.py")
    atomic_write_text(tmp_path / "src/worker.py", "from lib.move import moved\ndef work(): moved()\n")
    atomic_write_text(tmp_path / "src/new.py", "import stable\n")
    atomic_write_text(tmp_path / "src/test_new.py", "assert True\n")
    head = commit_workspace(tmp_path)
    if persist:
        directory = tmp_path / ".repobrain/baseline"
        generation.save_snapshot(directory, old)
        assert json.loads((directory / "snapshot.json").read_text()) == old
        cache = (directory / "semantic_cache.json").read_text()
        assert "private body" not in cache and "signature" not in cache
        old = generation._load_snapshot_from_root(directory)
    # The ordinary mapping retains grouping history but has no semantic records.
    expected = _snapshot(tmp_path, head, dict(old))
    py = get_language_adapter(Path("file.py"))
    ts = get_language_adapter(Path("file.ts"))
    with patch.object(py, "analyze", wraps=py.analyze) as parse, patch.object(ts, "analyze", wraps=ts.analyze) as typescript:
        assert _snapshot(tmp_path, head, old) == expected
        assert sorted(call.args[2] for call in parse.call_args_list) == ["lib/move.py", "src/new.py", "src/worker.py"]
        typescript.assert_not_called()
        monkeypatch.setattr(_semantic_cache, "SEMANTIC_VERSION", "new schema")
        assert _snapshot(tmp_path, head, old) == expected
        assert typescript.call_count == 1
        assert parse.call_count == 7


def test_incremental_checks_go_module_and_actual_checkout_bytes(tmp_path, commit_workspace):
    atomic_write_text(tmp_path / "go.mod", "module example.org/first\n")
    atomic_write_text(tmp_path / "pkg/foo.go", "package pkg\nfunc Run() {}\n")
    atomic_write_text(tmp_path / "app/file.py", "import original\n")
    before = _snapshot(tmp_path, commit_workspace(tmp_path))
    atomic_write_text(tmp_path / "go.mod", "module example.org/second\n")
    head = commit_workspace(tmp_path)
    atomic_write_text(tmp_path / "app/file.py", "import modified\n")
    actual = _snapshot(tmp_path, head, before)
    assert actual == _snapshot(tmp_path, head, dict(before))
    assert "example.org/second/pkg" in actual["token_to_groups"]
    assert "example.org/first/pkg" not in actual["token_to_groups"]
    assert "modified" in actual["token_to_groups"]
    assert "original" not in actual["token_to_groups"]


def test_persisted_grouping_rebuilds_shared_summary_and_rejects_damage(tmp_path, commit_workspace):
    atomic_write_text(tmp_path / "src/hub.py", "def shared(): return 'body'\n")
    for n in range(5):
        atomic_write_text(tmp_path / f"src/leaf{n}.py", "import hub\n" + "# padding\n" * 3000)
    head = commit_workspace(tmp_path)
    original = _snapshot(tmp_path, head)
    assert "[summary] src/hub.py" in original["file_to_group"]
    directory = tmp_path / ".repobrain/baseline"
    generation.save_snapshot(directory, original)
    previous = generation._load_snapshot_from_root(directory)
    with patch.object(ast, "parse", wraps=ast.parse) as parse:
        assert _snapshot(tmp_path, head, previous) == original
        assert [c.kwargs["filename"] for c in parse.call_args_list] == ["src/hub.py"]
    path = directory / "semantic_cache.json"
    atomic_write_text(path, path.read_text().replace("shared", "broken"))
    with patch.object(ast, "parse", wraps=ast.parse) as parse:
        assert _snapshot(tmp_path, head, previous) == original
        assert parse.call_count == 6


def _graph(root, report):
    graph = knowledge_graph.build_knowledge_graph(root, report)
    del graph["created_at_utc"]
    return graph


def test_reloaded_graph_recovers_headers_without_persisting_code(tmp_path, commit_workspace):
    files = {
        "src/stable.py": (
            '\ufeffimport os\r\n@cache\r\ndef main(\r\n    n=123,\r\n): return "private example"\r\n'
            '\fclass Box(Base): pass\r\nif __name__ == "__main__": main()\r\n'
        ),
        "src/worker.py": "import stable\n",
        "tests/test_worker.py": "def test_worker(): pass\n",
    }
    for name, text in files.items():
        atomic_write_text(tmp_path / name, text, newline="")
    before = commit_workspace(tmp_path)
    directory = tmp_path / ".repobrain/baseline"
    with committed_inputs(tmp_path, files):
        _graph(tmp_path, scanner.full_scan(tmp_path))
        generation.save_snapshot(directory, _snapshot(tmp_path, before))
    assert "private example" not in (directory / "semantic_cache.json").read_text()
    atomic_write_text(tmp_path / "src/worker.py", "from stable import Box\n")
    _git(tmp_path, "commit", "-qam", "change import")
    head = _git(tmp_path, "rev-parse", "HEAD").strip()
    report = scanner.full_scan(tmp_path)
    expected = _graph(tmp_path, report)
    with committed_inputs(tmp_path, files), patch.object(ast, "parse", wraps=ast.parse) as parse:
        incremental.build_change_set(tmp_path, before, head)
        _snapshot(tmp_path, head, generation._load_snapshot_from_root(directory))
        assert _graph(tmp_path, report) == expected
        assert [c.kwargs["filename"] for c in parse.call_args_list] == ["src/worker.py"] * 2


def test_full_graph_grouping_and_contracts_share_one_parse_per_input(tmp_path, commit_workspace):
    files = {
        "src/routes.py": (
            '\ufeff@router.get("/hi")\r\nasync def answer():\r\n'
            '    def inner():\r\n        return requests.get("/inner")\r\n    return inner()\r\n'
        ),
        "src/broken.py": 'if :\n    requests.get("/broken")\n',
        "src/other.py": "from routes import answer\n",
    }
    for name, content in files.items():
        atomic_write_text(tmp_path / name, content, newline="")
    head = commit_workspace(tmp_path)
    report = scanner.full_scan(tmp_path)

    expected = _graph(tmp_path, report)
    snapshot = _snapshot(tmp_path, head)
    with committed_inputs(tmp_path, files), patch.object(ast, "parse", wraps=ast.parse) as parse:
        assert _graph(tmp_path, report) == expected
        grouping.load_module_files(tmp_path / "src", tmp_path)
        assert _snapshot(tmp_path, head) == snapshot
        assert sorted(c.kwargs["filename"] for c in parse.call_args_list) == sorted(files)
        rows = snapshot["context_index"]["records"]["src/routes.py"]
        assert [(r["symbol"], r["owner"]) for r in rows] == [("answer", 2), ("inner", 3)]
        changed = "def changed(): return 1\n"
        result = semantic_index.analyze_source_file(tmp_path, tmp_path / "src/routes.py", content=changed)
        assert [s.name for s in result.symbols] == ["changed"]
        assert parse.call_count == 4
    assert _semantic_cache.current_cache.get() is None


def test_signature_work_is_proportional_to_headers():
    adapter = PythonLanguageAdapter()
    header = 'async def café(\n    value: str = "a:b",\n) -> lambda x: x:'
    body = '\n    """Drinks."""\n    pass\n\fclass Service(Base):\n    """First line.\n    More."""\n'
    method = '    def work(self): return "\u2028"'
    text = f"@deco\n{header}{body}{method}\n" + "def duplicate(): pass\n" * 200

    class CountedLines(list):
        def __getitem__(self, key):
            if isinstance(key, slice):
                assert key.stop is not None and key.stop - key.start <= 3
            return super().__getitem__(key)

    lines = CountedLines(adapter._source_lines(text))
    with patch.object(adapter, "_source_lines", return_value=lines) as split, \
            patch.object(adapter, "_signature", wraps=adapter._signature) as signature:
        result = adapter.analyze(Path("."), Path("lib.py"), "lib.py", text)
    split.assert_called_once()
    assert signature.call_count == 203
    assert [s.signature for s in result.symbols] == [header, "\fclass Service(Base):"] + ["def duplicate(): pass"] * 200
    assert result.signature_summary == (
        f'# Signatures from lib.py\n\n{header}\n    """Drinks."""\n\n'
        f'\fclass Service(Base):\n    """First line."""\n{method}'
        + "\n\ndef duplicate(): pass" * 200
    )


@pytest.mark.parametrize("count", [1, 10, 40, 200])
def test_index_and_change_batches_obey_git_framing(tmp_path, commit_workspace, count):
    names = ["[id] 文.py", "i 文.py", "binary.py", "-leading.py"]
    if os.name != "nt":
        names += ["line\nbreak.py", "tab\tfile.py", "a:b.py"]
    names = (names + [f"f{i:03}.py" for i in range(count)])[:count]
    for i, name in enumerate(names):
        atomic_write_text(tmp_path / name, f"import old\ndef old_{i}(): pass\n")
    before = commit_workspace(tmp_path)
    _git(tmp_path, "config", "core.autocrlf", "false")
    contents = {}
    for i, name in enumerate(names):
        data = f"import new\r\ndef new_{i}(): pass\r\n".encode()
        if name == "binary.py":
            data = b"\xff\x00\nblob 1\n\n"
        (tmp_path / name).write_bytes(data)
        contents[name] = data
    _git(tmp_path, "add", "-A")
    for name in names:
        (tmp_path / name).unlink()
    with patch.object(subprocess, "run", wraps=subprocess.run) as run:
        index = StagedFiles(tmp_path, None)
        assert index.paths == set(contents)
        assert {p: (index.size(p), index.read(p)) for p in sorted(index.paths)} == {
            name: (len(data), data) for name, data in contents.items()
        }
        assert run.call_count <= 2 + 2 * ((count + 127) // 128)
        for call in run.call_args_list:
            assert call.kwargs["timeout"] > 0
            payload = call.kwargs.get("input")
            if payload is None:
                assert call.kwargs["stdin"] == subprocess.DEVNULL
            else:
                assert all(len(oid) in (40, 64) for oid in payload.splitlines())
    _git(tmp_path, "commit", "-qm", "second")
    after = _git(tmp_path, "rev-parse", "HEAD").strip()
    with patch.object(subprocess, "run", wraps=subprocess.run) as run:
        changes = incremental.build_change_set(tmp_path, before, after)
        assert run.call_count <= 1 + 3 * ((count + 127) // 128)
    assert {c.path for c in changes} == set(names)
    for change in changes:
        i = names.index(change.path)
        assert change.old_symbols == [f"function:old_{i}"]
        assert change.new_symbols == ([] if change.path == "binary.py" else [f"function:new_{i}"])
        assert change.imports_removed == ["old"]
        assert change.signature_changed
        if count <= 10:
            literal = ":(literal)" + change.path
            expected = _git(tmp_path, "diff", "--no-ext-diff", "--unified=3", "-M", before, after, "--", literal)
            assert change.patch == expected


def test_batched_renames_and_directory_replacement_match_literal_diff(tmp_path, commit_workspace):
    for path in ("old [id]", "moved.txt", "remove", "sibling"):
        atomic_write_text(tmp_path / path, path + "\n")
    base = commit_workspace(tmp_path)
    (tmp_path / "old [id]").rename(tmp_path / "new [σ]")
    (tmp_path / "remove").unlink()
    atomic_write_text(tmp_path / "remove/child", "new child\n")
    atomic_write_text(tmp_path / "sibling", "with\rdiff --git data\n", newline="")
    atomic_write_text(tmp_path / "added", "plain addition\n")
    head = commit_workspace(tmp_path)
    changes = incremental.build_change_set(tmp_path, base, head)
    assert [c.old_path for c in changes if c.change_type == "renamed"] == ["old [id]"]
    for change in changes:
        expected = _git(tmp_path, "diff", "--no-ext-diff", "--unified=3", "-M", base, head, "--",
                        f":(literal){change.old_path or change.path}", f":(literal){change.path}")
        assert change.patch == expected


def test_git_batch_is_bounded_and_propagates_errors(tmp_path, monkeypatch):
    _git(tmp_path, "init", "-q")
    for name, data in [("small", b"ok"), ("too-large", b"x" * 20)]:
        (tmp_path / name).write_bytes(data)
    _git(tmp_path, "add", ".")
    index = StagedFiles(tmp_path, None)
    assert index.size("small") == 2
    with patch.object(_git_blobs, "run_git", wraps=run_git) as run:
        assert index.read("small", limit=10) == b"ok"
        assert len(run.call_args.kwargs["input_bytes"].splitlines()) == 1
        assert index.size("too-large") == 20
    oid = "a" * 40
    for output in (b"", b"a missing\n", f"{oid} blob 10\nabc\n".encode(), f"{oid} blob 0\n\nextra".encode()):
        result = subprocess.CompletedProcess([], 0, output)
        with patch.object(_git_blobs, "run_git", return_value=result), pytest.raises(ValueError, match="cat-file"):
            _git_blobs.git_blobs(tmp_path, [oid])
    timeout = subprocess.TimeoutExpired("git", 15)
    with patch.object(_git_blobs, "run_git", side_effect=timeout), pytest.raises(ValueError, match="timed out"):
        _git_blobs.git_blobs(tmp_path, [oid])
    monkeypatch.setenv("RB_SAMPLE_TOKEN", "private-value")
    error = subprocess.CompletedProcess([], 1, b"", b"private-value")
    with patch.object(_git_blobs, "run_git", return_value=error), pytest.raises(ValueError, match="failed: <redacted>"):
        _git_blobs.git_blobs(tmp_path, [oid])


def test_previous_ids_match_sorted_greedy_reference(tmp_path, monkeypatch):
    rng = random.Random(210)
    previous = {}
    groups = []
    for i in range(100):
        name = f"part{i}"
        files = [f"file{i}.py", f"file{i + 1}.py"]
        previous[f"old{i:03}"] = {"module": "app", "group_name": name, "files": files}
        if i % 7 == 0:
            continue
        if i % 4 == 1:
            name = f"split{i}"
            files = files[:1]
        sources = [grouping.SourceFile(p, tmp_path / p, "", "Python", 1, "implementation", 1, p) for p in files]
        groups.append(grouping.FileGroup(name, sources))
    previous["duplicate"] = dict(previous["old002"])
    previous["elsewhere"] = dict(previous["old003"], module="other")
    rng.shuffle(groups)
    monkeypatch.setattr(scanner, "discover_modules", lambda _: [SimpleNamespace(identifier="app", directory=".", files=())])
    monkeypatch.setattr(grouping, "load_module_files", lambda *a, **kw: [])
    monkeypatch.setattr(grouping, "group_files", lambda *a: groups)
    unused, expected = set(previous), {}
    for group in groups:
        paths = {f.rel_path for f in group.files}
        best = None
        for key in sorted(unused):
            row = previous[key]
            if row["module"] != "app":
                continue
            if row["group_name"] == group.name:
                best = 1, key
                break
            prior = set(row["files"])
            score = len(prior & paths) / len(prior | paths)
            if score and (best is None or score > best[0]):
                best = score, key
        key = best[1] if best else generation._stable_group_id("app", group.name, paths)
        unused.discard(key)
        expected[key] = {
            "group_id": key, "module": "app", "group_name": group.name, "files": sorted(paths),
            "artifact_path": f"agents/app/{group.name}.md",
        }
    with patch.object(generation, "sorted", wraps=sorted, create=True) as sort:
        actual = generation._group_inventory(tmp_path, {"groups": previous})
        assert actual["groups"] == expected
        assert sum(len(c.args[0]) for c in sort.call_args_list if isinstance(c.args[0], (set, dict))) <= len(previous)


def test_redaction_enumerates_once_per_batch_and_observes_live_credentials(monkeypatch):
    class Environment(dict):
        scans = 0

        def __iter__(self):
            self.scans += 1
            return super().__iter__()

        def get(self, key, *args):
            assert not key.startswith("UNRELATED")
            return super().get(key, *args)

    env = Environment({f"UNRELATED_{i}": "irrelevant" for i in range(200)})
    monkeypatch.setattr(_utils.os, "environ", env)
    monkeypatch.setenv("mixed_Key", "payment")
    monkeypatch.setenv("MY_SECRET", "payment-service")
    assert redact_secrets("payment-service payment") == "<redacted> <redacted>"
    monkeypatch.delenv("MY_SECRET")
    monkeypatch.setenv("mixed_Key", "replacement")
    assert redact_secrets("payment replacement") == "payment <redacted>"
    source = '\n'.join(f'requests.get("/payment/{i}")' for i in range(40))
    env.scans = 0
    assert len(context_index._extract("app.py", source)) == 40
    assert env.scans <= 2
    with use_provider(ProviderConfig(model="test", api_key="payment")):
        assert context_index._extract("app.py", source) == []
    monkeypatch.setenv("new_token", "payment")
    assert context_index._extract("app.py", source) == []
    monkeypatch.delenv("new_token")
    assert len(context_index._extract("app.py", source)) == 40
    assert redact_secrets('password="some value"') == "password=<redacted>"
