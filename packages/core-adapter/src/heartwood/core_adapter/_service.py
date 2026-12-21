# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""Session orchestration over policy, an agent backend, state, and audit."""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
from collections import deque
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from threading import Condition, Lock, RLock, Thread, current_thread, get_ident
from typing import assert_never, cast
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from heartwood.adapters import PlatformAdapter
from heartwood.adapters.platform import GenericPlatformAdapter, select_platform_adapter
from heartwood.audit import AuditIntegrityError, AuditLog, prepare_audit_event
from heartwood.core_adapter._audit_projection import project_audit_payload
from heartwood.core_adapter._facade import (
    AgentBackend,
    BackendAgentMessageEvent,
    BackendConfirmationRequestEvent,
    BackendConfirmationResolutionEvent,
    BackendErrorCode,
    BackendErrorEvent,
    BackendEvent,
    BackendEventPublisher,
    BackendExecutionSettledEvent,
    BackendLifecycleEvent,
    BackendSubagentEvent,
    BackendSubagentStatus,
    BackendTaskPlanEvent,
    BackendToolCallEvent,
    BackendToolExecutionEvent,
    BackendUsageEvent,
    DeterministicAgentBackend,
    PendingActionGroup,
    ProposedToolCall,
    backend_error_is_fatal,
    backend_error_message,
)
from heartwood.core_adapter._state import FileSessionStore, SessionRecoveryError
from heartwood.core_adapter.action_review import (
    AUTOMATIC_REVIEW_ACTOR,
    AutomaticReview,
    automatic_review,
    effective_review_mode,
)
from heartwood.core_adapter.agent_views import (
    PRESENT_VIEW_TOOL,
    ViewRefusal,
    agent_view,
    presented_view_payload,
    view_refusal,
    view_repair,
)
from heartwood.core_adapter.approval_evidence import approval_authorizes_action, refused_commands
from heartwood.core_adapter.checkpoint_evidence import SessionCheckpointEvidence
from heartwood.core_adapter.external_actions import (
    ExternalActionAdapter,
    ExternalActionError,
    ExternalActionRecord,
    external_action_records,
    reserved_external_identity,
)
from heartwood.core_adapter.external_decisions import (
    close_external,
    close_stale_presses_locked,
    decide_external_action,
    decide_external_result,
    external_decision_boundary,
    external_now,
    observe_external_actions_locked,
    propose_control_press_locked,
    propose_external_action_locked,
    propose_external_result_locked,
)
from heartwood.core_adapter.external_results import (
    RESULT_PREFIX,
    ExternalResultRecord,
    external_result_records,
)
from heartwood.core_adapter.reproduction_journal import (
    JournaledReproduction,
    observe_reproduction,
    prepare_reproduction,
    reproduction_records,
)
from heartwood.core_adapter.session_activity import session_activity, worker_replacement_blocker
from heartwood.core_adapter.worker_attempts import (
    WorkerAttemptError,
    WorkerAttemptIntent,
    WorkerAttemptLease,
    WorkerAttemptRecord,
    WorkerControlPlane,
    WorkerControlPlaneError,
    WorkerGatewayCapabilityError,
    WorkerRevocationEvidence,
    WorkerRuntimeBinding,
    current_worker_attempt,
    gateway_policy_sha256,
    validate_worker_transition,
)
from heartwood.core_adapter.workflow_review import validate_parallel_review_plan
from heartwood.core_adapter.workflow_runtime import (
    WorkflowEvaluator,
    handle_workflow_command,
    record_parallel_review_admission,
    settle_workflow_correction,
    settle_workflow_review,
    workflow_admission_reason,
    workflow_run,
)
from heartwood.model_policy import ModelPolicyEngine
from heartwood.schemas import (
    ActionReviewMode,
    ConfirmationRequest,
    JsonValue,
    ModelCallDecision,
    ModelDataHandling,
    PolicyProfile,
)
from heartwood.schemas.experiments import ExperimentExportBinding
from heartwood.schemas.parallel_reviews import ReviewDispatchAction, ReviewExecutionPlan
from heartwood.schemas.workflows import WorkflowRun
from heartwood.session import (
    CommandKind,
    EventKind,
    SessionCommand,
    SessionEvent,
    compute_session_event_hash,
)


@dataclass(frozen=True, slots=True)
class SessionResult:
    """Events emitted while handling one command."""

    events: tuple[SessionEvent, ...]
    replayed: bool = False


