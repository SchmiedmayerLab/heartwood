# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""Sign-in from a terminal with the OAuth device authorization grant.

The command obtains an access token for a hosted gateway as a public client. It prints
the token on standard output and stores nothing.
"""

from __future__ import annotations

import argparse
import json
import logging
import ssl
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from ipaddress import ip_address
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

import httpx

from heartwood.gateway._transport import require_protected_transport

_DEVICE_GRANT = "urn:ietf:params:oauth:grant-type:device_code"
_REQUEST_TIMEOUT_SECONDS = 10.0
_DEFAULT_INTERVAL_SECONDS = 5.0
_MAXIMUM_RESPONSE_BYTES = 65_536
_LOGGER = logging.getLogger(__name__)
_CREDENTIAL_HTTP = ContextVar("credential_http", default=False)
# Filters on a parent logger do not cover records emitted by its children.
_RAW_HTTP_LOGGERS = (
    "httpx",
    "httpcore",
    "httpcore.connection",
    "httpcore.http11",
    "httpcore.http2",
    "httpcore.proxy",
    "httpcore.socks",
)
# The refusals a provider reports for a device code; other error text is not shown.
_REFUSALS = {
    "access_denied": "the sign-in was denied",
    "expired_token": "the sign-in code expired",
}


class IdentityTokenError(RuntimeError):
    """A sign-in that produced no token, described without provider text."""


def configure_identity(parser: argparse.ArgumentParser) -> None:
    """Attach the command that obtains an access token for a hosted gateway."""
    commands = parser.add_subparsers(dest="identity_command", required=True)
    token = commands.add_parser(
        "token",
        help="Sign in with a device code and print an access token on standard output.",
    )
    token.add_argument("--issuer", required=True, help="OpenID Connect issuer URL.")
    token.add_argument("--client-id", required=True, help="Public client of this command.")
    token.add_argument(
        "--scope",
        action="append",
        default=[],
        help="Scope to request, such as the project's scope; repeat for several.",
    )
    token.add_argument("--ca-file", type=Path, help="PEM certificate authorities for the provider.")
    token.add_argument(
        "--timeout",
        type=float,
        default=600.0,
        help="Seconds to wait for the sign-in; the provider's code lifetime also applies.",
    )


def handle_identity(args: argparse.Namespace) -> int:
    """Run the device flow; the token is the only text on standard output."""
    try:
        with _client(args.ca_file) as http:
            tokens = device_tokens(
                http,
                device_endpoints(http, args.issuer),
                client_id=args.client_id,
                scopes=args.scope,
                timeout_seconds=args.timeout,
            )
    except IdentityTokenError as error:
        print(f"Sign-in failed: {error}", file=sys.stderr)
        return 1
    print(tokens.access_token)
    return 0


def _client(ca_file: Path | None) -> httpx.Client:
    try:
        verify: ssl.SSLContext | bool = (
            True if ca_file is None else ssl.create_default_context(cafile=str(ca_file))
        )
    except (OSError, ValueError):
        raise IdentityTokenError("the certificate authority file is unavailable") from None
    return httpx.Client(
        timeout=_REQUEST_TIMEOUT_SECONDS,
        verify=verify,
        follow_redirects=False,
        # Plain HTTP is allowed only on loopback. Never send it through an environment proxy.
        mounts={"http://": httpx.HTTPTransport(trust_env=False)},
    )


@dataclass(frozen=True, slots=True, repr=False)
class DeviceTokens:
    """Credentials returned by a device or refresh grant."""

    access_token: str
    refresh_token: str | None


@dataclass(frozen=True, slots=True)
class DeviceEndpoints:
    """The discovered endpoints at a validated issuer's origin."""

    authorization: str
    token: str


def parse_endpoint(value: object) -> httpx.URL | None:
    """Parse an absolute HTTP(S) URL with an unambiguous, credential-free authority."""
    if not isinstance(value, str) or not printable(value) or "\\" in value or "#" in value:
        return None
    try:
        parts = urlsplit(value)
        if (
            parts.scheme not in {"http", "https"}
            or not parts.hostname
            or parts.username is not None
            or parts.port == 0
        ):
            return None
        # urlsplit lowercases the scheme, so HTTPX removes the default port even when
        # the input spells the scheme in uppercase.
        return httpx.URL(parts.geturl())
    except (ValueError, httpx.InvalidURL):
        return None


