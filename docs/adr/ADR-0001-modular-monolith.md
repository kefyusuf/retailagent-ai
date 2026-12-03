# ADR-0001: Modular monolith

Status: Proposed | Date: 2026-12-03

## Context
The flagship inventory-transfer workflow must demonstrate the target Tech Lead capabilities without unnecessary production complexity. See [PRD](../product/PRD.md) and [architecture](../architecture/SYSTEM-ARCHITECTURE.md).

## Proposed decision
Single deployable codebase with API/worker separation; avoid distributed service overhead.

## Alternatives
Microservices; single synchronous API.

## Consequences
The decision constrains the implementation and introduces validation work; it is not yet an accepted requirement. Revisit when evidence contradicts the hypothesis, not merely to add technology. Document migration cost and risk in any superseding ADR.

## Validation and acceptance
Prove module boundaries and worker recovery; reconsider only on measured scaling or ownership need.
Owner acceptance and evidence reference required before status changes to Accepted.
