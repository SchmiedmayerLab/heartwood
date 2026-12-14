# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""What a platform change does, in the words every interface shows before it is sent.

The text depends only on the change and on the registry state it was proposed against,
so a request shows the same effects in its proposal and, later, in its decider's list.
"""

from __future__ import annotations

from collections.abc import Mapping

from heartwood.schemas import JsonValue

SESSION_STOP_EFFECTS = (
    "Stops the session's gateway, which ends a running agent turn.",
    "The session's files, settings and inference reservation stay for the next launch.",
)
SESSION_DELETE_EFFECTS = (
    "Deletes the session with its files, workspace, model keys and settings. "
    "This cannot be undone.",
    "Settles the session's inference reservation with what the session incurred and "
    "releases the rest.",
)


def _article(role: object) -> str:
    return "an owner" if role == "owner" else "a researcher"


def request_effects(
    change: Mapping[str, JsonValue], basis: Mapping[str, JsonValue], unit: str
) -> tuple[str, ...]:
    """Return the effects of a requested change against its ``basis``.

    Invitation effects leave the recipient address out. ``unit`` is the denomination of
    allocations.
    """
    kind, project = change["kind"], change["project"]
    if kind == "project.request":
        return (f"Project {project} is created with the requester as its owner.",)
    if kind == "member.invite":
        return (
            f"An invitation to {project} as {_article(change.get('role'))} is issued, which"
            " a person with the named verified email address can redeem once.",
        )
    if kind == "allocation.request":
        return (
            f"The {change['category']} allocation of {project} changes from"
            f" {basis['allocated']} to {change['amount']} {unit}.",
        )
    if kind == "role.set":
        return (
            f"Researcher {change['researcher']} becomes {_article(change['role'])} of {project}.",
        )
    if kind == "member.remove":
        return (
            f"Researcher {change['researcher']} is removed from {project}, and their"
            " session in it is revoked.",
        )
    raise ValueError(f"no effects for the kind {kind}")


def operation_effects(
    operation: Mapping[str, JsonValue], allocated: str | None, unit: str
) -> tuple[str, ...]:
    """Return the effects of a direct change, as its proposal states them.

    ``allocated`` is the current amount of the budget that an ``allocation.set`` sets.
    """
    kind, project = operation["kind"], operation["project"]
    if kind == "project.create":
        return (
            f"Project {project} is created without members, with the billing attribution"
            f" {operation['billing_attribution_ref']} and the policy {operation['policy_ref']}.",
            f"A project created at run time has no bucket, datasets, client scope"
            f" project-{project} or job policy, and a session in it launches only after its"
            " inference budget has an allocation.",
        )
    if kind == "allocation.set":
        return (
            f"The {operation['category']} allocation of {project} changes from {allocated}"
            f" to {operation['amount']} {unit}.",
        )
    if kind in ("member.invite", "member.remove", "role.set"):
        return request_effects(operation, {}, unit)
    if kind == "invitation.revoke":
        return (
            f"Invitation {operation['invitation']} to {project} is revoked."
            " Its code can no longer be redeemed.",
        )
    if kind == "invitation.replace":
        return (
            f"Invitation {operation['invitation']} to {project} receives a new code."
            " Its previous code stops working. Its recipient, role and expiry stay the same.",
        )
    raise ValueError(f"no effects for the kind {kind}")


_LAUNCH_FIRST = (
    "Creates your session in this project and reserves part of the project's inference "
    "budget for it until the session is deleted.",
    "Starts the session's gateway. The session opens when the gateway is ready.",
)
_LAUNCH = (
    "Starts the session's gateway with the session's files and settings.",
    "The session opens when the gateway is ready.",
)


def session_effects(
    kind: str, project: str, researcher: str | None, *, exists: bool
) -> tuple[str, ...]:
    """Describe a session offer, including the target of an administrative action."""
    if kind == "session.launch":
        effects = _LAUNCH if exists else _LAUNCH_FIRST
    else:
        effects = SESSION_STOP_EFFECTS if kind == "session.stop" else SESSION_DELETE_EFFECTS
    return (
        effects
        if researcher is None
        else (f"Session of researcher {researcher} in {project}.", *effects)
    )
