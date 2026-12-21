# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""Check the connect bound in the patched proxy image, so a changed LiteLLM fails the build.

The aiohttp transport must take a call's connect limit from the bound, and report a call
that reaches it as ConnectionNotEstablishedError, which LiteLLM's AsyncHTTPHandler does not
retry and which is no timeout. The proxy's start check, with LiteLLM's own provider and
Vertex AI route resolution, must accept the measured models and refuse the others. Chat
completions must stay on LiteLLM's Python path, which the patched transport serves: every
rule of LiteLLM's Rust bridge catalog for them must be Python only.
"""

import asyncio
import os

import aiohttp
import httpx
from litellm.litellm_core_utils.get_llm_provider_logic import get_llm_provider
from litellm.llms.custom_httpx import aiohttp_transport
from litellm.llms.custom_httpx.heartwood_model_connections import (
    CONNECT_TIMEOUT_VARIABLE,
    ConnectionNotEstablishedError,
    litellm_provider,
    require_covered,
)
from litellm.llms.vertex_ai.common_utils import get_vertex_ai_model_route
from litellm.rust_bridge.catalog import RULES, Route
from litellm.rust_bridge.configuration import Rollout

_ACCEPTED = (
    "openai/synthetic-coder",
    "vertex_ai/gemini-2.5-pro",
    "vertex_ai/claude-3-5-sonnet@20240620",
    "bedrock/anthropic.claude-3-5-sonnet-20240620-v1:0",
)
# A legacy Vertex AI model and a numeric endpoint without api_base use Google's SDK over
# gRPC; aiohttp_openai opens its own connections.
_REFUSED = ("vertex_ai/chat-bison", "vertex_ai/1234567890", "aiohttp_openai/x")


class _Session:
    """Records the timeout of a request instead of sending it."""

    closed = False

    def __init__(self) -> None:
        self.timeout: aiohttp.ClientTimeout | None = None

    def request(self, **arguments: object) -> object:
        timeout = arguments["timeout"]
        assert isinstance(timeout, aiohttp.ClientTimeout)
        self.timeout = timeout
        raise aiohttp.ConnectionTimeoutError("Connection timeout to host")


async def _check() -> None:
    os.environ[CONNECT_TIMEOUT_VARIABLE] = "5"
    session = _Session()
    transport = aiohttp_transport.LiteLLMAiohttpTransport(client=lambda: session)  # type: ignore[arg-type,return-value]
    request = httpx.Request(
        "POST",
        "https://model.invalid/v1/chat/completions",
        extensions={"timeout": {"connect": 600.0, "read": 600.0, "write": 600.0, "pool": 600.0}},
    )
    try:
        await transport.handle_async_request(request)
    except ConnectionNotEstablishedError:
        pass
    else:
        raise AssertionError("a connect timeout is not reported as ConnectionNotEstablishedError")
    assert session.timeout is not None
    # The connect limit covers the name resolution, every address of the host and the TLS
    # handshake, and the wait for a free connection.
    assert session.timeout.connect == 5, session.timeout
    assert session.timeout.sock_read == 600, session.timeout
    retried_or_timeout = (httpx.ConnectError, httpx.TimeoutException)
    assert not issubclass(ConnectionNotEstablishedError, retried_or_timeout)


def _check_models() -> None:
    def provider(parameters: object) -> str:
        assert isinstance(parameters, dict)
        return litellm_provider(parameters, get_llm_provider, get_vertex_ai_model_route)

    require_covered(
        [{"model_name": m, "litellm_params": {"model": m}} for m in _ACCEPTED], provider
    )
    for model in _REFUSED:
        try:
            require_covered([{"model_name": model, "litellm_params": {"model": model}}], provider)
        except RuntimeError:
            continue
        raise AssertionError(f"the start check accepts {model}")


def _check_python_path() -> None:
    # An opt-in rule would let LITELLM_RUST move chat completions to Rust as well. A catalog
    # without a chat rule fails too, since its rules then no longer describe the pin's routes.
    chat = [rule for rule in RULES if rule.route is Route.CHAT_COMPLETIONS]
    assert chat, "the Rust bridge catalog holds no rule for chat completions"
    assert all(rule.rollout is Rollout.PYTHON_ONLY for rule in chat), chat


if __name__ == "__main__":
    asyncio.run(_check())
    _check_models()
    _check_python_path()
    print("The connect bound of the proxy's aiohttp transport is in place.")
