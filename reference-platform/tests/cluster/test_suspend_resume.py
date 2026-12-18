# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""Removal of every node of the cluster and its return.

The second researcher's session in project demo runs an agent turn whose approved command
is still running, and a batch job of the same session runs in its executor. The state of
every store is recorded, every node of the cluster is removed and nodes are added again. On
kind the nodes are the node containers, which are stopped and started, and the pods that
ran before in the platform, session and job namespaces are then deleted, so these start
anew as on the new nodes of a cloud provider; elsewhere the programs of --suspend-command
and --resume-command remove and add the nodes. Once the platform is ready again, the stores
hold the same rows apart from the job's final state, its settled reservation with its
budget's revision, the journal entries of the platform's own stops, and the claims of the
interrupted worker attempt and of the ended task. Sign-in works. The session reads as
stopped, and once it is launched again, the worker that the removal ended is revoked. It
keeps its journal and home volume and shows the interrupted turn, the approved action is
not dispatched again, and the researcher continues in a new conversation and stops the
session. The job ends as failed with its reservation settled.
"""

from __future__ import annotations

import ast
import json
import shlex
import subprocess
import uuid
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import partial
from typing import Any, NamedTuple

import console
import pytest
import state
from browser import Browser, Server, events_of, pending_group, poll
from identity import CONTROL, PLATFORM, SESSIONS, console_token, probe, request
from jobs import TASK_IMAGE, TERMINAL
from kube import Cluster
from test_console_sign_in import _served
from test_end_to_end import _tokens
from test_hosted_gateways import _activity_from_control

_ROUTE = "platform-route"
_MODEL = "synthetic-coder"
_PROJECT = "demo"
_RESEARCHER = "researcher-two"
_JOBS = "https://heartwood-jobs.heartwood-platform.svc.cluster.local:8443"
# The approved command and the batch job run far longer than the whole test.
_COMMAND = "sleep 3600"
# The run time limit of the fixture projects. The job service ends a job that runs longer,
# so the job also reaches a final state when the loss of its worker is not observed.
_JOB_RUNTIME_SECONDS = 900
# The parts of the state in which the return of the nodes changes rows, as checked below.
_CHANGING = {
    "control/budget",
    "control/operation_journal",
    "control/reservation",
    "jobs/operation",
    "claims",
}


def _kubectl(cluster: Cluster, *arguments: str) -> str:
    result = cluster.kubectl(*arguments)
    assert result.returncode == 0, result.stderr
    return result.stdout


def _names(cluster: Cluster, kind: str, namespace: str) -> list[str]:
    """The names of the objects of a kind in a namespace, or of a cluster-wide kind."""
    scope = [f"--namespace={namespace}"] if namespace else []
    output = _kubectl(cluster, "get", kind, *scope, "--output=jsonpath={.items[*].metadata.name}")
    return output.split()


def _claims(cluster: Cluster) -> dict[str, str]:
    """Every claim of the cluster by namespace and name, with its volume."""
    items = json.loads(
        _kubectl(cluster, "get", "persistentvolumeclaims", "--all-namespaces", "-o", "json")
    )
    return {
        f"{item['metadata']['namespace']}/{item['metadata']['name']}": item["spec"].get(
            "volumeName", ""
        )
        for item in items["items"]
    }


def _job_call(server: Server, token: str, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
    body = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": tool, "arguments": {"project_id": _PROJECT, **arguments}},
    }
    cluster, pod = server.browser.cluster, server.browser.pod
    status, answer = request(cluster, pod, "POST", f"{_JOBS}/mcp", token, body)
    assert status == 200, answer
    result = answer["result"]
    assert result["isError"] is False, result
    observed = result["structuredContent"]
    assert isinstance(observed, dict)
    return observed


def _rows(cluster: Cluster, service: str, sql: str, *parameters: str) -> list[tuple[Any, ...]]:
    """Read rows from a service's SQLite database, opened read-only."""
    (pod, container, path) = next(
        (pod, container, path) for name, pod, container, path in state.SQLITE if name == service
    )
    program = (
        "import sqlite3,sys;c=sqlite3.connect('file:'+sys.argv[1]+'?mode=ro',uri=True);"
        "print(c.execute(sys.argv[2],sys.argv[3:]).fetchall())"
    )
    output = _kubectl(
        cluster,
        "exec",
        f"--namespace={PLATFORM}",
        pod,
        f"--container={container}",
        "--",
        state.PYTHON,
        "-I",
        "-c",
        program,
        path,
        sql,
        *parameters,
    )
    rows: list[tuple[Any, ...]] = ast.literal_eval(output.strip())
    return rows


