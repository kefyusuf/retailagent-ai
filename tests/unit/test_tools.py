"""M3-02 typed read-only tool registry and dispatcher. Offline; fake backend."""

import asyncio
import functools
import json
import math
import time
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from typing import Any

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from pydantic import BaseModel, ConfigDict

from retailagent.domain.inventory import DailySales, InventoryPosition
from retailagent.domain.transfer_planner import (
    PlanningOutcome,
    TransferLine,
    TransferProposal,
)
from retailagent.models.contract import (
    Capability,
    Message,
    ModelCapabilities,
    ModelRequest,
    OutputSpec,
    RawModelResponse,
    RawToolCall,
    Role,
    ToolCall,
    ToolCallsResult,
    ToolSpec,
)
from retailagent.models.gateway import call_model
from retailagent.models.scripted import ScriptedModel, ScriptStep
from retailagent.security.authorization import Grant, Permission
from retailagent.security.identity import (
    AccessTokenVerifier,
    Identity,
    InvalidTokenError,
)
from retailagent.tools.catalog import build_registry
from retailagent.tools.dispatch import (
    ToolDataNotFound,
    ToolError,
    ToolErrorCode,
    ToolResult,
    dispatch_tool_call,
)
from retailagent.tools.naming import ToolNameError, logical_name, wire_name
from retailagent.tools.registry import (
    RegistryError,
    RiskClass,
    ToolDefinition,
    ToolRegistry,
)
from retailagent.tools.schemas import (
    GetPositionsInput,
    GetVelocityInput,
    PositionOutput,
    SimulateTransferInput,
)

CANARY = "sk-canary-77d1"
ISSUER = "https://issuer.test.invalid/"
AUDIENCE = "https://api.retailagent.test.invalid"
AS_OF = date(2026, 3, 15)
T0 = datetime(2026, 3, 15, 6, 0, tzinfo=UTC)
ALL_SCOPES = frozenset({"inventory:read", "sales:read", "inventory:simulate"})
ALL_PERMS = frozenset(Permission)
STORES = frozenset({"store-01", "store-02", "store-03"})
POSITIONS = "inventory__get_positions"
VELOCITY = "sales__get_velocity"
SIMULATE = "inventory__simulate_transfer"
WIRES = frozenset({POSITIONS, VELOCITY, SIMULATE})


@functools.cache
def _registry() -> ToolRegistry:
    return build_registry()  # type: ignore[no-any-return]


def _identity(
    scopes: frozenset[str] = ALL_SCOPES, subject: str = "planner"
) -> Identity:
    return Identity(issuer=ISSUER, subject=subject, client_id="console", scopes=scopes)


class Policy:
    """Trusted policy keyed by exact (issuer, subject); records lookups."""

    def __init__(self, *grants: Grant | None, subject: str = "planner") -> None:
        self._grants = list(grants) or [Grant(ALL_PERMS, STORES)]
        self._subject = subject
        self.lookups = 0

    def grant_for(self, issuer: str, subject: str) -> Grant | None:
        self.lookups += 1
        grant = self._grants[min(self.lookups - 1, len(self._grants) - 1)]
        if (issuer, subject) != (ISSUER, self._subject):
            return None
        return grant


class FakeBackend:
    """Deterministic in-memory read backend; records every call."""

    def __init__(self, **overrides: Any) -> None:
        self.calls: list[tuple[str, tuple[Any, ...]]] = []
        self.overrides = overrides

    def _hit(self, name: str, *args: Any) -> Any:
        self.calls.append((name, args))
        value = self.overrides.get(name)
        if isinstance(value, BaseException):
            raise value
        if callable(value):
            return value(*args)
        return value

    async def inventory_position(self, location_id: str, sku_id: str) -> Any:
        custom = self._hit("inventory_position", location_id, sku_id)
        if custom is not None:
            return custom
        return InventoryPosition(location_id, sku_id, 40, 5, 3, T0)

    async def sales_window(self, location_id: str, sku_id: str, as_of: date) -> Any:
        custom = self._hit("sales_window", location_id, sku_id, as_of)
        if custom is not None:
            return custom
        return _sales(location_id, sku_id, as_of, 10)

    async def simulate_transfer(
        self, receiver: str, sku_id: str, as_of: date, scope: frozenset[str]
    ) -> Any:
        custom = self._hit("simulate_transfer", receiver, sku_id, as_of, scope)
        if custom is not None:
            return custom
        return _proposal(receiver, sku_id, as_of)


