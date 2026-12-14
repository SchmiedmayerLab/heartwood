# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx
import pytest
from litellm.types.llms.openai import OutputTokensDetails, ResponseAPIUsage, ResponsesAPIResponse
from litellm.utils import token_counter
from openhands.sdk.conversation.event_store import EventLog
from openhands.sdk.event import MessageEvent
from openhands.sdk.io.local import LocalFileStore
from openhands.sdk.llm import LLM, Message, TextContent
from openhands.sdk.llm import llm as llm_module
from openhands.sdk.llm.router.impl.multimodal import MultimodalRouter
from openhands.sdk.tool.builtins.finish import FinishTool

_OPAQUE_REASONING = "opaque-test-fixture"


def _response(usage: ResponseAPIUsage | None) -> ResponsesAPIResponse:
    return ResponsesAPIResponse.model_validate(
        {
            "id": "response-fixture",
            "model": "gpt-4o",
            "created_at": 1,
            "output": [
                {
                    "type": "reasoning",
                    "id": "rs_fixture",
                    "summary": [{"type": "summary_text", "text": "Plan"}],
                    "encrypted_content": _OPAQUE_REASONING,
                    "status": "completed",
                },
                {
                    "type": "function_call",
                    "id": "fc_fixture",
                    "call_id": "call_fixture",
                    "name": "finish",
                    "arguments": '{"message":"done"}',
                    "status": "completed",
                },
            ],
            "usage": usage,
        }
    )


@pytest.mark.parametrize(
    ("reported_reasoning", "reserve"),
    [(43, 43), (None, 80), (0, 0)],
    ids=["reported-reasoning", "output-fallback", "explicit-zero"],
)
def test_responses_budget_counts_the_direct_request_and_reserves_replayed_reasoning(
    monkeypatch: pytest.MonkeyPatch, reported_reasoning: int | None, reserve: int
) -> None:
    sent: list[dict[str, Any]] = []

    def intercept(
        _client: httpx.Client, request: httpx.Request, **_kwargs: object
    ) -> httpx.Response:
        assert request.url.path == "/v1/responses"
        sent.append(json.loads(request.content))
        response = _response(ResponseAPIUsage(input_tokens=131, output_tokens=37, total_tokens=168))
        return httpx.Response(200, request=request, json=response.model_dump(mode="json"))

    monkeypatch.setattr(httpx.Client, "send", intercept)
    monkeypatch.setattr(LLM, "resolve_runtime_metadata", lambda _llm: None)
    llm = LLM(
        model="openai/gpt-4o",
        base_url="https://api.openai.com/v1",
        api_mode="responses",
        max_input_tokens=32_768,
        max_output_tokens=512,
        api_key="synthetic-test-value",
        num_retries=0,
    )
    usage = ResponseAPIUsage(
        input_tokens=1_001,
        output_tokens=80,
        total_tokens=1_081,
        output_tokens_details=(
            OutputTokensDetails(reasoning_tokens=reported_reasoning)
            if reported_reasoning is not None
            else None
        ),
    )
    previous = llm._build_responses_result(_response(usage)).message
    replayed = Message.model_validate_json(previous.model_dump_json())
    assert replayed.responses_reasoning_item is not None
    assert replayed.responses_reasoning_item.replay_token_reserve == reserve
    messages = [
        Message(role="system", content=[TextContent(text="Study instructions")]),
        Message(role="user", content=[TextContent(text="Check the synthetic results")]),
        replayed,
        Message(
            role="tool",
            name="finish",
            tool_call_id="call_fixture",
            content=[TextContent(text="Result checked")],
        ),
    ]
    # Unannotated tools include the model-supplied risk field in their schema.
    tools = [FinishTool.create()[0].model_copy(update={"annotations": None})]
    with patch.object(llm_module, "token_counter", wraps=token_counter) as counter:
        estimate = llm.get_token_count(messages, tools, add_security_risk_prediction=True)
    counter.assert_called_once()
    counted = counter.call_args.kwargs
    visible_tokens = token_counter(**counted)
    assert visible_tokens > 0
    assert estimate == visible_tokens + reserve

    reply = llm.generate(messages, tools, store=False, add_security_risk_prediction=True)
    assert isinstance(reply.raw_response, ResponsesAPIResponse)
    assert reply.raw_response.usage is not None
    assert reply.raw_response.usage.input_tokens == 131
    (body,) = sent
    assert body["model"] == "gpt-4o"
    assert body["store"] is False
    assert [item["type"] for item in body["input"]] == [
        "message",
        "reasoning",
        "function_call",
        "function_call_output",
    ]
    assert "security_risk" in body["tools"][0]["parameters"]["properties"]
    reasoning = body["input"][1]
    assert reasoning.pop("encrypted_content") == _OPAQUE_REASONING
    assert "replay_token_reserve" not in reasoning
    assert json.loads(counted["text"]) == {
        field: body[field] for field in ("instructions", "input", "tools")
    }
    assert replayed.responses_reasoning_item.encrypted_content == _OPAQUE_REASONING


