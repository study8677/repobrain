"""Plan host integrations before touching any user-owned files."""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from repobrain_engine.hub._utils import redact_secrets, run_git
from repobrain_engine.hub.storage import atomic_write_text

from .host_adapters import _read_template, _validate_path

_READINESS = {
    "git": "git_pre_commit_installed",
    "claude": "claude_configured",
    "codex": "codex_configured",
}
_TAG = "repobrain:guardrails"
_MATCHER = "Edit|Write|MultiEdit|NotebookEdit"
_DELEGATE = 'exec "$0.repobrain-user" "$@"\n'
_SHELL = re.compile(r"#!\s*(?:\S*/)?(?:env\s+)?(?:sh|bash|dash|ksh|zsh)(?:\s+.*)?")


def resolve_rb() -> Path | None:
    """Keep the venv bin directory even when its Python is a symlink."""
    entry = Path(sys.argv[0])
    candidates = []
    if entry.name.lower() in {"rb", "rb.exe"} and entry.parent != Path("."):
        candidates.append(entry)
    candidates.append(Path(sys.executable).with_name("rb.exe" if os.name == "nt" else "rb"))
    if found := shutil.which("rb"):
        candidates.append(Path(found))
    for path in candidates:
        if path.is_file() and os.access(path, os.X_OK):
            return path.absolute()
    return None


def _git_path(root: Path) -> tuple[Path, Path]:
    proc = run_git(
        ["rev-parse", "--show-toplevel", "--git-common-dir", "--git-path", "hooks/pre-commit"],
        cwd=root,
    )
    if proc.returncode:
        raise ValueError(proc.stderr.strip() or "Cannot locate Git hooks.")
    top, common, hook = proc.stdout.splitlines()
    if Path(top).resolve() != root:
        raise ValueError("Run install-hooks from the Git worktree root.")
    path = Path(os.path.abspath(root / hook))
    if path.is_relative_to(root):
        return root, path
    # Linked worktrees share the common repository's hooks. Never modify a
    # global core.hooksPath on behalf of one project.
    common_dir = (root / common).resolve()
    if path == common_dir / "hooks/pre-commit":
        return common_dir, path
    raise ValueError("Git hooks path is outside this project.")


def _strip_block(text: str, start: str, end: str) -> tuple[str, bool]:
    if start not in text and end not in text:
        return text, False
    if text.count(start) != 1 or text.count(end) != 1 or text.index(start) > text.index(end):
        raise ValueError("Ambiguous RepoBrain guardrails markers.")
    prefix, _, rest = text.partition(start)
    _, _, suffix = rest.partition(end)
    if (prefix and not prefix.endswith("\n")) or (suffix and not suffix.startswith(("\n", "\r\n"))):
        raise ValueError("RepoBrain markers must be on separate lines.")
    return prefix + suffix.removeprefix("\r").removeprefix("\n"), True


def _shell_hook(text: str, rb: str, staged: bool, uninstall: bool, disabled: bool) -> str:
    start, end = f"# {_TAG}:start", f"# {_TAG}:end"
    generated = "#!/bin/sh\n# repobrain:generated-shell\n"
    original, managed = _strip_block(text, start, end)
    if managed:
        original = original.removeprefix(generated)
    if uninstall:
        return original
    header, body = generated, original
    if original.startswith("#!"):
        first, newline, body = original.partition("\n")
        if not newline or not _SHELL.fullmatch(first):
            raise ValueError("Unexpected pre-commit interpreter. Left it untouched.")
        header = first + newline
    check = (
        f"{rb} check-guardrails --staged"
        if staged
        else (
            "echo 'RepoBrain: --staged unavailable, checking the working tree.' >&2\n"
            f"{rb} check-guardrails"
        )
    )
    # Adding the execute bit must not activate a previously disabled script.
    stop = "exit 0 # repobrain:disabled-user-hook\n" if disabled else ""
    return (
        f"{header}{start}\n"
        f"if [ ! -x {rb} ]; then\n"
        "  echo 'RepoBrain executable missing. Re-run rb install-hooks --git.' >&2\n"
        "  exit 1\nfi\n"
        f"{check} || exit $?\n{stop}{end}\n{body}"
    )


