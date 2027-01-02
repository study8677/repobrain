# Changelog

## Unreleased

- Print the whole `rb doctor` report when its output is redirected or piped on
  Windows. That output used the ANSI code page (often cp1252), which has no ✓,
  ✗ or ⚠, so the report stopped at its first line with `'charmap' codec can't
  encode character`. `rb doctor` now writes UTF-8 there. When the caller chooses an
  encoding through `PYTHONIOENCODING`, it keeps that encoding and prints `?` for
  the marks it cannot encode. Other commands are unchanged.
- Keep the full pytest node ID in captured failures when a parameter contains
  ` - `, such as `test_title[Budget - Q1]`. Such failures used to be cut at the
  separator and merged into one. When two modules have a test of the same name,
  a traceback is linked to the module it names; if it names neither or both, the
  source location is left out (#516).
- Continue a `context.v2` query past a source line that is too long for the
  largest budget, such as a match in a minified bundle. The query used to end
  with "Increase --budget" even at the maximum, and the evidence after that line
  could not be reached. The row stays counted in `omitted`, and a limitation
  says that evidence was left out.
- Document `RB_HOST_INLINE_MAX_CHARS` as a budget in on-disk bytes, not
  characters: in UTF-8 a CJK character often takes three bytes. The default `0`
  turns off the inline shortcut for several knowledge documents, while a single
  document still skips routing. The behavior is unchanged (#377).
- Index JavaScript files with kebab-case names such as `user-service.js`
  and `auth-middleware.js`. A last word of 6 to 10 letters was taken for a
  bundler content hash, so these files were left out of refresh. Existing
  generations are rebuilt on the next refresh, even at the same Git commit.
- Keep `AGENTS.md`, `CONTEXT.md` and conventions in the `rb-ask` context when
  `structure.md` is larger than `RB_ASK_CONTEXT_MAX_CHARS`, and later memory files
  when an earlier one does not fit. Such a source used to end the selection. The
  first one is now truncated into the space that is left, a warning names every
  incomplete source, and bytes that are not UTF-8 no longer stop the command.
- Limit `get_context` and `rb-context` to three recurring pitfalls across all
  repositories. Pitfalls seen once stay stored but no longer take their place;
  authorized guardrails and freshness warnings are not limited (#491).
- Apply a literal Flask `Blueprint(url_prefix=...)` to the routes of that
  blueprint in `rb-context`, as `APIRouter(prefix=...)` already does. Routes of
  a blueprint with a dynamic `url_prefix` are left out.
- Read the Go module path without a trailing comment or quotes on the `module`
  line of `go.mod`, such as `// Deprecated: ...`, so that imports of the
  module's own packages resolve.
- Rank a definition above calls that share a line with another declaration, such
  as `const result = computeTotal(order)`. Only the declared name gets the
  definition bonus (#461).
- Show non-ASCII paths as written in Git-backed code search, diffs and the
  recently modified files, instead of quoted octal escapes.
- Keep the first evidence, link or impact row in a `context.v1` response when it
  fits the budget exactly, instead of charging it for a separator (#381).
- Recognize trailing line comments on Go import-block delimiters without
  dropping imports or treating later quoted strings as imports (#362).
- Ignore JavaScript/TypeScript entry-point guards that only appear in comments
  or strings when marking `main` as an entry point (#374).
- Ignore checkout ancestor directory names when classifying test files in
  module loading (#376).

- Engine and plugins 0.6.0, CLI 3.0.0. When upgrading from CLI 2.x,
  see the [command migration table](cli/README.md#upgrading-from-cli-2x)
  for replacements and retired commands. Opt into model analysis with
  `rb-refresh --facts`. Retrieve it locally with `rb-context "task"` or
  MCP `get_context` using `schema="context.v2"`. Existing option-only
  queries keep the `context.v1` response. Project MCP stays read-only.
- Add bounded project evidence with version checks, independent review of
  behavioral rules, structured coverage, scope-bound continuations and
  explicit `rb-ask --project` answers. See [usage](docs/en/AGENT_CONTEXT.md).
- Isolate backend credentials per request, redact diagnostic output, reject
  invalid concurrency and propagate missing document coverage. Unify group
  execution and publication across refresh modes and report unmetered attempts.
- Invalidate old structural caches when extraction rules change. Keep scan-only
  refresh from displacing full knowledge through any entry point.
- Restrict refresh source grouping and scan excerpts to the chosen Git tree.
  A single-checkout `--facts` command cannot start neighboring model builds
  through a discovered manifest.
- `rb doctor` now runs offline unless `--check-provider` is requested. The CLI
  reads dotenv files using the same syntax as the engine.

- `rb-context` traces a same-file `const send = (url, init) => fetch(url, init)`
  wrapper called with a literal route, as a candidate like a direct `fetch`.
  Other, imported, shadowed or reassigned helpers stay unresolved.
- Add model-free `rb-context`, a coding-agent skill, scoped project manifests,
  batch refresh/status, static HTTP, gRPC and event evidence and impact tracing.
- Pin explicit MCP roots, isolate request settings and avoid waiting for stdin
  during shortlog scans. Reject empty identifier matches in direct retrieval.

- `/rb-setup` ignores `.env` and `.repobrain/` through the local Git exclude
  file instead of editing `.gitignore`.
- `rb doctor` accepts `RB_HOST_RUNNER=generic` with `RB_HOST_COMMAND`.
- Ask can use complete knowledge generated with a different model or host
  command. Refresh and resume still require the original configuration to match.
- Select completed local knowledge by Git commit when switching branches or
  returning to an older commit. Refresh reuses exact versions without model
  calls and updates from a compatible ancestor, preserving other versions.
- Questions allow staged, unstaged and untracked edits. Ask pins exact knowledge
  or a compatible ancestor, supplies bounded current-source changes to answer
  agents, and treats saved knowledge as historical background. Knowledge is not
  regenerated by asking. A checkout during answering still requires a retry.
- Legacy Git knowledge may also use an ancestor commit marker; unrelated sibling
  versions remain ineligible. Refresh still requires a clean worktree.
- The ask `read_file` tool reports a reversed range, a start line past the end
  of the file (with the file's line count) and an empty file, instead of
  returning a header such as `lines 500-499 of 1`.
- MCP tool discovery follows `nextCursor`, so tools after the first
  `tools/list` page of a paginated server are no longer dropped.
- Add an offline example, `docs/examples/pr_review_impact_summary.py`, that
  turns `rb-context` JSON into a Markdown PR review impact summary. It reports
  missing coverage metadata as unknown and reminds readers that empty impact
  results need `--impact`.

## Engine / plugins 0.4.0 and CLI 2.1.0

This release changes the default knowledge refresh behavior. Run `rb-refresh`
(or `rb refresh`) for the first build, subsequent committed changes, and retrying
an interrupted task. The engine chooses a complete first build, a matching
resume, an incremental update, or an already-current no-op. Use `--full` to
force a new complete rebuild. `--workspace` still defaults to the current
project directory, and refresh still requires a clean Git worktree.

Breaking changes:

- Removed refresh flags `--quick` and `--failed-only`; they now fail argument
  parsing. Replace either invocation with `rb-refresh`.
- `refresh_pipeline(workspace, *, full=False)` replaces the old refresh mode
  arguments. MCP `refresh_project(full=False)` and tool
  `refresh_filesystem(workspace=".", full=False)` use the same automatic policy.
  Removed `quick` arguments are rejected.
- Failed full builds retain progress and generated documents for a matching
  retry. Incompatible legacy interrupted records are replanned. Existing usable
  generations stay active until the new generation completes.

`rb-ask` remains read-only. Its stale-knowledge reminder now suggests
`rb-refresh`. `rb-init` scaffolding modes are unchanged. A legacy scan-only
knowledge directory receives a complete first build automatically; corrupt
modern baseline records produce an error with a `--full` recovery hint.
