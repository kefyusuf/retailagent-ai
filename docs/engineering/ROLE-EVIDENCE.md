# Tech Lead role evidence map
Status: Original plan, not demonstrated as a whole. Feature development closed at M4-01; see [owner decision O-06](../roadmap/DECISION-LOG.md).

| Role requirement | Deliverable / proof |
|---|---|
| Python/FastAPI/backend | Typed API, domain tests, migrations, load report |
| LLM SDK / agent framework | Provider adapter contract, LangGraph workflow, framework comparison ADR |
| RAG/vector DB | pgvector retrieval, labeled EN/TR eval, scoped queries |
| Planning/tool/memory | State machine, typed registry, durable checkpoints, memory boundaries |
| Multi-agent | Supervisor/worker experiment vs single-agent baseline |
| Reliability/security | Crash matrix, duplicate prevention, threat cases, reconciliation |
| LLMOps/observability | Trace sample, cost/quality/latency comparison, release gates |
| Cloud/CI | CI logs, Docker demo, IaC plan; actual deployment evidence only if run |
| Tech Lead | ADRs, prioritized roadmap, PR review rubric, incident drill |
| Business collaboration | PRD, simulated KPI and acceptance walkthrough |

Interview demo: explain business problem, live transfer proposal, approval tamper rejection, crash recovery, trace/eval report, framework tradeoff and roadmap. Keep synthetic data disclaimer. Real team management, degrees, enterprise stakeholder experience and production impact cannot be proven by repository alone.
