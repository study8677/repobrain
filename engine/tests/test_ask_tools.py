"""Tests for hub.ask_tools — code exploration tools for the ask swarm."""
import os
import shutil
import subprocess
from pathlib import Path
from statistics import median
from timeit import repeat

import pytest
from repobrain_engine.hub import ask_tools
from repobrain_engine.hub._utils import run_git
from repobrain_engine.hub.ask_tools import (
    _search_with_git_grep,
    create_ask_tools,
    create_git_tools,
)
from repobrain_engine.hub.retrieval_graph import record_retrieval_graph


def _make_tools(tmp_path: Path) -> dict:
    """Helper to create tools bound to a temp workspace."""
    return create_ask_tools(tmp_path)


# ---------------------------------------------------------------------------
# search_code
# ---------------------------------------------------------------------------


def test_search_code_finds_pattern(tmp_path: Path) -> None:
    (tmp_path / "app.py").write_text("def login(user, pw):\n    return True\n")
    tools = _make_tools(tmp_path)
    result = tools["search_code"]("login")
    assert "app.py" in result
    assert "login" in result


def test_search_code_no_results(tmp_path: Path) -> None:
    (tmp_path / "app.py").write_text("def hello(): pass\n")
    tools = _make_tools(tmp_path)
    result = tools["search_code"]("nonexistent_xyz")
    assert "No results" in result


def test_search_code_with_file_pattern(tmp_path: Path) -> None:
    (tmp_path / "app.py").write_text("login = True\n")
    (tmp_path / "app.js").write_text("const login = true;\n")
    tools = _make_tools(tmp_path)
    result = tools["search_code"]("login", file_pattern="*.py")
    assert "app.py" in result
    assert "app.js" not in result


@pytest.fixture(params=["rg", "git", "python"])
def search_paths(request, monkeypatch: pytest.MonkeyPatch):
    """Call native backends directly so an accidental fallback fails the test."""
    backend = request.param
    if backend != "python" and not shutil.which(backend):
        pytest.skip(f"{backend} unavailable")

    def search(root: Path, glob: str) -> set[str]:
        if backend == "python":
            monkeypatch.setattr(ask_tools, "_search_with_rg", lambda *_: None)
            monkeypatch.setattr(ask_tools, "_search_with_git_grep", lambda *_: None)
            result = _make_tools(root)["search_code"]("needle", glob)
            assert not result.startswith("Error")
            lines = result.splitlines()[1:]
        else:
            run = ask_tools._search_with_rg if backend == "rg" else _search_with_git_grep
            lines = run(root, "needle", glob)
            assert lines is not None
        return {line.partition(":")[0] for line in lines}

    return search


@pytest.mark.parametrize(("glob", "expected"), [
    ("*.ts", {"root.ts", "src/a.ts", "src/ui/c.ts", "lib/src/d.ts"}),
    ("**/*.ts", {"root.ts", "src/a.ts", "src/ui/c.ts", "lib/src/d.ts"}),
    ("src/*.ts", {"src/a.ts"}),
    ("./src/*.ts", {"src/a.ts"}),
    ("/a.ts", set()),
    ("src/**", {"src/a.ts", "src/ui/b.tsx", "src/ui/c.ts", "src/说明.py"}),
    ("src/**/*.{ts,tsx}", {"src/a.ts", "src/ui/b.tsx", "src/ui/c.ts"}),
    (r"src\**\*.{ts,tsx}", {"src/a.ts", "src/ui/b.tsx", "src/ui/c.ts"}),
    (r".\src\*.ts", {"src/a.ts"}),
    ("*.{py,tsx}", {"src/说明.py", "src/ui/b.tsx"}),
    ("{src,lib/src}/?.ts", {"src/a.ts", "lib/src/d.ts"}),
    ("src/*.[!p]*", {"src/a.ts"}),
    ("**/[a-c].ts", {"src/a.ts", "src/ui/c.ts"}),
    ("src/??.py", {"src/说明.py"}),
    ("src/a**c.ts", set()),
    ("*.[z-a]", set()),
])
def test_search_file_pattern_parity(tmp_path: Path, search_paths, glob, expected) -> None:
    for name in (
        "root.ts", "src/a.ts", "src/ui/b.tsx", "src/ui/c.ts", "lib/src/d.ts",
        "src/说明.py", "src/node_modules/d.ts", "build/ignored.ts", "foo.egg-info/x.ts",
    ):
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("needle\n", encoding="utf-8")
    assert search_paths(tmp_path, glob) == expected


