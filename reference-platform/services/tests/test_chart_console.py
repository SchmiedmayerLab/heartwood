# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""The chart's platform console: route, network policy, credentials and realm client."""

from __future__ import annotations

import base64
import json
import subprocess
from typing import Any

import pytest
import yaml
from cryptography import x509
from heartwood_platform.console.__main__ import Settings
from test_chart import _CHART, _TEMPLATE, _named
from test_chart_gateways import _render

_HOST = "console.sessions.heartwood.test"
_SELECTOR = {
    "app.kubernetes.io/name": "heartwood-platform",
    "app.kubernetes.io/instance": "heartwood-platform",
}


@pytest.fixture(scope="module")
def objects() -> list[dict[str, Any]]:
    return _render("values-kind.yaml")


def _console_objects(objects: list[dict[str, Any]]) -> set[tuple[str, str]]:
    return {
        (item["kind"], item["metadata"]["name"])
        for item in objects
        if item["metadata"]["name"].startswith("heartwood-console")
    }


@pytest.mark.parametrize("values", ["values-kind.yaml", "values-gke.yaml"])
def test_every_installation_renders_the_console(values: str) -> None:
    expected = {
        ("ServiceAccount", "heartwood-console"),
        ("ConfigMap", "heartwood-console"),
        ("Service", "heartwood-console"),
        ("Deployment", "heartwood-console"),
        ("HTTPRoute", "heartwood-console"),
        ("BackendTLSPolicy", "heartwood-console"),
        ("NetworkPolicy", "heartwood-console"),
        ("Secret", "heartwood-console-keycloak"),
        ("Secret", "heartwood-console-tls"),
    }
    if values == "values-kind.yaml":
        expected.add(("BackendTrafficPolicy", "heartwood-console"))
    assert _console_objects(_render(values)) == expected


def test_the_console_needs_its_host() -> None:
    result = subprocess.run(
        [*_TEMPLATE, "--values", str(_CHART / "values-kind.yaml"), "--set", "console.host="],
        capture_output=True,
        text=True,
    )
    assert result.returncode != 0
    assert "console.host must name the console's host" in result.stderr


def test_the_reference_gateway_retires_idle_console_connections_first(
    objects: list[dict[str, Any]],
) -> None:
    policy = _named(objects, "BackendTrafficPolicy", "heartwood-console")
    assert policy["apiVersion"] == "gateway.envoyproxy.io/v1alpha1"
    assert policy["spec"] == {
        "targetRefs": [
            {
                "group": "gateway.networking.k8s.io",
                "kind": "HTTPRoute",
                "name": "heartwood-console",
            }
        ],
        "timeout": {"http": {"connectionIdleTimeout": "3s"}},
    }
    route = _named(objects, "HTTPRoute", "heartwood-console")
    assert route["spec"]["rules"][0]["timeouts"] == {"request": "90s"}


def test_an_installation_with_another_gateway_has_no_envoy_policy() -> None:
    assert ("BackendTrafficPolicy", "heartwood-console") not in _console_objects(_render())


def test_the_console_holds_only_its_client_secret_and_serving_certificate(
    objects: list[dict[str, Any]],
) -> None:
    account = _named(objects, "ServiceAccount", "heartwood-console")
    assert account["automountServiceAccountToken"] is False
    pod = _named(objects, "Deployment", "heartwood-console")["spec"]["template"]["spec"]
    assert pod["serviceAccountName"] == "heartwood-console"
    assert pod["automountServiceAccountToken"] is False
    secrets = {
        volume["secret"]["secretName"]: volume["secret"].get("items")
        for volume in pod["volumes"]
        if "secret" in volume
    }
    assert secrets == {
        "heartwood-console-keycloak": [{"key": "client-secret", "path": "client-secret"}],
        "heartwood-console-tls": None,
    }
    assert not any("projected" in volume for volume in pod["volumes"])
    (container,) = pod["containers"]
    assert "env" not in container
    assert "envFrom" not in container
    # No role names the console's account.
    for kind in ("RoleBinding", "ClusterRoleBinding"):
        for binding in (item for item in objects if item["kind"] == kind):
            assert all(
                subject.get("name") != "heartwood-console"
                for subject in binding.get("subjects", [])
            ), binding["metadata"]["name"]


def test_the_console_configuration_is_valid_and_holds_no_credential(
    objects: list[dict[str, Any]],
) -> None:
    text = _named(objects, "ConfigMap", "heartwood-console")["data"]["configuration.json"]
    settings = Settings.model_validate_json(text)
    assert settings.origin == f"https://{_HOST}"
    assert settings.keycloak.client_id == "heartwood-console"
    assert settings.keycloak.command_line_client == "heartwood-cli"
    assert settings.control.audience == "heartwood-control"
    control = json.loads(
        _named(objects, "ConfigMap", "heartwood-control")["data"]["configuration.json"]
    )
    assert settings.keycloak.issuer == control["keycloak"]["issuer"]
    # The kind values shorten the bound, so the cluster tests reach it.
    assert control["recent_sign_in_seconds"] == 60
    # The settings name the client secret's file; they admit no other field.
    assert str(settings.keycloak.client_secret_file).startswith("/etc/heartwood-console/")


