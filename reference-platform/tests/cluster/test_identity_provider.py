# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""Sign-in through an identity provider, with a synthetic institution in the same Keycloak.

The installation names the provider of values-identity-provider.yaml. The test creates
that provider as the realm synthetic-institution of the platform's Keycloak, through the
admin API with a temporary administrator client that ``kc.sh bootstrap-admin`` creates in
the realm master, and removes the realm, the accounts that the sign-ins created and the
client afterwards. The browser is curl with a cookie jar in a probe pod; it reaches the
realm heartwood at the issuer, through the Gateway when keycloak.url is set, and the
synthetic realm at Keycloak's in-cluster address. On an installation without a provider
every test is skipped.
"""

from __future__ import annotations

import base64
import hashlib
import html
import json
import re
import secrets
import subprocess
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit

import pytest
from identity import (
    CONTROL,
    KEYCLOAK,
    PLATFORM,
    SESSIONS,
    claims,
    console_redirect,
    curl,
    exchange,
    issuer,
    probe,
    request,
    secret,
    token_request,
)
from kube import Cluster

INSTITUTION = "synthetic-institution"
ROLE = "heartwood-administrator"
DOMAIN = "institution.example"


@dataclass(frozen=True)
class Provider:
    """The identity provider that the installed realm names, and the platform's issuer."""

    alias: str
    config: dict[str, str]
    issuer: str

    @property
    def keycloak(self) -> str:
        """Keycloak's address as the browser reaches the realm heartwood."""
        return self.issuer.removesuffix("/realms/heartwood")


@dataclass
class Institution:
    """The synthetic institution's accounts: user name to password."""

    passwords: dict[str, str] = field(default_factory=dict, repr=False)


def _realm_file(cluster: Cluster) -> dict[str, Any]:
    result = cluster.kubectl(
        "get", f"--namespace={PLATFORM}", "configmap", "keycloak-realm", "--output=json"
    )
    assert result.returncode == 0, result.stderr
    realm: dict[str, Any] = json.loads(json.loads(result.stdout)["data"]["heartwood-realm.json"])
    return realm


def _client_secret_name(cluster: Cluster) -> str:
    """The operator's Secret with the provider's client secret, which Keycloak mounts."""
    result = cluster.kubectl(
        "get", f"--namespace={PLATFORM}", "deployment", "keycloak", "--output=json"
    )
    assert result.returncode == 0, result.stderr
    volumes = json.loads(result.stdout)["spec"]["template"]["spec"]["volumes"]
    (vault,) = [volume for volume in volumes if volume["name"] == "vault"]
    name = vault["secret"]["secretName"]
    assert isinstance(name, str)
    return name


@pytest.fixture(scope="module")
def provider(cluster: Cluster) -> Provider:
    providers = _realm_file(cluster).get("identityProviders") or []
    if not providers:
        pytest.skip("the installation has no identity provider")
    (found,) = providers
    return Provider(found["alias"], found["config"], issuer(cluster))


@pytest.fixture(scope="module")
def pod(cluster: Cluster, probe_image: str, provider: Provider) -> Iterator[str]:  # noqa: ARG001
    # provider comes first, so an installation without one starts no probe pod.
    with probe(cluster, "hw-identity-provider-probe", probe_image) as name:
        yield name


