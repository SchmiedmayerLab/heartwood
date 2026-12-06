# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""Platform operations: the authorization of every kind, the journal and the registry modes."""

from __future__ import annotations

import json
import sqlite3
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from heartwood_platform.control.__main__ import ProjectSettings, load_registry
from heartwood_platform.control.budgets import Allocation
from heartwood_platform.control.journal import Journal, JournalIntegrityError
from heartwood_platform.control.operations import KINDS
from heartwood_platform.control.registry import Project, Registry
from test_control_app import _ALICE, _BOB, _NOW, Platform, _id

_ADMIN = "0b9f5d1e-7c64-4f0e-9d53-6f6f3f0f1a10"
_OWNER = "0b9f5d1e-7c64-4f0e-9d53-6f6f3f0f1a11"
_FORMER = "0b9f5d1e-7c64-4f0e-9d53-6f6f3f0f1a12"
_OUTSIDER = "0b9f5d1e-7c64-4f0e-9d53-6f6f3f0f1a13"
# The member that member and role operations name; Alice acts as a researcher.
_TARGET = _BOB
_ROLES = {
    "administrator": _ADMIN,
    "owner": _OWNER,
    "researcher": _ALICE,
    "former member": _FORMER,
    "outsider": _OUTSIDER,
}
_TOKENS = ("console", "project token of demo", "project token of another project")


def _platform(directory: Path, *, managed: bool = True) -> Platform:
    platform = Platform(directory)
    platform.registry.managed = managed
    platform.registry.synchronize(
        [
            Project(
                "demo",
                "grant-demo",
                "policy-1",
                frozenset({_ALICE, _BOB, _FORMER}),
                frozenset({_OWNER}),
            ),
            Project("other", "grant-other", "policy-1", frozenset({_ALICE})),
        ]
    )
    platform.registry.set_administrators([_ADMIN])
    return platform


def _operation(kind: str, actor: str) -> dict[str, Any]:
    """An operation of each kind; session operations name the actor's own session."""
    return {
        "project.create": {"kind": kind, "project": "fresh", "billing_attribution_ref": "grant-f"}
        | {"policy_ref": "policy-1"},
        "member.remove": {"kind": kind, "project": "demo", "researcher": _id(_TARGET)},
        "role.set": {"kind": kind, "project": "demo", "researcher": _id(_TARGET), "role": "owner"},
        "allocation.set": {"kind": kind, "project": "demo", "category": "inference", "amount": "7"},
        "session.launch": {"kind": kind, "project": "demo", "researcher": _id(actor)},
        "session.stop": {"kind": kind, "project": "demo", "researcher": _id(actor)},
        "session.delete": {"kind": kind, "project": "demo", "researcher": _id(actor)},
    }[kind]


def _allowed(role: str, token: str, kind: str) -> bool:
    if token != "console" or role in {"former member", "outsider"}:
        return False
    if role == "administrator":
        return True
    if kind in {"project.create", "allocation.set"}:
        return False
    if kind in {"member.remove", "role.set"}:
        return role == "owner"
    return True


def _headers(platform: Platform, subject: str, token: str) -> dict[str, str]:
    if token == "console":
        return platform.console(subject)
    return platform.researcher(subject, "demo" if token.endswith("demo") else "other")


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("token", _TOKENS)
@pytest.mark.parametrize("role", _ROLES)
def test_every_role_and_token_kind_is_decided_for_every_kind(
    tmp_path: Path, role: str, token: str, kind: str
) -> None:
    platform = _platform(tmp_path)
    subject = _ROLES[role]
    # An administrator acts on any session; this one is Bob's.
    subject_session = _BOB if role == "administrator" else subject
    if role in {"researcher", "owner", "administrator"}:
        platform.launch(subject_session, "demo")
    if role == "former member":
        platform.launch(_FORMER, "demo")
        platform.registry.synchronize(
            [
                Project(
                    "demo", "grant-demo", "policy-1", frozenset({_ALICE, _BOB}), frozenset({_OWNER})
                ),
                Project("other", "grant-other", "policy-1", frozenset({_ALICE})),
            ]
        )
    body = _operation(kind, subject_session)

    response = platform.client.post(
        "/v1/operations", json=body, headers=_headers(platform, subject, token)
    )

    entries = platform.journal.entries()
    assert len(entries) == 1
    (entry,) = entries
    assert entry["actor"] == _id(subject)
    assert entry["operation"] == body
    assert entry["channel"] == ("console" if token == "console" else "session")
    if _allowed(role, token, kind):
        assert response.status_code == 200, response.text
        assert response.json()["sequence"] == 0
        assert entry["outcome"] == "applied"
    else:
        assert response.status_code == 403, response.text
        assert entry["outcome"] == "refused"
        assert response.json() == {"error": entry["reason"]}


