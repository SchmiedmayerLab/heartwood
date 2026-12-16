# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""Sign-in through an institution's identity provider, and local accounts without one."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml
from heartwood_platform.control.__main__ import Settings as ControlSettings
from test_chart import _CHART, _TEMPLATE, _named

_PROVIDER = Path(__file__).parent / "fixtures" / "identity-provider.yaml"
_ROLE = "heartwood-administrator"
# Keycloak's authenticators that show a password form or link to an existing account.
_PASSWORD_FORMS = {
    "auth-username-password-form",
    "auth-username-form",
    "auth-password-form",
    "idp-username-password-form",
    "idp-confirm-link",
    "idp-email-verification",
    "idp-auto-link",
}


def _run(*extra: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [*_TEMPLATE, "--values", str(_CHART / "values-kind.yaml"), *extra],
        capture_output=True,
        text=True,
    )


def _render(*extra: str) -> list[dict[str, Any]]:
    result = _run(*extra)
    assert result.returncode == 0, result.stderr
    return [item for item in yaml.safe_load_all(result.stdout) if item is not None]


@pytest.fixture(scope="module")
def brokered() -> list[dict[str, Any]]:
    return _render("--values", str(_PROVIDER))


def _realm(objects: list[dict[str, Any]]) -> dict[str, Any]:
    text = _named(objects, "ConfigMap", "keycloak-realm")["data"]["heartwood-realm.json"]
    realm: dict[str, Any] = json.loads(text)
    return realm


def _control(objects: list[dict[str, Any]]) -> dict[str, Any]:
    text = _named(objects, "ConfigMap", "heartwood-control")["data"]["configuration.json"]
    ControlSettings.model_validate_json(text)
    configuration: dict[str, Any] = json.loads(text)
    return configuration


def _keycloak(objects: list[dict[str, Any]]) -> dict[str, Any]:
    pod: dict[str, Any] = _named(objects, "Deployment", "keycloak")["spec"]["template"]["spec"]
    return pod


def _routed(objects: list[dict[str, Any]]) -> list[dict[str, Any]]:
    (rule,) = _named(objects, "HTTPRoute", "keycloak")["spec"]["rules"]
    matches: list[dict[str, Any]] = rule["matches"]
    return matches


def _scope(realm: dict[str, Any], name: str) -> dict[str, Any]:
    (scope,) = [scope for scope in realm["clientScopes"] if scope["name"] == name]
    assert isinstance(scope, dict)
    return scope


@pytest.mark.parametrize("extra", [(), ("--set", "keycloak.url=https://id.dev.example.test")])
def test_without_a_provider_the_realm_keeps_local_accounts_and_password_sign_in(
    extra: tuple[str, ...],
) -> None:
    objects = _render(*extra)
    realm = _realm(objects)
    for key in (
        "identityProviders",
        "identityProviderMappers",
        "authenticationFlows",
        "authenticatorConfig",
        "browserFlow",
        "roles",
    ):
        assert key not in realm
    assert len(realm["users"]) == 5
    assert [mapper["name"] for mapper in _scope(realm, "svc-control")["protocolMappers"]] == [
        "audience"
    ]
    assert "identity_provider" not in _control(objects)
    pod = _keycloak(objects)
    names = {variable["name"] for variable in pod["containers"][0]["env"]}
    assert not names & {"KC_VAULT", "KC_VAULT_DIR"}
    assert "vault" not in {volume["name"] for volume in pod["volumes"]}
    if extra:
        assert not any("/broker/" in match["path"]["value"] for match in _routed(objects))


