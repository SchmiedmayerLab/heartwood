# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""Deploy the reference platform on GKE with one command and remove it with another.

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
values and the cluster facts from the OpenTofu outputs, waits until the platform is
healthy, completes a TLS handshake with the console host at the reserved address, and
prints its addresses. A run whose plan, chart, prerequisites and values are unchanged
asks nothing and reports no changes.

``remove`` shows the project's resources with their cost and asks before it deletes
anything. It then uninstalls the chart, deletes the platform's namespaces with their
volumes and waits until every persistent volume is gone, removes the prerequisites with
the load balancer, and destroys the OpenTofu resources. An inventory of the project then
shows that no cluster, VM, disk, address or forwarding rule of the deployment is left.

Both commands can be run again after an interruption and continue from the state they
find. They run ``tofu``, ``gcloud``, ``kubectl``, ``helm`` and ``bash`` with the
environment unchanged, so these use the credentials that it selects: a signed-in account,
service account impersonation, or short-lived access tokens in
``CLOUDSDK_AUTH_ACCESS_TOKEN`` and ``GOOGLE_OAUTH_ACCESS_TOKEN``. They use the kubeconfig
that ``KUBECONFIG`` selects.

Usage: gke_deployment.py deploy --project ID --images VALUES [--values FILE]...
           [--dns-zone ZONE --dns-name NAME [--staging-certificate]]
           [--state-prefix PREFIX] [--yes]
       gke_deployment.py remove --project ID [--state-prefix PREFIX] [--yes]
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import socket
import ssl
import subprocess
import sys
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from gke_project import (
    REGION,
    Gcloud,
    Inventory,
    Item,
    Result,
    Runner,
    SetupError,
    estimate,
    inventory,
    project_id,
    report,
    run_command,
)
from gke_project import ask as ask_input
from gke_project import cost as show_cost

ROOT = Path(__file__).resolve().parents[2]
INFRASTRUCTURE = ROOT / "reference-platform/infrastructure/gke"
CLUSTER_SCRIPTS = ROOT / "reference-platform/cluster"
CHART = ROOT / "reference-platform/chart/heartwood-platform"
RELEASE = "heartwood-platform"
NAMESPACE = "heartwood-platform"
GATEWAY = "heartwood-sessions"
DATA_PLANE = "envoy-gateway-system"
DATA_PLANE_SERVICE = "heartwood-sessions-gateway"
CERTIFICATE = "heartwood-public"
CERTIFICATE_SECRET = "heartwood-public-tls"
# The cluster name of the OpenTofu configuration, used when its state has no outputs.
CLUSTER = "heartwood-reference"
# The boot disk that GKE gives a node when the node pool sets none.
BOOT_DISK_GB = 100
BOOT_DISK_TYPE = "pd-balanced"
# Namespaces that hold the platform's objects and volumes: the chart's two and the ones
# that the control service creates for sessions and project jobs.
PLATFORM_NAMESPACES = re.compile(r"heartwood-platform|heartwood-sessions|hw-s-.+|hw-jobs-.+")
_STATE_PREFIX = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,200}")
_DNS_ZONE = re.compile(r"[a-z]([a-z0-9-]{0,61}[a-z0-9])?")
_DNS_NAME = re.compile(r"[a-z0-9]([a-z0-9-]*[a-z0-9])?([.][a-z0-9]([a-z0-9-]*[a-z0-9])?)+")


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
    # The object prefix of the OpenTofu state in the state bucket; empty keeps the state at
    # the bucket's root.
    state_prefix: str = ""


