## ADDED Requirements

### Requirement: Task-focused retrieval from published analysis

The context engine SHALL allow a coding agent to submit a task in a selected scope and retrieve relevant published analysis with live source evidence. The local query SHALL remain read-only and make zero model calls.

#### Scenario: A natural-language task has no code identifiers

- **WHEN** an agent submits a Chinese question about an English-language project with compatible indexed business terms and no anchors or file hints
- **THEN** the richer response identifies the relevant rule, its conditions, source locations and applicable tests or missing evidence
- **AND** stale or conflicting analysis cannot override current code

#### Scenario: No model knowledge is present

- **WHEN** a checkout is uninitialized or has only static indexes
- **THEN** the local source query remains usable and the richer response indicates that model analysis is unavailable
- **AND** it never initiates a model request or refresh

#### Scenario: Prior extraction rules cached an empty result

- **WHEN** an earlier index contains empty or mixed results for an unchanged file whose relation semantics have changed
- **THEN** the reader uses current extraction rules and yields the same relations as a fresh source query
- **AND** the query leaves published artifacts and the active pointer untouched

### Requirement: Scoped business flows and change impact

The system SHALL combine member analyses with current contracts to show how a task spans repositories. It SHALL separate observed endpoints, inferred relationships, potential edits and unknowns, and restrict all results to the authorized scope.

#### Scenario: A refund flows across a versioned event

- **WHEN** an unhinted question asks who handles an approved refund across a web client, API, v2 worker and v1 legacy worker
- **THEN** the response links the request, publisher and v2 subscriber with endpoint evidence and appropriate uncertainty
- **AND** the v1 consumer is excluded from v2 impact, and no runtime payment result is asserted

#### Scenario: A consumer changes or becomes unavailable

- **WHEN** a member changes its subscription, a new consumer appears, a checkout is missing or the user narrows the scope
- **THEN** the affected flow is revalidated, returned claims respect the selected scope and unavailable coverage is explicit
- **AND** prior links cannot survive on the strength of the cached project map alone

#### Scenario: A deeper answer is explicitly requested

- **WHEN** an authorized model answer uses the retrieved context
- **THEN** it preserves source identity, scope and coverage gaps
- **AND** a generated assertion cannot acquire verified status without supporting evidence

### Requirement: Bounded interoperable evidence

CLI and MCP SHALL offer the same versioned evidence semantics while preserving `context.v1` fields and existing scope and exit behavior.

#### Scenario: Many repositories compete with the evidence budget

- **WHEN** the richer representation is requested for the refund scaling fixtures with a 6,000-character budget
- **THEN** the first response fits the total serialized budget and preserves the two relevant links, their evidence, inspected scope and coverage summary
- **AND** the agent can retrieve remaining member details without widening scope

#### Scenario: Traversal or output is limited

- **WHEN** depth, edge count or serialization budget prevents returning a complete result
- **THEN** the response distinguishes the reason, retains valid references and supplies a safe continuation where possible
- **AND** a stale continuation is rejected and a budget smaller than mandatory diagnostics produces an explicit error
