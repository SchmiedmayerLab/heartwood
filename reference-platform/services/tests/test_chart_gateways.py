# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""The chart's hosted gateways behind the Gateway API."""

from __future__ import annotations

import base64
import json
import ssl
import subprocess
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast
from unittest.mock import MagicMock

import httpx
import pytest
import yaml
from cryptography import x509
from heartwood_platform.control import __main__ as control_main
from heartwood_platform.control.__main__ import ActivityClientSettings
from heartwood_platform.control.__main__ import Settings as ControlSettings
from heartwood_platform.control.idle import SessionLimits
from test_chart import _CHART, _TEMPLATE, _named

_GATEWAY_OBJECTS = {
    ("Gateway", "heartwood-sessions"),
    ("Secret", "heartwood-sessions-tls"),
    ("Secret", "heartwood-activity-client"),
    ("ValidatingAdmissionPolicy", "heartwood-control-gateways"),
    ("ValidatingAdmissionPolicy", "heartwood-session-routes"),
}


def _render(*values: str, extra: tuple[str, ...] = ()) -> list[dict[str, Any]]:
    arguments = [argument for name in values for argument in ("--values", str(_CHART / name))]
    output = subprocess.run(
        [*_TEMPLATE, *arguments, *extra], check=True, capture_output=True, text=True
    ).stdout
    return [item for item in yaml.safe_load_all(output) if item is not None]


@pytest.fixture(scope="module")
def objects() -> list[dict[str, Any]]:
    return _render("values-kind.yaml")


def _names(objects: list[dict[str, Any]]) -> set[tuple[str, str]]:
    return {(item["kind"], item["metadata"]["name"]) for item in objects}


def test_an_operator_gateway_renders_every_gateway_object_but_the_gateway() -> None:
    # values-gke.yaml leaves the Gateway to the operator.
    objects = _render("values-gke.yaml")
    assert _GATEWAY_OBJECTS - _names(objects) == {
        ("Gateway", "heartwood-sessions"),
        ("Secret", "heartwood-sessions-tls"),
    }
    configuration = json.loads(
        _named(objects, "ConfigMap", "heartwood-control")["data"]["configuration.json"]
    )
    assert configuration["gateways"]["origin_template"] == "https://{session}.sessions.example.test"


def test_the_kind_values_configure_the_control_service_to_run_the_gateways(
    objects: list[dict[str, Any]],
) -> None:
    assert _names(objects) >= _GATEWAY_OBJECTS
    text = _named(objects, "ConfigMap", "heartwood-control")["data"]["configuration.json"]
    settings = ControlSettings.model_validate_json(text)
    gateways = settings.gateways
    assert gateways is not None
    assert gateways.origin_template == "https://{session}.sessions.heartwood.test"
    assert (gateways.parent.name, gateways.parent.namespace, gateways.parent.section) == (
        "heartwood-sessions",
        "heartwood-platform",
        "https",
    )
    assert gateways.trusted_proxy_sources == ("10.244.0.0/16",)
    assert (gateways.limits.idle_seconds, gateways.limits.notice_seconds) == (3600, 300)
    # The projects idle and brief carry the limits of their tests.
    merged = {project.id: project.session_limits for project in settings.projects}
    assert (merged["demo"], merged["other"], merged["small"]) == (None, None, None)
    assert merged["idle"] is not None
    assert (merged["idle"].idle_seconds, merged["idle"].review_seconds) == (120, 120)
    assert merged["brief"] is not None
    assert (merged["brief"].maximum_seconds, merged["brief"].notice_seconds) == (420, 300)
    assert str(gateways.activity.certificate_file).startswith("/etc/heartwood-control/activity/")
    spec = _named(objects, "StatefulSet", "heartwood-control")["spec"]["template"]["spec"]
    mounts = {mount["name"]: mount for mount in spec["containers"][0]["volumeMounts"]}
    assert mounts["activity"]["mountPath"] == "/etc/heartwood-control/activity"
    assert {"name": "activity", "secret": {"secretName": "heartwood-activity-client"}} in spec[
        "volumes"
    ]