def test_the_console_reports_the_deployment_of_the_values() -> None:
    def deployment(*arguments: str) -> dict[str, Any]:
        output = subprocess.run(
            [*_TEMPLATE, "--values", str(_CHART / "values-kind.yaml"), *arguments],
            check=True,
            capture_output=True,
            text=True,
        ).stdout
        text = _named(
            [item for item in yaml.safe_load_all(output) if item is not None],
            "ConfigMap",
            "heartwood-console",
        )["data"]["configuration.json"]
        return Settings.model_validate_json(text).deployment.model_dump()

    assert deployment() == {"commit": "", "preview": False}
    commit = "0123456789abcdef0123456789abcdef01234567"
    assert deployment(
        "--set-string", f"deployment.commit={commit}", "--set", "deployment.preview=true"
    ) == {"commit": commit, "preview": True}
    refused = subprocess.run(
        [
            *_TEMPLATE,
            "--values",
            str(_CHART / "values-kind.yaml"),
            "--set-string",
            "deployment.commit=main",
        ],
        capture_output=True,
        text=True,
    )
    assert refused.returncode != 0
    assert "deployment" in refused.stderr


def test_the_console_route_reaches_its_service_over_verified_tls(
    objects: list[dict[str, Any]],
) -> None:
    route = _named(objects, "HTTPRoute", "heartwood-console")["spec"]
    assert route["hostnames"] == [_HOST]
    (parent,) = route["parentRefs"]
    assert (parent["name"], parent["namespace"], parent["sectionName"]) == (
        "heartwood-sessions",
        "heartwood-platform",
        "console",
    )
    (rule,) = route["rules"]
    assert rule["backendRefs"] == [
        {"group": "", "kind": "Service", "name": "heartwood-console", "port": 8443}
    ]
    # Longer than the console's 60 seconds for the control service.
    assert rule["timeouts"] == {"request": "90s"}
    policy = _named(objects, "BackendTLSPolicy", "heartwood-console")["spec"]
    assert policy["targetRefs"] == [{"group": "", "kind": "Service", "name": "heartwood-console"}]
    hostname = policy["validation"]["hostname"]
    data = _named(objects, "Secret", "heartwood-console-tls")["data"]
    certificate = x509.load_pem_x509_certificate(base64.b64decode(data["tls.crt"]))
    names = certificate.extensions.get_extension_for_class(x509.SubjectAlternativeName)
    assert hostname in names.value.get_values_for_type(x509.DNSName)


def test_only_the_data_plane_reaches_the_console_and_it_reaches_only_keycloak_and_control(
    objects: list[dict[str, Any]],
) -> None:
    policy = _named(objects, "NetworkPolicy", "heartwood-console")["spec"]
    assert policy["policyTypes"] == ["Ingress", "Egress"]
    (ingress,) = policy["ingress"]
    (source,) = ingress["from"]
    assert source["namespaceSelector"]["matchLabels"] == {
        "kubernetes.io/metadata.name": "envoy-gateway-system"
    }
    assert ingress["ports"] == [{"protocol": "TCP", "port": 8443}]
    dns, services = policy["egress"]
    assert dns["to"][0]["podSelector"]["matchLabels"] == {"k8s-app": "kube-dns"}
    assert [
        peer["podSelector"]["matchLabels"]["app.kubernetes.io/component"] for peer in services["to"]
    ] == [
        "keycloak",
        "control",
    ]
    assert services["ports"] == [{"protocol": "TCP", "port": 8443}]
    for name in ("keycloak", "heartwood-control"):
        peers = _named(objects, "NetworkPolicy", name)["spec"]["ingress"][0]["from"]
        assert {
            "podSelector": {"matchLabels": {**_SELECTOR, "app.kubernetes.io/component": "console"}}
        } in peers


def test_keycloak_returns_sign_ins_and_sign_outs_to_the_console_host(
    objects: list[dict[str, Any]],
) -> None:
    realm = json.loads(
        _named(objects, "ConfigMap", "keycloak-realm")["data"]["heartwood-realm.json"]
    )
    (client,) = [item for item in realm["clients"] if item["clientId"] == "heartwood-console"]
    assert client["redirectUris"] == [f"https://{_HOST}/oauth/callback"]
    assert client["attributes"]["post.logout.redirect.uris"] == f"https://{_HOST}/"
