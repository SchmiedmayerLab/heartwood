# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""Hosted gateways that the control service runs behind the Gateway API.

The tests need a cluster that create-cluster.sh created with --gateway-api and the chart
installed with values-kind-gateways.yaml; on another installation they are skipped. The
first researcher, an administrator, launches a session in project demo with a console
token. The researcher's browser, curl in a probe pod, reaches the gateway at the
session's own host through the chart's Gateway, which Envoy Gateway serves. The data
plane applies a changed route or policy after a few seconds, so every check of what it
serves polls.
"""

from __future__ import annotations

import json
import secrets
import subprocess
import tempfile
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit

import pytest
from hub import Browser
from identity import (
    CONTROL,
    PLATFORM,
    REALM,
    SESSIONS,
    curl,
    private_file,
    probe,
    request,
    secret,
    token_request,
)
from kube import CONTROL as CONTROL_ACCOUNT
from kube import Cluster
from test_platform_operations import _CONSOLE_REDIRECT, _console_token

_DOMAIN = "sessions.heartwood.test"
_ROUTES = "httproutes.gateway.networking.k8s.io"
_POLICIES = "backendtlspolicies.gateway.networking.k8s.io"
_KINDS = ("pod", "persistentvolumeclaim", "service", _ROUTES, _POLICIES)
_CONTROL_POD = "heartwood-control-0"
# The interpreter of the platform services image.
_PYTHON = "/opt/heartwood-platform/.venv/bin/python"


def _json(cluster: Cluster, *arguments: str) -> Any:  # noqa: ANN401
    result = cluster.kubectl("get", *arguments, "--output=json")
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def _poll[T](describe: str, check: Callable[[], T | None], timeout: float = 240) -> T:
    deadline = time.monotonic() + timeout
    while True:
        found = check()
        if found:
            return found
        if time.monotonic() > deadline:
            raise AssertionError(f"{describe} did not happen within {timeout:g} s")
        time.sleep(3)


def _gateways_enabled(cluster: Cluster) -> bool:
    configuration = _json(cluster, f"--namespace={PLATFORM}", "configmap", "heartwood-control")
    return "gateways" in json.loads(configuration["data"]["configuration.json"])


def _operation(cluster: Cluster, pod: str, kind: str) -> tuple[int, Any]:
    """Send a session operation of the first researcher with a new console token.

    Console tokens expire within minutes, so each operation signs in again.
    """
    return request(
        cluster,
        pod,
        "POST",
        f"{CONTROL}/v1/operations",
        _console_token(cluster, pod),
        {"kind": kind, "project": "demo"},
        max_time=300,
    )


@dataclass
class Session:
    cluster: Cluster
    pod: str
    session: str
    origin: str

    @property
    def name(self) -> str:
        return f"hw-gw-{self.session}"

    def operation(self, kind: str) -> tuple[int, Any]:
        return _operation(self.cluster, self.pod, kind)

    def objects(self) -> dict[str, list[dict[str, Any]]]:
        """The objects of each gateway kind that carry the session's label."""
        return {
            kind: _json(
                self.cluster,
                f"--namespace={SESSIONS}",
                kind,
                f"--selector=heartwood.platform/session={self.session}",
            )["items"]
            for kind in _KINDS
        }

    def pod_object(self) -> dict[str, Any] | None:
        result = self.cluster.kubectl(
            "get", f"--namespace={SESSIONS}", "pod", self.name, "--output=json"
        )
        return json.loads(result.stdout) if result.returncode == 0 else None

    def wait_ready(self) -> None:
        _poll(
            "the gateway pod becoming ready",
            lambda: (
                self.cluster.kubectl(
                    "wait",
                    f"--namespace={SESSIONS}",
                    "--for=condition=Ready",
                    f"pod/{self.name}",
                    "--timeout=10s",
                ).returncode
                == 0
            ),
            timeout=600,
        )


def _launch(cluster: Cluster, pod: str) -> Session:
    status, answer = _operation(cluster, pod, "session.launch")
    assert status == 200, answer
    launched = Session(cluster, pod, answer["session"], answer["origin"])
    assert launched.origin == f"https://{launched.session}.{_DOMAIN}"
    return launched


@pytest.fixture(scope="module")
def gateway(cluster: Cluster, probe_image: str) -> Iterator[Session]:
    if not _gateways_enabled(cluster):
        pytest.skip("the chart was installed without control.gateways")
    with probe(cluster, "hw-gateways-probe", probe_image) as pod:
        launched = _launch(cluster, pod)
        try:
            launched.wait_ready()
            yield launched
        finally:
            status, answer = launched.operation("session.delete")
            assert status == 200, answer


