# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""The public TLS renewal Job, with synthetic material and no network access."""

from __future__ import annotations

import base64
import importlib
import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from test_chart import _SERVICES, _named
from test_chart_public_hosts import _render, _run

renew = importlib.import_module("gke_tls_renew")
_NAME = "heartwood-public-tls"
_DOMAIN = "dev.example.test"
_PROJECT = "deployment.certificateProject=test-project"
_SECRET = f"control.gateways.gateway.certificateSecret={_NAME}"


@pytest.mark.parametrize("setting", [_SECRET, _PROJECT, f"{_PROJECT},{_SECRET}-staging"])
def test_no_persistence_without_both_project_and_public_secret(setting: str) -> None:
    objects = _render("values-gke.yaml", "--set", setting)
    assert not any(item["metadata"]["name"] == _NAME for item in objects)


def test_project_must_be_a_project_id() -> None:
    result = _run("values-gke.yaml", "--set", _PROJECT + "/other")
    assert result.returncode != 0
    assert "certificateProject" in result.stderr


def test_only_the_public_tls_pair_is_mounted_without_kubernetes_access() -> None:
    objects = _render("values-gke.yaml", "--set", f"{_PROJECT},{_SECRET},console.host={_DOMAIN}")
    account = _named(objects, "ServiceAccount", _NAME, "heartwood-platform")
    assert account["automountServiceAccountToken"] is False
    assert not any(
        subject["name"] == _NAME
        for item in objects
        if item["kind"] in {"RoleBinding", "ClusterRoleBinding"}
        for subject in item.get("subjects", [])
    )
    cron = _named(objects, "CronJob", _NAME, "heartwood-platform")["spec"]
    assert cron["schedule"] == "*/10 * * * *"
    assert cron["concurrencyPolicy"] == "Forbid"
    job = cron["jobTemplate"]["spec"]
    assert 0 < job["activeDeadlineSeconds"] < 600
    pod = job["template"]["spec"]
    assert pod["serviceAccountName"] == _NAME
    assert pod["automountServiceAccountToken"] is False
    assert pod["enableServiceLinks"] is False
    assert pod["securityContext"]["runAsNonRoot"] is True
    assert pod["securityContext"]["seccompProfile"]["type"] == "RuntimeDefault"
    (container,) = pod["containers"]
    assert container["image"] == _SERVICES.split("=")[1]
    assert container["command"][-1] == "/opt/heartwood-platform/tools/gke_tls_renew.py"
    assert container["args"] == ["test-project", _DOMAIN]
    assert "env" not in container
    assert "envFrom" not in container
    security = container["securityContext"]
    assert security["readOnlyRootFilesystem"] is True
    assert security["allowPrivilegeEscalation"] is False
    assert security["capabilities"]["drop"] == ["ALL"]
    (volume,) = pod["volumes"]
    assert volume["secret"]["secretName"] == _NAME
    assert volume["secret"]["defaultMode"] == 0o440
    assert {item["key"]: item["path"] for item in volume["secret"]["items"]} == {
        "tls.crt": "tls.crt",
        "tls.key": "tls.key",
    }
    assert container["volumeMounts"] == [
        {"name": volume["name"], "mountPath": str(renew._TLS), "readOnly": True}
    ]


def _response(status: int, body: bytes) -> MagicMock:
    response = MagicMock(status=status)
    response.__enter__.return_value = response
    response.read.return_value = body
    return response


@pytest.fixture
def connections(monkeypatch: pytest.MonkeyPatch) -> tuple[MagicMock, MagicMock]:
    metadata, manager = MagicMock(), MagicMock()
    monkeypatch.setattr(renew, "HTTPConnection", metadata)
    monkeypatch.setattr(renew, "HTTPSConnection", manager)
    monkeypatch.setattr(renew.sys, "argv", ["renew", "test-project", _DOMAIN])
    monkeypatch.setattr(Path, "read_bytes", lambda path: path.name.encode())
    metadata.return_value.getresponse.return_value = _response(200, b'{"access_token":"synthetic"}')
    manager.return_value.getresponse.return_value = _response(
        200, json.dumps({"permissions": renew._PERMISSIONS}).encode()
    )
    return metadata, manager


