# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""Sign-in through an institution's identity provider, and local accounts without one."""

from __future__ import annotations

import json
import re
import shutil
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
    console = json.loads(
        _named(objects, "ConfigMap", "heartwood-console")["data"]["configuration.json"]
    )
    assert "identity_provider" not in console
    pod = _keycloak(objects)
    names = {variable["name"] for variable in pod["containers"][0]["env"]}
    assert not names & {"KC_VAULT", "KC_VAULT_DIR", "KC_TRUSTSTORE_PATHS"}
    assert not {"vault", "platform-ca"} & {volume["name"] for volume in pod["volumes"]}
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
    # A first sign-in shows no form, so nobody enters an address that another person's
    # first sign-in would then collide with.
    first = flows["heartwood first broker login"]["authenticationExecutions"]
    assert [(e["authenticator"], e["requirement"]) for e in first] == [
        ("idp-create-user-if-unique", "REQUIRED"),
    ]
    configs = {config["alias"]: config["config"] for config in realm["authenticatorConfig"]}
    assert configs[browser[1]["authenticatorConfig"]] == {"defaultProvider": "example"}
    assert configs[first[0]["authenticatorConfig"]] == {
        "require.password.update.after.registration": "false"
    }


# The required actions that Keycloak 26.8 registers in a new realm, which kc_action
# could otherwise open for any account.
_REQUIRED_ACTIONS = {
    "VERIFY_EMAIL",
    "UPDATE_PROFILE",
    "CONFIGURE_TOTP",
    "UPDATE_PASSWORD",
    "TERMS_AND_CONDITIONS",
    "delete_account",
    "delete_credential",
    "update_user_locale",
    "UPDATE_EMAIL",
    "CONFIGURE_RECOVERY_AUTHN_CODES",
    "webauthn-register",
    "webauthn-register-passwordless",
    "VERIFY_PROFILE",
    "idp_link",
}


def test_a_provider_keeps_the_heartwood_themes(brokered: list[dict[str, Any]]) -> None:
    # Keycloak's error pages of a failed or conflicting sign-in show the platform's look.
    realm = _realm(brokered)
    assert (realm["loginTheme"], realm["emailTheme"]) == ("heartwood", "heartwood")


def test_a_provider_disables_every_required_action(brokered: list[dict[str, Any]]) -> None:
    actions = _realm(brokered)["requiredActions"]
    assert {action["alias"] for action in actions} == _REQUIRED_ACTIONS
    assert all(action["providerId"] == action["alias"] for action in actions)
    assert not [action for action in actions if action["enabled"] or action["defaultAction"]]


def test_a_provider_needs_a_realm_without_verification_mail() -> None:
    result = _run("--values", str(_PROVIDER), "--set", "keycloak.verifyEmail=true")
    assert result.returncode != 0
    assert "keycloak.verifyEmail must be false" in result.stderr


def test_the_console_carries_the_administrators_role_by_an_explicit_scope_mapping(
    brokered: list[dict[str, Any]],
) -> None:
    realm = _realm(brokered)
    (console,) = [c for c in realm["clients"] if c["clientId"] == "heartwood-console"]
    assert console["fullScopeAllowed"] is False
    assert realm["scopeMappings"] == [{"client": "heartwood-console", "roles": [_ROLE]}]


def test_the_realm_and_the_control_service_share_the_longest_sign_in() -> None:
    objects = _render("--values", str(_PROVIDER), "--set", "keycloak.sessionMaxSeconds=7200")
    assert _realm(objects)["ssoSessionMaxLifespan"] == 7200
    assert _control(objects)["identity_provider"]["role_lifetime_seconds"] == 7200
    # Without a provider the realm keeps Keycloak's default.
    assert "ssoSessionMaxLifespan" not in _realm(_render())


