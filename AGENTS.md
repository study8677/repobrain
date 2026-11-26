# AGENTS.md — RepoBrain Development Rules

## Core Principles
- Explicit is better than implicit; simple is better than complex.
- **Errors must never pass silently.** Do not add speculative fallbacks, fake placeholder documents, or broad `except Exception: pass / return None` blocks that hide real bugs or security downgrades.
- Prefer one clear execution path over layered legacy compatibility shims.

## Repository Layout
- `engine/repobrain_engine/`: Core knowledge engine (`rb-refresh`, `rb-ask`, `rb-mcp`).
- `cli/src/rb_cli/`: Thin CLI wrapper and IDE template injector (`rb`).
- `scripts/check_repo_contract.py`: Release, version-alignment, and documentation contract gate.
- `docs/OPTIMIZATION_AUDIT.md`: Active optimization backlog and progress tracker.

## Engineering Guardrails
- **No silent fail-open fallbacks**: Unsupported or unavailable runtimes (e.g. sandbox, host runner) and failed model calls must raise clear errors rather than silently degrading.
- **No fake knowledge artifacts**: Failed refresh stages/groups must be marked `failed` and leave no placeholder Markdown pretending to be analyzed knowledge.
- **Cross-platform safety (macOS / Linux / Windows)**:
  - Run Git commands through `repobrain_engine.hub._utils.run_git` (or pass `encoding="utf-8", errors="replace"` to any `subprocess.run(..., text=True)`).
  - Persist state/artifacts with `atomic_write_text` / `atomic_write_json` from `repobrain_engine.hub.storage`.
  - Use OS file locks instead of racy PID lock files.
- **Secret hygiene**: Redact credentials via the shared `repobrain_engine.hub._utils.redact_secrets` helper before logging or persisting outputs.
- **Concurrency & isolation**: Avoid mutating process-global `os.environ` per request inside long-lived processes (`rb-mcp`); use `ContextVar` or explicit config arguments.
- **Spec & version hygiene**: For major architectural changes, follow `openspec/AGENTS.md`. If runtime code changes after a release tag, keep versions aligned per `VERSIONING.md`.

## Required Verification Before Finishing
1. Run engine and CLI tests:
   ```bash
   pytest engine/tests/ cli/tests/
   ```
2. Run the repository contract check:
   ```bash
   python scripts/check_repo_contract.py
   ```
