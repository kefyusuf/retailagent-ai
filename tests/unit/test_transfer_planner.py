import dataclasses
import itertools
import random
from collections.abc import Sequence
from datetime import UTC, date, datetime, timedelta

import pytest

from retailagent.domain.inventory import DailySales, DomainValueError, InventoryPosition
from retailagent.domain.stockout_risk import calculate_stockout_risk
from retailagent.domain.transfer_planner import (
    MAX_LEAD_DAYS,
    LocationSnapshot,
    PlanningOutcome,
    Route,
    TransferPolicy,
    UnauthorizedScopeError,
    plan_transfer,
)

AS_OF = date(2026, 3, 15)
SKU = "sku-001"
RECEIVER = "store-r"
OBSERVED = datetime(2026, 3, 15, 6, 0, tzinfo=UTC)
WINDOW = [AS_OF - timedelta(days=d) for d in range(14, 0, -1)]


def _even(total: int) -> list[int]:
    base, extra = divmod(total, 14)
    return [base + (1 if i < extra else 0) for i in range(14)]


def _snapshot(
    location: str,
    *,
    on_hand: int,
    reserved: int = 0,
    total: int | None = 140,
    region: str = "marmara",
    version: int = 1,
    sku: str = SKU,
    days: Sequence[date] = WINDOW,
) -> LocationSnapshot:
    position = InventoryPosition(
        location_id=location,
        sku_id=sku,
        on_hand=on_hand,
        reserved=reserved,
        version=version,
        observed_at=OBSERVED,
    )
    sales: tuple[DailySales, ...] = ()
    if total is not None:
        units = _even(total)
        sales = tuple(
            DailySales(location_id=location, sku_id=sku, business_date=day, units=n)
            for day, n in zip(days, units, strict=False)
        )
    return LocationSnapshot(position=position, region=region, sales=sales)


def _route(
    donor: str,
    *,
    cost: int = 100,
    capacity: int = 1000,
    lead: int = 2,
    receiver: str = RECEIVER,
    currency: str = "TRY",
) -> Route:
    return Route(
        donor_location_id=donor,
        receiver_location_id=receiver,
        capacity_units=capacity,
        unit_cost_minor=cost,
        currency=currency,
        lead_days=lead,
    )


def _policy(**kw: object) -> TransferPolicy:
    values: dict[str, object] = {
        "policy_id": "synthetic-transfer",
        "version": 3,
        "minimum_stock_units": 0,
        "coverage_days": 8,
        "currency": "TRY",
    }
    values.update(kw)
    return TransferPolicy(**values)  # type: ignore[arg-type]


# Receiver: 140 sold over 14 days -> demand 70; on_hand 40 -> risk 30.
RECEIVER_SNAP = _snapshot(RECEIVER, on_hand=40)
# Donor A: velocity 10, coverage 8 -> floor 80; available 100 -> transferable 20.
DONOR_A = _snapshot("store-a", on_hand=100, version=11)
# Donor B: total 105, velocity 7.5, coverage 8 -> floor 60; available 90 -> 30.
DONOR_B = _snapshot("store-b", on_hand=90, total=105, version=12)
ALL = frozenset({RECEIVER, "store-a", "store-b", "store-c", "store-d"})


def _plan(
    donors: Sequence[LocationSnapshot] = (DONOR_A, DONOR_B),
    routes: Sequence[Route] = (
        _route("store-a", cost=100),
        _route("store-b", cost=150),
    ),
    *,
    receiver: LocationSnapshot = RECEIVER_SNAP,
    policy: TransferPolicy | None = None,
    scope: frozenset[str] = ALL,
    as_of: date = AS_OF,
):  # type: ignore[no-untyped-def]
    return plan_transfer(
        receiver=receiver,
        donors=donors,
        routes=routes,
        policy=policy or _policy(),
        as_of_business_date=as_of,
        authorized_location_ids=scope,
    )


# --- golden --------------------------------------------------------------------


