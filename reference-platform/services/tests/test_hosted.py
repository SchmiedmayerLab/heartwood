# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""The files of a hosted gateway that the control service writes for a session."""

from __future__ import annotations

import hashlib
import json
import tomllib
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

import pytest
from heartwood_platform.control.hosted import (
    ActivityListener,
    HostedGateway,
    HostedGatewaySettings,
    SessionEnd,
    _table,
    sandbox_digests,
)
from heartwood_platform.control.inference import RouteModel
from heartwood_platform.control.project_data import ProjectDataVolume
from heartwood_platform.control.restore_record import Restore, RestoreRecord

from heartwood.schemas import PlatformLaunchContext

_OBJECTS = (
    Path(__file__).resolve().parents[2]
    / "chart"
    / "heartwood-platform"
    / "files"
    / "openshell-session.json"
)
HOSTED: dict[str, Any] = {
    "control_url": "https://heartwood-control.heartwood-platform.svc.cluster.local:8443",
    "data_url": "https://heartwood-data.heartwood-platform.svc.cluster.local:8443",
    "jobs_url": "https://heartwood-jobs.heartwood-platform.svc.cluster.local:8443",
    "worker": {
        "image": "registry.example.test:5000/heartwood-worker:candidate@sha256:" + "2" * 64,
        "policy": {"version": 1, "process": {"runAsUser": "10001"}},
        "cpu": "1",
        "memory": "2Gi",
    },
    "model_route": {
        "profile_id": "platform-route",
        "model": "synthetic-coder",
        "endpoint": "https://litellm.heartwood-platform.svc.cluster.local:4000/v1/chat/completions",
        "provider": "platform-route",
        "placeholder_env": "HEARTWOOD_PLATFORM_MODEL_KEY",
        "binaries": ["/usr/local/bin/python3.12"],
        "data_handling": {
            "destination": "operator-defined",
            "retention_authority": "service-operator",
            "route": "The platform's LiteLLM proxy and the model behind it",
        },
    },
}
MODELS = (RouteModel("synthetic-coder", 32768, 4096, supports_tool_calls=True),)
_LAUNCH = PlatformLaunchContext(
    project_context_id="abc123",
    platform_id="reference-platform",
    project_id="demo",
    billing_attribution_ref="grant",
    authority_ref="reference-platform",
    policy_ref="policy",
    issued_at=datetime(2026, 11, 19, tzinfo=UTC),
)
_ACTIVITY = ActivityListener(8444, "CN=heartwood-control,O=Heartwood", "activity CA")
_END = SessionEnd(datetime(2026, 11, 19, 23, 30, tzinfo=UTC), 900)


def hosted_gateway(restore: Restore | None = None) -> HostedGateway:
    """Return the renderer of the files of a hosted gateway with synthetic settings."""
    supervisor, sandbox = sandbox_digests(_OBJECTS.read_text(encoding="utf-8"))
    return HostedGateway(
        HostedGatewaySettings.model_validate(HOSTED),
        issuer="https://keycloak.example.test/realms/heartwood",
        supervisor=supervisor,
        sandbox=sandbox,
        models=MODELS,
        activity=_ACTIVITY,
        restore=lambda: restore,
    )


def _files(
    session: str = "abc123",
    subject: str = "6d1f7c0a-51a4-4d0b-9c1e-0c5a6e2f0001",
    project_data: ProjectDataVolume | None = None,
    session_end: SessionEnd = _END,
) -> dict[str, str]:
    return hosted_gateway().files(
        session=session,
        subject=subject,
        client_id="hw-proj-demo",
        namespace=f"hw-s-{session}",
        launch_context=_LAUNCH,
        project_data=project_data,
        session_end=session_end,
    )


