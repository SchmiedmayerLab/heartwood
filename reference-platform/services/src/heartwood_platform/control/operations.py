# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""Platform operations: typed changes to the registry and to sessions, and who may make them.

``authorize`` decides every operation from the registry and the kind of the caller's
token alone, whatever the console or Heartwood reviewed before. A console token names the
person, who names the project in the operation; a project token names the researcher and
the project of its client and makes no direct change. Each decision, applied or refused,
is journaled in the transaction that decides it. Operations that change only the registry
or the ledger commit with their entry; member removals and session operations, which act
on the cluster and the identity provider afterwards, commit an accepted entry and record
the outcome of the action in a second entry.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from contextlib import nullcontext
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Annotated, Literal

import httpx
from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from heartwood_platform.common.tokens import SIGN_IN_NOT_RECENT, ConsoleUser, Researcher
from heartwood_platform.control.budgets import Allocation, Category, Ledger
from heartwood_platform.control.effects import operation_effects, session_effects
from heartwood_platform.control.gateways import (
    ABSENT_GATEWAY,
    GatewayReplacedError,
    ReviewedGateway,
)
from heartwood_platform.control.idle import StopReason
from heartwood_platform.control.invitations import (
    InvitationRedeemedError,
    Invitations,
    Issued,
    OpenInvitation,
)
from heartwood_platform.control.journal import Channel, Journal, Outcome
from heartwood_platform.control.keycloak import failure
from heartwood_platform.control.launch import (
    LaunchService,
    NoSessionError,
    PlatformUpdatingError,
)
from heartwood_platform.control.litellm import InferenceGatewayError
from heartwood_platform.control.openshell import ProviderError
from heartwood_platform.control.proposals import (
    ProposalDigest,
    direct_basis,
    issue_direct,
    replacement_slot,
)
from heartwood_platform.control.registry import (
    NotAMemberError,
    Project,
    Registry,
    RegistryState,
    Role,
)
from heartwood_platform.control.researchers import RESEARCHER_ID_PATTERN
from heartwood_platform.control.sessions import SessionError

# Researcher identifiers and projects become part of redirect URIs and object names.
ResearcherId = Annotated[str, StringConstraints(pattern=RESEARCHER_ID_PATTERN)]
ProjectId = Annotated[str, StringConstraints(pattern=r"^[a-z0-9]([a-z0-9-]{0,30}[a-z0-9])?$")]
# The form of the references in a launch context.
Reference = Annotated[str, StringConstraints(pattern=r"^\S{1,512}$")]
# An amount in the denomination of the price sheet, with at most 18 integer and 12
# fractional digits.
Amount = Annotated[str, StringConstraints(pattern=r"^(0|[1-9][0-9]{0,17})(\.[0-9]{1,12})?$")]
# An expected email address, compared with the token's verified email claim.
Email = Annotated[str, StringConstraints(pattern=r"^[^@\s]{1,64}@[^@\s]{1,255}$", max_length=320)]

_LOGGER = logging.getLogger(__name__)


# How far ahead of the service's clock a token's auth_time may lie.
_CLOCK_LEEWAY_SECONDS = 60


