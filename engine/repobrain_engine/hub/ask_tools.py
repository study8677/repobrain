"""Code exploration tools for the Ask Swarm agents.

These tools let the ask-pipeline agents search, read, and inspect
the user's project at query time — turning ``rb ask`` from
"guess from metadata" into "answer with code evidence".

All tools are scoped to a *workspace* directory that is captured
via :func:`create_ask_tools`.  Path-traversal outside the workspace
is rejected.

Retrieval-graph persistence has been extracted to
:mod:`repobrain_engine.hub.retrieval_graph`.
"""
from __future__ import annotations

import fnmatch
import mimetypes
import os
import re
import shutil
import subprocess
import threading
from collections.abc import Callable
from pathlib import Path

from repobrain_engine.hub._constants import SKIP_DIRS
from repobrain_engine.hub._utils import (
    is_safe_path,
    linked_directory,
    read_source_bytes,
    run_git,
    should_skip_dir,
)
from repobrain_engine.hub.retrieval_graph import wrap_retrieval_tools
from repobrain_engine.hub.storage import knowledge_root

# Maximum search results returned by search_code.
_MAX_SEARCH_RESULTS = 50
# Maximum lines returned by read_file.
_MAX_READ_LINES = 200
# Skip oversized files during Python fallback search.
_MAX_SEARCH_FILE_BYTES = 2 * 1024 * 1024
_MAX_FILE_PATTERN_CHARS = 4096
# A globstar only crosses directories when it occupies a whole component.
_GLOB_TOKEN = re.compile(
    r"(?:^|(?<=[/{,]))\*\*(?:/|(?=$|[,}]))|(?P<star>\*+)|\[!?\]?[^\]]+\]|.", re.DOTALL
)
# Regex metacharacters where Git POSIX ERE diverges from Python's re module:
# backslash escapes (\d, \w, \s, \b, \1, etc.), (?...) extensions, and lazy quantifiers.
_GIT_ERE_UNSAFE_RE = re.compile(r"\\|\(\?|[+*?}]\?")


def _is_valid_python_regex(pattern: str) -> bool:
    try:
        re.compile(pattern, re.IGNORECASE)
        return True
    except re.error:
        return False


def _is_git_ere_compatible(pattern: str) -> bool:
    """Return True if *pattern* has identical semantics in POSIX ERE and Python ``re``."""
    return _GIT_ERE_UNSAFE_RE.search(pattern) is None


def _compile_file_pattern(pattern: str) -> Callable[[str], bool]:
    """Match POSIX workspace paths without backtracking or expanding brace products."""
    negate = pattern.startswith("!")
    pattern = pattern.removeprefix("!").replace("\\", "/")
    basename = "/" not in pattern
    tokens = [
        "*" if match["star"] else match[0]
        for match in _GLOB_TOKEN.finditer(pattern.removeprefix("./").removeprefix("/"))
    ]
    depth = 0
    for token in tokens:
        depth += (token == "{") - (token == "}")
        if depth < 0:
            break
    balanced = depth == 0

    def matches(path: str) -> bool:
        target = path.rpartition("/")[2] if basename else path
        end = len(target)
        # Each token visits each reachable offset at most once. At a comma,
        # restart from the group's original offsets and union the branch ends.
        offsets = {0}
        groups: list[tuple[set[int], set[int]]] = []
        for token in tokens:
            if balanced and token == "{":
                groups.append((offsets, set()))
            elif groups and token == ",":
                start, ends = groups[-1]
                ends.update(offsets)
                offsets = start
            elif groups and token == "}":
                ends = groups.pop()[1]
                if ends:
                    offsets = offsets | ends
            elif not offsets:
                if not groups:
                    return negate
            elif token == "**/":
                offsets = offsets.union(i + 1 for i in range(min(offsets), end) if target[i] == "/")
            elif token == "**":
                offsets = set(range(min(offsets), end + 1))
            elif token == "*":
                # Preserve the shared starting offsets of nested brace groups.
                if groups:
                    offsets = offsets.copy()
                for i in range(min(offsets), end):
                    if i in offsets and target[i] != "/":
                        offsets.add(i + 1)
            elif token == "?" or token.startswith("["):
                offsets = {
                    i + 1 for i in offsets
                    if i < end and target[i] != "/" and fnmatch.fnmatchcase(target[i], token)
                }
            else:
                offsets = {i + 1 for i in offsets if i < end and target[i] == token}
        return (end in offsets) != negate

    return matches


