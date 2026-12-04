"""Internal synthetic ERP simulator on PostgreSQL (M2-03).

Not exposed through any API route or tool. Callers pass a trusted, server-owned
actor identity and location scope; nothing here derives authority from tokens,
headers or model output.

Transaction contract
--------------------
- One SERIALIZABLE transaction per attempt on its own connection (SQLAlchemy
  Core, ``AsyncEngine``); no connection or session is shared between attempts
  or concurrent calls. Connection lifetime is context-managed from checkout
  through setup, work, COMMIT and cleanup. Each attempt sets ``lock_timeout``
  and ``statement_timeout``.
- Whole-call budget: ``asyncio.timeout_at`` covers pool checkout, setup, work,
  hooks, COMMIT and retries, and no COMMIT is sent once the budget has run out.
  Expiry before COMMIT is ``ExecutionTimeoutError`` (COMMIT never sent, so
  nothing committed). Expiry while COMMIT is in flight is
  ``ExecutionOutcomeUnknownError``. Cleanup after expiry can add a bounded
  overhead; the return time is not exact under network failure.
- Cancellation by the caller propagates as ``CancelledError``. If it arrives
  while COMMIT is in flight, the outcome is unknown; the caller must reconcile
  with ``get_receipt`` using the same action key. A connection interrupted by
  cancellation or by a failure during COMMIT is invalidated, not returned to
  the pool; cleanup failures are attached to the original error as notes.
- Inside one attempt: idempotency lookup, current policy, locations, inventory,
  sales window, routes and outstanding in-transit units are read; the trusted
  M2-02 plan is recomputed from them and must equal the requested proposal
  exactly; then donor stock, route capacity and the receipt are written in
  donor-ID order and committed together.
- SQLSTATE 40001 (serialization_failure), 40P01 (deadlock_detected) and a
  unique violation of the action-key constraint are retried with a fresh
  transaction, at most ``max_attempts`` times. 55P03 (lock_not_available) and
  57014 (query_canceled, statement timeout) end the call as
  ``ExecutionTimeoutError``. Any other failure during COMMIT is reported as
  ``ExecutionOutcomeUnknownError`` and never retried blindly; use
  ``get_receipt`` to decide.
- An existing receipt for the actor's key is checked against the caller's
  current location scope before replay or digest comparison; outside it the
  call gets the same generic scope denial as an out-of-scope proposal.
- Receipt lines are returned in canonical Python order
  ``(unit_cost_minor, donor_location_id)``, independent of database collation.
- ``committed_at`` is the trusted request observation time
  (``ExecutionRequest.observed_at``), not the measured database commit instant.
- Future writers of these tables must use SERIALIZABLE too; SSI guarantees only
  hold among serializable transactions.
"""

import asyncio
import logging
import math
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from retailagent.domain.inventory import DailySales, InventoryPosition
from retailagent.domain.stockout_risk import WINDOW_DAYS
from retailagent.domain.transfer_execution import (
    OPERATION,
    PAYLOAD_VERSION,
    STORAGE_MAX,
    ExecutionOutcomeUnknownError,
    ExecutionRequest,
    ExecutionRetryExhaustedError,
    ExecutionScopeError,
    ExecutionTimeoutError,
    IdempotencyConflictError,
    InvalidExecutionRequestError,
    ReceiptLine,
    StaleProposalError,
    StorageBoundError,
    TransferReceipt,
    payload_digest,
    validate_request,
)
from retailagent.domain.transfer_planner import (
    LocationSnapshot,
    Route,
    TransferPolicy,
    TransferProposal,
    plan_transfer,
)

Hook = Callable[[str, int, AsyncConnection], Awaitable[None]]

_log = logging.getLogger(__name__)

MAX_ATTEMPTS = 3
DEADLINE_SECONDS = 15.0
LOCK_TIMEOUT = "3s"
STATEMENT_TIMEOUT = "10s"
RETRYABLE_SQLSTATES = frozenset({"40001", "40P01"})
TIMEOUT_SQLSTATES = frozenset({"55P03", "57014"})
UNIQUE_VIOLATION = "23505"
ACTION_KEY_CONSTRAINT = "erp_transfer_receipt_action_key"
IN_TRANSIT = "in_transit"
MAX_ATTEMPTS_LIMIT = 10
MAX_DEADLINE_SECONDS = 300.0
SCOPE_DENIED = "a location in the request is outside the trusted scope"
UNKNOWN_OUTCOME = "commit outcome unknown; look the receipt up by action key"