@pytest.fixture(scope="module")
def administrator(cluster: Cluster, pod: str) -> Iterator[Callable[[], str]]:
    """A temporary administrator client of the realm master; yields a token source."""
    client_id = f"hw-test-admin-{secrets.token_hex(4)}"
    client_secret = secrets.token_hex(32)

    def token() -> str:
        status, issued = token_request(
            cluster,
            pod,
            {"grant_type": "client_credentials"},
            basic=(client_id, client_secret),
            realm_endpoint=f"{KEYCLOAK}/realms/master/protocol/openid-connect/token",
        )
        assert status == 200, issued.get("error")
        value = issued["access_token"]
        assert isinstance(value, str)
        return value

    created = cluster.kubectl(
        "exec",
        "--stdin",
        f"--namespace={PLATFORM}",
        "deployment/keycloak",
        "--",
        "sh",
        "-c",
        "read -r SECRET && export SECRET JAVA_OPTS_KC_HEAP=-Xmx256m KC_HTTP_MANAGEMENT_PORT=9001"
        " && /opt/keycloak/bin/kc.sh bootstrap-admin service"
        f" --client-id {client_id} --client-secret:env SECRET --no-prompt",
        text_input=f"{client_secret}\n",
    )
    assert created.returncode == 0, (created.stdout + created.stderr)[-500:]
    try:
        yield token
    finally:
        clients = f"{KEYCLOAK}/admin/realms/master/clients"
        status, found = request(cluster, pod, "GET", f"{clients}?clientId={client_id}", token())
        assert status == 200, found
        (client,) = found
        status, answer = request(cluster, pod, "DELETE", f"{clients}/{client['id']}", token())
        assert status == 204, answer


@pytest.fixture(scope="module")
def institution(
    cluster: Cluster, pod: str, provider: Provider, administrator: Callable[[], str]
) -> Iterator[Institution]:
    """The synthetic realm with a named administrator, a group member and a newcomer."""
    accounts = Institution(
        {
            name: secrets.token_urlsafe(18)
            for name in ("institution-admin", "group-admin", "newcomer")
        }
    )
    client_secret = secret(cluster, PLATFORM, _client_secret_name(cluster), "client-secret")
    users = [
        {
            "username": name,
            "enabled": True,
            "email": f"{name}@{DOMAIN}",
            "emailVerified": True,
            "firstName": "Synthetic",
            "lastName": "Person",
            "credentials": [{"type": "password", "value": password, "temporary": False}],
            "groups": ["/heartwood-admins"] if name == "group-admin" else [],
        }
        for name, password in accounts.passwords.items()
    ]
    groups_claim = {
        "name": "groups",
        "protocol": "openid-connect",
        "protocolMapper": "oidc-group-membership-mapper",
        "config": {
            "claim.name": "groups",
            "full.path": "false",
            "userinfo.token.claim": "true",
            "id.token.claim": "false",
            "access.token.claim": "false",
        },
    }
    realm = {
        "realm": INSTITUTION,
        "enabled": True,
        "groups": [{"name": "heartwood-admins"}],
        "users": users,
        "clients": [
            {
                "clientId": provider.config["clientId"],
                "secret": client_secret,
                "publicClient": False,
                "standardFlowEnabled": True,
                "directAccessGrantsEnabled": False,
                "redirectUris": [
                    f"{provider.keycloak}/realms/heartwood/broker/{provider.alias}/endpoint"
                ],
                "attributes": {"pkce.code.challenge.method": "S256"},
                "protocolMappers": [groups_claim],
            }
        ],
    }
    # A run that stopped before its cleanup leaves the realm and the accounts behind.
    _remove(cluster, pod, administrator, accounts)
    status, answer = request(
        cluster, pod, "POST", f"{KEYCLOAK}/admin/realms", administrator(), realm
    )
    assert status == 201, answer
    try:
        yield accounts
    finally:
        _remove(cluster, pod, administrator, accounts)


def _remove(
    cluster: Cluster, pod: str, administrator: Callable[[], str], accounts: Institution
) -> None:
    """Delete the synthetic realm and the accounts that its sign-ins created, if present."""
    heartwood = f"{KEYCLOAK}/admin/realms/heartwood/users"
    for name in accounts.passwords:
        status, found = request(
            cluster, pod, "GET", f"{heartwood}?username={name}&exact=true", administrator()
        )
        assert status == 200, found
        for user in found:
            status, answer = request(
                cluster, pod, "DELETE", f"{heartwood}/{user['id']}", administrator()
            )
            assert status == 204, answer
    status, answer = request(
        cluster, pod, "DELETE", f"{KEYCLOAK}/admin/realms/{INSTITUTION}", administrator()
    )
    assert status in {204, 404}, answer


