# Change: Make AI analysis usable by coding agents across repositories

## Why

An agent can ask which service credits an approved refund without knowing the event name. Today the local context query looks for literal terms and static contracts. A separate single-checkout answer path can read AI-generated module documents. Even a completed refresh does not give the main evidence query the business vocabulary or constraints that the analysis uncovered.

The goal is to **reuse project understanding during a code change**. For one checkout, add the rules, exceptions and relevant tests that an agent could miss when searching for a symbol. For a project, connect the producers, consumers and version-specific contracts that determine what else must change.

## What Changes

- Keep one refresh workflow and one task-focused context workflow across CLI and MCP. Keep explicit model-generated answers as a consumer of the same evidence.
- Separate request configuration, verified document generation, publication and query assembly. Fix isolation, diagnostics, unsafe success states and outdated structural indexes in independently reviewable changes.
- Save versioned facts and source references alongside existing module artifacts. Derive a project view from scoped member facts and validate each relationship against the participating revisions.
- Provide a versioned, bounded response with relevant rules, candidate links, likely edit and test locations, and explicit gaps. Preserve existing callers and the offline behavior of local context queries.
- Measure complete coding tasks with and without the extra analysis. Include model work at refresh and query time in the comparison.

## Impact

- Affects [knowledge-hub](specs/knowledge-hub/spec.md) and [agent-context](specs/agent-context/spec.md). Extends the existing project context, automatic refresh and commit selection proposals.
- Main code areas are `engine/repobrain_engine/hub/`, engine entry points, the thin CLI, agent instructions, examples and their tests.
- The [design](design.md) describes migration and rollback. The [checklist](tasks.md) distinguishes local validation from release gates.
- See the [baseline and worked examples](../../../docs/OPTIMIZATION_AUDIT.md) for observed failures, experiment limits and delivery order.
