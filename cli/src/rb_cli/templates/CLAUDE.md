# CLAUDE.md

Claude Code bootstrap file.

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

<!-- repobrain:living-knowledge:start -->
## RepoBrain living knowledge

- Start with `rb-context` for local evidence when the scope is unclear. Check project rules, pitfalls and decisions against the current source. Review drift warnings and treat expired entries as historical.
- Use `rb-ask` when a model-generated answer is requested.
- Never generate KB docs for test files. Do not log test-only failures or fixture changes as pitfalls, rules, or decisions.
- Record a verified production failure and its prevention with `rb log-pitfall`. Anchor it to the affected production code.
- Save an architectural choice and its rationale with `rb log-decision`. Preview either log command with `--dry-run`.
- Run `rb check-guardrails` before handing off changes. Report violations and review warnings.
<!-- repobrain:living-knowledge:end -->
