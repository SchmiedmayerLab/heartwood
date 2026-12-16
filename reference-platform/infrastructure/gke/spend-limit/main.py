# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""Suspends the project's compute when the monthly budget is reached.

Triggered by Cloud Billing budget notifications. Once the reported cost reaches
the budget amount, every GKE node pool is taken out of autoscaling, its managed
instance groups are resized to zero, and every other running VM is stopped.
Clusters, persistent disks and Kubernetes objects are kept, so the workloads
start again when the node pools are scaled up. Data on the nodes themselves is
lost with the nodes.

The instance groups are resized directly, because a GKE resize of a node pool to
zero has replaced the pool's node instead of removing it.

Autopilot clusters and clusters with node auto-provisioning cannot be suspended
this way and are reported in the log.

GKE runs one operation at a time on a cluster, and a notification is delivered again
while a node pool was not suspended. Before it changes a cluster, the function therefore
waits for the cluster's running operations and reads the cluster again. A pool without
autoscaling whose instance groups have a target size of zero is left as it is. An operation
that still runs blocks the other pools, and the notification is delivered again. After the
resize the function waits until the groups hold no instance; instances that are still
being removed at the deadline count as in progress.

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

# The function runtime installs these from requirements.txt; the platform services, whose
# type check covers this file, do not depend on them.
import functions_framework  # type: ignore[import-not-found]
from google.cloud import compute_v1, container_v1  # type: ignore[import-not-found]

if TYPE_CHECKING:
    from cloudevents.http import CloudEvent  # type: ignore[import-not-found]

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
) -> bool:
    """Wait for an operation; return whether it finished before the deadline."""
    name = f"projects/{PROJECT}/locations/{location}/operations/{operation.name}"
    while True:
        current = clusters.get_operation(name=name)
        if current.status == container_v1.Operation.Status.DONE:
            if current.error.code or current.error.message:
                raise RuntimeError(f"operation {operation.name} failed: {current.error.message}")
            return True
        if time.monotonic() > deadline:
            return False
        time.sleep(5)


def _targets(operation: container_v1.Operation, cluster: container_v1.Cluster) -> bool:
    marker = f"/clusters/{cluster.name}"
    return operation.target_link.endswith(marker) or f"{marker}/" in operation.target_link


def _running_operations(
    clusters: container_v1.ClusterManagerClient, cluster: container_v1.Cluster, deadline: float
) -> list[container_v1.Operation]:
    """Wait until the cluster runs no operation; return those still running at the deadline.

    GKE runs one operation at a time on a cluster. A retried notification can arrive while
    the change that an earlier delivery started is still running.
    """
    parent = f"projects/{PROJECT}/locations/{cluster.location}"
    announced = False
    while True:
        running = [
            operation
            for operation in clusters.list_operations(parent=parent).operations
            if operation.status != container_v1.Operation.Status.DONE
            and _targets(operation, cluster)
        ]
        if not running or time.monotonic() > deadline:
            return running
        if not announced:
            print(f"Cluster {cluster.name} has a running operation; waiting for it.")
            announced = True
        time.sleep(5)


def _groups(pool: container_v1.NodePool) -> list[tuple[str, str]]:
    """Return the zone and name of each managed instance group of a pool."""
    groups = []
    for url in pool.instance_group_urls:
        parts = url.split("/")
        groups.append((parts[parts.index("zones") + 1], parts[-1]))
    return groups


def _is_at_zero(pool: container_v1.NodePool) -> bool:
    """Return whether every instance group of a pool has a target size of zero.

    A pool's size is the target size of its managed instance groups. An error reading a
    group is raised to the caller.
    """
    if not pool.instance_group_urls:
        return False
    managers = compute_v1.InstanceGroupManagersClient()
    for zone, name in _groups(pool):
        group = managers.get(project=PROJECT, zone=zone, instance_group_manager=name)
        # A group without a reported target size counts as not at zero.
        if "target_size" not in group or group.target_size != 0:
            return False
    return True


