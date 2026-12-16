# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""Sign-in at an institution's identity provider: the administrator role and the email address."""

from __future__ import annotations

import logging
import time
from datetime import timedelta
from pathlib import Path

import pytest
from heartwood_platform.common.tokens import BrokeredSignIn, ConsoleUser
from heartwood_platform.control.__main__ import ProjectSettings, _record_role, load_registry
from heartwood_platform.control.registry import Project, Registry
from test_control_app import _ALICE, _NOW, Platform
from test_requests import _ALLOCATION, _PROJECT, _decide, _offered, _propose, _request

_ROLE = "heartwood-administrator"
_BROKERED = BrokeredSignIn(administrator_role=_ROLE, email_claim="provider_email")
_OWNER = "0b9f5d1e-7c64-4f0e-9d53-6f6f3f0f1a31"
_NEWCOMER = "0b9f5d1e-7c64-4f0e-9d53-6f6f3f0f1a32"
_GROUP_ADMIN = "0b9f5d1e-7c64-4f0e-9d53-6f6f3f0f1a33"
_NAMED_ADMIN = "0b9f5d1e-7c64-4f0e-9d53-6f6f3f0f1a34"
_ADDRESS = "newcomer@example.invalid"


def _platform(directory: Path, brokered: BrokeredSignIn | None = _BROKERED) -> Platform:
    platform = Platform(directory, brokered=brokered)
    platform.registry.synchronize(
        [Project("demo", "grant-demo", "policy-1", frozenset({_ALICE}), frozenset({_OWNER}))]
    )
    platform.registry.set_administrators([_NAMED_ADMIN])
    return platform


@pytest.fixture
def platform(tmp_path: Path) -> Platform:
    return _platform(tmp_path)


def _role(holds: bool) -> dict[str, object]:
    roles = ["default-roles-heartwood", _ROLE] if holds else ["default-roles-heartwood"]
    return {"realm_access": {"roles": roles}}


def _journal(platform: Platform, subject: str, *, holds: bool, **claims: object) -> int:
    return platform.client.get(
        "/v1/journal", headers=platform.console(subject, **_role(holds), **claims)
    ).status_code


def test_the_realm_role_grants_the_administrator_role_until_a_token_without_it(
    platform: Platform,
) -> None:
    now = int(time.time())
    assert _journal(platform, _GROUP_ADMIN, holds=False, iat=now - 30) == 403
    assert _journal(platform, _GROUP_ADMIN, holds=True, iat=now - 20) == 200
    with platform.registry.change() as state:
        assert state.administrators() == sorted({_GROUP_ADMIN, _NAMED_ADMIN})
    # The next sign-in after the membership ended gives tokens without the role.
    assert _journal(platform, _GROUP_ADMIN, holds=False, iat=now - 10) == 403
    with platform.registry.change() as state:
        assert state.administrators() == [_NAMED_ADMIN]
        assert not state.is_administrator(_GROUP_ADMIN)


def test_an_administrator_named_in_the_values_keeps_the_role_without_the_realm_role(
    platform: Platform,
) -> None:
    assert _journal(platform, _NAMED_ADMIN, holds=False) == 200
    assert _journal(platform, _NAMED_ADMIN, holds=True) == 200
    assert _journal(platform, _NAMED_ADMIN, holds=False) == 200


def test_the_realm_role_grants_nothing_without_an_identity_provider(tmp_path: Path) -> None:
    platform = _platform(tmp_path, brokered=None)
    assert _journal(platform, _GROUP_ADMIN, holds=True) == 403
    with platform.registry.change() as state:
        assert state.administrators() == [_NAMED_ADMIN]


def test_a_project_token_records_no_role(platform: Platform) -> None:
    token = platform.key.token(sub=_ALICE, azp="hw-proj-demo", **_role(True))
    answer = platform.client.get("/v1/launch-context", headers={"Authorization": f"Bearer {token}"})
    assert answer.status_code == 404, answer.text
    with platform.registry.change() as state:
        assert not state.is_administrator(_ALICE)


