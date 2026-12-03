# ADR-0005: PostgreSQL and pgvector

Status: Proposed | Date: 2026-12-03

## Context
The flagship inventory-transfer workflow must demonstrate the target Tech Lead capabilities without unnecessary production complexity. See [PRD](../product/PRD.md) and [architecture](../architecture/SYSTEM-ARCHITECTURE.md).

## Proposed decision
Use one relational store and pgvector for policy retrieval.

## Alternatives
Dedicated vector DB, separate relational and search systems.

## Consequences
The decision constrains the implementation and introduces validation work; it is not yet an accepted requirement. Revisit when evidence contradicts the hypothesis, not merely to add technology. Document migration cost and risk in any superseding ADR.

## Validation and acceptance
M4 retrieval and ACL benchmark; justify separate DB only by need.
Owner acceptance and evidence reference required before status changes to Accepted.
