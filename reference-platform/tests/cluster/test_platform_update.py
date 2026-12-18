# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""An update of the installed platform by a rollout, while a session runs an agent turn.

The first researcher's session in project demo runs a turn of the synthetic model whose
approved command runs for two minutes. ``gke_deployment.py rollout`` then runs from the
test machine with a kubeconfig of the cluster, as the rollout Job runs it with its
ServiceAccount, to a record of the installed images with another commit. The record names
each image as published images are named; on kind, an image of another repository is
copied to that name in the cluster's registry first. The test installs the record of the
deployed commit, which ``gke_deployment.py deploy --continuous-deployment`` writes, and
sets a commit on the release when it has none.

Once the rollout switched the drain of its hold on, the control service refuses a launch
and keeps the gateway in which the turn runs. Once the turn ended, it stops the gateway
with the reason ``update``, and the rollout upgrades the release. The release then names
the new commit, which the console reports, the credentials that the chart generated with
lookups are unchanged, the hold is gone and the record names the commit and the outcome.
A relaunch shows the completed turn, and the researcher continues the conversation with a
new worker.
"""

from __future__ import annotations

import json
import os
import secrets
import subprocess
import sys
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import console
import pytest
from browser import Browser, events_of, pending_group, poll
from identity import PLATFORM, delete, operation, probe
from kube import Cluster
from test_console_sign_in import _served
from test_gateway_lifetimes import Gateway, _command_script
from test_gke_deployment import gke_deployment
from test_hosted_gateways import _activity_from_control

pytestmark = pytest.mark.kind_only(
    "the test upgrades the installed release with a rollout from the test machine"
)

_ROOT = Path(__file__).resolve().parents[3]
_TOOL = _ROOT / "reference-platform/tools/gke_deployment.py"
_PUSH = _ROOT / "reference-platform/cluster/push-image.sh"
_ROUTE = "platform-route"
_MODEL = "synthetic-coder"
_PROJECT = "demo"
_RESEARCHER = "researcher-one"
# The command of the turn runs long enough for the checks under the hold.
_TURN_SECONDS = 120
_HOLD = "heartwood-update-hold"
_DEPLOYMENT = "heartwood-deployment"
_CONTROL = "system:serviceaccount:heartwood-platform:heartwood-control"
_RELEASE = "heartwood-platform"
# The chart values of each image of a record.
_INSTALLED = {
    "platform-services": ("images", "platformServices"),
    "sandbox-gateway": ("images", "openshellGateway"),
    "hosted-gateway": ("images", "hostedGateway"),
    "runtime": ("images", "modelRuntime"),
    "funnel": ("images", "funnel"),
    "litellm": ("images", "litellm"),
    "worker": ("control", "worker", "image"),
}


def _helm(cluster: Cluster, *arguments: str) -> str:
    result = subprocess.run(
        ["helm", "--kube-context", cluster.context, *arguments, "--namespace", PLATFORM],
        capture_output=True,
        text=True,
        timeout=1200,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout


def _values(cluster: Cluster) -> dict[str, Any]:
    values: dict[str, Any] = json.loads(
        _helm(cluster, "get", "values", _RELEASE, "--all", "--output=json")
    )
    return values


def _value(values: dict[str, Any], path: tuple[str, ...]) -> str:
    found: Any = values
    for key in path:
        found = found[key]
    assert isinstance(found, str), path
    return found


def _generated_secrets(cluster: Cluster) -> dict[str, dict[str, str]]:
    """The data of every Secret of the release, which the chart keeps with its lookups."""
    result = cluster.kubectl("get", "secrets", "--all-namespaces", "--output=json")
    assert result.returncode == 0, result.stderr
    return {
        f"{item['metadata']['namespace']}/{item['metadata']['name']}": item.get("data", {})
        for item in json.loads(result.stdout)["items"]
        if (item["metadata"].get("annotations") or {}).get("meta.helm.sh/release-name") == _RELEASE
    }


def _record(cluster: Cluster, values: dict[str, Any], commit: str) -> dict[str, Any]:
    """A record of the installed images under ``commit``, named as published images are.

    An image of another repository is copied to the record's name in the kind registry.
    """
    services = _value(values, _INSTALLED["platform-services"]).partition("@")[0]
    registry = services.removesuffix("/heartwood-platform-services")
    assert registry != services, services
    images: dict[str, dict[str, str]] = {}
    for name, path in _INSTALLED.items():
        repository, _, digest = _value(values, path).partition("@")
        named = f"{registry}/heartwood-{name}"
        if repository != named:
            cluster_name = cluster.context.removeprefix("kind-")
            copied = subprocess.run(
                ["bash", str(_PUSH), cluster_name, f"{repository}@{digest}", f"heartwood-{name}"],
                capture_output=True,
                text=True,
                timeout=900,
                check=False,
            )
            assert copied.returncode == 0, copied.stderr
            assert copied.stdout.strip() == f"{named}@{digest}", copied.stdout
        images[name] = {"repository": named, "tag": f"sha-{commit}", "digest": digest}
    # The rollout runs from the test machine, so the deployment image is never pulled.
    images[gke_deployment.publish_images.DEPLOYMENT] = {
        "repository": f"{registry}/heartwood-deployment",
        "tag": f"sha-{commit}",
        "digest": "sha256:" + "0" * 64,
    }
    record = {
        "commit": commit,
        "images": images,
        "worker_interpreter": values["control"]["modelRoute"]["binaries"][0],
    }
    gke_deployment.publish_images.parse_record(json.dumps(record))
    return record


def _hold(cluster: Cluster) -> dict[str, Any] | None:
    result = cluster.kubectl(
        "get", f"--namespace={PLATFORM}", "configmap", _HOLD, "--ignore-not-found", "-o", "json"
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout) if result.stdout.strip() else None


def _marker(cluster: Cluster) -> dict[str, str]:
    result = cluster.kubectl(
        "get", f"--namespace={_DEPLOYMENT}", "configmap", _DEPLOYMENT, "--output=json"
    )
    assert result.returncode == 0, result.stderr
    data: dict[str, str] = json.loads(result.stdout)["data"]
    return data


def _deployed_commit(browser: Browser) -> str:
    status, _, body = console.fetch(browser, f"{console.CONSOLE}/api/deployment")
    assert status == 200, body
    commit = json.loads(body)["commit"]
    assert isinstance(commit, str)
    return commit


@dataclass
class Update:
    """What the test observed before, during and after the rollout."""

    gateway: Gateway
    over: str
    record: dict[str, Any]
    commit_before: str
    secrets_before: dict[str, dict[str, str]] = field(repr=False)
    secrets_after: dict[str, dict[str, str]] = field(default_factory=dict, repr=False)
    hold: dict[str, str] = field(default_factory=dict)
    refusal: tuple[int, Any] = (0, None)
    busy: dict[str, Any] = field(default_factory=dict)
    stops_under_hold: list[dict[str, Any]] = field(default_factory=list)
    returncode: int | None = None
    log: str = ""


def _install_record(cluster: Cluster, over: str) -> None:
    """Install the record of the deployed commit that a deployment with rollouts writes."""
    existing = cluster.kubectl(
        "get", "namespace", _DEPLOYMENT, "--ignore-not-found", "--output=name"
    )
    assert existing.stdout.strip() == "", "the cluster already has a record of its deployment"
    cluster.apply(
        {"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": _DEPLOYMENT}},
        {
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "metadata": {"name": _DEPLOYMENT, "namespace": _DEPLOYMENT},
            "data": {"commit": over, "fingerprint": gke_deployment.cluster_fingerprint()},
        },
    )


def _start_turn(gateway: Gateway) -> None:
    """Start the turn and return once its approved command was dispatched to the worker."""
    gateway.start()
    gateway.connect(_ROUTE, _MODEL)
    gateway.command("chat", {"prompt": _command_script(_TURN_SECONDS)})
    group = gateway.wait(pending_group)
    gateway.command("approve", {"target_type": "action-set", "target_id": group})
    gateway.wait(lambda events: events_of(events, "action_dispatch.started"), timeout=600)


def _roll_out(update: Update, kubeconfig: Path, log: Path) -> subprocess.Popen[str]:
    environment = {
        **os.environ,
        "KUBECONFIG": str(kubeconfig),
        gke_deployment.ROLLOUT_RECORD: json.dumps(update.record),
        gke_deployment.ROLLOUT_OVER: update.over,
    }
    with log.open("w", encoding="utf-8") as output:
        return subprocess.Popen(
            [sys.executable, str(_TOOL), "rollout"],
            env=environment,
            stdout=output,
            stderr=subprocess.STDOUT,
            text=True,
        )


@pytest.fixture(scope="module")
def update(
    cluster: Cluster, probe_image: str, tmp_path_factory: pytest.TempPathFactory
) -> Iterator[Update]:
    directory = tmp_path_factory.mktemp("platform-update")
    kubeconfig = directory / "kubeconfig"
    flattened = cluster.kubectl(
        "config", "view", "--minify", "--flatten", "--context", cluster.context
    )
    assert flattened.returncode == 0, flattened.stderr
    # The file holds the cluster's administrator credentials.
    kubeconfig.touch(mode=0o600)
    kubeconfig.write_text(flattened.stdout, encoding="utf-8")
    rollout: subprocess.Popen[str] | None = None
    with probe(cluster, "hw-update-probe", probe_image) as pod:
        gateway = Gateway(Browser(cluster, pod, _RESEARCHER), _PROJECT)
        try:
            values = _values(cluster)
            over = str((values.get("deployment") or {}).get("commit") or "")
            if not gke_deployment._COMMIT.fullmatch(over):
                # The release names the commit that it runs, as published image values do.
                over = secrets.token_hex(20)
                _helm(
                    cluster,
                    "upgrade",
                    _RELEASE,
                    str(gke_deployment.CHART),
                    "--reuse-values",
                    "--set-string",
                    f"deployment.commit={over}",
                    "--wait",
                    "--timeout=10m",
                )
            _install_record(cluster, over)
            _served(gateway.browser)
            commit = secrets.token_hex(20)
            update = Update(
                gateway,
                over,
                _record(cluster, _values(cluster), commit),
                _deployed_commit(gateway.browser),
                _generated_secrets(cluster),
            )
            assert update.commit_before == over
            # The rollout waits until the chart's Gateway is programmed after the upgrade.
            programmed = cluster.kubectl(
                f"--namespace={PLATFORM}",
                "wait",
                "--for=condition=Programmed",
                "gateway/heartwood-sessions",
                "--timeout=120s",
            )
            assert programmed.returncode == 0, programmed.stderr
            _start_turn(gateway)
            log = directory / "rollout.log"
            running = _roll_out(update, kubeconfig, log)
            rollout = running

            def draining() -> dict[str, Any] | None:
                if running.poll() is not None:
                    raise AssertionError(log.read_text(encoding="utf-8"))
                hold = _hold(cluster)
                return hold if hold and hold["data"].get("drain") == "true" else None

            update.hold = poll("the drain of the update hold", draining, timeout=300)["data"]
            # The control service reads the hold: it refuses a launch, and the turn keeps
            # the gateway running through the drain.
            update.refusal = operation(cluster, pod, _RESEARCHER, "session.launch", "other")
            update.busy = _activity_from_control(cluster, gateway.name)
            update.stops_under_hold = gateway.platform_stops()

            def stopped() -> bool:
                if running.poll() is not None:
                    raise AssertionError(log.read_text(encoding="utf-8"))
                return gateway.pod_object() is None

            # The upgrade restarts the control service, so its journal is read afterwards.
            poll("the stop of the gateway", stopped, timeout=_TURN_SECONDS + 900)
            update.returncode = running.wait(timeout=2400)
            update.log = log.read_text(encoding="utf-8")
            update.secrets_after = _generated_secrets(cluster)
            yield update
        finally:
            if rollout is not None and rollout.poll() is None:
                # The rollout ends its command and releases the hold on SIGTERM.
                rollout.terminate()
                rollout.wait(timeout=120)
            cluster.kubectl(
                "delete", "namespace", _DEPLOYMENT, "--ignore-not-found", "--wait=false"
            )
            gateway.remove()
            # A launch that the hold did not refuse leaves a session to remove.
            status, answer = delete(cluster, pod, _RESEARCHER, "other")
            assert status == 200 or (status, answer) == (404, {"error": "no session"}), answer


def test_the_hold_refuses_launches_and_keeps_a_gateway_whose_turn_runs(update: Update) -> None:
    assert update.hold["holder"].startswith(f"rollout of {update.record['commit']}, started ")
    assert update.hold["drain"] == "true"
    status, answer = update.refusal
    assert status == 503, answer
    assert "the platform is being updated" in json.dumps(answer)
    assert update.busy["running_turns"] == 1, update.busy
    assert update.stops_under_hold == []


def test_the_gateway_stops_for_the_update_once_its_turn_ended(update: Update) -> None:
    stops = update.gateway.platform_stops()
    assert [(entry["outcome"], entry["reason"]) for entry in stops] == [
        ("accepted", "update"),
        ("applied", "update"),
    ]


def test_the_rollout_upgrades_the_release_to_the_new_commit(
    update: Update, cluster: Cluster
) -> None:
    assert update.returncode == 0, update.log
    commit = update.record["commit"]
    assert f"The platform runs commit {commit}." in update.log
    (last,) = json.loads(_helm(cluster, "history", _RELEASE, "--max=1", "--output=json"))
    assert (last["status"], last["description"]) == ("deployed", f"gke-rollout {commit}")
    values = _values(cluster)
    assert values["deployment"]["commit"] == commit
    for name, path in _INSTALLED.items():
        image = update.record["images"][name]
        assert _value(values, path) == f"{image['repository']}@{image['digest']}", name
    assert _hold(cluster) is None
    marker = _marker(cluster)
    assert marker["commit"] == commit
    assert json.loads(marker["rollout"]) == {"commit": commit, "outcome": "succeeded", "reason": ""}
    assert _deployed_commit(update.gateway.browser) == commit


def test_the_credentials_that_the_chart_generated_stay(update: Update) -> None:
    before, after = update.secrets_before, update.secrets_after
    assert before
    # The values stay out of the message; it names the Secrets and keys that changed.
    changed = sorted(
        f"{name}:{key}"
        for name in before.keys() | after.keys()
        for key in before.get(name, {}).keys() | after.get(name, {}).keys()
        if before.get(name, {}).get(key) != after.get(name, {}).get(key)
    )
    missing = sorted(before.keys() - after.keys())
    assert (changed, missing) == ([], [])


@pytest.mark.parametrize(("verb", "allowed"), [("get", True), ("update", False), ("delete", False)])
def test_the_control_service_only_reads_the_hold(
    cluster: Cluster, verb: str, allowed: bool
) -> None:
    result = cluster.kubectl(
        "auth",
        "can-i",
        verb,
        f"configmaps/{_HOLD}",
        f"--namespace={PLATFORM}",
        actor=_CONTROL,
    )
    assert result.stdout.strip() == ("yes" if allowed else "no"), result.stderr


def test_a_relaunch_continues_the_session_after_the_update(update: Update) -> None:
    gateway = update.gateway
    session = gateway.session
    gateway.start()
    assert gateway.session == session
    # The turn completed before the stop.
    executed = gateway.wait(lambda events: events_of(events, "tool.execution.recorded"))
    assert [event["payload"]["exit_code"] for event in executed] == [0]
    before = len(gateway.events())
    gateway.command("chat", {"prompt": "Write the synthetic route marker."})
    group = gateway.wait(lambda events: pending_group(events[before:]))
    gateway.command("approve", {"target_type": "action-set", "target_id": group})
    continued = gateway.wait(
        lambda events: [
            event
            for event in events_of(events[before:], "tool.execution.recorded")
            if event["payload"].get("exit_code") == 0
        ]
    )
    assert continued
