# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

from __future__ import annotations

import base64
import hashlib
import hmac
import json
from typing import Any

import pytest
from cryptography.hazmat.primitives import serialization
from fakes import AUDIENCE, ISSUER, OPERATOR, SigningKey, TokenReviews
from heartwood_platform.common.tokens import (
    AuthenticationError,
    BrokeredSignIn,
    ConsoleUser,
    Researcher,
    ResearcherTokens,
    ServiceTokens,
)


def _encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


@pytest.fixture
def key() -> SigningKey:
    return SigningKey()


@pytest.fixture
def tokens(key: SigningKey) -> ResearcherTokens:
    return ResearcherTokens(ISSUER, AUDIENCE, key.key_set)


def test_exchanged_token_yields_subject_and_project(
    key: SigningKey, tokens: ResearcherTokens
) -> None:
    assert tokens.verify(key.token()) == Researcher(subject="researcher-1", project="demo")
    assert tokens.verify(key.token(aud=[AUDIENCE])).project == "demo"


def test_a_console_token_names_the_person_and_no_project(key: SigningKey) -> None:
    console = ResearcherTokens(ISSUER, AUDIENCE, key.key_set, console_client="heartwood-console")
    token = key.token(azp="heartwood-console")

    assert console.verify_caller(token) == ConsoleUser(subject="researcher-1")
    assert console.verify_caller(key.token()) == Researcher(subject="researcher-1", project="demo")
    # Services that need a project, and a verifier without a console client, refuse it.
    with pytest.raises(AuthenticationError):
        console.verify(token)
    with pytest.raises(AuthenticationError):
        ResearcherTokens(ISSUER, AUDIENCE, key.key_set).verify_caller(token)
    for changes in ({"aud": "heartwood-data"}, {"typ": "ID"}, {"sub": ""}):
        with pytest.raises(AuthenticationError):
            console.verify_caller(key.token(azp="heartwood-console", **changes))


@pytest.mark.parametrize(
    ("claims", "email", "verified"),
    [
        ({"email": "a@example.invalid", "email_verified": True}, "a@example.invalid", True),
        ({"email": "a@example.invalid", "email_verified": "true"}, "a@example.invalid", False),
        ({"email": "a@example.invalid"}, "a@example.invalid", False),
        ({"email": "", "email_verified": True}, None, True),
        ({"email": 7}, None, False),
    ],
)
def test_a_console_token_carries_its_email_claim_and_whether_it_is_verified(
    key: SigningKey, claims: dict[str, object], email: str | None, verified: bool
) -> None:
    console = ResearcherTokens(ISSUER, AUDIENCE, key.key_set, console_client="heartwood-console")
    caller = console.verify_caller(key.token(azp="heartwood-console", **claims))
    assert caller == ConsoleUser("researcher-1", email=email, email_verified=verified)


_BROKERED = BrokeredSignIn(
    administrator_role="heartwood-administrator", email_claim="provider_email"
)


@pytest.mark.parametrize(
    ("claims", "email", "verified"),
    [
        ({"provider_email": "a@example.invalid"}, "a@example.invalid", True),
        # Keycloak's own claims name an address that a person may have entered.
        ({"email": "a@example.invalid", "email_verified": True}, None, False),
        (
            {"provider_email": "a@example.invalid", "email_verified": False},
            "a@example.invalid",
            True,
        ),
        ({"provider_email": ""}, None, False),
        ({"provider_email": ["a@example.invalid"]}, None, False),
    ],
)
def test_a_brokered_console_token_takes_its_email_from_the_provider_claim(
    key: SigningKey, claims: dict[str, object], email: str | None, verified: bool
) -> None:
    console = ResearcherTokens(
        ISSUER, AUDIENCE, key.key_set, console_client="heartwood-console", brokered=_BROKERED
    )
    caller = console.verify_caller(key.token(azp="heartwood-console", **claims))
    assert caller == ConsoleUser("researcher-1", email=email, email_verified=verified)


