# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""The platform console behind the Gateway: sign-in, CSRF, authorization, the sign-in bound.

The browser is curl in a probe pod of the sessions namespace, whose DNS sends the
console's host to the Gateway's data plane. The gateways overlay sets the recent sign-in
bound to 60 seconds. The test of the gateways' re-check after a console sign-out is in
``test_hosted_gateways.py``, which launches a session.
"""

from __future__ import annotations

import json
import time
from collections.abc import Iterator
from typing import Any

import console
import pytest
from console import CONSOLE
from hub import Browser
from identity import (
    CONTROL,
    FIRST,
    PLATFORM,
    device_sign_in,
    load_researcher_identifiers,
    probe,
    request,
    researcher,
)
from kube import Cluster
from test_platform_operations import _console_token

_ACCOUNT = f"system:serviceaccount:{PLATFORM}:heartwood-console"
# An administrator change; no test of the stage depends on demo's compute budget.
_ALLOCATION = {"kind": "allocation.set", "project": "demo", "category": "compute", "amount": "50"}


def _bound(cluster: Cluster) -> int:
    result = cluster.kubectl(
        "get", f"--namespace={PLATFORM}", "configmap", "heartwood-control", "--output=json"
    )
    assert result.returncode == 0, result.stderr
    configuration = json.loads(json.loads(result.stdout)["data"]["configuration.json"])
    bound = configuration["recent_sign_in_seconds"]
    assert isinstance(bound, int)
    return bound


@pytest.fixture(scope="module")
def pod(cluster: Cluster, probe_image: str) -> Iterator[str]:
    result = cluster.kubectl("get", f"--namespace={PLATFORM}", "deployment", "heartwood-console")
    if result.returncode:
        pytest.skip("the chart was installed without the console")
    ready = cluster.kubectl(
        "rollout", "status", f"--namespace={PLATFORM}", "deployment/heartwood-console"
    )
    assert ready.returncode == 0, ready.stderr
    load_researcher_identifiers(cluster)
    with probe(cluster, "hw-console-probe", probe_image) as name:
        yield name


def _served(browser: Browser) -> None:
    """Wait until the data plane routes the console's host to the console."""
    deadline = time.monotonic() + 240
    while True:
        try:
            status, _, _ = console.fetch(browser, f"{CONSOLE}/healthz")
        except AssertionError:
            status = 0
        if status == 200:
            return
        assert time.monotonic() < deadline, "the console's route did not serve within 240 s"
        time.sleep(3)


def _attributes(header: str) -> list[str]:
    return [item.strip() for item in header.split(";")[1:]]


def test_the_console_sets_host_only_cookies_and_its_security_headers(
    cluster: Cluster, pod: str
) -> None:
    browser = Browser(cluster, pod, "researcher-one")
    _served(browser)
    status, headers, _ = console.fetch(browser, f"{CONSOLE}/")
    assert status == 200
    assert headers["content-security-policy"] == [
        "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
    ]
    assert headers["x-frame-options"] == ["DENY"]
    assert headers["x-content-type-options"] == ["nosniff"]
    assert headers["referrer-policy"] == ["no-referrer"]
    # The document carries no data and sets no cookie; the page asks for the session.
    assert "set-cookie" not in headers
    assert console.session(browser)[0] == 401
    started, finished = console.sign_in(browser)
    (transaction,) = started["set-cookie"]
    assert transaction.startswith("__Host-heartwood-console-sign-in=")
    assert _attributes(transaction) == [
        "Path=/",
        "HttpOnly",
        "Secure",
        "SameSite=Lax",
        "Max-Age=600",
    ]
    assert started["cache-control"] == ["no-store"]
    cookies = {header.partition("=")[0]: header for header in finished["set-cookie"]}
    assert _attributes(cookies["__Host-heartwood-console"]) == [
        "Path=/",
        "HttpOnly",
        "Secure",
        "SameSite=Strict",
    ]
    assert "Max-Age=0" in cookies["__Host-heartwood-console-sign-in"]
    status, answer = console.session(browser)
    assert status == 200
    assert set(answer) == {"name", "csrf_token"}


def test_a_change_without_the_csrf_protection_is_refused(cluster: Cluster, pod: str) -> None:
    browser = Browser(cluster, pod, "researcher-one")
    _served(browser)
    console.sign_in(browser)
    token = console.csrf(browser)
    body = {"kind": "session.stop", "project": "demo"}
    for arguments, status in (
        ({"csrf": None}, 403),
        ({"csrf": "wrong"}, 403),
        ({"csrf": token, "origin": "https://abc.sessions.heartwood.test"}, 403),
        ({"csrf": token, "origin": None}, 403),
        ({"csrf": token, "content_type": "text/plain"}, 415),
    ):
        refused, answer = console.change(browser, "/api/operations", body, **arguments)
        assert refused == status, (arguments, answer)


