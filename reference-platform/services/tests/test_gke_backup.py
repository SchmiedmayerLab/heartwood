# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""Tests of backup and restore on GKE against a simulated Backup for GKE API and cluster."""

from __future__ import annotations

import importlib
import json
import re
import subprocess
import sys
import tempfile
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
from test_chart import _TEMPLATE
from test_gke_deployment import (
    _CLUSTER,
    _HOLD,
    _LOCATION,
    _PROJECT,
    FakeCloud,
    Prompt,
    _fail,
    _helm_steps,
    _ok,
    gke_deployment,
    gke_project,
)

gke_backup = importlib.import_module("gke_backup")
platform_backup = importlib.import_module("platform_backup")
SetupError = gke_project.SetupError

_API = "https://gkebackup.googleapis.com/v1/"
_REGION = f"projects/{_PROJECT}/locations/us-central1"
_PLAN = f"{_REGION}/backupPlans/{_CLUSTER}"
_RESTORE_PLAN = f"{_REGION}/restorePlans/{_CLUSTER}"
_CLUSTER_PATH = f"projects/{_PROJECT}/locations/{_LOCATION}/clusters/{_CLUSTER}"
_NOW = datetime(2026, 12, 17, 12, 0, 5, tzinfo=UTC)
_VERSION = "1.36.4-gke.1469000"
_CHART = "heartwood-platform-0.7.1"
_ISSUER = "https://keycloak.heartwood-platform.svc.cluster.local:8443/realms/heartwood"
_POSTGRESQL = "registry.example.test/postgres@sha256:" + "1" * 64
_PLATFORM, _SESSIONS = "heartwood-platform", "heartwood-sessions"
_SERVICES_IMAGE = "registry.example.test/services@sha256:" + "0" * 64
# The outputs of a state that holds only the backup plan: those that follow from the
# cluster and its network have no value.
_PLAN_ONLY_OUTPUTS = {
    **dict.fromkeys(
        [
            "cluster_name",
            "cluster_location",
            "workload_pool",
            "system_node_pool",
            "gpu_node_pool",
            "pod_address_range",
            "gateway_address",
        ]
    ),
    "pod_pids_limit": 4096,
    "dns01_service_account": "",
}
_CLAIMS = {
    (_PLATFORM, "data-heartwood-control-0"),
    (_PLATFORM, "data-postgresql-0"),
    (_SESSIONS, "hw-home-0a1b2c"),
}


def _secret(name: str, **annotations: str) -> dict[str, Any]:
    return {
        "kind": "Secret",
        "metadata": {"name": name, "namespace": _PLATFORM, "annotations": annotations},
    }


def _state() -> dict[str, Any]:
    """The state of a platform as a backup holds it and a restore brings it back."""
    secrets = [
        _secret("platform-ca"),
        _secret("heartwood-actor-key"),
        _secret("heartwood-researcher-ids", **{"heartwood.platform/issuer": _ISSUER}),
        _secret("postgresql", **{"heartwood.platform/postgresql-image": _POSTGRESQL}),
    ]
    realm = {
        "kind": "ConfigMap",
        "metadata": {
            "name": "keycloak-realm",
            "namespace": _PLATFORM,
            "labels": {"helm.sh/chart": _CHART},
        },
    }
    return {
        "claims": set(_CLAIMS),
        "secrets": {item["metadata"]["name"]: item for item in secrets},
        "realm": realm,
    }


class FakeBackups:
    """Backup for GKE as its REST API presents it, acting on the cluster of a fake cloud."""

    def __init__(self, cloud: BackupCloud) -> None:
        self.cloud = cloud
        self.plans: dict[str, dict[str, Any]] = {}
        self.backups: dict[str, dict[str, Any]] = {}
        # What each backup holds: the claims, the Secrets and the realm file.
        self.contents: dict[str, dict[str, Any]] = {}
        self.restore_plans: dict[str, dict[str, Any]] = {}
        self.restores: dict[str, dict[str, Any]] = {}
        self.requests: list[tuple[str, str, dict[str, Any] | None]] = []
        self.backup_state = "SUCCEEDED"
        # The claims that the next backup leaves out, and the outcomes of the next restores.
        self.lacking: set[tuple[str, str]] = set()
        self.restore_outcomes: list[str] = []
        self.pending_operations = 0
        self.plan_stays = False
        # Whether the creation of a backup is interrupted, and the restores that are in
        # progress until their state is read this many times.
        self.interrupt_backup = False
        self.restore_reads = 0
        self.restore_ends = "SUCCEEDED"
        # Whether the schedule starts a backup just before it is paused.
        self.backup_before_pause = False

    def paths(self, method: str) -> list[str]:
        return [url.removeprefix(_API) for found, url, _ in self.requests if found == method]

    def add_plan(self, **fields: Any) -> dict[str, Any]:  # noqa: ANN401
        plan = {
            "name": _PLAN,
            "state": "READY",
            "cluster": _CLUSTER_PATH,
            "createTime": "2026-12-01T00:00:00Z",
            "backupSchedule": {"cronSchedule": "17 9 * * *"},
            "protectedNamespaceCount": 2,
            "lastSuccessfulBackupTime": "2026-12-17T09:21:40Z",
            **fields,
        }
        self.plans[_PLAN] = plan
        return plan

    def add_backup(self, identifier: str, **fields: Any) -> dict[str, Any]:  # noqa: ANN401
        name = f"{_PLAN}/backups/{identifier}"
        self.backups[name] = {
            "name": name,
            "state": "SUCCEEDED",
            "containsSecrets": True,
            "containsVolumeData": True,
            "selectedNamespaces": {"namespaces": [_PLATFORM, _SESSIONS]},
            "clusterMetadata": {"cluster": _CLUSTER_PATH, "gkeVersion": _VERSION},
            "completeTime": "2026-12-17T09:21:40Z",
            "retainExpireTime": "2027-01-16T09:17:00Z",
            "sizeBytes": str(2**30),
            **fields,
        }
        self.contents[name] = _state()
        return self.backups[name]

    def _operation(self) -> dict[str, Any]:
        if self.pending_operations:
            return {"name": f"{_REGION}/operations/1", "done": False}
        return {"name": f"{_REGION}/operations/1", "done": True}

    def __call__(self, method: str, url: str, body: dict[str, Any] | None) -> Any:  # noqa: ANN401
        assert url.startswith(_API), url
        self.requests.append((method, url, body))
        path, _, query = url.removeprefix(_API).partition("?")
        parameters = dict(item.split("=", 1) for item in query.split("&") if item)
        if method == "GET":
            return self._get(path)
        if method == "PATCH":
            plan = self.plans[path]
            assert not plan.get("deactivated"), "a deactivated plan takes no update"
            if parameters["updateMask"] == "deactivated":
                plan["deactivated"] = True
            else:
                assert parameters["updateMask"] == "backupSchedule.paused"
                assert body is not None
                plan["backupSchedule"]["paused"] = body["backupSchedule"]["paused"]
                if self.backup_before_pause and body["backupSchedule"]["paused"]:
                    self.add_backup("scheduled-2")
            return self._operation()
        if method == "POST":
            return self._post(path, parameters, body or {})
        assert method == "DELETE"
        if path in self.backups:
            assert parameters == {"force": "true"}
            del self.backups[path]
        elif path in self.plans:
            if any(name.startswith(path + "/") for name in self.backups):
                raise SetupError(f"DELETE {url} answered 400: the plan contains backups")
            if not self.plan_stays:
                del self.plans[path]
        else:
            assert parameters == {"force": "true"}, "a restore plan with restores needs force"
            del self.restore_plans[path]
            self.restores = {
                name: item for name, item in self.restores.items() if not name.startswith(path)
            }
        return self._operation()

    def _get(self, path: str) -> Any:  # noqa: ANN401
        if "/operations/" in path:
            self.pending_operations -= 1
            return self._operation()
        listings: dict[str, tuple[str, list[dict[str, Any]]]] = {
            f"{_REGION}/backupPlans": ("backupPlans", list(self.plans.values())),
            f"projects/{_PROJECT}/locations/-/backupPlans": (
                "backupPlans",
                list(self.plans.values()),
            ),
            f"{_REGION}/restorePlans": ("restorePlans", list(self.restore_plans.values())),
        }
        if path in listings:
            key, items = listings[path]
            return {key: [dict(item) for item in items]}
        parent, _, collection = path.rpartition("/")
        if collection == "backups":
            found = [item for name, item in self.backups.items() if name.startswith(parent + "/")]
            return {"backups": found}
        if collection == "restores":
            found = [item for name, item in self.restores.items() if name.startswith(parent + "/")]
            answer = {"restores": [dict(item) for item in found]}
            for item in found:
                if item["state"] == "IN_PROGRESS":
                    self.restore_reads -= 1
                    if self.restore_reads <= 0:
                        item["state"] = self.restore_ends
                        if self.restore_ends == "FAILED":
                            item["stateReason"] = "the volume restore timed out"
            return answer
        assert collection == "volumeBackups", path
        claims = self.contents[parent]["claims"]
        return {
            "volumeBackups": [
                {"sourcePvc": {"namespace": namespace, "name": name}, "state": "SUCCEEDED"}
                for namespace, name in sorted(claims)
            ]
        }

    def _post(self, path: str, parameters: dict[str, str], body: dict[str, Any]) -> Any:  # noqa: ANN401
        if path.endswith("/backups"):
            # A backup holds what the cluster holds while it is taken.
            assert not self.cloud.running_writers(), "a backup is taken with the writers stopped"
            backup = self.add_backup(parameters["backupId"], state=self.backup_state, manual=True)
            if self.interrupt_backup:
                raise KeyboardInterrupt
            self.contents[backup["name"]] = {
                "claims": set(self.cloud.claims) - self.lacking,
                "secrets": dict(self.cloud.secrets),
                "realm": self.cloud.realm,
            }
        elif path.endswith("/restorePlans"):
            name = f"{path}/{parameters['restorePlanId']}"
            assert name not in self.restore_plans
            self.restore_plans[name] = {"name": name, **body}
        else:
            assert path.endswith("/restores")
            # The API takes an identifier that starts with a letter.
            assert re.fullmatch(r"[a-z]([a-z0-9-]{0,61}[a-z0-9])?", parameters["restoreId"])
            name = f"{path}/{parameters['restoreId']}"
            assert name not in self.restores
            outcome = self.restore_outcomes.pop(0) if self.restore_outcomes else "SUCCEEDED"
            self.restores[name] = {"name": name, "backup": body["backup"], "state": outcome}
            if outcome == "FAILED":
                self.restores[name]["stateReason"] = "the agent is not ready"
            else:
                held = self.contents[body["backup"]]
                # A merging restore skips what exists.
                for claim in held["claims"]:
                    self.cloud.claims.setdefault(claim, "Bound")
                for secret, item in held["secrets"].items():
                    self.cloud.secrets.setdefault(secret, item)
                self.cloud.realm = self.cloud.realm or held["realm"]
        return self._operation()


