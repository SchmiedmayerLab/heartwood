# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""Local checks of how the suspension test reads the pods that return with the nodes."""

from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from kube import Cluster
from test_suspend_resume import _namespaced_pods, _Pod, _stale_pods, _unreplaced

_SINCE = datetime(2026, 1, 1, 12, tzinfo=UTC)


@dataclass(frozen=True)
class Listing(Cluster):
    """A cluster that lists the given pods, ReplicaSets, Deployments and namespaces."""

    pods: list[dict[str, Any]] = field(default_factory=list)
    replica_sets: list[dict[str, Any]] = field(default_factory=list)
    deployments: list[dict[str, Any]] = field(default_factory=list)
    namespaces: list[str] = field(default_factory=list)
    unavailable: tuple[str, ...] = ()
    """The kinds whose listing the API server does not answer."""

    def kubectl(self, *arguments: str, **_: Any) -> subprocess.CompletedProcess[str]:  # noqa: ANN401
        kind = arguments[1]
        if kind in self.unavailable:
            return subprocess.CompletedProcess(list(arguments), 1, "", "connection refused")
        output = (
            " ".join(self.namespaces)
            if kind == "namespaces"
            else json.dumps(
                {
                    "items": {
                        "pods": self.pods,
                        "replicasets": self.replica_sets,
                        "deployments": self.deployments,
                    }[kind]
                }
            )
        )
        return subprocess.CompletedProcess(list(arguments), 0, output, "")


def _pod(
    namespace: str,
    name: str,
    owner: tuple[str, str] | None = None,
    *,
    node: str | None = "node-1",
    phase: str = "Running",
    deleting: bool = False,
    ready_at: datetime | None = None,
    labels: dict[str, str] | None = None,
) -> dict[str, Any]:
    metadata: dict[str, Any] = {
        "namespace": namespace,
        "name": name,
        "uid": f"{namespace}/{name}",
        "labels": labels or {},
    }
    if owner is not None:
        metadata["ownerReferences"] = [{"kind": owner[0], "name": owner[1], "controller": True}]
    if deleting:
        metadata["deletionTimestamp"] = "2026-01-01T12:05:00Z"
    status: dict[str, Any] = {"phase": phase}
    if ready_at is not None:
        status["conditions"] = [
            {"type": "Ready", "status": "True", "lastTransitionTime": ready_at.isoformat()}
        ]
    return {"metadata": metadata, "spec": {"nodeName": node} if node else {}, "status": status}


def _replica_set(namespace: str, name: str, deployment: str | None) -> dict[str, Any]:
    owners = [] if deployment is None else [
        {"kind": "Deployment", "name": deployment, "controller": True}
    ]  # fmt: skip
    return {"metadata": {"namespace": namespace, "name": name, "ownerReferences": owners}}


def _deployment(namespace: str, name: str, replicas: int) -> dict[str, Any]:
    return {"metadata": {"namespace": namespace, "name": name}, "spec": {"replicas": replicas}}


def test_the_pods_of_the_platform_session_and_job_namespaces_are_read_by_their_workload() -> None:
    cluster = Listing(
        "kind-heartwood",
        pods=[
            _pod("heartwood-platform", "control-a-1", ("ReplicaSet", "control-a")),
            _pod("heartwood-platform", "standalone-1", ("ReplicaSet", "standalone")),
            _pod("heartwood-platform", "postgresql-0", ("StatefulSet", "postgresql")),
            _pod("heartwood-sessions", "hw-gw-1", node=None, phase="Pending"),
            _pod("hw-s-1", "openshell-0", ("StatefulSet", "openshell"), deleting=True),
            _pod("hw-jobs-1", "job-1", ("Job", "job")),
            _pod("kube-system", "coredns-1", ("ReplicaSet", "coredns-a")),
            _pod("other", "pod-1"),
        ],
        replica_sets=[
            _replica_set("heartwood-platform", "control-a", "control"),
            _replica_set("heartwood-platform", "standalone", None),
            _replica_set("kube-system", "coredns-a", "coredns"),
        ],
    )
    assert _namespaced_pods(cluster) == {
        "heartwood-platform/control-a-1": _Pod(
            "heartwood-platform", "control-a-1", "Deployment", "control", True, True
        ),
        "heartwood-platform/standalone-1": _Pod(
            "heartwood-platform", "standalone-1", "ReplicaSet", "standalone", True, True
        ),
        "heartwood-platform/postgresql-0": _Pod(
            "heartwood-platform", "postgresql-0", "StatefulSet", "postgresql", True, True
        ),
        "heartwood-sessions/hw-gw-1": _Pod(
            "heartwood-sessions", "hw-gw-1", "", "", bound=False, running=False
        ),
        "hw-s-1/openshell-0": _Pod(
            "hw-s-1", "openshell-0", "StatefulSet", "openshell", bound=True, running=False
        ),
        "hw-jobs-1/job-1": _Pod("hw-jobs-1", "job-1", "Job", "job", True, True),
    }


