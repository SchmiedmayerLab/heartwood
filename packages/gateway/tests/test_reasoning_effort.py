# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""Reasoning-effort selection, owned by the gateway and exercised against the inference fake.

The deployment declares the levels of one model route. Selection, refusal, the OpenHands
model configuration, the request on the wire, and the per-turn session and audit records
are checked at the gateway; interfaces only present the shared projection.
"""

from __future__ import annotations

import argparse
import json
import socket
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Event, Thread
from types import SimpleNamespace
from typing import cast
from uuid import uuid4

import httpx
import pytest
import tomli_w
from openhands.sdk import LLM, Message, TextContent
from openhands.sdk.llm.options.chat_options import select_chat_options
from openhands.sdk.llm.options.responses_options import select_responses_options

import heartwood.gateway._model_catalog as model_catalog_module
import heartwood.gateway._openhands_sdk as openhands_sdk_module
from heartwood.cli._interactive import InteractiveSession
from heartwood.cli._models import _handle_models, configure_models
from heartwood.core_adapter import SessionResult, SessionService
from heartwood.gateway import (
    ModelCatalogError,
    ModelCatalogService,
    ModelProfile,
    ModelSettingsError,
    OpenHandsSdkBackend,
    ProjectContext,
    ProviderModel,
    RestGateway,
    RestRequest,
    SessionGateway,
    load_project_deployment,
)
from heartwood.gateway._deployment import ProjectDeployment
from heartwood.gateway._model_catalog import (
    _ANTHROPIC_LEVELS,
    _OPENAI_LEVELS,
    BUILT_IN_MODEL_CONNECTIONS,
    ProviderEffortEvidence,
    _anthropic_efforts,
    reasoning_effort_projection,
    require_supported_reasoning_effort,
    route_reasoning_efforts,
)
from heartwood.gateway._openhands_models import openhands_default_reasoning_effort
from heartwood.gateway._openhands_sdk import _llm_options
from heartwood.gateway._subscriptions import OPENAI_SUBSCRIPTION_ENDPOINT
from heartwood.gateway.platform_fakes import INFERENCE_API_KEY, FakeInference, serve
from heartwood.notebook import NotebookSession, build_widget_spec
from heartwood.schemas import ReasoningEffort
from heartwood.session import (
    CommandKind,
    EventKind,
    SessionCommand,
    SessionEvent,
    new_command_id,
)

_KEY = "HEARTWOOD_SYNTHETIC_PLATFORM_KEY"
_CONNECTION = "synthetic-platform"
_DECLARED = "synthetic-reasoning"
_UNDECLARED = "synthetic-plain"
_LEVELS = ("low", "medium", "high")
_UNSUPPORTED = "reasoning effort xhigh is unavailable: this model route supports low, medium, high"
_NO_SUPPORT = (
    "reasoning effort low is unavailable: "
    "this model route does not support reasoning-effort selection"
)


@pytest.fixture(autouse=True)
def _fast_runtime(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    # OpenHands resolves its sign-in directory under HOME; keep it synthetic.
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("LITELLM_LOCAL_ANTHROPIC_BETA_HEADERS", "True")
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
    monkeypatch.setattr(openhands_sdk_module, "_AGENT_LLM_LOCAL_MAX_ATTEMPTS", 1)
    monkeypatch.setattr(openhands_sdk_module, "_AGENT_LLM_RETRY_MIN_WAIT_SECONDS", 0)
    monkeypatch.setattr(openhands_sdk_module, "_AGENT_LLM_RETRY_MAX_WAIT_SECONDS", 0)
    monkeypatch.setattr(openhands_sdk_module, "_AGENT_PROGRESS_POLL_SECONDS", 0.01)


@pytest.fixture
def inference() -> Iterator[tuple[FakeInference, str]]:
    fake = FakeInference(models=(_DECLARED, _UNDECLARED))
    with serve(fake.app) as origin:
        yield fake, f"{origin}/v1"


@pytest.fixture
def gateway(tmp_path: Path, inference: tuple[FakeInference, str]) -> Iterator[SessionGateway]:
    _fake, base_url = inference
    workspace = tmp_path / "research"
    workspace.mkdir()
    state_parent = tmp_path / "protected"
    state_parent.mkdir(mode=0o700)
    identity = str(uuid4())
    record = {
        "schema_version": "heartwood.project-deployment.v1",
        "project_id": identity,
        "workspace": str(workspace),
        "state_root": str(state_parent / identity),
        "policy": {
            "policy_id": "synthetic-platform",
            "platform_id": "generic",
            "allowed_model_endpoints": [f"{base_url}/chat/completions"],
            "allowed_model_catalog_endpoints": [f"{base_url}/models"],
            "allowed_capability_tiers": ["supervised", "experimental"],
            "allowed_action_review_modes": ["review-all"],
            "credential_allowlist": [_KEY],
            "allowed_data_destinations": ["institution-managed"],
        },
        "model_connections": {
            "schema_version": "heartwood.model-connections.v1",
            "connections": [
                {
                    "connection_id": _CONNECTION,
                    "label": "Synthetic Platform Models",
                    "protocol": "openai-compatible",
                    "model_prefix": "openai/",
                    "credential_kind": "environment",
                    "api_key_env": _KEY,
                    "base_url": base_url,
                    "catalog_endpoint": f"{base_url}/models",
                    "policy_endpoint": f"{base_url}/chat/completions",
                    "data_handling": {
                        "destination": "institution-managed",
                        "retention_authority": "institution",
                        "route": "Synthetic platform inference service",
                    },
                }
            ],
        },
        "model_metadata": {
            "schema_version": "heartwood.platform-model-metadata.v1",
            "models": [
                {
                    "connection_id": _CONNECTION,
                    "model_id": _DECLARED,
                    "protocols": ["chat"],
                    "context_window_tokens": 32_768,
                    "max_output_tokens": 1_024,
                    "supports_tool_calls": False,
                    "reasoning_efforts": list(_LEVELS),
                },
                {
                    "connection_id": _CONNECTION,
                    "model_id": _UNDECLARED,
                    "protocols": ["chat"],
                    "context_window_tokens": 32_768,
                    "max_output_tokens": 1_024,
                    "supports_tool_calls": False,
                },
            ],
        },
    }
    manifest = tmp_path / "deployment.toml"
    manifest.write_text(tomli_w.dumps(record))
    manifest.chmod(0o600)
    deployment: ProjectDeployment = load_project_deployment(
        manifest, project_root=workspace, env={}
    )
    service = SessionGateway(deployment=deployment, env={_KEY: INFERENCE_API_KEY})
    try:
        yield service
    finally:
        service.stop()


def _profile(**changes: object) -> ModelProfile:
    profile = ModelProfile(
        profile_id="custom-route",
        model="openai/synthetic-alias",
        policy_endpoint="https://models.example.invalid/v1/chat/completions",
        base_url="https://models.example.invalid/v1",
        api_key_env="SYNTHETIC_KEY",
    )
    return replace(profile, **changes)  # type: ignore[arg-type]


@pytest.mark.parametrize("level", _LEVELS)
def test_each_declared_level_reaches_the_openhands_model_configuration(level: str) -> None:
    profile = _profile(reasoning_effort=level, reasoning_efforts=_LEVELS)
    llm = LLM(**_llm_options(profile, api_key="synthetic", extra_body={}))

    assert llm.reasoning_effort == level
    assert llm.enable_encrypted_reasoning is False
    # The route declares the level, so OpenHands sends it for an alias it does not know.
    assert select_chat_options(llm, {}, has_tools=True)["reasoning_effort"] == level


def test_a_selected_level_on_a_responses_route_requests_no_encrypted_reasoning() -> None:
    profile = _profile(reasoning_effort="low", reasoning_efforts=_LEVELS)
    llm = LLM(**_llm_options(profile, api_key="synthetic", extra_body={}, api_mode="responses"))
    options = select_responses_options(llm, {}, include=None, store=None)

    assert options["reasoning"]["effort"] == "low"
    assert "include" not in options


def test_a_profile_without_a_level_keeps_the_model_configuration() -> None:
    options = _llm_options(_profile(), api_key="synthetic", extra_body={})
    declared_only = _llm_options(
        _profile(reasoning_efforts=_LEVELS), api_key="synthetic", extra_body={}
    )
    llm = LLM(**options)

    assert options == declared_only
    assert "reasoning_effort" not in options
    assert "capability_overrides" not in options
    # Without a selection the OpenHands default applies, as it did before.
    assert llm.reasoning_effort == LLM(model="openai/synthetic-alias").reasoning_effort
    assert llm.capability_overrides == {}
    assert "reasoning_effort" not in select_chat_options(llm, {}, has_tools=True)


def test_profiles_reject_unknown_and_repeated_levels() -> None:
    with pytest.raises(ModelSettingsError, match="unknown reasoning effort: turbo"):
        _profile(reasoning_effort="turbo").validate()
    with pytest.raises(ModelSettingsError, match="must not repeat"):
        _profile(reasoning_efforts=("low", "low")).validate()


def _turn(gateway: SessionGateway, session_id: str, prompt: str) -> tuple[SessionEvent, ...]:
    gateway.handle(
        SessionCommand(
            command_id=new_command_id(session_id, CommandKind.CHAT),
            session_id=session_id,
            kind=CommandKind.CHAT,
            actor_id="human",
            created_at="2026-12-01T00:00:00Z",
            payload={"prompt": prompt},
        )
    )
    deadline = time.monotonic() + 15
    while not gateway.wait_for_session_idle(session_id=session_id, timeout=0.05):
        assert time.monotonic() < deadline, "the turn did not settle"
    return gateway.replay_events(session_id=session_id)


def _recorded_levels(gateway: SessionGateway, session_id: str) -> tuple[list[object], list[object]]:
    events = [
        cast(dict[str, object], event.payload["model_profile"]).get("reasoning_effort")
        for event in gateway.replay_events(session_id=session_id)
        if event.kind == EventKind.MODEL_CALL_DECISION_RECORDED
    ]
    gateway.handle(
        SessionCommand(
            command_id=new_command_id(session_id, CommandKind.AUDIT_EXPORT),
            session_id=session_id,
            kind=CommandKind.AUDIT_EXPORT,
            actor_id="human",
            created_at="2026-12-01T00:00:00Z",
        )
    )
    audit = [
        record["payload"]["model_profile"]["reasoning_effort"]
        for line in gateway.audit_export(session_id)["content"].splitlines()
        if (record := json.loads(line))["event_type"] == "model_call.decision.recorded"
    ]
    return events, audit


def test_a_selected_level_is_sent_from_the_next_turn_and_recorded_per_turn(
    gateway: SessionGateway, inference: tuple[FakeInference, str]
) -> None:
    fake, _base_url = inference
    gateway.connect_model(_CONNECTION, _DECLARED)
    assert gateway.model_settings()["reasoning_effort"] == {
        "selected": None,
        "source": None,
        "profile_level": None,
        "session_level": None,
        "supported": list(_LEVELS),
        "openhands_default": None,
        "openhands_default_known": True,
        "label": "not selected (none sent)",
        "summary": (
            "Not selected. No level is sent, so the provider default applies. "
            "Supported: low, medium, high."
        ),
    }
    session_id = gateway.create_session("Reasoning effort")["session_id"]

    sequence: list[str | None] = [None, *_LEVELS, None]
    for index, level in enumerate(sequence):
        if index:
            gateway.select_reasoning_effort(level)
        _turn(gateway, session_id, f"Answer turn {index} without tools.")

    assert [body.get("reasoning_effort") for body in fake.chat_requests] == sequence
    assert _recorded_levels(gateway, session_id) == (sequence, sequence)


def test_unsupported_levels_are_refused_with_one_diagnostic_in_every_interface(
    gateway: SessionGateway, capsys: pytest.CaptureFixture[str]
) -> None:
    gateway.connect_model(_CONNECTION, _DECLARED)
    rest = RestGateway(gateway)
    notebook = NotebookSession(gateway=gateway)
    terminal = InteractiveSession(gateway=gateway, session_id="terminal")

    with pytest.raises(ModelSettingsError) as refused:
        gateway.select_reasoning_effort("xhigh")
    response = rest.handle(
        RestRequest(
            method="PUT",
            path="/settings/models/reasoning-effort",
            body=json.dumps({"reasoning_effort": "xhigh"}),
        )
    )
    with pytest.raises(ModelSettingsError) as notebook_refused:
        notebook.select_reasoning_effort("xhigh")
    result = terminal.submit("/effort xhigh")
    parser = argparse.ArgumentParser(prog="heartwood models")
    configure_models(parser)
    with pytest.raises(SystemExit):
        _handle_models(parser, gateway, parser.parse_args(["effort", "xhigh"]))

    assert str(refused.value) == _UNSUPPORTED
    assert response.status_code == 422
    assert response.body["error"] == _UNSUPPORTED
    assert str(notebook_refused.value) == _UNSUPPORTED
    assert (result.error, result.message) == (True, _UNSUPPORTED)
    assert _UNSUPPORTED in capsys.readouterr().err
    assert gateway.model_settings()["reasoning_effort"]["selected"] is None  # type: ignore[index]


def test_a_route_without_declared_levels_refuses_every_level(gateway: SessionGateway) -> None:
    gateway.connect_model(_CONNECTION, _UNDECLARED)
    projection = gateway.model_settings()["reasoning_effort"]

    with pytest.raises(ModelSettingsError) as refused:
        gateway.select_reasoning_effort("low")
    profile = gateway.settings_store.load().profile()
    with pytest.raises(ModelSettingsError) as saved:
        gateway.save_model_profile(replace(profile, reasoning_effort="low"))

    assert projection == {
        "selected": None,
        "source": None,
        "profile_level": None,
        "session_level": None,
        "supported": [],
        "openhands_default": None,
        "openhands_default_known": True,
        "label": "not selected (none sent)",
        "summary": (
            "Not selected. No level is sent, so the provider default applies. "
            "This model route does not support reasoning-effort selection."
        ),
    }
    assert str(refused.value) == str(saved.value) == _NO_SUPPORT


def test_reconnecting_preserves_effort_only_for_the_same_model_route(
    gateway: SessionGateway,
) -> None:
    gateway.connect_model(_CONNECTION, _DECLARED)
    gateway.select_reasoning_effort("high")

    gateway.connect_model(_CONNECTION, _DECLARED)
    assert gateway.settings_store.load().profile().reasoning_effort == "high"

    gateway.connect_model(_CONNECTION, _UNDECLARED)
    assert gateway.settings_store.load().profile().reasoning_effort is None


def test_saving_a_profile_validates_its_level_against_the_deployment_declaration(
    gateway: SessionGateway,
) -> None:
    gateway.connect_model(_CONNECTION, _DECLARED)
    profile = gateway.settings_store.load().profile()

    with pytest.raises(ModelSettingsError) as unsupported:
        gateway.save_model_profile(replace(profile, reasoning_effort="xhigh"))
    with pytest.raises(ModelSettingsError) as replaced:
        # The deployment declaration replaces levels the profile declares itself.
        gateway.save_model_profile(
            replace(profile, reasoning_efforts=("xhigh",), reasoning_effort="xhigh")
        )
    with pytest.raises(ModelSettingsError, match="unknown reasoning effort: turbo"):
        gateway.select_reasoning_effort("turbo")
    gateway.save_model_profile(replace(profile, reasoning_effort="medium"))

    assert str(unsupported.value) == str(replaced.value) == _UNSUPPORTED
    assert gateway.model_settings()["reasoning_effort"]["selected"] == "medium"  # type: ignore[index]


def test_a_level_changed_in_one_interface_is_shown_in_the_others(
    gateway: SessionGateway, capsys: pytest.CaptureFixture[str]
) -> None:
    gateway.connect_model(_CONNECTION, _DECLARED)
    response = RestGateway(gateway).handle(
        RestRequest(
            method="PUT",
            path="/settings/models/reasoning-effort",
            body=json.dumps({"reasoning_effort": "high"}),
        )
    )
    notebook = NotebookSession(gateway=gateway).reasoning_effort()
    terminal = InteractiveSession(gateway=gateway, session_id="terminal").submit("/effort")
    parser = argparse.ArgumentParser(prog="heartwood models")
    configure_models(parser)
    assert _handle_models(parser, gateway, parser.parse_args(["effort"])) == 0

    summary = "Sends high, from the model profile. Supported: low, medium, high."
    assert response.status_code == 200
    assert response.body["reasoning_effort"] == {
        "selected": "high",
        "source": "profile",
        "profile_level": "high",
        "session_level": None,
        "supported": list(_LEVELS),
        "openhands_default": None,
        "openhands_default_known": True,
        "label": "high (model profile)",
        "summary": summary,
    }
    assert notebook == response.body["reasoning_effort"]
    assert terminal.message is not None
    assert terminal.message.startswith(f"Reasoning effort: high (model profile)\n{summary}")
    assert capsys.readouterr().out == f"Reasoning effort: high (model profile)\n{summary}\n"


def test_a_level_set_outside_the_gateway_command_is_refused_at_the_turn(
    gateway: SessionGateway, inference: tuple[FakeInference, str]
) -> None:
    fake, _base_url = inference
    gateway.connect_model(_CONNECTION, _DECLARED)
    settings = gateway.settings_store.load()
    # Stored settings that bypass the gateway command keep no undeclared level.
    gateway.settings_store.save(
        settings.with_profile(replace(settings.profile(), reasoning_effort="xhigh"))
    )
    session_id = gateway.create_session("Stale level")["session_id"]

    events = _turn(gateway, session_id, "Answer without tools.")

    assert fake.chat_requests == []
    assert [
        event.payload.get("reason") for event in events if event.kind == EventKind.ERROR_RECORDED
    ] == [_UNSUPPORTED]
    assert gateway.model_settings()["reasoning_effort"]["summary"] == (  # type: ignore[index]
        f"{_UNSUPPORTED.capitalize()}. Agent turns are refused until it changes."
    )


def test_the_agent_has_no_tool_or_argument_that_changes_the_level(
    gateway: SessionGateway,
) -> None:
    gateway.connect_model(_CONNECTION, _DECLARED)
    gateway.select_reasoning_effort("medium")
    backend = gateway._backend(
        model_settings=gateway.settings_store.load(),
        selected_model=None,
        session_id="agent-tools",
    )
    assert isinstance(backend, OpenHandsSdkBackend)
    conversation = backend._get_conversation()
    conversation._ensure_agent_ready()  # type: ignore[attr-defined]
    agent = conversation.state.agent
    # The definitions the model receives, including every argument it can supply.
    tool_schemas = json.dumps(
        [tool.to_openai_tool() for tool in agent.tools_map.values()], default=str
    )

    assert agent.llm.reasoning_effort == "medium"
    assert '"command"' in tool_schemas  # the terminal's arguments are part of the check
    assert "reasoning_effort" not in tool_schemas
    assert "capability_overrides" not in tool_schemas
    assert not any("llm" in name.lower() for name in agent.tools_map)
    backend.close()


def test_a_subscription_route_supports_no_level() -> None:
    # OpenHands sends no reasoning effort on a subscription route, so none can be selected.
    profile = ModelProfile(
        profile_id="openai-subscription",
        model="openai/gpt-synthetic",
        policy_endpoint=OPENAI_SUBSCRIPTION_ENDPOINT,
        credential_kind="managed-identity",
        auth_type="subscription",
        subscription_vendor="openai",
        reasoning_effort="low",
        reasoning_efforts=("low",),
    )
    profile.validate()

    with pytest.raises(ModelSettingsError) as refused:
        require_supported_reasoning_effort(profile, ())

    assert str(refused.value) == _NO_SUPPORT


def _built_in_profile(connection_id: str, model: str) -> ModelProfile:
    connection = next(
        item for item in BUILT_IN_MODEL_CONNECTIONS if item.connection_id == connection_id
    )
    return ModelProfile(
        profile_id=connection_id,
        model=f"{connection.model_prefix}{model}",
        policy_endpoint=connection.request_endpoint(f"{connection.model_prefix}{model}"),
        api_key_env=connection.api_key_env,
    )


@pytest.mark.parametrize(
    ("connection_id", "model", "levels"),
    [
        ("openai", "gpt-5-2025-08-07", ("minimal", "low", "medium", "high")),
        ("openai", "gpt-5.1", ("none", "low", "medium", "high")),
        ("anthropic", "claude-opus-4-5-20251101", ("low", "medium", "high")),
        ("openai", "gpt-4o", ()),
        ("anthropic", "claude-3-haiku-20240307", ()),
    ],
)
def test_built_in_connections_declare_levels_for_known_models_only(
    connection_id: str, model: str, levels: tuple[str, ...]
) -> None:
    profile = _built_in_profile(connection_id, model)

    assert route_reasoning_efforts(profile, BUILT_IN_MODEL_CONNECTIONS) == levels
    # A profile cannot add levels to a built-in provider route.
    widened = replace(profile, reasoning_efforts=("low",), reasoning_effort="low")
    if "low" not in levels:
        with pytest.raises(ModelSettingsError, match="reasoning effort low is unavailable"):
            require_supported_reasoning_effort(widened, BUILT_IN_MODEL_CONNECTIONS)


@pytest.mark.parametrize(
    ("table", "provider"),
    [(_OPENAI_LEVELS, "openai"), (_ANTHROPIC_LEVELS, "anthropic")],
)
def test_built_in_level_tables_agree_with_the_bundled_model_map(
    table: object, provider: str
) -> None:
    from litellm import model_cost

    for models, levels in cast(tuple[tuple[tuple[str, ...], tuple[str, ...]], ...], table):
        for model in models:
            entry = model_cost.get(model)
            if entry is None:
                assert model == "gpt-6.3-astra"
                continue
            assert entry["litellm_provider"] == provider, model
            assert entry["supports_reasoning"] is True, model
            for level in ("none", "minimal", "low", "xhigh", "max"):
                flag = entry.get(f"supports_{level}_reasoning_effort")
                if flag is not None:
                    assert flag == (level in levels), (model, level)
            if explicit := entry.get("reasoning_effort_levels"):
                assert tuple(explicit) == levels, model


def test_the_openhands_default_is_derived_offline_and_never_recorded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Lookups swallow errors, so every attempt is recorded instead of only raised.
    attempts: list[str] = []

    def record(name: str) -> Callable[..., None]:
        def attempt(*_args: object, **_kwargs: object) -> None:
            attempts.append(name)
            raise OSError("network access is blocked in this test")

        return attempt

    monkeypatch.setattr(socket.socket, "connect", record("connect"))
    monkeypatch.setattr(socket.socket, "connect_ex", record("connect_ex"))
    monkeypatch.setattr(socket, "getaddrinfo", record("getaddrinfo"))
    openhands_default_reasoning_effort.cache_clear()
    known = reasoning_effort_projection(
        _built_in_profile("openai", "gpt-5"), BUILT_IN_MODEL_CONNECTIONS
    )
    proxied = reasoning_effort_projection(
        _profile(
            model="litellm_proxy/synthetic-alias",
            policy_endpoint="https://models.example.invalid/v1/chat/completions",
        ),
        (),
    )
    llm = LLM(**_llm_options(_built_in_profile("openai", "gpt-5"), api_key="x", extra_body={}))

    assert (known["selected"], known["openhands_default"]) == (None, "high")
    assert known["openhands_default_known"] is True
    assert known["summary"].startswith(
        "Not selected. OpenHands sends its default, high, for this model."
    )
    # The derived default is what OpenHands itself sends without a selection.
    assert select_chat_options(llm, {}, has_tools=True)["reasoning_effort"] == "high"
    assert (proxied["openhands_default"], proxied["openhands_default_known"]) == (None, False)
    assert "not known in advance" in proxied["summary"]
    assert known["label"] == "not selected (OpenHands default high)"
    # Providers whose model metadata or sign-in can reach the network are not looked up.
    for model in (
        "huggingface/meta-llama/Llama-3",
        "ollama_chat/qwen3",
        "lemonade/x",
        "github_copilot/gpt-5",
        "chatgpt/gpt-5",
    ):
        assert openhands_default_reasoning_effort(model, None) == (False, None)
    for prefix in ("vertex_ai", "vertex_ai_beta", "azure_ai"):
        assert openhands_default_reasoning_effort(f"{prefix}/synthetic-model", None)[0]
    for model in ("vertex_ai/claude-opus-4-7", "vertex_ai/gemini-2.5-pro"):
        profile = _profile(model=model, base_url=None, reasoning_effort="low")
        assert "capability_overrides" not in _llm_options(
            profile, api_key="synthetic", extra_body={}
        )
    mantle = "bedrock_mantle/anthropic.claude-opus-5-5"
    assert openhands_default_reasoning_effort(mantle, None) == (True, "high")
    profile = _profile(model=mantle, base_url=None, reasoning_effort="low")
    options = _llm_options(profile, api_key="synthetic", extra_body={})
    assert "capability_overrides" not in options
    assert select_chat_options(LLM(**options), {}, has_tools=True)["reasoning_effort"] == "low"
    assert attempts == []


def _session_route(session_id: str, level: str | None) -> RestRequest:
    return RestRequest(
        method="PUT",
        path=f"/sessions/{session_id}/reasoning-effort",
        body=json.dumps({"reasoning_effort": level}),
    )


def test_a_session_override_replaces_the_profile_level_for_that_session_only(
    gateway: SessionGateway, inference: tuple[FakeInference, str]
) -> None:
    fake, _base_url = inference
    gateway.connect_model(_CONNECTION, _DECLARED)
    gateway.select_reasoning_effort("medium")
    override = gateway.create_session("Override")["session_id"]
    fallback = gateway.create_session("Fallback")["session_id"]

    response = RestGateway(gateway).handle(_session_route(override, "low"))
    _turn(gateway, override, "Answer without tools.")
    _turn(gateway, fallback, "Answer without tools.")
    # A gateway started later reads the stored override.
    restarted = SessionGateway(deployment=gateway._deployment, env={_KEY: INFERENCE_API_KEY})
    try:
        stored = restarted.session_reasoning_effort(override)
    finally:
        restarted.stop()
    cleared = InteractiveSession(gateway=gateway, session_id=override).submit("/effort profile")
    _turn(gateway, override, "Answer again without tools.")

    assert response.status_code == 200
    assert response.body == {
        "selected": "low",
        "source": "session",
        "profile_level": "medium",
        "session_level": "low",
        "supported": list(_LEVELS),
        "openhands_default": None,
        "openhands_default_known": True,
        "label": "low (this session)",
        "summary": "Sends low, set for this session. Supported: low, medium, high.",
    }
    assert (stored["selected"], stored["source"]) == ("low", "session")
    assert gateway.session_reasoning_effort(fallback)["source"] == "profile"
    assert cleared.message is not None
    assert cleared.message.startswith("Reasoning effort: medium (model profile)")
    assert [body.get("reasoning_effort") for body in fake.chat_requests] == [
        "low",
        "medium",
        "medium",
    ]
    assert _recorded_levels(gateway, override)[0] == ["low", "medium"]


def test_an_unsupported_session_override_is_refused_with_the_same_diagnostic(
    gateway: SessionGateway,
) -> None:
    gateway.connect_model(_CONNECTION, _DECLARED)
    session_id = gateway.create_session("Override")["session_id"]

    response = RestGateway(gateway).handle(_session_route(session_id, "xhigh"))
    terminal = InteractiveSession(gateway=gateway, session_id=session_id).submit("/effort xhigh")
    with pytest.raises(ModelSettingsError) as notebook:
        NotebookSession(gateway=gateway, session_id=session_id).select_reasoning_effort("xhigh")
    unknown = RestGateway(gateway).handle(_session_route("session-unknown", "low"))

    assert (response.status_code, response.body["error"]) == (422, _UNSUPPORTED)
    assert (terminal.error, terminal.message) == (True, _UNSUPPORTED)
    assert str(notebook.value) == _UNSUPPORTED
    assert unknown.status_code == 404
    assert gateway.session_reasoning_effort(session_id)["session_level"] is None


def test_every_interface_shows_the_session_level_and_its_source(
    gateway: SessionGateway,
) -> None:
    gateway.connect_model(_CONNECTION, _DECLARED)
    gateway.select_reasoning_effort("high")
    session_id = gateway.create_session("Shown")["session_id"]
    gateway.select_session_reasoning_effort(session_id, "low")

    rest = RestGateway(gateway).handle(
        RestRequest(method="GET", path=f"/sessions/{session_id}/reasoning-effort")
    )
    notebook = NotebookSession(gateway=gateway, session_id=session_id)
    widgets = build_widget_spec(notebook.replay())
    status = InteractiveSession(gateway=gateway, session_id=session_id).submit("/status")

    summary = "Sends low, set for this session. Supported: low, medium, high."
    assert rest.body["summary"] == summary
    assert notebook.reasoning_effort() == rest.body
    assert f"Reasoning effort: {summary}" in json.dumps([spec.items for spec in widgets])
    assert status.message is not None
    assert "Reasoning effort: low (this session)" in status.message


def test_a_stale_session_override_is_refused_until_it_is_cleared(
    gateway: SessionGateway, inference: tuple[FakeInference, str]
) -> None:
    fake, _base_url = inference
    gateway.connect_model(_CONNECTION, _DECLARED)
    session_id = gateway.create_session("Stale override")["session_id"]
    gateway.select_session_reasoning_effort(session_id, "high")
    gateway.connect_model(_CONNECTION, _UNDECLARED)

    stale = gateway.session_reasoning_effort(session_id)
    events = _turn(gateway, session_id, "Answer without tools.")
    cleared = InteractiveSession(gateway=gateway, session_id=session_id).submit("/effort")
    gateway.select_session_reasoning_effort(session_id, None)
    _turn(gateway, session_id, "Answer again without tools.")

    refusal = "reasoning effort high is unavailable: " + (
        "this model route does not support reasoning-effort selection"
    )
    assert (stale["session_level"], stale["supported"]) == ("high", [])
    assert stale["label"] == "high (this session, refused by this route)"
    assert stale["summary"].startswith(refusal.capitalize())
    assert [e.payload.get("reason") for e in events if e.kind == EventKind.ERROR_RECORDED] == [
        refusal
    ]
    assert cleared.message is not None
    assert cleared.message.endswith("/effort LEVEL, or /effort profile")
    assert [body.get("reasoning_effort") for body in fake.chat_requests] == [None]


class _CapturingMessages:
    """A loopback Anthropic Messages endpoint that records each request body and refuses it."""

    def __init__(self) -> None:
        self.bodies: list[dict[str, object]] = []
        capture = self.bodies

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                length = int(self.headers.get("content-length", "0"))
                capture.append(json.loads(self.rfile.read(length) or b"{}"))
                self.send_response(400)
                self.send_header("content-type", "application/json")
                self.end_headers()
                self.wfile.write(
                    b'{"type":"error","error":{"type":"invalid_request_error","message":"x"}}'
                )

            def log_message(self, *_args: object) -> None:
                return None

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        Thread(target=self.server.serve_forever, daemon=True).start()
        self.base_url = f"http://127.0.0.1:{self.server.server_port}"


@pytest.fixture
def messages(monkeypatch: pytest.MonkeyPatch) -> Iterator[_CapturingMessages]:
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    endpoint = _CapturingMessages()
    try:
        yield endpoint
    finally:
        endpoint.server.shutdown()
        endpoint.server.server_close()


def _anthropic_request(
    endpoint: _CapturingMessages, model: str, level: str | None
) -> dict[str, object]:
    profile = ModelProfile(
        profile_id="anthropic",
        model=f"anthropic/{model}",
        policy_endpoint="https://api.anthropic.com/v1/messages",
        base_url=endpoint.base_url,
        api_key_env="ANTHROPIC_API_KEY",
        reasoning_effort=cast(ReasoningEffort | None, level),
    )
    options = _llm_options(profile, api_key="synthetic", extra_body={})
    llm = LLM(**{**options, "num_retries": 0})
    count = len(endpoint.bodies)
    with suppress(Exception):
        llm.completion([Message(role="user", content=[TextContent(text="Synthetic request.")])])
    body = endpoint.bodies[count]
    return {
        key: body[key] for key in ("thinking", "output_config", "reasoning_effort") if key in body
    }


@pytest.mark.parametrize(
    "model",
    [
        "claude-sonnet-4-5",  # manual thinking with a token budget
        "claude-haiku-4-5",  # manual thinking with a token budget
        "claude-sonnet-4-6",  # adaptive thinking with a selected level, manual without one
        "claude-opus-4-7",  # adaptive thinking with an output effort
    ],
)
def test_a_selected_level_changes_the_anthropic_request_for_each_thinking_mode(
    messages: _CapturingMessages, model: str
) -> None:
    requests = {
        level: _anthropic_request(messages, model, level) for level in (None, "low", "high")
    }

    assert requests["low"] != requests["high"]
    assert requests["low"] != requests[None]
    # The level reaches Anthropic through its own fields, never as a raw parameter.
    assert all("reasoning_effort" not in request for request in requests.values())


@pytest.fixture
def local_gateway(tmp_path: Path) -> Iterator[SessionGateway]:
    gateway = SessionGateway(project=ProjectContext(tmp_path), env={}, backend_id="deterministic")
    try:
        gateway.initialize_project()
        profile = ModelProfile(
            profile_id="synthetic-local",
            model="openai/synthetic-local",
            policy_endpoint="http://127.0.0.1:8765/v1/chat/completions",
            base_url="http://127.0.0.1:8765/v1",
            credential_kind="none",
            reasoning_efforts=("low", "high"),
        )
        gateway.save_model_profile(profile)
        gateway.select_model_profile(profile.profile_id)
        gateway.select_reasoning_effort("high")
        yield gateway
    finally:
        gateway.stop()


def _review_command(session_id: str) -> SessionCommand:
    return SessionCommand(
        command_id=new_command_id(session_id, CommandKind.CHAT),
        session_id=session_id,
        kind=CommandKind.CHAT,
        actor_id="synthetic-user",
        created_at="2026-12-01T00:00:00Z",
        payload={"prompt": "inspect the synthetic project"},
    )


def test_changes_are_refused_while_a_session_waits_for_review(
    local_gateway: SessionGateway,
) -> None:
    gateway = local_gateway
    initial = gateway.settings_store.load()
    waiting = gateway.create_session("Waiting")["session_id"]
    idle = gateway.create_session("Idle")["session_id"]
    result = gateway.handle(_review_command(waiting))
    assert EventKind.CONFIRMATION_REQUESTED in {event.kind for event in result.events}

    _assert_other_process_refuses_model_changes(gateway.project.root, waiting, idle)
    assert gateway.settings_store.load() == initial
    assert gateway.session_reasoning_effort(waiting)["session_level"] is None
    assert gateway.session_reasoning_effort(idle)["session_level"] == "low"

    refusals = []
    for change in (
        lambda: gateway.select_reasoning_effort("low"),
        lambda: gateway.save_model_profile(replace(initial.profile(), reasoning_effort="low")),
        lambda: gateway.select_session_reasoning_effort(waiting, "low"),
    ):
        with pytest.raises(ModelSettingsError) as refused:
            change()
        refusals.append(str(refused.value))

    assert refusals == [
        "finish or resolve active session work before changing the reasoning effort",
        "finish or resolve active session work before saving a model profile",
        "finish or resolve this session's active work before changing its reasoning effort",
    ]


def test_custom_discovery_in_another_process_keeps_a_waiting_sessions_route(
    local_gateway: SessionGateway,
) -> None:
    gateway = local_gateway
    gateway.connect_model(
        "custom-api",
        "gpt-4o",
        base_url="https://active.example/v1",
        token="synthetic-active",
        manual=True,
    )
    session = gateway.create_session("Review on the active route")["session_id"]
    assert EventKind.CONFIRMATION_REQUESTED in {
        event.kind for event in gateway.handle(_review_command(session)).events
    }
    before = gateway.project.config_path.read_bytes()
    subprocess.run(
        [
            sys.executable,
            "-c",
            """
