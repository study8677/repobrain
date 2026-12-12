# CLAUDE.md

Claude Code bootstrap file.

Authoritative behavior rules live in `AGENTS.md`.

Before acting:
1. Read `AGENTS.md`.
2. As needed, read available context from `.repobrain/` (`conventions.md`, `structure.md`, decisions, memory).

## Locate code across modules and repositories

When tracing behavior or assessing a change with unclear scope, prefer
`rb-context` with one or more `--anchor` values. Check partial results and
verify relevant files directly. Local edits in known files can proceed
without a query. See `AGENTS.md` for project scope and optional model Q&A.
