# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""The rights and admission policies of rollout Jobs, as the API server decides them.

The test installs what ``gke_deployment.py deploy --continuous-deployment`` installs for
the deployment function, and removes it afterwards. Requests are sent with server-side
dry run as the function's user, so they pass authorization and admission and change
nothing.
"""

from __future__ import annotations

import copy
import time
from collections.abc import Callable, Iterator
from types import ModuleType
from typing import Any

import pytest
from kube import Cluster
from test_deployment_function import Sigstore, load_function
from test_gke_deployment import gke_deployment

pytestmark = pytest.mark.kind_only(
    "the rollout rights of a GKE deployment are installed for the test and removed after it"
)

_PROJECT = "synthetic-project"
_FUNCTION = f"heartwood-deployment-function@{_PROJECT}.iam.gserviceaccount.com"
_NAMESPACE = "heartwood-deployment"
_REPOSITORY = "ghcr.io/example-owner/heartwood-deployment"
_IMAGE = f"{_REPOSITORY}@sha256:" + "a" * 64
_JOBS = "ValidatingAdmissionPolicy 'heartwood-rollout-jobs'"
_PODS = "ValidatingAdmissionPolicy 'heartwood-rollout-pods'"
_CONNECTIONS = "ValidatingAdmissionPolicy 'heartwood-rollout-connections'"

_NAME = "Only the Job heartwood-rollout runs in this namespace."
_ACCOUNT = "A pod in this namespace runs as the ServiceAccount heartwood-deployer."
_CONTAINER = "A pod in this namespace has one container, of the deployment image by digest"
_VARIABLE = "The container takes only the variables HEARTWOOD_ROLLOUT_RECORD and"
_VOLUMES = "A pod in this namespace mounts only empty directories and the token volume"


@pytest.fixture(scope="module", autouse=True)
def rights(cluster: Cluster) -> Iterator[None]:
    """Install the objects of the namespace of rollout Jobs, and remove them afterwards."""
    deployment = gke_deployment.Deployment(
        gke_deployment.Options(project=_PROJECT), lambda _: None, lambda _: None
    )
    objects = {
        "apiVersion": "v1",
        "kind": "List",
        "items": deployment.deployment_objects(_REPOSITORY),
    }
    existing = cluster.kubectl(
        "get", "namespace", _NAMESPACE, "--ignore-not-found", "--output=name"
    )
    assert existing.stdout.strip() == "", "the cluster already has the rollout rights"
    try:
        applied = cluster.kubectl("apply", "--filename", "-", document=objects)
        assert applied.returncode == 0, applied.stderr
        # The API server enforces a new policy a moment after its creation.
        probe = {
            "apiVersion": "batch/v1",
            "kind": "Job",
            "metadata": {"name": "probe", "namespace": _NAMESPACE},
            "spec": {
                "template": {
                    "spec": {
                        "restartPolicy": "Never",
                        "containers": [{"name": "probe", "image": "registry.invalid/probe"}],
                    }
                }
            },
        }
        for _ in range(30):
            if _JOBS in _create(cluster, probe, actor=None) and _CONNECTIONS in _connect(
                cluster, _NAMESPACE, "portforward?ports=8080"
            ):
                break
            time.sleep(2)
        else:
            pytest.fail("the admission policies of rollouts do not take effect")
        yield
    finally:
        cluster.kubectl(
            "delete", "--ignore-not-found", "--wait=false", "--filename", "-", document=objects
        )


@pytest.fixture
def job(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The Job that the deployment function creates."""
    function: ModuleType = load_function(Sigstore(), monkeypatch)
    created: dict[str, Any] = function.rollout_job("{}", _IMAGE, "b" * 40, "a" * 40)
    return created


def _create(cluster: Cluster, document: dict[str, Any], actor: str | None = _FUNCTION) -> str:
    """Create an object with server-side dry run and return the refusal, or an empty text."""
    result = cluster.kubectl(
        "create", "--dry-run=server", "--filename", "-", actor=actor, document=document
    )
    return "" if result.returncode == 0 else result.stderr


def _container(job: dict[str, Any]) -> dict[str, Any]:
    container: dict[str, Any] = job["spec"]["template"]["spec"]["containers"][0]
    return container


def _pod_spec(job: dict[str, Any]) -> dict[str, Any]:
    spec: dict[str, Any] = job["spec"]["template"]["spec"]
    return spec


