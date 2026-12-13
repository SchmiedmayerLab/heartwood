# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""How long hosted gateways run under their project's session limits.

The tests need the installation of test_hosted_gateways.py, whose overlay gives each
project the limits of its tests: other stops an idle gateway and one with only old
reviews after 120 seconds, brief reaches its maximum duration after 420 seconds,
and small's session key ends after two requests to the synthetic model, so its test
needs a cluster where no earlier session of small spent the budget. The control service
checks every gateway each 10 seconds.

In project other, the first researcher's browser keeps a server-sent event stream and a
WebSocket open through the route, while the second researcher's agent runs one long
command without browser traffic. HEARTWOOD_CONNECTION_SECONDS and
HEARTWOOD_TURN_SECONDS set how long; by default 360 and 840 seconds, several idle
limits. Both start together, so the two checks overlap, and the turn outlasts the idle
stop of the first researcher's gateway after its streams close.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import subprocess
import tempfile
import time
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, BinaryIO

import pytest
from hub import Browser, Server, error_codes, events_of, pending_group
from identity import CONTROL, SESSIONS, private_file, probe, request
from kube import Cluster
from test_hosted_gateways import _activity_from_control, _gateways_enabled, _json, _poll
from test_platform_operations import _console_token

_ROUTE = "platform-route"
_MODEL = "synthetic-coder"
_DOMAIN = "sessions.heartwood.test"
# The default stream time is longer than the 300 seconds after which Envoy ends a silent
# stream unless the route disables its idle timeout.
_CONNECTION_SECONDS = int(os.environ.get("HEARTWOOD_CONNECTION_SECONDS", "360"))
_TURN_SECONDS = int(os.environ.get("HEARTWOOD_TURN_SECONDS", "840"))
# The limits of values-kind-gateways.yaml.
_IDLE_SECONDS = 120
_REVIEW_SECONDS = 120
_BRIEF_MAXIMUM_SECONDS = 420
_BRIEF_NOTICE_SECONDS = 300
_DRAIN_GRACE_SECONDS = 60
_SWEEP_SECONDS = 10


def _command_script(seconds: int) -> str:
    """A prompt whose synthetic agent runs one command for ``seconds`` and then answers."""
    call = ["terminal", {"command": f"sleep {seconds}", "timeout": seconds + 120}]
    return f"Wait for the measurement. synthetic:script {json.dumps([call])}"


