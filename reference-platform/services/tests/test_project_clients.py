# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from typing import Any

import httpx
import pytest
from fakes import FakeKeycloak
from heartwood_platform.control.keycloak import Keycloak, project_scope_representation


@pytest.fixture
def server() -> FakeKeycloak:
    return FakeKeycloak()


def _keycloak(server: FakeKeycloak, now: list[float] | None = None) -> Keycloak:
    clock = (lambda: now[0]) if now is not None else (lambda: 0.0)
    return Keycloak(server.client(), "heartwood", "heartwood-control", lambda: server.secret, clock)


def test_project_client_is_confidential_with_token_exchange_and_service_scopes(
    server: FakeKeycloak,
) -> None:
    _keycloak(server).ensure_project_client("demo")

    client = server.by_client_id("hw-proj-demo")
    assert client == {
        "id": client["id"],
        "clientId": "hw-proj-demo",
        "protocol": "openid-connect",
        "publicClient": False,
        "standardFlowEnabled": True,
        "implicitFlowEnabled": False,
        "directAccessGrantsEnabled": False,
        "serviceAccountsEnabled": False,
        "redirectUris": [],
        "attributes": {"standard.token.exchange.enabled": "true"},
        "optionalClientScopes": ["svc-control", "svc-data", "svc-jobs"],
    }


def test_existing_project_client_is_left_unchanged(server: FakeKeycloak) -> None:
    keycloak = _keycloak(server)
    keycloak.ensure_project_client("demo")
    keycloak.add_redirect_uri("demo", "https://a.sessions.example.test/oauth_callback")
    before = dict(server.by_client_id("hw-proj-demo"))
    server.requests.clear()

    keycloak.ensure_project_client("demo")

    assert server.by_client_id("hw-proj-demo") == before
    assert server.requests == [("GET", "/admin/realms/heartwood/clients")]


def test_missing_service_scope_is_attached_to_an_existing_client(server: FakeKeycloak) -> None:
    keycloak = _keycloak(server)
    keycloak.ensure_project_client("demo")
    server.by_client_id("hw-proj-demo")["optionalClientScopes"].remove("svc-jobs")

    keycloak.ensure_project_client("demo")

    assert sorted(server.by_client_id("hw-proj-demo")["optionalClientScopes"]) == [
        "svc-control",
        "svc-data",
        "svc-jobs",
    ]


def test_redirect_uris_are_added_and_removed(server: FakeKeycloak) -> None:
    keycloak = _keycloak(server)
    keycloak.ensure_project_client("demo")

    keycloak.add_redirect_uri("demo", "https://b.sessions.example.test/oauth_callback")
    keycloak.add_redirect_uri("demo", "https://a.sessions.example.test/oauth_callback")
    keycloak.add_redirect_uri("demo", "https://a.sessions.example.test/oauth_callback")
    assert server.by_client_id("hw-proj-demo")["redirectUris"] == [
        "https://a.sessions.example.test/oauth_callback",
        "https://b.sessions.example.test/oauth_callback",
    ]

    keycloak.remove_redirect_uri("demo", "https://a.sessions.example.test/oauth_callback")
    keycloak.remove_redirect_uri("demo", "https://missing.sessions.example.test/oauth_callback")
    keycloak.remove_redirect_uri("absent", "https://a.sessions.example.test/oauth_callback")
    assert server.by_client_id("hw-proj-demo")["redirectUris"] == [
        "https://b.sessions.example.test/oauth_callback"
    ]
    with pytest.raises(LookupError):
        keycloak.add_redirect_uri("absent", "https://a.sessions.example.test/oauth_callback")