def test_the_activity_client_certificate_names_the_control_service(
    objects: list[dict[str, Any]],
) -> None:
    data = _named(objects, "Secret", "heartwood-activity-client")["data"]
    certificate = x509.load_pem_x509_certificate(base64.b64decode(data["tls.crt"]))
    authority = x509.load_pem_x509_certificate(base64.b64decode(data["ca.crt"]))
    assert certificate.subject.rfc4514_string() == "CN=heartwood-control"
    assert certificate.issuer == authority.subject
    platform = x509.load_pem_x509_certificate(
        _named(objects, "ConfigMap", "platform-ca", "heartwood-platform")["data"]["ca.crt"].encode()
    )
    # The activity authority is its own and not the platform CA.
    assert authority.subject != platform.subject


def test_the_gateway_presents_a_wildcard_certificate_and_takes_session_routes(
    objects: list[dict[str, Any]],
) -> None:
    gateway = _named(objects, "Gateway", "heartwood-sessions")
    listener, console = gateway["spec"]["listeners"]
    assert listener["hostname"] == "*.sessions.heartwood.test"
    assert listener["tls"]["certificateRefs"] == [
        {"group": "", "kind": "Secret", "name": "heartwood-sessions-tls"}
    ]
    assert listener["allowedRoutes"]["namespaces"]["selector"]["matchLabels"] == {
        "kubernetes.io/metadata.name": "heartwood-sessions"
    }
    data = _named(objects, "Secret", "heartwood-sessions-tls")["data"]
    certificate = x509.load_pem_x509_certificate(base64.b64decode(data["tls.crt"]))
    names = certificate.extensions.get_extension_for_class(x509.SubjectAlternativeName)
    assert names.value.get_values_for_type(x509.DNSName) == [
        "*.sessions.heartwood.test",
        "console.sessions.heartwood.test",
    ]
    # The console's listener takes only the chart's route in the release namespace.
    assert console["name"] == "console"
    assert console["hostname"] == "console.sessions.heartwood.test"
    assert console["tls"] == listener["tls"]
    assert console["allowedRoutes"]["namespaces"] == {"from": "Same"}
    # The data plane verifies the gateways against the platform CA in their namespace.
    sessions_ca = _named(objects, "ConfigMap", "platform-ca", "heartwood-sessions")
    platform_ca = _named(objects, "ConfigMap", "platform-ca", "heartwood-platform")
    assert sessions_ca["data"] == platform_ca["data"]


def test_the_control_service_may_write_the_gateway_objects_in_the_sessions_namespace(
    objects: list[dict[str, Any]],
) -> None:
    rules = _named(objects, "Role", "heartwood-control", "heartwood-sessions")["rules"]
    granted = {
        (group, resource): set(rule["verbs"])
        for rule in rules
        for group in rule["apiGroups"]
        for resource in rule["resources"]
    }
    assert granted[("", "pods")] == {"create", "get", "list", "delete"}
    assert granted[("", "persistentvolumeclaims")] == {"create", "delete"}
    assert granted[("", "services")] == {"create", "patch", "delete"}
    for resource in ("httproutes", "backendtlspolicies"):
        assert granted[("gateway.networking.k8s.io", resource)] == {"create", "patch", "delete"}
    assert ("", "secrets") in granted
    # Nothing reads Secrets there.
    assert "get" not in granted[("", "secrets")]