class BackupCloud(FakeCloud):
    """A project with Backup for GKE enabled, and a cluster with the platform's state."""

    def __init__(self) -> None:
        super().__init__()
        self.api = FakeBackups(self)
        self.plan_in_state = False
        self.master_version = _VERSION
        # The versions that the release channel offers.
        self.offered = [_VERSION, "1.37.5-gke.1200000", "1.38.1-gke.1000000"]
        self.claims: dict[tuple[str, str], str] = {}
        # Whether the claims belong to namespaces that are being deleted.
        self.terminating = False
        # The names of the claims that are being deleted on their own.
        self.deleting: set[str] = set()
        self.secrets: dict[str, dict[str, Any]] = {}
        self.realm: dict[str, Any] | None = None
        self.workloads: dict[tuple[str, str], dict[str, Any]] = {
            (kind, name): {"replicas": 1, "annotations": {}}
            for kind, name in platform_backup.WRITERS
        }
        self.gateway_pods = 2
        # The journals on the volume of each gateway claim that has any, by the phase of
        # their last worker attempt; the volume of any other claim holds revoked workers.
        self.journals: dict[str, dict[str, dict[str, Any]]] = {}
        # The claim that each check pod mounts, by the pod's name.
        self.journal_checks: dict[str, str] = {}
        self.checked: list[str] = []
        self.restore_record: dict[str, Any] | None = None
        self.session_namespaces: list[str] = []
        self.interrupt_uninstall = False
        self.rendered = (
            "kind: Secret\nmetadata:\n  annotations:\n"
            f'    heartwood.platform/issuer: "{_ISSUER}"\n'
            f'    heartwood.platform/postgresql-image: "{_POSTGRESQL}"\n'
        )

    def install(self) -> None:
        """Give the cluster the state of an installed platform."""
        state = _state()
        self.claims = dict.fromkeys(state["claims"], "Bound")
        self.secrets = state["secrets"]
        self.realm = state["realm"]

    def running_writers(self) -> list[tuple[str, str]]:
        return [key for key, item in self.workloads.items() if item["replicas"]]

    # OpenTofu.

    def _backup_requested(self) -> bool:
        return self.planned.get("backup_enabled") == "true"

    def _importing(self) -> bool:
        return bool(self.planned.get("kept_backup_plan"))

    def _tofu(self, arguments: list[str]) -> Any:  # noqa: ANN401
        command = arguments[1]
        if command == "state" and arguments[2] == "list":
            listed = super()._tofu(arguments).stdout
            plan = gke_deployment.PLAN_RESOURCE + "\n" if self.plan_in_state else ""
            return _ok(listed + plan)
        if command == "state":
            assert arguments[2] == "rm"
            assert arguments[-1] == gke_deployment.PLAN_RESOURCE
            self.plan_in_state = False
            return _ok()
        if command == "output" and self.plan_in_state and not self.applied:
            outputs = {name: {"value": value} for name, value in _PLAN_ONLY_OUTPUTS.items()}
            return _ok(json.dumps(outputs))
        if command == "plan":
            result = super()._tofu(arguments)
            if kept := self.planned.get("kept_backup_plan"):
                assert kept == _PLAN
                assert self._backup_requested()
                assert _PLAN in self.api.plans
                assert not self.plan_in_state
            changed = self._backup_requested() != self.plan_in_state
            return gke_project.Result(2 if changed else result.returncode, "", "")
        if command == "apply" and self._backup_requested():
            if not self.plan_in_state and _PLAN in self.api.plans and not self._importing():
                return _fail("Error: backup plan already exists")
            plan = self.api.plans.get(_PLAN) or self.api.add_plan(
                lastSuccessfulBackupTime=None, protectedNamespaceCount=0
            )
            # The configuration leaves the pause of an existing plan as it is.
            del plan
            self.plan_in_state = True
        if command == "destroy" and self.plan_in_state:
            if not self.api.plan_stays:
                self.api.plans.pop(_PLAN, None)
            self.plan_in_state = False
        return super()._tofu(arguments)

    def _plan(self) -> dict[str, Any]:
        plan = super()._plan()
        actions = ["no-op"]
        if self._backup_requested() != self.plan_in_state:
            actions = ["create"] if self._backup_requested() else ["delete"]
        change: dict[str, Any] = {"actions": actions}
        if self._importing():
            # The import also adds the label that the provider sets on what it manages.
            change = {"actions": ["update"], "importing": {"id": _PLAN}}
        if self._backup_requested() or self.plan_in_state:
            resource = {"type": "google_gke_backup_backup_plan", "values": {"name": _CLUSTER}}
            if self._backup_requested():
                plan["planned_values"]["root_module"]["resources"].append(resource)
            plan["resource_changes"].append(
                {
                    "address": gke_deployment.PLAN_RESOURCE,
                    "type": "google_gke_backup_backup_plan",
                    "change": change,
                }
            )
        return plan

    # gcloud.

    def _gcloud(self, arguments: list[str]) -> Any:  # noqa: ANN401
        if " ".join(arguments[:2]) == "services list":
            listed = super()._gcloud(arguments).stdout
            return _ok(listed + "gkebackup.googleapis.com\n")
        if " ".join(arguments[:2]) == "container get-server-config":
            assert "--location=us-central1" in arguments
            channels = [
                {"channel": "RAPID", "validVersions": ["1.39.0-gke.1"]},
                {"channel": "REGULAR", "validVersions": self.offered},
            ]
            return _ok(json.dumps({"channels": channels}))
        return super()._gcloud(arguments)

    def _clusters(self) -> list[dict[str, Any]]:
        return [
            {**cluster, "currentMasterVersion": self.master_version}
            for cluster in super()._clusters()
        ]

    # kubectl and helm.

    def _kubectl(self, arguments: list[str]) -> Any:  # noqa: ANN401
        rest = arguments[2:]
        namespace = rest[0].removeprefix("--namespace=") if rest[0].startswith("--n") else ""
        words = rest[1:] if namespace else rest
        if words[:2] == ["get", "persistentvolumeclaims"]:
            items = [
                {
                    "metadata": {
                        "namespace": found,
                        "name": name,
                        **(
                            {"deletionTimestamp": "2026-12-17T12:00:00Z"}
                            if self.terminating or name in self.deleting
                            else {}
                        ),
                    },
                    "status": {"phase": phase},
                }
                for (found, name), phase in sorted(self.claims.items())
                if found == namespace
            ]
            return _ok(json.dumps({"items": items}))
        if words[:2] == ["get", "secrets"]:
            return _ok(json.dumps({"items": list(self.secrets.values())}))
        if words[:3] == ["get", "configmap", "keycloak-realm"]:
            return _ok(json.dumps(self.realm) if self.realm else "")
        if words[0] == "get" and words[1] in ("deployment", "statefulset"):
            if (words[1], words[2]) not in self.workloads:
                assert "--ignore-not-found" in words
                return _ok()
            workload = self.workloads[(words[1], words[2])]
            found = {
                "metadata": {"annotations": workload["annotations"]},
                "spec": {
                    "replicas": workload["replicas"],
                    "template": {"spec": {"containers": [{"image": _SERVICES_IMAGE}]}},
                },
            }
            return _ok(json.dumps(found))
        if words[0] == "annotate":
            annotations = self.workloads[(words[1], words[2])]["annotations"]
            key, separator, value = words[3].partition("=")
            if separator:
                annotations[key] = value
            else:
                del annotations[key.removesuffix("-")]
            return _ok()
        if words[0] == "scale":
            self.workloads[(words[1], words[2])]["replicas"] = int(
                words[3].removeprefix("--replicas=")
            )
            return _ok()
        if words[:2] == ["wait", "--for=condition=Ready"]:
            assert namespace == _SESSIONS
            return _ok()
        if words[0] == "exec":
            assert namespace == _SESSIONS
            assert words[2:5] == ["--", platform_backup.PYTHON, "-I"]
            claim = self.journal_checks[words[1]]
            self.checked.append(claim)
            default = {"demo/main": {"phase": "revoked", "pending": False}}
            return _ok(json.dumps(self.journals.get(claim, default)))
        if (
            words[:2] == ["delete", "pods"]
            and "--selector=heartwood.platform/role=journal-check" in words
        ):
            assert any(item.startswith("--timeout=") for item in words)
            self.journal_checks = {}
            return _ok()
        if words[:3] == ["get", "configmap", platform_backup.RESTORE_RECORD]:
            return _ok(json.dumps(self.restore_record) if self.restore_record else "")
        if words[:2] == ["get", "namespaces"]:
            names = [*sorted(self.namespaces), *self.session_namespaces]
            return _ok(json.dumps({"items": [{"metadata": {"name": name}} for name in names]}))
        if words[:2] == ["get", "pods"]:
            pods = [
                {
                    "metadata": {
                        "name": f"{name}-0",
                        "ownerReferences": [
                            {"kind": "StatefulSet", "name": name}
                            if kind == "statefulset"
                            else {"kind": "ReplicaSet", "name": f"{name}-5d8c7"}
                        ],
                    }
                }
                for kind, name in self.running_writers()
            ]
            return _ok(json.dumps({"items": pods}))
        if words[:2] == ["delete", "pods"]:
            assert namespace == _SESSIONS
            assert "--selector=heartwood.platform/role=hosted-gateway" in words
            self.gateway_pods = 0
            return _ok()
        if words[:2] == ["delete", "secrets"]:
            assert "--selector=owner=helm,name=heartwood-platform" in words
            self.release = []
            return _ok()
        if words[0] == "apply":
            path = next(item for item in words if item.startswith("--filename="))
            manifest = json.loads(Path(path.removeprefix("--filename=")).read_text())
            if manifest["kind"] == "ConfigMap":
                assert manifest["metadata"]["name"] == platform_backup.RESTORE_RECORD
                self.restore_record = manifest
                return _ok()
            if {item["kind"] for item in manifest["items"]} == {"Pod"}:
                assert self.gateway_pods == 0
                for pod in manifest["items"]:
                    volume = pod["spec"]["volumes"][0]["persistentVolumeClaim"]
                    assert volume["readOnly"]
                    assert pod["spec"]["activeDeadlineSeconds"] > 0
                    self.journal_checks[pod["metadata"]["name"]] = volume["claimName"]
                return _ok()
            if {item["kind"] for item in manifest["items"]} == {"Namespace"}:
                self.applied_namespaces = manifest["items"]
                self.namespaces |= {item["metadata"]["name"] for item in manifest["items"]}
                return _ok()
        return super()._kubectl(arguments)

    def _helm(self, arguments: list[str]) -> Any:  # noqa: ANN401
        if arguments[0] == "template":
            return _ok(self.rendered)
        if arguments[2] == "uninstall" and self.interrupt_uninstall:
            # Helm marks the release and deletes the chart's objects with the namespace of
            # the gateways; the claims of the stateful sets and the kept Secrets stay.
            self.release[-1]["status"] = "uninstalling"
            self.claims = {key: phase for key, phase in self.claims.items() if key[0] != _SESSIONS}
            del self.secrets["postgresql"]
            self.realm = None
            raise KeyboardInterrupt
        return super()._helm(arguments)


def _run(
    cloud: BackupCloud,
    tmp_path: Path,
    command: str,
    *extra: str,
    answer: str | None = "y",
    lines: list[str] | None = None,
) -> tuple[int, list[str], Prompt]:
    images = tmp_path / "images.yaml"
    images.write_text("images: {platformServices: registry.example.test/services@sha256:0}\n")
    argv = [command, "--project", _PROJECT, *extra]
    if command == "deploy":
        argv += ["--images", str(images)]
    arguments = gke_deployment.parse(argv)
    options = gke_deployment.Options(
        project=arguments.project,
        images=getattr(arguments, "images", None),
        backup=getattr(arguments, "backup", False),
        backup_schedule=getattr(arguments, "backup_schedule", ""),
        backup_retain_days=getattr(arguments, "backup_retain_days", 0),
        restore=getattr(arguments, "restore", ""),
        keep_backups=getattr(arguments, "keep_backups", False),
        delete_backups=getattr(arguments, "delete_backups", False),
    )
    lines = [] if lines is None else lines
    prompt = Prompt(answer)
    deployment = gke_deployment.Deployment(
        options,
        cloud,
        cloud,
        ask=prompt,
        out=lines.append,
        sleep=lambda _: None,
        handshake=cloud.handshake,
        api=cloud.api,
        now=lambda: _NOW,
    )
    status = getattr(deployment, command)()
    return status, lines, prompt


@pytest.fixture
def deployed(tmp_path: Path) -> BackupCloud:
    """A deployment with a backup plan, one scheduled backup and the platform's state."""
    cloud = BackupCloud()
    assert _run(cloud, tmp_path, "deploy", "--backup")[0] == 0
    cloud.install()
    cloud.api.plans[_PLAN].update(
        lastSuccessfulBackupTime="2026-12-17T09:21:40Z", protectedNamespaceCount=2
    )
    cloud.api.add_backup("scheduled-1")
    cloud.calls.clear()
    cloud.api.requests.clear()
    return cloud


# The selection and the writers.


def test_a_restore_selects_claims_secrets_and_the_realm_file_only() -> None:
    def item(kind: str, namespace: str, name: str, **labels: str) -> dict[str, Any]:
        return {"kind": kind, "metadata": {"namespace": namespace, "name": name, "labels": labels}}

    selected = [
        item("PersistentVolumeClaim", _PLATFORM, "data-postgresql-0"),
        item("PersistentVolumeClaim", _SESSIONS, "hw-home-0a1b2c"),
        item("Secret", _PLATFORM, "platform-ca"),
        item("Secret", _PLATFORM, "model-provider-key", owner="operator"),
        item("ConfigMap", _PLATFORM, "keycloak-realm"),
    ]
    left = [
        item("Secret", _PLATFORM, "sh.helm.release.v1.heartwood-platform.v1", owner="helm"),
        item("Secret", _PLATFORM, "heartwood-public-tls"),
        item("Secret", _PLATFORM, "heartwood-public-tls-staging"),
        item("Secret", _SESSIONS, "hw-gw-0a1b2c"),
        item("ConfigMap", _PLATFORM, "heartwood-control"),
        item("ConfigMap", _SESSIONS, "keycloak-realm"),
        item("PersistentVolumeClaim", "hw-s-0a1b2c", "attempt"),
        item("PersistentVolumeClaim", "hw-jobs-demo", "funnel"),
        item("Pod", _SESSIONS, "hw-gw-0a1b2c"),
        item("StatefulSet", _PLATFORM, "postgresql"),
    ]
    assert all(platform_backup.restored(found) for found in selected)
    assert not any(platform_backup.restored(found) for found in left)