import sys
from pathlib import Path
from heartwood.gateway import (
    ModelCatalogService, ModelSettingsError, ProjectContext, ProviderModel, SessionGateway,
)

def list_models(connection, token):
    assert (connection.base_url, token) == ("https://candidate.example/v1", "synthetic-candidate")
    return (ProviderModel("gpt-4o"),)

gateway = SessionGateway(
    project=ProjectContext(Path(sys.argv[1])), env={}, backend_id="deterministic",
    model_catalog_service=ModelCatalogService(openai_lister=list_models),
)
try:
    catalog = gateway.discover_models(
        "custom-api", base_url="https://candidate.example/v1", token="synthetic-candidate",
    )
    assert catalog["models"][0]["model_id"] == "gpt-4o"
    try:
        gateway.connect_model("custom-api", "gpt-4o", base_url="https://candidate.example/v1")
    except ModelSettingsError as error:
        assert "active session work before connecting a model" in str(error)
    else:
        raise AssertionError("the waiting session allowed an active policy change")
finally:
    gateway.stop()
""",
            str(gateway.project.root),
        ],
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    assert gateway.project.config_path.read_bytes() == before
    assert gateway.validate_model_profile()["policy_decision"]["decision"] == "allow"


def test_an_edited_unknown_session_level_is_refused_at_the_turn(
    gateway: SessionGateway, inference: tuple[FakeInference, str]
) -> None:
    fake, _base_url = inference
    gateway.connect_model(_CONNECTION, _DECLARED)
    session_id = gateway.create_session("Edited")["session_id"]
    metadata = gateway.sessions_root / session_id / "metadata.json"
    stored = json.loads(metadata.read_text())
    metadata.write_text(json.dumps({**stored, "reasoning_effort": "turbo"}))

    projection = gateway.session_reasoning_effort(session_id)
    events = _turn(gateway, session_id, "Answer without tools.")

    refusal = (
        "unknown reasoning effort: turbo; "
        "Heartwood recognizes none, minimal, low, medium, high, xhigh, max"
    )
    assert projection["summary"].startswith(refusal[:1].upper() + refusal[1:])
    assert [
        event.payload.get("reason") for event in events if event.kind == EventKind.ERROR_RECORDED
    ] == [refusal]
    assert fake.chat_requests == []


def _assert_other_process_refuses_model_changes(project: Path, busy: str, idle: str) -> None:
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            """
import sys
from dataclasses import replace
from pathlib import Path
from heartwood.cli._launch import _persist_effective_context
from heartwood.gateway import (
    ModelCatalogService, ModelSettingsError, ProjectContext, ProviderModel, SessionGateway,
)
gateway = SessionGateway(
    project=ProjectContext(Path(sys.argv[1])),
    env={"OPENAI_API_KEY": "synthetic"},
    backend_id="deterministic",
    model_catalog_service=ModelCatalogService(
        openai_lister=lambda *_: (ProviderModel("gpt-5"),),
        compatibility=lambda *_: ("available", "", None, True),
    ),
)
try:
    profile = gateway.settings_store.load().profile()
    for change in (
        lambda: gateway.select_reasoning_effort(None),
        lambda: gateway.connect_model("openai", "gpt-5"),
        lambda: gateway.save_model_profile(replace(profile, reasoning_effort="low")),
        lambda: gateway.select_model_profile(profile.profile_id),
        lambda: gateway.remove_model_profile(profile.profile_id),
        lambda: gateway.configure_model_source("openai"),
        lambda: gateway.local_models.select_downloaded_local_model(
            "muse-glimmer-30b-kquant-17gb", gateway.project.models_dir / "synthetic.gguf",
            "llama-cpp-cpu",
        ),
        lambda: _persist_effective_context(gateway.config_store, 65536),
        lambda: gateway.select_session_reasoning_effort(sys.argv[2], "low"),
    ):
        try:
            change()
        except ModelSettingsError as error:
            print(error)
        else:
            raise AssertionError("model change was accepted")
    selected = gateway.select_session_reasoning_effort(sys.argv[3], "low")
    assert (selected["selected"], selected["source"]) == ("low", "session")
