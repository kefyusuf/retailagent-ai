# ADR-0007: Controlled tool execution

Status: Proposed | Date: 2026-12-03

## Context
The flagship inventory-transfer workflow must demonstrate the target Tech Lead capabilities without unnecessary production complexity. See [PRD](../product/PRD.md) and [architecture](../architecture/SYSTEM-ARCHITECTURE.md).

## Proposed decision
Typed allowlist and deterministic policy; D2 human approval bound to payload.

## Alternatives
Direct SQL, LLM-only guardrails.

## Consequences
The decision constrains the implementation and introduces validation work; it is not yet an accepted requirement. Revisit when evidence contradicts the hypothesis, not merely to add technology. Document migration cost and risk in any superseding ADR.

## Validation and acceptance
Negative tests, stale/tamper/expiry and scope checks before exposing D2.
Owner acceptance and evidence reference required before status changes to Accepted.
