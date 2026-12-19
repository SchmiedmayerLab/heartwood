# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""The chart's public hosts: Keycloak behind the chart's Gateway and an operator's certificate."""

from __future__ import annotations

import base64
import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml
from cryptography import x509
from heartwood_platform.control.__main__ import Settings as ControlSettings
from test_chart import _CHART, _TEMPLATE, _named

_PUBLIC = (
    "--set",
    "keycloak.url=https://id.dev.example.test",
    "--set",
    "console.host=console.dev.example.test",
    "--set",
    "control.gateways.sessionDomain=sessions.dev.example.test",
)
_PROVIDER = "https://keycloak.heartwood-platform.svc.cluster.local:8443/realms/heartwood"


def _run(values: str, *extra: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [*_TEMPLATE, "--values", str(_CHART / values), *extra],
        capture_output=True,
        text=True,
    )


def _render(values: str, *extra: str) -> list[dict[str, Any]]:
    result = _run(values, *extra)
    assert result.returncode == 0, result.stderr
    return [item for item in yaml.safe_load_all(result.stdout) if item is not None]


def _names(objects: list[dict[str, Any]]) -> set[tuple[str, str]]:
    return {(item["kind"], item["metadata"]["name"]) for item in objects}


def _hosted(objects: list[dict[str, Any]]) -> dict[str, Any]:
    text = _named(objects, "ConfigMap", "heartwood-control")["data"]["configuration.json"]
    # The control service accepts the configuration the chart writes.
    ControlSettings.model_validate_json(text)
    hosted: dict[str, Any] = json.loads(text)["hosted"]
    return hosted


def _keycloak_ingress(objects: list[dict[str, Any]]) -> list[dict[str, Any]]:
    rules: list[dict[str, Any]] = _named(objects, "NetworkPolicy", "keycloak")["spec"]["ingress"]
    return rules


def _certificate_names(objects: list[dict[str, Any]]) -> list[str]:
    data = _named(objects, "Secret", "heartwood-sessions-tls")["data"]
    certificate = x509.load_pem_x509_certificate(base64.b64decode(data["tls.crt"]))
    names = certificate.extensions.get_extension_for_class(x509.SubjectAlternativeName)
    return names.value.get_values_for_type(x509.DNSName)


@pytest.mark.parametrize("values", ["values-kind.yaml", "values-gke.yaml"])
def test_the_in_cluster_issuer_routes_nothing_to_keycloak(values: str) -> None:
    objects = _render(values)
    assert not _names(objects) & {("HTTPRoute", "keycloak"), ("BackendTLSPolicy", "keycloak")}
    # Gateways call Keycloak at the issuer, which is its in-cluster address.
    assert "provider_url" not in _hosted(objects)
    (rule,) = _keycloak_ingress(objects)
    assert all("podSelector" in peer or "namespaceSelector" in peer for peer in rule["from"])
    assert {"envoy-gateway-system", "gateway-system"}.isdisjoint(
        peer.get("namespaceSelector", {}).get("matchLabels", {}).get("kubernetes.io/metadata.name")
        for peer in rule["from"]
    )


def test_the_generated_certificate_keeps_its_names_without_a_public_issuer() -> None:
    objects = _render("values-kind.yaml")
    assert _certificate_names(objects) == [
        "*.sessions.heartwood.test",
        "console.sessions.heartwood.test",
    ]
    listeners = _named(objects, "Gateway", "heartwood-sessions")["spec"]["listeners"]
    assert [listener["name"] for listener in listeners] == ["https", "console"]


