# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""The managed route qualification's chart values, limits and key handling."""

from __future__ import annotations

import argparse
import importlib.util
import json
import secrets
import subprocess
import sys
from decimal import Decimal
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
import yaml

_TOOLS = Path(__file__).resolve().parents[2] / "tools"
_CHART = Path(__file__).resolve().parents[2] / "chart" / "heartwood-platform"
_KEY = f"route-test-{secrets.token_hex(12)}"


def _load() -> ModuleType:
    specification = importlib.util.spec_from_file_location(
        "qualify_managed_route", _TOOLS / "qualify_managed_route.py"
    )
    assert specification is not None
    assert specification.loader is not None
    module = importlib.util.module_from_spec(specification)
    # Dataclasses look up their module by name.
    sys.modules[specification.name] = module
    specification.loader.exec_module(module)
    return module


qualifier = _load()
# Loading the tool makes its sibling modules importable.
publishing = sys.modules["publish_images"]


def _route(**changes: Any) -> Any:  # noqa: ANN401
    fields: dict[str, Any] = {
        "name": "capable-model",
        "model_id": "provider/model-1",
        "base_url": "https://models.example.test/v1",
        "input_price": Decimal("3"),
        "output_price": Decimal("15"),
        "max_input_tokens": 32_768,
        "max_output_tokens": 4_096,
        "secret_name": "managed-route-provider",
        "secret_key": "api-key",
    }
    return qualifier.Route(**{**fields, **changes})


def _installed() -> tuple[dict[str, Any], dict[str, Any]]:
    """The kind values and the chart's prices, as an installation reports them."""
    values = yaml.safe_load((_CHART / "values-kind.yaml").read_text())
    prices = yaml.safe_load((_CHART / "values.yaml").read_text())["syntheticPrices"]
    return values, prices


def _render(values: dict[str, Any], tmp_path: Path) -> list[dict[str, Any]]:
    path = tmp_path / "route.json"
    path.write_text(json.dumps(values))
    digest = "@sha256:" + "0" * 64
    images = {
        "images.platformServices": f"registry.example.test/services{digest}",
        "images.openshellGateway": f"registry.example.test/gateway{digest}",
        "images.hostedGateway": f"registry.example.test/hosted{digest}",
        "images.litellm": f"registry.example.test/litellm{digest}",
        "images.modelRuntime": f"registry.example.test/runtime{digest}",
        "images.funnel": f"registry.example.test/funnel{digest}",
        "control.worker.image": f"registry.example.test/worker{digest}",
    }
    command = ["helm", "template", "heartwood-platform", str(_CHART)]
    command += ["--namespace", "heartwood-platform", "--values", str(path)]
    for key, value in images.items():
        command += ["--set", f"{key}={value}"]
    command += ["--set-json", 'control.modelRoute.binaries=["/opt/heartwood/bin/python"]']
    command += ["--set-json", 'sessions.apiServer=[{"cidr":"10.96.0.1/32","port":443}]']
    output = subprocess.run(command, check=True, capture_output=True, text=True).stdout
    return [item for item in yaml.safe_load_all(output) if item is not None]


def _named(objects: list[dict[str, Any]], kind: str, name: str) -> dict[str, Any]:
    (found,) = [o for o in objects if o["kind"] == kind and o["metadata"]["name"] == name]
    return found


