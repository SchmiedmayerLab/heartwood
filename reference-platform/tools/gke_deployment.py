# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""Deploy, back up, suspend, resume, remove and roll out the reference platform on GKE.

``deploy`` runs in a project that ``gke_project.py setup`` prepared. It initializes the
OpenTofu configuration in ``infrastructure/gke`` with the state bucket
``gs://PROJECT-heartwood-state``, under the object prefix of ``--state-prefix`` or at the
bucket's root, plans it, and renders the chart with every values file. It shows the
project's resources and the deployment's estimated cost per hour, and asks before it
creates or changes any resource; when the plan has no changes, it first fetches the
cluster's credentials into the kubeconfig, which selects the cluster's context, to compare
the release. It then applies the plan, fetches the cluster's credentials, installs the
cluster prerequisites, checks the node requirements, requests the platform's certificate
when a DNS zone is given, installs or upgrades the chart with the GKE values, the image
values and the cluster facts from the OpenTofu outputs, waits until the platform's
deployments and stateful sets are ready, completes a TLS handshake with the console host
at the reserved address, and prints its addresses. A run whose plan, chart,
prerequisites and values are unchanged asks nothing and reports no changes.

With ``--backup``, the deployment has a backup plan of Backup for GKE, which takes
scheduled backups of the namespaces ``heartwood-platform`` and ``heartwood-sessions``
while the platform runs. The option is given on every run of such a deployment; a run
that would delete the plan stops. A plan that an earlier removal kept is imported into
the OpenTofu state by the confirmed apply, so a new cluster continues it. ``backup``
asks, stops the platform's writers, takes a backup under the plan, checks that it holds
the Secrets and every volume, and starts the platform again.

``deploy --restore BACKUP`` restores a backup of the deployment's plan into a new cluster.
It reads the backup and refuses one that failed or lacks Secrets, volumes or a namespace,
creates the cluster at the Kubernetes minor version of the backup's cluster, or at the
lowest one above it that the release channel offers and that can take the backup, refuses
a cluster that already holds the platform, and restores the volume claims, the Secrets and
the realm file before it installs the chart, which must be the chart, issuer and
PostgreSQL image of the backup. Once the platform is healthy it deletes the restore plan
and names the projects that mount a dataset version, which sessions mount as the restored
object store holds it.
A run that was interrupted is given again with the same arguments; it never uninstalls
the release. A later run leaves ``--restore`` out.

The Kubernetes API's address accepts connections only from the ranges of
``--control-plane-allowlist`` and from the cluster's nodes. The commands reach the API
through the cluster's DNS-based endpoint, which authorizes each request with IAM.

Before ``deploy`` changes a cluster with an installed release, with OpenTofu or its
prerequisites, it takes the update hold, the ConfigMap ``heartwood-update-hold`` in
``heartwood-platform``, with its drain off, renews it once OpenTofu changed the cluster,
and keeps it until the release and the record of the deployed commit are in place. Before
it upgrades the release, it switches the drain on and waits until the control service
stopped every session gateway; a gateway in which work runs is not stopped, and after 30
minutes the command fails without changing the release. It deletes the hold when it ends.
A hold of another command stops the command, and ``suspend``, ``resume``, ``remove``
and ``backup`` as well. ``backup`` takes the hold itself, with its drain off, while the
platform's writers are stopped, ``remove`` through its final backup and the
uninstallation, and ``resume`` while it starts writers that a backup left stopped.

With ``--continuous-deployment``, ``deploy`` also installs the namespace
``heartwood-deployment`` with the ServiceAccount of rollout Jobs, the rights with which
the project's deployment function starts them, the admission policies that confine
them to the published deployment image, and the ConfigMap ``heartwood-deployment`` with
the deployed commit and a digest of what a rollout leaves as it is. Without the option it
removes them.

With ``--qualification``, ``deploy`` also binds ``cluster-admin`` to the service account
``heartwood-qualification`` of the project, which ``gke_project.py setup
--qualification`` creates for the GKE qualification workflow, in the ClusterRoleBinding
``heartwood-qualification``. Without the option it removes that binding.

With ``--provider-client-secret SECRET``, ``deploy`` reads the latest version of the secret
SECRET in the project's Secret Manager before it asks, and, once the cluster exists and
before it installs the chart, creates or replaces the Secret that
``keycloak.identityProvider.clientSecretName`` of the chart values names in
``heartwood-platform`` with that value under the key ``client-secret``, without one
trailing newline. The value passes only through the standard output of gcloud and the
standard input of kubectl. Without the option, a deployment whose values name such a
Secret stops before it installs the chart when the cluster holds no Secret of that name
with the key; with the option, one whose values name no identity provider stops before
anything changes.

``rollout`` runs in such a Job, from the deployment image of a published commit. It reads
the commit's record of published images from ``HEARTWOOD_ROLLOUT_RECORD`` and the commit
that the deployment function found deployed from ``HEARTWOOD_ROLLOUT_OVER``. It takes the
update hold and refuses a cluster whose deployed commit is another one by then, whose
prerequisites, GKE chart values or OpenTofu configuration differ from the commit's, or
whose release runs images of another registry than the record's. It then waits for the
gateways as ``deploy`` does and upgrades the release with the last release's values and
the record's image pins and commit; a failed upgrade is rolled back. It records the
commit and the outcome in the ConfigMap ``heartwood-deployment``.

``remove`` shows the project's resources with their cost and asks before it deletes
anything. It then uninstalls the chart, deletes the platform's namespaces with their
volumes and waits until every persistent volume is gone, removes the prerequisites with
the load balancer, and destroys the OpenTofu resources. An inventory of the project then
shows that no cluster, VM, disk, address or forwarding rule of the deployment is left.
While the deployment's backup plan holds backups, ``remove`` needs ``--keep-backups`` or
``--delete-backups``. With ``--delete-backups`` it deletes the backups and the plan, and
the inventory also shows that none is left. With ``--keep-backups`` it first takes a
backup with the platform stopped, when the cluster can, pauses the plan's schedule and
keeps the plan and its backups, and reports what they cost and when each expires.

``suspend`` shows the project's resources with their cost and asks before it removes
every node of the cluster: it disables autoscaling of every node pool, then resizes the
pools' managed instance groups to zero through Compute Engine, as the spend limit
function resizes them, waits until the groups hold no instance, and ends with an
inventory that shows no VM of the cluster. The cluster, its volumes and its Kubernetes
objects stay, and the schedule of a backup plan is paused, because a cluster without nodes
takes no backup. ``resume`` shows the cost of the running deployment and asks before it
enables autoscaling of each node pool again with the bounds of the OpenTofu state. It
waits for a ready node, resizes the instance groups of the pools with a lower bound above
zero to that bound when no node joins in time, waits until the platform is healthy, as
``deploy`` does, and continues the schedule of a backup plan.

Every command can be run again after an interruption and continue from the state they
find. The commands other than ``rollout`` run ``tofu``, ``gcloud``, ``kubectl``, ``helm``
and ``bash`` with the environment unchanged, so these use the credentials that it
selects: a signed-in account, service account impersonation, or short-lived access tokens
in ``CLOUDSDK_AUTH_ACCESS_TOKEN`` and ``GOOGLE_OAUTH_ACCESS_TOKEN``. They use the
kubeconfig that ``KUBECONFIG`` selects. ``rollout`` runs ``kubectl`` and ``helm`` as the
ServiceAccount of its pod.

Usage: gke_deployment.py deploy --project ID --images VALUES [--values FILE]...
           [--dns-zone ZONE --dns-name NAME [--staging-certificate | --initialize-certificate]]
           [--control-plane-allowlist CIDR]... [--continuous-deployment] [--qualification]
           [--backup [--backup-schedule CRON] [--backup-retain-days DAYS]
           [--restore BACKUP]] [--provider-client-secret SECRET]
           [--state-prefix PREFIX] [--yes]
       gke_deployment.py backup --project ID [--state-prefix PREFIX] [--yes]
       gke_deployment.py remove --project ID [--keep-backups | --delete-backups]
           [--state-prefix PREFIX] [--yes]
       gke_deployment.py suspend --project ID [--state-prefix PREFIX] [--yes]
       gke_deployment.py resume --project ID [--state-prefix PREFIX] [--yes]
       gke_deployment.py rollout
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import io
import ipaddress
import json
import os
import re
import secrets
import signal
import socket
import ssl
import subprocess
import sys
import time
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

import gke_tls_access
import gke_tls_material
import gke_tls_store
import platform_backup
import publish_images
from gke_backup import BackupService, cluster_minor, unusable, version_refusal
from gke_project import (
    BACKUP_NAMESPACE_PER_MONTH,
    BACKUP_STORAGE_PER_GB_MONTH,
    CLUSTER,
    DEPLOYMENT_FUNCTION,
    HOURS_PER_MONTH,
    NODES,
    QUALIFICATION,
    REGION,
    REGISTRY,
    REGISTRY_READER,
    Api,
    Gcloud,
    Inventory,
    Item,
    Result,
    Runner,
    SetupError,
    estimate,
    google_api,
    inventory,
    project_id,
    report,
    run_command,
)
from gke_project import ask as ask_input
from gke_project import cost as project_cost

ROOT = Path(__file__).resolve().parents[2]
INFRASTRUCTURE = ROOT / "reference-platform/infrastructure/gke"
CLUSTER_SCRIPTS = ROOT / "reference-platform/cluster"
CHART = ROOT / "reference-platform/chart/heartwood-platform"
RELEASE = platform_backup.RELEASE
NAMESPACE = platform_backup.PLATFORM
GATEWAY = "heartwood-sessions"
# The backup plan of the OpenTofu configuration in its state.
PLAN_RESOURCE = "google_gke_backup_backup_plan.platform[0]"
# The release channel of the cluster in the OpenTofu configuration, which a test compares.
RELEASE_CHANNEL = "REGULAR"
# The restores of one backup that a deployment creates before it gives up, and the
# checks, 10 seconds apart, for the restored claims to be bound after each.
RESTORE_ATTEMPTS = 3
RESTORE_CHECKS = 12
# The key of the identity provider's client secret in the operator's Secret, and the field
# manager with which a deployment writes it.
CLIENT_SECRET_KEY = "client-secret"
FIELD_MANAGER = "heartwood-gke-deployment"
DATA_PLANE = "envoy-gateway-system"
DATA_PLANE_SERVICE = "heartwood-sessions-gateway"
CERTIFICATE = "heartwood-public"
CERTIFICATE_SECRET = "heartwood-public-tls"
# The boot disk that GKE gives a node when the node pool sets none.
BOOT_DISK_GB = 100
BOOT_DISK_TYPE = "pd-balanced"
# Namespaces that hold the platform's objects and volumes: the chart's two and the ones
# that the control service creates for sessions and project jobs.
PLATFORM_NAMESPACES = re.compile(r"heartwood-platform|heartwood-sessions|hw-s-.+|hw-jobs-.+")
# The checks, 10 seconds apart, for a ready node after a resumption, before and after the
# instance groups are resized.
NODE_WAIT_ATTEMPTS = 36
# The update hold, which the control service reads: while it is in force, the service
# launches no session and stops each gateway that drains for the update.
HOLD = "heartwood-update-hold"
# How long a hold lasts when the deployment that took it does not delete it: the wait
# for the gateways, the rollback of a pending release, the upgrade with its own rollback
# and the health checks fit into it. A deployment renews it once OpenTofu changed the
# cluster. A rollout Job may run as long.
HOLD_LIFETIME = timedelta(hours=2)
# The checks, 10 seconds apart, for the gateways to stop before the release changes.
DRAIN_ATTEMPTS = 180
GATEWAY_PODS = "heartwood.platform/role=hosted-gateway"
CONTROL_SERVICE = "heartwood-control"
# The namespace of rollout Jobs, their ServiceAccount, the fixed name of the Job, and
# the ConfigMap with the deployed commit, which the deployment function reads.
DEPLOYMENT_NAMESPACE = "heartwood-deployment"
DEPLOYER = "heartwood-deployer"
ROLLOUT_JOB = "heartwood-rollout"
MARKER = "heartwood-deployment"
ROLLOUT_RECORD = "HEARTWOOD_ROLLOUT_RECORD"
ROLLOUT_OVER = "HEARTWOOD_ROLLOUT_OVER"
# Statuses of a release that no upgrade continues: the first installation is the operator's.
_NOT_INSTALLED = ("", "pending-install", "uninstalling", "uninstalled")
_SERVICES_REPOSITORY = "/heartwood-platform-services"
_REPOSITORY = re.compile(r"[a-z0-9]+([.-][a-z0-9]+)*(:[0-9]+)?(/[a-z0-9]+([._-][a-z0-9]+)*)+")
_COMMIT = re.compile(r"[0-9a-f]{40}")
_STATE_PREFIX = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,200}")
_DNS_ZONE = re.compile(r"[a-z]([a-z0-9-]{0,61}[a-z0-9])?")
_SECRET_ID = re.compile(r"[A-Za-z0-9_-]{1,255}")
_DNS_NAME = re.compile(r"[a-z0-9]([a-z0-9-]*[a-z0-9])?([.][a-z0-9]([a-z0-9-]*[a-z0-9])?)+")


class RolloutRefusedError(SetupError):
    """A rollout that was refused for a reason which the deployment function may report."""


def cluster_fingerprint() -> str:
    """Return the digest of what a rollout of the chart leaves as it is.

    It covers the prerequisite scripts with their pinned sources, the GKE values of the
    chart and the OpenTofu configuration. ``deploy`` records it, and ``rollout`` upgrades
    only a cluster whose record equals the digest of its own commit.
    """
    # An operator deployment configures the certificate project and the console's
    # Envoy policy. Rollouts reuse those values.
    digest = hashlib.sha256(b"public-tls-store-v1;console-backend-policy-v1\0")
    sources = [
        CLUSTER_SCRIPTS / "prerequisites.sh",
        CLUSTER_SCRIPTS / "install-prerequisites.sh",
        CHART / "values-gke.yaml",
        *sorted(INFRASTRUCTURE.glob("*.tf")),
    ]
    for path in sources:
        digest.update(str(path.relative_to(ROOT)).encode() + b"\0")
        digest.update(path.read_bytes() + b"\0")
    return f"sha256:{digest.hexdigest()}"


def _keeps_cluster(plan: dict[str, Any]) -> bool:
    """Return whether an OpenTofu plan keeps the cluster, neither creating nor replacing it."""
    return not any(
        "create" in (change.get("change") or {}).get("actions", [])
        for change in plan.get("resource_changes", [])
        if change.get("type") == "google_container_cluster"
    )


def _terminated(*_: object) -> None:
    """End a rollout whose pod Kubernetes terminates, through its cleanup."""
    raise SystemExit(143)


def _groups(pool: dict[str, Any]) -> list[tuple[str, str]]:
    """Return the zone and name of each managed instance group of a node pool."""
    groups = []
    for url in pool.get("instanceGroupUrls") or []:
        parts = str(url).split("/")
        groups.append((parts[parts.index("zones") + 1], parts[-1]))
    return groups


def stream_command(arguments: list[str]) -> Result:
    """Run a command with its output on the terminal and return its exit status.

    An interrupt reaches the command as well; the command is left to stop on its own, so
    OpenTofu can release its state lock.
    """
    try:
        process = subprocess.Popen(arguments, stdin=subprocess.DEVNULL)
    except FileNotFoundError:
        return Result(127, "", f"{arguments[0]} is not installed or not on PATH")
    try:
        return Result(process.wait(), "", "")
    except KeyboardInterrupt:
        process.wait()
        raise
    except SystemExit:
        # A rollout that Kubernetes terminates stops its command and ends.
        process.terminate()
        raise


def tls_handshake(address: str, host: str, verify: bool) -> str:
    """Complete a TLS handshake with port 443 of an address for a server name.

    With verify, the certificate must be trusted by the system and name the host. Returns
    the negotiated TLS version; a failed connection or handshake raises OSError.
    """
    context = ssl.create_default_context()
    if not verify:
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
    with (
        socket.create_connection((address, 443), timeout=10) as connection,
        context.wrap_socket(connection, server_hostname=host) as tls,
    ):
        return tls.version() or "TLS"


def _backup_minor(backup: dict[str, Any]) -> str:
    """Return the Kubernetes minor version of a backup's cluster, such as 1.36."""
    minor = cluster_minor(backup, [backup["clusterMetadata"]["gkeVersion"]])
    if minor is None:
        raise SetupError(f"The backup {backup['name']} names no GKE version of its cluster")
    return minor


def _chart_version() -> str:
    """Return the chart's name and version, as its objects carry them in helm.sh/chart."""
    text = (CHART / "Chart.yaml").read_text(encoding="utf-8")
    name = re.search(r"^name: *(\S+)$", text, re.MULTILINE)
    version = re.search(r"^version: *(\S+)$", text, re.MULTILINE)
    if name is None or version is None:
        raise SetupError(f"{CHART / 'Chart.yaml'} names no chart or version")
    return f"{name[1]}-{version[1]}"


def _recorded(rendered: str) -> dict[str, str]:
    """Return what the rendered chart records in the annotations that a restore compares."""
    found = {}
    for _, annotation in platform_backup.RECORDED:
        pattern = rf'^\s*{re.escape(annotation)}: "?([^"\n]*?)"?\s*$'
        values = set(re.findall(pattern, rendered, re.MULTILINE))
        if len(values) == 1:
            found[annotation] = values.pop()
    return found


def _mounted_datasets(rendered: str) -> dict[str, str]:
    """Return the prefix of the mounted dataset version of each project in the rendered chart.

    The settings of the chart's bucket policy writer name it with the grant that seals it.
    """
    found = re.search(r"^( +)bucket-policies\.json: \|\n((?:\1 +\S.*\n?)+)", rendered, re.MULTILINE)
    if found is None:
        return {}
    buckets = json.loads(found[2]).get("buckets") or {}
    return {
        bucket.removeprefix("hw-project-"): str(grant["prefix"])
        for bucket, grants in sorted(buckets.items())
        for grant in grants
        if grant.get("sealed_mount")
    }


