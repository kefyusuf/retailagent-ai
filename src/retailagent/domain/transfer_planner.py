"""Deterministic transfer proposal for one receiver and one SKU.

A bounded, project-defined greedy heuristic over a synthetic policy fixture.
It is not a global optimum, a solver, a real retailer policy or an industry
standard, and it never mutates or reserves inventory.

Rules (all quantities and money are exact ``int``; money is integer minor
units of the single policy currency, e.g. TRY kuruş; no FX):

- Risk for the receiver and every donor is recalculated here with
  ``calculate_stockout_risk`` from trusted positions and completed daily sales
  for one shared ``as_of_business_date``. Pre-computed risks are not accepted.
- Receiver with incomplete history: ``INSUFFICIENT_HISTORY``, no lines,
  unknown risk. Receiver risk 0: ``NO_NEED``. Donors with incomplete history
  cannot supply (no imputation).
- Donor floor = max(minimum_stock_units, ceil(total_sales * coverage_days / 14))
  i.e. ceil(exact daily velocity * coverage days). Transferable =
  max(available - floor, 0); a donor at or below its floor never gives units.
- Eligibility: the donor is in the trusted ``authorized_location_ids`` scope,
  has exactly one directed route to the receiver with ``lead_days <=
  MAX_LEAD_DAYS`` (dispatch on ``as_of``, arrival within the 7-day horizon;
  calendar days; no claim about intra-horizon stock levels) and the same
  region as the receiver, unless the policy explicitly lists the directed
  ``(donor_region, receiver_region)`` pair. Cross-region is denied by default.
- Allocation: eligible donors sorted by ``(unit_cost_minor, donor_location_id)``
  (exact, case-sensitive); each gets ``min(transferable, route capacity,
  remaining need)`` while positive. One line per donor, at most one route per
  donor, no shared capacity across SKUs.
- Remaining risk is projected after hypothetical arrivals, not a guarantee.

Scope: the receiver must be authorized (``UnauthorizedScopeError`` otherwise).
Donors and routes outside the scope are dropped before any inspection, so
nothing about them appears in errors or results. The scope is a trusted
planning input, not an authorization mechanism by itself.
"""

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from enum import StrEnum
from string import ascii_uppercase

from retailagent.domain.inventory import (
    DailySales,
    DomainValueError,
    InventoryPosition,
    require_business_date,
    require_count,
    require_identifier,
)
from retailagent.domain.stockout_risk import (
    WINDOW_DAYS,
    StockoutStatus,
    calculate_stockout_risk,
)

MAX_LEAD_DAYS = 6


class UnauthorizedScopeError(DomainValueError):
    """The receiver is outside the trusted planning scope."""


class PlanningOutcome(StrEnum):
    FULL_ALLOCATION = "full_allocation"
    PARTIAL_ALLOCATION = "partial_allocation"
    NO_FEASIBLE_ALLOCATION = "no_feasible_allocation"
    NO_NEED = "no_need"
    INSUFFICIENT_HISTORY = "insufficient_history"


def _require_currency(value: object) -> str:
    # Exactly three characters, each in A-Z. isupper() alone accepts uncased
    # characters such as digits, punctuation and NUL ("A1B", "T-Y", "A\x00B").
    if not (
        isinstance(value, str)
        and len(value) == 3
        and all(char in ascii_uppercase for char in value)
    ):
        raise DomainValueError("currency must be three uppercase ASCII letters")
    return value


@dataclass(frozen=True, slots=True)
class TransferPolicy:
    """Synthetic, versioned transfer policy (project fixture, not real policy)."""

    policy_id: str
    version: int
    minimum_stock_units: int
    coverage_days: int
    currency: str
    allowed_cross_region_pairs: frozenset[tuple[str, str]] = field(default=frozenset())

    def __post_init__(self) -> None:
        require_identifier("policy_id", self.policy_id)
        require_count("version", self.version)
        require_count("minimum_stock_units", self.minimum_stock_units)
        require_count("coverage_days", self.coverage_days)
        _require_currency(self.currency)
        pairs = self.allowed_cross_region_pairs
        if not isinstance(pairs, frozenset):
            raise DomainValueError("allowed_cross_region_pairs must be a frozenset")
        for pair in pairs:
            if not isinstance(pair, tuple) or len(pair) != 2:
                raise DomainValueError("cross-region pairs must be (donor, receiver)")
            donor_region = require_identifier("region", pair[0])
            if donor_region == require_identifier("region", pair[1]):
                raise DomainValueError(
                    "a cross-region pair needs two different regions"
                )


