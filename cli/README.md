# RepoBrain CLI

Lightweight CLI for injecting RepoBrain context files and offline project
memory helpers into any repository. Install `engine/` as well when you need the
`rb-refresh`, `rb-ask`, and `rb-mcp` knowledge-engine runtime.

```bash
rb init <target_dir>
rb doctor --workspace <project>
```

Doctor runs offline. Use `rb doctor --check-provider` only to probe the
configured ask backend. It never launches a generic runner for a probe.

With the engine installed, `rb refresh --facts` uses the configured model to
build source-linked knowledge. Then `rb context "How does checkout work?"`
retrieves a local `context.v2` response. Add `--project shop.json` to both
commands for a trusted project. `rb ask "..." --project shop.json` explicitly
sends selected evidence to the invoking workspace's model.

For a source lookup without a published analysis, try
`rb context --task "fix living knowledge anchor drift" --json`. Multi-word
tasks match words in snake_case and camelCase, including adjacent pairs in
module names. When a production definition or call covers the query with
its module, the search favors those locations and matching local definitions.
Use `--anchor SYMBOL` for a literal identifier.

## Host checks

Install the CLI and engine in the same environment. From the project root,
preview the changes and select the integrations you use.

```bash
rb install-hooks --all --dry-run --json
rb install-hooks --git --claude --codex
rb diagnose --json
rb install-hooks --all --uninstall
```

- `--git` runs the check before any existing pre-commit shell commands.
  A non-shell script runs through a preserved `pre-commit.repobrain-user`
  file. Uninstall restores it. Git worktrees can share the same hooks
  directory. Review the reported path before installing.
- Git runs `check-guardrails --staged` against index blobs. Unstaged edits
  cannot hide a staged violation.
- `--claude` adds a `PostToolUse` check to `.claude/settings.json` for edits,
  writes and notebook edits. Failures go to stderr with exit code 2 so
  Claude can correct the edit.
- `--codex` adds instructions to `AGENTS.md` for checking the executable,
  retrieving context and checking guardrails. This is guidance. Use
  `--git` for an automatic commit check.

The integrations use the absolute path of the current `rb` executable.
Review machine-specific paths before sharing settings or instructions.
Rerun the installer after moving the environment. `rb diagnose --json`
reports `enforcement_readiness` separately from knowledge health, including
PATH visibility, staged support and whether each integration matches the
current runner. These checks do not measure rule coverage.

## Living rules and pitfalls

Run `rb init . --dry-run` to see which files would change. Remove `--dry-run`
to install or update the managed instructions for Codex, Claude Code, Cursor,
Windsurf and Cline. Keep custom instructions outside the RepoBrain markers.
Even `--force` preserves that text. It resets other templates.

With the engine installed, preview changes before recording them.

```bash
rb log-pitfall --title "Duplicate refund" --symptom "Retry pays twice" \
  --root-cause "Missing idempotency check" --rule "Validate the request key" \
  --anchor src/refunds.py --dry-run --json
rb log-decision "Store amounts in cents" "Avoid rounding errors" --dry-run
rb check-guardrails
rb doctor
rb migrate --dry-run
rb migrate
```

To find candidates from Git history without a model, run at a Git root or
select one with `-w`.

```bash
rb extract-pitfalls --since "30 days ago" --limit 100 --json
rb extract-pitfalls --write-drafts --dry-run
rb extract-pitfalls --write-drafts
```

The limit counts recent non-merge commits inspected (default 50, maximum
500). The extractor looks for corrective replacements in production
hunks with a fix or revert message, or an accompanying test change.
Drafts describe the forbidden expression and its replacement. A candidate
must accept both the corrected file and the current checkout. Test files,
deleted files, symlinks and binary diffs are excluded.

By default both the CLI and the single-workspace MCP tool `extract_pitfalls`
only preview drafts. CLI `--write-drafts` adds new commit IDs to
`.repobrain/pitfall_drafts.jsonl` and preserves previous reviews.
`--dry-run` always prevents writes. Drafts never count as recurrences or
appear in context. Review each proposal against its commit.

Use `rb log-mistake` to record the strongest correction from a specific
commit or diff. Both the CLI and MCP save advisory drafts. A saved draft
requires replay and explicit approval before it can block a change.

```bash
rb log-mistake --from-commit HEAD --dry-run --json
rb log-mistake --from-diff staged --test-failure "Expected 51 cents, got 50"
rb log-mistake --from-diff working --dry-run
```

Use local test output (including JUnit XML) or PR review comments to
capture incidents. Preview is the default. Include the corrective diff
in the same import to link observations by file and line. Repeating the
import preserves the original snapshots and occurrence count.

```bash
rb capture-failures --test-output pytest.log --source-id run-42
rb capture-failures --test-output junit.xml --review-comments comments.json \
  --from-diff staged --write-drafts --json
rb replay-candidate --id "$INCIDENT_ID" --clean-control clean.py
rb approve-candidate --id "$INCIDENT_ID" --approver "$REVIEWER"
```

Use the corrective diff's incident ID. Test and review observations alone
cannot become guardrails. Replay must match the original change, accept
the corrected snapshot and accept every optional clean control. Approval
rechecks the evidence and requires the current file to match the correction.

Python call bans use `ast_call`, including simple aliases. Argument-specific
changes and non-Python corrections use `regex`. If no matcher distinguishes
the fix, use `rb log-pitfall` to record the lesson in prose.

Anchor pitfalls and decisions to existing production files. Both log commands
discard test paths from mixed selections and reject test-only selections before
writing, including during `--dry-run`. If a failing test exposes a production
bug, record the defect and its prevention at the affected production code.
Keep test-only failures and fixture changes out of pitfalls, rules and decisions.

