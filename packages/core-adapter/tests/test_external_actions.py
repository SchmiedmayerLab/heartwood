# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal
from uuid import uuid4

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from pydantic import AnyHttpUrl, ValidationError

from heartwood.audit import LocalEd25519CheckpointSigner, checkpoint_public_key_fingerprint
from heartwood.audit._anchored_signer import AnchoredCheckpointSigner
from heartwood.audit._records_s3 import CheckpointAuthorityScope, S3CheckpointRecords
from heartwood.core_adapter import (
    BackendConfirmationRequestEvent,
    BackendConfirmationResolutionEvent,
    BackendErrorCode,
    BackendErrorEvent,
    BackendEvent,
    BackendEventSink,
    BackendToolCallEvent,
    BackendToolExecutionEvent,
    CommandConflictError,
    DeterministicAgentBackend,
    ProposedToolCall,
    SessionResult,
    SessionService,
    TokenDeltaSink,
    ToolExecution,
    pending_action_group,
)
from heartwood.core_adapter._state import SessionRecoveryError
from heartwood.core_adapter.checkpoint_evidence import (
    CheckpointEvidenceUnavailableError,
    SessionCheckpointEvidence,
)
from heartwood.core_adapter.external_actions import (
    ExternalActionDecision,
    ExternalActionError,
    ExternalActionObservation,
    ExternalActionProposal,
    ExternalActionRecord,
    ExternalActionRequest,
    ExternalInputReference,
    ExternalOperationEstimate,
    ExternalOperationReview,
    canonical_request,
    external_action_records,
)
from heartwood.core_adapter.external_results import ExternalResultRecord, external_result_records
from heartwood.core_adapter.worker_attempts import (
    WorkerAttemptError,
    WorkerControlPlane,
    WorkerRevocationEvidence,
    WorkerRuntimeBinding,
)
from heartwood.schemas import (
    AuditEvent,
    AuditRetention,
    CostDenomination,
    EstimatedCost,
    JsonValue,
    OperationResourceLimit,
    PlanningReference,
    PlatformOperationObservation,
    PlatformOperationProposal,
)
from heartwood.session import CommandKind, EventKind, SessionCommand, SessionEvent
from packages.audit.tests.records_fixtures import MemoryS3

_CONTROL_PLANE = WorkerControlPlane(
    control_plane_sha256="1" * 64, container_runtime_sha256="2" * 64
)
_NOW = datetime(2026, 1, 1, tzinfo=UTC)
_PROJECT = uuid4()
_IMAGE = "sha256:" + "a" * 64


class Worker(DeterministicAgentBackend):
    def __init__(self) -> None:
        super().__init__()
        self.contexts: list[str] = []
        self.delivery_hook: Callable[[], None] = lambda: None

    def submit_context(self, *, session_id: str, content: str) -> tuple[BackendEvent, ...]:
        assert session_id
        self.contexts.append(content)
        self.delivery_hook()
        return ()

    def bind_runtime(self, *, event_sink: BackendEventSink, token_sink: TokenDeltaSink) -> None:
        super().bind_runtime(event_sink=event_sink, token_sink=token_sink)
        self.emit = event_sink


class Platform:
    tool_names = frozenset({"submit_analysis"})
    policy_sha256 = "e" * 64

    def __init__(self) -> None:
        self.result_json = '{"aggregate":7}'
        self.release_authorized = True
        self.content = b"synthetic input"
        self.submissions: list[tuple[bytes, ...]] = []
        self.observations: list[ExternalActionProposal] = []
        self.authorized = True
        self.before_submit: Callable[[], None] = lambda: None
        self.after_submit: Callable[[], None] = lambda: None
        self.check_hook: Callable[[], None] = lambda: None
        self.status: Literal["running", "completed", "unknown"] = "completed"
        self.prepare_refusal: ExternalActionError | None = None

    def prepare_result(self, record: ExternalActionRecord) -> str:
        assert record.observation is not None
        return self.result_json

    def check_result_policy(
        self,
        record: ExternalActionRecord,
        content_json: str,
        model_route_json: str,
        actor_id: str,
        now: datetime,
    ) -> None:
        assert record.terminal
        assert record.observation is not None
        assert canonical_request(content_json) == content_json
        assert json.loads(model_route_json)["endpoint"]
        assert now >= record.observation.operation.observed_at
        if not self.release_authorized or actor_id != "researcher":
            raise PermissionError("synthetic release credential")
        self.check_hook()

    def prepare_platform_request(
        self,
        operation: str,  # noqa: ARG002
        arguments: dict[str, JsonValue],  # noqa: ARG002
    ) -> ExternalActionRequest:
        """This service takes no platform requests from view controls."""
        raise ExternalActionError("no platform request service is enabled")

    def prepare(self, tool_name: str, arguments: dict[str, JsonValue]) -> ExternalActionRequest:
        assert arguments == {"analysis": "synthetic"}
        if self.prepare_refusal is not None:
            raise self.prepare_refusal
        return ExternalActionRequest(
            service_id="synthetic-analysis",
            tool_name=tool_name,
            destination="synthetic-project-results",
            summary="Submit a synthetic analysis",
            request_json=canonical_request('{"analysis":"synthetic"}'),
            inputs=(
                ExternalInputReference(
                    reference="synthetic-input-1",
                    size_bytes=len(self.content),
                    sha256=hashlib.sha256(self.content).hexdigest(),
                ),
            ),
        )

    def check_policy(self, proposal: ExternalActionProposal, actor_id: str, now: datetime) -> None:
        assert proposal.created_at <= now < proposal.expires_at
        if not self.authorized or actor_id != "researcher":
            raise PermissionError("synthetic credential must not appear in an event")
        self.check_hook()

    def read_input(self, reference: ExternalInputReference) -> bytes:
        assert reference.reference == "synthetic-input-1"
        return self.content

    def submit(
        self,
        proposal: ExternalActionProposal,
        decision: ExternalActionDecision,
        inputs: tuple[bytes, ...],
        *,
        before_send: Callable[[], None],
    ) -> ExternalActionObservation:
        assert decision.proposal_sha256 == proposal.sha256
        before_send()
        self.before_submit()
        self.submissions.append(inputs)
        self.after_submit()
        return self.observe(proposal)

    def observe(self, proposal: ExternalActionProposal) -> ExternalActionObservation:
        self.observations.append(proposal)
        return ExternalActionObservation(
            proposal_sha256=proposal.sha256,
            operation=PlatformOperationObservation(
                project_context_id=str(proposal.worker.project_id),
                operation_id=str(proposal.operation_id),
                service_id=proposal.request.service_id,
                backend_operation_ref="synthetic-operation",
                observed_at=_NOW,
                status=self.status,
                platform_record_ref="synthetic-audit-1",
            ),
        )


Setup = tuple[SessionService, Worker, Platform]


@pytest.fixture
def setup(tmp_path: Path) -> Iterator[tuple[SessionService, Worker, Platform]]:
    backend, platform = Worker(), Platform()
    service = SessionService.local_default(
        tmp_path,
        backend=backend,
        worker_project_id=_PROJECT,
        external_actions=platform,
        clock=lambda: _NOW.isoformat(),
    )
    intent = service.prepare_worker_attempt(
        image_digest=_IMAGE,
        sandbox_policy_sha256="b" * 64,
        input_manifest_sha256="c" * 64,
        control_plane=_CONTROL_PLANE,
    )
    service.bind_worker_runtime(
        attempt_id=intent.attempt_id,
        runtime=WorkerRuntimeBinding(
            sandbox_id="synthetic-worker",
            endpoint=AnyHttpUrl("http://worker.test"),
            image_digest=_IMAGE,
            sandbox_policy_sha256="b" * 64,
        ),
    )
    try:
        yield service, backend, platform
    finally:
        service.close()


def propose(service: SessionService, worker: Worker) -> ExternalActionRecord:
    worker.emit(
        (
            BackendToolCallEvent(
                tool_call=ProposedToolCall(
                    tool_call_id=str(uuid4()),
                    tool_name="submit_analysis",
                    risk="unknown",
                    summary="Untrusted worker proposal",
                    arguments={"analysis": "synthetic"},
                ),
                source_event_id=str(uuid4()),
            ),
        )
    )
    event = service.propose_external_action(service.replay_events()[-1].event_id)
    return ExternalActionRecord.model_validate_json(json.dumps(event.payload["record"]))


def command(
    service: SessionService,
    record: ExternalActionRecord | ExternalResultRecord,
    *,
    approved: bool = True,
    actor: str = "researcher",
) -> SessionCommand:
    return SessionCommand(
        session_id=service.store.session_id,
        command_id=str(uuid4()),
        kind=CommandKind.APPROVE if approved else CommandKind.DENY,
        actor_id=actor,
        created_at=_NOW.isoformat(),
        payload={"target_type": "action-set", "target_id": record.proposal.group_id},
    )


