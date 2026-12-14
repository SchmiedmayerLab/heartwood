# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""Views the agent presents in its session through the fixed ``present_view`` tool.

A call carries one A2UI ``createSurface`` message. The session validates it with the
view profile for origin ``agent`` and the view limits before any decision applies, so a
refused call never runs: its action set is rejected with the refusal as the agent's
result, and no view is recorded. A view that the profile refuses is a format error, which
the agent may repair in a continued run at most ``MAX_VIEW_REPAIRS`` times a turn. A call
that ran is recorded as one ``view.presented`` event. The session's current views follow
from these events alone: a later view of the same origin and surface identifier replaces
the earlier one, and a view of another origin never does.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, replace
from typing import Final

from heartwood.core_adapter._facade import PendingActionGroup, ProposedToolCall
from heartwood.schemas import JsonValue
from heartwood.schemas.views import ViewOrigin, ViewRecord, ViewRefusedError, validate_view
from heartwood.session import EventKind, SessionEvent

PRESENT_VIEW_TOOL: Final = "present_view"
"""The fixed client tool through which the agent presents a view."""

PRESENT_VIEW_RULE: Final = "present.view"
"""The review rule that allows a valid ``present_view`` call alone in its action set."""

MAX_CURRENT_VIEWS: Final = 8
"""Current views one origin may hold in a session."""

MAX_VIEWS_PER_TURN: Final = 4
"""Views the agent may present between two researcher messages."""

MAX_VIEW_REPAIRS: Final = 2
"""Runs the gateway continues between two researcher messages to repair a refused view."""

AGENT_ORIGIN: Final = ViewOrigin(kind="agent")

# Fields OpenHands adds to every client tool call and keeps in its arguments.
_SDK_FIELDS: Final = frozenset({"summary", "security_risk"})


@dataclass(frozen=True, slots=True)
class PresentedView:
    """One recorded view, named by the event that recorded it."""

    event_id: str
    sequence: int
    tool_call_id: str
    view_sha256: str
    record: ViewRecord

    @property
    def key(self) -> tuple[str, str | None, str]:
        """Identify the view within its session: its origin and surface identifier."""
        return _key(self.record)


@dataclass(frozen=True, slots=True)
class ViewRefusal:
    """Why a ``present_view`` call is refused; the agent receives ``text`` as its result."""

    tool_call_id: str
    code: str
    path: str | None
    message: str
    format_error: bool = False
    """Whether the agent can correct the call: the profile refused the view, or the view
    needs the surfaceId of a current view, before the turn's view limit was reached."""
    repair: int | None = None
    """The repair this refusal starts, counted from one within the turn."""

    @property
    def text(self) -> str:
        """Return the readable result with the A2UI error code and failing location.

        Every action of the refused set receives it, so it says that none of them ran, and
        whether the agent may send the view again.
        """
        location = "" if self.path is None else f" at {self.path}"
        return (
            f"Heartwood refused the present_view call: {self.code}{location}: {self.message}. "
            "No action in this set ran."
            + ("" if self.repair is None else " Correct the view and call present_view again.")
        )

    @classmethod
    def from_payload(cls, payload: JsonValue) -> ViewRefusal | None:
        """Read a refusal recorded with a decision, or None when the decision has none."""
        if not isinstance(payload, dict):
            return None
        path = payload.get("path")
        repair = payload.get("repair")
        return cls(
            tool_call_id=str(payload.get("tool_call_id", "")),
            code=str(payload.get("code", "")),
            path=path if isinstance(path, str) else None,
            message=str(payload.get("message", "")),
            format_error=payload.get("format_error") is True,
            repair=repair if isinstance(repair, int) and not isinstance(repair, bool) else None,
        )

    def payload(self) -> dict[str, JsonValue]:
        """Return the refusal as recorded with the decision that rejects its action set."""
        return {
            "tool_call_id": self.tool_call_id,
            "code": self.code,
            "path": self.path,
            "message": self.message,
            "format_error": self.format_error,
            "repair": self.repair,
        }


def _key(record: ViewRecord) -> tuple[str, str | None, str]:
    origin = record.origin
    return origin.kind, origin.service_id, record.message.create_surface.surface_id


def view_digest(record: ViewRecord) -> str:
    """Return the SHA-256 digest of a view record's canonical JSON."""
    return hashlib.sha256(_canonical(record)).hexdigest()


def agent_view(arguments: dict[str, JsonValue]) -> ViewRecord:
    """Validate the arguments of a ``present_view`` call as a view of origin ``agent``.

    Raise ``ViewRefusedError`` with the A2UI error code when the call names an argument
    the tool does not define or its view is outside the profile.
    """
    unknown = set(arguments) - _SDK_FIELDS - {"view"}
    if unknown or "view" not in arguments:
        raise ViewRefusedError(
            "VALIDATION_FAILED", "The call must pass exactly one view argument", None
        )
    try:
        # The size limits apply to compact UTF-8, as for a view sent as text.
        document = json.dumps(
            arguments["view"], ensure_ascii=False, separators=(",", ":"), allow_nan=False
        )
    except ValueError:
        raise ViewRefusedError("VALIDATION_FAILED", "The view is not valid JSON", None) from None
    return validate_view(document, AGENT_ORIGIN)


