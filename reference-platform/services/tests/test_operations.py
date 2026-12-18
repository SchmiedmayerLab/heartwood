# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""Platform operations: the authorization of every kind, the journal and the registry modes."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from threading import Event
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
    operations: dict[str, dict[str, Any]] = {
        "project.create": {"kind": kind, "project": "fresh", "billing_attribution_ref": "grant-f"}
        | {"policy_ref": "policy-1"},
        "member.invite": {
            "kind": kind,
            "project": "demo",
            "role": "researcher",
            "email": "recipient@example.invalid",
        },
        "invitation.replace": {"kind": kind, "project": "demo", "invitation": "0" * 16},
        "invitation.revoke": {"kind": kind, "project": "demo", "invitation": "0" * 16},
        "member.remove": {"kind": kind, "project": "demo", "researcher": _id(_TARGET)},
        "role.set": {"kind": kind, "project": "demo", "researcher": _id(_TARGET), "role": "owner"},
        "allocation.set": {"kind": kind, "project": "demo", "category": "inference", "amount": "7"},
        "session.launch": {"kind": kind, "project": "demo", "researcher": _id(actor)},
        "session.stop": {"kind": kind, "project": "demo", "researcher": _id(actor)},
        "session.delete": {"kind": kind, "project": "demo", "researcher": _id(actor)},
    }
    return operations[kind]


def _allowed(role: str, token: str, kind: str) -> bool:
    if token != "console" or role in {"former member", "outsider"}:
        return False
    if role == "administrator":
        return True
    if kind in {"project.create", "allocation.set"}:
        return False
    if kind in {
        "member.invite",
        "invitation.revoke",
        "invitation.replace",
        "member.remove",
        "role.set",
    }:
        return role == "owner"
    return True


def _sent(recorded: object) -> object:
    """Return a journaled operation as it was sent; the journal holds no email address."""
    assert isinstance(recorded, dict)
    issued = recorded.get("kind") == "member.invite"
    sent = {key: value for key, value in recorded.items() if not (issued and key == "invitation")}
    if "email_bound" in sent:
        assert sent.pop("email_bound") is True
        sent["email"] = "recipient@example.invalid"
    return sent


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
    if kind in {"invitation.revoke", "invitation.replace"}:
        # An open invitation of demo, issued without an entry of its own.
        with platform.registry.change() as state:
            body["invitation"] = platform.invitations.create(
                state, "demo", "researcher", "recipient@example.invalid", subject
            ).invitation

    response = platform.confirm(body, headers=_headers(platform, subject, token))

    entries = platform.journal.entries()
    decided = entries[0]
    assert all(entry["actor"] == _id(subject) for entry in entries)
    assert all(_sent(entry["operation"]) == body for entry in entries)
    assert all(
        entry["channel"] == ("console" if token == "console" else "agent") for entry in entries
    )
    if not _allowed(role, token, kind):
        assert response.status_code == 403, response.text
        assert [entry["outcome"] for entry in entries] == ["refused"]
        assert response.json() == {"error": decided["reason"]}
        return
    assert response.status_code == 200, response.text
    assert decided["proposal_sha256"] == response.json()["proposal_sha256"]
    assert len(response.json()["proposal_sha256"]) == 64
    if kind in {
        "project.create",
        "member.invite",
        "invitation.revoke",
        "invitation.replace",
        "role.set",
        "allocation.set",
    }:
        assert [entry["outcome"] for entry in entries] == ["applied"]
        assert response.json()["sequence"] == 0
    else:
        # The decision is journaled before the action, and the outcome after it.
        assert [entry["outcome"] for entry in entries] == ["accepted", "applied"]
        assert entries[1]["proposal_sha256"] is None
        assert entries[1]["decision"] == 0
        assert response.json()["sequence"] == 1


def test_a_member_cannot_act_on_another_members_session(platform_demo: Platform) -> None:
    platform = platform_demo
    platform.launch(_BOB, "demo")
    for kind in ("session.launch", "session.stop", "session.delete"):
        response = platform.confirm(
            _operation(kind, _BOB),
            headers=platform.console(_OWNER),
        )
        assert response.status_code == 403
        assert response.json() == {"error": "the session belongs to another researcher"}
    assert platform.registry.session(_BOB, "demo") is not None


