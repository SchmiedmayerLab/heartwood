# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""OpenHands SDK conversation adapter."""

from __future__ import annotations

# OpenHands reads these settings while its public types are imported.
import asyncio
import hashlib
import json
import math
import os
import re
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, replace
from importlib.metadata import version
from pathlib import Path
from threading import Event as ThreadEvent
from threading import Lock, RLock, Thread, current_thread
from typing import Any, Literal, Protocol, TypedDict, cast

os.environ.setdefault("LITELLM_LOCAL_MODEL_COST_MAP", "True")
os.environ.setdefault("LOG_LEVEL", "ERROR")
os.environ.setdefault("OPENHANDS_SUPPRESS_BANNER", "1")

from openhands.sdk import LLM, Agent, AgentContext, LLMStreamChunk, LocalConversation, Tool
from openhands.sdk.context.condenser import LLMSummarizingCondenser
from openhands.sdk.context.condenser.llm_summarizing_condenser import resolve_context_limit
from openhands.sdk.context.view.observation_disposition import (
    ActionOutcomeIntegrityError,
    bind_action_outcomes,
)
from openhands.sdk.conversation import (
    BaseConversation,
    ConversationExecutionStatus,
    ConversationState,
    RemoteConversation,
)
from openhands.sdk.conversation.conversation_stats import ConversationStats
from openhands.sdk.conversation.request import StartConversationRequest
from openhands.sdk.event import (
    ActionEvent,
    AgentErrorEvent,
    Event,
    MessageEvent,
    ObservationBaseEvent,
    ObservationEvent,
    StreamingDeltaEvent,
    UserRejectObservation,
)
from openhands.sdk.event.conversation_error import ConversationErrorEvent
from openhands.sdk.llm import Metrics, content_to_str
from openhands.sdk.llm.utils.runtime_metadata import detect_provider
from openhands.sdk.security import (
    AlwaysConfirm,
    EnsembleSecurityAnalyzer,
    PatternSecurityAnalyzer,
    PolicyRailSecurityAnalyzer,
    SecurityAnalyzerBase,
)
from openhands.sdk.settings import (
    LLMSummarizingCondenserSettings,
    OpenHandsAgentSettings,
    VerificationSettings,
)
from openhands.sdk.skills import Skill
from openhands.sdk.subagent import AgentDefinition, register_agent_if_absent
from openhands.sdk.tool.builtins import ThinkAction
from openhands.sdk.tool.builtins.finish import FinishTool
from openhands.sdk.tool.client_tool import register_client_tools
from openhands.sdk.tool.schema import Observation
from openhands.sdk.workspace import LocalWorkspace
from openhands.tools import TaskTrackerTool, TerminalTool
from openhands.tools.file_editor import FileEditorAction
from openhands.tools.preset import TaskOutcome
from openhands.tools.task import TaskAction, TaskObservation
from openhands.tools.task_tracker import TaskTrackerAction, TaskTrackerObservation
from openhands.tools.terminal import TerminalAction, TerminalObservation
from pydantic import SecretStr

from heartwood.core_adapter import (
    BackendAgentMessageEvent,
    BackendConfirmationRequestEvent,
    BackendConfirmationResolutionEvent,
    BackendErrorCode,
    BackendErrorEvent,
    BackendEvent,
    BackendEventPublisher,
    BackendEventSink,
    BackendExecutionSettledEvent,
    BackendLifecycle,
    BackendLifecycleEvent,
    BackendSubagent,
    BackendSubagentEvent,
    BackendSubagentStatus,
    BackendTask,
    BackendTaskPlanEvent,
    BackendTaskStatus,
    BackendToolCallEvent,
    BackendToolExecutionEvent,
    BackendUsage,
    BackendUsageEvent,
    PendingActionGroup,
    ProposedToolCall,
    ReviewClass,
    TokenDeltaSink,
    ToolExecution,
    pending_action_group,
)
from heartwood.core_adapter.agent_views import PRESENT_VIEW_TOOL
from heartwood.gateway._access import CAPABILITY_ENVIRONMENT
from heartwood.gateway._managed_inference import (
    ManagedInferenceError,
    configure_managed_inference,
    require_managed_base_url,
)
from heartwood.gateway._model_settings import ModelProfile, ModelSettingsError
from heartwood.gateway._openhands_context_budget import (
    AGENT_TURN_TOKEN_RESERVE,
    fixed_prompt_error,
)
from heartwood.gateway._openhands_failures import (
    backend_error as _backend_error,
)
from heartwood.gateway._openhands_failures import (
    classified_error_code as _classified_error_code,
)
from heartwood.gateway._openhands_failures import (
    install_privacy_safe_retry_logging,
)
from heartwood.gateway._openhands_models import (
    OpenHandsModelError,
    openhands_default_reasoning_effort,
    request_endpoint_for_model,
)
from heartwood.gateway._openhands_persistence import ContentMinimizedLocalFileStore
from heartwood.gateway._remote_workspace import AdmittedRemoteWorkspace, WorkerBranch
from heartwood.gateway._review_executor import (
    ReviewBatchAuthorizer,
    bind_review_executor,
    scoped_review_execution_enabled,
)
from heartwood.gateway._skill_settings import SkillSettingsError, load_verified_skills
from heartwood.gateway._specialist_task import (
    HeartwoodSpecialistObservation,
    HeartwoodSpecialistToolSet,
    SpecialistToolRole,
)
from heartwood.gateway._specialists import (
    SpecialistCatalog,
    SpecialistCatalogError,
    specialist_agent_factory,
)
from heartwood.gateway._subscriptions import (
    OpenHandsOpenAISubscription,
    SubscriptionError,
    create_openai_subscription_llm,
)
from heartwood.gateway._terminal_environment import terminal_environment
from heartwood.gateway._view_tool import present_view_tool
from heartwood.gateway._worker_events import AdmittedWorkerWorkspace
from heartwood.schemas import ActionReviewMode, JsonValue
from heartwood.schemas.evaluation import EvaluationRuntimeObservation
from heartwood.schemas.project_paths import ProjectPathError, project_relative_path
from heartwood.skills import SkillManifest

install_privacy_safe_retry_logging()


class _UsageSource(Protocol):
    @property
    def stats(self) -> ConversationStats: ...


@dataclass(frozen=True)
class _ConversationRead:
    branch: tuple[Event, ...]
    execution_status: ConversationExecutionStatus
    usage: tuple[BackendUsage, ...]

    @property
    def last_user_message(self) -> MessageEvent | None:
        """Find the active branch event OpenHands tracks as its last user message."""
        for event in reversed(self.branch):
            if isinstance(event, MessageEvent) and event.source == "user":
                return event
        return None


class OpenHandsSdkError(RuntimeError):
    """Raised when an OpenHands conversation cannot be configured or run."""


ConversationFactory = Callable[
    [Callable[[Event], None], Callable[[LLMStreamChunk], None]],
    BaseConversation,
]
OpenHandsModules = tuple[Any, Any, Any, Any]

_AGENT_LLM_MAX_ATTEMPTS = 3
_AGENT_LLM_LOCAL_MAX_ATTEMPTS = 2
_AGENT_LLM_RETRY_MAX_WAIT_SECONDS = 8
_AGENT_LLM_RETRY_MIN_WAIT_SECONDS = 1
_AGENT_LLM_RETRY_MULTIPLIER = 2.0
_AGENT_LLM_LOCAL_TIMEOUT_SECONDS = 600
_AGENT_LLM_TIMEOUT_SECONDS = 180
_AGENT_LLM_DEFAULT_MAX_MESSAGE_CHARS = 30_000
_AGENT_LLM_ESTIMATED_CHARS_PER_TOKEN = 4
_AGENT_CONDENSER_MAX_EVENTS = 240
_AGENT_CONDENSER_KEEP_FIRST = 2
_AGENT_MAX_ITERATIONS_PER_RUN = 100
_AGENT_PROGRESS_POLL_SECONDS = 0.25
_AGENT_REMOTE_PROGRESS_FALLBACK_SECONDS = 5.0
_AGENT_WORKER_TRANSITION_TIMEOUT_SECONDS = 10
_AGENT_WORKER_SHUTDOWN_TIMEOUT_SECONDS = 30
_MAX_TOOL_RESULT_CHARS = 16_000
_MAX_TOOL_RESULT_LINES = 240
_OPENHANDS_FINISH_TOOL_NAME = "finish"
_OPENHANDS_ERROR_STATUSES = frozenset(
    {
        ConversationExecutionStatus.ERROR,
        ConversationExecutionStatus.STUCK,
        ConversationExecutionStatus.DELETING,
    }
)
_SPECIALIST_REGISTRATION_LOCK = Lock()
_REGISTERED_HEARTWOOD_SPECIALISTS: dict[str, AgentDefinition] = {}


class _ConversationRuntimeOptions(TypedDict):
    max_iteration_per_run: int
    stuck_detection: bool


def register_specialist_catalog(catalog: SpecialistCatalog) -> None:
    """Register verified advisory factories once in the current native runtime."""
    for role in catalog.available_roles:
        definition = role.definition
        with _SPECIALIST_REGISTRATION_LOCK:
            registered_definition = _REGISTERED_HEARTWOOD_SPECIALISTS.get(definition.name)
            if registered_definition is not None:
                # The same release definition loads from a different path in a checkout and
                # in an installed wheel; only its content identifies it, as in the fingerprint.
                if registered_definition.model_dump(
                    mode="json", exclude={"source"}
                ) != definition.model_dump(mode="json", exclude={"source"}):
                    raise OpenHandsSdkError(
                        f"specialized agent name has conflicting definitions: {definition.name}"
                    )
                continue
            registered = register_agent_if_absent(
                name=definition.name,
                factory_func=specialist_agent_factory(role),
                description=definition,
            )
            if not registered:
                raise OpenHandsSdkError(
                    f"specialized agent name is already registered outside Heartwood: "
                    f"{definition.name}"
                )
            _REGISTERED_HEARTWOOD_SPECIALISTS[definition.name] = definition


def prepare_openhands_sdk(env: Mapping[str, str] | None = None) -> OpenHandsModules:
    """Load the pinned OpenHands runtime with Heartwood's upstream defaults."""
    _configure_upstream_defaults(env)
    from openhands import sdk, tools
    from openhands.sdk import skills

    from heartwood.gateway import _project_file_editor

    return sdk, skills, tools, _project_file_editor


@dataclass(frozen=True, slots=True)
class WorkerConversationContext:
    """Operator-supplied configuration for one already admitted worker attempt."""

    workspace: AdmittedWorkerWorkspace
    inference_placeholder: SecretStr
    skills: tuple[Skill, ...] = ()
    specialist_catalog_sha256: str | None = None

    def __post_init__(self) -> None:
        if self.workspace.working_dir != "/workspace":
            raise OpenHandsSdkError("Worker workspace must use the image's project directory")
        names: set[str] = set()
        for skill in self.skills:
            if (
                re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", skill.name) is None
                or skill.name in names
                or skill.source != f"/skills/{skill.name}/SKILL.md"
                or not skill.is_agentskills_format
                or skill.mcp_tools
                or "!`" in skill.content
                or (
                    skill.resources is not None
                    and skill.resources.skill_root != f"/skills/{skill.name}"
                )
            ):
                raise OpenHandsSdkError("Worker Skills require an explicit content projection")
            names.add(skill.name)


