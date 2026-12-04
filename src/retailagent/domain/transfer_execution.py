"""Execution request, receipt and payload identity for the simulated ERP.

Pure standard library. The proposal inside a request is untrusted derived
data: ``validate_request`` checks its structure, arithmetic and storage bounds
before anything touches the database, and ``payload_digest`` gives a
deterministic identity of the exact requested payload for idempotency.

The digest is a project-local, versioned encoding (sorted-key JSON, UTF-8,
integers as JSON integers, ISO dates, UTC timestamps with ``Z``, lines in
proposal order). It is not RFC 8785 canonicalization and not an approval hash.
"""

import hashlib
import json
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta

from retailagent.domain.inventory import DomainValueError, require_identifier
from retailagent.domain.transfer_planner import (
    PlanningOutcome,
    TransferLine,
    TransferProposal,
)

OPERATION = "simulated_transfer"
PAYLOAD_VERSION = 1
# PostgreSQL BIGINT upper bound; every stored quantity, cost and version must fit.
STORAGE_MAX = 2**63 - 1
MAX_ID_LENGTH = 64
MAX_ACTION_KEY_LENGTH = 128
MAX_ISSUER_LENGTH = 512
MAX_SUBJECT_LENGTH = 256
ACTIONABLE = frozenset(
    {PlanningOutcome.FULL_ALLOCATION, PlanningOutcome.PARTIAL_ALLOCATION}
)


class TransferExecutionError(Exception):
    """Base class. Messages never contain payload values or other actors' data."""


class InvalidExecutionRequestError(TransferExecutionError, DomainValueError):
    """The request or proposal is malformed, inconsistent or out of storage bounds."""


class ExecutionScopeError(TransferExecutionError):
    """A location in the request is outside the trusted scope."""


class StaleProposalError(TransferExecutionError):
    """The proposal no longer equals the authoritative plan or exceeds the
    residual need; a new proposal is required. Nothing was changed."""


class IdempotencyConflictError(TransferExecutionError):
    """The action key was already used by this actor for a different payload."""


class StorageBoundError(TransferExecutionError):
    """A computed value would not fit the storage bounds. Nothing was changed."""


class ExecutionRetryExhaustedError(TransferExecutionError):
    """Serialization conflicts persisted after the bounded retries. Nothing was
    committed by this call."""


class ExecutionTimeoutError(TransferExecutionError):
    """A lock or statement timeout aborted the attempt. Nothing was committed."""


class ExecutionOutcomeUnknownError(TransferExecutionError):
    """The commit result is unknown (e.g. the connection failed during COMMIT).
    Look the receipt up by action key before deciding to retry."""


@dataclass(frozen=True, slots=True)
class ExecutionRequest:
    """Trusted server-side request. Actor and scope come from the server, never
    from a token claim, header or model output."""

    actor_issuer: str
    actor_subject: str
    action_key: str
    authorized_location_ids: frozenset[str]
    proposal: TransferProposal
    observed_at: datetime


@dataclass(frozen=True, slots=True)
class ReceiptLine:
    donor_location_id: str
    donor_snapshot_version: int
    quantity: int
    unit_cost_minor: int
    line_cost_minor: int
    lead_days: int


@dataclass(frozen=True, slots=True)
class TransferReceipt:
    """Committed, immutable record. Lines are units in transit to the receiver."""

    receipt_id: int
    actor_issuer: str
    actor_subject: str
    operation: str
    action_key: str
    payload_version: int
    payload_digest: str
    receiver_location_id: str
    sku_id: str
    as_of_business_date: date
    policy_id: str
    policy_version: int
    receiver_snapshot_version: int
    currency: str
    total_units: int
    total_cost_minor: int
    # Trusted request observation time (ExecutionRequest.observed_at) recorded
    # with the commit; not the measured database commit instant.
    committed_at: datetime
    status: str
    lines: tuple[ReceiptLine, ...]