@dataclass
class Browsed:
    """Where a browser went: each status and URL without query, and the pages it stopped at."""

    visited: list[tuple[int, str]]
    pages: list[str]
    # The URL at which the browser stopped following, such as the console's redirect URI.
    last: str


def _in_cluster(url: str) -> str:
    """The synthetic realm's address in the cluster, which the public route does not serve.

    With a keycloak.url, Keycloak names that host in the synthetic realm's forms too.
    """
    parts = urlsplit(url)
    if not parts.path.startswith(f"/realms/{INSTITUTION}/"):
        return url
    return urljoin(KEYCLOAK, parts.path + (f"?{parts.query}" if parts.query else ""))


def _browse(
    cluster: Cluster,
    pod: str,
    institution: Institution,
    username: str,
    url: str,
    jar: str,
    *,
    stop: str,
) -> Browsed:
    """Follow redirects as a browser would until a URL starts with ``stop``.

    The browser enters the password at the institution's login form and grants the
    consent that a device sign-in asks for.
    """
    visited: list[tuple[int, str]] = []
    pages: list[str] = []
    form: dict[str, str] | None = None
    for _ in range(25):
        if url.startswith(stop):
            return Browsed(visited, pages, url)
        url = _in_cluster(url)
        output = curl(
            cluster,
            pod,
            "--cookie",
            jar,
            "--cookie-jar",
            jar,
            "--write-out",
            "\n%{http_code} %{redirect_url}",
            *(["--data", "@-"] if form is not None else []),
            url,
            text_input=urlencode(form) if form is not None else "",
        )
        form = None
        body, _, last = output.rpartition("\n")
        status_text, _, location = last.partition(" ")
        visited.append((int(status_text), url.partition("?")[0]))
        if location:
            url = urljoin(url, location)
            continue
        pages.append(body)
        login = re.search(r'<form[^>]*id="kc-form-login"[^>]*action="([^"]+)"', body)
        consent = re.search(r'<form[^>]*action="([^"]*login-actions/consent[^"]*)"', body)
        if login is not None and f"/realms/{INSTITUTION}/" in url:
            url = urljoin(url, html.unescape(login.group(1)))
            form = {"username": username, "password": institution.passwords[username]}
        elif consent is not None:
            fields = dict(re.findall(r'<input type="hidden" name="([^"]+)" value="([^"]*)"', body))
            url = urljoin(url, html.unescape(consent.group(1)))
            form = {**fields, "accept": "Yes"}
        else:
            return Browsed(visited, pages, url)
    raise AssertionError(f"the browser did not reach {stop}")


@dataclass
class SignIn:
    """A browser's sign-in at the console client: where it went and the client's tokens."""

    browsed: Browsed
    # Tokens stay out of the representation, which pytest prints with a failed assertion.
    tokens: dict[str, Any] | None = field(repr=False)
    jar: str


def _sign_in(
    cluster: Cluster,
    pod: str,
    provider: Provider,
    institution: Institution,
    username: str,
    *,
    jar: str | None = None,
    extra: dict[str, str] | None = None,
) -> SignIn:
    """Sign in at the console client through the provider, as a browser would.

    The browser stops at the console's redirect URI, whose code the console's client
    redeems.
    """
    jar = jar or f"/scratch/{secrets.token_hex(8)}.cookies"
    redirect_uri = console_redirect(cluster)
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
    query = {
        "response_type": "code",
        "client_id": "heartwood-console",
        "redirect_uri": redirect_uri,
        "scope": "openid",
        "state": secrets.token_urlsafe(16),
        "code_challenge": challenge.rstrip(b"=").decode(),
        "code_challenge_method": "S256",
        **(extra or {}),
    }
    url = f"{provider.issuer}/protocol/openid-connect/auth?{urlencode(query)}"
    browsed = _browse(cluster, pod, institution, username, url, jar, stop=redirect_uri)
    if not browsed.last.startswith(redirect_uri):
        return SignIn(browsed, None, jar)
    code = parse_qs(urlsplit(browsed.last).query)["code"][0]
    client_secret = secret(cluster, PLATFORM, "heartwood-console-keycloak", "client-secret")
    status, tokens = token_request(
        cluster,
        pod,
        {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": redirect_uri,
            "client_id": "heartwood-console",
            "client_secret": client_secret,
            "code_verifier": verifier,
        },
    )
    assert status == 200, tokens.get("error")
    return SignIn(browsed, tokens, jar)