def _served(session: Session, browser: Browser) -> tuple[int, str, str]:
    """Wait until the data plane routes the session host to the gateway."""

    def routed() -> tuple[int, str, str] | None:
        try:
            answer = browser.get(f"{session.origin}/")
        except AssertionError:
            return None
        return answer if answer[0] in {302, 303, 307} else None

    return _poll("the route serving the session host", routed)


def _sign_in(session: Session, browser: Browser) -> tuple[int, str, str]:
    """Sign in at the gateway through Keycloak; return the gateway's callback answer."""
    _, location, _ = _served(session, browser)
    status, location, _ = browser.get(location)
    assert status in {302, 303, 307}, status
    expected = f"{session.origin}/oauth_callback"
    assert parse_qs(urlsplit(location).query).get("redirect_uri") == [expected]
    callback = browser.keycloak(location)
    assert callback.partition("?")[0] == expected
    return browser.get(callback, "--header", "Sec-Fetch-Site: cross-site")


def _api(
    browser: Browser,
    url: str,
    method: str,
    capability: str | None,
    body: dict[str, Any] | None = None,
) -> tuple[int, Any]:
    lines = ["Accept: application/json"]
    if capability is not None:
        lines.append(f"X-Heartwood-Capability: {capability}")
    if body is not None:
        lines.append("Content-Type: application/json")
    with private_file(browser.cluster, browser.pod, "\n".join(lines)) as headers:
        arguments = ["--cookie", browser.jar, "--cookie-jar", browser.jar, "--request", method]
        arguments += ["--header", f"@{headers}", "--write-out", "\n%{http_code}"]
        if body is not None:
            arguments += ["--data-binary", "@-"]
        output = curl(
            browser.cluster,
            browser.pod,
            *arguments,
            url,
            text_input=json.dumps(body) if body is not None else "",
        )
    text, _, status = output.rpartition("\n")
    try:
        return int(status), json.loads(text)
    except ValueError:
        return int(status), text[:300]


def test_a_launch_creates_one_of_each_gateway_object(gateway: Session) -> None:
    objects = gateway.objects()
    assert {
        kind: [item["metadata"]["name"] for item in items] for kind, items in objects.items()
    } == {
        "pod": [gateway.name],
        "persistentvolumeclaim": [f"hw-home-{gateway.session}"],
        "service": [gateway.name],
        _ROUTES: [gateway.name],
        _POLICIES: [gateway.name],
    }

    def accepted(kind: str, field: str) -> bool:
        found = _json(gateway.cluster, f"--namespace={SESSIONS}", kind, gateway.name)
        conditions = {
            (condition["type"], condition["status"])
            for parent in found.get("status", {}).get(field, [])
            for condition in parent.get("conditions", [])
        }
        return {("Accepted", "True"), ("ResolvedRefs", "True")} <= conditions

    _poll("the route being accepted", lambda: accepted(_ROUTES, "parents"))
    _poll("the BackendTLSPolicy being accepted", lambda: accepted(_POLICIES, "ancestors"))


def test_the_researcher_opens_the_gateway_at_the_session_host(gateway: Session) -> None:
    browser = Browser(gateway.cluster, gateway.pod, "researcher-one")
    status, location, _ = _sign_in(gateway, browser)
    assert status in {302, 303}, status
    token = parse_qs(urlsplit(location).fragment)["launch"][0]
    status, answer = _api(browser, f"{gateway.origin}/launch", "POST", None, {"token": token})
    assert status == 200, answer
    capability = answer["capability"]
    status, sessions = _api(browser, f"{gateway.origin}/sessions", "GET", capability)
    assert status == 200, sessions


def test_a_second_researcher_is_refused_at_the_first_researchers_host(gateway: Session) -> None:
    second = Browser(gateway.cluster, gateway.pod, "researcher-two")
    status, _, body = _sign_in(gateway, second)
    assert status == 403
    assert "HW-INGRESS-004" in body


def _console_sign_in(browser: Browser) -> dict[str, Any]:
    """Sign in at the console client in the browser, which holds the Keycloak session.

    Keycloak returns at once with the session of the gateway's sign-in, so the console's
    tokens belong to the same session.
    """
    client_secret = secret(browser.cluster, PLATFORM, "heartwood-console-keycloak", "client-secret")
    state = secrets.token_urlsafe(16)
    query = urlencode(
        {
            "response_type": "code",
            "client_id": "heartwood-console",
            "redirect_uri": _CONSOLE_REDIRECT,
            "scope": "openid",
            "state": state,
        }
    )
    status, callback, _ = browser.get(f"{REALM}/auth?{query}")
    assert status == 302, status
    returned = parse_qs(urlsplit(callback).query)
    assert returned["state"] == [state]
    status, tokens = token_request(
        browser.cluster,
        browser.pod,
        {
            "grant_type": "authorization_code",
            "code": returned["code"][0],
            "redirect_uri": _CONSOLE_REDIRECT,
            "client_id": "heartwood-console",
            "client_secret": client_secret,
        },
    )
    assert status == 200, tokens.get("error")
    return {**tokens, "client_secret": client_secret}


