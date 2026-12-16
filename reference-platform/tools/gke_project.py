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
reaches the budget. It shows the signed-in account, the project and what will change, and
asks before it changes anything. A repeated run changes only what is missing or differs.
The last line states whether the spend limit is active.

``cost`` lists the clusters, VMs, disks, addresses and forwarding rules of a project with
an estimated cost per hour from list prices, and the latest cost that the spend limit
function received. It changes nothing.

Both commands call ``gcloud`` as the signed-in account. The budget and the alert email
channel use their REST APIs directly, because gcloud does not offer the project-scoped
budget requests that work without a role on the billing account. The access token for
those requests goes only into the request header.

Usage: gke_project.py setup --project ID [--budget USD | --no-budget] [--alert-email ADDRESS]
           [--encrypt-to CERTIFICATE [--output FILE] [--new-key]] [--owner] [--yes]
       gke_project.py cost --project ID
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
FUNCTION_SOURCE = ROOT / "reference-platform/infrastructure/gke/spend-limit"
FUNCTION_FILES = ("main.py", "requirements.txt")
REGION = "us-central1"
OPERATOR = "heartwood-operator"
LIMIT = "heartwood-spend-limit"
SOURCE_LABEL = "heartwood-source"
OUTPUT = Path("heartwood-gke-credentials.pem")
TOKEN_CREATOR = "roles/iam.serviceAccountTokenCreator"
OPERATOR_ROLES = (
    "roles/container.admin",
    "roles/compute.admin",
    "roles/iam.serviceAccountAdmin",
    "roles/iam.serviceAccountUser",
    "roles/resourcemanager.projectIamAdmin",
    "roles/serviceusage.serviceUsageAdmin",
    "roles/logging.viewer",
    "roles/dns.admin",
    "roles/storage.admin",
)
# Lets the operator publish a test notification to rehearse the limit.
OPERATOR_LIMIT_ROLE = "roles/pubsub.publisher"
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
# Connecting the budget to the topic and deploying the function's service set access
# policies, which Owner may do and Editor may not.
CALLER_LIMIT_ROLES = ("roles/pubsub.admin", "roles/run.admin")
# The service account binding for impersonation needs iam.serviceAccounts.setIamPolicy.
CALLER_IMPERSONATION_ROLES = ("roles/iam.serviceAccountAdmin", "roles/iam.securityAdmin")
THRESHOLDS = (0.25, 0.5, 0.8, 1.0)
_PROJECT = re.compile(r"[a-z][a-z0-9-]{4,28}[a-z0-9]")
_COST_LINE = re.compile(r"Cost [0-9.eE+-]+, budget [0-9.eE+-]+\.")