def _codex(text: str, rb: str, uninstall: bool) -> str:
    start, end = f"<!-- {_TAG}:start -->", f"<!-- {_TAG}:end -->"
    original, _ = _strip_block(text, start, end)
    if uninstall:
        return original
    return (
        f"{start}\n"
        "Use the absolute commands below in place of bare rb or rb-context commands. "
        "Run them from the repository root and set task to the current task description. "
        "If the executable check fails, stop and rerun `rb install-hooks --codex` from the active environment.\n"
        "```sh\n"
        f"test -x {rb} || exit 1\n"
        f'{rb} context --task "$task" --json\n'
        f"{rb} check-guardrails\n"
        "```\n"
        "Run the guardrail check before handoff and resolve failures.\n"
        f"{end}\n{original}"
    )


def _unique_object(pairs: list[tuple]) -> dict:
    result = dict(pairs)
    if len(pairs) != len(result):
        raise ValueError("Duplicate keys in Claude settings.")
    return result


def _claude(text: str | None, rb: str, uninstall: bool) -> str | None:
    settings = {} if text is None else json.loads(text, object_pairs_hook=_unique_object)
    if not isinstance(settings, dict) or not isinstance(settings.get("hooks", {}), dict):
        raise TypeError("Expected a Claude settings object with a hooks object.")
    hooks = settings.setdefault("hooks", {})
    groups = hooks.get("PostToolUse", [])
    if not isinstance(groups, list):
        raise TypeError("Expected a PostToolUse array.")
    if not uninstall and settings.get("disableAllHooks"):
        raise ValueError("Claude settings disable all hooks.")
    tag = f" # {_TAG}"
    command = f'{rb} check-guardrails --workspace "${{CLAUDE_PROJECT_DIR:?}}" >&2 || exit 2{tag}'
    wanted = {"matcher": _MATCHER, "hooks": [{"type": "command", "command": command}]}
    updated = []
    for group in groups:
        if not isinstance(group, dict) or not isinstance(group.get("hooks"), list):
            raise TypeError("Expected each PostToolUse entry to contain a hooks array.")
        keep = [
            item
            for item in group["hooks"]
            if not (
                isinstance(item, dict)
                and item.get("type") == "command"
                and str(item.get("command")).endswith(tag)
            )
        ]
        if len(keep) == len(group["hooks"]):
            updated.append(group)
        elif keep:
            updated.append({**group, "hooks": keep})
    if not uninstall:
        updated.append(wanted)
    if updated == groups:
        return text
    if updated:
        hooks["PostToolUse"] = updated
    else:
        del hooks["PostToolUse"]
        if not hooks:
            del settings["hooks"]
    return (
        json.dumps(settings, ensure_ascii=False, indent=2, allow_nan=False) + "\n" if settings else None
    )


@dataclass(frozen=True)
class _Change:
    root: Path
    path: Path
    content: str | None
    mode: int
    action: str
    backup: Path | None = None

    def apply(self) -> None:
        if self.action == "unchanged":
            return
        _validate_path(self.root, self.path)
        if self.backup:
            _validate_path(self.root, self.backup)
            if self.action == "restored":
                os.replace(self.backup, self.path)
                return
            # Hard linking preserves the original even if installation is
            # interrupted before the atomic replacement, and cannot overwrite.
            os.link(self.path, self.backup)
        if self.content is None:
            self.path.unlink()
        else:
            atomic_write_text(self.path, self.content, newline="", mode=self.mode)


