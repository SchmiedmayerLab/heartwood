# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""The platform console behind the Gateway: sign-in, CSRF, authorization, the sign-in bound.

The browser is curl in a probe pod of the sessions namespace, whose DNS sends the
console's host to the Gateway's data plane. values-kind.yaml sets the recent sign-in
bound to 60 seconds. The test of the gateways' re-check after a console sign-out is in
``test_hosted_gateways.py``, which launches a session.
"""

from __future__ import annotations

import json
import secrets
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import console
import pytest
from browser import Browser, poll
from console import CONSOLE
from identity import (
    CONTROL,
    FIRST,
    KEYCLOAK,
    PLATFORM,
    claims,
    console_token,
    device_sign_in,
    load_researcher_identifiers,
    probe,
    request,
    researcher,
    token_request,
)
from kube import Cluster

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
    ready = cluster.kubectl(
        "rollout", "status", f"--namespace={PLATFORM}", "deployment/heartwood-console"
    )
    assert ready.returncode == 0, ready.stderr
    load_researcher_identifiers(cluster)
    with probe(cluster, "hw-console-probe", probe_image) as name:
        yield name


def _served(browser: Browser, *, base: str = CONSOLE) -> None:
    """Wait until the data plane routes the console's host to the console."""
    deadline = time.monotonic() + 240
    while True:
        try:
            status, _, _ = console.fetch(browser, f"{base}/healthz")
        except AssertionError:
            status = 0
        if status == 200:
            return
        assert time.monotonic() < deadline, "the console's route did not serve within 240 s"
        time.sleep(3)


def _attributes(header: str) -> list[str]:
    return [item.strip() for item in header.split(";")[1:]]


def test_the_gateway_retires_idle_console_connections(cluster: Cluster, pod: str) -> None:
    def accepted() -> bool:
        result = cluster.kubectl(
            "get",
            f"--namespace={PLATFORM}",
            "backendtrafficpolicy.gateway.envoyproxy.io",
            "heartwood-console",
            "--output=json",
        )
        assert result.returncode == 0, result.stderr
        policy = json.loads(result.stdout)
        return any(
            condition["type"] == "Accepted"
            and condition["status"] == "True"
            and condition["observedGeneration"] == policy["metadata"]["generation"]
            for ancestor in policy.get("status", {}).get("ancestors", [])
            for condition in ancestor.get("conditions", [])
        )

    poll("the console's upstream connection policy being accepted", accepted)
    browser = Browser(cluster, pod, "researcher-one")
    _served(browser)
    # Reuse the route both within and beyond the console's keep-alive interval.
    for idle_seconds in (2, 5, 6):
        time.sleep(idle_seconds)
        status, _, _ = console.fetch(browser, f"{CONSOLE}/healthz")
        assert status == 200, status
    console.sign_in(browser)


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
    sets_cookie = "set-cookie" in headers
    assert not sets_cookie, "the console document sets a cookie"
    assert console.session(browser)[0] == 401
    started, finished = console.sign_in(browser)
    (transaction,) = started["set-cookie"]
    # Cookie values stay out of the messages of failed assertions.
    named = transaction.startswith("__Host-heartwood-console-sign-in=")
    assert named, "the sign-in did not set the transaction cookie"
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
    ended = "Max-Age=0" in cookies["__Host-heartwood-console-sign-in"]
    assert ended, "the callback did not end the transaction cookie"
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
        browser,
        "/api/operations",
        {"operation": {"kind": "session.launch", "project": "brief"}, "proposal_sha256": "0" * 64},
        csrf=token,
    )
    assert (status, answer) == (403, {"error": "not a member of the project"})
    # A forged console request that names another researcher's session.
    forged = {"kind": "session.stop", "project": "demo", "researcher": researcher(FIRST)}
    status, answer = console.change(
        browser, "/api/operations", {"operation": forged, "proposal_sha256": "0" * 64}, csrf=token
    )
    assert (status, answer) == (403, {"error": "the session belongs to another researcher"})
    # The same forged request with a console token sent to the control service directly.
    status, answer = request(
        cluster,
        pod,
        "POST",
        f"{CONTROL}/v1/operations",
        console_token(cluster, pod, "researcher-two"),
        {"operation": forged, "proposal_sha256": "0" * 64},
    )
    assert (status, answer) == (403, {"error": "the session belongs to another researcher"})