@pytest.mark.parametrize(
    ("domains", "matching", "other"),
    [
        ([], ["a@example.test", "b@elsewhere.test"], ["", "\n"]),
        (
            ["example.test", "dept.example.test"],
            ["a@example.test", "A@Dept.Example.Test"],
            ["a@exampleXtest", "a@sub.example.test", "a@example.test.evil", "@example.test"],
        ),
    ],
)
def test_only_addresses_in_the_named_domains_reach_the_control_service(
    domains: list[str], matching: list[str], other: list[str]
) -> None:
    objects = _render(
        "--values",
        str(_PROVIDER),
        "--set-json",
        f"keycloak.identityProvider.emailDomains={json.dumps(domains)}",
    )
    (note,) = [
        m for m in _realm(objects)["identityProviderMappers"] if m["name"] == "provider email"
    ]
    (claim,) = json.loads(note["config"]["claims"])
    assert claim["key"] == "email"
    # Keycloak matches the whole value with Java's String.matches; these patterns read the
    # same in Python.
    pattern = re.compile(claim["value"])
    assert all(pattern.fullmatch(address) for address in matching)
    assert not any(pattern.fullmatch(address) for address in other)


def test_a_provider_without_any_administrator_is_refused() -> None:
    result = _run(
        "--values",
        str(_PROVIDER),
        "--set-json",
        "keycloak.identityProvider.administrators.values=[]",
        "--set-json",
        "keycloak.identityProvider.administratorGroups.values=[]",
        "--set-json",
        "control.administrators=[]",
    )
    assert result.returncode != 0
    assert "keycloak.identityProvider needs an administrator" in result.stderr
    # Named in control.administrators alone suffices.
    assert (
        _run(
            "--values",
            str(_PROVIDER),
            "--set-json",
            "keycloak.identityProvider.administrators.values=[]",
            "--set-json",
            "keycloak.identityProvider.administratorGroups.values=[]",
            "--set-json",
            'control.administrators=["6d1f7c0a-51a4-4d0b-9c1e-0c5a6e2f0001"]',
        ).returncode
        == 0
    )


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
    # Keycloak takes the sign-in time from the provider and forwards a fresh sign-in's
    # max_age, refusing an older auth_time; the claim filter refuses every answer whose
    # identity token has no auth_time, whatever the authorization request carried.
    assert config["passMaxAge"] == "true"
    assert (config["filteredByClaim"], config["claimFilterName"]) == ("true", "auth_time")
    assert config["claimFilterValue"] == "[0-9]{1,10}"
    # A fresh sign-in's max_age is the control service's recent sign-in bound.
    console = json.loads(
        _named(brokered, "ConfigMap", "heartwood-console")["data"]["configuration.json"]
    )
    assert console["identity_provider"] == {"fresh_max_age": 60}
    assert _control(brokered)["recent_sign_in_seconds"] == 60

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
    # A provider outside the cluster uses public authorities alone.
    assert "KC_TRUSTSTORE_PATHS" not in env
    assert "platform-ca" not in {volume["name"] for volume in pod["volumes"]}
    # Keycloak is not admitted to its own Service: the rules are the in-cluster callers
    # and the Gateway's data plane of the public host.
    assert len(_named(brokered, "NetworkPolicy", "keycloak")["spec"]["ingress"]) == 2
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
        "role_lifetime_seconds": 36000,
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
    # The browser reaches each of them with GET alone: the redirector's redirect to the
    # provider, the provider's answer in the query and Keycloak's own redirect.
    assert added == [
        {"path": {"type": "Exact", "value": f"/realms/heartwood/broker/{path}"}, "method": "GET"}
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
        # Keycloak replaces ${...} in the realm file with its environment at import.
        (
            ("--set", "keycloak.identityProvider.clientId=${HEARTWOOD_CONSOLE_CLIENT_SECRET}"),
            "clientId",
        ),
        (("--set", "keycloak.identityProvider.displayName=${HOME}"), "displayName"),
        (
            ("--set-json", 'keycloak.identityProvider.administratorGroups.values=["${HOME}"]'),
            "administratorGroups",
        ),
    ],
)
def test_an_incomplete_provider_is_refused(extra: tuple[str, ...], message: str) -> None:
    result = _run("--values", str(_PROVIDER), *extra)
    assert result.returncode != 0
    assert message in result.stderr


