# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""Member invitations: single-use codes that make the person who redeems one a member.

An owner or an administrator invites with ``member.invite`` and receives the code once,
in the answer to the invitation or to the approval of an invitation request. The registry
stores digests of the code and the recipient's email address. The issuer can rotate an
open invitation's code. An invitation expires after its lifetime, may be revoked while
open, and is redeemed once by a console token whose verified email matches the recipient.
Failed redemptions are limited per subject. The journal records invitation identifiers
and omits codes and email addresses.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
import unicodedata
from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Annotated

from pydantic import BaseModel, ConfigDict, StringConstraints

from heartwood_platform.common.tokens import ConsoleUser, Researcher
from heartwood_platform.control.journal import Journal, Outcome
from heartwood_platform.control.registry import Registry, RegistryState, Role

# The codes that ``create`` issues: 32 characters of URL-safe Base64, 192 bits.
Code = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_-]{16,128}$")]

_SCHEMA = """
CREATE TABLE IF NOT EXISTS invitation (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('researcher', 'owner')),
    code_sha256 TEXT NOT NULL UNIQUE,
    email_sha256 TEXT NOT NULL,
    inviter TEXT NOT NULL,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('open', 'redeemed', 'expired', 'revoked')),
    redeemed_by TEXT
) STRICT;
CREATE TABLE IF NOT EXISTS redemption_failure (
    subject TEXT NOT NULL,
    failed_at TEXT NOT NULL
) STRICT
"""


class RedemptionBody(BaseModel):
    """The code that a person presents to join a project."""

    model_config = ConfigDict(extra="forbid", strict=True)

    code: Code


@dataclass(frozen=True)
class InvitationPolicy:
    """Invitation lifetime and failed redemption limits."""

    lifetime: timedelta = timedelta(hours=72)
    failures: int = 5
    window: timedelta = timedelta(minutes=15)


@dataclass(frozen=True)
class Issued:
    """An invitation and its one-time code response."""

    invitation: str
    code: str
    expires_at: datetime


class RedemptionRefusedError(Exception):
    """A redemption was refused; ``status`` is the HTTP status that reports it."""

    def __init__(self, status: int, reason: str) -> None:
        """Refuse with a reason for the person who presented the code."""
        super().__init__(reason)
        self.status = status
        self.reason = reason


class InvitationRedeemedError(LookupError):
    """The issuer's invitation has already been redeemed."""


def email_digest(email: str, key: bytes) -> str:
    """Return the keyed digest of an email address, compared without regard to case.

    The address is normalized to NFC and lower case, so two spellings of one address
    have one digest; case folding is not used, because it merges distinct mailboxes such
    as ``straße`` and ``strasse``. The key keeps a digest from confirming a guessed address.
    """
    normalized = unicodedata.normalize("NFC", email.strip()).lower()
    return hmac.new(key, normalized.encode(), hashlib.sha256).hexdigest()


@dataclass(frozen=True)
class OpenInvitation:
    """An invitation that may still be redeemed, as owners and administrators see it."""

    invitation: str
    role: Role
    email_bound: bool
    inviter: str
    created_at: datetime
    expires_at: datetime


