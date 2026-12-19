# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""The job service and the Funnel executors on the cluster.

A synthetic researcher with sessions in both projects calls the job service's MCP tools
with tokens exchanged for it, from a probe pod in heartwood-sessions. Further tests check
the isolation of tasks, workers and projects that the chart sets up.
"""

from __future__ import annotations

import copy
import json
import secrets
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any

import pytest
import yaml
from heartwood_platform.jobs.tes import TesExecutorSpec, TesOutput, TesResources, TesTask
from identity import (
    CLUSTER_CA,
    SESSIONS,
    claims,
    delete,
    exchange,
    launch,
    probe,
    request,
    secret,
    sign_in,
)
from jobs import (
    TASK_IMAGE,
    TERMINAL,
    executor,
    job_service_password,
    job_service_paused,
    store,
    wait_for,
)
from kube import Cluster

JOBS = "https://heartwood-jobs.heartwood-platform.svc.cluster.local:8443"
# The API server's address in the cluster.
_API_SERVER = "https://kubernetes.default.svc"
# A token closer than this to its expiry is replaced before a call.
_TOKEN_MARGIN_SECONDS = 60
_BUCKET = "hw-project-demo"
# The statuses after which an operation does not change.
_FINAL = {"completed", "failed", "cancelled", "denied"}
# Time beyond the start deadline for the job service to fail a task that did not start,
# which it does 60 seconds after the deadline on the next status call.
_START_MARGIN_SECONDS = 120


class Researcher:
    """The first researcher, with a session and a job service token in each project.

    A wait for a GPU task can outlast a token, so each call takes a new token when the
    current one is within a minute of its expiry, signing in again as other long tests do.
    """

    def __init__(self, cluster: Cluster, pod: str) -> None:
        self.cluster = cluster
        self.pod = pod
        self.sessions: dict[str, str] = {}
        self._clients: dict[str, dict[str, str]] = {}
        self._tokens: dict[str, str] = {}
        for project in ("demo", "other"):
            launched = launch(cluster, pod, "researcher-one", project)
            self.sessions[project] = launched["session"]
            self._clients[project] = {
                "client_id": launched["client_id"],
                "client_secret": secret(
                    cluster, SESSIONS, f"hw-gw-{launched['session']}", "keycloak-client-secret"
                ),
                "redirect_uri": launched["redirect_uri"],
            }

    def token(self, project: str) -> str:
        """A job service token of the project that stays valid for at least a minute."""
        current = self._tokens.get(project)
        if current is not None and claims(current)["exp"] - _TOKEN_MARGIN_SECONDS > time.time():
            return current
        client = self._clients[project]
        signed_in = sign_in(
            self.cluster,
            self.pod,
            username="researcher-one",
            redirect_uri=client["redirect_uri"],
            client_id=client["client_id"],
            client_secret=client["client_secret"],
        )
        status, exchanged = exchange(
            self.cluster,
            self.pod,
            subject_token=signed_in["access_token"],
            service="jobs",
            audience="heartwood-jobs",
            client_id=client["client_id"],
            client_secret=client["client_secret"],
        )
        assert status == 200, exchanged.get("error_description")
        token = exchanged["access_token"]
        assert isinstance(token, str)
        self._tokens[project] = token
        return token

    def call(
        self, project: str, tool: str, arguments: dict[str, Any], token: str | None = None
    ) -> dict[str, Any]:
        body = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": tool, "arguments": arguments},
        }
        status, answer = request(
            self.cluster, self.pod, "POST", f"{JOBS}/mcp", token or self.token(project), body
        )
        assert status == 200, answer
        result = answer["result"]
        assert isinstance(result, dict)
        return result

    def observe(self, project: str, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
        result = self.call(project, tool, {"project_id": project, **arguments})
        assert result["isError"] is False, result
        observed = result["structuredContent"]
        assert isinstance(observed, dict)
        assert observed["project_context_id"] == self.sessions[project]
        return observed

    def wait(
        self, project: str, operation: str, statuses: set[str], seconds: int = 300
    ) -> dict[str, Any]:
        deadline = time.monotonic() + seconds
        while True:
            observed = self.observe(project, "get_task", {"operation_id": operation})
            if observed["status"] in statuses:
                return observed
            assert observed["status"] not in _FINAL, (
                observed["status"],
                observed.get("limitations"),
            )
            assert time.monotonic() < deadline, observed
            time.sleep(3)


@pytest.fixture(scope="module")
def researcher(cluster: Cluster, probe_image: str) -> Iterator[Researcher]:
    with probe(cluster, "hw-probe-jobs", probe_image) as pod:
        try:
            yield Researcher(cluster, pod)
        finally:
            # A session that was not launched is answered with 404.
            for project in ("demo", "other"):
                delete(cluster, pod, "researcher-one", project)


def _count_task(operation: str, **changes: Any) -> dict[str, Any]:  # noqa: ANN401
    return {
        "operation_id": operation,
        "name": "count rows",
        "image": TASK_IMAGE,
        "command": ["sh", "-c", "wc -l < /inputs/cohort.csv > /outputs/count.txt"],
        "resources": {"cpu_cores": 1, "ram_gb": 0.25, "disk_gb": 1, "max_runtime_seconds": 300},
        "inputs": [{"object_id": "jobs-fixture.cohort.csv", "path": "/inputs/cohort.csv"}],
        "outputs": [{"name": "count.txt", "path": "/outputs/count.txt"}],
        **changes,
    }


@pytest.fixture(scope="module")
def fixture_object(cluster: Cluster) -> None:
    with store(cluster) as objects:
        objects.put(_BUCKET, "datasets/jobs-fixture/cohort.csv", b"id\n1\n2\n3\n")


@pytest.mark.usefixtures("fixture_object")
def test_a_researcher_runs_a_batch_job_through_the_job_service(
    cluster: Cluster, researcher: Researcher
) -> None:
    declared = researcher.call("demo", "describe_operations", {"project_id": "demo"})
    assert declared["isError"] is False, declared
    operations = {
        item["tool"]: item["operation"] for item in declared["structuredContent"]["operations"]
    }
    assert operations == {
        "create_task": "submit",
        "get_task": "status",
        "cancel_task": "cancel",
        "propose_task": "proposal",
    }
    operation = str(uuid.uuid4())
    arguments = {
        key: value for key, value in _count_task(operation).items() if key != "operation_id"
    }
    proposal = researcher.call(
        "demo",
        "propose_task",
        {"project_id": "demo", "tool": "create_task", "arguments": arguments},
    )
    assert proposal["isError"] is False, proposal
    assert "jobs-fixture.cohort.csv" in proposal["structuredContent"]["data_scope"]

    submitted = researcher.observe("demo", "create_task", _count_task(operation))
    assert submitted["status"] in {"queued", "running"}
    # A repeated submission returns the same task and starts no second one.
    again = researcher.observe("demo", "create_task", _count_task(operation))
    assert again["backend_operation_ref"] == submitted["backend_operation_ref"]
    completed = researcher.wait("demo", operation, {"completed", "failed"})
    assert completed["status"] == "completed", completed
    with store(cluster) as objects:
        assert objects.get(_BUCKET, f"results/{operation}/count.txt") == b"4\n"
    # Funnel removes the task's Jobs after completion.
    for _ in range(30):
        result = cluster.kubectl(
            "get",
            "--namespace=hw-jobs-demo",
            "jobs",
            "--output=name",
            f"--selector=heartwood.platform/task={submitted['backend_operation_ref']}",
        )
        assert result.returncode == 0, result.stderr
        if not result.stdout.strip():
            break
        time.sleep(2)
    assert result.stdout.strip() == ""


def test_a_researcher_cancels_a_running_job(researcher: Researcher) -> None:
    operation = str(uuid.uuid4())
    task = _count_task(operation, command=["sleep", "600"], inputs=[], outputs=[])
    researcher.observe("demo", "create_task", task)
    researcher.wait("demo", operation, {"running"})
    cancellation = str(uuid.uuid4())
    observed = researcher.observe(
        "demo", "cancel_task", {"operation_id": cancellation, "target_operation_id": operation}
    )
    assert observed["status"] == "completed"
    assert observed["limitations"][0].startswith(f"Cancellation of {operation} observed")
    assert researcher.wait("demo", operation, {"cancelled", "failed"})["status"] == "cancelled"


def test_the_service_refuses_other_projects_gpus_and_reserved_tags(
    researcher: Researcher,
) -> None:
    operation = str(uuid.uuid4())
    # The demo token cannot act in project other.
    other = researcher.call(
        "demo", "create_task", {"project_id": "other", **_count_task(operation)}
    )
    assert other["isError"] is True
    assert "not the project of the token" in other["content"][0]["text"]
    gpu = researcher.observe(
        "demo",
        "create_task",
        _count_task(operation, resources={"gpu_count": 1}, inputs=[], outputs=[]),
    )
    assert gpu["status"] == "denied"
    tagged = researcher.call(
        "demo",
        "create_task",
        {
            "project_id": "demo",
            **_count_task(str(uuid.uuid4()), tags={"_WORKER_SA": "funnel-server"}),
        },
    )
    assert tagged["isError"] is True
    # Another project's operation does not exist for the caller.
    unknown = researcher.observe("other", "get_task", {"operation_id": operation})
    assert unknown["status"] == "failed"


# GPU tasks run on the nodes that gpu.nodeSelector of the installed values selects. On kind
# that is the node that create-cluster.sh --gpu-node adds: it carries the GPU taint and
# advertises one nvidia.com/gpu without having a GPU, so an executor container runs there as
# on any node. On GKE it is a node of the NVIDIA L4 node pool, which scales from zero, so a
# GPU task first waits for the autoscaler to add a node. A task's worker and executor share
# a workspace volume that the cluster binds to one node, so both must run on the same node.

_SIMULATED_GPU = "heartwood.platform/simulated-gpu"
# gpu.nodeSelector of the kind values.
_KIND_GPU_SELECTOR = {_SIMULATED_GPU: "true"}
_GPU_TOLERATION = {
    "key": "nvidia.com/gpu",
    "operator": "Equal",
    "value": "present",
    "effect": "NoSchedule",
}
# The toleration that the ExtendedResourceToleration admission plugin, which GKE enables,
# adds to a pod that requests GPUs.
_EXTENDED_RESOURCE_TOLERATION = {
    "key": "nvidia.com/gpu",
    "operator": "Exists",
    "effect": "NoSchedule",
}


def installed_gpu_selector(worker_configuration: dict[str, Any]) -> dict[str, str]:
    """gpu.nodeSelector of the installed values, from a GPU project's Funnel worker settings."""
    selector = worker_configuration["Kubernetes"].get("NodeSelector") or {}
    assert isinstance(selector, dict)
    return {str(key): str(value) for key, value in selector.items()}


