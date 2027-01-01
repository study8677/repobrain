# RepoBrain architecture

RepoBrain gives coding agents a portable, evidence-grounded knowledge layer.
The CLI and MCP server share one Python engine. Each project owns its
`.repobrain/` directory.

## Index → Soft-Guidance Context → Lightweight Pitfalls

1. **Index.** `rb refresh` builds or updates the index for a clean Git checkout.
   Use `--scan-only` for a static index without a model. A normal refresh also
   generates module knowledge using the configured backend.
2. **Soft-Guidance Context.** `rb context` finds local source evidence, even
   before a refresh. `rb ask` uses a model to explain the code with references.
   Check the cited lines and any gaps in coverage against the current checkout.
3. **Lightweight Pitfalls.** Record a symptom, a prevention tip and the affected
   source. Later queries can surface relevant reminders. **No hard blocking.**
   A pitfall never gives an agent authority to veto an edit, commit or merge.

```text
Git HEAD ── rb refresh ──► .repobrain/generations/<id>/
                                      │ publish via current.json
                                      ▼
Working tree ──────────► source evidence + project knowledge
                                      ▲              │
rb pitfall ────────────► .repobrain/pitfalls.jsonl   ├─ rb context → JSON
                                                     └─ rb ask → answer + sources
```

`rb pitfall` has three subcommands. `add` records an observation and `list`
shows it immediately. `extract` previews lessons from Git history and can save
drafts separately for review. `rb context` surfaces relevant, fresh reminders
after a second observation. `rb init` installs optional editor instructions.
`rb doctor` checks the installation and project state.

## Where to edit

| Path | Responsibility |
| --- | --- |
| [cli/src/rb_cli/](cli/src/rb_cli/) | `cli.py` registers commands. `commands/` handles arguments, output and engine calls. `host_adapters.py` and `templates/` manage files installed by `rb init`. |
| [engine/repobrain_engine/](engine/repobrain_engine/) | `_cli_entry.py` exposes `rb-refresh`, `rb-context` and `rb-ask`. `config.py` loads settings. |
| [engine/repobrain_engine/hub/](engine/repobrain_engine/hub/) | Owns scanning, retrieval, model calls, persistence and the MCP server. Keep this logic shared across hosts. |
| [cli/tests/](cli/tests/) · [engine/tests/](engine/tests/) | Test command behavior in the CLI suite and knowledge or MCP behavior in the engine suite. |
| `.claude-plugin/` · `.codex-plugin/` · `assets/` | Host manifests and the Codex icon. |
| `commands/` · `skills/` · `hooks/` | Plugin slash commands, skills and engine installation. |
| `scripts/` · `.github/` | Contract and installation checks, CI, issue templates and prompts. |
| `benchmarks/` · `docs/` | Reproducible evaluations, guides, examples and [archived reports](docs/archive/). |
| `openspec/` · `.agent/workflows/` | Specifications, change proposals and their workflows. |

### Inside `engine/repobrain_engine/hub/`

| Change | Start here | Boundary |
| --- | --- | --- |
| Indexing | `refresh_pipeline.py`, `scanner.py`, `language_adapters/`, `incremental.py` | Scan committed inputs. Publish complete results only. |
| Storage | `storage.py`, `versions.py` | Keep project notes outside generations. A failed refresh leaves the last published version usable. |
| Local evidence | `context_pipeline.py`, `context_index.py`, `context_knowledge.py` | Match source, verify relevant knowledge and bound the JSON response without a model. |
| Q&A | `ask_pipeline.py`, `ask_context.py`, `ask_execution.py` | Read compatible knowledge and current changes. Asking does not trigger a refresh. |
| Pitfalls | `living_knowledge.py`, `living_anchors.py` | Store and verify notes. Surface stale references for review. |
| MCP | `mcp_server.py` | Expose engine operations through `rb-mcp`. Outbound connections use [mcp_client.py](engine/repobrain_engine/mcp_client.py) and `mcp_servers.json`. |

## Verify from the repo root

Use a Python 3.10+ virtual environment. For changes to the CLI or engine, add
a focused regression test in the owning suite.

```bash
python -m pip install -e ./cli -e './engine[dev]' ruff
pytest engine/tests/ cli/tests/
ruff check engine/ cli/ scripts/
python scripts/check_repo_contract.py
```

[Development rules](AGENTS.md) · [Installation](INSTALL.md) · [Versioning](VERSIONING.md)
