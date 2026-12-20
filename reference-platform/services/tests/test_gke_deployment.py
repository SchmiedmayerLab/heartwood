# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""Tests of the GKE deploy and remove commands against simulated tofu, gcloud, kubectl and helm."""

from __future__ import annotations

import importlib.util
import json
import socket
import ssl
import subprocess
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
import yaml

_TOOLS = Path(__file__).resolve().parents[2] / "tools"
_PROJECT = "synthetic-project"
_CLUSTER = "heartwood-reference"
_LOCATION = "us-central1-a"
_CONTEXT = f"gke_{_PROJECT}_{_LOCATION}_{_CLUSTER}"
_ADDRESS = "203.0.113.7"
_ACCOUNT = f"{_CLUSTER}-dns01@{_PROJECT}.iam.gserviceaccount.com"


@pytest.fixture(autouse=True)
def _offline(monkeypatch: pytest.MonkeyPatch) -> None:
    """Refuse every network connection, so no test reaches a real address."""

    def refuse(*_: Any, **__: Any) -> Any:  # noqa: ANN401
        raise AssertionError("a test tried to open a network connection")

    monkeypatch.setattr(socket, "create_connection", refuse)


def _load(name: str) -> ModuleType:
    if str(_TOOLS) not in sys.path:
        sys.path.insert(0, str(_TOOLS))
    specification = importlib.util.spec_from_file_location(name, _TOOLS / f"{name}.py")
    assert specification is not None
    assert specification.loader is not None
    module = importlib.util.module_from_spec(specification)
    # Dataclasses look up their module while the module runs.
    sys.modules[name] = module
    specification.loader.exec_module(module)
    return module


gke_project = sys.modules.get("gke_project") or _load("gke_project")
gke_deployment = _load("gke_deployment")
Result = gke_project.Result


def _ok(stdout: str = "") -> Any:  # noqa: ANN401
    return Result(0, stdout, "")


def _fail(stderr: str = "failed", status: int = 1) -> Any:  # noqa: ANN401
    return Result(status, "", stderr)


def _group_name(pool: str) -> str:
    return f"gke-{_CLUSTER}-{pool}-grp"


def _flag(arguments: list[str], name: str) -> str:
    prefix = f"--{name}="
    return next(item.removeprefix(prefix) for item in arguments if item.startswith(prefix))


