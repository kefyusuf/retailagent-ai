# ADR-0004: Provider-independent gateway

Status: Proposed | Date: 2026-12-03

## Context
The flagship inventory-transfer workflow must demonstrate the target Tech Lead capabilities without unnecessary production complexity. See [PRD](../product/PRD.md) and [architecture](../architecture/SYSTEM-ARCHITECTURE.md).

## Proposed decision
Typed port, fake first and one live provider; explicit capability and privacy checks.

## Alternatives
Direct SDK usage in application; generic proxy.

## Consequences
The decision constrains the implementation and introduces validation work; it is not yet an accepted requirement. Revisit when evidence contradicts the hypothesis, not merely to add technology. Document migration cost and risk in any superseding ADR.

## Validation and acceptance
M3 contract tests; no fallback crossing trust boundary.
Owner acceptance and evidence reference required before status changes to Accepted.
