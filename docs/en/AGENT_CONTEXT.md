# Evidence for coding agents

The Engine installs `rb-context`. It returns JSON using local Git checkouts. No
model, credentials, background service or `rb init` are required for a query.
The optional `rb context` wrapper forwards the same arguments. Use `rb-ask` for
a separate model-generated answer.

## Start with a business question

```bash
rb-refresh --facts
rb-context "Which rules limit pickup reservations?" --impact
```

Add `--project shop.json` to both commands for a trusted project. The example
manifest below also works with `rb context` and `rb refresh`.

- `--facts` calls the configured model per checkout. It extracts domain terms,
  conditions, exceptions and source citations. A separate model pass challenges
  behavioral rules in each group. Set `RB_CONTEXT_FACTS=1` to keep this mode
  across refreshes. Switching modes can trigger a full rebuild. Repeat the same
  command to resume. For a model-free build use `--scan-only` on its own.
- A positional question requests `context.v2` locally. The original option-only
  queries still default to `context.v1`. Add `--schema context.v2` to combine
  the richer response with exact anchors. Cross-language matches depend on
  terms in the analysis. Use code identifiers if the vocabulary is incomplete.
- `rb-ask "question" --project shop.json --repo api --repo worker --json`
  explicitly sends selected evidence to the **calling workspace's model**.
  Specify the configuration directory via `--workspace`. Omit the manifest
  to keep single-repository answering. Evidence-based host commands run in
  an empty working directory and must be on PATH or use an absolute path.
  Use only trusted host commands.

### Read context.v2

- `coverage` counts selected and inspected members, skipped inputs and analysis
  states. `absent`, `static` and `legacy` denote no structured knowledge.
  `stale` or `invalid` excludes affected claims. Read `limitations` and the
  `omitted*` counts even if `partial` is false.
- A claim's `index` points into this page's evidence. `source_located` means
  the referenced symbol and quotation were located. `reviewed` records an
  independent model review. Check scope, conditions and exceptions before
  relying on a claim. `checks` are suggested inspection and test locations.
  Python call sites in test files are candidates. No tests are executed by a query.
- Reissue the same query with `--cursor "$CURSOR"` using a value from
  `continuations`. Use `repos` for member details starting with the full sorted
  scope, `evidence` for later evidence or `depth` to go beyond two hops, up to
  eight. Indices are local to each page. Rerun from the beginning if stale.
- MCP clients can send `{"task":"Who credits refunds?","schema":"context.v2","impact":true}`
  to `get_context`. The project server exposes this read-only tool only.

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

Repeated `--workspace` has no aliases: each directory name becomes the
repository ID. The name must start with a letter, digit or underscore, continue
with letters, digits, dots, dashes or underscores, and be at most 128
characters. No two paths may share a name. `./api` and `./web-app` work.
`./web app` and `./.web` are rejected. Quoting only gets a path through the
shell: `--workspace "./web app"` still produces the invalid ID `web app`. Keep
the directory and assign the alias in a manifest instead:

```json
{
  "project": "shop",
  "members": [
    {"id": "web", "root": "./web app"},
    {"id": "api", "root": "./api"}
  ]
}
```

Query it with `--project shop.json` and refer to the member as `web`. Repeated
`--workspace` cannot be combined with `--project`.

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

## Read the base context.v1 result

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
- Static contract relation extraction covers `.py`, `.js`, `.jsx`, `.ts`, `.tsx`,
  `.mjs`, `.cjs`, `.mts`, `.go`, `.java`, `.kt`, `.kts`, and `.proto`. Other
  indexed source formats—including `.vue`—are eligible for literal text search
  and index inspection as text-only evidence, but are excluded before lexing
  during relation extraction and do not produce contract links or impact edges.
  This is a static coverage boundary, not evidence of runtime behavior.
- The total compact JSON budget defaults to 6,000 characters (512–100,000).
  Check `omitted`, `omitted_links`, `omitted_impact` and `link_limit_reached`
  even on success. Limit scope or increase the budget if metadata alone is too
  large. At most 512 reachable links are materialized before output trimming.
- Exit 0 includes valid empty searches. Exit 3 still returns JSON on stdout
  with `partial: true` and member errors. Overall runtime errors exit 1 with JSON
  on stderr. Invalid CLI syntax exits 2.

An explicit `rb-ask --project … --json` also exits 3 for unavailable members,
preserving findings and limitations with `partial: true`.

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
A single-checkout server also offers `ask_project`, `refresh_project`,
`list_pitfalls`, `record_pitfall`, `record_decision`, `extract_pitfalls`,
`log_mistake`, `rebaseline_anchors` and `diagnose_living_knowledge`, for 10
tools in total. See
[MCP client compatibility](../../cli/README.md#mcp-compatibility) for their
arguments and strict validation.