def _reservation(cluster: Cluster, operation: str) -> tuple[str, str, str]:
    """The ID, state and budget of a job's reservation in the control service's ledger."""
    ((identifier, held, budget),) = _rows(
        cluster,
        "control",
        "SELECT id, state, budget_id FROM reservation WHERE holder = ?",
        f"job/{_PROJECT}/{operation}",
    )
    return str(identifier), str(held), str(budget)


def _allocated(cluster: Cluster, budget: str) -> str:
    ((allocated,),) = _rows(cluster, "control", "SELECT allocated FROM budget WHERE id = ?", budget)
    return str(allocated)


def _job_record(cluster: Cluster, operation: str) -> tuple[str, int]:
    """The state and the settlement flag of a job in the job service's own record."""
    ((found, settled),) = _rows(
        cluster,
        "jobs",
        "SELECT state, settled FROM operation WHERE project = ? AND operation_id = ?",
        _PROJECT,
        operation,
    )
    return str(found), int(settled)


def _session_state(server: Server) -> str | None:
    """The session's state in the control service's projection of its researcher."""
    browser = server.browser
    token = console_token(browser.cluster, browser.pod, browser.username)
    status, projection = request(
        browser.cluster, browser.pod, "GET", f"{CONTROL}/v1/projects", token
    )
    assert status == 200, projection
    (project,) = [item for item in projection["projects"] if item["project_id"] == server.project]
    session = project["session"]
    return None if session is None else str(session["state"])


def _worker_pods(cluster: Cluster, session: str) -> list[str]:
    return _kubectl(
        cluster,
        "get",
        "pods",
        f"--namespace=hw-s-{session}",
        "--selector=heartwood.role=worker",
        "--output=jsonpath={.items[*].metadata.name}",
    ).split()


# Node removal.


def _kind_nodes(cluster: Cluster) -> list[str]:
    """The node containers of the kind cluster, the control plane last."""
    nodes = _kubectl(cluster, "get", "nodes", "--output=jsonpath={.items[*].metadata.name}").split()
    return sorted(nodes, key=lambda node: node.endswith("-control-plane"))


def _docker(*arguments: str) -> str:
    result = subprocess.run(["docker", *arguments], capture_output=True, text=True, timeout=600)
    assert result.returncode == 0, result.stderr
    return result.stdout


class _Pod(NamedTuple):
    """A pod of the platform, session and job namespaces."""

    namespace: str
    name: str
    owner: str
    """The kind of its workload: "StatefulSet" for the platform's stores, "Deployment" for
    a ReplicaSet of a Deployment, the kind of another owner, or "" without one."""
    owner_name: str
    bound: bool
    """Whether it is bound to a node, which a node's removal ends."""
    running: bool
    """Whether it runs and is not being deleted, so its workload brings it back."""


def _namespaced_pods(cluster: Cluster) -> dict[str, _Pod]:
    """The pods of the platform, session and job namespaces by UID.

    A pod of a Deployment's ReplicaSet belongs to that Deployment, which keeps its replicas
    across a rollout from one ReplicaSet to the next.
    """
    items = json.loads(_kubectl(cluster, "get", "pods", "--all-namespaces", "--output=json"))
    sets = json.loads(_kubectl(cluster, "get", "replicasets", "--all-namespaces", "--output=json"))
    deployments = {
        (item["metadata"]["namespace"], item["metadata"]["name"]): owner["name"]
        for item in sets["items"]
        for owner in item["metadata"].get("ownerReferences", [])
        if owner["kind"] == "Deployment" and owner.get("controller")
    }
    found = {}
    for item in items["items"]:
        metadata = item["metadata"]
        if not (
            metadata["namespace"] in (PLATFORM, SESSIONS)
            or metadata["namespace"].startswith(("hw-s-", "hw-jobs-"))
        ):
            continue
        owner, owner_name = next(
            ((owner["kind"], owner["name"]) for owner in metadata.get("ownerReferences", [])),
            ("", ""),
        )
        if owner == "ReplicaSet" and (metadata["namespace"], owner_name) in deployments:
            owner, owner_name = "Deployment", deployments[metadata["namespace"], owner_name]
        found[metadata["uid"]] = _Pod(
            metadata["namespace"],
            metadata["name"],
            owner,
            owner_name,
            bound=bool(item.get("spec", {}).get("nodeName")),
            running=item.get("status", {}).get("phase") == "Running"
            and not metadata.get("deletionTimestamp"),
        )
    return found


