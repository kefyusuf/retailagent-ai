# ADR-0006: Bounded supervisor-worker

Status: Proposed | Date: 2026-12-03

## Context
The flagship inventory-transfer workflow must demonstrate the target Tech Lead capabilities without unnecessary production complexity. See [PRD](../product/PRD.md) and [architecture](../architecture/SYSTEM-ARCHITECTURE.md).

## Proposed decision
Start single agent; introduce specialized workers only for measurable benefit.

## Alternatives
Peer swarm or all deterministic pipeline.

## Consequences
The decision constrains the implementation and introduces validation work; it is not yet an accepted requirement. Revisit when evidence contradicts the hypothesis, not merely to add technology. Document migration cost and risk in any superseding ADR.

## Validation and acceptance
M6 compare quality, cost and reliability to baseline; keep simpler path if no benefit.
Owner acceptance and evidence reference required before status changes to Accepted.
