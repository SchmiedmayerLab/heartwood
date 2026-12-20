# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""Hosted gateways that the control service runs behind the Gateway API.

The first researcher, an administrator, launches a session in project demo with a console
token. The researcher's browser, curl in a probe pod, reaches the gateway at the
session's own host through the chart's Gateway, which Envoy Gateway serves. The data
plane applies a changed route or policy after a few seconds, so every check of what it
serves polls.
"""

from __future__ import annotations

import json
import subprocess
import tempfile
import time
from collections.abc import Iterator
from typing import Any
from urllib.parse import parse_qs, urlsplit

import console
import pytest
from browser import DOMAIN, Browser, Server, poll
from console import CONSOLE
from identity import (
    CONTROL,
    FOURTH,
    PLATFORM,
    SECOND,
    SESSIONS,
    console_token,
    curl,
    operation,
    private_file,
    probe,
    request,
)
from kube import CONTROL as CONTROL_ACCOUNT
from kube import Cluster, require_refusal, without_node_topology

_ROUTES = "httproutes.gateway.networking.k8s.io"
_POLICIES = "backendtlspolicies.gateway.networking.k8s.io"
_KINDS = ("pod", "persistentvolumeclaim", "service", _ROUTES, _POLICIES)
_CONTROL_POD = "heartwood-control-0"
# The interpreter of the platform services image.
_PYTHON = "/opt/heartwood-platform/.venv/bin/python"
# The chart's Gateway and the namespace and Service of its Envoy Gateway data plane, which
# the cluster prerequisites install.
_GATEWAY = "heartwood-sessions"
_DATA_PLANE_NAMESPACE = "envoy-gateway-system"
_DATA_PLANE = f"heartwood-sessions-gateway.{_DATA_PLANE_NAMESPACE}.svc.cluster.local"
_DATA_PLANE_PODS = (
    f"--selector=gateway.envoyproxy.io/owning-gateway-name={_GATEWAY},"
    f"gateway.envoyproxy.io/owning-gateway-namespace={PLATFORM}"
)


def _json(cluster: Cluster, *arguments: str) -> Any:  # noqa: ANN401
    result = cluster.kubectl("get", *arguments, "--output=json")
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def _objects(gateway: Server) -> dict[str, list[dict[str, Any]]]:
    """The objects of each gateway kind that carry the session's label."""
    return {
        kind: _json(
            gateway.browser.cluster,
            f"--namespace={SESSIONS}",
            kind,
            f"--selector=heartwood.platform/session={gateway.session}",
        )["items"]
        for kind in _KINDS
    }


@pytest.fixture(scope="module")
def gateway(cluster: Cluster, probe_image: str) -> Iterator[Server]:
    with probe(cluster, "hw-gateways-probe", probe_image) as pod:
        launched = Server(Browser(cluster, pod, "researcher-one"), "demo")
        try:
            launched.start()
            yield launched
        finally:
            launched.remove()


def _served(gateway: Server, browser: Browser) -> tuple[int, str, str]:
    """Wait until the data plane routes the session host to the gateway."""

    def routed() -> tuple[int, str, str] | None:
        try:
            answer = browser.get(f"{gateway.origin}/")
        except AssertionError:
            return None
        return answer if answer[0] in {302, 303, 307} else None

    return poll("the route serving the session host", routed)


def _sign_in(gateway: Server, browser: Browser) -> tuple[int, str, str]:
    """Sign in at the gateway through Keycloak; return the gateway's callback answer."""
    _served(gateway, browser)
    return browser.sign_in_to_gateway(gateway.origin)


def _capability(gateway: Server, browser: Browser) -> str:
    """Sign in at the gateway and exchange the launch token for a capability."""
    _served(gateway, browser)
    return browser.launch(gateway.origin)