def _listed_pods(cluster: Cluster) -> dict[str, _Pod] | None:
    """The pods of ``_namespaced_pods``, or None while the API server does not list them."""
    try:
        return _namespaced_pods(cluster)
    except AssertionError:
        return None


def _pod_listing(cluster: Cluster) -> dict[str, _Pod]:
    """The pods of ``_namespaced_pods``, once the API server lists them, even if none."""
    listings: list[dict[str, _Pod]] = []

    def listed() -> bool:
        pods = _listed_pods(cluster)
        if pods is not None:
            listings.append(pods)
        return pods is not None

    poll("the pod listing", listed, timeout=300)
    return listings[-1]


def _delete_pods(cluster: Cluster, earlier: dict[str, _Pod]) -> None:
    """Delete the pods that ran before the nodes were removed, as new nodes run none of them.

    Their controllers create them again; a pod without one, such as a gateway, is gone. Such
    pods go first, so no earlier gateway acts on a session again. The StatefulSet pods of the
    stores go next and are gone before the other pods are deleted, so no new pod keeps a
    connection to a store that its deletion ends, as none could on new nodes.
    """
    poll(
        "the API server answering",
        lambda: cluster.kubectl("get", "--raw=/readyz", "--request-timeout=10s").returncode == 0,
        timeout=600,
    )
    for owners in ({""}, {"StatefulSet"}, None):
        current = _pod_listing(cluster)
        namespaces: dict[str, list[str]] = {}
        for uid, pod in current.items():
            selected = (
                pod.owner not in {"", "StatefulSet"} if owners is None else pod.owner in owners
            )
            if uid in earlier and selected:
                namespaces.setdefault(pod.namespace, []).append(pod.name)
        for namespace, names in namespaces.items():
            poll(
                f"the deletion of the earlier pods of {namespace}",
                partial(_deleted, cluster, namespace, names),
                timeout=300,
            )
        if owners == {"StatefulSet"}:
            poll(
                "the end of the earlier stores",
                partial(_stores_ended, cluster, earlier),
                timeout=300,
            )


def _stores_ended(cluster: Cluster, earlier: dict[str, _Pod]) -> bool:
    """Whether no pod of a store that ran before the nodes were removed is left."""
    listed = _listed_pods(cluster)
    stores = {uid for uid, pod in earlier.items() if pod.owner == "StatefulSet"}
    return listed is not None and not stores & set(listed)


def _deleted(cluster: Cluster, namespace: str, names: list[str]) -> bool:
    """Ask for the deletion of pods without waiting for it; whether the request succeeded."""
    arguments = ("delete", "pods", f"--namespace={namespace}", "--ignore-not-found")
    return cluster.kubectl(*arguments, "--wait=false", *names).returncode == 0


def _run(command: str) -> None:
    result = subprocess.run(shlex.split(command), stdin=subprocess.DEVNULL, timeout=3600)
    assert result.returncode == 0, f"{command} exited with {result.returncode}"


@contextmanager
def _nodes_removed(
    cluster: Cluster, options: pytest.Config, earlier: dict[str, _Pod]
) -> Iterator[None]:
    """Remove every node of the cluster, and add nodes again on exit.

    On kind the node containers stop, the control plane last, and start again, the control
    plane first. Their file systems and the local volumes on them stay, as a cloud
    provider's persistent disks do. The pods that ran before are then deleted, since a
    node container that starts again would otherwise restart them in place.
    """
    if cluster.on_kind:
        nodes = _kind_nodes(cluster)
        try:
            _docker("stop", "-t", "30", *nodes)
            running = _docker("inspect", "--format={{.State.Running}}", *nodes).split()
            assert running == ["false"] * len(nodes)
            yield
        finally:
            _docker("start", *reversed(nodes))
        _delete_pods(cluster, earlier)
        return
    try:
        _run(options.getoption("--suspend-command"))
        poll("the removal of every node", lambda: not _names(cluster, "nodes", ""), timeout=900)
        yield
    finally:
        _run(options.getoption("--resume-command"))