class FakeCloud:
    """A project with its OpenTofu state, cluster and release, and a record of every call."""

    def __init__(self) -> None:
        self.applied = False
        self.variables: dict[str, str] = {}
        self.release: list[dict[str, Any]] = []
        self.namespaces: set[str] = {"default", "kube-system"}
        self.volumes = 0
        self.balancer = False
        self.cluster_gone = False
        self.cluster_status = "RUNNING"
        self.leftover_disks: list[dict[str, Any]] = []
        self.calls: list[list[str]] = []
        self.failures: dict[str, Any] = {}
        self.interrupt_helm = False
        self.handshake_failures = 0
        self.handshake_error: OSError | None = None
        self.release_values: dict[str, Any] = {
            "console": {"host": "console.sessions.heartwood.test"}
        }
        # Each node pool's autoscaling and its one instance group's target size and
        # instances; the system pool runs one node.
        self.pools: dict[str, dict[str, Any]] = {
            "system": {"enabled": True, "bounds": (1, 3), "target": 1, "instances": 1},
            "gpu-l4-spot": {"enabled": True, "bounds": (0, 1), "target": 0, "instances": 0},
        }
        # Whether the autoscaler adds a system node for the pending pods once autoscaling
        # is enabled, and the instance listings that still show a removed instance.
        self.autoscaler_adds = True
        self.removal_listings = 0
        # A pool whose target size something raises again after a resize to zero, whether
        # a resized group's instances join the cluster, and whether groups report a size.
        self.raised_pool = ""
        self.nodes_join = True
        self.sizes_reported = True
        # A pool that reports no instance group, while its instances still run.
        self.ungrouped_pool = ""

    def handshake(self, address: str, host: str, verify: bool) -> str:
        """Answer a TLS handshake with the data plane once its load balancer exists."""
        self.calls.append(["tls", address, host, str(verify)])
        if self.handshake_error is not None:
            raise self.handshake_error
        if not self.balancer or self.handshake_failures:
            self.handshake_failures = max(self.handshake_failures - 1, 0)
            raise ConnectionRefusedError("connection refused")
        return "TLSv1.3"

    # Dispatch.

    def __call__(self, arguments: list[str]) -> Any:  # noqa: ANN401
        self.calls.append(arguments)
        joined = " ".join(arguments)
        for key, result in self.failures.items():
            if key in joined:
                return result
        handler = {
            "tofu": self._tofu,
            "gcloud": self._gcloud,
            "kubectl": self._kubectl,
            "helm": self._helm,
            "bash": self._bash,
        }[arguments[0]]
        return handler(arguments[1:])

    def commands(self, tool: str) -> list[str]:
        return [" ".join(call[1:]) for call in self.calls if call[0] == tool]

    def index(self, fragment: str) -> int:
        return next(i for i, call in enumerate(self.calls) if fragment in " ".join(call))

    # OpenTofu.

    def _requested(self, arguments: list[str]) -> dict[str, str]:
        return dict(
            arguments[i + 1].split("=", 1) for i, item in enumerate(arguments) if item == "-var"
        )

    def _tofu(self, arguments: list[str]) -> Any:  # noqa: ANN401
        assert arguments[0].startswith("-chdir=")
        command = arguments[1]
        if command == "init":
            assert f"-backend-config=bucket={_PROJECT}-heartwood-state" in arguments
            return _ok()
        if command == "plan":
            self.planned = self._requested(arguments)
            Path(next(a for a in arguments if a.startswith("-out=")).removeprefix("-out=")).touch()
            return Result(0 if self.applied and self.planned == self.variables else 2, "", "")
        if command == "show" and len(arguments) == 3:
            # The state, whose node pools hold the configured bounds.
            plan = self._plan() if self.applied else {"planned_values": {}}
            return _ok(json.dumps({"values": plan["planned_values"]}))
        if command == "show":
            return _ok(json.dumps(self._plan()))
        if command == "apply":
            self.applied = True
            self.variables = self.planned
            return _ok()
        if command == "state":
            return _ok("google_container_cluster.platform\n" if self.applied else "")
        if command == "output":
            return _ok(json.dumps(self._outputs()))
        if command == "destroy":
            self.applied = False
            self.variables = {}
            return _ok()
        raise AssertionError(f"unexpected tofu {arguments}")

    def _outputs(self) -> dict[str, Any]:
        if not self.applied:
            return {}
        account = _ACCOUNT if self.variables.get("dns_zone") else ""
        values = {
            "cluster_name": _CLUSTER,
            "cluster_location": _LOCATION,
            "gateway_address": _ADDRESS,
            "pod_address_range": "10.20.0.0/16",
            "pod_pids_limit": 4096,
            "dns01_service_account": account,
        }
        return {name: {"value": value} for name, value in values.items()}

    def _plan(self) -> dict[str, Any]:
        resources = [
            {
                "type": "google_container_cluster",
                "address": "google_container_cluster.platform",
                "values": {
                    "name": _CLUSTER,
                    "location": _LOCATION,
                    "master_auth": [{"cluster_ca_certificate": "synthetic-ca"}],
                },
            },
            {
                "type": "google_container_node_pool",
                "values": {
                    "name": "system",
                    "location": _LOCATION,
                    "autoscaling": [{"min_node_count": 1, "max_node_count": 3}],
                    "node_config": [{"machine_type": "t2d-standard-8", "spot": False}],
                },
            },
            {
                "type": "google_container_node_pool",
                "values": {
                    "name": "gpu-l4-spot",
                    "location": _LOCATION,
                    "autoscaling": [{"min_node_count": 0, "max_node_count": 1}],
                    "node_config": [{"machine_type": "g2-standard-8", "spot": True}],
                },
            },
            {"type": "google_compute_address", "values": {"name": f"{_CLUSTER}-gateway"}},
        ]
        unchanged = self.applied and self.planned == self.variables
        actions = ["no-op"] if unchanged else ["create"]
        return {
            "planned_values": {"root_module": {"resources": resources}},
            "resource_changes": [
                {"address": f"{item['type']}.x", "change": {"actions": actions}}
                for item in resources
            ],
        }

    # gcloud.

    def _gcloud(self, arguments: list[str]) -> Any:  # noqa: ANN401
        command = " ".join(arguments[:3])
        if command.startswith("services list"):
            return _ok("compute.googleapis.com\ncontainer.googleapis.com\n")
        if command == "container clusters get-credentials":
            assert self.applied
            return _ok()
        if command == "container clusters describe":
            if not self.applied:
                return _fail("not found")
            return _ok(
                json.dumps(self._clusters()[0]) if "--format=json" in arguments else _CLUSTER
            )
        if command == "container clusters update":
            pool = self.pools[_flag(arguments, "node-pool")]
            pool["enabled"] = "--enable-autoscaling" in arguments
            if pool["enabled"]:
                pool["bounds"] = (
                    int(_flag(arguments, "min-nodes")),
                    int(_flag(arguments, "max-nodes")),
                )
                if self.autoscaler_adds and pool["bounds"][0] and not pool["instances"]:
                    pool["target"] = pool["instances"] = pool["bounds"][0]
            return _ok()
        if command == "compute instance-groups managed":
            return self._group(arguments[3], arguments[4], arguments)
        if command == "container clusters list":
            return _ok(json.dumps(self._clusters()))
        if command.startswith("logging read"):
            return _fail("denied")
        listed = {
            "compute instances list": self._instances,
            "compute disks list": self._disks,
            "compute addresses list": self._addresses,
            "compute forwarding-rules list": self._rules,
        }
        if command in listed:
            return _ok(json.dumps(listed[command]()))
        raise AssertionError(f"unexpected gcloud {arguments}")

    def _group(self, verb: str, name: str, arguments: list[str]) -> Any:  # noqa: ANN401
        assert _flag(arguments, "zone") == _LOCATION
        assert _flag(arguments, "project") == _PROJECT
        (pool,) = [item for key, item in self.pools.items() if _group_name(key) == name]
        if verb == "describe":
            group = {"name": name, "targetSize": pool["target"]}
            if not self.sizes_reported:
                del group["targetSize"]
            return _ok(json.dumps(group))
        if verb == "resize":
            pool["target"] = int(_flag(arguments, "size"))
            if _group_name(self.raised_pool) == name:
                pool["target"] = 1
            if (pool["target"] or not self.removal_listings) and self.nodes_join:
                pool["instances"] = pool["target"]
            return _ok()
        if verb == "list-instances":
            if not pool["target"] and pool["instances"]:
                self.removal_listings -= 1
                if self.removal_listings <= 0:
                    pool["instances"] = 0
            return _ok(json.dumps([{"instance": name} for _ in range(pool["instances"])]))
        raise AssertionError(f"unexpected instance group command {arguments}")

    def _clusters(self) -> list[dict[str, Any]]:
        if not self.applied or self.cluster_gone:
            return []
        prefix = f"https://www.googleapis.com/compute/v1/projects/{_PROJECT}/zones/{_LOCATION}"
        return [
            {
                "name": _CLUSTER,
                "location": _LOCATION,
                "status": self.cluster_status,
                "masterAuth": {"clusterCaCertificate": "synthetic-ca"},
                "nodePools": [
                    {
                        "name": name,
                        "config": {"machineType": "t2d-standard-8"},
                        "autoscaling": {
                            "enabled": pool["enabled"],
                            "minNodeCount": pool["bounds"][0],
                            "maxNodeCount": pool["bounds"][1],
                        }
                        if pool["enabled"]
                        else {},
                        "instanceGroupUrls": []
                        if name == self.ungrouped_pool
                        else [f"{prefix}/instanceGroupManagers/{_group_name(name)}"],
                    }
                    for name, pool in self.pools.items()
                ],
            }
        ]

    def _instances(self) -> list[dict[str, Any]]:
        if not self.applied:
            return []
        return [
            {
                "name": f"gke-{_CLUSTER}-{name}-{index}",
                "machineType": "zones/us-central1-a/machineTypes/t2d-standard-8",
                "zone": "zones/us-central1-a",
                "status": "RUNNING",
                "labels": {
                    "goog-k8s-cluster-name": _CLUSTER,
                    "goog-k8s-node-pool-name": name,
                },
            }
            for name, pool in self.pools.items()
            for index in range(pool["instances"])
        ]

    def _disks(self) -> list[dict[str, Any]]:
        disks = list(self.leftover_disks)
        if self.applied:
            disks.append(
                {
                    "name": f"gke-{_CLUSTER}-system-1",
                    "type": "diskTypes/pd-balanced",
                    "zone": "zones/us-central1-a",
                    "sizeGb": "100",
                }
            )
        return disks

    def _addresses(self) -> list[dict[str, Any]]:
        if not self.applied:
            return []
        status = "IN_USE" if self.balancer else "RESERVED"
        return [{"name": f"{_CLUSTER}-gateway", "address": _ADDRESS, "status": status}]

    def _rules(self) -> list[dict[str, Any]]:
        if not self.balancer:
            return []
        return [{"name": "a1b2c3", "region": "regions/us-central1", "IPAddress": _ADDRESS}]

    # kubectl, helm and the cluster scripts.

    def _kubectl(self, arguments: list[str]) -> Any:  # noqa: ANN401
        assert arguments[:2] == ["--context", _CONTEXT]
        rest = arguments[2:]
        joined = " ".join(rest)
        if "get service heartwood-sessions-gateway" in joined:
            return _ok(_ADDRESS if self.balancer else "")
        if rest[:2] == ["get", "namespaces"]:
            items = [{"metadata": {"name": name}} for name in sorted(self.namespaces)]
            return _ok(json.dumps({"items": items}))
        if rest[:2] == ["get", "nodes"]:
            ready = {"type": "Ready", "status": "True"}
            count = sum(pool["instances"] for pool in self.pools.values())
            nodes = [{"status": {"conditions": [ready]}} for _ in range(count)]
            return _ok(json.dumps({"items": nodes}))
        if "get statefulsets" in joined:
            return _ok("heartwood-control heartwood-data postgresql")
        if rest[1] == "get" and rest[2] in ("deployment", "statefulset"):
            # A writer by name, which no backup left stopped.
            assert "--ignore-not-found" in rest
            return _ok()
        if "rollout status" in joined:
            return _ok()
        if rest[:2] == ["get", "persistentvolumes"]:
            items = [{"metadata": {"name": f"pvc-{i}"}} for i in range(self.volumes)]
            return _ok(json.dumps({"items": items}))
        if rest[:2] == ["delete", "namespace"]:
            self.namespaces -= set(rest[2:])
            if not self.namespaces & {"heartwood-platform", "heartwood-sessions"}:
                self.volumes = 0
            return _ok()
        if rest[0] == "apply":
            manifest = json.loads(Path(_flag(rest, "filename")).read_text())
            self.certificate = manifest["items"][1]
            self.namespaces.add("heartwood-platform")
            return _ok()
        if "wait" in rest:
            return _ok()
        raise AssertionError(f"unexpected kubectl {arguments}")

    def _helm(self, arguments: list[str]) -> Any:  # noqa: ANN401
        if arguments[0] == "template":
            # The render before the question needs no cluster.
            assert "--kube-context" not in arguments
            return _ok("kind: Synthetic\n")
        assert arguments[:2] == ["--kube-context", _CONTEXT]
        assert arguments[-2:] == ["--namespace", "heartwood-platform"]
        command = arguments[2]
        if command == "history":
            if not self.release:
                return _fail("release: not found")
            return _ok(json.dumps(self.release[-1:]))
        if command == "get":
            assert arguments[3:6] == ["values", "heartwood-platform", "--all"]
            return _ok(json.dumps(self.release_values))
        if command == "status":
            return _ok() if self.release else _fail("release: not found")
        if command == "upgrade":
            self.values = [
                Path(arguments[i + 1]).read_text()
                for i, item in enumerate(arguments)
                if item == "--values"
            ]
            description = _flag(arguments, "description")
            if self.interrupt_helm:
                status = "pending-upgrade" if self.release else "pending-install"
                self.release.append({"status": status, "description": description})
                raise KeyboardInterrupt
            self.release.append({"status": "deployed", "description": description})
            self.namespaces |= {"heartwood-platform", "heartwood-sessions", "hw-s-session"}
            self.volumes = 3
            self.balancer = True
            return _ok()
        if command == "rollback":
            self.release.append({"status": "deployed", "description": "rolled back"})
            return _ok()
        if command == "uninstall":
            self.release = []
            return _ok()
        raise AssertionError(f"unexpected helm {arguments}")

    def _bash(self, arguments: list[str]) -> Any:  # noqa: ANN401
        script = Path(arguments[0]).name
        assert arguments[1] == _CONTEXT
        if script == "remove-prerequisites.sh":
            self.balancer = False
        return _ok()


