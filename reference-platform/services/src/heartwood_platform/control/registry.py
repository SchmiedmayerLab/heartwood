# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""The project registry: projects, their members and roles, and the sessions of researchers.

A member of a project is a researcher or an owner of it. Administrators are a platform
role that the operator grants by subject in the chart values, or that the identity
provider's claims grant at each sign-in through a realm role, which the registry records
from the person's console tokens. In the managed mode the
chart values seed projects and members once, and later changes are platform operations;
in the values mode the chart values replace them at every start.
"""

from __future__ import annotations

import secrets
import sqlite3
import time
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal

_SCHEMA = """
CREATE TABLE IF NOT EXISTS direct_proposal (
    requester TEXT NOT NULL,
    slot TEXT NOT NULL,
    basis TEXT NOT NULL,
    proposal_sha256 TEXT NOT NULL,
    valid_until TEXT NOT NULL,
    PRIMARY KEY (basis, slot)
) STRICT;
CREATE INDEX IF NOT EXISTS direct_proposal_expiry ON direct_proposal(valid_until);
CREATE INDEX IF NOT EXISTS direct_proposal_slot ON direct_proposal(requester, slot, valid_until);
CREATE TABLE IF NOT EXISTS project (
    id TEXT PRIMARY KEY,
    billing_attribution_ref TEXT NOT NULL,
    policy_ref TEXT NOT NULL
) STRICT;
CREATE TABLE IF NOT EXISTS member (
    project_id TEXT NOT NULL REFERENCES project (id) ON DELETE CASCADE,
    subject TEXT NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('researcher', 'owner')),
    -- The registry revision at which the membership began, which is new for a member
    -- who leaves and joins again.
    since INTEGER NOT NULL,
    PRIMARY KEY (project_id, subject)
) STRICT;
CREATE TABLE IF NOT EXISTS administrator (
    subject TEXT PRIMARY KEY
) STRICT;
-- The latest console token of each person in a realm whose identity provider grants the
-- administrator role: when it was issued, in seconds since the epoch, and whether it named
-- the administrators' realm role.
CREATE TABLE IF NOT EXISTS role_administrator (
    subject TEXT PRIMARY KEY,
    issued_at INTEGER NOT NULL,
    holds INTEGER NOT NULL CHECK (holds IN (0, 1))
) STRICT;
CREATE TABLE IF NOT EXISTS registry_seed (
    id INTEGER PRIMARY KEY CHECK (id = 1)
) STRICT;
CREATE TABLE IF NOT EXISTS session (
    id TEXT PRIMARY KEY,
    subject TEXT NOT NULL,
    project_id TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE (subject, project_id)
) STRICT;
CREATE TABLE IF NOT EXISTS session_dataset (
    session_id TEXT PRIMARY KEY REFERENCES session (id) ON DELETE CASCADE,
    selection TEXT NOT NULL
) STRICT;
CREATE TABLE IF NOT EXISTS retiring_session (
    session_id TEXT PRIMARY KEY REFERENCES session (id) ON DELETE CASCADE
) STRICT;
CREATE TABLE IF NOT EXISTS registry_revision (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    revision INTEGER NOT NULL
) STRICT;
"""


Role = Literal["researcher", "owner"]


class NotAMemberError(Exception):
    """The subject is not a member of the project, or the project does not exist."""


class ExistingProjectError(Exception):
    """The registry already holds a project with this identifier."""


@dataclass(frozen=True)
class Project:
    """A platform project with its billing binding, policy and members.

    ``members`` are researchers of the project and ``owners`` its owners; a subject in
    both is an owner.
    """

    id: str
    billing_attribution_ref: str
    policy_ref: str
    members: frozenset[str] = frozenset()
    owners: frozenset[str] = frozenset()


@dataclass(frozen=True)
class Session:
    """The session of one researcher in one project."""

    id: str
    subject: str
    project: str
    created_at: datetime


class RegistryState:
    """The registry within one write transaction, in which a platform operation is decided.

    The decision, the change and its journal entry see one state and commit together.
    """

    def __init__(
        self, connection: sqlite3.Connection, *, managed: bool, role_cutoff: int = 0
    ) -> None:
        """Read and change the registry through an open transaction.

        ``role_cutoff`` is the earliest issue time, in seconds since the epoch, of a token
        whose realm role still counts.
        """
        self.connection = connection
        # Whether projects, members and roles change at runtime, or follow the chart values.
        self.managed = managed
        self.role_cutoff = role_cutoff

    def is_administrator(self, subject: str) -> bool:
        """Return whether a subject holds the administrator role by the values or a realm role."""
        row = self.connection.execute(
            "SELECT 1 FROM administrator WHERE subject = ?"
            " UNION SELECT 1 FROM role_administrator"
            " WHERE subject = ? AND holds = 1 AND issued_at >= ?",
            (subject, subject, self.role_cutoff),
        ).fetchone()
        return row is not None

    def administrators(self) -> list[str]:
        """Return the subjects that hold the administrator role."""
        return [
            row[0]
            for row in self.connection.execute(
                "SELECT subject FROM administrator UNION SELECT subject FROM role_administrator"
                " WHERE holds = 1 AND issued_at >= ? ORDER BY 1",
                (self.role_cutoff,),
            )
        ]

    def owners(self, project: str) -> list[str]:
        """Return the owners of a project."""
        return [
            row[0]
            for row in self.connection.execute(
                "SELECT subject FROM member WHERE project_id = ? AND role = 'owner' ORDER BY 1",
                (project,),
            )
        ]

    def has_membership(self, subject: str) -> bool:
        """Return whether a subject is a member of any project."""
        row = self.connection.execute(
            "SELECT 1 FROM member WHERE subject = ? LIMIT 1", (subject,)
        ).fetchone()
        return row is not None

    def session_id(self, subject: str, project: str) -> str | None:
        """Return the identifier of a subject's session in a project, if it has one."""
        row = self.connection.execute(
            "SELECT id FROM session WHERE subject = ? AND project_id = ?", (subject, project)
        ).fetchone()
        return None if row is None else row[0]

    def revision(self) -> int:
        """Return the registry revision, which every change to the registry advances."""
        return _revision(self.connection)

    def advance_revision(self) -> None:
        """Advance the registry revision in the transaction that changes the registry."""
        _advance_revision(self.connection)

    def add_member(self, subject: str, project: str, role: Role) -> None:
        """Make a subject a member of a project with a role, from the current revision."""
        self.connection.execute(
            "INSERT INTO member VALUES (?, ?, ?, ?)"
            " ON CONFLICT (project_id, subject) DO UPDATE SET role = excluded.role",
            (project, subject, role, _revision(self.connection)),
        )

    def member_since(self, subject: str, project: str) -> int | None:
        """Return the registry revision at which a membership began, or None for none."""
        row = self.connection.execute(
            "SELECT since FROM member WHERE project_id = ? AND subject = ?", (project, subject)
        ).fetchone()
        return None if row is None else int(row[0])

    def role(self, subject: str, project: str) -> Role | None:
        """Return the role of a member in a project, or None for anybody else."""
        row = self.connection.execute(
            "SELECT role FROM member WHERE project_id = ? AND subject = ?", (project, subject)
        ).fetchone()
        return None if row is None else row[0]

    def project(self, subject: str, project: str) -> Project:
        """Read a member's project and its billing binding in this transaction."""
        row = self.connection.execute(
            "SELECT project.id, billing_attribution_ref, policy_ref FROM project"
            " JOIN member ON member.project_id = project.id WHERE subject = ? AND project.id = ?",
            (subject, project),
        ).fetchone()
        if row is None:
            raise NotAMemberError
        return Project(*row)

    def has_project(self, project: str) -> bool:
        """Return whether the registry holds a project."""
        row = self.connection.execute("SELECT 1 FROM project WHERE id = ?", (project,)).fetchone()
        return row is not None

    def create_project(self, project: Project) -> None:
        """Add a project without members."""
        if self.has_project(project.id):
            raise ExistingProjectError(project.id)
        self.connection.execute(
            "INSERT INTO project VALUES (?, ?, ?)",
            (project.id, project.billing_attribution_ref, project.policy_ref),
        )

    def remove_member(self, subject: str, project: str) -> None:
        """Remove a member and mark the member's session in the project for revocation."""
        removed = self.connection.execute(
            "DELETE FROM member WHERE project_id = ? AND subject = ?", (project, subject)
        )
        if not removed.rowcount:
            raise NotAMemberError
        # The mark keeps the revocation going after a restart, even if it fails now.
        self.connection.execute(
            "INSERT OR IGNORE INTO retiring_session"
            " SELECT id FROM session WHERE subject = ? AND project_id = ?",
            (subject, project),
        )

    def is_retiring(self, subject: str, project: str) -> bool:
        """Return whether a subject's session in a project awaits its revocation."""
        row = self.connection.execute(
            "SELECT 1 FROM retiring_session JOIN session ON session.id = session_id"
            " WHERE subject = ? AND project_id = ?",
            (subject, project),
        ).fetchone()
        return row is not None

    def set_role(self, subject: str, project: str, role: Role) -> None:
        """Give a member a role in a project."""
        changed = self.connection.execute(
            "UPDATE member SET role = ? WHERE project_id = ? AND subject = ?",
            (role, project, subject),
        )
        if not changed.rowcount:
            raise NotAMemberError


