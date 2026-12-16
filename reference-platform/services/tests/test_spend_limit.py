# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""Tests of the decisions of the GKE spend limit function.

The function imports the Google Cloud client libraries and the Functions Framework, which
are not dependencies of the platform services. The tests load it with stand-in modules
that record each call.
"""

from __future__ import annotations

import base64
import datetime
import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

_SOURCE = Path(__file__).resolve().parents[2] / "infrastructure" / "gke" / "spend-limit" / "main.py"
_POOL = "projects/synthetic-project/locations/us-central1-a/clusters/c/nodePools"


class Clusters:
    """Stand-in for the GKE cluster manager client."""

    def __init__(self, world: World) -> None:
        self.world = world

    def list_clusters(self, parent: str) -> SimpleNamespace:
        self.world.calls.append(("list", parent))
        if self.world.cluster_listing_error:
            raise RuntimeError("container unavailable")
        return SimpleNamespace(clusters=self.world.clusters)

    def set_node_pool_autoscaling(self, request: dict[str, Any]) -> SimpleNamespace:
        if self.world.autoscaling_error:
            raise RuntimeError("operation in progress")
        self.world.calls.append(("autoscaling", request["name"], request["autoscaling"]))
        return SimpleNamespace(name="op-autoscaling")

    def set_node_pool_size(self, request: dict[str, Any]) -> SimpleNamespace:
        self.world.calls.append(("size", request["name"], request["node_count"]))
        return SimpleNamespace(name="op-size")

    def get_operation(self, name: str) -> SimpleNamespace:
        assert name.startswith("projects/synthetic-project/locations/us-central1-a/operations/")
        self.world.polls += 1
        # Every operation reports RUNNING once before it is DONE.
        status = "DONE" if self.world.polls % 2 == 0 else "RUNNING"
        return SimpleNamespace(status=status, error=self.world.operation_error)


class Instances:
    """Stand-in for the Compute Engine instances client."""

    def __init__(self, world: World) -> None:
        self.world = world

    def aggregated_list(self, project: str) -> list[tuple[str, SimpleNamespace]]:
        assert project == "synthetic-project"
        if self.world.instance_listing_error:
            raise RuntimeError("compute unavailable")
        return self.world.instances

    def stop(self, project: str, zone: str, instance: str) -> None:
        assert project == "synthetic-project"
        self.world.calls.append(("stop", zone, instance))


class World:
    """The project as the stand-in clients present it, and the calls they received."""

    def __init__(self) -> None:
        self.calls: list[tuple[Any, ...]] = []
        self.polls = 0
        self.autoscaling_error = False
        self.cluster_listing_error = False
        self.instance_listing_error = False
        self.operation_error = SimpleNamespace(code=0, message="")
        self.clusters = [
            _cluster(
                "c",
                [
                    SimpleNamespace(
                        name="system",
                        autoscaling=SimpleNamespace(
                            enabled=True, min_node_count=1, max_node_count=3
                        ),
                    ),
                    SimpleNamespace(name="gpu", autoscaling=SimpleNamespace(enabled=False)),
                ],
            )
        ]
        self.instances = [
            (
                "zones/us-central1-a",
                SimpleNamespace(
                    instances=[
                        _instance("vm", disks=["PERSISTENT"]),
                        _instance("ssd", disks=["PERSISTENT", "SCRATCH"]),
                        _instance("gke-node", labels={"goog-gke-node": ""}),
                        _instance("off", status="TERMINATED"),
                    ]
                ),
            ),
            ("zones/us-east1-b", SimpleNamespace(instances=[])),
        ]

    def kinds(self) -> list[str]:
        return [call[0] for call in self.calls]


def _cluster(name: str, pools: list[SimpleNamespace], autopilot: bool = False) -> SimpleNamespace:
    return SimpleNamespace(
        name=name,
        location="us-central1-a",
        node_pools=pools,
        autopilot=SimpleNamespace(enabled=autopilot),
        autoscaling=SimpleNamespace(enable_node_autoprovisioning=False),
    )


def _instance(
    name: str,
    status: str = "RUNNING",
    labels: dict[str, str] | None = None,
    disks: list[str] | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        name=name,
        status=status,
        labels=labels or {},
        disks=[SimpleNamespace(type_=kind) for kind in disks or ["PERSISTENT"]],
    )


@pytest.fixture
def world() -> World:
    return World()


@pytest.fixture
def function(world: World, monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    monkeypatch.setenv("LIMIT_PROJECT", "synthetic-project")
    framework = ModuleType("functions_framework")
    framework.cloud_event = lambda handler: handler  # type: ignore[attr-defined]
    container = ModuleType("google.cloud.container_v1")
    container.ClusterManagerClient = lambda: Clusters(world)  # type: ignore[attr-defined]
    container.Operation = SimpleNamespace(  # type: ignore[attr-defined]
        Status=SimpleNamespace(DONE="DONE")
    )
    compute = ModuleType("google.cloud.compute_v1")
    compute.InstancesClient = lambda: Instances(world)  # type: ignore[attr-defined]
    cloud = ModuleType("google.cloud")
    cloud.container_v1 = container  # type: ignore[attr-defined]
    cloud.compute_v1 = compute  # type: ignore[attr-defined]
    for name, module in {
        "functions_framework": framework,
        "google": ModuleType("google"),
        "google.cloud": cloud,
        "google.cloud.container_v1": container,
        "google.cloud.compute_v1": compute,
    }.items():
        monkeypatch.setitem(sys.modules, name, module)
    specification = importlib.util.spec_from_file_location("spend_limit_main", _SOURCE)
    assert specification is not None
    assert specification.loader is not None
    module = importlib.util.module_from_spec(specification)
    specification.loader.exec_module(module)
    monkeypatch.setattr(module.time, "sleep", lambda _seconds: None)
    return module


def _event(
    cost: float = 1000.0, budget: float = 1000.0, age: int = 0, data: str | None = None
) -> SimpleNamespace:
    published = datetime.datetime.now(datetime.UTC) - datetime.timedelta(minutes=age)
    if data is None:
        notification = {"costAmount": cost, "budgetAmount": budget}
        data = base64.b64encode(json.dumps(notification).encode()).decode()
    message = {"data": data, "publishTime": published.strftime("%Y-%m-%dT%H:%M:%S.123456789Z")}
    return SimpleNamespace(data={"message": message})


def test_below_the_budget_nothing_is_suspended(function: ModuleType, world: World) -> None:
    function.enforce_limit(_event(cost=999.99))

    assert world.calls == []


def test_at_the_budget_pools_go_to_zero_and_vms_stop(function: ModuleType, world: World) -> None:
    function.enforce_limit(_event(cost=1000.0))

    assert world.kinds() == ["stop", "list", "autoscaling", "size", "size"]
    assert world.calls[0] == ("stop", "us-central1-a", "vm")
    assert world.calls[2] == ("autoscaling", f"{_POOL}/system", {"enabled": False})
    assert world.calls[3:] == [("size", f"{_POOL}/system", 0), ("size", f"{_POOL}/gpu", 0)]


def test_a_vm_with_local_ssd_a_node_and_a_stopped_vm_are_left(
    function: ModuleType, world: World
) -> None:
    function.enforce_limit(_event())

    stopped = [call[2] for call in world.calls if call[0] == "stop"]
    assert stopped == ["vm"]


@pytest.mark.parametrize("data", ["bm90IGpzb24=", "not base64 !", ""])
def test_a_malformed_message_is_ignored(function: ModuleType, world: World, data: str) -> None:
    function.enforce_limit(_event(data=data))

    assert world.calls == []


def test_a_message_without_amounts_is_ignored(function: ModuleType, world: World) -> None:
    data = base64.b64encode(json.dumps({"costAmount": 5}).encode()).decode()

    function.enforce_limit(_event(data=data))

    assert world.calls == []


def test_a_stale_notification_is_ignored(function: ModuleType, world: World) -> None:
    function.enforce_limit(_event(cost=1500.0, age=45))

    assert world.calls == []


def test_one_failing_pool_does_not_block_the_other(function: ModuleType, world: World) -> None:
    world.autoscaling_error = True

    with pytest.raises(RuntimeError, match="c/system") as raised:
        function.enforce_limit(_event())

    assert "c/gpu" not in str(raised.value)
    assert ("size", f"{_POOL}/gpu", 0) in world.calls


def test_a_finished_operation_with_an_error_fails(function: ModuleType, world: World) -> None:
    world.operation_error = SimpleNamespace(code=9, message="quota")

    with pytest.raises(RuntimeError) as raised:
        function.enforce_limit(_event())

    assert "c/system" in str(raised.value)
    assert "c/gpu" in str(raised.value)


def test_an_autopilot_cluster_is_skipped(function: ModuleType, world: World) -> None:
    world.clusters = [_cluster("auto", [SimpleNamespace(name="p")], autopilot=True)]

    function.enforce_limit(_event())

    assert world.kinds() == ["stop", "list"]


def test_a_failed_vm_listing_still_suspends_the_clusters(
    function: ModuleType, world: World
) -> None:
    world.instance_listing_error = True

    with pytest.raises(RuntimeError, match="listing"):
        function.enforce_limit(_event())

    assert [call[0] for call in world.calls if call[0] == "size"] == ["size", "size"]


def test_a_failed_cluster_listing_still_stops_the_vms(function: ModuleType, world: World) -> None:
    world.cluster_listing_error = True

    with pytest.raises(RuntimeError, match="listing"):
        function.enforce_limit(_event())

    assert ("stop", "us-central1-a", "vm") in world.calls
