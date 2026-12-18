# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

from __future__ import annotations

import shutil
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from threading import Event, RLock, Thread, Timer
from time import monotonic, sleep
from typing import Literal, Never, cast
from unittest.mock import Mock
from uuid import uuid4

import pytest
from pydantic import AnyHttpUrl, SecretStr

from heartwood.core_adapter import (
    BackendConfirmationRequestEvent,
    BackendErrorCode,
    BackendErrorEvent,
    BackendLifecycle,
    BackendLifecycleEvent,
    FileSessionStore,
    ProposedToolCall,
    SessionRecoveryError,
    SessionResult,
    SessionService,
)
from heartwood.core_adapter.external_actions import ExternalActionAdapter
from heartwood.core_adapter.worker_attempts import (
    WorkerAttemptError,
    WorkerAttemptIntent,
    WorkerAttemptLease,
    WorkerAttemptRecord,
    WorkerControlPlane,
    WorkerControlPlaneError,
    WorkerControlPlaneRemoval,
    WorkerGatewayCapabilityError,
    WorkerRevocationEvidence,
    WorkerRuntimeBinding,
    current_worker_attempt,
)
from heartwood.gateway import ProjectContext, SessionGateway
from heartwood.gateway._model_settings import ModelProfile, ModelSettings, ModelSettingsError
from heartwood.gateway._openhands_sdk import (
    OpenHandsSdkBackend,
    OpenHandsSdkError,
    WorkerConversationContext,
)
from heartwood.gateway._session_projection import (
    SessionLifecycle,
    SessionProjection,
    project_session,
)
from heartwood.gateway._worker_events import AdmittedWorkerWorkspace
from heartwood.gateway.worker_sessions import WorkerSessionPlan, WorkerSessionRequest
from heartwood.schemas import PolicyProfile
from heartwood.session import CommandKind, EventKind, SessionCommand
from heartwood.skills import SkillManifest

_CONTROL_PLANE = WorkerControlPlane(
    control_plane_sha256="1" * 64, container_runtime_sha256="2" * 64
)


class Platform:
    def __init__(self) -> None:
        self.gateway: SessionGateway | None = None
        self.fail: Literal["prepare", "launch", "connect", "catalog", "lease", "revoke"] | None = (
            None
        )
        self.calls: list[str] = []
        self.lease: WorkerAttemptLease | None = None

    def prepare(self, request: WorkerSessionRequest) -> WorkerSessionPlan:
        assert self.gateway is not None
        service = self.gateway._services[request.session_id]
        assert request.policy == service.policy_profile
        self.calls.append("prepare")
        if self.fail == "prepare":
            raise RuntimeError("synthetic preparation failure")

        def launch(intent: WorkerAttemptIntent) -> WorkerRuntimeBinding:
            self.calls.append("launch")
            assert self.gateway is not None
            service = self.gateway._services[request.session_id]
            retained = service.worker_attempt()
            assert retained is not None
            assert retained.phase == "prepared"
            assert retained.intent == intent
            service.audit_log.verify()
            if self.fail == "launch":
                raise TimeoutError("synthetic uncertain creation")
            return WorkerRuntimeBinding(
                sandbox_id="synthetic-worker",
                generation="synthetic-generation",
                endpoint=AnyHttpUrl("http://worker.test"),
                image_digest=intent.image_digest,
                sandbox_policy_sha256=intent.sandbox_policy_sha256,
            )

        def connect(lease: WorkerAttemptLease) -> WorkerConversationContext:
            self.calls.append("connect")
            self.lease = lease
            if self.fail == "connect":
                raise RuntimeError("synthetic connection failure")
            workspace = AdmittedWorkerWorkspace.model_construct(
                host="http://worker.test", working_dir="/workspace", attempt=lease, tool_modules=()
            )
            if self.fail == "lease":
                workspace = workspace.model_copy(
                    update={
                        "attempt": WorkerAttemptLease(
                            WorkerAttemptRecord(
                                phase="active", intent=lease.intent, runtime=lease.runtime
                            ),
                            owns_writer=lambda: True,
                        )
                    }
                )
            return WorkerConversationContext(
                workspace,
                SecretStr("synthetic-placeholder"),
                specialist_catalog_sha256=(
                    "0" * 64 if self.fail == "catalog" else request.specialists.fingerprint
                ),
            )

        def revoke(record: WorkerAttemptRecord) -> WorkerRevocationEvidence:
            self.calls.append("revoke")
            assert record.phase == "fenced"
            assert self.lease is None or not self.lease.active
            if self.fail == "revoke":
                raise TimeoutError("synthetic uncertain revocation")
            return WorkerRevocationEvidence(
                attempt_id=record.intent.attempt_id,
                sandbox_id=record.runtime.sandbox_id if record.runtime else None,
                observer_id="synthetic-outside-observer",
                evidence_sha256="e" * 64,
                outcome="revoked" if record.runtime else "not-created",
            )

        return WorkerSessionPlan(
            "sha256:" + "a" * 64, "b" * 64, "c" * 64, launch, connect, revoke, _CONTROL_PLANE
        )


def _waiting_for(event: Event) -> Callable[[], None]:
    """Return a release preparation that waits up to ten seconds for the event."""

    def wait() -> None:
        event.wait(10)

    return wait


def configured_gateway(
    tmp_path: Path,
    platform: Platform,
    *,
    external_actions_factory: Callable[[str], ExternalActionAdapter] | None = None,
) -> SessionGateway:
    project_root = tmp_path / "project"
    project_root.mkdir()
    identity = uuid4()
    project = ProjectContext(
        project_root, protected_state=tmp_path / "protected" / str(identity), project_id=identity
    )
    profile = ModelProfile(
        profile_id="synthetic",
        model="openai/synthetic",
        base_url="http://127.0.0.1:9999/v1",
        policy_endpoint="http://127.0.0.1:9999/v1/chat/completions",
        credential_kind="none",
    )
    gateway = SessionGateway(
        project=project,
        worker_plan_factory=platform.prepare,
        env={},
        external_actions_factory=external_actions_factory,
    )
    platform.gateway = gateway
    gateway.config_store.save(
        replace(
            gateway.config_store.load(),
            model_settings=ModelSettings(active_profile=profile.profile_id, profiles=(profile,)),
            policy=PolicyProfile(
                policy_id="synthetic",
                platform_id="generic",
                allowed_model_endpoints=(profile.policy_endpoint,),
            ),
        )
    )
    return gateway


