# Installing the RepoBrain plugin

For local agent evidence, install the Engine and run `rb-context --help`.
This path needs no model setup. See [single and multi-repository usage](docs/en/AGENT_CONTEXT.md).

## Claude Code

```
/plugin marketplace add study8677/repobrain
/plugin install repobrain@repobrain
/repobrain:rb-setup
/repobrain:rb-refresh
/repobrain:rb-ask "what does this project do?"
```

1. **Marketplace add** — clones the plugin manifest into Claude Code's cache.
2. **Install** — first session triggers `hooks/install_engine.py`, which installs the engine (`rb-context`, `rb-ask`, `rb-refresh`, `rb-mcp`) and injects the `rb` CLI into the same `pipx` environment. It falls back to `pip --user` or prints manual commands if installation fails. Cross-platform (macOS / Linux / Windows).
3. **Setup** — interactive: it **first detects any logged-in local headless CLI** (Codex / Trae / Claude / Gemini) and offers a **no-API-key local host runner** as the easiest default — no key to paste, RepoBrain drives your existing CLI login for both `rb-ask` and `rb-refresh`. If you prefer a hosted model, it also offers API-key providers (OpenAI / DeepSeek / Groq / 阿里灵积 / NVIDIA / Ollama). Either way it writes a `.env` to the current project root and ensures it's git-ignored.
4. **Refresh** — runs `rb-refresh` directly and builds `.repobrain/` for the current project. The first refresh creates the project knowledge directory automatically. With an API key you get the full tool-using / handoff refresh; in local host-runner mode refresh still runs its tool-free stages (module docs, map) through your CLI and automatically degrades tool/handoff stages (conventions → single-turn agent, git insights → deterministic pre-extracted data).
5. **Ask** — runs `rb-ask` directly and queries the refreshed project knowledge base.

MCP is optional. If you want tool-style integration in an MCP-compatible host,
register `rb-mcp --workspace <project>` separately. To let `rb-ask` consume
external MCP servers, set both `MCP_ENABLED=true` and `RB_ALLOW_MCP=true` only
for servers you trust.
An example MCP config lives at `docs/examples/repobrain.mcp.json`.

You can also add the marketplace from a local checkout:

```
/plugin marketplace add /absolute/path/to/repobrain
```

## Codex CLI

Codex CLI does not auto-run install hooks (as of April 2026), so install the engine and inject the CLI first:

```
pipx install /absolute/path/to/repobrain/engine
pipx inject --force --include-apps repobrain-engine /absolute/path/to/repobrain/cli
rb doctor --help     # verify CLI + engine availability
```

Then register and install the plugin:

```
codex plugin marketplace add /absolute/path/to/repobrain
```

Codex auto-discovers slash commands from the plugin's `commands/` directory (no manifest entry required), so the same four commands are available without the `repobrain:` prefix:

```
/rb-setup
/rb-refresh
/rb-ask "what does this project do?"
/rb-init my-new-project
```

For routine refreshes from the project directory, run `rb-refresh` every time.
It automatically builds, resumes a matching interrupted task, incrementally
updates, or skips an already-current base. Use `rb-refresh --full` only for a
new complete rebuild. `--workspace` means the project folder and defaults to the
current directory. Refresh requires clean, committed Git state. Removed refresh
options are rejected; see [CHANGELOG.md](CHANGELOG.md) for the breaking change.

You can also keep using the raw CLI directly: `rb-refresh --workspace <project>` and `rb-ask "question" --workspace <project>`.
If your Codex build supports MCP and you want tool-style integration, register
`rb-mcp --workspace <project>` separately in your Codex MCP configuration.

### Local host-runner mode without an API key

If you are only using RepoBrain locally and have a logged-in headless CLI, you can drive it as
the backend for **both `rb-ask` and `rb-refresh`** — no API key. The easiest path is `rb-setup`,
which detects your CLI and writes this for you; to configure it by hand, pick your runner:

To keep setup out of the team's Git history, configure [local Git excludes](AI_INSTALL.md#local-git-excludes)
first, skip `rb init .`, and use the manual configuration below.

**Codex** (built-in preset):

```
codex login status
cat >> .env <<'EOF'
RB_HOST_RUNNER=codex
# RB_HOST_MODEL is optional. Leave it unset to use the model your codex login
# defaults to; set it only to force a specific model, e.g.:
# RB_HOST_MODEL=gpt-5.3-codex-spark
RB_HOST_TIMEOUT_SECONDS=600
RB_HOST_MAX_CONTEXT_CHARS=60000
EOF
```

