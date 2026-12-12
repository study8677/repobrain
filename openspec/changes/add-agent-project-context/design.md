## Decisions
A local JSON manifest scopes checkouts without merging Git histories. Only
explicitly supplied manifests can include external paths. MCP scope is fixed
by its launcher. Each refresh runs in an isolated child with bounded concurrency.

Context queries read live, eligible source and use published structural facts.
An optional, versioned field in the existing snapshot stores contract locations
for unchanged blobs. Existing snapshots and new projects can use live extraction.
No provider, generated answer or background refresh belongs on this path.
Return source-bound references, uncertainty, version metadata, omission counts
and explicit per-checkout failures. Keep matched source and inferred links separate.

## Rollout
Ship the agent skill and CLI together. Keep existing commands. Old engines
ignore the extra snapshot data. Removing the skill and using the prior CLI is
sufficient to stop using the new entry point.