def test_a_console_sign_out_closes_the_gateway_stream_within_the_check_interval(
    gateway: Session,
) -> None:
    configuration = _json(
        gateway.cluster, f"--namespace={PLATFORM}", "configmap", "heartwood-control"
    )
    interval = json.loads(configuration["data"]["configuration.json"])["hosted"][
        "session_check_seconds"
    ]
    browser = Browser(gateway.cluster, gateway.pod, "researcher-one")
    status, location, _ = _sign_in(gateway, browser)
    assert status in {302, 303}, status
    # The gateway at the root of its https origin sets only __Host- cookies.
    assert browser.cookie("__Host-heartwood-login") == "1"
    token = parse_qs(urlsplit(location).fragment)["launch"][0]
    status, answer = _api(browser, f"{gateway.origin}/launch", "POST", None, {"token": token})
    assert status == 200, answer
    capability = answer["capability"]
    status, created = _api(
        browser, f"{gateway.origin}/sessions", "POST", capability, {"title": "Sign-out check"}
    )
    assert status == 201, created
    conversation = created["session_id"]
    console = _console_sign_in(browser)
    with (
        private_file(
            gateway.cluster,
            gateway.pod,
            f"X-Heartwood-Capability: {capability}\nOrigin: {gateway.origin}",
        ) as headers,
        tempfile.TemporaryFile() as output,
    ):
        stream = subprocess.Popen(
            [
                "kubectl",
                "--context",
                gateway.cluster.context,
                "exec",
                f"--namespace={SESSIONS}",
                gateway.pod,
                "--",
                "curl",
                "--silent",
                "--no-buffer",
                "--max-time",
                "300",
                "--cacert",
                "/etc/platform-ca/ca.crt",
                "--header",
                f"@{headers}",
                "--header",
                "Accept: text/event-stream",
                f"{gateway.origin}/sessions/{conversation}/events/stream",
            ],
            stdout=output,
            stderr=subprocess.DEVNULL,
        )
        try:

            def received() -> bytes:
                output.seek(0)
                return output.read()

            _poll("the first snapshot", lambda: b'"projection"' in received(), timeout=60)
            # Two intervals in which the open stream keeps the sign-in through refreshes.
            time.sleep(2 * interval + 1)
            assert stream.poll() is None, received()[-300:]
            # The console signs out with its refresh token, which ends the Keycloak session.
            with private_file(
                gateway.cluster,
                gateway.pod,
                urlencode(
                    {
                        "client_id": "heartwood-console",
                        "client_secret": console["client_secret"],
                        "refresh_token": console["refresh_token"],
                    }
                ),
            ) as form:
                signed_out = curl(
                    gateway.cluster,
                    gateway.pod,
                    "--data",
                    f"@{form}",
                    "--write-out",
                    "%{http_code}",
                    f"{REALM}/logout",
                )
            started = time.monotonic()
            assert signed_out == "204", signed_out
            # The next check finds the session ended, and the stream closes one second
            # later; kubectl exec adds its own delay to seeing curl end.
            stream.wait(timeout=interval + 30)
            elapsed = time.monotonic() - started
            assert stream.returncode == 0, received()[-300:]
            assert elapsed <= interval + 10, elapsed
        finally:
            if stream.poll() is None:
                stream.kill()
                stream.wait()
    status, refused = _api(browser, f"{gateway.origin}/sessions", "GET", capability)
    assert status == 401, refused
    assert refused["code"] == "HW-INGRESS-004"


def _connect(cluster: Cluster, pod: str, target: str) -> str:
    """Connect from a probe pod; return "connected", "timeout" or "error".

    A policy drops packets, so only a timeout counts as blocked, as in
    network-policy-controls.sh; any other failure is inconclusive.
    """
    result = cluster.kubectl(
        "exec", f"--namespace={SESSIONS}", pod, "--", "/agnhost", "connect", target, "--timeout=3s"
    )
    if result.returncode == 0:
        return "connected"
    return "timeout" if "TIMEOUT" in result.stdout + result.stderr else "error"


def _blocked(cluster: Cluster, pod: str, target: str) -> bool:
    """Return whether three consecutive connections time out, so one lost packet is no block."""
    return all(_connect(cluster, pod, target) == "timeout" for _ in range(3))


