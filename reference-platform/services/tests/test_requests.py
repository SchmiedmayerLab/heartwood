# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""Platform requests: deciders, the session binding, limits, staleness and idempotency."""

from __future__ import annotations

import json
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from threading import Barrier
from typing import Any

import pytest
from heartwood_platform.common.tokens import ConsoleUser, Researcher
from heartwood_platform.control import requests as requests_module
from heartwood_platform.control.__main__ import ProjectSettings
from heartwood_platform.control.journal import Journal
from heartwood_platform.control.operations import OperationRefusedError
from heartwood_platform.control.registry import Project
from heartwood_platform.control.requests import (
    PROPOSAL_SECONDS,
    DecisionBody,
    RequestLimits,
    Requests,
    SubmissionBody,
    observation,
)
from httpx2 import Response
from test_control_app import _ALICE, _BOB, _NOW, Platform, _id
from test_operations import _ADMIN, _FORMER, _OUTSIDER, _OWNER, _platform

from heartwood.schemas import PlatformChange

_SECOND_ADMIN = "0b9f5d1e-7c64-4f0e-9d53-6f6f3f0f1a14"
_ROLE = {"kind": "role.set", "project": "demo", "researcher": _id(_BOB), "role": "owner"}
_REMOVE = {"kind": "member.remove", "project": "demo", "researcher": _id(_BOB)}
_ALLOCATION = {
    "kind": "allocation.request",
    "project": "demo",
    "category": "inference",
    "amount": "9",
}
_PROJECT = {
    "kind": "project.request",
    "project": "fresh",
    "billing_attribution_ref": "grant-f",
    "policy_ref": "policy-1",
}
_INVITE = {"kind": "member.invite", "project": "demo", "email": "carol@example.test"}
_KINDS = {
    "project.request": "administrator",
    "member.invite": "owner",
    "member.remove": "owner",
    "role.set": "owner",
    "allocation.request": "administrator",
}
# The kinds a session's agent may request: no role, as a role change or an owner's
# invitation, and no new project.
_SESSION_KINDS = {
    kind: role for kind, role in _KINDS.items() if kind not in ("role.set", "project.request")
}


def _session(platform: Platform, subject: str, project: str = "demo") -> dict[str, str]:
    """Launch a member's session and return the headers of its gateway's project token."""
    platform.launch(subject, project)
    return platform.researcher(subject, project)


def _bound(project: str) -> dict[str, Any]:
    """The operation binding a gateway adds; the console ignores it."""
    return {"project_id": project}


def _propose(
    platform: Platform, headers: dict[str, str], change: dict[str, Any], project: str = "demo"
) -> Response:
    return platform.client.post(
        "/v1/requests/proposals",
        json={**_bound(project), "change": change},
        headers=headers,
    )


def _submit(
    platform: Platform,
    headers: dict[str, str],
    change: dict[str, Any],
    operation_id: str | None = None,
    project: str = "demo",
) -> Response:
    body: dict[str, Any] = {**_bound(project), "change": change}
    body["operation_id"] = operation_id or str(uuid.uuid4())
    return platform.client.post("/v1/requests", json=body, headers=headers)


def _request(
    platform: Platform, headers: dict[str, str], change: dict[str, Any], **arguments: str
) -> dict[str, Any]:
    """Propose and submit a change; return the waiting request."""
    proposed = _propose(platform, headers, change)
    assert proposed.status_code == 200, proposed.text
    submitted = _submit(platform, headers, change, **arguments)
    assert submitted.status_code == 200, submitted.text
    request = submitted.json()
    assert request["state"] == "waiting"
    return request  # type: ignore[no-any-return]


def _decide(platform: Platform, subject: str, request: int, decision: str) -> Response:
    return platform.client.post(
        f"/v1/requests/{request}/decision",
        json={"decision": decision},
        headers=platform.console(subject),
    )


def _offered(platform: Platform, headers: dict[str, str], project: str = "demo") -> dict[str, str]:
    response = platform.client.get(f"/v1/projects/{project}/request-kinds", headers=headers)
    assert response.status_code == 200, response.text
    return {item["kind"]: item["deciding_role"] for item in response.json()["request_kinds"]}


@pytest.fixture
def platform(tmp_path: Path) -> Platform:
    return _platform(tmp_path)


# Request kinds and their deciders


@pytest.mark.parametrize("channel", ["console", "session"])
def test_a_researcher_is_offered_every_kind_with_the_same_decider_in_both_channels(
    platform: Platform, channel: str
) -> None:
    headers = platform.console(_ALICE) if channel == "console" else _session(platform, _ALICE)
    offered = _offered(platform, headers)
    assert offered == (_KINDS if channel == "console" else _SESSION_KINDS)
    # Each offered kind is proposed with that decider, and every kind a session may send
    # has the same decider in the console.
    for change in (_PROJECT, _REMOVE, _ROLE, _ALLOCATION, _INVITE):
        proposed = _propose(platform, headers, change)
        if change["kind"] not in offered:
            assert proposed.status_code == 403
            continue
        assert proposed.status_code == 200, proposed.text
        assert proposed.json()["deciding_role"] == _KINDS[change["kind"]]


def test_a_sole_owners_member_request_goes_to_an_administrator(platform: Platform) -> None:
    session = _session(platform, _OWNER)
    assert _offered(platform, session) == dict.fromkeys(_SESSION_KINDS, "administrator")
    request = _request(platform, session, _REMOVE)
    assert request["deciding_role"] == "administrator"
    # The requester cannot decide their own request, also as an owner.
    refused = _decide(platform, _OWNER, request["request"], "approve")
    assert refused.status_code == 403
    assert refused.json() == {"error": "a requester cannot decide their own request"}

    approved = _decide(platform, _ADMIN, request["request"], "approve")

    assert approved.status_code == 200, approved.text
    assert approved.json()["state"] == "applied"
    with platform.registry.change() as state:
        assert state.role(_BOB, "demo") is None


