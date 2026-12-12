## ADDED Requirements
### Requirement: Scoped evidence
The engine SHALL provide coding agents a single local, model-free evidence query across the selected checkouts.

#### Scenario: Inspect related repositories
- **WHEN** the agent supplies anchors in a multi-repository project
- **THEN** the response identifies each source by checkout, version, path and line range
- **AND** expansion validates the current contents and scope before reading

#### Scenario: Missing or dirty repository
- **WHEN** one checkout is missing or has work in progress
- **THEN** missing coverage is explicit and current files supersede obsolete knowledge

### Requirement: Contract and impact evidence
The engine SHALL distinguish inferred HTTP, RPC and event associations from observed code.

#### Scenario: Shared names
- **WHEN** a service contract has several potential consumers
- **THEN** affected candidates are traceable to evidence and ambiguity is preserved

### Requirement: Project operations
The engine SHALL isolate repository refresh, configuration and failure states.

#### Scenario: Partial refresh
- **WHEN** a member fails to refresh
- **THEN** other members still report their results and the aggregate exits nonzero

### Requirement: Agent integration
The plugin SHALL describe automatic context discovery and the server SHALL preserve explicit scope.

#### Scenario: Multiple advertised roots
- **WHEN** a client advertises unrelated roots to a server bound to one workspace
- **THEN** the server retains its explicit selection
