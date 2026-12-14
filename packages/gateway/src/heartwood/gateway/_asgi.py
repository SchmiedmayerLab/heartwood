# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""ASGI transport adapter for the session gateway."""

from __future__ import annotations

import asyncio
import html
import json
import mimetypes
import re
from collections.abc import Awaitable, Callable, Mapping
from functools import partial
from pathlib import Path
from typing import Literal, cast
from urllib.parse import parse_qs, urlsplit

from pydantic import ValidationError

from heartwood.gateway._access import (
    CAPABILITY_HEADER,
    AccessResponse,
    AccessUnavailableError,
    GatewayAccess,
    LaunchCapability,
    LaunchRequest,
    LaunchResponse,
)
from heartwood.gateway._diagnostics import diagnostic_for
from heartwood.gateway._gateway import SessionGateway
from heartwood.gateway._identity import IDENTITY_INGRESS_MODE, IdentityAccess
from heartwood.gateway._ingress import (
    IngressConfigurationError,
    IngressPolicy,
    IngressRequestError,
)
from heartwood.gateway._lifecycle import GatewayClosedError
from heartwood.gateway._project_activity import ProjectOwnershipError
from heartwood.gateway._rest import RestGateway, RestRequest
from heartwood.persistence import NativeLockUnavailableError
from heartwood.session import JsonValue, SessionEvent, validate_session_id

AsgiMessage = dict[str, object]
AsgiReceive = Callable[[], Awaitable[AsgiMessage]]
AsgiScope = Mapping[str, object]
AsgiSend = Callable[[AsgiMessage], Awaitable[None]]
_HEAD_TAG = re.compile(r"<head\b[^>]*>", re.IGNORECASE)
_MAX_REQUEST_BODY_BYTES = 1_048_576
_SIGN_IN_DISPLAY_PATH = "/settings/identity"
_MAX_AUTH_FRAME_BYTES = 8192
_AUTH_FRAME_TIMEOUT_SECONDS = 5.0


class _RequestBodyTooLargeError(ValueError):
    """Raised when an HTTP request exceeds the bounded gateway envelope."""