def test_search_filters_before_result_limit(tmp_path: Path, search_paths) -> None:
    (tmp_path / "a.txt").write_text("needle\n" * 60, encoding="utf-8")
    (tmp_path / "z.py").write_text("needle\n", encoding="utf-8")
    assert search_paths(tmp_path, "*.{py,ts}") == {"z.py"}


@pytest.mark.skipif(os.name == "nt", reason="Windows filenames cannot contain double quotes")
def test_search_delimits_filename_before_filtering(tmp_path: Path, search_paths) -> None:
    filename = 'source"v2.py'
    (tmp_path / filename).write_bytes(b"needle:1: text\r\n")
    assert search_paths(tmp_path, "*.{ts,py}") == {filename}


@pytest.mark.parametrize("count", [12, 24])
def test_search_glob_repeated_wildcards_are_bounded(count: int) -> None:
    name = "a" * (2 * count) + ".py"
    for glob in ("*a" * count + "z.py", "{a,*}" * count + "z.py"):
        matches = ask_tools._compile_file_pattern(glob)
        assert matches(name.replace(".py", "z.py"))
        assert not matches(name)
        assert median(repeat(lambda matches=matches: matches(name), number=1, repeat=5)) < 0.005
    recursive = ask_tools._compile_file_pattern("**/a/" * count + "z.py")
    assert not recursive("a/" * (2 * count) + "x.py")


def test_search_cannot_read_escaping_symlinks(tmp_path: Path, search_paths) -> None:
    root = tmp_path / "work"
    root.mkdir()
    outside = tmp_path / "work-other"
    outside.mkdir()
    (outside / "secret.py").write_text("needle\n", encoding="utf-8")
    (root / "visible.py").write_text("needle\n", encoding="utf-8")
    try:
        (root / "escape.py").symlink_to(outside / "secret.py")
        (root / "linked").symlink_to(outside, target_is_directory=True)
        (root / "loop.py").symlink_to("loop.py")
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"symlinks unavailable: {exc}")
    for glob in ("*", "*.py", "**/*.{py,js}"):
        assert search_paths(root, glob) == {"visible.py"}
    assert search_paths(root, "linked/*.py") == set()


def test_search_code_skips_node_modules(tmp_path: Path) -> None:
    nm = tmp_path / "node_modules" / "pkg"
    nm.mkdir(parents=True)
    (nm / "index.js").write_text("const secret = true;\n")
    (tmp_path / "main.js").write_text("const public = true;\n")
    tools = _make_tools(tmp_path)
    result = tools["search_code"]("secret")
    assert "No results" in result


def test_search_code_empty_query(tmp_path: Path) -> None:
    tools = _make_tools(tmp_path)
    result = tools["search_code"]("")
    assert "Error" in result


@pytest.mark.skipif(shutil.which("git") is None, reason="git is required")
def test_search_with_git_grep_leading_dash_queries(tmp_path: Path) -> None:
    (tmp_path / "sample.py").write_text(
        'foo = 1\nflag = "--verbose"\nmarker = "--"\n',
        encoding="utf-8",
    )

    # "-efoo" must not be parsed as `-e foo` (false positive on "foo = 1").
    assert _search_with_git_grep(tmp_path, "-efoo", "*") == []
    # "-e" must not consume "--" as its pattern (false positive on "--").
    assert _search_with_git_grep(tmp_path, "-e", "*") == []
    # "--verbose" must be searched as a pattern, not rejected as an unknown CLI flag.
    verbose_matches = _search_with_git_grep(tmp_path, "--verbose", "*")
    assert verbose_matches is not None
    assert len(verbose_matches) == 1
    assert "sample.py:2:" in verbose_matches[0]
    assert "--verbose" in verbose_matches[0]
    # ERE mode (-E) with leading dash must also be guarded by -e.
    ere_matches = _search_with_git_grep(tmp_path, "--verbose|missing_token", "*")
    assert ere_matches is not None
    assert len(ere_matches) == 1
    assert "sample.py:2:" in ere_matches[0]


