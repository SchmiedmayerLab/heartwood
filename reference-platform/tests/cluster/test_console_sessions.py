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
person's session. The fourth researcher starts without a project and joins a registry-only
project by invitation.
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
from browser import DOMAIN, Browser, Server, enable_mcp_service, poll
from console import CONSOLE
from identity import (
    CONTROL,
    FIRST,
    FOURTH,
    SECOND,
    SESSIONS,
    THIRD,
    console_token,
    load_researcher_identifiers,
    probe,
    researcher,
    reviewed_operation,
)
from kube import Cluster
from test_console_sign_in import _served
from test_platform_operations import _redeem

from heartwood.schemas.platform_administration import AdministeredProject, PlatformAdministration
from heartwood.schemas.platform_projection import PlatformProjection


@pytest.fixture(scope="module")
def pod(cluster: Cluster, probe_image: str) -> Iterator[str]:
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
            return {"operation": operation, "proposal_sha256": offer["proposal_sha256"]}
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
    return _send(browser, console.review(browser, operation))


def _administer(browser: Browser, operation: dict[str, Any]) -> dict[str, Any]:
    """Review and send a change that only the administrator role allows.

    The administrator signs in again first, so the review and the change fall within the
    recent sign-in bound of 60 seconds of values-fixtures.yaml.
    """
    console.sign_in(browser, fresh=True)
    return _review_and_send(browser, operation)


def _signed_in(cluster: Cluster, pod: str, username: str) -> Browser:
    browser = Browser(cluster, pod, username)
    _served(browser)
    console.sign_in(browser)
    return browser


def _pod_exists(cluster: Cluster, session: str) -> bool:
    result = cluster.kubectl("get", f"--namespace={SESSIONS}", "pod", f"hw-gw-{session}")
    return result.returncode == 0


def test_a_non_member_sees_no_project_and_cannot_launch(cluster: Cluster, pod: str) -> None:
    browser = _signed_in(cluster, pod, "researcher-four")
    assert _projects(browser).projects == ()
    status, answer = console.change(
        browser,
        "/api/operations",
        {"operation": {"kind": "session.launch", "project": "demo"}, "proposal_sha256": "0" * 64},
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
        _administer(administrator, operation)

    username = "researcher-four"
    status, invitation = reviewed_operation(
        cluster,
        pod,
        console_token(cluster, pod),
        {
            "kind": "member.invite",
            "role": "researcher",
            "project": project,
            "email": f"{username}@example.invalid",
        },
    )
    assert status == 200
    member = _signed_in(cluster, pod, username)
    assert _projects(member).projects == ()
    status, redemption = console.change(
        member,
        "/api/invitations/redemption",
        {"code": invitation["invitation"]["code"]},
        csrf=console.csrf(member),
    )
    assert status == 200

    try:
        assert redemption["project"] == project
        assert redemption["role"] == "researcher"
        _, answer = console.submit_launch(
            member, _offer(_project(member, project), "session.launch")
        )

        def running() -> dict[str, Any] | None:
            current = _project(member, project)["session"]
            if current is None:
                return None
            if answer is not None:
                assert current["session_id"] == answer["session"]
            elif current["state"] == "stopped":
                # The registry row can exist before provisioning records the gateway pod.
                return None
            assert current["state"] in {"starting", "running"}, current
            return current if current["state"] == "running" else None

        current = poll("the registry-only gateway running", running, timeout=900)
        session_id, origin = current["session_id"], current["origin"]
        assert _pod_exists(cluster, session_id)
        assert origin == f"https://{session_id}.{DOMAIN}"
        server = Server(member, project, session=session_id, origin=origin)
        server.wait_served()
        server.capability = member.launch(origin)

        # The gateway exchanges the fresh sign-in for its own control service token.
        tested = enable_mcp_service(
            server.api,
            "control",
            CONTROL,
            ("submit_platform_change", "withdraw_platform_change"),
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

        admin_project = _administered(administrator, project)
        (target,) = admin_project.members
        assert target.researcher == researcher(FOURTH)
        assert target.session is True
        assert target.offers is not None
        stop, delete = (offer.operation for offer in target.offers)
        assert stop.kind == "session.stop"
        assert delete.kind == "session.delete"
        assert stop.researcher == delete.researcher == target.researcher
        console.sign_in(administrator, fresh=True)
        _send(administrator, target.offers[0].model_dump(mode="json", exclude={"effects"}))
        poll(
            "the administrator's stop",
            lambda: _project(member, project)["session"]["state"] == "stopped",
            timeout=120,
        )
    finally:
        # Removing this project's test membership also revokes its session, including a
        # launch that failed or has yet to finish.
        status, removed = reviewed_operation(
            cluster,
            pod,
            console_token(cluster, pod),
            {"kind": "member.remove", "project": project, "researcher": researcher(FOURTH)},
        )
        assert status == 200, removed
        assert removed["revoked"] is True, removed


def test_an_owner_manages_a_named_invitation_and_the_member_through_the_console(
    cluster: Cluster, pod: str
) -> None:
    administrator = _signed_in(cluster, pod, "researcher-one")
    project = f"members-{uuid.uuid4().hex[:8]}"
    _administer(
        administrator,
        {
            "kind": "project.create",
            "project": project,
            "billing_attribution_ref": "synthetic-billing",
            "policy_ref": "synthetic-policy",
        },
    )
    issued = _administer(
        administrator,
        {
            "kind": "member.invite",
            "project": project,
            "email": "researcher-two@example.invalid",
            "role": "owner",
        },
    )["invitation"]
    owner_token = console_token(cluster, pod, "researcher-two")
    redeemed = _redeem(cluster, pod, owner_token, issued["code"])[0]
    assert redeemed == 200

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
        recipient = console_token(cluster, pod, "researcher-three")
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
        for member in _administered(administrator, project).members:
            _administer(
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
    assert launch["operation"] == {"kind": "session.launch", "project": "demo"}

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
        status, refused = console.change(
            other,
            "/api/operations",
            {"operation": forged, "proposal_sha256": "0" * 64},
            csrf=console.csrf(other),
        )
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


def test_a_malformed_project_is_refused_through_the_console(cluster: Cluster, pod: str) -> None:
    browser = _signed_in(cluster, pod, "researcher-one")
    confirmation = console.review(browser, {"kind": "session.launch", "project": "demo"})
    csrf = console.csrf(browser)
    for project in ("../other", "Demo", "demo%2F", "demo/x", "", "other"):
        status, answer = console.change(
            browser,
            "/api/operations",
            {**confirmation, "operation": {**confirmation["operation"], "project": project}},
            csrf=csrf,
        )
        # A well-formed other project reaches the digest check.
        assert status == (409 if project == "other" else 422), (project, answer)