class OpenHandsSdkBackend:
    """Run a real OpenHands conversation behind the Heartwood event facade."""

    def __init__(
        self,
        *,
        profile: ModelProfile,
        workspace: Path,
        persistence_dir: Path,
        conversation_key: str,
        verified_skills: Sequence[SkillManifest] = (),
        specialist_catalog: SpecialistCatalog | None = None,
        credential_environment_names: Sequence[str] = (),
        env: Mapping[str, str] | None = None,
        llm_extra_body: Mapping[str, object] | None = None,
        native_tool_calling: bool | None = None,
        api_mode: Literal["chat", "responses"] | None = None,
        conversation_factory: ConversationFactory | None = None,
        worker_context: Callable[[], WorkerConversationContext] | None = None,
        structured_task_outcomes: bool = False,
        review_batch_authorizer: ReviewBatchAuthorizer | None = None,
        managed_inference: bool = False,
        reasoning_effort_error: str | None = None,
    ) -> None:
        profile.validate()
        self.profile = profile
        # The gateway's route check; a refused level stops every turn instead of changing.
        self._reasoning_effort_error = reasoning_effort_error
        self._managed_inference = managed_inference
        self.workspace = workspace.resolve()
        self.verified_skills = tuple(verified_skills)
        self.specialist_catalog = specialist_catalog
        self.persistence_dir = persistence_dir.resolve()
        self.conversation_key = conversation_key
        self._credential_environment_names = tuple(sorted(set(credential_environment_names)))
        self.env = env
        self._llm_extra_body = dict(llm_extra_body or {})
        self._native_tool_calling = native_tool_calling
        self._api_mode = api_mode
        self._security_analyzer: SecurityAnalyzerBase | None = None
        if conversation_factory is not None and worker_context is not None:
            raise OpenHandsSdkError("Choose one conversation factory")
        self._worker_context = worker_context
        self._worker_creation_attempted = False
        self._worker_llm: LLM | None = None
        self._fixed_prompt_admitted_limit: int | None = None
        self._conversation_factory = conversation_factory or (
            self._worker_conversation_factory
            if worker_context is not None
            else self._default_conversation_factory
        )
        self._injected_conversation_factory = conversation_factory is not None
        self._structured_task_outcomes = structured_task_outcomes
        self._review_batch_authorizer = review_batch_authorizer
        self._conversation: BaseConversation | None = None
        self._worker_branch: WorkerBranch | None = None
        self._conversation_lock = RLock()
        self._conversation_closing = False
        self._conversation_starting = False
        self._closed = False
        self._event_sink: BackendEventSink = lambda _events: None
        self._token_sink: TokenDeltaSink = lambda _delta: None
        self._run_thread: Thread | None = None
        self._worker_threads: set[Thread] = set()
        self._run_lock = Lock()
        # Serialize native message writes with the publisher's final handoff.
        self._message_lock = Lock()
        self._message_owner: Thread | None = None
        self._steering_message_id: str | None = None
        self._announce_running = False
        self._execution_active = False
        self._run_failed = False
        self._run_cancelled = ThreadEvent()
        self._agent_loop: asyncio.AbstractEventLoop | None = None
        self._agent_task: asyncio.Task[Any] | None = None
        self._agent_started = False
        self._progress_changed = ThreadEvent()
        self._view_repair_lock = Lock()
        self._view_repair_actions: set[str] = set()
        self._view_repair_boundary_reached = False
        self._view_repair_paused_internally = False

    @property
    def backend_id(self) -> str:
        """Return the backend id."""
        return "openhands-sdk"

    @property
    def configuration_error(self) -> str | None:
        """Return a safe preflight error before recording a route decision."""
        if self._reasoning_effort_error is not None:
            return self._reasoning_effort_error
        if self._managed_inference:
            try:
                require_managed_base_url(self.profile.base_url)
            except ManagedInferenceError as error:
                return str(error)
        try:
            request_endpoint = request_endpoint_for_model(
                self.profile.model,
                self.profile.policy_endpoint,
                api_mode=self._api_mode,
            )
        except OpenHandsModelError:
            return "OpenHands could not inspect the active model request path"
        if request_endpoint != self.profile.policy_endpoint:
            return "The active model profile request path does not match OpenHands"
        if self._worker_context is not None:
            return self._worker_profile_error()
        if self.profile.auth_type == "subscription":
            try:
                if not OpenHandsOpenAISubscription().credential_available():
                    return "ChatGPT sign-in is required for the active model profile"
            except SubscriptionError:
                return "OpenHands could not inspect the active ChatGPT sign-in"
            return None
        try:
            self.profile.resolve_api_key(self.env)
        except ModelSettingsError:
            return "active model profile credential reference is unavailable"
        return None

    @property
    def model_endpoint(self) -> str:
        """Return the declared normalized endpoint evaluated by Heartwood policy."""
        return self.profile.policy_endpoint

    @property
    def model_id(self) -> str:
        """Return the declared model identifier used for result disclosure review."""
        return self.profile.model

    @property
    def model_profile_id(self) -> str:
        """Return the selected non-secret profile identifier."""
        return self.profile.profile_id

    @property
    def capability_tier(self) -> str:
        """Return the configured model capability tier."""
        return self.profile.capability_tier

    @property
    def reasoning_effort(self) -> str | None:
        """Return the level sent with each model call; None leaves the OpenHands default."""
        return self.profile.reasoning_effort

    @property
    def credential_reference(self) -> str | None:
        """Return the selected non-secret credential reference."""
        return self.profile.credential_reference

    @property
    def continuation_requires_model_authorization(self) -> bool:
        """Return true because OpenHands may call the model after continuing."""
        return True

    def bind_review_authorizer(self, authorize: ReviewBatchAuthorizer) -> None:
        """Bind deployment admission before creating or restoring the native conversation."""
        with self._conversation_lock:
            if (
                self._conversation is not None
                or self._conversation_starting
                or self._conversation_closing
            ):
                raise OpenHandsSdkError(
                    "Review admission must be bound before conversation startup"
                )
            self._review_batch_authorizer = authorize

    def evaluation_observation(
        self, *, platform: str, policy_fingerprint: str, action_review: ActionReviewMode
    ) -> EvaluationRuntimeObservation:
        """Inspect the actual SDK model object without issuing a model request."""
        state = self._get_conversation().state
        llm = state.agent.llm
        options = llm.model_dump(
            mode="json",
            include={
                "model",
                "base_url",
                "api_version",
                "api_mode",
                "capability_overrides",
                "max_input_tokens",
                "max_output_tokens",
                "max_message_chars",
                "temperature",
                "top_p",
                "top_k",
                "seed",
                "reasoning_effort",
                "reasoning_summary",
                "enable_encrypted_reasoning",
                "native_tool_calling",
                "extended_thinking_budget",
                "litellm_extra_body",
                "disable_vision",
                "disable_stop_word",
                "force_string_serializer",
                "custom_tokenizer",
                "stream",
                "num_retries",
                "timeout",
            },
        )
        options["policy_endpoint"] = self.profile.policy_endpoint
        content = json.dumps(options, sort_keys=True, separators=(",", ":"))
        security = json.dumps(
            {
                "deployment_policy": policy_fingerprint,
                "confirmation": state.confirmation_policy.model_dump(mode="json"),
                "analyzer": state.security_analyzer.model_dump(mode="json")
                if state.security_analyzer is not None
                else None,
            },
            sort_keys=True,
            separators=(",", ":"),
        )
        return EvaluationRuntimeObservation(
            backend=self.backend_id,
            source="injected" if self._injected_conversation_factory else "production",
            request_model=llm.model,
            openhands_version=version("openhands-sdk"),
            model_options_fingerprint=hashlib.sha256(content.encode()).hexdigest(),
            platform=platform,
            policy_fingerprint=hashlib.sha256(security.encode()).hexdigest(),
            action_review=action_review,
            max_input_tokens=llm.max_input_tokens,
            max_output_tokens=llm.max_output_tokens,
            tool_concurrency=state.agent.tool_concurrency_limit,
            scoped_advisory_reviews=scoped_review_execution_enabled(state.agent),
            specialist_catalog_fingerprint=(
                self.specialist_catalog.fingerprint if self.specialist_catalog is not None else None
            ),
        )

    def bind_runtime(
        self,
        *,
        event_sink: BackendEventSink,
        token_sink: TokenDeltaSink,
    ) -> None:
        """Bind the gateway-owned durable and transient runtime sinks."""
        self._event_sink = event_sink
        self._token_sink = token_sink

    def reconcile(
        self,
        *,
        session_id: str,
        known_source_event_ids: frozenset[str],
    ) -> tuple[BackendEvent, ...]:
        """Translate persisted OpenHands state not yet committed by Heartwood."""
        if any(
            source.startswith("openhands:") and source.endswith(":proposal")
            for source in known_source_event_ids
        ):
            source = self._error_source("legacy-action-binding")
            if source in known_source_event_ids:
                return ()
            return (
                BackendErrorEvent(
                    error_code=BackendErrorCode.SESSION_RUNTIME_INCOMPATIBLE,
                    source_event_id=source,
                ),
            )
        try:
            conversation = self._get_conversation()
            with self._run_lock:
                # Live publication owns these events until its final callback returns.
                # Replay must not consume observations before live evidence is captured.
                if self._worker_threads:
                    return ()
            return self._reconcile_conversation(
                conversation,
                session_id=session_id,
                known_source_event_ids=known_source_event_ids,
            )
        except Exception as error:
            backend_error = _backend_error(
                error,
                source_event_id=self._error_source(
                    "action-history-integrity"
                    if isinstance(error, ActionOutcomeIntegrityError)
                    else "conversation-unavailable"
                ),
            )
            return (
                () if backend_error.source_event_id in known_source_event_ids else (backend_error,)
            )

    def _reconcile_conversation(
        self,
        conversation: BaseConversation,
        *,
        session_id: str,
        known_source_event_ids: frozenset[str],
    ) -> tuple[BackendEvent, ...]:
        """Translate one already-owned conversation without reopening it."""
        state = self._read(conversation)
        branch = state.branch
        outcomes = bind_action_outcomes(branch, strict=True)
        actions_by_id, action_groups = self._action_resolution_context(branch, outcomes)
        translated: list[BackendEvent] = []
        seen_source_event_ids = set(known_source_event_ids)
        settled: set[str] = set()
        has_action_error = False
        for event in branch:
            outcome_id = outcomes.get(event.id)
            if outcome_id is not None:
                if outcome_id in settled:
                    continue
                settled.add(outcome_id)
            failed_action = (
                actions_by_id.get(outcome_id)
                if isinstance(event, AgentErrorEvent) and outcome_id is not None
                else None
            )
            for backend_event in self._translate_event(
                event,
                session_id=session_id,
                actions_by_id=actions_by_id,
                action_groups=action_groups,
                failed_action=failed_action,
            ):
                # An interruption already journaled on a prior read still explains this state.
                if (
                    isinstance(backend_event, BackendErrorEvent)
                    and backend_event.error_code == BackendErrorCode.ACTION_OUTCOME_UNKNOWN
                    and backend_event.action_id is not None
                ):
                    has_action_error = True
                if backend_event.source_event_id in seen_source_event_ids:
                    continue
                translated.append(backend_event)
                if backend_event.source_event_id is not None:
                    seen_source_event_ids.add(backend_event.source_event_id)
        for state_event in self._state_events(
            conversation, state=state, has_action_error=has_action_error
        ):
            if state_event.source_event_id in seen_source_event_ids:
                continue
            translated.append(state_event)
            if state_event.source_event_id is not None:
                seen_source_event_ids.add(state_event.source_event_id)
        return tuple(translated)

    def pending_action_group(
        self,
        *,
        session_id: str,  # noqa: ARG002
    ) -> PendingActionGroup | None:
        """Return the atomic unmatched executable action group from OpenHands state."""
        try:
            conversation = self._get_conversation()
        except Exception:
            return None
        state = self._read(conversation)
        if state.execution_status != ConversationExecutionStatus.WAITING_FOR_CONFIRMATION:
            return None
        return self._unmatched_action_group(state.branch)

    def conversation_readable(self, *, session_id: str) -> bool:  # noqa: ARG002
        """Return whether the conversation can be opened, so no pending group means none."""
        try:
            self._get_conversation()
        except Exception:
            return False
        return True

    def submit_turn(self, *, session_id: str, prompt: str) -> tuple[BackendEvent, ...]:
        """Submit a user task and start or steer the active OpenHands run."""
        return self._submit_message(session_id=session_id, prompt=prompt, sender="heartwood-user")

    def submit_context(self, *, session_id: str, content: str) -> tuple[BackendEvent, ...]:
        """Submit approved external data using the existing native message and run path."""
        return self._submit_message(session_id=session_id, prompt=content, sender="outside-result")

    def _submit_message(
        self, *, session_id: str, prompt: str, sender: str
    ) -> tuple[BackendEvent, ...]:
        try:
            conversation = self._get_conversation()
            with self._message_lock:
                with self._run_lock:
                    cancelled = self._run_cancelled.is_set()
                    if self._message_owner is not None:
                        if self._run_failed:
                            return (BackendErrorEvent(error_code=BackendErrorCode.WORKER_STOPPED),)
                        if cancelled and self._execution_active:
                            return (BackendErrorEvent(error_code=BackendErrorCode.INVALID_STATE),)
                before = self._read(conversation)
                if error_code := self._message_run_error(conversation, before):
                    return (BackendErrorEvent(error_code=error_code),)
                # A worker can fail while a remote state read is in progress.
                with self._run_lock:
                    if self._message_owner is not None and self._run_failed:
                        return (BackendErrorEvent(error_code=BackendErrorCode.WORKER_STOPPED),)
                conversation.send_message(prompt, sender=sender)
                # OpenHands records the fixed prompt with the first message, before any run.
                if error_code := self._fixed_prompt_error(conversation):
                    return (BackendErrorEvent(error_code=error_code),)
                after = self._read(conversation)
                if error_code := self._message_run_error(conversation, after):
                    return (BackendErrorEvent(error_code=error_code),)
                with self._run_lock:
                    if self._message_owner is not None:
                        if self._run_cancelled.is_set() and not cancelled:
                            return (BackendErrorEvent(error_code=BackendErrorCode.INVALID_STATE),)
                        if self._run_failed:
                            return (BackendErrorEvent(error_code=BackendErrorCode.WORKER_STOPPED),)
                        message = after.last_user_message
                        if (
                            message is not None
                            and message.sender == sender
                            and _message_text(message) == prompt
                            and all(event.id != message.id for event in before.branch)
                        ):
                            self._steering_message_id = message.id
                        return ()
                if not self._start_run(session_id=session_id, conversation=conversation):
                    return (BackendErrorEvent(error_code=BackendErrorCode.INVALID_STATE),)
        except Exception as error:
            return (_backend_error(error),)
        return (_running_event(),)

    def _message_run_error(
        self, conversation: BaseConversation, state: _ConversationRead
    ) -> BackendErrorCode | None:
        # Running OpenHands while it waits for confirmation approves the action set.
        if state.execution_status == ConversationExecutionStatus.WAITING_FOR_CONFIRMATION:
            return BackendErrorCode.INVALID_STATE
        return self._interrupted_outcome_error(conversation, state=state)

    def resolve_confirmation(
        self,
        *,
        session_id: str,
        action_group_id: str,
        approved: bool,
        reason: str | None = None,
    ) -> tuple[BackendEvent, ...]:
        """Resolve the complete OpenHands pending action set.

        A rejection sends ``reason`` to the agent as the result of every action in the
        set, or a generic rejection without one.
        """
        pending_group = self.pending_action_group(session_id=session_id)
        if pending_group is None or pending_group.group_id != action_group_id:
            return (
                BackendErrorEvent(
                    error_code=BackendErrorCode.INVALID_STATE,
                ),
            )
        try:
            conversation = self._get_conversation()
        except Exception as error:
            return (_backend_error(error),)
        if not approved:
            try:
                conversation.reject_pending_actions(
                    reason or "User rejected the pending action set"
                )
                if not isinstance(conversation, RemoteConversation):
                    _conversation_state(conversation).rebuild_view()
            except Exception as error:
                return (_backend_error(error),)
            return (
                *self._confirmation_resolution_events(
                    pending_group,
                    approved=False,
                ),
                *self._state_events(),
            )
        if not self._wait_for_run_boundary(_AGENT_WORKER_TRANSITION_TIMEOUT_SECONDS):
            return (
                BackendErrorEvent(
                    error_code=BackendErrorCode.WORKER_STOPPED,
                ),
            )
        try:
            fixed_prompt_error = self._fixed_prompt_error(conversation)
        except Exception as error:
            fixed_prompt_error = _backend_error(error).error_code
        if fixed_prompt_error is not None:
            return (
                BackendErrorEvent(
                    error_code=fixed_prompt_error,
                    approval_preflight_refused=True,
                ),
            )
        subagents = self._subagent_events_for_unmatched_actions(
            session_id=session_id,
            status=BackendSubagentStatus.RUNNING,
        )
        self._prepare_pending_action_view_repair(conversation)
        if not self._start_run(session_id=session_id, conversation=conversation):
            self._clear_pending_action_view_repair()
            return (
                BackendErrorEvent(
                    error_code=BackendErrorCode.INVALID_STATE,
                ),
            )
        return (
            *self._confirmation_resolution_events(
                pending_group,
                approved=True,
            ),
            *subagents,
            _running_event(),
        )

    def pause(self, *, session_id: str) -> tuple[BackendEvent, ...]:
        """Interrupt active OpenHands I/O and acknowledge a stable boundary."""
        conversation = self._conversation
        can_interrupt = self._request_run_cancellation()
        if conversation is None or not can_interrupt:
            return (
                BackendErrorEvent(
                    error_code=BackendErrorCode.INVALID_STATE,
                ),
            )
        conversation.interrupt()
        if not self._wait_for_run_boundary(_AGENT_WORKER_TRANSITION_TIMEOUT_SECONDS):
            return (
                BackendErrorEvent(
                    error_code=BackendErrorCode.WORKER_STOPPED,
                ),
            )
        # This is a live command response after the native run has stopped.
        # Its final publisher may still be waiting for the session command lock.
        return self._reconcile_conversation(
            conversation,
            session_id=session_id,
            known_source_event_ids=frozenset(),
        )

    def resume(self, *, session_id: str) -> tuple[BackendEvent, ...]:
        """Resume OpenHands in the background."""
        if self._run_active():
            return (
                BackendErrorEvent(
                    error_code=BackendErrorCode.INVALID_STATE,
                ),
            )
        try:
            conversation = self._get_conversation()
            state = self._read(conversation)
        except Exception as error:
            return (_backend_error(error),)
        outcome_error = self._interrupted_outcome_error(conversation, state=state)
        if outcome_error is not None:
            return (BackendErrorEvent(error_code=outcome_error),)
        if state.execution_status not in {
            ConversationExecutionStatus.PAUSED,
            ConversationExecutionStatus.IDLE,
        }:
            return (
                BackendErrorEvent(
                    error_code=BackendErrorCode.INVALID_STATE,
                ),
            )
        try:
            fixed_prompt_error = self._fixed_prompt_error(conversation)
        except Exception as error:
            return (_backend_error(error),)
        if fixed_prompt_error is not None:
            return (BackendErrorEvent(error_code=fixed_prompt_error),)
        if not self._start_run(session_id=session_id, conversation=conversation):
            return (
                BackendErrorEvent(
                    error_code=BackendErrorCode.INVALID_STATE,
                ),
            )
        return (_running_event(),)

    def close(self) -> None:
        """Release OpenHands conversation resources."""
        with self._conversation_lock:
            if self._closed:
                return
            if self._conversation_closing:
                raise OpenHandsSdkError("OpenHands conversation close is already in progress")
            self._conversation_closing = True
            conversation = self._conversation
        if conversation is None:
            with self._conversation_lock:
                self._closed = True
                self._conversation_closing = False
            return
        try:
            if self._request_run_cancellation():
                conversation.interrupt()
            if not self._wait_for_workers_exit(_AGENT_WORKER_SHUTDOWN_TIMEOUT_SECONDS):
                raise OpenHandsSdkError(
                    "OpenHands worker did not stop; session ownership remains active"
                )
            with self._conversation_lock:
                self._closed = True
            conversation.close()
        except Exception:
            with self._conversation_lock:
                self._closed = False
                self._conversation_closing = False
            raise
        with self._conversation_lock:
            if self._conversation is conversation:
                self._conversation = None
            self._conversation_closing = False

    def _get_conversation(self) -> BaseConversation:
        """Return the conversation, creating it once without holding the conversation lock.

        Creating a worker conversation launches the worker through the session, so the
        conversation lock, which commands take under the session command lock, is not
        held meanwhile. A caller that arrives while another creates it is refused rather
        than kept waiting; the session serializes its first read so that only callers
        holding session locks can arrive then.
        """
        with self._conversation_lock:
            self._require_open_locked()
            if self._conversation is not None:
                return self._conversation
            if self._conversation_starting:
                raise OpenHandsSdkError("OpenHands conversation is starting")
            self._conversation_starting = True
        conversation: BaseConversation | None = None
        try:
            conversation = self._conversation_factory(self._handle_sdk_event, self._handle_token)
            if self._review_batch_authorizer is not None and not isinstance(
                conversation, RemoteConversation
            ):
                agent = conversation.state.agent
                if not isinstance(agent, Agent):
                    raise OpenHandsSdkError("Advisory execution requires the native agent")
                bind_review_executor(agent, self._review_batch_authorizer)
            with self._conversation_lock:
                self._require_open_locked()
                self._conversation = conversation
                self._conversation_starting = False
            return conversation
        except BaseException:
            if conversation is not None:
                with suppress(Exception):
                    conversation.close()
            with self._conversation_lock:
                self._conversation_starting = False
            raise

    def _require_open_locked(self) -> None:
        if self._closed:
            raise OpenHandsSdkError("OpenHands conversation is closed")
        if self._conversation_closing:
            raise OpenHandsSdkError("OpenHands conversation is closing")

    def _default_conversation_factory(  # pragma: no cover - container integration
        self,
        callback: Callable[[Event], None],
        token_callback: Callable[[LLMStreamChunk], None],
    ) -> BaseConversation:
        _configure_upstream_defaults(self.env)
        managed_api_key = None
        if self._managed_inference:
            require_managed_base_url(self.profile.base_url)
            managed_api_key = configure_managed_inference(
                os.environ if self.env is None else self.env
            )
        self.workspace.mkdir(parents=True, exist_ok=True)
        self.persistence_dir.mkdir(parents=True, exist_ok=True)
        try:
            skills = load_verified_skills(self.verified_skills)
        except SkillSettingsError as error:
            raise OpenHandsSdkError(str(error)) from error
        self._register_specialized_agents()
        options = _llm_options(
            self.profile,
            api_key=managed_api_key or self.profile.resolve_api_key(self.env),
            extra_body=self._llm_extra_body,
            native_tool_calling=self._native_tool_calling,
            api_mode=self._api_mode,
            managed_inference=self._managed_inference,
        )
        if self.profile.auth_type == "subscription":
            for key in (
                "api_key",
                "base_url",
                "max_output_tokens",
                "model",
                "stream",
                "temperature",
            ):
                options.pop(key, None)
            llm = cast(
                LLM,
                create_openai_subscription_llm(
                    model=self.profile.model,
                    options=options,
                ),
            )
        else:
            llm = LLM(**options)
        agent = self._build_agent(llm, skills=skills, workspace=self.workspace)
        conversation_id = uuid.uuid5(uuid.NAMESPACE_URL, self.conversation_key)
        conversation_store = ContentMinimizedLocalFileStore(
            LocalConversation.get_persistence_dir(self.persistence_dir, conversation_id),
            cache_limit_size=_AGENT_MAX_ITERATIONS_PER_RUN,
        )
        conversation = LocalConversation(
            agent=agent,
            workspace=self.workspace,
            persistence_dir=self.persistence_dir,
            file_store=conversation_store,
            profile_store_dir=Path(conversation_store.root) / "profiles",
            conversation_id=conversation_id,
            callbacks=[callback],
            token_callbacks=[token_callback],
            **_conversation_runtime_options(),
            visualizer=None,
            delete_on_close=False,
        )
        analyzer, confirmation_policy = _security_configuration()
        self._security_analyzer = analyzer
        conversation.set_security_analyzer(analyzer)
        conversation.set_confirmation_policy(confirmation_policy)
        return conversation

    def _build_agent(self, llm: LLM, *, skills: list[Skill], workspace: Path) -> Agent:
        from heartwood.gateway._project_file_editor import PROJECT_FILE_EDITOR_SPEC

        tools = [
            Tool(
                name=TerminalTool.name,
                params=_terminal_tool_params(
                    self.profile,
                    self._credential_environment_names,
                    env=self.env,
                    remote_worker=self._worker_context is not None,
                ),
            ),
            Tool(
                name=PROJECT_FILE_EDITOR_SPEC,
                params={"project_root": str(workspace)},
            ),
            Tool(name=TaskTrackerTool.name),
        ]
        if specialist_tool := self._specialist_tool():
            tools.append(specialist_tool)
        if self._structured_task_outcomes:
            tools.append(Tool(name="FinishTool", params={"response_schema": TaskOutcome}))
        if self._worker_context is None:
            # A worker's agent server registers the session's client tools itself.
            tools.extend(register_client_tools([present_view_tool()]))
        settings = _agent_settings(
            llm=llm,
            tools=tools,
            context=_agent_context(skills),
            condenser=_context_condenser_settings(self.profile),
        )
        agent = settings.create_agent()
        if self._structured_task_outcomes:
            agent = agent.model_copy(
                update={
                    "include_default_tools": [
                        name for name in agent.include_default_tools if name != "FinishTool"
                    ]
                }
            )
        return agent

    def _worker_profile_error(self) -> str | None:
        if self._managed_inference:
            return "Managed local inference requires an outside authenticated worker route"
        if (
            self.profile.auth_type != "api_key"
            or self.profile.credential_kind == "managed-identity"
            or self.profile.aws_profile_name is not None
            or self.profile.aws_region_name is not None
        ):
            return "Worker inference requires an explicit API-key route"
        return None

    def _worker_conversation_factory(
        self,
        callback: Callable[[Event], None],
        _token_callback: Callable[[LLMStreamChunk], None],
    ) -> BaseConversation:
        if self._worker_context is None or self._worker_creation_attempted:
            raise OpenHandsSdkError("Worker conversation requires outside reconciliation")
        context = self._worker_context()
        lease = context.workspace.attempt
        lease.ensure_active()
        if reason := self._worker_profile_error():
            raise OpenHandsSdkError(reason)
        placeholder = context.inference_placeholder.get_secret_value()
        if not placeholder or len(placeholder) > 4096 or any(c in placeholder for c in "\0\r\n"):
            raise OpenHandsSdkError("Worker inference placeholder is invalid")
        if self.specialist_catalog is not None and (
            context.specialist_catalog_sha256 != self.specialist_catalog.fingerprint
        ):
            raise OpenHandsSdkError("Worker specialist catalog was not qualified for this image")
        options = _llm_options(
            self.profile,
            api_key=placeholder,
            extra_body=self._llm_extra_body,
            native_tool_calling=self._native_tool_calling,
            api_mode=self._api_mode,
        )
        options["api_key"] = placeholder
        self._worker_llm = LLM(**options)
        agent = self._build_agent(
            self._worker_llm, skills=list(context.skills), workspace=Path("/workspace")
        )
        analyzer, confirmation = _security_configuration()
        request = StartConversationRequest(
            agent=agent,
            workspace=LocalWorkspace(working_dir="/workspace"),
            conversation_id=lease.intent.conversation_id,
            confirmation_policy=confirmation,
            security_analyzer=analyzer,
            max_iterations=_AGENT_MAX_ITERATIONS_PER_RUN,
            stuck_detection=True,
            autotitle=False,
            tool_module_qualnames=dict(context.workspace.tool_modules),
            client_tools=list(context.workspace.authorized_client_tools),
        )

        def on_event(event: Event) -> None:
            lease.ensure_active()
            if isinstance(event, StreamingDeltaEvent) and event.content:
                self._token_sink(event.content)
            callback(event)

        lease.ensure_active()
        context.workspace.authorize_request(request)
        self._worker_creation_attempted = True
        conversation: RemoteConversation | None = None
        try:
            conversation = RemoteConversation.create(
                context.workspace, request, callbacks=[on_event], visualizer=None
            )
            lease.ensure_active()
        except BaseException as error:
            lease.fence()
            if conversation is not None:
                with suppress(Exception):
                    conversation.close()
            if not isinstance(error, Exception):
                raise
            raise OpenHandsSdkError("Worker conversation requires outside reconciliation") from None
        self._security_analyzer = analyzer
        return conversation

    def _fixed_prompt_error(self, conversation: BaseConversation) -> BackendErrorCode | None:
        """Admit the fixed prompt with room for the SDK to retain new history."""
        remote = isinstance(conversation, RemoteConversation)
        if remote:
            llm = self._worker_llm
            settings = _context_condenser_settings(self.profile)
            max_tokens, keep_first = settings.max_tokens, settings.keep_first
        else:
            agent = _conversation_state(conversation).agent
            llm = agent.llm
            condenser = agent.condenser
            if not isinstance(condenser, LLMSummarizingCondenser):
                return None
            max_tokens, keep_first = condenser.max_tokens, condenser.keep_first
        if llm is None:
            return BackendErrorCode.INVALID_STATE
        if self.profile.max_input_tokens is None:
            if remote and detect_provider(llm) is not None:
                # Route metadata is resolved inside the worker. The gateway cannot
                # probe that route with the worker's credential or observe its cache.
                return BackendErrorCode.MODEL_CONFIGURATION_INVALID
            if not remote:
                llm.resolve_runtime_metadata()
        limit = resolve_context_limit(llm, max_tokens)
        if limit is None:
            return BackendErrorCode.MODEL_CONFIGURATION_INVALID
        if limit == self._fixed_prompt_admitted_limit:
            return None
        error = fixed_prompt_error(
            self._read(conversation).branch,
            llm,
            keep_first=keep_first,
            configured_limit=max_tokens,
        )
        if error is not None:
            return error
        self._fixed_prompt_admitted_limit = limit
        return None

    def _read(self, conversation: BaseConversation) -> _ConversationRead:
        """Read the conversation's active branch, status and usage.

        A worker's branch is read whole once and afterwards only after the admitted leaf.
        """
        if not isinstance(conversation, RemoteConversation):
            local = _conversation_state(conversation)
            return _ConversationRead(
                tuple(local.active_branch()), local.execution_status, _usage(local)
            )
        try:
            with self._conversation_lock:
                if self._worker_branch is None:
                    workspace = conversation.workspace
                    if not isinstance(workspace, AdmittedRemoteWorkspace):
                        raise OpenHandsSdkError("Worker reads require an admitted workspace")
                    self._worker_branch = WorkerBranch(workspace, conversation.id)
                branch = self._worker_branch
            read = branch.read()
        except Exception:
            raise OpenHandsSdkError("Worker conversation state is unavailable") from None
        return _ConversationRead(read.events, read.execution_status, _usage(read))

    def _specialist_tool(self) -> Tool | None:
        if self.specialist_catalog is None:
            return None
        specialists: list[SpecialistToolRole] = [
            {
                "specialist_id": role.specialist_id,
                "label": role.label,
                "description": role.definition.description,
            }
            for role in self.specialist_catalog.available_roles
        ]
        if not specialists:
            return None
        return Tool(
            name=HeartwoodSpecialistToolSet.name,
            params={
                "specialists": specialists,
                "structured_reviews": self._structured_task_outcomes,
            },
        )

    def _register_specialized_agents(self) -> None:
        if self.specialist_catalog is not None:
            register_specialist_catalog(self.specialist_catalog)

    def _specialist_role_label(self, specialist_id: str) -> str:
        if self.specialist_catalog is None:
            return "Unavailable Specialist"
        try:
            return self.specialist_catalog.role(specialist_id).label
        except SpecialistCatalogError:
            return "Unavailable Specialist"

    def _specialist_action_is_supported(self, action: TaskAction) -> bool:
        if action.resume is not None or self.specialist_catalog is None:
            return False
        try:
            role = self.specialist_catalog.role(action.subagent_type)
        except SpecialistCatalogError:
            return False
        return role in self.specialist_catalog.available_roles

    def _reject_unsupported_specialist_actions(
        self,
        conversation: BaseConversation,
    ) -> bool:
        state = self._read(conversation)
        unmatched = ConversationState.get_unmatched_actions(state.branch)
        if not any(
            isinstance(event.action, TaskAction)
            and not self._specialist_action_is_supported(event.action)
            for event in unmatched
        ):
            return False
        conversation.reject_pending_actions(
            "Heartwood rejected a specialist request outside the available catalog."
        )
        if not isinstance(conversation, RemoteConversation):
            _conversation_state(conversation).rebuild_view()
        return True

    def _handle_sdk_event(self, event: Event) -> None:
        """Leave durable translation to the persisted OpenHands state.

        OpenHands persists each event before invoking this callback.
        Durable Heartwood translation reads conversation state at a stable
        boundary so the event and its derived state are consistent.
        """
        if not isinstance(event, StreamingDeltaEvent):
            self._progress_changed.set()
        if not isinstance(event, ObservationBaseEvent):
            return
        with self._view_repair_lock:
            if not self._view_repair_actions:
                return
        if isinstance(event, ObservationEvent | UserRejectObservation | AgentErrorEvent):
            action_id = event.action_id
            if action_id is None:
                conversation = self._conversation
                if conversation is None or isinstance(conversation, RemoteConversation):
                    return
                branch = _conversation_state(conversation).active_branch()
                action_id = bind_action_outcomes(branch).get(event.id)
        else:
            return
        should_pause = False
        with self._view_repair_lock:
            if action_id is None or action_id not in self._view_repair_actions:
                return
            self._view_repair_actions.remove(action_id)
            if not self._view_repair_actions:
                self._view_repair_boundary_reached = True
                should_pause = True
        if not should_pause:
            return
        conversation = self._conversation
        if conversation is None:
            return
        state = _conversation_state(conversation)
        if state.execution_status == ConversationExecutionStatus.RUNNING:
            with self._view_repair_lock:
                self._view_repair_paused_internally = True
            try:
                conversation.pause()
            except Exception:
                with self._view_repair_lock:
                    self._view_repair_paused_internally = False
                raise

    def _handle_token(self, chunk: LLMStreamChunk) -> None:
        if not chunk.choices:
            return
        content = chunk.choices[0].delta.content
        if isinstance(content, str) and content:
            self._token_sink(content)

    def _run_active(self) -> bool:
        thread = self._run_thread
        return thread is not None and thread.is_alive()

    def _execution_in_flight(self) -> bool:
        with self._run_lock:
            return self._execution_active

    def _start_run(
        self,
        *,
        session_id: str,
        conversation: BaseConversation,
        after_worker: Thread | None = None,
    ) -> bool:
        with self._conversation_lock, self._run_lock:
            if self._closed or self._conversation_closing or self._run_active():
                return False
            if after_worker is not None and (
                self._message_owner is not after_worker or self._steering_message_id is None
            ):
                return False
            self._run_failed = False
            self._run_cancelled.clear()
            self._execution_active = True
            thread = Thread(
                target=self._run,
                kwargs={
                    "session_id": session_id,
                    "conversation": conversation,
                },
                name=f"heartwood-openhands-{session_id}",
                daemon=True,
            )
            self._announce_running = after_worker is not None
            self._message_owner = thread
            self._steering_message_id = None
            self._run_thread = thread
            self._worker_threads.add(thread)
            thread.start()
            return True

    def _run(
        self,
        *,
        session_id: str,
        conversation: BaseConversation,
    ) -> None:
        failure: tuple[BackendEvent, ...] = ()
        published_source_event_ids: frozenset[str] = frozenset()
        try:
            published_source_event_ids = asyncio.run(
                self._run_until_stable(
                    session_id=session_id,
                    conversation=conversation,
                )
            )
        except Exception as error:
            with self._run_lock:
                self._run_failed = True
            failure = (
                _backend_error(
                    error,
                    source_event_id=self._error_source(f"worker:{uuid.uuid4()}"),
                ),
            )
        finally:
            worker = current_thread()
            with self._run_lock:
                self._execution_active = False
            reconciled = False
            try:
                final_events = (
                    *failure,
                    *self._reconcile_conversation(
                        conversation,
                        session_id=session_id,
                        known_source_event_ids=published_source_event_ids,
                    ),
                )
                reconciled = True
            except Exception as error:
                with self._run_lock:
                    self._run_failed = True
                final_events = (
                    *failure,
                    _backend_error(
                        error,
                        source_event_id=self._error_source(f"finalize:{uuid.uuid4()}"),
                    ),
                )
            final_events = self._with_run_start(final_events)
            with self._run_lock:
                self._announce_running = False
                if self._run_thread is worker:
                    self._run_thread = None
            allow_handoff = False
            try:
                self._event_sink((*final_events, BackendExecutionSettledEvent()))
                allow_handoff = reconciled and not failure
            finally:
                self._finish_publication(session_id, conversation, worker, allow_handoff)

    def _finish_publication(
        self, session_id: str, conversation: BaseConversation, worker: Thread, allow_handoff: bool
    ) -> None:
        with self._message_lock:
            try:
                if allow_handoff:
                    self._handoff_message(session_id, conversation, worker)
            except Exception as error:
                diagnostic = _backend_error(
                    error, source_event_id=self._error_source(f"handoff:{uuid.uuid4()}")
                )
                with self._run_lock:
                    if self._message_owner is worker:
                        self._run_failed = True
            else:
                self._release_worker(worker)
                return
        # The session may be handling a command that needs the message lock.
        try:
            self._event_sink((diagnostic,))
        finally:
            self._release_worker(worker)

    def _release_worker(self, worker: Thread) -> None:
        with self._run_lock:
            if self._message_owner is worker:
                self._message_owner = None
                self._steering_message_id = None
            self._worker_threads.discard(worker)

    def _with_run_start(self, events: tuple[BackendEvent, ...]) -> tuple[BackendEvent, ...]:
        # A deferred run has no command response to announce its start. Its first
        # progress or final batch delivers that transition in publication order.
        if not self._announce_running or self._run_cancelled.is_set():
            return events
        start = _running_event()
        for index, event in enumerate(events):
            if isinstance(event, BackendLifecycleEvent):
                if event.lifecycle == BackendLifecycle.RUNNING:
                    # The journal can use the start identity if it already has the snapshot.
                    running = replace(event, deferred_start_source_event_id=start.source_event_id)
                    return (*events[:index], running, *events[index + 1 :])
                break
        return (start, *events)

    def _publish_progress(self, events: tuple[BackendEvent, ...]) -> tuple[str, ...]:
        if self._run_cancelled.is_set():
            return ()
        batch = self._with_run_start(events)
        if isinstance(self._event_sink, BackendEventPublisher):
            if not self._event_sink.try_publish_progress(batch):
                return ()
        else:
            self._event_sink(batch)
        self._announce_running = False
        return tuple(event.source_event_id for event in events if event.source_event_id is not None)

    def _handoff_message(
        self, session_id: str, conversation: BaseConversation, worker: Thread
    ) -> None:
        with self._run_lock:
            if self._message_owner is not worker:
                return  # A confirmation callback already continued this run.
            pending_id = self._steering_message_id
            if pending_id is None:
                return
        state = self._read(conversation)
        waiting: Event | None
        # On its last iteration OpenHands can append the previous answer after
        # steering and leave the conversation IDLE for the newer user message.
        if state.execution_status == ConversationExecutionStatus.IDLE:
            waiting = state.last_user_message
        elif state.execution_status == ConversationExecutionStatus.PAUSED and state.branch:
            waiting = state.branch[-1]
        else:
            return
        if (
            waiting is not None
            and waiting.id == pending_id
            and self._message_run_error(conversation, state) is None
        ):
            self._start_run(session_id=session_id, conversation=conversation, after_worker=worker)

    async def _run_until_stable(
        self,
        *,
        session_id: str,
        conversation: BaseConversation,
    ) -> frozenset[str]:
        """Run OpenHands while publishing newly persisted non-token progress."""
        published_source_event_ids: set[str] = set()
        while True:
            run = self._admit_conversation_run(conversation)
            if run is None:
                self._clear_pending_action_view_repair()
                return frozenset(published_source_event_ids)
            next_remote_read = time.monotonic() + _AGENT_REMOTE_PROGRESS_FALLBACK_SECONDS
            try:
                while not run.done():
                    done, _pending = await asyncio.wait(
                        {run},
                        timeout=_AGENT_PROGRESS_POLL_SECONDS,
                    )
                    if run not in done:
                        if (
                            isinstance(conversation, RemoteConversation)
                            and not self._progress_changed.is_set()
                            and time.monotonic() < next_remote_read
                        ):
                            continue
                        # Consume before reading so concurrent persisted events remain visible.
                        self._progress_changed.clear()
                        events = self._reconcile_conversation(
                            conversation,
                            session_id=session_id,
                            known_source_event_ids=frozenset(published_source_event_ids),
                        )
                        next_remote_read = (
                            time.monotonic() + _AGENT_REMOTE_PROGRESS_FALLBACK_SECONDS
                        )
                        if events:
                            published_source_event_ids.update(
                                await asyncio.to_thread(self._publish_progress, events)
                            )
                run.result()
            except asyncio.CancelledError:
                if not self._run_cancelled.is_set():
                    raise
                self._clear_pending_action_view_repair()
                return frozenset(published_source_event_ids)
            except Exception:
                self._clear_pending_action_view_repair()
                raise
            finally:
                self._clear_agent_task(run)
            if self._run_cancelled.is_set():
                self._clear_pending_action_view_repair()
                return frozenset(published_source_event_ids)
            if self._reject_unsupported_specialist_actions(conversation):
                events = self._reconcile_conversation(
                    conversation,
                    session_id=session_id,
                    known_source_event_ids=frozenset(published_source_event_ids),
                )
                if events:
                    published_source_event_ids.update(
                        await asyncio.to_thread(self._publish_progress, events)
                    )
                return frozenset(published_source_event_ids)
            if not self._complete_pending_action_view_repair(conversation):
                return frozenset(published_source_event_ids)

    def _admit_conversation_run(
        self,
        conversation: BaseConversation,
    ) -> asyncio.Task[Any] | None:
        loop = asyncio.get_running_loop()
        with self._run_lock:
            if self._run_cancelled.is_set():
                return None
            run = loop.create_task(self._run_admitted_conversation(conversation))
            self._agent_loop = loop
            self._agent_task = run
            self._agent_started = False
            return run

    async def _run_admitted_conversation(self, conversation: BaseConversation) -> None:
        # Yield once so a pause or close that raced with task admission is observed
        # before OpenHands can start another model or tool step.
        await asyncio.sleep(0)
        with self._run_lock:
            if self._run_cancelled.is_set():
                return
            self._agent_started = True
        if isinstance(conversation, RemoteConversation):
            # The SDK stops waiting for a worker's run after one hour by default and
            # leaves it running. A turn has no time limit of its own; it ends with the
            # run, a pause, a lost worker connection or the session. The SDK's tracing
            # decorator hides the method's parameters from the type checker.
            await cast(Any, conversation).arun(timeout=math.inf)
        else:
            await conversation.arun()

    def _request_run_cancellation(self) -> bool:
        with self._run_lock:
            run_thread = self._run_thread
            can_interrupt = (
                self._execution_active and run_thread is not None and run_thread.is_alive()
            )
            if not can_interrupt and self._steering_message_id is None:
                return False
            self._steering_message_id = None
            self._run_cancelled.set()
            loop = self._agent_loop
            task = self._agent_task
            should_cancel_task = not self._agent_started
        if should_cancel_task and loop is not None and task is not None and not task.done():
            with suppress(RuntimeError):
                loop.call_soon_threadsafe(task.cancel)
        return True

    def _clear_agent_task(self, run: asyncio.Task[Any]) -> None:
        with self._run_lock:
            if self._agent_task is run:
                self._agent_task = None
                self._agent_loop = None
                self._agent_started = False

    def _prepare_pending_action_view_repair(self, conversation: BaseConversation) -> None:
        """Detect the OpenHands cold-view omission for unmatched actions."""
        if isinstance(conversation, RemoteConversation):
            self._clear_pending_action_view_repair()
            return
        state = _conversation_state(conversation)
        unmatched_actions = ConversationState.get_unmatched_actions(state.active_branch())
        view_action_ids = {
            event.id for event in state.view.events if isinstance(event, ActionEvent)
        }
        missing_actions = [
            action for action in unmatched_actions if action.id not in view_action_ids
        ]
        with self._view_repair_lock:
            self._view_repair_actions = (
                {action.id for action in unmatched_actions} if missing_actions else set()
            )
            self._view_repair_boundary_reached = False
            self._view_repair_paused_internally = False

    def _complete_pending_action_view_repair(self, conversation: BaseConversation) -> bool:
        """Rebuild a cold view after all approved tool results are persisted."""
        with self._view_repair_lock:
            if not self._view_repair_boundary_reached:
                return False
            should_continue = self._view_repair_paused_internally
        state = _conversation_state(conversation)
        state.rebuild_view()
        should_continue = (
            should_continue
            and not self._run_cancelled.is_set()
            and state.execution_status == ConversationExecutionStatus.PAUSED
        )
        self._clear_pending_action_view_repair()
        return should_continue

    def _clear_pending_action_view_repair(self) -> None:
        with self._view_repair_lock:
            self._view_repair_actions.clear()
            self._view_repair_boundary_reached = False
            self._view_repair_paused_internally = False

    def _wait_for_run_boundary(self, timeout: float) -> bool:
        deadline = time.monotonic() + timeout
        while self._run_active() and time.monotonic() < deadline:
            time.sleep(0.01)
        return not self._run_active()

    def wait_for_idle(self, timeout: float) -> bool:
        """Include final publication, not only the SDK execution thread's run slot."""
        with self._run_lock:
            if current_thread() in self._worker_threads:
                return False
        return self._wait_for_workers_exit(timeout)

    def _wait_for_workers_exit(self, timeout: float) -> bool:
        deadline = time.monotonic() + timeout
        while True:
            with self._run_lock:
                workers = tuple(
                    worker
                    for worker in self._worker_threads
                    if worker is not current_thread() and worker.is_alive()
                )
            if not workers:
                return True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            workers[0].join(timeout=remaining)

    def _error_source(self, scope: str) -> str:
        conversation_digest = hashlib.sha256(self.conversation_key.encode("utf-8")).hexdigest()[:16]
        return f"heartwood-error:{conversation_digest}:{scope}"

    def _subagent_events_for_unmatched_actions(
        self,
        *,
        session_id: str,
        status: BackendSubagentStatus,
    ) -> tuple[BackendEvent, ...]:
        conversation = self._get_conversation()
        return tuple(
            BackendSubagentEvent(
                subagent=BackendSubagent(
                    invocation_id=event.id,
                    task_id=None,
                    agent_name=event.action.subagent_type,
                    role_label=self._specialist_role_label(event.action.subagent_type),
                    status=status,
                    parent_session_id=session_id,
                    parent_action_id=event.id,
                ),
                source_event_id=f"openhands:{event.id}:subagent:{status.value}",
            )
            for event in ConversationState.get_unmatched_actions(self._read(conversation).branch)
            if isinstance(event.action, TaskAction)
        )

    def _unmatched_action_group(
        self,
        branch: Sequence[Event],
    ) -> PendingActionGroup | None:
        return pending_action_group(
            tuple(
                self._proposed_tool_call(event)
                for event in ConversationState.get_unmatched_actions(branch)
            )
        )

    def _proposed_tool_call(self, event: ActionEvent) -> ProposedToolCall:
        specialist_label = None
        specialist_capability: Literal["advisory", "project-actions"] | None = None
        if isinstance(event.action, TaskAction) and self.specialist_catalog is not None:
            try:
                role = self.specialist_catalog.role(event.action.subagent_type)
            except SpecialistCatalogError:
                pass
            else:
                specialist_label = role.label
                specialist_capability = role.capability.value
        return _tool_call(
            event,
            analyzed_risk=_analyzed_risk(self._security_analyzer, event),
            workspace=self.workspace,
            specialist_label=specialist_label,
            specialist_capability=specialist_capability,
        )

    def _interrupted_outcome_error(
        self,
        conversation: BaseConversation,
        *,
        state: _ConversationRead | None = None,
    ) -> BackendErrorCode | None:
        if self._execution_in_flight():
            return None
        state = self._read(conversation) if state is None else state
        try:
            task_plans = [
                event
                for event in state.branch
                if isinstance(event, ObservationEvent)
                and isinstance(event.observation, TaskTrackerObservation)
            ]
            if task_plans:
                actions = {
                    event.id: event for event in state.branch if isinstance(event, ActionEvent)
                }
                if any(
                    not _is_task_tracker_action(actions.get(plan.action_id)) for plan in task_plans
                ):
                    return BackendErrorCode.AGENT_OUTCOME_UNKNOWN
            unmatched_actions = ConversationState.get_unmatched_actions(state.branch)
        except ActionOutcomeIntegrityError:
            return BackendErrorCode.AGENT_OUTCOME_UNKNOWN
        if any(
            isinstance(event, AgentErrorEvent)
            and event.recovery_reason in {"server_restart", "interrupted"}
            for event in state.branch
        ):
            return BackendErrorCode.ACTION_OUTCOME_UNKNOWN
        # OpenHands dispatches unmatched actions before its next model call.
        # A pause alone supplies no durable outcome for those actions.
        if (
            unmatched_actions
            and state.execution_status != ConversationExecutionStatus.WAITING_FOR_CONFIRMATION
        ):
            return BackendErrorCode.ACTION_OUTCOME_UNKNOWN
        if state.execution_status == ConversationExecutionStatus.RUNNING:
            return BackendErrorCode.AGENT_OUTCOME_UNKNOWN
        return None

    def _action_resolution_context(
        self,
        branch: Sequence[Event],
        outcomes: Mapping[str, str],
    ) -> tuple[dict[str, ActionEvent], dict[str, PendingActionGroup]]:
        actions_by_id: dict[str, ActionEvent] = {}
        pending_actions: list[ActionEvent] = []
        groups: dict[str, PendingActionGroup] = {}
        settled: set[str] = set()
        for event in branch:
            if (
                isinstance(event, ActionEvent)
                and event.action is not None
                and event.tool_name != _OPENHANDS_FINISH_TOOL_NAME
            ):
                actions_by_id[event.id] = event
                pending_actions.append(event)
                continue
            action_id = outcomes.get(event.id)
            if action_id is None or action_id in settled:
                continue
            settled.add(action_id)
            action = actions_by_id.get(action_id)
            if action is None:
                continue
            if action.id not in groups:
                group = pending_action_group(
                    tuple(self._proposed_tool_call(pending) for pending in pending_actions)
                )
                if group is not None:
                    groups.update(dict.fromkeys((pending.id for pending in pending_actions), group))
            pending_actions = [pending for pending in pending_actions if pending.id != action.id]
        for action in pending_actions:
            if action.id in groups:
                continue
            group = pending_action_group((self._proposed_tool_call(action),))
            if group is not None:
                groups[action.id] = group
        return actions_by_id, groups

    def _confirmation_resolution_events(
        self,
        group: PendingActionGroup,
        *,
        approved: bool,
    ) -> tuple[BackendEvent, ...]:
        return tuple(
            BackendConfirmationResolutionEvent(
                tool_call=action,
                action_group_id=group.group_id,
                approved=approved,
                source_event_id=f"openhands:{action.tool_call_id}:confirmation-resolution",
            )
            for action in group.actions
        )

    def _translate_event(
        self,
        event: Event,
        *,
        session_id: str,
        actions_by_id: Mapping[str, ActionEvent] | None = None,
        action_groups: Mapping[str, PendingActionGroup] | None = None,
        failed_action: ActionEvent | None = None,
    ) -> tuple[BackendEvent, ...]:
        actions_by_id = {} if actions_by_id is None else actions_by_id
        action_groups = {} if action_groups is None else action_groups
        source = f"openhands:{event.id}"
        if isinstance(event, MessageEvent):
            if event.source != "agent":
                return ()
            message = _message_text(event)
            return (
                (
                    BackendAgentMessageEvent(
                        message=message,
                        source_event_id=f"{source}:message",
                    ),
                )
                if message
                else ()
            )
        if isinstance(event, ActionEvent):
            if event.action is None:
                return ()
            if event.tool_name == _OPENHANDS_FINISH_TOOL_NAME:
                message = _finish_message(event)
                outcome = _finish_outcome(event) if self._structured_task_outcomes else None
                if not message and outcome is not None:
                    message = outcome.summary
                return (
                    (
                        BackendAgentMessageEvent(
                            message=message,
                            outcome_status=outcome.status if outcome is not None else None,
                            source_event_id=f"{source}:message",
                        ),
                    )
                    if message
                    else ()
                )
            tool_call = self._proposed_tool_call(event)
            # Reconciliation deduplicates identical deliveries. A conflicting payload
            # under the same action ID must reach the journal's integrity check.
            binding = json.dumps(
                [tool_call.tool_name, tool_call.arguments],
                sort_keys=True,
                separators=(",", ":"),
            )
            proposal_digest = hashlib.sha256(binding.encode("utf-8")).hexdigest()
            translated: list[BackendEvent] = [
                BackendToolCallEvent(
                    tool_call=tool_call,
                    source_event_id=f"{source}:proposal:{proposal_digest}",
                )
            ]
            if isinstance(event.action, TaskAction):
                translated.append(
                    BackendSubagentEvent(
                        subagent=BackendSubagent(
                            invocation_id=event.id,
                            task_id=None,
                            agent_name=event.action.subagent_type,
                            role_label=self._specialist_role_label(event.action.subagent_type),
                            status=BackendSubagentStatus.PROPOSED,
                            parent_session_id=session_id,
                            parent_action_id=event.id,
                        ),
                        source_event_id=f"{source}:subagent",
                    )
                )
            return tuple(translated)
        if isinstance(event, ObservationEvent):
            action = actions_by_id.get(event.action_id)
            if isinstance(
                event.observation, TaskTrackerObservation
            ) and not _is_task_tracker_action(action):
                raise ActionOutcomeIntegrityError(
                    "Task plan observation does not belong to a task tracker action"
                )
            if event.tool_name == _OPENHANDS_FINISH_TOOL_NAME:
                return ()
            action_group = None if action is None else action_groups.get(action.id)
            observation_events: list[BackendEvent] = []
            if (
                action is not None
                and action_group is not None
                and not _runs_without_confirmation(action, action_group)
            ):
                observation_events.extend(
                    self._confirmation_resolution_events(
                        action_group,
                        approved=True,
                    )
                )
            observation_events.append(
                _tool_observation(
                    event,
                    source_event_id=f"{source}:observation",
                )
            )
            if isinstance(event.observation, TaskTrackerObservation):
                observation_events.append(
                    BackendTaskPlanEvent(
                        originating_action_id=event.action_id,
                        tasks=tuple(
                            BackendTask(
                                title=task.title,
                                status=_task_status(task.status),
                            )
                            for task in event.observation.task_list
                        ),
                        source_event_id=f"{source}:task-plan",
                    )
                )
            if isinstance(event.observation, TaskObservation):
                observation_events.append(
                    BackendSubagentEvent(
                        subagent=BackendSubagent(
                            invocation_id=event.action_id,
                            task_id=event.observation.task_id,
                            agent_name=event.observation.subagent,
                            role_label=self._specialist_role_label(event.observation.subagent),
                            status=(
                                BackendSubagentStatus.ERROR
                                if event.observation.is_error
                                else BackendSubagentStatus.COMPLETED
                            ),
                            parent_session_id=session_id,
                            parent_action_id=event.action_id,
                            native_execution=(
                                event.observation.native_execution
                                if isinstance(event.observation, HeartwoodSpecialistObservation)
                                else None
                            ),
                            review_proposals=(
                                event.observation.review_proposals
                                if isinstance(event.observation, HeartwoodSpecialistObservation)
                                and not event.observation.is_error
                                else None
                            ),
                        ),
                        source_event_id=f"{source}:subagent",
                    )
                )
            return tuple(observation_events)
        if isinstance(event, UserRejectObservation):
            action = actions_by_id.get(event.action_id)
            action_group = None if action is None else action_groups.get(action.id)
            if action is None or action_group is None:
                return ()
            return self._confirmation_resolution_events(
                action_group,
                approved=False,
            )
        if isinstance(event, AgentErrorEvent):
            if event.recovery_reason in {"server_restart", "interrupted"}:
                if failed_action is None:
                    return ()
                return (_interrupted_action_error(failed_action.id),)
            error = BackendErrorEvent(
                error_code=_classified_error_code(
                    event.classification,
                    fallback=BackendErrorCode.ACTION_FAILED,
                ),
                source_event_id=f"{source}:error",
            )
            if failed_action is None:
                return (error,)
            tool_name = event.tool_name or "unknown-tool"
            result, result_truncated = _bounded_tool_result(event.error)
            return (
                BackendToolExecutionEvent(
                    tool_execution=ToolExecution(
                        tool_call_id=failed_action.id,
                        action_id=failed_action.id,
                        tool_name=tool_name,
                        exit_code=1,
                        summary=f"{tool_name} failed",
                        result=result,
                        result_truncated=result_truncated,
                    ),
                    source_event_id=f"{source}:execution",
                ),
                error,
            )
        if isinstance(event, ConversationErrorEvent):
            error_code = {
                "ActionOutcomeIntegrityError": BackendErrorCode.AGENT_OUTCOME_UNKNOWN,
                "ContextTokenCountError": BackendErrorCode.INVALID_STATE,
                "MissingContextLimitError": BackendErrorCode.MODEL_CONFIGURATION_INVALID,
                "RetainedContextBudgetError": BackendErrorCode.MODEL_INPUT_WINDOW_TOO_SMALL,
            }.get(event.code)
            return (
                BackendErrorEvent(
                    error_code=error_code
                    or _classified_error_code(
                        event.classification,
                        fallback=BackendErrorCode.UNKNOWN,
                    ),
                    source_event_id=f"{source}:error",
                ),
            )
        return ()

    def _state_events(
        self,
        conversation: BaseConversation | None = None,
        *,
        state: _ConversationRead | None = None,
        has_action_error: bool = False,
    ) -> tuple[BackendEvent, ...]:
        if conversation is None:
            conversation = self._get_conversation()
        with self._run_lock:
            run_failed = self._run_failed
            execution_active = self._execution_active
            run_cancelled = self._run_cancelled.is_set()
        state = self._read(conversation) if state is None else state
        branch = state.branch
        anchor = branch[-1].id if branch else str(conversation.id)
        unmatched_actions = ConversationState.get_unmatched_actions(branch)
        lifecycle = _backend_lifecycle(state.execution_status)
        has_typed_conversation_error = any(
            isinstance(event, ConversationErrorEvent) for event in branch
        )
        if (
            execution_active
            and not run_cancelled
            and (
                state.execution_status
                in {
                    ConversationExecutionStatus.IDLE,
                    ConversationExecutionStatus.PAUSED,
                    ConversationExecutionStatus.WAITING_FOR_CONFIRMATION,
                }
                or (
                    state.execution_status in _OPENHANDS_ERROR_STATUSES
                    and not has_typed_conversation_error
                )
            )
        ):
            lifecycle = BackendLifecycle.RUNNING
        outcome_error = self._interrupted_outcome_error(conversation, state=state)
        if run_failed or outcome_error is not None:
            lifecycle = BackendLifecycle.ERROR
        events: list[BackendEvent] = [
            BackendLifecycleEvent(
                lifecycle=lifecycle,
                source_event_id=(f"openhands-state:{anchor}:{lifecycle.value}:lifecycle"),
            )
        ]
        if (
            outcome_error == BackendErrorCode.ACTION_OUTCOME_UNKNOWN
            and state.execution_status != ConversationExecutionStatus.WAITING_FOR_CONFIRMATION
        ):
            for action in unmatched_actions:
                if action.tool_name == _OPENHANDS_FINISH_TOOL_NAME:
                    continue
                events.append(_interrupted_action_error(action.id))
                has_action_error = True
        if outcome_error is not None and not (
            outcome_error == BackendErrorCode.ACTION_OUTCOME_UNKNOWN and has_action_error
        ):
            events.append(
                BackendErrorEvent(
                    error_code=outcome_error,
                    source_event_id=(
                        f"openhands-state:{anchor}:{outcome_error.value.lower()}:outcome-unknown"
                    ),
                )
            )
        if (
            state.execution_status in _OPENHANDS_ERROR_STATUSES
            and not execution_active
            and not run_failed
            and not has_typed_conversation_error
        ):
            events.append(
                BackendErrorEvent(
                    error_code=BackendErrorCode.CONVERSATION_STOPPED,
                    source_event_id=(f"openhands-state:{anchor}:conversation-stopped"),
                )
            )
        # OpenHands can expose WAITING while the action batch is still being appended.
        # Publish its complete approval identity only after the native run settles.
        if (
            state.execution_status == ConversationExecutionStatus.WAITING_FOR_CONFIRMATION
            and not execution_active
        ):
            unmatched_group = pending_action_group(
                tuple(self._proposed_tool_call(action) for action in unmatched_actions)
            )
            if unmatched_group is None:  # pragma: no cover - SDK state contract
                raise OpenHandsSdkError(
                    "OpenHands is waiting for confirmation without unmatched actions"
                )
            events.extend(
                BackendConfirmationRequestEvent(
                    tool_call=self._proposed_tool_call(action),
                    action_group_id=unmatched_group.group_id,
                    source_event_id=f"openhands:{action.id}:confirmation",
                )
                for action in unmatched_actions
            )
        if not execution_active:
            for usage in state.usage:
                events.append(
                    BackendUsageEvent(
                        usage=usage,
                        source_event_id=_usage_source_event_id(anchor, usage),
                    )
                )
        return tuple(events)