finally:
    gateway.stop()
""",
            str(project),
            busy,
            idle,
        ],
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    for change in (
        "changing the reasoning effort",
        "connecting a model",
        "saving a model profile",
        "selecting a model profile",
        "removing a model profile",
        "changing the model source",
        "selecting a Heartwood-managed model",
        "changing the Heartwood-managed context",
    ):
        assert f"finish or resolve active session work before {change}" in result.stdout
    assert (
        "finish or resolve this session's active work before changing its reasoning effort"
        in result.stdout
    )


def test_other_process_cannot_edit_during_command(
    local_gateway: SessionGateway, monkeypatch: pytest.MonkeyPatch
) -> None:
    gateway = local_gateway
    initial = gateway.settings_store.load()
    busy = gateway.create_session("In flight")["session_id"]
    idle = gateway.create_session("Idle sibling")["session_id"]
    admitted = Event()
    release = Event()
    handle = SessionService.handle

    def wait_after_admission(
        service: SessionService,
        command: SessionCommand,
        *,
        unavailable_reason: str | None = None,
        retained_dispatch_refusal: str | None = None,
        reconcile_before_command: bool = True,
    ) -> SessionResult:
        admitted.set()
        assert release.wait(timeout=45), "the admitted command was not released"
        return handle(
            service,
            command,
            unavailable_reason=unavailable_reason,
            retained_dispatch_refusal=retained_dispatch_refusal,
            reconcile_before_command=reconcile_before_command,
        )

    monkeypatch.setattr(SessionService, "handle", wait_after_admission)
    with ThreadPoolExecutor(max_workers=1) as executor:
        result = executor.submit(gateway.handle, _review_command(busy))
        try:
            assert admitted.wait(timeout=10), "the command did not reach its service"
            selected = gateway.select_session_reasoning_effort(idle, "high")
            assert (selected["selected"], selected["source"]) == ("high", "session")
            _assert_other_process_refuses_model_changes(gateway.project.root, busy, idle)
        finally:
            release.set()
        assert EventKind.CONFIRMATION_REQUESTED in {event.kind for event in result.result().events}
    assert gateway.settings_store.load() == initial
    assert gateway.session_reasoning_effort(busy)["session_level"] is None
    assert gateway.session_reasoning_effort(idle)["session_level"] == "low"


def test_new_model_requires_positive_per_level_evidence(monkeypatch: pytest.MonkeyPatch) -> None:
    from litellm import model_cost

    profile = _built_in_profile("openai", "synthetic-future-model")
    metadata: dict[str, object] = {"litellm_provider": "openai", "supports_reasoning": True}
    monkeypatch.setitem(model_cost, "synthetic-future-model", metadata)
    assert route_reasoning_efforts(profile, BUILT_IN_MODEL_CONNECTIONS) == ()
    metadata["supports_xhigh_reasoning_effort"] = True
    assert route_reasoning_efforts(profile, BUILT_IN_MODEL_CONNECTIONS) == ("xhigh",)
    metadata["reasoning_effort_levels"] = ["low", "medium"]
    assert route_reasoning_efforts(profile, BUILT_IN_MODEL_CONNECTIONS) == ("low", "medium")


def test_astra_levels_are_available_without_a_registry_row(monkeypatch: pytest.MonkeyPatch) -> None:
    from litellm import model_cost

    model = "gpt-6.3-astra"
    monkeypatch.delitem(model_cost, model, raising=False)
    monkeypatch.delitem(model_cost, f"openai/{model}", raising=False)
    assert route_reasoning_efforts(
        _built_in_profile("openai", model), BUILT_IN_MODEL_CONNECTIONS
    ) == ("low", "medium", "high", "xhigh", "max")


def test_native_anthropic_efforts_override_offline_table(tmp_path: Path) -> None:
    effort = SimpleNamespace(
        supported=True, low=SimpleNamespace(supported=True), high=SimpleNamespace(supported=False)
    )
    model = SimpleNamespace(capabilities=SimpleNamespace(effort=effort))
    connection = next(
        item for item in BUILT_IN_MODEL_CONNECTIONS if item.connection_id == "anthropic"
    )
    profile = _built_in_profile("anthropic", "claude-opus-4-7")
    service = ModelCatalogService(
        anthropic_lister=lambda *_: [
            ProviderModel("claude-opus-4-7", native_efforts=_anthropic_efforts(model))
        ],
        compatibility=lambda *_: ("available", "", None, None),
    )
    evidence = ProviderEffortEvidence(tmp_path / "model-effort.json")
    service.discover(connection, api_key="synthetic", effort_evidence=evidence)
    assert route_reasoning_efforts(profile, (connection,), evidence.native_efforts) == ("low",)


@pytest.fixture
def anthropic_gateway(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[tuple[SessionGateway, list[ProviderModel], list[dict[str, object]]]]:
    import litellm

    monkeypatch.setattr(litellm, "disable_aiohttp_transport", True)
    discovered = [
        ProviderModel("claude-opus-4-7", native_efforts=("low", "xhigh")),
        ProviderModel("synthetic-unknown", native_efforts=("xhigh",)),
        ProviderModel("claude-sonnet-4-6", native_efforts=("low", "xhigh")),
    ]
    requests: list[dict[str, object]] = []

    def reply(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert request.url.host == "api.anthropic.com"
        assert request.url.path == "/v1/messages"
        body = json.loads(request.content)
        requests.append(body)
        frames: list[dict[str, object]] = [
            {
                "type": "message_start",
                "message": {
                    "id": f"msg_synthetic_{len(requests)}",
                    "type": "message",
                    "role": "assistant",
                    "model": body["model"],
                    "content": [],
                    "stop_reason": None,
                    "stop_sequence": None,
                    "usage": {"input_tokens": 8, "output_tokens": 0},
                },
            },
            {
                "type": "content_block_start",
                "index": 0,
                "content_block": {"type": "text", "text": ""},
            },
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "text_delta", "text": "Synthetic answer."},
            },
            {"type": "content_block_stop", "index": 0},
            {
                "type": "message_delta",
                "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                "usage": {"output_tokens": 3},
            },
            {"type": "message_stop"},
        ]
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            text="".join(
                f"event: {frame['type']}\ndata: {json.dumps(frame)}\n\n" for frame in frames
            ),
        )

    gateway = SessionGateway(
        project=ProjectContext(tmp_path),
        env={"ANTHROPIC_API_KEY": "synthetic"},
        model_catalog_service=ModelCatalogService(
            anthropic_lister=lambda *_: discovered,
            compatibility=lambda *_: ("available", "", 32_768, True),
        ),
    )
    transport = httpx.MockTransport(reply)

    def send(_transport: httpx.HTTPTransport, request: httpx.Request) -> httpx.Response:
        return transport.handle_request(request)

    async def send_async(
        _transport: httpx.AsyncHTTPTransport, request: httpx.Request
    ) -> httpx.Response:
        return await transport.handle_async_request(request)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", send)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", send_async)
    try:
        gateway.configure_model_source("anthropic")
        yield gateway, discovered, requests
    finally:
        gateway.stop()


def test_discovery_cannot_enable_unencodable_anthropic_effort(
    anthropic_gateway: tuple[SessionGateway, list[ProviderModel], list[dict[str, object]]],
) -> None:
    gateway, _discovered, requests = anthropic_gateway
    gateway.connect_model("anthropic", "synthetic-unknown")
    session = gateway.create_session("Unknown Anthropic model")["session_id"]
    assert gateway.session_reasoning_effort(session)["supported"] == []
    with pytest.raises(ModelSettingsError, match="reasoning effort xhigh is unavailable"):
        gateway.select_session_reasoning_effort(session, "xhigh")

    settings = gateway.settings_store.load()
    gateway.settings_store.save(
        settings.with_profile(replace(settings.profile(), reasoning_effort="xhigh"))
    )
    refused = _turn(gateway, session, "Refuse the fixed level.")
    assert [
        event.payload["reason"] for event in refused if event.kind == EventKind.ERROR_RECORDED
    ] == [_NO_SUPPORT.replace("low", "xhigh", 1)]
    assert requests == []


@pytest.mark.parametrize("withdraw_all", [False, True], ids=["level-missing", "effort-disabled"])
def test_catalog_refresh_withdraws_and_restores_effort_on_same_session(
    anthropic_gateway: tuple[SessionGateway, list[ProviderModel], list[dict[str, object]]],
    monkeypatch: pytest.MonkeyPatch,
    withdraw_all: bool,
) -> None:
    gateway, discovered, requests = anthropic_gateway
    clock = 0.0
    monkeypatch.setattr(
        model_catalog_module, "time", SimpleNamespace(monotonic=lambda: clock, time=time.time)
    )
    model = discovered[0]
    gateway.connect_model("anthropic", model.model_id)
    session = gateway.create_session("Refresh Anthropic effort")["session_id"]
    gateway.select_session_reasoning_effort(session, "xhigh")

    first = _turn(gateway, session, "Use the selected level.")
    assert [
        event.payload["reason"] for event in first if event.kind == EventKind.ERROR_RECORDED
    ] == []
    assert len(requests) == 1
    assert requests[0]["output_config"] == {"effort": "xhigh"}
    assert requests[0]["thinking"] == {"type": "adaptive", "display": "summarized"}
    assert "reasoning_effort" not in requests[0]

    effort = SimpleNamespace(supported=not withdraw_all, low=SimpleNamespace(supported=True))
    capabilities = SimpleNamespace(effort=effort)
    discovered[0] = replace(
        model, native_efforts=_anthropic_efforts(SimpleNamespace(capabilities=capabilities))
    )
    gateway.discover_models("anthropic", refresh=True)
    clock += 301
    assert gateway.model_catalog_service.cached("anthropic") is None
    supported = [] if withdraw_all else ["low"]
    assert gateway.session_reasoning_effort(session)["supported"] == supported

    def unavailable(*_args: object) -> list[ProviderModel]:
        raise ConnectionError("synthetic catalog failure")

    with monkeypatch.context() as patch:
        patch.setattr(gateway.model_catalog_service, "_anthropic_lister", unavailable)
        with pytest.raises(ModelCatalogError):
            gateway.discover_models("anthropic", refresh=True)
    assert gateway.session_reasoning_effort(session)["supported"] == supported

    # A successful listing without model effort metadata still supplies no new evidence.
    discovered[0] = replace(model, native_efforts=None)
    gateway.discover_models("anthropic", refresh=True)
    assert gateway.session_reasoning_effort(session)["supported"] == supported
    refused = _turn(gateway, session, "Refuse the withdrawn level.")
    assert len(requests) == 1
    refusal = (
        _NO_SUPPORT.replace("low", "xhigh", 1)
        if withdraw_all
        else "reasoning effort xhigh is unavailable: this model route supports low"
    )
    assert [
        event.payload["reason"] for event in refused if event.kind == EventKind.ERROR_RECORDED
    ] == [refusal]

    discovered[0] = model
    gateway.discover_models("anthropic", refresh=True)
    assert gateway.session_reasoning_effort(session)["session_level"] == "xhigh"
    resumed = _turn(gateway, session, "Use the restored level.")
    assert [
        event.payload["reason"] for event in resumed if event.kind == EventKind.ERROR_RECORDED
    ] == [refusal]
    assert [body["output_config"] for body in requests] == [{"effort": "xhigh"}] * 2
    assert all("reasoning_effort" not in body for body in requests)


def test_anthropic_discovery_excludes_levels_rejected_by_the_native_encoder(
    anthropic_gateway: tuple[SessionGateway, list[ProviderModel], list[dict[str, object]]],
) -> None:
    gateway, _discovered, requests = anthropic_gateway
    gateway.connect_model("anthropic", "claude-sonnet-4-6")
    session = gateway.create_session("Sonnet native effort")["session_id"]
    assert gateway.session_reasoning_effort(session)["supported"] == ["low"]
    with pytest.raises(ModelSettingsError, match="reasoning effort xhigh is unavailable"):
        gateway.select_session_reasoning_effort(session, "xhigh")
    assert requests == []

    gateway.select_session_reasoning_effort(session, "low")
    events = _turn(gateway, session, "Use the supported native level.")
    assert [
        event.payload["reason"] for event in events if event.kind == EventKind.ERROR_RECORDED
    ] == []
    assert [body["output_config"] for body in requests] == [{"effort": "low"}]


def test_delayed_anthropic_refresh_cannot_overwrite_newer_withdrawal(
    anthropic_gateway: tuple[SessionGateway, list[ProviderModel], list[dict[str, object]]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gateway, discovered, requests = anthropic_gateway
    model = discovered[0]
    gateway.connect_model("anthropic", model.model_id)
    session = gateway.create_session("Out-of-order effort reports")["session_id"]
    gateway.select_session_reasoning_effort(session, "xhigh")
    entered, release = Event(), Event()

    def older(*_args: object) -> tuple[ProviderModel, ...]:
        entered.set()
        assert release.wait(timeout=10)
        return model, ProviderModel("synthetic-older-listing")

    newer = replace(model, native_efforts=())
    with ThreadPoolExecutor(max_workers=1) as executor:
        monkeypatch.setattr(gateway.model_catalog_service, "_anthropic_lister", older)
        pending = executor.submit(gateway.discover_models, "anthropic", refresh=True)
        try:
            assert entered.wait(timeout=5)
            monkeypatch.setattr(
                gateway.model_catalog_service, "_anthropic_lister", lambda *_: (newer,)
            )
            current = gateway.discover_models("anthropic", refresh=True)
            assert gateway.session_reasoning_effort(session)["supported"] == []
        finally:
            release.set()
        assert pending.result(timeout=5) == current

    assert gateway.session_reasoning_effort(session)["supported"] == []
    refused = _turn(gateway, session, "Refuse the withdrawn effort.")
    assert any(
        event.payload.get("reason") == _NO_SUPPORT.replace("low", "xhigh", 1)
        for event in refused
        if event.kind == EventKind.ERROR_RECORDED
    )
    assert requests == []


def test_anthropic_withdrawal_and_restoration_cross_processes(
    anthropic_gateway: tuple[SessionGateway, list[ProviderModel], list[dict[str, object]]],
) -> None:
    gateway, discovered, requests = anthropic_gateway
    model = discovered[0]
    gateway.connect_model("anthropic", model.model_id)
    session = gateway.create_session("Shared effort evidence")["session_id"]
    gateway.select_session_reasoning_effort(session, "xhigh")
    discovered[0] = replace(model, native_efforts=())
    gateway.discover_models("anthropic", refresh=True)
    assert gateway.session_reasoning_effort(session)["supported"] == []

    subprocess.run(
        [
            sys.executable,
            "-c",
            """