@pytest.mark.parametrize("name", ["heartwood-public-x7k2p", "heartwood-public-staging-9fj5r"])
def test_a_restore_skips_temporary_issuance_keys_by_label(name: str) -> None:
    secret = _secret(name)
    labels = {"controller.cert-manager.io/fao": "true"}
    secret["metadata"]["labels"] = labels
    assert platform_backup.restored(secret)
    labels["cert-manager.io/next-private-key"] = "true"
    assert not platform_backup.restored(secret)


def test_the_restore_filter_is_the_selection_in_the_form_of_the_api() -> None:
    claim = {"resourceKind": "PersistentVolumeClaim"}
    assert gke_backup.restore_filter() == {
        "inclusionFilters": [
            {"groupKind": claim, "namespace": _PLATFORM},
            {"groupKind": claim, "namespace": _SESSIONS},
            {"groupKind": {"resourceKind": "Secret"}, "namespace": _PLATFORM},
            {
                "groupKind": {"resourceKind": "ConfigMap"},
                "namespace": _PLATFORM,
                "name": "keycloak-realm",
            },
        ],
        "exclusionFilters": [
            {
                "groupKind": {"resourceKind": "Secret"},
                "namespace": _PLATFORM,
                "labels": {"owner": "helm"},
            },
            {
                "groupKind": {"resourceKind": "Secret"},
                "namespace": _PLATFORM,
                "name": "heartwood-public-tls",
            },
            {
                "groupKind": {"resourceKind": "Secret"},
                "namespace": _PLATFORM,
                "name": "heartwood-public-tls-staging",
            },
            {
                "groupKind": {"resourceKind": "Secret"},
                "namespace": _PLATFORM,
                "labels": {"cert-manager.io/next-private-key": "true"},
            },
        ],
    }


def test_the_namespace_of_the_gateways_is_created_as_helm_takes_it_into_the_release() -> None:
    platform, sessions = platform_backup.state_namespaces()
    assert platform["metadata"] == {"name": _PLATFORM}
    assert sessions["metadata"] == {
        "name": _SESSIONS,
        "labels": {"app.kubernetes.io/managed-by": "Helm"},
        "annotations": {
            "meta.helm.sh/release-name": "heartwood-platform",
            "meta.helm.sh/release-namespace": _PLATFORM,
        },
    }


def test_the_writers_stop_in_order_and_start_again_after_an_interruption() -> None:
    cloud = BackupCloud()
    context = f"gke_{_PROJECT}_{_LOCATION}_{_CLUSTER}"

    def kubectl(*arguments: str) -> str:
        result = cloud(["kubectl", "--context", context, *arguments])
        assert result.returncode == 0
        return str(result.stdout)

    # A workload that was at zero before stays there, and one that the chart lacks is skipped.
    cloud.workloads[("deployment", "keycloak")]["replicas"] = 0
    del cloud.workloads[("statefulset", "heartwood-jobs")]
    platform_backup.stop_writers(kubectl, lambda _: None)
    assert cloud.running_writers() == []
    assert cloud.gateway_pods == 0
    scaled = [call[6] for call in cloud.calls if "scale" in call]
    assert scaled[:2] == ["heartwood-console", "heartwood-control"]
    assert scaled[-1] == "postgresql"
    assert cloud.index("delete pods") > cloud.index("scale statefulset heartwood-control")
    assert cloud.index("delete pods") < cloud.index("scale statefulset heartwood-data")
    # A repeated stop changes nothing, and the start brings back only what the stop stopped.
    cloud.calls.clear()
    platform_backup.stop_writers(kubectl, lambda _: None)
    assert not any("scale" in call or "annotate" in call for call in cloud.calls)
    platform_backup.start_writers(kubectl)
    assert ("deployment", "keycloak") not in cloud.running_writers()
    assert len(cloud.running_writers()) == len(platform_backup.WRITERS) - 2
    started = [call[6] for call in cloud.calls if "scale" in call]
    assert started[0] == "postgresql"
    assert all(not item["annotations"] for item in cloud.workloads.values())


def test_a_writer_that_does_not_start_leaves_the_others_running() -> None:
    cloud = BackupCloud()
    context = f"gke_{_PROJECT}_{_LOCATION}_{_CLUSTER}"

    def kubectl(*arguments: str) -> str:
        result = cloud(["kubectl", "--context", context, *arguments])
        if result.returncode != 0:
            raise SetupError(result.stderr)
        return str(result.stdout)

    platform_backup.stop_writers(kubectl, lambda _: None)
    cloud.failures["scale statefulset postgresql"] = _fail("no quota")
    with pytest.raises(RuntimeError, match="statefulset/postgresql: no quota"):
        platform_backup.start_writers(kubectl)
    assert set(platform_backup.WRITERS) - set(cloud.running_writers()) == {
        ("statefulset", "postgresql")
    }
    # The writer keeps its mark, so a repeated start reaches it.
    del cloud.failures["scale statefulset postgresql"]
    platform_backup.start_writers(kubectl)
    assert len(cloud.running_writers()) == len(platform_backup.WRITERS)


def test_writers_that_do_not_stop_fail_the_stop() -> None:
    def kubectl(*arguments: str) -> str:
        if "pods" in arguments:
            owner = {"kind": "StatefulSet", "name": "heartwood-control"}
            pod = {"metadata": {"name": "heartwood-control-0", "ownerReferences": [owner]}}
            return json.dumps({"items": [pod]})
        return "" if "get" in arguments else "scaled"

    with pytest.raises(RuntimeError, match="heartwood-control-0"):
        platform_backup.stop_writers(kubectl, lambda _: None)


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        (
            lambda state: state["secrets"].pop("heartwood-actor-key"),
            "heartwood-actor-key is missing",
        ),
        (lambda state: state.update(realm=None), "keycloak-realm is missing"),
        (
            lambda state: state["realm"]["metadata"]["labels"].update(
                {"helm.sh/chart": "heartwood-platform-0.6.0"}
            ),
            "taken from the chart heartwood-platform-0.6.0",
        ),
        (lambda state: state["realm"]["metadata"].pop("labels"), "of an unknown version"),
        (
            lambda state: state["secrets"]["heartwood-researcher-ids"]["metadata"].update(
                annotations={}
            ),
            "does not record heartwood.platform/issuer",
        ),
        (
            lambda state: state["secrets"]["postgresql"]["metadata"]["annotations"].update(
                {"heartwood.platform/postgresql-image": "registry.example.test/postgres:17"}
            ),
            "records heartwood.platform/postgresql-image as registry.example.test/postgres:17",
        ),
        (lambda state: state["secrets"].pop("postgresql"), "the Secret postgresql is missing"),
    ],
)
def test_restored_state_that_does_not_fit_the_installation_is_named(
    change: Any,  # noqa: ANN401
    reason: str,
) -> None:
    recorded = {
        "heartwood.platform/issuer": _ISSUER,
        "heartwood.platform/postgresql-image": _POSTGRESQL,
    }
    state = _state()
    assert (
        platform_backup.incompatibilities(state["secrets"], state["realm"], _CHART, recorded) == []
    )
    change(state)
    (found,) = platform_backup.incompatibilities(state["secrets"], state["realm"], _CHART, recorded)
    assert reason in found


def test_the_chart_version_and_the_recorded_annotations_are_read_from_the_chart() -> None:
    assert gke_deployment._chart_version() == _CHART
    cloud = BackupCloud()
    assert gke_deployment._recorded(cloud.rendered) == {
        "heartwood.platform/issuer": _ISSUER,
        "heartwood.platform/postgresql-image": _POSTGRESQL,
    }
    # An annotation that the rendering records with two values is not relied on.
    twice = cloud.rendered + "    heartwood.platform/issuer: https://other.example.test\n"
    assert "heartwood.platform/issuer" not in gke_deployment._recorded(twice)


# Versions and backups.


@pytest.mark.parametrize(
    ("cluster", "refused"),
    [
        ("1.36.4-gke.1469000", False),
        ("1.36.9-gke.1000000", False),
        # Google compares the minor versions; the API refuses a patch that it does not take.
        ("1.36.4-gke.1468999", False),
        ("1.36.0-gke.1", False),
        ("1.39.0-gke.1", False),
        ("1.35.9-gke.9999999", True),
        ("1.40.0-gke.1", True),
        ("2.36.4-gke.1469000", True),
        ("1.36", True),
        (None, True),
    ],
)
def test_a_cluster_takes_a_backup_of_its_version_up_to_three_minor_versions_above(
    cluster: str | None, refused: bool
) -> None:
    backup = {"clusterMetadata": {"gkeVersion": _VERSION}}
    assert (gke_backup.version_refusal(backup, cluster) is not None) == refused
    prefixed = {"clusterMetadata": {"gkeVersion": "v" + _VERSION}}
    assert gke_backup.version_refusal(prefixed, "1.36.4-gke.1469000") is None


@pytest.mark.parametrize(
    ("offered", "minor"),
    [
        (["1.38.1-gke.1", "1.36.9-gke.2", "1.37.5-gke.1"], "1.36"),
        (["1.38.1-gke.1", "1.37.5-gke.1", "1.35.9-gke.1"], "1.37"),
        (["1.40.0-gke.1", "1.35.9-gke.1", "1.36"], None),
        ([], None),
    ],
)
def test_a_restore_takes_the_lowest_offered_minor_version_that_can_take_the_backup(
    offered: list[str], minor: str | None
) -> None:
    backup = {"clusterMetadata": {"gkeVersion": _VERSION}}
    assert gke_backup.cluster_minor(backup, offered) == minor


def test_a_backup_of_another_plan_or_with_a_malformed_name_is_refused() -> None:
    service = gke_backup.BackupService(_PROJECT, lambda *_: None, lambda _: None)
    assert service.backup_name(_CLUSTER, "manual-1") == f"{_PLAN}/backups/manual-1"
    assert service.backup_name(_CLUSTER, f"{_PLAN}/backups/manual-1") == f"{_PLAN}/backups/manual-1"
    for name in (f"{_REGION}/backupPlans/other/backups/manual-1", "Manual_1", f"{_PLAN}/backups/"):
        with pytest.raises(SetupError, match="not a backup of the deployment's plan"):
            service.backup_name(_CLUSTER, name)


def test_a_change_waits_for_its_operation_and_fails_with_its_error(deployed: BackupCloud) -> None:
    sleeps: list[float] = []
    service = gke_backup.BackupService(_PROJECT, deployed.api, sleeps.append)
    deployed.api.pending_operations = 3
    service.set_paused(deployed.api.plans[_PLAN], True)
    assert deployed.api.plans[_PLAN]["backupSchedule"]["paused"] is True
    assert len(deployed.api.paths("GET")) == 3
    assert sleeps == [10, 10]

    def failing(method: str, url: str, body: dict[str, Any] | None) -> Any:  # noqa: ANN401
        del method, url, body
        return {"name": "operation", "done": True, "error": {"message": "quota exceeded"}}

    failed = gke_backup.BackupService(_PROJECT, failing, lambda _: None)
    with pytest.raises(SetupError, match="quota exceeded"):
        failed.delete_restore_plan(_RESTORE_PLAN)


# Deploy.


def test_a_deployment_with_backups_creates_the_plan_and_shows_its_cost(tmp_path: Path) -> None:
    cloud = BackupCloud()
    status, lines, _ = _run(
        cloud, tmp_path, "deploy", "--backup", "--backup-schedule", "7 3 * * *",
        "--backup-retain-days", "14",
    )  # fmt: skip
    assert status == 0
    assert cloud.variables == {
        "project_id": _PROJECT,
        "dns_zone": "",
        "dns_name": "",
        "control_plane_allowlist": "[]",
        "backup_enabled": "true",
        "backup_cron_schedule": "7 3 * * *",
        "backup_retain_days": "14",
    }
    (item,) = [line for line in lines if line.startswith("Backup for GKE, 2 namespaces")]
    assert "each GiB of stored backups adds 0.045 USD per month" in item
    assert item.split()[-1] == "0.0247"
    assert cloud.plan_in_state
    # A deployment without the option plans no plan and no cost of one.
    plain = BackupCloud()
    status, lines, _ = _run(plain, tmp_path, "deploy")
    assert status == 0
    assert "backup_enabled" not in plain.variables
    assert not any("Backup for GKE" in line for line in lines)