**Trae / any headless CLI** (generic runner via `RB_HOST_COMMAND`):

```
trae-cli login status
cat >> .env <<'EOF'
RB_HOST_RUNNER=generic
RB_HOST_COMMAND=trae-cli exec --cd {workspace} --sandbox read-only --skip-git-repo-check --ephemeral -o {output_file}
RB_HOST_OUTPUT_MODE=file
RB_HOST_TIMEOUT_SECONDS=600
EOF
```

The generic runner never picks a model for you (`RB_HOST_MODEL` is ignored). To
pin a model, add the CLI's own model flag directly to `RB_HOST_COMMAND`
(e.g. `trae-cli exec --model <name> ...`).

Before answering with a host runner, RepoBrain asks the host which knowledge
documents are relevant. `RB_HOST_INLINE_MAX_CHARS` skips that routing call and
passes every document when their combined size is at most its value. Despite the
name, the value is a budget in on-disk bytes, not decoded characters: in UTF-8 a
CJK character often takes three bytes, so two one-character Chinese documents
need `RB_HOST_INLINE_MAX_CHARS=6`, while two one-character ASCII documents fit in
`2`. The default, `0`, turns this shortcut off; a project with a single knowledge
document skips routing either way.

**User-level defaults** — set your personal runner once, for every checkout,
instead of adding a `.env` to each project:

```
mkdir -p ~/.config/repobrain
cat >> ~/.config/repobrain/.env <<'EOF'
RB_HOST_RUNNER=codex
EOF
```

`rb doctor` reports the user-level default in a fresh checkout, and
`rb-refresh` / `rb-ask` resolve the same runner. Only `RB_HOST_RUNNER` and
`RB_HOST_COMMAND` are read from this file; the process environment and a
project's own `.env` still win, and a project with an explicitly configured
API backend is left alone.

Then:

```
rb-refresh --workspace .      # builds the knowledge base through your local CLI, no API key
rb-ask "what does this project do?" --workspace .
```

This depends on the user's local CLI installation and login. It is not a hosted product backend.
Because a local CLI is **single-turn and tool-free**, refresh runs module docs and the map
through your CLI and degrades the tool/handoff stages: conventions collapses to a single-turn
agent, and git insights fall back to deterministic pre-extracted data. A configured API backend
always wins and keeps the full tool-using / handoff refresh. Prefer a pure scan (no LLM at all)?
Set `RB_REFRESH_SCAN_ONLY=1`.

## DeepSeek Harness

DeepSeek Harness (`dsh`) is a compatible host, not a native RepoBrain plugin.
It is also not the same thing as choosing DeepSeek as the `rb-setup` LLM
provider. There is no `/plugin marketplace add` path and no Cordis bundle in
this repository.

Install the engine first, the same way Codex users do:

```
pipx install /absolute/path/to/repobrain/engine
pipx inject --force --include-apps repobrain-engine /absolute/path/to/repobrain/cli
rb doctor --help
```

Then pick one of these opt-in paths:

1. **CLI via shell** — in a DSH session whose workspace is the project, run
   `rb-refresh --workspace .` and `rb-ask "what does this project do?" --workspace .`.
   DSH already loads `AGENTS.md` / `CLAUDE.md`.
2. **MCP overlay** — replace `/path/to/project` in
   [docs/examples/repobrain.dsh.cordis.yml](docs/examples/repobrain.dsh.cordis.yml)
   and launch:

```
dsh web --patch /absolute/path/to/repobrain/docs/examples/repobrain.dsh.cordis.yml
```

You can instead merge that `insert` block into `$DSH_HOME/cordis.patch.yml`.
The overlay starts `rb-mcp` over stdio. Treat it as trusted local code. Default
Claude Code and Codex plugin installs do not auto-start this server.

DSH is in developer preview; the overlay only uses the published
`@deepseek-ai/dsh-mcp-client` fields. If `rb-mcp` is missing from PATH, DSH
typically still boots and the tools stay unavailable until the engine is
installed.

## Verifying

