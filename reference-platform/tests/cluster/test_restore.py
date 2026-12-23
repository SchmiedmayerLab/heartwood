# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""Restore of the platform's state into a new cluster, in a seed and a verify phase.

The seed phase, --restore-phase seed, runs against an installed platform. The second
researcher's session in project demo runs an agent turn whose approved command is still
running, with model spending on its worker key, and a batch job of the same session runs
in its executor. The first researcher's session is launched and stopped. The phase writes
the state of every store, the files of the stopped session's home volume and what it
started to the file of --restore-record.

Between the phases the platform is backed up, its cluster is deleted, and the backup is
restored into a new cluster in which the chart is installed: on kind with the test tool
volume_copy.py, on GKE with gke_deployment.py and Backup for GKE.

The verify phase, --restore-phase verify, runs against the new cluster with the same
record. The stores hold the same rows apart from the job's final state and its settled
reservation with its budget's revision, and the object store's backup of its accounts,
which the chart's installation rewrites. The claims of the platform's two namespaces have
their names, and the stopped session's home volume has its files. Sign-in works. Both
sessions launch again on their journals and home volumes; the formerly running one gets
a new worker key that carries the spending of the earlier key, shows the interrupted
turn, and does not dispatch the approved action again. The job ended as failed, settled
for no more than its run time limit.

With --restore-stores-only, for a restore from a backup that was taken at another time
than the record, such as a scheduled one, the verify phase checks that every store is
readable, the claims have their names and sign-in works. When that backup holds the
running researcher's conversation, it also launches the session and checks that each
worker attempt of the journal ends revoked: one that ran at the backup is revoked with the
restore record, and a turn it left open reads as interrupted.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from decimal import Decimal
from functools import partial
from pathlib import Path
from typing import Any, NamedTuple

import console
import pytest
import state
from browser import Browser, Server, events_of, poll
from identity import CONTROL, PLATFORM, SESSIONS, console_token, probe, request
from kube import Cluster
from test_console_sign_in import _served
from test_end_to_end import _tokens
from test_suspend_resume import (
    _JOB_RUNTIME_SECONDS,
    _MODEL,
    _PROJECT,
    _RESEARCHER,
    _ROUTE,
    _allocated,
    _claims,
    _job_call,
    _job_record,
    _kubectl,
    _reservation,
    _rows,
    _session_state,
    _settled,
    _start_work,
    _worker_pods,
)

_STOPPED_RESEARCHER = "researcher-one"
# The parts of the state in which the start on restored state changes rows, as checked
# below. A restored claim has a new volume, so claims are compared by their names.
_CHANGING = {"control/budget", "control/reservation", "jobs/operation", "claims"}
# The installation of the chart updates each account of the object store with its restored
# secret. That leaves the accounts as they were, but each update rewrites the store's backup
# of its accounts with the accounts before the update, which can differ from those before
# the last change of an account in the first cluster.
_ACCOUNTS_BACKUP = state.Change(changed=frozenset({state.row_key(state.IAM_BACKUP)}))
_STATE_NAMESPACES = (PLATFORM, SESSIONS)


def _option(request: pytest.FixtureRequest, name: str) -> Any:  # noqa: ANN401
    return request.config.getoption(name)


def _phase(request: pytest.FixtureRequest) -> str:
    phase = str(_option(request, "--restore-phase"))
    if not phase:
        pytest.fail("--restore-phase seed or verify selects the phase of the restore test")
    return phase


def _record_file(request: pytest.FixtureRequest) -> Path:
    path = _option(request, "--restore-record")
    if not path:
        pytest.fail("--restore-record names the file that the seed phase writes")
    return Path(path)


def _worker_key(cluster: Cluster, session: str) -> tuple[str, Decimal, Decimal]:
    """The hash, the budget and the carried spending of a session's worker key."""
    ((token, budget, carried),) = _rows(
        cluster,
        "control",
        "SELECT token, max_budget, carried FROM session_key WHERE session = ?",
        session,
    )
    return str(token), Decimal(str(budget)), Decimal(str(carried))


