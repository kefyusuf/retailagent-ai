# Synthetic transfer policy (English)

> Synthetic reference content for RetailAgent AI tests and future retrieval evaluation. It is not a real retailer policy and has no brand affiliation. The structured policy row in the ERP simulator (`erp_transfer_policy`) is authoritative; this document only describes it.

<!-- policy:begin -->
policy_id: synthetic-transfer
version: 1
minimum_stock_units: 0
coverage_days: 8
currency: TRY
allowed_cross_region_pairs: none
max_lead_days: 6
<!-- policy:end -->

## Rules
1. A store at risk of stockout in the next 7 days may receive units from other locations of the same region.
2. A donor keeps a floor of `max(minimum_stock_units, ceil(14-day sales x coverage_days / 14))` units. Only available stock above that floor (on hand minus reserved) is transferable.
3. Cross-region transfers are denied unless the policy lists the directed pair (donor region, receiver region). Version 1 lists none.
4. A route is used only if its lead time is at most 6 days and it has remaining capacity. Costs are integer minor units of TRY.
5. Cheaper routes are used first; ties are broken by donor location ID.