def _sales(
    location: str, sku: str, as_of: date, units: int, skip: date | None = None
) -> tuple[DailySales, ...]:
    days = [as_of - timedelta(days=d) for d in range(14, 0, -1)]
    return tuple(DailySales(location, sku, d, units) for d in days if d != skip)


def _line(donor: str, quantity: int, cost: int) -> TransferLine:
    return TransferLine(
        donor_location_id=donor,
        donor_snapshot_version=1,
        donor_snapshot_observed_at=T0,
        quantity=quantity,
        unit_cost_minor=cost,
        line_cost_minor=quantity * cost,
        lead_days=2,
        route_capacity_units=1000,
        donor_floor_units=80,
        donor_transferable_units=quantity,
    )


def _proposal(
    receiver: str = "store-01",
    sku: str = "sku-01",
    as_of: date = AS_OF,
    lines: tuple[TransferLine, ...] | None = None,
) -> TransferProposal:
    lines = lines or (_line("store-02", 20, 100), _line("store-03", 10, 150))
    return TransferProposal(
        receiver_location_id=receiver,
        sku_id=sku,
        as_of_business_date=as_of,
        policy_id="synthetic-transfer",
        policy_version=1,
        currency="TRY",
        receiver_snapshot_version=1,
        receiver_snapshot_observed_at=T0,
        outcome=PlanningOutcome.FULL_ALLOCATION,
        initial_risk_units=30,
        lines=lines,
        total_units=sum(ln.quantity for ln in lines),
        remaining_risk_units=0,
        total_cost_minor=sum(ln.line_cost_minor for ln in lines),
    )


def _call(wire: str = POSITIONS, arguments: Any = None, call_id: str = "c-1") -> Any:
    if arguments is None:
        arguments = {
            POSITIONS: GetPositionsInput(location_id="store-01", sku_id="sku-01"),
            VELOCITY: GetVelocityInput(
                location_id="store-01",
                sku_id="sku-01",
                as_of_business_date="2026-03-15",
            ),
            SIMULATE: SimulateTransferInput(
                receiver_location_id="store-01",
                sku_id="sku-01",
                as_of_business_date="2026-03-15",
            ),
        }[wire]
    return ToolCall(call_id=call_id, name=wire, arguments=arguments)


async def _dispatch_async(call: Any, **kw: Any) -> ToolResult:
    values: dict[str, Any] = {
        "identity": _identity(),
        "policy": Policy(),
        "backend": FakeBackend(),
        "offered": WIRES,
        "step_id": "step-0001",
        "deadline_seconds": 5.0,
    }
    values.update(kw)
    return await dispatch_tool_call(_registry(), call, **values)


def _dispatch(call: Any, **kw: Any) -> ToolResult:
    return asyncio.run(_dispatch_async(call, **kw))


def _error(call: Any, **kw: Any) -> ToolError:
    with pytest.raises(ToolError) as caught:
        _dispatch(call, **kw)
    return caught.value


# --- naming -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("logical", "wire"),
    [
        ("inventory.get_positions", POSITIONS),
        ("sales.get_velocity", VELOCITY),
        ("inventory.simulate_transfer", SIMULATE),
        ("a.b.c2", "a__b__c2"),
    ],
)
def test_logical_and_wire_names_round_trip(logical: str, wire: str) -> None:
    assert wire_name(logical) == wire
    assert logical_name(wire) == logical


@pytest.mark.parametrize(
    "logical",
    [
        "inventory",
        "Inventory.get",
        "inventory..get",
        "inventory._get",
        "inventory.get_",
        "inventory.get__x",
        "inventory.get\n",
        "1nventory.get",
        "inventory.get-x",
        "inventory." + "a" * 60,
        "",
        None,
    ],
)
def test_malformed_logical_names_are_rejected(logical: Any) -> None:
    with pytest.raises(ToolNameError):
        wire_name(logical)


