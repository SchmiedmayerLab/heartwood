# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""Console sign-ins: the authorization code flow and the sessions it creates.

A sign-in in progress lives only in the browser that started it: its state, nonce and
code verifier travel in a cookie sealed with this process's key, so requests without
identity cannot fill a table. A session lives only in this process's memory, under the
digest of a random cookie value, with the person's access and refresh tokens, a CSRF
token and the last control service token. A restart therefore signs everyone out. The
identity token is checked at the callback and not kept: sign-out uses the refresh token.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import secrets
import time
import unicodedata
from collections import OrderedDict
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from enum import Enum
from threading import Lock

from cryptography.fernet import Fernet, InvalidToken

from heartwood_platform.console.oidc import (
    Grant,
    Keycloak,
    ProviderRefusedError,
    ProviderUnavailableError,
)

SESSION_COOKIE = "__Host-heartwood-console"
SIGN_IN_COOKIE = "__Host-heartwood-console-sign-in"
CALLBACK_PATH = "/oauth/callback"
SIGN_IN_LIFETIME_SECONDS = 600
# Tokens are renewed this long before they expire, so a request never sends one that
# expires on the way.
_MARGIN_SECONDS = 30.0
_MAXIMUM_USED_STATES = 1024
# A person's sessions beyond this end, oldest first, so one person cannot end everyone's.
MAXIMUM_SESSIONS_PER_SUBJECT = 5
_MAXIMUM_NAME_LENGTH = 128

_LOGGER = logging.getLogger(__name__)


class SignedOutError(Exception):
    """The session is unknown, has expired, or the identity provider ended it."""


class SignOut(Enum):
    """How a sign-out ended."""

    # Keycloak ended the identity provider session.
    ENDED = "ended"
    # The console has no session for the cookie, so only the browser can end it.
    NO_RECORD = "no-record"
    # Keycloak refused the session's refresh token; the browser confirms the end.
    REFUSED = "refused"
    # Keycloak was unreachable; the identity provider session may still be live.
    UNAVAILABLE = "unavailable"


@dataclass(repr=False)
class Session:
    """One person's console session; its tokens never leave this process."""

    subject: str
    name: str | None
    csrf_token: str
    access_token: str
    access_expires_at: float
    refresh_token: str | None
    expires_at: float
    control: tuple[str, float] | None = None
    lock: Lock = field(default_factory=Lock)


@dataclass(frozen=True)
class BrokeredMaxAge:
    """The max_age of the console's sign-ins through an identity provider, in seconds.

    Keycloak forwards max_age to the provider and refuses an answer whose auth_time is
    absent or older. ``fresh`` bounds a fresh sign-in, so the person enters the password at
    the provider; ``regular`` is the realm's session maximum, which any sign-in meets, so
    that a provider answer without auth_time is refused.
    """

    fresh: int
    regular: int


