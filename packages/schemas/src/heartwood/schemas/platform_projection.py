# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""The platform projection: a signed-in person's projects and sessions for the console.

A platform answers ``heartwood.platform-projection.v1`` for the person a console token
names, with only that person's projects and sessions. Each project lists the session
operations the platform offers in it with their effects, so every interface shows the
same proposal before it sends the operation unchanged. ``SESSION_STATES`` names the
states of a session in the order of its life, which every interface shows with the
words of ``SESSION_STATE_LABELS``.
"""

from __future__ import annotations

from typing import Annotated, Literal, Self, get_args

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

__all__ = [
    "SESSION_STATES",
    "SESSION_STATE_LABELS",
    "OfferedOperation",
    "PlatformProject",
    "PlatformProjection",
    "PlatformSession",
    "SessionOperation",
    "SessionStartup",
    "SessionState",
]

type SessionState = Literal["starting", "running", "draining", "stopping", "stopped", "failed"]
SESSION_STATES: tuple[SessionState, ...] = get_args(SessionState.__value__)
SESSION_STATE_LABELS: dict[SessionState, str] = {
    "starting": "Starting",
    "running": "Running",
    "draining": "Draining",
    "stopping": "Stopping",
    "stopped": "Stopped",
    "failed": "Failed",
}
"""The word every interface shows for a session state."""

_Text = Annotated[str, Field(min_length=1, max_length=500, pattern=r"\S")]
_Identifier = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")]
_Project = Annotated[str, Field(pattern=r"^[a-z0-9]([a-z0-9-]{0,30}[a-z0-9])?$")]
_Origin = Annotated[str, Field(pattern=r"^https://[A-Za-z0-9.-]+(:[0-9]{1,5})?$")]


class _ProjectionRecord(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        strict=True,
        hide_input_in_errors=True,
        json_schema_serialization_defaults_required=True,
    )


class SessionStartup(_ProjectionRecord):
    """How far a starting session's gateway is, as a step of a fixed sequence."""

    step: Annotated[int, Field(ge=1, le=20)] = Field(description="The current step, from 1.")
    steps: Annotated[int, Field(ge=1, le=20)]
    description: _Text = Field(description="What the current step waits for.")

    @model_validator(mode="after")
    def _within_steps(self) -> Self:
        if self.step > self.steps:
            raise ValueError("the current step is one of the steps")
        return self


class PlatformSession(_ProjectionRecord):
    """The person's session in one project and the state of its gateway."""

    session_id: _Identifier
    state: SessionState = Field(
        description=(
            "`starting` until the gateway is ready, `running` while it serves, `draining` "
            "while the platform waits for its work to end before it stops it, `stopping` "
            "while it is removed, `stopped` without a gateway, and `failed` when the "
            "gateway stopped with an error or cannot start."
        )
    )
    origin: _Origin | None = Field(description="Where the session's gateway serves.")
    started_at: AwareDatetime | None = Field(description="When the current gateway started.")
    ends_at: AwareDatetime | None = Field(
        description="When the platform stops the current gateway at the latest."
    )
    startup: SessionStartup | None = Field(description="The startup progress while starting.")
    failure: _Text | None = Field(description="Why the gateway failed, when it did.")

    @model_validator(mode="after")
    def _state_details(self) -> Self:
        if (self.state == "starting") != (self.startup is not None):
            raise ValueError("a starting session, and only a starting one, reports its startup")
        if self.failure is not None and self.state != "failed":
            raise ValueError("only a failed session reports a failure")
        if self.state == "stopped" and (self.started_at is not None or self.ends_at is not None):
            raise ValueError("a stopped session has no running gateway")
        return self


class SessionOperation(_ProjectionRecord):
    """A session operation, exactly as the console sends it to the platform."""

    kind: Literal["session.launch", "session.stop", "session.delete"]
    project: _Project


class OfferedOperation(_ProjectionRecord):
    """An operation the platform offers now, with what it does."""

    proposal_sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    operation: SessionOperation
    effects: Annotated[tuple[_Text, ...], Field(min_length=1, max_length=8)]


class PlatformProject(_ProjectionRecord):
    """A project of which the person is a member, with the person's session in it."""

    project_id: _Project
    role: Literal["researcher", "owner"]
    session: PlatformSession | None
    operations: Annotated[tuple[OfferedOperation, ...], Field(max_length=3)]

    @model_validator(mode="after")
    def _own_operations(self) -> Self:
        kinds = [offered.operation.kind for offered in self.operations]
        if len(set(kinds)) != len(kinds):
            raise ValueError("each operation is offered once")
        if any(offered.operation.project != self.project_id for offered in self.operations):
            raise ValueError("a project offers operations on itself only")
        return self


class PlatformProjection(_ProjectionRecord):
    """The projects and sessions of the person a console token names."""

    schema_version: Literal["heartwood.platform-projection.v1"] = "heartwood.platform-projection.v1"
    observed_at: AwareDatetime
    researcher: _Identifier = Field(description="The person's researcher identifier.")
    projects: Annotated[tuple[PlatformProject, ...], Field(max_length=200)]

    @model_validator(mode="after")
    def _unique_projects(self) -> Self:
        identifiers = [project.project_id for project in self.projects]
        if len(set(identifiers)) != len(identifiers):
            raise ValueError("each project is listed once")
        return self