def _control_token(cluster: Cluster, pod: str, access_token: str) -> str:
    """Exchange a console or command line token for the control service, as the console does."""
    status, answer = exchange(
        cluster,
        pod,
        client_id="heartwood-console",
        client_secret=secret(cluster, PLATFORM, "heartwood-console-keycloak", "client-secret"),
        subject_token=access_token,
        service="control",
        audience="heartwood-control",
    )
    assert status == 200, answer.get("error_description")
    token = answer["access_token"]
    assert isinstance(token, str)
    return token


def _signed_in_token(
    cluster: Cluster, pod: str, provider: Provider, institution: Institution, username: str
) -> str:
    """Sign in in a new browser and return the control service's token."""
    signed_in = _sign_in(cluster, pod, provider, institution, username)
    _forget(cluster, pod, signed_in.jar)
    assert signed_in.tokens is not None, signed_in.browsed.visited
    return _control_token(cluster, pod, signed_in.tokens["access_token"])


def _forget(cluster: Cluster, pod: str, jar: str) -> None:
    cluster.kubectl("exec", f"--namespace={SESSIONS}", pod, "--", "rm", "-f", jar)


def _roles(token: str) -> list[str]:
    roles = (claims(token).get("realm_access") or {}).get("roles", [])
    assert isinstance(roles, list)
    return roles


def test_keycloak_imported_the_provider_and_disabled_every_other_sign_in(
    cluster: Cluster, pod: str, provider: Provider, administrator: Callable[[], str]
) -> None:
    realm = f"{KEYCLOAK}/admin/realms/heartwood"
    status, found = request(
        cluster,
        pod,
        "GET",
        f"{realm}/identity-provider/instances/{provider.alias}",
        administrator(),
    )
    assert status == 200, found
    assert found["config"]["issuer"] == f"{provider.keycloak}/realms/{INSTITUTION}", (
        "values-identity-provider.yaml names the synthetic realm under Keycloak's issuer"
    )
    status, settings = request(cluster, pod, "GET", realm, administrator())
    assert status == 200, settings
    assert settings["browserFlow"] == "heartwood browser"
    status, actions = request(
        cluster, pod, "GET", f"{realm}/authentication/required-actions", administrator()
    )
    assert status == 200, actions
    assert actions
    assert not [action["alias"] for action in actions if action["enabled"]]


def test_the_provider_grants_the_role_and_releases_the_address(
    cluster: Cluster, pod: str, provider: Provider, institution: Institution
) -> None:
    for name, holds in (("institution-admin", True), ("group-admin", True), ("newcomer", False)):
        token = _signed_in_token(cluster, pod, provider, institution, name)
        found = claims(token)
        assert found["iss"] == provider.issuer
        assert found["provider_email"] == f"{name}@{DOMAIN}"
        roles = _roles(token)
        assert (ROLE in roles) is holds, name
        # The control service acts on the role: the journal is for administrators alone.
        journal = request(cluster, pod, "GET", f"{CONTROL}/v1/journal", token)[0]
        assert journal == (200 if holds else 403), name


