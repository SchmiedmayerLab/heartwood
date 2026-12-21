# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""Activity reports and drains decide idle shutdown from the gateway's own state."""

from __future__ import annotations

import hashlib
import json
import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from threading import Condition, Event
from types import SimpleNamespace
from typing import Any, cast

import pytest
from pydantic import ValidationError

from heartwood.audit import prepare_audit_event
from heartwood.core_adapter import (
    BackendConfirmationRequestEvent,
    BackendConfirmationResolutionEvent,
    BackendEvent,
    BackendLifecycle,
    BackendLifecycleEvent,
    BackendToolCallEvent,
    DeterministicAgentBackend,
    FileSessionStore,
    ProposedToolCall,
    SessionService,
)
from heartwood.core_adapter.external_actions import (
    ExternalActionDecision,
    ExternalActionObservation,
    ExternalActionProposal,
)
from heartwood.gateway import (
    ModelArtifact,
    ModelDownload,
    ProjectContext,
    RestGateway,
    RestRequest,
    SessionGateway,
)
from heartwood.gateway._gateway_activity import ActivityState
from heartwood.gateway._lifecycle import (
    GatewayClosedError,
    GatewayDrainedError,
    GatewayOperations,
)
from heartwood.gateway._local_models import LocalModelChoice
from heartwood.schemas.gateway_activity import GatewayActivity, GatewayDrainRequest
from heartwood.session import (
    CommandKind,
    EventKind,
    JsonValue,
    SessionCommand,
    SessionEvent,
    compute_session_event_hash,
)
from packages.gateway.tests.outside_retry_fixtures import OutsideService, outside_review

_HOUR = 3600
_PROMPT = "Summarize cohort-alpha.csv with token sk-synthetic-secret"


class _Clock:
    """A wall clock that tests advance; events keep their own recorded time."""

    def __init__(self) -> None:
        self.now = time.time()

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def _command(kind: CommandKind, *, number: int = 0, **payload: object) -> SessionCommand:
    return SessionCommand.model_validate(
        {
            "command_id": f"session-1-{kind.value}-{number}",
            "session_id": "session-1",
            "kind": kind,
            "actor_id": "synthetic-user",
            "created_at": "2026-01-01T00:00:00Z",
            "payload": payload,
        }
    )


def _drain(idle: int = 0, review: int | None = None) -> GatewayDrainRequest:
    # Test-only: an idle limit of zero, which a request cannot carry, checks activity alone.
    return GatewayDrainRequest.model_construct(
        schema_version="heartwood.gateway-drain-request.v1",
        purpose="idle",
        idle_limit_seconds=idle,
        review_limit_seconds=review,
    )


_UPDATE = GatewayDrainRequest(schema_version="heartwood.gateway-drain-request.v1", purpose="update")


def _with_clock(gateway: SessionGateway) -> _Clock:
    clock = _Clock()
    gateway._operations.clock = clock
    gateway._operations.monotonic = clock
    gateway._operations.started_at = clock.now
    return clock


@pytest.fixture
def gateway(tmp_path: Path) -> Iterator[SessionGateway]:
    gateway = SessionGateway(project=ProjectContext(tmp_path), env={}, backend_id="deterministic")
    try:
        yield gateway
    finally:
        gateway.stop()


def _running_gateway(tmp_path: Path) -> SessionGateway:
    class RunningBackend(DeterministicAgentBackend):
        def submit_turn(self, *, session_id: str, prompt: str) -> tuple[BackendEvent, ...]:
            del session_id, prompt
            return (BackendLifecycleEvent(lifecycle=BackendLifecycle.RUNNING),)

    return SessionGateway(
        project=ProjectContext(tmp_path),
        env={},
        service_factory=lambda root, session_id: SessionService.local_default(
            root, session_id=session_id, backend=RunningBackend(), env={}
        ),
    )


def test_an_idle_gateway_drains_refuses_commands_and_reopens_after_the_timeout(
    gateway: SessionGateway,
) -> None:
    clock = _with_clock(gateway)
    clock.advance(_HOUR)
    report = gateway.activity()
    assert report.idle_seconds == _HOUR
    assert report.admission == "open"
    assert report.last_command_at is None
    assert gateway.drain(_drain(idle=2 * _HOUR), reopen_after=60).reasons == ("recent-activity",)

    drained = gateway.drain(_drain(idle=_HOUR), reopen_after=60)

    assert drained.status == "drained"
    assert drained.reopens_at is not None
    assert drained.reopens_at.timestamp() == pytest.approx(clock.now + 60)
    assert gateway.activity().admission == "drained"
    with pytest.raises(GatewayDrainedError) as refused:
        gateway.handle(_command(CommandKind.CHAT, prompt="Plan"))
    assert refused.value.code == "HW-INGRESS-006"
    response = RestGateway(gateway).handle(
        RestRequest(
            method="POST",
            path="/sessions/session-1/commands",
            body=_command(CommandKind.CHAT, prompt="Plan").model_dump_json(),
        )
    )
    assert response.status_code == 503
    assert response.body["code"] == "HW-INGRESS-006"

    clock.advance(60)
    assert gateway.activity().admission == "open"
    result = gateway.handle(_command(CommandKind.CHAT, prompt="Plan"))
    assert result.events
    assert gateway.activity().last_command_at is not None


