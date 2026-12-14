# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""The administration document: the projects a signed-in person may see in the console.

A platform answers ``heartwood.platform-administration.v1`` for the person a console token
names. It lists each project of which the person is a member, and every project for an
administrator, with its members and roles, its budgets and the changes the platform
offers the person now. ``administration`` is false when the platform does not change
projects, members or allocations at run time; the console then offers no change. The
platform still decides every change when it arrives.
"""

from __future__ import annotations

from typing import Annotated, Literal, Self

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from heartwood.schemas._planning_contract import PlatformRequestKind

__all__ = [
    "AdministeredProject",
    "MemberSessionOffer",
    "MemberSessionOperation",
    "PlatformAdministration",
    "ProjectBudget",
    "ProjectInvitation",
    "ProjectMember",
]

ProjectChange = Literal[
    "allocation.set",
    "member.invite",
    "invitation.revoke",
    "invitation.replace",
    "member.remove",
    "role.set",
]

_Identifier = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")]
_Project = Annotated[str, Field(pattern=r"^[a-z0-9]([a-z0-9-]{0,30}[a-z0-9])?$")]
# An amount in the denomination of the platform's price sheet, which may be negative when
# spending exceeded what was reserved for it.
_Amount = Annotated[str, Field(pattern=r"^-?(0|[1-9][0-9]{0,17})(\.[0-9]{1,12})?$")]
_Unit = Annotated[str, Field(min_length=1, max_length=16, pattern=r"^\S+$")]


class _AdministrationRecord(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        strict=True,
        hide_input_in_errors=True,
        json_schema_serialization_defaults_required=True,
    )


class MemberSessionOperation(_AdministrationRecord):
    """A stop or deletion that names the member whose session it affects."""

    kind: Literal["session.stop", "session.delete"]
    project: _Project
    researcher: _Identifier


class MemberSessionOffer(_AdministrationRecord):
    """A session operation with its effects, offered to an administrator."""

    proposal_sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    operation: MemberSessionOperation
    effects: Annotated[
        tuple[Annotated[str, Field(min_length=1, max_length=512)], ...],
        Field(min_length=1, max_length=8),
    ]


class ProjectMember(_AdministrationRecord):
    """A member of a project by researcher identifier, with the member's role."""

    researcher: _Identifier
    role: Literal["researcher", "owner"]
    session: bool | None = Field(default=None, exclude_if=lambda value: value is None)
    offers: Annotated[tuple[MemberSessionOffer, ...], Field(max_length=2)] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


class ProjectInvitation(_AdministrationRecord):
    """An open invitation with its issuer's researcher identifier."""

    id: Annotated[str, Field(pattern=r"^[0-9a-f]{16}$")]
    role: Literal["researcher", "owner"]
    inviter: _Identifier
    expires_at: AwareDatetime
    allow_replace: bool


class ProjectBudget(_AdministrationRecord):
    """The state of one budget of a project, in the denomination of the price sheet."""

    category: Literal["inference", "compute"]
    allocated: _Amount
    reserved: _Amount
    spent: _Amount
    available: _Amount


class AdministeredProject(_AdministrationRecord):
    """A project the person may see, with what the platform offers the person to change."""

    project_id: _Project
    role: Literal["researcher", "owner"] | None = Field(
        description="The person's role in the project; null for an administrator who is "
        "not a member."
    )
    members: Annotated[tuple[ProjectMember, ...], Field(max_length=500)]
    budgets: Annotated[tuple[ProjectBudget, ...], Field(max_length=2)]
    changes: Annotated[tuple[ProjectChange, ...], Field(max_length=6)] = Field(
        description="The direct changes of this project the platform offers the person."
    )
    invitations: Annotated[tuple[ProjectInvitation, ...], Field(max_length=200)]
    request_kinds: Annotated[tuple[PlatformRequestKind, ...], Field(max_length=4)]

    @model_validator(mode="after")
    def _unique(self) -> Self:
        researchers = [member.researcher for member in self.members]
        if len(set(researchers)) != len(researchers):
            raise ValueError("each member is listed once")
        categories = [budget.category for budget in self.budgets]
        if len(set(categories)) != len(categories):
            raise ValueError("each budget is listed once")
        return self


class PlatformAdministration(_AdministrationRecord):
    """The projects, members and budgets the person a console token names may see."""

    schema_version: Literal["heartwood.platform-administration.v1"] = (
        "heartwood.platform-administration.v1"
    )
    observed_at: AwareDatetime
    researcher: _Identifier = Field(description="The person's researcher identifier.")
    administrator: bool = Field(description="Whether the person holds the administrator role.")
    administration: bool = Field(
        description="Whether the platform changes projects, members and allocations at run time."
    )
    unit: _Unit = Field(description="The denomination of the budget amounts.")
    changes: Annotated[tuple[Literal["project.create"], ...], Field(max_length=1)] = Field(
        description="The direct changes outside a project the platform offers the person."
    )
    request_kinds: Annotated[tuple[PlatformRequestKind, ...], Field(max_length=1)]
    projects: Annotated[tuple[AdministeredProject, ...], Field(max_length=200)]

    @model_validator(mode="after")
    def _bounds(self) -> Self:
        identifiers = [project.project_id for project in self.projects]
        if len(set(identifiers)) != len(identifiers):
            raise ValueError("each project is listed once")
        if sum(len(project.members) for project in self.projects) > 5000:
            raise ValueError("the document lists at most 5000 members")
        if not self.administration and (
            self.changes
            or self.request_kinds
            or any(project.changes or project.request_kinds for project in self.projects)
        ):
            raise ValueError("without administration no change is offered")
        if not self.administrator and any(
            member.session is not None or member.offers is not None
            for project in self.projects
            for member in project.members
        ):
            raise ValueError("only an administrator sees member sessions and their offers")
        return self
