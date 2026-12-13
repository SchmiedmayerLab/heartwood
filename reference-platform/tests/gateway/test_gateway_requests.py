# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""A Heartwood gateway sends platform requests to the reference platform's control service.

The control service runs in this process on loopback, with its registry, journal and
request tools, and the gateway reaches it as the hosted manifest declares it. A synthetic
worker calls the request tools; the researcher reviews each call in the session, a person
decides the request in the console later, and the gateway observes it until then. The
platform's journal entries are found by the gateway's operation identifier and session.
"""

from __future__ import annotations

import json
import tomllib
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal

import httpx
import pytest
from heartwood_platform.control import requests as requests_module
from heartwood_platform.control.budgets import Ledger
from heartwood_platform.control.hosted import _control_destination
from pydantic import AnyHttpUrl
from starlette.types import ASGIApp, Message, Receive, Scope, Send
from test_control_app import _ALICE, _BOB, Platform, _id
from test_operations import _ADMIN, _OWNER, _platform
from test_requests import _ALLOCATION, _REMOVE, _decide, _pending

from heartwood.core_adapter import SessionService
from heartwood.core_adapter.external_actions import ExternalActionRecord, external_action_records
from heartwood.core_adapter.external_results import external_result_records
from heartwood.core_adapter.worker_attempts import WorkerRuntimeBinding
from heartwood.gateway import McpPlanningClient, ProjectContext, SessionGateway
from heartwood.gateway._mcp_policy import mcp_destinations_from_mapping
from heartwood.gateway._mcp_servers import McpOutsideAdapter
from heartwood.gateway._model_settings import ModelProfile, ModelSettings
from heartwood.gateway._platform_planning import PlatformPlanningBinding
from heartwood.gateway.platform_conformance import McpEndpoint, check_mcp_service
from heartwood.gateway.platform_fakes import MCP_PROTOCOL_VERSION, serve
from heartwood.schemas import (
    McpServerAddRequest,
    McpServerEnabledRequest,
    McpServerTestRequest,
    McpServerToolsRequest,
    McpToolChoice,
    PlatformMcpServiceProfile,
    PolicyProfile,
)
from packages.gateway.tests.platform_operation_fixtures import (
    CONTROL_PLANE,
    ProposalWorker,
    _Workers,
)

_CLUSTER_ORIGIN = "https://heartwood-control.heartwood-platform.svc.cluster.local:8443"
_TOOLS = ("submit_platform_change", "withdraw_platform_change")


class _Losses:
    """Loses the next submission of a request: its reply, or the call before it arrives."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app
        self.next: Literal["reply", "call"] | None = None

    @property
    def consumed(self) -> bool:
        """Return whether the loss that was set has happened."""
        return self.next is None

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or self.next is None:
            await self.app(scope, receive, send)
            return
        messages: list[Message] = []
        body = b""
        while True:
            message = await receive()
            messages.append(message)
            body += message.get("body", b"")
            if not message.get("more_body"):
                break
        loss = self.next if b'"submit_platform_change"' in body and b"tools/call" in body else None
        if loss is not None:
            self.next = None
        if loss == "call":
            await send({"type": "http.response.start", "status": 503, "headers": []})
            await send({"type": "http.response.body", "body": b""})
            return

        async def replay() -> Message:
            return messages.pop(0) if messages else {"type": "http.disconnect"}

        dropped = False

        async def sending(message: Message) -> None:
            nonlocal dropped
            if loss == "reply" and message["type"] == "http.response.start":
                dropped = True
                await send({"type": "http.response.start", "status": 503, "headers": []})
                await send({"type": "http.response.body", "body": b""})
            elif not dropped:
                await send(message)

        await self.app(scope, replay, sending)