def test_a_running_turn_keeps_idle_at_zero_and_the_gateway_busy(tmp_path: Path) -> None:
    gateway = _running_gateway(tmp_path)
    try:
        clock = _with_clock(gateway)
        gateway.handle(_command(CommandKind.CHAT, prompt=_PROMPT))
        clock.advance(2 * _HOUR)

        report = gateway.activity()
        result = gateway.drain(_drain(), reopen_after=60)

        assert report.running_turns == 1
        assert report.idle_seconds == 0
        assert (result.status, result.reasons) == ("busy", ("agent-turn",))
        assert gateway.activity().admission == "open"
        gateway.handle(_command(CommandKind.PAUSE))
        assert gateway.activity().running_turns == 0
    finally:
        gateway.stop()


def test_a_running_turn_keeps_the_gateway_busy_through_an_update_drain(tmp_path: Path) -> None:
    gateway = _running_gateway(tmp_path)
    try:
        gateway.handle(_command(CommandKind.CHAT, prompt=_PROMPT))
        result = gateway.drain(_UPDATE, reopen_after=60)
        assert (result.status, result.reasons) == ("busy", ("agent-turn",))
        assert gateway.activity().admission == "open"
        gateway.handle(_command(CommandKind.PAUSE))
        assert gateway.drain(_UPDATE, reopen_after=60).status == "drained"
    finally:
        gateway.stop()


def test_an_update_drain_ignores_reviews_event_streams_and_recent_activity(
    gateway: SessionGateway,
) -> None:
    _with_clock(gateway)
    # A command a moment ago, an open review and an open event stream.
    gateway.handle(_command(CommandKind.CHAT, prompt=_PROMPT))
    stream = gateway.websocket(session_id="session-1")
    report = gateway.activity()
    assert (report.open_reviews, report.client_connections) == (1, 1)
    assert set(gateway.drain(_drain(idle=_HOUR), reopen_after=60).reasons) == {
        "review",
        "client-connection",
    }

    drained = gateway.drain(_UPDATE, reopen_after=60)

    assert drained.status == "drained"
    with pytest.raises(GatewayDrainedError):
        gateway.handle(_command(CommandKind.CHAT, number=1, prompt="Plan"))
    # The review stays in the session journal for the next launch.
    assert gateway.session_projection(session_id="session-1").pending_approval is not None
    stream.close()


@pytest.mark.parametrize(
    "fields",
    [
        {"idle_limit_seconds": 60},
        {"purpose": "idle"},
        {"purpose": "update", "idle_limit_seconds": 60},
        {"purpose": "update", "review_limit_seconds": 60},
        {"purpose": "restart", "idle_limit_seconds": 60},
    ],
)
def test_a_drain_request_names_exactly_the_limits_of_its_purpose(
    fields: dict[str, object],
) -> None:
    with pytest.raises(ValidationError):
        GatewayDrainRequest.model_validate(
            {"schema_version": "heartwood.gateway-drain-request.v1", **fields}
        )


def test_an_open_review_keeps_the_gateway_busy_until_the_review_limit(
    gateway: SessionGateway,
) -> None:
    clock = _with_clock(gateway)
    gateway.handle(_command(CommandKind.CHAT, prompt=_PROMPT))
    # The review's age is measured from its event's recorded wall-clock time.
    clock.now = time.time() + 2 * _HOUR

    report = gateway.activity()
    assert report.open_reviews == 1
    assert report.oldest_review_age_seconds is not None
    assert report.oldest_review_age_seconds >= 2 * _HOUR
    assert report.idle_seconds == 0
    busy = gateway.drain(_drain(), reopen_after=60)
    assert (busy.status, busy.reasons) == ("busy", ("review",))
    assert gateway.drain(_drain(review=3 * _HOUR), reopen_after=60).reasons == ("review",)

    # Reviews older than the project's review limit are the only activity.
    drained = gateway.drain(_drain(idle=_HOUR, review=_HOUR), reopen_after=60)

    assert drained.status == "drained"
    assert gateway.session_projection(session_id="session-1").pending_approval is not None
    stopped = SessionGateway(project=gateway.project, env={}, backend_id="deterministic")
    try:
        assert stopped.activity().open_reviews == 1
    finally:
        stopped.stop()


