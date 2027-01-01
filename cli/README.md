# RepoBrain CLI

Install the CLI and engine in the same Python environment. From this checkout,
run `pip install ./cli ./engine`. The CLI alone can initialize a project.

## Start a project

Run `rb init` in a project or pass a target directory. Use `--dry-run` to preview.
RepoBrain sets up `.repobrain/` and updates its sections in the instructions for
Codex, Claude Code, Cursor, Windsurf, Cline, Copilot and Trae. Text outside the
managed sections stays intact, even with `--force`. That flag resets other
templates.

Run `rb refresh --scan-only` from a clean Git checkout for a local index.
Use `rb refresh` for a configured knowledge build, `rb refresh --facts` for
source-linked model analysis or `rb refresh --status` to check freshness.

<a id="living-rules-and-pitfalls"></a>

## Vibe Coding in three steps

1. **Find the code.** Run `rb context "trace refund retries"` for compact JSON
   with local evidence and relevant recurring pitfalls. Check source references
   and coverage. Try `--anchor submitRefund` for a symbol or `--impact` to trace
   callers. Local lookup works without a model or a previous refresh.
2. **Edit and test.** Use `rb ask "How are retries deduplicated?"` when you
   want the configured model to answer using repo evidence and relevant
   pitfalls. Pitfalls are advice and never block an edit or a commit.
3. **Share a lesson.** Review existing observations, preview recent fixes, then
   record the problem and its prevention in your own words.

```sh
rb pitfall list
rb pitfall extract --since "30 days ago" --limit 50
rb pitfall add "Refund retries pay twice" --rule "Reuse the request key" --anchor src/refunds.py
```

Use `-w DIRECTORY` to select a workspace. For a trusted multi-repo project,
use `--project shop.json` on refresh, context or ask. Add `--repo MEMBER` to
select a member. Only send evidence to a model you trust.

`rb pitfall add` accepts a production file or file and line as an anchor.
Use `--dry-run` to preview. Code examples in the problem and rule are saved
as plain text. Repeated reports update the observation count. Use `--id` to
identify an existing lesson. `rb pitfall list` includes one-off observations.

`rb pitfall extract` previews corrections from recent non-merge commits.
Use `--write-drafts` to save proposals in `.repobrain/pitfall_drafts.jsonl`.
Drafts stay separate from recorded pitfalls. All three subcommands support
`--json`.

## Health and maintenance

`rb doctor` checks the installation, configuration, templates and local stores
offline. Add `--check-provider` for a connectivity check. Use `rb doctor --clean`
to remove temporary files under `artifacts/logs/` after confirmation. Add
`--force` to skip the prompt. Project memory and `.gitkeep` are preserved.

Use `rb -V` or `rb --version` to show the CLI version.

## Upgrading from earlier hook installations

This CLI installs no hooks. Run `rb init` to refresh agent instructions and
remove the old RepoBrain section for Codex. Older Git and Claude hooks that
call the updated Python script receive a retirement notice and succeed.

Remove old wrappers before moving or deleting their pinned Python environment.
If the Git script contains `repobrain:disabled-user-hook`, restore its original
non-executable mode. Remove only the Git pre-commit section between the
`repobrain:guardrails:start` and `repobrain:guardrails:end` markers. Preserve
any existing user hook, including delegation to `pre-commit.repobrain-user`.
In `.claude/settings.json`, remove only the RepoBrain-tagged `PostToolUse`
command. Check for a shared Git hooks directory when using worktrees.
