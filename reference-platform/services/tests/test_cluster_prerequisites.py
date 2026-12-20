# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""Tests of the cluster prerequisite scripts against fake curl, openssl and kubectl."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

_CLUSTER = Path(__file__).resolve().parents[2] / "cluster"
_CONTEXT = "gke_synthetic-project_us-central1-a_heartwood-reference"
_ACCOUNT = "heartwood-reference-dns01@synthetic-project.iam.gserviceaccount.com"

pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")

# Records each call with its arguments and, for a manifest read from standard input,
# that manifest. Answers a call whose arguments contain a key of FAKE_ANSWERS with the
# answer's output, status and optional error output, and every other call with no output
# and status 0.
_KUBECTL = """\
#!/usr/bin/env python3
import json, os, sys
arguments = sys.argv[1:]
manifest = sys.stdin.read() if "-" in arguments else None
with open(os.environ["FAKE_LOG"], "a") as log:
    log.write(json.dumps({"arguments": arguments, "manifest": manifest}) + "\\n")
joined = " ".join(arguments)
for key, (output, status, *errors) in json.loads(os.environ.get("FAKE_ANSWERS", "{}")).items():
    if key in joined:
        sys.stdout.write(output)
        sys.stderr.write("".join(errors))
        sys.exit(status)
"""
# Copies the fixture named like the URL's last segment to the --output path.
_CURL = """\
#!/usr/bin/env python3
import os, shutil, sys
arguments = sys.argv[1:]
output = arguments[arguments.index("--output") + 1]
shutil.copy(os.path.join(os.environ["FAKE_FIXTURES"], arguments[-1].rsplit("/", 1)[1]), output)
"""
# Answers "dgst -sha256 -r FILE" with the digest that FAKE_DIGESTS gives for the file.
_OPENSSL = """\
#!/usr/bin/env python3
import json, os, sys
path = sys.argv[-1]
print(json.loads(os.environ["FAKE_DIGESTS"])[os.path.basename(path)] + " *" + path)
"""


def _sources() -> dict[str, Any]:
    """Read the pinned sources from prerequisites.sh."""
    script = (
        f'source "{_CLUSTER}/prerequisites.sh"; '
        'printf "%s\\n" "${agent_sandbox_url}" "${agent_sandbox_sha256}" '
        '"${envoy_gateway_url}" "${envoy_gateway_sha256}" '
        '"${cert_manager_url}" "${cert_manager_sha256}"; printf "%s\\n" "${pinned_images}"'
    )
    lines = subprocess.run(
        ["bash", "-c", script], check=True, capture_output=True, text=True
    ).stdout.splitlines()
    manifests = {
        "agent-sandbox.yaml": (lines[0], lines[1]),
        "envoy-gateway.yaml": (lines[2], lines[3]),
        "cert-manager.yaml": (lines[4], lines[5]),
    }
    pins = [line.split() for line in lines[6:]]
    return {"manifests": manifests, "pins": pins}


SOURCES = _sources()


class Cluster:
    """Fake tools on PATH and the record of every kubectl call."""

    def __init__(self, tmp_path: Path) -> None:
        self.bin = tmp_path / "bin"
        self.fixtures = tmp_path / "fixtures"
        self.log = tmp_path / "kubectl.log"
        self.bin.mkdir()
        self.fixtures.mkdir()
        for name, content in (("kubectl", _KUBECTL), ("curl", _CURL), ("openssl", _OPENSSL)):
            path = self.bin / name
            path.write_text(content)
            path.chmod(0o755)
        self.digests = {name: digest for name, (_, digest) in SOURCES["manifests"].items()}
        self.answers: dict[str, tuple[str, int] | tuple[str, int, str]] = {}
        for name, (url, _) in SOURCES["manifests"].items():
            lines = [f"kind: Synthetic # {name}"]
            for file, tagged, count, _ in SOURCES["pins"]:
                if file == name:
                    lines += [f"        image: {tagged}"] * int(count)
            (self.fixtures / url.rsplit("/", 1)[1]).write_text("\n".join(lines) + "\n")

    def run(self, script: str, *arguments: str) -> subprocess.CompletedProcess[str]:
        environment = {
            **os.environ,
            "PATH": f"{self.bin}{os.pathsep}{os.environ['PATH']}",
            "FAKE_LOG": str(self.log),
            "FAKE_FIXTURES": str(self.fixtures),
            "FAKE_DIGESTS": json.dumps(self.digests),
            "FAKE_ANSWERS": json.dumps(self.answers),
        }
        return subprocess.run(
            ["bash", str(_CLUSTER / script), *arguments],
            env=environment,
            capture_output=True,
            text=True,
            check=False,
        )

    def calls(self) -> list[dict[str, Any]]:
        if not self.log.exists():
            return []
        return [json.loads(line) for line in self.log.read_text().splitlines()]


