# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""Tests of the kind cluster scripts with stand-ins for kind, Docker and curl."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

_CLUSTER = Path(__file__).resolve().parents[2] / "cluster"

# Each stand-in records its arguments. kind lists FAKE_CLUSTERS, Docker knows the
# containers in FAKE_CONTAINERS, and curl fails, so a script that passes its checks
# stops at the first download.
_STANDINS = {
    "kind": """
echo "kind $*" >> "${FAKE_LOG}"
if [[ "$1 $2" == "get clusters" ]]; then
  printf '%s' "${FAKE_CLUSTERS}"
fi
""",
    "docker": """
echo "docker $*" >> "${FAKE_LOG}"
if [[ "$1 $2" == "container inspect" ]]; then
  grep --quiet --line-regexp --fixed-strings -- "$3" <<<"${FAKE_CONTAINERS}"
fi
""",
    "curl": """
echo "curl $*" >> "${FAKE_LOG}"
exit 22
""",
}


def _create_cluster(
    tmp_path: Path, name: str, clusters: list[str], containers: list[str]
) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    bin_directory = tmp_path / "bin"
    bin_directory.mkdir()
    for command, body in _STANDINS.items():
        standin = bin_directory / command
        standin.write_text(f"#!/usr/bin/env bash\n{body}", encoding="utf-8")
        standin.chmod(0o755)
    log = tmp_path / "calls.log"
    log.touch()
    environment = {
        **os.environ,
        "PATH": f"{bin_directory}{os.pathsep}{os.environ['PATH']}",
        "FAKE_LOG": str(log),
        "FAKE_CLUSTERS": "".join(f"{cluster}\n" for cluster in clusters),
        "FAKE_CONTAINERS": "\n".join(containers),
    }
    result = subprocess.run(
        ["bash", str(_CLUSTER / "create-cluster.sh"), name],
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )
    return result, log.read_text(encoding="utf-8").splitlines()


@pytest.mark.parametrize(
    ("clusters", "containers"),
    [
        pytest.param(["heartwood"], [], id="cluster"),
        pytest.param([], ["heartwood-registry"], id="registry"),
        pytest.param(["heartwood"], ["heartwood-registry"], id="both"),
    ],
)
def test_create_cluster_refuses_a_leftover_cluster_or_registry_before_creating_anything(
    tmp_path: Path, clusters: list[str], containers: list[str]
) -> None:
    result, calls = _create_cluster(tmp_path, "heartwood", clusters, containers)

    assert result.returncode == 1
    assert "delete-cluster.sh heartwood" in result.stderr
    assert not [call for call in calls if call.startswith(("curl", "kind create", "docker run"))]


def test_create_cluster_proceeds_past_clusters_and_registries_of_other_names(
    tmp_path: Path,
) -> None:
    result, calls = _create_cluster(
        tmp_path, "heartwood", ["heartwood-other", "other"], ["heartwood-other-registry"]
    )

    assert result.returncode == 22
    assert "delete-cluster.sh" not in result.stderr
    assert calls[-1].startswith("curl ")
