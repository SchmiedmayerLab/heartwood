# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""A hosted session's worker on the model route.

The first researcher launches a session of project small with ``session.launch`` and a
console token and signs in at the session's host. The project's inference budget ends
after two requests to the synthetic model. The gateway discovers the route's models with
its discovery key, and a worker runs an approved tool call through the model route. The
next turn exceeds the key's budget and ends with the diagnostic, and deleting the
session settles what it incurred. In project demo, an operator rotates the session's
key: the attached worker fails, and the worker of the next launch uses the new key. The
second researcher's launch in project small is refused and prepares no session. Project
other exercises model access withdrawn between worker launches, a local runtime outage,
and a pause that abandons a model request in flight: the session reports the usage of
the requests it received, and the settled spending also counts the abandoned request
once the provider completes it. The second researcher's demo session exercises a partial
model answer and retains its reservation while inference accounting is incomplete.
"""

from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from browser import Browser, Server, error_codes, events_of, gateway_pods, pending_group
from identity import (
    CONTROL,
    FIRST,
    PLATFORM,
    SECOND,
    SESSIONS,
    console_token,
    delete,
    operation,
    probe,
    request,
    researcher,
    secret,
)
from kube import Cluster
from test_local_model import LOCAL, _scale
from test_model_route import WORKER_ROUTES, Proxy
from test_model_route import proxy as proxy

_ROUTE = "platform-route"
_MODEL = "synthetic-coder"
# The synthetic model's command, which the researcher approves.
_COMMAND = "printf synthetic-route > /workspace/synthetic-route.txt"


@pytest.fixture(scope="module")
def browser(cluster: Cluster, probe_image: str) -> Iterator[Browser]:
    with probe(cluster, "hw-worker-browser", probe_image) as pod:
        yield Browser(cluster, pod, "researcher-one")


@pytest.fixture(scope="module")
def small(browser: Browser) -> Iterator[Server]:
    server = Server(browser, "small")
    try:
        server.start()
        yield server
    finally:
        server.remove()


def test_the_gateway_discovers_the_route_models_with_its_discovery_key(small: Server) -> None:
    catalog = small.connect(_ROUTE, _MODEL)

    models = {item["model_id"]: item for item in catalog["models"]}
    assert _MODEL in models
    declared = models[_MODEL]
    assert declared["availability"] == "available"
    assert (declared["context_window"], declared["supports_tools"]) == (32_768 + 1_024, True)
    status, settings = small.api("GET", "/settings/models")
    assert status == 200, settings
    assert settings["active_profile"] == _ROUTE


def test_an_approved_tool_call_runs_in_the_worker_through_the_model_route(
    small: Server, cluster: Cluster
) -> None:
    small.command("chat", {"prompt": "Record the synthetic value."})

    group = small.wait(pending_group)
    requested = [
        event
        for event in events_of(small.events(), "confirmation.requested")
        if event["payload"]["request"]["group_id"] == group
    ]
    assert _COMMAND in json.dumps(requested)
    # The worker runs in the session namespace on the Kubernetes driver.
    pods = cluster.kubectl(
        "get",
        f"--namespace=hw-s-{small.session}",
        "pods",
        "--selector=heartwood.role=worker",
        "--output=json",
    )
    assert json.loads(pods.stdout)["items"], pods.stderr
    if record := os.environ.get("PUBLISHED_IMAGE_RECORD"):
        # The observation reads the image manifests from the content store of each kind
        # node, which is a Docker container.
        assert cluster.on_kind, "published images are observed only on kind nodes"
        # The approval pauses the worker while all six production containers are running.
        subprocess.run(
            [
                sys.executable,
                str(Path(__file__).resolve().parents[2] / "tools/qualification_images.py"),
                "observe",
                "--context",
                cluster.context,
                "--stage",
                os.environ["QUALIFICATION_STAGE"],
                "--run",
                os.environ["GITHUB_RUN_ID"],
                "--attempt",
                os.environ["GITHUB_RUN_ATTEMPT"],
                "--session",
                small.session,
                "--record",
                record,
                "--evidence",
                str(Path(record).with_name("observed-images.json")),
                "--commit",
                os.environ["GITHUB_SHA"],
            ],
            check=True,
        )
    small.command("approve", {"target_type": "action-set", "target_id": group})

    # The execution names the approved call; it records no command or output.
    calls = set(re.findall(r'"tool_call_id": "([^"]+)"', json.dumps(requested)))
    (execution,) = small.wait(lambda events: events_of(events, "tool.execution.recorded"))
    assert execution["payload"]["tool_call_id"] in calls
    assert (execution["payload"]["tool_name"], execution["payload"]["exit_code"]) == ("terminal", 0)
    finished = small.wait(
        lambda events: [
            event
            for event in events_of(events, "agent_message.emitted")
            if "synthetic model route completed" in json.dumps(event["payload"])
        ]
    )
    assert finished
    assert not error_codes(small.events())


def test_budget_exhaustion_is_answered_with_the_diagnostic(small: Server) -> None:
    before = len(small.events())
    small.command("chat", {"prompt": "Record the synthetic value again."})

    small.wait(
        lambda events: any(
            event["payload"]["status"] == "error"
            for event in events_of(events[before:], "agent.lifecycle.updated")
        )
    )
    codes = error_codes(_settled_events(small)[before:])

    # The exhausted inference key produces only the quota diagnostic for this turn.
    assert "HW-AGENT-009" in codes, codes
    assert not {"HW-AGENT-010", "HW-AGENT-011"} & set(codes), codes


def test_settlement_records_the_spending_above_the_key_budget(
    small: Server, cluster: Cluster
) -> None:
    session = small.session
    small.remove()
    deadline = time.monotonic() + 300
    rows = "[]"
    while time.monotonic() < deadline:
        rows = _reservation_rows(cluster, session)
        if "settled" in rows:
            break
        time.sleep(5)
    ((state, amount, incurred, estimated),) = ast.literal_eval(rows)
    assert state == "settled"
    assert Decimal(estimated) == 0
    # Two requests of 0.00125 each; the key's budget was the reservation minus one
    # request's maximum cost, 32768 input tokens at 0.50 and 1024 output tokens at 1.50
    # per million.
    assert float(incurred) == pytest.approx(0.0025)
    assert float(incurred) > float(amount) - 0.017920


def _reservation_rows(cluster: Cluster, session: str) -> str:
    query = (
        "import sqlite3,sys;"
        "c=sqlite3.connect('file:/var/lib/heartwood-control/control.sqlite3?mode=ro',uri=True);"
        'print(c.execute("SELECT state, amount, incurred, estimated FROM reservation'
        ' WHERE holder=?",'
        "(sys.argv[1],)).fetchall())"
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
    assert result.returncode == 0, "Could not read the inference reservation"
    return result.stdout.strip()


def test_the_second_researcher_cannot_launch_a_session_of_project_small(
    cluster: Cluster, probe_image: str
) -> None:
    with probe(cluster, "hw-worker-second", probe_image) as pod:
        before = _gateway_objects(cluster)
        status, answer = operation(cluster, pod, "researcher-two", "session.launch", "small")
        assert (status, answer) == (403, {"error": "not a member of the project"})
        # The refused launch prepares no session: no registry entry and no gateway objects.
        assert _registered_session(cluster, SECOND, "small") == ""
        assert _gateway_objects(cluster) == before


def _gateway_objects(cluster: Cluster) -> set[str]:
    """The gateway pods and gateway Secrets in the sessions namespace."""
    secrets = cluster.kubectl("get", f"--namespace={SESSIONS}", "secrets", "--output=name")
    assert secrets.returncode == 0, secrets.stderr
    names = {name for name in secrets.stdout.split() if name.startswith("secret/hw-gw-")}
    return names | {f"pod/{pod['metadata']['name']}" for pod in gateway_pods(cluster)}


def _registered_session(cluster: Cluster, subject: str, project: str) -> str:
    """The registry's session of a researcher in a project, or an empty string."""
    query = """
import json, sqlite3, sys
from pathlib import Path
db = json.loads(Path('/etc/heartwood-control/configuration.json').read_text())['database']
with sqlite3.connect(f'file:{db}?mode=ro', uri=True) as conn:
    row = conn.execute('SELECT id FROM session WHERE subject=? AND project_id=?',
                       sys.argv[1:]).fetchone()
    print(row[0] if row else 'absent')
"""
    result = cluster.kubectl(
        "exec",
        "-i",
        f"--namespace={PLATFORM}",
        "statefulset/heartwood-control",
        "--",
        "/opt/heartwood-platform/.venv/bin/python",
        "-I",
        "-",
        subject,
        project,
        text_input=query,
    )
    identity = result.stdout.strip()
    if not result.returncode and identity == "absent":
        return ""
    if result.returncode or not re.fullmatch(r"[0-9a-f]{16}", identity):
        raise AssertionError("Could not identify the hosted test session")
    return identity


