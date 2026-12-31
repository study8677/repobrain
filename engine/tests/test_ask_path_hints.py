"""Ask keeps the exact path for scoring and the surrounding prose for text search."""

from pathlib import Path

import pytest
from repobrain_engine.hub import ask_context
from repobrain_engine.hub.living_knowledge import record_pitfall


def _source(workspace: Path, name: str) -> None:
    path = workspace / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("value = 1\n", encoding="utf-8")


@pytest.mark.parametrize(("question", "expected"), [
    ("src/说明.py:42", "src/说明.py"),
    ("Inspect ./src/说明.py:42-55.", "src/说明.py"),
    ("src/说明.py#L42", "src/说明.py"),
    ("src/说明.py#L42-55", "src/说明.py"),
    ("src/说明.py#L42-L55", "src/说明.py"),
    ("src/हिंदी.py", "src/हिंदी.py"),
    ("src/फाइल.py:8", "src/फाइल.py"),
    ("src/cafe\u0301.py", "src/cafe\u0301.py"),
    ("文档/接口/説明.md", "文档/接口/説明.md"),
    ("src/📁/说明.py", "src/📁/说明.py"),
    ("请看src/core.py怎么用？", "src/core.py"),
    ("请看scripts/check_repo_contract.py", "scripts/check_repo_contract.py"),
    ("请看src/说明.py:42", "src/说明.py"),
    ("请看backend/routes.py", "backend/routes.py"),
    ("分析custom-42_foo/हिंदी.py的实现", "custom-42_foo/हिंदी.py"),
    ("请看看src/说明.py:42", "src/说明.py"),
    ("src/core.py的实现", "src/core.py"),
    ("src/説明.pyの役割は？", "src/説明.py"),
    ("请看./src/说明.py#L2-L3的实现", "src/说明.py"),
    (r"请看.\src\说明.py#L2-L3的实现", "src/说明.py"),
    (r"src\हिंदी.py:2-3", "src/हिंदी.py"),
])
def test_question_preserves_exact_spelling(tmp_path: Path, question: str, expected: str) -> None:
    _source(tmp_path, expected)
    assert ask_context._extract_question_paths(question, workspace=tmp_path) == [expected]
    assert ask_context._extract_question_paths(question) == [expected]


@pytest.mark.parametrize(("question", "expected"), [
    ("中文src/core.py", "中文src/core.py"),
    ("中文src/core.py的实现", "中文src/core.py"),
    ("请看src/core.py版本", "src/core.py版本"),
    ("请看src/core.py", "请看src/core.py"),
    ("请看中文src/core.py的实现", "中文src/core.py"),
])
def test_existing_mixed_script_names_take_priority(tmp_path: Path, question, expected) -> None:
    _source(tmp_path, "src/core.py")
    _source(tmp_path, expected)
    assert ask_context._extract_question_paths(question, workspace=tmp_path) == [expected]


def test_chinese_prose_touching_chinese_root_uses_longest_workspace_name(tmp_path: Path) -> None:
    _source(tmp_path, "文档/说明.py")
    _source(tmp_path, "档/说明.py")
    _source(tmp_path, "工具/检查.py")
    question = "请看文档/说明.py:42，分析工具/检查.py怎么用？"
    assert ask_context._extract_question_paths(question, tmp_path) == [
        "文档/说明.py", "工具/检查.py",
    ]


def test_query_retains_prose_but_removes_generic_roots_and_line_numbers(tmp_path: Path) -> None:
    _source(tmp_path, "src/说明.py")
    question = "请看src/说明.py:42，src/说明.py的实现和 Parser parser"
    assert ask_context._extract_question_paths(question, tmp_path) == ["src/说明.py"]
    assert ask_context._sanitize_query_paths(question, tmp_path) == "请看说明，说明的实现和 Parser parser"
    assert ask_context._extract_question_symbols(question) == ["Parser"]


def test_intentional_directories_and_unavailable_paths() -> None:
    question = "src/ ./文档/ src/未创建.py, src/未创建.py#L5"
    assert ask_context._extract_question_paths(question) == ["src", "文档", "src/未创建.py"]
    assert ask_context._sanitize_query_paths("src/") == ""
    assert ask_context._extract_question_paths(
        "https://host/说明.py ../src/file.py /etc/passwd src/../other.py src/.. ./"
    ) == []
    assert ask_context._extract_question_paths(
        r"C:\work\src\file.py \\host\share\file.py src\..\file.py src//file.py src\\file.py"
    ) == []


def test_windows_paths_and_posix_paths_are_the_same_hint(tmp_path: Path) -> None:
    question = r"请看src\说明.py:45 和 src/说明.py#L20"
    assert ask_context._question_path_hints(question, tmp_path) == (
        ["src/说明.py"], "请看说明 和 说明",
    )
    assert ask_context._extract_question_symbols(question) == []


def test_ambiguous_path_probed_once_even_when_repeated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _source(tmp_path, "src/说明.py")
    probes = []
    original = Path.resolve

    def resolve(path, *, strict=False):
        if strict and path.is_relative_to(tmp_path):
            probes.append(path)
        return original(path, strict=strict)

    monkeypatch.setattr(Path, "resolve", resolve)
    paths, query = ask_context._question_path_hints(
        "请看src/说明.py:42 请看src/说明.py#L7 src/说明.py", tmp_path,
    )
    assert paths == ["src/说明.py"]
    assert query == "请看说明 请看说明 说明"
    assert probes == [tmp_path / "请看src/说明.py"]


@pytest.mark.parametrize("error", [PermissionError, OSError, RuntimeError])
def test_hint_probe_errors_do_not_break_questions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error,
) -> None:
    def unavailable(*args, **kwargs):
        raise error("cannot resolve")

    monkeypatch.setattr(Path, "resolve", unavailable)
    assert ask_context._question_path_hints("请看src/说明.py:42", tmp_path) == (
        ["src/说明.py"], "请看说明",
    )


def test_unicode_path_scores_exact_file_without_sibling_bonus(tmp_path: Path) -> None:
    for name, key in (("src/说明.py", "requested"), ("src/other.py", "sibling")):
        _source(tmp_path, name)
        record_pitfall(
            tmp_path,
            title=f"Rule for {key}",
            symptom=f"Incorrect {key} output",
            prevention_rule=f"Check {key} input",
            scope=[name],
            anchors=[{"file": name, "line": 1}],
            pitfall_id=key,
        )

    result, _ = ask_context._query_living_knowledge_for_ask(tmp_path, "请看src/说明.py:42")
    assert result["paths"] == ["src/说明.py"]
    assert result["query"] == "请看说明"
    assert [item["id"] for item in result["pitfalls"]] == ["requested"]
    hit = result["pitfalls"][0]
    assert "path:src/说明.py" in hit["match_reasons"]
    assert hit["score"] >= 40
