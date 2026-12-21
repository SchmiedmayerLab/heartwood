# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""Tests of the GKE project setup and cost check against a fake gcloud and REST layer."""

from __future__ import annotations

import copy
import hashlib
import importlib
import io
import json
import os
import sys
import urllib.error
from collections.abc import Callable
from datetime import UTC, datetime
from email.message import Message
from pathlib import Path
from typing import Any

import pytest

gke_project = importlib.import_module("gke_project")

_TOOLS = Path(__file__).resolve().parents[2] / "tools"
_PROJECT = "synthetic-project"
_NUMBER = "123456789012"
_ACCOUNT = "operator@example.org"
_CALLER = f"user:{_ACCOUNT}"
_SUFFIX = f"@{_PROJECT}.iam.gserviceaccount.com"
_OPERATOR_EMAIL = f"heartwood-operator{_SUFFIX}"
_OPERATOR = f"serviceAccount:{_OPERATOR_EMAIL}"
_LIMIT_EMAIL = f"heartwood-spend-limit{_SUFFIX}"
_AGENT = f"serviceAccount:service-{_NUMBER}@gcp-sa-pubsub.iam.gserviceaccount.com"
_TOKEN = "synthetic-access-token"
_BILLING = "billingAccounts/000000-000000-000000"


def _flag(arguments: list[str], name: str) -> str:
    prefix = f"--{name}="
    return next(item.removeprefix(prefix) for item in arguments if item.startswith(prefix))


def _condition(arguments: list[str]) -> dict[str, str] | None:
    """Parse --condition as gcloud does, with an optional ^DELIMITER^ prefix."""
    value = _flag(arguments, "condition")
    if value == "None":
        return None
    delimiter = ","
    if value.startswith("^"):
        delimiter, _, value = value[1:].partition("^")
    return dict(item.split("=", 1) for item in value.split(delimiter))


class FakeProject:
    """A project as gcloud and the REST APIs present it, with a record of every write."""

    def __init__(self, roles: tuple[str, ...] = ("roles/editor",)) -> None:
        self.enabled = {"serviceusage.googleapis.com", "storage.googleapis.com"}
        self.policy: dict[str, Any] | None = {
            "bindings": [
                {"role": role, "members": [_CALLER]}
                for role in (*roles, "roles/resourcemanager.projectIamAdmin")
            ]
        }
        self.impersonated = ""
        # The node service account of a deployed cluster, which OpenTofu creates.
        self.accounts: set[str] = {f"heartwood-reference-nodes{_SUFFIX}"}
        self.account_policies: dict[str, dict[str, Any]] = {}
        self.bucket: dict[str, Any] | None = None
        self.topics: set[str] = set()
        self.function: dict[str, Any] | None = None
        self.keys: list[str] = []
        self.channels: list[dict[str, Any]] = []
        self.budgets: list[dict[str, Any]] = [
            {"name": f"{_BILLING}/budgets/other", "displayName": "other", "etag": "1"}
        ]
        self.page_size = 50
        self.instances: list[dict[str, Any]] = []
        self.clusters: list[dict[str, Any]] = []
        self.calls: list[list[str]] = []
        self.writes: list[tuple[str, ...]] = []
        self.sleeps: list[float] = []
        # The seconds that passed in the run: its pauses and the time its commands took.
        self.time = 0.0
        self.plain_keys: list[Path] = []
        self.deploy_failures = 0
        # The seconds that one deployment takes.
        self.deploy_seconds = 0
        self.budget_failures = 0
        self.channel_fails = False
        # The number of 403 answers of the monitoring and billing budget APIs before they
        # accept requests, as after the run enabled them.
        self.channel_refusals = 0
        self.budget_refusals = 0
        self.encryption_fails = False
        self.key_delete_fails = False
        self.overrides: dict[str, Any] = {}
        self.zones: dict[str, dict[str, Any]] = {"heartwood": {"etag": "BwZ1", "bindings": []}}
        self.zone_metadata: dict[str, dict[str, Any]] = {}
        self.secret_metadata: dict[str, dict[str, Any]] = {}
        self.metadata_denied = False
        self.zone_conflicts = 0
        self.requests: list[tuple[str, str, dict[str, Any] | None]] = []
        # Deployments and the qualification from GitHub: the pool, its providers and the
        # custom roles by name, the deployment function with its deployed files, the
        # access policy of its service, and the qualification's repository with its
        # cleanup policies and access policy.
        self.pool: dict[str, Any] | None = None
        self.providers: dict[str, dict[str, Any]] = {}
        self.roles: dict[str, dict[str, Any]] = {}
        self.registry: dict[str, Any] | None = None
        self.registry_policy: dict[str, Any] = {"etag": "ACAB", "bindings": []}
        self.deployment_function: dict[str, Any] | None = None
        self.deployment_files: dict[str, bytes] = {}
        self.deployment_arguments: list[str] = []
        self.invokers: list[str] = []
        self.deployment_failures = 0
        # Refusals of the pool's creation while a new grant to the caller is not applied yet.
        self.pool_refusals = 0

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.time += seconds

    def clock(self) -> float:
        return self.time

    @property
    def provider(self) -> dict[str, Any] | None:
        return self.providers.get("heartwood")

    @property
    def role(self) -> dict[str, Any] | None:
        return self.roles.get("heartwoodDeploymentFunction")

    # gcloud and openssl

    def __call__(self, arguments: list[str]) -> Any:  # noqa: ANN401
        self.calls.append(arguments)
        if arguments[0] == "openssl":
            return self._openssl(arguments)
        assert arguments[0] == "gcloud"
        command = " ".join(arguments[1:4])
        for prefix, result in self.overrides.items():
            if command.startswith(prefix):
                return result
        for prefix, handler in self._handlers().items():
            if command.startswith(prefix):
                return handler(arguments[1:])
        raise AssertionError(f"unexpected command {arguments}")

    def _handlers(self) -> dict[str, Any]:
        return {
            "config get auth/impersonate_service_account": lambda _: self._ok(self.impersonated),
            "auth list": lambda _: self._ok(_ACCOUNT + "\n"),
            "auth print-access-token": lambda _: self._ok(_TOKEN + "\n"),
            "projects describe": lambda _: self._json(
                {"name": "Synthetic", "projectNumber": _NUMBER}
            ),
            "billing projects describe": lambda _: self._json(
                {"billingAccountName": _BILLING, "billingEnabled": True}
            ),
            "services list": lambda _: self._ok("\n".join(sorted(self.enabled))),
            "services enable": self._enable,
            "compute instances list": lambda _: self._json(self.instances),
            "container clusters list": lambda _: self._json(self.clusters),
            "projects get-iam-policy": lambda _: (
                self._json(self.policy) if self.policy is not None else self._fail("DENIED")
            ),
            "projects add-iam-policy-binding": self._bind_project,
            "iam service-accounts describe": lambda a: self._exists(a[3] in self.accounts),
            "iam service-accounts create": self._create_account,
            "iam service-accounts get-iam-policy": lambda a: self._json(
                self.account_policies.get(a[3], {})
            ),
            "iam service-accounts add-iam-policy-binding": self._bind_account,
            "iam service-accounts keys": self._keys,
            "storage buckets describe": lambda _: (
                self._json(self.bucket) if self.bucket else self._fail("NOT_FOUND")
            ),
            "storage buckets create": self._create_bucket,
            "storage buckets update": self._update_bucket,
            "pubsub topics describe": lambda a: self._exists(a[3] in self.topics),
            "pubsub topics create": self._create_topic,
            "functions describe heartwood-spend-limit": lambda _: (
                self._json(self.function) if self.function else self._fail("NOT_FOUND")
            ),
            "functions deploy heartwood-spend-limit": self._deploy,
            "secrets create": self._create_secret,
            "dns managed-zones create": self._create_zone,
            "dns managed-zones describe": lambda a: self._json(self.zone_metadata[a[3]]),
            "dns managed-zones get-iam-policy": lambda a: (
                self._json(self.zones[a[3]]) if a[3] in self.zones else self._fail("NOT_FOUND")
            ),
            "dns managed-zones set-iam-policy": self._set_zone_policy,
            "projects remove-iam-policy-binding": self._unbind_project,
            "iam workload-identity-pools describe": lambda _: (
                self._json(self.pool) if self.pool else self._fail("NOT_FOUND")
            ),
            "iam workload-identity-pools create": self._create_pool,
            "iam workload-identity-pools providers": self._providers,
            "iam roles describe": lambda a: (
                self._json(self.roles[a[3]]) if a[3] in self.roles else self._fail("NOT_FOUND")
            ),
            "iam roles create": self._set_role,
            "iam roles update": self._set_role,
            "functions describe heartwood-deployment": lambda _: (
                self._json(self.deployment_function)
                if self.deployment_function
                else self._fail("NOT_FOUND")
            ),
            "functions deploy heartwood-deployment": self._deploy_deployment,
            "run services get-iam-policy": lambda _: self._json(
                {"bindings": [{"role": "roles/run.invoker", "members": list(self.invokers)}]}
            ),
            "run services add-iam-policy-binding": self._invoker,
            "run services remove-iam-policy-binding": self._invoker,
            "artifacts repositories describe": lambda a: (
                self._registry(a) and self._json(self.registry)
                if self.registry
                else self._fail("NOT_FOUND")
            ),
            "artifacts repositories get-iam-policy": lambda a: (
                self._registry(a) and self._json(self.registry_policy)
            ),
            "artifacts repositories create": self._create_registry,
            "artifacts repositories set-cleanup-policies": self._cleanup,
            "artifacts repositories add-iam-policy-binding": self._bind_registry,
        }

    @staticmethod
    def _registry(arguments: list[str]) -> bool:
        assert arguments[3:6] == [
            "heartwood-qualification",
            "--location=us-central1",
            f"--project={_PROJECT}",
        ]
        return True

    def _create_registry(self, arguments: list[str]) -> Any:  # noqa: ANN401
        self._registry(arguments)
        assert self.registry is None
        assert _flag(arguments, "repository-format") == "docker"
        self.registry = {"format": "DOCKER"}
        self._write("create registry", arguments[3])
        return self._ok()

    def _cleanup(self, arguments: list[str]) -> Any:  # noqa: ANN401
        self._registry(arguments)
        assert self.registry is not None
        assert "--no-dry-run" in arguments
        policies = json.loads(Path(_flag(arguments, "policy")).read_text())
        self.registry["cleanupPolicies"] = {item["name"]: item for item in policies}
        self.registry["cleanupPolicyDryRun"] = False
        self._write("cleanup", json.dumps(policies, sort_keys=True))
        return self._ok()

    def _bind_registry(self, arguments: list[str]) -> Any:  # noqa: ANN401
        self._registry(arguments)
        assert "--condition=None" in arguments
        member, role = _flag(arguments, "member"), _flag(arguments, "role")
        self.registry_policy["bindings"].append({"role": role, "members": [member]})
        self._write("registry binding", member, role)
        return self._ok()

    def _create_pool(self, arguments: list[str]) -> Any:  # noqa: ANN401
        assert arguments[3:6] == ["github", "--location=global", f"--project={_PROJECT}"]
        if self.pool_refusals:
            self.pool_refusals -= 1
            return self._fail(
                "ERROR: (gcloud.iam.workload-identity-pools.create) PERMISSION_DENIED"
            )
        self.pool = {"name": "github", "state": "ACTIVE"}
        self._write("create pool", arguments[3])
        return self._ok()

    def _providers(self, arguments: list[str]) -> Any:  # noqa: ANN401
        verb, name = arguments[3], arguments[4]
        assert name in {"heartwood", "heartwood-qualification"}
        assert arguments[5:8] == [
            "--workload-identity-pool=github",
            "--location=global",
            f"--project={_PROJECT}",
        ]
        if verb == "describe":
            found = self.providers.get(name)
            return self._json(found) if found else self._fail("NOT_FOUND")
        assert verb == ("create-oidc" if name not in self.providers else "update-oidc")
        assert not any(item.startswith("--allowed-audiences") for item in arguments)
        mapping = dict(
            item.split("=", 1) for item in _flag(arguments, "attribute-mapping").split(",")
        )
        self.providers[name] = {
            "state": "ACTIVE",
            "attributeCondition": _flag(arguments, "attribute-condition"),
            "attributeMapping": mapping,
            "oidc": {"issuerUri": _flag(arguments, "issuer-uri")},
        }
        self._write(verb, self.providers[name]["attributeCondition"])
        return self._ok()

    def _create_secret(self, arguments: list[str]) -> Any:  # noqa: ANN401
        name = arguments[2]
        assert name not in self.secret_metadata
        assert arguments[3:] == [f"--project={_PROJECT}", "--replication-policy=automatic"]
        self.secret_metadata[name] = {
            "name": f"projects/{_NUMBER}/secrets/{name}",
            "replication": {"automatic": {}},
        }
        self._write("empty secret", name)
        return self._ok()

    def _create_zone(self, arguments: list[str]) -> Any:  # noqa: ANN401
        name = arguments[3]
        assert name not in self.zones
        self.zones[name] = {"etag": "BwZ1", "bindings": []}
        self.zone_metadata[name] = {
            "name": name,
            "visibility": "public",
            "dnsName": _flag(arguments, "dns-name"),
            "nameServers": ["ns-cloud.example.test."],
        }
        self._write("create zone", name)
        return self._ok()

    def _set_role(self, arguments: list[str]) -> Any:  # noqa: ANN401
        name = arguments[3]
        assert name in {
            "heartwoodDeploymentFunction",
            "heartwoodQualification",
            gke_project.REGISTRY_POLICY_ROLE,
            *gke_project.TLS_ROLES,
        }
        assert arguments[2] == ("create" if name not in self.roles else "update")
        assert f"--project={_PROJECT}" in arguments
        self.roles[name] = {
            "name": f"projects/{_PROJECT}/roles/{name}",
            "stage": "GA",
            "includedPermissions": _flag(arguments, "permissions").split(","),
        }
        self._write(f"{arguments[2]} role", *self.roles[name]["includedPermissions"])
        return self._ok()

    def _deploy_deployment(self, arguments: list[str]) -> Any:  # noqa: ANN401
        self._write("deploy deployment")
        if self.deployment_failures:
            self.deployment_failures -= 1
            return self._fail("build failed")
        source = Path(_flag(arguments, "source"))
        self.deployment_files = {path.name: path.read_bytes() for path in source.iterdir()}
        self.deployment_arguments = arguments
        label = _flag(arguments, "update-labels").split("=", 1)
        self.deployment_function = {
            "state": "ACTIVE",
            "labels": {label[0]: label[1]},
            "serviceConfig": {"uri": "https://heartwood-deployment-abc123-uc.a.run.app"},
        }
        return self._ok()

    def _invoker(self, arguments: list[str]) -> Any:  # noqa: ANN401
        assert arguments[3:6] == [
            "heartwood-deployment",
            "--region=us-central1",
            f"--project={_PROJECT}",
        ]
        assert _flag(arguments, "role") == "roles/run.invoker"
        member = _flag(arguments, "member")
        if arguments[2].startswith("add"):
            self.invokers.append(member)
            self._write("invoker", member)
        else:
            self.invokers.remove(member)
            self._write("invoker removal", member)
        return self._ok()

    @staticmethod
    def _ok(stdout: str = "") -> Any:  # noqa: ANN401
        return gke_project.Result(0, stdout, "")

    @staticmethod
    def _fail(stderr: str) -> Any:  # noqa: ANN401
        return gke_project.Result(1, "", stderr)

    def _json(self, value: Any) -> Any:  # noqa: ANN401
        return self._ok(json.dumps(value))

    def _exists(self, found: bool) -> Any:  # noqa: ANN401
        return self._ok("{}") if found else self._fail("NOT_FOUND")

    def _write(self, *entry: str) -> None:
        self.writes.append(entry)

    def _enable(self, arguments: list[str]) -> Any:  # noqa: ANN401
        services = arguments[3:]
        self.enabled.update(services)
        self._write("enable", *services)
        return self._ok()

    @staticmethod
    def _add(policy: dict[str, Any], arguments: list[str]) -> tuple[str, str, str]:
        member, role = _flag(arguments, "member"), _flag(arguments, "role")
        condition = _condition(arguments)
        binding: dict[str, Any] = {"role": role, "members": [member]}
        if condition is not None:
            assert set(condition) == {"title", "expression"}
            binding["condition"] = condition
        policy.setdefault("bindings", []).append(binding)
        return member, role, condition["expression"] if condition else ""

    def _bind_project(self, arguments: list[str]) -> Any:  # noqa: ANN401
        assert self.policy is not None
        self._write("project binding", *self._add(self.policy, arguments))
        return self._ok()

    def _set_zone_policy(self, arguments: list[str]) -> Any:  # noqa: ANN401
        zone = arguments[3]
        policy = json.loads(Path(_flag(arguments, "policy-file")).read_text())
        if self.zone_conflicts or policy.get("etag") != self.zones[zone]["etag"]:
            self.zone_conflicts = max(self.zone_conflicts - 1, 0)
            # Another change replaced the policy in the meantime.
            self.zones[zone]["etag"] += "x"
            return self._fail("ABORTED: concurrent policy changes")
        policy["etag"] = self.zones[zone]["etag"] + "n"
        self.zones[zone] = policy
        self._write("zone policy", zone, json.dumps(policy["bindings"], sort_keys=True))
        return self._ok()

    def _unbind_project(self, arguments: list[str]) -> Any:  # noqa: ANN401
        assert self.policy is not None
        assert "--condition=None" in arguments
        member, role = _flag(arguments, "member"), _flag(arguments, "role")
        for binding in self.policy["bindings"]:
            if (
                binding["role"] == role
                and member in binding["members"]
                and not binding.get("condition")
            ):
                binding["members"].remove(member)
        self._write("project removal", member, role)
        return self._ok()

    def _bind_account(self, arguments: list[str]) -> Any:  # noqa: ANN401
        policy = self.account_policies.setdefault(arguments[3], {"bindings": []})
        self._write("account binding", arguments[3], *self._add(policy, arguments))
        return self._ok()

    def _create_account(self, arguments: list[str]) -> Any:  # noqa: ANN401
        self.accounts.add(f"{arguments[3]}{_SUFFIX}")
        self._write("create account", arguments[3])
        return self._ok()

    def _keys(self, arguments: list[str]) -> Any:  # noqa: ANN401
        action = arguments[3]
        if action == "list":
            return self._ok("\n".join(self.keys))
        if action == "create":
            path = Path(arguments[4])
            key_id = f"{len(self.writes) + 1:040x}"
            key = {"type": "service_account", "private_key_id": key_id, "private_key": "plain key"}
            path.write_text(json.dumps(key), encoding="utf-8")
            self.plain_keys.append(path)
            self.keys.append(key_id)
            self._write("create key")
            return self._ok()
        assert action == "delete"
        if self.key_delete_fails:
            return self._fail("PERMISSION_DENIED")
        self.keys.remove(arguments[4])
        self._write("delete key", arguments[4])
        return self._ok()

    def _create_bucket(self, arguments: list[str]) -> Any:  # noqa: ANN401
        assert "--uniform-bucket-level-access" in arguments
        assert "--public-access-prevention" in arguments
        assert _flag(arguments, "location") == "us-central1"
        self.bucket = {"uniform_bucket_level_access": True, "public_access_prevention": "enforced"}
        self._write("create bucket", arguments[3])
        return self._ok()

    def _update_bucket(self, arguments: list[str]) -> Any:  # noqa: ANN401
        assert self.bucket is not None
        if "--versioning" in arguments:
            self.bucket["versioning_enabled"] = True
        self._write("update bucket", *arguments[4:])
        return self._ok()

    def _create_topic(self, arguments: list[str]) -> Any:  # noqa: ANN401
        self.topics.add(arguments[3])
        self._write("create topic", arguments[3])
        return self._ok()

    def _deploy(self, arguments: list[str]) -> Any:  # noqa: ANN401
        self._write("deploy")
        self.time += self.deploy_seconds
        assert _flag(arguments, "memory") == "512Mi"
        if self.deploy_failures:
            self.deploy_failures -= 1
            return self._fail("build failed")
        label = _flag(arguments, "update-labels").split("=", 1)
        self.function = {"state": "ACTIVE", "labels": {label[0]: label[1]}}
        return self._ok()

    def _openssl(self, arguments: list[str]) -> Any:  # noqa: ANN401
        if arguments[1] == "x509":
            return self._ok()
        assert arguments[1:8] == [
            "smime",
            "-encrypt",
            "-aes256",
            "-binary",
            "-outform",
            "PEM",
            "-in",
        ]
        self._write("encrypt")
        if self.encryption_fails:
            return self._fail("unable to load certificate")
        assert (
            json.loads(Path(arguments[8]).read_text(encoding="utf-8"))["private_key"] == "plain key"
        )
        Path(arguments[10]).write_text("encrypted key", encoding="utf-8")
        return self._ok()

    # REST, answering in the shape of the real services

    def _server_budget(self, body: dict[str, Any], name: str) -> dict[str, Any]:
        budget = copy.deepcopy(body)
        budget["name"] = name
        budget["etag"] = "2"
        budget["budgetFilter"]["projects"] = [f"projects/{_NUMBER}"]
        budget["budgetFilter"]["creditTypes"] = []
        budget["amount"]["specifiedAmount"]["units"] = str(
            budget["amount"]["specifiedAmount"]["units"]
        )
        for rule in budget["thresholdRules"]:
            rule.setdefault("spendBasis", "CURRENT_SPEND")
        budget["notificationsRule"]["enableProjectLevelRecipients"] = False
        return budget

    def api(self, method: str, url: str, body: dict[str, Any] | None) -> Any:  # noqa: ANN401
        self.requests.append((method, url, body))
        if (
            url
            == f"https://artifactregistry.googleapis.com/v1/projects/{_PROJECT}/locations/us-central1/repositories/heartwood-qualification"
        ):
            assert method == "GET"
            if self.registry is None:
                raise gke_project.ApiError("repository missing", 404)
            return self.registry
        for prefix, records in (
            (
                f"https://secretmanager.googleapis.com/v1/projects/{_PROJECT}/secrets/",
                self.secret_metadata,
            ),
            (f"https://iam.googleapis.com/v1/projects/{_PROJECT}/roles/", self.roles),
            (
                f"https://dns.googleapis.com/dns/v1/projects/{_PROJECT}/managedZones/",
                self.zone_metadata,
            ),
        ):
            if url.startswith(prefix):
                assert method == "GET"
                assert body is None
                if self.metadata_denied:
                    raise gke_project.ApiError("metadata denied", 403)
                name = url.removeprefix(prefix)
                if name not in records:
                    raise gke_project.ApiError("metadata missing", 404)
                return records[name]
        if url.startswith("https://monitoring.googleapis.com/"):
            if self.channel_fails:
                raise gke_project.ApiError("GET notificationChannels answered 403", 403)
            if self.channel_refusals:
                self.channel_refusals -= 1
                raise gke_project.ApiError(f"{method} notificationChannels answered 403", 403)
            if method == "GET":
                return {"notificationChannels": self.channels}
            assert body is not None
            channel = {**body, "name": f"projects/{_PROJECT}/notificationChannels/1"}
            self.channels.append(channel)
            self._write("create channel")
            return channel
        assert url.startswith(f"https://billingbudgets.googleapis.com/v1/{_BILLING}")
        if self.budget_refusals:
            self.budget_refusals -= 1
            raise gke_project.ApiError(f"{method} budgets answered 403", 403)
        if method == "GET":
            assert f"?scope=projects/{_PROJECT}" in url
            start = int(url.split("pageToken=")[1]) if "pageToken=" in url else 0
            page: dict[str, Any] = {"budgets": self.budgets[start : start + self.page_size]}
            if start + self.page_size < len(self.budgets):
                page["nextPageToken"] = str(start + self.page_size)
            return page
        assert body is not None
        if self.budget_failures:
            self.budget_failures -= 1
            raise gke_project.ApiError(f"{method} budgets answered 400", 400)
        if method == "POST":
            self.budgets.append(
                self._server_budget(body, f"{_BILLING}/budgets/{len(self.budgets)}")
            )
            self._write("create budget")
            return self.budgets[-1]
        assert method == "PATCH"
        name = url.removeprefix("https://billingbudgets.googleapis.com/v1/").split("?")[0]
        assert url.endswith("?updateMask=amount,thresholdRules,notificationsRule")
        index = next(i for i, item in enumerate(self.budgets) if item["name"] == name)
        self.budgets[index] = self._server_budget(
            {**self.budgets[index], **{key: body[key] for key in body if key != "budgetFilter"}},
            name,
        )
        self._write("update budget", name)
        return self.budgets[index]


