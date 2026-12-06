# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""The platform's activity listener: activity reports and drain requests over mutual TLS.

The listener runs only when the deployment manifest configures it. Its caller presents a
client certificate that the configured authority issued, with exactly the configured
subject; any other connection is closed before a request is read.
"""

from __future__ import annotations

import asyncio
import logging
import ssl
from collections.abc import Iterator
from contextlib import contextmanager
from functools import partial
from threading import Thread
from typing import Any

import uvicorn
from cryptography import x509
from pydantic import ValidationError
from uvicorn.protocols.http.h11_impl import H11Protocol

from heartwood.gateway._activity_settings import ActivityListenerDeployment
from heartwood.gateway._asgi import (
    AsgiReceive,
    AsgiScope,
    AsgiSend,
    _scope_string,
    _send_json_response,
)
from heartwood.gateway._deployment import DeploymentError
from heartwood.gateway._gateway import SessionGateway
from heartwood.gateway._lifecycle import GatewayClosedError
from heartwood.schemas.gateway_activity import GatewayDrainRequest

_LOGGER = logging.getLogger(__name__)
_MAX_BODY_BYTES = 4096
_ACTIVITY_PATH = "/platform/activity"
_DRAIN_PATH = "/platform/drain"


def client_subject_matches(ssl_object: ssl.SSLObject | None, expected: x509.Name) -> bool:
    """Return whether the verified peer certificate carries exactly the expected subject."""
    if ssl_object is None:
        return False
    certificate = ssl_object.getpeercert(binary_form=True)
    if not certificate:
        return False
    return x509.load_der_x509_certificate(certificate).subject == expected


def _subject_checked_protocol(expected: x509.Name) -> type[H11Protocol]:
    class SubjectCheckedProtocol(H11Protocol):
        """Close a connection whose verified client certificate names another subject."""

        def connection_made(self, transport: asyncio.Transport) -> None:  # type: ignore[override]
            super().connection_made(transport)
            self._refused = not client_subject_matches(
                transport.get_extra_info("ssl_object"), expected
            )
            if self._refused:
                transport.abort()

        def data_received(self, data: bytes) -> None:
            if not self._refused:
                super().data_received(data)

    return SubjectCheckedProtocol


class ActivityListenerApp:
    """ASGI app with exactly the two platform calls."""

    def __init__(self, gateway: SessionGateway, *, reopen_after_seconds: int) -> None:
        self.gateway = gateway
        self.reopen_after_seconds = reopen_after_seconds

    async def __call__(self, scope: AsgiScope, receive: AsgiReceive, send: AsgiSend) -> None:
        """Answer one HTTP request; the TLS layer already authenticated the caller."""
        if _scope_string(scope, "type") != "http":
            return
        path = _scope_string(scope, "path")
        method = _scope_string(scope, "method")
        if path not in {_ACTIVITY_PATH, _DRAIN_PATH}:
            await _send_json_response(send, status_code=404, body={"error": "not found"})
            return
        if (path, method) not in {(_ACTIVITY_PATH, "GET"), (_DRAIN_PATH, "POST")}:
            await _send_json_response(send, status_code=405, body={"error": "method not allowed"})
            return
        try:
            if path == _ACTIVITY_PATH:
                report = await asyncio.to_thread(self.gateway.activity)
                body: dict[str, Any] = report.model_dump(mode="json")
            else:
                content = await _read_body(receive)
                if content is None:
                    await _send_json_response(
                        send, status_code=413, body={"error": "request body is too large"}
                    )
                    return
                try:
                    request = GatewayDrainRequest.model_validate_json(content)
                except ValidationError as error:
                    malformed = error.errors()[0]["type"] == "json_invalid"
                    await _send_json_response(
                        send,
                        status_code=400 if malformed else 422,
                        body={
                            "error": "request body must be valid JSON"
                            if malformed
                            else "invalid drain request"
                        },
                    )
                    return
                result = await asyncio.to_thread(
                    partial(
                        self.gateway.drain,
                        request,
                        reopen_after=self.reopen_after_seconds,
                    )
                )
                body = result.model_dump(mode="json")
        except GatewayClosedError:
            await _send_json_response(
                send, status_code=503, body={"error": "gateway is shutting down or stopped"}
            )
            return
        except Exception as error:
            # An unreadable session journal leaves the activity unknown; nothing is closed.
            # Only the error's type and stable code: its text can name sessions or state paths.
            _LOGGER.warning(
                "gateway activity is unavailable: %s %s",
                type(error).__name__,
                getattr(error, "code", "without a code"),
            )
            await _send_json_response(
                send, status_code=500, body={"error": "gateway activity is unavailable"}
            )
            return
        await _send_json_response(send, status_code=200, body=body)


async def _read_body(receive: AsgiReceive) -> bytes | None:
    chunks: list[bytes] = []
    total = 0
    while True:
        message = await receive()
        if message.get("type") != "http.request":
            return b"".join(chunks)
        chunk = message.get("body", b"")
        if isinstance(chunk, bytes):
            total += len(chunk)
            if total > _MAX_BODY_BYTES:
                return None
            chunks.append(chunk)
        if not message.get("more_body"):
            return b"".join(chunks)


def activity_listener_config(
    gateway: SessionGateway, settings: ActivityListenerDeployment
) -> uvicorn.Config:
    """Return the listener's server configuration with mutual TLS and the subject check."""
    context = settings.server_context()
    return uvicorn.Config(
        ActivityListenerApp(gateway, reopen_after_seconds=settings.reopen_after_seconds),
        host=settings.host,
        port=settings.port,
        http=_subject_checked_protocol(settings.expected_subject),
        ws="none",
        lifespan="off",
        log_level="warning",
        access_log=False,
        proxy_headers=False,
        server_header=False,
        ssl_context_factory=lambda _config, _default: context,
    )


@contextmanager
def serve_activity_listener(
    gateway: SessionGateway, settings: ActivityListenerDeployment | None
) -> Iterator[int | None]:
    """Serve the listener beside the gateway while the block runs; off without settings.

    The socket is bound before the block starts, so a refused address stops the launch.
    Yields the bound port.
    """
    if settings is None:
        yield None
        return
    config = activity_listener_config(gateway, settings)
    server = uvicorn.Server(config)
    with config.bind_socket() as listener:
        listener.set_inheritable(False)
        listener.listen(config.backlog)
        thread = Thread(
            target=server.run,
            kwargs={"sockets": [listener]},
            name="heartwood-activity-listener",
            daemon=True,
        )
        thread.start()
        # The thread ends at once when the server cannot start, for example on a TLS failure.
        while not server.started and thread.is_alive():
            thread.join(timeout=0.05)
        if not server.started:
            raise DeploymentError(
                "deployment-manifest", "the activity listener could not start serving"
            )
        try:
            yield int(listener.getsockname()[1])
        finally:
            server.should_exit = True
            thread.join(timeout=10)