def test_a_launch_creates_one_of_each_gateway_object(gateway: Server) -> None:
    objects = _objects(gateway)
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
        found = _json(gateway.browser.cluster, f"--namespace={SESSIONS}", kind, gateway.name)
        conditions = {
            (condition["type"], condition["status"])
            for parent in found.get("status", {}).get(field, [])
            for condition in parent.get("conditions", [])
        }
        return {("Accepted", "True"), ("ResolvedRefs", "True")} <= conditions

    poll("the route being accepted", lambda: accepted(_ROUTES, "parents"))
    poll("the BackendTLSPolicy being accepted", lambda: accepted(_POLICIES, "ancestors"))
    # The provisioned session: its namespace, its ready OpenShell gateway and the gateway
    # Secret, which only the init container mounts.
    cluster = gateway.browser.cluster
    namespace = _json(cluster, "namespace", f"hw-s-{gateway.session}")
    assert namespace["metadata"]["labels"]["pod-security.kubernetes.io/enforce"] == "restricted"
    openshell = _json(cluster, f"--namespace=hw-s-{gateway.session}", "statefulset", "openshell")
    assert openshell["status"]["readyReplicas"] == 1
    assert _json(cluster, f"--namespace={SESSIONS}", "secret", gateway.name)
    (pod,) = objects["pod"]
    spec = pod["spec"]
    assert spec["serviceAccountName"] == gateway.name
    (mounted,) = [volume["name"] for volume in spec["volumes"] if "secret" in volume]
    assert mounted not in {mount["name"] for mount in spec["containers"][0]["volumeMounts"]}
    assert mounted in {mount["name"] for mount in spec["initContainers"][0]["volumeMounts"]}
    # The gateway checked its OpenShell gateway's deletion capabilities before serving.
    log = cluster.kubectl(
        "logs",
        f"--namespace={SESSIONS}",
        gateway.name,
        f"--container={spec['containers'][0]['name']}",
    )
    assert "Heartwood is served at" in log.stdout, log.stdout[-2000:]
    assert "HW-WORKER-001" not in log.stdout


def test_the_researcher_opens_the_gateway_at_the_session_host(gateway: Server) -> None:
    browser = Browser(gateway.browser.cluster, gateway.browser.pod, "researcher-one")
    capability = _capability(gateway, browser)
    status, _, page = browser.get(f"{gateway.origin}/")
    assert status == 200
    assert "<title>" in page
    status, sessions = browser.api(gateway.origin, "GET", "/sessions", capability)
    assert status == 200, sessions


def test_a_second_researcher_is_refused_at_the_first_researchers_host(gateway: Server) -> None:
    second = Browser(gateway.browser.cluster, gateway.browser.pod, "researcher-two")
    status, _, body = _sign_in(gateway, second)
    assert status == 403
    assert "HW-INGRESS-004" in body
    status, answer = second.api(gateway.origin, "GET", "/sessions", None)
    assert status == 401, answer


