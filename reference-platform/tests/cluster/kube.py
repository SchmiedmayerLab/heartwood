# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""kubectl access to the cluster under test."""

from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass
from typing import Any

CONTROL = "system:serviceaccount:heartwood-platform:heartwood-control"
# The ConfigMap with the platform CA certificate that the tests copy into heartwood-sessions
# for their probe pods.
PROBE_CA = "hw-probe-platform-ca"
# The kinds of cluster the tests run on: the kind cluster of reference-platform/cluster,
# and a GKE cluster of reference-platform/infrastructure/gke.
PROFILES = ("kind", "gke")
# The prefix of the labels that the API server copies from a node to a pod when it binds
# the pod, on clusters with the PodTopologyLabelsAdmission plugin, such as GKE. kind nodes
# carry no topology labels.
_NODE_TOPOLOGY = "topology.kubernetes.io/"


def without_node_topology(labels: dict[str, str]) -> dict[str, str]:
    """The labels of a pod without those that its binding copied from the node."""
    return {key: value for key, value in labels.items() if not key.startswith(_NODE_TOPOLOGY)}


def require_refusal(
    cluster: Cluster, error: str, *messages: str, cluster_refusal: str | None = None
) -> None:
    """Require the platform's refusal of a request, by the parts of its message.

    On a cluster other than kind, an admission layer of the cluster can refuse the request
    before the platform's policy decides; cluster_refusal names that layer's message, which
    then counts as the refusal. On kind only the platform's refusal counts.
    """
    if cluster_refusal is not None and not cluster.on_kind and cluster_refusal in error:
        return
    for message in messages:
        assert message in error, error


@dataclass(frozen=True)
class Cluster:
    context: str
    # One of PROFILES. Node access, the GPU node and the admission layers before the
    # platform's own differ between them.
    profile: str = "kind"

    def __post_init__(self) -> None:
        if self.profile not in PROFILES:
            raise ValueError(f"unknown cluster profile {self.profile!r}")

    @property
    def on_kind(self) -> bool:
        return self.profile == "kind"

    def kubectl(
        self,
        *arguments: str,
        actor: str | None = None,
        document: dict[str, Any] | None = None,
        text_input: str | None = None,
        decode_errors: str = "strict",
    ) -> subprocess.CompletedProcess[str]:
        """Run kubectl, as a ServiceAccount when an actor is given."""
        command = ["kubectl", "--context", self.context]
        if actor is not None:
            command.append(f"--as={actor}")
        command.extend(arguments)
        return subprocess.run(
            command,
            input=text_input if document is None else json.dumps(document),
            capture_output=True,
            text=True,
            errors=decode_errors,
            timeout=300,
        )

    def apply(self, *documents: dict[str, Any]) -> None:
        """Apply objects as the cluster administrator."""
        items = {"apiVersion": "v1", "kind": "List", "items": list(documents)}
        result = self.kubectl("apply", "--server-side", "--filename", "-", document=items)
        assert result.returncode == 0, result.stderr
