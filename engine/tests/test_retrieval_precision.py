"""Regression checks for accidental broad matches in local Q&A."""

import pytest
from repobrain_engine.hub import ask_call_sites, ask_retrieval, scanner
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
        ("function sync_order () # Order handler\n\n  # Start\n  { true; }\n", 5),
    ],
    ids=["same-line", "next-line", "keyword", "keyword-next-line", "one-line", "keyword-blank-lines"],
)
def test_shell_functions_are_found_in_each_common_form(tmp_path, source, end):
    atomic_write_text(tmp_path / "func.sh", f"#!/bin/bash\n{source}sync_order now\n")
    (found,) = ask_retrieval._find_shell_function_defs(tmp_path, ["sync_order"])
    assert (found["start"], found["end"]) == (2, end)
    assert ask_retrieval._find_shell_call_sites(tmp_path, "sync_order") == [f"func.sh:{end + 1}: sync_order now"]


@pytest.mark.parametrize(
    "shebang",
    [
        "#!/bin/bash", "#!/bin/sh", "#!/usr/bin/env bash", "#!/usr/bin/env -S bash -e",
        "#!/bin/dash -e", "#! /usr/local/bin/ksh", "#!/usr/bin/env\t-S\tzsh -f",
    ],
)
def test_shell_scripts_without_an_extension_are_searched(tmp_path, shebang):
    atomic_write_text(tmp_path / "deploy", f"{shebang}\nsync_order() {{ true; }}\n")
    atomic_write_text(tmp_path / "other", "#!/usr/bin/env python3\nsync_order() { true; }\n")
    assert [m["file"] for m in ask_retrieval._find_shell_function_defs(tmp_path, ["sync_order"])] == ["deploy"]


@pytest.mark.parametrize(
    "shebang",
    [
        "#!/bin/bash-custom", "#!/usr/local/bin/bash.stub", "#!/usr/bin/env bash2",
        "#!/usr/bin/env -S zsh-debug", "#!/usr/bin/env\nbash", "#!/usr/bin/env -S\nsh",
        "#!/usr/bin/python3 bash", "#!/bin/fish", "\n#!/bin/bash",
    ],
)
def test_only_exact_shell_interpreters_on_the_first_line_are_searched(tmp_path, shebang):
    atomic_write_text(tmp_path / "deploy", f"{shebang}\nsync_order() {{ true; }}\nsync_order\n")
    assert ask_retrieval._iter_shell_files(tmp_path) == []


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


@pytest.mark.parametrize(
    "line",
    [
        "publish() { :; } # sync_order",
        'sync_order() { echo "sync_order"; }',
        "publish() { x=sync_order; }",
        "sync_order=disabled",
        "export task=sync_order",
        "echo sync_order",
        "sync_order-helper now",
    ],
)
def test_shell_references_outside_command_position_are_not_calls(tmp_path, line):
    atomic_write_text(tmp_path / "func.sh", line + "\n")
    assert ask_retrieval._find_shell_call_sites(tmp_path, "sync_order") == []


def test_shell_calls_in_multiline_bodies_and_command_lists(tmp_path):
    atomic_write_text(
        tmp_path / "func.sh",
        "function sync_order\n# sync_order\n  { sync_order again; }\n"
        "task=sync_order; MODE=now sync_order # run it\n"
        "if sync_order; then :; fi\n"
        "ready && sync_order | tee log\n",
    )
    assert ask_retrieval._find_shell_call_sites(tmp_path, "sync_order") == [
        "func.sh:3: { sync_order again; }",
        "func.sh:4: task=sync_order; MODE=now sync_order # run it",
        "func.sh:5: if sync_order; then :; fi",
        "func.sh:6: ready && sync_order | tee log",
    ]


def test_shell_ranges_and_calls_ignore_quoted_braces_comments_and_heredocs(tmp_path):
    body = (
        "function sync_order { # }\n"
        '  echo "}"\n'
        "  cat <<'EXAMPLE'\n"
        "}\n"
        "sync_order\n"
        "fake_order() { true; }\n"
        "EXAMPLE\n"
        "  echo '{'\n"
        "}"
    )
    atomic_write_text(tmp_path / "deploy", f"#!/bin/sh\n{body}\nsync_order now\n")
    (found,) = ask_retrieval._find_shell_function_defs(tmp_path, ["sync_order", "fake_order"])
    assert (found["start"], found["end"], found["snippet"]) == (2, 10, body)
    assert ask_retrieval._find_shell_call_sites(tmp_path, "sync_order") == ["deploy:11: sync_order now"]


def test_shell_answer_uses_original_extensionless_source_and_defers_on_ambiguity(tmp_path):
    body = 'function sync_order\n{\n  echo "syncing" # status\n}'
    atomic_write_text(tmp_path / "deploy", f"#!/usr/bin/env -S bash -e\n{body}\nsync_order now\n")
    answer = ask_retrieval._build_retrieval_semantic_answer(tmp_path, "Who calls sync_order?")
    assert "deploy:2" in answer and body in answer
    assert "deploy:6: sync_order now" in answer

    atomic_write_text(tmp_path / "other.sh", "sync_order() { true; }\n")
    assert ask_retrieval._build_retrieval_semantic_answer(tmp_path, "Who calls sync_order?") is None


def test_shell_discovery_skips_oversized_and_binary_sources(tmp_path, monkeypatch):
    monkeypatch.setattr(ask_call_sites, "_MAX_SHELL_FILE_BYTES", 64)
    source = "#!/bin/sh\nsync_order() { true; }\nsync_order\n"
    atomic_write_text(tmp_path / "large.sh", source + "#" * 64)
    atomic_write_text(tmp_path / "large", source + "#" * 64)
    atomic_write_text(tmp_path / "binary", source + "\0")
    assert ask_retrieval._iter_shell_files(tmp_path) == []


def test_shell_discovery_skips_linked_files_and_directories(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    script = tmp_path / "outside" / "func.sh"
    atomic_write_text(script, "#!/bin/sh\nsync_order() { true; }\nsync_order\n")
    try:
        (workspace / "func.sh").symlink_to(script)
        (workspace / "deploy").symlink_to(script)
        (workspace / "scripts").symlink_to(script.parent, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"Cannot create symlinks on this platform: {exc}")
    assert ask_retrieval._iter_shell_files(workspace) == []
