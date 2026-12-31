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
import tempfile
from contextlib import nullcontext
from dataclasses import dataclass
from pathlib import Path

from repobrain_engine.hub._utils import redact_secrets, run_git
from repobrain_engine.hub.guardrail_coverage import (
    CoverageSummary,
    RuleCoverageRecord,
    compute_guardrail_gate_outcome,
    summarize_coverage,
)
from repobrain_engine.hub.living_knowledge import _store_lock
from repobrain_engine.hub.storage import atomic_write_text

from rb_cli.host_adapters import _read_template, _validate_path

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


def _check_command(rb: str, options: str = "") -> str:
    # Pin the interpreter too. Git and editor PATHs often omit the active venv.
    python = shlex.quote(_safe_path(Path(sys.executable)))
    script = shlex.quote(_safe_path(Path(__file__)))
    return f"{python} {script} {rb} check-guardrails{options} --require-rules --json"


def _validate_rule_coverage(details: object, summary: CoverageSummary, files: int) -> None:
    """Cross-check a claimed pass against the individual scanner receipts."""
    if not isinstance(details, list) or len(details) != summary.total_active_rules:
        raise ValueError("Expected one coverage record per active rule.")
    records = []
    seen = set()
    for item in details:
        if not isinstance(item, dict):
            raise TypeError("Expected a rule coverage object.")
        backends = item.get("actual_backends_used")
        if not isinstance(backends, list) or not all(isinstance(b, str) for b in backends):
            raise TypeError("Expected a list of backend names.")
        if not isinstance(item.get("skip_reasons", []), list):
            raise TypeError("Expected a list of skip reasons.")
        record = RuleCoverageRecord(**item)
        if not isinstance(record.rule_id, str) or not record.rule_id.strip() or record.rule_id in seen:
            raise ValueError("Expected distinct non-empty rule IDs.")
        seen.add(record.rule_id)
        counts = (record.applicable_files_count, record.evaluated_files_count, record.skipped_files_count)
        if (
            not isinstance(record.configured_matcher, str) or not record.configured_matcher.strip()
            or any(type(count) is not int for count in counts)
            or record.evaluated_files_count > files or record.skip_reasons
        ):
            raise ValueError(f"Inconsistent coverage for rule {record.rule_id}.")
        records.append(record)
    # checked_files counts distinct files, while the summary counts rule/file pairs.
    if summarize_coverage(records) != summary or summary.total_evaluated_files < files:
        raise ValueError("Rule coverage records contradict the coverage summary.")


def _run_check(command: list[str]) -> int:
    """Require positive coverage evidence before forwarding success to a host."""
    try:
        proc = subprocess.run(
            command, stdout=subprocess.PIPE, text=True, encoding="utf-8", errors="replace",
            check=False,
        )
    except OSError as exc:
        print(redact_secrets(f"Cannot run RepoBrain guardrails: {exc}"), file=sys.stderr)
        return 2
    try:
        report = json.loads(proc.stdout)
        if not isinstance(report, dict):
            raise TypeError("Expected a JSON object")
    except (json.JSONDecodeError, TypeError):
        print("RepoBrain guardrail check returned no valid JSON coverage report.", file=sys.stderr)
        return proc.returncode or 2

    if "error" in report:
        print(redact_secrets(report["error"]), file=sys.stderr)
        return proc.returncode or 2
    if not isinstance(report.get("warnings"), list) or not isinstance(report.get("violations"), list):
        print("Incomplete guardrail report. Expected warnings and violations.", file=sys.stderr)
        return proc.returncode or 2
    for warning in report["warnings"]:
        print(redact_secrets(f"Warning: {warning}"), file=sys.stderr)
    for violation in report["violations"]:
        print(redact_secrets(
            f"{violation['file']}:{violation['line']} [{violation['guardrail_id']}] "
            f"{violation['title']} ({violation['actual_backend']}) "
            f"{violation.get('prevention_rule') or violation.get('message', '')}"
        ), file=sys.stderr)
        if violation.get("snippet"):
            print(redact_secrets(f"  Snippet: {violation['snippet']}"), file=sys.stderr)
    if report["violations"]:
        return 1

    status = report.get("status")
    rules = report.get("checked_guardrails", 0)
    files = report.get("checked_files", 0)
    if (
        proc.returncode or report.get("exit_code") != 0 or report.get("passed") is not True
        or status not in ("PASS", "passed")
    ):
        print("Guardrails blocked. Check coverage and matcher backends.", file=sys.stderr)
        if status not in ("PASS", "passed"):
            print(redact_secrets(status), file=sys.stderr)
        return proc.returncode or 2
    if not isinstance(rules, int) or rules <= 0 or not isinstance(files, int) or files <= 0:
        print("Zero guardrail coverage. Check rule scopes and missing matcher backends.", file=sys.stderr)
        return 2
    if "coverage_summary" in report:
        try:
            summary = CoverageSummary(**report["coverage_summary"])
            outcome = compute_guardrail_gate_outcome([], summary, require_rules=True)
            if outcome["passed"] and "rule_coverage" in report:
                _validate_rule_coverage(report["rule_coverage"], summary, files)
        except (TypeError, ValueError) as exc:
            print(redact_secrets(f"Invalid per-rule coverage: {exc}"), file=sys.stderr)
            return 2
        if outcome["passed"] and summary.total_active_rules == rules:
            return 0
        for warning in outcome["warnings"]:
            print(redact_secrets(warning), file=sys.stderr)
    print("Cannot verify complete per-rule coverage. Check skipped rules and matcher backends.", file=sys.stderr)
    return 2