def test_the_route_values_add_the_priced_model_and_the_run_limits(tmp_path: Path) -> None:
    values, prices = _installed()
    budget = qualifier.Budget(run=Decimal(5), project=Decimal(20))
    once = qualifier.route_values(values, prices, _route(), budget)
    # A repeated run replaces its own entries.
    assert qualifier.route_values(once, once["syntheticPrices"], _route(), budget) == once
    assert values == _installed()[0]

    objects = _render(once, tmp_path)
    config = yaml.safe_load(_named(objects, "ConfigMap", "litellm")["data"]["config.yaml"])
    models = {model["model_name"]: model for model in config["model_list"]}
    assert set(models) == {"synthetic-coder", "local-model", "capable-model"}
    route = models["capable-model"]
    assert route["litellm_params"]["model"] == "openai/provider/model-1"
    assert route["litellm_params"]["api_base"] == "https://models.example.test/v1"
    assert route["litellm_params"]["api_key"].startswith("os.environ/HW_MODEL_KEY_")
    assert route["model_info"]["input_cost_per_token"] == pytest.approx(3 / 1_000_000)
    assert route["model_info"]["output_cost_per_token"] == pytest.approx(15 / 1_000_000)
    deployment = _named(objects, "Deployment", "litellm")["spec"]["template"]["spec"]
    (container,) = deployment["containers"]
    keys = {
        item["valueFrom"]["secretKeyRef"]["name"]
        for item in container["env"]
        if item["name"].startswith("HW_MODEL_KEY_")
    }
    assert "managed-route-provider" in keys
    (trust,) = deployment["initContainers"]
    assert "/etc/ssl/certs/ca-certificates.crt" in trust["command"][-1]

    control = _named(objects, "ConfigMap", "heartwood-control")["data"]["configuration.json"]
    settings = json.loads(control)
    assert settings["hosted"]["model_route"]["model"] == "capable-model"
    assert settings["inference"]["session_reservation"] == "5"
    (demo,) = [project for project in settings["projects"] if project["id"] == "demo"]
    assert demo["budgets"]["inference"] == "20"


@pytest.mark.parametrize(
    "changes",
    [
        {"base_url": "http://models.example.test/v1"},
        {"base_url": "https://user:secret@models.example.test/v1"},
        {"base_url": "https://models.example.test/v1?key=secret"},
        {"name": "Capable_Model"},
        {"model_id": "model with spaces"},
        {"input_price": Decimal(-1)},
        {"input_price": Decimal(0)},
        {"output_price": Decimal(0)},
        {"max_output_tokens": 0},
    ],
)
def test_a_route_that_the_chart_cannot_use_is_refused(changes: dict[str, Any]) -> None:
    with pytest.raises(ValueError, match=r"."):
        _route(**changes)


def test_the_run_limit_covers_a_reservation_within_the_project_limit() -> None:
    with pytest.raises(ValueError, match="run limit"):
        qualifier.Budget(run=Decimal(5), project=Decimal(4))
    with pytest.raises(ValueError, match="run limit"):
        qualifier.Budget(run=Decimal(0), project=Decimal(4))
    # 32768 input tokens at 3 and 4096 output tokens at 15 per million.
    assert _route().largest_request_cost == Decimal("0.159744")


def _arguments(**values: str | None) -> argparse.Namespace:
    fields = {"api_key_env": None, "keychain_service": None, "keychain_account": None}
    return argparse.Namespace(**{**fields, **values})