def test_a_public_issuer_is_served_by_the_gateway_on_the_sign_in_paths_alone() -> None:
    objects = _render("values-kind.yaml", *_PUBLIC)
    listeners = _named(objects, "Gateway", "heartwood-sessions")["spec"]["listeners"]
    assert [listener["name"] for listener in listeners] == ["https", "console", "keycloak"]
    keycloak = listeners[2]
    assert keycloak["hostname"] == "id.dev.example.test"
    assert keycloak["port"] == 443
    assert keycloak["tls"] == listeners[0]["tls"]
    assert keycloak["allowedRoutes"]["namespaces"] == {"from": "Same"}

    route = _named(objects, "HTTPRoute", "keycloak")["spec"]
    assert route["parentRefs"] == [
        {
            "group": "gateway.networking.k8s.io",
            "kind": "Gateway",
            "name": "heartwood-sessions",
            "namespace": "heartwood-platform",
            "sectionName": "keycloak",
        }
    ]
    assert route["hostnames"] == ["id.dev.example.test"]
    (rule,) = route["rules"]
    # The realm master and the administration console under /admin are not routed.
    assert rule["matches"] == [
        {"path": {"type": "PathPrefix", "value": f"/realms/heartwood/{prefix}"}}
        for prefix in ("protocol/openid-connect", "login-actions", "device", ".well-known")
    ] + [
        {"path": {"type": "PathPrefix", "value": "/resources"}},
    ]
    assert rule["backendRefs"] == [
        {"group": "", "kind": "Service", "name": "keycloak", "port": 8443}
    ]

    policy = _named(objects, "BackendTLSPolicy", "keycloak")["spec"]
    assert policy["targetRefs"] == [{"group": "", "kind": "Service", "name": "keycloak"}]
    assert policy["validation"] == {
        "caCertificateRefs": [{"group": "", "kind": "ConfigMap", "name": "platform-ca"}],
        "hostname": "keycloak.heartwood-platform.svc.cluster.local",
    }

    # The data plane reaches Keycloak's HTTPS port, as it reaches the console's.
    in_cluster, data_plane = _keycloak_ingress(objects)
    console = _named(objects, "NetworkPolicy", "heartwood-console")["spec"]["ingress"]
    assert data_plane == console[0]
    assert in_cluster == _keycloak_ingress(_render("values-kind.yaml"))[0]

    # The generated certificate covers Keycloak's host as well.
    assert _certificate_names(objects) == [
        "*.sessions.dev.example.test",
        "console.dev.example.test",
        "id.dev.example.test",
    ]
    assert _hosted(objects)["provider_url"] == _PROVIDER
    variables = {
        variable["name"]: variable.get("value")
        for variable in _named(objects, "Deployment", "keycloak")["spec"]["template"]["spec"][
            "containers"
        ][0]["env"]
    }
    assert variables["KC_HOSTNAME"] == "https://id.dev.example.test"
    # Keycloak trusts no proxy headers.
    assert not {"KC_PROXY_HEADERS", "KC_PROXY_TRUSTED_ADDRESSES"} & set(variables)


def test_an_operator_gateway_gets_the_provider_url_and_no_route() -> None:
    # values-gke.yaml leaves the Gateway to the operator, who routes Keycloak too.
    objects = _render("values-gke.yaml", "--set", "keycloak.url=https://id.dev.example.test")
    assert _hosted(objects)["provider_url"] == _PROVIDER
    assert not _names(objects) & {("HTTPRoute", "keycloak"), ("BackendTLSPolicy", "keycloak")}
    assert len(_keycloak_ingress(objects)) == 1


def test_an_operator_certificate_replaces_the_generated_one_on_every_listener() -> None:
    objects = _render(
        "values-kind.yaml",
        *_PUBLIC,
        "--set",
        "control.gateways.gateway.certificateSecret=heartwood-public-tls",
    )
    assert ("Secret", "heartwood-sessions-tls") not in _names(objects)
    listeners = _named(objects, "Gateway", "heartwood-sessions")["spec"]["listeners"]
    assert len(listeners) == 3
    for listener in listeners:
        assert listener["tls"]["certificateRefs"] == [
            {"group": "", "kind": "Secret", "name": "heartwood-public-tls"}
        ]


