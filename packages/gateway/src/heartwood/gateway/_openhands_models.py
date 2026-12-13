# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""Small projections over OpenHands-owned model capabilities and registries."""

from __future__ import annotations

import os
from collections.abc import Sequence
from functools import cache
from importlib import import_module
from typing import Any, Literal, Protocol, cast


class OpenHandsModelError(RuntimeError):
    """Raised when the pinned OpenHands model registry is unavailable."""


class _ModelFeatures(Protocol):
    supports_responses_api: bool


class _ModelFeatureModule(Protocol):
    def get_features(self, model: str) -> _ModelFeatures:
        """Return OpenHands' capabilities for one model."""


class _ProviderModel(Protocol):
    id: str


class _AcpProvider(Protocol):
    available_models: Sequence[_ProviderModel]


class _AcpProviderModule(Protocol):
    def get_acp_provider(
        self,
        provider_id: str,
    ) -> _AcpProvider | None:
        """Return one OpenHands ACP provider."""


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


# LiteLLM providers whose model metadata comes only from its bundled model map. Other
# providers, such as Hugging Face, Ollama or a LiteLLM proxy, may ask the endpoint.
_STATIC_MODEL_INFO_PROVIDERS = frozenset(
    {
        "anthropic",
        "azure",
        "azure_ai",
        "bedrock",
        "bedrock_mantle",
        "gemini",
        "openai",
        "openrouter",
        "vertex_ai",
        "vertex_ai_beta",
    }
)


@cache
def openhands_default_reasoning_effort(model: str, base_url: str | None) -> tuple[bool, str | None]:
    """Return whether the level OpenHands sends without a selection is known offline, and it.

    Without a selection Heartwood sends no level, and OpenHands sends its own default
    when its model features report reasoning-effort support. Those features come from
    the SDK table and LiteLLM's model metadata. Only providers whose metadata is bundled
    are looked up; for any other provider, whose metadata may come from the endpoint,
    the default is reported as unknown instead of contacting it.
    """
    prepare_openhands_import()
    try:
        provider: Any = import_module("openhands.sdk.llm.utils.openhands_provider")
        info: Any = import_module("openhands.sdk.llm.utils.model_info")
        features: Any = import_module("openhands.sdk.llm.utils.model_features")
        llm: Any = import_module("openhands.sdk.llm.llm")
        routed = str(provider.litellm_call_kwargs(model, base_url)["model"])
        # The provider is read from the model prefix: resolving it through LiteLLM can
        # start a provider's sign-in, such as the GitHub Copilot device-code flow.
        if routed.partition("/")[0] not in _STATIC_MODEL_INFO_PROVIDERS:
            return False, None
        model_info = info.get_litellm_model_info(None, base_url, model)
        supported = features.get_features(model, model_info=model_info).supports_reasoning_effort
        default = llm.LLM.model_fields["reasoning_effort"].default
    except Exception as error:
        raise OpenHandsModelError("OpenHands model capabilities are unavailable") from error
    return True, (str(default) if supported and default is not None else None)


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
    """Return the ordered Codex model registry supplied by OpenHands."""
    prepare_openhands_import()
    try:
        module = cast(
            _AcpProviderModule,
            import_module("openhands.sdk.settings.acp_providers"),
        )
        provider = module.get_acp_provider("codex")
        if provider is None:
            raise OpenHandsModelError("OpenHands does not provide the ChatGPT model registry")
        return tuple(str(model.id) for model in provider.available_models)
    except OpenHandsModelError:
        raise
    except Exception as error:
        raise OpenHandsModelError(
            "OpenHands does not provide the ChatGPT model registry"
        ) from error


def prepare_openhands_import() -> None:
    """Apply the shared offline-safe OpenHands import defaults."""
    os.environ.setdefault("LITELLM_LOCAL_MODEL_COST_MAP", "True")
    os.environ.setdefault("OPENHANDS_SUPPRESS_BANNER", "1")
