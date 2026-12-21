# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""Prepare a Google Cloud project for the GKE reference platform and report its cost.

``setup`` prepares an existing project that is linked to a billing account. It enables the
required APIs, creates the operator service account ``heartwood-operator`` with roles on
that project, and creates the OpenTofu state bucket ``gs://PROJECT-heartwood-state``.
By default the signed-in account may act as the service account through impersonation and
no key is created; ``--encrypt-to`` instead writes one key, encrypted to the certificate of
the machine that will use it. Unless ``--no-budget`` is given, it also sets up a spend
limit: a monthly budget with alert emails, whose notifications reach a function in the
project that scales every GKE node pool to zero and stops every other VM once the cost
reaches the budget. It shows the signed-in account, the project and every change it will
make, and asks before it changes anything. A repeated run changes only what is missing or
differs. The last line states whether the spend limit is active. With ``--dns-zone``,
the operator receives ``roles/dns.admin`` on that one Cloud DNS managed zone, and a
binding of that role for the operator on the project is removed. The operator always
receives ``roles/gkebackup.viewer``, with which the cost check and the removal list the
backup plans and backups of Backup for GKE. With ``--backup``, the setup enables the
Backup for GKE API and grants the operator ``roles/gkebackup.admin``, which a deployment
with backups needs. Use ``--no-backup`` to remove that role of the operator.

With ``--dns-zone-domain DOMAIN``, setup creates or verifies a public managed zone
and prints its authoritative name servers. With ``--public-tls``, it prepares empty
persistent certificate storage and scoped operator roles. A named
``--provider-client-secret`` prepares a secret container and scoped accessor for the
institutional credential. Neither setup option reads or writes a secret value.

With ``--deployment ENVIRONMENT``, ``setup`` also prepares deployments of the platform
from the GitHub environment of that name: a workload identity pool and provider that
accept only tokens of that environment's deployment workflow of the repository, the
deployment identity ``heartwood-deployment``, which those tokens may act as and whose
only role is the invoker role on the deployment function, and the function
``heartwood-deployment`` with its own service account, which may connect to the
project's clusters and holds no other role. It prints the values for the variables of
the GitHub environment. No key is created.

With ``--qualification``, ``setup`` prepares the GKE qualification from the GitHub
environment ``gke-qualification``: a provider of the same workload identity pool that
accepts only tokens of that environment's qualification workflow on main, the identity
``heartwood-qualification``, which those tokens may act as and which may only connect to
the project's clusters and write to the Artifact Registry repository
``heartwood-qualification``, and that repository for the qualification's own test images,
whose images are deleted 14 days after they were pushed and which the service account of
the cluster's nodes may read once the cluster is deployed. The operator receives a
custom policy-management role on that qualification repository only, so an approved
qualification deployment grants the dedicated node account reader access after creation.
Setup prints the values for the GitHub environment. No key is created.

``cost`` lists the clusters, VMs, disks, addresses, forwarding rules, backup plans and
backups of a project with an estimated cost per hour from list prices, the state of each
backup plan, and the latest cost that the spend limit function received. It changes
nothing.

Both commands call ``gcloud`` as the signed-in person; ``setup`` refuses to run while
gcloud impersonates a service account. The budget and the alert email channel use their
REST APIs directly, because gcloud does not offer the project-scoped budget requests that
work without a role on the billing account. The access token for those requests goes only
into the request header.

Usage: gke_project.py setup --project ID [--budget USD | --no-budget] [--alert-email ADDRESS]
           [--encrypt-to CERTIFICATE [--output FILE] [--new-key]] [--dns-zone ZONE]
           [--dns-zone-domain DOMAIN] [--dns-name HOST] [--public-tls]
           [--provider-client-secret SECRET] [--backup | --no-backup]
           [--deployment ENVIRONMENT] [--qualification] [--github-variable-dir DIRECTORY] [--yes]
       gke_project.py cost --project ID
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
_GKE = ROOT / "reference-platform/infrastructure/gke"
# The files of each function's source directory, by the name under which they are deployed.
LIMIT_FILES = {
    "main.py": _GKE / "spend-limit/main.py",
    "requirements.txt": _GKE / "spend-limit/requirements.txt",
}
DEPLOYMENT_FILES = {
    "main.py": _GKE / "deployment/function.py",
    "requirements.txt": _GKE / "deployment/requirements.txt",
    "publish_images.py": ROOT / "reference-platform/tools/publish_images.py",
}
REGION = "us-central1"
OPERATOR = "heartwood-operator"
LIMIT = "heartwood-spend-limit"
LIMIT_BUILD = f"{LIMIT}-build"
# The deployment identity, which a GitHub environment's workflow acts as and which may
# only invoke the deployment function of the same name; the function's own service
# account, which starts rollouts in the cluster; and the account that builds the function.
DEPLOYMENT = "heartwood-deployment"
DEPLOYMENT_FUNCTION = f"{DEPLOYMENT}-function"
DEPLOYMENT_BUILD = f"{DEPLOYMENT}-build"
# The identity that the GKE qualification workflow acts as.
QUALIFICATION = "heartwood-qualification"
ACCOUNT_NAMES = {
    OPERATOR: "Heartwood GKE test operator",
    LIMIT: "Heartwood spend limit",
    LIMIT_BUILD: "Heartwood spend limit build",
    DEPLOYMENT: "Heartwood deployment from GitHub",
    DEPLOYMENT_FUNCTION: "Heartwood deployment function",
    DEPLOYMENT_BUILD: "Heartwood deployment function build",
    QUALIFICATION: "Heartwood GKE qualification from GitHub",
}
SOURCE_LABEL = "heartwood-source"
# The repository whose deployment workflow may deploy, by name and by the numeric
# identifiers of the repository and its owner, which GitHub never assigns again and which
# stay the same when either is renamed.
REPOSITORY = "SchmiedmayerLab/heartwood"
REPOSITORY_ID = "1292868982"
REPOSITORY_OWNER_ID = "286150337"
DEPLOYMENT_WORKFLOW = ".github/workflows/platform-deployment.yml"
# The ref from which images are published, and each environment that is deployed from
# GitHub with the ref of the workflow runs that may deploy it and the workflow that calls
# the deployment workflow for it.
PUBLISHED_REF = "refs/heads/main"
DEPLOYMENT_ENVIRONMENTS = {
    "dev": ("refs/heads/main", ".github/workflows/continuous-deployment.yml"),
}
GITHUB_ISSUER = "https://token.actions.githubusercontent.com"
DEPLOYMENT_POOL = "github"
DEPLOYMENT_PROVIDER = "heartwood"
PROVIDER_MAPPING = {
    "google.subject": "assertion.sub",
    "attribute.environment": "assertion.environment",
}
# The function's service account reads the cluster's endpoint and connects to it; what
# it may do in the cluster follows from Kubernetes RBAC alone.
DEPLOYMENT_ROLE = "heartwoodDeploymentFunction"
CONNECT_PERMISSIONS = ("container.clusters.connect", "container.clusters.get")
# The GKE qualification: the GitHub environment and workflow whose tokens may act as the
# qualification identity, the provider that accepts them, and the identity's role, with
# which it reads the cluster's endpoint and connects to it; what it may do in the cluster
# follows from Kubernetes RBAC alone.
QUALIFICATION_ENVIRONMENT = "gke-qualification"
QUALIFICATION_WORKFLOW = ".github/workflows/gke-qualification.yml"
QUALIFICATION_PROVIDER = "heartwood-qualification"
QUALIFICATION_ROLE = "heartwoodQualification"
# The Docker repository in REGION that holds the qualification's own test images, which
# the identity may write and the nodes read, and its cleanup policy.
REGISTRY = "heartwood-qualification"
REGISTRY_WRITER = "roles/artifactregistry.writer"
REGISTRY_READER = "roles/artifactregistry.reader"
REGISTRY_POLICY_ROLE = "heartwoodQualificationRegistryPolicyManager"
REGISTRY_POLICY_PERMISSIONS = (
    "artifactregistry.repositories.getIamPolicy",
    "artifactregistry.repositories.setIamPolicy",
)
REGISTRY_CLEANUP = "delete-after-14-days"
REGISTRY_POLICIES = [
    {
        "name": REGISTRY_CLEANUP,
        "action": {"type": "Delete"},
        "condition": {"tagState": "any", "olderThan": "14d"},
    }
]
# The custom role of each identity of the pool, with its title.
ROLE_TITLES = {
    DEPLOYMENT_ROLE: "Heartwood deployment function",
    QUALIFICATION_ROLE: "Heartwood GKE qualification",
    REGISTRY_POLICY_ROLE: "Heartwood qualification registry policy manager",
}
WORKLOAD_IDENTITY_USER = "roles/iam.workloadIdentityUser"
INVOKER = "roles/run.invoker"
# The cluster of the OpenTofu configuration by its default name, which the function rolls
# out to and which the deployment tool assumes when the state has no outputs, and the
# service account of its nodes, which OpenTofu creates.
CLUSTER = "heartwood-reference"
CLUSTER_LOCATION = "us-central1-a"
NODES = f"{CLUSTER}-nodes"
OUTPUT = Path("heartwood-gke-credentials.pem")
TOKEN_CREATOR = "roles/iam.serviceAccountTokenCreator"
OPERATOR_ROLES = (
    "roles/container.admin",
    "roles/compute.admin",
    "roles/iam.serviceAccountAdmin",
    "roles/iam.serviceAccountUser",
    "roles/serviceusage.serviceUsageAdmin",
    "roles/logging.viewer",
)
STATE_ROLE = "roles/storage.objectAdmin"
# OpenTofu grants the node service account its role. The operator's IAM administration is
# limited to granting and revoking that one role.
IAM_ADMIN = "roles/resourcemanager.projectIamAdmin"
NODE_ROLE = "roles/container.defaultNodeServiceAccount"
IAM_ADMIN_CONDITION = (
    f"api.getAttribute('iam.googleapis.com/modifiedGrantsByRole', []).hasOnly(['{NODE_ROLE}'])"
)
IAM_ADMIN_TITLE = "Grant only the GKE node role"
# Lets the operator publish a test notification to rehearse the limit.
OPERATOR_LIMIT_ROLE = "roles/pubsub.publisher"
LIMIT_ROLES = (
    (LIMIT, "roles/container.clusterAdmin"),
    (LIMIT, "roles/compute.instanceAdmin.v1"),
    (LIMIT, "roles/run.invoker"),
    (LIMIT_BUILD, "roles/cloudbuild.builds.builder"),
)
BASE_APIS = (
    "serviceusage.googleapis.com",
    "cloudresourcemanager.googleapis.com",
    "iam.googleapis.com",
    "iamcredentials.googleapis.com",
    "compute.googleapis.com",
    "container.googleapis.com",
    "billingbudgets.googleapis.com",
    "storage.googleapis.com",
)
LIMIT_APIS = (
    "pubsub.googleapis.com",
    "cloudfunctions.googleapis.com",
    "cloudbuild.googleapis.com",
    "run.googleapis.com",
    "eventarc.googleapis.com",
    "artifactregistry.googleapis.com",
    "logging.googleapis.com",
    "monitoring.googleapis.com",
)
DEPLOYMENT_APIS = (
    "sts.googleapis.com",
    "cloudfunctions.googleapis.com",
    "cloudbuild.googleapis.com",
    "run.googleapis.com",
    "artifactregistry.googleapis.com",
    "logging.googleapis.com",
)
QUALIFICATION_APIS = ("sts.googleapis.com", "artifactregistry.googleapis.com")
# Connecting the budget to the topic and deploying the function's service set access
# policies, which Owner may do and Editor may not.
CALLER_LIMIT_ROLES = ("roles/pubsub.admin", "roles/run.admin")
# The pool and its provider, the custom role, and the function's access policy.
CALLER_DEPLOYMENT_ROLES = (
    "roles/iam.workloadIdentityPoolAdmin",
    "roles/iam.roleAdmin",
    "roles/run.admin",
)
# The pool and its provider, the custom role, and the repository with its access policy.
CALLER_QUALIFICATION_ROLES = (
    "roles/iam.workloadIdentityPoolAdmin",
    "roles/iam.roleAdmin",
    "roles/artifactregistry.admin",
)
# Bindings on a service account need iam.serviceAccounts.setIamPolicy.
CALLER_ACCOUNT_ROLES = ("roles/iam.serviceAccountAdmin", "roles/iam.securityAdmin")
# The operator creates the platform's records in one managed zone and lets the DNS-01
# service account of the OpenTofu configuration administer that zone. Cloud DNS accepts
# this role on a managed zone, and it holds the zone's change, record set and IAM policy
# permissions.
DNS_ROLE = "roles/dns.admin"
# Backup for GKE: the operator always lists backup plans and backups, so that the cost
# check and a removal can show that none is left, and manages them only for a deployment
# with backups.
SECRET_SERVICE = "secretmanager.googleapis.com"
TLS_SECRET = "heartwood-public-tls"
TLS_ROLE = "heartwoodCertificate"
TLS_POLICY_ROLE = "heartwoodCertificatePolicyManager"
TLS_ROLES = {
    TLS_ROLE: (
        "Heartwood certificate persistence",
        (
            "secretmanager.secrets.get",
            "secretmanager.secrets.update",
            "secretmanager.versions.list",
            "secretmanager.versions.access",
            "secretmanager.versions.add",
        ),
    ),
    TLS_POLICY_ROLE: (
        "Heartwood certificate policy manager",
        ("secretmanager.secrets.getIamPolicy", "secretmanager.secrets.setIamPolicy"),
    ),
}
DNS_SERVICE = "dns.googleapis.com"
BACKUP_SERVICE = "gkebackup.googleapis.com"
BACKUP_API = f"https://{BACKUP_SERVICE}/v1"
BACKUP_VIEWER = "roles/gkebackup.viewer"
BACKUP_ADMIN = "roles/gkebackup.admin"
# Setting a managed zone's IAM policy needs dns.managedZones.setIamPolicy.
CALLER_ZONE_ROLES = (DNS_ROLE, "roles/iam.securityAdmin")
THRESHOLDS = (0.25, 0.5, 0.8, 1.0)
_ZONE = re.compile(r"[a-z]([a-z0-9-]{0,61}[a-z0-9])?")
_PROJECT = re.compile(r"[a-z][a-z0-9-]{4,28}[a-z0-9]")
_COST_LINE = re.compile(r"Cost [0-9.eE+-]+, budget [0-9.eE+-]+\.")

