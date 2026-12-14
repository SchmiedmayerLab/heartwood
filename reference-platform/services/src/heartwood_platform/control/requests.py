# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""Platform requests: registry changes that a person other than the requester decides.

A member asks for a change, such as another member's role or more allocation, and an
owner of the project or an administrator decides it in the console. The requester never
decides their own request; a request for a member change that owners decide goes to an
administrator when the requester is the only owner, and a kind without another person
who could decide it is neither offered nor accepted.

Every request starts with a proposal: the exact change, its effects, who decides it and
the registry state it depends on. The console returns the digest of the proposal it
reviewed when submitting. A session submits the change from its current proposal.
The control service accepts a submission only while its proposal is valid and that
state is unchanged. A waiting request whose state
changed is shown as stale with the current state and can only be denied.

A request names an operation identifier that its requester chose. A repeated identifier
with the same change returns the existing request, another change under it is a
conflict, and an identifier first asked about before it was submitted is reported as
failed and refused afterwards. A request from a session, made with a project token, also
names the session's project; it is journaled with channel ``agent``, the session and
the operation identifier.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from contextlib import nullcontext, suppress
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, TypeAdapter

from heartwood.schemas import JsonValue, PlatformChange, PlatformOperationObservation
from heartwood.schemas.hash_chain import canonical_json
from heartwood_platform.common.tokens import ConsoleUser, Researcher
from heartwood_platform.control.budgets import Category, Ledger
from heartwood_platform.control.effects import request_effects
from heartwood_platform.control.journal import Channel, Journal, Outcome
from heartwood_platform.control.operations import (
    Amount,
    Approval,
    CreateProject,
    InviteMember,
    Operation,
    OperationRefusedError,
    Operations,
    ProjectId,
    Reference,
    RemoveMember,
    SetAllocation,
    SetRole,
    journaled,
)
from heartwood_platform.control.registry import Registry, RegistryState

# The operation identifiers that requesters and Heartwood gateways choose.
OperationId = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")]
ProposalDigest = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
DecidingRole = Literal["owner", "administrator"]
State = Literal["waiting", "applied", "denied", "withdrawn", "expired"]
RequestKind = Literal[
    "project.request", "member.invite", "member.remove", "role.set", "allocation.request"
]
REQUEST_KINDS: tuple[RequestKind, ...] = (
    "project.request",
    "member.invite",
    "member.remove",
    "role.set",
    "allocation.request",
)
# Member changes that owners decide; the other kinds are decided by administrators.
_OWNER_DECIDED = frozenset({"member.invite", "member.remove", "role.set"})
# What a session's agent may not ask for: a role for anybody, as a role change or as an
# invitation with the owner role, and a project other than the session's own.
SESSION_EXCLUDED_KINDS: frozenset[RequestKind] = frozenset({"role.set", "project.request"})
SESSION_INVITATION_ROLES: frozenset[str] = frozenset({"researcher"})
# How a request's state maps onto the statuses of the operation observation.
STATUSES: dict[State, Literal["queued", "completed", "denied", "cancelled", "failed"]] = {
    "waiting": "queued",
    "applied": "completed",
    "denied": "denied",
    "withdrawn": "cancelled",
    "expired": "failed",
}
# How long a proposal can be submitted; a gateway's review lasts five minutes and asks
# again when it is replaced.
PROPOSAL_SECONDS = 15 * 60
# Proposals kept for one requester; the oldest are removed first.
_PROPOSALS_PER_REQUESTER = 20
# Identifiers one requester may have observed before submitting them. Each stays refused,
# so further ones are refused instead of replacing them.
_ABSENT_PER_REQUESTER = 100

_SCHEMA = """
CREATE TABLE IF NOT EXISTS request_proposal (
    requester TEXT NOT NULL,
    -- A session uses the change digest as its proposal key. The console uses a
    -- key derived from the change digest and the reviewed proposal digest.
    change_sha256 TEXT NOT NULL,
    proposal_sha256 TEXT NOT NULL,
    basis TEXT NOT NULL,
    valid_until TEXT NOT NULL,
    PRIMARY KEY (requester, change_sha256)
) STRICT;
CREATE TABLE IF NOT EXISTS platform_request (
    requester TEXT NOT NULL,
    operation_id TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('request', 'withdrawal', 'absent', 'refused')),
    sequence INTEGER UNIQUE,
    project_id TEXT,
    channel TEXT,
    session_id TEXT,
    change TEXT,
    -- The submission key, which includes the reviewed proposal for console requests.
    change_sha256 TEXT,
    named_subject TEXT,
    deciding_role TEXT,
    basis TEXT,
    registry_revision INTEGER,
    state TEXT CHECK (state IN ('waiting', 'applied', 'denied', 'withdrawn', 'expired')),
    reason TEXT,
    submitted_at TEXT,
    expires_at TEXT,
    target TEXT,
    -- The HTTP status of a refused submission, whose reason the reason column holds.
    refusal_status INTEGER,
    PRIMARY KEY (requester, operation_id)
) STRICT
"""


class IdentifierError(OperationRefusedError):
    """An operation identifier that names other content, or one reported as never received."""

    def __init__(self, problem: Literal["conflict", "not-received"]) -> None:
        """Refuse an identifier for a reason that only another identifier resolves."""
        super().__init__(
            409,
            "operation identifier conflict"
            if problem == "conflict"
            else "the operation identifier was reported as not received",
        )
        self.problem = problem