@pytest.mark.parametrize(
    "wire",
    [
        "inventory___get",
        "inventory__",
        "__get",
        "inventory",
        "inventory__get\n",
        "A__b",
    ],
)
def test_malformed_wire_names_are_rejected(wire: str) -> None:
    with pytest.raises(ToolNameError):
        logical_name(wire)


# --- registry -----------------------------------------------------------------


def test_catalogue_registers_exactly_three_read_only_tools() -> None:
    table = {
        (d.logical_name, d.version): (d.risk_class, d.permissions, d.side_effect)
        for d in _registry().definitions
    }
    assert table == {
        ("inventory.get_positions", 1): (
            RiskClass.D0,
            frozenset({Permission.INVENTORY_READ}),
            False,
        ),
        ("sales.get_velocity", 1): (
            RiskClass.D0,
            frozenset({Permission.SALES_READ}),
            False,
        ),
        ("inventory.simulate_transfer", 1): (
            RiskClass.D1,
            frozenset(
                {
                    Permission.INVENTORY_READ,
                    Permission.SALES_READ,
                    Permission.INVENTORY_SIMULATE,
                }
            ),
            False,
        ),
    }
    for definition in _registry().definitions:
        assert definition.retry == "none" and definition.idempotency == "read_only"
        assert 0 < definition.timeout_seconds <= 10
        assert _registry().resolve(wire_name(definition.logical_name)) is definition
    assert _registry().resolve("inventory.get_positions") is None  # logical ≠ wire
    assert _registry().resolve("inventory__execute_transfer") is None


def test_registry_schemas_fit_the_model_contract() -> None:
    for definition in _registry().definitions:
        wire = wire_name(definition.logical_name)
        for schema in (
            ToolSpec(
                wire, definition.description, definition.input_schema
            ).json_schema(),
            OutputSpec(wire, definition.output_schema).json_schema(),
        ):
            objects = [schema, *schema.get("$defs", {}).values()]
            assert all(o["additionalProperties"] is False for o in objects)


def _definition(**overrides: Any) -> ToolDefinition:
    base = _registry().resolve(POSITIONS)
    assert base is not None
    return replace(base, **overrides)


class LooseInput(BaseModel):
    location_id: str


class ScopeInput(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)
    location_id: str
    store_ids: list[str]


@pytest.mark.parametrize(
    "build",
    [
        lambda: (_definition(), _definition()),
        lambda: (_definition(), _definition(version=2)),
        lambda: (_definition(risk_class=RiskClass.D2),),
        lambda: (_definition(risk_class=RiskClass.D3),),
        lambda: (_definition(risk_class="D0"),),
        lambda: (_definition(side_effect=True),),
        lambda: (_definition(retry="once"),),
        lambda: (_definition(idempotency="action_key"),),
        lambda: (_definition(timeout_seconds=0),),
        lambda: (_definition(timeout_seconds=10.5),),
        lambda: (_definition(timeout_seconds=math.nan),),
        lambda: (_definition(permissions=frozenset()),),
        lambda: (_definition(permissions=frozenset({"inventory:read"})),),
        lambda: (_definition(input_schema=LooseInput),),
        lambda: (_definition(output_schema=dict),),
        lambda: (_definition(logical_name="inventory.Get"),),
        lambda: (_definition(version=0),),
        lambda: (_definition(version=True),),
        lambda: [_definition()],
        lambda: (),
    ],
)
def test_invalid_registry_compositions_are_rejected(build: Callable[[], Any]) -> None:
    with pytest.raises(RegistryError):
        ToolRegistry(build())


def test_registry_is_immutable_after_composition() -> None:
    with pytest.raises((AttributeError, TypeError)):
        _registry().definitions += (_definition(),)  # type: ignore[misc]
    with pytest.raises(TypeError):
        _registry()._by_wire["x"] = _definition()  # type: ignore[index]
    assert not any(
        hasattr(_registry(), name) for name in ("register", "add", "remove", "update")
    )


