"""M3-01 model contract, gateway and scripted adapter. Offline only."""

import asyncio
import json
import socket
from typing import Annotated, Any, Literal

import pytest
from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    PlainValidator,
    SkipValidation,
    Strict,
    WithJsonSchema,
    create_model,
    field_validator,
)

from retailagent.models.contract import (
    CONTRACT_VERSION,
    Capability,
    CostStatus,
    ErrorCode,
    FinishReason,
    Message,
    ModelAdapterError,
    ModelCapabilities,
    ModelError,
    ModelRequest,
    OutputSpec,
    RawModelResponse,
    RawToolCall,
    RequestMode,
    Role,
    StructuredResult,
    TextResult,
    ToolCallsResult,
    ToolSpec,
    Usage,
)
from retailagent.models.gateway import call_model, estimate_reservation
from retailagent.models.scripted import ScriptedModel, ScriptStep

CANARY = "sk-canary-4f1c9e"  # must never appear in errors or metadata


class ReadStockArgs(BaseModel):
    """Synthetic read-only-shaped tool arguments (no tool is implemented)."""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)
    location_id: Annotated[str, Field(pattern=r"^store-\d{2}$")]
    sku_id: Annotated[str, Field(pattern=r"^sku-\d{2}$")]


class RiskSummary(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)
    sku_id: Annotated[str, Field(pattern=r"^sku-\d{2}$")]
    risk_units: Annotated[int, Field(ge=0)]
    summary_tr: Annotated[str, Field(min_length=1, max_length=200)]


READ_STOCK = ToolSpec(
    name="read_stock",
    description="Read one synthetic stock position.",
    arguments=ReadStockArgs,
)
SUMMARY = OutputSpec(name="risk_summary", schema=RiskSummary)
ALL_CAPS = frozenset(
    {Capability.TEXT, Capability.TOOL_CALLING, Capability.STRUCTURED_OUTPUT}
)


def _caps(**kw: Any) -> ModelCapabilities:
    values: dict[str, Any] = {
        "adapter_id": "scripted",
        "model_id": "scripted-1",
        "capabilities": ALL_CAPS,
        "max_context_tokens": 8192,
        "max_output_tokens": 1024,
        "external_data_transfer": False,
    }
    values.update(kw)
    return ModelCapabilities(**values)


def _request(**kw: Any) -> ModelRequest:
    values: dict[str, Any] = {
        "request_id": "req-0001",
        "model_id": "scripted-1",
        "messages": (
            Message(Role.SYSTEM, "You summarise synthetic stock risk."),
            Message(Role.USER, "store-01 için sku-01 riski nedir?"),
        ),
        "max_output_tokens": 256,
        "token_budget": 2048,
        "deadline_seconds": 5.0,
    }
    values.update(kw)
    return ModelRequest(**values)


def _text(text: str = "sku-01 için risk 30 birim.", **kw: Any) -> RawModelResponse:
    values: dict[str, Any] = {
        "finish_reason": "stop",
        "text": text,
        "provider_request_id": "prov-1",
        "returned_model": "scripted-1",
        "input_tokens": 40,
        "output_tokens": 12,
    }
    values.update(kw)
    return RawModelResponse(**values)


def _model(*steps: ScriptStep, **caps: Any) -> ScriptedModel:
    return ScriptedModel(_caps(**caps), steps)


def _call(model: Any, request: ModelRequest) -> Any:
    return asyncio.run(call_model(model, request))


def _error(model: Any, request: ModelRequest) -> ModelError:
    with pytest.raises(ModelError) as caught:
        _call(model, request)
    return caught.value


# --- request validation (before any dispatch) ---------------------------------


@pytest.mark.parametrize(
    "overrides",
    [
        {"request_id": ""},
        {"request_id": "x" * 65},
        {"request_id": " req"},
        {"model_id": ""},
        {"messages": ()},
        {"messages": [Message(Role.USER, "hi")]},
        {"messages": (Message(Role.USER, ""),)},
        {"messages": (Message("root", "hi"),)},
        {"messages": (Message(Role.USER, "x" * 32_001),)},
        {"messages": tuple(Message(Role.USER, "hi") for _ in range(65))},
        {"messages": (Message(Role.TOOL, "result"),)},
        {"messages": (Message(Role.USER, "hi", tool_call_id="call-1"),)},
        {"tools": [READ_STOCK]},
        {"tools": (READ_STOCK, READ_STOCK)},
        {"output": "risk_summary"},
        {"max_output_tokens": 0},
        {"max_output_tokens": True},
        {"token_budget": -1},
        {"token_budget": 10**400},
        {"deadline_seconds": 0},
        {"deadline_seconds": float("nan")},
        {"deadline_seconds": float("inf")},
        {"deadline_seconds": 10**400},
        {"deadline_seconds": True},
        {"external_transfer_approved": "yes"},
    ],
    ids=lambda o: f"{next(iter(o))}",
)
def test_invalid_requests_are_rejected_at_construction(
    overrides: dict[str, Any],
) -> None:
    with pytest.raises(ModelError) as caught:
        _request(**overrides)
    assert caught.value.code is ErrorCode.INVALID_REQUEST
    assert caught.value.retryable is False


class LooseArgs(BaseModel):
    location_id: str


@pytest.mark.parametrize(
    "spec",
    [
        lambda: ToolSpec("Read Stock", "bad name", ReadStockArgs),
        lambda: ToolSpec("read_stock", "", ReadStockArgs),
        lambda: ToolSpec("read_stock", "loose schema", LooseArgs),
        lambda: ToolSpec("read_stock", "not a model", dict),
        lambda: OutputSpec("risk summary", RiskSummary),
        lambda: OutputSpec("risk_summary", LooseArgs),
    ],
)
def test_trusted_specs_must_be_strict_closed_models(spec: Any) -> None:
    with pytest.raises(ModelError) as caught:
        spec()
    assert caught.value.code is ErrorCode.INVALID_REQUEST