# List prices in USD for us-central1, read from the Google Cloud pricing pages in December
# 2026. Spot prices change up to once a day. Resources that are not in this table are
# reported as not estimated.
MACHINE_PRICES = {
    ("e2-standard-4", False): 0.134012,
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


class SetupError(Exception):
    """A command or request failed, or the project is not ready for the setup."""


@dataclass(frozen=True)
class Result:
    """Outcome of one command."""

    returncode: int
    stdout: str
    stderr: str


Runner = Callable[[list[str]], Result]
# Calls a Google REST API: method, URL and JSON body; returns the parsed JSON answer.
Api = Callable[[str, str, dict[str, Any] | None], Any]


def run_command(arguments: list[str]) -> Result:
    """Run a command and capture its output; a command that would ask a question fails."""
    completed = subprocess.run(
        arguments, stdin=subprocess.DEVNULL, capture_output=True, text=True, check=False
    )
    return Result(completed.returncode, completed.stdout, completed.stderr)


class Gcloud:
    """Runs gcloud and other commands through a runner."""

    def __init__(self, run: Runner, sleep: Callable[[float], None] = time.sleep) -> None:
        """Use a runner for every command and a sleep function between retries."""
        self.run = run
        self.sleep = sleep

    def call(self, *arguments: str) -> Result:
        """Run gcloud and return the result, whether it succeeded or not."""
        return self.run(["gcloud", *arguments])

    def output(self, *arguments: str) -> str:
        """Run gcloud and return its standard output; fail with its error output."""
        result = self.call(*arguments)
        if result.returncode != 0:
            raise SetupError(f"gcloud {' '.join(arguments[:3])} failed: {result.stderr.strip()}")
        return result.stdout

    def json(self, *arguments: str) -> Any:  # noqa: ANN401
        """Run gcloud with JSON output and return the parsed answer."""
        return json.loads(self.output(*arguments, "--format=json") or "null")

    def succeeds(self, *arguments: str) -> bool:
        """Return whether a gcloud command succeeds."""
        return self.call(*arguments).returncode == 0

    def retry(self, attempts: int, pause: float, *arguments: str) -> None:
        """Run gcloud until it succeeds, pausing between attempts."""
        for attempt in range(attempts):
            if attempt:
                self.sleep(pause)
            result = self.call(*arguments)
            if result.returncode == 0:
                return
        raise SetupError(f"gcloud {' '.join(arguments[:3])} failed: {result.stderr.strip()}")


def google_api(
    project: str,
    gcloud: Gcloud,
    opener: Callable[..., Any] = urllib.request.urlopen,
) -> Api:
    """Return a REST caller that sends the signed-in account's token in the header only."""

    def call(method: str, url: str, body: dict[str, Any] | None = None) -> Any:  # noqa: ANN401
        token = gcloud.output("auth", "print-access-token").strip()
        headers = {"Authorization": f"Bearer {token}", "x-goog-user-project": project}
        data = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(body).encode()
        request = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with opener(request, timeout=60) as response:
                return json.loads(response.read() or b"null")
        except urllib.error.HTTPError as error:
            answer = error.read().decode(errors="replace")[:2000]
            raise SetupError(f"{method} {url} answered {error.code}: {answer}") from None
        except urllib.error.URLError as error:
            raise SetupError(f"{method} {url} failed: {error.reason}") from None

    return call


def _list_all(api: Api, url: str, key: str) -> list[dict[str, Any]]:
    """Return every item of a paged list answer."""
    items: list[dict[str, Any]] = []
    token = ""
    while True:
        separator = "&" if "?" in url else "?"
        page = api("GET", f"{url}{separator}pageToken={token}" if token else url, None) or {}
        items.extend(page.get(key, []))
        token = page.get("nextPageToken", "")
        if not token:
            return items


def _basename(url: str) -> str:
    return url.rsplit("/", 1)[-1]


def _members(policy: dict[str, Any], role: str) -> set[str]:
    """Return the members that hold a role without a condition."""
    return {
        member
        for binding in policy.get("bindings", [])
        if binding.get("role") == role and not binding.get("condition")
        for member in binding.get("members", [])
    }


def _roles_of(policy: dict[str, Any], member: str) -> list[str]:
    return sorted(
        binding["role"]
        for binding in policy.get("bindings", [])
        if member in binding.get("members", []) and not binding.get("condition")
    )


def _account_email(name: str, project: str) -> str:
    return f"{name}@{project}.iam.gserviceaccount.com"


def _member(account: str) -> str:
    kind = "serviceAccount" if account.endswith(".gserviceaccount.com") else "user"
    return f"{kind}:{account}"


@dataclass(frozen=True)
class Options:
    """What the setup was asked to do."""

    project: str
    budget: int | None = 1000
    alert_email: str | None = None
    encrypt_to: Path | None = None
    output: Path = OUTPUT
    new_key: bool = False
    owner: bool = False
    yes: bool = False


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
    operator_exists: bool
    operator_policy: dict[str, Any]
    bucket: dict[str, Any] | None
    keys: list[str]
    apis: list[str] = field(default_factory=list)
    operator_roles: list[str] = field(default_factory=list)
    caller_roles_to_grant: list[str] = field(default_factory=list)
    impersonation: bool = False


def _function_hash(arguments: list[str]) -> str:
    """Return a label value that identifies the function source and its deployment."""
    digest = hashlib.sha256()
    for name in FUNCTION_FILES:
        digest.update(name.encode() + b"\0" + (FUNCTION_SOURCE / name).read_bytes() + b"\0")
    digest.update("\0".join(arguments).encode())
    # Label values have at most 63 characters.
    return digest.hexdigest()[:32]


def _deploy_arguments(project: str, source: Path) -> list[str]:
    limit_email = _account_email(LIMIT, project)
    build_email = _account_email(f"{LIMIT}-build", project)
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
        "--max-instances=1",
        "--no-allow-unauthenticated",
        f"--set-env-vars=LIMIT_PROJECT={project}",
        f"--service-account={limit_email}",
        f"--trigger-service-account={limit_email}",
        f"--build-service-account=projects/{project}/serviceAccounts/{build_email}",
        "--quiet",
    ]