@dataclass
class Gateway:
    """Alice's session in demo with its gateway, worker and the control service."""

    control: Platform
    origin: str
    # The control service's MCP endpoint as the gateway's planning service reaches it.
    endpoint: McpEndpoint
    losses: _Losses
    context: str
    gateway: SessionGateway
    session: SessionService
    worker: ProposalWorker
    adapter: McpOutsideAdapter

    def call(self, tool: str, arguments: dict[str, Any]) -> ExternalActionRecord:
        before = set(external_action_records(self.session.replay_events()))
        name = next(item for item in self.adapter.tool_names if f"__{tool}_" in item)
        self.worker.call(name, arguments)
        self.advance()
        (created,) = [
            record
            for key, record in external_action_records(self.session.replay_events()).items()
            if key not in before
        ]
        return created

    def advance(self) -> None:
        from heartwood.gateway._mcp_servers import advance_outside_calls

        self.adapter.last_reconciled = 0.0
        advance_outside_calls(self.session, self.adapter, clock=lambda: 1e12)

    def approve(self, record: ExternalActionRecord) -> None:
        from heartwood.session import CommandKind, SessionCommand

        self.session.handle(
            SessionCommand(
                command_id=str(uuid.uuid4()),
                session_id=self.session.store.session_id,
                kind=CommandKind.APPROVE,
                actor_id="researcher",
                created_at=datetime.now(UTC).isoformat(),
                payload={"target_type": "action-set", "target_id": record.proposal.group_id},
            )
        )
        self.advance()

    def record(self, record: ExternalActionRecord) -> ExternalActionRecord:
        return external_action_records(self.session.replay_events())[record.proposal.operation_id]

    def status(self, record: ExternalActionRecord) -> str:
        observation = self.record(record).observation
        assert observation is not None
        return observation.operation.status

    def request(self, record: ExternalActionRecord) -> int:
        """Return the console's identifier of the request that a submission queued."""
        observation = self.record(record).observation
        assert observation is not None
        return int(observation.operation.backend_operation_ref.removeprefix("request-"))

    def markers(self) -> int:
        """Return how many identifiers the service recorded as never received."""
        with self.control.registry.change() as state:
            row = state.connection.execute(
                "SELECT count(*) FROM platform_request WHERE kind = 'absent'"
            ).fetchone()
        return int(row[0])


def _destination(origin: str) -> Any:  # noqa: ANN401
    """The control destination of the hosted manifest, moved to the loopback origin."""
    (declared,) = tomllib.loads(_control_destination(_CLUSTER_ORIGIN))["mcp_destinations"]
    # The gateway accepts the destination as the control service renders it.
    mcp_destinations_from_mapping([declared])
    moved = {
        key: value
        for key, value in declared.items()
        if key not in {"ca_file", "private_address", "token_exchange"}
    }
    (destination,) = mcp_destinations_from_mapping([{**moved, "origin": origin}])
    return destination