def test_manifest_binds_the_researcher_the_session_worker_and_the_planning_service() -> None:
    files = _files()
    manifest = tomllib.loads(files["deployment.toml"])

    assert manifest["workspace"] == "/research"
    assert manifest["state_root"] == f"/var/lib/heartwood/{manifest['project_id']}"
    assert manifest["identity"] == {
        "issuer": "https://keycloak.example.test/realms/heartwood",
        "client_id": "hw-proj-demo",
        "client_secret_file": "/etc/heartwood/deployment/client-secret",
        "actor_key_file": "/etc/heartwood/deployment/actor-key",
        "subject": "6d1f7c0a-51a4-4d0b-9c1e-0c5a6e2f0001",
        "ca_file": "/etc/heartwood/deployment/platform-ca.crt",
        "session_check_seconds": 30,
    }
    worker = manifest["worker"]
    assert worker["driver"] == "openshell-kubernetes"
    assert worker["namespace"] == "hw-s-abc123"
    assert worker["image_repository"] == "registry.example.test:5000/heartwood-worker"
    assert worker["image_digest"] == "sha256:" + "2" * 64
    assert worker["supervisor_image_digest"].startswith("sha256:")
    assert worker["sandbox_image_digest"].startswith("sha256:")
    assert (
        worker["policy_file_sha256"]
        == hashlib.sha256(files["worker-policy.json"].encode()).hexdigest()
    )
    assert worker["inputs"] == {"schema_version": "heartwood.worker-inputs.v1", "files": []}
    assert "project_data" not in worker
    # The worker calls the route's model through LiteLLM, and the policy allows only that.
    endpoint = "https://litellm.heartwood-platform.svc.cluster.local:4000/v1"
    assert (worker["profile_id"], worker["model"]) == ("platform-route", "openai/synthetic-coder")
    assert worker["model_endpoint"] == f"{endpoint}/chat/completions"
    assert worker["provider"] == "platform-route"
    policy = manifest["policy"]
    assert policy["allowed_model_endpoints"] == [f"{endpoint}/chat/completions"]
    assert policy["allowed_model_catalog_endpoints"] == [f"{endpoint}/models"]
    assert policy["allowed_data_destinations"] == ["operator-defined"]
    # The gateway lists the models with the session's discovery key and the platform CA.
    (connection,) = manifest["model_connections"]["connections"]
    assert connection["connection_id"] == worker["profile_id"]
    assert connection["api_key_file"] == "/etc/heartwood/deployment/model-discovery-key"
    assert policy["credential_allowlist"] == [connection["api_key_file"]]
    assert connection["ca_file"] == "/etc/heartwood/deployment/platform-ca.crt"
    assert (connection["catalog_endpoint"], connection["policy_endpoint"]) == (
        f"{endpoint}/models",
        f"{endpoint}/chat/completions",
    )
    assert connection["data_handling"]["destination"] == "operator-defined"
    (declared,) = manifest["model_metadata"]["models"]
    assert declared == {
        "connection_id": "platform-route",
        "model_id": "synthetic-coder",
        "protocols": ["chat"],
        "context_window_tokens": 36864,
        "max_input_tokens": 32768,
        "max_output_tokens": 4096,
        "supports_tool_calls": True,
    }
    assert manifest["planning"] == {
        "url": "https://heartwood-control.heartwood-platform.svc.cluster.local:8443/mcp",
        "ca_file": "/etc/heartwood/deployment/platform-ca.crt",
        "private_address": True,
        "launch_context_file": "/etc/heartwood/deployment/launch-context.json",
        "token_exchange": {"scope": "svc-control", "audience": "heartwood-control"},
    }
    assert PlatformLaunchContext.model_validate_json(files["launch-context.json"]) == _LAUNCH
    kubeconfig = json.loads(files["kubeconfig"])
    assert kubeconfig["contexts"][0]["context"]["namespace"] == "hw-s-abc123"
    assert "token" not in kubeconfig["users"][0]["user"]


def test_the_gateway_reaches_the_provider_at_its_own_address_when_one_is_set() -> None:
    provider = "https://keycloak.heartwood-platform.svc.cluster.local:8443/realms/heartwood"
    supervisor, sandbox = sandbox_digests(_OBJECTS.read_text(encoding="utf-8"))
    gateway = HostedGateway(
        HostedGatewaySettings.model_validate({**HOSTED, "provider_url": provider}),
        issuer="https://id.example.test/realms/heartwood",
        supervisor=supervisor,
        sandbox=sandbox,
        models=MODELS,
        activity=_ACTIVITY,
    )
    files = gateway.files(
        session="abc123",
        subject="6d1f7c0a-51a4-4d0b-9c1e-0c5a6e2f0001",
        client_id="hw-proj-demo",
        namespace="hw-s-abc123",
        launch_context=_LAUNCH,
        session_end=_END,
    )
    identity = tomllib.loads(files["deployment.toml"])["identity"]
    # The issuer stays the public one, which tokens carry and browsers are sent to.
    assert identity["issuer"] == "https://id.example.test/realms/heartwood"
    assert identity["provider_url"] == provider
    assert identity["ca_file"] == "/etc/heartwood/deployment/platform-ca.crt"