@pytest.fixture
def platform_demo(tmp_path: Path) -> Platform:
    return _platform(tmp_path)


def _run(platform: Platform, subject: str, **body: Any) -> Any:  # noqa: ANN401
    return platform.confirm(body, headers=platform.console(subject))


def test_confirmation_checks_caller_channel_and_exact_operation(platform_demo: Platform) -> None:
    platform = platform_demo
    headers = platform.console(_OWNER)
    operation = _operation("member.invite", _OWNER)
    proposed = platform.client.post(
        "/v1/operations/proposals", json=operation, headers=headers
    ).json()
    assert proposed["operation"] == operation
    quote = proposed["proposal_sha256"]
    assert (
        platform.client.post("/v1/operations", headers=headers, json=operation).status_code == 422
    )
    for sender, change, digest in (
        (platform.console(_ADMIN), operation, quote),
        ({**headers, "x-heartwood-interface": "cli"}, operation, quote),
        (headers, {**operation, "email": "different@example.invalid"}, quote),
        (headers, {**operation, "role": "owner"}, quote),
        (headers, operation, "0" * 64),
    ):
        rejected = platform.client.post(
            "/v1/operations", headers=sender, json={"operation": change, "proposal_sha256": digest}
        )
        assert rejected.status_code == 409
    assert platform.invitations.open("demo") == []
    confirmation = {"operation": operation, "proposal_sha256": quote}
    receipt = platform.client.post("/v1/operations", headers=headers, json=confirmation).json()
    assert receipt["proposal_sha256"] == quote
    entries = platform.journal.entries()
    assert entries[receipt["sequence"]]["proposal_sha256"] == quote
    assert all(
        entry["outcome"] == "refused" and entry["proposal_sha256"] is None for entry in entries[:-1]
    )
    assert (
        platform.client.post("/v1/operations", headers=headers, json=confirmation).status_code
        == 409
    )
    stored = platform.registry._path.read_bytes()
    assert operation["email"].encode() not in stored
    assert receipt["invitation"]["code"].encode() not in stored


def test_confirmation_expires_at_the_review_deadline(
    platform_demo: Platform, monkeypatch: pytest.MonkeyPatch
) -> None:
    platform = platform_demo
    operation = {"kind": "session.launch", "project": "demo"}
    headers = platform.console(_ALICE)
    review = platform.client.post(
        "/v1/operations/proposals", headers=headers, json=operation
    ).json()
    monkeypatch.setattr(
        platform.operations, "_clock", lambda: datetime.fromisoformat(review["valid_until"])
    )
    stale = platform.client.post(
        "/v1/operations",
        headers=headers,
        json={"operation": operation, "proposal_sha256": review["proposal_sha256"]},
    )
    assert stale.status_code == 409
    assert platform.registry.session(_ALICE, "demo") is None
    fresh = platform.client.post("/v1/operations/proposals", headers=headers, json=operation).json()
    assert fresh["proposal_sha256"] != review["proposal_sha256"]


def test_competing_project_creations_record_only_the_applied_review(
    platform_demo: Platform,
) -> None:
    platform = platform_demo
    operation = _operation("project.create", _ADMIN)
    headers = platform.console(_ADMIN)
    first, second = [
        platform.client.post(
            "/v1/operations/proposals", headers=headers, json={**operation, "policy_ref": policy}
        ).json()
        for policy in ("policy-a", "policy-b")
    ]
    for proposal, status in ((second, 200), (first, 409)):
        confirmation = {key: proposal[key] for key in ("operation", "proposal_sha256")}
        assert (
            platform.client.post("/v1/operations", headers=headers, json=confirmation).status_code
            == status
        )
    applied, refused = platform.journal.entries()
    assert applied["operation"] == second["operation"]
    assert applied["proposal_sha256"] == second["proposal_sha256"]
    assert refused["outcome"] == "refused"
    assert refused["proposal_sha256"] is None


