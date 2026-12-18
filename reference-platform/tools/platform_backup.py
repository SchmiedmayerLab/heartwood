# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""What a restore of the platform brings back, and the stop and start of its writers.

The platform's state lies in the volume claims of two namespaces, in the Secrets of the
platform's namespace and in the realm file that Keycloak imported. A restore into a new
cluster brings back exactly the objects that ``restored`` selects, before the chart is
installed, and the chart and the control service create everything else again.
``gke_deployment.py`` applies the selection as the filter of a Backup for GKE restore, and
the cluster tests apply it with the test tool ``tests/cluster/volume_copy.py``.

A backup that is exact across the stores is taken while nothing writes to them.
``stop_writers`` stops the platform's writers in the order in which they call each other
and ``start_writers`` starts them again. Both use only kubectl, through a function that
runs it against one cluster and returns its output, and both can be repeated after an
interruption.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

PLATFORM = "heartwood-platform"
SESSIONS = "heartwood-sessions"
RELEASE = "heartwood-platform"
# The namespaces that hold the platform's state. Session namespaces and job namespaces
# hold none that a restore brings back: the control service and the chart create them.
STATE_NAMESPACES = (PLATFORM, SESSIONS)
REALM = "keycloak-realm"
# The Secrets without which a restored platform would name its researchers and actors
# anew or could not serve its certificates.
REQUIRED_SECRETS = ("platform-ca", "heartwood-actor-key", "heartwood-researcher-ids")
# The claims of the stores that every installation has. A backup without their volumes
# was not taken from a running platform and restores none.
REQUIRED_CLAIMS = ((PLATFORM, "data-heartwood-control-0"), (PLATFORM, "data-postgresql-0"))
# The label of the chart version on the restored realm file.
CHART_LABEL = "helm.sh/chart"
# What an installation records about itself on restored Secrets: the Secret and the
# annotation. A restore is refused when the installation that follows differs in one.
RECORDED = (
    ("heartwood-researcher-ids", "heartwood.platform/issuer"),
    ("postgresql", "heartwood.platform/postgresql-image"),
)
# Marks a workload that stop_writers scaled to zero, with its replicas before.
STOPPED = "heartwood.platform/replicas-before-stop"
GATEWAY_PODS = "heartwood.platform/role=hosted-gateway"
# The metadata by which Helm takes an existing object into a release.
HELM_LABELS = {"app.kubernetes.io/managed-by": "Helm"}
HELM_ANNOTATIONS = {
    "meta.helm.sh/release-name": RELEASE,
    "meta.helm.sh/release-namespace": PLATFORM,
}

# Runs kubectl against the cluster with these arguments and returns its standard output;
# a failed command raises.
Kubectl = Callable[..., str]


@dataclass(frozen=True)
class Selector:
    """Objects of one kind in one namespace, all of them or by name or labels."""

    kind: str
    namespace: str
    name: str = ""
    labels: tuple[tuple[str, str], ...] = ()

    def matches(self, kind: str, namespace: str, name: str, labels: Mapping[str, str]) -> bool:
        """Return whether an object is one of the selected."""
        return (
            (kind, namespace) == (self.kind, self.namespace)
            and self.name in ("", name)
            and all(labels.get(key) == value for key, value in self.labels)
        )


# The one definition of what a restore brings back.
INCLUDED = (
    Selector("PersistentVolumeClaim", PLATFORM),
    Selector("PersistentVolumeClaim", SESSIONS),
    Selector("Secret", PLATFORM),
    Selector("ConfigMap", PLATFORM, REALM),
)
# Helm's release records, so that the chart is installed and not upgraded from a manifest
# of the lost cluster, and the public certificate, which is issued again.
EXCLUDED = (
    Selector("Secret", PLATFORM, labels=(("owner", "helm"),)),
    Selector("Secret", PLATFORM, "heartwood-public-tls"),
)


def restored(item: Mapping[str, Any]) -> bool:
    """Return whether a restore brings back an object, given as its manifest."""
    metadata = item.get("metadata") or {}
    identity = (
        str(item.get("kind", "")),
        str(metadata.get("namespace", "")),
        str(metadata.get("name", "")),
        metadata.get("labels") or {},
    )
    return any(selector.matches(*identity) for selector in INCLUDED) and not any(
        selector.matches(*identity) for selector in EXCLUDED
    )


def state_namespaces() -> list[dict[str, Any]]:
    """Return the two namespaces of the platform's state, as a restore creates them first.

    The chart owns the namespace of the gateways, so it carries the metadata by which Helm
    takes it into the release; the chart then sets its labels.
    """
    return [
        {"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": PLATFORM}},
        {
            "apiVersion": "v1",
            "kind": "Namespace",
            "metadata": {
                "name": SESSIONS,
                "labels": dict(HELM_LABELS),
                "annotations": dict(HELM_ANNOTATIONS),
            },
        },
    ]