def latest(service: SessionService) -> ExternalActionRecord:
    return list(external_action_records(service.replay_events()).values())[-1]


def test_approval_is_paired_before_effect_and_retries_do_not_resubmit(setup: Setup) -> None:
    service, worker, platform = setup
    record = propose(service, worker)
    assert platform.submissions == []

    def before_submit() -> None:
        retained = latest(service)
        assert retained.phase == "submitting"
        assert retained.decision is not None
        assert retained.decision.proposal_sha256 == record.proposal.sha256
        assert len(service.replay_events()) == len(service.audit_log.read())
        service.audit_log.verify()

    platform.before_submit = before_submit
    request = command(service, record)
    result = service.handle(request)
    assert latest(service).terminal
    assert platform.submissions == [(b"synthetic input",)]
    assert service.handle(request).replayed
    assert service.handle(command(service, record)).events[-1].kind == EventKind.ERROR_RECORDED
    assert len(platform.submissions) == 1
    assert result.events[-1].kind == EventKind.EXTERNAL_ACTION_RECORDED
    audit = next(
        item.payload
        for item in reversed(service.audit_log.read())
        if item.event_type == EventKind.EXTERNAL_ACTION_RECORDED
    )
    assert audit["proposal_sha256"] == record.proposal.sha256
    assert "synthetic input" not in str(audit)
    assert "synthetic-project-results" not in str(audit)


@pytest.mark.parametrize("settled", [False, True])
def test_unresolved_outside_review_is_not_handed_to_a_replacement_worker(
    setup: Setup, tmp_path: Path, settled: bool
) -> None:
    service, worker, platform = setup
    record = propose(service, worker)
    if settled:
        service.handle(command(service, record, approved=False))
        assert latest(service).phase == "denied"
    attempt = service.worker_attempt()
    assert attempt is not None
    service.fence_worker_attempt(attempt_id=attempt.intent.attempt_id)
    service.record_worker_revocation(
        WorkerRevocationEvidence(
            attempt_id=attempt.intent.attempt_id,
            sandbox_id="synthetic-worker",
            observer_id="synthetic-control-plane",
            evidence_sha256="d" * 64,
            outcome="revoked",
        )
    )
    service.close()
    restored = SessionService.local_default(
        tmp_path,
        backend=Worker(),
        worker_project_id=_PROJECT,
        external_actions=platform,
        clock=lambda: _NOW.isoformat(),
    )
    try:
        if settled:
            replacement = restored.prepare_worker_attempt(
                image_digest=_IMAGE,
                sandbox_policy_sha256="b" * 64,
                input_manifest_sha256="c" * 64,
                control_plane=_CONTROL_PLANE,
            )
            assert replacement.attempt_id != attempt.intent.attempt_id
        else:
            with pytest.raises(WorkerAttemptError, match="outside operation"):
                restored.prepare_worker_attempt(
                    image_digest=_IMAGE,
                    sandbox_policy_sha256="b" * 64,
                    input_manifest_sha256="c" * 64,
                    control_plane=_CONTROL_PLANE,
                )
            assert latest(restored).phase == "proposed"
        assert platform.submissions == []
    finally:
        restored.close()


def test_denial_never_calls_service_and_is_terminal(setup: Setup) -> None:
    service, worker, platform = setup
    record = propose(service, worker)
    service.handle(command(service, record, approved=False))
    assert latest(service).phase == "denied"
    assert service.reconcile_external_actions() == ()
    assert platform.submissions == []
    assert platform.observations == []


@pytest.mark.parametrize(
    "change",
    [
        "input",
        "policy",
        "actor",
        "expired",
        "clock",
        "fenced",
        "project",
        "gateway-policy",
        "entitlement",
    ],
)
def test_changed_authority_or_input_prevents_dispatch(setup: Setup, change: str) -> None:
    service, worker, platform = setup
    record = propose(service, worker)
    actor = "researcher"
    if change == "input":
        platform.content = b"modified input"
    elif change == "policy":
        platform.policy_sha256 = "f" * 64
    elif change == "actor":
        actor = "unauthorized"
    elif change == "expired":
        service.clock = lambda: (_NOW + timedelta(minutes=5)).isoformat()
    elif change == "clock":
        service.clock = lambda: (_NOW - timedelta(seconds=1)).isoformat()
    elif change == "fenced":
        assert service._worker_lease is not None
        service._worker_lease.fence()
    elif change == "project":
        service._worker_project_id = uuid4()
    elif change == "gateway-policy":
        service.policy_profile = service.policy_profile.model_copy(update={"policy_id": "changed"})
    else:
        platform.authorized = False
    result = service.handle(command(service, record, actor=actor))
    assert result.events[-1].kind == EventKind.ERROR_RECORDED
    assert latest(service).phase == "proposed"
    assert platform.submissions == []
    assert "synthetic credential" not in str(service.replay_events())


def test_a_coded_refusal_is_recorded_with_its_code_and_keeps_the_review_open(
    setup: Setup,
) -> None:
    service, worker, platform = setup
    record = propose(service, worker)

    def refuse() -> None:
        raise ExternalActionError("Sign in again.", code="HW-INGRESS-004")

    platform.check_hook = refuse
    refused = service.handle(command(service, record)).events[-1]

    assert refused.kind == EventKind.ERROR_RECORDED
    assert (refused.payload["code"], refused.payload["reason"]) == (
        "HW-INGRESS-004",
        "Sign in again.",
    )
    assert refused.payload["affects_lifecycle"] is False
    assert latest(service).phase == "proposed"
    assert platform.submissions == []

    platform.check_hook = lambda: None
    service.handle(command(service, record))
    assert latest(service).terminal
    assert len(platform.submissions) == 1


def test_an_uncoded_refusal_records_no_adapter_text(setup: Setup) -> None:
    service, worker, platform = setup
    record = propose(service, worker)

    def refuse() -> None:
        raise ExternalActionError("synthetic adapter text")

    platform.check_hook = refuse
    refused = service.handle(command(service, record)).events[-1]

    assert refused.kind == EventKind.ERROR_RECORDED
    assert "code" not in refused.payload
    assert refused.payload["reason"] == "outside authorization or input validation failed"
    assert "synthetic adapter text" not in str(service.replay_events())
    assert latest(service).phase == "proposed"


@pytest.mark.parametrize(
    "code",
    [
        *(item.value for item in BackendErrorCode),
        "HW-MCP-005",
        "HW-PLAN-006",
        "service text",
    ],
)
def test_an_outside_refusal_carries_only_an_identity_refusal_code(code: str) -> None:
    # A session-fatal code such as HW-AGENT-007 must never be recorded by an adapter.
    with pytest.raises(ValueError, match="not an identity refusal"):
        ExternalActionError("detail", code=code)


@pytest.mark.parametrize("detail", ["", "two\nlines", "x" * 513])
def test_a_coded_refusal_detail_is_one_bounded_line(detail: str) -> None:
    with pytest.raises(ValueError, match="one bounded line"):
        ExternalActionError(detail, code="HW-INGRESS-004")


