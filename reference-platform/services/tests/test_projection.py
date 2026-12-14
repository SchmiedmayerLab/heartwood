# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""The platform projection: a person's own projects and sessions, their states and offers."""

from __future__ import annotations

import json
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path
from threading import Event
from typing import Any

import pytest
from heartwood_platform.control import proposals
from heartwood_platform.control.effects import session_effects
from heartwood_platform.control.gateways import GatewayPods
from heartwood_platform.control.projection import offered_kinds, session_view
from heartwood_platform.control.registry import Project, RegistryState, Session
from test_control_app import _ALICE, _BOB, _NOW, Platform, _id
from test_gateways import _LIMITS

from heartwood.schemas.platform_projection import (
    SESSION_STATE_LABELS,
    SESSION_STATES,
    OfferedOperation,
    PlatformProject,
    PlatformProjection,
    SessionState,
)

_CAROL = "0b9f5d1e-7c64-4f0e-9d53-6f6f3f0f1a03"
_FIXTURE = (
    Path(__file__).resolve().parents[3]
    / "fixtures"
    / "synthetic"
    / "platform-contract"
    / "platform-projection.json"
)
_SESSION = Session("0123456789abcdef", _ALICE, "demo", _NOW - timedelta(days=1))
_ORIGIN = "https://0123456789abcdef.sessions.example.test"
_STARTED = "2026-11-19T11:30:00Z"


@pytest.fixture
def platform(tmp_path: Path) -> Platform:
    return Platform(tmp_path)


def _projection(platform: Platform, subject: str) -> dict[str, Any]:
    response = platform.client.get("/v1/projects", headers=platform.console(subject))
    assert response.status_code == 200, response.text
    body = response.json()
    PlatformProjection.model_validate_json(response.content)
    assert isinstance(body, dict)
    return body


def _pod(
    *,
    started: str = _STARTED,
    phase: str = "Pending",
    conditions: tuple[str, ...] = (),
    deleting: bool = False,
    waiting: str | None = None,
) -> dict[str, Any]:
    metadata: dict[str, Any] = {"creationTimestamp": started, "uid": "uid-1"}
    if deleting:
        metadata["deletionTimestamp"] = "2026-11-19T11:59:00Z"
    status: dict[str, Any] = {
        "phase": phase,
        "conditions": [{"type": name, "status": "True"} for name in conditions],
    }
    if waiting is not None:
        status["containerStatuses"] = [
            {"name": "gateway", "state": {"waiting": {"reason": waiting}}}
        ]
    return {"metadata": metadata, "status": status}


def _state(pod: dict[str, Any] | None) -> dict[str, Any]:
    view = session_view(_SESSION, pod, _LIMITS, _NOW, _ORIGIN)
    return view.model_dump(mode="json", exclude={"session_id", "origin"})


def test_states_follow_the_shared_vocabulary() -> None:
    assert SESSION_STATES == ("starting", "running", "draining", "stopping", "stopped", "failed")
    assert set(SESSION_STATE_LABELS) == set(SESSION_STATES)


def test_a_person_sees_only_their_own_projects_and_their_own_session(platform: Platform) -> None:
    assert platform.confirm(
        {"kind": "session.launch", "project": "demo"},
        headers=platform.console(_ALICE),
    ).is_success

    alice = _projection(platform, _ALICE)
    assert alice["researcher"] == _id(_ALICE)
    assert [project["project_id"] for project in alice["projects"]] == ["demo", "other"]
    demo, other = alice["projects"]
    assert demo["role"] == "researcher"
    assert demo["session"]["state"] == "starting"
    assert demo["session"]["startup"] == {
        "step": 1,
        "steps": 3,
        "description": "Waiting for a node",
    }
    assert (
        demo["session"]["origin"]
        == f"https://{demo['session']['session_id']}.sessions.example.test"
    )
    assert [item["operation"] for item in demo["operations"]] == [
        {"kind": "session.stop", "project": "demo"},
        {"kind": "session.delete", "project": "demo"},
    ]
    assert other["session"] is None
    assert [item["operation"] for item in other["operations"]] == [
        {"kind": "session.launch", "project": "other"}
    ]

    # Bob is a member of demo only and sees no session of Alice's there.
    bob = _projection(platform, _BOB)
    assert bob["researcher"] == _id(_BOB)
    (project,) = bob["projects"]
    assert project["project_id"] == "demo"
    assert project["session"] is None
    assert alice["projects"][0]["session"]["session_id"] not in json.dumps(bob)
    # Somebody who is a member of no project sees none.
    assert _projection(platform, _CAROL)["projects"] == []