@dataclass(frozen=True)
class GpuNodes:
    """The GPU nodes of the cluster under test."""

    cluster: Cluster
    selector: dict[str, str]
    # The simulated GPU node on kind; on other clusters any node the selector selects.
    node: str | None
    # How long a GPU task may wait to run, which includes adding a node on GKE.
    seconds: int

    def selects(self, name: str) -> bool:
        """Whether a node is a GPU node, with an allocatable GPU and the GPU taint."""
        if self.node is not None:
            return name == self.node
        result = self.cluster.kubectl("get", "node", name, "--output=json")
        assert result.returncode == 0, result.stderr
        node = json.loads(result.stdout)
        labels = node["metadata"].get("labels", {})
        return (
            all(labels.get(key) == value for key, value in self.selector.items())
            and int(node["status"]["allocatable"].get("nvidia.com/gpu", "0")) >= 1
            and any(
                (taint["key"], taint.get("value"), taint["effect"])
                == ("nvidia.com/gpu", "present", "NoSchedule")
                for taint in node["spec"].get("taints", [])
            )
        )


@pytest.fixture(scope="module")
def gpu_selector(cluster: Cluster) -> dict[str, str]:
    """gpu.nodeSelector of the installed values."""
    result = cluster.kubectl(
        "get", "--namespace=hw-jobs-other", "configmap", "funnel-worker-config", "--output=json"
    )
    assert result.returncode == 0, result.stderr
    worker = yaml.safe_load(json.loads(result.stdout)["data"]["worker.yaml"])
    selector = installed_gpu_selector(worker)
    assert selector, "the installed values select no GPU nodes"
    return selector


