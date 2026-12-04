import random
from collections.abc import Sequence
from datetime import UTC, date, datetime, timedelta
from fractions import Fraction

import pytest

from retailagent.domain.inventory import DailySales, DomainValueError, InventoryPosition
from retailagent.domain.stockout_risk import (
    HORIZON_DAYS,
    WINDOW_DAYS,
    StockoutStatus,
    calculate_stockout_risk,
)

AS_OF = date(2026, 3, 15)
LOCATION, SKU = "store-001", "sku-001"
OBSERVED = datetime(2026, 3, 15, 6, 0, tzinfo=UTC)


def _position(on_hand: int = 45, reserved: int = 5, **kw: object) -> InventoryPosition:
    values: dict[str, object] = {
        "location_id": LOCATION,
        "sku_id": SKU,
        "on_hand": on_hand,
        "reserved": reserved,
        "version": 7,
        "observed_at": OBSERVED,
    }
    values.update(kw)
    return InventoryPosition(**values)  # type: ignore[arg-type]


def _window(as_of: date = AS_OF) -> list[date]:
    return [as_of - timedelta(days=offset) for offset in range(WINDOW_DAYS, 0, -1)]


def _history(units: Sequence[int], as_of: date = AS_OF) -> list[DailySales]:
    assert len(units) == WINDOW_DAYS
    return [
        DailySales(location_id=LOCATION, sku_id=SKU, business_date=day, units=n)
        for day, n in zip(_window(as_of), units, strict=True)
    ]


def _even(total: int) -> list[int]:
    """Fourteen nonnegative daily totals summing to ``total``."""
    base, extra = divmod(total, WINDOW_DAYS)
    return [base + (1 if i < extra else 0) for i in range(WINDOW_DAYS)]


# --- golden and boundary cases -----------------------------------------------


def test_golden_case() -> None:
    result = calculate_stockout_risk(_position(45, 5), _history([10] * 14), AS_OF)
    assert result.status is StockoutStatus.AT_RISK
    assert result.total_sales_units == 140
    assert result.daily_velocity == Fraction(10)
    assert result.available_units == 40
    assert result.projected_demand_units == 70
    assert result.risk_units == 30
    assert result.observed_days == 14
    assert result.missing_dates == ()


def test_result_carries_scope_snapshot_window_and_horizon() -> None:
    result = calculate_stockout_risk(_position(), _history([10] * 14), AS_OF)
    assert (result.location_id, result.sku_id) == (LOCATION, SKU)
    assert (result.snapshot_version, result.snapshot_observed_at) == (7, OBSERVED)
    assert result.as_of_business_date == AS_OF
    assert (result.window_start, result.window_end) == (
        date(2026, 3, 1),
        date(2026, 3, 14),
    )
    assert (result.horizon_start, result.horizon_end) == (AS_OF, date(2026, 3, 21))


@pytest.mark.parametrize(
    ("total", "projected"),
    [(0, 0), (1, 1), (2, 1), (13, 7), (14, 7), (15, 8), (139, 70), (141, 71)],
)
def test_projected_demand_is_ceiling_of_half_the_window_total(
    total: int, projected: int
) -> None:
    result = calculate_stockout_risk(_position(0, 0), _history(_even(total)), AS_OF)
    assert result.projected_demand_units == projected
    assert result.daily_velocity == Fraction(total, 14)


def test_odd_total_rounds_up_to_whole_unit() -> None:
    result = calculate_stockout_risk(_position(0, 0), _history(_even(15)), AS_OF)
    assert result.projected_demand_units == 8
    assert result.risk_units == 8


@pytest.mark.parametrize(
    ("on_hand", "reserved", "risk", "status"),
    [
        (0, 0, 70, StockoutStatus.AT_RISK),
        (70, 0, 0, StockoutStatus.NO_PROJECTED_SHORTFALL),
        (69, 0, 1, StockoutStatus.AT_RISK),
        (500, 0, 0, StockoutStatus.NO_PROJECTED_SHORTFALL),
        (75, 5, 0, StockoutStatus.NO_PROJECTED_SHORTFALL),
        (10, 10, 70, StockoutStatus.AT_RISK),
    ],
    ids=[
        "zero-inventory",
        "exact-coverage",
        "one-short",
        "excess",
        "reserved",
        "all-reserved",
    ],
)
def test_coverage_boundaries(
    on_hand: int, reserved: int, risk: int, status: StockoutStatus
) -> None:
    result = calculate_stockout_risk(
        _position(on_hand, reserved), _history([10] * 14), AS_OF
    )
    assert result.risk_units == risk
    assert result.status is status