@pytest.mark.parametrize(
    "provider_url",
    [
        "http://keycloak:8080/realms/heartwood",
        "https://keycloak:8443/realms/heartwood?x=1",
        "https://keycloak:8443/realms/heartwood#x",
        "https://user@keycloak:8443/realms/heartwood",
        "https://keycloak:8443/realms/heart wood",
        "https:///realms/heartwood",
        "",
    ],
)
def test_the_provider_url_must_be_an_https_url_without_credentials_query_or_fragment(
    provider_url: str,
) -> None:
    with pytest.raises(ValueError, match="provider_url"):
        HostedGatewaySettings.model_validate({**HOSTED, "provider_url": provider_url})


def test_a_session_keeps_its_project_identity_and_sessions_differ() -> None:
    first = tomllib.loads(_files()["deployment.toml"])["project_id"]
    assert tomllib.loads(_files()["deployment.toml"])["project_id"] == first
    assert tomllib.loads(_files("def456")["deployment.toml"])["project_id"] != first


def test_the_files_are_the_ones_the_manifest_names() -> None:
    # The client secret and the certificates come from the launch, not from these files.
    assert set(_files()) == {
        "deployment.toml",
        "kubeconfig",
        "worker-policy.json",
        "launch-context.json",
        "activity-ca.crt",
    }


def test_a_worker_image_without_a_registry_path_keeps_its_name() -> None:
    settings = dict(HOSTED, worker={**HOSTED["worker"], "image": "worker:1@sha256:" + "2" * 64})
    supervisor, sandbox = sandbox_digests(_OBJECTS.read_text(encoding="utf-8"))
    gateway = HostedGateway(
        HostedGatewaySettings.model_validate(settings),
        issuer="https://keycloak.example.test/realms/heartwood",
        supervisor=supervisor,
        sandbox=sandbox,
        models=MODELS,
        activity=_ACTIVITY,
    )
    files = gateway.files(
        session="abc123",
        subject="6d1f7c0a-51a4-4d0b-9c1e-0c5a6e2f0001",
        client_id="hw-proj-demo",
        namespace="hw-s-abc123",
        launch_context=_LAUNCH,
        session_end=_END,
    )
    assert tomllib.loads(files["deployment.toml"])["worker"]["image_repository"] == "worker"


@pytest.mark.parametrize(
    "subject",
    [
        "auth0|64ab12cd34ef56ab78cd90ef",
        "synthetic@example.test",
        "r\u00e9searcher \U0001f600 \U00020000",
        'quote " and backslash \\',
    ],
)
def test_the_manifest_binds_a_subject_in_any_form_exactly(subject: str) -> None:
    manifest = tomllib.loads(_files(subject=subject)["deployment.toml"])

    assert manifest["identity"]["subject"] == subject


def test_the_manifest_writer_escapes_what_toml_requires() -> None:
    value = "".join(chr(code) for code in (*range(0x20), 0x7F, 0x85)) + "\U0001f600"

    parsed = tomllib.loads(_table("", {"text": value, "list": [value, "plain"]}))

    assert parsed == {"text": value, "list": [value, "plain"]}


