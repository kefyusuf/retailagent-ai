import dataclasses
from datetime import UTC, date, datetime, timedelta, timezone

import pytest

from retailagent.domain.inventory import (
    DailySales,
    DomainValueError,
    InventoryPosition,
)

OBSERVED = datetime(2026, 3, 1, 8, 30, tzinfo=UTC)


def _position(**overrides: object) -> InventoryPosition:
    values: dict[str, object] = {
        "location_id": "store-001",
        "sku_id": "sku-001",
        "on_hand": 45,
        "reserved": 5,
        "version": 1,
        "observed_at": OBSERVED,
    }
    values.update(overrides)
    return InventoryPosition(**values)  # type: ignore[arg-type]


def _sales(**overrides: object) -> DailySales:
    values: dict[str, object] = {
        "location_id": "store-001",
        "sku_id": "sku-001",
        "business_date": date(2026, 2, 28),
        "units": 3,
    }
    values.update(overrides)
    return DailySales(**values)  # type: ignore[arg-type]


def test_valid_position_keeps_values_unchanged() -> None:
    position = _position()
    assert (position.location_id, position.sku_id) == ("store-001", "sku-001")
    assert (position.on_hand, position.reserved, position.version) == (45, 5, 1)
    assert position.observed_at == OBSERVED
    assert position.available == 40


@pytest.mark.parametrize(("on_hand", "reserved"), [(0, 0), (5, 5), (10**30, 0)])
def test_quantity_boundaries_are_accepted(on_hand: int, reserved: int) -> None:
    assert _position(on_hand=on_hand, reserved=reserved).available == on_hand - reserved


def test_version_zero_is_the_first_valid_version() -> None:
    assert _position(version=0).version == 0


@pytest.mark.parametrize("field", ["on_hand", "reserved", "version"])
@pytest.mark.parametrize("value", [-1, True, False, 1.0, 2.5, "3", None])
def test_position_quantities_must_be_nonnegative_int(field: str, value: object) -> None:
    with pytest.raises(DomainValueError):
        _position(**{field: value})


def test_reserved_above_on_hand_is_rejected() -> None:
    with pytest.raises(DomainValueError):
        _position(on_hand=4, reserved=5)


@pytest.mark.parametrize("field", ["location_id", "sku_id"])
@pytest.mark.parametrize(
    "value", ["", " ", " store-001", "store-001 ", "a\tb", "a\nb", "a\x00b", 1, None]
)
def test_identifiers_must_be_nonempty_opaque_strings(field: str, value: object) -> None:
    with pytest.raises(DomainValueError):
        _position(**{field: value})
    with pytest.raises(DomainValueError):
        _sales(**{field: value})


def test_identifiers_are_case_sensitive_and_not_normalized() -> None:
    assert _position(sku_id="SKU-001").sku_id == "SKU-001"
    assert _position(sku_id="SKU-001") != _position(sku_id="sku-001")


@pytest.mark.parametrize(
    "value",
    [
        datetime(2026, 3, 1, 8, 30),
        datetime(2026, 3, 1, 11, 30, tzinfo=timezone(timedelta(hours=3))),
        date(2026, 3, 1),
        "2026-03-01T08:30:00Z",
    ],
    ids=["naive", "non-utc-offset", "date", "string"],
)
def test_observed_at_must_be_utc_aware_datetime(value: object) -> None:
    with pytest.raises(DomainValueError):
        _position(observed_at=value)


def test_observed_at_accepts_any_zero_offset_timezone() -> None:
    zero = datetime(2026, 3, 1, 8, 30, tzinfo=timezone(timedelta(0)))
    assert _position(observed_at=zero).observed_at == OBSERVED


@pytest.mark.parametrize("value", [-1, True, 1.0, "1", None])
def test_daily_units_must_be_nonnegative_int(value: object) -> None:
    with pytest.raises(DomainValueError):
        _sales(units=value)


def test_explicit_zero_sales_day_is_valid() -> None:
    assert _sales(units=0).units == 0


@pytest.mark.parametrize(
    "value",
    [datetime(2026, 2, 28, tzinfo=UTC), "2026-02-28", None],
    ids=["datetime", "string", "none"],
)
def test_business_date_must_be_a_plain_date(value: object) -> None:
    with pytest.raises(DomainValueError):
        _sales(business_date=value)


def test_value_objects_are_immutable_and_slotted() -> None:
    position, sales = _position(), _sales()
    with pytest.raises(dataclasses.FrozenInstanceError):
        position.on_hand = 1  # type: ignore[misc]
    with pytest.raises(dataclasses.FrozenInstanceError):
        sales.units = 1  # type: ignore[misc]
    assert not hasattr(position, "__dict__")
    assert not hasattr(sales, "__dict__")


def test_domain_error_is_a_value_error() -> None:
    assert issubclass(DomainValueError, ValueError)