def test_redirect_uris_that_are_not_kept_are_removed(server: FakeKeycloak) -> None:
    keycloak = _keycloak(server)
    keycloak.ensure_project_client("demo")
    kept = "https://a.sessions.example.test/oauth_callback"
    for uri in (kept, "https://a.old.example.test/oauth_callback"):
        keycloak.add_redirect_uri("demo", uri)

    assert keycloak.keep_redirect_uris("demo", lambda: {kept, "https://b.example.test/x"})
    # A kept URI that the client does not hold is not added.
    assert server.by_client_id("hw-proj-demo")["redirectUris"] == [kept]
    server.requests.clear()
    assert not keycloak.keep_redirect_uris("demo", lambda: {kept})
    assert not keycloak.keep_redirect_uris("absent", set)
    assert ("PUT", "/admin/realms/heartwood/clients/uuid-1") not in server.requests


def test_a_redirect_uri_added_while_uris_are_kept_stays(server: FakeKeycloak) -> None:
    keycloak = _keycloak(server)
    keycloak.ensure_project_client("demo")
    keycloak.add_redirect_uri("demo", "https://a.old.example.test/oauth_callback")
    added = "https://new.sessions.example.test/oauth_callback"
    lock = keycloak._locks["hw-proj-demo"]
    with ThreadPoolExecutor(max_workers=1) as pool:
        adding: list[Any] = []

        def kept() -> set[str]:
            # The registry is read while the updates of the client are serialized, so a
            # launch that registers its session afterwards adds its URI after the removal.
            assert lock.locked()
            adding.append(pool.submit(keycloak.add_redirect_uri, "demo", added))
            return set()

        assert keycloak.keep_redirect_uris("demo", kept)
        adding[0].result()

    assert server.by_client_id("hw-proj-demo")["redirectUris"] == [added]


def test_concurrent_redirect_uri_updates_of_one_client_lose_nothing(server: FakeKeycloak) -> None:
    keycloak = _keycloak(server)
    keycloak.ensure_project_client("demo")
    keycloak.ensure_project_client("other")
    # A slow update widens the window in which an unserialized writer would overwrite.
    server.update_delay = 0.01
    uris = [f"https://s{index}.sessions.example.test/oauth_callback" for index in range(12)]

    with ThreadPoolExecutor(max_workers=12) as pool:
        list(pool.map(lambda uri: keycloak.add_redirect_uri("demo", uri), uris))
        list(pool.map(lambda uri: keycloak.add_redirect_uri("other", uri), uris[:2]))

    assert server.by_client_id("hw-proj-demo")["redirectUris"] == sorted(uris)
    assert len(server.by_client_id("hw-proj-other")["redirectUris"]) == 2


def test_administration_token_requests_the_admin_scope_and_is_reused(server: FakeKeycloak) -> None:
    now = [0.0]
    keycloak = _keycloak(server, now)

    keycloak.ensure_project_client("demo")
    keycloak.add_redirect_uri("demo", "https://a.sessions.example.test/oauth_callback")
    assert server.token_requests == [
        {
            "grant_type": "client_credentials",
            "client_id": "heartwood-control",
            "client_secret": "control-secret",
            "scope": "kc-admin-api",
        }
    ]

    now[0] = 31.0
    assert keycloak.client_secret("demo") == "secret-of-uuid-1"
    assert len(server.token_requests) == 2


def test_refused_credentials_raise(server: FakeKeycloak) -> None:
    keycloak = Keycloak(server.client(), "heartwood", "heartwood-control", lambda: "wrong")

    with pytest.raises(httpx.HTTPStatusError):
        keycloak.ensure_project_client("demo")
    assert [client["clientId"] for client in server.clients.values()] == ["heartwood-cli"]


def _imported_console(server: FakeKeycloak, host: str) -> None:
    """The console client as the realm import created it for an earlier host."""
    server.clients["uuid-console"] = {
        "id": "uuid-console",
        "clientId": "heartwood-console",
        "publicClient": False,
        "secret": "console-secret",
        "redirectUris": [f"https://{host}/oauth/callback"],
        "attributes": {
            "standard.token.exchange.enabled": "true",
            "post.logout.redirect.uris": f"https://{host}/",
            "pkce.code.challenge.method": "S256",
        },
        "optionalClientScopes": ["svc-control"],
    }


