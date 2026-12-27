# Contributing

Thanks for improving RepoBrain. The project direction is a repository
knowledge engine first; plugins, MCP, and templates are delivery paths around
that core.

## Before You Start

1. Read `README.md` and `VERSIONING.md`.
2. For behavior changes, add or update focused tests.
3. Keep docs aligned when you change install flows, environment variables,
   supported Python versions, or plugin commands.

## Scope Policy

RepoBrain is a **project-level living rules, architectural decisions, and
anti-recurrence pitfall knowledge layer** (项目级活规则、架构决策与防复发踩坑知识层).
It is NOT a full-language static analysis compiler or LSP.

- Long-tail hand-written regex patches for single-framework or niche syntax
  variants (in `context_extraction.py` and hand-written regex adapters) are
  frozen. Do not submit new ones.
- Parsing work should converge onto
  `engine/repobrain_engine/hub/language_adapters/treesitter_adapter.py`.

## Local Setup

```bash
python3 -m venv venv
source venv/bin/activate
pip install -e ./cli -e './engine[dev]'
```

## Checks

Run the checks that match your change:

```bash
python scripts/check_repo_contract.py
pytest engine/tests cli/tests
```

For Docker changes:

```bash
docker compose config --quiet
docker build -t repobrain-local .
docker build -f Dockerfile.sandbox -t repobrain-sandbox-local .
```

## Versioning

Engine, CLI, and plugin versions may advance independently. Plugin metadata must
stay aligned across Claude Code, Claude marketplace, and Codex manifests. See
`VERSIONING.md` before changing versions.

## Pull Requests

Use a narrow scope. Explain the user-visible contract you changed, list the
checks you ran, and call out any skipped checks with the reason.
