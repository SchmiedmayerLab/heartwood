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
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

_SOURCE = Path(__file__).resolve().parents[2] / "infrastructure" / "gke" / "spend-limit" / "main.py"
_POOL = "projects/synthetic-project/locations/us-central1-a/clusters/c/nodePools"
_LINK = "https://container.googleapis.com/v1/projects/123/zones/us-central1-a/clusters/c"
_GROUPS = "https://www.googleapis.com/compute/v1/projects/synthetic-project/zones/us-central1-a"


class Clusters:
    """Stand-in for the GKE cluster manager client."""

    def __init__(self, world: World) -> None:
        self.world = world

    def list_clusters(self, parent: str, timeout: float) -> SimpleNamespace:
        self.world.check_timeout(timeout)
        self.world.calls.append(("list", parent))
        if self.world.cluster_listing_error:
            raise RuntimeError("container unavailable")
        return SimpleNamespace(
            clusters=self.world.clusters, missing_zones=self.world.missing_cluster_zones
        )

    def get_cluster(self, name: str, timeout: float) -> SimpleNamespace:
        self.world.check_timeout(timeout)
        self.world.cluster_reads.append(name)
        if name.rsplit("/", 1)[-1] in self.world.unreadable_clusters:
            raise RuntimeError("cluster not found")
        if self.world.cluster_after_wait is not None:
            return self.world.cluster_after_wait
        return next(cluster for cluster in self.world.clusters if name.endswith(f"/{cluster.name}"))

    def list_operations(self, parent: str, timeout: float) -> SimpleNamespace:
        self.world.check_timeout(timeout)
        self.world.operation_listings.append(parent)
        if self.world.operations_finish_after is not None:
            if self.world.operations_finish_after == 0:
                for operation in self.world.operations:
                    operation.status = "DONE"
            self.world.operations_finish_after -= 1
        return SimpleNamespace(
            operations=self.world.operations, missing_zones=self.world.missing_operation_zones
        )

    def set_node_pool_autoscaling(self, request: dict[str, Any], timeout: float) -> SimpleNamespace:
        self.world.check_timeout(timeout)
        if self.world.autoscaling_error:
            raise RuntimeError("operation in progress")
        self.world.calls.append(("autoscaling", request["name"], request["autoscaling"]))
        return SimpleNamespace(name="op-autoscaling")

    def get_operation(self, name: str, timeout: float) -> SimpleNamespace:
        self.world.check_timeout(timeout)
        assert name.startswith("projects/synthetic-project/locations/")
        self.world.polls += 1
        # Every operation reports RUNNING once before it is DONE, unless it never ends.
        done = not self.world.operations_never_end and self.world.polls % 2 == 0
        return SimpleNamespace(status="DONE" if done else "RUNNING", error=self.world.error)


class Group:
    """Stand-in for a managed instance group; `in` reports whether a field is set."""

    def __init__(self, target_size: int | None) -> None:
        self.target_size = target_size

    def __contains__(self, field: str) -> bool:
        return field == "target_size" and self.target_size is not None


