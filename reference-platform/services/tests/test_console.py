# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""The platform console: sign-in, sessions, CSRF, command line tokens, the API and sign-out.

A fake Keycloak issues signed tokens and keeps identity provider sessions with their
sign-in time, and a fake control service answers with the sign-in bound of the real one.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import secrets
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import jwt
import pytest
from fakes import ISSUER, SigningKey
from heartwood_platform.common.serving import access_without_query
from heartwood_platform.common.tokens import ResearcherTokens
from heartwood_platform.console.__main__ import Settings
from heartwood_platform.console.app import create_app
from heartwood_platform.console.oidc import Keycloak
from heartwood_platform.console.sessions import (
    SESSION_COOKIE,
    SIGN_IN_COOKIE,
    Sessions,
)
from httpx2 import Response
from starlette.testclient import TestClient

ORIGIN = "https://console.example.test"
_CLIENT = "heartwood-console"
_SECRET = "console-secret"
_ALICE = "subject-alice"
_BOUND_SECONDS = 900
_END_SESSION = (
    f"{ISSUER}/protocol/openid-connect/logout?client_id=heartwood-console"
    "&post_logout_redirect_uri=https%3A%2F%2Fconsole.example.test%2F"
)


@dataclass
class _ProviderSession:
    subject: str
    auth_time: int
    live: bool = True


@dataclass
class FakeKeycloak:
    """The realm's token and logout endpoints, with one SSO session per sign-in."""

    key: SigningKey = field(default_factory=SigningKey)
    sessions: dict[str, _ProviderSession] = field(default_factory=dict)
    codes: dict[str, tuple[str, str, str]] = field(default_factory=dict)
    refresh_tokens: dict[str, str] = field(default_factory=dict)
    grants: list[str] = field(default_factory=list)
    issued: list[str] = field(default_factory=list)
    unavailable: bool = False
    nonce_override: str | None = None

    def client(self) -> httpx.Client:
        return httpx.Client(
            base_url="https://keycloak.internal:8443", transport=httpx.MockTransport(self._handle)
        )

    def authorize(self, location: str, subject: str = _ALICE) -> dict[str, str]:
        """Sign a person in at the authorization URL; return the callback's query."""
        query = {name: values[0] for name, values in parse_qs(urlsplit(location).query).items()}
        assert query["client_id"] == _CLIENT
        assert query["redirect_uri"] == f"{ORIGIN}/oauth/callback"
        assert query["code_challenge_method"] == "S256"
        existing = next(
            (sid for sid, item in self.sessions.items() if item.subject == subject and item.live),
            None,
        )
        if existing is None or query.get("max_age") == "0":
            sid = existing or secrets.token_hex(8)
            self.sessions[sid] = _ProviderSession(subject, int(time.time()))
        else:
            sid = existing
        code = secrets.token_hex(8)
        self.codes[code] = (sid, query["nonce"], query["code_challenge"])
        return {"state": query["state"], "code": code, "iss": ISSUER}

    def _token(self, sid: str, **claims: Any) -> str:  # noqa: ANN401
        session = self.sessions[sid]
        token = self.key.token(sub=session.subject, sid=sid, auth_time=session.auth_time, **claims)
        self.issued.append(token)
        return token

    def _grant(self, sid: str, *, nonce: str | None = None) -> dict[str, Any]:
        refresh = secrets.token_hex(8)
        self.refresh_tokens[refresh] = sid
        self.issued.append(refresh)
        answer: dict[str, Any] = {
            "access_token": self._token(sid, aud="account", azp=_CLIENT),
            "token_type": "Bearer",
            "expires_in": 300,
            "refresh_token": refresh,
            "refresh_expires_in": 1800,
        }
        if nonce is not None:
            answer["id_token"] = self._token(sid, aud=_CLIENT, azp=_CLIENT, typ="ID", nonce=nonce)
        return answer

    def _handle(self, request: httpx.Request) -> httpx.Response:
        if self.unavailable:
            raise httpx.ConnectError("Keycloak is unreachable")
        if request.url.path.endswith("/certs"):
            return httpx.Response(200, json=self.key.key_set())
        expected = base64.b64encode(f"{_CLIENT}:{_SECRET}".encode()).decode()
        assert request.headers["authorization"] == f"Basic {expected}"
        form = {name: values[0] for name, values in parse_qs(request.content.decode()).items()}
        if request.url.path.endswith("/logout"):
            sid = self.refresh_tokens.get(form.get("refresh_token", ""))
            if sid is None or not self.sessions[sid].live:
                return httpx.Response(400, json={"error": "invalid_grant"})
            self.sessions[sid].live = False
            return httpx.Response(204)
        grant = form["grant_type"]
        self.grants.append(grant)
        if grant == "authorization_code":
            if form["code"] not in self.codes:
                return httpx.Response(400, json={"error": "invalid_grant"})
            sid, nonce, challenge = self.codes.pop(form["code"])
            digest = hashlib.sha256(form["code_verifier"].encode()).digest()
            assert base64.urlsafe_b64encode(digest).rstrip(b"=").decode() == challenge
            return httpx.Response(200, json=self._grant(sid, nonce=self.nonce_override or nonce))
        if grant == "refresh_token":
            sid = self.refresh_tokens.get(form["refresh_token"])
            if sid is None or not self.sessions[sid].live:
                return httpx.Response(400, json={"error": "invalid_grant"})
            return httpx.Response(200, json=self._grant(sid))
        assert grant == "urn:ietf:params:oauth:grant-type:token-exchange"
        assert form["audience"] == "heartwood-control"
        assert form["scope"] == "svc-control"
        subject = jwt.decode(form["subject_token"], options={"verify_signature": False})
        sid = subject.get("sid")
        if sid not in self.sessions or not self.sessions[sid].live:
            return httpx.Response(400, json={"error": "invalid_token"})
        token = self._token(sid, aud="heartwood-control", azp=_CLIENT)
        return httpx.Response(
            200, json={"access_token": token, "token_type": "Bearer", "expires_in": 300}
        )


