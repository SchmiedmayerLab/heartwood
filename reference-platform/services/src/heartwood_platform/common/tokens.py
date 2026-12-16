# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""Authentication of the callers of a platform service.

Researchers present a Keycloak access token that a project client obtained by token
exchange for this service, and the control service also accepts one that the console
client obtained. Platform components present a projected service account token whose
audience is this service.
"""

from __future__ import annotations

import logging
import re
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Literal

import jwt

_LOGGER = logging.getLogger(__name__)
_PROJECT_CLIENT = re.compile(r"hw-proj-([a-z0-9]([a-z0-9-]{0,30}[a-z0-9])?)")
_REQUIRED_CLAIMS = ["exp", "iat", "iss", "aud", "sub", "azp"]
# Lifetime of a fetched key set, including when a token names a key it contains.
_KEY_REFRESH_SECONDS = 30.0
# The diagnostic code with which the control service refuses a change whose sign-in is
# older than its bound, and which the console turns into a fresh sign-in.
SIGN_IN_NOT_RECENT = "sign-in-not-recent"
# The header with which the console tells the control service that a call came from the
# command line client; the exchanged token is the same for both of the console's callers.
INTERFACE_HEADER = "x-heartwood-interface"


class AuthenticationError(Exception):
    """The caller did not prove an identity that this service accepts."""


@dataclass(frozen=True)
class Researcher:
    """A researcher acting in one project."""

    subject: str
    project: str


@dataclass(frozen=True)
class ConsoleUser:
    """A person signed in to the platform console, who names the project in each request.

    ``email`` is the token's email claim, and ``email_verified`` whether the identity
    provider verified it; an invitation bound to an email address checks both. With an
    institution's identity provider, ``email`` is the address that the provider released
    at the sign-in, which counts as verified.
    ``auth_time`` is when the person last entered their password in the identity
    provider session, in seconds since the epoch; refreshes and exchanges never move it.
    ``interface`` is the interface through which the person reached the console, its page
    or the command line client, as the console reports it. ``administrator_role`` is
    whether the token names the realm role that grants the administrator role, which the
    identity provider's claims give at each sign-in, and ``issued_at`` the token's
    issue time in seconds since the epoch.
    """

    subject: str
    email: str | None = None
    email_verified: bool = False
    auth_time: int | None = None
    interface: Literal["console", "cli"] = "console"
    administrator_role: bool = False
    issued_at: int = field(default=0, compare=False)


@dataclass(frozen=True)
class BrokeredSignIn:
    """The claims of a realm whose people sign in at an institution's identity provider.

    ``administrator_role`` is the realm role that the provider's claims grant at each
    sign-in, which a console token lists in ``realm_access.roles``. ``email_claim`` is the
    claim of a console token with the email address that the provider released at the
    sign-in; the token's ``email`` and ``email_verified`` claims are not used, because
    Keycloak keeps an address that the provider no longer releases, and the provider's
    ``email_verified`` does not reach them reliably.
    """

    administrator_role: str
    email_claim: str


class ResearcherTokens:
    """Verifies exchanged Keycloak access tokens.

    The project comes from the authorized party: every exchanged token names the
    project client that requested it, and no other client can obtain such a token. A
    token of the console client names no project.
    """

    def __init__(
        self,
        issuer: str,
        audience: str,
        fetch_keys: Callable[[], dict[str, Any]],
        clock: Callable[[], float] = time.monotonic,
        *,
        console_client: str | None = None,
        brokered: BrokeredSignIn | None = None,
    ) -> None:
        """Verify tokens of one issuer for one audience with the issuer's key set.

        ``console_client`` is the client identifier of the platform console, whose tokens
        ``verify_caller`` accepts; without it, only project tokens are accepted.
        ``brokered`` names the claims of a realm that delegates sign-in to an identity
        provider; without it, a console token's email comes from ``email`` and
        ``email_verified``, and no realm role grants the administrator role.
        """
        self._issuer = issuer
        self._audience = audience
        self._fetch_keys = fetch_keys
        self._clock = clock
        self._console_client = console_client
        self._brokered = brokered
        self._keys: dict[str, jwt.PyJWK] = {}
        self._fetched_at: float | None = None
        self._lock = threading.Lock()

    def signing_key(self, key_id: str) -> jwt.PyJWK:
        """Return the issuer's key with an identifier, from a key set at most 30 s old."""
        with self._lock:
            now = self._clock()
            stale = self._fetched_at is None or now - self._fetched_at >= _KEY_REFRESH_SECONDS
            if stale:
                # A failed fetch leaves the cache stale, so the next token fetches again.
                keys = jwt.PyJWKSet.from_dict(self._fetch_keys()).keys
                self._keys = {key.key_id: key for key in keys if key.key_id is not None}
                self._fetched_at = now
            try:
                return self._keys[key_id]
            except KeyError:
                raise AuthenticationError("unknown signing key") from None

    def verify(self, token: str) -> Researcher:
        """Return the researcher and project that a project token is bound to."""
        caller = self._caller(token)
        if not isinstance(caller, Researcher):
            raise AuthenticationError("token is not bound to a project")
        return caller

    def verify_caller(self, token: str) -> Researcher | ConsoleUser:
        """Return the researcher of a project token or the person of a console token."""
        return self._caller(token)

    def _caller(self, token: str) -> Researcher | ConsoleUser:
        try:
            header = jwt.get_unverified_header(token)
            key_id = header.get("kid")
            if not isinstance(key_id, str):
                raise AuthenticationError("token names no signing key")
            claims = jwt.decode(
                token,
                self.signing_key(key_id),
                algorithms=["RS256"],
                audience=self._audience,
                issuer=self._issuer,
                options={"require": _REQUIRED_CLAIMS},
            )
        except (jwt.InvalidTokenError, jwt.PyJWKError, ValueError) as error:
            raise AuthenticationError("invalid token") from error
        # One token carries one service audience.
        if claims["aud"] not in (self._audience, [self._audience]):
            raise AuthenticationError("token has another audience")
        if claims.get("typ") != "Bearer":
            raise AuthenticationError("token is not an access token")
        client = claims["azp"]
        subject = claims["sub"]
        if not isinstance(subject, str) or not subject or not isinstance(client, str):
            raise AuthenticationError("token is not bound to a project")
        if self._console_client is not None and client == self._console_client:
            return self._console_user(subject, claims)
        match = _PROJECT_CLIENT.fullmatch(client)
        if match is None:
            raise AuthenticationError("token is not bound to a project")
        return Researcher(subject=subject, project=match.group(1))

    def _console_user(self, subject: str, claims: dict[str, Any]) -> ConsoleUser:
        auth_time = claims.get("auth_time")
        # The decoding requires iat, a number; a token without a usable one counts as
        # issued at the epoch, older than any recorded token.
        issued = claims.get("iat")
        if isinstance(issued, bool):
            issued = None
        if self._brokered is None:
            email = claims.get("email")
            verified = claims.get("email_verified") is True
            administrator_role = False
        else:
            # The provider's address counts as verified; without one, nothing is verified.
            email = claims.get(self._brokered.email_claim)
            verified = isinstance(email, str) and bool(email)
            access = claims.get("realm_access")
            roles = access.get("roles") if isinstance(access, dict) else None
            administrator_role = (
                isinstance(roles, list) and self._brokered.administrator_role in roles
            )
        return ConsoleUser(
            subject=subject,
            email=email if isinstance(email, str) and email else None,
            email_verified=verified,
            auth_time=auth_time
            if isinstance(auth_time, int) and not isinstance(auth_time, bool)
            else None,
            administrator_role=administrator_role,
            issued_at=int(issued) if isinstance(issued, int | float) else 0,
        )


class ServiceTokens:
    """Verifies projected service account tokens with a TokenReview."""

    def __init__(
        self,
        review: Callable[[str, str], dict[str, Any]],
        audience: str,
        callers: frozenset[str],
    ) -> None:
        """Accept the listed service account user names for one audience."""
        self._review = review
        self._audience = audience
        self._callers = callers

    def verify(self, token: str) -> str:
        """Return the user name of an accepted calling service account."""
        status = self._review(token, self._audience)
        username = status.get("user", {}).get("username")
        if (
            status.get("authenticated") is not True
            or self._audience not in status.get("audiences", [])
            or username not in self._callers
        ):
            # The review's outcome, without the token, shows why a caller was refused.
            _LOGGER.warning(
                "service account token refused: authenticated=%s audiences=%s user=%s error=%s",
                status.get("authenticated"),
                status.get("audiences"),
                username,
                status.get("error"),
            )
            raise AuthenticationError("service account token is not accepted")
        assert isinstance(username, str)
        return username
