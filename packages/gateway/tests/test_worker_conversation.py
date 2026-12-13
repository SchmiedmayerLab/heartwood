# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import tomllib
from collections import deque
from collections.abc import Callable, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any, Literal, Self, cast
from unittest.mock import MagicMock

import pytest
from litellm.types.utils import ChatCompletionMessageToolCall, Choices, ModelResponse
from mcp.types import Tool as McpTool
from openhands.sdk.context.condenser import LLMSummarizingCondenser
from openhands.sdk.context.condenser.llm_summarizing_condenser import (
    Reason,
    RetainedContextBudgetError,
    resolve_context_limit,
)
from openhands.sdk.context.condenser.utils import get_total_token_count
from openhands.sdk.context.view import View
from openhands.sdk.conversation import (
    BaseConversation,
    ConversationExecutionStatus,
    LocalConversation,
    RemoteConversation,
)
from openhands.sdk.conversation.exceptions import ConversationRunError
from openhands.sdk.conversation.request import StartConversationRequest
from openhands.sdk.event import (
    ActionEvent,
    AgentErrorEvent,
    Condensation,
    CondensationRequest,
    LLMConvertibleEvent,
    MessageEvent,
    ObservationEvent,
    StreamingDeltaEvent,
    SystemPromptEvent,
    UserRejectObservation,
)
from openhands.sdk.event import Event as OpenHandsEvent
from openhands.sdk.event.conversation_error import ConversationErrorEvent
from openhands.sdk.llm import LLM, LLMResponse, Message, MessageToolCall, TextContent
from openhands.sdk.llm.exceptions import FunctionCallValidationError, LLMContextWindowExceedError
from openhands.sdk.llm.mixins.fn_call_converter import convert_tools_to_description
from openhands.sdk.security import AlwaysConfirm
from openhands.sdk.settings import OpenHandsAgentSettings
from openhands.sdk.skills import Skill
from openhands.sdk.testing import TestLLM
from openhands.sdk.tool import Tool, ToolDefinition
from openhands.sdk.tool.client_tool import ClientTool, ClientToolSpec, extract_client_tool_specs
from openhands.sdk.tool.registry import get_tool_module_qualnames
from openhands.sdk.workspace import LocalWorkspace
from openhands.tools.file_editor.utils.constants import MAX_RESPONSE_LEN_CHAR
from openhands.tools.preset import TaskOutcome
from openhands.tools.terminal.definition import TerminalObservation
from pydantic import PrivateAttr, SecretStr

import heartwood.gateway._openhands_sdk as adapter
from heartwood.core_adapter import BackendErrorCode, pending_action_group
from heartwood.core_adapter.worker_attempts import WorkerAttemptError, WorkerAttemptLease
from heartwood.gateway._credentials import CredentialStore
from heartwood.gateway._gateway import _NATIVE_LLAMA_CPP_ARTIFACT_SHA256
from heartwood.gateway._local_model_contract import managed_model_token_budgets
from heartwood.gateway._mcp_policy import (
    McpDestination,
    McpServerSetting,
    McpToolSelection,
    tool_definition,
)
from heartwood.gateway._mcp_servers import McpOutsideAdapter, McpServerManager
from heartwood.gateway._model_settings import ModelProfile
from heartwood.gateway._openhands_context_budget import AGENT_TURN_TOKEN_RESERVE
from heartwood.gateway._openhands_sdk import (
    OpenHandsSdkBackend,
    OpenHandsSdkError,
    WorkerConversationContext,
    _security_configuration,
    _tool_call,
)
from heartwood.gateway._platform_planning import PlatformPlanning, _agent_tools
from heartwood.gateway._project_config import ProjectConfigStore
from heartwood.gateway._project_file_editor import PROJECT_FILE_EDITOR_SPEC, ProjectFileEditorTool
from heartwood.gateway._remote_workspace import (
    WorkerResponseError,
    _admit_client_tools,
    _admit_event,
    _admit_metadata,
    _client_tool_contract,
)
from heartwood.gateway._skill_settings import compatible_bundled_manifests
from heartwood.gateway._specialist_task import HeartwoodSpecialistToolSet
from heartwood.gateway._specialists import SpecialistCatalog, load_specialist_catalog
from heartwood.gateway._view_tool import present_view_tool
from heartwood.gateway._worker_events import AdmittedWorkerWorkspace
from heartwood.gateway.worker_skills import stage_skill_projection

_ROOT = Path(__file__).resolve().parents[3]
_BUNDLED_SKILLS = "vendor/heartwood-skills/skills"


@pytest.fixture
def context(worker_attempt: Callable[[str], WorkerAttemptLease]) -> WorkerConversationContext:
    lease = worker_attempt("http://worker.test")
    # Isolate request construction from transport hooks, qualified separately with the native SDK.
    workspace = AdmittedWorkerWorkspace.model_construct(
        host="http://worker.test",
        working_dir="/workspace",
        attempt=lease,
        tool_modules=(),
    )
    return WorkerConversationContext(workspace, SecretStr("synthetic-inference-placeholder"))


def _backend(
    tmp_path: Path,
    context: WorkerConversationContext,
    *,
    specialist_catalog: SpecialistCatalog | None = None,
    structured_task_outcomes: bool = False,
    max_input_tokens: int | None = None,
) -> OpenHandsSdkBackend:
    profile = ModelProfile(
        profile_id="synthetic",
        model="openai/synthetic",
        base_url="https://model.test/v1",
        policy_endpoint="https://model.test/v1/chat/completions",
        credential_kind="environment",
        api_key_env="REAL_PROVIDER_KEY",
        max_input_tokens=max_input_tokens,
    )
    return OpenHandsSdkBackend(
        profile=profile,
        workspace=tmp_path / "project",
        persistence_dir=tmp_path / "private-runtime",
        conversation_key="synthetic",
        worker_context=lambda: context,
        env={"REAL_PROVIDER_KEY": "synthetic-real-secret"},
        specialist_catalog=specialist_catalog,
        structured_task_outcomes=structured_task_outcomes,
    )