def test_the_gateway_ports_admit_only_the_data_plane_and_the_control_service(
    objects: list[dict[str, Any]],
) -> None:
    policy = _named(objects, "NetworkPolicy", "hosted-gateways", "heartwood-sessions")
    by_port: dict[int, list[dict[str, Any]]] = {}
    for rule in policy["spec"]["ingress"]:
        for port in rule["ports"]:
            by_port.setdefault(port["port"], []).extend(rule["from"])
    # The data plane alone.
    assert by_port[8888] == [
        {
            "namespaceSelector": {
                "matchLabels": {"kubernetes.io/metadata.name": "envoy-gateway-system"}
            },
            "podSelector": {
                "matchLabels": {
                    "app.kubernetes.io/name": "envoy",
                    "gateway.envoyproxy.io/owning-gateway-name": "heartwood-sessions",
                    "gateway.envoyproxy.io/owning-gateway-namespace": "heartwood-platform",
                }
            },
        }
    ]
    (control,) = by_port[8444]
    assert control["podSelector"]["matchLabels"]["app.kubernetes.io/component"] == "control"
    assert control["namespaceSelector"]["matchLabels"] == {
        "kubernetes.io/metadata.name": "heartwood-platform"
    }


def test_the_admission_policies_pin_the_session_routes(objects: list[dict[str, Any]]) -> None:
    routes = _named(objects, "ValidatingAdmissionPolicy", "heartwood-session-routes")
    text = json.dumps(routes["spec"]["validations"])
    assert "sessions.heartwood.test" in text
    assert "hw-gateways.heartwood-sessions.svc" in text
    rules = routes["spec"]["matchConstraints"]["resourceRules"]
    # Every Gateway API resource, so other route kinds and ReferenceGrants are refused.
    assert {"apiGroups": ["gateway.networking.k8s.io"], "apiVersions": ["*"]} | {
        "operations": ["CREATE", "UPDATE"],
        "resources": ["*"],
    } in rules
    # The control service creates its objects without annotations and leaves those that
    # another party set on an update.
    (annotations,) = [
        validation["expression"]
        for validation in routes["spec"]["validations"]
        if "annotations" in validation["expression"]
    ]
    assert "request.operation == 'CREATE'" in annotations
    assert "object.metadata.?annotations == oldObject.metadata.?annotations" in annotations
    assert "!has(object.metadata.annotations))" in annotations
    pods = _named(objects, "ValidatingAdmissionPolicy", "heartwood-control-gateways")
    (condition,) = pods["spec"]["matchConditions"]
    assert condition["expression"].endswith(":heartwood-control'")
    pod_text = json.dumps(pods["spec"]["validations"])
    assert "'HOME'" in pod_text
    scope = _named(objects, "ValidatingAdmissionPolicy", "heartwood-control-scope")
    assert "'httproutes'" in json.dumps(scope["spec"]["validations"])


def test_a_new_service_may_carry_the_annotations_the_cluster_adds() -> None:
    # GKE adds an annotation to every new Service, which the rule would otherwise refuse.
    routes = _named(
        _render("values-gke.yaml"), "ValidatingAdmissionPolicy", "heartwood-session-routes"
    )
    (annotations,) = [
        validation["expression"]
        for validation in routes["spec"]["validations"]
        if "annotations" in validation["expression"]
    ]
    assert (
        "(!has(object.metadata.annotations) || (variables.resource == 'services'"
        ' && object.metadata.annotations == {"cloud.google.com/neg":"{\\"ingress\\":true}"}))'
    ) in annotations
    assert "object.metadata.?annotations == oldObject.metadata.?annotations" in annotations


def test_a_project_carries_its_session_limits() -> None:
    objects = _render(
        "values-kind.yaml", extra=("--set", "projects[0].sessionLimits.idleSeconds=300")
    )
    text = _named(objects, "ConfigMap", "heartwood-control")["data"]["configuration.json"]
    assert json.loads(text)["projects"][0]["session_limits"] == {"idle_seconds": 300}


@pytest.mark.parametrize(
    ("setting", "message"),
    [
        ("control.gateways.sessionDomain=", "sessionDomain"),
        ("control.gateways.gateway.className=", "className"),
        ("control.gateways.gateway.namespace=elsewhere", "another namespace"),
        ("control.gateways.dataPlane.podLabels={}", "podLabels must select"),
        ("control.gateways.trustedProxySources=[]", "trustedProxySources must name"),
    ],
)
def test_incomplete_gateway_values_fail_the_rendering(setting: str, message: str) -> None:
    result = subprocess.run(
        [
            *_TEMPLATE,
            "--values",
            str(_CHART / "values-kind.yaml"),
            "--set-json" if setting.endswith(("{}", "[]")) else "--set",
            setting,
        ],
        capture_output=True,
        text=True,
    )
    assert result.returncode != 0
    assert message in result.stderr