@dataclass
class FakeControl:
    """Answers each forwarded call, refusing an old sign-in as the control service does."""

    calls: list[tuple[str, str, dict[str, Any], bytes]] = field(default_factory=list)
    # The interface that each call names.
    interfaces: list[list[str]] = field(default_factory=list)
    unreachable: bool = False
    # Answers to send instead, first.
    answers: list[httpx.Response] = field(default_factory=list)

    def client(self) -> httpx.Client:
        return httpx.Client(
            base_url="https://control.internal:8443", transport=httpx.MockTransport(self._handle)
        )

    def _handle(self, request: httpx.Request) -> httpx.Response:
        if self.unreachable:
            raise httpx.ConnectError("unreachable")
        token = request.headers["authorization"].removeprefix("Bearer ")
        claims = jwt.decode(token, options={"verify_signature": False})
        self.calls.append(
            (request.method, request.url.raw_path.decode("ascii"), claims, request.content)
        )
        self.interfaces.append(request.headers.get_list("x-heartwood-interface"))
        assert claims["aud"] == "heartwood-control"
        if self.answers:
            return self.answers.pop(0)
        if time.time() - claims["auth_time"] > _BOUND_SECONDS:
            return httpx.Response(
                403,
                json={
                    "error": "the change needs a sign-in within the last 900 seconds",
                    "code": "sign-in-not-recent",
                    "recent_sign_in_seconds": _BOUND_SECONDS,
                },
            )
        return httpx.Response(200, json={"sequence": 1, "outcome": "applied"})


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@dataclass
class Console:
    keycloak: FakeKeycloak
    control: FakeControl
    sessions: Sessions
    client: TestClient
    clock: Clock

    def sign_in(self, subject: str = _ALICE, *, fresh: bool = False) -> Response:
        started = self.client.get("/oauth/sign-in", params={"fresh": "1"} if fresh else None)
        assert started.status_code == 302
        query = self.keycloak.authorize(started.headers["location"], subject)
        return self.client.get("/oauth/callback", params=query)

    def csrf(self) -> str:
        answer = self.client.get("/api/session")
        assert answer.status_code == 200, answer.text
        token = answer.json()["csrf_token"]
        assert isinstance(token, str)
        return token

    def change(self, path: str, body: dict[str, Any], **headers: str) -> Response:
        sent = {"origin": ORIGIN, "content-type": "application/json", **headers}
        return self.client.post(path, content=json.dumps(body), headers=sent)


def _console(
    directory: Path,
    *,
    maximum: int = 1000,
    brokered_max_age: int | None = None,
    commit: str | None = None,
    preview: bool = False,
) -> Console:
    static = directory / "static"
    (static / "assets").mkdir(parents=True)
    (static / "console.html").write_text("<!doctype html><title>Heartwood</title>")
    (static / "assets" / "console.js").write_text("export {};")
    (static / "heartwood-favicon.svg").write_text("<svg/>")
    keycloak = FakeKeycloak()
    control = FakeControl()
    provider = keycloak.client()
    command_line = ResearcherTokens(
        ISSUER, _CLIENT, keycloak.key.key_set, console_client="heartwood-cli"
    )
    clock = Clock()
    sessions = Sessions(
        Keycloak(
            provider,
            issuer=ISSUER,
            url="https://keycloak.internal:8443",
            realm="heartwood",
            client_id=_CLIENT,
            client_secret=_SECRET,
            signing_key=command_line.signing_key,
        ),
        origin=ORIGIN,
        control_audience="heartwood-control",
        maximum=maximum,
        brokered_max_age=brokered_max_age,
        clock=clock,
    )
    application = create_app(
        sessions,
        command_line,
        control.client(),
        origin=ORIGIN,
        end_session_url=_END_SESSION,
        static_directory=static,
        commit=commit,
        preview=preview,
        identity_provider=brokered_max_age is not None,
    )
    return Console(
        keycloak,
        control,
        sessions,
        TestClient(application, base_url=ORIGIN, follow_redirects=False),
        clock,
    )


@pytest.fixture
def console(tmp_path: Path) -> Iterator[Console]:
    built = _console(tmp_path)
    with built.client:
        yield built


def _set_cookies(response: Response) -> dict[str, str]:
    return {header.partition("=")[0]: header for header in response.headers.get_list("set-cookie")}


def _command_line_token(console: Console, **claims: Any) -> str:  # noqa: ANN401
    """A device grant token of the command line client with scope svc-console."""
    sid = secrets.token_hex(8)
    console.keycloak.sessions[sid] = _ProviderSession(_ALICE, int(time.time()))
    defaults: dict[str, Any] = {"aud": _CLIENT, "azp": "heartwood-cli"}
    return console.keycloak._token(sid, **{**defaults, **claims})


# Sign-in and cookies


