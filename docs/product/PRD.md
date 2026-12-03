# Product requirements — v0.1
Status: Proposed | Owner: repository maintainer

## Problem and outcome
Retail managers must reconcile inventory, sales, logistics and policy information before taking action. RetailAgent AI should shorten the path from stockout investigation to a verified transfer without compromising control. Business impact is simulated, not proven in a real retailer.

## Personas
Regional manager: requests analysis and reviews proposals for assigned stores. Inventory planner: investigates risks and proposes transfers. Authorized approver: accepts/rejects a versioned proposal within scope. Operations engineer: monitors recovery, costs and failures. Auditor: read-only evidence access with redaction.

## Scope
MVP includes one flagship workflow: regional seven-day stockout analysis, policy-grounded transfer planning, approval and simulated ERP execution/reconciliation. English and Turkish requests. Synthetic stores, warehouses, SKU variants, sales and documents. Read-only investigation may complete without approval. No real-world financial or logistics actions.

Out of scope: refunds, customer service, supplier ordering, live ERP integrations, unrestricted agent loops, fine-tuning, GraphRAG, Kubernetes, arbitrary code/SQL tools, general-purpose agent platform. Later extensions require separate approval.

## Functional requirements
| ID | Requirement | Priority |
|---|---|---|
| FR-01 | Authenticated scoped request; return run ID and status | Must |
| FR-02 | Deterministic stockout risk calculation by SKU and store | Must |
| FR-03 | Retrieve current authorized policy with immutable citations | Must |
| FR-04 | Generate and validate transfer proposals with snapshot versions | Must |
| FR-05 | Persist a bounded agent workflow and recover checkpoints; supervisor/worker design is conditional on M6 evidence | Must |
| FR-06 | Human approval bound to proposal hash, actor, scope and expiry | Must |
| FR-07 | Idempotent simulated transfer and independent reconciliation | Must |
| FR-08 | Audit policy decisions, tool executions and terminal evidence | Must |
| FR-09 | Provider-neutral typed LLM interface, deterministic fake, and one approved live adapter | Must |
| FR-10 | Evaluation dataset, security cases and reproducible reports | Must |
| FR-11 | Basic operator console, approval and run timeline | Should (candidate) |
| FR-12 | Additional live provider and cloud blueprint; bounded framework comparison belongs to M6 | Should (candidate) |

## Non-functional requirements
NFR-01: deny unauthorized read/write, including cross-region retrieval; least privilege. NFR-02: no duplicate business effects under retry/crash in tested cases. NFR-03: bounded run time, token/cost and step limits. NFR-04: observable correlation IDs and redacted traces. NFR-05: reproducible seed, builds and evaluations. NFR-06: preserve evidence through recovery. NFR-07: maintainable typed interfaces and documented migrations. NFR-08: no sensitive data sent to external models by default.

## Success hypotheses
Reduce manual investigation effort and avoid stockouts without draining donor stores. Compare suggested plan to deterministic baseline, measuring simulated stockout units, donor safety, transfer cost and forecast assumptions. No revenue-saved claim without validated causal evidence. Engineering thresholds are defined in acceptance/evaluation, not asserted as achieved.

## Open decisions
Owner approval of scope, license/visibility, cloud spending, final provider/model, retention policy, and business-policy parameters. Synthetic policy defaults are not industry or company rules.