def _projects(browser: Browser) -> list[dict[str, Any]]:
    """The researcher's projects in the control service's projection."""
    cluster, pod = browser.cluster, browser.pod
    token = console_token(cluster, pod, browser.username)
    status, answer = request(cluster, pod, "GET", f"{CONTROL}/v1/projects", token)
    assert status == 200, status
    projects: list[dict[str, Any]] = answer["projects"]
    return projects


@pytest.fixture(scope="module")
def demo(browser: Browser) -> Iterator[Server]:
    server = Server(browser, "demo")
    try:
        server.start()
        yield server
    finally:
        server.remove()


def _turn(server: Server, prompt: str) -> None:
    before = len(server.events())
    server.command("chat", {"prompt": prompt})
    group = server.wait(lambda events: pending_group(events[before:]))
    server.command("approve", {"target_type": "action-set", "target_id": group})
    server.wait(lambda events: events_of(events[before:], "tool.execution.recorded"))


def test_a_rotated_key_fails_the_attached_worker_and_reaches_the_next_one(
    demo: Server, cluster: Cluster
) -> None:
    demo.connect(_ROUTE, _MODEL)
    _turn(demo, "Record the synthetic value.")
    account = f"hw-gw-{demo.session}"
    discovery = secret(cluster, SESSIONS, account, "model-discovery-key")

    token = cluster.kubectl(
        "create",
        "token",
        "heartwood-operator",
        f"--namespace={PLATFORM}",
        "--audience=heartwood-control",
    ).stdout.strip()
    status, answer = request(
        cluster,
        demo.browser.pod,
        "POST",
        f"{CONTROL}/v1/researchers/{researcher(FIRST)}/projects/demo/model-key",
        token,
    )
    assert status == 200, answer
    assert answer == {"session": demo.session}
    rotated = secret(cluster, SESSIONS, account, "model-discovery-key") != discovery
    assert rotated, "the gateway's model discovery key was not rotated"

    before = len(demo.events())
    demo.command("chat", {"prompt": "Record the synthetic value after the rotation."})
    codes = demo.wait(lambda events: error_codes(events[before:]))
    assert codes, codes
    assert not events_of(demo.events()[before:], "tool.execution.recorded")

    demo.stop()
    demo.start()
    demo.connect(_ROUTE, _MODEL)
    _turn(demo, "Record the synthetic value with the rotated key.")