def _setup(
    project: FakeProject,
    lines: list[str] | None = None,
    answer: str | None = "y",
    environ: dict[str, str] | None = None,
    **options: Any,  # noqa: ANN401
) -> int:
    output = lines if lines is not None else []
    gcloud = gke_project.Gcloud(
        project, sleep=project.sleep, clock=project.clock, report=output.append
    )
    setup = gke_project.Setup(
        gke_project.Options(project=_PROJECT, **options),
        gcloud,
        project.api,
        lambda _prompt: answer,
        output.append,
        environ or {},
    )
    status: int = setup.run()
    return status


def _granted(project: FakeProject, member: str) -> set[str]:
    return {
        entry[2] for entry in project.writes if entry[0] == "project binding" and entry[1] == member
    }


def test_a_first_run_sets_everything_up_once_and_a_second_run_writes_nothing() -> None:
    project = FakeProject()
    lines: list[str] = []

    assert _setup(project, lines) == 0

    assert lines[-1] == "The spend limit of 1000 USD per month is active."
    bindings = [entry for entry in project.writes if entry[0].endswith("binding")]
    assert len(bindings) == len(set(bindings))
    assert _granted(project, _OPERATOR) == {
        *gke_project.OPERATOR_ROLES,
        "roles/storage.objectAdmin",
        "roles/resourcemanager.projectIamAdmin",
        "roles/pubsub.publisher",
        "roles/gkebackup.viewer",
    }
    enabled = [entry for entry in project.writes if entry[0] == "enable"]
    assert len(enabled) == 1
    assert "storage.googleapis.com" not in enabled[0]
    assert [entry[0] for entry in project.writes].count("deploy") == 1

    project.writes.clear()
    second: list[str] = []

    assert _setup(project, second) == 0

    assert project.writes == []
    assert "The spend limit function is current." in second
    assert second[-1] == "The spend limit of 1000 USD per month is active."


def test_the_operator_may_grant_only_the_node_role_and_has_no_dns_or_bucket_admin() -> None:
    project = FakeProject()

    _setup(project)

    iam = [
        entry
        for entry in project.writes
        if entry[:3] == ("project binding", _OPERATOR, "roles/resourcemanager.projectIamAdmin")
    ]
    assert iam == [
        (
            "project binding",
            _OPERATOR,
            "roles/resourcemanager.projectIamAdmin",
            "api.getAttribute('iam.googleapis.com/modifiedGrantsByRole', [])"
            ".hasOnly(['roles/container.defaultNodeServiceAccount'])",
        )
    ]
    granted = _granted(project, _OPERATOR)
    assert "roles/dns.admin" not in granted
    assert "roles/storage.admin" not in granted
    assert "roles/storage.objectAdmin" in granted


def test_setup_limits_object_access_to_state_even_during_migration() -> None:
    project = FakeProject()
    assert project.policy is not None
    role = "roles/storage.objectAdmin"
    broad = {"role": role, "members": [_OPERATOR]}
    project.policy["bindings"].append(copy.deepcopy(broad))
    bucket = f"projects/_/buckets/{_PROJECT}-heartwood-state"

    assert _setup(project) == 0
    assert broad in project.policy["bindings"]
    expected = f"resource.name == '{bucket}' || resource.name.startsWith('{bucket}/objects/')"
    assert [entry for entry in project.writes if role in entry] == [
        ("project binding", _OPERATOR, role, expected)
    ]
    project.policy["bindings"].remove(broad)
    project.writes.clear()
    assert _setup(project) == 0
    assert project.writes == []


def test_the_pubsub_agent_is_bound_on_the_trigger_account_only() -> None:
    project = FakeProject()

    _setup(project)

    assert (
        "account binding",
        _LIMIT_EMAIL,
        _AGENT,
        "roles/iam.serviceAccountTokenCreator",
        "",
    ) in (project.writes)
    assert _granted(project, _AGENT) == set()


def test_the_plan_lists_every_account_grant_and_resource_of_the_spend_limit() -> None:
    project = FakeProject()
    lines: list[str] = []

    _setup(project, lines, answer="n")

    plan = "\n".join(lines)
    for expected in (
        f"create the service account {_LIMIT_EMAIL}",
        f"create the service account heartwood-spend-limit-build{_SUFFIX}",
        f"grant roles/container.clusterAdmin to serviceAccount:{_LIMIT_EMAIL} on the project",
        f"grant roles/compute.instanceAdmin.v1 to serviceAccount:{_LIMIT_EMAIL} on the project",
        f"grant roles/run.invoker to serviceAccount:{_LIMIT_EMAIL} on the project",
        "grant roles/cloudbuild.builds.builder to "
        f"serviceAccount:heartwood-spend-limit-build{_SUFFIX} on the project",
        f"grant roles/iam.serviceAccountTokenCreator to {_AGENT} on {_LIMIT_EMAIL}",
        "create the Pub/Sub topic heartwood-spend-limit",
        f"grant roles/iam.serviceAccountTokenCreator to {_CALLER} on {_OPERATOR_EMAIL}",
        "limited to granting roles/container.defaultNodeServiceAccount",
    ):
        assert expected in plan


def test_a_declined_confirmation_changes_nothing() -> None:
    project = FakeProject()
    lines: list[str] = []

    assert _setup(project, lines, answer="n") == 0

    assert project.writes == []
    assert lines[-1] == "Stopped; nothing changed."


def test_a_confirmation_without_input_changes_nothing_and_fails() -> None:
    project = FakeProject()

    assert _setup(project, answer=None) == 1

    assert project.writes == []


