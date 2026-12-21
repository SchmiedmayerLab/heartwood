# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""The HTTP interface of the platform console.

Documents and static assets load without the session cookie and carry no data; the page
asks ``GET /api/session`` for the sign-in. ``GET /api/deployment`` answers without a
sign-in with the commit that the installation runs, whether it is a development preview
and whether Keycloak delegates sign-in to an identity provider. The session cookie is
``SameSite=Strict``, and every state-changing request with it also needs the console's
``Origin``, a JSON body and the session's CSRF token, because pages of sibling hosts on
the same site still send such a cookie. The command line client sends a bearer token
whose audience is only the console, which the console exchanges like a session's token
and forwards with the interface ``cli`` for the control service's journal. The console
API forwards the person's projects and sessions, decisions, platform operations and the
list of waiting requests to the control service, which authorizes every call; the
console adds no rule of its own.
"""

from __future__ import annotations

import logging
import secrets
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import jwt
from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, RedirectResponse, Response
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from heartwood_platform.common.tokens import (
    INTERFACE_HEADER,
    SIGN_IN_NOT_RECENT,
    AuthenticationError,
    ConsoleUser,
    ResearcherTokens,
)
from heartwood_platform.console.oidc import ProviderRefusedError, ProviderUnavailableError
from heartwood_platform.console.sessions import (
    CALLBACK_PATH,
    SESSION_COOKIE,
    SIGN_IN_COOKIE,
    SIGN_IN_LIFETIME_SECONDS,
    Session,
    Sessions,
    SignedOutError,
    SignOut,
)

CSRF_HEADER = "x-heartwood-csrf"
SIGN_IN_PATH = "/oauth/sign-in"
# A decision or an operation is a short JSON document; the control service has the same bound.
_REQUEST_BYTES = 4096
_DOCUMENT = "console.html"
# Every response carries these.
_HEADERS = (
    (
        b"content-security-policy",
        b"default-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'",
    ),
    (b"x-frame-options", b"DENY"),
    (b"x-content-type-options", b"nosniff"),
    (b"referrer-policy", b"no-referrer"),
    (b"strict-transport-security", b"max-age=31536000"),
)
# Answers that carry a person's data or a sign-in are never stored.
_NO_STORE_PREFIXES = ("/api/", "/oauth/")

_LOGGER = logging.getLogger(__name__)


class _RefusedError(Exception):
    def __init__(self, status: int, message: str, **details: object) -> None:
        super().__init__(message)
        self.status = status
        self.body = {"error": message, **details}


@dataclass(frozen=True, repr=False)
class _Caller:
    """A signed-in browser's session, or a command line client's verified bearer token."""

    session: Session | None
    bearer: str | None = None
    subject: str = ""

    @property
    def interface(self) -> str:
        return "console" if self.session is not None else "cli"


def _security_headers(application: ASGIApp) -> ASGIApp:
    async def wrapped(scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await application(scope, receive, send)
            return
        no_store = str(scope["path"]).startswith(_NO_STORE_PREFIXES)

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                names = {name.lower() for name, _ in _HEADERS}
                headers = [
                    (name, value)
                    for name, value in message.get("headers", [])
                    if name.lower() not in names and not (no_store and name == b"cache-control")
                ]
                headers.extend(_HEADERS)
                if no_store:
                    headers.append((b"cache-control", b"no-store"))
                message = {**message, "headers": headers}
            await send(message)

        await application(scope, receive, send_with_headers)

    return wrapped


def create_app(
    sessions: Sessions,
    command_line_tokens: ResearcherTokens,
    control: httpx.Client,
    *,
    origin: str,
    end_session_url: str,
    static_directory: Path,
    commit: str | None = None,
    preview: bool = False,
    identity_provider: bool = False,
) -> ASGIApp:
    """Build the console for ``origin``, forwarding the console API to ``control``.

    ``command_line_tokens`` verifies bearer tokens for the console's own audience and
    returns a ``ConsoleUser`` only for the command line client. ``end_session_url`` is
    Keycloak's end-session request, to which a browser goes when the console holds no
    session to end. ``static_directory`` holds the built console page and its assets.
    ``commit`` is the commit whose published images the installation runs, and ``preview``
    whether the installation is a development preview, and ``identity_provider`` whether
    Keycloak delegates every sign-in to an identity provider; all three are public.
    """
    fresh_sign_in_url = f"{origin}{SIGN_IN_PATH}?fresh=1"

    def cookie(name: str, value: str, *, lax: bool = False, lifetime: int | None = None) -> str:
        attributes = f"Path=/; HttpOnly; Secure; SameSite={'Lax' if lax else 'Strict'}"
        if lifetime is not None:
            attributes += f"; Max-Age={lifetime}"
        return f"{name}={value}; {attributes}"

    def cleared(name: str, *, lax: bool = False) -> str:
        return cookie(name, "", lax=lax, lifetime=0)

    def json_response(body: dict[str, Any], status: int = 200) -> JSONResponse:
        return JSONResponse(body, status_code=status)

    def health(_: Request) -> Response:
        return json_response({"status": "ok"})

    def deployment(_: Request) -> Response:
        return json_response(
            {"commit": commit, "preview": preview, "identity_provider": identity_provider}
        )

    def document(_: Request) -> Response:
        return FileResponse(static_directory / _DOCUMENT, headers={"cache-control": "no-cache"})

    def favicon(_: Request) -> Response:
        return FileResponse(static_directory / "heartwood-favicon.svg")

    def sign_in(request: Request) -> Response:
        fresh = request.query_params.get("fresh")
        if fresh not in (None, "1"):
            return json_response({"error": "fresh is 1 or absent"}, 400)
        location, transaction = sessions.begin(
            fresh=fresh == "1", replacing=request.cookies.get(SESSION_COOKIE, "")
        )
        response = RedirectResponse(location, status_code=302)
        response.headers.append(
            "set-cookie",
            cookie(SIGN_IN_COOKIE, transaction, lax=True, lifetime=SIGN_IN_LIFETIME_SECONDS),
        )
        return response

    def callback(request: Request) -> Response:
        query = request.query_params
        outcome = ""
        try:
            if any(len(query.getlist(name)) > 1 for name in query):
                raise ProviderRefusedError
            value, _ = sessions.complete(dict(query), request.cookies.get(SIGN_IN_COOKIE, ""))
        except ProviderRefusedError:
            outcome = "?sign-in=failed"
        except ProviderUnavailableError:
            outcome = "?sign-in=unavailable"
        response = RedirectResponse(f"/{outcome}", status_code=302)
        response.headers.append("set-cookie", cleared(SIGN_IN_COOKIE, lax=True))
        if not outcome:
            # A new sign-in replaces the browser's earlier session, whose cookie value
            # then authorizes nothing. The session that the sign-in's start named is
            # already gone; one whose cookie the callback carries goes too.
            previous = request.cookies.get(SESSION_COOKIE)
            if previous:
                sessions.drop(previous)
            response.headers.append("set-cookie", cookie(SESSION_COOKIE, value))
        return response

    def session_state(request: Request) -> Response:
        session = sessions.find(request.cookies.get(SESSION_COOKIE, ""))
        try:
            if session is None:
                raise SignedOutError
            sessions.refresh(session)
        except SignedOutError:
            response = json_response({"error": "not signed in", "sign_in_url": SIGN_IN_PATH}, 401)
            response.headers.append("set-cookie", cleared(SESSION_COOKIE))
            return response
        except ProviderUnavailableError:
            return json_response({"error": "the identity provider is unavailable"}, 503)
        return json_response({"name": session.name, "csrf_token": session.csrf_token})

    def check_change(request: Request) -> None:
        """Refuse a state-changing request from another origin or without a JSON body."""
        if request.headers.get("origin") != origin:
            raise _RefusedError(403, "the request does not come from the console")
        media_type = request.headers.get("content-type", "").partition(";")[0].strip().lower()
        if media_type != "application/json":
            raise _RefusedError(415, "the request body is JSON")

    def check_csrf(request: Request, session: Session) -> None:
        presented = request.headers.get(CSRF_HEADER, "")
        if not secrets.compare_digest(
            presented.encode("utf-8", "surrogatepass"), session.csrf_token.encode()
        ):
            raise _RefusedError(403, "the request lacks the session's CSRF token")

    def caller(request: Request, *, changing: bool) -> _Caller:
        authorization = request.headers.getlist("authorization")
        value = request.cookies.get(SESSION_COOKIE, "")
        if authorization and value:
            raise _RefusedError(400, "send either the console cookie or a bearer token")
        if authorization:
            scheme, _, token = authorization[0].partition(" ")
            if len(authorization) != 1 or scheme.lower() != "bearer" or not token.strip():
                raise _RefusedError(401, "authentication failed")
            try:
                person = command_line_tokens.verify_caller(token.strip())
            except AuthenticationError:
                raise _RefusedError(401, "authentication failed") from None
            except httpx.HTTPError:
                # The realm's key set could not be fetched.
                raise ProviderUnavailableError from None
            if not isinstance(person, ConsoleUser):
                raise _RefusedError(401, "authentication failed")
            if changing:
                media_type = request.headers.get("content-type", "").partition(";")[0]
                if media_type.strip().lower() != "application/json":
                    raise _RefusedError(415, "the request body is JSON")
            return _Caller(None, token.strip(), person.subject)
        if changing:
            check_change(request)
        session = sessions.find(value)
        if session is None:
            raise _RefusedError(401, "not signed in", sign_in_url=SIGN_IN_PATH)
        if changing:
            check_csrf(request, session)
        return _Caller(session, subject=session.subject)

    def control_token(person: _Caller) -> str:
        if person.session is not None:
            return sessions.control_token(person.session)
        assert person.bearer is not None
        try:
            return sessions.exchange(person.bearer, person.subject).access_token
        except ProviderRefusedError:
            raise _RefusedError(401, "authentication failed") from None

    def forward(person: _Caller, method: str, path: str, body: bytes) -> Response:
        def send(token: str) -> httpx.Response:
            headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
            if body:
                headers["Content-Type"] = "application/json"
            if person.session is None:
                # The exchanged token of a command line client equals a page's, so the
                # console names the interface for the journal.
                headers[INTERFACE_HEADER] = "cli"
            return control.request(method, path, content=body or None, headers=headers)

        token = control_token(person)
        response = send(token)
        if _not_recent(response) and person.session is not None:
            # A password entry elsewhere in the identity provider session, such as a
            # fresh sign-in in another tab, renews the session's sign-in time on the next
            # refresh, so the console asks again once before it asks for the password,
            # and only when the new token carries a later sign-in time.
            sessions.refresh(person.session, force=True)
            renewed = control_token(person)
            if _auth_time(renewed) > _auth_time(token):
                response = send(renewed)
        _LOGGER.info(
            "a %s request %s %s answered %d",
            person.interface,
            method,
            path.partition("?")[0],
            response.status_code,
        )
        if response.status_code == 401:
            # The control service refused the exchanged token itself, which is not used again.
            if person.session is not None:
                with person.session.lock:
                    person.session.control = None
            raise _RefusedError(502, "the control service refused the console's token")
        try:
            answer = response.json()
        except ValueError:
            raise _RefusedError(502, "the control service answered without JSON") from None
        if _not_recent(response) and isinstance(answer, dict):
            answer["sign_in_url"] = fresh_sign_in_url
        return JSONResponse(answer, status_code=response.status_code)

    def api(
        method: str, path: Callable[[Request], str]
    ) -> Callable[[Request], Awaitable[Response]]:
        async def endpoint(request: Request) -> Response:
            body = b""
            if method == "POST":
                async for chunk in request.stream():
                    body += chunk
                    if len(body) > _REQUEST_BYTES:
                        return json_response({"error": "request too large"}, 413)

            def handle() -> Response:
                person = caller(request, changing=method == "POST")
                return forward(person, method, path(request), body)

            return await run_in_threadpool(handled(handle))

        return endpoint

    def requests_path(request: Request) -> str:
        own = request.query_params.getlist("own")
        if not own:
            return "/v1/requests"
        if own == ["true"]:
            return "/v1/requests?own=true"
        if own == ["false"]:
            return "/v1/requests?own=false"
        raise _RefusedError(422, "own must be true or false")

    def handled(handle: Callable[[], Response]) -> Callable[[], Response]:
        def wrapper() -> Response:
            try:
                return handle()
            except _RefusedError as refused:
                return json_response(refused.body, refused.status)
            except SignedOutError:
                return json_response({"error": "not signed in", "sign_in_url": SIGN_IN_PATH}, 401)
            except ProviderUnavailableError:
                return json_response({"error": "the identity provider is unavailable"}, 503)
            except httpx.HTTPError as error:
                _LOGGER.warning("the control service is unreachable: %s", type(error).__name__)
                return json_response({"error": "the control service is unavailable"}, 502)

        return wrapper

    async def sign_out(request: Request) -> Response:
        # The body is the empty JSON object; it is read and bounded like any other.
        body = b""
        async for chunk in request.stream():
            body += chunk
            if len(body) > _REQUEST_BYTES:
                return json_response({"error": "request too large"}, 413)

        def handle() -> Response:
            if request.headers.getlist("authorization"):
                raise _RefusedError(400, "a command line client signs out at the provider")
            check_change(request)
            value = request.cookies.get(SESSION_COOKIE, "")
            session = sessions.find(value)
            if session is not None:
                check_csrf(request, session)
            outcome = sessions.sign_out(value)
            if outcome is SignOut.ENDED:
                response = json_response({"signed_out": True})
            elif outcome is SignOut.UNAVAILABLE:
                response = json_response(
                    {
                        "signed_out": False,
                        "error": "the identity provider session could not be ended",
                        "end_session_url": end_session_url,
                    },
                    503,
                )
            else:
                # Only the browser's own end-session request can end the provider
                # session now; Keycloak asks the person to confirm it.
                response = json_response({"signed_out": False, "end_session_url": end_session_url})
            response.headers.append("set-cookie", cleared(SESSION_COOKIE))
            return response

        return await run_in_threadpool(handled(handle))

    def not_found(_: Request) -> Response:
        return json_response({"error": "not found"}, 404)

    application = Starlette(
        routes=[
            Route("/", document),
            Route("/healthz", health),
            Route("/heartwood-favicon.svg", favicon),
            Mount("/assets", StaticFiles(directory=static_directory / "assets", check_dir=False)),
            Route(SIGN_IN_PATH, sign_in),
            Route(CALLBACK_PATH, callback),
            Route("/api/deployment", deployment),
            Route("/api/session", session_state),
            Route("/api/sign-out", sign_out, methods=["POST"]),
            Route("/api/projects", api("GET", lambda _: "/v1/projects")),
            Route(
                "/api/invitations/redemption",
                api("POST", lambda _: "/v1/invitations/redemption"),
                methods=["POST"],
            ),
            Route("/api/requests", api("GET", requests_path)),
            Route("/api/requests", api("POST", lambda _: "/v1/requests"), methods=["POST"]),
            Route(
                "/api/requests/proposals",
                api("POST", lambda _: "/v1/requests/proposals"),
                methods=["POST"],
            ),
            Route(
                "/api/requests/withdrawals",
                api("POST", lambda _: "/v1/requests/withdrawals"),
                methods=["POST"],
            ),
            Route(
                "/api/requests/{request:int}/decision",
                api(
                    "POST",
                    lambda request: f"/v1/requests/{request.path_params['request']}/decision",
                ),
                methods=["POST"],
            ),
            Route("/api/operations", api("POST", lambda _: "/v1/operations"), methods=["POST"]),
            Route(
                "/api/operations/proposals",
                api("POST", lambda _: "/v1/operations/proposals"),
                methods=["POST"],
            ),
            Route("/api/administration", api("GET", lambda _: "/v1/administration")),
            Route("/{path:path}", not_found),
        ],
    )
    return _security_headers(application)


def _auth_time(token: str) -> int:
    """Return the sign-in time of a token from the token endpoint, or 0 without one."""
    try:
        value = jwt.decode(token, options={"verify_signature": False}).get("auth_time")
    except jwt.PyJWTError:
        return 0
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def _not_recent(response: httpx.Response) -> bool:
    if response.status_code != 403:
        return False
    try:
        answer = response.json()
    except ValueError:
        return False
    return isinstance(answer, dict) and answer.get("code") == SIGN_IN_NOT_RECENT