def test_a_member_cannot_act_on_another_members_session(platform_demo: Platform) -> None:
    platform = platform_demo
    platform.launch(_BOB, "demo")
    for kind in ("session.launch", "session.stop", "session.delete"):
        response = platform.client.post(
            "/v1/operations",
            json=_operation(kind, _BOB),
            headers=platform.console(_OWNER),
        )
        assert response.status_code == 403
        assert response.json() == {"error": "the session belongs to another researcher"}
    assert platform.registry.session(_BOB, "demo") is not None


@pytest.fixture
def platform_demo(tmp_path: Path) -> Platform:
    return _platform(tmp_path)


def _run(platform: Platform, subject: str, **body: Any) -> Any:  # noqa: ANN401
    return platform.client.post("/v1/operations", json=body, headers=platform.console(subject))


def test_the_applied_changes_reach_the_registry_and_the_ledger(platform_demo: Platform) -> None:
    platform = platform_demo
    created = _run(
        platform,
        _ADMIN,
        kind="project.create",
        project="fresh",
        billing_attribution_ref="grant-f",
        policy_ref="policy-1",
    )
    assert created.status_code == 200
    assert platform.registry.has_project("fresh")
    assert _run(
        platform,
        _ADMIN,
        kind="project.create",
        project="fresh",
        billing_attribution_ref="grant-f",
        policy_ref="policy-1",
    ).json() == {"error": "the project exists"}

    assert (
        _run(
            platform, _OWNER, kind="role.set", project="demo", researcher=_id(_BOB), role="owner"
        ).status_code
        == 200
    )
    # Bob is now an owner and may set roles himself.
    assert (
        _run(
            platform, _BOB, kind="role.set", project="demo", researcher=_id(_ALICE), role="owner"
        ).status_code
        == 200
    )

    allocation = _run(
        platform, _ADMIN, kind="allocation.set", project="demo", category="compute", amount="12.5"
    )
    assert allocation.status_code == 200
    budgets = {balance.category: balance.allocated for balance in platform.ledger.balances("demo")}
    assert budgets["compute"] == Decimal("12.5")
    assert (
        _run(
            platform,
            _ADMIN,
            kind="allocation.set",
            project="missing",
            category="compute",
            amount="1",
        ).status_code
        == 404
    )

    # A role for somebody who is not a member, and a researcher identifier that names nobody.
    assert _run(
        platform, _OWNER, kind="role.set", project="demo", researcher=_id(_ADMIN), role="owner"
    ).json() == {"error": "no such researcher"}
    assert [entry["outcome"] for entry in platform.journal.entries()] == [
        "applied",
        "refused",
        "applied",
        "applied",
        "applied",
        "refused",
        "refused",
    ]


def test_invalid_operations_are_refused_before_authorization(platform_demo: Platform) -> None:
    platform = platform_demo
    for body in (
        {"kind": "member.invite", "project": "demo"},
        {"kind": "role.set", "project": "demo", "researcher": _id(_BOB), "role": "administrator"},
        {"kind": "session.stop", "project": "demo", "subject": _BOB},
        {"kind": "allocation.set", "project": "demo", "category": "inference", "amount": "-1"},
    ):
        response = platform.client.post(
            "/v1/operations", json=body, headers=platform.console(_ADMIN)
        )
        assert response.status_code == 422
    assert platform.client.post("/v1/operations", json={}).status_code == 401
    assert platform.journal.entries() == []


