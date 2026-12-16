# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""Suspends the project's compute when the monthly budget is reached.

Triggered by Cloud Billing budget notifications. Once the reported cost reaches
the budget amount, every GKE node pool is taken out of autoscaling and resized
to zero, and every other running VM is stopped. Clusters, persistent disks and
Kubernetes objects are kept, so the workloads start again when the node pools
are scaled up. Data on the nodes themselves is lost with the nodes.

Autopilot clusters and clusters with node auto-provisioning cannot be suspended
this way and are reported in the log.

`reference-platform/tools/gke_project.py setup` deploys this directory as a Cloud Run
function.
"""

from __future__ import annotations

import base64
import datetime
import json
import os
import time
from typing import TYPE_CHECKING, Any

import functions_framework
from google.cloud import compute_v1, container_v1

if TYPE_CHECKING:
    from cloudevents.http import CloudEvent

PROJECT = os.environ["LIMIT_PROJECT"]
DEADLINE_SECONDS = 480
# A notification that is still being retried after this long is dropped, so it
# cannot suspend the project again after the budget was raised. Notifications
# arrive several times a day while the cost is at the limit.
MAXIMUM_AGE = datetime.timedelta(minutes=30)


def _is_stale(message: dict[str, Any]) -> bool:
    try:
        published = datetime.datetime.strptime(
            message["publishTime"][:19], "%Y-%m-%dT%H:%M:%S"
        ).replace(tzinfo=datetime.UTC)
    except (KeyError, TypeError, ValueError):
        return False
    return datetime.datetime.now(datetime.UTC) - published > MAXIMUM_AGE


def _wait(
    clusters: container_v1.ClusterManagerClient,
    location: str,
    operation: container_v1.Operation,
    deadline: float,
) -> None:
    name = f"projects/{PROJECT}/locations/{location}/operations/{operation.name}"
    while True:
        current = clusters.get_operation(name=name)
        if current.status == container_v1.Operation.Status.DONE:
            if current.error.code or current.error.message:
                raise RuntimeError(f"operation {operation.name} failed: {current.error.message}")
            return
        if time.monotonic() > deadline:
            raise TimeoutError(f"operation {operation.name} is still running")
        time.sleep(5)


def _suspend_pool(
    clusters: container_v1.ClusterManagerClient,
    cluster: container_v1.Cluster,
    pool: container_v1.NodePool,
    deadline: float,
) -> None:
    name = (
        f"projects/{PROJECT}/locations/{cluster.location}"
        f"/clusters/{cluster.name}/nodePools/{pool.name}"
    )
    if pool.autoscaling.enabled:
        print(
            f"Node pool {cluster.name}/{pool.name} autoscaled from "
            f"{pool.autoscaling.min_node_count} to {pool.autoscaling.max_node_count}; disabling."
        )
        operation = clusters.set_node_pool_autoscaling(
            request={"name": name, "autoscaling": {"enabled": False}}
        )
        _wait(clusters, cluster.location, operation, deadline)
    operation = clusters.set_node_pool_size(request={"name": name, "node_count": 0})
    _wait(clusters, cluster.location, operation, deadline)
    print(f"Node pool {cluster.name}/{pool.name} resized to zero.")


def _suspend_clusters(deadline: float) -> list[str]:
    failures = []
    clusters = container_v1.ClusterManagerClient()
    listed = clusters.list_clusters(parent=f"projects/{PROJECT}/locations/-")
    for cluster in listed.clusters:
        if cluster.autopilot.enabled:
            print(f"Cluster {cluster.name} is an Autopilot cluster and was NOT suspended.")
            continue
        if cluster.autoscaling.enable_node_autoprovisioning:
            print(f"Cluster {cluster.name} uses node auto-provisioning and may add nodes again.")
        for pool in cluster.node_pools:
            try:
                _suspend_pool(clusters, cluster, pool, deadline)
            except Exception as error:  # Keep going; the retry picks up what failed.
                print(f"Node pool {cluster.name}/{pool.name} was not suspended: {error}")
                failures.append(f"{cluster.name}/{pool.name}")
    return failures


def _stop_instances() -> list[str]:
    failures = []
    instances = compute_v1.InstancesClient()
    for zone, scoped in instances.aggregated_list(project=PROJECT):
        for instance in scoped.instances:
            # GKE nodes go away with their node pool.
            if instance.status != "RUNNING" or "goog-gke-node" in instance.labels:
                continue
            if any(disk.type_ == "SCRATCH" for disk in instance.disks):
                # Stopping would discard the local SSD data.
                print(f"VM {instance.name} has a local SSD and was NOT stopped.")
                continue
            try:
                instances.stop(
                    project=PROJECT, zone=zone.rsplit("/", 1)[-1], instance=instance.name
                )
                print(f"Stopping VM {instance.name}.")
            except Exception as error:
                print(f"VM {instance.name} was not stopped: {error}")
                failures.append(instance.name)
    return failures


@functions_framework.cloud_event
def enforce_limit(cloud_event: CloudEvent) -> None:
    """Suspend the project's compute when a budget notification reaches the budget.

    Raises:
        RuntimeError: When a node pool, a VM or a listing was not suspended, so the
            trigger delivers the notification again.
    """
    try:
        message = cloud_event.data["message"]
        notification = json.loads(base64.b64decode(message["data"]))
        cost, budget = float(notification["costAmount"]), float(notification["budgetAmount"])
    except (KeyError, TypeError, ValueError) as error:
        print(f"Ignored a message that is not a budget notification: {error!r}")
        return
    print(f"Cost {cost}, budget {budget}.")
    if cost < budget:
        return
    if _is_stale(message):
        print("Ignored a notification older than 30 minutes.")
        return
    print(f"Budget reached; suspending compute in {PROJECT}.")
    deadline = time.monotonic() + DEADLINE_SECONDS
    failures: list[str] = []
    for suspend in (_stop_instances, lambda: _suspend_clusters(deadline)):
        try:
            failures += suspend()
        except Exception as error:  # A failed listing must not skip the other half.
            print(f"Listing failed: {error}")
            failures.append("listing")
    if failures:
        # Raising makes the trigger deliver the notification again.
        raise RuntimeError(f"not suspended: {', '.join(failures)}")
