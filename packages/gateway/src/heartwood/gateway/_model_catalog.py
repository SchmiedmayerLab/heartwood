# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""Model connections and upstream-backed catalog discovery."""

from __future__ import annotations

import hashlib
import json
import os
import re
import ssl
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, fields, replace
from importlib import import_module
from pathlib import Path
from threading import Lock
from typing import Any, Literal, Protocol, cast
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel, Field, ValidationError

from heartwood.core_adapter import BackendErrorCode, backend_error_message
from heartwood.gateway._managed_inference import managed_inference_client, require_managed_base_url
from heartwood.gateway._model_settings import CredentialKind, ModelProfile, ModelSettingsError
from heartwood.gateway._openhands_models import (
    OpenHandsModelError,
    openhands_default_reasoning_effort,
    prepare_openhands_import,
    request_endpoint_for_model,
)
from heartwood.gateway._subscriptions import (
    OPENAI_SUBSCRIPTION_CONNECTION_ID,
    OPENAI_SUBSCRIPTION_CREDENTIAL_REFERENCE,
    OPENAI_SUBSCRIPTION_ENDPOINT,
    OpenHandsOpenAISubscription,
)
from heartwood.model_policy import ModelPolicyEngine, PolicyInputError, normalize_endpoint
from heartwood.persistence import (
    DurableFileError,
    native_file_lock,
    read_private_text,
    write_private_json_atomic,
)
from heartwood.schemas import (
    REASONING_EFFORTS,
    ModelCallDecision,
    ModelConnectionManifest,
    ModelConnectionsManifest,
    ModelDataHandling,
    PlatformModelMetadata,
    PolicyProfile,
    ReasoningEffort,
    ReasoningEffortResponse,
)

type ConnectionProtocol = Literal[
    "anthropic", "openai", "openai-compatible", "static", "subscription"
]
type ConnectionSource = Literal["built-in", "platform", "user"]
type ConnectionGroup = Literal[
    "compatible-service", "heartwood-managed", "hosted-provider", "research-environment"
]
type ModelAvailability = Literal["available", "experimental", "unsupported"]
type ApiMode = Literal["chat", "responses"]

_CONNECTION_PROTOCOLS = {
    "anthropic",
    "openai",
    "openai-compatible",
    "static",
    "subscription",
}
_CONNECTION_SOURCES = {"built-in", "platform", "user"}
_CONNECTION_GROUP_LABELS: dict[ConnectionGroup, str] = {
    "heartwood-managed": "Run with Heartwood",
    "research-environment": "Institution-managed providers",
    "hosted-provider": "Hosted providers",
    "compatible-service": "Other compatible services",
}
_CONNECTION_GROUP_ORDER: dict[ConnectionGroup, int] = {
    "heartwood-managed": 0,
    "research-environment": 1,
    "hosted-provider": 2,
    "compatible-service": 3,
}
_CREDENTIAL_KINDS = {"environment", "file", "managed-identity", "none"}
_CATALOG_TIMEOUT_SECONDS = 30.0
_CATALOG_MAX_RETRIES = 1
_ENVIRONMENT_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_SAFE_ID = re.compile(r"^[A-Za-z0-9_-]+$")
_SECRET_FIELD_MARKERS = ("api_key", "apikey", "password", "secret", "token")
# Declared protocols name the OpenHands API modes; other identifiers are unsupported.
_API_MODES: frozenset[str] = frozenset({"chat", "responses"})


class ModelCatalogError(ValueError):
    """Raised when model connection metadata or discovery is invalid.

    A failure that matches a platform failure state carries its stable diagnostic code,
    which the message starts with and the gateway's HTTP routes return separately.
    """

    def __init__(self, detail: str, *, code: BackendErrorCode | None = None) -> None:
        self.detail = detail
        self.code = None if code is None else code.value
        super().__init__(detail if code is None else f"{code.value}: {detail}")