def test_golden_proposal() -> None:
    proposal = _plan()
    assert proposal.outcome is PlanningOutcome.FULL_ALLOCATION
    assert proposal.initial_risk_units == 30
    assert [(ln.donor_location_id, ln.quantity) for ln in proposal.lines] == [
        ("store-a", 20),
        ("store-b", 10),
    ]
    assert proposal.total_units == 30
    assert proposal.remaining_risk_units == 0
    assert proposal.total_cost_minor == 20 * 100 + 10 * 150
    assert proposal.currency == "TRY"
    a, b = proposal.lines
    assert (a.donor_floor_units, a.donor_transferable_units) == (80, 20)
    assert (b.donor_floor_units, b.donor_transferable_units) == (60, 30)
    assert (a.line_cost_minor, b.line_cost_minor) == (2000, 1500)


def test_proposal_preserves_versions_for_revalidation() -> None:
    proposal = _plan()
    assert (proposal.receiver_location_id, proposal.sku_id) == (RECEIVER, SKU)
    assert proposal.as_of_business_date == AS_OF
    assert (proposal.policy_id, proposal.policy_version) == ("synthetic-transfer", 3)
    assert (
        proposal.receiver_snapshot_version,
        proposal.receiver_snapshot_observed_at,
    ) == (
        1,
        OBSERVED,
    )
    a, b = proposal.lines
    assert (a.donor_snapshot_version, b.donor_snapshot_version) == (11, 12)
    assert a.donor_snapshot_observed_at == OBSERVED
    assert (a.route_capacity_units, a.lead_days, a.unit_cost_minor) == (1000, 2, 100)


def test_cheaper_route_wins_regardless_of_donor_name() -> None:
    proposal = _plan(routes=(_route("store-a", cost=150), _route("store-b", cost=100)))
    assert [(ln.donor_location_id, ln.quantity) for ln in proposal.lines] == [
        ("store-b", 30),
    ]


# --- floor and rounding -------------------------------------------------------


@pytest.mark.parametrize(
    ("total", "coverage", "floor"),
    [
        (105, 8, 60),
        (1, 1, 1),
        (13, 1, 1),
        (15, 7, 8),
        (15, 1, 2),
        (0, 30, 0),
        (140, 0, 0),
    ],
)
def test_donor_floor_is_exact_ceiling_of_velocity_times_coverage(
    total: int, coverage: int, floor: int
) -> None:
    donor = _snapshot("store-a", on_hand=10**6, total=total)
    proposal = _plan(
        donors=[donor],
        routes=[_route("store-a")],
        policy=_policy(coverage_days=coverage),
    )
    assert proposal.lines[0].donor_floor_units == floor


def test_minimum_stock_dominates_low_velocity_floor() -> None:
    donor = _snapshot("store-a", on_hand=60, total=14)  # coverage floor 8
    proposal = _plan(
        donors=[donor],
        routes=[_route("store-a")],
        policy=_policy(minimum_stock_units=50),
    )
    assert proposal.lines[0].donor_floor_units == 50
    assert proposal.lines[0].quantity == 10


def test_donor_reserved_units_are_not_transferable() -> None:
    donor = _snapshot("store-a", on_hand=100, reserved=15)  # available 85, floor 80
    proposal = _plan(donors=[donor], routes=[_route("store-a")])
    assert proposal.lines[0].quantity == 5


# --- tie-break and determinism -----------------------------------------------


def test_equal_cost_ties_break_by_donor_id() -> None:
    donors = [_snapshot(n, on_hand=100) for n in ("store-d", "store-c", "store-a")]
    routes = [_route(n, cost=100) for n in ("store-d", "store-c", "store-a")]
    proposal = _plan(donors=donors, routes=routes)
    assert [(ln.donor_location_id, ln.quantity) for ln in proposal.lines] == [
        ("store-a", 20),
        ("store-c", 10),
    ]


def test_donor_ids_are_compared_case_sensitively() -> None:
    donors = [_snapshot(n, on_hand=100) for n in ("store-a", "Store-Z")]
    routes = [_route(n) for n in ("store-a", "Store-Z")]
    proposal = _plan(donors=donors, routes=routes, scope=ALL | {"Store-Z"})
    assert proposal.lines[0].donor_location_id == "Store-Z"  # "S" < "s"


