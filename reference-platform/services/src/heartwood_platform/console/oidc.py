# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""The console's OpenID Connect client of the platform's Keycloak realm.

The console is the confidential client ``heartwood-console``. Browsers reach Keycloak at
the issuer, and the console reaches it at its in-cluster URL. Tokens and the client
secret stay in this process's memory; errors and log lines carry neither, and no
provider text.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote, urlencode

import httpx
import jwt

from heartwood_platform.common.tokens import AuthenticationError

_LOGGER = logging.getLogger(__name__)
_TOKEN_EXCHANGE_GRANT = "urn:ietf:params:oauth:grant-type:token-exchange"
_ACCESS_TOKEN_TYPE = "urn:ietf:params:oauth:token-type:access_token"
_CLOCK_SKEW_SECONDS = 30
_MAXIMUM_RESPONSE_BYTES = 1_048_576


class ProviderRefusedError(Exception):
    """Keycloak refused a grant, or a token it issued does not verify."""


class ProviderUnavailableError(Exception):
    """Keycloak could not be reached, or its answer cannot be used."""


@dataclass(frozen=True, repr=False)
class Grant:
    """The tokens of one token response, with their lifetimes in seconds."""

    access_token: str
    access_lifetime: float
    refresh_token: str | None = None
    refresh_lifetime: float | None = None
    id_token: str | None = None