def test_mounted_pair_and_authenticated_requests(
    connections: tuple[MagicMock, MagicMock],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    metadata, manager = connections
    store = MagicMock()
    monkeypatch.setattr(renew, "Store", store)
    assert renew.main() == 0
    request = manager.return_value.request.call_args
    assert request.args == ("POST", f"/v1/projects/test-project/secrets/{_NAME}:testIamPermissions")
    assert json.loads(request.kwargs["body"]) == {"permissions": renew._PERMISSIONS}
    assert capsys.readouterr() == ("", "")
    store.return_value.save.assert_called_once_with(
        {name: base64.b64encode(name.encode()).decode() for name in ("tls.crt", "tls.key")}
    )
    project, domain, api = store.call_args.args
    assert (project, domain) == ("test-project", _DOMAIN)
    metadata.assert_called_once_with("metadata.google.internal", timeout=10)
    metadata.return_value.request.assert_called_once_with(
        "GET",
        "/computeMetadata/v1/instance/service-accounts/default/token",
        headers={"Metadata-Flavor": "Google"},
        body=None,
    )
    path = f"/v1/projects/test-project/secrets/{_NAME}"
    for method, suffix in (
        ("GET", ""),
        ("POST", ":addVersion"),
        ("PATCH", "?updateMask=version_aliases"),
    ):
        body = None if method == "GET" else {"synthetic": True}
        manager.return_value.getresponse.return_value = _response(200, b'{"ok":true}')
        assert api(method, "https://secretmanager.googleapis.com" + path + suffix, body) == {
            "ok": True
        }
        manager.assert_called_with("secretmanager.googleapis.com", timeout=20)
        manager.return_value.request.assert_called_with(
            method,
            path + suffix,
            headers={"Authorization": "Bearer synthetic", "Content-Type": "application/json"},
            body=json.dumps(body).encode() if body else None,
        )


@pytest.mark.parametrize(
    "origin",
    [
        "https://secretmanager.googleapis.com.invalid",
        "http://secretmanager.googleapis.com",
        "https://secretmanager.googleapis.com@other.test",
    ],
)
def test_rejects_other_origins(connections: tuple[MagicMock, MagicMock], origin: str) -> None:
    with pytest.raises(ValueError, match="Unexpected Secret Manager request"):
        renew._api("synthetic", "GET", origin + "/v1/projects/test-project", None)
    for connection in connections:
        connection.assert_not_called()


@pytest.mark.parametrize(
    ("status", "body"),
    [(302, b"sensitive"), (403, b"sensitive"), (200, b"bad JSON"), (200, b"{}")],
)
def test_metadata_failure_stops_before_secret_manager(
    connections: tuple[MagicMock, MagicMock],
    capsys: pytest.CaptureFixture[str],
    status: int,
    body: bytes,
) -> None:
    metadata, manager = connections
    metadata.return_value.getresponse.return_value = _response(status, body)
    assert renew.main() == 1
    manager.assert_not_called()
    assert metadata.call_count == 1
    assert capsys.readouterr() == ("", "Could not save the public TLS certificate.\n")


def test_invalid_pair_fails_without_writes_or_details(
    connections: tuple[MagicMock, MagicMock], capsys: pytest.CaptureFixture[str]
) -> None:
    _, manager = connections
    assert renew.main() == 1
    manager.return_value.request.assert_called_once()
    assert capsys.readouterr() == ("", "Could not save the public TLS certificate.\n")


def test_secret_manager_redirect_fails_without_disclosing_details(
    connections: tuple[MagicMock, MagicMock],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _, manager = connections
    manager.return_value.getresponse.return_value = _response(307, b"sensitive")
    store = MagicMock()
    monkeypatch.setattr(renew, "Store", store)

    def save(_pair: dict[str, str]) -> None:
        api = store.call_args.args[2]
        api(
            "GET",
            f"https://secretmanager.googleapis.com/v1/projects/test-project/secrets/{_NAME}",
            None,
        )

    store.return_value.save.side_effect = save
    assert renew.main() == 1
    manager.return_value.request.assert_called_once()
    assert capsys.readouterr() == ("", "Could not save the public TLS certificate.\n")


@pytest.mark.parametrize("permission", renew._PERMISSIONS)
def test_missing_permission_stops_before_save(
    permission: str, connections: tuple[MagicMock, MagicMock], monkeypatch: pytest.MonkeyPatch
) -> None:
    _, manager = connections
    allowed = [item for item in renew._PERMISSIONS if item != permission]
    manager.return_value.getresponse.return_value = _response(
        200, json.dumps({"permissions": allowed}).encode()
    )
    store = MagicMock()
    monkeypatch.setattr(renew, "Store", store)
    assert renew.main() == 1
    store.assert_not_called()


def test_synthetic_model_refuses_trusted_certificate() -> None:
    result = _run(
        "values-gke.yaml", "--set", f"{_PROJECT},{_SECRET},inference.syntheticModel.enabled=true"
    )
    assert result.returncode != 0
    assert "synthetic" in result.stderr.lower()


def test_fixtures_refuse_trusted_tls_even_without_synthetic_model() -> None:
    result = _run(
        "values-kind.yaml", "--set", f"{_PROJECT},{_SECRET},inference.syntheticModel.enabled=false"
    )
    assert result.returncode != 0
    assert "Use a staging certificate" in result.stderr