def test_console_client_takes_the_redirect_uris_of_a_new_host(server: FakeKeycloak) -> None:
    _imported_console(server, "console.old.example.test")
    keycloak = _keycloak(server)

    changed = keycloak.set_redirect_uris(
        "heartwood-console",
        redirect_uri="https://console.new.example.test/oauth/callback",
        post_logout_redirect_uri="https://console.new.example.test/",
    )

    assert changed
    client = server.by_client_id("heartwood-console")
    assert client["redirectUris"] == ["https://console.new.example.test/oauth/callback"]
    assert client["attributes"] == {
        "standard.token.exchange.enabled": "true",
        "post.logout.redirect.uris": "https://console.new.example.test/",
        "pkce.code.challenge.method": "S256",
    }
    # The rest of the client stays as Keycloak holds it.
    assert client["secret"] == "console-secret"
    assert client["optionalClientScopes"] == ["svc-control"]


def test_console_client_with_the_configured_redirect_uris_is_not_written(
    server: FakeKeycloak,
) -> None:
    _imported_console(server, "console.example.test")
    keycloak = _keycloak(server)

    changed = keycloak.set_redirect_uris(
        "heartwood-console",
        redirect_uri="https://console.example.test/oauth/callback",
        post_logout_redirect_uri="https://console.example.test/",
    )

    assert not changed
    assert server.requests == [("GET", "/admin/realms/heartwood/clients")]


def test_redirect_uris_of_a_missing_client_raise(server: FakeKeycloak) -> None:
    with pytest.raises(LookupError):
        _keycloak(server).set_redirect_uris(
            "heartwood-console",
            redirect_uri="https://c.example.test/oauth/callback",
            post_logout_redirect_uri="https://c.example.test/",
        )


def test_project_scope_is_created_and_offered_to_the_command_line_client(
    server: FakeKeycloak,
) -> None:
    keycloak = _keycloak(server)

    assert keycloak.ensure_project_scope("added")

    assert server.created_scopes == {"project-added": project_scope_representation("added")}
    assert server.by_client_id("heartwood-cli")["optionalClientScopes"] == ["project-added"]
    server.requests.clear()
    assert not keycloak.ensure_project_scope("added")
    assert server.requests == [("GET", "/admin/realms/heartwood/clients")]


def test_existing_project_scope_is_offered_without_being_created_again(
    server: FakeKeycloak,
) -> None:
    # The realm import created the scope, and an administrator removed it from the client.
    server.scopes["scope-project-demo"] = "project-demo"

    assert _keycloak(server).ensure_project_scope("demo")

    assert server.created_scopes == {}
    assert server.by_client_id("heartwood-cli")["optionalClientScopes"] == ["project-demo"]


def test_project_scope_needs_the_command_line_client(server: FakeKeycloak) -> None:
    del server.clients["uuid-cli"]

    with pytest.raises(LookupError):
        _keycloak(server).ensure_project_scope("demo")
    assert server.created_scopes == {}


def test_project_scope_created_by_someone_else_meanwhile_is_offered(
    server: FakeKeycloak, monkeypatch: pytest.MonkeyPatch
) -> None:
    admin = server._admin

    def created_first(
        method: str,
        parts: list[str],
        query: httpx.QueryParams,
        body: Any,  # noqa: ANN401
    ) -> httpx.Response:
        if parts == ["client-scopes"] and method == "POST":
            # An administrator creates the scope between the lookup and the creation.
            server.scopes["scope-project-demo"] = "project-demo"
        return admin(method, parts, query, body)

    monkeypatch.setattr(server, "_admin", created_first)

    assert _keycloak(server).ensure_project_scope("demo")

    assert server.created_scopes == {}
    assert server.by_client_id("heartwood-cli")["optionalClientScopes"] == ["project-demo"]
