# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""Idle shutdown of hosted gateways from their own activity reports.

The control service reads each running gateway's ``heartwood.gateway-activity.v1`` from
its activity listener over mutual TLS and asks the gateway to drain before it stops it:

- a gateway whose measured idle time reached the project's idle limit, or whose only
  activity is open reviews older than the project's review limit, is stopped after it
  answers ``drained``; ``busy`` keeps it running;
- a gateway that reached the project's maximum session duration is asked to drain and
  stopped once it answers ``drained`` or the drain grace has passed, whatever it reports;
- a gateway whose pod failed or exited is stopped at once;
- while a deployment holds the platform for an update with the hold's drain on, a
  gateway is stopped after it
  answers ``drained`` to a drain for an update, which only work that a stop would end
  keeps busy, and a gateway whose container never started is stopped at once.

A gateway whose listener does not answer is not stopped for idleness, and neither is one
launched within the idle limit; the maximum duration still applies, also to a pod that
never starts, such as one whose image cannot be pulled. Each stop is a ``session.stop``
journal entry with the platform as actor and the rule as reason.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal, Protocol

import httpx
from pydantic import ValidationError

from heartwood.schemas.gateway_activity import (
    GatewayActivity,
    GatewayDrainRequest,
    GatewayDrainResult,
)
from heartwood_platform.control.gateways import ACTIVITY_PORT, GatewayPods, RunningGateway
from heartwood_platform.control.registry import Session

_LOGGER = logging.getLogger(__name__)

StopReason = Literal["idle", "review-limit", "maximum-duration", "pod-failed", "update"]
# How long the culler waits before it tries a failed stop of a gateway again, so a stop
# that keeps failing adds two journal entries at this rate.
RETRY_AFTER = timedelta(minutes=15)


@dataclass(frozen=True)
class SessionLimits:
    """How long a project's gateways may stay idle, keep only reviews, or run at all."""

    idle_seconds: int
    # Without a review limit, an open review keeps the gateway until the maximum duration.
    review_seconds: int | None
    maximum_seconds: int
    # After the maximum duration, how long a busy gateway has before it stops anyway.
    drain_grace_seconds: int
    # How long before the maximum duration the researcher sees a notice of the end.
    notice_seconds: int


class ActivityUnavailableError(Exception):
    """The gateway's activity listener did not answer with a valid message."""


class ActivityClient:
    """Calls the activity listeners of the session gateways."""

    def __init__(
        self, client: httpx.Client, host: Callable[[str], str], port: int = ACTIVITY_PORT
    ) -> None:
        """Use ``client``, which presents the control service's client certificate.

        ``host`` returns the name under which a session's gateway serves its listener,
        which its serving certificate carries.
        """
        self._client = client
        self._host = host
        self._port = port

    def _url(self, session: str, path: str) -> str:
        return f"https://{self._host(session)}:{self._port}{path}"

    def activity(self, session: str) -> GatewayActivity:
        """Return the activity report of a session's gateway."""
        try:
            response = self._client.get(self._url(session, "/platform/activity"))
            response.raise_for_status()
            return GatewayActivity.model_validate_json(response.content)
        except (httpx.HTTPError, ValidationError) as error:
            raise ActivityUnavailableError(type(error).__name__) from None

    def drain(self, session: str, request: GatewayDrainRequest) -> GatewayDrainResult:
        """Ask a session's gateway to close command admission and return its answer."""
        try:
            response = self._client.post(
                self._url(session, "/platform/drain"),
                content=request.model_dump_json(),
                headers={"Content-Type": "application/json"},
            )
            response.raise_for_status()
            return GatewayDrainResult.model_validate_json(response.content)
        except (httpx.HTTPError, ValidationError) as error:
            raise ActivityUnavailableError(type(error).__name__) from None


class PlatformStops(Protocol):
    """Journals and carries out a stop that the platform decided."""

    def platform_stop(self, subject: str, project: str, reason: StopReason, pod: str) -> bool:
        """Stop a session's gateway pod ``pod`` (its UID) and return whether it stopped."""


def _drain_request(idle_seconds: int, review_seconds: int | None) -> GatewayDrainRequest:
    return GatewayDrainRequest(
        schema_version="heartwood.gateway-drain-request.v1",
        purpose="idle",
        idle_limit_seconds=idle_seconds,
        review_limit_seconds=review_seconds,
    )


def _only_old_reviews(report: GatewayActivity, review_seconds: int | None) -> bool:
    """Return whether open reviews older than the review limit are the only activity."""
    return (
        review_seconds is not None
        and report.open_reviews > 0
        and (report.oldest_review_age_seconds or 0) >= review_seconds
        and not (
            report.commands
            or report.running_turns
            or report.outside_operations.submitting
            or report.outside_operations.unknown
            or report.client_connections
        )
    )