def test_a_changed_allocation_requires_review_of_the_new_effects(platform_demo: Platform) -> None:
    platform = platform_demo
    headers = platform.console(_ADMIN)
    operation = _operation("allocation.set", _ADMIN)
    old = platform.client.post("/v1/operations/proposals", headers=headers, json=operation).json()
    # A ledger update need not advance the registry revision.
    with platform.registry.change() as state:
        platform.ledger.set_allocation(
            state.connection, Allocation("demo", "inference", Decimal("45"))
        )
    response = platform.client.post(
        "/v1/operations",
        headers=headers,
        json={"operation": operation, "proposal_sha256": old["proposal_sha256"]},
    )
    assert response.status_code == 409
    assert _allocated(platform, "inference") == Decimal("45")
    fresh = platform.client.post("/v1/operations/proposals", headers=headers, json=operation).json()
    assert fresh["proposal_sha256"] != old["proposal_sha256"]
    assert "from 45 to 7" in fresh["effects"][0]
    receipt = platform.client.post(
        "/v1/operations",
        headers=headers,
        json={"operation": operation, "proposal_sha256": fresh["proposal_sha256"]},
    ).json()
    assert _allocated(platform, "inference") == Decimal("7")
    decision = platform.journal.entries()[receipt["sequence"]]
    assert decision["proposal_sha256"] == receipt["proposal_sha256"] == fresh["proposal_sha256"]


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
    # The command line client can request a token for the created project.
    assert "project-fresh" in platform.keycloak.created_scopes
    assert (
        "project-fresh" in platform.keycloak.by_client_id("heartwood-cli")["optionalClientScopes"]
    )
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
        "applied",
        "applied",
        "applied",
    ]


def test_invalid_operations_are_refused_before_authorization(platform_demo: Platform) -> None:
    platform = platform_demo
    for body in (
        {"kind": "member.invite", "project": "demo", "email": "no address"},
        {"kind": "member.invite", "project": "demo", "role": "administrator"},
        {"kind": "role.set", "project": "demo", "researcher": _id(_BOB), "role": "administrator"},
        {"kind": "session.stop", "project": "demo", "subject": _BOB},
        {"kind": "allocation.set", "project": "demo", "category": "inference", "amount": "-1"},
    ):
        response = platform.confirm(body, headers=platform.console(_ADMIN))
        assert response.status_code == 422
    assert platform.confirm({}).status_code == 401
    assert platform.journal.entries() == []


_MALFORMED_PROJECTS = ("../other", "Demo", "demo%2F", "demo/x", "")
# Operations name researchers by identifier, never by subject or address.
_MALFORMED_RESEARCHERS = (
    _BOB,
    "bob@example.test",
    _id(_BOB).upper(),
    _id(_BOB)[:-1],
    _id(_BOB) + "0",
    f"../{_id(_BOB)}",
    f"{_id(_BOB)}%2F",
    "",
)
_NAMING_KINDS = ("member.remove", "role.set", "session.launch", "session.stop", "session.delete")


@pytest.mark.parametrize("project", _MALFORMED_PROJECTS)
@pytest.mark.parametrize("kind", KINDS)
def test_a_malformed_project_is_refused_before_authorization(
    platform_demo: Platform, kind: str, project: str
) -> None:
    platform = platform_demo
    body = {**_operation(kind, _ADMIN), "project": project}

    response = platform.client.post(
        "/v1/operations",
        headers=platform.console(_ADMIN),
        json={"operation": body, "proposal_sha256": "0" * 64},
    )

    assert response.status_code == 422, response.text
    assert platform.journal.entries() == []
    assert platform.kubernetes.calls == []