class Sessions:
    """Signs people in through Keycloak and keeps their sessions, bounded in count."""

    def __init__(
        self,
        keycloak: Keycloak,
        *,
        origin: str,
        control_audience: str,
        maximum: int = 1000,
        brokered: BrokeredMaxAge | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """Keep at most ``maximum`` sessions of the console at ``origin``.

        A new session beyond the bound ends the least recently used one. ``brokered`` is
        set when Keycloak delegates sign-in to an identity provider, to which it forwards
        max_age and prompt.
        """
        self._keycloak = keycloak
        self._brokered = brokered
        self._redirect_uri = f"{origin}{CALLBACK_PATH}"
        self._control_audience = control_audience
        self._maximum = maximum
        self._clock = clock
        # The key lives as long as the process, so a restart ends every sign-in in progress.
        self._seal = Fernet(Fernet.generate_key())
        self._lock = Lock()
        self._used_states: OrderedDict[str, float] = OrderedDict()
        self._sessions: OrderedDict[str, Session] = OrderedDict()

    def begin(self, *, fresh: bool, replacing: str = "") -> tuple[str, str]:
        """Start a sign-in; return the authorization URL and the sealed transaction.

        A ``fresh`` sign-in asks Keycloak for the password even within a live session, and
        through Keycloak an identity provider that it delegates sign-in to.
        ``replacing`` is the cookie value of the browser's session, if any, which the new
        session replaces. It is taken here, because the start is a navigation from the
        console that carries the ``SameSite=Strict`` cookie; the callback, a navigation
        from Keycloak's site, may not carry it. Only its digest enters the transaction.
        """
        state = secrets.token_urlsafe(32)
        nonce = secrets.token_urlsafe(32)
        verifier = secrets.token_urlsafe(64)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
        sealed = self._seal.encrypt_at_time(
            json.dumps([state, nonce, verifier, _key(replacing) if replacing else ""]).encode(),
            int(self._clock()),
        )
        parameters = {
            "response_type": "code",
            "scope": "openid",
            "redirect_uri": self._redirect_uri,
            "state": state,
            "nonce": nonce,
            "code_challenge": challenge.rstrip(b"=").decode(),
            "code_challenge_method": "S256",
        }
        if self._brokered is None:
            if fresh:
                parameters["max_age"] = "0"
        elif fresh:
            # Keycloak forwards both to the provider and refuses the provider's answer when
            # its auth_time is absent or older than max_age.
            parameters["max_age"] = str(self._brokered.fresh)
            parameters["prompt"] = "login"
        else:
            # A max_age that any sign-in meets, so that the provider has to state auth_time.
            parameters["max_age"] = str(self._brokered.regular)
        return self._keycloak.authorization_url(parameters), sealed.decode()

    def complete(self, query: Mapping[str, str], transaction: str) -> tuple[str, Session]:
        """Finish the sign-in of the browser that holds ``transaction``.

        Returns the new session's cookie value and the session. Raises
        ``ProviderRefusedError`` for a sign-in that this browser did not start, a reused
        or expired state, a refused code or an identity token that does not verify.
        """
        nonce, verifier, replaced = self._started(query.get("state", ""), transaction)
        if "error" in query or query.get("iss", self._keycloak.issuer) != self._keycloak.issuer:
            raise ProviderRefusedError
        code = query.get("code")
        if not code:
            raise ProviderRefusedError
        grant = self._keycloak.grant(
            {
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": self._redirect_uri,
                "code_verifier": verifier,
            }
        )
        if grant.id_token is None:
            raise ProviderUnavailableError
        # Tokens of a sign-in that creates no session stay in this frame and are discarded.
        claims = self._keycloak.verify_identity_token(grant.id_token, nonce)
        now = self._clock()
        session = Session(
            subject=claims["sub"],
            name=_display_name(claims),
            csrf_token=secrets.token_urlsafe(32),
            access_token=grant.access_token,
            access_expires_at=now + grant.access_lifetime,
            refresh_token=grant.refresh_token,
            expires_at=now + _session_lifetime(grant),
        )
        value = secrets.token_urlsafe(32)
        with self._lock:
            try:
                # Two callbacks with one state cannot both create a session.
                self._use(query.get("state", ""), now)
            except ProviderRefusedError:
                refused = True
            else:
                refused = False
                self._purge(now)
                # The browser's earlier session ends with the new sign-in.
                self._sessions.pop(replaced, None)
                own = [
                    key for key, item in self._sessions.items() if item.subject == session.subject
                ]
                for key in own[: max(0, len(own) - MAXIMUM_SESSIONS_PER_SUBJECT + 1)]:
                    del self._sessions[key]
                while len(self._sessions) >= self._maximum:
                    self._sessions.popitem(last=False)
                self._sessions[_key(value)] = session
        if refused:
            raise ProviderRefusedError
        _LOGGER.info("a console sign-in completed")
        return value, session

    def find(self, value: str) -> Session | None:
        """Return the live session of a cookie value, and count it as used."""
        if not value:
            return None
        key = _key(value)
        with self._lock:
            self._purge(self._clock())
            session = self._sessions.get(key)
            if session is not None:
                self._sessions.move_to_end(key)
            return session

    def drop(self, value: str) -> None:
        """End the session of a cookie value in this process only."""
        with self._lock:
            self._sessions.pop(_key(value), None)

    def refresh(self, session: Session, *, force: bool = False) -> None:
        """Refresh a session's tokens when its access token expires soon, or with ``force``.

        A forced refresh also drops the control service token, so the next exchange
        carries the identity provider session's current sign-in time. Raises
        ``SignedOutError`` when Keycloak refuses, which ends the session.
        """
        with session.lock:
            if not force and session.access_expires_at - self._clock() > _MARGIN_SECONDS:
                return
            self._refresh_locked(session)
            if force:
                session.control = None

    def control_token(self, session: Session) -> str:
        """Return a token for the control service, exchanged for the session's token."""
        with session.lock:
            now = self._clock()
            if session.control is not None and session.control[1] - now > _MARGIN_SECONDS:
                return session.control[0]
            if session.access_expires_at - now <= _MARGIN_SECONDS:
                self._refresh_locked(session)
            try:
                grant = self.exchange(session.access_token, session.subject)
            except ProviderRefusedError:
                self._end(session)
                raise SignedOutError from None
            session.control = (grant.access_token, self._clock() + grant.access_lifetime)
            return grant.access_token

    def exchange(self, subject_token: str, subject: str) -> Grant:
        """Exchange a person's access token for a control service token."""
        return self._keycloak.exchange(
            subject_token,
            audience=self._control_audience,
            scope="svc-control",
            subject=subject,
        )

    def sign_out(self, value: str) -> SignOut:
        """End a session here and its identity provider session at Keycloak.

        The session ends in this process first, whatever Keycloak answers.
        """
        with self._lock:
            session = self._sessions.pop(_key(value), None) if value else None
        if session is None:
            return SignOut.NO_RECORD
        with session.lock:
            refresh_token = session.refresh_token
        if refresh_token is None:
            return SignOut.REFUSED
        try:
            self._keycloak.logout(refresh_token)
        except ProviderRefusedError:
            return SignOut.REFUSED
        except ProviderUnavailableError:
            return SignOut.UNAVAILABLE
        _LOGGER.info("a console sign-out ended the identity provider session")
        return SignOut.ENDED

    def _refresh_locked(self, session: Session) -> None:
        if session.refresh_token is None:
            self._end(session)
            raise SignedOutError
        try:
            grant = self._keycloak.grant(
                {"grant_type": "refresh_token", "refresh_token": session.refresh_token}
            )
        except ProviderRefusedError:
            self._end(session)
            raise SignedOutError from None
        now = self._clock()
        session.access_token = grant.access_token
        session.access_expires_at = now + grant.access_lifetime
        session.refresh_token = grant.refresh_token or session.refresh_token
        session.expires_at = now + _session_lifetime(grant)

    def _end(self, session: Session) -> None:
        with self._lock:
            for key in [key for key, item in self._sessions.items() if item is session]:
                del self._sessions[key]
        _LOGGER.info("Keycloak ended a console session")

    def _started(self, state: str, transaction: str) -> tuple[str, str, str]:
        """Return the nonce, verifier and replaced session key of this browser's sign-in.

        A state that completed a sign-in is refused; ``_use`` records it.
        """
        now = self._clock()
        try:
            started, nonce, verifier, replaced = json.loads(
                self._seal.decrypt_at_time(transaction.encode(), SIGN_IN_LIFETIME_SECONDS, int(now))
            )
            matches = secrets.compare_digest(str(started).encode(), state.encode())
        except (InvalidToken, ValueError, TypeError, UnicodeError):
            raise ProviderRefusedError from None
        with self._lock:
            for used in [key for key, expiry in self._used_states.items() if expiry <= now]:
                del self._used_states[used]
            if not matches or started in self._used_states:
                raise ProviderRefusedError
        return str(nonce), str(verifier), str(replaced)

    def _use(self, state: str, now: float) -> None:
        """Accept a state once, after its code gave tokens; the caller holds the lock.

        Only completed sign-ins are recorded, so callbacks with unusable codes cannot
        fill the record. Beyond its bound the oldest state is dropped; its code was
        redeemed already, and Keycloak redeems a code once.
        """
        if state in self._used_states:
            raise ProviderRefusedError
        while len(self._used_states) >= _MAXIMUM_USED_STATES:
            self._used_states.popitem(last=False)
        self._used_states[state] = now + SIGN_IN_LIFETIME_SECONDS

    def _purge(self, now: float) -> None:
        for key in [key for key, item in self._sessions.items() if item.expires_at <= now]:
            del self._sessions[key]


def _key(value: str) -> str:
    """Return the key of a cookie value; the value itself is not kept."""
    return hashlib.sha256(value.encode("utf-8", "surrogatepass")).hexdigest()


def _session_lifetime(grant: Grant) -> float:
    """A session ends with its refresh token, or with its access token without one."""
    if grant.refresh_token is None or grant.refresh_lifetime is None:
        return grant.access_lifetime
    return grant.refresh_lifetime


def _display_name(claims: Mapping[str, object]) -> str | None:
    """Return the ``name`` claim, else ``preferred_username``, as a short display value."""
    for claim in ("name", "preferred_username"):
        value = claims.get(claim)
        if isinstance(value, str):
            shown = "".join(
                character
                for character in value
                if unicodedata.category(character) not in {"Cc", "Cf", "Cs"}
            ).strip()
            if shown:
                return shown[:_MAXIMUM_NAME_LENGTH]
    return None
