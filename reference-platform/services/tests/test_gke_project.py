# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""Tests of the GKE project setup and cost check against a fake gcloud and REST layer."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

_TOOLS = Path(__file__).resolve().parents[2] / "tools"
_PROJECT = "synthetic-project"
_ACCOUNT = "operator@example.org"
_OPERATOR = f"serviceAccount:heartwood-operator@{_PROJECT}.iam.gserviceaccount.com"
_TOKEN = "synthetic-access-token"


def _load() -> ModuleType:
    specification = importlib.util.spec_from_file_location("gke_project", _TOOLS / "gke_project.py")
    assert specification is not None
    assert specification.loader is not None
    module = importlib.util.module_from_spec(specification)
    # Dataclasses look up their module while the module runs.
    sys.modules["gke_project"] = module
    specification.loader.exec_module(module)
    return module


gke_project = _load()


def _flag(arguments: list[str], name: str) -> str:
    prefix = f"--{name}="
    return next(item.removeprefix(prefix) for item in arguments if item.startswith(prefix))


class FakeProject:
    """A project as gcloud and the REST APIs present it, with a record of every write."""

    def __init__(self, roles: tuple[str, ...] = ("roles/editor",)) -> None:
        self.enabled = {"serviceusage.googleapis.com", "storage.googleapis.com"}
        self.policy: dict[str, Any] = {
            "bindings": [
                {"role": role, "members": [f"user:{_ACCOUNT}"]}
                for role in (*roles, "roles/resourcemanager.projectIamAdmin")
            ]
        }
        self.accounts: set[str] = set()
        self.account_policies: dict[str, dict[str, Any]] = {}
        self.bucket: dict[str, Any] | None = None
        self.topics: set[str] = set()
        self.function: dict[str, Any] | None = None
        self.keys: list[str] = []
        self.channels: list[dict[str, Any]] = []
        self.budgets: list[dict[str, Any]] = [
            {"name": "billingAccounts/000000-000000-000000/budgets/other", "displayName": "other"}
        ]
        self.instances: list[dict[str, Any]] = []
        self.clusters: list[dict[str, Any]] = []
        self.calls: list[list[str]] = []
        self.writes: list[tuple[str, ...]] = []
        self.plain_keys: list[Path] = []
        self.deploy_failures = 0
        self.encryption_fails = False
        self.requests: list[tuple[str, str, dict[str, Any] | None]] = []

    # gcloud and openssl

    def __call__(self, arguments: list[str]) -> Any:  # noqa: ANN401
        self.calls.append(arguments)
        if arguments[0] == "openssl":
            return self._openssl(arguments)
        assert arguments[0] == "gcloud"
        command = " ".join(arguments[1:4])
        for prefix, handler in self._handlers().items():
            if command.startswith(prefix):
                return handler(arguments[1:])
        raise AssertionError(f"unexpected command {arguments}")

    def _handlers(self) -> dict[str, Any]:
        return {
            "auth list": lambda _: self._ok(_ACCOUNT + "\n"),
            "auth print-access-token": lambda _: self._ok(_TOKEN + "\n"),
            "projects describe": lambda _: self._json(
                {"name": "Synthetic", "projectNumber": "123456789012"}
            ),
            "billing projects describe": lambda _: self._json(
                {
                    "billingAccountName": "billingAccounts/000000-000000-000000",
                    "billingEnabled": True,
                }
            ),
            "services list": lambda _: self._ok("\n".join(sorted(self.enabled))),
            "services enable": self._enable,
            "compute instances list": lambda _: self._json(self.instances),
            "container clusters list": lambda _: self._json(self.clusters),
            "projects get-iam-policy": lambda _: self._json(self.policy),
            "projects add-iam-policy-binding": self._bind_project,
            "iam service-accounts describe": lambda a: self._exists(a[3] in self.accounts),
            "iam service-accounts create": self._create_account,
            "iam service-accounts get-iam-policy": lambda a: self._json(
                self.account_policies.get(a[3], {})
            ),
            "iam service-accounts add-iam-policy-binding": self._bind_account,
            "iam service-accounts keys": self._keys,
            "storage buckets describe": lambda _: (
                self._json(self.bucket) if self.bucket else self._exists(False)
            ),
            "storage buckets create": self._create_bucket,
            "storage buckets update": self._update_bucket,
            "pubsub topics describe": lambda a: self._exists(a[3] in self.topics),
            "pubsub topics create": self._create_topic,
            "functions describe heartwood-spend-limit": lambda _: (
                self._json(self.function) if self.function else self._exists(False)
            ),
            "functions deploy heartwood-spend-limit": self._deploy,
            "compute regions describe": lambda _: self._json(
                {"quotas": [{"metric": "PREEMPTIBLE_NVIDIA_L4_GPUS", "limit": 1.0}]}
            ),
            "compute project-info describe": lambda _: self._json({"quotas": []}),
        }

    @staticmethod
    def _ok(stdout: str = "") -> Any:  # noqa: ANN401
        return gke_project.Result(0, stdout, "")

    def _json(self, value: Any) -> Any:  # noqa: ANN401
        return self._ok(json.dumps(value))

    def _exists(self, found: bool) -> Any:  # noqa: ANN401
        return self._ok("{}") if found else gke_project.Result(1, "", "NOT_FOUND")

    def _write(self, *entry: str) -> None:
        self.writes.append(entry)

    def _enable(self, arguments: list[str]) -> Any:  # noqa: ANN401
        services = arguments[3:]
        self.enabled.update(services)
        self._write("enable", *services)
        return self._ok()

    def _bind_project(self, arguments: list[str]) -> Any:  # noqa: ANN401
        member, role = _flag(arguments, "member"), _flag(arguments, "role")
        assert _flag(arguments, "condition") == "None"
        self.policy["bindings"].append({"role": role, "members": [member]})
        self._write("project binding", member, role)
        return self._ok()

    def _create_account(self, arguments: list[str]) -> Any:  # noqa: ANN401
        self.accounts.add(f"{arguments[3]}@{_PROJECT}.iam.gserviceaccount.com")
        self._write("create account", arguments[3])
        return self._ok()

    def _bind_account(self, arguments: list[str]) -> Any:  # noqa: ANN401
        member, role = _flag(arguments, "member"), _flag(arguments, "role")
        policy = self.account_policies.setdefault(arguments[3], {"bindings": []})
        policy["bindings"].append({"role": role, "members": [member]})
        self._write("account binding", arguments[3], member, role)
        return self._ok()

    def _keys(self, arguments: list[str]) -> Any:  # noqa: ANN401
        action = arguments[3]
        if action == "list":
            return self._ok("\n".join(self.keys))
        if action == "create":
            path = Path(arguments[4])
            path.write_text("plain key", encoding="utf-8")
            self.plain_keys.append(path)
            self.keys.append(f"key-{len(self.keys) + 1}")
            self._write("create key")
            return self._ok()
        assert action == "delete"
        self.keys.remove(arguments[4])
        self._write("delete key", arguments[4])
        return self._ok()

    def _create_bucket(self, arguments: list[str]) -> Any:  # noqa: ANN401
        assert "--uniform-bucket-level-access" in arguments
        assert "--public-access-prevention" in arguments
        assert _flag(arguments, "location") == "us-central1"
        self.bucket = {
            "uniform_bucket_level_access": True,
            "public_access_prevention": "enforced",
        }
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
        if self.deploy_failures:
            self.deploy_failures -= 1
            return gke_project.Result(1, "", "build failed")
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
            return gke_project.Result(1, "", "unable to load certificate")
        assert Path(arguments[8]).read_text(encoding="utf-8") == "plain key"
        Path(arguments[10]).write_text("encrypted key", encoding="utf-8")
        return self._ok()

    # REST

    def api(self, method: str, url: str, body: dict[str, Any] | None) -> Any:  # noqa: ANN401
        self.requests.append((method, url, body))
        if url.startswith("https://monitoring.googleapis.com/"):
            if method == "GET":
                return {"notificationChannels": self.channels}
            assert body is not None
            channel = {**body, "name": f"projects/{_PROJECT}/notificationChannels/1"}
            self.channels.append(channel)
            self._write("create channel")
            return channel
        assert url.startswith("https://billingbudgets.googleapis.com/v1/billingAccounts/")
        if method == "GET":
            assert url.endswith(f"?scope=projects/{_PROJECT}")
            return {"budgets": self.budgets}
        assert body is not None
        if method == "POST":
            name = f"billingAccounts/000000-000000-000000/budgets/{len(self.budgets)}"
            self.budgets.append({**body, "name": name})
            self._write("create budget")
            return self.budgets[-1]
        assert method == "PATCH"
        name = url.removeprefix("https://billingbudgets.googleapis.com/v1/").split("?")[0]
        assert url.endswith("?updateMask=amount,thresholdRules,notificationsRule")
        budget = next(item for item in self.budgets if item["name"] == name)
        budget.update({key: body[key] for key in ("amount", "thresholdRules", "notificationsRule")})
        self._write("update budget", name)
        return budget


