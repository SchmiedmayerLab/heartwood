# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""Control presses in agent views: review, dispatch, restart, release and interfaces."""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Never

import pytest
from pydantic import AnyHttpUrl

from heartwood.cli._interactive import InteractiveSession, format_projection_lines
from heartwood.core_adapter import (
    BackendEvent,
    BackendEventSink,
    BackendToolCallEvent,
    BackendToolExecutionEvent,
    DeterministicAgentBackend,
    ProposedToolCall,
    SessionService,
    TokenDeltaSink,
    ToolExecution,
)
from heartwood.core_adapter._audit_projection import project_audit_payload
from heartwood.core_adapter.agent_views import PRESENT_VIEW_TOOL, current_views
from heartwood.core_adapter.external_actions import (
    ExternalActionError,
    ExternalActionProposal,
    ExternalActionRecord,
    external_action_records,
)
from heartwood.core_adapter.external_results import ExternalResultRecord, external_result_records
from heartwood.core_adapter.worker_attempts import (
    WorkerControlPlane,
    WorkerRevocationEvidence,
    WorkerRuntimeBinding,
)
from heartwood.gateway import ProjectContext, SessionGateway
from heartwood.gateway._action_presentation import outside_review_lines
from heartwood.gateway._mcp_policy import McpDestination, McpOperationProfile
from heartwood.gateway._mcp_servers import McpOutsideAdapter, advance_outside_calls
from heartwood.gateway._model_settings import ModelProfile, ModelSettings
from heartwood.gateway._session_projection import project_session
from heartwood.gateway.platform_fakes import (
    BUDGETS_AUDIENCE,
    FakeRequestService,
    FakeTokenIssuer,
    serve,
)
from heartwood.gateway.worker_sessions import WorkerSessionPlan, WorkerSessionRequest
from heartwood.notebook import NotebookSession, render_views
from heartwood.notebook._view_model import build_view_model
from heartwood.schemas import (
    McpServerAddRequest,
    McpServerEnabledRequest,
    McpServerTestRequest,
    McpServerToolsRequest,
    McpToolChoice,
    PolicyProfile,
)
from heartwood.session import CommandKind, EventKind, JsonValue, SessionCommand, SessionEvent

_FORM = Path(__file__).parents[3] / "fixtures/synthetic/views/accepted/agent-request-form.json"
_CONTROL_PLANE = WorkerControlPlane(
    control_plane_sha256="1" * 64, container_runtime_sha256="2" * 64
)
_HOURS = "/request/hours"


def _form(surface_id: str = "allocation-request", heading: str = "Request more GPU hours") -> Any:  # noqa: ANN401
    message = json.loads(_FORM.read_text("utf-8"))["message"]
    message["createSurface"]["surfaceId"] = surface_id
    message["createSurface"]["components"][1]["text"] = heading
    return message


class _Workers:
    """A worker platform that is never launched; sessions here run the synthetic worker."""

    def prepare(self, request: WorkerSessionRequest) -> WorkerSessionPlan:
        del request

        def unused(*_args: object) -> Never:
            raise RuntimeError("the synthetic worker is not launched")

        return WorkerSessionPlan(
            "sha256:" + "a" * 64, "b" * 64, "c" * 64, unused, unused, unused, _CONTROL_PLANE
        )


class _Agent(DeterministicAgentBackend):
    """Stands in for the worker: presents views and records what reaches its model."""

    def __init__(self) -> None:
        super().__init__()
        self.received: list[str] = []

    def bind_runtime(self, *, event_sink: BackendEventSink, token_sink: TokenDeltaSink) -> None:
        super().bind_runtime(event_sink=event_sink, token_sink=token_sink)
        self.emit = event_sink

    def present(self, view: Any) -> None:  # noqa: ANN401
        identity = uuid.uuid4().hex
        call = ProposedToolCall(
            tool_call_id=f"call-{identity}",
            tool_name=PRESENT_VIEW_TOOL,
            risk="low",
            summary="Show a request form",
            arguments={"view": view},
        )
        self.emit(
            (
                BackendToolCallEvent(tool_call=call, source_event_id=f"event-{identity}"),
                BackendToolExecutionEvent(
                    tool_execution=ToolExecution(
                        tool_call_id=call.tool_call_id,
                        action_id=None,
                        tool_name=PRESENT_VIEW_TOOL,
                        exit_code=0,
                        summary="View presented",
                    )
                ),
            )
        )

    def submit_context(self, *, session_id: str, content: str) -> tuple[BackendEvent, ...]:  # noqa: ARG002
        self.received.append(content)
        return ()


