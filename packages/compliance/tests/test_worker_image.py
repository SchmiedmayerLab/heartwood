# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""Behavioral checks for the native worker launch profile."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import runpy
import signal
import subprocess
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock, patch

import grpc  # type: ignore[import-untyped]  # The pinned grpcio wheel has no typing metadata.
import pytest
from openshell import DeletionOutcome, DeletionResult
from openshell._proto import openshell_pb2

_ROOT = Path(__file__).resolve().parents[3]
_PROBE_ID = "accepted-probe"
_PROBE_DIGEST = "2" * 64


# Use the real gRPC base so the fake exercises the production exception handler.
class _ProbeRpcError(grpc.RpcError):  # type: ignore[misc]
    def __init__(self, status: grpc.StatusCode) -> None:
        super().__init__(status.name)
        self._status = status

    def code(self) -> grpc.StatusCode:
        return self._status


@pytest.fixture
def hosted_probe(tmp_path: Path) -> tuple[Mock, Path]:
    gateway = tmp_path / "openshell/gateways/session"
    gateway.mkdir(parents=True)
    (gateway / "metadata.json").write_text('{"gateway_endpoint":"https://gateway.test"}')
    (tmp_path / "worker-policy.json").write_text("{}")
    manifest = tmp_path / "deployment.toml"
    original = f"""[worker]
gateway = "session"
workspace = "research"
policy_path = "worker-policy.json"
policy_file_sha256 = "{hashlib.sha256(b"{}").hexdigest()}"
sandbox_policy_sha256 = "{"0" * 64}"
image_repository = "worker"
image_digest = "sha256:{"1" * 64}"
cpu = "1"
memory = "1Gi"
provider = "model"
"""
    manifest.write_text(original)
    client = Mock()
    client.create.return_value = SimpleNamespace(id=_PROBE_ID)
    client.get.side_effect = lambda *_args, **_options: SimpleNamespace(
        id=_PROBE_ID, labels=dict(client.create.call_args.kwargs["labels"])
    )
    client.wait_ready.return_value = SimpleNamespace(
        id=_PROBE_ID,
        status=SimpleNamespace(
            configuration_admission=SimpleNamespace(
                state=openshell_pb2.CONFIGURATION_ADMISSION_STATE_ACCEPTED,
                policy_hash=_PROBE_DIGEST,
            )
        ),
    )
    client.delete.return_value = SimpleNamespace(sandbox_id=_PROBE_ID)
    return client, manifest


def _run_hosted_probe(client: Mock, manifest: Path) -> None:
    script = _ROOT / "images/hosted/policy.py"
    directory = str(manifest.parent)
    with (
        patch("openshell.SandboxClient", return_value=client),
        patch.object(signal, "signal"),
        patch.object(sys, "argv", [str(script), directory, directory]),
    ):
        runpy.run_path(str(script), run_name="__main__")


def test_hosted_policy_probe_cleans_up_after_a_lost_create_reply(
    hosted_probe: tuple[Mock, Path],
) -> None:
    client, manifest = hosted_probe
    original = manifest.read_bytes()
    lost = TimeoutError("create reply lost")
    client.create.side_effect = lost
    with pytest.raises(TimeoutError) as error:
        _run_hosted_probe(client, manifest)

    assert error.value is lost
    create = client.create.call_args.kwargs
    name = create["name"]
    marker = create["labels"]["heartwood.attempt"]
    assert marker != name
    assert len(bytes.fromhex(marker)) == 16
    assert create["spec"].template.labels["heartwood.attempt"] == marker
    assert [call[0] for call in client.method_calls] == ["create", "get", "delete", "wait_deleted"]
    client.get.assert_called_once_with(name, workspace="research")
    client.delete.assert_called_once_with(
        name, workspace="research", allow_missing=True, timeout_seconds=60
    )
    client.wait_deleted.assert_called_once_with(
        name, workspace="research", expected_sandbox_id=_PROBE_ID, timeout_seconds=60
    )
    assert manifest.read_bytes() == original