@dataclass
class Deployment:
    """Runs the steps of a deployment or its removal through command runners."""

    options: Options
    run: Runner
    stream: Runner
    ask: Callable[[str], str | None] = ask_input
    out: Callable[[str], None] = print
    sleep: Callable[[float], None] = time.sleep
    handshake: Callable[[str, str, bool], str] = tls_handshake
    gcloud: Gcloud = field(init=False)

    def __post_init__(self) -> None:
        """Use the captured runner for gcloud."""
        self.gcloud = Gcloud(self.run, self.sleep)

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

    def _variables(self) -> list[str]:
        return [
            "-var",
            f"project_id={self.options.project}",
            "-var",
            f"dns_zone={self.options.dns_zone}",
            "-var",
            f"dns_name={self.options.dns_name}",
        ]

    def _kubectl(self, context: str, *arguments: str) -> list[str]:
        return ["kubectl", "--context", context, *arguments]

    def _helm(self, context: str, *arguments: str) -> list[str]:
        return ["helm", "--kube-context", context, *arguments, "--namespace", NAMESPACE]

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
        """Return the outputs of the OpenTofu state, empty when it has none."""
        found = json.loads(self._captured(*self._tofu("output", "-json")) or "{}")
        return {name: entry.get("value") for name, entry in found.items()}

    def credentials(self, outputs: dict[str, Any]) -> str:
        """Fetch the cluster's credentials into the kubeconfig and return its context."""
        name, location = outputs["cluster_name"], outputs["cluster_location"]
        self.gcloud.output(
            "container",
            "clusters",
            "get-credentials",
            name,
            f"--location={location}",
            f"--project={self.options.project}",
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
        values: dict[str, Any] = {"control": {"gateways": gateways}}
        name = self.options.dns_name
        if name:
            gateways["sessionDomain"] = f"sessions.{name}"
            gateways["gateway"]["certificateSecret"] = CERTIFICATE_SECRET
            values["console"] = {"host": name}
            values["keycloak"] = {"url": f"https://id.{name}"}
        return values

    def certificate(self) -> dict[str, Any]:
        """Return the Certificate of the console, sign-in and session hosts."""
        name = self.options.dns_name
        issuer = "letsencrypt-staging" if self.options.staging_certificate else "letsencrypt"
        return {
            "apiVersion": "cert-manager.io/v1",
            "kind": "Certificate",
            "metadata": {"name": CERTIFICATE, "namespace": NAMESPACE},
            "spec": {
                "secretName": CERTIFICATE_SECRET,
                "issuerRef": {"kind": "ClusterIssuer", "name": issuer},
                "dnsNames": [name, f"id.{name}", f"*.sessions.{name}"],
            },
        }

    def planned(self, plan: dict[str, Any]) -> tuple[list[Item], list[Item]]:
        """Estimate the deployment's cost from an OpenTofu plan.

        Returns the resources that run once the platform is installed, with the minimum
        node count of each pool, and the resources of one node of each pool that scales
        from zero, such as a GPU node while a GPU task runs.
        """
        resources = plan.get("planned_values", {}).get("root_module", {}).get("resources", [])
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
            estimate(clusters, instances, disks, addresses, rules),
            estimate([], extra_instances, extra_disks, [], []),
        )

    def _release(self, context: str) -> dict[str, Any] | None:
        result = self.run(self._helm(context, "history", RELEASE, "--max=1", "--output=json"))
        if result.returncode != 0:
            return None
        history = json.loads(result.stdout or "[]")
        return history[-1] if history else None

    def _recover(self, context: str, release: dict[str, Any] | None) -> None:
        """Finish a release operation that an interrupted run left pending."""
        status = (release or {}).get("status", "")
        if status in ("pending-install", "uninstalling"):
            self.out(f"The release is {status}; it is uninstalled before it is installed again.")
            self._streamed(*self._helm(context, "uninstall", RELEASE, "--wait", "--timeout=15m"))
        elif status in ("pending-upgrade", "pending-rollback"):
            self.out(f"The release is {status}; it is rolled back to its last revision.")
            self._streamed(*self._helm(context, "rollback", RELEASE, "--wait", "--timeout=20m"))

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

    def _preflight(self, files: list[Path], outputs: dict[str, Any] | None, work: Path) -> None:
        """Render the chart with the deployment's values before anything is created.

        Before the first apply, a stand-in pod range takes the place of the OpenTofu
        output, and a stand-in API server address the place of the cluster's.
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

    def deploy(self) -> int:
        """Show the cost, confirm, and run every step of the deployment."""
        options = self.options
        self.init()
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
                    *self._variables(),
                )
            )
            if plan.returncode not in (0, 2):
                raise SetupError(f"tofu plan failed with status {plan.returncode}")
            infrastructure_changes = plan.returncode == 2
            shown = json.loads(self._captured(*self._tofu("show", "-json", str(plan_file))))

            generated = work / "cluster-values.json"
            images = [options.images] if options.images else []
            files = [CHART / "values-gke.yaml", *options.values, *images]
            # Without infrastructure changes the cluster exists, and its release shows
            # whether the chart or its values changed.
            outputs = self.outputs()
            release_changes = True
            if not infrastructure_changes:
                context = self.credentials(outputs)
                release_changes = self._release_changes(context, files, outputs, generated)

            # The pod range of a state from an earlier run, or a stand-in before the first.
            self._preflight(files, outputs if "pod_address_range" in outputs else None, work)
            show_cost(options.project, self.gcloud, self.out)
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
            ]
            self.out("")
            self.out(f"OpenTofu changes: {len(changes)} resource(s).")
            if infrastructure_changes and not changes:
                self.out("  the outputs of the configuration change")
            for change in changes:
                actions = "/".join(change["change"]["actions"])
                self.out(f"  {actions} {change.get('address', '')}")
            action = "install or upgrade" if release_changes else "unchanged"
            self.out(f"Helm release {RELEASE}: {action}.")
            if infrastructure_changes or release_changes:
                stopped = self._confirm("Create or change these resources? [y/N] ")
                if stopped is not None:
                    return stopped
                if infrastructure_changes:
                    self._streamed(
                        *self._tofu("apply", "-input=false", "-lock-timeout=120s", str(plan_file))
                    )
                    outputs = self.outputs()
                    context = self.credentials(outputs)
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
            self._streamed(
                "bash",
                str(CLUSTER_SCRIPTS / "check-node-requirements.sh"),
                context,
                str(outputs["pod_pids_limit"]),
            )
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

            self._recover(context, self._release(context))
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

            # Health: the platform's deployments, the certificate that the Gateway's listeners
            # present, and the Gateway with its load balancer at the reserved address.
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
            if options.dns_name:
                self._streamed(
                    *self._kubectl(
                        context,
                        f"--namespace={NAMESPACE}",
                        "wait",
                        "--for=condition=Ready",
                        f"certificate/{CERTIFICATE}",
                        "--timeout=900s",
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
            self._wait_for_address(context, outputs["gateway_address"])
            self._check_tls(context, outputs["gateway_address"])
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
        if not (infrastructure_changes or release_changes):
            self.out(
                "No changes: the infrastructure, the release and the prerequisites are as "
                "configured."
            )
        return 0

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
        before = inventory(options.project, self.gcloud)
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
        show_cost(options.project, self.gcloud, self.out)
        self.out("")
        self.out(
            f"The removal deletes the cluster {cluster} with every volume of the platform and "
            "its data, the load balancer, the address, the DNS records and the network."
        )
        stopped = self._confirm("Delete the deployment? [y/N] ")
        if stopped is not None:
            return stopped

        # The listing fails rather than reporting no cluster when it cannot be read, so a
        # cluster that still holds volumes and the load balancer is never destroyed with them.
        # The API of a cluster that is being created or deleted, or that failed, cannot serve
        # the steps in the cluster; the inventory at the end names what such a cluster leaves.
        status = str(running[0].get("status", "RUNNING")) if running else ""
        if running and status in ("PROVISIONING", "STOPPING", "ERROR"):
            self.out(f"The cluster {cluster} is {status}; the steps in the cluster are skipped.")
            running = []
        if running:
            location = str(running[0].get("location", ""))
            context = self.credentials({"cluster_name": cluster, "cluster_location": location})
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
        self._streamed(
            *self._tofu(
                "destroy", "-input=false", "-auto-approve", "-lock-timeout=120s", *self._variables()
            )
        )

        found = inventory(options.project, self.gcloud)
        self.out("")
        show_cost(options.project, self.gcloud, self.out, found)
        left = self._owned(found, cluster, address)
        if left:
            self.out("These resources of the deployment are left and keep costing money:")
            for item in left:
                self.out(f"  {item}")
            return 1
        self.out(
            "No cluster, VM, disk, address or load balancer forwarding rule of the deployment "
            "is left."
        )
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


def _dns_name(value: str) -> str:
    # argparse also passes the empty default through this function.
    if value and not _DNS_NAME.fullmatch(value):
        raise argparse.ArgumentTypeError(f"{value!r} is not a lowercase DNS name")
    return value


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
        "--staging-certificate",
        action="store_true",
        help="request the certificate from the Let's Encrypt staging environment",
    )
    deploy.add_argument("--yes", action="store_true", help="do not ask for confirmation")
    remove = commands.add_parser("remove", help=Deployment.remove.__doc__)
    remove.add_argument("--project", required=True, type=project_id)
    remove.add_argument("--yes", action="store_true", help="do not ask for confirmation")
    for command in (deploy, remove):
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
        if arguments.staging_certificate and not arguments.dns_zone:
            parser.error("--staging-certificate applies only with --dns-zone")
        for path in (arguments.images, *arguments.values):
            if not path.is_file():
                parser.error(f"{path} is not a file")
    return arguments


def main(
    argv: Iterable[str] | None = None,
    run: Runner = run_command,
    stream: Runner = stream_command,
    handshake: Callable[[str, str, bool], str] = tls_handshake,
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    """Run the command named on the command line."""
    arguments = parse(argv)
    if arguments.command == "deploy":
        options = Options(
            project=arguments.project,
            yes=arguments.yes,
            images=arguments.images.resolve(),
            values=tuple(path.resolve() for path in arguments.values),
            dns_zone=arguments.dns_zone,
            dns_name=arguments.dns_name,
            staging_certificate=arguments.staging_certificate,
            state_prefix=arguments.state_prefix,
        )
    else:
        options = Options(
            project=arguments.project, yes=arguments.yes, state_prefix=arguments.state_prefix
        )
    deployment = Deployment(options, run, stream, handshake=handshake, sleep=sleep)
    try:
        return deployment.deploy() if arguments.command == "deploy" else deployment.remove()
    except (SetupError, OSError, ValueError) as error:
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


if __name__ == "__main__":
    sys.exit(main())
