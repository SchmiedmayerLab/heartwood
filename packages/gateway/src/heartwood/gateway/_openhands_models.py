# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""Small projections over OpenHands-owned model capabilities and registries."""

from __future__ import annotations

import os
from collections.abc import Collection
from importlib import import_module
from typing import Literal, Protocol, cast


class OpenHandsModelError(RuntimeError):
    """Raised when the pinned OpenHands model registry is unavailable."""


class _ModelFeatures(Protocol):
    supports_responses_api: bool


class _ModelFeatureModule(Protocol):
    def get_features(self, model: str) -> _ModelFeatures:
        """Return OpenHands' capabilities for one model."""


class _SubscriptionModelModule(Protocol):
    OPENAI_CODEX_MODELS: Collection[str]


def model_uses_responses_api(model: str) -> bool:
    """Return the request path selected by the pinned OpenHands SDK."""
    prepare_openhands_import()
    try:
        module = cast(
            _ModelFeatureModule,
            import_module("openhands.sdk.llm.utils.model_features"),
        )
        return bool(module.get_features(model).supports_responses_api)
    except Exception as error:
        raise OpenHandsModelError("OpenHands model capabilities are unavailable") from error


def request_endpoint_for_model(
    model: str,
    default_endpoint: str,
    *,
    api_mode: Literal["chat", "responses"] | None = None,
) -> str:
    """Align policy with OpenHands' Chat Completions or Responses request path.

    An explicit API mode selects the path as OpenHands does; otherwise its model table does.
    """
    chat_suffix = "/chat/completions"
    responses_suffix = "/responses"
    if not default_endpoint.endswith((chat_suffix, responses_suffix)):
        return default_endpoint
    uses_responses = (
        api_mode == "responses" if api_mode is not None else model_uses_responses_api(model)
    )
    base = default_endpoint.removesuffix(chat_suffix).removesuffix(responses_suffix)
    return f"{base}{responses_suffix if uses_responses else chat_suffix}"


def openai_subscription_models() -> tuple[str, ...]:
    """Return the Codex models OpenHands accepts for a ChatGPT subscription, by identifier."""
    prepare_openhands_import()
    try:
        module = cast(_SubscriptionModelModule, import_module("openhands.sdk.llm"))
        # OpenHands publishes the registry as a set, whose iteration order differs between
        # processes. The identifiers are sorted so that every interface and restart lists
        # the same sequence; the set carries no preference that an order could express.
        return tuple(sorted(str(model) for model in module.OPENAI_CODEX_MODELS))
    except Exception as error:
        raise OpenHandsModelError(
            "OpenHands does not provide the ChatGPT model registry"
        ) from error


def prepare_openhands_import() -> None:
    """Apply the shared offline-safe OpenHands import defaults."""
    os.environ.setdefault("LITELLM_LOCAL_MODEL_COST_MAP", "True")
    os.environ.setdefault("OPENHANDS_SUPPRESS_BANNER", "1")
