# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""The control service on the cluster: launches, the registry and the project client.

The researchers launch with console tokens. Requests are sent from a pod in
heartwood-sessions, the namespace that the network policy admits.
"""

from __future__ import annotations

import base64
import json
import re
from collections.abc import Iterator
from typing import Any
from urllib.parse import quote, urlencode

import pytest
from identity import curl, delete, launch, operation
from kube import PROBE_CA, Cluster

_SESSIONS = "heartwood-sessions"
_CONTROL = "https://heartwood-control.heartwood-platform.svc.cluster.local:8443"
_KEYCLOAK = "https://keycloak.heartwood-platform.svc.cluster.local:8443"
_POD = "hw-control-probe"


@pytest.fixture(scope="module", autouse=True)
def caller(cluster: Cluster, probe_image: str) -> Iterator[None]:
    pod = {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {"name": _POD, "namespace": _SESSIONS},
        "spec": {
            "automountServiceAccountToken": False,
            "securityContext": {
                "runAsNonRoot": True,
                "runAsUser": 65534,
                "seccompProfile": {"type": "RuntimeDefault"},
            },
            "containers": [
                {
                    "name": "agnhost",
                    "image": probe_image,
                    "args": ["pause"],
                    "securityContext": {
                        "allowPrivilegeEscalation": False,
                        "capabilities": {"drop": ["ALL"]},
                    },
                    "volumeMounts": [
                        {"name": "platform-ca", "mountPath": "/etc/platform-ca"},
                        {"name": "scratch", "mountPath": "/scratch"},
                    ],
                }
            ],
            "volumes": [
                {"name": "platform-ca", "configMap": {"name": PROBE_CA}},
                {"name": "scratch", "emptyDir": {"medium": "Memory"}},
            ],
        },
    }
    cluster.apply(pod)
    ready = cluster.kubectl(
        "wait", f"--namespace={_SESSIONS}", "--for=condition=Ready", f"pod/{_POD}"
    )
    assert ready.returncode == 0, ready.stderr
    yield
    for username, project in (
        ("researcher-one", "demo"),
        ("researcher-one", "other"),
        ("researcher-two", "demo"),
    ):
        delete(cluster, _POD, username, project)
    cluster.kubectl("delete", f"--namespace={_SESSIONS}", f"pod/{_POD}", "--wait")


def _call(cluster: Cluster, method: str, url: str, token: str | None = None) -> tuple[int, Any]:
    """Send a request from the probe pod. The token reaches curl through a checked file."""
    header = f"Authorization: Bearer {token}" if token is not None else "Accept: */*"
    output = curl(
        cluster,
        _POD,
        "--request",
        method,
        "--header",
        "@-",
        "--write-out",
        "\n%{http_code}",
        url,
        text_input=header,
    )
    body, _, status = output.rpartition("\n")
    try:
        return int(status), json.loads(body)
    except json.JSONDecodeError:
        return int(status), body


def _redirect_uri_is_registered(cluster: Cluster, project: str, uri: str) -> bool:
    """Ask Keycloak's authorization endpoint, which refuses an unregistered URI."""
    url = (
        f"{_KEYCLOAK}/realms/heartwood/protocol/openid-connect/auth?response_type=code"
        f"&scope=openid&client_id=hw-proj-{project}&redirect_uri={quote(uri, safe='')}"
    )
    status, _ = _call(cluster, "GET", url)
    assert status in {200, 400}, status
    return status == 200


def _project_client(cluster: Cluster, project: str) -> dict[str, Any]:
    """Read the client of a project with the control service's own Keycloak rights."""
    secret = cluster.kubectl(
        "get",
        "--namespace=heartwood-platform",
        "secret",
        "heartwood-control-keycloak",
        "--output=jsonpath={.data.client-secret}",
    )
    assert secret.returncode == 0, secret.stderr
    form = urlencode(
        {
            "grant_type": "client_credentials",
            "client_id": "heartwood-control",
            "client_secret": base64.b64decode(secret.stdout).decode(),
            "scope": "kc-admin-api",
        }
    )
    token = curl(
        cluster,
        _POD,
        "--data",
        "@-",
        f"{_KEYCLOAK}/realms/heartwood/protocol/openid-connect/token",
        text_input=form,
    )
    url = f"{_KEYCLOAK}/admin/realms/heartwood/clients?clientId=hw-proj-{project}"
    status, clients = _call(cluster, "GET", url, json.loads(token)["access_token"])
    assert status == 200, clients
    (client,) = clients
    assert isinstance(client, dict)
    return client