class Prompt:
    def __init__(self, answer: str | None) -> None:
        self.answer = answer
        self.questions: list[str] = []

    def __call__(self, question: str) -> str | None:
        self.questions.append(question)
        return self.answer


def _run(
    cloud: FakeCloud,
    tmp_path: Path,
    command: str,
    *extra: str,
    answer: str | None = "y",
) -> tuple[int, list[str], Prompt]:
    images = tmp_path / "images.yaml"
    images.write_text("images: {platformServices: registry.example.test/services@sha256:0}\n")
    values = tmp_path / "deployment.yaml"
    values.write_text("projects: []\n")
    argv = [command, "--project", _PROJECT, *extra]
    if command == "deploy":
        argv += ["--images", str(images), "--values", str(values)]
    arguments = gke_deployment.parse(argv)
    options = gke_deployment.Options(
        project=arguments.project,
        yes=arguments.yes,
        images=getattr(arguments, "images", None),
        values=tuple(getattr(arguments, "values", [])),
        dns_zone=getattr(arguments, "dns_zone", ""),
        dns_name=getattr(arguments, "dns_name", ""),
        staging_certificate=getattr(arguments, "staging_certificate", False),
        state_prefix=arguments.state_prefix,
    )
    lines: list[str] = []
    prompt = Prompt(answer)
    deployment = gke_deployment.Deployment(
        options,
        cloud,
        cloud,
        ask=prompt,
        out=lines.append,
        sleep=lambda _: None,
        handshake=cloud.handshake,
    )
    status = getattr(deployment, command)()
    return status, lines, prompt


def test_a_first_deploy_runs_every_step_in_order_after_showing_the_cost(tmp_path: Path) -> None:
    cloud = FakeCloud()
    status, lines, prompt = _run(cloud, tmp_path, "deploy")
    assert status == 0
    assert len(prompt.questions) == 1
    order = [
        "tofu -chdir",
        "plan",
        "apply",
        "get-credentials",
        "install-prerequisites.sh",
        "check-node-requirements.sh",
        "upgrade --install heartwood-platform",
        "--for=condition=Available",
        "gateway/heartwood-sessions",
        "get service heartwood-sessions-gateway",
        "tls",
    ]
    positions = [cloud.index(step) for step in order]
    assert positions == sorted(positions)
    prerequisites = cloud.calls[cloud.index("install-prerequisites.sh")]
    assert prerequisites[2:] == [_CONTEXT, "--load-balancer", _ADDRESS]
    assert cloud.calls[cloud.index("check-node-requirements.sh")][2:] == [_CONTEXT, "4096"]
    # The cost is shown before the question; the estimate prices the T2D system node.
    text = "\n".join(lines)
    assert text.index("Estimated cost of the deployment") < text.index("Helm release")
    assert "t2d-standard-8" in text
    assert "not estimated" not in text.split("While a pool")[0].split("Estimated cost")[1]
    assert f"Gateway address: {_ADDRESS}" in lines
    assert "No changes" not in text


def test_the_release_receives_the_cluster_facts_after_the_operators_values(tmp_path: Path) -> None:
    cloud = FakeCloud()
    _run(cloud, tmp_path, "deploy")
    upgrade = cloud.calls[cloud.index("upgrade --install")]
    files = [upgrade[i + 1] for i, item in enumerate(upgrade) if item == "--values"]
    assert files[0].endswith("chart/heartwood-platform/values-gke.yaml")
    assert files[1:3] == [str(tmp_path / "deployment.yaml"), str(tmp_path / "images.yaml")]
    generated = json.loads(cloud.values[-1])
    gateways = generated["control"]["gateways"]
    assert gateways["trustedProxySources"] == ["10.20.0.0/16"]
    assert gateways["gateway"] == {"create": True, "className": "heartwood"}
    assert gateways["dataPlane"]["namespace"] == "envoy-gateway-system"
    assert "console" not in generated
    assert "keycloak" not in generated


def test_a_second_deploy_reports_no_changes_and_asks_nothing(tmp_path: Path) -> None:
    cloud = FakeCloud()
    _run(cloud, tmp_path, "deploy")
    cloud.calls.clear()
    status, lines, prompt = _run(cloud, tmp_path, "deploy")
    assert status == 0
    assert prompt.questions == []
    assert not any("apply -input" in call for call in cloud.commands("tofu"))
    assert not any(
        call.startswith("--kube-context") and "upgrade" in call for call in cloud.commands("helm")
    )
    assert (
        "No changes: the infrastructure, the release and the prerequisites are as configured."
        in lines
    )
    assert "OpenTofu changes: 0 resource(s)." in lines


def test_a_changed_value_file_upgrades_the_release_after_asking(tmp_path: Path) -> None:
    cloud = FakeCloud()
    _run(cloud, tmp_path, "deploy")
    (tmp_path / "deployment.yaml").write_text("projects: [{id: demo}]\n")
    cloud.calls.clear()
    images = tmp_path / "images.yaml"
    options = gke_deployment.Options(
        project=_PROJECT, images=images, values=(tmp_path / "deployment.yaml",)
    )
    prompt = Prompt("y")
    lines: list[str] = []
    deployment = gke_deployment.Deployment(
        options, cloud, cloud, ask=prompt, out=lines.append, handshake=cloud.handshake
    )
    assert deployment.deploy() == 0
    assert len(prompt.questions) == 1
    assert any("upgrade --install" in call for call in cloud.commands("helm"))
    assert not any("apply -input" in call for call in cloud.commands("tofu"))
    assert "Helm release heartwood-platform: install or upgrade." in lines