class Keycloak:
    """Signs people in at one realm and exchanges their tokens for platform services."""

    def __init__(
        self,
        http: httpx.Client,
        *,
        issuer: str,
        url: str,
        realm: str,
        client_id: str,
        client_secret: str,
        signing_key: Callable[[str], jwt.PyJWK],
    ) -> None:
        """Use the realm at ``url`` as the client ``client_id``.

        ``signing_key`` returns the realm's key with an identifier, from the key set cache
        that also verifies command line tokens.
        """
        self._http = http
        self.issuer = issuer
        self._endpoints = f"{url}/realms/{quote(realm, safe='')}/protocol/openid-connect"
        self.client_id = client_id
        self._client_secret = client_secret
        self._signing_key = signing_key

    def authorization_url(self, parameters: Mapping[str, str]) -> str:
        """Return the browser's authorization request with these query parameters."""
        query = urlencode({"client_id": self.client_id, **parameters})
        return f"{self.issuer}/protocol/openid-connect/auth?{query}"

    def end_session_url(self, post_logout_redirect_uri: str) -> str:
        """Return the browser's end-session request, at which Keycloak asks to confirm."""
        query = urlencode(
            {"client_id": self.client_id, "post_logout_redirect_uri": post_logout_redirect_uri}
        )
        return f"{self.issuer}/protocol/openid-connect/logout?{query}"

    def grant(self, form: Mapping[str, str]) -> Grant:
        """Request tokens with a grant, such as an authorization code or a refresh token."""
        payload = self._token_request(form)
        access_token = payload.get("access_token")
        lifetime = _seconds(payload.get("expires_in"))
        if (
            not isinstance(access_token, str)
            or not access_token
            or lifetime is None
            or str(payload.get("token_type")).lower() != "bearer"
        ):
            raise ProviderUnavailableError
        refresh_token = payload.get("refresh_token")
        id_token = payload.get("id_token")
        return Grant(
            access_token,
            lifetime,
            refresh_token if isinstance(refresh_token, str) and refresh_token else None,
            _seconds(payload.get("refresh_expires_in")),
            id_token if isinstance(id_token, str) and id_token else None,
        )

    def exchange(self, subject_token: str, *, audience: str, scope: str, subject: str) -> Grant:
        """Exchange a person's access token for a token of one platform service.

        The answer comes straight from the token endpoint, so its claims are read without
        a signature check; the service verifies the signature. A token that names another
        audience, another client or another person is not used.
        """
        payload = self._token_request(
            {
                "grant_type": _TOKEN_EXCHANGE_GRANT,
                "subject_token": subject_token,
                "subject_token_type": _ACCESS_TOKEN_TYPE,
                "requested_token_type": _ACCESS_TOKEN_TYPE,
                "audience": audience,
                "scope": scope,
            }
        )
        token = payload.get("access_token")
        lifetime = _seconds(payload.get("expires_in"))
        if not isinstance(token, str) or lifetime is None:
            raise ProviderUnavailableError
        try:
            claims = jwt.decode(token, options={"verify_signature": False})
        except jwt.PyJWTError:
            raise ProviderUnavailableError from None
        if (
            claims.get("aud") not in (audience, [audience])
            or claims.get("azp") != self.client_id
            or claims.get("iss") != self.issuer
            or claims.get("sub") != subject
        ):
            raise ProviderUnavailableError
        return Grant(token, lifetime)

    def logout(self, refresh_token: str) -> None:
        """End the identity provider session of a refresh token, with every client in it."""
        response = self._post("logout", {"refresh_token": refresh_token})
        if response.status_code in {200, 204}:
            return
        self._refusal(response)
        raise ProviderUnavailableError

    def revoke(self, token: str) -> None:
        """Revoke one refresh or access token of this client (RFC 7009)."""
        response = self._post("revoke", {"token": token})
        if response.status_code == 200:
            return
        self._refusal(response)
        raise ProviderUnavailableError

    def verify_identity_token(self, token: str, nonce: str) -> dict[str, Any]:
        """Return the claims of an identity token for this client and this sign-in."""
        try:
            header = jwt.get_unverified_header(token)
            key_id = header.get("kid")
            if header.get("alg") != "RS256" or not isinstance(key_id, str):
                raise ProviderRefusedError
            claims: dict[str, Any] = jwt.decode(
                token,
                self._signing_key(key_id),
                algorithms=["RS256"],
                audience=self.client_id,
                issuer=self.issuer,
                leeway=_CLOCK_SKEW_SECONDS,
                options={"require": ["exp", "iat", "iss", "aud", "sub", "nonce"]},
            )
        except (jwt.PyJWTError, ValueError, AuthenticationError):
            # Also a token that names a key the realm does not have.
            raise ProviderRefusedError from None
        except httpx.HTTPError:
            # The realm's key set could not be fetched.
            raise ProviderUnavailableError from None
        subject = claims["sub"]
        audiences = claims["aud"] if isinstance(claims["aud"], list) else [claims["aud"]]
        # A token for several clients must name this one as its authorized party.
        authorized = claims.get("azp", None if len(audiences) > 1 else self.client_id)
        if (
            authorized != self.client_id
            or claims["nonce"] != nonce
            or not isinstance(subject, str)
            or not subject
        ):
            raise ProviderRefusedError
        return claims

    def _token_request(self, form: Mapping[str, str]) -> dict[str, Any]:
        response = self._post("token", form)
        if response.status_code == 200 and len(response.content) <= _MAXIMUM_RESPONSE_BYTES:
            try:
                payload = response.json()
            except ValueError:
                raise ProviderUnavailableError from None
            if isinstance(payload, dict):
                return payload
        self._refusal(response)
        raise ProviderUnavailableError

    @staticmethod
    def _refusal(response: httpx.Response) -> None:
        """Raise for a refused grant; a timeout or rate limit says nothing about the grant."""
        if 400 <= response.status_code < 500 and response.status_code not in {408, 429}:
            raise ProviderRefusedError
        _LOGGER.warning("Keycloak answered %d", response.status_code)

    def _post(self, endpoint: str, form: Mapping[str, str]) -> httpx.Response:
        try:
            return self._http.post(
                f"{self._endpoints}/{endpoint}",
                data=dict(form),
                auth=(quote(self.client_id, safe=""), quote(self._client_secret, safe="")),
                headers={"Accept": "application/json"},
            )
        except httpx.HTTPError as error:
            # The error can carry the request; report its type only.
            _LOGGER.warning("Keycloak is unreachable: %s", type(error).__name__)
            raise ProviderUnavailableError from None


def _seconds(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
        return None
    return float(value)