def test_polling_reuses_the_same_session_review_without_writes(
    platform: Platform, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = _projection(platform, _ALICE)["projects"]
    statements: list[str] = []
    change = platform.registry.change

    @contextmanager
    def traced() -> Iterator[RegistryState]:
        with change() as state:
            state.connection.set_trace_callback(statements.append)
            yield state

    monkeypatch.setattr(platform.registry, "change", traced)
    platform.now += timedelta(seconds=30)
    assert _projection(platform, _ALICE)["projects"] == first
    assert any("direct_proposal" in sql for sql in statements)
    assert not any(sql.startswith(("INSERT", "UPDATE", "DELETE")) for sql in statements)
    (offer,) = first[0]["operations"]
    confirmed = {key: offer[key] for key in ("operation", "proposal_sha256")}
    headers = platform.console(_ALICE)
    receipt = platform.client.post("/v1/operations", headers=headers, json=confirmed).json()
    accepted, applied = platform.journal.entries()
    assert receipt["proposal_sha256"] == accepted["proposal_sha256"] == offer["proposal_sha256"]
    assert accepted["sequence"] == applied["decision"]
    assert receipt["sequence"] == applied["sequence"]


def test_explicit_reviews_cannot_evict_a_project_offer(
    platform: Platform, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(proposals, "PROPOSALS_PER_REQUESTER", 1)
    headers = platform.console(_ALICE)
    projects = _projection(platform, _ALICE)["projects"]
    (offer,) = projects[0]["operations"]
    for project in projects:
        operation = project["operations"][0]["operation"]
        assert (
            platform.client.post(
                "/v1/operations/proposals", headers=headers, json=operation
            ).status_code
            == 200
        )
    assert _projection(platform, _ALICE)["projects"] == projects
    confirmation = {key: offer[key] for key in ("operation", "proposal_sha256")}
    receipt = platform.client.post("/v1/operations", headers=headers, json=confirmation).json()
    assert receipt["proposal_sha256"] == offer["proposal_sha256"]


def test_a_stop_waiting_on_a_replaced_session_refuses_its_old_offer(
    platform: Platform, monkeypatch: pytest.MonkeyPatch
) -> None:
    headers = platform.console(_ALICE)
    first = platform.launch(_ALICE, "demo")["session"]
    offers = _projection(platform, _ALICE)["projects"][0]["operations"]
    stop = next(offer for offer in offers if offer["operation"]["kind"] == "session.stop")
    confirmed = {key: stop[key] for key in ("operation", "proposal_sha256")}
    waiting = Event()
    serialized = platform.launches.serialized

    @contextmanager
    def observed(subject: str, project: str) -> Iterator[None]:
        waiting.set()
        with serialized(subject, project):
            yield

    monkeypatch.setattr(platform.launches, "serialized", observed)
    with ThreadPoolExecutor(1) as pool:
        with serialized(_ALICE, "demo"):
            future = pool.submit(
                platform.client.post, "/v1/operations", headers=headers, json=confirmed
            )
            assert waiting.wait(5)
            # The earlier action can finish replacing the session before the stop is decided.
            assert platform.journal.entries() == []
            platform.launches.delete(_ALICE, "demo")
            assert platform.launch(_ALICE, "demo")["session"] != first
        refused = future.result(timeout=5)
    assert refused.status_code == 409
    assert [entry["outcome"] for entry in platform.journal.entries()] == ["refused"]


def test_the_projection_follows_stop_and_delete(platform: Platform) -> None:
    headers = platform.console(_ALICE)
    for kind in ("session.launch", "session.stop"):
        response = platform.confirm({"kind": kind, "project": "demo"}, headers=headers)
        assert response.status_code == 200, response.text
    demo = _projection(platform, _ALICE)["projects"][0]
    assert demo["session"]["state"] == "stopped"
    assert [item["operation"]["kind"] for item in demo["operations"]] == [
        "session.launch",
        "session.delete",
    ]
    response = platform.confirm({"kind": "session.delete", "project": "demo"}, headers=headers)
    assert response.status_code == 200, response.text
    assert _projection(platform, _ALICE)["projects"][0]["session"] is None


def test_retiring_gateway_projects_only_its_cleanup_controls(platform: Platform) -> None:
    session = platform.launch(_BOB, "demo")["session"]
    pod = platform.kubernetes.kind("Pod", "heartwood-sessions")[f"hw-gw-{session}"]
    pod["status"] = _pod(phase="Running", conditions=("PodScheduled", "Initialized", "Ready"))[
        "status"
    ]
    headers = platform.console(_BOB)
    (healthy,) = _projection(platform, _BOB)["projects"]
    assert healthy["session"]["origin"] == platform.launches.origin(session)
    with platform.registry.change() as state:
        state.remove_member(_BOB, "demo")
        state.advance_revision()
        state.add_member(_BOB, "demo", "researcher")

    for expected_state, expected_kinds in (
        ("running", ["session.stop", "session.delete"]),
        ("stopped", ["session.delete"]),
    ):
        (project,) = _projection(platform, _BOB)["projects"]
        assert project["session"]["session_id"] == session
        assert project["session"]["state"] == expected_state
        assert project["session"]["origin"] is None
        offers = project["operations"]
        assert [offer["operation"]["kind"] for offer in offers] == expected_kinds
        confirmation = {key: offers[0][key] for key in ("operation", "proposal_sha256")}
        result = platform.client.post("/v1/operations", headers=headers, json=confirmation)
        assert result.status_code == 200
        assert result.json()["outcome"] == "applied"

    (cleaned,) = _projection(platform, _BOB)["projects"]
    assert cleaned["session"] is None
    assert [offer["operation"]["kind"] for offer in cleaned["operations"]] == ["session.launch"]


def test_an_owner_sees_the_owner_role(platform: Platform) -> None:
    with platform.registry.change() as state:
        state.set_role(_BOB, "demo", "owner")
    assert _projection(platform, _BOB)["projects"][0]["role"] == "owner"


def test_the_starting_pod_reports_each_step_until_it_is_ready() -> None:
    steps = [
        ((), 1, "Waiting for a node"),
        (("PodScheduled",), 2, "Preparing the gateway"),
        (("PodScheduled", "Initialized"), 3, "Starting the gateway"),
    ]
    for conditions, step, description in steps:
        state = _state(_pod(conditions=conditions))
        assert state["state"] == "starting"
        assert state["startup"] == {"step": step, "steps": 3, "description": description}
        assert state["started_at"] == _STARTED
        assert state["ends_at"] == "2026-11-19T12:30:00Z"
    ready = _state(_pod(phase="Running", conditions=("PodScheduled", "Initialized", "Ready")))
    assert ready == {
        "state": "running",
        "started_at": _STARTED,
        "ends_at": "2026-11-19T12:30:00Z",
        "startup": None,
        "failure": None,
    }


def test_a_session_without_a_pod_is_stopped_and_one_being_deleted_is_stopping() -> None:
    assert _state(None)["state"] == "stopped"
    stopping = _state(_pod(phase="Running", conditions=("Ready",), deleting=True))
    assert stopping["state"] == "stopping"
    assert stopping["ends_at"] is None


@pytest.mark.parametrize(
    ("pod", "failure"),
    [
        (_pod(phase="Failed"), "The gateway stopped."),
        (_pod(phase="Succeeded"), "The gateway stopped."),
        (_pod(waiting="ImagePullBackOff"), "The gateway image cannot be pulled."),
        (_pod(waiting="ErrImagePull"), "The gateway image cannot be pulled."),
        (_pod(waiting="CreateContainerConfigError"), "The gateway container cannot be created."),
        (_pod(phase="Running", waiting="CrashLoopBackOff"), "The gateway exits after it starts."),
    ],
)
def test_a_pod_that_cannot_serve_is_failed_with_its_reason(
    pod: dict[str, Any], failure: str
) -> None:
    state = _state(pod)
    assert (state["state"], state["failure"]) == ("failed", failure)


def test_a_container_that_waits_for_an_ordinary_reason_is_still_starting() -> None:
    assert _state(_pod(waiting="ContainerCreating"))["state"] == "starting"


def test_a_pod_past_its_maximum_duration_is_draining_until_the_grace_ends() -> None:
    # The pod started 3600 seconds before now, the maximum of the limits.
    state = _state(_pod(started="2026-11-19T11:00:00Z", phase="Running", conditions=("Ready",)))
    assert state["state"] == "draining"
    assert state["ends_at"] == "2026-11-19T12:02:00Z"


def test_a_pod_past_its_maximum_that_never_became_ready_is_still_starting() -> None:
    state = _state(_pod(started="2026-11-19T11:00:00Z", conditions=("PodScheduled",)))
    assert state["state"] == "starting"
    assert state["ends_at"] == "2026-11-19T12:02:00Z"
    failed = _state(_pod(started="2026-11-19T11:00:00Z", waiting="ImagePullBackOff"))
    assert (failed["state"], failed["ends_at"]) == ("failed", "2026-11-19T12:02:00Z")


def test_a_ready_pod_whose_probe_fails_waits_for_its_readiness() -> None:
    state = _state(_pod(phase="Running", conditions=("PodScheduled", "Initialized")))
    assert state["startup"] == {"step": 3, "steps": 3, "description": "Starting the gateway"}


def offered(project: str, state: SessionState | None) -> tuple[OfferedOperation, ...]:
    """Represent a reviewed session offer in the shared synthetic fixture."""
    return tuple(
        OfferedOperation.model_validate(
            {
                "operation": {"project": project, "kind": kind},
                "effects": session_effects(kind, project, None, exists=state is not None),
                "proposal_sha256": "a" * 64,
            }
        )
        for kind in offered_kinds(state)
    )


def test_each_state_offers_its_operations() -> None:
    kinds = {
        state: [item.operation.kind for item in offered("demo", state)]
        for state in (None, *SESSION_STATES)
    }
    assert kinds == {
        None: ["session.launch"],
        "starting": ["session.stop", "session.delete"],
        "running": ["session.stop", "session.delete"],
        "draining": ["session.stop", "session.delete"],
        "stopping": ["session.delete"],
        "stopped": ["session.launch", "session.delete"],
        "failed": ["session.stop", "session.delete"],
    }
    # A first launch says that it creates the session; a later one that it keeps its files.
    assert "Creates your session" in offered("demo", None)[0].effects[0]
    assert "files" in offered("demo", "stopped")[0].effects[0]


def test_only_a_console_token_reads_the_projection(platform: Platform) -> None:
    assert platform.client.get("/v1/projects").status_code == 401
    response = platform.client.get("/v1/projects", headers=platform.researcher(_ALICE, "demo"))
    assert response.status_code == 403
    assert response.json() == {"error": "the projects of a person need a console token"}


def test_a_projection_outside_its_schema_is_refused_without_its_content(
    platform: Platform, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert platform.confirm(
        {"kind": "session.launch", "project": "demo"},
        headers=platform.console(_ALICE),
    ).is_success
    # An origin template without https gives origins the projection does not carry.
    monkeypatch.setattr(GatewayPods, "origin", lambda _self, session: f"http://{session}.test")
    response = platform.client.get("/v1/projects", headers=platform.console(_ALICE))
    assert response.status_code == 503
    assert response.json() == {"error": "the projects cannot be shown"}


def test_more_memberships_than_the_projection_lists_are_refused(platform: Platform) -> None:
    platform.registry.synchronize(
        [Project(f"p{index}", "grant", "policy-1", frozenset({_CAROL})) for index in range(201)]
    )
    response = platform.client.get("/v1/projects", headers=platform.console(_CAROL))
    assert response.status_code == 503


def _fixture_projection() -> PlatformProjection:
    """One project for each state, and one without a session, at the fixed time."""
    pods: list[tuple[str, dict[str, Any] | None]] = [
        ("analysis", _pod(conditions=("PodScheduled",))),
        ("cohort", _pod(phase="Running", conditions=("PodScheduled", "Initialized", "Ready"))),
        ("imaging", _pod(started="2026-11-19T11:00:00Z", phase="Running", conditions=("Ready",))),
        ("notes", _pod(phase="Running", conditions=("Ready",), deleting=True)),
        ("survey", None),
        ("trial", _pod(waiting="ImagePullBackOff")),
    ]
    projects = [
        PlatformProject(
            project_id="demo",
            role="owner",
            session=None,
            operations=offered("demo", None),
        )
    ]
    for index, (project, pod) in enumerate(pods):
        session = Session(f"{index + 1:016x}", _ALICE, project, _NOW)
        view = session_view(
            session, pod, _LIMITS, _NOW, f"https://{session.id}.sessions.example.test"
        )
        projects.append(
            PlatformProject(
                project_id=project,
                role="researcher",
                session=view,
                operations=offered(project, view.state),
            )
        )
    return PlatformProjection(observed_at=_NOW, researcher=_id(_ALICE), projects=tuple(projects))


def test_the_shared_fixture_is_what_the_control_service_projects() -> None:
    """The browser tests render the same file; regenerate it from this projection."""
    expected = _fixture_projection().model_dump(mode="json")
    assert json.loads(_FIXTURE.read_text(encoding="utf-8")) == expected
    assert {project["session"]["state"] for project in expected["projects"][1:]} == set(
        SESSION_STATES
    )