def test_the_sign_in_sets_a_short_lived_lax_transaction_cookie_for_the_console_host(
    console: Console,
) -> None:
    started = console.client.get("/oauth/sign-in")
    assert started.status_code == 302
    location = urlsplit(started.headers["location"])
    assert f"{location.scheme}://{location.netloc}{location.path}" == (
        f"{ISSUER}/protocol/openid-connect/auth"
    )
    query = parse_qs(location.query)
    assert query["scope"] == ["openid"]
    assert query["response_type"] == ["code"]
    assert "max_age" not in query
    assert "prompt" not in query
    assert {"state", "nonce", "code_challenge"} <= set(query)
    cookie = _set_cookies(started)[SIGN_IN_COOKIE]
    attributes = [item.strip() for item in cookie.split(";")[1:]]
    assert attributes == ["Path=/", "HttpOnly", "Secure", "SameSite=Lax", "Max-Age=600"]
    assert not any(item.lower().startswith("domain") for item in attributes)


def test_a_fresh_sign_in_asks_for_the_password_and_other_values_are_refused(
    console: Console,
) -> None:
    started = console.client.get("/oauth/sign-in", params={"fresh": "1"})
    query = parse_qs(urlsplit(started.headers["location"]).query)
    assert query["max_age"] == ["0"]
    assert "prompt" not in query
    assert console.client.get("/oauth/sign-in", params={"fresh": "yes"}).status_code == 400


def test_a_fresh_sign_in_through_a_provider_asks_it_for_the_password(tmp_path: Path) -> None:
    # Keycloak forwards max_age and prompt to the provider and refuses an answer whose
    # auth_time is older than max_age; max_age=0 would refuse every answer that takes a
    # second.
    console = _console(tmp_path, brokered_max_age=900)
    started = console.client.get("/oauth/sign-in", params={"fresh": "1"})
    query = parse_qs(urlsplit(started.headers["location"]).query)
    assert (query["max_age"], query["prompt"]) == (["900"], ["login"])
    started = console.client.get("/oauth/sign-in")
    query = parse_qs(urlsplit(started.headers["location"]).query)
    assert "max_age" not in query
    assert "prompt" not in query


def test_the_callback_sets_a_strict_session_cookie_without_lifetime(console: Console) -> None:
    answer = console.sign_in()
    assert answer.status_code == 302
    assert answer.headers["location"] == "/"
    cookies = _set_cookies(answer)
    session = cookies[SESSION_COOKIE]
    assert [item.strip() for item in session.split(";")[1:]] == [
        "Path=/",
        "HttpOnly",
        "Secure",
        "SameSite=Strict",
    ]
    # The transaction cookie has served its purpose.
    assert "Max-Age=0" in cookies[SIGN_IN_COOKIE]


def test_documents_load_without_the_cookie_and_the_page_asks_for_the_session(
    console: Console,
) -> None:
    document = console.client.get("/")
    assert document.status_code == 200
    assert document.text.startswith("<!doctype html>")
    assert console.client.get("/assets/console.js").status_code == 200
    refused = console.client.get("/api/session")
    assert refused.status_code == 401
    assert refused.json()["sign_in_url"] == "/oauth/sign-in"
    console.sign_in()
    session = console.client.get("/api/session")
    assert session.status_code == 200
    assert set(session.json()) == {"name", "csrf_token"}


def test_the_deployment_is_reported_without_a_sign_in(tmp_path: Path) -> None:
    commit = "0123456789abcdef0123456789abcdef01234567"
    with _console(tmp_path / "preview", commit=commit, preview=True).client as client:
        answer = client.get("/api/deployment")
        assert answer.status_code == 200
        assert answer.json() == {"commit": commit, "preview": True, "identity_provider": False}
        assert answer.headers["cache-control"] == "no-store"
        assert client.post("/api/deployment").status_code == 405
    with _console(tmp_path / "unknown").client as client:
        assert client.get("/api/deployment").json() == {
            "commit": None,
            "preview": False,
            "identity_provider": False,
        }
    # The page words a recent sign-in for an institution's provider without a password.
    with _console(tmp_path / "brokered", brokered_max_age=300).client as client:
        assert client.get("/api/deployment").json()["identity_provider"] is True


def test_a_second_callback_replaces_the_browsers_session(console: Console) -> None:
    console.sign_in()
    first = console.client.cookies[SESSION_COOKIE]
    console.sign_in()
    second = console.client.cookies[SESSION_COOKIE]
    assert second != first
    stale = TestClient(
        console.client.app, base_url=ORIGIN, cookies={SESSION_COOKIE: first}, follow_redirects=False
    )
    assert stale.get("/api/session").status_code == 401
    assert console.client.get("/api/session").status_code == 200


def test_a_sign_in_started_with_a_session_replaces_it_without_the_cookie_at_the_callback(
    console: Console,
) -> None:
    console.sign_in()
    first = console.client.cookies[SESSION_COOKIE]
    started = console.client.get("/oauth/sign-in", params={"fresh": "1"})
    query = console.keycloak.authorize(started.headers["location"])
    # Keycloak's redirect from another site carries no SameSite=Strict cookie.
    callback = TestClient(
        console.client.app,
        base_url=ORIGIN,
        cookies={SIGN_IN_COOKIE: console.client.cookies[SIGN_IN_COOKIE]},
        follow_redirects=False,
    )
    assert callback.get("/oauth/callback", params=query).headers["location"] == "/"
    stale = TestClient(
        console.client.app,
        base_url=ORIGIN,
        cookies={SESSION_COOKIE: first},
        follow_redirects=False,
    )
    assert stale.get("/api/session").status_code == 401