def _native_file_pattern(pattern: str) -> bool:
    """Let both commands prune simple globs, keeping complex wildcards out of Git."""
    return (
        pattern != "*" and not pattern.startswith("/")
        and not {".", ".."}.intersection(pattern.split("/"))
        and pattern.count("*") <= 3 and re.fullmatch(r"[\w./*-]+", pattern) is not None
    )


def _stream_search_command(
    cmd: list[str],
    *,
    cwd: Path,
    file_pattern: str,
    limit: int = _MAX_SEARCH_RESULTS,
    timeout: float = 15.0,
) -> tuple[int, list[str], bool] | None:
    """Stream lines from a search subprocess and stop immediately once *limit* matches arrive.

    Returns ``(returncode, matches, stopped_early)`` or ``None`` on OS/timeout failure.
    """
    accepts = _compile_file_pattern(file_pattern) if file_pattern != "*" else None
    try:
        proc = subprocess.Popen(
            cmd,
            cwd=str(cwd),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
    except OSError:
        return None

    timed_out = False

    def _on_timeout() -> None:
        nonlocal timed_out
        timed_out = True
        try:
            proc.kill()
        except OSError:
            pass

    timer = threading.Timer(timeout, _on_timeout)
    timer.daemon = True
    timer.start()

    matches: list[str] = []
    stopped_early = False
    previous_path = None
    accepted = False
    try:
        assert proc.stdout is not None
        for raw_line in proc.stdout:
            # Both commands delimit the filename with NUL. Git also uses NUL
            # after the line number. Colons and quotes can belong to a path.
            path, sep, rest = raw_line.rstrip("\r\n").partition("\0")
            if not sep:
                continue
            path = path.replace(os.sep, "/").removeprefix("./")
            if path != previous_path:
                previous_path = path
                accepted = not accepts or accepts(path)
                if accepted and os.name == "nt":
                    # Native walkers can treat junctions as ordinary directories.
                    accepted = is_safe_path(cwd, cwd / path)
            if not accepted:
                continue
            matches.append(path + ":" + rest.replace("\0", ":", 1))
            if len(matches) >= limit:
                stopped_early = True
                break
        if not stopped_early:
            # EOF can precede process exit. Leave the timeout active until
            # wait returns so a successful search isn't killed in that window.
            proc.wait()
    except OSError:
        return None
    finally:
        timer.cancel()
        if proc.stdout is not None:
            try:
                proc.stdout.close()
            except OSError:
                pass
        if proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=2)
            except (OSError, subprocess.TimeoutExpired):
                try:
                    proc.kill()
                    proc.wait(timeout=2)
                except (OSError, subprocess.TimeoutExpired):
                    pass
        else:
            proc.wait()

    if timed_out and not stopped_early:
        return None
    return (proc.returncode if proc.returncode is not None else -1), matches, stopped_early


def _search_with_rg(ws: Path, query: str, file_pattern: str) -> list[str] | None:
    """Fast streaming code search via ripgrep when installed on PATH."""
    if shutil.which("rg") is None:
        return None
    base_cmd = [
        "rg",
        "--no-config",
        "--null",
        "--with-filename",
        "--no-heading",
        "--line-number",
        "--color=never",
        "--ignore-case",
        "--no-ignore",
        "--hidden",
        "--no-follow",
    ]
    # Place positive file_pattern first so trailing negative globs always win
    # (ripgrep evaluates globs in order, later rules override earlier ones).
    if _native_file_pattern(file_pattern):
        base_cmd.extend(["--glob", file_pattern])
    for skip_dir in sorted(SKIP_DIRS):
        base_cmd.extend(["--glob", f"!{skip_dir}/**", "--glob", f"!**/{skip_dir}/**"])
    base_cmd.extend(["--glob", "!*.egg-info/**", "--glob", "!**/*.egg-info/**"])

    extra = [] if _is_valid_python_regex(query) else ["--fixed-strings"]
    cmd = [*base_cmd, *extra, "--", query, "."]
    outcome = _stream_search_command(cmd, cwd=ws, file_pattern=file_pattern)
    if outcome is None:
        return None
    returncode, matches, stopped_early = outcome
    if stopped_early:
        return matches
    if returncode not in (0, 1):
        # Valid Python regex rejected by rg (e.g. lookahead/backref) -> defer to Python.
        return None
    return matches