@contextmanager
def _gateway(tmp_path: Path) -> Iterator[Gateway]:
    (tmp_path / "control").mkdir()
    control = _platform(tmp_path / "control")
    control.launch(_ALICE, "demo")
    launch = control.launches.context(_ALICE, "demo")
    token = control.key.token(sub=_ALICE, azp="hw-proj-demo")
    losses = _Losses(control.client.app)
    with serve(losses) as origin:
        root = tmp_path / "project"
        root.mkdir()
        identity = uuid.uuid4()
        profile = PlatformMcpServiceProfile.model_validate_json(
            json.dumps(
                {
                    "service_id": "heartwood-control",
                    "url": f"{origin}/mcp",
                    "credential_ref": "heartwood-control-token",
                    "authority_ref": "reference-platform",
                    "policy_ref": launch.policy_ref,
                    "supported_protocol_versions": [MCP_PROTOCOL_VERSION],
                }
            )
        )
        endpoint = McpEndpoint(profile, token)
        gateway = SessionGateway(
            project=ProjectContext(
                root, protected_state=tmp_path / "protected" / str(identity), project_id=identity
            ),
            worker_plan_factory=_Workers().prepare,
            mcp_destinations=(_destination(origin),),
            platform_planning=PlatformPlanningBinding(
                launch, McpPlanningClient(endpoint, project_id="demo")
            ),
            env={},
        )
        model = ModelProfile(
            profile_id="synthetic",
            model="openai/synthetic",
            base_url="http://127.0.0.1:9999/v1",
            policy_endpoint="http://127.0.0.1:9999/v1/chat/completions",
            credential_kind="none",
        )
        gateway.config_store.save(
            replace(
                gateway.config_store.load(),
                model_settings=ModelSettings(active_profile=model.profile_id, profiles=(model,)),
                policy=PolicyProfile(
                    policy_id="synthetic",
                    platform_id="generic",
                    allowed_model_endpoints=(model.policy_endpoint,),
                ),
            )
        )
        # The researcher's enable step: add, test, select and enable the research service.
        gateway.add_mcp_server(
            McpServerAddRequest(
                server_id="control", label="Platform requests", url=f"{origin}/mcp", token=token
            )
        )
        tested = gateway.test_mcp_server("control", McpServerTestRequest())
        digests = {tool["name"]: tool["sha256"] for tool in tested["tools"]}
        gateway.select_mcp_tools(
            "control",
            McpServerToolsRequest(
                tools=[McpToolChoice(name=name, sha256=digests[name]) for name in _TOOLS]
            ),
        )
        gateway.set_mcp_server_enabled("control", McpServerEnabledRequest(enabled=True))
        adapter = McpOutsideAdapter(
            gateway.mcp_servers,
            gateway.mcp_servers.bound_tools(),
            planning=gateway.platform_planning,
        )
        worker = ProposalWorker()
        session = SessionService.local_default(
            tmp_path / "sessions",
            backend=worker,
            worker_project_id=identity,
            external_actions=adapter,
        )
        try:
            intent = session.prepare_worker_attempt(
                image_digest="sha256:" + "b" * 64,
                sandbox_policy_sha256="c" * 64,
                input_manifest_sha256="d" * 64,
                control_plane=CONTROL_PLANE,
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
            yield Gateway(
                control,
                origin,
                endpoint,
                losses,
                launch.project_context_id,
                gateway,
                session,
                worker,
                adapter,
            )
        finally:
            session.close()
            gateway.stop()


@pytest.fixture
def platform(tmp_path: Path) -> Iterator[Gateway]:
    with _gateway(tmp_path) as gateway:
        yield gateway


def _change() -> dict[str, Any]:
    return {"change": _REMOVE}


def test_the_researcher_enables_the_control_destination_from_the_manifest(
    platform: Gateway,
) -> None:
    tested = platform.gateway.test_mcp_server("control", McpServerTestRequest())
    operations = tested["operations"]
    assert operations is not None
    assert operations["status"] == "available"
    assert {item["tool"]: item["consistent"] for item in operations["operations"]} == {
        "submit_platform_change": True,
        "get_platform_change": True,
        "withdraw_platform_change": True,
        "propose_platform_change": True,
    }
    accepted = {tool["name"]: tool["accepts_operation_binding"] for tool in tested["tools"]}
    assert accepted["submit_platform_change"] is True
    assert accepted["withdraw_platform_change"] is True
    # Only the submission and the withdrawal are selectable.
    allowed = {tool["name"] for tool in tested["tools"] if tool["allowed"]}
    assert allowed == set(_TOOLS)


@pytest.mark.parametrize(("decision", "status"), [("approve", "completed"), ("deny", "denied")])
def test_a_request_waits_until_a_person_decides_it(
    platform: Gateway, decision: str, status: str
) -> None:
    record = platform.call("submit_platform_change", _change())
    review = record.proposal.request.operation
    assert review is not None
    assert review.proposal is not None
    change = review.proposal.platform_change
    assert change is not None
    assert (change.kind, change.deciding_role) == ("member.remove", "owner")

    platform.approve(record)

    assert platform.status(record) == "queued"
    for _ in range(3):
        platform.advance()
    assert platform.status(record) == "queued"
    assert not platform.record(record).terminal
    # The platform's journal entry is found by the gateway's operation and session.
    (waiting,) = [
        entry
        for entry in platform.control.journal.entries()
        if entry["operation_id"] == str(record.proposal.operation_id)
    ]
    assert (waiting["outcome"], waiting["session"], waiting["channel"]) == (
        "waiting",
        platform.context,
        "agent",
    )

    assert _decide(platform.control, _OWNER, platform.request(record), decision).status_code == 200
    platform.advance()

    assert platform.status(record) == status
    assert platform.record(record).terminal
    # The decision reaches the agent only through a result release the researcher reviews.
    releases = external_result_records(platform.session.replay_events())
    assert [item.phase for item in releases.values()] == ["proposed"]
    with platform.control.registry.change() as state:
        assert state.role(_BOB, "demo") == (None if decision == "approve" else "researcher")
    assert platform.markers() == 0


def test_an_agent_allocation_request_reaches_the_administrator_queue_after_review(
    platform: Gateway,
) -> None:
    record = platform.call("submit_platform_change", {"change": _ALLOCATION})
    # Nothing reaches the platform before the researcher approved the call in the session.
    assert _pending(platform.control, _ADMIN) == []

    platform.approve(record)

    assert platform.status(record) == "queued"
    (listed,) = _pending(platform.control, _ADMIN)
    assert listed["request"] == platform.request(record)
    assert (listed["requester"], listed["channel"], listed["session"], listed["operation_id"]) == (
        _id(_ALICE),
        "agent",
        platform.context,
        str(record.proposal.operation_id),
    )
    assert listed["change"] == _ALLOCATION
    assert listed["decisions"] == ["approve", "deny"]


def test_a_waiting_request_is_withdrawn_through_the_cancellation(platform: Gateway) -> None:
    record = platform.call("submit_platform_change", _change())
    platform.approve(record)
    withdrawal = platform.call(
        "withdraw_platform_change", {"target_operation_id": str(record.proposal.operation_id)}
    )
    assert withdrawal.proposal.request.target_operation_id == record.proposal.operation_id

    platform.approve(withdrawal)

    assert platform.status(withdrawal) == "completed"
    observed = platform.record(withdrawal).observation
    assert observed is not None
    assert observed.operation.limitations == (
        f"The request {record.proposal.operation_id} is withdrawn.",
    )
    assert platform.status(record) == "cancelled"
    assert platform.markers() == 0


def test_a_withdrawal_after_the_decision_says_nothing_was_withdrawn(platform: Gateway) -> None:
    record = platform.call("submit_platform_change", _change())
    platform.approve(record)
    _decide(platform.control, _OWNER, platform.request(record), "approve")
    platform.advance()
    withdrawal = platform.call(
        "withdraw_platform_change", {"target_operation_id": str(record.proposal.operation_id)}
    )

    platform.approve(withdrawal)

    observed = platform.record(withdrawal).observation
    assert observed is not None
    assert observed.operation.status == "completed"
    assert observed.operation.limitations == (
        f"The request {record.proposal.operation_id} was already applied; nothing was withdrawn.",
    )
    assert platform.status(record) == "completed"


def test_a_lost_submission_reply_is_reconciled_to_one_request(platform: Gateway) -> None:
    record = platform.call("submit_platform_change", _change())
    platform.losses.next = "reply"

    platform.approve(record)
    platform.advance()

    # The submission arrived and its reply was lost.
    assert platform.losses.consumed
    assert platform.status(record) == "queued"
    waiting = [
        entry for entry in platform.control.journal.entries() if entry["outcome"] == "waiting"
    ]
    assert len(waiting) == 1
    # The reconciliation found the request and recorded no identifier as never received.
    assert platform.markers() == 0


def test_reconciliation_stays_within_the_marker_budget(platform: Gateway) -> None:
    # A submission that never reached the service is reconciled once, which records its
    # identifier as never received; polling a waiting request records none.
    lost = platform.call("submit_platform_change", _change())
    platform.losses.next = "call"
    platform.approve(lost)
    for _ in range(5):
        platform.advance()
    assert platform.losses.consumed
    assert platform.status(lost) == "failed"
    assert platform.markers() == 1
    waiting = platform.call(
        "submit_platform_change", {"change": {**_REMOVE, "researcher": _id(_OWNER)}}
    )
    platform.approve(waiting)
    for _ in range(20):
        platform.advance()
    assert platform.status(waiting) == "queued"
    assert platform.markers() == 1


def test_a_project_token_without_the_operation_binding_is_refused(platform: Gateway) -> None:
    token = platform.control.key.token(sub=_ALICE, azp="hw-proj-demo")
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json, text/event-stream",
    }
    for arguments in ({"project_id": "demo", "change": _REMOVE}, {"change": _REMOVE}):
        response = httpx.post(
            f"{platform.origin}/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "submit_platform_change", "arguments": arguments},
            },
            headers=headers,
            timeout=10,
        )
        assert response.status_code == 200, response.text
        assert response.json()["result"]["isError"] is True
    assert not [
        entry for entry in platform.control.journal.entries() if entry["outcome"] == "waiting"
    ]