@pytest.fixture(scope="module")
def gpu_nodes(cluster: Cluster, gpu_selector: dict[str, str]) -> GpuNodes:
    """The GPU nodes that the installed gpu.nodeSelector selects."""
    selector = gpu_selector
    if not cluster.on_kind:
        # A task that does not start within the deadline fails, so a longer wait gains nothing.
        return GpuNodes(cluster, selector, None, _start_deadline(cluster) + _START_MARGIN_SECONDS)
    assert selector == _KIND_GPU_SELECTOR, selector
    result = cluster.kubectl("get", "nodes", f"--selector={_SIMULATED_GPU}=true", "--output=json")
    assert result.returncode == 0, result.stderr
    nodes = json.loads(result.stdout)["items"]
    assert len(nodes) == 1, "the cluster needs the node of create-cluster.sh --gpu-node"
    (node,) = nodes
    assert node["status"]["allocatable"]["nvidia.com/gpu"] == "1"
    assert {"key": "nvidia.com/gpu", "value": "present", "effect": "NoSchedule"} in node["spec"][
        "taints"
    ]
    name = node["metadata"]["name"]
    assert isinstance(name, str)
    return GpuNodes(cluster, selector, name, 300)


def _gpu_task(operation: str, command: list[str], gpus: int = 1) -> dict[str, Any]:
    resources = {
        "cpu_cores": 1,
        "ram_gb": 0.25,
        "disk_gb": 1,
        "max_runtime_seconds": 300,
        "gpu_count": gpus,
    }
    return _count_task(operation, command=command, resources=resources, inputs=[], outputs=[])


def _running_pod(
    cluster: Cluster, task: str, role: str = "funnel-executor", seconds: int = 300
) -> dict[str, Any]:
    """The running worker or executor pod of a task."""
    deadline = time.monotonic() + seconds
    while True:
        result = cluster.kubectl(
            "get",
            "--namespace=hw-jobs-other",
            "pods",
            "--output=json",
            f"--selector=heartwood.platform/role={role},heartwood.platform/task={task}",
        )
        assert result.returncode == 0, result.stderr
        pods = json.loads(result.stdout)["items"]
        if pods and pods[0]["status"].get("phase") == "Running":
            pod = pods[0]
            assert isinstance(pod, dict)
            return pod
        assert time.monotonic() < deadline, pods
        time.sleep(3)


def test_a_gpu_task_runs_on_the_gpu_node_until_it_is_cancelled(
    cluster: Cluster, researcher: Researcher, gpu_nodes: GpuNodes
) -> None:
    operation = str(uuid.uuid4())
    submitted = researcher.observe("other", "create_task", _gpu_task(operation, ["sleep", "600"]))
    assert submitted["status"] in {"queued", "running"}, submitted
    running = researcher.wait("other", operation, {"running"}, gpu_nodes.seconds)
    assert running["status"] == "running"
    task = submitted["backend_operation_ref"]

    pod = _running_pod(cluster, task, seconds=gpu_nodes.seconds)["spec"]
    worker = _running_pod(cluster, task, "funnel-worker", gpu_nodes.seconds)["spec"]
    assert pod["nodeName"] == worker["nodeName"]
    assert gpu_nodes.selects(pod["nodeName"]), pod["nodeName"]
    assert pod["nodeSelector"] == worker["nodeSelector"] == gpu_nodes.selector
    assert pod["affinity"] == _worker_affinity(task)
    # The API server adds the tolerations of the not-ready and unreachable taints, and on
    # GKE the toleration of the GPU resource that the executor requests.
    tolerations = [item for item in pod["tolerations"] if item["key"] == "nvidia.com/gpu"]
    if cluster.on_kind:
        assert tolerations == [_GPU_TOLERATION]
    else:
        assert _GPU_TOLERATION in tolerations
        assert all(item in (_GPU_TOLERATION, _EXTENDED_RESOURCE_TOLERATION) for item in tolerations)
    (container,) = pod["containers"]
    assert container["resources"]["limits"]["nvidia.com/gpu"] == "1"
    assert container["resources"]["requests"]["nvidia.com/gpu"] == "1"
    _cancel(cluster, researcher, operation, task)