def test_callbacks_with_unusable_codes_leave_no_used_state(console: Console) -> None:
    for _ in range(1100):
        started = console.client.get("/oauth/sign-in")
        state = parse_qs(urlsplit(started.headers["location"]).query)["state"][0]
        refused = console.client.get("/oauth/callback", params={"state": state, "code": "x"})
        assert refused.headers["location"] == "/?sign-in=failed"
    assert console.sessions._used_states == {}
    assert console.sign_in().headers["location"] == "/"


def test_an_identity_token_for_several_clients_names_the_console_as_authorized_party(
    console: Console,
) -> None:
    original = console.keycloak._grant

    def grant(sid: str, *, nonce: str | None = None) -> dict[str, Any]:
        answer = original(sid, nonce=nonce)
        if nonce is not None:
            answer["id_token"] = console.keycloak._token(
                sid, aud=[_CLIENT, "other"], azp=None, typ="ID", nonce=nonce
            )
        return answer

    console.keycloak._grant = grant  # type: ignore[method-assign]
    assert console.sign_in().headers["location"] == "/?sign-in=failed"


def test_an_unreachable_key_set_for_a_command_line_token_is_reported(console: Console) -> None:
    token = _command_line_token(console)
    console.keycloak.key.unavailable = True
    answer = console.client.post(
        "/api/operations", json={}, headers={"authorization": f"Bearer {token}"}
    )
    assert answer.status_code == 503
    assert answer.json() == {"error": "the identity provider is unavailable"}


@pytest.mark.parametrize("change", ["tampered", "missing", "other state", "error", "issuer"])
def test_a_callback_that_this_browser_did_not_start_creates_no_session(
    console: Console, change: str
) -> None:
    started = console.client.get("/oauth/sign-in")
    query = console.keycloak.authorize(started.headers["location"])
    if change == "tampered":
        sealed = console.client.cookies[SIGN_IN_COOKIE]
        console.client.cookies.set(
            SIGN_IN_COOKIE, sealed[:-4] + "AAAA", domain="console.example.test"
        )
    elif change == "missing":
        console.client.cookies.delete(SIGN_IN_COOKIE)
    elif change == "other state":
        query["state"] = "another"
    elif change == "error":
        query["error"] = "access_denied"
    else:
        query["iss"] = "https://other.example.test/realms/heartwood"
    answer = console.client.get("/oauth/callback", params=query)
    assert answer.status_code == 302
    assert answer.headers["location"] == "/?sign-in=failed"
    assert SESSION_COOKIE not in _set_cookies(answer)
    assert console.client.get("/api/session").status_code == 401


def test_a_state_is_accepted_once(console: Console) -> None:
    started = console.client.get("/oauth/sign-in")
    sealed = console.client.cookies[SIGN_IN_COOKIE]
    query = console.keycloak.authorize(started.headers["location"])
    assert console.client.get("/oauth/callback", params=query).headers["location"] == "/"
    console.client.cookies.set(SIGN_IN_COOKIE, sealed, domain="console.example.test")
    again = console.client.get("/oauth/callback", params=query)
    assert again.headers["location"] == "/?sign-in=failed"


def test_an_identity_token_with_another_nonce_creates_no_session(console: Console) -> None:
    console.keycloak.nonce_override = "another-nonce"
    assert console.sign_in().headers["location"] == "/?sign-in=failed"
    assert console.client.get("/api/session").status_code == 401
    # The redeemed code's tokens are discarded; nothing else is asked of Keycloak.
    assert console.keycloak.grants == ["authorization_code"]


def test_a_state_used_while_its_code_was_redeemed_creates_no_session(
    console: Console, monkeypatch: pytest.MonkeyPatch
) -> None:
    started = console.client.get("/oauth/sign-in")
    query = console.keycloak.authorize(started.headers["location"])
    grant = Keycloak.grant

    def concurrent(self: Keycloak, form: dict[str, str]) -> Any:  # noqa: ANN401
        answer = grant(self, form)
        # Another callback with the same state completed meanwhile.
        console.sessions._used_states[query["state"]] = console.clock.now + 600
        return answer

    monkeypatch.setattr(Keycloak, "grant", concurrent)
    assert console.client.get("/oauth/callback", params=query).headers["location"] == (
        "/?sign-in=failed"
    )
    assert console.client.get("/api/session").status_code == 401
    assert console.keycloak.grants == ["authorization_code"]


def test_one_person_keeps_at_most_five_sessions(tmp_path: Path) -> None:
    console = _console(tmp_path)
    cookies = []
    for subject in [_ALICE] * 6 + ["subject-bob"]:
        console.client.cookies.clear()
        console.sign_in(subject)
        cookies.append(console.client.cookies[SESSION_COOKIE])
    live = [
        TestClient(
            console.client.app,
            base_url=ORIGIN,
            cookies={SESSION_COOKIE: value},
            follow_redirects=False,
        )
        .get("/api/session")
        .status_code
        for value in cookies
    ]
    # Alice's oldest session ended; the other person's is untouched.
    assert live == [401, 200, 200, 200, 200, 200, 200]


def test_a_control_token_that_the_control_service_refuses_is_not_used_again(
    console: Console,
) -> None:
    console.sign_in()
    csrf = console.csrf()
    console.control.answers.append(httpx.Response(401, json={"error": "authentication failed"}))
    first = console.change("/api/operations", {}, **{"x-heartwood-csrf": csrf})
    assert first.status_code == 502
    exchanges = console.keycloak.grants.count("urn:ietf:params:oauth:grant-type:token-exchange")
    assert console.change("/api/operations", {}, **{"x-heartwood-csrf": csrf}).status_code == 200
    assert console.keycloak.grants.count("urn:ietf:params:oauth:grant-type:token-exchange") == (
        exchanges + 1
    )


