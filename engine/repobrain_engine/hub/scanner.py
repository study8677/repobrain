"""Project scanner — pure Python, no LLM dependency.

Scans a project directory and produces a :class:`ScanReport` with
language, framework, and structural metadata.

Knowledge-graph construction has been moved to
:mod:`repobrain_engine.hub.knowledge_graph` and code-structure
extraction to :mod:`repobrain_engine.hub.structure`.  Both are
re-exported here for backward compatibility.
"""
from __future__ import annotations

import hashlib
import json
import mimetypes
import os
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path

from repobrain_engine.hub._constants import (
    DATA_EXTS,
    DOCUMENTATION_EXTS,
    FRAMEWORK_MARKERS,
    LANG_MAP,
    MEDIA_EXTS,
    SKIP_DIRS,
    SOURCE_CODE_EXTS,
    WORKSPACE_ROOT_MODULE_ID,
)
from repobrain_engine.hub._source_paths import is_test_directory, is_test_path
from repobrain_engine.hub._utils import (
    MAX_SOURCE_BYTES,
    env_float,
    env_int,
    is_safe_path,
    is_source_text,
    linked_directory,
    read_source_bytes,
    run_git,
    scan_file_allowed,
)

# ---------------------------------------------------------------------------
# Re-exports for backward compatibility
# ---------------------------------------------------------------------------
from repobrain_engine.hub.knowledge_graph import (  # noqa: F401
    build_knowledge_graph,
    render_knowledge_graph_markdown,
    render_knowledge_graph_mermaid,
)
from repobrain_engine.hub.structure import (  # noqa: F401
    extract_structure,
    generate_module_context,
)

# ---------------------------------------------------------------------------
# Internal aliases (kept as private names so old code referencing
# scanner._SKIP_DIRS etc. still works within this module)
# ---------------------------------------------------------------------------
_SKIP_DIRS = SKIP_DIRS
_LANG_MAP = LANG_MAP
_DOCUMENTATION_EXTS = DOCUMENTATION_EXTS
_DATA_EXTS = DATA_EXTS
_MEDIA_EXTS = MEDIA_EXTS
_FRAMEWORK_MARKERS = FRAMEWORK_MARKERS
_TEXT_EXTS = set(LANG_MAP) | DOCUMENTATION_EXTS | DATA_EXTS | {".env", ".log"}

# Scanner-specific constants
_CONFIG_LINE_LIMIT = 200
_CONFIG_TOTAL_LIMIT = 30_000
_ENTRY_POINT_LINE_LIMIT = 50
_README_LINE_LIMIT = 10
_DEFAULT_SCAN_TIMEOUT_SECONDS = 0.0
_DEFAULT_SCAN_MAX_FILES: int | None = None
_DEFAULT_SCAN_SAMPLE_FILES = 50


@dataclass
class ScanReport:
    """Result of scanning a project directory."""

    root: Path
    languages: dict[str, int] = field(default_factory=dict)
    frameworks: list[str] = field(default_factory=list)
    top_dirs: list[str] = field(default_factory=list)
    file_count: int = 0
    has_tests: bool = False
    has_ci: bool = False
    has_docker: bool = False
    has_pytest: bool = False
    readme_snippet: str = ""
    config_contents: dict[str, str] = field(default_factory=dict)
    entry_points: dict[str, str] = field(default_factory=dict)
    git_summary: str = ""
    walked_file_count: int = 0
    type_distribution: dict[str, int] = field(default_factory=dict)
    scan_elapsed_seconds: float = 0.0
    timed_out: bool = False
    scan_stopped_reason: str = ""
    scanned_file_samples: list[str] = field(default_factory=list)
    changed_files: list[str] = field(default_factory=list)
    unreadable_files: int = 0
    oversized_files: int = 0
    binary_files: int = 0
    file_metadata: dict[str, dict[str, object]] = field(default_factory=dict)


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _is_venv_dir(path: Path) -> bool:
    """Detect virtual environments by the presence of ``pyvenv.cfg``.

    Args:
        path: Directory to check.

    Returns:
        True if the directory looks like a Python virtual environment.
    """
    return (path / "pyvenv.cfg").is_file()