@pytest.mark.parametrize(
    ("scopes", "permissions", "offered"),
    [
        (ALL_SCOPES, ALL_PERMS, WIRES),
        (frozenset({"inventory:read"}), ALL_PERMS, {POSITIONS}),
        (ALL_SCOPES, frozenset({Permission.SALES_READ}), {VELOCITY}),
        (
            frozenset({"inventory:read", "sales:read"}),
            ALL_PERMS,
            {POSITIONS, VELOCITY},
        ),
        (frozenset(), ALL_PERMS, set()),
        (ALL_SCOPES, frozenset(), set()),
    ],
)
def test_only_eligible_tools_are_offered(
    scopes: frozenset[str], permissions: frozenset[Permission], offered: set[str]
) -> None:
    specs = _registry().offered(_identity(scopes), Grant(permissions, STORES))
    assert {spec.name for spec in specs} == offered
    assert _registry().offered(_identity(), None) == ()


def test_offered_tools_work_through_the_model_gateway() -> None:
    specs = _registry().offered(_identity(), Grant(ALL_PERMS, STORES))
    caps = ModelCapabilities(
        adapter_id="scripted",
        model_id="scripted-1",
        capabilities=frozenset({Capability.TEXT, Capability.TOOL_CALLING}),
        max_context_tokens=32_000,
        max_output_tokens=1024,
        external_data_transfer=False,
    )
    raw = RawModelResponse(
        finish_reason="tool_calls",
        tool_calls=(
            RawToolCall(
                "call-1", POSITIONS, '{"location_id":"store-01","sku_id":"sku-01"}'
            ),
        ),
        input_tokens=10,
        output_tokens=5,
    )
    request = ModelRequest(
        request_id="req-1",
        model_id="scripted-1",
        messages=(Message(Role.USER, "store-01 sku-01 stoğu nedir?"),),
        tools=specs,
        token_budget=20_000,
    )
    result = asyncio.run(call_model(ScriptedModel(caps, (ScriptStep(raw),)), request))
    assert isinstance(result, ToolCallsResult)
    dispatched = _dispatch(result.calls[0])
    assert dispatched.output.location_id == "store-01"


# --- successful dispatch -------------------------------------------------------


def test_positions_result_is_typed_scoped_and_evidenced() -> None:
    backend = FakeBackend()
    result = _dispatch(_call(), backend=backend)
    assert isinstance(result.output, PositionOutput)
    assert result.output.model_dump() == {
        "location_id": "store-01",
        "sku_id": "sku-01",
        "on_hand": 40,
        "reserved": 5,
        "available": 35,
        "version": 3,
        "observed_at": "2026-03-15T06:00:00Z",
    }
    assert (result.tool, result.version) == ("inventory.get_positions", 1)
    evidence = result.evidence
    assert (evidence.status, evidence.dispatched) == ("succeeded", True)
    assert evidence.step_id == "step-0001"
    assert len(evidence.result_digest or "") == 64
    assert evidence.source_versions == ("erp_inventory:store-01/sku-01@3",)
    assert backend.calls == [("inventory_position", ("store-01", "sku-01"))]


def test_velocity_is_exact_and_distinguishes_zero_from_unknown() -> None:
    full = _dispatch(_call(VELOCITY)).output
    assert (full.status, full.total_units) == ("complete", 140)
    assert (full.velocity_numerator, full.velocity_denominator) == (10, 1)
    assert (full.window_start, full.window_end) == ("2026-03-01", "2026-03-14")
    assert full.missing_dates == [] and full.observed_days == 14

    zero = FakeBackend(sales_window=lambda loc, sku, d: _sales(loc, sku, d, 0))
    out = _dispatch(_call(VELOCITY), backend=zero).output
    assert (out.status, out.total_units) == ("complete", 0)
    assert (out.velocity_numerator, out.velocity_denominator) == (0, 1)

    gap = FakeBackend(
        sales_window=lambda loc, sku, d: _sales(loc, sku, d, 10, skip=date(2026, 3, 8))
    )
    out = _dispatch(_call(VELOCITY), backend=gap).output
    assert out.status == "insufficient_history"
    assert out.missing_dates == ["2026-03-08"] and out.observed_days == 13
    assert (out.total_units, out.velocity_numerator, out.velocity_denominator) == (
        None,
        None,
        None,
    )