- Run `rb doctor --workspace <project>` for offline engine, backend and knowledge diagnostics. Add `--check-provider` only to probe the ask backend. An API probe sends the configured credentials to its models endpoint. A Codex probe checks login status. Generic commands are never executed by doctor.
- For [source-linked AI analysis](docs/en/AGENT_CONTEXT.md), run `rb-refresh --facts` with your configured backend, or set `RB_CONTEXT_FACTS=1` for subsequent refreshes. Use the same mode on retries. Keep `--scan-only` for offline indexing.
- **Claude Code**: `/repobrain:rb-ask "what does the engine do?"` should run `rb-ask` and print a routed answer.
- **Codex CLI**: `/rb-ask "what does the engine do?"` (or `rb-ask "..." --workspace <project>` from the shell) should print a routed answer.
- **DeepSeek Harness**: `rb-ask "what does the engine do?" --workspace <project>` from the DSH shell, or `ask_project` after loading the overlay, should print a routed answer.

## Available slash commands

Same four commands ship to both hosts. Claude Code namespaces them as `/repobrain:<name>`; Codex CLI surfaces them as bare `/<name>`.

| Claude Code | Codex CLI | What it does |
|---|---|---|
| `/repobrain:rb-setup` | `/rb-setup` | **First-time setup** — interactive `.env` writer (logged-in local CLI = no key, or an API-key provider + model) |
| `/repobrain:rb-refresh [--full]` | `/rb-refresh [--full]` | Automatically build, resume, or update affected Agent groups; --full forces rebuilding |
| `/repobrain:rb-ask <question>` | `/rb-ask <question>` | Routed Q&A on the current codebase |
| `/repobrain:rb-init <name>` | `/rb-init <name>` | Scaffold a new multi-agent repo from this template |

The plugin also bundles the `agent-repo-init` skill (description-matched in either host), which is what `/rb-init` invokes under the hood.

## Optional MCP tools

Copy the example [shop.json](docs/examples/shop.json) next to your two local
Git checkouts. Its relative roots are resolved from the directory containing
`shop.json`, not the shell's working directory:

```text
shop/
├── shop.json
├── web/   (Git checkout, repository ID: web)
└── api/   (Git checkout, repository ID: api)
```

From `shop/`, query for an anchor or start the project's MCP server:

```bash
rb-context --project shop.json --anchor submitRefund
rb-mcp --project shop.json
```

The manifest-scoped server exposes only `get_context`. Use an explicit manifest
only if you trust its contents: it can point to other local checkouts. If the
MCP host starts the server from another directory, pass the absolute path to
`shop.json` instead.

A single-repository `rb-mcp --workspace /path/to/repo` server exposes the
following 10 tools.

- `get_context` — local, model-free evidence and impact candidates (read-only)
- `ask_project(question)` — routed Q&A with file paths and line numbers
- `refresh_project(full=False)` — automatically build, resume, update, or skip; `full=True` forces a new complete rebuild
- `list_pitfalls(query="", paths=None, symbols=None, limit=10)` — advisory lessons, including one-off reports (read-only)
- `record_pitfall(title, symptom, prevention_rule, …)` — save or preview a lesson
- `record_decision(decision, rationale, …)` — save or update a decision
- `extract_pitfalls(since=None, limit=50)` — preview lessons from recent Git fixes (read-only)
- `log_mistake(from_diff=None, from_commit=None, test_failure=None, dry_run=False)` — capture a draft
- `rebaseline_anchors(record_id=None, all_stale=False, kind=None, dry_run=True)` — preview or apply anchor updates
- `diagnose_living_knowledge()` — inspect store integrity, duplicates, expiry and anchor drift (read-only)

