"""Small synthetic retail dataset, version 1 (M2-04).

Synthetic only: no real retailer, brand, customer or personal data. Pure and
deterministic: no clock, network, system timezone, global RNG or I/O.

Profile ``small`` v1: three stores and one warehouse, eight SKUs, the 14
completed business dates before ``as_of`` (2026-03-01..2026-03-14), one
transfer policy and one directed route per (donor, store-01, SKU). Scenario
quantities (14-day totals, stock, routes) are written by hand below; the seed
only spreads each total over its dates, so planner outcomes do not depend on
the seed. Two sales rows are deliberately absent (unknown, not zero); every
other row is observed, including explicit zeros.

Reproducibility: daily spreading uses a local ``random.Random(seed)`` and only
``Random.random()``, whose output for a given integer seed is the part of the
module that Python documents as stable across versions. Verified on CPython
3.13; no other version is claimed.

Canonical encoding (``canonical_bytes``): UTF-8 JSON with sorted keys, compact
separators, ``ensure_ascii=False``, integers as JSON integers, ISO dates,
UTC timestamps ``YYYY-MM-DDTHH:MM:SSZ``, records sorted by their keys, one
trailing ``\\n``. ``checksum`` is the SHA-256 hex digest of those bytes. The
manifest carries the checksum and counts and is not part of the digested
bytes. Any content change needs a new ``DATASET_VERSION`` and a deliberately
updated pinned checksum.
"""

import hashlib
import json
import random
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta

from retailagent.domain.inventory import DailySales, InventoryPosition
from retailagent.domain.transfer_planner import TransferPolicy

DATASET_NAME = "retailagent-synthetic-small"
DATASET_VERSION = 1
GENERATOR_VERSION = 1
PROFILE = "small"
DEFAULT_SEED = 42
MAX_SEED = 2**32 - 1
AS_OF = date(2026, 3, 15)
OBSERVED_AT = datetime(2026, 3, 15, 6, 0, tzinfo=UTC)
WINDOW_DAYS = 14
SNAPSHOT_VERSION = 1
RECEIVER = "store-01"
CURRENCY = "TRY"

_LOCATIONS = (
    ("store-01", "marmara", "store"),
    ("store-02", "marmara", "store"),
    ("store-03", "marmara", "store"),
    ("wh-01", "ege", "warehouse"),  # other region: denied without a policy pair
)
_ORDER = tuple(loc for loc, _, _ in _LOCATIONS)

# sku: (label, 14-day totals per _ORDER, (on_hand, reserved) per _ORDER)
_SKUS: dict[str, tuple[str, tuple[int, ...], tuple[tuple[int, int], ...]]] = {
    "sku-01": (
        "golden: full allocation from two same-region donors",
        (140, 140, 105, 0),
        ((40, 0), (100, 0), (90, 0), (500, 0)),
    ),
    "sku-02": (
        "no need: stock covers the horizon",
        (28, 28, 28, 0),
        ((100, 0), (50, 0), (50, 0), (300, 0)),
    ),
    "sku-03": (
        "explicit zero-sales donor; second donor has no surplus: partial",
        (70, 0, 14, 0),
        ((10, 0), (15, 0), (8, 0), (300, 0)),
    ),
    "sku-04": (
        "receiver history incomplete: insufficient history",
        (70, 28, 28, 0),
        ((10, 0), (100, 0), (100, 0), (300, 0)),
    ),
    "sku-05": (
        "donor history incomplete: that donor cannot supply",
        (56, 28, 14, 0),
        ((10, 0), (100, 0), (50, 0), (300, 0)),
    ),
    "sku-06": (
        "route capacity exhausted: partial",
        (84, 0, 0, 0),
        ((2, 0), (100, 0), (100, 0), (300, 0)),
    ),
    "sku-07": (
        "reserved stock and an over-horizon lead time: partial",
        (42, 0, 0, 0),
        ((30, 25), (40, 30), (100, 0), (300, 0)),
    ),
    "sku-08": (
        "only the cross-region warehouse has stock: no feasible allocation",
        (28, 0, 0, 0),
        ((0, 0), (0, 0), (0, 0), (200, 0)),
    ),
}