def _env_optional_positive_int(name: str, default: int | None) -> int | None:
    """Read a positive integer limit; unset, zero, or negative means unlimited."""
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    if value <= 0:
        return None
    return value


def _find_venv_dirs(root: Path) -> set[str]:
    """Discover virtualenv directory names under *root* (up to two levels deep).

    Args:
        root: Project root directory.

    Returns:
        Set of directory names that are virtual environments.
    """
    venv_names: set[str] = set()
    try:
        entries = list(root.iterdir())
    except OSError:
        return venv_names
    for d in entries:
        if d.is_dir():
            if _is_venv_dir(d):
                venv_names.add(d.name)
            # Also check one level deep (e.g. engine/venv)
            if not d.name.startswith(".") and d.name not in SKIP_DIRS:
                try:
                    for sub in d.iterdir():
                        if sub.is_dir() and _is_venv_dir(sub):
                            venv_names.add(sub.name)
                except OSError:
                    pass
    return venv_names


def _should_skip(path: Path, extra_skip: set[str] | None = None) -> bool:
    """Check if a relative path should be skipped during scanning.

    Args:
        path: Relative path (from root) to evaluate.
        extra_skip: Additional directory names to skip (e.g. detected venvs).

    Returns:
        True if the path falls inside a skippable directory.
    """
    skip = SKIP_DIRS | extra_skip if extra_skip else SKIP_DIRS
    for part in path.parts:
        if part in skip or part.endswith(".egg-info"):
            return True
    return False


def _classify_file(path: Path) -> tuple[str, str, bool]:
    """Classify a file into a high-level type with mime and binary flag."""
    ext = path.suffix.lower()
    mime = mimetypes.guess_type(path.name)[0] or "application/octet-stream"

    if ext in SOURCE_CODE_EXTS:
        if not path.is_file():
            return "other", mime, False
        with path.open("rb") as source:
            text = is_source_text(iter(lambda: source.read(64 * 1024), b""))
        if not text:
            return "binary", mime, True
        return "code", mime, False
    if ext in LANG_MAP:
        return "code", mime, False
    if ext in DOCUMENTATION_EXTS:
        return "documentation", mime, ext == ".pdf"
    if ext in DATA_EXTS:
        return "data", mime, ext in {".db", ".sqlite", ".parquet"}
    if ext in MEDIA_EXTS:
        return "media", mime, True

    try:
        with path.open("rb") as handle:
            sample = handle.read(2048)
    except OSError:
        return "other", mime, False

    is_binary = b"\x00" in sample
    if is_binary:
        return "binary", mime, True
    return "other", mime, False


def _update_scan_stats(
    report: ScanReport,
    rel: Path,
    item: Path,
    sample_limit: int,
) -> None:
    """Update file-level counters and metadata for a scanned file."""
    rel_str = rel.as_posix()
    report.walked_file_count += 1
    report.file_count += 1

    ext = item.suffix.lower()
    try:
        size = item.stat().st_size
        file_type, mime, is_binary = _classify_file(item)
    except OSError:
        report.unreadable_files += 1
        return

    if ext in LANG_MAP and not is_binary:
        lang = LANG_MAP[ext]
        report.languages[lang] = report.languages.get(lang, 0) + 1
    report.type_distribution[file_type] = report.type_distribution.get(file_type, 0) + 1
    if is_binary:
        report.binary_files += 1
    if size > 1_000_000:
        report.oversized_files += 1

    report.file_metadata[rel_str] = {
        "type": file_type,
        "size": size,
        "mime": mime,
        "is_binary": is_binary,
    }

    if len(report.scanned_file_samples) < sample_limit:
        report.scanned_file_samples.append(rel_str)