class Invitations:
    """Issues, redeems and expires invitations in the registry's database."""

    def __init__(
        self,
        registry: Registry,
        journal: Journal,
        researcher_id: Callable[[str], str],
        email_key: bytes,
        policy: InvitationPolicy = InvitationPolicy(),
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        """Keep invitations next to the registry, journaling with researcher identifiers.

        ``email_key`` keys the digests of expected email addresses.
        """
        self._registry = registry
        self._email_key = email_key
        self._journal = journal
        self._researcher_id = researcher_id
        self.policy = policy
        self._clock = clock
        with registry.change() as state:
            for statement in _SCHEMA.split(";"):
                state.connection.execute(statement)

    def create(
        self, state: RegistryState, project: str, role: Role, email: str, inviter: str
    ) -> Issued:
        """Issue an invitation in the transaction that decides it."""
        now = self._clock()
        self.expire(state, now)
        issued = Issued(
            invitation=secrets.token_hex(8),
            code=secrets.token_urlsafe(24),
            expires_at=now + self.policy.lifetime,
        )
        state.connection.execute(
            "INSERT INTO invitation VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'open', NULL)",
            (
                issued.invitation,
                project,
                role,
                _digest(issued.code),
                self.email_digest(email),
                inviter,
                now.isoformat(),
                issued.expires_at.isoformat(),
            ),
        )
        return issued

    def email_digest(self, email: str) -> str:
        """Return the keyed digest of an email address."""
        return email_digest(email, self._email_key)

    def open_version(self, state: RegistryState, project: str, invitation: str) -> str | None:
        """Identify the current code of an open invitation without exposing it."""
        row = state.connection.execute(
            "SELECT code_sha256 FROM invitation WHERE id = ? AND project_id = ?"
            " AND state = 'open' AND expires_at > ?",
            (invitation, project, self._clock().isoformat()),
        ).fetchone()
        return None if row is None else str(row[0])

    def redeemed_version(
        self, state: RegistryState, project: str, invitation: str, issuer: str
    ) -> str | None:
        """Identify the redeemed code only for its issuer in this project."""
        row = state.connection.execute(
            "SELECT code_sha256 FROM invitation WHERE id = ? AND project_id = ?"
            " AND inviter = ? AND state = 'redeemed'",
            (invitation, project, issuer),
        ).fetchone()
        return None if row is None else str(row[0])

    def replace(self, state: RegistryState, project: str, invitation: str, issuer: str) -> Issued:
        """Rotate the digest in place, preserving the recipient, role and original expiry."""
        self.expire(state, self._clock())
        code = secrets.token_urlsafe(24)
        row = state.connection.execute(
            "UPDATE invitation SET code_sha256 = ? WHERE id = ? AND project_id = ?"
            " AND inviter = ? AND state = 'open' AND email_sha256 IS NOT NULL RETURNING expires_at",
            (_digest(code), invitation, project, issuer),
        ).fetchone()
        if row is None:
            if self.redeemed_version(state, project, invitation, issuer) is not None:
                raise InvitationRedeemedError(invitation)
            raise LookupError(invitation)
        return Issued(invitation, code, datetime.fromisoformat(row[0]))

    def revoke(self, state: RegistryState, project: str, invitation: str) -> None:
        """Revoke an open invitation of a project in the transaction that decides it."""
        self.expire(state, self._clock())
        revoked = state.connection.execute(
            "UPDATE invitation SET state = 'revoked'"
            " WHERE id = ? AND project_id = ? AND state = 'open'",
            (invitation, project),
        )
        if not revoked.rowcount:
            raise LookupError(invitation)

    def open(self, project: str, *, state: RegistryState | None = None) -> list[OpenInvitation]:
        """Return a project's open invitations, without codes or email addresses."""
        with self._registry.change() if state is None else nullcontext(state) as current:
            self.expire(current, self._clock())
            return self.open_in(current, project)

    def open_in(self, state: RegistryState, project: str) -> list[OpenInvitation]:
        """Read open, unexpired invitations in the caller's registry transaction."""
        rows = state.connection.execute(
            "SELECT id, role, email_sha256 IS NOT NULL, inviter, created_at, expires_at"
            " FROM invitation WHERE project_id = ? AND state = 'open' AND expires_at > ?"
            " ORDER BY created_at, rowid",
            (project, self._clock().isoformat()),
        ).fetchall()
        return [
            OpenInvitation(
                invitation=row[0],
                role=row[1],
                email_bound=bool(row[2]),
                inviter=row[3],
                created_at=datetime.fromisoformat(row[4]),
                expires_at=datetime.fromisoformat(row[5]),
            )
            for row in rows
        ]

    def redeem(self, caller: Researcher | ConsoleUser, body: RedemptionBody) -> dict[str, object]:
        """Make the caller a member of the invitation's project, once.

        A failed redemption is journaled and counts against the caller's limit; a caller
        over the limit is refused before the code is looked at.
        """
        if not isinstance(caller, ConsoleUser):
            raise RedemptionRefusedError(403, "an invitation is redeemed with a console token")
        refusal: RedemptionRefusedError | None = None
        with self._registry.change() as state:
            now = self._clock()
            self.expire(state, now)
            connection = state.connection
            since = (now - self.policy.window).isoformat()
            connection.execute("DELETE FROM redemption_failure WHERE failed_at <= ?", (since,))
            failed = connection.execute(
                "SELECT count(*) FROM redemption_failure WHERE subject = ?", (caller.subject,)
            ).fetchone()[0]
            if failed >= self.policy.failures:
                raise RedemptionRefusedError(429, "too many failed redemptions; try again later")
            row = connection.execute(
                "SELECT id, project_id, role, email_sha256, state FROM invitation"
                " WHERE code_sha256 = ?",
                (_digest(body.code),),
            ).fetchone()
            operation: dict[str, object] = {
                "kind": "invitation.redeem",
                "invitation": None if row is None else row[0],
                "project": None if row is None else row[1],
            }
            if not state.managed:
                refusal = RedemptionRefusedError(403, "the registry follows the chart values")
            elif row is None or row[4] != "open":
                refusal = RedemptionRefusedError(404, "no valid invitation has this code")
            elif (
                row[3] is None
                or caller.email is None
                or not caller.email_verified
                or not hmac.compare_digest(self.email_digest(caller.email), row[3])
            ):
                refusal = RedemptionRefusedError(
                    403, "the invitation is bound to another verified email address"
                )
            elif state.role(caller.subject, row[1]) is not None:
                refusal = RedemptionRefusedError(409, "already a member of the project")
            if refusal is not None:
                connection.execute(
                    "INSERT INTO redemption_failure VALUES (?, ?)",
                    (caller.subject, now.isoformat()),
                )
                self._append(state, caller.subject, operation, "refused", refusal.reason)
            else:
                assert row is not None
                state.advance_revision()
                state.add_member(caller.subject, row[1], row[2])
                connection.execute(
                    "UPDATE invitation SET state = 'redeemed', redeemed_by = ? WHERE id = ?",
                    (caller.subject, row[0]),
                )
                sequence = self._append(
                    state, caller.subject, {**operation, "role": row[2]}, "applied"
                )
        if refusal is not None:
            raise refusal
        return {"sequence": sequence, "project": row[1], "role": row[2]}

    def expire(self, state: RegistryState, now: datetime) -> None:
        """Expire every open invitation whose lifetime ended, journaling each."""
        rows = state.connection.execute(
            "SELECT id, project_id, inviter FROM invitation"
            " WHERE state = 'open' AND expires_at <= ?",
            (now.isoformat(),),
        ).fetchall()
        for invitation, project, inviter in rows:
            state.connection.execute(
                "UPDATE invitation SET state = 'expired' WHERE id = ?", (invitation,)
            )
            self._append(
                state,
                inviter,
                {"kind": "member.invite", "project": project, "invitation": invitation},
                "expired",
                "nobody redeemed it before it expired",
            )

    def _append(
        self,
        state: RegistryState,
        subject: str,
        operation: dict[str, object],
        outcome: Outcome,
        reason: str | None = None,
    ) -> int:
        entry = self._journal.append(
            state.connection,
            recorded_at=self._clock(),
            actor=self._researcher_id(subject),
            channel="console",
            operation=operation,
            outcome=outcome,
            reason=reason,
        )
        sequence = entry["sequence"]
        assert isinstance(sequence, int)
        return sequence


def _digest(code: str) -> str:
    return hashlib.sha256(code.encode()).hexdigest()