class _Operation(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    project: ProjectId


class CreateProject(_Operation):
    """Add a project without members; an administrator operation."""

    kind: Literal["project.create"]
    billing_attribution_ref: Reference
    policy_ref: Reference


class RemoveMember(_Operation):
    """Remove a member from a project and revoke the member's session in it."""

    kind: Literal["member.remove"]
    researcher: ResearcherId


class SetRole(_Operation):
    """Give a member of a project the researcher or the owner role."""

    kind: Literal["role.set"]
    researcher: ResearcherId
    role: Role


class InviteMember(_Operation):
    """Invite the person with the named verified address to join a project."""

    kind: Literal["member.invite"]
    role: Role = "researcher"
    email: Email


class RevokeInvitation(_Operation):
    """Revoke an open invitation of a project, so its code no longer redeems."""

    kind: Literal["invitation.revoke"]
    invitation: Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{16}$")]


class ReplaceInvitation(_Operation):
    """Replace the code of an open invitation issued by the caller."""

    kind: Literal["invitation.replace"]
    invitation: Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{16}$")]


class SetAllocation(_Operation):
    """Set the amount allocated to a project's budget; an administrator operation."""

    kind: Literal["allocation.set"]
    category: Category
    amount: Amount


class _SessionOperation(_Operation):
    # The researcher whose session it is; without it, the caller's own session.
    researcher: ResearcherId | None = None


class LaunchSession(_SessionOperation):
    """Prepare a session for its gateway, creating it at the first launch."""

    kind: Literal["session.launch"]


class StopSession(_SessionOperation):
    """Stop a session's gateway until its next launch, keeping its volumes and namespace."""

    kind: Literal["session.stop"]


class DeleteSession(_SessionOperation):
    """Remove a session with its namespace, keys and reservation."""

    kind: Literal["session.delete"]


Operation = Annotated[
    CreateProject
    | InviteMember
    | RevokeInvitation
    | ReplaceInvitation
    | RemoveMember
    | SetRole
    | SetAllocation
    | LaunchSession
    | StopSession
    | DeleteSession,
    Field(discriminator="kind"),
]
Kind = Literal[
    "project.create",
    "member.invite",
    "invitation.revoke",
    "invitation.replace",
    "member.remove",
    "role.set",
    "allocation.set",
    "session.launch",
    "session.stop",
    "session.delete",
]
KINDS: tuple[Kind, ...] = (
    "project.create",
    "member.invite",
    "invitation.revoke",
    "invitation.replace",
    "member.remove",
    "role.set",
    "allocation.set",
    "session.launch",
    "session.stop",
    "session.delete",
)
# Kinds that change projects, members, roles or allocations, which follow the chart
# values in the values mode.
REGISTRY_KINDS: frozenset[str] = frozenset(
    {
        "project.create",
        "member.invite",
        "invitation.revoke",
        "invitation.replace",
        "member.remove",
        "role.set",
        "allocation.set",
    }
)
# Kinds that act outside the database after they are decided.
_ACTING_KINDS = frozenset({"member.remove", "session.launch", "session.stop", "session.delete"})
_ADMINISTRATOR_KINDS = frozenset({"project.create", "allocation.set"})
_OWNER_KINDS = frozenset(
    {"member.invite", "invitation.revoke", "invitation.replace", "member.remove", "role.set"}
)
_NO_OPEN_INVITATION = "no open invitation"


class ConfirmOperation(BaseModel):
    """The exact operation and the control-issued review confirmed by the caller."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    operation: Operation
    proposal_sha256: ProposalDigest


def session_offer(
    state: RegistryState,
    caller: ConsoleUser,
    kind: str,
    project: str,
    researcher: str | None,
    session_id: str | None,
    now: datetime,
    gateway: ReviewedGateway,
) -> dict[str, object]:
    """Issue the session review alongside the effects that the interfaces display."""
    operation = {"kind": kind, "project": project}
    if researcher is not None:
        operation["researcher"] = researcher
    effects = session_effects(kind, project, researcher, exists=session_id is not None)
    basis = direct_basis(state, caller, dict(operation), effects, session_id, gateway=gateway)
    quote, _ = issue_direct(state, caller, basis, now, session_operation=dict(operation))
    return {"operation": operation, "effects": effects, "proposal_sha256": quote}


def journaled(operation: Mapping[str, object]) -> dict[str, object]:
    """Return an operation as the journal records it, without an invitation's email address."""
    if operation.get("kind") != "member.invite":
        return dict(operation)
    recorded = {key: value for key, value in operation.items() if key != "email"}
    recorded["email_bound"] = operation.get("email") is not None
    return recorded


@dataclass(frozen=True)
class Decision:
    """Whether a caller may make an operation directly, and why not.

    ``administrator`` is whether only the administrator role allows it.
    """

    allowed: bool
    reason: str | None = None
    administrator: bool = False


_ALLOWED = Decision(allowed=True)


def authorize(
    operation: Operation, caller: Researcher | ConsoleUser, actor: str, state: RegistryState
) -> Decision:
    """Decide an operation from the caller's token kind and the registry alone.

    ``actor`` is the caller's researcher identifier, which a session operation compares
    with the researcher it names.
    """
    if isinstance(caller, Researcher):
        return Decision(False, "a project token makes no direct change")
    if operation.kind in REGISTRY_KINDS and not state.managed:
        return Decision(False, "the registry follows the chart values")
    decision = _member_decision(operation, caller, actor, state)
    if not decision.allowed and state.is_administrator(caller.subject):
        return Decision(True, administrator=True)
    return decision


def _member_decision(
    operation: Operation, caller: ConsoleUser, actor: str, state: RegistryState
) -> Decision:
    """Decide an operation from the caller's role in its project, without the administrator role."""
    if operation.kind in _ADMINISTRATOR_KINDS:
        return Decision(False, "the operation needs the administrator role")
    role = state.role(caller.subject, operation.project)
    if role is None:
        return Decision(False, "not a member of the project")
    if operation.kind in _OWNER_KINDS:
        return (
            _ALLOWED if role == "owner" else Decision(False, "the operation needs the owner role")
        )
    assert isinstance(operation, _SessionOperation)
    if operation.researcher not in (None, actor):
        return Decision(False, "the session belongs to another researcher")
    return _ALLOWED


class OperationRefusedError(Exception):
    """The operation was refused; ``status`` is the HTTP status that reports it."""

    def __init__(self, status: int, reason: str, details: dict[str, object] | None = None) -> None:
        """Refuse with a reason for the caller and what it may need to propose again."""
        super().__init__(reason)
        self.status = status
        self.reason = reason
        self.details = details or {}


class SignInNotRecentError(OperationRefusedError):
    """The caller last entered the password longer ago than the bound allows."""

    def __init__(self, bound: timedelta) -> None:
        """Refuse with the bound in seconds, which a client shows with the fresh sign-in."""
        seconds = int(bound.total_seconds())
        super().__init__(
            403,
            f"the change needs a sign-in within the last {seconds} seconds",
            {"code": SIGN_IN_NOT_RECENT, "recent_sign_in_seconds": seconds},
        )


@dataclass(frozen=True)
class Approval:
    """A person's approval of a waiting request, applied by the operation it requested.

    ``check`` runs first in the deciding transaction and refuses a request that is no
    longer waiting, current or the decider's to decide; ``applied`` records the request
    as applied in the same transaction. ``request`` is the sequence of its waiting entry.
    """

    request: int
    check: Callable[[RegistryState], None]
    applied: Callable[[RegistryState], None]


@dataclass
class Result:
    """The newest journal entry of an operation, its outcome and what it reports."""

    sequence: int
    outcome: Outcome = "applied"
    details: dict[str, object] = field(default_factory=dict)


class Operations:
    """Authorizes, journals and applies platform operations."""

    def __init__(
        self,
        registry: Registry,
        journal: Journal,
        launches: LaunchService,
        ledger: Ledger,
        researcher_id: Callable[[str], str],
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        invitations: Invitations | None = None,
        recent_sign_in: timedelta = timedelta(minutes=15),
        *,
        configured_projects: frozenset[str],
        project_created: Callable[[str], object] | None = None,
    ) -> None:
        """Apply operations to the registry, the ledger and the sessions of ``launches``.

        ``invitations`` issues the codes of ``member.invite``; without it, none is offered.
        ``recent_sign_in`` bounds how long before a decision on a request or a change that
        only the administrator role allows the person last entered their password.
        ``configured_projects`` reserves the chart's identifiers for projects it provisions.
        ``project_created`` runs after a ``project.create`` is applied, such as the creation
        of the project's client scope; a failure is logged, and the project's first launch
        does it again.
        """
        self._registry = registry
        self._journal = journal
        self._launches = launches
        self._ledger = ledger
        self._researcher_id = researcher_id
        self._clock = clock
        self.invitations = invitations
        self._recent_sign_in = recent_sign_in
        self._configured_projects = configured_projects
        self._project_created = project_created

    def require_recent_sign_in(self, caller: Researcher | ConsoleUser) -> None:
        """Refuse a console caller whose last password entry is older than the bound.

        The time comes from the signed token, which carries the identity provider
        session's ``auth_time``; a token without it is refused, and so is one whose time
        lies more than a minute ahead, because an institution's provider sets it with its
        own clock.
        """
        if not isinstance(caller, ConsoleUser):
            return
        now = self._clock().timestamp()
        if (
            caller.auth_time is None
            or now - caller.auth_time > self._recent_sign_in.total_seconds()
            or caller.auth_time - now > _CLOCK_LEEWAY_SECONDS
        ):
            raise SignInNotRecentError(self._recent_sign_in)

    def is_administrator(self, subject: str) -> bool:
        """Return whether the operator granted a subject the administrator role."""
        with self._registry.change() as state:
            return state.is_administrator(subject)

    def journal_entries(self) -> list[dict[str, object]]:
        """Return the verified journal."""
        return self._journal.entries()

    def require_available_project_id(self, project: str, state: RegistryState) -> None:
        """Refuse a new project identifier in use by the registry or chart."""
        if state.has_project(project):
            raise OperationRefusedError(409, "the project exists")
        if project in self._configured_projects:
            raise OperationRefusedError(409, "the project is configured in the chart")

    def open_invitations(
        self, caller: ConsoleUser | Researcher, project: str
    ) -> list[OpenInvitation]:
        """Check the caller's authority and list open invitations in one transaction."""
        invitations = self.invitations
        if invitations is None:
            raise OperationRefusedError(401, "no invitations are offered")
        with self._registry.change() as state:
            if not isinstance(caller, ConsoleUser) or (
                not state.is_administrator(caller.subject)
                and state.role(caller.subject, project) != "owner"
            ):
                raise OperationRefusedError(
                    403, "the invitations of a project need its owner or an administrator"
                )
            return invitations.open(project, state=state)

    def researcher_id(self, subject: str) -> str:
        """Return the researcher identifier of a subject."""
        return self._researcher_id(subject)

    def subject_of(self, researcher: str) -> str | None:
        """Return the subject of a researcher identifier, or None for nobody known."""
        return self._subject(researcher)

    def run(
        self,
        operation: Operation,
        caller: Researcher | ConsoleUser,
        *,
        approval: Approval | None = None,
        proposal_sha256: str | None = None,
    ) -> Result:
        """Decide and apply an operation, journal it, and return its newest journal entry.

        With ``approval``, the caller decides a waiting request by applying the operation
        it requested, and every entry names the request.
        """
        actor = self._researcher_id(caller.subject)
        target = self._target(operation, caller, actor)
        if (
            isinstance(operation, (_SessionOperation, RemoveMember))
            and target is not None
            and isinstance(caller, ConsoleUser)
        ):
            # Keep the reviewed session stable through acceptance and external cleanup.
            with self._launches.serialized(target, operation.project):
                gateway = self._observed_gateway(operation, caller, actor, target)
                return self._apply(
                    operation, caller, actor, target, approval, proposal_sha256, gateway
                )
        return self._apply(operation, caller, actor, target, approval, proposal_sha256)

    def _observed_gateway(
        self, operation: Operation, caller: Researcher | ConsoleUser, actor: str, target: str | None
    ) -> ReviewedGateway:
        """Read the pod outside the registry transaction, only for an authorized session action."""
        if not isinstance(operation, _SessionOperation) or target is None:
            return ABSENT_GATEWAY
        with self._registry.change() as state:
            if not authorize(operation, caller, actor, state).allowed:
                return ABSENT_GATEWAY
            session_id = state.session_id(target, operation.project)
        return (
            self._launches.observed_gateway(session_id)
            if session_id is not None
            else ABSENT_GATEWAY
        )

    def _apply(
        self,
        operation: Operation,
        caller: Researcher | ConsoleUser,
        actor: str,
        target: str | None,
        approval: Approval | None,
        proposal_sha256: str | None,
        gateway: ReviewedGateway = ABSENT_GATEWAY,
    ) -> Result:
        channel: Channel = "agent" if isinstance(caller, Researcher) else caller.interface
        recorded = journaled(operation.model_dump(mode="json"))
        acting = operation.kind in _ACTING_KINDS

        def append(
            state: RegistryState,
            outcome: Outcome,
            reason: str | None = None,
            decision: int | None = None,
        ) -> int:
            entry = self._journal.append(
                state.connection,
                recorded_at=self._clock(),
                actor=actor,
                channel=channel,
                operation=recorded,
                outcome=outcome,
                reason=reason,
                decision=decision,
                request=None if approval is None else approval.request,
                proposal_sha256=proposal_sha256
                if decision is None and outcome in {"applied", "accepted"}
                else None,
            )
            sequence = entry["sequence"]
            assert isinstance(sequence, int)
            return sequence

        # What a registry change reports, such as an invitation and its code, which only
        # this answer carries.
        details: dict[str, object] = {}
        with self._registry.change() as state:
            refusal = self._refusal(
                operation,
                caller,
                actor,
                target,
                state,
                approval,
                details,
                proposal_sha256=proposal_sha256,
                gateway=gateway,
            )
            issued = details.get("invitation")
            if isinstance(issued, dict):
                recorded["invitation"] = issued["id"]
            if refusal is not None:
                reason = refusal.reason
                if isinstance(operation, ReplaceInvitation) and refusal.status == 409:
                    # The journal is visible to administrators other than the issuer.
                    reason = _NO_OPEN_INVITATION
                append(state, "refused", reason)
            else:
                if operation.kind in REGISTRY_KINDS:
                    state.advance_revision()
                # The decision is journaled before anything acts on it.
                sequence = append(state, "accepted" if acting else "applied")
                if approval is not None:
                    approval.applied(state)
        if refusal is not None:
            raise refusal
        assert target is not None
        if isinstance(operation, CreateProject) and self._project_created is not None:
            try:
                self._project_created(operation.project)
            # The project exists, so the answer stays applied whatever this raises.
            except Exception as error:
                _LOGGER.warning(
                    "the setup of the created project %s failed and is repeated at its first"
                    " launch: %s",
                    operation.project,
                    failure(error),
                )
        if not acting:
            return Result(sequence, details=details)

        def complete(outcome: Outcome, reason: str | None = None) -> int:
            with self._registry.change() as state:
                return append(state, outcome, reason, decision=sequence)

        if isinstance(operation, RemoveMember):
            if self._revoke(target, operation.project):
                return Result(complete("applied"), "applied", {"revoked": True})
            failed = complete("failed", "the revocation failed; the next start retries it")
            return Result(failed, "failed", {"revoked": False})
        assert isinstance(operation, _SessionOperation)
        return self._session(operation, target, complete, gateway)

    def _review(
        self,
        operation: Operation,
        caller: ConsoleUser,
        target: str,
        state: RegistryState,
        gateway: ReviewedGateway,
    ) -> tuple[tuple[str, ...], str, str | None]:
        change = operation.model_dump(mode="json", exclude_none=True)
        session_id = None
        invitation_version = None
        if isinstance(operation, (_SessionOperation, RemoveMember)):
            session_id = state.session_id(target, operation.project)
        if isinstance(operation, _SessionOperation):
            effects = session_effects(
                operation.kind,
                operation.project,
                operation.researcher,
                exists=session_id is not None,
            )
        else:
            allocated = None
            if isinstance(operation, SetAllocation):
                allocated = format(
                    Ledger.allocated(state.connection, operation.project, operation.category), "f"
                )
            effects = operation_effects(change, allocated, self._ledger.denomination.unit)
        if isinstance(operation, InviteMember):
            if self.invitations is None:
                raise OperationRefusedError(403, "invitations are not offered")
            change["email"] = self.invitations.email_digest(operation.email)
        elif isinstance(operation, (ReplaceInvitation, RevokeInvitation)):
            if self.invitations is None:
                raise OperationRefusedError(403, "invitations are not offered")
            invitation_version = self.invitations.open_version(
                state, operation.project, operation.invitation
            )
        basis = direct_basis(
            state,
            caller,
            change,
            effects,
            session_id,
            invitation_version=invitation_version,
            gateway=gateway if isinstance(operation, _SessionOperation) else None,
        )
        return effects, basis, invitation_version

    def propose(self, operation: Operation, caller: Researcher | ConsoleUser) -> dict[str, object]:
        """Check the operation under a savepoint and retain only its review."""
        actor = self._researcher_id(caller.subject)
        target = self._target(operation, caller, actor)
        gateway = self._observed_gateway(operation, caller, actor, target)
        # If a launch already holds the lock, review the session it actually creates.
        with (
            self._launches.serialized(target, operation.project)
            if isinstance(operation, RemoveMember)
            and target is not None
            and isinstance(caller, ConsoleUser)
            else nullcontext(),
            self._registry.change() as state,
        ):
            state.connection.execute("SAVEPOINT preview")
            refusal = self._refusal(operation, caller, actor, target, state, None, {}, preview=True)
            state.connection.execute("ROLLBACK TO preview")
            state.connection.execute("RELEASE preview")
            if refusal is not None:
                raise refusal
            assert isinstance(caller, ConsoleUser)
            assert target is not None
            effects, basis, version = self._review(operation, caller, target, state, gateway)
            change = operation.model_dump(mode="json", exclude_none=True)
            slot = "direct"
            if isinstance(operation, ReplaceInvitation):
                slot = replacement_slot(caller, operation.project, operation.invitation, version)
            quote, until = issue_direct(state, caller, basis, self._clock(), slot=slot)
        return {
            "operation": change,
            "effects": effects,
            "proposal_sha256": quote,
            "valid_until": until,
        }

    def platform_stop(self, subject: str, project: str, reason: StopReason, pod: str) -> bool:
        """Stop a session's gateway with the platform as actor, journaled like a person's stop.

        The accepted entry and the outcome entry carry the actor ``platform``, the channel
        ``platform`` and the rule that stopped the gateway as their reason. Only the pod
        with the UID ``pod``, which the rule judged, is stopped; a stop of a gateway that
        was replaced meanwhile is refused. Return whether the gateway was stopped. The
        entries name the session.
        """
        found = self._registry.session(subject, project)
        recorded = {
            "kind": "session.stop",
            "project": project,
            "researcher": self._researcher_id(subject),
        }

        def append(outcome: Outcome, decision: int | None = None, why: str = reason) -> int:
            with self._registry.change() as state:
                entry = self._journal.append(
                    state.connection,
                    recorded_at=self._clock(),
                    actor="platform",
                    channel="platform",
                    operation=recorded,
                    outcome=outcome,
                    reason=why,
                    decision=decision,
                    session=None if found is None else found.id,
                )
            sequence = entry["sequence"]
            assert isinstance(sequence, int)
            return sequence

        accepted = append("accepted")
        try:
            self._launches.stop(subject, project, pod=pod)
        except NoSessionError:
            append("refused", accepted, "the gateway was stopped or replaced")
            return False
        except BaseException:
            append("failed", accepted)
            raise
        append("applied", accepted)
        return True

    def _refusal(
        self,
        operation: Operation,
        caller: Researcher | ConsoleUser,
        actor: str,
        target: str | None,
        state: RegistryState,
        approval: Approval | None,
        details: dict[str, object],
        *,
        proposal_sha256: str | None = None,
        preview: bool = False,
        gateway: ReviewedGateway = ABSENT_GATEWAY,
    ) -> OperationRefusedError | None:
        """Decide an operation and apply a registry change; return why it was refused."""
        try:
            if approval is not None:
                approval.check(state)
            decision = authorize(operation, caller, actor, state)
            if not decision.allowed:
                assert decision.reason is not None
                raise OperationRefusedError(403, decision.reason)
            if decision.administrator:
                self.require_recent_sign_in(caller)
            if target is None:
                raise OperationRefusedError(404, "no such researcher")
            if approval is None and not preview:
                assert isinstance(caller, ConsoleUser)
                _, basis, _ = self._review(operation, caller, target, state, gateway)
                redeemed_slot = None
                if isinstance(operation, ReplaceInvitation) and self.invitations is not None:
                    version = self.invitations.redeemed_version(
                        state, operation.project, operation.invitation, caller.subject
                    )
                    if version is not None:
                        redeemed_slot = replacement_slot(
                            caller, operation.project, operation.invitation, version
                        )
                used = state.connection.execute(
                    "DELETE FROM direct_proposal WHERE requester = ? AND (basis = ? OR slot = ?)"
                    " AND proposal_sha256 = ? AND valid_until > ? RETURNING basis",
                    (
                        caller.subject,
                        basis,
                        redeemed_slot,
                        proposal_sha256,
                        self._clock().isoformat(),
                    ),
                ).fetchone()
                if used is None:
                    raise OperationRefusedError(
                        409, "the proposal is missing or stale; review the operation again"
                    )
                if used[0] != basis:
                    # This review identifies the redeemed code. Only the current basis can mutate.
                    raise OperationRefusedError(409, "the invitation was already redeemed")
            if operation.kind in REGISTRY_KINDS:
                details.update(self._change(operation, target, state))
        except OperationRefusedError as refused:
            return refused
        return None

    def _target(
        self, operation: Operation, caller: Researcher | ConsoleUser, actor: str
    ) -> str | None:
        named = getattr(operation, "researcher", None)
        return caller.subject if named in (None, actor) else self._subject(named)

    def _subject(self, researcher: str) -> str | None:
        try:
            return self._launches.subject_of(researcher)
        except NotAMemberError:
            return None

    def _change(
        self, operation: Operation, subject: str, state: RegistryState
    ) -> dict[str, object]:
        try:
            if isinstance(operation, InviteMember):
                return self._invite(operation, subject, state)
            if isinstance(operation, (RevokeInvitation, ReplaceInvitation)):
                if self.invitations is None:
                    raise OperationRefusedError(403, "invitations are not offered")
                try:
                    if isinstance(operation, ReplaceInvitation):
                        issued = self.invitations.replace(
                            state, operation.project, operation.invitation, subject
                        )
                        return self._issued(issued)
                    self.invitations.revoke(state, operation.project, operation.invitation)
                except InvitationRedeemedError:
                    raise OperationRefusedError(
                        409, "the invitation was already redeemed"
                    ) from None
                except LookupError:
                    raise OperationRefusedError(404, _NO_OPEN_INVITATION) from None
            if isinstance(operation, CreateProject):
                self.require_available_project_id(operation.project, state)
                state.create_project(
                    Project(
                        operation.project, operation.billing_attribution_ref, operation.policy_ref
                    )
                )
            elif isinstance(operation, SetAllocation):
                if not state.has_project(operation.project):
                    raise OperationRefusedError(404, "unknown project")
                self._ledger.set_allocation(
                    state.connection,
                    Allocation(operation.project, operation.category, Decimal(operation.amount)),
                )
            elif isinstance(operation, RemoveMember):
                try:
                    state.remove_member(subject, operation.project)
                except NotAMemberError:
                    # A former member whose revocation failed is revoked again.
                    if not state.is_retiring(subject, operation.project):
                        raise
            elif isinstance(operation, SetRole):
                state.set_role(subject, operation.project, operation.role)
        except NotAMemberError:
            raise OperationRefusedError(404, "not a member of the project") from None
        return {}

    def _invite(
        self, operation: InviteMember, inviter: str, state: RegistryState
    ) -> dict[str, object]:
        if self.invitations is None:
            raise OperationRefusedError(403, "invitations are not offered")
        if not state.has_project(operation.project):
            raise OperationRefusedError(404, "unknown project")
        issued = self.invitations.create(
            state, operation.project, operation.role, operation.email, inviter
        )
        return self._issued(issued)

    @staticmethod
    def _issued(issued: Issued) -> dict[str, object]:
        return {
            "invitation": {
                "id": issued.invitation,
                "code": issued.code,
                "expires_at": issued.expires_at.isoformat(),
            }
        }

    def _revoke(self, subject: str, project: str) -> bool:
        """Revoke a former member's session; the next start retries a failed revocation."""
        try:
            self._launches.delete(subject, project, revoke=True)
        except (httpx.HTTPError, SessionError, InferenceGatewayError, ProviderError) as error:
            _LOGGER.warning(
                "the revocation of a removed member's session failed and is retried at the"
                " next start: %s",
                type(error).__name__,
            )
            return False
        return True

    def _session(
        self,
        operation: _SessionOperation,
        subject: str,
        complete: Callable[..., int],
        gateway: ReviewedGateway,
    ) -> Result:
        details: dict[str, object] = {}
        try:
            if isinstance(operation, LaunchSession):
                session = self._launches.launch(subject, operation.project).session
                details["session"] = session
                details["origin"] = self._launches.origin(session)
            elif isinstance(operation, StopSession):
                self._launches.stop(subject, operation.project, reviewed=gateway)
            else:
                self._launches.delete(subject, operation.project, reviewed=gateway)
        except GatewayReplacedError:
            reason = "the gateway was stopped or replaced; review the operation again"
            complete("refused", reason)
            raise OperationRefusedError(409, reason) from None
        except NoSessionError:
            complete("refused", "no session")
            raise OperationRefusedError(404, "no session") from None
        except NotAMemberError:
            complete("refused", "not a member of the project")
            raise OperationRefusedError(403, "not a member of the project") from None
        except PlatformUpdatingError as error:
            complete("refused", str(error))
            raise OperationRefusedError(503, str(error)) from None
        except BaseException:
            complete("failed")
            raise
        return Result(complete("applied"), "applied", details)
