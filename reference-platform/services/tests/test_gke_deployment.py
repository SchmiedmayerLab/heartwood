# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""Tests of the GKE deploy and remove commands against simulated tofu, gcloud, kubectl and helm."""

from __future__ import annotations

import base64
import hashlib
import importlib
import json
import signal
import socket
import ssl
import subprocess
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import yaml

gke_deployment = importlib.import_module("gke_deployment")
gke_project = importlib.import_module("gke_project")
publish_images = importlib.import_module("publish_images")

_TOOLS = Path(__file__).resolve().parents[2] / "tools"
_PROJECT = "synthetic-project"
_CLUSTER = "heartwood-reference"
_LOCATION = "us-central1-a"
_CONTEXT = f"gke_{_PROJECT}_{_LOCATION}_{_CLUSTER}"
_ADDRESS = "203.0.113.7"
_REGISTRY = "ghcr.io/example-owner"
_DIGEST = "sha256:" + "0" * 64
_COMMIT = "0123456789abcdef0123456789abcdef01234567"
_HOLD = ("heartwood-platform", "heartwood-update-hold")
_MARKER = ("heartwood-deployment", "heartwood-deployment")
_RELEASE = "delete --raw=/api/v1/namespaces/heartwood-platform/configmaps/heartwood-update-hold"
_ACCOUNT = f"{_CLUSTER}-dns01@{_PROJECT}.iam.gserviceaccount.com"


@pytest.fixture(autouse=True)
def _offline(monkeypatch: pytest.MonkeyPatch) -> None:
    """Refuse every network connection, so no test reaches a real address."""
    monkeypatch.setattr(gke_deployment.gke_tls_access, "check_access", lambda *_, **__: None)

    def refuse(*_: Any, **__: Any) -> Any:  # noqa: ANN401
        raise AssertionError("a test tried to open a network connection")

    monkeypatch.setattr(socket, "create_connection", refuse)


Result = gke_project.Result
_NOW = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)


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
        # The planned actions on the cluster, when a test sets them.
        self.cluster_actions: list[str] = []
        self.applied = False
        self.dns_access = True
        # Whether the plan shows an endpoint turned off outside OpenTofu as a change of the
        # cluster, as the refresh of the state finds it.
        self.drift_planned = True
        self.variables: dict[str, str] = {}
        self.release: list[dict[str, Any]] = []
        self.namespaces: set[str] = {"default", "kube-system"}
        self.volumes = 0
        self.balancer = False
        self.cluster_gone = False
        self.cluster_status = "RUNNING"
        # The kubelet configuration of the system node pool, as GKE describes it.
        self.kubelet_config: dict[str, Any] = {"podPidsLimit": "4096"}
        self.leftover_disks: list[dict[str, Any]] = []
        self.calls: list[list[str]] = []
        self.failures: dict[str, Any] = {}
        self.interrupt_helm = False
        self.handshake_failures = 0
        self.handshake_error: OSError | None = None
        self.release_values: dict[str, Any] = {
            "console": {"host": "console.sessions.heartwood.test"},
            "images": {"platformServices": f"{_REGISTRY}/heartwood-platform-services@{_DIGEST}"},
            "deployment": {"commit": _COMMIT},
        }
        # ConfigMaps by namespace and name, with the version of each write.
        self.config_maps: dict[tuple[str, str], dict[str, Any]] = {}
        self.versions = 0
        # Gateway pods by name, each with the listings after which the control service has
        # stopped it while the update hold exists; None keeps a gateway that runs work.
        self.gateways: dict[str, int | None] = {}
        # The objects of the namespace of rollout Jobs, by kind and name.
        self.deployment_objects: dict[tuple[str, str], dict[str, Any]] = {}
        # The ClusterRoleBinding of the qualification identity, while it exists.
        self.qualification_binding: dict[str, Any] | None = None
        self.registry_policy: dict[str, Any] = {"etag": "synthetic", "bindings": []}
        self.node_identity = f"{_CLUSTER}-nodes@{_PROJECT}.iam.gserviceaccount.com"
        # Whether the API server refuses the binding's creation and deletion.
        self.qualification_binding_refused = False
        self.secret_manager = False
        # A rollout runs in the cluster and names no context.
        self.in_cluster = False
        # The requests that the API server still admits after an admission policy was created.
        self.unenforced_requests = 0
        # Whether the control service, which stops the gateways, has a ready replica.
        self.control_ready = True
        # The writers that an interrupted backup left stopped, with their replicas before.
        self.stopped_writers: dict[str, int] = {}
        # The revisions to which Helm rolled the release back.
        self.rollbacks: list[int] = []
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
        # What helm template renders before the question.
        self.rendered = "kind: Synthetic\n"
        # The latest version of each secret in Secret Manager, the data of each Secret in
        # heartwood-platform, and the standard input of every command that received one.
        self.public_tls: dict[str, Any] | None = None
        self.manager_secrets: dict[str, str] = {}
        self.secrets: dict[str, dict[str, str]] = {}
        self.inputs: list[str] = []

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

    def __call__(self, arguments: list[str], text_input: str | None = None) -> Any:  # noqa: ANN401
        self.calls.append(arguments)
        joined = " ".join(arguments)
        if text_input is not None:
            self.inputs.append(text_input)
        for key, result in self.failures.items():
            if key in joined:
                return result
        if text_input is not None:
            return self._kubectl_input(arguments, text_input)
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
            return Result(0 if self._unchanged() else 2, "", "")
        if command == "show" and len(arguments) == 3:
            # The state, whose node pools hold the configured bounds.
            plan = self._plan() if self.applied else {"planned_values": {}}
            return _ok(json.dumps({"values": plan["planned_values"]}))
        if command == "show":
            return _ok(json.dumps(self._plan()))
        if command == "apply":
            self.applied = True
            self.variables = self.planned
            self.dns_access = True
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
            "system_node_pool": "system",
            "gateway_address": _ADDRESS,
            "pod_address_range": "10.20.0.0/16",
            "pod_pids_limit": 4096,
            "dns01_service_account": account,
        }
        return {name: {"value": value} for name, value in values.items()}

    def _unchanged(self) -> bool:
        drifted = not self.dns_access and self.drift_planned
        return self.applied and self.planned == self.variables and not drifted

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
        unchanged = self._unchanged()
        actions = ["no-op"] if unchanged else ["create"]
        if self.applied and not unchanged:
            # A change of an existing cluster updates it in place unless a test says otherwise.
            actions = ["update"]
        return {
            "planned_values": {"root_module": {"resources": resources}},
            "resource_changes": [
                {
                    "address": f"{item['type']}.x",
                    "type": item["type"],
                    "change": {
                        "actions": self.cluster_actions or actions
                        if item["type"] == "google_container_cluster"
                        else actions
                    },
                }
                for item in resources
            ],
        }

    # gcloud.

    def _gcloud(self, arguments: list[str]) -> Any:  # noqa: ANN401
        command = " ".join(arguments[:3])
        if command.startswith("services list"):
            return _ok(
                "compute.googleapis.com\ncontainer.googleapis.com\n"
                + ("secretmanager.googleapis.com\n" if self.secret_manager else "")
            )
        if command == "container clusters get-credentials":
            assert self.applied
            if not self.dns_access:
                return _fail(
                    "ERROR: (gcloud.container.clusters.get-credentials) controlPlaneEndpoints"
                    "Config.dnsEndpointConfig.allowExternalTraffic is disabled for cluster x."
                )
            return _ok()
        if command == "container clusters update" and "--enable-dns-access" in arguments:
            self.dns_access = True
            return _ok()
        if command == "container clusters describe":
            if not self.applied:
                return _fail("not found")
            return _ok(
                json.dumps(self._clusters()[0]) if "--format=json" in arguments else _CLUSTER
            )
        if command == "container node-pools describe":
            assert self.applied
            assert arguments[3] == "system"
            assert _flag(arguments, "cluster") == _CLUSTER
            assert _flag(arguments, "location") == _LOCATION
            assert _flag(arguments, "project") == _PROJECT
            return _ok(
                json.dumps({"name": "system", "config": {"kubeletConfig": self.kubelet_config}})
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
        if command == "artifacts repositories get-iam-policy":
            assert arguments[3] == "heartwood-qualification"
            assert _flag(arguments, "project") == _PROJECT
            return _ok(json.dumps(self.registry_policy))
        if command == "artifacts repositories add-iam-policy-binding":
            assert arguments[3] == "heartwood-qualification"
            assert _flag(arguments, "project") == _PROJECT
            assert _flag(arguments, "member") == f"serviceAccount:{self.node_identity}"
            assert _flag(arguments, "role") == "roles/artifactregistry.reader"
            assert "--condition=None" in arguments
            self.registry_policy["bindings"].append(
                {
                    "role": "roles/artifactregistry.reader",
                    "members": [f"serviceAccount:{self.node_identity}"],
                }
            )
            return _ok()
        if command == "secrets versions access":
            assert arguments[3] == "latest"
            assert _flag(arguments, "project") == _PROJECT
            found = self.manager_secrets.get(_flag(arguments, "secret"))
            if found is None:
                return _fail("ERROR: (gcloud.secrets.versions.access) NOT_FOUND: Secret not found")
            return _ok(found)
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
                        "config": {
                            "machineType": "t2d-standard-8",
                            "serviceAccount": self.node_identity,
                        },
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

    def _config_map(self, verb: str, document: dict[str, Any]) -> Any:  # noqa: ANN401
        metadata = document["metadata"]
        key = (metadata["namespace"], metadata["name"])
        existing = self.config_maps.get(key)
        if verb == "create" and existing is not None:
            return _fail(f'configmaps "{key[1]}" already exists')
        if verb == "replace" and (
            existing is None
            or existing["metadata"]["resourceVersion"] != metadata.get("resourceVersion")
        ):
            return _fail("the object has been modified")
        self.versions += 1
        document["metadata"]["resourceVersion"] = str(self.versions)
        if verb == "apply" and existing is not None and "rollout" in existing["data"]:
            # An apply keeps a key that a patch added and no apply named.
            document["data"] = {"rollout": existing["data"]["rollout"], **document["data"]}
        self.config_maps[key] = document
        return _ok()

    def _kubectl_input(self, arguments: list[str], text_input: str) -> Any:  # noqa: ANN401
        """Apply the Secret that a deployment sends on the standard input."""
        assert arguments[:3] == ["kubectl", "--context", _CONTEXT]
        if arguments[3:] == ["create", "--filename=-"]:
            assert self.public_tls is None
            assert "heartwood-platform" in self.namespaces
            self.public_tls = json.loads(text_input)
            return _ok()
        assert arguments[3:] == [
            "apply",
            "--server-side",
            "--force-conflicts",
            "--field-manager=heartwood-gke-deployment",
            "--filename=-",
        ]
        # The namespace exists before the Secret.
        assert "heartwood-platform" in self.namespaces
        document = json.loads(text_input)
        assert document["kind"] == "Secret"
        assert document["metadata"]["namespace"] == "heartwood-platform"
        self.secrets[document["metadata"]["name"]] = document["data"]
        return _ok(f"secret/{document['metadata']['name']} serverside-applied\n")

    def _manifest(self, verb: str, rest: list[str]) -> Any:  # noqa: ANN401
        document = json.loads(Path(_flag(rest, "filename")).read_text())
        if document["kind"] == "Namespace":
            assert verb == "apply"
            self.namespaces.add(document["metadata"]["name"])
            return _ok()
        if document["kind"] == "ConfigMap":
            return self._config_map(verb, document)
        if document["kind"] == "ClusterRoleBinding":
            assert document["metadata"]["name"] == "heartwood-qualification"
            if self.qualification_binding_refused:
                return _fail("Error from server (Forbidden): clusterrolebindings is forbidden")
            if verb == "delete":
                assert rest[-2:] == ["--ignore-not-found", "--wait=false"]
                found, self.qualification_binding = self.qualification_binding, None
                deleted = 'clusterrolebinding "heartwood-qualification" deleted\n'
                return _ok(deleted if found else "")
            assert verb == "apply"
            self.qualification_binding = document
            return _ok()
        assert document["kind"] == "List"
        kinds = [item["kind"] for item in document["items"]]
        if verb == "apply" and kinds == ["Namespace", "Certificate"]:
            self.certificate = document["items"][1]
            self.namespaces.add("heartwood-platform")
            return _ok()
        assert kinds[0] in ("Namespace", "ServiceAccount")
        assert document["items"][0]["metadata"].get("namespace", "heartwood-deployment") == (
            "heartwood-deployment"
        )
        if verb == "delete":
            assert rest[-2:] == ["--ignore-not-found", "--wait=false"]
            # The ConfigMap with the deployed commit goes with its namespace.
            removed = bool(self.deployment_objects)
            self.deployment_objects = {}
            self.config_maps.pop(_MARKER, None)
            return _ok('namespace "heartwood-deployment" deleted\n' if removed else "")
        assert verb == "apply"
        self.deployment_objects.update(
            {(item["kind"], item["metadata"]["name"]): item for item in document["items"]}
        )
        return _ok()

    def _kubectl(self, arguments: list[str]) -> Any:  # noqa: ANN401
        if self.in_cluster:
            assert "--context" not in arguments
            rest = arguments
        else:
            assert arguments[:2] == ["--context", _CONTEXT]
            rest = arguments[2:]
        joined = " ".join(rest)
        if rest[:2] == ["get", "clusterrolebinding"]:
            return _ok("binding" if self.qualification_binding else "")
        if rest[:2] == ["get", "crd"]:
            return _ok("crd" if hasattr(self, "certificate") else "")
        if rest[1:3] == ["get", "certificates.cert-manager.io"]:
            return _ok(
                json.dumps(self.certificate)
                if self.certificate["metadata"]["name"] == rest[3]
                else ""
            )
        if rest[0] == "--namespace=cert-manager" and rest[1:3] == ["get", "deployment"]:
            return _ok(
                json.dumps(
                    {"spec": {"replicas": 1, "selector": {"matchLabels": {"app": "cert-manager"}}}}
                )
            )
        if rest[0] == "--namespace=cert-manager" and rest[1:3] == ["get", "pods"]:
            return _ok()
        if rest[1:3] == ["create", "job"] and rest[-1] == "--from=cronjob/heartwood-public-tls":
            return _ok()
        if rest[:2] == ["create", "--dry-run=server"]:
            # A Job of another shape, which the admission policy refuses once the API
            # server enforces it, some requests after the policy was created.
            probe = json.loads(Path(_flag(rest, "filename")).read_text())
            assert (probe["kind"], probe["metadata"]["namespace"]) == (
                "Job",
                "heartwood-deployment",
            )
            binding = ("ValidatingAdmissionPolicyBinding", "heartwood-rollout-jobs")
            if binding in self.deployment_objects and self.unenforced_requests <= 0:
                return _fail("ValidatingAdmissionPolicy 'heartwood-rollout-jobs' denied request")
            self.unenforced_requests -= 1
            return _ok("job.batch/heartwood-rollout-probe created (server dry run)")
        if rest[0] in ("create", "replace", "apply") or (
            rest[0] == "delete" and rest[1].startswith("--filename=")
        ):
            return self._manifest(rest[0], rest)
        if rest[1:3] == ["get", "configmap"]:
            assert rest[4:] == ["--ignore-not-found", "--output=json"]
            found = self.config_maps.get((_flag(rest, "namespace"), rest[3]))
            return _ok(json.dumps(found) if found else "")
        if rest[1:3] == ["patch", "configmap"]:
            assert rest[4] == "--type=merge"
            found = self.config_maps.get((_flag(rest, "namespace"), rest[3]))
            if found is None:
                return _fail("configmaps not found")
            found["data"].update(json.loads(_flag(rest, "patch"))["data"])
            return _ok()
        if rest[0] == "delete" and rest[1].startswith("--raw="):
            # The deletion of a ConfigMap with a precondition on its version.
            path = rest[1].removeprefix("--raw=").split("/")
            assert path[:5] == ["", "api", "v1", "namespaces", path[4]]
            assert path[5] == "configmaps"
            key = (path[4], path[6])
            options = json.loads(Path(_flag(rest, "filename")).read_text())
            assert options["kind"] == "DeleteOptions"
            found = self.config_maps.get(key)
            if found is None:
                return _fail("configmaps not found")
            if found["metadata"]["resourceVersion"] != options["preconditions"]["resourceVersion"]:
                return _fail("Operation cannot be fulfilled: the ResourceVersion does not match")
            del self.config_maps[key]
            return _ok()
        if rest[:2] == ["get", "pods"]:
            # The gateways are counted wherever the chart's sessions namespace is.
            assert rest[2:4] == [
                "--all-namespaces",
                "--selector=heartwood.platform/role=hosted-gateway",
            ]
            # The control service stops gateways only under a hold whose drain is on.
            hold = self.config_maps.get(_HOLD)
            if hold is not None and hold["data"].get("drain") != "false":
                for name, listings in list(self.gateways.items()):
                    if listings is None:
                        continue
                    if listings <= 1:
                        del self.gateways[name]
                    else:
                        self.gateways[name] = listings - 1
            return _ok(" ".join(self.gateways))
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
        if (
            rest[1:4] == ["get", "statefulset", "heartwood-control"]
            and "--output=jsonpath={.status.readyReplicas}" in rest
        ):
            return _ok("1" if self.control_ready else "")
        if "get statefulsets" in joined:
            return _ok("heartwood-control heartwood-data postgresql")
        if rest[1] == "get" and rest[2] in ("deployment", "statefulset"):
            # A writer by name, which a backup left stopped or none.
            assert "--ignore-not-found" in rest
            if rest[3] not in self.stopped_writers:
                return _ok()
            before = str(self.stopped_writers[rest[3]])
            annotations = {gke_deployment.platform_backup.STOPPED: before}
            return _ok(
                json.dumps({"metadata": {"annotations": annotations}, "spec": {"replicas": 0}})
            )
        if rest[1] == "scale":
            return _ok()
        if rest[1] == "annotate":
            assert rest[-1] == gke_deployment.platform_backup.STOPPED + "-"
            del self.stopped_writers[rest[3]]
            return _ok()
        if "rollout status" in joined:
            return _ok()
        if rest[1:3] == ["get", "secret"]:
            assert rest[0] == "--namespace=heartwood-platform"
            assert rest[4] == "--ignore-not-found"
            if rest[3] == "heartwood-public-tls":
                assert rest[5] == "--output=json"
                return _ok(json.dumps(self.public_tls) if self.public_tls else "")
            assert rest[5].startswith("--output=go-template=")
            # The template prints a marker and never the value.
            found = self.secrets.get(rest[3])
            return _ok("present" if found and found.get("client-secret") else "")
        if rest[:2] == ["get", "persistentvolumes"]:
            items = [{"metadata": {"name": f"pvc-{i}"}} for i in range(self.volumes)]
            return _ok(json.dumps({"items": items}))
        if rest[:2] == ["delete", "namespace"]:
            self.namespaces -= set(rest[2:])
            if not self.namespaces & {"heartwood-platform", "heartwood-sessions"}:
                self.volumes = 0
            return _ok()
        if "wait" in rest:
            return _ok()
        raise AssertionError(f"unexpected kubectl {arguments}")

    def _helm(self, arguments: list[str]) -> Any:  # noqa: ANN401
        if arguments[0] == "template":
            # The render before the question needs no cluster.
            assert "--kube-context" not in arguments
            # The chart's schema refuses a trusted proxy source that is not a string.
            generated = Path(arguments[arguments.index("--set-json") - 1])
            sources = json.loads(generated.read_text())["control"]["gateways"]
            if not all(isinstance(item, str) for item in sources["trustedProxySources"]):
                return _fail("/control/gateways/trustedProxySources/0: got null, want string")
            return _ok(self.rendered)
        if self.in_cluster:
            assert "--kube-context" not in arguments
            arguments = ["--kube-context", _CONTEXT, *arguments]
        assert arguments[:2] == ["--kube-context", _CONTEXT]
        assert arguments[-2:] == ["--namespace", "heartwood-platform"]
        command = arguments[2]
        if command == "history":
            if not self.release:
                return _fail("release: not found")
            history = [
                {key: value for key, value in entry.items() if key != "values"}
                | {"revision": number}
                for number, entry in enumerate(self.release, start=1)
            ]
            return _ok(json.dumps(history[-1:] if "--max=1" in arguments else history))
        if command == "get":
            # The values of the last revision, whatever its status, or of the one named.
            assert arguments[3:5] == ["values", "heartwood-platform"]
            assert arguments[-4:-2] == ["--all", "--output=json"]
            revision = len(self.release)
            if arguments[5].startswith("--revision="):
                revision = int(arguments[5].removeprefix("--revision="))
            return _ok(json.dumps(self._values_of(revision)))
        if command == "status":
            return _ok() if self.release else _fail("release: not found")
        if command == "upgrade":
            # The gateways are stopped, under the update hold, before a release changes.
            if self.release and self.release[-1]["status"] not in ("pending-install",):
                assert self.config_maps[_HOLD]["data"]["drain"] == "true"
                assert not self.gateways
            self.values = [
                Path(arguments[i + 1]).read_text()
                for i, item in enumerate(arguments)
                if item == "--values"
            ]
            if "--install" in arguments:
                generated = json.loads(self.values[-1])
                if "deployment" in generated:
                    self.release_values["deployment"].update(generated["deployment"])
            description = _flag(arguments, "description")
            entry: dict[str, Any] = {"description": description}
            if "--reset-then-reuse-values" in arguments:
                # A rollout keeps the values of the deployed revision and names its commit.
                (pins,) = self.values
                entry["values"] = self._values_of(self._deployed()) | {
                    "deployment": yaml.safe_load(pins)["deployment"]
                }
            if self.interrupt_helm:
                status = "pending-upgrade" if self.release else "pending-install"
                self.release.append({**entry, "status": status})
                raise KeyboardInterrupt
            self._deploy_revision(entry)
            self.namespaces |= {"heartwood-platform", "heartwood-sessions", "hw-s-session"}
            self.volumes = 3
            self.balancer = True
            return _ok()
        if command == "rollback":
            # Without a revision, Helm returns to the revision before the last one.
            target = int(arguments[4]) if arguments[4].isdigit() else len(self.release) - 1
            entry = {"description": "rolled back"}
            if "values" in self.release[target - 1]:
                entry["values"] = self.release[target - 1]["values"]
            self.rollbacks.append(target)
            self._deploy_revision(entry)
            return _ok()
        if command == "uninstall":
            self.release = []
            return _ok()
        raise AssertionError(f"unexpected helm {arguments}")

    def _deployed(self) -> int:
        """The number of the last revision that Helm deployed."""
        return max(
            number
            for number, entry in enumerate(self.release, start=1)
            if entry["status"] == "deployed"
        )

    def _values_of(self, revision: int) -> dict[str, Any]:
        """The values of a revision; one that a deployment installed has the release's."""
        values: dict[str, Any] = self.release[revision - 1].get("values", self.release_values)
        return values

    def _deploy_revision(self, entry: dict[str, Any]) -> None:
        """Add a deployed revision, which supersedes the one deployed before."""
        for earlier in self.release:
            if earlier["status"] == "deployed":
                earlier["status"] = "superseded"
        self.release.append({**entry, "status": "deployed"})

    def _bash(self, arguments: list[str]) -> Any:  # noqa: ANN401
        script = Path(arguments[0]).name
        assert arguments[1] == _CONTEXT
        if script == "remove-prerequisites.sh":
            self.balancer = False
        return _ok()


class Prompt:
    def __init__(self, answer: str | None, calls: list[list[str]] | None = None) -> None:
        self.answer = answer
        self.questions: list[str] = []
        self.calls = calls
        # The number of commands that ran before each question.
        self.positions: list[int] = []

    def __call__(self, question: str) -> str | None:
        self.questions.append(question)
        if self.calls is not None:
            self.positions.append(len(self.calls))
        return self.answer


def _run(
    cloud: FakeCloud,
    tmp_path: Path,
    command: str,
    *extra: str,
    answer: str | None = "y",
    now: Callable[[], datetime] = lambda: _NOW,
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
        initialize_certificate=getattr(arguments, "initialize_certificate", False),
        state_prefix=arguments.state_prefix,
        control_plane_allowlist=tuple(getattr(arguments, "control_plane_allowlist", [])),
        continuous_deployment=getattr(arguments, "continuous_deployment", False),
        qualification=getattr(arguments, "qualification", False),
        provider_client_secret=getattr(arguments, "provider_client_secret", None) or "",
    )
    lines: list[str] = []
    prompt = Prompt(answer, cloud.calls)
    deployment = gke_deployment.Deployment(
        options,
        cloud,
        cloud,
        feed=cloud,
        ask=prompt,
        out=lines.append,
        sleep=lambda _: None,
        handshake=cloud.handshake,
        now=now,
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
        f"tls {_ADDRESS}",
    ]
    positions = [cloud.index(step) for step in order]
    assert positions == sorted(positions)
    prerequisites = cloud.calls[cloud.index("install-prerequisites.sh")]
    assert prerequisites[2:] == [_CONTEXT, "--load-balancer", _ADDRESS]
    # The limit that the system node pool configures is the check's source where the node
    # proxy does not serve the kubelet configuration.
    assert cloud.index("node-pools describe system") < cloud.index("check-node-requirements.sh")
    assert cloud.calls[cloud.index("check-node-requirements.sh")][2:] == [_CONTEXT, "4096", "4096"]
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
    assert generated["console"] == {"envoyBackendTrafficPolicy": True}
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
        options,
        cloud,
        cloud,
        ask=prompt,
        out=lines.append,
        sleep=lambda _: None,
        handshake=cloud.handshake,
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
        options,
        cloud,
        cloud,
        out=lambda _: None,
        sleep=lambda _: None,
        handshake=cloud.handshake,
    )
    with pytest.raises(KeyboardInterrupt):
        deployment.deploy()
    assert cloud.release[-1]["status"] == "pending-upgrade"
    cloud.interrupt_helm = False
    cloud.calls.clear()
    assert deployment.deploy() == 0
    assert _helm_steps(cloud) == ["rollback", "upgrade"]
    assert cloud.release[-1]["status"] == "deployed"