def test_project_client_is_confidential_with_token_exchange_and_service_scopes(
    cluster: Cluster,
) -> None:
    launched = launch(cluster, _POD, "researcher-one", "other")

    client = _project_client(cluster, "other")

    assert client["publicClient"] is False
    assert client["standardFlowEnabled"] is True
    assert client["implicitFlowEnabled"] is False
    assert client["directAccessGrantsEnabled"] is False
    assert client["serviceAccountsEnabled"] is False
    assert client["attributes"]["standard.token.exchange.enabled"] == "true"
    assert {"svc-control", "svc-data", "svc-jobs"} <= set(client["optionalClientScopes"])
    assert client["redirectUris"] == [launched["redirect_uri"]]


def test_a_launch_prepares_the_session_and_its_project_client(cluster: Cluster) -> None:
    first = launch(cluster, _POD, "researcher-one", "demo")

    assert re.fullmatch(r"[0-9a-f]{16}", first["session"])
    assert first["client_id"] == "hw-proj-demo"
    assert (
        first["redirect_uri"]
        == f"https://{first['session']}.sessions.heartwood.test/oauth_callback"
    )
    assert first["launch_context"]["project_id"] == "demo"
    assert first["launch_context"]["billing_attribution_ref"] == "synthetic-grant-demo"
    assert first["launch_context"]["project_context_id"] == first["session"]
    assert _redirect_uri_is_registered(cluster, "demo", first["redirect_uri"])
    assert not _redirect_uri_is_registered(cluster, "demo", first["redirect_uri"] + "/other")

    assert launch(cluster, _POD, "researcher-one", "demo")["session"] == first["session"]
    second = launch(cluster, _POD, "researcher-two", "demo")
    assert second["session"] != first["session"]
    assert _redirect_uri_is_registered(cluster, "demo", first["redirect_uri"])
    assert _redirect_uri_is_registered(cluster, "demo", second["redirect_uri"])

    assert delete(cluster, _POD, "researcher-one", "demo")[0] == 200
    assert not _redirect_uri_is_registered(cluster, "demo", first["redirect_uri"])
    assert _redirect_uri_is_registered(cluster, "demo", second["redirect_uri"])


def test_a_launch_outside_the_registry_is_refused(cluster: Cluster) -> None:
    # The second researcher is no member of other, and no project is named missing.
    for project in ("other", "missing"):
        status, answer = operation(cluster, _POD, "researcher-two", "session.launch", project)
        assert status == 403, answer


def test_control_service_serves_only_https_with_a_certificate_of_the_platform_ca(
    cluster: Cluster,
) -> None:
    # _call trusts only the platform CA, so an answer shows the certificate of the CA.
    assert _call(cluster, "GET", f"{_CONTROL}/v1/launch-context")[0] == 401
    # Without the platform CA the certificate is not trusted (curl exit 60), and plain HTTP
    # receives no HTTP answer (exit 52, an empty reply, or 56, a reset connection).
    for url, exits in (
        (f"{_CONTROL}/healthz", {60}),
        (_CONTROL.replace("https", "http") + "/healthz", {52, 56}),
    ):
        result = cluster.kubectl(
            "exec",
            f"--namespace={_SESSIONS}",
            _POD,
            "--",
            "curl",
            "--silent",
            "--max-time",
            "10",
            "--output",
            "/dev/null",
            url,
        )
        assert result.returncode in exits, (url, result.returncode, result.stderr)
    # The service itself listens on no plain HTTP port.
    result = cluster.kubectl(
        "exec",
        "--namespace=heartwood-platform",
        "statefulset/heartwood-control",
        "--",
        "/opt/heartwood-platform/.venv/bin/python",
        "-c",
        "import socket; socket.create_connection(('127.0.0.1', 8080), 5)",
    )
    assert result.returncode != 0
    assert "ConnectionRefusedError" in result.stderr