@dataclass
class Gateway(Server):
    """A researcher's hosted gateway of a project, which the control service runs."""

    origin: str = ""
    # A console token for reading the journal, used until the control service refuses it.
    journal_token: str = field(default="", repr=False)

    @property
    def base(self) -> str:
        return self.origin

    @property
    def name(self) -> str:
        return f"hw-gw-{self.session}"

    def operation(self, kind: str) -> tuple[int, Any]:
        cluster, pod = self.browser.cluster, self.browser.pod
        return request(
            cluster,
            pod,
            "POST",
            f"{CONTROL}/v1/operations",
            _console_token(cluster, pod, self.browser.username),
            {"kind": kind, "project": self.project},
            max_time=300,
        )

    def start(self) -> None:
        """Launch the gateway, wait until it serves, and sign in."""
        status, answer = self.operation("session.launch")
        assert status == 200, answer
        self.session = answer["session"]
        self.origin = answer["origin"]
        assert self.origin == f"https://{self.session}.{_DOMAIN}"
        _poll(
            "the gateway pod becoming ready",
            lambda: (
                self.browser.cluster.kubectl(
                    "wait",
                    f"--namespace={SESSIONS}",
                    "--for=condition=Ready",
                    f"pod/{self.name}",
                    "--timeout=10s",
                ).returncode
                == 0
            ),
            timeout=600,
        )

        def served() -> bool:
            try:
                status, _, _ = self.browser.get(f"{self.origin}/")
            except AssertionError:
                return False
            return status in {302, 303, 307}

        # The data plane applies a new route after a few seconds.
        _poll("the route serving the session host", served)
        self.capability = self.browser.launch(self.origin)

    def remove(self) -> None:
        status, answer = self.operation("session.delete")
        assert status == 200, answer

    def pod_object(self) -> dict[str, Any] | None:
        """The gateway pod, or None when it does not exist.

        Another failure of kubectl is tried once more before it fails the test.
        """
        for attempt in range(2):
            result = self.browser.cluster.kubectl(
                "get", f"--namespace={SESSIONS}", "pod", self.name, "--output=json"
            )
            if result.returncode == 0:
                found: dict[str, Any] = json.loads(result.stdout)
                return found
            if "NotFound" in result.stderr:
                return None
            assert attempt == 0, result.stderr
            time.sleep(3)
        raise AssertionError("unreachable")

    def uid(self) -> str | None:
        found = self.pod_object()
        return None if found is None else str(found["metadata"]["uid"])

    def activity(self) -> dict[str, Any]:
        """The gateway's activity report, read as the control service reads it."""
        return _activity_from_control(self.browser.cluster, self.name)

    def platform_stops(self) -> list[dict[str, Any]]:
        """The journal entries of the platform's stops of this session."""
        cluster, pod = self.browser.cluster, self.browser.pod
        status: int = 401
        journal: Any = None
        for _ in range(2):
            if not self.journal_token:
                self.journal_token = _console_token(cluster, pod)
            status, journal = request(
                cluster, pod, "GET", f"{CONTROL}/v1/journal", self.journal_token
            )
            if status != 401:
                break
            # The console token expired; sign in once more.
            self.journal_token = ""
        assert status == 200, journal
        return [
            entry
            for entry in journal["entries"]
            if entry["actor"] == "platform" and entry["session"] == self.session
        ]

    def stopped_by_platform(self, reason: str, timeout: float) -> datetime:
        """Wait until the platform stopped the gateway for ``reason``; return when it did.

        The time is that of the journal entry of the applied stop.
        """

        def applied() -> list[dict[str, Any]] | None:
            stops = self.platform_stops()
            return stops if stops and stops[-1]["outcome"] == "applied" else None

        stops = _poll(f"the {reason} stop", applied, timeout=timeout)
        assert [(entry["outcome"], entry["reason"]) for entry in stops[-2:]] == [
            ("accepted", reason),
            ("applied", reason),
        ]
        _poll("the removal of the stopped pod", lambda: self.pod_object() is None, timeout=120)
        return datetime.fromisoformat(stops[-1]["recorded_at"])


@pytest.fixture(scope="module")
def probe_pod(cluster: Cluster, probe_image: str) -> Iterator[str]:
    if not _gateways_enabled(cluster):
        pytest.skip("the chart was installed without control.gateways")
    with probe(cluster, "hw-lifetimes-probe", probe_image) as pod:
        yield pod


@contextmanager
def _gateway(
    cluster: Cluster, pod: str, username: str, project: str, *, delete: bool = True
) -> Iterator[Gateway]:
    gateway = Gateway(Browser(cluster, pod, username), username, project)
    gateway.start()
    try:
        yield gateway
    finally:
        if delete:
            gateway.remove()


class _Stream:
    """An event stream that a probe pod's curl holds open through the route."""

    def __init__(self, gateway: Gateway, headers: str, arguments: list[str], url: str) -> None:
        self.cluster = gateway.browser.cluster
        self.pod = gateway.browser.pod
        self.pid = f"/scratch/{secrets.token_hex(8)}.pid"
        self.output: BinaryIO = tempfile.TemporaryFile()  # noqa: SIM115
        # The shell records curl's process, so that closing the stream ends curl in the
        # probe pod and not only the local kubectl.
        self.process = subprocess.Popen(
            [
                "kubectl",
                "--context",
                self.cluster.context,
                "exec",
                f"--namespace={SESSIONS}",
                self.pod,
                "--",
                "sh",
                "-c",
                f'echo $$ > {self.pid} && exec curl "$@"',
                "sh",
                "--silent",
                "--show-error",
                "--no-buffer",
                "--cacert",
                "/etc/platform-ca/ca.crt",
                "--header",
                f"@{headers}",
                "--max-time",
                str(_CONNECTION_SECONDS + 1200),
                *arguments,
                url,
            ],
            stdout=self.output,
            stderr=subprocess.STDOUT,
        )

    def received(self) -> bytes:
        self.output.seek(0)
        return self.output.read()

    def close(self) -> None:
        """End curl in the probe pod; a curl that already ended is left as it is."""
        if self.output.closed:
            return
        try:
            self.cluster.kubectl(
                "exec",
                f"--namespace={SESSIONS}",
                self.pod,
                "--",
                "sh",
                "-c",
                f"kill $(cat {self.pid}) 2>/dev/null || true",
            )
            self.process.wait(timeout=30)
        finally:
            self.output.close()


