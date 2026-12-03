# ADR-0002: Python and FastAPI

Status: Proposed | Date: 2026-12-03

## Context
The flagship inventory-transfer workflow must demonstrate the target Tech Lead capabilities without unnecessary production complexity. See [PRD](../product/PRD.md) and [architecture](../architecture/SYSTEM-ARCHITECTURE.md).

## Proposed decision
Use typed Python 3.12+ and FastAPI; uv, pytest, Ruff, mypy.

## Alternatives
Other backend languages or frameworks.

## Consequences
The decision constrains the implementation and introduces validation work; it is not yet an accepted requirement. Revisit when evidence contradicts the hypothesis, not merely to add technology. Document migration cost and risk in any superseding ADR.

## Validation and acceptance
M1 compatibility lock and API tests; avoid unverified version pins.
Owner acceptance and evidence reference required before status changes to Accepted.