@pytest.mark.parametrize("source", ["environment", "configuration"])
def test_setup_refuses_to_run_while_gcloud_impersonates(source: str) -> None:
    project = FakeProject()
    lines: list[str] = []
    environ = {}
    if source == "environment":
        environ["CLOUDSDK_AUTH_IMPERSONATE_SERVICE_ACCOUNT"] = _OPERATOR_EMAIL
    else:
        project.impersonated = _OPERATOR_EMAIL + "\n"

    assert _setup(project, lines, environ=environ) == 1

    assert project.writes == []
    assert any(f"gcloud impersonates {_OPERATOR_EMAIL}" in line for line in lines)
    assert lines[-1] == "Nothing changed; the spend limit was not checked."


def test_a_caller_without_owner_receives_the_roles_for_the_limit_and_the_bindings() -> None:
    project = FakeProject()

    _setup(project)

    assert _granted(project, _CALLER) == {
        "roles/pubsub.admin",
        "roles/run.admin",
        "roles/iam.serviceAccountAdmin",
    }


def test_a_caller_with_a_key_and_no_limit_receives_no_roles(tmp_path: Path) -> None:
    project = FakeProject()

    _setup(project, budget=None, encrypt_to=tmp_path / "recipient.pem", output=tmp_path / "k.pem")

    assert _granted(project, _CALLER) == set()


def test_an_owner_receives_no_roles_also_when_the_policy_spells_the_member_differently() -> None:
    project = FakeProject(roles=())
    assert project.policy is not None
    project.policy["bindings"].append(
        {"role": "roles/owner", "members": ["user:Operator@Example.org"]}
    )

    _setup(project)

    assert _granted(project, _CALLER) == set()


def test_a_conditional_binding_does_not_satisfy_an_unconditional_grant() -> None:
    project = FakeProject()
    assert project.policy is not None
    project.policy["bindings"].append(
        {
            "role": "roles/container.admin",
            "members": [_OPERATOR],
            "condition": {"title": "t", "expression": "request.time < timestamp('2030-01-01')"},
        }
    )

    assert _setup(project) == 0

    assert "roles/container.admin" in _granted(project, _OPERATOR)


def test_setup_adds_the_node_grant_once_and_keeps_unconditional_iam_admin() -> None:
    project = FakeProject()
    assert project.policy is not None
    broad = {"role": gke_project.IAM_ADMIN, "members": [_OPERATOR]}
    project.policy["bindings"].append(copy.deepcopy(broad))

    assert _setup(project) == 0
    assert broad in project.policy["bindings"]
    assert (
        "project binding",
        _OPERATOR,
        gke_project.IAM_ADMIN,
        gke_project.IAM_ADMIN_CONDITION,
    ) in project.writes

    project.writes.clear()
    assert _setup(project) == 0
    assert project.writes == []

    # Simulate the project owner removing only the unconditional binding.
    project.policy["bindings"].remove(broad)
    assert _setup(project) == 0
    assert project.writes == []


def test_unreadable_caller_roles_are_shown_and_the_roles_planned() -> None:
    project = FakeProject()
    project.policy = None
    lines: list[str] = []

    _setup(project, lines, answer="n")

    assert "Your roles:        not readable" in lines
    assert f"  - grant roles/pubsub.admin to {_CALLER} on the project" in lines
    assert f"  - grant roles/run.admin to {_CALLER} on the project" in lines


def test_by_default_no_key_is_created_and_the_caller_may_impersonate() -> None:
    project = FakeProject()
    lines: list[str] = []

    _setup(project, lines)

    assert not any(
        call[1:5] == ["iam", "service-accounts", "keys", "create"] for call in project.calls
    )
    assert (
        "account binding",
        _OPERATOR_EMAIL,
        _CALLER,
        "roles/iam.serviceAccountTokenCreator",
        "",
    ) in project.writes
    assert f"  OpenTofu: export GOOGLE_IMPERSONATE_SERVICE_ACCOUNT={_OPERATOR_EMAIL}" in lines


class _Response:
    def __init__(self, body: bytes) -> None:
        self.body = body

    def __enter__(self) -> _Response:
        return self

    def __exit__(self, *_: object) -> None:
        return None

    def read(self) -> bytes:
        return self.body


def test_the_access_token_is_read_once_and_reaches_only_the_request_header() -> None:
    project = FakeProject()
    seen: list[Any] = []

    def opener(request: Any, timeout: float) -> _Response:  # noqa: ANN401
        assert timeout > 0
        seen.append(request)
        return _Response(b'{"budgets": []}')

    api = gke_project.google_api(_PROJECT, gke_project.Gcloud(project), opener)

    assert api("POST", "https://billingbudgets.googleapis.com/v1/x", {"a": 1}) == {"budgets": []}
    assert api("GET", "https://billingbudgets.googleapis.com/v1/x", None) == {"budgets": []}

    assert [call[1:3] for call in project.calls] == [["auth", "print-access-token"]]
    for request in seen:
        assert request.get_header("Authorization") == f"Bearer {_TOKEN}"
        assert _TOKEN not in request.full_url
    assert _TOKEN.encode() not in seen[0].data


def test_an_http_error_message_does_not_contain_the_token() -> None:
    project = FakeProject()

    def opener(request: Any, timeout: float) -> _Response:  # noqa: ANN401
        assert timeout > 0
        raise urllib.error.HTTPError(
            request.full_url, 403, "Forbidden", Message(), io.BytesIO(b'{"error": "denied"}')
        )

    api = gke_project.google_api(_PROJECT, gke_project.Gcloud(project), opener)

    with pytest.raises(gke_project.SetupError) as raised:
        api("GET", "https://billingbudgets.googleapis.com/v1/x", None)

    assert "403" in str(raised.value)
    assert _TOKEN not in str(raised.value)


def test_a_refused_access_token_is_read_again_once() -> None:
    project = FakeProject()
    answers = [401, 200, 401, 401]

    def opener(request: Any, timeout: float) -> _Response:  # noqa: ANN401
        assert timeout > 0
        status = answers.pop(0)
        if status != 200:
            raise urllib.error.HTTPError(
                request.full_url, status, "Unauthorized", Message(), io.BytesIO(b"expired")
            )
        return _Response(b'{"backupPlans": []}')

    api = gke_project.google_api(_PROJECT, gke_project.Gcloud(project), opener)
    # A run that outlives its token reads a new one and repeats the request.
    assert api("GET", "https://gkebackup.googleapis.com/v1/x", None) == {"backupPlans": []}
    assert len(project.calls) == 2
    # A token that is refused twice fails the request.
    with pytest.raises(gke_project.SetupError, match="answered 401"):
        api("GET", "https://gkebackup.googleapis.com/v1/x", None)
    assert len(project.calls) == 3
    assert answers == []


def test_a_budget_is_created_when_missing_and_other_budgets_stay() -> None:
    project = FakeProject()

    _setup(project, budget=750)

    created = project.budgets[-1]
    assert created["displayName"] == f"{_PROJECT} monthly"
    assert created["amount"]["specifiedAmount"]["units"] == "750"
    assert created["notificationsRule"]["disableDefaultIamRecipients"] is True
    assert created["notificationsRule"]["monitoringNotificationChannels"] == [
        f"projects/{_PROJECT}/notificationChannels/1"
    ]
    assert project.budgets[0] == {
        "name": f"{_BILLING}/budgets/other",
        "displayName": "other",
        "etag": "1",
    }
    assert all(method != "PATCH" for method, _, _ in project.requests)


def test_a_budget_of_the_same_name_is_updated_to_a_new_amount() -> None:
    project = FakeProject()
    _setup(project)
    project.writes.clear()

    assert _setup(project, budget=2000) == 0

    budget_name = project.budgets[-1]["name"]
    assert project.writes == [("update budget", budget_name)]
    assert project.budgets[-1]["amount"]["specifiedAmount"]["units"] == "2000"
    assert len(project.budgets) == 2


def test_budget_accepts_project_id_and_default_month() -> None:
    project = FakeProject()
    _setup(project)
    project.writes.clear()
    project.budgets[-1]["budgetFilter"] = {
        "projects": [f"projects/{_PROJECT}"],
        "creditTypesTreatment": "EXCLUDE_ALL_CREDITS",
        "services": [],
        "labels": {},
    }

    assert _setup(project) == 0
    assert project.writes == []


@pytest.mark.parametrize(
    "change",
    [
        {"projects": []},
        {"projects": ["projects/other"]},
        {"projects": [f"projects/{_NUMBER}", "projects/other"]},
        {"calendarPeriod": "YEAR"},
        {"customPeriod": {"startDate": {"year": 2026, "month": 1, "day": 1}}},
        {"creditTypesTreatment": "INCLUDE_ALL_CREDITS"},
        {"creditTypes": ["PROMOTION"]},
        {"services": ["services/compute"]},
        {"labels": {"team": ["one"]}},
        {"resourceAncestors": ["folders/123"]},
        {"subaccounts": ["billingAccounts/123"]},
    ],
)
def test_budget_with_different_scope_is_left_inactive_and_untouched(change: dict[str, Any]) -> None:
    project = FakeProject()
    _setup(project)
    project.writes.clear()
    scope = project.budgets[-1]["budgetFilter"]
    if "customPeriod" in change:
        del scope["calendarPeriod"]
    scope.update(change)
    lines: list[str] = []

    assert _setup(project, lines, budget=2000) == 1
    assert project.writes == []
    assert "NOT active" in lines[-1]


@pytest.mark.parametrize("existing", [False, True])
def test_budget_write_without_explicit_credit_exclusion_is_inactive(
    monkeypatch: pytest.MonkeyPatch, existing: bool
) -> None:
    project = FakeProject()
    if existing:
        _setup(project)
    server_budget = project._server_budget

    def include_credits(body: dict[str, Any], name: str) -> dict[str, Any]:
        budget = server_budget(body, name)
        del budget["budgetFilter"]["creditTypesTreatment"]
        return budget

    monkeypatch.setattr(project, "_server_budget", include_credits)
    lines: list[str] = []
    assert _setup(project, lines, budget=2000) == 1
    assert "NOT active" in lines[-1]


def test_the_budget_is_found_on_a_later_page() -> None:
    project = FakeProject()
    _setup(project)
    project.page_size = 1
    project.writes.clear()

    assert _setup(project) == 0

    assert project.writes == []
    pages = [url for method, url, _ in project.requests if "pageToken=1" in url]
    assert pages


def test_a_budget_that_is_refused_is_retried_and_leaves_the_limit_inactive() -> None:
    project = FakeProject()
    project.budget_failures = 4
    lines: list[str] = []

    assert _setup(project, lines) == 1

    assert project.sleeps.count(30) == 3
    assert lines[-1] == "The spend limit is NOT active; the command can be run again."
    assert [entry[0] for entry in project.writes].count("deploy") == 1


def test_a_budget_accepted_on_retry_activates_the_limit() -> None:
    project = FakeProject()
    project.budget_failures = 1
    lines: list[str] = []

    assert _setup(project, lines) == 0

    assert project.sleeps.count(30) == 1
    assert lines[-1] == "The spend limit of 1000 USD per month is active."


def test_a_newly_enabled_api_that_refuses_requests_is_retried_until_it_settled() -> None:
    project = FakeProject()
    project.channel_refusals = 2
    project.budget_refusals = 2
    lines: list[str] = []

    assert _setup(project, lines) == 0

    assert project.sleeps.count(gke_project.SETTLE_PAUSE) == 4
    # The refusals are waited out without using the budget's own retries.
    assert 30 not in project.sleeps
    waits = [line for line in lines if line.startswith("Waiting for Google Cloud")]
    assert sum("before setting up the alert channel" in line for line in waits) == 2
    assert sum("before setting up the budget" in line for line in waits) == 2
    assert lines[-1] == "The spend limit of 1000 USD per month is active."


def test_a_refused_rest_call_without_a_change_is_not_waited_for() -> None:
    project = FakeProject()
    assert _setup(project) == 0
    project.budget_refusals = 1
    project.sleeps.clear()
    lines: list[str] = []

    assert _setup(project, lines) == 0

    # The run changed nothing, so the refusal goes to the budget's own retries at once.
    assert project.sleeps == [30]
    assert not any(line.startswith("Waiting for Google Cloud") for line in lines)


def test_a_refused_rest_call_that_outlasts_the_settling_time_uses_the_budget_retries() -> None:
    project = FakeProject()
    project.budget_refusals = 1000
    lines: list[str] = []

    assert _setup(project, lines) == 1

    pauses = gke_project.SETTLE_SECONDS // gke_project.SETTLE_PAUSE
    assert project.sleeps.count(gke_project.SETTLE_PAUSE) == pauses
    assert project.sleeps.count(30) == 3
    waits = [line for line in lines if "before setting up the budget" in line]
    assert len(waits) == pauses
    assert lines[-1] == "The spend limit is NOT active; the command can be run again."


def test_an_unknown_channel_keeps_the_channels_of_the_existing_budget() -> None:
    project = FakeProject()
    _setup(project)
    project.channel_fails = True
    project.writes.clear()

    assert _setup(project, budget=1500) == 0

    budget = project.budgets[-1]
    assert budget["amount"]["specifiedAmount"]["units"] == "1500"
    assert budget["notificationsRule"]["monitoringNotificationChannels"] == [
        f"projects/{_PROJECT}/notificationChannels/1"
    ]


def test_an_unknown_channel_without_a_budget_fails_at_once() -> None:
    project = FakeProject()
    project.channel_fails = True
    lines: list[str] = []

    assert _setup(project, lines) == 1

    assert 30 not in project.sleeps
    assert not any(entry[0] == "create budget" for entry in project.writes)
    assert any("No budget was created" in line for line in lines)
    assert lines[-1] == "The spend limit is NOT active; the command can be run again."


def test_the_encrypted_key_is_written_and_the_plain_key_removed(tmp_path: Path) -> None:
    project = FakeProject()
    output = tmp_path / "credentials.pem"

    assert _setup(project, encrypt_to=tmp_path / "recipient.pem", output=output) == 0

    assert output.read_text(encoding="utf-8") == "encrypted key"
    assert project.plain_keys
    assert not project.plain_keys[0].parent.exists()
    assert not any(entry[1] == _OPERATOR_EMAIL for entry in project.writes if len(entry) > 1)


def test_a_failed_encryption_deletes_the_new_key_and_removes_the_plain_key(
    tmp_path: Path,
) -> None:
    project = FakeProject()
    project.encryption_fails = True
    output = tmp_path / "credentials.pem"
    lines: list[str] = []

    assert _setup(project, lines, encrypt_to=tmp_path / "recipient.pem", output=output) == 1

    assert not output.exists()
    assert not project.plain_keys[0].parent.exists()
    assert project.keys == []
    order = [entry[0] for entry in project.writes if "key" in entry[0] or entry[0] == "encrypt"]
    assert order == ["create key", "encrypt", "delete key"]
    deleted = [entry[1] for entry in project.writes if entry[0] == "delete key"]
    assert any(line.endswith(f"The new key {deleted[0]} was deleted again.") for line in lines)
    assert any("unable to load certificate" in line for line in lines)
    # The spend limit was set up before the key, so the last line still reports it.
    assert lines[-1] == "The spend limit of 1000 USD per month is active."