def _running_event() -> BackendLifecycleEvent:
    return BackendLifecycleEvent(
        lifecycle=BackendLifecycle.RUNNING, source_event_id=f"heartwood-run:{uuid.uuid4()}"
    )


def _message_text(event: MessageEvent) -> str:
    return "\n".join(part for part in content_to_str(event.llm_message.content) if part)


def _finish_message(event: ActionEvent) -> str:
    if event.action is None:
        return ""
    message = event.action.model_dump(mode="json").get("message")
    return message if isinstance(message, str) else ""


def _finish_outcome(event: ActionEvent) -> TaskOutcome | None:
    """Read the public structured finish contract, including restored SDK events."""
    parser = FinishTool.create()[0].set_response_schema(TaskOutcome)
    outcome = parser.parse_last_response([event])
    return outcome if isinstance(outcome, TaskOutcome) else None


def _tool_call(
    event: ActionEvent,
    *,
    analyzed_risk: str | None = None,
    workspace: Path | None = None,
    specialist_label: str | None = None,
    specialist_capability: Literal["advisory", "project-actions"] | None = None,
) -> ProposedToolCall:
    tool_name = event.tool_name or "unknown-tool"
    risk = analyzed_risk if analyzed_risk in {"low", "medium", "high"} else "unknown"
    project_path = _project_path(event, workspace=workspace)
    arguments = _tool_arguments(event)
    return ProposedToolCall(
        tool_call_id=event.id,
        tool_name=tool_name,
        risk=cast(Any, risk),
        summary=_tool_summary(event, tool_name=tool_name),
        arguments=arguments,
        action_id=event.id,
        kind=_tool_kind(event),
        review_class=_review_class(event, arguments=arguments, project_path=project_path),
        affected_paths=_affected_paths(event, project_path=project_path),
        project_path=project_path,
        specialist_label=specialist_label,
        specialist_capability=specialist_capability,
    )