def test_a_non_member_is_refused_at_the_control_service(cluster: Cluster, pod: str) -> None:
    browser = Browser(cluster, pod, "researcher-two")
    _served(browser)
    console.sign_in(browser)
    token = console.csrf(browser)
    # The second researcher is no member of brief; the console forwards, and the control
    # service refuses.
    status, answer = console.change(
        browser, "/api/operations", {"kind": "session.launch", "project": "brief"}, csrf=token
    )
    assert (status, answer) == (403, {"error": "not a member of the project"})
    # A forged console request that names another researcher's session.
    forged = {"kind": "session.stop", "project": "demo", "researcher": researcher(FIRST)}
    status, answer = console.change(browser, "/api/operations", forged, csrf=token)
    assert (status, answer) == (403, {"error": "the session belongs to another researcher"})
    # The same forged request with a console token sent to the control service directly.
    status, answer = request(
        cluster,
        pod,
        "POST",
        f"{CONTROL}/v1/operations",
        _console_token(cluster, pod, "researcher-two"),
        forged,
    )
    assert (status, answer) == (403, {"error": "the session belongs to another researcher"})


def test_an_old_sign_in_is_refused_until_a_fresh_one(cluster: Cluster, pod: str) -> None:
    bound = _bound(cluster)
    browser = Browser(cluster, pod, "researcher-one")
    _served(browser)
    console.sign_in(browser)
    status, answer = console.change(
        browser, "/api/operations", _ALLOCATION, csrf=console.csrf(browser)
    )
    assert status == 200, answer
    time.sleep(bound + 2)
    status, answer = console.change(
        browser, "/api/operations", _ALLOCATION, csrf=console.csrf(browser)
    )
    assert status == 403, answer
    assert answer["code"] == "sign-in-not-recent"
    assert answer["sign_in_url"] == f"{CONSOLE}/oauth/sign-in?fresh=1"
    status, answer = console.change(
        browser, "/api/requests/0/decision", {"decision": "deny"}, csrf=console.csrf(browser)
    )
    assert status == 403, answer
    assert answer["code"] == "sign-in-not-recent"
    # The fresh sign-in shows the password form within the live Keycloak session.
    status, started, _ = console.fetch(browser, f"{CONSOLE}/oauth/sign-in?fresh=1")
    assert status == 302
    status, _, page = browser.get(started["location"][0])
    assert status == 200
    assert 'id="kc-form-login"' in page
    console.sign_in(browser, fresh=True)
    status, answer = console.change(
        browser, "/api/operations", _ALLOCATION, csrf=console.csrf(browser)
    )
    assert status == 200, answer
    # The decision passes the bound now and finds no such request.
    status, answer = console.change(
        browser, "/api/requests/0/decision", {"decision": "deny"}, csrf=console.csrf(browser)
    )
    assert (status, answer) == (404, {"error": "no such request"})


def test_a_command_line_token_for_the_console_alone_is_accepted(cluster: Cluster, pod: str) -> None:
    browser = Browser(cluster, pod, "researcher-one")
    _served(browser)

    def requests(token: str) -> tuple[int, Any]:
        return request(cluster, pod, "GET", f"{CONSOLE}/api/requests", token)

    tokens = device_sign_in(cluster, pod, username="researcher-one", scope="openid svc-console")
    status, answer = requests(tokens["access_token"])
    assert status == 200, answer
    assert "requests" in answer
    # A project token is for that project's gateways alone.
    project = device_sign_in(cluster, pod, username="researcher-one", scope="openid project-demo")
    assert requests(project["access_token"])[0] == 401


def test_a_sign_out_ends_the_keycloak_session(cluster: Cluster, pod: str) -> None:
    browser = Browser(cluster, pod, "researcher-three")
    _served(browser)
    console.sign_in(browser)
    status, answer = console.change(browser, "/api/sign-out", {}, csrf=console.csrf(browser))
    assert (status, answer) == (200, {"signed_out": True})
    assert console.session(browser)[0] == 401
    # The next sign-in in this browser asks for the password again.
    status, started, _ = console.fetch(browser, f"{CONSOLE}/oauth/sign-in")
    status, _, page = browser.get(started["location"][0])
    assert status == 200
    assert 'id="kc-form-login"' in page


def test_the_console_account_has_no_rights_and_mounts_only_its_own_secrets(
    cluster: Cluster, pod: str
) -> None:
    del pod
    for namespace in (PLATFORM, "heartwood-sessions", "default"):
        for verb, resource in (
            ("get", "secrets"),
            ("list", "pods"),
            ("create", "pods"),
            ("create", "tokenreviews.authentication.k8s.io"),
            ("get", "configmaps"),
            ("create", "httproutes.gateway.networking.k8s.io"),
        ):
            result = cluster.kubectl(
                "auth", "can-i", verb, resource, f"--namespace={namespace}", f"--as={_ACCOUNT}"
            )
            assert result.stdout.strip() == "no", (namespace, verb, resource)
    result = cluster.kubectl(
        "get",
        f"--namespace={PLATFORM}",
        "pods",
        "--selector=app.kubernetes.io/component=console",
        "--output=json",
    )
    assert result.returncode == 0, result.stderr
    (console_pod,) = json.loads(result.stdout)["items"]
    spec = console_pod["spec"]
    assert spec["serviceAccountName"] == "heartwood-console"
    assert spec["automountServiceAccountToken"] is False
    assert sorted(
        volume["secret"]["secretName"] for volume in spec["volumes"] if "secret" in volume
    ) == ["heartwood-console-keycloak", "heartwood-console-tls"]
    assert not any("projected" in volume for volume in spec["volumes"])
    (container,) = spec["containers"]
    assert not any(
        mount["mountPath"].startswith("/var/run/secrets") for mount in container["volumeMounts"]
    )