@pytest.mark.parametrize(
    ("realm_access", "holds"),
    [
        ({"roles": ["default-roles-heartwood", "heartwood-administrator"]}, True),
        ({"roles": ["default-roles-heartwood"]}, False),
        ({"roles": "heartwood-administrator"}, False),
        (["heartwood-administrator"], False),
        (None, False),
    ],
)
def test_a_brokered_console_token_names_the_administrators_realm_role(
    key: SigningKey, realm_access: object, holds: bool
) -> None:
    console = ResearcherTokens(
        ISSUER, AUDIENCE, key.key_set, console_client="heartwood-console", brokered=_BROKERED
    )
    token = key.token(azp="heartwood-console", realm_access=realm_access)
    caller = console.verify_caller(token)
    assert isinstance(caller, ConsoleUser)
    assert caller.administrator_role is holds


@pytest.mark.parametrize(
    ("iat", "issued_at"), [(1_700_000_000, 1_700_000_000), (1.7e9, 1_700_000_000)]
)
def test_a_brokered_console_token_names_its_issue_time(
    key: SigningKey, iat: object, issued_at: int
) -> None:
    console = ResearcherTokens(
        ISSUER, AUDIENCE, key.key_set, console_client="heartwood-console", brokered=_BROKERED
    )
    caller = console.verify_caller(key.token(azp="heartwood-console", iat=iat))
    assert isinstance(caller, ConsoleUser)
    assert caller.issued_at == issued_at


def test_a_brokered_console_token_without_a_numeric_issue_time_counts_as_oldest(
    key: SigningKey,
) -> None:
    console = ResearcherTokens(
        ISSUER, AUDIENCE, key.key_set, console_client="heartwood-console", brokered=_BROKERED
    )
    with pytest.raises(AuthenticationError):
        console.verify_caller(key.token(azp="heartwood-console", iat=None))
    # A string that the decoding accepts records nothing over a recorded token.
    caller = console.verify_caller(key.token(azp="heartwood-console", iat="1700000000"))
    assert isinstance(caller, ConsoleUser)
    assert caller.issued_at == 0


def test_a_realm_role_grants_nothing_without_an_identity_provider(key: SigningKey) -> None:
    console = ResearcherTokens(ISSUER, AUDIENCE, key.key_set, console_client="heartwood-console")
    token = key.token(azp="heartwood-console", realm_access={"roles": ["heartwood-administrator"]})
    caller = console.verify_caller(token)
    assert isinstance(caller, ConsoleUser)
    assert caller.administrator_role is False


@pytest.mark.parametrize(
    ("auth_time", "expected"),
    [(1_700_000_000, 1_700_000_000), (None, None), ("1700000000", None), (True, None)],
)
def test_a_console_token_carries_the_time_of_the_last_password_entry(
    key: SigningKey, auth_time: object, expected: int | None
) -> None:
    console = ResearcherTokens(ISSUER, AUDIENCE, key.key_set, console_client="heartwood-console")
    caller = console.verify_caller(key.token(azp="heartwood-console", auth_time=auth_time))
    assert isinstance(caller, ConsoleUser)
    assert caller.auth_time == expected


@pytest.mark.parametrize(
    "changes",
    [
        {"iss": "https://other.example.test/realms/heartwood"},
        {"exp": 1},
        {"aud": "heartwood-data"},
        {"aud": [AUDIENCE, "heartwood-data"]},
        {"aud": None},
        {"azp": "heartwood-cli"},
        {"azp": "hw-proj-"},
        {"azp": "hw-proj-demo/../other"},
        {"azp": None},
        {"sub": None},
        {"sub": ""},
        {"typ": "ID"},
        {"typ": None},
        {"iat": None},
        {"kid": "unknown"},
    ],
    ids=lambda changes: ",".join(f"{name}={value}" for name, value in changes.items()),
)
def test_token_with_a_wrong_claim_is_refused(
    key: SigningKey, tokens: ResearcherTokens, changes: dict[str, Any]
) -> None:
    with pytest.raises(AuthenticationError):
        tokens.verify(key.token(**changes))


def test_token_signed_by_another_key_is_refused(tokens: ResearcherTokens) -> None:
    with pytest.raises(AuthenticationError):
        tokens.verify(SigningKey(key_id="other").token(kid="test-key"))


