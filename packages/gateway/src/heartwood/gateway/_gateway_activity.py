# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""Reduce a gateway's sessions to the content-free signals of its idle shutdown."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime

from heartwood.core_adapter.external_actions import external_action_records
from heartwood.gateway._session_projection import SessionLifecycle, project_session_activity
from heartwood.schemas.gateway_activity import (
    DrainReason,
    GatewayActivity,
    OutsideOperationCounts,
)
from heartwood.session import SessionEvent


@dataclass(frozen=True, slots=True)
class SessionSignals:
    """What one session's journal contributes to the gateway's activity."""

    running: bool
    review_opened_at: tuple[float, ...]
    submitting: int
    unknown: int
    last_event_at: float | None


def session_signals(events: tuple[SessionEvent, ...], *, served: bool) -> SessionSignals:
    """Read a session's run, open reviews and unsettled outside operations.

    Only a session this gateway serves can run a turn; a journal that a stopped process
    left running has no turn behind it. Open reviews and outside operations are read from
    every journal, because they stay open across restarts.
    """
    lifecycle, review_sequences = project_session_activity(events)
    times = {event.sequence: event.occurred_at for event in events} if review_sequences else {}
    phases = [record.phase for record in external_action_records(events).values()]
    return SessionSignals(
        running=served and lifecycle == SessionLifecycle.RUNNING,
        review_opened_at=tuple(_seconds(times[sequence]) for sequence in review_sequences),
        submitting=phases.count("submitting"),
        unknown=phases.count("unknown"),
        last_event_at=_seconds(events[-1].occurred_at) if events else None,
    )


@dataclass(frozen=True, slots=True)
class ActivityState:
    """One observation of everything that keeps a gateway from stopping."""

    observed_at: float
    drained: bool
    commands: int
    last_command_at: float | None
    sessions: Sequence[SessionSignals]
    model_transfers: int
    client_connections: int
    last_activity_at: float
    """The latest of the start, a finished command, a closed stream, a finished model
    download or bundle transfer and a journaled event."""

    @property
    def running_turns(self) -> int:
        return sum(session.running for session in self.sessions)

    @property
    def review_ages(self) -> tuple[float, ...]:
        return tuple(
            max(0.0, self.observed_at - opened_at)
            for session in self.sessions
            for opened_at in session.review_opened_at
        )

    @property
    def outside_operations(self) -> OutsideOperationCounts:
        return OutsideOperationCounts(
            submitting=sum(session.submitting for session in self.sessions),
            unknown=sum(session.unknown for session in self.sessions),
        )

    def report(self) -> GatewayActivity:
        """Return the activity report; any activity keeps the idle time at zero."""
        operations = self.outside_operations
        ages = self.review_ages
        active = (
            self.commands
            or self.running_turns
            or ages
            or operations.submitting
            or operations.unknown
            or self.model_transfers
            or self.client_connections
        )
        return GatewayActivity(
            observed_at=_time(self.observed_at),
            admission="drained" if self.drained else "open",
            last_command_at=None if self.last_command_at is None else _time(self.last_command_at),
            commands=self.commands,
            running_turns=self.running_turns,
            open_reviews=sum(bool(session.review_opened_at) for session in self.sessions),
            oldest_review_age_seconds=int(max(ages)) if ages else None,
            outside_operations=operations,
            model_transfers=self.model_transfers,
            client_connections=self.client_connections,
            idle_seconds=0 if active else self._idle_seconds(),
        )

    def busy_reasons(
        self, *, idle_limit_seconds: int, review_limit_seconds: int | None
    ) -> tuple[DrainReason, ...]:
        """Return what keeps the gateway from draining under the project's limits.

        Reviews older than the review limit do not count. Without other activity the
        gateway still answers busy until its own idle time reaches the idle limit, so a
        command accepted after the platform read the report keeps the gateway running.
        """
        reasons: list[DrainReason] = []
        if self.commands:
            reasons.append("command")
        if self.running_turns:
            reasons.append("agent-turn")
        if any(
            review_limit_seconds is None or age < review_limit_seconds for age in self.review_ages
        ):
            reasons.append("review")
        operations = self.outside_operations
        if operations.submitting or operations.unknown:
            reasons.append("outside-operation")
        if self.model_transfers:
            reasons.append("model-transfer")
        if self.client_connections:
            reasons.append("client-connection")
        if not reasons and self._idle_seconds() < idle_limit_seconds:
            reasons.append("recent-activity")
        return tuple(reasons)

    def update_reasons(self) -> tuple[DrainReason, ...]:
        """Return the work that a stop for a platform update would end.

        Open reviews and outside operations with an unknown outcome stay in the session
        journals for the next launch, and an open event stream or recent activity is no
        work in progress, so none of them keeps the gateway busy.
        """
        reasons: list[DrainReason] = []
        if self.commands:
            reasons.append("command")
        if self.running_turns:
            reasons.append("agent-turn")
        if self.outside_operations.submitting:
            reasons.append("outside-operation")
        if self.model_transfers:
            reasons.append("model-transfer")
        return tuple(reasons)

    def _idle_seconds(self) -> int:
        return int(max(0.0, self.observed_at - self.last_activity_at))


def _seconds(timestamp: str) -> float:
    return datetime.fromisoformat(timestamp).timestamp()


def _time(seconds: float) -> datetime:
    return datetime.fromtimestamp(seconds, UTC)
