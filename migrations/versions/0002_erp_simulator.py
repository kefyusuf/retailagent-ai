"""Synthetic ERP simulator: inventory, sales, policy, routes, transfer receipts.

Additive and reversible. Same-row invariants are CHECK/UNIQUE/FK constraints;
cross-row invariants (conservation, residual need, donor floor) are enforced
by the SERIALIZABLE execution service, not by triggers.

Storage bounds: quantities, costs and versions are BIGINT (signed 64-bit) and
never negative; identifiers are 1..64 characters; currency is three uppercase
ASCII letters.

Revision ID: 0002_erp_simulator
Revises: 0001_baseline
Create Date: 2026-12-04
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0002_erp_simulator"
down_revision: str | Sequence[str] | None = "0001_baseline"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _id(column: str) -> str:
    return f"{column} text NOT NULL CHECK (char_length({column}) BETWEEN 1 AND 64)"


CURRENCY = "currency text NOT NULL CHECK (currency ~ '^[A-Z]{3}$')"

TABLES = [
    f"""
    CREATE TABLE erp_location (
        {_id("location_id")} PRIMARY KEY,
        {_id("region")}
    )""",
    f"""
    CREATE TABLE erp_inventory (
        location_id text NOT NULL REFERENCES erp_location (location_id),
        {_id("sku_id")},
        on_hand bigint NOT NULL CHECK (on_hand >= 0),
        reserved bigint NOT NULL CHECK (reserved >= 0),
        version bigint NOT NULL CHECK (version >= 0),
        observed_at timestamptz NOT NULL,
        PRIMARY KEY (location_id, sku_id),
        CONSTRAINT erp_inventory_reserved_le_on_hand CHECK (reserved <= on_hand)
    )""",
    f"""
    CREATE TABLE erp_daily_sales (
        location_id text NOT NULL REFERENCES erp_location (location_id),
        {_id("sku_id")},
        business_date date NOT NULL,
        units bigint NOT NULL CHECK (units >= 0),
        PRIMARY KEY (location_id, sku_id, business_date)
    )""",
    f"""
    CREATE TABLE erp_transfer_policy (
        {_id("policy_id")},
        version bigint NOT NULL CHECK (version >= 0),
        minimum_stock_units bigint NOT NULL CHECK (minimum_stock_units >= 0),
        coverage_days bigint NOT NULL CHECK (coverage_days >= 0),
        {CURRENCY},
        PRIMARY KEY (policy_id, version)
    )""",
    f"""
    CREATE TABLE erp_policy_region_pair (
        policy_id text NOT NULL,
        version bigint NOT NULL,
        {_id("donor_region")},
        {_id("receiver_region")},
        PRIMARY KEY (policy_id, version, donor_region, receiver_region),
        FOREIGN KEY (policy_id, version) REFERENCES erp_transfer_policy (policy_id, version),
        CONSTRAINT erp_policy_region_pair_distinct CHECK (donor_region <> receiver_region)
    )""",
    """
    CREATE TABLE erp_current_policy (
        singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
        policy_id text NOT NULL,
        version bigint NOT NULL,
        FOREIGN KEY (policy_id, version) REFERENCES erp_transfer_policy (policy_id, version)
    )""",
    f"""
    CREATE TABLE erp_route (
        donor_location_id text NOT NULL REFERENCES erp_location (location_id),
        receiver_location_id text NOT NULL REFERENCES erp_location (location_id),
        {_id("sku_id")},
        capacity_remaining_units bigint NOT NULL CHECK (capacity_remaining_units >= 0),
        unit_cost_minor bigint NOT NULL CHECK (unit_cost_minor >= 0),
        {CURRENCY},
        lead_days bigint NOT NULL CHECK (lead_days >= 0),
        PRIMARY KEY (donor_location_id, receiver_location_id, sku_id),
        CONSTRAINT erp_route_not_self CHECK (donor_location_id <> receiver_location_id)
    )""",
    f"""
    CREATE TABLE erp_transfer_receipt (
        receipt_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        actor_issuer text NOT NULL CHECK (char_length(actor_issuer) BETWEEN 1 AND 512),
        actor_subject text NOT NULL CHECK (char_length(actor_subject) BETWEEN 1 AND 256),
        operation text NOT NULL CHECK (operation = 'simulated_transfer'),
        action_key text NOT NULL CHECK (char_length(action_key) BETWEEN 1 AND 128),
        payload_version integer NOT NULL CHECK (payload_version = 1),
        payload_digest text NOT NULL CHECK (payload_digest ~ '^[0-9a-f]{{64}}$'),
        receiver_location_id text NOT NULL REFERENCES erp_location (location_id),
        {_id("sku_id")},
        as_of_business_date date NOT NULL,
        policy_id text NOT NULL,
        policy_version bigint NOT NULL,
        receiver_snapshot_version bigint NOT NULL CHECK (receiver_snapshot_version >= 0),
        {CURRENCY},
        total_units bigint NOT NULL CHECK (total_units > 0),
        total_cost_minor bigint NOT NULL CHECK (total_cost_minor >= 0),
        committed_at timestamptz NOT NULL,
        status text NOT NULL CHECK (status = 'in_transit'),
        FOREIGN KEY (policy_id, policy_version)
            REFERENCES erp_transfer_policy (policy_id, version),
        CONSTRAINT erp_transfer_receipt_action_key
            UNIQUE (actor_issuer, actor_subject, operation, action_key)
    )""",
    """
    CREATE TABLE erp_transfer_receipt_line (
        receipt_id bigint NOT NULL REFERENCES erp_transfer_receipt (receipt_id),
        donor_location_id text NOT NULL REFERENCES erp_location (location_id),
        donor_snapshot_version bigint NOT NULL CHECK (donor_snapshot_version >= 0),
        quantity bigint NOT NULL CHECK (quantity > 0),
        unit_cost_minor bigint NOT NULL CHECK (unit_cost_minor >= 0),
        line_cost_minor bigint NOT NULL CHECK (line_cost_minor >= 0),
        lead_days bigint NOT NULL CHECK (lead_days >= 0),
        PRIMARY KEY (receipt_id, donor_location_id)
    )""",
    """
    CREATE INDEX erp_transfer_receipt_receiver_sku
        ON erp_transfer_receipt (receiver_location_id, sku_id)""",
]

DROP_ORDER = [
    "erp_transfer_receipt_line",
    "erp_transfer_receipt",
    "erp_route",
    "erp_current_policy",
    "erp_policy_region_pair",
    "erp_transfer_policy",
    "erp_daily_sales",
    "erp_inventory",
    "erp_location",
]


def upgrade() -> None:
    for statement in TABLES:
        op.execute(statement)


def downgrade() -> None:
    for table in DROP_ORDER:
        op.execute(f"DROP TABLE {table}")