@pytest.mark.skipif(shutil.which("git") is None, reason="git is required")
def test_git_backed_tools_keep_non_ascii_paths(tmp_path: Path, monkeypatch) -> None:
    from repobrain_engine.hub.scanner import extract_git_insights

    _git(tmp_path, "init")
    _git(tmp_path, "config", "user.email", "test@example.com")
    _git(tmp_path, "config", "user.name", "Test User")
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "说明.md").write_text("needle\n", encoding="utf-8")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-m", "add guide")
    monkeypatch.setattr(ask_tools, "_search_with_rg", lambda *args, **kwargs: None)

    assert "\ndocs/说明.md:1:" in _make_tools(tmp_path)["search_code"]("needle")
    assert "+++ b/docs/说明.md" in create_git_tools(tmp_path)["git_diff"]("HEAD")
    assert "- docs/说明.md" in extract_git_insights(tmp_path)


@pytest.mark.skipif(shutil.which("git") is None, reason="git is required")
def test_search_code_leading_dash_queries_via_git_grep_fallback(
    tmp_path: Path, monkeypatch
) -> None:
    (tmp_path / "sample.py").write_text(
        'foo = 1\nflag = "--verbose"\nmarker = "--"\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(ask_tools, "_search_with_rg", lambda *args, **kwargs: None)

    tools = _make_tools(tmp_path)
    assert "No results" in tools["search_code"]("-efoo")
    assert "No results" in tools["search_code"]("-e")
    verbose_result = tools["search_code"]("--verbose")
    assert "sample.py" in verbose_result
    assert "--verbose" in verbose_result


# ---------------------------------------------------------------------------
# read_file
# ---------------------------------------------------------------------------


def test_read_file_basic(tmp_path: Path) -> None:
    content = "\n".join(f"line {i}" for i in range(1, 21))
    (tmp_path / "demo.py").write_text(content)
    tools = _make_tools(tmp_path)
    result = tools["read_file"]("demo.py")
    assert "line 1" in result
    assert "demo.py" in result


def test_read_file_line_range(tmp_path: Path) -> None:
    content = "\n".join(f"line {i}" for i in range(1, 51))
    (tmp_path / "demo.py").write_text(content)
    tools = _make_tools(tmp_path)
    result = tools["read_file"]("demo.py", start_line=10, end_line=15)
    assert "line 10" in result
    assert "line 15" in result
    # Should NOT contain lines outside range in the numbered output
    assert "    1  line 1" not in result


def test_read_file_range_ending_past_eof_returns_available_lines(tmp_path: Path) -> None:
    (tmp_path / "demo.py").write_text("one\ntwo\nthree\n")
    tools = _make_tools(tmp_path)
    result = tools["read_file"]("demo.py", start_line=2, end_line=600)
    assert result == (
        "--- demo.py (lines 2-3 of 3) ---\n"
        "    2  two\n"
        "    3  three"
    )


def test_read_file_start_past_eof_reports_line_count(tmp_path: Path) -> None:
    (tmp_path / "main.py").write_text("print('hi')\n")
    tools = _make_tools(tmp_path)
    result = tools["read_file"]("main.py", 500, 600)
    assert result == (
        "Error: start_line 500 is past the end of 'main.py', which has 1 line(s)."
    )


def test_read_file_reversed_range(tmp_path: Path) -> None:
    (tmp_path / "demo.py").write_text("one\ntwo\nthree\n")
    tools = _make_tools(tmp_path)
    result = tools["read_file"]("demo.py", start_line=3, end_line=2)
    assert result == (
        "Error: invalid line range for 'demo.py': end_line (2) is before "
        "start_line (3)."
    )


def test_read_file_empty_file(tmp_path: Path) -> None:
    (tmp_path / "empty.py").write_text("")
    tools = _make_tools(tmp_path)
    assert tools["read_file"]("empty.py") == "File 'empty.py' is empty (0 lines)."
    assert (
        tools["read_file"]("empty.py", 500, 600)
        == "File 'empty.py' is empty (0 lines)."
    )


def test_read_file_rejects_traversal(tmp_path: Path) -> None:
    tools = _make_tools(tmp_path)
    result = tools["read_file"]("../../etc/passwd")
    assert "Error" in result
    assert "outside" in result


def test_read_file_missing(tmp_path: Path) -> None:
    tools = _make_tools(tmp_path)
    result = tools["read_file"]("nonexistent.py")
    assert "Error" in result


# ---------------------------------------------------------------------------
# list_directory
# ---------------------------------------------------------------------------


def test_list_directory_basic(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "README.md").write_text("# Hi")
    (tmp_path / "app.py").write_text("x = 1")
    tools = _make_tools(tmp_path)
    result = tools["list_directory"](".")
    assert "src/" in result
    assert "README.md" in result
    assert "app.py" in result


def test_list_directory_skips_pycache(tmp_path: Path) -> None:
    (tmp_path / "__pycache__").mkdir()
    (tmp_path / "main.py").write_text("x = 1")
    tools = _make_tools(tmp_path)
    result = tools["list_directory"](".")
    assert "__pycache__" not in result
    assert "main.py" in result


def test_list_directory_lists_entries_beside_a_broken_symlink(tmp_path: Path) -> None:
    (tmp_path / "app.py").write_text("x = 1", encoding="utf-8")
    try:
        (tmp_path / "current").symlink_to(tmp_path / "missing")
    except OSError as exc:
        pytest.skip(f"Cannot create symlinks here: {exc}")

    result = _make_tools(tmp_path)["list_directory"](".")

    assert not result.startswith("Error")
    assert "app.py  (5 bytes)" in result
    assert "current  (unavailable: " in result


def test_list_directory_rejects_traversal(tmp_path: Path) -> None:
    tools = _make_tools(tmp_path)
    result = tools["list_directory"]("../../")
    assert "Error" in result


# ---------------------------------------------------------------------------
# git_file_history
# ---------------------------------------------------------------------------


def test_git_file_history_no_git(tmp_path: Path) -> None:
    (tmp_path / "app.py").write_text("x = 1")
    tools = _make_tools(tmp_path)
    result = tools["git_file_history"]("app.py")
    assert "No git history" in result or "not available" in result.lower()


def test_git_file_history_with_repo(tmp_path: Path) -> None:
    subprocess.run(["git", "init"], cwd=str(tmp_path), capture_output=True, check=True)
    subprocess.run(
        ["git", "config", "user.email", "test@test.com"],
        cwd=str(tmp_path), capture_output=True, check=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Test"],
        cwd=str(tmp_path), capture_output=True, check=True,
    )
    (tmp_path / "app.py").write_text("v1")
    subprocess.run(["git", "add", "."], cwd=str(tmp_path), capture_output=True, check=True)
    subprocess.run(
        ["git", "commit", "-m", "initial version"],
        cwd=str(tmp_path), capture_output=True, check=True,
    )
    tools = _make_tools(tmp_path)
    result = tools["git_file_history"]("app.py")
    assert "initial version" in result


@pytest.mark.skipif(shutil.which("git") is None, reason="git is required")
@pytest.mark.parametrize("bad_limit", [0, -1, -50])
def test_git_file_history_clamps_non_positive_limit(tmp_path: Path, bad_limit: int) -> None:
    _init_git_repo_with_commits(tmp_path)
    tools = _make_tools(tmp_path)

    result = tools["git_file_history"]("app.py", limit=bad_limit)
    assert "Git history for app.py:" in result
    assert "second version" in result
    assert "initial version" not in result


def test_search_code_records_retrieval_graph_artifacts(tmp_path: Path, monkeypatch) -> None:
    """Tool calls should persist retrieval graph artifacts for later reuse.

    The default RB_RETRIEVAL_MODE is ``compact`` which only writes JSONL
    stores.  We test both compact (JSONL) and full (.json artifact) modes.
    """
    (tmp_path / "app.py").write_text("def login(user, pw):\n    return True\n")

    # Test compact mode (default): JSONL stores are created
    tools = _make_tools(tmp_path)
    result = tools["search_code"]("login")

    assert "app.py" in result

    graph_dir = tmp_path / ".repobrain" / "graph"
    assert (graph_dir / "nodes.jsonl").exists()
    assert (graph_dir / "edges.jsonl").exists()

    nodes_text = (graph_dir / "nodes.jsonl").read_text(encoding="utf-8")
    assert "search_code" in nodes_text

    # Test full mode: .json artifacts are also created
    monkeypatch.setenv("RB_RETRIEVAL_MODE", "full")
    tools_full = _make_tools(tmp_path)
    tools_full["search_code"]("login")

    retrieval_dir = tmp_path / ".repobrain" / "retrieval_graphs"
    assert list(retrieval_dir.glob("*.json"))


def test_retrieval_graph_redacts_common_secrets(tmp_path: Path, monkeypatch) -> None:
    """Retrieval graph artifacts should keep tool evidence without leaking keys."""
    monkeypatch.setenv("RB_RETRIEVAL_MODE", "full")
    secret_text = (
        "OPENAI_API_KEY=sk-test-123456789\n"
        "CUSTOM_TOKEN=custom-token-123\n"
        "Authorization: Bearer auth-token-123\n"
        "Bearer standalone-token-456\n"
        "GOOGLE_API_KEY=AIzaSyTestSecret123456789\n"
    )
    (tmp_path / ".env").write_text(secret_text, encoding="utf-8")

    tools = _make_tools(tmp_path)
    result = tools["read_file"](".env")
    assert "OPENAI_API_KEY" in result

    graph_dir = tmp_path / ".repobrain" / "graph"
    latest_text = (graph_dir / "latest_graph_context.md").read_text(encoding="utf-8")
    nodes_text = (graph_dir / "nodes.jsonl").read_text(encoding="utf-8")
    retrieval_text = "\n".join(
        path.read_text(encoding="utf-8")
        for path in (tmp_path / ".repobrain" / "retrieval_graphs").glob("*.json")
    )

    combined = latest_text + nodes_text + retrieval_text
    for raw_secret in (
        "sk-test-123456789",
        "custom-token-123",
        "auth-token-123",
        "standalone-token-456",
        "AIzaSyTestSecret123456789",
    ):
        assert raw_secret not in combined
    assert "OPENAI_API_KEY=<redacted>" in combined
    assert "CUSTOM_TOKEN=<redacted>" in combined
    assert "Authorization: <redacted>" in combined


def test_retrieval_graph_redacts_secret_input_fields(tmp_path: Path, monkeypatch) -> None:
    """Secret-looking JSON input keys should be redacted even if values are opaque."""
    monkeypatch.setenv("RB_RETRIEVAL_MODE", "full")

    record_retrieval_graph(
        tmp_path,
        "external_query",
        {"api_key": "opaque-value", "nested": {"password": "hunter2"}, "query": "safe"},
        "ok",
    )

    combined = "\n".join(
        [
            (tmp_path / ".repobrain" / "graph" / "latest_graph_context.md").read_text(
                encoding="utf-8"
            ),
            (tmp_path / ".repobrain" / "graph" / "nodes.jsonl").read_text(
                encoding="utf-8"
            ),
            *[
                path.read_text(encoding="utf-8")
                for path in (tmp_path / ".repobrain" / "retrieval_graphs").glob("*.json")
            ],
        ]
    )

    assert "opaque-value" not in combined
    assert "hunter2" not in combined
    assert '"api_key": "<redacted>"' in combined
    assert '"password": "<redacted>"' in combined
    assert '"query": "safe"' in combined


# ---------------------------------------------------------------------------
# git_diff
# ---------------------------------------------------------------------------


def _git(repo: Path, *args: str) -> str:
    """Run a git command in *repo* via run_git and return stripped stdout."""
    result = run_git(list(args), cwd=repo)
    assert result.returncode == 0, f"git {' '.join(args)} failed: {result.stderr}"
    return result.stdout.strip()


def _init_git_repo_with_commits(repo: Path) -> tuple[str, str]:
    """Create a git repo with a root commit and a child commit, returning both SHAs."""
    _git(repo, "init")
    _git(repo, "config", "user.email", "test@test.com")
    _git(repo, "config", "user.name", "Test")

    (repo / "app.py").write_text("v1\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial version")
    root_sha = _git(repo, "rev-parse", "HEAD")

    (repo / "app.py").write_text("v2\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "second version")
    child_sha = _git(repo, "rev-parse", "HEAD")

    return root_sha, child_sha


@pytest.mark.skipif(shutil.which("git") is None, reason="git is required")
def test_git_diff_root_commit(tmp_path: Path) -> None:
    root_sha, _ = _init_git_repo_with_commits(tmp_path)
    tools = create_git_tools(tmp_path)

    result = tools["git_diff"](root_sha[:7])
    assert f"Diff for {root_sha[:7]}:" in result
    assert "app.py" in result
    assert "+v1" in result
    assert "Error:" not in result


@pytest.mark.skipif(shutil.which("git") is None, reason="git is required")
def test_git_diff_child_commit(tmp_path: Path) -> None:
    _, child_sha = _init_git_repo_with_commits(tmp_path)
    tools = create_git_tools(tmp_path)

    result = tools["git_diff"](child_sha)
    assert f"Diff for {child_sha}:" in result
    assert "app.py" in result
    assert "-v1" in result
    assert "+v2" in result


@pytest.mark.skipif(shutil.which("git") is None, reason="git is required")
def test_git_diff_rejects_option_injection(tmp_path: Path) -> None:
    _init_git_repo_with_commits(tmp_path)
    tools = create_git_tools(tmp_path)
    injected_file = tmp_path / "pwned.txt"

    result = tools["git_diff"](f"--output={injected_file}")
    assert "Error:" in result
    assert not injected_file.exists()

    for bad_ref in ("", "   ", "-p", "--stat", "HEAD --stat"):
        bad_result = tools["git_diff"](bad_ref)
        assert "Error:" in bad_result


@pytest.mark.skipif(shutil.which("git") is None, reason="git is required")
def test_git_diff_merge_commit_preserves_first_parent_patch(tmp_path: Path) -> None:
    _init_git_repo_with_commits(tmp_path)
    default_branch = _git(tmp_path, "rev-parse", "--abbrev-ref", "HEAD")

    _git(tmp_path, "checkout", "-b", "feature-branch")
    (tmp_path / "feature.py").write_text("def greet():\n    return 'hi'\n", encoding="utf-8")
    _git(tmp_path, "add", "feature.py")
    _git(tmp_path, "commit", "-m", "add feature")

    _git(tmp_path, "checkout", default_branch)
    _git(tmp_path, "merge", "--no-ff", "feature-branch", "-m", "merge feature-branch")
    merge_sha = _git(tmp_path, "rev-parse", "HEAD")

    tools = create_git_tools(tmp_path)
    result = tools["git_diff"](merge_sha)
    assert f"Diff for {merge_sha}:" in result
    assert "feature.py" in result
    assert "+def greet():" in result
    assert "+    return 'hi'" in result
    assert "Error:" not in result

# ---------------------------------------------------------------------------
# search_by_type
# ---------------------------------------------------------------------------


def test_search_by_type_code_includes_c_and_cpp_headers(tmp_path: Path) -> None:
    for name in ("api.h", "types.HPP", "main.cpp", "shell.sh", "site.css", "notes.md"):
        (tmp_path / name).write_text("synthetic\n", encoding="utf-8")
    tools = _make_tools(tmp_path)
    result = tools["search_by_type"]("code")
    for name in ("api.h", "types.HPP", "main.cpp", "shell.sh", "site.css"):
        assert name in result
    assert "notes.md" not in result


def test_search_by_type_code_keeps_exclusions_and_limit(tmp_path: Path) -> None:
    vendored = tmp_path / "node_modules" / "pkg"
    vendored.mkdir(parents=True)
    (vendored / "vendored.h").write_text("synthetic\n", encoding="utf-8")
    for name in ("a.h", "b.hpp", "c.cpp"):
        (tmp_path / name).write_text("synthetic\n", encoding="utf-8")
    tools = _make_tools(tmp_path)
    result = tools["search_by_type"]("code", limit=2)
    assert "vendored.h" not in result
    assert result.startswith("Found 2 file(s) for type 'code':")