def _is_task_tracker_action(event: ActionEvent | None) -> bool:
    return (
        event is not None
        and isinstance(event.action, TaskTrackerAction)
        and event.tool_name == event.tool_call.name == TaskTrackerTool.name
    )


def _review_class(
    event: ActionEvent,
    *,
    arguments: Mapping[str, JsonValue],
    project_path: str | None,
) -> ReviewClass:
    """Classify what the typed action can affect, independently of any model-written text.

    A file view counts as a project read only when the gateway resolved its path, through
    symbolic links, to a public entry inside the project, and the reviewed arguments name
    the same operation. Terminal commands are never classified by their text.
    """
    action = event.action
    if _is_task_tracker_action(event):
        return "plan"
    if (
        event.tool_name == event.tool_call.name == PRESENT_VIEW_TOOL
        and type(action).__name__ == f"ClientAction_{PRESENT_VIEW_TOOL}"
    ):
        return "view"
    if isinstance(action, FileEditorAction):
        if (
            action.command == "view"
            and project_path is not None
            and arguments.get("command") == "view"
            and arguments.get("path") == action.path
        ):
            return "read"
        return "workspace"
    if isinstance(action, TerminalAction):
        return "workspace"
    return "other"


def _runs_without_confirmation(action: ActionEvent, group: PendingActionGroup) -> bool:
    """Match the one action OpenHands never pauses for: a lone note with no effect."""
    return len(group.actions) == 1 and isinstance(action.action, ThinkAction)