@dataclass(frozen=True, slots=True)
class Route:
    """Directed transport option from one donor to the receiver."""

    donor_location_id: str
    receiver_location_id: str
    capacity_units: int
    unit_cost_minor: int
    currency: str
    lead_days: int

    def __post_init__(self) -> None:
        donor = require_identifier("donor_location_id", self.donor_location_id)
        if donor == require_identifier(
            "receiver_location_id", self.receiver_location_id
        ):
            raise DomainValueError("a route cannot transfer to its own location")
        require_count("capacity_units", self.capacity_units)
        require_count("unit_cost_minor", self.unit_cost_minor)
        require_count("lead_days", self.lead_days)
        _require_currency(self.currency)


@dataclass(frozen=True, slots=True)
class LocationSnapshot:
    """Trusted planning input for one location: stock, region and sales rows."""

    position: InventoryPosition
    region: str
    sales: tuple[DailySales, ...]

    def __post_init__(self) -> None:
        if not isinstance(self.position, InventoryPosition):
            raise DomainValueError("position must be an InventoryPosition")
        require_identifier("region", self.region)
        if not isinstance(self.sales, tuple) or not all(
            isinstance(row, DailySales) for row in self.sales
        ):
            raise DomainValueError("sales must be a tuple of DailySales")


@dataclass(frozen=True, slots=True)
class TransferLine:
    donor_location_id: str
    donor_snapshot_version: int
    donor_snapshot_observed_at: datetime
    quantity: int
    unit_cost_minor: int
    line_cost_minor: int
    lead_days: int
    route_capacity_units: int
    donor_floor_units: int
    donor_transferable_units: int


@dataclass(frozen=True, slots=True)
class TransferProposal:
    """Non-executable proposal. Carries the versions needed to revalidate it."""

    receiver_location_id: str
    sku_id: str
    as_of_business_date: date
    policy_id: str
    policy_version: int
    currency: str
    receiver_snapshot_version: int
    receiver_snapshot_observed_at: datetime
    outcome: PlanningOutcome
    initial_risk_units: int | None
    lines: tuple[TransferLine, ...]
    total_units: int
    remaining_risk_units: int | None
    total_cost_minor: int