def _activity_from_control(cluster: Cluster, name: str) -> dict[str, Any]:
    """Read gateway ``name``'s activity report from the control service with its certificate."""
    script = (
        "import json, sys\n"
        "from pathlib import Path\n"
        "from heartwood_platform.control.__main__ import ActivityClientSettings, _activity_client\n"
        "from heartwood_platform.control.idle import ActivityClient\n"
        "base = Path('/etc/heartwood-control/activity')\n"
        "settings = ActivityClientSettings(certificate_file=base / 'tls.crt',"
        " key_file=base / 'tls.key', ca_file=base / 'ca.crt')\n"
        "client = _activity_client(settings, Path('/etc/heartwood-control/platform-ca/ca.crt'))\n"
        "host = sys.argv[1]\n"
        "print(ActivityClient(client, lambda _: host).activity('').model_dump_json())\n"
    )
    host = f"{name}.hw-gateways.{SESSIONS}.svc"
    result = cluster.kubectl(
        "exec", f"--namespace={PLATFORM}", _CONTROL_POD, "--", _PYTHON, "-I", "-c", script, host
    )
    assert result.returncode == 0, result.stderr[-500:]
    report = json.loads(result.stdout)
    assert isinstance(report, dict)
    return report


def test_the_control_service_reads_the_activity_over_mutual_tls(gateway: Session) -> None:
    report = _activity_from_control(gateway.cluster, gateway.name)
    assert report["schema_version"] == "heartwood.gateway-activity.v1"
    assert report["admission"] == "open"


def test_the_gateway_ports_refuse_pods_other_than_the_data_plane_and_the_control_service(
    gateway: Session,
) -> None:
    pod = gateway.pod_object()
    assert pod is not None
    address = pod["status"]["podIP"]
    # Positive controls first: the data plane reaches the web port through the route, the
    # control service the activity port, and the probe pod a target that its policies allow.
    browser = Browser(gateway.cluster, gateway.pod, "researcher-one")
    _served(gateway, browser)
    _activity_from_control(gateway.cluster, gateway.name)
    reachable = f"heartwood-control.{PLATFORM}.svc.cluster.local:8443"
    assert _connect(gateway.cluster, gateway.pod, reachable) == "connected"
    for port in (8888, 8444):
        assert _blocked(gateway.cluster, gateway.pod, f"{address}:{port}"), port


def test_the_activity_listener_refuses_a_client_without_the_certificate(gateway: Session) -> None:
    """From the control service's pod, which may connect, without a client certificate."""
    script = (
        "import ssl, socket, sys\n"
        "context = ssl.create_default_context(cafile='/etc/heartwood-control/platform-ca/ca.crt')\n"
        "try:\n"
        "    with socket.create_connection((sys.argv[1], 8444), timeout=10) as raw:\n"
        "        with context.wrap_socket(raw, server_hostname=sys.argv[1]) as tls:\n"
        "            tls.sendall(b'GET /platform/activity HTTP/1.1\\r\\nHost: x\\r\\n\\r\\n')\n"
        "            data = tls.recv(4096)\n"
        "    print('closed' if not data else 'answered')\n"
        "except (ssl.SSLError, ConnectionResetError, BrokenPipeError) as error:\n"
        "    print('refused', type(error).__name__, error)\n"
    )
    host = f"{gateway.name}.hw-gateways.{SESSIONS}.svc"
    result = gateway.cluster.kubectl(
        "exec", f"--namespace={PLATFORM}", _CONTROL_POD, "--", _PYTHON, "-I", "-c", script, host
    )
    # The TLS handshake verified the server; the listener then refuses the connection for
    # the missing client certificate, or closes it before it reads a request.
    assert result.returncode == 0, result.stderr[-500:]
    outcome = result.stdout.strip()
    assert outcome == "closed" or outcome.startswith("refused"), outcome


def _as_control(cluster: Cluster, document: dict[str, Any]) -> tuple[int, str]:
    result = cluster.kubectl(
        "create",
        "--dry-run=server",
        f"--as={CONTROL_ACCOUNT}",
        "--filename",
        "-",
        document=document,
    )
    return result.returncode, result.stderr


def _refused(cluster: Cluster, document: dict[str, Any], message: str) -> None:
    returncode, refusal = _as_control(cluster, document)
    assert returncode != 0, "the object was admitted"
    assert message in refusal, refusal


_ROUTE = "sends only that session's host"
_POLICY = "verifies that session's Service under the gateway's name"
_SERVICE = "selects only that session's gateway pod"
_ANNOTATED = "without annotations and changes none"
_ANNOTATIONS = {"metadata.example/annotation": "x"}