def test_request_is_immutable_and_mode_is_derived() -> None:
    request = _request(tools=(READ_STOCK,))
    assert request.mode is RequestMode.TOOLS
    assert _request(output=SUMMARY).mode is RequestMode.STRUCTURED
    assert _request().mode is RequestMode.TEXT
    with pytest.raises(AttributeError):
        request.model_id = "other"  # type: ignore[misc]


def test_schemas_are_derived_from_the_local_models() -> None:
    schema = READ_STOCK.json_schema()
    assert schema["additionalProperties"] is False
    assert set(schema["required"]) == {"location_id", "sku_id"}
    assert SUMMARY.json_schema()["properties"]["risk_units"]["minimum"] == 0


# --- capabilities --------------------------------------------------------------


@pytest.mark.parametrize(
    ("request_kw", "caps_kw", "code"),
    [
        (
            {"tools": (READ_STOCK,)},
            {"capabilities": frozenset({Capability.TEXT})},
            ErrorCode.UNSUPPORTED_CAPABILITY,
        ),
        (
            {"output": SUMMARY},
            {"capabilities": frozenset({Capability.TEXT})},
            ErrorCode.UNSUPPORTED_CAPABILITY,
        ),
        (
            {},
            {"capabilities": frozenset({Capability.TOOL_CALLING})},
            ErrorCode.UNSUPPORTED_CAPABILITY,
        ),
        ({"model_id": "other-model"}, {}, ErrorCode.UNSUPPORTED_CAPABILITY),
        (
            {"max_output_tokens": 2000, "token_budget": 4000},
            {},
            ErrorCode.UNSUPPORTED_CAPABILITY,
        ),
        ({}, {"external_data_transfer": True}, ErrorCode.DATA_TRANSFER_NOT_APPROVED),
    ],
)
def test_unsupported_requests_never_reach_the_adapter(
    request_kw: dict[str, Any], caps_kw: dict[str, Any], code: ErrorCode
) -> None:
    model = _model(ScriptStep(_text()), **caps_kw)
    assert _error(model, _request(**request_kw)).code is code
    assert model.calls == 0


def test_approved_external_transfer_is_allowed() -> None:
    model = _model(ScriptStep(_text()), external_data_transfer=True)
    result = _call(model, _request(external_transfer_approved=True))
    assert isinstance(result, TextResult)


def test_capability_declaration_is_validated() -> None:
    with pytest.raises(ModelError):
        _caps(capabilities={Capability.TEXT})
    with pytest.raises(ModelError):
        _caps(capabilities=frozenset({Capability.TEXT, Capability.STREAMING}))
    with pytest.raises(ModelError):
        _caps(max_output_tokens=0)


# --- successful normalized results --------------------------------------------


def test_text_result_with_metadata_and_reconciled_usage() -> None:
    model = _model(ScriptStep(_text(), expect_mode=RequestMode.TEXT))
    result = _call(model, _request())
    assert isinstance(result, TextResult)
    assert result.text == "sku-01 için risk 30 birim."
    meta = result.metadata
    assert meta.contract_version == CONTRACT_VERSION
    assert (meta.request_id, meta.adapter_id) == ("req-0001", "scripted")
    assert (meta.requested_model, meta.returned_model) == ("scripted-1", "scripted-1")
    assert meta.provider_request_id == "prov-1"
    assert meta.finish_reason is FinishReason.STOP
    assert meta.usage == Usage(input_tokens=40, output_tokens=12)
    assert meta.usage_reconciled is True
    assert meta.reserved_tokens == estimate_reservation(_request())
    assert meta.cost is CostStatus.ZERO_OFFLINE
    assert meta.elapsed_seconds >= 0


def test_structured_result_is_validated_locally() -> None:
    payload = json.dumps(
        {"sku_id": "sku-01", "risk_units": 30, "summary_tr": "Risk 30 birim."},
        ensure_ascii=False,
    )
    model = _model(
        ScriptStep(
            _text(text=None, structured_json=payload),
            expect_mode=RequestMode.STRUCTURED,
        )
    )
    result = _call(model, _request(output=SUMMARY))
    assert isinstance(result, StructuredResult)
    assert result.value == RiskSummary(
        sku_id="sku-01", risk_units=30, summary_tr="Risk 30 birim."
    )


def test_tool_call_request_is_validated_but_never_executed() -> None:
    calls = (
        RawToolCall(
            "call-1", "read_stock", '{"location_id":"store-01","sku_id":"sku-01"}'
        ),
        RawToolCall(
            "call-2", "read_stock", '{"location_id":"store-02","sku_id":"sku-01"}'
        ),
    )
    model = _model(
        ScriptStep(
            _text(text=None, finish_reason="tool_calls", tool_calls=calls),
            expect_mode=RequestMode.TOOLS,
        )
    )
    result = _call(model, _request(tools=(READ_STOCK,)))
    assert isinstance(result, ToolCallsResult)
    assert [(c.call_id, c.name) for c in result.calls] == [
        ("call-1", "read_stock"),
        ("call-2", "read_stock"),
    ]
    assert result.calls[0].arguments == ReadStockArgs(
        location_id="store-01", sku_id="sku-01"
    )
    assert result.metadata.finish_reason is FinishReason.TOOL_CALLS


def test_text_answer_is_allowed_when_tools_are_offered() -> None:
    model = _model(ScriptStep(_text()))
    assert isinstance(_call(model, _request(tools=(READ_STOCK,))), TextResult)


# --- malformed or incompatible responses --------------------------------------


def _tool_response(*calls: RawToolCall) -> RawModelResponse:
    return _text(text=None, finish_reason="tool_calls", tool_calls=calls)


GOOD_ARGS = '{"location_id":"store-01","sku_id":"sku-01"}'