# The namespaces whose workloads serve the platform; the cluster's DNS serves it as well.
_SERVING = (PLATFORM, "envoy-gateway-system", "agent-sandbox-system")


def _stale_pods(cluster: Cluster, since: datetime) -> list[str]:
    """The pods of the platform's workloads that did not become ready after ``since``.

    The status of a workload can still show the pods that were ready before the nodes were
    removed, so each pod has to report its readiness again.
    """
    namespaces = [*_SERVING] + [
        name for name in _names(cluster, "namespaces", "") if name.startswith("hw-jobs-")
    ]
    result = cluster.kubectl("get", "pods", "--all-namespaces", "--output=json")
    if result.returncode != 0:
        return ["the pod listing"]
    stale = []
    for pod in json.loads(result.stdout)["items"]:
        metadata = pod["metadata"]
        owners = {owner["kind"] for owner in metadata.get("ownerReferences", [])}
        labels = metadata.get("labels", {})
        dns = metadata["namespace"] == "kube-system" and labels.get("k8s-app") == "kube-dns"
        workload = metadata["namespace"] in namespaces and owners & {"ReplicaSet", "StatefulSet"}
        if not (dns or workload):
            continue
        # A pod that is being deleted keeps its readiness until it ends.
        if metadata.get("deletionTimestamp"):
            stale.append(f"{metadata['namespace']}/{metadata['name']}")
            continue
        ready = [
            condition
            for condition in pod.get("status", {}).get("conditions", [])
            if condition["type"] == "Ready" and condition["status"] == "True"
        ]
        if not ready or datetime.fromisoformat(ready[0]["lastTransitionTime"]) < since:
            stale.append(f"{metadata['namespace']}/{metadata['name']}")
    return stale


def _unreplaced(cluster: Cluster, earlier: dict[str, _Pod]) -> list[str]:
    """What still keeps the earlier pods from being replaced; nothing once they are.

    Every earlier pod that was bound to a node must be gone, in the session's namespaces
    too, and a new running pod must replace each earlier running pod of the platform's and
    the jobs' workloads. The workloads of a stopped session are left out of the latter,
    since the session ends them. A Deployment that was rolling out ran pods of two
    ReplicaSets, of which it brings back only its replicas.
    """
    listed = _listed_pods(cluster)
    if listed is None:
        return ["the pod listing"]
    replicas = _deployment_replicas(cluster)
    if replicas is None:
        return ["the Deployment listing"]
    left = [
        f"{pod.namespace}/{pod.name} is left"
        for uid, pod in earlier.items()
        if pod.bound and uid in listed
    ]

    def counts(pods: dict[str, _Pod]) -> Counter[tuple[str, str, str]]:
        return Counter(
            (pod.namespace, pod.owner, pod.owner_name)
            for pod in pods.values()
            if pod.running
            and pod.owner in {"Deployment", "ReplicaSet", "StatefulSet"}
            and (pod.namespace == PLATFORM or pod.namespace.startswith("hw-jobs-"))
        )

    expected, found = counts(earlier), counts(listed)
    for (namespace, kind, name), count in list(expected.items()):
        if kind == "Deployment" and (namespace, name) in replicas:
            expected[namespace, kind, name] = min(count, replicas[namespace, name])
    missing = [
        f"{namespace}/{owner_name} runs {found[namespace, kind, owner_name]} of {count} pods"
        for (namespace, kind, owner_name), count in expected.items()
        if found[namespace, kind, owner_name] < count
    ]
    return left + missing


def _deployment_replicas(cluster: Cluster) -> dict[tuple[str, str], int] | None:
    """The replicas of each Deployment by namespace and name, or None while not listed."""
    result = cluster.kubectl("get", "deployments", "--all-namespaces", "--output=json")
    if result.returncode != 0:
        return None
    return {
        (item["metadata"]["namespace"], item["metadata"]["name"]): item["spec"].get("replicas", 1)
        for item in json.loads(result.stdout)["items"]
    }


