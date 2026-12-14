# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""``heartwood platform`` against the console behind the Gateway.

The commands run in a pod of the hosted gateway image, which holds the Heartwood command
line, in heartwood-sessions, under a pseudo-terminal that Python's ``pty`` module opens,
as a person's terminal would. Routine commands use the in-memory mode in the pod.
Curl in a probe pod uses the cookie jar of a ``browser.Browser`` to confirm each device grant.
A browser with a live Keycloak session confirms the grant without the password.
values-kind.yaml sets the recent sign-in bound to 60 seconds.
"""

from __future__ import annotations

import json
import re
import subprocess
import tempfile
import time
from collections.abc import Callable, Iterator
from typing import Any
from uuid import uuid4

import console
import pytest
from browser import Browser
from console import CONSOLE
from identity import (
    CONTROL,
    FIRST,
    KEYCLOAK,
    PLATFORM,
    SECOND,
    SESSIONS,
    approve_device_code,
    console_token,
    device_sign_in,
    load_researcher_identifiers,
    probe,
    request,
    researcher,
)
from kube import PROBE_CA, Cluster
from test_console_sign_in import _bound, _served, _waiting_request

_ISSUER = f"{KEYCLOAK}/realms/heartwood"
_POD = "hw-platform-commands"
_PYTHON = "/opt/heartwood/.venv/bin/python"
# Runs the command under a pseudo-terminal and exits with its status.
_TERMINAL = "import os, pty, sys; sys.exit(os.waitstatus_to_exitcode(pty.spawn(sys.argv[1:])))"
# The newline after the address shows that the line arrived whole.
_VERIFICATION = re.compile(r"^Open (https://\S+)(?=\n)", re.MULTILINE)
_CODE = re.compile(r"^Open https://\S+\nand confirm the code \S+$", re.MULTILINE)
_PROMPT = "Type yes to confirm: "


@pytest.fixture(scope="module")
def pod(cluster: Cluster, probe_image: str) -> Iterator[str]:
    load_researcher_identifiers(cluster)
    with probe(cluster, "hw-platform-commands-probe", probe_image) as name:
        yield name


@pytest.fixture(scope="module")
def terminal(cluster: Cluster) -> Iterator[str]:
    """Run a pod of the hosted gateway image, the image that holds the command line."""
    result = cluster.kubectl(
        "get", f"--namespace={PLATFORM}", "configmap", "heartwood-control", "--output=json"
    )
    assert result.returncode == 0, result.stderr
    configuration = json.loads(json.loads(result.stdout)["data"]["configuration.json"])
    image = configuration["gateways"]["image"]
    pod = {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {"name": _POD, "namespace": SESSIONS},
        "spec": {
            "automountServiceAccountToken": False,
            "securityContext": {
                "runAsNonRoot": True,
                "runAsUser": 10001,
                "runAsGroup": 10001,
                "seccompProfile": {"type": "RuntimeDefault"},
            },
            "containers": [
                {
                    "name": "heartwood",
                    "image": image,
                    "command": ["sleep", "infinity"],
                    "securityContext": {
                        "allowPrivilegeEscalation": False,
                        "capabilities": {"drop": ["ALL"]},
                    },
                    "volumeMounts": [{"name": "platform-ca", "mountPath": "/etc/platform-ca"}],
                }
            ],
            "volumes": [{"name": "platform-ca", "configMap": {"name": PROBE_CA}}],
        },
    }
    try:
        cluster.apply(pod)
        ready = cluster.kubectl(
            "wait",
            f"--namespace={SESSIONS}",
            "--for=condition=Ready",
            "--timeout=300s",
            f"pod/{_POD}",
        )
        assert ready.returncode == 0, ready.stderr
        yield _POD
    finally:
        cluster.kubectl("delete", f"--namespace={SESSIONS}", f"pod/{_POD}", "--wait")


def _platform(
    cluster: Cluster,
    terminal: str,
    browser: Browser,
    *arguments: str,
    answer: str = "yes",
    pseudo_terminal: bool = True,
) -> tuple[int, str, bool]:
    """Run ``heartwood platform`` in the pod ``terminal``; confirm its code in ``browser``.

    Returns the exit status, the terminal output and whether Keycloak asked for the
    password at the confirmation.
    """
    command = [
        "kubectl",
        "--context",
        cluster.context,
        "exec",
        "--stdin",
        f"--namespace={SESSIONS}",
        terminal,
        "--",
        *([_PYTHON, "-I", "-c", _TERMINAL] if pseudo_terminal else []),
        "heartwood",
        "platform",
        *arguments,
        *([] if arguments[0] == "decide" else ["--ephemeral"]),
        "--console",
        CONSOLE,
        "--issuer",
        _ISSUER,
        "--client-id",
        "heartwood-cli",
        "--ca-file",
        "/etc/platform-ca/ca.crt",
    ]
    asked = False
    # kubectl appends, so a write never lands where the poll below last read.
    with tempfile.TemporaryFile("a+b") as output:
        process = subprocess.Popen(
            command, stdin=subprocess.PIPE, stdout=output, stderr=subprocess.STDOUT
        )

        def text() -> str:
            output.seek(0)
            return output.read().decode(errors="replace").replace("\r\n", "\n")

        try:
            assert process.stdin is not None
            approved = False
            deadline = time.monotonic() + 420
            # The answer is typed only once the prompt shows, as a person would, because
            # the command discards input typed ahead of its prompt.
            while process.poll() is None:
                assert time.monotonic() < deadline, f"the command did not finish: {_shown(text())}"
                found = _VERIFICATION.search(text())
                if found is not None and not approved:
                    approved = True
                    asked = approve_device_code(
                        cluster,
                        browser.pod,
                        found.group(1),
                        jar=browser.jar,
                        username=browser.username,
                    )
                if not process.stdin.closed and text().endswith(_PROMPT):
                    process.stdin.write(f"{answer}\n".encode())
                    process.stdin.close()
                time.sleep(1)
            if not process.stdin.closed:
                process.stdin.close()
            status = process.wait(timeout=30)
        finally:
            if process.poll() is None:
                process.kill()
        return status, text(), asked


def _shown(output: str) -> str:
    """Return the output without the verification URL and its user code."""
    return _CODE.sub("Open <verification URL> and confirm <code>", output)[-1500:]


def _until(description: str, check: Callable[[], bool], timeout: float) -> None:
    deadline = time.monotonic() + timeout
    while not check():
        assert time.monotonic() < deadline, f"{description} within {timeout} s"
        time.sleep(2)


def _journal(cluster: Cluster, pod: str) -> list[dict[str, Any]]:
    status, answer = request(
        cluster, pod, "GET", f"{CONTROL}/v1/journal", console_token(cluster, pod)
    )
    assert status == 200, answer
    entries = answer["entries"]
    assert isinstance(entries, list)
    return entries


def test_a_change_without_a_terminal_is_refused_before_the_sign_in(
    cluster: Cluster, pod: str, terminal: str
) -> None:
    browser = Browser(cluster, pod, "researcher-one")
    status, output, _ = _platform(cluster, terminal, browser, "stop", "demo", pseudo_terminal=False)
    assert status == 1, _shown(output)
    assert "standard input is not one. Nothing was changed." in output
    assert _VERIFICATION.search(output) is None


def test_a_researcher_reviews_submits_and_finds_their_own_request(
    cluster: Cluster, pod: str, terminal: str
) -> None:
    browser = Browser(cluster, pod, "researcher-two")
    _served(browser)
    project = f"requested-{uuid4().hex[:8]}"
    status, output, _ = _platform(
        cluster,
        terminal,
        browser,
        "request",
        "project.request",
        project,
        "--billing-attribution-ref",
        "synthetic-billing",
        "--policy-ref",
        "synthetic-policy",
    )
    assert status == 0, _shown(output)
    receipt = re.search(
        r"Request ([0-9]+) is waiting for a decision \(operation ([0-9a-f-]+)\)\.", output
    )
    assert receipt is not None, _shown(output)
    number, operation = receipt.groups()
    try:
        assert "An administrator decides this request." in output
        assert "Proposal expires" in output
        assert "Change sent to the platform:" in output
        status, listed, _ = _platform(cluster, terminal, browser, "requests", "--own")
        assert status == 0, _shown(listed)
        assert f"{number}  project.request in {project}  operation {operation}" in listed
        (entry,) = [item for item in _journal(cluster, pod) if item["operation_id"] == operation]
        assert entry["actor"] == researcher(SECOND)
        assert entry["channel"] == "cli"
        assert entry["outcome"] == "waiting"
        assert entry["session"] is None
        assert entry["operation"] == {
            "kind": "project.request",
            "project": project,
            "billing_attribution_ref": "synthetic-billing",
            "policy_ref": "synthetic-policy",
        }
        assert re.fullmatch(r"[0-9a-f]{64}", entry["proposal_sha256"])
    finally:
        withdrawn, answer = request(
            cluster,
            pod,
            "POST",
            f"{CONTROL}/v1/requests/withdrawals",
            console_token(cluster, pod, "researcher-two"),
            {"operation_id": str(uuid4()), "target_operation_id": operation},
        )
        assert withdrawn == 200, answer
        assert answer["request"]["state"] == "withdrawn"


def test_the_command_line_lists_launches_stops_and_deletes_a_session(
    cluster: Cluster, pod: str, terminal: str
) -> None:
    browser = Browser(cluster, pod, "researcher-one")
    _served(browser)
    token = device_sign_in(cluster, pod, username="researcher-one", scope="openid svc-console")[
        "access_token"
    ]

    def demo() -> dict[str, Any]:
        status, answer = request(cluster, pod, "GET", f"{CONSOLE}/api/projects", token)
        assert status == 200, answer
        (project,) = [item for item in answer["projects"] if item["project_id"] == "demo"]
        assert isinstance(project, dict)
        return project

    before = max((entry["sequence"] for entry in _journal(cluster, pod)), default=-1)
    started = time.monotonic()
    status, output, asked = _platform(cluster, terminal, browser, "projects")
    assert status == 0, _shown(output)
    # A browser without a Keycloak session asks for the password.
    assert asked
    assert re.search(r"^demo  (Researcher|Owner)  ", output, re.MULTILINE), _shown(output)
    if demo()["session"] is not None:
        status, output, _ = _platform(cluster, terminal, browser, "delete", "demo")
        assert status == 0, _shown(output)
    assert demo()["session"] is None

    (launch,) = demo()["operations"]
    status, output, asked = _platform(cluster, terminal, browser, "launch", "demo")
    assert status == 0, _shown(output)
    # The live Keycloak session confirms the code without the password.
    assert not asked
    for effect in launch["effects"]:
        assert f"  - {effect}" in output
    assert 'Operation sent to the platform: {"kind":"session.launch","project":"demo"}' in output
    assert "The launch was accepted." in output
    session = demo()["session"]["session_id"]
    _until("the session runs", lambda: demo()["session"]["state"] == "running", 600)

    status, output, _ = _platform(cluster, terminal, browser, "sessions")
    assert status == 0, _shown(output)
    assert f"demo  Running  {session}" in output
    assert f"https://{session}.sessions.heartwood.test" in output

    status, output, _ = _platform(cluster, terminal, browser, "stop", "demo", answer="no")
    assert status == 0, _shown(output)
    assert "Nothing was changed." in output
    assert demo()["session"]["state"] == "running"
    status, output, _ = _platform(cluster, terminal, browser, "stop", "demo")
    assert status == 0, _shown(output)
    assert "The session was stopped." in output
    _until("the session stops", lambda: demo()["session"]["state"] == "stopped", 120)
    status, output, _ = _platform(cluster, terminal, browser, "delete", "demo")
    assert status == 0, _shown(output)
    assert "The session was deleted." in output
    assert demo()["session"] is None
    print(f"launch to delete through the command line: {time.monotonic() - started:.0f} s")

    entries = [
        entry
        for entry in _journal(cluster, pod)
        if entry["sequence"] > before
        and entry["actor"] == researcher(FIRST)
        and entry["operation"].get("project") == "demo"
    ]
    kinds = {entry["operation"]["kind"] for entry in entries}
    assert {"session.launch", "session.stop", "session.delete"} <= kinds, entries
    assert {entry["channel"] for entry in entries} == {"cli"}, entries


def test_a_decision_with_an_old_sign_in_is_refused_until_a_fresh_one(
    cluster: Cluster, pod: str, terminal: str
) -> None:
    bound = _bound(cluster)
    browser = Browser(cluster, pod, "researcher-one")
    _served(browser)
    console.sign_in(browser)
    waiting = _waiting_request(cluster, pod)
    time.sleep(bound + 2)

    # The device grant reuses the browser's old Keycloak session, so its sign-in is old.
    status, output, asked = _platform(cluster, terminal, browser, "decide", str(waiting), "deny")
    assert status == 1, _shown(output)
    assert not asked
    assert "A decision needs a recent sign-in." in output
    assert f"Request {waiting}: allocation.request in demo" in output
    assert f'for request {waiting}: {{"decision":"deny"}}' in output
    assert "The platform refused the change: the sign-in is older" in output
    assert f"Sign in again at {CONSOLE}/oauth/sign-in?fresh=1, which asks for your password" in (
        output.replace("\n", " ")
    )

    # The console's fresh sign-in renews the Keycloak session's sign-in time, which the
    # next device grant in that browser carries.
    console.sign_in(browser, fresh=True)
    status, output, asked = _platform(cluster, terminal, browser, "decide", str(waiting), "deny")
    assert status == 0, _shown(output)
    assert not asked
    assert f"Request {waiting} is denied." in output

    entries = [entry for entry in _journal(cluster, pod) if entry["request"] == waiting]
    assert [(entry["outcome"], entry["channel"]) for entry in entries] == [
        ("refused", "cli"),
        ("denied", "cli"),
    ], entries