class GatewayAsgiApp:
    """ASGI app exposing gateway commands over HTTP and events over WebSocket."""

    def __init__(
        self,
        gateway: SessionGateway,
        *,
        static_dir: Path | None = None,
        ingress: IngressPolicy | None = None,
        access: GatewayAccess | None = None,
    ) -> None:
        """Create an app with safe loopback ingress and a fresh capability unless supplied."""
        self.gateway = gateway
        self.rest = RestGateway(gateway)
        self.static_dir = static_dir
        self.ingress = IngressPolicy.create() if ingress is None else ingress
        self.access = LaunchCapability.generate() if access is None else access
        if (self.ingress.mode == IDENTITY_INGRESS_MODE) != isinstance(self.access, IdentityAccess):
            raise IngressConfigurationError(
                "identity-proxy ingress and identity access require each other"
            )

    async def __call__(self, scope: AsgiScope, receive: AsgiReceive, send: AsgiSend) -> None:
        """Handle one ASGI connection."""
        scope_type = _scope_string(scope, "type")
        if scope_type == "lifespan":
            await self._handle_lifespan(receive, send)
        elif scope_type == "http":
            await self._handle_http(scope, receive, send)
        elif scope_type == "websocket":
            await self._handle_websocket(scope, receive, send)
        else:
            msg = f"unsupported ASGI scope type: {scope_type}"
            raise ValueError(msg)

    async def _handle_lifespan(self, receive: AsgiReceive, send: AsgiSend) -> None:
        while True:
            message = await receive()
            message_type = _message_type(message)
            if message_type == "lifespan.startup":
                self.gateway.start()
                if isinstance(self.access, IdentityAccess):
                    self.access.start_session_checks()
                await send({"type": "lifespan.startup.complete"})
            elif message_type == "lifespan.shutdown":
                if isinstance(self.access, IdentityAccess):
                    await asyncio.to_thread(self.access.stop_session_checks)
                self.gateway.stop()
                await send({"type": "lifespan.shutdown.complete"})
                return

    async def _handle_http(self, scope: AsgiScope, receive: AsgiReceive, send: AsgiSend) -> None:
        try:
            request = self.ingress.validate_scope(scope)
        except IngressRequestError as error:
            diagnostic = diagnostic_for("gateway-request")
            await _send_json_response(
                send,
                status_code=error.status_code,
                body={
                    "code": diagnostic.code,
                    "error": str(error),
                },
            )
            return
        method = _scope_string(scope, "method")
        if request.path == "/launch":
            await self._handle_launch(method=method, receive=receive, send=send)
            return
        headers = _scope_headers(scope)
        owned = await asyncio.to_thread(
            partial(
                self.access.browser_response,
                method=method,
                path=request.path,
                query_string=request.query_string,
                headers=headers,
            )
        )
        if owned is not None:
            await _send_access_response(send, owned)
            return
        route = _session_events_stream_route(request.path)
        if route is not None and method == "GET":
            try:
                valid = await self._subscription_access(headers)
            except AccessUnavailableError as error:
                await _send_access_response(
                    send, AccessResponse(error.status_code, check_id="gateway-identity-provider")
                )
                return
            if valid is None:
                await self._send_access_required(send)
                return
            try:
                route = validate_session_id(route)
            except ValueError as error:
                await _send_json_response(send, status_code=422, body={"error": str(error)})
                return
            try:
                after = _optional_int(_query_values(request.query_string).get("after", [None])[0])
            except ValueError:
                await _send_json_response(send, status_code=400, body={"error": "invalid after"})
                return
            await self._handle_sse(
                session_id=route, after_sequence=after, receive=receive, send=send, valid=valid
            )
            return

        requires_capability = _is_gateway_api_path(request.path)
        actor_id: str | None = None
        if requires_capability:
            try:
                actor_id = await asyncio.to_thread(self.access.principal, headers)
            except AccessUnavailableError as error:
                await _send_access_response(
                    send, AccessResponse(error.status_code, check_id="gateway-identity-provider")
                )
                return
            if actor_id is None:
                await self._send_access_required(send)
                return

        try:
            body = await _read_http_body(receive)
        except _RequestBodyTooLargeError:
            await _send_json_response(
                send,
                status_code=413,
                body={"error": "gateway request body exceeds 1 MiB"},
            )
            return
        try:
            decoded_body = body.decode("utf-8")
        except UnicodeDecodeError:
            await _send_json_response(
                send,
                status_code=400,
                body={"error": "gateway request body must be UTF-8"},
            )
            return
        if actor_id is not None:
            display_name = (
                await asyncio.to_thread(self.access.display_name, headers)
                if request.path == _SIGN_IN_DISPLAY_PATH and method == "GET"
                else None
            )
            response = await asyncio.to_thread(
                self.rest.handle,
                RestRequest(
                    method=method,
                    path=_path_with_query(
                        path=request.path,
                        query_string=request.query_string,
                    ),
                    body=decoded_body,
                    actor_id=actor_id,
                    display_name=display_name,
                ),
            )
            await _send_json_response(send, status_code=response.status_code, body=response.body)
            return

        if self.static_dir is not None and method == "GET":
            await _send_static_response(
                send,
                static_dir=self.static_dir,
                path=request.path,
                browser_base_path=self.ingress.browser_base_path,
                browser_origin=request.external_origin,
                framing="'none'" if self.ingress.mode == IDENTITY_INGRESS_MODE else "'self'",
            )
            return
        await _send_json_response(send, status_code=404, body={"error": "unknown gateway route"})

    async def _handle_launch(self, *, method: str, receive: AsgiReceive, send: AsgiSend) -> None:
        if method != "POST":
            await self._send_access_required(send, status_code=403)
            return
        try:
            request = LaunchRequest.model_validate_json(await _read_http_body(receive))
        except (ValidationError, _RequestBodyTooLargeError):
            await _send_json_response(
                send, status_code=400, body={"error": "Invalid launch request"}
            )
            return
        capability = self.access.exchange_launch_token(request.token)
        if capability is None:
            await self._send_access_required(send, status_code=403)
            return
        await _send_json_response(
            send, status_code=200, body=LaunchResponse(capability=capability).model_dump()
        )

    async def _handle_sse(
        self,
        *,
        session_id: str,
        after_sequence: int | None,
        valid: Callable[[], bool],
        receive: AsgiReceive,
        send: AsgiSend,
    ) -> None:
        try:
            stream, snapshot = await asyncio.to_thread(
                partial(
                    self.gateway.open_event_stream,
                    session_id=session_id,
                    after_sequence=after_sequence,
                )
            )
        except GatewayClosedError as error:
            await _send_json_response(send, status_code=503, body={"error": str(error)})
            return
        except ProjectOwnershipError as error:
            await _send_json_response(send, status_code=409, body={"error": str(error)})
            return
        except NativeLockUnavailableError:
            await _send_json_response(
                send,
                status_code=409,
                body={"error": "project storage does not support required process locks"},
            )
            return
        try:
            await send(
                {
                    "type": "http.response.start",
                    "status": 200,
                    "headers": [
                        (b"content-type", b"text/event-stream"),
                        (b"cache-control", b"no-store"),
                        (b"x-content-type-options", b"nosniff"),
                        (b"referrer-policy", b"no-referrer"),
                        (b"x-accel-buffering", b"no"),
                    ],
                }
            )
            last_sequence = snapshot.projection.revision
            if not valid():
                await send({"type": "http.response.body", "body": b"", "more_body": False})
                return
            await _send_sse_events(
                send,
                snapshot.events,
                projection=snapshot.projection.safe_dict(),
            )

            while not stream.closed and valid():
                signal = await _wait_for_stream_signal(
                    stream.receive_next,
                    receive,
                    check_revocation=valid is not _always_active,
                    disconnect_type="http.disconnect",
                )
                if signal == "disconnect":
                    return
                if signal == "update":
                    snapshot = await asyncio.to_thread(
                        partial(
                            self.gateway.session_snapshot,
                            session_id=session_id,
                            after_sequence=last_sequence,
                        )
                    )
                    last_sequence = snapshot.projection.revision
                    if not valid():
                        break
                    await _send_sse_events(
                        send,
                        snapshot.events,
                        projection=snapshot.projection.safe_dict(),
                    )
        except GatewayClosedError:
            pass
        finally:
            stream.close()
        await send({"type": "http.response.body", "body": b"", "more_body": False})

    async def _handle_websocket(
        self, scope: AsgiScope, receive: AsgiReceive, send: AsgiSend
    ) -> None:
        try:
            request = self.ingress.validate_scope(scope, websocket=True)
        except IngressRequestError:
            await send({"type": "websocket.close", "code": 1008})
            return
        route = _session_events_route(request.path)
        if route is None:
            await send({"type": "websocket.close", "code": 1008})
            return
        try:
            route = validate_session_id(route)
            after = _optional_int(_query_values(request.query_string).get("after", [None])[0])
        except ValueError:
            await send({"type": "websocket.close", "code": 1008})
            return

        await send({"type": "websocket.accept"})
        try:
            valid = await self._subscription_access(_scope_headers(scope))
            if valid is None:
                valid = await self._authorize_socket(receive)
        except AccessUnavailableError:
            await send({"type": "websocket.close", "code": 1013})
            return
        if valid is None:
            await send({"type": "websocket.close", "code": 1008})
            return
        try:
            stream, snapshot = await asyncio.to_thread(
                partial(
                    self.gateway.open_event_stream,
                    session_id=route,
                    after_sequence=after,
                )
            )
        except (GatewayClosedError, ProjectOwnershipError, NativeLockUnavailableError):
            await send({"type": "websocket.close", "code": 1012})
            return
        try:
            last_sequence = snapshot.projection.revision
            if not valid():
                await send({"type": "websocket.close", "code": 1008})
                return
            await _send_websocket_events(
                send,
                snapshot.events,
                projection=snapshot.projection.safe_dict(),
            )

            while not stream.closed and valid():
                signal = await _wait_for_stream_signal(
                    stream.receive_next,
                    receive,
                    check_revocation=valid is not _always_active,
                    disconnect_type="websocket.disconnect",
                )
                if signal == "disconnect":
                    return
                if signal == "update":
                    snapshot = await asyncio.to_thread(
                        partial(
                            self.gateway.session_snapshot,
                            session_id=route,
                            after_sequence=last_sequence,
                        )
                    )
                    last_sequence = snapshot.projection.revision
                    if not valid():
                        break
                    await _send_websocket_events(
                        send,
                        snapshot.events,
                        projection=snapshot.projection.safe_dict(),
                    )
        except GatewayClosedError:
            pass
        finally:
            stream.close()
        await send({"type": "websocket.close", "code": 1012 if valid() else 1008})

    async def _subscription_access(
        self, headers: Mapping[str, tuple[str, ...]]
    ) -> Callable[[], bool] | None:
        """Admit a stream and return the check that keeps it open, or None.

        A browser stream is bound to the single sign-in that admitted it, and a stream of
        an access token ends when the token expires. Admission may ask the identity
        provider, so it runs on a worker thread.
        """
        if isinstance(self.access, IdentityAccess):
            return await asyncio.to_thread(self.access.stream_validity, headers)
        for capability in headers.get(CAPABILITY_HEADER, ()):
            if self.access.principal({CAPABILITY_HEADER: (capability,)}) is not None:
                return _always_active
        return None

    async def _authorize_socket(self, receive: AsgiReceive) -> Callable[[], bool] | None:
        try:
            async with asyncio.timeout(_AUTH_FRAME_TIMEOUT_SECONDS):
                message = await receive()
                if message.get("type") == "websocket.connect":
                    message = await receive()
        except TimeoutError:
            return None
        raw = message.get("text")
        if (
            message.get("type") != "websocket.receive"
            or not isinstance(raw, str)
            or len(raw.encode("utf-8")) > _MAX_AUTH_FRAME_BYTES
        ):
            return None
        try:
            payload = json.loads(raw)
        except (ValueError, RecursionError):
            return None
        if (
            not isinstance(payload, dict)
            or set(payload) != {"type", "capability"}
            or payload["type"] != "authenticate"
            or not isinstance(payload["capability"], str)
        ):
            return None
        return await self._subscription_access({CAPABILITY_HEADER: (payload["capability"],)})

    async def _send_access_required(self, send: AsgiSend, *, status_code: int = 401) -> None:
        await _send_access_response(
            send, AccessResponse(status_code, check_id=self.access.refusal_check)
        )