def test_the_planning_service_shares_the_endpoint_with_the_request_tools(
    platform: Gateway,
) -> None:
    discovery = McpPlanningClient(platform.endpoint, project_id="demo").discover()
    assert (discovery.budgets, discovery.estimates) == (True, True)
    # Every tool of the endpoint passes the platform conformance check of its listing.
    assert check_mcp_service(platform.endpoint).status == "passed"


def test_a_refused_submission_is_released_as_denied_without_a_marker(
    platform: Gateway, monkeypatch: pytest.MonkeyPatch
) -> None:
    # With the requester's budget of never-received identifiers used up, a refusal is still
    # read back as denied: it needs no marker.
    monkeypatch.setattr(requests_module, "_ABSENT_PER_REQUESTER", 0)
    for change in (_REMOVE, {**_REMOVE, "researcher": _id(_OWNER)}):
        queued = platform.call("submit_platform_change", {"change": change})
        platform.approve(queued)
        assert platform.status(queued) == "queued"
    refused = platform.call("submit_platform_change", {"change": _ALLOCATION})

    platform.approve(refused)
    for _ in range(3):
        platform.advance()

    assert platform.status(refused) == "denied"
    (release,) = [
        item
        for item in external_result_records(platform.session.replay_events()).values()
        if item.proposal.operation_id == refused.proposal.operation_id
    ]
    content = json.loads(release.proposal.content_json)
    assert content["status"] == "denied"
    assert content["limitations"] == ["the session already has 2 waiting requests"]
    assert platform.markers() == 0


