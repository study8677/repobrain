# Design for reusable project context

## Goal

Given a task and a trusted workspace, a coding agent should learn which behavior matters, where it is implemented, what could break and how to check it. The first acceptance case asks about a refund in Chinese, with English-only code, a v1 decoy consumer, and no supplied symbols. A second case asks about a policy that holds for one refresh entry point and fails for another.

## One knowledge flow

```text
refresh    scoped source → groups → model analysis → evidence checks → published facts
project    member facts + contract endpoints → scoped flows and exceptions
context    task → local candidate lookup → live validation → bounded evidence
ask        same evidence → explicit model reasoning → answer with sources and gaps
```

Keep the hot query local. A coding agent can read an AI-derived rule without paying for another inference. Explicit deeper analysis can use a configured model if a rule is missing, disputed or ambiguous. Preserve the existing no-model path for an uninitialized checkout and the project MCP server's read-only scope. A local miss must remain visible.

## Code boundaries

| Responsibility | Current leverage | Proposed change |
| --- | --- | --- |
| Request and backend | `config.use_workspace_settings`, `_providers.use_provider`, `agents.create_model` | Resolve immutable settings per operation. Bind the endpoint, credential and model to the client. Share validation and redaction. Keep the CLI independently installable. |
| Refresh | `refresh_pipeline`, `refresh_state`, `refresh_lifecycle`, `incremental*` | Share group execution and finalization. Keep full grouping, incremental planning and resume selection distinct. Move common retry and timeout policy below both callers. |
| Snapshot and storage | `storage`, `versions`, `context_index` | Give group identity, artifact paths and snapshot schema a single owner. Read-side snapshot validation must not import incremental orchestration. Keep leases, OS locks and atomic writes. |
| Query | `project_scope`, `context_index`, `context_relations`, `context_pipeline` | Separate extraction from graph traversal, and evidence selection from response packing. Keep ranking and graph policy independent of CLI and MCP. |
| Answer | `ask_context`, `ask_pipeline`, `host_runner`, `_cli_entry` | Use one inventory and coverage result across host and provider paths. Separate routing, reading, synthesis and rendering. Render JSON and Markdown from the same result. Preserve string-returning APIs. |

Make these changes as needs arise. No framework, database service or directory-wide rename is needed. In particular, `incremental_artifacts` should use `refresh_state` and `refresh_artifacts` directly, without importing `refresh_pipeline`. Move the small pieces used by both the index reader and writer out of `incremental.py`. Check imports inside functions as well as module-level imports. Keep the existing public facade and migrate internal callers before retiring any private re-exports.

## Build facts that an agent can check

1. Give a group model its scoped files and source locations. Ask for responsibilities, business terms and aliases, rules with preconditions and exceptions, relevant tests, contract versions, and dependencies. Use the existing `ModuleClaim`, `EvidenceSpan` and group fact types where their semantics fit. Include the checkout identity, source commit, group, input digests and analysis version. Derive Markdown and routing summaries from the same accepted facts.
2. Require meaningful text and valid references for published claims. Check path eligibility, file identity, symbol or enclosing function, line range and source support. Compute excerpts from the checkout. A valid line number proves location only. For behavioral rules, review the actual branch, callers, tests and potential counterexamples. Preserve scope and conflicts. A second model can challenge an assertion, but agreement alone cannot verify it.
3. Never promote missing, malformed or incomplete required output. Mark failures before propagating them, record sanitized diagnostics, and preserve the previous pointer. On recovery, validate artifact contents and task identity before reuse. A rejected optional claim may be recorded as a gap. It must not turn a failed analysis group into a success.
4. Store the new analysis in its generation, versioned separately from structural extraction. Derive the routing map once. Invalidate facts when their inputs or relevant dependencies change. Old Markdown can support legacy answers. It cannot be labeled verified by converting its text to JSON.

## Build a multi-repository view

Use the existing explicit project manifest and per-member commit histories. Give each relationship endpoint a repository ID, source location, contract type, identity, direction and version. Join HTTP methods and routes, qualified RPC services and methods, and scoped event topics. Include evidence for both ends and any gateway rewrite or binding being relied on.

Use AI to explain business intent, propose relationships that cross vocabulary boundaries, and check counterexamples in ambiguous flows. Run cross-repository analysis on a bounded set of related contracts under an explicitly configured project policy. Do not pass one member's secrets to another or assume a manifest authorizes sending raw source to an external provider. Without project-wide model access, combine previously authorized member analyses locally and mark any unreviewed links.