def test_simulation_uses_only_the_server_granted_scope() -> None:
    backend = FakeBackend()
    result = _dispatch(_call(SIMULATE), backend=backend)
    out = result.output
    assert (out.outcome, out.initial_risk_units, out.total_cost_minor) == (
        "full_allocation",
        30,
        3500,
    )
    assert [(ln.donor_location_id, ln.quantity) for ln in out.lines] == [
        ("store-02", 20),
        ("store-03", 10),
    ]
    assert backend.calls == [
        ("simulate_transfer", ("store-01", "sku-01", AS_OF, STORES))
    ]
    assert "synthetic-transfer@1" in " ".join(result.evidence.source_versions)


# --- unknown, not offered, denied ---------------------------------------------


@pytest.mark.parametrize(
    ("wire", "offered"),
    [
        ("inventory__execute_transfer", WIRES),
        ("inventory.get_positions", WIRES),
        ("admin__delete_records", WIRES),
        (POSITIONS, frozenset({VELOCITY})),
        (POSITIONS + "\n", WIRES),
    ],
)
def test_unknown_or_unoffered_tools_never_dispatch(
    wire: str, offered: frozenset[str]
) -> None:
    backend = FakeBackend()
    call = ToolCall(
        "c-1", wire, GetPositionsInput(location_id="store-01", sku_id="sku-01")
    )
    error = _error(call, backend=backend, offered=offered)
    assert error.code is ToolErrorCode.UNKNOWN_TOOL
    assert backend.calls == []
    assert error.evidence is not None and error.evidence.dispatched is False


@pytest.mark.parametrize(
    ("wire", "identity", "policy"),
    [
        (POSITIONS, _identity(), Policy(None)),
        (POSITIONS, _identity(frozenset({"sales:read"})), Policy()),
        (
            POSITIONS,
            _identity(),
            Policy(Grant(frozenset({Permission.SALES_READ}), STORES)),
        ),
        (POSITIONS, _identity(), Policy(Grant(ALL_PERMS, frozenset({"store-02"})))),
        (POSITIONS, _identity(), Policy(Grant(ALL_PERMS, frozenset()))),
        (POSITIONS, _identity(subject="planner-2"), Policy()),
        (
            POSITIONS,
            Identity("https://evil.test.invalid/", "planner", "console", ALL_SCOPES),
            Policy(),
        ),
        (VELOCITY, _identity(frozenset({"inventory:read"})), Policy()),
        (SIMULATE, _identity(frozenset({"inventory:read", "sales:read"})), Policy()),
        (
            SIMULATE,
            _identity(),
            Policy(
                Grant(
                    frozenset({Permission.INVENTORY_READ, Permission.SALES_READ}),
                    STORES,
                )
            ),
        ),
        (SIMULATE, _identity(), Policy(Grant(ALL_PERMS, frozenset({"store-02"})))),
        (
            SIMULATE,
            _identity(),
            Policy(Grant(ALL_PERMS, frozenset(f"store-{i:02d}" for i in range(1, 34)))),
        ),
        (POSITIONS, _identity(frozenset({"inventory:*"})), Policy()),
        (POSITIONS, _identity(frozenset({"INVENTORY:READ"})), Policy()),
    ],
)
def test_authorization_is_default_deny_and_precedes_any_read(
    wire: str, identity: Identity, policy: Policy
) -> None:
    backend = FakeBackend()
    error = _error(_call(wire), identity=identity, policy=policy, backend=backend)
    assert error.code is ToolErrorCode.DENIED
    assert backend.calls == []
    assert error.evidence is not None and error.evidence.dispatched is False