def _client_secret_name(rendered: str) -> str:
    """Return the Secret with the identity provider's client secret that Keycloak mounts.

    The rendered chart names it in the vault volume of the Keycloak pod, which it has only
    with an identity provider; without one, the name is empty.
    """
    found = re.search(
        r'^ *- name: vault\n *secret:\n *secretName: "?([a-z0-9.-]+)"?$', rendered, re.MULTILINE
    )
    return found[1] if found else ""


@dataclass(frozen=True)
class Options:
    """The command line of one run."""

    project: str
    yes: bool = False
    images: Path | None = None
    values: tuple[Path, ...] = ()
    dns_zone: str = ""
    dns_name: str = ""
    staging_certificate: bool = False
    initialize_certificate: bool = False
    # The object prefix of the OpenTofu state in the state bucket; empty keeps the state at
    # the bucket's root.
    state_prefix: str = ""
    # The backup plan of Backup for GKE, with its cron schedule in UTC and the days after
    # which a backup is deleted.
    backup: bool = False
    backup_schedule: str = ""
    backup_retain_days: int = 0
    # The backup of the plan that a deployment into a new cluster restores.
    restore: str = ""
    # What a removal does with the backups of the plan.
    keep_backups: bool = False
    delete_backups: bool = False
    # The address ranges from which the Kubernetes API's address accepts connections.
    control_plane_allowlist: tuple[str, ...] = ()
    # Install what the project's deployment function needs to start rollouts.
    continuous_deployment: bool = False
    # Let the project's GKE qualification identity administer the cluster.
    qualification: bool = False
    # The secret in the project's Secret Manager with the identity provider's client secret.
    provider_client_secret: str = ""
    # The text of the record of published images that a rollout installs, and the
    # deployed commit with which the deployment function compared the record's.
    record: str = ""
    over: str = ""