def test_the_cluster_test_values_install_a_synthetic_institution() -> None:
    values = (
        Path(__file__).resolve().parents[2] / "tests" / "cluster" / "values-identity-provider.yaml"
    )
    objects = _render("--values", str(values))
    (provider,) = _realm(objects)["identityProviders"]
    assert provider["alias"] == "synthetic"
    assert provider["config"]["issuer"].endswith("/realms/synthetic-institution")
    assert _control(objects)["identity_provider"]["administrator_role"] == _ROLE


@pytest.mark.parametrize(
    ("name", "option", "value"),
    [
        ("issuer", "--set", "https://login.example.test"),
        ("clientId", "--set", "heartwood"),
        ("clientSecretName", "--set", "sign-in"),
        ("emailDomains", "--set-json", '["example.test"]'),
        ("administrators.values", "--set-json", '["first-admin"]'),
        ("administratorGroups.values", "--set-json", '["admins"]'),
        ("inCluster", "--set", "true"),
    ],
)
def test_provider_values_without_an_alias_are_refused(name: str, option: str, value: str) -> None:
    result = _run(option, f"keycloak.identityProvider.{name}={value}")
    assert result.returncode != 0
    assert f"keycloak.identityProvider.{name} is set without" in result.stderr


def _against_installed(
    tmp_path: Path, installed: str, *extra: str
) -> subprocess.CompletedProcess[str]:
    """Render the realm check of an upgrade against an installed realm file.

    Without a cluster, Helm's lookup finds no ConfigMap, so a copy of the chart calls the
    check with the installed realm file directly.
    """
    chart = tmp_path / "heartwood-platform"
    shutil.copytree(_CHART, chart)
    (chart / "installed-realm.json").write_text(installed, encoding="utf-8")
    (chart / "templates" / "installed-check.yaml").write_text(
        '{{- include "heartwood.importedRealm" (dict "context" . '
        '"installed" (.Files.Get "installed-realm.json")) }}\n',
        encoding="utf-8",
    )
    command = [str(chart) if part == str(_CHART) else part for part in _TEMPLATE]
    return subprocess.run(
        [*command, "--values", str(_CHART / "values-kind.yaml"), *extra],
        capture_output=True,
        text=True,
    )


def test_an_upgrade_that_changes_the_imported_provider_is_refused(tmp_path: Path) -> None:
    local = json.dumps(_realm(_render()))
    brokered = json.dumps(_realm(_render("--values", str(_PROVIDER))))
    # The same settings, and a realm without a provider, pass.
    assert _against_installed(tmp_path / "a", local).returncode == 0
    assert _against_installed(tmp_path / "b", brokered, "--values", str(_PROVIDER)).returncode == 0
    for directory, installed, extra in (
        ("c", local, ("--values", str(_PROVIDER))),
        ("d", brokered, ()),
        (
            "e",
            brokered,
            (
                "--values",
                str(_PROVIDER),
                "--set-json",
                'keycloak.identityProvider.emailDomains=["example.test"]',
            ),
        ),
        ("f", brokered, ("--values", str(_PROVIDER), "--set", "keycloak.sessionMaxSeconds=7200")),
    ):
        result = _against_installed(tmp_path / directory, installed, *extra)
        assert result.returncode != 0, directory
        assert "differs from the one that Keycloak imported" in result.stderr