def _finalize_scan_report(report: ScanReport, root: Path, venv_dirs: set[str]) -> None:
    """Fill derived report fields after the file scan loop.

    ``has_tests`` and ``has_pytest`` are now detected during the main
    ``os.walk`` pass in :func:`full_scan`, so this function no longer
    needs to do additional ``rglob`` traversals.
    """
    report.languages = dict(
        sorted(report.languages.items(), key=lambda item: item[1], reverse=True)
    )

    skip_dirs = SKIP_DIRS | venv_dirs
    report.top_dirs = sorted(
        d.name
        for d in root.iterdir()
        if d.is_dir()
        and not d.name.startswith(".")
        and d.name not in skip_dirs
        and not d.name.endswith(".egg-info")
    )

    # has_tests / has_pytest are set by the main scan loop — only apply
    # lightweight root-level fallback checks here for quick_scan paths
    # that may not walk deeply enough.
    if not report.has_pytest:
        report.has_pytest = any(
            (root / f).exists() for f in ("pytest.ini", "conftest.py")
        )
    report.has_ci = (root / ".github" / "workflows").exists() or (root / ".gitlab-ci.yml").exists()
    report.has_docker = any(
        (root / f).exists() for f in ("Dockerfile", *_COMPOSE_FILES)
    )

    for name in ("README.md", "readme.md", "README.rst", "README"):
        readme = root / name
        if readme.exists() and scan_file_allowed(readme):
            report.readme_snippet = _read_file_head(readme, _README_LINE_LIMIT) or ""
            break

    report.config_contents = _read_config_files(root)
    report.entry_points = _read_entry_points(root, report.config_contents)
    report.git_summary = _extract_git_summary(root)


# ---------------------------------------------------------------------------
# Config / entry-point / git helpers
# ---------------------------------------------------------------------------

# The default Compose file names, in the order Docker Compose looks for them.
_COMPOSE_FILES: tuple[str, ...] = (
    "compose.yaml",
    "compose.yml",
    "docker-compose.yml",
    "docker-compose.yaml",
)

_CONFIG_FILES: list[str] = [
    "pyproject.toml",
    "package.json",
    "Cargo.toml",
    "go.mod",
    *_COMPOSE_FILES,
    "Dockerfile",
    "tsconfig.json",
    ".env.example",
    ".gitlab-ci.yml",
    "Makefile",
]

_COMMON_ENTRY_FILES: list[str] = [
    "main.py",
    "app.py",
    "manage.py",
    "index.ts",
    "index.js",
    "src/index.ts",
    "src/index.js",
    "src/main.ts",
    "src/main.py",
    "main.go",
    "cmd/main.go",
    "src/main.rs",
    "src/lib.rs",
]


def _read_file_head(path: Path, max_lines: int) -> str | None:
    """Read the first *max_lines* of a text file.

    Args:
        path: File to read.
        max_lines: Maximum number of lines to return.

    Returns:
        The truncated content, or None if the file cannot be read.
    """
    if not scan_file_allowed(path):
        return None
    try:
        raw = read_source_bytes(path.parent, path, MAX_SOURCE_BYTES)
        if raw is None:
            return None
        return "\n".join(raw.decode("utf-8", errors="replace").splitlines()[:max_lines])
    except OSError:
        return None


def _read_config_files(root: Path) -> dict[str, str]:
    """Read well-known config files from the project root.

    Args:
        root: Project root directory.

    Returns:
        Mapping of relative file path to its (possibly truncated) content.
    """
    contents: dict[str, str] = {}
    total_bytes = 0

    for name in _CONFIG_FILES:
        path = root / name
        if not path.is_file():
            continue
        text = _read_file_head(path, _CONFIG_LINE_LIMIT)
        if text is None:
            continue
        if total_bytes + len(text) > _CONFIG_TOTAL_LIMIT:
            break
        contents[name] = text
        total_bytes += len(text)

    workflows_dir = root / ".github" / "workflows"
    if workflows_dir.is_dir():
        try:
            for wf in sorted(workflows_dir.glob("*.yml")):
                rel = f".github/workflows/{wf.name}"
                text = _read_file_head(wf, _CONFIG_LINE_LIMIT)
                if text is None:
                    continue
                if total_bytes + len(text) > _CONFIG_TOTAL_LIMIT:
                    break
                contents[rel] = text
                total_bytes += len(text)
        except OSError:
            pass

    return contents


