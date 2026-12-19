# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""The bound on establishing a connection from the proxy.

LiteLLM gives a model call one timeout for connecting and for each read, the request
timeout. A backend whose network drops connection attempts instead of refusing them
would hold the call for that whole time. The proxy's aiohttp transport, which carries
the outbound calls of the providers in ``COVERED_PROVIDERS``, bounds how long one call
may take to obtain a connection by ``HEARTWOOD_MODEL_CONNECT_TIMEOUT_SECONDS`` and
reports a call that reaches the bound as ``ConnectionNotEstablishedError``. Reads keep
the request timeout.

The bound is aiohttp's connect limit, which covers the name resolution, every address of
the host and the TLS handshake, and also the wait for a free connection of LiteLLM's pool,
500 per host and 1000 in all. A call that waits longer than the bound for a free
connection fails the same way, as a failed request. The bound applies to every call
through the transport, not only to model backends.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Iterable, Mapping
from enum import Enum
from math import isfinite, nan

import httpx

CONNECT_TIMEOUT_VARIABLE = "HEARTWOOD_MODEL_CONNECT_TIMEOUT_SECONDS"
# The LiteLLM providers whose chat completions LiteLLM 1.110.0 sends through its aiohttp
# transport, through the OpenAI SDK with LiteLLM's HTTP client or through LiteLLM's
# AsyncHTTPHandler. Others, such as aiohttp_openai with its own aiohttp session, bypass it.
# The coverage was measured for this pinned version and has to be measured again, with
# a backend that drops connections, whenever the pin changes.
COVERED_PROVIDERS = frozenset(
    {"openai", "hosted_vllm", "anthropic", "bedrock", "vertex_ai", "gemini"}
)
# The Vertex AI routes, from LiteLLM's get_vertex_ai_model_route, that were measured to use
# the transport. Others, such as non_gemini, which calls the vertexai SDK over gRPC,
# bypass it or were not measured.
COVERED_VERTEX_ROUTES = frozenset({"gemini", "partner_models"})


class ConnectionNotEstablishedError(httpx.NetworkError):
    """No connection to the backend was established within the bound; nothing was sent.

    It is a network error but no ``httpx.ConnectError``, which LiteLLM's AsyncHTTPHandler
    retries once with a new client, so one attempt costs one bound for every provider.
    The OpenAI SDK and the provider handlers report it as a connection error, as they
    report a refused connection.
    """


def connect_timeout() -> float:
    """Return the configured bound of one connection attempt, refusing a missing value."""
    try:
        seconds = float(os.environ[CONNECT_TIMEOUT_VARIABLE])
    except (KeyError, ValueError):
        seconds = nan
    if not isfinite(seconds) or seconds <= 0:
        raise RuntimeError(f"{CONNECT_TIMEOUT_VARIABLE} must be a positive number of seconds")
    return seconds


def bounded_connect(requested: float | None) -> float:
    """Return the time a call may take to obtain a connection: its own limit, at most the bound."""
    bound = connect_timeout()
    return bound if requested is None else min(requested, bound)


def require_covered(
    deployments: Iterable[Mapping[str, object]],
    provider_of: Callable[[Mapping[str, object]], str],
) -> None:
    """Refuse a model list that is empty or has a model whose calls bypass the bound.

    ``provider_of`` maps a deployment's LiteLLM parameters to its provider, as LiteLLM's
    ``get_llm_provider`` resolves it, and a Vertex AI model to ``vertex_ai`` only for a
    route in ``COVERED_VERTEX_ROUTES``.
    """
    uncovered = []
    count = 0
    for deployment in deployments:
        count += 1
        parameters = deployment.get("litellm_params")
        name = str(deployment.get("model_name"))
        provider = provider_of(parameters) if isinstance(parameters, Mapping) else "unknown"
        if provider not in COVERED_PROVIDERS:
            uncovered.append(f"{name} ({provider})")
    if not count:
        raise RuntimeError("The platform proxy requires the model list of its configuration")
    if uncovered:
        raise RuntimeError(
            "The platform proxy bounds model connections only for the LiteLLM providers "
            f"{', '.join(sorted(COVERED_PROVIDERS))}; refusing {', '.join(sorted(uncovered))}"
        )


def litellm_provider(
    parameters: Mapping[str, object],
    get_llm_provider: Callable[..., tuple[str, str, str | None, str | None]],
    get_vertex_ai_model_route: Callable[[str, Mapping[str, object]], Enum],
) -> str:
    """Return a deployment's provider as LiteLLM's functions resolve it.

    A Vertex AI model on a route outside ``COVERED_VERTEX_ROUTES`` is named with its route,
    which ``require_covered`` then refuses.
    """
    model, provider, _, _ = get_llm_provider(
        model=str(parameters.get("model")),
        custom_llm_provider=parameters.get("custom_llm_provider"),
        api_base=parameters.get("api_base"),
    )
    if provider != "vertex_ai":
        return provider
    route = str(get_vertex_ai_model_route(model, parameters).value)
    return provider if route in COVERED_VERTEX_ROUTES else f"vertex_ai ({route})"
