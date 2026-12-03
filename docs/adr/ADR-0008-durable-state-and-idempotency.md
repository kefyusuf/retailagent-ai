# ADR-0008: Durable state and idempotency

Status: Proposed | Date: 2026-12-03

## Context
The flagship inventory-transfer workflow must demonstrate the target Tech Lead capabilities without unnecessary production complexity. See [PRD](../product/PRD.md) and [architecture](../architecture/SYSTEM-ARCHITECTURE.md).

## Proposed decision
PostgreSQL authoritative state, checkpoint references, outbox and stable action keys.

## Alternatives
In-memory execution, blind retries.

## Consequences
The decision constrains the implementation and introduces validation work; it is not yet an accepted requirement. Revisit when evidence contradicts the hypothesis, not merely to add technology. Document migration cost and risk in any superseding ADR.

## Validation and acceptance
Crash matrix; one logical effect and independent reconciliation.
Owner acceptance and evidence reference required before status changes to Accepted.
