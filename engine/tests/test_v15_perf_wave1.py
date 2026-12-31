"""Deterministic output and work-count checks for the Wave 1 hot paths."""
from __future__ import annotations

import ast
import io
import json
import os
import random
from collections import Counter
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import patch

import pytest

from repobrain_engine.hub import (
    _guardrail_matchers as matchers,
    _merkle,
    ask_retrieval as ask,
    context_index,
    context_packing as packing,
    context_pipeline,
    module_grouping,
    scanner,
    structure,
)
from repobrain_engine.hub._utils import committed_inputs
from repobrain_engine.hub.language_adapters.typescript_adapter import TypeScriptLanguageAdapter
from repobrain_engine.hub.storage import atomic_write_text


def test_guardrail_offsets_reused_only_for_the_same_source_and_newlines():
    js = matchers.Source("app.ts", "// Foo()\u2028Foo()\u2029'Foo()'\r\nFoo()")
    py = matchers.Source("app.py", "from pkg import Ｆoo as f\r\n# Foo()\r\nf()\r\n")
    with patch.object(matchers, "_line_starts", wraps=matchers._line_starts) as starts:
        for _ in range(10):
            for source, raw, masked in ((js, [1, 2, 3, 4], [2, 4]), (py, [2], [])):
                for text, expected in ((source.text, raw), (source.code, masked)):
                    hits = matchers.match_regex(text, source.path, "Foo", strip_trivia=False)
                    assert [h["line"] for h in hits] == expected
            assert py.match_call_universal("pkg.Foo") == [
                {"line": 3, "column": 1, "actual_backend": "python_ast"}
            ]
            assert js.match_call_universal("Foo") == [
                {"line": n, "column": 1, "actual_backend": "universal_lexer"} for n in (2, 4)
            ]
        assert starts.call_count == 4
        assert [h["line"] for h in matchers.match_regex(js.text, "app.go", "Foo", strip_trivia=False)] == [
            1, 1, 1, 2,
        ]
        assert starts.call_count == 5
    partial = matchers.Source("bad.py", "if :")
    assert partial.match_call_universal("absent", allow_partial=True) == []
    with pytest.raises(SyntaxError):
        partial.match_call_universal("absent")
    with patch.object(matchers.re, "compile", wraps=matchers.re.compile) as compile_pattern:
        assert js.match_call_universal("pkg.absent") == []
        js.match_call_universal("Foo")[0]["line"] = 0
        assert js.match_call_universal("Foo")[0]["line"] == 2
        compile_pattern.assert_not_called()


def test_retrieval_one_walk_and_exact_calls_per_name(tmp_path, monkeypatch):
    files = {
        "defs.py": "@wrap\nasync def Alpha(): pass\ndef enclosing():\n    def beta(): pass\n",
        "wide_name.py": "def ｇａｍｍａ(): pass\n",
        "unused.py": "def ignored(): pass\n" * 100,
        "invalid.py": "def broken(:\n" + "Alpha(); Alpha(); beta()\n" * 10 + "gamma ()\n",
        "deploy": "#!/usr/bin/env bash\nrun_job() { true; }\n# run_job\nrun_job; run_job\n",
        "large.md": "irrelevant" * 20000,
        "node_modules/extra.py": "def beta(): pass\n",
    }
    for path, text in files.items():
        atomic_write_text(tmp_path / path, text)
    question = "alpha BETA gamma run_job"
    reads = Counter()
    read_text = Path.read_text

    def record_read(path, *args, **kwargs):
        if path.parent == tmp_path:
            reads[path.name] += 1
        return read_text(path, *args, **kwargs)

    with monkeypatch.context() as m:
        m.setattr(Path, "read_text", record_read)
        with patch.object(os, "walk", wraps=os.walk) as walk, patch.object(ast, "parse", wraps=ast.parse) as parse:
            answer = ask._build_retrieval_semantic_answer(tmp_path, question)
            assert walk.call_count == 1
            assert parse.call_count == 3
    assert reads == Counter(["defs.py", "wide_name.py", "unused.py", "invalid.py", "deploy"])
    expected = ["基于检索到的函数实现与调用关系:"]
    for name, location, snippet in (
        ("Alpha", "defs.py:2", "async def Alpha(): pass"),
        ("beta", "defs.py:4", "def beta(): pass"),
        ("gamma", "wide_name.py:1", "def ｇａｍｍａ(): pass"),
    ):
        expected.extend([f"- 函数 {name} 定义于 {location}", "```python", snippet, "```", "  相关调用:"])
        if name == "gamma":
            expected.append("  - invalid.py:12: gamma ()")
        else:
            expected.extend(f"  - invalid.py:{n}: Alpha(); Alpha(); beta()" for n in range(2, 10))
    expected.extend([
        "- Shell 函数 run_job 定义于 deploy:2", "```bash", "run_job() { true; }", "```",
        "  相关调用:", "  - deploy:4: run_job; run_job",
    ])
    assert answer == "\n".join(expected)
    assert ask._find_call_sites(tmp_path, "beta", limit=1) == ["invalid.py:2: Alpha(); Alpha(); beta()"]
    assert ask._find_shell_call_sites(tmp_path, "run_job") == ["deploy:4: run_job; run_job"]
    atomic_write_text(tmp_path / "extra.py", "def beta(): pass\n")
    assert ask._build_retrieval_semantic_answer(tmp_path, question) is None