Automatic matching combines normalized words, CJK bigrams,
character trigrams and compatible source locations. Use a stable `--id` to
identify a specific record. Inspect `match_score` and `match_reason` in the
pitfall output to see why it matched.

Confidence starts at 0.65, rises to 0.85 on recurrence, then to 0.95 and 1.0.
It halves every 90 days since the last observation or decision update.
Engine callers can set `half_life_days`. Drift retains 40% of the decayed
score. Expired entries score zero. Automatic promotion requires two
observations, fresh sources and at least 0.75 confidence. An explicit
guardrail can graduate on the first fresh report. Review changed source
before refreshing SHA-256 anchors.

```bash
rb diagnose --strict --json
rb rebaseline --id refund-retry --dry-run
rb rebaseline --id refund-retry
rb rebaseline --all-stale --dry-run
```

`rb diagnose` is read-only. It reports record status counts, anchor changes,
missing files, schema versions and guardrail checks. By default a completed
report exits 0. Use `--strict` in CI to exit 1 on warnings or errors.

Diagnostics and rebaselining ignore test anchors in older mixed records.
A record anchored only to tests requires a production anchor before it can
be rebaselined.

Use `--kind pitfall` or `--kind decision` if IDs overlap. Rebaselining
checks all selected files, line ranges, quotes and symbols before writing.
Missing or broken anchors fail the batch. Unchanged records keep their
timestamps. After reviewing the preview, omit `--dry-run` to apply it.
The single-workspace MCP tool `rebaseline_anchors` defaults to a preview
and requires `dry_run=false` to write.

`rb doctor` reports store and host issues offline. The single-workspace
MCP tool `diagnose_living_knowledge` returns structured diagnostics.
Both MCP recording tools accept `dry_run=true` for a read-only preview.
Guardrail patterns are limited to 1,000 characters and globs to 4,096.
`rb check-guardrails` stops with an error for unsafe repetitions,
backreferences or searches exceeding 50 ms per file. Use `rb doctor` to
identify patterns that need revision. A living knowledge file must be
a regular file of at most 10,000,000 bytes. Doctor reports truncated
results after 100 errors per file or 10,000 duplicate comparisons.
Repair invalid records before migrating.
Schema v1 remains readable. Migration and writes that upgrade legacy files
first save timestamped originals in `.repobrain/backups/`. Each file is
replaced atomically. Repeating a completed migration creates no backups.

## Enforcing guardrails

Use `rb check-guardrails --staged --require-rules` before a commit. RepoBrain
loads the policy from the workspace's `.repobrain` store and reads changed
source files from the Git index. It checks added, copied, modified and
renamed files. `--path` narrows that set. Only selected index blobs
participate in anchor drift checks. Omit `--staged` to scan the working tree.

A violation exits 1. When no executable rules are enabled, including when
the store is absent, the report says `no_executable_guardrails` and
`passed` is false. The default exit code for this status is 0.
`--require-rules` (alias `--strict`) changes it to 2. Strict checks also
exit 2 for `uncovered_zero_files` (including an empty staged diff) or
`coverage_gap` when any rule lacks full coverage. A relaxed check with no
matching files exits 0 with `passed` false and a warning.

Use `--json` for `rule_coverage` and `coverage_summary`. File totals in the
summary count rule/file pairs. `checked_files` counts distinct evaluated
files. Each violation identifies its `matcher` and `actual_backend`.

A recurring pitfall needs an executable matcher to graduate. Prose alone
becomes an `advisory_reminder` on the second occurrence. To enable a
check, record the same ID with an explicit `--forbidden-regex` or quote
the forbidden call in the prevention rule, as in “Never call `round()`
on billing amounts.” RepoBrain derives an AST rule from quoted calls.
Case-sensitive pitfall patterns of the exact form `\bNAME\s*\(` also use
call matching, including those in older pitfall records. Set
`"matcher": "regex"` in a manual rule for literal regex semantics.

Manual rules in `.repobrain/guardrails.json` can use the following forms.

```json
{
  "schema_version": 2,
  "guardrails": [
    {
      "id": "billing-calls",
      "matcher": "ast_call",
      "forbidden_calls": ["round", "datetime.now"],
      "scope_glob": ["billing/**/*.py"]
    },
    {
      "id": "legacy-api",
      "matcher": "regex",
      "forbidden_regex": "\\blegacy_api\\s*\\(",
      "match_comments": false
    },
    {
      "id": "billing-tests",
      "matcher": "command",
      "command": ["python", "-m", "pytest", "tests/billing"]
    }
  ]
}
```

- `ast_call` checks every in-scope text file, including unknown extensions.
  The `universal_lexer` backend recognizes multiline calls. Python also
  uses `python_ast` to resolve aliases. AST checks compare dotted names by suffix, so `datetime.now`
  matches `dt.datetime.now()` after `import datetime as dt`. They track
  simple assignments and import aliases, ignore comments and literal
  text, and report the call line. Dynamic dispatch is outside this analysis.
- Existing `forbidden_regex` rules work without a `matcher` field. Regex
  checks use the same comment and string masking and support multiline
  matches. Set `match_comments` to true to search raw text, including strings.
- Commands run once per enabled rule in the workspace root with a
  60-second timeout. An argument list invokes the program directly. A
  string runs through the system shell. Only use `--run-commands` after
  reviewing the repository's commands. Skipped commands cause a coverage gap.
  A command can succeed in a relaxed check. Its process exit code alone
  cannot establish per-file coverage for strict checks. Run commands
  separately from `--staged` because they can read the working tree.