@pytest.mark.parametrize(("answer", "expected"), [("n", 0), (None, 1)])
def test_a_declined_deploy_changes_nothing(
    tmp_path: Path, answer: str | None, expected: int
) -> None:
    cloud = FakeCloud()
    status, lines, _ = _run(cloud, tmp_path, "deploy", answer=answer)
    assert status == expected
    assert not cloud.applied
    assert "Stopped; nothing changed." in lines
    assert cloud.commands("bash") == []
    assert [call for call in cloud.commands("helm") if not call.startswith("template")] == []


def _helm_steps(cloud: FakeCloud) -> list[str]:
    steps = [
        call.split()[2] for call in cloud.commands("helm") if call.startswith("--kube-context")
    ]
    return [step for step in steps if step not in ("history", "get")]


def test_an_interrupted_first_install_is_uninstalled_and_installed_again(tmp_path: Path) -> None:
    cloud = FakeCloud()
    cloud.interrupt_helm = True
    with pytest.raises(KeyboardInterrupt):
        _run(cloud, tmp_path, "deploy")
    assert cloud.applied
    assert cloud.release[-1]["status"] == "pending-install"
    cloud.interrupt_helm = False
    cloud.calls.clear()
    status, _, prompt = _run(cloud, tmp_path, "deploy")
    assert status == 0
    # The infrastructure is in place; the pending release still asks before it changes.
    assert len(prompt.questions) == 1
    assert _helm_steps(cloud) == ["uninstall", "upgrade"]
    assert cloud.release[-1]["status"] == "deployed"
    assert not any("apply -input" in call for call in cloud.commands("tofu"))


def test_an_interrupted_upgrade_is_rolled_back_and_upgraded_again(tmp_path: Path) -> None:
    cloud = FakeCloud()
    _run(cloud, tmp_path, "deploy")
    (tmp_path / "deployment.yaml").write_text("projects: [{id: demo}]\n")
    cloud.interrupt_helm = True
    options = gke_deployment.Options(
        project=_PROJECT,
        yes=True,
        images=tmp_path / "images.yaml",
        values=(tmp_path / "deployment.yaml",),
    )
    deployment = gke_deployment.Deployment(
        options, cloud, cloud, out=lambda _: None, handshake=cloud.handshake
    )
    with pytest.raises(KeyboardInterrupt):
        deployment.deploy()
    assert cloud.release[-1]["status"] == "pending-upgrade"
    cloud.interrupt_helm = False
    cloud.calls.clear()
    assert deployment.deploy() == 0
    assert _helm_steps(cloud) == ["rollback", "upgrade"]
    assert cloud.release[-1]["status"] == "deployed"


def test_a_release_left_uninstalling_by_a_removal_is_uninstalled_first(tmp_path: Path) -> None:
    cloud = FakeCloud()
    _run(cloud, tmp_path, "deploy")
    cloud.release.append({"status": "uninstalling", "description": ""})
    cloud.calls.clear()
    status, _, _ = _run(cloud, tmp_path, "deploy")
    assert status == 0
    assert _helm_steps(cloud) == ["uninstall", "upgrade"]