class ExplodingPolicy:
    def grant_for(self, issuer: str, subject: str) -> Grant | None:
        raise RuntimeError("policy store down " + CANARY)


def test_policy_failure_fails_closed_without_leaking() -> None:
    backend = FakeBackend()
    error = _error(_call(), policy=ExplodingPolicy(), backend=backend)
    assert error.code is ToolErrorCode.DENIED and backend.calls == []
    assert error.__context__ is None and CANARY not in repr(error)


def test_grant_change_before_release_withholds_the_result() -> None:
    narrowed = Grant(ALL_PERMS, frozenset({"store-02"}))
    error = _error(_call(), policy=Policy(Grant(ALL_PERMS, STORES), narrowed))
    assert error.code is ToolErrorCode.DENIED
    assert error.evidence is not None and error.evidence.dispatched is True
    assert error.evidence.result_digest is None


def test_signed_tokens_pass_through_the_existing_verifier_boundary(
    signing_key: rsa.RSAPrivateKey,
    make_public_pem: Callable[[rsa.RSAPrivateKey], bytes],
    make_claims: Callable[..., dict[str, Any]],
) -> None:
    verifier = AccessTokenVerifier.from_pem(
        make_public_pem(signing_key), issuer=ISSUER, audience=AUDIENCE
    )

    def token(**claims: Any) -> str:
        return jwt.encode(
            make_claims(sub="planner", **claims),
            signing_key,
            algorithm="RS256",
            headers={"typ": "at+jwt"},
        )

    identity = verifier.verify(token(scope="inventory:read"))
    assert isinstance(_dispatch(_call(), identity=identity).output, PositionOutput)
    narrow = verifier.verify(token(scope="sales:read"))
    assert _error(_call(), identity=narrow).code is ToolErrorCode.DENIED
    now = int(time.time())
    for bad in (
        token(scope="inventory:read", iat=now - 600, exp=now - 300),
        token(scope="inventory:read", aud="https://other.test.invalid"),
    ):
        with pytest.raises(InvalidTokenError):
            verifier.verify(bad)


# --- argument tampering ----------------------------------------------------------


def _constructed() -> Any:
    return GetPositionsInput.model_construct(location_id=1, sku_id="sku-01")


def _copied() -> Any:
    return GetPositionsInput(location_id="store-01", sku_id="sku-01").model_copy(
        update={"store_ids": ["store-09"]}
    )


def _mutated() -> Any:
    value = GetPositionsInput(location_id="store-01", sku_id="sku-01")
    object.__setattr__(value, "location_id", ["store-02"])
    return value


class SubclassInput(GetPositionsInput):
    pass


def _velocity(day: str) -> GetVelocityInput:
    return GetVelocityInput.model_construct(
        location_id="store-01", sku_id="sku-01", as_of_business_date=day
    )


def _simulate(day: str) -> SimulateTransferInput:
    return SimulateTransferInput.model_construct(
        receiver_location_id="store-01", sku_id="sku-01", as_of_business_date=day
    )


@pytest.mark.parametrize(
    "call",
    [
        _call(POSITIONS, _constructed()),
        _call(POSITIONS, _copied()),
        _call(POSITIONS, _mutated()),
        _call(POSITIONS, SubclassInput(location_id="store-01", sku_id="sku-01")),
        _call(
            POSITIONS,
            GetVelocityInput(
                location_id="store-01",
                sku_id="sku-01",
                as_of_business_date="2026-03-15",
            ),
        ),
        _call(POSITIONS, {"location_id": "store-01", "sku_id": "sku-01"}),
        _call(
            POSITIONS,
            GetPositionsInput.model_construct(
                location_id="store-01\n", sku_id="sku-01"
            ),
        ),
        _call(
            POSITIONS,
            GetPositionsInput.model_construct(
                location_id="store-\ud800", sku_id="sku-01"
            ),
        ),
        _call(
            POSITIONS,
            GetPositionsInput.model_construct(location_id="s" * 65, sku_id="sku-01"),
        ),
        _call(
            POSITIONS,
            GetPositionsInput.model_construct(
                location_id="store-01", sku_id="x" * 20_000
            ),
        ),
        _call(VELOCITY, _velocity("2026-02-30")),
        _call(VELOCITY, _velocity("0001-01-05")),
        _call(VELOCITY, _velocity("2026-3-15")),
        _call(SIMULATE, _simulate("9999-12-30")),
        _call(SIMULATE, _simulate("0001-01-01")),
        ToolCall(
            "c" * 65,
            POSITIONS,
            GetPositionsInput(location_id="store-01", sku_id="sku-01"),
        ),
        ToolCall(
            "c-\n1",
            POSITIONS,
            GetPositionsInput(location_id="store-01", sku_id="sku-01"),
        ),
    ],
)
def test_tampered_or_invalid_arguments_never_reach_the_backend(call: Any) -> None:
    backend = FakeBackend()
    error = _error(call, backend=backend)
    assert error.code is ToolErrorCode.INVALID_ARGUMENTS
    assert backend.calls == []