def test_routes_are_pinned_to_their_session(gateway: Session) -> None:
    route = _json(gateway.cluster, f"--namespace={SESSIONS}", _ROUTES, gateway.name)
    spec = route["spec"]
    other = "0123456789abcdef"
    base = {
        "apiVersion": route["apiVersion"],
        "kind": "HTTPRoute",
        "metadata": {"name": f"hw-gw-{other}", "namespace": SESSIONS},
    }

    def case(**changes: Any) -> dict[str, Any]:  # noqa: ANN401
        rule = {**spec["rules"][0], **changes.pop("rule", {})}
        return {
            **base,
            "spec": {
                **spec,
                **changes,
                "rules": [rule],
                "hostnames": changes.get("hostnames", [f"{other}.{_DOMAIN}"]),
            },
        }

    backend = {**spec["rules"][0]["backendRefs"][0], "name": f"hw-gw-{other}"}
    # The route of a session named like its host and Service is admitted.
    assert _as_control(gateway.cluster, case(rule={"backendRefs": [backend]})) == (0, "")
    cases = [
        # Another session's host.
        case(hostnames=[f"{gateway.session}.{_DOMAIN}"], rule={"backendRefs": [backend]}),
        # Another session's Service.
        case(rule={"backendRefs": [{**backend, "name": gateway.name}]}),
        # A backend in another namespace.
        case(rule={"backendRefs": [{**backend, "namespace": PLATFORM}]}),
        case(
            rule={
                "backendRefs": [backend],
                "filters": [
                    {
                        "type": "RequestHeaderModifier",
                        "requestHeaderModifier": {
                            "set": [{"name": "X-Forwarded-For", "value": "10.0.0.1"}]
                        },
                    }
                ],
            }
        ),
        case(
            rule={
                "backendRefs": [backend],
                "matches": [
                    {
                        "path": {"type": "PathPrefix", "value": "/"},
                        "headers": [{"name": "X-Session", "value": "a"}],
                    }
                ],
            }
        ),
        case(
            rule={
                "backendRefs": [backend],
                "matches": [{"path": {"type": "PathPrefix", "value": "/api"}}],
            }
        ),
        case(
            parentRefs=[{**spec["parentRefs"][0], "name": "other-gateway"}],
            rule={"backendRefs": [backend]},
        ),
        # Every listener of the Gateway instead of the configured one.
        case(
            parentRefs=[{k: v for k, v in spec["parentRefs"][0].items() if k != "sectionName"}],
            rule={"backendRefs": [backend]},
        ),
        # Any default Gateway as well.
        case(useDefaultGateways="All", rule={"backendRefs": [backend]}),
    ]
    for document in cases:
        _refused(gateway.cluster, document, _ROUTE)
    annotated = case(rule={"backendRefs": [backend]})
    annotated["metadata"] = {**annotated["metadata"], "annotations": _ANNOTATIONS}
    _refused(gateway.cluster, annotated, _ANNOTATED)


def test_the_control_service_keeps_annotations_that_another_party_set(gateway: Session) -> None:
    """Another party annotates the session's route; the service's re-apply keeps it."""
    route = _json(gateway.cluster, f"--namespace={SESSIONS}", _ROUTES, gateway.name)
    target = (f"--namespace={SESSIONS}", f"{_ROUTES}/{gateway.name}")
    annotated = gateway.cluster.kubectl("annotate", *target, "metadata.example/owner=other")
    assert annotated.returncode == 0, annotated.stderr
    try:
        # The control service applies the route as at a restore, without annotations.
        applied = {
            "apiVersion": route["apiVersion"],
            "kind": "HTTPRoute",
            "metadata": {
                "name": gateway.name,
                "namespace": SESSIONS,
                "labels": route["metadata"]["labels"],
            },
            "spec": route["spec"],
        }

        def apply(document: dict[str, Any]) -> subprocess.CompletedProcess[str]:
            # The service writes with server-side apply and has no right to read routes.
            return gateway.cluster.kubectl(
                "apply",
                "--server-side",
                "--field-manager=heartwood-control",
                "--force-conflicts",
                "--dry-run=server",
                "--filename",
                "-",
                actor=CONTROL_ACCOUNT,
                document=document,
            )

        result = apply(applied)
        assert result.returncode == 0, result.stderr
        # Its own change of the other party's annotation, or an added one, is refused.
        for annotations in (
            {"metadata.example/owner": "control"},
            {"metadata.example/added": "control"},
        ):
            result = apply(
                {**applied, "metadata": {**applied["metadata"], "annotations": annotations}}
            )
            assert result.returncode != 0, annotations
            assert _ANNOTATED in result.stderr, result.stderr
    finally:
        gateway.cluster.kubectl("annotate", *target, "metadata.example/owner-")