@dataclass(slots=True)
class _Progress:
    """Whether COMMIT of the current attempt may have reached the server."""

    commit_started: bool = False
    committed: bool = False


def _unknown(cause: BaseException) -> ExecutionOutcomeUnknownError:
    """Unknown-outcome error that keeps the cleanup diagnostics of its cause."""
    error = ExecutionOutcomeUnknownError(UNKNOWN_OUTCOME)
    for source in (cause, cause.__context__):
        for note in getattr(source, "__notes__", ()):
            error.add_note(note)
    error.add_note(f"cause: {type(cause).__name__}")
    return error


def _require_budget(max_attempts: object, deadline_seconds: object) -> None:
    if type(max_attempts) is not int or not 1 <= max_attempts <= MAX_ATTEMPTS_LIMIT:
        raise InvalidExecutionRequestError(
            f"max_attempts must be an int from 1 to {MAX_ATTEMPTS_LIMIT}"
        )
    if (
        type(deadline_seconds) not in (int, float)
        # Range first: exact comparison, no float conversion of huge ints.
        or not 0 < deadline_seconds <= MAX_DEADLINE_SECONDS  # type: ignore[operator]
        or not math.isfinite(deadline_seconds)  # type: ignore[arg-type]
    ):
        raise InvalidExecutionRequestError(
            f"deadline_seconds must be finite, positive and at most {MAX_DEADLINE_SECONDS}"
        )


async def _noop(stage: str, attempt: int, conn: AsyncConnection) -> None:
    return None


def _sqlstate(exc: DBAPIError) -> str | None:
    state = getattr(exc.orig, "sqlstate", None)
    return state if isinstance(state, str) else None


def _is_action_key_race(exc: DBAPIError) -> bool:
    if _sqlstate(exc) != UNIQUE_VIOLATION:
        return False
    diag = getattr(exc.orig, "diag", None)
    return getattr(diag, "constraint_name", None) == ACTION_KEY_CONSTRAINT


async def _discard(conn: AsyncConnection, error: BaseException) -> None:
    """Invalidate a connection whose protocol state is unknown, so the pool
    never reuses it. A cleanup failure is recorded on the original error."""
    try:
        await conn.invalidate()
    except Exception as cleanup:  # noqa: BLE001 - reported, never hidden
        error.add_note(f"connection invalidation failed: {type(cleanup).__name__}")


