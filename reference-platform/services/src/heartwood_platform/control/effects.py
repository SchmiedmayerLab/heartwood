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


def _article(role: object) -> str:
    return "an owner" if role == "owner" else "a researcher"


def request_effects(
    change: Mapping[str, JsonValue], basis: Mapping[str, JsonValue], unit: str
) -> tuple[str, ...]:
    """Return the effects of a requested change against its ``basis``.

    An invitation names whether it is bound to an email address, never the address, by
    ``email`` or, once redacted, by ``email_bound``. ``unit`` is the denomination of
    allocations.
    """
    kind, project = change["kind"], change["project"]
    if kind == "project.request":
        return (f"Project {project} is created with the requester as its owner.",)
    if kind == "member.invite":
        bound = change.get("email") is not None or change.get("email_bound") is True
        return (
            f"An invitation to {project} as {_article(change.get('role'))} is issued, which"
            + (
                " the verified email address it is bound to redeems once."
                if bound
                else " anybody who presents its code redeems once."
            ),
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
    raise ValueError(f"no effects for the kind {kind}")