def _allocation_view() -> dict[str, Any]:
    """An agent view whose control asks an administrator for an allocation."""
    return {
        "version": "1.0",
        "createSurface": {
            "surfaceId": "allocation-request",
            "catalogId": "heartwood.view-catalog.v1",
            "components": [
                {"id": "root", "component": "Column", "children": ["category", "submit"]},
                {
                    "id": "category",
                    "component": "ChoicePicker",
                    "label": "Budget",
                    "options": [
                        {"label": "Inference", "value": "inference"},
                        {"label": "Compute", "value": "compute"},
                    ],
                    "value": {"@path": "/category"},
                },
                {
                    "id": "submit",
                    "component": "Control",
                    "label": "Ask an administrator",
                    "request": {
                        "kind": "platform-request",
                        "operation": "allocation.request",
                        "arguments": {
                            "project": "demo",
                            "category": {"@path": "/category"},
                            "amount": "61",
                        },
                    },
                },
            ],
            "dataModel": {"category": ["inference"]},
        },
    }


def test_a_control_press_sends_a_platform_request_after_review(platform: Gateway) -> None:
    from heartwood.core_adapter import (
        BackendToolCallEvent,
        BackendToolExecutionEvent,
        ProposedToolCall,
        ToolExecution,
    )
    from heartwood.core_adapter.agent_views import current_views
    from heartwood.session import CommandKind, SessionCommand

    call = ProposedToolCall(
        tool_call_id="call-view",
        tool_name="present_view",
        risk="low",
        summary="Show an allocation request",
        arguments={"view": _allocation_view()},
    )
    platform.worker.emit(
        (
            BackendToolCallEvent(tool_call=call, source_event_id="event-view"),
            BackendToolExecutionEvent(
                tool_execution=ToolExecution(
                    tool_call_id="call-view",
                    action_id=None,
                    tool_name="present_view",
                    exit_code=0,
                    summary="View presented",
                )
            ),
        )
    )
    (view,) = current_views(platform.session.replay_events())
    platform.session.handle(
        SessionCommand(
            command_id=str(uuid.uuid4()),
            session_id=platform.session.store.session_id,
            kind=CommandKind.CONTROL_PRESS,
            actor_id="researcher",
            created_at=datetime.now(UTC).isoformat(),
            payload={
                "view_event_id": view.event_id,
                "control_id": "submit",
                "values": {"/category": ["compute"]},
            },
        )
    )
    (record,) = external_action_records(platform.session.replay_events()).values()
    assert record.proposal.press is not None
    review = record.proposal.request.operation
    assert review is not None
    assert review.proposal is not None
    change = review.proposal.platform_change
    assert change is not None
    assert (change.kind, change.deciding_role) == ("allocation.request", "administrator")
    # Nothing reaches the registry before the researcher approves.
    assert not [
        entry
        for entry in platform.control.journal.entries()
        if entry["operation_id"] == str(record.proposal.operation_id)
    ]

    platform.approve(record)

    assert platform.status(record) == "queued"
    assert _decide(platform.control, _ADMIN, platform.request(record), "approve").status_code == 200
    platform.advance()
    assert platform.status(record) == "completed"
    with platform.control.registry.change() as state:
        assert Ledger.allocated(state.connection, "demo", "compute") == Decimal(61)
    (release,) = external_result_records(platform.session.replay_events()).values()
    assert release.phase == "proposed"
    assert release.proposal.press_json is not None