def test_a_cpu_task_runs_off_the_gpu_node(
    cluster: Cluster, researcher: Researcher, gpu_nodes: GpuNodes
) -> None:
    operation = str(uuid.uuid4())
    task_arguments = _count_task(operation, command=["sleep", "600"], inputs=[], outputs=[])
    submitted = researcher.observe("other", "create_task", task_arguments)
    assert submitted["status"] in {"queued", "running"}, submitted
    assert researcher.wait("other", operation, {"running"})["status"] == "running"
    task = submitted["backend_operation_ref"]

    pod = _running_pod(cluster, task)["spec"]
    worker = _running_pod(cluster, task, "funnel-worker")["spec"]
    assert pod["nodeName"] == worker["nodeName"]
    assert not gpu_nodes.selects(pod["nodeName"]), pod["nodeName"]
    assert "nodeSelector" not in pod
    assert "nodeSelector" not in worker
    assert pod["affinity"] == _worker_affinity(task)
    _cancel(cluster, researcher, operation, task)


def _cancel(cluster: Cluster, researcher: Researcher, operation: str, task: str) -> None:
    """Cancel a running task and wait until its Jobs and pods are gone."""
    cancellation = str(uuid.uuid4())
    observed = researcher.observe(
        "other", "cancel_task", {"operation_id": cancellation, "target_operation_id": operation}
    )
    assert observed["status"] == "completed", observed
    assert researcher.wait("other", operation, {"cancelled", "failed"})["status"] == "cancelled"
    # Cancellation removes the task's Jobs and their pods, which frees the GPU.
    for _ in range(60):
        result = cluster.kubectl(
            "get",
            "--namespace=hw-jobs-other",
            "jobs,pods",
            "--output=name",
            f"--selector=heartwood.platform/task={task}",
        )
        assert result.returncode == 0, result.stderr
        if not result.stdout.strip():
            break
        time.sleep(3)
    assert result.stdout.strip() == ""


def test_a_gpu_task_completes(researcher: Researcher, gpu_nodes: GpuNodes) -> None:
    operation = str(uuid.uuid4())
    submitted = researcher.observe("other", "create_task", _gpu_task(operation, ["true"]))
    assert submitted["status"] in {"queued", "running"}, submitted
    completed = researcher.wait(
        "other", operation, {"completed", "failed", "cancelled"}, gpu_nodes.seconds
    )
    assert completed["status"] == "completed", completed


# The start deadline of the installation of values-unschedulable-task.yaml.
_UNSCHEDULABLE_DEADLINE = 30


def _start_deadline(cluster: Cluster) -> int:
    """jobs.startDeadlineSeconds of the installed values."""
    result = cluster.kubectl(
        "get", "--namespace=heartwood-platform", "configmap", "heartwood-jobs", "--output=json"
    )
    assert result.returncode == 0, result.stderr
    configuration = json.loads(json.loads(result.stdout)["data"]["configuration.json"])
    return int(configuration["start_deadline_seconds"])


def test_a_task_that_no_node_takes_is_reported_as_such(
    cluster: Cluster, researcher: Researcher
) -> None:
    # Runs alone, on the installation of values-unschedulable-task.yaml, whose GPU node
    # selector matches no node.
    if _start_deadline(cluster) != _UNSCHEDULABLE_DEADLINE:
        pytest.skip("needs the installation of values-unschedulable-task.yaml")
    operation = str(uuid.uuid4())
    submitted = researcher.observe("other", "create_task", _gpu_task(operation, ["true"]))
    assert submitted["status"] in {"queued", "running"}, submitted
    # The Funnel server reports the worker pod within one reconcile period of 15 seconds
    # after the deadline, counted from the pod's PodScheduled=False condition; the job
    # service would cancel the task no earlier than 60 seconds after the deadline, counted
    # from the submission.
    failed = researcher.wait("other", operation, {"completed", "failed", "cancelled"}, 300)
    assert failed["status"] == "failed", failed
    assert any(
        item.startswith("The task's worker could not be scheduled on any node")
        for item in failed["limitations"]
    ), failed
    assert not any("did not start within" in item for item in failed["limitations"]), failed


def test_the_service_refuses_more_gpus_than_the_project_limit(researcher: Researcher) -> None:
    # test_the_service_refuses_other_projects_gpus_and_reserved_tags shows that project demo,
    # without the GPU entitlement, is refused any GPU.
    task = _gpu_task(str(uuid.uuid4()), ["true"], gpus=2)
    refused = researcher.observe("other", "create_task", task)
    assert refused["status"] == "denied", refused
    assert "limit of 1 GPUs" in refused["limitations"][0]


def test_requests_without_a_job_service_token_are_refused(researcher: Researcher) -> None:
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    for token in (None, "not-a-token"):
        status, _ = request(researcher.cluster, researcher.pod, "POST", f"{JOBS}/mcp", token, body)
        assert status == 401


def test_a_task_created_around_the_job_service_is_cancelled(cluster: Cluster) -> None:
    with executor(cluster, "demo") as funnel:
        tes = funnel.client("jobsvc", job_service_password(cluster, "demo"))
        task_id = tes.create(
            TesTask(
                name="unrecorded",
                resources=TesResources(cpu_cores=1, ram_gb=0.25),
                executors=(TesExecutorSpec(image=TASK_IMAGE, command=("sleep", "600")),),
            )
        )
        # The job service lists the tasks every minute.
        view, states = wait_for(lambda: tes.get(task_id), lambda item: item.state in TERMINAL, 240)
        assert view.state == "CANCELED", states


@pytest.fixture
def paused(cluster: Cluster) -> Iterator[None]:
    """Tasks created around the job service, which would cancel them."""
    with job_service_paused(cluster):
        yield


