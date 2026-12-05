# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""The requests a worker sends on a platform model route stay within the route's contract.

The reference platform's LiteLLM proxy accepts only the chat request fields named in
its overlay and refuses a query string and LiteLLM headers. This test sends the agent's
calls through the pinned OpenHands client, built from the gateway's own model options,
and checks every recorded request against that contract.
"""

from __future__ import annotations

import ast
import json
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
from openhands.sdk import LLM, Message, TextContent
from openhands.sdk.llm.call_context import LLMCallContext, llm_call_context_scope
from openhands.sdk.tool.builtins import FinishTool

from heartwood.gateway import ModelProfile
from heartwood.gateway._openhands_sdk import _llm_options

_OVERLAY = (
    Path(__file__).parents[3]
    / "reference-platform"
    / "images"
    / "litellm"
    / "request_accounting.py"
)


def _accepted(name: str) -> frozenset[str]:
    """Read one of the proxy's accepted sets without importing the proxy."""
    for node in ast.parse(_OVERLAY.read_text(encoding="utf-8")).body:
        if isinstance(node, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id == name for target in node.targets
        ):
            call = node.value
            assert isinstance(call, ast.Call)
            return frozenset(ast.literal_eval(call.args[0]))
    raise AssertionError(f"The proxy overlay names no {name}")


@pytest.fixture
def recording_route() -> Iterator[tuple[str, list[dict[str, Any]]]]:
    recorded: list[dict[str, Any]] = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            recorded.append({"path": self.path, "headers": dict(self.headers), "body": body})
            usage = {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}
            common = {"id": "route", "created": 0, "model": body["model"]}
            if body.get("stream"):
                chunks = [
                    {
                        **common,
                        "object": "chat.completion.chunk",
                        "choices": [
                            {"index": 0, "delta": {"content": "ok"}, "finish_reason": None}
                        ],
                    },
                    {
                        **common,
                        "object": "chat.completion.chunk",
                        "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                        "usage": usage,
                    },
                ]
                data = "".join(f"data: {json.dumps(chunk)}\n\n" for chunk in chunks)
                payload, kind = (data + "data: [DONE]\n\n").encode(), "text/event-stream"
            else:
                message = {"role": "assistant", "content": "ok"}
                answer = {
                    **common,
                    "object": "chat.completion",
                    "choices": [{"index": 0, "message": message, "finish_reason": "stop"}],
                    "usage": usage,
                }
                payload, kind = json.dumps(answer).encode(), "application/json"
            self.send_response(200)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, message: str, *args: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/v1", recorded
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


@pytest.mark.parametrize("native_tool_calling", [True, False])
# The client decides by the model's name whether to send reasoning_effort, a cache key,
# Anthropic thinking with its beta header, a cache retention or top_k.
@pytest.mark.parametrize(
    "model",
    [
        "synthetic-coder",
        "gpt-5",
        "gpt-5.1",
        "gpt-4.1",
        "o3",
        "claude-sonnet-5-5",
        "claude-sonnet-4-6",
    ],
)
def test_worker_requests_use_only_the_fields_the_platform_route_accepts(
    recording_route: tuple[str, list[dict[str, Any]]], native_tool_calling: bool, model: str
) -> None:
    base_url, recorded = recording_route
    profile = ModelProfile(
        profile_id="platform-route",
        model=f"openai/{model}",
        policy_endpoint="https://policy.example.test",
        base_url=base_url,
        api_key_env="HEARTWOOD_TEST_ROUTE_KEY",
        max_input_tokens=32_768,
        max_output_tokens=1_024,
    )
    options = _llm_options(
        profile,
        api_key="synthetic-route-key",
        extra_body={},
        native_tool_calling=native_tool_calling,
        api_mode="chat",
    )
    llm = LLM(**options)
    messages = [
        Message(role="system", content=[TextContent(text="system")]),
        Message(role="user", content=[TextContent(text="Say hello.")]),
    ]
    tools = list(FinishTool.create())
    calls: list[dict[str, Any]] = [
        {"tools": tools},
        {},
        {"tools": tools, "on_token": lambda _: None},
    ]
    # A worker conversation scopes its agent and condenser calls in a call context,
    # which adds the conversation's id; the plain calls cover requests without one.
    context = LLMCallContext().for_conversation("4b1f2c3d-0000-4000-8000-000000000001")
    for call in calls:
        llm.completion(messages, **call)
    with llm_call_context_scope(context):
        for call in calls:
            llm.completion(messages, **call)
    llm.completion(messages, tools=tools, call_context=context)

    fields = _accepted("WORKER_REQUEST_FIELDS")
    headers = _accepted("WORKER_HEADERS")
    assert len(recorded) == 7
    assert any("x-litellm-session-id" in map(str.lower, r["headers"]) for r in recorded)
    for request in recorded:
        body = request["body"]
        assert request["path"] == "/v1/chat/completions", "no query string"
        litellm_headers = {
            name.lower() for name in request["headers"] if name.lower().startswith("x-litellm-")
        }
        assert litellm_headers <= headers, litellm_headers - headers
        assert set(body) <= fields, set(body) - fields
        # The worker's options set no cache retention or top_k, and the OpenAI-compatible
        # client drops the thinking budget that a manual-thinking Claude name asks for.
        assert not {"thinking", "prompt_cache_retention", "top_k"} & set(body)
        # That name still sends Anthropic's interleaved-thinking beta header. The proxy
        # passes a caller's headers to a model only when header forwarding is enabled,
        # which the chart leaves off (see test_litellm_forwards_no_client_headers_to_models
        # in the platform service tests), so it never reaches a provider.
        sent = {name.lower(): value for name, value in request["headers"].items()}
        assert sent.get("anthropic-beta") in {None, "interleaved-thinking-2025-05-14"}
        assert body.get("n", 1) == 1
        assert set(body.get("stream_options", {})) <= {"include_usage"}
        limits = [body[field] for field in ("max_tokens", "max_completion_tokens") if field in body]
        assert all(0 < limit <= 1_024 for limit in limits)