def _wait_for_platform(cluster: Cluster, since: datetime, earlier: dict[str, _Pod]) -> None:
    """Wait until every node and every pod of the platform's workloads is ready again.

    Every earlier pod of the platform, session and job namespaces that was bound to a node
    must be gone, a new pod must replace each earlier running pod of the platform's and the
    jobs' workloads, and no pod that is being deleted counts as ready.
    """
    poll(
        "every node becoming ready",
        lambda: (
            cluster.kubectl(
                "wait", "--for=condition=Ready", "nodes", "--all", "--timeout=10s"
            ).returncode
            == 0
        ),
        timeout=900,
    )
    remaining: list[list[str]] = []

    def replaced() -> bool:
        remaining.append(_unreplaced(cluster, earlier))
        return not remaining[-1]

    try:
        poll("the replacement of the earlier pods", replaced, timeout=900)
    except AssertionError as error:
        raise AssertionError(f"{error}: {'; '.join(remaining[-1])}") from None
    poll("the platform's pods becoming ready", lambda: not _stale_pods(cluster, since), timeout=900)


# The scenario.


@dataclass
class Suspension:
    """What the scenario recorded before the nodes were removed and after they returned."""

    server: Server
    group: str
    events: list[dict[str, Any]]
    operation: str
    task: str
    reservation: str
    budget: str
    allocated: str
    claims: dict[str, str]
    before: state.Snapshot
    after: state.Snapshot


def _start_work(server: Server) -> tuple[str, str, str]:
    """Launch the session, approve a long command and submit a long job.

    Return the approved action set, the job's operation and the executor's task.
    """
    cluster = server.browser.cluster
    server.start()
    server.connect(_ROUTE, _MODEL)
    before = len(server.events())
    call = ["terminal", {"command": _COMMAND, "timeout": 4000}]
    server.command("chat", {"prompt": f"Wait. synthetic:script {json.dumps([call])}"})
    group = server.wait(lambda events: pending_group(events[before:]))
    server.command("approve", {"target_type": "action-set", "target_id": group})
    server.wait(lambda events: events_of(events[before:], "action_dispatch.started"))
    poll(
        "the running approved command",
        lambda: _activity_from_control(cluster, server.name)["running_turns"] == 1,
        timeout=300,
    )
    token = _tokens(cluster, server, _RESEARCHER, "jobs")
    operation = str(uuid.uuid4())
    task = {
        "operation_id": operation,
        "name": "wait",
        "image": TASK_IMAGE,
        "command": ["sleep", str(2 * _JOB_RUNTIME_SECONDS)],
        "resources": {"cpu_cores": 1, "ram_gb": 0.25, "max_runtime_seconds": _JOB_RUNTIME_SECONDS},
        "inputs": [],
        "outputs": [],
    }
    submitted = _job_call(server, token, "create_task", task)
    assert submitted["status"] != "denied", submitted
    poll(
        "the running job",
        lambda: (
            _job_call(server, token, "get_task", {"operation_id": operation})["status"] == "running"
        ),
        timeout=600,
    )
    running = _job_call(server, token, "get_task", {"operation_id": operation})
    return str(group), operation, str(running["backend_operation_ref"])


def _settled(cluster: Cluster, operation: str) -> bool:
    """Whether the job ended and its reservation is settled; a failed read counts as not yet."""
    try:
        found, settled = _job_record(cluster, operation)
        return (
            found in TERMINAL and settled == 1 and _reservation(cluster, operation)[1] == "settled"
        )
    except AssertionError:
        return False