class GatewayCuller:
    """Decides which running gateways stop, and stops them through the journal."""

    def __init__(
        self,
        gateways: GatewayPods,
        activity: ActivityClient,
        sessions: Callable[[], list[Session]],
        limits: Callable[[str], SessionLimits],
        stops: PlatformStops,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        launched: Callable[[str], datetime | None] = lambda _session: None,
        update_drain: Callable[[], bool] = lambda: False,
    ) -> None:
        """Cull the gateways of ``sessions`` under each project's ``limits``.

        ``launched`` returns when a session was last launched, which counts as activity.
        ``update_drain`` returns whether a deployment holds the platform for an update
        with the hold's drain on.
        """
        self._gateways = gateways
        self._activity = activity
        self._sessions = sessions
        self._limits = limits
        self._stops = stops
        self._clock = clock
        self._launched = launched
        self._update_drain = update_drain
        # The pod UID and the time of the last failed stop of each session's gateway.
        self._failed: dict[str, tuple[str, datetime]] = {}

    def sweep(self) -> list[tuple[str, StopReason]]:
        """Check every running gateway once and return the sessions it stopped."""
        # Pods are listed before sessions: a session exists before its pod and outlives
        # it, so a pod listed here without a session has none.
        gateways = self._gateways.gateways()
        sessions = {session.id: session for session in self._sessions()}
        # Read once, so every gateway of a sweep is judged under the same hold.
        held = self._update_drain()
        stopped: list[tuple[str, StopReason]] = []
        now = self._clock()
        # Records of gateways that are gone or were replaced no longer hold anything back.
        current = {running.session: running.uid for running in gateways}
        self._failed = {
            session: (uid, at)
            for session, (uid, at) in self._failed.items()
            if current.get(session) == uid
        }
        for running in gateways:
            failed = self._failed.get(running.session)
            if failed is not None and now - failed[1] < RETRY_AFTER:
                continue
            # A failure with one gateway leaves the others to this sweep and itself to a
            # later one.
            try:
                session = sessions.get(running.session)
                if session is None:
                    # The registry has no such session, for example after its database
                    # was restored. The gateway stops, and its claim, which holds research
                    # data, stays for the operator.
                    _LOGGER.warning(
                        "the gateway of session %s has no session and stops; its claim stays",
                        running.session,
                    )
                    self._gateways.stop(running.session)
                    continue
                reason: StopReason | None
                if running.finished:
                    reason = "pod-failed"
                else:
                    # A gateway that work keeps through an update still ends by its limits.
                    reason = (self._update_reason(running) if held else None) or self._reason(
                        running, self._limits(session.project)
                    )
                if reason is None:
                    continue
                if not self._stops.platform_stop(
                    session.subject, session.project, reason, running.uid
                ):
                    continue
            except Exception as error:
                self._failed[running.session] = (running.uid, now)
                _LOGGER.warning(
                    "a check or stop of the gateway of session %s failed: %s",
                    running.session,
                    type(error).__name__,
                )
                continue
            self._failed.pop(running.session, None)
            stopped.append((session.id, reason))
        return stopped

    def _current(self, running: RunningGateway) -> bool:
        """Return whether the judged pod still runs, so a drain reaches no replacement."""
        return self._gateways.pod_uid(running.session) == running.uid

    def _update_reason(self, running: RunningGateway) -> StopReason | None:
        """Return ``update`` for a gateway in which no work runs that a stop would end."""
        session = running.session
        # Nothing ran in a pod whose gateway container never started. The pod is read
        # again, because the listing of this sweep can be older than the container's start.
        if not running.started and not self._gateways.has_started(running):
            return "update"
        try:
            if not self._current(running):
                return None
            answer = self._activity.drain(
                session,
                GatewayDrainRequest(
                    schema_version="heartwood.gateway-drain-request.v1", purpose="update"
                ),
            )
        except ActivityUnavailableError as error:
            _LOGGER.warning(
                "the gateway of session %s did not answer a drain for an update: %s",
                session,
                error,
            )
            return None
        return "update" if answer.status == "drained" else None

    def _reason(self, running: RunningGateway, limits: SessionLimits) -> StopReason | None:
        session = running.session
        age = self._clock() - running.created_at
        if age >= timedelta(seconds=limits.maximum_seconds):
            if age >= timedelta(seconds=limits.maximum_seconds + limits.drain_grace_seconds):
                return "maximum-duration"
            # Nothing keeps a gateway past the maximum but the drain grace.
            try:
                if not self._current(running):
                    return None
                drained = self._activity.drain(session, _drain_request(1, 0))
            except ActivityUnavailableError as error:
                _LOGGER.warning(
                    "the gateway of session %s past its maximum duration did not answer: %s",
                    session,
                    error,
                )
                return None
            return "maximum-duration" if drained.status == "drained" else None
        launched = self._launched(session)
        if launched is not None and self._clock() - launched < timedelta(
            seconds=limits.idle_seconds
        ):
            # A launch is the researcher's activity, also on a gateway that kept running.
            return None
        try:
            report = self._activity.activity(session)
        except ActivityUnavailableError as error:
            _LOGGER.warning(
                "the activity of the gateway of session %s is unknown: %s", session, error
            )
            return None
        reason: StopReason
        if report.idle_seconds >= limits.idle_seconds:
            reason = "idle"
        elif _only_old_reviews(report, limits.review_seconds):
            reason = "review-limit"
        else:
            return None
        try:
            if not self._current(running):
                return None
            answer = self._activity.drain(
                session, _drain_request(limits.idle_seconds, limits.review_seconds)
            )
        except ActivityUnavailableError as error:
            _LOGGER.warning("the gateway of session %s did not answer a drain: %s", session, error)
            return None
        return reason if answer.status == "drained" else None

    def run(self, interval_seconds: float, stopped: threading.Event) -> None:
        """Sweep every interval until ``stopped`` is set."""
        while not stopped.wait(interval_seconds):
            try:
                self.sweep()
            except Exception as error:
                # The Kubernetes API or the registry failed; the next sweep tries again.
                _LOGGER.warning("a gateway sweep failed: %s", type(error).__name__)