def test_an_expired_transaction_creates_no_session(console: Console) -> None:
    started = console.client.get("/oauth/sign-in")
    query = console.keycloak.authorize(started.headers["location"])
    console.clock.now += 601
    assert console.client.get("/oauth/callback", params=query).headers["location"] == (
        "/?sign-in=failed"
    )


def test_an_unreachable_provider_at_the_callback_is_reported(console: Console) -> None:
    started = console.client.get("/oauth/sign-in")
    query = console.keycloak.authorize(started.headers["location"])
    console.keycloak.unavailable = True
    answer = console.client.get("/oauth/callback", params=query)
    assert answer.headers["location"] == "/?sign-in=unavailable"


# Sessions


def test_sessions_are_bounded_in_count(tmp_path: Path) -> None:
    console = _console(tmp_path, maximum=2)
    cookies = []
    for _ in range(3):
        console.client.cookies.clear()
        console.sign_in()
        cookies.append(console.client.cookies[SESSION_COOKIE])
    live = [
        TestClient(
            console.client.app,
            base_url=ORIGIN,
            cookies={SESSION_COOKIE: value},
            follow_redirects=False,
        )
        .get("/api/session")
        .status_code
        for value in cookies
    ]
    assert live == [401, 200, 200]


def test_a_session_ends_with_its_refresh_token_and_with_the_provider_session(
    console: Console,
) -> None:
    console.sign_in()
    # Use refreshes the tokens before the access token expires and keeps the session.
    console.clock.now += 290
    assert console.client.get("/api/session").status_code == 200
    assert console.keycloak.grants[-1] == "refresh_token"
    # Without use, the session ends with its refresh token.
    console.clock.now += 1801
    assert console.client.get("/api/session").status_code == 401
    console.sign_in()
    for item in console.keycloak.sessions.values():
        item.live = False
    console.clock.now += 290
    answer = console.client.get("/api/session")
    assert answer.status_code == 401
    assert "Max-Age=0" in _set_cookies(answer)[SESSION_COOKIE]


# CSRF and the console API


def test_a_change_with_the_session_is_exchanged_and_forwarded(console: Console) -> None:
    console.sign_in()
    body = {"kind": "session.launch", "project": "demo"}
    # The page names no interface; one that a browser sends is not forwarded.
    answer = console.change(
        "/api/operations",
        body,
        **{"x-heartwood-csrf": console.csrf(), "x-heartwood-interface": "cli"},
    )
    assert answer.status_code == 200, answer.text
    method, path, claims, sent = console.control.calls[-1]
    assert (method, path, json.loads(sent)) == ("POST", "/v1/operations", body)
    assert (claims["azp"], claims["sub"]) == (_CLIENT, _ALICE)
    assert console.control.interfaces[-1] == []
    # The exchanged token is reused while it is valid.
    console.change("/api/operations", body, **{"x-heartwood-csrf": console.csrf()})
    assert console.keycloak.grants.count("urn:ietf:params:oauth:grant-type:token-exchange") == 1


def test_decisions_and_the_waiting_requests_reach_their_control_routes(console: Console) -> None:
    console.sign_in()
    csrf = console.csrf()
    assert console.client.get("/api/requests").status_code == 200
    decided = console.change(
        "/api/requests/7/decision", {"decision": "deny"}, **{"x-heartwood-csrf": csrf}
    )
    assert decided.status_code == 200
    assert [(call[0], call[1]) for call in console.control.calls] == [
        ("GET", "/v1/requests"),
        ("POST", "/v1/requests/7/decision"),
    ]
    assert console.client.get("/api/requests/x/decision").status_code == 404


@pytest.mark.parametrize("value", ["true", "false"])
def test_the_own_waiting_queue_forwards_its_canonical_filter_without_logging_it(
    console: Console, caplog: pytest.LogCaptureFixture, value: str
) -> None:
    console.sign_in()
    console.control.answers.append(httpx.Response(200, json={"requests": []}))
    with caplog.at_level("INFO", logger="heartwood_platform.console.app"):
        response = console.client.get(f"/api/requests?own={value}&project=other")
    assert response.status_code == 200
    assert response.json() == {"requests": []}
    ((method, path, _, sent),) = console.control.calls
    assert (method, path, sent) == ("GET", f"/v1/requests?own={value}", b"")
    messages = [
        record.getMessage()
        for record in caplog.records
        if record.name == "heartwood_platform.console.app"
    ]
    assert messages == ["a console request GET /v1/requests answered 200"]


@pytest.mark.parametrize("query", ["own=TRUE", "own=", "own=true&own=false", "own=true%26other=1"])
def test_the_queue_refuses_invalid_or_ambiguous_filters_before_forwarding(
    console: Console, query: str
) -> None:
    console.sign_in()
    refused = console.client.get(f"/api/requests?{query}")
    assert refused.status_code == 422
    assert refused.json() == {"error": "own must be true or false"}
    assert console.control.calls == []