@dataclass
class Deployment:
    """Runs the steps of a deployment or its removal through command runners."""

    options: Options
    run: Runner
    stream: Runner
    # Runs a command with a text on its standard input and captures its output.
    feed: Callable[[list[str], str], Result] = run_command
    ask: Callable[[str], str | None] = ask_input
    out: Callable[[str], None] = print
    sleep: Callable[[float], None] = time.sleep
    handshake: Callable[[str, str, bool], str] = tls_handshake
    # The REST caller of Backup for GKE; by default with the token of gcloud's account.
    api: Api | None = None
    now: Callable[[], datetime] = lambda: datetime.now(UTC)
    gcloud: Gcloud = field(init=False)
    backups: BackupService = field(init=False)

    def __post_init__(self) -> None:
        """Use the captured runner for gcloud and its account for Backup for GKE."""
        self.gcloud = Gcloud(self.run, self.sleep)
        if self.api is None:
            self.api = google_api(self.options.project, self.gcloud)
        self.backups = BackupService(self.options.project, self.api, self.sleep)

    # Commands.

    def _captured(self, *arguments: str) -> str:
        result = self.run(list(arguments))
        if result.returncode != 0:
            raise SetupError(f"{' '.join(arguments[:3])} failed: {result.stderr.strip()}")
        return result.stdout

    def _streamed(self, *arguments: str) -> None:
        result = self.stream(list(arguments))
        if result.returncode != 0:
            detail = f": {result.stderr.strip()}" if result.stderr.strip() else ""
            raise SetupError(
                f"{' '.join(arguments[:3])} failed with status {result.returncode}{detail}"
            )

    def _tofu(self, *arguments: str) -> list[str]:
        return ["tofu", f"-chdir={INFRASTRUCTURE}", *arguments]

    def _variables(self, kubernetes_version: str = "", kept_plan: str = "") -> list[str]:
        options = self.options
        variables = {
            "project_id": options.project,
            "dns_zone": options.dns_zone,
            "dns_name": options.dns_name,
            "control_plane_allowlist": json.dumps(list(options.control_plane_allowlist)),
        }
        if options.backup:
            variables["backup_enabled"] = "true"
        if options.backup_schedule:
            variables["backup_cron_schedule"] = options.backup_schedule
        if options.backup_retain_days:
            variables["backup_retain_days"] = str(options.backup_retain_days)
        if kubernetes_version:
            variables["kubernetes_version"] = kubernetes_version
        if kept_plan:
            variables["kept_backup_plan"] = kept_plan
        return [item for name, value in variables.items() for item in ("-var", f"{name}={value}")]

    def _cluster_kubectl(self, context: str | None) -> platform_backup.Kubectl:
        """Return kubectl for the cluster, as the stop and start of the writers call it."""
        return lambda *arguments: self._captured(*self._kubectl(context, *arguments))

    def _start_writers(self, context: str | None) -> None:
        """Start writers that an interrupted backup left stopped, and wait for each.

        The control service, which alone stops gateways, is ready before a drain counts
        them.
        """
        kubectl = self._cluster_kubectl(context)
        for kind, name in platform_backup.start_writers(kubectl):
            self._streamed(
                *self._kubectl(
                    context,
                    f"--namespace={NAMESPACE}",
                    "rollout",
                    "status",
                    f"{kind}/{name}",
                    "--timeout=600s",
                )
            )

    def _show_cost(self, found: Inventory | None = None) -> None:
        assert self.api is not None
        project_cost(self.options.project, self.gcloud, self.api, self.out, found, self.now)

    def _inventory(self) -> Inventory:
        assert self.api is not None
        return inventory(self.options.project, self.gcloud, self.api)

    # Without a context, kubectl and Helm use the ServiceAccount of the pod they run in.

    def _kubectl(self, context: str | None, *arguments: str) -> list[str]:
        return ["kubectl", *(["--context", context] if context else []), *arguments]

    def _helm(self, context: str | None, *arguments: str) -> list[str]:
        selected = ["--kube-context", context] if context else []
        return ["helm", *selected, *arguments, "--namespace", NAMESPACE]

    def _confirm(self, question: str) -> int | None:
        """Return None to continue, or the exit status after a declined question."""
        if self.options.yes:
            return None
        answer = self.ask(question)
        if answer is not None and answer.strip().lower() == "y":
            return None
        self.out("Stopped; nothing changed.")
        return 1 if answer is None else 0

    def init(self) -> None:
        """Initialize OpenTofu with the project's state bucket and the state prefix."""
        backend = [f"-backend-config=bucket={self.options.project}-heartwood-state"]
        if self.options.state_prefix:
            backend.append(f"-backend-config=prefix={self.options.state_prefix}")
        self._streamed(
            *self._tofu("init", "-input=false", "-reconfigure", "-lockfile=readonly", *backend)
        )

    def outputs(self) -> dict[str, Any]:
        """Return the outputs of the OpenTofu state that have a value, empty when it has none.

        A state that holds only the backup plan, with the cluster gone, lists every output
        with the value null, so an output that is present has a value.
        """
        found = json.loads(self._captured(*self._tofu("output", "-json")) or "{}")
        return {
            name: entry["value"] for name, entry in found.items() if entry.get("value") is not None
        }

    def credentials(self, outputs: dict[str, Any], restore: bool = False) -> str:
        """Fetch the cluster's credentials into the kubeconfig and return its context.

        The kubeconfig names the cluster's DNS-based endpoint, which authorizes each
        request with IAM, so the commands need no address in the control plane allowlist.
        A change outside OpenTofu can stop that endpoint from accepting traffic from
        outside Google Cloud. With `restore`, which a confirmed deployment passes, the
        endpoint is turned on again as the configuration sets it; otherwise the command
        stops and names the fix without changing the cluster.
        """
        name, location = outputs["cluster_name"], outputs["cluster_location"]
        cluster = [name, f"--location={location}", f"--project={self.options.project}"]
        fetch = ["container", "clusters", "get-credentials", *cluster, "--dns-endpoint"]
        result = self.gcloud.call(*fetch)
        if result.returncode != 0 and "allowExternalTraffic is disabled" in result.stderr:
            if not restore:
                raise SetupError(
                    f"The DNS-based endpoint of the cluster {name} refuses traffic from outside "
                    "Google Cloud. Turn it on again with gcloud container clusters update "
                    f"{' '.join(cluster)} --enable-dns-access. A confirmed deployment that "
                    "changes the infrastructure also turns it on again."
                )
            # The apply turns the endpoint on again, but the run needs it before the
            # apply, so it restores the setting first.
            self.out(
                f"The DNS-based endpoint of the cluster {name} refuses traffic from outside "
                "Google Cloud; turning it back on as the configuration sets it (a few minutes)."
            )
            self.gcloud.output("container", "clusters", "update", *cluster, "--enable-dns-access")
            self.out(f"The DNS-based endpoint of the cluster {name} accepts traffic again.")
            result = self.gcloud.call(*fetch)
        if result.returncode != 0:
            raise SetupError(
                f"gcloud container clusters get-credentials failed: {result.stderr.strip()}"
            )
        return f"gke_{self.options.project}_{location}_{name}"

    # Deploy.

    def values(self, outputs: dict[str, Any]) -> dict[str, Any]:
        """Return the chart values that follow from the OpenTofu outputs and the options."""
        gateways: dict[str, Any] = {
            "gateway": {"create": True, "className": "heartwood"},
            "dataPlane": {
                "namespace": DATA_PLANE,
                "podLabels": {
                    "app.kubernetes.io/name": "envoy",
                    "gateway.envoyproxy.io/owning-gateway-name": GATEWAY,
                    "gateway.envoyproxy.io/owning-gateway-namespace": NAMESPACE,
                },
            },
            # The data plane connects to the gateways from the pod address range.
            "trustedProxySources": [outputs["pod_address_range"]],
        }
        values: dict[str, Any] = {
            "control": {"gateways": gateways},
            "console": {"envoyBackendTrafficPolicy": True},
        }
        name = self.options.dns_name
        if name:
            gateways["sessionDomain"] = f"sessions.{name}"
            gateways["gateway"]["certificateSecret"] = self.certificate()["spec"]["secretName"]
            if not self.options.staging_certificate:
                values["deployment"] = {"certificateProject": self.options.project}
            values["console"]["host"] = name
            values["keycloak"] = {"url": f"https://id.{name}"}
        return values

    def certificate(self) -> dict[str, Any]:
        """Return the Certificate of the console, sign-in and session hosts."""
        name = self.options.dns_name
        suffix = "-staging" if self.options.staging_certificate else ""
        issuer = "letsencrypt-staging" if self.options.staging_certificate else "letsencrypt"
        return {
            "apiVersion": "cert-manager.io/v1",
            "kind": "Certificate",
            "metadata": {"name": CERTIFICATE + suffix, "namespace": NAMESPACE},
            "spec": {
                "secretName": CERTIFICATE_SECRET + suffix,
                "issuerRef": {"kind": "ClusterIssuer", "name": issuer},
                "dnsNames": [name, f"id.{name}", f"*.sessions.{name}"],
            },
        }

    def _check_certificate_mode(self, context: str) -> None:
        """Do not leave a production issuer active on a test installation."""
        trusted = self.options.dns_name and not self.options.staging_certificate
        if trusted:
            binding = self._captured(
                *self._kubectl(
                    context,
                    "get",
                    "clusterrolebinding",
                    QUALIFICATION,
                    "--ignore-not-found",
                    "-o",
                    "name",
                )
            )
            if binding.strip():
                raise SetupError("Remove qualification access before enabling public TLS.")
            if self._release(context):
                deployed = self._release_values(context).get("deployment") or {}
                if deployed.get("certificateProject") != self.options.project:
                    raise SetupError("Remove the test installation before enabling public TLS.")
            return
        if self._public_secret(context) is not None:
            raise SetupError("Remove the trusted installation before using test certificates.")
        if self._public_issuer(context):
            raise SetupError("Remove the public Certificate before using test fixtures.")

    def _public_issuer(self, context: str) -> str:
        """Identify the managed Certificate independently of its Secret."""
        crd = self._captured(
            *self._kubectl(
                context,
                "get",
                "crd",
                "certificates.cert-manager.io",
                "--ignore-not-found",
                "-o",
                "name",
            )
        )
        if not crd.strip():
            return ""
        certificate = self._captured(
            *self._kubectl(
                context,
                f"--namespace={NAMESPACE}",
                "get",
                "certificates.cert-manager.io",
                CERTIFICATE,
                "--ignore-not-found",
                "-o",
                "json",
            )
        )
        if not certificate.strip():
            return ""
        spec = json.loads(certificate)["spec"]
        issuer = str(spec["issuerRef"]["name"])
        if spec["secretName"] != CERTIFICATE_SECRET or issuer not in (
            "letsencrypt",
            "letsencrypt-staging",
        ):
            raise SetupError("Cannot identify the managed public Certificate.")
        return issuer

    @contextmanager
    def _retain_before_removal(self, context: str) -> Iterator[None]:
        """Stop the dedicated issuer before reading the last renewal."""
        if not context:
            yield
            return
        issuer = self._public_issuer(context)
        secret = self._public_secret(context)
        if not issuer and secret is None:
            yield
            return
        if secret is None:
            raise SetupError("The public TLS Secret is missing.")
        if issuer == "letsencrypt-staging":
            if (
                secret["metadata"].get("annotations", {}).get("cert-manager.io/issuer-name")
                != issuer
            ):
                raise SetupError("The staging Certificate and its Secret disagree.")
            yield
            return
        if not issuer:
            # A retained pair without its Certificate has no active issuer.
            self._persist_public_tls(context, removing=True)
            yield
            return
        manager = self._kubectl(context, "--namespace=cert-manager")
        deployment = json.loads(
            self._captured(*manager, "get", "deployment", "cert-manager", "-o", "json")
        )
        spec = deployment["spec"]
        replicas = int(spec["replicas"])
        labels = spec["selector"]["matchLabels"]
        if not labels:
            raise SetupError("Cannot identify the cert-manager controller pods.")
        selector = ",".join(f"{key}={value}" for key, value in sorted(labels.items()))
        scale = [*manager, "scale", "deployment/cert-manager"]
        self._streamed(*scale, "--replicas=0")
        try:
            for _ in range(60):
                if not self._captured(
                    *manager, "get", "pods", "--selector", selector, "-o", "name"
                ).strip():
                    self._persist_public_tls(context, removing=True)
                    yield
                    return
                self.sleep(5)
            raise SetupError("The cert-manager controller is still running.")
        except BaseException:
            self._streamed(*scale, f"--replicas={replicas}")
            raise

    def _check_tls_writer(self, context: str | None) -> None:
        """Run the installed renewal writer once and require its authenticated check."""
        name = f"heartwood-tls-check-{secrets.token_hex(6)}"
        command = self._kubectl(context, f"--namespace={NAMESPACE}")
        self._streamed(*command, "create", "job", name, "--from=cronjob/heartwood-public-tls")
        self._streamed(
            *command, "wait", "--for=condition=Complete", f"job/{name}", "--timeout=360s"
        )

    def _tls_store(self, domain: str) -> gke_tls_store.Store:
        assert self.api is not None
        return gke_tls_store.Store(self.options.project, domain, self.api)

    def _public_secret(self, context: str) -> dict[str, Any] | None:
        result = self.run(
            self._kubectl(
                context,
                f"--namespace={NAMESPACE}",
                "get",
                "secret",
                CERTIFICATE_SECRET,
                "--ignore-not-found",
                "--output=json",
            )
        )
        if result.returncode:
            raise SetupError("Cannot check the public TLS Secret.")
        if not result.stdout.strip():
            return None
        try:
            document: dict[str, Any] = json.loads(result.stdout)
            if document["type"] != "kubernetes.io/tls":
                raise ValueError
            return document
        except (ValueError, KeyError, TypeError):
            raise SetupError("Invalid public TLS Secret.") from None

    def _persist_public_tls(self, context: str, *, removing: bool = False) -> None:
        """Require a confirmed copy before reporting success or deleting the cluster."""
        secret = self._public_secret(context)
        if secret is None:
            raise SetupError("The public TLS Secret is missing.")
        try:
            annotations = secret["metadata"]["annotations"]
            if annotations.get("cert-manager.io/issuer-name") != "letsencrypt":
                raise ValueError
            domain = self.options.dns_name
            if removing:
                hosts = annotations["cert-manager.io/alt-names"].split(",")
                domain = min(hosts, key=len)
            if not _DNS_NAME.fullmatch(domain):
                raise ValueError
            pair = {key: secret["data"][key] for key in ("tls.crt", "tls.key")}
            store = self._tls_store(domain)
            if store.load() != pair:
                store.save(pair)
            if removing:
                store.confirm(pair)
        except (KeyError, TypeError, ValueError, RuntimeError):
            raise SetupError(
                "Cannot confirm the public TLS certificate in Secret Manager."
            ) from None

    def _bootstrap_public_tls(self, context: str, work: Path) -> None:
        """Create the Secret once before cert-manager sees its Certificate."""
        domain = self.options.dns_name
        store = self._tls_store(domain)
        if self._public_secret(context) is not None:
            self._persist_public_tls(context)
            return
        try:
            pair = store.load()
            store.confirm(pair)
            if not pair:
                if not self.options.initialize_certificate:
                    raise SetupError(
                        "The TLS store is empty. Check for a retained certificate "
                        "before using --initialize-certificate for first issuance."
                    )
                return
            if not gke_tls_material.reusable(pair, domain):
                self.out("The stored public certificate is due for renewal.")
                return
        except (RuntimeError, ValueError):
            raise SetupError("Cannot verify the stored public TLS certificate.") from None
        namespace = {"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": NAMESPACE}}
        if self._apply(context, "apply", namespace, work).returncode:
            raise SetupError("Cannot prepare the public certificate namespace.")
        annotations = {
            "cert-manager.io/certificate-name": CERTIFICATE,
            "cert-manager.io/issuer-name": "letsencrypt",
            "cert-manager.io/issuer-kind": "ClusterIssuer",
            "cert-manager.io/issuer-group": "cert-manager.io",
            "cert-manager.io/alt-names": ",".join(self.certificate()["spec"]["dnsNames"]),
        }
        document = {
            "apiVersion": "v1",
            "kind": "Secret",
            "type": "kubernetes.io/tls",
            "metadata": {
                "name": CERTIFICATE_SECRET,
                "namespace": NAMESPACE,
                "annotations": annotations,
            },
            "data": pair,
        }
        # create cannot replace a concurrent renewal. Never store a last-applied copy.
        command = self._kubectl(context, "create", "--filename=-")
        if self.feed(command, json.dumps(document)).returncode:
            raise SetupError("Cannot bootstrap the public TLS Secret.")

    def planned(self, plan: dict[str, Any]) -> tuple[list[Item], list[Item]]:
        """Estimate the deployment's cost from an OpenTofu plan.

        Returns the resources that run once the platform is installed, with the minimum
        node count of each pool, and the resources of one node of each pool that scales
        from zero, such as a GPU node while a GPU task runs.
        """
        resources = plan.get("planned_values", {}).get("root_module", {}).get("resources", [])
        protected: list[Item] = []
        clusters: list[dict[str, Any]] = []
        instances: list[dict[str, Any]] = []
        disks: list[dict[str, Any]] = []
        addresses: list[dict[str, Any]] = []
        extra_instances: list[dict[str, Any]] = []
        extra_disks: list[dict[str, Any]] = []
        for resource in resources:
            values = resource.get("values") or {}
            kind = resource.get("type")
            if kind == "google_container_cluster":
                clusters.append(
                    {"name": values.get("name", ""), "location": values.get("location", "")}
                )
            elif kind == "google_gke_backup_backup_plan":
                # The fee counts the namespaces of the plan's latest backup.
                count = len(platform_backup.STATE_NAMESPACES)
                protected.append(
                    Item(
                        f"Backup for GKE, {count} namespaces; each GiB of stored backups adds "
                        f"{BACKUP_STORAGE_PER_GB_MONTH:g} USD per month",
                        count * BACKUP_NAMESPACE_PER_MONTH / HOURS_PER_MONTH,
                    )
                )
            elif kind == "google_compute_address":
                # The load balancer uses the address.
                addresses.append(
                    {"name": values.get("name", ""), "addressType": "EXTERNAL", "status": "IN_USE"}
                )
            elif kind == "google_container_node_pool":
                config = (values.get("node_config") or [{}])[0]
                scaling = (values.get("autoscaling") or [{}])[0]
                name = values.get("name", "")
                count = int(scaling.get("min_node_count") or 0)
                node = {
                    "machineType": config.get("machine_type", ""),
                    "zone": values.get("location", ""),
                    "status": "RUNNING",
                    "scheduling": {"provisioningModel": "SPOT" if config.get("spot") else ""},
                }
                disk = {
                    "type": config.get("disk_type") or BOOT_DISK_TYPE,
                    "zone": values.get("location", ""),
                    "sizeGb": config.get("disk_size_gb") or BOOT_DISK_GB,
                }
                for index in range(max(count, 1)):
                    target = (instances, disks) if count else (extra_instances, extra_disks)
                    target[0].append({**node, "name": f"{name} node {index + 1}"})
                    target[1].append({**disk, "name": f"{name} node {index + 1} boot disk"})
        # The load balancer of the Gateway data plane has one forwarding rule.
        rules = [{"name": "Gateway load balancer", "region": REGION}] if addresses else []
        return (
            [*estimate(clusters, instances, disks, addresses, rules), *protected],
            estimate([], extra_instances, extra_disks, [], []),
        )

    def _release(self, context: str | None) -> dict[str, Any] | None:
        """Return the last revision of the release, or None when it is not installed.

        Any other failure of Helm stops the run, so no step that holds an installed release
        runs without its hold.
        """
        result = self.run(self._helm(context, "history", RELEASE, "--max=1", "--output=json"))
        if result.returncode != 0:
            if "release: not found" in result.stderr:
                return None
            raise SetupError(f"helm history {RELEASE} failed: {result.stderr.strip()}")
        history = json.loads(result.stdout or "[]")
        return history[-1] if history else None

    def _deployed_revision(self, context: str | None) -> dict[str, Any] | None:
        """Return the last revision of the release that Helm deployed, or None without one.

        An upgrade that was interrupted or failed leaves a later revision, pending or
        failed, whose values name a commit that Helm did not deploy.
        """
        history = json.loads(
            self._captured(*self._helm(context, "history", RELEASE, "--output=json")) or "[]"
        )
        return next(
            (entry for entry in reversed(history) if entry.get("status") == "deployed"), None
        )

    def _recover(self, context: str | None, release: dict[str, Any] | None) -> None:
        """Finish a release operation that an interrupted run left pending.

        A pending upgrade or rollback is rolled back to the last revision that Helm
        deployed. The revision before the last one, which Helm takes by default, is the
        failed upgrade itself after an upgrade whose own rollback was interrupted. Helm's
        default applies to a release without a deployed revision.

        A restoring run never uninstalls or rolls back: an uninstallation would delete the
        restored Secrets and the namespace of the gateways with the restored home volumes.
        It deletes Helm's records of the unfinished release instead, and the installation
        that follows takes the objects of the interrupted one into the release.
        """
        status = (release or {}).get("status", "")
        if self.options.restore:
            if status == "uninstalling":
                raise SetupError(
                    "The release is being uninstalled, which deletes restored state. Remove "
                    "the deployment and restore the backup into a new cluster."
                )
            if status.startswith("pending-"):
                self.out(
                    f"The release is {status}; its records are deleted and the chart is "
                    "installed over the restored state again."
                )
                self._streamed(
                    *self._kubectl(
                        context,
                        f"--namespace={NAMESPACE}",
                        "delete",
                        "secrets",
                        f"--selector=owner=helm,name={RELEASE}",
                    )
                )
            return
        if status in ("pending-install", "uninstalling"):
            self.out(f"The release is {status}; it is uninstalled before it is installed again.")
            self._streamed(*self._helm(context, "uninstall", RELEASE, "--wait", "--timeout=15m"))
        elif status in ("pending-upgrade", "pending-rollback"):
            deployed = self._deployed_revision(context)
            target = [] if deployed is None else [str(deployed["revision"])]
            to = "its last deployed revision" if deployed else "the revision before"
            self.out(f"The release is {status}; it is rolled back to {to}.")
            self._streamed(
                *self._helm(context, "rollback", RELEASE, *target, "--wait", "--timeout=20m")
            )

    def _fingerprint(self, files: list[Path], generated: Path) -> str:
        """Return the digest of everything a deployment installs into the cluster.

        It covers the chart, the prerequisite scripts with their pinned sources, every
        value file in order, and the certificate request.
        """
        digest = hashlib.sha256()
        sources = [path for path in sorted(CHART.rglob("*")) if path.is_file()]
        sources += [
            CLUSTER_SCRIPTS / "prerequisites.sh",
            CLUSTER_SCRIPTS / "install-prerequisites.sh",
        ]
        for path in sources:
            digest.update(str(path.relative_to(ROOT)).encode() + b"\0")
            digest.update(path.read_bytes() + b"\0")
        for path in [*files, generated]:
            digest.update(path.read_bytes() + b"\0")
        if self.options.dns_name:
            digest.update(json.dumps(self.certificate(), sort_keys=True).encode())
        return f"gke-deployment sha256:{digest.hexdigest()}"

    def _release_changes(
        self, context: str, files: list[Path], outputs: dict[str, Any], generated: Path
    ) -> bool:
        """Write the generated values and return whether the release differs from them.

        The release's description holds the fingerprint of the chart and values of its
        last installation; a release that is not deployed counts as changed.
        """
        generated.write_text(json.dumps(self.values(outputs), indent=2))
        release = self._release(context)
        return not (
            release is not None
            and release.get("status") == "deployed"
            and release.get("description") == self._fingerprint(files, generated)
        )

    def _preflight(self, files: list[Path], outputs: dict[str, Any] | None, work: Path) -> str:
        """Render the chart with the deployment's values before anything is created.

        Before the first apply, a stand-in pod range takes the place of the OpenTofu
        output, and a stand-in API server address the place of the cluster's. Returns the
        rendered manifests.
        """
        values = work / "preflight-values.json"
        facts = outputs or {"pod_address_range": "10.20.0.0/16"}
        values.write_text(json.dumps(self.values(facts)))
        arguments = ["helm", "template", RELEASE, str(CHART), "--namespace", NAMESPACE]
        for path in [*files, values]:
            arguments += ["--values", str(path)]
        arguments += ["--set-json", 'sessions.apiServer=[{"cidr":"10.96.0.1/32","port":443}]']
        result = self.run(arguments)
        if result.returncode != 0:
            raise SetupError(
                f"The chart does not render with these values: {result.stderr.strip()}"
            )
        return result.stdout

    def _check_tls(self, context: str, address: str) -> None:
        """Complete a TLS handshake with the console host at the reserved address."""
        options = self.options
        host = options.dns_name
        source = "the Let's Encrypt staging environment"
        if not host:
            values = json.loads(
                self._captured(
                    *self._helm(context, "get", "values", RELEASE, "--all", "--output=json")
                )
            )
            host = str((values.get("console") or {}).get("host") or "")
            gateway = ((values.get("control") or {}).get("gateways") or {}).get("gateway") or {}
            provided = gateway.get("certificateSecret")
            source = "the operator's Secret" if provided else "the platform CA"
        verify = bool(options.dns_name) and not options.staging_certificate
        error: OSError | None = None
        for attempt in range(30):
            if attempt:
                self.sleep(10)
            try:
                version = self.handshake(address, host, verify)
            except ssl.SSLCertVerificationError as failure:
                error = OSError(
                    f"the trust store of this machine did not verify the certificate: "
                    f"{failure.verify_message or failure}"
                )
                continue
            except OSError as failure:
                error = failure
                continue
            if verify:
                self.out(
                    f"TLS: {address} presented a certificate for {host} that this machine "
                    f"trusts ({version})."
                )
            else:
                self.out(
                    f"TLS: the handshake with {address} for {host} completed ({version}); the "
                    f"certificate, from {source}, was not verified."
                )
            return
        raise SetupError(f"No TLS handshake with {address} for {host}: {error}")

    def _wait_for_address(self, context: str, address: str) -> None:
        for attempt in range(60):
            if attempt:
                self.sleep(10)
            found = self._captured(
                *self._kubectl(
                    context,
                    f"--namespace={DATA_PLANE}",
                    "get",
                    "service",
                    DATA_PLANE_SERVICE,
                    "--ignore-not-found",
                    "--output=jsonpath={.status.loadBalancer.ingress[0].ip}",
                )
            ).strip()
            if found == address:
                return
        raise SetupError(f"The load balancer did not receive the address {address}")

    def _check_workloads(self, context: str | None) -> None:
        """Wait until the platform's deployments, stateful sets and Gateway are ready."""
        self._streamed(
            *self._kubectl(
                context,
                f"--namespace={NAMESPACE}",
                "wait",
                "--for=condition=Available",
                "deployment",
                "--all",
                "--timeout=600s",
            )
        )
        for name in self._captured(
            *self._kubectl(
                context,
                f"--namespace={NAMESPACE}",
                "get",
                "statefulsets",
                "--output=jsonpath={.items[*].metadata.name}",
            )
        ).split():
            self._streamed(
                *self._kubectl(
                    context,
                    f"--namespace={NAMESPACE}",
                    "rollout",
                    "status",
                    f"statefulset/{name}",
                    "--timeout=600s",
                )
            )
        self._streamed(
            *self._kubectl(
                context,
                f"--namespace={NAMESPACE}",
                "wait",
                "--for=condition=Programmed",
                f"gateway/{GATEWAY}",
                "--timeout=600s",
            )
        )

    def _check_health(self, context: str, address: str) -> None:
        """Wait until the platform is healthy and answers at the reserved address.

        Health: the platform's deployments and stateful sets, the certificate that the
        Gateway's listeners present, and the Gateway with its load balancer at the
        reserved address. A workload without replicas counts as available, so the commands
        start writers that an interrupted backup left stopped before, under their hold.
        """
        if self.options.dns_name:
            self._streamed(
                *self._kubectl(
                    context,
                    f"--namespace={NAMESPACE}",
                    "wait",
                    "--for=condition=Ready",
                    f"certificate/{self.certificate()['metadata']['name']}",
                    "--timeout=900s",
                )
            )
        self._check_workloads(context)
        self._wait_for_address(context, address)
        self._check_tls(context, address)

    # The update hold.

    def _apply(
        self, context: str | None, verb: str, document: dict[str, Any], work: Path
    ) -> Result:
        """Write a manifest and run kubectl create, replace, apply or delete with it."""
        manifest = work / f"{verb}-{document['metadata'].get('name', 'objects')}.json"
        manifest.write_text(json.dumps(document))
        extra = ["--ignore-not-found", "--wait=false"] if verb == "delete" else []
        return self.run(self._kubectl(context, verb, f"--filename={manifest}", *extra))

    def _config_map(self, context: str | None, namespace: str, name: str) -> dict[str, Any] | None:
        """Return a ConfigMap, or None when it does not exist."""
        found = self._captured(
            *self._kubectl(
                context,
                f"--namespace={namespace}",
                "get",
                "configmap",
                name,
                "--ignore-not-found",
                "--output=json",
            )
        )
        document: dict[str, Any] | None = json.loads(found) if found.strip() else None
        return document

    def _expired_hold(self, context: str | None) -> dict[str, Any] | None:
        """Return a hold that expired, or None without a hold; a hold in force stops the run."""
        existing = self._config_map(context, NAMESPACE, HOLD)
        if existing is None:
            return None
        data = existing.get("data") or {}
        until = "it is deleted"
        try:
            expires = datetime.fromisoformat(data["expires_at"])
            expired = expires <= self.now()
            until = expires.isoformat(timespec="seconds")
        except (KeyError, TypeError, ValueError):
            # A hold without a readable expiry is in force for the control service too.
            expired = False
        if not expired:
            raise RolloutRefusedError(
                f"Another command ({data.get('holder', 'unnamed')}) holds the platform "
                f"until {until}. When that command has ended, delete the "
                f"ConfigMap {HOLD} in {NAMESPACE} and run the command again."
            )
        return existing

    def _take_hold(self, context: str | None, holder: str, work: Path) -> str:
        """Take the update hold and return the holder that releases it.

        The hold names ``drain: "false"``, so the control service refuses launches and
        stops no gateway until _drain switches the drain on. The creation fails when a
        hold exists, so two commands never hold at once. A hold that expired is
        replaced at the version that was read, so only one of two commands that find
        it takes it.
        """
        now = self.now()
        holder = f"{holder}, started {now.isoformat(timespec='seconds')}"
        hold: dict[str, Any] = {
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "metadata": {"name": HOLD, "namespace": NAMESPACE},
            "data": {
                "holder": holder,
                "expires_at": (now + HOLD_LIFETIME).isoformat(),
                "drain": "false",
            },
        }
        existing = self._expired_hold(context)
        verb = "create"
        if existing is not None:
            hold["metadata"]["resourceVersion"] = existing["metadata"]["resourceVersion"]
            verb = "replace"
        result = self._apply(context, verb, hold, work)
        if result.returncode != 0:
            raise RolloutRefusedError(
                f"The update hold could not be taken; another command may hold it: "
                f"{result.stderr.strip()}"
            )
        self.out(f"Took the update hold {HOLD}; the control service launches no session.")
        return holder

    def _release_hold(self, context: str | None, holder: str, work: Path) -> None:
        """Delete the update hold of this run; a failure leaves it to its expiry.

        The deletion names the version of the hold that was read, so a hold that another
        command took after this one's expired stays.
        """
        try:
            existing = self._config_map(context, NAMESPACE, HOLD)
            if existing is None or (existing.get("data") or {}).get("holder") != holder:
                return
            options = work / "release-hold.json"
            options.write_text(
                json.dumps(
                    {
                        "apiVersion": "v1",
                        "kind": "DeleteOptions",
                        "preconditions": {
                            "resourceVersion": existing["metadata"]["resourceVersion"]
                        },
                    }
                )
            )
            self._captured(
                *self._kubectl(
                    context,
                    "delete",
                    f"--raw=/api/v1/namespaces/{NAMESPACE}/configmaps/{HOLD}",
                    f"--filename={options}",
                )
            )
            self.out(f"Released the update hold {HOLD}.")
        except (SetupError, ValueError, KeyError) as error:
            self.out(
                f"The update hold {HOLD} could not be released and ends "
                f"{int(HOLD_LIFETIME.total_seconds()) // 60} minutes after it was taken: {error}"
            )

    def _hold_release(self, context: str, work: Path, command: str = "deploy") -> str | None:
        """Take the update hold of a cluster with an installed release and return its holder.

        A cluster without an installed release has no gateway and no rollout, so the run
        only stops when a hold is in force there, and returns None.
        """
        if (self._release(context) or {}).get("status", "") in _NOT_INSTALLED:
            self._expired_hold(context)
            return None
        return self._take_hold(context, command, work)

    def _change_hold(
        self, context: str | None, holder: str, data: dict[str, str], work: Path
    ) -> str | None:
        """Write keys of this run's hold at the version that was read.

        Returns None, or the reason why the hold was not changed: it is gone, another
        command took it, or it changed after it was read.
        """
        existing = self._config_map(context, NAMESPACE, HOLD)
        if existing is None or (existing.get("data") or {}).get("holder") != holder:
            return "it is gone"
        changed = {
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "metadata": {
                "name": HOLD,
                "namespace": NAMESPACE,
                "resourceVersion": existing["metadata"]["resourceVersion"],
            },
            "data": {**existing["data"], **data},
        }
        replaced = self._apply(context, "replace", changed, work)
        if replaced.returncode != 0:
            return replaced.stderr.strip() or "kubectl replace failed"
        return None

    def _renew_hold(self, context: str, holder: str, work: Path) -> None:
        """Let this run's hold last its whole lifetime from now on.

        OpenTofu can take long to change the cluster. A hold that is gone or changed stops
        the run before the prerequisites or the release change.
        """
        expires = (self.now() + HOLD_LIFETIME).isoformat()
        if reason := self._change_hold(context, holder, {"expires_at": expires}, work):
            raise RolloutRefusedError(
                f"The update hold {HOLD} of this deployment could not be renewed after "
                f"OpenTofu changed the cluster: {reason}; the release was not changed."
            )

    def _drain(self, context: str | None, holder: str, work: Path) -> None:
        """Switch the drain of this run's hold on and wait until no session gateway runs.

        The hold is replaced at the version that was read, so the drain applies only to
        the hold of this run. The first check follows a pause, so a launch that began
        before the hold has created its pod. The gateways are counted in every namespace,
        because the chart value sessions.namespace names theirs. A gateway in which work runs is not
        stopped; when one is left after DRAIN_ATTEMPTS checks, the command fails before
        the release changes. It fails at once when gateways run and the control service,
        which alone stops them, has no ready replica.
        """
        if reason := self._change_hold(context, holder, {"drain": "true"}, work):
            raise RolloutRefusedError(
                f"The drain of the update hold {HOLD} could not be switched on: {reason}; "
                "the release was not changed."
            )
        self.out(
            "Waiting until the control service stopped every session gateway; a gateway in "
            "which a command, an agent turn or a transfer runs keeps running until it ended."
        )
        names: list[str] = []
        for attempt in range(DRAIN_ATTEMPTS):
            self.sleep(10)
            names = self._captured(
                *self._kubectl(
                    context,
                    "get",
                    "pods",
                    "--all-namespaces",
                    f"--selector={GATEWAY_PODS}",
                    "--output=jsonpath={.items[*].metadata.name}",
                )
            ).split()
            if not names:
                return
            if attempt == 0 and not self._control_ready(context):
                self._name_gateways(names)
                raise RolloutRefusedError(
                    f"The control service has no ready replica, so nothing stops the "
                    f"{len(names)} session gateway(s) that run; the release was not changed. "
                    f"Delete the pods with the label {GATEWAY_PODS}, which ends the work in "
                    "them, and deploy again."
                )
        self._name_gateways(names)
        raise RolloutRefusedError(
            f"{len(names)} session gateway(s) still ran work after "
            f"{DRAIN_ATTEMPTS * 10 // 60} minutes; the release was not changed."
        )

    def _name_gateways(self, names: list[str]) -> None:
        """Name the gateway pods that kept the release from changing, in the log alone.

        The refusal, which a rollout records for the deployment function, gives only
        their number, because the names identify sessions.
        """
        self.out(f"Session gateway pods that kept the release from changing: {', '.join(names)}")

    def _control_ready(self, context: str | None) -> bool:
        ready = self._captured(
            *self._kubectl(
                context,
                f"--namespace={NAMESPACE}",
                "get",
                "statefulset",
                CONTROL_SERVICE,
                "--ignore-not-found",
                "--output=jsonpath={.status.readyReplicas}",
            )
        ).strip()
        return ready.isdigit() and int(ready) > 0

    # Continuous deployment.

    def deployment_objects(self, repository: str) -> list[dict[str, Any]]:
        """Return what the project's deployment function needs to start rollouts.

        The function's service account may create the Job heartwood-rollout and read it,
        delete it and read the ConfigMap with the deployed commit, in this namespace only.
        The Job's ServiceAccount administers the cluster, so two admission policies admit
        in the namespace only that Job and only pods that run as that ServiceAccount, with
        one container of the deployment image ``repository`` by digest that runs the
        image's own command, without a lifecycle hook or a probe, with no variable but the
        rollout's two by value, and with no volume but empty directories and the token
        volume that Kubernetes adds. A third policy refuses every command in, attachment to,
        port forward of and proxied request to a pod in the namespace, which would reach a
        process that holds the pod's token.
        """
        function = f"{DEPLOYMENT_FUNCTION}@{self.options.project}.iam.gserviceaccount.com"
        labels = {"app.kubernetes.io/name": "heartwood-deployment"}

        def metadata(name: str, *, namespaced: bool = True) -> dict[str, Any]:
            scope = {"namespace": DEPLOYMENT_NAMESPACE} if namespaced else {}
            return {"name": name, **scope, "labels": labels}

        prefix = f"{repository}@sha256:"
        # The deployment image by digest, with nothing that runs another command in it:
        # no command or arguments of its own, no lifecycle hook and no probe.
        container = (
            f"c.image.startsWith('{prefix}') && "
            f"c.image.substring({len(prefix)}).matches('^[0-9a-f]{{64}}$') && "
            "!has(c.command) && !has(c.args) && !has(c.lifecycle) && "
            "!has(c.livenessProbe) && !has(c.readinessProbe) && !has(c.startupProbe)"
        )
        # The volume that Kubernetes adds to a pod for the token of its ServiceAccount, with
        # the token, the cluster's CA certificate and the pod's namespace.
        token = (
            "v.name.startsWith('kube-api-access-') && has(v.projected) && "
            "v.projected.sources.all(s, has(s.serviceAccountToken) ? "
            "!has(s.serviceAccountToken.audience) : has(s.configMap) ? "
            "s.configMap.name == 'kube-root-ca.crt' : has(s.downwardAPI) && "
            "s.downwardAPI.items.all(i, has(i.fieldRef) && "
            "i.fieldRef.fieldPath == 'metadata.namespace'))"
        )

        def pod_rules(pod: str) -> list[tuple[str, str]]:
            """Return the rules for the pod specification at the expression ``pod``."""
            return [
                (
                    f"{pod}.?serviceAccountName.orValue('') == '{DEPLOYER}'",
                    f"A pod in this namespace runs as the ServiceAccount {DEPLOYER}.",
                ),
                (
                    f"size({pod}.containers) == 1 && !has({pod}.initContainers) && "
                    f"!has({pod}.ephemeralContainers) && {pod}.containers.all(c, {container})",
                    "A pod in this namespace has one container, of the deployment image by "
                    "digest, which runs the image's own command without a hook or a probe, "
                    "and no init or ephemeral container.",
                ),
                (
                    f"{pod}.containers.all(c, !has(c.envFrom) && (!has(c.env) || c.env.all(e, "
                    f"e.name in ['{ROLLOUT_RECORD}', '{ROLLOUT_OVER}'] && !has(e.valueFrom))))",
                    f"The container takes only the variables {ROLLOUT_RECORD} and "
                    f"{ROLLOUT_OVER}, by value.",
                ),
                (
                    f"!has({pod}.volumes) || {pod}.volumes.all(v, has(v.emptyDir) || {token})",
                    "A pod in this namespace mounts only empty directories and the token "
                    "volume of its ServiceAccount.",
                ),
            ]

        job_rules = [
            (
                f"object.metadata.name == '{ROLLOUT_JOB}'",
                f"Only the Job {ROLLOUT_JOB} runs in this namespace.",
            ),
            *pod_rules("object.spec.template.spec"),
        ]

        def policy(
            name: str,
            group: str,
            resources: list[str],
            rules: list[tuple[str, str]],
            operations: tuple[str, ...] = ("CREATE", "UPDATE"),
        ) -> list[dict[str, Any]]:
            api = "admissionregistration.k8s.io/v1"
            return [
                {
                    "apiVersion": api,
                    "kind": "ValidatingAdmissionPolicy",
                    "metadata": metadata(name, namespaced=False),
                    "spec": {
                        "failurePolicy": "Fail",
                        "matchConstraints": {
                            "resourceRules": [
                                {
                                    "apiGroups": [group],
                                    "apiVersions": ["*"],
                                    "operations": list(operations),
                                    "resources": resources,
                                }
                            ]
                        },
                        "validations": [
                            {"expression": expression, "message": message}
                            for expression, message in rules
                        ],
                    },
                },
                {
                    "apiVersion": api,
                    "kind": "ValidatingAdmissionPolicyBinding",
                    "metadata": metadata(name, namespaced=False),
                    "spec": {
                        "policyName": name,
                        "validationActions": ["Deny"],
                        "matchResources": {
                            "namespaceSelector": {
                                "matchLabels": {"kubernetes.io/metadata.name": DEPLOYMENT_NAMESPACE}
                            }
                        },
                    },
                },
            ]

        rbac = "rbac.authorization.k8s.io"
        return [
            {
                "apiVersion": "v1",
                "kind": "Namespace",
                "metadata": {
                    "name": DEPLOYMENT_NAMESPACE,
                    "labels": {**labels, "pod-security.kubernetes.io/enforce": "restricted"},
                },
            },
            {
                "apiVersion": "v1",
                "kind": "ServiceAccount",
                "metadata": metadata(DEPLOYER),
            },
            # The rollout upgrades the chart, which holds cluster-wide roles and policies.
            {
                "apiVersion": f"{rbac}/v1",
                "kind": "ClusterRoleBinding",
                "metadata": metadata(DEPLOYER, namespaced=False),
                "roleRef": {"apiGroup": rbac, "kind": "ClusterRole", "name": "cluster-admin"},
                "subjects": [
                    {
                        "kind": "ServiceAccount",
                        "name": DEPLOYER,
                        "namespace": DEPLOYMENT_NAMESPACE,
                    }
                ],
            },
            {
                "apiVersion": f"{rbac}/v1",
                "kind": "Role",
                "metadata": metadata(DEPLOYMENT_FUNCTION),
                "rules": [
                    # A creation cannot be limited to a name; the admission policy does that.
                    {"apiGroups": ["batch"], "resources": ["jobs"], "verbs": ["create"]},
                    {
                        "apiGroups": ["batch"],
                        "resources": ["jobs"],
                        "resourceNames": [ROLLOUT_JOB],
                        "verbs": ["get", "delete"],
                    },
                    {
                        "apiGroups": [""],
                        "resources": ["configmaps"],
                        "resourceNames": [MARKER],
                        "verbs": ["get"],
                    },
                ],
            },
            {
                "apiVersion": f"{rbac}/v1",
                "kind": "RoleBinding",
                "metadata": metadata(DEPLOYMENT_FUNCTION),
                "roleRef": {"apiGroup": rbac, "kind": "Role", "name": DEPLOYMENT_FUNCTION},
                # GKE names a service account that IAM authenticated by its email.
                "subjects": [{"apiGroup": rbac, "kind": "User", "name": function}],
            },
            *policy("heartwood-rollout-jobs", "batch", ["jobs"], job_rules),
            *policy(
                "heartwood-rollout-pods",
                "",
                ["pods", "pods/ephemeralcontainers"],
                pod_rules("object.spec"),
            ),
            # The pod of a rollout holds the token of a cluster administrator.
            *policy(
                "heartwood-rollout-connections",
                "",
                ["pods/exec", "pods/attach", "pods/portforward", "pods/proxy"],
                [
                    (
                        "false",
                        "No command runs in, no client attaches to, no port is forwarded from "
                        "and no request is proxied to a pod in this namespace.",
                    )
                ],
                operations=("CONNECT",),
            ),
        ]

    def _marker(self, context: str | None) -> dict[str, str] | None:
        """Return the record of the deployed commit, or None when the cluster has none."""
        found = self._config_map(context, DEPLOYMENT_NAMESPACE, MARKER)
        if found is None:
            return None
        data: dict[str, str] = found.get("data") or {}
        return data

    def _write_marker(self, context: str | None, data: dict[str, str], work: Path) -> None:
        document = {
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "metadata": {"name": MARKER, "namespace": DEPLOYMENT_NAMESPACE},
            "data": data,
        }
        result = self._apply(context, "apply", document, work)
        if result.returncode != 0:
            raise SetupError(f"kubectl apply of {MARKER} failed: {result.stderr.strip()}")

    def _release_values(self, context: str | None, revision: int | None = None) -> dict[str, Any]:
        """Return the values of the last revision of the release, or of the one given."""
        selected = [] if revision is None else [f"--revision={revision}"]
        values: dict[str, Any] = json.loads(
            self._captured(
                *self._helm(context, "get", "values", RELEASE, *selected, "--all", "--output=json")
            )
        )
        return values

    def _published_registry(self, values: dict[str, Any]) -> str | None:
        """Return the registry of a release's published images, or None when it runs others.

        The registry is the part of images.platformServices before the image's name, such
        as ghcr.io/OWNER.
        """
        services = str((values.get("images") or {}).get("platformServices") or "")
        repository = services.partition("@")[0]
        if not repository.endswith(_SERVICES_REPOSITORY) or not _REPOSITORY.fullmatch(repository):
            return None
        return repository.removesuffix(_SERVICES_REPOSITORY)

    def _await_admission(self, context: str, work: Path) -> None:
        """Wait until the API server refuses a Job that the admission policy excludes."""
        probe = {
            "apiVersion": "batch/v1",
            "kind": "Job",
            "metadata": {"name": f"{ROLLOUT_JOB}-probe", "namespace": DEPLOYMENT_NAMESPACE},
            "spec": {
                "template": {
                    "spec": {
                        "restartPolicy": "Never",
                        "containers": [{"name": "probe", "image": "registry.invalid/probe"}],
                    }
                }
            },
        }
        manifest = work / "admission-probe.json"
        manifest.write_text(json.dumps(probe))
        for attempt in range(30):
            if attempt:
                self.sleep(2)
            # A server-side dry run passes admission and creates nothing.
            result = self.run(
                self._kubectl(context, "create", "--dry-run=server", f"--filename={manifest}")
            )
            if result.returncode != 0 and "heartwood-rollout-jobs" in result.stderr:
                return
        raise SetupError(
            "The admission policy heartwood-rollout-jobs does not refuse a Job of another "
            "shape, so the deployment function received no rights."
        )

    def _continuous_deployment(self, context: str, work: Path) -> None:
        """Install or remove what the deployment function needs, as the options say."""
        objects = {"apiVersion": "v1", "kind": "List", "metadata": {}}
        if not self.options.continuous_deployment:
            removed = self._apply(
                context, "delete", {**objects, "items": self.deployment_objects("")}, work
            )
            if removed.returncode != 0:
                raise SetupError(
                    f"kubectl delete of {DEPLOYMENT_NAMESPACE} failed: {removed.stderr.strip()}"
                )
            if removed.stdout.strip():
                self.out(
                    f"Removed the namespace {DEPLOYMENT_NAMESPACE} with the rights of "
                    "rollouts, because the deployment has no --continuous-deployment."
                )
            return
        # What runs is the last revision that Helm deployed, as for a rollout.
        deployed = self._deployed_revision(context)
        if deployed is None:
            raise SetupError("--continuous-deployment needs a deployed revision of the release.")
        values = self._release_values(context, int(deployed["revision"]))
        registry = self._published_registry(values)
        if registry is None:
            services = str((values.get("images") or {}).get("platformServices") or "")
            raise SetupError(
                "--continuous-deployment needs the published images: images.platformServices "
                f"is {services or 'empty'}, which is no heartwood-platform-services image."
            )
        repository = f"{registry}/heartwood-deployment"
        commit = str((values.get("deployment") or {}).get("commit") or "")
        if not _COMMIT.fullmatch(commit):
            commit = ""
        # The namespace and the admission policies come first. The Job's ServiceAccount and
        # the function's rights follow only once the API server enforces the policies,
        # which takes a moment after their creation.
        confining = ("Namespace", "ValidatingAdmissionPolicy", "ValidatingAdmissionPolicyBinding")
        every = self.deployment_objects(repository)
        for enforced, items in (
            (False, [item for item in every if item["kind"] in confining]),
            (True, [item for item in every if item["kind"] not in confining]),
        ):
            if enforced:
                self._await_admission(context, work)
            applied = self._apply(context, "apply", {**objects, "items": items}, work)
            if applied.returncode != 0:
                raise SetupError(
                    f"kubectl apply of {DEPLOYMENT_NAMESPACE} failed: {applied.stderr.strip()}"
                )
        # An operator can install different images at the same revision. Invalidate
        # the previous Job's confirmation, including its separately patched key.
        self._write_marker(
            context, {"commit": commit, "fingerprint": cluster_fingerprint(), "rollout": "{}"}, work
        )
        self.out("")
        self.out(
            f"Continuous deployment: the deployment function of {self.options.project} may "
            f"start rollouts with {repository}."
        )
        if commit:
            self.out(f"Deployed commit: {commit}")
        else:
            self.out(
                "The release names no commit in deployment.commit, so the function starts no "
                "rollout until a deployment with the values of publish_images.py values."
            )

    def qualification_binding(self) -> dict[str, Any]:
        """Return the binding of cluster-admin to the project's qualification identity.

        The qualification installs chart values, launches a session and creates
        cluster-wide objects around it. Its identity signs in only from the GitHub
        environment of the qualification, whose reviewers approve each run.
        """
        rbac = "rbac.authorization.k8s.io"
        identity = f"{QUALIFICATION}@{self.options.project}.iam.gserviceaccount.com"
        return {
            "apiVersion": f"{rbac}/v1",
            "kind": "ClusterRoleBinding",
            "metadata": {
                "name": QUALIFICATION,
                "labels": {"app.kubernetes.io/name": QUALIFICATION},
            },
            "roleRef": {"apiGroup": rbac, "kind": "ClusterRole", "name": "cluster-admin"},
            # GKE names a service account that IAM authenticated by its email.
            "subjects": [{"apiGroup": rbac, "kind": "User", "name": identity}],
        }

    def _qualification_node_reader(self) -> None:
        """Grant read access to the verified dedicated nodes of the qualification cluster."""
        outputs, cluster = self._cluster()
        expected = f"{NODES}@{self.options.project}.iam.gserviceaccount.com"
        pools = cluster.get("nodePools")
        if (
            outputs.get("cluster_name") != CLUSTER
            or cluster.get("name") != CLUSTER
            or cluster.get("location") != outputs.get("cluster_location")
            or not self._same_cluster(cluster)
            or not isinstance(pools, list)
            or not pools
            or not all(
                isinstance(pool, dict)
                and isinstance(pool.get("config"), dict)
                and pool["config"].get("serviceAccount") == expected
                for pool in pools
            )
        ):
            raise SetupError("Cannot verify the dedicated qualification cluster node identities.")
        member = f"serviceAccount:{expected}"
        resource = [REGISTRY, f"--location={REGION}", f"--project={self.options.project}"]

        def granted() -> bool:
            policy = self.gcloud.json("artifacts", "repositories", "get-iam-policy", *resource)
            if not isinstance(policy, dict) or not isinstance(policy.get("bindings", []), list):
                raise SetupError("Cannot verify the qualification repository policy.")
            for binding in policy.get("bindings", []):
                if (
                    not isinstance(binding, dict)
                    or not isinstance(binding.get("role"), str)
                    or not isinstance(binding.get("members"), list)
                    or not all(isinstance(member, str) for member in binding["members"])
                ):
                    raise SetupError("Cannot verify the qualification repository policy.")
            return any(
                isinstance(binding, dict)
                and binding.get("role") == REGISTRY_READER
                and "condition" not in binding
                and isinstance(binding.get("members"), list)
                and member in binding["members"]
                for binding in policy.get("bindings", [])
            )

        if not granted():
            self.gcloud.output(
                "artifacts",
                "repositories",
                "add-iam-policy-binding",
                *resource,
                f"--member={member}",
                f"--role={REGISTRY_READER}",
                "--condition=None",
            )
            self.gcloud.changed()
            if not granted():
                raise SetupError("The qualification node registry reader grant was not verified.")
        self.out("The dedicated cluster nodes can read the qualification repository.")

    def _qualification(self, context: str, work: Path) -> None:
        """Bind or remove the qualification identity's rights, as the options say."""
        if self.options.qualification:
            self._qualification_node_reader()
        verb = "apply" if self.options.qualification else "delete"
        result = self._apply(context, verb, self.qualification_binding(), work)
        if result.returncode != 0:
            raise SetupError(
                f"kubectl {verb} of the ClusterRoleBinding {QUALIFICATION} failed: "
                f"{result.stderr.strip()}"
            )
        if self.options.qualification:
            self.out(
                f"GKE qualification: {QUALIFICATION}@{self.options.project}"
                ".iam.gserviceaccount.com administers the cluster."
            )
        elif result.stdout.strip():
            self.out(
                f"Removed the ClusterRoleBinding {QUALIFICATION}, because the deployment has "
                "no --qualification."
            )

    def _prepare_cluster(
        self,
        context: str,
        outputs: dict[str, Any],
        work: Path,
        backup: dict[str, Any] | None,
        rendered: str,
        client_secret: str | None,
    ) -> None:
        """Install the prerequisites and check the nodes before the chart is installed.

        A deployment with --restore then restores the backup, and one with a DNS name
        requests the platform's certificate. Last, the Secret with the identity provider's
        client secret is written or checked.
        """
        options = self.options
        self._check_certificate_mode(context)
        if options.dns_name and not options.staging_certificate:
            # A previous Certificate can start issuing as soon as the controller starts.
            self._bootstrap_public_tls(context, work)
        prerequisites = [
            "bash",
            str(CLUSTER_SCRIPTS / "install-prerequisites.sh"),
            context,
            "--load-balancer",
            outputs["gateway_address"],
        ]
        if options.dns_zone:
            prerequisites += [
                "--dns01",
                options.project,
                options.dns_zone,
                outputs["dns01_service_account"],
            ]
        self._streamed(*prerequisites)
        # Where the node proxy answers NotFound for the kubelet configuration, the check
        # takes the limit that the system node pool configures, on whose nodes it runs.
        pool = self.gcloud.json(
            "container",
            "node-pools",
            "describe",
            outputs["system_node_pool"],
            f"--cluster={outputs['cluster_name']}",
            f"--location={outputs['cluster_location']}",
            f"--project={options.project}",
        )
        configured = ((pool.get("config") or {}).get("kubeletConfig") or {}).get("podPidsLimit")
        self._streamed(
            "bash",
            str(CLUSTER_SCRIPTS / "check-node-requirements.sh"),
            context,
            str(outputs["pod_pids_limit"]),
            *([str(configured)] if configured else []),
        )
        if backup:
            self._restore(context, outputs, backup, rendered, work)
        elif options.backup:
            self._refuse_unfinished_restore(context, outputs)
        if options.dns_name:
            manifest = work / "certificate.json"
            manifest.write_text(
                json.dumps(
                    {
                        "apiVersion": "v1",
                        "kind": "List",
                        "items": [
                            {
                                "apiVersion": "v1",
                                "kind": "Namespace",
                                "metadata": {"name": NAMESPACE},
                            },
                            self.certificate(),
                        ],
                    }
                )
            )
            self._streamed(*self._kubectl(context, "apply", f"--filename={manifest}"))
        self._provide_client_secret(context, _client_secret_name(rendered), client_secret, work)

    def _read_client_secret(self, name: str) -> str | None:
        """Return the identity provider's client secret from Secret Manager.

        Without --provider-client-secret, it returns None. One trailing newline, which a
        secret written with echo ends with, is not part of the client secret. `name` is the
        Secret that the chart values name for it, empty without an identity provider.
        """
        secret = self.options.provider_client_secret
        if CERTIFICATE_SECRET in (secret, name):
            raise SetupError("The public TLS Secret is reserved for certificates.")
        if not secret:
            return None
        if not name:
            raise SetupError(
                "--provider-client-secret needs an identity provider in the chart values, "
                "with keycloak.identityProvider.alias and clientSecretName; the values name none."
            )
        value = self.gcloud.output(
            "secrets",
            "versions",
            "access",
            "latest",
            f"--secret={secret}",
            f"--project={self.options.project}",
        ).removesuffix("\n")
        if not value:
            raise SetupError(
                f"The latest version of the secret {secret} in Secret Manager is empty."
            )
        return value

    def _holds_client_secret(self, context: str, name: str) -> bool:
        """Return whether the Secret exists with a client secret, without reading its value."""
        found = self._captured(
            *self._kubectl(
                context,
                f"--namespace={NAMESPACE}",
                "get",
                "secret",
                name,
                "--ignore-not-found",
                f'--output=go-template={{{{with .data}}}}{{{{if index . "{CLIENT_SECRET_KEY}"}}}}'
                "present{{end}}{{end}}",
            )
        )
        return found.strip() == "present"

    def _provide_client_secret(
        self, context: str, name: str, value: str | None, work: Path
    ) -> None:
        """Create or replace the Secret with the identity provider's client secret.

        The manifest with the value goes to kubectl on its standard input. A server-side
        apply leaves an unchanged Secret as it is and records no copy of the value in an
        annotation. Without a value, the Secret must exist already, as the operator or a
        restore created it.
        """
        if not name:
            return
        if value is None:
            if self._holds_client_secret(context, name):
                return
            raise SetupError(
                f"The chart values name the Secret {name} in {NAMESPACE} with the identity "
                f"provider's client secret under the key {CLIENT_SECRET_KEY}, which the "
                "cluster does not hold, and Keycloak does not start without it. Give "
                "--provider-client-secret with the secret in Secret Manager, or create the "
                "Secret as Provider Registration in reference-platform/README.md describes, "
                "and run deploy again."
            )
        namespace = {"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": NAMESPACE}}
        created = self._apply(context, "apply", namespace, work)
        if created.returncode != 0:
            raise SetupError(f"kubectl apply of the namespace failed: {created.stderr.strip()}")
        encoded = base64.b64encode(value.encode()).decode()
        document = {
            "apiVersion": "v1",
            "kind": "Secret",
            "type": "Opaque",
            "metadata": {"name": name, "namespace": NAMESPACE},
            "data": {CLIENT_SECRET_KEY: encoded},
        }
        arguments = self._kubectl(
            context,
            "apply",
            "--server-side",
            "--force-conflicts",
            f"--field-manager={FIELD_MANAGER}",
            "--filename=-",
        )
        result = self.feed(arguments, json.dumps(document))
        if result.returncode != 0:
            # kubectl's error does not quote the manifest; the value and its encoding are
            # removed in case it does.
            detail = result.stderr.replace(encoded, "[hidden]").replace(value, "[hidden]")
            raise SetupError(f"kubectl apply of the Secret {name} failed: {detail.strip()}")
        self.out(
            f"The Secret {name} holds the client secret of {self.options.provider_client_secret} "
            "from Secret Manager."
        )

    def deploy(self) -> int:
        """Show the cost, confirm, and run every step of the deployment."""
        options = self.options
        self.init()
        # A backup that cannot be restored stops the run before anything changes.
        backup = self._restorable() if options.restore else None
        version = ""
        if backup:
            # The version applies only when the cluster is created; a cluster in the state
            # keeps its own, and a rerun reads no offered versions.
            created = "cluster_name" in self.outputs()
            version = _backup_minor(backup) if created else self._cluster_version(backup)
        kept_plan = self._kept_plan() if options.backup else ""
        with TemporaryDirectory(prefix="heartwood-gke-") as directory:
            work = Path(directory)
            plan_file = work / "plan"
            plan = self.stream(
                self._tofu(
                    "plan",
                    "-input=false",
                    "-lock-timeout=120s",
                    "-detailed-exitcode",
                    f"-out={plan_file}",
                    *self._variables(version, kept_plan),
                )
            )
            if plan.returncode not in (0, 2):
                raise SetupError(f"tofu plan failed with status {plan.returncode}")
            infrastructure_changes = plan.returncode == 2
            shown = json.loads(self._captured(*self._tofu("show", "-json", str(plan_file))))
            self._refuse_plan_deletion(shown)

            generated = work / "cluster-values.json"
            images = [options.images] if options.images else []
            files = [CHART / "values-gke.yaml", *options.values, *images]
            # Without infrastructure changes the cluster exists, and its release shows
            # whether the chart or its values changed.
            outputs = self.outputs()
            retained_qualification_cluster = (
                options.qualification and "cluster_name" in outputs and _keeps_cluster(shown)
            )
            if retained_qualification_cluster:
                # Check unrefreshed ownership before getting credentials or changing endpoints.
                _, retained_live = self._cluster()
                if not self._same_cluster(retained_live):
                    raise SetupError(
                        "Cannot verify the retained qualification cluster before apply."
                    )
            release_changes = True
            if not infrastructure_changes:
                context = self.credentials(outputs)
                release_changes = self._release_changes(context, files, outputs, generated)

            # The pod range of a state from an earlier run, or a stand-in before the first.
            rendered = self._preflight(
                files, outputs if "pod_address_range" in outputs else None, work
            )
            client_secret = self._read_client_secret(_client_secret_name(rendered))
            trusted = bool(options.dns_name) and not options.staging_certificate
            # Fixtures can run without --qualification. Check their access even
            # before the qualification identity is granted cluster administration.
            if (
                trusted
                or options.qualification
                or "secretmanager.googleapis.com"
                in self.gcloud.output(
                    "services",
                    "list",
                    "--enabled",
                    f"--project={options.project}",
                    "--format=value(config.name)",
                ).split()
            ):
                assert self.api is not None
                gke_tls_access.check_access(options.project, self.api, trusted=trusted)
            tls_changes = False
            if trusted:
                try:
                    gke_tls_material.check_dependencies()
                    stored = self._tls_store(options.dns_name).load()
                except RuntimeError:
                    raise SetupError(
                        "Check the public TLS secret and its access in Secret Manager."
                    ) from None
                live = None
                if "cluster_name" in outputs and _keeps_cluster(shown):
                    live = self._public_secret(self.credentials(outputs))
                if not stored and live is None and not options.initialize_certificate:
                    raise SetupError(
                        "Empty TLS store. Verify recovery options before --initialize-certificate."
                    )
                tls_changes = (
                    not live
                    or not stored
                    or any(live.get("data", {}).get(key) != value for key, value in stored.items())
                )
                if tls_changes:
                    self.out("Public TLS: reconcile the certificate with Secret Manager.")
            self._show_cost()
            running, scaled = self.planned(shown)
            self.out("")
            self.out(
                "Estimated cost of the deployment once the platform runs, in USD per hour, "
                "without the disks of the platform's volumes:"
            )
            report(running, self.out)
            if scaled:
                self.out("While a pool that scales from zero has a node, each node adds:")
                report(scaled, self.out)
            changes = [
                change
                for change in shown.get("resource_changes", [])
                if change.get("change", {}).get("actions") not in (["no-op"], ["read"])
                or change.get("change", {}).get("importing")
            ]
            self.out("")
            self.out(f"OpenTofu changes: {len(changes)} resource(s).")
            if infrastructure_changes and not changes:
                self.out("  the outputs of the configuration change")
            for change in changes:
                importing = ["import"] if change["change"].get("importing") else []
                actions = "/".join(
                    [*importing, *(a for a in change["change"]["actions"] if a != "no-op")]
                )
                self.out(f"  {actions} {change.get('address', '')}")
            action = "install or upgrade" if release_changes else "unchanged"
            self.out(f"Helm release {RELEASE}: {action}.")
            if client_secret is not None:
                self.out(
                    f"Secret {_client_secret_name(rendered)}: written from the secret "
                    f"{options.provider_client_secret} in Secret Manager."
                )
            if backup:
                self.out(
                    f"Restore: the volume claims, the Secrets and the realm file of the backup "
                    f"{backup['name'].rsplit('/', 1)[-1]}, completed {backup.get('completeTime')}, "
                    "are restored before the chart is installed. Changes after that time and "
                    "turns and tasks that ran then are not restored."
                )
            if options.qualification:
                self.out(f"GKE qualification: grant {NODES} read access to {REGISTRY} if absent.")
                self.out(f"GKE qualification: grant {QUALIFICATION} cluster-admin access.")
            if infrastructure_changes or release_changes or tls_changes or options.qualification:
                stopped = self._confirm("Create or change these resources? [y/N] ")
                if stopped is not None:
                    return stopped
            # A rollout relies on the cluster, the prerequisites, the release and the record
            # of the deployed commit as they are, so the run holds an installed release
            # before it changes any of them, and stops when a rollout or another command
            # holds it. A first installation has no gateway and no rollout, and only checks.
            holder = None
            try:
                if infrastructure_changes:
                    # The state's outputs can name a cluster that is gone, which the plan
                    # creates, or one that the plan replaces; the hold belongs only to a
                    # cluster that the plan keeps.
                    if "cluster_name" in outputs and _keeps_cluster(shown):
                        if retained_qualification_cluster:
                            # Recheck ownership before credentials or the update hold.
                            _, retained_live = self._cluster()
                            if not self._same_cluster(retained_live):
                                raise SetupError(
                                    "Cannot verify the retained qualification cluster before apply."
                                )
                        context = self.credentials(outputs, restore=True)
                        holder = self._hold_release(context, work)
                    self._streamed(
                        *self._tofu("apply", "-input=false", "-lock-timeout=120s", str(plan_file))
                    )
                    outputs = self.outputs()
                    context = self.credentials(outputs, restore=True)
                if holder is None:
                    holder = self._hold_release(context, work)
                else:
                    self._renew_hold(context, holder, work)
                installed = self._release(context)
                marker = self._marker(context)
                if marker and marker.get("rollout"):
                    # Clear prior success before even a failed operator install can
                    # change the release. The hold serializes this with rollout success.
                    self._write_marker(context, {**marker, "rollout": "{}"}, work)
                self._prepare_cluster(context, outputs, work, backup, rendered, client_secret)
                # An upgrade of an installed release restarts the platform's services, so
                # the gateways stop first.
                # Writers that an interrupted backup left stopped run again before the hold
                # ends, so no command starts them while a backup that holds the platform runs.
                # A release that is not installed has no writers to keep, and no hold.
                if holder is not None:
                    self._start_writers(context)
                if holder is not None and self._release_changes(context, files, outputs, generated):
                    self._drain(context, holder, work)
                self._recover(context, installed)
                release_changes = self._release_changes(context, files, outputs, generated)
                fingerprint = self._fingerprint(files, generated)
                if release_changes:
                    arguments = ["upgrade", "--install", RELEASE, str(CHART), "--create-namespace"]
                    for path in files:
                        arguments += ["--values", str(path)]
                    arguments += [
                        "--values",
                        str(generated),
                        "--wait",
                        "--timeout=20m",
                        f"--description={fingerprint}",
                    ]
                    self._streamed(*self._helm(context, *arguments))
                # The recorded commit follows the release before the hold is released, so
                # no rollout is compared with the commit of the release before.
                self._continuous_deployment(context, work)
                if not trusted:
                    if options.qualification:
                        # Recheck after provisioning, immediately before the binding.
                        assert self.api is not None
                        gke_tls_access.check_access(options.project, self.api, trusted=False)
                    self._qualification(context, work)
            finally:
                if holder is not None:
                    self._release_hold(context, holder, work)

            self._check_health(context, outputs["gateway_address"])
            if options.dns_name and not options.staging_certificate:
                self._persist_public_tls(context)
                self._check_tls_writer(context)
            if options.backup:
                self._continue_backups(outputs)
        address = outputs["gateway_address"]
        self.out("")
        self.out(f"The platform is healthy. Kubernetes context: {context}")
        self.out(f"Gateway address: {address}")
        if options.dns_name:
            name = options.dns_name
            self.out(f"Console: https://{name}")
            self.out(f"Sign-in: https://id.{name}")
            self.out(f"Sessions: https://<session>.sessions.{name}")
        else:
            self.out(
                "The console host and the session hosts of the chart values resolve to this "
                "address once DNS records name it."
            )
        if backup:
            self.out(
                "The restore is complete. Sessions read as stopped and are launched again; a "
                "turn or task that ran at the backup reads as interrupted or failed. Repeat "
                "the removals of members, the deletions of users and the rotations of secrets "
                "and keys made after the backup. Later runs of deploy leave --restore out."
            )
            if mounted := _mounted_datasets(rendered):
                versions = ", ".join(f"{project} ({prefix})" for project, prefix in mounted.items())
                self.out(
                    f"WARNING: these projects mount a dataset version: {versions}. Sessions "
                    "mount each version as the restored object store holds it, also those "
                    "launched before it is published again. When the backup may not hold all "
                    "of a version, publish and verify it again with the store's root account "
                    "from the Secret versitygw-root, because the bucket policy denies writes "
                    "below the version to every account without the admin role."
                )
        elif not (
            infrastructure_changes or release_changes or tls_changes or options.qualification
        ):
            self.out(
                "No changes: the infrastructure, the release and the prerequisites are as "
                "configured."
            )
        return 0

    # Backup and restore.

    def _backup_plan(self, cluster: str, found: Inventory) -> dict[str, Any] | None:
        """Return the deployment's backup plan with its backups, from the project's inventory."""
        name = self.backups.plan_name(cluster)
        return next((plan for plan in found.plans if plan.get("name") == name), None)

    def _kept_plan(self) -> str:
        """Return the backup plan that an earlier removal kept, or "" without one.

        The plan is named after the cluster, so the configuration would otherwise try to
        create a plan that exists. The OpenTofu plan imports it, so the state changes only
        with the confirmed apply.
        """
        name = self.backups.plan_name(CLUSTER)
        # Before the first apply there is no state to list, and the command fails.
        listed = self.run(self._tofu("state", "list"))
        if listed.returncode == 0 and PLAN_RESOURCE in listed.stdout.split():
            return ""
        if self.backups.plan(name) is None:
            return ""
        self.out(f"The backup plan {name} exists, and the OpenTofu plan imports it into the state.")
        return name

    def _cluster_version(self, backup: dict[str, Any]) -> str:
        """Return the Kubernetes minor version at which a restore creates the cluster.

        It is the minor version of the backup's cluster when the release channel still
        offers it, or else the lowest offered one that can take the backup. A backup that
        no offered version can take stops the run before anything changes.
        """
        config = self.gcloud.json(
            "container",
            "get-server-config",
            f"--location={REGION}",
            f"--project={self.options.project}",
        )
        channels: list[dict[str, Any]] = config.get("channels") or []
        channel = next((item for item in channels if item.get("channel") == RELEASE_CHANNEL), {})
        offered = [str(version) for version in channel.get("validVersions") or []]
        if minor := cluster_minor(backup, offered):
            return minor
        raise SetupError(
            f"The backup {backup['name']} of a cluster at "
            f"{backup['clusterMetadata']['gkeVersion']} cannot be restored: the release channel "
            f"{RELEASE_CHANNEL} offers no version that can take it, only "
            f"{', '.join(offered) or 'none'}."
        )

    def _refuse_plan_deletion(self, shown: dict[str, Any]) -> None:
        """Stop a run whose OpenTofu plan would delete the backup plan."""
        for change in shown.get("resource_changes", []):
            actions = change.get("change", {}).get("actions") or []
            if change.get("type") == "google_container_cluster" and "delete" in actions:
                raise SetupError(
                    "The plan would replace the cluster. Use remove to preserve "
                    "its public certificate and choose how to retain backups first."
                )
            if change.get("type") == "google_gke_backup_backup_plan" and "delete" in actions:
                raise SetupError(
                    "This run would delete the deployment's backup plan, because --backup is "
                    "not given or a setting of the plan that cannot change differs. Give "
                    "--backup as on the earlier runs. To end the backups, remove the "
                    "deployment with remove --keep-backups or remove --delete-backups."
                )

    def _restorable(self) -> dict[str, Any]:
        """Return the backup of --restore; one that cannot restore the platform fails."""
        plan = self.backups.plan_name(CLUSTER)
        backup = self.backups.backup(plan, self.backups.backup_name(CLUSTER, self.options.restore))
        reasons = unusable(backup)
        if not reasons:
            held = self.backups.volume_claims(backup["name"])
            reasons = [
                f"it holds no volume of {namespace}/{name}"
                for namespace, name in platform_backup.REQUIRED_CLAIMS
                if (namespace, name) not in held
            ]
        if reasons:
            raise SetupError(
                f"The backup {backup['name']} cannot be restored: {'; '.join(reasons)}."
            )
        return backup

    def _claims(self, context: str) -> dict[tuple[str, str], str]:
        """Return the phase of each volume claim of the namespaces of the platform's state."""
        found = {}
        for namespace in platform_backup.STATE_NAMESPACES:
            items = json.loads(
                self._captured(
                    *self._kubectl(
                        context,
                        f"--namespace={namespace}",
                        "get",
                        "persistentvolumeclaims",
                        "--output=json",
                    )
                )
            ).get("items", [])
            for item in items:
                # A claim of a namespace that is being deleted is gone for every purpose.
                if item["metadata"].get("deletionTimestamp"):
                    continue
                phase = str((item.get("status") or {}).get("phase", ""))
                found[(namespace, str(item["metadata"]["name"]))] = phase
        return found

    def _restored_objects(self, context: str) -> tuple[dict[str, Any], dict[str, Any] | None]:
        """Return the Secrets of the platform's namespace by name, and the realm file."""
        listed = json.loads(
            self._captured(
                *self._kubectl(
                    context, f"--namespace={NAMESPACE}", "get", "secrets", "--output=json"
                )
            )
        ).get("items", [])
        realm = self._captured(
            *self._kubectl(
                context,
                f"--namespace={NAMESPACE}",
                "get",
                "configmap",
                platform_backup.REALM,
                "--ignore-not-found",
                "--output=json",
            )
        )
        secrets = {str(item["metadata"]["name"]): item for item in listed}
        return secrets, (json.loads(realm) if realm.strip() else None)

    def _restore(
        self,
        context: str,
        outputs: dict[str, Any],
        backup: dict[str, Any],
        rendered: str,
        work: Path,
    ) -> None:
        """Bring the state of a backup into the new cluster, before the chart is installed.

        A cluster that holds a release or a volume claim of the platform is refused unless
        the restore plan shows that this run continues a restore of the same backup; the
        restore itself would merge into what exists. Once the release is deployed, the
        restore is complete and nothing is restored again, so a session that a researcher
        deleted since does not return.
        """
        cluster = str(outputs["cluster_name"])
        location = str(outputs["cluster_location"])
        name = self.backups.restore_plan_name(cluster)
        plan = self.backups.restore_plan(name)
        restores = (plan or {}).get("restores") or []
        if others := sorted({str(item.get("backup")) for item in restores} - {backup["name"]}):
            raise SetupError(
                f"The restore plan {name} holds a restore of {', '.join(others)}. Remove the "
                "deployment and restore one backup into a new cluster."
            )
        release = self._release(context)
        if not restores and (release is not None or self._claims(context)):
            raise SetupError(
                f"The cluster {cluster} already holds the platform or volume claims of it. A "
                "backup is restored into a new cluster: remove the deployment first, or run "
                "deploy without --restore to keep what the cluster holds."
            )
        if (release or {}).get("status") == "deployed":
            return
        described = self.gcloud.json(
            "container",
            "clusters",
            "describe",
            cluster,
            f"--location={location}",
            f"--project={self.options.project}",
        )
        if refusal := version_refusal(backup, described.get("currentMasterVersion")):
            raise SetupError(f"The backup cannot be restored into this cluster: {refusal}.")
        # Both namespaces exist before the restore, the one of the gateways as the chart
        # takes it into the release.
        namespaces = {
            "apiVersion": "v1",
            "kind": "List",
            "metadata": {"name": "namespaces"},
            "items": platform_backup.state_namespaces(),
        }
        applied = self._apply(context, "apply", namespaces, work)
        if applied.returncode != 0:
            raise SetupError(f"kubectl apply of the namespaces failed: {applied.stderr.strip()}")
        # The plan's schedule waits until the platform runs, so no scheduled backup is
        # taken of a cluster that holds only a part of the state. A plan that a removal
        # kept is paused already, and the OpenTofu configuration leaves the pause alone.
        if kept := self.backups.plan(self.backups.plan_name(cluster)):
            self.backups.set_paused(kept, True)
        if plan is None:
            path = f"projects/{self.options.project}/locations/{location}/clusters/{cluster}"
            self.backups.create_restore_plan(name, self.backups.plan_name(cluster), path)
        expected = self.backups.volume_claims(backup["name"])
        # A restore that an earlier run left in progress counts once it ended; one that
        # failed is followed by the next.
        for item in restores:
            if item.get("state") not in ("SUCCEEDED", "FAILED"):
                ended = self.backups.finished_restore(name, str(item["name"]))
                if ended.get("state") == "FAILED":
                    reason = ended.get("stateReason", "no reason")
                    self.out(f"The restore {item['name']} failed: {reason}")
        restores = (self.backups.restore_plan(name) or {}).get("restores") or []
        # Only a restore that succeeded shows that the cluster holds all of the backup.
        succeeded = any(item.get("state") == "SUCCEEDED" for item in restores)
        missing = self._missing(context, expected) if succeeded else ["the backup's state"]
        attempt = len(restores)
        while missing:
            if attempt >= RESTORE_ATTEMPTS:
                raise SetupError(
                    f"After {attempt} restores of {backup['name']} the cluster lacks: "
                    f"{', '.join(missing)}."
                )
            attempt += 1
            self.out(f"Restoring {backup['name']} into {cluster}, restore {attempt}.")
            # Each restore merges into the namespaces and skips what exists. The plan holds
            # restores of this one backup, and an identifier starts with a letter.
            self.backups.create_restore(name, f"restore-{attempt}", backup["name"])
            # A restored claim can take a moment to be bound to its volume.
            for check in range(RESTORE_CHECKS):
                if check:
                    self.sleep(10)
                missing = self._missing(context, expected)
                if not missing:
                    break
        secrets, realm = self._restored_objects(context)
        chart = _chart_version()
        if reasons := platform_backup.incompatibilities(secrets, realm, chart, _recorded(rendered)):
            raise SetupError(
                "The restored state does not fit this installation: " + "; ".join(reasons) + "."
            )
        # The backup's cluster had this name in this location, so it no longer exists; the
        # gateways record the revocation of the workers that ran in it.
        try:
            completed = datetime.fromisoformat(str(backup["completeTime"]))
            platform_backup.record_restore(
                self._cluster_kubectl(context), str(backup["name"]), completed
            )
        except (KeyError, ValueError, RuntimeError) as error:
            raise SetupError(f"The restore cannot be recorded: {error}") from None

    def _missing(self, context: str, expected: set[tuple[str, str]]) -> list[str]:
        """Name what the cluster lacks of a backup: bound claims, Secrets and the realm file."""
        claims = self._claims(context)
        missing = [
            f"the bound volume claim {namespace}/{name}"
            for namespace, name in sorted(expected)
            if claims.get((namespace, name)) != "Bound"
        ]
        secrets, realm = self._restored_objects(context)
        missing += [
            f"the Secret {name}" for name in platform_backup.REQUIRED_SECRETS if name not in secrets
        ]
        if realm is None:
            missing.append(f"the ConfigMap {platform_backup.REALM}")
        return missing

    def _refuse_unfinished_restore(self, context: str, outputs: dict[str, Any]) -> None:
        """Stop a run without --restore while a restore into the cluster is unfinished.

        Such a run would install the chart over a part of the backup's state, or uninstall
        an unfinished release with the restored state. A restore plan next to a deployed
        release is what a restoring run left before it could delete it.
        """
        name = self.backups.restore_plan_name(str(outputs["cluster_name"]))
        if self.backups.restore_plan(name) is None:
            return
        if (self._release(context) or {}).get("status") == "deployed":
            return
        raise SetupError(
            "A restore into this cluster is unfinished. Run deploy again with --restore and "
            "the backup, which installs the chart over the restored state."
        )

    def _continue_backups(self, outputs: dict[str, Any]) -> None:
        """Once the platform is healthy, delete a restore plan and continue the schedule.

        The restore plan and its restores are records of a restore that is complete now.
        The schedule was paused by a suspension, a restore or a removal that kept the plan.
        """
        cluster = str(outputs["cluster_name"])
        name = self.backups.restore_plan_name(cluster)
        if self.backups.restore_plan(name) is not None:
            self.backups.delete_restore_plan(name)
        if kept := self.backups.plan(self.backups.plan_name(cluster)):
            self.backups.set_paused(kept, False)

    def _stopped_backup(
        self, context: str, plan: dict[str, Any], prefix: str, restart: bool
    ) -> dict[str, Any]:
        """Stop the platform's writers and take a backup that holds every volume.

        The platform starts again afterwards unless a removal follows, and also when the
        backup fails.
        """
        kubectl = self._cluster_kubectl(context)
        if not set(platform_backup.REQUIRED_CLAIMS) <= set(self._claims(context)):
            raise SetupError(
                "The cluster does not hold the platform's volume claims, so there is nothing "
                "to back up."
            )
        name = f"{plan['name']}/backups/{prefix}-{self.now().strftime('%Y%m%d-%H%M%S')}"
        requested = False
        try:
            platform_backup.stop_writers(kubectl, self.sleep)
            # Read once nothing creates a claim any more.
            bound = {claim for claim, phase in self._claims(context).items() if phase == "Bound"}
            requested = True
            backup = self.backups.create_backup(plan["name"], name.rsplit("/", 1)[-1])
            reasons = unusable(backup)
            if lacking := sorted(bound - self.backups.volume_claims(name)):
                names = ", ".join(f"{namespace}/{claim}" for namespace, claim in lacking)
                reasons.append(f"it holds no volume of {names}")
            if reasons:
                raise SetupError(f"The backup {name} is not usable: {'; '.join(reasons)}.")
        except BaseException:
            # Also after an interrupt, so the platform is not left stopped.
            try:
                platform_backup.start_writers(kubectl)
            finally:
                if requested:
                    # The backup may still complete, and the platform writes again meanwhile.
                    self._discard_backup(name)
            raise
        if restart:
            platform_backup.start_writers(kubectl)
        return backup

    def _discard_backup(self, name: str) -> None:
        """Delete a backup that is not exact, or say that it stays."""
        try:
            self.backups.delete_backup(name)
        except SetupError as error:
            self.out(
                f"The backup {name} may exist and is not exact, because the platform was "
                f"started again; do not restore it, and delete it. Its deletion failed: {error}"
            )
        else:
            self.out(f"Deleted the backup {name}, which is not exact.")

    def backup(self) -> int:
        """Stop the platform, take a backup under the deployment's plan and start it again."""
        self.init()
        outputs, cluster = self._cluster()
        plan = self.backups.plan(self.backups.plan_name(str(outputs["cluster_name"])))
        if plan is None or plan.get("deactivated"):
            raise SetupError(
                "The deployment has no active backup plan; deploy it with --backup first."
            )
        if cluster.get("status") not in (None, "RUNNING"):
            raise SetupError(f"The cluster is {cluster.get('status')} and cannot take a backup.")
        context = self.credentials(outputs)
        if not self._has_node(context, 1):
            raise SetupError("The cluster has no ready node; resume it before a backup.")
        # A deployment that holds the platform ends first, so none fails halfway.
        self._expired_hold(context)
        self.out(
            "The backup stops the console, the control service, every session's gateway, the "
            "job and data services, the model proxy, Keycloak, the object store and "
            "PostgreSQL, so every store is backed up at the same state. The platform is "
            "unavailable until the backup completed. Turns in progress end, sessions read as "
            "stopped, and a batch task that writes results meanwhile can fail."
        )
        stopped = self._confirm("Stop the platform and take a backup? [y/N] ")
        if stopped is not None:
            return stopped
        # Under the hold no deployment, rollout or resumption starts the writers again
        # before the backup is complete.
        with TemporaryDirectory(prefix="heartwood-gke-") as directory:
            holder = self._take_hold(context, "backup", Path(directory))
            try:
                taken = self._stopped_backup(context, plan, "manual", restart=True)
            finally:
                self._release_hold(context, holder, Path(directory))
        self._check_health(context, outputs["gateway_address"])
        self.out("")
        self.out(f"Backup: {taken['name']}")
        self.out(
            f"Backup for GKE deletes it after {taken.get('retainExpireTime', 'its retention')}."
        )
        self.out(f"The platform is healthy. Kubernetes context: {context}")
        return 0

    # Rollout.

    def rollout(self) -> int:
        """Upgrade the release in this cluster to the images of a published record."""
        try:
            record = publish_images.parse_record(self.options.record)
        except (publish_images.RecordError, ValueError) as error:
            raise SetupError(
                f"{ROLLOUT_RECORD} holds no record of published images: {error}"
            ) from None
        commit = str(record["commit"])
        if not _COMMIT.fullmatch(self.options.over):
            raise SetupError(f"{ROLLOUT_OVER} holds no commit")
        recorded = self._marker(None) is not None
        with TemporaryDirectory(prefix="heartwood-rollout-") as directory:
            try:
                self._roll_out(record, recorded, Path(directory))
            except BaseException as error:
                # Only a refusal's own text is recorded; any other failure is in the log.
                reason = (
                    str(error)
                    if isinstance(error, RolloutRefusedError)
                    else "The rollout failed; the log of the Job has the detail."
                )
                if recorded:
                    self._record_outcome({"commit": commit, "outcome": "failed", "reason": reason})
                raise
        self.out("")
        self.out(f"The platform runs commit {commit}.")
        return 0

    def _patch_marker(self, data: dict[str, str]) -> Result:
        """Write single keys of the record of the deployed commit and leave the others."""
        return self.run(
            self._kubectl(
                None,
                f"--namespace={DEPLOYMENT_NAMESPACE}",
                "patch",
                "configmap",
                MARKER,
                "--type=merge",
                f"--patch={json.dumps({'data': data})}",
            )
        )

    def _record_commit(self, commit: str) -> None:
        """Record the commit that the release runs; the rollout does so under the hold."""
        result = self._patch_marker({"commit": commit})
        if result.returncode != 0:
            raise SetupError(f"kubectl patch of {MARKER} failed: {result.stderr.strip()}")

    def _record_outcome(self, outcome: dict[str, str]) -> None:
        """Record the outcome of a rollout next to the deployed commit.

        Only the outcome is written, because the commit is written under the update hold
        alone. A failure to record it leaves the Job's own state.
        """
        result = self._patch_marker({"rollout": json.dumps(outcome)})
        if result.returncode != 0:
            if outcome["outcome"] == "succeeded":
                raise SetupError("Cannot record the successful rollout.")
            self.out(f"The outcome of the rollout was not recorded: {result.stderr.strip()}")

    def _roll_out(self, record: dict[str, Any], recorded: bool, work: Path) -> None:
        commit = record["commit"]
        if not recorded or (self._release(None) or {}).get("status", "") in _NOT_INSTALLED:
            raise RolloutRefusedError(
                "The cluster has no installed release with a record of its deployment; "
                "gke_deployment.py deploy --continuous-deployment installs the first one."
            )
        holder = self._take_hold(None, f"rollout of {commit}", work)
        try:
            # Writers that an interrupted backup left stopped run again under the hold, also
            # when the rollout is refused; the control service, which stops the gateways,
            # may be one of them.
            self._start_writers(None)
            # Under the hold no other command changes the release. What runs is the
            # last revision that Helm deployed: a later revision of an interrupted or
            # failed upgrade names a commit that Helm did not deploy.
            current = self._deployed_revision(None)
            if current is None:
                raise RolloutRefusedError(
                    "The release has no deployed revision; gke_deployment.py deploy "
                    "--continuous-deployment installs it again."
                )
            installed = self._release_values(None, int(current["revision"]))
            deployed = str((installed.get("deployment") or {}).get("commit") or "")
            deployed = deployed if _COMMIT.fullmatch(deployed) else ""
            held = self._marker(None) or {}
            if held.get("commit", "") != deployed:
                # A record that names another commit than the release runs, such as one
                # that a deployment wrote without the hold, is corrected here.
                self._record_commit(deployed)
            if deployed != self.options.over:
                raise RolloutRefusedError(
                    f"The deployed commit is {deployed or 'unknown'} and no longer "
                    f"{self.options.over}, with which the deployment function compared "
                    f"{commit}; request the rollout again."
                )
            if held.get("fingerprint") != cluster_fingerprint():
                raise RolloutRefusedError(
                    "The cluster prerequisites, the GKE chart values or the OpenTofu "
                    f"configuration of commit {commit} differ from the ones that "
                    "gke_deployment.py deploy installed; run deploy with this commit."
                )
            registry = self._published_registry(installed)
            foreign = sorted(
                name
                for name, image in record["images"].items()
                if image["repository"] != f"{registry}/heartwood-{name}"
            )
            if foreign:
                raise RolloutRefusedError(
                    f"The record's images {', '.join(foreign)} are not from "
                    f"{registry or 'a registry of published images'}, the registry of the "
                    "installed release."
                )
            self._drain(None, holder, work)
            # A release that a removal or a first installation left unfinished is the
            # operator's to finish; a rollout never uninstalls the release.
            release = self._release(None)
            status = (release or {}).get("status", "")
            if status in _NOT_INSTALLED:
                raise RolloutRefusedError(
                    f"The release is {status or 'no longer installed'}; "
                    "gke_deployment.py deploy --continuous-deployment installs it again."
                )
            self._recover(None, release)
            values = work / "images.yaml"
            values.write_text(publish_images.values(record), encoding="utf-8")
            # The last release's values stay: the operator's, the cluster facts and the
            # GKE values. The chart's lookups keep its credentials and its authority.
            self._streamed(
                *self._helm(
                    None,
                    "upgrade",
                    RELEASE,
                    str(CHART),
                    "--reset-then-reuse-values",
                    "--values",
                    str(values),
                    "--wait",
                    "--timeout=20m",
                    "--rollback-on-failure",
                    f"--description=gke-rollout {commit}",
                )
            )
            # The release runs the commit from here on, whatever the checks below find,
            # so the commit is recorded before the hold is released.
            self._record_commit(commit)
            self._check_workloads(None)
            if (installed.get("deployment") or {}).get("certificateProject"):
                self._check_tls_writer(None)
            self._record_outcome({"commit": commit, "outcome": "succeeded", "reason": ""})
        finally:
            self._release_hold(None, holder, work)

    # Remove.

    def _same_cluster(self, live: dict[str, Any]) -> bool:
        """Compare the cluster CA with the unrefreshed state before a removal.

        The provider's resource ID contains only project, location and name. A
        replacement cluster at that path has its own CA. A rotation also requires
        the operator to reconcile the state before removal.
        """
        state = json.loads(self._captured(*self._tofu("show", "-json")))
        resources = state.get("values", {}).get("root_module", {}).get("resources", [])
        authorities = [
            auth.get("cluster_ca_certificate")
            for item in resources
            if item.get("address") == "google_container_cluster.platform"
            for auth in item.get("values", {}).get("master_auth") or []
        ]
        ca = (live.get("masterAuth") or {}).get("clusterCaCertificate")
        return isinstance(ca, str) and bool(ca) and authorities == [ca]

    def _owned(self, found: Inventory, cluster: str, address: str) -> list[str]:
        """Describe the resources of the inventory that belong to the deployment."""

        def described(item: dict[str, Any]) -> dict[str, Any]:
            try:
                found = json.loads(str(item.get("description") or "{}"))
            except ValueError:
                return {}
            return found if isinstance(found, dict) else {}

        def of_cluster(item: dict[str, Any]) -> bool:
            labels = item.get("labels") or {}
            if "goog-k8s-cluster-name" in labels:
                return bool(labels["goog-k8s-cluster-name"] == cluster)
            return str(item.get("name", "")).startswith(f"gke-{cluster}-")

        left = [
            f"Cluster {item.get('name')}" for item in found.clusters if item.get("name") == cluster
        ]
        left += [
            f"VM {item.get('name')}"
            for item in found.instances
            if (item.get("labels") or {}).get("goog-k8s-cluster-name") == cluster
        ]
        # The boot disks of the nodes, and the disks that the Persistent Disk CSI driver
        # created for the volume claims of the platform's namespaces, which it describes
        # with the claim.
        claim = "kubernetes.io/created-for/pvc/namespace"
        left += [
            f"Disk {item.get('name')}"
            for item in found.disks
            if of_cluster(item)
            or (
                "goog-k8s-cluster-name" not in (item.get("labels") or {})
                and PLATFORM_NAMESPACES.fullmatch(str(described(item).get(claim, "")))
            )
        ]
        left += [
            f"Address {item.get('name')}"
            for item in found.addresses
            if item.get("name") == f"{cluster}-gateway"
        ]

        # The forwarding rule of the data plane's load balancer, which the cloud provider
        # describes with the Service it serves.
        # With the address known, only the rule at that address counts, since another
        # cluster's data plane Service can have the same name.
        def balancer(item: dict[str, Any]) -> bool:
            if address:
                return bool(item.get("IPAddress") == address)
            service = described(item).get("kubernetes.io/service-name")
            return bool(service == f"{DATA_PLANE}/{DATA_PLANE_SERVICE}")

        left += [f"Forwarding rule {item.get('name')}" for item in found.rules if balancer(item)]
        return left

    def _holds_platform(self, context: str) -> bool:
        """Return whether the cluster holds what a backup must hold to restore the platform.

        That is a deployed release with the claims of its stores, the Secrets that a restore
        needs and compares, and the realm file. A removal that was interrupted while it
        uninstalled the release can have deleted the home claims and the chart's Secrets,
        while the claims of the stateful sets and the kept Secrets stay.
        """
        if (self._release(context) or {}).get("status") != "deployed":
            return False
        if not set(platform_backup.REQUIRED_CLAIMS) <= set(self._claims(context)):
            return False
        secrets, realm = self._restored_objects(context)
        recorded = {name for name, _ in platform_backup.RECORDED}
        return realm is not None and {*platform_backup.REQUIRED_SECRETS, *recorded} <= set(secrets)

    def _wait_for_volumes(self, context: str) -> None:
        for attempt in range(90):
            if attempt:
                self.sleep(10)
            volumes = json.loads(
                self._captured(*self._kubectl(context, "get", "persistentvolumes", "--output=json"))
            ).get("items", [])
            if not volumes:
                return
        names = ", ".join(volume["metadata"]["name"] for volume in volumes)
        raise SetupError(
            f"Persistent volumes remain: {names}. A volume with the reclaim policy Retain or "
            "of a claim outside the platform's namespaces stays until it is deleted with "
            "kubectl delete persistentvolume; its disk stays until it is deleted as well."
        )

    def remove(self) -> int:
        """Show the cost, confirm, remove every part of the deployment and take an inventory."""
        options = self.options
        self.init()
        outputs = self.outputs()
        cluster = outputs.get("cluster_name") or CLUSTER
        address = outputs.get("gateway_address") or ""
        before = self._inventory()
        resources = self._captured(*self._tofu("state", "list")).splitlines()
        running = [item for item in before.clusters if item.get("name") == cluster]
        if running and (
            "google_container_cluster.platform" not in resources
            or not outputs.get("cluster_name")
            or not outputs.get("cluster_location")
            or len(running) != 1
            or running[0].get("location") != outputs["cluster_location"]
            or not self._same_cluster(running[0])
        ):
            self.out(
                f"The state in {options.project}-heartwood-state"
                + (f" under {options.state_prefix}" if options.state_prefix else "")
                + f" does not identify a unique cluster {cluster}; check --state-prefix."
            )
            self.out("Stopped; nothing changed.")
            return 1
        plan = self._backup_plan(cluster, before)
        backups = (plan or {}).get("backups") or []
        if backups and not (options.keep_backups or options.delete_backups):
            self.out(
                f"The backup plan {plan['name'] if plan else ''} holds {len(backups)} "
                f"backup{'s' if len(backups) != 1 else ''}. Give --keep-backups to keep the plan "
                "and its backups, which keep costing money until they expire, or "
                "--delete-backups to delete them with the deployment."
            )
            self.out("Stopped; nothing changed.")
            return 1
        if options.keep_backups and plan is None:
            self.out("The deployment has no backup plan, so --keep-backups would keep nothing.")
            self.out("Stopped; nothing changed.")
            return 1
        # The listing fails rather than reporting no cluster when it cannot be read, so a
        # cluster that still holds volumes and the load balancer is never destroyed with them.
        # The API of a cluster that is being created or deleted, or that failed, cannot serve
        # the steps in the cluster; the inventory at the end names what such a cluster leaves.
        status = str(running[0].get("status", "RUNNING")) if running else ""
        if running and status in ("PROVISIONING", "STOPPING", "ERROR"):
            raise SetupError(
                f"The cluster {cluster} is {status}. Cannot verify the TLS Secret "
                "before removal. Recover cluster access first."
            )
        context = ""
        if running:
            location = str(running[0].get("location", ""))
            context = self.credentials({"cluster_name": cluster, "cluster_location": location})
            # A deployment that holds the platform ends first, so none fails halfway.
            self._expired_hold(context)
        # A final backup needs a cluster whose nodes run the agent and that still holds the
        # whole platform.
        final = bool(
            options.keep_backups
            and context
            and self._has_node(context, 1)
            and self._holds_platform(context)
        )
        if options.keep_backups and not final and not backups:
            self.out(
                "The backup plan holds no backup and the cluster cannot take one. Resume the "
                "cluster, or remove with --delete-backups."
            )
            self.out("Stopped; nothing changed.")
            return 1
        self._show_cost(before)
        self.out("")
        self.out(
            f"The removal deletes the cluster {cluster} with every volume of the platform and "
            "its data, the load balancer, the address, the DNS records and the network."
        )
        if plan is not None and options.keep_backups:
            self.out(
                "Before that, the platform is stopped and a final backup is taken."
                if final
                else "The cluster has no ready node or does not hold a deployed release with "
                "the platform's volumes, Secrets and realm file, so no final backup is taken "
                "and changes since the newest backup are lost."
            )
            self.out(
                f"The backup plan {plan['name']} and its backups are kept, with the schedule "
                "paused, and keep costing money until the backups expire or are deleted."
            )
        elif plan is not None:
            self.out(
                f"It also deletes the backup plan {plan['name']} and its {len(backups)} "
                f"backup{'s' if len(backups) != 1 else ''}; the platform's state cannot be "
                "restored afterwards."
            )
        stopped = self._confirm("Delete the deployment? [y/N] ")
        if stopped is not None:
            return stopped
        with TemporaryDirectory(prefix="heartwood-gke-") as directory:
            work = Path(directory)
            # No rollout starts the writers of the final backup again or upgrades the
            # release while it is uninstalled.
            holder = self._hold_release(context, work, "remove") if context else None
            try:
                with self._retain_before_removal(context):
                    self._remove_from_cluster(context, cluster, plan, final)
            finally:
                if holder is not None:
                    self._release_hold(context, holder, work)
        self._streamed(
            *self._tofu(
                "destroy", "-input=false", "-auto-approve", "-lock-timeout=120s", *self._variables()
            )
        )
        return self._removal_inventory(cluster, address)

    def _remove_from_cluster(
        self, context: str, cluster: str, plan: dict[str, Any] | None, final: bool
    ) -> None:
        """Settle the backup plan and remove the platform and the prerequisites."""
        options = self.options
        # The records of an unfinished restore go first; a backup plan may not be deleted
        # while a restore plan names it.
        restore_plan = self.backups.restore_plan_name(cluster)
        if plan is not None and self.backups.restore_plan(restore_plan) is not None:
            self.backups.delete_restore_plan(restore_plan)
        if plan is not None and options.keep_backups:
            if final:
                self._stopped_backup(context, plan, "final", restart=False)
            self.backups.set_paused(plan, True)
            # The plan leaves the state, so the destruction below keeps it.
            if PLAN_RESOURCE in self._captured(*self._tofu("state", "list")).split():
                self._streamed(*self._tofu("state", "rm", "-lock-timeout=120s", PLAN_RESOURCE))
        elif plan is not None:
            self.backups.delete_plan(plan, self.now(), options.delete_backups)
        if context:
            if self.run(self._helm(context, "status", RELEASE)).returncode == 0:
                self._streamed(
                    *self._helm(context, "uninstall", RELEASE, "--wait", "--timeout=15m")
                )
            namespaces = [
                item["metadata"]["name"]
                for item in json.loads(
                    self._captured(*self._kubectl(context, "get", "namespaces", "--output=json"))
                ).get("items", [])
                if PLATFORM_NAMESPACES.fullmatch(item["metadata"]["name"])
            ]
            if namespaces:
                self._streamed(
                    *self._kubectl(
                        context,
                        "delete",
                        "namespace",
                        *namespaces,
                        "--ignore-not-found",
                        # The volume wait below bounds the removal; a namespace that a
                        # stopped controller's finalizer holds goes with the cluster.
                        "--wait=false",
                    )
                )
            # Deleting a volume claim deletes its volume and the disk behind it.
            self._wait_for_volumes(context)
            self._streamed("bash", str(CLUSTER_SCRIPTS / "remove-prerequisites.sh"), context)

    def _removal_inventory(self, cluster: str, address: str) -> int:
        """Report what the removal left, and return 1 when a resource is left."""
        options = self.options
        found = self._inventory()
        self.out("")
        self._show_cost(found)
        left = self._owned(found, cluster, address)
        kept = [item for item in found.plans if item.get("name") == self.backups.plan_name(cluster)]
        if not options.keep_backups:
            for plan in kept:
                left.append(f"Backup plan {plan['name']}")
                left += [f"Backup {backup['name']}" for backup in plan.get("backups") or []]
        if left:
            self.out("These resources of the deployment are left and keep costing money:")
            for item in left:
                self.out(f"  {item}")
            return 1
        if not options.keep_backups:
            self.out("No backup plan or backup of the deployment is left.")
        self.out(
            "No cluster, VM, disk, address or load balancer forwarding rule of the deployment "
            "is left."
        )
        if options.keep_backups:
            self._report_kept(kept)
        return 0

    def _report_kept(self, plans: list[dict[str, Any]]) -> None:
        """Print the plan and backups that a removal kept, their cost and their expiry."""
        for plan in plans:
            backups = plan.get("backups") or []
            self.out(f"Kept: the backup plan {plan['name']} with {len(backups)} backup(s).")
            for backup in backups:
                size = int(backup.get("sizeBytes") or 0) / 2**30
                self.out(
                    f"  {backup['name'].rsplit('/', 1)[-1]}: {backup.get('state', 'unknown')}, "
                    f"{size:.2f} GiB, deleted after {backup.get('retainExpireTime', 'unknown')}"
                )
            self.out("Their estimated cost in USD per hour:")
            report(estimate([], [], [], [], [], [plan]), self.out)
        self.out(
            "The schedule is paused. A deployment with --backup continues the plan, and with "
            "--restore BACKUP it restores one of the backups. To delete the plan and its "
            "backups, run remove --delete-backups."
        )

    # Suspend and resume.

    def _cluster(self) -> tuple[dict[str, Any], dict[str, Any]]:
        """Return the OpenTofu outputs and the cluster as GKE describes it."""
        outputs = self.outputs()
        if "cluster_name" not in outputs:
            prefix = self.options.state_prefix
            raise SetupError(
                f"The state in {self.options.project}-heartwood-state"
                + (f" under {prefix}" if prefix else "")
                + " holds no cluster; check --state-prefix."
            )
        cluster: dict[str, Any] = self.gcloud.json(
            "container",
            "clusters",
            "describe",
            outputs["cluster_name"],
            f"--location={outputs['cluster_location']}",
            f"--project={self.options.project}",
        )
        return outputs, cluster

    def _group(self, zone: str, name: str) -> dict[str, Any]:
        group: dict[str, Any] = self.gcloud.json(
            "compute",
            "instance-groups",
            "managed",
            "describe",
            name,
            f"--zone={zone}",
            f"--project={self.options.project}",
        )
        return group

    def _target_size(self, zone: str, name: str) -> int:
        """Return the target size of an instance group; one without it fails the command."""
        group = self._group(zone, name)
        if "targetSize" not in group:
            raise SetupError(f"The instance group {name} reports no target size")
        return int(group["targetSize"])

    def _resize(self, zone: str, name: str, size: int) -> None:
        self._streamed(
            "gcloud",
            "compute",
            "instance-groups",
            "managed",
            "resize",
            name,
            f"--size={size}",
            f"--zone={zone}",
            f"--project={self.options.project}",
        )

    def _autoscaling(self, cluster: str, location: str, pool: str, *flags: str) -> None:
        self._streamed(
            "gcloud",
            "container",
            "clusters",
            "update",
            cluster,
            f"--location={location}",
            f"--node-pool={pool}",
            *flags,
            f"--project={self.options.project}",
        )

    def _wait_for_removal(self, pools: list[dict[str, Any]]) -> None:
        """Wait until the instance groups of the pools hold no instance.

        A group whose target size is no longer zero fails the wait, because something
        scaled it up again.
        """
        remaining = [group for pool in pools for group in _groups(pool)]
        for attempt in range(60):
            if attempt:
                self.sleep(10)
            for zone, name in list(remaining):
                if self._target_size(zone, name) != 0:
                    raise SetupError(f"The target size of the instance group {name} was raised")
                instances = self.gcloud.json(
                    "compute",
                    "instance-groups",
                    "managed",
                    "list-instances",
                    name,
                    f"--zone={zone}",
                    f"--project={self.options.project}",
                )
                if not instances:
                    remaining.remove((zone, name))
            if not remaining:
                return
        names = ", ".join(name for _, name in remaining)
        raise SetupError(f"These instance groups still hold an instance: {names}")

    def suspend(self) -> int:
        """Show the cost, confirm, scale every node pool to zero and check that no node is left.

        Autoscaling of every pool is disabled first, then the pools' instance groups are
        resized to zero through Compute Engine, as the spend limit function resizes them;
        GKE's own resize of a pool to zero has replaced the pool's node instead of removing it.
        """
        self.init()
        outputs, cluster = self._cluster()
        name, location = outputs["cluster_name"], outputs["cluster_location"]
        # A deployment that holds the platform ends first, so none fails halfway.
        self._expired_hold(self.credentials(outputs))
        pools = cluster.get("nodePools") or []
        running = [
            pool
            for pool in pools
            if (pool.get("autoscaling") or {}).get("enabled")
            or any(self._target_size(*group) for group in _groups(pool))
        ]
        before = self._inventory()
        self._show_cost(before)
        self.out("")
        if running:
            self.out(
                f"The suspension removes every node of the cluster {name}: it disables "
                "autoscaling of these node pools and resizes their instance groups to zero."
            )
            for pool in running:
                self.out(f"  {pool.get('name')}")
            self.out(
                "The cluster, the platform's volumes, the reserved address and the load "
                "balancer stay and keep costing money. Turns in progress and data on the "
                "nodes' own storage are lost."
            )
            stopped = self._confirm("Suspend the cluster's nodes? [y/N] ")
            if stopped is not None:
                return stopped
        else:
            self.out("Every node pool is without autoscaling and its instance groups at zero.")
        # A cluster without nodes takes no backup, and failed backups would count. A
        # suspension that finds no node pauses a schedule that runs as well.
        if (plan := self._backup_plan(name, before)) and self.backups.set_paused(plan, True):
            self.out(
                f"The schedule of the backup plan {plan['name']} is paused; resume continues it."
            )
        # Autoscaling of every pool is off before any group is resized, so the autoscaler
        # cannot add a node to one pool for the pods of another.
        for pool in running:
            if (pool.get("autoscaling") or {}).get("enabled"):
                self._autoscaling(name, location, pool["name"], "--no-enable-autoscaling")
        for pool in running:
            for zone, group in _groups(pool):
                self._resize(zone, group, 0)
        self._wait_for_removal(pools)

        found = self._inventory()
        self.out("")
        self._show_cost(found)
        left = [
            str(item.get("name"))
            for item in found.instances
            if (item.get("labels") or {}).get("goog-k8s-cluster-name") == name
        ]
        if left:
            self.out(f"These nodes of the cluster are left: {', '.join(left)}")
            return 1
        self.out(f"No node of the cluster {name} is left.")
        return 0

    def _bounds(self, state: dict[str, Any]) -> dict[str, tuple[int, int]]:
        """Return the autoscaling bounds of each node pool in an OpenTofu state."""
        resources = (state.get("values") or {}).get("root_module", {}).get("resources", [])
        bounds = {}
        for resource in resources:
            if resource.get("type") != "google_container_node_pool":
                continue
            values = resource.get("values") or {}
            scaling = (values.get("autoscaling") or [{}])[0]
            if "min_node_count" not in scaling or "max_node_count" not in scaling:
                raise SetupError(
                    f"The OpenTofu state holds no autoscaling bounds for the node pool "
                    f"{values.get('name')}; run deploy, which applies the configuration."
                )
            bounds[str(values["name"])] = (
                int(scaling["min_node_count"]),
                int(scaling["max_node_count"]),
            )
        if not bounds:
            raise SetupError("The OpenTofu state holds no node pool")
        return bounds

    def _has_node(self, context: str, attempts: int) -> bool:
        """Wait until the cluster has a ready node; return whether one joined in time."""
        for attempt in range(attempts):
            if attempt:
                self.sleep(10)
            result = self.run(self._kubectl(context, "get", "nodes", "--output=json"))
            if result.returncode != 0:
                continue
            for node in json.loads(result.stdout or "{}").get("items", []):
                conditions = (node.get("status") or {}).get("conditions") or []
                if any(c.get("type") == "Ready" and c.get("status") == "True" for c in conditions):
                    return True
        return False

    def resume(self) -> int:
        """Show the cost, confirm, enable autoscaling again and wait until the platform is healthy.

        Each pool's autoscaling is enabled with the bounds of the OpenTofu state. The
        autoscaler adds nodes for the platform's pending pods; when no node joins within
        NODE_WAIT_ATTEMPTS checks, the instance groups of each pool with a lower bound
        above zero are resized to that bound.
        """
        self.init()
        outputs, cluster = self._cluster()
        name, location = outputs["cluster_name"], outputs["cluster_location"]
        # A resumption starts writers that a backup holding the platform has stopped.
        self._expired_hold(self.credentials(outputs))
        state = json.loads(self._captured(*self._tofu("show", "-json")) or "{}")
        bounds = self._bounds(state)
        pools = {str(pool.get("name")): pool for pool in cluster.get("nodePools") or []}
        if missing := sorted(set(bounds) - set(pools)):
            raise SetupError(f"The cluster has no node pool {', '.join(missing)}; run deploy.")
        changes = []
        for pool, (low, high) in bounds.items():
            scaling = pools[pool].get("autoscaling") or {}
            current = (scaling.get("minNodeCount", 0), scaling.get("maxNodeCount", 0))
            if not scaling.get("enabled") or current != (low, high):
                changes.append(pool)
        before = self._inventory()
        self._show_cost(before)
        if changes:
            running, scaled = self.planned({"planned_values": state.get("values") or {}})
            self.out("")
            self.out(
                "Estimated cost of the deployment once the platform runs, in USD per hour, "
                "without the disks of the platform's volumes:"
            )
            report(running, self.out)
            if scaled:
                self.out("While a pool that scales from zero has a node, each node adds:")
                report(scaled, self.out)
            self.out("")
            self.out(f"The resumption enables autoscaling of the node pools of {name}:")
            for pool in changes:
                self.out(f"  {pool}: from {bounds[pool][0]} to {bounds[pool][1]} nodes")
            stopped = self._confirm("Resume the cluster's nodes? [y/N] ")
            if stopped is not None:
                return stopped
            for pool in changes:
                low, high = bounds[pool]
                self._autoscaling(
                    name,
                    location,
                    pool,
                    "--enable-autoscaling",
                    f"--min-nodes={low}",
                    f"--max-nodes={high}",
                )
        context = self.credentials(outputs)
        if not self._has_node(context, NODE_WAIT_ATTEMPTS):
            for pool, (low, _) in bounds.items():
                for zone, group in _groups(pools[pool]):
                    if low and self._target_size(zone, group) < low:
                        self.out(f"No node joined; the instance group {group} is resized to {low}.")
                        self._resize(zone, group, low)
            if not self._has_node(context, NODE_WAIT_ATTEMPTS):
                raise SetupError(f"No node of the cluster {name} became ready")
        # Writers that an interrupted backup left stopped start under a hold, so none that
        # a backup holding the platform stopped meanwhile starts.
        with TemporaryDirectory(prefix="heartwood-gke-") as directory:
            work = Path(directory)
            holder = self._hold_release(context, work, "resume")
            if holder is not None:
                try:
                    self._start_writers(context)
                finally:
                    self._release_hold(context, holder, work)
        self._check_health(context, outputs["gateway_address"])
        if plan := self._backup_plan(name, before):
            self.backups.set_paused(plan, False)
        self.out("")
        self.out(f"The platform is healthy. Kubernetes context: {context}")
        return 0


