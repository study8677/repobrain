# RepoBrain for Claude Code

Read [AGENTS.md](AGENTS.md) for development rules and
[ARCHITECTURE.md](ARCHITECTURE.md) for data flow and ownership.

**No hard blocking.** Pitfalls are soft advisory context only. Check the cited
source, explain the risk and let the developer decide. Never use a pitfall to
block an edit, commit, merge or CI run. Report real runtime failures explicitly.

## Six core commands

- `rb init` installs optional IDE files. Preview with `rb init . --dry-run`.
- `rb refresh` indexes a clean Git commit. Use `--scan-only` for a model-free build.
- `rb context` returns local source evidence. Try `rb context --anchor ensure_clean_worktree`.
- `rb ask` uses the configured model for answers with source references.
- `rb pitfall` manages advisory lessons. Use `add`, `list` or `extract`.
- `rb doctor` checks local installation, configuration and knowledge health.

## Edit and verify

- **CLI** — `cli/src/rb_cli/cli.py` for registration, `commands/` for command handling, `templates/` and
  `host_adapters.py` in the same package for IDE instructions.
- **Engine** — `engine/repobrain_engine/hub/` for `refresh_pipeline.py`,
  `context_pipeline.py`, `ask_pipeline.py` and `living_knowledge.py`.
- **MCP** — `engine/repobrain_engine/hub/mcp_server.py` serves tools.
  `engine/repobrain_engine/mcp_client.py` connects to external servers.

Keep modules focused and under 350 lines with a one-line module docstring.
Add regression tests in the owning package. Run from the repository root.

```bash
pytest engine/tests/ cli/tests/
ruff check engine/ cli/ scripts/
python scripts/check_repo_contract.py
```

<!-- OPENSPEC:START -->
# OpenSpec Instructions

These instructions are for AI assistants working in this project.

Always open `@/openspec/AGENTS.md` when the request:
- Mentions planning or proposals (words like proposal, spec, change, plan)
- Introduces new capabilities, breaking changes, architecture shifts, or big performance/security work
- Sounds ambiguous and you need the authoritative spec before coding

Use `@/openspec/AGENTS.md` to learn:
- How to create and apply change proposals
- Spec format and conventions
- Project structure and guidelines

Keep this managed block so 'openspec update' can refresh the instructions.

<!-- OPENSPEC:END -->