@pytest.mark.parametrize(
    ("suffix", "body"),
    [
        ("/proposals", {"change": {"kind": "member.remove", "project": "demo"}}),
        (
            "",
            {
                "operation_id": "submit",
                "change": {"kind": "member.remove", "project": "demo"},
                "proposal_sha256": "0" * 64,
            },
        ),
        ("/withdrawals", {"operation_id": "withdraw", "target_operation_id": "submit"}),
    ],
)
def test_request_posts_use_the_existing_csrf_and_forwarding_path(
    console: Console, suffix: str, body: dict[str, Any]
) -> None:
    console.sign_in()
    path = f"/api/requests{suffix}"
    assert console.change(path, body).status_code == 403
    assert console.control.calls == []
    response = console.change(path, body, **{"x-heartwood-csrf": console.csrf()})
    assert response.status_code == 200
    ((method, path, claims, sent),) = console.control.calls
    assert (method, path, json.loads(sent)) == ("POST", f"/v1/requests{suffix}", body)
    assert claims["sub"] == _ALICE


def test_redemption_uses_the_console_session_and_keeps_the_code_out_of_logs(
    console: Console, caplog: pytest.LogCaptureFixture
) -> None:
    console.sign_in()
    body = {"code": "synthetic-invitation-code"}
    path = "/api/invitations/redemption"
    assert console.change(path, body).status_code == 403
    assert console.control.calls == []

    receipt = {"project": "demo", "role": "researcher", "sequence": 9}
    console.control.answers.append(httpx.Response(200, json=receipt))
    with caplog.at_level(logging.INFO):
        response = console.change(path, body, **{"x-heartwood-csrf": console.csrf()})
    assert response.status_code == 200
    assert response.json() == receipt
    assert response.headers["cache-control"] == "no-store"
    ((method, path, claims, sent),) = console.control.calls
    assert (method, path, json.loads(sent)) == ("POST", "/v1/invitations/redemption", body)
    assert (claims["azp"], claims["sub"]) == (_CLIENT, _ALICE)
    assert body["code"] not in caplog.text


def test_a_decisions_reported_invitation_reaches_the_command_line_unchanged(
    console: Console,
) -> None:
    invitation = {
        "id": "inv-1",
        "code": "synthetic-code",
        "expires_at": "2026-12-14T10:00:00+00:00",
    }
    console.control.answers.append(
        httpx.Response(200, json={"request": 7, "state": "applied", "invitation": invitation})
    )
    token = _command_line_token(console)
    answer = console.client.post(
        "/api/requests/7/decision",
        json={"decision": "approve"},
        headers={"authorization": f"Bearer {token}"},
    )
    assert answer.status_code == 200, answer.text
    assert answer.json()["invitation"] == invitation


def test_the_projects_reach_their_control_route_without_the_csrf_token(console: Console) -> None:
    projection = {"schema_version": "heartwood.platform-projection.v1", "projects": []}
    console.control.answers.append(httpx.Response(200, json=projection))
    # Without a session the console asks for the sign-in and forwards nothing.
    assert console.client.get("/api/projects").status_code == 401
    assert console.control.calls == []
    console.sign_in()
    answer = console.client.get("/api/projects")
    assert answer.status_code == 200
    assert answer.json() == projection
    assert answer.headers["cache-control"] == "no-store"
    ((method, path, claims, sent),) = console.control.calls
    assert (method, path, sent) == ("GET", "/v1/projects", b"")
    assert claims["sub"] == _ALICE
    # A read changes nothing, so it is not a POST route.
    assert console.client.post("/api/projects", json={}).status_code == 405


def test_the_administration_and_proposals_reach_their_control_routes(console: Console) -> None:
    assert console.client.get("/api/administration").status_code == 401
    console.sign_in()
    assert console.client.get("/api/administration").status_code == 200
    body = {"kind": "allocation.set", "project": "demo", "category": "compute", "amount": "9"}
    # A proposal changes nothing, but it is a POST and needs the CSRF token.
    assert console.change("/api/operations/proposals", body).status_code == 403
    proposed = console.change(
        "/api/operations/proposals", body, **{"x-heartwood-csrf": console.csrf()}
    )
    assert proposed.status_code == 200
    assert [(call[0], call[1]) for call in console.control.calls] == [
        ("GET", "/v1/administration"),
        ("POST", "/v1/operations/proposals"),
    ]
    assert json.loads(console.control.calls[-1][3]) == body
    assert console.client.post("/api/administration", json={}).status_code == 405


@pytest.mark.parametrize(
    ("headers", "status"),
    [
        ({}, 403),
        ({"x-heartwood-csrf": "wrong"}, 403),
        ({"origin": "https://abc.sessions.example.test"}, 403),
        ({"origin": ""}, 403),
        ({"content-type": "text/plain"}, 415),
        ({"content-type": "application/x-www-form-urlencoded"}, 415),
        ({"authorization": "Bearer token"}, 400),
    ],
)
def test_a_change_without_every_csrf_protection_is_refused(
    console: Console, headers: dict[str, str], status: int
) -> None:
    console.sign_in()
    sent = {"x-heartwood-csrf": console.csrf()} if "x-heartwood-csrf" not in headers else {}
    if not headers:
        sent = {}
    answer = console.change("/api/operations", {"kind": "session.stop"}, **{**sent, **headers})
    assert answer.status_code == status, answer.text
    assert console.control.calls == []


def test_a_change_without_a_session_is_refused(console: Console) -> None:
    answer = console.change("/api/operations", {}, **{"x-heartwood-csrf": "any"})
    assert answer.status_code == 401
    assert console.control.calls == []


@pytest.mark.parametrize("audience", [_CLIENT, [_CLIENT]])
def test_a_command_line_token_for_the_console_alone_is_exchanged(
    console: Console, audience: object
) -> None:
    token = _command_line_token(console, aud=audience)
    answer = console.client.post(
        "/api/operations",
        json={"kind": "session.launch", "project": "demo"},
        headers={"authorization": f"Bearer {token}"},
    )
    assert answer.status_code == 200, answer.text
    assert console.control.calls[-1][2]["azp"] == _CLIENT
    # The control service journals the command line client's call with its interface.
    assert console.control.interfaces[-1] == ["cli"]


