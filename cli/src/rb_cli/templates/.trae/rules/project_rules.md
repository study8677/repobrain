# Trae bootstrap rules

Authoritative behavior rules live in `AGENTS.md` at the project root. Read it
first, then check relevant artifacts as needed in `.repobrain/` (`conventions.md`,
`structure.md`, `decisions/log.md`, `memory/`).

## Locate code across modules and repositories

When tracing behavior or assessing a change with unclear scope, prefer
`rb-context` with one or more `--anchor` values. Check partial results and
verify relevant files directly. Local edits in known files can proceed
without a query. See `AGENTS.md` for project scope and optional model Q&A.
