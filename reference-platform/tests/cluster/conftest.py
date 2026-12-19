# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""Fixtures of the cluster tests.

The tests need an installed chart. They run only with --cluster-context, which names
the kubectl context of that cluster. --staging-image names one of the sessions.stagingImages
that the chart was installed with. --cluster-profile names the kind of cluster: kind, the
default, or gke. Tests marked kind_only are skipped on other clusters with their reason.
--suspend-command and --resume-command name the programs that remove every node of a
cluster other than kind and add nodes again, for test_suspend_resume.py; on kind the test
stops and starts the node containers itself. --restore-phase selects the seed or the
verify phase of test_restore.py, and --restore-record names the file that the seed phase
writes and the verify phase reads; --restore-stores-only limits the verify phase to the
checks that hold for a backup taken at another time than the record.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path

import pytest
import yaml
from identity import load_researcher_identifiers
from kube import PROBE_CA, PROFILES, Cluster

_VALUES = Path(__file__).resolve().parents[2] / "chart" / "heartwood-platform" / "values-kind.yaml"
# The image of the pods that the tests run and exec into, with its /agnhost commands.
_PROBE_IMAGE = (
    "registry.k8s.io/e2e-test-images/agnhost:2.53"
    "@sha256:99c6b4bb4a1e1df3f0b3752168c89358794d02258ebebc26bf21c29399011a85"
)


def _kind_staging_image() -> str:
    values = yaml.safe_load(_VALUES.read_text(encoding="utf-8"))
    image = values["sessions"]["stagingImages"][0]
    assert isinstance(image, str)
    return image


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption("--cluster-context", required=True, help="kubectl context of the cluster")
    parser.addoption(
        "--staging-image",
        default=_kind_staging_image(),
        help="an image of sessions.stagingImages of the installed chart (default: values-kind)",
    )
    parser.addoption(
        "--cluster-profile",
        choices=PROFILES,
        default="kind",
        help="the kind of cluster: kind or gke (default: kind)",
    )
    parser.addoption(
        "--suspend-command",
        default="",
        help="a command line that removes every node of the cluster (not on kind)",
    )
    parser.addoption(
        "--resume-command",
        default="",
        help="a command line that adds the cluster's nodes again (not on kind)",
    )
    parser.addoption(
        "--restore-phase",
        choices=("", "seed", "verify"),
        default="",
        help="the phase of the restore test: seed before the backup, verify after the restore",
    )
    parser.addoption(
        "--restore-record",
        default="",
        help="the file that the seed phase of the restore test writes and its verify phase reads",
    )
    parser.addoption(
        "--restore-stores-only",
        action="store_true",
        help="verify only what holds for a backup taken at another time than the record",
    )


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line(
        "markers",
        "kind_only(reason): the test needs the kind cluster; it is skipped on other clusters",
    )


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    if config.getoption("--cluster-profile") == "kind":
        return
    for item in items:
        if (marker := item.get_closest_marker("kind_only")) is not None:
            item.add_marker(pytest.mark.skip(reason=f"kind only: {marker.args[0]}"))


@pytest.fixture(scope="session")
def cluster(request: pytest.FixtureRequest) -> Cluster:
    return Cluster(
        request.config.getoption("--cluster-context"),
        request.config.getoption("--cluster-profile"),
    )


@pytest.fixture(scope="session")
def staging_image(request: pytest.FixtureRequest) -> str:
    """The image that the installed staging policy admits."""
    image = request.config.getoption("--staging-image")
    assert isinstance(image, str)
    return image


@pytest.fixture(scope="session")
def probe_image() -> str:
    """The image of the pods that the tests run."""
    return _PROBE_IMAGE


@pytest.fixture(scope="session", autouse=True)
def researcher_identifiers(cluster: Cluster) -> None:
    """Let the tests name researchers by the identifiers the platform derives."""
    load_researcher_identifiers(cluster)


@pytest.fixture(scope="session", autouse=True)
def probe_ca(cluster: Cluster) -> Iterator[None]:
    """Copy the platform CA certificate into heartwood-sessions for the probe pods."""
    result = cluster.kubectl(
        "get", "--namespace=heartwood-platform", "configmap", "platform-ca", "--output=json"
    )
    assert result.returncode == 0, result.stderr
    certificate = json.loads(result.stdout)["data"]["ca.crt"]
    cluster.apply(
        {
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "metadata": {"name": PROBE_CA, "namespace": "heartwood-sessions"},
            "data": {"ca.crt": certificate},
        }
    )
    yield
    cluster.kubectl("delete", "--namespace=heartwood-sessions", f"configmap/{PROBE_CA}")