@pytest.mark.parametrize(
    "claims",
    [
        {"aud": [_CLIENT, "account"]},
        {"aud": [_CLIENT, "hw-proj-demo"]},
        {"aud": "hw-proj-demo"},
        {"azp": "hw-proj-demo"},
        {"azp": _CLIENT},
        {"typ": "ID"},
        {"exp": 1},
        {"iss": "https://other.example.test/realms/heartwood"},
    ],
)
def test_a_command_line_token_for_another_audience_or_client_is_refused(
    console: Console, claims: dict[str, Any]
) -> None:
    token = _command_line_token(console, **claims)
    answer = console.client.post(
        "/api/operations", json={}, headers={"authorization": f"Bearer {token}"}
    )
    assert answer.status_code == 401
    assert console.control.calls == []


def test_a_command_line_change_needs_a_json_body(console: Console) -> None:
    token = _command_line_token(console)
    answer = console.client.post(
        "/api/operations",
        content=b"{}",
        headers={"authorization": f"Bearer {token}", "content-type": "text/plain"},
    )
    assert answer.status_code == 415


# The recent sign-in bound


def _age_sign_ins(console: Console, seconds: int) -> None:
    for item in console.keycloak.sessions.values():
        item.auth_time -= seconds


def test_an_old_sign_in_is_refreshed_once_before_the_password_is_asked(
    console: Console,
) -> None:
    console.sign_in()
    csrf = console.csrf()
    _age_sign_ins(console, _BOUND_SECONDS + 1)
    body = {"kind": "allocation.set", "project": "demo"}
    # The cached control token still carries the old sign-in time.
    console.change("/api/operations", {"kind": "session.stop"}, **{"x-heartwood-csrf": csrf})
    refreshes = console.keycloak.grants.count("refresh_token")
    answer = console.change("/api/operations", body, **{"x-heartwood-csrf": csrf})
    assert answer.status_code == 403
    assert answer.json()["sign_in_url"] == f"{ORIGIN}/oauth/sign-in?fresh=1"
    assert answer.json()["code"] == "sign-in-not-recent"
    assert console.keycloak.grants.count("refresh_token") == refreshes + 1
    # A password entry elsewhere in the identity provider session renews the time, which
    # the refresh before the next prompt picks up.
    console.change("/api/operations", body, **{"x-heartwood-csrf": csrf})
    for item in console.keycloak.sessions.values():
        item.auth_time = int(time.time())
    calls = len(console.control.calls)
    answer = console.change("/api/operations", body, **{"x-heartwood-csrf": csrf})
    assert answer.status_code == 200, answer.text
    assert len(console.control.calls) == calls + 2


def test_a_fresh_sign_in_passes_the_bound(console: Console) -> None:
    console.sign_in()
    _age_sign_ins(console, _BOUND_SECONDS + 1)
    body = {"decision": "approve"}
    stale = console.change("/api/requests/3/decision", body, **{"x-heartwood-csrf": console.csrf()})
    assert stale.status_code == 403
    console.sign_in(fresh=True)
    answer = console.change(
        "/api/requests/3/decision", body, **{"x-heartwood-csrf": console.csrf()}
    )
    assert answer.status_code == 200, answer.text


def test_an_old_command_line_sign_in_gets_the_fresh_sign_in_url(console: Console) -> None:
    token = _command_line_token(console)
    _age_sign_ins(console, _BOUND_SECONDS + 1)
    answer = console.client.post(
        "/api/requests/3/decision",
        json={"decision": "approve"},
        headers={"authorization": f"Bearer {token}"},
    )
    assert answer.status_code == 403
    assert answer.json()["sign_in_url"] == f"{ORIGIN}/oauth/sign-in?fresh=1"
    assert "refresh_token" not in console.keycloak.grants


# Response headers


@pytest.mark.parametrize(
    "path", ["/", "/assets/console.js", "/api/session", "/oauth/sign-in", "/unknown"]
)
@pytest.mark.parametrize(
    ("header", "value"),
    [
        (
            "content-security-policy",
            "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'",
        ),
        ("x-frame-options", "DENY"),
        ("x-content-type-options", "nosniff"),
        ("referrer-policy", "no-referrer"),
        ("strict-transport-security", "max-age=31536000"),
    ],
)
def test_every_response_carries_the_security_headers(
    console: Console, path: str, header: str, value: str
) -> None:
    assert console.client.get(path).headers.get_list(header) == [value]


def test_api_and_sign_in_answers_are_not_stored(console: Console) -> None:
    for path in ("/api/session", "/oauth/sign-in", "/api/requests"):
        assert console.client.get(path).headers["cache-control"] == "no-store"
    assert console.sign_in().headers["cache-control"] == "no-store"
    assert console.client.get("/").headers["cache-control"] == "no-cache"


