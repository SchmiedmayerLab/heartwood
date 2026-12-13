# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""Projects and sessions through the platform console: list, launch, open, stop and delete.

The browser is curl in a probe pod of the sessions namespace, as in
``test_console_sign_in.py``. The first researcher launches a session in demo, deleting
a session left there first, and the second researcher, a member of demo
without the administrator role, is the other member; an administrator may stop another
person's session. The third researcher is a member of no project of the gateways
overlay and enables the control destination in a project created through the console.
"""

from __future__ import annotations

import json
import time
import uuid
from collections.abc import Iterator
from typing import Any
from urllib.parse import parse_qs, urlsplit

import console
import pytest
from console import CONSOLE
from hub import Browser, enable_mcp_service, wait_for_gateway
from identity import (
    CONTROL,
    FIRST,
    SECOND,
    SESSIONS,
    load_researcher_identifiers,
    probe,
    request,
    researcher,
)
from kube import Cluster
from test_console_sign_in import _served
from test_platform_operations import THIRD, _console_token, _redeem

from heartwood.schemas.platform_administration import AdministeredProject, PlatformAdministration
from heartwood.schemas.platform_projection import PlatformProjection


@pytest.fixture(scope="module")
def pod(cluster: Cluster, probe_image: str) -> Iterator[str]:
    result = cluster.kubectl(
        "get", "--namespace=heartwood-platform", "deployment", "heartwood-console"
    )
    if result.returncode:
        pytest.skip("the chart was installed without the console")
    load_researcher_identifiers(cluster)
    with probe(cluster, "hw-console-sessions-probe", probe_image) as name:
        yield name


def _projects(browser: Browser) -> PlatformProjection:
    status, headers, text = console.fetch(browser, f"{CONSOLE}/api/projects")
    assert status == 200, text[:300]
    assert headers["cache-control"] == ["no-store"]
    return PlatformProjection.model_validate_json(text)


def _project(browser: Browser, name: str) -> dict[str, Any]:
    for project in _projects(browser).model_dump(mode="json")["projects"]:
        if project["project_id"] == name:
            assert isinstance(project, dict)
            return project
    raise AssertionError(f"{name} is not among the projects")


def _offer(project: dict[str, Any], kind: str) -> dict[str, Any]:
    for offer in project["operations"]:
        if offer["operation"]["kind"] == kind:
            operation = offer["operation"]
            assert isinstance(operation, dict)
            return operation
    raise AssertionError(f"{kind} is not offered: {project['operations']}")


def _send(browser: Browser, operation: dict[str, Any]) -> dict[str, Any]:
    status, answer = console.change(
        browser, "/api/operations", operation, csrf=console.csrf(browser)
    )
    assert status == 200, answer
    return answer


def _administered(browser: Browser, project: str) -> AdministeredProject:
    status, headers, text = console.fetch(browser, f"{CONSOLE}/api/administration")
    assert status == 200, status
    assert headers["cache-control"] == ["no-store"]
    document = PlatformAdministration.model_validate_json(text)
    return next(item for item in document.projects if item.project_id == project)


def _review_and_send(browser: Browser, operation: dict[str, Any]) -> dict[str, Any]:
    status, proposal = console.change(
        browser, "/api/operations/proposals", operation, csrf=console.csrf(browser)
    )
    assert status == 200, status
    assert proposal["operation"] == operation
    assert proposal["effects"]
    return _send(browser, proposal["operation"])


def _signed_in(cluster: Cluster, pod: str, username: str) -> Browser:
    browser = Browser(cluster, pod, username)
    _served(browser)
    console.sign_in(browser)
    return browser


def _pod_exists(cluster: Cluster, session: str) -> bool:
    result = cluster.kubectl("get", f"--namespace={SESSIONS}", "pod", f"hw-gw-{session}")
    return result.returncode == 0


def test_a_non_member_sees_no_project_and_cannot_launch(cluster: Cluster, pod: str) -> None:
    browser = _signed_in(cluster, pod, "researcher-three")
    assert _projects(browser).projects == ()
    status, answer = console.change(
        browser,
        "/api/operations",
        {"kind": "session.launch", "project": "demo"},
        csrf=console.csrf(browser),
    )
    assert (status, answer) == (403, {"error": "not a member of the project"})


def test_a_member_launches_in_a_registry_only_project(cluster: Cluster, pod: str) -> None:
    administrator = _signed_in(cluster, pod, "researcher-one")
    project = f"registry-{uuid.uuid4().hex[:8]}"
    create = {
        "kind": "project.create",
        "project": project,
        "billing_attribution_ref": "synthetic-billing",
        "policy_ref": "synthetic-policy",
    }
    allocate = {
        "kind": "allocation.set",
        "project": project,
        "category": "inference",
        "amount": "10",
    }
    for operation in (create, allocate):
        status, proposal = console.change(
            administrator, "/api/operations/proposals", operation, csrf=console.csrf(administrator)
        )
        assert status == 200, proposal
        assert proposal["operation"] == operation
        assert proposal["effects"]
        _send(administrator, proposal["operation"])

    username = "researcher-three"
    status, invitation = request(
        cluster,
        pod,
        "POST",
        f"{CONTROL}/v1/operations",
        _console_token(cluster, pod),
        {"kind": "member.invite", "project": project, "email": f"{username}@example.invalid"},
    )
    assert status == 200
    status, _ = _redeem(
        cluster, pod, _console_token(cluster, pod, username), invitation["invitation"]["code"]
    )
    assert status == 200

    try:
        member = _signed_in(cluster, pod, username)
        session_id = _send(member, _offer(_project(member, project), "session.launch"))["session"]
        try:
            deadline = time.monotonic() + 600
            while True:
                current = _project(member, project)["session"]
                assert current is not None
                assert current["session_id"] == session_id
                if current["state"] == "running":
                    break
                assert current["state"] == "starting", current
                assert time.monotonic() < deadline, "the registry-only gateway did not start"
                time.sleep(2)
            assert _pod_exists(cluster, session_id)
            origin = current["origin"]
            assert origin == f"https://{session_id}.sessions.heartwood.test"
            wait_for_gateway(member, origin, timeout=240)
            capability = member.launch(origin)

            def api(method: str, path: str, body: dict[str, Any]) -> tuple[int, Any]:
                return member.api(origin, method, path, capability, body)

            # The gateway exchanges the fresh sign-in for its own control service token.
            tested = enable_mcp_service(
                api, "control", CONTROL, ("submit_platform_change", "withdraw_platform_change")
            )
            operations = tested["operations"]
            assert operations is not None
            assert operations["status"] == "available", operations
            assert {item["tool"]: item["consistent"] for item in operations["operations"]} == {
                "submit_platform_change": True,
                "get_platform_change": True,
                "withdraw_platform_change": True,
                "propose_platform_change": True,
            }
            # The administrator stops another member using the complete offered operation.
            admin_project = _administered(administrator, project)
            (target,) = admin_project.members
            assert target.researcher == researcher(THIRD)
            assert target.session is True
            assert target.offers is not None
            stop, delete = (offer.operation for offer in target.offers)
            assert stop.kind == "session.stop"
            assert delete.kind == "session.delete"
            assert stop.researcher == delete.researcher == target.researcher
            console.sign_in(administrator, fresh=True)
            _send(administrator, stop.model_dump(mode="json"))
            deadline = time.monotonic() + 120
            while _project(member, project)["session"]["state"] != "stopped":
                assert time.monotonic() < deadline, "the administrator's stop did not finish"
                time.sleep(2)
        finally:
            _send(member, _offer(_project(member, project), "session.delete"))
    finally:
        # A subsequent run must still start with this researcher outside every project.
        status, removed = request(
            cluster,
            pod,
            "POST",
            f"{CONTROL}/v1/operations",
            _console_token(cluster, pod),
            {"kind": "member.remove", "project": project, "researcher": researcher(THIRD)},
        )
        assert status == 200, removed
        assert removed["revoked"] is True, removed


def test_an_owner_manages_a_named_invitation_and_the_member_through_the_console(
    cluster: Cluster, pod: str
) -> None:
    administrator = _signed_in(cluster, pod, "researcher-one")
    project = f"members-{uuid.uuid4().hex[:8]}"
    _review_and_send(
        administrator,
        {
            "kind": "project.create",
            "project": project,
            "billing_attribution_ref": "synthetic-billing",
            "policy_ref": "synthetic-policy",
        },
    )
    issued = _review_and_send(
        administrator,
        {
            "kind": "member.invite",
            "project": project,
            "email": "researcher-two@example.invalid",
            "role": "owner",
        },
    )["invitation"]
    owner_token = _console_token(cluster, pod, "researcher-two")
    assert _redeem(cluster, pod, owner_token, issued["code"])[0] == 200

    try:
        owner = _signed_in(cluster, pod, "researcher-two")
        invited = _review_and_send(
            owner,
            {
                "kind": "member.invite",
                "project": project,
                "email": "researcher-three@example.invalid",
                "role": "researcher",
            },
        )["invitation"]
        (listed,) = _administered(owner, project).invitations
        assert listed.id == invited["id"]
        assert listed.inviter == researcher(SECOND)
        assert listed.allow_replace is True
        (listed_by_admin,) = _administered(administrator, project).invitations
        assert listed_by_admin.allow_replace is False

        replaced = _review_and_send(
            owner, {"kind": "invitation.replace", "project": project, "invitation": listed.id}
        )["invitation"]
        assert replaced["id"] == invited["id"]
        assert replaced["expires_at"] == invited["expires_at"]
        recipient = _console_token(cluster, pod, "researcher-three")
        assert _redeem(cluster, pod, recipient, invited["code"])[0] == 404
        assert _redeem(cluster, pod, recipient, replaced["code"])[0] == 200
        assert _administered(owner, project).invitations == ()

        target = researcher(THIRD)
        assert any(
            member.researcher == target and member.role == "researcher"
            for member in _administered(owner, project).members
        )
        _review_and_send(
            owner, {"kind": "role.set", "project": project, "researcher": target, "role": "owner"}
        )
        assert any(
            member.researcher == target and member.role == "owner"
            for member in _administered(owner, project).members
        )
        _review_and_send(owner, {"kind": "member.remove", "project": project, "researcher": target})
        assert all(member.researcher != target for member in _administered(owner, project).members)
    finally:
        console.sign_in(administrator, fresh=True)
        for member in _administered(administrator, project).members:
            _send(
                administrator,
                {"kind": "member.remove", "project": project, "researcher": member.researcher},
            )


def test_a_session_launches_opens_stops_and_is_deleted_through_the_console(
    cluster: Cluster, pod: str
) -> None:
    browser = _signed_in(cluster, pod, "researcher-one")
    demo = _project(browser, "demo")
    if demo["session"] is not None:
        _send(browser, _offer(demo, "session.delete"))
        demo = _project(browser, "demo")
    assert demo["session"] is None
    launch = _offer(demo, "session.launch")
    assert launch == {"kind": "session.launch", "project": "demo"}

    answer = _send(browser, launch)
    session = answer["session"]

    # The launch answers before the gateway is ready, and the console follows its start; a
    # gateway that is ready before the first poll shows no step.
    seen: list[tuple[str, int | None]] = []
    deadline = time.monotonic() + 600
    while True:
        current = _project(browser, "demo")["session"]
        assert current is not None
        assert current["session_id"] == session
        step = None if current["startup"] is None else current["startup"]["step"]
        if not seen or seen[-1] != (current["state"], step):
            seen.append((current["state"], step))
        if current["state"] == "running":
            break
        assert current["state"] == "starting", seen
        assert time.monotonic() < deadline, f"the session did not run within 600 s: {seen}"
        time.sleep(2)
    assert all(state == "starting" for state, _ in seen[:-1]), seen
    steps = [step for state, step in seen if state == "starting" and step is not None]
    assert steps == sorted(steps)
    running = _project(browser, "demo")
    assert [offer["operation"]["kind"] for offer in running["operations"]] == [
        "session.stop",
        "session.delete",
    ]

    # The origin opens the session, and the gateway signs the researcher in through the
    # Keycloak session of the console sign-in, without input.
    origin = running["session"]["origin"]
    assert origin == f"https://{session}.sessions.heartwood.test"
    deadline = time.monotonic() + 240
    while True:
        try:
            status, location, _ = browser.get(f"{origin}/")
        except AssertionError:
            status = 0
        if status in {302, 303, 307}:
            break
        assert time.monotonic() < deadline, "the route did not serve the session host"
        time.sleep(3)
    status, location, _ = browser.get(location)
    assert status in {302, 303, 307}, status
    assert parse_qs(urlsplit(location).query)["redirect_uri"] == [f"{origin}/oauth_callback"]
    status, callback, _ = browser.get(location)
    assert status == 302, "Keycloak asked for input"
    status, opened, _ = browser.get(callback, "--header", "Sec-Fetch-Site: cross-site")
    assert status in {302, 303}, status
    assert "launch" in parse_qs(urlsplit(opened).fragment)

    # Another member of demo sees neither the session nor may change it.
    other = _signed_in(cluster, pod, "researcher-two")
    theirs = _project(other, "demo")["session"]
    assert theirs is None or theirs["session_id"] != session
    assert session not in json.dumps(_projects(other).model_dump(mode="json"))
    for kind in ("session.stop", "session.delete"):
        forged = {"kind": kind, "project": "demo", "researcher": researcher(FIRST)}
        status, refused = console.change(other, "/api/operations", forged, csrf=console.csrf(other))
        assert (status, refused) == (403, {"error": "the session belongs to another researcher"})
    assert _project(browser, "demo")["session"]["state"] == "running"

    _send(browser, _offer(running, "session.stop"))
    stopped = _project(browser, "demo")
    assert stopped["session"]["state"] in {"stopping", "stopped"}
    deadline = time.monotonic() + 120
    while stopped["session"]["state"] != "stopped":
        assert time.monotonic() < deadline, stopped["session"]
        time.sleep(2)
        stopped = _project(browser, "demo")
    assert not _pod_exists(cluster, session)
    assert [offer["operation"]["kind"] for offer in stopped["operations"]] == [
        "session.launch",
        "session.delete",
    ]

    _send(browser, _offer(stopped, "session.delete"))
    deleted = _project(browser, "demo")
    assert deleted["session"] is None
    claim = cluster.kubectl(
        "get", f"--namespace={SESSIONS}", "persistentvolumeclaim", f"hw-home-{session}"
    )
    assert claim.returncode != 0