def test_requests_for_administrators_reach_an_administrator_of_the_realm_role(
    platform: Platform,
) -> None:
    platform.registry.set_administrators([])
    owner = platform.console(_OWNER)
    assert "allocation.request" not in _offered(platform, owner)
    # Once a member of the provider's group signed in, the administrators decide.
    assert _journal(platform, _GROUP_ADMIN, holds=True) == 200
    assert _offered(platform, owner)["allocation.request"] == "administrator"
    waiting = _request(platform, owner, _ALLOCATION)
    decided = platform.client.post(
        f"/v1/requests/{waiting['request']}/decision",
        json={"decision": "approve"},
        headers=platform.console(_GROUP_ADMIN, **_role(True)),
    )
    assert decided.status_code == 200, decided.text
    assert decided.json()["state"] == "applied"


def test_a_former_group_member_decides_nothing(platform: Platform) -> None:
    assert _journal(platform, _GROUP_ADMIN, holds=True) == 200
    waiting = _request(platform, platform.console(_OWNER), _ALLOCATION)
    assert _journal(platform, _GROUP_ADMIN, holds=False) == 403
    refused = _decide(platform, _GROUP_ADMIN, waiting["request"], "approve")
    assert refused.status_code == 403


def test_a_person_without_invitation_or_role_sees_nothing_and_only_redeems(
    platform: Platform,
) -> None:
    newcomer = platform.console(_NEWCOMER, provider_email=_ADDRESS, **_role(False))
    projects = platform.client.get("/v1/projects", headers=newcomer)
    assert projects.status_code == 200
    assert projects.json()["projects"] == []
    administration = platform.client.get("/v1/administration", headers=newcomer)
    assert administration.status_code == 200
    assert administration.json()["projects"] == []
    assert platform.client.get("/v1/requests", headers=newcomer).json()["requests"] == []
    assert platform.client.get("/v1/journal", headers=newcomer).status_code == 403
    assert _offered(platform, newcomer) == {}
    assert _propose(platform, newcomer, _PROJECT).status_code == 403
    for operation in (
        {"kind": "session.launch", "project": "demo"},
        {"kind": "project.create", "project": "fresh"}
        | {"billing_attribution_ref": "grant-f", "policy_ref": "policy-1"},
    ):
        assert platform.confirm(operation, headers=newcomer).status_code == 403
    # An invitation to the provider's address makes the person a member.
    invited = platform.confirm(
        {"kind": "member.invite", "project": "demo", "email": _ADDRESS, "role": "researcher"},
        headers=platform.console(_OWNER),
    )
    assert invited.status_code == 200, invited.text
    code = invited.json()["invitation"]["code"]
    # An address that Keycloak marks verified but the provider did not release is refused.
    keycloak_only = platform.console(_NEWCOMER, email=_ADDRESS, email_verified=True)
    refused = platform.client.post(
        "/v1/invitations/redemption", json={"code": code}, headers=keycloak_only
    )
    assert refused.status_code == 403
    redeemed = platform.client.post(
        "/v1/invitations/redemption", json={"code": code}, headers=newcomer
    )
    assert redeemed.status_code == 200, redeemed.text
    with platform.registry.change() as state:
        assert state.role(_NEWCOMER, "demo") == "researcher"


def test_an_older_token_changes_no_recorded_role(platform: Platform) -> None:
    now = int(time.time())
    assert _journal(platform, _GROUP_ADMIN, holds=False, iat=now - 30) == 403
    # A token issued before the latest one, such as a replayed one, restores no role.
    assert _journal(platform, _GROUP_ADMIN, holds=True, iat=now - 90) == 403
    assert _journal(platform, _GROUP_ADMIN, holds=True, iat=now) == 200
    # Nor does an older token without the role take away the role of a later one.
    assert _journal(platform, _GROUP_ADMIN, holds=False, iat=now - 60) == 200
    with platform.registry.change() as state:
        assert state.administrators() == sorted({_GROUP_ADMIN, _NAMED_ADMIN})


def test_of_two_tokens_of_one_second_the_one_without_the_role_wins(tmp_path: Path) -> None:
    registry = Registry(tmp_path / "control.sqlite3")
    second = int(time.time())
    assert registry.record_administrator_role(_GROUP_ADMIN, holds=True, issued_at=second)
    assert registry.record_administrator_role(_GROUP_ADMIN, holds=False, issued_at=second) is False
    assert registry.record_administrator_role(_GROUP_ADMIN, holds=True, issued_at=second) is None
    with registry.change() as state:
        assert not state.is_administrator(_GROUP_ADMIN)
    assert registry.record_administrator_role(_GROUP_ADMIN, holds=True, issued_at=second + 1)


