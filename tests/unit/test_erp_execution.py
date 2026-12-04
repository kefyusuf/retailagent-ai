import dataclasses
from datetime import UTC, date, datetime, timedelta, timezone

import pytest

from retailagent.domain.transfer_execution import (
    STORAGE_MAX,
    ExecutionRequest,
    InvalidExecutionRequestError,
    payload_digest,
    validate_request,
)
from retailagent.domain.transfer_planner import (
    PlanningOutcome,
    TransferLine,
    TransferProposal,
)

T0 = datetime(2026, 3, 15, 6, 0, tzinfo=UTC)
LATER = T0 + timedelta(hours=1)


def _line(
    donor: str = "store-a", quantity: int = 20, cost: int = 100, **kw: object
) -> TransferLine:
    values: dict[str, object] = {
        "donor_location_id": donor,
        "donor_snapshot_version": 11,
        "donor_snapshot_observed_at": T0,
        "quantity": quantity,
        "unit_cost_minor": cost,
        "line_cost_minor": quantity * cost,
        "lead_days": 2,
        "route_capacity_units": 1000,
        "donor_floor_units": 80,
        "donor_transferable_units": max(quantity, 20),
    }
    values.update(kw)
    return TransferLine(**values)  # type: ignore[arg-type]


def _proposal(**kw: object) -> TransferProposal:
    lines = (
        _line("store-a", 20, 100),
        _line("store-b", 10, 150, donor_snapshot_version=12),
    )
    values: dict[str, object] = {
        "receiver_location_id": "store-r",
        "sku_id": "sku-001",
        "as_of_business_date": date(2026, 3, 15),
        "policy_id": "synthetic-transfer",
        "policy_version": 3,
        "currency": "TRY",
        "receiver_snapshot_version": 1,
        "receiver_snapshot_observed_at": T0,
        "outcome": PlanningOutcome.FULL_ALLOCATION,
        "initial_risk_units": 30,
        "lines": lines,
        "total_units": 30,
        "remaining_risk_units": 0,
        "total_cost_minor": 3500,
    }
    values.update(kw)
    return TransferProposal(**values)  # type: ignore[arg-type]


def _request(**kw: object) -> ExecutionRequest:
    values: dict[str, object] = {
        "actor_issuer": "https://issuer.test.invalid/",
        "actor_subject": "planner-service",
        "action_key": "transfer-0001",
        "authorized_location_ids": frozenset({"store-r", "store-a", "store-b"}),
        "proposal": _proposal(),
        "observed_at": LATER,
    }
    values.update(kw)
    return ExecutionRequest(**values)  # type: ignore[arg-type]


def test_valid_request_passes() -> None:
    request = _request()
    assert validate_request(request) is request


def test_partial_proposal_is_actionable() -> None:
    proposal = _proposal(
        lines=(_line("store-a", 20, 100),),
        total_units=20,
        total_cost_minor=2000,
        remaining_risk_units=10,
        outcome=PlanningOutcome.PARTIAL_ALLOCATION,
    )
    validate_request(_request(proposal=proposal))


@pytest.mark.parametrize(
    "overrides",
    [
        {"outcome": PlanningOutcome.NO_NEED},
        {"outcome": PlanningOutcome.INSUFFICIENT_HISTORY},
        {"outcome": PlanningOutcome.NO_FEASIBLE_ALLOCATION},
        {"lines": ()},
        {"lines": [_line()]},
        {"total_units": 31},
        {"total_cost_minor": 3499},
        {"remaining_risk_units": 1},
        {"initial_risk_units": 29},
        {"initial_risk_units": None},
        {"outcome": PlanningOutcome.PARTIAL_ALLOCATION},
        {"currency": "T1Y"},
        {"currency": "try"},
        {"receiver_location_id": "x" * 65},
        {"sku_id": " sku"},
        {"policy_version": -1},
        {"policy_version": True},
        {"receiver_snapshot_version": STORAGE_MAX + 1},
        {"receiver_snapshot_observed_at": datetime(2026, 3, 15, 6)},
        {"receiver_snapshot_observed_at": LATER + timedelta(seconds=1)},
        {"as_of_business_date": datetime(2026, 3, 15, tzinfo=UTC)},
    ],
    ids=lambda o: next(iter(o)),
)
def test_malformed_or_inconsistent_proposals_are_rejected(
    overrides: dict[str, object],
) -> None:
    with pytest.raises(InvalidExecutionRequestError):
        validate_request(_request(proposal=_proposal(**overrides)))