class Groups:
    """Stand-in for the Compute Engine instance group managers client."""

    def __init__(self, world: World) -> None:
        self.world = world

    def _check(self, project: str, zone: str, name: str, timeout: float, retry: None) -> None:
        assert project == "synthetic-project"
        assert zone == self.world.group_zones.get(name, "us-central1-a")
        assert retry is None
        self.world.check_timeout(timeout)

    def get(
        self, project: str, zone: str, instance_group_manager: str, timeout: float, retry: None
    ) -> Group:
        self._check(project, zone, instance_group_manager, timeout, retry)
        self.world.group_reads += 1
        reads, fail_from = self.world.group_reads, self.world.reads_fail_from
        if reads in self.world.failing_reads or (fail_from is not None and reads >= fail_from):
            raise RuntimeError("compute unavailable")
        return Group(self.world.group_sizes[instance_group_manager])

    def resize_unary(
        self,
        project: str,
        zone: str,
        instance_group_manager: str,
        size: int,
        timeout: float,
        retry: None,
    ) -> SimpleNamespace:
        self._check(project, zone, instance_group_manager, timeout, retry)
        self.world.calls.append(("resize", zone, instance_group_manager, size))
        self.world.resize_times[instance_group_manager] = self.world.clock
        if instance_group_manager not in self.world.sizes_not_taken:
            self.world.group_sizes[instance_group_manager] = size
        return SimpleNamespace(name=f"resize-{instance_group_manager}")

    def list_managed_instances(
        self, project: str, zone: str, instance_group_manager: str, timeout: float, retry: None
    ) -> list[SimpleNamespace]:
        self._check(project, zone, instance_group_manager, timeout, retry)
        listings = self.world.instance_listings
        listings[instance_group_manager] = listings.get(instance_group_manager, 0) + 1
        if instance_group_manager == self.world.raised_during_wait:
            # Something sets the target size again while the instances are removed.
            self.world.group_sizes[instance_group_manager] = 1
        remain = self.world.instances_remain.get(instance_group_manager, 0)
        if remain is None or listings[instance_group_manager] <= remain:
            return [SimpleNamespace(name=f"{instance_group_manager}-node")]
        return []


class Instances:
    """Stand-in for the Compute Engine instances client."""

    def __init__(self, world: World) -> None:
        self.world = world

    def aggregated_list(
        self, project: str, timeout: float, retry: None
    ) -> Iterator[tuple[str, SimpleNamespace]]:
        assert project == "synthetic-project"
        assert retry is None
        self.world.check_timeout(timeout)
        for index, page in enumerate(self.world.instances):
            if index == self.world.instance_pages_before_error:
                raise RuntimeError("compute unavailable")
            yield page

    def stop_unary(
        self, project: str, zone: str, instance: str, timeout: float, retry: None
    ) -> SimpleNamespace:
        assert project == "synthetic-project"
        assert retry is None
        self.world.check_timeout(timeout)
        self.world.calls.append(("stop", zone, instance))
        if instance in self.world.timed_out_stops:
            self.world.clock += timeout
            raise TimeoutError("VM stop deadline exceeded")
        if instance in self.world.refused_stops:
            raise RuntimeError("resource not ready")
        return SimpleNamespace(name=f"stop-{instance}")


class ZoneOperations:
    """Stand-in for the Compute Engine zone operations client."""

    def __init__(self, world: World) -> None:
        self.world = world

    def get(
        self, project: str, zone: str, operation: str, timeout: float, retry: None
    ) -> SimpleNamespace:
        assert project == "synthetic-project"
        assert zone in {"us-central1-a", "us-central1-b"}
        assert retry is None
        self.world.check_timeout(timeout)
        self.world.calls.append(("poll", operation))
        errors = []
        if operation in self.world.failing_operations:
            errors = [SimpleNamespace(message="quota exceeded")]
        running = operation in self.world.running_operations
        return SimpleNamespace(
            status="RUNNING" if running else "DONE", error=SimpleNamespace(errors=errors)
        )