_EXEC = {"exec": {"command": ["kubectl", "get", "secrets", "--all-namespaces"]}}
_REFUSED_JOBS: list[tuple[str, Callable[[dict[str, Any]], object], str]] = [
    ("another name", lambda job: job["metadata"].update(name="other"), _NAME),
    ("no account", lambda job: _pod_spec(job).pop("serviceAccountName"), _ACCOUNT),
    ("another account", lambda job: _pod_spec(job).update(serviceAccountName="default"), _ACCOUNT),
    (
        "another image",
        lambda job: _container(job).update(image="registry.k8s.io/pause:3.10"),
        _CONTAINER,
    ),
    (
        "another repository",
        lambda job: _container(job).update(image=f"{_REPOSITORY}-other@sha256:" + "a" * 64),
        _CONTAINER,
    ),
    ("a tag", lambda job: _container(job).update(image=f"{_REPOSITORY}:latest"), _CONTAINER),
    ("a longer digest", lambda job: _container(job).update(image=_IMAGE + "0"), _CONTAINER),
    (
        "a command",
        lambda job: _container(job).update(command=["kubectl", "delete", "namespaces", "--all"]),
        _CONTAINER,
    ),
    ("arguments", lambda job: _container(job).update(args=["remove"]), _CONTAINER),
    (
        "a lifecycle hook",
        lambda job: _container(job).update(lifecycle={"postStart": _EXEC}),
        _CONTAINER,
    ),
    ("a liveness probe", lambda job: _container(job).update(livenessProbe=_EXEC), _CONTAINER),
    ("a readiness probe", lambda job: _container(job).update(readinessProbe=_EXEC), _CONTAINER),
    ("a startup probe", lambda job: _container(job).update(startupProbe=_EXEC), _CONTAINER),
    (
        "a second container",
        lambda job: _pod_spec(job)["containers"].append({**_container(job), "name": "second"}),
        _CONTAINER,
    ),
    (
        "an init container",
        lambda job: _pod_spec(job).update(initContainers=[{**_container(job), "name": "init"}]),
        _CONTAINER,
    ),
    (
        "another variable",
        lambda job: _container(job)["env"].append({"name": "KUBECONFIG", "value": "/tmp/config"}),
        _VARIABLE,
    ),
    (
        "a variable from a Secret",
        lambda job: _container(job).update(
            env=[
                {
                    "name": "HEARTWOOD_ROLLOUT_RECORD",
                    "valueFrom": {"secretKeyRef": {"name": "other", "key": "value"}},
                }
            ]
        ),
        _VARIABLE,
    ),
    (
        "variables from a ConfigMap",
        lambda job: _container(job).update(envFrom=[{"configMapRef": {"name": "other"}}]),
        _VARIABLE,
    ),
    (
        "a Secret volume",
        lambda job: _pod_spec(job)["volumes"].append(
            {"name": "other", "secret": {"secretName": "other"}}
        ),
        _VOLUMES,
    ),
    (
        "a host path",
        lambda job: _pod_spec(job)["volumes"].append({"name": "host", "hostPath": {"path": "/"}}),
        _VOLUMES,
    ),
]


def test_the_functions_job_is_admitted(cluster: Cluster, job: dict[str, Any]) -> None:
    assert _create(cluster, job) == ""


@pytest.mark.parametrize(
    ("change", "message"),
    [(change, message) for _, change, message in _REFUSED_JOBS],
    ids=[name for name, _, _ in _REFUSED_JOBS],
)
def test_a_job_of_another_shape_is_refused(
    cluster: Cluster,
    job: dict[str, Any],
    change: Callable[[dict[str, Any]], object],
    message: str,
) -> None:
    changed = copy.deepcopy(job)
    change(changed)
    refusal = _create(cluster, changed)
    assert _JOBS in refusal, refusal
    assert message in refusal, refusal


def _pod(job: dict[str, Any]) -> dict[str, Any]:
    """A pod as the Job controller creates it from the Job."""
    return {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {"name": "heartwood-rollout-probe", "namespace": _NAMESPACE},
        "spec": copy.deepcopy(_pod_spec(job)),
    }


def _pod_container(pod: dict[str, Any]) -> dict[str, Any]:
    container: dict[str, Any] = pod["spec"]["containers"][0]
    return container


_CODE = {"name": "code", "configMap": {"name": "code"}}
_REFUSED_PODS: list[tuple[str, Callable[[dict[str, Any]], object], str]] = [
    ("no account", lambda pod: pod["spec"].pop("serviceAccountName"), _ACCOUNT),
    ("another account", lambda pod: pod["spec"].update(serviceAccountName="default"), _ACCOUNT),
    (
        "another image",
        lambda pod: _pod_container(pod).update(image="registry.k8s.io/pause:3.10"),
        _CONTAINER,
    ),
    (
        "a command",
        lambda pod: _pod_container(pod).update(command=["kubectl", "get", "secrets"]),
        _CONTAINER,
    ),
    (
        "a lifecycle hook",
        lambda pod: _pod_container(pod).update(lifecycle={"postStart": _EXEC}),
        _CONTAINER,
    ),
    (
        "an init container",
        lambda pod: pod["spec"].update(initContainers=[{**_pod_container(pod), "name": "init"}]),
        _CONTAINER,
    ),
    (
        "a second container",
        lambda pod: pod["spec"]["containers"].append({**_pod_container(pod), "name": "second"}),
        _CONTAINER,
    ),
    (
        "a module path",
        lambda pod: _pod_container(pod)["env"].append({"name": "PYTHONPATH", "value": "/code"}),
        _VARIABLE,
    ),
    (
        "variables from a ConfigMap",
        lambda pod: _pod_container(pod).update(envFrom=[{"configMapRef": {"name": "code"}}]),
        _VARIABLE,
    ),
    ("a ConfigMap volume", lambda pod: pod["spec"]["volumes"].append(_CODE), _VOLUMES),
    (
        "a token volume with a ConfigMap",
        lambda pod: pod["spec"]["volumes"].append(
            {
                "name": "kube-api-access-code",
                "projected": {"sources": [{"configMap": {"name": "code"}}]},
            }
        ),
        _VOLUMES,
    ),
    (
        "a Secret volume",
        lambda pod: pod["spec"]["volumes"].append(
            {"name": "other", "secret": {"secretName": "other"}}
        ),
        _VOLUMES,
    ),
]