def test_overlapping_reviews_use_the_oldest_age_and_wait_for_each_review_limit(
    tmp_path: Path,
) -> None:
    backend = DeterministicAgentBackend()
    gateway = SessionGateway(
        project=ProjectContext(tmp_path),
        env={},
        service_factory=lambda root, session_id: SessionService.local_default(
            root,
            session_id=session_id,
            backend=backend,
            env={},
            clock=lambda: datetime.fromtimestamp(clock(), UTC).isoformat(),
        ),
    )
    try:
        clock = _with_clock(gateway)
        clock.now = float(int(clock.now) + 1)
        gateway.handle(_command(CommandKind.CHAT, prompt=_PROMPT))
        older = gateway.session_projection(session_id="session-1").pending_approval
        assert older is not None

        clock.advance(2 * _HOUR)
        newer_call = ProposedToolCall(
            tool_call_id="synthetic-newer-call",
            tool_name="heartwood.synthetic.noop",
            risk="low",
            summary="Review a second synthetic action",
        )
        newer_group = "synthetic-newer-group"
        backend._event_sink(
            (
                BackendToolCallEvent(tool_call=newer_call),
                BackendConfirmationRequestEvent(tool_call=newer_call, action_group_id=newer_group),
            )
        )
        selected = gateway.session_projection(session_id="session-1").pending_approval
        assert selected is not None
        assert selected.group_id == newer_group
        report = gateway.activity()
        assert report.open_reviews == 1
        assert report.oldest_review_age_seconds == 2 * _HOUR
        assert report.idle_seconds == 0

        limit = _drain(review=_HOUR)
        clock.advance(_HOUR - 1)
        assert gateway.drain(limit, reopen_after=60).reasons == ("review",)
        clock.advance(1)
        assert gateway.drain(limit, reopen_after=60).status == "drained"
        assert gateway.activity().open_reviews == 1
        with pytest.raises(GatewayDrainedError):
            gateway.handle(
                _command(CommandKind.DENY, target_type="action-set", target_id=newer_group)
            )
        clock.advance(60)
        assert gateway.activity().admission == "open"

        backend._event_sink(
            (
                BackendConfirmationResolutionEvent(
                    tool_call=newer_call, action_group_id=newer_group, approved=False
                ),
            )
        )
        selected = gateway.session_projection(session_id="session-1").pending_approval
        assert selected is not None
        assert selected.group_id == older.group_id
        report = gateway.activity()
        assert report.open_reviews == 1
        assert report.oldest_review_age_seconds == 3 * _HOUR + 60
        assert gateway.drain(_drain(), reopen_after=60).reasons == ("review",)

        gateway.handle(
            _command(CommandKind.DENY, target_type="action-set", target_id=older.group_id)
        )
        report = gateway.activity()
        assert report.open_reviews == 0
        assert report.oldest_review_age_seconds is None
    finally:
        gateway.stop()


@pytest.mark.parametrize("proposal_first", [True, False])
def test_review_age_uses_confirmation_time_when_replaying_an_unserved_session(
    gateway: SessionGateway, *, proposal_first: bool
) -> None:
    clock = _with_clock(gateway)
    start = int(clock.now) + 1
    session_id = "session-1"
    gateway.project.initialize()
    gateway.session_catalog.ensure(session_id)
    store = FileSessionStore(gateway.sessions_root, session_id)

    def append(seconds: int, kind: EventKind, **payload: JsonValue) -> None:
        sequence, previous_hash = store.verified_head()
        event = SessionEvent(
            event_id=f"event-{sequence}",
            session_id=session_id,
            sequence=sequence,
            kind=kind,
            occurred_at=datetime.fromtimestamp(start + seconds, UTC).isoformat(),
            payload=payload,
            previous_event_hash=previous_hash,
        )
        store.commit_event(
            event,
            prepare_audit_event(
                session_id=session_id,
                sequence=sequence,
                previous_event_hash=previous_hash,
                event_type=kind.value,
                occurred_at=event.occurred_at,
                payload={"session_event_hash": compute_session_event_hash(event)},
            ),
        )

    old_call = {"tool_call_id": "old-call", "tool_name": "terminal"}
    new_call = {"tool_call_id": "new-call", "tool_name": "terminal"}
    new_request: dict[str, JsonValue] = {**new_call, "group_id": "new-review"}

    store.acquire_writer()
    try:
        append(1, EventKind.CONFIRMATION_REQUESTED, request={**old_call, "group_id": "old-review"})
        if proposal_first:
            append(2, EventKind.TOOL_CALL_PROPOSED, **new_call)
        append(90, EventKind.CONFIRMATION_REQUESTED, request=new_request)
        append(
            91,
            EventKind.CONFIRMATION_RESOLVED,
            tool_call_id="old-call",
            group_id="old-review",
            decision="denied",
        )
        if not proposal_first:
            append(95, EventKind.TOOL_CALL_PROPOSED, **new_call)
        append(96, EventKind.CONFIRMATION_REQUESTED, request=new_request)
    finally:
        store.release_writer()

    clock.now = start + 101
    assert session_id not in gateway._services
    report = gateway.activity()
    assert report.open_reviews == 1
    assert report.oldest_review_age_seconds == 11
    assert report.idle_seconds == 0
    limit = GatewayDrainRequest(
        schema_version="heartwood.gateway-drain-request.v1",
        purpose="idle",
        idle_limit_seconds=1,
        review_limit_seconds=60,
    )
    busy = gateway.drain(limit, reopen_after=60)
    assert (busy.status, busy.reasons) == ("busy", ("review",))
    clock.now = start + 150
    assert gateway.drain(limit, reopen_after=60).status == "drained"