def _proxy_keys(cluster: Cluster) -> dict[str, tuple[Decimal, Decimal | None]]:
    """The spending and the budget of each key of the model proxy, by its hash."""
    output = state._exec(
        cluster,
        "postgresql-0",
        "postgresql",
        "psql",
        "--username=postgres",
        "--dbname=litellm",
        "--no-psqlrc",
        "--set=ON_ERROR_STOP=1",
        "--tuples-only",
        "--no-align",
        "--field-separator=\t",
        '--command=SELECT token, spend, max_budget FROM "LiteLLM_VerificationToken"',
    )
    found = {}
    for line in output.splitlines():
        if line:
            token, spend, budget = line.split("\t")
            found[token] = (Decimal(spend), Decimal(budget) if budget else None)
    return found


def _state_claims(cluster: Cluster) -> list[str]:
    """The claims of the two namespaces that hold the platform's state, by name."""
    return sorted(name for name in _claims(cluster) if name.split("/")[0] in _STATE_NAMESPACES)


class _GatewayHosts(NamedTuple):
    session_domain: str
    console_origin: str


@pytest.fixture(scope="module")
def gateway_hosts(cluster: Cluster) -> _GatewayHosts:
    """Read the session and console HTTPS hosts from this phase's installed test Gateway."""
    result = cluster.kubectl(
        "get",
        f"--namespace={PLATFORM}",
        "gateway.gateway.networking.k8s.io",
        "heartwood-sessions",
        "--output=json",
    )
    assert result.returncode == 0, result.stderr
    hosts = {
        listener["name"]: listener["hostname"]
        for listener in json.loads(result.stdout)["spec"]["listeners"]
        if listener["protocol"] == "HTTPS" and listener["port"] == 443
    }
    wildcard = hosts.get("https", "")
    console_host = hosts.get("console", "")
    assert wildcard.startswith("*."), "Missing wildcard session listener"
    assert wildcard[2:], "Missing session domain"
    assert console_host, "Missing console listener hostname"
    assert "*" not in console_host, "Expected an exact console listener hostname"
    return _GatewayHosts(wildcard[2:], f"https://{console_host}")


# The seed phase.


@pytest.fixture(scope="module")
def seeded(
    cluster: Cluster, probe_image: str, request: pytest.FixtureRequest, gateway_hosts: _GatewayHosts
) -> Iterator[dict[str, Any]]:
    if _phase(request) != "seed":
        pytest.skip("the seed phase runs with --restore-phase seed")
    record_file = _record_file(request)
    with probe(cluster, "hw-restore-seed", probe_image) as pod:
        stopped = Server(
            Browser(cluster, pod, _STOPPED_RESEARCHER),
            _PROJECT,
            session_domain=gateway_hosts.session_domain,
        )
        stopped.start()
        stopped.connect(_ROUTE, _MODEL)
        stopped_events = stopped.events()
        stopped.stop()
        running = Server(
            Browser(cluster, pod, _RESEARCHER),
            _PROJECT,
            session_domain=gateway_hosts.session_domain,
        )
        group, operation, task = _start_work(running)
        token, budget, carried = _worker_key(cluster, running.session)
        # The proxy records the spending of the turn's model request after it ended.
        spend = poll(
            "the recorded spending of the worker key",
            lambda: _proxy_keys(cluster)[token][0] or None,
            timeout=300,
        )
        reservation, held, compute_budget = _reservation(cluster, operation)
        assert held == "held"
        record = {
            "stopped": {
                "session": stopped.session,
                "conversation": stopped.conversation,
                "events": stopped_events,
            },
            "running": {
                "session": running.session,
                "conversation": running.conversation,
                "events": running.events(),
                "group": group,
                "key": {
                    "token": token,
                    "budget": str(budget),
                    "carried": str(carried),
                    "spend": str(spend),
                },
            },
            "job": {
                "operation": operation,
                "task": task,
                "reservation": reservation,
                "budget": compute_budget,
                "allocated": _allocated(cluster, compute_budget),
            },
            "claims": _state_claims(cluster),
            "homes": state.homes(cluster),
            "snapshot": state.snapshot(cluster),
        }
        record_file.write_text(json.dumps(record), encoding="utf-8")
        yield record


