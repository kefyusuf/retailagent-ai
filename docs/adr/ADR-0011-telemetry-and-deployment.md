# ADR-0011: Telemetry and deployment

Status: Proposed | Date: 2026-12-03

## Context
The flagship inventory-transfer workflow must demonstrate the target Tech Lead capabilities without unnecessary production complexity. See [PRD](../product/PRD.md) and [architecture](../architecture/SYSTEM-ARCHITECTURE.md).

## Proposed decision
Local-first Compose; OTel; evaluate ECS/RDS candidate after verified MVP.

## Alternatives
Kubernetes immediately; cloud-only dev.

## Consequences
The decision constrains the implementation and introduces validation work; it is not yet an accepted requirement. Revisit when evidence contradicts the hypothesis, not merely to add technology. Document migration cost and risk in any superseding ADR.

## Validation and acceptance
M9–M11 load, recovery and cost plan; actual cloud only with owner GO.
Owner acceptance and evidence reference required before status changes to Accepted.