def _always_active() -> bool:
    """Keep a stream of the process-lifetime launch capability open."""
    return True


async def _read_http_body(receive: AsgiReceive) -> bytes:
    chunks: list[bytes] = []
    total_bytes = 0
    more_body = True
    while more_body:
        message = await receive()
        body = message.get("body", b"")
        if isinstance(body, bytes):
            total_bytes += len(body)
            if total_bytes > _MAX_REQUEST_BODY_BYTES:
                raise _RequestBodyTooLargeError
            chunks.append(body)
        more_body = bool(message.get("more_body", False))
    return b"".join(chunks)


async def _send_websocket_events(
    send: AsgiSend,
    events: tuple[SessionEvent, ...],
    *,
    projection: Mapping[str, object],
) -> None:
    payload = {
        "events": [event.model_dump(mode="json") for event in events],
        "projection": projection,
    }
    await send(
        {
            "type": "websocket.send",
            "text": json.dumps(payload, separators=(",", ":")),
        }
    )


async def _send_sse_events(
    send: AsgiSend,
    events: tuple[SessionEvent, ...],
    *,
    projection: Mapping[str, object],
) -> None:
    payload = {
        "events": [event.model_dump(mode="json") for event in events],
        "projection": projection,
    }
    body = (
        f"event: heartwood-session-events\ndata: {json.dumps(payload, separators=(',', ':'))}\n\n"
    ).encode()
    await send({"type": "http.response.body", "body": body, "more_body": True})