def test_every_input_permutation_gives_the_same_proposal() -> None:
    donors = [
        _snapshot(n, on_hand=95) for n in ("store-a", "store-b", "store-c", "store-d")
    ]
    routes = [
        _route("store-a", cost=120),
        _route("store-b", cost=100),
        _route("store-c", cost=100),
        _route("store-d", cost=90, capacity=4),
    ]
    expected = _plan(donors=donors, routes=routes)
    for perm in itertools.permutations(range(4)):
        shuffled_routes = routes[:]
        random.Random(sum(perm)).shuffle(shuffled_routes)
        assert (
            _plan(donors=[donors[i] for i in perm], routes=shuffled_routes) == expected
        )
    assert [(ln.donor_location_id, ln.quantity) for ln in expected.lines] == [
        ("store-d", 4),
        ("store-b", 15),
        ("store-c", 11),
    ]


# --- partial, none, no need, history -----------------------------------------


def test_route_capacity_limits_and_partial_fill() -> None:
    proposal = _plan(
        routes=(_route("store-a", cost=100, capacity=5), _route("store-b", capacity=7))
    )
    assert proposal.outcome is PlanningOutcome.PARTIAL_ALLOCATION
    assert proposal.total_units == 12
    assert proposal.remaining_risk_units == 18


def test_zero_capacity_route_yields_no_line() -> None:
    proposal = _plan(
        routes=(_route("store-a", capacity=0), _route("store-b", cost=150))
    )
    assert [ln.donor_location_id for ln in proposal.lines] == ["store-b"]


def test_no_routes_means_no_feasible_allocation() -> None:
    proposal = _plan(routes=())
    assert proposal.outcome is PlanningOutcome.NO_FEASIBLE_ALLOCATION
    assert proposal.lines == ()
    assert (proposal.initial_risk_units, proposal.remaining_risk_units) == (30, 30)
    assert proposal.total_cost_minor == 0


def test_no_donors_means_no_feasible_allocation() -> None:
    proposal = _plan(donors=(), routes=())
    assert proposal.outcome is PlanningOutcome.NO_FEASIBLE_ALLOCATION


def test_receiver_without_risk_needs_nothing() -> None:
    receiver = _snapshot(RECEIVER, on_hand=70)
    proposal = _plan(receiver=receiver)
    assert proposal.outcome is PlanningOutcome.NO_NEED
    assert proposal.lines == ()
    assert (proposal.initial_risk_units, proposal.remaining_risk_units) == (0, 0)


def test_zero_demand_receiver_with_zero_stock_needs_nothing() -> None:
    receiver = _snapshot(RECEIVER, on_hand=0, total=0)
    assert _plan(receiver=receiver).outcome is PlanningOutcome.NO_NEED


def test_receiver_with_incomplete_history_is_not_actionable() -> None:
    receiver = _snapshot(RECEIVER, on_hand=0, days=WINDOW[1:])
    proposal = _plan(receiver=receiver)
    assert proposal.outcome is PlanningOutcome.INSUFFICIENT_HISTORY
    assert proposal.lines == ()
    assert proposal.initial_risk_units is None
    assert proposal.remaining_risk_units is None
    assert proposal.total_units == 0


def test_donor_with_incomplete_history_cannot_supply() -> None:
    gappy = _snapshot("store-a", on_hand=10**6, days=WINDOW[:-1])
    proposal = _plan(donors=(gappy, DONOR_B))
    assert [(ln.donor_location_id, ln.quantity) for ln in proposal.lines] == [
        ("store-b", 30),
    ]


@pytest.mark.parametrize("on_hand", [0, 50, 80])
def test_donor_at_or_below_floor_is_never_worsened(on_hand: int) -> None:
    donor = _snapshot("store-a", on_hand=on_hand)
    proposal = _plan(donors=[donor], routes=[_route("store-a")])
    assert proposal.lines == ()
    assert proposal.outcome is PlanningOutcome.NO_FEASIBLE_ALLOCATION


# --- lead time ---------------------------------------------------------------


def test_lead_time_horizon_boundary() -> None:
    assert MAX_LEAD_DAYS == 6
    within = _plan(routes=(_route("store-a", lead=6), _route("store-b", lead=7)))
    assert [ln.donor_location_id for ln in within.lines] == ["store-a"]
    zero = _plan(routes=(_route("store-a", lead=0),))
    assert zero.lines[0].lead_days == 0


# --- region and scope ---------------------------------------------------------


def test_cross_region_is_denied_by_default() -> None:
    donor = _snapshot("store-a", on_hand=100, region="ege")
    proposal = _plan(donors=[donor], routes=[_route("store-a")])
    assert proposal.lines == ()