@dataclass(frozen=True, slots=True)
class ModelConnection:
    """One non-secret model source that may expose several models."""

    connection_id: str
    label: str
    protocol: ConnectionProtocol
    model_prefix: str
    source: ConnectionSource
    credential_kind: CredentialKind
    policy_endpoint: str | None
    catalog_endpoint: str | None
    base_url: str | None = None
    api_key_env: str | None = None
    api_key_file: str | None = None
    api_version: str | None = None
    aws_region_name: str | None = None
    aws_profile_name: str | None = None
    description: str = ""
    static_models: tuple[str, ...] = ()
    # Certificate authorities that replace the default bundle for model discovery.
    ca_file: str | None = None
    subscription_vendor: str | None = None
    data_handling: ModelDataHandling | None = None
    # Deployment declarations for models the OpenHands model table may not recognize.
    model_metadata: tuple[PlatformModelMetadata, ...] = ()

    def validate(self, *, configurable: bool = False) -> None:
        """Validate connection identity, routes, and credential references."""
        if _SAFE_ID.fullmatch(self.connection_id) is None:
            raise ModelCatalogError(
                "connection_id must contain only letters, numbers, hyphens, or underscores"
            )
        if not self.label.strip():
            raise ModelCatalogError("connection label must be a non-empty string")
        if self.protocol not in _CONNECTION_PROTOCOLS:
            raise ModelCatalogError(f"unsupported model connection protocol: {self.protocol}")
        if self.source not in _CONNECTION_SOURCES:
            raise ModelCatalogError(f"unsupported model connection source: {self.source}")
        if not self.model_prefix or not self.model_prefix.endswith("/"):
            raise ModelCatalogError("model_prefix must be a provider prefix ending in a slash")
        for name, value in (
            ("api_version", self.api_version),
            ("aws_region_name", self.aws_region_name),
            ("aws_profile_name", self.aws_profile_name),
        ):
            if value is not None and not value.strip():
                raise ModelCatalogError(f"{name} must be non-empty when provided")
        if self.credential_kind not in _CREDENTIAL_KINDS:
            raise ModelCatalogError(f"unsupported credential kind: {self.credential_kind}")
        if configurable:
            if any((self.base_url, self.catalog_endpoint, self.policy_endpoint)):
                raise ModelCatalogError("configurable connections cannot declare fixed endpoints")
        else:
            if self.policy_endpoint is None:
                raise ModelCatalogError("model connections require a policy_endpoint")
            _validate_endpoint(self.policy_endpoint, "policy_endpoint")
            if self.protocol not in {"static", "subscription"} and self.catalog_endpoint is None:
                raise ModelCatalogError("discoverable model connections require a catalog_endpoint")
        if self.catalog_endpoint is not None:
            _validate_endpoint(self.catalog_endpoint, "catalog_endpoint")
        if self.base_url is not None:
            _validate_base_url(self.base_url)
            for endpoint in (self.catalog_endpoint, self.policy_endpoint):
                if endpoint is not None and _origin(endpoint) != _origin(self.base_url):
                    raise ModelCatalogError(
                        "base_url, catalog_endpoint, and policy_endpoint must use the same origin"
                    )
        self._validate_credentials(configurable=configurable)
        if self.ca_file is not None and (
            not Path(self.ca_file).is_absolute()
            or self.protocol not in {"openai", "openai-compatible"}
            or self.catalog_endpoint is None
            or not self.catalog_endpoint.startswith("https://")
        ):
            raise ModelCatalogError(
                "ca_file is an absolute path for discovery over https by an OpenAI protocol"
            )
        if self.protocol == "subscription":
            if self.subscription_vendor != "openai":
                raise ModelCatalogError(
                    "subscription connections require a supported subscription_vendor"
                )
            if self.credential_kind != "managed-identity":
                raise ModelCatalogError(
                    "subscription connections require dependency-managed credentials"
                )
        elif self.subscription_vendor is not None:
            raise ModelCatalogError(
                "subscription_vendor is allowed only for subscription connections"
            )
        if self.protocol == "static" and not self.static_models:
            raise ModelCatalogError("static model connections require at least one model")
        if self.protocol != "static" and self.static_models:
            raise ModelCatalogError("static_models are only allowed for static connections")
        if any(
            not model.strip() or any(char.isspace() for char in model)
            for model in self.static_models
        ):
            raise ModelCatalogError("static model identifiers must be non-empty without whitespace")
        if len(self.static_models) != len(set(self.static_models)):
            raise ModelCatalogError("static model identifiers must be unique")
        if any(item.connection_id != self.connection_id for item in self.model_metadata):
            raise ModelCatalogError("model metadata must name its own connection")

    def _validate_credentials(self, *, configurable: bool) -> None:
        if self.credential_kind == "environment":
            if self.api_key_env is None or _ENVIRONMENT_NAME.fullmatch(self.api_key_env) is None:
                raise ModelCatalogError("environment credentials require a valid api_key_env name")
            if self.api_key_file is not None:
                raise ModelCatalogError("api_key_file is only allowed for file credentials")
            return
        if self.credential_kind == "file":
            if self.api_key_file is None or not Path(self.api_key_file).is_absolute():
                raise ModelCatalogError("file credentials require an absolute api_key_file path")
            if self.api_key_env is not None:
                raise ModelCatalogError("api_key_env is only allowed for environment credentials")
            return
        if self.api_key_env is not None or self.api_key_file is not None:
            raise ModelCatalogError(
                f"{self.credential_kind} credentials cannot declare API key references"
            )
        if self.credential_kind == "none" and not configurable and self.policy_endpoint is not None:
            parsed = urlsplit(self.policy_endpoint)
            if parsed.scheme != "http" or parsed.hostname not in {"127.0.0.1", "::1", "localhost"}:
                raise ModelCatalogError(
                    "credential kind none is allowed only for loopback model endpoints"
                )

    @property
    def credential_reference(self) -> str | None:
        """Return the non-secret policy reference for this connection."""
        if self.protocol == "subscription":
            return OPENAI_SUBSCRIPTION_CREDENTIAL_REFERENCE
        if self.credential_kind == "environment":
            return self.api_key_env
        if self.credential_kind == "file":
            return self.api_key_file
        if self.credential_kind == "managed-identity":
            return "managed-identity"
        return None

    def provider_model_id(self, execution_model: str) -> str:
        """Return the provider-facing identifier from a normalized execution model."""
        return execution_model.removeprefix(self.model_prefix)

    def declared_model(self, execution_model: str) -> PlatformModelMetadata | None:
        """Return the deployment's declaration for one model, if it made one."""
        model_id = self.provider_model_id(execution_model)
        return next(
            (item for item in self.model_metadata if item.model_id in {model_id, execution_model}),
            None,
        )

    def request_endpoint(self, execution_model: str) -> str:
        """Return the endpoint OpenHands will use for this model."""
        if self.policy_endpoint is None:
            raise ModelCatalogError("model connection does not define a request endpoint")
        if self.protocol not in {"openai", "openai-compatible"}:
            return self.policy_endpoint
        declared = self.declared_model(execution_model)
        try:
            return request_endpoint_for_model(
                execution_model,
                self.policy_endpoint,
                api_mode=None if declared is None else declared_api_mode(declared),
            )
        except OpenHandsModelError as error:
            raise ModelCatalogError(str(error)) from error

    def matches_profile(self, profile: ModelProfile) -> bool:
        """Return whether a profile preserves this connection's complete route contract."""
        profile_route = (
            profile.profile_id,
            profile.credential_kind,
            profile.auth_type,
            profile.subscription_vendor,
            profile.base_url,
            profile.api_key_env,
            profile.api_key_file,
            profile.api_version,
            profile.aws_region_name,
            profile.aws_profile_name,
        )
        connection_route = (
            self.connection_id,
            self.credential_kind,
            "subscription" if self.protocol == "subscription" else "api_key",
            self.subscription_vendor,
            self.base_url,
            self.api_key_env,
            self.api_key_file,
            self.api_version,
            self.aws_region_name,
            self.aws_profile_name,
        )
        if not profile.model.startswith(self.model_prefix) or profile_route != connection_route:
            return False
        try:
            return profile.policy_endpoint == self.request_endpoint(profile.model)
        except ModelCatalogError:
            return False

    @property
    def group(self) -> ConnectionGroup:
        """Return the shared researcher-facing category for this connection."""
        if self.connection_id == "heartwood":
            return "heartwood-managed"
        if self.source == "platform":
            return "research-environment"
        if self.source == "user":
            return "compatible-service"
        return "hosted-provider"

    @property
    def presentation_order(self) -> int:
        """Return the shared connection ordering key used by every interface."""
        return _CONNECTION_GROUP_ORDER[self.group]

    def credential_status(self, env: Mapping[str, str]) -> str:
        """Return whether the referenced credential is available."""
        if self.credential_kind in {"managed-identity", "none"}:
            return "configured"
        if self.credential_kind == "environment":
            return "available" if env.get(cast(str, self.api_key_env)) else "missing"
        path = Path(cast(str, self.api_key_file))
        try:
            return "available" if path.read_text(encoding="utf-8").strip() else "missing"
        except OSError:
            return "missing"

    def resolve_api_key(self, env: Mapping[str, str]) -> str | None:
        """Resolve the credential without persisting it in connection metadata."""
        if self.credential_kind in {"managed-identity", "none"}:
            return None
        if self.credential_kind == "environment":
            value = env.get(cast(str, self.api_key_env))
            if not value:
                raise ModelCatalogError("model connection credential is unavailable")
            return value
        path = Path(cast(str, self.api_key_file))
        try:
            value = path.read_text(encoding="utf-8").strip()
        except OSError as error:
            raise ModelCatalogError("model connection credential file is unavailable") from error
        if not value:
            raise ModelCatalogError("model connection credential file is empty")
        return value

    def manifest_dict(self) -> dict[str, object]:
        """Return the non-secret manifest representation of this connection."""
        return {
            **{
                field.name: getattr(self, field.name)
                for field in fields(self)
                if field.name != "model_metadata"
            },
            "data_handling": (
                None if self.data_handling is None else self.data_handling.model_dump(mode="json")
            ),
        }

    def safe_dict(self, env: Mapping[str, str]) -> dict[str, object]:
        """Return API-safe connection metadata, without the operator's file paths."""
        manifest = self.manifest_dict()
        manifest.pop("ca_file")
        return {
            **manifest,
            "data_handling_summary": data_handling_summary(self.data_handling),
            "group": self.group,
            "group_label": _CONNECTION_GROUP_LABELS[self.group],
            "accepts_token": self.credential_kind == "environment",
            "supports_login": self.protocol == "subscription",
            "auth_type": "subscription" if self.protocol == "subscription" else "api_key",
            "credential_status": self.credential_status(env),
        }


