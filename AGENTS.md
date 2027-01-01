# Working on RepoBrain

Start with [ARCHITECTURE.md](ARCHITECTURE.md) for the data flow and directory map.
These rules apply to Codex, Claude Code, Cursor, Windsurf and other coding agents
working on RepoBrain itself.

**No hard blocking.** Pitfalls are soft advisory context only. Show the relevant
source, what went wrong and a practical way to avoid it. Never turn a match or
a recurrence into a veto on edits, commits, merges or CI. Check the current code
before acting on a reminder.

## Six core commands

| Command | When to use it |
| --- | --- |
| `rb init` | Preview optional IDE files with `rb init . --dry-run`. Existing repos can skip setup. |
| `rb refresh` | Index a clean Git commit. Use `--scan-only` for a first build without a model. |
| `rb context` | Find local evidence before editing. Try `rb context --anchor ensure_clean_worktree`. |
| `rb ask` | Ask the configured model for an explanation with source references. |
| `rb pitfall` | Use `add` to save a lesson tied to production code, `list` to review it or `extract` to preview lessons from Git fixes. |
| `rb doctor` | Check engine installation, backend selection and knowledge health locally. |

## Choose the owning module

- **CLI** — `cli/src/rb_cli/cli.py` registers commands. The adjacent `commands/`
  package handles flags, engine calls and output.
  Edit `cli/src/rb_cli/templates/` and `host_adapters.py` for generated host
  instructions. Root agent files govern this checkout. Test in `cli/tests/`.
- **Engine** — `engine/repobrain_engine/_cli_entry.py` handles engine commands.
  Under `engine/repobrain_engine/hub/`, start at `refresh_pipeline.py`,
  `context_pipeline.py`, `ask_pipeline.py` or `living_knowledge.py`.
  Keep shared behavior here. Test in `engine/tests/`.
- **MCP** — edit `engine/repobrain_engine/hub/mcp_server.py` for tools served
  by `rb-mcp` and `engine/repobrain_engine/mcp_client.py` for outbound connections.
  Reuse the same engine paths as the CLI.
- **Project changes** — consult [the backlog](docs/OPTIMIZATION_AUDIT.md) as
  needed. Follow [OpenSpec](openspec/AGENTS.md) for major architecture changes
  and [VERSIONING.md](VERSIONING.md) for runtime changes after a release tag.

## Implementation rules

- Keep modules focused and under 350 lines. Start with a one-line module
  docstring. Type public functions and prefer one explicit execution path.
- Surface unavailable runtimes, sandbox failures and model errors clearly.
  Never silently downgrade, swallow exceptions or fabricate knowledge.
  Mark failed refresh stages or groups `failed` and leave no placeholder Markdown.
- Use `repobrain_engine.hub._utils.run_git` for Git. For text subprocesses,
  specify `encoding="utf-8", errors="replace"` on all platforms.
- Redact credentials with `repobrain_engine.hub._utils.redact_secrets` before
  logging or saving output. Use `atomic_write_text` and `atomic_write_json`
  from `repobrain_engine.hub.storage` for state and artifacts. Use OS file locks.
- In long-lived processes such as `rb-mcp`, pass request settings explicitly
  or via `ContextVar`. Never mutate process-wide `os.environ` per request.

## Verify before finishing

Add focused tests for changes in behavior. Run from the repository root in a
[development environment](ARCHITECTURE.md#verify-from-the-repo-root).

```bash
pytest engine/tests/ cli/tests/
ruff check engine/ cli/ scripts/
python scripts/check_repo_contract.py
```