def test_seed_records_a_stopped_session_a_running_turn_and_a_running_job(
    seeded: dict[str, Any], cluster: Cluster
) -> None:
    stopped, running = seeded["stopped"], seeded["running"]
    # Only the stopped session's home volume is read; the running gateway writes to its own.
    assert seeded["homes"]
    assert f"{SESSIONS}/hw-home-{stopped['session']}" in seeded["claims"]
    assert f"{SESSIONS}/hw-home-{running['session']}" in seeded["claims"]
    assert events_of(running["events"], "action_dispatch.started")
    assert Decimal(running["key"]["spend"]) > 0
    assert _job_record(cluster, seeded["job"]["operation"]) == ("RUNNING", 0)
    assert (
        state.row_key(_PROJECT, seeded["job"]["operation"]) in seeded["snapshot"]["jobs/operation"]
    )


# The verify phase.


@pytest.fixture(scope="module")
def record(request: pytest.FixtureRequest) -> dict[str, Any]:
    if _phase(request) != "verify":
        pytest.skip("the verify phase runs with --restore-phase verify")
    found: dict[str, Any] = json.loads(_record_file(request).read_text(encoding="utf-8"))
    return found


@pytest.fixture(scope="module")
def exact(record: dict[str, Any], request: pytest.FixtureRequest) -> dict[str, Any]:
    """The record, for the checks that hold only for a backup taken right after the seed."""
    if _option(request, "--restore-stores-only"):
        pytest.skip("the backup was taken at another time than the record")
    return record


@pytest.fixture(scope="module")
def snapshot(
    record: dict[str, Any], cluster: Cluster, request: pytest.FixtureRequest
) -> state.Snapshot:
    """The state of the stores before a test of this phase changes it.

    For a backup taken right after the seed, the job that ran then is settled first.
    """
    if not _option(request, "--restore-stores-only"):
        poll(
            "the job's settled final state",
            partial(_settled, cluster, record["job"]["operation"]),
            timeout=_JOB_RUNTIME_SECONDS + 600,
        )
    return state.snapshot(cluster)


@pytest.fixture(scope="module")
def restored(exact: dict[str, Any], snapshot: state.Snapshot, cluster: Cluster) -> dict[str, Any]:
    """The state of the stores and of the home volumes, while no gateway runs."""
    del exact
    return {"snapshot": snapshot, "homes": state.homes(cluster)}


@pytest.fixture(scope="module")
def pod(cluster: Cluster, probe_image: str, record: dict[str, Any]) -> Iterator[str]:
    del record
    with probe(cluster, "hw-restore-verify", probe_image) as name:
        yield name


def _server(
    cluster: Cluster, pod: str, researcher: str, session: dict[str, Any], hosts: _GatewayHosts
) -> Server:
    server = Server(
        Browser(cluster, pod, researcher), _PROJECT, session_domain=hosts.session_domain
    )
    server.session = session["session"]
    server.conversation = session["conversation"]
    return server


@pytest.fixture(scope="module")
def running(
    exact: dict[str, Any], cluster: Cluster, pod: str, gateway_hosts: _GatewayHosts
) -> Iterator[Server]:
    server = _server(cluster, pod, _RESEARCHER, exact["running"], gateway_hosts)
    try:
        yield server
    finally:
        server.remove()


def test_verify_every_store_is_readable_and_the_claims_have_their_names(
    record: dict[str, Any], snapshot: state.Snapshot, cluster: Cluster
) -> None:
    assert set(snapshot) == set(record["snapshot"])
    for part in ("control/project", "control/member", "keycloak/users", "litellm/keys", "objects"):
        assert snapshot[part], part
    assert _state_claims(cluster) == record["claims"]
    phases = json.loads(
        _kubectl(cluster, "get", "persistentvolumeclaims", "--all-namespaces", "-o", "json")
    )
    for item in phases["items"]:
        if item["metadata"]["namespace"] in _STATE_NAMESPACES:
            assert item["status"]["phase"] == "Bound", item["metadata"]["name"]


