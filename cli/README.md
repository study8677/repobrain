# RepoBrain CLI

Requires Python 3.10+ and Git. Install the CLI and engine in the same Python
environment. From this checkout, run `pip install ./cli ./engine`. The CLI alone
can initialize a project.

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
Use `--dry-run` to preview. Backticks in code examples are preserved.
Repeated reports update the observation count. Use `--id` to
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

<a id="upgrading-from-cli-2x"></a>

## Upgrading from CLI 2.x

CLI 3.0 keeps six commands: `rb init`, `rb refresh`, `rb context`, `rb ask`,
`rb pitfall` and `rb doctor`, plus the root version flag. This table covers all
20 commands from CLI 2.x.

| CLI 2.x | CLI 3.0 |
| --- | --- |
| `rb init` | `rb init` (refreshes agent instructions; installs no hooks) |
| `rb version` | `rb -V` or `rb --version` |
| `rb refresh` | `rb refresh` |
| `rb context` | `rb context` |
| `rb ask` | `rb ask` |
| `rb doctor` | `rb doctor` |
| `rb log-pitfall` | `rb pitfall add` (advisory only) |
| `rb extract-pitfalls` | `rb pitfall extract` (previews; `--write-drafts` saves drafts) |
| `rb clean` | `rb doctor --clean` (add `--force` / `-f` to skip confirmation) |
| `rb diagnose` | Retired. Use `rb doctor`; MCP keeps read-only `diagnose_living_knowledge`. |
| `rb report` | Retired. No direct CLI equivalent. |
| `rb log-mistake` | Retired. MCP keeps `log_mistake`; no CLI equivalent. |
| `rb capture-failures` | Retired. No direct CLI equivalent. |
| `rb replay-candidate` | Retired. No direct CLI equivalent. |
| `rb approve-candidate` | Retired. No direct CLI equivalent. |
| `rb install-hooks` | Retired. RepoBrain installs no blocking hooks. |
| `rb rebaseline` | Retired. MCP keeps `rebaseline_anchors`; no CLI equivalent. |
| `rb migrate` | Retired. No direct CLI equivalent. |
| `rb log-decision` | Retired. MCP keeps `record_decision`; no CLI equivalent. |
| `rb check-guardrails` | Retired. Pitfalls are advisory and never block. |

`rb pitfall list` is new in 3.0 and shows saved lessons, including one-off
observations seen once. Retired commands are no longer registered, so `rb`
rejects them as unknown.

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

<a id="mcp-compatibility"></a>

## MCP client compatibility

`rb-mcp` binds one scope at startup. The two modes expose different tools:

| Mode | Tools |
| --- | --- |
| `rb-mcp --workspace <dir>` | 10 tools (below) |
| `rb-mcp --project <manifest.json>` | `get_context` only |

The single-workspace server exposes 10 tools:

| Tool | Kind | Purpose |
| --- | --- | --- |
| `get_context` | read-only | Local, model-free evidence and impact candidates |
| `ask_project` | model | Routed Q&A with file paths and line numbers |
| `refresh_project` | write | Build, resume or update the knowledge base |
| `list_pitfalls` | read-only | Advisory lessons, including one-off reports |
| `record_pitfall` | write | Save or preview a lesson |
| `record_decision` | write | Save or update a decision |
| `extract_pitfalls` | read-only | Preview lessons from recent Git fixes |
| `log_mistake` | write | Capture a draft from a diff or commit |
| `rebaseline_anchors` | write | Preview or apply source anchor updates |
| `diagnose_living_knowledge` | read-only | Inspect stores, duplicates and anchor drift |

`get_context` takes `budget` (512 to 100000 JSON characters, default 6000),
`schema` (`context.v1` by default, or `context.v2` to reuse published model
knowledge) and an optional `cursor` returned by a previous call.
`extract_pitfalls` takes `limit` (1 to 500 commits, default 50).
`rebaseline_anchors` defaults to `dry_run: true`, so a change is previewed
until you pass `dry_run: false`.

`check_guardrails` is no longer registered. Hard blocking was removed, so
pitfalls are advice only and `record_pitfall` no longer accepts a guardrail
rule. `list_pitfalls` is new in 3.0. The root `rb --version` and `rb -V` print
`rb v3.0.0`.

The schema sets `additionalProperties: false`. A client must send only the
arguments a tool declares: `call_tool()` rejects anything else with
`Unsupported <tool> argument(s): ...`, which includes removed legacy fields.
`refresh_project` reports the shorter label `refresh` in that message. Wire
values are validated strictly, so send numbers and booleans as JSON numbers
and booleans rather than strings; a wrong type fails with
`Invalid <tool> argument <field>: ...`.

`record_pitfall` requires `title`, `symptom` and `prevention_rule`. Optional
arguments are `root_cause` (default `""`), `scope`, `anchors`, `terms`,
`expires_at`, `pitfall_id` and `dry_run` (default `false`). `anchors` accept
`path:line` strings or objects with fields such as `file`, `line`, `end_line`,
`quote` and `symbol`. The legacy `forbidden_regex`, `scope_glob`, `exclude_glob`,
`case_sensitive` and `guardrail_message` arguments were removed and are
rejected as unexpected. `list_pitfalls` takes `query`, `paths`, `symbols` and
`limit` (1 to 100, default 10).

Prefer `dry_run: true` for a first call:

```json
{
  "name": "record_pitfall",
  "arguments": {
    "title": "Duplicate refund retries",
    "symptom": "A retried refund pays the customer twice",
    "prevention_rule": "Reuse the request key on every retry",
    "root_cause": "The retry path generated a new key",
    "anchors": ["src/refunds.py:42"],
    "dry_run": true
  }
}
```

No tool accepts a `workspace` argument, so scope comes from startup and from
the client, not from a call. Startup falls back in this order: `--workspace`,
then `WORKSPACE_PATH`, then the nearest parent of the working directory that
holds `.env` or `.git`, then the working directory itself. When neither
`--workspace` nor `WORKSPACE_PATH` is set, every request first asks the client
for its `roots/list` and uses the single local directory root when one is
offered; it keeps the startup directory only when the client omits the `roots`
capability or returns an empty list. Several different roots, or a root that
is not an existing local directory, fail with an error instead of guessing.
For a multi-repository manifest, run a second `rb-mcp --project` server and
use `get_context` with `repo:path` file hints.