def matching_model_connection(
    profile: ModelProfile,
    connections: Iterable[ModelConnection],
) -> ModelConnection | None:
    """Return the connection whose complete route contract matches a profile."""
    return next(
        (connection for connection in connections if connection.matches_profile(profile)),
        None,
    )


def route_data_handling(
    profile: ModelProfile,
    connections: Iterable[ModelConnection],
) -> ModelDataHandling | None:
    """Return the declared handling of the connection that owns a profile's route."""
    connection = matching_model_connection(profile, connections)
    return None if connection is None else connection.data_handling


type _LevelTable = tuple[tuple[tuple[str, ...], tuple[ReasoningEffort, ...]], ...]

# Levels the built-in provider connections accept, by provider model identifier.
# Entries follow the per-model flags in LiteLLM 1.108.19's bundled model map
# (litellm/model_prices_and_context_window_backup.json: supports_reasoning,
# supports_{none,minimal,low,xhigh,max}_reasoning_effort, reasoning_effort_levels),
# which OpenHands consults through LiteLLM. A dated snapshot of a listed model has
# the same levels; any other model of these connections accepts no selection.
_OPENAI_LEVELS: _LevelTable = (
    # OpenAI o-series reasoning models accept low, medium and high
    # (https://platform.openai.com/docs/guides/reasoning; o3 flags none and minimal false).
    (("o3", "o3-mini", "o4-mini"), ("low", "medium", "high")),
    # supports_minimal_reasoning_effort true, none and xhigh false.
    (("gpt-5", "gpt-5-chat", "gpt-5-mini", "gpt-5-nano"), ("minimal", "low", "medium", "high")),
    # reasoning_effort_levels ["medium"].
    (("chat-latest",), ("medium",)),
    # supports_none_reasoning_effort true, minimal and xhigh false.
    (("gpt-5.1",), ("none", "low", "medium", "high")),
    # none and xhigh true, minimal false.
    (
        (
            "gpt-5.2",
            "gpt-5.3-codex",
            "gpt-5.4",
            "gpt-5.4-mini",
            "gpt-5.4-nano",
            "gpt-5.5",
            "gpt-5.6",
            "gpt-5.6-sol",
            "gpt-5.6-terra",
            "gpt-5.6-luna",
        ),
        ("none", "low", "medium", "high", "xhigh"),
    ),
    # reasoning_effort_levels ["high"].
    (("gpt-5-pro",), ("high",)),
    # xhigh true; none, minimal and low false.
    (("gpt-5.2-pro", "gpt-5.4-pro", "gpt-5.5-pro"), ("medium", "high", "xhigh")),
    # none, xhigh and max true, minimal false.
    (("gpt-6-sol", "gpt-6-luna"), ("none", "low", "medium", "high", "xhigh", "max")),
    # xhigh and max true; none and minimal false.
    (("gpt-6-astra", "gpt-6.1-sol"), ("low", "medium", "high", "xhigh", "max")),
    # https://developers.openai.com/api/docs/models/gpt-6.3-astra
    (("gpt-6.3-astra",), ("low", "medium", "high", "xhigh", "max")),
)
_ANTHROPIC_LEVELS: _LevelTable = (
    # LiteLLM maps low, medium and high to Anthropic thinking budgets and accepts
    # xhigh and max only where the model's flag is set
    # (litellm/llms/anthropic/chat/transformation.py, _map_reasoning_effort).
    (("claude-sonnet-4-5", "claude-opus-4-5", "claude-haiku-4-5"), ("low", "medium", "high")),
    # supports_max_reasoning_effort true.
    (("claude-sonnet-4-6", "claude-opus-4-6"), ("low", "medium", "high", "max")),
    # supports_xhigh_reasoning_effort and supports_max_reasoning_effort true.
    (
        (
            "claude-opus-4-7",
            "claude-opus-4-8",
            "claude-opus-5",
            "claude-opus-5-5",
            "claude-sonnet-5",
            "claude-sonnet-5-5",
            "claude-haiku-5-5",
            "claude-fable-5",
            "claude-fable-5-1",
            "claude-mythos-5",
            "claude-mythos-5-1",
            "claude-mythos-preview",
        ),
        ("low", "medium", "high", "xhigh", "max"),
    ),
)
_BUILT_IN_REASONING_EFFORTS: dict[str, _LevelTable] = {
    "openai": _OPENAI_LEVELS,
    "anthropic": _ANTHROPIC_LEVELS,
}
_SNAPSHOT_SUFFIX = re.compile(r"-(?:\d{4}-\d{2}-\d{2}|\d{8})$")


def _built_in_reasoning_efforts(
    provider: str, table: _LevelTable, model_id: str
) -> tuple[ReasoningEffort, ...]:
    base = _SNAPSHOT_SUFFIX.sub("", model_id)
    fallback = next((levels for models, levels in table if base in models), ())
    prepare_openhands_import()
    registry = import_module("litellm").model_cost
    entry = registry.get(f"{provider}/{model_id}", registry.get(model_id))
    if not isinstance(entry, dict) or entry.get("litellm_provider") != provider:
        return fallback
    explicit = entry.get("reasoning_effort_levels")
    if isinstance(explicit, list):
        return tuple(level for level in REASONING_EFFORTS if level in explicit)
    return tuple(
        level
        for level in REASONING_EFFORTS
        if entry.get(f"supports_{level}_reasoning_effort", level in fallback) is True
    )


