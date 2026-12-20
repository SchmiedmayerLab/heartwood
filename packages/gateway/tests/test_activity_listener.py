# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""The activity listener answers only the configured platform client over mutual TLS."""

from __future__ import annotations

import asyncio
import json
import logging
import socket
import ssl
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import cast
from uuid import uuid4

import httpx
import pytest
import tomli_w
import uvicorn

from heartwood.gateway import ProjectContext, SessionGateway, load_project_deployment
from heartwood.gateway._activity_listener import ActivityListenerApp, serve_activity_listener
from heartwood.gateway._deployment import DeploymentError
from heartwood.gateway._lifecycle import GatewayClosedError
from heartwood.gateway._project import ProjectStateError
from heartwood.schemas import PolicyProfile
from heartwood.schemas.gateway_activity import GatewayActivity, GatewayDrainResult
from packages.gateway.tests.activity_certificates import Credentials, activity_credentials

_DRAIN = {
    "schema_version": "heartwood.gateway-drain-request.v1",
    "purpose": "idle",
    "idle_limit_seconds": 60,
}


@pytest.fixture
def credentials(tmp_path: Path) -> Credentials:
    return activity_credentials(tmp_path / "activity")


@pytest.fixture
def listener(tmp_path: Path, credentials: Credentials) -> Iterator[str]:
    (tmp_path / "project").mkdir()
    gateway = SessionGateway(
        project=ProjectContext(tmp_path / "project"), env={}, backend_id="deterministic"
    )
    # The gateway has been idle for an hour, longer than the drain's idle limit.
    gateway._operations.started_at -= 3600
    try:
        with serve_activity_listener(gateway, credentials.settings) as port:
            yield f"https://127.0.0.1:{port}"
    finally:
        gateway.stop()


def _client(credentials: Credentials, client: str | None) -> httpx.Client:
    context = ssl.create_default_context(cafile=credentials.settings.client_ca_file)
    if client is not None:
        context.load_cert_chain(
            credentials.directory / f"{client}.crt", credentials.directory / f"{client}.key"
        )
    return httpx.Client(verify=context, timeout=5)


def test_the_configured_client_reads_activity_and_drains(
    listener: str, credentials: Credentials
) -> None:
    with _client(credentials, "control") as client:
        activity = client.get(f"{listener}/platform/activity")
        drain = client.post(f"{listener}/platform/drain", json=_DRAIN)
        invalid = client.post(
            f"{listener}/platform/drain", json={**_DRAIN, "idle_limit_seconds": 0}
        )
        update = client.post(
            f"{listener}/platform/drain",
            json={"schema_version": _DRAIN["schema_version"], "purpose": "update"},
        )
        malformed = client.post(f"{listener}/platform/drain", content=b"{not json")
        oversized = client.post(f"{listener}/platform/drain", content=b"{" * 8192)
        wrong_method = client.get(f"{listener}/platform/drain")
        unknown = client.get(f"{listener}/sessions")

    assert activity.status_code == 200
    assert GatewayActivity.model_validate(activity.json()).admission == "open"
    assert drain.status_code == 200
    result = GatewayDrainResult.model_validate(drain.json())
    assert result.status == "drained"
    assert (invalid.status_code, malformed.status_code, oversized.status_code) == (422, 400, 413)
    assert GatewayDrainResult.model_validate(update.json()).status == "drained"
    assert (wrong_method.status_code, unknown.status_code) == (405, 404)


@pytest.mark.parametrize("client", [None, "other-authority", "other-subject"])
def test_every_other_caller_is_refused(
    listener: str, credentials: Credentials, client: str | None
) -> None:
    with _client(credentials, client) as connection:
        for method, path in (("GET", "/platform/activity"), ("POST", "/platform/drain")):
            with pytest.raises(httpx.TransportError):
                connection.request(method, f"{listener}{path}", json=_DRAIN)
    with _client(credentials, "control") as control:
        # The refused drain closed nothing.
        assert control.get(f"{listener}/platform/activity").json()["admission"] == "open"


def test_the_listener_is_off_without_the_manifest_table(tmp_path: Path) -> None:
    gateway = SessionGateway(project=ProjectContext(tmp_path), env={}, backend_id="deterministic")
    try:
        with serve_activity_listener(gateway, None) as port:
            assert port is None
    finally:
        gateway.stop()


def _manifest(tmp_path: Path, listener: dict[str, object] | None) -> Path:
    workspace = tmp_path / "research"
    workspace.mkdir(exist_ok=True)
    state = tmp_path / "protected"
    state.mkdir(mode=0o700, exist_ok=True)
    identity = uuid4()
    record: dict[str, object] = {
        "schema_version": "heartwood.project-deployment.v1",
        "project_id": str(identity),
        "workspace": str(workspace),
        "state_root": str(state / str(identity)),
        "policy": PolicyProfile(
            policy_id="deployment-test",
            platform_id="generic",
            allowed_action_review_modes=("review-all",),
            allowed_credential_backends=("process",),
        ).model_dump(exclude_none=True),
    }
    if listener is not None:
        record["activity_listener"] = listener
    manifest = tmp_path / "deployment.toml"
    manifest.write_text(tomli_w.dumps(record))
    manifest.chmod(0o600)
    return manifest