def test_verify_the_stores_match_the_backup(
    exact: dict[str, Any], restored: dict[str, Any], cluster: Cluster
) -> None:
    job = exact["job"]
    found = state.differences(exact["snapshot"], restored["snapshot"])
    described = state.describe(found)
    assert set(found) <= _CHANGING | {"objects"}, described
    assert found.get("objects", _ACCOUNTS_BACKUP) == _ACCOUNTS_BACKUP, described
    # The backup holds the restored accounts, which the updates left unchanged.
    objects = restored["snapshot"]["objects"]
    assert objects[state.row_key(state.IAM_BACKUP)] == objects[state.row_key("iam/users.json")]
    # The job that ran at the backup reached its final state, and its reservation was
    # settled, which counts a revision of its budget; the allocation stays.
    assert found["jobs/operation"] == state.Change(
        changed=frozenset({state.row_key(_PROJECT, job["operation"])})
    )
    assert found["control/reservation"] == state.Change(
        changed=frozenset({state.row_key(job["reservation"])})
    )
    assert found["control/budget"] == state.Change(
        changed=frozenset({state.row_key(job["budget"])})
    )
    assert _allocated(cluster, job["budget"]) == job["allocated"]
    # Session namespaces and job namespaces are not restored, so their claims are gone,
    # and every restored claim has a new volume.
    assert not found.get("claims", state.Change()).added, described


def test_verify_the_stopped_sessions_home_volume_has_its_files(
    exact: dict[str, Any], restored: dict[str, Any]
) -> None:
    # No gateway runs after a restore, so the home volume of every session is read.
    saved = exact["homes"]
    assert {key: restored["homes"].get(key) for key in saved} == saved


def test_verify_the_job_failed_and_is_settled_within_its_run_time_limit(
    exact: dict[str, Any], restored: dict[str, Any], cluster: Cluster
) -> None:
    del restored
    operation = exact["job"]["operation"]
    assert _job_record(cluster, operation) == ("SYSTEM_ERROR", 1)
    assert _reservation(cluster, operation)[1] == "settled"
    ((started, ended, limit, failure),) = _rows(
        cluster,
        "jobs",
        "SELECT started_at, ended_at, max_runtime_seconds, failure FROM operation"
        " WHERE project = ? AND operation_id = ?",
        _PROJECT,
        operation,
    )
    assert failure == "The executor no longer has the task."
    assert limit == _JOB_RUNTIME_SECONDS
    ((amount, incurred),) = _rows(
        cluster,
        "control",
        "SELECT amount, incurred FROM reservation WHERE holder = ?",
        f"job/{_PROJECT}/{operation}",
    )
    # The reservation holds the price of the run time limit, which bounds the charge also
    # when the loss is observed long after the task started.
    assert Decimal(str(incurred)) <= Decimal(str(amount))
    assert datetime.fromisoformat(str(ended)) > datetime.fromisoformat(str(started))


def test_verify_sign_in_works(
    snapshot: state.Snapshot, cluster: Cluster, pod: str, gateway_hosts: _GatewayHosts
) -> None:
    # The stores were read before this first change of the restored platform.
    del snapshot
    browser = Browser(cluster, pod, _STOPPED_RESEARCHER)
    _served(browser, base=gateway_hosts.console_origin)
    console.sign_in(browser, base=gateway_hosts.console_origin)
    status, answer = console.session(browser, base=gateway_hosts.console_origin)
    assert status == 200
    assert set(answer) == {"name", "csrf_token"}
    token = console_token(cluster, pod)
    status, projection = request(cluster, pod, "GET", f"{CONTROL}/v1/projects", token)
    assert status == 200, projection
    assert _PROJECT in {item["project_id"] for item in projection["projects"]}