def _search_with_git_grep(ws: Path, query: str, file_pattern: str) -> list[str] | None:
    """Fast streaming code search via ``git grep --no-index --no-exclude-standard``.

    Uses ``--no-index --no-exclude-standard`` so ``.gitignore``-d source files
    remain searchable (matching ``rg --no-ignore`` and the Python walker) while
    explicitly excluding ``SKIP_DIRS`` and ``*.egg-info``. Defers to Python's
    ``re`` engine whenever *query* uses regex features whose semantics differ
    under POSIX ERE.
    """
    if shutil.which("git") is None:
        return None

    if re.escape(query) == query or not _is_valid_python_regex(query):
        mode_flag = "-F"
    elif _is_git_ere_compatible(query):
        mode_flag = "-E"
    else:
        return None

    exclusions = [
        spec
        for skip_dir in sorted(SKIP_DIRS)
        for spec in (
            f":(exclude){skip_dir}",
            f":(exclude){skip_dir}/**",
            f":(exclude,glob)**/{skip_dir}/**",
        )
    ]
    exclusions.extend([":(exclude,glob)*.egg-info/**", ":(exclude,glob)**/*.egg-info/**"])
    if _native_file_pattern(file_pattern):
        glob = file_pattern if "/" in file_pattern else f"**/{file_pattern}"
        pathspecs = ["--", f":(glob){glob}", *exclusions]
    else:
        pathspecs = ["--", ".", *exclusions]

    cmd = [
        "git", "grep", "-H", "-z", "-n", "-I", "-i", "--no-color", "--no-textconv",
        "--no-index", "--no-exclude-standard", mode_flag, "-e", query, *pathspecs,
    ]
    outcome = _stream_search_command(cmd, cwd=ws, file_pattern=file_pattern)
    if outcome is None:
        return None
    returncode, matches, stopped_early = outcome
    if stopped_early:
        return matches
    if returncode not in (0, 1):
        return None
    return matches


# ---------------------------------------------------------------------------
# Tool factory — returns workspace-bound tool functions
# ---------------------------------------------------------------------------