@pytest.fixture(scope="module")
def suspension(
    cluster: Cluster, probe_image: str, request: pytest.FixtureRequest
) -> Iterator[Suspension]:
    options = request.config
    if not cluster.on_kind and not (
        options.getoption("--suspend-command") and options.getoption("--resume-command")
    ):
        pytest.fail("--suspend-command and --resume-command name the node removal off kind")
    server = Server(Browser(cluster, "", _RESEARCHER), _PROJECT)
    try:
        with probe(cluster, "hw-suspend-before", probe_image) as pod:
            server.browser = Browser(cluster, pod, _RESEARCHER)
            group, operation, task = _start_work(server)
            events = server.events()
        reservation, held, budget = _reservation(cluster, operation)
        assert held == "held"
        allocated = _allocated(cluster, budget)
        claims = _claims(cluster)
        before = state.snapshot(cluster)
        removed = datetime.now(UTC)
        earlier = _namespaced_pods(cluster)
        with _nodes_removed(cluster, options, earlier):
            pass
        _wait_for_platform(cluster, removed, earlier)
        # The job's final state and its settlement change the stores, so the state after
        # the return is recorded once both are done.
        poll(
            "the job's settled final state",
            partial(_settled, cluster, operation),
            timeout=_JOB_RUNTIME_SECONDS + 600,
        )
        after = state.snapshot(cluster)
        with probe(cluster, "hw-suspend-after", probe_image) as pod:
            server.browser = Browser(cluster, pod, _RESEARCHER)
            yield Suspension(
                server,
                group,
                events,
                operation,
                task,
                reservation,
                budget,
                allocated,
                claims,
                before,
                after,
            )
    finally:
        with probe(cluster, "hw-suspend-cleanup", probe_image) as pod:
            server.browser = Browser(cluster, pod, _RESEARCHER)
            server.remove()


def test_the_stores_keep_their_state(suspension: Suspension) -> None:
    found = state.differences(suspension.before, suspension.after)
    described = state.describe(found)
    assert set(found) <= _CHANGING, described
    # The platform journals its own stops of gateways that the removal ended.
    journal = found.get("control/operation_journal", state.Change())
    assert not journal.removed, described
    assert not journal.changed, described
    # The running job reached its final state, and its reservation was settled, which
    # counts a revision of its budget; the allocation stays.
    assert found["jobs/operation"] == state.Change(
        changed=frozenset({state.row_key(_PROJECT, suspension.operation)})
    )
    assert found["control/reservation"] == state.Change(
        changed=frozenset({state.row_key(suspension.reservation)})
    )
    assert found["control/budget"] == state.Change(
        changed=frozenset({state.row_key(suspension.budget)})
    )
    assert _allocated(suspension.server.browser.cluster, suspension.budget) == suspension.allocated
    # Only the claims of the interrupted worker attempt and of the ended task are gone.
    claims = found.get("claims", state.Change())
    assert not claims.added, described
    assert not claims.changed, described
    removed = {
        name for name in suspension.claims if state.row_key(*name.split("/")) in claims.removed
    }
    assert len(removed) == len(claims.removed), described
    for name in removed:
        namespace, claim = name.split("/")
        attempt = namespace == f"hw-s-{suspension.server.session}"
        task = namespace == f"hw-jobs-{_PROJECT}" and suspension.task in claim
        assert attempt or task, name


def test_sign_in_works_after_the_return(suspension: Suspension) -> None:
    cluster, pod = suspension.server.browser.cluster, suspension.server.browser.pod
    browser = Browser(cluster, pod, "researcher-one")
    _served(browser)
    console.sign_in(browser)
    status, answer = console.session(browser)
    assert status == 200
    assert set(answer) == {"name", "csrf_token"}
    token = console_token(cluster, pod)
    status, projection = request(cluster, pod, "GET", f"{CONTROL}/v1/projects", token)
    assert status == 200, projection
    assert _PROJECT in {item["project_id"] for item in projection["projects"]}