@dataclass
class _Platform:
    root: Path
    gateway: SessionGateway
    requests: FakeRequestService
    agent: _Agent
    session: SessionService
    adapter: McpOutsideAdapter
    project_id: str

    def present(self, view: Any = None) -> str:  # noqa: ANN401
        self.agent.present(_form() if view is None else view)
        return current_views(self.session.replay_events())[-1].event_id

    def press(
        self,
        view_event_id: str,
        values: dict[str, JsonValue] | None = None,
        *,
        control: str = "submit",
    ) -> tuple[ExternalActionRecord | None, str | None]:
        """Press a control; return the review it opened, or the reason it was refused."""
        before = set(external_action_records(self.session.replay_events()))
        events = self.session.handle(
            SessionCommand(
                command_id=str(uuid.uuid4()),
                session_id=self.session.store.session_id,
                kind=CommandKind.CONTROL_PRESS,
                actor_id="researcher",
                created_at=datetime.now(UTC).isoformat(),
                payload={
                    "view_event_id": view_event_id,
                    "control_id": control,
                    "values": {} if values is None else values,
                },
            )
        ).events
        created = [
            record
            for key, record in external_action_records(self.session.replay_events()).items()
            if key not in before
        ]
        assert len(created) <= 1
        refusal = next(
            (
                str(event.payload["reason"])
                for event in events
                if event.kind == EventKind.ERROR_RECORDED
            ),
            None,
        )
        return (created[0] if created else None), refusal

    def decide(
        self,
        record: ExternalActionRecord | ExternalResultRecord,
        kind: CommandKind = CommandKind.APPROVE,
    ) -> None:
        self.session.handle(
            SessionCommand(
                command_id=str(uuid.uuid4()),
                session_id=self.session.store.session_id,
                kind=kind,
                actor_id="researcher",
                created_at=datetime.now(UTC).isoformat(),
                payload={"target_type": "action-set", "target_id": record.proposal.group_id},
            )
        )

    def advance(self) -> None:
        self.adapter.last_reconciled = 0.0
        advance_outside_calls(self.session, self.adapter, clock=lambda: 1e12)

    def record(self, record: ExternalActionRecord) -> ExternalActionRecord:
        return external_action_records(self.session.replay_events())[record.proposal.operation_id]


def _bind_worker(session: SessionService) -> None:
    intent = session.prepare_worker_attempt(
        image_digest="sha256:" + "b" * 64,
        sandbox_policy_sha256="c" * 64,
        input_manifest_sha256="d" * 64,
        control_plane=_CONTROL_PLANE,
    )
    session.bind_worker_runtime(
        attempt_id=intent.attempt_id,
        runtime=WorkerRuntimeBinding(
            sandbox_id="synthetic-worker",
            endpoint=AnyHttpUrl("http://worker.test"),
            image_digest=intent.image_digest,
            sandbox_policy_sha256=intent.sandbox_policy_sha256,
        ),
    )