def _tool_summary(event: ActionEvent, *, tool_name: str) -> str:
    action = event.action
    if isinstance(action, TaskAction) and action.description is not None:
        description = action.description.strip()
        if description:
            return description
    return event.summary or f"run {tool_name}"


def _tool_arguments(event: ActionEvent) -> dict[str, JsonValue]:
    """Return the exact structured action arguments supplied by OpenHands."""
    raw: object = event.tool_call.arguments
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except json.JSONDecodeError:
            return {"raw": str(raw)}
    if isinstance(raw, Mapping):
        return _json_mapping(raw)
    if event.action is not None:
        return _json_mapping(event.action.model_dump(mode="json"))
    return {}


def _tool_kind(
    event: ActionEvent,
) -> Literal["terminal", "file-editor", "task", "other"]:
    action = event.action
    if isinstance(action, TerminalAction):
        return "terminal"
    if isinstance(action, FileEditorAction):
        return "file-editor"
    if isinstance(action, TaskAction):
        return "task"
    return "other"


def _affected_paths(event: ActionEvent, *, project_path: str | None) -> tuple[str, ...]:
    """Return only paths proven to be modified by a typed file-editor action."""
    action = event.action
    if not isinstance(action, FileEditorAction) or action.command == "view":
        return ()
    if project_path is None:
        return ()
    return (project_path,)