def test_the_session_shows_the_interrupted_turn_on_its_journal_and_home_volume(
    suspension: Suspension,
) -> None:
    server = suspension.server
    home = f"{SESSIONS}/hw-home-{server.session}"
    assert _claims(server.browser.cluster)[home] == suspension.claims[home]
    # The gateway's pod is gone with its node, so the session reads as stopped.
    poll("the session reading as stopped", lambda: _session_state(server) == "stopped")
    session = server.session
    server.start()
    assert server.session == session

    def revoked() -> tuple[list[dict[str, Any]], dict[str, Any]] | None:
        events, projection = server.snapshot()
        attempts = events_of(events, "worker_attempt.recorded")
        return (events, projection) if attempts[-1]["payload"]["phase"] == "revoked" else None

    # The new gateway revokes the worker that ran the turn, and the turn reads as interrupted.
    events, projection = poll("the revocation of the earlier worker", revoked, timeout=300)
    gateway = server.pod_object()
    assert gateway is not None
    started = datetime.fromisoformat(gateway["metadata"]["creationTimestamp"])
    (revocation, *_) = [
        event
        for event in reversed(events_of(events, "worker_attempt.recorded"))
        if event["payload"]["phase"] == "revoked"
    ]
    assert datetime.fromisoformat(revocation["occurred_at"]) >= started, (
        "the revocation was recorded before the launched gateway started, so an earlier "
        f"gateway recorded it: {revocation}"
    )
    # The journal holds every event from before the removal, in order.
    assert events[: len(suspension.events)] == suspension.events
    assert projection["lifecycle"]["status"] == "error"
    assert projection["researcherNotice"]["code"] == "worker-replacement-unavailable"
    (action,) = [item for item in projection["actions"] if item["groupId"] == suspension.group]
    assert (action["decision"], action["state"]) == ("approved", "outcome-unknown")
    assert projection["availableCommands"] == []


def test_the_approved_command_does_not_run_again(suspension: Suspension) -> None:
    server = suspension.server
    cluster = server.browser.cluster
    # A second approval of the same action set is not dispatched.
    body = {
        "schema_version": "heartwood.session-command.v1",
        "command_id": f"{server.conversation}-approve-again-{uuid.uuid4().hex}",
        "session_id": server.conversation,
        "kind": "approve",
        "created_at": datetime.now(UTC).isoformat(),
        "payload": {"target_type": "action-set", "target_id": suspension.group},
    }

    answers: list[tuple[int, Any]] = []

    def answered() -> bool:
        # The gateway answers 409, retryable, while it still revokes the earlier worker.
        answers.append(
            server.api("POST", f"/sessions/{server.conversation}/commands", body, max_time=120)
        )
        status, answer = answers[-1]
        return not (status == 409 and "retry" in json.dumps(answer))

    try:
        poll("the answer to the second approval", answered, timeout=300)
    except AssertionError as error:
        raise AssertionError(f"{error}; the last answer was {answers[-1]}") from None
    status, answer = answers[-1]
    assert status == 200, answer
    events = server.events()
    # The journal records the command and its refusal, which names why no worker takes over.
    (received,) = [
        index
        for index, event in enumerate(events)
        if event["kind"] == "command.received"
        and event["payload"]["command_id"] == body["command_id"]
    ]
    refusal = events[received + 1]
    assert (refusal["kind"], refusal["payload"]["command"]) == ("error.recorded", "approve")
    assert refusal["payload"]["reason"] == (
        "the revoked worker's run did not settle; continue in a new session"
    ), refusal
    for kind in ("approval.recorded", "action_dispatch.started"):
        assert len(events_of(events, kind)) == 1, kind
    assert not events_of(events, "tool.execution.recorded")
    # No worker runs for the interrupted conversation once its revocation removed the pods.
    poll(
        "the removal of the interrupted worker's pods",
        lambda: not _worker_pods(cluster, server.session),
        timeout=300,
    )


def test_the_researcher_continues_in_a_new_conversation(suspension: Suspension) -> None:
    server = suspension.server
    server.create_conversation()
    before = len(server.events())
    server.command("chat", {"prompt": "Write the synthetic route marker."})
    group = server.wait(lambda events: pending_group(events[before:]))
    server.command("approve", {"target_type": "action-set", "target_id": group})
    executed = server.wait(
        lambda events: [
            event
            for event in events_of(events[before:], "tool.execution.recorded")
            if event["payload"].get("exit_code") == 0
        ]
    )
    assert executed


def test_the_job_reaches_a_final_state_with_its_reservation_settled(
    suspension: Suspension,
) -> None:
    server = suspension.server
    token = _tokens(server.browser.cluster, server, _RESEARCHER, "jobs")
    observed = _job_call(server, token, "get_task", {"operation_id": suspension.operation})
    assert observed["status"] == "failed", observed
    assert observed["limitations"][-1].startswith("Settled at "), observed


def test_the_researcher_stops_the_session(suspension: Suspension) -> None:
    suspension.server.stop()
    assert _session_state(suspension.server) == "stopped"