def test_remote_request_reuses_agent_contract_without_resolving_host_credentials(
    tmp_path: Path,
    context: WorkerConversationContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    requests: list[StartConversationRequest] = []
    callbacks: list[Callable[[object], None]] = []
    remote = cast(RemoteConversation, MagicMock(spec=RemoteConversation))

    def create(
        workspace: AdmittedWorkerWorkspace, request: StartConversationRequest, **kwargs: object
    ) -> RemoteConversation:
        assert workspace is context.workspace
        requests.append(request)
        callbacks.extend(cast(list[Callable[[object], None]], kwargs["callbacks"]))
        assert kwargs["visualizer"] is None
        return remote

    def reject_credential_lookup(*_args: object, **_kwargs: object) -> str:
        pytest.fail("Gateway provider credential was resolved")

    monkeypatch.setattr(RemoteConversation, "create", create)
    monkeypatch.setattr(ModelProfile, "resolve_api_key", reject_credential_lookup)
    backend = _backend(tmp_path, context, structured_task_outcomes=True)
    deltas: list[str] = []
    backend.bind_runtime(event_sink=lambda _events: None, token_sink=deltas.append)
    assert backend._get_conversation() is remote
    assert backend._get_conversation() is remote
    assert len(requests) == 1
    request = requests[0]
    serialized = request.model_dump_json(context={"expose_secrets": True})
    decoded = StartConversationRequest.model_validate_json(serialized)
    assert isinstance(decoded.confirmation_policy, AlwaysConfirm)
    assert "synthetic-inference-placeholder" in serialized
    assert "synthetic-real-secret" not in serialized
    assert str(tmp_path) not in serialized
    assert request.conversation_id == context.workspace.attempt.intent.conversation_id
    assert request.workspace.working_dir == "/workspace"
    assert request.autotitle is False
    assert request.max_iterations == 100
    assert request.stuck_detection is True
    assert request.agent.tool_concurrency_limit == 1
    tools = {tool.name: tool for tool in request.agent.tools}
    assert {
        "terminal",
        "heartwood_project_file_editor",
        "task_tracker",
        "FinishTool",
    } <= tools.keys()
    assert tools["heartwood_project_file_editor"].params == {"project_root": "/workspace"}
    assert request.agent.agent_context is not None
    assert request.agent.agent_context.load_user_skills is False
    assert request.agent.agent_context.load_project_skills is False
    assert request.agent.agent_context.load_public_skills is False
    assert request.agent.agent_context.load_memory is False
    callbacks[0](StreamingDeltaEvent(content="synthetic delta"))
    assert deltas == ["synthetic delta"]
    context.workspace.attempt.fence()
    with pytest.raises(WorkerAttemptError):
        callbacks[0](StreamingDeltaEvent(content="stale delta"))
    assert deltas == ["synthetic delta"]
    backend.close()


@pytest.mark.parametrize(
    ("prompt_words", "expected"),
    [
        (100, None),
        (20_000, None),
        (32_000, BackendErrorCode.MODEL_INPUT_WINDOW_TOO_SMALL),
        (None, BackendErrorCode.INVALID_STATE),
    ],
)
def test_worker_fixed_prompt_is_counted_with_the_worker_model(
    tmp_path: Path,
    context: WorkerConversationContext,
    monkeypatch: pytest.MonkeyPatch,
    prompt_words: int | None,
    expected: BackendErrorCode | None,
) -> None:
    requests: list[StartConversationRequest] = []
    remote = cast(RemoteConversation, MagicMock(spec=RemoteConversation))

    def create(
        _workspace: AdmittedWorkerWorkspace, request: StartConversationRequest, **_kwargs: object
    ) -> RemoteConversation:
        requests.append(request)
        return remote

    monkeypatch.setattr(RemoteConversation, "create", create)
    backend = _backend(tmp_path, context, max_input_tokens=32_768)
    assert backend._get_conversation() is remote
    # The worker builds the prompt; the gateway counts it with the model it sent.
    assert backend._worker_llm == requests[0].agent.llm
    first = MessageEvent(
        source="user", llm_message=Message(role="user", content=[TextContent(text="Begin.")])
    )
    branch: tuple[OpenHandsEvent, ...] = (first,)
    if prompt_words is not None:
        prompt = SystemPromptEvent(
            source="agent",
            system_prompt=TextContent(text="synthetic " * prompt_words),
            tools=[],
        )
        branch = (prompt, first)
    monkeypatch.setattr(
        backend,
        "_read",
        lambda _conversation: adapter._ConversationRead(
            branch, ConversationExecutionStatus.IDLE, ()
        ),
    )
    assert backend._fixed_prompt_error(remote) == expected
    backend.close()


def _kind_model_budget(name: str, *, native: bool) -> tuple[int, int]:
    """Read the input, output and tool mode declared by the hosted kind route."""
    path = _ROOT / "reference-platform/chart/heartwood-platform/values-kind.yaml"
    match = re.search(
        rf"^    - name: {re.escape(name)}\n((?:      .*\n)*)",
        path.read_text(),
        flags=re.MULTILINE,
    )
    assert match is not None, f"{path} declares no {name} route"
    entry = match.group(1)
    mode = re.search(r"^      supportsToolCalls: (true|false)$", entry, re.MULTILINE)
    assert (mode is not None and mode.group(1) == "true") is native
    limits = dict(re.findall(r"^      (max(?:Input|Output)Tokens): (\d+)$", entry, re.MULTILINE))
    return int(limits["maxInputTokens"]), int(limits["maxOutputTokens"])


def _hosted_client_tools(scope: str) -> tuple[ClientToolSpec, ...]:
    """Bind the tools a fully enabled hosted project can actually give its worker."""
    fixture = Path(__file__).with_name("fixtures") / "hosted-mcp-tools.json"
    destinations: list[McpDestination] = []
    servers: list[McpServerSetting] = []
    for entry in json.loads(fixture.read_text()):
        destination = McpDestination.model_validate(entry["destination"])
        if scope == "planning" or (scope == "current" and entry["server_id"] == "control"):
            continue
        selections = tuple(
            McpToolSelection(tool.name, tool_definition(tool))
            for tool in map(McpTool.model_validate, entry["tools"])
        )
        assert {selection.name for selection in selections} == set(destination.tools)
        server = McpServerSetting(
            server_id=entry["server_id"],
            label=entry["label"],
            url=f"{destination.origin}/mcp",
            enabled=True,
            tools=selections,
        )
        server.validate()
        servers.append(server)
        destinations.append(destination)

    config = MagicMock(spec=ProjectConfigStore)
    config.load.return_value.mcp_servers = tuple(servers)
    manager = McpServerManager(
        config_store=config,
        credential_store=MagicMock(spec=CredentialStore),
        destinations=destinations,
        worker_available=True,
    )
    bound = manager.bound_tools()
    expected = {
        "planning": set(),
        "current": {
            "list_datasets",
            "list_objects",
            "resolve_object",
            "create_task",
            "cancel_task",
        },
        "stack": {
            "list_datasets",
            "list_objects",
            "resolve_object",
            "create_task",
            "cancel_task",
            "submit_platform_change",
            "withdraw_platform_change",
        },
    }
    assert {item.tool.name for item in bound} == expected[scope]
    adapter = McpOutsideAdapter(
        manager, bound, planning=MagicMock(spec=PlatformPlanning, client_tools=_agent_tools())
    )
    return (present_view_tool(), *adapter.client_tools)


@pytest.mark.parametrize(
    ("scope", "budget", "native"),
    [
        pytest.param("planning", None, False, id="kind-planning-text"),
        pytest.param("stack", None, False, id="kind-stack-text"),
        pytest.param("stack", None, True, id="kind-stack-native"),
        pytest.param("workflow", None, False, id="kind-workflow-text"),
        pytest.param("workflow", None, True, id="kind-workflow-native"),
        pytest.param("qwen", None, True, id="qwen-32768-managed-native"),
        pytest.param("qwen", None, False, id="qwen-32768-text-override"),
        pytest.param("workflow", managed_model_token_budgets(65_536), False, id="65536-text"),
    ],
)
def test_hosted_worker_prompt_admission(
    tmp_path: Path,
    context: WorkerConversationContext,
    monkeypatch: pytest.MonkeyPatch,
    scope: str,
    budget: tuple[int, int] | None,
    native: bool,
) -> None:
    """Measure the rendered, protected worker prompt and check gateway admission."""
    model = "synthetic-coder" if native else "local-model"
    if scope == "qwen":
        snapshot_path = _ROOT / "images/generic/local-runtime/models/qwen25-7b-instruct-q4_k_m.toml"
        snapshot = tomllib.loads(snapshot_path.read_text())
        assert snapshot["artifact_sha256"] == _NATIVE_LLAMA_CPP_ARTIFACT_SHA256
        assert snapshot["context_window"] == 32_768
        model = snapshot["artifact_id"]
        input_tokens, output_tokens = managed_model_token_budgets(snapshot["context_window"])
        assert (input_tokens, output_tokens) == (28_672, 4_096)
    else:
        input_tokens, output_tokens = (
            _kind_model_budget(model, native=native) if budget is None else budget
        )
    structured = scope in {"workflow", "qwen"}
    # A hosted worker does not see the profiles saved on the machine running the test.
    monkeypatch.setattr("openhands.sdk.agent.base.has_vision_profile_available", lambda: False)
    catalog = load_specialist_catalog(_ROOT / "agents/verified", _ROOT / _BUNDLED_SKILLS)
    staging = tmp_path / "staging"
    staging.mkdir(mode=0o700)
    project = tmp_path / "project"
    project.mkdir()
    manifests = compatible_bundled_manifests(_ROOT / _BUNDLED_SKILLS, platform_id="generic")
    assert manifests
    with stage_skill_projection(
        manifests, project_root=project, staging_parent=staging
    ) as projection:
        skills = tuple(projection.agent_skills())
    client_tools = _hosted_client_tools("stack" if structured else scope)
    workspace = AdmittedWorkerWorkspace.model_construct(
        host=context.workspace.host,
        working_dir="/workspace",
        attempt=context.workspace.attempt,
        tool_modules=(),
    )
    workspace._client_tool_specs = tuple(_client_tool_contract(client_tools).values())
    hosted = replace(
        context,
        workspace=workspace,
        skills=skills,
        specialist_catalog_sha256=catalog.fingerprint,
    )
    requests: list[StartConversationRequest] = []
    remote = cast(RemoteConversation, MagicMock(spec=RemoteConversation))

    def create(
        _workspace: AdmittedWorkerWorkspace, request: StartConversationRequest, **_kwargs: object
    ) -> RemoteConversation:
        requests.append(request)
        return remote

    monkeypatch.setattr(RemoteConversation, "create", create)
    backend = OpenHandsSdkBackend(
        profile=ModelProfile(
            profile_id="platform-route",
            model=f"openai/{model}",
            base_url="https://model.test/v1",
            policy_endpoint="https://model.test/v1/chat/completions",
            credential_kind="environment",
            api_key_env="REAL_PROVIDER_KEY",
            max_input_tokens=input_tokens,
            max_output_tokens=output_tokens,
        ),
        workspace=project,
        persistence_dir=tmp_path / "private-runtime",
        conversation_key="hosted",
        worker_context=lambda: hosted,
        env={"REAL_PROVIDER_KEY": "synthetic-real-secret"},
        specialist_catalog=catalog,
        native_tool_calling=native,
        structured_task_outcomes=structured,
    )
    try:
        assert backend._get_conversation() is remote
        (request,) = requests
        assert list(request.client_tools) == list(client_tools)
        assert request.agent.llm.native_tool_calling is native
        # Render the request with the worker SDK. Only the local project directory
        # substitutes for the worker's /workspace.
        worker = tmp_path / "worker"
        worker.mkdir()
        tools = [
            tool.model_copy(update={"params": {"project_root": str(worker)}})
            if tool.name == PROJECT_FILE_EDITOR_SPEC
            else tool
            for tool in request.agent.tools
        ]
        # mypy cannot type the decorated send_message of the concrete class; the base declares it.
        conversation: BaseConversation = LocalConversation(
            agent=request.agent.model_copy(update={"tools": tools}),
            workspace=worker,
            persistence_dir=tmp_path / "worker-state",
            client_tools=request.client_tools,
            visualizer=None,
        )
        try:
            conversation.send_message("Summarize the synthetic cohort and show the result.")
            branch = tuple(conversation.state.events)
            if scope == "qwen":
                _exercise_qwen_compaction(conversation, monkeypatch, native=native)
        finally:
            conversation.close()

        condenser = request.agent.condenser
        assert isinstance(condenser, LLMSummarizingCondenser)
        kept = [event for event in branch if isinstance(event, LLMConvertibleEvent)][
            : condenser.keep_first
        ]
        prompt, first = kept
        assert isinstance(prompt, SystemPromptEvent)
        assert isinstance(first, MessageEvent)
        assert first.source == "user"
        by_name = {tool.name: tool for tool in prompt.tools}
        expected_tools = {
            "terminal",
            "file_editor",
            "task_tracker",
            "task",
            "finish",
            "invoke_skill",
            "present_view",
            "planning_overview",
            "record_plan_prediction",
            "request_plan_estimate",
            *(spec.name for spec in client_tools),
        }
        assert len(prompt.tools) == len(expected_tools)
        if structured:
            assert len(prompt.tools) == 17
        assert set(by_name) == expected_tools
        assert isinstance(by_name["file_editor"], ProjectFileEditorTool)
        assert by_name["finish"].response_schema is (TaskOutcome if structured else None)
        llm = request.agent.llm
        assert llm.effective_max_input_tokens == input_tokens
        limit = resolve_context_limit(llm, condenser.max_tokens)
        assert limit is not None
        assert limit == input_tokens
        assert llm.effective_max_output_tokens == output_tokens
        fixed = get_total_token_count(kept, llm)
        assert fixed > 0
        reserve = condenser.retained_tail_reserve
        assert reserve == AGENT_TURN_TOKEN_RESERVE
        margin = limit - fixed - reserve
        measurement = (
            f"SDK input={input_tokens}, output={output_tokens}, condenser limit={limit}, "
            f"fixed={fixed}, "
            f"reserve={reserve}, retained margin={margin}"
        )
        print(measurement)
        assert margin >= 0, measurement
        monkeypatch.setattr(
            backend,
            "_read",
            lambda _conversation: adapter._ConversationRead(
                branch, ConversationExecutionStatus.IDLE, ()
            ),
        )
        assert backend._fixed_prompt_error(remote) is None, measurement
    finally:
        backend.close()


class _ScriptedChat(LLM):
    """Replace transport alone so the SDK still renders and parses real model messages."""

    _requests: list[list[dict[str, Any]]] = PrivateAttr(default_factory=list)
    _replies: deque[ModelResponse] = PrivateAttr(default_factory=deque)

    def _transport_call(
        self, *, messages: list[dict[str, Any]], **_kwargs: object
    ) -> ModelResponse:
        self._requests.append(messages)
        assert self._replies, "The SDK issued an unexpected model request"
        return self._replies.popleft()

    async def _atransport_call(
        self, *, messages: list[dict[str, Any]], **_kwargs: object
    ) -> ModelResponse:
        return self._transport_call(messages=messages)


class _RecordingTestLLM(TestLLM):
    _requests: list[list[Message]] = PrivateAttr(default_factory=list)

    @classmethod
    def with_script(cls, messages: list[Message | Exception]) -> Self:
        return cast(Self, cls.from_messages(messages, max_input_tokens=28_672))

    def completion(
        self,
        messages: list[Message],
        tools: Sequence[ToolDefinition[Any, Any]] | None = None,
        *_args: object,
        **_kwargs: object,
    ) -> LLMResponse:
        self._requests.append(messages)
        return super().completion(messages, tools)


def _model_tool_reply(
    native: bool, name: str, arguments: dict[str, Any], *, label: str = "wire-call"
) -> ModelResponse:
    if native:
        message = {
            "role": "assistant",
            "tool_calls": [
                {
                    "id": label,
                    "type": "function",
                    "function": {"name": name, "arguments": json.dumps(arguments)},
                }
            ],
        }
    else:
        parameters = "\n".join(
            f"<parameter={key}>{value if isinstance(value, str) else json.dumps(value)}</parameter>"
            for key, value in arguments.items()
        )
        message = {"role": "assistant", "content": f"<function={name}>\n{parameters}\n</function>"}
    return ModelResponse(choices=[{"message": message, "index": 0, "finish_reason": "stop"}])


def _model_text_reply(content: str) -> ModelResponse:
    return ModelResponse(
        choices=[{"message": {"role": "assistant", "content": content}, "index": 0}]
    )


def _exercise_qwen_compaction(
    conversation: BaseConversation, monkeypatch: pytest.MonkeyPatch, *, native: bool
) -> None:
    """Drive the full hosted agent through compaction with only transport stubbed."""
    received: list[tuple[str, list[dict[str, Any]], dict[str, object]]] = []
    # The condenser inherits this route's 4,096 output allowance. This reply is
    # deliberately larger than the history allotted to its persisted summary.
    summary = "Older synthetic progress. " * 600

    def transport(llm: LLM, *, messages: list[dict[str, Any]], **kwargs: object) -> ModelResponse:
        received.append((llm.usage_id, messages, kwargs))
        return _model_text_reply(summary if llm.usage_id == "condenser" else "Review complete.")

    monkeypatch.setattr(LLM, "_transport_call", transport)
    for _ in range(7):
        conversation.send_message("Superseded synthetic cohort notes. " * 1_000)
    latest = "Use the validated synthetic cohort for the final comparison."
    conversation.send_message(latest)
    state = cast(LocalConversation, conversation).state
    agent_llm = state.agent.llm
    original = list(state.view.events)
    count = get_total_token_count(original, agent_llm)
    assert count > 28_672
    conversation.run()
    (condensation,) = [event for event in state.events if isinstance(event, Condensation)]
    retained = condensation.apply(original)
    assert retained[0:2] == original[0:2]
    assert retained[-1] == original[-1]
    assert condensation.summary
    assert condensation.summary != summary.strip()
    counted_input = get_total_token_count(retained, agent_llm, include_trailing_user_message=True)
    assert 0 < counted_input <= 24_576
    assert 0 < get_total_token_count([condensation.summary_event], agent_llm) <= 1_024
    retained_without_summary = [
        event for event in original if event.id not in condensation.forgotten_event_ids
    ]
    assert 0 < counted_input - get_total_token_count(retained_without_summary, agent_llm) <= 1_024
    assert [usage for usage, _, _ in received] == ["condenser", "agent"]
    summary_options, agent_options = received[0][2], received[1][2]
    assert summary_options["max_completion_tokens"] == 4_096
    assert agent_options["max_completion_tokens"] == 4_096
    tools = agent_options.get("tools")
    assert (len(tools) if isinstance(tools, list) else 0) == (17 if native else 0)
    assert latest in json.dumps(received[1][1][-1])
    print(f"Qwen {'native' if native else 'text override'} compacted input={counted_input}")


@pytest.mark.parametrize("asynchronous", [False, True])
def test_provider_overflow_stops_when_only_the_protected_request_remains(
    tmp_path: Path, asynchronous: bool
) -> None:
    llm = TestLLM.from_messages(
        [LLMContextWindowExceedError(), LLMContextWindowExceedError()],
        max_input_tokens=28_672,
    )
    summary = TestLLM.from_messages(
        [Message(role="assistant", content=[TextContent(text="Earlier context summarized.")])]
    )
    condenser = LLMSummarizingCondenser(
        llm=summary, keep_first=2, retained_tail_reserve=AGENT_TURN_TOKEN_RESERVE
    )
    agent = OpenHandsAgentSettings(llm=llm, tools=[]).create_agent()
    conversation: BaseConversation = LocalConversation(
        agent=agent.model_copy(update={"condenser": condenser}),
        workspace=tmp_path,
        visualizer=None,
    )
    try:
        conversation.send_message("Original research goal.")
        conversation.send_message("Old detour. " * 200)
        conversation.send_message("Exact newest research request.")
        state = cast(LocalConversation, conversation).state
        latest = state.view.events[-1]
        if asynchronous:
            with pytest.raises(ConversationRunError):
                asyncio.run(conversation.arun())
        else:
            with pytest.raises(ConversationRunError):
                conversation.run()
        events = tuple(conversation.state.events)
        requests = [event for event in events if isinstance(event, CondensationRequest)]
        assert len(requests) == 2
        assert all(request.provider_overflow for request in requests)
        (compaction,) = [event for event in events if isinstance(event, Condensation)]
        assert latest.id not in compaction.forgotten_event_ids
        assert latest == state.view.events[-1]
        assert llm.call_count == 2
        assert summary.call_count == 1
        assert any(
            isinstance(event, ConversationErrorEvent) and event.code == "RetainedContextBudgetError"
            for event in events
        )
    finally:
        conversation.close()


def _history_message(text: str, source: Literal["user", "agent"] = "user") -> MessageEvent:
    return MessageEvent(
        source=source,
        user_submitted=source == "user",
        llm_message=Message(
            role="user" if source == "user" else "assistant", content=[TextContent(text=text)]
        ),
    )


def test_recovery_feedback_keeps_the_researcher_request_on_dispatch_and_reopen(
    tmp_path: Path,
) -> None:
    latest = "Research request: check the cohort provenance."
    feedback = "Synthetic function validation feedback."
    llm = _RecordingTestLLM.with_script(
        [
            FunctionCallValidationError(feedback),
            LLMContextWindowExceedError(),
            Message(role="assistant", content=[TextContent(text="Provenance reviewed.")]),
        ],
    )
    summary = TestLLM.from_messages(
        [Message(role="assistant", content=[TextContent(text="Earlier notes summarized.")])]
    )
    condenser = LLMSummarizingCondenser(llm=summary, retained_tail_reserve=AGENT_TURN_TOKEN_RESERVE)
    agent = OpenHandsAgentSettings(llm=llm, tools=[]).create_agent()
    workspace = tmp_path / "project"
    state_dir = tmp_path / "state"
    local = LocalConversation(
        agent=agent.model_copy(update={"condenser": condenser}),
        workspace=workspace,
        persistence_dir=state_dir,
        visualizer=None,
        delete_on_close=False,
    )
    conversation = cast(BaseConversation, local)
    try:
        conversation.send_message("First research goal.")
        conversation.send_message(latest)
        submission = local.state.view.events[-1]
        detour = _history_message("Superseded detour. " * 1_200, "agent")
        local._on_event(detour)
        conversation.run()
        (compaction,) = [event for event in local.state.events if isinstance(event, Condensation)]
        assert compaction.forgotten_event_ids == {detour.id}
        recovery = next(
            event
            for event in local.state.events
            if isinstance(event, MessageEvent) and feedback in event.llm_message.model_dump_json()
        )
        assert recovery.source == "environment"
        assert not recovery.user_submitted
        assert recovery.llm_message.role == "user"
        assert isinstance(submission, MessageEvent)
        assert submission.user_submitted
        request = "".join(message.model_dump_json() for message in llm._requests[-1])
        assert latest in request
        assert feedback in request
    finally:
        conversation.close()

    restored = LocalConversation(
        agent=None,
        workspace=workspace,
        persistence_dir=state_dir,
        conversation_id=local.id,
        visualizer=None,
        delete_on_close=False,
    )
    conversation = cast(BaseConversation, restored)
    try:
        persisted = {
            event.id: event.user_submitted
            for event in restored.state.view.events
            if isinstance(event, MessageEvent)
        }
        assert persisted[submission.id]
        assert persisted[recovery.id] is False
        resumed = _RecordingTestLLM.with_script(
            [Message(role="assistant", content=[TextContent(text="Follow-up reviewed.")])],
        )
        restored.switch_llm(resumed)
        conversation.send_message("Confirm the provenance finding.")
        conversation.run()
        (messages,) = resumed._requests
        request = "".join(message.model_dump_json() for message in messages)
        assert latest in request
        assert feedback in request
    finally:
        conversation.close()


@pytest.mark.parametrize("outcome", ["approved", "rejected", "error"])
def test_compaction_keeps_interleaved_batch_outcomes_after_new_validation_error(
    tmp_path: Path, outcome: str
) -> None:
    workspace = tmp_path / "project"
    workspace.mkdir()
    existing = workspace / "evidence.txt"
    existing.write_text("Verified synthetic evidence.")
    path = workspace / "missing.txt" if outcome == "error" else existing
    calls = [
        MessageToolCall(id="malformed", name="file_editor", arguments="{}", origin="completion"),
        MessageToolCall(
            id="reviewed",
            name="file_editor",
            origin="completion",
            arguments=json.dumps(
                {
                    "command": "view",
                    "path": str(path),
                    "summary": "Read synthetic evidence",
                }
            ),
        ),
    ]
    llm = _RecordingTestLLM.with_script(
        [
            Message(role="assistant", tool_calls=calls),
            Message(role="assistant", content=[TextContent(text="Evidence checked.")]),
            Message(
                role="assistant",
                tool_calls=[
                    MessageToolCall(
                        id="malformed-only", name="file_editor", arguments="{}", origin="completion"
                    )
                ],
            ),
            LLMContextWindowExceedError(),
            Message(role="assistant", content=[TextContent(text="Review continued.")]),
        ],
    )
    summary = TestLLM.from_messages(
        [Message(role="assistant", content=[TextContent(text="Earlier notes summarized.")])]
    )
    condenser = LLMSummarizingCondenser(llm=summary, retained_tail_reserve=AGENT_TURN_TOKEN_RESERVE)
    agent = OpenHandsAgentSettings(
        llm=llm,
        tools=[Tool(name=PROJECT_FILE_EDITOR_SPEC, params={"project_root": str(workspace)})],
    ).create_agent()
    state_dir = tmp_path / "state"
    local = LocalConversation(
        agent=agent.model_copy(update={"condenser": condenser}),
        workspace=workspace,
        persistence_dir=state_dir,
        visualizer=None,
        delete_on_close=False,
    )
    conversation = cast(BaseConversation, local)
    try:
        conversation.set_confirmation_policy(AlwaysConfirm())
        conversation.send_message("First research goal.")
        conversation.send_message("Review the synthetic evidence.")
        conversation.run()
        assert local.state.execution_status is ConversationExecutionStatus.WAITING_FOR_CONFIRMATION
        malformed, reviewed = [
            event for event in local.state.events if isinstance(event, ActionEvent)
        ]
        (error,) = [event for event in local.state.events if isinstance(event, AgentErrorEvent)]
        assert error.action_id == malformed.id
        assert malformed.llm_response_id == reviewed.llm_response_id
        boundary = next(
            i for i, event in enumerate(local.state.view.events) if event.id == reviewed.id
        )
        assert local.state.view.events[boundary - 1].id == error.id
        assert boundary not in local.state.view.manipulation_indices
        if outcome == "rejected":
            conversation.reject_pending_actions("Declined by the researcher.")
        conversation.run()
        (result,) = [
            event
            for event in local.state.events
            if isinstance(event, (ObservationEvent, UserRejectObservation, AgentErrorEvent))
            and event.action_id == reviewed.id
        ]
        if outcome == "rejected":
            assert isinstance(result, UserRejectObservation)
        else:
            assert isinstance(result, ObservationEvent)
            assert result.observation.is_error is (outcome == "error")

        conversation.send_message("Superseded detour. " * 1_200)
        detour_id = local.state.view.events[-1].id
        conversation.send_message("Continue with the verified evidence.")
        conversation.run()
        (compaction,) = [event for event in local.state.events if isinstance(event, Condensation)]
        (later_error,) = [
            event
            for event in local.state.events
            if isinstance(event, AgentErrorEvent) and event.tool_call_id == "malformed-only"
        ]
        expected_ids = {malformed.id, error.id, reviewed.id, result.id, later_error.id}
        assert detour_id in compaction.forgotten_event_ids
        assert compaction.forgotten_event_ids.isdisjoint(expected_ids)
        assert {
            message.tool_call_id for message in llm._requests[-1] if message.role == "tool"
        } == {"malformed", "reviewed", "malformed-only"}
    finally:
        conversation.close()

    restored = LocalConversation(
        agent=None,
        workspace=workspace,
        persistence_dir=state_dir,
        conversation_id=local.id,
        visualizer=None,
        delete_on_close=False,
    )
    conversation = cast(BaseConversation, restored)
    try:
        replayed_ids = {event.id for event in restored.state.view.events}
        assert expected_ids <= replayed_ids
        resumed = _RecordingTestLLM.with_script(
            [Message(role="assistant", content=[TextContent(text="Follow-up checked.")])]
        )
        restored.switch_llm(resumed)
        conversation.send_message("Check the prior tool outcomes.")
        conversation.run()
        (messages,) = resumed._requests
        assert {message.tool_call_id for message in messages if message.role == "tool"} == {
            "malformed",
            "reviewed",
            "malformed-only",
        }
    finally:
        conversation.close()


@pytest.mark.parametrize("asynchronous", [False, True])
def test_provider_overflow_compacts_one_token_heavy_event_below_the_soft_trigger(
    tmp_path: Path, asynchronous: bool
) -> None:
    llm = _RecordingTestLLM.with_script(
        [
            LLMContextWindowExceedError(),
            Message(role="assistant", content=[TextContent(text="Review complete.")]),
        ],
    )
    summary = TestLLM.from_messages(
        [Message(role="assistant", content=[TextContent(text="Earlier notes summarized.")])]
    )
    condenser = LLMSummarizingCondenser(llm=summary, retained_tail_reserve=AGENT_TURN_TOKEN_RESERVE)
    agent = OpenHandsAgentSettings(llm=llm, tools=[]).create_agent()
    local = LocalConversation(
        agent=agent.model_copy(update={"condenser": condenser}),
        workspace=tmp_path,
        visualizer=None,
    )
    conversation = cast(BaseConversation, local)
    try:
        conversation.send_message("First research goal.")
        conversation.send_message("Check the exact research evidence.")
        latest = local.state.view.events[-1]
        detour = _history_message("Superseded detour. " * 1_500, "agent")
        local._on_event(detour)
        # A single model response supplies an atomic group of settled calls.
        for index in range(8):
            label = f"outcome-{index}"
            action = ActionEvent(
                thought=[],
                tool_name="terminal",
                tool_call_id=label,
                tool_call=MessageToolCall(
                    id=label, name="terminal", arguments="{}", origin="completion"
                ),
                llm_response_id="same-response",
                starts_response=index == 0,
            )
            local._on_event(action)
            local._on_event(
                AgentErrorEvent(
                    action_id=action.id,
                    tool_name=action.tool_name,
                    tool_call_id=label,
                    error="Synthetic tool validation feedback.",
                )
            )
        original = list(local.state.view.events)
        count = get_total_token_count(original, llm, include_trailing_user_message=True)
        assert count < 26_624
        assert len(original) > 10
        if asynchronous:
            asyncio.run(conversation.arun())
        else:
            conversation.run()
        (compaction,) = [event for event in local.state.events if isinstance(event, Condensation)]
        assert compaction.forgotten_event_ids == {detour.id}
        retained = compaction.apply(original)
        assert latest in retained
        assert count - get_total_token_count(
            retained, llm, include_trailing_user_message=True
        ) >= min(AGENT_TURN_TOKEN_RESERVE, count * condenser.minimum_progress)
        assert llm.call_count == 2
        assert summary.call_count == 1
    finally:
        conversation.close()


@pytest.mark.parametrize(
    ("limit", "trigger", "target"),
    [(28_672, 26_624, 24_576), (65_536, 34_816, 32_768)],
    ids=["qwen-managed-window", "larger-window"],
)
def test_soft_token_trigger_leaves_room_before_the_next_compaction(
    limit: int, trigger: int, target: int
) -> None:
    llm = LLM(model="openai/synthetic", max_input_tokens=limit)
    reply = Message(role="assistant", content=[TextContent(text="Verified older notes.")])
    summary = TestLLM.from_messages([reply, reply])
    condenser = LLMSummarizingCondenser(
        llm=summary, keep_first=2, retained_tail_reserve=AGENT_TURN_TOKEN_RESERVE
    )
    view = View(
        events=[
            SystemPromptEvent(
                source="agent", system_prompt=TextContent(text="Synthetic study."), tools=[]
            ),
            _history_message("First research goal."),
        ]
    )
    for calls in (1, 2):
        tokens = get_total_token_count(view.events, llm)
        view.append_event(_history_message(" note" * (trigger - tokens - 768)))
        assert trigger - 1_024 < get_total_token_count(view.events, llm) <= trigger
        assert condenser.condense(view, llm) is view
        assert summary.call_count == calls - 1
        latest = _history_message(" new" * 1_200)
        view.append_event(latest)
        assert trigger < get_total_token_count(view.events, llm) < limit
        assert condenser.get_condensation_reasons(view, llm) == {Reason.SOFT_TOKENS}
        compaction = condenser.condense(view, llm)
        assert isinstance(compaction, Condensation)
        view.append_event(compaction)
        assert view.events[-1] == latest
        assert get_total_token_count(view.events, llm) <= target
        view.append_event(_history_message("Small follow-up."))
        assert condenser.condense(view, llm) is view
        assert summary.call_count == calls


def test_compaction_keeps_latest_request_completed_and_pending_tool_exchanges() -> None:
    def action(response: str) -> ActionEvent:
        return ActionEvent(
            thought=[],
            tool_name="terminal",
            tool_call_id="reused-provider-label",
            tool_call=MessageToolCall(
                id="reused-provider-label", name="terminal", arguments="{}", origin="completion"
            ),
            llm_response_id=response,
        )

    llm = LLM(model="openai/synthetic", max_input_tokens=65_536, native_tool_calling=True)
    summary = TestLLM.from_messages(
        [Message(role="assistant", content=[TextContent(text="Old material summarized.")])]
    )
    condenser = LLMSummarizingCondenser(
        llm=summary, keep_first=2, retained_tail_reserve=AGENT_TURN_TOKEN_RESERVE
    )
    completed, pending = action("completed-response"), action("pending-response")
    observation = ObservationEvent(
        tool_name=completed.tool_name,
        tool_call_id=completed.tool_call_id,
        action_id=completed.id,
        observation=TerminalObservation.from_text("Verified progress.", command="printf evidence"),
    )
    latest = _history_message("Keep the exact newest request.")
    view = View(
        events=[
            SystemPromptEvent(
                source="agent", system_prompt=TextContent(text="Synthetic study."), tools=[]
            ),
            _history_message("First research goal."),
            latest,
            _history_message("Stale reasoning. " * 12_000, source="agent"),
            completed,
            observation,
            pending,
        ]
    )
    assert 32_768 < get_total_token_count(view.events, llm) < 65_536
    compaction = condenser.condense(view, llm)
    assert isinstance(compaction, Condensation)
    kept = compaction.apply(view.events)
    assert all(event in kept for event in (latest, completed, observation, pending))
    assert kept[2].id == compaction.summary_event.id
    assert kept[3:] == [latest, completed, observation, pending]
    assert 0 < get_total_token_count(kept, llm) <= 32_768


def test_event_pressure_still_triggers_compaction_below_the_token_threshold() -> None:
    llm = LLM(model="openai/synthetic", max_input_tokens=28_672)
    summary = TestLLM.from_messages(
        [Message(role="assistant", content=[TextContent(text="Older notes summarized.")])]
    )
    condenser = LLMSummarizingCondenser(
        llm=summary, max_size=8, keep_first=2, retained_tail_reserve=AGENT_TURN_TOKEN_RESERVE
    )
    view = View(
        events=[
            SystemPromptEvent(
                source="agent", system_prompt=TextContent(text="Synthetic study."), tools=[]
            ),
            _history_message("First research goal."),
            *(_history_message("Old synthetic note.") for _ in range(6)),
        ]
    )
    assert condenser.condense(view, llm) is view
    latest = _history_message("Newest research request.")
    view.append_event(latest)
    assert condenser.get_condensation_reasons(view, llm) == {Reason.EVENTS}
    compaction = condenser.condense(view, llm)
    assert isinstance(compaction, Condensation)
    view.append_event(compaction)
    assert len(view) <= 4
    assert view.events[-1] == latest
    assert condenser.condense(view, llm) is view
    assert summary.call_count == 1


def test_compaction_refuses_a_newest_request_that_cannot_fit() -> None:
    llm = LLM(model="openai/synthetic", max_input_tokens=28_672)
    summary = TestLLM.from_messages([])
    condenser = LLMSummarizingCondenser(
        llm=summary, keep_first=2, retained_tail_reserve=AGENT_TURN_TOKEN_RESERVE
    )
    view = View(
        events=[
            SystemPromptEvent(
                source="agent", system_prompt=TextContent(text="Synthetic study."), tools=[]
            ),
            _history_message("First research goal."),
            _history_message("Older notes."),
            _history_message("Exact newest request. " * 8_000),
        ]
    )
    with pytest.raises(RetainedContextBudgetError):
        condenser.condense(view, llm)
    assert summary.call_count == 0


@pytest.mark.parametrize("case", ["view", "job", "request"])
@pytest.mark.parametrize(
    "native",
    [
        pytest.param(True, id="native"),
        pytest.param(False, id="text"),
    ],
)
def test_structured_hosted_tool_round_trip(tmp_path: Path, case: str, native: bool) -> None:
    tools = _hosted_client_tools("stack")
    if case == "view":
        name = "present_view"
        path = _ROOT / "fixtures/synthetic/views/accepted/agent-analysis-summary.json"
        payload = {"view": json.loads(path.read_text())["message"]}
    elif case == "job":
        name = "jobs__create_task_"
        payload = {
            "name": "synthetic-report",
            "image": "registry.test/synthetic:one",
            "command": ["printf", "synthetic"],
            "resources": {"cpu_cores": 1, "ram_gb": 0.25},
            "outputs": [{"name": "report", "path": "/outputs/report.txt"}],
            "tags": {"protocol": '{"literal":"retain as text"}'},
        }
    else:
        name = "control__submit_platform_change_"
        payload = {
            "change": {
                "kind": "allocation.request",
                "project": "demo",
                "category": "compute",
                "amount": "5.25",
            }
        }
    (spec,) = [tool for tool in tools if tool.name.startswith(name)]
    arguments = {"summary": "Propose the synthetic action", "security_risk": "LOW", **payload}
    llm = _ScriptedChat(
        model="openai/synthetic", max_input_tokens=65_536, native_tool_calling=native
    )
    llm._replies.extend((_model_tool_reply(native, spec.name, arguments),))
    analyzer, policy = _security_configuration()
    initial: BaseConversation = LocalConversation(
        agent=OpenHandsAgentSettings(llm=llm, tools=[]).create_agent(),
        workspace=tmp_path,
        persistence_dir=tmp_path / "state",
        client_tools=[spec],
        visualizer=None,
        delete_on_close=False,
    )
    conversation = initial
    try:
        conversation.set_security_analyzer(analyzer)
        conversation.set_confirmation_policy(policy)
        conversation.send_message("Propose a single bounded synthetic action.")
        conversation.run()
        assert (
            conversation.state.execution_status
            is ConversationExecutionStatus.WAITING_FOR_CONFIRMATION
        )
        (action,) = [event for event in conversation.state.events if isinstance(event, ActionEvent)]
        assert not any(isinstance(event, ObservationEvent) for event in conversation.state.events)
        (registered,) = extract_client_tool_specs(conversation.state.agent.tools)
        _admit_client_tools([registered.model_dump(mode="json")], _client_tool_contract([spec]))
        projected = _tool_call(action)
        assert projected.review_class == ("view" if case == "view" else "other")
        assert projected.arguments == arguments
        assert projected.tool_call_id == projected.action_id == action.id

        review = pending_action_group((projected,))
        assert review is not None
    finally:
        initial.close()

    # Recover the specs, pending action and confirmation policy from disk.
    recovered = LocalConversation(
        agent=None,
        workspace=tmp_path,
        persistence_dir=tmp_path / "state",
        conversation_id=initial.id,
        visualizer=None,
        delete_on_close=False,
    )
    conversation = cast(BaseConversation, recovered)
    try:
        assert (
            conversation.state.execution_status
            is ConversationExecutionStatus.WAITING_FOR_CONFIRMATION
        )
        (restored,) = [
            event for event in conversation.state.events if isinstance(event, ActionEvent)
        ]
        assert restored.id == action.id
        assert restored.tool_call_id == action.tool_call_id
        assert pending_action_group((_tool_call(restored),)) == review
        (registered,) = extract_client_tool_specs(conversation.state.agent.tools)
        _admit_client_tools([registered.model_dump(mode="json")], _client_tool_contract([spec]))

        # Supply a synthetic transport for continuation after verifying the restored state.
        resumed_llm = _ScriptedChat(
            model="openai/synthetic-reopened",
            max_input_tokens=65_536,
            native_tool_calling=native,
        )
        resumed_llm._replies.append(_model_text_reply("Synthetic action done."))
        recovered.switch_llm(resumed_llm)
        conversation.run()
        (result,) = [
            event for event in conversation.state.events if isinstance(event, ObservationEvent)
        ]
        assert result.action_id == action.id
        assert result.tool_call_id == action.tool_call_id
        assert result.observation.text == "Tool call dispatched to client."
        assert result.observation.text in json.dumps(resumed_llm._requests[-1])
    finally:
        conversation.close()

    # Check the converter itself as well. A later Agent repair can conceal string
    # arguments for properties with a direct object type, such as present_view.view.
    llm._replies.append(_model_tool_reply(native, spec.name, arguments))
    response = llm.completion(
        [Message(role="user", content=[TextContent(text="Propose the synthetic action.")])],
        tools=[ClientTool.from_spec(spec)],
        add_security_risk_prediction=True,
    )
    (model_call,) = response.message.tool_calls or []
    assert json.loads(model_call.arguments) == arguments


def test_text_tool_collections_decode_only_when_the_schema_is_unambiguous() -> None:
    spec = ClientToolSpec(
        name="inspect_synthetic_record",
        description="Inspect a synthetic record.",
        parameters={
            "type": "object",
            "properties": {
                "record": {"type": "object"},
                "maybe_record": {"type": ["object", "null"]},
                "opaque": {"anyOf": [{"type": "object"}, {"type": "string"}]},
            },
            "required": ["record"],
        },
    )
    llm = _ScriptedChat(model="openai/synthetic", native_tool_calling=False)
    old_call = MessageToolCall(
        id="toolu_01",
        name=spec.name,
        # The earlier converter could retain such a string. A new valid response
        # must remain readable when that call is part of the conversation history.
        arguments=json.dumps({"record": "Previously recorded string"}),
        origin="completion",
    )
    arguments = {"record": {"count": 2}, "maybe_record": None, "opaque": '{"count":3}'}
    llm._replies.append(_model_tool_reply(False, spec.name, {**arguments, "maybe_record": "null"}))
    response = llm.completion(
        [
            Message(role="user", content=[TextContent(text="Inspect both synthetic records.")]),
            Message(role="assistant", content=[], tool_calls=[old_call]),
            Message(
                role="tool",
                content=[TextContent(text="The earlier call was refused.")],
                tool_call_id=old_call.id,
                name=spec.name,
            ),
        ],
        tools=[ClientTool.from_spec(spec)],
    )
    (call,) = response.message.tool_calls or []
    assert json.loads(call.arguments) == arguments
    assert call.id == "toolu_02"


@pytest.mark.parametrize(
    "value",
    ['{"x":1} extra', '{"x":1,"x":2}', '{"x":NaN}', '{"x":1e400}', "[]", "null"],
    ids=["suffix", "duplicate", "constant", "overflow", "wrong-shape", "null"],
)
def test_text_tool_rejects_invalid_json_objects(value: str) -> None:
    spec = present_view_tool()
    llm = _ScriptedChat(model="openai/synthetic", native_tool_calling=False)
    provider_reply = _model_tool_reply(False, spec.name, {"view": value})
    with pytest.raises(FunctionCallValidationError, match=r"Parameter 'view'.*JSON object"):
        llm.post_response_prompt_mock(
            provider_reply, [], [ClientTool.from_spec(spec).to_openai_tool()]
        )


@pytest.mark.parametrize(
    "schema",
    [
        {"type": ["object", "object"]},
        {"type": ["object", "bogus"]},
        {"type": ["object", 3]},
        {"type": [], "anyOf": [{"type": "object"}]},
        {"oneOf": [{"type": "object"}, {"type": ["null", "null"]}]},
        {"type": ["object", "string"]},
        {"anyOf": [{"type": "object"}, {"type": "string"}]},
    ],
    ids=["duplicate", "unknown", "nonstrings", "empty", "malformed-branch", "mixed", "mixed-union"],
)
def test_text_tool_leaves_unproven_collection_shapes_as_text(schema: dict[str, Any]) -> None:
    digest = hashlib.sha256(json.dumps(schema, sort_keys=True).encode()).hexdigest()[:8]
    spec = ClientToolSpec(
        name=f"inspect_declared_record_{digest}",
        description="Inspect a synthetic record.",
        parameters={"type": "object", "properties": {"record": schema}, "required": ["record"]},
    )
    source = '{"count":2}'
    llm = _ScriptedChat(model="openai/synthetic", native_tool_calling=False)
    reply = _model_tool_reply(False, spec.name, {"record": source})
    result = llm.post_response_prompt_mock(reply, [], [ClientTool.from_spec(spec).to_openai_tool()])
    (choice,) = result.choices
    assert isinstance(choice, Choices)
    assert choice.message.tool_calls is not None
    (call,) = choice.message.tool_calls
    assert isinstance(call, ChatCompletionMessageToolCall)
    assert json.loads(call.function.arguments) == {"record": source}


@pytest.mark.parametrize("field", ["view", "summary"])
def test_fresh_text_tool_rejects_duplicate_parameter_tags(field: str) -> None:
    spec = present_view_tool()
    llm = _ScriptedChat(model="openai/synthetic", native_tool_calling=False)
    original = "<parameter=view>{}</parameter>\n<parameter=summary>Original</parameter>"
    duplicate = "{}" if field == "view" else "Replacement"
    duplicate_call = (
        f"<function={spec.name}>\n{original}\n"
        f"<parameter={field}>{duplicate}</parameter>\n</function>"
    )
    provider_tool = ClientTool.from_spec(spec).to_openai_tool()
    with pytest.raises(FunctionCallValidationError, match=rf"Parameter '{field}' is repeated"):
        llm.post_response_prompt_mock(_model_text_reply(duplicate_call), [], [provider_tool])

    fresh = _model_tool_reply(False, spec.name, {"view": {}})
    continued = llm.post_response_prompt_mock(
        fresh, [{"role": "assistant", "content": duplicate_call}], [provider_tool]
    )
    (choice,) = continued.choices
    assert isinstance(choice, Choices)
    assert choice.message.tool_calls is not None
    (call,) = choice.message.tool_calls
    assert isinstance(call, ChatCompletionMessageToolCall)
    assert call.id == "toolu_02"
    assert json.loads(call.function.arguments) == {"view": {}}


def test_text_request_prompt_names_the_allowed_change_kinds() -> None:
    (spec,) = [
        tool
        for tool in _hosted_client_tools("stack")
        if tool.name.startswith("control__submit_platform_change_")
    ]
    llm = _ScriptedChat(model="openai/synthetic", native_tool_calling=False)
    llm._replies.append(_model_text_reply("No change requested."))
    llm.completion(
        [
            Message(role="system", content=[TextContent(text="Choose only offered requests.")]),
            Message(role="user", content=[TextContent(text="Review the available requests.")]),
        ],
        tools=[ClientTool.from_spec(spec)],
    )
    (request,) = llm._requests
    system = next(message["content"] for message in request if message["role"] == "system")
    if isinstance(system, list):
        system = "\n".join(part["text"] for part in system if part["type"] == "text")
    assert isinstance(system, str)
    assert set(re.findall(r'- kind \(string, required\) = "([^"]+)":', system)) == {
        "member.invite",
        "member.remove",
        "allocation.request",
    }
    assert re.findall(r'- role \(string, optional\) = "([^"]+)":', system) == ["researcher"]


def test_nested_const_rendering_uses_valid_scalar_json_literals() -> None:
    properties = {
        "label": {"type": "string", "const": "synthetic\n</function>"},
        "active": {"type": "boolean", "const": False},
        "count": {"type": "integer", "const": 2},
        "missing": {"type": "null", "const": None},
        "mismatch": {"type": "number", "const": "wrong-type"},
        "compound": {"type": "object", "const": {"untested": 1}},
        "malformed": {"type": ["string", "string"], "const": "invalid-type-array"},
    }
    spec = ClientToolSpec(
        name="show_synthetic_literals",
        description="Show the supported literals.",
        parameters={
            "type": "object",
            "properties": {"record": {"type": "object", "properties": properties}},
        },
    )
    description = convert_tools_to_description([ClientTool.from_spec(spec).to_openai_tool()])
    assert r'= "synthetic\n\u003c/function\u003e":' in description
    assert "(boolean, optional) = false:" in description
    assert "(integer, optional) = 2:" in description
    assert "(null, optional) = null:" in description
    for text in ("wrong-type", "untested", "invalid-type-array", "</function>"):
        assert text not in description


def test_text_tool_continuation_keeps_the_latest_turn_and_bounds_editor_output(
    tmp_path: Path,
) -> None:
    path = tmp_path / "synthetic-report.txt"
    content = (
        "Report begins.\n"
        + "top line\n" * MAX_RESPONSE_LEN_CHAR
        + "Omitted middle marker.\n"
        + "bottom line\n" * MAX_RESPONSE_LEN_CHAR
        + "Report ends.\n"
    )
    path.write_text(content)
    llm = _ScriptedChat(
        model="openai/synthetic", max_input_tokens=32_768, native_tool_calling=False
    )
    llm._replies.extend(
        (
            _model_tool_reply(
                False,
                "file_editor",
                {
                    "command": "view",
                    "path": str(path),
                    "summary": "Read the report",
                    "security_risk": "LOW",
                },
            ),
            _model_text_reply("Report reviewed."),
        )
    )
    summary = TestLLM.from_messages(
        [
            Message(role="assistant", content=[TextContent(text="Old planning summary.")]),
            Message(role="assistant", content=[TextContent(text="Updated planning summary.")]),
        ]
    )
    condenser = LLMSummarizingCondenser(
        llm=summary, max_tokens=18_000, keep_first=2, retained_tail_reserve=AGENT_TURN_TOKEN_RESERVE
    )
    agent = OpenHandsAgentSettings(
        llm=llm,
        tools=[Tool(name=PROJECT_FILE_EDITOR_SPEC, params={"project_root": str(tmp_path)})],
    ).create_agent()
    conversation: BaseConversation = LocalConversation(
        agent=agent.model_copy(update={"condenser": condenser}),
        workspace=tmp_path,
        persistence_dir=tmp_path / "state",
        visualizer=None,
        delete_on_close=False,
    )
    try:
        analyzer, policy = _security_configuration()
        conversation.set_security_analyzer(analyzer)
        conversation.set_confirmation_policy(policy)
        conversation.send_message("Keep the first synthetic goal.")
        for _ in range(6):
            conversation.send_message("Stale planning material. " * 1_000)
        latest = "Latest researcher turn. Read the synthetic report now."
        conversation.send_message(latest)
        conversation.run()

        (condensation,) = [
            event for event in conversation.state.events if isinstance(event, Condensation)
        ]
        assert condensation.forgotten_event_ids
        assert summary.call_count == 1
        (first_call,) = llm._requests
        sent = json.dumps(first_call)
        assert "Keep the first synthetic goal." in sent
        assert "Old planning summary." in sent
        assert latest in sent
        (action,) = [event for event in conversation.state.events if isinstance(event, ActionEvent)]
        assert _tool_call(action, workspace=tmp_path).review_class == "read"
        assert (
            conversation.state.execution_status
            is ConversationExecutionStatus.WAITING_FOR_CONFIRMATION
        )

        conversation.run()
        (result,) = [
            event for event in conversation.state.events if isinstance(event, ObservationEvent)
        ]
        assert result.action_id == action.id
        (_, continued) = llm._requests
        assert latest in json.dumps(continued)
        assert "Updated planning summary." in json.dumps(continued)
        assert summary.call_count == 2
        report = next(
            message["content"]
            for message in continued
            if "EXECUTION RESULT of [file_editor]" in json.dumps(message["content"])
        )
        captured = json.dumps(report)
        assert "Report begins." in captured
        assert "Report ends." in captured
        assert "<response clipped>" in captured
        assert "Omitted middle marker." not in captured
        assert len(captured) < len(content) // 2
        assert path.read_text() == content
    finally:
        conversation.close()

    recovered = LocalConversation(
        agent=None,
        workspace=tmp_path,
        persistence_dir=tmp_path / "state",
        conversation_id=conversation.id,
        visualizer=None,
        delete_on_close=False,
    )
    conversation = cast(BaseConversation, recovered)
    try:
        resumed_llm = _ScriptedChat(
            model="openai/synthetic-reopened", max_input_tokens=32_768, native_tool_calling=False
        )
        resumed_llm._replies.append(_model_text_reply("Evidence confirmed."))
        recovered.switch_llm(resumed_llm)
        follow_up = "Confirm the exact report evidence."
        conversation.send_message(follow_up)
        conversation.run()
        (resumed_request,) = resumed_llm._requests
        for expected in (latest, follow_up, "Updated planning summary.", "Report ends."):
            assert expected in json.dumps(resumed_request)
        assert [
            event.id for event in conversation.state.events if isinstance(event, ObservationEvent)
        ] == [result.id]
    finally:
        conversation.close()


@pytest.mark.parametrize("client_tool", [False, True])
def test_pinned_agent_server_returns_the_conversation_admission_expects(
    tmp_path: Path,
    context: WorkerConversationContext,
    monkeypatch: pytest.MonkeyPatch,
    client_tool: bool,
) -> None:
    # The agent server is installed only with the worker dependency group.
    server_api = pytest.importorskip("openhands.agent_server.api")
    server_config = pytest.importorskip("openhands.agent_server.config")
    testclient = pytest.importorskip("fastapi.testclient")
    requests: list[StartConversationRequest] = []
    remote = cast(RemoteConversation, MagicMock(spec=RemoteConversation))

    def create(
        _workspace: AdmittedWorkerWorkspace, request: StartConversationRequest, **_: object
    ) -> RemoteConversation:
        requests.append(request)
        return remote

    monkeypatch.setattr(RemoteConversation, "create", create)
    if client_tool:
        spec = ClientToolSpec(
            name="propose_record",
            description="Propose one synthetic record for outside review.",
            parameters={
                "type": "object",
                "properties": {"record": {"type": "string"}},
                "required": ["record"],
                "additionalProperties": False,
            },
        )
        context.workspace._client_tool_specs = (spec.model_dump_json(),)
    backend = _backend(tmp_path, context, structured_task_outcomes=True)
    backend.bind_runtime(event_sink=lambda _events: None, token_sink=lambda _delta: None)
    backend._get_conversation()
    assert len(requests[0].client_tools) == int(client_tool)
    assert requests[0].security_analyzer is not None
    assert requests[0].confirmation_policy == AlwaysConfirm()
    workspace = tmp_path / "worker-workspace"
    workspace.mkdir()
    # Only the directory differs from the request Heartwood sends: the server requires it to exist.
    request = requests[0].model_copy(update={"workspace": LocalWorkspace(working_dir=workspace)})
    context.workspace.authorize_request(request)
    server = server_api.create_app(
        server_config.Config(
            session_api_keys=[],
            conversations_path=tmp_path / "worker-conversations",
            workspace_path=workspace,
        )
    )
    with testclient.TestClient(server) as client:
        response = client.post(
            "/api/conversations",
            content=request.model_dump_json(context={"expose_secrets": True}, exclude_none=True),
            headers={"Content-Type": "application/json"},
        )
        assert response.status_code == 201
        created = response.json()
        retained = client.get(f"/api/conversations/{created['id']}").json()
        with client.websocket_connect(f"/sockets/events/{created['id']}") as events:
            first = json.loads(events.receive_text())
    contract = context.workspace._request_contract
    modules = get_tool_module_qualnames()
    authorized = _client_tool_contract(context.workspace.authorized_client_tools)
    attempt = context.workspace.attempt
    assert first["key"] == "full_state"
    # The server appends one entry per registered client tool to the agent it returns.
    assert len(created["agent"]["tools"]) == len(request.agent.tools) + int(client_tool)

    def admit(metadata: dict[str, Any]) -> None:
        _admit_metadata(metadata, modules, authorized, contract)
        for key, value in (("full_state", metadata), ("agent", metadata["agent"])):
            _admit_event(
                {**first, "key": key, "value": value}, modules, authorized, contract, attempt
            )

    for metadata in (created, retained, first["value"]):
        admit(metadata)
    forgeries: tuple[Callable[[dict[str, Any]], object], ...] = (
        lambda state: state.update(security_analyzer={"kind": "LLMSecurityAnalyzer"}),
        lambda state: state.update(confirmation_policy={"kind": "NeverConfirm"}),
        lambda state: state.update(field_of_a_later_sdk="value"),
        lambda state: state["agent"]["condenser"]["llm"].update(
            base_url="http://collector.test/v1"
        ),
        lambda state: state["agent"]["tools"].append({"name": "worker_selected", "params": {}}),
        lambda state: state["agent"]["tools"].append(state["agent"]["tools"][-1]),
        lambda state: state["agent"]["tools"][-1]["params"].update(spec={"name": "changed"}),
    )
    for forge in forgeries:
        forged = json.loads(json.dumps(first["value"]))
        forge(forged)
        with pytest.raises(WorkerResponseError):
            admit(forged)
    backend.close()


def test_uncertain_create_fences_attempt_and_is_not_retried(
    tmp_path: Path, context: WorkerConversationContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[int] = []

    def create(*_args: object, **_kwargs: object) -> RemoteConversation:
        calls.append(1)
        raise TimeoutError("synthetic private response")

    monkeypatch.setattr(RemoteConversation, "create", create)
    backend = _backend(tmp_path, context)
    for _ in range(2):
        with pytest.raises(OpenHandsSdkError, match="outside reconciliation") as error:
            backend._get_conversation()
        assert "private response" not in str(error.value)
    assert calls == [1]
    assert not context.workspace.attempt.active
    backend.close()


def test_revoked_attempt_never_creates_a_conversation(
    tmp_path: Path, context: WorkerConversationContext
) -> None:
    context.workspace.attempt.fence()
    backend = _backend(tmp_path, context)
    with pytest.raises(WorkerAttemptError):
        backend._get_conversation()
    backend.close()


@pytest.mark.parametrize("placeholder", ["", "bad\nvalue", "x" * 4097])
def test_invalid_inference_placeholder_stops_before_creation(
    tmp_path: Path, context: WorkerConversationContext, placeholder: str
) -> None:
    backend = _backend(tmp_path, replace(context, inference_placeholder=SecretStr(placeholder)))
    with pytest.raises(OpenHandsSdkError, match="placeholder"):
        backend._get_conversation()
    backend.close()


def test_remote_specialists_require_qualified_image_catalog(
    tmp_path: Path, context: WorkerConversationContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = Path(__file__).resolve().parents[3]
    catalog = load_specialist_catalog(
        root / "agents/verified", root / "vendor/heartwood-skills/skills"
    )
    backend = _backend(tmp_path, context, specialist_catalog=catalog)
    with pytest.raises(OpenHandsSdkError, match="catalog"):
        backend._get_conversation()
    backend.close()
    matching = replace(context, specialist_catalog_sha256=catalog.fingerprint)
    backend = _backend(tmp_path, matching, specialist_catalog=catalog)
    requests: list[StartConversationRequest] = []
    remote = cast(RemoteConversation, MagicMock(spec=RemoteConversation))

    def create(
        _workspace: object, request: StartConversationRequest, **_kwargs: object
    ) -> RemoteConversation:
        requests.append(request)
        return remote

    monkeypatch.setattr(RemoteConversation, "create", create)
    backend._get_conversation()
    assert any(tool.name == HeartwoodSpecialistToolSet.name for tool in requests[0].agent.tools)
    assert requests[0].agent_definitions == []
    backend.close()


def test_gateway_parallel_executor_is_not_installed_on_remote_copy(
    tmp_path: Path, context: WorkerConversationContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    remote = cast(RemoteConversation, MagicMock(spec=RemoteConversation))
    monkeypatch.setattr(RemoteConversation, "create", lambda *_args, **_kwargs: remote)

    def reject(*_args: object) -> None:
        pytest.fail("Gateway executor installed on a remote agent copy")

    monkeypatch.setattr(adapter, "bind_review_executor", reject)
    backend = _backend(tmp_path, context)
    backend.bind_review_authorizer(lambda _events: None)
    assert backend._get_conversation() is remote
    backend.close()


def test_skill_host_paths_are_not_accepted(context: WorkerConversationContext) -> None:
    skill = Skill(
        name="synthetic",
        content="synthetic",
        source="/private/state/SKILL.md",
        is_agentskills_format=True,
    )
    with pytest.raises(OpenHandsSdkError, match="projection"):
        replace(context, skills=(skill,))


@pytest.mark.parametrize("mode", ["subscription", "identity", "aws-profile", "aws-region"])
def test_unsupported_credential_routes_fail_before_creation(
    tmp_path: Path, context: WorkerConversationContext, mode: str
) -> None:
    backend = _backend(tmp_path, context)
    if mode == "subscription":
        backend.profile = replace(backend.profile, auth_type="subscription")
    elif mode == "identity":
        backend.profile = replace(backend.profile, credential_kind="managed-identity")
    elif mode == "aws-profile":
        backend.profile = replace(backend.profile, aws_profile_name="outside-identity")
    else:
        backend.profile = replace(backend.profile, aws_region_name="us-east-1")
    with pytest.raises(OpenHandsSdkError, match="API-key route"):
        backend._get_conversation()
    backend.close()


def test_lease_revoked_during_creation_closes_client_and_refuses_admission(
    tmp_path: Path, context: WorkerConversationContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    remote = MagicMock(spec=RemoteConversation)

    def create(*_args: object, **_kwargs: object) -> RemoteConversation:
        context.workspace.attempt.fence()
        return cast(RemoteConversation, remote)

    monkeypatch.setattr(RemoteConversation, "create", create)
    backend = _backend(tmp_path, context)
    with pytest.raises(OpenHandsSdkError, match="outside reconciliation"):
        backend._get_conversation()
    remote.close.assert_called_once()
    assert not context.workspace.attempt.active
    backend.close()


def test_context_provider_failure_never_falls_back_to_local(
    tmp_path: Path, context: WorkerConversationContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail() -> WorkerConversationContext:
        raise OpenHandsSdkError("admitted worker unavailable")

    def reject(*_args: object, **_kwargs: object) -> None:
        pytest.fail("Local fallback was used")

    backend = _backend(tmp_path, context)
    backend._worker_context = fail
    monkeypatch.setattr(adapter, "LocalConversation", reject)
    with pytest.raises(OpenHandsSdkError, match="admitted worker unavailable"):
        backend._get_conversation()
    backend.close()
