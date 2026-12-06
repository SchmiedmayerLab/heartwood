# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""The request tools of the control service over MCP, as a session's gateway calls them."""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from heartwood_platform.control.planning import MCP_PATH
from starlette.testclient import TestClient
from test_control_app import _ALICE, _BOB, Platform, _id
from test_operations import _OWNER, _platform
from test_requests import _ROLE, _decide

from heartwood.schemas import (
    PlatformOperationCapabilities,
    PlatformOperationObservation,
    PlatformOperationProposal,
)

_ACCEPT = {"Accept": "application/json, text/event-stream"}
_TOOLS = (
    "describe_platform_operations",
    "propose_platform_change",
    "submit_platform_change",
    "get_platform_change",
    "withdraw_platform_change",
)


class Session:
    """Alice's session in demo and the MCP client of its gateway."""

    def __init__(self, platform: Platform, client: TestClient) -> None:
        self.platform = platform
        self.client = client
        self.session = str(platform.launch(_ALICE, "demo")["session"])
        self.headers = platform.researcher(_ALICE, "demo")

    def rpc(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        response = self.client.post(
            MCP_PATH,
            json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
            headers={**self.headers, **_ACCEPT},
        )
        assert response.status_code == 200, response.text
        result = response.json()["result"]
        assert isinstance(result, dict)
        return result

    def call(self, name: str, /, **arguments: Any) -> dict[str, Any]:  # noqa: ANN401
        return self.rpc("tools/call", {"name": name, "arguments": arguments})

    def observed(self, name: str, /, **arguments: Any) -> PlatformOperationObservation:  # noqa: ANN401
        result = self.call(name, **arguments)
        assert result["isError"] is False, result
        return PlatformOperationObservation.model_validate_json(
            json.dumps(result["structuredContent"])
        )

    def propose(self, change: dict[str, Any]) -> PlatformOperationProposal:
        result = self.call(
            "propose_platform_change",
            project_id="demo",
            tool="submit_platform_change",
            arguments={"change": change},
        )
        assert result["isError"] is False, result
        return PlatformOperationProposal.model_validate_json(
            json.dumps(result["structuredContent"])
        )


@pytest.fixture
def session(tmp_path: Path) -> Iterator[Session]:
    platform = _platform(tmp_path)
    with TestClient(platform.client.app) as client:
        yield Session(platform, client)


def test_the_tools_follow_the_operation_profile(session: Session) -> None:
    tools = {tool["name"]: tool for tool in session.rpc("tools/list", {})["tools"]}
    assert set(_TOOLS) <= set(tools)
    for name in ("describe_platform_operations", "propose_platform_change", "get_platform_change"):
        assert tools[name]["annotations"]["readOnlyHint"] is True
    for name in ("submit_platform_change", "withdraw_platform_change"):
        assert tools[name]["annotations"]["readOnlyHint"] is False
        # The gateway adds the operation binding to each submission and withdrawal.
        assert {"project_id", "operation_id"} <= set(tools[name]["inputSchema"]["required"])
    assert "target_operation_id" in tools["withdraw_platform_change"]["inputSchema"]["required"]
    # The worker sees the request kinds in the change's schema.
    schema = json.dumps(tools["submit_platform_change"]["inputSchema"])
    for kind in ("project.request", "member.invite", "member.remove", "role.set"):
        assert kind in schema
    assert "allocation.set" not in schema
    assert "session.delete" not in schema


def test_capabilities_list_the_sessions_request_kinds_and_no_administrator_kind(
    session: Session,
) -> None:
    result = session.call("describe_platform_operations", project_id="demo")
    declared = PlatformOperationCapabilities.model_validate_json(
        json.dumps(result["structuredContent"])
    )
    assert {item.kind: item.deciding_role for item in declared.request_kinds} == {
        "project.request": "administrator",
        "member.invite": "owner",
        "member.remove": "owner",
        "role.set": "owner",
        "allocation.request": "administrator",
    }
    assert {item.tool: item.operation for item in declared.operations} == {
        "submit_platform_change": "submit",
        "get_platform_change": "status",
        "withdraw_platform_change": "cancel",
        "propose_platform_change": "proposal",
    }
    assert session.call("describe_platform_operations", project_id="other")["isError"] is True


def test_a_request_is_proposed_queued_decided_and_observed(session: Session) -> None:
    proposal = session.propose(_ROLE)
    assert proposal.platform_change is not None
    assert proposal.platform_change.deciding_role == "owner"
    assert proposal.description == f"Researcher {_id(_BOB)} becomes an owner of demo."

    queued = session.observed(
        "submit_platform_change", project_id="demo", operation_id="operation-1", change=_ROLE
    )

    assert queued.status == "queued"
    assert queued.project_context_id == session.session
    assert queued.service_id == "heartwood-control"
    # The journal entry is linked to the gateway's record by operation and session.
    waiting = session.platform.journal.entries()[-1]
    assert (waiting["operation_id"], waiting["session"], waiting["channel"]) == (
        "operation-1",
        session.session,
        "agent",
    )
    request = int(queued.backend_operation_ref.removeprefix("request-"))
    assert _decide(session.platform, _OWNER, request, "approve").status_code == 200
    observed = session.observed(
        "get_platform_change", project_id="demo", operation_id="operation-1"
    )
    assert observed.status == "completed"
    assert observed.project_context_id == session.session


def test_a_refused_submission_is_reported_as_denied_and_a_conflict_as_an_error(
    session: Session,
) -> None:
    # Without a proposal the request is refused, with the reason.
    denied = session.observed(
        "submit_platform_change", project_id="demo", operation_id="operation-1", change=_ROLE
    )
    assert denied.status == "denied"
    assert denied.limitations == ("the change has no valid proposal; propose it again",)
    session.propose(_ROLE)
    session.observed(
        "submit_platform_change", project_id="demo", operation_id="operation-2", change=_ROLE
    )
    other = {**_ROLE, "role": "researcher", "researcher": _id(_OWNER)}
    conflict = session.call(
        "submit_platform_change", project_id="demo", operation_id="operation-2", change=other
    )
    assert conflict["isError"] is True


@pytest.mark.parametrize(
    "arguments",
    [
        {"project_id": "demo", "change": _ROLE},
        {"operation_id": "operation-1", "change": _ROLE},
        {"project_id": "other", "operation_id": "operation-1", "change": _ROLE},
    ],
)
def test_a_submission_without_the_operation_binding_is_refused(
    session: Session, arguments: dict[str, Any]
) -> None:
    session.propose(_ROLE)
    assert session.call("submit_platform_change", **arguments)["isError"] is True
    assert not [
        entry for entry in session.platform.journal.entries() if entry["outcome"] == "waiting"
    ]


def test_a_withdrawal_reports_whether_it_withdrew_the_request(session: Session) -> None:
    session.propose(_ROLE)
    session.observed(
        "submit_platform_change", project_id="demo", operation_id="operation-1", change=_ROLE
    )
    withdrawal = session.observed(
        "withdraw_platform_change",
        project_id="demo",
        operation_id="withdrawal-1",
        target_operation_id="operation-1",
    )
    assert withdrawal.status == "completed"
    assert withdrawal.limitations == ("The request operation-1 is withdrawn.",)
    target = session.observed("get_platform_change", project_id="demo", operation_id="operation-1")
    assert target.status == "cancelled"


def test_a_withdrawal_after_the_decision_withdraws_nothing(session: Session) -> None:
    session.propose(_ROLE)
    queued = session.observed(
        "submit_platform_change", project_id="demo", operation_id="operation-1", change=_ROLE
    )
    request = int(queued.backend_operation_ref.removeprefix("request-"))
    _decide(session.platform, _OWNER, request, "approve")
    withdrawal = session.observed(
        "withdraw_platform_change",
        project_id="demo",
        operation_id="withdrawal-1",
        target_operation_id="operation-1",
    )
    assert withdrawal.status == "completed"
    assert withdrawal.limitations == (
        "The request operation-1 was already applied; nothing was withdrawn.",
    )
    target = session.observed("get_platform_change", project_id="demo", operation_id="operation-1")
    assert target.status == "completed"


def test_an_unseen_identifier_is_reported_failed_and_refused_afterwards(session: Session) -> None:
    observed = session.observed("get_platform_change", project_id="demo", operation_id="lost-1")
    assert observed.status == "failed"
    session.propose(_ROLE)
    late = session.call(
        "submit_platform_change", project_id="demo", operation_id="lost-1", change=_ROLE
    )
    assert late["isError"] is True
