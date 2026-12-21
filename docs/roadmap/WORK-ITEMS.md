# Work item backlog
Status: Closed at M4-01 by owner decision O-06 (see [decision log](DECISION-LOG.md)). M1-01..M1-05 merged and M1 closed (main CI run 47326386021); M2-01 and M2-02 merged; M2-03 merged and its remediation #22 accepted and merged (PR #23, main CI run 47355710141); M2-04 merged and M2 closed (main CI run 47360071289); M3-01 merged and accepted (PR #27, main CI run 47419981389 at 180fdaa: 919 unit, 76 PostgreSQL integration); M3-02 merged (PR #29); M4-01 merged (PR #34, main CI run 48515271364 at 47b0f36: 1127 unit, 117 PostgreSQL integration). M3-03 (PR #31 closed unmerged), M4-02 and all later items are not planned. The table below is the original backlog, kept as a record.

| ID | Work item | Dependency | Evidence / acceptance |
|---|---|---|---|
| M0-01 | Review PRD, non-goals and standards applicability | — | owner GO; unresolved decisions listed |
| M0-02 | Review ADRs, sequencing, standards and security | M0-01 | decision log; approve M1 |
| M1-01 | Bootstrap uv package and Ruff/mypy/pytest | M0-02 | lockfile and local check commands pass |
| M1-02 | FastAPI health and API skeleton | M1-01 | endpoint and error contract tests |
| M1-03 | Compose PostgreSQL + Alembic | M1-02 | migration from empty DB and integration test |
| M1-04 | Scoped identity port, access-token validation and isolated signed fixture | M1-02 | valid/invalid token and deny-by-default tests, no deployable test bypass |
| M1-05 | Low-cost CI + first README run instructions | M1-03,04 | actual CI evidence; owner M1 gate |
| M2-01 | Domain value objects and risk calculation | M1-05 | boundary and invariant tests |
| M2-02 | Transfer planner and policy fixture | M2-01 | deterministic constraints and tie-break tests |
| M2-03 | Atomic simulated ERP and idempotency | M2-02 | duplicate/concurrent/rollback tests |
| M2-04 | Reproducible seed and domain review | M2-03 | fixture checksum, seed docs |
| M3-01 | Scripted model and provider contract | M2-04 | schema/timeout/failure tests |
| M3-02 | Typed read-only tools and policy checks | M3-01 | schema and auth negative cases |
| M3-03 | One approved live model adapter | M3-02 | bounded explicit smoke, no secret in logs |
| M4-01 | Versioned policy ingestion and ACL | M3-02 | version/authorization tests |
| M4-02 | Lexical/vector retrieval benchmark | M4-01 | labeled EN/TR metrics |
| M5-01 | Bounded single-agent read-only non-durable PoC | M3-03,M4-02 | golden workflow and PoC evidence |
| M6-01 | Framework and supervisor-worker graph comparison | M5-01 | same dataset comparative report and retain simpler design if warranted |
| M6-02 | Persistent checkpoint and dispatch | M6-01 | restart/duplicate dispatch tests |
| M7-01 | Proposal, approval and expiry | M6-02 | digest/scope/replay tests |
| M7-02 | Controlled action and reconciliation | M7-01,M2-03 | AC-04..07 |
| M7-03 | Scoped memory and evidence lifecycle | M7-02 | provenance/retention tests |
| M8-01 | Security and crash matrix | M7-03 | required negative/recovery suite |
| M8-02 | 200-case eval and MVP gate | M8-01 | AC-01..11 report |
| M9-01 | OTel traces, budgets and load drills | M8-02 | redacted trace and latency report |
| M10-01 | Vue console and E2E | M9-01 | run/approval browser tests |
| M11-01 | Compose candidate, recovery runbook | M10-01 | clean smoke/restore evidence |
| M11-02 | Optional approved AWS blueprint/deploy | M11-01 | plan, cost, actual deploy status |
| M12-01 | Role evidence and release demo | M11-01 | release checklist and owner decision |

## First implementation handoff (M1-01; only after M0 GO)
Before every item, complete the [standards gate](../engineering/WORK-ITEM-STANDARD-GATE.md). See the reference register for milestone mappings.

Goal: minimal installable typed Python package. Allowed paths: pyproject.toml, uv.lock, src/retailagent/__init__.py, tests/unit/test_package.py, .gitignore, README development section. No FastAPI, agent SDK, database or UI in this item. Select a supported Python minor and compatible tool versions against official docs; document supported runtime range, explicit build backend, PEP 621 metadata, src layout and pytest importlib mode unless justified otherwise. Lock dependencies; do not hand-edit uv.lock. RED import/version test, GREEN minimal package, refactor only if needed. Proposed commands: `uv sync --locked`, `uv run --locked pytest -q`, `uv run --locked ruff check .`, `uv run --locked ruff format --check .`, `uv run --locked mypy src`. Also run `uv lock --check` and `uv build` and verify wheel import in an isolated environment (or document a justified equivalent). Record real output and head SHA. Stop after handoff; M1-02 requires owner continuation.