def test_a_run_that_would_delete_the_backup_plan_stops_before_the_question(
    deployed: BackupCloud, tmp_path: Path
) -> None:
    with pytest.raises(SetupError, match="would delete the deployment's backup plan"):
        _run(deployed, tmp_path, "deploy")
    assert not any("apply -input" in call for call in deployed.commands("tofu"))
    assert _PLAN in deployed.api.plans


def test_a_kept_plan_is_taken_into_the_state_and_its_schedule_continues(tmp_path: Path) -> None:
    cloud = BackupCloud()
    # A bucket without a state fails the listing of its resources.
    cloud.failures["state list"] = _fail("No state file was found!")
    cloud.api.add_plan(backupSchedule={"cronSchedule": "17 9 * * *", "paused": True})
    status, lines, _ = _run(cloud, tmp_path, "deploy", "--backup")
    assert status == 0
    imported = f"The backup plan {_PLAN} exists, and the OpenTofu plan imports it into the state."
    assert imported in lines
    assert f"  import/update {gke_deployment.PLAN_RESOURCE}" in lines
    assert cloud.variables["kept_backup_plan"] == _PLAN
    assert cloud.plan_in_state
    assert cloud.api.plans[_PLAN]["backupSchedule"]["paused"] is False
    # The plan is in the state now, so the next run imports nothing.
    del cloud.failures["state list"]
    assert _run(cloud, tmp_path, "deploy", "--backup")[0] == 0
    assert "kept_backup_plan" not in cloud.planned


def test_a_declined_restore_leaves_the_opentofu_state_as_it_was(tmp_path: Path) -> None:
    cloud = BackupCloud()
    cloud.api.add_plan(backupSchedule={"cronSchedule": "17 9 * * *", "paused": True})
    cloud.api.add_backup("final-1")
    status, lines, _ = _run(
        cloud, tmp_path, "deploy", "--backup", "--restore", "final-1", answer="n"
    )
    assert status == 0
    assert "Stopped; nothing changed." in lines
    assert not cloud.plan_in_state
    # The plan before the question shows the import, which only the apply performs.
    assert f"  import/update {gke_deployment.PLAN_RESOURCE}" in lines
    assert cloud.planned["kept_backup_plan"] == _PLAN
    assert [call.split()[1] for call in cloud.commands("tofu")] == [
        "init",
        "output",
        "state",
        "plan",
        "show",
        "output",
    ]
    assert not cloud.applied


def test_the_cost_before_a_deployment_warns_about_a_stale_backup(
    deployed: BackupCloud, tmp_path: Path
) -> None:
    deployed.api.plans[_PLAN]["lastSuccessfulBackupTime"] = "2026-12-14T09:21:40Z"
    _, lines, _ = _run(deployed, tmp_path, "deploy", "--backup")
    assert any("no backup succeeded since the last two scheduled times" in line for line in lines)


@pytest.mark.parametrize(
    "extra",
    [["--restore", "manual-1"], ["--backup-schedule", "7 3 * * *"], ["--backup-retain-days", "7"]],
)
def test_backup_settings_and_a_restore_need_the_backup_option(
    tmp_path: Path, extra: list[str]
) -> None:
    images = tmp_path / "images.yaml"
    images.write_text("images: {}\n")
    with pytest.raises(SystemExit):
        gke_deployment.parse(["deploy", "--project", _PROJECT, "--images", str(images), *extra])


def test_a_removal_takes_one_of_the_two_backup_options() -> None:
    with pytest.raises(SystemExit):
        gke_deployment.parse(
            ["remove", "--project", _PROJECT, "--keep-backups", "--delete-backups"]
        )
    for option in ("--keep-backups", "--delete-backups"):
        with pytest.raises(SystemExit):
            gke_deployment.parse(["suspend", "--project", _PROJECT, option])


# Backup.


def test_a_backup_stops_the_writers_checks_the_backup_and_starts_them_again(
    deployed: BackupCloud, tmp_path: Path
) -> None:
    status, lines, prompt = _run(deployed, tmp_path, "backup")
    assert status == 0
    assert prompt.questions == ["Stop the platform and take a backup? [y/N] "]
    name = f"{_PLAN}/backups/manual-20261217-120005"
    assert f"Backup: {name}" in lines
    assert "Backup for GKE deletes it after 2027-01-16T09:17:00Z." in lines
    assert deployed.api.contents[name]["claims"] == _CLAIMS
    assert set(deployed.api.contents[name]["secrets"]) >= set(platform_backup.REQUIRED_SECRETS)
    # Everything runs again, and the health check follows the start.
    assert len(deployed.running_writers()) == len(platform_backup.WRITERS)
    assert deployed.gateway_pods == 0
    started = max(i for i, call in enumerate(deployed.calls) if "--replicas=1" in call)
    assert started < deployed.index("--for=condition=Available")


def test_a_backup_reads_the_journals_of_every_gateway_volume_before_it_is_taken(
    deployed: BackupCloud, tmp_path: Path
) -> None:
    # A claim that no pod bound holds no journal and gets no check pod.
    deployed.claims[(_SESSIONS, "hw-home-unbound")] = "Pending"
    deployed.claims[(_SESSIONS, "hw-home-stopped")] = "Bound"
    assert _run(deployed, tmp_path, "backup")[0] == 0
    assert deployed.checked == ["hw-home-0a1b2c", "hw-home-stopped"]
    # The journals are read once the gateways are gone and before the stores stop.
    applied = deployed.index("exec hw-journal-check-0")
    assert deployed.index("delete pods --selector=heartwood.platform/role=hosted-gateway") < applied
    assert applied < deployed.index("scale statefulset heartwood-jobs")
    cleanups = [
        index
        for index, call in enumerate(deployed.calls)
        if "delete pods --selector=heartwood.platform/role=journal-check" in " ".join(call)
    ]
    # Pods an interrupted check left behind are deleted first, and the check's own after it.
    assert (
        deployed.index("delete pods --selector=heartwood.platform/role=hosted-gateway")
        < cleanups[0]
    )
    assert cleanups[0] < deployed.index("exec hw-journal-check-0")
    assert deployed.index("exec hw-journal-check-1") < cleanups[1]
    assert deployed.journal_checks == {}


def test_the_journals_are_read_a_batch_of_volumes_at_a_time(
    deployed: BackupCloud, tmp_path: Path
) -> None:
    for index in range(platform_backup.JOURNAL_CHECK_BATCH + 1):
        deployed.claims[(_SESSIONS, f"hw-home-s{index:02d}")] = "Bound"
    assert _run(deployed, tmp_path, "backup")[0] == 0
    assert len(deployed.checked) == platform_backup.JOURNAL_CHECK_BATCH + 2
    cleanups = [
        call
        for call in deployed.calls
        if "delete pods --selector=heartwood.platform/role=journal-check" in " ".join(call)
    ]
    # One cleanup before the check and one after each batch.
    assert len(cleanups) == 3


@pytest.mark.parametrize(
    ("journal", "reason"),
    [
        ({"phase": "fenced", "pending": False}, "conversation demo/main: its worker is fenced"),
        ({"phase": "active", "pending": False}, "conversation demo/main: its worker is active"),
        ({"phase": "revoked", "pending": True}, "conversation demo/main: an append is unfinished"),
    ],
)
def test_a_journal_without_the_revocation_of_its_worker_fails_the_backup(
    deployed: BackupCloud, tmp_path: Path, journal: dict[str, Any], reason: str
) -> None:
    # The session was stopped before, so no gateway of it runs at the backup.
    deployed.claims[(_SESSIONS, "hw-home-stopped")] = "Bound"
    deployed.journals["hw-home-stopped"] = {
        "demo/main": journal,
        "demo/other": {"phase": None, "pending": False},
    }
    lines: list[str] = []
    with pytest.raises(RuntimeError, match=f"session stopped, {reason}") as raised:
        _run(deployed, tmp_path, "backup", lines=lines)
    assert "0a1b2c" not in str(raised.value)
    assert "conversation demo/other" not in str(raised.value)
    assert "HW-WORKER-002" in str(raised.value)
    # No backup is requested, the check's pods are gone and the platform runs again.
    assert deployed.api.paths("POST") == []
    assert deployed.journal_checks == {}
    assert len(deployed.running_writers()) == len(platform_backup.WRITERS)
    assert lines[-1] == "Released the update hold heartwood-update-hold."


def test_a_gateway_volume_that_cannot_be_read_fails_the_backup(
    deployed: BackupCloud, tmp_path: Path
) -> None:
    deployed.claims[(_SESSIONS, "hw-home-lost")] = "Lost"
    with pytest.raises(
        RuntimeError, match=r"cannot be read for their journals: hw-home-lost \(Lost\)"
    ):
        _run(deployed, tmp_path, "backup")
    assert deployed.api.paths("POST") == []
    # Pods that an earlier check left behind are deleted before the volumes are read.
    listings = [
        index
        for index, call in enumerate(deployed.calls)
        if f"--namespace={_SESSIONS} get persistentvolumeclaims" in " ".join(call)
    ]
    assert (
        deployed.index("delete pods --selector=heartwood.platform/role=journal-check")
        < (listings[-1])
    )
    assert len(deployed.running_writers()) == len(platform_backup.WRITERS)


def test_a_gateway_volume_that_is_being_deleted_fails_the_backup(
    deployed: BackupCloud, tmp_path: Path
) -> None:
    # The backup may still hold the volume of a claim that is being deleted.
    deployed.claims[(_SESSIONS, "hw-home-removed")] = "Bound"
    deployed.deleting.add("hw-home-removed")
    with pytest.raises(
        RuntimeError, match=r"cannot be read for their journals: hw-home-removed \(being deleted\)"
    ):
        _run(deployed, tmp_path, "backup")
    assert deployed.api.paths("POST") == []
    assert deployed.checked == []
    assert len(deployed.running_writers()) == len(platform_backup.WRITERS)


@pytest.mark.parametrize(
    ("failure", "result"),
    [
        # A check pod never becomes ready.
        ("wait --for=condition=Ready", _fail("timed out waiting for the condition")),
        # The interpreter in a check pod fails, as on a journal it cannot read.
        ("exec hw-journal-check-0", _fail("json.decoder.JSONDecodeError: Unterminated string")),
        # The output of a check pod ends early.
        ("exec hw-journal-check-0", _ok('{"demo/main": {"phase": "rev')),
    ],
)
def test_a_journal_check_that_fails_takes_no_backup_and_deletes_its_pods(
    deployed: BackupCloud,
    tmp_path: Path,
    failure: str,
    result: Any,  # noqa: ANN401
) -> None:
    deployed.claims[(_SESSIONS, "hw-home-stopped")] = "Bound"
    deployed.failures[failure] = result
    lines: list[str] = []
    with pytest.raises((SetupError, ValueError)):
        _run(deployed, tmp_path, "backup", lines=lines)
    assert deployed.api.paths("POST") == []
    # The check's pods are deleted after the failure, and the platform runs again.
    failed = deployed.index(failure)
    assert any(
        index > failed
        and "delete pods --selector=heartwood.platform/role=journal-check" in " ".join(call)
        for index, call in enumerate(deployed.calls)
    )
    assert deployed.journal_checks == {}
    assert len(deployed.running_writers()) == len(platform_backup.WRITERS)
    assert lines[-1] == "Released the update hold heartwood-update-hold."


@pytest.mark.parametrize(
    "last",
    [
        # An append that ended early.
        '{"kind": "worker_attempt.recorded", "payload": {"phase": "rev',
        # A worker attempt without its phase.
        '{"kind": "worker_attempt.recorded", "payload": {}}',
        # A worker attempt whose phase is not named.
        '{"kind": "worker_attempt.recorded", "payload": {"phase": null}}',
    ],
)
def test_a_journal_whose_last_line_cannot_be_read_fails_its_check(
    tmp_path: Path, last: str
) -> None:
    directory = tmp_path / "state" / "project" / "sessions" / "main"
    directory.mkdir(parents=True)
    revoked = {"kind": "worker_attempt.recorded", "payload": {"phase": "revoked"}}
    journal = directory / "events.jsonl"
    journal.write_text(json.dumps(revoked) + "\n")

    def check() -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-I", "-c", platform_backup.JOURNAL_PHASES, str(tmp_path)],
            capture_output=True,
            text=True,
            check=False,
        )

    read = check()
    assert read.returncode == 0
    assert json.loads(read.stdout) == {"project/main": {"phase": "revoked", "pending": False}}
    journal.write_text(journal.read_text() + last)
    failed = check()
    # The pod's command fails, so the check names no phase and takes no backup.
    assert failed.returncode != 0
    assert failed.stdout == ""


def _journal_phases(volume: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-I", "-c", platform_backup.JOURNAL_PHASES, str(volume)],
        capture_output=True,
        text=True,
        check=False,
    )


