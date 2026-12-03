# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""Authenticate approval reports against the recorded dispatch boundary."""

from collections.abc import Sequence

from heartwood.session import EventKind, SessionEvent


def refused_commands(
    events: Sequence[SessionEvent], group_id: str, *, include_withdrawals: bool = True
) -> frozenset[str]:
    """Find refusals bound to a specific command in this action set."""
    return frozenset(
        command_id
        for event in events
        if event.kind == EventKind.ERROR_RECORDED
        and event.payload.get("group_id") == group_id
        and isinstance((command_id := event.payload.get("command_id")), str)
        and (
            event.payload.get("approval_preflight_refused") is True
            or (include_withdrawals and event.payload.get("automatic_review") == "not-applied")
        )
    )


def approval_authorizes_action(
    events: Sequence[SessionEvent],
    group_id: str,
    tool_call_id: str,
    *,
    single_action: bool = False,
    expected_command_id: str | None = None,
) -> bool:
    """Require the most recent decision and its matching dispatch in current journals."""
    refused = refused_commands(events, group_id)
    for event in reversed(events):
        if event.kind != EventKind.APPROVAL_RECORDED or event.payload.get("group_id") != group_id:
            continue
        payload = event.payload
        command_id = payload.get("command_id")
        tool_call_ids = payload.get("tool_call_ids")
        if (
            payload.get("decision") != "approved"
            or not isinstance(tool_call_ids, list)
            or tool_call_id not in tool_call_ids
            or (single_action and tool_call_ids != [tool_call_id])
            or (expected_command_id is not None and command_id != expected_command_id)
            or (isinstance(command_id, str) and command_id in refused)
        ):
            return False
        if "dispatch_journaled" not in payload:
            return True
        return (
            payload.get("dispatch_journaled") is True
            and isinstance(command_id, str)
            and any(
                dispatch.kind == EventKind.ACTION_DISPATCH_STARTED
                and dispatch.sequence > event.sequence
                and dispatch.payload.get("command_id") == command_id
                and dispatch.payload.get("group_id") == group_id
                and dispatch.payload.get("tool_call_ids") == tool_call_ids
                for dispatch in events
            )
        )
    return False
