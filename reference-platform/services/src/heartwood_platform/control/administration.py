# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""The administration document of one person: projects, members, budgets and offered changes.

A member sees the projects they are a member of, with every member's researcher
identifier and role and the project's budgets; an administrator sees every project. The
changes the document offers are those that ``authorize`` would allow the person now, so
in the values mode, where the registry follows the chart values, it offers none. The
control service still decides every change when it arrives.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime

from heartwood.schemas import PlatformRequestKind
from heartwood.schemas.platform_administration import (
    AdministeredProject,
    MemberSessionOffer,
    PlatformAdministration,
    ProjectBudget,
    ProjectChange,
    ProjectInvitation,
    ProjectMember,
)
from heartwood_platform.common.tokens import ConsoleUser
from heartwood_platform.control.budgets import Ledger
from heartwood_platform.control.gateways import ABSENT_GATEWAY, GatewayPods, ReviewedGateway
from heartwood_platform.control.invitations import Invitations
from heartwood_platform.control.operations import (
    CreateProject,
    RemoveMember,
    SetAllocation,
    authorize,
    session_offer,
)
from heartwood_platform.control.registry import Registry, RegistryState, Role
from heartwood_platform.control.requests import Requests

# A project identifier that names no project, with which the offer of project.create is
# decided; authorize does not look at it.
_ANY_PROJECT = "a"


class Administration:
    """Builds the administration document of a person from the registry and the ledger."""

    def __init__(
        self,
        registry: Registry,
        ledger: Ledger,
        researcher_id: Callable[[str], str],
        requests: Requests,
        invitations: Invitations | None,
        gateways: GatewayPods,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        """Read projects and members from ``registry`` and budgets from ``ledger``."""
        self._registry = registry
        self._ledger = ledger
        self._researcher_id = researcher_id
        self._requests = requests
        self._invitations = invitations
        self._clock = clock
        self._gateways = gateways

    def of(self, caller: ConsoleUser) -> PlatformAdministration:
        """Return the document of the person a console token names, read in one transaction."""
        actor = self._researcher_id(caller.subject)
        with self._registry.change() as state:
            observe_gateways = state.is_administrator(caller.subject)
        # Read pods once outside the write transaction. Confirmation checks the current pod.
        gateways = (
            {
                pod.session: ReviewedGateway(pod.uid, pod.terminating)
                for pod in self._gateways.gateways(include_terminating=True)
            }
            if observe_gateways
            else {}
        )
        with self._registry.change() as state:
            administrator = state.is_administrator(caller.subject)
            connection = state.connection
            rows = connection.execute(
                "SELECT project.id, member.role FROM project LEFT JOIN member"
                " ON member.project_id = project.id AND member.subject = ?"
                " WHERE ? OR member.subject IS NOT NULL ORDER BY project.id",
                (caller.subject, administrator),
            ).fetchall()
            projects = tuple(
                self._project(caller, actor, project, role, administrator, state, gateways)
                for project, role in rows
            )
            creation = authorize(
                CreateProject(
                    kind="project.create",
                    project=_ANY_PROJECT,
                    billing_attribution_ref="-",
                    policy_ref="-",
                ),
                caller,
                actor,
                state,
            )
            return PlatformAdministration(
                observed_at=self._clock(),
                researcher=actor,
                administrator=administrator,
                administration=state.managed,
                unit=self._ledger.denomination.unit,
                changes=("project.create",) if creation.allowed else (),
                request_kinds=tuple(
                    PlatformRequestKind(kind=kind, deciding_role=decider)
                    for kind, decider in self._requests.offered(caller, _ANY_PROJECT, state=state)
                    if kind == "project.request"
                ),
                projects=projects,
            )

    def _project(
        self,
        caller: ConsoleUser,
        actor: str,
        project: str,
        role: Role | None,
        administrator: bool,
        state: RegistryState,
        gateways: dict[str, ReviewedGateway],
    ) -> AdministeredProject:
        changes: list[ProjectChange] = []
        allocation = SetAllocation(
            kind="allocation.set", project=project, category="inference", amount="0"
        )
        if authorize(allocation, caller, actor, state).allowed:
            changes.append("allocation.set")

        invitations: tuple[ProjectInvitation, ...] = ()
        # Member and invitation changes share the same project-role authorization.
        removal = RemoveMember(kind="member.remove", project=project, researcher=actor)
        if authorize(removal, caller, actor, state).allowed:
            changes.extend(("member.remove", "role.set"))
            if self._invitations is not None:
                invitations = tuple(
                    ProjectInvitation(
                        id=item.invitation,
                        role=item.role,
                        inviter=self._researcher_id(item.inviter),
                        expires_at=item.expires_at,
                        allow_replace=item.inviter == caller.subject and item.email_bound,
                    )
                    for item in self._invitations.open_in(state, project)
                )
                changes.extend(("member.invite", "invitation.revoke"))
                if any(item.allow_replace for item in invitations):
                    changes.append("invitation.replace")

        members = (
            self._member(
                state,
                caller,
                project,
                self._researcher_id(subject),
                member,
                session_id,
                gateways.get(session_id, ABSENT_GATEWAY),
                administrator,
            )
            for subject, member, session_id in state.connection.execute(
                "SELECT member.subject, member.role, session.id FROM member"
                " LEFT JOIN session ON ? AND session.project_id = member.project_id"
                " AND session.subject = member.subject WHERE member.project_id = ?",
                (administrator, project),
            )
        )
        return AdministeredProject(
            project_id=project,
            role=role,
            members=tuple(
                sorted(members, key=lambda member: (member.role != "owner", member.researcher))
            ),
            budgets=tuple(
                ProjectBudget(
                    category=balance.category,
                    allocated=format(balance.allocated, "f"),
                    reserved=format(balance.reserved, "f"),
                    spent=format(balance.spent, "f"),
                    available=format(balance.available, "f"),
                )
                for balance in Ledger.project_balances(state.connection, project)
            ),
            changes=tuple(changes),
            invitations=invitations,
            request_kinds=tuple(
                PlatformRequestKind(kind=kind, deciding_role=decider)
                for kind, decider in self._requests.offered(caller, project, state=state)
                if kind != "project.request"
            ),
        )

    def _member(
        self,
        state: RegistryState,
        caller: ConsoleUser,
        project: str,
        researcher: str,
        role: Role,
        session_id: str | None,
        gateway: ReviewedGateway,
        administrator: bool,
    ) -> ProjectMember:
        if not administrator:
            return ProjectMember(researcher=researcher, role=role)
        offers = (
            tuple(
                MemberSessionOffer.model_validate(
                    session_offer(
                        state,
                        caller,
                        kind,
                        project,
                        researcher,
                        session_id,
                        self._clock(),
                        gateway,
                    )
                )
                for kind in ("session.stop", "session.delete")
            )
            if session_id
            else ()
        )
        return ProjectMember(
            researcher=researcher, role=role, session=session_id is not None, offers=offers
        )