def _git_plan(
    root: Path, path: Path, old: str | None, mode: int, rb: str, staged: bool, uninstall: bool
) -> _Change:
    text = old or ""
    managed = f"# {_TAG}:start" in text
    executable = os.name == "nt" or bool(mode & stat.S_IXUSR)
    disabled = (
        "# repobrain:disabled-user-hook" in text if managed else old is not None and not executable
    )
    backup = path.with_name(path.name + ".repobrain-user")
    save = None
    if managed and _DELEGATE in text:
        _validate_path(root, backup)
        if not backup.is_file() or not text.endswith(_DELEGATE):
            raise ValueError("Missing original pre-commit or modified delegate. Left it untouched.")
        if uninstall:
            if _shell_hook(text, rb, staged, True, disabled) != _DELEGATE:
                raise ValueError("Unexpected user content around the pre-commit delegate.")
            return _Change(root, path, None, mode, "restored", backup)
    elif not uninstall and (
        "\0" in text
        or re.search(r"[\udc80-\udcff]", text)
        or (text.startswith("#!") and not _SHELL.fullmatch(text.partition("\n")[0]))
    ):
        if managed or backup.exists() or backup.is_symlink():
            raise ValueError("Cannot safely save the existing pre-commit hook.")
        save, text = backup, _DELEGATE
    content = _shell_hook(text, rb, staged, uninstall, disabled)
    if uninstall:
        if not managed:
            return _Change(root, path, old, mode, "unchanged")
        if not content and not disabled:
            return _Change(root, path, None, mode, "removed")
        return _Change(root, path, content, mode & ~stat.S_IXUSR if disabled else mode, "updated")
    if old == content and executable:
        return _Change(root, path, old, mode, "unchanged")
    return _Change(
        root, path, content, mode | stat.S_IXUSR, "created" if old is None else "updated", save
    )


def _plan(root: Path, target: str, rb: str, staged: bool, uninstall: bool) -> _Change:
    if target == "git":
        root, path = _git_path(root)
    else:
        path = root / (".claude/settings.json" if target == "claude" else "AGENTS.md")
    try:
        # A native Git hook may be a binary. Only shell text is rewritten.
        old = _read_template(root, path).decode(
            "utf-8", "surrogateescape" if target == "git" else "strict"
        )
        mode = stat.S_IMODE(path.stat().st_mode)
    except FileNotFoundError:
        old, mode = None, 0o600
    if target == "git":
        return _git_plan(root, path, old, mode, rb, staged, uninstall)
    if target == "claude":
        try:
            content = _claude(old, rb, uninstall)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"Invalid {path}: {exc}") from exc
    else:
        content = _codex(old or "", rb, uninstall) or ("" if old == "" else None)
    if old == content:
        action = "unchanged"
    elif content is None:
        action = "removed"
    else:
        action = "created" if old is None else "updated"
    return _Change(root, path, content, mode, action)


def _runner() -> str:
    path = resolve_rb()
    if not path:
        raise ValueError("Cannot find an executable rb. Install the CLI in the active environment.")
    value = path.as_posix()
    if redact_secrets(value) != value or any(c in value for c in "\n\r"):
        raise ValueError("Cannot safely embed the rb executable path.")
    return value


def install_hooks(
    root: Path, targets: list[str], *, staged: bool, uninstall: bool, dry_run: bool
) -> dict:
    if not root.is_dir():
        raise ValueError(f"Workspace is not a directory: {root}")
    if not targets:
        raise ValueError("Select --git, --claude, --codex or --all.")
    executable = None if uninstall else _runner()
    plans = {
        target: _plan(root, target, shlex.quote(executable or ""), staged, uninstall)
        for target in targets
    }
    if not dry_run:
        for plan in plans.values():
            plan.apply()
    return {
        "dry_run": dry_run,
        "uninstall": uninstall,
        "executable": executable,
        "git_check": ("staged" if staged else "working_tree")
        if "git" in plans and not uninstall
        else None,
        "hooks": {
            name: {"path": redact_secrets(p.path), "action": p.action} for name, p in plans.items()
        },
    }


def enforcement_readiness(root: Path, *, staged: bool) -> dict:
    report = {"rb_on_path": shutil.which("rb") is not None, "staged_supported": staged}
    errors = {}
    for target, field in _READINESS.items():
        try:
            plan = _plan(root, target, shlex.quote(_runner()), staged, False)
            report[field] = plan.action == "unchanged"
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            report[field] = False
            errors[target] = redact_secrets(exc)
    if errors:
        report["errors"] = errors
    return report