def test_the_journals_of_two_projects_are_named_by_project(tmp_path: Path) -> None:
    for project, phase in (("alpha", "revoked"), ("beta", "active")):
        directory = tmp_path / "state" / project / "sessions" / "main"
        directory.mkdir(parents=True)
        event = {"kind": "worker_attempt.recorded", "payload": {"phase": phase}}
        (directory / "events.jsonl").write_text(json.dumps(event) + "\n")

    read = _journal_phases(tmp_path)

    assert read.returncode == 0
    assert json.loads(read.stdout) == {
        "alpha/main": {"phase": "revoked", "pending": False},
        "beta/main": {"phase": "active", "pending": False},
    }


@pytest.mark.parametrize("kind", ["directory", "link"])
def test_a_journal_that_is_not_a_regular_file_fails_its_check(tmp_path: Path, kind: str) -> None:
    directory = tmp_path / "state" / "project" / "sessions" / "main"
    directory.mkdir(parents=True)
    journal = directory / "events.jsonl"
    if kind == "directory":
        journal.mkdir()
    else:
        # A link whose target does not exist on the volume.
        journal.symlink_to(tmp_path / "elsewhere.jsonl")

    failed = _journal_phases(tmp_path)

    assert failed.returncode != 0
    assert "is not a regular file" in failed.stderr
    assert failed.stdout == ""


def test_a_stop_without_gateway_volumes_reads_no_journal() -> None:
    calls: list[tuple[str, ...]] = []

    def kubectl(*arguments: str) -> str:
        calls.append(arguments)
        if "get" in arguments and ("pods" in arguments or "persistentvolumeclaims" in arguments):
            return json.dumps({"items": []})
        if "statefulset" in arguments and "heartwood-control" in arguments:
            return json.dumps({"spec": {"template": {"spec": {"containers": [{"image": "i"}]}}}})
        return "" if "get" in arguments else "done"

    platform_backup.stop_writers(kubectl, lambda _: None)
    assert not any("exec" in call or "apply" in call for call in calls)


def test_a_backup_holds_the_platform_while_the_writers_are_stopped(
    deployed: BackupCloud, tmp_path: Path
) -> None:
    held: list[bool] = []
    scale = deployed._kubectl

    def record(arguments: list[str]) -> Any:  # noqa: ANN401
        if "scale" in arguments:
            held.append(_HOLD in deployed.config_maps)
        return scale(arguments)

    deployed._kubectl = record  # type: ignore[method-assign]
    status, lines, _ = _run(deployed, tmp_path, "backup")
    assert status == 0
    # Every stop and start of a writer happened under the hold, which is released.
    assert held
    assert all(held)
    assert _HOLD not in deployed.config_maps
    assert "Released the update hold heartwood-update-hold." in lines


def test_a_hold_of_a_deployment_stops_a_backup_before_the_question(
    deployed: BackupCloud, tmp_path: Path
) -> None:
    deployed.config_maps[_HOLD] = {
        "metadata": {"namespace": _HOLD[0], "name": _HOLD[1], "resourceVersion": "7"},
        "data": {
            "holder": "rollout of 0123",
            "expires_at": (_NOW + timedelta(minutes=5)).isoformat(),
        },
    }
    with pytest.raises(SetupError, match=r"rollout of 0123.*holds the platform"):
        _run(deployed, tmp_path, "backup")
    assert not any("scale" in call for call in deployed.calls)
    assert deployed.api.paths("POST") == []


def test_a_declined_backup_stops_nothing(deployed: BackupCloud, tmp_path: Path) -> None:
    status, lines, _ = _run(deployed, tmp_path, "backup", answer="n")
    assert status == 0
    assert "Stopped; nothing changed." in lines
    assert not any("scale" in call for call in deployed.calls)
    assert deployed.api.paths("POST") == []


@pytest.mark.parametrize(
    ("fault", "message"),
    [
        (lambda cloud: setattr(cloud.api, "backup_state", "FAILED"), "failed"),
        (
            lambda cloud: cloud.api.lacking.add((_SESSIONS, "hw-home-0a1b2c")),
            "holds no volume of heartwood-sessions/hw-home-0a1b2c",
        ),
    ],
)
def test_a_backup_that_failed_or_lacks_a_volume_starts_the_platform_again(
    deployed: BackupCloud,
    tmp_path: Path,
    fault: Any,  # noqa: ANN401
    message: str,
) -> None:
    fault(deployed)
    lines: list[str] = []
    with pytest.raises(SetupError, match=message):
        _run(deployed, tmp_path, "backup", lines=lines)
    assert len(deployed.running_writers()) == len(platform_backup.WRITERS)
    # The platform writes again, so the backup is not exact and is deleted.
    assert set(deployed.api.backups) == {f"{_PLAN}/backups/scheduled-1"}
    assert (
        lines[-2]
        == f"Deleted the backup {_PLAN}/backups/manual-20261217-120005, which is not exact."
    )
    # The hold ends with the failed backup.
    assert lines[-1] == "Released the update hold heartwood-update-hold."


def test_writers_that_do_not_stop_are_started_again(deployed: BackupCloud, tmp_path: Path) -> None:
    deployed.failures["scale statefulset postgresql --replicas=0"] = _fail("unavailable")
    with pytest.raises(SetupError, match="unavailable"):
        _run(deployed, tmp_path, "backup")
    assert deployed.api.paths("POST") == []
    # Every writer that the stop reached runs again; the one it did not reach kept running.
    assert len(deployed.running_writers()) == len(platform_backup.WRITERS)
    assert all(not item["annotations"] for item in deployed.workloads.values())


def test_an_interrupted_backup_starts_the_platform_and_deletes_the_backup(
    deployed: BackupCloud, tmp_path: Path
) -> None:
    deployed.api.interrupt_backup = True
    with pytest.raises(KeyboardInterrupt):
        _run(deployed, tmp_path, "backup")
    assert len(deployed.running_writers()) == len(platform_backup.WRITERS)
    assert set(deployed.api.backups) == {f"{_PLAN}/backups/scheduled-1"}


def test_a_cluster_without_the_platforms_claims_takes_no_backup(
    deployed: BackupCloud, tmp_path: Path
) -> None:
    deployed.claims.clear()
    with pytest.raises(SetupError, match="does not hold the platform's volume claims"):
        _run(deployed, tmp_path, "backup")
    assert deployed.api.paths("POST") == []
    assert len(deployed.running_writers()) == len(platform_backup.WRITERS)


def test_a_backup_needs_an_active_plan_and_a_cluster_with_nodes(
    deployed: BackupCloud, tmp_path: Path
) -> None:
    for pool in deployed.pools.values():
        pool["instances"] = 0
    with pytest.raises(SetupError, match="no ready node"):
        _run(deployed, tmp_path, "backup")
    deployed.api.plans[_PLAN]["deactivated"] = True
    with pytest.raises(SetupError, match="no active backup plan"):
        _run(deployed, tmp_path, "backup")
    del deployed.api.plans[_PLAN]
    with pytest.raises(SetupError, match="no active backup plan"):
        _run(deployed, tmp_path, "backup")
    assert not any("scale" in call for call in deployed.calls)


# Restore.


@pytest.fixture
def lost() -> BackupCloud:
    """A project whose cluster is gone, with the plan and a backup that a removal kept."""
    cloud = BackupCloud()
    cloud.api.add_plan(backupSchedule={"cronSchedule": "17 9 * * *", "paused": True})
    cloud.api.add_backup("final-1")
    return cloud


def _restore(cloud: BackupCloud, tmp_path: Path, backup: str = "final-1") -> tuple[int, list[str]]:
    status, lines, _ = _run(cloud, tmp_path, "deploy", "--backup", "--restore", backup)
    return status, lines


def test_a_restore_brings_the_state_back_before_the_chart_is_installed(
    lost: BackupCloud, tmp_path: Path
) -> None:
    lost.api.backups[f"{_PLAN}/backups/final-1"]["clusterMetadata"]["gkeVersion"] = (
        "1.37.2-gke.1000000"
    )
    lost.master_version = "1.37.5-gke.1200000"
    status, lines = _restore(lost, tmp_path)
    assert status == 0
    # The cluster is created at the minor version of the backup's cluster.
    assert lost.variables["kubernetes_version"] == "1.37"
    order = [
        "plan -input",
        "apply -input",
        "install-prerequisites.sh",
        "check-node-requirements.sh",
        "upgrade --install heartwood-platform",
        "--for=condition=Available",
    ]
    positions = [lost.index(step) for step in order]
    assert positions == sorted(positions)
    assert any("are restored before the chart is installed" in line for line in lines)
    # The namespaces exist before the restore, which precedes the installation.
    assert [item["metadata"]["name"] for item in lost.applied_namespaces] == [_PLATFORM, _SESSIONS]
    posts = [
        (url.removeprefix(_API), body)
        for method, url, body in lost.api.requests
        if method == "POST"
    ]
    (plan_path, plan), (restore_path, restore) = posts
    assert plan_path == f"{_REGION}/restorePlans?restorePlanId={_CLUSTER}"
    assert plan == {
        "backupPlan": _PLAN,
        "cluster": _CLUSTER_PATH,
        "restoreConfig": {
            "volumeDataRestorePolicy": "RESTORE_VOLUME_DATA_FROM_BACKUP",
            "namespacedResourceRestoreMode": "MERGE_SKIP_ON_CONFLICT",
            "selectedNamespaces": {"namespaces": [_PLATFORM, _SESSIONS]},
            "clusterResourceRestoreScope": {"noGroupKinds": True},
        },
    }
    assert restore_path == f"{_RESTORE_PLAN}/restores?restoreId=restore-1"
    assert restore == {"backup": f"{_PLAN}/backups/final-1", "filter": gke_backup.restore_filter()}
    assert set(lost.claims) == _CLAIMS
    # Once the platform is healthy, the restore plan is deleted with its restores.
    assert lost.api.restore_plans == {}
    assert lost.api.paths("DELETE") == [f"{_RESTORE_PLAN}?force=true"]
    # The schedule of the kept plan stays paused through the restore and continues once
    # the platform is healthy, so no scheduled backup is taken of a part of the state.
    patches = [i for i, item in enumerate(lost.api.requests) if item[0] == "PATCH"]
    restore_at = next(i for i, item in enumerate(lost.api.requests) if "/restores?" in item[1])
    assert [lost.api.requests[i][2] for i in patches] == [{"backupSchedule": {"paused": False}}]
    assert restore_at < patches[0]
    assert lost.api.plans[_PLAN]["backupSchedule"]["paused"] is False
    assert lines[-1].startswith("The restore is complete.")
    assert not any(line.startswith("WARNING") for line in lines)
    assert _helm_steps(lost) == ["upgrade"]
    # A later run with --restore finds the platform and refuses.
    with pytest.raises(SetupError, match="already holds the platform"):
        _restore(lost, tmp_path)
    assert _run(lost, tmp_path, "deploy", "--backup")[0] == 0


def _mounted_rendering(mounted: bool = True) -> str:
    """The chart rendered with two projects that mount a dataset version, or without."""
    project: dict[str, Any] = {
        "id": "demo",
        "billingAttributionRef": "grant",
        "policyRef": "policy",
        "interactiveDataset": {
            "id": "cohort",
            "version": "a" * 64,
            "size": 2**40,
            "objects": 9,
            "reader": "mounted-reader",
        },
    }
    if not mounted:
        del project["interactiveDataset"]
    values = json.dumps({"projects": [project, {**project, "id": "other"}]})
    with tempfile.NamedTemporaryFile("w", suffix=".yaml") as file:
        file.write(values)
        file.flush()
        return subprocess.run(
            [*_TEMPLATE, "--values", file.name], check=True, capture_output=True, text=True
        ).stdout


def test_a_restore_records_that_the_backups_cluster_is_gone_before_the_chart(
    lost: BackupCloud, tmp_path: Path
) -> None:
    assert _restore(lost, tmp_path)[0] == 0
    assert lost.restore_record == {
        "apiVersion": "v1",
        "kind": "ConfigMap",
        "metadata": {"name": platform_backup.RESTORE_RECORD, "namespace": _PLATFORM},
        "data": {
            "backup": f"{_PLAN}/backups/final-1",
            "backup_completed_at": "2026-12-17T09:21:40Z",
        },
    }
    assert lost.index("get namespaces") < lost.index("upgrade --install heartwood-platform")


def test_a_restore_into_a_cluster_with_session_namespaces_is_refused(
    lost: BackupCloud, tmp_path: Path
) -> None:
    lost.session_namespaces = ["hw-s-0a1b2c"]
    with pytest.raises(SetupError, match=r"cannot be recorded: .*hw-s-0a1b2c"):
        _restore(lost, tmp_path)
    assert lost.restore_record is None
    assert _helm_steps(lost) == []


