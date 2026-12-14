# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""The administration document and the proposals of direct changes for the console."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from heartwood_platform.control.__main__ import ProjectSettings
from heartwood_platform.control.budgets import Allocation, Ledger
from heartwood_platform.control.registry import Project
from test_control_app import _ALICE, _BOB, _NOW, Platform, _id
from test_invitations import _redeem
from test_operations import _ADMIN, _FORMER, _OUTSIDER, _OWNER, _platform

from heartwood.schemas.platform_administration import PlatformAdministration

_CREATE = {
    "kind": "project.create",
    "project": "fresh",
    "billing_attribution_ref": "grant-f",
    "policy_ref": "policy-1",
}
_ALLOCATE = {"kind": "allocation.set", "project": "demo", "category": "compute", "amount": "70"}
_INVITE = {
    "kind": "member.invite",
    "project": "demo",
    "role": "researcher",
    "email": "new@example.test",
}
_MEMBER_CHANGES = {"member.invite", "invitation.revoke", "member.remove", "role.set"}
_STALE = int(_NOW.timestamp()) - 901


@pytest.fixture
def platform(tmp_path: Path) -> Platform:
    return _platform(tmp_path)


def _document(platform: Platform, subject: str, **claims: object) -> dict[str, Any]:
    answer = platform.client.get("/v1/administration", headers=platform.console(subject, **claims))
    assert answer.status_code == 200, answer.text
    document = answer.json()
    PlatformAdministration.model_validate_json(answer.content)
    assert isinstance(document, dict)
    return document