async def _send_access_response(send: AsgiSend, response: AccessResponse) -> None:
    """Send a redirect, or a refusal that carries only its stable diagnostic."""
    if response.location is None and response.status_code != 204:
        diagnostic = diagnostic_for(response.check_id or "gateway-capability")
        await _send_json_response(
            send,
            status_code=response.status_code,
            body={"code": diagnostic.code, "error": diagnostic.next_action},
            cookies=response.cookies,
        )
        return
    headers = [
        (b"cache-control", b"no-store"),
        (b"referrer-policy", b"no-referrer"),
    ]
    if response.location is not None:
        headers.append((b"location", response.location.encode("ascii")))
    headers.extend((b"set-cookie", cookie.encode("ascii")) for cookie in response.cookies)
    await send({"type": "http.response.start", "status": response.status_code, "headers": headers})
    await send({"type": "http.response.body", "body": b""})


def _scope_headers(scope: AsgiScope) -> dict[str, tuple[str, ...]]:
    headers: dict[str, list[str]] = {}
    for name, value in cast(list[tuple[bytes, bytes]], scope.get("headers", [])):
        headers.setdefault(name.decode("latin-1").lower(), []).append(value.decode("latin-1"))
    return {name: tuple(values) for name, values in headers.items()}


async def _send_json_response(
    send: AsgiSend,
    *,
    status_code: int,
    body: Mapping[str, JsonValue],
    cookies: tuple[str, ...] = (),
) -> None:
    await send(
        {
            "type": "http.response.start",
            "status": status_code,
            "headers": [
                (b"content-type", b"application/json"),
                *((b"set-cookie", cookie.encode("ascii")) for cookie in cookies),
                (b"cache-control", b"no-store"),
                (b"x-content-type-options", b"nosniff"),
                (b"referrer-policy", b"no-referrer"),
                (b"permissions-policy", b"camera=(), geolocation=(), microphone=()"),
            ],
        }
    )
    await send(
        {
            "type": "http.response.body",
            "body": json.dumps(body, separators=(",", ":")).encode("utf-8"),
        }
    )


