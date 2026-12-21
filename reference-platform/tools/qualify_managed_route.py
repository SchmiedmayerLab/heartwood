# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""Run one coding task with a capable model behind the reference platform's model route.

`platform` builds the images from a clean checkout, creates a kind cluster with them,
installs the platform chart and records the commit and the installed image references in
the ConfigMap managed-route-build.
It reuses a named cluster on which the chart is installed.
`record` writes that ConfigMap on another cluster, such as a GKE cluster, whose chart was
installed with the images of a verified record of published images.

`run` adds an OpenAI-compatible model to the route's LiteLLM proxy and runs one coding
task as the first synthetic researcher, in a session of project demo that the control
service launches with ``session.launch`` and a console token. Each action set that the
worker proposes is approved, the task's output file is verified in the worker,
the session is replayed by a restarted gateway, and its audit export is verified. The
route's price per token and two limits bound the spending: each session reserves at most
the run limit, and the project's sessions together at most the project limit. The run
writes a record without prompts, outputs or credentials to its output directory. It
requires a clean checkout of the commit from which the cluster's images were built, and
the image references that `platform` or `record` recorded. On kind it installs the chart
with the kind values; on another cluster it upgrades the installed release with its
values.

The model's API key comes from an existing Secret of the platform namespace, from an
environment variable, or from the macOS login Keychain. A key read from the environment
or the Keychain reaches only the standard input of the kubectl command that stores it in
the Secret managed-route-provider, which LiteLLM reads; the run deletes that Secret at
its end unless --keep-provider-secret is given.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[2]
CHART = ROOT / "reference-platform/chart/heartwood-platform"
sys.path.insert(0, str(ROOT / "reference-platform/tests/cluster"))
sys.path.insert(0, str(ROOT / "reference-platform/tools"))

from browser import Browser, Server, error_codes, events_of, pending_group  # noqa: E402
from identity import (  # noqa: E402
    CONTROL,
    PLATFORM,
    SESSIONS,
    console_token,
    load_researcher_identifiers,
    probe,
    request,
)
from kube import PROBE_CA, Cluster  # noqa: E402
from publish_images import (  # noqa: E402
    MAIN,
    RecordError,
    chart_pins,
    read_record,
    verify_attestation,
)

SCHEMA = "heartwood.managed-route-qualification.v1"
RECORD = "managed-route-qualification.json"
CONNECTION = "platform-route"
PROJECT = "demo"
PROVIDER_SECRET = "managed-route-provider"
_PROBE = "hw-managed-route-qualification"
# The ConfigMap in which `platform` records the commit that its images were built from.
BUILD_RECORD = "managed-route-build"
_PROBE_IMAGE = (
    "registry.k8s.io/e2e-test-images/agnhost:2.53"
    "@sha256:99c6b4bb4a1e1df3f0b3752168c89358794d02258ebebc26bf21c29399011a85"
)
_NAME = re.compile(r"[a-z0-9][a-z0-9.-]{0,62}")
_MODEL_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_./:@-]{0,199}")
_SECRET_REFERENCE = re.compile(r"([a-z0-9][a-z0-9.-]{0,252})/([A-Za-z0-9._-]{1,253})")
# Lifecycle states in which a turn has ended.
_ENDED = frozenset({"finished", "idle", "error"})
# Each approval lets the worker run one action set; a task needs only a few.
_MAX_APPROVALS = 8


@dataclass(frozen=True)
class Task:
    """A coding task and the file whose exact content shows that it was done."""

    prompt: str
    path: str
    content: bytes
    # Whether the worker may end with a failing command, such as a check of its own work,
    # when the output file has exactly the expected content.
    final_failure_allowed: bool


TASKS = {
    # The capable-model task: a short script whose output has one correct form.
    "sequence": Task(
        prompt=(
            "Use the terminal tool. Write a POSIX shell script /workspace/sequence.sh that "
            "prints the integers 1 to 5, one per line, followed by one line sum=N, where the "
            "script computes N as the sum of those integers. Run the script with sh and "
            "redirect its standard output to /workspace/sequence.txt. Then finish."
        ),
        path="/workspace/sequence.txt",
        content=b"1\n2\n3\n4\n5\nsum=15\n",
        final_failure_allowed=True,
    ),
    # The fixed command of the reference platform's synthetic model, for a run of this
    # procedure against that model.
    "synthetic-route": Task(
        prompt="Record the synthetic value.",
        path="/workspace/synthetic-route.txt",
        content=b"synthetic-route",
        final_failure_allowed=False,
    ),
}


@dataclass(frozen=True)
class Route:
    """The model that the run adds to the platform's LiteLLM proxy."""

    name: str
    model_id: str
    base_url: str
    input_price: Decimal
    output_price: Decimal
    max_input_tokens: int
    max_output_tokens: int
    secret_name: str
    secret_key: str

    def __post_init__(self) -> None:
        """Refuse a route that the chart or the run cannot use."""
        if not _NAME.fullmatch(self.name):
            raise ValueError("the route model name must be a lowercase DNS label")
        if not _MODEL_ID.fullmatch(self.model_id):
            raise ValueError("invalid provider model identifier")
        parts = urlsplit(self.base_url)
        if parts.scheme != "https" or not parts.hostname or parts.query or parts.fragment:
            raise ValueError("the base URL must be an HTTPS URL without query or fragment")
        if parts.username or parts.password:
            raise ValueError("the base URL must not carry credentials")
        if self.input_price <= 0 or self.output_price <= 0:
            raise ValueError("prices must be positive, or no limit bounds the spending")
        if self.max_input_tokens < 1 or self.max_output_tokens < 1:
            raise ValueError("token limits must be positive")

    @property
    def host(self) -> str:
        """The host name of the provider's base URL."""
        return urlsplit(self.base_url).hostname or ""

    @property
    def largest_request_cost(self) -> Decimal:
        """The cost of one request of the largest input and output, in USD."""
        million = Decimal(1_000_000)
        return (
            self.max_input_tokens * self.input_price + self.max_output_tokens * self.output_price
        ) / million