def _bounded_text(name: str, value: object, limit: int) -> str:
    try:
        text = require_identifier(name, value)
    except DomainValueError as exc:
        raise InvalidExecutionRequestError(str(exc)) from None
    if len(text) > limit:
        raise InvalidExecutionRequestError(f"{name} is longer than {limit} characters")
    return text


def _stored_int(name: str, value: object, *, minimum: int = 0) -> int:
    if type(value) is not int or not minimum <= value <= STORAGE_MAX:
        raise InvalidExecutionRequestError(f"{name} is outside the storage bounds")
    return value


def _utc(name: str, value: object) -> datetime:
    if not isinstance(value, datetime) or value.utcoffset() != timedelta(0):
        raise InvalidExecutionRequestError(f"{name} must be a UTC-aware datetime")
    return value


def _validate_line(line: object, receiver: str) -> TransferLine:
    if not isinstance(line, TransferLine):
        raise InvalidExecutionRequestError("lines must be TransferLine values")
    donor = _bounded_text("donor_location_id", line.donor_location_id, MAX_ID_LENGTH)
    if donor == receiver:
        raise InvalidExecutionRequestError(
            "a line cannot transfer to the receiver itself"
        )
    _stored_int("donor_snapshot_version", line.donor_snapshot_version)
    _utc("donor_snapshot_observed_at", line.donor_snapshot_observed_at)
    quantity = _stored_int("quantity", line.quantity, minimum=1)
    unit_cost = _stored_int("unit_cost_minor", line.unit_cost_minor)
    if _stored_int("line_cost_minor", line.line_cost_minor) != quantity * unit_cost:
        raise InvalidExecutionRequestError(
            "line cost does not equal quantity times unit cost"
        )
    _stored_int("lead_days", line.lead_days)
    capacity = _stored_int("route_capacity_units", line.route_capacity_units)
    transferable = _stored_int(
        "donor_transferable_units", line.donor_transferable_units
    )
    _stored_int("donor_floor_units", line.donor_floor_units)
    if quantity > capacity or quantity > transferable:
        raise InvalidExecutionRequestError(
            "line exceeds route capacity or donor surplus"
        )
    return line


