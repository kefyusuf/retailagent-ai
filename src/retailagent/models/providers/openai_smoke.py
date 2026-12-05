"""Explicit synthetic smoke session for the approved OpenAI model."""

import argparse
import asyncio
import json
import os
import sys
from collections.abc import Sequence
from pathlib import Path
from tempfile import gettempdir
from uuid import uuid4

from pydantic import BaseModel, ConfigDict

from retailagent.models.contract import (
    Message,
    ModelAdapterError,
    ModelError,
    ModelRequest,
    ModelResult,
    OutputSpec,
    Role,
    StructuredResult,
    TextResult,
    ToolCallsResult,
    ToolSpec,
)
from retailagent.models.gateway import call_model
from retailagent.models.providers.openai import (
    MAX_COST_MICROUSD,
    MAX_DEADLINE_SECONDS,
    MAX_INPUT_TOKENS,
    MAX_OUTPUT_TOKENS,
    MODEL_ID,
    OpenAIAdapter,
)
from retailagent.security.authorization import Grant, Permission
from retailagent.security.identity import Identity
from retailagent.tools.catalog import build_registry

KEY_ENV = "RETAILAGENT_OPENAI_SMOKE_API_KEY"

SESSION_CEILING_MICROUSD = 100_000

TOOL_NAME = "inventory__get_positions"


class _SyntheticAnswer(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    sku: str


def _cases(session: str) -> tuple[ModelRequest, ...]:

    scopes = frozenset({Permission.INVENTORY_READ})

    identity = Identity("synthetic-smoke", "synthetic-smoke", "synthetic-smoke", scopes)

    grant = Grant(scopes, frozenset({"store-01"}))

    tools = build_registry().offered(identity, grant)

    def case(
        label: str,
        prompt: str,
        *,
        output: OutputSpec | None = None,
        offered: Sequence[ToolSpec] = (),
    ) -> ModelRequest:

        return ModelRequest(
            request_id=f"{session}-{label}",
            model_id=MODEL_ID,
            messages=(Message(Role.USER, prompt),),
            tools=tuple(offered),
            output=output,
            max_output_tokens=MAX_OUTPUT_TOKENS,
            token_budget=MAX_INPUT_TOKENS + MAX_OUTPUT_TOKENS,
            deadline_seconds=MAX_DEADLINE_SECONDS,
            external_transfer_approved=True,
        )

    return (
        case("text", "Reply exactly: Synthetic stock check / Sentetik stok kontrolü"),
        case(
            "structured",
            "Return the SKU sku-01 in the provided synthetic schema.",
            output=OutputSpec("synthetic_answer", _SyntheticAnswer),
        ),
        case(
            "tool",
            "Request inventory positions for synthetic store-01 and sku-01 using "
            "the offered function. Return only the function request.",
            offered=tools,
        ),
    )


def _matches_fixture(result: ModelResult, case: int) -> bool:

    if case == 0:
        return (
            isinstance(result, TextResult)
            and result.text.strip() == "Synthetic stock check / Sentetik stok kontrolÃ¼"
        )

    if case == 1:
        return isinstance(
            result, StructuredResult
        ) and result.value == _SyntheticAnswer(sku="sku-01")

    return (
        isinstance(result, ToolCallsResult)
        and len(result.calls) == 1
        and result.calls[0].name == TOOL_NAME
        and result.calls[0].arguments.model_dump()
        == {"location_id": "store-01", "sku_id": "sku-01"}
    )


async def _run(api_key: str, budget: int) -> int:

    spent = 0

    async with OpenAIAdapter(api_key, max_cost_microusd=MAX_COST_MICROUSD) as adapter:
        for index, request in enumerate(_cases(f"smoke-{uuid4().hex}")):
            if spent + MAX_COST_MICROUSD > budget:
                print("budget_denied", file=sys.stderr)

                return 1

            try:
                result = await call_model(adapter, request)

            except ModelError as exc:
                evidence = {} if exc.metadata is None else exc.metadata.log_fields()

                print(json.dumps({**evidence, "outcome": exc.code}))

                return 1

            cost = result.metadata.estimated_cost_microusd

            matched = _matches_fixture(result, index)

            if cost is None or spent + cost > budget or not matched:
                print(
                    json.dumps(
                        {**result.metadata.log_fields(), "outcome": "fixture_failed"}
                    )
                )

                return 1

            spent += cost

            print(
                json.dumps(
                    {
                        **result.metadata.log_fields(),
                        "outcome": "pass",
                        "session_cost_microusd": spent,
                    }
                )
            )

    return 0


def main(argv: list[str] | None = None) -> int:

    parser = argparse.ArgumentParser(description=__doc__)

    parser.add_argument(
        "--approve-synthetic-egress-and-standard-retention",
        action="store_true",
        required=True,
    )

    parser.add_argument("--budget-microusd", type=int, required=True)

    args = parser.parse_args(argv)

    if not 3 * MAX_COST_MICROUSD <= args.budget_microusd <= SESSION_CEILING_MICROUSD:
        parser.error(
            "budget must cover all three cases and be at most 100000 microdollars"
        )

    api_key = os.environ.get(KEY_ENV)

    if not api_key:
        print(f"{KEY_ENV} is required", file=sys.stderr)

        return 2

    lock = Path(gettempdir()) / "retailagent-openai-smoke.lock"

    try:
        lock.mkdir()

    except FileExistsError:
        print(
            "a local smoke session is already active or needs lock cleanup",
            file=sys.stderr,
        )

        return 2

    try:
        return asyncio.run(_run(api_key, args.budget_microusd))

    except ModelAdapterError:
        print("provider configuration rejected", file=sys.stderr)

        return 2

    finally:
        lock.rmdir()


if __name__ == "__main__":
    raise SystemExit(main())