def incompatibilities(
    secrets: Mapping[str, Mapping[str, Any]],
    realm: Mapping[str, Any] | None,
    chart: str,
    recorded: Mapping[str, str],
) -> list[str]:
    """Return why restored objects do not fit the installation that follows; empty if they do.

    ``secrets`` holds the restored Secrets by name and ``realm`` the restored realm file.
    ``chart`` is the name and version of the chart to install, and ``recorded`` what its
    rendering records under each annotation of ``RECORDED``.
    """
    reasons = [
        f"the Secret {name} is missing from the restored state"
        for name in REQUIRED_SECRETS
        if name not in secrets
    ]
    if realm is None:
        reasons.append(f"the ConfigMap {REALM} is missing from the restored state")
    else:
        found = ((realm.get("metadata") or {}).get("labels") or {}).get(CHART_LABEL)
        if found != chart:
            reasons.append(
                f"the backup was taken from the chart {found or 'of an unknown version'}, "
                f"and this checkout installs {chart}; restore with the chart of the backup"
            )
    for name, annotation in RECORDED:
        if name not in secrets:
            if name not in REQUIRED_SECRETS:
                reasons.append(f"the Secret {name} is missing from the restored state")
            continue
        found = ((secrets[name].get("metadata") or {}).get("annotations") or {}).get(annotation)
        expected = recorded.get(annotation)
        if not found:
            reasons.append(f"the restored Secret {name} does not record {annotation}")
        elif found != expected:
            reasons.append(
                f"the restored Secret {name} records {annotation} as {found}, and this "
                f"installation has {expected or 'none'}; restore with the values of the backup"
            )
    return reasons


# The platform's writers, in the order in which they stop: first what takes requests and
# starts work, last the stores that the others write to. The model servers hold no state
# and keep running.
_FRONT = (("deployment", "heartwood-console"), ("statefulset", "heartwood-control"))
_SERVICES = (
    ("statefulset", "heartwood-jobs"),
    ("statefulset", "heartwood-data"),
    ("deployment", "litellm"),
    ("deployment", "keycloak"),
    ("statefulset", "versitygw"),
    ("statefulset", "postgresql"),
)
WRITERS = (*_FRONT, *_SERVICES)


def _workload(kubectl: Kubectl, kind: str, name: str) -> dict[str, Any] | None:
    output = kubectl(
        f"--namespace={PLATFORM}", "get", kind, name, "--ignore-not-found", "--output=json"
    )
    found: dict[str, Any] | None = json.loads(output) if output.strip() else None
    return found


def _stop(kubectl: Kubectl, workloads: tuple[tuple[str, str], ...]) -> None:
    for kind, name in workloads:
        found = _workload(kubectl, kind, name)
        if found is None:
            continue
        replicas = int((found.get("spec") or {}).get("replicas", 1))
        annotations = (found.get("metadata") or {}).get("annotations") or {}
        if replicas and STOPPED not in annotations:
            # Recorded before the workload stops, so an interrupted stop is started again.
            kubectl(f"--namespace={PLATFORM}", "annotate", kind, name, f"{STOPPED}={replicas}")
        if replicas:
            kubectl(f"--namespace={PLATFORM}", "scale", kind, name, "--replicas=0")


def _owner(pod: Mapping[str, Any]) -> tuple[str, str]:
    owners = (pod.get("metadata") or {}).get("ownerReferences") or []
    if not owners:
        return ("", "")
    kind, name = str(owners[0].get("kind", "")), str(owners[0].get("name", ""))
    if kind == "ReplicaSet":
        # A Deployment's pods belong to a ReplicaSet named after it with a hash.
        return ("deployment", name.rsplit("-", 1)[0])
    return (kind.lower(), name)


def _wait_until_gone(
    kubectl: Kubectl, workloads: tuple[tuple[str, str], ...], sleep: Callable[[float], None]
) -> None:
    remaining: list[str] = []
    for attempt in range(60):
        if attempt:
            sleep(5)
        pods = json.loads(kubectl(f"--namespace={PLATFORM}", "get", "pods", "--output=json"))
        remaining = [
            str(pod["metadata"]["name"]) for pod in pods["items"] if _owner(pod) in workloads
        ]
        if not remaining:
            return
    raise RuntimeError(f"These pods of the platform did not stop: {', '.join(remaining)}")


def stop_writers(kubectl: Kubectl, sleep: Callable[[float], None] = time.sleep) -> None:
    """Stop everything that writes to the platform's stores and wait until it is gone.

    The console and the control service stop first, so nothing launches a session
    meanwhile. Every session's gateway pod is then deleted, as a stop of the session
    deletes it; the sessions read as stopped and are launched again afterwards. The job
    and data services, the model proxy, Keycloak, the object store and PostgreSQL follow.
    """
    _stop(kubectl, _FRONT)
    _wait_until_gone(kubectl, _FRONT, sleep)
    kubectl(
        f"--namespace={SESSIONS}",
        "delete",
        "pods",
        f"--selector={GATEWAY_PODS}",
        "--ignore-not-found",
        "--wait",
        "--timeout=300s",
    )
    _stop(kubectl, _SERVICES)
    _wait_until_gone(kubectl, _SERVICES, sleep)


def start_writers(kubectl: Kubectl) -> list[tuple[str, str]]:
    """Start the writers that ``stop_writers`` stopped, the stores first.

    Returns the kind and name of each writer that was scaled up again. A writer that
    cannot be started does not keep the others stopped; the call fails after it tried
    each of them.
    """
    failed = []
    started = []
    for kind, name in reversed(WRITERS):
        try:
            found = _workload(kubectl, kind, name)
            if found is None:
                continue
            before = ((found.get("metadata") or {}).get("annotations") or {}).get(STOPPED)
            if before is None:
                continue
            kubectl(f"--namespace={PLATFORM}", "scale", kind, name, f"--replicas={int(before)}")
            kubectl(f"--namespace={PLATFORM}", "annotate", kind, name, f"{STOPPED}-")
            if int(before):
                started.append((kind, name))
        except Exception as error:
            failed.append(f"{kind}/{name}: {error}")
    if failed:
        raise RuntimeError("These writers of the platform did not start: " + "; ".join(failed))
    return started
