# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""Small execution facade shared by deterministic and OpenHands backends."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any, Literal, Protocol, cast

from heartwood.core_adapter._state import _write_private_json_atomic
from heartwood.schemas import JsonValue
from heartwood.schemas.execution import NativeTaskExecution
from heartwood.schemas.review import ReviewProposals
from heartwood.schemas.workflows import WorkflowOutcomeStatus

type ReviewClass = Literal["read", "plan", "workspace", "view", "other"]
"""What a typed action can affect, as established by the gateway and never by the model.

``read`` views a file the gateway resolved inside the project, ``plan`` updates the
task tracker, ``workspace`` runs a command or changes a file in the session workspace,
``view`` presents a view through the fixed ``present_view`` tool, and ``other`` is
everything the gateway cannot classify.
"""


class BackendEventKind(StrEnum):
    """Kinds of event emitted by an execution backend."""

    AGENT_MESSAGE = "agent_message"
    TOOL_CALL_PROPOSED = "tool_call_proposed"
    CONFIRMATION_REQUESTED = "confirmation_requested"
    CONFIRMATION_RESOLVED = "confirmation_resolved"
    TOOL_EXECUTION = "tool_execution"
    LIFECYCLE = "lifecycle"
    EXECUTION_SETTLED = "execution_settled"
    TASK_PLAN = "task_plan"
    USAGE = "usage"
    SUBAGENT = "subagent"
    ERROR = "error"


class BackendErrorCode(StrEnum):
    """Stable content-safe errors emitted by an execution backend."""

    RUNTIME_UNAVAILABLE = "HW-AGENT-001"
    ACTION_FAILED = "HW-AGENT-002"
    CONVERSATION_STOPPED = "HW-AGENT-003"
    WORKER_STOPPED = "HW-AGENT-004"
    INVALID_STATE = "HW-AGENT-005"
    ACTION_OUTCOME_UNKNOWN = "HW-AGENT-006"
    AGENT_OUTCOME_UNKNOWN = "HW-AGENT-007"
    PROVIDER_AUTHENTICATION_FAILED = "HW-AGENT-008"
    PROVIDER_QUOTA_EXHAUSTED = "HW-AGENT-009"
    PROVIDER_RATE_LIMITED = "HW-AGENT-010"
    MODEL_CONFIGURATION_INVALID = "HW-AGENT-011"
    PROVIDER_UNAVAILABLE = "HW-AGENT-012"
    SESSION_RUNTIME_INCOMPATIBLE = "HW-AGENT-013"
    MODEL_INPUT_WINDOW_TOO_SMALL = "HW-AGENT-014"
    UNKNOWN = "HW-AGENT-999"
    WORKER_GATEWAY_INCAPABLE = "HW-WORKER-001"


_FATAL_BACKEND_ERROR_CODES = frozenset(
    {
        BackendErrorCode.ACTION_OUTCOME_UNKNOWN.value,
        BackendErrorCode.AGENT_OUTCOME_UNKNOWN.value,
        BackendErrorCode.SESSION_RUNTIME_INCOMPATIBLE.value,
        BackendErrorCode.MODEL_INPUT_WINDOW_TOO_SMALL.value,
    }
)


def backend_error_is_fatal(code: object) -> bool:
    """Return whether a backend error makes further session work unsafe."""
    return code in _FATAL_BACKEND_ERROR_CODES