def test_an_upgrade_that_changes_the_console_host_passes_and_restarts_the_control_service(
    tmp_path: Path,
) -> None:
    installed = _render()
    moved = _render("--set", "console.host=console.moved.example.test")
    # The control service, not the realm import, brings the console client to a new host.
    assert (
        _against_installed(
            tmp_path,
            json.dumps(_realm(installed)),
            "--set",
            "console.host=console.moved.example.test",
        ).returncode
        == 0
    )

    def control(objects: list[dict[str, Any]]) -> tuple[dict[str, Any], str]:
        workload = _named(objects, "StatefulSet", "heartwood-control")
        configuration = json.loads(
            _named(objects, "ConfigMap", "heartwood-control")["data"]["configuration.json"]
        )
        annotations = workload["spec"]["template"]["metadata"]["annotations"]
        return configuration["console"], annotations["checksum/configuration"]

    (before, before_checksum), (after, after_checksum) = control(installed), control(moved)
    assert after == {
        "client_id": "heartwood-console",
        "redirect_uri": "https://console.moved.example.test/oauth/callback",
        "post_logout_redirect_uri": "https://console.moved.example.test/",
    }
    assert before != after
    assert before_checksum != after_checksum


def test_a_provider_in_the_cluster_is_trusted_and_reached_through_the_platform_ca() -> None:
    objects = _render(
        "--values", str(_PROVIDER), "--set", "keycloak.identityProvider.inCluster=true"
    )
    pod = _keycloak(objects)
    env = {variable["name"]: variable.get("value") for variable in pod["containers"][0]["env"]}
    assert env["KC_TRUSTSTORE_PATHS"] == "/opt/keycloak/conf/platform-ca/ca.crt"
    (ca,) = [volume for volume in pod["volumes"] if volume["name"] == "platform-ca"]
    assert ca["configMap"] == {"name": "platform-ca"}
    # Keycloak may call its own Service, as a provider realm in the same Keycloak needs.
    rules = _named(objects, "NetworkPolicy", "keycloak")["spec"]["ingress"]
    keycloak = {"app.kubernetes.io/component": "keycloak"}
    assert [
        rule
        for rule in rules
        if any(
            keycloak.items() <= peer.get("podSelector", {}).get("matchLabels", {}).items()
            for peer in rule["from"]
        )
    ] == [rules[1]]
    assert rules[1]["ports"] == [{"protocol": "TCP", "port": 8443}]


def test_the_upgrade_check_runs_where_the_chart_looks_up_the_installed_realm(
    tmp_path: Path,
) -> None:
    """Render the real template with a simulated lookup of the installed ConfigMap.

    helm template has no cluster, so its lookup finds nothing; the copy replaces the
    lookup call, which must appear exactly once, with the installed ConfigMap.
    """
    brokered = json.dumps(_realm(_render("--values", str(_PROVIDER))))
    chart = tmp_path / "heartwood-platform"
    shutil.copytree(_CHART, chart)
    (chart / "installed-realm.json").write_text(brokered, encoding="utf-8")
    template = chart / "templates" / "keycloak.yaml"
    text = template.read_text(encoding="utf-8")
    call = 'lookup "v1" "ConfigMap" .Release.Namespace "keycloak-realm"'
    assert text.count(call) == 1
    simulated = (
        '(dict "metadata" (dict "labels" (dict "helm.sh/chart" "heartwood-platform-0.0.0")) '
        '"data" (dict "heartwood-realm.json" ($.Files.Get "installed-realm.json")))'
    )
    template.write_text(text.replace(call, simulated), encoding="utf-8")
    command = [str(chart) if part == str(_CHART) else part for part in _TEMPLATE]
    values = ["--values", str(_CHART / "values-kind.yaml"), "--values", str(_PROVIDER)]
    unchanged = subprocess.run([*command, *values], capture_output=True, text=True)
    assert unchanged.returncode == 0, unchanged.stderr
    changed = subprocess.run(
        [*command, *values, "--set", "keycloak.identityProvider.displayName=Another"],
        capture_output=True,
        text=True,
    )
    assert changed.returncode != 0
    assert (
        "differs from the one that Keycloak imported, which Keycloak keeps, in identityProviders"
        in changed.stderr
    )
    assert "comes from the chart heartwood-platform-0.0.0" in changed.stderr