_DEFAULT_ROUTES = {
    "store-02": (1000, 100, 2),
    "store-03": (1000, 150, 2),
    "wh-01": (1000, 50, 2),
}
# (donor, sku) -> (capacity, unit cost minor, lead days)
_ROUTE_OVERRIDES = {
    ("store-02", "sku-06"): (15, 100, 2),
    ("store-03", "sku-06"): (10, 150, 2),
    ("store-03", "sku-07"): (1000, 50, 7),  # cheaper but arrives after day 6
}
# Deliberately absent sales rows (unknown, never zero).
MISSING_SALES = (
    ("store-01", "sku-04", date(2026, 3, 8)),
    ("store-02", "sku-05", date(2026, 3, 10)),
)
POLICY = TransferPolicy(
    policy_id="synthetic-transfer",
    version=1,
    minimum_stock_units=0,
    coverage_days=8,
    currency=CURRENCY,
)


@dataclass(frozen=True, slots=True)
class LocationRow:
    location_id: str
    region: str
    kind: str  # manifest metadata only; the ERP schema stores id and region


@dataclass(frozen=True, slots=True)
class SkuRow:
    sku_id: str
    label: str  # synthetic scenario label, not a product name


@dataclass(frozen=True, slots=True)
class RouteRow:
    donor_location_id: str
    receiver_location_id: str
    sku_id: str
    capacity_units: int
    unit_cost_minor: int
    currency: str
    lead_days: int


@dataclass(frozen=True, slots=True)
class SyntheticDataset:
    seed: int
    as_of_business_date: date
    observed_at: datetime
    locations: tuple[LocationRow, ...]
    skus: tuple[SkuRow, ...]
    inventory: tuple[InventoryPosition, ...]
    daily_sales: tuple[DailySales, ...]
    policy: TransferPolicy
    routes: tuple[RouteRow, ...]
    missing_sales: tuple[tuple[str, str, date], ...]


def _spread(rng: random.Random, total: int, days: int) -> list[int]:
    """Split ``total`` into ``days`` non-negative integers, unit by unit."""
    units = [0] * days
    for _ in range(total):
        units[int(rng.random() * days)] += 1
    return units


def generate(seed: int = DEFAULT_SEED) -> SyntheticDataset:
    """Build the v1 small profile. Only the daily spread depends on ``seed``."""
    if type(seed) is not int or not 0 <= seed <= MAX_SEED:
        raise ValueError(f"seed must be an int from 0 to {MAX_SEED}")
    rng = random.Random(seed)
    window = [AS_OF - timedelta(days=d) for d in range(WINDOW_DAYS, 0, -1)]
    missing = set(MISSING_SALES)
    inventory: list[InventoryPosition] = []
    sales: list[DailySales] = []
    routes: list[RouteRow] = []
    for sku, (_, totals, stock) in _SKUS.items():
        for location, total, (on_hand, reserved) in zip(
            _ORDER, totals, stock, strict=True
        ):
            inventory.append(
                InventoryPosition(
                    location_id=location,
                    sku_id=sku,
                    on_hand=on_hand,
                    reserved=reserved,
                    version=SNAPSHOT_VERSION,
                    observed_at=OBSERVED_AT,
                )
            )
            dates = [d for d in window if (location, sku, d) not in missing]
            for day, units in zip(dates, _spread(rng, total, len(dates)), strict=True):
                sales.append(DailySales(location, sku, day, units))
        for donor in _ORDER[1:]:
            capacity, cost, lead = _ROUTE_OVERRIDES.get(
                (donor, sku), _DEFAULT_ROUTES[donor]
            )
            routes.append(
                RouteRow(donor, RECEIVER, sku, capacity, cost, CURRENCY, lead)
            )
    return SyntheticDataset(
        seed=seed,
        as_of_business_date=AS_OF,
        observed_at=OBSERVED_AT,
        locations=tuple(LocationRow(*row) for row in _LOCATIONS),
        skus=tuple(SkuRow(sku, label) for sku, (label, _, _) in _SKUS.items()),
        inventory=tuple(sorted(inventory, key=lambda p: (p.location_id, p.sku_id))),
        daily_sales=tuple(
            sorted(sales, key=lambda s: (s.location_id, s.sku_id, s.business_date))
        ),
        policy=POLICY,
        routes=tuple(
            sorted(
                routes,
                key=lambda r: (r.donor_location_id, r.receiver_location_id, r.sku_id),
            )
        ),
        missing_sales=tuple(sorted(MISSING_SALES)),
    )


