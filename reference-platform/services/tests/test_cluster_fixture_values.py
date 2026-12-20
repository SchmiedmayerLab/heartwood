# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""The fixture values of the cluster tests and the kind values that contain them."""

from __future__ import annotations

import copy
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml
from test_chart import _API_SERVER, _BINARIES, _CHART, _named
from test_job_service import installed_gpu_selector

_FIXTURES = Path(__file__).resolve().parents[2] / "tests" / "cluster" / "values-fixtures.yaml"
# The settings of values-kind.yaml that belong to the kind cluster: the pod network of the
# data plane, the stand-in images, the attempt volume provisioner and the simulated GPU.
_KIND_ONLY = (
    ("control", "gateways", "trustedProxySources"),
    ("control", "worker"),
    ("control", "modelRoute"),
    ("images",),
    ("sessions",),
    ("gpu",),
)
_DIGEST = "@sha256:" + "0" * 64


def _load(path: Path) -> dict[str, Any]:
    values = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert isinstance(values, dict)
    return values


def test_the_kind_values_are_the_fixtures_with_the_kind_settings() -> None:
    kind = _load(_CHART / "values-kind.yaml")
    fixtures = copy.deepcopy(kind)
    for *parents, last in _KIND_ONLY:
        target = fixtures
        for parent in parents:
            target = target[parent]
        del target[last]
    assert _load(_FIXTURES) == fixtures


def _render(*values: Path) -> list[dict[str, Any]]:
    """Render the chart as a test installation on a cluster other than kind would."""
    images = {
        "images.platformServices": "registry.example.test/services",
        "images.openshellGateway": "registry.example.test/gateway",
        "images.hostedGateway": "registry.example.test/hosted-gateway",
        "images.litellm": "registry.example.test/litellm",
        "images.modelRuntime": "registry.example.test/runtime",
        "images.funnel": "registry.example.test/funnel",
        "control.worker.image": "registry.example.test/worker",
    }
    command = ["helm", "template", "heartwood-platform", str(_CHART)]
    command += ["--namespace", "heartwood-platform"]
    for path in values:
        command += ["--values", str(path)]
    for name, repository in images.items():
        command += ["--set", f"{name}={repository}{_DIGEST}"]
    command += ["--set-json", f'sessions.stagingImages=["registry.example.test/worker{_DIGEST}"]']
    command += ["--set-json", 'control.gateways.trustedProxySources=["10.20.0.0/16"]']
    command += ["--set-json", _BINARIES, *_API_SERVER]
    output = subprocess.run(command, check=True, capture_output=True, text=True).stdout
    return [item for item in yaml.safe_load_all(output) if item is not None]


@pytest.mark.parametrize(
    ("values", "selector"),
    [
        (
            (_FIXTURES, _CHART / "values-gke.yaml"),
            {"cloud.google.com/gke-accelerator": "nvidia-l4"},
        ),
        ((_CHART / "values-kind.yaml",), {"heartwood.platform/simulated-gpu": "true"}),
    ],
)
def test_the_gpu_tests_read_the_installed_gpu_selector(
    values: tuple[Path, ...], selector: dict[str, str]
) -> None:
    objects = _render(*values)
    worker = _named(objects, "ConfigMap", "funnel-worker-config", "hw-jobs-other")
    assert installed_gpu_selector(yaml.safe_load(worker["data"]["worker.yaml"])) == selector
    # A project without the GPU entitlement selects no GPU nodes.
    demo = _named(objects, "ConfigMap", "funnel-worker-config", "hw-jobs-demo")
    assert installed_gpu_selector(yaml.safe_load(demo["data"]["worker.yaml"])) == {}


def test_the_fixtures_install_with_the_gke_values() -> None:
    objects = _render(_FIXTURES, _CHART / "values-gke.yaml")
    projects = {
        item["metadata"]["name"]
        for item in objects
        if item["kind"] == "Namespace" and item["metadata"]["name"].startswith("hw-jobs-")
    }
    assert projects == {f"hw-jobs-{name}" for name in ("demo", "other", "small", "idle", "brief")}
    attempts = _named(objects, "StorageClass", "heartwood-attempt")
    assert attempts["provisioner"] == "pd.csi.storage.gke.io"
    console_policy = _named(objects, "BackendTrafficPolicy", "heartwood-console")
    assert console_policy["spec"]["timeout"]["http"]["connectionIdleTimeout"] == "3s"