@pytest.mark.parametrize(
    "calls",
    [
        (RawToolCall("call-1", "write_stock", GOOD_ARGS),),
        (
            RawToolCall("call-1", "read_stock", GOOD_ARGS),
            RawToolCall("call-1", "read_stock", GOOD_ARGS),
        ),
        (RawToolCall("", "read_stock", GOOD_ARGS),),
        (RawToolCall("c" * 65, "read_stock", GOOD_ARGS),),
        (RawToolCall("call-1", "read_stock", '{"location_id":"store-01"}'),),
        (
            RawToolCall(
                "call-1",
                "read_stock",
                '{"location_id":"store-01","sku_id":"sku-01","actor":"admin"}',
            ),
        ),
        (RawToolCall("call-1", "read_stock", '{"location_id":1,"sku_id":"sku-01"}'),),
        (
            RawToolCall(
                "call-1", "read_stock", '{"location_id":"store-01","sku_id":"sku-01"'
            ),
        ),
        (
            RawToolCall(
                "call-1",
                "read_stock",
                '{"location_id":"store-01","sku_id":"sku-01","sku_id":"sku-02"}',
            ),
        ),
        (RawToolCall("call-1", "read_stock", '["store-01","sku-01"]'),),
        (
            RawToolCall(
                "call-1", "read_stock", '{"location_id":"store-01","sku_id":NaN}'
            ),
        ),
        (RawToolCall("call-1", "read_stock", "[" * 40 + "]" * 40),),
        (RawToolCall("call-1", "read_stock", " " * 20_000 + GOOD_ARGS),),
        (RawToolCall("call-1", "read_stock", {"location_id": "store-01"}),),
        tuple(RawToolCall(f"call-{i}", "read_stock", GOOD_ARGS) for i in range(9)),
        (),
    ],
    ids=[
        "unknown-tool",
        "duplicate-id",
        "empty-id",
        "long-id",
        "missing-field",
        "extra-field",
        "wrong-type",
        "malformed-json",
        "duplicate-key",
        "not-object",
        "nan",
        "deep",
        "oversize",
        "not-a-string",
        "too-many",
        "empty",
    ],
)
def test_invalid_tool_calls_are_rejected(calls: tuple[RawToolCall, ...]) -> None:
    model = _model(ScriptStep(_tool_response(*calls)))
    error = _error(model, _request(tools=(READ_STOCK,)))
    assert error.code is ErrorCode.INVALID_RESPONSE
    assert error.metadata is not None and error.metadata.usage_reconciled is True


@pytest.mark.parametrize(
    "structured",
    [
        '{"sku_id":"sku-01","risk_units":"30","summary_tr":"x"}',
        '{"sku_id":"sku-01","risk_units":true,"summary_tr":"x"}',
        '{"sku_id":"sku-01","risk_units":30.0,"summary_tr":"x"}',
        '{"sku_id":"sku-01","risk_units":-1,"summary_tr":"x"}',
        '{"sku_id":"sku-01","risk_units":30,"summary_tr":"x","extra":1}',
        '{"sku_id":"sku-01","risk_units":Infinity,"summary_tr":"x"}',
        "not json",
    ],
)
def test_invalid_structured_output_is_rejected(structured: str) -> None:
    model = _model(ScriptStep(_text(text=None, structured_json=structured)))
    assert _error(model, _request(output=SUMMARY)).code is ErrorCode.INVALID_RESPONSE


@pytest.mark.parametrize(
    ("raw", "request_kw", "code"),
    [
        (_text(text=""), {}, ErrorCode.INVALID_RESPONSE),
        (_text(text=None), {}, ErrorCode.INVALID_RESPONSE),
        (_text(finish_reason="done"), {}, ErrorCode.INVALID_RESPONSE),
        (_text(finish_reason=FinishReason.ERROR), {}, ErrorCode.PROVIDER_FAILURE),
        (_text(finish_reason="length"), {}, ErrorCode.TRUNCATED),
        (_text(finish_reason="refusal", text="I cannot help."), {}, ErrorCode.REFUSED),
        (
            _text(
                finish_reason="refusal",
                tool_calls=(RawToolCall("c", "read_stock", GOOD_ARGS),),
            ),
            {"tools": (READ_STOCK,)},
            ErrorCode.INVALID_RESPONSE,
        ),
        (
            _text(
                finish_reason="length",
                tool_calls=(RawToolCall("c", "read_stock", GOOD_ARGS),),
            ),
            {"tools": (READ_STOCK,)},
            ErrorCode.INVALID_RESPONSE,
        ),
        (
            _text(tool_calls=(RawToolCall("c", "read_stock", GOOD_ARGS),)),
            {"tools": (READ_STOCK,)},
            ErrorCode.INVALID_RESPONSE,
        ),
        (
            _text(
                finish_reason="tool_calls",
                tool_calls=(RawToolCall("c", "read_stock", GOOD_ARGS),),
            ),
            {},
            ErrorCode.INVALID_RESPONSE,
        ),
        (_text(structured_json='{"sku_id":"sku-01"}'), {}, ErrorCode.INVALID_RESPONSE),
        (_text(), {"output": SUMMARY}, ErrorCode.INVALID_RESPONSE),
        (_text(text="x" * 70_000), {}, ErrorCode.INVALID_RESPONSE),
        ("not a response", {}, ErrorCode.INVALID_RESPONSE),
    ],
    ids=[
        "empty-text",
        "no-content",
        "unknown-finish",
        "provider-error",
        "truncated",
        "refusal",
        "refusal-with-tools",
        "length-with-tools",
        "stop-with-tools",
        "tools-not-offered",
        "structured-not-requested",
        "text-instead-of-structured",
        "oversize-text",
        "wrong-type",
    ],
)
def test_incompatible_results_are_normalized(
    raw: Any, request_kw: dict[str, Any], code: ErrorCode
) -> None:
    model = _model(ScriptStep(raw))
    assert _error(model, _request(**request_kw)).code is code


@pytest.mark.parametrize(
    "overrides",
    [
        {"input_tokens": -1},
        {"input_tokens": True},
        {"input_tokens": 1.5},
        {"input_tokens": 40, "output_tokens": None},
        {"output_tokens": 10**12},
        {"provider_request_id": "bad\nid"},
        {"provider_request_id": "p" * 129},
        {"returned_model": ""},
        {"returned_model": 7},
    ],
    ids=lambda o: ",".join(f"{k}={v!r}"[:24] for k, v in o.items()),
)
def test_invalid_metadata_is_rejected(overrides: dict[str, Any]) -> None:
    model = _model(ScriptStep(_text(**overrides)))
    assert _error(model, _request()).code is ErrorCode.INVALID_RESPONSE


