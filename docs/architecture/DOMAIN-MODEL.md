# Retail domain and synthetic business rules
Status: Proposed

## Entities and identity
Store(region, store_id), Warehouse, Product, SKU(product, color, size), InventoryPosition(location_id, sku_id, on_hand, reserved, version, observed_at), DailySales, PolicyVersion, TransferProposal, TransferLine, Approval, TransferReceipt. SKU and location IDs are stable; money uses integer minor units and ISO currency; quantities are integer units. Timestamps UTC, business dates use configured location timezone.

## Baseline planning
Use trailing 14 complete sales days as a transparent baseline, including zero-sales days; exclude incomplete windows and mark insufficient history. Daily velocity = units / 14. Available = max(on_hand - reserved, 0). Seven-day projected demand = ceil(velocity * 7). Risk units = max(demand - available, 0). Do not assume stockout-censored sales are true demand; surface limitations. Incoming shipments excluded in MVP unless explicitly modeled. No predictive accuracy claim.

Calculation semantics implemented in M2-01 (`retailagent.domain.stockout_risk`):
- The caller supplies the location-local `as_of_business_date`; the domain never reads a clock or timezone. Window = the 14 dates `[as_of - 14, as_of - 1]`; horizon = 7 calendar dates `[as_of, as_of + 6]`.
- Each window date needs exactly one completed `DailySales` row; `units == 0` is an observed zero, a missing date is unknown and yields `INSUFFICIENT_HISTORY` with sorted missing dates and no demand or risk values. Rows outside the window are ignored; rows for another location/SKU and duplicate dates inside the window are invalid input errors.
- Arithmetic is exact: velocity is `Fraction(total, 14)`; projected demand is `ceil(total * 7 / 14)` in integers (`(total + 1) // 2`); risk is `max(demand - available, 0)`; status is `AT_RISK` when risk > 0, else `NO_PROJECTED_SHORTFALL`.
- Value conventions: opaque case-sensitive IDs (non-empty, printable, no surrounding whitespace), `int` quantities (no `bool`/`float`), `version >= 0`, `observed_at` must have a zero UTC offset (other offsets rejected, not converted), `reserved <= on_hand`. Snapshot staleness is not judged; `version` and `observed_at` are carried for later revalidation.

Donor floor = max(configured minimum, ceil(donor velocity * configured coverage days)). Transferable = max(available - donor floor, 0). Candidate quantity <= min(transferable, receiver remaining risk, route capacity). Deterministic greedy sort by per-unit route cost then stable donor ID; prevent self-transfers and cumulative over-allocation. Disallow cross-region actions unless policy and scope explicitly permit. Use route cost/lead time fixture; no real market assumptions. Revalidate all lines together before execution, including versions and capacity. If inventory changed, require a new proposal/approval; no silent modification.

## Invariants
Nonnegative inventory and reserved quantities; reserved <= on_hand in fixture; unique SKU/location/version; conservation of transferred units accounting for in-transit inventory; no transfer above donor availability; receiver need, donor floor, policy and actor scope checked server-side. All transfer lines atomic in simulator. At M2-03 choose explicit row locking/conditional updates or serializable transactions with bounded whole-transaction retry; verify current snapshot, donor/route constraints and unique action key in the same transaction. Enforce database constraints and test concurrent proposals with real PostgreSQL, not SQLite alone. Receipt ID unique per action idempotency key. Execution creates in-transit stock; receiving is outside MVP and not implied by transfer creation.

## Seed profiles
Small CI fixture (3 stores, 1 warehouse, 8 SKUs, 14 days); demo fixture (100 stores, 5 warehouses, up to 25k SKUs with sparse inventory, 1M sales rows) only if measured need. Fixed seeds and generator version; synthetic policy docs in EN/TR. No real customer data. Test zero sales, missing days, insufficient stock, stale snapshots, competing proposals and capacity exhaustion.
