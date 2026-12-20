# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""Entry point of the platform console: python -m heartwood_platform.console CONFIGURATION."""

from __future__ import annotations

import logging
import ssl
import sys
from pathlib import Path
from typing import Any, Self
from urllib.parse import quote, urlsplit

import httpx
from pydantic import BaseModel, ConfigDict, Field, model_validator
from starlette.types import ASGIApp

from heartwood_platform.common.serving import TlsSettings, access_without_query, serve
from heartwood_platform.common.tokens import ResearcherTokens
from heartwood_platform.console.app import create_app
from heartwood_platform.console.oidc import Keycloak
from heartwood_platform.console.sessions import Sessions


class _Settings(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class KeycloakSettings(_Settings):
    """How the console reaches Keycloak, and its clients."""

    # The in-cluster URL; browsers reach the realm at the issuer.
    url: str = Field(pattern=r"^https://[^/]+$")
    issuer: str = Field(pattern=r"^https://[^?#\s]+$")
    realm: str
    client_id: str
    client_secret_file: Path
    # The command line client, whose tokens for the console's audience the console accepts.
    command_line_client: str


class IdentityProviderSettings(_Settings):
    """The fresh sign-in through an identity provider."""

    # The max_age of a fresh sign-in, the control service's recent sign-in bound.
    fresh_max_age: int = Field(ge=1, le=86_400)


class ControlSettings(_Settings):
    """Where the console forwards its API."""

    url: str = Field(pattern=r"^https://[^/]+$")
    audience: str


class DeploymentSettings(_Settings):
    """What the console reports about the installation without a sign-in."""

    # The commit whose published images the installation runs; empty when it is not known.
    commit: str = Field(default="", pattern=r"^([0-9a-f]{40})?$")
    # The installation is a development preview, which the page shows.
    preview: bool = False


class Settings(_Settings):
    """The configuration file of the console."""

    # The console's HTTPS origin, at the root of its own host.
    origin: str
    keycloak: KeycloakSettings
    control: ControlSettings
    # The platform CA, the only authority the console trusts for Keycloak and the control service.
    ca_file: Path
    tls: TlsSettings
    # The built console page: console.html, its assets and its icon.
    static_directory: Path
    maximum_sessions: int = Field(default=1000, ge=1, le=100_000)
    # With an identity provider, the max_age of a fresh sign-in, within which the provider
    # must report a password entry.
    identity_provider: IdentityProviderSettings | None = None
    deployment: DeploymentSettings = DeploymentSettings()

    @model_validator(mode="after")
    def _validate(self) -> Self:
        parts = urlsplit(self.origin)
        if (
            parts.scheme != "https"
            or not parts.hostname
            or f"https://{parts.netloc}" != self.origin
            or parts.username is not None
        ):
            raise ValueError("the console origin is an https origin without a path")
        return self


def build(settings: Settings) -> ASGIApp:
    """Build the console from its settings."""
    verify = ssl.create_default_context(cafile=str(settings.ca_file))
    provider = httpx.Client(
        base_url=settings.keycloak.url, verify=verify, timeout=10.0, follow_redirects=False
    )
    realm = settings.keycloak.realm

    def keys() -> dict[str, Any]:
        response = provider.get(f"/realms/{quote(realm, safe='')}/protocol/openid-connect/certs")
        response.raise_for_status()
        document = response.json()
        if not isinstance(document, dict):
            raise ValueError("the key set is not a JSON object")
        return document

    # Command line tokens for the console alone; the key set also verifies identity tokens.
    command_line_tokens = ResearcherTokens(
        settings.keycloak.issuer,
        settings.keycloak.client_id,
        keys,
        console_client=settings.keycloak.command_line_client,
    )
    secret = settings.keycloak.client_secret_file.read_text(encoding="utf-8").strip()
    keycloak = Keycloak(
        provider,
        issuer=settings.keycloak.issuer,
        url=settings.keycloak.url,
        realm=realm,
        client_id=settings.keycloak.client_id,
        client_secret=secret,
        signing_key=command_line_tokens.signing_key,
    )
    sessions = Sessions(
        keycloak,
        origin=settings.origin,
        control_audience=settings.control.audience,
        maximum=settings.maximum_sessions,
        brokered_max_age=settings.identity_provider.fresh_max_age
        if settings.identity_provider is not None
        else None,
    )
    control = httpx.Client(
        base_url=settings.control.url, verify=verify, timeout=60.0, follow_redirects=False
    )
    return create_app(
        sessions,
        command_line_tokens,
        control,
        origin=settings.origin,
        end_session_url=keycloak.end_session_url(f"{settings.origin}/"),
        static_directory=settings.static_directory,
        commit=settings.deployment.commit or None,
        preview=settings.deployment.preview,
        identity_provider=settings.identity_provider is not None,
    )


def main() -> None:
    """Serve the console with the configuration file named on the command line."""
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")
    logging.getLogger("uvicorn.access").addFilter(access_without_query)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    settings = Settings.model_validate_json(Path(sys.argv[1]).read_text(encoding="utf-8"))
    serve(build(settings), settings.tls)


if __name__ == "__main__":
    main()