def _encodable_anthropic_efforts(
    profile: ModelProfile, model_id: str, reported: tuple[ReasoningEffort, ...]
) -> tuple[ReasoningEffort, ...]:
    """Keep discovered levels that the pinned SDK can send as native effort."""
    if not reported or _openhands_default(profile)[1] is None:
        return ()
    config = import_module("litellm.llms.anthropic.chat.transformation").AnthropicConfig()
    if "reasoning_effort" not in config.get_supported_openai_params(
        model_id
    ) or not config.model_supports_effort_param(model_id, "anthropic"):
        return ()
    # A thinking budget is valid for older models, but does not encode a fixed native level.
    return tuple(
        level
        for level in reported
        if config.validate_effort_for_model(model_id, level, "anthropic") is None
        and config.map_openai_params({"reasoning_effort": level}, {}, model_id, False).get(
            "output_config"
        )
        == {"effort": level}
    )


type NativeEffortLookup = Callable[[ModelConnection, str], tuple[ReasoningEffort, ...] | None]


def route_reasoning_efforts(
    profile: ModelProfile,
    connections: Iterable[ModelConnection],
    native_efforts: NativeEffortLookup | None = None,
) -> tuple[ReasoningEffort, ...]:
    """Return the reasoning-effort levels a profile's route declares.

    Deployment declarations take precedence. Built-in routes consult provider
    capabilities, registry metadata and the documented fallback for the model.
    Other profiles declare their levels. Subscription routes send no level.
    """
    if profile.auth_type == "subscription":
        return ()
    connection = matching_model_connection(profile, connections)
    if connection is None:
        return profile.reasoning_efforts
    if (declared := connection.declared_model(profile.model)) is not None:
        return declared.reasoning_efforts
    table = _BUILT_IN_REASONING_EFFORTS.get(connection.connection_id)
    if connection.source == "built-in" and table is not None:
        model_id = connection.provider_model_id(profile.model)
        if native_efforts is not None:
            reported = native_efforts(connection, profile.model)
            if reported is not None:
                return _encodable_anthropic_efforts(profile, model_id, reported)
        return _built_in_reasoning_efforts(connection.connection_id, table, model_id)
    return profile.reasoning_efforts


def require_supported_reasoning_effort(
    profile: ModelProfile,
    connections: Iterable[ModelConnection],
    native_efforts: NativeEffortLookup | None = None,
) -> None:
    """Refuse a selected level that the profile's route does not declare.

    Saving, selecting and starting an agent turn share this check, so every interface
    reports the same diagnostic and no other level is ever substituted.
    """
    level = profile.reasoning_effort
    if level is None:
        return
    if level not in REASONING_EFFORTS:
        # A level stored outside the gateway, such as an edited session file, is refused here.
        known = ", ".join(REASONING_EFFORTS)
        raise ModelSettingsError(f"unknown reasoning effort: {level}; Heartwood recognizes {known}")
    supported = route_reasoning_efforts(profile, connections, native_efforts)
    if not supported:
        raise ModelSettingsError(
            f"reasoning effort {level} is unavailable: "
            "this model route does not support reasoning-effort selection"
        )
    if level not in supported:
        raise ModelSettingsError(
            f"reasoning effort {level} is unavailable: "
            f"this model route supports {', '.join(supported)}"
        )


def _openhands_default(profile: ModelProfile) -> tuple[bool, str | None]:
    """Return the level OpenHands sends when Heartwood sends none, and whether it is known."""
    if profile.auth_type == "subscription":
        return True, None
    try:
        return openhands_default_reasoning_effort(profile.model, profile.base_url)
    except OpenHandsModelError:
        return False, None


_SOURCE_LABELS = {"session": "this session", "profile": "model profile"}


def _default_summary(known: bool, default: str | None) -> str:
    if not known:
        return (
            "Whether OpenHands sends its default level depends on model metadata "
            "this provider supplies at request time, so it is not known in advance."
        )
    if default is None:
        return "No level is sent, so the provider default applies."
    return f"OpenHands sends its default, {default}, for this model."


def reasoning_effort_projection(
    profile: ModelProfile,
    connections: Iterable[ModelConnection],
    native_efforts: NativeEffortLookup | None = None,
    *,
    session_level: str | None = None,
) -> ReasoningEffortResponse:
    """Return the shared presentation of the level sent from the next agent turn.

    ``selected`` is what Heartwood sends: the session's override, otherwise the
    profile's level. Without either, ``openhands_default`` is derived from OpenHands'
    offline model features and is never recorded as sent.
    """
    connections = tuple(connections)
    effective = effective_reasoning_profile(profile, session_level)
    supported = route_reasoning_efforts(effective, connections, native_efforts)
    known, default = _openhands_default(effective)
    source: Literal["session", "profile"] | None = (
        "session"
        if session_level is not None
        else "profile"
        if profile.reasoning_effort is not None
        else None
    )
    refused = False
    try:
        require_supported_reasoning_effort(effective, connections, native_efforts)
    except ModelSettingsError as error:
        refused = True
        message = str(error)
        summary = f"{message[:1].upper()}{message[1:]}. Agent turns are refused until it changes."
    else:
        if source == "session":
            summary = f"Sends {effective.reasoning_effort}, set for this session."
        elif source == "profile":
            summary = f"Sends {effective.reasoning_effort}, from the model profile."
        else:
            summary = f"Not selected. {_default_summary(known, default)}"
        summary += (
            f" Supported: {', '.join(supported)}."
            if supported
            else " This model route does not support reasoning-effort selection."
        )
    if source is not None:
        label = f"{effective.reasoning_effort} ({_SOURCE_LABELS[source]}" + (
            ", refused by this route)" if refused else ")"
        )
    elif not known:
        label = "not selected (default set at request time)"
    elif default is None:
        label = "not selected (none sent)"
    else:
        label = f"not selected (OpenHands default {default})"
    return {
        "selected": effective.reasoning_effort,
        "source": source,
        "label": label,
        "profile_level": profile.reasoning_effort,
        "session_level": cast(ReasoningEffort | None, session_level),
        "supported": list(supported),
        "openhands_default": default,
        "openhands_default_known": known,
        "summary": summary,
    }


def effective_reasoning_profile(profile: ModelProfile, session_level: str | None) -> ModelProfile:
    """Return the profile a session's turns use: its override replaces the profile level."""
    if session_level is None:
        return profile
    return replace(profile, reasoning_effort=cast(ReasoningEffort, session_level))


def route_policy_decision(
    profile: ModelProfile,
    policy: PolicyProfile,
    connections: Iterable[ModelConnection],
) -> ModelCallDecision:
    """Return the policy decision for a profile's route, as each model call receives it.

    Selection, validation and readiness share it, so none of them can admit a route
    that the policy refuses before a model call.
    """
    return ModelPolicyEngine(policy).evaluate(
        endpoint=profile.policy_endpoint,
        capability_tier=profile.capability_tier,
        credential_reference=profile.credential_reference,
        data_handling=route_data_handling(profile, connections),
        decision_id=f"model-profile-{profile.profile_id}",
        purpose=(
            "selected Heartwood-managed model"
            if profile.profile_id == "heartwood"
            else f"model profile {profile.profile_id}"
        ),
    )