def test_a_reference_grant_is_refused_in_the_sessions_namespace(gateway: Session) -> None:
    grant = {
        "apiVersion": "gateway.networking.k8s.io/v1beta1",
        "kind": "ReferenceGrant",
        "metadata": {"name": "hw-gw-grant", "namespace": SESSIONS},
        "spec": {
            "from": [
                {"group": "gateway.networking.k8s.io", "kind": "HTTPRoute", "namespace": PLATFORM}
            ],
            "to": [{"group": "", "kind": "Service"}],
        },
    }
    # Refused for any principal, also the cluster administrator.
    result = gateway.cluster.kubectl(
        "create", "--dry-run=server", "--filename", "-", document=grant
    )
    assert result.returncode != 0
    assert "and no ReferenceGrant" in result.stderr, result.stderr


def test_other_gateway_api_kinds_are_refused_in_the_sessions_namespace(gateway: Session) -> None:
    route = {
        "apiVersion": "gateway.networking.k8s.io/v1",
        "kind": "GRPCRoute",
        "metadata": {"name": f"{gateway.name}-grpc", "namespace": SESSIONS},
        "spec": {
            "parentRefs": [{"name": "heartwood-sessions", "namespace": PLATFORM}],
            "hostnames": [f"{gateway.session}.{_DOMAIN}"],
            "rules": [{"backendRefs": [{"name": gateway.name, "port": 8888}]}],
        },
    }
    for actor in (None, CONTROL_ACCOUNT):
        arguments = ["create", "--dry-run=server", "--filename", "-"]
        result = gateway.cluster.kubectl(*arguments, actor=actor, document=route)
        assert result.returncode != 0
        # The control service has no right to create one; the administrator is refused
        # at admission.
        assert "only HTTPRoutes and BackendTLSPolicies" in result.stderr or (
            actor is not None and "forbidden" in result.stderr.lower()
        ), result.stderr


def test_services_and_backend_policies_are_pinned_to_their_session(gateway: Session) -> None:
    other = "0123456789abcdef"
    labels = {"heartwood.platform/session": other, "heartwood.platform/role": "hosted-gateway"}
    own: dict[str, Any] = {
        "apiVersion": "v1",
        "kind": "Service",
        "metadata": {"name": f"hw-gw-{other}", "namespace": SESSIONS, "labels": labels},
        "spec": {
            "selector": labels,
            "ports": [{"name": "https", "port": 8888, "targetPort": 8888}],
        },
    }
    assert _as_control(gateway.cluster, own) == (0, "")
    _refused(
        gateway.cluster,
        {
            **own,
            "spec": {
                **own["spec"],
                "selector": {**labels, "heartwood.platform/session": gateway.session},
            },
        },
        _SERVICE,
    )
    _refused(
        gateway.cluster,
        {
            **own,
            "spec": {
                **own["spec"],
                "ports": [{"name": "activity", "port": 8444, "targetPort": 8444}],
            },
        },
        _SERVICE,
    )
    # A port protocol that a data plane could read as an instruction.
    _refused(
        gateway.cluster,
        {
            **own,
            "spec": {
                **own["spec"],
                "ports": [{**own["spec"]["ports"][0], "appProtocol": "kubernetes.io/h2c"}],
            },
        },
        _SERVICE,
    )
    _refused(
        gateway.cluster,
        {**own, "metadata": {**own["metadata"], "annotations": _ANNOTATIONS}},
        _ANNOTATED,
    )
    policy = _json(gateway.cluster, f"--namespace={SESSIONS}", _POLICIES, gateway.name)
    own_policy = {
        "apiVersion": policy["apiVersion"],
        "kind": "BackendTLSPolicy",
        "metadata": {"name": f"hw-gw-{other}", "namespace": SESSIONS},
        "spec": {
            "targetRefs": [{"group": "", "kind": "Service", "name": f"hw-gw-{other}"}],
            "validation": {
                **policy["spec"]["validation"],
                "hostname": f"hw-gw-{other}.hw-gateways.{SESSIONS}.svc",
            },
        },
    }
    assert _as_control(gateway.cluster, own_policy) == (0, "")
    for changed in (
        {
            "validation": {
                **own_policy["spec"]["validation"],
                "hostname": f"{gateway.name}.hw-gateways.{SESSIONS}.svc",
            }
        },
        {
            "validation": {
                **own_policy["spec"]["validation"],
                "caCertificateRefs": [{"group": "", "kind": "ConfigMap", "name": "other-ca"}],
            }
        },
        {"targetRefs": [{"group": "", "kind": "Service", "name": gateway.name}]},
    ):
        _refused(
            gateway.cluster, {**own_policy, "spec": {**own_policy["spec"], **changed}}, _POLICY
        )
    _refused(
        gateway.cluster,
        {**own_policy, "metadata": {**own_policy["metadata"], "annotations": _ANNOTATIONS}},
        _ANNOTATED,
    )