def test_cross_region_allowed_only_for_the_explicit_directed_pair() -> None:
    donor = _snapshot("store-a", on_hand=100, region="ege")
    allowed = _policy(allowed_cross_region_pairs=frozenset({("ege", "marmara")}))
    reverse = _policy(allowed_cross_region_pairs=frozenset({("marmara", "ege")}))
    assert (
        _plan(donors=[donor], routes=[_route("store-a")], policy=allowed).total_units
        == 20
    )
    assert _plan(donors=[donor], routes=[_route("store-a")], policy=reverse).lines == ()


def test_unauthorized_receiver_is_rejected() -> None:
    with pytest.raises(UnauthorizedScopeError):
        _plan(scope=ALL - {RECEIVER})


def test_unauthorized_donor_is_invisible() -> None:
    authorized = _plan(scope=ALL - {"store-a"})
    assert [ln.donor_location_id for ln in authorized.lines] == ["store-b"]
    assert "store-a" not in repr(authorized)


def test_unauthorized_donor_data_is_not_inspected() -> None:
    # Even a malformed foreign donor (other SKU, duplicate ID) raises nothing.
    foreign = _snapshot("store-x", on_hand=1, sku="sku-999")
    proposal = _plan(
        donors=(DONOR_A, DONOR_B, foreign, foreign),
        routes=(_route("store-a"), _route("store-b", cost=150), _route("store-x")),
    )
    assert "store-x" not in repr(proposal)


def test_untrusted_scope_types_are_rejected() -> None:
    with pytest.raises(DomainValueError):
        _plan(scope={RECEIVER, "store-a"})  # type: ignore[arg-type]


# --- invalid and contradictory input ------------------------------------------


def test_duplicate_donor_is_rejected() -> None:
    with pytest.raises(DomainValueError):
        _plan(donors=(DONOR_A, DONOR_A))


def test_duplicate_directed_route_is_rejected() -> None:
    with pytest.raises(DomainValueError):
        _plan(routes=(_route("store-a"), _route("store-a", cost=1)))


def test_receiver_listed_as_donor_is_rejected() -> None:
    with pytest.raises(DomainValueError):
        _plan(donors=(DONOR_A, RECEIVER_SNAP), routes=(_route("store-a"),))


def test_route_to_another_receiver_is_rejected() -> None:
    with pytest.raises(DomainValueError):
        _plan(routes=(_route("store-a", receiver="store-z"),))


def test_route_for_unknown_donor_is_rejected() -> None:
    with pytest.raises(DomainValueError):
        _plan(routes=(_route("store-a"), _route("store-c")))


def test_route_currency_mismatch_is_rejected() -> None:
    with pytest.raises(DomainValueError):
        _plan(routes=(_route("store-a", currency="EUR"),))


def test_donor_with_other_sku_is_rejected() -> None:
    other = _snapshot("store-a", on_hand=100, sku="sku-002")
    with pytest.raises(DomainValueError):
        _plan(donors=(other,), routes=(_route("store-a"),))


def test_sales_from_another_location_are_rejected() -> None:
    bad = dataclasses.replace(DONOR_A, sales=RECEIVER_SNAP.sales)
    with pytest.raises(DomainValueError):
        _plan(donors=(bad,), routes=(_route("store-a"),))


@pytest.mark.parametrize(
    "as_of", [datetime(2026, 3, 15, tzinfo=UTC), "2026-03-15", None]
)
def test_invalid_planning_date_is_rejected(as_of: object) -> None:
    with pytest.raises(DomainValueError):
        _plan(as_of=as_of)  # type: ignore[arg-type]


def test_planning_date_applies_to_every_location() -> None:
    # Same rows, later date: receiver and donors lose a window day together.
    proposal = _plan(as_of=AS_OF + timedelta(days=1))
    assert proposal.outcome is PlanningOutcome.INSUFFICIENT_HISTORY