_DESTINATION_TEXT = {
    "same-compute": "Content stays on the compute running this project",
    "institution-managed": "Content goes to an institution-managed service",
    "provider": "Content goes to the model provider",
    "operator-defined": "Content goes to a service defined by its operator",
}
_RETENTION_TEXT = {
    "deployment": "the deployment",
    "institution": "the institution's agreements",
    "provider": "the provider's terms",
    "service-operator": "the service operator",
}


def data_handling_summary(data_handling: ModelDataHandling | None) -> str:
    """Return the shared researcher-facing statement of a route's declared handling."""
    if data_handling is None:
        return "Data handling is not declared for this route."
    return (
        f"{_DESTINATION_TEXT[data_handling.destination]} ({data_handling.route}); "
        f"retention is governed by {_RETENTION_TEXT[data_handling.retention_authority]}. "
        "This is a declaration, not verified provider behavior."
    )


def active_model_connections(
    base_connections: Iterable[ModelConnection],
    configured_connections: Iterable[ModelConnection],
    *,
    allowed_connection_ids: Iterable[str],
) -> tuple[ModelConnection, ...]:
    """Return the one validated connection set used by readiness and execution."""
    allowed = frozenset(allowed_connection_ids)
    loaded = tuple(
        connection
        for connection in (*base_connections, *configured_connections)
        if connection.connection_id in allowed or connection.source == "platform"
    )
    for connection in loaded:
        connection.validate(configurable=connection.connection_id == "custom-api")
    connection_ids = [connection.connection_id for connection in loaded]
    if len(connection_ids) != len(set(connection_ids)):
        raise ModelCatalogError("model connection ids must be unique")
    return loaded


@dataclass(frozen=True, slots=True)
class ProviderModel:
    """Minimal model identity returned by an upstream catalog."""

    model_id: str
    display_name: str | None = None
    native_efforts: tuple[ReasoningEffort, ...] | None = None


@dataclass(frozen=True, slots=True)
class ModelCatalogEntry:
    """One normalized model choice presented to every Heartwood client."""

    model_id: str
    display_name: str
    execution_model: str
    availability: ModelAvailability
    reason: str
    context_window: int | None = None
    supports_tools: bool | None = None
    native_efforts: tuple[ReasoningEffort, ...] | None = None

    def safe_dict(self) -> dict[str, object]:
        """Return serializable model metadata."""
        payload = asdict(self)
        del payload["native_efforts"]
        return payload


@dataclass(frozen=True, slots=True)
class ModelCatalog:
    """Normalized catalog for one model connection."""

    connection: ModelConnection
    models: tuple[ModelCatalogEntry, ...]
    refreshed_at: int

    def safe_dict(self, env: Mapping[str, str]) -> dict[str, object]:
        """Return the shared web and CLI catalog representation."""
        return {
            "schema_version": "heartwood.model-catalog.v1",
            "connection": self.connection.safe_dict(env),
            "models": [model.safe_dict() for model in self.models],
            "refreshed_at": self.refreshed_at,
        }


class ModelLister(Protocol):
    """Provider SDK model-list operation used by the catalog service."""

    def __call__(
        self,
        connection: ModelConnection,
        api_key: str | None,
        /,
    ) -> Sequence[ProviderModel]: ...


class _EffortReport(BaseModel):
    generation: int = Field(ge=1)
    levels: tuple[ReasoningEffort, ...]


class _EffortRecord(BaseModel):
    generation: int = Field(ge=0)
    routes: dict[str, dict[str, _EffortReport]]


class ProviderEffortEvidence:
    """Share explicit Anthropic effort reports across gateways using one project."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self._lock_path = path.with_suffix(".lock")

    @staticmethod
    def applies(connection: ModelConnection) -> bool:
        """Limit retained evidence to the built-in Anthropic connection."""
        return (
            connection.source == "built-in"
            and connection.connection_id == "anthropic"
            and connection.protocol == "anthropic"
        )

    def _read(self) -> _EffortRecord:
        try:
            return _EffortRecord.model_validate_json(
                read_private_text(self._path, max_bytes=2_000_000), strict=True
            )
        except FileNotFoundError:
            return _EffortRecord(generation=0, routes={})

    def _write(self, record: _EffortRecord) -> None:
        write_private_json_atomic(self._path, record.model_dump(mode="json"))

    def reserve(self) -> int:
        """Allocate the request order before contacting the provider."""
        with native_file_lock(self._lock_path):
            current = self._read()
            current.generation += 1
            self._write(current)
            return current.generation

    @staticmethod
    def _route(connection: ModelConnection) -> str:
        route = (
            connection.connection_id,
            connection.model_prefix,
            connection.base_url,
            connection.catalog_endpoint,
            connection.policy_endpoint,
            connection.credential_reference,
        )
        return hashlib.sha256(json.dumps(route).encode()).hexdigest()

    def publish(
        self, connection: ModelConnection, generation: int, models: Sequence[ModelCatalogEntry]
    ) -> None:
        """Commit explicit reports only if no newer request reported that model's levels."""
        explicit = [entry for entry in models if entry.native_efforts is not None]
        if not explicit:
            return
        with native_file_lock(self._lock_path):
            current = self._read()
            reports = current.routes.setdefault(self._route(connection), {})
            changed = False
            for entry in explicit:
                previous = reports.get(entry.execution_model)
                if previous is not None and generation <= previous.generation:
                    continue
                assert entry.native_efforts is not None
                reports[entry.execution_model] = _EffortReport(
                    generation=generation, levels=entry.native_efforts
                )
                changed = True
            if changed:
                self._write(current)

    def native_efforts(
        self, connection: ModelConnection, model: str
    ) -> tuple[ReasoningEffort, ...] | None:
        """Read the atomic snapshot without acquiring a lock on the inference path."""
        if not self.applies(connection):
            return None
        try:
            report = self._read().routes.get(self._route(connection), {}).get(model)
        except (DurableFileError, ValidationError, OSError):
            return ()
        return None if report is None else report.levels