@pytest.mark.parametrize("sub_path", ["data", None])
def test_the_manifest_declares_the_sessions_project_data_volume(sub_path: str | None) -> None:
    volume = ProjectDataVolume(
        claim_name="hw-project-data-0123456789abcdef",
        claim_uid="6f1b8c2e-4d3a-4b5c-9e8f-0a1b2c3d4e5f",
        content_sha256="e" * 64,
        mount_path="/data",
        sub_path=sub_path,
        objects=3,
    )
    manifest = tomllib.loads(_files(project_data=volume)["deployment.toml"])
    assert manifest["worker"]["workspace"] == "research"
    # The project comes from the launch context, which the registry wrote.
    assert manifest["worker"]["project_data"] == {
        "claim_name": "hw-project-data-0123456789abcdef",
        "claim_uid": "6f1b8c2e-4d3a-4b5c-9e8f-0a1b2c3d4e5f",
        "project": "demo",
        "content_sha256": "e" * 64,
        "mount_path": "/data",
        # A mounted dataset version has no sub-path; TOML has no null.
        **({} if sub_path is None else {"sub_path": sub_path}),
    }


def test_the_manifest_offers_the_data_catalog_and_the_job_service_with_exchanged_tokens() -> None:
    manifest = tomllib.loads(_files()["deployment.toml"])
    control = {
        "service_id": "heartwood-control",
        "origin": HOSTED["control_url"],
        "tools": ["submit_platform_change", "withdraw_platform_change"],
        "observation_tool": "get_platform_change",
        "private_address": True,
        "ca_file": "/etc/heartwood/deployment/platform-ca.crt",
        "operations": {
            "capabilities_tool": "describe_platform_operations",
            "proposal_tool": "propose_platform_change",
            "cancel_tool": "withdraw_platform_change",
            "request_tool": "submit_platform_change",
        },
        "token_exchange": {"scope": "svc-control", "audience": "heartwood-control"},
    }
    assert manifest["mcp_destinations"] == [
        control,
        {
            "service_id": "heartwood-data",
            "origin": "https://heartwood-data.heartwood-platform.svc.cluster.local:8443",
            "tools": ["list_datasets", "list_objects", "resolve_object"],
            "max_result_bytes": 32768,
            "observation_tool": "get_operation",
            "private_address": True,
            "ca_file": "/etc/heartwood/deployment/platform-ca.crt",
            "token_exchange": {"scope": "svc-data", "audience": "heartwood-data"},
        },
        {
            "service_id": "heartwood-jobs",
            "origin": "https://heartwood-jobs.heartwood-platform.svc.cluster.local:8443",
            "tools": ["create_task", "cancel_task"],
            "observation_tool": "get_task",
            "call_timeout_seconds": 60,
            "private_address": True,
            "ca_file": "/etc/heartwood/deployment/platform-ca.crt",
            "operations": {
                "capabilities_tool": "describe_operations",
                "proposal_tool": "propose_task",
                "cancel_tool": "cancel_task",
            },
            "token_exchange": {"scope": "svc-jobs", "audience": "heartwood-jobs"},
        },
    ]
    without = HostedGatewaySettings.model_validate({**HOSTED, "data_url": None, "jobs_url": None})
    supervisor, sandbox = sandbox_digests(_OBJECTS.read_text(encoding="utf-8"))
    files = HostedGateway(
        without,
        issuer="https://keycloak.example.test/realms/heartwood",
        supervisor=supervisor,
        sandbox=sandbox,
        models=MODELS,
        activity=_ACTIVITY,
    ).files(
        session="abc123",
        subject="6d1f7c0a-51a4-4d0b-9c1e-0c5a6e2f0001",
        client_id="hw-proj-demo",
        namespace="hw-s-abc123",
        launch_context=_LAUNCH,
        session_end=_END,
    )
    # The control service's request tools are always offered.
    assert tomllib.loads(files["deployment.toml"])["mcp_destinations"] == [control]


def test_hosted_manifest_carries_node_bound_image_evidence(monkeypatch: pytest.MonkeyPatch) -> None:
    images = {
        "kind-node": {
            "platform": "linux/amd64",
            "images": {
                HOSTED["worker"]["image"]: {
                    "role": "worker",
                    "manifests": {"sha256:" + "a" * 64: '{"schemaVersion":2}'},
                    "config_id": "sha256:" + "b" * 64,
                }
            },
        }
    }
    monkeypatch.setitem(HOSTED["worker"], "runtime_images", images)
    assert tomllib.loads(_files()["deployment.toml"])["worker"]["runtime_images"] == images