def test_a_missing_output_directory_stops_before_any_change(tmp_path: Path) -> None:
    project = FakeProject()
    lines: list[str] = []

    status = _setup(
        project, lines, encrypt_to=tmp_path / "recipient.pem", output=tmp_path / "no" / "k.pem"
    )

    assert status == 1
    assert project.writes == []
    assert lines[-1] == "Nothing changed; the spend limit was not checked."


def test_an_existing_key_is_kept_without_new_key(tmp_path: Path) -> None:
    project = FakeProject()
    _setup(project, encrypt_to=tmp_path / "recipient.pem", output=tmp_path / "first.pem")
    project.writes.clear()

    second = tmp_path / "second.pem"
    assert _setup(project, encrypt_to=tmp_path / "recipient.pem", output=second) == 0

    assert project.writes == []
    assert not second.exists()


def test_new_key_deletes_the_old_keys_after_the_new_one_is_written(tmp_path: Path) -> None:
    project = FakeProject()
    project.keys = ["old-1", "old-2"]
    project.accounts.add(_OPERATOR_EMAIL)
    output = tmp_path / "credentials.pem"

    assert _setup(project, encrypt_to=tmp_path / "recipient.pem", output=output, new_key=True) == 0

    order = [entry for entry in project.writes if "key" in entry[0] or entry[0] == "encrypt"]
    assert order == [
        ("create key",),
        ("encrypt",),
        ("delete key", "old-1"),
        ("delete key", "old-2"),
    ]
    assert len(project.keys) == 1
    assert output.exists()


def test_the_function_is_redeployed_when_its_label_differs() -> None:
    project = FakeProject()
    _setup(project)
    assert project.function is not None
    project.function["labels"] = {"heartwood-source": "outdated"}
    project.writes.clear()

    _setup(project)

    assert project.writes == [("deploy",)]


def test_a_failed_deployment_without_a_change_is_tried_three_times() -> None:
    project = FakeProject()
    assert _setup(project) == 0
    assert project.function is not None
    project.function["labels"] = {"heartwood-source": "outdated"}
    project.deploy_failures = 3
    project.writes.clear()
    project.sleeps.clear()
    lines: list[str] = []

    assert _setup(project, lines) == 1

    assert [entry[0] for entry in project.writes].count("deploy") == 3
    assert project.sleeps == [60, 60]
    # The error of each attempt is shown as it fails.
    assert lines.count("build failed") == 3
    assert lines[-1] == "The spend limit is NOT active; the command can be run again."