def endpoint_origin(url: httpx.URL) -> str:
    """Return the parsed URL's canonical origin, including any nondefault port."""
    host = url.raw_host.decode("ascii")
    try:
        address = ip_address(host)
    except ValueError:
        pass
    else:
        host = f"[{address}]" if address.version == 6 else str(address)
    port = f":{url.port}" if url.port is not None else ""
    return f"{url.scheme}://{host}{port}"


def url_contains_secret(url: str, secret: str) -> bool:
    """Check a URL before showing or logging it, including a percent-encoded echo."""
    return secret in url or secret in unquote(url)


def validate_issuer(issuer: str) -> httpx.URL:
    """Require a protected issuer URL before it can identify a cached sign-in."""
    url = parse_endpoint(issuer)
    if url is None or "?" in issuer:
        raise IdentityTokenError("the issuer is an http(s) URL without credentials or query")
    try:
        require_protected_transport(str(url))
    except ValueError:
        raise IdentityTokenError("the issuer must use HTTPS or loopback") from None
    return url


def device_endpoints(http: httpx.Client, issuer: str) -> DeviceEndpoints:
    """Discover the device flow without sending credentials to another origin."""
    issuer_url = validate_issuer(issuer)
    _, document = _json(
        http, "GET", f"{str(issuer_url).rstrip('/')}/.well-known/openid-configuration"
    )
    # OIDC issuer identity is the exact configured string, independent of HTTP origin.
    if document.get("issuer") != issuer:
        raise IdentityTokenError("the provider's discovery document names another issuer")
    origin = endpoint_origin(issuer_url)
    endpoints = [
        _same_origin_endpoint(origin, document.get(name))
        for name in ("device_authorization_endpoint", "token_endpoint")
    ]
    return DeviceEndpoints(*endpoints)


def _same_origin_endpoint(origin: str, value: object) -> str:
    endpoint = parse_endpoint(value)
    if endpoint is None or endpoint_origin(endpoint) != origin:
        raise IdentityTokenError("the provider offers no device sign-in at its own origin")
    return str(endpoint)


def device_tokens(
    http: httpx.Client,
    endpoints: DeviceEndpoints,
    *,
    client_id: str,
    scopes: list[str],
    timeout_seconds: float,
    include_refresh: bool = False,
) -> DeviceTokens:
    """Return tokens after the person approves the device code in a browser."""
    _, grant = _json(
        http,
        "POST",
        endpoints.authorization,
        {"client_id": client_id, **({"scope": " ".join(scopes)} if scopes else {})},
    )
    device_code = grant.get("device_code")
    user_code = grant.get("user_code")
    address = grant.get("verification_uri_complete") or grant.get("verification_uri")
    verification_uri = parse_endpoint(address)
    lifetime = _number(grant.get("expires_in"))
    if (
        not isinstance(device_code, str)
        or not printable(device_code)
        or not isinstance(user_code, str)
        or not printable(user_code)
        or verification_uri is None
        or device_code in user_code
        or url_contains_secret(str(verification_uri), device_code)
        or url_contains_secret(endpoints.token, device_code)
        or lifetime is None
    ):
        raise IdentityTokenError("the provider refused the device sign-in request")
    try:
        require_protected_transport(str(verification_uri))
    except ValueError:
        raise IdentityTokenError(
            "the provider returned an unprotected verification address"
        ) from None
    print(f"Open {verification_uri}\nand confirm the code {user_code}", file=sys.stderr)
    interval = _number(grant.get("interval")) or _DEFAULT_INTERVAL_SECONDS
    deadline = time.monotonic() + min(lifetime, timeout_seconds)
    while time.monotonic() + interval < deadline:
        time.sleep(interval)
        status, answer = _json(
            http,
            "POST",
            endpoints.token,
            {"grant_type": _DEVICE_GRANT, "device_code": device_code, "client_id": client_id},
            refusals=True,
        )
        error = answer.get("error")
        if error == "slow_down":
            interval += 5.0
        elif isinstance(error, str) and error in _REFUSALS:
            raise IdentityTokenError(_REFUSALS[error])
        elif error == "authorization_pending":
            continue
        elif error is None and status == 200:
            return _tokens(answer, include_refresh=include_refresh)
        else:
            raise IdentityTokenError("the provider refused the sign-in")
    raise IdentityTokenError("the sign-in was not completed in time")