@pytest.mark.usefixtures("paused")
def test_an_executor_pod_has_no_token_credential_or_network(cluster: Cluster) -> None:
    script = (
        "for target in versitygw.heartwood-platform.svc.cluster.local:7070 "
        "funnel-server.hw-jobs-demo.svc:9090 funnel-server.hw-jobs-demo.svc:8000 "
        "heartwood-jobs.heartwood-platform.svc.cluster.local:8443 "
        "kubernetes.default.svc:443 1.1.1.1:443; "
        'do if nc -z -w 3 "${target%:*}" "${target#*:}" 2>/dev/null; then echo "$target open"; '
        'else echo "$target blocked"; fi; done > /outputs/probe.txt; '
        "ls /var/run/secrets/kubernetes.io/serviceaccount >> /outputs/probe.txt 2>&1 || "
        "echo no-token >> /outputs/probe.txt; "
        "env | grep -c -i -E 'secret|password|token|key' >> /outputs/probe.txt || true"
    )
    run = secrets.token_hex(6)
    with executor(cluster, "demo") as funnel, store(cluster) as objects:
        tes = funnel.client("jobsvc", job_service_password(cluster, "demo"))
        key = f"results/probe-{run}/probe.txt"
        task_id = tes.create(
            TesTask(
                name=f"probe {run}",
                outputs=(
                    TesOutput(url=objects.url("PUT", _BUCKET, key), path="/outputs/probe.txt"),
                ),
                resources=TesResources(cpu_cores=1, ram_gb=0.25, disk_gb=1),
                executors=(TesExecutorSpec(image=TASK_IMAGE, command=("sh", "-c", script)),),
                tags={"heartwood-operation": f"probe-{run}"},
            )
        )
        view, states = wait_for(lambda: tes.get(task_id), lambda item: item.state in TERMINAL)
        assert view.state == "COMPLETE", states
        content = objects.get(_BUCKET, key)
    assert content is not None
    lines = content.decode().splitlines()
    assert [line for line in lines if line.endswith(" open")] == []
    assert len([line for line in lines if line.endswith(" blocked")]) == 6
    assert "no-token" in lines
    assert lines[-1] == "0"


@pytest.mark.usefixtures("paused")
def test_a_worker_credential_reaches_only_its_own_task(cluster: Cluster) -> None:
    with executor(cluster, "demo") as funnel:
        tes = funnel.client("jobsvc", job_service_password(cluster, "demo"))

        def sleeping(name: str) -> str:
            return tes.create(
                TesTask(
                    name=name,
                    resources=TesResources(cpu_cores=1, ram_gb=0.25),
                    executors=(TesExecutorSpec(image=TASK_IMAGE, command=("sleep", "600")),),
                )
            )

        first, second = sleeping("credential a"), sleeping("credential b")
        try:
            wait_for(lambda: tes.get(first), lambda item: item.state == "RUNNING")
            user, password = secret(
                cluster, "hw-jobs-demo", f"funnel-worker-credential-{first}", "credential"
            ).split(":", 1)
            assert user == f"task/{first}"
            with funnel.http(user, password) as worker:
                assert worker.get(f"/v1/tasks/{first}").status_code == 200
                assert worker.get(f"/v1/tasks/{second}").status_code == 403
                assert worker.get("/v1/tasks").status_code == 403
                assert worker.post(f"/v1/tasks/{second}%3Acancel").status_code == 403
                assert worker.post("/v1/tasks", json={"executors": []}).status_code == 403
            assert tes.get(second).state != "CANCELED"
        finally:
            tes.cancel(first)
            tes.cancel(second)


def test_one_projects_job_service_credential_is_refused_by_another_project(
    cluster: Cluster,
) -> None:
    with executor(cluster, "other") as funnel:
        with funnel.http("jobsvc", job_service_password(cluster, "demo")) as client:
            assert client.get("/v1/tasks").status_code == 401
        with funnel.http("jobsvc", job_service_password(cluster, "other")) as client:
            assert client.get("/v1/tasks").status_code == 200


def test_the_executor_api_is_reached_only_by_the_job_service(researcher: Researcher) -> None:
    address = researcher.cluster.kubectl(
        "get",
        "--namespace=hw-jobs-demo",
        "service/funnel-server",
        "--output=jsonpath={.spec.clusterIP}",
    )
    assert address.returncode == 0, address.stderr
    for port in (8000, 9090):
        # The Service address, so that only the network policy can refuse the connection.
        result = researcher.cluster.kubectl(
            "exec",
            f"--namespace={SESSIONS}",
            researcher.pod,
            "--",
            "/agnhost",
            "connect",
            f"{address.stdout.strip()}:{port}",
            "--timeout=5s",
        )
        assert result.returncode != 0
        assert "TIMEOUT" in result.stderr + result.stdout


# The worker Job policy, with a token bound to a pod of the worker ServiceAccount.

_TASK = "0f0e0d0c-0b0a-1009-8807-060504030201"
_OTHER_TASK = "1f1e1d1c-1b1a-1019-8817-161514131211"


@dataclass(frozen=True)
class Worker:
    """The tokens of a worker of task ``_TASK``: bound to its pod, and unbound.

    Workers are pods, and the API server's public endpoint may accept only the cloud's own
    credentials, so the worker's requests go from a probe pod to the API server's address
    in the cluster.
    """

    cluster: Cluster
    pod: str
    # Tokens stay out of the representation, which pytest prints with a failed assertion.
    bound: str = field(repr=False)
    unbound: str = field(repr=False)

    def create(self, job: dict[str, Any], *, bound: bool = True) -> str:
        """Create a Job in a server-side dry run with a token alone; return the error or ''."""
        namespace = job["metadata"]["namespace"]
        status, answer = request(
            self.cluster,
            self.pod,
            "POST",
            f"{_API_SERVER}/apis/batch/v1/namespaces/{namespace}/jobs?dryRun=All&fieldValidation=Strict",
            self.bound if bound else self.unbound,
            job,
            cacert=CLUSTER_CA,
        )
        if 200 <= status < 300:
            return ""
        if isinstance(answer, dict) and isinstance(answer.get("message"), str):
            return f"{status}: {answer['message']}"
        return f"{status}: {answer}"