def test_shell_detection_reads_only_decoded_prefix(tmp_path):
    path = tmp_path / "script"
    path.write_bytes(b"#!\xff/usr/bin/env bash\n" + b"x" * 20000)
    with patch.object(Path, "open", wraps=path.open) as opened:
        assert ask._iter_shell_files(tmp_path) == [path]
        opened.assert_called_once_with(encoding="utf-8", errors="ignore")
    stream = io.StringIO("#!/usr/bin/env bash -e\n")
    with patch.object(Path, "open", return_value=stream), patch.object(stream, "read", wraps=stream.read) as read:
        assert ask._is_shell_file(path)
        read.assert_called_once_with(len("#!/usr/bin/env bash"))


def test_structure_prunes_before_descent_and_preserves_scope(tmp_path, monkeypatch):
    paths = ["src/b.py", "src/a.py", "src/.visible/lib.py", "src/tests/test_one.py"]
    for name in paths:
        atomic_write_text(tmp_path / name, "one\ntwo\n")
    before = structure.extract_structure(tmp_path)
    module = structure.generate_module_context(tmp_path, "src")
    assert before.index("a.py") < before.index("b.py")
    assert "test_one.py" in before and "test_one.py" not in module
    assert "lib.py" in module
    monkeypatch.setattr(structure, "_STRUCTURE_LIMIT", 215)
    truncated = structure.extract_structure(tmp_path)
    assert "truncated" in truncated
    excluded = {".git", ".venv", "node_modules", "__pycache__", "pkg.egg-info", "localenv"}
    for directory in excluded:
        atomic_write_text(tmp_path / "src" / directory / "sub/ignored.py", "ignored\n")
    atomic_write_text(tmp_path / "src/localenv/pyvenv.cfg", "home = somewhere")
    scandir = os.scandir

    def checked(path):
        assert not excluded.intersection(Path(path).relative_to(tmp_path).parts)
        return scandir(path)

    monkeypatch.setattr(os, "scandir", checked)
    assert structure.extract_structure(tmp_path) == truncated
    assert structure.generate_module_context(tmp_path, "src") == module
    with committed_inputs(tmp_path, ["src/b.py"]):
        assert structure.extract_structure(tmp_path) == (
            structure._STRUCTURE_HEADER + f"## src/  (1 files, 2 lines)\n- `{Path('src/b.py')}` [Python] (2 lines)"
        )


@pytest.mark.parametrize("options", [{"anchors": ["refund"]}, {"task": "refund total", "schema": "context.v2"}])
def test_compact_checkout_matches_eager_ranking_and_stale_checks(tmp_path, commit_workspace, options):
    sources = {
        f"pkg/source{i}.py": "\ufeffdef refund_total():\r\n    return '退款'\u2028# refund total\n" * 6
        for i in range(12)
    }
    for name, text in sources.items():
        atomic_write_text(tmp_path / name, text, newline="")
    commit_workspace(tmp_path)
    repo = context_index.load_checkout("api", tmp_path, ["refund"])
    assert set(repo.matches) == set(sources)
    eager = context_index.Checkout("api", tmp_path, repo.head, repo.files, False, {}, False)
    eager.matches = {name: text.splitlines() for name, text in sources.items()}
    for name in eager.matches:
        eager.lines(name)
    with patch.object(context_pipeline, "load_checkout", return_value=eager):
        expected = context_pipeline.query_context(tmp_path, **options)
    with patch.object(context_pipeline, "load_checkout", return_value=repo):
        actual = context_pipeline.query_context(tmp_path, **options)
    assert actual == expected
    assert actual["evidence"]
    row = actual["evidence"][0]
    assert row["text"].startswith("def refund_total")
    assert repo.lines(row["path"]) is repo.lines(row["path"])
    assert context_pipeline._expand({"api": repo}, [row["ref"]] * 2) == context_pipeline._expand(
        {"api": eager}, [row["ref"]]
    )
    atomic_write_text(tmp_path / row["path"], sources[row["path"]].removeprefix("\ufeff"))
    with pytest.raises(ValueError, match="Source changed"):
        repo.verify()


