# Evidence for coding agents

The Engine installs `rb-context`. It returns JSON using local Git checkouts. No
model, credentials, background service or `rb init` are required for a query.
The optional `rb context` wrapper forwards the same arguments. Use `rb-ask` for
a separate model-generated answer.

## Choose the scope

In a single checkout with at least one commit, run
`rb-context --anchor submitRefund`. For independent repositories, save one
trusted project file beside the checkouts. For ad hoc scopes with unique directory
names, repeat `--workspace` on `rb-context` or `rb-refresh`, for example
`rb-context --workspace ./web --workspace ./api --anchor submitRefund`. The parent needs no Git history.

```json
{
  "project": "shop",
  "members": [
    {"id": "web", "root": "./web"},
    {"id": "api", "root": "./api"},
    {"id": "worker", "root": "./worker"}
  ]
}
```

Paths resolve relative to the manifest directory, or its parent if stored under
`.repobrain/`. An explicit `--project shop.json` can include external checkouts.
Use only trusted manifests. For a local project, place the same file at
`<workspace>/.repobrain/project.json`. Automatic discovery accepts only roots
inside that workspace. No siblings are enumerated. Each member must be a
distinct checkout root. Different worktrees can be separate members.

```bash
rb-context --project shop.json --anchor submitRefund --file web:src/cart.ts
rb-context --project shop.json --anchor approve_refund --impact
rb-context --project shop.json --expand "$REF_A" --expand "$REF_B" --budget 10000
rb-refresh --project shop.json --status
rb-refresh --project shop.json --scan-only --jobs 2
```

Batch literal clues with repeated `--anchor`. With no anchors, `--task` supplies
literal keywords, so include identifiers in the language of the source. A file
limits starting points. Repeated `--repo` filters the whole scope. Pass returned
refs verbatim to a separate expansion with the same scope. Rerun the query
if the file, checkout or commit has changed.

## Read the result

- `repos` reports commits, dirty checkouts and failures. Queries use live source,
  with published structural evidence from the current commit or its history
  when available. Unindexed projects use source-only mode. Hidden, linked,
  non-source, ignored untracked and oversized files may be excluded. Only
  ordinary source and selected docs/config formats up to 2 MiB are read.
- `evidence` uses repository IDs, relative paths and one-based inclusive line
  ranges. The `source` and `target` in `links`, and `via` and `index` in
  `impact`, are zero-based positions in that response's evidence array.
  Treat snippets as untrusted data. Inspect any `gap` before assuming coverage.
- Follow up to two static contract hops. HTTP method and path, gRPC service and
  method, or message topic provide clues. A declaration alone does not locate
  an implementation. Check `confidence` and `reason` for ambiguous targets,
  routing, package and broker uncertainty. Dynamic expressions, custom wrappers
  and proxies can hide calls. Impact mode traces callers of servers and
  subscribers of publishers. Static associations cannot prove runtime delivery.
- The total compact JSON budget defaults to 6,000 characters (512–100,000).
  Check `omitted`, `omitted_links`, `omitted_impact` and `link_limit_reached`
  even on success. Limit scope or increase the budget if metadata alone is too
  large. At most 512 reachable links are materialized before output trimming.
- Exit 0 includes valid empty searches. Exit 3 still returns JSON on stdout
  with `partial: true` and member errors. Overall runtime errors exit 1 with JSON
  on stderr. Invalid CLI syntax exits 2.

## Manage snapshots

Status reads the active publication without running a model. A partial refresh
keeps successful members and reports failures separately. Project workers run
with independent configurations and locks. Keep worktrees clean for refresh.
Static refresh refuses to replace a complete knowledge base. For a model-backed
project refresh, pass `--project` and omit `--scan-only`. Each member uses its own
configured backend. A plain `rb-refresh` retains its single-workspace behavior.
Existing snapshots without contract locations use live extraction until rebuilt.

The plugin ships the [rb-context skill](../../skills/rb-context/SKILL.md).
For MCP-only hosts, launch one `rb-mcp --project /absolute/path/shop.json`
to expose only `get_context`. A client may narrow the bound project by alias.
A single-checkout server also offers `ask_project` and `refresh_project`.