def _project_path(event: ActionEvent, *, workspace: Path | None) -> str | None:
    """Return a project-relative path referenced by a typed file-editor action."""
    action = event.action
    if workspace is None or not isinstance(action, FileEditorAction):
        return None
    root = workspace.expanduser().resolve()
    path = Path(action.path).expanduser()
    resolved = (path if path.is_absolute() else root / path).resolve()
    try:
        relative = resolved.relative_to(root)
    except ValueError:
        return None
    try:
        validated = project_relative_path(relative.as_posix(), allow_root=False)
    except ProjectPathError:
        return None
    return validated.as_posix()


def _json_mapping(value: object) -> dict[str, JsonValue]:
    normalized = json.loads(json.dumps(value, default=str))
    return cast(dict[str, JsonValue], normalized) if isinstance(normalized, dict) else {}


def _conversation_state(conversation: BaseConversation) -> ConversationState:
    if isinstance(conversation, RemoteConversation):
        raise OpenHandsSdkError("Remote execution state is owned by the worker")
    return cast(ConversationState, conversation.state)


def _interrupted_action_error(action_id: str) -> BackendErrorEvent:
    return BackendErrorEvent(
        error_code=BackendErrorCode.ACTION_OUTCOME_UNKNOWN,
        action_id=action_id,
        source_event_id=f"openhands-state:{action_id}:interrupted-action",
    )


