# System architecture
Status: Proposed

## Context
Authenticated retail staff use the API/console. The platform queries simulated inventory/ERP systems, approved policy documents and a configured model provider. Operators monitor it; authorized humans approve mutations. The provider is outside the trust boundary.

```mermaid
flowchart TD
  U[Retail operator] --> API[FastAPI]
  API --> APP[Application services]
  APP --> Q[Durable run dispatch]
  Q --> W[Worker / LangGraph]
  W --> M[Model gateway]
  M --> L[Configured LLM]
  W --> T[Typed tool runtime]
  T --> P[Policy and authorization]
  P --> D[Deterministic retail domain]
  P --> K[Knowledge retrieval]
  D --> ERP[Simulated ERP adapter]
  D --> DB[(PostgreSQL)]
  K --> V[(pgvector)]
  W --> DB
  API --> A[Approval service]
  A --> DB
  W --> E[Evidence and telemetry]
```

## Boundary rules
Modular monolith with separately deployed API and worker from one Python package. Domain contains pure business rules and ports; no LangGraph, FastAPI, ORM or provider imports. Application coordinates use cases; infrastructure implements ports; orchestration translates model proposals to typed commands. Domain tests run without external services. Dependency direction is inward. No direct agent SQL access.

PostgreSQL is authoritative for business state, approval, outbox and evidence metadata. LangGraph checkpoints are execution state, not authority for committed business actions. pgvector holds searchable versioned policy chunks. Redis may be introduced for dispatch/cache only after durable outbox and retry semantics are proven. Queue messages are at-least-once; handlers must tolerate duplicates.

## API surface (proposed)
`POST /v1/runs` (202, idempotency key); `GET /v1/runs/{id}`; `GET /v1/runs/{id}/events` (SSE, cursor); `GET /v1/proposals/{id}`; `POST /v1/proposals/{id}/approvals`; `POST /v1/runs/{id}/cancel`. 401/403 for identity/scope, 409 for stale state or mismatched idempotency key, 422 for malformed data, 429 for limits. Use the OpenAPI version supported by the selected FastAPI release, RFC 9457 problem details for application errors, and HTTP semantics for status codes and headers. Define request idempotency scope (actor, operation, key) and reject mismatched payloads. Authenticate every API/stream access; test-only identity must not be usable in a deployed app. Define SSE cursor/reconnect, expiry and authorization revocation behavior before enabling streams. Never expose raw provider prompts or unrestricted tool output. Use authorization on every resource, including streams.

## Deployment evolution
M1 local API + PostgreSQL. Add a read-only worker in M5; durable checkpointing, dispatch and restart verification are M6 gates. M5 is a limited PoC, not a durable production workflow; add optional queue/cache only when justified. Vue console and OpenTelemetry after verified workflow. Candidate AWS ECS/RDS architecture documented but not deployed until budget and owner approval. Avoid premature service decomposition.

## Repository layout (planned, not created)
`apps/api`, `apps/worker`, `apps/web`, `src/retailagent/{domain,application,orchestration,ai,knowledge,security,infrastructure}`, `tests/{unit,integration,contract,agents,security,e2e}`, `evals`, `data`, `deploy`. Create directories only when required by an approved work item.