def _suspend_pool(
    clusters: container_v1.ClusterManagerClient,
    cluster: container_v1.Cluster,
    pool: container_v1.NodePool,
    deadline: float,
) -> None:
    """Disable autoscaling and set the target size of the pool's instance groups to zero."""
    label = f"{cluster.name}/{pool.name}"
    if not pool.instance_group_urls:
        raise RuntimeError("the pool reports no instance group")
    if pool.autoscaling.enabled:
        print(
            f"Node pool {label} autoscaled from "
            f"{pool.autoscaling.min_node_count} to {pool.autoscaling.max_node_count}; disabling."
        )
        name = (
            f"projects/{PROJECT}/locations/{cluster.location}"
            f"/clusters/{cluster.name}/nodePools/{pool.name}"
        )
        operation = clusters.set_node_pool_autoscaling(
            request={"name": name, "autoscaling": {"enabled": False}}
        )
        if not _wait(clusters, cluster.location, operation, deadline):
            raise TimeoutError(f"operation {operation.name} is still running")
    managers = compute_v1.InstanceGroupManagersClient()
    for zone, group in _groups(pool):
        resize = managers.resize(project=PROJECT, zone=zone, instance_group_manager=group, size=0)
        # The operation is done once the deletions are scheduled; it raises on an error.
        resize.result(timeout=max(deadline - time.monotonic(), 1))
    if not _is_at_zero(pool):
        raise RuntimeError("an instance group does not have a target size of zero")
    print(f"Node pool {label}: the target size of its instance groups is zero.")


def _wait_for_removal(pools: dict[str, container_v1.NodePool], deadline: float) -> list[str]:
    """Wait until the suspended pools hold no instance; return those that grew again.

    A pool whose instances are still being removed at the deadline counts as in progress.
    """
    managers = compute_v1.InstanceGroupManagersClient()
    failures = []
    remaining = dict(pools)
    while remaining:
        for label, pool in list(remaining.items()):
            try:
                if not _is_at_zero(pool):
                    print(f"Node pool {label} was not suspended: its target size was raised.")
                    failures.append(label)
                    del remaining[label]
                elif not any(
                    True
                    for zone, group in _groups(pool)
                    for _ in managers.list_managed_instances(
                        project=PROJECT, zone=zone, instance_group_manager=group
                    )
                ):
                    print(f"Node pool {label} has no instance.")
                    del remaining[label]
            except Exception as error:  # Read again in the next round.
                print(f"Node pool {label}: the instance groups could not be read: {error}")
        if not remaining or time.monotonic() > deadline:
            break
        time.sleep(5)
    for label in remaining:
        print(f"Node pool {label}: its instances are still being removed.")
    return failures


def _suspend_clusters(deadline: float) -> list[str]:
    failures = []
    suspended: dict[str, container_v1.NodePool] = {}
    clusters = container_v1.ClusterManagerClient()
    listed = clusters.list_clusters(parent=f"projects/{PROJECT}/locations/-")
    for cluster in listed.clusters:
        if cluster.autopilot.enabled:
            print(f"Cluster {cluster.name} is an Autopilot cluster and was NOT suspended.")
            continue
        if cluster.autoscaling.enable_node_autoprovisioning:
            print(f"Cluster {cluster.name} uses node auto-provisioning and may add nodes again.")
        running = _running_operations(clusters, cluster, deadline)
        # Read the cluster again, so a change made during the wait, such as autoscaling that
        # was enabled again, is seen.
        cluster = clusters.get_cluster(
            name=f"projects/{PROJECT}/locations/{cluster.location}/clusters/{cluster.name}"
        )
        for pool in cluster.node_pools:
            label = f"{cluster.name}/{pool.name}"
            try:
                at_zero = not pool.autoscaling.enabled and _is_at_zero(pool)
            except Exception as error:  # Resize the pool again.
                print(f"Node pool {label}: the instance group size could not be read: {error}")
                at_zero = False
            if at_zero:
                print(f"Node pool {label} is already at zero.")
                continue
            if running:
                print(f"Node pool {label} was not suspended: the cluster runs another operation.")
                failures.append(label)
                continue
            try:
                _suspend_pool(clusters, cluster, pool, deadline)
                suspended[label] = pool
            except Exception as error:  # Keep going; the retry picks up what failed.
                print(f"Node pool {label} was not suspended: {error}")
                failures.append(label)
    return failures + _wait_for_removal(suspended, deadline)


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


@functions_framework.cloud_event  # type: ignore[untyped-decorator]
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
