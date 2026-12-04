"""The M3-02 tool catalogue: three explicitly composed, read-only tools.

| Logical name (v1)             | Class | Permissions (all required)                      |
|-------------------------------|-------|-------------------------------------------------|
| inventory.get_positions       | D0    | inventory:read                                  |
| sales.get_velocity            | D0    | sales:read                                      |
| inventory.simulate_transfer   | D1    | inventory:read, sales:read, inventory:simulate  |

- ``inventory.get_positions`` keeps the plural contract name but reads one
  exact location/SKU in v1 (no listing or pagination). A missing record is
  ``NOT_FOUND``, never zero.
- ``sales.get_velocity`` reads completed daily sales only (no inventory). It
  uses the M2 14-date window rules; an incomplete window is
  ``insufficient_history`` with unknown totals, and an explicit zero-sales
  history is ``complete`` with total 0.
- ``inventory.simulate_transfer`` recomputes the M2 plan in one read-only
  transaction over the server-granted store scope. It persists nothing (no
  proposal, receipt or reservation) and exposes no execution or receipt
  lookup.

``knowledge.search_policy`` is deferred to M4; ``inventory.create_proposal``
and ``inventory.execute_transfer`` to M7. Handlers only call the injected read
backend and convert domain values into plain output data; the dispatcher
validates that data before release.
"""

from datetime import date, datetime, timedelta
from fractions import Fraction
from typing import Any

from retailagent.domain.inventory import DomainValueError, InventoryPosition
from retailagent.domain.stockout_risk import WINDOW_DAYS, summarize_sales_window
from retailagent.domain.transfer_planner import TransferProposal
from retailagent.security.authorization import Permission
from retailagent.tools.registry import RiskClass, ToolDefinition, ToolRegistry
from retailagent.tools.schemas import (
    GetPositionsInput,
    GetVelocityInput,
    PositionOutput,
    SimulateTransferInput,
    SimulationOutput,
    VelocityOutput,
)

INVALID: dict[str, object] = {}  # fails output validation: INVALID_RESULT


def _instant(value: datetime) -> str:
    return value.isoformat().replace("+00:00", "Z")


def _day(value: date) -> str:
    return value.isoformat()


# --- inventory.get_positions ---------------------------------------------------


async def _positions(
    backend: Any, args: GetPositionsInput, scope: frozenset[str]
) -> dict[str, object]:
    position = await backend.inventory_position(args.location_id, args.sku_id)
    if not isinstance(position, InventoryPosition):
        return INVALID
    return {
        "location_id": position.location_id,
        "sku_id": position.sku_id,
        "on_hand": position.on_hand,
        "reserved": position.reserved,
        "available": position.available,
        "version": position.version,
        "observed_at": _instant(position.observed_at),
    }


def _check_positions(
    args: GetPositionsInput, scope: frozenset[str], out: Any
) -> tuple[str, ...] | None:
    if (
        (out.location_id, out.sku_id) != (args.location_id, args.sku_id)
        or out.location_id not in scope
        or out.reserved > out.on_hand
        or out.available != out.on_hand - out.reserved
    ):
        return None
    return (f"erp_inventory:{out.location_id}/{out.sku_id}@{out.version}",)


# --- sales.get_velocity ----------------------------------------------------------


async def _velocity(
    backend: Any, args: GetVelocityInput, scope: frozenset[str]
) -> dict[str, object]:
    as_of = date.fromisoformat(args.as_of_business_date)
    rows = await backend.sales_window(args.location_id, args.sku_id, as_of)
    if not isinstance(rows, tuple):
        return INVALID
    try:
        window = summarize_sales_window(args.location_id, args.sku_id, rows, as_of)
    except DomainValueError:
        return INVALID
    total = window.total_units
    velocity = None if total is None else Fraction(total, WINDOW_DAYS)
    return {
        "location_id": args.location_id,
        "sku_id": args.sku_id,
        "as_of_business_date": _day(as_of),
        "window_start": _day(window.window_start),
        "window_end": _day(window.window_end),
        "window_days": WINDOW_DAYS,
        "status": "complete" if total is not None else "insufficient_history",
        "observed_days": window.observed_days,
        "missing_dates": [_day(d) for d in window.missing_dates],
        "total_units": total,
        "velocity_numerator": None if velocity is None else velocity.numerator,
        "velocity_denominator": None if velocity is None else velocity.denominator,
    }


def _check_velocity(
    args: GetVelocityInput, scope: frozenset[str], out: Any
) -> tuple[str, ...] | None:
    as_of = date.fromisoformat(args.as_of_business_date)
    start = as_of - timedelta(days=WINDOW_DAYS)
    end = as_of - timedelta(days=1)
    complete = out.status == "complete"
    known = (out.total_units, out.velocity_numerator, out.velocity_denominator)
    try:
        missing = [date.fromisoformat(d) for d in out.missing_dates]
    except ValueError:
        return None
    if (
        any(v is not None and v < 0 for v in known)
        or (
            out.velocity_denominator is not None
            and not 1 <= out.velocity_denominator <= 14
        )
        or (out.location_id, out.sku_id, out.as_of_business_date)
        != (args.location_id, args.sku_id, args.as_of_business_date)
        or out.location_id not in scope
        or (out.window_start, out.window_end) != (_day(start), _day(end))
        or out.observed_days + len(missing) != WINDOW_DAYS
        or missing != sorted(set(missing))
        or not all(start <= d <= end for d in missing)
        or complete != (not missing)
        or complete != all(v is not None for v in known)
        or (not complete and any(v is not None for v in known))
    ):
        return None
    if complete and Fraction(out.velocity_numerator, out.velocity_denominator) != (
        Fraction(out.total_units, WINDOW_DAYS)
    ):
        return None
    return (
        f"erp_daily_sales:{out.location_id}/{out.sku_id}:{_day(start)}..{_day(end)}",
    )