def validate_request(request: object) -> ExecutionRequest:
    """Structural, arithmetic and bound checks only; no authority is implied."""
    if not isinstance(request, ExecutionRequest):
        raise InvalidExecutionRequestError("request must be an ExecutionRequest")
    _bounded_text("actor_issuer", request.actor_issuer, MAX_ISSUER_LENGTH)
    _bounded_text("actor_subject", request.actor_subject, MAX_SUBJECT_LENGTH)
    _bounded_text("action_key", request.action_key, MAX_ACTION_KEY_LENGTH)
    scope = request.authorized_location_ids
    if not isinstance(scope, frozenset) or not all(isinstance(i, str) for i in scope):
        raise InvalidExecutionRequestError(
            "authorized_location_ids must be a frozenset of str"
        )
    _utc("observed_at", request.observed_at)
    proposal = request.proposal
    if not isinstance(proposal, TransferProposal):
        raise InvalidExecutionRequestError("proposal must be a TransferProposal")
    receiver = _bounded_text(
        "receiver_location_id", proposal.receiver_location_id, MAX_ID_LENGTH
    )
    _bounded_text("sku_id", proposal.sku_id, MAX_ID_LENGTH)
    _bounded_text("policy_id", proposal.policy_id, MAX_ID_LENGTH)
    if type(proposal.as_of_business_date) is not date:
        raise InvalidExecutionRequestError("as_of_business_date must be a date")
    _stored_int("policy_version", proposal.policy_version)
    _stored_int("receiver_snapshot_version", proposal.receiver_snapshot_version)
    _utc("receiver_snapshot_observed_at", proposal.receiver_snapshot_observed_at)
    currency = proposal.currency
    if not (
        isinstance(currency, str)
        and len(currency) == 3
        and currency.isascii()
        and currency.isalpha()
        and currency.isupper()
    ):
        raise InvalidExecutionRequestError(
            "currency must be three uppercase ASCII letters"
        )
    if proposal.outcome not in ACTIONABLE:
        raise InvalidExecutionRequestError("proposal outcome is not actionable")
    lines = proposal.lines
    if not isinstance(lines, tuple) or not lines:
        raise InvalidExecutionRequestError("an actionable proposal needs lines")
    checked = [_validate_line(line, receiver) for line in lines]
    donors = [line.donor_location_id for line in checked]
    if len(set(donors)) != len(donors):
        raise InvalidExecutionRequestError("duplicate donor lines")
    keys = [(line.unit_cost_minor, line.donor_location_id) for line in checked]
    if keys != sorted(keys):
        raise InvalidExecutionRequestError("lines are not in canonical order")
    total = sum(line.quantity for line in checked)
    cost = sum(line.line_cost_minor for line in checked)
    risk = _stored_int("initial_risk_units", proposal.initial_risk_units, minimum=1)
    if _stored_int("total_units", proposal.total_units, minimum=1) != total:
        raise InvalidExecutionRequestError("total units do not equal the sum of lines")
    if _stored_int("total_cost_minor", proposal.total_cost_minor) != cost:
        raise InvalidExecutionRequestError("total cost does not equal the sum of lines")
    remaining = _stored_int("remaining_risk_units", proposal.remaining_risk_units)
    if total > risk or remaining != risk - total:
        raise InvalidExecutionRequestError("remaining risk is inconsistent")
    expected = (
        PlanningOutcome.FULL_ALLOCATION
        if remaining == 0
        else PlanningOutcome.PARTIAL_ALLOCATION
    )
    if proposal.outcome is not expected:
        raise InvalidExecutionRequestError(
            "outcome is inconsistent with the quantities"
        )
    for line in checked:
        if line.donor_snapshot_observed_at > request.observed_at:
            raise InvalidExecutionRequestError("observed_at precedes a snapshot time")
    if proposal.receiver_snapshot_observed_at > request.observed_at:
        raise InvalidExecutionRequestError("observed_at precedes a snapshot time")
    return request


def _timestamp(value: datetime) -> str:
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def payload_digest(proposal: TransferProposal) -> str:
    """SHA-256 hex of the versioned canonical payload. Call after validation."""
    payload = {
        "payload_version": PAYLOAD_VERSION,
        "operation": OPERATION,
        "receiver_location_id": proposal.receiver_location_id,
        "sku_id": proposal.sku_id,
        "as_of_business_date": proposal.as_of_business_date.isoformat(),
        "policy_id": proposal.policy_id,
        "policy_version": proposal.policy_version,
        "currency": proposal.currency,
        "receiver_snapshot_version": proposal.receiver_snapshot_version,
        "receiver_snapshot_observed_at": _timestamp(
            proposal.receiver_snapshot_observed_at
        ),
        "outcome": proposal.outcome.value,
        "initial_risk_units": proposal.initial_risk_units,
        "total_units": proposal.total_units,
        "remaining_risk_units": proposal.remaining_risk_units,
        "total_cost_minor": proposal.total_cost_minor,
        "lines": [
            {
                "donor_location_id": line.donor_location_id,
                "donor_snapshot_version": line.donor_snapshot_version,
                "donor_snapshot_observed_at": _timestamp(
                    line.donor_snapshot_observed_at
                ),
                "quantity": line.quantity,
                "unit_cost_minor": line.unit_cost_minor,
                "line_cost_minor": line.line_cost_minor,
                "lead_days": line.lead_days,
                "route_capacity_units": line.route_capacity_units,
                "donor_floor_units": line.donor_floor_units,
                "donor_transferable_units": line.donor_transferable_units,
            }
            for line in proposal.lines
        ],
    }
    encoded = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()
