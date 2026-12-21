# Context Index

This file is a quick index, not a behavioral rulebook.

## Authoritative Rules
- `AGENTS.md` is the single source of truth for agent behavior.

## Source Evidence
- `rb-context "task description" --impact` reads published analysis and current source locally. Check coverage and limitations.
- `rb-context --anchor "$symbol"` looks up a code identifier.
  Multiple anchors can share one query.
- A workspace-local `.repobrain/project.json` or an explicitly trusted
  `--project` manifest scopes queries across checkouts. Use `--impact` for
  potential consumers and `--expand` to inspect returned references.
- Check repository states, `partial` and omitted counts before relying on a
  result. Local lookup works without a model or a prior refresh.

## Dynamic Project Context
For versioned knowledge, `.repobrain/current.json` identifies the active
generation in `.repobrain/generations/`. Legacy artifacts may live directly
under `.repobrain/`. Read only relevant files available in the chosen version.

- `conventions.md` for project conventions.
- `structure.md` for a code map.
- `knowledge_graph.md` for relationship context (if present).
- `.repobrain/decisions/log.md` for architectural decisions.
- `.repobrain/memory/` for historical traces and findings.

## Optional Context
- `mission.md` for high-level project intent.
- `.context/` for additional injected documentation.