@pytest.mark.parametrize(
    "lines",
    [
        (_line("store-a", 20, 100), _line("store-a", 10, 150)),  # duplicate donor
        (_line("store-b", 10, 150), _line("store-a", 20, 100)),  # not canonical order
        (_line("store-r", 20, 100), _line("store-b", 10, 150)),  # receiver as donor
        (_line("store-a", 20, 100, line_cost_minor=1999), _line("store-b", 10, 150)),
        (_line("store-a", 20, 100, route_capacity_units=19), _line("store-b", 10, 150)),
        (
            _line("store-a", 20, 100, donor_transferable_units=19),
            _line("store-b", 10, 150),
        ),
        (_line("store-a", 20, 100, lead_days=-1), _line("store-b", 10, 150)),
        (
            _line("store-a", 20, 100, donor_snapshot_observed_at=datetime(2026, 3, 15)),
            _line("store-b", 10, 150),
        ),
    ],
    ids=["dup", "order", "self", "line-cost", "capacity", "surplus", "lead", "naive"],
)
def test_bad_lines_are_rejected(lines: tuple[TransferLine, ...]) -> None:
    with pytest.raises(InvalidExecutionRequestError):
        validate_request(_request(proposal=_proposal(lines=lines)))


@pytest.mark.parametrize("quantity", [0, -1])
def test_non_positive_line_quantity_is_rejected(quantity: int) -> None:
    line = _line("store-a", quantity, 100, line_cost_minor=quantity * 100)
    proposal = _proposal(
        lines=(line,),
        total_units=quantity,
        total_cost_minor=quantity * 100,
        remaining_risk_units=30 - quantity,
        outcome=PlanningOutcome.PARTIAL_ALLOCATION,
    )
    with pytest.raises(InvalidExecutionRequestError):
        validate_request(_request(proposal=proposal))


def test_values_beyond_bigint_are_rejected_before_storage() -> None:
    q = 2**62
    line = _line(
        "store-a",
        q,
        2,
        line_cost_minor=q * 2,
        route_capacity_units=q,
        donor_transferable_units=q,
    )
    proposal = _proposal(
        lines=(line,),
        initial_risk_units=q,
        total_units=q,
        total_cost_minor=q * 2,
        remaining_risk_units=0,
    )
    with pytest.raises(InvalidExecutionRequestError):
        validate_request(_request(proposal=proposal))


@pytest.mark.parametrize(
    "overrides",
    [
        {"actor_issuer": ""},
        {"actor_subject": "x" * 257},
        {"action_key": ""},
        {"action_key": "k" * 129},
        {"action_key": " key"},
        {"authorized_location_ids": {"store-r"}},
        {"observed_at": datetime(2026, 3, 15, 7)},
        {"observed_at": LATER.astimezone(timezone(timedelta(hours=3)))},
        {"observed_at": T0 - timedelta(seconds=1)},
        {"proposal": object()},
    ],
    ids=lambda o: next(iter(o)),
)
def test_invalid_request_envelope_is_rejected(overrides: dict[str, object]) -> None:
    with pytest.raises(InvalidExecutionRequestError):
        validate_request(_request(**overrides))


def test_non_request_is_rejected() -> None:
    with pytest.raises(InvalidExecutionRequestError):
        validate_request(object())


# --- payload digest ----------------------------------------------------------


def test_digest_is_stable_sha256_hex() -> None:
    first = payload_digest(_proposal())
    assert first == payload_digest(_proposal())
    assert len(first) == 64 and all(c in "0123456789abcdef" for c in first)


def test_digest_known_value_is_pinned() -> None:
    # Guards accidental encoding changes; a change requires a new PAYLOAD_VERSION.
    assert payload_digest(_proposal()) == PINNED_DIGEST


@pytest.mark.parametrize(
    "overrides",
    [
        {"receiver_snapshot_version": 2},
        {"policy_version": 4},
        {"as_of_business_date": date(2026, 3, 16)},
        {"receiver_snapshot_observed_at": T0 + timedelta(microseconds=1)},
        {
            "lines": (
                _line("store-a", 20, 100),
                _line("store-b", 10, 150, donor_snapshot_version=13),
            )
        },
    ],
    ids=lambda o: next(iter(o)),
)
def test_any_payload_change_changes_the_digest(overrides: dict[str, object]) -> None:
    assert payload_digest(_proposal(**overrides)) != payload_digest(_proposal())


def test_equivalent_utc_instants_give_the_same_digest() -> None:
    zero = timezone(timedelta(0))
    same = _proposal(receiver_snapshot_observed_at=T0.astimezone(zero))
    assert payload_digest(same) == payload_digest(_proposal())


def test_request_and_receipt_types_are_frozen() -> None:
    with pytest.raises(dataclasses.FrozenInstanceError):
        _request().action_key = "x"  # type: ignore[misc]


PINNED_DIGEST = "9b482f8dc3a6811eb896178e3297d0d6565eb9b8891f517c16e8eb24260332e5"