def backend_error_message(code: BackendErrorCode) -> str:
    """Return the public message associated with a stable backend error."""
    return {
        BackendErrorCode.RUNTIME_UNAVAILABLE: "Agent runtime is unavailable",
        BackendErrorCode.ACTION_FAILED: "An agent action failed",
        BackendErrorCode.CONVERSATION_STOPPED: "The agent conversation stopped",
        BackendErrorCode.WORKER_STOPPED: "The agent worker stopped",
        BackendErrorCode.INVALID_STATE: (
            "The agent cannot perform that operation in its current state"
        ),
        BackendErrorCode.ACTION_OUTCOME_UNKNOWN: (
            "A previously approved action has an unknown outcome; verify the project "
            "and continue in a new session"
        ),
        BackendErrorCode.AGENT_OUTCOME_UNKNOWN: (
            "A previously started agent turn has an unknown outcome; inspect the session "
            "and continue in a new session"
        ),
        BackendErrorCode.PROVIDER_AUTHENTICATION_FAILED: (
            "The model provider rejected the configured credential"
        ),
        BackendErrorCode.PROVIDER_QUOTA_EXHAUSTED: (
            "The model provider reported an exhausted quota or budget"
        ),
        BackendErrorCode.PROVIDER_RATE_LIMITED: ("The model provider temporarily limited requests"),
        BackendErrorCode.MODEL_CONFIGURATION_INVALID: (
            "The selected model connection is not configured correctly"
        ),
        BackendErrorCode.PROVIDER_UNAVAILABLE: ("The model provider is temporarily unavailable"),
        BackendErrorCode.SESSION_RUNTIME_INCOMPATIBLE: (
            "This session was saved by a different agent runtime; keep its history "
            "and start a new session, or reopen it with the original Heartwood version"
        ),
        BackendErrorCode.MODEL_INPUT_WINDOW_TOO_SMALL: (
            "The model's input window is too small for this session's tools; select a "
            "model with a larger input window or enable fewer research services, and "
            "continue in a new session"
        ),
        BackendErrorCode.UNKNOWN: "The agent runtime reported an error",
        BackendErrorCode.WORKER_GATEWAY_INCAPABLE: (
            "The sandbox gateway lacks a required deletion capability"
        ),
    }[code]


class BackendLifecycle(StrEnum):
    """Normalized OpenHands conversation lifecycle."""

    IDLE = "idle"
    RUNNING = "running"
    PAUSED = "paused"
    WAITING_FOR_CONFIRMATION = "waiting-for-confirmation"
    FINISHED = "finished"
    ERROR = "error"


class BackendTaskStatus(StrEnum):
    """Normalized OpenHands task status."""

    TODO = "todo"
    IN_PROGRESS = "in-progress"
    DONE = "done"


class BackendSubagentStatus(StrEnum):
    """Normalized sequential subagent lifecycle."""

    PROPOSED = "proposed"
    RUNNING = "running"
    COMPLETED = "completed"
    ERROR = "error"


@dataclass(frozen=True, slots=True)
class ToolExecution:
    """Bounded private result of a tool observation."""

    tool_call_id: str
    action_id: str | None
    tool_name: str
    exit_code: int
    summary: str
    result: str | None = None
    result_truncated: bool = False
    working_directory: str | None = None


@dataclass(frozen=True, slots=True)
class ProposedToolCall:
    """A tool action proposed before execution."""

    tool_call_id: str
    tool_name: str
    risk: Literal["low", "medium", "high", "unknown"]
    summary: str
    arguments: dict[str, JsonValue] = field(default_factory=dict)
    action_id: str | None = None
    kind: Literal["terminal", "file-editor", "task", "other"] = "other"
    affected_paths: tuple[str, ...] = ()
    project_path: str | None = None
    specialist_label: str | None = None
    specialist_capability: Literal["advisory", "project-actions"] | None = None
    review_class: ReviewClass = "other"


@dataclass(frozen=True, slots=True)
class PendingActionGroup:
    """One atomic OpenHands confirmation decision."""

    group_id: str
    actions: tuple[ProposedToolCall, ...]