def test_a_deployment_rolls_an_interrupted_rollback_back_to_the_deployed_revision(
    tmp_path: Path,
) -> None:
    # A terminated rollout leaves its failed upgrade and the rollback that Helm started.
    cloud = FakeCloud()
    _run(cloud, tmp_path, "deploy")
    deployed = len(cloud.release)
    cloud.release.append({"status": "failed", "description": "gke-rollout"})
    cloud.release.append({"status": "pending-rollback", "description": "Rollback to 1"})
    cloud.calls.clear()
    status, _, _ = _run(cloud, tmp_path, "deploy")
    assert status == 0
    assert _helm_steps(cloud) == ["rollback", "upgrade"]
    # The revision before the last one is the failed upgrade.
    assert cloud.rollbacks == [deployed]


def test_a_deployment_rolls_a_pending_release_without_a_deployed_revision_back(
    tmp_path: Path,
) -> None:
    # A first installation that failed, and an upgrade that was interrupted after it.
    cloud = FakeCloud()
    _run(cloud, tmp_path, "deploy")
    cloud.release[-1]["status"] = "failed"
    cloud.release.append({"status": "pending-upgrade", "description": ""})
    cloud.calls.clear()
    status, _, _ = _run(cloud, tmp_path, "deploy")
    assert status == 0
    assert _helm_steps(cloud) == ["rollback", "upgrade"]
    # Helm returns to the revision before the last one.
    assert "rollback heartwood-platform --wait" in " ".join(cloud.commands("helm"))
    assert cloud.rollbacks == [1]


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


def test_a_node_pool_without_a_configured_limit_leaves_the_check_to_the_kubelet(
    tmp_path: Path,
) -> None:
    cloud = FakeCloud()
    cloud.kubelet_config = {}
    status, _, _ = _run(cloud, tmp_path, "deploy")
    assert status == 0
    assert cloud.calls[cloud.index("check-node-requirements.sh")][2:] == [_CONTEXT, "4096"]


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


# The Keycloak pod's vault volume as the chart renders it with an identity provider.
_VAULT = """        - name: vault
          secret:
            secretName: synthetic-sign-in
            defaultMode: 0440
"""
_SECRET_ID = "synthetic-client-secret"
_CLIENT_SECRET = "synthetic-value-7f3a9c"


def _provider_cloud() -> FakeCloud:
    cloud = FakeCloud()
    cloud.rendered = f"kind: Synthetic\n{_VAULT}"
    # Written with echo, so with a trailing newline.
    cloud.manager_secrets[_SECRET_ID] = f"{_CLIENT_SECRET}\n"
    return cloud


def _stored(cloud: FakeCloud) -> str:
    return base64.b64decode(cloud.secrets["synthetic-sign-in"]["client-secret"]).decode()


def test_the_client_secret_name_is_read_from_the_rendered_chart() -> None:
    from test_chart import _TEMPLATE

    provider = Path(__file__).parent / "fixtures" / "identity-provider.yaml"
    rendered = subprocess.run(
        [*_TEMPLATE, "--values", str(provider)], check=True, capture_output=True, text=True
    ).stdout
    assert gke_deployment._client_secret_name(rendered) == "example-identity-provider"
    plain = subprocess.run(_TEMPLATE, check=True, capture_output=True, text=True).stdout
    assert gke_deployment._client_secret_name(plain) == ""


def test_provider_cannot_copy_retained_certificate(tmp_path: Path) -> None:
    cloud = _provider_cloud()
    with pytest.raises(gke_project.SetupError, match="reserved"):
        _run(cloud, tmp_path, "deploy", "--provider-client-secret", "heartwood-public-tls")
    assert not any("secrets versions access" in " ".join(call) for call in cloud.calls)