def test_a_failed_deployment_after_a_change_is_retried_until_the_change_settled() -> None:
    project = FakeProject()
    project.deploy_failures = 1000
    lines: list[str] = []

    assert _setup(project, lines) == 1

    assert project.sleeps == [60] * (gke_project.SETTLE_SECONDS // 60)
    deploys = [entry[0] for entry in project.writes].count("deploy")
    assert deploys == len(project.sleeps) + 1
    assert lines[-1] == "The spend limit is NOT active; the command can be run again."


def test_the_settling_time_of_a_deployment_includes_the_time_of_its_attempts() -> None:
    project = FakeProject()
    project.deploy_failures = 1000
    project.deploy_seconds = 120
    lines: list[str] = []

    assert _setup(project, lines) == 1

    deploys = [entry[0] for entry in project.writes].count("deploy")
    # The attempts start 0, 3 and 6 minutes after the change, within its settling time,
    # so each is followed by a wait; the fourth starts after it and is the last.
    assert deploys == 4
    assert project.sleeps.count(60) == 3
    waits = [line for line in lines if line.startswith("Waiting for Google Cloud")]
    assert len(waits) == 3
    assert all("before deploying the spend limit function" in line for line in waits)
    assert not any(line.startswith("The deployment did not succeed yet") for line in lines)
    assert lines.count("build failed") == deploys


def test_a_failed_deployment_without_an_error_output_prints_no_empty_line() -> None:
    project = FakeProject()
    project.overrides["functions deploy heartwood-spend-limit"] = gke_project.Result(1, "", "")
    lines: list[str] = []

    assert _setup(project, lines) == 1

    start = lines.index("Deploying the spend limit function.")
    end = lines.index("The spend limit function was not deployed; continuing with the rest.")
    assert end - start > 1
    assert "" not in lines[start:end]


def test_a_deployment_that_ran_out_of_time_is_not_repeated() -> None:
    project = FakeProject()
    timeout = gke_project.Result(124, "", "gcloud did not finish within 1800 seconds")
    project.overrides["functions deploy heartwood-spend-limit"] = timeout
    lines: list[str] = []

    assert _setup(project, lines) == 1

    deploys = [call for call in project.calls if call[1:3] == ["functions", "deploy"]]
    assert len(deploys) == 1
    assert 60 not in project.sleeps
    assert "gcloud did not finish within 1800 seconds" in lines


def test_a_deployment_that_succeeds_on_retry_activates_the_limit() -> None:
    project = FakeProject()
    project.deploy_failures = 1
    lines: list[str] = []

    assert _setup(project, lines) == 0

    assert lines[-1] == "The spend limit of 1000 USD per month is active."


def test_a_failure_before_the_limit_is_examined_says_it_was_not_checked() -> None:
    project = FakeProject()
    project.overrides["services enable"] = gke_project.Result(1, "", "PERMISSION_DENIED")
    lines: list[str] = []

    assert _setup(project, lines) == 1

    assert lines[-1] == "The spend limit was not checked; the command can be run again."


def test_without_a_budget_no_spend_limit_is_set_up() -> None:
    project = FakeProject()
    lines: list[str] = []

    assert _setup(project, lines, budget=None) == 0

    assert lines[-1] == "No spend limit was requested."
    assert project.requests == []
    assert project.topics == set()
    assert all(not service.startswith("pubsub") for service in project.enabled)
    assert _granted(project, _CALLER) == {"roles/iam.serviceAccountAdmin"}


def test_an_existing_bucket_without_versioning_is_updated() -> None:
    project = FakeProject()
    project.bucket = {"uniform_bucket_level_access": True, "public_access_prevention": "enforced"}

    _setup(project)

    assert ("update bucket", "--versioning") in project.writes
    assert not any(entry[0] == "create bucket" for entry in project.writes)


def test_a_failure_before_the_confirmation_changes_nothing() -> None:
    project = FakeProject()
    project.enabled.add("compute.googleapis.com")
    project.overrides["compute instances list"] = gke_project.Result(1, "", "PERMISSION_DENIED")
    lines: list[str] = []

    assert _setup(project, lines) == 1

    assert project.writes == []
    assert lines[-1] == "Nothing changed; the spend limit was not checked."


def test_malformed_json_ends_with_a_message_and_the_status_line() -> None:
    project = FakeProject()
    project.overrides["projects describe"] = gke_project.Result(0, "{not json", "")
    lines: list[str] = []

    assert _setup(project, lines) == 1

    assert "gcloud projects describe synthetic-project answered with malformed JSON" in lines
    assert lines[-1] == "Nothing changed; the spend limit was not checked."


def test_a_command_receives_its_text_input_and_otherwise_an_empty_input() -> None:
    echo = [sys.executable, "-c", "import sys; sys.stdout.write(sys.stdin.read())"]
    assert gke_project.run_command(echo, "synthetic input").stdout == "synthetic input"
    assert gke_project.run_command(echo).stdout == ""


def test_a_missing_command_is_reported_without_a_traceback() -> None:
    result = gke_project.run_command(["heartwood-command-that-does-not-exist"])

    assert result.returncode == 127
    assert "not installed" in result.stderr

    lines: list[str] = []
    setup = gke_project.Setup(
        gke_project.Options(project=_PROJECT),
        gke_project.Gcloud(lambda _arguments: result),
        FakeProject().api,
        lambda _prompt: "y",
        lines.append,
        {},
    )

    assert setup.run() == 1
    assert "not installed" in lines[0]
    assert lines[-1] == "Nothing changed; the spend limit was not checked."


def _instance(name: str, machine: str, status: str = "RUNNING", **extra: Any) -> dict[str, Any]:  # noqa: ANN401
    return {
        "name": name,
        "machineType": f"https://compute.googleapis.com/compute/v1/projects/p/zones/us-central1-a/machineTypes/{machine}",
        "zone": "https://compute.googleapis.com/compute/v1/projects/p/zones/us-central1-a",
        "status": status,
        **extra,
    }


def test_the_cost_estimate_adds_list_prices_and_reports_what_it_cannot_estimate() -> None:
    clusters = [
        {
            "name": "heartwood-reference",
            "location": "us-central1-a",
            "nodePools": [
                {"name": "system", "config": {"machineType": "e2-standard-4"}},
                {"name": "gpu", "config": {"machineType": "g2-standard-8", "spot": True}},
            ],
        }
    ]
    node_labels = {
        "goog-k8s-cluster-name": "heartwood-reference",
        "goog-k8s-node-pool-name": "system",
    }
    instances = [
        _instance("node", "e2-standard-4", labels=node_labels),
        _instance("gpu", "g2-standard-8", scheduling={"provisioningModel": "SPOT"}),
        _instance("stopped", "g2-standard-8", status="TERMINATED"),
        _instance("unknown", "n2-standard-2"),
    ]
    disks = [
        {
            "name": "boot",
            "sizeGb": "100",
            "type": "x/diskTypes/pd-balanced",
            "zone": "x/zones/us-central1-a",
        },
        {
            "name": "data",
            "sizeGb": "73",
            "type": "x/diskTypes/pd-standard",
            "zone": "x/zones/us-central1-a",
        },
        {
            "name": "fast",
            "sizeGb": "10",
            "type": "x/diskTypes/pd-ssd",
            "zone": "x/zones/us-central1-a",
        },
    ]
    addresses = [
        {"name": "ingress", "address": "203.0.113.1", "status": "IN_USE"},
        {"name": "spare", "address": "203.0.113.2", "status": "RESERVED"},
    ]
    rules = [{"name": "gateway", "region": "x/regions/us-central1"}]

    items = gke_project.estimate(clusters, instances, disks, addresses, rules)

    hourly = {
        item.description.split(" (")[0].strip(): item.hourly for item in items if item.counted
    }
    assert hourly == {
        "Cluster heartwood-reference": 0.10,
        "VM node": 0.134012,
        "VM gpu": 0.510832,
        "VM stopped": 0.0,
        "VM unknown": None,
        "Disk boot": pytest.approx(100 * 0.10 / 730),
        "Disk data": pytest.approx(73 * 0.04 / 730),
        "Disk fast": None,
        "Address ingress": 0.005,
        "Address spare": 0.01,
        "Forwarding rule gateway": 0.025,
    }
    pools = [item.description for item in items if not item.counted]
    assert pools == [
        "  Node pool system: e2-standard-4, 1 node running",
        "  Node pool gpu: g2-standard-8 spot, 0 nodes running",
    ]


def test_the_cost_check_prints_totals_and_the_latest_cost_line() -> None:
    project = FakeProject()
    project.enabled.update({"compute.googleapis.com", "container.googleapis.com"})
    project.instances = [_instance("vm", "e2-standard-4"), _instance("other", "n2-standard-2")]
    lines: list[str] = []
    entry = {"timestamp": "2026-12-16T10:00:00Z", "textPayload": "Cost 12.5, budget 1000.0."}

    def runner(arguments: list[str]) -> Any:  # noqa: ANN401
        if arguments[1:3] == ["compute", "disks"] or arguments[1:3] == ["compute", "addresses"]:
            return gke_project.Result(0, "[]", "")
        if arguments[1:3] == ["compute", "forwarding-rules"]:
            return gke_project.Result(0, "[]", "")
        if arguments[1:3] == ["logging", "read"]:
            return gke_project.Result(0, json.dumps([entry]), "")
        return project(arguments)

    assert gke_project.cost(_PROJECT, gke_project.Gcloud(runner), project.api, lines.append) == 0

    assert "Total: 0.1340 USD per hour, 96.49 USD per 30 days." in lines
    assert "Not estimated and not included: 1 resource." in lines
    assert lines[-1] == "Spend limit function, 2026-12-16T10:00:00Z: Cost 12.5, budget 1000.0."
    assert project.writes == []


def test_a_new_key_that_cannot_be_deleted_is_reported_with_the_original_error(
    tmp_path: Path,
) -> None:
    project = FakeProject()
    project.encryption_fails = True
    project.key_delete_fails = True
    lines: list[str] = []

    status = _setup(
        project, lines, encrypt_to=tmp_path / "recipient.pem", output=tmp_path / "k.pem"
    )

    assert status == 1
    assert len(project.keys) == 1
    message = next(line for line in lines if "unable to load certificate" in line)
    assert f"The new key {project.keys[0]} remains and must be deleted" in message
    assert not any(line.startswith("Deleted the key") for line in lines)
    assert not project.plain_keys[0].parent.exists()


def test_a_dns_zone_is_granted_to_the_operator_on_that_zone_only() -> None:
    project = FakeProject()
    project.zones["heartwood"]["bindings"] = [
        {"role": "roles/dns.reader", "members": ["user:other@example.org"]}
    ]
    lines: list[str] = []

    assert _setup(project, lines, dns_zone="heartwood") == 0

    assert f"  - grant roles/dns.admin to {_OPERATOR} on the managed zone heartwood" in lines
    bindings = project.zones["heartwood"]["bindings"]
    assert {"role": "roles/dns.admin", "members": [_OPERATOR]} in bindings
    assert {"role": "roles/dns.reader", "members": ["user:other@example.org"]} in bindings
    assert "roles/dns.admin" not in _granted(project, _OPERATOR)
    assert not [entry for entry in project.writes if entry[0] == "project removal"]

    project.writes.clear()
    assert _setup(project, dns_zone="heartwood") == 0
    assert project.writes == []


def test_a_project_dns_role_of_the_operator_is_replaced_by_the_zone_grant() -> None:
    project = FakeProject()
    assert project.policy is not None
    project.policy["bindings"].append({"role": "roles/dns.admin", "members": [_OPERATOR]})
    lines: list[str] = []

    assert _setup(project, lines, dns_zone="heartwood") == 0

    removal = (
        f"  - remove roles/dns.admin of {_OPERATOR} on the project, which the zone grant replaces"
    )
    assert removal in lines
    kinds = [entry[0] for entry in project.writes]
    assert kinds.index("zone policy") < kinds.index("project removal")
    assert ("project removal", _OPERATOR, "roles/dns.admin") in project.writes


def test_without_a_dns_zone_a_project_dns_role_stays() -> None:
    project = FakeProject()
    assert project.policy is not None
    project.policy["bindings"].append({"role": "roles/dns.admin", "members": [_OPERATOR]})

    assert _setup(project) == 0

    assert not [entry for entry in project.writes if entry[0] in ("project removal", "zone policy")]


def test_a_zone_grant_that_is_held_on_a_second_reading_is_not_reported() -> None:
    project = FakeProject()
    project.zone_conflicts = 1
    original = project._set_zone_policy

    def conflict_then_held(arguments: list[str]) -> Any:  # noqa: ANN401
        result = original(arguments)
        # The concurrent change was the same grant.
        project.zones["heartwood"]["bindings"] = [
            {"role": "roles/dns.admin", "members": [_OPERATOR]}
        ]
        return result

    project._set_zone_policy = conflict_then_held  # type: ignore[method-assign]
    lines: list[str] = []

    assert _setup(project, lines, dns_zone="heartwood") == 0

    assert 10 in project.sleeps
    assert (
        "The IAM policy of the managed zone heartwood changed concurrently; "
        "trying again in 10 seconds."
    ) in lines
    assert not any(line.startswith("Granted") and "managed zone" in line for line in lines)


def test_a_zone_policy_refusal_without_a_change_stops_at_once() -> None:
    project = FakeProject(roles=("roles/owner",))
    gcloud = gke_project.Gcloud(
        project, sleep=project.sleep, clock=project.clock, report=lambda _line: None
    )
    project.overrides["dns managed-zones set-iam-policy"] = gke_project.Result(
        1, "", "PERMISSION_DENIED"
    )
    setup = gke_project.Setup(
        gke_project.Options(project=_PROJECT, dns_zone="heartwood"),
        gcloud,
        project.api,
        lambda _prompt: "y",
        lambda _line: None,
        {},
    )

    with pytest.raises(gke_project.SetupError, match="PERMISSION_DENIED"):
        setup._grant_on_zone(gke_project.Grant(_OPERATOR, "roles/dns.admin"))
    assert project.sleeps == []


def test_a_zone_policy_refusal_after_a_change_waits_and_reads_the_policy_again() -> None:
    project = FakeProject()
    refusals = [gke_project.Result(1, "", "PERMISSION_DENIED")] * 2
    original = project._set_zone_policy

    def refuse_then_set(arguments: list[str]) -> Any:  # noqa: ANN401
        return refusals.pop() if refusals else original(arguments)

    project._set_zone_policy = refuse_then_set  # type: ignore[method-assign]
    lines: list[str] = []

    assert _setup(project, lines, dns_zone="heartwood") == 0

    assert {"role": "roles/dns.admin", "members": [_OPERATOR]} in project.zones["heartwood"][
        "bindings"
    ]
    assert project.sleeps.count(gke_project.SETTLE_PAUSE) == 2
    reads = [
        call for call in project.calls if call[1:4] == ["dns", "managed-zones", "get-iam-policy"]
    ]
    assert len(reads) >= 3


def test_a_concurrent_zone_policy_change_is_read_again_and_kept() -> None:
    project = FakeProject()
    project.zone_conflicts = 1

    assert _setup(project, dns_zone="heartwood") == 0

    assert {"role": "roles/dns.admin", "members": [_OPERATOR]} in project.zones["heartwood"][
        "bindings"
    ]
    assert 10 in project.sleeps


def test_a_missing_dns_zone_stops_before_any_change() -> None:
    project = FakeProject()
    lines: list[str] = []

    assert _setup(project, lines, dns_zone="missing") == 1

    assert project.writes == []
    assert "Nothing changed; the spend limit was not checked." in lines


def test_a_malformed_dns_zone_is_refused() -> None:
    with pytest.raises(SystemExit):
        gke_project.parse(["setup", "--project", _PROJECT, "--dns-zone", "Heart_wood"])


def test_a_caller_without_a_zone_policy_role_receives_dns_admin_with_a_dns_zone() -> None:
    project = FakeProject()
    lines: list[str] = []

    assert _setup(project, lines, dns_zone="heartwood") == 0

    assert "roles/dns.admin" in _granted(project, _CALLER)
    kinds = [entry[0] for entry in project.writes]
    first_caller = next(
        index
        for index, entry in enumerate(project.writes)
        if entry[0] == "project binding" and entry[1] == _CALLER and entry[2] == "roles/dns.admin"
    )
    assert first_caller < kinds.index("zone policy")


def test_an_owner_or_security_admin_receives_no_dns_role() -> None:
    for role in ("roles/owner", "roles/iam.securityAdmin"):
        project = FakeProject(roles=(role,))
        assert _setup(project, dns_zone="heartwood", budget=None) == 0
        assert "roles/dns.admin" not in _granted(project, _CALLER)


def test_a_caller_receives_no_dns_role_when_the_zone_grant_is_in_place() -> None:
    project = FakeProject()
    project.zones["heartwood"]["bindings"] = [{"role": "roles/dns.admin", "members": [_OPERATOR]}]

    assert _setup(project, dns_zone="heartwood") == 0

    assert "roles/dns.admin" not in _granted(project, _CALLER)


def test_the_operator_manages_backups_only_for_a_deployment_with_backups() -> None:
    project = FakeProject()
    assert _setup(project, backup=True, budget=None) == 0
    assert {"roles/gkebackup.viewer", "roles/gkebackup.admin"} <= _granted(project, _OPERATOR)
    assert "gkebackup.googleapis.com" in project.enabled
    project.writes.clear()
    assert _setup(project, backup=True, budget=None) == 0
    assert project.writes == []

    # Omitting both flags preserves the role. Explicit removal keeps listing.
    lines: list[str] = []
    assert _setup(project, lines, budget=None) == 0
    assert project.writes == []
    assert _setup(project, lines, budget=None, backup=False) == 0
    assert project.writes == [("project removal", _OPERATOR, "roles/gkebackup.admin")]
    assert any("which only a deployment with backups needs" in line for line in lines)
    held = gke_project._roles_of(project.policy or {}, _OPERATOR)
    assert "roles/gkebackup.viewer" in held
    assert "roles/gkebackup.admin" not in held


_PLAN = f"projects/{_PROJECT}/locations/us-central1/backupPlans/heartwood-reference"
_NOW = datetime(2026, 12, 17, 12, 0, tzinfo=UTC)


def _plan(**fields: Any) -> dict[str, Any]:  # noqa: ANN401
    return {
        "name": _PLAN,
        "state": "READY",
        "createTime": "2026-12-01T00:00:00.123456789Z",
        "backupSchedule": {"cronSchedule": "17 9 * * *"},
        "protectedNamespaceCount": 2,
        "lastSuccessfulBackupTime": "2026-12-17T09:21:40Z",
        "backups": [
            {
                "name": f"{_PLAN}/backups/a",
                "sizeBytes": str(3 * 2**30),
                "state": "FAILED",
                "createTime": "2026-12-16T09:17:00Z",
            },
            {
                "name": f"{_PLAN}/backups/b",
                "sizeBytes": str(2**30),
                "state": "SUCCEEDED",
                "createTime": "2026-12-17T09:17:00Z",
                "completeTime": "2026-12-17T09:21:40Z",
            },
        ],
        **fields,
    }


def test_the_estimate_prices_the_namespaces_and_the_storage_of_a_backup_plan() -> None:
    plan, stored = gke_project.estimate([], [], [], [], [], [_plan()])
    assert plan.description.startswith("Backup plan heartwood-reference (us-central1, 2 namespaces")
    # 9.00 USD per namespace and month, and 0.045 USD per GiB and month.
    assert plan.hourly == pytest.approx(2 * 9.00 / 730)
    assert round(plan.hourly or 0, 4) == 0.0247
    assert "2 backups of heartwood-reference, 4.00 GiB stored" in stored.description
    assert stored.hourly == pytest.approx(4 * 0.045 / 730)
    # A deactivated plan is not charged for namespaces, and a plan without a backup has none.
    assert gke_project.estimate([], [], [], [], [], [_plan(deactivated=True)])[0].hourly == 0
    empty = _plan(protectedNamespaceCount=None, backups=[])
    assert [item.hourly for item in gke_project.estimate([], [], [], [], [], [empty])] == [0, 0]
    elsewhere = _plan(name=_PLAN.replace("us-central1", "europe-west4"))
    assert gke_project.estimate([], [], [], [], [], [elsewhere])[0].hourly is None


@pytest.mark.parametrize(
    ("schedule", "since", "until", "expected"),
    [
        ("17 9 * * *", "2026-12-17T09:21:00", "2026-12-18T09:16:00", 0),
        ("17 9 * * *", "2026-12-17T09:21:00", "2026-12-18T09:17:00", 1),
        ("17 9 * * *", "2026-12-15T09:21:00", "2026-12-17T12:00:00", 2),
        ("17 9 * * *", "2026-01-01T00:00:00", "2026-12-17T12:00:00", 2),
        ("*/10 * * * *", "2026-12-17T11:45:00", "2026-12-17T12:00:00", 2),
        ("0 3 * * 0", "2026-12-06T03:00:00", "2026-12-17T12:00:00", 1),
        ("0 3 1 * 7", "2026-11-30T00:00:00", "2026-12-07T12:00:00", 2),
        ("30 2 1-7 1,7 *", "2026-01-08T00:00:00", "2026-12-17T12:00:00", 2),
        ("5/20 4 * * *", "2026-12-17T00:00:00", "2026-12-17T04:30:00", 2),
    ],
)
def test_scheduled_times_are_counted_between_two_moments(
    schedule: str, since: str, until: str, expected: int
) -> None:
    first = datetime.fromisoformat(since).replace(tzinfo=UTC)
    last = datetime.fromisoformat(until).replace(tzinfo=UTC)
    assert gke_project.scheduled_times(schedule, first, last) == expected


@pytest.mark.parametrize(
    "schedule", ["daily", "17 9 * *", "61 9 * * *", "17 9 * JAN *", "5-1 * * * *"]
)
def test_a_schedule_outside_the_evaluated_form_is_not_counted(schedule: str) -> None:
    assert gke_project.scheduled_times(schedule, _NOW, _NOW) is None


def test_the_state_of_a_backup_plan_names_what_needs_attention() -> None:
    described = gke_project.plan_state(_plan(), _NOW)
    assert described == [
        "Backup plan heartwood-reference: state READY, schedule 17 9 * * *, 2 backups, "
        "last successful backup 2026-12-17T09:21:40+00:00.",
        "  b: SUCCEEDED, completed 2026-12-17T09:21:40Z",
        "  a: FAILED, completed not yet",
    ]
    stale = gke_project.plan_state(_plan(lastSuccessfulBackupTime="2026-12-15T09:21:40Z"), _NOW)
    assert "no backup succeeded since the last two scheduled times" in stale[-1]
    # A plan that never succeeded counts from its creation.
    never = gke_project.plan_state(_plan(lastSuccessfulBackupTime=None), _NOW)
    assert "last successful backup none" in never[0]
    assert "WARNING" in never[-1]
    paused = _plan(backupSchedule={"cronSchedule": "17 9 * * *", "paused": True})
    assert "the schedule is paused" in gke_project.plan_state(paused, _NOW)[-1]
    assert "deactivated" in gke_project.plan_state(_plan(deactivated=True), _NOW)[-1]
    failed = gke_project.plan_state(_plan(state="FAILED", stateReason="no agent"), _NOW)
    assert failed[1] == "  State reason: no agent"
    # Only the three newest backups are named.
    many = [
        {"name": f"{_PLAN}/backups/{n}", "createTime": f"2026-12-0{n}T00:00:00Z"}
        for n in range(1, 6)
    ]
    names = [
        line.split(":")[0].strip()
        for line in gke_project.plan_state(_plan(backups=many), _NOW)[1:4]
    ]
    assert names == ["5", "4", "3"]


def _backup_api(plans: list[dict[str, Any]], unreachable: bool = False) -> Any:  # noqa: ANN401
    def api(method: str, url: str, body: dict[str, Any] | None) -> Any:  # noqa: ANN401
        assert (method, body) == ("GET", None)
        path = url.removeprefix("https://gkebackup.googleapis.com/v1/")
        if path == f"projects/{_PROJECT}/locations/-/backupPlans":
            listed = [
                {key: value for key, value in plan.items() if key != "backups"} for plan in plans
            ]
            return {
                "backupPlans": listed,
                **({"unreachable": ["europe-west4"]} if unreachable else {}),
            }
        (plan,) = [plan for plan in plans if path == f"{plan['name']}/backups"]
        return {"backups": plan["backups"]}

    return api


def test_the_inventory_lists_backup_plans_with_their_backups_when_the_api_is_enabled() -> None:
    project = FakeProject()
    gcloud = gke_project.Gcloud(project)
    # Without the API, the project holds no plan and nothing is requested.
    assert gke_project.inventory(_PROJECT, gcloud, project.api).plans == []
    assert project.requests == []
    project.enabled.add("gkebackup.googleapis.com")
    found = gke_project.inventory(_PROJECT, gcloud, _backup_api([_plan()]))
    assert [plan["name"] for plan in found.plans] == [_PLAN]
    assert len(found.plans[0]["backups"]) == 2


def test_an_inventory_that_cannot_list_every_backup_plan_fails() -> None:
    project = FakeProject()
    project.enabled.add("gkebackup.googleapis.com")
    gcloud = gke_project.Gcloud(project)

    def denied(method: str, url: str, _: dict[str, Any] | None) -> Any:  # noqa: ANN401
        raise gke_project.SetupError(f"{method} {url} answered 403: denied")

    for api in (denied, _backup_api([_plan()], unreachable=True)):
        with pytest.raises(gke_project.SetupError, match=r"roles/gkebackup\.viewer"):
            gke_project.inventory(_PROJECT, gcloud, api)


def test_the_cost_check_shows_the_plans_and_warns_about_a_stale_backup() -> None:
    project = FakeProject()
    project.enabled.add("gkebackup.googleapis.com")
    lines: list[str] = []
    plan = _plan(lastSuccessfulBackupTime="2026-12-14T09:21:40Z")

    def runner(arguments: list[str]) -> Any:  # noqa: ANN401
        if arguments[1:3] == ["logging", "read"]:
            return gke_project.Result(1, "", "denied")
        return project(arguments)

    gke_project.cost(
        _PROJECT, gke_project.Gcloud(runner), _backup_api([plan]), lines.append, now=lambda: _NOW
    )
    text = "\n".join(lines)
    assert "Backup plan heartwood-reference (us-central1, 2 namespaces" in text
    assert "Total: 0.0249 USD per hour" in text
    assert "WARNING: no backup succeeded since the last two scheduled times" in text


# Deployments from GitHub.

_DEPLOYMENT_EMAIL = f"heartwood-deployment{_SUFFIX}"
_DEPLOYMENT_FUNCTION = f"serviceAccount:heartwood-deployment-function{_SUFFIX}"
_PRINCIPALS = (
    f"principalSet://iam.googleapis.com/projects/{_NUMBER}/locations/global/"
    "workloadIdentityPools/github/attribute.environment/dev"
)
_CONDITION = (
    "assertion.repository_id == '1292868982' && "
    "assertion.repository_owner_id == '286150337' && "
    "assertion.environment == 'dev' && "
    "assertion.ref == 'refs/heads/main' && "
    "assertion.job_workflow_ref == "
    "'SchmiedmayerLab/heartwood/.github/workflows/platform-deployment.yml@refs/heads/main' && "
    "assertion.workflow_ref == "
    "'SchmiedmayerLab/heartwood/.github/workflows/continuous-deployment.yml@refs/heads/main'"
)


def test_the_provider_accepts_exactly_the_deployment_workflow_of_the_environment() -> None:
    assert gke_project.provider_condition("dev") == _CONDITION
    assert gke_project.DEPLOYMENT_ENVIRONMENTS == {
        "dev": ("refs/heads/main", ".github/workflows/continuous-deployment.yml")
    }
    with pytest.raises(SystemExit):
        gke_project.parse(["setup", "--project", _PROJECT, "--deployment", "prod"])


def test_a_refusal_after_a_new_grant_is_retried_until_the_grant_applies() -> None:
    project = FakeProject(roles=("roles/owner",))
    project.pool_refusals = 2
    lines: list[str] = []

    assert _setup(project, lines, deployment="dev", budget=None) == 0

    assert project.pool is not None
    waits = [line for line in lines if line.startswith("Waiting for Google Cloud")]
    assert len(waits) == 2
    assert project.sleeps.count(gke_project.SETTLE_PAUSE) == 2


def test_a_refusal_that_outlasts_the_settling_time_stops_the_setup() -> None:
    project = FakeProject(roles=("roles/owner",))
    project.pool_refusals = 1000
    lines: list[str] = []

    assert _setup(project, lines, deployment="dev", budget=None) == 1

    assert project.pool is None
    waited = sum(pause for pause in project.sleeps if pause == gke_project.SETTLE_PAUSE)
    assert waited == gke_project.SETTLE_SECONDS
    assert any("PERMISSION_DENIED" in line for line in lines)
    assert "The deployment function is NOT deployed; the command can be run again." in lines


def test_a_refusal_without_a_change_in_the_run_stops_at_once() -> None:
    project = FakeProject()
    gcloud = gke_project.Gcloud(
        project, sleep=project.sleep, clock=project.clock, report=lambda _line: None
    )
    project.overrides["services enable"] = gke_project.Result(1, "", "PERMISSION_DENIED")

    with pytest.raises(gke_project.SetupError, match="PERMISSION_DENIED"):
        gcloud.output("services", "enable", "sts.googleapis.com")
    assert project.sleeps == []


def test_a_deployment_setup_creates_the_trust_the_identities_and_the_function() -> None:
    project = FakeProject(roles=("roles/owner",))
    lines: list[str] = []
    assert _setup(project, lines, deployment="dev", budget=None) == 0
    assert "sts.googleapis.com" in project.enabled
    assert project.provider == {
        "state": "ACTIVE",
        "attributeCondition": _CONDITION,
        "attributeMapping": {
            "google.subject": "assertion.sub",
            "attribute.environment": "assertion.environment",
        },
        "oidc": {"issuerUri": "https://token.actions.githubusercontent.com"},
    }
    assert project.role == {
        "name": f"projects/{_PROJECT}/roles/heartwoodDeploymentFunction",
        "stage": "GA",
        "includedPermissions": ["container.clusters.connect", "container.clusters.get"],
    }
    for name in (
        "heartwood-deployment",
        "heartwood-deployment-function",
        "heartwood-deployment-build",
    ):
        assert f"{name}{_SUFFIX}" in project.accounts
    # The function's account holds the custom role and no other, and the identity that
    # GitHub acts as holds no project role at all.
    assert _granted(project, _DEPLOYMENT_FUNCTION) == {
        f"projects/{_PROJECT}/roles/heartwoodDeploymentFunction"
    }
    assert _granted(project, f"serviceAccount:{_DEPLOYMENT_EMAIL}") == set()
    assert _granted(project, f"serviceAccount:heartwood-deployment-build{_SUFFIX}") == {
        "roles/cloudbuild.builds.builder"
    }
    assert (
        "account binding",
        _DEPLOYMENT_EMAIL,
        _PRINCIPALS,
        "roles/iam.workloadIdentityUser",
        "",
    ) in (project.writes)
    assert project.invokers == [f"serviceAccount:{_DEPLOYMENT_EMAIL}"]
    # No key is created for any account.
    assert not any(entry[0] == "create key" for entry in project.writes)
    arguments = project.deployment_arguments
    assert "--trigger-http" in arguments
    assert "--no-allow-unauthenticated" in arguments
    assert "--entry-point=deployment" in arguments
    assert _flag(arguments, "service-account") == f"heartwood-deployment-function{_SUFFIX}"
    assert dict(item.split("=", 1) for item in _flag(arguments, "set-env-vars").split(",")) == {
        "DEPLOYMENT_ENVIRONMENT": "dev",
        "DEPLOYMENT_PROJECT": _PROJECT,
        "DEPLOYMENT_CLUSTER_LOCATION": "us-central1-a",
        "DEPLOYMENT_CLUSTER": "heartwood-reference",
        "DEPLOYMENT_REPOSITORY": "SchmiedmayerLab/heartwood",
        "DEPLOYMENT_REPOSITORY_ID": "1292868982",
        "DEPLOYMENT_SOURCE_REF": "refs/heads/main",
    }
    # The function is deployed as main.py next to the record parser it imports.
    gke = _TOOLS.parent / "infrastructure/gke"
    assert project.deployment_files == {
        "main.py": (gke / "deployment/function.py").read_bytes(),
        "requirements.txt": (gke / "deployment/requirements.txt").read_bytes(),
        "publish_images.py": (_TOOLS / "publish_images.py").read_bytes(),
    }
    provider = (
        f"projects/{_NUMBER}/locations/global/workloadIdentityPools/github/providers/heartwood"
    )
    assert f"  WORKLOAD_IDENTITY_PROVIDER={provider}" in lines
    assert f"  DEPLOYMENT_SERVICE_ACCOUNT={_DEPLOYMENT_EMAIL}" in lines
    assert "  DEPLOYMENT_FUNCTION_URL=https://heartwood-deployment-abc123-uc.a.run.app" in lines
    assert lines[-1] == "The deployment function for the environment dev is deployed."

    # A second run changes nothing.
    project.writes.clear()
    assert _setup(project, deployment="dev", budget=None) == 0
    assert project.writes == []


def test_the_plan_names_the_condition_before_anything_changes() -> None:
    project = FakeProject(roles=("roles/owner",))
    lines: list[str] = []
    assert _setup(project, lines, answer="n", deployment="dev", budget=None) == 0
    assert project.writes == []
    text = "\n".join(lines)
    assert "create the workload identity pool github" in text
    assert f"with the condition {_CONDITION}" in text
    assert "create the role heartwoodDeploymentFunction with container.clusters.connect" in text
    assert f"let only {_DEPLOYMENT_EMAIL} invoke it" in text
    assert f"grant roles/iam.workloadIdentityUser to {_PRINCIPALS} on {_DEPLOYMENT_EMAIL}" in text


def test_a_provider_with_another_condition_is_updated_to_the_exact_one() -> None:
    project = FakeProject(roles=("roles/owner",))
    assert _setup(project, deployment="dev", budget=None) == 0
    assert project.provider is not None
    project.provider["attributeCondition"] = "assertion.repository == 'SchmiedmayerLab/heartwood'"
    project.writes.clear()
    assert _setup(project, deployment="dev", budget=None) == 0
    assert project.writes == [("update-oidc", _CONDITION)]


def test_a_role_with_other_permissions_is_brought_back_to_its_two() -> None:
    project = FakeProject(roles=("roles/owner",))
    assert _setup(project, deployment="dev", budget=None) == 0
    assert project.role is not None
    project.role["includedPermissions"].append("container.secrets.get")
    project.writes.clear()
    assert _setup(project, deployment="dev", budget=None) == 0
    assert project.writes == [
        ("update role", "container.clusters.connect", "container.clusters.get")
    ]


def test_other_invokers_of_the_function_are_removed() -> None:
    project = FakeProject(roles=("roles/owner",))
    assert _setup(project, deployment="dev", budget=None) == 0
    project.invokers.append("allUsers")
    lines: list[str] = []
    assert _setup(project, lines, deployment="dev", budget=None) == 0
    assert project.invokers == [f"serviceAccount:{_DEPLOYMENT_EMAIL}"]
    assert "Removed roles/run.invoker of allUsers on the function heartwood-deployment." in lines


@pytest.mark.parametrize(
    ("resource", "state", "message"),
    [
        ("pool", {"state": "DELETED"}, "workload identity pool github"),
        ("provider", {"state": "DELETED"}, "provider heartwood"),
        ("provider", {"disabled": True}, "provider heartwood"),
        ("role", {"deleted": True}, "role heartwoodDeploymentFunction"),
        (
            "provider",
            {"oidc": {"allowedAudiences": ["other"]}},
            "allowed audiences or signing keys",
        ),
        ("provider", {"oidc": {"jwksJson": "{}"}}, "allowed audiences or signing keys"),
    ],
)
def test_a_deleted_disabled_or_widened_trust_stops_the_setup_before_any_change(
    resource: str, state: dict[str, Any], message: str
) -> None:
    project = FakeProject(roles=("roles/owner",))
    assert _setup(project, deployment="dev", budget=None) == 0
    getattr(project, resource).update(state)
    project.writes.clear()
    lines: list[str] = []
    assert _setup(project, lines, deployment="dev", budget=None) == 1
    assert project.writes == []
    assert message in lines[0]


def test_a_function_that_does_not_deploy_fails_the_setup_and_grants_no_invoker() -> None:
    project = FakeProject(roles=("roles/owner",))
    project.deployment_failures = 1000
    lines: list[str] = []
    assert _setup(project, lines, deployment="dev", budget=None) == 1
    assert project.invokers == []
    assert not any(line.startswith("  DEPLOYMENT_FUNCTION_URL") for line in lines)
    assert lines[-1] == "The deployment function is NOT deployed; the command can be run again."
    # The next run completes the setup.
    project.deployment_failures = 0
    assert _setup(project, deployment="dev", budget=None) == 0
    assert project.invokers == [f"serviceAccount:{_DEPLOYMENT_EMAIL}"]


def test_a_caller_without_owner_receives_the_roles_for_the_deployment_setup() -> None:
    project = FakeProject()
    assert _setup(project, deployment="dev", budget=None) == 0
    assert _granted(project, _CALLER) >= {
        "roles/iam.workloadIdentityPoolAdmin",
        "roles/iam.roleAdmin",
        "roles/run.admin",
    }


def test_the_spend_limit_and_the_deployment_function_are_set_up_together() -> None:
    project = FakeProject(roles=("roles/owner",))
    lines: list[str] = []
    assert _setup(project, lines, deployment="dev") == 0
    assert project.function is not None
    assert project.deployment_function is not None
    assert "The spend limit of 1000 USD per month is active." in lines
    assert lines[-1] == "The deployment function for the environment dev is deployed."
    # Without the option, a later run leaves the deployment setup as it is.
    project.writes.clear()
    assert _setup(project) == 0
    assert project.writes == []


def test_the_deployed_source_of_the_spend_limit_function_keeps_its_label() -> None:
    arguments = gke_project._deploy_arguments(_PROJECT, Path("function"))
    assert gke_project._function_hash(gke_project.LIMIT_FILES, arguments) == (
        _label_of_the_files_in_their_directory(arguments)
    )


def _label_of_the_files_in_their_directory(arguments: list[str]) -> str:
    digest = hashlib.sha256()
    source = _TOOLS.parent / "infrastructure/gke/spend-limit"
    for name in ("main.py", "requirements.txt"):
        digest.update(name.encode() + b"\0" + (source / name).read_bytes() + b"\0")
    digest.update("\0".join(arguments).encode())
    return digest.hexdigest()[:32]


def test_a_command_that_runs_out_of_time_fails_with_status_124(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def expire(arguments: list[str], **_options: Any) -> Any:  # noqa: ANN401
        raise gke_project.subprocess.TimeoutExpired(arguments, gke_project.COMMAND_TIMEOUT)

    monkeypatch.setattr(gke_project.subprocess, "run", expire)

    result = gke_project.run_command(["gcloud", "functions", "deploy"])

    assert result.returncode == 124
    assert str(gke_project.COMMAND_TIMEOUT) in result.stderr


def test_a_new_account_that_is_not_found_yet_is_retried() -> None:
    project = FakeProject()
    missing = [f"NOT_FOUND: Service account {_OPERATOR_EMAIL} does not exist."] * 2
    original = project._bind_account

    def not_found_then_bind(arguments: list[str]) -> Any:  # noqa: ANN401
        return project._fail(missing.pop()) if missing else original(arguments)

    project._bind_account = not_found_then_bind  # type: ignore[method-assign]
    lines: list[str] = []

    assert _setup(project, lines) == 0

    assert project.sleeps.count(gke_project.SETTLE_PAUSE) == 2
    assert (
        f"Granted roles/iam.serviceAccountTokenCreator to {_CALLER} on {_OPERATOR_EMAIL}." in lines
    )


def test_a_refusal_of_the_first_change_stops_the_setup_at_once() -> None:
    project = FakeProject()
    project.overrides["services enable"] = gke_project.Result(1, "", "PERMISSION_DENIED")
    lines: list[str] = []

    assert _setup(project, lines) == 1

    assert project.sleeps == []
    assert not any(line.startswith("Waiting for Google Cloud") for line in lines)
    assert [call[1:3] for call in project.calls].count(["services", "enable"]) == 1


def test_a_missing_pubsub_agent_is_waited_for_briefly_and_the_setup_continues() -> None:
    project = FakeProject()
    original = project._bind_account

    def without_agent(arguments: list[str]) -> Any:  # noqa: ANN401
        if f"--member={_AGENT}" in arguments:
            return project._fail(f"INVALID_ARGUMENT: Service account {_AGENT} does not exist.")
        return original(arguments)

    project._bind_account = without_agent  # type: ignore[method-assign]
    lines: list[str] = []

    assert _setup(project, lines) == 0

    # The account was just created, so the binding waits, but only for the short bound.
    waited = sum(pause for pause in project.sleeps if pause == gke_project.SETTLE_PAUSE)
    assert waited == gke_project.AGENT_LIMIT
    assert any(line.endswith("The Pub/Sub service agent binding was not added.") for line in lines)
    assert lines[-1] == "The spend limit of 1000 USD per month is active."


def test_a_key_of_a_new_operator_that_is_not_found_yet_is_created_after_a_wait(
    tmp_path: Path,
) -> None:
    project = FakeProject()
    missing = [f"NOT_FOUND: Service account {_OPERATOR_EMAIL} does not exist."]
    original = project._keys

    def not_found_then_create(arguments: list[str]) -> Any:  # noqa: ANN401
        if arguments[3] == "create" and missing:
            return project._fail(missing.pop())
        return original(arguments)

    project._keys = not_found_then_create  # type: ignore[method-assign]
    output = tmp_path / "credentials.pem"

    assert _setup(project, encrypt_to=tmp_path / "recipient.pem", output=output) == 0

    assert output.read_text(encoding="utf-8") == "encrypted key"
    assert project.sleeps.count(gke_project.SETTLE_PAUSE) == 1


def test_the_settling_time_counts_from_the_last_change_across_calls() -> None:
    project = FakeProject()
    gcloud = gke_project.Gcloud(
        project, sleep=project.sleep, clock=project.clock, report=lambda _line: None
    )
    project.overrides["services enable"] = gke_project.Result(1, "", "PERMISSION_DENIED")
    gcloud.changed()

    for _ in range(2):
        with pytest.raises(gke_project.SetupError, match="PERMISSION_DENIED"):
            gcloud.output("services", "enable", "sts.googleapis.com")
    # The second call waits no more, because the time since the change is spent.
    assert sum(project.sleeps) == gke_project.SETTLE_SECONDS

    gcloud.changed()
    with pytest.raises(gke_project.SetupError, match="PERMISSION_DENIED"):
        gcloud.output("services", "enable", "sts.googleapis.com")
    assert sum(project.sleeps) == 2 * gke_project.SETTLE_SECONDS


# The GKE qualification from GitHub.

_QUALIFICATION_EMAIL = f"heartwood-qualification{_SUFFIX}"
_QUALIFICATION = f"serviceAccount:{_QUALIFICATION_EMAIL}"
_NODES = f"serviceAccount:heartwood-reference-nodes{_SUFFIX}"
_QUALIFICATION_PRINCIPALS = (
    f"principalSet://iam.googleapis.com/projects/{_NUMBER}/locations/global/"
    "workloadIdentityPools/github/attribute.environment/gke-qualification"
)
_QUALIFICATION_CONDITION = (
    "assertion.repository_id == '1292868982' && "
    "assertion.repository_owner_id == '286150337' && "
    "assertion.environment == 'gke-qualification' && "
    "assertion.ref == 'refs/heads/main' && "
    "assertion.job_workflow_ref == "
    "'SchmiedmayerLab/heartwood/.github/workflows/gke-qualification.yml@refs/heads/main' && "
    "assertion.workflow_ref == "
    "'SchmiedmayerLab/heartwood/.github/workflows/gke-qualification.yml@refs/heads/main'"
)


def test_the_qualification_provider_accepts_exactly_the_qualification_workflow_on_main() -> None:
    assert gke_project.provider_condition("gke-qualification") == _QUALIFICATION_CONDITION
    assert gke_project.provider_name("gke-qualification") == "heartwood-qualification"
    assert gke_project.provider_name("dev") == "heartwood"


def test_a_qualification_setup_creates_the_trust_the_identity_and_the_registry() -> None:
    project = FakeProject(roles=("roles/owner",))
    lines: list[str] = []
    assert _setup(project, lines, qualification=True, budget=None) == 0
    assert {"sts.googleapis.com", "artifactregistry.googleapis.com"} <= project.enabled
    assert project.providers == {
        "heartwood-qualification": {
            "state": "ACTIVE",
            "attributeCondition": _QUALIFICATION_CONDITION,
            "attributeMapping": {
                "google.subject": "assertion.sub",
                "attribute.environment": "assertion.environment",
            },
            "oidc": {"issuerUri": "https://token.actions.githubusercontent.com"},
        }
    }
    assert project.roles == {
        "heartwoodQualification": {
            "name": f"projects/{_PROJECT}/roles/heartwoodQualification",
            "stage": "GA",
            "includedPermissions": ["container.clusters.connect", "container.clusters.get"],
        },
        gke_project.REGISTRY_POLICY_ROLE: {
            "name": f"projects/{_PROJECT}/roles/{gke_project.REGISTRY_POLICY_ROLE}",
            "stage": "GA",
            "includedPermissions": list(gke_project.REGISTRY_POLICY_PERMISSIONS),
        },
    }
    assert _QUALIFICATION_EMAIL in project.accounts
    # The identity holds the custom role on the project and writes to the repository only.
    assert _granted(project, _QUALIFICATION) == {
        f"projects/{_PROJECT}/roles/heartwoodQualification"
    }
    assert (
        "account binding",
        _QUALIFICATION_EMAIL,
        _QUALIFICATION_PRINCIPALS,
        "roles/iam.workloadIdentityUser",
        "",
    ) in project.writes
    assert ("registry binding", _QUALIFICATION, "roles/artifactregistry.writer") in project.writes
    manager = f"projects/{_PROJECT}/roles/{gke_project.REGISTRY_POLICY_ROLE}"
    assert ("registry binding", _OPERATOR, manager) in project.writes
    assert manager not in _granted(project, _OPERATOR)
    # Setup does not assume a node identity from its name; deployment verifies and binds it.
    assert not any(entry[:2] == ("registry binding", _NODES) for entry in project.writes)
    assert _granted(project, _NODES) == set()
    assert project.registry == {
        "format": "DOCKER",
        "cleanupPolicies": {
            "delete-after-14-days": {
                "name": "delete-after-14-days",
                "action": {"type": "Delete"},
                "condition": {"tagState": "any", "olderThan": "14d"},
            }
        },
        "cleanupPolicyDryRun": False,
    }
    assert not any(entry[0] == "create key" for entry in project.writes)
    # No deployment identity or function comes with the qualification.
    assert f"heartwood-deployment{_SUFFIX}" not in project.accounts
    assert project.deployment_function is None
    provider = (
        f"projects/{_NUMBER}/locations/global/workloadIdentityPools/github/providers/"
        "heartwood-qualification"
    )
    variables = lines[lines.index("Variables of the GitHub environment gke-qualification:") :]
    assert variables[1:7] == [
        f"  WORKLOAD_IDENTITY_PROVIDER={provider}",
        f"  QUALIFICATION_SERVICE_ACCOUNT={_QUALIFICATION_EMAIL}",
        f"  QUALIFICATION_REGISTRY=us-central1-docker.pkg.dev/{_PROJECT}/heartwood-qualification",
        f"  GKE_PROJECT={_PROJECT}",
        "  GKE_LOCATION=us-central1-a",
        "  GKE_CLUSTER=heartwood-reference",
    ]
    assert lines[-1] == "The environment gke-qualification can sign in to the project."

    # A second run changes nothing.
    project.writes.clear()
    assert _setup(project, qualification=True, budget=None) == 0
    assert project.writes == []


def test_the_qualification_plan_names_every_change_before_anything_changes() -> None:
    project = FakeProject(roles=("roles/owner",))
    lines: list[str] = []
    assert _setup(project, lines, answer="n", qualification=True, budget=None) == 0
    assert project.writes == []
    text = "\n".join(lines)
    for expected in (
        "create the workload identity pool github",
        "create the provider heartwood-qualification of the pool for tokens of "
        "https://token.actions.githubusercontent.com with the condition "
        + _QUALIFICATION_CONDITION,
        "create the role heartwoodQualification with container.clusters.connect and "
        "container.clusters.get",
        f"create the service account {_QUALIFICATION_EMAIL}",
        f"grant projects/{_PROJECT}/roles/heartwoodQualification to {_QUALIFICATION} "
        "on the project",
        f"grant roles/iam.workloadIdentityUser to {_QUALIFICATION_PRINCIPALS} "
        f"on {_QUALIFICATION_EMAIL}",
        "create the Docker repository heartwood-qualification of Artifact Registry in us-central1",
        "let the repository heartwood-qualification delete images 14 days after they were pushed",
        f"grant roles/artifactregistry.writer to {_QUALIFICATION} on the repository "
        "heartwood-qualification",
    ):
        assert expected in text


def test_deployments_and_the_qualification_share_the_pool_with_a_provider_each() -> None:
    project = FakeProject(roles=("roles/owner",))
    lines: list[str] = []
    assert _setup(project, lines, deployment="dev", qualification=True, budget=None) == 0
    assert [entry for entry in project.writes if entry[0] == "create pool"] == [
        ("create pool", "github")
    ]
    assert {name: item["attributeCondition"] for name, item in project.providers.items()} == {
        "heartwood": _CONDITION,
        "heartwood-qualification": _QUALIFICATION_CONDITION,
    }
    assert set(project.roles) == {
        "heartwoodDeploymentFunction",
        "heartwoodQualification",
        gke_project.REGISTRY_POLICY_ROLE,
    }
    assert lines[-2:] == [
        "The deployment function for the environment dev is deployed.",
        "The environment gke-qualification can sign in to the project.",
    ]
    # A later run without --qualification leaves the qualification setup as it is.
    project.writes.clear()
    assert _setup(project, deployment="dev", budget=None) == 0
    assert project.writes == []


def test_a_registry_that_only_reports_its_cleanup_is_set_to_delete() -> None:
    project = FakeProject(roles=("roles/owner",))
    assert _setup(project, qualification=True, budget=None) == 0
    assert project.registry is not None
    project.registry["cleanupPolicyDryRun"] = True
    project.writes.clear()
    assert _setup(project, qualification=True, budget=None) == 0
    assert [entry[0] for entry in project.writes] == ["cleanup"]


def test_qualification_setup_before_cluster_delegates_future_node_access() -> None:
    project = FakeProject(roles=("roles/owner",))
    project.accounts.clear()
    lines: list[str] = []
    assert _setup(project, lines, qualification=True, budget=None) == 0
    assert "repository read access during an operator qualification deployment" in "\n".join(lines)
    assert any(line.startswith("  QUALIFICATION_REGISTRY") for line in lines)
    assert lines[-1] == "The environment gke-qualification can sign in to the project."
    manager = f"projects/{_PROJECT}/roles/{gke_project.REGISTRY_POLICY_ROLE}"
    assert ("registry binding", _OPERATOR, manager) in project.writes
    assert not any(entry[:2] == ("registry binding", _NODES) for entry in project.writes)
    project.writes.clear()
    assert _setup(project, qualification=True, budget=None) == 0
    assert project.writes == []


def test_a_cleanup_policy_of_another_age_is_set_again() -> None:
    project = FakeProject(roles=("roles/owner",))
    assert _setup(project, qualification=True, budget=None) == 0
    assert project.registry is not None
    # The API answers in its own form, which counts as current.
    project.registry["cleanupPolicies"] = {
        "delete-after-14-days": {
            "id": "delete-after-14-days",
            "action": "DELETE",
            "condition": {"tagState": "ANY", "olderThan": "1209600s"},
        }
    }
    project.writes.clear()
    assert _setup(project, qualification=True, budget=None) == 0
    assert project.writes == []
    project.registry["cleanupPolicies"]["delete-after-14-days"]["condition"]["olderThan"] = (
        "31536000s"
    )
    assert _setup(project, qualification=True, budget=None) == 0
    assert [entry[0] for entry in project.writes] == ["cleanup"]


def test_a_deleted_qualification_provider_stops_the_setup_before_any_change() -> None:
    project = FakeProject(roles=("roles/owner",))
    assert _setup(project, qualification=True, budget=None) == 0
    project.providers["heartwood-qualification"]["state"] = "DELETED"
    project.writes.clear()
    lines: list[str] = []
    assert _setup(project, lines, qualification=True, budget=None) == 1
    assert project.writes == []
    assert "provider heartwood-qualification" in lines[0]


def test_a_caller_without_owner_receives_the_roles_for_the_qualification_setup() -> None:
    project = FakeProject()
    assert _setup(project, qualification=True, budget=None) == 0
    assert _granted(project, _CALLER) >= {
        "roles/iam.workloadIdentityPoolAdmin",
        "roles/iam.roleAdmin",
        "roles/artifactregistry.admin",
    }


def test_the_qualification_option_is_parsed() -> None:
    assert gke_project.parse(["setup", "--project", _PROJECT, "--qualification"]).qualification
    assert not gke_project.parse(["setup", "--project", _PROJECT]).qualification


def test_a_registry_binding_of_a_new_qualification_identity_waits_until_it_is_found() -> None:
    project = FakeProject(roles=("roles/owner",))
    missing = [f"NOT_FOUND: Service account {_QUALIFICATION_EMAIL} does not exist."] * 2
    original = project._bind_registry

    def not_found_then_bind(arguments: list[str]) -> Any:  # noqa: ANN401
        return project._fail(missing.pop()) if missing else original(arguments)

    project._bind_registry = not_found_then_bind  # type: ignore[method-assign]
    lines: list[str] = []

    assert _setup(project, lines, qualification=True, budget=None) == 0

    assert project.sleeps.count(gke_project.SETTLE_PAUSE) == 2
    assert any(
        line.startswith("Waiting for Google Cloud to apply the changes before gcloud artifacts")
        for line in lines
    )
    assert ("registry binding", _QUALIFICATION, "roles/artifactregistry.writer") in project.writes


def _qualified_project() -> FakeProject:
    """Return a project after a complete qualification setup, with its writes cleared."""
    project = FakeProject(roles=("roles/owner",))
    assert _setup(project, qualification=True, budget=None) == 0
    project.writes.clear()
    project.sleeps.clear()
    return project


def _refuse_once(project: FakeProject, handler: str, when: Callable[[list[str]], bool]) -> None:
    """Let a handler answer NOT_FOUND to its first matching command, as before a change applies."""
    original = getattr(project, handler)
    refused: list[bool] = []

    def refuse(arguments: list[str]) -> Any:  # noqa: ANN401
        if not refused and when(arguments):
            refused.append(True)
            return project._fail("NOT_FOUND: The resource was not found.")
        return original(arguments)

    setattr(project, handler, refuse)


def _waited_once(project: FakeProject, lines: list[str], step: str) -> None:
    assert project.sleeps == [gke_project.SETTLE_PAUSE]
    assert any(
        line.startswith(f"Waiting for Google Cloud to apply the changes before {step}")
        for line in lines
    )


# Each test below changes one thing in a set-up project, so only the mark of that change
# lets the next step wait; the qualification account exists and is not created again.


def test_the_cleanup_policy_of_a_new_repository_waits_until_the_repository_is_found() -> None:
    project = _qualified_project()
    project.registry = None
    _refuse_once(project, "_cleanup", lambda _arguments: True)
    lines: list[str] = []
    assert _setup(project, lines, qualification=True, budget=None) == 0
    _waited_once(project, lines, "gcloud artifacts repositories")
    assert [entry[0] for entry in project.writes][:2] == ["create registry", "cleanup"]


def test_the_first_registry_binding_waits_after_the_cleanup_policy_changed() -> None:
    project = _qualified_project()
    assert project.registry is not None
    project.registry["cleanupPolicyDryRun"] = True
    project.registry_policy["bindings"] = []
    _refuse_once(project, "_bind_registry", lambda _arguments: True)
    lines: list[str] = []
    assert _setup(project, lines, qualification=True, budget=None) == 0
    _waited_once(project, lines, "gcloud artifacts repositories")
    assert ("registry binding", _QUALIFICATION, "roles/artifactregistry.writer") in project.writes


def test_the_operator_registry_policy_binding_waits_after_the_identity_binding() -> None:
    project = _qualified_project()
    project.registry_policy["bindings"] = []
    _refuse_once(project, "_bind_registry", lambda arguments: f"--member={_OPERATOR}" in arguments)
    lines: list[str] = []
    assert _setup(project, lines, qualification=True, budget=None) == 0
    _waited_once(project, lines, "gcloud artifacts repositories")
    assert (
        "registry binding",
        _OPERATOR,
        f"projects/{_PROJECT}/roles/{gke_project.REGISTRY_POLICY_ROLE}",
    ) in project.writes


def test_the_provider_of_a_new_pool_waits_until_the_pool_is_found() -> None:
    project = _qualified_project()
    project.pool = None
    project.providers = {}
    _refuse_once(project, "_providers", lambda arguments: arguments[3] == "create-oidc")
    lines: list[str] = []
    assert _setup(project, lines, qualification=True, budget=None) == 0
    _waited_once(project, lines, "gcloud iam workload-identity-pools")
    assert "heartwood-qualification" in project.providers


def test_the_qualification_role_waits_after_its_provider_was_created() -> None:
    project = _qualified_project()
    project.providers = {}
    del project.roles["heartwoodQualification"]
    _refuse_once(project, "_set_role", lambda _arguments: True)
    lines: list[str] = []
    assert _setup(project, lines, qualification=True, budget=None) == 0
    _waited_once(project, lines, "gcloud iam roles")
    assert "heartwoodQualification" in project.roles


def test_the_grant_of_a_new_qualification_role_waits_until_the_role_is_found() -> None:
    project = _qualified_project()
    role = f"projects/{_PROJECT}/roles/heartwoodQualification"
    del project.roles["heartwoodQualification"]
    assert project.policy is not None
    project.policy["bindings"] = [
        binding for binding in project.policy["bindings"] if binding["role"] != role
    ]
    _refuse_once(project, "_bind_project", lambda _arguments: True)
    lines: list[str] = []
    assert _setup(project, lines, qualification=True, budget=None) == 0
    _waited_once(project, lines, "gcloud projects add-iam-policy-binding")
    assert role in _granted(project, _QUALIFICATION)


def test_setup_creates_persistent_empty_tls_and_provider_secret_containers_once() -> None:
    project = FakeProject()
    lines: list[str] = []
    options: dict[str, Any] = {
        "dns_zone": "public-zone",
        "dns_zone_domain": "dev.example.test",
        "dns_name": "dev.example.test",
        "public_tls": True,
        "provider_client_secret": "institution-provider-client",
        "budget": None,
    }
    assert _setup(project, lines, **options) == 0
    assert set(project.secret_metadata) == {"heartwood-public-tls", "institution-provider-client"}
    assert set(project.roles) == {"heartwoodCertificate", "heartwoodCertificatePolicyManager"}
    assert all("/versions/" not in url for _, url, _ in project.requests)
    assert ("create zone", "public-zone") in project.writes
    assert any("ns-cloud.example.test." in line for line in lines)

    def scope(name: str, versions: bool) -> str:
        resource = f"projects/{_NUMBER}/secrets/{name}"
        secret = (
            "resource.type == 'secretmanager.googleapis.com/Secret' && "
            + f"resource.name == '{resource}'"
        )
        version = (
            "resource.type == 'secretmanager.googleapis.com/SecretVersion' && "
            + f"resource.name.startsWith('{resource}/versions/')"
        )
        return f"({secret}) || ({version})" if versions else secret

    secret_roles = {
        f"projects/{_PROJECT}/roles/heartwoodCertificate": scope("heartwood-public-tls", True),
        f"projects/{_PROJECT}/roles/heartwoodCertificatePolicyManager": scope(
            "heartwood-public-tls", False
        ),
        "roles/secretmanager.secretAccessor": scope("institution-provider-client", True),
    }
    grants = [
        (entry[1], entry[2], entry[3])
        for entry in project.writes
        if entry[0] == "project binding" and entry[2] in secret_roles
    ]
    assert sorted(grants) == sorted(
        (_OPERATOR, role, condition) for role, condition in secret_roles.items()
    )
    assert set(project.roles["heartwoodCertificate"]["includedPermissions"]) == set(
        gke_project.TLS_ROLES["heartwoodCertificate"][1]
    )
    assert set(project.roles["heartwoodCertificatePolicyManager"]["includedPermissions"]) == {
        "secretmanager.secrets.getIamPolicy",
        "secretmanager.secrets.setIamPolicy",
    }
    assert not any(
        "subject/ns/" in member
        for binding in (project.policy or {}).get("bindings", [])
        for member in binding["members"]
    )
    assert sum(entry[0] == "empty secret" for entry in project.writes) == 2
    project.writes.clear()
    assert _setup(project, **options) == 0
    assert project.writes == []


def test_setup_refuses_to_treat_denied_tls_metadata_as_missing() -> None:
    project = FakeProject()
    project.enabled.add("secretmanager.googleapis.com")
    project.metadata_denied = True
    lines: list[str] = []
    assert _setup(project, lines, dns_zone="heartwood", public_tls=True, budget=None) == 1
    assert project.writes == []
    assert any("Cannot verify Secret Manager secret heartwood-public-tls" in line for line in lines)


def test_setup_refuses_a_conflicting_existing_tls_role() -> None:
    project = FakeProject()
    project.enabled.add("iam.googleapis.com")
    project.roles["heartwoodCertificate"] = {
        "name": f"projects/{_PROJECT}/roles/heartwoodCertificate",
        "stage": "GA",
        "includedPermissions": ["secretmanager.secrets.delete"],
    }
    assert _setup(project, dns_zone="heartwood", public_tls=True, budget=None) == 1
    assert project.writes == []


def test_setup_does_not_replace_an_existing_nonexpiring_secret() -> None:
    project = FakeProject()
    project.enabled.add("secretmanager.googleapis.com")
    name = "heartwood-public-tls"
    existing = {
        "name": f"projects/{_NUMBER}/secrets/{name}",
        "versionAliases": {"current": "7"},
        "replication": {"automatic": {}},
    }
    project.secret_metadata[name] = copy.deepcopy(existing)
    assert _setup(project, dns_zone="heartwood", public_tls=True, budget=None) == 0
    assert project.secret_metadata[name] == existing
    assert not any(entry[0] == "empty secret" for entry in project.writes)


def test_setup_refuses_zone_domain_mismatch_without_writes() -> None:
    project = FakeProject()
    project.enabled.add("dns.googleapis.com")
    project.zone_metadata["heartwood"] = {
        "name": "heartwood",
        "visibility": "public",
        "dnsName": "other.example.test.",
    }
    assert (
        _setup(project, dns_zone="heartwood", dns_zone_domain="dev.example.test", budget=None) == 1
    )
    assert project.writes == []


def test_metadata_after_enablement_preserves_existing_resources() -> None:
    project = FakeProject()
    # The disabled APIs hide existing metadata until they are enabled.
    project.secret_metadata["heartwood-public-tls"] = {
        "name": f"projects/{_NUMBER}/secrets/heartwood-public-tls",
        "replication": {"automatic": {}},
        "versionAliases": {"current": "7"},
    }
    project.zone_metadata["heartwood"] = {
        "name": "heartwood",
        "dnsName": "example.test.",
        "visibility": "public",
        "nameServers": ["ns-cloud.example.test."],
    }
    for name, (_, permissions) in gke_project.TLS_ROLES.items():
        project.roles[name] = {
            "name": f"projects/{_PROJECT}/roles/{name}",
            "stage": "GA",
            "includedPermissions": list(permissions),
        }
    assert (
        _setup(
            project,
            dns_zone="heartwood",
            dns_zone_domain="example.test",
            public_tls=True,
            budget=None,
        )
        == 0
    )
    assert not any(
        entry[0] in {"empty secret", "create role", "create zone"} for entry in project.writes
    )
    assert "roles/iam.roleAdmin" not in _granted(project, _CALLER)


def test_conditional_dns_and_backup_grants_are_preserved() -> None:
    project = FakeProject()
    assert project.policy is not None
    # Setup must only replace the unconditional DNS and backup grants.
    for role in ("roles/dns.admin", "roles/gkebackup.admin"):
        project.policy["bindings"].extend(
            [
                {"role": role, "members": [_OPERATOR]},
                {
                    "role": role,
                    "members": [_OPERATOR],
                    "condition": {
                        "title": "independent",
                        "expression": "request.time < timestamp('2030-01-01T00:00:00Z')",
                    },
                },
            ]
        )
    assert _setup(project, dns_zone="heartwood", backup=False, budget=None) == 0
    for role in ("roles/dns.admin", "roles/gkebackup.admin"):
        assert [
            binding["condition"]["title"]
            for binding in project.policy["bindings"]
            if binding["role"] == role and _OPERATOR in binding["members"]
        ] == ["independent"]


def test_setup_preserves_existing_provider_secret_and_never_reads_versions() -> None:
    project = FakeProject()
    project.enabled.add("secretmanager.googleapis.com")
    name = "institution-provider-client"
    metadata = {
        "name": f"projects/{_NUMBER}/secrets/{name}",
        "replication": {"automatic": {}},
        "versionAliases": {"current": "8"},
    }
    project.secret_metadata[name] = copy.deepcopy(metadata)
    assert _setup(project, provider_client_secret=name, budget=None) == 0
    assert project.secret_metadata[name] == metadata
    assert not any(entry[0] == "empty secret" for entry in project.writes)
    assert not any("/versions/" in url for _, url, _ in project.requests)


def test_deployment_role_metadata_denial_stops_before_setup_mutations() -> None:
    project = FakeProject()
    project.enabled.add("iam.googleapis.com")
    project.metadata_denied = True
    lines: list[str] = []
    assert _setup(project, lines, deployment="dev", budget=None) == 1
    assert project.writes == []
    assert any("Cannot verify custom role heartwoodDeploymentFunction" in line for line in lines)


def test_existing_matching_deployment_and_qualification_roles_do_not_grant_role_admin() -> None:
    project = FakeProject()
    project.enabled.add("iam.googleapis.com")
    for name in (
        "heartwoodDeploymentFunction",
        "heartwoodQualification",
        gke_project.REGISTRY_POLICY_ROLE,
    ):
        permissions = (
            gke_project.REGISTRY_POLICY_PERMISSIONS
            if name == gke_project.REGISTRY_POLICY_ROLE
            else gke_project.CONNECT_PERMISSIONS
        )
        project.roles[name] = {
            "name": f"projects/{_PROJECT}/roles/{name}",
            "stage": "GA",
            "includedPermissions": list(permissions),
        }
    assert _setup(project, deployment="dev", qualification=True, budget=None) == 0
    assert "roles/iam.roleAdmin" not in _granted(project, _CALLER)


@pytest.mark.parametrize(
    ("role", "options"),
    [
        ("heartwoodDeploymentFunction", {"deployment": "dev"}),
        ("heartwoodQualification", {"qualification": True}),
    ],
)
@pytest.mark.parametrize(
    "bad", [{"stage": "DISABLED"}, {"name": "projects/other-project/roles/other"}]
)
def test_setup_rejects_inactive_or_mismatched_federation_roles(
    role: str,
    options: dict[str, Any],
    bad: dict[str, str],
) -> None:
    project = FakeProject()
    project.enabled.add("iam.googleapis.com")
    project.roles[role] = {
        "name": f"projects/{_PROJECT}/roles/{role}",
        "stage": "GA",
        "includedPermissions": list(gke_project.CONNECT_PERMISSIONS),
        **bad,
    }
    assert _setup(project, budget=None, **options) == 1
    assert project.writes == []


def test_setup_exports_exact_nonsecret_github_variables(tmp_path: Path) -> None:
    project = FakeProject()
    project.enabled.add("dns.googleapis.com")
    project.zone_metadata["heartwood"] = {
        "name": "heartwood",
        "dnsName": "example.test.",
        "visibility": "public",
        "nameServers": ["ns-cloud.example.test."],
    }
    options: dict[str, Any] = {
        "deployment": "dev",
        "qualification": True,
        "dns_zone": "heartwood",
        "dns_name": "dev.example.test",
        "github_variable_dir": tmp_path,
        "budget": None,
    }
    assert _setup(project, **options) == 0
    dev = dict(line.split("=", 1) for line in (tmp_path / "dev.env").read_text().splitlines())
    assert project.deployment_function is not None
    assert dev == {
        "WORKLOAD_IDENTITY_PROVIDER": (
            f"projects/{_NUMBER}/locations/global/workloadIdentityPools/github/providers/heartwood"
        ),
        "DEPLOYMENT_SERVICE_ACCOUNT": f"heartwood-deployment@{_PROJECT}.iam.gserviceaccount.com",
        "DEPLOYMENT_FUNCTION_URL": project.deployment_function["serviceConfig"]["uri"],
        "CONSOLE_URL": "https://dev.example.test",
    }
    qualification = dict(
        line.split("=", 1) for line in (tmp_path / "gke-qualification.env").read_text().splitlines()
    )
    assert set(qualification) == {
        "WORKLOAD_IDENTITY_PROVIDER",
        "QUALIFICATION_SERVICE_ACCOUNT",
        "QUALIFICATION_REGISTRY",
        "GKE_PROJECT",
        "GKE_LOCATION",
        "GKE_CLUSTER",
    }
    assert _setup(project, **options) == 0
    (tmp_path / "dev.env").write_text("existing review")
    assert _setup(project, **options) == 1
    assert (tmp_path / "dev.env").read_text() == "existing review"


@pytest.mark.parametrize("role_type", ["heartwoodDeploymentFunction", "heartwoodCertificate"])
@pytest.mark.parametrize("permissions", [None, [], ["valid", None]])
def test_setup_refuses_incomplete_role_permission_metadata(
    role_type: str, permissions: object
) -> None:
    project = FakeProject()
    project.enabled.update({"iam.googleapis.com", "secretmanager.googleapis.com"})
    project.roles[role_type] = {
        "name": f"projects/{_PROJECT}/roles/{role_type}",
        "stage": "GA",
        "includedPermissions": permissions,
    }
    options: dict[str, Any] = (
        {"deployment": "dev"}
        if role_type == "heartwoodDeploymentFunction"
        else {"dns_zone": "heartwood", "public_tls": True}
    )
    assert _setup(project, budget=None, **options) == 1
    assert project.writes == []


def test_variable_output_and_encrypted_key_paths_cannot_overlap(tmp_path: Path) -> None:
    project = FakeProject()
    assert (
        _setup(
            project,
            budget=None,
            qualification=True,
            github_variable_dir=tmp_path,
            encrypt_to=tmp_path / "certificate.pem",
            output=tmp_path / "gke-qualification.env",
        )
        == 1
    )
    assert project.writes == []


def test_variable_output_refuses_nonregular_file_before_setup(tmp_path: Path) -> None:
    project = FakeProject()
    fifo = tmp_path / "gke-qualification.env"
    os.mkfifo(fifo)
    assert _setup(project, budget=None, qualification=True, github_variable_dir=tmp_path) == 1
    assert project.writes == []


def test_variable_file_comparison_preserves_different_line_endings(tmp_path: Path) -> None:
    project = FakeProject()
    options: dict[str, Any] = {
        "qualification": True,
        "github_variable_dir": tmp_path,
        "budget": None,
    }
    assert _setup(project, **options) == 0
    path = tmp_path / "gke-qualification.env"
    different = path.read_bytes().replace(b"\n", b"\r\n")
    path.write_bytes(different)
    assert _setup(project, **options) == 1
    assert path.read_bytes() == different


def test_setup_refuses_conflicting_registry_policy_manager_role() -> None:
    project = FakeProject()
    project.enabled.add("iam.googleapis.com")
    name = gke_project.REGISTRY_POLICY_ROLE
    project.roles[name] = {
        "name": f"projects/{_PROJECT}/roles/{name}",
        "stage": "GA",
        "includedPermissions": ["artifactregistry.repositories.delete"],
    }
    assert _setup(project, qualification=True, budget=None) == 1
    assert project.writes == []