def test_a_key_from_the_environment_leaves_it(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ROUTE_TEST_KEY", _KEY)
    arguments = _arguments(api_key_env="ROUTE_TEST_KEY")
    taken = qualifier.take_environment_key(arguments)
    # Later child processes do not inherit it.
    assert "ROUTE_TEST_KEY" not in qualifier.os.environ
    assert qualifier.read_key(arguments, taken) == _KEY
    monkeypatch.setenv("ROUTE_TEST_KEY", "")
    with pytest.raises(SystemExit, match="empty"):
        qualifier.read_key(arguments, qualifier.take_environment_key(arguments))
    assert qualifier.take_environment_key(_arguments()) is None


def test_a_key_from_the_keychain_is_read_and_never_printed(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    calls: list[list[str]] = []

    def security(arguments: list[str], **_: Any) -> subprocess.CompletedProcess[str]:  # noqa: ANN401
        calls.append(arguments)
        return subprocess.CompletedProcess(arguments, 0, stdout=_KEY + "\n", stderr="")

    monkeypatch.setattr(qualifier.subprocess, "run", security)
    arguments = _arguments(keychain_service="example.service", keychain_account="example")
    assert qualifier.read_key(arguments, None) == _KEY
    assert calls == [
        ["security", "find-generic-password", "-s", "example.service", "-a", "example", "-w"]
    ]
    assert _KEY not in "".join(capsys.readouterr())
    assert qualifier.read_key(_arguments(), None) is None


def test_the_key_reaches_kubectl_only_on_standard_input(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[list[str], dict[str, Any]]] = []

    def kubectl(arguments: list[str], **options: Any) -> subprocess.CompletedProcess[str]:  # noqa: ANN401
        calls.append((arguments, options))
        return subprocess.CompletedProcess(arguments, 0, stdout="", stderr="")

    monkeypatch.setattr(qualifier.subprocess, "run", kubectl)
    qualifier.store_key("kind-test", _KEY)
    ((arguments, options),) = calls
    assert _KEY not in " ".join(arguments)
    # Client-side apply would keep a copy of the key in an annotation.
    assert "--server-side" in arguments
    assert "env" not in options
    document = json.loads(options["input"])
    assert document["metadata"] == {
        "name": "managed-route-provider",
        "namespace": "heartwood-platform",
    }
    assert document["stringData"] == {"api-key": _KEY}


def test_the_record_names_the_first_failed_step() -> None:
    steps = qualifier.Steps()
    with steps.step("route_configured"):
        pass
    with pytest.raises(RuntimeError), steps.step("model_discovered"):
        raise RuntimeError("private detail")
    assert steps.results["route_configured"] == "passed"
    assert steps.results["model_discovered"] == "failed"
    assert steps.results["spending_settled"] == "not-run"
    assert steps.failure == "model_discovered: RuntimeError"
    assert not steps.passed


def test_the_record_names_the_deployed_images() -> None:
    values: dict[str, Any] = {
        "images": {"litellm": "registry.test/litellm@sha256:" + "1" * 64, "funnel": "f"},
        "control": {"worker": {"image": "registry.test/worker@sha256:" + "2" * 64}},
    }
    assert qualifier.deployed_images(values) == {
        "control.modelRoute.binaries": "[]",
        "control.worker.image": "registry.test/worker@sha256:" + "2" * 64,
        "deployment.commit": "",
        "images.funnel": "f",
        "images.litellm": "registry.test/litellm@sha256:" + "1" * 64,
        "sessions.stagingImages": "[]",
    }
    values["sessions"] = {"stagingImages": ["registry.test/worker@sha256:" + "2" * 64]}
    values["control"]["modelRoute"] = {"binaries": ["/opt/heartwood/bin/python"]}
    values["deployment"] = {"commit": "3" * 40}
    images = qualifier.deployed_images(values)
    assert json.loads(images["sessions.stagingImages"]) == values["sessions"]["stagingImages"]
    assert images["deployment.commit"] == "3" * 40
    assert json.loads(images["control.modelRoute.binaries"]) == ["/opt/heartwood/bin/python"]


def test_the_settled_spending_is_checked_against_the_priced_usage() -> None:
    usage = {"model_calls": 2, "input_tokens": 2_000, "output_tokens": 1_000}
    # 2000 input tokens at 3 and 1000 output tokens at 15 per million.
    assert qualifier.priced(usage, _route()) == Decimal("0.021")


@pytest.mark.parametrize("missing", ["--max-input-tokens", "--max-output-tokens"])
def test_the_declared_token_limits_are_required(
    missing: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    arguments = {
        "--context": "kind-test",
        "--output": "/nonexistent/route",
        "--base-url": "https://models.example.test/v1",
        "--model-id": "model-1",
        "--input-price": "3",
        "--output-price": "15",
        "--max-input-tokens": "32768",
        "--max-output-tokens": "4096",
        "--project-budget": "20",
        "--api-key-secret": "provider/api-key",
    }
    del arguments[missing]
    command = ["qualify_managed_route.py", "run"]
    for name, value in arguments.items():
        command += [name, value]
    monkeypatch.setattr(qualifier.sys, "argv", command)
    monkeypatch.setattr(qualifier, "run", lambda _: pytest.fail("the run started"))
    with pytest.raises(SystemExit):
        qualifier.main()


def _cluster_with_record(
    monkeypatch: pytest.MonkeyPatch, data: dict[str, str], values: dict[str, Any]
) -> Any:  # noqa: ANN401
    class Recorded:
        context = "kind-test"

        def kubectl(self, *_: str) -> subprocess.CompletedProcess[str]:
            document = json.dumps({"data": data})
            return subprocess.CompletedProcess([], 0, stdout=document, stderr="")

    monkeypatch.setattr(qualifier, "installed_values", lambda _: values)
    return Recorded()


def test_a_cluster_with_other_images_or_another_commit_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    values = {"images": {"litellm": "registry.test/litellm@sha256:" + "1" * 64}}
    images = json.dumps(qualifier.deployed_images(values))
    commit = "0" * 40
    cluster = _cluster_with_record(monkeypatch, {"commit": commit, "images": images}, values)
    qualifier.check_provenance(cluster, commit)
    with pytest.raises(SystemExit, match="not built from"):
        qualifier.check_provenance(cluster, "1" * 40)
    upgraded = {"images": {"litellm": "registry.test/litellm@sha256:" + "2" * 64}}
    cluster = _cluster_with_record(monkeypatch, {"commit": commit, "images": images}, upgraded)
    with pytest.raises(SystemExit, match="installed images differ"):
        qualifier.check_provenance(cluster, commit)
    staged = {**values, "sessions": {"stagingImages": ["registry.test/other@sha256:" + "3" * 64]}}
    cluster = _cluster_with_record(monkeypatch, {"commit": commit, "images": images}, staged)
    with pytest.raises(SystemExit, match="installed images differ"):
        qualifier.check_provenance(cluster, commit)
    cluster = _cluster_with_record(monkeypatch, {}, values)
    with pytest.raises(SystemExit, match="no build record"):
        qualifier.check_provenance(cluster, commit)


def _event(kind: str, at: str, **payload: Any) -> dict[str, Any]:  # noqa: ANN401
    return {"kind": kind, "occurred_at": f"2026-12-04T10:00:{at}+00:00", "payload": payload}


def test_terminal_exits_are_recorded_in_order_without_content() -> None:
    turn = [
        _event("action_dispatch.started", "00"),
        _event("tool.execution.recorded", "02", tool_name="terminal", exit_code=0, result="x"),
        _event("action_dispatch.started", "10"),
        _event("tool.execution.recorded", "10.5", tool_name="file_editor", exit_code=0),
        _event("tool.execution.recorded", "13", tool_name="terminal", exit_code=1, result="y"),
    ]
    assert qualifier._terminal_exits(turn) == (
        {"index": 0, "exit_code": 0, "duration_seconds": 2.0},
        {"index": 1, "exit_code": 1, "duration_seconds": 3.0},
    )


@pytest.mark.parametrize(
    ("task", "last_exit", "file_verified", "failed"),
    [
        ("sequence", 0, True, False),
        ("sequence", 1, True, False),
        ("sequence", 1, False, True),
        ("synthetic-route", 1, True, True),
        ("synthetic-route", 0, True, False),
    ],
)
def test_a_failing_last_command_passes_only_with_the_exact_output_file(
    task: str, last_exit: int, file_verified: bool, failed: bool
) -> None:
    turn = qualifier.Turn(
        approvals=1,
        tool_executions=2,
        terminal_exits=(
            {"index": 0, "exit_code": 0, "duration_seconds": 1.0},
            {"index": 1, "exit_code": last_exit, "duration_seconds": 1.0},
        ),
        problems=(),
    )
    problems = qualifier.task_problems(qualifier.TASKS[task], turn, file_verified)
    assert bool(problems) is failed


def test_the_turns_own_problems_fail_the_task() -> None:
    turn = qualifier.Turn(
        approvals=0, tool_executions=0, terminal_exits=(), problems=("no approval",)
    )
    assert qualifier.task_problems(qualifier.TASKS["sequence"], turn, True) == ["no approval"]


def test_a_step_decided_outside_a_block_names_the_first_failure() -> None:
    steps = qualifier.Steps()
    steps.record("task_approved_and_completed", "the last terminal command failed")
    steps.record("output_file_verified", None)
    assert steps.results["task_approved_and_completed"] == "failed"
    assert steps.results["output_file_verified"] == "passed"
    assert steps.failure == "task_approved_and_completed: the last terminal command failed"


@pytest.mark.parametrize(
    "incurred",
    # The proxy's binary floating point leaves noise below or above the decimal price.
    ["0.06576599999999999", "0.06576600000000001", "0.065766"],
)
def test_float_noise_in_the_settled_amount_passes(incurred: str) -> None:
    budget = qualifier.Budget(run=Decimal(5), project=Decimal(20))
    cost = Decimal("0.065766")
    assert qualifier.settlement_problem("5", incurred, cost, budget) is None
    assert qualifier.amount_text(incurred) == "0.065766"


def test_float_noise_at_the_reservation_passes() -> None:
    budget = qualifier.Budget(run=Decimal(5), project=Decimal(20))
    assert qualifier.settlement_problem("5", "5.000000000000001", None, budget) is None


@pytest.mark.parametrize(
    ("amount", "incurred", "cost", "problem"),
    [
        ("5", "5.00001", None, "exceeds the run limit"),
        ("6", "1", None, "exceeds the run limit"),
        ("5", "0.06", Decimal("0.065766"), "below the reported usage"),
        ("5", "0.065765998", Decimal("0.065766"), "below the reported usage"),
    ],
)
def test_real_differences_fail_the_settlement(
    amount: str, incurred: str, cost: Decimal | None, problem: str
) -> None:
    budget = qualifier.Budget(run=Decimal(5), project=Decimal(20))
    found = qualifier.settlement_problem(amount, incurred, cost, budget)
    assert found is not None
    assert problem in found


def test_amounts_are_recorded_without_exponent() -> None:
    assert qualifier.amount_text("0.0000025") == "0.0000025"
    assert qualifier.amount_text(Decimal("5")) == "5"
    assert qualifier.amount_text("0.0") == "0"


class _Nodes:
    """A cluster whose nodes have the given provider identifiers."""

    def __init__(self, context: str, *providers: str) -> None:
        self.context = context
        self.providers = providers
        self.applied: list[dict[str, Any]] = []

    def kubectl(self, *arguments: str) -> subprocess.CompletedProcess[str]:
        assert arguments == ("get", "nodes", "--output=json")
        items = [{"spec": {"providerID": provider}} for provider in self.providers]
        return subprocess.CompletedProcess([], 0, stdout=json.dumps({"items": items}), stderr="")

    def apply(self, *documents: dict[str, Any]) -> None:
        self.applied.extend(documents)


@pytest.mark.parametrize(
    ("cluster", "installer"),
    [
        (_Nodes("kind-route", "kind://docker/route/route-control-plane"), "install-chart"),
        (_Nodes("gke_project_zone_name", "gce://project/zone/node-1"), "helm-upgrade"),
        (_Nodes("kind-route", "kind://docker/route/a", "gce://project/zone/b"), None),
        (_Nodes("route", "kind://docker/route/route-control-plane"), None),
    ],
    ids=["kind", "gke", "mixed-nodes", "renamed-kind-context"],
)
def test_the_route_is_configured_with_the_installer_of_the_cluster(
    monkeypatch: pytest.MonkeyPatch, cluster: _Nodes, installer: str | None
) -> None:
    values, prices = _installed()
    commands: list[list[str]] = []

    def run(arguments: list[str], **_options: Any) -> subprocess.CompletedProcess[str]:  # noqa: ANN401
        commands.append(arguments)
        return subprocess.CompletedProcess(arguments, 0, stdout="", stderr="")

    monkeypatch.setattr(qualifier, "installed_values", lambda _: values)
    monkeypatch.setattr(qualifier, "_output", lambda _: json.dumps({"syntheticPrices": prices}))
    monkeypatch.setattr(qualifier, "_run", run)
    budget = qualifier.Budget(run=Decimal(5), project=Decimal(20))
    if installer is None:
        with pytest.raises(SystemExit, match="kind-NAME"):
            qualifier.configure_route(cluster, _route(), budget)
        assert commands == []
        return
    assert qualifier.configure_route(cluster, _route(), budget) == qualifier.deployed_images(values)
    upgrade, restart, status = commands
    if installer == "install-chart":
        assert upgrade[:3] == ["bash", "reference-platform/cluster/install-chart.sh", "route"]
    else:
        helm = ["helm", "--kube-context", cluster.context, "--namespace", "heartwood-platform"]
        assert upgrade[: len(helm) + 3] == [*helm, "upgrade", "heartwood-platform", str(_CHART)]
        assert "--reuse-values" in upgrade
        assert "--wait" in upgrade
    assert upgrade[upgrade.index("--values") + 1].endswith("values.json")
    kubectl = ["kubectl", "--context", cluster.context, "--namespace=heartwood-platform"]
    assert restart == [*kubectl, "rollout", "restart", "deployment/litellm"]
    assert status[: len(kubectl) + 2] == [*kubectl, "rollout", "status"]


def _published() -> dict[str, Any]:
    commit = "0123456789abcdef0123456789abcdef01234567"
    return {
        "commit": commit,
        "source_ref": "refs/heads/gke-deployment",
        "images": {
            name: {
                "repository": f"ghcr.io/example-owner/heartwood-{name}",
                "tag": f"sha-{commit}",
                "digest": "sha256:" + f"{index + 1:064x}",
            }
            for index, name in enumerate(publishing.IMAGES)
        },
        "worker_interpreter": "/opt/heartwood/python/bin/python3.12",
    }


def _installed_from(published: dict[str, Any]) -> dict[str, Any]:
    """The user values of an installation from a record's published values."""
    pins = qualifier.chart_pins(published)
    return {
        "images": {
            name.removeprefix("images."): reference
            for name, reference in pins.items()
            if name.startswith("images.")
        },
        "control": {
            "worker": {"image": pins["control.worker.image"]},
            "modelRoute": {"binaries": [published["worker_interpreter"]]},
        },
        "sessions": {"stagingImages": [pins["control.worker.image"]]},
        "deployment": {"commit": pins["deployment.commit"]},
    }


@pytest.mark.parametrize(
    "change",
    [
        None,
        "empty-openshell-repository",
        "other-commit",
        "other-image",
        "unstaged-worker",
        "other-staging-image",
        "other-interpreter",
        "openshell-repository",
        "unpinned-image",
        "other-deployment-commit",
        "no-deployment-commit",
    ],
)
def test_the_build_record_is_written_only_for_the_verified_published_images(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str | None
) -> None:
    published = _published()
    path = tmp_path / "published-images.json"
    path.write_text(json.dumps(published))
    installed = _installed_from(published)
    commit = published["commit"]
    if change == "other-commit":
        commit = "f" * 40
    elif change == "other-image":
        installed["images"]["litellm"] = "registry.test/litellm@sha256:" + "f" * 64
    elif change == "unstaged-worker":
        installed["sessions"]["stagingImages"] = ["registry.test/other"]
    elif change == "other-staging-image":
        installed["sessions"]["stagingImages"].append("registry.test/other")
    elif change == "empty-openshell-repository":
        installed["images"]["openshellRepository"] = ""
    elif change == "openshell-repository":
        installed["images"]["openshellRepository"] = "registry.test/openshell"
    elif change == "unpinned-image":
        installed["images"]["keycloak"] = "registry.test/keycloak@sha256:" + "f" * 64
    elif change == "other-interpreter":
        installed["control"]["modelRoute"]["binaries"] = ["/usr/bin/python3"]
    elif change == "other-deployment-commit":
        installed["deployment"]["commit"] = "f" * 40
    elif change == "no-deployment-commit":
        del installed["deployment"]
    attested: list[tuple[str, ...]] = []
    monkeypatch.setattr(qualifier, "_clean_checkout", lambda: commit)
    monkeypatch.setattr(qualifier, "verify_attestation", lambda *args: attested.append(args))
    monkeypatch.setattr(qualifier, "installed_values", lambda _: installed)
    cluster = _Nodes("gke_project_zone_name")
    monkeypatch.setattr(qualifier, "Cluster", lambda _: cluster)
    arguments = argparse.Namespace(
        context=cluster.context,
        published_images=path,
        source_ref="refs/heads/gke-deployment",
        repository="SchmiedmayerLab/heartwood",
    )
    if change not in {None, "empty-openshell-repository"}:
        with pytest.raises(SystemExit, match=r"not built from|differ from the published"):
            qualifier.record(arguments)
        assert cluster.applied == []
        return
    qualifier.record(arguments)
    assert attested == [
        (str(path), "SchmiedmayerLab/heartwood", commit, "refs/heads/gke-deployment")
    ]
    (configmap,) = cluster.applied
    assert configmap["metadata"] == {
        "name": "managed-route-build",
        "namespace": "heartwood-platform",
    }
    assert configmap["data"]["commit"] == commit
    # A later run checks the installation against exactly these images.
    assert json.loads(configmap["data"]["images"]) == qualifier.deployed_images(installed)


def test_a_record_from_another_branch_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "published-images.json"
    path.write_text(json.dumps(_published()))
    monkeypatch.setattr(qualifier, "_clean_checkout", lambda: _published()["commit"])
    monkeypatch.setattr(qualifier, "verify_attestation", lambda *_: pytest.fail("verified"))
    arguments = argparse.Namespace(
        context="gke-test", published_images=path, source_ref="refs/heads/main", repository="o/r"
    )
    with pytest.raises(SystemExit, match="only a record from"):
        qualifier.record(arguments)