@dataclass
class _CaseServer(Server):
    """Own only the session that this case launches, including a partial launch."""

    subject: str = ""

    def registration(self) -> dict[str, Any] | None:
        """The project's session in the control service's projection, or None."""
        (project,) = [
            item for item in _projects(self.browser) if item["project_id"] == self.project
        ]
        session: dict[str, Any] | None = project["session"]
        return session

    def registered_session(self) -> str:
        # A launch may fail before there is a gateway pod. The control service records
        # the subject/project session before it creates the session's namespace.
        return _registered_session(self.browser.cluster, self.subject, self.project)

    def stop_retaining_session(self) -> None:
        self.stop()
        deadline = time.monotonic() + 180
        while time.monotonic() < deadline:
            workers = self.browser.cluster.kubectl(
                "get",
                "pods",
                "--all-namespaces",
                f"--field-selector=metadata.namespace=hw-s-{self.session}",
                "--selector=heartwood.role=worker",
                "--output=name",
            )
            assert workers.returncode == 0, "Could not observe the session's workers"
            if not workers.stdout.strip():
                return
            time.sleep(3)
        raise AssertionError("Stopping the session did not remove its worker pods")


@contextmanager
def _owned_server(server: _CaseServer, *, retain_session: bool = False) -> Iterator[_CaseServer]:
    """Launch the case session and clean up only that session.

    The project has no session before the launch, so a session that the registry holds
    afterwards is this case's, unless the launch answered with another one.
    """
    if server.registration() is not None:
        raise AssertionError("The test project already has a session")
    if server.registered_session():
        raise AssertionError("The test project already has a registry session")
    try:
        server.start()
        yield server
    finally:
        found = server.registered_session()
        if found and server.session in {"", found}:
            server.session = found
            if retain_session:
                server.stop_retaining_session()
            else:
                server.remove()