def _projects(document: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {project["project_id"]: project for project in document["projects"]}


# The document


def test_an_administrator_sees_budgets_and_projects_without_members(platform: Platform) -> None:
    with platform.registry.change() as state:
        state.add_member(_ADMIN, "demo", "owner")
        state.create_project(Project("fresh", "grant-f", "policy-1"))
        Ledger.set_allocation(state.connection, Allocation("demo", "compute", Decimal("40")))
    document = _document(platform, _ADMIN)
    projects = _projects(document)
    assert list(projects) == ["demo", "fresh", "other"]
    assert projects["demo"]["role"] == "owner"
    assert document["unit"] == "USD"
    assert projects["demo"]["budgets"][0] == {
        "category": "compute",
        "allocated": "40",
        "reserved": "0",
        "spent": "0",
        "available": "40",
    }
    assert projects["fresh"]["members"] == projects["fresh"]["budgets"] == []
    assert document["request_kinds"] == []


@pytest.mark.parametrize(
    ("subject", "projects", "roles"),
    [
        (_ADMIN, ["demo", "other"], {"demo": None, "other": None}),
        (_OWNER, ["demo"], {"demo": "owner"}),
        (_ALICE, ["demo", "other"], {"demo": "researcher", "other": "researcher"}),
        (_OUTSIDER, [], {}),
    ],
)
def test_each_person_sees_their_projects_and_the_changes_their_role_allows(
    platform: Platform, subject: str, projects: list[str], roles: dict[str, str | None]
) -> None:
    document = _document(platform, subject)
    assert [project["project_id"] for project in document["projects"]] == projects
    assert {key: value["role"] for key, value in _projects(document).items()} == roles
    administrator = subject == _ADMIN
    assert document["administrator"] is administrator
    assert document["administration"] is True
    assert document["changes"] == (["project.create"] if administrator else [])
    for project in document["projects"]:
        direct = set(project["changes"])
        assert ("allocation.set" in direct) is administrator
        assert (direct & _MEMBER_CHANGES) == (
            _MEMBER_CHANGES if administrator or project["role"] == "owner" else set()
        )
    if "demo" in projects:
        demo = _projects(document)["demo"]
        # Owners come first, then researchers, each by identifier.
        assert demo["members"][0]["researcher"] == _id(_OWNER)
        assert demo["members"][0]["role"] == "owner"
        researchers = [member["researcher"] for member in demo["members"][1:]]
        assert researchers == sorted(researchers)
        assert {member["researcher"] for member in demo["members"]} == {
            _id(_OWNER),
            _id(_ALICE),
            _id(_BOB),
            _id(_FORMER),
        }
        assert [budget["category"] for budget in demo["budgets"]] == ["compute", "inference"]


def test_a_former_member_no_longer_sees_the_project(platform: Platform) -> None:
    with platform.registry.change() as state:
        state.remove_member(_FORMER, "demo")
    assert _document(platform, _FORMER)["projects"] == []


def test_the_values_mode_shows_the_projects_without_any_change(tmp_path: Path) -> None:
    platform = _platform(tmp_path, managed=False)
    platform.launch(_BOB, "demo")
    document = _document(platform, _ADMIN)
    assert document["administration"] is False
    assert document["changes"] == []
    assert [project["changes"] for project in document["projects"]] == [[], []]
    assert document["request_kinds"] == []
    assert all(
        not project["request_kinds"] and not project["invitations"]
        for project in document["projects"]
    )
    demo = _projects(document)["demo"]
    bob = next(member for member in demo["members"] if member["researcher"] == _id(_BOB))
    assert {offer["operation"]["kind"] for offer in bob["offers"]} == {
        "session.stop",
        "session.delete",
    }
    assert len(document["projects"]) == 2


def _invite(platform: Platform, issuer: str) -> dict[str, Any]:
    answer = platform.confirm(_INVITE, headers=platform.console(issuer))
    assert answer.status_code == 200, answer.text
    invitation = answer.json()["invitation"]
    assert isinstance(invitation, dict)
    return invitation


def test_open_invitations_show_safe_metadata_and_only_the_issuers_replace_offer(
    platform: Platform,
) -> None:
    expired = _invite(platform, _OWNER)
    platform.now += timedelta(hours=73)
    revoked = _invite(platform, _OWNER)
    response = platform.confirm(
        {"kind": "invitation.revoke", "project": "demo", "invitation": revoked["id"]},
        headers=platform.console(_OWNER),
    )
    assert response.status_code == 200
    owner_invite = _invite(platform, _OWNER)
    administrator_invite = _invite(platform, _ADMIN)

    for subject in (_OWNER, _ADMIN, _ALICE):
        demo = _projects(_document(platform, subject))["demo"]
        actual = {item["id"]: item for item in demo["invitations"]}
        expected = {
            item["id"]: {
                "id": item["id"],
                "role": "researcher",
                "inviter": _id(issuer),
                "expires_at": item["expires_at"].replace("+00:00", "Z"),
                "allow_replace": issuer == subject,
            }
            for issuer, item in ((_OWNER, owner_invite), (_ADMIN, administrator_invite))
        }
        assert actual == (expected if subject in (_OWNER, _ADMIN) else {})
        assert ("invitation.replace" in demo["changes"]) is (subject in (_OWNER, _ADMIN))
        assert expired["id"] not in actual
        assert revoked["id"] not in actual


@pytest.mark.parametrize("subject", [_ADMIN, _OWNER, _ALICE])
def test_only_an_administrator_sees_member_sessions_and_targeted_offers(
    platform: Platform, subject: str
) -> None:
    platform.launch(_BOB, "demo")
    demo = _projects(_document(platform, subject))["demo"]
    members = {member["researcher"]: member for member in demo["members"]}
    if subject != _ADMIN:
        assert all(
            "session" not in member and "offers" not in member for member in members.values()
        )
        return
    bob = members[_id(_BOB)]
    assert bob["session"] is True
    assert members[_id(_ALICE)]["session"] is False
    assert members[_id(_ALICE)]["offers"] == []
    offers = bob["offers"]
    assert [offer["operation"] for offer in offers] == [
        {"kind": kind, "project": "demo", "researcher": _id(_BOB)}
        for kind in ("session.stop", "session.delete")
    ]
    assert all(_id(_BOB) in offer["effects"][0] for offer in offers)
    stop, _ = offers
    confirmation = {key: stop[key] for key in ("operation", "proposal_sha256")}
    receipt = platform.client.post(
        "/v1/operations", headers=platform.console(subject), json=confirmation
    ).json()
    assert receipt["proposal_sha256"] == stop["proposal_sha256"]
    applied = platform.journal.entries()[receipt["sequence"]]
    accepted = platform.journal.entries()[applied["decision"]]
    assert accepted["actor"] == _id(subject)
    assert accepted["operation"] == stop["operation"]
    assert accepted["proposal_sha256"] == stop["proposal_sha256"]


def test_request_kinds_match_discovery_and_name_the_project_decider(platform: Platform) -> None:
    for subject in (_OWNER, _ADMIN, _ALICE, _OUTSIDER):
        document = _document(platform, subject)
        assert document["request_kinds"] == (
            [{"kind": "project.request", "deciding_role": "administrator"}]
            if subject in (_OWNER, _ALICE)
            else []
        )
        for project in document["projects"]:
            kinds = platform.client.get(
                f"/v1/projects/{project['project_id']}/request-kinds",
                headers=platform.console(subject),
            )
            assert kinds.status_code == 200
            assert project["request_kinds"] == [
                kind for kind in kinds.json()["request_kinds"] if kind["kind"] != "project.request"
            ]


def test_a_project_token_reads_no_administration(platform: Platform) -> None:
    platform.launch(_ALICE, "demo")
    refused = platform.client.get("/v1/administration", headers=platform.researcher(_ALICE, "demo"))
    assert refused.status_code == 403
    assert refused.json() == {"error": "the administration of a person needs a console token"}


def test_a_registry_beyond_the_documents_bounds_answers_503(platform: Platform) -> None:
    with platform.registry.change() as state:
        for index in range(200):
            state.create_project(Project(f"p{index}", "grant", "policy-1"))
    answer = platform.client.get("/v1/administration", headers=platform.console(_ADMIN))
    assert answer.status_code == 503
    assert answer.json() == {"error": "the projects cannot be shown"}
    # A member of two of the projects still sees them.
    assert len(_document(platform, _ALICE)["projects"]) == 2


# Proposals of direct changes


def _propose(platform: Platform, subject: str, operation: dict[str, Any], **claims: object) -> Any:  # noqa: ANN401
    return platform.client.post(
        "/v1/operations/proposals", json=operation, headers=platform.console(subject, **claims)
    )


def _state(platform: Platform) -> tuple[int, bool, Decimal]:
    # The journal reads in a transaction of its own, after the registry's has ended.
    with platform.registry.change() as state:
        found = state.has_project("fresh")
        allocated = Ledger.allocated(state.connection, "demo", "compute")
    return len(platform.journal.entries()), found, allocated


@pytest.mark.parametrize("operation", [_CREATE, _ALLOCATE], ids=["create", "allocate"])
@pytest.mark.parametrize("subject", [_ADMIN, _OWNER, _ALICE, _FORMER, _OUTSIDER])
def test_a_proposal_decides_as_the_operation_does_and_changes_nothing(
    platform: Platform, subject: str, operation: dict[str, Any]
) -> None:
    before = _state(platform)
    proposed = _propose(platform, subject, operation)
    assert _state(platform) == before
    applied = platform.confirm(operation, headers=platform.console(subject))
    assert proposed.status_code == applied.status_code
    if proposed.status_code != 200:
        assert proposed.json() == applied.json()
        return
    assert proposed.json()["operation"] == operation
    assert proposed.json()["effects"]


def test_a_proposal_states_the_effects_of_each_kind(platform: Platform) -> None:
    created = _propose(platform, _ADMIN, _CREATE)
    assert created.json()["effects"] == [
        "Project fresh is created without members, with the billing attribution grant-f and"
        " the policy policy-1.",
        "A project created at run time has no bucket, datasets, client scope project-fresh or"
        " job policy, and a session in it launches only after its inference budget has an"
        " allocation.",
    ]
    allocated = _propose(platform, _ADMIN, _ALLOCATE)
    assert allocated.json()["effects"] == [
        "The compute allocation of demo changes from 50 to 70 USD."
    ]


def test_a_proposal_refuses_a_stale_sign_in_and_allows_a_members_session(
    platform: Platform,
) -> None:
    before = _state(platform)
    stale = _propose(platform, _ADMIN, _ALLOCATE, auth_time=_STALE)
    assert stale.status_code == 403
    assert stale.json()["code"] == "sign-in-not-recent"
    offer = _propose(platform, _OWNER, {"kind": "session.launch", "project": "demo"})
    assert offer.status_code == 200
    assert offer.json()["proposal_sha256"]
    assert _state(platform) == before


@pytest.mark.parametrize("subject", [_ADMIN, _OWNER, _ALICE, _FORMER, _OUTSIDER])
@pytest.mark.parametrize(
    "kind", ["member.invite", "member.remove", "role.set", "invitation.revoke"]
)
def test_member_proposals_match_run_keep_the_named_target_and_roll_back(
    platform: Platform, subject: str, kind: str
) -> None:
    with platform.registry.change() as state:
        state.remove_member(_FORMER, "demo")
    invitation = _invite(platform, _OWNER)
    operations = {
        "member.invite": _INVITE,
        "member.remove": {"kind": "member.remove", "project": "demo", "researcher": _id(_BOB)},
        "role.set": {
            "kind": "role.set",
            "project": "demo",
            "researcher": _id(_BOB),
            "role": "owner",
        },
        "invitation.revoke": {
            "kind": "invitation.revoke",
            "project": "demo",
            "invitation": invitation["id"],
        },
    }
    operation = operations[kind]
    before = _document(platform, _OWNER)
    journal = platform.journal.entries()
    proposed = _propose(platform, subject, operation)
    assert _document(platform, _OWNER) == before
    assert platform.journal.entries() == journal
    applied = platform.confirm(operation, headers=platform.console(subject))
    assert (
        proposed.status_code == applied.status_code == (200 if subject in (_OWNER, _ADMIN) else 403)
    )
    if proposed.status_code != 200:
        assert proposed.json() == applied.json()
        return
    assert set(proposed.json()) == {"operation", "effects", "proposal_sha256", "valid_until"}
    assert all(proposed.json()["operation"][field] == value for field, value in operation.items())
    effects = " ".join(proposed.json()["effects"])
    assert _INVITE["email"] not in effects
    assert invitation["code"] not in proposed.text
    if kind in ("member.remove", "role.set"):
        assert _id(_BOB) in effects


def test_a_replacement_proposal_preserves_the_code_and_only_its_issuer_can_rotate_it(
    platform: Platform,
) -> None:
    invitation = _invite(platform, _OWNER)
    operation = {"kind": "invitation.replace", "project": "demo", "invitation": invitation["id"]}
    denied = _propose(platform, _ADMIN, operation)
    assert denied.status_code == 404
    before = _document(platform, _OWNER)
    journal = platform.journal.entries()
    proposed = _propose(platform, _OWNER, operation)
    assert proposed.status_code == 200, proposed.text
    assert set(proposed.json()) == {"operation", "effects", "proposal_sha256", "valid_until"}
    assert proposed.json()["operation"] == operation
    assert invitation["code"] not in proposed.text
    assert _document(platform, _OWNER) == before
    assert platform.journal.entries() == journal
    recipient = {"email": _INVITE["email"], "email_verified": True}
    assert _redeem(platform, _OUTSIDER, invitation["code"], **recipient).status_code == 200

    # A second invitation rotates to a different code, leaving its metadata in place.
    invitation = _invite(platform, _OWNER)
    operation["invitation"] = invitation["id"]
    denied = _propose(platform, _ADMIN, operation)
    answer = platform.confirm(operation, headers=platform.console(_ADMIN))
    assert denied.status_code == answer.status_code == 404
    assert denied.json() == answer.json()
    answer = platform.confirm(operation, headers=platform.console(_OWNER))
    assert answer.status_code == 200
    replaced = answer.json()["invitation"]
    assert replaced["id"] == invitation["id"]
    assert replaced["expires_at"] == invitation["expires_at"]
    assert replaced["code"] != invitation["code"]
    assert _redeem(platform, _OUTSIDER, invitation["code"], **recipient).status_code == 404


def test_a_proposal_of_an_existing_project_is_refused(platform: Platform) -> None:
    refused = _propose(platform, _ADMIN, {**_CREATE, "project": "demo"})
    assert refused.status_code == 409
    assert refused.json() == {"error": "the project exists"}


def test_a_project_added_to_the_chart_after_seeding_is_reserved(tmp_path: Path) -> None:
    demo = ProjectSettings(id="demo", billing_attribution_ref="grant-demo", policy_ref="policy-1")
    administrators = frozenset({_ADMIN})
    original = Platform(tmp_path, chart_projects=(demo,), administrators=administrators)
    reviewed = _propose(original, _ADMIN, _CREATE)
    assert reviewed.status_code == 200

    fresh = ProjectSettings(id="fresh", billing_attribution_ref="chart-f", policy_ref="chart-p")
    restarted = Platform(tmp_path, chart_projects=(demo, fresh), administrators=administrators)
    before = _state(restarted)
    assert before == (0, False, Decimal(0))
    assert _propose(restarted, _ALICE, _CREATE).json() == {
        "error": "the operation needs the administrator role"
    }
    assert _propose(restarted, _ADMIN, _CREATE, auth_time=_STALE).json()["code"] == (
        "sign-in-not-recent"
    )
    proposed = _propose(restarted, _ADMIN, _CREATE)
    assert proposed.status_code == 409
    assert proposed.json() == {"error": "the project is configured in the chart"}
    assert _state(restarted) == before

    applied = restarted.client.post(
        "/v1/operations",
        headers=restarted.console(_ADMIN),
        json={"operation": _CREATE, "proposal_sha256": reviewed.json()["proposal_sha256"]},
    )
    assert applied.status_code == proposed.status_code
    assert applied.json() == proposed.json()
    assert _state(restarted) == (1, False, Decimal(0))
    assert restarted.journal.entries()[0]["outcome"] == "refused"


def test_the_values_mode_refuses_every_proposal(tmp_path: Path) -> None:
    platform = _platform(tmp_path, managed=False)
    for operation in (_CREATE, _ALLOCATE):
        refused = _propose(platform, _ADMIN, operation)
        assert refused.status_code == 403
        assert refused.json() == {"error": "the registry follows the chart values"}