def test_another_owner_decides_a_member_request_and_an_administrator_does_not(
    platform: Platform,
) -> None:
    with platform.registry.change() as state:
        state.set_role(_ALICE, "demo", "owner")
    request = _request(platform, platform.console(_OWNER), _ROLE)
    assert request["deciding_role"] == "owner"
    assert _decide(platform, _ADMIN, request["request"], "approve").status_code == 403
    assert _decide(platform, _BOB, request["request"], "approve").status_code == 403
    pending = platform.client.get("/v1/requests", headers=platform.console(_ALICE))
    assert [item["request"] for item in pending.json()["requests"]] == [request["request"]]
    assert platform.client.get("/v1/requests", headers=platform.console(_OWNER)).json() == {
        "requests": []
    }
    assert _decide(platform, _ALICE, request["request"], "approve").status_code == 200


@pytest.mark.parametrize("decision", ["approve", "deny"])
@pytest.mark.parametrize("change", [_ROLE, _ALLOCATION])
def test_every_decision_needs_a_recent_sign_in_of_the_decider(
    platform: Platform, change: dict[str, Any], decision: str
) -> None:
    with platform.registry.change() as state:
        state.set_role(_ALICE, "demo", "owner")
    request = _request(platform, platform.console(_OWNER), change)
    decider = _ALICE if request["deciding_role"] == "owner" else _ADMIN
    stale = int(_NOW.timestamp()) - 901
    # Who may decide is checked first: a stale sign-in of another person is refused as such.
    other = platform.client.post(
        f"/v1/requests/{request['request']}/decision",
        json={"decision": decision},
        headers=platform.console(_BOB, auth_time=stale),
    )
    assert other.status_code == 403
    assert "code" not in other.json()
    for auth_time in (stale, None):
        before = len(platform.journal.entries())
        refused = platform.client.post(
            f"/v1/requests/{request['request']}/decision",
            json={"decision": decision},
            headers=platform.console(decider, auth_time=auth_time),
        )
        assert refused.status_code == 403, refused.text
        assert refused.json()["code"] == "sign-in-not-recent"
        # The refusal is journaled with the request, as an operation's refusal is.
        entries = platform.journal.entries()[before:]
        assert [(entry["outcome"], entry["request"], entry["actor"]) for entry in entries] == [
            ("refused", request["request"], _id(decider))
        ]
        assert entries[0]["reason"] == refused.json()["error"]
    waiting = platform.client.get("/v1/requests", headers=platform.console(decider))
    assert [item["request"] for item in waiting.json()["requests"]] == [request["request"]]
    assert _decide(platform, decider, request["request"], decision).status_code == 200


@pytest.mark.parametrize("decision", ["approve", "deny"])
def test_a_decision_from_the_command_line_is_journaled_with_its_interface(
    platform: Platform, decision: str
) -> None:
    request = _request(platform, platform.console(_OWNER), _ALLOCATION)
    command_line = {"x-heartwood-interface": "cli"}
    stale = int(_NOW.timestamp()) - 901
    path = f"/v1/requests/{request['request']}/decision"
    refused = platform.client.post(
        path,
        json={"decision": decision},
        headers={**platform.console(_ADMIN, auth_time=stale), **command_line},
    )
    assert refused.status_code == 403
    decided = platform.client.post(
        path, json={"decision": decision}, headers={**platform.console(_ADMIN), **command_line}
    )
    assert decided.status_code == 200, decided.text
    entries = [entry for entry in platform.journal.entries() if entry["request"] is not None]
    assert entries
    assert all(entry["channel"] == "cli" for entry in entries)
    # The request keeps the channel of its own submission.
    assert decided.json()["channel"] == "console"


def test_a_kind_without_another_decider_is_not_offered_and_is_refused_at_proposal(
    platform: Platform,
) -> None:
    platform.registry.set_administrators([])
    # Owners still decide the members' requests; nobody decides the administrator kinds.
    assert _offered(platform, platform.console(_ALICE)) == {
        "member.invite": "owner",
        "member.remove": "owner",
        "role.set": "owner",
    }
    # The only owner has nobody else for any kind.
    session = _session(platform, _OWNER)
    assert _offered(platform, session) == {}
    for change in (_REMOVE, _ALLOCATION, _INVITE):
        proposed = _propose(platform, session, change)
        assert proposed.status_code == 403
        assert proposed.json() == {
            "error": "nobody other than the requester can decide this request"
        }
        assert _submit(platform, session, change).status_code == 403
    # An administrator's own request needs another administrator.
    platform.registry.set_administrators([_ADMIN])
    with platform.registry.change() as state:
        state.add_member(_ADMIN, "demo", "researcher")
    assert _offered(platform, platform.console(_ADMIN)) == {
        "member.invite": "owner",
        "member.remove": "owner",
        "role.set": "owner",
    }
    platform.registry.set_administrators([_ADMIN, _SECOND_ADMIN])
    assert _offered(platform, platform.console(_ADMIN)) == _KINDS


@pytest.mark.parametrize("subject", [_FORMER, _OUTSIDER])
def test_a_former_member_or_an_outsider_is_offered_nothing_and_refused(
    platform: Platform, subject: str
) -> None:
    platform.registry.synchronize(
        [Project("demo", "grant-demo", "policy-1", frozenset({_ALICE, _BOB}), frozenset({_OWNER}))]
    )
    assert _offered(platform, platform.console(subject)) == {}
    assert _propose(platform, platform.console(subject), _ROLE).status_code == 403


def test_the_values_mode_offers_and_accepts_no_request(tmp_path: Path) -> None:
    platform = _platform(tmp_path, managed=False)
    session = _session(platform, _ALICE)
    assert _offered(platform, session) == {}
    assert _offered(platform, platform.console(_ALICE)) == {}
    proposed = _propose(platform, platform.console(_ALICE), _ROLE)
    assert proposed.status_code == 403
    assert proposed.json() == {"error": "the registry follows the chart values"}