def budget_body(project: str, amount: int, channel: str) -> dict[str, Any]:
    """Return the budget: a monthly amount for the project, with alerts and the topic."""
    rule: dict[str, Any] = {
        "pubsubTopic": f"projects/{project}/topics/{LIMIT}",
        "schemaVersion": "1.0",
        "disableDefaultIamRecipients": True,
    }
    if channel:
        rule["monitoringNotificationChannels"] = [channel]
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
        ask: Callable[[str], str],
        out: Callable[[str], None] = print,
    ) -> None:
        """Bind the options to the command runner, the REST caller and the prompt."""
        self.options = options
        self.gcloud = gcloud
        self.api = api
        self.ask = ask
        self.out = out
        self.project = options.project
        self.operator = _account_email(OPERATOR, options.project)
        self.bucket = f"gs://{options.project}-heartwood-state"
        self.budget_ok = False
        self.deployed = False

    # Survey, before any change.

    def survey(self) -> Survey:
        """Read the project and decide what will change."""
        gcloud, project, options = self.gcloud, self.project, self.options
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
        policy_result = gcloud.call("projects", "get-iam-policy", project, "--format=json")
        policy = json.loads(policy_result.stdout) if policy_result.returncode == 0 else {}
        member = _member(account)
        caller_roles = _roles_of(policy, member) if policy_result.returncode == 0 else None
        operator_exists = gcloud.succeeds(
            "iam", "service-accounts", "describe", self.operator, f"--project={project}"
        )
        operator_policy: dict[str, Any] = {}
        if operator_exists:
            result = gcloud.call(
                "iam",
                "service-accounts",
                "get-iam-policy",
                self.operator,
                f"--project={project}",
                "--format=json",
            )
            operator_policy = json.loads(result.stdout) if result.returncode == 0 else {}
        bucket_result = gcloud.call(
            "storage", "buckets", "describe", self.bucket, f"--project={project}", "--format=json"
        )
        bucket = json.loads(bucket_result.stdout) if bucket_result.returncode == 0 else None
        keys: list[str] = []
        if options.encrypt_to is not None and operator_exists:
            keys = gcloud.output(
                "iam",
                "service-accounts",
                "keys",
                "list",
                f"--iam-account={self.operator}",
                f"--project={project}",
                "--managed-by=user",
                "--format=value(name.basename())",
            ).split()
        survey = Survey(
            account=account,
            member=member,
            name=described.get("name", ""),
            number=str(described.get("projectNumber", "")),
            billing=billing_account,
            enabled=enabled,
            policy=policy,
            caller_roles=caller_roles,
            instances=instances,
            clusters=clusters,
            operator_exists=operator_exists,
            operator_policy=operator_policy,
            bucket=bucket,
            keys=keys,
        )
        self._plan(survey)
        return survey

    def _plan(self, survey: Survey) -> None:
        options = self.options
        limit = options.budget is not None
        wanted = [*BASE_APIS, *(LIMIT_APIS if limit else ())]
        survey.apis = [api for api in wanted if api not in survey.enabled]
        roles = ["roles/owner"] if options.owner else list(OPERATOR_ROLES)
        if limit:
            roles.append(OPERATOR_LIMIT_ROLE)
        member = f"serviceAccount:{self.operator}"
        survey.operator_roles = [
            role for role in roles if member not in _members(survey.policy, role)
        ]
        survey.impersonation = options.encrypt_to is None and survey.member not in _members(
            survey.operator_policy, TOKEN_CREATOR
        )
        held = set(survey.caller_roles or [])
        if "roles/owner" not in held:
            needed = list(CALLER_LIMIT_ROLES) if limit else []
            if survey.impersonation and not held.intersection(CALLER_IMPERSONATION_ROLES):
                needed.append(CALLER_IMPERSONATION_ROLES[0])
            survey.caller_roles_to_grant = [role for role in needed if role not in held]

    def show(self, survey: Survey) -> None:
        """Print the project and what the setup will change."""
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
        out("Changes:")
        changes = []
        if survey.apis:
            changes.append(f"enable {' '.join(survey.apis)}")
        if not survey.operator_exists:
            changes.append(f"create the service account {self.operator}")
        if survey.operator_roles:
            changes.append(f"grant {' '.join(survey.operator_roles)} to {self.operator}")
        if survey.caller_roles_to_grant:
            granted = " ".join(survey.caller_roles_to_grant)
            changes.append(f"grant {granted} to {survey.account} on the project")
        if survey.impersonation:
            changes.append(f"let {survey.account} act as {self.operator} ({TOKEN_CREATOR})")
        if survey.bucket is None:
            changes.append(f"create the state bucket {self.bucket} in {REGION}")
        elif _bucket_updates(survey.bucket):
            changes.append(f"update {self.bucket}: {' '.join(_bucket_updates(survey.bucket))}")
        if options.encrypt_to is not None:
            if survey.keys and not options.new_key:
                changes.append("keep the existing service account key; write no key file")
            else:
                replaced = " and delete the existing keys" if survey.keys else ""
                changes.append(
                    f"create a service account key, encrypted to {options.encrypt_to}, "
                    f"in {options.output}{replaced}"
                )
        if options.budget is not None:
            changes.append(
                "create or update the budget, the alert channel and the spend limit function "
                "where they are missing or differ"
            )
        for change in changes or ["none"]:
            out(f"  - {change}")

    # Steps, after the confirmation.

    def _grant(self, member: str, role: str) -> None:
        # A new service account can take a moment to become visible to IAM.
        self.gcloud.retry(
            6,
            10,
            "projects",
            "add-iam-policy-binding",
            self.project,
            f"--member={member}",
            f"--role={role}",
            "--condition=None",
        )
        self.out(f"Granted {role} to {member}.")

    def _ensure_account(self, name: str, display: str) -> None:
        email = _account_email(name, self.project)
        if not self.gcloud.succeeds(
            "iam", "service-accounts", "describe", email, f"--project={self.project}"
        ):
            self.gcloud.output(
                "iam",
                "service-accounts",
                "create",
                name,
                f"--project={self.project}",
                f"--display-name={display}",
            )
            self.out(f"Created the service account {email}.")

    def prepare(self, survey: Survey) -> None:
        """Enable the APIs, create the operator, grant its roles and create the bucket."""
        if survey.apis:
            self.gcloud.output("services", "enable", f"--project={self.project}", *survey.apis)
            self.out(f"Enabled {' '.join(survey.apis)}.")
        self._ensure_account(OPERATOR, "Heartwood GKE test operator")
        for role in survey.operator_roles:
            self._grant(f"serviceAccount:{self.operator}", role)
        for role in survey.caller_roles_to_grant:
            self._grant(survey.member, role)
        if survey.impersonation:
            # IAM can take a minute to apply a new grant to the caller.
            self.gcloud.retry(
                6,
                10,
                "iam",
                "service-accounts",
                "add-iam-policy-binding",
                self.operator,
                f"--project={self.project}",
                f"--member={survey.member}",
                f"--role={TOKEN_CREATOR}",
            )
            self.out(f"Granted {TOKEN_CREATOR} on {self.operator} to {survey.member}.")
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
        if not gcloud.succeeds("pubsub", "topics", "describe", LIMIT, f"--project={project}"):
            gcloud.output("pubsub", "topics", "create", LIMIT, f"--project={project}")
            self.out(f"Created the topic {LIMIT}.")
        email = self.options.alert_email or survey.account
        try:
            channel = self._alert_channel(email)
            self.out(f"Alert emails go to {email}.")
        except SetupError as error:
            channel = ""
            self.out(f"{error}\nThe email channel could not be set up; the budget sends no emails.")
        failure: SetupError | None = None
        for attempt in range(4):
            if attempt:
                self.out("The budget was not accepted yet; trying again in 30 seconds.")
                gcloud.sleep(30)
            try:
                self._set_budget(survey.billing, amount, channel)
                self.budget_ok = True
                break
            except SetupError as error:
                failure = error
        if not self.budget_ok:
            self.out(f"{failure}\nThe budget could not be set up; continuing with the rest.")
        self._deploy_function(survey)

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

    def _set_budget(self, billing: str, amount: int, channel: str) -> None:
        """Create the budget, or update the one of the same name; leave other budgets."""
        url = f"https://billingbudgets.googleapis.com/v1/billingAccounts/{billing}/budgets"
        body = budget_body(self.project, amount, channel)
        listed = _list_all(self.api, f"{url}?scope=projects/{self.project}", "budgets")
        existing = next(
            (item for item in listed if item.get("displayName") == body["displayName"]), None
        )
        name = body["displayName"]
        if existing is None:
            self.api("POST", url, body)
            self.out(f'Created the budget "{name}" of {amount} USD.')
        elif _budget_fields(existing) != _budget_fields(body):
            mask = "amount,thresholdRules,notificationsRule"
            self.api(
                "PATCH",
                f"https://billingbudgets.googleapis.com/v1/{existing['name']}?updateMask={mask}",
                body,
            )
            self.out(f'Updated the budget "{name}" to {amount} USD.')
        else:
            self.out(f'The budget "{name}" of {amount} USD is current.')

    def _deploy_function(self, survey: Survey) -> None:
        gcloud, project = self.gcloud, self.project
        limit_member = f"serviceAccount:{_account_email(LIMIT, project)}"
        build_member = f"serviceAccount:{_account_email(f'{LIMIT}-build', project)}"
        self._ensure_account(LIMIT, "Heartwood spend limit")
        self._ensure_account(f"{LIMIT}-build", "Heartwood spend limit build")
        for member, role in (
            (limit_member, "roles/container.clusterAdmin"),
            (limit_member, "roles/compute.instanceAdmin.v1"),
            (limit_member, "roles/run.invoker"),
            (build_member, "roles/cloudbuild.builds.builder"),
        ):
            if member not in _members(survey.policy, role):
                self._grant(member, role)
        # Pub/Sub signs its deliveries to the function; projects created before April 2021
        # need this grant.
        agent = f"serviceAccount:service-{survey.number}@gcp-sa-pubsub.iam.gserviceaccount.com"
        if agent not in _members(survey.policy, TOKEN_CREATOR) and not gcloud.succeeds(
            "projects",
            "add-iam-policy-binding",
            project,
            "--condition=None",
            f"--member={agent}",
            f"--role={TOKEN_CREATOR}",
        ):
            self.out("The Pub/Sub service agent was not granted the token creator role.")
        with TemporaryDirectory() as work:
            source = Path(work) / "function"
            source.mkdir()
            for name in FUNCTION_FILES:
                shutil.copyfile(FUNCTION_SOURCE / name, source / name)
            arguments = _deploy_arguments(project, source)
            # The temporary path differs on every run, so the label leaves it out.
            label = _function_hash(_deploy_arguments(project, Path("function")))
            described = gcloud.call(
                "functions",
                "describe",
                LIMIT,
                "--gen2",
                f"--project={project}",
                f"--region={REGION}",
                "--format=json",
            )
            if described.returncode == 0:
                current = json.loads(described.stdout or "{}")
                if (
                    current.get("labels", {}).get(SOURCE_LABEL) == label
                    and current.get("state") == "ACTIVE"
                ):
                    self.deployed = True
                    self.out("The spend limit function is current.")
                    return
            self.out("Deploying the spend limit function.")
            # New service accounts and roles can take a minute to reach the build and
            # trigger services.
            result = Result(1, "", "")
            for attempt in range(3):
                if attempt:
                    self.out("The deployment did not succeed yet; trying again in a minute.")
                    gcloud.sleep(60)
                result = gcloud.call(*arguments, f"--update-labels={SOURCE_LABEL}={label}")
                if result.returncode == 0:
                    self.deployed = True
                    self.out("Spend limit function deployed.")
                    return
            self.out(result.stderr.strip())
            self.out("The spend limit function was not deployed; continuing with the rest.")

    def show_quota(self) -> None:
        """Print the GPU and CPU quota that the test deployment needs."""
        self.out(f"Quota in {REGION} (the test needs one PREEMPTIBLE_NVIDIA_L4_GPUS):")
        try:
            region = self.gcloud.json(
                "compute", "regions", "describe", REGION, f"--project={self.project}"
            )
            info = self.gcloud.json(
                "compute", "project-info", "describe", f"--project={self.project}"
            )
        except (SetupError, ValueError):
            self.out("  The quota could not be read.")
            return
        metrics = ("PREEMPTIBLE_NVIDIA_L4_GPUS", "NVIDIA_L4_GPUS", "CPUS", "E2_CPUS")
        for quota in region.get("quotas", []):
            if quota.get("metric") in metrics:
                self.out(f"  {quota['metric']:<28} limit {quota.get('limit', 0):g}")
        found = [q for q in info.get("quotas", []) if q.get("metric") == "GPUS_ALL_REGIONS"]
        for quota in found:
            self.out(f"  {quota['metric']:<28} limit {quota.get('limit', 0):g}")
        if not found:
            self.out(f"  {'GPUS_ALL_REGIONS':<28} not listed for this project")

    def encrypted_key(self, survey: Survey) -> None:
        """Write one new key, encrypted to the certificate; the plain key never stays."""
        options, gcloud, project = self.options, self.gcloud, self.project
        assert options.encrypt_to is not None
        if survey.keys and not options.new_key:
            self.out(
                f"The service account already has a key; none was created: {' '.join(survey.keys)}"
            )
            self.out("Run again with --new-key to replace it.")
            return
        with TemporaryDirectory() as work:
            plain, encrypted = Path(work) / "key.json", Path(work) / "key.pem"
            result = gcloud.call(
                "iam",
                "service-accounts",
                "keys",
                "create",
                str(plain),
                f"--iam-account={self.operator}",
                f"--project={project}",
            )
            if result.returncode != 0:
                raise SetupError(
                    f"Key creation failed: {result.stderr.strip()}\n"
                    "An organization policy may forbid service account keys."
                )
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
                raise SetupError(
                    "The key was created but could not be encrypted; "
                    f"run again with --new-key to replace it: {sealed.stderr.strip()}"
                )
            shutil.copyfile(encrypted, options.output)
            options.output.chmod(0o644)
        self.out(f"Wrote the encrypted key to {options.output.resolve()}.")
        self.out("Only the holder of the certificate's private key can decrypt it.")
        for key in survey.keys:
            gcloud.output(
                "iam",
                "service-accounts",
                "keys",
                "delete",
                key,
                f"--iam-account={self.operator}",
                f"--project={project}",
                "--quiet",
            )
            self.out(f"Deleted the earlier key {key}.")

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
        if options.encrypt_to is None:
            return
        if (not survey.keys or options.new_key) and options.output.exists():
            raise SetupError(f"{options.output} already exists; move it away first.")
        check = self.gcloud.run(["openssl", "x509", "-in", str(options.encrypt_to), "-noout"])
        if check.returncode != 0:
            raise SetupError(f"{options.encrypt_to} is not a PEM certificate.")

    def run(self) -> int:
        """Survey, confirm, apply the steps and state whether the spend limit is active."""
        try:
            survey = self.survey()
            self._check_key_output(survey)
        except SetupError as error:
            self.out(str(error))
            self.out("")
            self.out("Nothing changed; the spend limit was not checked.")
            return 1
        self.show(survey)
        if not self.options.yes and self.ask("Continue? [y/N] ").strip().lower() != "y":
            self.out("Stopped; nothing changed.")
            return 0
        status = 0
        try:
            self.prepare(survey)
            if self.options.budget is not None:
                self.spend_limit(survey)
            self.show_quota()
            if self.options.encrypt_to is not None:
                self.encrypted_key(survey)
            self.show_access()
        except (SetupError, OSError) as error:
            self.out(str(error))
            status = 1
        self.out("")
        if self.options.budget is None:
            self.out("No spend limit was requested.")
        elif self.budget_ok and self.deployed:
            self.out(f"The spend limit of {self.options.budget} USD per month is active.")
        else:
            self.out("The spend limit is NOT active; the command can be run again.")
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