def test_gateway_launches_once_after_durable_intent_and_revokes_before_release(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    platform = Platform()
    gateway = configured_gateway(tmp_path, platform)

    def reject_credential_lookup(*_args: object, **_kwargs: object) -> dict[str, str]:
        pytest.fail("Worker backend resolved gateway credentials")

    monkeypatch.setattr(gateway, "_credential_environment", reject_credential_lookup)
    service = gateway._service("session-worker")
    backend = service.backend
    assert isinstance(backend, OpenHandsSdkBackend)
    assert backend.env == {}
    assert backend._worker_context is not None
    assert platform.calls == []
    context = backend._worker_context()
    assert backend._worker_context() is context
    assert platform.calls == ["prepare", "launch", "connect"]
    assert bool(service.store.owns_writer)
    gateway.stop()
    assert platform.calls == ["prepare", "launch", "connect", "revoke"]
    assert not context.workspace.attempt.active
    assert not bool(service.store.owns_writer)
    assert not (gateway.project.root / ".heartwood").exists()


@pytest.mark.parametrize("failure", ["prepare", "launch", "connect", "catalog", "lease"])
def test_failed_worker_initialization_is_not_retried_or_replaced_with_local(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure: Literal["prepare", "launch", "connect", "catalog", "lease"],
) -> None:
    platform = Platform()
    platform.fail = failure
    gateway = configured_gateway(tmp_path, platform)

    def reject_local(*_args: object, **_kwargs: object) -> None:
        pytest.fail("Local fallback was used")

    monkeypatch.setattr(OpenHandsSdkBackend, "_default_conversation_factory", reject_local)
    service = gateway._service("session-worker")
    backend = service.backend
    assert isinstance(backend, OpenHandsSdkBackend)
    try:
        with pytest.raises((RuntimeError, WorkerAttemptError)):
            backend._get_conversation()
        with pytest.raises(WorkerAttemptError, match="reconciliation"):
            backend._get_conversation()
        assert platform.calls.count("prepare") == 1
        assert platform.calls.count("launch") <= 1
        if failure == "prepare":
            assert service.worker_attempt() is None
        else:
            assert _settles(service, "revoked")
            assert platform.calls.count("revoke") == 1
    finally:
        platform.fail = None
        gateway.stop()
    assert platform.calls.count("revoke") == (0 if failure == "prepare" else 1)


def _settles(service: SessionService, phase: str) -> bool:
    deadline = monotonic() + 10
    while monotonic() < deadline:
        record = service.worker_attempt()
        if record is not None and record.phase == phase:
            return True
        sleep(0.01)
    return False


def test_fenced_worker_is_revoked_without_waiting_for_session_close(tmp_path: Path) -> None:
    platform = Platform()
    gateway = configured_gateway(tmp_path, platform)
    service = gateway._service("session-worker")
    backend = service.backend
    assert isinstance(backend, OpenHandsSdkBackend)
    assert backend._worker_context is not None
    lease = backend._worker_context().workspace.attempt
    started, release = Event(), Event()
    prepare = platform.prepare

    def revoke(record: WorkerAttemptRecord) -> WorkerRevocationEvidence:
        started.set()
        assert release.wait(timeout=10)
        return WorkerRevocationEvidence(
            attempt_id=record.intent.attempt_id,
            sandbox_id="synthetic-worker",
            observer_id="synthetic-outside-observer",
            evidence_sha256="e" * 64,
            outcome="revoked",
        )

    worker = gateway._worker_sessions[id(service)]
    assert worker._plan is not None
    worker._plan = replace(worker._plan, revoke=revoke)
    try:
        lease.fence()
        lease.fence()
        # The caller that fenced has returned while the control plane is still being asked.
        assert started.wait(timeout=10)
        fenced = service.worker_attempt()
        assert fenced is not None
        assert fenced.phase == "fenced"
        release.set()
        assert _settles(service, "revoked")
        assert platform.calls == ["prepare", "launch", "connect"]
        assert prepare is not None
    finally:
        release.set()
        gateway.stop()
    assert platform.calls == ["prepare", "launch", "connect"]
    assert not service.store.owns_writer


def test_failed_prompt_revocation_leaves_the_attempt_fenced_for_close(tmp_path: Path) -> None:
    platform = Platform()
    gateway = configured_gateway(tmp_path, platform)
    service = gateway._service("session-worker")
    backend = service.backend
    assert isinstance(backend, OpenHandsSdkBackend)
    assert backend._worker_context is not None
    lease = backend._worker_context().workspace.attempt
    platform.fail = "revoke"
    lease.fence()
    deadline = monotonic() + 10
    while platform.calls.count("revoke") < 1 and monotonic() < deadline:
        sleep(0.01)
    assert _settles(service, "fenced")
    with pytest.raises(ExceptionGroup, match="unable to close"):
        gateway.stop()
    assert platform.calls.count("revoke") == 2
    assert bool(service.store.owns_writer)
    platform.fail = None
    gateway.stop()
    assert platform.calls.count("revoke") == 3
    assert _settles(service, "revoked")


def test_failed_revocation_retains_service_and_writer_until_retry(tmp_path: Path) -> None:
    platform = Platform()
    gateway = configured_gateway(tmp_path, platform)
    service = gateway._service("session-worker")
    backend = service.backend
    assert isinstance(backend, OpenHandsSdkBackend)
    assert backend._worker_context is not None
    context = backend._worker_context()
    platform.fail = "revoke"
    with pytest.raises(ExceptionGroup, match="unable to close"):
        gateway.stop()
    # A service whose revocation is not observed is never cached again.
    assert "session-worker" not in gateway._services
    assert gateway._releasing["session-worker"][0] is service
    assert bool(service.store.owns_writer)
    assert not context.workspace.attempt.active
    failed = platform.calls.count("revoke")
    platform.fail = None
    gateway.stop()
    assert not bool(service.store.owns_writer)
    assert platform.calls.count("launch") == 1
    assert platform.calls.count("revoke") == failed + 1


def test_managed_workers_reject_local_state(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="protected state"):
        SessionGateway(project=ProjectContext(tmp_path), worker_plan_factory=Platform().prepare)


def test_managed_workers_reject_local_backend_override(tmp_path: Path) -> None:
    identity = uuid4()
    workspace = tmp_path / "project"
    workspace.mkdir()
    project = ProjectContext(
        workspace, protected_state=tmp_path / "protected" / str(identity), project_id=identity
    )
    with pytest.raises(ValueError, match="native gateway backend"):
        SessionGateway(
            project=project, worker_plan_factory=Platform().prepare, backend_id="deterministic"
        )


def test_failed_revocation_prevents_configuration_replacement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("heartwood.gateway.worker_sessions._REVOCATION_RETRY_SECONDS", 0.05)
    platform = Platform()
    gateway = configured_gateway(tmp_path, platform)
    service = gateway._service("session-worker")
    backend = service.backend
    assert isinstance(backend, OpenHandsSdkBackend)
    assert backend._worker_context is not None
    context = backend._worker_context()
    config = gateway.config_store.load()
    gateway.config_store.save(
        replace(config, policy=config.policy.model_copy(update={"policy_id": "updated"}))
    )
    platform.fail = "revoke"
    with pytest.raises(SessionRecoveryError, match="closing"):
        gateway._service("session-worker")
    worker = gateway._worker_sessions[id(service)]
    deadline = monotonic() + 10
    while platform.calls.count("revoke") < 2 and monotonic() < deadline:
        sleep(0.01)
    with pytest.raises(SessionRecoveryError, match="closing"):
        gateway._service("session-worker")
    assert gateway._releasing["session-worker"][0] is service
    assert bool(service.store.owns_writer)
    assert not context.workspace.attempt.active
    assert platform.calls.count("launch") == 1
    platform.fail = None
    assert worker.wait_closed(10)
    replacement = gateway._service("session-worker")
    assert replacement is not service
    assert not bool(service.store.owns_writer)
    assert platform.calls.count("launch") == 1
    gateway.stop()


def test_managed_workers_reject_injected_session_factory(tmp_path: Path) -> None:
    platform = Platform()
    gateway = configured_gateway(tmp_path, platform)
    try:
        with pytest.raises(ValueError, match="native gateway backend"):
            SessionGateway(
                project=gateway.project,
                worker_plan_factory=platform.prepare,
                service_factory=lambda _root, _session: pytest.fail("Factory was called"),
            )
    finally:
        gateway.stop()


def test_worker_model_preflight_does_not_resolve_gateway_credentials(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    platform = Platform()
    gateway = configured_gateway(tmp_path, platform)
    service = gateway._service("session-worker")
    backend = service.backend
    assert isinstance(backend, OpenHandsSdkBackend)
    backend.profile = replace(
        backend.profile, credential_kind="environment", api_key_env="SYNTHETIC_PROVIDER_KEY"
    )

    def reject_lookup(*_args: object, **_kwargs: object) -> str:
        pytest.fail("Worker model preflight resolved a gateway credential")

    monkeypatch.setattr(ModelProfile, "resolve_api_key", reject_lookup)
    try:
        assert backend.configuration_error is None
        assert backend.credential_reference == "SYNTHETIC_PROVIDER_KEY"
        assert platform.calls == []
    finally:
        gateway.stop()


@pytest.mark.parametrize("denied", ["endpoint", "credential", "tier", "identity-route"])
def test_model_admission_precedes_all_platform_callbacks(tmp_path: Path, denied: str) -> None:
    platform = Platform()
    gateway = configured_gateway(tmp_path, platform)
    config = gateway.config_store.load()
    profile = config.model_settings.profile()
    policy = config.policy
    if denied == "endpoint":
        policy = policy.model_copy(update={"allowed_model_endpoints": ()})
    elif denied == "tier":
        policy = policy.model_copy(update={"allowed_capability_tiers": ("experimental",)})
    elif denied == "credential":
        profile = replace(profile, credential_kind="environment", api_key_env="UNAPPROVED_KEY")
    else:
        profile = replace(profile, aws_region_name="us-east-1")
    gateway.config_store.save(
        replace(
            config,
            policy=policy,
            model_settings=replace(config.model_settings, profiles=(profile,)),
        )
    )
    service = gateway._service("session-worker")
    backend = service.backend
    assert isinstance(backend, OpenHandsSdkBackend)
    assert backend._worker_context is not None
    try:
        with pytest.raises(WorkerAttemptError):
            backend._worker_context()
        assert platform.calls == []
        assert service.worker_attempt() is None
    finally:
        gateway.stop()


def test_preparation_is_released_when_journal_rejects_launch_intent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    platform = Platform()
    original = platform.prepare
    released: list[bool] = []

    def prepare(request: WorkerSessionRequest) -> WorkerSessionPlan:
        return replace(original(request), release_preparation=lambda: released.append(True))

    monkeypatch.setattr(platform, "prepare", prepare)
    gateway = configured_gateway(tmp_path, platform)
    service = gateway._service("session-worker")
    backend = service.backend
    assert isinstance(backend, OpenHandsSdkBackend)
    assert backend._worker_context is not None

    def reject_intent(*_args: object, **_kwargs: object) -> WorkerAttemptLease:
        raise WorkerAttemptError("synthetic journal failure")

    monkeypatch.setattr(service, "launch_worker", reject_intent)
    with pytest.raises(WorkerAttemptError, match="journal"):
        backend._worker_context()
    assert service.worker_attempt() is None
    assert platform.calls == ["prepare"]
    gateway.stop()
    assert released == [True]
    assert not service.store.owns_writer


def test_failed_revocation_retains_preparation_for_reconciliation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    platform = Platform()
    original = platform.prepare
    released: list[bool] = []

    def prepare(request: WorkerSessionRequest) -> WorkerSessionPlan:
        return replace(original(request), release_preparation=lambda: released.append(True))

    monkeypatch.setattr(platform, "prepare", prepare)
    gateway = configured_gateway(tmp_path, platform)
    service = gateway._service("session-worker")
    backend = service.backend
    assert isinstance(backend, OpenHandsSdkBackend)
    assert backend._worker_context is not None
    backend._worker_context()
    platform.fail = "revoke"
    with pytest.raises(ExceptionGroup):
        gateway.stop()
    assert released == []
    assert service.store.owns_writer
    platform.fail = None
    gateway.stop()
    assert released == [True]
    assert not service.store.owns_writer


def test_gateway_binds_outside_adapter_once_per_owned_session(tmp_path: Path) -> None:
    adapter = Mock()
    factory = Mock(return_value=adapter)
    gateway = configured_gateway(tmp_path, Platform(), external_actions_factory=factory)
    try:
        service = gateway._service("outside")
        assert service._external_actions is adapter
        assert gateway._service("outside") is service
        factory.assert_called_once_with("outside")
    finally:
        gateway.stop()


def test_outside_services_require_managed_worker_ownership(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="Outside services require"):
        SessionGateway(
            project=ProjectContext(tmp_path),
            env={},
            external_actions_factory=lambda _: cast(ExternalActionAdapter, Mock()),
        )


class Reconciler:
    def __init__(self) -> None:
        self.fail = False
        self.records: list[WorkerAttemptRecord] = []

    def __call__(self, record: WorkerAttemptRecord) -> WorkerRevocationEvidence:
        self.records.append(record)
        if self.fail:
            raise TimeoutError("synthetic control plane outage")
        return WorkerRevocationEvidence(
            attempt_id=record.intent.attempt_id,
            sandbox_id=record.runtime.sandbox_id if record.runtime else None,
            observer_id="synthetic-outside-observer",
            evidence_sha256="e" * 64,
            outcome="revoked" if record.runtime else "not-created",
        )


def _end_without_revocation(gateway: SessionGateway) -> None:
    """Stand in for a gateway process that ended: its ownership lapses, nothing is revoked."""
    for worker in gateway._worker_sessions.values():
        # Its threads end with it, including a retried prompt revocation.
        worker._close_requested.set()
        if worker._revocation is not None:
            worker._revocation.join(timeout=10)
    for service in gateway._services.values():
        service.store.release_writer()
    gateway._project_activity.close()


def _successor(
    gateway: SessionGateway,
    reconciler: Callable[[WorkerAttemptRecord], WorkerRevocationEvidence] | None,
    platform: Platform | None = None,
) -> SessionGateway:
    platform = platform or Platform()
    platform.gateway = SessionGateway(
        project=gateway.project,
        worker_plan_factory=platform.prepare,
        worker_reconciler=reconciler,
        env={},
    )
    return platform.gateway


def _retained(gateway: SessionGateway) -> WorkerAttemptRecord:
    record = current_worker_attempt(
        FileSessionStore(gateway.sessions_root, "session-worker").replay_events()
    )
    assert record is not None
    return record


@pytest.mark.parametrize("left", ["active", "fenced"])
def test_new_gateway_reconciles_attempt_left_by_an_ended_process(
    tmp_path: Path, left: Literal["active", "fenced"]
) -> None:
    platform = Platform()
    gateway = configured_gateway(tmp_path, platform)
    service = gateway._service("session-worker")
    backend = service.backend
    assert isinstance(backend, OpenHandsSdkBackend)
    assert backend._worker_context is not None
    lease = backend._worker_context().workspace.attempt
    if left == "fenced":
        platform.fail = "revoke"
        lease.fence()
        assert _settles(service, "fenced")
        deadline = monotonic() + 10
        while platform.calls.count("revoke") < 1 and monotonic() < deadline:
            sleep(0.01)
        assert platform.calls.count("revoke") == 1
    orphan = service.worker_attempt()
    assert orphan is not None
    assert orphan.phase == left
    _end_without_revocation(gateway)

    reconciler = Reconciler()
    relaunch = Platform()
    successor = _successor(gateway, reconciler, relaunch)
    try:
        assert successor.reconcile_workers() == {}
        assert [record.phase for record in reconciler.records] == ["fenced"]
        assert reconciler.records[0].intent == orphan.intent
        assert reconciler.records[0].runtime == orphan.runtime
        assert successor._services == {}
        revoked = _retained(successor)
        assert revoked.phase == "revoked"
        assert revoked.revocation is not None
        assert revoked.revocation.attempt_id == orphan.intent.attempt_id
        assert successor.reconcile_workers() == {}
        assert len(reconciler.records) == 1
        assert relaunch.calls == []

        restored = successor._service("session-worker")
        restored.audit_log.verify()
        restored_backend = restored.backend
        assert isinstance(restored_backend, OpenHandsSdkBackend)
        assert restored_backend._worker_context is not None
        context = restored_backend._worker_context()
        assert relaunch.calls == ["prepare", "launch", "connect"]
        replacement = context.workspace.attempt
        assert replacement.active
        assert replacement.intent.attempt_id != orphan.intent.attempt_id
        assert replacement.intent.conversation_id == orphan.intent.conversation_id
        assert restored.worker_attempt() == WorkerAttemptRecord(
            phase="active", intent=replacement.intent, runtime=replacement.runtime
        )
        notices = [
            message
            for message in project_session(
                restored.replay_events(), session_id="session-worker"
            ).conversation
            if "new worker" in message.content
        ]
        assert (len(notices), notices[0].role) == (1, "trace")
        assert "does not remember" in (notices[0].detail or "")
    finally:
        successor.stop()
    assert relaunch.calls == ["prepare", "launch", "connect", "revoke"]
    assert _retained(successor).phase == "revoked"


def test_unobserved_reconciliation_keeps_the_attempt_fenced_until_retry(tmp_path: Path) -> None:
    gateway = configured_gateway(tmp_path, Platform())
    backend = gateway._service("session-worker").backend
    assert isinstance(backend, OpenHandsSdkBackend)
    assert backend._worker_context is not None
    backend._worker_context()
    _end_without_revocation(gateway)

    reconciler = Reconciler()
    reconciler.fail = True
    successor = _successor(gateway, reconciler)
    try:
        assert successor.reconcile_workers() == {"session-worker": "worker-revocation"}
        assert _retained(successor).phase == "fenced"
        blocked = Platform()
        blocked.gateway = successor
        successor._worker_plan_factory = blocked.prepare
        # No service, and so no launch, starts for the session until revocation is observed.
        with pytest.raises(SessionRecoveryError, match="earlier gateway"):
            successor._service("session-worker")
        assert blocked.calls == []
        reconciler.fail = False
    finally:
        successor.stop()
    assert _retained(successor).phase == "fenced"
    retry = _successor(gateway, reconciler)
    try:
        assert retry.reconcile_workers() == {}
        assert _retained(retry).phase == "revoked"
    finally:
        retry.stop()


def test_cleanly_stopped_session_launches_a_replacement_in_the_next_gateway(
    tmp_path: Path,
) -> None:
    platform = Platform()
    gateway = configured_gateway(tmp_path, platform)
    backend = gateway._service("session-worker").backend
    assert isinstance(backend, OpenHandsSdkBackend)
    assert backend._worker_context is not None
    first = backend._worker_context().workspace.attempt
    assert (
        project_session(
            gateway._service("session-worker").replay_events(), session_id="session-worker"
        ).conversation
        == ()
    )
    gateway.stop()
    relaunch = Platform()
    successor = _successor(gateway, None, relaunch)
    try:
        assert successor.session_projection(session_id="session-worker").conversation == ()
        assert successor._services == {}
        assert relaunch.calls == []
        restored_backend = successor._service("session-worker").backend
        assert isinstance(restored_backend, OpenHandsSdkBackend)
        assert restored_backend._worker_context is not None
        second = restored_backend._worker_context().workspace.attempt
        assert not first.active
        assert second.active
        assert second.intent.attempt_id != first.intent.attempt_id
        assert relaunch.calls == ["prepare", "launch", "connect"]
    finally:
        successor.stop()


def test_reconciliation_leaves_this_gateways_own_worker_running(tmp_path: Path) -> None:
    platform = Platform()
    reconciler = Reconciler()
    gateway = configured_gateway(tmp_path, platform)
    gateway._worker_reconciler = reconciler
    service = gateway._service("session-worker")
    backend = service.backend
    assert isinstance(backend, OpenHandsSdkBackend)
    assert backend._worker_context is not None
    context = backend._worker_context()
    try:
        assert gateway.reconcile_workers() == {}
        assert reconciler.records == []
        assert context.workspace.attempt.active
    finally:
        gateway.stop()


def test_gateway_without_a_reconciler_leaves_retained_attempts_untouched(tmp_path: Path) -> None:
    gateway = configured_gateway(tmp_path, Platform())
    backend = gateway._service("session-worker").backend
    assert isinstance(backend, OpenHandsSdkBackend)
    assert backend._worker_context is not None
    backend._worker_context()
    _end_without_revocation(gateway)
    successor = _successor(gateway, None)
    try:
        assert successor.reconcile_workers() == {}
        assert successor._services == {}
    finally:
        successor.stop()
    with pytest.raises(ValueError, match="requires managed workers"):
        SessionGateway(
            project=ProjectContext(tmp_path / "project"), env={}, worker_reconciler=Reconciler()
        )


def test_sandbox_review_applies_only_while_the_worker_attempt_is_admitted(tmp_path: Path) -> None:
    platform = Platform()
    gateway = configured_gateway(tmp_path, platform)
    service = gateway._service("session-worker")
    backend = service.backend
    assert isinstance(backend, OpenHandsSdkBackend)
    assert backend._worker_context is not None
    assert gateway.action_settings()["review_mode"] == "review-outside-effects"
    assert service.action_review_mode() == "review-all"

    backend._worker_context()
    assert service.action_review_mode() == "review-outside-effects"

    gateway.select_action_review_mode("review-all")
    assert service.action_review_mode() == "review-all"
    gateway.select_action_review_mode("review-outside-effects")
    assert service.action_review_mode() == "review-outside-effects"

    assert platform.lease is not None
    platform.lease.fence()
    assert service.action_review_mode() == "review-all"
    gateway.stop()


def test_gateway_without_workers_never_runs_a_revoked_worker_session_on_the_host(
    tmp_path: Path,
) -> None:
    platform = Platform()
    gateway = configured_gateway(tmp_path, platform)
    backend = gateway._service("session-worker").backend
    assert isinstance(backend, OpenHandsSdkBackend)
    assert backend._worker_context is not None
    backend._worker_context()
    gateway.stop()
    assert _retained(gateway).phase == "revoked"

    host = SessionGateway(project=gateway.project, env={})
    try:
        service = host._service("session-worker")
        host_backend = service.backend
        assert isinstance(host_backend, OpenHandsSdkBackend)
        assert host_backend._worker_context is None
        assert service.action_review_mode() == "review-all"

        result = host.handle(
            SessionCommand(
                command_id="chat-on-host",
                session_id="session-worker",
                kind=CommandKind.CHAT,
                created_at="2026-01-01T00:00:00Z",
                payload={"prompt": "Continue the synthetic analysis."},
            )
        )

        assert host_backend._conversation is None
        assert result.events[-1].kind == EventKind.ERROR_RECORDED
        assert not any(event.kind == EventKind.USER_MESSAGE_RECORDED for event in result.events)
        projection = host.session_projection(session_id="session-worker")
        assert projection.pending_approval is None
        assert _retained(gateway).phase == "revoked"
    finally:
        host.stop()

    # A later gateway that launches workers still replaces the revoked attempt.
    relaunch = Platform()
    successor = _successor(gateway, None, relaunch)
    try:
        restored = successor._service("session-worker")
        assert restored.action_review_mode() == "review-all"
        restored_backend = restored.backend
        assert isinstance(restored_backend, OpenHandsSdkBackend)
        assert restored_backend._worker_context is not None
        restored_backend._worker_context()
        assert restored.action_review_mode() == "review-outside-effects"
    finally:
        successor.stop()


def test_connection_failure_after_prompt_revocation_keeps_its_own_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    platform = Platform()
    original = platform.prepare
    gateway = configured_gateway(tmp_path, platform)
    service = gateway._service("session-worker")

    def prepare(request: WorkerSessionRequest) -> WorkerSessionPlan:
        plan = original(request)

        def connect(lease: WorkerAttemptLease) -> WorkerConversationContext:
            # A transport thread fences while connection is still being established.
            lease.fence()
            assert _settles(service, "revoked")
            raise RuntimeError("synthetic connection failure")

        return replace(plan, connect=connect)

    monkeypatch.setattr(platform, "prepare", prepare)
    gateway._worker_plan_factory = prepare
    gateway._worker_sessions[id(service)]._prepare = prepare
    backend = service.backend
    assert isinstance(backend, OpenHandsSdkBackend)
    assert backend._worker_context is not None
    try:
        with pytest.raises(RuntimeError, match="synthetic connection failure"):
            backend._worker_context()
        record = service.worker_attempt()
        assert record is not None
        assert record.phase == "revoked"
    finally:
        gateway.stop()
    assert platform.calls.count("revoke") == 1


@pytest.mark.parametrize("revocation", ["finishes", "stalls"])
def test_close_waits_a_bounded_time_for_prompt_revocation_and_holds_none_of_its_locks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, revocation: str
) -> None:
    monkeypatch.setattr("heartwood.gateway.worker_sessions._CLOSE_WAIT_SECONDS", 1.0)
    platform = Platform()
    gateway = configured_gateway(tmp_path, platform)
    service = gateway._service("session-worker")
    backend = service.backend
    assert isinstance(backend, OpenHandsSdkBackend)
    assert backend._worker_context is not None
    lease = backend._worker_context().workspace.attempt
    started, release = Event(), Event()
    worker = gateway._worker_sessions[id(service)]
    assert worker._plan is not None
    revoke = worker._plan.revoke

    def stalled(record: WorkerAttemptRecord) -> WorkerRevocationEvidence:
        started.set()
        assert release.wait(timeout=10)
        return revoke(record)

    worker._plan = replace(worker._plan, revoke=stalled)
    try:
        lease.fence()
        assert started.wait(timeout=10)
        if revocation == "finishes":
            # The revocation needs the session's locks while the close waits under the gateway's.
            Timer(0.2, release.set).start()
        began = monotonic()
        if revocation == "stalls":
            with pytest.raises(ExceptionGroup, match="unable to close"):
                gateway.stop()
            assert monotonic() - began < 5
            assert bool(service.store.owns_writer)
            release.set()
            assert _settles(service, "revoked")
        gateway.stop()
        assert monotonic() - began < 5
    finally:
        release.set()
        gateway.stop()
    assert _settles(service, "revoked")
    assert not service.store.owns_writer


def test_close_during_launch_returns_at_once_and_the_launch_revokes_and_closes(
    tmp_path: Path,
) -> None:
    platform = Platform()
    gateway = configured_gateway(tmp_path, platform)
    launching, release = Event(), Event()
    prepare = platform.prepare

    def slow_prepare(request: WorkerSessionRequest) -> WorkerSessionPlan:
        plan = prepare(request)

        def slow_launch(intent: WorkerAttemptIntent) -> WorkerRuntimeBinding:
            launching.set()
            assert release.wait(timeout=10)
            return plan.launch(intent)

        return replace(plan, launch=slow_launch)

    gateway._worker_plan_factory = slow_prepare
    service = gateway._service("session-worker")
    backend = service.backend
    assert isinstance(backend, OpenHandsSdkBackend)
    assert backend._worker_context is not None
    context = backend._worker_context
    worker = gateway._worker_sessions[id(service)]
    failures: list[BaseException] = []

    def open_context() -> None:
        try:
            context()
        except BaseException as error:
            failures.append(error)

    opening = Thread(target=open_context, daemon=True)
    opening.start()
    try:
        assert launching.wait(timeout=10)
        began = monotonic()
        # The close does not wait for the control plane; the launch finishes it.
        closed_at_once = worker.close()
        assert not closed_at_once
        assert monotonic() - began < 1
        assert worker.closing
        assert not worker.wait_closed(0.1)
        assert bool(service.store.owns_writer)
        release.set()
        assert worker.wait_closed(10)
        opening.join(timeout=10)
        assert not opening.is_alive()
        assert isinstance(failures[0], WorkerAttemptError)
        assert "connect" not in platform.calls
        assert platform.calls.count("revoke") == 1
        assert _settles(service, "revoked")
        assert not service.store.owns_writer
        closed = worker.close()
        assert closed
    finally:
        release.set()
        gateway.stop()
    assert platform.calls.count("revoke") == 1


def _chat_command(command_id: str, session_id: str = "session-worker") -> SessionCommand:
    return SessionCommand(
        command_id=command_id,
        session_id=session_id,
        kind=CommandKind.CHAT,
        created_at="2026-01-01T00:00:00Z",
        payload={"prompt": "Continue the synthetic analysis."},
    )


def _local_skill(gateway: SessionGateway) -> Path:
    source = gateway.project.root / "skills" / "community-summary"
    bundled = Path(__file__).resolve().parents[3] / "vendor/heartwood-skills/skills"
    shutil.copytree(bundled / "aggregate-export", source)
    skill_file = source / "SKILL.md"
    skill_file.write_text(
        skill_file.read_text(encoding="utf-8")
        .replace("name: aggregate-export", "name: community-summary")
        .replace(
            'heartwood.id: "heartwood.research.aggregate-export"',
            'heartwood.id: "example.community-summary"',
        ),
        encoding="utf-8",
    )
    return source


@pytest.mark.parametrize("change", ["model", "skill"])
def test_settings_change_during_a_stalled_launch_revokes_it_and_relaunches_with_the_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    monkeypatch.setattr("heartwood.gateway.worker_sessions._CLOSE_WAIT_SECONDS", 5.0)
    _open_worker_only(monkeypatch)
    platform = Platform()
    gateway = configured_gateway(tmp_path, platform)
    launching, release = Event(), Event()
    prepare = platform.prepare
    launched: list[tuple[SessionService, WorkerSessionRequest, tuple[SkillManifest, ...]]] = []

    def slow_prepare(request: WorkerSessionRequest) -> WorkerSessionPlan:
        launched.append(
            (
                gateway._services[request.session_id],
                request,
                request.skills.active_skill_manifests(),
            )
        )
        plan = prepare(request)
        if len(launched) > 1:
            return plan

        def slow_launch(intent: WorkerAttemptIntent) -> WorkerRuntimeBinding:
            launching.set()
            assert release.wait(timeout=10)
            return plan.launch(intent)

        return replace(plan, launch=slow_launch)

    gateway._worker_plan_factory = slow_prepare
    source = _local_skill(gateway) if change == "skill" else None
    if source is None:
        # A new session with no service can serve its empty journal without a worker.
        gateway._service("session-worker")
    outcomes: list[object] = []

    def launch_worker() -> None:
        try:
            if source is None:
                # A read can launch a worker without admitting an active command.
                outcomes.append(gateway.session_projection(session_id="session-worker"))
            else:
                outcomes.append(gateway.handle(_chat_command("chat-during-launch")))
        except BaseException as error:
            outcomes.append(error)

    operation = Thread(target=launch_worker, daemon=True)
    operation.start()
    try:
        assert launching.wait(timeout=10)
        began = monotonic()
        if source is None:
            profile = gateway.settings_store.load().profile()
            gateway.save_model_profile(replace(profile, model="openai/synthetic-updated"))
            assert gateway.settings_store.load().profile().model == "openai/synthetic-updated"
        else:
            # The stalled command owns model activity. The Skill edit can still revoke it.
            profile = gateway.settings_store.load().profile()
            with pytest.raises(ModelSettingsError, match="active session work"):
                gateway.save_model_profile(replace(profile, model="openai/synthetic-updated"))
            assert gateway.settings_store.load().profile() == profile
            assert "session-worker" not in gateway._releasing
            inspected = gateway.inspect_local_skill(source)
            settings = gateway.install_local_skill(
                source, expected_tree_sha256=inspected["tree_sha256"], approved=True
            )
            assert any(skill["name"] == "community-summary" for skill in settings["skills"])
        # The saved change is reported without waiting for the launch under the state lock.
        assert monotonic() - began < 2
        assert gateway.session_projection(session_id="session-other").session_id == (
            "session-other"
        )
        # The session whose close waits for its launch is read from its journal.
        assert "session-worker" in gateway._releasing
        gateway.session_projection(session_id="session-worker")
        assert monotonic() - began < 2
        release.set()
        operation.join(timeout=10)
        assert not operation.is_alive()
        first = launched[0][0]
        # The launch that finished after the change connects nothing and is revoked.
        assert _settles(first, "revoked")
        deadline = monotonic() + 10
        while first.store.owns_writer and monotonic() < deadline:
            sleep(0.01)
        assert not first.store.owns_writer
        outcome = outcomes[0]
        if source is None:
            assert isinstance(outcome, SessionProjection)
            assert outcome.session_id == "session-worker"
        else:
            assert isinstance(outcome, SessionResult)
            assert outcome.events[-1].kind == EventKind.ERROR_RECORDED
        if len(launched) == 1:
            gateway.handle(_chat_command("chat-after-launch"))
        assert len(launched) == 2
        replacement, request, skills = launched[1]
        assert replacement is not first
        if source is None:
            assert request.profile.model == "openai/synthetic-updated"
        else:
            assert len(skills) == len(launched[0][2]) + 1
        assert platform.calls[:2] == ["prepare", "launch"]
        assert platform.calls.count("connect") == 1
    finally:
        release.set()
        operation.join(timeout=10)
        gateway.stop()


def _chat(gateway: SessionGateway, command_id: str) -> None:
    gateway.handle(_chat_command(command_id))


def _open_worker_only(monkeypatch: pytest.MonkeyPatch) -> None:
    """Admit the worker as a conversation would, then stop before any remote request."""

    def open_worker(backend: OpenHandsSdkBackend, *_args: object) -> Never:
        assert backend._worker_context is not None
        backend._worker_context()
        raise OpenHandsSdkError("synthetic worker conversation is not opened")

    monkeypatch.setattr(OpenHandsSdkBackend, "_worker_conversation_factory", open_worker)


def _revoke_launched(gateway: SessionGateway, service: SessionService) -> WorkerAttemptLease:
    backend = service.backend
    assert isinstance(backend, OpenHandsSdkBackend)
    assert backend._worker_context is not None
    lease = backend._worker_context().workspace.attempt
    lease.fence()
    assert _settles(service, "revoked")
    worker = gateway._worker_sessions[id(service)]
    assert worker._revocation is not None
    worker._revocation.join(timeout=10)
    return lease


def test_revoked_worker_is_replaced_by_the_next_command_without_a_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _open_worker_only(monkeypatch)
    platform = Platform()
    gateway = configured_gateway(tmp_path, platform)
    service = gateway._service("session-worker")
    backend = service.backend
    assert isinstance(backend, OpenHandsSdkBackend)
    try:
        revoked = _revoke_launched(gateway, service)
        assert platform.calls == ["prepare", "launch", "connect", "revoke"]
        # A late event from the revoked worker is discarded, and a read starts nothing.
        before = len(service.replay_events())
        backend._event_sink(
            (BackendLifecycleEvent(lifecycle=BackendLifecycle.RUNNING, source_event_id="late"),)
        )
        assert len(service.replay_events()) == before
        assert gateway.session_projection(session_id="session-worker").researcher_notice is None
        assert platform.calls == ["prepare", "launch", "connect", "revoke"]

        _chat(gateway, "chat-after-revocation")

        replacement = gateway._services["session-worker"]
        assert replacement is not service
        assert not service.store.owns_writer
        assert backend._closed
        assert platform.calls == [
            "prepare",
            "launch",
            "connect",
            "revoke",
            "prepare",
            "launch",
            "connect",
        ]
        assert platform.lease is not None
        assert platform.lease is not revoked
        assert platform.lease.active
        assert platform.lease.intent.conversation_id == revoked.intent.conversation_id
        assert not revoked.active
        assert replacement.worker_attempt() == WorkerAttemptRecord(
            phase="active", intent=platform.lease.intent, runtime=platform.lease.runtime
        )
    finally:
        gateway.stop()
    assert platform.calls.count("revoke") == 2


@pytest.mark.parametrize("left", ["run", "nothing"])
def test_a_workflow_start_replaces_a_revoked_workers_service(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, left: str
) -> None:
    _open_worker_only(monkeypatch)
    platform = Platform()
    gateway = configured_gateway(tmp_path, platform)
    service = gateway._service("session-worker")
    backend = service.backend
    assert isinstance(backend, OpenHandsSdkBackend)
    assert backend._worker_context is not None
    lease = backend._worker_context().workspace.attempt
    backend._event_sink(
        (
            BackendLifecycleEvent(
                lifecycle=BackendLifecycle.RUNNING if left == "run" else BackendLifecycle.IDLE,
                source_event_id="lifecycle",
            ),
        )
    )
    start = SessionCommand(
        command_id="workflow-after-revocation",
        session_id="session-worker",
        kind=CommandKind.WORKFLOW,
        created_at="2026-01-01T00:00:00Z",
        payload={
            "action": "start",
            "workflow_id": "dataset-readiness",
            "inputs": {"dataset": "cohort"},
            "output_directory": "results",
        },
    )
    try:
        lease.fence()
        assert _settles(service, "revoked")
        gateway.handle(start)
        # The workflow start replaces the revoked worker's service and closes its backend.
        assert gateway._services.get("session-worker") is not service
        assert not service.store.owns_writer
        assert backend._closed
        outcome = gateway.session_projection(session_id="session-worker").last_command_outcome
        assert outcome is not None
        assert (outcome.command_id, outcome.status) == ("workflow-after-revocation", "rejected")
        # A workflow start runs no turn, so no worker is launched for it.
        assert platform.calls.count("launch") == 1
        if left == "run":
            # No worker continues the revoked worker's run, and the refusal says why.
            assert outcome.message == (
                "the revoked worker's run did not settle; continue in a new session"
            )
        else:
            # A replacement could start, so the start is checked as any start is.
            assert outcome.message == "Start a research workflow in a new session"
    finally:
        gateway.stop()


def test_a_command_to_an_unrecoverable_session_waits_for_its_reconciliation(
    tmp_path: Path,
) -> None:
    gateway = configured_gateway(tmp_path, Platform())
    backend = gateway._service("session-worker").backend
    assert isinstance(backend, OpenHandsSdkBackend)
    assert backend._worker_context is not None
    backend._worker_context()
    backend._event_sink((BackendErrorEvent(error_code=BackendErrorCode.ACTION_OUTCOME_UNKNOWN),))
    _end_without_revocation(gateway)
    started, release = Event(), Event()
    reconciler = Reconciler()

    def slow(record: WorkerAttemptRecord) -> WorkerRevocationEvidence:
        started.set()
        assert release.wait(timeout=10)
        return reconciler(record)

    relaunch = Platform()
    successor = SessionGateway(
        project=gateway.project,
        worker_plan_factory=relaunch.prepare,
        worker_reconciler=slow,
        env={},
    )
    relaunch.gateway = successor
    thread = Thread(target=successor.reconcile_workers)
    thread.start()
    try:
        assert started.wait(timeout=10)
        projection = successor.session_projection(session_id="session-worker")
        assert projection.lifecycle.status == SessionLifecycle.ERROR
        assert not projection.lifecycle.can_steer
        # The reconciliation holds the session's records, so the refusal waits for it.
        with pytest.raises(SessionRecoveryError, match="retry shortly"):
            _chat(successor, "chat-during-reconciliation")
        release.set()
        thread.join(timeout=10)
        _chat(successor, "chat-after-reconciliation")
        outcome = successor.session_projection(session_id="session-worker").last_command_outcome
        assert outcome is not None
        assert (outcome.command_id, outcome.status) == ("chat-after-reconciliation", "rejected")
    finally:
        release.set()
        thread.join(timeout=10)
        successor.stop()


@pytest.mark.parametrize("kind", ["chat", "workflow"])
def test_a_command_waits_for_the_reconciliation_of_an_earlier_attempt(
    tmp_path: Path, kind: str
) -> None:
    gateway = configured_gateway(tmp_path, Platform())
    backend = gateway._service("session-worker").backend
    assert isinstance(backend, OpenHandsSdkBackend)
    assert backend._worker_context is not None
    backend._worker_context()
    _end_without_revocation(gateway)
    started, release = Event(), Event()
    reconciler = Reconciler()

    def slow(record: WorkerAttemptRecord) -> WorkerRevocationEvidence:
        started.set()
        assert release.wait(timeout=10)
        return reconciler(record)

    relaunch = Platform()
    successor = SessionGateway(
        project=gateway.project,
        worker_plan_factory=relaunch.prepare,
        worker_reconciler=slow,
        env={},
    )
    relaunch.gateway = successor
    thread = Thread(target=successor.reconcile_workers)
    thread.start()
    command = SessionCommand(
        command_id=f"{kind}-during-reconciliation",
        session_id="session-worker",
        kind=CommandKind(kind),
        created_at="2026-01-01T00:00:00Z",
        payload={"prompt": "Continue."}
        if kind == "chat"
        else {
            "action": "start",
            "workflow_id": "dataset-readiness",
            "inputs": {"dataset": "cohort"},
            "output_directory": "results",
        },
    )
    try:
        assert started.wait(timeout=10)
        with pytest.raises(SessionRecoveryError, match="retry shortly"):
            successor.handle(command)
        assert relaunch.calls == []
    finally:
        release.set()
        thread.join(timeout=10)
        successor.stop()


def test_a_command_to_an_unrecoverable_session_waits_for_an_unobserved_revocation(
    tmp_path: Path,
) -> None:
    gateway = configured_gateway(tmp_path, Platform())
    backend = gateway._service("session-worker").backend
    assert isinstance(backend, OpenHandsSdkBackend)
    assert backend._worker_context is not None
    backend._worker_context()
    backend._event_sink((BackendErrorEvent(error_code=BackendErrorCode.ACTION_OUTCOME_UNKNOWN),))
    _end_without_revocation(gateway)
    reconciler = Reconciler()
    reconciler.fail = True
    successor = _successor(gateway, reconciler)
    try:
        assert successor.reconcile_workers() == {"session-worker": "worker-revocation"}
        projection = successor.session_projection(session_id="session-worker")
        assert projection.lifecycle.status == SessionLifecycle.ERROR
        assert not projection.lifecycle.can_steer
        journal = FileSessionStore(successor.sessions_root, "session-worker").replay_events()
        # Until the revocation is observed, the session records no command.
        with pytest.raises(SessionRecoveryError, match="control plane answers"):
            _chat(successor, "chat-before-revocation")
        after = FileSessionStore(successor.sessions_root, "session-worker").replay_events()
        assert after == journal
    finally:
        successor.stop()


def test_an_audit_export_after_a_failed_close_is_recorded_by_the_cached_service(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _open_worker_only(monkeypatch)
    monkeypatch.setattr("heartwood.gateway._gateway._RELEASE_WAIT_SECONDS", 0.2)
    gateway = configured_gateway(tmp_path, Platform())
    service = gateway._service("session-worker")
    backend = service.backend
    assert isinstance(backend, OpenHandsSdkBackend)
    assert backend._worker_context is not None
    lease = backend._worker_context().workspace.attempt
    worker = gateway._worker_sessions[id(service)]
    assert worker._plan is not None
    release = Event()
    released: list[bool] = []

    def fail_release() -> None:
        # The first release fails once it may continue; the close at the end succeeds.
        release.wait(10)
        released.append(True)
        if len(released) == 1:
            raise RuntimeError("synthetic native client shutdown failure")

    worker._plan = replace(worker._plan, release_preparation=fail_release)
    try:
        lease.fence()
        assert _settles(service, "revoked")
        with pytest.raises(SessionRecoveryError, match="still closing its earlier worker"):
            _chat(gateway, "chat-after-revocation")
        release.set()
        deadline = monotonic() + 10
        while worker.closing and monotonic() < deadline:
            sleep(0.01)
        assert not worker.wait_closed(0)
        # The failed close leaves the service owned, so it records the export itself.
        result = gateway.handle(
            SessionCommand(
                command_id="export-after-failed-close",
                session_id="session-worker",
                kind=CommandKind.AUDIT_EXPORT,
                created_at="2026-01-01T00:00:00Z",
                payload={},
            )
        )
        assert EventKind.AUDIT_EXPORT_RECORDED in [event.kind for event in result.events]
        assert gateway._services["session-worker"] is service
    finally:
        release.set()
        gateway.stop()


def test_a_workflow_start_waits_for_an_unobserved_revocation(tmp_path: Path) -> None:
    gateway = configured_gateway(tmp_path, Platform())
    backend = gateway._service("session-worker").backend
    assert isinstance(backend, OpenHandsSdkBackend)
    assert backend._worker_context is not None
    backend._worker_context()
    _end_without_revocation(gateway)
    reconciler = Reconciler()
    reconciler.fail = True
    successor = _successor(gateway, reconciler)
    try:
        assert successor.reconcile_workers() == {"session-worker": "worker-revocation"}
        journal = FileSessionStore(successor.sessions_root, "session-worker").replay_events()
        with pytest.raises(SessionRecoveryError, match="control plane answers"):
            successor.handle(
                SessionCommand(
                    command_id="workflow-before-revocation",
                    session_id="session-worker",
                    kind=CommandKind.WORKFLOW,
                    created_at="2026-01-01T00:00:00Z",
                    payload={
                        "action": "start",
                        "workflow_id": "dataset-readiness",
                        "inputs": {"dataset": "cohort"},
                        "output_directory": "results",
                    },
                )
            )
        after = FileSessionStore(successor.sessions_root, "session-worker").replay_events()
        assert after == journal
    finally:
        successor.stop()


def test_an_interrupted_session_records_its_refusal_while_the_revoked_workers_close_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _open_worker_only(monkeypatch)
    platform = Platform()
    gateway = configured_gateway(tmp_path, platform)
    service = gateway._service("session-worker")
    backend = service.backend
    assert isinstance(backend, OpenHandsSdkBackend)
    assert backend._worker_context is not None
    lease = backend._worker_context().workspace.attempt
    worker = gateway._worker_sessions[id(service)]
    assert worker._plan is not None
    failing = Event()
    failing.set()
    releases: list[bool] = []

    def release_preparation() -> None:
        releases.append(True)
        if failing.is_set():
            raise RuntimeError("synthetic native client shutdown failure")

    worker._plan = replace(worker._plan, release_preparation=release_preparation)
    backend._event_sink(
        (BackendLifecycleEvent(lifecycle=BackendLifecycle.RUNNING, source_event_id="running"),)
    )
    try:
        lease.fence()
        assert _settles(service, "revoked")
        for index in range(3):
            # Every close fails, so the cached service keeps the session's records and
            # records each refusal; no command is answered as retryable forever, and the
            # close is not retried for it.
            command_id = f"pause-while-close-fails-{index}"
            gateway.handle(
                SessionCommand(
                    command_id=command_id,
                    session_id="session-worker",
                    kind=CommandKind.PAUSE,
                    created_at="2026-01-01T00:00:00Z",
                    payload={},
                )
            )
            assert worker.close_failed
            assert gateway._services["session-worker"] is service
            outcome = gateway.session_projection(session_id="session-worker").last_command_outcome
            assert outcome is not None
            assert (outcome.command_id, outcome.status) == (command_id, "rejected")
            assert outcome.message == (
                "the revoked worker's run did not settle; continue in a new session"
            )
        assert platform.calls.count("launch") == 1
        assert len(releases) == 1
    finally:
        failing.clear()
        gateway.stop()
    assert worker.wait_closed(0)


def test_an_interrupted_session_replaces_a_service_that_closed_before_its_close_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _open_worker_only(monkeypatch)
    gateway = configured_gateway(tmp_path, Platform())
    service = gateway._service("session-worker")
    backend = service.backend
    assert isinstance(backend, OpenHandsSdkBackend)
    assert backend._worker_context is not None
    lease = backend._worker_context().workspace.attempt
    worker = gateway._worker_sessions[id(service)]
    backend._event_sink(
        (BackendLifecycleEvent(lifecycle=BackendLifecycle.RUNNING, source_event_id="running"),)
    )
    release_writer = service.store.release_writer
    failures: list[bool] = []

    def failing_release_writer() -> None:
        release_writer()
        if not failures:
            failures.append(True)
            raise RuntimeError("synthetic failure after the service closed")

    monkeypatch.setattr(service.store, "release_writer", failing_release_writer)

    def pause(command_id: str) -> None:
        gateway.handle(
            SessionCommand(
                command_id=command_id,
                session_id="session-worker",
                kind=CommandKind.PAUSE,
                created_at="2026-01-01T00:00:00Z",
                payload={},
            )
        )

    try:
        lease.fence()
        assert _settles(service, "revoked")
        # The close fails after the service closed, so that service records nothing more.
        with pytest.raises(SessionRecoveryError, match="still closing its earlier worker"):
            pause("pause-during-failed-close")
        assert failures
        assert service.closed
        assert not worker.close_failed
        # The next command replaces it, and a service without a backend records the refusal.
        pause("pause-after-failed-close")
        assert gateway._services.get("session-worker") is not service
        outcome = gateway.session_projection(session_id="session-worker").last_command_outcome
        assert outcome is not None
        assert (outcome.command_id, outcome.status) == ("pause-after-failed-close", "rejected")
    finally:
        gateway.stop()


def test_an_audit_export_waits_a_bounded_time_for_a_revoked_worker_to_close(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _open_worker_only(monkeypatch)
    monkeypatch.setattr("heartwood.gateway._gateway._RELEASE_WAIT_SECONDS", 0.2)
    platform = Platform()
    gateway = configured_gateway(tmp_path, platform)
    service = gateway._service("session-worker")
    backend = service.backend
    assert isinstance(backend, OpenHandsSdkBackend)
    assert backend._worker_context is not None
    lease = backend._worker_context().workspace.attempt
    worker = gateway._worker_sessions[id(service)]
    assert worker._plan is not None
    release = Event()
    worker._plan = replace(worker._plan, release_preparation=_waiting_for(release))
    export = SessionCommand(
        command_id="export-during-close",
        session_id="session-worker",
        kind=CommandKind.AUDIT_EXPORT,
        created_at="2026-01-01T00:00:00Z",
        payload={},
    )
    try:
        lease.fence()
        assert _settles(service, "revoked")
        # A command retires the revoked worker's service, whose close outlasts the command.
        with pytest.raises(SessionRecoveryError, match="still closing its earlier worker"):
            _chat(gateway, "chat-after-revocation")
        # The closing service still holds the session's records, so the export is refused
        # as retryable once its bounded wait ends.
        with pytest.raises(SessionRecoveryError, match="still closing its earlier worker"):
            gateway.handle(export)
        # A close that ends within the wait lets the export be recorded.
        monkeypatch.setattr("heartwood.gateway._gateway._RELEASE_WAIT_SECONDS", 10.0)
        timer = Timer(0.2, release.set)
        timer.start()
        result = gateway.handle(export)
        timer.join()
        assert worker.wait_closed(0)
        assert EventKind.AUDIT_EXPORT_RECORDED in [event.kind for event in result.events]
    finally:
        release.set()
        gateway.stop()


def test_a_command_to_an_interrupted_session_waits_for_the_revoked_worker_to_close(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _open_worker_only(monkeypatch)
    monkeypatch.setattr("heartwood.gateway._gateway._RELEASE_WAIT_SECONDS", 0.2)
    platform = Platform()
    gateway = configured_gateway(tmp_path, platform)
    service = gateway._service("session-worker")
    backend = service.backend
    assert isinstance(backend, OpenHandsSdkBackend)
    assert backend._worker_context is not None
    lease = backend._worker_context().workspace.attempt
    worker = gateway._worker_sessions[id(service)]
    assert worker._plan is not None
    release = Event()
    worker._plan = replace(worker._plan, release_preparation=_waiting_for(release))
    backend._event_sink(
        (BackendLifecycleEvent(lifecycle=BackendLifecycle.RUNNING, source_event_id="running"),)
    )
    pause = SessionCommand(
        command_id="pause-after-revocation",
        session_id="session-worker",
        kind=CommandKind.PAUSE,
        created_at="2026-01-01T00:00:00Z",
        payload={},
    )
    try:
        lease.fence()
        assert _settles(service, "revoked")
        # The revoked worker's service still holds the session's records while it closes,
        # so the command is refused as retryable instead of opening them a second time.
        with pytest.raises(SessionRecoveryError, match="still closing its earlier worker"):
            gateway.handle(pause)
        assert bool(service.store.owns_writer)
        release.set()
        assert worker.wait_closed(10)
        gateway.handle(pause)
        assert backend._closed
        outcome = gateway.session_projection(session_id="session-worker").last_command_outcome
        assert outcome is not None
        assert (outcome.command_id, outcome.status) == ("pause-after-revocation", "rejected")
        assert outcome.message == (
            "the revoked worker's run did not settle; continue in a new session"
        )
    finally:
        release.set()
        gateway.stop()


@pytest.mark.parametrize("left", ["run", "review"])
def test_revoked_worker_with_open_work_reports_why_no_replacement_starts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, left: str
) -> None:
    _open_worker_only(monkeypatch)
    platform = Platform()
    gateway = configured_gateway(tmp_path, platform)
    service = gateway._service("session-worker")
    backend = service.backend
    assert isinstance(backend, OpenHandsSdkBackend)
    assert backend._worker_context is not None
    lease = backend._worker_context().workspace.attempt
    call = ProposedToolCall(
        tool_call_id="call-open", tool_name="terminal", risk="medium", summary="Synthetic action"
    )
    backend._event_sink(
        (BackendLifecycleEvent(lifecycle=BackendLifecycle.RUNNING, source_event_id="running"),)
        if left == "run"
        else (
            BackendConfirmationRequestEvent(
                tool_call=call, action_group_id="group-open", source_event_id="request"
            ),
        )
    )
    try:
        lease.fence()
        assert _settles(service, "revoked")
        expected = (
            "the revoked worker's run did not settle"
            if left == "run"
            else "an action proposed by the revoked worker still awaits review"
        )
        projection = gateway.session_projection(session_id="session-worker")
        # A read neither replaces nor closes the revoked worker's service.
        assert gateway._services["session-worker"] is service
        assert bool(service.store.owns_writer)
        notice = projection.researcher_notice
        assert notice is not None
        assert notice.code == "worker-replacement-unavailable"
        assert expected in notice.detail
        command = "pause" if left == "run" else "deny"
        gateway.handle(
            SessionCommand(
                command_id=f"{command}-after-revocation",
                session_id="session-worker",
                kind=CommandKind(command),
                created_at="2026-01-01T00:00:00Z",
                payload={}
                if left == "run"
                else {"target_type": "action-set", "target_id": "group-open"},
            )
        )
        assert platform.calls.count("launch") == 1
        # The command replaces the revoked worker's service and closes its backend, and the
        # refusal names the work that keeps a replacement from starting.
        assert gateway._services.get("session-worker") is not service
        assert not service.store.owns_writer
        assert backend._closed
        record = _retained(gateway)
        assert (record.phase, record.intent) == ("revoked", lease.intent)
        refused = gateway.session_projection(session_id="session-worker")
        assert refused.researcher_notice is not None
        assert expected in refused.researcher_notice.detail
        outcome = refused.last_command_outcome
        assert outcome is not None
        assert (outcome.command_id, outcome.status) == (f"{command}-after-revocation", "rejected")
        assert outcome.message == f"{expected}; continue in a new session"
        # No worker continues the revoked worker's work, and nothing offers to continue it.
        assert refused.lifecycle.status == SessionLifecycle.ERROR
        assert refused.available_commands == ()
        assert refused.pending_approval is None
        gateway.handle(
            SessionCommand(
                command_id=f"chat-after-revocation-{left}",
                session_id="session-worker",
                kind=CommandKind.CHAT,
                created_at="2026-01-01T00:00:00Z",
                payload={"prompt": "Continue."},
            )
        )
        assert platform.calls.count("launch") == 1
        events = service.store.read_events()
        assert not [event for event in events if event.kind == EventKind.ACTION_DISPATCH_STARTED]
    finally:
        gateway.stop()


def test_unobserved_reconciliation_is_retried_while_the_gateway_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("heartwood.gateway._gateway._RECONCILIATION_RETRY_SECONDS", 0.05)
    gateway = configured_gateway(tmp_path, Platform())
    backend = gateway._service("session-worker").backend
    assert isinstance(backend, OpenHandsSdkBackend)
    assert backend._worker_context is not None
    backend._worker_context()
    _end_without_revocation(gateway)

    reconciler = Reconciler()
    reconciler.fail = True
    successor = _successor(gateway, reconciler)
    try:
        assert successor.reconcile_workers() == {"session-worker": "worker-revocation"}
        deadline = monotonic() + 10
        while len(reconciler.records) < 3 and monotonic() < deadline:
            sleep(0.01)
        # Each retry finds the attempt still fenced, because no revocation was observed.
        assert len(reconciler.records) >= 3
        assert {record.phase for record in reconciler.records} == {"fenced"}
        assert _retained(successor).phase == "fenced"
        reconciler.fail = False
        deadline = monotonic() + 10
        while _retained(successor).phase != "revoked" and monotonic() < deadline:
            sleep(0.01)
        assert _retained(successor).phase == "revoked"
        attempts = len(reconciler.records)
        sleep(0.3)
        assert len(reconciler.records) == attempts
        assert successor._services == {}
    finally:
        successor.stop()


def test_attempt_from_other_infrastructure_stays_fenced_and_is_not_retried(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("heartwood.gateway._gateway._RECONCILIATION_RETRY_SECONDS", 0.05)
    gateway = configured_gateway(tmp_path, Platform())
    backend = gateway._service("session-worker").backend
    assert isinstance(backend, OpenHandsSdkBackend)
    assert backend._worker_context is not None
    backend._worker_context()
    _end_without_revocation(gateway)
    calls: list[WorkerAttemptRecord] = []

    def elsewhere(record: WorkerAttemptRecord) -> WorkerRevocationEvidence:
        calls.append(record)
        raise WorkerControlPlaneError("synthetic other control plane")

    successor = SessionGateway(
        project=gateway.project,
        worker_plan_factory=Platform().prepare,
        worker_reconciler=elsewhere,
        env={},
    )
    try:
        assert successor.reconcile_workers() == {"session-worker": "worker-control-plane"}
        sleep(0.3)
        assert len(calls) == 1
        assert _retained(successor).phase == "fenced"
    finally:
        successor.stop()


def _restored(completed_at: str) -> Callable[[WorkerAttemptRecord], WorkerRevocationEvidence]:
    """Stand in for the reconciler of a gateway whose manifest states a restore."""

    def reconcile(record: WorkerAttemptRecord) -> WorkerRevocationEvidence:
        return WorkerRevocationEvidence(
            attempt_id=record.intent.attempt_id,
            sandbox_id=record.runtime.sandbox_id if record.runtime else None,
            observer_id="synthetic-restored-control-plane",
            evidence_sha256="f" * 64,
            outcome="control-plane-removed",
            removal=WorkerControlPlaneRemoval(
                reason="restored-from-backup",
                backup="synthetic-backup",
                backup_completed_at=datetime.fromisoformat(completed_at),
            ),
            control_plane=WorkerControlPlane(
                control_plane_sha256="7" * 64, container_runtime_sha256="8" * 64
            ),
        )

    return reconcile


@pytest.mark.parametrize("left", ["active", "fenced"])
def test_a_restored_gateway_shows_the_turn_of_a_removed_control_plane_as_interrupted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, left: str
) -> None:
    _open_worker_only(monkeypatch)
    platform = Platform()
    gateway = configured_gateway(tmp_path, platform)
    service = gateway._service("session-worker")
    backend = service.backend
    assert isinstance(backend, OpenHandsSdkBackend)
    assert backend._worker_context is not None
    lease = backend._worker_context().workspace.attempt
    backend._event_sink(
        (BackendLifecycleEvent(lifecycle=BackendLifecycle.RUNNING, source_event_id="running"),)
    )
    if left == "fenced":
        platform.fail = "revoke"
        lease.fence()
        assert _settles(service, "fenced")
    assert _retained(gateway).phase == left
    journal = FileSessionStore(gateway.sessions_root, "session-worker").replay_events()
    _end_without_revocation(gateway)

    relaunch = Platform()
    successor = _successor(gateway, _restored("2999-01-01T00:00:00Z"), relaunch)
    try:
        assert successor.reconcile_workers() == {}
        events = FileSessionStore(successor.sessions_root, "session-worker").replay_events()
        # The journal keeps its history and gains the fence and the revocation.
        assert events[: len(journal)] == journal
        appended = [event.payload["phase"] for event in events[len(journal) :]]
        assert appended == (["fenced", "revoked"] if left == "active" else ["revoked"])
        revoked = _retained(successor)
        assert revoked.intent == lease.intent
        assert revoked.revocation is not None
        assert revoked.revocation.outcome == "control-plane-removed"
        projection = successor.session_projection(session_id="session-worker")
        assert projection.lifecycle.status == SessionLifecycle.ERROR
        assert projection.available_commands == ()
        notice = projection.researcher_notice
        assert notice is not None
        assert "run did not settle" in notice.detail
        successor.handle(
            SessionCommand(
                command_id="pause-after-restore",
                session_id="session-worker",
                kind=CommandKind.PAUSE,
                created_at="2026-01-01T00:00:00Z",
                payload={},
            )
        )
        # No worker starts for the interrupted conversation.
        assert relaunch.calls == []
    finally:
        successor.stop()


def test_a_restore_statement_leaves_a_later_attempt_fenced_on_other_infrastructure(
    tmp_path: Path,
) -> None:
    gateway = configured_gateway(tmp_path, Platform())
    backend = gateway._service("session-worker").backend
    assert isinstance(backend, OpenHandsSdkBackend)
    assert backend._worker_context is not None
    backend._worker_context()
    _end_without_revocation(gateway)
    # The backup completed before the attempt was prepared, so it does not cover it.
    successor = _successor(gateway, _restored("2026-01-01T00:00:00Z"))
    try:
        assert successor.reconcile_workers() == {"session-worker": "worker-control-plane"}
        assert _retained(successor).phase == "fenced"
    finally:
        successor.stop()


def test_session_is_refused_while_its_earlier_attempt_is_reconciled(tmp_path: Path) -> None:
    gateway = configured_gateway(tmp_path, Platform())
    backend = gateway._service("session-worker").backend
    assert isinstance(backend, OpenHandsSdkBackend)
    assert backend._worker_context is not None
    backend._worker_context()
    _end_without_revocation(gateway)
    started, release = Event(), Event()
    reconciler = Reconciler()

    def slow(record: WorkerAttemptRecord) -> WorkerRevocationEvidence:
        started.set()
        assert release.wait(timeout=10)
        return reconciler(record)

    relaunch = Platform()
    successor = SessionGateway(
        project=gateway.project,
        worker_plan_factory=relaunch.prepare,
        worker_reconciler=slow,
        env={},
    )
    relaunch.gateway = successor
    result: list[dict[str, str]] = []
    thread = Thread(target=lambda: result.append(successor.reconcile_workers()))
    thread.start()
    try:
        assert started.wait(timeout=10)
        # The control plane is asked without the state lock other sessions and settings need.
        state_lock = cast(RLock, successor._state_lock)
        assert state_lock.acquire(timeout=1)
        state_lock.release()
        with pytest.raises(SessionRecoveryError, match="retry shortly"):
            _chat(successor, "chat-during-reconciliation")
        assert successor.session_projection(session_id="session-worker").conversation == ()
        assert relaunch.calls == []
        release.set()
        thread.join(timeout=10)
        assert result == [{}]
        assert _retained(successor).phase == "revoked"
    finally:
        release.set()
        thread.join(timeout=10)
        successor.stop()


def test_failed_prompt_revocation_is_retried_and_then_admits_a_replacement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("heartwood.gateway.worker_sessions._REVOCATION_RETRY_SECONDS", 0.05)
    _open_worker_only(monkeypatch)
    platform = Platform()
    gateway = configured_gateway(tmp_path, platform)
    service = gateway._service("session-worker")
    backend = service.backend
    assert isinstance(backend, OpenHandsSdkBackend)
    assert backend._worker_context is not None
    lease = backend._worker_context().workspace.attempt
    platform.fail = "revoke"
    try:
        lease.fence()
        deadline = monotonic() + 10
        while platform.calls.count("revoke") < 3 and monotonic() < deadline:
            sleep(0.01)
        assert platform.calls.count("revoke") >= 3
        assert _retained(gateway).phase == "fenced"
        assert not gateway._worker_revoked("session-worker")
        platform.fail = None
        assert _settles(service, "revoked")
        deadline = monotonic() + 10
        while not gateway._worker_revoked("session-worker") and monotonic() < deadline:
            sleep(0.01)
        _chat(gateway, "chat-after-retried-revocation")
        assert platform.calls.count("launch") == 2
        assert gateway._services["session-worker"] is not service
    finally:
        platform.fail = None
        gateway.stop()


def test_command_during_unobserved_reconciliation_never_stops_its_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("heartwood.gateway._gateway._RECONCILIATION_RETRY_SECONDS", 0.05)
    _open_worker_only(monkeypatch)
    gateway = configured_gateway(tmp_path, Platform())
    backend = gateway._service("session-worker").backend
    assert isinstance(backend, OpenHandsSdkBackend)
    assert backend._worker_context is not None
    backend._worker_context()
    _end_without_revocation(gateway)

    reconciler = Reconciler()
    reconciler.fail = True
    relaunch = Platform()
    successor = _successor(gateway, reconciler, relaunch)
    try:
        assert successor.reconcile_workers() == {"session-worker": "worker-revocation"}
        # Neither a command nor a read takes the session out of the retry.
        with pytest.raises(SessionRecoveryError, match="earlier gateway"):
            _chat(successor, "chat-while-unreconciled")
        successor.session_projection(session_id="session-worker")
        assert "session-worker" not in successor._services
        assert relaunch.calls == []
        attempts = len(reconciler.records)
        reconciler.fail = False
        deadline = monotonic() + 10
        while _retained(successor).phase != "revoked" and monotonic() < deadline:
            sleep(0.01)
        assert _retained(successor).phase == "revoked"
        assert len(reconciler.records) > attempts
        # Once revocation is observed, the next command admits a replacement worker.
        _chat(successor, "chat-after-reconciliation")
        assert relaunch.calls[:3] == ["prepare", "launch", "connect"]
    finally:
        successor.stop()


def test_revocation_recorded_by_a_failed_close_still_admits_a_replacement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _open_worker_only(monkeypatch)
    platform = Platform()
    gateway = configured_gateway(tmp_path, platform)
    service = gateway._service("session-worker")
    backend = service.backend
    assert isinstance(backend, OpenHandsSdkBackend)
    assert backend._worker_context is not None
    backend._worker_context()
    worker = gateway._worker_sessions[id(service)]
    assert worker._plan is not None
    released: list[bool] = []

    def release_once() -> None:
        released.append(True)
        if len(released) == 1:
            raise RuntimeError("synthetic native client shutdown failure")

    worker._plan = replace(worker._plan, release_preparation=release_once)
    try:
        # The close revokes the attempt, then fails, so the service is cached again and owned.
        gateway.save_model_profile(gateway.settings_store.load().profile())
        assert not worker.wait_closed(10)
        with gateway._state_lock:
            assert gateway._settle_releases_locked() == ("session-worker",)
        assert gateway._services["session-worker"] is service
        assert _retained(gateway).phase == "revoked"
        failed = worker.close_failed
        assert failed
        # The session can continue, so the command closes the service again instead of
        # recording a refusal with it, and admits a replacement once that close succeeds.
        _chat(gateway, "chat-after-failed-close")
        assert len(released) == 2
        assert worker.wait_closed(0)
        assert not worker.close_failed
        assert gateway._services["session-worker"] is not service
        assert not service.store.owns_writer
        assert platform.calls.count("launch") == 2
    finally:
        gateway.stop()


def test_close_racing_a_finishing_closer_thread_still_closes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class LingeringThread(Thread):
        # The thread stays alive for a while after its close has settled.
        def run(self) -> None:
            super().run()
            sleep(0.5)

    monkeypatch.setattr("heartwood.gateway.worker_sessions.Thread", LingeringThread)
    _open_worker_only(monkeypatch)
    platform = Platform()
    gateway = configured_gateway(tmp_path, platform)
    service = gateway._service("session-worker")
    backend = service.backend
    assert isinstance(backend, OpenHandsSdkBackend)
    assert backend._worker_context is not None
    backend._worker_context()
    worker = gateway._worker_sessions[id(service)]
    assert worker._plan is not None
    released: list[bool] = []

    def release_once() -> None:
        released.append(True)
        if len(released) == 1:
            raise RuntimeError("synthetic native client shutdown failure")

    worker._plan = replace(worker._plan, release_preparation=release_once)
    try:
        # The first close records the revocation and fails; the second follows at once.
        gateway.save_model_profile(gateway.settings_store.load().profile())
        assert not worker.wait_closed(10)
        gateway.save_model_profile(gateway.settings_store.load().profile())
        assert worker.wait_closed(10)
        assert not worker.closing
        assert not service.store.owns_writer
        _chat(gateway, "chat-after-second-close")
        assert gateway._services["session-worker"] is not service
    finally:
        gateway.stop()


def test_close_during_a_retried_revocation_stops_the_retry_without_the_state_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("heartwood.gateway.worker_sessions._REVOCATION_RETRY_SECONDS", 0.05)
    platform = Platform()
    gateway = configured_gateway(tmp_path, platform)
    service = gateway._service("session-worker")
    backend = service.backend
    assert isinstance(backend, OpenHandsSdkBackend)
    assert backend._worker_context is not None
    lease = backend._worker_context().workspace.attempt
    worker = gateway._worker_sessions[id(service)]
    assert worker._plan is not None
    revoke = worker._plan.revoke
    asked, release = Event(), Event()
    calls: list[str] = []

    def stalled(record: WorkerAttemptRecord) -> WorkerRevocationEvidence:
        calls.append("revoke")
        if len(calls) < 3:
            raise TimeoutError("synthetic control plane outage")
        asked.set()
        assert release.wait(timeout=10)
        return revoke(record)

    worker._plan = replace(worker._plan, revoke=stalled)
    try:
        lease.fence()
        assert asked.wait(timeout=10)
        began = monotonic()
        # A settings change while the control plane is being asked again returns at once.
        gateway.save_model_profile(gateway.settings_store.load().profile())
        assert monotonic() - began < 1
        state_lock = cast(RLock, gateway._state_lock)
        assert state_lock.acquire(timeout=1)
        state_lock.release()
        assert "session-worker" in gateway._releasing
        release.set()
        assert worker.wait_closed(10)
        assert _settles(service, "revoked")
        assert not service.store.owns_writer
        retried = len(calls)
        sleep(0.3)
        assert len(calls) == retried
    finally:
        release.set()
        gateway.stop()


def test_failed_close_retries_revocation_until_the_control_plane_returns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("heartwood.gateway.worker_sessions._REVOCATION_RETRY_SECONDS", 0.05)
    monkeypatch.setattr("heartwood.gateway._gateway._RELEASE_WAIT_SECONDS", 0.1)
    _open_worker_only(monkeypatch)
    platform = Platform()
    gateway = configured_gateway(tmp_path, platform)
    service = gateway._service("session-worker")
    backend = service.backend
    assert isinstance(backend, OpenHandsSdkBackend)
    assert backend._worker_context is not None
    lease = backend._worker_context().workspace.attempt
    worker = gateway._worker_sessions[id(service)]
    source = _local_skill(gateway)
    platform.fail = "revoke"
    try:
        lease.fence()
        deadline = monotonic() + 10
        while platform.calls.count("revoke") < 2 and monotonic() < deadline:
            sleep(0.01)
        # A Skill change leaves the service configuration unchanged.
        inspected = gateway.inspect_local_skill(source)
        gateway.install_local_skill(
            source, expected_tree_sha256=inspected["tree_sha256"], approved=True
        )
        asked = platform.calls.count("revoke")
        deadline = monotonic() + 10
        while platform.calls.count("revoke") < asked + 2 and monotonic() < deadline:
            sleep(0.01)
        assert platform.calls.count("revoke") >= asked + 2
        # Until revocation is observed, the session is fenced, owned and refused as retryable.
        assert worker.closing
        with pytest.raises(SessionRecoveryError, match="closing"):
            _chat(gateway, "chat-while-revocation-fails")
        gateway.session_projection(session_id="session-worker")
        assert "session-worker" not in gateway._services
        assert _retained(gateway).phase == "fenced"
        assert bool(service.store.owns_writer)
        assert platform.calls.count("launch") == 1
        # The control plane returns: the retry revokes, with no reset or stop.
        platform.fail = None
        assert worker.wait_closed(10)
        assert _retained(gateway).phase == "revoked"
        assert not service.store.owns_writer
        _chat(gateway, "chat-after-revocation")
        assert platform.calls.count("launch") == 2
        assert gateway._services["session-worker"] is not service
    finally:
        platform.fail = None
        gateway.stop()


def test_settings_change_never_revokes_a_live_worker_under_the_state_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _open_worker_only(monkeypatch)
    platform = Platform()
    gateway = configured_gateway(tmp_path, platform)
    service = gateway._service("session-worker")
    backend = service.backend
    assert isinstance(backend, OpenHandsSdkBackend)
    assert backend._worker_context is not None
    backend._worker_context()
    worker = gateway._worker_sessions[id(service)]
    assert worker._plan is not None
    revoke = worker._plan.revoke
    asked, release = Event(), Event()

    def stalled(record: WorkerAttemptRecord) -> WorkerRevocationEvidence:
        asked.set()
        assert release.wait(timeout=20)
        return revoke(record)

    worker._plan = replace(worker._plan, revoke=stalled)
    profile = gateway.settings_store.load().profile()
    try:
        began = monotonic()
        gateway.save_model_profile(replace(profile, model="openai/synthetic-updated"))
        assert monotonic() - began < 2
        assert gateway.settings_store.load().profile().model == "openai/synthetic-updated"
        assert asked.wait(timeout=10)
        state_lock = cast(RLock, gateway._state_lock)
        assert state_lock.acquire(timeout=1)
        state_lock.release()
        began = monotonic()
        gateway.session_projection(session_id="session-other")
        gateway.session_projection(session_id="session-worker")
        assert monotonic() - began < 2
        assert "session-worker" in gateway._releasing
        assert bool(service.store.owns_writer)
        release.set()
        assert worker.wait_closed(10)
        assert _retained(gateway).phase == "revoked"
        assert not service.store.owns_writer
    finally:
        release.set()
        gateway.stop()


def test_same_session_read_answers_during_a_stalled_worker_preparation(tmp_path: Path) -> None:
    platform = Platform()
    gateway = configured_gateway(tmp_path, platform)
    preparing, release = Event(), Event()
    prepare = platform.prepare

    def slow_prepare(request: WorkerSessionRequest) -> WorkerSessionPlan:
        preparing.set()
        assert release.wait(timeout=20)
        return prepare(request)

    gateway._worker_plan_factory = slow_prepare
    command = Thread(target=lambda: gateway.handle(_chat_command("chat-during-preparation")))
    command.daemon = True
    command.start()
    try:
        assert preparing.wait(timeout=10)
        answered: list[object] = []
        reader = Thread(
            target=lambda: answered.append(gateway.session_projection(session_id="session-worker")),
            daemon=True,
        )
        reader.start()
        reader.join(timeout=2)
        assert answered
    finally:
        release.set()
        command.join(timeout=10)
        gateway.stop()


def test_gateway_capability_refusal_at_launch_keeps_its_diagnostic(tmp_path: Path) -> None:
    platform = Platform()
    original = platform.prepare
    gateway = configured_gateway(tmp_path, platform)
    service = gateway._service("session-worker")

    def prepare(request: WorkerSessionRequest) -> WorkerSessionPlan:
        plan = original(request)

        def launch(_intent: WorkerAttemptIntent) -> WorkerRuntimeBinding:
            raise WorkerGatewayCapabilityError("synthetic gateway lacks a deletion capability")

        return replace(plan, launch=launch)

    gateway._worker_plan_factory = prepare
    gateway._worker_sessions[id(service)]._prepare = prepare
    try:
        result = gateway.handle(
            SessionCommand(
                command_id="chat-refused-gateway",
                session_id="session-worker",
                kind=CommandKind.CHAT,
                created_at="2026-01-01T00:00:00Z",
                payload={"prompt": "Start the synthetic analysis."},
            )
        )
        assert result.events[-1].kind == EventKind.ERROR_RECORDED
        assert str(result.events[-1].payload["reason"]).startswith("HW-WORKER-001: ")
        # Nothing was created, so the attempt is revoked without outside reconciliation.
        assert _settles(service, "revoked")
        errors = [e for e in service.replay_events() if e.kind == EventKind.ERROR_RECORDED]
        # The first read's answer is discarded with its fenced attempt, so the command's
        # refusal carries the diagnostic.
        assert errors
        assert all(str(e.payload["reason"]).startswith("HW-WORKER-001: ") for e in errors)
        assert not any("reconciliation" in str(e.payload["reason"]) for e in errors)
    finally:
        gateway.stop()

    # After the gateway is corrected, the next serving process replaces the refused attempt.
    relaunch = Platform()
    successor = _successor(gateway, None, relaunch)
    try:
        restored = successor._service("session-worker").backend
        assert isinstance(restored, OpenHandsSdkBackend)
        assert restored._worker_context is not None
        restored._worker_context()
        assert relaunch.calls == ["prepare", "launch", "connect"]
    finally:
        successor.stop()