# Requests from sessions


def test_a_session_request_needs_the_operation_binding_and_records_session_and_operation(
    platform: Platform,
) -> None:
    session = _session(platform, _ALICE)
    assert _propose(platform, session, _REMOVE).status_code == 200
    unbound = platform.client.post(
        "/v1/requests",
        json={"operation_id": "operation-1", "change": _REMOVE},
        headers=session,
    )
    assert unbound.status_code == 403
    assert unbound.json() == {
        "error": "a request from a session needs the Heartwood operation binding"
    }
    without_operation = platform.client.post(
        "/v1/requests", json={"project_id": "demo", "change": _REMOVE}, headers=session
    )
    assert without_operation.status_code == 403
    other = platform.client.post(
        "/v1/requests",
        json={"project_id": "other", "operation_id": "operation-1", "change": _REMOVE},
        headers=session,
    )
    assert other.status_code == 403

    request = _request(platform, session, _REMOVE, operation_id="operation-1")

    session_id = platform.registry.session(_ALICE, "demo")
    assert session_id is not None
    assert request["channel"] == "agent"
    assert request["session"] == session_id.id
    refusals, waiting = platform.journal.entries()[:3], platform.journal.entries()[-1]
    assert [entry["outcome"] for entry in refusals] == ["refused"] * 3
    assert all(entry["channel"] == "agent" for entry in refusals)
    assert waiting["outcome"] == "waiting"
    assert waiting["channel"] == "agent"
    assert waiting["session"] == session_id.id
    assert waiting["operation_id"] == "operation-1"
    assert waiting["actor"] == _id(_ALICE)
    assert isinstance(waiting["proposal_sha256"], str)
    assert waiting["sequence"] == request["request"]


def test_a_session_requests_only_its_own_project(platform: Platform) -> None:
    session = _session(platform, _ALICE, "other")
    assert _offered(platform, session, "demo") == {}
    proposed = _propose(platform, session, _REMOVE, project="other")
    assert proposed.status_code == 403
    assert proposed.json() == {"error": "a session requests changes to its own project"}


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        (_ROLE, "a session cannot request role.set"),
        (
            {**_ROLE, "researcher": _id(_OWNER), "role": "researcher"},
            "a session cannot request role.set",
        ),
        (_PROJECT, "a session cannot request project.request"),
        ({**_INVITE, "role": "owner"}, "a session invites researchers only"),
    ],
)
def test_a_session_requests_no_role_and_no_project(
    platform: Platform, change: dict[str, Any], reason: str
) -> None:
    session = _session(platform, _ALICE)
    for refused in (_propose(platform, session, change), _submit(platform, session, change)):
        assert refused.status_code == 403
        assert refused.json() == {"error": reason}
    # The console still accepts them from the same person.
    assert _propose(platform, platform.console(_ALICE), change).status_code == 200


def test_a_member_without_a_session_sends_no_request_with_a_project_token(
    platform: Platform,
) -> None:
    headers = platform.researcher(_ALICE, "demo")
    proposed = _propose(platform, headers, _REMOVE)
    assert proposed.status_code == 403
    assert proposed.json() == {"error": "no session in the project"}


@pytest.mark.parametrize(
    "change",
    [
        {"kind": "project.create", "project": "fresh", "billing_attribution_ref": "grant-f"}
        | {"policy_ref": "policy-1"},
        {"kind": "allocation.set", "project": "demo", "category": "inference", "amount": "7"},
        {"kind": "session.delete", "project": "demo"},
        {"kind": "session.launch", "project": "demo"},
    ],
)
def test_administrator_kinds_and_session_deletion_are_never_requests(
    platform: Platform, change: dict[str, Any]
) -> None:
    # Not to the administrator's session either.
    with platform.registry.change() as state:
        state.add_member(_ADMIN, "demo", "researcher")
    platform.registry.set_administrators([_ADMIN, _SECOND_ADMIN])
    session = _session(platform, _ADMIN)
    assert change["kind"] not in _offered(platform, session)
    assert _propose(platform, session, change).status_code == 422
    assert _submit(platform, session, change).status_code == 422
    # A project token makes no direct change either.
    direct = platform.client.post("/v1/operations", json=change, headers=session)
    assert direct.status_code == 403


# Limits


def test_a_session_and_a_requester_have_bounded_waiting_requests(platform: Platform) -> None:
    session = _session(platform, _ALICE)
    _request(platform, session, _INVITE)
    _request(platform, session, _REMOVE)
    assert _propose(platform, session, _ALLOCATION).status_code == 200
    third = _submit(platform, session, _ALLOCATION)
    assert third.status_code == 429
    assert third.json() == {"error": "the session already has 2 waiting requests"}
    console = platform.console(_ALICE)
    _request(platform, console, _ALLOCATION)
    assert _propose(platform, console, _PROJECT).status_code == 200
    fourth = _submit(platform, console, _PROJECT)
    assert fourth.status_code == 429
    assert fourth.json() == {"error": "the requester already has 3 waiting requests"}
    # A decided request no longer counts.
    pending = platform.client.get("/v1/requests", headers=platform.console(_OWNER))
    first = pending.json()["requests"][0]["request"]
    assert _decide(platform, _OWNER, first, "deny").status_code == 200
    assert _submit(platform, console, _PROJECT).status_code == 200


# Staleness


