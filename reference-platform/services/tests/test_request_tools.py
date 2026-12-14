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
from heartwood_platform.common.tokens import ConsoleUser, Researcher
from heartwood_platform.control import requests as requests_module
from heartwood_platform.control.planning import MCP_PATH
from heartwood_platform.control.requests import IdentifierError, PlatformRequest, SubmissionBody
from starlette.testclient import TestClient
from test_control_app import _ALICE, _BOB, Platform, _id
from test_operations import _OWNER, _platform
from test_requests import _REMOVE, _decide

from heartwood.schemas import (
    PlatformOperationCapabilities,
    PlatformOperationObservation,
    PlatformOperationProposal,
)

_ACCEPT = {"Accept": "application/json, text/event-stream"}
_OWNERS_REMOVAL = {**_REMOVE, "researcher": _id(_OWNER)}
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


def test_request_tools_check_the_resolved_context_again_inside_the_registry_transaction(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    session.propose(_REMOVE)
    session.observed(
        "submit_platform_change", project_id="demo", operation_id="existing", change=_REMOVE
    )
    before = session.platform.journal.entries()
    context = session.platform.launches.context(_ALICE, "demo")
    stale = context.model_copy(update={"project_context_id": "stale-context"})
    monkeypatch.setattr(session.platform.launches, "context", lambda _subject, _project: stale)

    for tool, arguments in (
        ("get_platform_change", {"operation_id": "existing"}),
        ("submit_platform_change", {"operation_id": "existing", "change": _REMOVE}),
        (
            "withdraw_platform_change",
            {"operation_id": "withdrawal", "target_operation_id": "existing"},
        ),
    ):
        result = session.call(tool, project_id="demo", **arguments)
        assert result["isError"] is True
        assert result["content"][0]["text"] == "the operation is outside the session's scope"
    assert session.platform.journal.entries() == before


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
    for kind in ("member.invite", "member.remove", "allocation.request"):
        assert kind in schema
    # No administrator kind, session operation, role or project is a session's request.
    for kind in ("allocation.set", "session.delete", "role.set", "project.request"):
        assert kind not in schema
    # An invitation from a session names the researcher role only.
    assert '"const": "researcher"' in schema
    assert '"owner"' not in schema


def test_capabilities_list_the_sessions_request_kinds_and_no_administrator_kind(
    session: Session,
) -> None:
    result = session.call("describe_platform_operations", project_id="demo")
    declared = PlatformOperationCapabilities.model_validate_json(
        json.dumps(result["structuredContent"])
    )
    assert {item.kind: item.deciding_role for item in declared.request_kinds} == {
        "member.invite": "owner",
        "member.remove": "owner",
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
    proposal = session.propose(_REMOVE)
    assert proposal.platform_change is not None
    assert proposal.platform_change.deciding_role == "owner"
    assert proposal.description == (
        f"Researcher {_id(_BOB)} is removed from demo, and their session in it is revoked."
    )

    queued = session.observed(
        "submit_platform_change", project_id="demo", operation_id="operation-1", change=_REMOVE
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


def test_a_committed_submission_returns_its_receipt_if_membership_is_removed(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    email = "carol@example.test"
    change = {"kind": "member.invite", "project": "demo", "email": email}
    session.propose(change)
    submit = session.platform.requests.submit

    def submit_then_remove(
        caller: ConsoleUser | Researcher, body: SubmissionBody, *, context_id: str | None = None
    ) -> PlatformRequest:
        request = submit(caller, body, context_id=context_id)
        with session.platform.registry.change() as state:
            state.remove_member(_ALICE, "demo")
        return request

    monkeypatch.setattr(session.platform.requests, "submit", submit_then_remove)
    queued = session.observed(
        "submit_platform_change", project_id="demo", operation_id="operation-1", change=change
    )

    entry = session.platform.journal.entries()[-1]
    assert entry["outcome"] == "waiting"
    assert queued.status == "queued"
    assert queued.project_context_id == session.session
    assert queued.operation_id == entry["operation_id"] == "operation-1"
    assert queued.backend_operation_ref == f"request-{entry['sequence']}"
    assert queued.platform_record_ref == f"journal-entry-{entry['sequence']}"
    assert email not in queued.model_dump_json()

    refused = session.client.get(
        "/v1/requests/operations/operation-1?project_id=demo", headers=session.headers
    )
    assert refused.status_code == 403
    assert refused.json() == {"error": "not a member of the project"}


def test_a_refused_submission_is_reported_as_denied_and_a_conflict_as_an_error(
    session: Session,
) -> None:
    # Without a proposal the request is refused, with the reason.
    denied = session.observed(
        "submit_platform_change", project_id="demo", operation_id="operation-1", change=_REMOVE
    )
    assert denied.status == "denied"
    assert denied.limitations == ("the change has no valid proposal; propose it again",)
    # Reading the operation again, as a gateway does for a result release, reports the same
    # refusal and records no identifier as never received.
    again = session.observed("get_platform_change", project_id="demo", operation_id="operation-1")
    assert (again.status, again.limitations) == ("denied", denied.limitations)
    assert _markers(session.platform) == 0
    # The same submission is refused again as it was, without another journal entry; other
    # content under the identifier is a conflict.
    entries = len(session.platform.journal.entries())
    repeated = session.observed(
        "submit_platform_change", project_id="demo", operation_id="operation-1", change=_REMOVE
    )
    assert repeated.status == "denied"
    assert repeated.limitations == (
        "the change has no valid proposal; propose it again; the operation identifier is"
        " spent, so submit again under a new one",
    )
    assert len(session.platform.journal.entries()) == entries
    other_change = {**_REMOVE, "researcher": _id(_OWNER)}
    conflicting = session.call(
        "submit_platform_change", project_id="demo", operation_id="operation-1", change=other_change
    )
    assert conflicting["isError"] is True
    session.propose(_REMOVE)
    session.observed(
        "submit_platform_change", project_id="demo", operation_id="operation-2", change=_REMOVE
    )
    other = {**_REMOVE, "researcher": _id(_OWNER)}
    conflict = session.call(
        "submit_platform_change", project_id="demo", operation_id="operation-2", change=other
    )
    assert conflict["isError"] is True
    assert conflict["content"][0]["text"] == "operation identifier conflict"


@pytest.mark.parametrize("problem", ["conflict", "not-received"])
def test_identifier_errors_carry_their_problem(session: Session, problem: str) -> None:
    requests = session.platform.requests
    researcher = Researcher(_ALICE, "demo")
    if problem == "not-received":
        requests.observe(researcher, "operation-1", "demo")
    else:
        session.propose(_REMOVE)
        requests.submit(researcher, _submission("operation-1", _REMOVE))
    session.propose(_OWNERS_REMOVAL)
    with pytest.raises(IdentifierError) as raised:
        requests.submit(researcher, _submission("operation-1", _OWNERS_REMOVAL))
    assert raised.value.problem == problem
    # The tool reports either as a tool error.
    result = session.call(
        "submit_platform_change",
        project_id="demo",
        operation_id="operation-1",
        change=_OWNERS_REMOVAL,
    )
    assert result["isError"] is True


def test_the_marker_budget_at_its_limit_leaves_refusals_observable(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(requests_module, "_ABSENT_PER_REQUESTER", 1)
    observed = session.observed("get_platform_change", project_id="demo", operation_id="lost-1")
    assert observed.status == "failed"
    # At the limit, a further unseen identifier is a tool error, and a gateway keeps that
    # outcome unknown.
    over = session.call("get_platform_change", project_id="demo", operation_id="lost-2")
    assert over["isError"] is True
    # A refused submission needs no marker: it is reported as denied, also when read again.
    denied = session.observed(
        "submit_platform_change", project_id="demo", operation_id="operation-1", change=_REMOVE
    )
    assert denied.status == "denied"
    again = session.observed("get_platform_change", project_id="demo", operation_id="operation-1")
    assert again.status == "denied"
    assert _markers(session.platform) == 1


def _submission(operation_id: str, change: dict[str, Any]) -> SubmissionBody:
    return SubmissionBody.model_validate_json(
        json.dumps({"project_id": "demo", "operation_id": operation_id, "change": change})
    )


def _markers(platform: Platform) -> int:
    with platform.registry.change() as state:
        row = state.connection.execute(
            "SELECT count(*) FROM platform_request WHERE kind = 'absent'"
        ).fetchone()
    return int(row[0])


@pytest.mark.parametrize(
    "arguments",
    [
        {"project_id": "demo", "change": _REMOVE},
        {"operation_id": "operation-1", "change": _REMOVE},
        {"project_id": "other", "operation_id": "operation-1", "change": _REMOVE},
    ],
)
def test_a_submission_without_the_operation_binding_is_refused(
    session: Session, arguments: dict[str, Any]
) -> None:
    session.propose(_REMOVE)
    assert session.call("submit_platform_change", **arguments)["isError"] is True
    assert not [
        entry for entry in session.platform.journal.entries() if entry["outcome"] == "waiting"
    ]


def test_a_withdrawal_reports_whether_it_withdrew_the_request(session: Session) -> None:
    session.propose(_REMOVE)
    session.observed(
        "submit_platform_change", project_id="demo", operation_id="operation-1", change=_REMOVE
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
    session.propose(_REMOVE)
    queued = session.observed(
        "submit_platform_change", project_id="demo", operation_id="operation-1", change=_REMOVE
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
    session.propose(_REMOVE)
    late = session.call(
        "submit_platform_change", project_id="demo", operation_id="lost-1", change=_REMOVE
    )
    assert late["isError"] is True


def test_a_session_never_reads_the_code_of_the_invitation_it_asked_for(session: Session) -> None:
    invite = {"kind": "member.invite", "project": "demo", "email": "carol@example.test"}
    session.propose(invite)
    queued = session.observed(
        "submit_platform_change", project_id="demo", operation_id="operation-1", change=invite
    )
    request = int(queued.backend_operation_ref.removeprefix("request-"))
    approved = _decide(session.platform, _OWNER, request, "approve")
    assert approved.status_code == 200, approved.text
    code = approved.json()["invitation"]["code"]
    assert isinstance(code, str)
    assert code
    # Neither the observation, a repeated submission, the withdrawal nor the journal holds
    # the code or the address.
    readable = [
        session.call("get_platform_change", project_id="demo", operation_id="operation-1"),
        session.call(
            "submit_platform_change", project_id="demo", operation_id="operation-1", change=invite
        ),
        session.call(
            "withdraw_platform_change",
            project_id="demo",
            operation_id="operation-2",
            target_operation_id="operation-1",
        ),
        session.call("describe_platform_operations", project_id="demo"),
        session.platform.journal.entries(),
    ]
    for result in readable:
        assert code not in json.dumps(result)
        assert "carol@example.test" not in json.dumps(result)