def test_all_zero_sales_window_is_valid_with_no_shortfall() -> None:
    result = calculate_stockout_risk(_position(0, 0), _history([0] * 14), AS_OF)
    assert result.status is StockoutStatus.NO_PROJECTED_SHORTFALL
    assert result.total_sales_units == 0
    assert result.daily_velocity == Fraction(0)
    assert (result.projected_demand_units, result.risk_units) == (0, 0)


def test_integers_beyond_float_precision_stay_exact() -> None:
    huge = 2**60 + 1
    units = [huge] * 13 + [huge + 1]
    total = huge * 14 + 1
    result = calculate_stockout_risk(_position(0, 0), _history(units), AS_OF)
    assert result.total_sales_units == total
    assert result.projected_demand_units == (total + 1) // 2
    assert result.projected_demand_units != int(float(total) * 7 / 14)
    assert result.daily_velocity == Fraction(total, 14)


@pytest.mark.parametrize(
    ("as_of", "start", "end"),
    [
        (date(2024, 3, 5), date(2024, 2, 20), date(2024, 3, 4)),  # includes Feb 29
        (date(2026, 5, 3), date(2026, 4, 19), date(2026, 5, 2)),  # month boundary
        (date(2027, 1, 7), date(2026, 12, 24), date(2027, 1, 6)),  # year boundary
    ],
    ids=["leap-day", "month", "year"],
)
def test_window_covers_fourteen_calendar_dates_across_boundaries(
    as_of: date, start: date, end: date
) -> None:
    result = calculate_stockout_risk(_position(), _history([1] * 14, as_of), as_of)
    assert (result.window_start, result.window_end) == (start, end)
    assert result.observed_days == 14
    assert result.horizon_end == as_of + timedelta(days=HORIZON_DAYS - 1)


def test_input_order_does_not_change_the_result() -> None:
    history = _history(list(range(14)))
    shuffled = history[:]
    random.Random(1405).shuffle(shuffled)
    assert calculate_stockout_risk(_position(), shuffled, AS_OF) == (
        calculate_stockout_risk(_position(), history, AS_OF)
    )


# --- history completeness ---------------------------------------------------


def test_missing_day_is_insufficient_history_not_zero() -> None:
    history = _history([10] * 14)
    del history[3]
    result = calculate_stockout_risk(_position(45, 5), history, AS_OF)
    assert result.status is StockoutStatus.INSUFFICIENT_HISTORY
    assert result.missing_dates == (date(2026, 3, 4),)
    assert result.observed_days == 13
    assert result.available_units == 40
    assert result.total_sales_units is None
    assert result.daily_velocity is None
    assert result.projected_demand_units is None
    assert result.risk_units is None


def test_explicit_zero_day_differs_from_missing_day() -> None:
    zero = _history([10] * 13 + [0])
    missing = zero[:-1]
    assert calculate_stockout_risk(_position(), zero, AS_OF).status is (
        StockoutStatus.AT_RISK
    )
    assert calculate_stockout_risk(_position(), missing, AS_OF).status is (
        StockoutStatus.INSUFFICIENT_HISTORY
    )


def test_no_history_lists_every_missing_date_in_order() -> None:
    result = calculate_stockout_risk(_position(), [], AS_OF)
    assert result.status is StockoutStatus.INSUFFICIENT_HISTORY
    assert result.missing_dates == tuple(_window())
    assert result.observed_days == 0


@pytest.mark.parametrize(
    "outside",
    [AS_OF, AS_OF + timedelta(days=1), AS_OF - timedelta(days=15), date(2000, 1, 1)],
    ids=["current-day", "future", "day-before-window", "old"],
)
def test_out_of_window_rows_are_excluded(outside: date) -> None:
    extra = DailySales(
        location_id=LOCATION, sku_id=SKU, business_date=outside, units=999
    )
    base = calculate_stockout_risk(_position(), _history([10] * 14), AS_OF)
    with_extra = calculate_stockout_risk(
        _position(), [*_history([10] * 14), extra], AS_OF
    )
    assert with_extra == base