def _stop_other_servers(server: _CaseServer) -> None:
    """Stop the researcher's other running sessions before a case session launches.

    A running session's gateway holds node resources, which the case session's sandboxes
    would otherwise wait for.
    """
    for project in _projects(server.browser):
        session = project["session"]
        if project["project_id"] == server.project or session is None:
            continue
        if session["state"] != "stopped":
            Server(server.browser, project["project_id"], session=session["session_id"]).stop()


# The models of the fixture values, which the failure cases stop, withdraw or interrupt.
_FIXTURE_MODELS = {_MODEL, LOCAL}


def synthetic_models(configuration: dict[str, Any]) -> bool:
    """Whether the control service's configuration routes only the fixture models."""
    models = configuration["inference"]["models"]
    return {model["name"] for model in models} == _FIXTURE_MODELS


def _require_synthetic_deployment(cluster: Cluster) -> None:
    """Refuse a failure case on a platform that serves other models than the fixtures."""
    config = cluster.kubectl(
        "get", f"--namespace={PLATFORM}", "configmap/heartwood-control", "--output=json"
    )
    assert config.returncode == 0, "Could not read the control service's configuration"
    configuration = json.loads(json.loads(config.stdout)["data"]["configuration.json"])
    if not synthetic_models(configuration):
        raise AssertionError("Hosted failure cases require the synthetic fixture models")


@contextmanager
def _case_server(
    browser: Browser, subject: str, project: str, *, retain_session: bool = False
) -> Iterator[_CaseServer]:
    _require_synthetic_deployment(browser.cluster)
    server = _CaseServer(browser, project, subject=subject)
    _stop_other_servers(server)
    with _owned_server(server, retain_session=retain_session) as started:
        yield started


@pytest.fixture
def other(browser: Browser) -> Iterator[Server]:
    with _case_server(browser, FIRST, "other") as server:
        yield server


@pytest.fixture
def local_outage_server(browser: Browser) -> Iterator[Server]:
    # The local-outage test runs in its own workflow step, the last on its cluster. A
    # request that fails during the outage can settle only after the proxy's receipt
    # grace period, so disposing of the cluster removes the session.
    with _case_server(browser, FIRST, "other", retain_session=True) as server:
        yield server


def _failed_turn(events: list[dict[str, Any]], conversation: str) -> tuple[str, ...]:
    """Evaluate only a terminal snapshot from this conversation."""
    if any(event["session_id"] != conversation for event in events):
        raise AssertionError("Unexpected conversation in the event stream")
    lifecycle = events_of(events, "agent.lifecycle.updated")
    codes = tuple(error_codes(events))
    if not lifecycle or lifecycle[-1]["payload"]["status"] != "error" or not codes:
        return ()
    if any(
        events_of(events, kind)
        for kind in ("tool_call.proposed", "confirmation.requested", "tool.execution.recorded")
    ):
        raise AssertionError("A failed turn requested or executed a tool")
    if any(
        "synthetic model route completed" in json.dumps(event["payload"])
        for event in events_of(events, "agent_message.emitted")
    ):
        raise AssertionError("A failed turn reported successful completion")
    if not any(
        event["payload"]["phase"] == "active"
        for event in events_of(events, "worker_attempt.recorded")
    ):
        raise AssertionError("Missing active worker in the failed conversation")
    return codes


def _revoked_turn(events: list[dict[str, Any]], conversation: str) -> bool:
    codes = _failed_turn(events, conversation)
    if codes and ("HW-AGENT-011" not in codes or "HW-AGENT-012" in codes):
        raise AssertionError("Revoked model produced the wrong terminal diagnostic")
    return bool(codes)