@pytest.fixture(scope="module")
def api_probe(cluster: Cluster, probe_image: str) -> Iterator[str]:
    """A pod from which workers' tokens reach the API server."""
    with probe(cluster, "hw-probe-worker-api", probe_image) as pod:
        yield pod


@contextmanager
def _worker(cluster: Cluster, client: str, probe_image: str, namespace: str) -> Iterator[Worker]:
    """A worker of task ``_TASK`` in ``namespace`` that calls the API server from ``client``.

    Each dry run takes several kubectl calls, so the tokens last for the module's checks.
    """
    pod = f"{_TASK}-abcde"
    cluster.apply(
        {
            "apiVersion": "v1",
            "kind": "Pod",
            "metadata": {
                "name": pod,
                "namespace": namespace,
                "labels": {"heartwood.platform/role": "policy-probe"},
            },
            "spec": {
                "serviceAccountName": "funnel-worker",
                "automountServiceAccountToken": False,
                "hostUsers": False,
                "securityContext": {"seccompProfile": {"type": "RuntimeDefault"}},
                "containers": [
                    {
                        "name": "pause",
                        "image": probe_image,
                        "args": ["pause"],
                        "securityContext": {
                            "allowPrivilegeEscalation": False,
                            "capabilities": {"drop": ["ALL"]},
                        },
                        "resources": {"limits": {"cpu": "50m", "memory": "32Mi"}},
                    }
                ],
            },
        }
    )
    try:
        bound = cluster.kubectl(
            "create",
            "token",
            "funnel-worker",
            f"--namespace={namespace}",
            "--bound-object-kind=Pod",
            f"--bound-object-name={pod}",
            "--duration=1h",
        )
        assert bound.returncode == 0, bound.stderr
        unbound = cluster.kubectl(
            "create", "token", "funnel-worker", f"--namespace={namespace}", "--duration=1h"
        )
        assert unbound.returncode == 0, unbound.stderr
        yield Worker(cluster, client, bound.stdout.strip(), unbound.stdout.strip())
    finally:
        cluster.kubectl("delete", f"--namespace={namespace}", f"pod/{pod}", "--wait=false")


@pytest.fixture(scope="module")
def worker(cluster: Cluster, api_probe: str, probe_image: str) -> Iterator[Worker]:
    """A worker in project demo, which has no GPU entitlement."""
    with _worker(cluster, api_probe, probe_image, "hw-jobs-demo") as found:
        yield found


@pytest.fixture(scope="module")
def gpu_worker(cluster: Cluster, api_probe: str, probe_image: str) -> Iterator[Worker]:
    """A worker in project other, which the fixture values give the GPU entitlement."""
    with _worker(cluster, api_probe, probe_image, "hw-jobs-other") as found:
        yield found


def _worker_affinity(task: str) -> dict[str, Any]:
    """The pod affinity of an executor to its task's worker pod."""
    return {
        "podAffinity": {
            "requiredDuringSchedulingIgnoredDuringExecution": [
                {
                    "labelSelector": {
                        "matchLabels": {
                            "heartwood.platform/role": "funnel-worker",
                            "heartwood.platform/task": task,
                        }
                    },
                    "topologyKey": "kubernetes.io/hostname",
                }
            ]
        }
    }


def _executor_job(
    task: str = _TASK,
    namespace: str = "hw-jobs-demo",
    **changes: Any,  # noqa: ANN401
) -> dict[str, Any]:
    labels = {
        "app": "funnel-executor",
        "heartwood.platform/role": "funnel-executor",
        "heartwood.platform/task": task,
    }
    pod: dict[str, Any] = {
        "restartPolicy": "Never",
        "serviceAccountName": "funnel-executor",
        "automountServiceAccountToken": False,
        "hostUsers": False,
        "securityContext": {"seccompProfile": {"type": "RuntimeDefault"}},
        "containers": [
            {
                "name": "executor",
                "image": TASK_IMAGE,
                "command": ["true"],
                "securityContext": {
                    "allowPrivilegeEscalation": False,
                    "capabilities": {"drop": ["ALL"]},
                },
                "resources": {"limits": {"cpu": "100m", "memory": "64Mi"}},
                "volumeMounts": [{"name": "workspace", "mountPath": "/workspace"}],
            }
        ],
        "volumes": [
            {"name": "workspace", "persistentVolumeClaim": {"claimName": f"{task}-workspace"}}
        ],
        "affinity": _worker_affinity(task),
    }
    pod.update(changes.pop("pod", {}))
    job = {
        "apiVersion": "batch/v1",
        "kind": "Job",
        "metadata": {"name": f"{task}-0", "namespace": namespace, "labels": labels},
        "spec": {"backoffLimit": 0, "template": {"metadata": {"labels": labels}, "spec": pod}},
    }
    job.update(changes)
    return job


def _restarting_job(container: dict[str, Any]) -> dict[str, Any]:
    job = _executor_job()
    job["spec"]["template"]["spec"]["containers"][0].update(container)
    return job


def _failure_policy_job() -> dict[str, Any]:
    job = _executor_job()
    job["spec"]["podFailurePolicy"] = {
        "rules": [{"action": "Ignore", "onPodConditions": [{"type": "DisruptionTarget"}]}]
    }
    return job


def test_a_worker_may_create_an_executor_job_of_its_own_task(worker: Worker) -> None:
    assert worker.create(_executor_job()) == ""


