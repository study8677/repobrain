# RepoBrain Troubleshooting

## Normal Claude Code Flow

```bash
/plugin marketplace add study8677/repobrain
/plugin install repobrain@repobrain
/repobrain:rb-setup
/repobrain:rb-refresh
/repobrain:rb-ask "How does this project work?"
```

The first refresh creates the project-local `.repobrain/` knowledge directory automatically.

## Interpreting `rb doctor`

Run the local diagnostic check from the project root:

```bash
rb doctor
```

By default, `rb doctor` runs offline: it checks that the engine is installed, that configuration is present and valid, and reports local `.repobrain/` knowledge health and the `rb-mcp` diagnostic log path.

| Condition | Output prefix | Exit code | Next step |
| --- | --- | --- | --- |
| Missing engine (`Engine install: not found`) | `✗` | `1` (blocking) | Install the engine CLI with `pipx install "git+https://github.com/study8677/repobrain.git#subdirectory=engine"` (or ensure `rb-ask` / `repobrain_engine` is available). |
| Missing or invalid configuration (unreadable `.env`, missing required `OPENAI_*` / `RB_HOST_*` values, or missing `.env` with no valid process environment config) | `✗` | `1` (blocking) | In Claude Code, run `/repobrain:rb-setup` in the project root. From a shell, create or fix `.env` or export the required `OPENAI_*` / `RB_HOST_*` variables (see [INSTALL.md](../../INSTALL.md)). |
| Stale or missing knowledge (`Knowledge base health`: e.g., `N commit(s) behind HEAD`, missing `.repobrain/`, or degraded) | `⚠` | `0` (warning) | Run `rb refresh` (or `/repobrain:rb-refresh`) to build or update `.repobrain/` for the current `HEAD`. |

Note that a missing `.env` file alone is **not** blocking when valid provider configuration is present in the process environment (`✓ process env config:`). Conversely, a zero exit code from plain `rb doctor` **does not** prove that the knowledge base is up to date or that your LLM provider is reachable:

- Stale or missing knowledge is reported as a `⚠` warning and still exits `0`.
- Provider reachability is skipped in the default offline run. Run `rb doctor --check-provider` when you want to probe the configured `ask` provider using its saved credentials.

## CLI Command Not Found

Symptom:

```text
rb-refresh: command not found
```

This means the engine CLI is not installed or its bin directory is not on `PATH`.
Install it manually:

```bash
pipx install "git+https://github.com/study8677/repobrain.git#subdirectory=engine"
```

This is not an API key failure. Do not rerun setup unless `/repobrain:rb-setup` has never completed.

## Missing LLM Configuration

Symptom:

```text
No LLM configured
```

Run `/repobrain:rb-setup` in the project root. It writes `.env` with the provider URL, API key, and model. Do not commit `.env`.

## Project Initialization

`/repobrain:rb-refresh` initializes `.repobrain/` automatically. It is safe to run repeatedly and does not overwrite existing knowledge files just to initialize the directory.

`/repobrain:rb-init` is for scaffolding a new repository from this template; it is not a required step before refresh.

## Optional MCP Diagnostic Log

If you manually register `rb-mcp`, it writes startup and tool errors to:

```text
~/.claude/plugins/data/repobrain-repobrain/rb-mcp.log
```

When Claude Code provides a plugin data directory, the log is written there instead. The log directory is created with `0700` permissions and the log file with `0600`; logged errors are redacted and must not contain API key values.

## Manual Verification Checklist

Use this checklist for behavior that requires a real Claude Code session:

- Fresh session after plugin install: `/repobrain:rb-refresh` runs `rb-refresh` through Bash.
- Ask command: `/repobrain:rb-ask "How does this project work?"` runs `rb-ask` through Bash.
- Missing CLI: `/repobrain:rb-refresh` tells the user to install the engine CLI, not to change API keys.
- First refresh in a clean project: `.repobrain/manifest.json` and knowledge artifacts are created without running `/repobrain:rb-init`.
- Missing LLM config: the tool points to `/repobrain:rb-setup`.
- Optional MCP startup failure: `rb-mcp.log` exists at the diagnostic path and contains no API key values.