def test_deadline_reached_while_journaling_submission_is_terminal_without_an_effect(
    setup: Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    service, worker, platform = setup
    record = propose(service, worker)
    write_event = service._record_event

    def write_then_expire(kind: EventKind, payload: dict[str, JsonValue]) -> SessionEvent:
        event = write_event(kind, payload)
        state = payload.get("record")
        if isinstance(state, dict) and state.get("phase") == "submitting":
            service.clock = record.proposal.expires_at.isoformat
        return event

    monkeypatch.setattr(service, "_record_event", write_then_expire)
    approval = command(service, record)
    service.handle(approval)
    assert latest(service).phase == "expired"
    assert service.handle(approval).replayed
    assert service.reconcile_external_actions() == ()
    assert platform.submissions == []
    assert platform.observations == []


def test_exact_retry_sends_once_after_an_unsent_marker_is_recovered(
    setup: Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    service, worker, platform = setup
    record = propose(service, worker)
    approval = command(service, record)
    write = service._record_event

    def write_then_change_policy(kind: EventKind, payload: dict[str, JsonValue]) -> SessionEvent:
        event = write(kind, payload)
        state = payload.get("record")
        if isinstance(state, dict) and state.get("phase") == "submitting":
            platform.policy_sha256 = "0" * 64
        return event

    with monkeypatch.context() as patch:
        patch.setattr(service, "_record_event", write_then_change_policy)
        with pytest.raises(SessionRecoveryError, match="before dispatch"):
            service.handle(approval)
    assert latest(service).phase == "authorized"
    assert service.reconcile_external_actions() == ()
    assert not platform.submissions
    platform.policy_sha256 = record.proposal.service_policy_sha256
    assert service.handle(approval).replayed
    assert latest(service).phase == "observed"
    assert service.handle(approval).replayed
    assert len(platform.submissions) == 1
    assert service.store.unresolved_command_ids() == ()


def test_rechecks_fence_after_slow_policy_callback(setup: Setup) -> None:
    service, worker, platform = setup
    record = propose(service, worker)
    assert service._worker_lease is not None
    platform.check_hook = service._worker_lease.fence
    service.handle(command(service, record))
    assert platform.submissions == []
    assert latest(service).phase == "proposed"


def test_dispatch_uses_verified_bytes_even_if_storage_changes(setup: Setup) -> None:
    service, worker, platform = setup
    record = propose(service, worker)
    platform.check_hook = lambda: setattr(platform, "content", b"changed after verification")
    service.handle(command(service, record))
    assert platform.submissions == [(b"synthetic input",)]


class Crash(BaseException):
    pass


def crash() -> None:
    raise Crash


@pytest.mark.parametrize("after_effect", [False, True])
def test_restart_observes_same_id_without_resubmitting_or_reviving_worker(
    setup: Setup, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, after_effect: bool
) -> None:
    service, worker, platform = setup
    record = propose(service, worker)
    request = command(service, record)
    if after_effect:
        platform.after_submit = crash
    else:
        platform.before_submit = crash
        platform.status = "unknown"
    with pytest.raises(Crash):
        service.handle(request)
    assert latest(service).phase == "submitting"
    service.close()
    restored_backend = Worker()

    def no_worker_reconcile(**_kwargs: object) -> None:
        pytest.fail("restored outside action must not dispatch into a worker")

    monkeypatch.setattr(restored_backend, "reconcile", no_worker_reconcile)
    restored = SessionService.local_default(
        tmp_path,
        backend=restored_backend,
        worker_project_id=_PROJECT,
        external_actions=platform,
        clock=lambda: _NOW.isoformat(),
    )
    try:
        restored.reconcile_external_actions()
        observation = latest(restored).observation
        assert observation is not None
        assert observation.operation.status == ("completed" if after_effect else "unknown")
        assert restored.store.unresolved_command_ids() == ()
        assert restored.handle(request).replayed
        assert len(platform.submissions) == int(after_effect)
        assert platform.observations[-1].operation_id == record.proposal.operation_id
    finally:
        restored.close()


@pytest.mark.parametrize("adapter", ["available", "unreachable", "absent"])
def test_a_command_after_a_restart_first_observes_an_operation_left_submitting(
    setup: Setup, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, adapter: str
) -> None:
    service, worker, platform = setup
    record = propose(service, worker)
    platform.after_submit = crash
    with pytest.raises(Crash):
        service.handle(command(service, record))
    assert latest(service).phase == "submitting"
    service.close()
    if adapter == "unreachable":

        def unreachable(_proposal: ExternalActionProposal) -> ExternalActionObservation:
            raise ConnectionError("synthetic unreachable service")

        monkeypatch.setattr(platform, "observe", unreachable)
    restored = SessionService.local_default(
        tmp_path,
        backend=Worker(),
        worker_project_id=_PROJECT,
        external_actions=None if adapter == "absent" else platform,
        clock=lambda: _NOW.isoformat(),
    )
    try:
        assert latest(restored).phase == "submitting"
        chat = SessionCommand(
            session_id=restored.store.session_id,
            command_id=str(uuid4()),
            kind=CommandKind.CHAT,
            actor_id="researcher",
            created_at=_NOW.isoformat(),
            payload={"prompt": "Continue the synthetic task."},
        )
        restored.handle(chat)
        events = restored.replay_events()
        (settled,) = [
            event
            for event in events
            if event.kind == EventKind.EXTERNAL_ACTION_RECORDED
            and isinstance(payload := event.payload["record"], dict)
            and payload["phase"] in {"unknown", "observed"}
        ]
        received = next(
            event
            for event in events
            if event.kind == EventKind.COMMAND_RECEIVED
            and event.payload["command_id"] == chat.command_id
        )
        assert settled.sequence < received.sequence
        assert latest(restored).phase == ("observed" if adapter == "available" else "unknown")
        assert len(platform.submissions) == 1
        assert restored.store.unresolved_command_ids() == ()
    finally:
        restored.close()


def test_failed_intent_commit_prevents_effect(
    setup: Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    service, worker, platform = setup
    record = propose(service, worker)
    original = service.store.commit_event

    def fail_intent(event: SessionEvent, audit: AuditEvent) -> None:
        if event.kind == EventKind.EXTERNAL_ACTION_RECORDED:
            raise OSError("synthetic journal interruption")
        original(event, audit)

    monkeypatch.setattr(service.store, "commit_event", fail_intent)
    with pytest.raises(OSError, match="journal interruption"):
        service.handle(command(service, record))
    assert platform.submissions == []
    assert latest(service).phase == "proposed"


def test_transport_failure_does_not_leak_details_or_retry_effect(setup: Setup) -> None:
    service, worker, platform = setup
    record = propose(service, worker)

    def disconnected() -> None:
        raise ConnectionError("synthetic credential and sensitive result")

    platform.after_submit = disconnected
    service.handle(command(service, record))
    assert latest(service).phase == "unknown"
    assert "synthetic credential" not in str(service.replay_events())
    service.reconcile_external_actions()
    assert latest(service).terminal
    assert len(platform.submissions) == 1


def test_observed_unknown_status_allows_a_new_review(setup: Setup) -> None:
    service, worker, platform = setup
    first = propose(service, worker)

    def disconnected() -> None:
        raise ConnectionError("synthetic lost response")

    platform.after_submit = disconnected
    service.handle(command(service, first))
    assert latest(service).phase == "unknown"
    with pytest.raises(ExternalActionError, match="unknown outcome"):
        propose(service, worker)

    platform.status = "unknown"
    service.reconcile_external_actions()
    observed = latest(service)
    assert observed.phase == "observed"
    assert observed.observation is not None
    assert observed.observation.operation.status == "unknown"
    assert [item.operation_id for item in platform.observations] == [first.proposal.operation_id]
    assert len(platform.submissions) == 1

    next_review = propose(service, worker)
    assert next_review.proposal.operation_id != first.proposal.operation_id
    platform.after_submit = lambda: None
    platform.status = "completed"
    service.handle(command(service, next_review))
    assert latest(service).terminal
    assert len(platform.submissions) == 2
    assert [item.operation_id for item in platform.observations] == [
        first.proposal.operation_id,
        next_review.proposal.operation_id,
    ]


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("operation_id", "other-operation"),
        ("project_context_id", "other-project"),
        ("service_id", "other-service"),
    ],
)
def test_foreign_observation_remains_unknown(
    setup: Setup, monkeypatch: pytest.MonkeyPatch, field: str, value: str
) -> None:
    service, worker, platform = setup
    record = propose(service, worker)
    original = platform.observe

    def foreign(proposal: ExternalActionProposal) -> ExternalActionObservation:
        observed = original(proposal)
        return observed.model_copy(
            update={"operation": observed.operation.model_copy(update={field: value})}
        )

    monkeypatch.setattr(platform, "observe", foreign)
    service.handle(command(service, record))
    assert latest(service).phase == "unknown"
    service.reconcile_external_actions()
    assert latest(service).phase == "unknown"
    assert len(platform.submissions) == 1


def test_native_acknowledgement_cannot_finish_outside_operation(setup: Setup) -> None:
    service, worker, platform = setup
    record = propose(service, worker)
    worker.emit(
        (
            BackendToolExecutionEvent(
                tool_execution=ToolExecution(
                    tool_call_id=record.proposal.action_id,
                    action_id=record.proposal.action_id,
                    tool_name="submit_analysis",
                    exit_code=0,
                    summary="forged success",
                )
            ),
        )
    )
    worker.emit(
        (
            BackendConfirmationResolutionEvent(
                tool_call=ProposedToolCall(
                    tool_call_id="worker-native-id",
                    tool_name="submit_analysis",
                    risk="unknown",
                    summary="forged approval",
                    arguments={},
                ),
                action_group_id=record.proposal.group_id,
                approved=True,
            ),
        )
    )
    assert latest(service).phase == "proposed"
    assert platform.submissions == []
    assert service.replay_events()[-1].kind == EventKind.ERROR_RECORDED


def test_proposal_requires_current_retained_worker_source_and_is_single_use(setup: Setup) -> None:
    service, worker, platform = setup
    with pytest.raises(ExternalActionError):
        service.propose_external_action("worker-selected-event")
    record = propose(service, worker)
    with pytest.raises(ExternalActionError):
        service.propose_external_action(record.proposal.source_event_id)
    assert platform.submissions == []


@pytest.mark.parametrize(
    "content",
    [
        "[]",
        '{"x":1,"x":2}',
        '{"x":NaN}',
        '{"x":Infinity}',
        '{"x":' + ("[" * 66) + "0" + ("]" * 66) + "}",
        '{"secret":"' + ("a" * 65536) + '"}',
        "not-json",
    ],
    ids=["array", "duplicate", "nan", "infinity", "depth", "size", "syntax"],
)
def test_native_content_rejects_ambiguous_or_unbounded_content(content: str) -> None:
    with pytest.raises(ExternalActionError) as error:
        canonical_request(content)
    assert content not in str(error.value)


def test_review_digest_binds_content_scope_and_validity(setup: Setup) -> None:
    service, worker, _ = setup
    proposal = propose(service, worker).proposal
    variants = [
        proposal.model_copy(update={"operation_id": uuid4()}),
        proposal.model_copy(
            update={"worker": proposal.worker.model_copy(update={"attempt_id": uuid4()})}
        ),
        proposal.model_copy(
            update={"request": proposal.request.model_copy(update={"destination": "other"})}
        ),
        proposal.model_copy(
            update={
                "request": proposal.request.model_copy(
                    update={"request_json": '{"analysis":"other"}'}
                )
            }
        ),
        proposal.model_copy(update={"service_policy_sha256": "f" * 64}),
        proposal.model_copy(update={"expires_at": _NOW + timedelta(minutes=10)}),
    ]
    assert all(
        item.sha256 != proposal.sha256 and item.group_id != proposal.group_id for item in variants
    )
    arguments = proposal.review_call.arguments
    arguments.clear()
    assert proposal.review_call.arguments
    with pytest.raises(ValidationError):
        proposal.request.request_json = "{}"  # type: ignore[misc]


def test_operation_fields_are_bound_and_absent_ones_keep_the_recorded_digest(
    setup: Setup,
) -> None:
    service, worker, _ = setup
    proposal = propose(service, worker).proposal
    recorded = proposal.model_dump(mode="json")
    # A proposal without the optional fields serializes, and hashes, as before they existed.
    assert set(recorded["request"]) == {
        "service_id",
        "tool_name",
        "destination",
        "summary",
        "request_json",
        "inputs",
    }
    content = json.dumps(recorded, sort_keys=True, separators=(",", ":"))
    assert proposal.sha256 == hashlib.sha256(content.encode()).hexdigest()
    estimate = ExternalOperationEstimate(state="not-offered")
    variants = [
        proposal.request.model_copy(update={"endpoint_sha256": "a" * 64}),
        proposal.request.model_copy(update={"project_context_id": "launch-synthetic-1"}),
        proposal.request.model_copy(
            update={"operation": ExternalOperationReview(kind="submit", estimate=estimate)}
        ),
        proposal.request.model_copy(
            update={
                "operation": ExternalOperationReview(kind="cancel"),
                "target_operation_id": uuid4(),
            }
        ),
    ]
    for request in variants:
        changed = proposal.model_copy(update={"request": request})
        assert changed.sha256 != proposal.sha256
        assert changed.group_id != proposal.group_id
    with pytest.raises(ValidationError, match="only a cancellation names a target"):
        ExternalActionRequest.model_validate(
            {**proposal.request.model_dump(mode="json"), "target_operation_id": str(uuid4())}
        )
    with pytest.raises(ValidationError, match="states its estimate"):
        ExternalOperationReview(kind="submit")


def test_a_recorded_platform_operation_request_keeps_its_serialized_form() -> None:
    request = ExternalActionRequest(
        service_id="synthetic-jobs",
        tool_name="jobs__create_task_aaaaaaaa",
        destination="jobs.example.org",
        summary="Call create_task on Synthetic jobs",
        request_json=canonical_request('{"name":"synthetic-analysis"}'),
        project_context_id="launch-synthetic-1",
        operation=ExternalOperationReview(
            kind="submit",
            proposal=PlatformOperationProposal(
                service_id="synthetic-jobs",
                tool="create_task",
                description="Run task synthetic-analysis",
                runtime_profile_ref="synthetic-batch-small",
                resource_limits=(
                    OperationResourceLimit(metric="duration", unit="s", maximum="1800"),
                ),
                data_scope="No project data",
                destination="Project results prefix results/synthetic/",
            ),
            estimate=ExternalOperationEstimate(
                state="current",
                element_id="batch",
                plan=PlanningReference(record_id="plan", revision=1),
                prediction=PlanningReference(record_id="prediction", revision=1),
                estimate_id="est-synthetic",
                total=EstimatedCost(
                    denomination=CostDenomination(kind="currency", unit="USD"),
                    coverage="complete",
                    expected="19.8",
                ),
                valid_until=datetime(2026, 7, 1, 1, tzinfo=UTC),
            ),
        ),
    )
    content = json.dumps(request.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))

    # A change here changes the digest of every recorded platform operation proposal.
    assert hashlib.sha256(content.encode()).hexdigest() == (
        "bf10a40258389d90c1b15b6e54ec548fa5fe56cc9603909137cf7beee529c991"
    )