@pytest.fixture
def cluster(tmp_path: Path) -> Cluster:
    return Cluster(tmp_path)


def _manifests(calls: list[dict[str, Any]]) -> str:
    return "\n".join(call["manifest"] for call in calls if call["manifest"])


def test_every_tagged_image_of_a_manifest_is_pinned_by_digest(tmp_path: Path) -> None:
    fixtures = Cluster(tmp_path).fixtures
    directory = tmp_path / "downloads"
    directory.mkdir()
    for name, (url, _) in SOURCES["manifests"].items():
        shutil.copy(fixtures / url.rsplit("/", 1)[1], directory / name)
    for file, tagged, count, digest in SOURCES["pins"]:
        subprocess.run(
            [
                "bash",
                "-c",
                f'set -euo pipefail; source "{_CLUSTER}/prerequisites.sh"; pin_image "$@"',
                "pin",
                str(directory / file),
                tagged,
                count,
                digest,
            ],
            check=True,
        )
    for file, tagged, count, digest in SOURCES["pins"]:
        text = (directory / file).read_text()
        assert text.count(f"{tagged}@{digest}") == int(count)
    for name in SOURCES["manifests"]:
        for line in (directory / name).read_text().splitlines():
            if "image:" in line:
                assert "@sha256:" in line


def test_a_manifest_that_names_an_image_another_number_of_times_is_refused(
    tmp_path: Path,
) -> None:
    manifest = tmp_path / "envoy-gateway.yaml"
    manifest.write_text("image: envoyproxy/gateway:v1.10.0\n")
    result = subprocess.run(
        [
            "bash",
            "-c",
            f'set -euo pipefail; source "{_CLUSTER}/prerequisites.sh"; '
            f'pin_image "{manifest}" envoyproxy/gateway:v1.10.0 3 sha256:{"0" * 64}',
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode != 0
    assert "does not name envoyproxy/gateway:v1.10.0 3 time(s)" in result.stderr


def test_a_manifest_with_another_digest_stops_before_any_cluster_change(
    cluster: Cluster,
) -> None:
    cluster.digests["cert-manager.yaml"] = "0" * 64
    result = cluster.run("install-prerequisites.sh", _CONTEXT)
    assert result.returncode != 0
    assert "SHA-256 mismatch" in result.stderr
    assert cluster.calls() == []


def test_without_options_the_data_plane_service_stays_inside_the_cluster(
    cluster: Cluster,
) -> None:
    result = cluster.run("install-prerequisites.sh", _CONTEXT)
    assert result.returncode == 0, result.stderr
    calls = cluster.calls()
    assert all(call["arguments"][:2] == ["--context", _CONTEXT] for call in calls)
    manifest = _manifests(calls)
    assert "type: ClusterIP" in manifest
    assert "LoadBalancer" not in manifest
    assert "cert-manager" not in json.dumps(calls)


def test_a_load_balancer_receives_the_reserved_address(cluster: Cluster) -> None:
    result = cluster.run("install-prerequisites.sh", _CONTEXT, "--load-balancer", "203.0.113.7")
    assert result.returncode == 0, result.stderr
    manifest = _manifests(cluster.calls())
    assert "        type: LoadBalancer\n        loadBalancerIP: 203.0.113.7\n" in manifest


@pytest.mark.parametrize(
    "arguments",
    [
        ["--load-balancer", "not-an-address"],
        ["--dns01", "synthetic-project", "heartwood"],
        ["--dns01", "synthetic-project", "heartwood", "not-an-account"],
        ["--dns01", "synthetic-project", "zone: x", _ACCOUNT],
        ["--unknown"],
    ],
)
def test_malformed_options_change_nothing(cluster: Cluster, arguments: list[str]) -> None:
    result = cluster.run("install-prerequisites.sh", _CONTEXT, *arguments)
    assert result.returncode == 2
    assert cluster.calls() == []


def test_dns01_installs_cert_manager_with_workload_identity_and_both_issuers(
    cluster: Cluster,
) -> None:
    result = cluster.run(
        "install-prerequisites.sh",
        _CONTEXT,
        "--load-balancer",
        "203.0.113.7",
        "--dns01",
        "synthetic-project",
        "heartwood",
        _ACCOUNT,
    )
    assert result.returncode == 0, result.stderr
    calls = [call["arguments"][2:] for call in cluster.calls()]
    assert [
        "--namespace",
        "cert-manager",
        "annotate",
        "serviceaccount",
        "cert-manager",
        "--overwrite",
        f"iam.gke.io/gcp-service-account={_ACCOUNT}",
    ] in calls
    assert ["--namespace", "cert-manager", "rollout", "restart", "deployment/cert-manager"] in calls
    issuers = _manifests(cluster.calls())
    for name, server in (
        ("letsencrypt", "acme-v02"),
        ("letsencrypt-staging", "acme-staging-v02"),
    ):
        assert f"  name: {name}\n" in issuers
        assert f"server: https://{server}.api.letsencrypt.org/directory" in issuers
    assert issuers.count("project: synthetic-project") == 2
    assert issuers.count("hostedZoneName: heartwood") == 2


def test_an_annotated_cert_manager_account_is_not_restarted(cluster: Cluster) -> None:
    cluster.answers["get serviceaccount cert-manager"] = (_ACCOUNT, 0)
    result = cluster.run(
        "install-prerequisites.sh", _CONTEXT, "--dns01", "synthetic-project", "heartwood", _ACCOUNT
    )
    assert result.returncode == 0, result.stderr
    joined = [" ".join(call["arguments"]) for call in cluster.calls()]
    assert not any("annotate" in call or "rollout restart" in call for call in joined)


def test_removal_deletes_the_load_balancers_before_the_controllers(cluster: Cluster) -> None:
    cluster.answers["get gateways.gateway.networking.k8s.io"] = (
        "heartwood-platform heartwood-sessions\n",
        0,
    )
    cluster.answers["get services"] = ("heartwood-sessions-gateway\n", 0)
    result = cluster.run("remove-prerequisites.sh", _CONTEXT)
    assert result.returncode == 0, result.stderr
    joined = [" ".join(call["arguments"][2:]) for call in cluster.calls()]
    gateway = joined.index(
        "--namespace heartwood-platform delete gateways.gateway.networking.k8s.io "
        "heartwood-sessions --ignore-not-found --wait --timeout 300s"
    )
    balancer = joined.index(
        "--namespace envoy-gateway-system delete service heartwood-sessions-gateway "
        "--ignore-not-found --wait --timeout 600s"
    )
    controllers = [
        index for index, call in enumerate(joined) if call.startswith("delete --filename ")
    ]
    assert len(controllers) == 3
    assert gateway < balancer < min(controllers)


def test_a_load_balancer_that_is_not_released_stops_the_removal(cluster: Cluster) -> None:
    cluster.answers["get services"] = ("heartwood-sessions-gateway\n", 0)
    cluster.answers["delete service heartwood-sessions-gateway"] = ("timed out\n", 1)
    result = cluster.run("remove-prerequisites.sh", _CONTEXT)
    assert result.returncode != 0
    joined = [" ".join(call["arguments"]) for call in cluster.calls()]
    assert not any("delete --filename" in call for call in joined)


def _node_answers(cluster: Cluster, pids: int) -> None:
    node = {
        "metadata": {"name": "node-1"},
        "spec": {},
        "status": {
            "conditions": [{"type": "Ready", "status": "True"}],
            "features": {"supplementalGroupsPolicy": True},
        },
    }
    cluster.answers["get nodes --output json"] = (json.dumps({"items": [node]}), 0)
    cluster.answers["proxy/configz"] = (json.dumps({"kubeletconfig": {"podPidsLimit": pids}}), 0)
    cluster.answers["get node node-1 --output json"] = (json.dumps(node), 0)
    cluster.answers["get pod"] = ("Succeeded", 0)
    cluster.answers["logs user-namespace"] = ("         0 2957836288      65536\n", 0)
    cluster.answers["logs strict-groups"] = ("1000 2000\n", 0)


@pytest.mark.skipif(shutil.which("jq") is None, reason="needs jq")
def test_the_node_check_replaces_a_namespace_left_by_an_earlier_run(cluster: Cluster) -> None:
    _node_answers(cluster, 4096)
    result = cluster.run("check-node-requirements.sh", _CONTEXT, "4096")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "User namespace of a pod with hostUsers: false: separate" in result.stdout
    joined = [" ".join(call["arguments"][2:]) for call in cluster.calls()]
    delete = joined.index(
        "delete namespace hw-node-requirements --ignore-not-found --wait --timeout 180s"
    )
    assert delete < joined.index("create namespace hw-node-requirements")


@pytest.mark.skipif(shutil.which("jq") is None, reason="needs jq")
def test_the_node_check_fails_without_the_pod_process_limit(cluster: Cluster) -> None:
    _node_answers(cluster, -1)
    result = cluster.run("check-node-requirements.sh", _CONTEXT, "4096")
    assert result.returncode != 0
    assert "Pod process limit: -1, expected 4096" in result.stdout


@pytest.mark.skipif(shutil.which("jq") is None, reason="needs jq")
def test_the_node_check_prefers_the_kubelet_configuration(cluster: Cluster) -> None:
    _node_answers(cluster, -1)
    result = cluster.run("check-node-requirements.sh", _CONTEXT, "4096", "4096")
    assert result.returncode != 0
    assert "Pod process limit: -1, expected 4096" in result.stdout


_NOT_FOUND = (
    "",
    1,
    "Error from server (NotFound): the server could not find the requested resource\n",
)


@pytest.mark.skipif(shutil.which("jq") is None, reason="needs jq")
def test_the_node_check_takes_the_configured_limit_when_configz_is_not_found(
    cluster: Cluster,
) -> None:
    _node_answers(cluster, 4096)
    cluster.answers["proxy/configz"] = _NOT_FOUND
    result = cluster.run("check-node-requirements.sh", _CONTEXT, "4096", "4096")
    assert result.returncode == 0, result.stdout + result.stderr
    assert (
        "Pod process limit: 4096 (configured for the node pool; "
        "the node proxy answers NotFound for configz)"
    ) in result.stdout
    assert "(NotFound)" in result.stderr
    result = cluster.run("check-node-requirements.sh", _CONTEXT, "4096", "2048")
    assert result.returncode != 0
    assert "Pod process limit: 2048 (configured for the node pool; " in result.stdout
    assert "configz), expected 4096" in result.stdout


@pytest.mark.skipif(shutil.which("jq") is None, reason="needs jq")
@pytest.mark.parametrize("arguments", [("4096",), ("4096", "")])
def test_the_node_check_fails_without_configz_or_a_configured_limit(
    cluster: Cluster, arguments: tuple[str, ...]
) -> None:
    _node_answers(cluster, 4096)
    cluster.answers["proxy/configz"] = _NOT_FOUND
    result = cluster.run("check-node-requirements.sh", _CONTEXT, *arguments)
    assert result.returncode != 0
    assert (
        "Pod process limit: unknown, the node proxy answers NotFound for configz"
    ) in result.stdout


@pytest.mark.skipif(shutil.which("jq") is None, reason="needs jq")
def test_the_node_check_takes_no_configured_limit_on_another_configz_error(
    cluster: Cluster,
) -> None:
    _node_answers(cluster, 4096)
    cluster.answers["proxy/configz"] = ("", 1, "Error from server (Forbidden): denied\n")
    result = cluster.run("check-node-requirements.sh", _CONTEXT, "4096", "4096")
    assert result.returncode != 0
    assert "Pod process limit: unknown, configz could not be read, expected 4096" in result.stdout
    assert "(Forbidden)" in result.stderr


@pytest.mark.skipif(shutil.which("jq") is None, reason="needs jq")
@pytest.mark.parametrize("body", ["{}", "<html>", ""])
def test_the_node_check_fails_on_an_unusable_configz(cluster: Cluster, body: str) -> None:
    _node_answers(cluster, 4096)
    cluster.answers["proxy/configz"] = (body, 0)
    result = cluster.run("check-node-requirements.sh", _CONTEXT, "4096", "4096")
    assert result.returncode != 0
    assert "Pod process limit: unknown, expected 4096" in result.stdout


def test_a_controller_that_cannot_finish_leaves_its_objects_to_the_cluster_removal(
    cluster: Cluster,
) -> None:
    # Envoy Gateway's finalizer holds the GatewayClass while no controller runs.
    cluster.answers["delete gatewayclasses.gateway.networking.k8s.io heartwood"] = ("", 1)
    result = cluster.run("remove-prerequisites.sh", _CONTEXT)
    assert result.returncode == 0, result.stderr
    assert "left for the removal of the cluster" in result.stderr
    joined = [" ".join(call["arguments"]) for call in cluster.calls()]
    assert sum("delete --filename" in call for call in joined) == 3
