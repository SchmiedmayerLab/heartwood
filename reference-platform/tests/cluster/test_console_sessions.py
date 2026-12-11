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
person's session. The fourth researcher is a member of no project.
"""

from __future__ import annotations

import json
import time
from collections.abc import Iterator
from typing import Any
from urllib.parse import parse_qs, urlsplit

import console
import pytest
from browser import Browser
from console import CONSOLE
from identity import FIRST, SESSIONS, load_researcher_identifiers, probe, researcher
from kube import Cluster
from test_console_sign_in import _served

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
            return operation
    raise AssertionError(f"{kind} is not offered: {project['operations']}")


def _send(browser: Browser, operation: dict[str, Any]) -> dict[str, Any]:
    status, answer = console.change(
        browser, "/api/operations", operation, csrf=console.csrf(browser)
    )
    assert status == 200, answer
    return answer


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
        {"kind": "session.launch", "project": "demo"},
        csrf=console.csrf(browser),
    )
    assert (status, answer) == (403, {"error": "not a member of the project"})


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


def test_a_malformed_project_is_refused_through_the_console(cluster: Cluster, pod: str) -> None:
    browser = _signed_in(cluster, pod, "researcher-one")
    for project in ("../other", "Demo", "demo%2F", "demo/x", ""):
        status, answer = console.change(
            browser,
            "/api/operations",
            {"kind": "session.launch", "project": project},
            csrf=console.csrf(browser),
        )
        assert status == 422, (project, answer)