@contextmanager
def request_platform(
    tmp_path: Path, *, enabled: bool = True, sessions: Path | None = None
) -> Iterator[_Platform]:
    """Connect the request service as a research service; the researcher may not enable it."""
    issuer = FakeTokenIssuer()
    requests = FakeRequestService(issuer)
    with serve(requests.app) as origin:
        destination = McpDestination(
            service_id=requests.service_id,
            origin=origin,
            tools=("submit_request", "withdraw_request"),
            observation_tool="get_request",
            operations=McpOperationProfile(
                capabilities_tool="describe_requests",
                proposal_tool="propose_request",
                cancel_tool="withdraw_request",
                request_tool="submit_request",
            ),
            call_timeout_seconds=2,
        )
        root = tmp_path / "project"
        root.mkdir()
        identity = uuid.uuid4()
        gateway = SessionGateway(
            project=ProjectContext(
                root, protected_state=tmp_path / "protected" / str(identity), project_id=identity
            ),
            worker_plan_factory=_Workers().prepare,
            mcp_destinations=(destination,),
            env={},
        )
        profile = ModelProfile(
            profile_id="synthetic",
            model="openai/synthetic",
            base_url="http://127.0.0.1:9999/v1",
            policy_endpoint="http://127.0.0.1:9999/v1/chat/completions",
            credential_kind="none",
        )
        gateway.config_store.save(
            replace(
                gateway.config_store.load(),
                model_settings=ModelSettings(
                    active_profile=profile.profile_id, profiles=(profile,)
                ),
                policy=PolicyProfile(
                    policy_id="synthetic",
                    platform_id="generic",
                    allowed_model_endpoints=(profile.policy_endpoint,),
                ),
            )
        )
        gateway.add_mcp_server(
            McpServerAddRequest(
                server_id="requests",
                label="Synthetic requests",
                url=f"{origin}/mcp",
                token=issuer.exchange(audience=BUDGETS_AUDIENCE, project_id=str(identity)),
            )
        )
        if enabled:
            tested = gateway.test_mcp_server("requests", McpServerTestRequest())
            digests = {tool["name"]: tool["sha256"] for tool in tested["tools"]}
            gateway.select_mcp_tools(
                "requests",
                McpServerToolsRequest(
                    tools=[
                        McpToolChoice(name=name, sha256=digests[name])
                        for name in ("submit_request", "withdraw_request")
                    ]
                ),
            )
            gateway.set_mcp_server_enabled("requests", McpServerEnabledRequest(enabled=True))
        adapter = McpOutsideAdapter(gateway.mcp_servers, gateway.mcp_servers.bound_tools())
        agent = _Agent()
        session = SessionService.local_default(
            tmp_path / "sessions" if sessions is None else sessions,
            backend=agent,
            worker_project_id=identity,
            external_actions=adapter,
        )
        try:
            _bind_worker(session)
            yield _Platform(tmp_path, gateway, requests, agent, session, adapter, str(identity))
        finally:
            session.close()
            gateway.stop()


def test_a_press_opens_one_review_and_nothing_is_sent_before_approval(tmp_path: Path) -> None:
    with request_platform(tmp_path) as platform:
        view = platform.present()
        record, refusal = platform.press(view, {_HOURS: "20"})
        assert refusal is None
        assert record is not None
        assert record.phase == "proposed"
        press = record.proposal.press
        assert press is not None
        assert press.actor_id == "researcher"
        assert press.origin.kind == "agent"
        assert record.proposal.source_event_id == view
        change = {
            "kind": "allocation.increase",
            "hours": 20,
            "partitions": ["gpu"],
            "notify": False,
            "unit": "gpu-hours",
        }
        assert json.loads(record.proposal.request.request_json) == {"change": change}
        assert record.proposal.request.operation is not None
        platform_proposal = record.proposal.request.operation.proposal
        assert platform_proposal is not None
        assert platform_proposal.platform_change is not None
        # Only the read-only proposal tool was called.
        assert platform.requests.proposals == [{"change": change}]
        assert platform.requests.submissions == []
        platform.advance()
        assert len(external_action_records(platform.session.replay_events())) == 1
        assert platform.requests.submissions == []

        projection = project_session(
            platform.session.replay_events(), session_id=platform.session.store.session_id
        )
        action = next(
            item for item in projection.actions if item.action_id == record.proposal.action_id
        )
        assert action.state == "awaiting-review"
        assert action.details.kind == "outside-operation"
        assert action.details.press is not None
        assert action.details.press.view_event_id == view
        lines = outside_review_lines(action)
        assert lines[0].startswith("Requested by researcher with control submit")

        platform.decide(record)
        observed = platform.record(record)
        assert observed.observation is not None
        assert observed.observation.operation.status == "queued"
        assert [item["change"] for item in platform.requests.submissions] == [change]


def test_the_agent_receives_input_values_and_result_only_through_a_release(
    tmp_path: Path,
) -> None:
    with request_platform(tmp_path) as platform:
        record, _ = platform.press(platform.present(), {_HOURS: "37"})
        assert record is not None
        platform.decide(record)
        platform.requests.decide(
            platform.project_id, str(record.proposal.operation_id), "completed"
        )
        platform.advance()
        assert platform.record(record).terminal
        (release,) = external_result_records(platform.session.replay_events()).values()
        assert release.phase == "proposed"
        assert platform.agent.received == []
        assert release.proposal.press_json is not None
        projection = project_session(
            platform.session.replay_events(), session_id=platform.session.store.session_id
        )
        action = next(
            item for item in projection.actions if item.action_id == release.proposal.action_id
        )
        assert action.details.kind == "outside-result"
        assert action.details.press is not None

        assert any(
            line.startswith("Control press sent with it, with your input values:")
            for line in outside_review_lines(action)
        )

        platform.decide(release)
        (message,) = platform.agent.received
        content = json.loads(message)
        assert content["press"]["control_id"] == "submit"
        assert content["press"]["arguments"]["hours"] == 37
        assert content["content"]["status"] == "completed"