@pytest.mark.parametrize("researcher", _MALFORMED_RESEARCHERS)
@pytest.mark.parametrize("kind", _NAMING_KINDS)
def test_a_malformed_researcher_is_refused_before_authorization(
    platform_demo: Platform, kind: str, researcher: str
) -> None:
    platform = platform_demo
    body = {**_operation(kind, _ADMIN), "researcher": researcher}

    response = _run(platform, _ADMIN, **body)

    assert response.status_code == 422, response.text
    assert platform.journal.entries() == []
    assert platform.kubernetes.calls == []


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
    assert removed.json() == {
        "proposal_sha256": platform.journal.entries()[0]["proposal_sha256"],
        "sequence": 1,
        "outcome": "applied",
        "revoked": True,
    }
    # The session is stopped and its keys, gateway Secret and redirect URI are gone.
    assert platform.registry.session(_BOB, "demo") is None
    assert bob in platform.inference.settlements
    assert f"hw-gw-{bob}" not in platform.kubernetes.kind("Secret", "heartwood-sessions")
    assert f"/api/v1/namespaces/hw-s-{bob}" not in platform.kubernetes.objects
    uris = platform.keycloak.by_client_id("hw-proj-demo")["redirectUris"]
    assert uris == [f"https://{alice}.sessions.example.test/oauth_callback"]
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
    assert removed.json()["outcome"] == "failed"
    assert not platform.registry.is_member(_BOB, "demo")
    platform.kubernetes.failing.remove(failure)
    platform.launches.reconcile_grants()
    assert platform.registry.session(_BOB, "demo") is None


def test_a_repeated_removal_retries_a_failed_revocation(platform_demo: Platform) -> None:
    platform = platform_demo
    bob = platform.launch(_BOB, "demo")["session"]
    failure = ("DELETE", f"/api/v1/namespaces/hw-s-{bob}")
    platform.kubernetes.failing.add(failure)
    body = {"kind": "member.remove", "project": "demo", "researcher": _id(_BOB)}

    failed = _run(platform, _OWNER, **body)

    assert failed.json() == {
        "proposal_sha256": platform.journal.entries()[0]["proposal_sha256"],
        "sequence": 1,
        "outcome": "failed",
        "revoked": False,
    }
    # A researcher may not retry it, and an owner's retry while it still fails fails again.
    assert _run(platform, _ALICE, **body).status_code == 403
    assert _run(platform, _OWNER, **body).json()["revoked"] is False
    platform.kubernetes.failing.remove(failure)
    retried = _run(platform, _OWNER, **body)
    assert retried.json()["revoked"] is True
    assert platform.registry.session(_BOB, "demo") is None
    # Without a session to revoke, the former member is not a member.
    assert _run(platform, _OWNER, **body).status_code == 404
    outcomes = [
        (entry["outcome"], entry["reason"], entry["decision"])
        for entry in platform.journal.entries()
    ]
    retry = "the revocation failed; the next start retries it"
    assert outcomes == [
        ("accepted", None, None),
        ("failed", retry, 0),
        ("refused", "the operation needs the owner role", None),
        ("accepted", None, None),
        ("failed", retry, 3),
        ("accepted", None, None),
        ("applied", None, 5),
    ]