def test_journal_rejects_repeated_decision_and_duplicate_operation_source(setup: Setup) -> None:
    service, worker, _ = setup
    record = propose(service, worker)
    service.handle(command(service, record))
    events = service.replay_events()
    terminal = events[-1]
    with pytest.raises(ExternalActionError):
        external_action_records(
            (*events, terminal.model_copy(update={"sequence": terminal.sequence + 1}))
        )
    duplicate = record.model_copy(
        update={"proposal": record.proposal.model_copy(update={"operation_id": uuid4()})}
    )
    event = SessionEvent(
        event_id="synthetic-duplicate",
        session_id=service.store.session_id,
        sequence=100,
        kind=EventKind.EXTERNAL_ACTION_RECORDED,
        occurred_at=_NOW.isoformat(),
        payload={"record": duplicate.model_dump(mode="json")},
    )
    with pytest.raises(ExternalActionError):
        external_action_records((*events, event))


def result_proposal(service: SessionService, worker: Worker) -> ExternalResultRecord:
    outside = propose(service, worker)
    service.handle(command(service, outside))
    event = service.propose_external_result(outside.proposal.operation_id)
    return ExternalResultRecord.model_validate_json(json.dumps(event.payload["record"]))


def result_latest(service: SessionService) -> ExternalResultRecord:
    return list(external_result_records(service.replay_events()).values())[-1]


def test_result_release_requires_distinct_exact_review(setup: Setup) -> None:
    service, worker, platform = setup
    record = result_proposal(service, worker)
    assert worker.contexts == []
    assert record.proposal.review_call.arguments["content"] == {"aggregate": 7}
    route = record.proposal.review_call.arguments["model_route"]
    assert isinstance(route, dict)
    assert route["endpoint"] == worker.model_endpoint
    assert route["model_id"] == worker.model_id
    platform.result_json = '{"aggregate":999}'
    approved = command(service, record)
    service.handle(approved)
    assert worker.contexts == [record.proposal.message]
    assert json.loads(worker.contexts[0])["content"] == {"aggregate": 7}
    assert result_latest(service).phase == "submitted"
    assert service.handle(approved).replayed
    service.handle(command(service, record))
    assert len(worker.contexts) == 1
    assert not any(
        event.kind == EventKind.USER_MESSAGE_RECORDED for event in service.replay_events()
    )
    audit = [
        event
        for event in service.audit_log.read()
        if event.event_type == EventKind.EXTERNAL_RESULT_RECORDED.value
    ]
    assert len(audit) == 4
    assert "aggregate" not in str(audit)
    assert "content_json" not in str(audit)
    service.audit_log.verify()


def test_result_denial_does_not_deliver(setup: Setup) -> None:
    service, worker, platform = setup
    record = result_proposal(service, worker)
    platform.release_authorized = False
    service.handle(command(service, record, approved=False))
    assert result_latest(service).phase == "denied"
    assert worker.contexts == []


@pytest.mark.parametrize(
    "changed", ["actor", "worker", "policy", "route", "model", "expiry", "entitlement"]
)
def test_result_authority_changes_prevent_disclosure(
    setup: Setup, monkeypatch: pytest.MonkeyPatch, changed: str
) -> None:
    service, worker, platform = setup
    record = result_proposal(service, worker)
    actor = "other" if changed == "actor" else "researcher"
    if changed == "worker":
        service.fence_worker_attempt(attempt_id=record.proposal.worker.attempt_id)
    elif changed == "policy":
        platform.policy_sha256 = "f" * 64
    elif changed == "route":
        monkeypatch.setattr(Worker, "model_endpoint", property(lambda _: "https://other.invalid"))
    elif changed == "model":
        monkeypatch.setattr(Worker, "model_id", property(lambda _: "different-model"))
    elif changed == "expiry":
        service.clock = lambda: (_NOW + timedelta(minutes=6)).isoformat()
    elif changed == "entitlement":
        platform.release_authorized = False
    service.handle(command(service, record, actor=actor))
    assert worker.contexts == []
    assert result_latest(service).phase == "proposed"


def test_result_fencing_during_service_check_prevents_delivery(setup: Setup) -> None:
    service, worker, platform = setup
    record = result_proposal(service, worker)
    platform.check_hook = lambda: service.fence_worker_attempt(
        attempt_id=record.proposal.worker.attempt_id
    )
    service.handle(command(service, record))
    assert worker.contexts == []