def test_a_recorded_role_ends_with_the_longest_sign_in(tmp_path: Path) -> None:
    clock = [1_800_000_000.0]
    registry = Registry(
        tmp_path / "control.sqlite3", role_lifetime=timedelta(hours=10), clock=lambda: clock[0]
    )
    registry.record_administrator_role(_GROUP_ADMIN, holds=True, issued_at=int(clock[0]))
    clock[0] += 10 * 3600
    with registry.change() as state:
        assert state.administrators() == [_GROUP_ADMIN]
    # After the realm's session maximum, the person can no longer hold a sign-in with it.
    clock[0] += 1
    with registry.change() as state:
        assert state.administrators() == []
        assert not state.is_administrator(_GROUP_ADMIN)
    # A token from before the bound records nothing, and a new sign-in records the role.
    registry.record_administrator_role(_GROUP_ADMIN, holds=True, issued_at=int(clock[0]) - 36_001)
    with registry.change() as state:
        assert not state.is_administrator(_GROUP_ADMIN)
    registry.record_administrator_role(_GROUP_ADMIN, holds=True, issued_at=int(clock[0]))
    with registry.change() as state:
        assert state.is_administrator(_GROUP_ADMIN)


@pytest.mark.parametrize(
    ("auth_time", "allowed"),
    [
        (None, False),
        (int(_NOW.timestamp()) - 901, False),
        (int(_NOW.timestamp()) - 60, True),
        (int(_NOW.timestamp()) + 60, True),
        # A provider's clock far ahead would otherwise keep a sign-in recent for long.
        (int(_NOW.timestamp()) + 61, False),
        (int(_NOW.timestamp()) + 100_000, False),
    ],
)
def test_an_administrator_change_needs_a_recent_sign_in_at_the_provider(
    platform: Platform, auth_time: int | None, allowed: bool
) -> None:
    # Keycloak's token carries the provider's auth_time, and none when it is absent.
    headers = platform.console(_GROUP_ADMIN, auth_time=auth_time, **_role(True))
    answer = platform.confirm(
        {"kind": "allocation.set", "project": "demo", "category": "inference", "amount": "7"},
        headers=headers,
    )
    if allowed:
        assert answer.status_code == 200, answer.text
    else:
        assert answer.status_code == 403
        assert answer.json()["code"] == "sign-in-not-recent"


def test_a_change_of_the_role_is_logged_by_researcher_identifier(
    platform: Platform, caplog: pytest.LogCaptureFixture
) -> None:
    caller = ConsoleUser(_GROUP_ADMIN, administrator_role=True, issued_at=int(time.time()))
    with caplog.at_level(logging.INFO, logger="heartwood_platform.control.__main__"):
        _record_role(platform.registry, caller, lambda subject: f"id-{subject[-2:]}")
        _record_role(platform.registry, caller, lambda subject: f"id-{subject[-2:]}")
        later = ConsoleUser(_GROUP_ADMIN, administrator_role=False, issued_at=caller.issued_at + 1)
        _record_role(platform.registry, later, lambda subject: f"id-{subject[-2:]}")
    assert caplog.messages == [
        "researcher id-33 gained the administrator role through the identity provider",
        "researcher id-33 lost the administrator role through the identity provider",
    ]
    assert _GROUP_ADMIN not in caplog.text


@pytest.mark.parametrize("provider", [True, False])
def test_a_start_without_an_identity_provider_forgets_the_role_administrators(
    platform: Platform, provider: bool
) -> None:
    platform.registry.record_administrator_role(
        _GROUP_ADMIN, holds=True, issued_at=int(time.time())
    )
    chart = (ProjectSettings(id="demo", billing_attribution_ref="g", policy_ref="p"),)
    load_registry(
        platform.registry,
        platform.ledger,
        chart,
        frozenset({_NAMED_ADMIN}),
        administrator_role=provider,
    )
    with platform.registry.change() as state:
        expected = {_NAMED_ADMIN, _GROUP_ADMIN} if provider else {_NAMED_ADMIN}
        assert state.administrators() == sorted(expected)