def test_a_gateway_of_the_control_service_serves_the_activity_listener() -> None:
    supervisor, sandbox = sandbox_digests(_OBJECTS.read_text(encoding="utf-8"))
    gateway = HostedGateway(
        HostedGatewaySettings.model_validate(HOSTED),
        issuer="https://keycloak.example.test/realms/heartwood",
        supervisor=supervisor,
        sandbox=sandbox,
        models=MODELS,
        activity=_ACTIVITY,
    )
    files = gateway.files(
        session="abc123",
        subject="6d1f7c0a-51a4-4d0b-9c1e-0c5a6e2f0001",
        client_id="hw-proj-demo",
        namespace="hw-s-abc123",
        launch_context=_LAUNCH,
        session_end=_END,
    )
    # The listener presents the gateway's serving certificate, whose names the control
    # service verifies, and accepts the control service's client certificate alone.
    assert tomllib.loads(files["deployment.toml"])["activity_listener"] == {
        "host": "0.0.0.0",
        "port": 8444,
        "certificate_file": "/etc/heartwood/deployment/gateway-tls.crt",
        "key_file": "/etc/heartwood/deployment/gateway-tls.key",
        "client_ca_file": "/etc/heartwood/deployment/activity-ca.crt",
        "client_subject": "CN=heartwood-control,O=Heartwood",
    }
    assert files["activity-ca.crt"] == "activity CA"


def test_the_manifest_names_the_session_end_that_the_control_service_set() -> None:
    manifest = tomllib.loads(_files()["deployment.toml"])
    assert manifest["session_end"] == {"ends_at": "2026-11-19T23:30:00Z", "notice_seconds": 900}


def test_the_manifest_states_the_restore_that_created_the_cluster() -> None:
    assert "control_plane_removal" not in tomllib.loads(_files()["deployment.toml"])["worker"]
    restore = Restore(
        "projects/demo/locations/us-central1/backupPlans/heartwood/backups/final-1",
        datetime.fromisoformat("2026-12-17T01:21:40-08:00"),
    )
    files = hosted_gateway(restore).files(
        session="abc123",
        subject="6d1f7c0a-51a4-4d0b-9c1e-0c5a6e2f0001",
        client_id="hw-proj-demo",
        namespace="hw-s-abc123",
        launch_context=_LAUNCH,
        session_end=_END,
    )
    assert tomllib.loads(files["deployment.toml"])["worker"]["control_plane_removal"] == {
        "reason": "restored-from-backup",
        "backup": restore.backup,
        "backup_completed_at": "2026-12-17T09:21:40Z",
    }


class _ConfigMaps:
    def __init__(self, found: dict[str, Any] | None) -> None:
        self.found = found
        self.requested: list[tuple[str, str, str]] = []

    def get(self, kind: str, name: str, namespace: str) -> dict[str, Any] | None:
        self.requested.append((kind, name, namespace))
        return self.found


@pytest.mark.parametrize(
    "data",
    [
        {"backup": "final-1"},
        {"backup": "final-1", "backup_completed_at": "2026-12-17T09:21:40"},
        {"backup": "final-1", "backup_completed_at": "yesterday"},
        {"backup": "../final-1", "backup_completed_at": "2026-12-17T09:21:40Z"},
        {"backup": "", "backup_completed_at": "2026-12-17T09:21:40Z"},
    ],
)
def test_a_restore_record_that_cannot_be_read_states_no_restore(data: dict[str, str]) -> None:
    kubernetes = _ConfigMaps({"data": data})
    assert RestoreRecord(cast(Any, kubernetes), "heartwood-platform").read() is None


def test_the_restore_record_is_read_from_the_control_services_namespace() -> None:
    kubernetes = _ConfigMaps(None)
    record = RestoreRecord(cast(Any, kubernetes), "heartwood-platform")
    assert record.read() is None
    assert kubernetes.requested == [("ConfigMap", "heartwood-restore", "heartwood-platform")]
    kubernetes.found = {
        "data": {"backup": "final-1", "backup_completed_at": "2026-12-17T09:21:40Z"}
    }
    assert record.read() == Restore("final-1", datetime(2026, 12, 17, 9, 21, 40, tzinfo=UTC))