def _analyzed_risk(
    analyzer: SecurityAnalyzerBase | None,
    event: ActionEvent,
) -> str | None:
    if analyzer is None:
        return None
    try:
        raw_risk = analyzer.security_risk(event)
    except Exception:
        return "high"
    return raw_risk.value.lower()


def _tool_observation(
    event: ObservationEvent,
    *,
    source_event_id: str,
) -> BackendEvent:
    observation = event.observation
    exit_code = _observation_exit_code(observation)
    is_error = observation.is_error
    resolved_exit_code = exit_code if isinstance(exit_code, int) else (1 if is_error else 0)
    failed = is_error or resolved_exit_code != 0
    tool_name = event.tool_name or "unknown-tool"
    result: str | None
    result_truncated: bool
    if isinstance(observation, TaskObservation) and failed:
        result = "The specialist could not complete the delegated task."
        result_truncated = False
    else:
        result, result_truncated = _bounded_tool_result(observation.text)
    return BackendToolExecutionEvent(
        tool_execution=ToolExecution(
            tool_call_id=event.action_id,
            action_id=event.action_id,
            tool_name=tool_name,
            exit_code=resolved_exit_code,
            summary=f"{tool_name} {'failed' if failed else 'completed'}",
            result=result,
            result_truncated=result_truncated,
            working_directory=(
                observation.metadata.working_dir
                if isinstance(observation, TerminalObservation)
                else None
            ),
        ),
        source_event_id=source_event_id,
    )