def test_tokens_never_reach_responses_or_logs(
    console: Console, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    answers: list[Response] = [console.sign_in(), console.client.get("/api/session")]
    csrf = console.csrf()
    answers.append(console.change("/api/operations", {"kind": "x"}, **{"x-heartwood-csrf": csrf}))
    answers.append(console.change("/api/sign-out", {}, **{"x-heartwood-csrf": csrf}))
    secrets_seen = [*console.keycloak.issued, _SECRET]
    for answer in answers:
        text = answer.text + json.dumps(dict(answer.headers))
        assert not any(value in text for value in secrets_seen)
    assert not any(value in caplog.text for value in secrets_seen)


# Sign-out


def test_a_sign_out_ends_the_identity_provider_session(console: Console) -> None:
    console.sign_in()
    answer = console.change("/api/sign-out", {}, **{"x-heartwood-csrf": console.csrf()})
    assert answer.status_code == 200
    assert answer.json() == {"signed_out": True}
    assert "Max-Age=0" in _set_cookies(answer)[SESSION_COOKIE]
    assert not any(item.live for item in console.keycloak.sessions.values())
    assert console.client.get("/api/session").status_code == 401


def test_a_sign_out_needs_the_csrf_protection_of_its_session(console: Console) -> None:
    console.sign_in()
    assert console.change("/api/sign-out", {}).status_code == 403
    other_origin = console.change("/api/sign-out", {}, origin="https://abc.sessions.example.test")
    assert other_origin.status_code == 403
    assert all(item.live for item in console.keycloak.sessions.values())


def test_a_sign_out_without_a_local_record_sends_the_browser_to_end_the_session(
    console: Console,
) -> None:
    console.client.cookies.set(SESSION_COOKIE, "unknown", domain="console.example.test")
    answer = console.change("/api/sign-out", {})
    assert answer.status_code == 200
    assert answer.json() == {"signed_out": False, "end_session_url": _END_SESSION}


def test_a_refused_refresh_token_at_sign_out_sends_the_browser_to_end_the_session(
    console: Console,
) -> None:
    console.sign_in()
    csrf = console.csrf()
    console.keycloak.refresh_tokens.clear()
    answer = console.change("/api/sign-out", {}, **{"x-heartwood-csrf": csrf})
    assert answer.json() == {"signed_out": False, "end_session_url": _END_SESSION}
    assert console.client.get("/api/session").status_code == 401


def test_an_unreachable_provider_at_sign_out_is_reported_and_ends_the_console_session(
    console: Console,
) -> None:
    console.sign_in()
    csrf = console.csrf()
    console.keycloak.unavailable = True
    answer = console.change("/api/sign-out", {}, **{"x-heartwood-csrf": csrf})
    assert answer.status_code == 503
    assert answer.json() == {
        "signed_out": False,
        "error": "the identity provider session could not be ended",
        "end_session_url": _END_SESSION,
    }
    assert "Max-Age=0" in _set_cookies(answer)[SESSION_COOKIE]
    console.keycloak.unavailable = False
    assert console.client.get("/api/session").status_code == 401
    assert all(item.live for item in console.keycloak.sessions.values())


# Outages


def test_an_unreachable_control_service_or_provider_is_reported(console: Console) -> None:
    console.sign_in()
    csrf = console.csrf()
    console.control.unreachable = True
    answer = console.change("/api/operations", {}, **{"x-heartwood-csrf": csrf})
    assert answer.status_code == 502
    console.control.unreachable = False
    # Once the cached tokens near their expiry, a change needs Keycloak.
    console.clock.now += 280
    console.keycloak.unavailable = True
    answer = console.change("/api/operations", {}, **{"x-heartwood-csrf": csrf})
    assert answer.status_code == 503


@pytest.mark.parametrize(
    "origin",
    [
        "http://console.example.test",
        "https://console.example.test/",
        "https://console.example.test/console",
        "https://user@console.example.test",
    ],
)
def test_the_console_origin_is_an_https_origin_without_a_path(origin: str) -> None:
    settings = {
        "origin": origin,
        "keycloak": {
            "url": "https://keycloak:8443",
            "issuer": ISSUER,
            "realm": "heartwood",
            "client_id": _CLIENT,
            "client_secret_file": "/secret",
            "command_line_client": "heartwood-cli",
        },
        "control": {"url": "https://heartwood-control:8443", "audience": "heartwood-control"},
        "ca_file": "/ca.crt",
        "tls": {"certificate_file": "/tls.crt", "key_file": "/tls.key"},
        "static_directory": "/static",
    }
    with pytest.raises(ValueError, match="https origin"):
        Settings.model_validate(settings)
    assert Settings.model_validate({**settings, "origin": ORIGIN}).origin == ORIGIN


def test_the_deployment_commit_of_the_settings_is_a_full_commit_or_empty(tmp_path: Path) -> None:
    text = (tmp_path / "unused").as_posix()
    settings = {
        "origin": ORIGIN,
        "keycloak": {
            "url": "https://keycloak:8443",
            "issuer": ISSUER,
            "realm": "heartwood",
            "client_id": _CLIENT,
            "client_secret_file": text,
            "command_line_client": "heartwood-cli",
        },
        "control": {"url": "https://heartwood-control:8443", "audience": "heartwood-control"},
        "ca_file": text,
        "tls": {"certificate_file": text, "key_file": text},
        "static_directory": text,
    }
    assert Settings.model_validate(settings).deployment.commit == ""
    with pytest.raises(ValueError, match="commit"):
        Settings.model_validate({**settings, "deployment": {"commit": "main"}})


def test_access_log_lines_leave_out_the_query() -> None:
    record = logging.LogRecord(
        "uvicorn.access",
        logging.INFO,
        __file__,
        1,
        '%s - "%s %s HTTP/%s" %d',
        ("10.0.0.1:5000", "GET", "/oauth/callback?state=s&code=c", "1.1", 302),
        None,
    )
    assert access_without_query(record)
    assert record.getMessage() == '10.0.0.1:5000 - "GET /oauth/callback HTTP/1.1" 302'