def test_verify_the_stopped_session_launches_on_its_journal(
    exact: dict[str, Any],
    restored: dict[str, Any],
    cluster: Cluster,
    pod: str,
    gateway_hosts: _GatewayHosts,
) -> None:
    del restored
    saved = exact["stopped"]
    server = _server(cluster, pod, _STOPPED_RESEARCHER, saved, gateway_hosts)
    try:
        assert _session_state(server) == "stopped"
        server.start()
        assert server.session == saved["session"]
        events = server.events()
        assert events[: len(saved["events"])] == saved["events"]
    finally:
        server.remove()


def test_verify_the_running_session_launches_with_a_key_that_carries_the_spending(
    exact: dict[str, Any], restored: dict[str, Any], running: Server
) -> None:
    del restored
    cluster = running.browser.cluster
    saved = exact["running"]
    key = saved["key"]
    assert _session_state(running) == "stopped"
    kept = _worker_key(cluster, saved["session"])[0] == key["token"]
    assert kept, "the stopped session's worker key changed"
    running.start()
    assert running.session == saved["session"]
    token, budget, carried = _worker_key(cluster, saved["session"])
    # The session's new OpenShell gateway has no provider, so the launch replaced the key.
    replaced = token != key["token"]
    assert replaced, "the launch kept the session's worker key"
    assert budget == Decimal(key["budget"])
    assert carried == Decimal(key["carried"]) + Decimal(key["spend"])
    keys = _proxy_keys(cluster)
    removed = key["token"] not in keys
    assert removed, "the proxy still holds the session's earlier key"
    spend, remaining = keys[token]
    assert spend == 0
    assert remaining is not None
    assert float(remaining) == pytest.approx(float(budget - carried))


def test_verify_the_session_shows_the_interrupted_turn_on_its_journal(
    exact: dict[str, Any], running: Server
) -> None:
    saved = exact["running"]

    def revoked() -> tuple[list[dict[str, Any]], dict[str, Any]] | None:
        events, projection = running.snapshot()
        attempts = events_of(events, "worker_attempt.recorded")
        return (events, projection) if attempts[-1]["payload"]["phase"] == "revoked" else None

    # The worker that ran the turn is revoked once, and no other worker starts. An exact
    # backup stops the session's gateway, which records the revocation before the copy.
    events, projection = poll("the revocation of the earlier worker", revoked, timeout=300)
    # The journal holds every event from the seed, in order.
    assert events[: len(saved["events"])] == saved["events"]
    *_, ran = events_of(saved["events"], "worker_attempt.recorded")
    assert ran["payload"]["phase"] == "active"
    attempt = ran["payload"]["intent"]["attempt_id"]
    later = events_of(events[len(saved["events"]) :], "worker_attempt.recorded")
    assert [
        (item["payload"]["phase"], item["payload"]["intent"]["attempt_id"]) for item in later
    ] == [
        ("fenced", attempt),
        ("revoked", attempt),
    ]
    # The turn reads as interrupted.
    assert projection["lifecycle"]["status"] == "error"
    (action,) = [item for item in projection["actions"] if item["groupId"] == saved["group"]]
    assert (action["decision"], action["state"]) == ("approved", "outcome-unknown")
    assert projection["availableCommands"] == []


@pytest.fixture(scope="module")
def scheduled(record: dict[str, Any], request: pytest.FixtureRequest) -> dict[str, Any]:
    """The record, for the checks of a backup taken at another time than the record."""
    if not _option(request, "--restore-stores-only"):
        pytest.skip("the backup was taken right after the seed")
    return record