# --- budget --------------------------------------------------------------------


def test_reservation_is_synthetic_and_bounded() -> None:
    small = estimate_reservation(_request())
    large = estimate_reservation(_request(messages=(Message(Role.USER, "x" * 4000),)))
    assert type(small) is int and small > 256
    assert large > small


def test_insufficient_budget_is_denied_before_dispatch() -> None:
    model = _model(ScriptStep(_text()))
    request = _request(token_budget=estimate_reservation(_request()) - 1)
    error = _error(model, request)
    assert error.code is ErrorCode.BUDGET_DENIED
    assert model.calls == 0


def test_reported_usage_over_budget_is_an_overrun() -> None:
    request = _request(token_budget=estimate_reservation(_request()))
    model = _model(ScriptStep(_text(input_tokens=5000, output_tokens=12)))
    error = _error(model, request)
    assert error.code is ErrorCode.BUDGET_EXCEEDED
    assert error.metadata is not None
    assert error.metadata.usage == Usage(input_tokens=5000, output_tokens=12)
    assert model.calls == 1  # no retry


def test_output_above_the_requested_limit_is_an_overrun() -> None:
    model = _model(ScriptStep(_text(output_tokens=257)))
    assert _error(model, _request()).code is ErrorCode.BUDGET_EXCEEDED


def test_unknown_usage_stays_unknown() -> None:
    model = _model(ScriptStep(_text(input_tokens=None, output_tokens=None)))
    result = _call(model, _request())
    assert result.metadata.usage is None
    assert result.metadata.usage_reconciled is False
    assert result.metadata.reserved_tokens > 0


def test_zero_usage_is_known_not_unknown() -> None:
    model = _model(ScriptStep(_text(input_tokens=0, output_tokens=0)))
    meta = _call(model, _request()).metadata
    assert meta.usage == Usage(0, 0) and meta.usage_reconciled is True


# --- deadline and cancellation -------------------------------------------------


def test_deadline_during_the_adapter_call_is_a_timeout() -> None:
    async def scenario() -> tuple[ModelError, int]:
        never = asyncio.Event()
        model = _model(ScriptStep(_text(), release=never))
        with pytest.raises(ModelError) as caught:
            await call_model(model, _request(deadline_seconds=0.05))
        return caught.value, len(asyncio.all_tasks())

    error, tasks = asyncio.run(scenario())
    assert error.code is ErrorCode.TIMEOUT and error.retryable is True
    assert tasks == 1  # only the test task: nothing leaked


def test_adapter_raised_timeout_is_a_provider_timeout() -> None:
    model = _model(ScriptStep(TimeoutError("upstream " + CANARY)))
    error = _error(model, _request())
    assert error.code is ErrorCode.PROVIDER_TIMEOUT
    assert CANARY not in repr(error) and CANARY not in str(error)


def test_external_cancellation_propagates() -> None:
    async def scenario() -> bool:
        never = asyncio.Event()
        model = _model(ScriptStep(_text(), release=never))
        task = asyncio.create_task(call_model(model, _request()))
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return task.cancelled()

    assert asyncio.run(scenario()) is True


def test_late_response_after_the_deadline_is_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import time as time_module

    class SlowSync:
        """Adapter that blocks the loop past the deadline, then returns."""

        capabilities = _caps()
        calls = 0

        async def generate(self, request: ModelRequest) -> RawModelResponse:
            self.calls += 1
            time_module.sleep(0.15)
            return _text()

    assert _error(SlowSync(), _request(deadline_seconds=0.1)).code is ErrorCode.TIMEOUT


# --- adapter failures and redaction --------------------------------------------


@pytest.mark.parametrize(
    ("failure", "code", "retryable"),
    [
        (ModelAdapterError(ErrorCode.RATE_LIMITED), ErrorCode.RATE_LIMITED, True),
        (ModelAdapterError(ErrorCode.TRANSIENT), ErrorCode.TRANSIENT, True),
        (RuntimeError("boom " + CANARY), ErrorCode.PROVIDER_FAILURE, False),
        (ValueError(CANARY), ErrorCode.PROVIDER_FAILURE, False),
    ],
)
def test_adapter_failures_are_normalized_and_redacted(
    failure: BaseException, code: ErrorCode, retryable: bool
) -> None:
    model = _model(ScriptStep(failure))
    request = _request(
        messages=(Message(Role.USER, f"secret {CANARY}"),),
    )
    error = _error(model, request)
    assert (error.code, error.retryable) == (code, retryable)
    assert error.__cause__ is None and error.__suppress_context__
    for text in (
        str(error),
        repr(error),
        repr(error.metadata),
        *getattr(error, "__notes__", []),
    ):
        assert CANARY not in text
    assert model.calls == 1  # no automatic retry


def test_invalid_response_errors_do_not_echo_content() -> None:
    model = _model(ScriptStep(_text(text=None, structured_json=f'{{"x":"{CANARY}"}}')))
    error = _error(model, _request(output=SUMMARY))
    assert CANARY not in str(error) and CANARY not in repr(error)


# --- scripted adapter ----------------------------------------------------------


def test_script_runs_in_order_then_fails_closed_when_exhausted() -> None:
    model = _model(ScriptStep(_text("bir")), ScriptStep(_text("two")))
    assert _call(model, _request()).text == "bir"
    assert _call(model, _request(request_id="req-0002")).text == "two"
    assert (
        _error(model, _request(request_id="req-0003")).code
        is ErrorCode.SCRIPT_EXHAUSTED
    )
    assert model.remaining == 0


def test_script_mismatch_fails_closed() -> None:
    model = _model(ScriptStep(_text(), expect_mode=RequestMode.STRUCTURED))
    assert _error(model, _request()).code is ErrorCode.SCRIPT_MISMATCH
    other = _model(ScriptStep(_text(), expect_request_id="req-9999"))
    assert _error(other, _request()).code is ErrorCode.SCRIPT_MISMATCH


def test_script_instances_are_independent() -> None:
    first = _model(ScriptStep(_text("a")))
    second = _model(ScriptStep(_text("b")))
    assert _call(first, _request()).text == "a"
    assert _call(second, _request()).text == "b"


