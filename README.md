# RetailAgent AI

Production-oriented agentic AI for retail inventory operations. An independent portfolio project using synthetic data and simulated enterprise systems; no affiliation with LC Waikiki and no access to its systems.

## Status
Foundation v0.1 with an API skeleton only (M1-02): installable package and a FastAPI app exposing liveness/readiness probes and RFC 9457 problem details. No business endpoints, database, agents, cloud deployment, model benchmarks or production claims yet.

## Flagship workflow
Identify seven-day stockout risks for a region, propose feasible transfers with policy citations, obtain an authorized human approval, execute in a simulated ERP, and independently reconcile the resulting transfer. Deterministic code owns business arithmetic, authorization and side effects; LLMs interpret and coordinate.

## Start here
- [PRD](docs/product/PRD.md) — scope, personas, requirements.
- [Architecture](docs/architecture/SYSTEM-ARCHITECTURE.md) and [domain model](docs/architecture/DOMAIN-MODEL.md).
- [ADR index](docs/adr/README.md) — proposed decisions and validation gates.
- [Roadmap](docs/roadmap/ROADMAP.md), [work items](docs/roadmap/WORK-ITEMS.md), [acceptance](docs/product/MVP-ACCEPTANCE.md).
- [Standards and conventions](docs/engineering/STANDARDS-AND-CONVENTIONS.md), [work item gate](docs/engineering/WORK-ITEM-STANDARD-GATE.md), [M0 review](docs/engineering/M0-STANDARDS-REVIEW.md).
- [Engineering playbook](docs/engineering/ENGINEERING-PLAYBOOK.md) and [AGENTS.md](AGENTS.md).
- [Orchestration](docs/contracts/ORCHESTRATION-CONTRACT.md), [tools](docs/contracts/TOOL-CONTRACT.md), [provider](docs/contracts/MODEL-PROVIDER-CONTRACT.md), [verification](docs/contracts/VERIFICATION-CONTRACT.md).
- [RAG and memory](docs/architecture/KNOWLEDGE-MEMORY.md), [security](docs/security/THREAT-MODEL.md), [evaluation](docs/evaluation/EVALUATION-STRATEGY.md), [operations](docs/operations/OPERATIONS.md).
- [Role evidence map](docs/engineering/ROLE-EVIDENCE.md).

## Planned stack
Python 3.12+, FastAPI, Pydantic, SQLAlchemy, Alembic, PostgreSQL/pgvector, LangGraph, uv, pytest, Ruff, mypy, Docker Compose. Vue 3/Vite console, OpenTelemetry and cloud deployment follow working core. Exact compatible versions must be selected and locked during M1; no dependency claims are made here.

## Development
Review the proposed baseline; approve M0 before writing application code. Follow one work item at a time. Keep synthetic data only, avoid production credentials, and do not represent planned metrics as measured results. License and public visibility require owner decision; no open-source license is implied.

Local setup (Python 3.13, [uv](https://docs.astral.sh/uv/)):

```text
uv sync --locked
uv run --locked pytest -q
uv run --locked ruff check .
uv run --locked ruff format --check .
uv run --locked mypy src
uv build
```

Run the API locally (loopback only):

```text
uv run --locked uvicorn retailagent.api.app:create_app --factory --host 127.0.0.1 --port 8000
```

`GET /health/live` reports that the process responds. `GET /health/ready` reports only that application startup completed; it checks no external dependency yet (database readiness arrives with M1-03).