@pytest.mark.parametrize("lookup", ["already-exists", "name-only-match"])
def test_hosted_policy_probe_does_not_delete_without_proof_of_ownership(
    hosted_probe: tuple[Mock, Path], lookup: str
) -> None:
    client, manifest = hosted_probe
    original = manifest.read_bytes()
    failure: Exception = TimeoutError("create reply lost")
    if lookup == "already-exists":
        failure = _ProbeRpcError(grpc.StatusCode.ALREADY_EXISTS)
    else:
        client.get.side_effect = lambda name, **_options: SimpleNamespace(
            id="unrelated-sandbox",
            labels={"heartwood.project": "policy-probe", "heartwood.attempt": name},
        )
    client.create.side_effect = failure

    with pytest.raises(type(failure)) as error:
        _run_hosted_probe(client, manifest)

    assert error.value is failure
    if lookup == "already-exists":
        client.get.assert_not_called()
    else:
        client.get.assert_called_once()
    client.delete.assert_not_called()
    client.wait_deleted.assert_not_called()
    assert manifest.read_bytes() == original


def test_hosted_policy_probe_fences_a_name_after_an_uncertain_create_and_absent_lookup(
    hosted_probe: tuple[Mock, Path],
) -> None:
    client, manifest = hosted_probe
    original = manifest.read_bytes()
    lost = TimeoutError("create reply lost")
    client.create.side_effect = lost
    client.get.side_effect = _ProbeRpcError(grpc.StatusCode.NOT_FOUND)
    fenced: set[tuple[str, str]] = set()

    def delete(
        name: str, *, workspace: str, allow_missing: bool, timeout_seconds: float
    ) -> DeletionResult:
        assert allow_missing
        assert timeout_seconds == 60
        fenced.add((workspace, name))
        return DeletionResult(DeletionOutcome.ALREADY_ABSENT)

    client.delete.side_effect = delete
    with pytest.raises(TimeoutError) as error:
        _run_hosted_probe(client, manifest)

    assert error.value is lost
    created = client.create.call_args.kwargs
    assert fenced == {("research", created["name"])}
    assert [call[0] for call in client.method_calls] == ["create", "get", "delete"]
    assert manifest.read_bytes() == original


def test_hosted_policy_probe_waits_if_deletion_finds_the_uncertain_create(
    hosted_probe: tuple[Mock, Path],
) -> None:
    client, manifest = hosted_probe
    lost = TimeoutError("create reply lost")
    client.create.side_effect = lost
    client.get.side_effect = _ProbeRpcError(grpc.StatusCode.NOT_FOUND)
    client.delete.return_value = DeletionResult(DeletionOutcome.ACCEPTED, _PROBE_ID)
    with pytest.raises(TimeoutError) as error:
        _run_hosted_probe(client, manifest)

    assert error.value is lost
    name = client.create.call_args.kwargs["name"]
    client.wait_deleted.assert_called_once_with(
        name, workspace="research", expected_sandbox_id=_PROBE_ID, timeout_seconds=60
    )


def test_hosted_policy_probe_leaves_a_known_absent_probe_alone(
    hosted_probe: tuple[Mock, Path],
) -> None:
    client, manifest = hosted_probe
    client.get.side_effect = _ProbeRpcError(grpc.StatusCode.NOT_FOUND)

    _run_hosted_probe(client, manifest)

    client.get.assert_called_once()
    client.delete.assert_not_called()
    assert f'sandbox_policy_sha256 = "{_PROBE_DIGEST}"' in manifest.read_text()


def test_hosted_policy_probe_does_not_delete_a_replacement_with_the_same_labels(
    hosted_probe: tuple[Mock, Path],
) -> None:
    client, manifest = hosted_probe
    original = manifest.read_bytes()
    client.get.side_effect = lambda *_args, **_options: SimpleNamespace(
        id="replacement", labels=dict(client.create.call_args.kwargs["labels"])
    )

    with pytest.raises(RuntimeError, match="does not match this policy probe"):
        _run_hosted_probe(client, manifest)

    client.get.assert_called_once()
    client.delete.assert_not_called()
    client.wait_deleted.assert_not_called()
    assert manifest.read_bytes() == original


@pytest.mark.parametrize("failure_at", ["create", "admission", "cleanup"])
def test_hosted_policy_probe_preserves_the_first_failure(
    hosted_probe: tuple[Mock, Path], failure_at: str
) -> None:
    client, manifest = hosted_probe
    original = manifest.read_bytes()
    interrupted = KeyboardInterrupt("synthetic cleanup interruption")
    primary: BaseException = interrupted
    if failure_at == "create":
        primary = TimeoutError("create reply lost")
        client.create.side_effect = primary
    elif failure_at == "admission":
        primary = SystemExit("synthetic admission failure")
        client.wait_ready.side_effect = primary
    client.delete.side_effect = interrupted

    with pytest.raises(type(primary)) as error:
        _run_hosted_probe(client, manifest)

    assert error.value is primary
    if failure_at != "cleanup":
        assert error.value.__cause__ is interrupted
    client.get.assert_called_once()
    client.delete.assert_called_once()
    client.wait_deleted.assert_not_called()
    assert manifest.read_bytes() == original