def test_a_removed_member_is_revoked_and_refused_while_a_remaining_member_is_not(
    platform_demo: Platform,
) -> None:
    platform = platform_demo
    bob = platform.launch(_BOB, "demo")["session"]
    alice = platform.launch(_ALICE, "demo")["session"]
    token = platform.researcher(_BOB, "demo")
    assert platform.client.get("/v1/launch-context", headers=token).status_code == 200

    removed = _run(platform, _OWNER, kind="member.remove", project="demo", researcher=_id(_BOB))

    assert removed.status_code == 200
    assert removed.json() == {"sequence": 0, "outcome": "applied", "revoked": True}
    # The session is stopped and its keys, gateway Secret and redirect URI are gone.
    assert platform.registry.session(_BOB, "demo") is None
    assert bob in platform.inference.settlements
    assert f"hw-gw-{bob}" not in platform.kubernetes.kind("Secret", "heartwood-sessions")
    assert f"/api/v1/namespaces/hw-s-{bob}" not in platform.kubernetes.objects
    uris = platform.keycloak.by_client_id("hw-proj-demo")["redirectUris"]
    assert uris == [f"https://hub.example.test/user/{_id(_ALICE)}/demo/oauth_callback"]
    # The control service refuses the former member's still valid project token.
    assert platform.client.get("/v1/launch-context", headers=token).status_code == 403
    alice_token = platform.researcher(_ALICE, "demo")
    assert platform.client.get("/v1/launch-context", headers=alice_token).status_code == 200
    assert platform.registry.session(_ALICE, "demo") is not None
    assert alice not in platform.inference.settlements
    # Services that ask for the membership hear the same.
    membership = {
        subject: platform.client.post(
            "/v1/projects/demo/membership",
            json={"subject": subject},
            headers={"Authorization": "Bearer data-token"},
        ).json()
        for subject in (_BOB, _ALICE)
    }
    assert membership == {_BOB: {"member": False}, _ALICE: {"member": True}}


def test_a_failed_revocation_completes_at_the_next_start(platform_demo: Platform) -> None:
    platform = platform_demo
    bob = platform.launch(_BOB, "demo")["session"]
    failure = ("DELETE", f"/api/v1/namespaces/hw-s-{bob}")
    platform.kubernetes.failing.add(failure)

    removed = _run(platform, _ADMIN, kind="member.remove", project="demo", researcher=_id(_BOB))

    assert removed.status_code == 200
    assert removed.json()["revoked"] is False
    assert not platform.registry.is_member(_BOB, "demo")
    platform.kubernetes.failing.remove(failure)
    platform.launches.reconcile_grants()
    assert platform.registry.session(_BOB, "demo") is None


def test_membership_is_read_only_by_services_that_read_launch_contexts(
    platform_demo: Platform,
) -> None:
    platform = platform_demo
    path = "/v1/projects/demo/membership"
    for headers in (
        {"Authorization": "Bearer hub-token"},
        platform.researcher(_ALICE, "demo"),
        platform.console(_ADMIN),
        {},
    ):
        assert (
            platform.client.post(path, json={"subject": _ALICE}, headers=headers).status_code == 401
        )


def test_a_session_stops_until_its_next_launch(platform_demo: Platform) -> None:
    platform = platform_demo
    session = platform.launch(_ALICE, "demo")["session"]

    stopped = _run(platform, _ALICE, kind="session.stop", project="demo")

    assert stopped.status_code == 200
    assert f"hw-gw-{session}" not in platform.kubernetes.kind("Secret", "heartwood-sessions")
    assert platform.keycloak.by_client_id("hw-proj-demo")["redirectUris"] == []
    assert platform.registry.session(_ALICE, "demo") is not None
    assert session not in platform.inference.settlements
    assert platform.ledger.held(f"session:{session}") is not None
    launched = _run(platform, _ALICE, kind="session.launch", project="demo")
    assert launched.json() == {"sequence": 1, "outcome": "applied", "session": session}
    assert f"hw-gw-{session}" in platform.kubernetes.kind("Secret", "heartwood-sessions")
    deleted = _run(platform, _ALICE, kind="session.delete", project="demo")
    assert deleted.status_code == 200
    assert platform.registry.session(_ALICE, "demo") is None
    missing = _run(platform, _ALICE, kind="session.stop", project="demo")
    assert missing.status_code == 404
    assert [entry["outcome"] for entry in platform.journal.entries()] == [
        "applied",
        "applied",
        "applied",
        "refused",
    ]


