"""Regression tests for Ask path-hint extraction and exact path matching."""

from __future__ import annotations

from pathlib import Path

from repobrain_engine.hub import ask_context
from repobrain_engine.hub.living_knowledge import record_pitfall


def _write(root: Path, relative: str, content: str = "def run():\n    return 1\n") -> None:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def test_extract_question_paths_preserves_unicode_names_and_line_suffixes() -> None:
    assert ask_context._extract_question_paths("inspect src/说明.py:42") == ["src/说明.py"]
    assert ask_context._extract_question_paths("请看src/core.py") == ["src/core.py"]
    assert ask_context._extract_question_paths("目录/src/core.py") == ["目录/src/core.py"]
    assert ask_context._extract_question_paths("inspect src/目录/说明.py#L42-L45") == [
        "src/目录/说明.py"
    ]
    assert ask_context._extract_question_paths("inspect ./src/core.py:10-12") == ["src/core.py"]
    assert ask_context._extract_question_paths("inspect src/") == ["src"]


def test_unicode_file_hint_matches_only_the_requested_file(tmp_path: Path) -> None:
    _write(tmp_path, "src/说明.py")
    _write(tmp_path, "src/其他.py")

    record_pitfall(
        tmp_path,
        title="Target file guidance",
        symptom="The requested file needs review.",
        prevention_rule="Keep the target file behavior stable.",
        scope=["src/说明.py"],
        anchors=[{"file": "src/说明.py", "line": 1, "end_line": 2}],
        pitfall_id="pitfall-unicode-target",
    )
    record_pitfall(
        tmp_path,
        title="Sibling file guidance",
        symptom="A different file needs review.",
        prevention_rule="Keep the sibling file behavior stable.",
        scope=["src/其他.py"],
        anchors=[{"file": "src/其他.py", "line": 1, "end_line": 2}],
        pitfall_id="pitfall-unicode-sibling",
    )

    result, _ = ask_context._query_living_knowledge_for_ask(
        tmp_path,
        "inspect src/说明.py:42",
    )

    assert result["paths"] == ["src/说明.py"]
    assert [record["id"] for record in result["pitfalls"]] == ["pitfall-unicode-target"]
    assert "path:src/说明.py" in result["pitfalls"][0]["match_reasons"]


def test_existing_unicode_prefix_is_not_rewritten_to_common_root(tmp_path: Path) -> None:
    _write(tmp_path, "中文src/core.py")

    assert ask_context._extract_question_paths(
        "inspect 中文src/core.py", workspace=tmp_path
    ) == ["中文src/core.py"]


def test_decomposed_unicode_filename_is_preserved(tmp_path: Path) -> None:
    relative = "src/cafe\u0301.py"
    _write(tmp_path, relative)

    assert ask_context._extract_question_paths(
        f"inspect {relative}", workspace=tmp_path
    ) == [relative]


def test_chinese_prose_keeps_exact_ascii_path_match(tmp_path: Path) -> None:
    _write(tmp_path, "src/core.py")
    _write(tmp_path, "src/other.py")

    record_pitfall(
        tmp_path,
        title="Core guidance",
        symptom="The requested module needs review.",
        prevention_rule="Keep the core module behavior stable.",
        scope=["src/core.py"],
        anchors=[{"file": "src/core.py", "line": 1, "end_line": 2}],
        pitfall_id="pitfall-ascii-core",
    )
    record_pitfall(
        tmp_path,
        title="Other guidance",
        symptom="A different module needs review.",
        prevention_rule="Keep the other module behavior stable.",
        scope=["src/other.py"],
        anchors=[{"file": "src/other.py", "line": 1, "end_line": 2}],
        pitfall_id="pitfall-ascii-other",
    )

    result, _ = ask_context._query_living_knowledge_for_ask(
        tmp_path,
        "请看src/core.py",
    )

    assert result["paths"] == ["src/core.py"]
    assert [record["id"] for record in result["pitfalls"]] == ["pitfall-ascii-core"]