@dataclass
class Streams:
    gateway: Gateway
    sse: _Stream
    websocket: _Stream


@dataclass
class Turn:
    gateway: Gateway
    started: float
    uid: str


@dataclass
class LongChecks:
    streams: Streams
    turn: Turn


@pytest.fixture(scope="module")
def long_checks(cluster: Cluster, probe_pod: str) -> Iterator[LongChecks]:
    """Open the event streams and start the long agent turn, together."""
    with ExitStack() as stack:
        # A sign-in is no activity, so each gateway goes straight to its work after its
        # launch: the first opens its streams, the second starts its turn. The turn's time
        # counts only the checks.
        gateway = stack.enter_context(_gateway(cluster, probe_pod, "researcher-one", "other"))
        gateway.create_conversation()
        headers = stack.enter_context(
            private_file(
                cluster,
                probe_pod,
                f"X-Heartwood-Capability: {gateway.capability}\nOrigin: {gateway.origin}",
            )
        )
        events = f"{gateway.origin}/sessions/{gateway.conversation}/events"
        sse = _Stream(
            gateway, headers, ["--header", "Accept: text/event-stream"], events + "/stream"
        )
        stack.callback(sse.close)
        websocket = _Stream(
            gateway, headers, ["--http1.1"], events.replace("https://", "wss://", 1)
        )
        stack.callback(websocket.close)

        turn_gateway = stack.enter_context(_gateway(cluster, probe_pod, "researcher-two", "other"))
        turn_gateway.connect(_ROUTE, _MODEL)
        before = len(turn_gateway.events())
        turn_gateway.command("chat", {"prompt": _command_script(_TURN_SECONDS)})
        group = turn_gateway.wait(lambda events: pending_group(events[before:]))
        # The command can start before the approval answers.
        started = time.monotonic()
        turn_gateway.command("approve", {"target_type": "action-set", "target_id": group})
        uid = turn_gateway.uid()
        assert uid is not None
        yield LongChecks(Streams(gateway, sse, websocket), Turn(turn_gateway, started, uid))


def _snapshots(stream: _Stream) -> int:
    """Count the session snapshots that a stream delivered."""
    return stream.received().count(b'"projection"')


def test_event_streams_stay_open_through_the_route(long_checks: LongChecks) -> None:
    streams = long_checks.streams
    _poll(
        "the first snapshot of both streams",
        lambda: _snapshots(streams.sse) and _snapshots(streams.websocket),
        timeout=60,
    )
    uid = streams.gateway.uid()
    time.sleep(_CONNECTION_SECONDS)
    for stream in (streams.sse, streams.websocket):
        assert stream.process.poll() is None, stream.received()[-500:]
    # Both streams are still open at the gateway, which counts them as activity.
    assert streams.gateway.activity()["client_connections"] == 2
    assert streams.gateway.uid() == uid
    # A new event reaches the researcher through both streams after the long silence.
    before = (_snapshots(streams.sse), _snapshots(streams.websocket))
    streams.gateway.command("audit.export", {})
    _poll(
        "the new event on both streams",
        lambda: _snapshots(streams.sse) > before[0] and _snapshots(streams.websocket) > before[1],
        timeout=60,
    )