def test_membership_is_read_only_by_services_that_read_launch_contexts(
    platform_demo: Platform,
) -> None:
    platform = platform_demo
    path = "/v1/projects/demo/membership"
    for headers in (
        {"Authorization": "Bearer unlisted-token"},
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
    assert launched.json() == {
        "proposal_sha256": platform.journal.entries()[2]["proposal_sha256"],
        "sequence": 3,
        "outcome": "applied",
        "session": session,
        "origin": f"https://{session}.sessions.example.test",
    }
    assert f"hw-gw-{session}" in platform.kubernetes.kind("Secret", "heartwood-sessions")
    deleted = _run(platform, _ALICE, kind="session.delete", project="demo")
    assert deleted.status_code == 200
    assert platform.registry.session(_ALICE, "demo") is None
    missing = _run(platform, _ALICE, kind="session.stop", project="demo")
    assert missing.status_code == 404
    assert [entry["outcome"] for entry in platform.journal.entries()] == [
        "accepted",
        "applied",
        "accepted",
        "applied",
        "accepted",
        "applied",
        "accepted",
        "refused",
    ]


def test_a_session_operation_that_fails_is_journaled_as_failed(platform_demo: Platform) -> None:
    platform = platform_demo
    platform.keycloak.secret = "rotated"
    response = _run(platform, _ALICE, kind="session.launch", project="demo")
    assert response.status_code == 502
    accepted, entry = platform.journal.entries()
    assert accepted["outcome"] == "accepted"
    assert (entry["outcome"], entry["reason"], entry["decision"]) == ("failed", None, 0)


def test_the_values_mode_refuses_registry_changes_and_keeps_sessions_available(
    tmp_path: Path,
) -> None:
    platform = _platform(tmp_path, managed=False)
    for kind in ("project.create", "member.remove", "role.set", "allocation.set"):
        response = platform.confirm(_operation(kind, _ADMIN), headers=platform.console(_ADMIN))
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
    assert [entry["sequence"] for entry in entries] == [0, 1, 2, 3]
    assert entries[0]["previous_hash"] is None
    assert entries[3]["previous_hash"] == entries[2]["entry_hash"]
    assert head == entries[3]["entry_hash"]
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


def test_a_journal_row_that_is_not_json_is_a_broken_chain(
    platform_demo: Platform, tmp_path: Path
) -> None:
    platform = platform_demo
    _run(platform, _ADMIN, kind="allocation.set", project="demo", category="compute", amount="3")
    database = tmp_path / "control.sqlite3"
    for text in ("x", "[]"):
        with sqlite3.connect(database) as connection:
            connection.execute("UPDATE operation_journal SET entry = ?", (text,))
        with pytest.raises(JournalIntegrityError, match="entry 0 is not a JSON object"):
            Journal(database).verify()
        response = platform.client.get("/v1/journal", headers=platform.console(_ADMIN))
        assert response.status_code == 500
        appended = _run(
            platform, _ADMIN, kind="allocation.set", project="demo", category="compute", amount="4"
        )
        assert appended.json() == {"error": "the operation journal does not verify"}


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


def test_launch_that_passed_the_membership_check_is_revoked_by_the_removal(
    platform_demo: Platform, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The removal reviews and revokes a launch that already holds the session lock."""
    platform = platform_demo
    admitted, reviewing = Event(), Event()
    project = platform.registry.project
    serialized = platform.launches.serialized

    def pause_admitted_launch(subject: str, project_id: str) -> Project:
        found = project(subject, project_id)
        admitted.set()
        assert reviewing.wait(5)
        return found

    @contextmanager
    def observed_lock(subject: str, project_id: str) -> Iterator[None]:
        if admitted.is_set():
            reviewing.set()
        with serialized(subject, project_id):
            yield

    monkeypatch.setattr(platform.registry, "project", pause_admitted_launch)
    monkeypatch.setattr(platform.launches, "serialized", observed_lock)
    with ThreadPoolExecutor(1) as pool:
        launch = pool.submit(platform.launch, _BOB, "demo")
        assert admitted.wait(5)
        removed = _run(platform, _OWNER, kind="member.remove", project="demo", researcher=_id(_BOB))
        launched = launch.result(10)

    assert removed.json()["revoked"] is True
    assert not platform.registry.is_member(_BOB, "demo")
    assert platform.registry.session(_BOB, "demo") is None, "a former member holds a session"
    assert launched["session"] in platform.inference.settlements


def test_a_launch_after_a_removal_is_refused_before_provisioning(platform_demo: Platform) -> None:
    platform = platform_demo
    _run(platform, _OWNER, kind="member.remove", project="demo", researcher=_id(_BOB))
    calls = len(platform.kubernetes.calls)
    response = _run(platform, _BOB, kind="session.launch", project="demo")
    assert response.status_code == 403
    assert platform.registry.session(_BOB, "demo") is None
    assert len(platform.kubernetes.calls) == calls


# A sign-in one second older than the default bound of 900 seconds.
_STALE = int(_NOW.timestamp()) - 901


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("role", ["administrator", "owner", "researcher"])
def test_a_change_that_only_the_administrator_role_allows_needs_a_recent_sign_in(
    tmp_path: Path, role: str, kind: str
) -> None:
    platform = _platform(tmp_path)
    subject = _ROLES[role]
    # The administrator acts on Bob's session, which only the administrator role allows.
    subject_session = _BOB if role == "administrator" else subject
    platform.launch(subject_session, "demo")
    body = _operation(kind, subject_session)
    if kind in {"invitation.revoke", "invitation.replace"}:
        with platform.registry.change() as state:
            body["invitation"] = platform.invitations.create(
                state, "demo", "researcher", "recipient@example.invalid", subject
            ).invitation

    response = platform.confirm(body, headers=platform.console(subject, auth_time=_STALE))

    if role != "administrator":
        # A member's own change keeps its role's answer, whatever the sign-in's age.
        assert (response.status_code == 200) == _allowed(role, "console", kind), response.text
        return
    assert response.status_code == 403, response.text
    assert response.json() == {
        "error": "the change needs a sign-in within the last 900 seconds",
        "code": "sign-in-not-recent",
        "recent_sign_in_seconds": 900,
    }
    entries = platform.journal.entries()
    assert [(entry["outcome"], entry["reason"]) for entry in entries] == [
        ("refused", "the change needs a sign-in within the last 900 seconds")
    ]
    # A sign-in within the bound makes the same change.
    recent = platform.console(subject, auth_time=_STALE + 2)
    assert platform.confirm(body, headers=recent).status_code == 200


def test_an_administrator_acting_as_a_member_needs_no_recent_sign_in(
    platform_demo: Platform,
) -> None:
    platform = platform_demo
    with platform.registry.change() as state:
        state.add_member(_ADMIN, "demo", "researcher")
    response = platform.confirm(
        {"kind": "session.launch", "project": "demo"},
        headers=platform.console(_ADMIN, auth_time=_STALE),
    )
    assert response.status_code == 200, response.text


def test_a_console_token_without_a_sign_in_time_makes_no_administrator_change(
    platform_demo: Platform,
) -> None:
    response = platform_demo.confirm(
        {"kind": "allocation.set", "project": "demo", "category": "inference", "amount": "7"},
        headers=platform_demo.console(_ADMIN, auth_time=None),
    )
    assert response.status_code == 403
    assert response.json()["code"] == "sign-in-not-recent"


def test_the_console_names_the_command_line_interface_for_the_journal(
    platform_demo: Platform,
) -> None:
    platform = platform_demo
    headers = {**platform.console(_ALICE), "x-heartwood-interface": "cli"}
    launch = {"kind": "session.launch", "project": "demo"}
    assert platform.confirm(launch, headers=headers).status_code == 200
    stale = {**platform.console(_ADMIN, auth_time=_STALE), "x-heartwood-interface": "cli"}
    allocation = {
        "kind": "allocation.set",
        "project": "demo",
        "category": "inference",
        "amount": "7",
    }
    assert platform.confirm(allocation, headers=stale).status_code == 403
    entries = platform.journal.entries()
    assert [(entry["outcome"], entry["channel"]) for entry in entries] == [
        ("accepted", "cli"),
        ("applied", "cli"),
        ("refused", "cli"),
    ]


@pytest.mark.parametrize(
    ("token", "interfaces"),
    [
        ("console", ["console"]),
        ("console", ["agent"]),
        ("console", ["cli", "cli"]),
        ("project token of demo", ["cli"]),
    ],
)
def test_only_a_console_token_names_the_command_line_interface(
    platform_demo: Platform, token: str, interfaces: list[str]
) -> None:
    platform = platform_demo
    headers = list(_headers(platform, _ALICE, token).items())
    headers += [("x-heartwood-interface", interface) for interface in interfaces]
    response = platform.confirm({"kind": "session.launch", "project": "demo"}, headers=headers)
    assert response.status_code == 400
    assert platform.journal.entries() == []


def test_a_created_project_stays_applied_when_its_scope_cannot_be_created(
    platform_demo: Platform, caplog: pytest.LogCaptureFixture
) -> None:
    platform = platform_demo
    del platform.keycloak.clients["uuid-cli"]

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
    assert platform.journal.entries()[-1]["outcome"] == "applied"
    assert "the setup of the created project fresh failed" in caplog.text
    assert "LookupError heartwood-cli" in caplog.text