def test_a_session_operation_that_fails_is_journaled_as_failed(platform_demo: Platform) -> None:
    platform = platform_demo
    platform.keycloak.secret = "rotated"
    response = _run(platform, _ALICE, kind="session.launch", project="demo")
    assert response.status_code == 502
    (entry,) = platform.journal.entries()
    assert (entry["outcome"], entry["reason"]) == ("failed", None)


def test_the_values_mode_refuses_registry_changes_and_keeps_sessions_available(
    tmp_path: Path,
) -> None:
    platform = _platform(tmp_path, managed=False)
    for kind in ("project.create", "member.remove", "role.set", "allocation.set"):
        response = platform.client.post(
            "/v1/operations", json=_operation(kind, _ADMIN), headers=platform.console(_ADMIN)
        )
        assert response.status_code == 403
        assert response.json() == {"error": "the registry follows the chart values"}
    for kind in ("session.launch", "session.stop", "session.delete"):
        response = _run(platform, _ALICE, kind=kind, project="demo")
        assert response.status_code == 200, response.text
    assert platform.registry.is_member(_BOB, "demo")


def _settings(*members: str, compute: str = "50") -> tuple[ProjectSettings, ...]:
    return (
        ProjectSettings(
            id="demo",
            billing_attribution_ref="grant-demo",
            policy_ref="policy-1",
            members=frozenset(members),
            owners=frozenset({_OWNER}),
            budgets={"compute": compute},
        ),
    )


def test_the_managed_mode_seeds_once_and_a_restart_keeps_runtime_changes(
    tmp_path: Path,
) -> None:
    platform = Platform(tmp_path)
    load_registry(platform.registry, platform.ledger, _settings(_ALICE, _BOB), frozenset({_ADMIN}))
    assert platform.registry.is_member(_BOB, "demo")
    removed = _run(platform, _OWNER, kind="member.remove", project="demo", researcher=_id(_BOB))
    assert removed.status_code == 200
    allocated = _run(
        platform, _ADMIN, kind="allocation.set", project="demo", category="compute", amount="9"
    )
    assert allocated.status_code == 200

    restarted = Registry(tmp_path / "control.sqlite3")
    load_registry(restarted, platform.ledger, _settings(_ALICE, _BOB, compute="70"), frozenset())

    assert not restarted.is_member(_BOB, "demo")
    assert restarted.is_member(_ALICE, "demo")
    assert _allocated(platform, "compute") == Decimal(9)
    # The administrators follow the chart values in both modes.
    with restarted.change() as state:
        assert not state.is_administrator(_ADMIN)
        assert state.role(_OWNER, "demo") == "owner"


def _allocated(platform: Platform, category: str) -> Decimal:
    (balance,) = [b for b in platform.ledger.balances("demo") if b.category == category]
    return balance.allocated


def test_the_values_mode_restores_the_values_at_every_start(tmp_path: Path) -> None:
    platform = Platform(tmp_path)
    database = tmp_path / "control.sqlite3"
    registry = Registry(database, managed=False)
    load_registry(registry, platform.ledger, _settings(_ALICE), frozenset({_ADMIN}))
    with registry.change() as state:
        state.remove_member(_ALICE, "demo")
        platform.ledger.set_allocation(state.connection, Allocation("demo", "compute", Decimal(1)))
    assert _allocated(platform, "compute") == Decimal(1)

    restarted = Registry(database, managed=False)
    load_registry(restarted, platform.ledger, _settings(_ALICE), frozenset())

    assert restarted.is_member(_ALICE, "demo")
    assert _allocated(platform, "compute") == Decimal(50)