def test_the_control_service_creates_only_gateway_pods_of_the_admitted_shape(
    gateway: Session,
) -> None:
    running = gateway.pod_object()
    assert running is not None
    spec = {key: value for key, value in running["spec"].items() if key != "nodeName"}

    def own(container: dict[str, Any]) -> dict[str, Any]:
        return {
            **container,
            "volumeMounts": [
                mount
                for mount in container["volumeMounts"]
                if not mount["name"].startswith("kube-api")
            ],
        }

    spec["volumes"] = [v for v in spec["volumes"] if not v["name"].startswith("kube-api")]
    containers = [own(c) for c in spec["containers"]]
    init = [own(c) for c in spec["initContainers"]]
    metadata: dict[str, Any] = {
        "name": gateway.name,
        "namespace": SESSIONS,
        "labels": running["metadata"]["labels"],
    }

    def changed(**changes: Any) -> dict[str, Any]:  # noqa: ANN401
        return {
            "apiVersion": "v1",
            "kind": "Pod",
            "metadata": changes.pop("metadata", metadata),
            "spec": {**spec, "containers": containers, "initContainers": init, **changes},
        }

    main = containers[0]
    # The running pod's shape passes admission and is refused only because it exists.
    returncode, refusal = _as_control(gateway.cluster, changed())
    assert returncode != 0
    assert "already exists" in refusal, refusal
    cases = [
        (
            "hosted gateway image",
            changed(containers=[{**main, "image": "registry.k8s.io/pause:3.10.1"}]),
        ),
        (
            "fixed arguments",
            changed(
                containers=[
                    {**main, "args": ["sh", "-c", "cat /etc/heartwood/deployment/client-secret"]}
                ]
            ),
        ),
        ("fixed arguments", changed(containers=[{**main, "command": ["sh", "-c", "env"]}])),
        (
            "exactly the volumes and paths",
            changed(
                containers=[
                    {
                        **main,
                        "volumeMounts": [
                            *main["volumeMounts"],
                            {"name": "source", "mountPath": "/source"},
                        ],
                    }
                ]
            ),
        ),
        (
            "mounts only its session's Secret",
            changed(
                volumes=[
                    v
                    if v["name"] != "source"
                    else {"name": "source", "secret": {"secretName": "hw-gw-0000000000000000"}}
                    for v in spec["volumes"]
                ]
            ),
        ),
        ("hw-gw-<session>", changed(serviceAccountName="default")),
        ("host name hw-gw-<session>", changed(hostname="hw-gw-0000000000000000")),
        ("host name hw-gw-<session>", changed(subdomain="other")),
        ("PodSecurity", changed(hostNetwork=True)),
        (
            "no exec probe",
            changed(containers=[{**main, "livenessProbe": {"exec": {"command": ["true"]}}}]),
        ),
        # An environment variable of JupyterHub's servers, admitted only for the Hub.
        (
            "sets only HOME",
            changed(
                containers=[
                    {**main, "env": [*main["env"], {"name": "JUPYTERHUB_API_TOKEN", "value": "x"}]}
                ]
            ),
        ),
        (
            "sets only HOME",
            changed(
                containers=[
                    {
                        **main,
                        "env": [
                            *main["env"],
                            {
                                "name": "LEAK",
                                "valueFrom": {"secretKeyRef": {"name": gateway.name, "key": "x"}},
                            },
                        ],
                    }
                ]
            ),
        ),
        (
            "no lifecycle hook",
            changed(
                containers=[{**main, "lifecycle": {"postStart": {"exec": {"command": ["true"]}}}}]
            ),
        ),
        (
            "default termination message",
            changed(
                containers=[
                    {**main, "terminationMessagePath": "/etc/heartwood/deployment/client-secret"}
                ]
            ),
        ),
        (
            "exactly the volumes and paths",
            changed(
                containers=[
                    {
                        **main,
                        "volumeMounts": [
                            {**m, "name": "work", "subPath": "deployment"}
                            if m["mountPath"] == "/research"
                            else m
                            for m in main["volumeMounts"]
                        ],
                    }
                ]
            ),
        ),
        (
            "exactly the volumes and paths",
            changed(
                initContainers=[
                    {
                        **init[0],
                        "volumeMounts": [
                            {**m, "name": "home"} if m["mountPath"] == "/etc/heartwood/work" else m
                            for m in init[0]["volumeMounts"]
                        ],
                    }
                ]
            ),
        ),
        ("configuration script", changed(initContainers=[{**init[0], "restartPolicy": "Always"}])),
        ("cluster's DNS", changed(hostAliases=[{"ip": "10.0.0.1", "hostnames": ["keycloak"]}])),
        (
            "its ServiceAccount token",
            changed(
                volumes=[
                    *spec["volumes"],
                    {
                        "name": "kube-api-access-x",
                        "projected": {"sources": [{"secret": {"name": gateway.name}}]},
                    },
                ]
            ),
        ),
        (
            "no annotation",
            changed(metadata={**metadata, "annotations": {"k8s.v1.cni.cncf.io/networks": "other"}}),
        ),
        # A label of JupyterHub's servers, admitted only for the Hub.
        (
            "only its session labels",
            changed(
                metadata={
                    **metadata,
                    "labels": {**metadata["labels"], "hub.jupyter.org/username": "x"},
                }
            ),
        ),
        # The restricted Pod Security Standard of the namespace refuses it first.
        (
            "PodSecurity",
            changed(containers=[{**main, "ports": [{"containerPort": 8888, "hostPort": 8888}]}]),
        ),
        # Another session's name: one pod per session.
        ("whose name it has", changed(metadata={**metadata, "name": "hw-gw-0000000000000000"})),
    ]
    for message, document in cases:
        returncode, refusal = _as_control(gateway.cluster, document)
        assert returncode != 0, message
        assert message in refusal, refusal
    claim = {
        "apiVersion": "v1",
        "kind": "PersistentVolumeClaim",
        "metadata": {"name": f"hw-home-{gateway.session}x", "namespace": SESSIONS},
        "spec": {
            "accessModes": ["ReadWriteOnce"],
            "resources": {"requests": {"storage": "1Gi"}},
            "dataSource": {"kind": "PersistentVolumeClaim", "name": f"hw-home-{gateway.session}"},
        },
    }
    _refused(gateway.cluster, claim, "name no data source")