def test_the_restore_record_names_the_backup_and_its_completion_in_utc() -> None:
    record = platform_backup.restore_record(
        "manual-1", datetime(2026, 12, 17, 1, 21, 40, tzinfo=timezone(timedelta(hours=-8)))
    )
    assert record["data"] == {"backup": "manual-1", "backup_completed_at": "2026-12-17T09:21:40Z"}
    with pytest.raises(ValueError, match="time zone"):
        platform_backup.restore_record("manual-1", datetime(2026, 12, 17, 9, 21, 40))
    # A repeated run of the same restore finds its record and writes nothing, even after the
    # control service created a session namespace.
    calls: list[tuple[str, ...]] = []

    def kubectl(*arguments: str) -> str:
        calls.append(arguments)
        if "configmap" in arguments:
            return json.dumps(record)
        return json.dumps({"items": [{"metadata": {"name": "hw-s-0a1b2c"}}]})

    platform_backup.record_restore(
        kubectl, "manual-1", datetime(2026, 12, 17, 9, 21, 40, tzinfo=UTC)
    )
    assert len(calls) == 1


def test_a_restore_names_the_projects_that_mount_a_dataset_version(
    lost: BackupCloud, tmp_path: Path
) -> None:
    rendered = _mounted_rendering()
    prefix = f"datasets/cohort/{'a' * 64}/"
    assert gke_deployment._mounted_datasets(rendered) == {"demo": prefix, "other": prefix}
    assert gke_deployment._mounted_datasets(_mounted_rendering(mounted=False)) == {}
    # The settings of the policy writer, as the chart renders them, after the fake's own.
    start = rendered.index("kind: ConfigMap\nmetadata:\n  name: heartwood-bucket-policies")
    lost.rendered += "---\n" + rendered[start:].split("\n---", 1)[0] + "\n"
    status, lines = _restore(lost, tmp_path)
    assert status == 0
    (warning,) = [line for line in lines if line.startswith("WARNING")]
    assert f"demo ({prefix}), other ({prefix})" in warning
    assert "versitygw-root" in warning


@pytest.mark.parametrize(
    ("fields", "reason"),
    [
        ({"state": "FAILED", "stateReason": "snapshot failed"}, "its state is FAILED: snapshot"),
        ({"state": "IN_PROGRESS"}, "its state is IN_PROGRESS"),
        ({"containsSecrets": False}, "it holds no Secrets"),
        ({"containsVolumeData": False}, "it holds no volume data"),
        ({"selectedNamespaces": {"namespaces": [_PLATFORM]}}, "does not cover the namespaces"),
        ({"clusterMetadata": {"anthosVersion": "1.30"}}, "names no GKE version"),
        ({"claims": {(_SESSIONS, "hw-home-0a1b2c")}}, "holds no volume of heartwood-platform/data"),
    ],
)
def test_a_backup_that_cannot_restore_the_platform_stops_the_run_before_any_change(
    lost: BackupCloud, tmp_path: Path, fields: dict[str, Any], reason: str
) -> None:
    name = f"{_PLAN}/backups/final-1"
    if "claims" in fields:
        # A backup of a cluster whose platform was gone holds none of its volumes.
        lost.api.contents[name]["claims"] = fields["claims"]
    else:
        lost.api.backups[name].update(fields)
    with pytest.raises(SetupError, match=reason):
        _restore(lost, tmp_path)
    assert [call.split()[1] for call in lost.commands("tofu")] == ["init"]
    with pytest.raises(SetupError, match="holds no backup missing"):
        _restore(lost, tmp_path, "missing")


def test_a_cluster_below_the_version_of_the_backup_is_refused_before_the_restore(
    lost: BackupCloud, tmp_path: Path
) -> None:
    lost.master_version = "1.35.9-gke.1000000"
    with pytest.raises(SetupError, match="cannot be restored into this cluster"):
        _restore(lost, tmp_path)
    assert lost.api.paths("POST") == []
    assert _helm_steps(lost) == []


def test_a_restore_creates_the_cluster_at_a_minor_version_that_the_channel_offers(
    lost: BackupCloud, tmp_path: Path
) -> None:
    # The release channel no longer offers the minor version of the backup's cluster.
    lost.offered = ["1.38.1-gke.1000000", "1.37.5-gke.1200000"]
    lost.master_version = "1.37.5-gke.1200000"
    assert _restore(lost, tmp_path)[0] == 0
    assert lost.variables["kubernetes_version"] == "1.37"
    # A backup that no offered version can take stops the run before anything changes.
    again = BackupCloud()
    again.api.add_plan(backupSchedule={"cronSchedule": "17 9 * * *", "paused": True})
    again.api.add_backup("final-1")
    again.offered = ["1.40.0-gke.1", "1.35.9-gke.1"]
    with pytest.raises(
        SetupError, match=r"offers no version that can take it, only 1\.40\.0-gke\.1"
    ):
        _restore(again, tmp_path)
    assert [call.split()[1] for call in again.commands("tofu")] == ["init", "output"]


def test_a_repeated_restore_reads_no_offered_versions_once_the_cluster_exists(
    lost: BackupCloud, tmp_path: Path
) -> None:
    lost.interrupt_helm = True
    with pytest.raises(KeyboardInterrupt):
        _restore(lost, tmp_path)
    lost.interrupt_helm = False
    # The release channel no longer offers a version that can take the backup.
    lost.offered = ["1.40.0-gke.1"]
    lost.calls.clear()
    assert _restore(lost, tmp_path)[0] == 0
    assert not any("get-server-config" in call for call in lost.commands("gcloud"))
    assert lost.variables["kubernetes_version"] == "1.36"


def test_a_state_that_holds_only_the_backup_plan_is_restored_into_a_new_cluster(
    lost: BackupCloud, tmp_path: Path
) -> None:
    # An apply that stopped after it took the kept plan into the state left no cluster.
    lost.plan_in_state = True
    lost.offered = ["1.38.1-gke.1000000", "1.37.5-gke.1200000"]
    lost.master_version = "1.37.5-gke.1200000"
    assert _restore(lost, tmp_path)[0] == 0
    # The outputs without a value name no cluster, so the offered versions are read.
    assert any("get-server-config" in call for call in lost.commands("gcloud"))
    assert lost.variables["kubernetes_version"] == "1.37"
    # The render before the question takes the stand-in pod range.
    cloud = BackupCloud()
    cloud.api.add_plan(backupSchedule={"cronSchedule": "17 9 * * *", "paused": True})
    cloud.plan_in_state = True
    assert _run(cloud, tmp_path, "deploy", "--backup")[0] == 0


def test_the_release_channel_is_the_one_of_the_opentofu_configuration() -> None:
    configuration = (gke_deployment.INFRASTRUCTURE / "main.tf").read_text(encoding="utf-8")
    channels = re.findall(r'release_channel \{\s*channel\s*=\s*"([A-Z]+)"', configuration)
    assert channels == [gke_deployment.RELEASE_CHANNEL]


def test_a_cluster_that_holds_the_platform_is_not_restored_into(
    deployed: BackupCloud, tmp_path: Path
) -> None:
    with pytest.raises(SetupError, match="already holds the platform or volume claims"):
        _restore(deployed, tmp_path, "scheduled-1")
    # Claims without a release count as well.
    deployed.release = []
    with pytest.raises(SetupError, match="already holds the platform or volume claims"):
        _restore(deployed, tmp_path, "scheduled-1")
    assert deployed.api.paths("POST") == []


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        (
            lambda state: state["realm"]["metadata"]["labels"].update(
                {"helm.sh/chart": "heartwood-platform-0.6.0"}
            ),
            "taken from the chart heartwood-platform-0.6.0",
        ),
        (
            lambda state: state["secrets"]["postgresql"]["metadata"]["annotations"].update(
                {"heartwood.platform/postgresql-image": "registry.example.test/postgres:17"}
            ),
            "heartwood.platform/postgresql-image as registry.example.test/postgres:17",
        ),
        (
            lambda state: state["secrets"]["heartwood-researcher-ids"]["metadata"][
                "annotations"
            ].update(
                {"heartwood.platform/issuer": "https://id.other.example.test/realms/heartwood"}
            ),
            "heartwood.platform/issuer as https://id.other.example.test",
        ),
    ],
)
def test_restored_state_of_another_chart_image_or_issuer_is_not_installed_over(
    lost: BackupCloud,
    tmp_path: Path,
    change: Any,  # noqa: ANN401
    reason: str,
) -> None:
    change(lost.api.contents[f"{_PLAN}/backups/final-1"])
    with pytest.raises(SetupError, match=reason):
        _restore(lost, tmp_path)
    assert _helm_steps(lost) == []


def test_an_interrupted_first_install_of_a_restore_is_never_uninstalled(
    lost: BackupCloud, tmp_path: Path
) -> None:
    lost.interrupt_helm = True
    with pytest.raises(KeyboardInterrupt):
        _restore(lost, tmp_path)
    assert lost.release[-1]["status"] == "pending-install"
    lost.interrupt_helm = False
    lost.calls.clear()
    lost.api.requests.clear()
    status, lines = _restore(lost, tmp_path)
    assert status == 0
    # Helm's records of the unfinished release are deleted; nothing is uninstalled or
    # rolled back, and the state that is still complete is not restored again.
    assert _helm_steps(lost) == ["upgrade"]
    assert lost.index("delete secrets") < lost.index("upgrade --install")
    assert any("its records are deleted" in line for line in lines)
    assert lost.api.paths("POST") == []
    assert lost.api.restore_plans == {}
    assert lost.release[-1]["status"] == "deployed"


def test_a_backup_named_with_a_leading_digit_is_restored(lost: BackupCloud, tmp_path: Path) -> None:
    lost.api.add_backup("20261217-091700")
    assert _restore(lost, tmp_path, "20261217-091700")[0] == 0
    assert [path for path in lost.api.paths("POST") if "/restores?" in path] == [
        f"{_RESTORE_PLAN}/restores?restoreId=restore-1"
    ]


def test_a_repeated_restore_brings_back_what_is_missing(lost: BackupCloud, tmp_path: Path) -> None:
    lost.interrupt_helm = True
    with pytest.raises(KeyboardInterrupt):
        _restore(lost, tmp_path)
    lost.interrupt_helm = False
    del lost.claims[(_SESSIONS, "hw-home-0a1b2c")]
    del lost.secrets["heartwood-actor-key"]
    lost.api.requests.clear()
    assert _restore(lost, tmp_path)[0] == 0
    assert lost.api.paths("POST") == [f"{_RESTORE_PLAN}/restores?restoreId=restore-2"]
    assert set(lost.claims) == _CLAIMS
    assert "heartwood-actor-key" in lost.secrets


def test_a_restore_in_progress_is_waited_for_and_not_repeated(
    lost: BackupCloud, tmp_path: Path
) -> None:
    lost.interrupt_helm = True
    with pytest.raises(KeyboardInterrupt):
        _restore(lost, tmp_path)
    lost.interrupt_helm = False
    # The earlier run stopped while its restore was still in progress.
    (restore,) = lost.api.restores.values()
    restore["state"] = "IN_PROGRESS"
    lost.api.restore_reads = 3
    lost.api.requests.clear()
    assert _restore(lost, tmp_path)[0] == 0
    assert lost.api.paths("POST") == []


def test_a_restore_in_progress_that_fails_is_counted_and_followed_by_the_next(
    lost: BackupCloud, tmp_path: Path
) -> None:
    lost.interrupt_helm = True
    with pytest.raises(KeyboardInterrupt):
        _restore(lost, tmp_path)
    lost.interrupt_helm = False
    (restore,) = lost.api.restores.values()
    restore["state"] = "IN_PROGRESS"
    lost.api.restore_reads = 2
    lost.api.restore_ends = "FAILED"
    lost.api.requests.clear()
    status, lines = _restore(lost, tmp_path)
    assert status == 0
    assert (
        f"The restore {_RESTORE_PLAN}/restores/restore-1 failed: the volume restore timed out"
        in lines
    )
    assert lost.api.paths("POST") == [f"{_RESTORE_PLAN}/restores?restoreId=restore-2"]


def test_claims_that_are_bound_a_moment_later_cost_no_further_restore(
    lost: BackupCloud, tmp_path: Path
) -> None:
    checks: list[int] = []
    restore = lost.api._post

    def late(path: str, parameters: dict[str, str], body: dict[str, Any]) -> Any:  # noqa: ANN401
        answer = restore(path, parameters, body)
        if path.endswith("/restores"):
            lost.claims[(_SESSIONS, "hw-home-0a1b2c")] = "Pending"
        return answer

    claims = lost._kubectl

    def binding(arguments: list[str]) -> Any:  # noqa: ANN401
        if "persistentvolumeclaims" in arguments and f"--namespace={_SESSIONS}" in arguments:
            checks.append(1)
            if len(checks) == 3:
                lost.claims[(_SESSIONS, "hw-home-0a1b2c")] = "Bound"
        return claims(arguments)

    lost.api._post = late  # type: ignore[method-assign]
    lost._kubectl = binding  # type: ignore[method-assign]
    assert _restore(lost, tmp_path)[0] == 0
    assert len(lost.api.restores) == 0
    assert len([path for path in lost.api.paths("POST") if "/restores?" in path]) == 1


