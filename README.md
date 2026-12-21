# RetailAgent AI

Production-oriented agentic AI for retail inventory operations. An independent portfolio project using synthetic data and simulated enterprise systems; no affiliation with any retailer and no access to any real retail system.

## Related project

RetailAgent AI is the companion backend project focused on deterministic
stockout risk, transfer planning, and an internal ERP simulator. For a
working end-to-end agent demo with a web UI, manager approval, and simulated
transfer request verification, start with [RetailOps](https://github.com/kefyusuf/retailops).
The [nine-scenario planner comparison](https://github.com/kefyusuf/retailops/blob/main/docs/TRANSFER-PLANNER-COMPARISON.md)
documents where their transfer rules agree and differ.

## Status
**Feature development is closed.** The repository is kept as a completed backend component, not an unfinished agent product: the scope ends at M4-01, and M3-03, M4-02 and M5 to M12 are not planned here (see [owner decision O-06](docs/roadmap/DECISION-LOG.md)). There is no agent, live model provider, retrieval ranking, approval workflow or UI in this repository.

M1 foundation implemented (M1-01..M1-05): installable package, FastAPI skeleton with liveness/readiness probes and RFC 9457 problem details, local PostgreSQL/Alembic foundation, verified JWT identity with deny-by-default scoped authorization, and a GitHub Actions foundation gate. M1 is closed: owner accepted and main CI passed (see [M1 foundation review](docs/engineering/M1-FOUNDATION-REVIEW.md)). M2-01 adds a pure-Python retail domain: inventory/sales value objects and a deterministic seven-day stockout risk baseline (`retailagent.domain`), with no API, database or forecasting model. M2-02 adds a deterministic one-receiver transfer proposal planner over a synthetic versioned policy (`retailagent.domain.transfer_planner`); it proposes only and never mutates or reserves stock. M2-03 adds an internal simulated ERP on PostgreSQL (migration `0002_erp_simulator`) that applies a revalidated proposal atomically and idempotently under SERIALIZABLE isolation; it has no endpoint or tool. M2-04 adds a reproducible small synthetic dataset (`retailagent.fixtures.synthetic`, pinned SHA-256 manifest in `docs/fixtures/`) loaded only into the owned test database. M3-01 adds a provider-independent model contract with a single-call validation, budget and deadline gateway and an offline scripted adapter (`retailagent.models`); no live provider or network. M3-02 adds a static, allowlisted registry of three read-only tools (`inventory.get_positions`, `sales.get_velocity` and the side-effect-free `inventory.simulate_transfer`) with token-plus-grant authorization, strict argument revalidation, bounded dispatch and READ ONLY PostgreSQL reads (`retailagent.tools`); no endpoint, agent or mutation tool. M4-01 adds trusted ingestion of immutable, versioned, location-scoped policy documents (migration `0003_policy_documents`) and an authorized read of the versions effective on a given date, with citation offsets and checksums; no embeddings, ranking, endpoint or tool. No business endpoints, agents, cloud deployment, model benchmarks or production claims yet.

## Flagship workflow
This is the original product goal. This repository implements its deterministic parts only.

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

## Stack
Python 3.13, FastAPI, Pydantic, SQLAlchemy, Alembic, PostgreSQL 17, uv, pytest, Ruff, mypy, Docker Compose. Exact versions are locked in `uv.lock`. pgvector, LangGraph, the Vue console, OpenTelemetry and cloud deployment were planned for later milestones and are not implemented.

## Development
No new work items are planned; reopening the scope needs an owner decision. Keep synthetic data only, avoid production credentials, and do not represent planned metrics as measured results. License and public visibility require owner decision; no open-source license is implied.

Local setup (Python 3.13, [uv](https://docs.astral.sh/uv/)):

```text
uv sync --locked
uv run --locked pytest -q
uv run --locked ruff check .
uv run --locked ruff format --check .
uv run --locked mypy src
uv build
```

Continuous integration: `.github/workflows/ci.yml` runs one job, `foundation-gate`, on a standard GitHub-hosted `ubuntu-24.04` runner for pull requests to `main`, pushes to `main` and manual dispatch. It uses a read-only token, no secrets and full-SHA pinned actions, and runs in order: `uv lock --check`, `uv sync --locked`, unit and security tests, Ruff lint and format, `mypy src`, `uv audit` (locked dependencies, Linux, Python 3.13), `uv build`, `docker compose config` (synthetic password, plus a check that an empty password is refused), `pytest -m integration` against real PostgreSQL, and an isolated wheel install from hash-locked runtime requirements with a loopback health smoke. Any failing step fails the job. A small evidence artifact (tested SHA, tool versions, test counts, audit result, JUnit XML) is kept for 7 days. To make it a required check, the owner adds `foundation-gate` as a required status check for `main` (repository settings or a ruleset); this is not configured by the repository itself.

Dependency audit locally (experimental in uv 0.13.5):

```text
uv audit --locked --preview-features audit-command --python-platform x86_64-unknown-linux-gnu --python-version 3.13
```

Local database (PostgreSQL 17 via Docker Compose, loopback port 55432 by default):

```text
cp .env.example .env          # then set RETAILAGENT_DB_PASSWORD and the same value in RETAILAGENT_DATABASE_URL
docker compose up -d --wait db
uv run --locked --env-file .env alembic upgrade head
uv run --locked --env-file .env alembic current
```

`.env` is ignored by git. The database password reaches the container as a Compose secret. Compose refuses to create anything while `RETAILAGENT_DB_PASSWORD` is unset or empty (error: secret "db_password" must declare either `file` or `environment`). The app and migrations accept only `postgresql+psycopg` URLs with username, password, host and database, reject the `REPLACE_ME` placeholder, and never print the URL; percent-encode special characters in the password. Migrations are an explicit command and never run at application startup. The local database uses a single owner role; separate least-privilege migration and runtime roles are required before any external deployment and are not implemented yet. `docker compose stop` keeps data; do not use `down --volumes` unless you mean to delete the local database.

Run the API locally (loopback only):

```text
uv run --locked --env-file .env uvicorn retailagent.api.app:create_app --factory --host 127.0.0.1 --port 8000
```

On Windows add `--loop asyncio:SelectorEventLoop`: psycopg's async mode cannot use the default Proactor event loop, and readiness then always reports 503.

`GET /health/live` reports that the process responds and never touches the database. `GET /health/ready` returns 200 only after startup and while an authenticated `SELECT 1` succeeds within about 3 seconds; it is checked on every request and recovers on its own after a database outage. It does not verify migration state. Missing or invalid `RETAILAGENT_DATABASE_URL` keeps the app live but never ready.

Integration tests create their own disposable Compose project (`retailagent-it-<random>`, generated password, free loopback port), verify it owns the container and port before migrating or stopping it, and never touch other projects:

```text
uv run --locked pytest -m integration
```

Teardown removes the test containers and network but keeps the test volume (`retailagent-it-<random>_db_data`, name printed with `-s`); remove it with `docker volume rm <name>` when no longer needed.

Identity and authorization (M1-04) — foundation only, no protected business routes yet:

- *Authentication* verifies a bearer JWT access token (RFC 9068 profile) from the `Authorization` header only: RS256 with one configured RSA public key (`RETAILAGENT_JWT_PUBLIC_KEY_FILE`, at least 2048 bits), exact issuer (`RETAILAGENT_JWT_ISSUER`), audience membership (`RETAILAGENT_JWT_AUDIENCE`), `typ` `at+jwt`, required `iss exp aud sub client_id iat jti`, 30 s clock skew, at most 1 h lifetime, 8 KiB size limit. The token's own window must be coherent (`exp` after `iat`, `nbf` before `exp`); out-of-range NumericDates are rejected. The header must be `Bearer`, one or more ASCII spaces, then a single RFC 6750 `b64token`. ID tokens, other algorithms and token-supplied keys (`jku`, `x5u`, `jwk`, `x5c`) or `crit` are rejected.
- *Authorization* is separate and server-side: `scope` must follow RFC 6749 section 3.3 (ASCII scope-tokens separated by single spaces; missing or empty means no scopes; anything else, such as tabs or Unicode whitespace, rejects the token). A permission applies only if the token's `scope` delegates it **and** the trusted policy grants it to `(issuer, subject)`, with exact store IDs; every store in a batch must be granted. Token roles, request headers and query/body values are never authority. The runtime policy is deny-all until a trusted policy source exists.
- Without token configuration the app still starts; protected routes answer 503 and never authenticate. There is no runtime bypass or demo identity; signing keys exist only in tests, generated per run.
- Not yet: JWKS/discovery and key rotation, a real identity provider, token issuing or login, revocation, sender-constrained tokens (DPoP/mTLS) and TLS termination. `jti` does not prevent bearer replay. These are pre-external-deployment gates. Store-scoped authorization is not tenant isolation; there is no multi-tenant model yet.

Known pre-deployment limits: single local owner role (separate least-privilege migration and runtime roles not implemented, so that role can also bypass the policy publication guard; issue #35, closed as not planned), readiness does not check schema/migration state, and Windows needs the selector event loop noted above.

Troubleshooting: readiness 503 with a running container usually means a wrong password or port in `.env`, or the Windows event-loop issue above. `docker compose ps` shows container health (`pg_isready`), which is not the same as the application's authenticated check.