def _waiting_request(cluster: Cluster, pod: str) -> int:
    """Submit an allocation request of the second researcher, which an administrator decides."""
    token = console_token(cluster, pod, "researcher-two")
    change = {"kind": "allocation.request", "project": "demo", "category": "compute"}
    change["amount"] = f"{secrets.randbelow(1000) + 60}"
    status, answer = request(
        cluster, pod, "POST", f"{CONTROL}/v1/requests/proposals", token, {"change": change}
    )
    assert status == 200, answer
    body = {
        "change": change,
        "operation_id": str(uuid.uuid4()),
        "proposal_sha256": answer["proposal_sha256"],
    }
    status, answer = request(cluster, pod, "POST", f"{CONTROL}/v1/requests", token, body)
    assert status == 200, answer
    assert answer["state"] == "waiting"
    sequence = answer["request"]
    assert isinstance(sequence, int)
    return sequence


def test_an_old_sign_in_is_refused_until_a_fresh_one(cluster: Cluster, pod: str) -> None:
    bound = _bound(cluster)
    browser = Browser(cluster, pod, "researcher-one")
    _served(browser)
    waiting = _waiting_request(cluster, pod)
    decision = f"/api/requests/{waiting}/decision"
    # A command line token of the administrator, taken before the bound passes.
    device = device_sign_in(cluster, pod, username="researcher-one", scope="openid svc-console")
    # The bound runs from this sign-in, so the slower steps above come before it.
    console.sign_in(browser)
    status, answer = console.change(
        browser, "/api/operations", console.review(browser, _ALLOCATION), csrf=console.csrf(browser)
    )
    assert status == 200, answer
    confirmation = console.review(browser, _ALLOCATION)
    time.sleep(bound + 2)
    status, answer = console.change(
        browser, "/api/operations", confirmation, csrf=console.csrf(browser)
    )
    assert status == 403, answer
    assert answer["code"] == "sign-in-not-recent"
    assert answer["sign_in_url"] == f"{CONSOLE}/oauth/sign-in?fresh=1"
    status, answer = console.change(
        browser, decision, {"decision": "deny"}, csrf=console.csrf(browser)
    )
    assert status == 403, answer
    assert answer["code"] == "sign-in-not-recent"
    # The cached command line token is refused the same way, with the fresh sign-in.
    status, answer = request(
        cluster, pod, "POST", f"{CONSOLE}{decision}", device["access_token"], {"decision": "deny"}
    )
    assert status == 403, answer
    assert answer["code"] == "sign-in-not-recent"
    assert answer["sign_in_url"] == f"{CONSOLE}/oauth/sign-in?fresh=1"
    # The fresh sign-in shows the password form within the live Keycloak session.
    status, started, _ = console.fetch(browser, f"{CONSOLE}/oauth/sign-in?fresh=1")
    assert status == 302
    status, _, page = browser.get(started["location"][0])
    assert status == 200
    assert 'id="kc-form-login"' in page
    console.sign_in(browser, fresh=True)
    status, answer = console.change(
        browser, "/api/operations", console.review(browser, _ALLOCATION), csrf=console.csrf(browser)
    )
    assert status == 200, answer
    status, answer = console.change(
        browser, decision, {"decision": "deny"}, csrf=console.csrf(browser)
    )
    assert status == 200, answer
    assert answer["state"] == "denied"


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
    refused = requests(project["access_token"])[0]
    assert refused == 401