def test_a_run_without_the_restore_option_does_not_uninstall_an_unfinished_restore(
    lost: BackupCloud, tmp_path: Path
) -> None:
    lost.interrupt_helm = True
    with pytest.raises(KeyboardInterrupt):
        _restore(lost, tmp_path)
    lost.interrupt_helm = False
    lost.calls.clear()
    with pytest.raises(SetupError, match="A restore into this cluster is unfinished"):
        _run(lost, tmp_path, "deploy", "--backup")
    assert _helm_steps(lost) == []
    assert set(lost.claims) == _CLAIMS


def test_a_run_without_the_restore_option_does_not_install_over_a_part_of_the_state(
    lost: BackupCloud, tmp_path: Path
) -> None:
    # The restoring run stopped while its restore brought the state back; no release exists.
    lost.api.restore_outcomes = ["FAILED"]
    with pytest.raises(SetupError, match="the agent is not ready"):
        _restore(lost, tmp_path)
    assert lost.release == []
    lost.calls.clear()
    with pytest.raises(SetupError, match="A restore into this cluster is unfinished"):
        _run(lost, tmp_path, "deploy", "--backup")
    assert _helm_steps(lost) == []
    assert lost.api.plans[_PLAN]["backupSchedule"]["paused"] is True
    # The restoring run continues.
    assert _restore(lost, tmp_path)[0] == 0


def test_a_restore_pauses_a_schedule_that_runs(lost: BackupCloud, tmp_path: Path) -> None:
    lost.api.plans[_PLAN]["backupSchedule"]["paused"] = False
    lost.interrupt_helm = True
    with pytest.raises(KeyboardInterrupt):
        _restore(lost, tmp_path)
    # Paused before the restore plan and the restore exist, and until the platform runs.
    first = next(item[0] for item in lost.api.requests if item[0] in ("PATCH", "POST"))
    assert first == "PATCH"
    assert lost.api.plans[_PLAN]["backupSchedule"]["paused"] is True
    lost.interrupt_helm = False
    assert _restore(lost, tmp_path)[0] == 0
    assert lost.api.plans[_PLAN]["backupSchedule"]["paused"] is False


def test_a_release_that_is_being_uninstalled_stops_a_restore(
    lost: BackupCloud, tmp_path: Path
) -> None:
    lost.interrupt_helm = True
    with pytest.raises(KeyboardInterrupt):
        _restore(lost, tmp_path)
    lost.interrupt_helm = False
    lost.release[-1]["status"] = "uninstalling"
    with pytest.raises(SetupError, match="is being uninstalled"):
        _restore(lost, tmp_path)
    assert "uninstall" not in _helm_steps(lost)


@pytest.mark.parametrize("extra", [("--restore", "final-1"), ()])
def test_a_restore_that_was_installed_is_only_finished(
    lost: BackupCloud, tmp_path: Path, extra: tuple[str, ...]
) -> None:
    assert _restore(lost, tmp_path)[0] == 0
    # The run stopped before it deleted the restore plan, and a researcher deleted a
    # session since.
    lost.api.restore_plans[_RESTORE_PLAN] = {"name": _RESTORE_PLAN}
    lost.api.restores[f"{_RESTORE_PLAN}/restores/restore-1"] = {
        "name": f"{_RESTORE_PLAN}/restores/restore-1",
        "backup": f"{_PLAN}/backups/final-1",
        "state": "SUCCEEDED",
    }
    del lost.claims[(_SESSIONS, "hw-home-0a1b2c")]
    lost.api.requests.clear()
    # A run with or without the option finds the release deployed, restores nothing
    # again and deletes the restore plan.
    assert _run(lost, tmp_path, "deploy", "--backup", *extra)[0] == 0
    assert lost.api.paths("POST") == []
    assert (_SESSIONS, "hw-home-0a1b2c") not in lost.claims
    assert lost.api.restore_plans == {}


def test_failed_restores_are_repeated_up_to_a_limit(lost: BackupCloud, tmp_path: Path) -> None:
    lost.api.restore_outcomes = ["FAILED", "FAILED", "FAILED"]
    for attempt in (1, 2, 3):
        with pytest.raises(SetupError, match="failed: the agent is not ready"):
            _restore(lost, tmp_path)
        assert len(lost.api.restores) == attempt
    with pytest.raises(SetupError, match="After 3 restores"):
        _restore(lost, tmp_path)
    assert len(lost.api.restores) == 3
    assert _helm_steps(lost) == []


def test_a_restore_plan_of_another_backup_stops_the_restore(
    lost: BackupCloud, tmp_path: Path
) -> None:
    lost.api.add_backup("final-2")
    lost.api.restore_outcomes = ["FAILED"]
    with pytest.raises(SetupError):
        _restore(lost, tmp_path)
    with pytest.raises(SetupError, match=r"holds a restore of .*final-1"):
        _restore(lost, tmp_path, "final-2")


# Remove, suspend and resume.


def test_a_removal_with_backups_needs_one_of_the_two_options(
    deployed: BackupCloud, tmp_path: Path
) -> None:
    status, lines, prompt = _run(deployed, tmp_path, "remove")
    assert status == 1
    assert prompt.questions == []
    assert any("Give --keep-backups" in line and "--delete-backups" in line for line in lines)
    assert lines[-1] == "Stopped; nothing changed."
    assert deployed.applied
    assert deployed.api.paths("DELETE") == deployed.api.paths("PATCH") == []
    assert not any("uninstall" in call for call in deployed.commands("helm"))


def test_a_removal_deletes_the_backups_and_the_plan_on_request(
    deployed: BackupCloud, tmp_path: Path
) -> None:
    deployed.api.add_backup("scheduled-2")
    status, lines, prompt = _run(deployed, tmp_path, "remove", "--delete-backups")
    assert status == 0
    assert len(prompt.questions) == 1
    assert any("also deletes the backup plan" in line and "2 backups" in line for line in lines)
    # The schedule is paused first, the backups go before the plan, and all before the cluster.
    # The pause can be undone, unlike a deactivation.
    assert deployed.api.paths("PATCH") == [f"{_PLAN}?updateMask=backupSchedule.paused"]
    assert deployed.api.paths("DELETE") == [
        f"{_PLAN}/backups/scheduled-1?force=true",
        f"{_PLAN}/backups/scheduled-2?force=true",
        _PLAN,
    ]
    assert not deployed.api.plans
    assert not deployed.api.backups
    assert lines[-2:] == [
        "No backup plan or backup of the deployment is left.",
        "No cluster, VM, disk, address or load balancer forwarding rule of the deployment is left.",
    ]


def test_a_backup_under_a_delete_lock_stops_the_removal_before_it_deletes(
    deployed: BackupCloud, tmp_path: Path
) -> None:
    deployed.api.backups[f"{_PLAN}/backups/scheduled-1"]["deleteLockExpireTime"] = (
        "2026-12-24T09:17:00Z"
    )
    with pytest.raises(SetupError, match=r"under a delete lock .* until 2026-12-24T09:17:00Z"):
        _run(deployed, tmp_path, "remove", "--delete-backups")
    assert deployed.api.paths("DELETE") == deployed.api.paths("PATCH") == []
    assert not any("uninstall" in call for call in deployed.commands("helm"))
    assert deployed.applied


def test_a_removal_keeps_the_backups_after_a_final_backup(
    deployed: BackupCloud, tmp_path: Path
) -> None:
    status, lines, _ = _run(deployed, tmp_path, "remove", "--keep-backups")
    assert status == 0
    final = f"{_PLAN}/backups/final-20261217-120005"
    assert set(deployed.api.backups) == {f"{_PLAN}/backups/scheduled-1", final}
    assert deployed.api.contents[final]["claims"] == _CLAIMS
    # The platform stays stopped for the removal, the schedule is paused, and the plan
    # leaves the state before the destruction.
    assert deployed.running_writers() == []
    assert deployed.api.plans[_PLAN]["backupSchedule"]["paused"] is True
    assert "deactivated" not in deployed.api.plans[_PLAN]
    order = ["scale statefulset postgresql", "state rm", "uninstall heartwood-platform", "destroy"]
    positions = [deployed.index(step) for step in order]
    assert positions == sorted(positions)
    assert any("a final backup is taken" in line for line in lines)
    text = "\n".join(lines)
    assert f"Kept: the backup plan {_PLAN} with 2 backup(s)." in text
    assert "final-20261217-120005: SUCCEEDED, 1.00 GiB, deleted after 2027-01-16T09:17:00Z" in text
    assert "Total: 0.0248 USD per hour, 17.84 USD per 30 days." in text
    assert "run remove --delete-backups" in lines[-1]
    # The kept plan can be deleted later, when the cluster is gone.
    deployed.api.requests.clear()
    status, lines, _ = _run(deployed, tmp_path, "remove", "--delete-backups")
    assert status == 0
    assert not deployed.api.plans
    assert "No backup plan or backup of the deployment is left." in lines


def test_a_removal_holds_the_platform_through_its_final_backup_and_the_uninstallation(
    deployed: BackupCloud, tmp_path: Path
) -> None:
    held: list[bool] = []
    holders: list[str] = []
    kubectl, helm = deployed._kubectl, deployed._helm

    def record_scale(arguments: list[str]) -> Any:  # noqa: ANN401
        if "scale" in arguments:
            held.append(_HOLD in deployed.config_maps)
            if _HOLD in deployed.config_maps:
                holders.append(deployed.config_maps[_HOLD]["data"]["holder"])
        return kubectl(arguments)

    def record_uninstall(arguments: list[str]) -> Any:  # noqa: ANN401
        if "uninstall" in arguments:
            held.append(_HOLD in deployed.config_maps)
        return helm(arguments)

    deployed._kubectl = record_scale  # type: ignore[method-assign]
    deployed._helm = record_uninstall  # type: ignore[method-assign]
    status, lines, _ = _run(deployed, tmp_path, "remove", "--keep-backups")
    assert status == 0
    # The writers stop for the final backup and the release is uninstalled under the hold.
    assert held
    assert all(held)
    assert {holder.split(",")[0] for holder in holders} == {"remove"}
    assert any(line.startswith("Took the update hold") for line in lines)
    assert deployed.index("create --filename") < deployed.index("scale statefulset postgresql")


def test_a_deployment_starts_stopped_writers_before_it_releases_the_hold(
    deployed: BackupCloud, tmp_path: Path
) -> None:
    context = f"gke_{_PROJECT}_{_LOCATION}_{_CLUSTER}"

    def kubectl(*arguments: str) -> str:
        return str(deployed(["kubectl", "--context", context, *arguments]).stdout)

    platform_backup.stop_writers(kubectl, lambda _: None)
    deployed.calls.clear()
    status, lines, _ = _run(deployed, tmp_path, "deploy", "--backup")
    assert status == 0
    started = min(i for i, call in enumerate(deployed.calls) if "--replicas=1" in call)
    released = deployed.index("--raw=/api/v1/namespaces/heartwood-platform/configmaps/")
    assert deployed.index("create --filename") < started < released
    assert len(deployed.running_writers()) == len(platform_backup.WRITERS)
    assert any(line.startswith("The platform is healthy.") for line in lines)


def _stop_writers(cloud: BackupCloud) -> None:
    """Stop the writers as a backup whose machine stopped before it started them left them."""
    context = f"gke_{_PROJECT}_{_LOCATION}_{_CLUSTER}"

    def kubectl(*arguments: str) -> str:
        return str(cloud(["kubectl", "--context", context, *arguments]).stdout)

    platform_backup.stop_writers(kubectl, lambda _: None)
    assert cloud.running_writers() == []


def test_a_resumption_starts_stopped_writers_under_its_hold(
    deployed: BackupCloud, tmp_path: Path
) -> None:
    _stop_writers(deployed)
    held: list[bool] = []
    kubectl = deployed._kubectl

    def record(arguments: list[str]) -> Any:  # noqa: ANN401
        if "scale" in arguments:
            held.append(_HOLD in deployed.config_maps)
        return kubectl(arguments)

    deployed._kubectl = record  # type: ignore[method-assign]
    status, _, _ = _run(deployed, tmp_path, "resume")
    assert status == 0
    assert held
    assert all(held)
    assert len(deployed.running_writers()) == len(platform_backup.WRITERS)
    assert _HOLD not in deployed.config_maps