class World:
    """The project as the stand-in clients present it, and the calls they received."""

    def __init__(self) -> None:
        self.calls: list[tuple[Any, ...]] = []
        self.clock = 0.0
        self.polls = 0
        self.autoscaling_error = False
        self.cluster_listing_error = False
        # The page of the VM listing that fails; None lists every page.
        self.instance_pages_before_error: int | None = None
        # Compute Engine operations that fail, and those that never end.
        self.failing_operations: set[str] = set()
        # VMs whose stop request fails.
        self.timed_out_stops: set[str] = set()
        self.refused_stops: set[str] = set()
        self.running_operations: set[str] = set()
        # The clock at the last resize of each group.
        self.resize_times: dict[str, float] = {}
        # Zones that the cluster and the operation listings miss.
        self.missing_cluster_zones: list[str] = []
        self.missing_operation_zones: list[str] = []
        # Clusters whose read fails.
        self.unreadable_clusters: set[str] = set()
        # The deadline of the invocation on the simulated clock.
        self.deadline = 480.0
        # The numbers, counted from one, of the reads of a group size that fail.
        self.failing_reads: set[int] = set()
        # The number of the read from which every read of a group size fails.
        self.reads_fail_from: int | None = None
        self.group_reads = 0
        # Groups whose target size stays as it is after a resize.
        self.sizes_not_taken: set[str] = set()
        # A group whose target size is raised during the wait for the removal.
        self.raised_during_wait: str | None = None
        # Listings of a group that still show an instance, none by default; None keeps it.
        self.instances_remain: dict[str, int | None] = {}
        self.instance_listings: dict[str, int] = {}
        # The zone of each group outside us-central1-a.
        self.group_zones: dict[str, str] = {}
        self.operations_never_end = False
        self.error = SimpleNamespace(code=0, message="")
        self.operations: list[SimpleNamespace] = []
        # Listings after which the running operations finish; None keeps them as they are.
        self.operations_finish_after: int | None = None
        self.operation_listings: list[str] = []
        self.cluster_reads: list[str] = []
        # The cluster as read again after the wait; None reads it unchanged.
        self.cluster_after_wait: SimpleNamespace | None = None
        self.group_sizes: dict[str, int | None] = {"system-group": 1, "gpu-group": 1}
        self.clusters = [
            _cluster("c", [_pool("system", autoscaled=True), _pool("gpu", autoscaled=False)])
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

    def changes(self) -> list[tuple[Any, ...]]:
        """Return the calls without the polls of operations."""
        return [call for call in self.calls if call[0] != "poll"]

    def kinds(self) -> list[str]:
        return [call[0] for call in self.changes()]

    def check_timeout(self, timeout: float) -> None:
        """Assert that a call is bounded by the time left until the deadline."""
        assert 1 <= timeout <= min(max(self.deadline - self.clock, 1), 30)


def _pool(name: str, autoscaled: bool, groups: list[str] | None = None) -> SimpleNamespace:
    return SimpleNamespace(
        name=name,
        autoscaling=SimpleNamespace(enabled=autoscaled, min_node_count=1, max_node_count=3),
        instance_group_urls=[f"{_GROUPS}/instanceGroupManagers/{name}-group"]
        if groups is None
        else groups,
    )


def _cluster(
    name: str,
    pools: list[SimpleNamespace],
    autopilot: bool = False,
    location: str = "us-central1-a",
    autoprovisioning: bool = False,
) -> SimpleNamespace:
    return SimpleNamespace(
        name=name,
        location=location,
        node_pools=pools,
        autopilot=SimpleNamespace(enabled=autopilot),
        autoscaling=SimpleNamespace(enable_node_autoprovisioning=autoprovisioning),
    )


def _link(cluster: str) -> str:
    return _LINK.removesuffix("/c") + f"/{cluster}"


def _operation(kind: str, target: str) -> SimpleNamespace:
    return SimpleNamespace(
        name="operation-1", status="RUNNING", operation_type=kind, target_link=target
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
    compute.InstanceGroupManagersClient = lambda: Groups(world)  # type: ignore[attr-defined]
    compute.ZoneOperationsClient = lambda: ZoneOperations(world)  # type: ignore[attr-defined]
    compute.Operation = SimpleNamespace(  # type: ignore[attr-defined]
        Status=SimpleNamespace(DONE="DONE")
    )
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
    assert world.deadline == module.DEADLINE_SECONDS

    def sleep(seconds: float) -> None:
        # A wait that misses the deadline fails here instead of running on.
        assert world.clock < 2 * world.deadline
        world.clock += seconds

    # A simulated clock, so waits up to the deadline take no time.
    monkeypatch.setattr(module.time, "sleep", sleep)
    monkeypatch.setattr(module.time, "monotonic", lambda: world.clock)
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

    assert world.calls == [
        ("stop", "us-central1-a", "vm"),
        ("list", "projects/synthetic-project/locations/-"),
        ("autoscaling", f"{_POOL}/system", {"enabled": False}),
        ("resize", "us-central1-a", "system-group", 0),
        ("poll", "resize-system-group"),
        ("resize", "us-central1-a", "gpu-group", 0),
        ("poll", "resize-gpu-group"),
        ("poll", "stop-vm"),
    ]
    assert world.group_sizes == {"system-group": 0, "gpu-group": 0}
    assert world.instance_listings == {"system-group": 1, "gpu-group": 1}


def test_every_instance_group_of_a_pool_is_resized(function: ModuleType, world: World) -> None:
    other = _GROUPS.replace("us-central1-a", "us-central1-b")
    groups = [f"{_GROUPS}/instanceGroupManagers/gpu-a", f"{other}/instanceGroupManagers/gpu-b"]
    world.clusters = [_cluster("c", [_pool("gpu", autoscaled=False, groups=groups)])]
    world.group_sizes = {"gpu-a": 1, "gpu-b": 2}
    world.group_zones = {"gpu-b": "us-central1-b"}

    function.enforce_limit(_event())

    assert [call for call in world.calls if call[0] == "resize"] == [
        ("resize", "us-central1-a", "gpu-a", 0),
        ("resize", "us-central1-b", "gpu-b", 0),
    ]
    assert world.instance_listings == {"gpu-a": 1, "gpu-b": 1}


def test_starting_vms_are_stopped(function: ModuleType, world: World) -> None:
    world.instances = [
        (
            "zones/us-central1-a",
            SimpleNamespace(
                instances=[
                    _instance("provisioning", status="PROVISIONING"),
                    _instance("staging", status="STAGING"),
                    _instance("repairing", status="REPAIRING"),
                    _instance("stopping", status="STOPPING"),
                ]
            ),
        )
    ]

    function.enforce_limit(_event())

    stopped = [call[2] for call in world.calls if call[0] == "stop"]
    assert stopped == ["provisioning", "staging", "repairing"]


def test_a_stop_that_fails_after_the_request_fails(
    function: ModuleType, world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    world.failing_operations = {"stop-vm"}

    with pytest.raises(RuntimeError, match=r"not suspended: vm$"):
        function.enforce_limit(_event())

    # The node pools are suspended before the stops are waited for.
    poll = world.calls.index(("poll", "stop-vm"))
    assert [call[0] for call in world.calls[poll:]] == ["poll"]
    assert world.kinds().count("resize") == 2
    assert "VM vm was not stopped: operation stop-vm failed" in capsys.readouterr().out


def test_a_stop_still_running_at_the_deadline_fails(function: ModuleType, world: World) -> None:
    world.running_operations = {"stop-vm"}

    with pytest.raises(RuntimeError, match=r"not suspended: vm$"):
        function.enforce_limit(_event())

    assert world.clock > world.deadline


def test_stops_requested_before_a_failed_page_are_waited_for(
    function: ModuleType, world: World
) -> None:
    world.instance_pages_before_error = 1
    world.failing_operations = {"stop-vm"}

    with pytest.raises(RuntimeError, match=r"not suspended: VM listing, vm$"):
        function.enforce_limit(_event())

    assert ("poll", "stop-vm") in world.calls


def test_a_refused_stop_fails_and_the_pools_are_still_suspended(
    function: ModuleType, world: World
) -> None:
    world.refused_stops = {"vm"}

    with pytest.raises(RuntimeError, match=r"not suspended: vm$"):
        function.enforce_limit(_event())

    assert world.kinds().count("resize") == 2


def test_a_pool_with_one_group_above_zero_is_resized(function: ModuleType, world: World) -> None:
    other = _GROUPS.replace("us-central1-a", "us-central1-b")
    groups = [f"{_GROUPS}/instanceGroupManagers/gpu-a", f"{other}/instanceGroupManagers/gpu-b"]
    world.clusters = [_cluster("c", [_pool("gpu", autoscaled=False, groups=groups)])]
    world.group_sizes = {"gpu-a": 0, "gpu-b": 1}
    world.group_zones = {"gpu-b": "us-central1-b"}

    function.enforce_limit(_event())

    assert world.kinds().count("resize") == 2
    assert world.group_sizes == {"gpu-a": 0, "gpu-b": 0}


def test_slow_vm_stop_requests_leave_time_for_gke(function: ModuleType, world: World) -> None:
    names = [f"vm-{number}" for number in range(80)]
    world.instances = [
        ("zones/us-central1-a", SimpleNamespace(instances=[_instance(name) for name in names]))
    ]
    world.timed_out_stops = set(names)

    with pytest.raises(RuntimeError, match="not suspended") as error:
        function.enforce_limit(_event())

    assert ("resize", "us-central1-a", "system-group", 0) in world.calls
    assert ("resize", "us-central1-a", "gpu-group", 0) in world.calls
    assert [call[2] for call in world.calls if call[0] == "stop"] == names[:2]
    assert str(error.value) == "not suspended: vm-0, vm-1, remaining VM stop requests"
    assert world.clock < function.DEADLINE_SECONDS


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
    assert ("resize", "us-central1-a", "gpu-group", 0) in world.calls
    assert ("resize", "us-central1-a", "system-group", 0) not in world.calls


def test_a_finished_operation_with_an_error_fails(function: ModuleType, world: World) -> None:
    world.error = SimpleNamespace(code=9, message="quota")

    with pytest.raises(RuntimeError, match=r"not suspended: c/system$"):
        function.enforce_limit(_event())

    assert ("resize", "us-central1-a", "system-group", 0) not in world.calls


def test_a_failed_resize_fails_the_pool(function: ModuleType, world: World) -> None:
    world.failing_operations = {"resize-system-group", "resize-gpu-group"}

    with pytest.raises(RuntimeError, match=r"not suspended: c/system, c/gpu$"):
        function.enforce_limit(_event())

    assert world.instance_listings == {}


def test_a_target_size_that_stays_above_zero_fails_the_pool(
    function: ModuleType, world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    world.sizes_not_taken = {"gpu-group"}

    with pytest.raises(RuntimeError, match=r"not suspended: c/gpu$"):
        function.enforce_limit(_event())

    message = "Node pool c/gpu was not suspended: an instance group does not have a target size"
    assert message in capsys.readouterr().out

    assert ("resize", "us-central1-a", "gpu-group", 0) in world.calls
    assert "gpu-group" not in world.instance_listings


def test_a_target_size_raised_during_the_removal_fails_the_pool(
    function: ModuleType, world: World
) -> None:
    world.raised_during_wait = "gpu-group"
    world.instances_remain = {"gpu-group": 1}

    with pytest.raises(RuntimeError, match=r"not suspended: c/gpu$"):
        function.enforce_limit(_event())

    assert world.instance_listings == {"system-group": 1, "gpu-group": 1}


def test_the_function_waits_until_no_instance_remains(function: ModuleType, world: World) -> None:
    world.instances_remain = {"system-group": 3, "gpu-group": 3}

    function.enforce_limit(_event())

    assert world.instance_listings == {"system-group": 4, "gpu-group": 4}
    assert world.clock < function.DEADLINE_SECONDS


def test_instances_still_present_at_the_deadline_fail(
    function: ModuleType, world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    world.instances_remain = {"system-group": None, "gpu-group": None}

    with pytest.raises(RuntimeError, match=r"not suspended: c/system, c/gpu$"):
        function.enforce_limit(_event())

    assert world.clock > function.DEADLINE_SECONDS
    message = "Node pool c/gpu was not suspended: its instances are not known to be gone."
    assert message in capsys.readouterr().out


def test_an_instance_left_in_the_second_group_fails_the_pool(
    function: ModuleType, world: World
) -> None:
    other = _GROUPS.replace("us-central1-a", "us-central1-b")
    groups = [f"{_GROUPS}/instanceGroupManagers/gpu-a", f"{other}/instanceGroupManagers/gpu-b"]
    world.clusters = [_cluster("c", [_pool("gpu", autoscaled=False, groups=groups)])]
    world.group_sizes = {"gpu-a": 1, "gpu-b": 1}
    world.group_zones = {"gpu-b": "us-central1-b"}
    world.instances_remain = {"gpu-b": None}

    with pytest.raises(RuntimeError, match=r"not suspended: c/gpu$"):
        function.enforce_limit(_event())

    assert world.instance_listings["gpu-a"] > 1
    assert world.instance_listings["gpu-b"] == world.instance_listings["gpu-a"]


def test_groups_unreadable_until_the_deadline_fail_the_pool(
    function: ModuleType, world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    world.clusters = [_cluster("c", [_pool("gpu", autoscaled=False)])]
    # The reads before and after the resize succeed; every read in the wait fails.
    world.reads_fail_from = 3

    with pytest.raises(RuntimeError, match=r"not suspended: c/gpu$"):
        function.enforce_limit(_event())

    assert world.clock > function.DEADLINE_SECONDS
    output = capsys.readouterr().out
    assert "Node pool c/gpu: the instance groups could not be read" in output
    assert "Node pool c/gpu was not suspended: its instances are not known to be gone." in output


def test_a_pool_without_an_instance_group_fails(function: ModuleType, world: World) -> None:
    world.clusters = [
        _cluster(
            "c", [_pool("system", autoscaled=False), _pool("gpu", autoscaled=False, groups=[])]
        )
    ]

    with pytest.raises(RuntimeError, match=r"not suspended: c/gpu$"):
        function.enforce_limit(_event())

    assert world.kinds() == ["stop", "list", "resize"]


def test_an_autopilot_cluster_is_skipped(function: ModuleType, world: World) -> None:
    world.clusters = [_cluster("auto", [_pool("p", autoscaled=True)], autopilot=True)]

    function.enforce_limit(_event())

    assert world.kinds() == ["stop", "list"]


def test_a_failed_vm_listing_still_suspends_the_clusters(
    function: ModuleType, world: World
) -> None:
    world.instance_pages_before_error = 0

    with pytest.raises(RuntimeError, match=r"not suspended: VM listing$"):
        function.enforce_limit(_event())

    assert world.kinds().count("resize") == 2


def test_a_failed_cluster_listing_still_stops_the_vms(function: ModuleType, world: World) -> None:
    world.cluster_listing_error = True

    with pytest.raises(RuntimeError, match=r"not suspended: cluster listing$"):
        function.enforce_limit(_event())

    assert ("stop", "us-central1-a", "vm") in world.calls


def test_a_regional_cluster_is_addressed_by_its_region(function: ModuleType, world: World) -> None:
    world.clusters = [_cluster("c", [_pool("system", autoscaled=True)], location="us-central1")]

    function.enforce_limit(_event())

    regional = "projects/synthetic-project/locations/us-central1"
    assert world.operation_listings == [regional]
    assert world.cluster_reads == [f"{regional}/clusters/c"]
    pool = f"{regional}/clusters/c/nodePools/system"
    assert ("autoscaling", pool, {"enabled": False}) in world.calls
    assert ("resize", "us-central1-a", "system-group", 0) in world.calls


def test_node_autoprovisioning_is_reported_and_the_pools_still_suspended(
    function: ModuleType, world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    world.clusters = [_cluster("c", [_pool("system", autoscaled=False)], autoprovisioning=True)]

    function.enforce_limit(_event())

    assert "node auto-provisioning" in capsys.readouterr().out
    assert ("resize", "us-central1-a", "system-group", 0) in world.calls


def test_an_unparsable_publish_time_does_not_drop_the_notification(
    function: ModuleType, world: World
) -> None:
    event = _event()
    event.data["message"]["publishTime"] = "yesterday"

    function.enforce_limit(event)

    assert ("resize", "us-central1-a", "gpu-group", 0) in world.calls


def test_autoscaling_still_being_disabled_at_the_deadline_fails_the_pool(
    function: ModuleType, world: World
) -> None:
    world.operations_never_end = True

    with pytest.raises(RuntimeError, match=r"not suspended: c/system$"):
        function.enforce_limit(_event())

    # The GPU pool has no autoscaling and needs no GKE operation.
    assert ("resize", "us-central1-a", "gpu-group", 0) in world.calls
    assert world.clock > function.DEADLINE_SECONDS


def test_a_retried_delivery_waits_for_the_running_operation(
    function: ModuleType, world: World
) -> None:
    world.clusters = [
        _cluster("c", [_pool("system", autoscaled=False), _pool("gpu", autoscaled=False)])
    ]
    world.operations = [_operation("SET_NODE_POOL_AUTOSCALING", f"{_LINK}/nodePools/system")]
    world.operations_finish_after = 2
    world.group_sizes = {"system-group": 0, "gpu-group": 0}

    function.enforce_limit(_event())

    assert len(world.operation_listings) == 3
    assert "resize" not in world.kinds()


def test_a_pool_at_zero_without_autoscaling_is_left_alone(
    function: ModuleType, world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    world.clusters = [
        _cluster("c", [_pool("system", autoscaled=False), _pool("gpu", autoscaled=False)])
    ]
    # An operation that does not end does not block pools that are already at zero.
    world.operations = [_operation("UPGRADE_MASTER", _LINK)]
    world.group_sizes = {"system-group": 0, "gpu-group": 0}

    function.enforce_limit(_event())

    assert world.kinds() == ["stop", "list"]
    # A pool at zero is still checked for instances.
    assert world.instance_listings == {"system-group": 1, "gpu-group": 1}
    assert "Node pool c/system is already at zero." in capsys.readouterr().out


def test_a_pool_at_zero_that_still_has_an_instance_fails(
    function: ModuleType, world: World
) -> None:
    world.clusters = [_cluster("c", [_pool("gpu", autoscaled=False)])]
    world.group_sizes = {"gpu-group": 0}
    world.instances_remain = {"gpu-group": None}

    with pytest.raises(RuntimeError, match=r"not suspended: c/gpu$"):
        function.enforce_limit(_event())

    assert "resize" not in world.kinds()


def test_a_pool_at_zero_with_autoscaling_enabled_again_is_suspended(
    function: ModuleType, world: World
) -> None:
    world.group_sizes = {"system-group": 0, "gpu-group": 0}

    function.enforce_limit(_event())

    assert world.changes()[2:] == [
        ("autoscaling", f"{_POOL}/system", {"enabled": False}),
        ("resize", "us-central1-a", "system-group", 0),
    ]


def test_a_running_operation_blocks_a_pool_not_at_zero(function: ModuleType, world: World) -> None:
    world.clusters = [
        _cluster("c", [_pool("system", autoscaled=False), _pool("gpu", autoscaled=False)])
    ]
    world.operations = [_operation("SET_NODE_POOL_AUTOSCALING", f"{_LINK}/nodePools/system")]
    world.group_sizes = {"system-group": 2, "gpu-group": 0}

    with pytest.raises(RuntimeError, match=r"not suspended: c/system$"):
        function.enforce_limit(_event())

    assert "resize" not in world.kinds()


def test_the_cluster_is_read_again_after_the_wait(function: ModuleType, world: World) -> None:
    world.clusters = [
        _cluster("c", [_pool("system", autoscaled=False), _pool("gpu", autoscaled=False)])
    ]
    world.operations = [_operation("UPGRADE_MASTER", _LINK)]
    world.operations_finish_after = 1
    world.group_sizes = {"system-group": 0, "gpu-group": 0}
    # Autoscaling of the system pool was enabled again while the function waited.
    world.cluster_after_wait = _cluster(
        "c", [_pool("system", autoscaled=True), _pool("gpu", autoscaled=False)]
    )

    function.enforce_limit(_event())

    assert world.cluster_reads == ["projects/synthetic-project/locations/us-central1-a/clusters/c"]
    assert world.changes()[-2:] == [
        ("autoscaling", f"{_POOL}/system", {"enabled": False}),
        ("resize", "us-central1-a", "system-group", 0),
    ]


def test_another_running_operation_blocks_the_pools_and_fails(
    function: ModuleType, world: World
) -> None:
    world.operations = [_operation("UPGRADE_MASTER", _LINK)]

    with pytest.raises(RuntimeError, match="c/system, c/gpu"):
        function.enforce_limit(_event())

    assert "resize" not in world.kinds()
    assert "autoscaling" not in world.kinds()


def test_operations_of_another_cluster_do_not_block(function: ModuleType, world: World) -> None:
    world.operations = [_operation("UPGRADE_MASTER", f"{_LINK}-other")]

    function.enforce_limit(_event())

    assert world.kinds().count("resize") == 2


@pytest.mark.parametrize("sizes", [{"system-group": 1, "gpu-group": None}, None])
def test_an_unreadable_group_size_resizes_the_pool_again(
    function: ModuleType, world: World, sizes: dict[str, int | None] | None
) -> None:
    world.clusters = [_cluster("c", [_pool("gpu", autoscaled=False)])]
    if sizes is None:
        world.failing_reads = {1}
    else:
        world.group_sizes = sizes

    function.enforce_limit(_event())

    assert ("resize", "us-central1-a", "gpu-group", 0) in world.calls


def test_an_unreadable_group_during_the_removal_is_read_again(
    function: ModuleType, world: World
) -> None:
    world.clusters = [_cluster("c", [_pool("gpu", autoscaled=False)])]
    # The reads before and after the resize succeed; the first read in the wait fails.
    world.failing_reads = {3}

    function.enforce_limit(_event())

    assert world.group_reads == 4
    assert world.instance_listings == {"gpu-group": 1}


def _two_clusters(world: World) -> None:
    world.clusters = [
        _cluster("a", [_pool("a-pool", autoscaled=False)]),
        _cluster("b", [_pool("b-pool", autoscaled=False)]),
    ]
    world.group_sizes = {"a-pool-group": 1, "b-pool-group": 1}


def test_a_cluster_that_cannot_be_read_does_not_skip_the_others(
    function: ModuleType, world: World
) -> None:
    _two_clusters(world)
    world.unreadable_clusters = {"a"}

    with pytest.raises(RuntimeError, match=r"not suspended: a$"):
        function.enforce_limit(_event())

    assert ("resize", "us-central1-a", "b-pool-group", 0) in world.calls
    # The removal of the other cluster's instances is still waited for.
    assert world.instance_listings == {"b-pool-group": 1}


def test_a_busy_cluster_does_not_delay_the_others(function: ModuleType, world: World) -> None:
    _two_clusters(world)
    world.operations = [_operation("UPGRADE_MASTER", _link("a"))]

    with pytest.raises(RuntimeError, match=r"not suspended: a/a-pool$"):
        function.enforce_limit(_event())

    assert world.resize_times == {"b-pool-group": 0}
    assert world.clock > world.deadline


def test_a_busy_cluster_is_suspended_once_its_operation_ends(
    function: ModuleType, world: World
) -> None:
    _two_clusters(world)
    world.operations = [_operation("UPGRADE_MASTER", _link("a"))]
    world.operations_finish_after = 2

    function.enforce_limit(_event())

    assert world.resize_times == {"b-pool-group": 0, "a-pool-group": 5}


def test_an_autopilot_cluster_does_not_skip_a_standard_cluster(
    function: ModuleType, world: World
) -> None:
    world.clusters = [
        _cluster("auto", [_pool("p", autoscaled=True)], autopilot=True),
        _cluster("c", [_pool("system", autoscaled=True), _pool("gpu", autoscaled=False)]),
    ]

    function.enforce_limit(_event())

    assert world.kinds().count("resize") == 2


def test_a_cluster_listing_with_missing_zones_fails_and_suspends_the_rest(
    function: ModuleType, world: World
) -> None:
    world.missing_cluster_zones = ["us-east1-b"]

    with pytest.raises(RuntimeError, match=r"not suspended: cluster listing$"):
        function.enforce_limit(_event())

    assert world.kinds().count("resize") == 2


def test_an_operation_listing_with_missing_zones_fails_the_cluster(
    function: ModuleType, world: World
) -> None:
    world.missing_operation_zones = ["us-central1-a"]

    with pytest.raises(RuntimeError, match=r"not suspended: c$"):
        function.enforce_limit(_event())

    assert "resize" not in world.kinds()
