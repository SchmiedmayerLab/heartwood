# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""The bound on connecting to a model backend in the platform's LiteLLM overlay."""

from __future__ import annotations

import importlib.util
from collections.abc import Mapping
from enum import Enum
from pathlib import Path
from types import ModuleType

import httpx
import pytest

_OVERLAY = Path(__file__).parents[2] / "images" / "litellm"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "heartwood_model_connections", _OVERLAY / "model_connections.py"
    )
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


connections = _load()


def test_a_connection_attempt_takes_at_most_the_bound(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(connections.CONNECT_TIMEOUT_VARIABLE, "5")
    # LiteLLM passes the request timeout as the connect timeout of a model call.
    assert connections.bounded_connect(600.0) == 5
    assert connections.bounded_connect(None) == 5
    # A call whose own limit is shorter keeps it.
    assert connections.bounded_connect(2.0) == 2


@pytest.mark.parametrize("value", [None, "", "zero", "0", "-1", "nan", "inf"])
def test_the_proxy_refuses_a_missing_or_invalid_bound(
    monkeypatch: pytest.MonkeyPatch, value: str | None
) -> None:
    if value is None:
        monkeypatch.delenv(connections.CONNECT_TIMEOUT_VARIABLE, raising=False)
    else:
        monkeypatch.setenv(connections.CONNECT_TIMEOUT_VARIABLE, value)
    with pytest.raises(RuntimeError, match="must be a positive number"):
        connections.connect_timeout()
    with pytest.raises(RuntimeError, match="must be a positive number"):
        connections.bounded_connect(600.0)


def test_an_unestablished_connection_is_a_network_error_that_is_neither_retried_nor_a_timeout() -> (
    None
):
    # LiteLLM's AsyncHTTPHandler retries an httpx.ConnectError once, and reports an
    # httpx.TimeoutException as a timeout.
    error = connections.ConnectionNotEstablishedError("Connection timeout to host")
    assert isinstance(error, httpx.NetworkError)
    assert not isinstance(error, (httpx.ConnectError, httpx.TimeoutException))


def _deployment(name: str, model: str) -> dict[str, object]:
    return {"model_name": name, "litellm_params": {"model": model}}


def _prefix(parameters: Mapping[str, object]) -> str:
    return str(parameters["model"]).split("/", 1)[0]


def test_the_proxy_starts_only_with_models_whose_calls_the_bound_covers() -> None:
    connections.require_covered(
        [_deployment(provider, f"{provider}/model") for provider in connections.COVERED_PROVIDERS],
        _prefix,
    )
    with pytest.raises(RuntimeError, match=r"refusing fast \(aiohttp_openai\), other \(ollama\)$"):
        connections.require_covered(
            [
                _deployment("synthetic", "openai/synthetic"),
                _deployment("other", "ollama/model"),
                _deployment("fast", "aiohttp_openai/model"),
            ],
            _prefix,
        )
    with pytest.raises(RuntimeError, match=r"refusing broken \(unknown\)"):
        connections.require_covered([{"model_name": "broken"}], _prefix)
    with pytest.raises(RuntimeError, match="requires the model list"):
        connections.require_covered([], _prefix)


class _Route(Enum):
    """Stand-in for the Vertex AI routes of LiteLLM's get_vertex_ai_model_route."""

    GEMINI = "gemini"
    PARTNER_MODELS = "partner_models"
    NON_GEMINI = "non_gemini"


def test_only_the_vertex_ai_routes_served_over_http_are_covered() -> None:
    routes = {"gemini-2.5-pro": "gemini", "claude-3-5-sonnet@20240620": "partner_models"}

    def get_llm_provider(**parameters: object) -> tuple[str, str, None, None]:
        provider, _, model = str(parameters["model"]).partition("/")
        return model, provider, None, None

    def route(model: str, _: Mapping[str, object]) -> Enum:
        return _Route(routes.get(model, "non_gemini"))

    def provider(parameters: Mapping[str, object]) -> str:
        resolved = connections.litellm_provider(parameters, get_llm_provider, route)
        assert isinstance(resolved, str)
        return resolved

    connections.require_covered(
        [
            _deployment("gemini", "vertex_ai/gemini-2.5-pro"),
            _deployment("claude", "vertex_ai/claude-3-5-sonnet@20240620"),
            _deployment("synthetic", "openai/chat-bison"),
        ],
        provider,
    )
    # A legacy model, such as chat-bison, calls the vertexai SDK over gRPC.
    with pytest.raises(RuntimeError, match=r"refusing legacy \(vertex_ai \(non_gemini\)\)$"):
        connections.require_covered([_deployment("legacy", "vertex_ai/chat-bison")], provider)