def test_a_resumption_without_an_installed_release_starts_no_writer_without_a_hold(
    deployed: BackupCloud, tmp_path: Path
) -> None:
    _stop_writers(deployed)
    # A removal stopped the writers for its final backup and was interrupted.
    deployed.release[-1]["status"] = "uninstalling"
    _run(deployed, tmp_path, "resume")
    assert deployed.running_writers() == []
    assert _HOLD not in deployed.config_maps


def test_a_deployment_without_an_installed_release_starts_no_writer_without_a_hold(
    deployed: BackupCloud, tmp_path: Path
) -> None:
    _stop_writers(deployed)
    deployed.release[-1]["status"] = "uninstalling"
    deployed.calls.clear()
    assert _run(deployed, tmp_path, "deploy", "--backup")[0] == 0
    assert not any("scale" in call for call in deployed.calls)
    assert not any("create --filename" in " ".join(call) for call in deployed.calls)


def test_a_backup_that_holds_the_platform_during_a_resumption_keeps_its_writers_stopped(
    deployed: BackupCloud, tmp_path: Path
) -> None:
    _stop_writers(deployed)
    kubectl = deployed._kubectl

    def backup_meanwhile(arguments: list[str]) -> Any:  # noqa: ANN401
        if arguments[2:4] == ["get", "nodes"]:
            # A backup takes the hold after the resumption checked for one.
            deployed.config_maps[_HOLD] = {
                "metadata": {"namespace": _HOLD[0], "name": _HOLD[1], "resourceVersion": "7"},
                "data": {
                    "holder": "backup, started 2026-12-17T12:00:00+00:00",
                    "expires_at": (_NOW + timedelta(minutes=5)).isoformat(),
                    "drain": "false",
                },
            }
        return kubectl(arguments)

    deployed._kubectl = backup_meanwhile  # type: ignore[method-assign]
    with pytest.raises(SetupError, match=r"backup, started .* holds the platform"):
        _run(deployed, tmp_path, "resume")
    assert deployed.running_writers() == []


def test_a_repeated_removal_takes_no_backup_of_a_cluster_without_the_platform(
    deployed: BackupCloud, tmp_path: Path
) -> None:
    # The first run took its final backup and deleted the namespaces, and the destruction
    # of the infrastructure failed.
    deployed.failures["destroy"] = _fail("quota", 1)
    with pytest.raises(SetupError):
        _run(deployed, tmp_path, "remove", "--keep-backups")
    del deployed.failures["destroy"]
    # The claims of the deleted namespaces are still listed while they terminate.
    deployed.terminating = True
    kept = set(deployed.api.backups)
    assert len(kept) == 2
    deployed.calls.clear()
    status, lines, _ = _run(deployed, tmp_path, "remove", "--keep-backups")
    assert status == 0
    assert set(deployed.api.backups) == kept
    assert any("no final backup is taken" in line for line in lines)
    assert not any("scale" in call for call in deployed.calls)


def test_a_removal_interrupted_in_the_uninstallation_takes_no_second_final_backup(
    deployed: BackupCloud, tmp_path: Path
) -> None:
    deployed.interrupt_uninstall = True
    with pytest.raises(KeyboardInterrupt):
        _run(deployed, tmp_path, "remove", "--keep-backups")
    deployed.interrupt_uninstall = False
    kept = set(deployed.api.backups)
    assert kept == {f"{_PLAN}/backups/scheduled-1", f"{_PLAN}/backups/final-20261217-120005"}
    # The release is being uninstalled and the home claims and the chart's Secrets are
    # gone, so a backup now would not restore the platform.
    deployed.api.requests.clear()
    status, lines, _ = _run(deployed, tmp_path, "remove", "--keep-backups")
    assert status == 0
    assert any("no final backup is taken" in line for line in lines)
    assert not any("/backups?" in path for path in deployed.api.paths("POST"))
    assert set(deployed.api.backups) == kept
    assert deployed.release == []


@pytest.mark.parametrize(
    "lack",
    [
        lambda cloud: cloud.release[-1].update(status="uninstalling"),
        lambda cloud: cloud.secrets.pop("postgresql"),
        lambda cloud: cloud.secrets.pop("heartwood-actor-key"),
        lambda cloud: setattr(cloud, "realm", None),
    ],
    ids=["release-uninstalling", "recorded-secret", "required-secret", "realm-file"],
)
def test_a_final_backup_needs_the_deployed_release_its_secrets_and_the_realm_file(
    deployed: BackupCloud,
    tmp_path: Path,
    lack: Any,  # noqa: ANN401
) -> None:
    lack(deployed)
    status, lines, _ = _run(deployed, tmp_path, "remove", "--keep-backups")
    assert status == 0
    assert any("no final backup is taken" in line for line in lines)
    assert not any("/backups?" in path for path in deployed.api.paths("POST"))
    assert set(deployed.api.backups) == {f"{_PLAN}/backups/scheduled-1"}


def test_a_removal_of_a_cluster_without_nodes_keeps_the_backups_without_a_final_one(
    deployed: BackupCloud, tmp_path: Path
) -> None:
    for pool in deployed.pools.values():
        pool["instances"] = 0
    status, lines, _ = _run(deployed, tmp_path, "remove", "--keep-backups")
    assert status == 0
    assert set(deployed.api.backups) == {f"{_PLAN}/backups/scheduled-1"}
    assert any("no final backup is taken" in line for line in lines)
    assert not any("scale" in call for call in deployed.calls)
    # Without any backup, nothing would be kept.
    again = BackupCloud()
    assert _run(again, tmp_path, "deploy", "--backup")[0] == 0
    for pool in again.pools.values():
        pool["instances"] = 0
    status, lines, prompt = _run(again, tmp_path, "remove", "--keep-backups")
    assert (status, prompt.questions) == (1, [])
    assert "holds no backup and the cluster cannot take one" in lines[-2]
    assert again.applied


def test_keeping_backups_needs_a_backup_plan(tmp_path: Path) -> None:
    cloud = BackupCloud()
    assert _run(cloud, tmp_path, "deploy")[0] == 0
    status, lines, prompt = _run(cloud, tmp_path, "remove", "--keep-backups")
    assert (status, prompt.questions) == (1, [])
    assert "--keep-backups would keep nothing" in lines[-2]
    assert cloud.applied
    # Without a plan, a removal needs no option.
    assert _run(cloud, tmp_path, "remove")[0] == 0


def test_a_plan_without_backups_is_deleted_with_the_deployment(tmp_path: Path) -> None:
    cloud = BackupCloud()
    assert _run(cloud, tmp_path, "deploy", "--backup")[0] == 0
    status, lines, _ = _run(cloud, tmp_path, "remove")
    assert status == 0
    assert not cloud.api.plans
    assert "No backup plan or backup of the deployment is left." in lines


def test_a_removal_without_an_option_keeps_a_backup_that_the_schedule_took_meanwhile(
    tmp_path: Path,
) -> None:
    cloud = BackupCloud()
    assert _run(cloud, tmp_path, "deploy", "--backup")[0] == 0
    cloud.install()
    cloud.api.backup_before_pause = True
    with pytest.raises(SetupError, match="holds backups that its schedule took meanwhile"):
        _run(cloud, tmp_path, "remove")
    assert set(cloud.api.backups) == {f"{_PLAN}/backups/scheduled-2"}
    assert cloud.api.plans[_PLAN]["backupSchedule"]["paused"] is True
    assert cloud.applied
    assert not any("uninstall" in call for call in cloud.commands("helm"))
    # The removal is given one of the two options now.
    cloud.api.backup_before_pause = False
    assert _run(cloud, tmp_path, "remove")[0] == 1
    assert _run(cloud, tmp_path, "remove", "--delete-backups")[0] == 0
    assert not cloud.api.plans


def test_a_plan_that_is_left_fails_the_removal_and_is_named(
    deployed: BackupCloud, tmp_path: Path
) -> None:
    deployed.api.plan_stays = True
    status, lines, _ = _run(deployed, tmp_path, "remove", "--delete-backups")
    assert status == 1
    assert f"  Backup plan {_PLAN}" in lines
    assert "No backup plan or backup of the deployment is left." not in lines


def test_a_removal_deletes_the_records_of_an_unfinished_restore(
    lost: BackupCloud, tmp_path: Path
) -> None:
    lost.interrupt_helm = True
    with pytest.raises(KeyboardInterrupt):
        _restore(lost, tmp_path)
    assert _RESTORE_PLAN in lost.api.restore_plans
    lost.api.requests.clear()
    assert _run(lost, tmp_path, "remove", "--delete-backups")[0] == 0
    assert lost.api.paths("DELETE")[0] == f"{_RESTORE_PLAN}?force=true"
    assert not lost.api.restore_plans
    assert not lost.api.plans


def test_a_suspension_pauses_the_schedule_and_a_resumption_continues_it(
    deployed: BackupCloud, tmp_path: Path
) -> None:
    assert _run(deployed, tmp_path, "suspend")[0] == 0
    assert deployed.api.plans[_PLAN]["backupSchedule"]["paused"] is True
    assert _run(deployed, tmp_path, "resume")[0] == 0
    assert deployed.api.plans[_PLAN]["backupSchedule"]["paused"] is False
    assert deployed.api.paths("PATCH") == [f"{_PLAN}?updateMask=backupSchedule.paused"] * 2
    # A suspension that finds no node pauses a schedule that runs as well.
    assert _run(deployed, tmp_path, "suspend")[0] == 0
    deployed.api.plans[_PLAN]["backupSchedule"]["paused"] = False
    status, lines, prompt = _run(deployed, tmp_path, "suspend")
    assert (status, prompt.questions) == (0, [])
    assert "Every node pool is without autoscaling and its instance groups at zero." in lines
    assert f"The schedule of the backup plan {_PLAN} is paused; resume continues it." in lines
    assert deployed.api.plans[_PLAN]["backupSchedule"]["paused"] is True


def test_main_reports_a_refused_restore(
    lost: BackupCloud, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    images = tmp_path / "images.yaml"
    images.write_text("images: {}\n")
    argv = ["deploy", "--project", _PROJECT, "--images", str(images), "--backup", "--yes"]
    other = f"{_REGION}/backupPlans/other/backups/final-1"
    status = gke_deployment.main(
        [*argv, "--restore", other], run=lost, stream=lost, api=lost.api, sleep=lambda _: None
    )
    assert status == 1
    assert "is not a backup of the deployment's plan" in capsys.readouterr().err


def test_the_journal_check_reads_the_last_worker_attempt_of_each_journal(tmp_path: Path) -> None:
    sessions = tmp_path / "state" / "4f0c3a5e-0000-4000-8000-000000000001" / "sessions"

    def journal(name: str, phases: list[str], *, pending: bool = False) -> None:
        directory = sessions / name
        directory.mkdir(parents=True)
        events = [{"kind": "user_message.recorded", "payload": {"text": "phase revoked"}}]
        events += [{"kind": "worker_attempt.recorded", "payload": {"phase": p}} for p in phases]
        lines = "".join(json.dumps(event) + "\n" for event in events)
        (directory / "events.jsonl").write_text(lines)
        if pending:
            (directory / ".pending-commit.json").write_text("{}")

    journal("revoked", ["prepared", "active", "fenced", "revoked"])
    journal("fenced", ["prepared", "active", "revoked", "prepared", "active", "fenced"])
    journal("local", [])
    journal("pending", ["prepared", "active", "fenced", "revoked"], pending=True)
    (sessions / "empty").mkdir()
    output = subprocess.run(
        [sys.executable, "-I", "-c", platform_backup.JOURNAL_PHASES, str(tmp_path)],
        capture_output=True,
        check=True,
        text=True,
    ).stdout
    found = json.loads(output)
    project = "4f0c3a5e-0000-4000-8000-000000000001"
    assert found == {
        f"{project}/revoked": {"phase": "revoked", "pending": False},
        f"{project}/fenced": {"phase": "fenced", "pending": False},
        f"{project}/local": {"phase": None, "pending": False},
        f"{project}/pending": {"phase": "revoked", "pending": True},
    }
    assert platform_backup._unrevoked("hw-home-s", found) == [
        f"session s, conversation {project}/fenced: its worker is fenced",
        f"session s, conversation {project}/pending: an append is unfinished",
    ]
    # A volume without state, as of a gateway that never started, has no journal.
    empty = tmp_path / "none"
    empty.mkdir()
    command = [sys.executable, "-I", "-c", platform_backup.JOURNAL_PHASES, str(empty)]
    assert json.loads(subprocess.run(command, capture_output=True, check=True).stdout) == {}