def test_the_launch_and_the_culler_use_the_same_session_limits(
    objects: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    text = _named(objects, "ConfigMap", "heartwood-control")["data"]["configuration.json"]
    settings = ControlSettings.model_validate_json(text)
    calls: dict[str, tuple[tuple[object, ...], dict[str, object]]] = {}
    made: dict[str, MagicMock] = {}

    def recorder(name: str) -> Callable[..., MagicMock]:
        def record(*args: object, **kwargs: object) -> MagicMock:
            calls[name] = (args, kwargs)
            made[name] = MagicMock()
            return made[name]

        return record

    # Everything that reads files, keys or the network is replaced; only the wiring runs.
    for name in (
        "Ledger",
        "Registry",
        "Journal",
        "load_registry",
        "Keycloak",
        "Sessions",
        "HostedGateway",
        "ActivityListener",
        "_inference",
        "GatewayCertificates",
        "LaunchService",
        "Operations",
        "Invitations",
        "create_app",
        "ResearcherTokens",
        "ServiceTokens",
        "Requests",
        "ActivityClient",
        "_activity_client",
        "GatewayCuller",
    ):
        monkeypatch.setattr(control_main, name, recorder(name))
    monkeypatch.setattr(control_main, "sandbox_digests", lambda _objects: ("a", "b"))
    monkeypatch.setattr(control_main, "read_key", lambda _path: "synthetic-key")
    monkeypatch.setattr(httpx, "Client", recorder("Client"))
    monkeypatch.setattr(ssl, "create_default_context", recorder("context"))
    monkeypatch.setattr(Path, "read_text", lambda _path, **_kwargs: "")
    monkeypatch.setattr(ActivityClientSettings, "subject", lambda _self: "CN=heartwood-control")

    _, _, startup = control_main.build(settings, MagicMock())

    limits = cast(Callable[[str], SessionLimits], calls["LaunchService"][1]["limits"])
    assert calls["GatewayCuller"][0][3] is limits
    assert limits("demo").notice_seconds == 300
    assert limits("idle").idle_seconds == 120
    # The service is ready once the start-up writes succeeded, and a created project gets
    # its client scope.
    keycloak, registry = made["Keycloak"], made["Registry"]
    ensure_project_scope: MagicMock = keycloak.ensure_project_scope
    assert calls["create_app"][1]["ready"] == startup.ready.is_set
    assert calls["Operations"][1]["project_created"] is ensure_project_scope
    registry.project_ids.return_value = ["demo", "idle"]
    keycloak.set_redirect_uris.return_value = False
    ensure_project_scope.return_value = False
    startup.run(threading.Event())
    assert startup.ready.is_set()
    keycloak.set_redirect_uris.assert_called_once_with(
        "heartwood-console",
        redirect_uri=settings.console.redirect_uri,
        post_logout_redirect_uri=settings.console.post_logout_redirect_uri,
    )
    assert [call.args for call in ensure_project_scope.call_args_list] == [
        ("demo",),
        ("idle",),
    ]
    # Each project's client keeps the callbacks of the project's sessions alone.
    keep_redirect_uris: MagicMock = keycloak.keep_redirect_uris
    assert [call.args[0] for call in keep_redirect_uris.call_args_list] == ["demo", "idle"]
    made["LaunchService"].redirect_uris.return_value = {"https://a.example.test/oauth_callback"}
    assert keep_redirect_uris.call_args_list[1].args[1]() == {
        "https://a.example.test/oauth_callback"
    }
    made["LaunchService"].redirect_uris.assert_called_once_with("idle")