def _settled_events(server: Server) -> list[dict[str, Any]]:
    """Read the conversation once its gateway has recorded the final callbacks."""
    deadline = time.monotonic() + 420
    while time.monotonic() < deadline:
        status, answer = server.api("GET", f"/sessions/{server.conversation}/events?settled=true")
        if status == 200:
            events: list[dict[str, Any]] = answer["events"]
            return events
        if status != 409 or answer != {"error": "session execution is still settling"}:
            raise AssertionError(f"Could not observe the settled conversation ({status})")
        time.sleep(3)
    raise AssertionError("Timed out waiting for the conversation to settle")


def _settled_failure(server: Server) -> list[dict[str, Any]]:
    server.wait(lambda events: bool(_failed_turn(events, server.conversation)))
    events = _settled_events(server)
    if not _failed_turn(events, server.conversation):
        raise AssertionError("Missing failure after execution settled")
    return events


def _require_model_denial(server: Server, events: list[dict[str, Any]]) -> None:
    if not _revoked_turn(events, server.conversation):
        raise AssertionError("Missing settled revocation")
    attempts = [
        e["payload"]["intent"]
        for e in events_of(events, "worker_attempt.recorded")
        if e["payload"]["phase"] == "active"
    ]
    if len(attempts) != 1 or attempts[0]["session_id"] != server.conversation:
        raise AssertionError("Expected one active attempt for the denied conversation")
    attempt = str(UUID(attempts[0]["attempt_id"]))
    native = str(UUID(attempts[0]["conversation_id"]))
    sources = []
    for event in events_of(events, "error.recorded"):
        payload = event["payload"]
        match = re.fullmatch(r"openhands:([a-fA-F0-9-]+):error", payload.get("source_event_id", ""))
        if payload.get("code") == "HW-AGENT-011" and match:
            sources.append(match[1])
    if not sources:
        raise AssertionError("Missing native source of the model diagnostic")
    cluster = server.browser.cluster
    namespace = f"--namespace=hw-s-{server.session}"
    pods = cluster.kubectl(
        "get",
        namespace,
        "pods",
        f"--selector=heartwood.role=worker,heartwood.attempt={attempt}",
        "--output=name",
    )
    names = pods.stdout.split()
    if pods.returncode or len(names) != 1:
        raise AssertionError("Could not identify the denied conversation's worker")
    result = cluster.kubectl(
        "exec",
        "-i",
        namespace,
        names[0],
        "-c",
        "agent",
        "--",
        "/opt/heartwood/.venv/bin/python",
        "-I",
        "-",
        native,
        _MODEL,
        *sources,
        text_input=Path(__file__).with_name("model_denial.py").read_text(),
    )
    if result.returncode or result.stdout != "model-access-denial-verified\n":
        raise AssertionError("Missing model-access denial from the diagnostic's native event")


def _interruption_marker(nonce: str) -> str:
    return "interrupt-" + hashlib.sha256(nonce.encode("ascii")).hexdigest()


def _require_interruption(log: str, nonce: str) -> None:
    marker = _interruption_marker(nonce)
    if not any(line.endswith(f"Received synthetic probe {marker}") for line in log.splitlines()):
        raise AssertionError("Missing synthetic backend request observation")
    if not any(line.endswith(f"_InterruptedAnswerError: {marker}") for line in log.splitlines()):
        raise AssertionError("Missing backend interruption for the submitted request")


def _successful_control(server: Server, prompt: str) -> None:
    _turn(server, prompt)
    server.wait(
        lambda events: [
            event
            for event in events_of(events, "agent_message.emitted")
            if "synthetic model route completed" in json.dumps(event["payload"])
        ]
    )


def _local_runtime_logs(cluster: Cluster) -> str:
    # Model output can contain incomplete UTF-8. The runtime's timing marker is ASCII.
    result = cluster.kubectl(
        "logs", f"--namespace={PLATFORM}", "deployment/llama-server", decode_errors="replace"
    )
    assert result.returncode == 0, "Could not read the local runtime observation"
    return result.stdout


