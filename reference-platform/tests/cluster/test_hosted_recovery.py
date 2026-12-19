# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""Recovery of a hosted session and rotation of its project client secret.

The tests run in order and share the first researcher's session of project other, which
the control service launches with a console token. The gateway pod fails and the control
service restarts, and each time the session continues from its retained state. An
operator rotates the project's client secret: Keycloak refuses the previous secret, and
the next launch uses the new one. Deleting the session removes its objects and its
redirect URI.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any
from urllib.parse import quote

import pytest
from browser import Browser, Server, poll
from identity import (
    CONTROL,
    KEYCLOAK,
    PLATFORM,
    SESSIONS,
    console_token,
    curl,
    exchange,
    probe,
    request,
    secret,
    sign_in,
)
from kube import Cluster


@pytest.fixture(scope="module")
def server(cluster: Cluster, probe_image: str) -> Iterator[Server]:
    with probe(cluster, "hw-recovery-browser", probe_image) as pod:
        state = Server(Browser(cluster, pod, "researcher-one"), "other")
        try:
            state.start()
            assert _planning(state) == "available"
            status, created = state.api("POST", "/sessions", {"title": "Recovery"})
            assert status == 201, created
            state.conversation = created["session_id"]
            yield state
        finally:
            state.remove()


def _sessions(server: Server) -> list[str]:
    status, sessions = server.api("GET", "/sessions")
    assert status == 200, sessions
    return [item["session_id"] for item in sessions["sessions"]]


def _planning(server: Server) -> str:
    status, projection = server.api("POST", "/project/planning/refresh")
    assert status == 200, projection
    estimates = projection["services"]["estimates"]
    assert isinstance(estimates, str)
    return estimates


def _state(server: Server) -> str | None:
    """The state of the session in the control service's projection of the researcher."""
    browser = server.browser
    token = console_token(browser.cluster, browser.pod, browser.username)
    status, projection = request(
        browser.cluster, browser.pod, "GET", f"{CONTROL}/v1/projects", token
    )
    assert status == 200, projection
    (project,) = [item for item in projection["projects"] if item["project_id"] == server.project]
    session: dict[str, Any] | None = project["session"]
    if session is None:
        return None
    assert session["session_id"] == server.session
    return str(session["state"])


def _relaunch(server: Server) -> None:
    """Launch again and check that the session and its conversation continue."""
    session = server.session
    server.start()
    assert server.session == session
    assert server.conversation in _sessions(server)
    assert _planning(server) == "available"


def test_a_failed_gateway_pod_restarts_with_its_retained_state(server: Server) -> None:
    cluster = server.browser.cluster
    result = cluster.kubectl(
        "delete", f"--namespace={SESSIONS}", "pod", server.name, "--grace-period=0", "--force"
    )
    assert result.returncode == 0, result.stderr
    # The gateway pod has no controller, so nothing restarts it before the next launch.
    poll("the projection showing the stopped session", lambda: _state(server) == "stopped")
    _relaunch(server)
    claim = cluster.kubectl(
        "get", f"--namespace={SESSIONS}", "persistentvolumeclaim", f"hw-home-{server.session}"
    )
    assert claim.returncode == 0, claim.stderr


def test_a_control_service_restart_keeps_the_session(server: Server) -> None:
    cluster = server.browser.cluster
    before = server.uid()
    deleted = cluster.kubectl(
        "delete", f"--namespace={PLATFORM}", "pod", "heartwood-control-0", "--wait"
    )
    assert deleted.returncode == 0, deleted.stderr
    ready = cluster.kubectl(
        "wait",
        f"--namespace={PLATFORM}",
        "--for=condition=Ready",
        "pod/heartwood-control-0",
        "--timeout=300s",
    )
    assert ready.returncode == 0, ready.stderr
    # The gateway kept running and the researcher's sign-in.
    assert server.uid() == before
    assert server.conversation in _sessions(server)
    # The registry on the service's volume returns the same session.
    server.stop()
    _relaunch(server)


def _operator_token(cluster: Cluster) -> str:
    return _account_token(cluster, "heartwood-operator")


def _account_token(cluster: Cluster, account: str) -> str:
    result = cluster.kubectl(
        "create", "token", account, f"--namespace={PLATFORM}", "--audience=heartwood-control"
    )
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


def _client_secret(cluster: Cluster, name: str) -> str:
    return secret(cluster, SESSIONS, name, "keycloak-client-secret")


def test_an_operator_rotates_the_project_client_secret(server: Server) -> None:
    cluster, pod = server.browser.cluster, server.browser.pod
    previous = _client_secret(cluster, server.name)
    rotate = f"{CONTROL}/v1/projects/other/client-secret"
    # A researcher's console token and the console's own account are no operator.
    for token in (console_token(cluster, pod), _account_token(cluster, "heartwood-console")):
        status, _ = request(cluster, pod, "POST", rotate, token)
        assert status == 401
    status, answer = request(cluster, pod, "POST", rotate, _operator_token(cluster))
    assert status == 200, answer
    assert server.session in answer["sessions"]
    current = _client_secret(cluster, server.name)
    rotated = current != previous
    assert rotated, "the project client secret was not rotated"
    # Keycloak refuses the previous secret after the rotation.
    tokens = sign_in(
        cluster,
        pod,
        username="researcher-one",
        client_id="hw-proj-other",
        client_secret=current,
        redirect_uri=f"{server.origin}/oauth_callback",
    )
    for client_secret, expected in ((previous, 401), (current, 200)):
        status, _ = exchange(
            cluster,
            pod,
            client_id="hw-proj-other",
            client_secret=client_secret,
            subject_token=tokens["access_token"],
            service="control",
            audience="heartwood-control",
        )
        assert status == expected


def test_the_next_launch_uses_the_rotated_secret(server: Server) -> None:
    server.stop()
    _relaunch(server)


def _redirect_uri_is_registered(server: Server, uri: str) -> bool:
    """Ask Keycloak's authorization endpoint, which refuses an unregistered URI."""
    url = (
        f"{KEYCLOAK}/realms/heartwood/protocol/openid-connect/auth?response_type=code"
        f"&scope=openid&client_id=hw-proj-{server.project}&redirect_uri={quote(uri, safe='')}"
    )
    output = curl(
        server.browser.cluster,
        server.browser.pod,
        "--output",
        "/dev/null",
        "--write-out",
        "%{http_code}",
        url,
    )
    assert output in {"200", "400"}, output
    return output == "200"


def test_deleting_the_session_removes_its_objects_and_redirect_uri(server: Server) -> None:
    cluster = server.browser.cluster
    redirect = f"{server.origin}/oauth_callback"
    assert _redirect_uri_is_registered(server, redirect)
    # The removal waits until the pod, the Secret, the claim and the namespace are gone.
    server.remove()
    assert (
        cluster.kubectl("get", f"--namespace={SESSIONS}", "serviceaccount", server.name).returncode
        != 0
    )
    assert not _redirect_uri_is_registered(server, redirect)
    assert _state(server) is None
