"""Versioned input and output schemas for the M3-02 tools (version 1).

Every model fits the M3-01 closed schema subset: strict, ``extra="forbid"``,
frozen, no defaults, flat scalar inputs. Identifiers are opaque ASCII
strings; dates are ``YYYY-MM-DD`` and instants are UTC ``...Z`` strings.
Quantities and money are exact ``int``; a velocity is an exact reduced
fraction (numerator and denominator), never a float.

The M3-01 subset accepts constraints only directly on a field, not inside
``list[...]`` or ``T | None``; the bounds of those fields (missing dates,
nullable counts) are enforced by the tool's result check instead.
"""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

_CONFIG = ConfigDict(strict=True, extra="forbid", frozen=True)

Identifier = Annotated[
    str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,63}$", max_length=64)
]
BusinessDate = Annotated[
    str, Field(pattern=r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$", min_length=10, max_length=10)
]
UtcInstant = Annotated[
    str,
    Field(
        pattern=r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(\.[0-9]{1,6})?Z$",
        max_length=32,
    ),
]
Count = Annotated[int, Field(ge=0, le=2**63 - 1)]


class GetPositionsInput(BaseModel):
    """``inventory.get_positions`` v1: one exact location/SKU."""

    model_config = _CONFIG
    location_id: Identifier
    sku_id: Identifier


class PositionOutput(BaseModel):
    model_config = _CONFIG
    location_id: Identifier
    sku_id: Identifier
    on_hand: Count
    reserved: Count
    available: Count
    version: Count
    observed_at: UtcInstant


class GetVelocityInput(BaseModel):
    """``sales.get_velocity`` v1: one exact location/SKU and as-of date."""

    model_config = _CONFIG
    location_id: Identifier
    sku_id: Identifier
    as_of_business_date: BusinessDate


class VelocityOutput(BaseModel):
    model_config = _CONFIG
    location_id: Identifier
    sku_id: Identifier
    as_of_business_date: BusinessDate
    window_start: BusinessDate
    window_end: BusinessDate
    window_days: Annotated[int, Field(ge=14, le=14)]
    status: Literal["complete", "insufficient_history"]
    observed_days: Annotated[int, Field(ge=0, le=14)]
    missing_dates: Annotated[list[str], Field(max_length=14)]
    total_units: int | None
    velocity_numerator: int | None
    velocity_denominator: int | None


class SimulateTransferInput(BaseModel):
    """``inventory.simulate_transfer`` v1: receiver, SKU and as-of date. The
    donor scope comes from the trusted server grant, never from arguments."""

    model_config = _CONFIG
    receiver_location_id: Identifier
    sku_id: Identifier
    as_of_business_date: BusinessDate


class TransferLineOutput(BaseModel):
    model_config = _CONFIG
    donor_location_id: Identifier
    donor_snapshot_version: Count
    donor_snapshot_observed_at: UtcInstant
    quantity: Annotated[int, Field(ge=1, le=2**63 - 1)]
    unit_cost_minor: Count
    line_cost_minor: Count
    lead_days: Count
    route_capacity_units: Count
    donor_floor_units: Count
    donor_transferable_units: Count


class SimulationOutput(BaseModel):
    model_config = _CONFIG
    receiver_location_id: Identifier
    sku_id: Identifier
    as_of_business_date: BusinessDate
    policy_id: Identifier
    policy_version: Count
    currency: Annotated[str, Field(pattern=r"^[A-Z]{3}$")]
    receiver_snapshot_version: Count
    receiver_snapshot_observed_at: UtcInstant
    outcome: Literal[
        "full_allocation",
        "partial_allocation",
        "no_feasible_allocation",
        "no_need",
        "insufficient_history",
    ]
    initial_risk_units: int | None
    lines: Annotated[list[TransferLineOutput], Field(max_length=32)]
    total_units: Count
    remaining_risk_units: int | None
    total_cost_minor: Count