def test_an_idle_gateway_is_stopped_within_its_limit_and_keeps_its_volume(
    long_checks: LongChecks,
) -> None:
    streams = long_checks.streams
    gateway = streams.gateway
    # Before the streams close for the lower bound, after for the upper one.
    closing = datetime.now(UTC)
    streams.sse.close()
    streams.websocket.close()
    closed = datetime.now(UTC)
    stopped = gateway.stopped_by_platform("idle", timeout=600)
    # The idle limit, then a sweep, the drain and the stop.
    assert stopped - closing >= timedelta(seconds=_IDLE_SECONDS)
    assert stopped - closed <= timedelta(seconds=_IDLE_SECONDS + 2 * _SWEEP_SECONDS + 90)
    cluster = gateway.browser.cluster
    claims = _json(
        cluster,
        f"--namespace={SESSIONS}",
        "persistentvolumeclaim",
        f"--selector=heartwood.platform/session={gateway.session}",
    )["items"]
    assert [claim["metadata"]["name"] for claim in claims] == [f"hw-home-{gateway.session}"]
    for kind in ("service", "httproutes.gateway.networking.k8s.io"):
        found = cluster.kubectl("get", f"--namespace={SESSIONS}", kind, gateway.name)
        assert found.returncode != 0, kind
    assert cluster.kubectl("get", "namespace", f"hw-s-{gateway.session}").returncode == 0


def test_a_long_agent_turn_without_browser_traffic_is_not_stopped(
    long_checks: LongChecks,
) -> None:
    turn = long_checks.turn
    gateway = turn.gateway
    assert time.monotonic() - turn.started < _TURN_SECONDS - 30, "the turn ended before its checks"
    # Read only the platform's view until the command has run, so the browser sends
    # nothing during the turn.
    while time.monotonic() - turn.started < _TURN_SECONDS - 30:
        assert gateway.uid() == turn.uid
        report = gateway.activity()
        assert report["running_turns"] == 1, report
        assert report["client_connections"] == 0, report
        time.sleep(30)
    _poll(
        "the end of the turn",
        lambda: gateway.activity()["running_turns"] == 0,
        timeout=_TURN_SECONDS,
    )
    assert time.monotonic() - turn.started >= _TURN_SECONDS
    assert gateway.uid() == turn.uid
    assert not gateway.platform_stops()
    # The sign-in of the turn's start may have ended; the researcher signs in again.
    gateway.capability = gateway.browser.launch(gateway.origin)
    executed = gateway.wait(lambda events: events_of(events, "tool.execution.recorded"))
    assert executed[-1]["payload"]["exit_code"] == 0


def test_a_gateway_whose_only_activity_is_an_old_review_stops_and_keeps_it(
    long_checks: LongChecks,
) -> None:
    gateway = long_checks.turn.gateway
    # The launch keeps the gateway that ran the turn, or starts it again after an idle stop.
    gateway.start()
    # A new conversation, so the synthetic model proposes its fixed command for review.
    gateway.connect(_ROUTE, _MODEL)
    # Taken before the review opens, so the stop comes at least the review limit later.
    opened = datetime.now(UTC)
    gateway.command("chat", {"prompt": "Record the synthetic value."})
    group = gateway.wait(pending_group)
    stopped = gateway.stopped_by_platform("review-limit", timeout=600)
    assert stopped - opened >= timedelta(seconds=_REVIEW_SECONDS)
    # The next launch shows the same review, which waits for the researcher's decision.
    # The launch counts as activity for the idle limit of 120 seconds, which outlasts
    # the launch and this read.
    gateway.start()
    assert gateway.wait(pending_group) == group


def test_the_maximum_duration_stops_a_busy_gateway_after_its_notice(
    cluster: Cluster, probe_pod: str
) -> None:
    with _gateway(cluster, probe_pod, "researcher-one", "brief") as gateway:
        found = gateway.pod_object()
        assert found is not None
        created = datetime.fromisoformat(found["metadata"]["creationTimestamp"])
        gateway.connect(_ROUTE, _MODEL)
        gateway.command("chat", {"prompt": _command_script(2 * _BRIEF_MAXIMUM_SECONDS)})
        group = gateway.wait(pending_group)
        gateway.command("approve", {"target_type": "action-set", "target_id": group})
        # The projection carries the end, from which every interface shows the notice.
        end = gateway.snapshot()[1]["sessionEnd"]
        ends_at = datetime.fromisoformat(end["endsAt"])
        assert abs(ends_at - (created + timedelta(seconds=_BRIEF_MAXIMUM_SECONDS))) < timedelta(
            seconds=10
        )
        notice_at = ends_at - timedelta(seconds=_BRIEF_NOTICE_SECONDS)
        assert datetime.fromisoformat(end["noticeAt"]) == notice_at
        _poll(
            "the notice time",
            lambda: datetime.now(UTC) >= notice_at,
            timeout=_BRIEF_MAXIMUM_SECONDS,
        )
        # The turn still runs when the notice shows, and up to the drain grace past the end.
        assert gateway.activity()["running_turns"] == 1
        stopped = gateway.stopped_by_platform(
            "maximum-duration", timeout=_BRIEF_MAXIMUM_SECONDS + 300
        )
        # The culler counts the maximum duration and the drain grace from the pod's creation.
        assert stopped >= created + timedelta(seconds=_BRIEF_MAXIMUM_SECONDS + _DRAIN_GRACE_SECONDS)
        assert stopped <= ends_at + timedelta(
            seconds=_DRAIN_GRACE_SECONDS + 2 * _SWEEP_SECONDS + 90
        )