def _restart_control(cluster: Cluster) -> None:
    result = cluster.kubectl("delete", f"--namespace={PLATFORM}", "pod", _CONTROL_POD, "--wait")
    assert result.returncode == 0, result.stderr
    status = cluster.kubectl(
        "rollout",
        "status",
        f"--namespace={PLATFORM}",
        "statefulset/heartwood-control",
        "--timeout=300s",
    )
    assert status.returncode == 0, status.stderr


def test_a_restart_restores_the_route_without_restarting_the_gateway(gateway: Session) -> None:
    before = gateway.pod_object()
    assert before is not None
    deleted = gateway.cluster.kubectl("delete", f"--namespace={SESSIONS}", _ROUTES, gateway.name)
    assert deleted.returncode == 0, deleted.stderr
    _restart_control(gateway.cluster)
    _poll("the restored route", lambda: gateway.objects()[_ROUTES])
    after = gateway.pod_object()
    assert after is not None
    assert after["metadata"]["uid"] == before["metadata"]["uid"]
    assert (
        after["status"]["containerStatuses"][0]["restartCount"]
        == (before["status"]["containerStatuses"][0]["restartCount"])
    )
    _served(gateway, Browser(gateway.cluster, gateway.pod, "researcher-one"))


def test_a_launch_interrupted_by_a_restart_yields_one_gateway(gateway: Session) -> None:
    status, answer = gateway.operation("session.stop")
    assert status == 200, answer
    _poll("the stopped pod's removal", lambda: gateway.pod_object() is None)
    with private_file(
        gateway.cluster,
        gateway.pod,
        f"Authorization: Bearer {_console_token(gateway.cluster, gateway.pod)}",
    ) as headers:
        launching = subprocess.Popen(
            [
                "kubectl",
                "--context",
                gateway.cluster.context,
                "exec",
                f"--namespace={SESSIONS}",
                gateway.pod,
                "--",
                "curl",
                "--silent",
                "--max-time",
                "300",
                "--cacert",
                "/etc/platform-ca/ca.crt",
                "--header",
                f"@{headers}",
                "--header",
                "Content-Type: application/json",
                "--data-binary",
                json.dumps({"kind": "session.launch", "project": "demo"}),
                f"{CONTROL}/v1/operations",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            # The launch rewrites the gateway Secret before it creates the claim and the pod.
            _poll(
                "the launch writing the gateway Secret",
                lambda: (
                    gateway.cluster.kubectl(
                        "get", f"--namespace={SESSIONS}", "secret", gateway.name
                    ).returncode
                    == 0
                ),
            )
            _restart_control(gateway.cluster)
        finally:
            launching.wait(timeout=360)
    relaunched = _launch(gateway.cluster, gateway.pod)
    relaunched.wait_ready()
    assert relaunched.session == gateway.session
    objects = gateway.objects()
    assert {kind: len(items) for kind, items in objects.items()} == dict.fromkeys(_KINDS, 1)
    _served(gateway, Browser(gateway.cluster, gateway.pod, "researcher-one"))