def test_a_denied_release_never_reaches_the_agent(tmp_path: Path) -> None:
    with request_platform(tmp_path) as platform:
        record, _ = platform.press(platform.present(), {_HOURS: "5"})
        assert record is not None
        platform.decide(record)
        platform.requests.decide(platform.project_id, str(record.proposal.operation_id), "denied")
        platform.advance()
        (release,) = external_result_records(platform.session.replay_events()).values()
        platform.decide(release, CommandKind.DENY)
        platform.advance()
        assert platform.agent.received == []
        assert len(external_result_records(platform.session.replay_events())) == 1


def test_a_press_is_refused_until_the_researcher_enables_the_request_service(
    tmp_path: Path,
) -> None:
    with request_platform(tmp_path, enabled=False) as platform:
        record, refusal = platform.press(platform.present(), {_HOURS: "20"})
        assert record is None
        assert refusal is not None
        assert "not enabled a platform request service" in refusal
        assert platform.requests.proposals == []


def test_a_press_with_an_invalid_payload_is_refused_before_the_platform_call(
    tmp_path: Path,
) -> None:
    with request_platform(tmp_path) as platform:
        view = platform.present()
        result = platform.session.handle(
            SessionCommand(
                command_id=str(uuid.uuid4()),
                session_id=platform.session.store.session_id,
                kind=CommandKind.CONTROL_PRESS,
                actor_id="researcher",
                created_at=datetime.now(UTC).isoformat(),
                payload={"view_event_id": view, "control_id": "submit", "values": []},
            )
        )
        (refusal,) = [event for event in result.events if event.kind == EventKind.ERROR_RECORDED]
        assert (
            refusal.payload["reason"]
            == "a control press names a view event, a control and input values"
        )
        assert refusal.payload["affects_lifecycle"] is False
        assert external_action_records(platform.session.replay_events()) == {}
        assert platform.requests.proposals == []


@pytest.mark.parametrize(
    ("failure", "reason"),
    [
        ("malformed", "the platform request service returned a request the gateway cannot review"),
        ("internal", "the control press was refused"),
        ("undescribed", "the platform request destination refused the request"),
    ],
)
def test_a_failed_platform_preparation_opens_no_review(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str, reason: str
) -> None:
    with request_platform(tmp_path) as platform:
        prepare = platform.adapter.prepare_platform_request

        def broken_prepare(operation: str, arguments: dict[str, JsonValue]) -> object:
            if failure == "malformed":
                return {}
            if failure == "internal":
                raise ValueError("synthetic internal service detail")
            return prepare(operation, arguments).model_copy(update={"operation": None})

        monkeypatch.setattr(platform.adapter, "prepare_platform_request", broken_prepare)
        record, refusal = platform.press(platform.present(), {_HOURS: "20"})
        assert record is None
        assert refusal == reason
        assert external_action_records(platform.session.replay_events()) == {}
        assert platform.requests.submissions == []


def test_a_press_on_a_replaced_view_is_refused(tmp_path: Path) -> None:
    with request_platform(tmp_path) as platform:
        first = platform.present()
        second = platform.present(_form(heading="Request more GPU hours now"))
        assert first != second
        record, refusal = platform.press(first, {_HOURS: "20"})
        assert record is None
        assert refusal is not None
        assert "not a current view" in refusal
        assert platform.requests.proposals == []
        # A view of another surface does not replace it.
        platform.present(_form("other-request"))
        record, refusal = platform.press(second, {_HOURS: "20"})
        assert refusal is None
        assert record is not None