def _read_entry_points(root: Path, config_contents: dict[str, str]) -> dict[str, str]:
    """Detect and read project entry-point files.

    Args:
        root: Project root directory.
        config_contents: Already-read config file contents.

    Returns:
        Mapping of relative file path to its first N lines.
    """
    candidates: list[str] = []

    pyproject_text = config_contents.get("pyproject.toml", "")
    if pyproject_text:
        try:
            import tomllib  # type: ignore[import-not-found]
        except ModuleNotFoundError:
            try:
                import tomli as tomllib  # type: ignore[import-not-found, no-redef]
            except ModuleNotFoundError:
                tomllib = None  # type: ignore[assignment]
        if tomllib is not None:
            try:
                data = tomllib.loads(pyproject_text)
                scripts = data.get("project", {}).get("scripts", {})
                for ref in scripts.values():
                    module_path = ref.split(":")[0].replace(".", "/")
                    mod = module_path + ".py"
                    candidates.append(mod)
                    candidates.append(f"src/{mod}")
                    # Package-initializer layouts: `demo:main` may live in demo/__init__.py.
                    candidates.append(f"{module_path}/__init__.py")
                    candidates.append(f"src/{module_path}/__init__.py")
            except (ValueError, KeyError, AttributeError, TypeError):
                pass

    pkg_text = config_contents.get("package.json", "")
    if pkg_text:
        try:
            data = json.loads(pkg_text)
            main = data.get("main")
            if isinstance(main, str) and main:
                candidates.append(main)
        except (ValueError, KeyError, AttributeError, TypeError):
            pass

    candidates.extend(_COMMON_ENTRY_FILES)

    entry_points: dict[str, str] = {}
    seen_paths: set[Path] = set()
    for rel in candidates:
        if not isinstance(rel, str) or not rel:
            continue
        try:
            path = (root / rel).resolve()
        except (OSError, ValueError, RuntimeError):
            continue
        if not is_safe_path(root, path):
            continue
        if not path.is_file():
            continue
        if path in seen_paths:
            continue
        text = _read_file_head(path, _ENTRY_POINT_LINE_LIMIT)
        if text is not None:
            entry_points[rel] = text
            seen_paths.add(path)
        if len(entry_points) >= 5:
            break

    return entry_points


def _extract_git_summary(root: Path) -> str:
    """Extract recent git history as a plain-text summary.

    Args:
        root: Project root directory.

    Returns:
        Multi-line string with recent commits and contributor activity,
        or an empty string if git is unavailable.
    """
    parts: list[str] = []

    try:
        result = run_git(["log", "--oneline", "-20"], cwd=root)
        if result.returncode == 0 and result.stdout.strip():
            parts.append("Recent commits:\n" + result.stdout.strip())
    except FileNotFoundError:
        return ""

    try:
        # Without a revision, shortlog consumes stdin (the open MCP transport).
        result = run_git(["shortlog", "-sn", "--since=3 months ago", "HEAD"], cwd=root)
        if result.returncode == 0 and result.stdout.strip():
            parts.append("Contributors (last 3 months):\n" + result.stdout.strip())
    except FileNotFoundError:
        pass

    return "\n\n".join(parts)


# ---------------------------------------------------------------------------
# Public scan functions
# ---------------------------------------------------------------------------