def test_the_journal_verifies_after_a_restart_and_fails_on_a_changed_entry(
    platform_demo: Platform, tmp_path: Path
) -> None:
    platform = platform_demo
    platform.launch(_BOB, "demo")
    _run(platform, _ADMIN, kind="allocation.set", project="demo", category="compute", amount="3")
    _run(platform, _OWNER, kind="member.remove", project="demo", researcher=_id(_BOB))
    _run(
        platform,
        _ALICE,
        kind="project.create",
        project="x",
        billing_attribution_ref="g",
        policy_ref="p",
    )
    database = tmp_path / "control.sqlite3"
    head = Journal(database).verify()
    entries = Journal(database).entries()
    assert [entry["sequence"] for entry in entries] == [0, 1, 2]
    assert entries[0]["previous_hash"] is None
    assert entries[2]["previous_hash"] == entries[1]["entry_hash"]
    assert head == entries[2]["entry_hash"]
    assert entries[0]["recorded_at"] == _NOW.isoformat()
    # The journal names researchers by identifier and holds no subject.
    text = json.dumps(entries)
    assert _BOB not in text
    assert _OWNER not in text

    with sqlite3.connect(database) as connection:
        operation = entries[1]["operation"]
        assert isinstance(operation, dict)
        changed = {**entries[1], "operation": {**operation, "researcher": _id(_ALICE)}}
        connection.execute(
            "UPDATE operation_journal SET entry = ? WHERE sequence = 1", (json.dumps(changed),)
        )
    with pytest.raises(JournalIntegrityError, match="entry 1 breaks the chain"):
        Journal(database).verify()
    response = platform.client.get("/v1/journal", headers=platform.console(_ADMIN))
    assert response.status_code == 500


def test_a_changed_newest_entry_stops_the_next_append(
    platform_demo: Platform, tmp_path: Path
) -> None:
    platform = platform_demo
    _run(platform, _ADMIN, kind="allocation.set", project="demo", category="compute", amount="3")
    database = tmp_path / "control.sqlite3"
    (entry,) = Journal(database).entries()
    with sqlite3.connect(database) as connection:
        connection.execute(
            "UPDATE operation_journal SET entry = ? WHERE sequence = 0",
            (json.dumps({**entry, "actor": _id(_ALICE)}),),
        )

    response = _run(
        platform, _ADMIN, kind="allocation.set", project="demo", category="compute", amount="5"
    )

    assert response.status_code == 500
    assert response.json() == {"error": "the operation journal does not verify"}
    assert _allocated(platform, "compute") == Decimal(3)
    with sqlite3.connect(database) as connection:
        assert connection.execute("SELECT COUNT(*) FROM operation_journal").fetchone() == (1,)


def test_a_removed_entry_breaks_the_chain(platform_demo: Platform, tmp_path: Path) -> None:
    platform = platform_demo
    for amount in ("3", "4", "5"):
        _run(
            platform,
            _ADMIN,
            kind="allocation.set",
            project="demo",
            category="compute",
            amount=amount,
        )
    database = tmp_path / "control.sqlite3"
    with sqlite3.connect(database) as connection:
        connection.execute("DELETE FROM operation_journal WHERE sequence = 1")
    with pytest.raises(JournalIntegrityError, match="entry 2 breaks the chain: sequence gap"):
        Journal(database).verify()


def test_only_administrators_read_the_journal(platform_demo: Platform) -> None:
    platform = platform_demo
    _run(platform, _OWNER, kind="role.set", project="demo", researcher=_id(_BOB), role="owner")
    for subject in (_OWNER, _ALICE, _OUTSIDER):
        assert (
            platform.client.get("/v1/journal", headers=platform.console(subject)).status_code == 403
        )
    assert (
        platform.client.get("/v1/journal", headers=platform.researcher(_ALICE, "demo")).status_code
        == 403
    )
    response = platform.client.get("/v1/journal", headers=platform.console(_ADMIN))
    assert response.status_code == 200
    (entry,) = response.json()["entries"]
    assert entry["operation"]["kind"] == "role.set"