def test_replacing_the_view_refuses_dispatch_of_an_open_review(tmp_path: Path) -> None:
    with request_platform(tmp_path) as platform:
        record, _ = platform.press(platform.present(), {_HOURS: "20"})
        assert record is not None
        platform.present(_form(heading="Updated numbers"))
        platform.decide(record)
        assert platform.record(record).phase == "expired"
        assert platform.requests.submissions == []


def test_a_press_review_closes_once_its_view_is_replaced_or_it_expires(tmp_path: Path) -> None:
    with request_platform(tmp_path) as platform:
        replaced, _ = platform.press(platform.present(), {_HOURS: "20"})
        other, _ = platform.press(platform.present(_form("other")), {_HOURS: "4"})
        assert replaced is not None
        assert other is not None
        platform.decide(other)
        platform.present(_form(heading="Updated numbers"))
        platform.advance()
        assert platform.record(replaced).phase == "expired"
        # The gateway closed the review on its own; the researcher's approval stays accepted.
        projection = project_session(
            platform.session.replay_events(), session_id=platform.session.store.session_id
        )
        assert projection.last_command_outcome is not None
        assert projection.last_command_outcome.status == "accepted"
        closed = projection.conversation[-1]
        assert closed.content == "A control press review closed"
        assert closed.detail is not None
        assert "no longer current" in closed.detail

        current, _ = platform.press(
            current_views(platform.session.replay_events())[-1].event_id, {_HOURS: "3"}
        )
        assert current is not None
        platform.advance()
        assert platform.record(current).phase == "proposed"
        later = (current.proposal.expires_at + timedelta(seconds=1)).isoformat()
        platform.session.clock = lambda: later
        platform.advance()
        assert platform.record(current).phase == "expired"
        assert len(platform.requests.submissions) == 1


def test_an_approval_expires_while_policy_is_checked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with request_platform(tmp_path) as platform:
        record, _ = platform.press(platform.present(), {_HOURS: "20"})
        assert record is not None
        platform.session.clock = lambda: record.proposal.created_at.isoformat()
        check_policy = platform.adapter.check_policy
        expired_at = record.proposal.expires_at.isoformat()

        def check_then_expire(
            proposal: ExternalActionProposal, actor_id: str, now: datetime
        ) -> None:
            check_policy(proposal, actor_id, now)
            platform.session.clock = lambda: expired_at

        monkeypatch.setattr(platform.adapter, "check_policy", check_then_expire)
        before = len(platform.session.replay_events())
        platform.decide(record)
        assert platform.record(record).phase == "expired"
        assert any(
            event.kind == EventKind.ERROR_RECORDED
            and event.payload.get("reason") == "the review of this control press expired"
            for event in platform.session.replay_events()[before:]
        )
        assert platform.requests.submissions == []


def test_a_request_the_platform_does_not_describe_opens_no_review(tmp_path: Path) -> None:
    with request_platform(tmp_path) as platform:
        view = _form()
        view["createSurface"]["components"][-1]["request"]["operation"] = "quota.erase"
        record, refusal = platform.press(platform.present(view), {_HOURS: "20"})
        assert record is None
        assert refusal is not None
        assert "did not describe" in refusal
        assert len(platform.requests.proposals) == 1
        assert platform.requests.submissions == []


@pytest.mark.parametrize(
    ("values", "control", "reason"),
    [
        ({_HOURS: "twenty"}, "submit", "takes a decimal number"),
        ({_HOURS: "1" * 257}, "submit", "at most 256 characters"),
        ({_HOURS: 20}, "submit", "has no text"),
        ({"/request/partitions": ["tape"], _HOURS: "2"}, "submit", "options of its choice"),
        ({"/request/other": "x", _HOURS: "2"}, "submit", "binds no input"),
        ({}, "submit", "takes a decimal number"),
        ({_HOURS: "2"}, "missing", "no such control"),
    ],
)
def test_values_a_control_cannot_take_are_refused_before_any_call(
    tmp_path: Path, values: dict[str, JsonValue], control: str, reason: str
) -> None:
    with request_platform(tmp_path) as platform:
        record, refusal = platform.press(platform.present(), values, control=control)
        assert record is None
        assert refusal is not None
        assert reason in refusal
        assert platform.requests.proposals == []