def test_a_provider_replaces_local_accounts_and_every_password_form(
    brokered: list[dict[str, Any]],
) -> None:
    realm = _realm(brokered)
    # The service account of the control service is the only account.
    assert [user["username"] for user in realm["users"]] == ["service-account-heartwood-control"]
    assert all(not client.get("directAccessGrantsEnabled") for client in realm["clients"])
    assert realm["browserFlow"] == "heartwood browser"
    flows = {flow["alias"]: flow for flow in realm["authenticationFlows"]}
    assert set(flows) == {"heartwood browser", "heartwood first broker login"}
    for flow in flows.values():
        assert flow["topLevel"] is True
        executions = flow["authenticationExecutions"]
        assert all(execution["authenticatorFlow"] is False for execution in executions)
        assert not {execution["authenticator"] for execution in executions} & _PASSWORD_FORMS
    browser = flows["heartwood browser"]["authenticationExecutions"]
    assert [(e["authenticator"], e["requirement"]) for e in browser] == [
        ("auth-cookie", "ALTERNATIVE"),
        ("identity-provider-redirector", "ALTERNATIVE"),
    ]
    first = flows["heartwood first broker login"]["authenticationExecutions"]
    assert [(e["authenticator"], e["requirement"]) for e in first] == [
        ("idp-review-profile", "REQUIRED"),
        ("idp-create-user-if-unique", "REQUIRED"),
    ]
    configs = {config["alias"]: config["config"] for config in realm["authenticatorConfig"]}
    assert configs[browser[1]["authenticatorConfig"]] == {"defaultProvider": "example"}
    assert configs[first[0]["authenticatorConfig"]] == {"update.profile.on.first.login": "missing"}
    assert configs[first[1]["authenticatorConfig"]] == {
        "require.password.update.after.registration": "false"
    }


def test_the_provider_signs_in_with_pkce_and_its_secret_from_the_vault(
    brokered: list[dict[str, Any]],
) -> None:
    (provider,) = _realm(brokered)["identityProviders"]
    assert {key: value for key, value in provider.items() if key != "config"} == {
        "alias": "example",
        "displayName": "Example University",
        "providerId": "oidc",
        "enabled": True,
        "trustEmail": True,
        "storeToken": False,
        "addReadTokenRoleOnCreate": False,
        "linkOnly": False,
        "hideOnLogin": True,
        "firstBrokerLoginFlowAlias": "heartwood first broker login",
    }
    config = provider["config"]
    assert config["issuer"] == "https://login.example.test"
    assert config["clientId"] == "heartwood-dev"
    assert config["clientSecret"] == "${vault.identity-provider-client-secret}"
    assert config["clientAuthMethod"] == "client_secret_basic"
    assert (config["pkceEnabled"], config["pkceMethod"]) == ("true", "S256")
    assert (config["validateSignature"], config["useJwksUrl"]) == ("true", "true")
    assert config["defaultScope"] == "openid profile email entitlements"
    assert config["syncMode"] == "FORCE"
    assert config["disableUserInfo"] == "false"
    # Keycloak forwards no max_age, whose auth_time check would refuse a fresh sign-in.
    assert config["passMaxAge"] == "false"

    pod = _keycloak(brokered)
    env = {variable["name"]: variable.get("value") for variable in pod["containers"][0]["env"]}
    assert (env["KC_VAULT"], env["KC_VAULT_DIR"]) == ("file", "/opt/keycloak/vault")
    (vault,) = [volume for volume in pod["volumes"] if volume["name"] == "vault"]
    assert vault["secret"] == {
        "secretName": "example-identity-provider",
        "defaultMode": 0o440,
        "items": [{"key": "client-secret", "path": "heartwood_identity-provider-client-secret"}],
    }
    (mount,) = [m for m in pod["containers"][0]["volumeMounts"] if m["name"] == "vault"]
    assert mount == {"name": "vault", "mountPath": "/opt/keycloak/vault", "readOnly": True}
    # The chart renders no Secret of the provider; the operator creates it.
    assert not [
        item
        for item in brokered
        if item["kind"] == "Secret" and item["metadata"]["name"] == "example-identity-provider"
    ]


