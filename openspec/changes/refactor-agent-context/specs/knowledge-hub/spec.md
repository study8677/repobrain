## ADDED Requirements

### Requirement: Request-local model execution

The engine SHALL bind model settings and credentials to the operation and SHALL sanitize diagnostic material before logging, persisting or returning it.

#### Scenario: Different workspaces share a long-lived process

- **WHEN** a custom endpoint request, a host-only request and a provider retry run concurrently or in sequence
- **THEN** every operation uses its own resolved backend and credentials
- **AND** the process environment is unchanged on success, failure and cancellation

#### Scenario: Diagnostics contain credential-shaped values

- **WHEN** a provider exception contains a synthetic credential marker
- **THEN** logs, stderr, status records, execution journals and rendered failures exclude the marker
- **AND** the failed operation and stage remain identifiable

### Requirement: Consistent publication and recovery

Every refresh entry point SHALL apply the same publication policy under the workspace lock. It SHALL publish only complete, validated generations and SHALL keep failure state consistent with persisted work.

#### Scenario: Invalid output or failed write

- **WHEN** required model output is absent, blank or malformed, or a required group artifact cannot be saved
- **THEN** the group and candidate fail, no placeholder is accepted and the active pointer is unchanged
- **AND** matching recovery reuses only completed artifacts that still pass validation

#### Scenario: Static refresh against model-backed knowledge

- **WHEN** static scan mode is requested through a single-workspace, project or MCP refresh, even with a forced rebuild
- **AND** the current generation contains model-backed knowledge
- **THEN** the operation reports the conflict without replacing that generation

#### Scenario: Completed group analysis is published

- **WHEN** the full or incremental workflow finalizes a generation
- **THEN** its routing inventory comes from the accepted documents or facts, with no discarded model-generated map
- **AND** usage distinguishes attempted calls, reported usage and unavailable measurements

### Requirement: Source-supported analysis artifacts

The engine SHALL make reusable model analysis available as versioned, scoped claims. Each accepted claim SHALL identify the source revision, relevant code, applicability and evidence. Validation SHALL distinguish locating a reference from establishing that the source supports the statement.

#### Scenario: A rule has an exception in another entry point

- **WHEN** the analyzed code guards a project refresh but a second entry point does not use the guard
- **THEN** the claim is limited to the checked path or explicitly describes the exception
- **AND** the system does not present it as a universal rule

#### Scenario: A claim is missing support

- **WHEN** the model cites an unknown path, invalid range or unrelated statement
- **THEN** that claim is excluded from supported facts and the coverage gap is visible
- **AND** missing required group output prevents publication

#### Scenario: A legacy generation has only Markdown

- **WHEN** the agent requests knowledge from a compatible older generation
- **THEN** legacy readers can still use it and the structured reader reports unavailable analysis where applicable
- **AND** no claim is treated as verified solely because the Markdown exists

### Requirement: Explicit answer coverage

The answer pipeline SHALL distinguish absent findings, unreadable input, execution failure and incomplete coverage across supported backends.

#### Scenario: Invalid concurrency or interrupted streaming

- **WHEN** the configured concurrency is invalid or a streaming request is cancelled
- **THEN** invalid configuration fails before model work, or the active stream is cancelled and cleaned up respectively
- **AND** no pending readers remain blocked

#### Scenario: Partial module coverage

- **WHEN** one selected document is unreadable and another provides usable findings
- **THEN** the response preserves the findings and names the missing coverage even if synthesis omits it
- **AND** all selected readers failing without usable findings yields an explicit error
