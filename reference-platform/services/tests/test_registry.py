# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

from __future__ import annotations

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from heartwood_platform.control.registry import NotAMemberError, Project, Registry

_DEMO = Project("demo", "grant-demo", "policy-1", frozenset({"alice", "bob"}))
_OTHER = Project("other", "grant-other", "policy-1", frozenset({"alice"}))


@pytest.fixture
def registry(tmp_path: Path) -> Registry:
    registry = Registry(tmp_path / "control.sqlite3")
    registry.synchronize([_DEMO, _OTHER])
    return registry


def test_members_see_only_their_projects(registry: Registry) -> None:
    assert [project.id for project in registry.projects_of("alice")] == ["demo", "other"]
    assert [project.id for project in registry.projects_of("bob")] == ["demo"]
    assert registry.projects_of("mallory") == []
    assert registry.project("bob", "demo").billing_attribution_ref == "grant-demo"


@pytest.mark.parametrize(("subject", "project"), [("bob", "other"), ("alice", "missing")])
def test_other_projects_are_refused_alike(registry: Registry, subject: str, project: str) -> None:
    with pytest.raises(NotAMemberError):
        registry.project(subject, project)


def test_synchronization_replaces_projects_and_members_and_keeps_sessions(
    registry: Registry,
) -> None:
    session = registry.session("bob", "demo", create=True)

    registry.synchronize([Project("demo", "grant-new", "policy-2", frozenset({"alice"}))])

    assert registry.projects_of("bob") == []
    assert [project.id for project in registry.projects_of("alice")] == ["demo"]
    assert registry.project("alice", "demo").billing_attribution_ref == "grant-new"
    assert registry.session("bob", "demo") == session


def test_session_is_created_once_and_survives_a_restart(registry: Registry, tmp_path: Path) -> None:
    assert registry.session("alice", "demo") is None

    session = registry.session("alice", "demo", create=True)

    assert session is not None
    assert len(session.id) == 16
    assert registry.session("alice", "demo", create=True) == session
    assert registry.session("alice", "other", create=True) != session
    assert Registry(tmp_path / "control.sqlite3").session("alice", "demo") == session

    registry.delete_session("alice", "demo")
    assert registry.session("alice", "demo") is None


def test_concurrent_launches_share_one_session(registry: Registry) -> None:
    with ThreadPoolExecutor(max_workers=8) as pool:
        sessions = list(
            pool.map(lambda _: registry.session("alice", "demo", create=True), range(32))
        )

    assert len({session.id for session in sessions if session is not None}) == 1


def test_owners_are_members_with_the_owner_role(tmp_path: Path) -> None:
    registry = Registry(tmp_path / "control.sqlite3")
    registry.synchronize(
        [
            Project(
                "demo", "grant", "policy", frozenset({"alice", "bob"}), frozenset({"bob", "carol"})
            )
        ]
    )

    with registry.change() as state:
        roles = {subject: state.role(subject, "demo") for subject in ("alice", "bob", "carol")}
        assert state.role("mallory", "demo") is None
    assert roles == {"alice": "researcher", "bob": "owner", "carol": "owner"}
    assert [project.id for project in registry.projects_of("carol")] == ["demo"]


def test_a_failed_change_leaves_the_registry_unchanged(registry: Registry) -> None:
    def remove_and_fail() -> None:
        with registry.change() as state:
            state.remove_member("bob", "demo")
            raise RuntimeError

    with pytest.raises(RuntimeError):
        remove_and_fail()
    assert registry.is_member("bob", "demo")
    with pytest.raises(NotAMemberError), registry.change() as state:
        state.set_role("mallory", "demo", "owner")


@pytest.mark.parametrize(
    "columns", ["project_id TEXT, subject TEXT", "project_id TEXT, subject TEXT, role TEXT"]
)
def test_a_registry_without_member_roles_or_their_start_is_refused(
    tmp_path: Path, columns: str
) -> None:
    database = tmp_path / "control.sqlite3"
    with sqlite3.connect(database) as connection:
        connection.execute(f"CREATE TABLE member ({columns})")
    with pytest.raises(ValueError, match="predates the current member records"):
        Registry(database)


def test_a_member_who_joins_again_has_a_new_start(tmp_path: Path) -> None:
    registry = Registry(tmp_path / "control.sqlite3")
    registry.synchronize([Project("demo", "grant", "policy", frozenset({"bob"}))])
    with registry.change() as state:
        first = state.member_since("bob", "demo")
        state.remove_member("bob", "demo")
        state.advance_revision()
        state.add_member("bob", "demo", "researcher")
        again = state.member_since("bob", "demo")
        assert state.member_since("mallory", "demo") is None
    assert first is not None
    assert again is not None
    assert again > first