def _donor_floor(total_sales: int, policy: TransferPolicy) -> int:
    coverage = -(-total_sales * policy.coverage_days // WINDOW_DAYS)
    return max(policy.minimum_stock_units, coverage)


def plan_transfer(
    *,
    receiver: LocationSnapshot,
    donors: Sequence[LocationSnapshot],
    routes: Sequence[Route],
    policy: TransferPolicy,
    as_of_business_date: date,
    authorized_location_ids: frozenset[str],
) -> TransferProposal:
    """Plan a transfer proposal. Invalid input raises ``DomainValueError``."""
    if not isinstance(receiver, LocationSnapshot):
        raise DomainValueError("receiver must be a LocationSnapshot")
    if not isinstance(policy, TransferPolicy):
        raise DomainValueError("policy must be a TransferPolicy")
    as_of = require_business_date("as_of_business_date", as_of_business_date)
    if not isinstance(authorized_location_ids, frozenset):
        raise DomainValueError("authorized_location_ids must be a frozenset")
    receiver_id = receiver.position.location_id
    sku = receiver.position.sku_id
    if receiver_id not in authorized_location_ids:
        raise UnauthorizedScopeError("receiver is outside the planning scope")

    # Drop out-of-scope donors and routes before inspecting anything else.
    in_scope: dict[str, LocationSnapshot] = {}
    for donor in donors:
        if not isinstance(donor, LocationSnapshot):
            raise DomainValueError("donors must be LocationSnapshot values")
        donor_id = donor.position.location_id
        if donor_id not in authorized_location_ids:
            continue
        if donor_id == receiver_id:
            raise DomainValueError("the receiver cannot also be a donor")
        if donor_id in in_scope:
            raise DomainValueError("duplicate donor location")
        if donor.position.sku_id != sku:
            raise DomainValueError("donor snapshot is for another SKU")
        in_scope[donor_id] = donor

    route_by_donor: dict[str, Route] = {}
    for route in routes:
        if not isinstance(route, Route):
            raise DomainValueError("routes must be Route values")
        if route.donor_location_id not in authorized_location_ids:
            continue
        if route.receiver_location_id != receiver_id:
            raise DomainValueError("route targets another receiver")
        if route.donor_location_id not in in_scope:
            raise DomainValueError("route references an unknown donor")
        if route.donor_location_id in route_by_donor:
            raise DomainValueError("duplicate directed route")
        if route.currency != policy.currency:
            raise DomainValueError("route currency differs from policy currency")
        route_by_donor[route.donor_location_id] = route

    receiver_risk = calculate_stockout_risk(receiver.position, receiver.sales, as_of)
    candidates: list[tuple[Route, LocationSnapshot, int, int]] = []
    for donor_id, donor in in_scope.items():
        # Validates every in-scope donor's rows, even if it has no route.
        donor_risk = calculate_stockout_risk(donor.position, donor.sales, as_of)
        donor_route = route_by_donor.get(donor_id)
        if (
            donor_route is None
            or donor_route.lead_days > MAX_LEAD_DAYS
            or donor_risk.total_sales_units is None
        ):
            continue
        if donor.region != receiver.region and (
            (donor.region, receiver.region) not in policy.allowed_cross_region_pairs
        ):
            continue
        floor = _donor_floor(donor_risk.total_sales_units, policy)
        transferable = max(donor.position.available - floor, 0)
        candidates.append((donor_route, donor, floor, transferable))

    initial = receiver_risk.risk_units
    lines: list[TransferLine] = []
    need = initial or 0
    for route, donor, floor, transferable in sorted(
        candidates, key=lambda c: (c[0].unit_cost_minor, c[0].donor_location_id)
    ):
        quantity = min(transferable, route.capacity_units, need)
        if quantity <= 0:
            continue
        need -= quantity
        lines.append(
            TransferLine(
                donor_location_id=route.donor_location_id,
                donor_snapshot_version=donor.position.version,
                donor_snapshot_observed_at=donor.position.observed_at,
                quantity=quantity,
                unit_cost_minor=route.unit_cost_minor,
                line_cost_minor=quantity * route.unit_cost_minor,
                lead_days=route.lead_days,
                route_capacity_units=route.capacity_units,
                donor_floor_units=floor,
                donor_transferable_units=transferable,
            )
        )

    total = sum(line.quantity for line in lines)
    if receiver_risk.status is StockoutStatus.INSUFFICIENT_HISTORY or initial is None:
        outcome, remaining = PlanningOutcome.INSUFFICIENT_HISTORY, None
    elif initial == 0:
        outcome, remaining = PlanningOutcome.NO_NEED, 0
    else:
        remaining = initial - total
        outcome = (
            PlanningOutcome.FULL_ALLOCATION
            if remaining == 0
            else PlanningOutcome.PARTIAL_ALLOCATION
            if total
            else PlanningOutcome.NO_FEASIBLE_ALLOCATION
        )
    return TransferProposal(
        receiver_location_id=receiver_id,
        sku_id=sku,
        as_of_business_date=as_of,
        policy_id=policy.policy_id,
        policy_version=policy.version,
        currency=policy.currency,
        receiver_snapshot_version=receiver.position.version,
        receiver_snapshot_observed_at=receiver.position.observed_at,
        outcome=outcome,
        initial_risk_units=initial,
        lines=tuple(lines),
        total_units=total,
        remaining_risk_units=remaining,
        total_cost_minor=sum(line.line_cost_minor for line in lines),
    )
