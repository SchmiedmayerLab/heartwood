# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""How long hosted gateways run under their project's session limits.

The fixture values give each project the limits of its tests: idle stops an idle gateway
and one with only old reviews after 120 seconds, brief reaches its maximum duration after
420 seconds, and small's session key ends after two requests to the synthetic model, so
its test needs a cluster where no earlier session of small spent the budget. The control service
checks every gateway each 10 seconds.

In project idle, the first researcher's browser keeps a server-sent event stream and a
WebSocket open through the route, while the second researcher's agent runs one long
command without browser traffic. HEARTWOOD_CONNECTION_SECONDS and
HEARTWOOD_TURN_SECONDS set how long; by default 360 and 840 seconds, several idle
limits. Both start together, so the two checks overlap, and the turn outlasts the idle
stop of the first researcher's gateway after its streams close.

In project other, a gateway pod that fails while the job service holds an approved
submission leaves the outside operation submitting. The test freezes the project's Funnel
server and then the job service from the kind node with SIGSTOP, so the submission waits
at a known point, deletes the gateway pod without a grace period, and checks that the next
launch records the operation as unknown before the next command reaches the worker. A
stop would not leave it submitting: within its grace period the gateway waits out its
bound on the job service's answer and records the outcome as unknown itself. That test
runs only on kind: it signals the processes from the node, which a kind node offers as a
Docker container. On a managed cluster that would take a privileged pod, a debug
container on the node or a login to the node, which the tests of a deployed platform do
not use. Blocking the traffic with a NetworkPolicy would let the job service's request
time out instead of holding it, and the Kubernetes API has no pause of a process.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, BinaryIO

import pytest
from browser import Browser, Server, enable_mcp_service, error_codes, events_of, pending_group, poll
from heartwood_platform.jobs.service import OPERATION_TAG
from heartwood_platform.jobs.tes import TaskFilter
from identity import CONTROL, PLATFORM, SESSIONS, console_token, private_file, probe, request
from jobs import TASK_IMAGE, executor, job_service_password
from kube import Cluster
from test_end_to_end import (
    _JOBS,
    _SCRIPT,
    _WAITING,
    _of_tool,
    _operations,
    _records,
    _running,
    _status,
    _story,
    _terminal,
)
from test_hosted_gateways import _activity_from_control, _json

_ROUTE = "platform-route"
_MODEL = "synthetic-coder"
# The default stream time is longer than the 300 seconds after which Envoy ends a silent
# stream unless the route disables its idle timeout.
_CONNECTION_SECONDS = int(os.environ.get("HEARTWOOD_CONNECTION_SECONDS", "360"))
_TURN_SECONDS = int(os.environ.get("HEARTWOOD_TURN_SECONDS", "840"))
# The limits of the fixture values.
_IDLE_SECONDS = 120
_REVIEW_SECONDS = 120
_BRIEF_MAXIMUM_SECONDS = 420
_BRIEF_NOTICE_SECONDS = 300
_DRAIN_GRACE_SECONDS = 60
_SWEEP_SECONDS = 10
# How often a launch is repeated while a gateway that keeps only an old review starts.
_RELAUNCH_SECONDS = 30


def _command_script(seconds: int) -> str:
    """A prompt whose synthetic agent runs one command for ``seconds`` and then answers."""
    call = ["terminal", {"command": f"sleep {seconds}", "timeout": seconds + 120}]
    return f"Wait for the measurement. synthetic:script {json.dumps([call])}"


@dataclass
class Gateway(Server):
    """A researcher's hosted gateway of a project, with the platform's view of it."""

    # A console token for reading the journal, used until the control service refuses it.
    journal_token: str = field(default="", repr=False)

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
                self.journal_token = console_token(cluster, pod)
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

        stops = poll(f"the {reason} stop", applied, timeout=timeout)
        assert [(entry["outcome"], entry["reason"]) for entry in stops[-2:]] == [
            ("accepted", reason),
            ("applied", reason),
        ]
        poll("the removal of the stopped pod", lambda: self.pod_object() is None, timeout=120)
        return datetime.fromisoformat(stops[-1]["recorded_at"])


