# M2 domain review

Status: closed. The owner merged PR #25 (M2-04, reviewed head 884b009, tree 7745b0c) and continued to M3, which issue #26 records as M2 acceptance. Main push run 47360071289 at a5e0b41 (tree 7745b0c, identical to the PR CI tree) succeeded: 707 unit, 76 PostgreSQL integration, audit clean. This is component-level evidence for a synthetic fixture, not production readiness or MVP acceptance.

## Work items and evidence

| Item | Issue | PR | Reviewed head | Merge | Main CI run (result) |
|---|---|---|---|---|---|
| M2-01 retail domain and stockout risk | #16 | #17 | cba2c25 | 27b70f4 | 47333101830 (success) |
| M2-02 transfer planner and policy | #18 | #19 | 9c1450f | 93a9823 | 47336817081 (success) |
| M2-03 atomic simulated ERP and idempotency | #20 | #21 | 44c6f79 | d954358 | 47342185979 (success; technical acceptance then on HOLD) |
| M2-03 remediation (F-M203-01..04) | #22 | #23 | bf9d1e9 | 4859f15 | 47355710141 (success: 681 unit, 71 PostgreSQL integration) |
| M2-04 synthetic dataset and this review | #24 | #25 | 884b009 | a5e0b41 | 47360071289 (success: 707 unit, 76 PostgreSQL integration; PR run 47358006708) |

## Synthetic dataset (M2-04)

- Module `retailagent.fixtures.synthetic`, small profile v1. Dataset version 1, generator version 1, seed 42.
- Fixed dates: `as_of` 2026-03-15, `observed_at` 2026-03-15T06:00:00Z. The window is 2026-03-01..2026-03-14.
- Canonical JSON SHA-256 `6f8d88313ed1d065e6816cbc0d088c85846f693195b74c48dc8629f83dffb89f`. The pinned manifest is `docs/fixtures/synthetic-small-v1.manifest.json`.
- Row counts:

  | Rows | Count |
  |---|---|
  | Locations (3 stores and 1 warehouse) | 4 |
  | SKUs | 8 |
  | Inventory positions | 32 |
  | Daily sales | 446 |
  | Policy | 1 |
  | Cross-region pairs | 0 |
  | Routes | 24 |
  | Receipts | 0 |

  Daily sales are 448 minus two deliberately absent rows: `store-01/sku-04/2026-03-08` and `store-02/sku-05/2026-03-10`.
- Reproducibility is verified on CPython 3.13 only. Three independent processes, with `PYTHONHASHSEED` 0, 1 and 4242, produce the pinned digest. Seed 7 changes the daily spread and the digest, but no plan outcome.
- Scenarios, one per SKU, with expected values written by hand:

  | SKU | Scenario | Outcome |
  |---|---|---|
  | sku-01 | golden | FULL: risk 30; store-02 gives 20, store-03 gives 10; cost 3500 TRY minor |
  | sku-02 | stock covers the horizon | NO_NEED |
  | sku-03 | explicit zero-sales donor, second donor without surplus | PARTIAL: 15 units, 10 remaining |
  | sku-04 | incomplete receiver history | INSUFFICIENT_HISTORY |
  | sku-05 | incomplete donor history | FULL from the other donor: 18 units |
  | sku-06 | route capacity exhausted | PARTIAL: 15 + 10 units, 15 remaining |
  | sku-07 | reserved stock, plus a cheaper route with an 8-day arrival (lead 7) | PARTIAL: 10 units, 6 remaining |
  | sku-08 | only the cross-region warehouse has stock | NO_FEASIBLE_ALLOCATION |

- Loading is test-only (`tests/integration/test_db.py::_load_synthetic`).
  - Before any write, it verifies the captured container identity, its labels and its loopback port.
  - It loads in one SERIALIZABLE transaction and requires migration head `0002_erp_simulator`.
  - Any non-empty ERP table is refused, including an exact reload of the same fixture; nothing changes in that case.
  - There is no reset, upsert or startup seeding, and no public CLI or endpoint.
- Reproduce from a clean checkout with `uv run --locked pytest -m integration -k synthetic -s`. The output prints the checksum, the table counts and the golden receipt.

## Requirement and acceptance mapping

| Requirement or criterion | Component evidence | Status | Boundary |
|---|---|---|---|
| FR-02 deterministic risk | `tests/unit/test_stockout_risk.py`, `test_synthetic_dataset.py::test_scenario_plans_match_hand_computed_values` | PASS | 14-day window, 7-day horizon, synthetic baseline |
| FR-04 proposals with snapshot versions | `tests/unit/test_transfer_planner.py`, synthetic plan tests, PG `test_synthetic_workflow_plans_executes_and_reconciles` | PASS | greedy heuristic, single receiver |
| FR-07 idempotent simulated transfer and reconciliation | PG ERP suite (replay, conflict, lost response, unknown outcome, races), synthetic golden replay and lookup | PASS (component) | internal simulator only; no orchestration |
| NFR-01 deny unauthorized reads and writes | scoped plan, execution and lookup tests; F-M203-03 regression | PASS (component) | static trusted scope; no runtime token path to the simulator |
| NFR-02 no duplicate effects under retry | same-key races, replay, post-commit cleanup regression | PASS (component) | in-process fault injection, not real network faults |
| AC-01 scoped risk request | domain risk plus scoped planner tests | PARTIAL: component PASS, end-to-end NOT RUN | no API or token flow for risk yet |
| AC-03 donor floor, capacity, cumulative limits | planner tests, sku-01/03/06/07 | PASS (component) | |
| AC-05 approved exact payload, one receipt, conservation | `test_erp_golden_execution...`, synthetic golden conservation (730 units) | PARTIAL: component PASS, approval NOT RUN | no approval workflow |
| AC-06 crash before/after commit, replay, duplicate | rollback, termination, unknown-outcome and replay tests | PARTIAL: component PASS, process crash NOT RUN | no durable orchestration |
| AC-07 ambiguous ERP response quarantined | `ExecutionOutcomeUnknownError` plus lookup tests | NOT RUN | quarantine belongs to M7 |
| AC-08 injection, unknown tool, cross-region | cross-region denial and scope tests | PARTIAL: region PASS; injection and tools NOT RUN | no agent or tool layer |
| AC-11 clean local reproduction | pinned manifest, subprocess digest test, owned-fixture load | PARTIAL: dataset PASS; full app demo NOT RUN | test-only loader, no persistent dev DB seeding |

## Limitations and residual risks

| Risk | Owner and gate |
|---|---|
| Censored sales: stockout days understate demand; fixed 7-day horizon | owner; M9 evaluation |
| In-transit receipts are never received or cancelled | owner; M7-02 |
| No smaller replan after inbound units (conservative stale rejection) | owner; M7 |
| SSI guarantees require every writer to use SERIALIZABLE | owner; every future writer, M7 review |
| Fault injection is in-process; complete network and crash recovery is unproven | owner; M7/M8 |
| Static trusted scope; no runtime auth, approval or mutation exposure | owner; M3/M7 |
| Dataset reproducibility is verified only on CPython 3.13; there is a single small profile | owner; revisit when the Python version or profile changes |
| Policy documents are reference text only; the drift check covers the policy fields, not semantics | owner; M4 retrieval evaluation |