The removed `check_guardrails` tool is not registered, and a tool call that
sends an undeclared argument is rejected. For the full tool contract, the CLI
2.x command mapping and the `record_pitfall` argument list, see
[command migration](cli/README.md#upgrading-from-cli-2x) and
[MCP client compatibility](cli/README.md#mcp-compatibility).

Example configs:

- generic MCP host: [docs/examples/repobrain.mcp.json](docs/examples/repobrain.mcp.json)
- DeepSeek Harness overlay: [docs/examples/repobrain.dsh.cordis.yml](docs/examples/repobrain.dsh.cordis.yml)

For CI callers, see [handling partial project status](docs/examples/partial-project-status.md)
for a read-only status check and a scoped retry.

## Upgrading and migrating from gpt-4o-mini

OpenAI shuts down `gpt-4o-mini` on [January 14, 2027](https://developers.openai.com/api/docs/deprecations).
The published `v0.4.0` release defaults to `gpt-4o-mini`. Current `main`
defaults to `gpt-6-luna` for OpenAI. RepoBrain is installed from this Git
repository; the engine is not published on PyPI.

- **Claude Code plugin:** update the plugin marketplace and the RepoBrain
  plugin, then start a new session. When the installed engine or CLI version
  differs from the bundled version, [the session hook](hooks/install_engine.py)
  reinstalls both from the plugin.
- **Manual installation:** check out current `main` in a local clone and run
  the following commands from its root. Users who installed a pinned
  `v0.4.0` need to switch away from that tag first.

```bash
git switch main
git pull --ff-only origin main
pipx install --force ./engine
pipx inject --force --include-apps repobrain-engine ./cli
```

Reinstalling the engine replaces its pipx environment, so reinject the CLI
with the last command above. If you installed with `pip --user`, use:

```bash
python3 -m pip install --user --force-reinstall --no-deps ./engine ./cli
python3 -m pip install --user ./engine ./cli
```

For a new installation, both `pipx install` and `pip install --user` from the
unpinned Git URLs in [AI_INSTALL.md](AI_INSTALL.md) use the default branch.

Check the installed engine with `rb-mcp --version` and the CLI with `rb --version`.
The upgrade from `v0.4.0` also moves the CLI from 2.x to 3.0. See the
[command migration table](cli/README.md#upgrading-from-cli-2x) for renamed and
retired commands.

Upgrading does not rewrite the project `.env` or the process environment. If
you use OpenAI directly and either location explicitly sets
`OPENAI_MODEL=gpt-4o-mini`, replace it with
`OPENAI_MODEL=gpt-6-luna`, or remove it to use the new default. If both
locations set the variable, the process environment takes precedence.
Also update any official OpenAI entries in `RB_LLM_FALLBACKS` that explicitly
use `gpt-4o-mini`. When `OPENAI_MODEL` is unset and a fallback omits `model`,
it uses `gpt-6-luna` for OpenAI (no `base_url` or `https://api.openai.com/v1`)
even if the primary endpoint is custom. Custom fallbacks keep their
`gpt-4o-mini` default.

For custom and third-party endpoints, keep the model ID expected by that
provider. RepoBrain preserves explicit model settings. Restart long-running
processes, such as `rb-mcp`, after upgrading or changing the configuration.

## Uninstall

```
pipx uninstall repobrain-engine
/plugin uninstall repobrain
```

## Requirements

- Python 3.10+ on PATH (`python3` / `python`)
- `pipx` recommended (`brew install pipx`, `apt install pipx`, or `python3 -m pip install --user pipx`)
- Network access on first launch (for the auto-installer)

## Safety Boundaries

- Default local execution is intended for trusted local workspaces, not
  untrusted-code isolation.
- `RB_RETRIEVAL_MODE=compact` is the default. `full` keeps richer retrieval
  artifacts; common secrets are redacted before write, but source snippets can
  still be captured.
- MCP stdio servers inherit process environment plus configured `env` values.
  Treat enabled servers as local-permission code.

## Troubleshooting

**`rb` / `rb-ask` / `rb-refresh` not found after install**
The user-pip bin directory may not be on PATH. The installer prints the path; add it to your shell rc file (`~/.zshrc`, `~/.bashrc`, etc.).

**Optional MCP tool is not connected**
The default slash commands do not require MCP. If you manually enabled `rb-mcp`, restart the MCP host so it reloads server configuration.

**Diagnostic log**
`rb-mcp` writes startup and tool errors to `~/.claude/plugins/data/repobrain-repobrain/rb-mcp.log` unless Claude provides a plugin data directory.

**Do I need `/rb-init` before refresh?**
No. `/rb-refresh` initializes the current project's `.repobrain/` directory automatically. `/rb-init` is for scaffolding a new repository from the RepoBrain template.

**Hook timed out**
The first install allows up to 15 minutes for the engine dependency set. On a slower network, run `pipx install <plugin-root>/engine` followed by `pipx inject --force --include-apps repobrain-engine <plugin-root>/cli` before restarting.

**Codex CLI marketplace add fails or does not auto-load the plugin**
Codex's marketplace/plugin workflow varies by CLI build. If `codex plugin marketplace add <path>` rejects the repo, or if your build only registers the marketplace without installing plugins, register the MCP server directly via your local Codex CLI MCP config and load skills + commands from `<path>/skills/` and `<path>/commands/` manually.

**DeepSeek Harness overlay does not expose tools**
Confirm `rb-mcp` is on PATH, replace `/path/to/project` in the overlay, and
restart `dsh` so it reloads the patch. The overlay is opt-in; DSH does not
discover `.claude-plugin/` or `commands/*.md`. This is not a DeepSeek API key
problem — `rb-setup` choosing DeepSeek as the LLM provider does not configure
the DSH host.