def pending_action_group(
    actions: tuple[ProposedToolCall, ...],
) -> PendingActionGroup | None:
    """Bind one ordered action set to its exact execution identities and arguments."""
    if not actions:
        return None
    canonical = json.dumps(
        {
            "schema_version": "heartwood.action-set-binding.v1",
            "actions": [
                {
                    "tool_call_id": action.tool_call_id,
                    "action_id": action.action_id,
                    "tool_name": action.tool_name,
                    "kind": action.kind,
                    "arguments": action.arguments,
                }
                for action in actions
            ],
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        allow_nan=False,
    )
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return PendingActionGroup(
        group_id=f"action-set-{digest}",
        actions=actions,
    )


@dataclass(frozen=True, slots=True)
class BackendTask:
    """One task projected from the OpenHands Task Tracker."""

    title: str
    status: BackendTaskStatus


@dataclass(frozen=True, slots=True)
class BackendUsage:
    """Content-minimized cumulative model usage."""

    usage_id: str
    model_name: str
    call_count: int
    prompt_tokens: int
    completion_tokens: int
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    reasoning_tokens: int = 0
    context_window: int | None = None
    accumulated_cost: float = 0.0


@dataclass(frozen=True, slots=True)
class BackendSubagent:
    """One specialized-agent task observed through its native lifecycle."""

    invocation_id: str
    task_id: str | None
    agent_name: str
    role_label: str
    status: BackendSubagentStatus
    parent_session_id: str
    parent_action_id: str
    review_proposals: ReviewProposals | None = None
    native_execution: NativeTaskExecution | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class _BackendEvent:
    """Common source identity for one SDK-neutral backend event."""

    source_event_id: str | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class BackendAgentMessageEvent(_BackendEvent):
    message: str
    outcome_status: WorkflowOutcomeStatus | None = None
    kind: Literal[BackendEventKind.AGENT_MESSAGE] = field(
        default=BackendEventKind.AGENT_MESSAGE,
        init=False,
    )


@dataclass(frozen=True, slots=True, kw_only=True)
class BackendToolCallEvent(_BackendEvent):
    tool_call: ProposedToolCall
    kind: Literal[BackendEventKind.TOOL_CALL_PROPOSED] = field(
        default=BackendEventKind.TOOL_CALL_PROPOSED,
        init=False,
    )


@dataclass(frozen=True, slots=True, kw_only=True)
class BackendConfirmationRequestEvent(_BackendEvent):
    tool_call: ProposedToolCall
    action_group_id: str
    kind: Literal[BackendEventKind.CONFIRMATION_REQUESTED] = field(
        default=BackendEventKind.CONFIRMATION_REQUESTED,
        init=False,
    )


@dataclass(frozen=True, slots=True, kw_only=True)
class BackendConfirmationResolutionEvent(_BackendEvent):
    tool_call: ProposedToolCall
    action_group_id: str
    approved: bool
    kind: Literal[BackendEventKind.CONFIRMATION_RESOLVED] = field(
        default=BackendEventKind.CONFIRMATION_RESOLVED,
        init=False,
    )


@dataclass(frozen=True, slots=True, kw_only=True)
class BackendToolExecutionEvent(_BackendEvent):
    tool_execution: ToolExecution
    kind: Literal[BackendEventKind.TOOL_EXECUTION] = field(
        default=BackendEventKind.TOOL_EXECUTION,
        init=False,
    )


@dataclass(frozen=True, slots=True, kw_only=True)
class BackendLifecycleEvent(_BackendEvent):
    lifecycle: BackendLifecycle
    # A deferred start still needs a journal identity when its snapshot source is already known.
    deferred_start_source_event_id: str | None = None
    kind: Literal[BackendEventKind.LIFECYCLE] = field(
        default=BackendEventKind.LIFECYCLE,
        init=False,
    )


@dataclass(frozen=True, slots=True, kw_only=True)
class BackendExecutionSettledEvent(_BackendEvent):
    """Transient worker boundary after final reconciliation, not permission to continue.

    Lifecycle events can arrive during progress publication. This signal is emitted
    only after native execution releases its run slot; it is never replayed as work.
    """

    source_event_id: None = field(default=None, init=False)
    kind: Literal[BackendEventKind.EXECUTION_SETTLED] = field(
        default=BackendEventKind.EXECUTION_SETTLED,
        init=False,
    )


@dataclass(frozen=True, slots=True, kw_only=True)
class BackendTaskPlanEvent(_BackendEvent):
    tasks: tuple[BackendTask, ...]
    originating_action_id: str | None = None
    kind: Literal[BackendEventKind.TASK_PLAN] = field(
        default=BackendEventKind.TASK_PLAN,
        init=False,
    )


@dataclass(frozen=True, slots=True, kw_only=True)
class BackendUsageEvent(_BackendEvent):
    usage: BackendUsage
    kind: Literal[BackendEventKind.USAGE] = field(
        default=BackendEventKind.USAGE,
        init=False,
    )


@dataclass(frozen=True, slots=True, kw_only=True)
class BackendSubagentEvent(_BackendEvent):
    subagent: BackendSubagent
    kind: Literal[BackendEventKind.SUBAGENT] = field(
        default=BackendEventKind.SUBAGENT,
        init=False,
    )


@dataclass(frozen=True, slots=True, kw_only=True)
class BackendErrorEvent(_BackendEvent):
    error_code: BackendErrorCode
    approval_preflight_refused: bool = False
    action_id: str | None = None
    kind: Literal[BackendEventKind.ERROR] = field(
        default=BackendEventKind.ERROR,
        init=False,
    )


type BackendEvent = (
    BackendAgentMessageEvent
    | BackendToolCallEvent
    | BackendConfirmationRequestEvent
    | BackendConfirmationResolutionEvent
    | BackendToolExecutionEvent
    | BackendLifecycleEvent
    | BackendExecutionSettledEvent
    | BackendTaskPlanEvent
    | BackendUsageEvent
    | BackendSubagentEvent
    | BackendErrorEvent
)


BackendEventSink = Callable[[tuple[BackendEvent, ...]], None]
TokenDeltaSink = Callable[[str], None]


@dataclass(frozen=True)
class BackendEventPublisher:
    """Deliver final events and try to publish progress between session commands."""

    publish: BackendEventSink
    try_publish_progress: Callable[[tuple[BackendEvent, ...]], bool]

    def __call__(self, events: tuple[BackendEvent, ...]) -> None:
        self.publish(events)


class AgentBackend(Protocol):
    """Stable facade over OpenHands and deterministic test conversations."""

    @property
    def backend_id(self) -> str:
        """Return the backend id."""

    @property
    def configuration_error(self) -> str | None:
        """Return a content-minimized reason the backend cannot start a turn."""

    @property
    def model_endpoint(self) -> str:
        """Return the declared normalized endpoint evaluated by Heartwood policy."""

    @property
    def model_id(self) -> str:
        """Return the declared model identifier independently of its profile and endpoint."""

    @property
    def model_profile_id(self) -> str:
        """Return the stable non-secret model profile identifier."""

    @property
    def capability_tier(self) -> str:
        """Return the configured model capability tier."""

    @property
    def reasoning_effort(self) -> str | None:
        """Return the reasoning-effort level sent with each model call, if one is selected."""

    @property
    def credential_reference(self) -> str | None:
        """Return the non-secret credential reference evaluated by policy."""

    @property
    def continuation_requires_model_authorization(self) -> bool:
        """Return whether approval or resume can continue model execution."""

    def bind_runtime(
        self,
        *,
        event_sink: BackendEventSink,
        token_sink: TokenDeltaSink,
    ) -> None:
        """Bind durable and transient gateway-owned runtime sinks."""

    def reconcile(
        self,
        *,
        session_id: str,
        known_source_event_ids: frozenset[str],
    ) -> tuple[BackendEvent, ...]:
        """Project SDK state not yet present in the Heartwood event stream."""

    def pending_action_group(self, *, session_id: str) -> PendingActionGroup | None:
        """Return the atomic unmatched action group directly from backend state."""

    def conversation_readable(self, *, session_id: str) -> bool:
        """Return whether backend state can be read now, so no pending group means none."""

    def submit_context(self, *, session_id: str, content: str) -> tuple[BackendEvent, ...]:
        """Submit reviewed external data through the native conversation.

        The native message API accepts only user-role messages, so the sender label and
        the content's provenance envelope describe its origin; neither is an authority
        boundary for the model.
        """

    def submit_turn(self, *, session_id: str, prompt: str) -> tuple[BackendEvent, ...]:
        """Submit a user task and start or steer execution."""

    def resolve_confirmation(
        self,
        *,
        session_id: str,
        action_group_id: str,
        approved: bool,
        reason: str | None = None,
    ) -> tuple[BackendEvent, ...]:
        """Apply a gateway-recorded decision to the complete pending action group.

        ``reason`` replaces the generic rejection text the agent receives for a rejected
        group, such as the refusal of a view.
        """

    def pause(self, *, session_id: str) -> tuple[BackendEvent, ...]:
        """Pause the conversation after reaching a stable execution boundary."""

    def resume(self, *, session_id: str) -> tuple[BackendEvent, ...]:
        """Resume a paused conversation."""

    def close(self) -> None:
        """Release backend resources."""

    def wait_for_idle(self, timeout: float) -> bool:
        """Wait for workers and final callbacks without starting or approving work."""


class DeterministicAgentBackend:
    """Deterministic conversation used by unit tests and replay fixtures."""

    def __init__(self, *, persistence_path: Path | None = None) -> None:
        self._persistence_path = None if persistence_path is None else persistence_path.resolve()
        self._pending, self._turn_count = self._load_state()
        self._event_sink: BackendEventSink = lambda _events: None
        self._token_sink: TokenDeltaSink = lambda _delta: None

    @property
    def backend_id(self) -> str:
        """Return the backend id."""
        return "deterministic-local"

    @property
    def configuration_error(self) -> str | None:
        """Return no configuration error for the deterministic fixture."""
        return None

    @property
    def model_endpoint(self) -> str:
        """Return the synthetic endpoint covered by the generic policy."""
        return "https://model.local.invalid/v1/chat/completions"

    @property
    def model_id(self) -> str:
        """Return the deterministic synthetic model identifier."""
        return "synthetic"

    @property
    def model_profile_id(self) -> str:
        """Return the deterministic fixture profile identifier."""
        return "deterministic-local"

    @property
    def reasoning_effort(self) -> str | None:
        """Return no level; the deterministic backend calls no model."""
        return None

    @property
    def capability_tier(self) -> str:
        """Return the deterministic capability tier."""
        return "supervised"

    @property
    def credential_reference(self) -> str | None:
        """Return no credential for the deterministic backend."""
        return None

    @property
    def continuation_requires_model_authorization(self) -> bool:
        """Return false because the deterministic backend makes no model calls."""
        return False

    def bind_runtime(
        self,
        *,
        event_sink: BackendEventSink,
        token_sink: TokenDeltaSink,
    ) -> None:
        """Bind runtime sinks for contract parity with OpenHands."""
        self._event_sink = event_sink
        self._token_sink = token_sink

    def reconcile(
        self,
        *,
        session_id: str,  # noqa: ARG002
        known_source_event_ids: frozenset[str],  # noqa: ARG002
    ) -> tuple[BackendEvent, ...]:
        """Return no additional events for the in-memory deterministic backend."""
        return ()

    def pending_action_group(
        self,
        *,
        session_id: str,  # noqa: ARG002
    ) -> PendingActionGroup | None:
        """Return the current deterministic pending action group."""
        actions = () if self._pending is None else (self._pending,)
        return pending_action_group(actions)

    def conversation_readable(self, *, session_id: str) -> bool:  # noqa: ARG002
        """Return that deterministic state is always readable."""
        return True

    def submit_context(self, *, session_id: str, content: str) -> tuple[BackendEvent, ...]:
        """Exercise the same deterministic continuation with reviewed synthetic data."""
        return self.submit_turn(session_id=session_id, prompt=content)

    def submit_turn(self, *, session_id: str, prompt: str) -> tuple[BackendEvent, ...]:
        """Emit a message and one pending synthetic action."""
        if self._pending is not None:
            return (
                BackendErrorEvent(
                    error_code=BackendErrorCode.INVALID_STATE,
                ),
            )
        # Each turn proposes a distinct call, so its action set never matches an earlier approval.
        self._pending = ProposedToolCall(
            tool_call_id=f"{session_id}-toolcall-{self._turn_count}",
            tool_name="heartwood.synthetic.noop",
            risk="low",
            summary="run the synthetic aggregate no-op",
        )
        events = (
            BackendAgentMessageEvent(
                message=(
                    "Planned a synthetic aggregate analysis over the detected dataset "
                    f"(session_id={session_id}, prompt_length={len(prompt)})."
                ),
            ),
            BackendToolCallEvent(tool_call=self._pending),
        )
        self._turn_count += 1
        self._persist_pending()
        action_group = self.pending_action_group(session_id=session_id)
        if action_group is None:  # pragma: no cover - pending action was just assigned
            raise RuntimeError("deterministic action group was not created")
        return (
            *events,
            BackendConfirmationRequestEvent(
                tool_call=self._pending,
                action_group_id=action_group.group_id,
            ),
        )

    def resolve_confirmation(
        self,
        *,
        session_id: str,
        action_group_id: str,
        approved: bool,
        reason: str | None = None,  # noqa: ARG002 - the synthetic agent reads no result
    ) -> tuple[BackendEvent, ...]:
        """Apply a gateway-recorded decision and clear the pending synthetic action."""
        pending = self._pending
        group = self.pending_action_group(session_id=session_id)
        if pending is None or group is None or group.group_id != action_group_id:
            return (
                BackendErrorEvent(
                    error_code=BackendErrorCode.INVALID_STATE,
                ),
            )
        self._pending = None
        self._persist_pending()
        if not approved:
            return (
                BackendConfirmationResolutionEvent(
                    tool_call=pending,
                    action_group_id=group.group_id,
                    approved=False,
                    source_event_id=_deterministic_confirmation_source(pending.tool_call_id),
                ),
            )
        return (
            BackendConfirmationResolutionEvent(
                tool_call=pending,
                action_group_id=group.group_id,
                approved=True,
                source_event_id=_deterministic_confirmation_source(pending.tool_call_id),
            ),
            BackendToolExecutionEvent(
                tool_execution=ToolExecution(
                    tool_call_id=pending.tool_call_id,
                    action_id=None,
                    tool_name=pending.tool_name,
                    exit_code=0,
                    summary=f"approved deterministic action; session_id={session_id}",
                ),
            ),
        )

    def pause(self, *, session_id: str) -> tuple[BackendEvent, ...]:  # noqa: ARG002
        """Pause the deterministic backend."""
        return ()

    def resume(self, *, session_id: str) -> tuple[BackendEvent, ...]:  # noqa: ARG002
        """Resume the deterministic backend without producing events."""
        return ()

    def close(self) -> None:
        """Release deterministic backend resources."""

    def wait_for_idle(self, timeout: float) -> bool:  # noqa: ARG002
        """Synchronous deterministic actions have no background finalization."""
        return True

    def _load_state(self) -> tuple[ProposedToolCall | None, int]:
        path = self._persistence_path
        if path is None or not path.is_file():
            return None, 0
        try:
            raw: object = json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError) as error:
            raise ValueError("deterministic backend state is invalid") from error
        if not isinstance(raw, dict):
            raise ValueError("deterministic backend state is invalid")
        if "turn_count" not in raw:
            # State written before turns were counted holds the pending call of the first turn.
            return self._load_pending(raw), 1
        turn_count = raw.pop("turn_count")
        if type(turn_count) is not int or turn_count < 1:
            raise ValueError("deterministic backend state is invalid")
        return (self._load_pending(raw) if raw else None), turn_count

    @staticmethod
    def _load_pending(raw: dict[str, Any]) -> ProposedToolCall:
        tool_call_id = raw.get("tool_call_id")
        tool_name = raw.get("tool_name")
        if (
            not isinstance(tool_call_id, str)
            or not tool_call_id
            or not isinstance(tool_name, str)
            or not tool_name
        ):
            raise ValueError("deterministic backend state is invalid")
        risk_value = raw.get("risk")
        risk: Literal["low", "medium", "high", "unknown"]
        if risk_value in {"low", "medium", "high"}:
            risk = cast(Literal["low", "medium", "high"], risk_value)
        else:
            risk = "unknown"
        arguments = raw.get("arguments")
        return ProposedToolCall(
            tool_call_id=tool_call_id,
            tool_name=tool_name,
            risk=risk,
            summary=str(raw.get("summary", "pending action")),
            arguments=(
                cast(dict[str, JsonValue], arguments) if isinstance(arguments, dict) else {}
            ),
            action_id=(
                str(raw["action_id"])
                if isinstance(raw.get("action_id"), str) and raw["action_id"]
                else None
            ),
            kind=_persisted_tool_kind(raw.get("kind")),
            affected_paths=_persisted_affected_paths(raw.get("affected_paths")),
            project_path=(
                str(raw["project_path"])
                if isinstance(raw.get("project_path"), str) and raw["project_path"]
                else None
            ),
            review_class=_persisted_review_class(raw.get("review_class")),
        )

    def _persist_pending(self) -> None:
        path = self._persistence_path
        if path is None:
            return
        if self._pending is None:
            # The count outlives the cleared call so that the next turn proposes a new call.
            _write_private_json_atomic(path, {"turn_count": self._turn_count})
            return
        _write_private_json_atomic(
            path,
            {
                "turn_count": self._turn_count,
                "tool_call_id": self._pending.tool_call_id,
                "tool_name": self._pending.tool_name,
                "risk": self._pending.risk,
                "summary": self._pending.summary,
                "arguments": self._pending.arguments,
                "action_id": self._pending.action_id,
                "kind": self._pending.kind,
                "affected_paths": list(self._pending.affected_paths),
                "project_path": self._pending.project_path,
                "review_class": self._pending.review_class,
            },
        )