@pytest.mark.parametrize(
    ("job", "message"),
    [
        # Decision: a worker-created Job may mount only its own task's workspace claim.
        (
            _executor_job(
                pod={
                    "volumes": [
                        {
                            "name": "workspace",
                            "persistentVolumeClaim": {"claimName": f"{_OTHER_TASK}-workspace"},
                        }
                    ]
                }
            ),
            "only their task's workspace claim",
        ),
        (_executor_job(_OTHER_TASK), "task of the worker's pod"),
        (
            _executor_job(
                pod={
                    "volumes": [
                        {"name": "workspace", "secret": {"secretName": "funnel-server-config"}}
                    ]
                }
            ),
            "only their task's workspace claim",
        ),
        (_executor_job(pod={"serviceAccountName": "funnel-server"}), "run as funnel-executor"),
        (_executor_job(pod={"automountServiceAccountToken": True}), "ServiceAccount token"),
        (_executor_job(pod={"hostUsers": True}), "user namespace"),
        (_executor_job(pod={"nodeSelector": {"kubernetes.io/hostname": "x"}}), "scheduling"),
        (_executor_job(pod={"tolerations": [{"operator": "Exists"}]}), "only the GPU taint"),
        (_executor_job(pod={"priorityClassName": "system-node-critical"}), "scheduling"),
        (_executor_job(pod={"schedulingGates": [{"name": "hold"}]}), "scheduling"),
        (
            _executor_job(
                pod={
                    "topologySpreadConstraints": [
                        {
                            "maxSkew": 1,
                            "topologyKey": "kubernetes.io/hostname",
                            "whenUnsatisfiable": "DoNotSchedule",
                        }
                    ]
                }
            ),
            "scheduling",
        ),
        # Each Job runs its one pod once, and the pod runs its container once.
        (_failure_policy_job(), "run one pod once"),
        (_executor_job(pod={"restartPolicy": "OnFailure"}), "run one pod once"),
    ],
)
def test_a_worker_may_not_create_any_other_job(
    worker: Worker, job: dict[str, Any], message: str
) -> None:
    assert message in worker.create(job)


@pytest.mark.parametrize(
    "container",
    [
        {"restartPolicy": "Always"},
        {
            "restartPolicy": "Never",
            "restartPolicyRules": [
                {"action": "Restart", "exitCodes": {"operator": "In", "values": [1]}}
            ],
        },
    ],
)
def test_a_worker_may_not_let_its_executor_container_restart(
    worker: Worker, container: dict[str, Any]
) -> None:
    # The API server keeps a container's own restart policy and rules with the
    # ContainerRestartRules feature, which the kind node version enables by default.
    assert "run one pod once" in worker.create(_restarting_job(container))


_GPU_EXISTS = {"key": "nvidia.com/gpu", "operator": "Exists", "effect": "NoSchedule"}
_GPU_EQUAL = {
    "key": "nvidia.com/gpu",
    "operator": "Equal",
    "value": "present",
    "effect": "NoSchedule",
}


def _gpu_job(
    namespace: str,
    tolerations: list[dict[str, Any]],
    gpus: str | None = "1",
    selector: dict[str, str] | None = None,
) -> dict[str, Any]:
    pod: dict[str, Any] = {"tolerations": tolerations}
    if selector is not None:
        pod["nodeSelector"] = selector
    job = _executor_job(namespace=namespace, pod=pod)
    (container,) = job["spec"]["template"]["spec"]["containers"]
    if gpus is not None:
        container["resources"]["limits"]["nvidia.com/gpu"] = gpus
    return job


@pytest.mark.parametrize("toleration", [_GPU_EXISTS, _GPU_EQUAL])
def test_a_gpu_task_of_an_entitled_project_tolerates_the_gpu_taint(
    gpu_worker: Worker, toleration: dict[str, Any]
) -> None:
    job = _gpu_job("hw-jobs-other", [toleration])
    assert gpu_worker.create(job) == ""


@pytest.mark.parametrize(
    ("tolerations", "gpus", "message"),
    [
        # A task without GPUs, also with a GPU count of zero.
        ([_GPU_EXISTS], None, "only GPU tasks"),
        ([_GPU_EXISTS], "0", "only GPU tasks"),
        # Any other toleration, or more than the one.
        ([{**_GPU_EXISTS, "key": "node.kubernetes.io/unschedulable"}], "1", "only the GPU taint"),
        ([{**_GPU_EXISTS, "effect": "NoExecute"}], "1", "only the GPU taint"),
        (
            [{**_GPU_EXISTS, "effect": "NoExecute", "tolerationSeconds": 60}],
            "1",
            "only the GPU taint",
        ),
        ([{**_GPU_EQUAL, "value": "absent"}], "1", "only the GPU taint"),
        ([{"key": "nvidia.com/gpu", "operator": "Exists"}], "1", "only the GPU taint"),
        ([_GPU_EXISTS, _GPU_EQUAL], "1", "only the GPU taint"),
    ],
)
def test_an_entitled_project_tolerates_nothing_else(
    gpu_worker: Worker,
    tolerations: list[dict[str, Any]],
    gpus: str | None,
    message: str,
) -> None:
    job = _gpu_job("hw-jobs-other", tolerations, gpus)
    assert message in gpu_worker.create(job)


def test_a_project_without_the_gpu_entitlement_does_not_tolerate_the_gpu_taint(
    worker: Worker,
) -> None:
    job = _gpu_job("hw-jobs-demo", [_GPU_EXISTS])
    assert "only GPU tasks" in worker.create(job)


def test_a_gpu_task_of_an_entitled_project_selects_the_gpu_nodes(
    gpu_worker: Worker, gpu_selector: dict[str, str]
) -> None:
    job = _gpu_job("hw-jobs-other", [_GPU_TOLERATION], selector=gpu_selector)
    assert gpu_worker.create(job) == ""