def presented_view_payload(tool_call_id: str, record: ViewRecord) -> dict[str, JsonValue]:
    """Return the payload of the ``view.presented`` event for a call that ran."""
    content: JsonValue = json.loads(_canonical(record))
    return {"tool_call_id": tool_call_id, "view_sha256": view_digest(record), "record": content}


def presented_views(events: Sequence[SessionEvent]) -> tuple[PresentedView, ...]:
    """Return every recorded view that the current profile accepts, in journal order.

    A record that no longer passes the profile, for example after a rule was tightened,
    is left out instead of failing the session.
    """
    views: list[PresentedView] = []
    for event in events:
        if event.kind != EventKind.VIEW_PRESENTED:
            continue
        try:
            record = ViewRecord.model_validate(event.payload["record"])
        except (KeyError, ValueError):
            continue
        views.append(
            PresentedView(
                event_id=event.event_id,
                sequence=event.sequence,
                tool_call_id=str(event.payload.get("tool_call_id", "")),
                view_sha256=str(event.payload.get("view_sha256", "")),
                record=record,
            )
        )
    return tuple(views)


def current_views(events: Sequence[SessionEvent]) -> tuple[PresentedView, ...]:
    """Return the session's current views, the most recently presented last."""
    current: dict[tuple[str, str | None, str], PresentedView] = {}
    for view in presented_views(events):
        current.pop(view.key, None)
        current[view.key] = view
    return tuple(current.values())


def view_refusal(group: PendingActionGroup, events: Sequence[SessionEvent]) -> ViewRefusal | None:
    """Return why the set's first refused ``present_view`` call is refused, if any.

    Each call is checked against the profile and against the limits as they would stand
    after the set's earlier calls ran.
    """
    calls = [action for action in group.actions if action.tool_name == PRESENT_VIEW_TOOL]
    if not calls:
        return None
    current = {view.key for view in current_views(events) if view.record.origin == AGENT_ORIGIN}
    presented = _presented_this_turn(events)
    for action in calls:
        refusal = _refusal(action, current, presented)
        if refusal is not None:
            return refusal
        presented += 1
    return None


def _refusal(
    action: ProposedToolCall, current: set[tuple[str, str | None, str]], presented: int
) -> ViewRefusal | None:
    def refused(code: str, message: str, path: str | None = None) -> ViewRefusal:
        return ViewRefusal(action.tool_call_id, code, path, message)

    try:
        record = agent_view(action.arguments)
    except ViewRefusedError as error:
        # At the turn's view limit, a corrected view would be refused as well.
        return ViewRefusal(
            action.tool_call_id,
            error.code,
            error.path,
            str(error),
            format_error=presented < MAX_VIEWS_PER_TURN,
        )
    except Exception:  # Any other failure refuses the view; it never lets it pass.
        return refused("VALIDATION_FAILED", "The view could not be validated")
    if presented >= MAX_VIEWS_PER_TURN:
        return refused(
            "VALIDATION_FAILED",
            f"The agent may present at most {MAX_VIEWS_PER_TURN} views between two "
            "researcher messages",
        )
    key = _key(record)
    if key not in current and len(current) >= MAX_CURRENT_VIEWS:
        # The agent can satisfy this limit by replacing a view, so it may repair the call.
        return ViewRefusal(
            action.tool_call_id,
            "VALIDATION_FAILED",
            "/createSurface/surfaceId",
            f"The session already shows {MAX_CURRENT_VIEWS} agent views; reuse the surfaceId "
            "of a view to replace it",
            format_error=True,
        )
    current.add(key)
    return None


def view_repair(refusal: ViewRefusal, events: Sequence[SessionEvent]) -> ViewRefusal:
    """Return the refusal with the repair it starts, if the agent may still repair the view.

    Only a format error is repaired, and at most ``MAX_VIEW_REPAIRS`` times between two
    researcher messages; the turn's view limit and an unexpected validation failure end
    the turn.
    """
    if not refusal.format_error:
        return refusal
    started = sum(
        1
        for event in _this_turn(events)
        if event.kind == EventKind.APPROVAL_RECORDED
        and (recorded := ViewRefusal.from_payload(event.payload.get("refusal"))) is not None
        and recorded.repair is not None
    )
    return refusal if started >= MAX_VIEW_REPAIRS else replace(refusal, repair=started + 1)


def _this_turn(events: Sequence[SessionEvent]) -> Iterator[SessionEvent]:
    """Yield the events after the last researcher message, the latest first."""
    for event in reversed(events):
        if event.kind == EventKind.USER_MESSAGE_RECORDED:
            return
        yield event


def _presented_this_turn(events: Sequence[SessionEvent]) -> int:
    return sum(1 for event in _this_turn(events) if event.kind == EventKind.VIEW_PRESENTED)


def _canonical(record: ViewRecord) -> bytes:
    return json.dumps(
        record.model_dump(mode="json", by_alias=True, exclude_none=True),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        allow_nan=False,
    ).encode()


__all__ = [
    "MAX_CURRENT_VIEWS",
    "MAX_VIEWS_PER_TURN",
    "MAX_VIEW_REPAIRS",
    "PRESENT_VIEW_RULE",
    "PRESENT_VIEW_TOOL",
    "PresentedView",
    "ViewRefusal",
    "agent_view",
    "current_views",
    "presented_view_payload",
    "presented_views",
    "view_digest",
    "view_refusal",
    "view_repair",
]
