# Change: Give coding agents scoped multi-repository evidence

## Why
Agents currently have to issue independent questions, and an MCP client can
override an explicit checkout. A project needs one bounded evidence response
that preserves each Git history and shows incomplete coverage.

## What Changes
- Add a read-only rb-context entry point, matching MCP access and a discovery skill.
- Maintain a per-generation contract index. Expand exact matches and analyze
  affected consumers across HTTP, RPC and event boundaries.
- Provide per-checkout project status and bounded refresh. Correct root selection,
  shortlog input handling and empty identifier matches.

## Impact
Engine, CLI, plugins, optional templates and release checks. The existing
single-repository ask and refresh contracts continue to work.