@dataclass(frozen=True)
class Budget:
    """The spending limits of the run, in the currency of the platform's prices."""

    run: Decimal
    project: Decimal

    def __post_init__(self) -> None:
        """Refuse limits that leave the run no reservation."""
        if self.run <= 0 or self.project < self.run:
            raise ValueError("the run limit must be positive and at most the project limit")


def decimal(text: str) -> Decimal:
    """Parse a finite decimal number from the command line."""
    try:
        value = Decimal(text)
    except InvalidOperation as error:
        raise argparse.ArgumentTypeError(f"not a decimal number: {text}") from error
    if not value.is_finite():
        raise argparse.ArgumentTypeError(f"not a finite number: {text}")
    return value


def route_values(
    values: dict[str, Any], prices: dict[str, Any], route: Route, budget: Budget
) -> dict[str, Any]:
    """Return the chart values that add the route model and the run's limits.

    ``values`` are the installation's user-supplied values and ``prices`` its computed
    ``syntheticPrices``. The route model replaces a model of the same name.
    """
    result = deepcopy(values)
    inference = result.setdefault("inference", {})
    models = [model for model in inference.get("models", []) if model.get("name") != route.name]
    models.append(
        {
            "name": route.name,
            "maxInputTokens": route.max_input_tokens,
            "maxOutputTokens": route.max_output_tokens,
            "supportsToolCalls": True,
            "litellmParams": {"model": f"openai/{route.model_id}", "api_base": route.base_url},
            "apiKeySecret": {"name": route.secret_name, "key": route.secret_key},
        }
    )
    inference["models"] = models
    inference["trustPublicRoots"] = True

    priced = deepcopy(prices)
    rates = {"input": route.input_price, "output": route.output_price}
    identifiers = {measure: f"{route.name}-{measure}-list" for measure in rates}
    priced["skuPrices"] = [
        row
        for row in priced.get("skuPrices", [])
        if row.get("SkuPriceId") not in identifiers.values()
    ] + [
        {
            "ServiceProviderName": "Managed Route",
            "SkuId": f"{route.name}-{measure}",
            "SkuPriceId": identifiers[measure],
            "ChargeCategory": "Usage",
            "UnitPrice": str(price),
            "UnitPriceType": "List",
            "PricingUnit": f"1,000,000 {measure.capitalize()} Tokens",
            "PricingCurrency": "USD",
            "PricingCurrencyCategory": "Payable",
            "SkuPriceEffectiveStart": "2026-01-01T00:00:00Z",
            "SkuPriceEligibility": {"IsGlobalScope": True},
        }
        for measure, price in rates.items()
    ]
    priced["runtimeProfiles"] = [
        profile
        for profile in priced.get("runtimeProfiles", [])
        if profile.get("runtimeProfileRef") != route.name
    ] + [
        {
            "runtimeProfileRef": route.name,
            "kind": "inference",
            "rates": [
                {
                    "measure": f"{measure}_tokens",
                    "skuPriceId": identifiers[measure],
                    "quantityPerPricingUnit": "1000000",
                }
                for measure in rates
            ],
        }
    ]
    result["syntheticPrices"] = priced

    result.setdefault("control", {}).setdefault("modelRoute", {})["model"] = route.name
    result.setdefault("control", {}).setdefault("inference", {})["sessionReservation"] = str(
        budget.run
    )
    projects = result.get("projects", [])
    matching = [project for project in projects if project.get("id") == PROJECT]
    if len(matching) != 1:
        raise ValueError(f"the installation has no project {PROJECT}")
    matching[0].setdefault("budgets", {})["inference"] = str(budget.project)
    return result


def _run(arguments: list[str], **options: Any) -> subprocess.CompletedProcess[str]:  # noqa: ANN401
    options.setdefault("cwd", ROOT)
    return subprocess.run(arguments, check=True, text=True, **options)


def _output(arguments: list[str], **options: Any) -> str:  # noqa: ANN401
    return _run(arguments, capture_output=True, **options).stdout


def take_environment_key(arguments: argparse.Namespace) -> str | None:
    """Remove the key's environment variable, so no child process inherits it."""
    if not arguments.api_key_env:
        return None
    return os.environ.pop(arguments.api_key_env, "")