def test_chart_update_refuses_new_project_requests_and_marks_waiting_ones_stale(
    tmp_path: Path,
) -> None:
    demo = ProjectSettings(
        id="demo",
        billing_attribution_ref="grant-demo",
        policy_ref="policy-1",
        members=frozenset({_ALICE}),
    )
    administrators = frozenset({_ADMIN})
    original = Platform(tmp_path, chart_projects=(demo,), administrators=administrators)
    creator = original.console(_ALICE)
    waiting = _request(original, creator, _PROJECT, operation_id="waiting")
    assert _propose(original, creator, _PROJECT).status_code == 200
    before = original.journal.entries()

    fresh = ProjectSettings(id="fresh", billing_attribution_ref="chart-f", policy_ref="chart-p")
    restarted = Platform(tmp_path, chart_projects=(demo, fresh), administrators=administrators)
    creator = restarted.console(_ALICE)
    reason = "the project is configured in the chart"
    proposed = _propose(restarted, creator, _PROJECT)
    assert proposed.status_code == 409
    assert proposed.json() == {"error": reason}

    response = restarted.client.get("/v1/requests", headers=restarted.console(_ADMIN))
    assert response.status_code == 200
    (shown,) = response.json()["requests"]
    assert shown["request"] == waiting["request"]
    assert shown["state"] == "waiting"
    assert shown["basis"] == waiting["basis"]
    assert shown["stale"] is True
    assert shown["current"] == {"refused": reason}
    assert shown["decisions"] == ["deny"]
    assert restarted.journal.entries() == before

    submitted = _submit(restarted, creator, _PROJECT, "new-submission")
    assert submitted.status_code == 409
    assert submitted.json() == proposed.json()
    retried = _submit(restarted, creator, _PROJECT, "new-submission")
    assert retried.status_code == 409
    assert retried.json() == {
        "error": f"{reason}; the operation identifier is spent, so submit again under a new one"
    }
    (*prior, refused) = restarted.journal.entries()
    assert prior == before
    assert (_kind(refused), refused["outcome"], refused["reason"], refused["operation_id"]) == (
        "project.request",
        "refused",
        reason,
        "new-submission",
    )

    approved = _decide(restarted, _ADMIN, waiting["request"], "approve")
    assert approved.status_code == 409
    assert approved.json()["current"] == shown["current"]
    approval = restarted.journal.entries()[-1]
    assert (_kind(approval), approval["outcome"], approval["request"]) == (
        "project.create",
        "refused",
        waiting["request"],
    )
    denied = _decide(restarted, _ADMIN, waiting["request"], "deny")
    assert denied.status_code == 200
    assert denied.json()["state"] == "denied"
    assert restarted.journal.entries()[-1]["outcome"] == "denied"
    assert not restarted.registry.has_project("fresh")


def test_a_submission_needs_a_current_proposal(platform: Platform) -> None:
    console = platform.console(_ALICE)
    missing = _submit(platform, console, _REMOVE)
    assert missing.status_code == 409
    assert missing.json() == {"error": "the change has no valid proposal; propose it again"}
    assert _propose(platform, console, _REMOVE).status_code == 200
    # The owner makes Bob an owner directly, which changes what the removal acts on.
    direct = platform.client.post("/v1/operations", json=_ROLE, headers=platform.console(_OWNER))
    assert direct.status_code == 200
    stale = _submit(platform, console, _REMOVE)
    bob = _since(platform, _BOB)
    assert stale.status_code == 409
    assert stale.json() == {
        "error": "the proposal is stale: the registry changed since it was proposed",
        "current": {
            "deciding_role": "owner",
            "requester_since": _since(platform, _ALICE),
            "member_role": "owner",
            "member_since": bob,
        },
    }
    assert _propose(platform, console, _REMOVE).status_code == 200
    platform.now += timedelta(seconds=PROPOSAL_SECONDS)
    expired = _submit(platform, console, _REMOVE)
    assert expired.status_code == 409
    assert expired.json()["error"] == "the change has no valid proposal; propose it again"


def test_a_proposal_names_the_exact_change_its_effects_and_the_registry_revision(
    platform: Platform,
) -> None:
    first = PlatformChange.model_validate_json(
        _propose(platform, platform.console(_ALICE), _ROLE).text
    )
    assert first.change == _ROLE
    bob = _since(platform, _BOB)
    assert first.basis == {
        "deciding_role": "owner",
        "member_role": "researcher",
        "member_since": bob,
        "requester_since": _since(platform, _ALICE),
    }
    assert first.effects == (f"Researcher {_id(_BOB)} becomes an owner of demo.",)
    assert (first.valid_until - first.proposed_at).total_seconds() == PROPOSAL_SECONDS
    platform.client.post(
        "/v1/operations",
        json={"kind": "allocation.set", "project": "other", "category": "inference"}
        | {"amount": "3"},
        headers=platform.console(_ADMIN),
    )
    second = PlatformChange.model_validate_json(
        _propose(platform, platform.console(_ALICE), _ROLE).text
    )
    # Any registry change advances the revision; only a relevant one changes the basis.
    assert second.registry_revision == first.registry_revision + 1
    assert second.basis == first.basis
    assert _submit(platform, platform.console(_ALICE), _ROLE).status_code == 200


def test_a_stale_waiting_request_is_shown_with_the_current_state_and_can_only_be_denied(
    platform: Platform,
) -> None:
    request = _request(platform, platform.console(_ALICE), _REMOVE)
    platform.client.post("/v1/operations", json=_ROLE, headers=platform.console(_OWNER))
    (shown,) = platform.client.get("/v1/requests", headers=platform.console(_OWNER)).json()[
        "requests"
    ]
    assert shown["stale"] is True
    bob = _since(platform, _BOB)
    assert shown["basis"] == {
        "deciding_role": "owner",
        "member_role": "researcher",
        "member_since": bob,
        "requester_since": _since(platform, _ALICE),
    }
    assert shown["current"] == {
        "deciding_role": "owner",
        "member_role": "owner",
        "member_since": bob,
        "requester_since": _since(platform, _ALICE),
    }
    approved = _decide(platform, _OWNER, request["request"], "approve")
    assert approved.status_code == 409
    assert approved.json()["current"] == shown["current"]
    with platform.registry.change() as state:
        assert state.role(_BOB, "demo") == "owner"
    refused = platform.journal.entries()[-1]
    assert refused["outcome"] == "refused"
    assert refused["request"] == request["request"]

    denied = _decide(platform, _OWNER, request["request"], "deny")

    assert denied.status_code == 200
    assert denied.json()["state"] == "denied"
    assert platform.journal.entries()[-1]["outcome"] == "denied"


