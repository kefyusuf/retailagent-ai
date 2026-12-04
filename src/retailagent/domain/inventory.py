"""Inventory and sales value objects for one location/SKU scope.

Conventions (project decisions, not external standards):

- Identifiers are opaque, case-sensitive strings supplied by the caller. They
  must be non-empty, printable and free of surrounding whitespace; they are
  never generated, trimmed or case-folded here.
- Quantities are ``int`` (``bool`` and ``float`` are rejected) and never
  negative. ``reserved <= on_hand`` always holds.
- ``version`` is a non-negative ``int``; ``0`` is the first version.
- ``observed_at`` must be timezone-aware with a zero UTC offset. Other offsets
  are rejected rather than converted, so the stored instant is unambiguous.
- ``business_date`` is a plain ``date`` in the location's business calendar,
  established by the trusted caller.
"""

from dataclasses import dataclass
from datetime import date, datetime, timedelta


class DomainValueError(ValueError):
    """A domain value or calculation input violates an invariant."""


def require_identifier(name: str, value: object) -> str:
    if (
        not isinstance(value, str)
        or not value
        or value != value.strip()
        or not value.isprintable()
    ):
        raise DomainValueError(
            f"{name} must be a non-empty printable string without surrounding whitespace"
        )
    return value


def require_count(name: str, value: object) -> int:
    if type(value) is not int or value < 0:
        raise DomainValueError(f"{name} must be a non-negative int")
    return value


def require_business_date(name: str, value: object) -> date:
    if type(value) is not date:
        raise DomainValueError(f"{name} must be a date (not a datetime)")
    return value


@dataclass(frozen=True, slots=True)
class InventoryPosition:
    """Point-in-time stock of one SKU at one location."""

    location_id: str
    sku_id: str
    on_hand: int
    reserved: int
    version: int
    observed_at: datetime

    def __post_init__(self) -> None:
        require_identifier("location_id", self.location_id)
        require_identifier("sku_id", self.sku_id)
        require_count("on_hand", self.on_hand)
        require_count("reserved", self.reserved)
        require_count("version", self.version)
        if self.reserved > self.on_hand:
            raise DomainValueError("reserved must not exceed on_hand")
        observed = self.observed_at
        if not isinstance(observed, datetime) or observed.utcoffset() != timedelta(0):
            raise DomainValueError("observed_at must be a UTC-aware datetime")

    @property
    def available(self) -> int:
        """Units not reserved; never negative because ``reserved <= on_hand``."""
        return self.on_hand - self.reserved


@dataclass(frozen=True, slots=True)
class DailySales:
    """Units sold on one completed business date for one SKU at one location.

    A row with ``units == 0`` is an observed zero-sales day. A date without a
    row is unknown, never zero.
    """

    location_id: str
    sku_id: str
    business_date: date
    units: int

    def __post_init__(self) -> None:
        require_identifier("location_id", self.location_id)
        require_identifier("sku_id", self.sku_id)
        require_business_date("business_date", self.business_date)
        require_count("units", self.units)