@pytest.fixture(scope="module")
def probe_pod(cluster: Cluster, probe_image: str) -> Iterator[str]:
    with probe(cluster, "hw-lifetimes-probe", probe_image) as pod:
        yield pod


@contextmanager
def _gateway(
    cluster: Cluster, pod: str, username: str, project: str, *, delete: bool = True
) -> Iterator[Gateway]:
    gateway = Gateway(Browser(cluster, pod, username), project)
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
        gateway = stack.enter_context(_gateway(cluster, probe_pod, "researcher-one", "idle"))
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

        turn_gateway = stack.enter_context(_gateway(cluster, probe_pod, "researcher-two", "idle"))
        turn_gateway.connect(_ROUTE, _MODEL)
        before = len(turn_gateway.events())
        # Give approval and activity reporting time before the full observation starts.
        turn_gateway.command("chat", {"prompt": _command_script(_TURN_SECONDS + 60)})
        group = turn_gateway.wait(lambda events: pending_group(events[before:]))
        turn_gateway.command("approve", {"target_type": "action-set", "target_id": group})
        uid = turn_gateway.uid()
        assert uid is not None
        poll(
            "the active agent turn",
            lambda: turn_gateway.activity()["running_turns"] == 1,
            timeout=60,
        )
        started = time.monotonic()
        yield LongChecks(Streams(gateway, sse, websocket), Turn(turn_gateway, started, uid))


def _snapshots(stream: _Stream) -> int:
    """Count the session snapshots that a stream delivered."""
    return stream.received().count(b'"projection"')


def test_event_streams_stay_open_through_the_route(
    long_checks: LongChecks, record_property: Callable[[str, object], None]
) -> None:
    streams = long_checks.streams
    poll(
        "the first snapshot of both streams",
        lambda: _snapshots(streams.sse) and _snapshots(streams.websocket),
        timeout=60,
    )
    uid = streams.gateway.uid()
    started = time.monotonic()
    time.sleep(_CONNECTION_SECONDS)
    observed = time.monotonic() - started
    for stream in (streams.sse, streams.websocket):
        assert stream.process.poll() is None, stream.received()[-500:]
    # Both streams are still open at the gateway, which counts them as activity.
    assert streams.gateway.activity()["client_connections"] == 2
    assert streams.gateway.uid() == uid
    # A new event reaches the researcher through both streams after the long silence.
    before = (_snapshots(streams.sse), _snapshots(streams.websocket))
    streams.gateway.command("audit.export", {})
    poll(
        "the new event on both streams",
        lambda: _snapshots(streams.sse) > before[0] and _snapshots(streams.websocket) > before[1],
        timeout=60,
    )
    record_property("monotonic_seconds", observed)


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
    long_checks: LongChecks, record_property: Callable[[str, object], None]
) -> None:
    turn = long_checks.turn
    gateway = turn.gateway
    assert time.monotonic() - turn.started < _TURN_SECONDS - 30, "the turn ended before its checks"
    # Read only the platform's view until the command has run, so the browser sends
    # nothing during the turn.
    while True:
        assert gateway.uid() == turn.uid
        observed = time.monotonic() - turn.started
        report = gateway.activity()
        assert report["running_turns"] == 1, report
        assert report["client_connections"] == 0, report
        if observed >= _TURN_SECONDS:
            break
        time.sleep(min(30, _TURN_SECONDS - observed))
    poll(
        "the end of the turn",
        lambda: gateway.activity()["running_turns"] == 0,
        timeout=180,
    )
    assert gateway.uid() == turn.uid
    assert not gateway.platform_stops()
    # The sign-in of the turn's start may have ended; the researcher signs in again.
    gateway.capability = gateway.browser.launch(gateway.origin)
    executed = gateway.wait(lambda events: events_of(events, "tool.execution.recorded"))
    assert executed[-1]["payload"]["exit_code"] == 0
    record_property("monotonic_seconds", observed)


