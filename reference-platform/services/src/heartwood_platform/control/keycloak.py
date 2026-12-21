# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""Management of project clients through the Keycloak admin API.

The control service authenticates as its own client, whose service account holds the
role manage-clients, and requests the scope kc-admin-api. It creates one confidential
client for each project and maintains that client's redirect URIs, creates the client
scope project-<id> of each project as an optional scope of the command line client, and
writes the configured redirect URIs into the client of the platform console.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Collection, Iterator
from contextlib import contextmanager
from typing import Any

import httpx

SERVICE_SCOPES = ("svc-control", "svc-data", "svc-jobs")
# Seconds before its expiry at which an administration token is replaced.
_TOKEN_MARGIN = 30.0
# The client attribute with the post-logout redirect URIs.
_POST_LOGOUT_REDIRECT_URIS = "post.logout.redirect.uris"


def failure(error: BaseException) -> str:
    """Describe a failed admin API call for a log without tokens or secrets.

    The description is the exception type, with the HTTP status of a refused request or
    the client identifier of a missing client.
    """
    if isinstance(error, httpx.HTTPStatusError):
        return f"{type(error).__name__} {error.response.status_code}"
    if type(error) is LookupError and error.args:
        return f"LookupError {error.args[0]}"
    return type(error).__name__


# The public client of the command line, which requests a project's scope.
COMMAND_LINE_CLIENT = "heartwood-cli"


def project_client(project: str) -> str:
    """Return the client identifier of a project."""
    return f"hw-proj-{project}"


def project_scope(project: str) -> str:
    """Return the name of the client scope that adds a project's client to the audience."""
    return f"project-{project}"


def project_scope_representation(project: str) -> dict[str, Any]:
    """Return the client scope of a project as the realm file of the chart defines it."""
    return {
        "name": project_scope(project),
        "protocol": "openid-connect",
        "attributes": {"include.in.token.scope": "true", "display.on.consent.screen": "false"},
        "protocolMappers": [
            {
                "name": "audience",
                "protocol": "openid-connect",
                "protocolMapper": "oidc-audience-mapper",
                "consentRequired": False,
                "config": {
                    "included.client.audience": project_client(project),
                    "access.token.claim": "true",
                    "introspection.token.claim": "true",
                },
            }
        ],
    }