def test_a_first_deploy_writes_the_client_secret_from_secret_manager(tmp_path: Path) -> None:
    cloud = _provider_cloud()
    status, lines, prompt = _run(cloud, tmp_path, "deploy", "--provider-client-secret", _SECRET_ID)
    assert status == 0
    assert _stored(cloud) == _CLIENT_SECRET
    # The secret is read before the question, so a missing one stops before any change,
    # and written once the cluster and the namespace exist, before the chart.
    read = cloud.index("secrets versions access latest")
    written = cloud.index("--filename=-")
    assert read < prompt.positions[0] <= cloud.index("apply -input")
    assert cloud.index("apply -input") < cloud.index("check-node-requirements.sh") < written
    assert written < cloud.index("upgrade --install heartwood-platform")
    assert _flag(cloud.calls[read], "secret") == _SECRET_ID
    # The value reaches kubectl only on its standard input, and no output names it.
    assert len(cloud.inputs) == 1
    sent = json.loads(cloud.inputs[0])["data"]["client-secret"]
    assert base64.b64decode(sent).decode() == _CLIENT_SECRET
    assert not any(_CLIENT_SECRET in item or sent in item for call in cloud.calls for item in call)
    assert (
        f"Secret synthetic-sign-in: written from the secret {_SECRET_ID} in Secret Manager."
        in lines
    )
    assert not any(_CLIENT_SECRET in line for line in lines)


def test_a_rerun_writes_the_same_client_secret_and_changes_nothing_else(tmp_path: Path) -> None:
    cloud = _provider_cloud()
    assert _run(cloud, tmp_path, "deploy", "--provider-client-secret", _SECRET_ID)[0] == 0
    revisions = len(cloud.release)
    status, lines, prompt = _run(cloud, tmp_path, "deploy", "--provider-client-secret", _SECRET_ID)
    assert status == 0
    assert not prompt.questions
    assert len(cloud.release) == revisions
    assert _stored(cloud) == _CLIENT_SECRET
    assert len(cloud.inputs) == 2
    assert any(line.startswith("No changes") for line in lines)


def test_a_provider_without_its_secret_stops_before_the_chart(tmp_path: Path) -> None:
    cloud = _provider_cloud()
    with pytest.raises(gke_project.SetupError) as raised:
        _run(cloud, tmp_path, "deploy")
    message = str(raised.value)
    assert "synthetic-sign-in" in message
    assert "--provider-client-secret" in message
    assert "Provider Registration" in message
    # The infrastructure stays, and no chart is installed and no secret read.
    assert cloud.applied
    assert not any("upgrade" in call for call in cloud.commands("helm"))
    assert not any("secrets" in call for call in cloud.commands("gcloud"))
    assert _HOLD not in cloud.config_maps
    # A rerun with the option continues.
    assert _run(cloud, tmp_path, "deploy", "--provider-client-secret", _SECRET_ID)[0] == 0
    assert _stored(cloud) == _CLIENT_SECRET


def test_a_provider_whose_secret_exists_needs_no_option(tmp_path: Path) -> None:
    cloud = _provider_cloud()
    cloud.secrets["synthetic-sign-in"] = {"client-secret": "c3ludGhldGlj"}
    status, _, _ = _run(cloud, tmp_path, "deploy")
    assert status == 0
    assert cloud.secrets["synthetic-sign-in"] == {"client-secret": "c3ludGhldGlj"}
    assert not cloud.inputs
    assert not any("secrets" in call for call in cloud.commands("gcloud"))


def test_a_secret_without_the_client_secret_key_counts_as_missing(tmp_path: Path) -> None:
    cloud = _provider_cloud()
    cloud.secrets["synthetic-sign-in"] = {"other": "c3ludGhldGlj"}
    with pytest.raises(gke_project.SetupError, match="synthetic-sign-in"):
        _run(cloud, tmp_path, "deploy")
    assert not any("upgrade" in call for call in cloud.commands("helm"))


def test_the_option_without_an_identity_provider_stops_before_any_change(
    tmp_path: Path,
) -> None:
    cloud = FakeCloud()
    cloud.manager_secrets[_SECRET_ID] = _CLIENT_SECRET
    with pytest.raises(gke_project.SetupError, match="needs an identity provider"):
        _run(cloud, tmp_path, "deploy", "--provider-client-secret", _SECRET_ID)
    assert not cloud.applied
    assert not any("secrets" in call for call in cloud.commands("gcloud"))


@pytest.mark.parametrize("value", ["", "\n"])
def test_an_empty_client_secret_stops_before_any_change(tmp_path: Path, value: str) -> None:
    cloud = _provider_cloud()
    cloud.manager_secrets[_SECRET_ID] = value
    with pytest.raises(gke_project.SetupError, match="is empty"):
        _run(cloud, tmp_path, "deploy", "--provider-client-secret", _SECRET_ID)
    assert not cloud.applied


def test_an_unreadable_secret_stops_before_any_change(tmp_path: Path) -> None:
    cloud = _provider_cloud()
    with pytest.raises(gke_project.SetupError, match="NOT_FOUND"):
        _run(cloud, tmp_path, "deploy", "--provider-client-secret", "another-secret")
    assert not cloud.applied


def test_a_secret_id_that_secret_manager_refuses_is_refused(tmp_path: Path) -> None:
    images = tmp_path / "images.yaml"
    images.write_text("images: {}\n")
    with pytest.raises(SystemExit):
        gke_deployment.parse(
            [
                "deploy",
                "--project",
                _PROJECT,
                "--images",
                str(images),
                "--provider-client-secret",
                "projects/x/secrets/y",
            ]
        )