class Registry:
    """Projects, members, administrators and sessions in one SQLite database."""

    def __init__(
        self,
        path: Path,
        *,
        managed: bool = True,
        role_lifetime: timedelta | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        """Open the database at a path and create its tables.

        ``managed`` selects the managed mode; otherwise the registry follows the chart values.
        ``role_lifetime`` is how long after its token a recorded realm role counts, the
        longest a Keycloak sign-in lasts; without it, a recorded role counts until a later
        token without it.
        """
        self._path = path
        self.managed = managed
        self._role_lifetime = role_lifetime
        self._clock = clock
        with self._transaction() as connection:
            columns = {row[1] for row in connection.execute("PRAGMA table_info(member)")}
            if columns and not {"role", "since"} <= columns:
                raise ValueError(
                    "The control database predates the current member records. Move it aside "
                    "and start the service again, which seeds a new registry from the chart "
                    "values."
                )
            for statement in _SCHEMA.split(";"):
                connection.execute(statement)

    @contextmanager
    def change(self) -> Iterator[RegistryState]:
        """Open one write transaction for deciding and applying a platform operation."""
        with self._transaction() as connection:
            yield RegistryState(connection, managed=self.managed, role_cutoff=self._role_cutoff())

    def _role_cutoff(self) -> int:
        if self._role_lifetime is None:
            return 0
        return int(self._clock() - self._role_lifetime.total_seconds())

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        connection = sqlite3.connect(self._path, timeout=30, isolation_level=None)
        try:
            connection.execute("PRAGMA foreign_keys = ON")
            # Removed and replaced values, such as a redacted email address, leave no copy
            # in the database file.
            connection.execute("PRAGMA secure_delete = ON")
            connection.execute("BEGIN IMMEDIATE")
            yield connection
            connection.execute("COMMIT")
        except BaseException:
            if connection.in_transaction:
                connection.execute("ROLLBACK")
            raise
        finally:
            connection.close()

    def synchronize(self, projects: Iterable[Project]) -> None:
        """Replace the projects, their members and roles with the configured ones.

        Sessions are kept. A session of a removed member can no longer be launched, and
        is revoked when the control service starts.
        """
        with self._transaction() as connection:
            _advance_revision(connection)
            since = _revision(connection)
            connection.execute("DELETE FROM project")
            for project in projects:
                connection.execute(
                    "INSERT INTO project VALUES (?, ?, ?)",
                    (project.id, project.billing_attribution_ref, project.policy_ref),
                )
                connection.executemany(
                    "INSERT INTO member VALUES (?, ?, ?, ?)",
                    [
                        (
                            project.id,
                            subject,
                            "owner" if subject in project.owners else "researcher",
                            since,
                        )
                        for subject in sorted(project.members | project.owners)
                    ],
                )

    def needs_seed(self) -> bool:
        """Return whether the chart values replace projects and members at this start.

        They do at every start in the values mode, and in the managed mode until the first
        seed completed.
        """
        if not self.managed:
            return True
        with self._transaction() as connection:
            return connection.execute("SELECT 1 FROM registry_seed").fetchone() is None

    def mark_seeded(self) -> None:
        """Record that the chart values seeded the registry, so later starts keep its changes."""
        with self._transaction() as connection:
            connection.execute("INSERT OR IGNORE INTO registry_seed VALUES (1)")

    def set_administrators(self, subjects: Iterable[str]) -> None:
        """Replace the administrators with the subjects that the operator named."""
        named = set(subjects)
        with self._transaction() as connection:
            current = {row[0] for row in connection.execute("SELECT subject FROM administrator")}
            if current == named:
                return
            _advance_revision(connection)
            connection.execute("DELETE FROM administrator")
            connection.executemany(
                "INSERT INTO administrator VALUES (?)", [(subject,) for subject in named]
            )

    def record_administrator_role(
        self, subject: str, *, holds: bool, issued_at: int
    ) -> bool | None:
        """Record whether a person's console token, issued at ``issued_at``, names the realm role.

        The identity provider's claims set the realm role at each sign-in, so the record
        follows the person's sign-ins. A token issued before the recorded one changes
        nothing, so a replayed older token cannot restore a role that a later one lacked,
        and records older than the role lifetime are removed. A subject that the values
        name keeps the administrator role either way. Returns whether the subject now holds
        the role through the realm role when that changed, and None otherwise.
        """
        if self._recorded(subject, holds=holds, issued_at=issued_at):
            return None
        with self._transaction() as connection:
            cutoff = self._role_cutoff()
            before = connection.execute(
                "SELECT issued_at, holds FROM role_administrator WHERE subject = ?", (subject,)
            ).fetchone()
            if before is not None and _superseded(before, holds=holds, issued_at=issued_at):
                return None
            held = before is not None and before[1] == 1 and before[0] >= cutoff
            now = holds and issued_at >= cutoff
            if held != now:
                _advance_revision(connection)
            connection.execute(
                "INSERT INTO role_administrator VALUES (?, ?, ?) ON CONFLICT (subject)"
                " DO UPDATE SET issued_at = excluded.issued_at, holds = excluded.holds",
                (subject, issued_at, int(holds)),
            )
            connection.execute("DELETE FROM role_administrator WHERE issued_at < ?", (cutoff,))
        return now if held != now else None

    def _recorded(self, subject: str, *, holds: bool, issued_at: int) -> bool:
        """Return whether a token changes nothing, read without the write lock.

        Most console requests carry the token that is recorded already, so they take no
        write transaction; a token that may change the record is decided again under it.
        """
        connection = sqlite3.connect(self._path, timeout=30)
        try:
            before = connection.execute(
                "SELECT issued_at, holds FROM role_administrator WHERE subject = ?", (subject,)
            ).fetchone()
        finally:
            connection.close()
        return before is not None and _superseded(before, holds=holds, issued_at=issued_at)

    def clear_administrator_roles(self) -> None:
        """Forget every realm-role record, for a realm without the administrators' realm role."""
        with self._transaction() as connection:
            if connection.execute("SELECT 1 FROM role_administrator").fetchone() is None:
                return
            _advance_revision(connection)
            connection.execute("DELETE FROM role_administrator")

    def subjects(self) -> list[str]:
        """Return every subject that is a member of a project or holds a session."""
        with self._transaction() as connection:
            return [
                row[0]
                for row in connection.execute(
                    "SELECT subject FROM member UNION SELECT subject FROM session ORDER BY 1"
                )
            ]

    def has_project(self, project: str) -> bool:
        """Return whether the registry holds a project."""
        with self._transaction() as connection:
            row = connection.execute("SELECT 1 FROM project WHERE id = ?", (project,)).fetchone()
        return row is not None

    def project_ids(self) -> list[str]:
        """Return the identifiers of all projects."""
        with self._transaction() as connection:
            return [row[0] for row in connection.execute("SELECT id FROM project ORDER BY id")]

    def projects_of(self, subject: str) -> list[Project]:
        """Return the projects that a subject is a member of."""
        with self._transaction() as connection:
            rows = connection.execute(
                "SELECT id, billing_attribution_ref, policy_ref FROM project"
                " JOIN member ON member.project_id = project.id"
                " WHERE member.subject = ? ORDER BY id",
                (subject,),
            ).fetchall()
        return [Project(*row) for row in rows]

    def memberships(self, subject: str) -> list[tuple[str, Role, Session | None]]:
        """Return each project of a subject with its role and its session there, if any."""
        with self._transaction() as connection:
            rows = connection.execute(
                "SELECT member.project_id, member.role, session.id, session.created_at"
                " FROM member LEFT JOIN session"
                " ON session.subject = member.subject AND session.project_id = member.project_id"
                " WHERE member.subject = ? ORDER BY member.project_id",
                (subject,),
            ).fetchall()
        return [
            (
                project,
                role,
                None
                if session is None
                else Session(session, subject, project, datetime.fromisoformat(created)),
            )
            for project, role, session, created in rows
        ]

    def is_member(self, subject: str, project: str) -> bool:
        """Return whether a subject is a member of a project."""
        with self._transaction() as connection:
            row = connection.execute(
                "SELECT 1 FROM member WHERE project_id = ? AND subject = ?", (project, subject)
            ).fetchone()
        return row is not None

    def project(self, subject: str, project: str) -> Project:
        """Return a project of which the subject is a member."""
        with self.change() as state:
            return state.project(subject, project)

    def session(
        self, subject: str, project: str, *, create: bool = False, selection: str | None = None
    ) -> Session | None:
        """Return the session of a subject in a project, creating it on request."""
        with self._transaction() as connection:
            if create:
                identifier = secrets.token_hex(8)
                inserted = connection.execute(
                    "INSERT OR IGNORE INTO session VALUES (?, ?, ?, ?)",
                    (identifier, subject, project, datetime.now(UTC).isoformat()),
                )
                if inserted.rowcount and selection is not None:
                    connection.execute(
                        "INSERT INTO session_dataset VALUES (?, ?)", (identifier, selection)
                    )
            row = connection.execute(
                "SELECT id, subject, project_id, created_at FROM session"
                " WHERE subject = ? AND project_id = ?",
                (subject, project),
            ).fetchone()
        if row is None:
            return None
        return Session(row[0], row[1], row[2], datetime.fromisoformat(row[3]))

    def mark_retiring(self, session: str) -> None:
        """Resume revocation even if the grant changes back before cleanup finishes."""
        with self._transaction() as connection:
            connection.execute("INSERT OR IGNORE INTO retiring_session VALUES (?)", (session,))

    def session_grants(self) -> list[tuple[str, str, str | None, bool, bool]]:
        """Current dataset selection and membership, including sessions predating mounts."""
        with self._transaction() as connection:
            return connection.execute(
                "SELECT s.subject, s.project_id, d.selection, m.subject IS NOT NULL,"
                " r.session_id IS NOT NULL"
                " FROM session s LEFT JOIN retiring_session r ON r.session_id = s.id"
                " LEFT JOIN session_dataset d ON d.session_id = s.id"
                " LEFT JOIN member m ON m.project_id = s.project_id AND m.subject = s.subject"
            ).fetchall()

    def sessions_of(self, project: str) -> list[Session]:
        """Return the sessions of a project."""
        with self._transaction() as connection:
            rows = connection.execute(
                "SELECT id, subject, project_id, created_at FROM session"
                " WHERE project_id = ? ORDER BY id",
                (project,),
            ).fetchall()
        return [Session(row[0], row[1], row[2], datetime.fromisoformat(row[3])) for row in rows]

    def sessions(self) -> list[Session]:
        """Return every session."""
        with self._transaction() as connection:
            rows = connection.execute(
                "SELECT id, subject, project_id, created_at FROM session ORDER BY id"
            ).fetchall()
        return [Session(row[0], row[1], row[2], datetime.fromisoformat(row[3])) for row in rows]

    def session_ids(self) -> list[str]:
        """Return the identifiers of all sessions."""
        with self._transaction() as connection:
            return [row[0] for row in connection.execute("SELECT id FROM session ORDER BY id")]

    def node_reader_session_ids(self) -> list[str]:
        """Return the sessions eligible for the OpenShell node-reader binding."""
        with self._transaction() as connection:
            rows = connection.execute(
                "SELECT id FROM session EXCEPT SELECT session_id FROM retiring_session ORDER BY id"
            )
            return [row[0] for row in rows]

    def delete_session(self, subject: str, project: str) -> None:
        """Remove the session of a subject in a project."""
        with self._transaction() as connection:
            connection.execute(
                "DELETE FROM session WHERE subject = ? AND project_id = ?", (subject, project)
            )


def _revision(connection: sqlite3.Connection) -> int:
    row = connection.execute("SELECT revision FROM registry_revision WHERE id = 1").fetchone()
    return 0 if row is None else int(row[0])


def _superseded(before: tuple[int, int], *, holds: bool, issued_at: int) -> bool:
    """Return whether the recorded token wins over one issued at ``issued_at``.

    A token issued earlier changes nothing, nor does one that repeats the record. Of two
    tokens issued in the same second, the one without the role wins.
    """
    recorded_at, recorded_holds = before
    if issued_at != recorded_at:
        return issued_at < recorded_at
    return recorded_holds == int(holds) or not recorded_holds


def _advance_revision(connection: sqlite3.Connection) -> None:
    connection.execute(
        "INSERT INTO registry_revision VALUES (1, 1)"
        " ON CONFLICT (id) DO UPDATE SET revision = revision + 1"
    )