def test_a_command_admitted_before_a_review_limit_drain_keeps_the_gateway_busy(
    tmp_path: Path,
) -> None:
    deciding, release = Event(), Event()

    class SlowDecision(DeterministicAgentBackend):
        def resolve_confirmation(self, **kwargs: object) -> tuple[BackendEvent, ...]:
            deciding.set()
            assert release.wait(timeout=5)
            return super().resolve_confirmation(**kwargs)  # type: ignore[arg-type]

    gateway = SessionGateway(
        project=ProjectContext(tmp_path),
        env={},
        service_factory=lambda root, session_id: SessionService.local_default(
            root,
            session_id=session_id,
            backend=SlowDecision(persistence_path=root / session_id / ".deterministic.json"),
            env={},
        ),
    )
    try:
        clock = _with_clock(gateway)
        gateway.handle(_command(CommandKind.CHAT, prompt="Plan"))
        clock.advance(2 * _HOUR)
        pending = gateway.session_projection(session_id="session-1").pending_approval
        assert pending is not None
        expired = _drain(idle=_HOUR, review=_HOUR)
        deny = _command(CommandKind.DENY, target_type="action-set", target_id=pending.group_id)
        with ThreadPoolExecutor(max_workers=1) as executor:
            decision = executor.submit(gateway.handle, deny)
            try:
                assert deciding.wait(timeout=5)
                in_progress = gateway.drain(expired, reopen_after=60)
            finally:
                release.set()
            decision.result(timeout=5)

        assert in_progress.reasons == ("command",)
        # The decision closed the review; its time now counts as activity.
        after = gateway.drain(expired, reopen_after=60)
        assert (after.status, after.reasons) == ("busy", ("recent-activity",))
        assert gateway.activity().admission == "open"
    finally:
        gateway.stop()


class _ParkingCondition(Condition):
    """Signal when a caller waits, so a test knows a command is held by a drain."""

    def __init__(self) -> None:
        super().__init__()
        self.parked = Event()

    def wait_for[T](self, predicate: Callable[[], T], timeout: float | None = None) -> T:
        if not predicate():
            self.parked.set()
        return super().wait_for(predicate, timeout)


@pytest.mark.parametrize("outcome", ["drained", "busy"])
def test_a_command_during_the_drain_check_waits_for_its_outcome(
    gateway: SessionGateway, monkeypatch: pytest.MonkeyPatch, outcome: str
) -> None:
    checking, release = Event(), Event()
    check = gateway._activity_state
    condition = _ParkingCondition()
    gateway._operations._condition = condition

    def blocked_check() -> ActivityState:
        checking.set()
        assert release.wait(timeout=5)
        return check()

    with ThreadPoolExecutor(max_workers=2) as executor:
        monkeypatch.setattr(gateway, "_activity_state", blocked_check)
        drain = executor.submit(gateway.drain, _drain(), reopen_after=60)
        assert checking.wait(timeout=5)
        monkeypatch.setattr(gateway, "_activity_state", check)
        if outcome == "busy":
            # An open stream makes the check answer busy.
            stream = gateway.websocket(session_id="session-1")
        command = executor.submit(gateway.handle, _command(CommandKind.CHAT, prompt="Plan"))
        # The command arrived before the answer and waits for it.
        assert condition.parked.wait(timeout=5)
        assert not command.done()
        release.set()
        result = drain.result(timeout=5)
        if outcome == "drained":
            assert result.status == "drained"
            with pytest.raises(GatewayDrainedError):
                command.result(timeout=5)
            assert gateway.replay_events(session_id="session-1") == ()
        else:
            assert result.reasons == ("client-connection",)
            assert command.result(timeout=5).events
            stream.close()


def test_drains_run_one_at_a_time() -> None:
    operations = GatewayOperations()
    condition = _ParkingCondition()
    operations._condition = condition
    first_checking, release = Event(), Event()
    active: list[int] = []
    overlaps: list[int] = []

    def check(blocking: bool) -> tuple[str, ...]:
        active.append(1)
        overlaps.append(len(active))
        if blocking:
            first_checking.set()
            assert release.wait(timeout=5)
        active.pop()
        return ("client-connection",) if blocking else ()

    with ThreadPoolExecutor(max_workers=2) as executor:
        first = executor.submit(operations.drain, lambda: check(True), reopen_after=60)
        assert first_checking.wait(timeout=5)
        second = executor.submit(operations.drain, lambda: check(False), reopen_after=60)
        assert condition.parked.wait(timeout=5)
        assert overlaps == [1]
        release.set()
        assert first.result(timeout=5)[0] == "busy"
        assert second.result(timeout=5)[0] == "drained"
    assert overlaps == [1, 1]
    assert operations.drained