def test_the_manifest_enables_the_listener_and_checks_its_files(
    tmp_path: Path, credentials: Credentials
) -> None:
    settings = {**credentials.settings.model_dump(mode="json"), "port": 8444}
    workspace = tmp_path / "research"
    absent = load_project_deployment(_manifest(tmp_path, None), project_root=workspace)
    assert absent.activity_listener is None

    loaded = load_project_deployment(_manifest(tmp_path, settings), project_root=workspace)
    assert loaded.activity_listener == credentials.settings.model_copy(update={"port": 8444})

    for change, error in (
        ({"client_subject": "not a name"}, DeploymentError),
        ({"certificate_file": "listener.crt"}, DeploymentError),
        ({"client_ca_file": str(credentials.directory / "control.key")}, DeploymentError),
        ({"port": 0, "extra": True}, DeploymentError),
    ):
        with pytest.raises(error):
            load_project_deployment(
                _manifest(tmp_path, {**settings, **change}), project_root=workspace
            )
    credentials.settings.key_file.chmod(0o640)
    with pytest.raises(ProjectStateError, match="owner-only"):
        load_project_deployment(_manifest(tmp_path, settings), project_root=workspace)


@pytest.mark.parametrize("probe", ["tls-1.2", "session-ticket"])
def test_the_listener_requires_tls_1_3_and_issues_no_session_ticket(
    listener: str, credentials: Credentials, probe: str
) -> None:
    context = ssl.create_default_context(cafile=credentials.settings.client_ca_file)
    context.load_cert_chain(
        credentials.directory / "control.crt", credentials.directory / "control.key"
    )
    port = int(listener.rsplit(":", 1)[1])
    if probe == "tls-1.2":
        context.maximum_version = ssl.TLSVersion.TLSv1_2
        with pytest.raises(ssl.SSLError), socket.create_connection(("127.0.0.1", port)) as raw:
            context.wrap_socket(raw, server_hostname="127.0.0.1")
        return
    with (
        socket.create_connection(("127.0.0.1", port)) as raw,
        context.wrap_socket(raw, server_hostname="127.0.0.1") as connection,
    ):
        connection.sendall(
            b"GET /platform/activity HTTP/1.1\r\nHost: listener\r\nConnection: close\r\n\r\n"
        )
        response = b""
        while chunk := connection.recv(4096):
            response += chunk
        assert response.startswith(b"HTTP/1.1 200")
        assert connection.version() == "TLSv1.3"
        # A ticket would have arrived with the response; none is issued.
        assert connection.session is None or not connection.session.has_ticket


class _App:
    """Call the listener's ASGI app with a gateway that fails the way a test needs."""

    def __init__(self, error: Exception) -> None:
        self.error = error

    def activity(self) -> GatewayActivity:
        raise self.error

    def __call__(self, path: str, method: str = "GET") -> tuple[int, dict[str, object]]:
        app = ActivityListenerApp(self, reopen_after_seconds=60)  # type: ignore[arg-type]
        sent: list[dict[str, object]] = []

        async def receive() -> dict[str, object]:
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(message: dict[str, object]) -> None:
            sent.append(message)

        asyncio.run(app({"type": "http", "path": path, "method": method}, receive, send))
        body = next(message["body"] for message in sent if message["type"] == "http.response.body")
        assert isinstance(body, bytes)
        return cast(int, sent[0]["status"]), json.loads(body)


def test_an_unreadable_journal_answers_500_and_logs_only_type_and_code(
    caplog: pytest.LogCaptureFixture,
) -> None:
    error = DeploymentError("deployment-manifest", "session-secret at /protected/state")
    with caplog.at_level(logging.WARNING, logger="heartwood.gateway._activity_listener"):
        status, body = _App(error)("/platform/activity")
    assert (status, body) == (500, {"error": "gateway activity is unavailable"})
    assert [record.getMessage() for record in caplog.records] == [
        "gateway activity is unavailable: DeploymentError HW-DEPLOY-001"
    ]
    assert _App(GatewayClosedError("stopping"))("/platform/activity")[0] == 503


def test_a_listener_that_cannot_start_stops_the_launch(
    tmp_path: Path, credentials: Credentials, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(_server: uvicorn.Server, **_kwargs: object) -> None:
        raise OSError("synthetic startup failure")

    monkeypatch.setattr(uvicorn.Server, "run", fail)
    monkeypatch.setattr(threading, "excepthook", lambda _args: None)
    gateway = SessionGateway(project=ProjectContext(tmp_path), env={}, backend_id="deterministic")
    try:
        with (
            pytest.raises(DeploymentError, match="could not start"),
            serve_activity_listener(gateway, credentials.settings),
        ):
            pytest.fail("the launch continued without a listener")
    finally:
        gateway.stop()