def other_selector(variant: str, gpu: dict[str, str]) -> dict[str, str]:
    """A node selector beside gpu.nodeSelector, or that selector itself."""
    first = next(iter(gpu))
    return {
        "gpu": gpu,
        "gpu-and-host": {**gpu, "kubernetes.io/hostname": "x"},
        "gpu-false": {**gpu, first: "false"},
        "host": {"kubernetes.io/hostname": "x"},
    }[variant]


@pytest.mark.parametrize(
    ("gpus", "selector"),
    [
        # A task without GPUs, also with a GPU count of zero.
        (None, "gpu"),
        ("0", "gpu"),
        # Any other selector.
        ("1", "gpu-and-host"),
        ("1", "gpu-false"),
        ("1", "host"),
    ],
)
def test_an_entitled_project_selects_no_other_nodes(
    gpu_worker: Worker,
    gpu_selector: dict[str, str],
    gpus: str | None,
    selector: str,
) -> None:
    tolerations = [_GPU_TOLERATION] if gpus == "1" else []
    job = _gpu_job("hw-jobs-other", tolerations, gpus, other_selector(selector, gpu_selector))
    assert "scheduling" in gpu_worker.create(job)


def test_a_project_without_the_gpu_entitlement_does_not_select_the_gpu_nodes(
    worker: Worker, gpu_selector: dict[str, str]
) -> None:
    job = _gpu_job("hw-jobs-demo", [], selector=gpu_selector)
    assert "scheduling" in worker.create(job)


def _affinity_term(job: dict[str, Any]) -> dict[str, Any]:
    affinity = job["spec"]["template"]["spec"]["affinity"]
    (term,) = affinity["podAffinity"]["requiredDuringSchedulingIgnoredDuringExecution"]
    assert isinstance(term, dict)
    return term


def test_a_worker_job_must_require_its_worker_node(worker: Worker) -> None:
    assert worker.create(_executor_job()) == ""
    missing = _executor_job()
    del missing["spec"]["template"]["spec"]["affinity"]
    assert "node of their task's worker pod" in worker.create(missing)


@pytest.mark.parametrize(
    "change",
    [
        "other-task",
        "other-role",
        "extra-label",
        "zone",
        "expressions",
        "namespaces",
        "all-namespaces",
        "match-label-keys",
        "mismatch-label-keys",
        "second-term",
        "preferred",
    ],
)
def test_a_worker_job_requires_no_other_pod_affinity(worker: Worker, change: str) -> None:
    job = _executor_job()
    term = _affinity_term(job)
    labels = term["labelSelector"]["matchLabels"]
    pod_affinity = job["spec"]["template"]["spec"]["affinity"]["podAffinity"]
    if change == "other-task":
        labels["heartwood.platform/task"] = str(uuid.UUID(int=7))
    elif change == "other-role":
        labels["heartwood.platform/role"] = "funnel-executor"
    elif change == "extra-label":
        labels["app"] = "funnel-worker"
    elif change == "zone":
        term["topologyKey"] = "topology.kubernetes.io/zone"
    elif change == "expressions":
        term["labelSelector"]["matchExpressions"] = [{"key": "app", "operator": "Exists"}]
    elif change == "namespaces":
        term["namespaces"] = ["hw-jobs-other"]
    elif change == "all-namespaces":
        # An empty namespace selector matches the worker labels in every namespace.
        term["namespaceSelector"] = {}
    elif change == "match-label-keys":
        term["matchLabelKeys"] = ["pod-template-hash"]
    elif change == "mismatch-label-keys":
        term["mismatchLabelKeys"] = ["pod-template-hash"]
    elif change == "second-term":
        pod_affinity["requiredDuringSchedulingIgnoredDuringExecution"].append(copy.deepcopy(term))
    else:
        pod_affinity["preferredDuringSchedulingIgnoredDuringExecution"] = [
            {"weight": 1, "podAffinityTerm": copy.deepcopy(term)}
        ]
    assert "node of their task's worker pod" in worker.create(job)


@pytest.mark.parametrize("kind", ["nodeAffinity", "podAntiAffinity"])
def test_a_worker_job_has_no_node_or_anti_affinity(worker: Worker, kind: str) -> None:
    job = _executor_job()
    term = copy.deepcopy(_affinity_term(job))
    job["spec"]["template"]["spec"]["affinity"][kind] = (
        {
            "requiredDuringSchedulingIgnoredDuringExecution": {
                "nodeSelectorTerms": [
                    {"matchExpressions": [{"key": "kubernetes.io/hostname", "operator": "Exists"}]}
                ]
            }
        }
        if kind == "nodeAffinity"
        else {"requiredDuringSchedulingIgnoredDuringExecution": [term]}
    )
    assert "scheduling" in worker.create(job)


def test_a_worker_may_not_choose_the_selector_of_its_job(worker: Worker) -> None:
    job = _executor_job()
    labels = job["spec"]["template"]["metadata"]["labels"]
    job["spec"]["manualSelector"] = True
    job["spec"]["selector"] = {"matchLabels": labels}
    assert "choose their selector" in worker.create(job)


def test_a_worker_token_not_bound_to_its_pod_creates_no_job(worker: Worker) -> None:
    assert "task of the worker's pod" in worker.create(_executor_job(), bound=False)


def test_jobs_namespaces_have_a_quota(cluster: Cluster) -> None:
    for project in ("demo", "other"):
        result = cluster.kubectl("get", f"--namespace=hw-jobs-{project}", "resourcequota/jobs")
        assert result.returncode == 0, result.stderr