# List prices in USD for us-central1, read from the Google Cloud pricing pages in December
# 2026. Spot prices change up to once a day. Resources that are not in this table are
# reported as not estimated.
MACHINE_PRICES = {
    ("e2-standard-4", False): 0.134012,
    ("t2d-standard-8", False): 0.337968,
    ("g2-standard-8", False): 0.853624312,
    ("g2-standard-8", True): 0.510832,
}
CLUSTER_FEE = 0.10
DISK_PRICES_PER_GB_MONTH = {"pd-balanced": 0.10, "pd-standard": 0.04}
HOURS_PER_MONTH = 730
ADDRESS_RESERVED = 0.01
ADDRESS_IN_USE = 0.005
FORWARDING_RULE_FIRST_FIVE = 0.025
FORWARDING_RULE_ADDITIONAL = 0.01
# Backup for GKE, read on December 17, 2026 from
# https://cloud.google.com/kubernetes-engine/pricing#backup-for-gke: each namespace of a
# plan's latest backup per month, and each GiB of stored backups per month.
BACKUP_NAMESPACE_PER_MONTH = 9.00
BACKUP_STORAGE_PER_GB_MONTH = 0.045


class SetupError(Exception):
    """A command or request failed, or the project is not ready for the setup."""


class ApiError(SetupError):
    """A REST request was answered with an HTTP error status."""

    def __init__(self, message: str, status: int) -> None:
        """Keep the message and the answer's status."""
        super().__init__(message)
        self.status = status


class BudgetError(SetupError):
    """The budget cannot be set up safely by retrying."""


@dataclass(frozen=True)
class Result:
    """Outcome of one command."""

    returncode: int
    stdout: str
    stderr: str


Runner = Callable[[list[str]], Result]
# Calls a Google REST API: method, URL and JSON body; returns the parsed JSON answer.
Api = Callable[[str, str, dict[str, Any] | None], Any]


# The longest a single command may run, such as deploying a function, before it fails.
COMMAND_TIMEOUT = 30 * 60


def run_command(arguments: list[str], text_input: str | None = None) -> Result:
    """Run a command and capture its output; a command that would ask a question fails.

    `text_input` is the command's standard input, which is otherwise empty.
    """
    try:
        completed = subprocess.run(
            arguments,
            stdin=subprocess.DEVNULL if text_input is None else None,
            input=text_input,
            capture_output=True,
            text=True,
            check=False,
            timeout=COMMAND_TIMEOUT,
        )
    except FileNotFoundError:
        return Result(127, "", f"{arguments[0]} is not installed or not on PATH")
    except subprocess.TimeoutExpired:
        return Result(124, "", f"{arguments[0]} did not finish within {COMMAND_TIMEOUT} seconds")
    return Result(completed.returncode, completed.stdout, completed.stderr)


def _parse(text: str, source: str) -> Any:  # noqa: ANN401
    try:
        return json.loads(text or "null")
    except ValueError:
        raise SetupError(f"{source} answered with malformed JSON") from None


# Google applies a change to access, such as a new role or a new service account, usually
# within two minutes and at most within seven; a newly enabled API also refuses calls for
# a while. Until then, calls that depend on the change are refused or do not find the
# account.
SETTLE_SECONDS = 7 * 60
SETTLE_PAUSE = 20
# The Pub/Sub service agent exists only in older projects, so its binding waits this long.
AGENT_LIMIT = 60
UNSETTLED = ("PERMISSION_DENIED", "does not have permission", "does not exist", "NOT_FOUND")


