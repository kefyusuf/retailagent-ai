# ADR-0009: Knowledge and memory trust

Status: Proposed | Date: 2026-12-03

## Context
The flagship inventory-transfer workflow must demonstrate the target Tech Lead capabilities without unnecessary production complexity. See [PRD](../product/PRD.md) and [architecture](../architecture/SYSTEM-ARCHITECTURE.md).

## Proposed decision
Versioned scoped policies; hybrid retrieval; no automatic learned policy promotion.

## Alternatives
Unfiltered vector search, conversation as authority.

## Consequences
The decision constrains the implementation and introduces validation work; it is not yet an accepted requirement. Revisit when evidence contradicts the hypothesis, not merely to add technology. Document migration cost and risk in any superseding ADR.

## Validation and acceptance
ACL, citation and EN/TR evaluation; conflict abstention.
Owner acceptance and evidence reference required before status changes to Accepted.