import socket
import sys
from pathlib import Path
from heartwood.gateway import ModelCatalogService, ProjectContext, ProviderModel, SessionGateway
from heartwood.session import CommandKind, EventKind, SessionCommand

def no_network(*_args, **_kwargs):
    raise AssertionError("unexpected network connection")

socket.getaddrinfo = no_network
socket.socket.connect = no_network
socket.socket.connect_ex = no_network

root, model, session = sys.argv[1:]
reported = [ProviderModel(model)]
gateway = SessionGateway(
    project=ProjectContext(Path(root)), env={"ANTHROPIC_API_KEY": "synthetic"},
    model_catalog_service=ModelCatalogService(
        anthropic_lister=lambda *_: reported,
        compatibility=lambda *_: ("available", "", 32768, True),
    ),
)
try:
    assert gateway.session_reasoning_effort(session)["supported"] == []
    gateway.discover_models("anthropic", refresh=True)
    assert gateway.session_reasoning_effort(session)["supported"] == []
    result = gateway.handle(SessionCommand(
        command_id="cross-process-refusal", session_id=session, kind=CommandKind.CHAT,
        actor_id="synthetic", created_at="2026-12-01T00:00:00Z",
        payload={"prompt": "Refuse the withdrawn effort."},
    ))
    assert any(
        "reasoning effort xhigh is unavailable" in event.payload.get("reason", "")
        for event in result.events if event.kind == EventKind.ERROR_RECORDED
    )
    assert all(event.kind != EventKind.MODEL_CALL_DECISION_RECORDED for event in result.events)
    reported[:] = [ProviderModel(model, native_efforts=("xhigh",))]
    gateway.discover_models("anthropic", refresh=True)
    assert gateway.session_reasoning_effort(session)["supported"] == ["xhigh"]
finally:
    gateway.stop()
""",
            str(gateway.project.root),
            model.model_id,
            session,
        ],
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    assert gateway.session_reasoning_effort(session)["supported"] == ["xhigh"]
    _turn(gateway, session, "Use the level restored by the other process.")
    assert [body["output_config"] for body in requests] == [{"effort": "xhigh"}]
