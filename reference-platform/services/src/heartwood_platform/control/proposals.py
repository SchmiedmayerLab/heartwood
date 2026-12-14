# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""Short-lived reviews of platform changes."""

from __future__ import annotations

import hashlib
import secrets
from datetime import datetime, timedelta
from typing import Annotated

from pydantic import StringConstraints

from heartwood.schemas.hash_chain import canonical_json
from heartwood_platform.common.tokens import ConsoleUser
from heartwood_platform.control.gateways import ReviewedGateway
from heartwood_platform.control.registry import RegistryState

ProposalDigest = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
# How long a proposal can be submitted; a gateway's review lasts five minutes and asks
# again when it is replaced.
PROPOSAL_SECONDS = 15 * 60
# Proposals kept for one requester; the oldest are removed first.
PROPOSALS_PER_REQUESTER = 20


def digest(value: object) -> str:
    """Hash the canonical JSON representation used in proposals and the journal."""
    return hashlib.sha256(canonical_json(value).encode()).hexdigest()


def direct_basis(
    state: RegistryState,
    caller: ConsoleUser,
    operation: dict[str, object],
    effects: tuple[str, ...],
    session_id: str | None,
    *,
    invitation_version: str | None = None,
    gateway: ReviewedGateway | None = None,
) -> str:
    """Bind a typed operation and the effects shown to the caller to their source state."""
    return digest(
        {
            "subject": caller.subject,
            "channel": caller.interface,
            "operation": operation,
            "effects": effects,
            "revision": state.revision(),
            "session": session_id,
            **(
                {"gateway_uid": gateway.uid, "terminating": gateway.terminating}
                if gateway is not None
                else {}
            ),
            "invitation_version": invitation_version,
        }
    )


def replacement_slot(
    caller: ConsoleUser, project: str, invitation: str, version: str | None
) -> str:
    """Identify the reviewed replacement even if redemption changes the registry revision."""
    return "direct:" + digest([caller.interface, project, invitation, version])


def issue_direct(
    state: RegistryState,
    caller: ConsoleUser,
    basis: str,
    now: datetime,
    *,
    session_operation: dict[str, object] | None = None,
    slot: str = "direct",
) -> tuple[str, str]:
    """Keep the same review across projection polls until it expires or is consumed.

    Each session control has one slot. Explicit administrative proposals share a
    bounded set so reviews in different tabs do not overwrite each other.
    """
    if session_operation is not None:
        slot = digest([caller.interface, session_operation])
    db = state.connection
    row = db.execute(
        "SELECT proposal_sha256, valid_until FROM direct_proposal"
        " WHERE basis = ? AND slot = ? AND valid_until > ?",
        (basis, slot, now.isoformat()),
    ).fetchone()
    if row is not None:
        return str(row[0]), str(row[1])
    db.execute("DELETE FROM direct_proposal WHERE valid_until <= ?", (now.isoformat(),))
    until = (now + timedelta(seconds=PROPOSAL_SECONDS)).isoformat()
    quote = digest({"basis": basis, "valid_until": until, "nonce": secrets.token_hex(16)})
    db.execute(
        "INSERT INTO direct_proposal VALUES (?, ?, ?, ?, ?)",
        (caller.subject, slot, basis, quote, until),
    )
    scope = "direct*" if session_operation is None else slot
    db.execute(
        "DELETE FROM direct_proposal WHERE requester = ? AND slot GLOB ? AND rowid NOT IN"
        " (SELECT rowid FROM direct_proposal WHERE requester = ? AND slot GLOB ?"
        " ORDER BY valid_until DESC, rowid DESC LIMIT ?)",
        (
            caller.subject,
            scope,
            caller.subject,
            scope,
            PROPOSALS_PER_REQUESTER if session_operation is None else 1,
        ),
    )
    return quote, until