class Gcloud:
    """Runs gcloud and other commands through a runner."""

    def __init__(
        self,
        run: Runner,
        sleep: Callable[[float], None] = time.sleep,
        report: Callable[[str], None] = print,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """Use a runner for every command, a sleep function, a progress report and a clock."""
        self.run = run
        self.sleep = sleep
        self.report = report
        self.clock = clock
        self.settling = False
        # The clock's time at the last change.
        self.since = 0.0

    def changed(self) -> None:
        """Note a change; later refusals are retried until Google applies it."""
        self.settling = True
        self.since = self.clock()

    @property
    def waited(self) -> int:
        """Return the whole seconds since the last change, the time of its commands included."""
        return int(self.clock() - self.since) if self.settling else 0

    def wait(
        self,
        what: str,
        error: str | None,
        limit: int = SETTLE_SECONDS,
        pause: int = SETTLE_PAUSE,
        started: int | None = None,
    ) -> bool:
        """Pause with a progress line when a change of the run may cause the error.

        An error of None counts as one that the change may cause. Return whether the
        call should be tried again: only after a change, and while less than `limit`
        seconds have been waited since the last change, or, given `started`, the
        seconds since the change when the failed call started.
        """
        unsettled = error is None or any(text in error for text in UNSETTLED)
        elapsed = self.waited if started is None else started
        if not (self.settling and unsettled and elapsed < limit):
            return False
        self.report(
            f"Waiting for Google Cloud to apply the changes before {what} "
            f"({self.waited} of at most {limit} seconds)."
        )
        self.sleep(pause)
        return True

    def call(self, *arguments: str) -> Result:
        """Run gcloud and return the result, whether it succeeded or not."""
        return self.run(["gcloud", *arguments])

    def output(self, *arguments: str, limit: int | None = None) -> str:
        """Run gcloud and return its standard output; fail with its error output.

        After a change, a refusal that the change may cause is retried until
        SETTLE_SECONDS have passed since the change, or `limit` seconds in this call.
        """
        what = f"gcloud {' '.join(arguments[:3])}"
        bound = SETTLE_SECONDS if limit is None else min(SETTLE_SECONDS, self.waited + limit)
        while True:
            result = self.call(*arguments)
            if result.returncode == 0:
                return result.stdout
            if not self.wait(what, result.stderr, bound):
                raise SetupError(f"{what} failed: {result.stderr.strip()}")

    def json(self, *arguments: str) -> Any:  # noqa: ANN401
        """Run gcloud with JSON output and return the parsed answer."""
        output = self.output(*arguments, "--format=json")
        return _parse(output, f"gcloud {' '.join(arguments[:3])}")

    def optional_json(self, *arguments: str) -> Any:  # noqa: ANN401
        """Return the parsed JSON answer, or None when the command fails."""
        result = self.call(*arguments, "--format=json")
        if result.returncode != 0:
            return None
        return _parse(result.stdout, f"gcloud {' '.join(arguments[:3])}")

    def succeeds(self, *arguments: str) -> bool:
        """Return whether a gcloud command succeeds."""
        return self.call(*arguments).returncode == 0


def google_api(
    project: str,
    gcloud: Gcloud,
    opener: Callable[..., Any] = urllib.request.urlopen,
) -> Api:
    """Return a REST caller that sends the signed-in account's token in the header only."""
    tokens: list[str] = []

    def call(method: str, url: str, body: dict[str, Any] | None = None) -> Any:  # noqa: ANN401
        # One token serves the calls of a run until it expires. A run that creates a
        # cluster or waits for a removal outlives it, so a refused token is read again once.
        for attempt in range(2):
            if not tokens:
                tokens.append(gcloud.output("auth", "print-access-token").strip())
            headers = {"Authorization": f"Bearer {tokens[0]}", "x-goog-user-project": project}
            data = None
            if body is not None:
                headers["Content-Type"] = "application/json"
                data = json.dumps(body).encode()
            request = urllib.request.Request(url, data=data, headers=headers, method=method)
            try:
                with opener(request, timeout=60) as response:
                    return _parse(response.read().decode(), f"{method} {url}")
            except urllib.error.HTTPError as error:
                if error.code == 401 and attempt == 0:
                    tokens.clear()
                    continue
                answer = error.read().decode(errors="replace")[:2000]
                message = f"{method} {url} answered {error.code}: {answer}"
                raise ApiError(message, error.code) from None
            except urllib.error.URLError as error:
                raise SetupError(f"{method} {url} failed: {error.reason}") from None
        raise AssertionError("unreachable")

    return call


def _list_all(api: Api, url: str, key: str) -> list[dict[str, Any]]:
    """Return every item of a paged list answer."""
    items: list[dict[str, Any]] = []
    token = ""
    while True:
        separator = "&" if "?" in url else "?"
        page = api("GET", f"{url}{separator}pageToken={token}" if token else url, None) or {}
        if page.get("unreachable"):
            # A listing across locations names those it could not read.
            raise SetupError(f"GET {url} could not read {', '.join(page['unreachable'])}")
        items.extend(page.get(key, []))
        token = page.get("nextPageToken", "")
        if not token:
            return items


def _basename(url: str) -> str:
    return url.rsplit("/", 1)[-1]


def _key_id(path: Path) -> str | None:
    """Return the ID of a service account key file, reading no other field."""
    try:
        key_id = json.loads(path.read_text(encoding="utf-8")).get("private_key_id")
    except (OSError, ValueError, AttributeError):
        return None
    return key_id if isinstance(key_id, str) and re.fullmatch(r"[0-9a-f]+", key_id) else None


def _account_email(name: str, project: str) -> str:
    return f"{name}@{project}.iam.gserviceaccount.com"


def _member(account: str) -> str:
    kind = "serviceAccount" if account.endswith(".gserviceaccount.com") else "user"
    return f"{kind}:{account}"


@dataclass(frozen=True)
class Grant:
    """A role for a member, unconditional or with a condition expression."""

    member: str
    role: str
    condition: str | None = None
    title: str | None = None

    def command(self) -> list[str]:
        """Return the gcloud flags that add this binding."""
        flags = [f"--member={self.member}", f"--role={self.role}"]
        if self.condition is None:
            return [*flags, "--condition=None"]
        # The expression contains commas, so the key-value pairs use another delimiter.
        title = self.title or (
            "Access the OpenTofu state bucket" if self.role == STATE_ROLE else IAM_ADMIN_TITLE
        )
        return [*flags, f"--condition=^;^title={title};expression={self.condition}"]

    def describe(self) -> str:
        """Return the grant for the plan and the log."""
        if self.title and self.condition:
            return f"{self.role} to {self.member}, with condition {self.condition}"
        if self.role == STATE_ROLE and self.condition:
            return f"{self.role} to {self.member}, limited to the OpenTofu state bucket"
        limited = f", limited to granting {NODE_ROLE}" if self.condition else ""
        return f"{self.role} to {self.member}{limited}"


def _holds(policy: dict[str, Any], grant: Grant) -> bool:
    """Match the role, case-insensitive member and exact condition expression."""
    member = grant.member.lower()
    for binding in policy.get("bindings", []):
        if binding.get("role") != grant.role:
            continue
        if member not in {item.lower() for item in binding.get("members", [])}:
            continue
        condition = binding.get("condition")
        if grant.condition is None:
            if not condition:
                return True
        elif condition and condition.get("expression") == grant.condition:
            return True
    return False


def _roles_of(policy: dict[str, Any], member: str) -> list[str]:
    member = member.lower()
    return sorted(
        binding["role"]
        for binding in policy.get("bindings", [])
        if member in {item.lower() for item in binding.get("members", [])}
        and not binding.get("condition")
    )


@dataclass(frozen=True)
class Options:
    """What the setup was asked to do."""

    project: str
    budget: int | None = 1000
    alert_email: str | None = None
    encrypt_to: Path | None = None
    output: Path = OUTPUT
    new_key: bool = False
    yes: bool = False
    dns_zone: str | None = None
    # Explicit domain when the setup must create a public managed zone.
    dns_zone_domain: str | None = None
    dns_name: str | None = None
    # Persistent, empty secret containers; values are never part of project setup.
    public_tls: bool = False
    provider_client_secret: str | None = None
    github_variable_dir: Path | None = None
    # Whether the operator manages backups and restores of Backup for GKE.
    backup: bool | None = None
    # The GitHub environment whose workflow may deploy the platform to this project.
    deployment: str | None = None
    # Whether the GKE qualification workflow may qualify this project's cluster.
    qualification: bool = False


@dataclass
class Survey:
    """The project as found before any change, and the changes that follow from it."""

    account: str
    member: str
    name: str
    number: str
    billing: str
    enabled: set[str]
    policy: dict[str, Any]
    caller_roles: list[str] | None
    instances: list[dict[str, Any]] | None
    clusters: list[dict[str, Any]] | None
    accounts: set[str]
    account_policies: dict[str, dict[str, Any]]
    topic: bool
    bucket: dict[str, Any] | None
    keys: list[str]
    # The IAM policy of the managed zone of --dns-zone.
    zone_policy: dict[str, Any] | None = None
    zone_description: dict[str, Any] | None = None
    create_zone: bool = False
    secrets: dict[str, dict[str, Any] | None] = field(default_factory=dict)
    tls_roles: dict[str, dict[str, Any] | None] = field(default_factory=dict)
    # With --deployment or --qualification: whether the pool exists, and each provider and
    # role as found, by name.
    pool: bool = False
    providers: dict[str, dict[str, Any] | None] = field(default_factory=dict)
    roles: dict[str, dict[str, Any] | None] = field(default_factory=dict)
    # With --qualification: the repository and its IAM policy as found, and whether the
    # service account of the cluster's nodes exists.
    registry: dict[str, Any] | None = None
    registry_policy: dict[str, Any] = field(default_factory=dict)
    apis: list[str] = field(default_factory=list)
    new_accounts: list[str] = field(default_factory=list)
    project_grants: list[Grant] = field(default_factory=list)
    # Bindings on a service account, by the account's name.
    account_grants: list[tuple[str, Grant]] = field(default_factory=list)
    zone_grants: list[Grant] = field(default_factory=list)
    # Project roles of the operator that a zone-level grant replaces.
    project_removals: list[Grant] = field(default_factory=list)
    # The operator's management of Backup for GKE, removed only with --no-backup.
    backup_removals: list[Grant] = field(default_factory=list)
    # Bindings on the qualification registry.
    registry_grants: list[Grant] = field(default_factory=list)


def _function_hash(files: Mapping[str, Path], arguments: list[str]) -> str:
    """Return a label value that identifies the function source and its deployment."""
    digest = hashlib.sha256()
    for name, path in files.items():
        digest.update(name.encode() + b"\0" + path.read_bytes() + b"\0")
    digest.update("\0".join(arguments).encode())
    # Label values have at most 63 characters.
    return digest.hexdigest()[:32]


def provider_name(environment: str) -> str:
    """Return the provider of the pool that accepts the tokens of a GitHub environment."""
    return (
        QUALIFICATION_PROVIDER if environment == QUALIFICATION_ENVIRONMENT else DEPLOYMENT_PROVIDER
    )


def provider_condition(environment: str) -> str:
    """Return the condition under which the provider accepts a token of GitHub.

    The token must come from a job of the environment's workflow on the environment's ref,
    in the GitHub environment of that name, of the repository with these identifiers, in
    a run of the workflow that starts it: for a deployment, the deployment workflow called
    by the workflow that deploys the environment; for the qualification, the qualification
    workflow on main, started on its own.
    """
    if environment == QUALIFICATION_ENVIRONMENT:
        ref, job, caller = PUBLISHED_REF, QUALIFICATION_WORKFLOW, QUALIFICATION_WORKFLOW
    else:
        (ref, caller), job = DEPLOYMENT_ENVIRONMENTS[environment], DEPLOYMENT_WORKFLOW
    return " && ".join(
        [
            f"assertion.repository_id == '{REPOSITORY_ID}'",
            f"assertion.repository_owner_id == '{REPOSITORY_OWNER_ID}'",
            f"assertion.environment == '{environment}'",
            f"assertion.ref == '{ref}'",
            f"assertion.job_workflow_ref == '{REPOSITORY}/{job}@{ref}'",
            f"assertion.workflow_ref == '{REPOSITORY}/{caller}@{ref}'",
        ]
    )


def _deployment_arguments(project: str, environment: str, source: Path) -> list[str]:
    settings = {
        "DEPLOYMENT_ENVIRONMENT": environment,
        "DEPLOYMENT_PROJECT": project,
        "DEPLOYMENT_CLUSTER_LOCATION": CLUSTER_LOCATION,
        "DEPLOYMENT_CLUSTER": CLUSTER,
        "DEPLOYMENT_REPOSITORY": REPOSITORY,
        "DEPLOYMENT_REPOSITORY_ID": REPOSITORY_ID,
        "DEPLOYMENT_SOURCE_REF": PUBLISHED_REF,
    }
    build_email = _account_email(DEPLOYMENT_BUILD, project)
    return [
        "functions",
        "deploy",
        DEPLOYMENT,
        "--gen2",
        f"--project={project}",
        f"--region={REGION}",
        "--runtime=python312",
        f"--source={source}",
        "--entry-point=deployment",
        "--trigger-http",
        # Cloud Run admits only callers with the invoker role on the function.
        "--no-allow-unauthenticated",
        "--timeout=120s",
        "--memory=512Mi",
        "--max-instances=2",
        "--set-env-vars=" + ",".join(f"{name}={value}" for name, value in settings.items()),
        f"--service-account={_account_email(DEPLOYMENT_FUNCTION, project)}",
        f"--build-service-account=projects/{project}/serviceAccounts/{build_email}",
        "--quiet",
    ]


def _deploy_arguments(project: str, source: Path) -> list[str]:
    limit_email = _account_email(LIMIT, project)
    build_email = _account_email(LIMIT_BUILD, project)
    return [
        "functions",
        "deploy",
        LIMIT,
        "--gen2",
        f"--project={project}",
        f"--region={REGION}",
        "--runtime=python312",
        f"--source={source}",
        "--entry-point=enforce_limit",
        f"--trigger-topic={LIMIT}",
        "--retry",
        "--timeout=540s",
        # The client libraries need more than the default 256 MiB.
        "--memory=512Mi",
        "--max-instances=1",
        "--no-allow-unauthenticated",
        f"--set-env-vars=LIMIT_PROJECT={project}",
        f"--service-account={limit_email}",
        f"--trigger-service-account={limit_email}",
        f"--build-service-account=projects/{project}/serviceAccounts/{build_email}",
        "--quiet",
    ]


def budget_body(project: str, amount: int, channels: list[str]) -> dict[str, Any]:
    """Return the budget: a monthly amount for the project, with alerts and the topic."""
    rule: dict[str, Any] = {
        "pubsubTopic": f"projects/{project}/topics/{LIMIT}",
        "schemaVersion": "1.0",
        "disableDefaultIamRecipients": True,
    }
    if channels:
        rule["monitoringNotificationChannels"] = channels
    # Credits are left out, so the limit applies to the usage before credits.
    return {
        "displayName": f"{project} monthly",
        "budgetFilter": {
            "projects": [f"projects/{project}"],
            "calendarPeriod": "MONTH",
            "creditTypesTreatment": "EXCLUDE_ALL_CREDITS",
        },
        "amount": {"specifiedAmount": {"currencyCode": "USD", "units": str(amount)}},
        "thresholdRules": [{"thresholdPercent": percent} for percent in THRESHOLDS]
        + [{"thresholdPercent": 1.0, "spendBasis": "FORECASTED_SPEND"}],
        "notificationsRule": rule,
    }


def _budget_fields(budget: dict[str, Any]) -> tuple[Any, ...]:
    """Return the fields the setup updates, in a form that ignores the API's defaults."""
    amount = budget.get("amount", {}).get("specifiedAmount", {})
    rule = budget.get("notificationsRule", {})
    return (
        amount.get("currencyCode"),
        str(amount.get("units", "0")),
        int(amount.get("nanos", 0)),
        sorted(
            (float(item.get("thresholdPercent", 0)), item.get("spendBasis", "CURRENT_SPEND"))
            for item in budget.get("thresholdRules", [])
        ),
        rule.get("pubsubTopic", ""),
        rule.get("schemaVersion", ""),
        bool(rule.get("disableDefaultIamRecipients", False)),
        sorted(rule.get("monitoringNotificationChannels", [])),
    )


def _bucket_updates(bucket: dict[str, Any]) -> list[str]:
    """Return the flags that bring an existing state bucket to the expected settings."""
    flags = []
    if bucket.get("versioning_enabled") is not True:
        flags.append("--versioning")
    if bucket.get("uniform_bucket_level_access") is not True:
        flags.append("--uniform-bucket-level-access")
    if bucket.get("public_access_prevention") != "enforced":
        flags.append("--public-access-prevention")
    return flags


class Setup:
    """Prepares one project; each step changes only what is missing or differs."""

    def __init__(
        self,
        options: Options,
        gcloud: Gcloud,
        api: Api,
        ask: Callable[[str], str | None],
        out: Callable[[str], None] = print,
        environ: Mapping[str, str] = os.environ,
    ) -> None:
        """Bind the options to the command runner, the REST caller and the prompt."""
        self.options = options
        self.gcloud = gcloud
        self.api = api
        self.ask = ask
        self.out = out
        self.environ = environ
        self.project = options.project
        self.operator = _account_email(OPERATOR, options.project)
        self.bucket = f"gs://{options.project}-heartwood-state"
        self.limit_checked = False
        self.budget_ok = False
        self.deployed = False
        # Whether the deployment function runs and its identity may invoke it.
        self.deployment_ready = False
        # Whether the qualification's environment can sign in, and whether in addition the
        # cluster's nodes can pull from its registry.
        self.qualification_ready = False

    # Survey, before any change.

    def _refuse_impersonation(self) -> None:
        """Stop when gcloud acts as a service account; the setup runs as the person."""
        variable = "CLOUDSDK_AUTH_IMPERSONATE_SERVICE_ACCOUNT"
        configured = (
            self.environ.get(variable, "")
            or self.gcloud.output("config", "get", "auth/impersonate_service_account").strip()
        )
        if configured:
            raise SetupError(
                f"gcloud impersonates {configured}. The setup runs as your own account: "
                f"unset {variable} and run gcloud config unset auth/impersonate_service_account."
            )

    def _optional_resource(self, url: str, name: str) -> dict[str, Any] | None:
        """An absent resource is a 404. A denied or malformed read is never absence."""
        try:
            resource = self.api("GET", url, None)
        except ApiError as error:
            if error.status == 404:
                return None
        except Exception:
            pass
        else:
            if isinstance(resource, dict) and "error" not in resource:
                return resource
        raise SetupError(f"Cannot verify {name}; no setup changes were made.")

    def _requested_secrets(self) -> list[str]:
        options = self.options
        return [
            *([TLS_SECRET] if options.public_tls else []),
            *([options.provider_client_secret] if options.provider_client_secret else []),
        ]

    def _secret_metadata(self, enabled: set[str], number: str) -> dict[str, dict[str, Any] | None]:
        """Validate declared secret metadata without reading any versions or values."""
        result: dict[str, dict[str, Any] | None] = {}
        for name in self._requested_secrets():
            secret = None
            if SECRET_SERVICE in enabled:
                secret = self._optional_resource(
                    f"https://{SECRET_SERVICE}/v1/projects/{self.project}/secrets/{name}",
                    f"Secret Manager secret {name}",
                )
            if secret is not None and (
                secret.get("name") != f"projects/{number}/secrets/{name}"
                or secret.get("expireTime")
                or secret.get("ttl")
            ):
                raise SetupError(f"Secret Manager secret {name} has unexpected identity or expiry.")
            result[name] = secret
        return result

    @staticmethod
    def _role_permissions(role: dict[str, Any], name: str) -> list[str]:
        permissions = role.get("includedPermissions")
        if (
            not isinstance(permissions, list)
            or not permissions
            or not all(isinstance(permission, str) and permission for permission in permissions)
            or len(set(permissions)) != len(permissions)
        ):
            raise SetupError(f"Custom role {name} has incomplete permission metadata.")
        return sorted(permissions)

    def _certificate_roles(self, enabled: set[str]) -> dict[str, dict[str, Any] | None]:
        """Reuse exact active TLS roles; never rewrite a differing role."""
        roles: dict[str, dict[str, Any] | None] = {}
        if self.options.public_tls:
            for name, (_, permissions) in TLS_ROLES.items():
                role = (
                    self._optional_resource(
                        f"https://iam.googleapis.com/v1/projects/{self.project}/roles/{name}",
                        f"custom role {name}",
                    )
                    if "iam.googleapis.com" in enabled
                    else None
                )
                if role is not None and (
                    role.get("name") != f"projects/{self.project}/roles/{name}"
                    or role.get("stage") != "GA"
                    or role.get("deleted")
                    or self._role_permissions(role, name) != sorted(permissions)
                ):
                    raise SetupError(f"Custom role {name} differs from the required active role.")
                roles[name] = role
        return roles

    def survey(self) -> Survey:
        """Read the project and decide what will change."""
        gcloud, project, options = self.gcloud, self.project, self.options
        self._refuse_impersonation()
        account = gcloud.output(
            "auth", "list", "--filter=status:ACTIVE", "--format=value(account)"
        ).strip()
        if not account:
            raise SetupError("gcloud has no active account; run: gcloud auth login")
        described = gcloud.json("projects", "describe", project)
        billing = gcloud.json("billing", "projects", "describe", project)
        billing_account = _basename(billing.get("billingAccountName", ""))
        if not billing_account or not billing.get("billingEnabled"):
            raise SetupError(f"Project {project} has no billing account with billing enabled.")
        enabled = set(
            gcloud.output(
                "services",
                "list",
                "--enabled",
                f"--project={project}",
                "--format=value(config.name)",
            ).split()
        )
        instances = clusters = None
        if "compute.googleapis.com" in enabled:
            instances = gcloud.json("compute", "instances", "list", f"--project={project}")
        if "container.googleapis.com" in enabled:
            clusters = gcloud.json("container", "clusters", "list", f"--project={project}")
        policy = gcloud.optional_json("projects", "get-iam-policy", project)
        member = _member(account)
        accounts: set[str] = set()
        account_policies: dict[str, dict[str, Any]] = {}
        for name in ACCOUNT_NAMES:
            email = _account_email(name, project)
            if gcloud.succeeds(
                "iam", "service-accounts", "describe", email, f"--project={project}"
            ):
                accounts.add(name)
                account_policies[name] = (
                    gcloud.optional_json(
                        "iam", "service-accounts", "get-iam-policy", email, f"--project={project}"
                    )
                    or {}
                )
        topic = "pubsub.googleapis.com" in enabled and gcloud.succeeds(
            "pubsub", "topics", "describe", LIMIT, f"--project={project}"
        )
        bucket = gcloud.optional_json(
            "storage", "buckets", "describe", self.bucket, f"--project={project}"
        )
        keys: list[str] = []
        if options.encrypt_to is not None and OPERATOR in accounts:
            keys = self._keys()
        zone_policy: dict[str, Any] | None = None
        zone_description: dict[str, Any] | None = None
        create_zone = False
        if options.dns_zone is not None:
            if options.dns_zone_domain or options.dns_name:
                if DNS_SERVICE in enabled:
                    zone_description = self._optional_resource(
                        f"https://{DNS_SERVICE}/dns/v1/projects/{project}/managedZones/{options.dns_zone}",
                        f"Cloud DNS zone {options.dns_zone}",
                    )
                if zone_description is None:
                    if not options.dns_zone_domain:
                        raise SetupError("The DNS zone is missing; specify --dns-zone-domain.")
                    create_zone = True
                    domain = options.dns_zone_domain
                else:
                    actual = zone_description.get("dnsName")
                    if (
                        zone_description.get("name") != options.dns_zone
                        or zone_description.get("visibility") != "public"
                        or not isinstance(actual, str)
                        or (options.dns_zone_domain and actual != options.dns_zone_domain + ".")
                    ):
                        raise SetupError("The managed zone differs from the requested public zone.")
                    domain = actual.rstrip(".")
                if (
                    options.dns_name
                    and domain
                    and not (options.dns_name == domain or options.dns_name.endswith("." + domain))
                ):
                    raise SetupError("The console DNS name is outside the managed zone.")
            if create_zone:
                zone_policy = {}
            else:
                zone_policy = (
                    gcloud.json(
                        "dns",
                        "managed-zones",
                        "get-iam-policy",
                        options.dns_zone,
                        f"--project={project}",
                    )
                    or {}
                )
        number = str(described.get("projectNumber", ""))
        if self._requested_secrets() and policy is None:
            raise SetupError("Cannot verify the existing project IAM policy.")
        if self._requested_secrets() and not re.fullmatch(r"[1-9][0-9]*", number):
            raise SetupError("Cannot verify the project number for Secret Manager.")
        secrets = self._secret_metadata(enabled, number)
        tls_roles = self._certificate_roles(enabled)
        pool = False
        providers: dict[str, dict[str, Any] | None] = {}
        roles: dict[str, dict[str, Any] | None] = {}
        if self._environments():
            found = gcloud.optional_json(
                "iam", "workload-identity-pools", "describe", *self._pool()
            )
            pool = found is not None
            for environment in self._environments():
                name = provider_name(environment)
                providers[name] = (
                    gcloud.optional_json(
                        "iam",
                        "workload-identity-pools",
                        "providers",
                        "describe",
                        *self._provider(name),
                    )
                    if pool
                    else None
                )
            for name in self._roles():
                roles[name] = (
                    self._optional_resource(
                        f"https://iam.googleapis.com/v1/projects/{project}/roles/{name}",
                        f"custom role {name}",
                    )
                    if "iam.googleapis.com" in enabled
                    else None
                )
            # A deleted pool, provider or role keeps its name for 30 days, and a provider
            # with audiences of its own accepts tokens that were requested for them; the
            # setup changes none of these on its own.
            unusable = [
                name
                for name, item in (
                    (f"workload identity pool {DEPLOYMENT_POOL}", found),
                    *((f"provider {name}", item) for name, item in providers.items()),
                )
                if item is not None
                and (item.get("state", "ACTIVE") != "ACTIVE" or item.get("disabled"))
            ]
            for name, item in roles.items():
                if item is None:
                    continue
                if item.get("name") != f"projects/{project}/roles/{name}":
                    raise SetupError(f"Custom role {name} has an unexpected identity.")
                if item.get("deleted") or item.get("stage") != "GA":
                    unusable.append(f"role {name}")
                permissions = self._role_permissions(item, name)
                if name == REGISTRY_POLICY_ROLE and permissions != sorted(
                    REGISTRY_POLICY_PERMISSIONS
                ):
                    raise SetupError(
                        f"Custom role {name} differs from its required policy permissions."
                    )
            if unusable:
                raise SetupError(
                    f"The {' and the '.join(unusable)} of the project is deleted or disabled; "
                    "restore it with gcloud, or wait until its name is free again."
                )
            for name, item in providers.items():
                oidc = (item or {}).get("oidc") or {}
                if oidc.get("allowedAudiences") or oidc.get("jwksJson"):
                    raise SetupError(
                        f"The provider {name} names allowed audiences or signing keys of its "
                        "own; remove them with gcloud iam workload-identity-pools providers "
                        "update-oidc."
                    )
        registry: dict[str, Any] | None = None
        registry_policy: dict[str, Any] = {}
        if options.qualification:
            # Discover the repository again after enabling its API. An access denial
            # is not evidence that a repository or its existing policy is absent.
            if "artifactregistry.googleapis.com" in enabled:
                registry = self._optional_resource(
                    f"https://artifactregistry.googleapis.com/v1/projects/{project}"
                    f"/locations/{REGION}/repositories/{REGISTRY}",
                    "qualification repository",
                )
            if registry is not None:
                if (
                    registry.get("format") != "DOCKER"
                    or registry.get("mode", "STANDARD_REPOSITORY") != "STANDARD_REPOSITORY"
                ):
                    raise SetupError(
                        "The qualification repository is not a standard Docker repository."
                    )
                registry_policy = (
                    gcloud.json("artifacts", "repositories", "get-iam-policy", *self._registry())
                    or {}
                )
        survey = Survey(
            account=account,
            member=member,
            name=described.get("name", ""),
            number=str(described.get("projectNumber", "")),
            billing=billing_account,
            enabled=enabled,
            policy=policy or {},
            caller_roles=None if policy is None else _roles_of(policy, member),
            instances=instances,
            clusters=clusters,
            accounts=accounts,
            account_policies=account_policies,
            topic=topic,
            bucket=bucket,
            keys=keys,
            zone_policy=zone_policy,
            zone_description=zone_description,
            create_zone=create_zone,
            secrets=secrets,
            tls_roles=tls_roles,
            pool=pool,
            providers=providers,
            roles=roles,
            registry=registry,
            registry_policy=registry_policy,
        )
        self._plan(survey)
        return survey

    def _environments(self) -> list[str]:
        """Return the GitHub environments whose tokens the pool accepts after the setup."""
        options = self.options
        return [
            *([options.deployment] if options.deployment is not None else []),
            *([QUALIFICATION_ENVIRONMENT] if options.qualification else []),
        ]

    def _roles(self) -> list[str]:
        options = self.options
        return [
            *([DEPLOYMENT_ROLE] if options.deployment is not None else []),
            *([QUALIFICATION_ROLE, REGISTRY_POLICY_ROLE] if options.qualification else []),
        ]

    def _pool(self) -> list[str]:
        return [DEPLOYMENT_POOL, "--location=global", f"--project={self.project}"]

    def _provider(self, name: str) -> list[str]:
        return [
            name,
            f"--workload-identity-pool={DEPLOYMENT_POOL}",
            "--location=global",
            f"--project={self.project}",
        ]

    def _registry(self) -> list[str]:
        return [REGISTRY, f"--location={REGION}", f"--project={self.project}"]

    def _principals(self, survey: Survey, environment: str) -> str:
        """Return the identities of the pool that carry a GitHub environment."""
        return (
            f"principalSet://iam.googleapis.com/projects/{survey.number}/locations/global/"
            f"workloadIdentityPools/{DEPLOYMENT_POOL}/attribute.environment/{environment}"
        )

    def _provider_resource(self, survey: Survey, environment: str) -> str:
        return (
            f"projects/{survey.number}/locations/global/workloadIdentityPools/"
            f"{DEPLOYMENT_POOL}/providers/{provider_name(environment)}"
        )

    def _provider_current(self, survey: Survey, environment: str) -> bool:
        """Return whether the provider accepts exactly the tokens of the environment."""
        found = survey.providers.get(provider_name(environment)) or {}
        return (
            found.get("attributeCondition") == provider_condition(environment)
            and found.get("attributeMapping") == PROVIDER_MAPPING
            and (found.get("oidc") or {}).get("issuerUri") == GITHUB_ISSUER
        )

    def _role_current(self, survey: Survey, name: str) -> bool:
        found = survey.roles.get(name)
        permissions = (
            REGISTRY_POLICY_PERMISSIONS if name == REGISTRY_POLICY_ROLE else CONNECT_PERMISSIONS
        )
        return found is not None and self._role_permissions(found, name) == sorted(permissions)

    def _cleanup_current(self, survey: Survey) -> bool:
        """Return whether the repository deletes images of any tag after 14 days.

        The API answers with the action and the tag state in capitals and the age in seconds.
        """
        registry = survey.registry or {}
        policy = (registry.get("cleanupPolicies") or {}).get(REGISTRY_CLEANUP) or {}
        action = policy.get("action")
        condition = policy.get("condition") or {}
        return (
            str((action or {}).get("type") if isinstance(action, dict) else action).upper()
            == "DELETE"
            and str(condition.get("tagState", "")).upper() == "ANY"
            and condition.get("olderThan") in {"14d", "1209600s"}
            and not registry.get("cleanupPolicyDryRun", False)
        )

    def _keys(self) -> list[str]:
        return self.gcloud.output(
            "iam",
            "service-accounts",
            "keys",
            "list",
            f"--iam-account={self.operator}",
            f"--project={self.project}",
            "--managed-by=user",
            "--format=value(name.basename())",
        ).split()

    def _secret_grants(self, number: str, operator: str) -> list[Grant]:
        """Project IAM conditions scope each operator role to one secret and its versions."""

        def scope(name: str, *, versions: bool = False) -> str:
            resource = f"projects/{number}/secrets/{name}"
            secret = (
                "resource.type == 'secretmanager.googleapis.com/Secret' "
                f"&& resource.name == '{resource}'"
            )
            if not versions:
                return secret
            version = (
                "resource.type == 'secretmanager.googleapis.com/SecretVersion' "
                f"&& resource.name.startsWith('{resource}/versions/')"
            )
            return f"({secret}) || ({version})"

        grants: list[Grant] = []
        if self.options.public_tls:
            grants.extend(
                (
                    Grant(
                        operator,
                        f"projects/{self.project}/roles/{TLS_ROLE}",
                        scope(TLS_SECRET, versions=True),
                        "HeartwoodTLSAccess",
                    ),
                    Grant(
                        operator,
                        f"projects/{self.project}/roles/{TLS_POLICY_ROLE}",
                        scope(TLS_SECRET),
                        "HeartwoodTLSOnly",
                    ),
                )
            )
        if name := self.options.provider_client_secret:
            grants.append(
                Grant(
                    operator,
                    "roles/secretmanager.secretAccessor",
                    scope(name, versions=True),
                    "HeartwoodProviderOnly",
                )
            )
        return grants

    def _plan(self, survey: Survey) -> None:
        options, project = self.options, self.project
        limit = options.budget is not None
        backup = (BACKUP_SERVICE,) if options.backup else ()
        deployment = options.deployment is not None
        qualification = options.qualification
        wanted = [*BASE_APIS, *(LIMIT_APIS if limit else ()), *backup]
        for api in [
            *(DEPLOYMENT_APIS if deployment else ()),
            *(QUALIFICATION_APIS if qualification else ()),
            *([SECRET_SERVICE] if self._requested_secrets() else []),
            *([DNS_SERVICE] if options.dns_zone_domain else []),
        ]:
            if api not in wanted:
                wanted.append(api)
        survey.apis = [api for api in wanted if api not in survey.enabled]
        names = [OPERATOR, *((LIMIT, LIMIT_BUILD) if limit else ())]
        if deployment:
            names += [DEPLOYMENT, DEPLOYMENT_FUNCTION, DEPLOYMENT_BUILD]
        if qualification:
            names.append(QUALIFICATION)
        survey.new_accounts = [name for name in names if name not in survey.accounts]
        operator = f"serviceAccount:{self.operator}"
        grants = [Grant(operator, role) for role in OPERATOR_ROLES]
        # Listing objects checks the bucket. Object operations check the full object name.
        if not re.fullmatch(r"[a-z0-9.-]+", project):
            raise SetupError("Use a project ID that forms a valid state bucket name.")
        bucket = f"projects/_/buckets/{self.bucket.removeprefix('gs://')}"
        state = f"resource.name == '{bucket}' || resource.name.startsWith('{bucket}/objects/')"
        grants.append(Grant(operator, STATE_ROLE, state))
        grants.append(Grant(operator, IAM_ADMIN, IAM_ADMIN_CONDITION))
        grants.extend(self._secret_grants(survey.number, operator))
        grants.append(Grant(operator, BACKUP_VIEWER))
        manage = Grant(operator, BACKUP_ADMIN)
        if options.backup:
            grants.append(manage)
        elif options.backup is False and _holds(survey.policy, manage):
            survey.backup_removals = [manage]
        account_grants: list[tuple[str, Grant]] = []
        if options.encrypt_to is None:
            account_grants.append((OPERATOR, Grant(survey.member, TOKEN_CREATOR)))
        if limit:
            grants.append(Grant(operator, OPERATOR_LIMIT_ROLE))
            grants.extend(
                Grant(f"serviceAccount:{_account_email(name, project)}", role)
                for name, role in LIMIT_ROLES
            )
            # Pub/Sub signs its deliveries to the function as the trigger service account;
            # projects created before April 2021 need this grant.
            agent = f"serviceAccount:service-{survey.number}@gcp-sa-pubsub.iam.gserviceaccount.com"
            account_grants.append((LIMIT, Grant(agent, TOKEN_CREATOR)))
        if deployment:
            grants.append(
                Grant(
                    f"serviceAccount:{_account_email(DEPLOYMENT_FUNCTION, project)}",
                    f"projects/{project}/roles/{DEPLOYMENT_ROLE}",
                )
            )
            grants.append(
                Grant(
                    f"serviceAccount:{_account_email(DEPLOYMENT_BUILD, project)}",
                    "roles/cloudbuild.builds.builder",
                )
            )
            # The tokens of the GitHub environment may act as the deployment identity.
            account_grants.append(
                (
                    DEPLOYMENT,
                    Grant(
                        self._principals(survey, str(options.deployment)), WORKLOAD_IDENTITY_USER
                    ),
                )
            )
        if qualification:
            identity = f"serviceAccount:{_account_email(QUALIFICATION, project)}"
            grants.append(Grant(identity, f"projects/{project}/roles/{QUALIFICATION_ROLE}"))
            # The tokens of the qualification's GitHub environment may act as its identity.
            account_grants.append(
                (
                    QUALIFICATION,
                    Grant(
                        self._principals(survey, QUALIFICATION_ENVIRONMENT),
                        WORKLOAD_IDENTITY_USER,
                    ),
                )
            )
            # The cluster's nodes pull the test images from this repository alone.
            wanted_grants = [
                Grant(identity, REGISTRY_WRITER),
                Grant(operator, f"projects/{project}/roles/{REGISTRY_POLICY_ROLE}"),
            ]
            survey.registry_grants = [
                grant for grant in wanted_grants if not _holds(survey.registry_policy, grant)
            ]
        survey.account_grants = [
            (name, grant)
            for name, grant in account_grants
            if not _holds(survey.account_policies.get(name, {}), grant)
        ]
        held = set(survey.caller_roles or [])
        if "roles/owner" not in held:
            needed = list(CALLER_LIMIT_ROLES) if limit else []
            role_changes = any(
                not self._role_current(survey, name) for name in self._roles()
            ) or any(role is None for role in survey.tls_roles.values())
            for role in [
                *(CALLER_DEPLOYMENT_ROLES if deployment else ()),
                *(CALLER_QUALIFICATION_ROLES if qualification else ()),
                *(("roles/iam.roleAdmin",) if role_changes else ()),
            ]:
                if role == "roles/iam.roleAdmin" and not role_changes:
                    continue
                if role not in needed:
                    needed.append(role)
            if survey.account_grants and not held.intersection(CALLER_ACCOUNT_ROLES):
                needed.append(CALLER_ACCOUNT_ROLES[0])
            zone_grant_missing = options.dns_zone is not None and not _holds(
                survey.zone_policy or {}, Grant(operator, DNS_ROLE)
            )
            if zone_grant_missing and not held.intersection(CALLER_ZONE_ROLES):
                needed.append(CALLER_ZONE_ROLES[0])
            grants.extend(Grant(survey.member, role) for role in needed)
        survey.project_grants = [grant for grant in grants if not _holds(survey.policy, grant)]
        if options.dns_zone is not None:
            dns = Grant(operator, DNS_ROLE)
            survey.zone_grants = [] if _holds(survey.zone_policy or {}, dns) else [dns]
            survey.project_removals = [dns] if _holds(survey.policy, dns) else []

    def show(self, survey: Survey) -> None:
        """Print the project and every change the setup will make."""
        out, options = self.out, self.options
        out(f"Signed in as:      {survey.account}")
        out(f"Project:           {self.project} ({survey.name})")
        out(f"Billing account:   {survey.billing}")
        if survey.caller_roles is None:
            out("Your roles:        not readable")
        else:
            out(f"Your roles:        {' '.join(survey.caller_roles) or 'none'}")
        # The service account can change everything of these kinds in the project.
        if survey.instances is not None:
            names = ", ".join(item.get("name", "") for item in survey.instances)
            out(f"Existing VMs:      {len(survey.instances)}" + (f" ({names})" if names else ""))
        if survey.clusters is not None:
            names = ", ".join(item.get("name", "") for item in survey.clusters)
            out(f"Existing clusters: {len(survey.clusters)}" + (f" ({names})" if names else ""))
        out(f"Enabled APIs:      {len(survey.enabled)}")
        if options.budget is not None:
            email = options.alert_email or survey.account
            out(
                f"Spend limit:       {options.budget} USD per month, alert emails to {email}; "
                "at the limit, node pools go to zero and VMs stop"
            )
        else:
            out("Spend limit:       none")
        if options.deployment is not None:
            ref, caller = DEPLOYMENT_ENVIRONMENTS[options.deployment]
            out(
                f"Deployments:       from the GitHub environment {options.deployment} of "
                f"{REPOSITORY}, by {DEPLOYMENT_WORKFLOW} from {caller} on {ref}"
            )
        if options.qualification:
            out(
                f"Qualification:     from the GitHub environment {QUALIFICATION_ENVIRONMENT} of "
                f"{REPOSITORY}, by {QUALIFICATION_WORKFLOW} on {PUBLISHED_REF}"
            )
        legacy = {
            "roles/storage.admin",
            STATE_ROLE,
            "roles/secretmanager.secretAccessor",
            IAM_ADMIN,
        }
        held = set(_roles_of(survey.policy, f"serviceAccount:{self.operator}"))
        if held.intersection(legacy):
            out("Review legacy unconditional operator grants after scoped access is verified:")
            for role in sorted(held.intersection(legacy)):
                out(f"  {role}")
        default_compute = f"serviceAccount:{survey.number}-compute@developer.gserviceaccount.com"
        if "roles/editor" in _roles_of(survey.policy, default_compute):
            out("Review existing default Compute Editor grant before retiring that account.")
        out("Changes:")
        changes = []
        if survey.apis:
            changes.append(f"enable {' '.join(survey.apis)}")
        if survey.create_zone:
            changes.append(
                f"verify and create the public Cloud DNS zone {options.dns_zone} for "
                f"{options.dns_zone_domain} if absent"
            )
        changes.extend(
            f"verify and create the empty Secret Manager secret {name} if absent"
            for name, found in survey.secrets.items()
            if found is None
        )
        changes.extend(
            f"verify and create the custom role {name} if absent, with permissions "
            f"{', '.join(TLS_ROLES[name][1])}"
            for name, found in survey.tls_roles.items()
            if found is None
        )
        changes.extend(
            f"create the service account {_account_email(name, self.project)}"
            for name in survey.new_accounts
        )
        changes.extend(
            f"grant {grant.describe()} on the project" for grant in survey.project_grants
        )
        changes.extend(
            f"grant {grant.describe()} on {_account_email(name, self.project)}"
            for name, grant in survey.account_grants
        )
        changes.extend(
            f"grant {grant.describe()} on the managed zone {options.dns_zone}"
            for grant in survey.zone_grants
        )
        changes.extend(
            f"remove {grant.role} of {grant.member} on the project, which the zone grant replaces"
            for grant in survey.project_removals
        )
        changes.extend(
            f"remove {grant.role} of {grant.member} on the project, which only a deployment "
            "with backups needs (--backup)"
            for grant in survey.backup_removals
        )
        if survey.bucket is None:
            changes.append(f"create the state bucket {self.bucket} in {REGION}")
        elif _bucket_updates(survey.bucket):
            changes.append(f"update {self.bucket}: {' '.join(_bucket_updates(survey.bucket))}")
        if options.budget is not None:
            if not survey.topic:
                changes.append(f"create the Pub/Sub topic {LIMIT}")
            changes.append(
                "create or update the alert channel, the budget and the spend limit function "
                "where they are missing or differ"
            )
        if self._environments() and not survey.pool:
            changes.append(f"create the workload identity pool {DEPLOYMENT_POOL}")
        for environment in self._environments():
            if not self._provider_current(survey, environment):
                name = provider_name(environment)
                verb = "create" if survey.providers.get(name) is None else "update"
                changes.append(
                    f"{verb} the provider {name} of the pool for tokens of "
                    f"{GITHUB_ISSUER} with the condition {provider_condition(environment)}"
                )
        for name in self._roles():
            if not self._role_current(survey, name):
                verb = "create" if survey.roles.get(name) is None else "update"
                permissions = (
                    REGISTRY_POLICY_PERMISSIONS
                    if name == REGISTRY_POLICY_ROLE
                    else CONNECT_PERMISSIONS
                )
                changes.append(f"{verb} the role {name} with {' and '.join(permissions)}")
        if options.qualification:
            if survey.registry is None:
                changes.append(
                    f"create the Docker repository {REGISTRY} of Artifact Registry in {REGION}"
                )
            if not self._cleanup_current(survey):
                changes.append(
                    f"let the repository {REGISTRY} delete images 14 days after they were pushed"
                )
            changes.extend(
                f"grant {grant.describe()} on the repository {REGISTRY}"
                for grant in survey.registry_grants
            )
            changes.append(
                "The verified node account receives repository read access during an "
                "operator qualification deployment"
            )
        if options.deployment is not None:
            changes.append(
                f"deploy the function {DEPLOYMENT} where it is missing or differs, and let only "
                f"{_account_email(DEPLOYMENT, self.project)} invoke it"
            )
        if options.encrypt_to is not None:
            if survey.keys and not options.new_key:
                changes.append("keep the existing service account key; write no key file")
            else:
                replaced = " and delete the existing keys" if survey.keys else ""
                changes.append(
                    f"create a service account key, encrypted to {options.encrypt_to}, "
                    f"in {options.output}{replaced}"
                )
        for change in changes or ["none"]:
            out(f"  - {change}")

    # Steps, after the confirmation.

    def _grant(self, grant: Grant) -> None:
        self.gcloud.output("projects", "add-iam-policy-binding", self.project, *grant.command())
        self.gcloud.changed()
        self.out(f"Granted {grant.describe()}.")

    def _grant_on_account(self, name: str, grant: Grant, limit: int | None = None) -> None:
        email = _account_email(name, self.project)
        self.gcloud.output(
            "iam",
            "service-accounts",
            "add-iam-policy-binding",
            email,
            f"--project={self.project}",
            *grant.command(),
            limit=limit,
        )
        self.gcloud.changed()
        self.out(f"Granted {grant.describe()} on {email}.")

    def _grant_on_zone(self, grant: Grant) -> None:
        """Add a binding to the managed zone's IAM policy, read with its etag just before."""
        zone = self.options.dns_zone
        assert zone is not None
        location = f"--project={self.project}"
        conflicts = 0
        while True:
            policy = self.gcloud.json("dns", "managed-zones", "get-iam-policy", zone, location)
            policy = policy or {}
            if _holds(policy, grant):
                return
            bindings = policy.setdefault("bindings", [])
            binding = next(
                (
                    item
                    for item in bindings
                    if item.get("role") == grant.role and not item.get("condition")
                ),
                None,
            )
            if binding is None:
                bindings.append({"role": grant.role, "members": [grant.member]})
            else:
                binding.setdefault("members", []).append(grant.member)
            with TemporaryDirectory() as directory:
                path = Path(directory) / "policy.json"
                path.write_text(json.dumps(policy))
                # The etag of the policy makes a concurrent change fail instead of being
                # overwritten; the next attempt reads the policy again.
                result = self.gcloud.call(
                    "dns",
                    "managed-zones",
                    "set-iam-policy",
                    zone,
                    f"--policy-file={path}",
                    location,
                )
            if result.returncode == 0:
                break
            what = "gcloud dns managed-zones set-iam-policy"
            if "ABORTED" in result.stderr and conflicts < 5:
                conflicts += 1
                self.out(
                    f"The IAM policy of the managed zone {zone} changed concurrently; "
                    "trying again in 10 seconds."
                )
                self.gcloud.sleep(10)
            elif not self.gcloud.wait(what, result.stderr):
                raise SetupError(f"{what} failed: {result.stderr.strip()}")
        self.gcloud.changed()
        self.out(f"Granted {grant.describe()} on the managed zone {zone}.")

    def _create_account(self, name: str) -> None:
        self.gcloud.output(
            "iam",
            "service-accounts",
            "create",
            name,
            f"--project={self.project}",
            f"--display-name={ACCOUNT_NAMES[name]}",
        )
        self.gcloud.changed()
        self.out(f"Created the service account {_account_email(name, self.project)}.")

    def _is_member(self, member: str, *names: str) -> bool:
        return member.lower() in {
            f"serviceaccount:{_account_email(name, self.project)}" for name in names
        }

    def _is_limit_member(self, member: str) -> bool:
        return self._is_member(member, LIMIT, LIMIT_BUILD)

    def _is_deployment_member(self, member: str) -> bool:
        return self._is_member(member, DEPLOYMENT, DEPLOYMENT_FUNCTION, DEPLOYMENT_BUILD)

    def _is_qualification_member(self, member: str) -> bool:
        return self._is_member(member, QUALIFICATION)

    def _prepare_secrets(self, survey: Survey) -> None:
        """Create only the planned empty containers and exact custom roles."""
        for name, found in survey.tls_roles.items():
            if found is None:
                title, permissions = TLS_ROLES[name]
                self.gcloud.output(
                    "iam",
                    "roles",
                    "create",
                    name,
                    f"--project={self.project}",
                    f"--title={title}",
                    f"--permissions={','.join(permissions)}",
                    "--stage=GA",
                    "--quiet",
                )
                self.gcloud.changed()
                self.out(f"Created the custom role {name}.")
        for name, found in survey.secrets.items():
            if found is None:
                self.gcloud.output(
                    "secrets",
                    "create",
                    name,
                    f"--project={self.project}",
                    "--replication-policy=automatic",
                )
                self.gcloud.changed()
                self.out(f"Created the empty Secret Manager secret {name}.")

    def _enable_apis(self, survey: Survey) -> None:
        if survey.apis:
            self.gcloud.output("services", "enable", f"--project={self.project}", *survey.apis)
            # A newly enabled API refuses calls for a while.
            self.gcloud.changed()
            self.out(f"Enabled {' '.join(survey.apis)}.")

    def prepare(self, survey: Survey) -> None:
        """Enable the APIs, create the operator, grant its roles and create the bucket."""
        self._enable_apis(survey)
        if OPERATOR in survey.new_accounts:
            self._create_account(OPERATOR)
        # Apply any reviewed caller Role Admin grant before creating the custom TLS roles.
        role_admin = Grant(survey.member, "roles/iam.roleAdmin")
        early_role_admin = role_admin in survey.project_grants and bool(survey.tls_roles)
        if early_role_admin:
            self._grant(role_admin)
        self._prepare_secrets(survey)
        # The accounts of the spend limit, of deployments and of the qualification receive
        # their roles in the steps that create them.
        for grant in survey.project_grants:
            if early_role_admin and grant == role_admin:
                continue
            if not (
                self._is_limit_member(grant.member)
                or self._is_deployment_member(grant.member)
                or self._is_qualification_member(grant.member)
            ):
                self._grant(grant)
        for name, grant in survey.account_grants:
            if name == OPERATOR:
                self._grant_on_account(name, grant)
        if survey.create_zone:
            self.gcloud.output(
                "dns",
                "managed-zones",
                "create",
                str(self.options.dns_zone),
                f"--project={self.project}",
                f"--dns-name={self.options.dns_zone_domain}.",
                "--description=Heartwood public deployment",
                "--visibility=public",
            )
            self.gcloud.changed()
        for grant in survey.zone_grants:
            self._grant_on_zone(grant)
        if self.options.dns_zone_domain:
            zone = self.gcloud.json(
                "dns",
                "managed-zones",
                "describe",
                str(self.options.dns_zone),
                f"--project={self.project}",
            )
            nameservers = zone.get("nameServers")
            if zone.get("dnsName") != self.options.dns_zone_domain + "." or not nameservers:
                raise SetupError("The public zone's DNS name or nameservers could not be verified.")
            self.out("Delegate the public zone to these authoritative nameservers:")
            for nameserver in nameservers:
                self.out(f"  {nameserver}")
        # The project binding goes only after the zone grant is in place.
        for grant in [*survey.project_removals, *survey.backup_removals]:
            self.gcloud.output(
                "projects",
                "remove-iam-policy-binding",
                self.project,
                f"--member={grant.member}",
                f"--role={grant.role}",
                "--condition=None",
            )
            self.gcloud.changed()
            self.out(f"Removed {grant.role} of {grant.member} on the project.")
        if survey.bucket is None:
            self.gcloud.output(
                "storage",
                "buckets",
                "create",
                self.bucket,
                f"--project={self.project}",
                f"--location={REGION}",
                "--uniform-bucket-level-access",
                "--public-access-prevention",
            )
            self.gcloud.output("storage", "buckets", "update", self.bucket, "--versioning")
            self.out(f"Created the state bucket {self.bucket}.")
        elif flags := _bucket_updates(survey.bucket):
            self.gcloud.output("storage", "buckets", "update", self.bucket, *flags)
            self.out(f"Updated the state bucket {self.bucket}: {' '.join(flags)}.")

    def spend_limit(self, survey: Survey) -> None:
        """Set up the topic, the alert channel, the budget and the spend limit function."""
        gcloud, project, amount = self.gcloud, self.project, self.options.budget
        assert amount is not None
        self.limit_checked = True
        if not survey.topic:
            gcloud.output("pubsub", "topics", "create", LIMIT, f"--project={project}")
            self.out(f"Created the topic {LIMIT}.")
        email = self.options.alert_email or survey.account
        channel: str | None = None
        channel_error: SetupError | None = None
        try:
            channel = self._settled(
                "setting up the alert channel", lambda: self._alert_channel(email)
            )
            self.out(f"Alert emails go to {email}.")
        except SetupError as error:
            channel_error = error
            self.out(f"{error}\nThe email channel could not be determined.")
        failure: SetupError | None = None
        for attempt in range(4):
            if attempt:
                self.out("The budget was not accepted yet; trying again in 30 seconds.")
                gcloud.sleep(30)
            try:
                self._settled(
                    "setting up the budget",
                    lambda: self._set_budget(survey, amount, channel, channel_error),
                )
                self.budget_ok = True
                break
            except BudgetError as error:
                failure = error
                break
            except SetupError as error:
                failure = error
        if not self.budget_ok:
            self.out(f"{failure}\nThe budget could not be set up; continuing with the rest.")
        self._deploy_function(survey)

    def _settled[T](self, what: str, call: Callable[[], T]) -> T:
        """Return the answer of REST calls, retrying a refusal that a change may cause.

        REST calls bypass gcloud, so an API that the run enabled can still answer 403 or
        404. After a change, `call` is repeated with the waits of gcloud commands, from
        the same time since the last change.
        """
        while True:
            try:
                return call()
            except ApiError as error:
                if error.status not in (403, 404) or not self.gcloud.wait(what, None):
                    raise

    def _alert_channel(self, email: str) -> str:
        url = f"https://monitoring.googleapis.com/v3/projects/{self.project}/notificationChannels"
        for channel in _list_all(self.api, url, "notificationChannels"):
            if (
                channel.get("type") == "email"
                and channel.get("labels", {}).get("email_address") == email
            ):
                return str(channel["name"])
        body = {
            "type": "email",
            "displayName": "Heartwood spend alerts",
            "labels": {"email_address": email},
        }
        return str(self.api("POST", url, body)["name"])

    def _set_budget(
        self, survey: Survey, amount: int, channel: str | None, channel_error: SetupError | None
    ) -> None:
        """Create the budget, or update the one of the same name; leave other budgets.

        Without a known alert channel, an existing budget keeps its channels, and no
        budget is created, so a working channel is never removed.
        """
        url = f"https://billingbudgets.googleapis.com/v1/billingAccounts/{survey.billing}/budgets"
        listed = _list_all(self.api, f"{url}?scope=projects/{self.project}", "budgets")
        name = f"{self.project} monthly"
        existing = next((item for item in listed if item.get("displayName") == name), None)
        if channel is not None:
            channels = [channel]
        elif existing is not None:
            rule = existing.get("notificationsRule", {})
            channels = list(rule.get("monitoringNotificationChannels", []))
        else:
            raise BudgetError(f"No budget was created, because {channel_error}")
        body = budget_body(self.project, amount, channels)

        def check_filter(budget: dict[str, Any]) -> None:
            # The API can return the project number and omit the default monthly period.
            # Omitted credit treatment includes credits, so it must match explicitly.
            scope = budget.get("budgetFilter")
            if isinstance(scope, dict):
                normalized = {"calendarPeriod": "MONTH", **scope}
                if survey.number and scope.get("projects") == [f"projects/{survey.number}"]:
                    normalized["projects"] = [f"projects/{self.project}"]
                for key in ("creditTypes", "services", "resourceAncestors", "subaccounts"):
                    if normalized.get(key) == []:
                        del normalized[key]
                if normalized.get("labels") == {}:
                    del normalized["labels"]
                if normalized == body["budgetFilter"]:
                    return
            raise BudgetError(
                f'Check the filter of "{name}". It must cover all monthly costs '
                f"of {self.project} alone before credits."
            )

        if existing is None:
            check_filter(self.api("POST", url, body))
            self.out(f'Created the budget "{name}" of {amount} USD.')
            return
        check_filter(existing)
        if _budget_fields(existing) != _budget_fields(body):
            mask = "amount,thresholdRules,notificationsRule"
            updated = self.api(
                "PATCH",
                f"https://billingbudgets.googleapis.com/v1/{existing['name']}?updateMask={mask}",
                body,
            )
            check_filter(updated)
            self.out(f'Updated the budget "{name}" to {amount} USD.')
        else:
            self.out(f'The budget "{name}" of {amount} USD is current.')

    def _deploy_function(self, survey: Survey) -> None:
        project = self.project
        for name in (LIMIT, LIMIT_BUILD):
            if name in survey.new_accounts:
                self._create_account(name)
        for grant in survey.project_grants:
            if self._is_limit_member(grant.member):
                self._grant(grant)
        for name, grant in survey.account_grants:
            if name == LIMIT:
                try:
                    # Projects created after April 2021 have no such agent and do not
                    # need this binding, so the setup waits only briefly for it.
                    self._grant_on_account(name, grant, limit=AGENT_LIMIT)
                except SetupError as error:
                    self.out(f"{error}\nThe Pub/Sub service agent binding was not added.")
        self.deployed = self._deploy(
            LIMIT,
            "spend limit function",
            LIMIT_FILES,
            lambda source: _deploy_arguments(project, source),
        )
        if not self.deployed:
            self.out("The spend limit function was not deployed; continuing with the rest.")

    def _function(self, name: str) -> dict[str, Any] | None:
        found: dict[str, Any] | None = self.gcloud.optional_json(
            "functions",
            "describe",
            name,
            "--gen2",
            f"--project={self.project}",
            f"--region={REGION}",
        )
        return found

    def _deploy(
        self,
        name: str,
        title: str,
        files: Mapping[str, Path],
        arguments: Callable[[Path], list[str]],
    ) -> bool:
        """Deploy a function from its files unless the deployed one is current.

        A label on the function holds a digest of the files and the deployment's
        arguments. Return whether the function is deployed and current.
        """
        gcloud = self.gcloud
        with TemporaryDirectory() as work:
            source = Path(work) / "function"
            source.mkdir()
            for deployed_name, path in files.items():
                shutil.copyfile(path, source / deployed_name)
            # The temporary path differs on every run, so the label leaves it out.
            label = _function_hash(files, arguments(Path("function")))
            current = self._function(name)
            if (
                current
                and current.get("labels", {}).get(SOURCE_LABEL) == label
                and current.get("state") == "ACTIVE"
            ):
                self.out(f"The {title} is current.")
                return True
            self.out(f"Deploying the {title}.")
            # New service accounts and roles can take minutes to reach the build and
            # trigger services, so after a change in the run every failure is retried
            # until it has settled; otherwise three attempts are made. A command that
            # ran out of time is not repeated.
            # An attempt that started within the settling time is tried again, so a
            # change that Google applies late in it is still found.
            attempt = 0
            while True:
                attempt += 1
                started = gcloud.waited
                result = gcloud.call(*arguments(source), f"--update-labels={SOURCE_LABEL}={label}")
                if result.returncode == 0:
                    gcloud.changed()
                    self.out(f"{title[0].upper()}{title[1:]} deployed.")
                    return True
                if error := result.stderr.strip():
                    self.out(error)
                if result.returncode == 124:
                    return False
                if gcloud.wait(f"deploying the {title}", None, pause=60, started=started):
                    continue
                if attempt >= 3:
                    return False
                self.out("The deployment did not succeed yet; trying again in a minute.")
                gcloud.sleep(60)

    def federation(self, survey: Survey) -> None:
        """Set up the pool, a provider for each GitHub environment, and the custom roles."""
        gcloud, project = self.gcloud, self.project
        if not survey.pool:
            gcloud.output(
                "iam",
                "workload-identity-pools",
                "create",
                *self._pool(),
                "--display-name=GitHub Actions",
            )
            gcloud.changed()
            self.out(f"Created the workload identity pool {DEPLOYMENT_POOL}.")
        for environment in self._environments():
            if self._provider_current(survey, environment):
                continue
            name = provider_name(environment)
            verb = "create-oidc" if survey.providers.get(name) is None else "update-oidc"
            mapping = ",".join(f"{key}={value}" for key, value in PROVIDER_MAPPING.items())
            gcloud.output(
                "iam",
                "workload-identity-pools",
                "providers",
                verb,
                *self._provider(name),
                # Without audiences of its own, the provider accepts only tokens that
                # were requested for its resource name.
                f"--issuer-uri={GITHUB_ISSUER}",
                f"--attribute-mapping={mapping}",
                f"--attribute-condition={provider_condition(environment)}",
            )
            gcloud.changed()
            self.out(f"The provider {name} accepts tokens of {environment}.")
        for name in self._roles():
            if self._role_current(survey, name):
                continue
            verb = "create" if survey.roles.get(name) is None else "update"
            permissions = (
                REGISTRY_POLICY_PERMISSIONS if name == REGISTRY_POLICY_ROLE else CONNECT_PERMISSIONS
            )
            gcloud.output(
                "iam",
                "roles",
                verb,
                name,
                f"--project={project}",
                f"--title={ROLE_TITLES[name]}",
                f"--permissions={','.join(permissions)}",
                "--stage=GA",
                "--quiet",
            )
            gcloud.changed()
            self.out(f"The role {name} holds {' and '.join(permissions)}.")

    def _github_variables(self, environment: str, variables: dict[str, str]) -> None:
        """Print and optionally save nonsecret settings for a separately approved GitHub update."""
        if not all(re.fullmatch(r"[A-Za-z0-9_./:@=-]+", value) for value in variables.values()):
            raise SetupError("A GitHub environment variable has unexpected syntax.")
        self.out(f"Variables of the GitHub environment {environment}:")
        for name, value in variables.items():
            self.out(f"  {name}={value}")
        directory = self.options.github_variable_dir
        if directory is None:
            return
        path = directory / f"{environment}.env"
        content = "".join(f"{name}={value}\n" for name, value in variables.items())
        if path.is_symlink() or (
            path.exists() and (not path.is_file() or path.read_bytes() != content.encode())
        ):
            raise SetupError(f"{path} is not a matching regular file. Choose a new directory.")
        if not path.exists():
            with path.open("xb") as output:
                output.write(content.encode())
        self.out(f"Review the nonsecret GitHub environment variables in {path}.")

    def deployment(self, survey: Survey) -> None:
        """Set up the identities and the deployment function."""
        project, environment = self.project, self.options.deployment
        assert environment is not None
        for name in (DEPLOYMENT, DEPLOYMENT_FUNCTION, DEPLOYMENT_BUILD):
            if name in survey.new_accounts:
                self._create_account(name)
        for grant in survey.project_grants:
            if self._is_deployment_member(grant.member):
                self._grant(grant)
        for name, grant in survey.account_grants:
            if name == DEPLOYMENT:
                self._grant_on_account(name, grant)
        if not self._deploy(
            DEPLOYMENT,
            "deployment function",
            DEPLOYMENT_FILES,
            lambda source: _deployment_arguments(project, environment, source),
        ):
            self.out("The deployment function was not deployed.")
            return
        self._only_invoker()
        url = str(((self._function(DEPLOYMENT) or {}).get("serviceConfig") or {}).get("uri") or "")
        if not url.startswith("https://"):
            self.out("The deployment function reports no address.")
            return
        self.deployment_ready = True
        variables = {
            "WORKLOAD_IDENTITY_PROVIDER": self._provider_resource(survey, environment),
            "DEPLOYMENT_SERVICE_ACCOUNT": _account_email(DEPLOYMENT, project),
            "DEPLOYMENT_FUNCTION_URL": url,
        }
        if self.options.dns_name:
            variables["CONSOLE_URL"] = f"https://{self.options.dns_name}"
        self._github_variables(environment, variables)

    def qualification(self, survey: Survey) -> None:
        """Set up the qualification identity and its registry, and print the variables."""
        gcloud, project = self.gcloud, self.project
        if QUALIFICATION in survey.new_accounts:
            self._create_account(QUALIFICATION)
        for grant in survey.project_grants:
            if self._is_qualification_member(grant.member):
                self._grant(grant)
        for name, grant in survey.account_grants:
            if name == QUALIFICATION:
                self._grant_on_account(name, grant)
        if survey.registry is None:
            gcloud.output(
                "artifacts",
                "repositories",
                "create",
                *self._registry(),
                "--repository-format=docker",
                "--description=Test images of the Heartwood GKE qualification",
            )
            gcloud.changed()
            self.out(f"Created the repository {REGISTRY} in {REGION}.")
        if not self._cleanup_current(survey):
            with TemporaryDirectory() as directory:
                path = Path(directory) / "policies.json"
                path.write_text(json.dumps(REGISTRY_POLICIES))
                gcloud.output(
                    "artifacts",
                    "repositories",
                    "set-cleanup-policies",
                    *self._registry(),
                    f"--policy={path}",
                    "--no-dry-run",
                )
            gcloud.changed()
            self.out(f"The repository {REGISTRY} deletes images 14 days after they were pushed.")
        for grant in survey.registry_grants:
            gcloud.output(
                "artifacts",
                "repositories",
                "add-iam-policy-binding",
                *self._registry(),
                *grant.command(),
            )
            gcloud.changed()
            self.out(f"Granted {grant.describe()} on the repository {REGISTRY}.")
        policy = gcloud.json("artifacts", "repositories", "get-iam-policy", *self._registry()) or {}
        expected = [
            Grant(f"serviceAccount:{_account_email(QUALIFICATION, project)}", REGISTRY_WRITER),
            Grant(
                f"serviceAccount:{self.operator}",
                f"projects/{project}/roles/{REGISTRY_POLICY_ROLE}",
            ),
        ]
        if not all(_holds(policy, grant) for grant in expected):
            raise SetupError(
                "The qualification repository's required direct grants are not verified."
            )
        self.qualification_ready = True
        self.out(
            "An operator qualification deployment will verify the node account "
            "and grant registry read access."
        )
        self._github_variables(
            QUALIFICATION_ENVIRONMENT,
            {
                "WORKLOAD_IDENTITY_PROVIDER": self._provider_resource(
                    survey, QUALIFICATION_ENVIRONMENT
                ),
                "QUALIFICATION_SERVICE_ACCOUNT": _account_email(QUALIFICATION, project),
                "QUALIFICATION_REGISTRY": f"{REGION}-docker.pkg.dev/{project}/{REGISTRY}",
                "GKE_PROJECT": project,
                "GKE_LOCATION": CLUSTER_LOCATION,
                "GKE_CLUSTER": CLUSTER,
            },
        )

    def _only_invoker(self) -> None:
        """Leave the deployment identity as the only invoker in the function's own policy.

        A member with an invoker role on the whole project, such as the spend limit
        function's account, is not in this policy and can still call the function.
        """
        service = [DEPLOYMENT, f"--region={REGION}", f"--project={self.project}"]
        invoker = f"serviceAccount:{_account_email(DEPLOYMENT, self.project)}"
        policy = self.gcloud.json("run", "services", "get-iam-policy", *service) or {}
        members = {
            member
            for binding in policy.get("bindings", [])
            if binding.get("role") == INVOKER
            for member in binding.get("members", [])
        }
        for member in sorted(members - {invoker}):
            self.gcloud.output(
                "run",
                "services",
                "remove-iam-policy-binding",
                *service,
                f"--member={member}",
                f"--role={INVOKER}",
            )
            self.out(f"Removed {INVOKER} of {member} on the function {DEPLOYMENT}.")
        if invoker not in members:
            self.gcloud.output(
                "run",
                "services",
                "add-iam-policy-binding",
                *service,
                f"--member={invoker}",
                f"--role={INVOKER}",
            )
            self.gcloud.changed()
            self.out(f"Granted {INVOKER} to {invoker} on the function {DEPLOYMENT}.")

    def _delete_keys(self, keys: Iterable[str]) -> None:
        for key in keys:
            self.gcloud.output(
                "iam",
                "service-accounts",
                "keys",
                "delete",
                key,
                f"--iam-account={self.operator}",
                f"--project={self.project}",
                "--quiet",
            )
            self.out(f"Deleted the key {key}.")

    def _delete_new_key(self, key_id: str | None) -> str:
        """Delete the key that this run created; return what happened to it."""
        if key_id is None:
            return (
                f"The ID of the new key could not be read; delete the newest key of "
                f"{self.operator} by hand."
            )
        try:
            self._delete_keys([key_id])
        except SetupError as error:
            return f"The new key {key_id} remains and must be deleted: {error}"
        return f"The new key {key_id} was deleted again."

    def encrypted_key(self, survey: Survey) -> None:
        """Write one new key, encrypted to the certificate; the plain key never stays."""
        options, gcloud = self.options, self.gcloud
        assert options.encrypt_to is not None
        if survey.keys and not options.new_key:
            self.out(
                f"The service account already has a key; none was created: {' '.join(survey.keys)}"
            )
            self.out("Run again with --new-key to replace it.")
            return
        with TemporaryDirectory() as work:
            plain, encrypted = Path(work) / "key.json", Path(work) / "key.pem"
            while True:
                result = gcloud.call(
                    "iam",
                    "service-accounts",
                    "keys",
                    "create",
                    str(plain),
                    f"--iam-account={self.operator}",
                    f"--project={self.project}",
                )
                # A new operator account can be refused or not found for a while.
                if result.returncode == 0 or not gcloud.wait(
                    "gcloud iam service-accounts keys create", result.stderr
                ):
                    break
            if result.returncode != 0:
                raise SetupError(
                    f"Key creation failed: {result.stderr.strip()}\n"
                    "An organization policy may forbid service account keys."
                )
            key_id = _key_id(plain)
            try:
                sealed = gcloud.run(
                    [
                        "openssl",
                        "smime",
                        "-encrypt",
                        "-aes256",
                        "-binary",
                        "-outform",
                        "PEM",
                        "-in",
                        str(plain),
                        "-out",
                        str(encrypted),
                        str(options.encrypt_to),
                    ]
                )
                if sealed.returncode != 0:
                    raise SetupError(f"The key could not be encrypted: {sealed.stderr.strip()}")
                with encrypted.open("rb") as source, options.output.open("xb") as output:
                    shutil.copyfileobj(source, output)
                options.output.chmod(0o644)
            except (SetupError, OSError) as error:
                # The key exists only in the temporary directory, so it is deleted again.
                raise SetupError(f"{error}\n{self._delete_new_key(key_id)}") from None
        self.out(f"Wrote the encrypted key to {options.output.resolve()}.")
        self.out("Only the holder of the certificate's private key can decrypt it.")
        self._delete_keys(survey.keys)

    def show_access(self) -> None:
        """Print how to act as the operator service account and how to start OpenTofu."""
        out = self.out
        if self.options.encrypt_to is None:
            out(f"Act as {self.operator}:")
            out(f"  OpenTofu: export GOOGLE_IMPERSONATE_SERVICE_ACCOUNT={self.operator}")
            out(f"  gcloud:   --impersonate-service-account={self.operator}")
            out(f"            or export CLOUDSDK_AUTH_IMPERSONATE_SERVICE_ACCOUNT={self.operator}")
        out("Initialize OpenTofu with the state bucket:")
        out(
            "  tofu -chdir=reference-platform/infrastructure/gke init "
            f"-backend-config=bucket={self.bucket.removeprefix('gs://')}"
        )

    def _check_key_output(self, survey: Survey) -> None:
        options = self.options
        if options.encrypt_to is None or (survey.keys and not options.new_key):
            return
        if options.output.exists():
            raise SetupError(f"{options.output} already exists; move it away first.")
        if not options.output.resolve().parent.is_dir():
            raise SetupError(f"The directory of {options.output} does not exist.")
        check = self.gcloud.run(["openssl", "x509", "-in", str(options.encrypt_to), "-noout"])
        if check.returncode != 0:
            raise SetupError(
                f"{options.encrypt_to} is not a PEM certificate: {check.stderr.strip()}"
            )

    def run(self) -> int:
        """Survey, confirm, apply the steps and state whether the spend limit is active."""
        try:
            if self.options.github_variable_dir is not None:
                if not self.options.github_variable_dir.is_dir():
                    raise SetupError("The GitHub variable output directory must exist.")
                if not self._environments():
                    raise SetupError(
                        "GitHub variable output needs --deployment or --qualification."
                    )
                if self.options.deployment and not self.options.dns_name:
                    raise SetupError("GitHub deployment variable output needs --dns-name.")
                for environment in self._environments():
                    destination = self.options.github_variable_dir / f"{environment}.env"
                    if self.options.encrypt_to is not None and (
                        destination.resolve() == self.options.output.resolve()
                    ):
                        raise SetupError("Encrypted key and GitHub variable output paths overlap.")
                    if destination.is_symlink() or (
                        destination.exists() and not destination.is_file()
                    ):
                        raise SetupError("GitHub variable output must be a regular file.")
            survey = self.survey()
            self._check_key_output(survey)
        except (SetupError, OSError) as error:
            self.out(str(error))
            self.out("")
            self.out("Nothing changed; the spend limit was not checked.")
            return 1
        self.show(survey)
        if not self.options.yes:
            answer = self.ask("Continue? [y/N] ")
            if answer is None or answer.strip().lower() != "y":
                self.out("Stopped; nothing changed.")
                return 1 if answer is None else 0
        status = 0
        try:
            metadata_apis = set()
            if self._requested_secrets():
                metadata_apis.add(SECRET_SERVICE)
            if self.options.public_tls or self._roles():
                metadata_apis.add("iam.googleapis.com")
            if self.options.dns_zone_domain:
                metadata_apis.add(DNS_SERVICE)
            if self.options.qualification:
                metadata_apis.add("artifactregistry.googleapis.com")
            if metadata_apis.intersection(survey.apis):
                # Disabled APIs can hide existing persistent resources. Resolve metadata
                # after the approved enablement and before any creation or policy write.
                self._enable_apis(survey)
                survey = self.survey()
                if metadata_apis.intersection(survey.apis):
                    raise SetupError("Resource metadata APIs are not active yet; rerun setup.")
                self.show(survey)
                if (
                    not self.options.yes
                    and (self.ask("Apply the verified setup changes? [y/N] ") or "").strip().lower()
                    != "y"
                ):
                    self.out("Stopped after API enablement.")
                    return 1
            self.prepare(survey)
            if self.options.budget is not None:
                self.spend_limit(survey)
            if self._environments():
                self.federation(survey)
            if self.options.deployment is not None:
                self.deployment(survey)
            if self.options.qualification:
                self.qualification(survey)
            if self.options.encrypt_to is not None:
                self.encrypted_key(survey)
            self.show_access()
        except (SetupError, OSError) as error:
            self.out(str(error))
            status = 1
        self.out("")
        if self.options.budget is None:
            self.out("No spend limit was requested.")
        elif not self.limit_checked:
            self.out("The spend limit was not checked; the command can be run again.")
            status = 1
        elif self.budget_ok and self.deployed:
            self.out(f"The spend limit of {self.options.budget} USD per month is active.")
        else:
            self.out("The spend limit is NOT active; the command can be run again.")
            status = 1
        if self.options.deployment is not None:
            if self.deployment_ready:
                self.out(
                    f"The deployment function for the environment {self.options.deployment} "
                    "is deployed."
                )
            else:
                self.out("The deployment function is NOT deployed; the command can be run again.")
                status = 1
        if self.options.qualification:
            if self.qualification_ready:
                self.out(f"The environment {QUALIFICATION_ENVIRONMENT} can sign in to the project.")
            else:
                self.out(
                    f"The environment {QUALIFICATION_ENVIRONMENT} can NOT sign in to the project; "
                    "the command can be run again."
                )
                status = 1
        return status


# Cost check.


@dataclass(frozen=True)
class Item:
    """One resource with its estimated cost per hour, or None when not estimated.

    An item that is not counted only describes resources that other items price, such as
    a node pool, whose nodes are listed as VMs.
    """

    description: str
    hourly: float | None
    counted: bool = True


def _in_region(location: str) -> bool:
    return location == REGION or location.startswith(f"{REGION}-")


def timestamp(text: object) -> datetime | None:
    """Return the time of an RFC 3339 timestamp of a Google API, or None without one."""
    found = re.fullmatch(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.\d+)?Z", str(text or ""))
    return datetime.fromisoformat(found[1]).replace(tzinfo=UTC) if found else None


def _cron_field(field: str, low: int, high: int) -> set[int] | None:
    """Return the values of one cron field of numbers, lists, ranges and steps."""
    values: set[int] = set()
    for part in field.split(","):
        found = re.fullmatch(r"(\*|\d+(?:-\d+)?)(?:/(\d+))?", part)
        if found is None:
            return None
        first, _, last = found[1].partition("-")
        start = low if first == "*" else int(first)
        # A single number with a step runs to the end of the field.
        end = high if first == "*" or (found[2] and not last) else int(last or first)
        step = int(found[2] or 1)
        if step < 1 or start < low or end > high or start > end:
            return None
        values.update(range(start, end + 1, step))
    return values


def scheduled_times(schedule: str, since: datetime, until: datetime, limit: int = 2) -> int | None:
    """Count the times of a cron schedule after ``since`` up to ``until``, at most ``limit``.

    The schedule has five fields in UTC, as Backup for GKE takes it. A day matches when
    the day of the month and the day of the week both match, or either of them when both
    are restricted. Return None for a schedule that is not of numbers, lists, ranges and
    steps.
    """
    fields = schedule.split()
    bounds = ((0, 59), (0, 23), (1, 31), (1, 12), (0, 7))
    if len(fields) != len(bounds):
        return None
    parsed = [
        _cron_field(field, low, high) for field, (low, high) in zip(fields, bounds, strict=True)
    ]
    if any(values is None for values in parsed):
        return None
    minutes, hours, days, months, weekdays = (values or set() for values in parsed)
    restricted = fields[2] != "*" and fields[4] != "*"
    count = 0
    moment = since.replace(second=0, microsecond=0) + timedelta(minutes=1)
    while moment <= until and count < limit:
        # Python counts Monday as 0 and cron counts Sunday as 0 and as 7.
        weekday = (moment.weekday() + 1) % 7
        in_month = moment.day in days
        in_week = weekday in weekdays or (weekday == 0 and 7 in weekdays)
        day = (in_month or in_week) if restricted else (in_month and in_week)
        if not (moment.month in months and day):
            moment = (moment + timedelta(days=1)).replace(hour=0, minute=0)
        elif moment.hour not in hours:
            moment = (moment + timedelta(hours=1)).replace(minute=0)
        else:
            count += moment.minute in minutes
            moment += timedelta(minutes=1)
    return count


def plan_state(plan: dict[str, Any], now: datetime) -> list[str]:
    """Describe a backup plan: its state, schedule and backups, and what needs attention."""
    name = _basename(str(plan.get("name", "")))
    schedule = plan.get("backupSchedule") or {}
    cron = str(schedule.get("cronSchedule") or "")
    backups = plan.get("backups") or []
    last = timestamp(plan.get("lastSuccessfulBackupTime"))
    lines = [
        f"Backup plan {name}: state {plan.get('state', 'unknown')}, "
        f"schedule {cron or 'none'}, {len(backups)} backup{'s' if len(backups) != 1 else ''}, "
        f"last successful backup {last.isoformat() if last else 'none'}."
    ]
    if plan.get("stateReason"):
        lines.append(f"  State reason: {plan['stateReason']}")
    # The newest backups by name, as a restore takes them.
    newest = sorted(backups, key=lambda backup: str(backup.get("createTime", "")), reverse=True)
    for backup in newest[:3]:
        lines.append(
            f"  {_basename(str(backup.get('name', '')))}: {backup.get('state', 'unknown')}, "
            f"completed {backup.get('completeTime', 'not yet')}"
        )
    if plan.get("deactivated"):
        lines.append("  WARNING: the plan is deactivated and takes no backup.")
    elif schedule.get("paused"):
        lines.append("  WARNING: the schedule is paused, so no scheduled backup is taken.")
    elif cron:
        # A plan without a successful backup counts from its creation.
        since = last or timestamp(plan.get("createTime"))
        missed = None if since is None else scheduled_times(cron, since, now)
        if missed is None:
            lines.append("  The schedule could not be compared with the last successful backup.")
        elif missed >= 2:
            lines.append(
                "  WARNING: no backup succeeded since the last two scheduled times; see the "
                "plan's backups and their state reasons."
            )
    return lines


def estimate(
    clusters: list[dict[str, Any]],
    instances: list[dict[str, Any]],
    disks: list[dict[str, Any]],
    addresses: list[dict[str, Any]],
    rules: list[dict[str, Any]],
    plans: Iterable[dict[str, Any]] = (),
) -> list[Item]:
    """Return each resource with its estimated cost per hour from the price table."""
    items: list[Item] = []
    nodes: dict[tuple[str, str], int] = {}
    for instance in instances:
        labels = instance.get("labels", {})
        if instance.get("status") == "RUNNING" and "goog-k8s-node-pool-name" in labels:
            key = (labels.get("goog-k8s-cluster-name", ""), labels["goog-k8s-node-pool-name"])
            nodes[key] = nodes.get(key, 0) + 1
    for cluster in clusters:
        name = cluster.get("name", "")
        items.append(Item(f"Cluster {name} ({cluster.get('location', '')}), fee", CLUSTER_FEE))
        for pool in cluster.get("nodePools", []):
            config = pool.get("config", {})
            machine = config.get("machineType", "")
            if config.get("spot") or config.get("preemptible"):
                machine += " spot"
            scaling = pool.get("autoscaling", {})
            bounds = ""
            if scaling.get("enabled"):
                bounds = (
                    f", autoscaled {scaling.get('minNodeCount', 0)} "
                    f"to {scaling.get('maxNodeCount', 0)}"
                )
            count = nodes.get((name, pool.get("name", "")), 0)
            items.append(
                Item(
                    f"  Node pool {pool.get('name', '')}: {machine}, "
                    f"{count} node{'s' if count != 1 else ''} running{bounds}",
                    None,
                    counted=False,
                )
            )
    for instance in instances:
        machine = _basename(instance.get("machineType", ""))
        zone = _basename(instance.get("zone", ""))
        scheduling = instance.get("scheduling", {})
        spot = scheduling.get("provisioningModel") == "SPOT" or bool(scheduling.get("preemptible"))
        running = instance.get("status") == "RUNNING"
        kind = f"{machine}{' spot' if spot else ''}"
        state = "running" if running else str(instance.get("status", "")).lower()
        # A VM that does not run costs nothing for its machine; its disks are listed below.
        hourly: float | None = 0.0
        if running:
            hourly = MACHINE_PRICES.get((machine, spot)) if _in_region(zone) else None
        items.append(Item(f"VM {instance.get('name', '')} ({zone}, {kind}, {state})", hourly))
    for disk in disks:
        kind = _basename(disk.get("type", ""))
        location = _basename(disk.get("zone", "") or disk.get("region", ""))
        size = float(disk.get("sizeGb", 0))
        per_gb = DISK_PRICES_PER_GB_MONTH.get(kind) if _in_region(location) else None
        # Regional disks are replicated and priced differently.
        hourly = None if per_gb is None or disk.get("region") else size * per_gb / HOURS_PER_MONTH
        items.append(Item(f"Disk {disk.get('name', '')} ({location}, {kind}, {size:g} GB)", hourly))
    for address in addresses:
        external = address.get("addressType", "EXTERNAL") == "EXTERNAL"
        in_use = address.get("status") == "IN_USE"
        price = (ADDRESS_IN_USE if in_use else ADDRESS_RESERVED) if external else None
        state = "in use" if in_use else "reserved, not in use"
        items.append(
            Item(
                f"Address {address.get('name', '')} ({address.get('address', '')}, {state})", price
            )
        )
    priced = 0
    for rule in rules:
        region = _basename(rule.get("region", "")) or "global"
        price = None
        if region in (REGION, "global"):
            price = FORWARDING_RULE_FIRST_FIVE if priced < 5 else FORWARDING_RULE_ADDITIONAL
            priced += 1
        items.append(Item(f"Forwarding rule {rule.get('name', '')} ({region})", price))
    for plan in plans:
        name = _basename(str(plan.get("name", "")))
        location = str(plan.get("name", "")).split("/locations/")[-1].split("/")[0]
        # The fee counts the namespaces of the plan's latest backup; a deactivated plan
        # is not charged.
        namespaces = int(plan.get("protectedNamespaceCount") or 0)
        fee = None if not _in_region(location) else 0.0
        if fee is not None and not plan.get("deactivated"):
            fee = namespaces * BACKUP_NAMESPACE_PER_MONTH / HOURS_PER_MONTH
        items.append(
            Item(
                f"Backup plan {name} ({location}, {namespaces} "
                f"namespace{'s' if namespaces != 1 else ''} in its latest backup)",
                fee,
            )
        )
        backups = plan.get("backups") or []
        stored = sum(int(backup.get("sizeBytes") or 0) for backup in backups) / 2**30
        storage = None if fee is None else stored * BACKUP_STORAGE_PER_GB_MONTH / HOURS_PER_MONTH
        items.append(
            Item(
                f"  {len(backups)} backup{'s' if len(backups) != 1 else ''} of {name}, "
                f"{stored:.2f} GiB stored",
                storage,
            )
        )
    return items


def latest_cost(gcloud: Gcloud, project: str) -> str | None:
    """Return the latest cost line of the spend limit function with its time, if readable."""
    log_filter = (
        f'resource.type="cloud_run_revision" AND resource.labels.service_name="{LIMIT}" '
        'AND textPayload:"Cost "'
    )
    result = gcloud.call(
        "logging",
        "read",
        log_filter,
        f"--project={project}",
        "--limit=1",
        "--freshness=31d",
        "--format=json",
    )
    if result.returncode != 0:
        return None
    try:
        entries = json.loads(result.stdout or "[]")
    except ValueError:
        return None
    for entry in entries:
        text = str(entry.get("textPayload", "")).strip()
        if _COST_LINE.fullmatch(text):
            return f"{entry.get('timestamp', '')}: {text}"
    return None


@dataclass(frozen=True)
class Inventory:
    """The billable resources of a project, as gcloud lists them."""

    clusters: list[dict[str, Any]]
    instances: list[dict[str, Any]]
    disks: list[dict[str, Any]]
    addresses: list[dict[str, Any]]
    rules: list[dict[str, Any]]
    # The backup plans of Backup for GKE in every location, each with its "backups".
    plans: list[dict[str, Any]] = field(default_factory=list)


def backup_plans(project: str, api: Api) -> list[dict[str, Any]]:
    """List the backup plans of a project in every location, each with its backups."""
    try:
        plans = _list_all(
            api, f"{BACKUP_API}/projects/{project}/locations/-/backupPlans", "backupPlans"
        )
        for plan in plans:
            plan["backups"] = _list_all(api, f"{BACKUP_API}/{plan['name']}/backups", "backups")
    except SetupError as error:
        raise SetupError(
            f"{error}\nThe backup plans of Backup for GKE could not be listed, so nothing shows "
            f"whether one is left. gke_project.py setup grants {OPERATOR} {BACKUP_VIEWER}, "
            "which lists them."
        ) from None
    return plans


def inventory(project: str, gcloud: Gcloud, api: Api) -> Inventory:
    """List the billable resources of a project: compute, addresses and backups."""
    enabled = set(
        gcloud.output(
            "services", "list", "--enabled", f"--project={project}", "--format=value(config.name)"
        ).split()
    )
    clusters: list[dict[str, Any]] = []
    if "container.googleapis.com" in enabled:
        clusters = gcloud.json("container", "clusters", "list", f"--project={project}") or []
    listed: dict[str, list[dict[str, Any]]] = {}
    for kind in ("instances", "disks", "addresses", "forwarding-rules"):
        found: list[dict[str, Any]] = []
        if "compute.googleapis.com" in enabled:
            found = gcloud.json("compute", kind, "list", f"--project={project}") or []
        listed[kind] = found
    # Without the API, the project holds no backup plan.
    plans = backup_plans(project, api) if BACKUP_SERVICE in enabled else []
    return Inventory(
        clusters,
        listed["instances"],
        listed["disks"],
        listed["addresses"],
        listed["forwarding-rules"],
        plans,
    )


def cost(
    project: str,
    gcloud: Gcloud,
    api: Api,
    out: Callable[[str], None] = print,
    found: Inventory | None = None,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> int:
    """Print the project's resources with their estimated cost; change nothing."""
    if found is None:
        found = inventory(project, gcloud, api)
    items = estimate(
        found.clusters, found.instances, found.disks, found.addresses, found.rules, found.plans
    )
    out(f"Resources in {project} with their estimated cost in USD per hour:")
    report(items, out)
    for plan in found.plans:
        for described in plan_state(plan, now()):
            out(described)
    line = latest_cost(gcloud, project)
    out(
        f"Spend limit function, {line}"
        if line
        else "No cost line of the spend limit function was readable."
    )
    return 0


def report(items: list[Item], out: Callable[[str], None] = print) -> float:
    """Print resources with their estimated cost and the total; return the hourly total."""
    if not items:
        out("  none")
    for item in items:
        if not item.counted:
            out(item.description)
            continue
        price = "not estimated" if item.hourly is None else f"{item.hourly:.4f}"
        out(f"{item.description:<72} {price:>13}")
    total = sum(item.hourly or 0.0 for item in items if item.counted)
    missing = sum(1 for item in items if item.counted and item.hourly is None)
    out(f"Total: {total:.4f} USD per hour, {total * 24 * 30:.2f} USD per 30 days.")
    if missing:
        out(f"Not estimated and not included: {missing} resource{'s' if missing != 1 else ''}.")
    out(
        f"These figures are estimates from {REGION} list prices, without discounts, credits, "
        "the GKE free tier, network traffic and taxes."
    )
    return total


def ask(prompt: str) -> str | None:
    """Ask a question on the terminal; return None when there is no input."""
    try:
        return input(prompt)
    except EOFError:
        return None


def project_id(value: str) -> str:
    """Return a Google Cloud project ID, or fail the argument."""
    if not _PROJECT.fullmatch(value):
        raise argparse.ArgumentTypeError(f"{value!r} is not a project ID")
    return value


def _dns_zone(value: str) -> str:
    if not _ZONE.fullmatch(value):
        raise argparse.ArgumentTypeError(f"{value!r} is not a Cloud DNS zone name")
    return value


def _dns_domain(value: str) -> str:
    value = value.removesuffix(".").lower()
    if (
        len(value) > 253
        or "." not in value
        or not all(
            re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label)
            for label in value.split(".")
        )
    ):
        raise argparse.ArgumentTypeError("expected a public DNS hostname")
    return value


def _secret_name(value: str) -> str:
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,255}", value) or value == TLS_SECRET:
        raise argparse.ArgumentTypeError("expected a separate Secret Manager client secret name")
    return value