@contextmanager
def _restarted(platform: _Platform, *, worker: bool = True) -> Iterator[_Platform]:
    """Reopen the session's journal as a restarted gateway does, with a new worker attempt."""
    platform.session.close()
    manager = platform.gateway.mcp_servers
    adapter = McpOutsideAdapter(manager, manager.bound_tools())
    agent = _Agent()
    session = SessionService.local_default(
        platform.root / "sessions",
        backend=agent,
        worker_project_id=uuid.UUID(platform.project_id),
        external_actions=adapter,
    )
    try:
        if worker:
            _bind_worker(session)
        yield replace(platform, agent=agent, session=session, adapter=adapter)
    finally:
        session.close()


def test_a_press_stopped_while_submitting_is_reconciled_after_a_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with request_platform(tmp_path) as platform:
        record, _ = platform.press(platform.present(), {_HOURS: "20"})
        assert record is not None
        submit = platform.adapter.submit

        def submit_then_stop(*args: Any, **kwargs: Any) -> Never:  # noqa: ANN401
            submit(*args, **kwargs)
            # The gateway process ends after the platform recorded the request.
            raise KeyboardInterrupt

        monkeypatch.setattr(platform.adapter, "submit", submit_then_stop)
        with pytest.raises(KeyboardInterrupt):
            platform.decide(record)
        assert platform.record(record).phase == "submitting"
        with _restarted(platform, worker=False) as restarted:
            restarted.session.reconcile_external_actions()
            settled = restarted.record(record)
            assert settled.observation is not None
            assert settled.observation.operation.status == "queued"
            assert len(platform.requests.submissions) == 1
            assert restarted.session.store.unresolved_command_ids() == ()


def test_a_press_review_open_across_a_restart_closes_with_its_reason(tmp_path: Path) -> None:
    with request_platform(tmp_path) as platform:
        view = platform.present()
        first, _ = platform.press(view, {_HOURS: "20"})
        second, _ = platform.press(view, {_HOURS: "21"})
        assert first is not None
        assert second is not None
        # The restarted gateway has no worker for the session: an attempt never returns.
        with _restarted(platform, worker=False) as restarted:
            before = len(restarted.session.replay_events())
            restarted.decide(first)
            events = restarted.session.replay_events()[before:]
            reasons = [
                event.payload.get("reason")
                for event in events
                if event.kind == EventKind.ERROR_RECORDED and event.payload.get("outside_review")
            ]
            assert (
                reasons
                == ["the session's worker changed since the press; press the control again"] * 2
            )
            assert restarted.record(first).phase == "expired"
            assert restarted.record(second).phase == "expired"
            assert platform.requests.submissions == []
            # With no open review left, a replacement worker may start, and a new press
            # opens a new review.
            restarted.session.revoke_worker(
                lambda current: WorkerRevocationEvidence(
                    attempt_id=current.intent.attempt_id,
                    sandbox_id="synthetic-worker",
                    observer_id="synthetic-control-plane",
                    evidence_sha256="d" * 64,
                    outcome="revoked",
                )
            )
            _bind_worker(restarted.session)
            again, refusal = restarted.press(view, {_HOURS: "20"})
            assert refusal is None
            assert again is not None


def test_an_approval_stopped_before_sending_is_only_withdrawn_after_a_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with request_platform(tmp_path) as platform:
        record, _ = platform.press(platform.present(), {_HOURS: "20"})
        assert record is not None

        def stop(*_args: object, **_kwargs: object) -> Never:
            # The gateway process ends after the approval was recorded, before sending.
            raise KeyboardInterrupt

        monkeypatch.setattr(platform.adapter, "submit", stop)
        with pytest.raises(KeyboardInterrupt):
            platform.decide(record)
        assert platform.record(record).phase == "authorized"
        with _restarted(platform, worker=False) as restarted:
            restarted.advance()
            assert restarted.record(record).phase == "authorized"
            restarted.decide(record, CommandKind.DENY)
            assert restarted.record(record).phase == "withdrawn"
            assert platform.requests.submissions == []


def test_an_interrupted_press_does_not_block_the_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with request_platform(tmp_path) as platform:
        view = platform.present()

        def stop(*_args: object) -> Never:
            raise KeyboardInterrupt

        monkeypatch.setattr(platform.adapter, "prepare_platform_request", stop)
        with pytest.raises(KeyboardInterrupt):
            platform.press(view, {_HOURS: "20"})
        monkeypatch.undo()
        record, refusal = platform.press(view, {_HOURS: "20"})
        assert refusal is None
        assert record is not None


