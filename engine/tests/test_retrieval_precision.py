"""Regression checks for accidental broad matches in local Q&A."""

import pytest

from repobrain_engine.hub import ask_retrieval, scanner
from repobrain_engine.hub.storage import atomic_write_text


def test_without_an_identifier_retrieval_never_lists_arbitrary_definitions(tmp_path):
    atomic_write_text(tmp_path / "app.py", "def unrelated(): return 1\n")
    atomic_write_text(tmp_path / "func.sh", "unrelated_sh() { true; }\n")
    assert ask_retrieval._find_function_defs(tmp_path, []) == []
    assert ask_retrieval._find_shell_function_defs(tmp_path, []) == []
    for question in ("这里有哪些函数？", "谁调用了付款处理函数？"):
        assert ask_retrieval._build_retrieval_semantic_answer(tmp_path, question) is None


def test_mixed_chinese_and_code_matches_only_the_requested_function(tmp_path):
    atomic_write_text(
        tmp_path / "app.py",
        "def unrelated(): return 1\n" * 4 + "async def create_order(): return 2\n",
    )
    atomic_write_text(tmp_path / "func.sh", "other() { true; }\nsync_order() { true; }\n")
    answer = ask_retrieval._build_retrieval_semantic_answer(tmp_path, "谁调用了create_order函数？")
    assert "app.py:5" in answer
    assert "unrelated" not in answer
    assert "相关调用" not in answer
    shell = ask_retrieval._build_retrieval_semantic_answer(tmp_path, "sync_order是哪个函数？")
    assert "func.sh:2" in shell
    assert "other" not in shell


@pytest.mark.parametrize("collect", [scanner._extract_git_summary, scanner.extract_git_insights])
def test_shortlog_never_reads_from_open_mcp_stdin(tmp_path, monkeypatch, collect):
    from subprocess import CompletedProcess

    calls = []

    def run_git(args, *, cwd):
        calls.append(args)
        return CompletedProcess(args, 0, stdout="", stderr="")

    monkeypatch.setattr(scanner, "run_git", run_git)
    collect(tmp_path)
    assert [a for a in calls if a[0] == "shortlog"] == [
        ["shortlog", "-sn", "--since=3 months ago", "HEAD"]
    ]


def test_same_name_candidates_do_not_short_circuit_answer(tmp_path):
    for repo in ("web", "other"):
        atomic_write_text(tmp_path / repo / "main.py", "def refund_order(): pass\n")
    assert ask_retrieval._build_retrieval_semantic_answer(tmp_path, "refund_order") is None


@pytest.mark.parametrize(
    ("source", "end"),
    [
        ("sync_order() {\n  true\n}\n", 4),
        ("sync_order()\n{\n  true\n}\n", 5),
        ("function sync_order {\n  true\n}\n", 4),
        ("function sync_order\n# Sends one order.\n{\n  true\n}\n", 6),
        ("function sync_order() { true; }\n", 2),
    ],
    ids=["same-line", "next-line", "keyword", "keyword-next-line", "one-line"],
)
def test_shell_functions_are_found_in_each_common_form(tmp_path, source, end):
    atomic_write_text(tmp_path / "func.sh", f"#!/bin/bash\n{source}sync_order now\n")
    (found,) = ask_retrieval._find_shell_function_defs(tmp_path, ["sync_order"])
    assert (found["start"], found["end"]) == (2, end)
    assert ask_retrieval._find_shell_call_sites(tmp_path, "sync_order") == [f"func.sh:{end + 1}: sync_order now"]


@pytest.mark.parametrize("shebang", ["#!/bin/bash", "#!/bin/sh", "#!/usr/bin/env bash", "#!/usr/bin/env -S bash -e"])
def test_shell_scripts_without_an_extension_are_searched(tmp_path, shebang):
    atomic_write_text(tmp_path / "deploy", f"{shebang}\nsync_order() {{ true; }}\n")
    atomic_write_text(tmp_path / "other", "#!/usr/bin/env python3\nsync_order() { true; }\n")
    assert [m["file"] for m in ask_retrieval._find_shell_function_defs(tmp_path, ["sync_order"])] == ["deploy"]


def test_calls_are_not_reported_as_shell_functions(tmp_path):
    atomic_write_text(tmp_path / "func.sh", "sync_order\nfunction_name=sync_order\necho sync_order() text\n")
    assert ask_retrieval._find_shell_function_defs(tmp_path, ["sync_order", "function_name"]) == []


@pytest.mark.parametrize(
    "line",
    [
        "function publish { sync_order now; }",
        "publish() { sync_order now; }",
        "sync_order() { sync_order now; }",
    ],
    ids=["keyword", "parentheses", "recursive"],
)
def test_shell_calls_in_a_one_line_body_are_found(tmp_path, line):
    atomic_write_text(tmp_path / "func.sh", f"#!/bin/bash\n{line}\n")
    assert ask_retrieval._find_shell_call_sites(tmp_path, "sync_order") == [f"func.sh:2: {line}"]


@pytest.mark.parametrize(
    "source",
    ["sync_order() { true; }\n", "sync_order()\n{\n  true\n}\n", "publish() # not sync_order\n{\n  true\n}\n"],
    ids=["one-line", "next-line", "comment"],
)
def test_shell_definition_headers_are_not_calls(tmp_path, source):
    atomic_write_text(tmp_path / "func.sh", f"#!/bin/bash\n{source}")
    assert ask_retrieval._find_shell_call_sites(tmp_path, "sync_order") == []