def test_verify_a_turn_that_ran_at_a_scheduled_backup_reads_as_interrupted(
    scheduled: dict[str, Any],
    snapshot: state.Snapshot,
    cluster: Cluster,
    pod: str,
    gateway_hosts: _GatewayHosts,
) -> None:
    del snapshot
    server = _server(cluster, pod, _RESEARCHER, scheduled["running"], gateway_hosts)
    if _session_state(server) != "stopped":
        pytest.skip("the backup holds no session of the running researcher")
    try:
        server.start()
        status, _ = server.api("GET", f"/sessions/{server.conversation}/events")
        if status == 404:
            pytest.skip("the backup holds no journal of the running conversation")

        def settled() -> tuple[list[dict[str, Any]], dict[str, Any]] | None:
            events, projection = server.snapshot()
            attempts = events_of(events, "worker_attempt.recorded")
            done = not attempts or attempts[-1]["payload"]["phase"] == "revoked"
            return (events, projection) if done else None

        # The gateway revokes, as its first act, every attempt that ran in the earlier cluster.
        events, projection = poll("the revocation of the earlier workers", settled, timeout=300)
        attempts = events_of(events, "worker_attempt.recorded")
        if not attempts:
            pytest.skip("the conversation ran no worker before the backup")
        removed = [
            index
            for index, event in enumerate(events)
            if event["kind"] == "worker_attempt.recorded"
            and (event["payload"].get("revocation") or {}).get("outcome") == "control-plane-removed"
        ]
        if not removed:
            # The journal held no unrevoked attempt of the earlier cluster.
            return
        # Each restore from a backup that holds the attempt unrevoked records one removal.
        at = removed[-1]
        revoked = events[at]["payload"]
        assert revoked["revocation"]["removal"]["reason"] == "restored-from-backup"
        assert revoked["revocation"]["control_plane"] != revoked["intent"]["control_plane"]
        # No worker started after the revocation, since no command was sent.
        assert not [
            item
            for item in events_of(events[at:], "worker_attempt.recorded")
            if item["payload"]["phase"] == "prepared"
        ]
        lifecycle = [
            item["payload"].get("status")
            for item in events_of(events[:at], "agent.lifecycle.updated")
        ]
        if lifecycle and lifecycle[-1] in ("running", "waiting-for-confirmation"):
            # The removed worker left its turn open: it reads as interrupted, its approved
            # actions without a result have an unknown outcome, and nothing is offered.
            assert projection["lifecycle"]["status"] == "error"
            assert projection["researcherNotice"]["code"] == "worker-replacement-unavailable"
            assert projection["availableCommands"] == []
            for action in projection["actions"]:
                if action["decision"] == "approved" and action["state"] not in (
                    "succeeded",
                    "failed",
                ):
                    assert action["state"] == "outcome-unknown", action
            poll(
                "the absence of a worker of the interrupted conversation",
                lambda: not _worker_pods(cluster, server.session),
                timeout=300,
            )
    finally:
        server.remove()


def test_verify_the_approved_command_does_not_run_again(
    exact: dict[str, Any], running: Server
) -> None:
    cluster = running.browser.cluster
    # A second approval of the same action set is not dispatched.
    body = {
        "schema_version": "heartwood.session-command.v1",
        "command_id": f"{running.conversation}-approve-again-{uuid.uuid4().hex}",
        "session_id": running.conversation,
        "kind": "approve",
        "created_at": datetime.now(UTC).isoformat(),
        "payload": {"target_type": "action-set", "target_id": exact["running"]["group"]},
    }

    def answered() -> tuple[int, Any] | None:
        # The gateway answers 409, retryable, while it still revokes the earlier worker.
        status, answer = running.api(
            "POST", f"/sessions/{running.conversation}/commands", body, max_time=120
        )
        retryable = status == 409 and "retry" in json.dumps(answer)
        return None if retryable else (status, answer)

    status, answer = poll("the answer to the second approval", answered, timeout=300)
    assert status == 200, answer
    events = running.events()
    for kind in ("approval.recorded", "action_dispatch.started"):
        assert len(events_of(events, kind)) == 1, kind
    assert not events_of(events, "tool.execution.recorded")
    # No worker runs for the interrupted conversation.
    poll(
        "the absence of a worker of the interrupted conversation",
        lambda: not _worker_pods(cluster, running.session),
        timeout=300,
    )
    # The job service still answers the session's token.
    token = _tokens(cluster, running, _RESEARCHER, "jobs")
    observed = _job_call(running, token, "get_task", {"operation_id": exact["job"]["operation"]})
    assert observed["status"] == "failed", observed
    assert observed["limitations"][-1].startswith("Settled at "), observed