def test_a_pod_of_the_jobs_shape_is_admitted_with_its_token_volume(
    cluster: Cluster, job: dict[str, Any]
) -> None:
    # The cluster administrator stands in for the Job controller and for anyone else
    # who may create pods there. The API server adds the token volume before admission.
    assert _create(cluster, _pod(job), actor=None) == ""


@pytest.mark.parametrize(
    ("change", "message"),
    [(change, message) for _, change, message in _REFUSED_PODS],
    ids=[name for name, _, _ in _REFUSED_PODS],
)
def test_a_pod_of_another_shape_is_refused_in_the_namespace(
    cluster: Cluster,
    job: dict[str, Any],
    change: Callable[[dict[str, Any]], object],
    message: str,
) -> None:
    pod = _pod(job)
    change(pod)
    refusal = _create(cluster, pod, actor=None)
    assert _PODS in refusal, refusal
    assert message in refusal, refusal


def _connect(cluster: Cluster, namespace: str, subresource: str) -> str:
    """Request a connection to a pod as the cluster administrator and return the refusal.

    Admission decides a connection before the pod is looked up, so the pod need not exist.
    """
    path = f"/api/v1/namespaces/{namespace}/pods/heartwood-rollout-probe/{subresource}"
    result = cluster.kubectl("create", "--raw", path, "--filename", "-", text_input="{}")
    assert result.returncode != 0, result.stdout
    return result.stderr


@pytest.mark.parametrize(
    "subresource",
    [
        "exec?command=sh&stdin=true&stdout=true",
        "attach?stdin=true&stdout=true",
        "portforward?ports=8080",
        "proxy/",
    ],
)
def test_no_one_connects_to_a_pod_in_the_namespace(cluster: Cluster, subresource: str) -> None:
    refusal = _connect(cluster, _NAMESPACE, subresource)
    assert _CONNECTIONS in refusal, refusal
    assert "No command runs in, no client attaches to, no port is forwarded" in refusal


def test_a_connection_to_a_pod_of_another_namespace_is_left_to_its_own_rules(
    cluster: Cluster,
) -> None:
    refusal = _connect(cluster, "default", "exec?command=sh&stdout=true")
    assert "heartwood-rollout-connections" not in refusal
    assert "not found" in refusal, refusal


@pytest.mark.parametrize(
    ("request_", "allowed"),
    [
        (("create", "jobs.batch"), True),
        (("get", "jobs.batch/heartwood-rollout"), True),
        (("delete", "jobs.batch/heartwood-rollout"), True),
        (("get", "configmaps/heartwood-deployment"), True),
        (("list", "jobs.batch"), False),
        (("update", "jobs.batch/heartwood-rollout"), False),
        (("patch", "jobs.batch/heartwood-rollout"), False),
        (("update", "configmaps/heartwood-deployment"), False),
        (("get", "configmaps/kube-root-ca.crt"), False),
        (("create", "pods"), False),
        (("get", "pods"), False),
        (("get", "pods/log"), False),
        (("create", "pods/exec"), False),
        (("get", "secrets"), False),
        (("create", "serviceaccounts/token"), False),
    ],
)
def test_the_function_holds_only_its_rights_in_the_namespace(
    cluster: Cluster, request_: tuple[str, str], allowed: bool
) -> None:
    result = cluster.kubectl(
        "auth", "can-i", *request_, f"--namespace={_NAMESPACE}", actor=_FUNCTION
    )
    assert result.stdout.strip() == ("yes" if allowed else "no"), result.stderr


@pytest.mark.parametrize(
    ("request_", "namespace"),
    [
        (("create", "jobs.batch"), "heartwood-platform"),
        (("get", "secrets"), "heartwood-platform"),
        (("get", "configmaps/heartwood-update-hold"), "heartwood-platform"),
        (("get", "pods"), "heartwood-sessions"),
        (("list", "namespaces"), None),
        (("get", "nodes"), None),
    ],
)
def test_the_function_holds_no_right_outside_the_namespace(
    cluster: Cluster, request_: tuple[str, str], namespace: str | None
) -> None:
    scope = [] if namespace is None else [f"--namespace={namespace}"]
    result = cluster.kubectl("auth", "can-i", *request_, *scope, actor=_FUNCTION)
    assert result.stdout.strip() == "no", result.stderr
