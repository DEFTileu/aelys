import json
from decimal import Decimal

import pytest
from app.ai.errors import ProviderError
from app.core.models import AIRun
from sqlalchemy import select
from test_ai_chat_design import PRICED_MODEL, chat, payloads, run, tool_use


def fixture_cost(input_tokens, output_tokens):
    return (
        input_tokens * Decimal(PRICED_MODEL["input_cost_per_1k"])
        + output_tokens * Decimal(PRICED_MODEL["output_cost_per_1k"])
    ) / 1000


def minimum_call_cost(payload, *, search=False):
    input_bound = len(json.dumps(payload, ensure_ascii=True).encode())
    if search:
        # The provider can fill the context window with server-side search results.
        input_bound = max(input_bound, PRICED_MODEL["context_tokens"])
    return fixture_cost(input_bound, payload["max_tokens"]) + (Decimal("0.02") if search else 0)


async def test_failed_nested_search_hold_survives_next_successful_tool_step(tmp_path, monkeypatch):
    replies = [[tool_use("web_search", "search-1", query="weather tomorrow")], [{"type": "text", "text": "No forecast"}]]
    async with chat(tmp_path, monkeypatch, replies) as (client, script, factory):
        reserved = []

        async def fail(url, *, headers, json):
            async with factory() as db:
                reserved.append((await db.scalar(select(AIRun.cost_estimate)), json))
            raise ProviderError("search outcome unknown")

        monkeypatch.setattr(script, "post", fail)
        conversation = (await client.post("/api/v1/ai/conversations", json={"tool_scope": {"scopes": ["web.search"]}})).json()
        events = await run(client, conversation["id"], "find tomorrow's forecast", "failed-search")
        [(held, search_payload)] = reserved
        tool_step_cost = fixture_cost(10, 5)
        assert held >= tool_step_cost + minimum_call_cost(search_payload, search=True)
        [completed] = payloads(events, "ai.run.completed")
        async with factory() as db:
            total = await db.scalar(select(AIRun.cost_estimate))
        # The next successful step consumes ten input and five output tokens.
        assert total == held + tool_step_cost == Decimal(completed["estimated_cost"])


@pytest.mark.parametrize("reported", [None, "0"])
async def test_plain_chat_keeps_hold_until_provider_confirms_cost(tmp_path, monkeypatch, reported):
    async with chat(tmp_path, monkeypatch, []) as (client, script, factory):
        reserved = []

        async def stream(url, *, headers, json):
            async with factory() as db:
                reserved.append((await db.scalar(select(AIRun.cost_estimate)), json))
            yield {"type": "message_start", "message": {"usage": {"input_tokens": 7, "output_tokens": 0}}}
            yield {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "reply"}}
            if reported is not None:
                yield {"type": "message_delta", "usage": {"cost": reported}}
            yield {"type": "message_stop"}

        monkeypatch.setattr(script, "stream", stream)
        from app.core.models import AIProvider
        async with factory() as db:
            provider = await db.scalar(select(AIProvider))
            model = {**provider.model_policy_json["models"][0], "capabilities": ["streaming"]}
            provider.model_policy_json = {"models": [model]}
            await db.commit()
        conversation = (await client.post("/api/v1/ai/conversations", json={"tool_scope": {"scopes": []}})).json()
        events = await run(client, conversation["id"], "hello", "partial-usage")
        assert payloads(events, "ai.run.completed")
        async with factory() as db:
            total = await db.scalar(select(AIRun.cost_estimate))
        [(held, payload)] = reserved
        assert held >= minimum_call_cost(payload)
        assert total == (held if reported is None else Decimal(0))