def test_symmetric_and_unsigned_tokens_are_refused(
    key: SigningKey, tokens: ResearcherTokens
) -> None:
    # A token signed with HMAC under the public key, which a verifier that trusted the
    # token's own algorithm would accept.
    public = key.private.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    header, payload, _ = key.token().split(".")
    header = _encode(json.dumps({"alg": "HS256", "typ": "JWT", "kid": key.key_id}).encode())
    signature = hmac.new(public, f"{header}.{payload}".encode(), hashlib.sha256).digest()

    for forged in (
        f"{header}.{payload}.{_encode(signature)}",
        key.token(algorithm="none", key=None),
        "not-a-token",
    ):
        with pytest.raises(AuthenticationError):
            tokens.verify(forged)


def test_keys_are_fetched_once_and_unknown_keys_do_not_flood_the_issuer(key: SigningKey) -> None:
    now = [0.0]
    tokens = ResearcherTokens(ISSUER, AUDIENCE, key.key_set, clock=lambda: now[0])

    tokens.verify(key.token())
    tokens.verify(key.token())
    for _ in range(5):
        with pytest.raises(AuthenticationError):
            tokens.verify(key.token(kid="unknown"))
    assert key.fetches == 1

    now[0] = 31.0
    with pytest.raises(AuthenticationError):
        tokens.verify(key.token(kid="unknown"))
    assert key.fetches == 2


def test_rotated_key_is_fetched(key: SigningKey) -> None:
    now = [0.0]
    tokens = ResearcherTokens(ISSUER, AUDIENCE, lambda: current.key_set(), clock=lambda: now[0])
    current = key
    tokens.verify(key.token())

    current = SigningKey(key_id="rotated")
    now[0] = 31.0

    assert tokens.verify(current.token()).subject == "researcher-1"


def test_retired_cached_key_is_refused_after_refresh(key: SigningKey) -> None:
    now = [0.0]
    current = key
    tokens = ResearcherTokens(ISSUER, AUDIENCE, lambda: current.key_set(), clock=lambda: now[0])
    token = key.token()
    assert tokens.verify(token).project == "demo"

    current = SigningKey(key_id="rotated")
    now[0] = 30.0
    with pytest.raises(AuthenticationError, match="unknown signing key"):
        tokens.verify(token)

    assert tokens.verify(current.token()).project == "demo"
    assert current.fetches == 1


def test_listed_service_account_is_accepted() -> None:
    reviews = TokenReviews()
    services = ServiceTokens(reviews.review, AUDIENCE, frozenset({OPERATOR}))

    assert services.verify("operator-token") == OPERATOR


@pytest.mark.parametrize(
    "status",
    [
        {"authenticated": False},
        {"authenticated": True, "audiences": ["heartwood-data"], "user": {"username": OPERATOR}},
        {"authenticated": True, "audiences": [AUDIENCE], "user": {"username": OPERATOR + "-other"}},
        {"authenticated": True, "audiences": [AUDIENCE]},
        {"audiences": [AUDIENCE], "user": {"username": OPERATOR}},
        {},
    ],
)
def test_other_service_account_tokens_are_refused(status: dict[str, Any]) -> None:
    services = ServiceTokens(lambda _token, _audience: status, AUDIENCE, frozenset({OPERATOR}))

    with pytest.raises(AuthenticationError):
        services.verify("token")


@pytest.mark.parametrize("warm_cache", [False, True], ids=["first-fetch", "stale-cache"])
def test_failed_key_fetch_is_retried_by_the_next_token(key: SigningKey, warm_cache: bool) -> None:
    now = [0.0]
    failing = [False]

    def fetch() -> dict[str, Any]:
        if failing[0]:
            raise ConnectionError
        return key.key_set()

    tokens = ResearcherTokens(ISSUER, AUDIENCE, fetch, clock=lambda: now[0])
    if warm_cache:
        tokens.verify(key.token())
        now[0] = 30.0

    failing[0] = True
    with pytest.raises(ConnectionError):
        tokens.verify(key.token())

    failing[0] = False
    assert tokens.verify(key.token()).project == "demo"