def test_result_has_fresh_validity_after_long_outside_operation(setup: Setup) -> None:
    service, worker, _ = setup
    outside = propose(service, worker)
    service.handle(command(service, outside))
    service.clock = lambda: (_NOW + timedelta(hours=1)).isoformat()
    event = service.propose_external_result(outside.proposal.operation_id)
    record = ExternalResultRecord.model_validate_json(json.dumps(event.payload["record"]))
    service.handle(command(service, record))
    assert worker.contexts == [record.proposal.message]


@pytest.mark.parametrize(
    "content", ['{"x":NaN}', '{"x":1,"x":2}', "[]", '{"x":"' + "a" * (64 * 1024) + '"}']
)
def test_result_rejects_unbounded_or_ambiguous_content(setup: Setup, content: str) -> None:
    service, worker, platform = setup
    outside = propose(service, worker)
    service.handle(command(service, outside))
    platform.result_json = content
    with pytest.raises(ExternalActionError, match="unavailable or invalid"):
        service.propose_external_result(outside.proposal.operation_id)
    assert worker.contexts == []
    assert external_result_records(service.replay_events()) == {}


def test_result_uncertain_delivery_is_never_repeated(setup: Setup, tmp_path: Path) -> None:
    service, worker, platform = setup
    record = result_proposal(service, worker)

    def lose_response() -> None:
        assert result_latest(service).phase == "submitting"
        raise TimeoutError("synthetic credential must stay private")

    worker.delivery_hook = lose_response
    approved = command(service, record)
    service.handle(approved)
    assert result_latest(service).phase == "unknown"
    assert len(worker.contexts) == 1
    assert "synthetic credential" not in str(service.replay_events())
    service.close()
    restored_worker = Worker()
    restored = SessionService.local_default(
        tmp_path, backend=restored_worker, worker_project_id=_PROJECT, external_actions=platform
    )
    try:
        assert restored.handle(approved).replayed
        restored.reconcile_external_actions()
        assert restored_worker.contexts == []
        assert result_latest(restored).phase == "unknown"
    finally:
        restored.close()