@contextmanager
def _launching(gateway: Gateway) -> Iterator[None]:
    """Launch the gateway again every 30 seconds while the block runs.

    A launch keeps a gateway from an idle or review-limit stop for the idle limit,
    counted from the launch's answer. The repeated launches keep that hold while a slower
    cluster takes most of the limit to start the pod and sign the researcher in.
    """
    done = threading.Event()
    answers: list[tuple[int, Any]] = []

    def relaunch() -> tuple[int, Any]:
        # A launch's review names the gateway pod, so a pod that changed before the
        # confirmation makes the review stale, and the launch is reviewed once more.
        status, answer = gateway.operation("session.launch")
        if status == 409:
            status, answer = gateway.operation("session.launch")
        return status, answer

    def repeat() -> None:
        while not done.wait(_RELAUNCH_SECONDS):
            try:
                # The repeats begin once the first launch created the pod.
                if gateway.pod_object() is not None:
                    answers.append(relaunch())
            # Recorded, because an exception in this thread would not fail the test.
            except Exception as error:
                answers.append((0, f"{type(error).__name__}: {error}"))

    thread = threading.Thread(target=repeat)
    thread.start()
    try:
        yield
    finally:
        done.set()
        thread.join()
    assert all(status == 200 for status, _ in answers), answers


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
    # The launch counts as activity for the idle limit of 120 seconds; repeated launches
    # hold it until the review is read, however long the gateway takes to start.
    with _launching(gateway):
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
        poll(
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


def _script(steps: list[list[Any]]) -> str:
    """A prompt with a script of the synthetic model."""
    return f"Continue the synthetic task. {_SCRIPT} {json.dumps(steps)}"


def _outside_review(gateway: Gateway, kind: str) -> str:
    """Wait for the gateway's review of an outside operation or result; return its group.

    The gateway opens both reviews once the worker's turn has ended.
    """

    def review() -> str | None:
        events, projection = gateway.snapshot()
        pending = projection.get("pendingApproval")
        if not pending or _running(events):
            return None
        kinds = {action["details"]["kind"] for action in pending["actions"]}
        assert kinds == {kind}, (kinds, _story(events))
        return str(pending["groupId"])

    return poll(f"the {kind} review", review, timeout=420)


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


def test_an_exhausted_key_stops_model_calls_and_leaves_review_release_and_export(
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
        # The second request proposes a planning call. After its approval, the third
        # request finds the key's budget used up.
        gateway.create_conversation()
        call = _second_budget_review(gateway, _script([["planning_overview", {}], _WAITING]))
        gateway.command("approve", {"target_type": "action-set", "target_id": call})
        codes = gateway.wait(error_codes)
        assert "HW-AGENT-009" in codes, _story(gateway.events())
        # The researcher reviews the outside operation, which runs, and releases its result.
        operation = _outside_review(gateway, "outside-operation")
        gateway.command("approve", {"target_type": "action-set", "target_id": operation})
        release = _outside_review(gateway, "outside-result")
        (record,) = _operations(gateway.events()).values()
        assert _status(record) == "completed", record
        gateway.command("approve", {"target_type": "action-set", "target_id": release})
        events = gateway.events()
        released = _records(events, "external_result.recorded")
        assert released[record["proposal"]["operation_id"]]["phase"] == "submitted", released
        release_sequence = events_of(events, "external_result.recorded")[-1]["sequence"]
        # The model call that the released result starts is stopped as well.
        try:
            gateway.wait(
                lambda events: (
                    "HW-AGENT-009"
                    in error_codes(
                        [event for event in events if event["sequence"] > release_sequence]
                    )
                )
            )
        except AssertionError:
            raise AssertionError(_story(gateway.events())) from None
        # The open command review can still be decided, and its command runs.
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


# A short task of the job service, which runs once the held submission reaches Funnel.
_TASK = {
    "name": "reconciled submission",
    "image": TASK_IMAGE,
    "command": ["sh", "-c", "true"],
    "resources": {"cpu_cores": 1, "ram_gb": 0.25, "max_runtime_seconds": 300},
}


def _container_process(
    cluster: Cluster, namespace: str, pod: str, container: str
) -> tuple[str, str]:
    """Return the kind node of a pod and the node's process ID of one of its containers."""
    found = _json(cluster, f"--namespace={namespace}", "pod", pod)
    (status,) = [item for item in found["status"]["containerStatuses"] if item["name"] == container]
    node = str(found["spec"]["nodeName"])
    inspected = subprocess.run(
        [
            "docker",
            "exec",
            node,
            "crictl",
            "inspect",
            "--output",
            "go-template",
            "--template",
            "{{.info.pid}}",
            status["containerID"].removeprefix("containerd://"),
        ],
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )
    return node, inspected.stdout.strip()


def _signal(node: str, pid: str, name: str) -> None:
    subprocess.run(
        ["docker", "exec", node, "sh", "-c", f'kill -{name} "$1"', "sh", pid],
        capture_output=True,
        timeout=60,
        check=True,
    )


@contextmanager
def _frozen(cluster: Cluster, namespace: str, pod: str, container: str) -> Iterator[None]:
    """Stop a container's process from its kind node with SIGSTOP; continue it on exit."""
    node, pid = _container_process(cluster, namespace, pod, container)
    _signal(node, pid, "STOP")
    try:
        yield
    finally:
        _signal(node, pid, "CONT")


def _job_state(cluster: Cluster, project: str, operation_id: str) -> str:
    """The state of an operation in the job service's own record, or an empty string."""
    query = (
        "import sqlite3,sys;c=sqlite3.connect('/var/lib/heartwood-jobs/jobs.sqlite3');"
        "r=c.execute('SELECT state FROM operation WHERE project = ? AND operation_id = ?',"
        "sys.argv[1:3]).fetchone();print(r[0] if r else '')"
    )
    result = cluster.kubectl(
        "exec",
        f"--namespace={PLATFORM}",
        "heartwood-jobs-0",
        "--container=jobs",
        "--",
        "/opt/heartwood-platform/.venv/bin/python",
        "-I",
        "-c",
        query,
        project,
        operation_id,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


# A pod deleted without a grace period closes no connection, so the held approval ends at
# its own bound, past the job service's 30 seconds and the gateway's 60.
_HELD_APPROVAL_SECONDS = 150


def _send(
    gateway: Gateway, kind: str, payload: dict[str, Any], answers: list[object], max_time: int
) -> None:
    """Send a command and keep its outcome; a stopped gateway answers no command."""
    try:
        gateway.command(kind, payload, max_time)
        answers.append("answered")
    except AssertionError as error:
        answers.append(error)


@pytest.mark.kind_only("it stops the Funnel server and the job service from the kind node")
def test_the_next_launch_reconciles_an_operation_left_submitting_before_a_new_dispatch(
    cluster: Cluster, probe_pod: str
) -> None:
    project = "other"
    with _gateway(cluster, probe_pod, "researcher-one", project) as gateway:
        gateway.connect(_ROUTE, _MODEL)
        enable_mcp_service(gateway.api, "jobs", _JOBS, ("create_task", "cancel_task"))
        # Enabled tools reach the conversations created afterwards.
        gateway.create_conversation()
        gateway.command("chat", {"prompt": _script([["create_task", _TASK], _WAITING])})
        call = gateway.wait(pending_group)
        gateway.command("approve", {"target_type": "action-set", "target_id": call})
        review = _outside_review(gateway, "outside-operation")
        (operation_id,) = [
            key
            for key, record in _operations(gateway.events()).items()
            if _of_tool(record, "create_task")
        ]
        (funnel,) = _json(
            cluster,
            f"--namespace=hw-jobs-{project}",
            "pod",
            "--selector=heartwood.platform/role=funnel-server",
        )["items"]
        answers: list[object] = []
        approval = threading.Thread(
            target=_send,
            args=(
                gateway,
                "approve",
                {"target_type": "action-set", "target_id": review},
                answers,
                _HELD_APPROVAL_SECONDS,
            ),
        )
        with ExitStack() as frozen:
            # Funnel holds the job service at its executor call, which the job service
            # makes after it received the submission and before it answers it. The job
            # service waits 30 seconds for Funnel, and the gateway 60 for the job service.
            held = frozen.enter_context(ExitStack())
            held.enter_context(
                _frozen(cluster, f"hw-jobs-{project}", funnel["metadata"]["name"], "server")
            )
            approval.start()
            poll(
                "the job service's executor call",
                lambda: _job_state(cluster, project, operation_id) == "SUBMITTING",
                timeout=20,
            )
            frozen.enter_context(_frozen(cluster, PLATFORM, "heartwood-jobs-0", "jobs"))
            held.close()
            stopped = gateway.uid()
            # The pod fails as a node failure would end it, before the gateway can record
            # an outcome; the gateway pod has no controller that would restart it.
            deleted = cluster.kubectl(
                "delete",
                f"--namespace={SESSIONS}",
                "pod",
                gateway.name,
                "--grace-period=0",
                "--force",
            )
            assert deleted.returncode == 0, deleted.stderr
            poll("the failed pod's removal", lambda: gateway.pod_object() is None, timeout=180)
            approval.join(timeout=_HELD_APPROVAL_SECONDS + 60)
            assert not approval.is_alive()
            assert answers != ["answered"], "the gateway answered the held approval"
            # The next launch starts a new gateway on the session's volume while the job
            # service still answers nothing.
            gateway.start()
            relaunched = gateway.pod_object()
            assert relaunched is not None
            assert relaunched["metadata"]["uid"] != stopped
            created = datetime.fromisoformat(relaunched["metadata"]["creationTimestamp"])
            # The researcher's first command after the launch starts a new agent turn.
            gateway.command(
                "chat", {"prompt": _script([["finish", {"message": "Continued after the stop."}]])}
            )
            events = gateway.events()
            history = [
                event
                for event in events_of(events, "external_action.recorded")
                if event["payload"]["record"]["proposal"]["operation_id"] == operation_id
            ]
            phases = [event["payload"]["record"]["phase"] for event in history]
            assert phases == ["proposed", "authorized", "submitting", "unknown"], phases
            submitting, unknown = history[-2:]
            # The new gateway recorded the outcome as unknown, and before the new turn.
            assert datetime.fromisoformat(unknown["occurred_at"]) >= created
            print(_story(events))
            received = [
                event
                for event in events_of(events, "command.received")
                if event["payload"]["command_kind"] == "chat"
            ][-1]
            assert unknown["sequence"] < received["sequence"], _story(events)
            assert not [
                event
                for event in events_of(events, "external_action.recorded")
                if submitting["sequence"] < event["sequence"] < unknown["sequence"]
            ]
        # Once the job service continues, it completes the submission it held, and the
        # gateway observes the operation by its identifier without submitting it again.
        completed = gateway.wait(
            lambda events: next(
                (record for record in [_operations(events)[operation_id]] if _terminal(record)),
                None,
            ),
            timeout=600,
        )
        assert _status(completed) == "completed", _story(gateway.events())
        with executor(cluster, project) as found:
            tes = found.client("jobsvc", job_service_password(cluster, project))
            tasks = tes.list(filters=TaskFilter(tag_key=OPERATION_TAG, tag_value=operation_id))
        assert len(tasks.tasks) == 1, tasks