def _state_prefix(value: str) -> str:
    # argparse also passes the empty default through this function.
    if value and not _STATE_PREFIX.fullmatch(value):
        raise argparse.ArgumentTypeError(f"{value!r} is not an object prefix")
    return value


def _dns_zone(value: str) -> str:
    # argparse also passes the empty default through this function.
    if value and not _DNS_ZONE.fullmatch(value):
        raise argparse.ArgumentTypeError(f"{value!r} is not a Cloud DNS zone name")
    return value


def _retain_days(value: str) -> int:
    if not value.isdigit() or not 1 <= int(value) <= 365:
        raise argparse.ArgumentTypeError("the retention is a whole number of days from 1 to 365")
    return int(value)


def _secret_id(value: str) -> str:
    if not _SECRET_ID.fullmatch(value):
        raise argparse.ArgumentTypeError(f"{value!r} is not a Secret Manager secret ID")
    return value


def _dns_name(value: str) -> str:
    # argparse also passes the empty default through this function.
    if value and not _DNS_NAME.fullmatch(value):
        raise argparse.ArgumentTypeError(f"{value!r} is not a lowercase DNS name")
    return value


def _cidr(value: str) -> str:
    try:
        network = ipaddress.ip_network(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{value!r} is not an address range") from None
    if network.version != 4 or "/" not in value:
        raise argparse.ArgumentTypeError(f"{value!r} is not an IPv4 range such as 203.0.113.0/24")
    return str(network)


def parse(argv: Iterable[str] | None = None) -> argparse.Namespace:
    """Parse the command line."""
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    deploy = commands.add_parser("deploy", help=Deployment.deploy.__doc__)
    deploy.add_argument("--project", required=True, type=project_id)
    deploy.add_argument(
        "--images",
        required=True,
        type=Path,
        help="chart values that pin the images, as publish_images.py values writes them",
    )
    deploy.add_argument(
        "--values",
        type=Path,
        action="append",
        default=[],
        help="further chart values, such as projects, researchers and models; repeatable",
    )
    deploy.add_argument(
        "--dns-zone", default="", type=_dns_zone, help="Cloud DNS zone for records and certificate"
    )
    deploy.add_argument("--dns-name", default="", type=_dns_name, help="DNS name of the console")
    deploy.add_argument(
        "--initialize-certificate",
        action="store_true",
        help="allow first public issuance after checking an empty Secret Manager secret",
    )
    deploy.add_argument(
        "--staging-certificate",
        action="store_true",
        help="request the certificate from the Let's Encrypt staging environment",
    )
    deploy.add_argument(
        "--backup",
        action="store_true",
        help="keep a backup plan of Backup for GKE; given on every run of such a deployment",
    )
    deploy.add_argument(
        "--backup-schedule", default="", help="cron schedule of the backups in UTC (17 9 * * *)"
    )
    deploy.add_argument(
        "--backup-retain-days",
        default=0,
        type=_retain_days,
        help="days after which a backup is deleted (30)",
    )
    deploy.add_argument(
        "--restore",
        default="",
        metavar="BACKUP",
        help="restore this backup of the deployment's plan into the new cluster",
    )
    deploy.add_argument(
        "--control-plane-allowlist",
        type=_cidr,
        action="append",
        default=[],
        metavar="CIDR",
        help="address range that may connect to the Kubernetes API's address; repeatable",
    )
    deploy.add_argument(
        "--continuous-deployment",
        action="store_true",
        help="install what the project's deployment function needs to start rollouts",
    )
    deploy.add_argument(
        "--qualification",
        action="store_true",
        help="let the project's GKE qualification identity administer the cluster",
    )
    deploy.add_argument(
        "--provider-client-secret",
        type=_secret_id,
        metavar="SECRET",
        help="create the Secret of keycloak.identityProvider.clientSecretName from the latest "
        "version of this secret in the project's Secret Manager",
    )
    deploy.add_argument("--yes", action="store_true", help="do not ask for confirmation")
    commands.add_parser("rollout", help=Deployment.rollout.__doc__)
    others = [
        commands.add_parser(name, help=(getattr(Deployment, name).__doc__ or "").splitlines()[0])
        for name in ("backup", "remove", "suspend", "resume")
    ]
    kept = others[1].add_mutually_exclusive_group()
    kept.add_argument(
        "--keep-backups",
        action="store_true",
        help="take a final backup when the cluster can, and keep the plan and its backups",
    )
    kept.add_argument(
        "--delete-backups", action="store_true", help="delete the backup plan and its backups"
    )
    for command in others:
        command.add_argument("--project", required=True, type=project_id)
        command.add_argument("--yes", action="store_true", help="do not ask for confirmation")
    for command in (deploy, *others):
        command.add_argument(
            "--state-prefix",
            default="",
            type=_state_prefix,
            help="object prefix of the OpenTofu state in the bucket (default: the bucket root)",
        )
    arguments = parser.parse_args(None if argv is None else list(argv))
    if arguments.command == "deploy":
        if bool(arguments.dns_zone) != bool(arguments.dns_name):
            parser.error("--dns-zone and --dns-name go together")
        if arguments.initialize_certificate and (
            arguments.staging_certificate or not arguments.dns_name
        ):
            parser.error("--initialize-certificate needs production DNS")
        if arguments.qualification and arguments.dns_name and not arguments.staging_certificate:
            parser.error("qualification cannot use a trusted public certificate")
        if arguments.staging_certificate and not arguments.dns_zone:
            parser.error("--staging-certificate applies only with --dns-zone")
        if not arguments.backup and (
            arguments.backup_schedule or arguments.backup_retain_days or arguments.restore
        ):
            parser.error("--backup-schedule, --backup-retain-days and --restore need --backup")
        for path in (arguments.images, *arguments.values):
            if not path.is_file():
                parser.error(f"{path} is not a file")
    return arguments


def main(
    argv: Iterable[str] | None = None,
    run: Runner = run_command,
    stream: Runner = stream_command,
    feed: Callable[[list[str], str], Result] = run_command,
    handshake: Callable[[str, str, bool], str] = tls_handshake,
    sleep: Callable[[float], None] = time.sleep,
    api: Api | None = None,
) -> int:
    """Run the command named on the command line."""
    arguments = parse(argv)
    # Progress lines appear at once also when the output is piped.
    if isinstance(sys.stdout, io.TextIOWrapper):
        sys.stdout.reconfigure(line_buffering=True)
    if arguments.command == "deploy":
        options = Options(
            project=arguments.project,
            yes=arguments.yes,
            images=arguments.images.resolve(),
            values=tuple(path.resolve() for path in arguments.values),
            dns_zone=arguments.dns_zone,
            dns_name=arguments.dns_name,
            staging_certificate=arguments.staging_certificate,
            initialize_certificate=arguments.initialize_certificate,
            state_prefix=arguments.state_prefix,
            backup=arguments.backup,
            backup_schedule=arguments.backup_schedule,
            backup_retain_days=arguments.backup_retain_days,
            restore=arguments.restore,
            control_plane_allowlist=tuple(arguments.control_plane_allowlist),
            continuous_deployment=arguments.continuous_deployment,
            qualification=arguments.qualification,
            provider_client_secret=arguments.provider_client_secret or "",
        )
    elif arguments.command == "rollout":
        # The Job that runs the rollout is in one cluster and names no project.
        options = Options(
            project="",
            record=os.environ.get(ROLLOUT_RECORD, ""),
            over=os.environ.get(ROLLOUT_OVER, ""),
        )
    else:
        options = Options(
            project=arguments.project,
            yes=arguments.yes,
            state_prefix=arguments.state_prefix,
            keep_backups=getattr(arguments, "keep_backups", False),
            delete_backups=getattr(arguments, "delete_backups", False),
        )
    deployment = Deployment(
        options, run, stream, feed=feed, handshake=handshake, sleep=sleep, api=api
    )
    # Kubernetes ends the pod of a rollout Job with SIGTERM, for example when its node is
    # drained. The rollout then stops its command and releases the update hold.
    in_job = arguments.command == "rollout"
    previous = signal.signal(signal.SIGTERM, _terminated) if in_job else None
    try:
        command: Callable[[], int] = getattr(deployment, arguments.command)
        return command()
    except (SetupError, OSError, ValueError, RuntimeError) as error:
        print(f"gke_deployment: {error}", file=sys.stderr)
        print(
            "The command can be run again; it continues from the state it finds.", file=sys.stderr
        )
        return 1
    except KeyboardInterrupt:
        print("gke_deployment: interrupted", file=sys.stderr)
        print(
            "The command can be run again; it continues from the state it finds.", file=sys.stderr
        )
        return 130
    finally:
        if in_job:
            signal.signal(signal.SIGTERM, previous)


if __name__ == "__main__":
    sys.exit(main())