def create_ask_tools(workspace: Path) -> dict[str, Callable]:
    """Create code-exploration tools bound to *workspace*.

    Returns a dict of ``{tool_name: callable}`` ready to be wrapped
    with the OpenAI Agent SDK ``function_tool`` decorator.

    Args:
        workspace: Absolute path to the user's project root.

    Returns:
        Dict mapping tool name to its implementation function.
    """
    ws = workspace.resolve()

    # ── search_code ───────────────────────────────────────────────

    def search_code(query: str, file_pattern: str = "*") -> str:
        """Search project source files for a text pattern.

        Args:
            query: Text or regex pattern to search for.
            file_pattern: Filename glob anywhere or workspace-relative path glob
                (e.g. "*.py" or "src/**/*.{ts,tsx}").

        Returns:
            Matching lines formatted as ``file:line: content``.
        """
        if not query:
            return "Error: query must not be empty."
        if "\0" in query or "\0" in file_pattern:
            return "Error: query and file_pattern must not contain NUL."
        if len(file_pattern) > _MAX_FILE_PATTERN_CHARS:
            return f"Error: file_pattern exceeds {_MAX_FILE_PATTERN_CHARS} characters."

        file_pattern = file_pattern.replace("\\", "/")
        matches = _search_with_rg(ws, query, file_pattern)
        if matches is None:
            matches = _search_with_git_grep(ws, query, file_pattern)
        if matches is None:
            matches = []
            accepts = _compile_file_pattern(file_pattern) if file_pattern != "*" else None
            try:
                pattern = re.compile(query, re.IGNORECASE)
            except re.error:
                pattern = re.compile(re.escape(query), re.IGNORECASE)

            for dirpath_str, dirnames, filenames in os.walk(ws, followlinks=False):
                directory = Path(dirpath_str)
                dirnames[:] = [
                    d for d in dirnames if not should_skip_dir(d) and not linked_directory(directory / d)
                ]
                for fname in filenames:
                    fpath = directory / fname
                    rel = fpath.relative_to(ws).as_posix()
                    if accepts and not accepts(rel):
                        continue
                    try:
                        data = read_source_bytes(ws, fpath, _MAX_SEARCH_FILE_BYTES)
                        if data is None:
                            continue
                        text = data.decode("utf-8", errors="replace")
                    except (OSError, RuntimeError):
                        continue
                    for lineno, line in enumerate(text.splitlines(), 1):
                        if pattern.search(line):
                            matches.append(f"{rel}:{lineno}: {line.rstrip()}")
                            if len(matches) >= _MAX_SEARCH_RESULTS:
                                break
                    if len(matches) >= _MAX_SEARCH_RESULTS:
                        break
                if len(matches) >= _MAX_SEARCH_RESULTS:
                    break

        if not matches:
            return f"No results found for '{query}'."
        header = f"Found {len(matches)} result(s):\n"
        return header + "\n".join(matches)

    # ── read_file ─────────────────────────────────────────────────

    def read_file(file_path: str, start_line: int = 1, end_line: int = 100) -> str:
        """Read a file from the project, returning numbered lines.

        Args:
            file_path: Relative path from the project root.
            start_line: First line to return (1-based, default 1).
            end_line: Last line to return (default 100).

        Returns:
            Numbered source lines, or an error message.
        """
        target = (ws / file_path).resolve()
        if not is_safe_path(ws, target):
            return f"Error: path '{file_path}' is outside the project."
        if not target.is_file():
            return f"Error: '{file_path}' does not exist or is not a file."

        start_line = max(1, start_line)
        if end_line < start_line:
            return (
                f"Error: invalid line range for '{file_path}': end_line "
                f"({end_line}) is before start_line ({start_line})."
            )
        end_line = min(end_line, start_line + _MAX_READ_LINES - 1)

        selected: list[str] = []
        total_lines = 0
        try:
            with target.open("r", encoding="utf-8", errors="replace") as handle:
                for lineno, raw_line in enumerate(handle, 1):
                    total_lines = lineno
                    if start_line <= lineno <= end_line:
                        selected.append(raw_line.rstrip("\r\n"))
        except OSError as exc:
            return f"Error reading '{file_path}': {exc}"

        if total_lines == 0:
            return f"File '{file_path}' is empty (0 lines)."
        if start_line > total_lines:
            return (
                f"Error: start_line {start_line} is past the end of "
                f"'{file_path}', which has {total_lines} line(s)."
            )

        numbered = [
            f"{start_line + i:>5}  {line}"
            for i, line in enumerate(selected)
        ]
        last_line = start_line + len(selected) - 1
        header = f"--- {file_path} (lines {start_line}-{last_line} of {total_lines}) ---\n"
        return header + "\n".join(numbered)

    # ── list_directory ────────────────────────────────────────────

    def list_directory(path: str = ".") -> str:
        """List the contents of a project directory.

        Args:
            path: Relative directory path from the project root.

        Returns:
            A formatted listing of files and subdirectories.
        """
        target = (ws / path).resolve()
        if not is_safe_path(ws, target):
            return f"Error: path '{path}' is outside the project."
        if not target.is_dir():
            return f"Error: '{path}' is not a directory."

        entries: list[str] = []
        try:
            for item in sorted(target.iterdir()):
                if should_skip_dir(item.name):
                    continue
                if item.is_dir():
                    entries.append(f"  {item.name}/")
                else:
                    try:
                        detail = f"{item.stat().st_size} bytes"
                    except OSError as exc:
                        # A dangling symlink must not hide the entries beside it.
                        detail = f"unavailable: {exc.strerror}"
                    entries.append(f"  {item.name}  ({detail})")
        except OSError as exc:
            return f"Error listing '{path}': {exc}"

        if not entries:
            return f"Directory '{path}' is empty."
        header = f"Contents of {path}/:\n"
        return header + "\n".join(entries)

    # ── read_file_metadata ────────────────────────────────────────

    def read_file_metadata(file_path: str) -> str:
        """Read lightweight metadata for a file without loading full content.

        Args:
            file_path: Relative path from the project root.

        Returns:
            Size/mime/binary flags and file system times.
        """
        target = (ws / file_path).resolve()
        if not is_safe_path(ws, target):
            return f"Error: path '{file_path}' is outside the project."
        if not target.exists() or not target.is_file():
            return f"Error: '{file_path}' does not exist or is not a file."

        try:
            st = target.stat()
            mime, _ = mimetypes.guess_type(target.name)
            binary = False
            try:
                with target.open("rb") as fh:
                    binary = b"\x00" in fh.read(2048)
            except OSError:
                pass
        except OSError as exc:
            return f"Error reading metadata '{file_path}': {exc}"

        return (
            f"Metadata for {file_path}:\n"
            f"- size_bytes: {st.st_size}\n"
            f"- mime: {mime or 'unknown'}\n"
            f"- is_binary: {binary}\n"
            f"- modified_ts: {st.st_mtime:.0f}"
        )

    # ── search_by_type ────────────────────────────────────────────

    def search_by_type(file_type: str, limit: int = 50) -> str:
        """Find files by high-level type: code/documentation/data/media/binary.

        Args:
            file_type: Target file type.
            limit: Maximum number of paths returned (max 200).

        Returns:
            Matching relative paths.
        """
        category = file_type.strip().lower()
        if category not in {"code", "documentation", "data", "media", "binary"}:
            return "Error: file_type must be one of code/documentation/data/media/binary."

        limit = max(1, min(limit, 200))
        ext_map = {
            "documentation": {".md", ".rst", ".txt", ".adoc", ".pdf"},
            "data": {".csv", ".tsv", ".json", ".jsonl", ".yaml", ".yml", ".xml", ".sql", ".db", ".sqlite", ".parquet"},
            "media": {".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".mp3", ".wav", ".ogg", ".mp4", ".mov", ".avi", ".mkv"},
        }

        matches: list[str] = []
        for dirpath_str, dirnames, filenames in os.walk(ws):
            dirnames[:] = [d for d in dirnames if not should_skip_dir(d)]
            for fname in filenames:
                fpath = Path(dirpath_str) / fname
                try:
                    rel = fpath.relative_to(ws)
                except ValueError:
                    continue
                ext = fpath.suffix.lower()

                if category == "code":
                    hit = ext in {
                        ".py", ".js", ".ts", ".tsx", ".jsx", ".go", ".rs", ".java", ".kt", ".rb", ".php", ".cs", ".cpp", ".c", ".h", ".hpp", ".swift", ".dart", ".lua", ".sh", ".html", ".css", ".scss", ".sql",
                    }
                elif category in ext_map:
                    hit = ext in ext_map[category]
                else:
                    try:
                        with fpath.open("rb") as fh:
                            hit = b"\x00" in fh.read(2048)
                    except OSError:
                        hit = False

                if hit:
                    matches.append(rel.as_posix())
                    if len(matches) >= limit:
                        break
            if len(matches) >= limit:
                break

        if not matches:
            return f"No files found for type '{category}'."
        return f"Found {len(matches)} file(s) for type '{category}':\n" + "\n".join(matches)

    # ── summarize_directory ───────────────────────────────────────

    def summarize_directory(path: str = ".") -> str:
        """Summarize a directory by file counts and total size per extension."""
        target = (ws / path).resolve()
        if not is_safe_path(ws, target):
            return f"Error: path '{path}' is outside the project."
        if not target.is_dir():
            return f"Error: '{path}' is not a directory."

        counts: dict[str, int] = {}
        sizes: dict[str, int] = {}
        total_files = 0
        for dirpath_str, dirnames, filenames in os.walk(target):
            dirnames[:] = [d for d in dirnames if not should_skip_dir(d)]
            for fname in filenames:
                fpath = Path(dirpath_str) / fname
                ext = fpath.suffix.lower() or "(no-ext)"
                try:
                    sz = fpath.stat().st_size
                except OSError:
                    sz = 0
                counts[ext] = counts.get(ext, 0) + 1
                sizes[ext] = sizes.get(ext, 0) + sz
                total_files += 1

        lines = [f"Directory summary for {path}:", f"- total_files: {total_files}"]
        for ext, c in sorted(counts.items(), key=lambda kv: kv[1], reverse=True)[:20]:
            lines.append(f"- {ext}: {c} file(s), {sizes.get(ext, 0)} bytes")
        return "\n".join(lines)

    # ── read_binary_stub ──────────────────────────────────────────

    def read_binary_stub(file_path: str, preview_bytes: int = 64) -> str:
        """Read a safe hex preview of a binary file.

        Args:
            file_path: Relative path from workspace.
            preview_bytes: Number of bytes to preview (max 256).
        """
        target = (ws / file_path).resolve()
        if not is_safe_path(ws, target):
            return f"Error: path '{file_path}' is outside the project."
        if not target.exists() or not target.is_file():
            return f"Error: '{file_path}' does not exist or is not a file."

        n = max(16, min(preview_bytes, 256))
        try:
            data = target.read_bytes()[:n]
        except OSError as exc:
            return f"Error reading '{file_path}': {exc}"

        hex_preview = data.hex(" ")
        return (
            f"Binary stub for {file_path}:\n"
            f"- preview_bytes: {len(data)}\n"
            f"- hex: {hex_preview}"
        )

    # ── git_file_history ──────────────────────────────────────────

    def git_file_history(file_path: str, limit: int = 10) -> str:
        """Show the recent git commit history for a specific file.

        Args:
            file_path: Relative path from the project root.
            limit: Maximum number of commits to show (default 10).

        Returns:
            Recent commits touching this file.
        """
        target = (ws / file_path).resolve()
        if not is_safe_path(ws, target):
            return f"Error: path '{file_path}' is outside the project."

        limit = min(max(1, limit), 20)
        try:
            result = run_git(
                ["log", f"--max-count={limit}", "--format=%h %ai %s", "--",
                 f":(literal){target.relative_to(ws).as_posix()}"],
                cwd=ws,
            )
            if result.returncode != 0 or not result.stdout.strip():
                return f"No git history found for '{file_path}'."
            return f"Git history for {file_path}:\n{result.stdout.strip()}"
        except FileNotFoundError:
            return "Git is not available."

    tools: dict[str, Callable] = {
        "search_code": search_code,
        "read_file": read_file,
        "list_directory": list_directory,
        "git_file_history": git_file_history,
        "read_file_metadata": read_file_metadata,
        "search_by_type": search_by_type,
        "summarize_directory": summarize_directory,
        "read_binary_stub": read_binary_stub,
    }

    # Every retrieval call emits a lossless graph artifact.
    return wrap_retrieval_tools(ws, tools)


# ---------------------------------------------------------------------------
# Git tools — deeper git analysis for GitAgent
# ---------------------------------------------------------------------------


def create_git_tools(workspace: Path) -> dict[str, Callable]:
    """Create git-focused tools for the GitAgent.

    Args:
        workspace: Absolute path to the user's project root.

    Returns:
        Dict mapping tool name to its implementation function.
    """
    ws = workspace.resolve()

    def git_log(limit: int = 20, path: str = "") -> str:
        """Show recent git commit history, optionally filtered by path.

        Args:
            limit: Maximum number of commits to show (default 20, max 50).
            path: Optional relative path to filter commits by.

        Returns:
            Formatted commit history.
        """
        limit = min(max(1, limit), 50)
        args = ["log", f"--max-count={limit}", "--format=%h %ai %an | %s"]
        if path:
            target = (ws / path).resolve()
            if not is_safe_path(ws, target):
                return f"Error: path '{path}' is outside the project."
            args.extend(["--", f":(literal){target.relative_to(ws).as_posix()}"])

        try:
            result = run_git(args, cwd=ws)
            if result.returncode != 0 or not result.stdout.strip():
                return "No git history found."
            return f"Git log ({limit} commits):\n{result.stdout.strip()}"
        except FileNotFoundError:
            return "Git is not available."

    def git_diff(commit_hash: str) -> str:
        """Show the diff of a specific commit.

        Args:
            commit_hash: Short or full git commit hash.

        Returns:
            The diff output for the commit, truncated to 3000 chars.
        """
        commit_ref = commit_hash.strip()
        if not commit_ref or commit_ref.startswith("-") or any(ch.isspace() for ch in commit_ref):
            return f"Error: invalid commit hash '{commit_hash}'."

        try:
            rev = run_git(["rev-parse", "--verify", f"{commit_ref}^{{commit}}"], cwd=ws)
            if rev.returncode != 0:
                return f"Error: could not get diff for '{commit_ref}'."
            resolved = rev.stdout.strip()
            if not resolved:
                return f"Error: could not get diff for '{commit_ref}'."

            result = run_git(["show", "-m", "--first-parent", "--format=", "--stat", resolved], cwd=ws)
            stat = result.stdout.strip() if result.returncode == 0 else ""

            result = run_git(["show", "-m", "--first-parent", "--format=", "--patch", resolved], cwd=ws)
            if result.returncode != 0:
                return f"Error: could not get diff for '{commit_ref}'."

            diff = result.stdout.strip()
            header = f"Diff for {commit_ref}:\n\n{stat}\n\n"
            if len(diff) > 3000:
                diff = diff[:3000] + "\n... (truncated)"
            return header + diff
        except FileNotFoundError:
            return "Git is not available."

    def git_blame(file_path: str, start_line: int = 1, end_line: int = 50) -> str:
        """Show git blame for a range of lines in a file.

        Args:
            file_path: Relative path from the project root.
            start_line: First line to blame (1-based, default 1).
            end_line: Last line to blame (default 50).

        Returns:
            Blame output with author, date, and line content.
        """
        target = (ws / file_path).resolve()
        if not is_safe_path(ws, target):
            return f"Error: path '{file_path}' is outside the project."
        if not target.is_file():
            return f"Error: '{file_path}' does not exist."

        start_line = max(1, start_line)
        end_line = max(start_line, min(end_line, start_line + 100))

        try:
            result = run_git(
                ["blame", f"-L{start_line},{end_line}", "--date=short", "--", file_path],
                cwd=ws,
            )
            if result.returncode != 0 or not result.stdout.strip():
                return f"No blame info for '{file_path}'."
            return f"Blame for {file_path} (lines {start_line}-{end_line}):\n{result.stdout.strip()}"
        except FileNotFoundError:
            return "Git is not available."

    tools = {
        "git_log": git_log,
        "git_diff": git_diff,
        "git_blame": git_blame,
    }

    return wrap_retrieval_tools(ws, tools)


# ---------------------------------------------------------------------------
# Write tools — used by RefreshModuleAgents during refresh to persist docs
# ---------------------------------------------------------------------------


def create_write_tools(workspace: Path, module_name: str) -> dict[str, Callable]:
    """Create tools for a RefreshModuleAgent to write its knowledge doc.

    Args:
        workspace: Absolute path to the user's project root.
        module_name: Name of the module this agent is responsible for.

    Returns:
        Dict with a single ``write_module_doc`` tool.
    """
    ws = workspace.resolve()
    modules_dir = knowledge_root(ws) / "modules"

    def write_module_doc(content: str) -> str:
        """Write the module knowledge document.

        Args:
            content: Full Markdown content of the knowledge document.

        Returns:
            Confirmation message.
        """
        modules_dir.mkdir(parents=True, exist_ok=True)
        doc_path = modules_dir / f"{module_name}.md"
        doc_path.write_text(content, encoding="utf-8")
        return f"Successfully wrote {doc_path.relative_to(ws)}"

    return {
        "write_module_doc": write_module_doc,
    }


def create_git_write_tools(workspace: Path) -> dict[str, Callable]:
    """Create tools for the RefreshGitAgent to write its knowledge doc.

    Args:
        workspace: Absolute path to the user's project root.

    Returns:
        Dict with a single ``write_git_doc`` tool.
    """
    ws = workspace.resolve()
    modules_dir = knowledge_root(ws) / "modules"

    def write_git_doc(content: str) -> str:
        """Write the git insights knowledge document.

        Args:
            content: Full Markdown content of the git knowledge document.

        Returns:
            Confirmation message.
        """
        modules_dir.mkdir(parents=True, exist_ok=True)
        doc_path = modules_dir / "_git_insights.md"
        doc_path.write_text(content, encoding="utf-8")
        return f"Successfully wrote {doc_path.relative_to(ws)}"

    return {
        "write_git_doc": write_git_doc,
    }