def test_out_of_window_rows_do_not_fill_missing_days() -> None:
    history = _history([10] * 14)[1:]
    extra = DailySales(location_id=LOCATION, sku_id=SKU, business_date=AS_OF, units=10)
    result = calculate_stockout_risk(_position(), [*history, extra], AS_OF)
    assert result.status is StockoutStatus.INSUFFICIENT_HISTORY
    assert result.missing_dates == (date(2026, 3, 1),)


# --- invalid input (errors, not outcomes) -----------------------------------


def test_duplicate_day_in_window_is_rejected() -> None:
    history = _history([10] * 14)
    with pytest.raises(DomainValueError):
        calculate_stockout_risk(_position(), [*history, history[0]], AS_OF)


@pytest.mark.parametrize(
    ("location", "sku"), [("store-002", SKU), (LOCATION, "sku-002")]
)
def test_rows_for_another_scope_are_rejected(location: str, sku: str) -> None:
    foreign = DailySales(
        location_id=location, sku_id=sku, business_date=date(2000, 1, 1), units=1
    )
    with pytest.raises(DomainValueError):
        calculate_stockout_risk(_position(), [*_history([10] * 14), foreign], AS_OF)


@pytest.mark.parametrize(
    "as_of",
    [datetime(2026, 3, 15, tzinfo=UTC), "2026-03-15", None, date.min, date.max],
    ids=["datetime", "string", "none", "date-min", "date-max"],
)
def test_invalid_as_of_business_date_is_rejected(as_of: object) -> None:
    with pytest.raises(DomainValueError):
        calculate_stockout_risk(_position(), [], as_of)  # type: ignore[arg-type]


def test_non_sales_rows_are_rejected() -> None:
    with pytest.raises(DomainValueError):
        calculate_stockout_risk(_position(), [object()], AS_OF)  # type: ignore[list-item]


def test_non_position_snapshot_is_rejected() -> None:
    with pytest.raises(DomainValueError):
        calculate_stockout_risk(object(), [], AS_OF)  # type: ignore[arg-type]


# --- mathematical invariants ------------------------------------------------

TOTALS = [0, 1, 7, 13, 14, 15, 27, 140, 999, 10**18 + 3]
STOCK = [(0, 0), (3, 1), (40, 0), (70, 0), (10**18, 5)]


@pytest.mark.parametrize("total", TOTALS)
@pytest.mark.parametrize(("on_hand", "reserved"), STOCK)
def test_risk_and_demand_invariants(total: int, on_hand: int, reserved: int) -> None:
    result = calculate_stockout_risk(
        _position(on_hand, reserved), _history(_even(total)), AS_OF
    )
    demand, risk = result.projected_demand_units, result.risk_units
    assert isinstance(demand, int) and not isinstance(demand, bool)
    assert isinstance(risk, int) and not isinstance(risk, bool)
    assert demand >= 0 and risk >= 0
    assert demand * WINDOW_DAYS >= total * HORIZON_DAYS  # ceiling covers exact demand
    assert (demand - 1) * WINDOW_DAYS < total * HORIZON_DAYS or demand == 0
    assert risk == max(demand - (on_hand - reserved), 0)
    assert (result.status is StockoutStatus.AT_RISK) == (risk > 0)


@pytest.mark.parametrize(("on_hand", "reserved"), STOCK)
def test_risk_is_nondecreasing_in_demand(on_hand: int, reserved: int) -> None:
    risks = [
        calculate_stockout_risk(
            _position(on_hand, reserved), _history(_even(total)), AS_OF
        ).risk_units
        for total in sorted(TOTALS)
    ]
    assert risks == sorted(risks)  # type: ignore[type-var]


@pytest.mark.parametrize("total", TOTALS)
def test_risk_is_nonincreasing_in_available_inventory(total: int) -> None:
    risks = [
        calculate_stockout_risk(
            _position(on_hand, 0), _history(_even(total)), AS_OF
        ).risk_units
        for on_hand in [0, 1, 5, 40, 70, 71, 10**19]
    ]
    assert risks == sorted(risks, reverse=True)  # type: ignore[type-var]


def test_replay_is_deterministic() -> None:
    history = _history(list(range(14)))
    results = {calculate_stockout_risk(_position(), history, AS_OF) for _ in range(5)}
    assert len(results) == 1


def test_result_is_immutable() -> None:
    result = calculate_stockout_risk(_position(), _history([10] * 14), AS_OF)
    with pytest.raises(AttributeError):
        result.risk_units = 0  # type: ignore[misc]