def test_main_reports_an_interrupt_and_that_the_command_can_continue(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cloud = FakeCloud()
    cloud.interrupt_helm = True
    images = tmp_path / "images.yaml"
    images.write_text("images: {}\n")
    argv = ["deploy", "--project", _PROJECT, "--images", str(images), "--yes"]
    assert gke_deployment.main(argv, run=cloud, stream=cloud) == 130
    assert "can be run again" in capsys.readouterr().err


def test_a_failed_step_stops_the_deployment_before_the_release(tmp_path: Path) -> None:
    cloud = FakeCloud()
    cloud.failures["check-node-requirements.sh"] = _fail("Pod process limit: -1, expected 4096")
    with pytest.raises(gke_project.SetupError):
        _run(cloud, tmp_path, "deploy")
    assert not any("upgrade" in call for call in cloud.commands("helm"))


def test_main_reports_a_failed_step_and_that_the_command_can_continue(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cloud = FakeCloud()
    cloud.failures["plan -input=false"] = _fail("lock", 1)
    images = tmp_path / "images.yaml"
    images.write_text("images: {}\n")
    argv = ["deploy", "--project", _PROJECT, "--images", str(images), "--yes"]
    assert gke_deployment.main(argv, run=cloud, stream=cloud) == 1
    error = capsys.readouterr().err
    assert "tofu plan failed" in error
    assert "can be run again" in error


def test_a_dns_zone_adds_records_certificate_and_public_hosts(tmp_path: Path) -> None:
    cloud = FakeCloud()
    status, lines, _ = _run(
        cloud, tmp_path, "deploy", "--dns-zone", "heartwood", "--dns-name", "dev.example.org"
    )
    assert status == 0
    plan = cloud.calls[cloud.index(" plan ")]
    assert "dns_zone=heartwood" in plan
    assert "dns_name=dev.example.org" in plan
    prerequisites = cloud.calls[cloud.index("install-prerequisites.sh")]
    assert prerequisites[3:] == [
        "--load-balancer",
        _ADDRESS,
        "--dns01",
        _PROJECT,
        "heartwood",
        _ACCOUNT,
    ]
    assert cloud.certificate["spec"]["dnsNames"] == [
        "dev.example.org",
        "id.dev.example.org",
        "*.sessions.dev.example.org",
    ]
    assert cloud.certificate["spec"]["issuerRef"]["name"] == "letsencrypt"
    assert cloud.index("apply --filename") < cloud.index("upgrade --install")
    assert cloud.index("upgrade --install") < cloud.index("certificate/heartwood-public")
    generated = json.loads(cloud.values[-1])
    assert generated["console"] == {"host": "dev.example.org"}
    assert generated["keycloak"] == {"url": "https://id.dev.example.org"}
    gateways = generated["control"]["gateways"]
    assert gateways["sessionDomain"] == "sessions.dev.example.org"
    assert gateways["gateway"]["certificateSecret"] == cloud.certificate["spec"]["secretName"]
    assert "Console: https://dev.example.org" in lines
    assert "Sign-in: https://id.dev.example.org" in lines


def test_the_staging_certificate_comes_from_the_staging_issuer(tmp_path: Path) -> None:
    cloud = FakeCloud()
    _run(
        cloud,
        tmp_path,
        "deploy",
        "--dns-zone",
        "heartwood",
        "--dns-name",
        "dev.example.org",
        "--staging-certificate",
    )
    assert cloud.certificate["spec"]["issuerRef"]["name"] == "letsencrypt-staging"


@pytest.mark.parametrize(
    "extra",
    [
        ["--dns-zone", "heartwood"],
        ["--dns-name", "dev.example.org"],
        ["--dns-zone", "heartwood", "--dns-name", "Dev.Example.org"],
        ["--staging-certificate"],
        ["--dns-zone", "Heartwood", "--dns-name", "dev.example.org"],
    ],
)
def test_incomplete_dns_options_are_refused(tmp_path: Path, extra: list[str]) -> None:
    images = tmp_path / "images.yaml"
    images.write_text("images: {}\n")
    with pytest.raises(SystemExit):
        gke_deployment.parse(["deploy", "--project", _PROJECT, "--images", str(images), *extra])


def test_a_missing_image_file_is_refused(tmp_path: Path) -> None:
    with pytest.raises(SystemExit):
        gke_deployment.parse(
            ["deploy", "--project", _PROJECT, "--images", str(tmp_path / "missing.yaml")]
        )


def test_removal_runs_in_reverse_order_and_ends_with_an_empty_inventory(tmp_path: Path) -> None:
    cloud = FakeCloud()
    _run(cloud, tmp_path, "deploy")
    cloud.calls.clear()
    status, lines, prompt = _run(cloud, tmp_path, "remove")
    assert status == 0
    assert len(prompt.questions) == 1
    order = [
        "compute disks list",
        "uninstall heartwood-platform",
        "delete namespace",
        "get persistentvolumes",
        "remove-prerequisites.sh",
        "destroy",
    ]
    positions = [cloud.index(step) for step in order]
    assert positions == sorted(positions)
    deleted = cloud.calls[cloud.index("delete namespace")]
    assert {"heartwood-platform", "heartwood-sessions", "hw-s-session"} <= set(deleted)
    assert "kube-system" not in deleted
    # The inventory after the destroy lists the project again.
    destroy = cloud.index("destroy")
    assert any("compute forwarding-rules list" in " ".join(call) for call in cloud.calls[destroy:])
    assert lines[-1] == (
        "No cluster, VM, disk, address or load balancer forwarding rule of the deployment is left."
    )


def test_removal_waits_until_every_volume_is_gone(tmp_path: Path) -> None:
    cloud = FakeCloud()
    _run(cloud, tmp_path, "deploy")
    original = cloud._kubectl
    checks: list[int] = []

    def kubectl(arguments: list[str]) -> Any:  # noqa: ANN401
        if arguments[2:4] == ["delete", "namespace"]:
            result = original(arguments)
            # The CSI driver deletes the three volumes over two checks.
            cloud.volumes = 3
            return result
        if arguments[2:4] == ["get", "persistentvolumes"]:
            checks.append(cloud.volumes)
            result = original(arguments)
            cloud.volumes = max(cloud.volumes - 2, 0)
            return result
        return original(arguments)

    cloud._kubectl = kubectl  # type: ignore[method-assign]
    cloud.calls.clear()
    status, _, _ = _run(cloud, tmp_path, "remove")
    assert status == 0
    assert checks == [3, 1, 0]
    assert cloud.index("get persistentvolumes") < cloud.index("remove-prerequisites.sh")


def test_a_volume_that_stays_stops_the_removal_before_the_destroy(tmp_path: Path) -> None:
    cloud = FakeCloud()
    _run(cloud, tmp_path, "deploy")
    original = cloud._kubectl

    def kubectl(arguments: list[str]) -> Any:  # noqa: ANN401
        if arguments[2:4] == ["delete", "namespace"]:
            result = original(arguments)
            cloud.volumes = 1
            return result
        return original(arguments)

    cloud._kubectl = kubectl  # type: ignore[method-assign]
    with pytest.raises(gke_project.SetupError, match="Persistent volumes remain: pvc-0"):
        _run(cloud, tmp_path, "remove")
    assert cloud.applied
    assert not any("destroy" in call for call in cloud.commands("tofu"))


def test_a_declined_removal_deletes_nothing(tmp_path: Path) -> None:
    cloud = FakeCloud()
    _run(cloud, tmp_path, "deploy")
    cloud.calls.clear()
    status, lines, _ = _run(cloud, tmp_path, "remove", answer="n")
    assert status == 0
    assert cloud.applied
    assert "Stopped; nothing changed." in lines
    assert not any("uninstall" in call for call in cloud.commands("helm"))
    assert not any("destroy" in call for call in cloud.commands("tofu"))


def test_a_removal_after_an_interruption_skips_the_cluster_that_is_gone(tmp_path: Path) -> None:
    cloud = FakeCloud()
    _run(cloud, tmp_path, "deploy")
    # An earlier removal deleted the load balancer and the cluster, but the state still
    # holds the other resources and the outputs.
    cloud.balancer = False
    cloud.cluster_gone = True
    cloud.calls.clear()
    status, _, _ = _run(cloud, tmp_path, "remove")
    assert status == 0
    assert cloud.commands("helm") == []
    assert cloud.commands("bash") == []
    assert any("destroy" in call for call in cloud.commands("tofu"))


def test_removal_refuses_replacement_at_the_same_location(tmp_path: Path) -> None:
    cloud = FakeCloud()
    _run(cloud, tmp_path, "deploy")
    replaced = cloud._clusters()
    replaced[0]["masterAuth"]["clusterCaCertificate"] = "replacement"
    cloud._clusters = lambda: replaced  # type: ignore[method-assign]
    cloud.calls.clear()
    status, _, _ = _run(cloud, tmp_path, "remove", "--yes")
    assert status == 1
    assert not cloud.commands("kubectl")
    assert not any("destroy" in call for call in cloud.calls)


@pytest.mark.parametrize("keep_original", [False, True])
def test_removal_refuses_a_same_named_cluster_elsewhere(
    tmp_path: Path, *, keep_original: bool
) -> None:
    cloud = FakeCloud()
    _run(cloud, tmp_path, "deploy")
    original = cloud._clusters()
    other = {**original[0], "location": "us-central1-b"}
    cloud._clusters = lambda: [other, *original] if keep_original else [other]  # type: ignore[method-assign]
    cloud.calls.clear()
    status, _, _ = _run(cloud, tmp_path, "remove", "--yes")
    assert status == 1
    assert not cloud.commands("kubectl")
    assert not any("destroy" in call for call in cloud.calls)


def test_an_unreadable_cluster_list_stops_the_removal_before_the_destroy(tmp_path: Path) -> None:
    cloud = FakeCloud()
    _run(cloud, tmp_path, "deploy")
    cloud.calls.clear()
    cloud.failures["container clusters list"] = _fail("PERMISSION_DENIED")
    with pytest.raises(gke_project.SetupError, match="PERMISSION_DENIED"):
        _run(cloud, tmp_path, "remove", "--yes")
    assert cloud.applied
    assert not any("destroy" in call for call in cloud.commands("tofu"))
    assert not any("uninstall" in call for call in cloud.commands("helm"))


def test_a_disk_left_by_a_volume_fails_the_removal_and_is_named(tmp_path: Path) -> None:
    cloud = FakeCloud()
    _run(cloud, tmp_path, "deploy")
    cloud.leftover_disks.append(
        {
            "name": "pvc-0f1e2d3c",
            "type": "diskTypes/pd-balanced",
            "zone": "zones/us-central1-a",
            "sizeGb": "2",
            "description": json.dumps(
                {
                    "kubernetes.io/created-for/pv/name": "pvc-0f1e2d3c",
                    "kubernetes.io/created-for/pvc/namespace": "hw-s-session",
                }
            ),
        }
    )
    status, lines, _ = _run(cloud, tmp_path, "remove")
    assert status == 1
    assert "  Disk pvc-0f1e2d3c" in lines
    assert "These resources of the deployment are left and keep costing money:" in lines


def test_resources_of_other_deployments_do_not_fail_the_removal(tmp_path: Path) -> None:
    cloud = FakeCloud()
    cloud.leftover_disks += [
        {"name": "other-data", "type": "diskTypes/pd-standard", "zone": "zones/us-central1-a"},
        {
            "name": f"gke-{_CLUSTER}-2-system-1",
            "labels": {"goog-k8s-cluster-name": f"{_CLUSTER}-2"},
        },
        {
            "name": "pvc-other",
            "description": json.dumps({"kubernetes.io/created-for/pvc/namespace": "other-app"}),
        },
    ]
    status, lines, _ = _run(cloud, tmp_path, "remove", "--yes")
    assert status == 0
    assert any("Disk other-data" in line for line in lines)


def test_the_cost_tool_prices_the_t2d_system_node() -> None:
    items = gke_project.estimate(
        [],
        [
            {
                "name": "node",
                "machineType": "zones/us-central1-a/machineTypes/t2d-standard-8",
                "zone": "zones/us-central1-a",
                "status": "RUNNING",
            }
        ],
        [],
        [],
        [],
    )
    assert items[0].hourly == pytest.approx(0.337968)


def test_the_chart_renders_with_the_generated_cluster_values(tmp_path: Path) -> None:
    from test_chart import _TEMPLATE

    deployment = gke_deployment.Deployment(gke_deployment.Options(project=_PROJECT), None, None)
    generated = tmp_path / "cluster-values.json"
    generated.write_text(json.dumps(deployment.values({"pod_address_range": "10.20.0.0/16"})))
    chart = gke_deployment.CHART
    output = subprocess.run(
        [*_TEMPLATE, "--values", str(chart / "values-gke.yaml"), "--values", str(generated)],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    objects = [item for item in yaml.safe_load_all(output) if item is not None]
    (gateway,) = [item for item in objects if item["kind"] == "Gateway"]
    assert gateway["spec"]["gatewayClassName"] == "heartwood"
    assert gateway["metadata"]["name"] == gke_deployment.GATEWAY
    assert "10.20.0.0/16" in output


def test_switching_the_certificate_issuer_counts_as_a_change(tmp_path: Path) -> None:
    cloud = FakeCloud()
    dns = ["--dns-zone", "heartwood", "--dns-name", "dev.example.org"]
    _run(cloud, tmp_path, "deploy", *dns)
    cloud.calls.clear()
    status, lines, prompt = _run(cloud, tmp_path, "deploy", *dns, "--staging-certificate")
    assert status == 0
    assert len(prompt.questions) == 1
    assert "Helm release heartwood-platform: install or upgrade." in lines
    assert cloud.certificate["spec"]["issuerRef"]["name"] == "letsencrypt-staging"


def test_a_volume_disk_labelled_with_the_cluster_counts_in_any_namespace(tmp_path: Path) -> None:
    cloud = FakeCloud()
    cloud.leftover_disks.append(
        {
            "name": "pvc-default",
            "labels": {"goog-k8s-cluster-name": _CLUSTER},
            "description": json.dumps({"kubernetes.io/created-for/pvc/namespace": "default"}),
        }
    )
    status, lines, _ = _run(cloud, tmp_path, "remove", "--yes")
    assert status == 1
    assert "  Disk pvc-default" in lines


def test_the_last_health_step_is_a_tls_handshake_with_the_console_host(tmp_path: Path) -> None:
    cloud = FakeCloud()
    cloud.handshake_failures = 2
    status, lines, _ = _run(cloud, tmp_path, "deploy")
    assert status == 0
    handshakes = [call for call in cloud.calls if call[0] == "tls"]
    assert handshakes == [["tls", _ADDRESS, "console.sessions.heartwood.test", "False"]] * 3
    assert (
        f"TLS: the handshake with {_ADDRESS} for console.sessions.heartwood.test completed "
        "(TLSv1.3); the certificate, from the platform CA, was not verified."
    ) in lines


def test_a_public_certificate_is_verified_and_a_staging_one_is_not(tmp_path: Path) -> None:
    dns = ["--dns-zone", "heartwood", "--dns-name", "dev.example.org"]
    cloud = FakeCloud()
    _, lines, _ = _run(cloud, tmp_path, "deploy", *dns)
    assert ["tls", _ADDRESS, "dev.example.org", "True"] in cloud.calls
    assert (
        f"TLS: {_ADDRESS} presented a certificate for dev.example.org that this machine "
        "trusts (TLSv1.3)."
    ) in lines
    cloud = FakeCloud()
    _, lines, _ = _run(cloud, tmp_path, "deploy", *dns, "--staging-certificate")
    assert ["tls", _ADDRESS, "dev.example.org", "False"] in cloud.calls
    assert any(
        "from the Let's Encrypt staging environment, was not verified" in line for line in lines
    )


def test_a_data_plane_that_never_answers_fails_the_deployment(tmp_path: Path) -> None:
    cloud = FakeCloud()
    cloud.handshake_failures = 1000
    with pytest.raises(gke_project.SetupError, match=r"No TLS handshake with 203\.0\.113\.7"):
        _run(cloud, tmp_path, "deploy")


def test_the_state_prefix_selects_the_state_in_the_bucket(tmp_path: Path) -> None:
    cloud = FakeCloud()
    _run(cloud, tmp_path, "deploy")
    init = next(call for call in cloud.calls if call[:1] == ["tofu"] and call[2] == "init")
    assert not any(item.startswith("-backend-config=prefix=") for item in init)
    cloud = FakeCloud()
    _run(cloud, tmp_path, "remove", "--yes", "--state-prefix", "reference")
    init = next(call for call in cloud.calls if call[:1] == ["tofu"] and call[2] == "init")
    assert "-backend-config=prefix=reference" in init
    with pytest.raises(SystemExit):
        gke_deployment.parse(["remove", "--project", _PROJECT, "--state-prefix", "/root"])


def test_the_chart_renders_the_public_hosts_of_a_dns_zone(tmp_path: Path) -> None:
    from test_chart import _TEMPLATE

    options = gke_deployment.Options(
        project=_PROJECT, dns_zone="heartwood", dns_name="dev.example.org"
    )
    deployment = gke_deployment.Deployment(options, None, None)
    generated = tmp_path / "cluster-values.json"
    generated.write_text(json.dumps(deployment.values({"pod_address_range": "10.20.0.0/16"})))
    chart = gke_deployment.CHART
    output = subprocess.run(
        [*_TEMPLATE, "--values", str(chart / "values-gke.yaml"), "--values", str(generated)],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    objects = [item for item in yaml.safe_load_all(output) if item is not None]
    (gateway,) = [item for item in objects if item["kind"] == "Gateway"]
    listeners = {item["name"]: item for item in gateway["spec"]["listeners"]}
    secret = deployment.certificate()["spec"]["secretName"]
    hosts = {listener.get("hostname") for listener in listeners.values()}
    assert {"*.sessions.dev.example.org", "dev.example.org", "id.dev.example.org"} <= hosts
    for listener in listeners.values():
        if listener["protocol"] == "HTTPS":
            assert [ref["name"] for ref in listener["tls"]["certificateRefs"]] == [secret]
    routes = {item["metadata"]["name"]: item for item in objects if item["kind"] == "HTTPRoute"}
    assert routes["keycloak"]["spec"]["hostnames"] == ["id.dev.example.org"]
    assert set(deployment.certificate()["spec"]["dnsNames"]) == {
        "dev.example.org",
        "id.dev.example.org",
        "*.sessions.dev.example.org",
    }


def test_values_the_chart_refuses_stop_the_deployment_before_the_question(tmp_path: Path) -> None:
    cloud = FakeCloud()
    cloud.failures["template heartwood-platform"] = _fail("console.host is required")
    with pytest.raises(gke_project.SetupError, match=r"does not render.*console\.host"):
        _run(cloud, tmp_path, "deploy")
    assert not cloud.applied
    assert not any("apply -input" in call for call in cloud.commands("tofu"))


def test_the_render_before_the_question_uses_a_stand_in_before_the_first_apply(
    tmp_path: Path,
) -> None:
    cloud = FakeCloud()
    _run(cloud, tmp_path, "deploy")
    template = cloud.calls[cloud.index("template heartwood-platform")]
    files = [template[i + 1] for i, item in enumerate(template) if item == "--values"]
    assert files[1:3] == [str(tmp_path / "deployment.yaml"), str(tmp_path / "images.yaml")]
    assert cloud.index("template heartwood-platform") < cloud.index("apply -input")


def test_a_removal_with_a_state_prefix_that_holds_nothing_stops(tmp_path: Path) -> None:
    cloud = FakeCloud()
    _run(cloud, tmp_path, "deploy")
    cloud.applied = False
    original = cloud._clusters
    cloud._clusters = lambda: [{"name": _CLUSTER, "location": _LOCATION}]  # type: ignore[method-assign]
    cloud.calls.clear()
    status, lines, prompt = _run(cloud, tmp_path, "remove", "--state-prefix", "other")
    cloud._clusters = original  # type: ignore[method-assign]
    assert status == 1
    assert prompt.questions == []
    assert any("check --state-prefix" in line for line in lines)
    assert cloud.commands("helm") == []
    assert not any("destroy" in call for call in cloud.commands("tofu"))


def test_an_operator_certificate_is_named_as_its_source(tmp_path: Path) -> None:
    cloud = FakeCloud()
    cloud.release_values["control"] = {"gateways": {"gateway": {"certificateSecret": "own-tls"}}}
    _, lines, _ = _run(cloud, tmp_path, "deploy")
    assert any("from the operator's Secret, was not verified" in line for line in lines)


def test_an_untrusted_certificate_is_reported_as_a_trust_store_failure(tmp_path: Path) -> None:
    cloud = FakeCloud()
    failure = ssl.SSLCertVerificationError(1, "certificate verify failed")
    failure.verify_message = "unable to get local issuer certificate"
    cloud.handshake_error = failure
    dns = ["--dns-zone", "heartwood", "--dns-name", "dev.example.org"]
    with pytest.raises(gke_project.SetupError, match="trust store of this machine"):
        _run(cloud, tmp_path, "deploy", *dns)


def test_a_removal_skips_the_cluster_steps_of_a_cluster_in_error(tmp_path: Path) -> None:
    cloud = FakeCloud()
    _run(cloud, tmp_path, "deploy")
    # An interrupted first apply left a cluster that failed before it ran anything.
    cloud.balancer = False
    cloud.cluster_status = "ERROR"
    cloud.calls.clear()
    status, lines, _ = _run(cloud, tmp_path, "remove", "--yes")
    assert status == 0
    assert f"The cluster {_CLUSTER} is ERROR; the steps in the cluster are skipped." in lines
    assert cloud.commands("kubectl") == []
    assert any("destroy" in call for call in cloud.commands("tofu"))


def test_a_missing_tool_is_named_in_the_error(tmp_path: Path) -> None:
    cloud = FakeCloud()
    cloud.failures["tofu"] = Result(127, "", "tofu is not installed or not on PATH")
    with pytest.raises(gke_project.SetupError, match="tofu is not installed or not on PATH"):
        _run(cloud, tmp_path, "deploy")


def test_a_plan_that_changes_only_outputs_says_so(tmp_path: Path) -> None:
    cloud = FakeCloud()
    _run(cloud, tmp_path, "deploy")
    original = cloud._tofu

    def tofu(arguments: list[str]) -> Any:  # noqa: ANN401
        result = original(arguments)
        return Result(2, "", "") if arguments[1] == "plan" else result

    cloud._tofu = tofu  # type: ignore[method-assign]
    _, lines, _ = _run(cloud, tmp_path, "deploy")
    assert "OpenTofu changes: 0 resource(s)." in lines
    assert "  the outputs of the configuration change" in lines


# Suspend and resume.


def _deployed(tmp_path: Path) -> FakeCloud:
    cloud = FakeCloud()
    assert _run(cloud, tmp_path, "deploy")[0] == 0
    cloud.calls.clear()
    return cloud


def test_suspension_resizes_every_pool_to_zero_and_finds_no_node(tmp_path: Path) -> None:
    cloud = _deployed(tmp_path)
    status, lines, prompt = _run(cloud, tmp_path, "suspend")
    assert status == 0
    assert prompt.questions == ["Suspend the cluster's nodes? [y/N] "]
    gcloud = cloud.commands("gcloud")
    # The cost and the pools are shown before anything changes.
    assert cloud.index("compute instances list") < cloud.index("--no-enable-autoscaling")
    for pool in ("system", "gpu-l4-spot"):
        assert any(f"--node-pool={pool} --no-enable-autoscaling" in call for call in gcloud)
        assert any(f"resize {_group_name(pool)} --size=0" in call for call in gcloud)
        assert f"  {pool}" in lines
        assert cloud.pools[pool]["target"] == 0
    # Autoscaling of every pool is off before any group is resized, so the autoscaler
    # cannot add a node to a pool for the pods of another.
    disabled = [i for i, call in enumerate(cloud.calls) if "--no-enable-autoscaling" in call]
    resized = [i for i, call in enumerate(cloud.calls) if "resize" in call]
    assert len(disabled) == len(resized) == 2
    assert max(disabled) < min(resized)
    assert lines[-1] == f"No node of the cluster {_CLUSTER} is left."
    # The cluster and its volumes stay.
    assert not cloud.commands("helm")
    assert not [call for call in cloud.commands("tofu") if " destroy" in call]


def test_a_declined_suspension_changes_nothing(tmp_path: Path) -> None:
    cloud = _deployed(tmp_path)
    status, lines, _ = _run(cloud, tmp_path, "suspend", answer="n")
    assert status == 0
    assert lines[-1] == "Stopped; nothing changed."
    assert not [call for call in cloud.commands("gcloud") if " update " in call or "resize" in call]
    assert cloud.pools["system"]["instances"] == 1


def test_a_repeated_suspension_asks_nothing_and_checks_again(tmp_path: Path) -> None:
    cloud = _deployed(tmp_path)
    assert _run(cloud, tmp_path, "suspend")[0] == 0
    cloud.calls.clear()
    status, lines, prompt = _run(cloud, tmp_path, "suspend")
    assert status == 0
    assert prompt.questions == []
    assert not [call for call in cloud.commands("gcloud") if " update " in call or "resize" in call]
    assert any("list-instances" in call for call in cloud.commands("gcloud"))
    assert lines[-1] == f"No node of the cluster {_CLUSTER} is left."


def test_the_suspension_waits_until_the_instances_are_gone(tmp_path: Path) -> None:
    cloud = _deployed(tmp_path)
    cloud.removal_listings = 4
    assert _run(cloud, tmp_path, "suspend")[0] == 0
    listings = [call for call in cloud.commands("gcloud") if "list-instances" in call]
    assert len([call for call in listings if _group_name("system") in call]) == 4


def test_an_instance_that_stays_fails_the_suspension(tmp_path: Path) -> None:
    cloud = _deployed(tmp_path)
    cloud.removal_listings = 1000
    with pytest.raises(gke_project.SetupError, match="still hold an instance"):
        _run(cloud, tmp_path, "suspend")


def test_a_target_size_raised_again_fails_the_suspension(tmp_path: Path) -> None:
    cloud = _deployed(tmp_path)
    cloud.raised_pool = "system"
    with pytest.raises(gke_project.SetupError, match="was raised"):
        _run(cloud, tmp_path, "suspend")


def test_a_node_of_a_pool_without_an_instance_group_fails_the_suspension(
    tmp_path: Path,
) -> None:
    cloud = _deployed(tmp_path)
    cloud.ungrouped_pool = "system"
    status, lines, _ = _run(cloud, tmp_path, "suspend")
    assert status == 1
    assert lines[-1] == f"These nodes of the cluster are left: gke-{_CLUSTER}-system-0"


def test_a_suspension_interrupted_before_the_resize_resizes_on_the_next_run(
    tmp_path: Path,
) -> None:
    cloud = _deployed(tmp_path)
    # The earlier run disabled autoscaling of every pool and stopped before the resize.
    for pool in cloud.pools.values():
        pool["enabled"] = False
    status, lines, prompt = _run(cloud, tmp_path, "suspend")
    assert status == 0
    assert prompt.questions == ["Suspend the cluster's nodes? [y/N] "]
    gcloud = cloud.commands("gcloud")
    assert not [call for call in gcloud if " update " in call]
    assert [call for call in gcloud if "resize" in call] == [
        f"compute instance-groups managed resize {_group_name('system')} --size=0 "
        f"--zone={_LOCATION} --project={_PROJECT}"
    ]
    assert "  system" in lines
    assert lines[-1] == f"No node of the cluster {_CLUSTER} is left."


def _suspended(tmp_path: Path) -> FakeCloud:
    cloud = _deployed(tmp_path)
    assert _run(cloud, tmp_path, "suspend")[0] == 0
    cloud.calls.clear()
    return cloud


def test_resumption_restores_the_state_bounds_and_waits_until_healthy(tmp_path: Path) -> None:
    cloud = _suspended(tmp_path)
    status, lines, prompt = _run(cloud, tmp_path, "resume")
    assert status == 0
    assert prompt.questions == ["Resume the cluster's nodes? [y/N] "]
    gcloud = cloud.commands("gcloud")
    assert any(
        "--node-pool=system --enable-autoscaling --min-nodes=1 --max-nodes=3" in call
        for call in gcloud
    )
    assert any(
        "--node-pool=gpu-l4-spot --enable-autoscaling --min-nodes=0 --max-nodes=1" in call
        for call in gcloud
    )
    assert "  system: from 1 to 3 nodes" in lines
    # The autoscaler added the system node, so no instance group was resized.
    assert not [call for call in gcloud if "resize" in call]
    # Health as after a deployment, ending with the TLS handshake.
    assert cloud.index("--enable-autoscaling") < cloud.index("rollout status")
    assert cloud.calls[-1][0] == "tls"
    assert lines[-1] == f"The platform is healthy. Kubernetes context: {_CONTEXT}"


def test_resumption_resizes_the_system_group_when_no_node_joins(tmp_path: Path) -> None:
    cloud = _suspended(tmp_path)
    cloud.autoscaler_adds = False
    status, lines, _ = _run(cloud, tmp_path, "resume")
    assert status == 0
    resizes = [call for call in cloud.commands("gcloud") if "resize" in call]
    # Only the pool with a lower bound above zero receives a node.
    assert len(resizes) == 1
    assert f"resize {_group_name('system')} --size=1" in resizes[0]
    node_checks = [
        call for call in cloud.commands("kubectl") if call.endswith("get nodes --output=json")
    ]
    assert len(node_checks) == gke_deployment.NODE_WAIT_ATTEMPTS + 1
    assert f"No node joined; the instance group {_group_name('system')} is resized to 1." in lines


def test_resumption_restores_the_state_bounds_of_a_pool_with_other_bounds(
    tmp_path: Path,
) -> None:
    cloud = _deployed(tmp_path)
    cloud.pools["system"]["bounds"] = (2, 5)
    status, lines, prompt = _run(cloud, tmp_path, "resume")
    assert status == 0
    assert prompt.questions == ["Resume the cluster's nodes? [y/N] "]
    updates = [call for call in cloud.commands("gcloud") if " update " in call]
    assert len(updates) == 1
    assert "--node-pool=system --enable-autoscaling --min-nodes=1 --max-nodes=3" in updates[0]
    assert "  system: from 1 to 3 nodes" in lines
    assert cloud.pools["system"]["bounds"] == (1, 3)


def test_a_declined_resumption_changes_nothing(tmp_path: Path) -> None:
    cloud = _suspended(tmp_path)
    status, lines, _ = _run(cloud, tmp_path, "resume", answer=None)
    assert status == 1
    assert lines[-1] == "Stopped; nothing changed."
    assert not [call for call in cloud.commands("gcloud") if " update " in call]


def test_resuming_a_running_cluster_asks_nothing_and_checks_health(tmp_path: Path) -> None:
    cloud = _deployed(tmp_path)
    status, _, prompt = _run(cloud, tmp_path, "resume")
    assert status == 0
    assert prompt.questions == []
    assert not [call for call in cloud.commands("gcloud") if " update " in call or "resize" in call]
    assert cloud.calls[-1][0] == "tls"


@pytest.mark.parametrize("command", ["suspend", "resume"])
def test_a_state_without_a_cluster_stops_before_any_change(tmp_path: Path, command: str) -> None:
    cloud = FakeCloud()
    with pytest.raises(gke_project.SetupError, match="holds no cluster; check --state-prefix"):
        _run(cloud, tmp_path, command, "--state-prefix", "other")
    assert not cloud.commands("kubectl")


def test_main_runs_the_suspension_without_a_question_with_yes(tmp_path: Path) -> None:
    cloud = _deployed(tmp_path)
    status = gke_deployment.main(
        ["suspend", "--project", _PROJECT, "--yes"],
        run=cloud,
        stream=cloud,
        handshake=cloud.handshake,
        sleep=lambda _: None,
    )
    assert status == 0
    assert all(pool["instances"] == 0 for pool in cloud.pools.values())


def test_a_resumption_without_a_node_after_the_resize_fails(tmp_path: Path) -> None:
    cloud = _suspended(tmp_path)
    cloud.autoscaler_adds = False
    cloud.nodes_join = False
    with pytest.raises(
        gke_project.SetupError, match=f"No node of the cluster {_CLUSTER} became ready"
    ):
        _run(cloud, tmp_path, "resume")
    # The platform's health is not checked without a node.
    assert not [call for call in cloud.commands("kubectl") if "rollout status" in call]


@pytest.mark.parametrize("command", ["suspend", "resume"])
def test_an_instance_group_without_a_target_size_fails_the_command(
    tmp_path: Path, command: str
) -> None:
    cloud = _suspended(tmp_path) if command == "resume" else _deployed(tmp_path)
    cloud.autoscaler_adds = False
    cloud.sizes_reported = False
    with pytest.raises(gke_project.SetupError, match="reports no target size"):
        _run(cloud, tmp_path, command)
