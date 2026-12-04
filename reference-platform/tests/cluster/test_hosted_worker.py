# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""A hosted session's worker on the model route.

The first researcher signs in through the Hub and starts the server of project small,
whose inference budget ends after two requests to the synthetic model. The gateway
discovers the route's models with its discovery key, and a worker runs an approved tool
call through the model route. The next turn exceeds the key's budget and ends with the
diagnostic, and deleting the server settles what the session incurred. In project demo,
an operator rotates the session's key: the attached worker fails, and the worker of the
next start uses the new key. The second researcher cannot start a server of project
small. Project other exercises model access withdrawn between worker launches, a local
runtime outage, and a pause that abandons a model request in flight: the session reports
the usage of the requests it received, and the settled spending also counts the abandoned
request once the provider completes it. The second researcher's demo session
exercises a partial model answer and retains its reservation while inference accounting
is incomplete.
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
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from hub import Browser, Server, error_codes, events_of, gateway_pods, pending_group
from identity import (
    CONTROL,
    FIRST,
    PLATFORM,
    SECOND,
    SESSIONS,
    launch_url,
    probe,
    request,
    researcher,
    secret,
    spawner_token,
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
        found = Browser(cluster, pod, "researcher-one")
        found.sign_in_to_hub()
        yield found


@pytest.fixture(scope="module")
def small(browser: Browser) -> Iterator[Server]:
    server = Server(browser, FIRST, "small")
    server.start()
    try:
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


def test_the_second_researcher_cannot_start_a_server_of_project_small(
    cluster: Cluster, probe_image: str
) -> None:
    with probe(cluster, "hw-worker-second", probe_image) as pod:
        second = Browser(cluster, pod, "researcher-two")
        second.sign_in_to_hub()
        status, _, page = second.get(f"/hub/spawn/{researcher(SECOND)}/small")
        assert 'value="small"' not in page
        # The Hub accepts the request and the spawn hook refuses the start.
        status, answer = second.hub_api("POST", f"/users/{researcher(SECOND)}/servers/small")
        assert status == 202, answer
        deadline = time.monotonic() + 120
        started: dict[str, Any] | None = None
        while time.monotonic() < deadline:
            status, user = second.hub_api("GET", f"/users/{researcher(SECOND)}")
            assert status == 200, user
            started = user["servers"].get("small")
            if started is None or not started["pending"]:
                break
            time.sleep(3)
        assert started is None or not started["ready"], started
        assert not [
            pod
            for pod in gateway_pods(cluster)
            if pod["metadata"]["labels"].get("hub.jupyter.org/username") == researcher(SECOND)
        ]


@pytest.fixture(scope="module")
def demo(browser: Browser) -> Iterator[Server]:
    server = Server(browser, FIRST, "demo")
    server.start()
    try:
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
    assert secret(cluster, SESSIONS, account, "model-discovery-key") != discovery

    before = len(demo.events())
    demo.command("chat", {"prompt": "Record the synthetic value after the rotation."})
    codes = demo.wait(lambda events: error_codes(events[before:]))
    assert codes, codes
    assert not events_of(demo.events()[before:], "tool.execution.recorded")

    demo.stop()
    demo.start()
    demo.connect(_ROUTE, _MODEL)
    _turn(demo, "Record the synthetic value with the rotated key.")


class _CaseServer(Server):
    """Own only the named server created for this case, including a partial start."""

    owner: str

    def registration(self) -> dict[str, Any] | None:
        status, user = self.browser.hub_api("GET", f"/users/{self.user}?include_stopped_servers=1")
        assert status == 200, status
        registered: dict[str, Any] | None = user["servers"].get(self.project)
        return registered

    def registered_session(self) -> str:
        # A spawn may fail before there is a gateway pod. Provisioning records the
        # subject/project session before creating its namespace.
        query = """
import json, sqlite3, sys
from pathlib import Path
db = json.loads(Path('/etc/heartwood-control/configuration.json').read_text())['database']
with sqlite3.connect(f'file:{db}?mode=ro', uri=True) as conn:
    row = conn.execute('SELECT id FROM session WHERE subject=? AND project_id=?',
                       sys.argv[1:]).fetchone()
    print(row[0] if row else 'absent')
"""
        result = self.browser.cluster.kubectl(
            "exec",
            "-i",
            f"--namespace={PLATFORM}",
            "statefulset/heartwood-control",
            "--",
            "/opt/heartwood-platform/.venv/bin/python",
            "-I",
            "-",
            self.subject,
            self.project,
            text_input=query,
        )
        identity = result.stdout.strip()
        if not result.returncode and identity == "absent":
            return ""
        if result.returncode or not re.fullmatch(r"[0-9a-f]{16}", identity):
            raise AssertionError("Could not identify the hosted test session")
        return identity

    def start(self) -> None:
        status, _ = self.browser.hub_api(
            "POST",
            f"/users/{self.user}/servers/{self.project}",
            {"profile": self.project, "test_owner": self.owner},
        )
        assert status in {201, 202}, status
        self.wait_started()

    def stop_retaining_session(self) -> None:
        self.stop()
        if not self.session:
            return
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
        raise AssertionError("Stopping the Hub server did not remove its worker pods")


@contextmanager
def _owned_server(server: _CaseServer, *, retain_session: bool = False) -> Iterator[_CaseServer]:
    if server.registration() is not None:
        raise AssertionError("The named test server is already registered")
    if server.registered_session():
        raise AssertionError("The test project already has a session")
    try:
        server.start()
        yield server
    finally:
        deadline = time.monotonic() + 300
        while True:
            registered = server.registration()
            if (
                not registered
                or (registered.get("user_options") or {}).get("test_owner") != server.owner
            ):
                break
            if not registered.get("pending"):
                if not server.session:
                    server.session = server.registered_session()
                if retain_session:
                    server.stop_retaining_session()
                else:
                    server.remove()
                break
            if time.monotonic() >= deadline:
                raise AssertionError("Owned server is still pending cleanup")
            time.sleep(3)


def _stop_other_servers(server: _CaseServer) -> None:
    """Stop the researcher's other servers before a case server starts.

    An idle server's session holds node resources, so the case server's sandboxes
    wait for its cull. That start outlasts the stage's cull timeout, which counts
    from the spawn request, and the culler then stops the case server.
    """
    browser = server.browser
    status, user = browser.hub_api("GET", f"/users/{server.user}")
    assert status == 200, status
    names = set(user.get("servers", {})) - {server.project}
    for name in names:
        status, _ = browser.hub_api("DELETE", f"/users/{server.user}/servers/{name}")
        assert status in {202, 204}, status
    deadline = time.monotonic() + 180
    while names:
        status, user = browser.hub_api("GET", f"/users/{server.user}")
        pods = [
            pod
            for pod in gateway_pods(browser.cluster)
            if pod["metadata"]["labels"].get("hub.jupyter.org/username") == server.user
            and pod["metadata"]["labels"].get("hub.jupyter.org/servername") in names
        ]
        if status == 200 and not names & set(user.get("servers", {})) and not pods:
            return
        if time.monotonic() >= deadline:
            raise AssertionError("The Hub did not stop the researcher's other servers")
        time.sleep(3)


@contextmanager
def _case_server(
    browser: Browser, subject: str, project: str, *, retain_session: bool = False
) -> Iterator[_CaseServer]:
    if not browser.cluster.context.startswith("kind-"):
        raise AssertionError("Hosted failure cases require the synthetic kind deployment")
    server = _CaseServer(browser, subject, project)
    server.owner = uuid4().hex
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
    result = cluster.kubectl("logs", f"--namespace={PLATFORM}", "deployment/llama-server")
    assert result.returncode == 0, "Could not read the local runtime observation"
    return result.stdout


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
    # The Hub start refreshes the session key. Withdraw its model access before the
    # next conversation launches a worker. The discovery key and saved model still
    # select the original route, so the refusal must occur on inference.
    assert cluster.context.startswith("kind-")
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
    # Deleting the server settles only after the abandoned request finished accounting,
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
        second.sign_in_to_hub()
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
            url = launch_url(SECOND, "demo")
            token = spawner_token(cluster)
            deadline = time.monotonic() + 120
            while True:
                status, _ = request(cluster, pod, "DELETE", url, token)
                if status == 204 or time.monotonic() >= deadline:
                    break
                assert status == 502, status
                time.sleep(5)
            assert status == 204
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