def test_a_former_group_member_loses_the_role_at_the_next_sign_in(
    cluster: Cluster,
    pod: str,
    provider: Provider,
    institution: Institution,
    administrator: Callable[[], str],
) -> None:
    token = _signed_in_token(cluster, pod, provider, institution, "group-admin")
    roles = _roles(token)
    assert ROLE in roles
    users = f"{KEYCLOAK}/admin/realms/{INSTITUTION}/users"
    status, found = request(
        cluster, pod, "GET", f"{users}?username=group-admin&exact=true", administrator()
    )
    assert status == 200, found
    (user,) = found
    status, groups = request(
        cluster, pod, "GET", f"{KEYCLOAK}/admin/realms/{INSTITUTION}/groups", administrator()
    )
    assert status == 200, groups
    (group,) = [item for item in groups if item["name"] == "heartwood-admins"]
    membership = f"{users}/{user['id']}/groups/{group['id']}"
    status, answer = request(cluster, pod, "DELETE", membership, administrator())
    assert status == 204, answer
    try:
        later = _signed_in_token(cluster, pod, provider, institution, "group-admin")
        holds = ROLE in _roles(later)
        assert not holds, "the token after the removal from the group names the role"
        journal = request(cluster, pod, "GET", f"{CONTROL}/v1/journal", later)[0]
        assert journal == 403
    finally:
        status, answer = request(cluster, pod, "PUT", membership, administrator())
        assert status == 204, answer


def test_a_person_without_a_project_sees_none_and_holds_no_role(
    cluster: Cluster, pod: str, provider: Provider, institution: Institution
) -> None:
    token = _signed_in_token(cluster, pod, provider, institution, "newcomer")
    status, answer = request(cluster, pod, "GET", f"{CONTROL}/v1/projects", token)
    assert status == 200, answer
    assert answer["projects"] == []
    status, answer = request(cluster, pod, "GET", f"{CONTROL}/v1/requests", token)
    assert (status, answer) == (200, {"requests": []})
    journal = request(cluster, pod, "GET", f"{CONTROL}/v1/journal", token)[0]
    assert journal == 403


@pytest.mark.parametrize(
    "action",
    [
        "UPDATE_PASSWORD",
        "UPDATE_PROFILE",
        "UPDATE_EMAIL",
        "CONFIGURE_TOTP",
        "CONFIGURE_RECOVERY_AUTHN_CODES",
        "webauthn-register",
        "webauthn-register-passwordless",
        "delete_credential",
        "delete_account",
        "VERIFY_PROFILE",
        "TERMS_AND_CONDITIONS",
        "update_user_locale",
        "idp_link",
    ],
)
def test_a_password_or_profile_action_shows_no_form(
    cluster: Cluster, pod: str, provider: Provider, institution: Institution, action: str
) -> None:
    first = _sign_in(cluster, pod, provider, institution, "newcomer")
    try:
        # Within the live Keycloak session, an enabled action would show its form at once.
        asked = _sign_in(
            cluster,
            pod,
            provider,
            institution,
            "newcomer",
            jar=first.jar,
            extra={"kc_action": f"idp_link:{provider.alias}" if action == "idp_link" else action},
        )
    finally:
        _forget(cluster, pod, first.jar)
    assert asked.tokens is not None, asked.browsed.visited
    assert asked.browsed.pages == []
    assert not [url for _, url in asked.browsed.visited if "required-action" in url]
    assert parse_qs(urlsplit(asked.browsed.last).query)["kc_action_status"] == ["error"]