class ModelCatalogService:
    """Discover models with maintained SDKs and normalize OpenHands compatibility."""

    def __init__(
        self,
        *,
        openai_lister: ModelLister | None = None,
        anthropic_lister: ModelLister | None = None,
        subscription_lister: ModelLister | None = None,
        compatibility: Callable[
            [ModelConnection, str],
            tuple[ModelAvailability, str, int | None, bool | None],
        ]
        | None = None,
        cache_ttl_seconds: int = 300,
        env: Mapping[str, str] | None = None,
    ) -> None:
        self._env = dict(os.environ if env is None else env)
        self._openai_lister = openai_lister or (
            lambda connection, api_key: _list_openai_models(connection, api_key, env=self._env)
        )
        self._anthropic_lister = anthropic_lister or _list_anthropic_models
        self._subscription_lister = subscription_lister or _list_subscription_models
        self._compatibility = compatibility or _model_compatibility
        self._cache_ttl_seconds = cache_ttl_seconds
        self._discovery_lock = Lock()
        self._discovery_generation = 0
        self._published_generations: dict[str, int] = {}
        self._cache: dict[str, tuple[float, ModelCatalog]] = {}

    def discover(
        self,
        connection: ModelConnection,
        *,
        api_key: str | None,
        refresh: bool = False,
        effort_evidence: ProviderEffortEvidence | None = None,
    ) -> ModelCatalog:
        """Return a cached or freshly discovered catalog."""
        cached = self._cache.get(connection.connection_id)
        now = time.monotonic()
        if (
            not refresh
            and cached is not None
            and cached[1].connection == connection
            and now - cached[0] < self._cache_ttl_seconds
        ):
            return cached[1]
        with self._discovery_lock:
            self._discovery_generation += 1
            generation = self._discovery_generation
        evidence = (
            effort_evidence
            if effort_evidence is not None and effort_evidence.applies(connection)
            else None
        )
        try:
            evidence_generation = None if evidence is None else evidence.reserve()
            if connection.protocol == "static":
                discovered = tuple(
                    ProviderModel(model_id=model) for model in connection.static_models
                )
            elif connection.protocol == "anthropic":
                discovered = tuple(self._anthropic_lister(connection, api_key))
            elif connection.protocol == "subscription":
                discovered = tuple(self._subscription_lister(connection, api_key))
            else:
                discovered = tuple(self._openai_lister(connection, api_key))
        except ModelCatalogError:
            raise
        except Exception as error:
            code = _discovery_error_code(error)
            raise ModelCatalogError(backend_error_message(code), code=code) from error
        models = self._normalize(connection, discovered)
        catalog = ModelCatalog(
            connection=connection,
            models=models,
            refreshed_at=int(time.time()),
        )
        if evidence is not None and evidence_generation is not None:
            try:
                evidence.publish(connection, evidence_generation, models)
            except (DurableFileError, ValidationError, OSError) as error:
                raise ModelCatalogError("could not persist provider effort evidence") from error
        with self._discovery_lock:
            if generation < self._published_generations.get(connection.connection_id, 0):
                latest = self._cache.get(connection.connection_id)
                return (
                    latest[1]
                    if latest is not None and latest[1].connection == connection
                    else catalog
                )
            self._published_generations[connection.connection_id] = generation
            self._cache[connection.connection_id] = (now, catalog)
        return catalog

    def cached(self, connection_id: str) -> ModelCatalog | None:
        """Return the current cached catalog without triggering network access."""
        cached = self._cache.get(connection_id)
        if cached is None or time.monotonic() - cached[0] >= self._cache_ttl_seconds:
            return None
        return cached[1]

    def manual(self, connection: ModelConnection, model_id: str) -> ModelCatalog:
        """Create a one-model fallback when a custom API cannot list models."""
        if connection.connection_id != "custom-api":
            raise ModelCatalogError("manual model identifiers are allowed only for Custom API")
        models = self._normalize(connection, (ProviderModel(model_id=model_id),))
        if not models:
            raise ModelCatalogError("model_id must be a non-empty identifier without whitespace")
        catalog = ModelCatalog(
            connection=connection,
            models=models,
            refreshed_at=int(time.time()),
        )
        self._cache[connection.connection_id] = (time.monotonic(), catalog)
        return catalog

    def invalidate(self, connection_id: str) -> None:
        """Discard cached metadata for a connection."""
        self._cache.pop(connection_id, None)

    def _normalize(
        self,
        connection: ModelConnection,
        discovered: Sequence[ProviderModel],
    ) -> tuple[ModelCatalogEntry, ...]:
        unique: dict[str, ProviderModel] = {}
        for item in discovered:
            model_id = item.model_id.strip()
            if not model_id or any(character.isspace() for character in model_id):
                continue
            unique.setdefault(model_id, item)
        entries: list[ModelCatalogEntry] = []
        for model_id, item in unique.items():
            display_name = (item.display_name or model_id).strip() or model_id
            execution_model = (
                model_id
                if model_id.startswith(connection.model_prefix)
                else f"{connection.model_prefix}{model_id}"
            )
            declared = connection.declared_model(execution_model)
            availability, reason, context_window, supports_tools = (
                self._compatibility(connection, execution_model)
                if declared is None
                else _declared_compatibility(declared)
            )
            entries.append(
                ModelCatalogEntry(
                    model_id=model_id,
                    display_name=display_name,
                    native_efforts=item.native_efforts,
                    execution_model=execution_model,
                    availability=availability,
                    reason=reason,
                    context_window=context_window,
                    supports_tools=supports_tools,
                )
            )
        order = {"available": 0, "experimental": 1, "unsupported": 2}
        entries.sort(
            key=lambda item: (
                order[item.availability],
                item.display_name.casefold(),
                item.model_id,
            )
        )
        return tuple(entries)


BUILT_IN_MODEL_CONNECTIONS: tuple[ModelConnection, ...] = (
    ModelConnection(
        connection_id="heartwood",
        label="Run with Heartwood",
        protocol="openai-compatible",
        model_prefix="openai/",
        source="built-in",
        credential_kind="none",
        base_url="http://127.0.0.1:8765/v1",
        catalog_endpoint="http://127.0.0.1:8765/v1/models",
        policy_endpoint="http://127.0.0.1:8765/v1/chat/completions",
        description="Models served by the runtime Heartwood manages for this project.",
        data_handling=ModelDataHandling(
            destination="same-compute",
            retention_authority="deployment",
            route="Heartwood-managed inference server in this compute environment",
        ),
    ),
    ModelConnection(
        connection_id=OPENAI_SUBSCRIPTION_CONNECTION_ID,
        label="Sign in with ChatGPT",
        protocol="subscription",
        model_prefix="openai/",
        source="built-in",
        credential_kind="managed-identity",
        policy_endpoint=OPENAI_SUBSCRIPTION_ENDPOINT,
        catalog_endpoint=None,
        description="Codex models available through a ChatGPT Plus or Pro subscription.",
        subscription_vendor="openai",
        data_handling=ModelDataHandling(
            destination="provider",
            retention_authority="provider",
            route="OpenAI through the signed-in ChatGPT subscription",
        ),
    ),
    ModelConnection(
        connection_id="openai",
        label="OpenAI API",
        protocol="openai",
        model_prefix="openai/",
        source="built-in",
        credential_kind="environment",
        api_key_env="OPENAI_API_KEY",
        catalog_endpoint="https://api.openai.com/v1/models",
        policy_endpoint="https://api.openai.com/v1/chat/completions",
        description="Models available to the supplied OpenAI credential.",
        data_handling=ModelDataHandling(
            destination="provider", retention_authority="provider", route="OpenAI API"
        ),
    ),
    ModelConnection(
        connection_id="anthropic",
        label="Anthropic",
        protocol="anthropic",
        model_prefix="anthropic/",
        source="built-in",
        credential_kind="environment",
        api_key_env="ANTHROPIC_API_KEY",
        catalog_endpoint="https://api.anthropic.com/v1/models",
        policy_endpoint="https://api.anthropic.com/v1/messages",
        description="Models available to the supplied Anthropic credential.",
        data_handling=ModelDataHandling(
            destination="provider", retention_authority="provider", route="Anthropic API"
        ),
    ),
    ModelConnection(
        connection_id="custom-api",
        label="Other compatible service",
        protocol="openai-compatible",
        model_prefix="openai/",
        source="user",
        credential_kind="environment",
        api_key_env="HEARTWOOD_CUSTOM_MODEL_API_KEY",
        catalog_endpoint=None,
        policy_endpoint=None,
        description="A service that implements the OpenAI API format.",
    ),
)