def test_the_audit_record_keeps_the_press_without_its_values(tmp_path: Path) -> None:
    with request_platform(tmp_path) as platform:
        record, _ = platform.press(platform.present(), {_HOURS: "4242"})
        assert record is not None
        event = next(
            item
            for item in platform.session.replay_events()
            if item.kind == EventKind.EXTERNAL_ACTION_RECORDED
        )
        audit = project_audit_payload(event.kind, event.payload)
        assert audit["control_press"] == {
            "view_event_id": record.proposal.source_event_id,
            "origin": "agent",
            "actor_id": "researcher",
        }
        assert "4242" not in json.dumps(audit)


@contextmanager
def _interfaces(tmp_path: Path) -> Iterator[tuple[_Platform, SessionGateway]]:
    """A gateway whose session is the platform's, as every interface reaches it."""
    root = tmp_path / "front"
    root.mkdir()
    sessions: list[SessionService] = []
    front = SessionGateway(
        project=ProjectContext(root),
        service_factory=lambda _root, _session_id: sessions[0],
        env={},
    )
    try:
        front.project.initialize()
        with request_platform(tmp_path, sessions=front.sessions_root) as platform:
            sessions.append(platform.session)
            yield platform, front
    finally:
        front.stop()


def test_a_terminal_press_opens_the_review(tmp_path: Path) -> None:
    with _interfaces(tmp_path) as (platform, front):
        platform.present()
        terminal = InteractiveSession(front, session_id=platform.session.store.session_id)
        lines = format_projection_lines(terminal.shown(terminal.replay()))
        assert "View 1" in lines
        assert any("Additional hours [hours]: (For example 20)" in line for line in lines)
        assert any("1) Review request" in line for line in lines)

        bad_input = terminal.submit("/press 1 1 unknown=20")
        assert bad_input.error
        assert bad_input.message == "The view has no input unknown"
        assert platform.requests.proposals == []

        refused = terminal.submit("/press 1 1 hours=lots")
        assert refused.error
        assert refused.message is not None
        assert "takes a decimal number" in refused.message

        result = terminal.submit("/press 1 1 hours=12 partition=gpu,large-memory notify=yes")
        assert not result.error, result.message
        (record,) = external_action_records(platform.session.replay_events()).values()
        assert record.proposal.press is not None
        assert record.proposal.press.actor_id == "human"
        assert record.proposal.press.origin.kind == "agent"
        assert json.loads(record.proposal.request.request_json)["change"] == {
            "kind": "allocation.increase",
            "hours": 12,
            "partitions": ["gpu", "large-memory"],
            "notify": True,
            "unit": "gpu-hours",
        }
        assert platform.requests.submissions == []
        approved = terminal.submit("/allow")
        assert not approved.error, approved.message
        assert len(platform.requests.submissions) == 1


def test_a_terminal_press_names_the_view_it_showed(tmp_path: Path) -> None:
    with _interfaces(tmp_path) as (platform, front):
        platform.present(_form("first"))
        platform.present(_form("second"))
        terminal = InteractiveSession(front, session_id=platform.session.store.session_id)
        refused = terminal.submit("/press 1 1 hours=4")
        assert refused.error
        shown_projection = terminal.shown(terminal.replay())
        second = shown_projection.views[1].event_id
        shown = format_projection_lines(shown_projection)
        assert shown.count("View 1") == 1
        # Another interface or the agent replaces the first view; the numbers shift.
        platform.present(_form("first", heading="Updated numbers"))
        changed = terminal.submit("/press 1 1 hours=4")
        assert changed.error
        assert (
            changed.message == "View 1 changed since it was shown; check the views and press again."
        )
        assert external_action_records(platform.session.replay_events()) == {}
        oversized = terminal.submit("/press " + "9" * 5000 + " 1")
        assert oversized.error
        assert oversized.message is not None
        assert oversized.message.startswith("Use /press VIEW CONTROL")
        result = terminal.submit("/press 2 1 hours=4")
        assert not result.error, result.message
        (record,) = external_action_records(platform.session.replay_events()).values()
        # View 2 is the view this terminal showed as number 2.
        assert record.proposal.source_event_id == second


