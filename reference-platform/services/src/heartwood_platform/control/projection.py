# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""The platform projection of one person: their projects, their sessions and what is offered.

The projection names only the caller's memberships and the caller's own session in each
project, so no request can read another person's sessions. A session's state comes
from its gateway pod as the cluster reports it:

- no pod: ``stopped``;
- a pod being deleted: ``stopping``;
- a pod that exited, or a container that cannot be pulled, created or kept running:
  ``failed``;
- a ready pod past the project's maximum duration, which the culler drains and stops
  within the drain grace: ``draining``;
- a ready pod: ``running``, and otherwise ``starting`` with the step it waits for, also
  when a running gateway's readiness probe fails for a while.

Each project lists the session operations the console may send for it, with their effects.
The control service still decides every operation when it arrives.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from heartwood.schemas.platform_projection import (
    OfferedOperation,
    PlatformProject,
    PlatformProjection,
    PlatformSession,
    SessionStartup,
    SessionState,
)
from heartwood_platform.control.gateways import GatewayPods
from heartwood_platform.control.idle import SessionLimits
from heartwood_platform.control.registry import Registry, Session

_FINISHED = frozenset({"Succeeded", "Failed"})
# The reasons for which a container waits that need a change before it can start.
_FAILURES = {
    "ErrImagePull": "The gateway image cannot be pulled.",
    "ImagePullBackOff": "The gateway image cannot be pulled.",
    "InvalidImageName": "The gateway image cannot be pulled.",
    "CreateContainerConfigError": "The gateway container cannot be created.",
    "CreateContainerError": "The gateway container cannot be created.",
    "RunContainerError": "The gateway container cannot be started.",
    "CrashLoopBackOff": "The gateway exits after it starts.",
}
# The steps of a gateway's start, by the pod condition that ends each one.
_STEPS = (
    ("PodScheduled", "Waiting for a node"),
    ("Initialized", "Preparing the gateway"),
    ("Ready", "Starting the gateway"),
)
_LAUNCH_FIRST = (
    "Creates your session in this project and reserves part of the project's inference "
    "budget for it until the session is deleted.",
    "Starts the session's gateway. The session opens when the gateway is ready.",
)
_LAUNCH = (
    "Starts the session's gateway with the session's files and settings.",
    "The session opens when the gateway is ready.",
)
_STOP = (
    "Stops the session's gateway, which ends a running agent turn.",
    "The session's files, settings and inference reservation stay for the next launch.",
)
_DELETE = (
    "Deletes the session with its files, workspace, model keys and settings. "
    "This cannot be undone.",
    "Settles the session's inference reservation with what the session incurred and "
    "releases the rest.",
)


def _offer(kind: str, project: str, effects: tuple[str, ...]) -> OfferedOperation:
    return OfferedOperation.model_validate(
        {"operation": {"kind": kind, "project": project}, "effects": effects}
    )


def offered(project: str, state: SessionState | None) -> tuple[OfferedOperation, ...]:
    """Return the session operations offered in a project for a session in ``state``.

    A project without a session offers its launch; a stopped session its launch and
    deletion; a stopping one only its deletion; any other its stop and deletion.
    """
    if state is None:
        return (_offer("session.launch", project, _LAUNCH_FIRST),)
    delete = _offer("session.delete", project, _DELETE)
    if state == "stopped":
        return (_offer("session.launch", project, _LAUNCH), delete)
    if state == "stopping":
        return (delete,)
    return (_offer("session.stop", project, _STOP), delete)


def _time(value: str) -> datetime:
    return datetime.fromisoformat(value)


def session_view(
    session: Session,
    pod: dict[str, Any] | None,
    limits: SessionLimits,
    now: datetime,
    origin: str | None,
) -> PlatformSession:
    """Return the state of a session from its gateway pod."""

    def made(state: SessionState, **details: object) -> PlatformSession:
        return PlatformSession.model_validate(
            {
                "session_id": session.id,
                "state": state,
                "origin": origin,
                "started_at": None,
                "ends_at": None,
                "startup": None,
                "failure": None,
                **details,
            }
        )

    if pod is None:
        return made("stopped")
    metadata, status = pod["metadata"], pod.get("status", {})
    started = _time(metadata["creationTimestamp"])
    if metadata.get("deletionTimestamp") is not None:
        return made("stopping", started_at=started)
    maximum = started + timedelta(seconds=limits.maximum_seconds)
    # The culler stops a gateway past its maximum within the drain grace, whatever it does.
    ends = maximum if now < maximum else maximum + timedelta(seconds=limits.drain_grace_seconds)
    if status.get("phase") in _FINISHED:
        return made("failed", started_at=started, failure="The gateway stopped.")
    for container in [
        *status.get("initContainerStatuses", []),
        *status.get("containerStatuses", []),
    ]:
        reason = container.get("state", {}).get("waiting", {}).get("reason")
        if reason in _FAILURES:
            return made("failed", started_at=started, ends_at=ends, failure=_FAILURES[reason])
    conditions = {
        condition.get("type"): condition.get("status") == "True"
        for condition in status.get("conditions", [])
    }
    if conditions.get("Ready", False):
        return made("draining" if now >= maximum else "running", started_at=started, ends_at=ends)
    # A pod that is not ready, also one that was ready before, waits for a step of its start.
    for step, (condition, description) in enumerate(_STEPS, start=1):
        if not conditions.get(condition, False):
            startup = SessionStartup(step=step, steps=len(_STEPS), description=description)
            return made("starting", started_at=started, ends_at=ends, startup=startup)
    raise AssertionError("the last step is the pod's readiness")


class Projections:
    """Builds the platform projection of a person from the registry and the gateway pods."""

    def __init__(
        self,
        registry: Registry,
        gateways: GatewayPods,
        limits: Callable[[str], SessionLimits],
        researcher_id: Callable[[str], str],
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        """Project the sessions that ``gateways`` runs under each project's ``limits``."""
        self._registry = registry
        self._gateways = gateways
        self._limits = limits
        self._researcher_id = researcher_id
        self._clock = clock

    def of(self, subject: str) -> PlatformProjection:
        """Return the projection of the person with ``subject``."""
        now = self._clock()
        projects = []
        for project, role, session in self._registry.memberships(subject):
            current = (
                None
                if session is None
                else session_view(
                    session,
                    self._gateways.pod_object(session.id),
                    self._limits(project),
                    now,
                    self._gateways.origin(session.id),
                )
            )
            projects.append(
                PlatformProject(
                    project_id=project,
                    role=role,
                    session=current,
                    operations=offered(project, None if current is None else current.state),
                )
            )
        return PlatformProjection(
            observed_at=now, researcher=self._researcher_id(subject), projects=tuple(projects)
        )