def test_precomputed_risk_cannot_replace_trusted_inputs() -> None:
    risk = calculate_stockout_risk(RECEIVER_SNAP.position, RECEIVER_SNAP.sales, AS_OF)
    with pytest.raises(DomainValueError):
        _plan(receiver=risk)  # type: ignore[arg-type]
    with pytest.raises(DomainValueError):
        _plan(donors=(risk,))  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "field_value",
    [
        ("capacity_units", -1),
        ("capacity_units", True),
        ("unit_cost_minor", -1),
        ("unit_cost_minor", 1.5),
        ("lead_days", -1),
        ("lead_days", "2"),
        ("currency", "try"),
        ("currency", "TRYX"),
        ("currency", ""),
        ("donor_location_id", " store-a"),
        ("receiver_location_id", ""),
    ],
    ids=repr,
)
def test_invalid_route_values_are_rejected(field_value: tuple[str, object]) -> None:
    field, value = field_value
    with pytest.raises(DomainValueError):
        dataclasses.replace(_route("store-a"), **{field: value})


def test_self_route_is_rejected() -> None:
    with pytest.raises(DomainValueError):
        _route(RECEIVER)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("policy_id", ""),
        ("version", -1),
        ("version", True),
        ("minimum_stock_units", -1),
        ("coverage_days", -1),
        ("coverage_days", 2.0),
        ("currency", "tr"),
        ("allowed_cross_region_pairs", {("a", "b")}),
        ("allowed_cross_region_pairs", frozenset({("a", "a")})),
        ("allowed_cross_region_pairs", frozenset({("a",)})),
        ("allowed_cross_region_pairs", frozenset({("a", " b")})),
    ],
)
def test_invalid_policy_values_are_rejected(field: str, value: object) -> None:
    with pytest.raises(DomainValueError):
        _policy(**{field: value})


@pytest.mark.parametrize("region", ["", " marmara", 1])
def test_invalid_region_is_rejected(region: object) -> None:
    with pytest.raises(DomainValueError):
        dataclasses.replace(DONOR_A, region=region)


def test_location_snapshot_requires_typed_parts() -> None:
    with pytest.raises(DomainValueError):
        dataclasses.replace(DONOR_A, position=object())
    with pytest.raises(DomainValueError):
        dataclasses.replace(DONOR_A, sales=list(DONOR_A.sales))
    with pytest.raises(DomainValueError):
        dataclasses.replace(DONOR_A, sales=(object(),))


# --- exactness and immutability ----------------------------------------------


def test_huge_units_and_costs_stay_exact() -> None:
    big = 2**70
    receiver = _snapshot(RECEIVER, on_hand=0, total=big * 2)  # risk = big
    donor = _snapshot("store-a", on_hand=big * 3, total=0)  # floor 0
    cost = 2**62 + 1
    proposal = _plan(
        receiver=receiver,
        donors=[donor],
        routes=[_route("store-a", cost=cost, capacity=big * 5)],
    )
    assert proposal.total_units == big
    assert proposal.total_cost_minor == big * cost
    assert proposal.remaining_risk_units == 0


def test_inputs_are_not_mutated_and_results_are_frozen() -> None:
    donors = [DONOR_A, DONOR_B]
    routes = [_route("store-a"), _route("store-b", cost=150)]
    before = (list(donors), list(routes))
    proposal = _plan(donors=donors, routes=routes)
    assert (donors, routes) == before
    with pytest.raises(dataclasses.FrozenInstanceError):
        proposal.total_units = 0  # type: ignore[misc]
    with pytest.raises(dataclasses.FrozenInstanceError):
        proposal.lines[0].quantity = 0  # type: ignore[misc]
    with pytest.raises(dataclasses.FrozenInstanceError):
        _policy().version = 9  # type: ignore[misc]


# --- invariants ---------------------------------------------------------------


def _random_case(seed: int):  # type: ignore[no-untyped-def]
    rng = random.Random(seed)
    receiver = _snapshot(
        RECEIVER, on_hand=rng.randrange(0, 60), total=rng.randrange(0, 400)
    )
    names = [f"store-{i:02d}" for i in range(rng.randrange(0, 7))]
    donors = [
        _snapshot(
            n,
            on_hand=rng.randrange(0, 300),
            total=rng.randrange(0, 300),
            region=rng.choice(["marmara", "marmara", "ege"]),
        )
        for n in names
    ]
    routes = [
        _route(
            n,
            cost=rng.randrange(0, 50),
            capacity=rng.randrange(0, 60),
            lead=rng.randrange(0, 9),
        )
        for n in names
        if rng.random() < 0.85
    ]
    policy = _policy(
        minimum_stock_units=rng.randrange(0, 40),
        coverage_days=rng.randrange(0, 15),
        allowed_cross_region_pairs=rng.choice(
            [frozenset(), frozenset({("ege", "marmara")})]
        ),
    )
    scope = frozenset({RECEIVER, *[n for n in names if rng.random() < 0.8]})
    return receiver, donors, routes, policy, scope