@asynccontextmanager
async def _serializable(
    engine: AsyncEngine, *, read_only: bool = False
) -> AsyncIterator[AsyncConnection]:
    """SERIALIZABLE transaction on a context-managed connection. Normal exit
    and ordinary errors roll back and return the connection to the pool;
    cancellation invalidates it, because a statement may have been in flight."""
    async with engine.connect() as conn:
        try:
            await conn.execution_options(isolation_level="SERIALIZABLE")
            await conn.begin()
            await conn.execute(text(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'"))
            await conn.execute(
                text(f"SET LOCAL statement_timeout = '{STATEMENT_TIMEOUT}'")
            )
            if read_only:
                await conn.execute(text("SET TRANSACTION READ ONLY"))
            yield conn
        except asyncio.CancelledError as exc:
            await _discard(conn, exc)
            raise
        except BaseException as exc:
            # Release here so a cleanup failure cannot replace the primary error.
            try:
                await conn.close()
            except Exception as cleanup:
                exc.add_note(f"connection cleanup failed: {type(cleanup).__name__}")
                await _discard(conn, exc)
            raise


async def _load_plan(
    conn: AsyncConnection,
    *,
    receiver_location_id: str,
    sku_id: str,
    as_of: date,
    scope: frozenset[str],
) -> TransferProposal:
    """Recompute the trusted M2-02 plan from authoritative rows in scope."""
    ids = sorted(scope)
    policy_row = (
        await conn.execute(
            text(
                "SELECT p.policy_id, p.version, p.minimum_stock_units, p.coverage_days,"
                " p.currency FROM erp_current_policy c JOIN erp_transfer_policy p"
                " ON p.policy_id = c.policy_id AND p.version = c.version"
            )
        )
    ).one_or_none()
    if policy_row is None:
        raise StaleProposalError("no current transfer policy")
    pairs = await conn.execute(
        text(
            "SELECT donor_region, receiver_region FROM erp_policy_region_pair"
            " WHERE policy_id = :p AND version = :v"
        ),
        {"p": policy_row.policy_id, "v": policy_row.version},
    )
    policy = TransferPolicy(
        policy_id=policy_row.policy_id,
        version=policy_row.version,
        minimum_stock_units=policy_row.minimum_stock_units,
        coverage_days=policy_row.coverage_days,
        currency=policy_row.currency,
        allowed_cross_region_pairs=frozenset((r[0], r[1]) for r in pairs),
    )
    regions = dict(
        (r[0], r[1])
        for r in await conn.execute(
            text(
                "SELECT location_id, region FROM erp_location WHERE location_id = ANY(:ids)"
            ),
            {"ids": ids},
        )
    )
    positions = {
        r.location_id: InventoryPosition(
            location_id=r.location_id,
            sku_id=r.sku_id,
            on_hand=r.on_hand,
            reserved=r.reserved,
            version=r.version,
            observed_at=r.observed_at,
        )
        for r in await conn.execute(
            text(
                "SELECT location_id, sku_id, on_hand, reserved, version, observed_at"
                " FROM erp_inventory WHERE sku_id = :sku AND location_id = ANY(:ids)"
            ),
            {"sku": sku_id, "ids": ids},
        )
    }
    sales: dict[str, list[DailySales]] = {}
    for r in await conn.execute(
        text(
            "SELECT location_id, business_date, units FROM erp_daily_sales"
            " WHERE sku_id = :sku AND location_id = ANY(:ids)"
            " AND business_date BETWEEN :start AND :end"
        ),
        {
            "sku": sku_id,
            "ids": ids,
            "start": as_of - timedelta(days=WINDOW_DAYS),
            "end": as_of - timedelta(days=1),
        },
    ):
        sales.setdefault(r.location_id, []).append(
            DailySales(
                location_id=r.location_id,
                sku_id=sku_id,
                business_date=r.business_date,
                units=r.units,
            )
        )
    routes = [
        Route(
            donor_location_id=r.donor_location_id,
            receiver_location_id=receiver_location_id,
            capacity_units=r.capacity_remaining_units,
            unit_cost_minor=r.unit_cost_minor,
            currency=r.currency,
            lead_days=r.lead_days,
        )
        for r in await conn.execute(
            text(
                "SELECT donor_location_id, capacity_remaining_units, unit_cost_minor,"
                " currency, lead_days FROM erp_route WHERE receiver_location_id = :r"
                " AND sku_id = :sku AND donor_location_id = ANY(:ids)"
            ),
            {"r": receiver_location_id, "sku": sku_id, "ids": ids},
        )
    ]
    if receiver_location_id not in positions or receiver_location_id not in regions:
        raise InvalidExecutionRequestError("unknown receiver location or SKU")

    def snapshot(location: str) -> LocationSnapshot:
        ordered = sorted(sales.get(location, []), key=lambda row: row.business_date)
        return LocationSnapshot(
            position=positions[location], region=regions[location], sales=tuple(ordered)
        )

    donors = [snapshot(loc) for loc in sorted(positions) if loc != receiver_location_id]
    return plan_transfer(
        receiver=snapshot(receiver_location_id),
        donors=donors,
        routes=routes,
        policy=policy,
        as_of_business_date=as_of,
        authorized_location_ids=scope,
    )


async def plan_from_database(
    engine: AsyncEngine,
    *,
    receiver_location_id: str,
    sku_id: str,
    as_of_business_date: date,
    authorized_location_ids: frozenset[str],
) -> TransferProposal:
    """Read-only trusted plan from current authoritative rows (no writes)."""
    if receiver_location_id not in authorized_location_ids:
        raise ExecutionScopeError("receiver is outside the trusted scope")
    async with _serializable(engine, read_only=True) as conn:
        return await _load_plan(
            conn,
            receiver_location_id=receiver_location_id,
            sku_id=sku_id,
            as_of=as_of_business_date,
            scope=authorized_location_ids,
        )


async def _receipt_by_key(
    conn: AsyncConnection, issuer: str, subject: str, action_key: str
) -> TransferReceipt | None:
    row = (
        await conn.execute(
            text(
                "SELECT * FROM erp_transfer_receipt WHERE actor_issuer = :i"
                " AND actor_subject = :s AND operation = :o AND action_key = :k"
            ),
            {"i": issuer, "s": subject, "o": OPERATION, "k": action_key},
        )
    ).one_or_none()
    if row is None:
        return None
    lines = await conn.execute(
        text(
            "SELECT donor_location_id, donor_snapshot_version, quantity, unit_cost_minor,"
            " line_cost_minor, lead_days FROM erp_transfer_receipt_line"
            " WHERE receipt_id = :r"
        ),
        {"r": row.receipt_id},
    )
    return TransferReceipt(
        receipt_id=row.receipt_id,
        actor_issuer=row.actor_issuer,
        actor_subject=row.actor_subject,
        operation=row.operation,
        action_key=row.action_key,
        payload_version=row.payload_version,
        payload_digest=row.payload_digest,
        receiver_location_id=row.receiver_location_id,
        sku_id=row.sku_id,
        as_of_business_date=row.as_of_business_date,
        policy_id=row.policy_id,
        policy_version=row.policy_version,
        receiver_snapshot_version=row.receiver_snapshot_version,
        currency=row.currency,
        total_units=row.total_units,
        total_cost_minor=row.total_cost_minor,
        committed_at=row.committed_at,
        status=row.status,
        lines=tuple(
            sorted(
                (ReceiptLine(**dict(line._mapping)) for line in lines),
                key=lambda line: (line.unit_cost_minor, line.donor_location_id),
            )
        ),
    )


def _in_scope(receipt: TransferReceipt, scope: frozenset[str]) -> bool:
    involved = {
        receipt.receiver_location_id,
        *(ln.donor_location_id for ln in receipt.lines),
    }
    return involved <= scope


async def get_receipt(
    engine: AsyncEngine,
    *,
    actor_issuer: str,
    actor_subject: str,
    action_key: str,
    authorized_location_ids: frozenset[str],
) -> TransferReceipt | None:
    """Committed receipt for this actor's key, or ``None`` (also when any
    involved location is outside the scope, so nothing leaks)."""
    async with _serializable(engine, read_only=True) as conn:
        receipt = await _receipt_by_key(conn, actor_issuer, actor_subject, action_key)
    if receipt is None or not _in_scope(receipt, authorized_location_ids):
        return None
    return receipt


async def _attempt(
    engine: AsyncEngine,
    request: ExecutionRequest,
    digest: str,
    attempt: int,
    hook: Hook,
    deadline: float,
    progress: "_Progress",
) -> TransferReceipt:
    progress.commit_started = False
    progress.committed = False
    proposal = request.proposal
    try:
        async with _serializable(engine) as conn:
            existing = await _receipt_by_key(
                conn, request.actor_issuer, request.actor_subject, request.action_key
            )
            if existing is not None:
                # Scope first: a caller who cannot see every involved location
                # learns nothing about the key, not even that it is taken.
                if not _in_scope(existing, request.authorized_location_ids):
                    raise ExecutionScopeError(SCOPE_DENIED)
                if existing.payload_digest != digest:
                    raise IdempotencyConflictError(
                        "action key already used for another payload"
                    )
                return existing  # read-only replay: the context rolls back

            plan = await _load_plan(
                conn,
                receiver_location_id=proposal.receiver_location_id,
                sku_id=proposal.sku_id,
                as_of=proposal.as_of_business_date,
                scope=request.authorized_location_ids,
            )
            if plan != proposal:
                raise StaleProposalError(
                    "proposal does not match the authoritative plan"
                )
            outstanding = (
                await conn.execute(
                    text(
                        "SELECT coalesce(sum(l.quantity), 0) FROM erp_transfer_receipt_line l"
                        " JOIN erp_transfer_receipt t ON t.receipt_id = l.receipt_id"
                        " WHERE t.receiver_location_id = :r AND t.sku_id = :sku"
                        " AND t.status = :st"
                    ),
                    {
                        "r": proposal.receiver_location_id,
                        "sku": proposal.sku_id,
                        "st": IN_TRANSIT,
                    },
                )
            ).scalar_one()
            residual = max((plan.initial_risk_units or 0) - outstanding, 0)
            if proposal.total_units > residual:
                raise StaleProposalError(
                    "proposal exceeds the need left after inbound units"
                )
            ordered = sorted(proposal.lines, key=lambda line: line.donor_location_id)
            if any(line.donor_snapshot_version + 1 > STORAGE_MAX for line in ordered):
                raise StorageBoundError("donor version would exceed the storage bound")
            await hook("after_validation", attempt, conn)

            for index, line in enumerate(ordered):
                updated = await conn.execute(
                    text(
                        "UPDATE erp_inventory SET on_hand = on_hand - :q, version = version + 1,"
                        " observed_at = :t WHERE location_id = :d AND sku_id = :sku"
                        " AND version = :v AND on_hand - reserved >= :q"
                    ),
                    {
                        "q": line.quantity,
                        "t": request.observed_at,
                        "d": line.donor_location_id,
                        "sku": proposal.sku_id,
                        "v": line.donor_snapshot_version,
                    },
                )
                if updated.rowcount != 1:
                    raise StaleProposalError("donor inventory changed")
                if index == 0:
                    await hook("after_first_donor_update", attempt, conn)
                consumed = await conn.execute(
                    text(
                        "UPDATE erp_route SET capacity_remaining_units ="
                        " capacity_remaining_units - :q WHERE donor_location_id = :d"
                        " AND receiver_location_id = :r AND sku_id = :sku"
                        " AND capacity_remaining_units >= :q"
                    ),
                    {
                        "q": line.quantity,
                        "d": line.donor_location_id,
                        "r": proposal.receiver_location_id,
                        "sku": proposal.sku_id,
                    },
                )
                if consumed.rowcount != 1:
                    raise StaleProposalError("route capacity changed")

            receipt_id = (
                await conn.execute(
                    text(
                        "INSERT INTO erp_transfer_receipt (actor_issuer, actor_subject, operation,"
                        " action_key, payload_version, payload_digest, receiver_location_id,"
                        " sku_id, as_of_business_date, policy_id, policy_version,"
                        " receiver_snapshot_version, currency, total_units, total_cost_minor,"
                        " committed_at, status) VALUES (:i, :s, :o, :k, :pv, :pd, :r, :sku,"
                        " :d, :pid, :pver, :rv, :c, :tu, :tc, :t, :st) RETURNING receipt_id"
                    ),
                    {
                        "i": request.actor_issuer,
                        "s": request.actor_subject,
                        "o": OPERATION,
                        "k": request.action_key,
                        "pv": PAYLOAD_VERSION,
                        "pd": digest,
                        "r": proposal.receiver_location_id,
                        "sku": proposal.sku_id,
                        "d": proposal.as_of_business_date,
                        "pid": proposal.policy_id,
                        "pver": proposal.policy_version,
                        "rv": proposal.receiver_snapshot_version,
                        "c": proposal.currency,
                        "tu": proposal.total_units,
                        "tc": proposal.total_cost_minor,
                        "t": request.observed_at,
                        "st": IN_TRANSIT,
                    },
                )
            ).scalar_one()
            receipt_lines = tuple(
                ReceiptLine(
                    donor_location_id=line.donor_location_id,
                    donor_snapshot_version=line.donor_snapshot_version,
                    quantity=line.quantity,
                    unit_cost_minor=line.unit_cost_minor,
                    line_cost_minor=line.line_cost_minor,
                    lead_days=line.lead_days,
                )
                for line in proposal.lines
            )
            await conn.execute(
                text(
                    "INSERT INTO erp_transfer_receipt_line VALUES"
                    " (:r, :d, :v, :q, :u, :c, :lead)"
                ),
                [
                    {
                        "r": receipt_id,
                        "d": line.donor_location_id,
                        "v": line.donor_snapshot_version,
                        "q": line.quantity,
                        "u": line.unit_cost_minor,
                        "c": line.line_cost_minor,
                        "lead": line.lead_days,
                    }
                    for line in receipt_lines
                ],
            )
            await hook("before_commit", attempt, conn)

            if asyncio.get_running_loop().time() >= deadline:
                # The budget ran out while the loop was busy; COMMIT is not sent.
                raise ExecutionTimeoutError(
                    "operation deadline exceeded; nothing committed"
                )
            progress.commit_started = True
            try:
                await conn.commit()
                progress.committed = True
            except DBAPIError as exc:
                if _sqlstate(exc) in RETRYABLE_SQLSTATES or _is_action_key_race(exc):
                    progress.commit_started = False
                    raise  # PostgreSQL reported the rollback: safe to retry.
                await _discard(conn, exc)
                raise _unknown(exc) from None
            except asyncio.CancelledError as exc:
                await _discard(conn, exc)
                exc.add_note(UNKNOWN_OUTCOME)
                raise  # caller or service deadline; the latter maps to unknown
            except Exception as exc:
                await _discard(conn, exc)
                raise _unknown(exc) from None
    except Exception as exc:
        if not progress.committed:
            raise
        # COMMIT is confirmed; only releasing the connection failed. This is
        # neither a rollback nor a retryable abort: return the receipt.
        _log.warning(
            "connection cleanup failed after confirmed COMMIT: %s",
            type(exc).__name__,
        )
        await _discard(conn, exc)
    return TransferReceipt(
        receipt_id=receipt_id,
        actor_issuer=request.actor_issuer,
        actor_subject=request.actor_subject,
        operation=OPERATION,
        action_key=request.action_key,
        payload_version=PAYLOAD_VERSION,
        payload_digest=digest,
        receiver_location_id=proposal.receiver_location_id,
        sku_id=proposal.sku_id,
        as_of_business_date=proposal.as_of_business_date,
        policy_id=proposal.policy_id,
        policy_version=proposal.policy_version,
        receiver_snapshot_version=proposal.receiver_snapshot_version,
        currency=proposal.currency,
        total_units=proposal.total_units,
        total_cost_minor=proposal.total_cost_minor,
        committed_at=request.observed_at,
        status=IN_TRANSIT,
        lines=receipt_lines,
    )


def _require_scope(request: ExecutionRequest) -> None:
    proposal = request.proposal
    involved = {proposal.receiver_location_id}
    involved.update(line.donor_location_id for line in proposal.lines)
    if not involved <= request.authorized_location_ids:
        raise ExecutionScopeError(SCOPE_DENIED)


async def execute_transfer(
    engine: AsyncEngine,
    request: ExecutionRequest,
    *,
    max_attempts: int = MAX_ATTEMPTS,
    deadline_seconds: float = DEADLINE_SECONDS,
    hook: Hook | None = None,
) -> TransferReceipt:
    """Apply a proposal atomically and idempotently; returns only after COMMIT."""
    validate_request(request)
    _require_budget(max_attempts, deadline_seconds)
    _require_scope(request)
    digest = payload_digest(request.proposal)
    step: Hook = hook or _noop
    progress = _Progress()
    deadline = asyncio.get_running_loop().time() + deadline_seconds
    budget = asyncio.timeout_at(deadline)
    try:
        async with budget:
            for attempt in range(1, max_attempts + 1):
                # The timer fires only on a loop iteration; check explicitly so
                # no attempt starts after the budget (earlier ones rolled back).
                if asyncio.get_running_loop().time() >= deadline:
                    raise ExecutionTimeoutError(
                        "operation deadline exceeded; nothing committed"
                    )
                try:
                    return await _attempt(
                        engine, request, digest, attempt, step, deadline, progress
                    )
                except DBAPIError as exc:
                    state = _sqlstate(exc)
                    if state in RETRYABLE_SQLSTATES or _is_action_key_race(exc):
                        await step(f"retry:{state}", attempt, _NO_CONNECTION)
                        continue
                    if state in TIMEOUT_SQLSTATES:
                        raise ExecutionTimeoutError(
                            "lock or statement timeout"
                        ) from None
                    raise
            raise ExecutionRetryExhaustedError(
                "serialization conflicts persisted; nothing committed"
            )
    except TimeoutError as expired:
        if not budget.expired():
            raise
        if progress.commit_started:
            raise _unknown(expired) from None
        raise ExecutionTimeoutError(
            "operation deadline exceeded; nothing committed"
        ) from None


_NO_CONNECTION: Any = None
__all__: Sequence[str] = (
    "execute_transfer",
    "get_receipt",
    "plan_from_database",
)


@asynccontextmanager
async def read_only_transaction(engine: AsyncEngine) -> AsyncIterator[AsyncConnection]:
    """Public entry for read-only tools (M3-02): one SERIALIZABLE READ ONLY
    transaction on its own connection, with the same timeouts and cleanup as
    the planner path. Never commits a write."""
    async with _serializable(engine, read_only=True) as conn:
        yield conn


async def load_plan(
    conn: AsyncConnection,
    *,
    receiver_location_id: str,
    sku_id: str,
    as_of_business_date: date,
    authorized_location_ids: frozenset[str],
) -> TransferProposal:
    """Recompute the trusted plan inside an open read-only transaction."""
    if receiver_location_id not in authorized_location_ids:
        raise ExecutionScopeError("receiver is outside the trusted scope")
    return await _load_plan(
        conn,
        receiver_location_id=receiver_location_id,
        sku_id=sku_id,
        as_of=as_of_business_date,
        scope=authorized_location_ids,
    )