class Keycloak:
    """Management of the project clients and scopes and the console client in one realm."""

    def __init__(
        self,
        client: httpx.Client,
        realm: str,
        client_id: str,
        client_secret: Callable[[], str],
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """Use an HTTP client whose base URL is the Keycloak server."""
        self._client = client
        self._realm = realm
        self._client_id = client_id
        self._client_secret = client_secret
        self._clock = clock
        self._token: tuple[str, float] | None = None
        self._token_lock = threading.Lock()
        self._locks: dict[str, threading.Lock] = {}
        self._locks_guard = threading.Lock()

    def _authorization(self) -> dict[str, str]:
        with self._token_lock:
            if self._token is None or self._clock() >= self._token[1]:
                response = self._client.post(
                    f"/realms/{self._realm}/protocol/openid-connect/token",
                    data={
                        "grant_type": "client_credentials",
                        "client_id": self._client_id,
                        "client_secret": self._client_secret(),
                        "scope": "kc-admin-api",
                    },
                )
                response.raise_for_status()
                body = response.json()
                expiry = self._clock() + float(body["expires_in"]) - _TOKEN_MARGIN
                self._token = (body["access_token"], expiry)
            return {"Authorization": f"Bearer {self._token[0]}"}

    def _request(self, method: str, path: str, **arguments: Any) -> httpx.Response:  # noqa: ANN401
        return self._client.request(
            method,
            f"/admin/realms/{self._realm}{path}",
            headers=self._authorization(),
            **arguments,
        )

    @contextmanager
    def _serialized(self, client_id: str) -> Iterator[None]:
        """Serialize changes to one client.

        The admin API replaces the whole client representation on an update, so two
        concurrent read-modify-write sequences would lose one change.
        """
        with self._locks_guard:
            lock = self._locks.setdefault(client_id, threading.Lock())
        with lock:
            yield

    def _find(self, client_id: str) -> dict[str, Any] | None:
        response = self._request("GET", "/clients", params={"clientId": client_id})
        response.raise_for_status()
        for client in response.json():
            if client.get("clientId") == client_id:
                assert isinstance(client, dict)
                return client
        return None

    def _existing(self, client_id: str) -> dict[str, Any]:
        client = self._find(client_id)
        if client is None:
            raise LookupError(client_id)
        return client

    def ensure_project_client(self, project: str) -> None:
        """Create the client of a project unless it exists, and attach the service scopes."""
        client_id = project_client(project)
        with self._serialized(client_id):
            client = self._find(client_id)
            if client is None:
                response = self._request(
                    "POST",
                    "/clients",
                    json={
                        "clientId": client_id,
                        "protocol": "openid-connect",
                        "publicClient": False,
                        "standardFlowEnabled": True,
                        "implicitFlowEnabled": False,
                        "directAccessGrantsEnabled": False,
                        "serviceAccountsEnabled": False,
                        "redirectUris": [],
                        "attributes": {"standard.token.exchange.enabled": "true"},
                    },
                )
                # An administrator may have created it since the lookup.
                if response.status_code != httpx.codes.CONFLICT:
                    response.raise_for_status()
                client = self._existing(client_id)
            missing = set(SERVICE_SCOPES) - set(client.get("optionalClientScopes", []))
            if not missing:
                return
            scopes = self._scope_ids()
            for name in sorted(missing):
                self._request(
                    "PUT", f"/clients/{client['id']}/optional-client-scopes/{scopes[name]}"
                ).raise_for_status()

    def _scope_ids(self) -> dict[str, str]:
        response = self._request("GET", "/client-scopes")
        response.raise_for_status()
        return {scope["name"]: scope["id"] for scope in response.json()}

    def ensure_project_scope(self, project: str) -> bool:
        """Create a project's client scope unless it exists, as an optional scope of the CLI.

        Keycloak keeps the realm it imported, which holds the scopes of the projects of the
        first installation only. An existing scope is left as it is. Return whether the
        command line client gained the scope.
        """
        name = project_scope(project)
        with self._serialized(COMMAND_LINE_CLIENT):
            command_line = self._existing(COMMAND_LINE_CLIENT)
            if name in command_line.get("optionalClientScopes", []):
                return False
            scopes = self._scope_ids()
            if name not in scopes:
                response = self._request(
                    "POST", "/client-scopes", json=project_scope_representation(project)
                )
                # An administrator may have created it since the lookup.
                if response.status_code != httpx.codes.CONFLICT:
                    response.raise_for_status()
                scopes = self._scope_ids()
            self._request(
                "PUT", f"/clients/{command_line['id']}/optional-client-scopes/{scopes[name]}"
            ).raise_for_status()
            return True

    def _change_redirect_uris(self, project: str, uri: str, *, present: bool) -> None:
        client_id = project_client(project)
        with self._serialized(client_id):
            client = self._find(client_id)
            if client is None:
                if present:
                    raise LookupError(client_id)
                return
            uris = set(client.get("redirectUris", []))
            changed = uris | {uri} if present else uris - {uri}
            if changed == uris:
                return
            client["redirectUris"] = sorted(changed)
            self._request("PUT", f"/clients/{client['id']}", json=client).raise_for_status()

    def add_redirect_uri(self, project: str, uri: str) -> None:
        """Register a redirect URI with the client of a project."""
        self._change_redirect_uris(project, uri, present=True)

    def remove_redirect_uri(self, project: str, uri: str) -> None:
        """Remove a redirect URI from the client of a project."""
        self._change_redirect_uris(project, uri, present=False)

    def keep_redirect_uris(self, project: str, kept: Callable[[], Collection[str]]) -> bool:
        """Remove each redirect URI of a project's client that ``kept`` does not return.

        ``kept`` is called while the updates of the client are serialized, so a redirect
        URI that a launch adds afterwards stays. A missing client is left missing. Return
        whether the client changed.
        """
        client_id = project_client(project)
        with self._serialized(client_id):
            client = self._find(client_id)
            if client is None:
                return False
            uris = client.get("redirectUris", [])
            allowed = set(kept())
            remaining = sorted(uri for uri in uris if uri in allowed)
            if len(remaining) == len(uris):
                return False
            client["redirectUris"] = remaining
            self._request("PUT", f"/clients/{client['id']}", json=client).raise_for_status()
            return True

    def set_redirect_uris(
        self, client_id: str, *, redirect_uri: str, post_logout_redirect_uri: str
    ) -> bool:
        """Make a client's only redirect URI and post-logout redirect URI these two.

        Every other redirect URI and post-logout redirect URI of the client is removed.
        Return whether the client changed. Keycloak keeps a realm it imported, so this
        brings an existing client to addresses that changed since the import.
        """
        with self._serialized(client_id):
            client = self._existing(client_id)
            attributes = dict(client.get("attributes") or {})
            if (
                client.get("redirectUris") == [redirect_uri]
                and attributes.get(_POST_LOGOUT_REDIRECT_URIS) == post_logout_redirect_uri
            ):
                return False
            attributes[_POST_LOGOUT_REDIRECT_URIS] = post_logout_redirect_uri
            client["redirectUris"] = [redirect_uri]
            client["attributes"] = attributes
            self._request("PUT", f"/clients/{client['id']}", json=client).raise_for_status()
            return True

    def rotate_client_secret(self, project: str) -> None:
        """Replace the secret of the client of a project; the previous one stops working."""
        client_id = project_client(project)
        with self._serialized(client_id):
            client = self._existing(client_id)
            self._request("POST", f"/clients/{client['id']}/client-secret").raise_for_status()

    def client_secret(self, project: str) -> str:
        """Return the secret of the client of a project."""
        client = self._existing(project_client(project))
        response = self._request("GET", f"/clients/{client['id']}/client-secret")
        response.raise_for_status()
        secret = response.json()["value"]
        assert isinstance(secret, str)
        return secret