@pytest.mark.parametrize("seed", range(60))
def test_allocation_invariants(seed: int) -> None:
    receiver, donors, routes, policy, scope = _random_case(seed)
    proposal = _plan(
        receiver=receiver, donors=donors, routes=routes, policy=policy, scope=scope
    )
    risk = proposal.initial_risk_units
    assert risk is not None
    route_by = {r.donor_location_id: r for r in routes}
    donor_by = {d.position.location_id: d for d in donors}
    quantities = [ln.quantity for ln in proposal.lines]
    assert all(q > 0 for q in quantities)
    assert sum(quantities) == proposal.total_units <= risk
    assert proposal.remaining_risk_units == risk - proposal.total_units
    assert proposal.total_cost_minor == sum(
        ln.quantity * ln.unit_cost_minor for ln in proposal.lines
    )
    assert len({ln.donor_location_id for ln in proposal.lines}) == len(proposal.lines)
    for ln in proposal.lines:
        route = route_by[ln.donor_location_id]
        donor = donor_by[ln.donor_location_id]
        assert ln.donor_location_id in scope
        assert ln.quantity <= route.capacity_units
        assert ln.quantity <= ln.donor_transferable_units
        assert donor.position.available - ln.quantity >= ln.donor_floor_units
        assert route.lead_days <= MAX_LEAD_DAYS
        assert ln.line_cost_minor == ln.quantity * route.unit_cost_minor
        if donor.region != receiver.region:
            assert (donor.region, receiver.region) in policy.allowed_cross_region_pairs
    keys = [(ln.unit_cost_minor, ln.donor_location_id) for ln in proposal.lines]
    assert keys == sorted(keys)
    expected = (
        PlanningOutcome.NO_NEED
        if risk == 0
        else PlanningOutcome.FULL_ALLOCATION
        if proposal.total_units == risk
        else PlanningOutcome.PARTIAL_ALLOCATION
        if proposal.total_units
        else PlanningOutcome.NO_FEASIBLE_ALLOCATION
    )
    assert proposal.outcome is expected


@pytest.mark.parametrize("seed", range(20))
def test_greedy_is_bounded_monotone_and_replayable(seed: int) -> None:
    receiver, donors, routes, policy, scope = _random_case(seed)
    first = _plan(
        receiver=receiver, donors=donors, routes=routes, policy=policy, scope=scope
    )
    again = _plan(
        receiver=receiver,
        donors=donors[::-1],
        routes=routes[::-1],
        policy=policy,
        scope=scope,
    )
    assert first == again
    running = 0
    for ln in first.lines:
        running += ln.quantity
        assert running <= (first.initial_risk_units or 0)
    # A line is only short of its donor/route limit when the need is exhausted.
    for ln in first.lines[:-1]:
        cap = next(
            r.capacity_units
            for r in routes
            if r.donor_location_id == ln.donor_location_id
        )
        assert ln.quantity == min(ln.donor_transferable_units, cap)


# --- F-M202-01: currency must be exactly three uppercase ASCII letters --------

BAD_CURRENCIES = [
    "A1B",
    "T-Y",
    "A\x00B",
    "TR ",
    " TR",
    "TRY ",
    "ÄBC",
    "Try",
    "123",
    "TR",
    "TRYY",
]


@pytest.mark.parametrize("currency", BAD_CURRENCIES, ids=repr)
def test_policy_currency_must_be_three_uppercase_ascii_letters(currency: str) -> None:
    with pytest.raises(DomainValueError):
        _policy(currency=currency)


@pytest.mark.parametrize("currency", BAD_CURRENCIES, ids=repr)
def test_route_currency_must_be_three_uppercase_ascii_letters(currency: str) -> None:
    with pytest.raises(DomainValueError):
        _route("store-a", currency=currency)


@pytest.mark.parametrize("currency", ["TRY", "EUR", "XYZ"])
def test_three_uppercase_ascii_letters_are_accepted(currency: str) -> None:
    assert _policy(currency=currency).currency == currency
    assert _route("store-a", currency=currency).currency == currency
