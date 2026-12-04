"""Deterministic seven-day stockout risk for one location/SKU snapshot.

Baseline (project-defined, synthetic business assumption; not a forecast model,
retailer policy or industry standard, and no accuracy claim):

- History window: the 14 complete business dates
  ``[as_of - 14 days, as_of - 1 day]``. Rows outside it (older, the current
  day, future) are ignored. Every window date needs exactly one row; a missing
  date yields ``INSUFFICIENT_HISTORY`` and is never treated as zero. Whether a
  day is complete is established upstream by the caller.
- Horizon: the 7 calendar dates ``[as_of, as_of + 6 days]``.
- ``daily_velocity = total / 14`` as an exact ``Fraction``.
- ``projected_demand = ceil(total * 7 / 14)`` in integer arithmetic.
- ``risk = max(projected_demand - available, 0)``.

Known limitations: sales during stockouts understate true demand (censoring);
incoming shipments are not modeled; snapshot staleness is not judged here
(``observed_at`` and ``version`` are carried for later revalidation). No clock,
timezone, randomness or I/O is used.
"""

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from enum import StrEnum
from fractions import Fraction

from retailagent.domain.inventory import (
    DailySales,
    DomainValueError,
    InventoryPosition,
    require_business_date,
)

WINDOW_DAYS = 14
HORIZON_DAYS = 7


class StockoutStatus(StrEnum):
    AT_RISK = "at_risk"
    NO_PROJECTED_SHORTFALL = "no_projected_shortfall"
    INSUFFICIENT_HISTORY = "insufficient_history"


@dataclass(frozen=True, slots=True)
class StockoutRisk:
    """Outcome for one scope. Demand fields are ``None`` when history is
    insufficient, so an unknown result can never be read as zero risk."""

    location_id: str
    sku_id: str
    snapshot_version: int
    snapshot_observed_at: datetime
    as_of_business_date: date
    window_start: date
    window_end: date
    horizon_start: date
    horizon_end: date
    status: StockoutStatus
    observed_days: int
    missing_dates: tuple[date, ...]
    available_units: int
    total_sales_units: int | None
    daily_velocity: Fraction | None
    projected_demand_units: int | None
    risk_units: int | None


@dataclass(frozen=True, slots=True)
class SalesWindow:
    """Completed-sales history for one location/SKU over the 14-date window.
    ``total_units`` is ``None`` when any window date has no row."""

    window_start: date
    window_end: date
    observed_days: int
    missing_dates: tuple[date, ...]
    total_units: int | None


def summarize_sales_window(
    location_id: str,
    sku_id: str,
    sales: Iterable[DailySales],
    as_of_business_date: date,
) -> SalesWindow:
    """Window rules shared by the risk calculation and the velocity tool.
    Invalid input raises ``DomainValueError``."""
    as_of = require_business_date("as_of_business_date", as_of_business_date)
    try:
        window_start = as_of - timedelta(days=WINDOW_DAYS)
    except OverflowError:
        raise DomainValueError("as_of_business_date is out of range") from None
    window_end = as_of - timedelta(days=1)
    by_date: dict[date, int] = {}
    for row in sales:
        if not isinstance(row, DailySales):
            raise DomainValueError("sales rows must be DailySales")
        if (row.location_id, row.sku_id) != (location_id, sku_id):
            raise DomainValueError("sales row belongs to another location or SKU")
        if not window_start <= row.business_date <= window_end:
            continue
        if row.business_date in by_date:
            raise DomainValueError("duplicate sales row for a business date")
        by_date[row.business_date] = row.units
    window = [window_start + timedelta(days=i) for i in range(WINDOW_DAYS)]
    missing = tuple(day for day in window if day not in by_date)
    return SalesWindow(
        window_start=window_start,
        window_end=window_end,
        observed_days=len(by_date),
        missing_dates=missing,
        total_units=None if missing else sum(by_date.values()),
    )


def calculate_stockout_risk(
    position: InventoryPosition,
    sales: Iterable[DailySales],
    as_of_business_date: date,
) -> StockoutRisk:
    """Compute the baseline risk. Invalid input raises ``DomainValueError``;
    valid but incomplete history returns ``INSUFFICIENT_HISTORY``."""
    if not isinstance(position, InventoryPosition):
        raise DomainValueError("position must be an InventoryPosition")
    as_of = require_business_date("as_of_business_date", as_of_business_date)
    try:
        horizon_end = as_of + timedelta(days=HORIZON_DAYS - 1)
    except OverflowError:
        raise DomainValueError("as_of_business_date is out of range") from None
    window = summarize_sales_window(position.location_id, position.sku_id, sales, as_of)
    total = window.total_units
    velocity: Fraction | None = None
    projected: int | None = None
    risk: int | None = None
    status = StockoutStatus.INSUFFICIENT_HISTORY
    if total is not None:
        velocity = Fraction(total, WINDOW_DAYS)
        # ceil(total * HORIZON / WINDOW) for non-negative integers, no floats.
        projected = -(-total * HORIZON_DAYS // WINDOW_DAYS)
        risk = max(projected - position.available, 0)
        status = (
            StockoutStatus.AT_RISK if risk else StockoutStatus.NO_PROJECTED_SHORTFALL
        )
    return StockoutRisk(
        location_id=position.location_id,
        sku_id=position.sku_id,
        snapshot_version=position.version,
        snapshot_observed_at=position.observed_at,
        as_of_business_date=as_of,
        window_start=window.window_start,
        window_end=window.window_end,
        horizon_start=as_of,
        horizon_end=horizon_end,
        status=status,
        observed_days=window.observed_days,
        missing_dates=window.missing_dates,
        available_units=position.available,
        total_sales_units=total,
        daily_velocity=velocity,
        projected_demand_units=projected,
        risk_units=risk,
    )