def test_a_deployment_that_was_rolling_out_brings_back_only_its_replicas() -> None:
    earlier = Listing(
        "kind-heartwood",
        pods=[
            # The rollout runs a pod of the next ReplicaSet beside the earlier one.
            _pod("heartwood-platform", "control-a-1", ("ReplicaSet", "control-a")),
            _pod("heartwood-platform", "control-b-1", ("ReplicaSet", "control-b")),
            _pod("heartwood-platform", "litellm-a-1", ("ReplicaSet", "litellm-a")),
            _pod("heartwood-platform", "litellm-a-2", ("ReplicaSet", "litellm-a")),
        ],
        replica_sets=[
            _replica_set("heartwood-platform", "control-a", "control"),
            _replica_set("heartwood-platform", "control-b", "control"),
            _replica_set("heartwood-platform", "litellm-a", "litellm"),
        ],
    )
    returned = Listing(
        "kind-heartwood",
        pods=[
            _pod("heartwood-platform", "control-b-2", ("ReplicaSet", "control-b")),
            _pod("heartwood-platform", "litellm-a-3", ("ReplicaSet", "litellm-a")),
        ],
        replica_sets=earlier.replica_sets[1:],
        deployments=[
            _deployment("heartwood-platform", "control", 1),
            _deployment("heartwood-platform", "litellm", 2),
        ],
    )
    assert _unreplaced(returned, _namespaced_pods(earlier)) == [
        "heartwood-platform/litellm runs 1 of 2 pods"
    ]
    # Without its Deployment in the listing, every earlier running pod is expected back.
    unlisted = Listing("kind-heartwood", pods=returned.pods, replica_sets=returned.replica_sets)
    assert _unreplaced(unlisted, _namespaced_pods(earlier)) == [
        "heartwood-platform/control runs 1 of 2 pods",
        "heartwood-platform/litellm runs 1 of 2 pods",
    ]


def test_earlier_pods_that_are_left_keep_the_platform_from_returning() -> None:
    pods = [
        _pod("heartwood-platform", "postgresql-0", ("StatefulSet", "postgresql")),
        _pod("hw-s-1", "research-1", ("ReplicaSet", "research-a")),
        _pod("heartwood-sessions", "hw-gw-1", node=None, phase="Pending"),
    ]
    earlier = _namespaced_pods(Listing("kind-heartwood", pods=pods))
    returned = Listing("kind-heartwood", pods=pods)
    # The unbound gateway pod never ran on a removed node, and the session's own workload
    # is not expected back.
    assert _unreplaced(returned, earlier) == [
        "heartwood-platform/postgresql-0 is left",
        "hw-s-1/research-1 is left",
    ]
    assert _unreplaced(Listing("kind-heartwood", pods=pods[2:]), earlier) == [
        "heartwood-platform/postgresql runs 0 of 1 pods"
    ]
    assert _unreplaced(Listing("kind-heartwood", unavailable=("pods",)), earlier) == [
        "the pod listing"
    ]
    unlisted = Listing("kind-heartwood", pods=pods, unavailable=("deployments",))
    assert _unreplaced(unlisted, earlier) == ["the Deployment listing"]


def test_a_pod_being_deleted_or_ready_before_the_removal_is_stale() -> None:
    after, before = datetime(2026, 1, 1, 12, 10, tzinfo=UTC), datetime(2026, 1, 1, 11, tzinfo=UTC)
    workload = ("ReplicaSet", "control-a")
    cluster = Listing(
        "kind-heartwood",
        pods=[
            _pod("heartwood-platform", "ready", workload, ready_at=after),
            _pod("heartwood-platform", "deleting", workload, ready_at=after, deleting=True),
            _pod("heartwood-platform", "earlier", workload, ready_at=before),
            _pod("heartwood-platform", "unready", workload),
            _pod("hw-jobs-1", "executor", ("StatefulSet", "executor"), ready_at=before),
            _pod(
                "kube-system",
                "coredns",
                ("ReplicaSet", "coredns-a"),
                labels={"k8s-app": "kube-dns"},
            ),
            _pod("kube-system", "proxy", ("DaemonSet", "kube-proxy"), ready_at=before),
            _pod("hw-s-1", "research", workload, ready_at=before),
        ],
        namespaces=["heartwood-platform", "hw-jobs-1", "hw-s-1", "kube-system"],
    )
    assert _stale_pods(cluster, _SINCE) == [
        "heartwood-platform/deleting",
        "heartwood-platform/earlier",
        "heartwood-platform/unready",
        "hw-jobs-1/executor",
        "kube-system/coredns",
    ]
    assert _stale_pods(Listing("kind-heartwood", unavailable=("pods",)), _SINCE) == [
        "the pod listing"
    ]