def full_scan(root: Path) -> ScanReport:
    """Perform a full project scan.

    Uses a single ``os.walk`` pass with directory pruning instead of
    multiple ``Path.rglob("*")`` calls, avoiding redundant traversals
    of skipped directories (venvs, node_modules, etc.).

    Args:
        root: Project root directory.

    Returns:
        ScanReport with project analysis.
    """
    report = ScanReport(root=root)
    venv_dirs = _find_venv_dirs(root)

    for marker, name in FRAMEWORK_MARKERS.items():
        if (root / marker).exists():
            report.frameworks.append(name)

    scan_timeout = env_float(
        "RB_SCAN_TIMEOUT_SECONDS",
        _DEFAULT_SCAN_TIMEOUT_SECONDS,
        minimum=0.0,
    )
    max_files = _env_optional_positive_int(
        "RB_SCAN_MAX_FILES",
        _DEFAULT_SCAN_MAX_FILES,
    )
    sample_limit = env_int(
        "RB_SCAN_SAMPLE_FILES",
        _DEFAULT_SCAN_SAMPLE_FILES,
        minimum=1,
    )
    started = time.monotonic()

    skip_names = SKIP_DIRS | venv_dirs
    pytest_file_names = {"conftest.py", "pytest.ini"}
    hit_limit = False

    for dirpath_str, dirnames, filenames in os.walk(root):
        # Prune skipped directories in-place so os.walk never descends
        dirnames[:] = [
            d for d in dirnames
            if d not in skip_names
            and not d.startswith(".")
            and not d.endswith(".egg-info")
        ]

        dirpath = Path(dirpath_str)
        filenames = [name for name in filenames if scan_file_allowed(dirpath / name)]

        # Detect test directories and pytest markers during the walk
        if dirpath != root and is_test_directory(dirpath.name):
            report.has_tests = True
        for fname in filenames:
            if fname in pytest_file_names:
                report.has_pytest = True
                break

        for fname in filenames:
            item = dirpath / fname
            try:
                rel = item.relative_to(root)
            except ValueError:
                continue

            if max_files is not None and report.walked_file_count >= max_files:
                report.timed_out = True
                report.scan_stopped_reason = "max_files_reached"
                hit_limit = True
                break
            if scan_timeout > 0 and (time.monotonic() - started) >= scan_timeout:
                report.timed_out = True
                report.scan_stopped_reason = "timeout"
                hit_limit = True
                break

            if not report.has_tests and item.suffix.lower() in SOURCE_CODE_EXTS and is_test_path(rel):
                report.has_tests = True
            _update_scan_stats(report, rel, item, sample_limit)

        if hit_limit:
            break

    report.scan_elapsed_seconds = time.monotonic() - started
    if not report.scan_stopped_reason:
        report.scan_stopped_reason = "completed"

    _finalize_scan_report(report, root, venv_dirs)
    return report


_MODULE_SKIP_DIRS: frozenset[str] = frozenset({
    ".git", "node_modules", "__pycache__", ".venv", "venv", ".tox",
    ".mypy_cache", ".pytest_cache", "dist", "build", ".eggs",
    ".next", ".nuxt", "target", "vendor", ".repobrain", ".context",
    "artifacts", ".github", ".agent", ".agents",
})

_AUTO_SPLIT_THRESHOLD = 6
_NON_MODULE_DIR_NAMES = frozenset({
    "docs", "doc", "examples", "example", "samples", "scripts", "tools",
})


@dataclass(frozen=True)
class Module:
    """The directory and exact source ownership of a discovered module, relative to root."""

    identifier: str
    directory: Path
    files: tuple[Path, ...]


def _production_files(root: Path, directory: Path, skip: frozenset[str]) -> list[Path]:
    from .module_grouping import read_module_source

    files = []
    for folder, dirs, names in os.walk(directory):
        parent = Path(folder)
        dirs[:] = [
            d for d in dirs if d not in skip and not is_test_directory(d)
            and not d.startswith(".") and not d.endswith(".egg-info")
            and not linked_directory(parent / d)
        ]
        for name in names:
            path = parent / name
            if not is_test_path(name) and read_module_source(root, path) is not None:
                files.append(path.relative_to(root))
    return sorted(files)


def list_root_module_files(root: Path) -> list[Path]:
    """Return analyzable production sources directly under the workspace root."""
    from .module_grouping import read_module_source

    return [
        path for path in sorted(root.iterdir())
        if path.is_file() and not is_test_path(path.name)
        and read_module_source(root, path) is not None
    ]