def test_a_failed_drain_check_leaves_admission_open() -> None:
    operations = GatewayOperations()

    def unreadable() -> tuple[str, ...]:
        raise OSError("synthetic unreadable journal")

    with pytest.raises(OSError, match="unreadable"):
        operations.drain(unreadable, reopen_after=60)
    assert not operations.drained
    with operations.command():
        assert operations.commands == 1


def test_a_live_client_connection_keeps_the_gateway_busy(gateway: SessionGateway) -> None:
    clock = _with_clock(gateway)
    stream = gateway.websocket(session_id="session-1")
    clock.advance(_HOUR)
    report = gateway.activity()
    assert report.client_connections == 1
    assert report.idle_seconds == 0
    assert gateway.drain(_drain(), reopen_after=60).reasons == ("client-connection",)

    stream.close()
    clock.advance(30)

    assert gateway.activity().idle_seconds == 30
    assert gateway.drain(_drain(idle=60), reopen_after=60).reasons == ("recent-activity",)


@pytest.mark.parametrize("stage", ["download", "selection"])
def test_a_model_download_keeps_the_gateway_busy_until_it_ends(
    gateway: SessionGateway, monkeypatch: pytest.MonkeyPatch, stage: str
) -> None:
    clock = _with_clock(gateway)
    entered, release = Event(), Event()

    def block() -> None:
        entered.set()
        assert release.wait(timeout=5)

    def download(_artifact: ModelArtifact, *, cache_dir: Path, **_: object) -> Path:
        if stage == "download":
            block()
            raise ConnectionError("synthetic interrupted download")
        return cache_dir / "model.gguf"

    monkeypatch.setattr("heartwood.gateway._model_artifacts.download_model_artifact", download)
    content = b"synthetic weights"
    manager = gateway.local_model_manager
    # The selection of a finished download runs while the download still counts.
    manager.on_ready = lambda _model_id, _path, _runtime: block()
    manager.start_model(
        ModelArtifact(
            artifact_id="synthetic-model",
            runtime_profile="llama-cpp-cpu",
            purpose="Synthetic download.",
            source_repository="example/synthetic-model",
            source_path="model.gguf",
            source_revision="0123456789abcdef",
            artifact_format="GGUF",
            artifact_size_bytes=len(content),
            minimum_free_bytes=2 * len(content),
            artifact_sha256=hashlib.sha256(content).hexdigest(),
            license_posture="Synthetic test fixture.",
            model_alias="synthetic-model",
        )
    )
    try:
        assert entered.wait(timeout=5)
        clock.advance(_HOUR)
        downloading = gateway.activity()
        drain = gateway.drain(_drain(), reopen_after=60)
    finally:
        release.set()
        manager.close(timeout=5)
    assert downloading.model_transfers == 1
    assert downloading.idle_seconds == 0
    assert drain.reasons == ("model-transfer",)

    clock.advance(30)
    finished = gateway.activity()

    assert finished.model_transfers == 0
    assert finished.idle_seconds == 30
    assert manager.statuses()[0].status == ("error" if stage == "download" else "ready")
    assert gateway.drain(_drain(idle=60), reopen_after=60).reasons == ("recent-activity",)