def read_key(arguments: argparse.Namespace, environment_key: str | None) -> str | None:
    """Return the model's API key from the environment or the Keychain, or None."""
    if arguments.api_key_env:
        key = environment_key or ""
    elif arguments.keychain_service:
        found = subprocess.run(
            [
                "security",
                "find-generic-password",
                "-s",
                arguments.keychain_service,
                "-a",
                arguments.keychain_account,
                "-w",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        if found.returncode:
            raise SystemExit("The Keychain has no readable item with that service and account.")
        key = found.stdout.removesuffix("\n")
    else:
        return None
    if not key or any(character.isspace() for character in key):
        raise SystemExit("The model's API key is empty or contains whitespace.")
    return key


def store_key(context: str, key: str) -> None:
    """Write the key to the platform's Secret over kubectl's standard input."""
    document = {
        "apiVersion": "v1",
        "kind": "Secret",
        "metadata": {"name": PROVIDER_SECRET, "namespace": PLATFORM},
        "type": "Opaque",
        "stringData": {"api-key": key},
    }
    _run(
        # Server-side apply keeps no copy of the document in an annotation.
        ["kubectl", "--context", context, "apply", "--server-side", "--filename", "-"],
        input=json.dumps(document),
        capture_output=True,
    )


def deployed_images(values: dict[str, Any]) -> dict[str, str]:
    """Return the image references of the installation's user-supplied values.

    They include the commit that deployment.commit names, which published values set.
    The lists of staging images and of the worker programs that may send the route's key
    are written as JSON.
    """
    control = values.get("control", {})
    images = {f"images.{name}": str(value) for name, value in values.get("images", {}).items()}
    images["control.worker.image"] = str(control.get("worker", {}).get("image", ""))
    images["deployment.commit"] = str(values.get("deployment", {}).get("commit", ""))
    images["control.modelRoute.binaries"] = json.dumps(
        control.get("modelRoute", {}).get("binaries", [])
    )
    images["sessions.stagingImages"] = json.dumps(
        values.get("sessions", {}).get("stagingImages", [])
    )
    return dict(sorted(images.items()))


def installed_values(context: str) -> dict[str, Any]:
    """Return the user-supplied values of the installed chart."""
    helm = ["helm", "--kube-context", context, "--namespace", PLATFORM]
    values: dict[str, Any] = json.loads(
        _output([*helm, "get", "values", "heartwood-platform", "--output", "json"])
    )
    return values


def check_provenance(cluster: Cluster, commit: str) -> None:
    """Refuse a cluster whose images are not the ones `platform` built from this commit."""
    built = cluster.kubectl(
        "get", f"--namespace={PLATFORM}", f"configmap/{BUILD_RECORD}", "--output=json"
    )
    data = (json.loads(built.stdout).get("data") or {}) if not built.returncode else {}
    if not data:
        raise SystemExit(
            f"The cluster has no build record {BUILD_RECORD}; run `platform` or `record` first."
        )
    if data.get("commit") != commit:
        raise SystemExit(f"The cluster's images were not built from {commit}.")
    if json.loads(data.get("images", "null")) != deployed_images(installed_values(cluster.context)):
        raise SystemExit("The installed images differ from the recorded ones.")


def kind_name(cluster: Cluster) -> str | None:
    """Return the name of a kind cluster, or None for a cluster without kind nodes.

    kind writes the context kind-NAME, and install-chart.sh selects the cluster by NAME.
    """
    found = cluster.kubectl("get", "nodes", "--output=json")
    if found.returncode:
        raise RuntimeError("Could not read the cluster's nodes")
    kind = {
        node["spec"].get("providerID", "").startswith("kind://")
        for node in json.loads(found.stdout)["items"]
    }
    if kind == {False}:
        return None
    name = cluster.context.removeprefix("kind-")
    if kind != {True} or name == cluster.context:
        raise SystemExit("A kind cluster must be selected by the context kind-NAME of kind.")
    return name


def configure_route(cluster: Cluster, route: Route, budget: Budget) -> dict[str, str]:
    """Upgrade the installed chart with the route model and the run's limits.

    On kind the chart is installed again with the kind values; on another cluster the
    release is upgraded with its installed values. Return the image references that the
    installation runs.
    """
    context = cluster.context
    name = kind_name(cluster)
    helm = ["helm", "--kube-context", context, "--namespace", PLATFORM]
    values = installed_values(context)
    computed = json.loads(
        _output([*helm, "get", "values", "heartwood-platform", "--all", "--output", "json"])
    )
    upgraded = route_values(values, computed["syntheticPrices"], route, budget)
    with TemporaryDirectory() as directory:
        path = Path(directory) / "values.json"
        path.write_text(json.dumps(upgraded), encoding="utf-8")
        if name is not None:
            _run(
                ["bash", "reference-platform/cluster/install-chart.sh", name, "--values", str(path)]
            )
        else:
            _run(
                [
                    *helm,
                    "upgrade",
                    "heartwood-platform",
                    str(CHART),
                    "--reuse-values",
                    "--values",
                    str(path),
                    "--wait",
                    "--timeout",
                    "10m",
                ]
            )
    # LiteLLM reads the model's key from its environment at start.
    kubectl = ["kubectl", "--context", context, f"--namespace={PLATFORM}"]
    _run([*kubectl, "rollout", "restart", "deployment/litellm"])
    _run([*kubectl, "rollout", "status", "deployment/litellm", "--timeout=5m"])
    return deployed_images(values)


def _digest(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def _canonical(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()


class Steps:
    """The outcome of each step of the run, in order."""

    NAMES = (
        "route_configured",
        "researcher_signed_in",
        "model_discovered",
        "budget_reserved",
        "task_approved_and_completed",
        "output_file_verified",
        "session_replayed",
        "audit_export_verified",
        "usage_reported",
        "session_removed",
        "spending_settled",
    )

    def __init__(self) -> None:
        """Start with every step not run."""
        self.results = dict.fromkeys(self.NAMES, "not-run")
        self.failure: str | None = None

    @contextmanager
    def step(self, name: str) -> Iterator[None]:
        """Record whether the enclosed step passes; the first failure names the run's."""
        try:
            yield
        except BaseException as error:
            self.results[name] = "failed"
            if self.failure is None:
                self.failure = f"{name}: {type(error).__name__}"
            raise
        self.results[name] = "passed"

    def record(self, name: str, reason: str | None) -> None:
        """Record a step decided outside a block; a reason marks it failed."""
        self.results[name] = "failed" if reason else "passed"
        if reason and self.failure is None:
            self.failure = f"{name}: {reason}"

    @property
    def passed(self) -> bool:
        """Whether every step passed."""
        return all(result == "passed" for result in self.results.values())


def _reservation(cluster: Cluster, session: str) -> tuple[str, str, str | None, str | None]:
    """Return the state, amount, incurred and estimated amounts of a session's reservation."""
    query = (
        "import sqlite3,sys,json;"
        "c=sqlite3.connect('file:/var/lib/heartwood-control/control.sqlite3?mode=ro',uri=True);"
        'print(json.dumps(c.execute("SELECT state, amount, incurred, estimated FROM reservation '
        'WHERE holder=?",(sys.argv[1],)).fetchall()))'
    )
    result = cluster.kubectl(
        "exec",
        f"--namespace={PLATFORM}",
        "statefulset/heartwood-control",
        "--",
        "/opt/heartwood-platform/.venv/bin/python",
        "-I",
        "-c",
        query,
        f"session:{session}",
    )
    if result.returncode:
        raise RuntimeError("Could not read the session's inference reservation")
    ((state, amount, incurred, estimated),) = json.loads(result.stdout)
    return (
        str(state),
        str(amount),
        None if incurred is None else str(incurred),
        None if estimated is None else str(estimated),
    )


def _settled(server: Server) -> list[dict[str, Any]] | None:
    status, answer = server.api("GET", f"/sessions/{server.conversation}/events?settled=true")
    if status == 200:
        events: list[dict[str, Any]] = answer["events"]
        return events
    if status == 409:
        return None
    raise RuntimeError(f"Could not observe the settled conversation ({status})")


def _resolved(group: str, events: list[dict[str, Any]]) -> bool:
    return pending_group(events) != group


@dataclass(frozen=True)
class Turn:
    """What the task's turn did, without commands or outputs."""

    approvals: int
    tool_executions: int
    # Each terminal execution in order: its index, exit code and seconds since its dispatch.
    terminal_exits: tuple[dict[str, Any], ...]
    problems: tuple[str, ...]


def _terminal_exits(turn: list[dict[str, Any]]) -> tuple[dict[str, Any], ...]:
    exits: list[dict[str, Any]] = []
    dispatched: datetime | None = None
    for event in turn:
        if event["kind"] == "action_dispatch.started":
            dispatched = datetime.fromisoformat(event["occurred_at"])
        elif event["kind"] == "tool.execution.recorded" and event["payload"]["tool_name"] == (
            "terminal"
        ):
            ended = datetime.fromisoformat(event["occurred_at"])
            exits.append(
                {
                    "index": len(exits),
                    "exit_code": event["payload"]["exit_code"],
                    "duration_seconds": (
                        round((ended - dispatched).total_seconds(), 3) if dispatched else None
                    ),
                }
            )
    return tuple(exits)


def run_task(server: Server, task: Task, timeout: float) -> Turn:
    """Send the task, approve each proposed action set and wait until the turn ends.

    The turn's problems are returned, so the output file is checked in any case.
    """
    before = len(server.events())
    server.command("chat", {"prompt": task.prompt})
    approvals = 0
    deadline = time.monotonic() + timeout
    while True:
        if time.monotonic() > deadline:
            raise TimeoutError("The task did not finish in time")
        events = server.events()
        group = pending_group(events)
        if group is not None:
            if approvals == _MAX_APPROVALS:
                raise RuntimeError("The worker proposed more action sets than the run approves")
            server.command("approve", {"target_type": "action-set", "target_id": group})
            approvals += 1
            server.wait(partial(_resolved, group))
            continue
        settled = _settled(server)
        lifecycle = events_of((settled or [])[before:], "agent.lifecycle.updated")
        if settled is not None and lifecycle and lifecycle[-1]["payload"]["status"] in _ENDED:
            break
        time.sleep(3)
    turn = settled[before:]
    problems = []
    if codes := error_codes(turn):
        problems.append(f"the turn recorded diagnostics {sorted(set(codes))}")
    decisions = {
        event["payload"].get("decision") for event in events_of(turn, "confirmation.resolved")
    }
    if not approvals or decisions != {"approved"}:
        problems.append("the turn has no approved action set or an unapproved one")
    exits = _terminal_exits(turn)
    if not exits:
        problems.append("the worker ran no terminal command")
    return Turn(
        approvals=approvals,
        tool_executions=len(events_of(turn, "tool.execution.recorded")),
        terminal_exits=exits,
        problems=tuple(problems),
    )


def task_problems(task: Task, turn: Turn, file_verified: bool) -> list[str]:
    """Return why the task's turn failed; a failing last command fails unless allowed.

    A failing last command is allowed only when the task allows it and the output file has
    exactly the expected content.
    """
    problems = list(turn.problems)
    last_failed = bool(turn.terminal_exits) and turn.terminal_exits[-1]["exit_code"] != 0
    if last_failed and not (task.final_failure_allowed and file_verified):
        problems.append("the last terminal command failed")
    return problems


def verify_file(cluster: Cluster, server: Server, task: Task) -> str:
    """Return the digest of the task's output file, read in the session's running worker."""
    namespace = f"--namespace=hw-s-{server.session}"
    pods = json.loads(
        cluster.kubectl(
            "get", namespace, "pods", "--selector=heartwood.role=worker", "--output=json"
        ).stdout
    )["items"]
    running = [
        pod["metadata"]["name"]
        for pod in pods
        if pod["status"].get("phase") == "Running" and not pod["metadata"].get("deletionTimestamp")
    ]
    if len(running) != 1:
        raise RuntimeError("Expected exactly one running worker of the session")
    script = (
        "import hashlib,sys;"
        "print('sha256:'+hashlib.sha256(open(sys.argv[1],'rb').read()).hexdigest())"
    )
    result = cluster.kubectl(
        "exec",
        namespace,
        running[0],
        "-c",
        "agent",
        "--",
        "/opt/heartwood/.venv/bin/python",
        "-I",
        "-c",
        script,
        task.path,
    )
    if result.returncode:
        raise RuntimeError("The worker has no readable output file")
    digest = result.stdout.strip()
    if digest != _digest(task.content):
        raise RuntimeError("The output file does not have the expected content")
    return digest


def replay(server: Server) -> dict[str, Any]:
    """Restart the gateway and compare its replay of the conversation with the original."""
    original = server.events()
    server.stop()
    server.start()
    replayed, projection = server.snapshot()
    if replayed[: len(original)] != original:
        raise RuntimeError("The restarted gateway replays different events")
    approved = [
        event
        for event in events_of(replayed, "confirmation.resolved")
        if event["payload"].get("decision") == "approved"
    ]
    if not approved or not events_of(replayed, "tool.execution.recorded"):
        raise RuntimeError("The replay lacks the approved and executed actions")
    return {"events": original, "projection": projection}


def verify_audit(
    cluster: Cluster, server: Server, replayed: list[dict[str, Any]], task: Task
) -> dict[str, Any]:
    """Export the audit record and verify it with the gateway's verifier."""
    server.command("audit.export", {})
    status, export = server.api("GET", f"/sessions/{server.conversation}/audit-export")
    if status != 200:
        raise RuntimeError(f"The audit export failed ({status})")
    content = export["content"]
    verify = (
        "import hashlib,sys;from heartwood.audit import verify_audit_jsonl;"
        "data=sys.stdin.buffer.read();events,v=verify_audit_jsonl(data.decode());"
        "print(hashlib.sha256(data).hexdigest(),v.event_count,v.terminal_event_hash)"
    )
    expected = hashlib.sha256(content.encode()).hexdigest()
    # Standard input of kubectl exec can arrive incomplete, so a short read is repeated.
    for _ in range(3):
        result = cluster.kubectl(
            "exec",
            "--stdin",
            f"--namespace={SESSIONS}",
            server.name,
            "-c",
            "gateway",
            "--",
            "/opt/heartwood/.venv/bin/python",
            "-I",
            "-c",
            verify,
            text_input=content,
        )
        received = result.stdout.split()
        if len(received) == 3 and received[0] == expected:
            break
        if result.returncode and not received:
            raise RuntimeError("The gateway's verifier refused the audit export")
    else:
        raise RuntimeError("The gateway's verifier did not receive the audit export")
    _, count, terminal = received
    records = [json.loads(line) for line in content.splitlines()]
    if int(count) != len(records) or terminal != records[-1]["event_hash"]:
        raise RuntimeError("The verified audit export differs from its records")
    if [record["event_type"] for record in records[: len(replayed)]] != [
        event["kind"] for event in replayed
    ]:
        raise RuntimeError("The audit export and the replayed events disagree")
    escaped = json.dumps(task.content.decode())[1:-1]
    if task.prompt in content or escaped in content:
        raise RuntimeError("The audit export contains task content")
    return {"records": len(records), "digest": _digest(content.encode()), "terminal": terminal}


# The proxy records spending as binary floating point, so a settled amount can differ from
# the same usage priced in decimal by float noise. Amounts within this many USD count as
# equal, and the record rounds them to it.
AMOUNT_TOLERANCE = Decimal("1e-9")


def amount_text(value: Decimal | str) -> str:
    """Return an amount rounded to the tolerance, as a decimal string without exponent."""
    rounded = Decimal(value).quantize(AMOUNT_TOLERANCE).normalize()
    return format(rounded, "f")


def settlement_problem(
    amount: Decimal | str, incurred: Decimal | str, cost: Decimal | None, budget: Budget
) -> str | None:
    """Return why a settled reservation fails the run, or None.

    The spending must stay within the reservation and the reservation within the run
    limit, and the spending must cover the reported usage at the route's prices.
    """
    reserved, spent = Decimal(amount), Decimal(incurred)
    if spent > reserved + AMOUNT_TOLERANCE or reserved > budget.run:
        return "The settled spending exceeds the run limit"
    if cost is not None and spent < cost - AMOUNT_TOLERANCE:
        return "The settled spending is below the reported usage"
    return None


def priced(usage: dict[str, int], route: Route) -> Decimal:
    """Return the cost of the session's reported usage at the route's prices, in USD."""
    return (
        usage["input_tokens"] * route.input_price + usage["output_tokens"] * route.output_price
    ) / Decimal(1_000_000)


def _usage(projection: dict[str, Any]) -> dict[str, int]:
    usage = projection.get("usage") or {}
    return {
        "model_calls": int(usage.get("callCount", 0)),
        "input_tokens": int(usage.get("promptTokens", 0)),
        "output_tokens": int(usage.get("completionTokens", 0)),
    }


def _settle(cluster: Cluster, session: str, timeout: float = 300) -> tuple[str, str, str]:
    deadline = time.monotonic() + timeout
    while True:
        state, amount, incurred, estimated = _reservation(cluster, session)
        if state == "settled" and incurred is not None:
            return amount, incurred, estimated or "0"
        if time.monotonic() > deadline:
            raise TimeoutError("The session's reservation was not settled")
        time.sleep(5)


@contextmanager
def _probe_ca(cluster: Cluster) -> Iterator[None]:
    """Give the probe pod the platform CA, as the cluster tests do, and remove it after."""
    result = cluster.kubectl(
        "get", f"--namespace={PLATFORM}", "configmap", "platform-ca", "--output=json"
    )
    if result.returncode:
        raise RuntimeError("Could not read the platform CA")
    certificate = json.loads(result.stdout)["data"]["ca.crt"]
    cluster.apply(
        {
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "metadata": {"name": PROBE_CA, "namespace": SESSIONS},
            "data": {"ca.crt": certificate},
        }
    )
    try:
        yield
    finally:
        cluster.kubectl("delete", f"--namespace={SESSIONS}", f"configmap/{PROBE_CA}")


def _limits(
    arguments: argparse.Namespace, secret_name: str, secret_key: str
) -> tuple[Route, Budget]:
    route = Route(
        name=arguments.route_model,
        model_id=arguments.model_id,
        base_url=arguments.base_url.rstrip("/"),
        input_price=arguments.input_price,
        output_price=arguments.output_price,
        max_input_tokens=arguments.max_input_tokens,
        max_output_tokens=arguments.max_output_tokens,
        secret_name=secret_name,
        secret_key=secret_key,
    )
    budget = Budget(run=arguments.run_budget, project=arguments.project_budget)
    if route.largest_request_cost >= budget.run:
        raise ValueError("the run limit does not cover one request of the largest size")
    return route, budget


def run(arguments: argparse.Namespace) -> None:
    """Configure the route, run the task and write the record."""
    task = TASKS[arguments.task]
    secret_name, secret_key = PROVIDER_SECRET, "api-key"
    if arguments.api_key_secret:
        match = _SECRET_REFERENCE.fullmatch(arguments.api_key_secret)
        if match is None:
            raise SystemExit("--api-key-secret must be NAME/KEY")
        secret_name, secret_key = match.groups()
    try:
        route, budget = _limits(arguments, secret_name, secret_key)
    except ValueError as error:
        raise SystemExit(f"Invalid route or limits: {error}.") from None
    # Before any child process starts, so none inherits a key variable.
    environment_key = take_environment_key(arguments)
    commit = _clean_checkout()
    cluster = Cluster(arguments.context)
    check_provenance(cluster, commit)
    if arguments.api_key_secret:
        found = cluster.kubectl("get", f"--namespace={PLATFORM}", f"secret/{secret_name}")
        if found.returncode:
            raise SystemExit(f"The platform has no Secret {secret_name}.")
    # Only a run that passed these checks reads the Keychain.
    key = read_key(arguments, environment_key)
    del environment_key
    output: Path = arguments.output
    output.mkdir(parents=True, exist_ok=False)
    steps = Steps()
    key_stored = False
    record: dict[str, Any] = {
        "schema_version": SCHEMA,
        "qualification_test": "heartwood.managed-route-coding-task.v1",
        "commit": commit,
        "cluster": cluster.context,
        "task": arguments.task,
        "route": {
            "connection_id": CONNECTION,
            "model": route.name,
            "provider_model": route.model_id,
            "provider_host": route.host,
            "credential": (
                "kubernetes-secret"
                if arguments.api_key_secret
                else "environment"
                if arguments.api_key_env
                else "keychain"
            ),
        },
        "budget": {
            "currency": "USD",
            "run_limit": str(budget.run),
            "project_limit": str(budget.project),
            "largest_request_cost": str(route.largest_request_cost),
        },
    }
    try:
        with steps.step("route_configured"):
            if key is not None:
                store_key(cluster.context, key)
                key_stored = True
            del key
            record["images"] = configure_route(cluster, route, budget)
        with _probe_ca(cluster), probe(cluster, _PROBE, _PROBE_IMAGE) as pod:
            with steps.step("researcher_signed_in"):
                load_researcher_identifiers(cluster)
                token = console_token(cluster, pod, "researcher-one")
                status, answer = request(cluster, pod, "GET", f"{CONTROL}/v1/projects", token)
                if status != 200 or [
                    project
                    for project in answer["projects"]
                    if project["project_id"] == PROJECT and project["session"] is not None
                ]:
                    raise RuntimeError(f"The session of project {PROJECT} must not exist")
                server = Server(Browser(cluster, pod, "researcher-one"), PROJECT)
                server.start()
            try:
                _session(cluster, server, route, budget, task, steps, record, arguments)
            finally:
                session = server.session
                with steps.step("session_removed"):
                    server.remove()
                with steps.step("spending_settled"):
                    amount, incurred, estimated = _settle(cluster, session)
                    record["budget"]["incurred"] = amount_text(incurred)
                    # The part charged at the worst case for requests without provider usage.
                    record["budget"]["estimated"] = amount_text(estimated)
                    cost = priced(record["usage"], route) if "usage" in record else None
                    if cost is not None:
                        record["budget"]["usage_priced"] = amount_text(cost)
                    if problem := settlement_problem(amount, incurred, cost, budget):
                        raise RuntimeError(problem)
    finally:
        if key_stored and not arguments.keep_provider_secret:
            # LiteLLM keeps the key until it restarts; the next run writes the Secret again.
            cluster.kubectl(
                "delete",
                f"--namespace={PLATFORM}",
                f"secret/{PROVIDER_SECRET}",
                "--ignore-not-found",
            )
        record["steps"] = steps.results
        record["status"] = "passed" if steps.passed else "failed"
        if steps.failure:
            record["failure"] = steps.failure
        record["recorded_at"] = datetime.now(UTC).isoformat(timespec="seconds")
        (output / RECORD).write_text(json.dumps(record, indent=2, sort_keys=True) + "\n")
    print(f"The managed route qualification passed; the record is {output / RECORD}.")


def _session(
    cluster: Cluster,
    server: Server,
    route: Route,
    budget: Budget,
    task: Task,
    steps: Steps,
    record: dict[str, Any],
    arguments: argparse.Namespace,
) -> None:
    with steps.step("model_discovered"):
        catalog = server.connect(CONNECTION, route.name)
        (model,) = [item for item in catalog["models"] if item["model_id"] == route.name]
        if model["availability"] != "available" or model["supports_tools"] is not True:
            raise RuntimeError("The route does not offer the model with tool calls")
        record["route"]["context_window"] = model["context_window"]
    with steps.step("budget_reserved"):
        state, amount, _, _ = _reservation(cluster, server.session)
        if state != "held" or not Decimal(0) < Decimal(amount) <= budget.run:
            raise RuntimeError("The session holds no reservation within the run limit")
        record["budget"]["reserved"] = amount_text(amount)
    with steps.step("task_approved_and_completed"):
        turn = run_task(server, task, arguments.task_timeout)
    record["terminal_exits"] = list(turn.terminal_exits)
    # The output file is checked even when the turn failed, so the record shows whether
    # the task was done.
    file_error: str | None = None
    output_digest = None
    try:
        output_digest = verify_file(cluster, server, task)
    except RuntimeError as error:
        file_error = str(error)
    problems = task_problems(task, turn, file_error is None)
    steps.record("task_approved_and_completed", "; ".join(problems) or None)
    steps.record("output_file_verified", file_error)
    if problems or file_error:
        raise RuntimeError("The task was not completed")
    counts = {"approvals": turn.approvals, "tool_executions": turn.tool_executions}
    with steps.step("session_replayed"):
        replayed = replay(server)
    with steps.step("audit_export_verified"):
        audit = verify_audit(cluster, server, replayed["events"], task)
    with steps.step("usage_reported"):
        record["usage"] = _usage(replayed["projection"])
        if not all(value > 0 for value in record["usage"].values()):
            raise RuntimeError("The session reports no model calls or no tokens")
    record["counts"] = {
        **counts,
        "events": len(replayed["events"]),
        "audit_records": audit["records"],
    }
    record["digests"] = {
        "output_file": output_digest,
        "replayed_events": _digest(_canonical(replayed["events"])),
        "audit_export": audit["digest"],
        "audit_terminal_event": audit["terminal"],
    }


def _clean_checkout() -> str:
    if _output(["git", "-C", str(ROOT), "status", "--porcelain"]).strip():
        raise SystemExit("The checkout must be clean, since the images name its commit.")
    return _output(["git", "-C", str(ROOT), "rev-parse", "HEAD"]).strip()


def platform(arguments: argparse.Namespace) -> None:
    """Create the kind cluster with the reference platform, or reuse an installed one."""
    name: str = arguments.cluster
    if name in _output(["kind", "get", "clusters"]).split():
        installed = subprocess.run(
            [
                "helm",
                f"--kube-context=kind-{name}",
                f"--namespace={PLATFORM}",
                "status",
                "heartwood-platform",
            ],
            capture_output=True,
            check=False,
        )
        if installed.returncode:
            raise SystemExit(f"The cluster {name} exists without the platform chart.")
        print(f"Reusing the cluster {name}.")
        return
    revision = _clean_checkout()
    work: Path = arguments.work
    work.mkdir(parents=True, exist_ok=False)
    tag = f"route-{revision[:12]}"
    uv: str = arguments.uv
    candidate = [uv, "run", "--no-project", "--python", "3.12.15"]
    candidate += ["deploy/build-worker-candidate.py", "--uv", uv]
    wheels = work / "wheels"
    gateway: Path = arguments.gateway_artifacts or work / "gateway"
    # The modes of wheel members must match the CI build.
    umask = os.umask(0o022)
    try:
        _run([*candidate, "--output", str(wheels / "first")])
        _run([*candidate, "--application", "--output", str(wheels / "application-first")])
        if arguments.gateway_artifacts is None:
            _run(
                [
                    *candidate,
                    "--gateway",
                    "--output",
                    str(gateway),
                    "--cache",
                    str(work / "gateway-cache"),
                ]
            )
        _run(["bash", "images/worker/build-candidate-images.sh", str(wheels), revision, tag])
        _run(
            [
                sys.executable,
                "reference-platform/tools/publish_images.py",
                "build-services",
                "--gateway-artifacts",
                str(gateway),
                "--tag",
                f"heartwood-platform-services:{tag}",
            ]
        )
        _run(
            [
                sys.executable,
                "reference-platform/tools/prepare_funnel.py",
                str(work / "funnel"),
                "--image",
                f"heartwood-funnel:{tag}",
            ]
        )
        _run(
            [
                "docker",
                "build",
                "--tag",
                f"heartwood-litellm:{tag}",
                "reference-platform/images/litellm",
            ]
        )
    finally:
        os.umask(umask)
    _run(["bash", "reference-platform/cluster/create-cluster.sh", name])
    _run(
        [
            "bash",
            "reference-platform/cluster/network-policy-controls.sh",
            name,
            str(work / "network-policy"),
        ]
    )

    def push(image: str) -> str:
        pushed = _output(
            ["bash", "reference-platform/cluster/push-image.sh", name, f"{image}:{tag}"]
        )
        return pushed.strip().splitlines()[-1]

    _run(
        [
            sys.executable,
            "deploy/qualify-kubernetes-worker.py",
            "images",
            "--cluster",
            name,
            "--worker-image",
            f"heartwood-worker:{tag}",
            "--runtime-image",
            f"heartwood-runtime:{tag}",
            "--gateway-artifacts",
            str(gateway),
            "--output",
            str(work / "worker"),
        ]
    )
    images = json.loads((work / "worker/images.json").read_text())
    references = images["image_references"]
    settings = {
        "images.platformServices": push("heartwood-platform-services"),
        "images.funnel": push("heartwood-funnel"),
        "images.litellm": push("heartwood-litellm"),
        "images.hostedGateway": push("heartwood-hosted-gateway"),
        "images.modelRuntime": push("heartwood-runtime"),
        "images.openshellGateway": references["gateway"],
        "images.openshellRepository": images["openshell_repository"],
        "control.worker.image": references["worker"],
    }
    lists = {
        "sessions.stagingImages": [references["worker"], references["replacement_worker"]],
        "control.modelRoute.binaries": [images["worker_interpreter"]],
    }
    _run(
        [
            "bash",
            "reference-platform/cluster/install-chart.sh",
            name,
            *(f"--set={key}={value}" for key, value in settings.items()),
            *(f"--set-json={key}={json.dumps(value)}" for key, value in lists.items()),
        ]
    )
    images_installed = deployed_images(installed_values(f"kind-{name}"))
    Cluster(f"kind-{name}").apply(
        {
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "metadata": {"name": BUILD_RECORD, "namespace": PLATFORM},
            "data": {"commit": revision, "tag": tag, "images": json.dumps(images_installed)},
        }
    )
    print(f"The cluster {name} runs the reference platform of {revision}.")


def record(arguments: argparse.Namespace) -> None:
    """Record the commit and installed images of a chart installed from published images.

    The record of published images must carry its attestation and name the checkout's
    commit, and the installation must pin each of its images and its worker's interpreter,
    name its commit in deployment.commit, stage the worker image alone and set no other
    image.
    """
    commit = _clean_checkout()
    path: Path = arguments.published_images
    try:
        published = read_record(path, arguments.source_ref)
    except RecordError as error:
        raise SystemExit(f"The record of published images is refused: {error}.") from None
    verify_attestation(str(path), arguments.repository, published["commit"], arguments.source_ref)
    if published["commit"] != commit:
        raise SystemExit(f"The published images were not built from {commit}.")
    cluster = Cluster(arguments.context)
    images = deployed_images(installed_values(cluster.context))
    pins = chart_pins(published)
    expected = {
        **pins,
        "control.modelRoute.binaries": json.dumps([published["worker_interpreter"]]),
        "sessions.stagingImages": json.dumps([pins["control.worker.image"]]),
    }
    # The supervisor and sandbox images stay the chart's upstream pins, which the gateway
    # build pins too, so an OpenShell repository may only be empty.
    others = {name: value for name, value in images.items() if name not in expected}
    if any(images.get(name) != value for name, value in expected.items()) or others not in (
        {},
        {"images.openshellRepository": ""},
    ):
        raise SystemExit("The installed images differ from the published images.")
    cluster.apply(
        {
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "metadata": {"name": BUILD_RECORD, "namespace": PLATFORM},
            "data": {"commit": commit, "tag": f"sha-{commit}", "images": json.dumps(images)},
        }
    )
    print(f"The cluster {cluster.context} runs the published images of {commit}.")


def main() -> None:
    """Parse the command line and run the selected command."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    build = commands.add_parser("platform", help=platform.__doc__)
    build.add_argument("--work", type=Path, required=True, help="New directory for the builds")
    build.add_argument("--gateway-artifacts", type=Path, help="An existing gateway build")
    build.add_argument("--uv", default="uv", help="The uv executable of the pinned version")
    execute = commands.add_parser("run", help=run.__doc__)
    execute.add_argument("--output", type=Path, required=True, help="New evidence directory")
    execute.add_argument("--base-url", required=True, help="OpenAI-compatible API base URL")
    execute.add_argument("--model-id", required=True, help="The provider's model identifier")
    execute.add_argument("--route-model", default="capable-model", help="Name on the route")
    execute.add_argument("--input-price", type=decimal, required=True, help="USD per 1M tokens")
    execute.add_argument("--output-price", type=decimal, required=True, help="USD per 1M tokens")
    execute.add_argument(
        "--max-input-tokens", type=int, required=True, help="At least the model's input limit"
    )
    execute.add_argument(
        "--max-output-tokens", type=int, required=True, help="At least the model's output limit"
    )
    execute.add_argument("--run-budget", type=decimal, default=Decimal(5), help="USD per run")
    execute.add_argument(
        "--project-budget", type=decimal, required=True, help="USD for all runs of the cluster"
    )
    execute.add_argument("--task", choices=sorted(TASKS), default="sequence")
    execute.add_argument("--task-timeout", type=float, default=1_200, help="Seconds")
    key = execute.add_mutually_exclusive_group(required=True)
    key.add_argument("--api-key-secret", help="NAME/KEY of an existing platform Secret")
    key.add_argument("--api-key-env", help="Environment variable that holds the key")
    key.add_argument("--keychain-service", help="macOS Keychain service of the key")
    execute.add_argument("--keychain-account", help="macOS Keychain account of the key")
    execute.add_argument(
        "--keep-provider-secret",
        action="store_true",
        help=f"Keep the Secret {PROVIDER_SECRET} that the run writes",
    )
    build.add_argument("--cluster", required=True, help="Name of the kind cluster")
    recorded = commands.add_parser("record", help=record.__doc__)
    recorded.add_argument(
        "--published-images", type=Path, required=True, help="published-images.json"
    )
    recorded.add_argument("--source-ref", default=MAIN, help="The branch the images are from")
    recorded.add_argument("--repository", default="SchmiedmayerLab/heartwood")
    for command in (execute, recorded):
        command.add_argument("--context", required=True, help="kubectl context of the cluster")
    arguments = parser.parse_args()
    if arguments.command == "run" and bool(arguments.keychain_service) != bool(
        arguments.keychain_account
    ):
        parser.error("--keychain-service and --keychain-account go together")
    {"platform": platform, "record": record, "run": run}[arguments.command](arguments)


if __name__ == "__main__":
    main()