def test_a_console_sign_out_closes_the_gateway_stream_within_the_check_interval(
    gateway: Server,
) -> None:
    configuration = _json(
        gateway.browser.cluster, f"--namespace={PLATFORM}", "configmap", "heartwood-control"
    )
    interval = json.loads(configuration["data"]["configuration.json"])["hosted"][
        "session_check_seconds"
    ]
    browser = Browser(gateway.browser.cluster, gateway.browser.pod, "researcher-one")
    status, location, _ = _sign_in(gateway, browser)
    assert status in {302, 303}, status
    # The gateway at the root of its https origin sets only __Host- cookies.
    assert browser.cookie("__Host-heartwood-login") == "1"
    token = parse_qs(urlsplit(location).fragment)["launch"][0]
    status, answer = browser.api(gateway.origin, "POST", "/launch", None, {"token": token})
    assert status == 200, answer
    capability = answer["capability"]
    status, created = browser.api(
        gateway.origin, "POST", "/sessions", capability, {"title": "Sign-out check"}
    )
    assert status == 201, created
    conversation = created["session_id"]
    # The console's sign-in returns at once with the Keycloak session of the gateway's.
    console.sign_in(browser)
    with (
        private_file(
            gateway.browser.cluster,
            gateway.browser.pod,
            f"X-Heartwood-Capability: {capability}\nOrigin: {gateway.origin}",
        ) as headers,
        tempfile.TemporaryFile() as output,
    ):
        stream = subprocess.Popen(
            [
                "kubectl",
                "--context",
                gateway.browser.cluster.context,
                "exec",
                f"--namespace={SESSIONS}",
                gateway.browser.pod,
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

            poll("the first snapshot", lambda: b'"projection"' in received(), timeout=60)
            # Two intervals in which the open stream keeps the sign-in through refreshes.
            time.sleep(2 * interval + 1)
            assert stream.poll() is None, received()[-300:]
            # The console's sign-out ends the Keycloak session with the console's refresh token.
            status, signed_out = console.change(
                browser, "/api/sign-out", {}, csrf=console.csrf(browser)
            )
            started = time.monotonic()
            assert (status, signed_out) == (200, {"signed_out": True})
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
    status, refused = browser.api(gateway.origin, "GET", "/sessions", capability)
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


def test_the_control_service_reads_the_activity_over_mutual_tls(gateway: Server) -> None:
    report = _activity_from_control(gateway.browser.cluster, gateway.name)
    assert report["schema_version"] == "heartwood.gateway-activity.v1"
    assert report["admission"] == "open"


def test_the_gateway_ports_refuse_pods_other_than_the_data_plane_and_the_control_service(
    gateway: Server,
) -> None:
    pod = gateway.pod_object()
    assert pod is not None
    address = pod["status"]["podIP"]
    # Positive controls first: the data plane reaches the web port through the route, the
    # control service the activity port, and the probe pod a target that its policies allow.
    browser = Browser(gateway.browser.cluster, gateway.browser.pod, "researcher-one")
    _served(gateway, browser)
    _activity_from_control(gateway.browser.cluster, gateway.name)
    reachable = f"heartwood-control.{PLATFORM}.svc.cluster.local:8443"
    assert _connect(gateway.browser.cluster, gateway.browser.pod, reachable) == "connected"
    for port in (8888, 8444):
        assert _blocked(gateway.browser.cluster, gateway.browser.pod, f"{address}:{port}"), port


def test_the_activity_listener_refuses_a_client_without_the_certificate(gateway: Server) -> None:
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
    result = gateway.browser.cluster.kubectl(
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


def _refused(
    cluster: Cluster, document: dict[str, Any], message: str, cluster_refusal: str | None = None
) -> None:
    returncode, refusal = _as_control(cluster, document)
    assert returncode != 0, "the object was admitted"
    require_refusal(cluster, refusal, message, cluster_refusal=cluster_refusal)


_ROUTE = "sends only that session's host"
_POLICY = "verifies that session's Service under the gateway's name"
_SERVICE = "selects only that session's gateway pod"
_ANNOTATED = "without annotations and changes none"
_ANNOTATIONS = {"metadata.example/annotation": "x"}
# GKE's webhook that parses the NEG annotation of a Service, and refuses a malformed value
# before the platform's policy.
_NEG = "cloud.google.com/neg"
_NEG_WEBHOOK = 'admission webhook "neg-annotation.common-webhooks.networking.gke.io"'


def changed_annotation_values(value: str) -> list[str]:
    """Other values of a configured annotation, for the refusal of each.

    A value that is a JSON object of flags also gets that object with each flag inverted,
    which a cluster that parses the annotation admits, so that the platform's policy
    decides it on every cluster.
    """
    values = ["changed"]
    try:
        parsed = json.loads(value)
    except ValueError:
        return values
    if isinstance(parsed, dict) and parsed and all(isinstance(v, bool) for v in parsed.values()):
        values.append(json.dumps({key: not flag for key, flag in parsed.items()}))
    return values


def test_routes_are_pinned_to_their_session(gateway: Server) -> None:
    route = _json(gateway.browser.cluster, f"--namespace={SESSIONS}", _ROUTES, gateway.name)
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
                "hostnames": changes.get("hostnames", [f"{other}.{DOMAIN}"]),
            },
        }

    backend = {**spec["rules"][0]["backendRefs"][0], "name": f"hw-gw-{other}"}
    # The route of a session named like its host and Service is admitted.
    assert _as_control(gateway.browser.cluster, case(rule={"backendRefs": [backend]})) == (0, "")
    cases = [
        # Another session's host.
        case(hostnames=[f"{gateway.session}.{DOMAIN}"], rule={"backendRefs": [backend]}),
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
        _refused(gateway.browser.cluster, document, _ROUTE)
    annotated = case(rule={"backendRefs": [backend]})
    annotated["metadata"] = {**annotated["metadata"], "annotations": _ANNOTATIONS}
    _refused(gateway.browser.cluster, annotated, _ANNOTATED)


def test_the_control_service_keeps_annotations_that_another_party_set(gateway: Server) -> None:
    """Another party annotates the session's route; the service's re-apply keeps it."""
    route = _json(gateway.browser.cluster, f"--namespace={SESSIONS}", _ROUTES, gateway.name)
    target = (f"--namespace={SESSIONS}", f"{_ROUTES}/{gateway.name}")
    annotated = gateway.browser.cluster.kubectl("annotate", *target, "metadata.example/owner=other")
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
            return gateway.browser.cluster.kubectl(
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
        gateway.browser.cluster.kubectl("annotate", *target, "metadata.example/owner-")


def test_a_reference_grant_is_refused_in_the_sessions_namespace(gateway: Server) -> None:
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
    result = gateway.browser.cluster.kubectl(
        "create", "--dry-run=server", "--filename", "-", document=grant
    )
    assert result.returncode != 0
    assert "and no ReferenceGrant" in result.stderr, result.stderr


def test_other_gateway_api_kinds_are_refused_in_the_sessions_namespace(gateway: Server) -> None:
    route = {
        "apiVersion": "gateway.networking.k8s.io/v1",
        "kind": "GRPCRoute",
        "metadata": {"name": f"{gateway.name}-grpc", "namespace": SESSIONS},
        "spec": {
            "parentRefs": [{"name": "heartwood-sessions", "namespace": PLATFORM}],
            "hostnames": [f"{gateway.session}.{DOMAIN}"],
            "rules": [{"backendRefs": [{"name": gateway.name, "port": 8888}]}],
        },
    }
    for actor in (None, CONTROL_ACCOUNT):
        arguments = ["create", "--dry-run=server", "--filename", "-"]
        result = gateway.browser.cluster.kubectl(*arguments, actor=actor, document=route)
        assert result.returncode != 0
        # The control service has no right to create one; the administrator is refused
        # at admission.
        assert "only HTTPRoutes and BackendTLSPolicies" in result.stderr or (
            actor is not None and "forbidden" in result.stderr.lower()
        ), result.stderr


def test_services_and_backend_policies_are_pinned_to_their_session(gateway: Server) -> None:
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
    assert _as_control(gateway.browser.cluster, own) == (0, "")
    _refused(
        gateway.browser.cluster,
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
        gateway.browser.cluster,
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
        gateway.browser.cluster,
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
        gateway.browser.cluster,
        {**own, "metadata": {**own["metadata"], "annotations": _ANNOTATIONS}},
        _ANNOTATED,
    )
    policy = _json(gateway.browser.cluster, f"--namespace={SESSIONS}", _POLICIES, gateway.name)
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
    assert _as_control(gateway.browser.cluster, own_policy) == (0, "")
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
            gateway.browser.cluster,
            {**own_policy, "spec": {**own_policy["spec"], **changed}},
            _POLICY,
        )
    _refused(
        gateway.browser.cluster,
        {**own_policy, "metadata": {**own_policy["metadata"], "annotations": _ANNOTATIONS}},
        _ANNOTATED,
    )


def _cluster_service_annotations(cluster: Cluster) -> dict[str, str]:
    """The annotations of control.gateways.clusterServiceAnnotations, from the installed rule.

    The rule compares a new Service's annotations with these as a JSON object literal; a
    rule without that comparison was installed with none configured.
    """
    policy = _json(cluster, "validatingadmissionpolicy", "heartwood-session-routes")
    marker = "variables.resource == 'services' && object.metadata.annotations == "
    for validation in policy["spec"]["validations"]:
        expression = validation["expression"]
        if _ANNOTATED in validation.get("message", "") and marker in expression:
            start = expression.index(marker) + len(marker)
            configured, _ = json.JSONDecoder().raw_decode(expression, start)
            assert isinstance(configured, dict), configured
            return configured
    return {}


def test_a_service_may_carry_exactly_the_annotations_the_cluster_adds(gateway: Server) -> None:
    """Holds with and without control.gateways.clusterServiceAnnotations set."""
    cluster = gateway.browser.cluster
    configured = _cluster_service_annotations(cluster)
    other = "0123456789abcdef"
    labels = {"heartwood.platform/session": other, "heartwood.platform/role": "hosted-gateway"}
    service: dict[str, Any] = {
        "apiVersion": "v1",
        "kind": "Service",
        "metadata": {"name": f"hw-gw-{other}", "namespace": SESSIONS, "labels": labels},
        "spec": {
            "selector": labels,
            "ports": [{"name": "https", "port": 8888, "targetPort": 8888}],
        },
    }

    def annotated(document: dict[str, Any], annotations: dict[str, str]) -> dict[str, Any]:
        return {**document, "metadata": {**document["metadata"], "annotations": annotations}}

    # Exactly the configured annotations, or none when none are configured.
    exact = annotated(service, configured) if configured else service
    assert _as_control(cluster, exact) == (0, "")
    # An extra key beside them.
    _refused(cluster, annotated(service, {**configured, **_ANNOTATIONS}), _ANNOTATED)
    # Another value of a configured key.
    for key, value in configured.items():
        for changed in changed_annotation_values(value):
            document = annotated(service, {**configured, key: changed})
            # Only the malformed value may meet GKE's webhook first.
            earlier = _NEG_WEBHOOK if (key, changed) == (_NEG, "changed") else None
            _refused(cluster, document, _ANNOTATED, earlier)
    # Routes carry no annotations, also not those configured for Services.
    route = _json(cluster, f"--namespace={SESSIONS}", _ROUTES, gateway.name)
    spec = route["spec"]
    backend = {**spec["rules"][0]["backendRefs"][0], "name": f"hw-gw-{other}"}
    own_route = {
        "apiVersion": route["apiVersion"],
        "kind": "HTTPRoute",
        "metadata": {"name": f"hw-gw-{other}", "namespace": SESSIONS},
        "spec": {
            **spec,
            "hostnames": [f"{other}.{DOMAIN}"],
            "rules": [{**spec["rules"][0], "backendRefs": [backend]}],
        },
    }
    assert _as_control(cluster, own_route) == (0, "")
    _refused(cluster, annotated(own_route, configured or _ANNOTATIONS), _ANNOTATED)


def test_the_control_service_creates_only_gateway_pods_of_the_admitted_shape(
    gateway: Server,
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
    # The labels that the control service gave the pod, without those of its binding.
    metadata: dict[str, Any] = {
        "name": gateway.name,
        "namespace": SESSIONS,
        "labels": without_node_topology(running["metadata"]["labels"]),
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
    returncode, refusal = _as_control(gateway.browser.cluster, changed())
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
        # An unexpected environment variable.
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
        # A foreign label.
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
        returncode, refusal = _as_control(gateway.browser.cluster, document)
        assert returncode != 0, message
        assert message in refusal, refusal
    # Outside heartwood-sessions the control service creates no pod, in the session's
    # namespace nor in the platform namespace. It also creates no claim in the platform
    # namespace. In hw-s-<session> it may create claims, because heartwood-session-control
    # gives it the session's project data volumes, so no claim case is tried there.
    pause = {"containers": [{"name": "c", "image": "registry.k8s.io/pause:3.10.1"}]}
    claim_spec = {"accessModes": ["ReadWriteOnce"], "resources": {"requests": {"storage": "1Gi"}}}
    for kind, resource, namespace, kind_spec in (
        ("Pod", "pods", f"hw-s-{gateway.session}", pause),
        ("Pod", "pods", PLATFORM, pause),
        ("PersistentVolumeClaim", "persistentvolumeclaims", PLATFORM, claim_spec),
    ):
        document = {
            "apiVersion": "v1",
            "kind": kind,
            "metadata": {"name": f"hw-gw-{gateway.session}", "namespace": namespace},
            "spec": kind_spec,
        }
        returncode, refusal = _as_control(gateway.browser.cluster, document)
        assert returncode != 0, (kind, namespace)
        assert "Forbidden" in refusal, refusal
        assert f'cannot create resource "{resource}"' in refusal, refusal
    claim: dict[str, Any] = {
        "apiVersion": "v1",
        "kind": "PersistentVolumeClaim",
        "metadata": {"name": f"hw-home-{gateway.session}x", "namespace": SESSIONS},
        "spec": claim_spec,
    }
    returncode, refusal = _as_control(gateway.browser.cluster, claim)
    assert returncode == 0, refusal
    claim_shape = (
        "gateway volume claims are named hw-home-<session> and name no data source or volume"
    )
    claim_scope = (
        "the control service writes only objects named hw-gw-<session>, "
        f"and volume claims named hw-home-<session>, in {SESSIONS}"
    )
    returncode, refusal = _as_control(
        gateway.browser.cluster,
        {**claim, "metadata": {**claim["metadata"], "name": "hw-data-other"}},
    )
    assert returncode != 0, "the wrong-prefix claim was admitted"
    assert claim_scope in refusal or claim_shape in refusal, refusal
    _refused(
        gateway.browser.cluster,
        {**claim, "metadata": {**claim["metadata"], "name": "hw-home-bad-name"}},
        claim_shape,
    )
    source = {"kind": "PersistentVolumeClaim", "name": f"hw-home-{gateway.session}"}
    for override in (
        {"volumeName": "pvc-other"},
        {"selector": {"matchLabels": {"volume": "other"}}},
        {"dataSource": source},
        {"dataSourceRef": source},
    ):
        _refused(
            gateway.browser.cluster,
            {**claim, "spec": {**claim_spec, **override}},
            claim_shape,
        )


def test_the_gateway_serves_only_https(gateway: Server, record_property: Any) -> None:  # noqa: ANN401
    """The Gateway has only HTTPS listeners, and plain HTTP to its data plane gets no page."""
    cluster = gateway.browser.cluster
    found = _json(
        cluster, f"--namespace={PLATFORM}", "gateways.gateway.networking.k8s.io", _GATEWAY
    )
    assert {(item["protocol"], item["port"]) for item in found["spec"]["listeners"]} == {
        ("HTTPS", 443)
    }
    # The positive control: the same probe reaches the data plane over HTTPS.
    _served(gateway, gateway.browser)
    host = urlsplit(gateway.origin).hostname
    outcomes = {}
    for url in (f"http://{host}/", f"http://{host}:443/"):
        result = cluster.kubectl(
            "exec", f"--namespace={SESSIONS}", gateway.browser.pod, "--",
            "curl", "--silent", "--max-time", "10", "--output", "/dev/null",
            "--write-out", "%{http_code}", url,
        )  # fmt: skip
        outcomes[url] = (result.returncode, result.stdout.strip())
    record_property("plain_http", json.dumps(outcomes))
    # Port 80 has no listener: curl's exit status 7 is a refused connection and 28 a timeout.
    assert outcomes[f"http://{host}/"][0] in {7, 28}, outcomes
    # The TLS listener answers a plain request with no HTTP status.
    assert outcomes[f"http://{host}:443/"][1] in {"", "000"}, outcomes


# Run in the control service's container: a plain HTTP request to the gateway's activity
# port, and the names of the certificate that the port presents, verified against the
# platform CA.
_ACTIVITY_HOPS = """
import http.client, json, socket, ssl, sys
host = sys.argv[1]

def plain():
    connection = http.client.HTTPConnection(host, 8444, timeout=10)
    try:
        connection.request("GET", "/platform/activity")
        return connection.getresponse().status
    except (OSError, http.client.HTTPException) as error:
        return type(error).__name__
    finally:
        connection.close()

def names():
    context = ssl.create_default_context(cafile="/etc/heartwood-control/platform-ca/ca.crt")
    try:
        with socket.create_connection((host, 8444), timeout=10) as raw:
            with context.wrap_socket(raw, server_hostname=host) as wrapped:
                return sorted(value for _, value in wrapped.getpeercert()["subjectAltName"])
    except (ssl.SSLError, ConnectionResetError) as error:
        # The listener may refuse the handshake for the missing client certificate after
        # the certificate was already verified; the names are then read without it.
        return type(error).__name__

print(json.dumps({"plain": plain(), "names": names()}))
"""


def test_the_activity_port_answers_no_plain_http_and_carries_only_the_gateway_names(
    gateway: Server,
) -> None:
    cluster = gateway.browser.cluster
    host = f"{gateway.name}.hw-gateways.{SESSIONS}.svc"
    result = cluster.kubectl(
        "exec", f"--namespace={PLATFORM}", _CONTROL_POD, "--",
        _PYTHON, "-I", "-c", _ACTIVITY_HOPS, host,
    )  # fmt: skip
    assert result.returncode == 0, result.stderr[-500:]
    answers = json.loads(result.stdout)
    assert not isinstance(answers["plain"], int), answers
    # The certificate names the gateway under the gateways' Service alone.
    assert answers["names"] == sorted([host, f"{host}.cluster.local"]), answers


def test_the_data_plane_and_the_console_cannot_read_session_objects(gateway: Server) -> None:
    cluster = gateway.browser.cluster
    pods = _json(cluster, f"--namespace={_DATA_PLANE_NAMESPACE}", "pods", _DATA_PLANE_PODS)
    accounts = {pod["spec"].get("serviceAccountName", "default") for pod in pods["items"]}
    assert accounts, "no data plane pod"
    actors = [f"system:serviceaccount:{_DATA_PLANE_NAMESPACE}:{name}" for name in accounts]
    actors.append(f"system:serviceaccount:{PLATFORM}:heartwood-console")
    for actor in actors:
        for verb in ("get", "list", "watch"):
            for resource in ("secrets", "pods", "persistentvolumeclaims"):
                result = cluster.kubectl(
                    "auth", "can-i", verb, resource, f"--namespace={SESSIONS}", f"--as={actor}"
                )
                assert result.stdout.strip() == "no", (actor, verb, resource)
        refused = cluster.kubectl(
            "get", f"--namespace={SESSIONS}", "secret", gateway.name, f"--as={actor}"
        )
        assert refused.returncode != 0
        assert "Forbidden" in refused.stderr, actor


def _registered(cluster: Cluster, subject: str, project: str) -> bool:
    """Whether the control service's registry holds a session of a subject in a project."""
    query = (
        "import json, sqlite3, sys\n"
        "from pathlib import Path\n"
        "db = json.loads(Path('/etc/heartwood-control/configuration.json').read_text())"
        "['database']\n"
        "with sqlite3.connect(f'file:{db}?mode=ro', uri=True) as conn:\n"
        "    row = conn.execute('SELECT id FROM session WHERE subject=? AND project_id=?',"
        " sys.argv[1:]).fetchone()\n"
        "print('present' if row else 'absent')\n"
    )
    result = cluster.kubectl(
        "exec", f"--namespace={PLATFORM}", _CONTROL_POD, "--",
        _PYTHON, "-I", "-c", query, subject, project,
    )  # fmt: skip
    assert result.returncode == 0, "Could not read the registry"
    return result.stdout.strip() == "present"


def _session_names(cluster: Cluster) -> set[str]:
    """The gateway Secrets and pods of heartwood-sessions and the session namespaces."""
    secrets = _json(cluster, f"--namespace={SESSIONS}", "secrets")["items"]
    pods = _json(cluster, f"--namespace={SESSIONS}", "pods")["items"]
    namespaces = _json(cluster, "namespaces")["items"]
    return {
        *(
            f"secret/{i['metadata']['name']}"
            for i in secrets
            if i["metadata"]["name"].startswith("hw-gw-")
        ),
        *(
            f"pod/{i['metadata']['name']}"
            for i in pods
            if i["metadata"]["name"].startswith("hw-gw-")
        ),
        *(
            f"namespace/{i['metadata']['name']}"
            for i in namespaces
            if i["metadata"]["name"].startswith("hw-s-")
        ),
    }


def test_a_refused_launch_prepares_no_session(gateway: Server) -> None:
    cluster, pod = gateway.browser.cluster, gateway.browser.pod
    before = _session_names(cluster)
    # The fourth researcher is a member of no project, the second no member of small.
    for username, subject, project in (
        ("researcher-four", FOURTH, "demo"),
        ("researcher-two", SECOND, "small"),
    ):
        status, answer = operation(cluster, pod, username, "session.launch", project)
        assert (status, answer) == (403, {"error": "not a member of the project"})
        assert not _registered(cluster, subject, project)
    assert _session_names(cluster) == before


def _host_outcome(browser: Browser, url: str) -> str:
    """Request ``url`` at the data plane; name what answered.

    "gateway" is a gateway's redirect to its sign-in, "tls" a failed handshake, and
    otherwise the answer's status.
    """
    try:
        status, location, _ = browser.get(url, "--connect-to", f"::{_DATA_PLANE}:443")
    except AssertionError:
        return "tls"
    if status in {302, 303, 307} and "identity/login" in location:
        return "gateway"
    return str(status)


def test_malformed_session_hosts_reach_no_other_gateway(
    gateway: Server,
    record_property: Any,  # noqa: ANN401
) -> None:
    """No gateway but the named session's answers a malformed session host.

    The outcome of each host is recorded.
    """
    browser = Browser(gateway.browser.cluster, gateway.browser.pod, "researcher-one")
    _served(gateway, browser)
    session = gateway.session
    own = {
        # Envoy matches hosts case-insensitively.
        f"https://{session.upper()}.{DOMAIN}/": {"gateway"},
        f"https://{session}.{DOMAIN}./": {"gateway", "tls", "404"},
    }
    other = [
        f"https://{session}0.{DOMAIN}/",
        f"https://{session[:-1]}.{DOMAIN}/",
        f"https://{'g' * 16}.{DOMAIN}/",
        f"https://{'0' * 16 if session != '0' * 16 else '1' * 16}.{DOMAIN}/",
        f"https://{session}.{session}.{DOMAIN}/",
        f"https://{DOMAIN}/",
    ]
    outcomes = {url: _host_outcome(browser, url) for url in [*own, *other]}
    record_property("malformed_hosts", json.dumps(outcomes))
    for url, expected in own.items():
        assert outcomes[url] in expected, (url, outcomes[url])
    for url in other:
        assert outcomes[url] in {"tls", "404"}, (url, outcomes[url])
    # Path segments that climb stay on the session's own gateway, which answers as itself.
    # curl removes dot segments unless --path-as-is keeps them, and the effective URL
    # shows that the request carries the path unchanged.
    paths = {}
    for path in ("/x/../sessions", "/x/%2e%2e/sessions", "/%2e%2e/sessions"):
        sent = curl(
            browser.cluster,
            browser.pod,
            "--path-as-is",
            "--output",
            "/dev/null",
            "--write-out",
            "%{url_effective}",
            gateway.origin + path,
        )
        assert urlsplit(sent.strip()).path == path, (path, sent)
        status, answer = browser.api(
            gateway.origin, "GET", path, gateway.capability, extra=("--path-as-is",)
        )
        paths[path] = {"sent": urlsplit(sent.strip()).path, "status": status}
        # The data plane normalizes the path, so the gateway answers its session list;
        # a path it keeps unnormalized reaches the same gateway, which answers 404.
        assert status in {200, 404}, (path, status, answer)
        assert isinstance(answer, dict), (path, status, answer)
    record_property("climbing_paths", json.dumps(paths))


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


def test_a_restart_restores_the_route_without_restarting_the_gateway(gateway: Server) -> None:
    before = gateway.pod_object()
    assert before is not None
    deleted = gateway.browser.cluster.kubectl(
        "delete", f"--namespace={SESSIONS}", _ROUTES, gateway.name
    )
    assert deleted.returncode == 0, deleted.stderr
    _restart_control(gateway.browser.cluster)
    poll("the restored route", lambda: _objects(gateway)[_ROUTES])
    after = gateway.pod_object()
    assert after is not None
    assert after["metadata"]["uid"] == before["metadata"]["uid"]
    assert (
        after["status"]["containerStatuses"][0]["restartCount"]
        == (before["status"]["containerStatuses"][0]["restartCount"])
    )
    _served(gateway, Browser(gateway.browser.cluster, gateway.browser.pod, "researcher-one"))


def test_a_launch_interrupted_by_a_restart_yields_one_gateway(gateway: Server) -> None:
    session = gateway.session
    gateway.stop()
    token = console_token(gateway.browser.cluster, gateway.browser.pod)
    launch = {"kind": "session.launch", "project": "demo"}
    status, review = request(
        gateway.browser.cluster,
        gateway.browser.pod,
        "POST",
        f"{CONTROL}/v1/operations/proposals",
        token,
        launch,
    )
    assert status == 200
    assert review["operation"] == launch
    with private_file(
        gateway.browser.cluster,
        gateway.browser.pod,
        f"Authorization: Bearer {token}",
    ) as headers:
        launching = subprocess.Popen(
            [
                "kubectl",
                "--context",
                gateway.browser.cluster.context,
                "exec",
                f"--namespace={SESSIONS}",
                gateway.browser.pod,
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
                json.dumps({"operation": launch, "proposal_sha256": review["proposal_sha256"]}),
                f"{CONTROL}/v1/operations",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            # The launch rewrites the gateway Secret before it creates the claim and the pod.
            poll(
                "the launch writing the gateway Secret",
                lambda: (
                    gateway.browser.cluster.kubectl(
                        "get", f"--namespace={SESSIONS}", "secret", gateway.name
                    ).returncode
                    == 0
                ),
            )
            _restart_control(gateway.browser.cluster)
        finally:
            launching.wait(timeout=360)
    gateway.start()
    assert gateway.session == session
    objects = _objects(gateway)
    assert {kind: len(items) for kind, items in objects.items()} == dict.fromkeys(_KINDS, 1)
    _served(gateway, Browser(gateway.browser.cluster, gateway.browser.pod, "researcher-one"))


def test_a_data_plane_and_console_restart_keeps_the_gateway_and_its_sign_in(
    gateway: Server,
) -> None:
    cluster = gateway.browser.cluster
    browser = Browser(cluster, gateway.browser.pod, "researcher-one")
    console.sign_in(browser)
    # The gateway's sign-in returns at once with the Keycloak session of the console's.
    capability = _capability(gateway, browser)
    before = gateway.uid()
    deleted = cluster.kubectl(
        "delete", f"--namespace={_DATA_PLANE_NAMESPACE}", "pods", _DATA_PLANE_PODS, "--wait"
    )
    assert deleted.returncode == 0, deleted.stderr
    restarted = cluster.kubectl(
        "rollout", "restart", f"--namespace={PLATFORM}", "deployment/heartwood-console"
    )
    assert restarted.returncode == 0, restarted.stderr
    ready = cluster.kubectl(
        "rollout", "status", f"--namespace={PLATFORM}", "deployment/heartwood-console",
        "--timeout=300s",
    )  # fmt: skip
    assert ready.returncode == 0, ready.stderr

    def answered() -> bool:
        try:
            return browser.api(gateway.origin, "GET", "/sessions", capability)[0] == 200
        except AssertionError:
            return False

    # The new data plane serves the route again, and the gateway kept the sign-in.
    poll("the route serving the session host after the restart", answered, timeout=300)
    assert gateway.uid() == before

    def signed_out() -> bool:
        try:
            return console.session(browser)[0] == 401
        except AssertionError:
            return False

    # The console asks for a new sign-in, which Keycloak's session answers without a
    # password.
    poll("the console serving after the restart", signed_out)
    status, started, _ = console.fetch(browser, f"{CONSOLE}/oauth/sign-in")
    assert status == 302, status
    status, callback, _ = browser.get(started["location"][0])
    assert status == 302, "Keycloak asked for the password"
    status, _, _ = console.fetch(browser, callback)
    assert status == 302, status
    assert console.session(browser)[0] == 200