async def _send_static_response(
    send: AsgiSend,
    *,
    static_dir: Path,
    path: str,
    browser_base_path: str,
    browser_origin: str,
    framing: str,
) -> None:
    resolved = _static_file_path(static_dir, path=path)
    if resolved is None:
        await _send_json_response(send, status_code=404, body={"error": "static asset not found"})
        return
    content_type = mimetypes.guess_type(resolved.name)[0] or "application/octet-stream"
    await send(
        {
            "type": "http.response.start",
            "status": 200,
            "headers": [
                (b"content-type", content_type.encode("ascii")),
                (b"cache-control", b"no-store"),
                (
                    b"content-security-policy",
                    _browser_content_security_policy(browser_origin, framing=framing),
                ),
                (b"permissions-policy", b"camera=(), geolocation=(), microphone=()"),
                (b"referrer-policy", b"no-referrer"),
                (b"x-content-type-options", b"nosniff"),
                (b"x-frame-options", b"DENY" if framing == "'none'" else b"SAMEORIGIN"),
            ],
        }
    )
    body = await asyncio.to_thread(resolved.read_bytes)
    if resolved.name == "index.html":
        body = _inject_browser_base_path(body, browser_base_path=browser_base_path)
    await send({"type": "http.response.body", "body": body})


def _browser_content_security_policy(browser_origin: str, *, framing: str) -> bytes:
    origin = urlsplit(browser_origin)
    websocket_scheme = "wss" if origin.scheme == "https" else "ws"
    websocket_origin = f"{websocket_scheme}://{origin.netloc}"
    policy = (
        "default-src 'none'; "
        "base-uri 'none'; "
        f"connect-src 'self' {websocket_origin}; "
        "font-src 'self'; "
        "form-action 'self'; "
        f"frame-ancestors {framing}; "
        "img-src 'self' data:; "
        "object-src 'none'; "
        "script-src 'self'; "
        "style-src 'self' 'unsafe-inline'"
    )
    return policy.encode("ascii")