def model_connections_from_mapping(value: object) -> tuple[ModelConnection, ...]:
    """Validate configured connections and combine them with built-ins."""
    for connection in BUILT_IN_MODEL_CONNECTIONS:
        connection.validate(configurable=connection.connection_id == "custom-api")
    _reject_secret_values(value)
    try:
        manifest = ModelConnectionsManifest.model_validate(value)
    except ValidationError as error:
        details = "; ".join(
            f"{'.'.join(str(part) for part in item['loc']) or 'manifest'}: {item['msg']}"
            for item in error.errors(include_input=False, include_url=False)
        )
        raise ModelCatalogError(f"invalid model connections manifest: {details}") from None
    configured = tuple(_connection_from_manifest(item) for item in manifest.connections)
    connection_ids = [
        connection.connection_id for connection in (*BUILT_IN_MODEL_CONNECTIONS, *configured)
    ]
    if len(connection_ids) != len(set(connection_ids)):
        raise ModelCatalogError("model connection ids must be unique")
    return (*BUILT_IN_MODEL_CONNECTIONS, *configured)


def custom_model_connection(base_url: str, *, has_token: bool) -> ModelConnection:
    """Build a validated custom OpenAI-compatible connection."""
    normalized_base = base_url.strip().rstrip("/")
    _validate_base_url(normalized_base)
    requires_token = custom_model_connection_requires_token(normalized_base)
    credential_kind: CredentialKind = "environment" if has_token else "none"
    connection = ModelConnection(
        connection_id="custom-api",
        label="Custom API",
        protocol="openai-compatible",
        model_prefix="openai/",
        source="user",
        credential_kind=credential_kind,
        api_key_env="HEARTWOOD_CUSTOM_MODEL_API_KEY" if has_token else None,
        base_url=normalized_base,
        catalog_endpoint=f"{normalized_base}/models",
        policy_endpoint=f"{normalized_base}/chat/completions",
        description="A service that implements the OpenAI API format.",
    )
    if not has_token and requires_token:
        raise ModelCatalogError(
            "a remote custom API requires a token or managed platform connection"
        )
    connection.validate()
    return connection


def custom_model_connection_requires_token(base_url: str) -> bool:
    """Return whether a custom endpoint is remote and therefore needs a token."""
    normalized_base = base_url.strip().rstrip("/")
    _validate_base_url(normalized_base)
    parsed = urlsplit(normalized_base)
    return not (parsed.scheme == "http" and parsed.hostname in {"127.0.0.1", "::1", "localhost"})


def _connection_from_manifest(value: ModelConnectionManifest) -> ModelConnection:
    connection = ModelConnection(
        connection_id=value.connection_id,
        label=value.label,
        protocol=value.protocol,
        model_prefix=value.model_prefix,
        source=value.source,
        credential_kind=value.credential_kind,
        policy_endpoint=value.policy_endpoint,
        catalog_endpoint=value.catalog_endpoint,
        base_url=value.base_url,
        api_key_env=value.api_key_env,
        api_key_file=value.api_key_file,
        api_version=value.api_version,
        aws_region_name=value.aws_region_name,
        aws_profile_name=value.aws_profile_name,
        description=value.description,
        static_models=tuple(value.static_models),
        subscription_vendor=value.subscription_vendor,
        data_handling=value.data_handling,
        ca_file=value.ca_file,
    )
    connection.validate()
    return connection


def _list_openai_models(
    connection: ModelConnection,
    api_key: str | None,
    *,
    env: Mapping[str, str] | None = None,
) -> Sequence[ProviderModel]:
    module = import_module("openai")
    options: dict[str, object] = {
        "api_key": api_key or "not-required",
        "max_retries": _CATALOG_MAX_RETRIES,
        "timeout": _CATALOG_TIMEOUT_SECONDS,
    }
    if connection.base_url is not None:
        options["base_url"] = connection.base_url
    if connection.connection_id == "heartwood":
        require_managed_base_url(connection.base_url)
        options["http_client"] = managed_inference_client(os.environ if env is None else env)
    elif connection.ca_file is not None:
        # The connection's authorities alone, without proxies from the environment.
        options["http_client"] = httpx.Client(
            verify=ssl.create_default_context(cafile=connection.ca_file),
            trust_env=False,
            follow_redirects=False,
            timeout=_CATALOG_TIMEOUT_SECONDS,
        )
    client = module.OpenAI(**options)
    try:
        return tuple(
            ProviderModel(model_id=cast(str, model.id), display_name=None)
            for model in client.models.list()
        )
    finally:
        client.close()


def _anthropic_efforts(model: object) -> tuple[ReasoningEffort, ...] | None:
    effort = getattr(getattr(model, "capabilities", None), "effort", None)
    supported = getattr(effort, "supported", None)
    if supported is False:
        return ()
    if supported is not True:
        return None
    return tuple(
        level
        for level in REASONING_EFFORTS
        if getattr(getattr(effort, level, None), "supported", None) is True
    )


