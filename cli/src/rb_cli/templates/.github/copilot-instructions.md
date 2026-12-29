# GitHub Copilot bootstrap instructions

Authoritative behavior rules live in `AGENTS.md`.

Before acting:
1. Read `AGENTS.md`.
2. As needed, read available context from `.repobrain/` (`conventions.md`, `structure.md`, decisions, memory).

## Locate code across modules and repositories

When tracing behavior or assessing a change with unclear scope, prefer
`rb-context "task description" --impact` for local, source-linked evidence.
Use `--anchor` for exact symbols. Check coverage, limitations and current
files before relying on model interpretations. Local edits in known files can proceed
without a query. See `AGENTS.md` for project scope and optional model Q&A.

Never generate KB docs for test files. Do not log test-only failures or fixture changes as pitfalls, rules, or decisions.