def _setup(
    project: FakeProject,
    lines: list[str] | None = None,
    answer: str = "y",
    **options: Any,  # noqa: ANN401
) -> int:
    output = lines if lines is not None else []
    gcloud = gke_project.Gcloud(project, sleep=lambda _seconds: None)
    setup = gke_project.Setup(
        gke_project.Options(project=_PROJECT, **options),
        gcloud,
        project.api,
        lambda _prompt: answer,
        output.append,
    )
    status: int = setup.run()
    return status


def _bindings(project: FakeProject) -> list[tuple[str, ...]]:
    return [entry for entry in project.writes if entry[0] == "project binding"]


def test_a_first_run_sets_everything_up_once_and_a_second_run_writes_nothing() -> None:
    project = FakeProject()
    lines: list[str] = []

    assert _setup(project, lines) == 0

    assert lines[-1] == "The spend limit of 1000 USD per month is active."
    bindings = _bindings(project)
    assert len(bindings) == len(set(bindings))
    assert {role for _, member, role in bindings if member == _OPERATOR} == {
        *gke_project.OPERATOR_ROLES,
        "roles/pubsub.publisher",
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


def test_a_declined_confirmation_changes_nothing() -> None:
    project = FakeProject()
    lines: list[str] = []

    assert _setup(project, lines, answer="n") == 0

    assert project.writes == []
    assert lines[-1] == "Stopped; nothing changed."


def test_a_caller_without_owner_receives_the_roles_for_the_spend_limit_and_impersonation() -> None:
    project = FakeProject()

    _setup(project)

    granted = {role for _, member, role in _bindings(project) if member == f"user:{_ACCOUNT}"}
    assert granted == {"roles/pubsub.admin", "roles/run.admin", "roles/iam.serviceAccountAdmin"}


def test_a_caller_without_owner_and_with_a_key_receives_only_the_spend_limit_roles(
    tmp_path: Path,
) -> None:
    project = FakeProject()

    _setup(project, encrypt_to=tmp_path / "recipient.pem", output=tmp_path / "key.pem")

    granted = {role for _, member, role in _bindings(project) if member == f"user:{_ACCOUNT}"}
    assert granted == {"roles/pubsub.admin", "roles/run.admin"}


def test_an_owner_receives_no_roles() -> None:
    project = FakeProject(roles=("roles/owner",))

    _setup(project)

    assert all(member != f"user:{_ACCOUNT}" for _, member, _ in _bindings(project))


def test_by_default_no_key_is_created_and_the_caller_may_impersonate() -> None:
    project = FakeProject()
    lines: list[str] = []

    _setup(project, lines)

    assert not any(
        call[1:5] == ["iam", "service-accounts", "keys", "create"] for call in project.calls
    )
    operator = _OPERATOR.removeprefix("serviceAccount:")
    assert (
        "account binding",
        operator,
        f"user:{_ACCOUNT}",
        "roles/iam.serviceAccountTokenCreator",
    ) in project.writes
    assert f"  OpenTofu: export GOOGLE_IMPERSONATE_SERVICE_ACCOUNT={operator}" in lines


def test_the_access_token_reaches_only_the_request_header() -> None:
    project = FakeProject()
    seen: list[Any] = []

    class Response:
        def __enter__(self) -> Response:
            return self

        def __exit__(self, *_: object) -> None:
            return None

        def read(self) -> bytes:
            return b'{"budgets": []}'

    def opener(request: Any, timeout: float) -> Response:  # noqa: ANN401
        assert timeout > 0
        seen.append(request)
        return Response()

    api = gke_project.google_api(_PROJECT, gke_project.Gcloud(project), opener)

    assert api("POST", "https://billingbudgets.googleapis.com/v1/x", {"a": 1}) == {"budgets": []}

    request = seen[0]
    assert request.get_header("Authorization") == f"Bearer {_TOKEN}"
    assert _TOKEN not in request.full_url
    assert _TOKEN.encode() not in request.data
    assert all(_TOKEN not in argument for call in project.calls for argument in call)


def test_a_budget_is_created_when_missing_and_other_budgets_stay() -> None:
    project = FakeProject()

    _setup(project, budget=750)

    created = project.budgets[-1]
    assert created["displayName"] == f"{_PROJECT} monthly"
    assert created["amount"]["specifiedAmount"]["units"] == "750"
    assert created["budgetFilter"]["projects"] == [f"projects/{_PROJECT}"]
    assert created["notificationsRule"]["disableDefaultIamRecipients"] is True
    assert created["notificationsRule"]["monitoringNotificationChannels"] == [
        f"projects/{_PROJECT}/notificationChannels/1"
    ]
    assert project.budgets[0] == {
        "name": "billingAccounts/000000-000000-000000/budgets/other",
        "displayName": "other",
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


def test_the_encrypted_key_is_written_and_the_plain_key_removed(tmp_path: Path) -> None:
    project = FakeProject()
    output = tmp_path / "credentials.pem"

    assert _setup(project, encrypt_to=tmp_path / "recipient.pem", output=output) == 0

    assert output.read_text(encoding="utf-8") == "encrypted key"
    assert project.plain_keys
    assert not project.plain_keys[0].parent.exists()
    assert not any(entry[0] == "account binding" for entry in project.writes)


def test_a_failed_encryption_writes_nothing_and_removes_the_plain_key(tmp_path: Path) -> None:
    project = FakeProject()
    project.encryption_fails = True
    output = tmp_path / "credentials.pem"
    lines: list[str] = []

    assert _setup(project, lines, encrypt_to=tmp_path / "recipient.pem", output=output) == 1

    assert not output.exists()
    assert not project.plain_keys[0].parent.exists()
    # The spend limit was set up before the key, so the last line still reports it.
    assert lines[-1] == "The spend limit of 1000 USD per month is active."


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
    project.accounts.add(_OPERATOR.removeprefix("serviceAccount:"))

    assert (
        _setup(
            project,
            encrypt_to=tmp_path / "recipient.pem",
            output=tmp_path / "credentials.pem",
            new_key=True,
        )
        == 0
    )

    order = [entry[0] for entry in project.writes if "key" in entry[0] or entry[0] == "encrypt"]
    assert order == ["create key", "encrypt", "delete key", "delete key"]
    assert project.keys == ["key-3"]


def test_the_function_is_redeployed_when_its_label_differs() -> None:
    project = FakeProject()
    _setup(project)
    assert project.function is not None
    project.function["labels"] = {"heartwood-source": "outdated"}
    project.writes.clear()

    _setup(project)

    assert project.writes == [("deploy",)]


def test_a_failed_deployment_leaves_the_spend_limit_inactive() -> None:
    project = FakeProject()
    project.deploy_failures = 3
    lines: list[str] = []

    assert _setup(project, lines) == 1

    assert [entry[0] for entry in project.writes].count("deploy") == 3
    assert lines[-1] == "The spend limit is NOT active; the command can be run again."


def test_a_deployment_that_succeeds_on_retry_activates_the_limit() -> None:
    project = FakeProject()
    project.deploy_failures = 1
    lines: list[str] = []

    assert _setup(project, lines) == 0

    assert lines[-1] == "The spend limit of 1000 USD per month is active."


def test_without_a_budget_no_spend_limit_is_set_up() -> None:
    project = FakeProject()
    lines: list[str] = []

    assert _setup(project, lines, budget=None) == 0

    assert lines[-1] == "No spend limit was requested."
    assert project.requests == []
    assert project.topics == set()
    assert all(not service.startswith("pubsub") for service in project.enabled)
    granted = {role for _, member, role in _bindings(project) if member == f"user:{_ACCOUNT}"}
    assert granted == {"roles/iam.serviceAccountAdmin"}


def test_an_existing_bucket_without_versioning_is_updated() -> None:
    project = FakeProject()
    project.bucket = {"uniform_bucket_level_access": True, "public_access_prevention": "enforced"}

    _setup(project)

    assert ("update bucket", "--versioning") in project.writes
    assert not any(entry[0] == "create bucket" for entry in project.writes)


def test_a_failure_before_the_confirmation_changes_nothing() -> None:
    project = FakeProject()
    project.enabled.add("compute.googleapis.com")
    lines: list[str] = []

    def broken(arguments: list[str]) -> Any:  # noqa: ANN401
        if arguments[1:4] == ["compute", "instances", "list"]:
            return gke_project.Result(1, "", "PERMISSION_DENIED")
        return project(arguments)

    gcloud = gke_project.Gcloud(broken, sleep=lambda _seconds: None)
    setup = gke_project.Setup(
        gke_project.Options(project=_PROJECT), gcloud, project.api, lambda _: "y", lines.append
    )

    assert setup.run() == 1

    assert project.writes == []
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

    assert gke_project.cost(_PROJECT, gke_project.Gcloud(runner), lines.append) == 0

    assert "Total: 0.1340 USD per hour, 96.49 USD per 30 days." in lines
    assert "Not estimated and not included: 1 resource." in lines
    assert lines[-1] == "Spend limit function, 2026-12-16T10:00:00Z: Cost 12.5, budget 1000.0."
    assert project.writes == []