def test_ranking_does_not_pin_all_match_lines(tmp_path, commit_workspace):
    for i in range(8):
        atomic_write_text(tmp_path / f"file{i}.md", "refund total\nmore text\n" * 50)
    commit_workspace(tmp_path)
    repo = context_index.load_checkout("api", tmp_path, ["refund"])
    result = context_pipeline._collect(
        {"api": repo}, ["refund", "total"], set(), False, page=None, matches=[], words=["refund", "total"],
    )
    assert [(p, n) for _, p, n in result.tail] == [(p, n) for p in sorted(repo.files) for n in (1, 99)]
    assert all(repo.matches[p] is not repo.matches[p] for p in repo.matches)
    result.row(0)
    assert sum(repo.matches[p] is repo.matches[p] for p in repo.matches) == 1


def _serialized(out):
    return json.dumps(out, ensure_ascii=False, separators=(",", ":"))


def _reference_reminders(out, living, budget):
    """Slow oracle for this fixture. Trial every edit against the complete JSON."""
    lk = out["living_knowledge"]

    def fits():
        return len(_serialized(out)) <= budget

    def append(field, entry):
        lk["omitted"] -= 1
        for candidate in (entry, packing._compact_living_item(field, entry)):
            if candidate is None:
                continue
            lk[field].append(candidate)
            if fits():
                return
            lk[field].pop()
        lk["omitted"] += 1

    for warning in living["warnings"]:
        append("warnings", warning)
    for field in ("pitfalls", "guardrails"):
        for index, compact in enumerate(lk[field]):
            original = next(x for x in living[field] if x["id"] == compact["id"])
            if original.get("pitfall_id"):
                continue
            lk[field][index] = original
            if not fits():
                lk[field][index] = compact
    for pitfall in living["pitfalls"]:
        if not pitfall.get("guardrail"):
            append("pitfalls", pitfall)
    for decision in living["decisions"]:
        append("decisions", decision)
    for rule in living["rules"]:
        content = rule["content"]
        lk["rules"].append(rule)
        if not fits():
            lk["rules"].pop()
            shell = {**rule, "content": "", "truncated": True}
            lk["rules"].append(shell)
            if len(_serialized(out)) + 16 > budget:
                lk["rules"].pop()
                continue
            for n in range(len(content), 15, -1):
                lk["rules"][-1] = {**shell, "content": content[:n].rstrip()}
                if fits():
                    break
            else:
                lk["rules"].pop()
                continue
        lk["omitted"] -= 1
    lk["pitfalls"].sort(key=lambda p: {"needs_review": 1, "expired": 2}.get(p["status"], 0))


def test_incremental_budget_matches_full_serialization(monkeypatch):
    text = '金额🙂"\\\n\t '
    linked = {"id": "bound", "pitfall_id": "old", "pitfall_status": "expired"}
    living = {
        "guardrails": [linked, {"id": "solo", "matcher": "regex", "details": text * 6}],
        "pitfalls": [
            {"id": "old", "status": "expired", "guardrail": linked, "details": text * 3},
            {"id": "new", "status": "fresh", "details": text * 5},
        ],
        "decisions": [{"id": "vote", "decision": text, "details": text * 4}],
        "warnings": [f"{n}{text}" for n in range(7)],
        "rules": [{"content": text * 6}, {"content": text * 5}],
    }
    rows = [{"text": text * i} for i in range(1, 5)]

    def pack(budget):
        return packing._pack(
            {"schema": "context.v1", "matches": len(rows)}, rows,
            [{"source": 0, "target": 1}], [{"via": 1, "index": 2}], budget, living_knowledge=living,
        )

    full = len(_serialized(pack(100000)))
    rng = random.Random(1501)
    budgets = [full + i for i in (-1, 0, 1)] + [rng.randint(580, full) for _ in range(100)]
    with monkeypatch.context() as m:
        m.setattr(packing, "pack_reminders", _reference_reminders)
        expected = [_serialized(pack(b)) for b in budgets]
    for budget, reference in zip(budgets, expected):
        assert _serialized(pack(budget)) == reference
        assert len(reference) <= budget
    assert any('"truncated":true' in doc for doc in expected)