class _Change(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    project: ProjectId


class RequestProject(_Change):
    """Ask an administrator for a new project with the requester as its owner."""

    kind: Literal["project.request"]
    billing_attribution_ref: Reference
    policy_ref: Reference


class RequestAllocation(_Change):
    """Ask an administrator to set the amount allocated to a project's budget."""

    kind: Literal["allocation.request"]
    category: Category
    amount: Amount


Change = Annotated[
    RequestProject | InviteMember | RemoveMember | SetRole | RequestAllocation,
    Field(discriminator="kind"),
]


class SessionInvitation(InviteMember):
    """An invitation that a session's agent may ask for, which names the researcher role."""

    role: Literal["researcher"] = "researcher"


# The changes a session's agent may ask for, as the request tools declare them.
SessionChange = Annotated[
    SessionInvitation | RemoveMember | RequestAllocation,
    Field(discriminator="kind"),
]

_CHANGE: TypeAdapter[Change] = TypeAdapter(Change)


class _Body(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    # The project of the session that sends a request with a project token.
    project_id: ProjectId | None = None


class ProposalBody(_Body):
    """A change to propose as a request."""

    change: Change


class ConsoleProposal(PlatformChange):
    """A reviewed proposal and the digest the console echoes when submitting it."""

    proposal_sha256: ProposalDigest


class SubmissionBody(_Body):
    """A proposed change to submit under an operation identifier."""

    operation_id: OperationId | None = None
    change: Change
    proposal_sha256: ProposalDigest | None = None


class WithdrawalBody(_Body):
    """The withdrawal of a waiting request, an operation of its own."""

    operation_id: OperationId | None = None
    target_operation_id: OperationId


class DecisionBody(BaseModel):
    """A person's decision on a waiting request."""

    model_config = ConfigDict(extra="forbid", strict=True)

    decision: Literal["approve", "deny"]


@dataclass(frozen=True)
class RequestLimits:
    """How many requests may wait at once, and how long one waits before it expires."""

    per_session: int = 5
    per_requester: int = 10
    lifetime: timedelta = timedelta(days=7)


@dataclass(frozen=True)
class PlatformRequest:
    """A submitted request as its requester and its deciders see it."""

    sequence: int
    requester: str
    operation_id: str
    project_id: str
    channel: Channel
    session: str | None
    change: dict[str, JsonValue]
    deciding_role: DecidingRole
    basis: dict[str, JsonValue]
    registry_revision: int
    state: State
    reason: str | None
    submitted_at: datetime
    expires_at: datetime
    # The reviewed submission's key for a repeated operation identifier.
    submission_sha256: str
    # Set when a list shows a waiting request whose state changed, with the current one.
    stale: bool = False
    current: dict[str, JsonValue] | None = None

    def to_json(
        self, researcher_id: Callable[[str], str], *, reveal: bool = True
    ) -> dict[str, JsonValue]:
        """Return the request, naming the requester by identifier.

        Without ``reveal`` the change names no email address, only whether it binds one.
        """
        change = self.change if reveal else _redacted(self.change)
        return {
            "request": self.sequence,
            "requester": researcher_id(self.requester),
            "operation_id": self.operation_id,
            "project_id": self.project_id,
            "channel": self.channel,
            "session": self.session,
            "kind": change["kind"],
            "change": change,
            "deciding_role": self.deciding_role,
            "basis": self.basis,
            "registry_revision": self.registry_revision,
            "state": self.state,
            "status": STATUSES[self.state],
            "reason": self.reason,
            "submitted_at": self.submitted_at.isoformat(),
            "expires_at": self.expires_at.isoformat(),
            "stale": self.stale,
            "current": self.current,
        }


@dataclass(frozen=True)
class Pending:
    """A waiting request in the list of a person who may decide it."""

    request: PlatformRequest
    # The decisions the person may send now.
    decisions: tuple[Literal["approve", "deny"], ...]
    # Whether the person holds the deciding role; only then does the list show an
    # invitation's email address.
    decider: bool


@dataclass(frozen=True)
class Observed:
    """What an operation identifier names: a request, a withdrawal or nothing received."""

    operation_id: str
    status: Literal["queued", "completed", "denied", "cancelled", "failed"]
    reason: str
    request: PlatformRequest | None = None

    @classmethod
    def from_request(cls, request: PlatformRequest) -> Observed:
        """Describe the state of an authorized request snapshot."""
        reason = {
            "waiting": f"The request waits for the decision of an {request.deciding_role}.",
            "applied": "A decider approved the request, and it was applied.",
            "denied": "A decider denied the request.",
            "withdrawn": "The requester withdrew the request.",
            "expired": "The request expired before anybody decided it.",
        }[request.state]
        return cls(request.operation_id, STATUSES[request.state], reason, request)


def observation(
    observed: Observed, *, service_id: str, project_context_id: str, observed_at: datetime
) -> PlatformOperationObservation:
    """Report an operation in the observation contract that Heartwood gateways read."""
    return PlatformOperationObservation(
        project_context_id=project_context_id,
        operation_id=observed.operation_id,
        service_id=service_id,
        backend_operation_ref=(
            observed.operation_id
            if observed.request is None
            else f"request-{observed.request.sequence}"
        ),
        observed_at=observed_at,
        status=observed.status,
        platform_record_ref=(
            "journal" if observed.request is None else f"journal-entry-{observed.request.sequence}"
        ),
        limitations=(observed.reason,),
    )


@dataclass(frozen=True)
class _Assessment:
    """Who decides a change and the registry state it depends on."""

    deciding_role: DecidingRole
    basis: dict[str, JsonValue]
    effects: tuple[str, ...]


@dataclass
class _Caller:
    """The requester or decider of one call, and the session a project token acts in."""

    subject: str
    channel: Channel
    # The project of a project token's client; None for a console token.
    project: str | None
    session: str | None = None
    # The project a project token's call named, as the operation binding does.
    named_project: str | None = None
    # The verified launch context of a request tool call.
    context_id: str | None = None

    def bind_session(self, state: RegistryState) -> None:
        """Find the session of a project token's subject and check the project it names.

        A project token of somebody who is no longer a member of its project is refused,
        as the launch context refuses it.
        """
        if self.project is None:
            return
        self.session = state.session_id(self.subject, self.project)
        if self.named_project not in (None, self.project):
            raise OperationRefusedError(403, "project_id is not the project of the token")
        if state.role(self.subject, self.project) is None:
            raise OperationRefusedError(403, "not a member of the project")
        if self.context_id is not None and self.session != self.context_id:
            raise OperationScopeError

    def require_session(self) -> None:
        """A project token needs a current session to act on an operation."""
        if self.project is not None and self.session is None:
            raise OperationRefusedError(403, "no session in the project")


class OperationScopeError(OperationRefusedError):
    """A project token tried to access an operation outside its session."""

    def __init__(self) -> None:
        """Refuse without disclosing the operation or the context that owns it."""
        super().__init__(403, "the operation is outside the session's scope")


class Requests:
    """Proposes, records and decides platform requests, journaling each step."""

    def __init__(
        self,
        registry: Registry,
        journal: Journal,
        operations: Operations,
        ledger: Ledger,
        researcher_id: Callable[[str], str],
        limits: RequestLimits = RequestLimits(),
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        """Keep requests in the registry's database and apply them through ``operations``."""
        self._registry = registry
        self._journal = journal
        self._operations = operations
        self._ledger = ledger
        self._researcher_id = researcher_id
        self._limits = limits
        self._clock = clock
        with registry.change() as state:
            for statement in _SCHEMA.split(";"):
                state.connection.execute(statement)

    def json(self, request: PlatformRequest, *, reveal: bool = True) -> dict[str, JsonValue]:
        """Return a request, naming the requester by researcher identifier.

        A request's email address is shown to its decider and to its requester in the
        console, and never to a session, whose observations reach its agent.
        """
        return request.to_json(self._researcher_id, reveal=reveal)

    def _keyed(self, change: dict[str, JsonValue]) -> dict[str, JsonValue]:
        """Return a change with its email address replaced by the address's keyed digest."""
        email = change.get("email")
        if not isinstance(email, str) or self._operations.invitations is None:
            return change
        return {**change, "email": self._operations.invitations.email_digest(email)}

    def effects(self, change: dict[str, JsonValue], basis: dict[str, JsonValue]) -> tuple[str, ...]:
        """Return the effects of a change against the registry state it was proposed on."""
        return request_effects(change, basis, self._ledger.denomination.unit)

    def _change_digest(self, change: dict[str, JsonValue]) -> str:
        return _digest(self._keyed(change))

    def _submission_key(self, change: dict[str, JsonValue], proposal_sha256: str | None) -> str:
        change_sha256 = self._change_digest(change)
        if proposal_sha256 is None:
            return change_sha256
        return _digest({"change_sha256": change_sha256, "proposal_sha256": proposal_sha256})

    # Discovery and proposals.

    def offered(
        self, caller: Researcher | ConsoleUser, project: str, *, state: RegistryState | None = None
    ) -> list[tuple[RequestKind, DecidingRole]]:
        """Return the request kinds the caller may send for a project, with their deciders.

        A project token offers only kinds for the project of its session.
        """
        if isinstance(caller, Researcher) and project != caller.project:
            return []
        offered: list[tuple[RequestKind, DecidingRole]] = []
        with self._registry.change() if state is None else nullcontext(state) as current:
            for kind in REQUEST_KINDS:
                if isinstance(caller, Researcher) and kind in SESSION_EXCLUDED_KINDS:
                    continue
                with suppress(OperationRefusedError):
                    offered.append((kind, self._decider(kind, caller.subject, project, current)))
        return offered

    def propose(
        self, caller: Researcher | ConsoleUser, body: ProposalBody, *, context_id: str | None = None
    ) -> PlatformChange:
        """Describe a request and record the proposal; nothing is submitted."""
        found = self._caller(caller, body.project_id, context_id=context_id)
        change = body.change
        named = self._named(change)
        now = self._clock()
        with self._registry.change() as state:
            found.bind_session(state)
            self._scope(found, change)
            assessment = self._assess(change, found.subject, named, state)
            proposed = PlatformChange(
                kind=change.kind,
                project_id=change.project,
                change=_dump(change),
                effects=assessment.effects,
                deciding_role=assessment.deciding_role,
                registry_revision=state.revision(),
                basis=assessment.basis,
                proposed_at=now,
                valid_until=now + timedelta(seconds=PROPOSAL_SECONDS),
            )
            proposal_sha256 = self._proposal_digest(proposed)
            quote = proposal_sha256 if isinstance(caller, ConsoleUser) else None
            connection = state.connection
            connection.execute(
                "DELETE FROM request_proposal WHERE valid_until <= ?", (now.isoformat(),)
            )
            connection.execute(
                "INSERT OR REPLACE INTO request_proposal VALUES (?, ?, ?, ?, ?)",
                (
                    found.subject,
                    self._submission_key(proposed.change, quote),
                    proposal_sha256,
                    canonical_json(assessment.basis),
                    proposed.valid_until.isoformat(),
                ),
            )
            connection.execute(
                "DELETE FROM request_proposal WHERE requester = ? AND rowid NOT IN"
                " (SELECT rowid FROM request_proposal WHERE requester = ?"
                " ORDER BY valid_until DESC, rowid DESC LIMIT ?)",
                (found.subject, found.subject, _PROPOSALS_PER_REQUESTER),
            )
        if quote is not None:
            return ConsoleProposal(**proposed.model_dump(), proposal_sha256=quote)
        return proposed

    # Submission, observation and withdrawal by the requester.

    def submit(
        self,
        caller: Researcher | ConsoleUser,
        body: SubmissionBody,
        *,
        context_id: str | None = None,
    ) -> PlatformRequest:
        """Queue a proposed request for its decider, once per operation identifier."""
        found = self._caller(caller, body.project_id, context_id=context_id)
        quote = body.proposal_sha256
        if isinstance(caller, ConsoleUser) and quote is None:
            raise OperationRefusedError(422, "a console submission needs proposal_sha256")
        if isinstance(caller, Researcher) and quote is not None:
            raise OperationRefusedError(422, "a session submission does not take proposal_sha256")
        change = body.change
        recorded = _dump(change)
        named = self._named(change)
        now = self._clock()
        digest = self._submission_key(recorded, quote)
        refusal: OperationRefusedError | None = None
        with self._registry.change() as state:
            self._expire(state, now)
            identified: str | None = None
            try:
                found.bind_session(state)
                operation_id = identified = self._operation_id(found, body.operation_id)
                existing = self._load_scoped(state, found, operation_id)
                if existing == "refused":
                    # The same submission is refused again, as it was, without a new entry.
                    raise self._earlier_refusal(state, found.subject, operation_id, digest)
                if existing is not None:
                    return self._repeated(existing, digest)
                self._scope(found, change)
                assessment = self._assess(change, found.subject, named, state)
                proposal = self._proposal(state, found.subject, digest, quote, assessment, now)
                self._limit(state, found)
            except _EarlierRefusalError as earlier:
                raise earlier.refusal from None
            except OperationScopeError:
                raise
            except OperationRefusedError as refused:
                refusal = refused
                self._append(
                    state,
                    found,
                    recorded,
                    "refused",
                    reason=refused.reason,
                    operation_id=body.operation_id,
                )
                if identified is not None and not isinstance(refused, IdentifierError):
                    # The refusal stays observable under its identifier, so reading the
                    # operation again reports it and records no never-received identifier.
                    state.connection.execute(
                        "INSERT INTO platform_request (requester, operation_id, kind,"
                        " project_id, session_id, change_sha256, reason, refusal_status)"
                        " VALUES (?, ?, 'refused', ?, ?, ?, ?, ?)",
                        (
                            found.subject,
                            identified,
                            found.project or change.project,
                            found.session,
                            digest,
                            refused.reason,
                            refused.status,
                        ),
                    )
            if refusal is None:
                sequence = self._append(
                    state,
                    found,
                    recorded,
                    "waiting",
                    operation_id=operation_id,
                    proposal_sha256=proposal,
                )
                state.connection.execute(
                    "INSERT INTO platform_request (requester, operation_id, kind, sequence,"
                    " project_id, channel, session_id, change, change_sha256, named_subject,"
                    " deciding_role, basis, registry_revision, state, submitted_at, expires_at)"
                    " VALUES (?, ?, 'request', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'waiting', ?, ?)",
                    (
                        found.subject,
                        operation_id,
                        sequence,
                        change.project,
                        found.channel,
                        found.session,
                        canonical_json(recorded),
                        digest,
                        named,
                        assessment.deciding_role,
                        canonical_json(assessment.basis),
                        state.revision(),
                        now.isoformat(),
                        (now + self._limits.lifetime).isoformat(),
                    ),
                )
                # A proposal is submitted once; a retry under the same identifier returns
                # the request before it looks for a proposal.
                state.connection.execute(
                    "DELETE FROM request_proposal WHERE requester = ? AND change_sha256 = ?",
                    (found.subject, digest),
                )
                created = self._load(state, found.subject, operation_id)
        if refusal is not None:
            raise refusal
        assert isinstance(created, PlatformRequest)
        return created

    def observe(
        self,
        caller: Researcher | ConsoleUser,
        operation_id: str,
        project_id: str | None = None,
        *,
        context_id: str | None = None,
    ) -> Observed:
        """Report what the caller's operation identifier names.

        An identifier never received is recorded, reported as failed and refused afterwards.
        """
        found = self._caller(caller, project_id, context_id=context_id)
        now = self._clock()
        with self._registry.change() as state:
            found.bind_session(state)
            found.require_session()
            self._expire(state, now)
            existing = self._load_scoped(state, found, operation_id)
            if existing is None:
                self._mark_absent(state, found, operation_id)
                existing = "absent"
            return self._observed(state, found.subject, operation_id, existing)

    def _mark_absent(self, state: RegistryState, caller: _Caller, operation_id: str) -> None:
        """Record an identifier observed before it was submitted, so it stays refused.

        Only a member, or a requester who sent a request before, records one, and at
        most ``_ABSENT_PER_REQUESTER`` of them.
        """
        counts = dict(
            state.connection.execute(
                "SELECT kind, count(*) FROM platform_request WHERE requester = ? GROUP BY kind",
                (caller.subject,),
            ).fetchall()
        )
        if not state.has_membership(caller.subject) and not counts.get("request"):
            raise OperationRefusedError(403, "not a member of a project")
        if counts.get("absent", 0) >= _ABSENT_PER_REQUESTER:
            raise OperationRefusedError(
                429, "the requester observed too many operation identifiers it never submitted"
            )
        state.connection.execute(
            "INSERT INTO platform_request (requester, operation_id, kind, project_id, session_id)"
            " VALUES (?, ?, 'absent', ?, ?)",
            (caller.subject, operation_id, caller.project, caller.session),
        )

    def withdraw(
        self,
        caller: Researcher | ConsoleUser,
        body: WithdrawalBody,
        *,
        context_id: str | None = None,
    ) -> Observed:
        """Withdraw the caller's waiting request; a decided request stays as it is."""
        found = self._caller(caller, body.project_id, context_id=context_id)
        now = self._clock()
        with self._registry.change() as state:
            found.bind_session(state)
            found.require_session()
            self._expire(state, now)
            operation_id = self._operation_id(found, body.operation_id)
            existing = self._load_scoped(state, found, operation_id)
            if existing is not None:
                target = state.connection.execute(
                    "SELECT target FROM platform_request WHERE requester = ? AND operation_id = ?",
                    (found.subject, operation_id),
                ).fetchone()[0]
                if existing == "absent":
                    raise IdentifierError("not-received")
                if existing != "withdrawal" or target != body.target_operation_id:
                    raise IdentifierError("conflict")
                return self._observed(state, found.subject, operation_id, existing)
            request = self._load_scoped(state, found, body.target_operation_id)
            if not isinstance(request, PlatformRequest):
                raise OperationRefusedError(404, "no such request")
            # One withdrawal names a request, so withdrawals grow only with requests.
            earlier = state.connection.execute(
                "SELECT operation_id FROM platform_request"
                " WHERE requester = ? AND kind = 'withdrawal' AND target = ?",
                (found.subject, body.target_operation_id),
            ).fetchone()
            if earlier is not None:
                raise OperationRefusedError(
                    409, f"the withdrawal {earlier[0]} already names this request"
                )
            if request.state == "waiting":
                self._close(
                    state,
                    request,
                    "withdrawn",
                    "the requester withdrew it",
                    found,
                    operation_id=operation_id,
                )
            state.connection.execute(
                "INSERT INTO platform_request (requester, operation_id, kind, target)"
                " VALUES (?, ?, 'withdrawal', ?)",
                (found.subject, operation_id, body.target_operation_id),
            )
            return self._observed(state, found.subject, operation_id, "withdrawal")

    # Decisions by another person.

    def pending(self, caller: Researcher | ConsoleUser, *, own: bool = False) -> list[Pending]:
        """Return a console caller's waiting queue, marking stale requests.

        Each comes with the decisions the caller may send now: its decider may approve
        a request that is not stale, and anybody listed may deny it. An administrator
        sees every request of another person, also one that owners decide. With ``own``
        the queue lists only the caller's waiting requests, with no offered decision.
        """
        if not isinstance(caller, ConsoleUser):
            raise OperationRefusedError(403, "a project token decides no request")
        now = self._clock()
        pending: list[Pending] = []
        with self._registry.change() as state:
            self._expire(state, now)
            rows = state.connection.execute(
                "SELECT requester, operation_id FROM platform_request"
                " WHERE kind = 'request' AND state = 'waiting'"
                " AND (NOT ? OR requester = ?) ORDER BY sequence",
                (own, caller.subject),
            ).fetchall()
            for requester, operation_id in rows:
                request = self._load(state, requester, operation_id)
                assert isinstance(request, PlatformRequest)
                if own:
                    pending.append(Pending(self._current(request, state), (), False))
                    continue
                if self._may_decide(request, caller.subject, state, deny=True) is not None:
                    continue
                current = self._current(request, state)
                decider = self._decides(request, caller.subject, state)
                pending.append(
                    Pending(
                        current,
                        ("approve", "deny") if decider and not current.stale else ("deny",),
                        decider,
                    )
                )
        return pending

    def decide(
        self, caller: Researcher | ConsoleUser, sequence: int, body: DecisionBody
    ) -> tuple[PlatformRequest, dict[str, object]]:
        """Approve or deny a waiting request, and return what the applied operation reported.

        Every decision needs a recent sign-in of the decider, checked after the decider
        and journaled as refused like an operation's refusal.

        An approval applies the requested operation as the decider's own, in the
        transaction that marks the request applied, and is refused for a stale request.
        Only this answer carries what the operation reported, such as an invitation's code.
        """
        if not isinstance(caller, ConsoleUser):
            raise OperationRefusedError(403, "a project token decides no request")
        deny = body.decision == "deny"
        refusal: OperationRefusedError | None = None
        with self._registry.change() as state:
            self._expire(state, self._clock())
            try:
                request = self._by_sequence(state, sequence)
                # Closed requests may have dropped fields that an operation requires.
                if deny or request.state != "waiting":
                    self._check_decider(request, caller.subject, state, deny=deny)
            except OperationRefusedError as refused:
                # Commit expiry, redaction and their journal entries before returning a refusal.
                refusal = refused
            else:
                if deny:
                    decider = _Caller(caller.subject, caller.interface, None)
                    try:
                        self._operations.require_recent_sign_in(caller)
                    except OperationRefusedError as refused:
                        # The refusal is journaled; the transaction commits it.
                        self._append(
                            state,
                            decider,
                            request.change,
                            "refused",
                            reason=refused.reason,
                            request=request.sequence,
                        )
                        refusal = refused
                    else:
                        self._close(state, request, "denied", "the decider denied it", decider)
                        return self._reload(state, request), {}
        if refusal is not None:
            raise refusal
        operation = self._operation(request)

        def check(state: RegistryState) -> None:
            self._expire(state, self._clock())
            current = self._by_sequence(state, sequence)
            self._check_decider(current, caller.subject, state)
            # Operations.run journals this refusal with the request.
            self._operations.require_recent_sign_in(caller)
            fresh = self._current(current, state)
            if fresh.stale:
                raise OperationRefusedError(
                    409,
                    "the request is stale: the registry changed since it was submitted",
                    {"current": fresh.current},
                )

        def applied(state: RegistryState) -> None:
            if request.change["kind"] == "project.request":
                state.add_member(request.requester, request.project_id, "owner")
            state.connection.execute(
                "UPDATE platform_request SET state = 'applied', reason = ?, change = ?"
                " WHERE sequence = ?",
                ("the decider approved it", canonical_json(_redacted(request.change)), sequence),
            )

        result = self._operations.run(
            operation, caller, approval=Approval(sequence, check, applied)
        )
        with self._registry.change() as state:
            return self._reload(state, request), result.details

    # Deciders and the state a request depends on.

    def _decider(
        self, kind: RequestKind, requester: str, project: str, state: RegistryState
    ) -> DecidingRole:
        """Return who decides a kind for a requester, or refuse a kind nobody else decides."""
        if not state.managed:
            raise OperationRefusedError(403, "the registry follows the chart values")
        if kind == "project.request":
            if not state.has_membership(requester):
                raise OperationRefusedError(403, "not a member of a project")
        elif state.role(requester, project) is None:
            raise OperationRefusedError(403, "not a member of the project")
        if kind in _OWNER_DECIDED and any(owner != requester for owner in state.owners(project)):
            return "owner"
        if any(subject != requester for subject in state.administrators()):
            return "administrator"
        raise OperationRefusedError(403, "nobody other than the requester can decide this request")

    def _assess(
        self, change: Change, requester: str, named: str | None, state: RegistryState
    ) -> _Assessment:
        """Decide whether a change can be requested now, by whom it is decided and on what."""
        role = self._decider(change.kind, requester, change.project, state)
        basis: dict[str, JsonValue] = {"deciding_role": role}
        if not isinstance(change, RequestProject):
            # A requester who left and joined again is another membership than the one
            # that made the request.
            basis["requester_since"] = state.member_since(requester, change.project)
        if isinstance(change, RequestProject):
            self._operations.require_available_project_id(change.project, state)
            basis["project_exists"] = False
        elif isinstance(change, InviteMember):
            if self._operations.invitations is None:
                raise OperationRefusedError(403, "invitations are not offered")
        elif isinstance(change, RequestAllocation):
            allocated = Ledger.allocated(state.connection, change.project, change.category)
            if allocated == Decimal(change.amount):
                raise OperationRefusedError(409, "the budget already has this allocation")
            basis["allocated"] = format(allocated, "f")
        else:
            member_role = None if named is None else state.role(named, change.project)
            if named is None or member_role is None:
                raise OperationRefusedError(404, "not a member of the project")
            basis["member_role"] = member_role
            # A member who left and joined again is another membership than the one the
            # request was made about.
            basis["member_since"] = state.member_since(named, change.project)
            if isinstance(change, SetRole) and member_role == change.role:
                raise OperationRefusedError(409, "the member already has this role")
        return _Assessment(role, basis, self.effects(_dump(change), basis))

    def _current(self, request: PlatformRequest, state: RegistryState) -> PlatformRequest:
        """Return a waiting request with whether its registry state changed since submission."""
        change = _CHANGE.validate_python(request.change)
        named = self._named_subject(state, request)
        try:
            current = self._assess(change, request.requester, named, state).basis
        except OperationRefusedError as refused:
            current = {"refused": refused.reason}
        if current == request.basis:
            return request
        return replace(request, stale=True, current=current)

    def _may_decide(
        self, request: PlatformRequest, subject: str, state: RegistryState, *, deny: bool = False
    ) -> str | None:
        """Return why a subject may not decide a request, or None when it may.

        An administrator may deny any waiting request, and an owner's request that no
        other owner can decide any more is listed to administrators, who can deny it, so
        it does not stay waiting until it expires. Approving stays with the request's
        decider; such a request is stale, so its approval is refused.
        """
        if subject == request.requester:
            return "a requester cannot decide their own request"
        if state.is_administrator(subject) and (deny or self._orphaned(request, state)):
            return None
        if request.deciding_role == "owner":
            if state.role(subject, request.project_id) != "owner":
                return "an owner of the project decides this request"
        elif not state.is_administrator(subject):
            return "an administrator decides this request"
        return None

    @staticmethod
    def _decides(request: PlatformRequest, subject: str, state: RegistryState) -> bool:
        """Return whether a subject holds the role that decides a request, as not its requester."""
        if subject == request.requester:
            return False
        if request.deciding_role == "owner":
            return state.role(subject, request.project_id) == "owner"
        return state.is_administrator(subject)

    @staticmethod
    def _orphaned(request: PlatformRequest, state: RegistryState) -> bool:
        """Return whether no owner other than the requester can decide an owner's request."""
        return request.deciding_role == "owner" and not any(
            owner != request.requester for owner in state.owners(request.project_id)
        )

    def _check_decider(
        self, request: PlatformRequest, subject: str, state: RegistryState, *, deny: bool = False
    ) -> None:
        if request.state != "waiting":
            raise OperationRefusedError(409, f"the request is {request.state}")
        reason = self._may_decide(request, subject, state, deny=deny)
        if reason is not None:
            raise OperationRefusedError(403, reason)

    # The caller, its binding and the limits.

    def _caller(
        self, caller: Researcher | ConsoleUser, project_id: str | None, *, context_id: str | None
    ) -> _Caller:
        if isinstance(caller, ConsoleUser):
            return _Caller(caller.subject, caller.interface, None)
        # A project token names the project of its client; a request from it must name
        # the same project, as a Heartwood gateway's operation binding does.
        return _Caller(
            caller.subject, "agent", caller.project, named_project=project_id, context_id=context_id
        )

    def _operation_id(self, caller: _Caller, operation_id: str | None) -> str:
        if caller.channel == "agent" and (operation_id is None or caller.named_project is None):
            raise OperationRefusedError(
                403, "a request from a session needs the Heartwood operation binding"
            )
        if operation_id is None:
            raise OperationRefusedError(422, "a request needs an operation identifier")
        return operation_id

    def _scope(self, caller: _Caller, change: Change) -> None:
        """Bind a project token's request to its session and the session's project."""
        if caller.project is None:
            return
        if change.kind in SESSION_EXCLUDED_KINDS:
            raise OperationRefusedError(403, f"a session cannot request {change.kind}")
        if isinstance(change, InviteMember) and change.role not in SESSION_INVITATION_ROLES:
            raise OperationRefusedError(403, "a session invites researchers only")
        if change.project != caller.project:
            raise OperationRefusedError(403, "a session requests changes to its own project")
        caller.require_session()

    def _proposal(
        self,
        state: RegistryState,
        requester: str,
        submission_sha256: str,
        proposal_sha256: str | None,
        assessment: _Assessment,
        now: datetime,
    ) -> str:
        """Return the digest of the valid proposal of a change, or refuse a missing or stale one."""
        row = state.connection.execute(
            "SELECT proposal_sha256, basis, valid_until FROM request_proposal"
            " WHERE requester = ? AND change_sha256 = ?",
            (requester, submission_sha256),
        ).fetchone()
        if (
            row is None
            or datetime.fromisoformat(row[2]) <= now
            or (proposal_sha256 is not None and row[0] != proposal_sha256)
        ):
            raise OperationRefusedError(409, "the change has no valid proposal; propose it again")
        if json.loads(row[1]) != assessment.basis:
            raise OperationRefusedError(
                409,
                "the proposal is stale: the registry changed since it was proposed",
                {"current": assessment.basis},
            )
        return str(row[0])

    def _limit(self, state: RegistryState, caller: _Caller) -> None:
        waiting = state.connection.execute(
            "SELECT count(*) FROM platform_request"
            " WHERE requester = ? AND kind = 'request' AND state = 'waiting'",
            (caller.subject,),
        ).fetchone()[0]
        if waiting >= self._limits.per_requester:
            raise OperationRefusedError(
                429, f"the requester already has {self._limits.per_requester} waiting requests"
            )
        if caller.session is not None:
            in_session = state.connection.execute(
                "SELECT count(*) FROM platform_request"
                " WHERE session_id = ? AND kind = 'request' AND state = 'waiting'",
                (caller.session,),
            ).fetchone()[0]
            if in_session >= self._limits.per_session:
                raise OperationRefusedError(
                    429, f"the session already has {self._limits.per_session} waiting requests"
                )

    # Records and journal entries.

    def _append(
        self,
        state: RegistryState,
        caller: _Caller,
        operation: dict[str, JsonValue],
        outcome: Outcome,
        *,
        reason: str | None = None,
        request: int | None = None,
        operation_id: str | None = None,
        proposal_sha256: str | None = None,
    ) -> int:
        entry = self._journal.append(
            state.connection,
            recorded_at=self._clock(),
            actor=self._researcher_id(caller.subject),
            channel=caller.channel,
            operation=journaled(operation),
            outcome=outcome,
            reason=reason,
            request=request,
            operation_id=operation_id,
            session=caller.session,
            proposal_sha256=proposal_sha256,
        )
        sequence = entry["sequence"]
        assert isinstance(sequence, int)
        return sequence

    def _close(
        self,
        state: RegistryState,
        request: PlatformRequest,
        outcome: Literal["denied", "withdrawn", "expired"],
        reason: str,
        actor: _Caller,
        *,
        operation_id: str | None = None,
    ) -> None:
        self._append(
            state,
            actor,
            request.change,
            outcome,
            reason=reason,
            request=request.sequence,
            operation_id=operation_id,
        )
        state.connection.execute(
            "UPDATE platform_request SET state = ?, reason = ?, change = ? WHERE sequence = ?",
            (outcome, reason, canonical_json(_redacted(request.change)), request.sequence),
        )

    def _expire(self, state: RegistryState, now: datetime) -> None:
        """Expire every waiting request whose lifetime ended, journaling each."""
        rows = state.connection.execute(
            "SELECT requester, operation_id FROM platform_request"
            " WHERE kind = 'request' AND state = 'waiting' AND expires_at <= ?",
            (now.isoformat(),),
        ).fetchall()
        for requester, operation_id in rows:
            request = self._load(state, requester, operation_id)
            assert isinstance(request, PlatformRequest)
            owner = _Caller(request.requester, request.channel, None, request.session)
            self._close(state, request, "expired", "nobody decided it before it expired", owner)

    def _proposal_digest(self, proposed: PlatformChange) -> str:
        """Return the digest of a proposal, with its email address keyed."""
        document = proposed.model_dump(mode="json")
        return _digest({**document, "change": self._keyed(document["change"])})

    def _repeated(
        self,
        existing: PlatformRequest | Literal["withdrawal", "absent", "refused"],
        submission_sha256: str,
    ) -> PlatformRequest:
        if existing == "absent":
            raise IdentifierError("not-received")
        if existing in ("withdrawal", "refused") or (
            isinstance(existing, PlatformRequest)
            and existing.submission_sha256 != submission_sha256
        ):
            raise IdentifierError("conflict")
        assert isinstance(existing, PlatformRequest)
        return existing

    @staticmethod
    def _earlier_refusal(
        state: RegistryState, requester: str, operation_id: str, submission_sha256: str
    ) -> Exception:
        """Return the refusal of an earlier submission under the identifier, or a conflict."""
        row = state.connection.execute(
            "SELECT change_sha256, refusal_status, reason FROM platform_request"
            " WHERE requester = ? AND operation_id = ?",
            (requester, operation_id),
        ).fetchone()
        if row[0] != submission_sha256:
            return IdentifierError("conflict")
        # The identifier stays spent on the refused submission, so a new attempt needs another.
        return _EarlierRefusalError(
            OperationRefusedError(
                int(row[1]),
                f"{row[2]}; the operation identifier is spent, so submit again under a new one",
            )
        )

    def _observed(
        self,
        state: RegistryState,
        requester: str,
        operation_id: str,
        existing: PlatformRequest | Literal["withdrawal", "absent", "refused"],
    ) -> Observed:
        if existing == "absent":
            return Observed(operation_id, "failed", "The service never received this operation.")
        if existing == "refused":
            reason = state.connection.execute(
                "SELECT reason FROM platform_request WHERE requester = ? AND operation_id = ?",
                (requester, operation_id),
            ).fetchone()[0]
            return Observed(operation_id, "denied", str(reason))
        if existing == "withdrawal":
            target = state.connection.execute(
                "SELECT target FROM platform_request WHERE requester = ? AND operation_id = ?",
                (requester, operation_id),
            ).fetchone()[0]
            request = self._load(state, requester, target)
            assert isinstance(request, PlatformRequest)
            # The withdrawal completed either way; its reason says whether it withdrew the
            # request, which a request decided before it arrived keeps.
            reason = (
                f"The request {target} is withdrawn."
                if request.state == "withdrawn"
                else f"The request {target} was already {request.state}; nothing was withdrawn."
            )
            return Observed(operation_id, "completed", reason, request)
        return Observed.from_request(existing)

    def _load_scoped(
        self, state: RegistryState, caller: _Caller, operation_id: str
    ) -> PlatformRequest | Literal["withdrawal", "absent", "refused"] | None:
        """Check the stored operation or withdrawal target against a verified session."""
        if caller.project is not None:
            scope = state.connection.execute(
                "SELECT coalesce(target.project_id, operation.project_id),"
                " coalesce(target.session_id, operation.session_id)"
                " FROM platform_request AS operation LEFT JOIN platform_request AS target"
                " ON operation.kind = 'withdrawal' AND target.requester = operation.requester"
                " AND target.operation_id = operation.target AND target.kind = 'request'"
                " WHERE operation.requester = ? AND operation.operation_id = ?",
                (caller.subject, operation_id),
            ).fetchone()
            if scope is not None and (
                caller.session is None or scope != (caller.project, caller.session)
            ):
                raise OperationScopeError
        return self._load(state, caller.subject, operation_id)

    def _load(
        self, state: RegistryState, requester: str, operation_id: str
    ) -> PlatformRequest | Literal["withdrawal", "absent", "refused"] | None:
        row = state.connection.execute(
            f"SELECT kind, {_COLUMNS} FROM platform_request"
            " WHERE requester = ? AND operation_id = ?",
            (requester, operation_id),
        ).fetchone()
        if row is None:
            return None
        if row[0] != "request":
            return row[0]  # type: ignore[no-any-return]
        return _request(row[1:])

    def _by_sequence(self, state: RegistryState, sequence: int) -> PlatformRequest:
        row = state.connection.execute(
            f"SELECT {_COLUMNS} FROM platform_request WHERE sequence = ?",
            (sequence,),
        ).fetchone()
        if row is None:
            raise OperationRefusedError(404, "no such request")
        return _request(row)

    def _reload(self, state: RegistryState, request: PlatformRequest) -> PlatformRequest:
        return self._by_sequence(state, request.sequence)

    def _named(self, change: Change) -> str | None:
        """Resolve the member a change names before the write transaction starts."""
        if isinstance(change, RemoveMember | SetRole):
            return self._operations.subject_of(change.researcher)
        return None

    @staticmethod
    def _named_subject(state: RegistryState, request: PlatformRequest) -> str | None:
        row = state.connection.execute(
            "SELECT named_subject FROM platform_request WHERE sequence = ?", (request.sequence,)
        ).fetchone()
        return None if row is None else row[0]

    @staticmethod
    def _operation(request: PlatformRequest) -> Operation:
        """Return the operation that applies an approved request."""
        change = _CHANGE.validate_python(request.change)
        if isinstance(change, RequestProject):
            return CreateProject(
                kind="project.create",
                project=change.project,
                billing_attribution_ref=change.billing_attribution_ref,
                policy_ref=change.policy_ref,
            )
        if isinstance(change, RequestAllocation):
            return SetAllocation(
                kind="allocation.set",
                project=change.project,
                category=change.category,
                amount=change.amount,
            )
        return change


_COLUMNS = (
    "sequence, requester, operation_id, project_id, channel, session_id, change,"
    " deciding_role, basis, registry_revision, state, reason, submitted_at, expires_at,"
    " change_sha256"
)


def _request(row: tuple[object, ...]) -> PlatformRequest:
    (
        sequence,
        requester,
        operation_id,
        project_id,
        channel,
        session,
        change,
        deciding_role,
        basis,
        revision,
        state,
        reason,
        submitted_at,
        expires_at,
        change_sha256,
    ) = row
    assert isinstance(change, str)
    assert isinstance(basis, str)
    assert isinstance(submitted_at, str)
    assert isinstance(expires_at, str)
    return PlatformRequest(
        sequence=int(str(sequence)),
        requester=str(requester),
        operation_id=str(operation_id),
        project_id=str(project_id),
        channel=_CHANNELS.get(str(channel), "console"),
        session=None if session is None else str(session),
        change=json.loads(change),
        deciding_role="owner" if deciding_role == "owner" else "administrator",
        basis=json.loads(basis),
        registry_revision=int(str(revision)),
        state=_STATES[str(state)],
        reason=None if reason is None else str(reason),
        submitted_at=datetime.fromisoformat(submitted_at),
        expires_at=datetime.fromisoformat(expires_at),
        submission_sha256=str(change_sha256),
    )


_STATES: dict[str, State] = {state: state for state in STATUSES}
_CHANNELS: dict[str, Channel] = {"agent": "agent", "cli": "cli"}


def _redacted(change: dict[str, JsonValue]) -> dict[str, JsonValue]:
    """Return a change without an invitation's email address, only whether it binds one.

    A request keeps the address only while it waits for its decider.
    """
    if "email" not in change:
        return change
    redacted = {key: value for key, value in change.items() if key != "email"}
    redacted["email_bound"] = change["email"] is not None
    return redacted


def _dump(change: Change) -> dict[str, JsonValue]:
    return change.model_dump(mode="json")


def _digest(value: object) -> str:
    return hashlib.sha256(canonical_json(value).encode()).hexdigest()


class _EarlierRefusalError(Exception):
    """Carries the recorded refusal of a repeated submission past the journaling handler."""

    def __init__(self, refusal: OperationRefusedError) -> None:
        super().__init__(refusal.reason)
        self.refusal = refusal