def test_local_runtime_log_observation_accepts_partial_utf8(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    kubectl = tmp_path / "kubectl"
    kubectl.write_text(
        f"#!{sys.executable}\n"
        "import sys\n"
        'sys.stdout.buffer.write(b"generated bytes: \\x81\\nslot total time = 20 ms\\n")\n',
        encoding="utf-8",
    )
    kubectl.chmod(0o700)
    monkeypatch.setenv("PATH", str(tmp_path), prepend=os.pathsep)

    assert _local_runtime_logs(Cluster("fixture")).count("total time =") == 1


def test_a_stopped_local_runtime_fails_the_hosted_worker_without_fallback(
    local_outage_server: Server, proxy: Proxy
) -> None:
    other = local_outage_server
    cluster = other.browser.cluster
    config = cluster.kubectl(
        "get", f"--namespace={PLATFORM}", "configmap/heartwood-control", "--output=json"
    )
    assert config.returncode == 0, "Could not read the qualified native worker route"
    settings = json.loads(json.loads(config.stdout)["data"]["configuration.json"])
    assert settings["hosted"]["model_route"]["model"] == LOCAL
    catalog = other.connect(_ROUTE, LOCAL)
    (local,) = [item for item in catalog["models"] if item["model_id"] == LOCAL]
    assert local["availability"] == "available"
    runtime = _local_runtime_logs(cluster)
    slot_context = re.search(r"\bn_ctx_slot = (\d+)", runtime)
    assert slot_context is not None, "Local runtime did not report its slot context"
    assert int(slot_context[1]) >= local["context_window"]

    other.command("chat", {"prompt": "Say hello."})
    other.wait(lambda events: events_of(events, "agent_message.emitted") or error_codes(events))
    healthy = _settled_events(other)
    assert not error_codes(healthy), "Local inference must work before the outage"
    before = events_of(healthy, "agent_message.emitted")
    assert before, "The worker did not receive a local completion"
    completed_inference = "total time ="
    assert _local_runtime_logs(cluster).count(completed_inference) > runtime.count(
        completed_inference
    ), "The healthy turn did not complete at the local runtime"

    nonce = uuid4().hex
    try:
        _scale(cluster, 0)
        other.command("chat", {"prompt": f"Test local inference. synthetic:interrupt:{nonce}"})
        events = _settled_failure(other)
        assert set(error_codes(events)) == {"HW-AGENT-012"}
        assert events_of(events, "agent_message.emitted") == before
        assert any(
            re.fullmatch(
                r"openhands:[a-fA-F0-9-]+:error", event["payload"].get("source_event_id", "")
            )
            for event in events_of(events, "error.recorded")
        ), "Provider diagnostic must come from a native worker event"
        # The proxy still serves the synthetic model while the pinned local route fails.
        key = proxy.generate([_MODEL], WORKER_ROUTES, 1.0)
        try:
            status, reply = proxy.chat(key, _MODEL)
            assert status == 200, status
            assert reply["choices"][0]["message"]["content"] == "This is the synthetic model."
        finally:
            proxy.call(proxy.master, "POST", "/key/delete", {"keys": [key]})
        result = cluster.kubectl("logs", f"--namespace={PLATFORM}", "deployment/synthetic-model")
        assert result.returncode == 0, "Could not read the alternative model observation"
        if f"Received synthetic probe {_interruption_marker(nonce)}" in result.stdout:
            raise AssertionError("The local turn reached the alternative model")
    finally:
        _scale(cluster, 1)


def test_a_revoked_model_is_refused_in_the_next_hosted_worker(
    other: Server, cluster: Cluster
) -> None:
    other.connect(_ROUTE, _MODEL)
    _successful_control(other, "Record the synthetic value before revocation.")
    session = other.session
    other.stop()
    other.start()
    assert other.session == session
    # A launch refreshes the session key. Withdraw its model access before the
    # next conversation launches a worker. The discovery key and saved model still
    # select the original route, so the refusal must occur on inference.
    _require_synthetic_deployment(cluster)
    restrict = """
import json, sqlite3, ssl, sys
from pathlib import Path
import httpx
from heartwood_platform.control.litellm import LiteLLM

config = json.loads(Path('/etc/heartwood-control/configuration.json').read_text())
settings = config['inference']
assert {model['name'] for model in settings['models']} == {'synthetic-coder', 'local-model'}
with sqlite3.connect(f"file:{config['database']}?mode=ro", uri=True) as db:
    (token,) = db.execute('SELECT token FROM session_key WHERE session=? AND settled IS NULL',
                          (sys.argv[1],)).fetchone()
trust = ssl.create_default_context(cafile=config['sessions']['platform_ca_file'])
master = Path(settings['master_key_file']).read_text().strip()
with httpx.Client(base_url=settings['litellm_url'], verify=trust,
                  headers={'Authorization': 'Bearer ' + master}) as client:
    proxy = LiteLLM(client, lambda: master)
    proxy.update_key(token, models=['local-model'])
    info = client.post('/v2/key/info', json={'keys': [token]})
    info.raise_for_status()
    if [row['models'] for row in info.json()['info']] != [['local-model']]:
        sys.exit(1)
print("model-policy-verified")
"""
    result = cluster.kubectl(
        "exec",
        "-i",
        f"--namespace={PLATFORM}",
        "statefulset/heartwood-control",
        "--",
        "/opt/heartwood-platform/.venv/bin/python",
        "-I",
        "-",
        session,
        text_input=restrict,
    )
    if result.returncode or result.stdout != "model-policy-verified\n":
        raise AssertionError("Could not restrict the test session model key")
    other.connect(_ROUTE, _MODEL)
    other.command("chat", {"prompt": "Record the synthetic value after revocation."})
    _require_model_denial(other, _settled_failure(other))
    # Relaunch refreshes the same key's model list. The same model must work again.
    other.stop()
    other.start()
    assert other.session == session
    other.connect(_ROUTE, _MODEL)
    _successful_control(other, "Record the synthetic value after restoring model access.")


def _usage(server: Server) -> dict[str, Any]:
    """Return the session's model usage once its gateway has recorded the final callbacks."""
    _settled_events(server)
    _, projection = server.snapshot()
    usage = projection["usage"]
    if not isinstance(usage, dict):
        raise AssertionError("The settled conversation reports no model usage")
    return usage


def _wait_for_held_stream(cluster: Cluster, marker: str) -> None:
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline:
        logs = cluster.kubectl("logs", f"--namespace={PLATFORM}", "deployment/synthetic-model")
        assert logs.returncode == 0, "Could not read the synthetic backend observation"
        if f"Synthetic settlement probe is holding {marker}" in logs.stdout:
            return
        time.sleep(1)
    raise AssertionError("The worker's model request did not reach the synthetic backend")


def _wait_for_worker_spend(cluster: Cluster, proxy: Proxy, session: str, amount: float) -> None:
    query = """
import json, sqlite3, sys
from pathlib import Path
db = json.loads(Path('/etc/heartwood-control/configuration.json').read_text())['database']
with sqlite3.connect(f'file:{db}?mode=ro', uri=True) as conn:
    (token,) = conn.execute('SELECT token FROM session_key WHERE session=? AND settled IS NULL',
                            (sys.argv[1],)).fetchone()
print(token)
"""
    result = cluster.kubectl(
        "exec",
        "-i",
        f"--namespace={PLATFORM}",
        "statefulset/heartwood-control",
        "--",
        "/opt/heartwood-platform/.venv/bin/python",
        "-I",
        "-",
        session,
        text_input=query,
    )
    if result.returncode:
        raise AssertionError("Could not identify the session's worker key")
    token = result.stdout.strip()
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        status, info = proxy.call(proxy.master, "GET", f"/key/info?key={token}")
        assert status == 200, status
        if info["info"]["spend"] >= amount - 1e-9:
            return
        time.sleep(1)
    raise AssertionError("The worker key did not record the abandoned request")


def test_a_paused_hosted_turn_reports_usage_and_settles_its_abandoned_model_call(
    browser: Browser, cluster: Cluster, proxy: Proxy
) -> None:
    with _case_server(browser, FIRST, "other") as server:
        session = server.session
        server.connect(_ROUTE, _MODEL)
        _successful_control(server, "Record the synthetic value before the pause.")
        # One turn is two requests: the terminal call and the finish call.
        usage = _usage(server)
        assert (usage["callCount"], usage["promptTokens"], usage["completionTokens"]) == (
            2,
            2_000,
            1_000,
        )

        # The backend holds the next answer after its first chunk, and the pause interrupts
        # the worker's request while it waits.
        marker = uuid4().hex
        before = len(server.events())
        server.command(
            "chat", {"prompt": f"Record the value later. synthetic:settlement:hold:{marker}"}
        )
        _wait_for_held_stream(cluster, marker)
        server.command("pause", {})
        # The provider then completes the abandoned request, as a hosted model would,
        # before the synthetic backend's hold of 300 seconds ends the stream without usage.
        key = proxy.generate([_MODEL], WORKER_ROUTES, 1.0)
        try:
            status, _ = proxy.call(
                key,
                "POST",
                "/v1/chat/completions",
                {
                    "model": _MODEL,
                    "messages": [
                        {"role": "user", "content": f"synthetic:settlement:release:{marker}"}
                    ],
                },
            )
            assert status == 200, status
        finally:
            proxy.call(proxy.master, "POST", "/key/delete", {"keys": [key]})
        # The key admits one request at a time; it records the abandoned request's cost
        # when that request has ended.
        _wait_for_worker_spend(cluster, proxy, session, 0.00125 * 3)
        paused = _settled_events(server)[before:]
        assert events_of(paused, "session.paused")
        assert not events_of(paused, "confirmation.requested")
        assert not events_of(paused, "tool.execution.recorded")
        assert not error_codes(paused), error_codes(paused)
        _, projection = server.snapshot()
        assert projection["lifecycle"]["status"] == "paused"
        # The session reports no usage for the request it abandoned.
        assert _usage(server) == usage

        # A chat continues the paused session through the same route.
        _successful_control(server, "Record the synthetic value after the pause.")
        usage = _usage(server)
        assert (usage["callCount"], usage["promptTokens"], usage["completionTokens"]) == (
            4,
            4_000,
            2_000,
        )
    # Deleting the session settles only after the abandoned request finished accounting,
    # and the settled spending includes it: five requests of 0.00125 each, all with the
    # provider's usage, so nothing is estimated.
    deadline = time.monotonic() + 300
    rows = _reservation_rows(cluster, session)
    while "settled" not in rows and time.monotonic() < deadline:
        time.sleep(5)
        rows = _reservation_rows(cluster, session)
    ((state, _, incurred, estimated),) = ast.literal_eval(rows)
    assert state == "settled"
    assert float(incurred) == pytest.approx(0.00125 * 5)
    assert Decimal(estimated) == 0


def test_an_interrupted_hosted_answer_cannot_request_or_execute_a_tool(
    cluster: Cluster, probe_image: str
) -> None:
    with probe(cluster, "hw-worker-interrupted", probe_image) as pod:
        second = Browser(cluster, pod, "researcher-two")
        with _case_server(second, SECOND, "demo") as interrupted:
            interrupted.connect(_ROUTE, _MODEL)
            nonce = uuid4().hex
            interrupted.command(
                "chat", {"prompt": f"Record the synthetic value. synthetic:interrupt:{nonce}"}
            )
            _settled_failure(interrupted)
            result = cluster.kubectl(
                "logs", f"--namespace={PLATFORM}", "deployment/synthetic-model"
            )
            if result.returncode:
                raise AssertionError("Could not read the synthetic backend observation")
            _require_interruption(result.stdout, nonce)

            # The proxy charges each lost response the model's largest request, so deletion
            # settles once those estimates are applied, within the receipt grace period.
            deadline = time.monotonic() + 120
            while True:
                status, answer = delete(cluster, pod, "researcher-two", "demo")
                if status == 200 or time.monotonic() >= deadline:
                    break
                assert status == 502, (status, answer)
                time.sleep(5)
            assert status == 200, answer
            ((state, amount, incurred, estimated),) = ast.literal_eval(
                _reservation_rows(cluster, interrupted.session)
            )
            assert state == "settled"
            # The worker's client retries an interrupted answer, and each admitted attempt
            # is completed to the largest request: 32768 input tokens at 0.50 and 1024
            # output tokens at 1.50 per million. The total stays within the reservation.
            result = cluster.kubectl(
                "logs", f"--namespace={PLATFORM}", "deployment/synthetic-model"
            )
            assert result.returncode == 0, "Could not read the synthetic backend observation"
            marker = f"Received synthetic probe {_interruption_marker(nonce)}"
            attempts = sum(line.endswith(marker) for line in result.stdout.splitlines())
            assert attempts >= 1
            worst_case = 0.01792
            assert 0 < float(estimated) <= attempts * worst_case * (1 + 1e-9)
            assert attempts * worst_case * (1 - 1e-9) <= float(incurred) <= float(amount)
            assert interrupted.registered_session() == ""