@pytest.mark.parametrize(
    ("setting", "message"),
    [
        (
            "keycloak.url=https://id.sessions.dev.example.test",
            "inside control.gateways.sessionDomain",
        ),
        ("keycloak.url=https://sessions.dev.example.test", "inside control.gateways.sessionDomain"),
        ("keycloak.url=https://console.dev.example.test", "the console's host"),
        ("keycloak.url=https://id.dev.example.test:8443", "names a port"),
        ("keycloak.url=https://ID.dev.example.test", "keycloak/url"),
        ("keycloak.url=https://id.dev.example.test.", "keycloak/url"),
        ("keycloak.url=https://*.dev.example.test", "keycloak/url"),
        ("keycloak.url=https://user@id.dev.example.test", "keycloak/url"),
        ("control.gateways.gateway.certificateSecret=Public_TLS", "certificateSecret"),
        ("control.gateways.gateway.certificateSecret=heartwood-sessions-tls", "of your own"),
    ],
)
def test_a_public_keycloak_host_that_collides_or_is_malformed_fails_the_rendering(
    setting: str, message: str
) -> None:
    result = _run("values-kind.yaml", *_PUBLIC, "--set", setting)
    assert result.returncode != 0
    assert message in result.stderr


def test_the_installation_records_its_issuer_and_postgresql_image() -> None:
    for extra, issuer in (
        (_PUBLIC, "https://id.dev.example.test/realms/heartwood"),
        ((), _PROVIDER),
    ):
        objects = _render("values-kind.yaml", *extra)
        secret = _named(objects, "Secret", "heartwood-researcher-ids")
        assert secret["metadata"]["annotations"]["heartwood.platform/issuer"] == issuer
        control = _named(objects, "ConfigMap", "heartwood-control")["data"]["configuration.json"]
        assert json.loads(control)["keycloak"]["issuer"] == issuer
    (container,) = _named(objects, "StatefulSet", "postgresql")["spec"]["template"]["spec"][
        "containers"
    ]
    recorded = _named(objects, "Secret", "postgresql")["metadata"]["annotations"]
    assert recorded == {"heartwood.platform/postgresql-image": container["image"]}


def _against_recorded(
    tmp_path: Path, recorded: str, *extra: str
) -> subprocess.CompletedProcess[str]:
    """Render the issuer check of an installation over a Secret that records an issuer.

    Without a cluster, Helm's lookup finds no Secret, so a copy of the chart calls the
    check with the recorded issuer directly.
    """
    chart = tmp_path / "heartwood-platform"
    shutil.copytree(_CHART, chart)
    (chart / "templates" / "recorded-check.yaml").write_text(
        '{{- include "heartwood.recordedIssuer" (dict "context" . "recorded" '
        f"{json.dumps(recorded)}) }}}}\n",
        encoding="utf-8",
    )
    command = [str(chart) if part == str(_CHART) else part for part in _TEMPLATE]
    return subprocess.run(
        [*command, "--values", str(_CHART / "values-kind.yaml"), *extra],
        capture_output=True,
        text=True,
    )


def test_an_installation_with_another_issuer_than_the_recorded_one_is_refused(
    tmp_path: Path,
) -> None:
    public = "https://id.dev.example.test/realms/heartwood"
    # The same issuer passes, and so does a Secret from before the issuer was recorded.
    assert _against_recorded(tmp_path / "a", _PROVIDER).returncode == 0
    assert _against_recorded(tmp_path / "b", public, *_PUBLIC).returncode == 0
    assert _against_recorded(tmp_path / "c", "", *_PUBLIC).returncode == 0
    for directory, recorded, extra in (("d", public, ()), ("e", _PROVIDER, _PUBLIC)):
        result = _against_recorded(tmp_path / directory, recorded, *extra)
        assert result.returncode != 0, directory
        assert f"the Secret heartwood-researcher-ids records {recorded}" in result.stderr
