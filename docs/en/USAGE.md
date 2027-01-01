# RepoBrain usage reference

[rb-context · Agent context and multi-repository refresh](AGENT_CONTEXT.md)

For installation, backend configuration, and local runner templates (including Trae), see [INSTALL.md](../../INSTALL.md). This page covers commands after installation.

## Local context and optional AI analysis

Run `rb-refresh --facts` to build source-linked claims with the configured model.
Then use `rb-context "Who consumes this event?" --impact` for a local answer
packet. Add `--project shop.json` to both commands for multiple repositories.
`rb-ask "Who consumes this event?" --project shop.json` explicitly submits
selected evidence to the invoking workspace's model. [Details and coverage](AGENT_CONTEXT.md).

## Refresh and ask

Run these commands in your project's root directory:

```bash
rb-refresh
rb-ask "How does authentication work?"
```

`rb-refresh` automatically builds the first complete knowledge base, updates an existing one incrementally, or resumes a matching unfinished task. If the knowledge base is already current, it skips generation. After a failure, run the same command again. To deliberately start a complete rebuild:

```bash
rb-refresh --full
```

For more concise knowledge, set `RB_MODULE_DOC_TARGET_CHARS=8000` in the environment or project `.env`. A positive value asks the model to fit each file group into that many characters while covering all files. The engine keeps the complete output even when it exceeds the target. Full refresh uses the first line of each document for routing and skips the separate model-generated map. Changing the target or compact prompt requires a matching generation or a fresh build. Omit this setting or use `0` for the original behavior.

Refresh uses committed Git code and requires a clean working tree. Successful knowledge generations are retained locally by commit. After switching back to an indexed commit, `rb-ask` selects its complete, configuration-compatible generation and `rb-refresh` reuses it without model calls. Branches at the same commit can share knowledge.

Ask supports staged, unstaged and untracked edits without regenerating knowledge. It prefers exact-commit knowledge, otherwise the nearest compatible ancestor on the current history, and labels the knowledge commit when source has changed. Answer agents receive working-tree status and a bounded tracked-file diff against that commit. Current source takes precedence; new files and truncated patches require direct inspection, and unverifiable affected claims must be labeled as such.

To detect edits during an answer, `rb-ask` reads each regular untracked file in full twice, once before generating the answer and once afterward. It hashes the data in 64 KiB chunks without adding the file contents to the prompt or logs. Large files can slow both checks. To exclude local datasets or build outputs, add their paths to `.git/info/exclude` or `.gitignore`. The checks skip Git-ignored untracked files and `.repobrain/`.

Ask never refreshes or publishes knowledge. It requests a first refresh only when neither HEAD nor its ancestors have usable knowledge; unrelated sibling knowledge is never substituted. Refresh still requires a clean worktree and failures preserve old versions. Continued edits during an answer trigger a notice; changing HEAD requires asking again. Legacy Git knowledge also needs a commit marker on current history. Non-Git legacy behavior is preserved. Initial builds can take several minutes or longer for large repositories.

`--workspace` means the project directory and defaults to the current directory (`.`). Use an explicit path when running elsewhere:

```bash
rb-refresh --workspace /path/to/project
rb-ask "Where are the tests?" --workspace /path/to/project
```

The engine package provides `rb-refresh`, `rb-ask`, and `rb-mcp`. The CLI package provides template injection, diagnostics, and offline notes. With both packages installed, `rb refresh` and `rb ask` delegate to the same engine and accept the same `--full`, `--json`, and `--workspace` options for their respective commands. Installation details are in [INSTALL.md](../../INSTALL.md).

## Calling from a script or another agent

Use JSON output when the caller can run a shell command:

```bash
rb-ask "How does authentication work?" --workspace /path/to/project --json
```

A successful call writes this envelope to stdout and exits with code `0`:

```json
{
  "answer": "Authentication is handled in src/auth.py …",
  "sources": ["src/auth.py:12"],
  "limitations": [],
  "workspace": "/path/to/project",
  "question": "How does authentication work?"
}
```

On a query execution failure, stdout stays empty, stderr receives `{"error": "..."}`, and the exit code is `1`. Invalid CLI arguments are rejected by the argument parser with exit code `2`; interruption exits with code `130`. The equivalent wrapper is `rb ask "question" --json`.

When `--project` is passed, the JSON envelope also includes `partial`:

| Exit code | `partial` field | Meaning |
| --- | --- | --- |
| `0` | omitted | Ordinary (non-project) answer succeeded. |
| `0` | `false` | Complete project answer succeeded. |
| `3` | `true` | Partial project answer: usable JSON is still written to stdout; retain stdout and inspect `limitations`. |
| `1` | — | Execution failure: stdout is empty and stderr receives `{"error": "..."}`. |
| `2` | — | Invalid CLI arguments rejected by the argument parser. |
| `130` | — | Interrupted by user. |

Wrappers should capture stdout before checking the exit code so partial findings from exit code `3` are not discarded:

```bash
set +e
out="$(rb-ask "How does authentication work?" --workspace /path/to/project --project shop.json --json)"
status=$?
set -e
if [ "$status" -eq 3 ]; then
  # Retain the full JSON in $out, and inspect .limitations before relying on it
  printf '%s\n' "$out" | jq -r '.limitations[]?' >&2
  printf '%s\n' "$out"
elif [ "$status" -ne 0 ]; then
  exit "$status"
else
  printf '%s\n' "$out"
fi
```

## Plugin slash commands

Slash commands run inside the installed plugin's host, rather than as shell executables:

| Purpose | Claude Code | Codex CLI |
|---|---|---|
| Configure a backend | `/repobrain:rb-setup` | `/rb-setup` |
| Automatically refresh | `/repobrain:rb-refresh` | `/rb-refresh` |
| Force a complete rebuild | `/repobrain:rb-refresh --full` | `/rb-refresh --full` |
| Ask about the project | `/repobrain:rb-ask <question>` | `/rb-ask <question>` |
| Scaffold a new repository | `/repobrain:rb-init <name>` | `/rb-init <name>` |

Setup is needed only when the backend is not configured. There is no standalone `rb-setup` shell command; shell users configure `.env` as described in [INSTALL.md](../../INSTALL.md).

## Optional context files and notes

`rb init` injects shared instructions and IDE bootstrap files into a target directory. It is optional; refresh creates its own knowledge directory without it.

```bash
rb init /path/to/project
```

By default, `rb init` preserves existing files and skips them. Review generated files before committing. `AGENTS.md` supplies the shared rules, while IDE-specific files point to those rules.

> **Warning:** `--force` overwrites existing managed template files in the target directory. Only run it when you intentionally want to replace them:

```bash
rb init /path/to/project --force
```

The slash command `rb-init` has a different purpose: it invokes the `agent-repo-init` skill to scaffold a new repository from the RepoBrain template. It is not a prerequisite for refreshing an existing project. See [Zero-Config Features](ZERO_CONFIG.md) for the template workflow.

Use `rb doctor --clean` to remove temporary files in `artifacts/logs/`.
It asks for confirmation unless you add `--force`. Project notes are preserved.

## Pitfall example

A useful reminder connects an observable symptom to a specific action and
the production code that explains it. In a RepoBrain checkout, try this
preview.

```bash
rb pitfall add --title "Refresh during edits" \
  --symptom "Refresh fails with a dirty worktree" \
  --rule "Use rb context to inspect edits before committing." \
  --anchor engine/repobrain_engine/hub/generation_snapshot.py --dry-run
```

Check the source anchor and wording. Remove `--dry-run` to save the note in
`.repobrain/pitfalls.jsonl`. Use `rb pitfall list` to review it immediately.
If the issue recurs, record it again. Run `rb context --file engine/repobrain_engine/hub/generation_snapshot.py`
to see the reminder in `living_knowledge.pitfalls`. Check the source before
applying the advice. Use `rb pitfall extract` to preview suggestions from recent fixes.

## Diagnostics

```bash
rb doctor --workspace /path/to/project
```

Doctor checks installation, backend selection and knowledge health offline. Use `rb doctor --check-provider` to probe the ask backend. The API probe may send its configured credential. Codex checks login status. Generic commands are never launched by doctor. See [Troubleshooting](TROUBLESHOOTING.md).

## Exposing RepoBrain as an MCP server

Use this route for a client that consumes MCP tools. If you only need local code evidence, register the stdio server and call `get_context` — it retrieves source evidence locally, without calling a model and without a prior model-backed refresh:

```bash
claude mcp add repobrain rb-mcp -- --workspace /path/to/project
```

Then ask the client for evidence with an exact code anchor, for example `get_context` with `{"anchors": ["get_origin"], "files": ["app.py"]}`. See the [evidence guide](AGENT_CONTEXT.md) for anchors, budgets and expanding returned references.

For model-backed Q&A, build the knowledge base first, then register the same server:

```bash
rb-refresh --workspace /path/to/project
claude mcp add repobrain rb-mcp -- --workspace /path/to/project
```

For other clients, use the [example MCP configuration](../examples/repobrain.mcp.json), replacing the project path and ensuring `rb-mcp` is on the client's PATH. This single-checkout server exposes 10 tools:

| Tool | Kind | Purpose |
| --- | --- | --- |
| `get_context(...)` | read-only | Local, model-free evidence and impact candidates |
| `ask_project(question)` | model | Routed Q&A with file paths and line numbers |
| `refresh_project(full=False)` | write | Build, resume or update the knowledge base; `full=True` forces a new complete rebuild |
| `list_pitfalls(query, paths, symbols, limit)` | read-only | Advisory lessons, including one-off reports |
| `record_pitfall(title, symptom, prevention_rule, …)` | write | Save or preview a lesson |
| `record_decision(decision, rationale, …)` | write | Save or update a decision |
| `extract_pitfalls(since, limit)` | read-only | Preview lessons from recent Git fixes |
| `log_mistake(from_diff, from_commit, test_failure, dry_run)` | write | Capture a draft from a diff or commit |
| `rebaseline_anchors(record_id, all_stale, kind, dry_run)` | write | Preview or apply source anchor updates |
| `diagnose_living_knowledge()` | read-only | Inspect store integrity, duplicates, expiry and anchor drift |

Asking answers without changing knowledge, and the read-only tools only inspect local state; refreshing and recording write to it. The explicit project-manifest server (`rb-mcp --project /path/to/project.json`) exposes only the read-only `get_context` tool. `check_guardrails` is no longer registered, and a tool call that sends an undeclared argument is rejected. See [MCP client compatibility](../../cli/README.md#mcp-compatibility) for the strict argument contract and [the CLI 2.x command mapping](../../cli/README.md#upgrading-from-cli-2x) when upgrading.

This server integration is separate from RepoBrain consuming external MCP servers such as databases or GitHub. See [MCP Integration](MCP_INTEGRATION.md) for external tools, [Sandbox Execution](SANDBOX.md) for execution boundaries, and [Swarm Protocol](SWARM_PROTOCOL.md) for internal routing and generation details.
