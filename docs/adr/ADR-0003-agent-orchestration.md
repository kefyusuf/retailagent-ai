# ADR-0003: Agent orchestration

Status: Proposed | Date: 2026-12-03

## Context
The flagship inventory-transfer workflow must demonstrate the target Tech Lead capabilities without unnecessary production complexity. See [PRD](../product/PRD.md) and [architecture](../architecture/SYSTEM-ARCHITECTURE.md).

## Proposed decision
Evaluate LangGraph as primary; isolated OpenAI Agents SDK comparison.

## Alternatives
Custom state machine, ADK, CrewAI.

## Consequences
The decision constrains the implementation and introduces validation work; it is not yet an accepted requirement. Revisit when evidence contradicts the hypothesis, not merely to add technology. Document migration cost and risk in any superseding ADR.

## Validation and acceptance
Compare single/multi-agent and framework on identical workflow, checkpoint/approval and cost; M5/M6.
Owner acceptance and evidence reference required before status changes to Accepted.