def _utc(value: datetime) -> str:
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _encode(value: object) -> bytes:
    text = json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )
    return (text + "\n").encode("utf-8")


def _document(data: SyntheticDataset) -> dict[str, object]:
    policy = data.policy
    return {
        "dataset": {
            "name": DATASET_NAME,
            "profile": PROFILE,
            "dataset_version": DATASET_VERSION,
            "generator_version": GENERATOR_VERSION,
            "seed": data.seed,
            "as_of_business_date": data.as_of_business_date.isoformat(),
            "observed_at": _utc(data.observed_at),
        },
        "locations": [
            {"location_id": r.location_id, "region": r.region, "kind": r.kind}
            for r in data.locations
        ],
        "skus": [{"sku_id": s.sku_id, "label": s.label} for s in data.skus],
        "inventory": [
            {
                "location_id": p.location_id,
                "sku_id": p.sku_id,
                "on_hand": p.on_hand,
                "reserved": p.reserved,
                "version": p.version,
                "observed_at": _utc(p.observed_at),
            }
            for p in data.inventory
        ],
        "daily_sales": [
            {
                "location_id": s.location_id,
                "sku_id": s.sku_id,
                "business_date": s.business_date.isoformat(),
                "units": s.units,
            }
            for s in data.daily_sales
        ],
        "transfer_policies": [
            {
                "policy_id": policy.policy_id,
                "version": policy.version,
                "minimum_stock_units": policy.minimum_stock_units,
                "coverage_days": policy.coverage_days,
                "currency": policy.currency,
            }
        ],
        "policy_region_pairs": [
            {"donor_region": d, "receiver_region": r}
            for d, r in sorted(policy.allowed_cross_region_pairs)
        ],
        "current_policy": {"policy_id": policy.policy_id, "version": policy.version},
        "routes": [
            {
                "donor_location_id": r.donor_location_id,
                "receiver_location_id": r.receiver_location_id,
                "sku_id": r.sku_id,
                "capacity_units": r.capacity_units,
                "unit_cost_minor": r.unit_cost_minor,
                "currency": r.currency,
                "lead_days": r.lead_days,
            }
            for r in data.routes
        ],
        "missing_sales": [
            {"location_id": loc, "sku_id": sku, "business_date": day.isoformat()}
            for loc, sku, day in data.missing_sales
        ],
    }


def canonical_bytes(data: SyntheticDataset) -> bytes:
    return _encode(_document(data))


def checksum(data: SyntheticDataset) -> str:
    return hashlib.sha256(canonical_bytes(data)).hexdigest()


def manifest_bytes(data: SyntheticDataset) -> bytes:
    """Pinned manifest (``docs/fixtures/synthetic-small-v1.manifest.json``)."""
    return _encode(
        {
            "name": DATASET_NAME,
            "profile": PROFILE,
            "dataset_version": DATASET_VERSION,
            "generator_version": GENERATOR_VERSION,
            "seed": data.seed,
            "python": "CPython 3.13",
            "encoding": "UTF-8 JSON, sorted keys, compact separators, trailing LF",
            "sha256": checksum(data),
            "counts": {
                "locations": len(data.locations),
                "skus": len(data.skus),
                "inventory": len(data.inventory),
                "daily_sales": len(data.daily_sales),
                "routes": len(data.routes),
                "transfer_policies": 1,
                "policy_region_pairs": len(data.policy.allowed_cross_region_pairs),
            },
            "missing_sales": _document(data)["missing_sales"],
            "scenarios": {s.sku_id: s.label for s in data.skus},
        }
    )