def test_main_never_shows_the_client_secret_also_when_kubectl_fails(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cloud = _provider_cloud()
    encoded = base64.b64encode(_CLIENT_SECRET.encode()).decode()
    images = tmp_path / "images.yaml"
    images.write_text("images: {}\n")
    argv = ["deploy", "--project", _PROJECT, "--images", str(images), "--yes"]
    argv += ["--provider-client-secret", _SECRET_ID]
    run = {"run": cloud, "stream": cloud, "feed": cloud, "handshake": cloud.handshake}
    # An error that quotes the manifest shows neither the value nor its encoding.
    cloud.failures["--filename=-"] = _fail(f'error: invalid "{encoded}" and "{_CLIENT_SECRET}"')
    assert gke_deployment.main(argv, sleep=lambda _: None, **run) == 1
    failed = capsys.readouterr()
    assert "kubectl apply of the Secret synthetic-sign-in failed" in failed.err
    del cloud.failures["--filename=-"]
    assert gke_deployment.main(argv, sleep=lambda _: None, **run) == 0
    succeeded = capsys.readouterr()
    assert _stored(cloud) == _CLIENT_SECRET
    for output in (failed.out, failed.err, succeeded.out, succeeded.err):
        assert _CLIENT_SECRET not in output
        assert encoded not in output


class RetainedCertificate:
    """The verified pair returned by Secret Manager, without any private material."""

    def __init__(self) -> None:
        self.pair: dict[str, str] | None = {
            "tls.crt": "public",
            "tls.key": "synthetic-tls-material",
        }
        self.confirmed = 0

    def load(self) -> dict[str, str] | None:
        return self.pair

    def confirm(self, data: dict[str, str] | None) -> None:
        assert data == self.pair
        self.confirmed += 1

    def save(self, data: dict[str, str]) -> None:
        self.pair = data


@pytest.fixture
def tls_store(monkeypatch: pytest.MonkeyPatch) -> RetainedCertificate:
    store = RetainedCertificate()
    monkeypatch.setattr(gke_deployment.Deployment, "_tls_store", lambda *_: store)
    monkeypatch.setattr(gke_deployment.gke_tls_material, "reusable", lambda *_: True)
    return store


def test_bootstrap_precedes_certificate_and_never_overwrites_renewal(
    tmp_path: Path, tls_store: RetainedCertificate
) -> None:
    cloud = FakeCloud()
    dns = ["--dns-zone", "heartwood", "--dns-name", "dev.example.org"]
    _run(cloud, tmp_path, "deploy", *dns)
    assert cloud.public_tls is not None
    assert cloud.public_tls["data"] == tls_store.pair
    assert tls_store.confirmed == 1
    assert cloud.index("create --filename=-") < cloud.index("certificate.json")
    assert "synthetic-tls-material" not in str(cloud.calls)
    cloud.public_tls["data"]["tls.crt"] = "renewed"
    cloud.calls.clear()
    _run(cloud, tmp_path, "deploy", *dns)
    assert not any("create --filename=-" in " ".join(call) for call in cloud.calls)
    assert tls_store.pair == {"tls.crt": "renewed", "tls.key": "synthetic-tls-material"}
    _run(cloud, tmp_path, "remove", "--yes")
    assert tls_store.confirmed == 2


@pytest.mark.parametrize(
    "args",
    [
        [],
        ["--qualification"],
        ["--dns-zone", "heartwood", "--dns-name", "dev.example.org", "--staging-certificate"],
    ],
)
def test_fixture_access_is_checked_before_apply(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, args: list[str]
) -> None:
    cloud = FakeCloud()

    cloud.secret_manager = True

    def refuse(project: str, _api: object, *, trusted: bool) -> None:
        assert project == _PROJECT
        assert not trusted
        raise gke_project.SetupError("grant remains")

    monkeypatch.setattr(gke_deployment.gke_tls_access, "check_access", refuse)
    with pytest.raises(gke_project.SetupError, match="grant remains"):
        _run(cloud, tmp_path, "deploy", *args)
    assert not cloud.applied
    assert not cloud.qualification_binding


def test_qualification_rechecks_access_before_binding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cloud = FakeCloud()

    def check(_project: str, _api: object, *, trusted: bool) -> None:
        assert not trusted
        if cloud.applied:
            raise gke_project.SetupError("grant restored")

    monkeypatch.setattr(gke_deployment.gke_tls_access, "check_access", check)
    with pytest.raises(gke_project.SetupError, match="grant restored"):
        _run(cloud, tmp_path, "deploy", "--qualification")
    assert not cloud.qualification_binding


def test_qualification_binding_blocks_bootstrap(
    tmp_path: Path, tls_store: RetainedCertificate
) -> None:
    cloud = FakeCloud()
    _run(cloud, tmp_path, "deploy", "--qualification")
    with pytest.raises(gke_project.SetupError, match="Remove qualification"):
        _run(cloud, tmp_path, "deploy", "--dns-zone", "heartwood", "--dns-name", "dev.example.org")
    assert not tls_store.confirmed
    assert not cloud.public_tls


@pytest.mark.usefixtures("tls_store")
def test_writer_is_checked_before_success(tmp_path: Path) -> None:
    cloud = FakeCloud()
    cloud.failures["--for=condition=Complete job/heartwood-tls-check-"] = _fail("writer failed")
    with pytest.raises(gke_project.SetupError, match="writer failed"):
        _run(cloud, tmp_path, "deploy", "--dns-zone", "heartwood", "--dns-name", "dev.example.org")
    with pytest.raises(gke_project.SetupError, match="writer failed"):
        _run(cloud, tmp_path, "deploy", "--dns-zone", "heartwood", "--dns-name", "dev.example.org")
    assert cloud.index("--from=cronjob/heartwood-public-tls") < cloud.index(
        "--for=condition=Complete job/"
    )


def test_trust_dependencies_checked_even_for_first_issuance(
    tmp_path: Path, tls_store: RetainedCertificate, monkeypatch: pytest.MonkeyPatch
) -> None:
    cloud = FakeCloud()
    tls_store.pair = None

    def unavailable() -> None:
        raise RuntimeError

    monkeypatch.setattr(gke_deployment.gke_tls_material, "check_dependencies", unavailable)
    with pytest.raises(gke_project.SetupError, match="Check the public TLS"):
        _run(
            cloud,
            tmp_path,
            "deploy",
            "--dns-zone",
            "heartwood",
            "--dns-name",
            "dev.example.org",
            "--initialize-certificate",
        )
    assert not cloud.applied


def test_missing_retained_certificate_requires_explicit_first_issuance(
    tmp_path: Path, tls_store: RetainedCertificate
) -> None:
    cloud = FakeCloud()
    tls_store.pair = None
    with pytest.raises(gke_project.SetupError, match="initialize-certificate"):
        _run(cloud, tmp_path, "deploy", "--dns-zone", "heartwood", "--dns-name", "dev.example.org")
    assert not any("apply" in call for call in cloud.commands("tofu"))


def test_missing_live_tls_requires_confirmation_even_without_release_change(
    tmp_path: Path, tls_store: RetainedCertificate
) -> None:
    cloud = FakeCloud()
    dns = ["--dns-zone", "heartwood", "--dns-name", "dev.example.org"]
    _run(cloud, tmp_path, "deploy", *dns)
    cloud.public_tls = None
    _, _, prompt = _run(cloud, tmp_path, "deploy", *dns, answer="n")
    assert prompt.questions
    assert cloud.public_tls is None
    assert tls_store.confirmed == 1


def test_removal_stops_if_public_tls_cannot_be_confirmed(
    tmp_path: Path, tls_store: RetainedCertificate, monkeypatch: pytest.MonkeyPatch
) -> None:
    cloud = FakeCloud()
    _run(cloud, tmp_path, "deploy", "--dns-zone", "heartwood", "--dns-name", "dev.example.org")

    def refuse(_: object) -> None:
        raise RuntimeError("synthetic-tls-material")

    monkeypatch.setattr(tls_store, "confirm", refuse)
    cloud.calls.clear()
    with pytest.raises(gke_project.SetupError, match="Cannot confirm") as caught:
        _run(cloud, tmp_path, "remove", "--yes")
    assert cloud.index("deployment/cert-manager --replicas=0") < cloud.index(
        "deployment/cert-manager --replicas=1"
    )
    assert "synthetic-tls-material" not in str(caught.value)
    assert not any("destroy" in call or "uninstall" in call for call in cloud.calls)


@pytest.mark.usefixtures("tls_store")
@pytest.mark.parametrize("missing", [True, False])
def test_removal_requires_the_production_secret(tmp_path: Path, *, missing: bool) -> None:
    cloud = FakeCloud()
    _run(cloud, tmp_path, "deploy", "--dns-zone", "heartwood", "--dns-name", "dev.example.org")
    assert cloud.public_tls
    if missing:
        cloud.public_tls = None
    else:
        cloud.public_tls["metadata"]["annotations"]["cert-manager.io/issuer-name"] = (
            "letsencrypt-staging"
        )
    cloud.calls.clear()
    with pytest.raises(gke_project.SetupError, match="TLS"):
        _run(cloud, tmp_path, "remove", "--yes")
    assert not any("destroy" in call or "uninstall" in call for call in cloud.calls)


def test_failed_removal_restarts_issuer(tmp_path: Path, tls_store: RetainedCertificate) -> None:
    cloud = FakeCloud()
    _run(cloud, tmp_path, "deploy", "--dns-zone", "heartwood", "--dns-name", "dev.example.org")
    cloud.failures["uninstall heartwood-platform"] = _fail("uninstall failed")
    with pytest.raises(gke_project.SetupError, match="uninstall failed"):
        _run(cloud, tmp_path, "remove", "--yes")
    assert tls_store.confirmed == 2
    assert cloud.index("uninstall heartwood-platform") < cloud.index(
        "deployment/cert-manager --replicas=1"
    )


def test_existing_fixture_release_blocks_public_bootstrap(
    tmp_path: Path, tls_store: RetainedCertificate
) -> None:
    cloud = FakeCloud()
    _run(cloud, tmp_path, "deploy")
    with pytest.raises(gke_project.SetupError, match="Remove the test"):
        _run(cloud, tmp_path, "deploy", "--dns-zone", "heartwood", "--dns-name", "dev.example.org")
    assert tls_store.confirmed == 0
    assert cloud.public_tls is None


def test_staging_uses_isolated_secret_and_no_production_store(tmp_path: Path) -> None:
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
    assert cloud.certificate["spec"]["secretName"] == "heartwood-public-tls-staging"
    assert cloud.public_tls is None


@pytest.mark.usefixtures("tls_store")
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
    assert generated["console"] == {"host": "dev.example.org", "envoyBackendTrafficPolicy": True}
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
        ["--initialize-certificate"],
        ["--dns-zone", "heartwood", "--dns-name", "dev.example.org", "--qualification"],
        [
            "--dns-zone",
            "heartwood",
            "--dns-name",
            "dev.example.org",
            "--initialize-certificate",
            "--staging-certificate",
        ],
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
    (policy,) = [
        item
        for item in objects
        if item["kind"] == "BackendTrafficPolicy"
        and item["metadata"]["name"] == "heartwood-console"
    ]
    assert policy["spec"] == {
        "targetRefs": [
            {
                "group": "gateway.networking.k8s.io",
                "kind": "HTTPRoute",
                "name": "heartwood-console",
            }
        ],
        "timeout": {"http": {"connectionIdleTimeout": "3s"}},
    }


@pytest.mark.usefixtures("tls_store")
def test_switching_to_staging_requires_removing_the_trusted_installation(tmp_path: Path) -> None:
    cloud = FakeCloud()
    dns = ["--dns-zone", "heartwood", "--dns-name", "dev.example.org"]
    _run(cloud, tmp_path, "deploy", *dns)
    cloud.calls.clear()
    with pytest.raises(gke_project.SetupError, match="trusted installation"):
        _run(cloud, tmp_path, "deploy", *dns, "--staging-certificate")
    assert cloud.certificate["spec"]["issuerRef"]["name"] == "letsencrypt"
    assert not any("install-prerequisites.sh" in " ".join(c) for c in cloud.calls)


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


@pytest.mark.usefixtures("tls_store")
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


@pytest.mark.usefixtures("tls_store")
def test_an_untrusted_certificate_is_reported_as_a_trust_store_failure(tmp_path: Path) -> None:
    cloud = FakeCloud()
    failure = ssl.SSLCertVerificationError(1, "certificate verify failed")
    failure.verify_message = "unable to get local issuer certificate"
    cloud.handshake_error = failure
    dns = ["--dns-zone", "heartwood", "--dns-name", "dev.example.org"]
    with pytest.raises(gke_project.SetupError, match="trust store of this machine"):
        _run(cloud, tmp_path, "deploy", *dns)


@pytest.mark.parametrize("state", ["ERROR", "STOPPING", "PROVISIONING"])
def test_removal_refuses_an_unverifiable_cluster(tmp_path: Path, state: str) -> None:
    cloud = FakeCloud()
    _run(cloud, tmp_path, "deploy")
    cloud.cluster_status = state
    cloud.calls.clear()
    with pytest.raises(gke_project.SetupError, match="Cannot verify the TLS Secret"):
        _run(cloud, tmp_path, "remove", "--yes")
    assert not any("destroy" in call for call in cloud.commands("tofu"))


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


# The update hold around an upgrade.


def _upgrade(cloud: FakeCloud, tmp_path: Path, *extra: str) -> tuple[int, list[str]]:
    """Deploy again with a changed values file, which upgrades the installed release."""
    values = tmp_path / "deployment.yaml"
    count = len(cloud.release)
    cloud.calls.clear()
    images = tmp_path / "images.yaml"
    arguments = gke_deployment.parse(
        ["deploy", "--project", _PROJECT, "--images", str(images), "--yes", *extra]
    )
    values.write_text(f"projects: [{{id: demo-{count}}}]\n")
    options = gke_deployment.Options(
        project=_PROJECT,
        yes=True,
        images=images,
        values=(values,),
        control_plane_allowlist=tuple(arguments.control_plane_allowlist),
        continuous_deployment=arguments.continuous_deployment,
        qualification=arguments.qualification,
    )
    lines: list[str] = []
    deployment = gke_deployment.Deployment(
        options,
        cloud,
        cloud,
        out=lines.append,
        sleep=lambda seconds: cloud.calls.append(["sleep", str(seconds)]),
        handshake=cloud.handshake,
        now=lambda: _NOW,
    )
    return deployment.deploy(), lines


def test_a_first_installation_takes_no_hold(tmp_path: Path) -> None:
    cloud = FakeCloud()
    _run(cloud, tmp_path, "deploy")
    kubectl = cloud.commands("kubectl")
    # The run looks for a hold of another deployment and takes none of its own.
    assert any("get configmap heartwood-update-hold" in call for call in kubectl)
    assert not any("create --filename" in call for call in kubectl)
    assert not any("get pods" in call for call in kubectl)


def test_an_upgrade_holds_the_platform_until_the_gateways_stopped(tmp_path: Path) -> None:
    cloud = _deployed(tmp_path)
    cloud.gateways = {"hw-gw-a": 1, "hw-gw-b": 3}
    status, lines = _upgrade(cloud, tmp_path)
    assert status == 0
    # The fake release refuses an upgrade without the hold or with a gateway left.
    assert cloud.release[-1]["status"] == "deployed"
    assert cloud.gateways == {}
    assert _HOLD not in cloud.config_maps
    create = cloud.index("create --filename")
    upgrade = cloud.index("upgrade --install")
    release = cloud.index(_RELEASE)
    listings = [i for i, call in enumerate(cloud.calls) if "get pods" in " ".join(call)]
    assert len(listings) == 3
    assert create < listings[0] < listings[-1] < upgrade < release
    # Each listing follows a pause, so a launch from before the hold has its pod.
    assert cloud.calls[listings[0] - 1] == ["sleep", "10"]
    assert any(line.startswith("Took the update hold") for line in lines)
    assert "Released the update hold heartwood-update-hold." in lines


def test_the_hold_names_its_holder_and_expiry(tmp_path: Path) -> None:
    cloud = _deployed(tmp_path)
    seen: list[dict[str, Any]] = []
    listed = cloud._kubectl

    def record() -> None:
        if _HOLD in cloud.config_maps:
            seen.append(dict(cloud.config_maps[_HOLD]["data"]))

    def observe(arguments: list[str]) -> Any:  # noqa: ANN401
        if "get pods" in " ".join(arguments):
            record()
        return listed(arguments)

    def prerequisites(arguments: list[str]) -> Any:  # noqa: ANN401
        record()
        return script(arguments)

    script = cloud._bash
    cloud._kubectl = observe  # type: ignore[method-assign]
    cloud._bash = prerequisites  # type: ignore[method-assign]
    assert _upgrade(cloud, tmp_path)[0] == 0
    taken = {
        "holder": "deploy, started 2026-12-16T12:00:00+00:00",
        "expires_at": (_NOW + timedelta(hours=2)).isoformat(),
    }
    # The hold refuses launches while the prerequisites change and drains the gateways
    # only once the release changes.
    assert seen[0] == {**taken, "drain": "false"}
    assert seen[-1] == {**taken, "drain": "true"}


def test_a_gateway_that_runs_work_fails_the_upgrade_before_the_release_changes(
    tmp_path: Path,
) -> None:
    cloud = _deployed(tmp_path)
    cloud.gateways = {"hw-gw-busy": None}
    revisions = len(cloud.release)
    with pytest.raises(gke_project.SetupError, match=r"1 session gateway\(s\) still ran work"):
        _upgrade(cloud, tmp_path)
    assert len(cloud.release) == revisions
    # 180 checks, 10 seconds apart, and the hold is released for the sessions.
    assert cloud.calls.count(["sleep", "10"]) == 180
    assert _HOLD not in cloud.config_maps


def test_a_hold_of_another_deployment_stops_a_deployment_before_it_changes_the_cluster(
    tmp_path: Path,
) -> None:
    cloud = _deployed(tmp_path)
    cloud.config_maps[_HOLD] = {
        "metadata": {"namespace": _HOLD[0], "name": _HOLD[1], "resourceVersion": "7"},
        "data": {
            "holder": "rollout of 0123",
            "expires_at": (_NOW + timedelta(minutes=5)).isoformat(),
        },
    }
    # Also a run that would not change the release stops, before the prerequisites.
    with pytest.raises(gke_project.SetupError, match="holds the platform"):
        _run(cloud, tmp_path, "deploy", "--continuous-deployment")
    assert cloud.commands("bash") == []
    assert cloud.deployment_objects == {}


def test_a_hold_of_another_deployment_stops_the_upgrade(tmp_path: Path) -> None:
    cloud = _deployed(tmp_path)
    other = {
        "metadata": {"namespace": _HOLD[0], "name": _HOLD[1], "resourceVersion": "7"},
        "data": {
            "holder": "rollout of 0123",
            "expires_at": (_NOW + timedelta(minutes=5)).isoformat(),
        },
    }
    cloud.config_maps[_HOLD] = other
    revisions = len(cloud.release)
    with pytest.raises(gke_project.SetupError, match=r"rollout of 0123.*holds the platform"):
        _upgrade(cloud, tmp_path)
    assert len(cloud.release) == revisions
    # The other deployment's hold stays.
    assert cloud.config_maps[_HOLD] is other
    assert not any("get pods" in call for call in cloud.commands("kubectl"))


@pytest.mark.parametrize(
    "data", [{}, {"expires_at": "soon"}, {"expires_at": "2026-12-16T11:00:00"}]
)
def test_a_hold_without_a_readable_expiry_stops_the_upgrade(
    tmp_path: Path, data: dict[str, str]
) -> None:
    cloud = _deployed(tmp_path)
    cloud.config_maps[_HOLD] = {
        "metadata": {"namespace": _HOLD[0], "name": _HOLD[1], "resourceVersion": "7"},
        "data": data,
    }
    with pytest.raises(gke_project.SetupError, match="until it is deleted"):
        _upgrade(cloud, tmp_path)


def test_an_expired_hold_is_replaced_at_the_version_that_was_read(tmp_path: Path) -> None:
    cloud = _deployed(tmp_path)
    cloud.config_maps[_HOLD] = {
        "metadata": {"namespace": _HOLD[0], "name": _HOLD[1], "resourceVersion": "7"},
        "data": {"holder": "deploy", "expires_at": (_NOW - timedelta(seconds=1)).isoformat()},
    }
    assert _upgrade(cloud, tmp_path)[0] == 0
    kubectl = cloud.commands("kubectl")
    assert any("replace --filename" in call for call in kubectl)
    assert not any("create --filename" in call for call in kubectl)
    assert _HOLD not in cloud.config_maps


def test_an_expired_hold_that_another_deployment_took_meanwhile_stops_the_upgrade(
    tmp_path: Path,
) -> None:
    cloud = _deployed(tmp_path)
    cloud.config_maps[_HOLD] = {
        "metadata": {"namespace": _HOLD[0], "name": _HOLD[1], "resourceVersion": "7"},
        "data": {"holder": "deploy", "expires_at": (_NOW - timedelta(seconds=1)).isoformat()},
    }
    read = cloud._kubectl

    def taken(arguments: list[str]) -> Any:  # noqa: ANN401
        result = read(arguments)
        if "get configmap heartwood-update-hold" in " ".join(arguments):
            # Another deployment replaces the expired hold after this one read it.
            metadata = cloud.config_maps[_HOLD]["metadata"]
            metadata["resourceVersion"] = str(int(metadata["resourceVersion"]) + 1)
        return result

    cloud._kubectl = taken  # type: ignore[method-assign]
    revisions = len(cloud.release)
    with pytest.raises(gke_project.SetupError, match="could not be taken"):
        _upgrade(cloud, tmp_path)
    assert len(cloud.release) == revisions
    assert _HOLD in cloud.config_maps


def test_a_failed_upgrade_releases_the_hold(tmp_path: Path) -> None:
    cloud = _deployed(tmp_path)
    cloud.failures["upgrade --install"] = _fail("timed out")
    with pytest.raises(gke_project.SetupError, match="helm --kube-context"):
        _upgrade(cloud, tmp_path)
    assert _HOLD not in cloud.config_maps


def test_a_hold_that_cannot_be_released_is_reported_and_left_to_its_expiry(
    tmp_path: Path,
) -> None:
    cloud = _deployed(tmp_path)
    cloud.failures[_RELEASE] = _fail("forbidden")
    status, lines = _upgrade(cloud, tmp_path)
    assert status == 0
    assert any("could not be released and ends 120 minutes after" in line for line in lines)


def test_a_hold_that_changed_after_it_was_read_for_the_release_stays(tmp_path: Path) -> None:
    cloud = _deployed(tmp_path)
    read = cloud._kubectl
    deletions: list[dict[str, Any]] = []

    def replaced(arguments: list[str]) -> Any:  # noqa: ANN401
        if any(item.startswith("--raw=") for item in arguments):
            deletions.append(json.loads(Path(_flag(arguments, "filename")).read_text()))
        result = read(arguments)
        upgraded = any("upgrade --install" in " ".join(call) for call in cloud.calls)
        if upgraded and "get configmap heartwood-update-hold" in " ".join(arguments):
            # The hold changes between the read of the release and the deletion.
            metadata = cloud.config_maps[_HOLD]["metadata"]
            metadata["resourceVersion"] = str(int(metadata["resourceVersion"]) + 1)
        return result

    cloud._kubectl = replaced  # type: ignore[method-assign]
    status, lines = _upgrade(cloud, tmp_path)
    assert status == 0
    assert _HOLD in cloud.config_maps
    assert any("could not be released" in line for line in lines)
    (options,) = deletions
    assert options["preconditions"] == {"resourceVersion": str(cloud.versions)}


@pytest.mark.parametrize("command", ["suspend", "resume", "remove"])
def test_a_hold_of_a_deployment_stops_a_suspension_a_resumption_and_a_removal(
    tmp_path: Path, command: str
) -> None:
    cloud = _deployed(tmp_path)
    hold = {
        "metadata": {"namespace": _HOLD[0], "name": _HOLD[1], "resourceVersion": "7"},
        "data": {
            "holder": "rollout of 0123",
            "expires_at": (_NOW + timedelta(minutes=5)).isoformat(),
        },
    }
    cloud.config_maps[_HOLD] = hold
    with pytest.raises(gke_project.SetupError, match=r"rollout of 0123.*holds the platform"):
        _run(cloud, tmp_path, command, "--yes")
    assert cloud.config_maps[_HOLD] is hold
    assert cloud.release[-1]["status"] == "deployed"
    assert cloud.applied
    assert all(pool["target"] == pool["instances"] for pool in cloud.pools.values())
    assert cloud.pools["system"]["enabled"]
    assert not any("resize" in call or "update" in call for call in cloud.commands("gcloud"))
    # An expired hold stops neither.
    hold["data"]["expires_at"] = (_NOW - timedelta(seconds=1)).isoformat()
    assert _run(cloud, tmp_path, command, "--yes")[0] == 0


def test_a_rollout_that_starts_while_a_deployment_installs_the_prerequisites_is_refused(
    tmp_path: Path,
) -> None:
    cloud = FakeCloud()
    _run(cloud, tmp_path, "deploy", "--continuous-deployment")
    script = cloud._bash
    refusals: list[str] = []

    def roll_out_meanwhile(arguments: list[str]) -> Any:  # noqa: ANN401
        if Path(arguments[0]).name == "install-prerequisites.sh":
            cloud.in_cluster = True
            try:
                deployment, _ = _roll_out(cloud)
                with pytest.raises(gke_deployment.RolloutRefusedError) as refused:
                    deployment.rollout()
                refusals.append(str(refused.value))
            finally:
                cloud.in_cluster = False
        return script(arguments)

    cloud._bash = roll_out_meanwhile  # type: ignore[method-assign]
    cloud.calls.clear()
    # A run that changes nothing holds the platform too, without waiting for the gateways.
    status, lines, _ = _run(cloud, tmp_path, "deploy", "--continuous-deployment")
    assert status == 0
    (refusal,) = refusals
    assert "deploy, started 2026-12-16T12:00:00+00:00" in refusal
    assert "holds the platform" in refusal
    assert not any("upgrade heartwood-platform" in call for call in cloud.commands("helm"))
    assert not any("get pods" in call for call in cloud.commands("kubectl"))
    # The drain of the hold stays off, so the control service stops no gateway.
    assert not any("replace --filename" in call for call in cloud.commands("kubectl"))
    # The hold spans the prerequisites and the record of the deployed commit.
    marker = max(
        i
        for i, call in enumerate(cloud.calls)
        if "apply-heartwood-deployment.json" in " ".join(call)
    )
    take = cloud.index("create --filename")
    assert take < cloud.index("install-prerequisites.sh") < marker
    assert marker < cloud.index(_RELEASE)
    assert _HOLD not in cloud.config_maps
    assert "Released the update hold heartwood-update-hold." in lines


_ALLOWLIST = ("--control-plane-allowlist", "203.0.113.0/24")


def test_a_deployment_holds_the_platform_while_opentofu_changes_the_cluster(
    tmp_path: Path,
) -> None:
    cloud = FakeCloud()
    _run(cloud, tmp_path, "deploy", "--continuous-deployment")
    tofu, script = cloud._tofu, cloud._bash
    refusals: list[str] = []
    held: list[dict[str, Any]] = []

    def roll_out_meanwhile(arguments: list[str]) -> Any:  # noqa: ANN401
        if arguments[1] == "apply":
            held.append(json.loads(json.dumps(cloud.config_maps[_HOLD])))
            cloud.in_cluster = True
            try:
                deployment, _ = _roll_out(cloud)
                with pytest.raises(gke_deployment.RolloutRefusedError) as refused:
                    deployment.rollout()
                refusals.append(str(refused.value))
            finally:
                cloud.in_cluster = False
        return tofu(arguments)

    def prerequisites(arguments: list[str]) -> Any:  # noqa: ANN401
        if Path(arguments[0]).name == "install-prerequisites.sh":
            held.append(json.loads(json.dumps(cloud.config_maps[_HOLD])))
        return script(arguments)

    cloud._tofu = roll_out_meanwhile  # type: ignore[method-assign]
    cloud._bash = prerequisites  # type: ignore[method-assign]
    cloud.calls.clear()
    # The apply takes an hour by the clock, which reads the later time once it ran.
    clock = lambda: _NOW + timedelta(hours=1 if held else 0)  # noqa: E731
    # A changed allowlist changes the cluster, but neither the chart nor its values.
    status, lines, _ = _run(
        cloud, tmp_path, "deploy", "--continuous-deployment", *_ALLOWLIST, now=clock
    )
    assert status == 0
    (refusal,) = refusals
    assert "deploy, started 2026-12-16T12:00:00+00:00" in refusal
    assert "holds the platform" in refusal
    # The hold, with its drain off, is taken before OpenTofu applies and renewed after.
    applying, installing = held
    assert applying["data"]["drain"] == installing["data"]["drain"] == "false"
    assert applying["data"]["holder"] == installing["data"]["holder"]
    assert applying["metadata"]["resourceVersion"] != installing["metadata"]["resourceVersion"]
    assert applying["data"]["expires_at"] == (_NOW + timedelta(hours=2)).isoformat()
    assert installing["data"]["expires_at"] == (_NOW + timedelta(hours=3)).isoformat()
    order = [
        "get-credentials",
        "create --filename",
        "apply -input=false",
        "replace --filename",
        "install-prerequisites.sh",
        _RELEASE,
    ]
    positions = [cloud.index(step) for step in order]
    assert positions == sorted(positions)
    assert not any("upgrade heartwood-platform" in call for call in cloud.commands("helm"))
    assert not any("get pods" in call for call in cloud.commands("kubectl"))
    assert _HOLD not in cloud.config_maps
    assert "Released the update hold heartwood-update-hold." in lines


def test_a_hold_of_another_deployment_stops_a_deployment_before_opentofu_applies(
    tmp_path: Path,
) -> None:
    cloud = _deployed(tmp_path)
    other = {
        "metadata": {"namespace": _HOLD[0], "name": _HOLD[1], "resourceVersion": "7"},
        "data": {
            "holder": "rollout of 0123",
            "expires_at": (_NOW + timedelta(minutes=5)).isoformat(),
        },
    }
    cloud.config_maps[_HOLD] = other
    with pytest.raises(gke_project.SetupError, match=r"rollout of 0123.*holds the platform"):
        _run(cloud, tmp_path, "deploy", *_ALLOWLIST)
    assert not any(" apply " in f" {call} " for call in cloud.commands("tofu"))
    assert cloud.commands("bash") == []
    assert cloud.config_maps[_HOLD] is other


def test_a_hold_that_is_gone_after_opentofu_changed_the_cluster_stops_the_deployment(
    tmp_path: Path,
) -> None:
    cloud = _deployed(tmp_path)
    tofu = cloud._tofu

    def delete_the_hold(arguments: list[str]) -> Any:  # noqa: ANN401
        if arguments[1] == "apply":
            del cloud.config_maps[_HOLD]
        return tofu(arguments)

    cloud._tofu = delete_the_hold  # type: ignore[method-assign]
    revisions = len(cloud.release)
    with pytest.raises(gke_deployment.RolloutRefusedError, match="could not be renewed"):
        _run(cloud, tmp_path, "deploy", *_ALLOWLIST)
    assert cloud.commands("bash") == []
    assert len(cloud.release) == revisions


def test_a_cluster_endpoint_turned_off_outside_opentofu_is_turned_on_again(
    tmp_path: Path,
) -> None:
    cloud = _deployed(tmp_path)
    cloud.dns_access = False
    status, lines, prompt = _run(cloud, tmp_path, "deploy")
    assert status == 0
    assert cloud.dns_access
    updates = [i for i, call in enumerate(cloud.calls) if "--enable-dns-access" in call]
    assert len(updates) == 1
    assert any("accepts traffic again" in line for line in lines)
    # The plan shows the change, so the run fetches no credentials before the question,
    # and turns the endpoint on again only after it.
    (asked,) = prompt.positions
    credentials = [i for i, call in enumerate(cloud.calls) if "get-credentials" in call]
    assert asked <= min(credentials) < updates[0]


def test_a_deploy_whose_plan_misses_an_endpoint_that_is_off_names_the_gcloud_command(
    tmp_path: Path,
) -> None:
    cloud = _deployed(tmp_path)
    cloud.dns_access = False
    cloud.drift_planned = False
    with pytest.raises(gke_project.SetupError) as raised:
        _run(cloud, tmp_path, "deploy")
    message = str(raised.value)
    command = (
        f"gcloud container clusters update {_CLUSTER} --location={_LOCATION} "
        f"--project={_PROJECT} --enable-dns-access"
    )
    assert command in message
    assert message.index(command) < message.index("deployment")
    assert not cloud.dns_access
    assert not [call for call in cloud.calls if "--enable-dns-access" in call]


def test_a_new_cluster_receives_its_credentials_after_opentofu_created_it(
    tmp_path: Path,
) -> None:
    cloud = FakeCloud()
    assert _run(cloud, tmp_path, "deploy")[0] == 0
    credentials = [i for i, call in enumerate(cloud.calls) if "get-credentials" in call]
    assert min(credentials) > cloud.index("apply -input=false")


@pytest.mark.parametrize(
    "actions", [["create"], ["delete", "create"], ["create", "delete"]], ids=str
)
def test_a_plan_that_creates_or_replaces_the_cluster_holds_only_the_new_one(
    tmp_path: Path, actions: list[str]
) -> None:
    # The state names a cluster that is gone, which the plan creates, or one that the
    # plan replaces; neither is asked for credentials or held before the apply.
    cloud = _deployed(tmp_path)
    cloud.cluster_actions = actions
    if "delete" in actions:
        with pytest.raises(gke_project.SetupError, match="replace the cluster"):
            _run(cloud, tmp_path, "deploy", *_ALLOWLIST)
        assert not any("apply" in call for call in cloud.commands("tofu"))
        return
    status, lines, _ = _run(cloud, tmp_path, "deploy", *_ALLOWLIST)
    assert status == 0
    apply = cloud.index("apply -input=false")
    assert cloud.index("get-credentials") > apply
    assert cloud.index("create --filename") > apply
    assert not any("replace --filename" in call for call in cloud.commands("kubectl"))
    assert "Released the update hold heartwood-update-hold." in lines


def test_a_release_that_helm_cannot_read_stops_the_deployment_before_opentofu(
    tmp_path: Path,
) -> None:
    cloud = _deployed(tmp_path)
    cloud.failures["history heartwood-platform"] = _fail("the server is currently unavailable")
    with pytest.raises(gke_project.SetupError, match="helm history heartwood-platform failed"):
        _run(cloud, tmp_path, "deploy", *_ALLOWLIST)
    assert not any(" apply " in f" {call} " for call in cloud.commands("tofu"))
    assert cloud.commands("bash") == []


def test_a_failed_apply_releases_the_hold_taken_before_it(tmp_path: Path) -> None:
    cloud = _deployed(tmp_path)
    cloud.failures["apply -input=false"] = _fail("quota exceeded")
    with pytest.raises(gke_project.SetupError, match="tofu -chdir"):
        _run(cloud, tmp_path, "deploy", *_ALLOWLIST)
    assert cloud.index("create --filename") < cloud.index("apply -input=false")
    assert _HOLD not in cloud.config_maps
    assert cloud.commands("bash") == []


def test_a_changed_cluster_without_an_installed_release_is_only_checked_for_a_hold(
    tmp_path: Path,
) -> None:
    cloud = _deployed(tmp_path)
    cloud.release = []
    seen: list[bool] = []
    tofu = cloud._tofu

    def apply(arguments: list[str]) -> Any:  # noqa: ANN401
        if arguments[1] == "apply":
            seen.append(_HOLD in cloud.config_maps)
        return tofu(arguments)

    cloud._tofu = apply  # type: ignore[method-assign]
    assert _run(cloud, tmp_path, "deploy", *_ALLOWLIST)[0] == 0
    assert seen == [False]
    assert cloud.index("get configmap heartwood-update-hold") < cloud.index("apply -input=false")
    assert not any("create --filename" in call for call in cloud.commands("kubectl"))


def test_a_hold_that_changed_before_its_drain_stops_the_upgrade(tmp_path: Path) -> None:
    cloud = _deployed(tmp_path)
    cloud.failures["replace --filename"] = _fail("the object has been modified")
    revisions = len(cloud.release)
    with pytest.raises(gke_deployment.RolloutRefusedError, match="could not be switched on"):
        _upgrade(cloud, tmp_path)
    assert len(cloud.release) == revisions
    assert not any("get pods" in call for call in cloud.commands("kubectl"))
    assert _HOLD not in cloud.config_maps


def test_a_failed_prerequisite_releases_the_hold(tmp_path: Path) -> None:
    cloud = _deployed(tmp_path)
    cloud.failures["install-prerequisites.sh"] = _fail("timed out")
    with pytest.raises(gke_project.SetupError, match=r"install-prerequisites\.sh"):
        _upgrade(cloud, tmp_path)
    assert cloud.index("create --filename") < cloud.index("install-prerequisites.sh")
    assert _HOLD not in cloud.config_maps
    assert not any("get pods" in call for call in cloud.commands("kubectl"))


def test_a_deployment_removes_the_rollout_rights_under_the_hold(tmp_path: Path) -> None:
    cloud = FakeCloud()
    _run(cloud, tmp_path, "deploy", "--continuous-deployment")
    cloud.calls.clear()
    # The release stays as it is; only the rights of rollouts go.
    status, _, _ = _run(cloud, tmp_path, "deploy")
    assert status == 0
    assert cloud.deployment_objects == {}
    removal = cloud.index("delete-objects.json")
    assert cloud.index("create --filename") < removal
    assert removal < cloud.index(_RELEASE)


# The control plane allowlist and the credentials.


def test_the_allowlist_reaches_opentofu_and_the_commands_use_the_dns_endpoint(
    tmp_path: Path,
) -> None:
    cloud = FakeCloud()
    _run(
        cloud,
        tmp_path,
        "deploy",
        "--control-plane-allowlist",
        "203.0.113.0/24",
        "--control-plane-allowlist",
        "198.51.100.7/32",
    )
    assert json.loads(cloud.variables["control_plane_allowlist"]) == [
        "203.0.113.0/24",
        "198.51.100.7/32",
    ]
    credentials = cloud.calls[cloud.index("get-credentials")]
    assert credentials[-1] == "--dns-endpoint"
    # Without the option the address accepts no range.
    other = FakeCloud()
    _run(other, tmp_path, "deploy")
    assert json.loads(other.variables["control_plane_allowlist"]) == []


@pytest.mark.parametrize("value", ["203.0.113.7", "203.0.113.7/24", "2001:db8::/32", "office"])
def test_an_allowlist_entry_is_an_ipv4_range(value: str, tmp_path: Path) -> None:
    images = tmp_path / "images.yaml"
    images.write_text("images: {}\n")
    with pytest.raises(SystemExit):
        gke_deployment.parse(
            [
                "deploy",
                "--project",
                _PROJECT,
                "--images",
                str(images),
                "--control-plane-allowlist",
                value,
            ]
        )


# Continuous deployment.


def test_continuous_deployment_installs_the_rollout_rights_and_records_the_commit(
    tmp_path: Path,
) -> None:
    cloud = FakeCloud()
    status, lines, _ = _run(cloud, tmp_path, "deploy", "--continuous-deployment")
    assert status == 0
    objects = cloud.deployment_objects
    function = f"heartwood-deployment-function@{_PROJECT}.iam.gserviceaccount.com"
    assert (
        objects["Namespace", "heartwood-deployment"]["metadata"]["labels"][
            "pod-security.kubernetes.io/enforce"
        ]
        == "restricted"
    )
    binding = objects["RoleBinding", "heartwood-deployment-function"]
    assert binding["metadata"]["namespace"] == "heartwood-deployment"
    assert binding["subjects"] == [
        {"apiGroup": "rbac.authorization.k8s.io", "kind": "User", "name": function}
    ]
    rules = objects["Role", "heartwood-deployment-function"]["rules"]
    assert rules == [
        {"apiGroups": ["batch"], "resources": ["jobs"], "verbs": ["create"]},
        {
            "apiGroups": ["batch"],
            "resources": ["jobs"],
            "resourceNames": ["heartwood-rollout"],
            "verbs": ["get", "delete"],
        },
        {
            "apiGroups": [""],
            "resources": ["configmaps"],
            "resourceNames": ["heartwood-deployment"],
            "verbs": ["get"],
        },
    ]
    admin = objects["ClusterRoleBinding", "heartwood-deployer"]
    assert admin["roleRef"]["name"] == "cluster-admin"
    assert admin["subjects"] == [
        {
            "kind": "ServiceAccount",
            "name": "heartwood-deployer",
            "namespace": "heartwood-deployment",
        }
    ]
    # Both policies deny, apply to the namespace alone and name the published image.
    image = f"{_REGISTRY}/heartwood-deployment@sha256:"
    for name in ("heartwood-rollout-jobs", "heartwood-rollout-pods"):
        policy = objects["ValidatingAdmissionPolicy", name]["spec"]
        assert policy["failurePolicy"] == "Fail"
        assert any(f"startsWith('{image}')" in item["expression"] for item in policy["validations"])
        bound = objects["ValidatingAdmissionPolicyBinding", name]["spec"]
        assert bound["policyName"] == name
        assert bound["validationActions"] == ["Deny"]
        assert bound["matchResources"]["namespaceSelector"]["matchLabels"] == {
            "kubernetes.io/metadata.name": "heartwood-deployment"
        }
    assert cloud.config_maps[_MARKER]["data"] == {
        "commit": _COMMIT,
        "fingerprint": gke_deployment.cluster_fingerprint(),
        "rollout": "{}",
    }
    assert f"Deployed commit: {_COMMIT}" in lines
    # The record of the commit follows the release at once, before the health checks.
    assert (
        cloud.index("upgrade --install")
        < cloud.index("apply --filename")
        < cloud.index(f"tls {_ADDRESS}")
    )
    # A container of the Job or of a pod runs nothing but the image's own command.
    for name in ("heartwood-rollout-jobs", "heartwood-rollout-pods"):
        rules = " ".join(
            item["expression"]
            for item in objects["ValidatingAdmissionPolicy", name]["spec"]["validations"]
        )
        for field in ("command", "args", "lifecycle", "livenessProbe", "readinessProbe"):
            assert f"!has(c.{field})" in rules, (name, field)
        assert "!has(c.startupProbe)" in rules
    # Every pod in the namespace, also one that no Job created, is held to the rules of
    # the Job's pod template: its ServiceAccount, containers, variables and volumes.
    pods = objects["ValidatingAdmissionPolicy", "heartwood-rollout-pods"]["spec"]["validations"]
    jobs = objects["ValidatingAdmissionPolicy", "heartwood-rollout-jobs"]["spec"]["validations"]
    assert [rule["expression"] for rule in pods] == [
        rule["expression"].replace("object.spec.template.spec", "object.spec") for rule in jobs[1:]
    ]
    expressions = " ".join(rule["expression"] for rule in pods)
    for rule in ("serviceAccountName", "!has(c.envFrom)", "volumes", "ephemeralContainers"):
        assert rule in expressions, rule
    # No one runs a command in, attaches to, forwards a port of or proxies to a pod there.
    connections = objects["ValidatingAdmissionPolicy", "heartwood-rollout-connections"]["spec"]
    assert connections["failurePolicy"] == "Fail"
    assert connections["matchConstraints"]["resourceRules"] == [
        {
            "apiGroups": [""],
            "apiVersions": ["*"],
            "operations": ["CONNECT"],
            "resources": ["pods/exec", "pods/attach", "pods/portforward", "pods/proxy"],
        }
    ]
    assert [rule["expression"] for rule in connections["validations"]] == ["false"]
    bound = objects["ValidatingAdmissionPolicyBinding", "heartwood-rollout-connections"]["spec"]
    assert bound["validationActions"] == ["Deny"]
    assert bound["matchResources"]["namespaceSelector"]["matchLabels"] == {
        "kubernetes.io/metadata.name": "heartwood-deployment"
    }


def test_an_upgrade_records_its_commit_before_it_releases_the_hold(tmp_path: Path) -> None:
    cloud = FakeCloud()
    _run(cloud, tmp_path, "deploy", "--continuous-deployment")
    cloud.release_values["deployment"] = {"commit": "c" * 40}
    # The health check fails after the upgrade; the record still names the release's commit.
    cloud.failures["--for=condition=Available"] = _fail("timed out")
    with pytest.raises(gke_project.SetupError):
        _upgrade(cloud, tmp_path, "--continuous-deployment")
    assert cloud.config_maps[_MARKER]["data"]["commit"] == "c" * 40
    marker = max(
        i
        for i, call in enumerate(cloud.calls)
        if "apply-heartwood-deployment.json" in " ".join(call)
    )
    assert cloud.index("upgrade --install") < marker
    assert marker < cloud.index(_RELEASE)


def test_the_recorded_commit_is_the_one_of_the_last_deployed_revision(tmp_path: Path) -> None:
    cloud = FakeCloud()
    upgrade = cloud._helm

    def failed_after(arguments: list[str]) -> Any:  # noqa: ANN401
        result = upgrade(arguments)
        if "upgrade" in arguments:
            # A later revision that Helm did not deploy names another commit.
            failed = cloud.release_values | {"deployment": {"commit": "e" * 40}}
            cloud.release.append({"description": "failed", "status": "failed", "values": failed})
        return result

    cloud._helm = failed_after  # type: ignore[method-assign]
    status, lines, _ = _run(cloud, tmp_path, "deploy", "--continuous-deployment")
    assert status == 0
    assert cloud.config_maps[_MARKER]["data"]["commit"] == _COMMIT
    assert f"Deployed commit: {_COMMIT}" in lines


def test_the_function_receives_its_rights_only_once_admission_refuses_other_jobs(
    tmp_path: Path,
) -> None:
    cloud = FakeCloud()
    cloud.unenforced_requests = 3
    status, _, _ = _run(cloud, tmp_path, "deploy", "--continuous-deployment")
    assert status == 0
    probes = [i for i, call in enumerate(cloud.calls) if "--dry-run=server" in call]
    assert len(probes) == 4
    # The policies precede the probes, and the rights follow the refusal.
    assert ("RoleBinding", "heartwood-deployment-function") in cloud.deployment_objects
    lists = [i for i, call in enumerate(cloud.calls) if any("apply-objects" in a for a in call)]
    assert len(lists) == 2
    assert lists[0] < probes[0] < probes[-1] < lists[1]


def test_policies_that_do_not_take_effect_leave_the_function_without_rights(
    tmp_path: Path,
) -> None:
    cloud = FakeCloud()
    cloud.unenforced_requests = 1000
    with pytest.raises(gke_project.SetupError, match="received no rights"):
        _run(cloud, tmp_path, "deploy", "--continuous-deployment")
    kinds = {kind for kind, _ in cloud.deployment_objects}
    assert kinds == {"Namespace", "ValidatingAdmissionPolicy", "ValidatingAdmissionPolicyBinding"}
    assert _MARKER not in cloud.config_maps


def test_a_deployment_without_the_option_removes_the_rollout_rights(tmp_path: Path) -> None:
    cloud = FakeCloud()
    _run(cloud, tmp_path, "deploy", "--continuous-deployment")
    assert cloud.deployment_objects
    status, lines = _upgrade(cloud, tmp_path)
    assert status == 0
    assert cloud.deployment_objects == {}
    assert _MARKER not in cloud.config_maps
    assert any(line.startswith("Removed the namespace heartwood-deployment") for line in lines)
    # A run that finds nothing to remove says nothing about it.
    status, lines = _upgrade(cloud, tmp_path)
    assert not any(line.startswith("Removed the namespace") for line in lines)


def test_qualification_alone_requires_confirmation(tmp_path: Path) -> None:
    cloud = FakeCloud()
    _run(cloud, tmp_path, "deploy")
    _, lines, prompt = _run(cloud, tmp_path, "deploy", "--qualification", answer="n")
    assert prompt.questions
    assert any("cluster-admin access" in line for line in lines)
    assert cloud.qualification_binding is None


def test_the_qualification_identity_administers_the_cluster_while_the_option_is_given(
    tmp_path: Path,
) -> None:
    cloud = FakeCloud()
    identity = f"heartwood-qualification@{_PROJECT}.iam.gserviceaccount.com"
    status, lines, _ = _run(cloud, tmp_path, "deploy", "--qualification")
    assert status == 0
    binding = cloud.qualification_binding
    assert binding is not None
    assert binding["roleRef"] == {
        "apiGroup": "rbac.authorization.k8s.io",
        "kind": "ClusterRole",
        "name": "cluster-admin",
    }
    assert binding["subjects"] == [
        {"apiGroup": "rbac.authorization.k8s.io", "kind": "User", "name": identity}
    ]
    assert f"GKE qualification: {identity} administers the cluster." in lines
    # The binding stays across deployments with the option.
    status, lines = _upgrade(cloud, tmp_path, "--qualification")
    assert status == 0
    kept = cloud.qualification_binding
    assert kept == binding
    # A deployment without the option removes it and says so once.
    status, lines = _upgrade(cloud, tmp_path)
    assert status == 0
    assert cloud.qualification_binding is None
    assert any(
        line.startswith("Removed the ClusterRoleBinding heartwood-qualification") for line in lines
    )
    status, lines = _upgrade(cloud, tmp_path)
    assert status == 0
    assert not any(line.startswith("Removed the ClusterRoleBinding") for line in lines)


@pytest.mark.parametrize("option", [True, False])
def test_a_refused_qualification_binding_stops_the_deployment_under_the_hold(
    tmp_path: Path, option: bool
) -> None:
    cloud = FakeCloud()
    _run(cloud, tmp_path, "deploy")
    cloud.qualification_binding_refused = True
    verb = "apply" if option else "delete"
    with pytest.raises(
        gke_project.SetupError,
        match=f"kubectl {verb} of the ClusterRoleBinding heartwood-qualification failed: .*Forbid",
    ):
        _upgrade(cloud, tmp_path, *(["--qualification"] if option else []))
    # The hold of the deployment is released also after the failure.
    assert _HOLD not in cloud.config_maps


def test_a_release_without_a_commit_records_none_and_says_so(tmp_path: Path) -> None:
    cloud = FakeCloud()
    cloud.release_values["deployment"] = {"commit": ""}
    status, lines, _ = _run(cloud, tmp_path, "deploy", "--continuous-deployment")
    assert status == 0
    assert cloud.config_maps[_MARKER]["data"]["commit"] == ""
    assert any("names no commit in deployment.commit" in line for line in lines)


def test_continuous_deployment_needs_the_published_services_image(tmp_path: Path) -> None:
    cloud = FakeCloud()
    cloud.release_values["images"] = {
        "platformServices": f"registry.example.test/services@{_DIGEST}"
    }
    with pytest.raises(gke_project.SetupError, match="needs the published images"):
        _run(cloud, tmp_path, "deploy", "--continuous-deployment")
    assert cloud.deployment_objects == {}


def test_the_deployment_image_holds_everything_the_fingerprint_and_the_rollout_read() -> None:
    root = _TOOLS.parents[1]
    dockerfile = (_TOOLS.parent / "images/deployment/Dockerfile").read_text(encoding="utf-8")
    copied = [
        word
        for line in dockerfile.replace("\\\n", " ").splitlines()
        if line.startswith("COPY reference-platform")
        for word in line.split()[1:-1]
    ]

    def in_image(path: Path) -> bool:
        relative = path.relative_to(root)
        return any(
            relative.match(source) or source in map(str, relative.parents) for source in copied
        )

    sources = [
        gke_deployment.CLUSTER_SCRIPTS / "prerequisites.sh",
        gke_deployment.CLUSTER_SCRIPTS / "install-prerequisites.sh",
        gke_deployment.CHART / "values-gke.yaml",
        gke_deployment.CHART / "Chart.yaml",
        *sorted(gke_deployment.INFRASTRUCTURE.glob("*.tf")),
        *(
            _TOOLS / name
            for name in (
                "gke_deployment.py",
                "gke_project.py",
                "gke_backup.py",
                "gke_tls_store.py",
                "gke_tls_access.py",
                "gke_tls_material.py",
                "platform_backup.py",
                "publish_images.py",
            )
        ),
    ]
    assert len(sources) >= 13
    for path in sources:
        assert in_image(path), path
    assert 'CMD ["rollout"]' in dockerfile


def test_the_fingerprint_follows_the_files_a_rollout_leaves_as_they_are(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = gke_deployment.cluster_fingerprint()
    assert before == gke_deployment.cluster_fingerprint()
    for name in ("CLUSTER_SCRIPTS", "INFRASTRUCTURE", "CHART"):
        source = getattr(gke_deployment, name)
        copy = tmp_path / source.relative_to(gke_deployment.ROOT)
        copy.mkdir(parents=True)
        for path in source.iterdir():
            if path.is_file():
                (copy / path.name).write_bytes(path.read_bytes())
        monkeypatch.setattr(gke_deployment, name, copy)
    monkeypatch.setattr(gke_deployment, "ROOT", tmp_path)
    assert gke_deployment.cluster_fingerprint() == before
    for path in ("cluster/install-prerequisites.sh", "infrastructure/gke/main.tf"):
        changed = tmp_path / "reference-platform" / path
        changed.write_bytes(changed.read_bytes() + b"\n")
        after = gke_deployment.cluster_fingerprint()
        assert after != before
        before = after
    values = tmp_path / "reference-platform/chart/heartwood-platform/values-gke.yaml"
    values.write_bytes(values.read_bytes() + b"\n")
    assert gke_deployment.cluster_fingerprint() != before
    # A file of the chart that every rollout installs is not part of it.
    before = gke_deployment.cluster_fingerprint()
    chart = tmp_path / "reference-platform/chart/heartwood-platform/values.yaml"
    chart.write_bytes(chart.read_bytes() + b"\n")
    assert gke_deployment.cluster_fingerprint() == before


# The rollout in the cluster.


def _record() -> dict[str, Any]:
    return {
        "commit": "f" * 40,
        "images": {
            name: {
                "repository": f"{_REGISTRY}/heartwood-{name}",
                "tag": "sha-" + "f" * 40,
                "digest": "sha256:" + f"{index + 1:x}" * 64,
            }
            for index, name in enumerate(publish_images.IMAGES)
        },
        "worker_interpreter": "/opt/heartwood/python/bin/python3.12",
    }


def _installed(tmp_path: Path) -> FakeCloud:
    """A cluster that deploy installed with continuous deployment, seen from inside."""
    cloud = FakeCloud()
    status, _, _ = _run(cloud, tmp_path, "deploy", "--continuous-deployment")
    assert status == 0
    cloud.calls.clear()
    cloud.in_cluster = True
    return cloud


def _roll_out(
    cloud: FakeCloud, record: dict[str, Any] | str | None = None, over: str = _COMMIT
) -> tuple[Any, list[str]]:
    text = record if isinstance(record, str) else json.dumps(record or _record())
    lines: list[str] = []
    deployment = gke_deployment.Deployment(
        gke_deployment.Options(project="", record=text, over=over),
        cloud,
        cloud,
        out=lines.append,
        sleep=lambda seconds: cloud.calls.append(["sleep", str(seconds)]),
        now=lambda: _NOW,
    )
    return deployment, lines


def _rollout_outcome(cloud: FakeCloud) -> dict[str, str]:
    outcome: dict[str, str] = json.loads(cloud.config_maps[_MARKER]["data"]["rollout"])
    return outcome


def test_a_rollout_upgrades_the_release_with_the_last_values_and_the_records_pins(
    tmp_path: Path,
) -> None:
    cloud = _installed(tmp_path)
    cloud.gateways = {"hw-gw-a": 2}
    deployment, lines = _roll_out(cloud)
    assert deployment.rollout() == 0
    upgrade = cloud.calls[cloud.index("upgrade heartwood-platform")]
    assert upgrade[:4] == ["helm", "upgrade", "heartwood-platform", str(gke_deployment.CHART)]
    assert upgrade[4:6] == ["--reset-then-reuse-values", "--values"]
    assert upgrade[7:] == [
        "--wait",
        "--timeout=20m",
        "--rollback-on-failure",
        "--description=gke-rollout " + "f" * 40,
        "--namespace",
        "heartwood-platform",
    ]
    # One values file: the pins and the commit of the record.
    (pinned,) = cloud.values
    values = yaml.safe_load(pinned)
    services = _record()["images"]["platform-services"]
    assert values["images"]["platformServices"] == (
        f"{services['repository']}@{services['digest']}"
    )
    assert values["deployment"] == {"commit": "f" * 40}
    order = [
        "create --filename",
        "get pods",
        "upgrade heartwood-platform",
        "--for=condition=Available",
        "gateway/heartwood-sessions",
        _RELEASE,
    ]
    positions = [cloud.index(step) for step in order]
    assert positions == sorted(positions)
    assert _HOLD not in cloud.config_maps
    assert cloud.config_maps[_MARKER]["data"] == {
        "commit": "f" * 40,
        "fingerprint": gke_deployment.cluster_fingerprint(),
        "rollout": json.dumps({"commit": "f" * 40, "outcome": "succeeded", "reason": ""}),
    }
    assert lines[-1] == "The platform runs commit " + "f" * 40 + "."
    # The rollout runs no tool of the operator's machine.
    assert {call[0] for call in cloud.calls} == {"kubectl", "helm", "sleep"}


def test_a_trusted_rollout_checks_the_new_renewal_writer(tmp_path: Path) -> None:
    cloud = _installed(tmp_path)
    cloud.release_values["deployment"]["certificateProject"] = _PROJECT
    cloud.failures["--for=condition=Complete job/heartwood-tls-check-"] = _fail("writer failed")
    deployment, _ = _roll_out(cloud)
    with pytest.raises(gke_project.SetupError, match="writer failed"):
        deployment.rollout()
    assert _rollout_outcome(cloud)["outcome"] == "failed"


@pytest.mark.parametrize("interrupted", [True, False])
def test_an_operator_install_invalidates_previous_rollout_confirmation(
    tmp_path: Path, *, interrupted: bool
) -> None:
    cloud = _installed(tmp_path)
    cloud.in_cluster = False
    data = cloud.config_maps[_MARKER]["data"]
    data["rollout"] = json.dumps({"commit": _COMMIT, "outcome": "succeeded"})
    if interrupted:
        cloud.interrupt_helm = True
        with pytest.raises(KeyboardInterrupt):
            _upgrade(cloud, tmp_path, "--continuous-deployment")
    else:
        _upgrade(cloud, tmp_path, "--continuous-deployment")
    assert cloud.config_maps[_MARKER]["data"]["commit"] == _COMMIT
    assert _rollout_outcome(cloud) == {}


def test_a_rollout_refuses_a_cluster_without_an_installed_release(tmp_path: Path) -> None:
    cloud = _installed(tmp_path)
    cloud.release = []
    deployment, _ = _roll_out(cloud)
    with pytest.raises(gke_deployment.RolloutRefusedError, match="no installed release"):
        deployment.rollout()
    assert not any("upgrade" in call for call in cloud.commands("helm"))
    # Without a release there is nothing to hold.
    assert not any("create --filename" in call for call in cloud.commands("kubectl"))
    assert _rollout_outcome(cloud)["outcome"] == "failed"
    assert cloud.config_maps[_MARKER]["data"]["commit"] == _COMMIT


@pytest.mark.parametrize("status", ["pending-install", "uninstalling"])
def test_a_rollout_leaves_an_unfinished_first_installation_to_the_operator(
    tmp_path: Path, status: str
) -> None:
    cloud = _installed(tmp_path)
    cloud.release[-1]["status"] = status
    deployment, _ = _roll_out(cloud)
    with pytest.raises(gke_deployment.RolloutRefusedError, match="no installed release"):
        deployment.rollout()
    assert _helm_steps_in_cluster(cloud) == []


def _helm_steps_in_cluster(cloud: FakeCloud) -> list[str]:
    steps = [call.split()[0] for call in cloud.commands("helm")]
    return [step for step in steps if step not in ("history", "get")]


def test_a_rollout_refuses_a_cluster_whose_prerequisites_differ(tmp_path: Path) -> None:
    cloud = _installed(tmp_path)
    cloud.config_maps[_MARKER]["data"]["fingerprint"] = "sha256:" + "0" * 64
    deployment, _ = _roll_out(cloud)
    with pytest.raises(gke_deployment.RolloutRefusedError, match="run deploy with this commit"):
        deployment.rollout()
    assert _helm_steps_in_cluster(cloud) == []
    assert _HOLD not in cloud.config_maps
    outcome = _rollout_outcome(cloud)
    assert outcome["commit"] == "f" * 40
    assert "differ from the ones that gke_deployment.py deploy installed" in outcome["reason"]
    # The installed record stays as deploy wrote it.
    assert cloud.config_maps[_MARKER]["data"]["fingerprint"] == "sha256:" + "0" * 64


def test_a_rollout_requires_an_operator_install_to_enable_the_console_policy(
    tmp_path: Path,
) -> None:
    cloud = _installed(tmp_path)
    cloud.release_values["console"].pop("envoyBackendTrafficPolicy", None)
    # Recreate the fingerprint of an installation before the console's policy.
    previous = hashlib.sha256(b"public-tls-store-v1\0")
    for path in [
        gke_deployment.CLUSTER_SCRIPTS / "prerequisites.sh",
        gke_deployment.CLUSTER_SCRIPTS / "install-prerequisites.sh",
        gke_deployment.CHART / "values-gke.yaml",
        *sorted(gke_deployment.INFRASTRUCTURE.glob("*.tf")),
    ]:
        previous.update(str(path.relative_to(gke_deployment.ROOT)).encode() + b"\0")
        previous.update(path.read_bytes() + b"\0")
    fingerprint = f"sha256:{previous.hexdigest()}"
    assert fingerprint != gke_deployment.cluster_fingerprint()
    cloud.config_maps[_MARKER]["data"]["fingerprint"] = fingerprint
    deployment, _ = _roll_out(cloud)
    with pytest.raises(gke_deployment.RolloutRefusedError, match="run deploy with this commit"):
        deployment.rollout()
    assert _helm_steps_in_cluster(cloud) == []
    assert cloud.config_maps[_MARKER]["data"]["fingerprint"] == fingerprint


def test_a_rollout_refuses_a_cluster_without_the_record_of_a_deployment(tmp_path: Path) -> None:
    cloud = _installed(tmp_path)
    del cloud.config_maps[_MARKER]
    deployment, _ = _roll_out(cloud)
    with pytest.raises(gke_deployment.RolloutRefusedError, match="with a record of its deployment"):
        deployment.rollout()
    assert _MARKER not in cloud.config_maps
    assert _HOLD not in cloud.config_maps


def test_a_rollout_refuses_when_the_deployed_commit_changed_since_the_comparison(
    tmp_path: Path,
) -> None:
    cloud = _installed(tmp_path)
    # A deployment of a newer commit ended after the function compared the commits.
    cloud.config_maps[_MARKER]["data"]["commit"] = "e" * 40
    cloud.release_values["deployment"] = {"commit": "e" * 40}
    deployment, _ = _roll_out(cloud)
    with pytest.raises(gke_deployment.RolloutRefusedError, match="request the rollout again"):
        deployment.rollout()
    assert _helm_steps_in_cluster(cloud) == []
    assert _HOLD not in cloud.config_maps
    # The record keeps the commit that is deployed.
    assert cloud.config_maps[_MARKER]["data"]["commit"] == "e" * 40
    assert "is " + "e" * 40 + " and no longer " + _COMMIT in _rollout_outcome(cloud)["reason"]
    # The comparison is read under the hold, after a deployment that held before ended.
    order = [
        cloud.index("create --filename"),
        cloud.index(_RELEASE),
    ]
    reads = [
        i
        for i, call in enumerate(cloud.calls)
        if "get configmap heartwood-deployment" in " ".join(call)
    ]
    assert any(order[0] < read < order[1] for read in reads)


def test_a_refused_rollout_starts_the_writers_that_a_backup_left_stopped_under_its_hold(
    tmp_path: Path,
) -> None:
    cloud = _installed(tmp_path)
    cloud.stopped_writers = {"heartwood-control": 1, "postgresql": 1}
    cloud.config_maps[_MARKER]["data"]["commit"] = "e" * 40
    cloud.release_values["deployment"] = {"commit": "e" * 40}
    deployment, _ = _roll_out(cloud)
    with pytest.raises(gke_deployment.RolloutRefusedError, match="request the rollout again"):
        deployment.rollout()
    assert cloud.stopped_writers == {}
    scales = [i for i, call in enumerate(cloud.calls) if "scale" in call]
    assert len(scales) == 2
    taken = cloud.index("create --filename")
    released = cloud.index("--raw=/api/v1/namespaces/heartwood-platform/configmaps/")
    assert all(taken < i < released for i in scales)


def test_a_rollout_waits_for_a_started_control_service_before_it_counts_the_gateways(
    tmp_path: Path,
) -> None:
    cloud = _installed(tmp_path)
    cloud.gateways = {"hw-gw-a": 2}
    cloud.stopped_writers = {"heartwood-control": 1}
    deployment, _ = _roll_out(cloud)
    assert deployment.rollout() == 0
    assert cloud.index("rollout status statefulset/heartwood-control") < cloud.index("get pods")


def test_a_rollout_corrects_a_record_that_names_another_commit_than_the_release_runs(
    tmp_path: Path,
) -> None:
    cloud = _installed(tmp_path)
    # A deployment wrote the record without the hold, after a rollout had installed a
    # newer commit: the record is behind the release.
    cloud.release_values["deployment"] = {"commit": "e" * 40}
    deployment, _ = _roll_out(cloud)
    with pytest.raises(gke_deployment.RolloutRefusedError, match="request the rollout again"):
        deployment.rollout()
    assert _helm_steps_in_cluster(cloud) == []
    # The next request is compared with the commit that runs.
    assert cloud.config_maps[_MARKER]["data"]["commit"] == "e" * 40
    deployment, _ = _roll_out(cloud, over="e" * 40)
    assert deployment.rollout() == 0
    assert cloud.config_maps[_MARKER]["data"]["commit"] == "f" * 40


def test_the_outcome_of_a_rollout_leaves_the_recorded_commit_as_it_is(tmp_path: Path) -> None:
    cloud = _installed(tmp_path)
    hold = {
        "metadata": {"namespace": _HOLD[0], "name": _HOLD[1], "resourceVersion": "7"},
        "data": {"holder": "deploy", "expires_at": (_NOW + timedelta(minutes=80)).isoformat()},
    }
    cloud.config_maps[_HOLD] = hold
    read = cloud._kubectl

    def deployed_meanwhile(arguments: list[str]) -> Any:  # noqa: ANN401
        result = read(arguments)
        if "get configmap heartwood-update-hold" in " ".join(arguments):
            # The deployment that holds the platform records its commit now.
            cloud.config_maps[_MARKER]["data"]["commit"] = "e" * 40
        return result

    cloud._kubectl = deployed_meanwhile  # type: ignore[method-assign]
    deployment, _ = _roll_out(cloud)
    with pytest.raises(gke_deployment.RolloutRefusedError, match="holds the platform"):
        deployment.rollout()
    # The refused rollout recorded its outcome and did not write the commit it read before.
    assert cloud.config_maps[_MARKER]["data"]["commit"] == "e" * 40
    assert _rollout_outcome(cloud)["outcome"] == "failed"


def test_a_rollout_needs_the_commit_that_the_function_compared(tmp_path: Path) -> None:
    cloud = _installed(tmp_path)
    deployment, _ = _roll_out(cloud, over="")
    with pytest.raises(gke_project.SetupError, match="HEARTWOOD_ROLLOUT_OVER holds no commit"):
        deployment.rollout()
    assert cloud.calls == []


def test_a_rollout_refuses_images_of_another_registry_than_the_installed_release(
    tmp_path: Path,
) -> None:
    cloud = _installed(tmp_path)
    record = _record()
    record["images"]["platform-services"]["repository"] = (
        "registry.example.test/other/heartwood-platform-services"
    )
    deployment, _ = _roll_out(cloud, record)
    with pytest.raises(gke_deployment.RolloutRefusedError, match="platform-services are not from"):
        deployment.rollout()
    assert _helm_steps_in_cluster(cloud) == []
    assert _HOLD not in cloud.config_maps
    assert f"not from {_REGISTRY}" in _rollout_outcome(cloud)["reason"]
    # A release that runs other images than published ones names no registry to compare.
    cloud.release_values["images"] = {
        "platformServices": f"registry.example.test/services@{_DIGEST}"
    }
    deployment, _ = _roll_out(cloud)
    with pytest.raises(gke_deployment.RolloutRefusedError, match="are not from"):
        deployment.rollout()


def test_a_rollout_fails_at_once_when_gateways_run_and_the_control_service_is_not_ready(
    tmp_path: Path,
) -> None:
    cloud = _installed(tmp_path)
    cloud.gateways = {"hw-gw-a": None, "hw-gw-b": None}
    cloud.control_ready = False
    deployment, _ = _roll_out(cloud)
    with pytest.raises(gke_deployment.RolloutRefusedError, match="no ready replica"):
        deployment.rollout()
    assert cloud.calls.count(["sleep", "10"]) == 1
    assert _helm_steps_in_cluster(cloud) == []
    assert _HOLD not in cloud.config_maps
    reason = _rollout_outcome(cloud)["reason"]
    assert "nothing stops the 2 session gateway(s)" in reason
    assert "hw-gw" not in reason
    # Without a gateway the rollout repairs a platform whose control service is down.
    cloud.gateways = {}
    deployment, _ = _roll_out(cloud)
    assert deployment.rollout() == 0


def test_a_rollout_stops_before_helm_when_a_gateway_still_runs_work(tmp_path: Path) -> None:
    cloud = _installed(tmp_path)
    cloud.gateways = {"hw-gw-busy": None, "hw-gw-silent": None, "hw-gw-idle": 2}
    deployment, lines = _roll_out(cloud)
    with pytest.raises(gke_deployment.RolloutRefusedError, match="still ran work after 30 minutes"):
        deployment.rollout()
    assert _helm_steps_in_cluster(cloud) == []
    assert cloud.calls.count(["sleep", "10"]) == 180
    assert _HOLD not in cloud.config_maps
    reason = _rollout_outcome(cloud)["reason"]
    assert "2 session gateway(s) still ran work" in reason
    assert "the release was not changed" in reason
    # The log of the Job names the gateways that were left; the recorded reason does not.
    assert (
        "Session gateway pods that kept the release from changing: hw-gw-busy, hw-gw-silent"
        in lines
    )
    assert "hw-gw" not in reason


def test_a_rollout_refuses_while_another_deployment_holds_the_platform(tmp_path: Path) -> None:
    cloud = _installed(tmp_path)
    hold = {
        "metadata": {"namespace": _HOLD[0], "name": _HOLD[1], "resourceVersion": "7"},
        "data": {
            "holder": "deploy, started 2026-12-16T11:50:00+00:00",
            "expires_at": (_NOW + timedelta(minutes=80)).isoformat(),
        },
    }
    cloud.config_maps[_HOLD] = hold
    deployment, _ = _roll_out(cloud)
    with pytest.raises(gke_deployment.RolloutRefusedError, match="holds the platform"):
        deployment.rollout()
    assert _helm_steps_in_cluster(cloud) == []
    assert cloud.config_maps[_HOLD] is hold


def _unfinished(cloud: FakeCloud, status: str) -> None:
    """Leave the revision of an upgrade to another commit that did not finish."""
    values = cloud.release_values | {"deployment": {"commit": "c" * 40}}
    cloud.release.append({"status": status, "description": "gke-rollout", "values": values})


@pytest.mark.parametrize(
    "unfinished",
    [
        # An interrupted upgrade.
        ("pending-upgrade",),
        # A terminated rollout: its failed upgrade and the rollback that Helm started. The
        # revision before the last one, Helm's default, is the failed upgrade.
        ("failed", "pending-rollback"),
    ],
)
def test_a_rollout_rolls_a_pending_release_back_after_the_gateways_stopped(
    tmp_path: Path, unfinished: tuple[str, ...]
) -> None:
    cloud = _installed(tmp_path)
    deployed = len(cloud.release)
    for status in unfinished:
        _unfinished(cloud, status)
    cloud.gateways = {"hw-gw-a": 1}
    recorded: list[str] = []
    upgrade = cloud._helm

    def observed(arguments: list[str]) -> Any:  # noqa: ANN401
        if arguments[0] in ("rollback", "upgrade"):
            recorded.append(cloud.config_maps[_MARKER]["data"]["commit"])
        return upgrade(arguments)

    cloud._helm = observed  # type: ignore[method-assign]
    # The function compared the request with the commit that the last deployed revision
    # runs; Helm did not deploy the commit of the unfinished upgrade.
    deployment, _ = _roll_out(cloud)
    assert deployment.rollout() == 0
    assert _helm_steps_in_cluster(cloud) == ["rollback", "upgrade"]
    assert cloud.rollbacks == [deployed]
    assert cloud.index("get pods") < cloud.index("rollback heartwood-platform")
    # The record names the new commit only once Helm upgraded the release, whose values
    # are the deployed revision's.
    assert recorded == [_COMMIT, _COMMIT]
    assert cloud.release[-1]["values"] == cloud.release_values | {
        "deployment": {"commit": "f" * 40}
    }
    assert cloud.config_maps[_MARKER]["data"]["commit"] == "f" * 40


def test_a_rollout_leaves_a_release_whose_removal_started_meanwhile(tmp_path: Path) -> None:
    cloud = _installed(tmp_path)
    upgrade = cloud._helm

    def removed(arguments: list[str]) -> Any:  # noqa: ANN401
        answer = upgrade(arguments)
        if arguments[0] == "get":
            # A removal starts after the rollout read the release under the hold.
            cloud.release[-1]["status"] = "uninstalling"
        return answer

    cloud._helm = removed  # type: ignore[method-assign]
    deployment, _ = _roll_out(cloud)
    with pytest.raises(gke_deployment.RolloutRefusedError, match="release is uninstalling"):
        deployment.rollout()
    assert _helm_steps_in_cluster(cloud) == []
    assert _HOLD not in cloud.config_maps
    assert cloud.config_maps[_MARKER]["data"]["commit"] == _COMMIT
    assert "uninstalling" in _rollout_outcome(cloud)["reason"]


def test_a_rollout_fails_when_the_history_of_the_release_cannot_be_read(tmp_path: Path) -> None:
    cloud = _installed(tmp_path)
    cloud.failures["history heartwood-platform --output=json"] = _fail("connection refused")
    deployment, _ = _roll_out(cloud)
    with pytest.raises(gke_deployment.SetupError, match="connection refused") as raised:
        deployment.rollout()
    # An unreadable history is no refusal of the release, so no reason is recorded.
    assert not isinstance(raised.value, gke_deployment.RolloutRefusedError)
    assert _rollout_outcome(cloud)["reason"].startswith("The rollout failed")
    assert _helm_steps_in_cluster(cloud) == []
    assert _HOLD not in cloud.config_maps


def test_a_rollout_upgrades_over_a_failed_upgrade_without_recording_its_commit(
    tmp_path: Path,
) -> None:
    cloud = _installed(tmp_path)
    _unfinished(cloud, "failed")
    deployment, _ = _roll_out(cloud)
    assert deployment.rollout() == 0
    assert _helm_steps_in_cluster(cloud) == ["upgrade"]
    assert cloud.config_maps[_MARKER]["data"]["commit"] == "f" * 40
    # The request for the commit whose upgrade failed is carried out as well.
    again = _installed(tmp_path)
    _unfinished(again, "failed")
    record = _record()
    record["commit"] = "c" * 40
    for image in record["images"].values():
        image["tag"] = "sha-" + "c" * 40
    deployment, _ = _roll_out(again, record)
    assert deployment.rollout() == 0
    assert again.config_maps[_MARKER]["data"]["commit"] == "c" * 40


def test_a_rollout_refuses_a_release_without_a_deployed_revision(tmp_path: Path) -> None:
    cloud = _installed(tmp_path)
    for entry in cloud.release:
        entry["status"] = "failed"
    deployment, _ = _roll_out(cloud)
    with pytest.raises(gke_deployment.RolloutRefusedError, match="no deployed revision"):
        deployment.rollout()
    assert _helm_steps_in_cluster(cloud) == []
    assert _HOLD not in cloud.config_maps


def test_a_rollout_whose_checks_fail_after_the_upgrade_records_the_commit_the_release_runs(
    tmp_path: Path,
) -> None:
    cloud = _installed(tmp_path)
    cloud.failures["--for=condition=Available"] = _fail("timed out")
    deployment, _ = _roll_out(cloud)
    with pytest.raises(gke_project.SetupError):
        deployment.rollout()
    # Helm upgraded the release, so a commit between the two is older than what runs.
    data = cloud.config_maps[_MARKER]["data"]
    assert data["commit"] == "f" * 40
    assert _rollout_outcome(cloud)["outcome"] == "failed"
    assert _HOLD not in cloud.config_maps


def test_a_terminated_rollout_releases_the_hold(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cloud = _installed(tmp_path)
    handlers: list[Any] = []
    upgrade = cloud._helm

    def terminated(arguments: list[str]) -> Any:  # noqa: ANN401
        if arguments[0] == "upgrade":
            # Kubernetes sends SIGTERM while Helm runs; the handler ends the rollout.
            handlers.append(signal.getsignal(signal.SIGTERM))
            handlers[0](signal.SIGTERM, None)
        return upgrade(arguments)

    cloud._helm = terminated  # type: ignore[method-assign]
    monkeypatch.setenv("HEARTWOOD_ROLLOUT_RECORD", json.dumps(_record()))
    monkeypatch.setenv("HEARTWOOD_ROLLOUT_OVER", _COMMIT)
    before = signal.getsignal(signal.SIGTERM)
    with pytest.raises(SystemExit) as ended:
        gke_deployment.main(["rollout"], run=cloud, stream=cloud, sleep=lambda _: None)
    assert ended.value.code == 143
    assert _HOLD not in cloud.config_maps
    assert cloud.config_maps[_MARKER]["data"]["commit"] == _COMMIT
    assert _rollout_outcome(cloud)["outcome"] == "failed"
    assert signal.getsignal(signal.SIGTERM) is before


def test_a_terminated_command_is_stopped(monkeypatch: pytest.MonkeyPatch) -> None:
    stopped: list[str] = []

    class Process:
        def wait(self) -> int:
            raise SystemExit(143)

        def terminate(self) -> None:
            stopped.append("terminated")

    monkeypatch.setattr(gke_deployment.subprocess, "Popen", lambda *_, **__: Process())
    with pytest.raises(SystemExit):
        gke_deployment.stream_command(["helm", "upgrade"])
    assert stopped == ["terminated"]


def test_a_failed_upgrade_releases_the_hold_and_records_no_detail_of_the_command(
    tmp_path: Path,
) -> None:
    cloud = _installed(tmp_path)
    cloud.failures["upgrade heartwood-platform"] = _fail("secret-looking output of helm")
    deployment, _ = _roll_out(cloud)
    with pytest.raises(gke_project.SetupError):
        deployment.rollout()
    assert _HOLD not in cloud.config_maps
    data = cloud.config_maps[_MARKER]["data"]
    assert data["commit"] == _COMMIT
    assert _rollout_outcome(cloud) == {
        "commit": "f" * 40,
        "outcome": "failed",
        "reason": "The rollout failed; the log of the Job has the detail.",
    }


@pytest.mark.parametrize(
    "record",
    [
        "",
        "{",
        json.dumps({"commit": "f" * 40}),
        json.dumps({**_record(), "source_ref": "refs/heads/x"}),
    ],
)
def test_a_rollout_needs_a_record_of_images_published_from_main(
    tmp_path: Path, record: str
) -> None:
    cloud = _installed(tmp_path)
    deployment, _ = _roll_out(cloud, record)
    with pytest.raises(gke_project.SetupError, match="holds no record of published images"):
        deployment.rollout()
    assert cloud.calls == []


def test_main_runs_a_rollout_with_the_record_of_the_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cloud = _installed(tmp_path)
    monkeypatch.setenv("HEARTWOOD_ROLLOUT_RECORD", json.dumps(_record()))
    monkeypatch.setenv("HEARTWOOD_ROLLOUT_OVER", _COMMIT)
    assert gke_deployment.main(["rollout"], run=cloud, stream=cloud, sleep=lambda _: None) == 0
    assert cloud.config_maps[_MARKER]["data"]["commit"] == "f" * 40
    monkeypatch.delenv("HEARTWOOD_ROLLOUT_RECORD")
    assert gke_deployment.main(["rollout"], run=cloud, stream=cloud, sleep=lambda _: None) == 1
    assert "holds no record of published images" in capsys.readouterr().err


def test_a_failed_restore_of_the_cluster_endpoint_stops_with_its_error(
    tmp_path: Path,
) -> None:
    cloud = _deployed(tmp_path)
    cloud.dns_access = False
    cloud.failures["container clusters update"] = _fail("PERMISSION_DENIED: update refused")
    with pytest.raises(gke_project.SetupError, match="update refused"):
        _run(cloud, tmp_path, "deploy")
    assert not cloud.dns_access


def test_another_credentials_error_leaves_the_cluster_unchanged(tmp_path: Path) -> None:
    cloud = _deployed(tmp_path)
    cloud.failures["container clusters get-credentials"] = _fail("ERROR: quota exceeded\n")
    with pytest.raises(gke_project.SetupError, match=r"quota exceeded$"):
        _run(cloud, tmp_path, "deploy")
    assert not [call for call in cloud.calls if "--enable-dns-access" in call]


def test_a_command_other_than_a_confirmed_deploy_refuses_an_endpoint_that_is_off(
    tmp_path: Path,
) -> None:
    cloud = _deployed(tmp_path)
    cloud.dns_access = False
    with pytest.raises(gke_project.SetupError, match="--enable-dns-access"):
        _run(cloud, tmp_path, "suspend")
    assert not cloud.dns_access
    assert not [call for call in cloud.calls if "--enable-dns-access" in call]


def test_a_declined_deploy_leaves_an_endpoint_that_is_off_unchanged(tmp_path: Path) -> None:
    cloud = _deployed(tmp_path)
    cloud.dns_access = False
    _run(cloud, tmp_path, "deploy", answer="n")
    assert not cloud.dns_access
    assert not [call for call in cloud.calls if "--enable-dns-access" in call]
    assert not [call for call in cloud.calls if "get-credentials" in call]


def test_qualification_grants_registry_access_before_cluster_admin(tmp_path: Path) -> None:
    cloud = FakeCloud()
    _run(cloud, tmp_path, "deploy", "--qualification")
    assert cloud.registry_policy["bindings"] == [
        {
            "role": "roles/artifactregistry.reader",
            "members": [f"serviceAccount:{cloud.node_identity}"],
        }
    ]
    assert cloud.index("artifacts repositories add-iam-policy-binding") < cloud.index(
        "apply-heartwood-qualification.json"
    )
    cloud.calls.clear()
    _run(cloud, tmp_path, "deploy", "--qualification")
    assert not any(
        "artifacts repositories add-iam-policy-binding" in line for line in cloud.commands("gcloud")
    )


def test_qualification_refuses_unexpected_node_identity(tmp_path: Path) -> None:
    cloud = FakeCloud()
    cloud.node_identity = "unrelated@example.test"
    with pytest.raises(gke_project.SetupError, match="node identities"):
        _run(cloud, tmp_path, "deploy", "--qualification")
    assert cloud.qualification_binding is None
    assert cloud.registry_policy["bindings"] == []


def test_qualification_registry_policy_denial_prevents_cluster_admin(tmp_path: Path) -> None:
    cloud = FakeCloud()
    cloud.failures["artifacts repositories get-iam-policy"] = _fail("permission denied")
    with pytest.raises(gke_project.SetupError):
        _run(cloud, tmp_path, "deploy", "--qualification")
    assert cloud.qualification_binding is None
    assert not any(
        "artifacts repositories add-iam-policy-binding" in line for line in cloud.commands("gcloud")
    )


def test_qualification_registry_grant_preserves_existing_conditional_policy(tmp_path: Path) -> None:
    cloud = FakeCloud()
    member = f"serviceAccount:{cloud.node_identity}"
    conditional = {
        "role": "roles/artifactregistry.reader",
        "members": [member],
        "condition": {"expression": "request.time < timestamp('2030-01-01T00:00:00Z')"},
    }
    cloud.registry_policy["bindings"] = [conditional]
    _run(cloud, tmp_path, "deploy", "--qualification")
    assert cloud.registry_policy["bindings"] == [
        conditional,
        {"role": "roles/artifactregistry.reader", "members": [member]},
    ]


@pytest.mark.parametrize("infrastructure_change", [False, True])
def test_qualification_refuses_replacement_before_refreshing_owned_cluster_state(
    tmp_path: Path,
    infrastructure_change: bool,
) -> None:
    cloud = FakeCloud()
    _run(cloud, tmp_path, "deploy")
    replaced = cloud._clusters()
    replaced[0]["masterAuth"]["clusterCaCertificate"] = "replacement"
    cloud._clusters = lambda: replaced  # type: ignore[method-assign]
    cloud.dns_access = not infrastructure_change
    cloud.calls.clear()
    with pytest.raises(gke_project.SetupError, match="retained qualification cluster"):
        _run(cloud, tmp_path, "deploy", "--qualification")
    assert not any(" apply " in command for command in cloud.commands("tofu"))
    assert not any("clusters update" in command for command in cloud.commands("gcloud"))
    assert not cloud.commands("kubectl")
    assert cloud.dns_access is not infrastructure_change
    assert cloud.registry_policy["bindings"] == []
    assert cloud.qualification_binding is None