# Rewrites the curl cookie jar "$1" without the realm heartwood's cookies. A cookie line has
# seven tab-separated fields, and the third is the cookie's path. The script fails when the
# jar held no identity cookie of the realm heartwood or keeps none of the realm
# synthetic-institution.
_DROP_COOKIES_OF_THE_PLATFORM_REALM = f"""
awk -F '\\t' '
NF == 7 && $3 == "/realms/heartwood/" && $6 == "KEYCLOAK_IDENTITY" {{ dropped = 1 }}
NF == 7 && index($3, "/realms/heartwood/") == 1 {{ next }}
NF == 7 && $3 == "/realms/{INSTITUTION}/" && $6 == "KEYCLOAK_IDENTITY" {{ kept = 1 }}
{{ print }}
END {{
    if (!dropped) print "the jar holds no identity cookie of the realm heartwood" > "/dev/stderr"
    if (!kept) print "the jar holds no identity cookie of the realm {INSTITUTION}" > "/dev/stderr"
    exit !(dropped && kept)
}}' "$1" > "$1.kept"
status=$?
mv -f "$1.kept" "$1" && exit "$status"
"""


def _drop_cookies_of_the_platform_realm(cluster: Cluster, pod: str, jar: str) -> None:
    """Remove the realm heartwood's cookies from a jar, keeping the institution's session.

    The probe rewrites the jar itself, so no cookie crosses ``kubectl exec``, whose standard
    input can arrive incomplete without an error.
    """
    result = cluster.kubectl(
        "exec",
        f"--namespace={SESSIONS}",
        pod,
        "--",
        "sh",
        "-c",
        _DROP_COOKIES_OF_THE_PLATFORM_REALM,
        "sh",
        jar,
    )
    assert result.returncode == 0, result.stderr


def test_a_new_keycloak_session_keeps_the_providers_authentication_time(
    cluster: Cluster, pod: str, provider: Provider, institution: Institution
) -> None:
    first = _sign_in(cluster, pod, provider, institution, "newcomer")
    try:
        assert first.tokens is not None, first.browsed.visited
        before = claims(_control_token(cluster, pod, first.tokens["access_token"]))
        time.sleep(2)
        # A new Keycloak session that the institution's live session signs in without a
        # password, and without max_age or prompt.
        _drop_cookies_of_the_platform_realm(cluster, pod, first.jar)
        again = _sign_in(cluster, pod, provider, institution, "newcomer", jar=first.jar)
    finally:
        _forget(cluster, pod, first.jar)
    assert again.tokens is not None, again.browsed.visited
    after = claims(_control_token(cluster, pod, again.tokens["access_token"]))
    assert after["auth_time"] == before["auth_time"], again.browsed.visited
    assert after["iat"] > before["iat"]


def test_an_answer_without_an_authentication_time_is_refused(
    cluster: Cluster,
    pod: str,
    provider: Provider,
    institution: Institution,
    administrator: Callable[[], str],
) -> None:
    realm = f"{KEYCLOAK}/admin/realms/{INSTITUTION}"
    status, clients = request(
        cluster,
        pod,
        "GET",
        f"{realm}/clients?clientId={provider.config['clientId']}",
        administrator(),
    )
    assert status == 200, clients
    (client,) = clients
    status, scopes = request(cluster, pod, "GET", f"{realm}/client-scopes", administrator())
    assert status == 200, scopes
    (basic,) = [scope for scope in scopes if scope["name"] == "basic"]
    # The scope basic puts auth_time into the synthetic realm's identity tokens.
    default = f"{realm}/clients/{client['id']}/default-client-scopes/{basic['id']}"
    status, answer = request(cluster, pod, "DELETE", default, administrator())
    assert status == 204, answer
    try:
        refused = _sign_in(cluster, pod, provider, institution, "newcomer")
        _forget(cluster, pod, refused.jar)
    finally:
        status, answer = request(cluster, pod, "PUT", default, administrator())
        assert status == 204, answer
    issued = refused.tokens is not None
    assert not issued, "the refused sign-in issued tokens"
    assert refused.browsed.visited[-1][1].endswith(
        f"/realms/heartwood/broker/{provider.alias}/endpoint"
    )