def estimate(
    clusters: list[dict[str, Any]],
    instances: list[dict[str, Any]],
    disks: list[dict[str, Any]],
    addresses: list[dict[str, Any]],
    rules: list[dict[str, Any]],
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


def cost(project: str, gcloud: Gcloud, out: Callable[[str], None] = print) -> int:
    """Print the project's resources with their estimated cost; change nothing."""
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
    items = estimate(
        clusters,
        listed["instances"],
        listed["disks"],
        listed["addresses"],
        listed["forwarding-rules"],
    )
    out(f"Resources in {project} with their estimated cost in USD per hour:")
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
    line = latest_cost(gcloud, project)
    out(
        f"Spend limit function, {line}"
        if line
        else "No cost line of the spend limit function was readable."
    )
    return 0


def _ask(prompt: str) -> str:
    try:
        return input(prompt)
    except EOFError:
        return ""


def _project(value: str) -> str:
    if not _PROJECT.fullmatch(value):
        raise argparse.ArgumentTypeError(f"{value!r} is not a project ID")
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
    setup.add_argument("--project", required=True, type=_project)
    budget = setup.add_mutually_exclusive_group()
    budget.add_argument(
        "--budget", type=_budget, default=1000, help="monthly spend limit in USD (default 1000)"
    )
    budget.add_argument("--no-budget", action="store_true", help="set up no budget or limit")
    setup.add_argument("--alert-email", help="address of the alert emails (default: you)")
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
    setup.add_argument(
        "--owner", action="store_true", help="grant the service account Owner on the project"
    )
    setup.add_argument("--yes", action="store_true", help="do not ask for confirmation")
    checked = commands.add_parser("cost", help=cost.__doc__)
    checked.add_argument("--project", required=True, type=_project)
    arguments = parser.parse_args(None if argv is None else list(argv))
    if (
        arguments.command == "setup"
        and arguments.encrypt_to is None
        and (arguments.new_key or arguments.output != OUTPUT)
    ):
        parser.error("--new-key and --output apply only with --encrypt-to")
    return arguments


def main(argv: Iterable[str] | None = None) -> int:
    """Run the command named on the command line."""
    arguments = parse(argv)
    gcloud = Gcloud(run_command)
    try:
        if arguments.command == "cost":
            return cost(arguments.project, gcloud)
        options = Options(
            project=arguments.project,
            budget=None if arguments.no_budget else arguments.budget,
            alert_email=arguments.alert_email,
            encrypt_to=arguments.encrypt_to,
            output=arguments.output,
            new_key=arguments.new_key,
            owner=arguments.owner,
            yes=arguments.yes,
        )
        api = google_api(arguments.project, gcloud)
        return Setup(options, gcloud, api, _ask).run()
    except SetupError as error:
        print(f"gke_project: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