def _bounded_tool_result(value: str) -> tuple[str | None, bool]:
    if not value:
        return None, False
    lines = value.splitlines(keepends=True)
    if len(lines) <= _MAX_TOOL_RESULT_LINES and len(value) <= _MAX_TOOL_RESULT_CHARS:
        return value, False

    marker = "\n... Heartwood output truncated ...\n"
    payload_characters = _MAX_TOOL_RESULT_CHARS - len(marker)
    payload_lines = _MAX_TOOL_RESULT_LINES - len(marker.splitlines())
    head_lines = payload_lines // 2
    tail_lines = payload_lines - head_lines
    head = "".join(lines[:head_lines])
    tail = "".join(lines[-tail_lines:])
    head_characters = payload_characters // 2
    tail_characters = payload_characters - head_characters
    return f"{head[:head_characters]}{marker}{tail[-tail_characters:]}", True


def _observation_exit_code(observation: Observation) -> int | None:
    payload = observation.model_dump(mode="json")
    direct = payload.get("exit_code")
    if isinstance(direct, int) and not isinstance(direct, bool):
        return direct
    metadata = payload.get("metadata")
    if isinstance(metadata, Mapping):
        nested = metadata.get("exit_code")
        if isinstance(nested, int) and not isinstance(nested, bool):
            return nested
    return None


def _backend_lifecycle(status: ConversationExecutionStatus) -> BackendLifecycle:
    return {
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
    }.get(status, BackendLifecycle.ERROR)


def _task_status(status: str) -> BackendTaskStatus:
    return {
        "todo": BackendTaskStatus.TODO,
        "in_progress": BackendTaskStatus.IN_PROGRESS,
        "done": BackendTaskStatus.DONE,
    }.get(status, BackendTaskStatus.TODO)


def _usage(state: _UsageSource) -> tuple[BackendUsage, ...]:
    # A child can register its final metrics during projection. Freeze the native
    # values once so totals and per-purpose rows describe the same observation.
    stats = ConversationStats(
        usage_to_metrics={
            usage_id: metrics.model_copy(deep=True)
            for usage_id, metrics in state.stats.usage_to_metrics.copy().items()
        }
    )
    by_purpose = tuple(
        _usage_snapshot(usage_id, metrics)
        for usage_id, metrics in sorted(stats.usage_to_metrics.items())
    )
    if not by_purpose:
        return ()
    combined = _usage_snapshot("total", stats.get_combined_metrics())
    return (combined, *by_purpose)


def _usage_snapshot(usage_id: str, metrics: Metrics) -> BackendUsage:
    snapshot = metrics.get_snapshot()
    tokens = snapshot.accumulated_token_usage
    return BackendUsage(
        usage_id=usage_id,
        model_name=snapshot.model_name,
        call_count=len(metrics.token_usages),
        prompt_tokens=tokens.prompt_tokens if tokens is not None else 0,
        completion_tokens=tokens.completion_tokens if tokens is not None else 0,
        cache_read_tokens=tokens.cache_read_tokens if tokens is not None else 0,
        cache_write_tokens=tokens.cache_write_tokens if tokens is not None else 0,
        reasoning_tokens=tokens.reasoning_tokens if tokens is not None else 0,
        context_window=(tokens.context_window or None) if tokens is not None else None,
        accumulated_cost=snapshot.accumulated_cost,
    )


def _usage_source_event_id(anchor: str, usage: BackendUsage) -> str:
    payload = {
        "accumulated_cost": usage.accumulated_cost,
        "cache_read_tokens": usage.cache_read_tokens,
        "cache_write_tokens": usage.cache_write_tokens,
        "call_count": usage.call_count,
        "completion_tokens": usage.completion_tokens,
        "context_window": usage.context_window,
        "model_name": usage.model_name,
        "prompt_tokens": usage.prompt_tokens,
        "reasoning_tokens": usage.reasoning_tokens,
        "usage_id": usage.usage_id,
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]
    return f"openhands-state:{anchor}:usage:{usage.usage_id}:{digest}"


def _llm_resilience_options(profile: ModelProfile) -> dict[str, int | float]:
    """Bound total model attempts through the SDK's sole retry owner."""
    return {
        "num_retries": (
            _AGENT_LLM_LOCAL_MAX_ATTEMPTS if profile.is_local else _AGENT_LLM_MAX_ATTEMPTS
        ),
        "retry_max_wait": _AGENT_LLM_RETRY_MAX_WAIT_SECONDS,
        "retry_min_wait": _AGENT_LLM_RETRY_MIN_WAIT_SECONDS,
        "retry_multiplier": _AGENT_LLM_RETRY_MULTIPLIER,
        "timeout": (
            _AGENT_LLM_LOCAL_TIMEOUT_SECONDS if profile.is_local else _AGENT_LLM_TIMEOUT_SECONDS
        ),
    }


def _llm_options(
    profile: ModelProfile,
    *,
    api_key: str | None,
    extra_body: Mapping[str, object],
    native_tool_calling: bool | None = None,
    api_mode: Literal["chat", "responses"] | None = None,
    managed_inference: bool = False,
) -> dict[str, Any]:
    """Build the complete OpenHands LLM configuration for one model profile."""
    options: dict[str, Any] = {
        "model": profile.model,
        "usage_id": "agent",
        "api_key": (
            "local-model"
            if profile.credential_kind == "none" and not managed_inference
            else api_key
        ),
        "base_url": profile.base_url,
        "api_version": profile.api_version,
        "aws_region_name": profile.aws_region_name,
        "aws_profile_name": profile.aws_profile_name,
        "max_input_tokens": profile.max_input_tokens,
        "max_output_tokens": profile.max_output_tokens,
        "max_message_chars": _llm_max_message_chars(profile),
        "log_completions": False,
        "stream": True,
        "litellm_extra_body": dict(extra_body) or None,
        "native_tool_calling": native_tool_calling,
        "api_mode": api_mode,
        **_llm_resilience_options(profile),
    }
    if profile.reasoning_effort is not None:
        # A selected level never asks a Responses route for encrypted reasoning content,
        # which some compatible services reject.
        options.update(reasoning_effort=profile.reasoning_effort, enable_encrypted_reasoning=False)
        if not _openhands_recognizes_reasoning_effort(profile):
            # The route declares the level for an alias OpenHands does not recognize, so
            # OpenHands is told it is supported instead of dropping it. A model it does
            # recognize keeps its own handling: the declaration would also make LiteLLM
            # forward a raw `reasoning_effort` next to Anthropic's `output_config.effort`.
            options["capability_overrides"] = {"supports_reasoning_effort": True}
    if managed_inference:
        require_managed_base_url(profile.base_url)
        options["api_mode"] = "chat"
    if profile.is_local:
        options.update(input_cost_per_token=0.0, output_cost_per_token=0.0)
    result = {key: value for key, value in options.items() if value is not None}
    if profile.reasoning_effort is not None:
        # OpenHands' manual-thinking path otherwise sends its fixed thinking budget, capped
        # at the output limit, for every level; without it LiteLLM maps the level instead.
        result["extended_thinking_budget"] = None
    return result


def _openhands_recognizes_reasoning_effort(profile: ModelProfile) -> bool:
    """Return whether OpenHands itself reports reasoning-effort support for the model."""
    try:
        known, default = openhands_default_reasoning_effort(profile.model, profile.base_url)
    except OpenHandsModelError:
        return False
    return known and default is not None


def _llm_max_message_chars(profile: ModelProfile) -> int:
    """Keep individual local events useful at the configured input capacity."""
    if profile.max_input_tokens is None:
        return _AGENT_LLM_DEFAULT_MAX_MESSAGE_CHARS
    return max(
        _AGENT_LLM_DEFAULT_MAX_MESSAGE_CHARS,
        profile.max_input_tokens * _AGENT_LLM_ESTIMATED_CHARS_PER_TOKEN,
    )


def _context_condenser_settings(
    profile: ModelProfile,
) -> LLMSummarizingCondenserSettings:
    """Build OpenHands' supported rolling-summary settings."""
    return LLMSummarizingCondenserSettings(
        max_tokens=profile.max_input_tokens,
        max_size=_AGENT_CONDENSER_MAX_EVENTS,
        keep_first=_AGENT_CONDENSER_KEEP_FIRST,
        retained_tail_reserve=AGENT_TURN_TOKEN_RESERVE,
    )


def _agent_settings(
    *,
    llm: LLM,
    tools: list[Tool],
    context: AgentContext,
    condenser: LLMSummarizingCondenserSettings,
) -> OpenHandsAgentSettings:
    """Return Heartwood's explicit OpenHands agent runtime contract."""
    return OpenHandsAgentSettings(
        llm=llm,
        tools=tools,
        agent_context=context,
        condenser=condenser,
        enable_classify_and_switch_llm_tool=False,
        tool_concurrency_limit=1,
        mcp_config={},
        verification=VerificationSettings(
            critic_enabled=False,
            enable_iterative_refinement=False,
        ),
    )


def _conversation_runtime_options() -> _ConversationRuntimeOptions:
    """Return bounded conversation options that must not drift with SDK defaults."""
    return {
        "max_iteration_per_run": _AGENT_MAX_ITERATIONS_PER_RUN,
        "stuck_detection": True,
    }


def _agent_context(
    skills: list[Skill],
) -> AgentContext:
    """Build the context from explicitly verified Skills only."""
    return AgentContext(
        skills=skills,
        load_user_skills=False,
        load_public_skills=False,
        load_project_skills=False,
        load_memory=False,
        system_message_suffix=(
            "Operate only inside the configured project directory. Do not inspect or modify "
            "reserved .heartwood state. Skills are context resources, not tools named after "
            "their identifiers. Activate Skills only with invoke_skill and their exact names. "
            "Resolve Skill-relative paths such as scripts/run.py from the "
            "location returned by invoke_skill. Only read or execute Skill files there. Never "
            "modify that location or inspect neighboring .heartwood content. Follow Heartwood "
            "data-use, egress, and aggregate-export controls. Exit code zero means success even "
            "with no text. Never install a dependency solely because a successful tool returned "
            "no text."
        ),
    )


def _terminal_tool_params(
    profile: ModelProfile,
    credential_environment_names: Sequence[str] = (),
    *,
    env: Mapping[str, str] | None = None,
    remote_worker: bool = False,
) -> dict[str, object]:
    """Select local terminal settings without projecting host values into workers."""
    excluded = {CAPABILITY_ENVIRONMENT, *credential_environment_names}
    if profile.credential_kind == "environment" and profile.api_key_env is not None:
        excluded.add(profile.api_key_env)
    if remote_worker:
        # Native launch already replaces the full worker environment, including
        # its own executable paths and supervisor CA trust configuration.
        return {"env": dict.fromkeys(sorted(excluded), "")}
    return {
        "inherit_environment": False,
        "env": terminal_environment(os.environ if env is None else env, excluded=tuple(excluded)),
    }


def _security_configuration() -> tuple[SecurityAnalyzerBase, AlwaysConfirm]:
    """Build the deterministic OpenHands analyzers and the always-pausing policy.

    The agent loop pauses before every action set in every review mode; the session
    service alone decides which sets continue without the researcher. The analyzers
    read only the typed action, never the model's own risk rating, and their result
    can send an action to the researcher but never allow one.
    """
    analyzer = EnsembleSecurityAnalyzer(
        analyzers=[PolicyRailSecurityAnalyzer(), PatternSecurityAnalyzer()],
        propagate_unknown=True,
    )
    return analyzer, AlwaysConfirm()


def _configure_upstream_defaults(env: Mapping[str, str] | None) -> None:
    configured = {} if env is None else env
    for name, default in (
        ("LITELLM_LOCAL_MODEL_COST_MAP", "True"),
        ("LOG_LEVEL", "ERROR"),
        ("OPENHANDS_SUPPRESS_BANNER", "1"),
    ):
        os.environ.setdefault(name, configured.get(name, default))