@pytest.mark.parametrize("ciphertext", [_OPAQUE_REASONING, None], ids=["encrypted", "reference"])
def test_responses_budget_is_unavailable_without_reasoning_usage(ciphertext: str | None) -> None:
    llm = LLM(model="openai/gpt-4o", api_mode="responses")
    unknown = llm._build_responses_result(_response(None)).message
    assert unknown.responses_reasoning_item is not None
    unknown.responses_reasoning_item.encrypted_content = ciphertext
    measured = llm._build_responses_result(
        _response(ResponseAPIUsage(input_tokens=8, output_tokens=14, total_tokens=22))
    ).message

    with patch.object(llm_module, "token_counter", return_value=31):
        assert llm.get_token_count([unknown]) == 0
        # A later item with the same provider ID cannot supply the missing usage.
        assert llm.get_token_count([unknown, measured]) == 0


def test_responses_budget_is_unavailable_if_visible_count_fails() -> None:
    llm = LLM(model="openai/gpt-4o", api_mode="responses")
    previous = llm._build_responses_result(
        _response(ResponseAPIUsage(input_tokens=5, output_tokens=80, total_tokens=85))
    ).message
    with patch.object(llm_module, "token_counter", return_value=0):
        assert llm.get_token_count([previous]) == 0


@pytest.mark.parametrize("asynchronous", [False, True], ids=["sync", "async"])
@pytest.mark.parametrize(
    ("confirmed_cap", "expected_reserve"),
    [(227, 227), (None, None), (228, None)],
    ids=["confirmed", "missing", "mismatched"],
)
def test_responses_budget_replays_only_a_confirmed_producing_cap(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    asynchronous: bool,
    confirmed_cap: int | None,
    expected_reserve: int | None,
) -> None:
    def intercept(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/responses"
        assert json.loads(request.content)["max_output_tokens"] == 227
        response = _response(None)
        response.max_output_tokens = confirmed_cap
        return httpx.Response(200, request=request, json=response.model_dump(mode="json"))

    def send(_client: httpx.Client, request: httpx.Request, **_kwargs: object) -> httpx.Response:
        return intercept(request)

    async def asend(
        _client: httpx.AsyncClient, request: httpx.Request, **_kwargs: object
    ) -> httpx.Response:
        return intercept(request)

    async def aresolve(_llm: LLM) -> None:
        return None

    monkeypatch.setattr(httpx.Client, "send", send)
    monkeypatch.setattr(httpx.AsyncClient, "send", asend)
    monkeypatch.setattr(LLM, "resolve_runtime_metadata", lambda _llm: None)
    monkeypatch.setattr(LLM, "aresolve_runtime_metadata", aresolve)
    producing = LLM(
        model="openai/gpt-4o",
        base_url="https://api.openai.com/v1",
        api_mode="responses",
        max_output_tokens=997,
        api_key="synthetic-test-value",
        num_retries=0,
    )
    messages = [Message(role="user", content=[TextContent(text="Check the study")])]
    reply = (
        asyncio.run(producing.agenerate(messages, max_output_tokens=227))
        if asynchronous
        else producing.generate(messages, max_output_tokens=227)
    )
    log = EventLog(LocalFileStore(str(tmp_path)))
    log.append(MessageEvent(source="agent", llm_message=reply.message, llm_response_id=reply.id))

    replayed = EventLog(LocalFileStore(str(tmp_path)))[0]
    assert isinstance(replayed, MessageEvent)
    item = replayed.llm_message.responses_reasoning_item
    assert item is not None
    assert item.replay_token_reserve == expected_reserve
    resumed = LLM(model="openai/gpt-4o", api_mode="responses", max_output_tokens=64)
    expected = 31 + expected_reserve if expected_reserve is not None else 0
    with patch.object(llm_module, "token_counter", return_value=31):
        assert resumed.get_token_count([replayed.llm_message]) == expected


@pytest.mark.parametrize("limit", [32_768, None], ids=["with-limit", "without-limit"])
def test_text_secondary_requires_an_available_input_count(limit: int | None) -> None:
    primary = LLM(model="openai/synthetic", api_mode="chat")
    secondary = LLM(model="openai/gpt-4o", api_mode="responses")
    router = MultimodalRouter(llms_for_routing={"primary": primary, "secondary": secondary})
    unknown = secondary._build_responses_result(_response(None)).message
    plain = Message(role="user", content=[TextContent(text="Check the study")])
    assert not unknown.contains_image

    with (
        patch.object(LLM, "effective_max_input_tokens", property(lambda _llm: limit)),
        patch.object(llm_module, "token_counter", return_value=31),
    ):
        assert router.select_llm([unknown]) == "primary"
        assert router.select_llm([plain]) == "secondary"


def test_chat_budget_still_counts_formatted_chat_messages() -> None:
    llm = LLM(model="openai/gpt-4o", api_mode="chat")
    messages = [Message(role="user", content=[TextContent(text="Hello")])]
    with patch.object(llm_module, "token_counter", return_value=27) as counter:
        assert llm.get_token_count(messages) == 27
    counter.assert_called_once()
    counted = counter.call_args.kwargs
    assert "text" not in counted
    assert counted["messages"] == llm.format_messages_for_llm(messages)