def test_hosted_policy_probe_records_the_digest_after_verified_cleanup(
    hosted_probe: tuple[Mock, Path],
) -> None:
    client, manifest = hosted_probe

    _run_hosted_probe(client, manifest)

    assert [call[0] for call in client.method_calls] == [
        "create",
        "wait_ready",
        "get",
        "delete",
        "wait_deleted",
    ]
    assert f'sandbox_policy_sha256 = "{_PROBE_DIGEST}"' in manifest.read_text()


@pytest.fixture
def launcher() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "worker_launch", _ROOT / "images/worker/launch.py"
    )
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_worker_child_receives_only_explicit_environment(launcher: ModuleType) -> None:
    source = {
        "SESSION_API_KEY": "synthetic-attempt-" + "x" * 43,
        "HEARTWOOD_INFERENCE_PLACEHOLDER": "synthetic-placeholder",
        "AWS_SECRET_ACCESS_KEY": "cloud-secret",
        "GH_TOKEN": "repository-secret",
        "HF_TOKEN": "model-secret",
        "JUPYTERHUB_API_TOKEN": "notebook-secret",
        "HEARTWOOD_GATEWAY_CAPABILITY": "gateway-secret",
        "OPENAI_API_KEY": "provider-secret",
        "UNRECOGNIZED_SECRET": "unknown-secret",
        "HTTP_PROXY": "http://unapproved.invalid",
        "HTTPS_PROXY": "http://unapproved.invalid",
        "ALL_PROXY": "http://unapproved.invalid",
        "SSL_CERT_FILE": "/untrusted/cert.pem",
        "PYTHONPATH": "/untrusted/code",
        "LD_PRELOAD": "/untrusted/library.so",
        "BASH_ENV": "/untrusted/startup",
        "OH_ENABLE_VSCODE": "true",
        "OH_TELEMETRY_CONSENT": "granted",
        "OH_TELEMETRY_HTTP_TOKEN": "telemetry-secret",
        "OPENHANDS_AGENT_SERVER_CONFIG_PATH": "/workspace/config.json",
        "HOME": "/host/credential/home",
        "PATH": "/host/bin",
    }
    child = subprocess.run(
        [sys.executable, "-I", "-c", "import json,os;print(json.dumps(dict(os.environ)))"],
        env=launcher.worker_environment(source),
        close_fds=True,
        capture_output=True,
        text=True,
        check=True,
    )
    environment = json.loads(child.stdout)
    assert environment["SESSION_API_KEY"] == source["SESSION_API_KEY"]
    assert environment["HEARTWOOD_INFERENCE_PLACEHOLDER"] == "synthetic-placeholder"
    assert environment["HOME"] == "/home/heartwood"
    assert environment["OH_TELEMETRY_CONSENT"] == "denied"
    assert environment["OPENHANDS_AGENT_SERVER_CONFIG_PATH"] == "/etc/heartwood/worker.json"
    # The model client resolves each connection, as the supervisor's name mappings expire.
    assert environment["DISABLE_AIOHTTP_TRANSPORT"] == "True"
    for name in source.keys() - {
        "SESSION_API_KEY",
        "HEARTWOOD_INFERENCE_PLACEHOLDER",
        "HOME",
        "PATH",
        "OH_TELEMETRY_CONSENT",
        "OPENHANDS_AGENT_SERVER_CONFIG_PATH",
    }:
        assert name not in environment
    assert source["PATH"] not in environment["PATH"]


def test_worker_admits_only_a_valid_skill_platform(launcher: ModuleType) -> None:
    key = "a" * 43
    environment = launcher.worker_environment(
        {"SESSION_API_KEY": key, "HEARTWOOD_SKILL_PLATFORM": "terra"}
    )
    assert environment["HEARTWOOD_SKILL_PLATFORM"] == "terra"
    assert "HEARTWOOD_SKILL_PLATFORM" not in launcher.worker_environment({"SESSION_API_KEY": key})
    for platform in ("", "Terra", "terra\n", "../terra", "x" * 65):
        with pytest.raises(ValueError, match="Skill platform"):
            launcher.worker_environment(
                {"SESSION_API_KEY": key, "HEARTWOOD_SKILL_PLATFORM": platform}
            )