def _shell_hook(text: str, rb: str, uninstall: bool, disabled: bool) -> str:
    start, end = f"# {_TAG}:start", f"# {_TAG}:end"
    generated = "#!/bin/sh\n# repobrain:generated-shell\n"
    crlf_marker = "# repobrain:original-crlf\n"
    original, managed = _strip_block(text, start, end)
    if managed:
        original = original.removeprefix(generated)
        if start + "\n" + crlf_marker in text:
            original = original.replace("\r\n", "\n").replace("\n", "\r\n")
    if uninstall:
        return original
    # A CR in the shebang becomes part of the interpreter name on POSIX.
    # Normalize uniformly CRLF shell scripts only while the hook is installed.
    crlf = "\r\n" in original and "\n" not in original.replace("\r\n", "")
    if crlf:
        original = original.replace("\r\n", "\n")
    header, body = generated, original
    if original.startswith("#!"):
        first, newline, body = original.partition("\n")
        if not newline or not _SHELL.fullmatch(first):
            raise ValueError("Unexpected pre-commit interpreter. Left it untouched.")
        header = first + newline
    check = _check_command(rb, " --staged")
    # Adding the execute bit must not activate a previously disabled script.
    stop = "exit 0 # repobrain:disabled-user-hook\n" if disabled else ""
    return (
        f"{header}{start}\n{crlf_marker if crlf else ''}"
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
        f"{_check_command(rb)} || exit $?\n"
        "```\n"
        "Run the guardrail check before handoff. Stop on zero coverage, missing backends or violations.\n"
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
    check = _check_command(rb, ' --workspace "${CLAUDE_PROJECT_DIR:?}"')
    command = f"{check} >&2 || exit 2{tag}"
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
    if not settings:
        return None
    newline = "\r\n" if text and "\r\n" in text else "\n"
    rendered = json.dumps(settings, ensure_ascii=False, indent=2, allow_nan=False)
    return rendered.replace("\n", newline) + newline


@dataclass(frozen=True)
class _CodexOriginal:
    info: os.stat_result
    data: bytes

    def verify(self, root: Path, path: Path) -> None:
        try:
            data = _read_template(root, path)
            info = path.stat()
        except FileNotFoundError as exc:
            raise ValueError("AGENTS.md changed during hook removal. Retry uninstall.") from exc
        if not os.path.samestat(self.info, info) or self.info.st_mode != info.st_mode or self.data != data:
            raise ValueError("AGENTS.md changed during hook removal. Retry uninstall.")


@dataclass(frozen=True)
class _Change:
    root: Path
    path: Path
    content: str | None
    mode: int
    action: str
    backup: Path | None = None
    codex_original: _CodexOriginal | None = None

    def apply(self) -> None:
        if self.action == "unchanged":
            return
        _validate_path(self.root, self.path)
        if self.codex_original is not None:
            self._remove_codex_block(self.codex_original)
            return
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

    def _remove_codex_block(self, original: _CodexOriginal) -> None:
        original.verify(self.root, self.path)
        # Editors need not take our lock. Move the live file aside and verify
        # what we actually moved before discarding it or publishing a rewrite.
        directory = Path(tempfile.mkdtemp(prefix=".rb-codex-", dir=self.root))
        saved = directory / self.path.name
        updated = directory / "updated"
        try:
            if self.content is not None:
                atomic_write_text(updated, self.content, newline="", mode=self.mode)
            os.replace(self.path, saved)
            try:
                original.verify(self.root, saved)
                if self.content is not None:
                    # Both publication and recovery must refuse a new AGENTS.md.
                    os.link(updated, self.path)
            except (OSError, ValueError):
                try:
                    os.link(saved, self.path)
                except OSError as exc:
                    raise ValueError(
                        f"AGENTS.md changed or could not be restored. Original saved at {saved}."
                    ) from exc
                saved.unlink()
                raise
            saved.unlink()
        finally:
            updated.unlink(missing_ok=True)
            if not saved.exists():
                directory.rmdir()


def _git_plan(
    root: Path, path: Path, old: str | None, mode: int, rb: str, uninstall: bool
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
            if _shell_hook(text, rb, True, disabled) != _DELEGATE:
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
    content = _shell_hook(text, rb, uninstall, disabled)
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


def _plan(root: Path, target: str, rb: str, uninstall: bool) -> _Change:
    if target == "git":
        root, path = _git_path(root)
    else:
        path = root / (".claude/settings.json" if target == "claude" else "AGENTS.md")
    original = None
    try:
        # A native Git hook may be a binary. Only shell text is rewritten.
        data = _read_template(root, path)
        old = data.decode("utf-8", "surrogateescape" if target == "git" else "strict")
        info = path.stat()
        mode = stat.S_IMODE(info.st_mode)
        if target == "codex" and uninstall:
            original = _CodexOriginal(info, data)
    except FileNotFoundError:
        old, mode = None, 0o600
    if target == "git":
        return _git_plan(root, path, old, mode, rb, uninstall)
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
    return _Change(root, path, content, mode, action, codex_original=original)


def _safe_path(path: Path) -> str:
    value = path.absolute().as_posix()
    if redact_secrets(value) != value or any(c in value for c in "\n\r"):
        raise ValueError("Cannot safely embed the hook runner path.")
    return value


def _runner() -> str:
    path = resolve_rb()
    if not path:
        raise ValueError("Cannot find an executable rb. Install the CLI in the active environment.")
    return _safe_path(path)


def install_hooks(
    root: Path, targets: list[str], *, uninstall: bool, dry_run: bool
) -> dict:
    if not root.is_dir():
        raise ValueError(f"Workspace is not a directory: {root}")
    if not targets:
        raise ValueError("Select --git, --claude, --codex or --all.")
    executable = None if uninstall else _runner()
    with _store_lock(root) if "codex" in targets and not dry_run else nullcontext():
        plans = {
            target: _plan(root, target, shlex.quote(executable or ""), uninstall)
            for target in targets
        }
        if not dry_run:
            for plan in plans.values():
                plan.apply()
    return {
        "dry_run": dry_run,
        "uninstall": uninstall,
        "executable": executable,
        "git_check": "staged" if "git" in plans and not uninstall else None,
        "hooks": {
            name: {"path": redact_secrets(p.path), "action": p.action} for name, p in plans.items()
        },
    }


def enforcement_readiness(root: Path) -> dict:
    report = {"rb_on_path": shutil.which("rb") is not None, "staged_supported": True}
    errors = {}
    for target, field in _READINESS.items():
        try:
            plan = _plan(root, target, shlex.quote(_runner()), False)
            report[field] = plan.action == "unchanged"
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            report[field] = False
            errors[target] = redact_secrets(exc)
    if errors:
        report["errors"] = errors
    return report


if __name__ == "__main__":
    raise SystemExit(_run_check(sys.argv[1:]))