def _staging_event_summary(gateway: Gateway) -> str:
    try:
        events = gateway.browser.cluster.kubectl(
            "get",
            "events",
            f"--namespace=hw-s-{gateway.session}",
            "--request-timeout=5s",
            "--no-headers",
            "-o=custom-columns=NAME:.involvedObject.name,REASON:.reason,TEXT:.message",
        )
    except (OSError, subprocess.TimeoutExpired):
        events = None
    if events is None or events.returncode:
        return "staging events unavailable"

    classifications = (
        r"^(?:failedscheduling|failedbinding|failedprovisioning|provisioningfailed|waitforfirstconsumer)\b"
        r"|insufficient cpu|insufficient memory|exceeded quota"
    )
    findings = set()
    for line in events.stdout.splitlines():
        name, _, detail = line.strip().partition(" ")
        if re.fullmatch(
            r"hw-(?:staging-[0-9a-f]{32}|attempt-[0-9a-f]{32}-(?:inputs|skills))", name
        ):
            findings.update(re.findall(classifications, detail.lstrip().lower()))
    return ", ".join(sorted(findings)) or "no matching staging events"


def _second_budget_review(gateway: Gateway, prompt: str) -> str:
    gateway.command("chat", {"prompt": prompt})
    try:
        outcome = gateway.wait(lambda events: error_codes(events) or pending_group(events))
    except AssertionError as error:
        error.add_note(_staging_event_summary(gateway))
        raise
    if isinstance(outcome, str):
        return outcome
    known = r"HW-(?:AGENT-(?:00[1-9]|01[0-4]|999)|MODEL-00[12]|WORKER-00[1-3])"
    codes = ", ".join(code for code in outcome if re.fullmatch(known, code))
    failure = codes or "unclassified session error"
    pytest.fail(
        f"Second budget chat failed ({failure}). {_staging_event_summary(gateway)}", pytrace=False
    )


def test_an_exhausted_key_stops_model_calls_and_neither_reviews_nor_the_gateway(
    cluster: Cluster, probe_pod: str
) -> None:
    """The key of a session in project small ends after two requests."""
    with _gateway(cluster, probe_pod, "researcher-one", "small") as gateway:
        uid = gateway.uid()
        gateway.connect(_ROUTE, _MODEL)
        # The first request proposes a command, whose review stays open.
        gateway.command("chat", {"prompt": "Record the synthetic value."})
        waiting = gateway.wait(pending_group)
        first = gateway.conversation
        # The second request proposes another command; after its approval, the third
        # request finds the key's budget used up.
        gateway.create_conversation()
        group = _second_budget_review(gateway, "Record the synthetic value again.")
        gateway.command("approve", {"target_type": "action-set", "target_id": group})
        codes = gateway.wait(error_codes)
        assert "HW-AGENT-009" in codes, codes
        # The open review can still be decided, and its command runs.
        gateway.conversation = first
        gateway.command("approve", {"target_type": "action-set", "target_id": waiting})
        (execution,) = gateway.wait(lambda events: events_of(events, "tool.execution.recorded"))
        assert execution["payload"]["exit_code"] == 0
        gateway.command("audit.export", {})
        status, export = gateway.api("GET", f"/sessions/{first}/audit-export")
        assert status == 200, export
        assert export["content"]
        # No stop rule reads spending: several checks later the gateway still runs.
        time.sleep(3 * _SWEEP_SECONDS)
        assert gateway.uid() == uid
        assert not gateway.platform_stops()