# Idempotency, observation and withdrawal


def test_a_repeated_operation_identifier_returns_the_request_and_other_content_conflicts(
    platform: Platform,
) -> None:
    console = platform.console(_ALICE)
    request = _request(platform, console, _ROLE, operation_id="operation-1")
    entries = len(platform.journal.entries())
    repeated = _submit(platform, console, _ROLE, "operation-1")
    assert repeated.status_code == 200
    assert repeated.json() == request
    assert len(platform.journal.entries()) == entries
    assert _propose(platform, console, _REMOVE).status_code == 200
    conflict = _submit(platform, console, _REMOVE, "operation-1")
    assert conflict.status_code == 409
    assert conflict.json() == {"error": "operation identifier conflict"}
    # Identifiers are the requester's own: another person's same identifier is another request.
    assert _request(platform, platform.console(_BOB), _ALLOCATION, operation_id="operation-1")


def test_an_unseen_identifier_is_reported_as_failed_and_refused_afterwards(
    platform: Platform,
) -> None:
    console = platform.console(_ALICE)
    observed = platform.client.get("/v1/requests/operations/operation-2", headers=console)
    assert observed.json() == {
        "operation_id": "operation-2",
        "status": "failed",
        "reason": "The service never received this operation.",
        "request": None,
    }
    assert _propose(platform, console, _ROLE).status_code == 200
    late = _submit(platform, console, _ROLE, "operation-2")
    assert late.status_code == 409
    assert late.json() == {"error": "the operation identifier was reported as not received"}


@pytest.mark.parametrize(
    ("decision", "status"),
    [("approve", "completed"), ("deny", "denied"), ("withdraw", "cancelled"), ("expire", "failed")],
)
def test_request_states_map_onto_the_observation_statuses(
    platform: Platform, decision: str, status: str
) -> None:
    session = _session(platform, _ALICE)
    request = _request(platform, session, _REMOVE, operation_id="operation-1")
    observe = "/v1/requests/operations/operation-1?project_id=demo"
    assert platform.client.get(observe, headers=session).json()["status"] == "queued"
    if decision == "withdraw":
        withdrawal = platform.client.post(
            "/v1/requests/withdrawals",
            json={
                "project_id": "demo",
                "operation_id": "operation-2",
                "target_operation_id": "operation-1",
            },
            headers=session,
        )
        assert withdrawal.status_code == 200, withdrawal.text
        assert withdrawal.json()["status"] == "completed"
        assert withdrawal.json()["reason"] == "The request operation-1 is withdrawn."
    elif decision == "expire":
        platform.now += timedelta(days=7)
    else:
        assert _decide(platform, _OWNER, request["request"], decision).status_code == 200
    observed = platform.client.get(observe, headers=session).json()
    assert observed["status"] == status
    assert observed["request"]["request"] == request["request"]
    closing = platform.journal.entries()[-1]
    assert closing["request"] == request["request"]
    assert (
        closing["outcome"]
        == {
            "approve": "applied",
            "deny": "denied",
            "withdraw": "withdrawn",
            "expire": "expired",
        }[decision]
    )
    # A decided request is neither decided again nor withdrawn.
    closed = len(platform.journal.entries())
    for decider, again in ((_OWNER, "approve"), (_OWNER, "deny"), (_ADMIN, "deny")):
        assert _decide(platform, decider, request["request"], again).status_code == 409
    late = platform.client.post(
        "/v1/requests/withdrawals",
        json={
            "project_id": "demo",
            "operation_id": "operation-3",
            "target_operation_id": "operation-1",
        },
        headers=session,
    )
    if decision == "withdraw":
        assert late.status_code == 409
    else:
        assert late.status_code == 200, late.text
        assert late.json()["request"]["state"] == observed["request"]["state"]
    assert platform.client.get(observe, headers=session).json()["status"] == status
    assert {entry["outcome"] for entry in platform.journal.entries()[closed:]} <= {"refused"}
    # The observation contract carries the same status for a Heartwood gateway.
    reported = observation(
        platform.requests.observe(Researcher(_ALICE, "demo"), "operation-1", "demo"),
        service_id="reference-platform-control",
        project_context_id=request["session"],
        observed_at=platform.now,
    )
    assert reported.status == status
    assert reported.operation_id == "operation-1"
    assert reported.backend_operation_ref == f"request-{request['request']}"
    assert reported.platform_record_ref == f"journal-entry-{request['request']}"
    assert reported.limitations == (observed["reason"],)


def test_a_withdrawal_repeats_its_outcome_and_leaves_a_decided_request(
    platform: Platform,
) -> None:
    console = platform.console(_ALICE)
    request = _request(platform, console, _ROLE, operation_id="operation-1")
    _decide(platform, _OWNER, request["request"], "deny")
    body = {"operation_id": "withdrawal-1", "target_operation_id": "operation-1"}
    first = platform.client.post("/v1/requests/withdrawals", json=body, headers=console)
    assert first.json()["reason"] == (
        "The request operation-1 was already denied; nothing was withdrawn."
    )
    assert platform.client.post("/v1/requests/withdrawals", json=body, headers=console).json() == (
        first.json()
    )
    # A second withdrawal of the same request under a fresh identifier is refused.
    fresh = {**body, "operation_id": "withdrawal-3"}
    refused = platform.client.post("/v1/requests/withdrawals", json=fresh, headers=console)
    assert refused.status_code == 409
    assert refused.json() == {"error": "the withdrawal withdrawal-1 already names this request"}
    other = {**body, "target_operation_id": "operation-9"}
    assert platform.client.post("/v1/requests/withdrawals", json=other, headers=console).json() == {
        "error": "operation identifier conflict"
    }
    # Another person's request cannot be withdrawn.
    foreign = {"operation_id": "withdrawal-2", "target_operation_id": "operation-1"}
    withdrawn = platform.client.post(
        "/v1/requests/withdrawals", json=foreign, headers=platform.console(_BOB)
    )
    assert withdrawn.status_code == 404


