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

from heartwood.schemas.platform_administration import (
    AdministeredProject,
    PlatformAdministration,
    ProjectBudget,
    ProjectMember,
)
from heartwood_platform.common.tokens import ConsoleUser
from heartwood_platform.control.budgets import Ledger
from heartwood_platform.control.operations import CreateProject, SetAllocation, authorize
from heartwood_platform.control.registry import Registry, RegistryState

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
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        """Read projects and members from ``registry`` and budgets from ``ledger``."""
        self._registry = registry
        self._ledger = ledger
        self._researcher_id = researcher_id
        self._clock = clock

    def of(self, caller: ConsoleUser) -> PlatformAdministration:
        """Return the document of the person a console token names, read in one transaction."""
        actor = self._researcher_id(caller.subject)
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
                AdministeredProject(
                    project_id=project,
                    role=role,
                    # Owners first, then researchers, each by researcher identifier.
                    members=tuple(
                        sorted(
                            (
                                ProjectMember(researcher=self._researcher_id(subject), role=member)
                                for subject, member in connection.execute(
                                    "SELECT subject, role FROM member WHERE project_id = ?",
                                    (project,),
                                )
                            ),
                            key=lambda member: (member.role != "owner", member.researcher),
                        )
                    ),
                    budgets=tuple(
                        ProjectBudget(
                            category=balance.category,
                            allocated=format(balance.allocated, "f"),
                            reserved=format(balance.reserved, "f"),
                            spent=format(balance.spent, "f"),
                            available=format(balance.available, "f"),
                        )
                        for balance in Ledger.project_balances(connection, project)
                    ),
                    changes=("allocation.set",)
                    if self._offers_allocation(caller, actor, project, state)
                    else (),
                )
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
                projects=projects,
            )

    @staticmethod
    def _offers_allocation(
        caller: ConsoleUser, actor: str, project: str, state: RegistryState
    ) -> bool:
        allocation = SetAllocation(
            kind="allocation.set", project=project, category="inference", amount="0"
        )
        return authorize(allocation, caller, actor, state).allowed