def partition_module(top: Path, files: list[Path]) -> list[Module]:
    """Split once, preserving files outside the selected children in their parent."""
    threshold = env_int("RB_AUTO_SPLIT_THRESHOLD", _AUTO_SPLIT_THRESHOLD, minimum=1)

    def children(parent: Path) -> dict[Path, list[Path]]:
        grouped: dict[Path, list[Path]] = {}
        for path in files:
            if not path.is_relative_to(parent) or path.parent == parent:
                continue
            name = path.parts[len(parent.parts)]
            grouped.setdefault(parent / name, []).append(path)
        return grouped

    direct = children(top)
    split = {p: paths for p, paths in direct.items() if not p.name.startswith("_")}
    if len(split) < threshold:
        primary = [p for p in direct if p.name.lower() not in _NON_MODULE_DIR_NAMES]
        split = {}
        if len(primary) == 1:
            split = {p: paths for p, paths in children(primary[0]).items() if not p.name.startswith("_")}
            if len(split) < 3:
                split = {}

    modules = [
        Module(f"{top.name}_{child.name}", child, tuple(paths))
        for child, paths in sorted(split.items())
    ]
    owned = {path for module in modules for path in module.files}
    residual = tuple(path for path in files if path not in owned)
    if residual:
        modules.append(Module(top.name, top, residual))
    return modules


def discover_modules(root: Path) -> list[Module]:
    """Resolve directory boundaries once, before creating agents or naming artifacts."""
    skip = _MODULE_SKIP_DIRS | _find_venv_dirs(root)
    modules = []
    for directory in sorted(root.iterdir()):
        if (not directory.is_dir() or linked_directory(directory)
                or directory.name.startswith(".") or directory.name.endswith(".egg-info")
                or directory.name in skip or is_test_directory(directory.name)):
            continue
        files = _production_files(root, directory, skip)
        modules.extend(partition_module(Path(directory.name), files))

    # Keep direct names stable. Distinguish flattened paths which share an
    # identifier with a direct directory or another split module.
    direct = {m.identifier for m in modules if len(m.directory.parts) == 1}
    used = {WORKSPACE_ROOT_MODULE_ID}
    result = []
    for module in modules:
        name = module.identifier
        if name in used or (name in direct and len(module.directory.parts) > 1):
            suffix = hashlib.sha256(module.directory.as_posix().encode()).hexdigest()[:10]
            name = f"{name}_{suffix}"
            if name in used or name in direct:
                raise ValueError(f"Module identifier collision for {module.directory}")
        used.add(name)
        result.append(Module(name, module.directory, module.files))
    root_files = tuple(p.relative_to(root) for p in list_root_module_files(root))
    if root_files:
        result.append(Module(WORKSPACE_ROOT_MODULE_ID, Path("."), root_files))
    return result


def detect_modules(root: Path) -> list[str]:
    """Return stable, slash-free identifiers in discovery order."""
    return [module.identifier for module in discover_modules(root)]


def resolve_module_path(root: Path, module_id: str) -> Path:
    """Use the directory that produced a discovered identifier."""
    if module_id == WORKSPACE_ROOT_MODULE_ID:
        return root
    for module in discover_modules(root):
        if module.identifier == module_id:
            return root / module.directory

    # A caller may still hold a child id after a directory falls below the
    # threshold. Only accept an unambiguous historical directory name.
    matches = []
    for parent in root.iterdir():
        if parent.is_dir() and not linked_directory(parent) and module_id.startswith(parent.name + "_"):
            child = parent / module_id[len(parent.name) + 1:]
            if child.is_dir() and not linked_directory(child):
                matches.append(child)
    if len(matches) > 1:
        raise ValueError(f"Ambiguous module identifier: {module_id}")
    return matches[0] if matches else root / module_id


