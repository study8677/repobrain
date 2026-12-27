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

Use an existing file for the anchor. The log commands validate anchors even
in previews. Automatic matching combines normalized words, CJK bigrams,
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
backreferences or searches exceeding 50 ms per line. Use `rb doctor` to
identify patterns that need revision. A living knowledge file must be
a regular file of at most 10,000,000 bytes. Doctor reports truncated
results after 100 errors per file or 10,000 duplicate comparisons.
Repair invalid records before migrating.
Schema v1 remains readable. Migration and writes that upgrade legacy files
first save timestamped originals in `.repobrain/backups/`. Each file is
replaced atomically. Repeating a completed migration creates no backups.