def test_the_values_hold_no_client_secret() -> None:
    result = _run(
        "--values", str(_PROVIDER), "--set", "keycloak.identityProvider.clientSecret=secret"
    )
    assert result.returncode != 0
    assert "clientSecret" in result.stderr


def test_the_provider_grants_the_administrator_role_at_each_sign_in(
    brokered: list[dict[str, Any]],
) -> None:
    realm = _realm(brokered)
    assert realm["roles"] == {
        "realm": [
            {
                "name": _ROLE,
                "description": "The administrator role of the Heartwood control service",
            }
        ]
    }
    mappers = {mapper["name"]: mapper for mapper in realm["identityProviderMappers"]}
    assert all(mapper["identityProviderAlias"] == "example" for mapper in mappers.values())
    # Every mapper applies at each sign-in, so a role without its claim is taken away.
    assert all(mapper["config"]["syncMode"] == "FORCE" for mapper in mappers.values())
    roles = [
        (mapper["config"]["claim"], mapper["config"]["claim.value"])
        for mapper in mappers.values()
        if mapper["identityProviderMapper"] == "oidc-role-idp-mapper"
    ]
    assert roles == [("preferred_username", "first-admin"), ("groups", "example:heartwood-admins")]
    assert all(
        mapper["config"]["role"] == _ROLE
        for mapper in mappers.values()
        if mapper["identityProviderMapper"] == "oidc-role-idp-mapper"
    )
    # The control service reads the role and the provider's email address from its tokens.
    assert _control(brokered)["identity_provider"] == {
        "administrator_role": _ROLE,
        "email_claim": "provider_email",
    }
    note = mappers["provider email"]
    assert note["identityProviderMapper"] == "oidc-user-session-note-idp-mapper"
    assert json.loads(note["config"]["claims"]) == [{"key": "email", "value": ".+"}]
    assert note["config"]["are.claim.values.regex"] == "true"
    (_, email) = _scope(realm, "svc-control")["protocolMappers"]
    assert email["protocolMapper"] == "oidc-usersessionmodel-note-mapper"
    assert email["config"]["user.session.note"] == "email"
    assert email["config"]["claim.name"] == "provider_email"
    assert email["config"]["access.token.claim"] == "true"
    # Only the control service's tokens carry it.
    for name in ("svc-data", "svc-jobs", "svc-console"):
        assert len(_scope(realm, name)["protocolMappers"]) == 1


def test_the_public_route_adds_the_broker_paths_of_a_sign_in_alone(
    brokered: list[dict[str, Any]],
) -> None:
    without = _routed(_render("--set", "keycloak.url=https://id.dev.example.test"))
    added = [match for match in _routed(brokered) if match not in without]
    assert added == [
        {"path": {"type": "Exact", "value": f"/realms/heartwood/broker/{path}"}}
        for path in ("example/login", "example/endpoint", "after-first-broker-login")
    ]
    assert len(_routed(brokered)) == len(without) + len(added)


@pytest.mark.parametrize(
    ("extra", "message"),
    [
        (
            (
                "--set-json",
                'researchers=[{"subject":"6d1f7c0a-51a4-4d0b-9c1e-0c5a6e2f0001",'
                '"username":"researcher-one"}]',
            ),
            "researchers must be empty",
        ),
        (("--set", "keycloak.identityProvider.tokenUrl="), "keycloak.identityProvider.tokenUrl"),
        (("--set", "keycloak.identityProvider.clientSecretName="), "clientSecretName"),
        (("--set-json", 'keycloak.identityProvider.scopes=["profile"]'), "must include openid"),
        (("--set", "keycloak.identityProvider.alias=Example"), "alias"),
        (("--set", "keycloak.identityProvider.issuer=http://login.example.test"), "issuer"),
    ],
)
def test_an_incomplete_provider_is_refused(extra: tuple[str, ...], message: str) -> None:
    result = _run("--values", str(_PROVIDER), *extra)
    assert result.returncode != 0
    assert message in result.stderr