def extract_git_insights(root: Path) -> str:
    """Extract comprehensive git insights for the project.

    Args:
        root: Project root directory.

    Returns:
        Markdown string with git analysis, or empty string if git
        is unavailable.
    """
    parts: list[str] = ["# Git Insights\n"]

    try:
        result = run_git(["log", "--oneline", "-30", "--format=%h %ai %s"], cwd=root)
        if result.returncode == 0 and result.stdout.strip():
            parts.append("## Recent Commits\n```\n" + result.stdout.strip() + "\n```")
    except FileNotFoundError:
        return ""

    modules = discover_modules(root)
    if modules:
        freq_lines: list[str] = []
        for module in modules:
            mod = module.identifier
            if mod == WORKSPACE_ROOT_MODULE_ID:
                # Only the files directly under the root, not every module.
                pathspec = ":(glob)*"
            else:
                # A split module's id ("engine_hub") is not its path.
                pathspec = f":(literal){module.directory.as_posix()}/"
            try:
                result = run_git(
                    ["rev-list", "--count", "--since=3 months ago", "HEAD", "--", pathspec],
                    cwd=root,
                )
                if result.returncode == 0:
                    count = result.stdout.strip()
                    freq_lines.append(f"- **{mod}**: {count} commits")
            except FileNotFoundError:
                break
        if freq_lines:
            parts.append("## Module Change Frequency (3 months)\n" + "\n".join(freq_lines))

    try:
        result = run_git(["log", "--name-only", "--pretty=format:", "-20"], cwd=root)
        if result.returncode == 0 and result.stdout.strip():
            files = list(dict.fromkeys(
                f.strip() for f in result.stdout.splitlines() if f.strip()
            ))[:20]
            parts.append("## Recently Modified Files\n" + "\n".join(f"- {f}" for f in files))
    except FileNotFoundError:
        pass

    try:
        result = run_git(["shortlog", "-sn", "--since=3 months ago", "HEAD"], cwd=root)
        if result.returncode == 0 and result.stdout.strip():
            parts.append("## Contributors (3 months)\n```\n" + result.stdout.strip() + "\n```")
    except FileNotFoundError:
        pass

    return "\n\n".join(parts)


def quick_scan(root: Path, since_sha: str) -> ScanReport:
    """Perform a quick scan of files changed since a git commit.

    Args:
        root: Project root directory.
        since_sha: Git commit SHA to diff against.

    Returns:
        ScanReport with analysis of changed files only.
    """
    report = ScanReport(root=root)

    try:
        result = subprocess.run(
            [
                "git",
                "diff",
                "--name-only",
                "-z",
                "--no-renames",
                "--relative",
                since_sha,
                "--",
                ".",
            ],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            cwd=str(root),
            check=False,
        )
        if result.returncode != 0:
            return full_scan(root)

        untracked_result = subprocess.run(
            [
                "git",
                "ls-files",
                "--others",
                "--exclude-standard",
                "-z",
                "--",
                ".",
            ],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            cwd=str(root),
            check=False,
        )
        if untracked_result.returncode != 0:
            return full_scan(root)

        raw_paths = (
            result.stdout.split(b"\0")
            + untracked_result.stdout.split(b"\0")
        )
        changed_files = sorted(
            {os.fsdecode(raw_path) for raw_path in raw_paths if raw_path}
        )
        report.changed_files = changed_files
    except FileNotFoundError:
        return full_scan(root)

    venv_dirs = _find_venv_dirs(root)
    for marker, name in FRAMEWORK_MARKERS.items():
        if (root / marker).exists():
            report.frameworks.append(name)

    sample_limit = env_int(
        "RB_SCAN_SAMPLE_FILES",
        _DEFAULT_SCAN_SAMPLE_FILES,
        minimum=1,
    )
    started = time.monotonic()
    for file_str in changed_files:
        filepath = root / file_str
        if not filepath.exists() or not filepath.is_file():
            continue
        rel = Path(file_str)
        if _should_skip(rel, venv_dirs):
            continue
        _update_scan_stats(report, rel, filepath, sample_limit)

    report.scan_elapsed_seconds = time.monotonic() - started
    report.scan_stopped_reason = "completed"
    _finalize_scan_report(report, root, venv_dirs)
    return report