def test_a_fresh_sign_in_asks_the_provider_for_the_password_again(
    cluster: Cluster, pod: str, provider: Provider, institution: Institution
) -> None:
    first = _sign_in(cluster, pod, provider, institution, "institution-admin")
    try:
        assert first.tokens is not None
        before = claims(_control_token(cluster, pod, first.tokens["access_token"]))["auth_time"]
        # The provider's authentication times count in seconds.
        time.sleep(1.5)
        fresh = _sign_in(
            cluster,
            pod,
            provider,
            institution,
            "institution-admin",
            jar=first.jar,
            extra={"prompt": "login", "max_age": "60"},
        )
    finally:
        _forget(cluster, pod, first.jar)
    assert fresh.tokens is not None, fresh.browsed.visited
    # The institution's login form came again, within the live sessions.
    assert any(
        url.endswith("/login-actions/authenticate") and f"/realms/{INSTITUTION}/" in url
        for _, url in fresh.browsed.visited
    )
    # A new authentication at the provider, whose time Keycloak takes.
    after = claims(_control_token(cluster, pod, fresh.tokens["access_token"]))["auth_time"]
    assert after > before


def test_a_device_sign_in_goes_through_the_provider(
    cluster: Cluster, pod: str, institution: Institution
) -> None:
    status, grant = token_request(
        cluster,
        pod,
        {"client_id": "heartwood-cli", "scope": "openid svc-console"},
        endpoint="auth/device",
    )
    assert status == 200, grant.get("error")
    jar = f"/scratch/{secrets.token_hex(8)}.cookies"
    try:
        browsed = _browse(
            cluster,
            pod,
            institution,
            "institution-admin",
            grant["verification_uri_complete"],
            jar,
            stop="never",
        )
    finally:
        _forget(cluster, pod, jar)
    assert any(f"/realms/{INSTITUTION}/" in url for _, url in browsed.visited)
    status, tokens = token_request(
        cluster,
        pod,
        {
            "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
            "device_code": grant["device_code"],
            "client_id": "heartwood-cli",
        },
    )
    assert status == 200, tokens.get("error")
    token = _control_token(cluster, pod, tokens["access_token"])
    email = claims(token)["provider_email"]
    assert email == f"institution-admin@{DOMAIN}"
    roles = _roles(token)
    assert ROLE in roles


def test_the_route_serves_the_broker_paths_of_a_sign_in(
    cluster: Cluster, pod: str, provider: Provider, institution: Institution
) -> None:
    if urlsplit(provider.keycloak).hostname == urlsplit(KEYCLOAK).hostname:
        pytest.skip("the installation has no keycloak.url, so no route serves Keycloak")
    signed_in = _sign_in(cluster, pod, provider, institution, "newcomer")
    _forget(cluster, pod, signed_in.jar)
    assert signed_in.tokens is not None, signed_in.browsed.visited
    broker = f"{provider.keycloak}/realms/heartwood/broker/"
    paths = {
        url.removeprefix(broker) for _, url in signed_in.browsed.visited if url.startswith(broker)
    }
    assert paths >= {f"{provider.alias}/login", f"{provider.alias}/endpoint"}
    # The broker's other paths have no route.
    status = curl(
        cluster,
        pod,
        "--output",
        "/dev/null",
        "--write-out",
        "%{http_code}",
        f"{broker}{provider.alias}/token",
    )
    assert status == "404"


def test_an_upgrade_that_changes_the_provider_is_refused(
    cluster: Cluster, provider: Provider
) -> None:
    """Keycloak keeps the imported realm, so the chart refuses a changed provider."""
    chart = Path(__file__).resolve().parents[2] / "chart" / "heartwood-platform"
    result = subprocess.run(
        [
            "helm",
            "--kube-context",
            cluster.context,
            "--namespace",
            PLATFORM,
            "upgrade",
            "heartwood-platform",
            str(chart),
            "--reuse-values",
            "--set",
            f"keycloak.identityProvider.displayName={provider.alias} changed",
        ],
        capture_output=True,
        text=True,
        timeout=300,
    )
    assert result.returncode != 0
    assert "differs from the one that Keycloak imported" in result.stderr, result.stderr[-500:]
