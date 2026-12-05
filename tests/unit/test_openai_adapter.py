import asyncio
import json

import httpx2
import pytest
from pydantic import BaseModel, ConfigDict

from retailagent.models.contract import (
    ErrorCode,
    Message,
    ModelError,
    ModelRequest,
    OutputSpec,
    Role,
    StructuredResult,
    TextResult,
    ToolCallsResult,
    ToolSpec,
)
from retailagent.models.gateway import call_model
from retailagent.models.providers.openai import OpenAIAdapter

MODEL = "gpt-5.4-mini-2026-03-17"


class Answer(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", validate_default=True)
    sku: str


class OptionalAnswer(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", validate_default=True)
    sku: str = "synthetic"


ACTION = {
    "type": "function_call",
    "id": "fc_fixture",
    "call_id": "call-fixture",
    "name": "inventory__get_positions",
    "status": "completed",
    "arguments": '{"sku":"synthetic"}',
}


def message(text: str, kind: str = "output_text") -> dict:
    content = {"type": kind, "text": text, "annotations": []}
    if kind == "refusal":
        content = {"type": kind, "refusal": text}
    return {
        "type": "message",
        "id": "msg_fixture",
        "role": "assistant",
        "status": "completed",
        "content": [content],
    }


def run_case(
    *,
    output=None,
    tools=(),
    approval=True,
    count=40,
    budget=1000,
    status=200,
    items=None,
    input_tokens=41,
    output_tokens=3,
    response_model=MODEL,
    response_tier="default",
    response_status="completed",
    history=None,
    cost_limit=5304,
    count_status=200,
):
    requests = []

    async def respond(request):
        requests.append((str(request.url), json.loads(request.content)))
        if request.url.path.endswith("/input_tokens"):
            return httpx2.Response(
                count_status,
                json={"object": "response.input_tokens", "input_tokens": count},
            )
        return httpx2.Response(
            status,
            headers={"x-request-id": "req_fixture"},
            json={
                "id": "resp_fixture",
                "object": "response",
                "created_at": 1.0,
                "status": response_status,
                "model": response_model,
                "output": [message("synthetic")] if items is None else items,
                "usage": {
                    "input_tokens": input_tokens,
                    "output_tokens": output_tokens,
                    "total_tokens": input_tokens + output_tokens,
                    "input_tokens_details": {"cached_tokens": 0},
                    "output_tokens_details": {"reasoning_tokens": 0},
                },
                "parallel_tool_calls": False,
                "tool_choice": "auto",
                "tools": [],
                "service_tier": response_tier,
                "error": None,
                "incomplete_details": None,
            },
        )

    async def scenario():
        request = ModelRequest(
            "fixture",
            MODEL,
            history or (Message(Role.USER, "Synthetic fixture"),),
            tools=tools,
            output=output,
            max_output_tokens=512,
            token_budget=budget,
            deadline_seconds=1,
            external_transfer_approved=approval,
        )
        async with OpenAIAdapter(
            "fixture-canary-key",
            max_cost_microusd=cost_limit,
            transport=httpx2.MockTransport(respond),
        ) as adapter:
            try:
                return await call_model(adapter, request)
            except ModelError as exc:
                return exc

    return asyncio.run(scenario()), requests


def test_text_count_then_create_uses_same_payload_and_reports_usage():
    result, requests = run_case()
    assert isinstance(result, TextResult)
    assert result.text == "synthetic"
    assert result.metadata.reserved_tokens == 552
    assert result.metadata.estimated_cost_microusd == 45
    assert result.metadata.inference_dispatched
    assert result.metadata.input_count_dispatched
    assert [url for url, _ in requests] == [
        "https://api.openai.com/v1/responses/input_tokens",
        "https://api.openai.com/v1/responses",
    ]
    count, create = (body for _, body in requests)
    assert count == {k: create[k] for k in count}
    assert create["store"] is create["stream"] is create["background"] is False
    assert create["parallel_tool_calls"] is False
    assert create["reasoning"] == {"effort": "none"}
    assert create["truncation"] == "disabled"


@pytest.mark.parametrize(
    ("kwargs", "code", "requests"),
    [
        ({"approval": False}, ErrorCode.DATA_TRANSFER_NOT_APPROVED, 0),
        (
            {"output": OutputSpec("answer", OptionalAnswer)},
            ErrorCode.UNSUPPORTED_CAPABILITY,
            0,
        ),
        ({"budget": 551}, ErrorCode.BUDGET_DENIED, 1),
        ({"cost_limit": 2333}, ErrorCode.BUDGET_DENIED, 1),
        ({"count": True}, ErrorCode.INVALID_RESPONSE, 1),
        ({"count_status": 503}, ErrorCode.TRANSIENT, 1),
        ({"status": 429}, ErrorCode.RATE_LIMITED, 2),
        ({"status": 503}, ErrorCode.TRANSIENT, 2),
        (
            {"items": [message("fixture-canary-key"), ACTION]},
            ErrorCode.INVALID_RESPONSE,
            2,
        ),
        ({"items": [message("fixture-canary-key", "refusal")]}, ErrorCode.REFUSED, 2),
        ({"response_model": "gpt-5.4-mini"}, ErrorCode.INVALID_RESPONSE, 2),
        ({"output_tokens": 513}, ErrorCode.BUDGET_EXCEEDED, 2),
    ],
)
def test_gateway_fails_closed_and_normalizes_errors(kwargs, code, requests):
    outcome, calls = run_case(**kwargs)
    assert isinstance(outcome, ModelError)
    assert outcome.code is code
    assert len(calls) == requests
    assert "fixture-canary-key" not in repr(outcome)
    assert outcome.__context__ is None
    if requests:
        assert outcome.metadata is not None
        assert outcome.metadata.input_count_dispatched
        assert outcome.metadata.inference_dispatched is (requests == 2)
    else:
        assert outcome.metadata is None


def test_structured_output_uses_strict_schema():
    outcome, calls = run_case(
        output=OutputSpec("answer", Answer), items=[message('{"sku":"synthetic"}')]
    )
    assert isinstance(outcome, StructuredResult)
    assert outcome.value == Answer(sku="synthetic")
    assert calls[0][1]["text"] == calls[1][1]["text"]
    assert calls[1][1]["text"]["format"]["strict"] is True


@pytest.mark.parametrize(
    ("action", "valid"),
    [
        (ACTION, True),
        ({k: v for k, v in ACTION.items() if k != "status"}, True),
        ({**ACTION, "caller": {"type": "program", "caller_id": "program"}}, False),
        ({**ACTION, "name": "unknown"}, False),
        ({**ACTION, "arguments": '{"sku":"a","sku":"b"}'}, False),
    ],
)
def test_plain_function_call_is_validated_locally(action, valid):
    outcome, calls = run_case(
        tools=(ToolSpec("inventory__get_positions", "Synthetic", Answer),),
        items=[action],
    )
    assert calls[0][1]["tools"] == calls[1][1]["tools"]
    assert calls[1][1]["tools"][0]["strict"] is True
    if valid:
        assert isinstance(outcome, ToolCallsResult)
        assert outcome.calls[0].call_id == "call-fixture"
    else:
        assert isinstance(outcome, ModelError)
        assert outcome.code is ErrorCode.INVALID_RESPONSE


def test_catalogue_schema_length_is_preserved_by_its_existing_pattern():
    from retailagent.tools.catalog import build_registry
    from retailagent.tools.naming import wire_name

    tools = tuple(
        ToolSpec(wire_name(tool.logical_name), tool.description, tool.input_schema)
        for tool in build_registry().definitions
    )
    outcome, calls = run_case(tools=tools)
    assert isinstance(outcome, TextResult)
    assert len(calls[0][1]["tools"]) == 3
    for definition, wire in zip(tools, calls[0][1]["tools"], strict=True):
        for key, field in wire["parameters"]["properties"].items():
            expected = definition.json_schema()["properties"][key]
            assert field["pattern"] == expected["pattern"]
            assert "maxLength" not in field
            assert "minLength" not in field


def test_disabled_tool_result_history_never_reaches_provider():
    outcome, calls = run_case(
        history=(
            Message(Role.USER, "Synthetic"),
            Message(Role.TOOL, "Synthetic", "call-fixture"),
        )
    )
    assert isinstance(outcome, ModelError)
    assert outcome.code is ErrorCode.UNSUPPORTED_CAPABILITY
    assert calls == []


def test_openai_uses_one_deadline_and_propagates_cancellation():
    async def scenario(cancel):
        requests = []
        in_inference = asyncio.Event()

        async def respond(request):
            requests.append(request.url.path)
            if len(requests) == 1:
                if not cancel:
                    await asyncio.sleep(0.25)
                return httpx2.Response(
                    200,
                    json={
                        "object": "response.input_tokens",
                        "input_tokens": 40,
                    },
                )
            in_inference.set()
            await asyncio.sleep(0.25 if not cancel else 5)
            pytest.fail("inference ran past the remaining time")

        async with OpenAIAdapter(
            "fixture", max_cost_microusd=5304, transport=httpx2.MockTransport(respond)
        ) as provider:
            request = ModelRequest(
                "fixture",
                MODEL,
                (Message(Role.USER, "Synthetic"),),
                external_transfer_approved=True,
                deadline_seconds=5 if cancel else 0.4,
            )
            task = asyncio.create_task(call_model(provider, request))
            if cancel:
                await asyncio.wait_for(in_inference.wait(), timeout=1)
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            else:
                with pytest.raises(ModelError) as exc:
                    await task
                assert exc.value.code is ErrorCode.TIMEOUT
                assert exc.value.metadata is not None
                assert exc.value.metadata.inference_dispatched
            assert len(requests) == 2

    asyncio.run(scenario(False))
    asyncio.run(scenario(True))


def test_body_read_timeout_is_a_provider_timeout():
    class TimingOutBody(httpx2.AsyncByteStream):
        async def __aiter__(self):
            raise httpx2.ReadTimeout("fixture-canary-key")
            yield b""  # pragma: no cover

    async def respond(request):
        return httpx2.Response(200, stream=TimingOutBody())

    async def scenario():
        request = ModelRequest(
            "fixture",
            MODEL,
            (Message(Role.USER, "Synthetic"),),
            external_transfer_approved=True,
        )
        async with OpenAIAdapter(
            "fixture", max_cost_microusd=5304, transport=httpx2.MockTransport(respond)
        ) as provider:
            with pytest.raises(ModelError) as exc:
                await call_model(provider, request)
        assert exc.value.code is ErrorCode.PROVIDER_TIMEOUT
        assert exc.value.__context__ is None

    asyncio.run(scenario())


def test_smoke_command_requires_confirmation_and_dedicated_key(monkeypatch, capsys):
    from retailagent.models.providers.openai_smoke import main

    monkeypatch.delenv("RETAILAGENT_OPENAI_SMOKE_API_KEY", raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "ambient-fixture-canary")
    args = ["--budget-microusd", "100000"]
    with pytest.raises(SystemExit) as exc:
        main(args)
    assert exc.value.code == 2
    assert main([*args, "--approve-synthetic-egress-and-standard-retention"]) == 2
    assert "ambient-fixture-canary" not in capsys.readouterr().err


def test_response_tier_mismatch_keeps_usage_and_withholds_cost():
    outcome, calls = run_case(response_tier="priority")
    assert len(calls) == 2
    assert isinstance(outcome, ModelError)
    assert outcome.code is ErrorCode.INVALID_RESPONSE
    assert outcome.metadata is not None
    assert outcome.metadata.usage is not None
    assert outcome.metadata.estimated_cost_microusd is None


def test_response_body_and_redirect_are_bounded():
    async def scenario(reply, expected):
        paths = []

        async def respond(request):
            paths.append(request.url.path)
            return reply

        request = ModelRequest(
            "fixture",
            MODEL,
            (Message(Role.USER, "Synthetic"),),
            external_transfer_approved=True,
        )
        async with OpenAIAdapter(
            "fixture", max_cost_microusd=5304, transport=httpx2.MockTransport(respond)
        ) as adapter:
            with pytest.raises(ModelError) as exc:
                await call_model(adapter, request)
        assert paths == ["/v1/responses/input_tokens"]
        assert exc.value.code is expected

    asyncio.run(
        scenario(
            httpx2.Response(302, headers={"location": "https://example.test"}),
            ErrorCode.PROVIDER_FAILURE,
        )
    )
    asyncio.run(
        scenario(
            httpx2.Response(200, content=b" " * (256 * 1024 + 1)),
            ErrorCode.INVALID_RESPONSE,
        )
    )