def test_non_tool_call_objects_are_rejected() -> None:
    backend = FakeBackend()
    fake = type("Fake", (), {"call_id": "c-1", "name": POSITIONS})()
    assert _error(fake, backend=backend).code is ToolErrorCode.INVALID_ARGUMENTS
    assert backend.calls == []


@pytest.mark.parametrize(
    "overrides",
    [
        {"identity": "planner"},
        {"policy": None},
        {"step_id": ""},
        {"step_id": "step\n1"},
        {"deadline_seconds": 0},
        {"deadline_seconds": 10.5},
        {"deadline_seconds": math.nan},
        {"deadline_seconds": True},
        {"offered": [POSITIONS]},
    ],
)
def test_invalid_trusted_context_is_rejected(overrides: dict[str, Any]) -> None:
    backend = FakeBackend()
    error = _error(_call(), backend=backend, **overrides)
    assert error.code is ToolErrorCode.INVALID_CONTEXT
    assert backend.calls == []


# --- result validation -------------------------------------------------------------


@pytest.mark.parametrize(
    ("wire", "overrides"),
    [
        (
            POSITIONS,
            {
                "inventory_position": InventoryPosition(
                    "store-02", "sku-01", 1, 0, 1, T0
                )
            },
        ),
        (
            POSITIONS,
            {
                "inventory_position": InventoryPosition(
                    "store-01", "sku-09", 1, 0, 1, T0
                )
            },
        ),
        (POSITIONS, {"inventory_position": {"location_id": "store-01"}}),
        (VELOCITY, {"sales_window": lambda loc, sku, d: _sales("store-02", sku, d, 1)}),
        (VELOCITY, {"sales_window": "not rows"}),
        (
            SIMULATE,
            {"simulate_transfer": _proposal(lines=(_line("store-09", 30, 100),))},
        ),
        (
            SIMULATE,
            {"simulate_transfer": _proposal(lines=(_line("store-01", 30, 100),))},
        ),
        (SIMULATE, {"simulate_transfer": _proposal(receiver="store-02")}),
        (SIMULATE, {"simulate_transfer": _proposal(sku="sku-02")}),
        (SIMULATE, {"simulate_transfer": replace(_proposal(), total_units=99)}),
        (SIMULATE, {"simulate_transfer": replace(_proposal(), total_cost_minor=1)}),
        (
            SIMULATE,
            {
                "simulate_transfer": replace(
                    _proposal(), as_of_business_date=date(2026, 3, 14)
                )
            },
        ),
    ],
)
def test_out_of_scope_or_malformed_results_are_never_released(
    wire: str, overrides: dict[str, Any]
) -> None:
    error = _error(_call(wire), backend=FakeBackend(**overrides))
    assert error.code is ToolErrorCode.INVALID_RESULT
    assert error.evidence is not None and error.evidence.result_digest is None


def test_missing_records_are_a_generic_not_found() -> None:
    for wire, method in (
        (POSITIONS, "inventory_position"),
        (VELOCITY, "sales_window"),
        (SIMULATE, "simulate_transfer"),
    ):
        backend = FakeBackend(**{method: ToolDataNotFound()})
        error = _error(_call(wire), backend=backend)
        assert error.code is ToolErrorCode.NOT_FOUND
        assert len(backend.calls) == 1  # no retry