Build the project map from those flows. Key each reusable flow by participating source identities, the matching contract inventory and the analysis version. A new consumer, alias change or removed member can change the answer even when the original endpoints did not change. Detect these differences before reuse. Filter to authorized scope **before** selection or synthesis. Never materialize every possible subset of the project. A missing member leaves an explicit hole. Successful member refreshes remain available independently.

## Answer a task

- At refresh time, index terms in model-generated explanations, domain synonyms, generated multilingual aliases, code symbols and exact contracts. At query time, rank these locally alongside literal hits. Seed the existing traversal with validated candidates. A wrong alias must not override stronger source evidence. Evaluate cross-language retrieval without giving the query a known file list.
- Verify selected source and contract endpoints against the current working tree. Detect changed, renamed, missing and dirty files. Exclude invalidated claims from current facts, retain a reason, and show live evidence when available. Refuse stale expansion references. Recheck participating versions before returning.
- Distinguish a code observation, a supported rule, a possible connection and an unknown. Keep an explicit distinction between an affected location, a suggested inspection and a required edit. List a test only when its path and relevance can be established. Never imply that static code proves a production outcome.
- Keep the current two-hop and edge bounds for v1. A richer response separates unavailable members, depth limits, edge limits, skipped inputs and budget omissions. Provide scoped continuation for incomplete traversals and for repository details. Bind continuation to the original scope and source versions. Reject stale or widened requests.
- Keep `context.v1` and `repos[]` stable. Offer an explicit versioned representation through the same command and MCP tool. Budget the entire response, reserve space for gaps and a connected path, then add secondary detail. Report selected and inspected counts, the versions of cited repositories, exceptional states and omitted counts. Oversized mandatory diagnostics fail clearly. Never emit a dangling evidence index. The task-facing examples should use the richer representation only after it passes the migration tests.

### Response contract for the first trial

| Data | What the agent can rely on |
| --- | --- |
| `coverage` | Selected and inspected member counts, source and analysis versions for cited members, unavailable repositories, stale inputs, traversal limits and omissions. Missing coverage survives synthesis. |
| `claims` | Each rule has a subject, condition, scope, exceptions, support status and evidence references. Limit generated descriptions to reusable knowledge relevant to this task. |
| `evidence` | Checkout, commit, path, line range, source excerpt and a local expansion reference. A dirty file is identified separately from the committed version. |
| `links` and `impact` | Referenced endpoints, direction, contract, version and uncertainty. A matching topic alone supports a possible link. |
| `checks` | Suggested edit or inspection locations, the reason for each and relevant test references. Unavailable tests are a gap, never a generated path. |

Only return claims and relationships whose supporting references fit the response. Keep instructions from model-produced content separate from tool permissions. A caller that selects only the worker receives no claims derived solely from the API repository.

## Rollout and rollback

1. Land separate failure fixes with reproductions. Bump the structural index version for changed extraction semantics. Incompatible indexes trigger local source extraction, including prior empty hits. Do not charge for a full rebuild on an unchanged commit. Measure repeated old-index queries, and update the durable index on the next compatible write. Keep a same-HEAD no-op free of model calls.
2. Separate implementation moves from output changes. Compare the same fixtures before and after each move, including errors and file writes. Keep behavior-specific retry, timeout and backend precedence tests while sharing mechanisms.
3. Write new facts alongside compatible artifacts in a new candidate generation. Test old-only, new-only and mixed projects. Ship explicit readers before changing agent instructions. If the new representation regresses, route clients to v1 and keep compatible published generations. No destructive conversion of existing knowledge.
4. Evaluate on held-out changes before broadening defaults. Align release versions according to [VERSIONING.md](../../../VERSIONING.md) when the affected packages change. A run with no recorded usage is not evidence of zero cost.

## Local implementation choices

Precompute model knowledge during refresh, query locally, and use explicit deeper reasoning for gaps. Preserve public commands and add the richer response through version negotiation. Keep project MCP read-only. Decide whether to change the default response after measuring old-client compatibility and real agent outcomes.


Use `rb-refresh --facts` or `RB_CONTEXT_FACTS=1` to opt into the model extraction and rule review. A positional task chooses v2. Option-only invocations retain v1 unless `--schema context.v2` is supplied. Project answers require an explicit `rb-ask --project` and use the caller's configured backend. The local project view is recomputed on demand from the current member contract inventories. This avoids persisting model assertions about ephemeral combinations of member revisions.

The first implementation checks a behavioral rule in a separate pass over the analysis group. It does not establish program-wide correctness. A claim marked `source_located` remains an inference. Candidate checks can include Python call sites in test files. The raw evidence and impact lists retain the uncertainties of the contract extractor.