# Decisions


def test_a_project_token_decides_nothing(platform: Platform) -> None:
    request = _request(platform, platform.console(_BOB), _ALLOCATION)
    session = _session(platform, _OWNER)
    assert platform.client.get("/v1/requests", headers=session).status_code == 403
    decided = platform.client.post(
        f"/v1/requests/{request['request']}/decision", json={"decision": "approve"}, headers=session
    )
    assert decided.status_code == 403


def test_approved_requests_apply_their_change_and_journal_it(platform: Platform) -> None:
    session = _session(platform, _ALICE)
    project = _request(platform, platform.console(_ALICE), _PROJECT)
    allocation = _request(platform, session, _ALLOCATION)
    platform.launch(_BOB, "demo")
    removal = _request(platform, session, _REMOVE)
    for request, decider in ((project, _ADMIN), (allocation, _ADMIN), (removal, _OWNER)):
        decided = _decide(platform, decider, request["request"], "approve")
        assert decided.status_code == 200, decided.text
        assert decided.json()["state"] == "applied"
    with platform.registry.change() as state:
        assert state.role(_ALICE, "fresh") == "owner"
        assert state.role(_BOB, "demo") is None
    assert {item.category: item.allocated for item in platform.ledger.balances("demo")}[
        "inference"
    ] == 9
    entries = platform.journal.entries()
    decisions = [entry for entry in entries if entry["request"] is not None]
    assert [(_kind(entry), entry["outcome"]) for entry in decisions] == [
        ("project.create", "applied"),
        ("allocation.set", "applied"),
        ("member.remove", "accepted"),
        ("member.remove", "applied"),
    ]
    assert {entry["actor"] for entry in decisions[:2]} == {_id(_ADMIN)}
    assert all(entry["channel"] == "console" for entry in decisions)
    # The removal revoked Bob's session as a direct removal does.
    assert platform.registry.session(_BOB, "demo") is None
    # The journal verifies after a restart and with the requests reopened.
    journal = Journal(platform.journal._path)
    assert journal.entries() == entries
    reopened = Requests(platform.registry, journal, platform.operations, platform.ledger, _id)
    assert reopened.pending(ConsoleUser(_ADMIN)) == []


def _kind(entry: dict[str, object]) -> object:
    operation = entry["operation"]
    assert isinstance(operation, dict)
    return operation["kind"]


def test_a_withdrawn_entry_names_the_withdrawal(platform: Platform) -> None:
    console = platform.console(_ALICE)
    _request(platform, console, _ROLE, operation_id="operation-1")
    body = {"operation_id": "withdrawal-1", "target_operation_id": "operation-1"}
    assert platform.client.post("/v1/requests/withdrawals", json=body, headers=console).json()[
        "reason"
    ] == ("The request operation-1 is withdrawn.")
    withdrawn = platform.journal.entries()[-1]
    assert withdrawn["outcome"] == "withdrawn"
    assert withdrawn["operation_id"] == "withdrawal-1"


# Former members, markers and identifiers


def test_a_removed_members_project_token_observes_and_withdraws_nothing(
    platform: Platform,
) -> None:
    session = _session(platform, _BOB)
    _request(platform, session, _ALLOCATION, operation_id="operation-1")
    with platform.registry.change() as state:
        state.remove_member(_BOB, "demo")
    entries = platform.journal.entries()
    markers = _markers(platform)
    for response in (
        platform.client.get("/v1/requests/operations/unseen-1?project_id=demo", headers=session),
        platform.client.get("/v1/requests/operations/operation-1?project_id=demo", headers=session),
        platform.client.post(
            "/v1/requests/withdrawals",
            json={
                "project_id": "demo",
                "operation_id": "withdrawal-1",
                "target_operation_id": "operation-1",
            },
            headers=session,
        ),
        _propose(platform, session, _ALLOCATION),
    ):
        assert response.status_code == 403
        assert response.json() == {"error": "not a member of the project"}
    assert _markers(platform) == markers
    assert platform.journal.entries() == entries
    # The launch context refuses the same token.
    assert platform.client.get("/v1/launch-context", headers=session).status_code == 403