def test_concurrent_use_of_one_script_is_rejected() -> None:
    async def scenario() -> list[Any]:
        gate = asyncio.Event()
        model = _model(ScriptStep(_text("a"), release=gate), ScriptStep(_text("b")))
        first = asyncio.create_task(call_model(model, _request()))
        await asyncio.sleep(0)
        second = asyncio.create_task(call_model(model, _request(request_id="req-0002")))
        await asyncio.sleep(0)
        gate.set()
        return await asyncio.gather(first, second, return_exceptions=True)

    first, second = asyncio.run(scenario())
    assert isinstance(first, TextResult)
    assert isinstance(second, ModelError) and second.code is ErrorCode.SCRIPT_MISMATCH


def test_steps_are_validated() -> None:
    with pytest.raises(ModelError):
        ScriptedModel(_caps(), [ScriptStep(_text())])  # list, not tuple
    with pytest.raises(ModelError):
        ScriptedModel(_caps(), (object(),))


# --- offline guarantees ----------------------------------------------------------


def test_no_network_or_provider_sdk(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("network access attempted")

    async def scenario() -> object:
        # Patched after the event loop exists, only around the model call.
        monkeypatch.setattr(socket, "create_connection", refuse)
        monkeypatch.setattr(socket.socket, "connect", refuse)
        monkeypatch.setattr(socket, "getaddrinfo", refuse)
        try:
            return await call_model(_model(ScriptStep(_text())), _request())
        finally:
            monkeypatch.undo()

    assert isinstance(asyncio.run(scenario()), TextResult)
    import retailagent.models.contract as contract
    import retailagent.models.gateway as gateway
    import retailagent.models.scripted as scripted

    banned = (
        "openai",
        "anthropic",
        "httpx",
        "requests",
        "socket",
        "langgraph",
        "urllib",
    )
    for module in (contract, gateway, scripted):
        source = open(module.__file__, encoding="utf-8").read()  # noqa: PTH123
        for name in banned:
            assert f"import {name}" not in source and f"from {name}" not in source


# --- review 6193173697 regressions ---------------------------------------------
# F-M301-01: strict, closed schema subset (nested models included).


class LooseChild(BaseModel):
    x: int


class IgnoringChild(BaseModel):
    model_config = ConfigDict(strict=True, extra="ignore")
    x: int


class ClosedChild(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)
    x: int


class ClosedParentOfLoose(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    inner: LooseChild


class NestedArgs(BaseModel):
    """Supported: nested closed model, list of closed models, optional scalar."""

    model_config = ConfigDict(
        strict=True, extra="forbid", frozen=True, validate_default=True
    )
    child: ClosedChild
    items: list[ClosedChild]
    label: str | None = None
    ratio: float = 0.0
    kind: Literal["a", "b"] = "a"
    flag: bool = False


def _closed(name: str, **fields: Any) -> type[BaseModel]:
    return create_model(  # type: ignore[call-overload, no-any-return]
        name, __config__=ConfigDict(strict=True, extra="forbid"), **fields
    )


class WithValidator(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    x: int

    @field_validator("x", mode="before")
    @classmethod
    def coerce(cls, value: object) -> object:
        return int(value)  # type: ignore[call-overload]


UNSUPPORTED_SCHEMAS = [
    _closed("NestedLoose", child=(LooseChild, ...)),
    _closed("NestedIgnoring", child=(IgnoringChild, ...)),
    _closed("GrandchildLoose", child=(ClosedParentOfLoose, ...)),
    _closed("ListOfLoose", items=(list[LooseChild], ...)),
    _closed("AnyField", x=(Any, ...)),
    _closed("OpenMapping", x=(dict[str, int], ...)),
    _closed("ScalarUnion", x=(int | str, ...)),
    _closed("NonStrictOverride", x=(Annotated[int, Field(strict=False)], ...)),
    _closed("LaxOverride", x=(Annotated[int, Strict(False)], ...)),
    WithValidator,
    _closed("BeforeOverride", x=(Annotated[int, BeforeValidator(int)], ...)),
    _closed("PlainOverride", x=(Annotated[int, PlainValidator(lambda v: v)], ...)),
    _closed("SkipOverride", x=(SkipValidation[int], ...)),
    _closed(
        "SchemaOverride", x=(Annotated[int, WithJsonSchema({"type": "string"})], ...)
    ),
    _closed(
        "FieldSchemaExtra", x=(Annotated[int, Field(json_schema_extra={"a": 1})], ...)
    ),
    _closed("NestedAnnotatedList", x=(list[Annotated[int, BeforeValidator(int)]], ...)),
    create_model(  # type: ignore[call-overload]
        "ConfigSchemaExtra",
        __config__=ConfigDict(strict=True, extra="forbid", json_schema_extra={"a": 1}),
        x=(int, ...),
    ),
]


@pytest.mark.parametrize("schema", UNSUPPORTED_SCHEMAS)
@pytest.mark.parametrize("kind", ["tool", "output"])
def test_unsupported_or_permissive_schemas_are_rejected(
    schema: type[BaseModel], kind: str
) -> None:
    with pytest.raises(ModelError) as caught:
        if kind == "tool":
            ToolSpec("read_stock", "Read one position.", schema)
        else:
            OutputSpec("risk_summary", schema)
    assert caught.value.code is ErrorCode.INVALID_REQUEST


def test_offered_nested_schema_is_closed_at_every_level() -> None:
    for schema in (
        ToolSpec("nested", "Nested arguments.", NestedArgs).json_schema(),
        OutputSpec("nested", NestedArgs).json_schema(),
    ):
        objects = [schema, *schema["$defs"].values()]
        assert all(o["additionalProperties"] is False for o in objects)


_NESTED_OK = {"child": {"x": 1}, "items": [{"x": 2}], "ratio": 0.5}


@pytest.mark.parametrize(
    "payload",
    [
        {"child": {"x": 1, "actor": "admin"}, "items": []},
        {"child": {"x": 1}, "items": [{"x": 2, "scope": "all"}]},
        {"child": {"x": "1"}, "items": []},
        {"child": {"x": 1}, "items": [], "kind": "c"},
    ],
)
def test_nested_unknown_or_invalid_fields_are_never_accepted(
    payload: dict[str, Any],
) -> None:
    tool = ToolSpec("nested", "Nested arguments.", NestedArgs)
    tool_model = _model(
        ScriptStep(_tool_response(RawToolCall("c-1", "nested", json.dumps(payload))))
    )
    assert _error(tool_model, _request(tools=(tool,))).code is (
        ErrorCode.INVALID_RESPONSE
    )
    output = OutputSpec("nested", NestedArgs)
    out_model = _model(
        ScriptStep(_text(text=None, structured_json=json.dumps(payload)))
    )
    assert _error(out_model, _request(output=output)).code is (
        ErrorCode.INVALID_RESPONSE
    )


def test_supported_nested_schema_validates_in_both_modes() -> None:
    tool = ToolSpec("nested", "Nested arguments.", NestedArgs)
    text = json.dumps(_NESTED_OK)
    result = _call(
        _model(ScriptStep(_tool_response(RawToolCall("c-1", "nested", text)))),
        _request(tools=(tool,)),
    )
    assert result.calls[0].arguments.child == ClosedChild(x=1)
    output = OutputSpec("nested", NestedArgs)
    value = _call(
        _model(ScriptStep(_text(text=None, structured_json=text))),
        _request(output=output),
    ).value
    assert value.items == [ClosedChild(x=2)] and value.ratio == 0.5


# F-M301-02: encoding, nonfinite numbers, exact names, schema-generation errors.

LONE = "\ud800"


@pytest.mark.parametrize(
    "build",
    [
        lambda: _request(messages=(Message(Role.USER, "risk " + LONE),)),
        lambda: _request(request_id="req-" + LONE),
        lambda: _request(
            messages=(
                Message(Role.USER, "hi"),
                Message(Role.TOOL, "ok", tool_call_id="c-" + LONE),
            )
        ),
        lambda: ToolSpec("read_stock", "Read " + LONE, ReadStockArgs),
        lambda: ToolSpec("read_stock\n", "Read one position.", ReadStockArgs),
        lambda: OutputSpec("risk_summary\n", RiskSummary),
    ],
)
def test_invalid_unicode_and_inexact_names_are_invalid_requests(build: Any) -> None:
    with pytest.raises(ModelError) as caught:
        build()
    assert caught.value.code is ErrorCode.INVALID_REQUEST


class FloatOut(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", validate_default=True)
    ratio: float
    name: str = "x"


FLOAT_OUT = OutputSpec("ratio_out", FloatOut)
FLOAT_TOOL = ToolSpec("ratio_tool", "Ratio arguments.", FloatOut)


@pytest.mark.parametrize(
    "payload",
    [
        '{"ratio": 1e999}',
        '{"ratio": -1e999}',
        '{"ratio": 0.5, "name": "\\ud800"}',
        '{"ratio": 0.5, "\\udfff": 1}',
        '{"ratio": 0.5, "name": "' + LONE + '"}',
    ],
)
def test_nonfinite_and_surrogate_json_is_an_invalid_response(payload: str) -> None:
    out = _model(ScriptStep(_text(text=None, structured_json=payload)))
    assert _error(out, _request(output=FLOAT_OUT)).code is ErrorCode.INVALID_RESPONSE
    tool = _model(ScriptStep(_tool_response(RawToolCall("c-1", "ratio_tool", payload))))
    error = _error(tool, _request(tools=(FLOAT_TOOL,)))
    assert error.code is ErrorCode.INVALID_RESPONSE


@pytest.mark.parametrize(
    "overrides",
    [
        {"text": "risk " + LONE},
        {"provider_request_id": "prov-" + LONE},
        {"returned_model": "m-" + LONE},
    ],
)
def test_invalid_unicode_in_raw_output_is_an_invalid_response(
    overrides: dict[str, Any],
) -> None:
    model = _model(ScriptStep(_text(**overrides)))
    assert _error(model, _request()).code is ErrorCode.INVALID_RESPONSE


def test_float_schema_accepts_finite_values() -> None:
    model = _model(ScriptStep(_text(text=None, structured_json='{"ratio": 1e300}')))
    assert _call(model, _request(output=FLOAT_OUT)).value.ratio == 1e300


class ExplodingSchema(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    x: int

    @classmethod
    def model_json_schema(cls, *args: Any, **kwargs: Any) -> dict[str, Any]:
        raise RuntimeError("schema failure " + CANARY)


@pytest.mark.parametrize(
    "build",
    [
        lambda: ToolSpec("boom", "Exploding schema.", ExplodingSchema),
        lambda: OutputSpec("boom", ExplodingSchema),
    ],
)
def test_schema_generation_failure_is_a_safe_invalid_request(build: Any) -> None:
    with pytest.raises(ModelError) as caught:
        build()
    error = caught.value
    assert error.code is ErrorCode.INVALID_REQUEST
    assert error.__context__ is None and error.__cause__ is None
    assert CANARY not in str(error) and CANARY not in repr(error)


# F-M301-03: whole-call deadline.


def test_deadline_expired_before_dispatch_never_calls_the_adapter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import time as time_module

    import retailagent.models.gateway as gateway

    original = gateway.estimate_reservation

    def slow_estimate(request: ModelRequest) -> int:
        time_module.sleep(0.15)  # controlled blocking pre-dispatch work
        return original(request)

    monkeypatch.setattr(gateway, "estimate_reservation", slow_estimate)
    model = _model(ScriptStep(_text()))
    error = _error(model, _request(deadline_seconds=0.1))
    assert error.code is ErrorCode.TIMEOUT
    assert model.calls == 0


@pytest.mark.parametrize("mode", ["text", "structured", "tools"])
def test_no_successful_result_after_late_validation(
    monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    import time as time_module

    import retailagent.models.gateway as gateway

    original = gateway._interpret

    def slow_interpret(*args: Any) -> Any:
        result = original(*args)
        time_module.sleep(0.15)  # validation completes past the deadline
        return result

    monkeypatch.setattr(gateway, "_interpret", slow_interpret)
    payload = '{"sku_id":"sku-01","risk_units":3,"summary_tr":"ok"}'
    args = '{"location_id":"store-01","sku_id":"sku-01"}'
    response, request = {
        "text": (_text(), _request(deadline_seconds=0.1)),
        "structured": (
            _text(text=None, structured_json=payload),
            _request(output=SUMMARY, deadline_seconds=0.1),
        ),
        "tools": (
            _tool_response(RawToolCall("c-1", "read_stock", args)),
            _request(tools=(READ_STOCK,), deadline_seconds=0.1),
        ),
    }[mode]
    error = _error(_model(ScriptStep(response)), request)
    assert error.code is ErrorCode.TIMEOUT
    assert error.metadata is not None
    assert error.metadata.elapsed_seconds >= 0.1


def test_elapsed_time_is_measured_from_gateway_entry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import time as time_module

    import retailagent.models.gateway as gateway

    original = gateway.estimate_reservation

    def slow_estimate(request: ModelRequest) -> int:
        time_module.sleep(0.05)
        return original(request)

    monkeypatch.setattr(gateway, "estimate_reservation", slow_estimate)
    result = _call(_model(ScriptStep(_text())), _request(deadline_seconds=5.0))
    assert result.metadata.elapsed_seconds >= 0.05


# F-M301-04: reservation coverage, size limits, context semantics, metadata.


def test_reservation_counts_tool_names_descriptions_and_call_ids() -> None:
    short = ToolSpec("read_stock", "Read.", ReadStockArgs)
    long_ = ToolSpec("read_stock", "R" * 1024, ReadStockArgs)
    assert (
        estimate_reservation(_request(tools=(long_,)))
        - estimate_reservation(_request(tools=(short,)))
        >= 1019 // 4
    )
    named = ToolSpec("r" * 64, "Read.", ReadStockArgs)
    assert estimate_reservation(_request(tools=(named,))) > estimate_reservation(
        _request(tools=(short,))
    )
    base = (Message(Role.USER, "hi"),)
    short_id = _request(messages=(*base, Message(Role.TOOL, "ok", tool_call_id="c")))
    long_id = _request(
        messages=(*base, Message(Role.TOOL, "ok", tool_call_id="c" * 64))
    )
    assert estimate_reservation(long_id) > estimate_reservation(short_id)
    out_short = OutputSpec("o", RiskSummary)
    out_long = OutputSpec("o" * 64, RiskSummary)
    assert estimate_reservation(_request(output=out_long)) > estimate_reservation(
        _request(output=out_short)
    )


def test_oversized_schema_is_rejected() -> None:
    big = _closed("BigSchema", **{f"field_{i:04d}": (int, ...) for i in range(400)})
    with pytest.raises(ModelError) as caught:
        OutputSpec("big", big)
    assert caught.value.code is ErrorCode.INVALID_REQUEST
    with pytest.raises(ModelError):
        ToolSpec("big", "Big schema.", big)


def test_aggregate_request_size_is_bounded() -> None:
    # 256 000 characters (within the character cap) but 512 000 UTF-8 bytes.
    messages = tuple(Message(Role.USER, "ğ" * 32_000) for _ in range(8))
    with pytest.raises(ModelError) as caught:
        _request(messages=messages)
    assert caught.value.code is ErrorCode.INVALID_REQUEST


def test_context_limit_covers_input_and_output() -> None:
    reserved = estimate_reservation(_request())
    fits = _model(ScriptStep(_text()), max_context_tokens=reserved)
    assert isinstance(_call(fits, _request()), TextResult)
    over = _model(ScriptStep(_text()), max_context_tokens=reserved - 1)
    assert _error(over, _request()).code is ErrorCode.UNSUPPORTED_CAPABILITY
    assert over.calls == 0


def test_reported_usage_above_the_context_window_is_an_overrun() -> None:
    reserved = estimate_reservation(_request(token_budget=100_000))
    model = _model(
        ScriptStep(_text(input_tokens=reserved, output_tokens=1)),
        max_context_tokens=reserved,
    )
    error = _error(model, _request(token_budget=100_000))
    assert error.code is ErrorCode.BUDGET_EXCEEDED
    assert error.metadata is not None and error.metadata.usage is not None


def _assert_dispatched_unknown(error: ModelError, reserved: int) -> None:
    meta = error.metadata
    assert meta is not None
    assert meta.reserved_tokens == reserved
    assert meta.usage is None and meta.usage_reconciled is False
    assert meta.elapsed_seconds >= 0
    assert meta.cost is CostStatus.ZERO_OFFLINE
    assert meta.provider_request_id is None and meta.returned_model is None


@pytest.mark.parametrize(
    "failure",
    [
        RuntimeError("boom " + CANARY),
        ModelAdapterError(ErrorCode.RATE_LIMITED),
        TimeoutError(CANARY),
    ],
)
def test_dispatched_failures_keep_safe_metadata(failure: BaseException) -> None:
    model = _model(ScriptStep(failure))
    error = _error(model, _request())
    _assert_dispatched_unknown(error, estimate_reservation(_request()))
    assert error.__context__ is None  # provider exception is not retained


def test_gateway_timeout_keeps_safe_metadata() -> None:
    async def scenario() -> ModelError:
        model = _model(ScriptStep(_text(), release=asyncio.Event()))
        with pytest.raises(ModelError) as caught:
            await call_model(model, _request(deadline_seconds=0.05))
        return caught.value

    error = asyncio.run(scenario())
    assert error.code is ErrorCode.TIMEOUT
    _assert_dispatched_unknown(error, estimate_reservation(_request()))


def test_pre_dispatch_failures_have_no_metadata() -> None:
    model = _model(ScriptStep(_text()))
    request = _request(token_budget=estimate_reservation(_request()) - 1)
    assert _error(model, request).metadata is None


def test_malformed_result_keeps_valid_usage() -> None:
    model = _model(ScriptStep(_text(text=None, input_tokens=40, output_tokens=12)))
    error = _error(model, _request())
    assert error.code is ErrorCode.INVALID_RESPONSE
    assert error.metadata is not None
    assert error.metadata.usage == Usage(40, 12)
    assert error.metadata.usage_reconciled is True


def test_untrusted_provider_identifiers_never_reach_error_or_log_projection() -> None:
    tainted = {"provider_request_id": "id-" + CANARY, "returned_model": CANARY}
    bad = _model(ScriptStep(_text(text=None, **tainted)))
    error = _error(bad, _request())
    assert error.metadata is not None
    assert error.metadata.provider_request_id is None
    assert error.metadata.returned_model is None
    assert CANARY not in repr(error.metadata)
    ok = _call(_model(ScriptStep(_text(**tainted))), _request())
    meta = ok.metadata
    assert meta.provider_request_id == "id-" + CANARY  # kept, but untrusted
    assert CANARY not in repr(meta)
    assert CANARY not in json.dumps(meta.log_fields())
    assert meta.log_fields()["request_id"] == "req-0001"


class ConstrainedOk(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    a: Annotated[str, Field(pattern=r"^x+$", min_length=1, max_length=3)]
    b: Annotated[int, Field(ge=0, le=5, multiple_of=1, strict=True)]
    c: Annotated[float, Field(gt=0, lt=1, allow_inf_nan=False)]
    d: Annotated[list[int], Field(min_length=1, max_length=2)]


def test_constraint_metadata_is_supported() -> None:
    assert OutputSpec("constrained", ConstrainedOk).json_schema()["required"]
    assert ToolSpec("constrained", "Constrained.", ConstrainedOk).json_schema()


def test_unrecognised_finish_reason_types_are_invalid_responses() -> None:
    model = _model(ScriptStep(_text(finish_reason=["stop"])))
    assert _error(model, _request()).code is ErrorCode.INVALID_RESPONSE


# Review 6196240266, residual F-M301-01: defaults, default_factory, Literal,
# custom schema and validation hooks.


def _validated_closed(name: str, **fields: Any) -> type[BaseModel]:
    return create_model(  # type: ignore[call-overload, no-any-return]
        name,
        __config__=ConfigDict(strict=True, extra="forbid", validate_default=True),
        **fields,
    )


class UnvalidatedDefaultChild(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    q: Annotated[int, Field(ge=0)] = -1


class CustomCoreSchema(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    x: int

    @classmethod
    def __get_pydantic_json_schema__(cls, core_schema: Any, handler: Any) -> Any:
        schema = handler(core_schema)
        schema["additionalProperties"] = True
        return schema


class CustomPostInit(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    x: int

    def model_post_init(self, context: Any, /) -> None:
        object.__setattr__(self, "x", -1)


RESIDUAL_UNSUPPORTED = [
    _closed("UnvalidatedDefault", q=(Annotated[int, Field(ge=0)], -1)),
    _closed("UnvalidatedNoneDefault", q=(int | None, None)),
    _validated_closed("NestedUnvalidatedDefault", child=(UnvalidatedDefaultChild, ...)),
    _validated_closed("Factory", q=(list[int], Field(default_factory=list))),
    _validated_closed("IntLiteral", x=(Literal[1], ...)),
    _validated_closed("BoolLiteral", x=(Literal[True], ...)),
    _validated_closed("MixedLiteral", x=(Literal["a", 1], ...)),
    CustomCoreSchema,
    CustomPostInit,
]


@pytest.mark.parametrize("schema", RESIDUAL_UNSUPPORTED)
@pytest.mark.parametrize("kind", ["tool", "output"])
def test_unvalidated_defaults_factories_numeric_literals_and_hooks_are_rejected(
    schema: type[BaseModel], kind: str
) -> None:
    with pytest.raises(ModelError) as caught:
        if kind == "tool":
            ToolSpec("residual", "Residual schema.", schema)
        else:
            OutputSpec("residual", schema)
    assert caught.value.code is ErrorCode.INVALID_REQUEST


class DefaultsChild(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", validate_default=True)
    n: Annotated[int, Field(ge=0)] = 0


class DefaultsOk(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", validate_default=True)
    label: str | None = None
    count: Annotated[int, Field(ge=0)] = 3
    kind: Literal["a", "b"] = "a"
    child: DefaultsChild


@pytest.mark.parametrize("kind", ["tool", "output"])
def test_validated_defaults_and_optional_fields_are_preserved(kind: str) -> None:
    payload = '{"child": {}}'
    if kind == "tool":
        spec = ToolSpec("defaults", "Defaults.", DefaultsOk)
        raw = _tool_response(RawToolCall("c-1", "defaults", payload))
        value = _call(_model(ScriptStep(raw)), _request(tools=(spec,))).calls[0]
        value = value.arguments
    else:
        out = OutputSpec("defaults", DefaultsOk)
        raw = _text(text=None, structured_json=payload)
        value = _call(_model(ScriptStep(raw)), _request(output=out)).value
    assert (value.label, value.count, value.kind) == (None, 3, "a")
    assert value.child == DefaultsChild(n=0)


def test_invalid_default_with_validation_fails_closed_when_field_is_missing() -> None:
    bad = _validated_closed("BadDefault", q=(Annotated[int, Field(ge=0)], -1))
    for build in (
        lambda: OutputSpec("bad", bad),
        lambda: ToolSpec("bad", "Bad default.", bad),
    ):
        # Accepted subset, but a missing field never yields the invalid default.
        spec = build()
        if isinstance(spec, OutputSpec):
            model = _model(ScriptStep(_text(text=None, structured_json="{}")))
            error = _error(model, _request(output=spec))
        else:
            raw = _tool_response(RawToolCall("c-1", "bad", "{}"))
            error = _error(_model(ScriptStep(raw)), _request(tools=(spec,)))
        assert error.code is ErrorCode.INVALID_RESPONSE


@pytest.mark.parametrize("value", ["true", "1.0", "1"])
def test_string_literals_never_accept_other_json_types(value: str) -> None:
    out = OutputSpec("lit", _validated_closed("StrLit", x=(Literal["1"], ...)))
    model = _model(ScriptStep(_text(text=None, structured_json=f'{{"x": {value}}}')))
    assert _error(model, _request(output=out)).code is ErrorCode.INVALID_RESPONSE
