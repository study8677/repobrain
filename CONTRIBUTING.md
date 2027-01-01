# Contributing

RepoBrain helps coding agents find source evidence and learn from past mistakes.
Plugins, MCP and editor templates share the same knowledge engine.

## Before You Start

1. Read the [architecture map](ARCHITECTURE.md) and [development rules](AGENTS.md).
2. For behavior changes, add or update focused tests.
3. Keep docs aligned when you change install flows, environment variables,
   supported Python versions, or plugin commands.

## Scope Policy

Keep project rules, decisions and pitfalls tied to source evidence. Pitfalls
are advisory. They must never block edits, commits or merges. Full compiler
and language server features are outside the scope of this project.

- Long-tail hand-written regex patches for single-framework or niche syntax
  variants (in `context_extraction.py` and hand-written regex adapters) are
  frozen. Do not submit new ones.
- Parsing work should converge onto
  `engine/repobrain_engine/hub/language_adapters/treesitter_adapter.py`.

## Local Setup

```bash
python3 -m venv venv
source venv/bin/activate
python -m pip install -e ./cli -e './engine[dev]' ruff
```

## Checks

Run these checks from the repository root.

```bash
pytest engine/tests/ cli/tests/
ruff check engine/ cli/ scripts/
python scripts/check_repo_contract.py
```

Docker changes also need both images and the Compose configuration checked.

```bash
docker compose config --quiet
docker build -t repobrain-local .
docker build -f Dockerfile.sandbox -t repobrain-sandbox-local .
```

## Versioning

The engine and plugin manifests share a version. The CLI advances independently.
See [VERSIONING.md](VERSIONING.md) before changing versions.

## Pull Requests

Use a narrow scope. Explain the user-visible contract you changed, list the
checks you ran, and call out any skipped checks with the reason.