def test_unseen_identifiers_are_recorded_for_members_only_and_bounded(
    platform: Platform, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(requests_module, "_ABSENT_PER_REQUESTER", 3)
    outsider = platform.console(_OUTSIDER)
    refused = platform.client.get("/v1/requests/operations/x-1", headers=outsider)
    assert refused.status_code == 403
    assert _markers(platform) == {}
    console = platform.console(_ALICE)
    for index in range(3):
        observed = platform.client.get(f"/v1/requests/operations/x-{index}", headers=console)
        assert observed.json()["status"] == "failed"
    bounded = platform.client.get("/v1/requests/operations/x-3", headers=console)
    assert bounded.status_code == 429
    assert _markers(platform) == {"absent": 3}
    # A recorded identifier is still reported.
    assert platform.client.get("/v1/requests/operations/x-0", headers=console).status_code == 200


def test_a_proposal_is_submitted_once(platform: Platform) -> None:
    console = platform.console(_ALICE)
    request = _request(platform, console, _ROLE, operation_id="operation-1")
    again = _submit(platform, console, _ROLE, "operation-2")
    assert again.status_code == 409
    assert again.json() == {"error": "the change has no valid proposal; propose it again"}
    # A retry under the same identifier returns the request without a proposal.
    assert _submit(platform, console, _ROLE, "operation-1").json() == request


@pytest.mark.parametrize(
    ("identifier", "status"),
    [("99999999999999999999999", 422), ("9" * 5000, 422), ("seven", 422), ("7", 404)],
)
def test_a_request_identifier_out_of_range_or_unknown_is_refused(
    platform: Platform, identifier: str, status: int
) -> None:
    response = platform.client.post(
        f"/v1/requests/{identifier}/decision",
        json={"decision": "deny"},
        headers=platform.console(_ADMIN),
    )
    assert response.status_code == status


# Deciders who change while a request waits


def test_a_decider_demoted_while_a_request_waits_cannot_decide_it(platform: Platform) -> None:
    with platform.registry.change() as state:
        state.set_role(_ALICE, "demo", "owner")
    request = _request(platform, platform.console(_BOB), {**_ROLE, "researcher": _id(_FORMER)})
    with platform.registry.change() as state:
        state.set_role(_ALICE, "demo", "researcher")
    refused = _decide(platform, _ALICE, request["request"], "approve")
    assert refused.status_code == 403
    assert refused.json() == {"error": "an owner of the project decides this request"}
    assert _decide(platform, _OWNER, request["request"], "approve").status_code == 200


def test_a_request_of_a_removed_requester_is_stale(platform: Platform) -> None:
    request = _request(platform, platform.console(_BOB), _ALLOCATION)
    with platform.registry.change() as state:
        state.remove_member(_BOB, "demo")
    stale = _decide(platform, _ADMIN, request["request"], "approve")
    assert stale.status_code == 409
    assert stale.json()["current"] == {"refused": "not a member of the project"}
    assert _decide(platform, _ADMIN, request["request"], "deny").status_code == 200


def test_an_administrator_denies_a_request_whose_owners_left(platform: Platform) -> None:
    with platform.registry.change() as state:
        state.set_role(_ALICE, "demo", "owner")
    request = _request(platform, _session(platform, _OWNER), _REMOVE)
    assert request["deciding_role"] == "owner"
    # Without another owner, nobody but an administrator can act on it.
    with platform.registry.change() as state:
        state.remove_member(_ALICE, "demo")
    listed = platform.client.get("/v1/requests", headers=platform.console(_ADMIN)).json()
    assert [item["request"] for item in listed["requests"]] == [request["request"]]
    assert listed["requests"][0]["stale"] is True
    assert listed["requests"][0]["current"] == {
        "deciding_role": "administrator",
        "member_role": "researcher",
        "member_since": _since(platform, _BOB),
        "requester_since": _since(platform, _OWNER),
    }
    assert _decide(platform, _ADMIN, request["request"], "approve").status_code == 409
    denied = _decide(platform, _ADMIN, request["request"], "deny")
    assert denied.status_code == 200
    assert denied.json()["state"] == "denied"


def test_an_administrator_denies_but_does_not_approve_an_owners_request(
    platform: Platform,
) -> None:
    request = _request(platform, platform.console(_ALICE), _ROLE)
    (listed,) = _pending(platform, _ADMIN)
    assert (listed["request"], listed["decisions"]) == (request["request"], ["deny"])
    assert _decide(platform, _ADMIN, request["request"], "approve").status_code == 403
    assert _decide(platform, _ADMIN, request["request"], "deny").status_code == 200


def _pending(platform: Platform, subject: str) -> list[dict[str, Any]]:
    listed = platform.client.get("/v1/requests", headers=platform.console(subject))
    assert listed.status_code == 200, listed.text
    return listed.json()["requests"]  # type: ignore[no-any-return]


@pytest.mark.parametrize(
    ("change", "effects"),
    [
        (_ROLE, [f"Researcher {_id(_BOB)} becomes an owner of demo."]),
        (
            _REMOVE,
            [f"Researcher {_id(_BOB)} is removed from demo, and their session in it is revoked."],
        ),
        (_ALLOCATION, ["The inference allocation of demo changes from 5 to 9 USD."]),
        (_PROJECT, ["Project fresh is created with the requester as its owner."]),
        (
            {"kind": "member.invite", "project": "demo", "email": "carol@example.test"},
            [
                "An invitation to demo as a researcher is issued, which a person with the named"
                " verified email address can redeem once."
            ],
        ),
    ],
)
def test_the_list_shows_the_effects_of_each_request_as_submitted(
    platform: Platform, change: dict[str, Any], effects: list[str]
) -> None:
    request = _request(platform, platform.console(_ALICE), change)
    proposed = _propose(platform, platform.console(_ALICE), change).json()
    decider = _OWNER if _KINDS[change["kind"]] == "owner" else _ADMIN
    (listed,) = _pending(platform, decider)
    assert listed["request"] == request["request"]
    assert listed["effects"] == effects
    # The proposal and the decider's list read the same.
    assert proposed["effects"] == effects
    assert listed["decisions"] == ["approve", "deny"]


def test_the_list_keeps_the_effects_as_submitted_when_the_registry_changes(
    platform: Platform,
) -> None:
    request = _request(platform, platform.console(_ALICE), _ALLOCATION)
    changed = platform.client.post(
        "/v1/operations",
        json={"kind": "allocation.set", "project": "demo", "category": "inference", "amount": "70"},
        headers=platform.console(_ADMIN),
    )
    assert changed.status_code == 200, changed.text
    (listed,) = _pending(platform, _ADMIN)
    assert listed["request"] == request["request"]
    assert listed["effects"] == ["The inference allocation of demo changes from 5 to 9 USD."]
    # A stale request can only be denied, and shows what changed.
    assert listed["stale"] is True
    assert listed["current"]["allocated"] == "70"
    assert listed["decisions"] == ["deny"]


def test_the_list_names_an_agent_request_with_its_session_and_operation(
    platform: Platform,
) -> None:
    headers = _session(platform, _ALICE)
    operation = str(uuid.uuid4())
    _request(platform, headers, _ALLOCATION, operation_id=operation)
    (listed,) = _pending(platform, _ADMIN)
    session = platform.registry.session(_ALICE, "demo")
    assert session is not None
    assert (listed["requester"], listed["channel"], listed["session"], listed["operation_id"]) == (
        _id(_ALICE),
        "agent",
        session.id,
        operation,
    )


def test_a_withdrawn_request_leaves_the_list(platform: Platform) -> None:
    request = _request(platform, platform.console(_ALICE), _ALLOCATION)
    assert [item["request"] for item in _pending(platform, _ADMIN)] == [request["request"]]
    withdrawn = platform.client.post(
        "/v1/requests/withdrawals",
        json={"operation_id": str(uuid.uuid4()), "target_operation_id": request["operation_id"]},
        headers=platform.console(_ALICE),
    )
    assert withdrawn.status_code == 200, withdrawn.text
    assert _pending(platform, _ADMIN) == []


def test_an_invitation_request_names_its_address_to_its_decider_only(
    platform: Platform,
) -> None:
    invite = {"kind": "member.invite", "project": "demo", "email": "carol@example.test"}
    request = _request(platform, platform.console(_ALICE), invite)
    (owner,) = _pending(platform, _OWNER)
    assert owner["change"]["email"] == "carol@example.test"
    # The administrator may only deny the owners' request, and sees no address.
    (administrator,) = _pending(platform, _ADMIN)
    assert administrator["request"] == request["request"]
    assert administrator["decisions"] == ["deny"]
    assert "email" not in administrator["change"]
    assert administrator["change"]["email_bound"] is True
    assert "carol@example.test" not in json.dumps(administrator)


def test_an_orphaned_request_shows_no_address_to_the_administrator(platform: Platform) -> None:
    invite = {"kind": "member.invite", "project": "demo", "email": "carol@example.test"}
    request = _request(platform, platform.console(_ALICE), invite)
    # The only other owner leaves the owner role, so no owner can decide the request.
    demoted = platform.client.post(
        "/v1/operations",
        json={
            "kind": "role.set",
            "project": "demo",
            "researcher": _id(_OWNER),
            "role": "researcher",
        },
        headers=platform.console(_ADMIN),
    )
    assert demoted.status_code == 200, demoted.text
    (listed,) = _pending(platform, _ADMIN)
    assert (listed["request"], listed["stale"], listed["decisions"]) == (
        request["request"],
        True,
        ["deny"],
    )
    assert "carol@example.test" not in json.dumps(listed)
    assert _pending(platform, _OWNER) == []


def test_a_submission_in_the_values_mode_is_refused(tmp_path: Path) -> None:
    platform = _platform(tmp_path, managed=False)
    submitted = _submit(platform, platform.console(_ALICE), _ROLE)
    assert submitted.status_code == 403
    assert submitted.json() == {"error": "the registry follows the chart values"}
    assert platform.journal.entries()[-1]["outcome"] == "refused"


# Concurrency


def test_concurrent_decisions_on_one_request_apply_one(platform: Platform) -> None:
    request = _request(platform, platform.console(_ALICE), _ROLE)
    second = Requests(
        platform.registry,
        platform.journal,
        platform.operations,
        platform.ledger,
        _id,
        clock=lambda: platform.now,
    )
    start = Barrier(2)

    def decide(service: Requests, subject: str, decision: str) -> str:
        start.wait()
        try:
            body = DecisionBody.model_validate_json(json.dumps({"decision": decision}))
            signed_in = ConsoleUser(subject, auth_time=int(_NOW.timestamp()))
            return service.decide(signed_in, request["request"], body)[0].state
        except OperationRefusedError as refused:
            return str(refused.status)

    with ThreadPoolExecutor(2) as pool:
        futures = [
            pool.submit(decide, platform.requests, _OWNER, "approve"),
            pool.submit(decide, second, _ADMIN, "deny"),
        ]
        outcomes = sorted(future.result() for future in futures)
    assert outcomes in (["409", "applied"], ["409", "denied"])
    closing = [entry for entry in platform.journal.entries() if entry["request"] is not None]
    assert [entry["outcome"] for entry in closing if entry["outcome"] != "refused"] in (
        ["applied"],
        ["denied"],
    )


def test_concurrent_submissions_keep_the_session_limit(platform: Platform) -> None:
    _session(platform, _ALICE)
    changes = (_INVITE, _REMOVE, _ALLOCATION)
    for change in changes:
        assert _propose(platform, platform.researcher(_ALICE, "demo"), change).status_code == 200
    second = Requests(
        platform.registry,
        platform.journal,
        platform.operations,
        platform.ledger,
        _id,
        RequestLimits(per_session=2, per_requester=3),
        clock=lambda: platform.now,
    )
    start = Barrier(len(changes))

    def submit(service: Requests, index: int) -> str:
        body = SubmissionBody.model_validate_json(
            json.dumps(
                {
                    "project_id": "demo",
                    "operation_id": f"operation-{index}",
                    "change": changes[index],
                }
            )
        )
        start.wait()
        try:
            return service.submit(Researcher(_ALICE, "demo"), body).state
        except OperationRefusedError as refused:
            return str(refused.status)

    with ThreadPoolExecutor(len(changes)) as pool:
        futures = [
            pool.submit(submit, platform.requests if index % 2 else second, index)
            for index in range(len(changes))
        ]
        outcomes = sorted(future.result() for future in futures)
    assert outcomes == ["429", "waiting", "waiting"]


def _markers(platform: Platform) -> dict[str, int]:
    with platform.registry.change() as state:
        return dict(
            state.connection.execute(
                "SELECT kind, count(*) FROM platform_request WHERE kind != 'request' GROUP BY kind"
            ).fetchall()
        )


def _since(platform: Platform, subject: str, project: str = "demo") -> int | None:
    with platform.registry.change() as state:
        return state.member_since(subject, project)
