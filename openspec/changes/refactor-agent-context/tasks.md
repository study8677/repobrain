# Delivery checklist

This checklist tracks local implementation. See [observations and limitations](../../../docs/OPTIMIZATION_AUDIT.md) for the original baseline and actual validation scope. Release and remote CI remain separate from a local pass.

## 1. Establish safety and correctness

- [x] 1.1 Exercise real model construction without network calls under two scoped workspaces, sequentially and concurrently. Remove request-time environment writes. Cover an exception, no key, a custom endpoint, a host runner and failover. Start with `test_create_model.py`, `test_hub_providers.py` and `test_mcp_workspace_scope.py`.
- [x] 1.2 Inject synthetic markers into reader, synthesis, retry, provider and refresh failures. Redact before truncation, logging, persistence and rendering, including CLI JSON, MCP, warnings, debug output, status and execution journals. Preserve useful failure context.
- [x] 1.3 Reproduce the pre-wrapper v2 cache with unchanged Git blobs, both empty and mixed. Invalidate incompatible extraction results. Compare source-only, prior-index and current-index links, impacts and omissions. Verify the query never writes knowledge. Covered by `test_context_index_upgrade.py` and `test_context_pipeline.py`.
- [x] 1.4 Reject absent and blank model outputs before converting to text. Inject group write errors and interrupted runs. Persist truthful candidate and group failure states, retain the prior generation and prove a clean resume. Extend `test_ask_fallback_detection.py`, `test_incremental_recovery_integrity.py` and `test_true_incremental_refresh.py`.
- [x] 1.5 Apply the scan-only protection under the common refresh lock. Confirm project, single-checkout and MCP refresh agree for an existing full generation, including a forced rebuild. Extend `test_project_pipeline.py` and `test_mcp_workspace_scope.py`.
- [x] 1.6 Reject invalid concurrency before model work. Verify streaming against installed supported SDK versions, including cancellation. Report unreadable selected documents, failed readers and synthesis failures without hiding valid findings. Test one, some and all missing in `test_ask_partial_results.py`.

## 2. Separate responsibilities without changing valid results

- [x] 2.1 Move group identity, layout and snapshot reading below refresh orchestration. Remove imports from read-only context code into incremental execution. Confirm configuration fingerprints, legacy documents, branch selection and reader leases still work.
- [x] 2.2 Share group execution, output validation, retries and usage accounting across full and incremental refresh. Keep separate planning and recovery rules. Ensure the finalizer checks source state once before promotion. Preserve parallel stage execution and valid per-group progress.
- [x] 2.3 Remove the discarded map generation after comparing the published map, registry, group coverage and routing on standard, compact and resumed runs. Count actual model attempts including planning and verification. Test with `test_p2_perf_and_telemetry.py` and `test_refresh_incremental_resume.py`.
- [x] 2.4 Separate ask routing, loading, reading, synthesis and rendering. Share document inventory and coverage across host and provider paths. Keep public string APIs, CLI JSON fields and notices. Test the single-document shortcut and partial responses.
- [x] 2.5 Separate contract extraction, scoped joins, impact traversal and packing. Preserve HTTP/RPC/event ambiguity and reference semantics. Verify CLI/MCP parity including explicit root binding and nonzero partial exits.
- [x] 2.6 Align doctor diagnostics with the actual operation for process values, exported dotenv entries and mixed API/host settings. Keep independent CLI installation, existing aliases and templates. Exercise CLI-only and engine-installed cases.

## 3. Deliver an end-to-end context workflow

- [x] 3.1 Freeze a single-repository rule with an exception and a multi-repository refund change with a v1 decoy. Define expected evidence, forbidden claims, edit locations, tests and stale variants before implementation.
- [x] 3.2 Generate versioned group facts, aliases, constraints and test evidence with a model. Validate citations, conditions and conflicts, and derive legacy Markdown and the routing inventory from accepted content. Cover malformed output and recovery.
- [x] 3.3 Retrieve the single-repository rule from a natural-language task, bind the rule to its actual entry points, and invalidate it after a dirty edit. No manual anchor or model calls during the offline query.
- [x] 3.4 Build scoped project flows from member analyses and static contract evidence. Include cross-repository review of ambiguous relationships when authorized. Verify the refund trace, same-name decoy, third hop, cycle, missing checkout, changed topic, new consumer and restricted scope.
- [x] 3.5 Expose the versioned result through CLI and MCP. Check v1 readers unchanged. At 6,000 characters retain the key trace and coverage in the 3/20/40/100 repository benchmark. Verify version-bound continuation, details and stale-reference rejection.
- [x] 3.6 Let explicit model answers consume the same validated evidence. Preserve existing single-repository ask behavior and manifest MCP tool permissions. Verify that a model cannot fabricate a verified path or hide a coverage warning.
- [x] 3.7 Reconcile user-facing claims with behavior. Update English, Chinese and Spanish usage, agent examples and templates. Exercise packaging, migration, old-client use and rollback with `test_context_discovery.py`, `test_plugin_packaging.py` and the clean install check.

## 4. Prove value for the coding agent

- [x] 4.1 Freeze independent held-out tasks and hidden checks. Compare native tools, static context, precomputed AI context and explicit deep analysis. Include the same deep analysis without precomputed facts to separate its contribution.
- [x] 4.2 Report successful changes, missing and unnecessary edits, unsupported claims, tool calls, time and total model usage by task and repository count. Include failed runs, build and refresh work. Investigate regressions before changing defaults.
- [x] 4.3 Run `pytest engine/tests/ cli/tests/`, `python scripts/check_repo_contract.py` and `openspec validate refactor-agent-context --strict`. Run the local entrypoint and packaging checks on the candidate revision.

## Release gate

Before release, verify hosted Linux and Windows CI on the exact remote revision. This local change does not publish a release.