def test_a_notebook_button_sends_the_same_press(tmp_path: Path) -> None:
    ipywidgets = pytest.importorskip("ipywidgets")
    with _interfaces(tmp_path) as (platform, front):
        platform.present()
        notebook = NotebookSession(
            project=front.project, gateway=front, session_id=platform.session.store.session_id
        )
        rendered = render_views(
            build_view_model(front.session_projection(session_id=notebook.session_id)),
            press=notebook.press,
        )
        widgets = list(_walk(rendered))
        (hours,) = [item for item in widgets if isinstance(item, ipywidgets.Text)]
        (button,) = [item for item in widgets if isinstance(item, ipywidgets.Button)]
        assert not button.disabled
        hours.value = "lots"
        button.click()
        assert not button.disabled
        assert any(
            "takes a decimal number" in item.value
            for item in _walk(rendered)
            if isinstance(item, ipywidgets.HTML)
        )
        assert external_action_records(platform.session.replay_events()) == {}
        assert platform.requests.proposals == []

        hours.value = "8"
        button.click()
        (record,) = external_action_records(platform.session.replay_events()).values()
        assert record.proposal.press is not None
        assert record.proposal.press.arguments["hours"] == 8
        assert platform.requests.submissions == []
        notebook.approve(group_id=record.proposal.group_id)
        assert len(platform.requests.submissions) == 1


def _walk(widget: Any) -> Iterator[Any]:  # noqa: ANN401
    yield widget
    for child in getattr(widget, "children", ()):
        yield from _walk(child)


@pytest.mark.parametrize("request_tool", ["withdraw_request", "get_request", "other"])
def test_the_request_tool_is_a_selectable_submission_tool(request_tool: str) -> None:
    with pytest.raises(ValueError, match="request tool"):
        McpDestination(
            service_id="synthetic-requests",
            origin="https://requests.example.org",
            tools=("submit_request", "withdraw_request"),
            observation_tool="get_request",
            operations=McpOperationProfile(
                capabilities_tool="describe_requests",
                proposal_tool="propose_request",
                cancel_tool="withdraw_request",
                request_tool=request_tool,
            ),
        )


def test_a_press_with_several_request_services_is_refused(tmp_path: Path) -> None:
    with request_platform(tmp_path) as platform:
        manager = platform.gateway.mcp_servers
        bound = next(item for item in manager.bound_tools() if item.tool.name == "submit_request")
        other = replace(bound, server=replace(bound.server, server_id="other-requests"))
        adapter = McpOutsideAdapter(manager, (bound, other))
        with pytest.raises(ExternalActionError, match="several platform request services"):
            adapter.prepare_platform_request("allocation.increase", {"hours": 2})
        assert platform.requests.proposals == []


def test_a_press_after_its_service_was_disabled_names_the_service(tmp_path: Path) -> None:
    with request_platform(tmp_path) as platform:
        view = platform.present()
        platform.gateway.set_mcp_server_enabled("requests", McpServerEnabledRequest(enabled=False))
        record, refusal = platform.press(view, {_HOURS: "20"})
        assert record is None
        assert refusal == "the platform request service Synthetic requests is no longer enabled"
        assert platform.requests.proposals == []


@pytest.mark.parametrize("change", ["origin", "digest", "source", "session"])
def test_a_press_record_needs_its_recorded_view(tmp_path: Path, change: str) -> None:
    with request_platform(tmp_path) as platform:
        record, _ = platform.press(platform.present(), {_HOURS: "20"})
        assert record is not None
        events = list(platform.session.replay_events())
    view_event = next(event for event in events if event.kind == EventKind.VIEW_PRESENTED)
    other = next(event for event in events if event.kind == EventKind.COMMAND_RECEIVED)
    changed: list[SessionEvent] = []
    for event in events:
        payload = json.loads(json.dumps(event.payload))
        if event.kind == EventKind.EXTERNAL_ACTION_RECORDED:
            proposal = payload["record"]["proposal"]
            if change == "origin":
                proposal["press"]["origin"] = {"kind": "service", "service_id": "synthetic"}
            elif change == "digest":
                proposal["press"]["view_sha256"] = "0" * 64
            elif change == "source":
                proposal["source_event_id"] = other.event_id
        elif event.event_id == view_event.event_id and change == "session":
            event = event.model_copy(update={"session_id": "another-session"})
        changed.append(event.model_copy(update={"payload": payload}))
    with pytest.raises(ExternalActionError, match="earlier recorded view"):
        external_action_records(changed)