class LocalWorkspaceAgentBackend(DeterministicAgentBackend):
    """Deterministic test backend that writes one bounded local artifact."""

    def __init__(self, artifact_dir: Path) -> None:
        super().__init__()
        self.artifact_dir = artifact_dir.resolve()

    @property
    def backend_id(self) -> str:
        """Return the backend id."""
        return "local-workspace"

    def submit_turn(self, *, session_id: str, prompt: str) -> tuple[BackendEvent, ...]:
        """Emit one pending bounded workspace action."""
        events = super().submit_turn(session_id=session_id, prompt=prompt)
        if self._pending is None:
            return events
        self._pending = ProposedToolCall(
            tool_call_id=self._pending.tool_call_id,
            tool_name="heartwood.local.write_summary",
            risk="low",
            summary="write a synthetic workspace summary artifact",
        )
        self._persist_pending()
        action_group = self.pending_action_group(session_id=session_id)
        if action_group is None:  # pragma: no cover - assignment above guarantees presence
            raise RuntimeError("deterministic action group was not created")
        return (
            events[0],
            BackendToolCallEvent(tool_call=self._pending),
            BackendConfirmationRequestEvent(
                tool_call=self._pending,
                action_group_id=action_group.group_id,
            ),
        )

    def resolve_confirmation(
        self,
        *,
        session_id: str,
        action_group_id: str,
        approved: bool,
        reason: str | None = None,
    ) -> tuple[BackendEvent, ...]:
        """Apply a gateway-recorded decision and optionally write the artifact."""
        pending = self._pending
        group = self.pending_action_group(session_id=session_id)
        if pending is None or group is None or group.group_id != action_group_id:
            return super().resolve_confirmation(
                session_id=session_id,
                action_group_id=action_group_id,
                approved=approved,
                reason=reason,
            )
        self._pending = None
        self._persist_pending()
        if not approved:
            return (
                BackendConfirmationResolutionEvent(
                    tool_call=pending,
                    action_group_id=group.group_id,
                    approved=False,
                    source_event_id=_deterministic_confirmation_source(pending.tool_call_id),
                ),
            )
        path = self._write_summary(session_id)
        return (
            BackendConfirmationResolutionEvent(
                tool_call=pending,
                action_group_id=group.group_id,
                approved=True,
                source_event_id=_deterministic_confirmation_source(pending.tool_call_id),
            ),
            BackendToolExecutionEvent(
                tool_execution=ToolExecution(
                    tool_call_id=pending.tool_call_id,
                    action_id=None,
                    tool_name=pending.tool_name,
                    exit_code=0,
                    summary=(f"wrote synthetic workspace artifact: {path.parent.name}/{path.name}"),
                ),
            ),
        )

    def _write_summary(self, session_id: str) -> Path:
        path = (self.artifact_dir / "synthetic-workspace-summary.md").resolve()
        if path.parent != self.artifact_dir:
            msg = f"artifact path escapes backend directory: {path}"
            raise ValueError(msg)
        self.artifact_dir.mkdir(parents=True, exist_ok=True)
        path.write_text(
            "\n".join(
                (
                    "# Synthetic Workspace Summary",
                    "",
                    f"- Session: `{session_id}`",
                    "- Dataset: synthetic OMOP fixture",
                    "- Tool action: local workspace artifact write",
                    "- Persisted prompt content: none",
                    "",
                )
            ),
            encoding="utf-8",
        )
        return path


def _deterministic_confirmation_source(tool_call_id: str) -> str:
    return f"deterministic-tool-call:{tool_call_id}:confirmation-resolution"


def _persisted_tool_kind(
    value: object,
) -> Literal["terminal", "file-editor", "task", "other"]:
    if value == "terminal":
        return "terminal"
    if value == "file-editor":
        return "file-editor"
    if value == "task":
        return "task"
    return "other"


def _persisted_review_class(value: object) -> ReviewClass:
    if value == "read":
        return "read"
    if value == "plan":
        return "plan"
    if value == "workspace":
        return "workspace"
    if value == "view":
        return "view"
    return "other"


def _persisted_affected_paths(value: object) -> tuple[str, ...]:
    if not isinstance(value, list):
        return ()
    return tuple(item for item in value if isinstance(item, str) and item)
