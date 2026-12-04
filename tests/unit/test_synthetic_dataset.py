"""M2-04 synthetic dataset contract. Expected values below are written by
hand from the documented scenarios, not derived from the generator."""

import json
import os
import subprocess
import sys
from collections import Counter
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest

from retailagent.domain.inventory import DailySales
from retailagent.domain.transfer_planner import (
    LocationSnapshot,
    PlanningOutcome,
    Route,
    TransferProposal,
    plan_transfer,
)
from retailagent.fixtures.synthetic import (
    DEFAULT_SEED,
    SyntheticDataset,
    canonical_bytes,
    checksum,
    generate,
    manifest_bytes,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
MANIFEST = REPO_ROOT / "docs" / "fixtures" / "synthetic-small-v1.manifest.json"
PINNED_SHA256 = "6f8d88313ed1d065e6816cbc0d088c85846f693195b74c48dc8629f83dffb89f"
AS_OF = date(2026, 3, 15)
OBSERVED_AT = datetime(2026, 3, 15, 6, 0, tzinfo=UTC)
STORES = ("store-01", "store-02", "store-03")
WAREHOUSE = "wh-01"
ALL_LOCATIONS = frozenset({*STORES, WAREHOUSE})
SKUS = tuple(f"sku-{n:02d}" for n in range(1, 9))
MISSING = {
    ("store-01", "sku-04", date(2026, 3, 8)),
    ("store-02", "sku-05", date(2026, 3, 10)),
}
# (sku) -> 14-day sales totals for store-01, store-02, store-03, wh-01
TOTALS = {
    "sku-01": (140, 140, 105, 0),
    "sku-02": (28, 28, 28, 0),
    "sku-03": (70, 0, 14, 0),
    "sku-04": (70, 28, 28, 0),
    "sku-05": (56, 28, 14, 0),
    "sku-06": (84, 0, 0, 0),
    "sku-07": (42, 0, 0, 0),
    "sku-08": (28, 0, 0, 0),
}
Line = tuple[str, int, int]  # donor, quantity, unit cost
# sku -> (outcome, initial risk, lines, total cost, remaining risk)
EXPECTED_PLANS: dict[
    str, tuple[PlanningOutcome, int | None, list[Line], int, int | None]
] = {
    "sku-01": (
        PlanningOutcome.FULL_ALLOCATION,
        30,
        [("store-02", 20, 100), ("store-03", 10, 150)],
        3500,
        0,
    ),
    "sku-02": (PlanningOutcome.NO_NEED, 0, [], 0, 0),
    "sku-03": (
        PlanningOutcome.PARTIAL_ALLOCATION,
        25,
        [("store-02", 15, 100)],
        1500,
        10,
    ),
    "sku-04": (PlanningOutcome.INSUFFICIENT_HISTORY, None, [], 0, None),
    "sku-05": (
        PlanningOutcome.FULL_ALLOCATION,
        18,
        [("store-03", 18, 150)],
        2700,
        0,
    ),
    "sku-06": (
        PlanningOutcome.PARTIAL_ALLOCATION,
        40,
        [("store-02", 15, 100), ("store-03", 10, 150)],
        3000,
        15,
    ),
    "sku-07": (
        PlanningOutcome.PARTIAL_ALLOCATION,
        16,
        [("store-02", 10, 100)],
        1000,
        6,
    ),
    "sku-08": (PlanningOutcome.NO_FEASIBLE_ALLOCATION, 14, [], 0, 14),
}


def _plan(
    data: SyntheticDataset, sku: str, scope: frozenset[str] = ALL_LOCATIONS
) -> TransferProposal:
    regions = {loc.location_id: loc.region for loc in data.locations}

    def snapshot(location: str) -> LocationSnapshot:
        (position,) = [
            p for p in data.inventory if (p.location_id, p.sku_id) == (location, sku)
        ]
        sales = tuple(
            s for s in data.daily_sales if (s.location_id, s.sku_id) == (location, sku)
        )
        return LocationSnapshot(
            position=position, region=regions[location], sales=sales
        )

    routes = [
        Route(
            donor_location_id=r.donor_location_id,
            receiver_location_id=r.receiver_location_id,
            capacity_units=r.capacity_units,
            unit_cost_minor=r.unit_cost_minor,
            currency=r.currency,
            lead_days=r.lead_days,
        )
        for r in data.routes
        if r.sku_id == sku
    ]
    return plan_transfer(
        receiver=snapshot("store-01"),
        donors=[snapshot(loc) for loc in sorted(ALL_LOCATIONS - {"store-01"})],
        routes=routes,
        policy=data.policy,
        as_of_business_date=data.as_of_business_date,
        authorized_location_ids=scope,
    )


@pytest.fixture(scope="module")
def data() -> SyntheticDataset:
    return generate()


def test_fixed_profile_counts(data: SyntheticDataset) -> None:
    assert data.seed == DEFAULT_SEED == 42
    assert data.as_of_business_date == AS_OF
    assert data.observed_at == OBSERVED_AT
    kinds = Counter(loc.kind for loc in data.locations)
    assert kinds == {"store": 3, "warehouse": 1}
    assert [s.sku_id for s in data.skus] == list(SKUS)
    assert len(data.inventory) == 32
    assert len(data.daily_sales) == 446  # 4 x 8 x 14 = 448 minus 2 documented gaps
    assert len(data.routes) == 24
    assert data.policy.policy_id == "synthetic-transfer"
    assert data.policy.version == 1
    assert data.policy.allowed_cross_region_pairs == frozenset()


def test_keys_are_unique_and_references_resolve(data: SyntheticDataset) -> None:
    locations = {loc.location_id for loc in data.locations}
    skus = {s.sku_id for s in data.skus}
    assert locations == ALL_LOCATIONS
    positions = [(p.location_id, p.sku_id) for p in data.inventory]
    assert len(set(positions)) == 32
    assert {loc for loc, _ in positions} <= locations
    assert {sku for _, sku in positions} == skus
    sales_keys = [(s.location_id, s.sku_id, s.business_date) for s in data.daily_sales]
    assert len(set(sales_keys)) == len(sales_keys)
    route_keys = [
        (r.donor_location_id, r.receiver_location_id, r.sku_id) for r in data.routes
    ]
    assert len(set(route_keys)) == 24
    assert all(r.receiver_location_id == "store-01" for r in data.routes)
    assert all(r.currency == "TRY" for r in data.routes)


def test_dates_window_and_explicit_zero_versus_absent(data: SyntheticDataset) -> None:
    window = {AS_OF - timedelta(days=d) for d in range(1, 15)}
    assert {s.business_date for s in data.daily_sales} == window
    present = {(s.location_id, s.sku_id, s.business_date) for s in data.daily_sales}
    expected = {
        (loc, sku, day) for loc in ALL_LOCATIONS for sku in SKUS for day in window
    }
    assert expected - present == MISSING  # absent means unknown, never zero
    zeros = [s for s in data.daily_sales if s.units == 0]
    assert any(s.location_id == "store-02" and s.sku_id == "sku-03" for s in zeros)
    assert all(p.observed_at == OBSERVED_AT for p in data.inventory)


def test_sales_totals_match_the_documented_scenarios(data: SyntheticDataset) -> None:
    totals: Counter[tuple[str, str]] = Counter()
    for row in data.daily_sales:
        totals[(row.location_id, row.sku_id)] += row.units
    order = ("store-01", "store-02", "store-03", WAREHOUSE)
    for sku, expected in TOTALS.items():
        assert tuple(totals[(loc, sku)] for loc in order) == expected, sku


def test_values_are_bounded_exact_integers(data: SyntheticDataset) -> None:
    for p in data.inventory:
        assert type(p.on_hand) is int and 0 <= p.reserved <= p.on_hand <= 1000
    for s in data.daily_sales:
        assert type(s.units) is int and 0 <= s.units <= 140
    for r in data.routes:
        assert 0 < r.capacity_units <= 1000 and 0 < r.unit_cost_minor <= 1000
        assert 0 <= r.lead_days <= 7


@pytest.mark.parametrize("sku", SKUS)
def test_scenario_plans_match_hand_computed_values(
    data: SyntheticDataset, sku: str
) -> None:
    outcome, risk, lines, cost, remaining = EXPECTED_PLANS[sku]
    plan = _plan(data, sku)
    assert plan.outcome is outcome
    assert plan.initial_risk_units == risk
    assert [
        (ln.donor_location_id, ln.quantity, ln.unit_cost_minor) for ln in plan.lines
    ] == lines
    assert plan.total_cost_minor == cost
    assert plan.remaining_risk_units == remaining


def test_every_planning_outcome_is_covered() -> None:
    assert {plan[0] for plan in EXPECTED_PLANS.values()} == set(PlanningOutcome)


def test_golden_donor_floors(data: SyntheticDataset) -> None:
    lines = {ln.donor_location_id: ln for ln in _plan(data, "sku-01").lines}
    assert lines["store-02"].donor_floor_units == 80
    assert lines["store-03"].donor_floor_units == 60
    assert lines["store-02"].donor_transferable_units == 20
    assert lines["store-03"].donor_transferable_units == 30


def test_scope_drops_unauthorized_donors(data: SyntheticDataset) -> None:
    plan = _plan(data, "sku-01", frozenset({"store-01", "store-02"}))
    assert [(ln.donor_location_id, ln.quantity) for ln in plan.lines] == [
        ("store-02", 20)
    ]
    assert plan.outcome is PlanningOutcome.PARTIAL_ALLOCATION


def test_canonical_bytes_and_pinned_checksum(data: SyntheticDataset) -> None:
    raw = canonical_bytes(data)
    assert raw.endswith(b"\n") and b"\r" not in raw
    assert json.loads(raw)["dataset"]["seed"] == 42
    assert checksum(data) == PINNED_SHA256
    assert canonical_bytes(generate()) == raw


def test_committed_manifest_matches_the_generator(data: SyntheticDataset) -> None:
    assert MANIFEST.read_bytes() == manifest_bytes(data)
    manifest = json.loads(MANIFEST.read_bytes())
    assert manifest["sha256"] == PINNED_SHA256
    assert manifest["counts"] == {
        "locations": 4,
        "skus": 8,
        "inventory": 32,
        "daily_sales": 446,
        "routes": 24,
        "transfer_policies": 1,
        "policy_region_pairs": 0,
    }


_DIGEST_SCRIPT = (
    "import sys; from retailagent.fixtures.synthetic import generate, checksum;"
    " sys.stdout.write(checksum(generate()))"
)


@pytest.mark.parametrize("hash_seed", ["0", "1", "4242"])
def test_digest_is_identical_in_independent_processes(hash_seed: str) -> None:
    env = {**os.environ, "PYTHONHASHSEED": hash_seed}
    result = subprocess.run(
        [sys.executable, "-c", _DIGEST_SCRIPT],
        capture_output=True,
        text=True,
        env=env,
        check=True,
        timeout=60,
    )
    assert result.stdout == PINNED_SHA256


def test_another_seed_varies_daily_background_not_scenarios() -> None:
    other = generate(seed=7)
    base = generate()
    assert checksum(other) != checksum(base)
    assert [s.units for s in other.daily_sales] != [s.units for s in base.daily_sales]
    for sku in SKUS:
        assert _plan(other, sku) == _plan(base, sku)


def test_invalid_seed_is_rejected() -> None:
    for seed in (-1, True, 2**64, "42"):
        with pytest.raises(ValueError):
            generate(seed=seed)  # type: ignore[arg-type]


def test_daily_sales_are_domain_rows(data: SyntheticDataset) -> None:
    assert all(isinstance(s, DailySales) for s in data.daily_sales)


def _policy_block(path: Path) -> dict[str, str]:
    text = path.read_text(encoding="utf-8")
    block = text.split("<!-- policy:begin -->")[1].split("<!-- policy:end -->")[0]
    pairs = [line.split(": ", 1) for line in block.strip().splitlines()]
    return {key: value for key, value in pairs}


@pytest.mark.parametrize("language", ["en", "tr"])
def test_policy_documents_match_the_structured_policy(
    data: SyntheticDataset, language: str
) -> None:
    from retailagent.domain.transfer_planner import MAX_LEAD_DAYS

    path = REPO_ROOT / "docs" / "fixtures" / f"synthetic-transfer-policy.{language}.md"
    policy = data.policy
    assert _policy_block(path) == {
        "policy_id": policy.policy_id,
        "version": str(policy.version),
        "minimum_stock_units": str(policy.minimum_stock_units),
        "coverage_days": str(policy.coverage_days),
        "currency": policy.currency,
        "allowed_cross_region_pairs": "none"
        if not policy.allowed_cross_region_pairs
        else ",".join(f"{d}>{r}" for d, r in sorted(policy.allowed_cross_region_pairs)),
        "max_lead_days": str(MAX_LEAD_DAYS),
    }
    assert "synthetic" in path.read_text(encoding="utf-8").lower() or "sentetik" in (
        path.read_text(encoding="utf-8").lower()
    )