@pytest.mark.parametrize("key", ["", "short", "a" * 42, "a" * 257, "a" * 43 + "\n"])
def test_worker_rejects_missing_or_invalid_attempt_key(launcher: ModuleType, key: str) -> None:
    with pytest.raises(ValueError, match="attempt key"):
        launcher.worker_environment({"SESSION_API_KEY": key})


@pytest.mark.parametrize(
    ("name", "filename"),
    [
        ("SSL_CERT_FILE", "ca-bundle.crt"),
        ("REQUESTS_CA_BUNDLE", "ca-bundle.crt"),
        ("CURL_CA_BUNDLE", "ca-bundle.crt"),
        ("GIT_SSL_CAINFO", "ca-bundle.crt"),
        ("NODE_EXTRA_CA_CERTS", "ca.crt"),
        ("DENO_CERT", "ca.crt"),
    ],
)
def test_worker_admits_only_the_exact_supervisor_certificate_path(
    launcher: ModuleType,
    name: str,
    filename: str,
) -> None:
    expected = f"/run/openshell-supervisor-ca/material/{filename}"
    environment = launcher.worker_environment({"SESSION_API_KEY": "a" * 43, name: expected})
    assert environment[name] == expected
    for substituted in ("/workspace/ca.pem", expected + "/../untrusted.pem", expected + "\n"):
        environment = launcher.worker_environment({"SESSION_API_KEY": "a" * 43, name: substituted})
        assert name not in environment


@pytest.mark.parametrize("placeholder", ["", "x" * 4097, "x\0y", "x\ny", "x\ry"])
def test_worker_rejects_invalid_placeholder(launcher: ModuleType, placeholder: str) -> None:
    with pytest.raises(ValueError, match="placeholder"):
        launcher.worker_environment(
            {
                "SESSION_API_KEY": "a" * 43,
                "HEARTWOOD_INFERENCE_PLACEHOLDER": placeholder,
            }
        )


def test_native_server_consumes_fixed_profile(
    launcher: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The server is optional in the application install, but required for worker qualification.
    config_module = pytest.importorskip("openhands.agent_server.config")
    for name in tuple(os.environ):
        monkeypatch.delenv(name)
    for name, value in launcher.worker_environment({"SESSION_API_KEY": "a" * 43}).items():
        monkeypatch.setenv(name, value)
    config = config_module.load_config(_ROOT / "images/worker/config.json")
    assert config.session_api_keys == ["a" * 43]
    assert config.max_concurrent_runs == 1
    assert config.conversation_runtime == "local"
    assert not config.conversation_runtime_selectable
    assert not config.enable_browser
    assert not config.enable_vscode
    assert not config.preload_tools
    assert not config.trust_forwarded_headers
    assert config.telemetry.exporter == "none"
    assert config.webhooks == []
    assert config.registered_marketplaces == []
    assert config.workspace_path == Path("/workspace")
    assert config.conversations_path.is_relative_to("/home/heartwood/.local/state/worker")


def test_agent_commands_do_not_inherit_the_attempt_key(
    launcher: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config_module = pytest.importorskip("openhands.agent_server.config")
    terminal = pytest.importorskip("openhands.tools.terminal.env")
    for name in tuple(os.environ):
        monkeypatch.delenv(name)
    for name, value in launcher.worker_environment({"SESSION_API_KEY": "a" * 43}).items():
        monkeypatch.setenv(name, value)
    # The server publishes its key under the indexed name for in-process callers, as it does
    # in the worker before any conversation starts; registering the name restores it afterwards.
    config = config_module.load_config(_ROOT / "images/worker/config.json")
    monkeypatch.setenv("OH_SESSION_API_KEYS_0", "")
    config_module.export_session_api_key(config)
    monkeypatch.setenv("OH_SESSION_API_KEYS_1", "b" * 43)
    assert os.environ["OH_SESSION_API_KEYS_0"] == "a" * 43
    for environment in (
        terminal.build_terminal_env(),
        terminal.build_terminal_env({"SESSION_API_KEY": "c" * 43}),
    ):
        assert environment["HOME"] == "/home/heartwood"
        assert not [
            name
            for name in environment
            if name == "SESSION_API_KEY" or name.startswith("OH_SESSION_API_KEYS_")
        ]