def _budget(value: str) -> int:
    if not value.isdigit() or int(value) <= 0:
        raise argparse.ArgumentTypeError("the budget is a positive whole number of USD")
    return int(value)


def parse(argv: Iterable[str] | None = None) -> argparse.Namespace:
    """Parse the command line."""
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    setup = commands.add_parser("setup", help=Setup.run.__doc__)
    setup.add_argument("--project", required=True, type=project_id)
    budget = setup.add_mutually_exclusive_group()
    budget.add_argument(
        "--budget", type=_budget, default=1000, help="monthly spend limit in USD (default 1000)"
    )
    budget.add_argument("--no-budget", action="store_true", help="set up no budget or limit")
    setup.add_argument("--alert-email", help="address of the alert emails (default: you)")
    setup.add_argument(
        "--dns-zone",
        type=_dns_zone,
        help="Cloud DNS managed zone of the platform's records, administered by the operator",
    )
    setup.add_argument(
        "--dns-zone-domain",
        type=_dns_domain,
        help="public DNS domain, to create or check the managed zone",
    )
    setup.add_argument(
        "--dns-name", type=_dns_domain, help="console hostname, under the managed zone"
    )
    setup.add_argument(
        "--public-tls",
        action="store_true",
        help="prepare persistent public TLS storage and scoped operator access",
    )
    setup.add_argument(
        "--provider-client-secret",
        type=_secret_name,
        help="prepare the named Secret Manager container for the provider credential",
    )
    setup.add_argument(
        "--deployment",
        choices=sorted(DEPLOYMENT_ENVIRONMENTS),
        metavar="ENVIRONMENT",
        help="prepare deployments from the GitHub environment of this name: "
        + ", ".join(sorted(DEPLOYMENT_ENVIRONMENTS)),
    )
    setup.add_argument(
        "--qualification",
        action="store_true",
        help="prepare the GKE qualification from the GitHub environment "
        + QUALIFICATION_ENVIRONMENT,
    )
    setup.add_argument(
        "--encrypt-to",
        type=Path,
        metavar="CERTIFICATE",
        help="create one key, encrypted to this PEM certificate, instead of impersonation",
    )
    setup.add_argument("--output", type=Path, default=OUTPUT, help="encrypted key file")
    setup.add_argument(
        "--new-key", action="store_true", help="replace the existing keys with a new one"
    )
    backups = setup.add_mutually_exclusive_group()
    backups.add_argument(
        "--backup",
        dest="backup",
        action="store_true",
        default=None,
        help="let the operator manage Backup for GKE, for a deployment with backups",
    )
    backups.add_argument(
        "--no-backup",
        dest="backup",
        action="store_false",
        help="remove the operator's backup management role explicitly",
    )
    setup.add_argument(
        "--github-variable-dir",
        type=Path,
        help="write nonsecret GitHub environment variable files to this existing directory",
    )
    setup.add_argument("--yes", action="store_true", help="do not ask for confirmation")
    checked = commands.add_parser("cost", help=cost.__doc__)
    checked.add_argument("--project", required=True, type=project_id)
    arguments = parser.parse_args(None if argv is None else list(argv))
    if (
        arguments.command == "setup"
        and arguments.encrypt_to is None
        and (arguments.new_key or arguments.output != OUTPUT)
    ):
        parser.error("--new-key and --output apply only with --encrypt-to")
    if (
        arguments.command == "setup"
        and (arguments.dns_zone_domain or arguments.dns_name or arguments.public_tls)
        and not arguments.dns_zone
    ):
        parser.error("--dns-zone-domain, --dns-name and --public-tls require --dns-zone")
    return arguments


def main(argv: Iterable[str] | None = None) -> int:
    """Run the command named on the command line."""
    arguments = parse(argv)
    # Progress lines appear at once also when the output is piped.
    if isinstance(sys.stdout, io.TextIOWrapper):
        sys.stdout.reconfigure(line_buffering=True)
    gcloud = Gcloud(run_command)
    try:
        api = google_api(arguments.project, gcloud)
        if arguments.command == "cost":
            return cost(arguments.project, gcloud, api)
        options = Options(
            project=arguments.project,
            budget=None if arguments.no_budget else arguments.budget,
            alert_email=arguments.alert_email,
            dns_zone=arguments.dns_zone,
            dns_zone_domain=arguments.dns_zone_domain,
            dns_name=arguments.dns_name,
            public_tls=arguments.public_tls,
            provider_client_secret=arguments.provider_client_secret,
            github_variable_dir=arguments.github_variable_dir,
            backup=arguments.backup,
            deployment=arguments.deployment,
            qualification=arguments.qualification,
            encrypt_to=arguments.encrypt_to,
            output=arguments.output,
            new_key=arguments.new_key,
            yes=arguments.yes,
        )
        return Setup(options, gcloud, api, ask).run()
    except SetupError as error:
        print(f"gke_project: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
