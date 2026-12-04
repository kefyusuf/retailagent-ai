"""PostgreSQL read backend for the M3-02 tools.

Every method opens one SERIALIZABLE READ ONLY transaction on its own
connection through ``erp_simulator.read_only_transaction`` (same lock and
statement timeouts and cleanup as the planner path; a cancelled connection is
invalidated). Queries use bound parameters and exact location/SKU/date
predicates for IDs the dispatcher has already authorized; nothing is fetched
broadly and filtered afterwards. The caller's deadline (``asyncio.timeout_at``
in the dispatcher) covers pool checkout and every statement.

The connection uses the existing database owner credential: READ ONLY is a
transaction property enforced by PostgreSQL for this trusted code path, not a
least-privilege database role or row-level security. A dedicated read-only
role belongs to deployment hardening.
"""

from collections.abc import Awaitable, Callable
from datetime import date, timedelta

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from retailagent.domain.inventory import DailySales, InventoryPosition
from retailagent.domain.stockout_risk import WINDOW_DAYS
from retailagent.domain.transfer_execution import InvalidExecutionRequestError
from retailagent.domain.transfer_planner import TransferProposal
from retailagent.infrastructure.db.erp_simulator import load_plan, read_only_transaction
from retailagent.tools.dispatch import ToolDataNotFound

# hook(tool, connection): test seam inside the tool's own transaction.
ReadHook = Callable[[str, AsyncConnection], Awaitable[None]]


async def _no_hook(tool: str, conn: AsyncConnection) -> None:
    return None


class PostgresReadBackend:
    def __init__(self, engine: AsyncEngine, hook: ReadHook = _no_hook) -> None:
        self._engine = engine
        self._hook = hook

    async def inventory_position(
        self, location_id: str, sku_id: str
    ) -> InventoryPosition:
        async with read_only_transaction(self._engine) as conn:
            await self._hook("inventory.get_positions", conn)
            row = (
                await conn.execute(
                    text(
                        "SELECT location_id, sku_id, on_hand, reserved, version,"
                        " observed_at FROM erp_inventory"
                        " WHERE location_id = :l AND sku_id = :s"
                    ),
                    {"l": location_id, "s": sku_id},
                )
            ).one_or_none()
        if row is None:
            raise ToolDataNotFound
        return InventoryPosition(
            location_id=row.location_id,
            sku_id=row.sku_id,
            on_hand=row.on_hand,
            reserved=row.reserved,
            version=row.version,
            observed_at=row.observed_at,
        )

    async def sales_window(
        self, location_id: str, sku_id: str, as_of: date
    ) -> tuple[DailySales, ...]:
        """Completed sales rows in the 14-date window. Reads no inventory.

        The schema has no SKU catalogue, so a SKU is known at a location when
        that location has at least one sales row for it, on any date (an exact,
        scoped existence check in the same transaction). An unknown location
        or SKU is ``ToolDataNotFound``; a known SKU without rows in the window
        is an insufficient history."""
        async with read_only_transaction(self._engine) as conn:
            await self._hook("sales.get_velocity", conn)
            known = (
                await conn.execute(
                    text("SELECT 1 FROM erp_location WHERE location_id = :l"),
                    {"l": location_id},
                )
            ).one_or_none()
            if known is None:
                raise ToolDataNotFound
            sku_known = (
                await conn.execute(
                    text(
                        "SELECT 1 FROM erp_daily_sales"
                        " WHERE location_id = :l AND sku_id = :s LIMIT 1"
                    ),
                    {"l": location_id, "s": sku_id},
                )
            ).one_or_none()
            if sku_known is None:
                raise ToolDataNotFound
            rows = await conn.execute(
                text(
                    "SELECT business_date, units FROM erp_daily_sales"
                    " WHERE location_id = :l AND sku_id = :s"
                    " AND business_date BETWEEN :start AND :end"
                    " ORDER BY business_date"
                ),
                {
                    "l": location_id,
                    "s": sku_id,
                    "start": as_of - timedelta(days=WINDOW_DAYS),
                    "end": as_of - timedelta(days=1),
                },
            )
            return tuple(
                DailySales(location_id, sku_id, r.business_date, r.units) for r in rows
            )

    async def simulate_transfer(
        self, receiver: str, sku_id: str, as_of: date, scope: frozenset[str]
    ) -> TransferProposal:
        """The M2 plan over ``scope`` only; nothing is written or reserved."""
        try:
            async with read_only_transaction(self._engine) as conn:
                await self._hook("inventory.simulate_transfer", conn)
                return await load_plan(
                    conn,
                    receiver_location_id=receiver,
                    sku_id=sku_id,
                    as_of_business_date=as_of,
                    authorized_location_ids=scope,
                )
        except InvalidExecutionRequestError:
            pass  # unknown receiver or SKU; raised below, outside the handler
        # A missing current policy (StaleProposalError) propagates and becomes a
        # dependency failure; there is no fallback policy.
        raise ToolDataNotFound