def refresh_device_tokens(
    http: httpx.Client,
    endpoints: DeviceEndpoints,
    *,
    client_id: str,
    refresh_token: str,
) -> DeviceTokens | None:
    """Refresh the device sign-in. None means the provider rejected the cached grant."""
    if url_contains_secret(endpoints.token, refresh_token):
        raise IdentityTokenError("the provider returned an unusable token endpoint")
    status, answer = _json(
        http,
        "POST",
        endpoints.token,
        {"grant_type": "refresh_token", "client_id": client_id, "refresh_token": refresh_token},
        refusals=True,
    )
    if status == 400 and answer.get("error") == "invalid_grant":
        return None
    if status != 200 or "error" in answer:
        raise IdentityTokenError("the provider refused to refresh the sign-in")
    return _tokens(answer, include_refresh=True)


def _tokens(answer: dict[str, Any], *, include_refresh: bool) -> DeviceTokens:
    access = answer.get("access_token")
    if (
        not isinstance(access, str)
        or not printable(access)
        or str(answer.get("token_type")).lower() != "bearer"
    ):
        raise IdentityTokenError("the provider returned no usable access token")
    refresh = None
    if include_refresh and "refresh_token" in answer:
        refresh = answer["refresh_token"]
        if not isinstance(refresh, str) or not printable(refresh):
            raise IdentityTokenError("the provider returned no usable refresh token")
    return DeviceTokens(access, refresh)


def _json(
    http: httpx.Client,
    method: str,
    url: str,
    form: dict[str, str] | None = None,
    *,
    refusals: bool = False,
) -> tuple[int, dict[str, Any]]:
    """Request one JSON object; a refusal body is read only where the flow defines it."""
    try:
        status, content = read_bounded(
            http,
            method,
            url,
            _MAXIMUM_RESPONSE_BYTES,
            headers={"accept": "application/json"},
            data=form,
        )
    except (httpx.HTTPError, httpx.InvalidURL):
        status, content = None, None
    if status is None:
        raise IdentityTokenError("the identity provider could not be reached")
    accepted = status == 200 or (refusals and 400 <= status < 500)
    if not accepted or content is None:
        raise IdentityTokenError("the identity provider returned an unusable answer")
    try:
        document = json.loads(content)
    except ValueError:
        document = None
    if not isinstance(document, dict) or (status != 200 and "error" not in document):
        raise IdentityTokenError("the identity provider returned an unusable answer")
    return status, document


def _allow_raw_http_log(_record: logging.LogRecord) -> bool:
    return not _CREDENTIAL_HTTP.get()


@contextmanager
def _credential_http_diagnostics() -> Iterator[None]:
    # HTTPX logs the URL and server reason phrase. HTTPCore traces raw headers and
    # protocol errors. Suppress those records for this request in this context only.
    for name in _RAW_HTTP_LOGGERS:
        logging.getLogger(name).addFilter(_allow_raw_http_log)
    scope = _CREDENTIAL_HTTP.set(True)
    try:
        yield
    finally:
        _CREDENTIAL_HTTP.reset(scope)


def read_bounded(
    http: httpx.Client,
    method: str,
    url: str,
    limit: int,
    *,
    headers: dict[str, str],
    **arguments: Any,  # noqa: ANN401
) -> tuple[int, bytes | None]:
    """Send a request and read at most ``limit`` bytes of its answer, or None beyond that.

    The answer is asked for without content encoding, and one that names an encoding
    anyway is refused unread, so no chunk can expand past the bound.
    """
    with (
        _credential_http_diagnostics(),
        http.stream(
            method,
            url,
            headers={**headers, "accept-encoding": "identity"},
            follow_redirects=False,
            **arguments,
        ) as response,
    ):
        _LOGGER.info("Credential HTTP request %s returned status %d", method, response.status_code)
        if response.headers.get("content-encoding", "identity").strip().lower() != "identity":
            return response.status_code, None
        content = bytearray()
        for chunk in response.iter_bytes():
            content += chunk
            if len(content) > limit:
                return response.status_code, None
        return response.status_code, bytes(content)


def _number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
        return None
    return float(value)


def printable(value: object) -> bool:
    """Accept only text that is safe to print to a terminal on one line."""
    return (
        isinstance(value, str)
        and 0 < len(value) <= 8192
        and all("\x21" <= character <= "\x7e" for character in value)
    )