def test_backend_failures_are_normalized_redacted_and_not_retried() -> None:
    backend = FakeBackend(inventory_position=RuntimeError("SELECT secret " + CANARY))
    error = _error(_call(call_id="call-" + CANARY[:20]), backend=backend)
    assert error.code is ToolErrorCode.DEPENDENCY_FAILURE
    assert len(backend.calls) == 1
    assert error.__context__ is None and error.__cause__ is None
    evidence = error.evidence
    assert evidence is not None
    for text in (
        str(error),
        repr(error),
        repr(evidence),
        json.dumps(evidence.log_fields()),
    ):
        assert CANARY not in text and "SELECT" not in text
    assert "c-1" not in json.dumps(evidence.log_fields())


# --- deadline and cancellation --------------------------------------------------


def test_backend_past_the_deadline_is_a_timeout_without_leaked_tasks() -> None:
    async def scenario() -> tuple[ToolError, int]:
        async def slow(*args: Any) -> Any:
            await asyncio.sleep(5)

        backend = FakeBackend()
        backend.inventory_position = slow  # type: ignore[method-assign]
        with pytest.raises(ToolError) as caught:
            await _dispatch_async(_call(), backend=backend, deadline_seconds=0.05)
        return caught.value, len(asyncio.all_tasks())

    error, tasks = asyncio.run(scenario())
    assert error.code is ToolErrorCode.TIMEOUT and tasks == 1
    assert error.evidence is not None and error.evidence.dispatched is True


def test_expired_deadline_before_dispatch_never_reads() -> None:
    class SlowPolicy(Policy):
        def grant_for(self, issuer: str, subject: str) -> Grant | None:
            time.sleep(0.15)  # controlled blocking pre-dispatch work
            return super().grant_for(issuer, subject)

    backend = FakeBackend()
    error = _error(_call(), policy=SlowPolicy(), backend=backend, deadline_seconds=0.1)
    assert error.code is ToolErrorCode.TIMEOUT and backend.calls == []


def test_late_result_is_never_released() -> None:
    def blocking(location: str, sku: str) -> InventoryPosition:
        time.sleep(0.15)  # blocks the loop past the deadline, then returns
        return InventoryPosition(location, sku, 40, 5, 3, T0)

    backend = FakeBackend(inventory_position=blocking)
    error = _error(_call(), backend=backend, deadline_seconds=0.1)
    assert error.code is ToolErrorCode.TIMEOUT


def test_tool_timeout_caps_the_caller_deadline() -> None:
    assert all(d.timeout_seconds <= 10 for d in _registry().definitions)


def test_cancellation_propagates() -> None:
    async def scenario() -> bool:
        started = asyncio.Event()

        async def hang(*args: Any) -> Any:
            started.set()
            await asyncio.Event().wait()

        backend = FakeBackend()
        backend.inventory_position = hang  # type: ignore[method-assign]
        task = asyncio.create_task(_dispatch_async(_call(), backend=backend))
        done, _ = await asyncio.wait({task}, timeout=2)
        assert not done and started.is_set()  # bounded: never hangs the suite
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return task.cancelled()

    assert asyncio.run(scenario()) is True


# --- evidence ------------------------------------------------------------------------


def test_evidence_projection_is_minimal_and_deterministic() -> None:
    first = _dispatch(_call())
    second = _dispatch(_call(call_id="other-id"))
    assert first.evidence.result_digest == second.evidence.result_digest
    fields = first.evidence.log_fields()
    assert set(fields) == {
        "step_id",
        "tool",
        "version",
        "status",
        "dispatched",
        "duration_seconds",
        "result_digest",
        "digest_encoding",
        "source_versions",
    }
    assert fields["digest_encoding"] == "retailagent-canonical-json-v1"
    denied = _error(_call(), policy=Policy(None))
    assert denied.evidence is not None
    assert denied.evidence.log_fields()["status"] == "denied"