async def _wait_for_stream_signal(
    receive_update: Callable[[], Awaitable[object]],
    receive_message: AsgiReceive,
    *,
    disconnect_type: str,
    check_revocation: bool = False,
) -> Literal["disconnect", "message", "update"]:
    update_task: asyncio.Future[object] = asyncio.ensure_future(receive_update())
    message_task: asyncio.Future[AsgiMessage] = asyncio.ensure_future(receive_message())
    tasks = (update_task, message_task)
    try:
        done, _pending = await asyncio.wait(
            tasks,
            return_when=asyncio.FIRST_COMPLETED,
            timeout=1.0 if check_revocation else None,
        )
        if message_task in done:
            message = message_task.result()
            if _message_type(message) == disconnect_type:
                return "disconnect"
        if update_task in done:
            update_task.result()
            return "update"
        return "message"
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


def _path_with_query(*, path: str, query_string: str) -> str:
    if not query_string:
        return path
    return f"{path}?{query_string}"


def _query_values(query_string: str) -> dict[str, list[str | None]]:
    return cast(dict[str, list[str | None]], parse_qs(query_string))


def _session_events_route(path: str) -> str | None:
    parts = tuple(part for part in path.split("/") if part)
    if len(parts) == 3 and parts[0] == "sessions" and parts[2] == "events":
        return parts[1]
    return None


def _session_events_stream_route(path: str) -> str | None:
    parts = tuple(part for part in path.split("/") if part)
    if len(parts) == 4 and parts[0] == "sessions" and parts[2] == "events" and parts[3] == "stream":
        return parts[1]
    return None


def _static_file_path(
    static_dir: Path,
    *,
    path: str,
) -> Path | None:
    root = static_dir.resolve()
    relative = path.lstrip("/")
    if not relative:
        relative = "index.html"
    candidate = (root / relative).resolve()
    if root != candidate and root not in candidate.parents:
        return None
    if candidate.is_file():
        return candidate
    if Path(relative).suffix:
        return None
    fallback = (root / "index.html").resolve()
    if fallback.is_file():
        return fallback
    return None


def _is_gateway_api_path(path: str) -> bool:
    return path.startswith(("/project/", "/research/", "/sessions/", "/settings/")) or path in {
        "/project",
        "/research",
        "/sessions",
        "/settings",
    }


def _optional_int(value: str | None) -> int | None:
    if value is None:
        return None
    return int(value)


def _scope_string(scope: AsgiScope, key: str) -> str:
    value = scope.get(key)
    if isinstance(value, str):
        return value
    return ""


def _message_type(message: Mapping[str, object]) -> str:
    value = message.get("type")
    if isinstance(value, str):
        return value
    return ""


def _inject_browser_base_path(body: bytes, *, browser_base_path: str) -> bytes:
    """Inject the one gateway-owned browser route into the built index."""
    try:
        document = body.decode("utf-8")
    except UnicodeDecodeError:
        return body
    marker = '<meta name="heartwood-gateway-base"'
    if marker in document:
        return body
    escaped = html.escape(browser_base_path, quote=True)
    metadata = f'<meta name="heartwood-gateway-base" content="{escaped}" />'
    head = _HEAD_TAG.search(document)
    if head is None:
        return body
    return f"{document[: head.end()]}\n    {metadata}{document[head.end() :]}".encode()