@contextmanager
def _runtime_account(cluster: Cluster, pod: str) -> Iterator[tuple[str, str]]:
    """Create an account through Keycloak's admin API, as an administrator would.

    Such an account has the realm's default roles, which add the ``account`` audience to
    tokens of clients with full scope. The test signs in with a temporary administrator
    client that ``kc.sh bootstrap-admin`` creates in the master realm, and removes the
    account and the client afterwards. Yields the user name and password.
    """
    client_id = f"hw-test-admin-{secrets.token_hex(4)}"
    client_secret = secrets.token_urlsafe(24)
    users = f"{KEYCLOAK}/admin/realms/heartwood/users"
    clients = f"{KEYCLOAK}/admin/realms/master/clients"
    username = f"researcher-runtime-{secrets.token_hex(4)}"

    def administrator() -> str:
        status, issued = token_request(
            cluster,
            pod,
            {"grant_type": "client_credentials"},
            basic=(client_id, client_secret),
            realm_endpoint=f"{KEYCLOAK}/realms/master/protocol/openid-connect/token",
        )
        assert status == 200, issued.get("error")
        token = issued["access_token"]
        assert isinstance(token, str)
        return token

    # A second Keycloak process next to the server, with a small heap for the pod's limit
    # and its own management port.
    created = cluster.kubectl(
        "exec",
        "--stdin",
        f"--namespace={PLATFORM}",
        "deployment/keycloak",
        "--",
        "sh",
        "-c",
        "read -r SECRET && export SECRET JAVA_OPTS_KC_HEAP=-Xmx256m KC_HTTP_MANAGEMENT_PORT=9001"
        " && /opt/keycloak/bin/kc.sh bootstrap-admin service"
        f" --client-id {client_id} --client-secret:env SECRET --no-prompt",
        text_input=f"{client_secret}\n",
    )
    try:
        assert created.returncode == 0, (created.stdout + created.stderr)[-500:]
        admin = administrator()
        password = secrets.token_urlsafe(18)
        user = {
            "username": username,
            "enabled": True,
            "email": f"{username}@example.invalid",
            "emailVerified": True,
            "firstName": "Synthetic",
            "lastName": "Researcher",
            "credentials": [{"type": "password", "value": password, "temporary": False}],
        }
        status, answer = request(cluster, pod, "POST", users, admin, user)
        assert status == 201, answer
        yield username, password
    finally:
        # The master realm's tokens are short-lived, so the cleanup takes a new one, also
        # when an earlier step failed; a client that was never created fails it here.
        admin = administrator()
        status, found = request(
            cluster, pod, "GET", f"{users}?username={username}&exact=true", admin
        )
        assert status == 200, found
        for item in found:
            status, answer = request(cluster, pod, "DELETE", f"{users}/{item['id']}", admin)
            assert status == 204, answer
        status, found = request(cluster, pod, "GET", f"{clients}?clientId={client_id}", admin)
        assert status == 200, found
        assert len(found) == 1, found
        status, answer = request(cluster, pod, "DELETE", f"{clients}/{found[0]['id']}", admin)
        assert status == 204, answer


def test_an_account_created_at_run_time_signs_in_at_the_console_and_the_command_line(
    cluster: Cluster, pod: str
) -> None:
    with _runtime_account(cluster, pod) as (username, password):
        browser = Browser(cluster, pod, username, password=password)
        _served(browser)
        console.sign_in(browser)
        status, _, text = console.fetch(browser, f"{CONSOLE}/api/requests")
        assert status == 200, text
        assert json.loads(text) == {"requests": []}
        tokens = device_sign_in(
            cluster, pod, username=username, scope="openid svc-console", password=password
        )
        # Without full scope, the command line token names the console alone.
        audience = claims(tokens["access_token"])["aud"]
        assert audience in ("heartwood-console", ["heartwood-console"])
        status, answer = request(
            cluster, pod, "GET", f"{CONSOLE}/api/requests", tokens["access_token"]
        )
        assert (status, answer) == (200, {"requests": []})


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