def test_a_model_bundle_export_keeps_the_gateway_busy_until_it_ends(
    gateway: SessionGateway, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = _with_clock(gateway)
    entered, release = Event(), Event()

    def export(_choice: LocalModelChoice, **_: object) -> Path:
        entered.set()
        assert release.wait(timeout=5)
        raise OSError("synthetic full disk")

    monkeypatch.setattr("heartwood.gateway._model_transfer.export_model_bundle", export)
    content = b"GGUF synthetic weights"
    source = tmp_path / "source.gguf"
    source.write_bytes(content)
    choice = LocalModelChoice(
        model_id="synthetic-transfer-model",
        label="Synthetic transfer model",
        purpose="Synthetic transfer.",
        runtime="llama-cpp",
        source_repository="example/synthetic-transfer-model",
        source_revision="a" * 40,
        source_path="model.gguf",
        size_bytes=len(content),
        minimum_free_bytes=len(content),
        license_posture="Apache-2.0",
        catalog_source="catalog",
        context_window=32_768,
        artifact_sha256=hashlib.sha256(content).hexdigest(),
        minimum_resource_envelope="Synthetic resources.",
        recommended_resource_envelope="Synthetic resources.",
        license_id="Apache-2.0",
        precision="Q4_K_M",
        recommended_ram_bytes=1_024,
        recommended_disk_bytes=1_024,
        maximum_context_window=32_768,
        recommended_cpu_count=1,
    )
    manager = gateway.model_transfer_manager
    manager.start_export(choice=choice, model_path=source, bundle_path=tmp_path / "model.zip")
    try:
        assert entered.wait(timeout=5)
        clock.advance(_HOUR)
        exporting = gateway.activity()
        drain = gateway.drain(_drain(), reopen_after=60)
    finally:
        release.set()
        manager.close(timeout=5)
    assert exporting.model_transfers == 1
    assert exporting.idle_seconds == 0
    assert drain.reasons == ("model-transfer",)

    clock.advance(30)

    assert gateway.activity().idle_seconds == 30
    assert gateway.drain(_drain(idle=60), reopen_after=60).reasons == ("recent-activity",)


def test_a_drained_gateway_starts_no_model_download_and_keeps_settings_reads(
    gateway: SessionGateway, monkeypatch: pytest.MonkeyPatch
) -> None:
    started: list[object] = []

    def start(model: object) -> ModelDownload:
        started.append(model)
        return ModelDownload(
            model_id="synthetic-model", status="downloading", bytes_downloaded=0, bytes_total=1
        )

    monkeypatch.setattr(gateway.local_model_manager, "start_model", start)
    monkeypatch.setattr(
        gateway.local_models,
        "_require_downloadable_local_model",
        lambda _model_id: SimpleNamespace(download_model=lambda: "synthetic-model"),
    )
    clock = _with_clock(gateway)
    clock.advance(_HOUR)
    assert gateway.drain(_drain(idle=_HOUR), reopen_after=60).status == "drained"

    with pytest.raises(GatewayDrainedError) as refused:
        gateway.download_local_model("synthetic-model")
    response = RestGateway(gateway).handle(
        RestRequest(
            method="POST",
            path="/settings/models/downloads",
            body=json.dumps({"model_id": "synthetic-model"}),
        )
    )

    assert refused.value.code == "HW-INGRESS-006"
    assert "starts no model download or transfer" in refused.value.detail
    assert response.status_code == 503
    assert response.body["code"] == "HW-INGRESS-006"
    assert started == []
    # Settings that start nothing stay available.
    assert gateway.model_artifacts()["downloads"] == []

    clock.advance(60)
    assert gateway.download_local_model("synthetic-model")["status"] == "downloading"
    assert started == ["synthetic-model"]


class _Started(Exception):  # noqa: N818
    """Raised by a patched start once it is reached, in place of a real transfer."""


def _transfer_starts(
    gateway: SessionGateway, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> dict[str, Callable[[], object]]:
    """Return each model transfer start, with its preconditions satisfied and its work patched.

    Every start raises ``_Started`` once it reaches the manager or the copy.
    """
    models = gateway.local_models

    def started(*_args: object, **_kwargs: object) -> None:
        raise _Started

    monkeypatch.setattr(gateway.local_model_manager, "start_model", started)
    monkeypatch.setattr(gateway.model_transfer_manager, "start_export", started)
    monkeypatch.setattr(gateway.model_transfer_manager, "start_import", started)
    monkeypatch.setattr("heartwood.gateway._local_model_lifecycle.import_local_model", started)
    choice = SimpleNamespace(download_model=lambda: "synthetic-model")
    monkeypatch.setattr(models, "_require_downloadable_local_model", lambda _model_id: choice)
    monkeypatch.setattr(models, "_custom_local_model_choice", lambda *_a, **_k: choice)
    monkeypatch.setattr(models, "_model_transfer_warnings", lambda _choice: ())
    monkeypatch.setattr(models, "_trusted_transferred_model_choice", lambda model: model)
    selected = SimpleNamespace(
        artifact_id="synthetic-model",
        to_choice=lambda: choice,
        resolved_path=lambda _project: tmp_path / "model.gguf",
    )
    monkeypatch.setattr(
        models, "config_store", SimpleNamespace(load=lambda: SimpleNamespace(local_model=selected))
    )
    monkeypatch.setattr(
        "heartwood.gateway._local_model_lifecycle.inspect_model_bundle",
        lambda _path: SimpleNamespace(manifest_sha256="digest", model=choice),
    )
    return {
        "download": lambda: gateway.download_local_model("synthetic-model"),
        "custom download": lambda: gateway.download_custom_local_model("example/model"),
        "bundle export": lambda: gateway.export_local_model(tmp_path / "model.zip"),
        "bundle import": lambda: gateway.import_local_model_bundle(
            tmp_path / "model.zip", approved=True, manifest_sha256="digest"
        ),
        "local import": lambda: gateway.import_local_model(
            tmp_path / "model.gguf",
            source_repository="example/model",
            source_revision="a" * 40,
            license_posture="Apache-2.0",
            context_window=32_768,
        ),
    }


@pytest.mark.parametrize(
    "start", ["download", "custom download", "bundle export", "bundle import", "local import"]
)
def test_a_drained_gateway_refuses_every_model_transfer_start(
    gateway: SessionGateway, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, start: str
) -> None:
    starts = _transfer_starts(gateway, monkeypatch, tmp_path)
    clock = _with_clock(gateway)
    clock.advance(_HOUR)
    assert gateway.drain(_drain(idle=_HOUR), reopen_after=60).status == "drained"

    with pytest.raises(GatewayDrainedError) as refused:
        starts[start]()

    assert "starts no model download or transfer" in refused.value.detail
    clock.advance(60)
    with pytest.raises(_Started):
        starts[start]()


@pytest.mark.parametrize("outcome", ["drained", "busy"])
def test_a_transfer_start_during_the_drain_check_waits_for_its_outcome(
    gateway: SessionGateway, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, outcome: str
) -> None:
    starts = _transfer_starts(gateway, monkeypatch, tmp_path)
    checking, release = Event(), Event()
    check = gateway._activity_state
    condition = _ParkingCondition()
    gateway._operations._condition = condition

    def blocked_check() -> ActivityState:
        checking.set()
        assert release.wait(timeout=5)
        return check()

    with ThreadPoolExecutor(max_workers=2) as executor:
        monkeypatch.setattr(gateway, "_activity_state", blocked_check)
        drain = executor.submit(gateway.drain, _drain(), reopen_after=60)
        assert checking.wait(timeout=5)
        monkeypatch.setattr(gateway, "_activity_state", check)
        if outcome == "busy":
            stream = gateway.websocket(session_id="session-1")
        start = executor.submit(starts["download"])
        # The start arrived before the answer and waits for it.
        assert condition.parked.wait(timeout=5)
        assert not start.done()
        release.set()
        result = drain.result(timeout=5)
        if outcome == "drained":
            assert result.status == "drained"
            with pytest.raises(GatewayDrainedError):
                start.result(timeout=5)
        else:
            assert result.reasons == ("client-connection",)
            with pytest.raises(_Started):
                start.result(timeout=5)
            stream.close()


def test_a_model_bundle_import_keeps_the_gateway_busy_until_it_ends(
    gateway: SessionGateway, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = _with_clock(gateway)
    entered, release = Event(), Event()

    def import_bundle(*_args: object, **_kwargs: object) -> object:
        entered.set()
        assert release.wait(timeout=5)
        raise OSError("synthetic full disk")

    monkeypatch.setattr("heartwood.gateway._model_transfer.import_model_bundle", import_bundle)
    monkeypatch.setattr("heartwood.gateway._model_transfer._manifest_digest", lambda _m: "digest")
    plan = SimpleNamespace(
        model=SimpleNamespace(model_id="synthetic-model", label="Synthetic model"),
        manifest=SimpleNamespace(total_size_bytes=1),
        bundle_path=tmp_path / "model.zip",
    )
    manager = gateway.model_transfer_manager
    manager.start_import(plan=cast(Any, plan), approved=True)
    try:
        assert entered.wait(timeout=5)
        clock.advance(_HOUR)
        importing = gateway.activity()
        drain = gateway.drain(_drain(), reopen_after=60)
    finally:
        release.set()
        manager.close(timeout=5)
    assert importing.model_transfers == 1
    assert importing.idle_seconds == 0
    assert drain.reasons == ("model-transfer",)

    clock.advance(30)

    assert gateway.activity().idle_seconds == 30
    assert manager.statuses()[0].status == "error"


def test_a_local_model_import_keeps_the_gateway_busy_without_blocking_a_drain(
    gateway: SessionGateway, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    starts = _transfer_starts(gateway, monkeypatch, tmp_path)
    clock = _with_clock(gateway)
    entered, release = Event(), Event()

    def copy(*_args: object, **_kwargs: object) -> object:
        entered.set()
        assert release.wait(timeout=5)
        raise _Started

    monkeypatch.setattr("heartwood.gateway._local_model_lifecycle.import_local_model", copy)
    # A session exists, so the activity check reads a journal under the state lock.
    gateway.handle(_command(CommandKind.CHAT, prompt=_PROMPT))
    with ThreadPoolExecutor(max_workers=2) as executor:
        importing = executor.submit(starts["local import"])
        try:
            assert entered.wait(timeout=5)
            clock.advance(_HOUR)
            # The copy holds no gateway lock, so the report and the drain answer at once.
            report = executor.submit(gateway.activity).result(timeout=2)
            drain = gateway.drain(_drain(review=0), reopen_after=60)
        finally:
            release.set()
        with pytest.raises(_Started):
            importing.result(timeout=5)
    assert report.model_transfers == 1
    assert report.idle_seconds == 0
    assert drain.reasons == ("model-transfer",)

    clock.advance(30)

    assert gateway.activity().model_transfers == 0
    # The import's end starts the idle time.
    assert gateway.drain(_drain(idle=60, review=0), reopen_after=60).reasons == ("recent-activity",)


def _blocking_outside(sent: Event, release: Event) -> Callable[..., ExternalActionObservation]:
    def submit(
        proposal: ExternalActionProposal,
        decision: ExternalActionDecision,
        inputs: tuple[bytes, ...],
        *,
        before_send: Callable[[], None],
    ) -> ExternalActionObservation:
        del proposal, decision, inputs
        before_send()
        sent.set()
        assert release.wait(timeout=5)
        raise ConnectionError("synthetic lost answer")

    return submit


def test_submitting_and_unknown_outside_operations_keep_the_gateway_busy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent, release = Event(), Event()
    with outside_review(tmp_path) as review:
        monkeypatch.setattr(
            OutsideService, "submit", staticmethod(_blocking_outside(sent, release))
        )
        with ThreadPoolExecutor(max_workers=1) as executor:
            approval = executor.submit(review.gateway.handle, review.decision())
            try:
                assert sent.wait(timeout=5)
                assert review.phase() == "submitting"
                # Another gateway of the project sees the journal without the command.
                reader = SessionGateway(
                    project=review.gateway.project, env={}, backend_id="deterministic"
                )
                try:
                    submitting = reader.activity()
                    submitting_drain = reader.drain(_drain(review=0), reopen_after=60)
                    submitting_update = reader.drain(_UPDATE, reopen_after=60)
                finally:
                    reader.stop()
            finally:
                release.set()
            approval.result(timeout=5)
        assert review.phase() == "unknown"
        unknown = review.gateway.activity()
        unknown_drain = review.gateway.drain(_drain(review=0), reopen_after=60)
        unknown_update = review.gateway.drain(_UPDATE, reopen_after=60)

    assert submitting.outside_operations.submitting == 1
    assert submitting.idle_seconds == 0
    assert submitting_drain.reasons == ("outside-operation",)
    assert unknown.outside_operations.unknown == 1
    assert unknown.idle_seconds == 0
    assert unknown_drain.reasons == ("outside-operation",)
    # A stop would end a submission in progress; an unknown outcome stays in the journal.
    assert submitting_update.reasons == ("outside-operation",)
    assert unknown_update.status == "drained"


def test_the_report_holds_no_session_or_project_content(tmp_path: Path) -> None:
    gateway = _running_gateway(tmp_path)
    try:
        gateway.handle(_command(CommandKind.CHAT, prompt=_PROMPT))
        report = gateway.activity().model_dump(mode="json")
        drain = gateway.drain(_drain(), reopen_after=60).model_dump(mode="json")
    finally:
        gateway.stop()
    content = json.dumps([report, drain])
    for fragment in ("session-1", "cohort-alpha", "sk-synthetic", str(tmp_path), "Summarize"):
        assert fragment not in content
    assert set(report) == set(GatewayActivity.model_fields)


def test_the_gateway_produces_the_contract_examples(gateway: SessionGateway) -> None:
    examples = Path(__file__).parents[3] / "fixtures/synthetic/platform-contract"
    idle = json.loads((examples / "gateway-activity.idle.json").read_text())
    drained = json.loads((examples / "gateway-drain.drained.json").read_text())
    request = GatewayDrainRequest.model_validate_json(
        (examples / "gateway-drain-request.json").read_text()
    )
    clock = _with_clock(gateway)
    clock.now = datetime.fromisoformat(idle["last_command_at"]).timestamp()
    operations = gateway._operations
    operations.started_at = operations.last_command_at = operations.last_command_end = clock.now
    clock.now = datetime.fromisoformat(idle["observed_at"]).timestamp()

    assert gateway.activity().model_dump(mode="json") == idle
    assert gateway.drain(request, reopen_after=120).model_dump(mode="json") == drained


def test_shutdown_during_a_drain_check_answers_closed(
    gateway: SessionGateway, monkeypatch: pytest.MonkeyPatch
) -> None:
    checking, release = Event(), Event()
    check = gateway._activity_state

    def blocked_check() -> ActivityState:
        checking.set()
        assert release.wait(timeout=5)
        return check()

    monkeypatch.setattr(gateway, "_activity_state", blocked_check)
    with ThreadPoolExecutor(max_workers=1) as executor:
        drain = executor.submit(gateway.drain, _drain(), reopen_after=60)
        assert checking.wait(timeout=5)
        gateway._operations.close_admission()
        release.set()
        with pytest.raises(GatewayClosedError):
            drain.result(timeout=5)
    assert not gateway._operations.drained


@pytest.mark.parametrize("closing", ["releasing", "reconciling"])
def test_a_session_whose_worker_still_closes_counts_as_running(
    tmp_path: Path, closing: str
) -> None:
    gateway = _running_gateway(tmp_path)
    try:
        gateway.handle(_command(CommandKind.CHAT, prompt="Plan"))
        with gateway._state_lock:
            service = gateway._services.pop("session-1")
            if closing == "releasing":
                gateway._releasing["session-1"] = (service, None)
            else:
                gateway._reconciling.add("session-1")
        try:
            report = gateway.activity()
        finally:
            with gateway._state_lock:
                gateway._releasing.pop("session-1", None)
                gateway._reconciling.discard("session-1")
                gateway._services["session-1"] = service
        assert report.running_turns == 1
        assert report.idle_seconds == 0
    finally:
        gateway.stop()