class _ControlPressPayload(BaseModel):
    """The view, control and submitted input values of a control press command."""

    model_config = ConfigDict(extra="forbid", strict=True)

    view_event_id: str = Field(min_length=1, max_length=128)
    control_id: str = Field(pattern=r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
    scope: str = Field(default="", max_length=1024)
    values: dict[str, JsonValue] = Field(default_factory=dict, max_length=16)


@dataclass(frozen=True, slots=True)
class _ApprovalIntent:
    command_id: str
    group_id: str
    approved: bool
    tool_call_ids: tuple[str, ...]
    # Whether the decision journals its dispatch; an older journal never did.
    dispatch_journaled: bool = False


_LOGGER = logging.getLogger(__name__)
_REVIEW_NOT_APPLIED = "not-applied"
_COMMANDS_REVIEW_MAY_FOLLOW = frozenset(
    {
        CommandKind.CHAT.value,
        CommandKind.RESUME.value,
        CommandKind.APPROVE.value,
        CommandKind.WORKFLOW.value,
    }
)


class CommandConflictError(ValueError):
    """Raised when a command identifier is reused with different content."""


# Reads repeated because the journal advanced under them before the observation is dropped.
_BACKEND_READ_ATTEMPTS = 3
# What a command records for a worker answer that arrived after its attempt was closed.
_WORKER_STOPPED: tuple[BackendEvent, ...] = (
    BackendErrorEvent(error_code=BackendErrorCode.WORKER_STOPPED),
)


class _FairLock:
    """A reentrant lock that is granted in the order it was requested.

    A thread that releases a Python lock can take it again before a waiting thread wakes,
    so reads that follow one another could keep a command, fencing or revocation waiting
    without bound. Releasing this lock hands it to the thread that has waited longest.
    An asynchronous exception between queueing a waiter and handing it the lock can leave
    the lock held; only the command lock uses this class, and the main thread does not take
    it. From Python 3.14 the standard lock hands itself to a long waiter and can replace this class.
    """

    def __init__(self) -> None:
        self._state = Lock()
        self._owner: int | None = None
        self._depth = 0
        self._waiters: deque[tuple[int, Lock]] = deque()

    def acquire(self, *, blocking: bool = True) -> bool:
        thread = get_ident()
        with self._state:
            if self._owner == thread:
                self._depth += 1
                return True
            if self._owner is None:
                self._owner, self._depth = thread, 1
                return True
            if not blocking:
                return False
            turn = Lock()
            turn.acquire()
            self._waiters.append((thread, turn))
        try:
            # The releasing thread makes this one the owner before it releases its turn.
            turn.acquire()
        except BaseException:
            with self._state:
                if (thread, turn) in self._waiters:
                    self._waiters.remove((thread, turn))
                    raise
            self.release()
            raise
        return True

    def release(self) -> None:
        with self._state:
            if self._owner != get_ident():
                raise RuntimeError("cannot release un-acquired lock")
            self._depth -= 1
            if self._depth:
                return
            if self._waiters:
                self._owner, turn = self._waiters.popleft()
                self._depth = 1
                turn.release()
            else:
                self._owner = None

    def __enter__(self) -> None:
        self.acquire()

    def __exit__(self, *_: object) -> None:
        self.release()

    # A condition waits with this lock released at every depth and then restores the depth.
    def _release_save(self) -> int:
        depth, self._depth = self._depth, 1
        self.release()
        return depth

    def _acquire_restore(self, depth: int) -> None:
        self.acquire()
        self._depth = depth

    def _is_owned(self) -> bool:
        return self._owner == get_ident()


class SessionService:
    """Core session service shared by every interaction surface."""

    def __init__(
        self,
        *,
        store: FileSessionStore,
        platform_adapter: PlatformAdapter,
        backend: AgentBackend,
        policy_profile: PolicyProfile | None = None,
        live_policy: Callable[[], PolicyProfile] | None = None,
        model_data_handling: ModelDataHandling | None = None,
        env: Mapping[str, str] | None = None,
        clock: Callable[[], str] | None = None,
        event_sink: Callable[[tuple[SessionEvent, ...]], None] | None = None,
        token_sink: Callable[[str], None] | None = None,
        workflow_evaluator: WorkflowEvaluator | None = None,
        worker_project_id: UUID | None = None,
        external_actions: ExternalActionAdapter | None = None,
        checkpoint_evidence: SessionCheckpointEvidence | None = None,
        action_review_mode: Callable[[], str | None] | None = None,
        credentials_isolated: Callable[[], bool] | None = None,
    ) -> None:
        self.store = store
        self.audit_log = AuditLog(store.audit_path)
        self.platform_adapter = platform_adapter
        self.backend = backend
        self.policy_profile = policy_profile or platform_adapter.default_policy_profile()
        self._live_policy = live_policy or (lambda: self.policy_profile)
        self.policy = ModelPolicyEngine(self.policy_profile)
        # The declared handling of the route this service's backend was built with.
        self.model_data_handling = model_data_handling
        self.env = os.environ if env is None else env
        self.clock: Callable[[], str] = _utc_now if clock is None else clock
        # Lock order, outermost first: the gateway state lock, the worker control lock, the
        # command lock, the report lock, the worker lease lock, then the stream lock an
        # event or token sink takes. A worker response budget takes its own lock and then
        # the lease lock. A backend read holds none of them; the first read holds only the
        # open lock, which no other lock is held with. A command keeps others from
        # journaling until it completes, but releases the command lock while the worker
        # answers, so fencing, revocation and their journal records never wait for a worker
        # request. The command lock is granted in request order, so reads that follow one
        # another cannot keep a command, fencing or revocation waiting.
        self._command_lock = _FairLock()
        # A condition needs only the acquire, release and wait protocol that the lock implements.
        self._command_changed = Condition(self._command_lock)  # type: ignore[arg-type]
        self._command_thread: Thread | None = None
        self._request_threads: set[Thread] = set()
        self._open_lock = Lock()
        # Held while one backend report is journaled, so a read never ends inside it.
        self._report_lock = Lock()
        self._worker_control_lock = RLock()
        self._worker_control_active = False
        self._closed = False
        self._closing = False
        self._backend_opened = False
        self._event_sink = event_sink or (lambda _events: None)
        self._progress_notification_lock = Lock()
        self._progress_notifications: list[SessionEvent] = []
        self._delivering_progress: tuple[SessionEvent, ...] = ()
        self._notifying_progress = False
        self._token_sink = token_sink or (lambda _delta: None)
        self._known_source_event_ids: set[str] | None = None
        self._journal_writer_identity: str | None = None
        self._worker_record: WorkerAttemptRecord | None = None
        self._workflow_evaluator = workflow_evaluator
        self._external_actions = external_actions
        self._checkpoint_evidence = checkpoint_evidence
        self._selected_review_mode = action_review_mode
        self._credentials_isolated = credentials_isolated
        self._worker_project_id = worker_project_id
        self._worker_lease: WorkerAttemptLease | None = None
        self._worker_attempt_created = False
        self._worker_gateway_refused = False
        self._worker_replacement_admitted = False
        # Sets this process sent; a live read can still show one pending before its step starts.
        self._sent_group_ids: set[str] = set()
        self._reappearance_checked = False
        # Sets a reloaded conversation could show again, read from the journal once.
        self._reappearance_candidates: frozenset[str] | None = None
        self.backend.bind_runtime(
            event_sink=BackendEventPublisher(
                self._accept_unbound_backend_events,
                lambda events: self._accept_backend_events(events, progress=True),
            ),
            token_sink=self._accept_unbound_backend_token,
        )

    @classmethod
    def synthetic_default(
        cls,
        workspace: Path,
        *,
        session_id: str = "session-synthetic-001",
        env: Mapping[str, str] | None = None,
        clock: Callable[[], str] | None = None,
        event_sink: Callable[[tuple[SessionEvent, ...]], None] | None = None,
        token_sink: Callable[[str], None] | None = None,
    ) -> SessionService:
        """Build the deterministic synthetic service used in tests and replay."""
        platform = GenericPlatformAdapter()
        store = FileSessionStore(workspace, session_id)
        return cls(
            store=store,
            platform_adapter=platform,
            backend=DeterministicAgentBackend(
                persistence_path=store.session_dir / ".deterministic-backend.json"
            ),
            env={} if env is None else env,
            clock=(lambda: "2026-01-01T00:00:00Z") if clock is None else clock,
            event_sink=event_sink,
            token_sink=token_sink,
        )

    @classmethod
    def local_default(
        cls,
        workspace: Path,
        *,
        session_id: str = "session-main",
        backend: AgentBackend | None = None,
        policy_profile: PolicyProfile | None = None,
        live_policy: Callable[[], PolicyProfile] | None = None,
        model_data_handling: ModelDataHandling | None = None,
        env: Mapping[str, str] | None = None,
        clock: Callable[[], str] | None = None,
        event_sink: Callable[[tuple[SessionEvent, ...]], None] | None = None,
        token_sink: Callable[[str], None] | None = None,
        workflow_evaluator: WorkflowEvaluator | None = None,
        worker_project_id: UUID | None = None,
        external_actions: ExternalActionAdapter | None = None,
        checkpoint_evidence: SessionCheckpointEvidence | None = None,
        action_review_mode: Callable[[], str | None] | None = None,
        credentials_isolated: Callable[[], bool] | None = None,
    ) -> SessionService:
        """Build a local service with an explicitly supplied or deterministic backend."""
        active_env = os.environ if env is None else env
        platform = select_platform_adapter(active_env)
        store = FileSessionStore(workspace, session_id)
        return cls(
            store=store,
            platform_adapter=platform,
            backend=(
                DeterministicAgentBackend(
                    persistence_path=store.session_dir / ".deterministic-backend.json"
                )
                if backend is None
                else backend
            ),
            policy_profile=policy_profile,
            live_policy=live_policy,
            model_data_handling=model_data_handling,
            env=active_env,
            clock=clock,
            event_sink=event_sink,
            token_sink=token_sink,
            workflow_evaluator=workflow_evaluator,
            worker_project_id=worker_project_id,
            external_actions=external_actions,
            checkpoint_evidence=checkpoint_evidence,
            action_review_mode=action_review_mode,
            credentials_isolated=credentials_isolated,
        )

    def handle(
        self,
        command: SessionCommand,
        *,
        unavailable_reason: str | None = None,
        retained_dispatch_refusal: str | None = None,
        reconcile_before_command: bool = True,
    ) -> SessionResult:
        """Handle one command, persist events, and append audit records."""
        if command.session_id != self.store.session_id:
            msg = (
                f"command session {command.session_id} does not match "
                f"store session {self.store.session_id}"
            )
            raise ValueError(msg)
        if "checkpoint_context" in command.payload:
            raise CommandConflictError("Checkpoint bindings must be computed by the session owner")
        if command.actor_id == AUTOMATIC_REVIEW_ACTOR:
            raise CommandConflictError("The gateway actor is reserved for automatic review")
        command_kind = _kind_value(command.kind)
        reconciling = command_kind != CommandKind.AUDIT_EXPORT.value and reconcile_before_command
        with self._backend_reconciled(lambda: reconciling) as observed, self._command_running():
            if self._closing:
                raise RuntimeError("Session service is closed")
            # An outside operation whose dispatch an earlier process left without an outcome
            # is observed, or recorded as unknown, before this command can dispatch anything.
            left = (
                ()
                if command_kind == CommandKind.AUDIT_EXPORT.value
                else self._observe_left_submissions_locked()
            )
            if reconciling:
                reconciled = (
                    *observed,
                    *left,
                    *self._recover_approval_commands_locked(
                        command, dispatch_refusal=retained_dispatch_refusal
                    ),
                    # A press review that can no longer be sent closes before any decision.
                    *close_stale_presses_locked(self),
                )
            elif command_kind == CommandKind.AUDIT_EXPORT.value:
                reconciled = self._recover_approval_commands_locked(journal_only=True)
            elif (
                command_kind == CommandKind.APPROVE.value
                and command.command_id in self.store.unresolved_command_ids()
            ):
                # An exact retry resumes its retained outside authorization even when the
                # caller has already reconciled, because reads never dispatch it.
                reconciled = (
                    *left,
                    *self._recover_external_approvals_locked(
                        command, dispatch_refusal=retained_dispatch_refusal
                    ),
                )
            else:
                reconciled = left
            if reconciled:
                self._event_sink(reconciled)
            persisted = self.replay_events()
            command_hash = _command_hash(command)
            record = self.store.command_record(command.command_id)
            if record is not None:
                if record.get("command_hash") != command_hash:
                    _refuse_approval_retry_of_another_actor(
                        persisted, command, record.get("command_hash")
                    )
                return _command_result_from_receipt(persisted, command, command_hash, record)
            unresolved = self.store.unresolved_command_ids()
            undispatched = self._undispatched_authorizations(persisted) if unresolved else {}
            withdrawal = bool(unresolved) and unresolved[0] in undispatched
            if withdrawal:
                # Only its own approval may dispatch a retained authorization, and only
                # its denial may pass it; any other command leaves it untouched.
                if (
                    command_kind != CommandKind.DENY.value
                    or unresolved != (unresolved[0],)
                    or command.payload.get("target_id") != undispatched[unresolved[0]]
                ):
                    raise SessionRecoveryError(
                        f"session {self.store.session_id} holds an approved outside decision "
                        f"({unresolved[0]}) that has not been dispatched; retry that approval "
                        "or deny it to withdraw it"
                    )
            elif unresolved:
                raise SessionRecoveryError(
                    f"session {self.store.session_id} has an interrupted command "
                    f"({unresolved[0]}) and cannot accept more work; replay and verify the "
                    "session, then continue in a new session"
                )
            duplicate = _legacy_duplicate_command_result(persisted, command, command_hash)
            if duplicate is not None:
                self.store.record_completed_legacy_command(
                    command_id=command.command_id,
                    command_hash=command_hash,
                    first_sequence=duplicate.events[0].sequence,
                    last_sequence=duplicate.events[-1].sequence,
                )
                return duplicate
            # A withdrawal sends nothing, so it depends on neither an admitted worker
            # nor a known execution outcome.
            if not withdrawal and command_kind not in {
                CommandKind.REPLAY.value,
                CommandKind.AUDIT_EXPORT.value,
            }:
                unavailable_reason = unavailable_reason or self._worker_admission_error_locked()
            fatal_code: str | None = None
            if not withdrawal and command_kind != CommandKind.AUDIT_EXPORT.value:
                fatal_error = next(
                    (
                        event
                        for event in reversed(persisted)
                        if event.kind == EventKind.ERROR_RECORDED
                        and backend_error_is_fatal(event.payload.get("code"))
                    ),
                    None,
                )
                if fatal_error is not None:
                    fatal_code = str(fatal_error.payload["code"])
                if fatal_code is not None and unavailable_reason is None:
                    unavailable_reason = f"{command_kind} is unavailable because this session " + {
                        BackendErrorCode.SESSION_RUNTIME_INCOMPATIBLE.value: (
                            "requires its original agent runtime"
                        ),
                        BackendErrorCode.MODEL_INPUT_WINDOW_TOO_SMALL.value: (
                            "needs a model with a larger input window"
                        ),
                    }.get(fatal_code, "has an unknown execution outcome")
            first_sequence = self.store.next_sequence()
            self.store.accept_command(
                command_id=command.command_id,
                command_hash=command_hash,
                first_sequence=first_sequence,
            )
            result = self._handle_new_command(
                command,
                unavailable_reason=unavailable_reason,
                unavailable_code=(
                    fatal_code if fatal_code == BackendErrorCode.AGENT_OUTCOME_UNKNOWN else None
                ),
            )
            self.store.complete_command(
                command_id=command.command_id,
                command_hash=command_hash,
                first_sequence=first_sequence,
                last_sequence=result.events[-1].sequence,
            )
            # Only a command that lets the agent proceed, and was not refused, can be followed
            # by a gateway decision; a request the researcher has not seen acted on waits.
            if (
                unavailable_reason is None
                and command_kind in _COMMANDS_REVIEW_MAY_FOLLOW
                and not any(event.kind == EventKind.ERROR_RECORDED for event in result.events)
            ):
                automatic = self._review_automatically_locked(result.events)
                if automatic:
                    self._event_sink(automatic)
            return result

    def _review_automatically_locked(
        self, requested: Sequence[SessionEvent]
    ) -> tuple[SessionEvent, ...]:
        """Decide each newly requested action group a review rule allows, as the gateway actor.

        Every decision is an accepted command with its own receipt, so it is journaled,
        checkpointed, bound to the group digest and recovered exactly like a researcher
        decision. Only a request journaled by the current operation is considered, and
        only once, so a group that was already requested before a restart or a mode
        change waits for the researcher.
        """
        emitted: list[SessionEvent] = []
        while not self.store.unresolved_command_ids() and any(
            event.kind == EventKind.CONFIRMATION_REQUESTED for event in requested
        ):
            group = self._worker_request(
                lambda: self.backend.pending_action_group(session_id=self.store.session_id),
                stale=None,
            )
            decision = None if group is None else self._automatic_review_locked(group)
            if group is None or decision is None:
                break
            refused = isinstance(decision, ViewRefusal)
            command = SessionCommand(
                session_id=self.store.session_id,
                command_id=f"{'view-refusal' if refused else 'automatic-review'}-{group.group_id}",
                actor_id=AUTOMATIC_REVIEW_ACTOR,
                kind=CommandKind.DENY if refused else CommandKind.APPROVE,
                created_at=self.clock(),
                payload={"target_type": "action-set", "target_id": group.group_id},
            )
            if self.store.command_record(command.command_id) is not None:
                break
            command_hash = _command_hash(command)
            first_sequence = self.store.next_sequence()
            self.store.accept_command(
                command_id=command.command_id,
                command_hash=command_hash,
                first_sequence=first_sequence,
            )
            try:
                requested = self._handle_new_command(
                    command, unavailable_reason=None, automatic=True
                ).events
            except Exception:
                # The operation that journaled the request has already succeeded. A decision the
                # backend never received is withdrawn and the group waits for the researcher; once
                # its dispatch is journaled, a run may have started even if the group still looks
                # pending, so the outcome is unknown and never "not applied".
                requested = (
                    self._record_review_not_applied(
                        command.command_id, group.group_id, _kind_value(command.kind)
                    )
                    if not _dispatch_started(self.replay_events(), command.command_id)
                    else self._record_unknown_approval_outcome(
                        _ApprovalIntent(
                            command_id=command.command_id,
                            group_id=group.group_id,
                            approved=True,
                            tool_call_ids=tuple(action.tool_call_id for action in group.actions),
                        )
                    ),
                )
                emitted.extend(
                    event
                    for event in self.replay_events()
                    if first_sequence <= event.sequence < requested[0].sequence
                )
            self.store.complete_command(
                command_id=command.command_id,
                command_hash=command_hash,
                first_sequence=first_sequence,
                last_sequence=requested[-1].sequence,
            )
            emitted.extend(requested)
        return tuple(emitted)

    def _record_review_not_applied(
        self, command_id: str, group_id: str, command_kind: str = CommandKind.APPROVE.value
    ) -> SessionEvent:
        """Withdraw a gateway decision; its recorded approval then authorizes nothing."""
        return self._record_event(
            EventKind.ERROR_RECORDED,
            {
                "command": command_kind,
                "command_id": command_id,
                "group_id": group_id,
                "automatic_review": _REVIEW_NOT_APPLIED,
                "reason": (
                    "the refusal of a view was not applied; the action set waits for review"
                    if command_kind == CommandKind.DENY.value
                    else "automatic review was not applied; the action set waits for review"
                ),
                "affects_lifecycle": False,
            },
        )

    def _automatic_review_locked(
        self, group: PendingActionGroup
    ) -> AutomaticReview | ViewRefusal | None:
        """Apply the review rules to the backend's current group; any doubt asks the researcher.

        A set with a ``present_view`` call that the view profile or limits refuse is
        refused in every mode, so it never runs and the agent receives the refusal. A set
        that also holds outside work waits for the researcher, whose decision refuses it.
        """
        try:
            events = self.replay_events()
            if (
                self._worker_admission_error_locked() is not None
                or not self._pending_proposal_is_durable(group)
                # A pause, a stopped run or an unrecoverable outcome is the researcher's to end.
                or not session_activity(events).awaits_decision
            ):
                return None
            if (
                any(
                    outside.proposal.group_id == group.group_id
                    for outside in external_action_records(events).values()
                )
                or any(
                    release.proposal.group_id == group.group_id
                    for release in external_result_records(events).values()
                )
                or any(self._reserved_external_identity(action) for action in group.actions)
                # A tool bound to an outside service is never contained, whatever type the
                # worker reports for the action.
                or (
                    self._external_actions is not None
                    and any(
                        action.tool_name in self._external_actions.tool_names
                        for action in group.actions
                    )
                )
            ):
                return None
            refusal = view_refusal(group, events)
            if refusal is not None:
                return refusal
            sandboxed = self._sandboxed_locked()
            return automatic_review(
                group, mode=self._review_mode_locked(sandboxed=sandboxed), sandboxed=sandboxed
            )
        except Exception:
            return None

    def action_review_mode(self) -> ActionReviewMode:
        """Return the review mode in force for this session's next action group."""
        with self._command_lock:
            return self._review_mode_locked(sandboxed=self._sandboxed_locked())

    def _sandboxed_locked(self) -> bool:
        """Return whether this session's actions run in its admitted sandbox worker."""
        self._known_source_event_ids_locked()
        record, lease = self._worker_record, self._worker_lease
        return (
            record is not None
            and record.phase == "active"
            and lease is not None
            and lease.active
            and lease.intent == record.intent
            and self._worker_admission_error_locked() is None
        )

    def _review_mode_locked(self, *, sandboxed: bool) -> ActionReviewMode:
        """Return the mode in force; an unreadable selection reviews every action."""
        try:
            selected = None if self._selected_review_mode is None else self._selected_review_mode()
            isolated = self._credentials_isolated is not None and self._credentials_isolated()
        except Exception:
            return "review-all"
        return effective_review_mode(
            selected,
            allowed=self.policy_profile.allowed_action_review_modes,
            sandboxed=sandboxed,
            credentials_isolated=isolated,
        )

    @staticmethod
    def _reserved_external_identity(action: ProposedToolCall) -> bool:
        return any(
            reserved_external_identity(identity) or (identity or "").startswith(RESULT_PREFIX)
            for identity in (action.tool_call_id, action.action_id)
        )

    def _handle_new_command(
        self,
        command: SessionCommand,
        *,
        unavailable_reason: str | None,
        unavailable_code: str | None = None,
        automatic: bool = False,
    ) -> SessionResult:
        """Execute a command that has not previously been accepted."""
        command_kind = _kind_value(command.kind)
        events = [
            self._record_event(
                EventKind.COMMAND_RECEIVED,
                {
                    "actor_id": command.actor_id,
                    "command_id": command.command_id,
                    "command_hash": _command_hash(command),
                    "command_kind": command_kind,
                },
            )
        ]
        if unavailable_reason is not None:
            events.append(
                self._record_event(
                    EventKind.ERROR_RECORDED,
                    {
                        "command": command_kind,
                        "reason": unavailable_reason,
                        **({"code": unavailable_code} if unavailable_code is not None else {}),
                        "affects_lifecycle": False,
                    },
                )
            )
            return SessionResult(events=tuple(events))
        if command_kind == CommandKind.WORKFLOW.value:
            events.extend(handle_workflow_command(self, command, self._workflow_evaluator))
        elif command_kind == CommandKind.CHAT.value:
            events.extend(self._handle_task(command))
        elif command_kind in {CommandKind.APPROVE.value, CommandKind.DENY.value}:
            events.extend(self._handle_action_decision(command, automatic=automatic))
        elif command_kind == CommandKind.PAUSE.value:
            backend_events = self._worker_request(
                lambda: self.backend.pause(session_id=command.session_id), stale=_WORKER_STOPPED
            )
            if not any(isinstance(event, BackendErrorEvent) for event in backend_events):
                events.append(
                    self._record_event(
                        EventKind.SESSION_PAUSED,
                        {"command_id": command.command_id},
                    )
                )
            events.extend(self._translate_backend_events(backend_events))
        elif command_kind == CommandKind.RESUME.value:
            pending_group = self._worker_request(
                lambda: self.backend.pending_action_group(session_id=command.session_id),
                stale=None,
            )
            if pending_group is not None:
                events.append(
                    self._record_event(
                        EventKind.ERROR_RECORDED,
                        {
                            "command": command_kind,
                            "reason": "resolve the pending action before resuming",
                        },
                    )
                )
            else:
                authorized = True
                authorization_events: list[SessionEvent] = []
                if self.backend.continuation_requires_model_authorization:
                    authorized, authorization_events = self._authorize_backend(
                        command,
                        purpose=f"resumed agent turn through {self.backend.backend_id}",
                    )
                events.extend(authorization_events)
                if authorized:
                    backend_events = self._worker_request(
                        lambda: self.backend.resume(session_id=command.session_id),
                        stale=_WORKER_STOPPED,
                    )
                    if not any(isinstance(event, BackendErrorEvent) for event in backend_events):
                        events.append(
                            self._record_event(
                                EventKind.SESSION_RESUMED,
                                {"command_id": command.command_id},
                            )
                        )
                    events.extend(self._translate_backend_events(backend_events))
        elif command_kind == CommandKind.AUDIT_EXPORT.value:
            events.append(self._handle_audit_export(command))
        elif command_kind == CommandKind.CONTROL_PRESS.value:
            events.append(self._handle_control_press(command))
        else:
            events.append(
                self._record_event(
                    EventKind.ERROR_RECORDED,
                    {"command": command_kind, "reason": "command is not implemented"},
                )
            )
        return SessionResult(events=tuple(events))

    def _handle_control_press(self, command: SessionCommand) -> SessionEvent:
        """Open review of a researcher's control press, or record why it was refused."""
        try:
            press = _ControlPressPayload.model_validate(command.payload)
        except ValidationError:
            return self._refuse_control_press(
                "a control press names a view event, a control and input values"
            )
        try:
            return propose_control_press_locked(
                self,
                view_event_id=press.view_event_id,
                control_id=press.control_id,
                scope=press.scope,
                values=press.values,
                actor_id=command.actor_id,
            )
        except ValidationError:
            return self._refuse_control_press(
                "the platform request service returned a request the gateway cannot review"
            )
        except ValueError as error:
            # Only the gateway's and the profile's own refusal text is shown.
            if isinstance(error, ExternalActionError):
                return self._refuse_control_press(error.detail, code=error.code)
            return self._refuse_control_press("the control press was refused")

    def _refuse_control_press(self, reason: str, *, code: str | None = None) -> SessionEvent:
        return self._record_event(
            EventKind.ERROR_RECORDED,
            {
                "command": CommandKind.CONTROL_PRESS.value,
                "reason": reason[:512],
                **({} if code is None else {"code": code}),
                "affects_lifecycle": False,
            },
        )

    def replay_events(self) -> tuple[SessionEvent, ...]:
        """Return events after verifying their one-to-one audit correspondence."""
        return self.store.replay_events()

    def replay_complete_reports(self) -> tuple[SessionEvent, ...]:
        """Return the journaled events, never part of one backend report.

        A backend report is journaled one record at a time, and its lifecycle state
        precedes the reviews it requests; a read between those records would show a run
        that waits for no review. The read waits only while a report is journaled, not
        for a command in progress, so it can still fall between a command's records.
        """
        with self._report_lock:
            return self.store.replay_events()

    def reconcile(self) -> tuple[SessionEvent, ...]:
        """Commit OpenHands state not yet represented in the durable session."""
        recovery_failed = False

        def readable() -> bool:
            nonlocal recovery_failed
            recovery_failed = self._has_failed_approval_recovery_locked()
            return not recovery_failed

        with self._backend_reconciled(readable) as observed, self._command_running():
            events = (*observed, *self._recover_approval_commands_locked())
            if not recovery_failed:
                # A status read can journal a request before the backend's own callback does.
                events = (*events, *self._review_automatically_locked(events))
        if events:
            self._event_sink(events)
        return events

    @property
    def backend_opened(self) -> bool:
        """Return whether the first backend read, which may launch a worker, has finished."""
        return self._backend_opened

    @contextmanager
    def _backend_reconciled(
        self, readable: Callable[[], bool]
    ) -> Iterator[tuple[SessionEvent, ...]]:
        """Hold the command lock with the backend's unjournaled state committed.

        A remote worker answers a backend read, so the read runs before the lock is
        taken and no command, fencing or revocation waits for it. Its observation is
        journaled only if the journal head and the worker lease are still those it was
        read against, because an interleaved command, callback or lifecycle change can
        make observed state stale; source-event identities deduplicate the rest. The
        first read opens the backend, which can launch a worker and journal its attempt
        through this service, so first reads run one at a time.
        """
        observed: tuple[BackendEvent, ...] = ()
        observed_head: int | None = None
        observed_lease: WorkerAttemptLease | None = None
        attempts = _BACKEND_READ_ATTEMPTS
        while True:
            with self._command_lock:
                self._await_command_locked()
                if self._closed:
                    raise RuntimeError("Session service is closed")
                self.store.acquire_writer()
                self._recover_pending_commit_locked()
                head, lease = self.store.next_sequence(), self._worker_lease
                current = head == observed_head and lease is observed_lease
                if (
                    self._closing  # A closing backend is not read, and what it answered is dropped.
                    or not (current or readable())
                    or self._worker_admission_error_locked() is not None
                ):
                    yield ()
                    return
                if current:
                    yield tuple(self._translate_backend_events(observed, live=False))
                    return
                if not attempts:
                    # The writers that keep advancing the journal own what they recorded.
                    yield ()
                    return
                known = frozenset(self._known_source_event_ids_locked())
                opened = self._backend_opened
            attempts -= 1
            if opened:
                observed = self.backend.reconcile(
                    session_id=self.store.session_id, known_source_event_ids=known
                )
            else:
                with self._open_lock:
                    observed = self.backend.reconcile(
                        session_id=self.store.session_id, known_source_event_ids=known
                    )
                    self._backend_opened = True
            observed_head, observed_lease = head, lease

    def _await_command_locked(self) -> None:
        """Wait, with the command lock released, until no other command is in progress."""
        while (owner := self._command_thread) is not None and current_thread() not in {
            owner,
            *self._request_threads,
        }:
            self._command_changed.wait()

    @contextmanager
    def _command_running(self) -> Iterator[None]:
        """Keep other writers from journaling until this command's records are complete."""
        if self._command_thread is current_thread():
            yield
            return
        self._command_thread = current_thread()
        try:
            yield
        finally:
            self._command_thread = None
            self._command_changed.notify_all()

    def _worker_request[Result](self, request: Callable[[], Result], *, stale: Result) -> Result:
        """Run one request to a session's worker with the command lock released.

        The command stays in progress, so no other command, read or callback journals
        meanwhile, while fencing and revocation can. If the attempt's admission closes
        while the worker answers, its answer is discarded, ``stale`` is returned, and
        later requests of the command are not sent.
        """
        if self._worker_lease is None or self._command_thread is not current_thread():
            return request()
        lease = self._worker_lease
        if self._worker_admission_error_locked() is not None:
            # Admission closed during an earlier request of this command.
            return stale
        outcome: list[tuple[Result] | BaseException] = []

        def answer() -> None:
            try:
                result: tuple[Result] | BaseException = (request(),)
            except BaseException as error:
                # Every outcome reaches the waiting command thread, which re-raises it.
                result = error
            with self._command_changed:
                outcome.append(result)
                self._command_changed.notify_all()

        helper = Thread(target=answer, name="heartwood-worker-request", daemon=True)
        self._request_threads.add(helper)
        try:
            helper.start()
            while not outcome:
                self._command_changed.wait()
        finally:
            self._request_threads.discard(helper)
        if isinstance(outcome[0], BaseException):
            raise outcome[0]
        if self._worker_lease is not lease or self._worker_admission_error_locked() is not None:
            return stale
        return outcome[0][0]

    @property
    def closed(self) -> bool:
        """Return whether the service is closed, so it records nothing more."""
        return self._closed

    def close(self, *, record_closure: bool = True) -> None:
        """Release backend resources once the command in progress has completed.

        With checkpoint evidence, closing records the session owner's closure and its
        checkpoint; a service that only accessed durable state passes ``record_closure=False``.
        """
        with self._control_worker():
            with self._command_lock:
                if self._closed:
                    return
                self._await_command_locked()
                self._closing = True
            try:
                self.backend.close()
            except BaseException:
                self._closing = False
                raise
            with self._command_lock:
                try:
                    if (
                        record_closure
                        and self._checkpoint_evidence is not None
                        and self.replay_events()
                    ):
                        self.store.acquire_writer()
                        boundary = self._record_event(EventKind.SESSION_CLOSED, {})
                        self._event_sink((boundary, *self._checkpoint_boundary(boundary)))
                finally:
                    if self._worker_lease is not None:
                        self._worker_lease.fence()
                    self._closed = True
                    self.store.release_writer()

    def propose_external_action(self, source_event_id: str) -> SessionEvent:
        """Prepare review of a retained worker proposal through a trusted service adapter."""
        with self._command_lock:
            self._await_command_locked()
            recorded = len(self.replay_events())
            refusal: ValueError | None = None
            try:
                events = propose_external_action_locked(self, source_event_id)
            except ValueError as error:
                # A closed review and the reason for no new one still reach subscribers.
                events, refusal = self.replay_events()[recorded:], error
        if events:
            self._event_sink(events)
        if refusal is not None:
            raise refusal
        return events[-1]

    def _undispatched_authorizations(self, events: tuple[SessionEvent, ...]) -> dict[str, str]:
        """Map each approval command awaiting dispatch to its reviewed action set."""
        outside: list[ExternalActionRecord | ExternalResultRecord] = [
            *external_action_records(events).values(),
            *external_result_records(events).values(),
        ]
        return {
            record.decision.command_id: record.proposal.group_id
            for record in outside
            if record.phase == "authorized" and record.decision is not None
        }

    def _external_command_receipt(self, command_id: str) -> tuple[int, str]:
        receipt = self.store.command_record(command_id)
        if receipt is None:
            raise SessionRecoveryError("outside decision has no command receipt")
        first, digest = receipt.get("first_sequence"), receipt.get("command_hash")
        if not isinstance(first, int) or not isinstance(digest, str):
            raise SessionRecoveryError("outside approval receipt is invalid")
        return first, digest

    def _complete_external_command(self, command_id: str) -> None:
        first, digest = self._external_command_receipt(command_id)
        self.store.complete_command(
            command_id=command_id,
            command_hash=digest,
            first_sequence=first,
            last_sequence=self.replay_events()[-1].sequence,
        )

    def propose_external_result(self, operation_id: UUID) -> SessionEvent:
        """Prepare separate review before outside content can enter worker/model context."""
        with self._command_lock:
            self._await_command_locked()
            events = propose_external_result_locked(self, operation_id)
        self._event_sink(events)
        return events[-1]

    def reconcile_external_actions(self) -> tuple[SessionEvent, ...]:
        """Query retained outside operation IDs without reviving a worker or submitting work."""
        with self._command_lock:
            self._await_command_locked()
            if self._closed:
                raise ExternalActionError("session is closed")
            self.store.acquire_writer()
            self._recover_pending_commit_locked()
            adapter = self._external_actions
            if adapter is None:
                return ()
            with self._command_running():
                emitted = (
                    *observe_external_actions_locked(self, adapter),
                    *close_stale_presses_locked(self),
                    *self._recover_external_approvals_locked(),
                )
        if emitted:
            self._event_sink(emitted)
        return emitted

    def _observe_left_submissions_locked(self) -> tuple[SessionEvent, ...]:
        """Query the outside operations left submitting; commands hold the command lock.

        A command dispatches an outside operation while it holds the command lock, so an
        operation still submitting when a command starts was left by an earlier process.
        """
        return observe_external_actions_locked(self, self._external_actions, submitting_only=True)

    def _reserved_external_event(self, event: BackendEvent) -> bool:
        if isinstance(
            event,
            (
                BackendToolCallEvent,
                BackendConfirmationRequestEvent,
                BackendConfirmationResolutionEvent,
            ),
        ):
            if self._reserved_external_identity(event.tool_call):
                return True
            if isinstance(
                event, (BackendConfirmationRequestEvent, BackendConfirmationResolutionEvent)
            ):
                return any(
                    item.proposal.group_id == event.action_group_id
                    for item in external_action_records(self.replay_events()).values()
                ) or any(
                    item.proposal.group_id == event.action_group_id
                    for item in external_result_records(self.replay_events()).values()
                )
        elif isinstance(event, BackendToolExecutionEvent):
            return (
                reserved_external_identity(event.tool_execution.tool_call_id)
                or reserved_external_identity(event.tool_execution.action_id)
                or event.tool_execution.tool_call_id.startswith(RESULT_PREFIX)
                or (event.tool_execution.action_id or "").startswith(RESULT_PREFIX)
            )
        return False

    def worker_attempt(self) -> WorkerAttemptRecord | None:
        """Read retained worker identity without restoring execution authority."""
        with self._command_lock:
            return current_worker_attempt(self.replay_events())

    @contextmanager
    def _control_worker(self) -> Iterator[None]:
        with self._worker_control_lock:
            if self._worker_control_active:
                raise WorkerAttemptError("worker lifecycle operation is already in progress")
            self._worker_control_active = True
            try:
                yield
            finally:
                self._worker_control_active = False

    def launch_worker(
        self,
        launch: Callable[[WorkerAttemptIntent], WorkerRuntimeBinding],
        *,
        image_digest: str,
        sandbox_policy_sha256: str,
        input_manifest_sha256: str,
        control_plane: WorkerControlPlane,
    ) -> WorkerAttemptLease:
        """Retain intent before one trusted launch; leave uncertain outcomes fenced."""
        with self._control_worker():
            intent = self.prepare_worker_attempt(
                image_digest=image_digest,
                sandbox_policy_sha256=sandbox_policy_sha256,
                input_manifest_sha256=input_manifest_sha256,
                control_plane=control_plane,
            )
            try:
                runtime = launch(intent)
                if runtime.generation is None:
                    raise WorkerAttemptError("worker process generation is unavailable")
                return self.bind_worker_runtime(attempt_id=intent.attempt_id, runtime=runtime)
            except BaseException as error:
                # A retained prepared intent also blocks replay if fencing cannot be written.
                with suppress(Exception):
                    self.fence_worker_attempt(attempt_id=intent.attempt_id)
                if not isinstance(error, Exception):
                    raise
                if isinstance(error, WorkerGatewayCapabilityError):
                    # Refused before any sandbox request, so its own diagnostic stays accurate.
                    self._worker_gateway_refused = True
                    raise
                raise WorkerAttemptError("worker launch requires outside reconciliation") from None

    def revoke_worker(
        self, revoke: Callable[[WorkerAttemptRecord], WorkerRevocationEvidence]
    ) -> WorkerRevocationEvidence:
        """Fence before outside revocation and retain only matching observer evidence."""
        with self._control_worker():
            if self._worker_lease is not None:
                self._worker_lease.fence()
            current = self.worker_attempt()
            if current is None:
                raise WorkerAttemptError("no worker attempt exists")
            if current.revocation is not None:
                return current.revocation
            self.fence_worker_attempt(attempt_id=current.intent.attempt_id)
            current = self.worker_attempt()
            assert current is not None
            try:
                evidence = revoke(current)
                self.record_worker_revocation(evidence)
            except WorkerControlPlaneError:
                # Its diagnostic names why no observation of this infrastructure can count.
                raise
            except Exception:
                raise WorkerAttemptError(
                    "worker revocation requires outside reconciliation"
                ) from None
            return evidence

    def prepare_worker_attempt(
        self,
        *,
        image_digest: str,
        sandbox_policy_sha256: str,
        input_manifest_sha256: str,
        control_plane: WorkerControlPlane,
    ) -> WorkerAttemptIntent:
        """Retain a fresh gateway-issued attempt before trusted sandbox launch."""
        with self._command_lock:
            self._require_worker_owner_locked()
            if self._worker_attempt_created or not self.backend.wait_for_idle(0):
                raise WorkerAttemptError("a fresh idle backend is required for a worker attempt")
            previous = current_worker_attempt(self.replay_events())
            if previous is not None and previous.phase != "revoked":
                raise WorkerAttemptError("previous worker access has not been revoked")
            if previous is not None and (reason := self._worker_replacement_blocker_locked()):
                raise WorkerAttemptError(f"worker replacement is unavailable: {reason}")
            if previous is None and any(
                event.kind
                in {
                    EventKind.USER_MESSAGE_RECORDED,
                    EventKind.TOOL_CALL_PROPOSED,
                    EventKind.MODEL_CALL_DECISION_RECORDED,
                }
                for event in self.replay_events()
            ):
                raise WorkerAttemptError("local execution history requires explicit migration")
            assert self._worker_project_id is not None
            intent = WorkerAttemptIntent(
                project_id=self._worker_project_id,
                session_id=self.store.session_id,
                attempt_id=uuid4(),
                conversation_id=previous.intent.conversation_id if previous else uuid4(),
                image_digest=image_digest,
                gateway_policy_sha256=gateway_policy_sha256(self.policy_profile),
                sandbox_policy_sha256=sandbox_policy_sha256,
                input_manifest_sha256=input_manifest_sha256,
                model_data_handling=self.model_data_handling,
                control_plane=control_plane,
            )
            self._worker_attempt_created = True
            self._record_worker_transition_locked(
                WorkerAttemptRecord(phase="prepared", intent=intent)
            )
            return intent

    def bind_worker_runtime(
        self, *, attempt_id: UUID, runtime: WorkerRuntimeBinding
    ) -> WorkerAttemptLease:
        """Activate only this service's retained intent and observed runtime."""
        with self._command_lock:
            self._require_worker_owner_locked()
            current = self._require_worker_attempt_locked(attempt_id)
            if not self._worker_attempt_created or self._worker_lease is not None:
                raise WorkerAttemptError("replayed worker intent requires launcher reconciliation")
            record = WorkerAttemptRecord(
                schema_version=current.schema_version,
                phase="active",
                intent=current.intent,
                runtime=runtime,
            )
            self._record_worker_transition_locked(record)
            writer_identity = self.store.writer_identity
            lease = WorkerAttemptLease(
                record,
                owns_writer=lambda: (
                    not self._closed and self.store.writer_identity == writer_identity
                ),
            )
            self._worker_lease = lease
            try:
                self.backend.bind_runtime(
                    event_sink=BackendEventPublisher(
                        lambda events: self._accept_worker_events(lease, events),
                        lambda events: self._accept_backend_events(
                            events, progress=True, lease=lease
                        ),
                    ),
                    token_sink=lambda delta: self._accept_worker_token(lease, delta),
                )
            except Exception:
                lease.fence()
                raise
            return lease

    def fence_worker_attempt(self, *, attempt_id: UUID) -> None:
        """Close local admission before recording the required outside revocation."""
        lease = self._worker_lease
        if lease is not None and lease.intent.attempt_id == attempt_id:
            # Admission closes at once; only its journal record waits for a command in flight.
            lease.fence()
        with self._command_lock:
            self._require_worker_owner_locked()
            current = self._require_worker_attempt_locked(attempt_id)
            if current.phase == "fenced":
                return
            if self._worker_lease is not None:
                self._worker_lease.fence()
            integrity_source = f"worker:{attempt_id}:history-integrity"
            if (
                lease is not None
                and lease.intent.attempt_id == attempt_id
                and lease.history_integrity_failed
                and integrity_source not in self._known_source_event_ids_locked()
            ):
                code = BackendErrorCode.AGENT_OUTCOME_UNKNOWN
                self._record_event(
                    EventKind.ERROR_RECORDED,
                    {
                        "backend_id": self.backend.backend_id,
                        "code": code.value,
                        "reason": f"Worker history changed. {backend_error_message(code)}",
                        "worker_history_integrity": True,
                        "source_event_id": integrity_source,
                    },
                )
            self._record_worker_transition_locked(
                WorkerAttemptRecord(
                    schema_version=current.schema_version,
                    phase="fenced",
                    intent=current.intent,
                    runtime=current.runtime,
                )
            )

    def record_worker_revocation(self, evidence: WorkerRevocationEvidence) -> None:
        """Retain trusted launcher evidence; this method performs no infrastructure mutation."""
        with self._command_lock:
            self._require_worker_owner_locked()
            current = self._require_worker_attempt_locked(evidence.attempt_id)
            record = WorkerAttemptRecord(
                schema_version=current.schema_version,
                phase="revoked",
                intent=current.intent,
                runtime=current.runtime,
                revocation=evidence,
            )
            if record != current:
                self._record_worker_transition_locked(record)

    def _require_worker_owner_locked(self) -> None:
        if self._closed or self._worker_project_id is None:
            raise WorkerAttemptError("worker lifecycle requires an owned deployment project")
        self.store.acquire_writer()
        self._recover_pending_commit_locked()
        current = current_worker_attempt(self.replay_events())
        if current is not None and current.intent.project_id != self._worker_project_id:
            raise WorkerAttemptError("worker journal belongs to another project")

    def _require_worker_attempt_locked(self, attempt_id: UUID) -> WorkerAttemptRecord:
        current = current_worker_attempt(self.replay_events())
        if current is None or current.intent.attempt_id != attempt_id:
            raise WorkerAttemptError("worker attempt is not current")
        return current

    def _record_worker_transition_locked(self, record: WorkerAttemptRecord) -> None:
        validate_worker_transition(current_worker_attempt(self.replay_events()), record)
        self._record_event(
            EventKind.WORKER_ATTEMPT_RECORDED,
            cast(dict[str, JsonValue], record.model_dump(mode="json")),
        )

    def _worker_admission_error_locked(self) -> str | None:
        self._known_source_event_ids_locked()
        current = self._worker_record
        if current is None:
            return None
        lease = self._worker_lease
        if current.phase == "revoked" and lease is None and not self._worker_attempt_created:
            # Verified revocation lets an owner that launches workers start one replacement
            # attempt, provided no retained run or review still depends on the revoked worker's
            # conversation. No other owner may run this session's turns on its own backend.
            reason = (
                self._worker_replacement_blocker_locked()
                if self._worker_replacement_admitted
                else "the session's worker was revoked and this gateway launches no replacement"
            )
            return None if reason is None else f"{reason}; continue in a new session"
        if (
            current.phase != "active"
            or lease is None
            or not lease.active
            or lease.intent != current.intent
            or self._worker_project_id != current.intent.project_id
        ):
            if self._worker_gateway_refused:
                code = BackendErrorCode.WORKER_GATEWAY_INCAPABLE
                return f"{code.value}: {backend_error_message(code)}"
            return "worker attempt requires trusted launcher reconciliation"
        return None

    def admit_worker_replacement(self) -> None:
        """Declare that this owner's backend reaches a worker only through `launch_worker`."""
        with self._command_lock:
            self._worker_replacement_admitted = True

    def _worker_replacement_blocker_locked(self) -> str | None:
        return worker_replacement_blocker(self.replay_events())

    def _accept_worker_events(
        self, lease: WorkerAttemptLease, events: tuple[BackendEvent, ...]
    ) -> None:
        with self._command_lock:
            if lease is self._worker_lease and lease.active:
                self._accept_backend_events(events)

    def _accept_unbound_backend_events(self, events: tuple[BackendEvent, ...]) -> None:
        with self._command_lock:
            if not self._worker_attempt_created:
                self._accept_backend_events(events)

    def _accept_unbound_backend_token(self, delta: str) -> None:
        if (
            not self._closed
            and not self._worker_attempt_created
            and self._known_source_event_ids is not None
            and self._worker_record is None
            and self.store.writer_identity is not None
            and self.store.writer_identity == self._journal_writer_identity
        ):
            self._token_sink(delta)

    def _accept_worker_token(self, lease: WorkerAttemptLease, delta: str) -> None:
        if lease is not self._worker_lease:
            return
        try:
            with lease.admit_callback():
                self._token_sink(delta)
        except WorkerAttemptError:
            return

    def admit_parallel_review(
        self, actions: tuple[ReviewDispatchAction, ...], *, cancelled: Callable[[], bool]
    ) -> ReviewExecutionPlan | None:
        """Recheck a consented review without holding session locks during qualification I/O."""
        with self._command_lock:
            self._await_command_locked()
            self._require_review_owner(cancelled)
            self._recover_pending_commit_locked()
            current = workflow_run(self.replay_events())
            review = current.research_review if current is not None else None
            if review is None or review.parallel_plan is None:
                return None
            if review.status != "pending" or review.parallel_dispatch:
                raise ValueError("Parallel review was already admitted or has ended")
            evaluator = self._workflow_evaluator
            if evaluator is None or current is None:
                raise ValueError("Parallel review evidence is unavailable")
            plan = review.parallel_plan
            prepared = WorkflowRun.model_validate(
                {
                    **current.model_dump(),
                    "revision": plan.scope.revision,
                    "research_review": None,
                    "parallel_review_plan": plan,
                }
            )
        now = datetime.fromisoformat(self.clock())
        snapshot = evaluator.prepare_review(current.binding, current.stage_id)
        refreshed = validate_parallel_review_plan(
            evaluator.prepare_parallel_review(prepared, session_id=self.store.session_id, now=now),
            prepared,
            snapshot,
            session_id=self.store.session_id,
            now=now,
        )
        if refreshed.fingerprint != plan.fingerprint:
            raise ValueError("Parallel review qualification changed before dispatch")
        if evaluator.prepare_review(current.binding, current.stage_id) != snapshot:
            raise ValueError("Parallel review files changed during qualification")
        with self._command_lock:
            self._await_command_locked()
            self._require_review_owner(cancelled)
            if workflow_run(
                self.replay_events()
            ) != current or refreshed.valid_until <= datetime.fromisoformat(self.clock()):
                raise ValueError("Parallel review changed or was cancelled before dispatch")
            if reason := workflow_admission_reason(self, evaluator, None):
                raise ValueError(reason)
            event = record_parallel_review_admission(self, current, actions)
        self._event_sink((event,))
        return refreshed

    def _require_review_owner(self, cancelled: Callable[[], bool]) -> None:
        if cancelled() or not self.store.owns_writer:
            raise ValueError("Parallel review no longer owns an active session")

    def wait_for_idle(self, timeout: float = 0) -> bool:
        """Wait for final callbacks without taking the session command lock.

        This is an observation, not an ownership lease or permission to advance.
        A pending approval can be idle; lifecycle and evidence still decide next steps.
        """
        if not math.isfinite(timeout) or not 0 <= timeout <= 30:
            raise ValueError("Session idle timeout must be between zero and 30 seconds")
        return self.backend.wait_for_idle(timeout)

    def _handle_task(self, command: SessionCommand) -> tuple[SessionEvent, ...]:
        prompt_value = command.payload.get("prompt")
        if not isinstance(prompt_value, str) or not (prompt := prompt_value.strip()):
            return (
                self._record_event(
                    EventKind.ERROR_RECORDED,
                    {"command": _kind_value(command.kind), "reason": "prompt is required"},
                ),
            )
        user_event = self._record_event(
            EventKind.USER_MESSAGE_RECORDED,
            {
                "actor_id": command.actor_id,
                "command_id": command.command_id,
                "content": prompt,
            },
        )
        if (
            self._worker_request(
                lambda: self.backend.pending_action_group(session_id=command.session_id),
                stale=None,
            )
            is not None
        ):
            return (
                user_event,
                self._record_event(
                    EventKind.ERROR_RECORDED,
                    {
                        "command": _kind_value(command.kind),
                        "reason": "resolve the pending action before submitting another task",
                    },
                ),
            )
        authorized, authorization_events = self._authorize_backend(
            command,
            purpose=f"agent turn through {self.backend.backend_id}",
        )
        if not authorized:
            return (user_event, *authorization_events)
        stream = self._worker_request(
            lambda: self.backend.submit_turn(session_id=command.session_id, prompt=prompt),
            stale=_WORKER_STOPPED,
        )
        return (user_event, *authorization_events, *self._translate_backend_events(stream))

    def model_route_decision(self, *, decision_id: str, purpose: str) -> ModelCallDecision:
        """Evaluate the session policy for the backend's model route, as each model call does."""
        return self.policy.evaluate(
            endpoint=self.backend.model_endpoint,
            capability_tier=self.backend.capability_tier,
            credential_reference=self.backend.credential_reference,
            data_handling=self.model_data_handling,
            decision_id=decision_id,
            purpose=purpose,
        )

    def _authorize_backend(
        self,
        command: SessionCommand,
        *,
        purpose: str,
    ) -> tuple[bool, list[SessionEvent]]:
        """Authorize one backend operation that may continue model execution."""
        if reason := workflow_admission_reason(self, self._workflow_evaluator, command):
            return False, [
                self._record_event(
                    EventKind.ERROR_RECORDED,
                    {
                        "command": _kind_value(command.kind),
                        "reason": reason,
                        "affects_lifecycle": False,
                    },
                )
            ]
        configuration_error = self.backend.configuration_error
        if configuration_error is not None:
            return False, [
                self._record_event(
                    EventKind.ERROR_RECORDED,
                    {
                        "backend_id": self.backend.backend_id,
                        "reason": configuration_error,
                    },
                )
            ]
        decision = self.model_route_decision(
            decision_id=f"{command.command_id}-model-route", purpose=purpose
        )
        attestation = self.policy.attestation(
            decision=decision,
            record_id=f"{command.command_id}-attestation",
            session_id=command.session_id,
            occurred_at=self.clock(),
        )
        governing = {
            "action_review_mode": self._review_mode_locked(sandboxed=self._sandboxed_locked()),
            "policy_sha256": hashlib.sha256(
                self.policy_profile.model_dump_json().encode()
            ).hexdigest(),
        }
        changes = self._governing_change_events_locked(governing)
        policy_event = self._record_event(
            EventKind.MODEL_CALL_DECISION_RECORDED,
            {
                "decision": decision.model_dump(mode="json"),
                "attestation": attestation.model_dump(mode="json"),
                "model_profile": {
                    "backend_id": self.backend.backend_id,
                    "profile_id": self.backend.model_profile_id,
                    "capability_tier": self.backend.capability_tier,
                    "reasoning_effort": self.backend.reasoning_effort,
                    **governing,
                    "data_handling": (
                        None
                        if self.model_data_handling is None
                        else cast(
                            dict[str, JsonValue], self.model_data_handling.model_dump(mode="json")
                        )
                    ),
                },
            },
        )
        if decision.decision != "allow":
            return False, [
                *changes,
                policy_event,
                self._record_event(
                    EventKind.ERROR_RECORDED,
                    {
                        "command": _kind_value(command.kind),
                        "reason": "active model profile is denied by platform policy",
                    },
                ),
            ]
        return True, [*changes, policy_event]

    def _governing_change_events_locked(self, governing: dict[str, str]) -> list[SessionEvent]:
        """Journal a policy or review-mode change since this session's last model dispatch.

        A manifest or preference change made by any interface or process is recorded
        before the next dispatch it governs, including across gateway restarts.
        """
        previous = next(
            (
                event.payload.get("model_profile")
                for event in reversed(self.replay_events())
                if event.kind == EventKind.MODEL_CALL_DECISION_RECORDED
            ),
            None,
        )
        if (
            not isinstance(previous, dict)
            or "policy_sha256" not in previous
            or all(previous.get(name) == value for name, value in governing.items())
        ):
            return []
        return [
            self._record_event(
                EventKind.POLICY_DECISION_RECORDED,
                {
                    "change": "governing-settings",
                    "policy_profile_id": self.policy_profile.policy_id,
                    **governing,
                    "previous_policy_sha256": previous.get("policy_sha256"),
                    "previous_action_review_mode": previous.get("action_review_mode"),
                },
            )
        ]

    def _handle_action_decision(
        self, command: SessionCommand, *, automatic: bool = False
    ) -> tuple[SessionEvent, ...]:
        target_type = str(command.payload.get("target_type", "action-set"))
        if target_type != "action-set":
            return (
                self._record_event(
                    EventKind.ERROR_RECORDED,
                    {
                        "command": _kind_value(command.kind),
                        "reason": (
                            "interactive approval is supported only for the complete pending "
                            "action set"
                        ),
                    },
                ),
            )
        action_group_id = str(command.payload.get("target_id", ""))
        if not action_group_id:
            return (
                self._record_event(
                    EventKind.ERROR_RECORDED,
                    {"command": _kind_value(command.kind), "reason": "target_id is required"},
                ),
            )
        release = next(
            (
                record
                for record in external_result_records(self.replay_events()).values()
                if record.proposal.group_id == action_group_id and not automatic
            ),
            None,
        )
        if release is not None:
            return decide_external_result(self, command, release)
        outside = next(
            (
                record
                for record in external_action_records(self.replay_events()).values()
                if record.proposal.group_id == action_group_id and not automatic
            ),
            None,
        )
        if outside is not None:
            return decide_external_action(self, command, outside)
        approved = _kind_value(command.kind) == CommandKind.APPROVE.value
        pending_group = self._worker_request(
            lambda: self.backend.pending_action_group(session_id=command.session_id), stale=None
        )
        if pending_group is None or pending_group.group_id != action_group_id:
            return (
                self._record_event(
                    EventKind.ERROR_RECORDED,
                    {
                        "command": _kind_value(command.kind),
                        "reason": (f"no matching pending action group: {action_group_id}"),
                    },
                ),
            )
        if not self._pending_proposal_is_durable(pending_group):
            return (
                self._record_event(
                    EventKind.ERROR_RECORDED,
                    {
                        "command": _kind_value(command.kind),
                        "reason": "the complete action proposal is not yet durably published",
                        "affects_lifecycle": False,
                    },
                ),
            )
        if self._approval_handed_over(pending_group.group_id):
            # The backend may have run part of a set it received, even if a reloaded
            # conversation shows it as pending again, so neither decision applies to it.
            return (
                self._record_event(
                    EventKind.ERROR_RECORDED,
                    {
                        "command": _kind_value(command.kind),
                        "reason": (
                            "the action set was already approved and may have run; it is never "
                            "sent again or recorded as rejected"
                        ),
                        "group_id": pending_group.group_id,
                        "affects_lifecycle": False,
                    },
                ),
            )
        automatic_decision = self._automatic_review_locked(pending_group) if automatic else None
        review = (
            automatic_decision
            if isinstance(automatic_decision, AutomaticReview) and approved
            else None
        )
        refusal = (
            automatic_decision
            if isinstance(automatic_decision, ViewRefusal)
            else None
            if automatic
            else view_refusal(pending_group, self.replay_events())
        )
        events: list[SessionEvent] = []
        if refusal is not None:
            # A set with a refused view never runs, whoever decides it; the agent receives
            # the refusal in place of a result.
            approved = False
            if automatic:
                # The gateway's own refusal of a malformed view lets the agent repair it in a
                # continued run, authorized like a resumed turn before the refusal is sent.
                refusal = view_repair(refusal, self.replay_events())
                if (
                    refusal.repair is not None
                    and self.backend.continuation_requires_model_authorization
                ):
                    authorized, authorization_events = self._authorize_backend(
                        command, purpose=f"view repair through {self.backend.backend_id}"
                    )
                    events.extend(authorization_events)
                    if not authorized:
                        refusal = replace(refusal, repair=None)
        if automatic and review is None and refusal is None:
            return (
                self._record_event(
                    EventKind.ERROR_RECORDED,
                    {
                        "command": _kind_value(command.kind),
                        "reason": "the pending action group requires researcher review",
                        "affects_lifecycle": False,
                    },
                ),
            )
        if approved and self.backend.continuation_requires_model_authorization:
            authorized, authorization_events = self._authorize_backend(
                command,
                purpose=f"approved action continuation through {self.backend.backend_id}",
            )
            events.extend(authorization_events)
            if not authorized:
                return tuple(events)
        decision = "approved" if approved else "denied"
        if approved and self._workflow_evaluator is not None:
            current = workflow_run(self.replay_events())
            if current is not None:
                recorded = reproduction_records(
                    self.replay_events(), run_id=current.run_id, stage_id=current.stage_id
                )
                if not any(record.group_id == pending_group.group_id for _, record in recorded):
                    observation = prepare_reproduction(
                        current,
                        session_id=command.session_id,
                        group=pending_group,
                        inspector=self._workflow_evaluator,
                        approval_command_id=command.command_id,
                    )
                    if observation is not None:
                        events.append(self._record_reproduction(observation))
        events.append(
            self._record_event(
                EventKind.APPROVAL_RECORDED,
                {
                    "command_id": command.command_id,
                    "actor_id": command.actor_id,
                    "group_id": pending_group.group_id,
                    "decision": decision,
                    "dispatch_journaled": True,
                    **({"review": {"mode": review.mode, "rule": review.rule}} if review else {}),
                    **({"refusal": refusal.payload()} if refusal else {}),
                    **self._evidence_policy(),
                    "tool_call_ids": [action.tool_call_id for action in pending_group.actions],
                },
            )
        )
        events.extend(self._checkpoint_boundary(events[-1]))
        if approved:
            events.append(
                self._record_dispatch_started(
                    command.command_id,
                    pending_group.group_id,
                    tuple(action.tool_call_id for action in pending_group.actions),
                )
            )
        backend_events = self._worker_request(
            lambda: self.backend.resolve_confirmation(
                session_id=command.session_id,
                action_group_id=action_group_id,
                approved=approved,
                **({} if refusal is None else {"reason": refusal.text}),
            ),
            stale=_WORKER_STOPPED,
        )
        refused, translated = self._translate_confirmation_result(
            backend_events, command_id=command.command_id, group_id=pending_group.group_id
        )
        events.extend(translated)
        resolved = not refused and _backend_confirmation_resolved(
            backend_events,
            group_id=pending_group.group_id,
            tool_call_ids=tuple(action.tool_call_id for action in pending_group.actions),
            approved=approved,
        )
        if (
            not refused
            and not resolved
            and not _approval_failed(
                self.replay_events(), command.command_id, pending_group.group_id
            )
        ):
            events.append(
                self._record_event(
                    EventKind.ERROR_RECORDED,
                    {
                        "backend_id": self.backend.backend_id,
                        "code": BackendErrorCode.ACTION_OUTCOME_UNKNOWN.value,
                        "reason": backend_error_message(BackendErrorCode.ACTION_OUTCOME_UNKNOWN),
                        "command_id": command.command_id,
                        "group_id": pending_group.group_id,
                        "tool_call_ids": [action.tool_call_id for action in pending_group.actions],
                    },
                )
            )
        if resolved and refusal is not None and refusal.repair is not None:
            events.extend(self._continue_view_repair(command, pending_group.group_id))
        return tuple(events)

    def _continue_view_repair(self, command: SessionCommand, group_id: str) -> list[SessionEvent]:
        """Continue the agent's run after the refusal of a view reached it.

        The refusal stays delivered whatever happens here: a continuation that fails is
        recorded as an error of the refusal's command that leaves the session's state as
        it was, and the turn ends. A failure that cannot be recorded is logged.
        """

        def failed(reason: str, error: BackendErrorEvent | None = None) -> SessionEvent:
            return self._record_event(
                EventKind.ERROR_RECORDED,
                {
                    "backend_id": self.backend.backend_id,
                    "command": _kind_value(command.kind),
                    "command_id": command.command_id,
                    "group_id": group_id,
                    **({} if error is None else {"code": error.error_code.value}),
                    **(
                        {}
                        if error is None or error.source_event_id is None
                        else {"source_event_id": error.source_event_id}
                    ),
                    "reason": reason,
                    "affects_lifecycle": False,
                },
            )

        try:
            backend_events = self._worker_request(
                lambda: self.backend.resume(session_id=command.session_id),
                stale=_WORKER_STOPPED,
            )
            # A fatal error, or an earlier outcome that is unknown, keeps its ordinary
            # meaning; only an error that ends the continuation alone is bound to the
            # refusal's command.
            bound = [
                event
                for event in backend_events
                if isinstance(event, BackendErrorEvent)
                and not backend_error_is_fatal(event.error_code.value)
                and event.error_code != BackendErrorCode.ACTION_OUTCOME_UNKNOWN
            ]
            events = self._translate_backend_events(
                tuple(event for event in backend_events if event not in bound)
            )
            if bound:
                events.append(failed(backend_error_message(bound[0].error_code), bound[0]))
            return events
        except Exception as error:
            try:
                return [failed("the run did not continue after the refused view")]
            except Exception:
                _LOGGER.warning(
                    "the continuation after a refused view failed and was not recorded: %s",
                    type(error).__name__,
                )
                return []

    def _record_presented_view(self, tool_call_id: str) -> tuple[SessionEvent, ...]:
        """Record the view of a ``present_view`` call that ran, from its reviewed arguments.

        Its action set passed the view profile and limits before it was decided, so a
        refusal here leaves no view, as one before the decision would. A view already
        recorded for the call is not recorded again.
        """
        events = self.replay_events()
        if any(
            event.kind == EventKind.VIEW_PRESENTED
            and event.payload.get("tool_call_id") == tool_call_id
            for event in events
        ):
            return ()
        proposal = next(
            (
                event
                for event in events
                if event.kind == EventKind.TOOL_CALL_PROPOSED
                and event.payload.get("tool_call_id") == tool_call_id
            ),
            None,
        )
        arguments = None if proposal is None else proposal.payload.get("arguments")
        if not isinstance(arguments, dict):
            return ()
        try:
            record = agent_view(arguments)
        except ValueError:
            return ()
        return (
            self._record_event(
                EventKind.VIEW_PRESENTED, presented_view_payload(tool_call_id, record)
            ),
        )

    def _translate_confirmation_result(
        self, stream: tuple[BackendEvent, ...], *, command_id: str, group_id: str
    ) -> tuple[bool, list[SessionEvent]]:
        if (
            len(stream) == 1
            and isinstance(stream[0], BackendErrorEvent)
            and stream[0].approval_preflight_refused
        ):
            code = stream[0].error_code
            return True, [
                self._record_event(
                    EventKind.ERROR_RECORDED,
                    {
                        "backend_id": self.backend.backend_id,
                        "code": code.value,
                        "reason": backend_error_message(code),
                        "command_id": command_id,
                        "group_id": group_id,
                        "approval_preflight_refused": True,
                    },
                )
            ]
        return False, self._translate_backend_events(stream)

    def _pending_proposal_is_durable(self, group: PendingActionGroup) -> bool:
        expected = {
            action.tool_call_id: (
                action.kind,
                _proposal_identity(action.action_id, action.tool_name, action.arguments),
            )
            for action in group.actions
        }
        if len(expected) != len(group.actions):
            return False
        proposals: dict[str, tuple[JsonValue, str]] = {}
        requests: dict[str, tuple[JsonValue, str]] = {}
        for event in self.replay_events():
            payload = event.payload
            if event.kind == EventKind.TOOL_CALL_PROPOSED:
                target = proposals
            elif event.kind == EventKind.CONFIRMATION_REQUESTED:
                request = payload.get("request")
                if not isinstance(request, dict) or request.get("group_id") != group.group_id:
                    continue
                payload = request
                target = requests
            else:
                continue
            identity = payload.get("tool_call_id")
            if isinstance(identity, str) and identity in expected:
                target[identity] = (
                    payload.get("kind"),
                    _proposal_identity(
                        payload.get("action_id"), payload.get("tool_name"), payload.get("arguments")
                    ),
                )
        return proposals == expected and requests == expected

    def _translate_backend_events(
        self, stream: tuple[BackendEvent, ...], *, live: bool = True
    ) -> list[SessionEvent]:
        translated: list[SessionEvent] = []
        execution_settled = False
        known_source_event_ids = self._known_source_event_ids_locked()
        ledger: _ProposalLedger | None = None
        # A read of complete reports waits for these records, never for the settlements
        # below, which run the workflow evaluator.
        with self._report_lock:
            for event in stream:
                if isinstance(event, BackendExecutionSettledEvent):
                    execution_settled = live
                    continue
                source_event_id = event.source_event_id
                if (
                    isinstance(event, BackendLifecycleEvent)
                    and event.deferred_start_source_event_id is not None
                    and source_event_id in known_source_event_ids
                ):
                    source_event_id = event.deferred_start_source_event_id
                if (
                    not isinstance(event, BackendToolCallEvent)
                    and source_event_id is not None
                    and source_event_id in known_source_event_ids
                ):
                    continue
                source_payload: dict[str, JsonValue] = (
                    {"source_event_id": source_event_id} if source_event_id is not None else {}
                )
                if self._reserved_external_event(event):
                    # Retaining the source identity records the rejection once, not on every replay.
                    translated.append(
                        self._record_event(
                            EventKind.ERROR_RECORDED,
                            {
                                "reason": "worker event selected an outside operation identity",
                                "affects_lifecycle": False,
                                **source_payload,
                            },
                        )
                    )
                    continue
                if isinstance(event, BackendAgentMessageEvent):
                    translated.append(
                        self._record_event(
                            EventKind.AGENT_MESSAGE_EMITTED,
                            {
                                "content": event.message,
                                **(
                                    {"outcome_status": event.outcome_status}
                                    if event.outcome_status
                                    else {}
                                ),
                                **source_payload,
                            },
                        )
                    )
                elif isinstance(event, BackendToolCallEvent):
                    tool_call = event.tool_call
                    ledger = ledger or self._proposal_ledger()
                    if ledger.is_interrupted(tool_call.tool_call_id, tool_call.action_id):
                        continue
                    identity = _proposal_identity(
                        tool_call.action_id, tool_call.tool_name, tool_call.arguments
                    )
                    recorded = ledger.proposals.get(tool_call.tool_call_id)
                    if recorded == identity:
                        continue  # A redelivery of the recorded proposal.
                    if tool_call.tool_call_id in ledger.refused:
                        break
                    if recorded is not None:
                        # A second proposal under a used identity contradicts the reviewed
                        # history; the worker is not trusted further and the turn's outcome
                        # is unknown.
                        if self._worker_lease is not None:
                            self._worker_lease.fence()
                        ledger.refused.add(tool_call.tool_call_id)
                        code = BackendErrorCode.AGENT_OUTCOME_UNKNOWN
                        translated.append(
                            self._record_event(
                                EventKind.ERROR_RECORDED,
                                {
                                    "backend_id": self.backend.backend_id,
                                    "code": code.value,
                                    "reason": (
                                        "The agent proposed an action under an identity it "
                                        f"already used. {backend_error_message(code)}"
                                    ),
                                    "tool_call_id": tool_call.tool_call_id,
                                    **(
                                        source_payload
                                        if event.source_event_id not in known_source_event_ids
                                        else {}
                                    ),
                                },
                            )
                        )
                        break
                    if event.source_event_id in known_source_event_ids:
                        continue
                    ledger.proposals[tool_call.tool_call_id] = identity
                    ledger.action_fields[tool_call.tool_call_id] = (
                        tool_call.action_id,
                        tool_call.tool_name,
                    )
                    if tool_call.action_id is not None:
                        ledger.call_by_action[tool_call.action_id] = tool_call.tool_call_id
                    translated.append(
                        self._record_event(
                            EventKind.TOOL_CALL_PROPOSED,
                            {
                                "tool_call_id": tool_call.tool_call_id,
                                "action_id": tool_call.action_id,
                                "tool_name": tool_call.tool_name,
                                "kind": tool_call.kind,
                                "risk": tool_call.risk,
                                "summary": tool_call.summary,
                                "arguments": tool_call.arguments,
                                "affected_paths": list(tool_call.affected_paths),
                                "project_path": tool_call.project_path,
                                "specialist_label": tool_call.specialist_label,
                                "specialist_capability": tool_call.specialist_capability,
                                "review_class": tool_call.review_class,
                                **source_payload,
                            },
                        )
                    )
                elif isinstance(event, BackendConfirmationRequestEvent):
                    tool_call = event.tool_call
                    ledger = ledger or self._proposal_ledger()
                    if ledger.blocks_reports(tool_call.tool_call_id, tool_call.action_id):
                        continue
                    ledger.groups[tool_call.tool_call_id] = event.action_group_id
                    translated.append(self._record_confirmation_request(event))
                elif isinstance(event, BackendConfirmationResolutionEvent):
                    tool_call = event.tool_call
                    ledger = ledger or self._proposal_ledger()
                    if ledger.blocks_reports(tool_call.tool_call_id, tool_call.action_id):
                        continue
                    recorded_group = ledger.groups.get(tool_call.tool_call_id)
                    if (
                        ledger.proposals.get(tool_call.tool_call_id)
                        != _proposal_identity(
                            tool_call.action_id, tool_call.tool_name, tool_call.arguments
                        )
                        or (
                            (event.approved or recorded_group is not None)
                            and recorded_group != event.action_group_id
                        )
                        or (
                            event.approved
                            and not approval_authorizes_action(
                                self.replay_events(), event.action_group_id, tool_call.tool_call_id
                            )
                        )
                    ):
                        # Only a recorded decision approves an action; a backend that reports
                        # execution without one has left review and is not trusted further.
                        ledger.refused.add(tool_call.tool_call_id)
                        translated.append(
                            self._record_unauthorized_action_report(
                                tool_call.tool_call_id, event.action_group_id, source_payload
                            )
                        )
                        continue
                    translated.append(
                        self._record_event(
                            EventKind.CONFIRMATION_RESOLVED,
                            {
                                "tool_call_id": tool_call.tool_call_id,
                                "group_id": event.action_group_id,
                                "decision": "approved" if event.approved else "denied",
                                **source_payload,
                            },
                        )
                    )
                elif isinstance(event, BackendToolExecutionEvent):
                    execution = event.tool_execution
                    ledger = ledger or self._proposal_ledger()
                    if ledger.blocks_reports(execution.tool_call_id, execution.action_id):
                        continue
                    group_id = ledger.groups.get(execution.tool_call_id)
                    fields = ledger.action_fields.get(execution.tool_call_id)
                    if (
                        fields is not None and fields != (execution.action_id, execution.tool_name)
                    ) or (
                        group_id is not None
                        and not approval_authorizes_action(
                            self.replay_events(), group_id, execution.tool_call_id
                        )
                    ):
                        ledger.refused.add(execution.tool_call_id)
                        translated.append(
                            self._record_unauthorized_action_report(
                                execution.tool_call_id, group_id, source_payload
                            )
                        )
                        continue
                    if execution.tool_name == PRESENT_VIEW_TOOL and execution.exit_code == 0:
                        # The view comes first, so a stop before the execution record leaves a
                        # redelivered report that finds the view and records only the execution.
                        translated.extend(self._record_presented_view(execution.tool_call_id))
                    translated.append(
                        self._record_event(
                            EventKind.TOOL_EXECUTION_RECORDED,
                            {
                                "backend_id": self.backend.backend_id,
                                "tool_call_id": execution.tool_call_id,
                                "action_id": execution.action_id,
                                "tool_name": execution.tool_name,
                                "exit_code": execution.exit_code,
                                "summary": execution.summary,
                                "result": execution.result,
                                "result_truncated": execution.result_truncated,
                                "working_directory": execution.working_directory,
                                **source_payload,
                            },
                        )
                    )
                    if live and self._workflow_evaluator is not None:
                        current = workflow_run(self.replay_events())
                        if current is not None:
                            observation = observe_reproduction(
                                current,
                                events=self.replay_events(),
                                execution=translated[-1],
                                inspector=self._workflow_evaluator,
                            )
                            if observation is not None:
                                translated.append(self._record_reproduction(observation))
                elif isinstance(event, BackendLifecycleEvent):
                    translated.append(
                        self._record_event(
                            EventKind.AGENT_LIFECYCLE_UPDATED,
                            {"status": event.lifecycle.value, **source_payload},
                        )
                    )
                elif isinstance(event, BackendTaskPlanEvent):
                    ledger = ledger or self._proposal_ledger()
                    if self._untrusted_action_update(ledger, event.originating_action_id):
                        continue
                    translated.append(
                        self._record_event(
                            EventKind.TASK_PLAN_UPDATED,
                            {
                                "tasks": [
                                    {
                                        "title": task.title,
                                        "status": task.status.value,
                                    }
                                    for task in event.tasks
                                ],
                                **(
                                    {"originating_action_id": event.originating_action_id}
                                    if event.originating_action_id
                                    else {}
                                ),
                                **source_payload,
                            },
                        )
                    )
                elif isinstance(event, BackendUsageEvent):
                    usage = event.usage
                    translated.append(
                        self._record_event(
                            EventKind.MODEL_USAGE_UPDATED,
                            {
                                "usage": {
                                    "usage_id": usage.usage_id,
                                    "model_name": usage.model_name,
                                    "call_count": usage.call_count,
                                    "prompt_tokens": usage.prompt_tokens,
                                    "completion_tokens": usage.completion_tokens,
                                    "cache_read_tokens": usage.cache_read_tokens,
                                    "cache_write_tokens": usage.cache_write_tokens,
                                    "reasoning_tokens": usage.reasoning_tokens,
                                    "context_window": usage.context_window,
                                    "accumulated_cost": usage.accumulated_cost,
                                },
                                **source_payload,
                            },
                        )
                    )
                elif isinstance(event, BackendSubagentEvent):
                    subagent = event.subagent
                    ledger = ledger or self._proposal_ledger()
                    if self._untrusted_action_update(
                        ledger,
                        subagent.parent_action_id,
                        require_approval=subagent.status != BackendSubagentStatus.PROPOSED,
                    ):
                        continue
                    translated.append(
                        self._record_event(
                            EventKind.SUBAGENT_UPDATED,
                            {
                                "subagent": {
                                    "invocation_id": subagent.invocation_id,
                                    "task_id": subagent.task_id,
                                    "agent_name": subagent.agent_name,
                                    "role_label": subagent.role_label,
                                    "status": subagent.status.value,
                                    "parent_session_id": subagent.parent_session_id,
                                    "parent_action_id": subagent.parent_action_id,
                                    **(
                                        {
                                            "native_execution": (
                                                subagent.native_execution.model_dump(mode="json")
                                            )
                                        }
                                        if subagent.native_execution is not None
                                        else {}
                                    ),
                                    **(
                                        {
                                            "review_proposals": (
                                                subagent.review_proposals.model_dump(mode="json")
                                            )
                                        }
                                        if subagent.review_proposals is not None
                                        else {}
                                    ),
                                },
                                **source_payload,
                            },
                        )
                    )
                elif isinstance(event, BackendErrorEvent):
                    approval: dict[str, JsonValue] = {}
                    if (
                        event.error_code == BackendErrorCode.ACTION_OUTCOME_UNKNOWN
                        and event.action_id
                        and not event.approval_preflight_refused
                    ):
                        ledger = ledger or self._proposal_ledger()
                        if ledger.call_by_action.get(event.action_id) in ledger.interrupted:
                            continue
                        journal = self.replay_events()
                        approval = _interrupted_action_approval(journal, event.action_id)
                    translated.append(
                        self._record_event(
                            EventKind.ERROR_RECORDED,
                            {
                                "backend_id": self.backend.backend_id,
                                "code": event.error_code.value,
                                "reason": backend_error_message(event.error_code),
                                **approval,
                                **source_payload,
                            },
                        )
                    )
                    if ledger is not None and isinstance(call := approval.get("tool_call_id"), str):
                        ledger.interrupted.add(call)
                else:
                    assert_never(event)
        translated.extend(
            settle_workflow_review(
                self, self._workflow_evaluator, execution_settled=execution_settled
            )
        )
        translated.extend(
            settle_workflow_correction(
                self,
                self._workflow_evaluator,
                execution_settled=execution_settled,
                live=live,
            )
        )
        return translated

    def _record_confirmation_request(
        self,
        event: BackendConfirmationRequestEvent,
    ) -> SessionEvent:
        tool_call = event.tool_call
        request = ConfirmationRequest(
            request_id=f"{tool_call.tool_call_id}-confirm",
            session_id=self.store.session_id,
            tool_call_id=tool_call.tool_call_id,
            tool_name=tool_call.tool_name,
            risk=tool_call.risk,
            summary=tool_call.summary,
            arguments=tool_call.arguments,
        )
        request_payload = request.model_dump(mode="json")
        request_payload["group_id"] = event.action_group_id
        request_payload["action_id"] = tool_call.action_id
        request_payload["kind"] = tool_call.kind
        request_payload["affected_paths"] = list(tool_call.affected_paths)
        request_payload["project_path"] = tool_call.project_path
        request_payload["review_class"] = tool_call.review_class
        if event.source_event_id is not None:
            request_payload["source_event_id"] = event.source_event_id
        return self._record_event(
            EventKind.CONFIRMATION_REQUESTED,
            {
                "request": request_payload,
                **(
                    {"source_event_id": event.source_event_id}
                    if event.source_event_id is not None
                    else {}
                ),
            },
        )

    def _accept_backend_events(
        self,
        stream: tuple[BackendEvent, ...],
        *,
        progress: bool = False,
        lease: WorkerAttemptLease | None = None,
    ) -> bool:
        """Persist backend events, deferring progress while a command owns the journal."""
        if not stream:
            return True
        if not self._command_lock.acquire(blocking=not progress):
            return False
        try:
            if progress:
                if self._command_thread is not None:
                    return False
                if lease is None:
                    if self._worker_attempt_created:
                        return False
                elif lease is not self._worker_lease or not lease.active:
                    return False
            self._await_command_locked()
            if self._closed or (self._worker_lease is not None and not self._worker_lease.active):
                return False
            self.store.acquire_writer()
            self._recover_pending_commit_locked()
            if self._worker_admission_error_locked() is not None or (
                # A session with a worker record journals callbacks only under a live lease.
                self._worker_record is not None and self._worker_lease is None
            ):
                return False
            with self._command_running():
                translated = self._translate_backend_events(stream)
                events = (*translated, *self._review_automatically_locked(translated))
        finally:
            self._command_lock.release()
        if events:
            if progress:
                self._notify_progress(events)
            else:
                self._event_sink(events)
        return True

    def pending_progress_events(self) -> tuple[SessionEvent, ...]:
        """Return committed progress whose observer may not have received it yet."""
        with self._progress_notification_lock:
            return (*self._delivering_progress, *self._progress_notifications)

    def _notify_progress(self, events: tuple[SessionEvent, ...]) -> None:
        """Notify observers of committed events without delaying the native run."""
        with self._progress_notification_lock:
            self._progress_notifications.extend(events)
            if not self._notifying_progress:
                self._notifying_progress = True
                notifier = Thread(
                    target=self._deliver_progress_notifications,
                    name="heartwood-progress-notifications",
                    daemon=True,
                )
                try:
                    notifier.start()
                except BaseException:
                    self._notifying_progress = False
                    raise

    def _deliver_progress_notifications(self) -> None:
        while True:
            with self._progress_notification_lock:
                self._delivering_progress = ()
                if not self._progress_notifications:
                    self._notifying_progress = False
                    return
                events = tuple(self._progress_notifications)
                self._progress_notifications.clear()
                self._delivering_progress = events
            # Events are already committed. A reader can recover them by replay.
            with suppress(Exception):
                self._event_sink(events)

    def _proposal_ledger(self) -> _ProposalLedger:
        """Return recorded proposals and the action identities closed to later reports."""
        ledger = _ProposalLedger()
        events = self.replay_events()
        for index, event in enumerate(events):
            payload = event.payload
            if (
                event.kind == EventKind.ERROR_RECORDED
                and payload.get("code") == BackendErrorCode.ACTION_OUTCOME_UNKNOWN
            ):
                ledger.interrupted.update(_interrupted_approval_calls(events[:index], payload))
            if event.kind == EventKind.CONFIRMATION_REQUESTED:
                request = payload.get("request")
                if (
                    isinstance(request, dict)
                    and isinstance((call := request.get("tool_call_id")), str)
                    and isinstance((group := request.get("group_id")), str)
                ):
                    ledger.groups[call] = group
            identity = payload.get("tool_call_id")
            if not isinstance(identity, str):
                continue
            if event.kind == EventKind.TOOL_CALL_PROPOSED:
                action_id = payload.get("action_id")
                ledger.action_fields.setdefault(identity, (action_id, payload.get("tool_name")))
                if isinstance(action_id, str):
                    ledger.call_by_action.setdefault(action_id, identity)
                ledger.proposals.setdefault(
                    identity,
                    _proposal_identity(
                        payload.get("action_id"), payload.get("tool_name"), payload.get("arguments")
                    ),
                )
            elif (
                event.kind == EventKind.ERROR_RECORDED
                and payload.get("code") == BackendErrorCode.AGENT_OUTCOME_UNKNOWN
            ):
                ledger.refused.add(identity)
        return ledger

    def _untrusted_action_update(
        self, ledger: _ProposalLedger, action_id: str | None, *, require_approval: bool = True
    ) -> bool:
        if action_id is None:
            return False
        call = ledger.call_by_action.get(action_id, action_id)
        group = ledger.groups.get(call)
        return ledger.blocks_reports(call) or (
            require_approval
            and group is not None
            and not approval_authorizes_action(self.replay_events(), group, call)
        )

    def _record_unauthorized_action_report(
        self, tool_call_id: str, group_id: str | None, source_payload: dict[str, JsonValue]
    ) -> SessionEvent:
        if self._worker_lease is not None:
            self._worker_lease.fence()
        return self._record_event(
            EventKind.ERROR_RECORDED,
            {
                "code": BackendErrorCode.AGENT_OUTCOME_UNKNOWN.value,
                "reason": "action execution conflicts with its recorded proposal or approval",
                "tool_call_id": tool_call_id,
                "group_id": group_id,
                **source_payload,
            },
        )

    def _known_source_event_ids_locked(self) -> set[str]:
        if (
            self._known_source_event_ids is None
            or self._journal_writer_identity != self.store.writer_identity
        ):
            events = self.replay_events()
            self._known_source_event_ids = set(_source_event_ids(events))
            self._worker_record = current_worker_attempt(events)
            self._journal_writer_identity = self.store.writer_identity
        return self._known_source_event_ids

    def _recover_pending_commit_locked(self) -> None:
        if self.store.recover_pending_commit():
            self._known_source_event_ids = None
            self._known_source_event_ids_locked()

    def _has_failed_approval_recovery_locked(self) -> bool:
        unresolved_command_ids = self.store.unresolved_command_ids()
        if not unresolved_command_ids:
            return False
        events = self.replay_events()
        for command_id in unresolved_command_ids:
            record = self.store.command_record(command_id)
            if record is None:
                raise SessionRecoveryError(f"missing command receipt for {command_id}")
            intent = _approval_intent(events, record)
            if intent is not None and _approval_failed(events, intent.command_id, intent.group_id):
                return True
        return False

    def _recover_external_approvals_locked(
        self, command: SessionCommand | None = None, *, dispatch_refusal: str | None = None
    ) -> tuple[SessionEvent, ...]:
        """Resume only proven pre-dispatch decisions; never repeat uncertain effects.

        Only the exact retry of the original approval, given as the command being
        handled, resumes its authorization; reads and every other command leave it
        undispatched. An authorization that outlived its validity is recorded as
        expired instead of blocking the session.
        """
        unresolved = self.store.unresolved_command_ids()
        if not unresolved:
            return ()
        recovered: list[SessionEvent] = []
        events = self.replay_events()
        outside: list[ExternalActionRecord | ExternalResultRecord] = [
            *external_action_records(events).values(),
            *external_result_records(events).values(),
        ]
        for command_id in unresolved:
            decided = next(
                (
                    item
                    for item in outside
                    if any(
                        decision is not None and decision.command_id == command_id
                        for decision in (item.decision, item.withdrawal)
                    )
                ),
                None,
            )
            if decided is None:
                continue
            _, digest = self._external_command_receipt(command_id)
            if (
                decided.phase == "authorized"
                and external_now(self.clock) >= decided.proposal.expires_at
            ):
                boundary = close_external(self, decided, "expired")
                recovered.extend((boundary, *self._checkpoint_boundary(boundary)))
            elif decided.phase == "authorized":
                if (
                    command is None
                    or command.command_id != command_id
                    or _command_hash(command) != digest
                    or self._worker_admission_error_locked() is not None
                ):
                    continue
                if dispatch_refusal is not None:
                    raise SessionRecoveryError(dispatch_refusal)
                assert decided.decision is not None
                decision = decided.decision
                # The command receipt remains authoritative. This envelope is used only
                # to repeat live authorization checks for its retained decision.
                retained = SessionCommand(
                    session_id=self.store.session_id,
                    command_id=decision.command_id,
                    actor_id=decision.actor_id,
                    kind=CommandKind.APPROVE,
                    created_at=decision.decided_at.isoformat(),
                    payload={"target_type": "action-set", "target_id": decided.proposal.group_id},
                )
                current: ExternalActionRecord | ExternalResultRecord
                if isinstance(decided, ExternalActionRecord):
                    recovered.extend(decide_external_action(self, retained, decided))
                    current = external_action_records(self.replay_events())[
                        decided.proposal.operation_id
                    ]
                else:
                    recovered.extend(decide_external_result(self, retained, decided))
                    current = external_result_records(self.replay_events())[
                        decided.proposal.release_id
                    ]
                if current.phase == "authorized":
                    raise SessionRecoveryError(
                        "Retained outside authorization cannot dispatch under current policy"
                    )
            elif decided.phase in {"denied", "expired", "withdrawn"}:
                recovered.extend(
                    self._checkpoint_boundary(external_decision_boundary(self, decided))
                )
            self._complete_external_command(command_id)

        return tuple(recovered)

    def _recover_approval_commands_locked(
        self,
        command: SessionCommand | None = None,
        *,
        journal_only: bool = False,
        dispatch_refusal: str | None = None,
    ) -> tuple[SessionEvent, ...]:
        """Finish approvals whose retained state makes recovery unambiguous."""
        recovered = (
            []
            if journal_only
            else list(
                self._recover_external_approvals_locked(command, dispatch_refusal=dispatch_refusal)
            )
        )
        self._known_source_event_ids_locked()
        for command_id in self.store.unresolved_command_ids():
            events = self.replay_events()
            record = self.store.command_record(command_id)
            if record is None:
                raise SessionRecoveryError(f"missing command receipt for {command_id}")
            intent = _approval_intent(events, record)
            if intent is None:
                if not journal_only and _interrupted_press(events, command_id):
                    # A press sends nothing; its review was either recorded or not.
                    self._complete_external_command(command_id)
                continue
            if not _approval_intent_finished(events, intent):
                fatal_code = next(
                    (
                        code
                        for event in reversed(events)
                        if event.kind == EventKind.ERROR_RECORDED
                        and isinstance((code := event.payload.get("code")), str)
                        and backend_error_is_fatal(code)
                    ),
                    None,
                )
                worker_fenced = (
                    self._worker_lease is not None and not self._worker_lease.active
                ) or (
                    self._worker_record is not None
                    and self._worker_record.phase in {"fenced", "revoked"}
                )
                if fatal_code is not None or worker_fenced:
                    if intent.approved and (
                        not intent.dispatch_journaled
                        or _dispatch_started(events, intent.command_id)
                    ):
                        recovered.append(self._record_unknown_approval_outcome(intent))
                    else:
                        _, refusal = self._translate_confirmation_result(
                            (
                                BackendErrorEvent(
                                    error_code=(
                                        BackendErrorCode(fatal_code)
                                        if fatal_code is not None
                                        else BackendErrorCode.WORKER_STOPPED
                                    ),
                                    approval_preflight_refused=True,
                                ),
                            ),
                            command_id=intent.command_id,
                            group_id=intent.group_id,
                        )
                        recovered.extend(refusal)
                    events = self.replay_events()
            if not _approval_intent_finished(events, intent):
                if journal_only or self._worker_admission_error_locked() is not None:
                    continue
                pending_group = self._worker_request(
                    lambda: self.backend.pending_action_group(session_id=self.store.session_id),
                    stale=None,
                )
                matches = (
                    pending_group is not None
                    and pending_group.group_id == intent.group_id
                    and tuple(action.tool_call_id for action in pending_group.actions)
                    == intent.tool_call_ids
                )
                if intent.approved and (
                    not intent.dispatch_journaled or _dispatch_started(events, intent.command_id)
                ):
                    # A set the backend received can show as pending again after a restart
                    # although it ran, so it is never sent again or withdrawn. An approval
                    # journaled before dispatch records existed may have been sent as well.
                    recovered.append(self._record_unknown_approval_outcome(intent))
                elif (
                    matches
                    and pending_group is not None
                    and intent.command_id == f"automatic-review-{intent.group_id}"
                ):
                    # The rule is applied again under the mode and state now in force.
                    self._recover_automatic_review_locked(intent, pending_group, recovered)
                elif matches:
                    boundary = next(
                        event
                        for event in reversed(events)
                        if event.kind == EventKind.APPROVAL_RECORDED
                        and event.payload.get("command_id") == intent.command_id
                    )
                    recovered.extend(self._checkpoint_boundary(boundary))
                    if intent.approved:
                        recovered.append(
                            self._record_dispatch_started(
                                intent.command_id, intent.group_id, intent.tool_call_ids
                            )
                        )
                    # A refused view still reaches the agent as its refusal.
                    view_refused = ViewRefusal.from_payload(boundary.payload.get("refusal"))
                    backend_events = self._worker_request(
                        partial(
                            self.backend.resolve_confirmation,
                            session_id=self.store.session_id,
                            action_group_id=intent.group_id,
                            approved=intent.approved,
                            # The run is not continued here, so the text asks for no repair.
                            **(
                                {}
                                if view_refused is None
                                else {"reason": replace(view_refused, repair=None).text}
                            ),
                        ),
                        stale=_WORKER_STOPPED,
                    )
                    _, translated = self._translate_confirmation_result(
                        backend_events, command_id=intent.command_id, group_id=intent.group_id
                    )
                    recovered.extend(translated)
                else:
                    recovered.append(self._record_unknown_approval_outcome(intent))
                events = self.replay_events()
            if not _approval_intent_finished(events, intent):
                recovered.append(self._record_unknown_approval_outcome(intent))
                events = self.replay_events()
            if not _approval_intent_finished(events, intent):
                continue
            first_sequence = record.get("first_sequence")
            command_hash = record.get("command_hash")
            if not isinstance(first_sequence, int) or not isinstance(command_hash, str):
                raise SessionRecoveryError(f"accepted approval receipt is invalid for {command_id}")
            last_sequence = events[-1].sequence
            self.store.complete_command(
                command_id=command_id,
                command_hash=command_hash,
                first_sequence=first_sequence,
                last_sequence=last_sequence,
            )
        if not journal_only and not self._reappearance_checked:
            recovered.extend(self._record_reappeared_approval_locked())
        return tuple(recovered)

    def _record_reappeared_approval_locked(self) -> tuple[SessionEvent, ...]:
        """Record once that a set the backend shows as pending after it was sent may have run.

        A conversation reloaded after a stop during an approved step reports the state it
        last saved, which still shows the set as pending. The check ends with the first read
        of a readable conversation; a set this service sent can also look pending until its
        step starts and is not counted. A failed read or an unreadable conversation leaves
        the check for a later recovery, and the decision guard refuses a second decision on
        the set meanwhile. A session in an isolated worker is never checked: only the owner
        that launched its worker reads the worker's conversation, and a replacement worker
        starts with an empty one.
        """
        self._known_source_event_ids_locked()
        if self._reappearance_candidates is None:
            events = self.replay_events()
            sent = frozenset(
                group_id
                for event in events
                if event.kind in {EventKind.APPROVAL_RECORDED, EventKind.ACTION_DISPATCH_STARTED}
                and isinstance((group_id := event.payload.get("group_id")), str)
            )
            if not sent or any(
                event.kind == EventKind.ERROR_RECORDED
                and backend_error_is_fatal(event.payload.get("code"))
                for event in events
            ):
                self._reappearance_checked = True
                return ()
            self._reappearance_candidates = sent
        if self._worker_record is not None:
            self._reappearance_checked = True
            return ()
        try:
            readable = self.backend.conversation_readable(session_id=self.store.session_id)
            group = (
                self.backend.pending_action_group(session_id=self.store.session_id)
                if readable
                else None
            )
        except Exception:
            return ()
        if group is None:
            self._reappearance_checked = readable
            return ()
        self._reappearance_checked = True
        if (
            group.group_id not in self._reappearance_candidates
            or group.group_id in self._sent_group_ids
            or not self._approval_handed_over(group.group_id)
        ):
            return ()
        events = self.replay_events()
        if any(
            event.kind == EventKind.ERROR_RECORDED
            and event.payload.get("code") == BackendErrorCode.ACTION_OUTCOME_UNKNOWN.value
            and event.payload.get("group_id") == group.group_id
            for event in events
        ):
            return ()
        command_id = next(
            (
                command_id
                for event in reversed(events)
                if event.kind in {EventKind.APPROVAL_RECORDED, EventKind.ACTION_DISPATCH_STARTED}
                and event.payload.get("group_id") == group.group_id
                and isinstance((command_id := event.payload.get("command_id")), str)
            ),
            "",
        )
        return (
            self._record_unknown_approval_outcome(
                _ApprovalIntent(
                    command_id=command_id,
                    group_id=group.group_id,
                    approved=True,
                    tool_call_ids=tuple(action.tool_call_id for action in group.actions),
                )
            ),
        )

    def _recover_automatic_review_locked(
        self,
        intent: _ApprovalIntent,
        group: PendingActionGroup,
        recovered: list[SessionEvent],
    ) -> None:
        """Finish an interrupted gateway decision only if its rule still allows the group."""
        try:
            if not isinstance(self._automatic_review_locked(group), AutomaticReview):
                raise SessionRecoveryError("the review rule no longer allows the action set")
            boundary = next(
                event
                for event in reversed(self.replay_events())
                if event.kind == EventKind.APPROVAL_RECORDED
                and event.payload.get("command_id") == intent.command_id
            )
            recovered.extend(self._checkpoint_boundary(boundary))
        except Exception:
            recovered.append(self._record_review_not_applied(intent.command_id, intent.group_id))
            return
        recovered.append(
            self._record_dispatch_started(intent.command_id, intent.group_id, intent.tool_call_ids)
        )
        backend_events = self._worker_request(
            lambda: self.backend.resolve_confirmation(
                session_id=self.store.session_id, action_group_id=intent.group_id, approved=True
            ),
            stale=_WORKER_STOPPED,
        )
        _, translated = self._translate_confirmation_result(
            backend_events, command_id=intent.command_id, group_id=intent.group_id
        )
        recovered.extend(translated)

    def _record_dispatch_started(
        self, command_id: str, group_id: str, tool_call_ids: tuple[str, ...]
    ) -> SessionEvent:
        """Journal that an approved set is about to reach the backend, which may then run it."""
        event = self._record_event(
            EventKind.ACTION_DISPATCH_STARTED,
            {
                "command_id": command_id,
                "group_id": group_id,
                "tool_call_ids": list(tool_call_ids),
            },
        )
        self._sent_group_ids.add(group_id)
        return event

    def _approval_handed_over(self, group_id: str) -> bool:
        """Return whether an approval of the set may already have reached the backend.

        A recorded approval counts even without a dispatch record, because a journal can
        predate that record. Withdrawn gateway decisions and explicit preflight refusals
        leave the action set pending without admitting any execution.
        """
        events = self.replay_events()
        refused = refused_commands(events, group_id)
        known_unexecuted = refused_commands(events, group_id, include_withdrawals=False)
        return any(
            event.payload.get("group_id") == group_id
            and (
                (
                    event.kind == EventKind.ACTION_DISPATCH_STARTED
                    and event.payload.get("command_id") not in known_unexecuted
                )
                or (
                    event.kind == EventKind.APPROVAL_RECORDED
                    and event.payload.get("decision") == "approved"
                    and event.payload.get("command_id") not in refused
                )
            )
            for event in events
        )

    def _record_unknown_approval_outcome(self, intent: _ApprovalIntent) -> SessionEvent:
        return self._record_event(
            EventKind.ERROR_RECORDED,
            {
                "backend_id": self.backend.backend_id,
                "code": BackendErrorCode.ACTION_OUTCOME_UNKNOWN.value,
                "reason": backend_error_message(BackendErrorCode.ACTION_OUTCOME_UNKNOWN),
                "command_id": intent.command_id,
                "group_id": intent.group_id,
                "tool_call_ids": list(intent.tool_call_ids),
            },
        )

    def _evidence_policy(self, *, required: bool = False) -> dict[str, JsonValue]:
        """Persist the required policy atomically with the authorization decision."""
        if self._checkpoint_evidence is None:
            return {}
        return {"evidence_mode": "required" if required else self._checkpoint_evidence.mode}

    def _checkpoint_boundary(
        self, boundary: SessionEvent, *, required: bool = False
    ) -> tuple[SessionEvent, ...]:
        if self._checkpoint_evidence is None:
            if any(
                event.kind == EventKind.AUDIT_EVIDENCE_RECORDED
                or event.payload.get("evidence_mode") in {"required", "buffered"}
                for event in self.replay_events()
            ):
                raise SessionRecoveryError(
                    "Session evidence requires its trusted records configuration before dispatch"
                )
            return ()
        return self._checkpoint_evidence.ensure(
            self.store, boundary, self._record_event, required=required
        )

    def _handle_audit_export(self, command: SessionCommand) -> SessionEvent:
        binding = command.payload.get("experiment_export")
        metadata: dict[str, JsonValue] = {}
        if binding is not None:
            parsed = ExperimentExportBinding.model_validate(binding)
            metadata["experiment_export"] = cast(
                dict[str, JsonValue], parsed.model_dump(mode="json")
            )
        event = self._record_event(
            EventKind.AUDIT_EXPORT_RECORDED,
            {
                "path": str(self.store.audit_export_path),
                "event_count": self.store.next_sequence() + 1,
                "scrubbed": True,
                **metadata,
            },
        )
        content, _verification = self.store.verified_audit_export()
        self.store.write_audit_export(content)
        return event

    def _record_reproduction(self, observation: JournaledReproduction) -> SessionEvent:
        payload = cast(dict[str, JsonValue], observation.model_dump(mode="json"))
        fingerprint = hashlib.sha256(
            json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        return self._record_event(
            EventKind.WORKFLOW_EXECUTION_RECORDED,
            {
                "observation": payload,
                "run_id": observation.witness.run_id,
                "stage_id": observation.witness.stage_id,
                "tool_call_id": observation.witness.tool_call_id,
                "group_id": observation.group_id,
                "status": observation.witness.status,
                "observation_fingerprint": fingerprint,
                "preparation_event_id": observation.preparation_event_id,
                "execution_event_id": observation.execution_event_id,
            },
        )

    def _record_event(self, kind: EventKind, payload: dict[str, JsonValue]) -> SessionEvent:
        correlation: dict[str, JsonValue] = {}
        if self._worker_lease is not None and kind not in {
            EventKind.WORKER_ATTEMPT_RECORDED,
            EventKind.EXTERNAL_ACTION_RECORDED,
            EventKind.EXTERNAL_RESULT_RECORDED,
        }:
            correlation = {
                "worker_attempt_id": str(self._worker_lease.intent.attempt_id),
                "worker_project_id": str(self._worker_lease.intent.project_id),
            }
            payload = {**payload, **correlation}
        sequence, previous_event_hash = self.store.verified_head()
        occurred_at = self.clock()
        event = SessionEvent(
            event_id=f"{self.store.session_id}-event-{sequence:06d}",
            session_id=self.store.session_id,
            sequence=sequence,
            kind=kind,
            occurred_at=occurred_at,
            payload=payload,
            previous_event_hash=previous_event_hash,
        )
        audit_payload = {
            **project_audit_payload(kind, payload),
            **correlation,
            "session_event_hash": compute_session_event_hash(event),
        }
        audit_event = prepare_audit_event(
            session_id=self.store.session_id,
            sequence=sequence,
            previous_event_hash=previous_event_hash,
            event_type=kind.value,
            occurred_at=occurred_at,
            payload=audit_payload,
        )
        if (
            audit_event.sequence != event.sequence
            or audit_event.previous_event_hash != previous_event_hash
        ):
            raise AuditIntegrityError("audit log changed during session event append")
        self.store.commit_event(event, audit_event)
        if kind == EventKind.WORKER_ATTEMPT_RECORDED:
            self._worker_record = WorkerAttemptRecord.model_validate(payload)
        source_event_id = payload.get("source_event_id")
        if (
            self._known_source_event_ids is not None
            and isinstance(source_event_id, str)
            and source_event_id
        ):
            self._known_source_event_ids.add(source_event_id)
        return event


def _utc_now() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _kind_value(kind: CommandKind | str) -> str:
    return kind.value if isinstance(kind, CommandKind) else kind


def _refuse_approval_retry_of_another_actor(
    events: tuple[SessionEvent, ...], command: SessionCommand, recorded_hash: object
) -> None:
    """Name the cause when a retained approval is retried by a different actor alone.

    The retry differs from the recorded approval, so it never dispatches. The cause is
    named only when the actor is the one difference; other changes remain a conflict.
    This happens, for example, when a gateway now records a different actor for the
    same researcher; the researcher withdraws the approval with a denial instead.
    """
    outside: list[ExternalActionRecord | ExternalResultRecord] = [
        *external_action_records(events).values(),
        *external_result_records(events).values(),
    ]
    for record in outside:
        decision = record.decision
        if (
            record.phase == "authorized"
            and decision is not None
            and decision.command_id == command.command_id
            and decision.actor_id != command.actor_id
            and _command_hash(command.model_copy(update={"actor_id": decision.actor_id}))
            == recorded_hash
        ):
            raise SessionRecoveryError(
                f"approval {command.command_id} was recorded for another actor and will "
                "not be dispatched for this one; deny it to withdraw it"
            )


def _command_hash(command: SessionCommand) -> str:
    canonical = json.dumps(
        command.model_dump(mode="json"),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    )
    return f"sha256:{hashlib.sha256(canonical.encode('utf-8')).hexdigest()}"


def _legacy_duplicate_command_result(
    events: tuple[SessionEvent, ...],
    command: SessionCommand,
    expected_hash: str,
) -> SessionResult | None:
    for index, event in enumerate(events):
        if event.kind != EventKind.COMMAND_RECEIVED:
            continue
        if event.payload.get("command_id") != command.command_id:
            continue
        if event.payload.get("command_hash") != expected_hash:
            raise CommandConflictError(
                f"command id {command.command_id} was already used with different content"
            )
        end = len(events)
        for candidate_index in range(index + 1, len(events)):
            if events[candidate_index].kind == EventKind.COMMAND_RECEIVED:
                end = candidate_index
                break
        return SessionResult(events=events[index:end], replayed=True)
    return None


def _command_result_from_receipt(
    events: tuple[SessionEvent, ...],
    command: SessionCommand,
    expected_hash: str,
    record: dict[str, object],
) -> SessionResult:
    if record.get("command_hash") != expected_hash:
        raise CommandConflictError(
            f"command id {command.command_id} was already used with different content"
        )
    if record.get("state") != "completed":
        raise SessionRecoveryError(
            f"command {command.command_id} was interrupted after acceptance and will not be "
            "executed again automatically; inspect session replay, then continue in a new session"
        )
    first_sequence = record.get("first_sequence")
    last_sequence = record.get("last_sequence")
    if not isinstance(first_sequence, int) or not isinstance(last_sequence, int):
        raise SessionRecoveryError(f"completed command receipt is invalid for {command.command_id}")
    selected = tuple(event for event in events if first_sequence <= event.sequence <= last_sequence)
    expected_count = last_sequence - first_sequence + 1
    if (
        len(selected) != expected_count
        or not selected
        or selected[0].kind != EventKind.COMMAND_RECEIVED
        or selected[0].payload.get("command_id") != command.command_id
        or selected[0].payload.get("command_hash") != expected_hash
    ):
        raise SessionRecoveryError(
            f"completed command events do not match the receipt for {command.command_id}"
        )
    return SessionResult(events=selected, replayed=True)


@dataclass(slots=True)
class _ProposalLedger:
    proposals: dict[str, str] = field(default_factory=dict)
    refused: set[str] = field(default_factory=set)
    interrupted: set[str] = field(default_factory=set)
    action_fields: dict[str, tuple[JsonValue, JsonValue]] = field(default_factory=dict)
    call_by_action: dict[str, str] = field(default_factory=dict)
    groups: dict[str, str] = field(default_factory=dict)

    def is_interrupted(self, tool_call_id: str, action_id: str | None = None) -> bool:
        return tool_call_id in self.interrupted or (
            action_id is not None and self.call_by_action.get(action_id) in self.interrupted
        )

    def blocks_reports(self, tool_call_id: str, action_id: str | None = None) -> bool:
        return tool_call_id in self.refused or self.is_interrupted(tool_call_id, action_id)


def _proposal_identity(action_id: object, tool_name: object, arguments: object) -> str:
    """Return the stable identity a proposal under one `tool_call_id` must keep."""
    return json.dumps([action_id, tool_name, arguments], sort_keys=True)


def _source_event_ids(events: tuple[SessionEvent, ...]) -> frozenset[str]:
    return frozenset(
        source_event_id
        for event in events
        if isinstance((source_event_id := event.payload.get("source_event_id")), str)
        and source_event_id
    )


def _interrupted_action_approval(
    events: Sequence[SessionEvent], action_id: str
) -> dict[str, JsonValue]:
    """Identify the dispatched command for this interrupted action, if the journal proves it."""
    calls = {
        call
        for event in events
        if event.kind == EventKind.TOOL_CALL_PROPOSED
        and event.payload.get("action_id") == action_id
        and isinstance((call := event.payload.get("tool_call_id")), str)
    }
    if len(calls) != 1:
        return {}
    (call,) = calls
    groups = {
        group
        for event in events
        if event.kind == EventKind.CONFIRMATION_REQUESTED
        and isinstance((request := event.payload.get("request")), dict)
        and request.get("tool_call_id") == call
        and request.get("action_id") == action_id
        and isinstance((group := request.get("group_id")), str)
    }
    if len(groups) != 1:
        return {}
    (group,) = groups
    refused = refused_commands(events, group)
    commands = [
        command
        for event in events
        if event.kind == EventKind.APPROVAL_RECORDED
        and event.payload.get("group_id") == group
        and event.payload.get("decision") == "approved"
        and isinstance((command := event.payload.get("command_id")), str)
        and command not in refused
    ]
    if len(commands) != 1:
        return {}
    (command,) = commands
    binding: dict[str, JsonValue] = {
        "tool_call_id": call,
        "group_id": group,
        "command_id": command,
    }
    return binding if _interrupted_approval_calls(events, binding) else {}


def _latest_group_approval(events: Sequence[SessionEvent], group_id: str) -> SessionEvent | None:
    return next(
        (
            event
            for event in reversed(events)
            if event.kind == EventKind.APPROVAL_RECORDED
            and event.payload.get("group_id") == group_id
        ),
        None,
    )


def _interrupted_approval_calls(
    events: Sequence[SessionEvent], error: Mapping[str, JsonValue]
) -> set[str]:
    """Find dispatched members without a result in the journal before the error."""
    group = error.get("group_id")
    command = error.get("command_id")
    if (
        not isinstance(group, str)
        or not group
        or not isinstance(command, str)
        or not command
        or error.get("approval_preflight_refused") is True
    ):
        return set()
    approval = _latest_group_approval(events, group)
    if approval is None or approval.payload.get("dispatch_journaled") is not True:
        return set()
    members = approval.payload.get("tool_call_ids")
    if (
        not isinstance(members, list)
        or not members
        or any(not isinstance(member, str) or not member for member in members)
    ):
        return set()
    calls = cast(list[str], members)
    if len(set(calls)) != len(calls):
        return set()
    if "tool_call_id" in error:
        call = error["tool_call_id"]
        if not isinstance(call, str) or call not in calls or "tool_call_ids" in error:
            return set()
        calls = [call]
    elif error.get("tool_call_ids") != calls:
        return set()
    if not approval_authorizes_action(events, group, calls[0], expected_command_id=command):
        return set()
    dispatch = next(
        (
            event
            for event in events
            if event.kind == EventKind.ACTION_DISPATCH_STARTED
            and event.sequence > approval.sequence
            and event.payload.get("command_id") == command
            and event.payload.get("group_id") == group
            and event.payload.get("tool_call_ids") == members
        ),
        None,
    )
    if dispatch is None:
        return set()
    return {
        call
        for call in calls
        if _unresolved_dispatched_member(events, approval, dispatch, group, call)
    }


def _unresolved_dispatched_member(
    events: Sequence[SessionEvent],
    approval: SessionEvent,
    dispatch: SessionEvent,
    group: str,
    call: str,
) -> bool:
    proposal = next(
        (
            event
            for event in events
            if event.sequence < approval.sequence
            and event.kind == EventKind.TOOL_CALL_PROPOSED
            and event.payload.get("tool_call_id") == call
        ),
        None,
    )
    if proposal is None:
        return False
    request = next(
        (
            payload
            for event in reversed(events)
            if event.sequence < approval.sequence
            and event.kind == EventKind.CONFIRMATION_REQUESTED
            and isinstance((payload := event.payload.get("request")), dict)
            and payload.get("group_id") == group
            and payload.get("tool_call_id") == call
        ),
        None,
    )
    action_id = proposal.payload.get("action_id")
    tool_name = proposal.payload.get("tool_name")
    if (
        request is None
        or request.get("kind") != proposal.payload.get("kind")
        or _proposal_identity(
            request.get("action_id"), request.get("tool_name"), request.get("arguments")
        )
        != _proposal_identity(action_id, tool_name, proposal.payload.get("arguments"))
    ):
        return False
    return not any(
        event.payload.get("tool_call_id") == call
        and (
            (
                event.kind == EventKind.TOOL_EXECUTION_RECORDED
                and event.sequence > dispatch.sequence
                and event.payload.get("action_id") == action_id
                and event.payload.get("tool_name") == tool_name
            )
            or (
                event.kind == EventKind.ERROR_RECORDED
                and event.payload.get("code") == BackendErrorCode.AGENT_OUTCOME_UNKNOWN
            )
        )
        for event in events
    )


def _approval_intent(
    events: tuple[SessionEvent, ...],
    record: Mapping[str, object],
) -> _ApprovalIntent | None:
    command_id = record.get("command_id")
    first_sequence = record.get("first_sequence")
    if not isinstance(command_id, str) or not isinstance(first_sequence, int):
        raise SessionRecoveryError("accepted command receipt is invalid")
    command_event = next(
        (event for event in events if event.sequence == first_sequence),
        None,
    )
    if (
        command_event is None
        or command_event.kind != EventKind.COMMAND_RECEIVED
        or command_event.payload.get("command_id") != command_id
    ):
        raise SessionRecoveryError(f"accepted command event is unavailable for {command_id}")
    if command_event.payload.get("command_kind") not in {
        CommandKind.APPROVE.value,
        CommandKind.DENY.value,
    }:
        return None
    approval = next(
        (
            event
            for event in events
            if event.kind == EventKind.APPROVAL_RECORDED
            and event.payload.get("command_id") == command_id
        ),
        None,
    )
    if approval is None:
        return None
    group_id = approval.payload.get("group_id")
    decision = approval.payload.get("decision")
    raw_tool_call_ids = approval.payload.get("tool_call_ids")
    if (
        not isinstance(group_id, str)
        or decision not in {"approved", "denied"}
        or not isinstance(raw_tool_call_ids, list)
        or not raw_tool_call_ids
        or any(not isinstance(tool_call_id, str) for tool_call_id in raw_tool_call_ids)
    ):
        raise SessionRecoveryError(f"accepted approval intent is invalid for {command_id}")
    return _ApprovalIntent(
        command_id=command_id,
        group_id=group_id,
        approved=decision == "approved",
        tool_call_ids=tuple(cast(str, tool_call_id) for tool_call_id in raw_tool_call_ids),
        dispatch_journaled=approval.payload.get("dispatch_journaled") is True,
    )


def _approval_intent_resolved(
    events: tuple[SessionEvent, ...],
    intent: _ApprovalIntent,
) -> bool:
    expected_decision = "approved" if intent.approved else "denied"
    resolved = {
        tool_call_id
        for event in events
        if event.kind == EventKind.CONFIRMATION_RESOLVED
        and event.payload.get("group_id") == intent.group_id
        and event.payload.get("decision") == expected_decision
        and isinstance((tool_call_id := event.payload.get("tool_call_id")), str)
    }
    return resolved == set(intent.tool_call_ids)


def _approval_failed(events: Sequence[SessionEvent], command_id: str, group_id: str) -> bool:
    return any(
        event.kind == EventKind.ERROR_RECORDED
        and (
            event.payload.get("approval_preflight_refused") is True
            or event.payload.get("code") == BackendErrorCode.ACTION_OUTCOME_UNKNOWN
        )
        and event.payload.get("command_id") == command_id
        and event.payload.get("group_id") == group_id
        for event in events
    )


def _interrupted_press(events: tuple[SessionEvent, ...], command_id: str) -> bool:
    return any(
        event.kind == EventKind.COMMAND_RECEIVED
        and event.payload.get("command_id") == command_id
        and event.payload.get("command_kind") == CommandKind.CONTROL_PRESS.value
        for event in events
    )


def _dispatch_started(events: tuple[SessionEvent, ...], command_id: str) -> bool:
    return any(
        event.kind == EventKind.ACTION_DISPATCH_STARTED
        and event.payload.get("command_id") == command_id
        for event in events
    )


def _approval_intent_finished(
    events: tuple[SessionEvent, ...],
    intent: _ApprovalIntent,
) -> bool:
    return (
        _approval_intent_resolved(events, intent)
        or _approval_failed(events, intent.command_id, intent.group_id)
        or any(
            event.kind == EventKind.ERROR_RECORDED
            and event.payload.get("automatic_review") == _REVIEW_NOT_APPLIED
            and event.payload.get("command_id") == intent.command_id
            for event in events
        )
    )


def _backend_confirmation_resolved(
    events: tuple[BackendEvent, ...],
    *,
    group_id: str,
    tool_call_ids: tuple[str, ...],
    approved: bool,
) -> bool:
    resolved = {
        event.tool_call.tool_call_id
        for event in events
        if isinstance(event, BackendConfirmationResolutionEvent)
        and event.action_group_id == group_id
        and event.approved is approved
    }
    return resolved == set(tool_call_ids)