def test_policy_upgrades_serialize_response_once(monkeypatch):
    living = {"guardrails": [{"id": str(n), "details": "extra"} for n in range(160)]}
    out = packing.pack_policy({"schema": "context.v1"}, living, 100000)
    size = packing._size
    response_sizes = []

    def counted(obj):
        if obj is out:
            response_sizes.append(size(obj))
        return size(obj)

    monkeypatch.setattr(packing, "_size", counted)
    packing.pack_reminders(out, living, 100000)
    assert len(response_sizes) == 1
    assert out["living_knowledge"]["guardrails"] == living["guardrails"]


def test_typescript_shared_views_keep_line_local_declarations(tmp_path):
    source = r"""import { thing as alias } from './other.ts';
import './base';
/* import 'ignored';
 * { */
const help = `require("fake")
}`;
export function main(
    value = "a(\"b"
) {
    return <p>{value}</p>;
}
if (import.meta.main) main();
"""
    adapter = TypeScriptLanguageAdapter()
    path = "src/view.tsx"
    with patch.object(adapter, "_source_views", wraps=adapter._source_views) as views:
        record = adapter.analyze(tmp_path, tmp_path / path, path, source)
    counts = Counter(call.args[0] for call in views.call_args_list)
    assert counts[source] == 1 and max(counts.values()) == 1
    assert record.imports == ["src/other", "src/base"]
    assert record.entrypoints == ["main"]
    signature = "\n".join(source.splitlines()[6:9])
    assert [(s.name, s.kind, s.line, s.signature) for s in record.symbols] == [
        ("main", "function", 7, signature)
    ]
    assert record.signature_summary == (
        '# Signatures from src/view.tsx\n# module_name: src/view\n# package: src\n\n'
        '## Imports\n- "src/other"\n- "src/base"\n\n## Entrypoints\n- main\n\n## Functions\n- ' + signature
    )


@pytest.mark.parametrize("committed", [False, True])
def test_merkle_tree_matches_semantic_loader_without_analysis(tmp_path, monkeypatch, committed):
    monkeypatch.setattr(module_grouping, "_MAX_FILE_TOKENS", 50)
    sources = {
        "root.py": "print('hello')\n",
        "pkg/main.py": "\ufeff# 名称\r\npass\r",
        "pkg/nested/lib.ts": "export const key = 1;",
        "pkg/limit.py": "#" + "界" * 202,
        "pkg/oversized.py": "#" + "界" * 203,
        "pkg/extra.py": "x = 5\n",
        "pkg/tests/example.py": "assert True",
        "pkg/check.spec.ts": "describe()",
        "pkg/dist/lib.js": "generated()",
        "pkg/app.min.js": "generated()",
    }
    for name, text in sources.items():
        atomic_write_text(tmp_path / name, text, newline="")
    allowed = set(sources) - {"pkg/extra.py"}
    with committed_inputs(tmp_path, allowed) if committed else nullcontext():
        expected = _merkle.build_tree({
            module: {
                f.rel_path: _merkle.compute_content_hash(f.content)
                for f in module_grouping.load_module_files(scanner.resolve_module_path(tmp_path, module), tmp_path)
                if f.category != "test"
            }
            for module in scanner.detect_modules(tmp_path)
        })
        monkeypatch.setattr(module_grouping, "analyze_source_file", lambda *a, **kw: pytest.fail("parsed source"))
        actual = _merkle.build_workspace_tree(tmp_path)
    assert _serialized(actual.to_dict()) == _serialized(expected.to_dict())
    paths = {path for node in actual.modules.values() for path in node.files}
    assert paths == {"root.py", "pkg/main.py", "pkg/nested/lib.ts", "pkg/limit.py"} | (
        set() if committed else {"pkg/extra.py"}
    )
