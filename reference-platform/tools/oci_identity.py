# This source file is part of the Heartwood open-source project
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
# SPDX-License-Identifier: MIT

"""Resolve content-addressed image manifests for the Linux amd64 nodes of a cluster.

By default each image is pulled on each kind node and its manifests are read from the
node's content store. With --from-registry the manifests are read from the registry by
digest, for a cluster whose nodes the operator cannot reach, such as a GKE cluster.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

# The release runner has the checkout and a system Python without gateway dependencies.
sys.path.insert(
    0, str(Path(__file__).resolve().parents[2] / "packages/gateway/src/heartwood/gateway")
)
from worker_image_identity import check_runtime as check_runtime
from worker_image_identity import manifest_chain


def node_identity(node: str, reference: str, architecture: str) -> dict[str, Any]:
    """Read the exact manifests from a kind node's immutable content store."""
    blobs = manifest_chain(
        reference,
        architecture,
        lambda digest: subprocess.check_output(
            ["docker", "exec", node, "ctr", "-n", "k8s.io", "content", "get", digest], timeout=30
        ),
    )

    inspected = subprocess.check_output(
        ["docker", "exec", node, "crictl", "inspecti", "--output", "json", reference], timeout=30
    )
    return {"manifests": blobs, "config_id": json.loads(inspected)["status"]["id"]}


def registry_manifest(reference: str) -> bytes:
    """Read the raw bytes of one manifest from its registry, with Docker's credentials."""
    return subprocess.check_output(
        ["docker", "buildx", "imagetools", "inspect", "--raw", reference], timeout=60
    )


def registry_identity(reference: str, architecture: str) -> dict[str, Any]:
    """Read the exact manifests of an image pinned by digest from its registry.

    Each manifest is fetched by its digest and kept only when its bytes match it, so the
    chain is the one a node's runtime resolves for this reference. The configuration
    identifier is the selected manifest's configuration digest, which a containerd node
    reports as the image's identifier.
    """
    repository = reference.partition("@")[0]
    blobs = manifest_chain(
        reference, architecture, lambda digest: registry_manifest(f"{repository}@{digest}")
    )
    leaf = json.loads(next(reversed(blobs.values())))
    return {"manifests": blobs, "config_id": leaf["config"]["digest"]}


def main() -> None:
    """Prepare digest evidence for the worker admission policy."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--context", required=True)
    parser.add_argument("--images", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument(
        "--without-replacement-worker",
        action="store_true",
        help="Inspect only the published worker and its OpenShell runtime images.",
    )
    parser.add_argument(
        "--from-registry",
        action="store_true",
        help="Read the manifests from the registry by digest instead of from kind nodes.",
    )
    args = parser.parse_args()
    nodes = json.loads(
        subprocess.check_output(["kubectl", "--context", args.context, "get", "nodes", "-ojson"])
    )["items"]
    if not nodes or any(
        n["status"]["nodeInfo"]["architecture"] != "amd64"
        or n["status"]["nodeInfo"]["operatingSystem"] != "linux"
        for n in nodes
    ):
        raise ValueError("qualification requires Linux amd64 nodes")
    refs = json.loads(args.images.read_text())["image_references"]
    roles = ["worker", "supervisor", "sandbox"]
    if not args.without_replacement_worker:
        roles.insert(1, "replacement_worker")

    def role(name: str) -> str:
        return "worker" if name == "replacement_worker" else name

    evidence = {}
    if args.from_registry:
        # Every node resolves a reference by digest to the same manifests, so each node
        # of the cluster at this time gets the same entries.
        images = {
            refs[name]: {"role": role(name), **registry_identity(refs[name], "amd64")}
            for name in roles
        }
        evidence = {
            item["metadata"]["name"]: {"platform": "linux/amd64", "images": images}
            for item in nodes
        }
    else:
        for item in nodes:
            node = item["metadata"]["name"]
            images = {}
            for name in roles:
                reference = refs[name]
                subprocess.run(
                    ["docker", "exec", node, "crictl", "pull", reference], check=True, timeout=300
                )
                images[reference] = {
                    "role": role(name),
                    **node_identity(node, reference, "amd64"),
                }
            evidence[node] = {"platform": "linux/amd64", "images": images}
    args.output.write_text(json.dumps(evidence))


if __name__ == "__main__":
    main()
