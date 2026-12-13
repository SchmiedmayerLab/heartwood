# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""The administration document and the proposals of direct changes for the console."""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from heartwood_platform.control.__main__ import ProjectSettings
from heartwood_platform.control.budgets import Allocation, Ledger
from heartwood_platform.control.registry import Project
from test_control_app import _ALICE, _BOB, _NOW, Platform, _id
from test_operations import _ADMIN, _FORMER, _OUTSIDER, _OWNER, _platform

from heartwood.schemas.platform_administration import PlatformAdministration

_FIXTURE = (
    Path(__file__).resolve().parents[3]
    / "fixtures"
    / "synthetic"
    / "platform-contract"
    / "platform-administration.json"
)
_CREATE = {
    "kind": "project.create",
    "project": "fresh",
    "billing_attribution_ref": "grant-f",
    "policy_ref": "policy-1",
}
_ALLOCATE = {"kind": "allocation.set", "project": "demo", "category": "compute", "amount": "70"}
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


def test_an_administrator_sees_every_project_with_the_changes_offered() -> None:
    document = _fixture_document()
    assert document == json.loads(_FIXTURE.read_text(encoding="utf-8"))


def _fixture_document() -> dict[str, Any]:
    """The document of the shared fixture, built from a registry in its state."""
    import tempfile

    with tempfile.TemporaryDirectory() as directory:
        platform = _platform(Path(directory))
        with platform.registry.change() as state:
            state.add_member(_ADMIN, "demo", "owner")
            state.create_project(Project("fresh", "grant-f", "policy-1"))
            Ledger.set_allocation(state.connection, Allocation("demo", "compute", Decimal("40")))
        return _document(platform, _ADMIN)


@pytest.mark.parametrize(
    ("subject", "projects", "roles"),
    [
        (_ADMIN, ["demo", "other"], {"demo": None, "other": None}),
        (_OWNER, ["demo"], {"demo": "owner"}),
        (_ALICE, ["demo", "other"], {"demo": "researcher", "other": "researcher"}),
        (_OUTSIDER, [], {}),
    ],
)
def test_each_person_sees_their_projects_and_only_an_administrator_is_offered_changes(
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
        assert project["changes"] == (["allocation.set"] if administrator else [])
    if "demo" in projects:
        demo = _projects(document)["demo"]
        # Owners come first, then researchers, each by identifier.
        assert demo["members"][0] == {"researcher": _id(_OWNER), "role": "owner"}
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
    document = _document(platform, _ADMIN)
    assert document["administration"] is False
    assert document["changes"] == []
    assert [project["changes"] for project in document["projects"]] == [[], []]
    assert len(document["projects"]) == 2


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
    applied = platform.client.post(
        "/v1/operations", json=operation, headers=platform.console(subject)
    )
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


def test_a_proposal_refuses_a_stale_sign_in_and_other_kinds(platform: Platform) -> None:
    before = _state(platform)
    stale = _propose(platform, _ADMIN, _ALLOCATE, auth_time=_STALE)
    assert stale.status_code == 403
    assert stale.json()["code"] == "sign-in-not-recent"
    for operation in (
        {"kind": "member.remove", "project": "demo", "researcher": _id(_BOB)},
        {"kind": "session.launch", "project": "demo"},
    ):
        refused = _propose(platform, _OWNER, operation)
        assert refused.status_code == 422
        assert refused.json() == {"error": f"the platform proposes no {operation['kind']}"}
    assert _state(platform) == before


def test_a_proposal_of_an_existing_project_is_refused(platform: Platform) -> None:
    refused = _propose(platform, _ADMIN, {**_CREATE, "project": "demo"})
    assert refused.status_code == 409
    assert refused.json() == {"error": "the project exists"}


def test_a_project_added_to_the_chart_after_seeding_is_reserved(tmp_path: Path) -> None:
    demo = ProjectSettings(id="demo", billing_attribution_ref="grant-demo", policy_ref="policy-1")
    administrators = frozenset({_ADMIN})
    original = Platform(tmp_path, chart_projects=(demo,), administrators=administrators)
    assert _propose(original, _ADMIN, _CREATE).status_code == 200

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
        "/v1/operations", json=_CREATE, headers=restarted.console(_ADMIN)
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