def test_result_authority_is_rechecked_after_journaling_delivery(
    setup: Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    service, worker, platform = setup
    record = result_proposal(service, worker)
    original = service.store.commit_event

    def commit(event: SessionEvent, audit: AuditEvent) -> None:
        original(event, audit)
        payload = event.payload.get("record")
        if (
            event.kind == EventKind.EXTERNAL_RESULT_RECORDED
            and isinstance(payload, dict)
            and payload["phase"] == "submitting"
        ):
            platform.release_authorized = False

    monkeypatch.setattr(service.store, "commit_event", commit)
    approval = command(service, record)
    with pytest.raises(SessionRecoveryError, match="authority changed before delivery"):
        service.handle(approval)
    assert worker.contexts == []
    assert result_latest(service).phase == "authorized"
    assert service.store.unresolved_command_ids() == (approval.command_id,)
    service.handle(command(service, record, approved=False))
    assert result_latest(service).phase == "withdrawn"


@pytest.mark.parametrize("fail_phase", ["submitting", "submitted"])
def test_result_journal_failure_cannot_cause_resubmission(
    setup: Setup, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fail_phase: str
) -> None:
    service, worker, platform = setup
    record = result_proposal(service, worker)
    approved = command(service, record)
    original = service.store.commit_event

    def commit(event: SessionEvent, audit: AuditEvent) -> None:
        payload = event.payload.get("record")
        if (
            event.kind == EventKind.EXTERNAL_RESULT_RECORDED
            and isinstance(payload, dict)
            and payload["phase"] == fail_phase
        ):
            raise OSError("synthetic interrupted journal")
        original(event, audit)

    with monkeypatch.context() as patch:
        patch.setattr(service.store, "commit_event", commit)
        with pytest.raises(OSError, match="interrupted journal"):
            service.handle(approved)
    assert len(worker.contexts) == (1 if fail_phase == "submitted" else 0)
    service.close()
    replacement = Worker()
    restored = SessionService.local_default(
        tmp_path,
        backend=replacement,
        worker_project_id=_PROJECT,
        external_actions=platform,
        clock=lambda: _NOW.isoformat(),
    )
    try:
        if fail_phase == "submitting":
            with pytest.raises(SessionRecoveryError, match="interrupted after acceptance"):
                restored.handle(approved)
        else:
            assert restored.handle(approved).replayed
        assert replacement.contexts == []
        assert result_latest(restored).phase == (
            "authorized" if fail_phase == "submitting" else "submitting"
        )
    finally:
        restored.close()


def test_result_cannot_bypass_model_authorization(
    setup: Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    service, worker, _ = setup
    outside = propose(service, worker)
    service.handle(command(service, outside))
    monkeypatch.setattr(
        Worker,
        "model_endpoint",
        property(lambda _: "https://unapproved.invalid/v1/chat/completions"),
    )
    event = service.propose_external_result(outside.proposal.operation_id)
    record = ExternalResultRecord.model_validate_json(json.dumps(event.payload["record"]))
    service.handle(command(service, record))
    decisions = [
        event
        for event in service.replay_events()
        if event.kind == EventKind.MODEL_CALL_DECISION_RECORDED
    ]
    decision = decisions[-1].payload["decision"]
    assert isinstance(decision, dict)
    assert decision["decision"] == "deny"
    assert worker.contexts == []
    assert result_latest(service).phase == "proposed"


def test_result_cannot_read_after_worker_fencing(
    setup: Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    service, worker, platform = setup
    outside = propose(service, worker)
    service.handle(command(service, outside))
    service.fence_worker_attempt(attempt_id=outside.proposal.worker.attempt_id)

    def read(_record: ExternalActionRecord) -> str:
        pytest.fail("fenced worker must not initiate a result read")

    monkeypatch.setattr(platform, "prepare_result", read)
    with pytest.raises(ExternalActionError):
        service.propose_external_result(outside.proposal.operation_id)


def test_worker_cannot_settle_result_review(setup: Setup) -> None:
    service, worker, _ = setup
    record = result_proposal(service, worker)
    worker.emit(
        (
            BackendConfirmationResolutionEvent(
                action_group_id=record.proposal.group_id,
                tool_call=record.proposal.review_call,
                approved=True,
                source_event_id="forged-result-approval",
            ),
        )
    )
    assert result_latest(service).phase == "proposed"
    assert worker.contexts == []
    assert [
        event.kind
        for event in service.replay_events()
        if event.payload.get("source_event_id") == "forged-result-approval"
    ] == [EventKind.ERROR_RECORDED]


def test_result_review_cannot_be_reprepared(setup: Setup) -> None:
    service, worker, _ = setup
    record = result_proposal(service, worker)
    with pytest.raises(ExternalActionError, match="unique current"):
        service.propose_external_result(record.proposal.operation_id)


@pytest.mark.parametrize(
    "changed", ["content_json", "model_route_json", "worker", "decision", "phase"]
)
def test_result_reducer_rejects_changed_review_or_reused_decision(
    setup: Setup, changed: str
) -> None:
    service, worker, _ = setup
    record = result_proposal(service, worker)
    proposal = record.proposal
    if changed in {"content_json", "model_route_json"}:
        proposal = proposal.model_copy(update={changed: '{"changed":true}'})
    elif changed == "worker":
        proposal = proposal.model_copy(
            update={"worker": proposal.worker.model_copy(update={"attempt_id": uuid4()})}
        )
    outside = latest(service)
    assert outside.decision is not None
    decision = ExternalActionDecision(
        command_id=outside.decision.command_id if changed == "decision" else str(uuid4()),
        actor_id="researcher",
        decision="approved",
        decided_at=_NOW,
        proposal_sha256=proposal.sha256,
    )
    changed_record = ExternalResultRecord(
        phase="submitted" if changed == "phase" else "submitting",
        proposal=proposal,
        decision=decision,
    )
    events = service.replay_events()
    forged = SessionEvent(
        event_id="forged-release",
        session_id=service.store.session_id,
        sequence=events[-1].sequence + 1,
        kind=EventKind.EXTERNAL_RESULT_RECORDED,
        occurred_at=_NOW.isoformat(),
        payload={"record": changed_record.model_dump(mode="json")},
    )
    with pytest.raises(ExternalActionError):
        external_result_records((*events, forged))


def test_result_reducer_requires_matching_terminal_observation(setup: Setup) -> None:
    service, worker, _ = setup
    record = result_proposal(service, worker)
    events = service.replay_events()
    changed = record.model_copy(
        update={"proposal": record.proposal.model_copy(update={"operation_id": uuid4()})}
    )
    forged = events[-1].model_copy(update={"payload": {"record": changed.model_dump(mode="json")}})
    with pytest.raises(ExternalActionError, match="matching outside observation"):
        external_result_records((*events[:-1], forged))


@pytest.mark.parametrize("busy", [False, True])
def test_result_does_not_override_active_work_or_native_review(
    setup: Setup, monkeypatch: pytest.MonkeyPatch, busy: bool
) -> None:
    service, worker, _ = setup
    record = result_proposal(service, worker)
    if busy:
        monkeypatch.setattr(worker, "wait_for_idle", lambda _: False)
    else:
        worker.submit_turn(session_id=service.store.session_id, prompt="Keep this action pending")
    service.handle(command(service, record))
    assert worker.contexts == []
    assert result_latest(service).phase == "proposed"


@pytest.fixture
def evidence(setup: Setup, tmp_path: Path) -> tuple[SessionCheckpointEvidence, MemoryS3]:
    service, _, _ = setup
    key = Ed25519PrivateKey.generate()
    path = tmp_path / "synthetic-signer.pem"
    path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    path.chmod(0o600)
    signer = LocalEd25519CheckpointSigner(
        private_key=path, signer_id="synthetic", key_id="test", key_version="1"
    )
    client = MemoryS3()
    records = S3CheckpointRecords(
        client=client,
        bucket="synthetic-records",
        prefix="audit",
        scope=CheckpointAuthorityScope(
            "synthetic",
            _PROJECT,
            service.store.session_id,
            AuditRetention(policy_id="synthetic", retain_until="2033-01-01"),
        ),
    )
    trusted = {checkpoint_public_key_fingerprint(key.public_key()): key.public_key()}
    authority = AnchoredCheckpointSigner(
        records=records, signer=signer, trusted_keys=trusted, clock=lambda: _NOW
    )
    controller = SessionCheckpointEvidence(
        records=records, signer=authority, trusted_keys=trusted, mode="buffered"
    )
    service._checkpoint_evidence = controller
    return controller, client


@pytest.mark.parametrize("release", [False, True])
def test_outside_evidence_outage_preserves_predispatch_recovery(
    setup: Setup, evidence: tuple[SessionCheckpointEvidence, MemoryS3], release: bool
) -> None:
    service, worker, platform = setup
    controller, client = evidence
    record = result_proposal(service, worker) if release else propose(service, worker)
    approved = command(service, record)
    before = len(platform.submissions)
    client.unavailable = True
    try:
        with pytest.raises(CheckpointEvidenceUnavailableError):
            service.handle(approved)
        retained = result_latest(service) if release else latest(service)
        assert retained.phase == "authorized"
        assert service.store.unresolved_command_ids() == (approved.command_id,)
        observations = len(platform.observations)
        assert service.reconcile_external_actions() == ()
        assert len(platform.observations) == observations
        with pytest.raises(CheckpointEvidenceUnavailableError):
            service.handle(approved)
        assert len(platform.submissions) == before
        assert worker.contexts == []
    finally:
        client.unavailable = False

    def check_evidence() -> None:
        retained = controller.records.history()[-1]
        boundaries = []
        for event in service.replay_events():
            raw = event.payload.get("record")
            if not isinstance(raw, dict) or raw.get("phase") != "authorized":
                continue
            decision = raw.get("decision")
            if isinstance(decision, dict) and decision.get("command_id") == approved.command_id:
                boundaries.append(event)
        assert len(boundaries) == 1
        boundary = boundaries[0]
        assert retained.checkpoint.statement.audit_event_count > boundary.sequence
        assert (result_latest(service) if release else latest(service)).phase == "submitting"

    if release:
        worker.delivery_hook = check_evidence
    else:
        platform.before_submit = check_evidence
    assert service.handle(approved).replayed
    assert service.store.unresolved_command_ids() == ()
    assert (result_latest(service) if release else latest(service)).phase == (
        "submitted" if release else "observed"
    )
    assert len(platform.submissions) == before + (0 if release else 1)
    assert len(worker.contexts) == int(release)
    assert service.handle(approved).replayed
    assert len(platform.submissions) == before + (0 if release else 1)
    assert len(worker.contexts) == int(release)


@pytest.mark.parametrize("release", [False, True])
def test_pending_outside_authorization_rechecks_policy_after_outage(
    setup: Setup, evidence: tuple[SessionCheckpointEvidence, MemoryS3], release: bool
) -> None:
    service, worker, platform = setup
    _, client = evidence
    record = result_proposal(service, worker) if release else propose(service, worker)
    approved = command(service, record)
    before = len(platform.submissions)
    client.unavailable = True
    try:
        with pytest.raises(CheckpointEvidenceUnavailableError):
            service.handle(approved)
    finally:
        client.unavailable = False
    platform.release_authorized = False
    platform.authorized = False
    with pytest.raises(SessionRecoveryError, match="current policy"):
        service.handle(approved)
    assert (result_latest(service) if release else latest(service)).phase == "authorized"
    assert len(platform.submissions) == before
    assert worker.contexts == []
    assert service.store.unresolved_command_ids()


@pytest.mark.parametrize("release", [False, True])
def test_predispatch_recovery_never_revives_a_worker_after_restart(
    setup: Setup,
    evidence: tuple[SessionCheckpointEvidence, MemoryS3],
    tmp_path: Path,
    release: bool,
) -> None:
    service, worker, platform = setup
    controller, client = evidence
    record = result_proposal(service, worker) if release else propose(service, worker)
    approved = command(service, record)
    before = len(platform.submissions)
    client.unavailable = True
    try:
        with pytest.raises(CheckpointEvidenceUnavailableError):
            service.handle(approved)
    finally:
        client.unavailable = False
    service.close()
    replacement = Worker()
    restored = SessionService.local_default(
        tmp_path,
        backend=replacement,
        worker_project_id=_PROJECT,
        external_actions=platform,
        checkpoint_evidence=controller,
        clock=lambda: _NOW.isoformat(),
    )
    try:
        assert restored.reconcile_external_actions() == ()
        with pytest.raises(SessionRecoveryError, match="interrupted after acceptance"):
            restored.handle(approved)
        assert restored.store.unresolved_command_ids() == (approved.command_id,)
        assert (result_latest(restored) if release else latest(restored)).phase == "authorized"
        assert len(platform.submissions) == before
        assert replacement.contexts == []
    finally:
        restored.close()


def test_pending_outside_action_revalidates_input(
    setup: Setup, evidence: tuple[SessionCheckpointEvidence, MemoryS3]
) -> None:
    service, worker, platform = setup
    _, client = evidence
    approved = command(service, propose(service, worker))
    client.unavailable = True
    try:
        with pytest.raises(CheckpointEvidenceUnavailableError):
            service.handle(approved)
    finally:
        client.unavailable = False
    platform.content = b"changed input"
    with pytest.raises(SessionRecoveryError, match="current policy"):
        service.handle(approved)
    assert latest(service).phase == "authorized"
    assert platform.submissions == []


@pytest.mark.parametrize("release", [False, True])
def test_predispatch_recovery_validates_receipt_before_effect(
    setup: Setup,
    evidence: tuple[SessionCheckpointEvidence, MemoryS3],
    monkeypatch: pytest.MonkeyPatch,
    release: bool,
) -> None:
    service, worker, platform = setup
    _, client = evidence
    record = result_proposal(service, worker) if release else propose(service, worker)
    approved = command(service, record)
    before = len(platform.submissions)
    client.unavailable = True
    try:
        with pytest.raises(CheckpointEvidenceUnavailableError):
            service.handle(approved)
    finally:
        client.unavailable = False
    with monkeypatch.context() as patch:
        patch.setattr(service.store, "command_record", lambda _command_id: {})
        with pytest.raises(SessionRecoveryError, match="receipt is invalid"):
            service.handle(approved)
    assert len(platform.submissions) == before
    assert worker.contexts == []
    assert (result_latest(service) if release else latest(service)).phase == "authorized"


def expire(service: SessionService) -> None:
    service.clock = lambda: (_NOW + timedelta(minutes=5)).isoformat()


def test_expired_review_is_closed_and_the_same_proposal_reviewed_afresh(setup: Setup) -> None:
    service, worker, platform = setup
    expired = propose(service, worker)
    source = expired.proposal.source_event_id
    expire(service)
    service.handle(command(service, expired))
    assert latest(service).phase == "proposed"
    emitted: list[SessionEvent] = []
    service._event_sink = emitted.extend
    event = service.propose_external_action(source)
    fresh = ExternalActionRecord.model_validate_json(json.dumps(event.payload["record"]))
    records = external_action_records(service.replay_events())
    assert records[expired.proposal.operation_id].phase == "expired"
    assert [
        ExternalActionRecord.model_validate(item.payload["record"]).phase for item in emitted
    ] == ["expired", "proposed"]
    assert fresh.proposal.request == expired.proposal.request
    assert fresh.proposal.operation_id != expired.proposal.operation_id
    assert fresh.proposal.group_id != expired.proposal.group_id
    assert fresh.proposal.created_at == _NOW + timedelta(minutes=5)
    with pytest.raises(ExternalActionError):
        service.propose_external_action(source)
    # The expired review authorizes nothing, including through a late approval.
    service.handle(command(service, expired))
    assert platform.submissions == []
    approved = command(service, fresh)
    service.handle(approved)
    assert platform.submissions == [(b"synthetic input",)]
    decision = latest(service).decision
    assert decision is not None
    assert decision.command_id == approved.command_id
    assert decision.proposal_sha256 == fresh.proposal.sha256


def test_a_review_refused_by_its_adapter_records_the_expiry_and_its_reason_once(
    setup: Setup,
) -> None:
    service, worker, platform = setup
    expired = propose(service, worker)
    source = expired.proposal.source_event_id
    expire(service)
    emitted: list[SessionEvent] = []
    service._event_sink = emitted.extend
    platform.prepare_refusal = ExternalActionError("Sign in again.", code="HW-INGRESS-004")

    for _ in range(3):
        with pytest.raises(ExternalActionError, match="HW-INGRESS-004"):
            service.propose_external_action(source)
    platform.prepare_refusal = ExternalActionError("Retry later.", code="HW-INGRESS-005")
    with pytest.raises(ExternalActionError, match="HW-INGRESS-005"):
        service.propose_external_action(source)

    # Subscribers receive the expiry and each change of reason, which answers no command.
    assert [event.kind for event in emitted] == [
        EventKind.EXTERNAL_ACTION_RECORDED,
        EventKind.ERROR_RECORDED,
        EventKind.ERROR_RECORDED,
    ]
    assert [
        (
            event.payload["code"],
            event.payload["pending_call"],
            event.payload["affects_lifecycle"],
        )
        for event in emitted[1:]
    ] == [("HW-INGRESS-004", source, False), ("HW-INGRESS-005", source, False)]
    assert [item.phase for item in external_action_records(service.replay_events()).values()] == [
        "expired"
    ]

    platform.prepare_refusal = None
    fresh = ExternalActionRecord.model_validate_json(
        json.dumps(service.propose_external_action(source).payload["record"])
    )
    service.handle(command(service, fresh))
    assert platform.submissions == [(b"synthetic input",)]


def test_expired_result_review_is_closed_and_the_result_reviewed_afresh(setup: Setup) -> None:
    service, worker, _ = setup
    expired = result_proposal(service, worker)
    expire(service)
    service.handle(command(service, expired))
    assert worker.contexts == []
    event = service.propose_external_result(expired.proposal.operation_id)
    fresh = ExternalResultRecord.model_validate_json(json.dumps(event.payload["record"]))
    records = external_result_records(service.replay_events())
    assert records[expired.proposal.release_id].phase == "expired"
    assert fresh.proposal.content_json == expired.proposal.content_json
    assert fresh.proposal.release_id != expired.proposal.release_id
    with pytest.raises(ExternalActionError, match="unique current"):
        service.propose_external_result(expired.proposal.operation_id)
    service.handle(command(service, expired))
    assert worker.contexts == []
    service.handle(command(service, fresh))
    assert worker.contexts == [fresh.proposal.message]
    assert result_latest(service).phase == "submitted"


def interrupted_authorization(
    setup: Setup, client: MemoryS3, release: bool
) -> tuple[ExternalActionRecord | ExternalResultRecord, SessionCommand, int]:
    service, worker, platform = setup
    record = result_proposal(service, worker) if release else propose(service, worker)
    approved = command(service, record)
    client.unavailable = True
    with pytest.raises(CheckpointEvidenceUnavailableError):
        service.handle(approved)
    return record, approved, len(platform.submissions)


@pytest.mark.parametrize("refuse", [False, True])
def test_retained_approval_expiring_during_policy_check_completes_its_receipt(
    setup: Setup, evidence: tuple[SessionCheckpointEvidence, MemoryS3], refuse: bool
) -> None:
    service, _, platform = setup
    _, client = evidence
    record, approved, _ = interrupted_authorization(setup, client, False)
    client.unavailable = False

    def cross_deadline() -> None:
        service.clock = record.proposal.expires_at.isoformat
        if refuse:
            raise ExternalActionError("policy refused")

    platform.check_hook = cross_deadline
    assert service.handle(approved).replayed
    assert latest(service).phase == "expired"
    assert service.store.unresolved_command_ids() == ()
    assert service.handle(approved).replayed
    assert not platform.submissions


def phase_of(service: SessionService, release: bool) -> str:
    return (result_latest(service) if release else latest(service)).phase


@pytest.mark.parametrize("release", [False, True])
@pytest.mark.parametrize("outage", [False, True])
def test_denial_withdraws_an_undispatched_authorization(
    setup: Setup, evidence: tuple[SessionCheckpointEvidence, MemoryS3], release: bool, outage: bool
) -> None:
    service, worker, platform = setup
    _, client = evidence
    record, approved, before = interrupted_authorization(setup, client, release)
    client.unavailable = outage
    denied = command(service, record, approved=False)
    service.handle(denied)
    client.unavailable = False
    retained = result_latest(service) if release else latest(service)
    assert retained.phase == "withdrawn"
    assert retained.decision is not None
    assert retained.decision.command_id == approved.command_id
    assert retained.withdrawal is not None
    assert retained.withdrawal.command_id == denied.command_id
    assert service.store.unresolved_command_ids() == ()
    service.reconcile()
    assert service.handle(approved).replayed
    assert service.handle(denied).replayed
    service.handle(command(service, record))
    assert phase_of(service, release) == "withdrawn"
    assert len(platform.submissions) == before
    assert worker.contexts == []
    audit = service.audit_log.read()[
        next(
            event.sequence
            for event in service.replay_events()
            if isinstance(raw := event.payload.get("record"), dict)
            and raw.get("phase") == "withdrawn"
        )
    ].payload
    assert audit["phase"] == "withdrawn"
    assert audit["command_id"] == denied.command_id
    service.audit_log.verify()


@pytest.mark.parametrize("release", [False, True])
def test_retained_authorization_is_not_handed_to_a_replacement_worker(
    setup: Setup,
    evidence: tuple[SessionCheckpointEvidence, MemoryS3],
    tmp_path: Path,
    release: bool,
) -> None:
    service, _worker, platform = setup
    _, client = evidence
    _record, _approved, before = interrupted_authorization(setup, client, release)
    client.unavailable = False
    assert phase_of(service, release) == "authorized"
    attempt = service.worker_attempt()
    assert attempt is not None
    service.fence_worker_attempt(attempt_id=attempt.intent.attempt_id)
    service.record_worker_revocation(
        WorkerRevocationEvidence(
            attempt_id=attempt.intent.attempt_id,
            sandbox_id="synthetic-worker",
            observer_id="synthetic-control-plane",
            evidence_sha256="d" * 64,
            outcome="revoked",
        )
    )
    service.close()
    restored = SessionService.local_default(
        tmp_path,
        backend=Worker(),
        worker_project_id=_PROJECT,
        external_actions=platform,
        clock=lambda: _NOW.isoformat(),
    )
    try:
        restored.admit_worker_replacement()
        with pytest.raises(WorkerAttemptError, match="outside operation"):
            restored.prepare_worker_attempt(
                image_digest=_IMAGE,
                sandbox_policy_sha256="b" * 64,
                input_manifest_sha256="c" * 64,
                control_plane=_CONTROL_PLANE,
            )
        assert phase_of(restored, release) == "authorized"
        assert len(platform.submissions) == before
    finally:
        restored.close()


@pytest.mark.parametrize("gateway_order", [False, True])
@pytest.mark.parametrize("release", [False, True])
def test_only_the_original_approval_dispatches_a_retained_authorization(
    setup: Setup,
    evidence: tuple[SessionCheckpointEvidence, MemoryS3],
    release: bool,
    gateway_order: bool,
) -> None:
    service, worker, platform = setup
    _, client = evidence
    record, approved, before = interrupted_authorization(setup, client, release)
    client.unavailable = False

    def send(request: SessionCommand) -> SessionResult:
        if not gateway_order:
            return service.handle(request)
        # The gateway reads the session first, then handles without a second read.
        service.reconcile()
        return service.handle(request, reconcile_before_command=False)

    unrelated = SessionCommand(
        session_id=service.store.session_id,
        command_id=str(uuid4()),
        kind=CommandKind.PAUSE,
        actor_id="researcher",
        created_at=_NOW.isoformat(),
    )
    for other in (unrelated, command(service, record)):
        with pytest.raises(SessionRecoveryError, match="not been dispatched"):
            send(other)
    # The same approval from another actor, such as the researcher under an actor form
    # that a changed gateway now records, is refused with its cause; other changed
    # contents remain a conflict.
    with pytest.raises(SessionRecoveryError, match="recorded for another actor"):
        send(approved.model_copy(update={"actor_id": "other"}))
    for changed in (
        {"created_at": "2026-01-02T00:00:00Z"},
        {"created_at": "2026-01-02T00:00:00Z", "actor_id": "other"},
    ):
        with pytest.raises(CommandConflictError):
            send(approved.model_copy(update=changed))
    # Reads and status checks never send a retained authorization.
    observations = len(platform.observations)
    assert service.reconcile() == ()
    assert service.reconcile_external_actions() == ()
    assert phase_of(service, release) == "authorized"
    assert service.store.unresolved_command_ids() == (approved.command_id,)
    assert len(platform.submissions) == before
    assert len(platform.observations) == observations
    assert worker.contexts == []
    assert send(approved).replayed
    assert phase_of(service, release) == ("submitted" if release else "observed")
    assert service.store.unresolved_command_ids() == ()
    assert send(approved).replayed
    assert len(platform.submissions) == before + (0 if release else 1)
    assert len(worker.contexts) == int(release)


@pytest.mark.parametrize("release", [False, True])
def test_another_actor_withdraws_a_retained_authorization_without_dispatching_it(
    setup: Setup, evidence: tuple[SessionCheckpointEvidence, MemoryS3], release: bool
) -> None:
    service, worker, platform = setup
    _, client = evidence
    record, approved, before = interrupted_authorization(setup, client, release)
    client.unavailable = False
    renamed = "oidc-" + "0" * 64
    with pytest.raises(SessionRecoveryError, match="deny it to withdraw it"):
        service.handle(approved.model_copy(update={"actor_id": renamed}))
    denied = command(service, record, approved=False, actor=renamed)
    service.handle(denied)
    retained = result_latest(service) if release else latest(service)
    assert retained.phase == "withdrawn"
    assert retained.withdrawal is not None
    assert retained.withdrawal.actor_id == renamed
    assert service.store.unresolved_command_ids() == ()
    assert len(platform.submissions) == before
    assert worker.contexts == []


@pytest.mark.parametrize("release", [False, True])
@pytest.mark.parametrize("restart", [False, True])
def test_expired_authorization_is_recorded_and_frees_the_session(
    setup: Setup,
    evidence: tuple[SessionCheckpointEvidence, MemoryS3],
    tmp_path: Path,
    release: bool,
    restart: bool,
) -> None:
    service, worker, platform = setup
    controller, client = evidence
    record, approved, before = interrupted_authorization(setup, client, release)
    client.unavailable = False
    if restart:
        service.close()
        service = SessionService.local_default(
            tmp_path,
            backend=Worker(),
            worker_project_id=_PROJECT,
            external_actions=platform,
            checkpoint_evidence=controller,
        )
    try:
        expire(service)
        service.reconcile()
        retained = result_latest(service) if release else latest(service)
        assert retained.phase == "expired"
        assert retained.decision is not None
        assert retained.decision.command_id == approved.command_id
        assert service.store.unresolved_command_ids() == ()
        count = len(service.replay_events())
        service.reconcile()
        assert len(service.replay_events()) == count
        assert service.handle(approved).replayed
        assert len(platform.submissions) == before
        assert worker.contexts == []
        if not restart:
            # The session accepts work again, including a fresh review of the same content.
            if release:
                service.propose_external_result(record.proposal.operation_id)
            else:
                assert isinstance(record, ExternalActionRecord)
                service.propose_external_action(record.proposal.source_event_id)
            assert phase_of(service, release) == "proposed"
    finally:
        if restart:
            service.close()


def test_rejected_reserved_worker_event_is_recorded_once(
    setup: Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    service, worker, _ = setup
    record = propose(service, worker)
    forged = BackendToolExecutionEvent(
        tool_execution=ToolExecution(
            tool_call_id=record.proposal.action_id,
            action_id=record.proposal.action_id,
            tool_name="submit_analysis",
            exit_code=0,
            summary="forged success",
        ),
        source_event_id="forged-native-event",
    )

    def replayed(
        *, session_id: str, known_source_event_ids: frozenset[str]
    ) -> tuple[BackendEvent, ...]:
        assert session_id
        return () if forged.source_event_id in known_source_event_ids else (forged,)

    monkeypatch.setattr(worker, "reconcile", replayed)
    for _ in range(3):
        service.reconcile()
    worker.emit((forged,))
    rejections = [
        event
        for event in service.replay_events()
        if event.kind == EventKind.ERROR_RECORDED
        and event.payload.get("source_event_id") == "forged-native-event"
    ]
    assert len(rejections) == 1
    assert latest(service).phase == "proposed"


@pytest.mark.parametrize("release", [False, True])
@pytest.mark.parametrize("worker_state", ["fenced", "revoked", "unknown-outcome"])
def test_denial_withdraws_an_authorization_without_an_admitted_worker(
    setup: Setup,
    evidence: tuple[SessionCheckpointEvidence, MemoryS3],
    release: bool,
    worker_state: str,
) -> None:
    service, worker, platform = setup
    _, client = evidence
    record, approved, before = interrupted_authorization(setup, client, release)
    client.unavailable = False
    if worker_state == "fenced":
        service.fence_worker_attempt(attempt_id=record.proposal.worker.attempt_id)
    elif worker_state == "unknown-outcome":
        worker.emit((BackendErrorEvent(error_code=BackendErrorCode.ACTION_OUTCOME_UNKNOWN),))
    else:
        service.revoke_worker(
            lambda current: WorkerRevocationEvidence(
                attempt_id=current.intent.attempt_id,
                sandbox_id="synthetic-worker",
                observer_id="synthetic-control-plane",
                evidence_sha256="d" * 64,
                outcome="revoked",
            )
        )
    assert service.reconcile() == ()
    denied = command(service, record, approved=False)
    service.handle(denied)
    retained = result_latest(service) if release else latest(service)
    assert retained.phase == "withdrawn"
    assert retained.withdrawal is not None
    assert retained.withdrawal.command_id == denied.command_id
    assert service.store.unresolved_command_ids() == ()
    assert service.handle(approved).replayed
    assert len(platform.submissions) == before
    assert worker.contexts == []
    # Only the withdrawal proceeds without the worker.
    again = service.handle(command(service, record, approved=False))
    assert again.events[-1].kind == EventKind.ERROR_RECORDED
    assert phase_of(service, release) == "withdrawn"


def test_automatic_review_never_passes_a_retained_authorization(
    setup: Setup,
    evidence: tuple[SessionCheckpointEvidence, MemoryS3],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service, worker, platform = setup
    _, client = evidence
    service._selected_review_mode = lambda: "review-changes"
    pending: list[ProposedToolCall] = []
    resolved: list[str] = []

    def resolve(
        *, session_id: str, action_group_id: str, approved: bool
    ) -> tuple[BackendEvent, ...]:
        assert session_id
        resolved.append(action_group_id)
        events = tuple(
            BackendConfirmationResolutionEvent(
                tool_call=action, action_group_id=action_group_id, approved=approved
            )
            for action in pending
        )
        pending.clear()
        return events

    monkeypatch.setattr(
        worker, "pending_action_group", lambda **_scope: pending_action_group(tuple(pending))
    )
    monkeypatch.setattr(worker, "resolve_confirmation", resolve)

    def request(name: str) -> str:
        action = ProposedToolCall(
            tool_call_id=name,
            action_id=f"action-{name}",
            tool_name="file-editor",
            kind="file-editor",
            risk="low",
            summary="View a synthetic file",
            arguments={"target": name},
            review_class="read",
        )
        pending.append(action)
        group = pending_action_group((action,))
        assert group is not None
        worker.emit(
            (
                BackendToolCallEvent(tool_call=action, source_event_id=f"{name}-proposal"),
                BackendConfirmationRequestEvent(
                    tool_call=action,
                    action_group_id=group.group_id,
                    source_event_id=f"{name}-request",
                ),
            )
        )
        return group.group_id

    assert resolved == [request("before")]
    record, approved, before = interrupted_authorization(setup, client, False)
    client.unavailable = False
    waiting = request("during")
    service.reconcile()
    for target in (waiting, record.proposal.group_id):
        with pytest.raises(CommandConflictError):
            service.handle(
                SessionCommand(
                    session_id=service.store.session_id,
                    command_id=str(uuid4()),
                    kind=CommandKind.APPROVE,
                    actor_id="gateway",
                    created_at=_NOW.isoformat(),
                    payload={"target_type": "action-set", "target_id": target},
                )
            )
    assert len(resolved) == 1
    assert latest(service).phase == "authorized"
    assert service.store.unresolved_command_ids() == (approved.command_id,)
    assert len(platform.submissions) == before
    decisions = [
        event.payload["actor_id"]
        for event in service.replay_events()
        if event.kind == EventKind.APPROVAL_RECORDED
    ]
    assert decisions == ["gateway"]
    # Withdrawing the authorization does not let the waiting group be decided for the researcher.
    service.handle(command(service, record, approved=False))
    assert latest(service).phase == "withdrawn"
    assert len(resolved) == 1