# --- inventory.simulate_transfer ---------------------------------------------------


async def _simulate(
    backend: Any, args: SimulateTransferInput, scope: frozenset[str]
) -> dict[str, object]:
    as_of = date.fromisoformat(args.as_of_business_date)
    plan = await backend.simulate_transfer(
        args.receiver_location_id, args.sku_id, as_of, scope
    )
    if not isinstance(plan, TransferProposal):
        return INVALID
    return {
        "receiver_location_id": plan.receiver_location_id,
        "sku_id": plan.sku_id,
        "as_of_business_date": _day(plan.as_of_business_date),
        "policy_id": plan.policy_id,
        "policy_version": plan.policy_version,
        "currency": plan.currency,
        "receiver_snapshot_version": plan.receiver_snapshot_version,
        "receiver_snapshot_observed_at": _instant(plan.receiver_snapshot_observed_at),
        "outcome": plan.outcome.value,
        "initial_risk_units": plan.initial_risk_units,
        "lines": [
            {
                "donor_location_id": line.donor_location_id,
                "donor_snapshot_version": line.donor_snapshot_version,
                "donor_snapshot_observed_at": _instant(line.donor_snapshot_observed_at),
                "quantity": line.quantity,
                "unit_cost_minor": line.unit_cost_minor,
                "line_cost_minor": line.line_cost_minor,
                "lead_days": line.lead_days,
                "route_capacity_units": line.route_capacity_units,
                "donor_floor_units": line.donor_floor_units,
                "donor_transferable_units": line.donor_transferable_units,
            }
            for line in plan.lines
        ],
        "total_units": plan.total_units,
        "remaining_risk_units": plan.remaining_risk_units,
        "total_cost_minor": plan.total_cost_minor,
    }


def _check_simulation(
    args: SimulateTransferInput, scope: frozenset[str], out: Any
) -> tuple[str, ...] | None:
    donors = [line.donor_location_id for line in out.lines]
    risks = (out.initial_risk_units, out.remaining_risk_units)
    if (
        any(r is not None and r < 0 for r in risks)
        or (out.receiver_location_id, out.sku_id, out.as_of_business_date)
        != (args.receiver_location_id, args.sku_id, args.as_of_business_date)
        or out.receiver_location_id not in scope
        or not set(donors) <= scope
        or out.receiver_location_id in donors
        or len(set(donors)) != len(donors)
        or out.total_units != sum(line.quantity for line in out.lines)
        or out.total_cost_minor != sum(line.line_cost_minor for line in out.lines)
        or any(
            line.line_cost_minor != line.quantity * line.unit_cost_minor
            or line.quantity > line.route_capacity_units
            or line.quantity > line.donor_transferable_units
            for line in out.lines
        )
    ):
        return None
    sku = out.sku_id
    return (
        f"erp_transfer_policy:{out.policy_id}@{out.policy_version}",
        f"erp_inventory:{out.receiver_location_id}/{sku}@{out.receiver_snapshot_version}",
        *(
            f"erp_inventory:{line.donor_location_id}/{sku}@{line.donor_snapshot_version}"
            for line in out.lines
        ),
    )


def build_registry() -> ToolRegistry:
    """The only composition of the tool registry."""
    return ToolRegistry(
        (
            ToolDefinition(
                logical_name="inventory.get_positions",
                version=1,
                description=(
                    "Read the current stock snapshot of one SKU at one "
                    "authorized location."
                ),
                input_schema=GetPositionsInput,
                output_schema=PositionOutput,
                permissions=frozenset({Permission.INVENTORY_READ}),
                risk_class=RiskClass.D0,
                timeout_seconds=5.0,
                resources=lambda a: (a.location_id,),
                handler=_positions,
                check_result=_check_positions,
            ),
            ToolDefinition(
                logical_name="sales.get_velocity",
                version=1,
                description=(
                    "Read the 14 completed business days of sales before a date "
                    "for one SKU at one authorized location."
                ),
                input_schema=GetVelocityInput,
                output_schema=VelocityOutput,
                permissions=frozenset({Permission.SALES_READ}),
                risk_class=RiskClass.D0,
                timeout_seconds=5.0,
                resources=lambda a: (a.location_id,),
                handler=_velocity,
                check_result=_check_velocity,
            ),
            ToolDefinition(
                logical_name="inventory.simulate_transfer",
                version=1,
                description=(
                    "Calculate, without saving anything, a transfer proposal "
                    "for one SKU to one authorized receiving location."
                ),
                input_schema=SimulateTransferInput,
                output_schema=SimulationOutput,
                permissions=frozenset(
                    {
                        Permission.INVENTORY_READ,
                        Permission.SALES_READ,
                        Permission.INVENTORY_SIMULATE,
                    }
                ),
                risk_class=RiskClass.D1,
                timeout_seconds=10.0,
                resources=lambda a: (a.receiver_location_id,),
                handler=_simulate,
                check_result=_check_simulation,
                grant_scope=True,
            ),
        )
    )
