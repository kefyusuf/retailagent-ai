# ADR-0010: Verification and release gates

Status: Proposed | Date: 2026-12-03

## Context
The flagship inventory-transfer workflow must demonstrate the target Tech Lead capabilities without unnecessary production complexity. See [PRD](../product/PRD.md) and [architecture](../architecture/SYSTEM-ARCHITECTURE.md).

## Proposed decision
Deterministic business oracle, model eval and evidence-based acceptance.

## Alternatives
LLM self-report or coverage alone.

## Consequences
The decision constrains the implementation and introduces validation work; it is not yet an accepted requirement. Revisit when evidence contradicts the hypothesis, not merely to add technology. Document migration cost and risk in any superseding ADR.

## Validation and acceptance
M8 measured reports and required test results; no fabricated PASS.
Owner acceptance and evidence reference required before status changes to Accepted.