def _list_anthropic_models(
    connection: ModelConnection,
    api_key: str | None,
) -> Sequence[ProviderModel]:
    if not api_key:
        raise ModelCatalogError("model connection credential is unavailable")
    module = import_module("anthropic")
    options: dict[str, object] = {
        "api_key": api_key,
        "max_retries": _CATALOG_MAX_RETRIES,
        "timeout": _CATALOG_TIMEOUT_SECONDS,
    }
    if connection.base_url is not None:
        options["base_url"] = connection.base_url
    client = module.Anthropic(**options)
    try:
        return tuple(
            ProviderModel(
                model_id=cast(str, model.id),
                display_name=cast(str | None, getattr(model, "display_name", None)),
                native_efforts=_anthropic_efforts(model),
            )
            for model in client.models.list()
        )
    finally:
        client.close()


def _list_subscription_models(
    connection: ModelConnection,
    api_key: str | None,  # noqa: ARG001
) -> Sequence[ProviderModel]:
    if connection.subscription_vendor != "openai":
        raise ModelCatalogError("unsupported model subscription provider")
    return tuple(
        ProviderModel(model_id=model_id) for model_id in OpenHandsOpenAISubscription().models()
    )


def _model_compatibility(
    connection: ModelConnection,
    execution_model: str,
) -> tuple[ModelAvailability, str, int | None, bool | None]:
    prepare_openhands_import()
    verified = _verified_openhands_models(connection)
    model_name = connection.provider_model_id(execution_model)
    if connection.protocol == "subscription":
        return "available", "Provided by the pinned OpenHands subscription registry", None, True
    if execution_model in verified or model_name in verified:
        return "available", "Verified by the pinned OpenHands SDK", None, True
    try:
        litellm = import_module("litellm")
        model_info = cast(dict[str, Any], litellm.get_model_info(model=execution_model))
    except Exception:
        return "experimental", "Not verified by the pinned OpenHands SDK", None, None
    mode = model_info.get("mode")
    context_window = model_info.get("max_input_tokens") or model_info.get("max_tokens")
    resolved_context = context_window if isinstance(context_window, int) else None
    try:
        supports_tools = bool(litellm.supports_function_calling(model=execution_model))
    except Exception:
        supports_tools = None
    if isinstance(mode, str) and mode != "chat":
        return "unsupported", f"LiteLLM classifies this as {mode}", resolved_context, supports_tools
    return (
        "experimental",
        "Available from the provider but not verified by the pinned OpenHands SDK",
        resolved_context,
        supports_tools,
    )


def _declared_compatibility(
    metadata: PlatformModelMetadata,
) -> tuple[ModelAvailability, str, int | None, bool | None]:
    context_window = metadata.context_window_tokens
    if not _API_MODES.intersection(metadata.protocols):
        return (
            "unsupported",
            "The deployment declares no protocol Heartwood supports: "
            + ", ".join(metadata.protocols),
            context_window,
            metadata.supports_tool_calls,
        )
    # The operator's declaration stands in for OpenHands verification of the model.
    return "available", "Declared by the deployment", context_window, metadata.supports_tool_calls


def declared_input_limit(metadata: PlatformModelMetadata) -> int | None:
    """Return the declared input limit, or the window less the output limit when both are known."""
    if metadata.max_input_tokens is not None:
        return metadata.max_input_tokens
    if metadata.context_window_tokens is not None and metadata.max_output_tokens is not None:
        remainder = metadata.context_window_tokens - metadata.max_output_tokens
        return remainder if remainder > 0 else None
    return None


def declared_api_mode(metadata: PlatformModelMetadata) -> ApiMode | None:
    """Return the one declared OpenHands API mode, or None to let OpenHands choose."""
    modes = sorted(_API_MODES.intersection(metadata.protocols))
    return cast(ApiMode, modes[0]) if len(modes) == 1 else None


def _verified_openhands_models(connection: ModelConnection) -> set[str]:
    try:
        module = import_module("openhands.sdk.llm.utils.verified_models")
        models = cast(dict[str, list[str]], module.VERIFIED_MODELS)
    except Exception:
        return set()
    provider = "anthropic" if connection.protocol == "anthropic" else "openai"
    return set(models.get(provider, ()))


def _discovery_error_code(error: Exception) -> BackendErrorCode:
    """Classify a discovery failure as the agent runtime classifies the same response."""
    # Provider SDKs report HTTP refusals by status; an expired or refused credential is
    # 401 or 403, which the runtime vocabulary leaves unclassified for a 403.
    if getattr(error, "status_code", None) in {401, 403}:
        return BackendErrorCode.PROVIDER_AUTHENTICATION_FAILED
    prepare_openhands_import()
    from openhands.sdk.event.error_classification import classify_exception

    from heartwood.gateway._openhands_failures import classified_error_code

    code = classified_error_code(
        classify_exception(error),
        fallback=BackendErrorCode.PROVIDER_UNAVAILABLE,
    )
    # A model list involves no agent action, so other runtime outcomes do not apply.
    return code if code in _DISCOVERY_ERROR_CODES else BackendErrorCode.PROVIDER_UNAVAILABLE


_DISCOVERY_ERROR_CODES = frozenset(
    {
        BackendErrorCode.PROVIDER_AUTHENTICATION_FAILED,
        BackendErrorCode.PROVIDER_QUOTA_EXHAUSTED,
        BackendErrorCode.PROVIDER_RATE_LIMITED,
        BackendErrorCode.MODEL_CONFIGURATION_INVALID,
        BackendErrorCode.PROVIDER_UNAVAILABLE,
    }
)


def _validate_endpoint(value: str, name: str) -> None:
    try:
        normalized = normalize_endpoint(value)
    except PolicyInputError as error:
        raise ModelCatalogError(f"invalid {name}: {error}") from error
    if normalized != value:
        raise ModelCatalogError(f"{name} must be normalized as {normalized}")


def _validate_base_url(value: str) -> None:
    parsed = urlsplit(value)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ModelCatalogError("base_url must be an absolute HTTP or HTTPS URL")
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ModelCatalogError("base_url cannot contain credentials, a query, or a fragment")
    try:
        port = parsed.port
    except ValueError as error:
        raise ModelCatalogError("base_url contains an invalid port") from error
    if port == 0:
        raise ModelCatalogError("base_url contains an invalid port")
    if parsed.scheme == "http" and parsed.hostname not in {"127.0.0.1", "::1", "localhost"}:
        raise ModelCatalogError("remote model connections require HTTPS")


def _origin(value: str) -> tuple[str, str | None, int | None]:
    parsed = urlsplit(value)
    return parsed.scheme, parsed.hostname, parsed.port


def _reject_secret_values(value: object) -> None:
    if isinstance(value, dict):
        for key, nested in value.items():
            normalized = str(key).lower().replace("-", "_")
            if any(marker in normalized for marker in _SECRET_FIELD_MARKERS) and key not in {
                "api_key_env",
                "api_key_file",
            }:
                raise ModelCatalogError("model connections cannot contain inline secret values")
            _reject_secret_values(nested)
    elif isinstance(value, list):
        for nested in value:
            _reject_secret_values(nested)
