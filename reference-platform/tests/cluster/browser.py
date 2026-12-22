# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""A researcher's browser at the console and at the Heartwood gateways of their sessions.

The browser is curl with one cookie jar in a probe pod of heartwood-sessions, whose DNS
sends the console's host and every session host to the Gateway's data plane. Passwords
and capabilities travel on standard input or in files that only the probe reads, never
on a command line. A ``Server`` is one researcher's session in a project, which the
control service launches with ``session.launch`` and serves at the session's own host.
"""

from __future__ import annotations

import html
import json
import re
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit
from uuid import uuid4

from identity import PLATFORM, SESSIONS, curl, operation, private_file, secret
from kube import Cluster

SESSION_LABEL = "heartwood.platform/session"
DOMAIN = "sessions.heartwood.test"
# The control service's refusal of a confirmation whose review no longer holds.
STALE_REVIEW = "the proposal is missing or stale; review the operation again"


def poll[T](describe: str, check: Callable[[], T | None], timeout: float = 240) -> T:
    """Call ``check`` every three seconds until it returns a true value."""
    deadline = time.monotonic() + timeout
    while True:
        found = check()
        if found:
            return found
        if time.monotonic() > deadline:
            raise AssertionError(f"{describe} did not happen within {timeout:g} s")
        time.sleep(3)


@dataclass
class Browser:
    """One researcher's browser, with its own cookies."""

    cluster: Cluster
    pod: str
    username: str
    jar: str = field(default_factory=lambda: f"/scratch/{secrets.token_hex(8)}.cookies")
    # The password of an account that the chart did not create; otherwise its Secret's.
    password: str | None = field(default=None, repr=False)

    def get(self, url: str, *extra: str) -> tuple[int, str, str]:
        """Request a page without following redirects; return status, Location and body."""
        output = curl(
            self.cluster,
            self.pod,
            "--cookie",
            self.jar,
            "--cookie-jar",
            self.jar,
            "--header",
            "Sec-Fetch-Mode: navigate",
            "--header",
            "Sec-Fetch-Dest: document",
            *extra,
            "--write-out",
            "\n%{http_code} %{redirect_url}",
            url,
        )
        body, _, last = output.rpartition("\n")
        status, _, location = last.partition(" ")
        return int(status), location, body

    def cookie(self, name: str) -> str:
        result = self.cluster.kubectl(
            "exec", f"--namespace={SESSIONS}", self.pod, "--", "cat", self.jar
        )
        if result.returncode:
            raise AssertionError("Could not read the browser cookie jar")
        for line in result.stdout.splitlines():
            parts = line.split("\t")
            if len(parts) == 7 and parts[5] == name:
                return parts[6]
        raise AssertionError(f"no cookie {name}")

    def keycloak(self, location: str) -> str:
        """Sign in at the Keycloak page behind ``location``; return the callback URL."""
        status, redirect, page = self.get(location)
        if status == 302:
            # Keycloak already holds this browser's sign-in and returns at once.
            return redirect
        assert status == 200, status
        form = re.search(r'<form[^>]*id="kc-form-login"[^>]*action="([^"]+)"', page)
        if form is None:
            raise AssertionError("Missing login form")
        password = self.password or secret(
            self.cluster, PLATFORM, "keycloak-researchers", self.username
        )
        output = curl(
            self.cluster,
            self.pod,
            "--cookie",
            self.jar,
            "--cookie-jar",
            self.jar,
            "--data",
            "@-",
            "--write-out",
            "\n%{http_code} %{redirect_url}",
            html.unescape(form.group(1)),
            text_input=urlencode({"username": self.username, "password": password}),
        )
        status_text, _, callback = output.rpartition("\n")[2].partition(" ")
        assert status_text == "302", status_text
        return callback

    def sign_in_to_gateway(self, base: str) -> tuple[int, str, str]:
        """Sign in at the gateway at origin ``base``; return the gateway's callback answer."""
        status, location, _ = self.get(f"{base}/")
        assert status in {302, 303, 307}, status
        status, location, _ = self.get(location)
        assert status in {302, 303, 307}, status
        expected = f"{base}/oauth_callback"
        assert parse_qs(urlsplit(location).query).get("redirect_uri") == [expected]
        callback = self.keycloak(location)
        assert callback.partition("?")[0] == expected
        return self.get(callback, "--header", "Sec-Fetch-Site: cross-site")

    def launch(self, base: str) -> str:
        """Sign in at a gateway and exchange the launch token for a capability."""
        status, location, _ = self.sign_in_to_gateway(base)
        assert status in {302, 303}, status
        token = parse_qs(urlsplit(location).fragment)["launch"][0]
        status, answer = self.api(base, "POST", "/launch", None, {"token": token})
        assert status == 200, status
        capability = answer["capability"]
        if not isinstance(capability, str):
            raise AssertionError("Invalid gateway capability response")
        return capability

    def api(
        self,
        base: str,
        method: str,
        path: str,
        capability: str | None,
        body: dict[str, Any] | None = None,
        max_time: int = 60,
        headers: tuple[str, ...] = (),
        extra: tuple[str, ...] = (),
    ) -> tuple[int, Any]:
        """Call the API of the gateway at origin ``base``, waiting at most ``max_time`` s.

        ``extra`` are further curl arguments, such as ``--path-as-is``.
        """
        lines = ["Accept: application/json", *headers]
        if capability is not None:
            lines.append(f"X-Heartwood-Capability: {capability}")
        if body is not None:
            lines.append("Content-Type: application/json")
        with private_file(self.cluster, self.pod, "\n".join(lines)) as written:
            arguments = [
                "--cookie",
                self.jar,
                "--cookie-jar",
                self.jar,
                "--request",
                method,
                "--header",
                f"@{written}",
                "--write-out",
                "\n%{http_code}",
                *extra,
            ]
            if body is not None:
                arguments += ["--data-binary", "@-"]
            output = curl(
                self.cluster,
                self.pod,
                *arguments,
                base + path,
                text_input=json.dumps(body) if body is not None else "",
                max_time=max_time,
            )
        text, _, status = output.rpartition("\n")
        try:
            return int(status), json.loads(text)
        except ValueError:
            return int(status), text[:300]


def gateway_pods(cluster: Cluster, session: str | None = None) -> list[dict[str, Any]]:
    selector = SESSION_LABEL if session is None else f"{SESSION_LABEL}={session}"
    result = cluster.kubectl(
        "get", f"--namespace={SESSIONS}", "pods", f"--selector={selector}", "--output=json"
    )
    assert result.returncode == 0, result.stderr
    items: list[dict[str, Any]] = json.loads(result.stdout)["items"]
    return items


def enable_mcp_service(
    api: Callable[[str, str, dict[str, Any]], tuple[int, Any]],
    server_id: str,
    origin: str,
    tools: tuple[str, ...],
) -> dict[str, Any]:
    """Discover and select exact tool definitions, then enable the research service."""
    path = f"/settings/mcp-servers/{server_id}"
    status, answer = api(
        "POST",
        "/settings/mcp-servers",
        {"server_id": server_id, "label": server_id, "url": f"{origin}/mcp"},
    )
    assert status == 200, answer
    status, tested = api("POST", f"{path}/test", {})
    assert status == 200, tested
    assert isinstance(tested, dict)
    digests = {tool["name"]: tool["sha256"] for tool in tested["tools"]}
    chosen = [{"name": name, "sha256": digests[name]} for name in tools]
    status, answer = api("PUT", f"{path}/tools", {"tools": chosen})
    assert status == 200, answer
    status, answer = api("PUT", f"{path}/enabled", {"enabled": True})
    assert status == 200, answer
    (server,) = [server for server in answer["servers"] if server["server_id"] == server_id]
    assert server["enabled"] is True
    assert {tool["name"]: tool["sha256"] for tool in server["tools"]} == {
        name: digests[name] for name in tools
    }
    assert set(server["enabled_tools"]) == {tool["worker_tool"] for tool in server["tools"]}
    return tested


@dataclass
class Server:
    """A researcher's session in a project, with the gateway that the control service runs."""

    browser: Browser
    project: str
    session: str = ""
    origin: str = ""
    capability: str = field(default="", repr=False)
    conversation: str = ""
    # The seconds from the launch operation until the route served the session host.
    startup_seconds: float = 0.0
    session_domain: str = field(default=DOMAIN, kw_only=True)

    @property
    def base(self) -> str:
        return self.origin

    @property
    def name(self) -> str:
        return f"hw-gw-{self.session}"

    def operation(self, kind: str) -> tuple[int, Any]:
        """Send a session operation of the browser's researcher with a new console token."""
        return operation(
            self.browser.cluster, self.browser.pod, self.browser.username, kind, self.project
        )

    def launch(self) -> tuple[int, Any]:
        """Send a launch, reviewed once more when its review went stale.

        A launch's review names the gateway pod, so a pod that appeared or disappeared
        between the review and the confirmation makes the review stale.
        """
        status, answer = self.operation("session.launch")
        if (status, answer) == (409, {"error": STALE_REVIEW}):
            status, answer = self.operation("session.launch")
        return status, answer

    def start(self) -> None:
        """Launch the gateway, wait until it serves, and sign in."""
        started = time.monotonic()
        status, answer = self.launch()
        assert status == 200, answer
        self.session = answer["session"]
        self.origin = answer["origin"]
        assert self.origin == f"https://{self.session}.{self.session_domain}"
        self.wait_served()
        self.startup_seconds = time.monotonic() - started
        self.capability = self.browser.launch(self.origin)

    def wait_served(self) -> None:
        """Wait until the gateway pod is ready and the route serves the session host."""
        cluster = self.browser.cluster
        poll(
            "the gateway pod becoming ready",
            lambda: (
                cluster.kubectl(
                    "wait",
                    f"--namespace={SESSIONS}",
                    "--for=condition=Ready",
                    f"pod/{self.name}",
                    "--timeout=10s",
                ).returncode
                == 0
            ),
            timeout=600,
        )

        def served() -> bool:
            try:
                status, _, _ = self.browser.get(f"{self.origin}/")
            except AssertionError:
                return False
            return status in {302, 303, 307}

        # The data plane applies a new route after a few seconds.
        poll("the route serving the session host", served)

    def stop(self) -> None:
        """Stop the gateway and wait until its pod is gone."""
        status, answer = self.operation("session.stop")
        assert status == 200, answer
        poll("the stopped pod's removal", lambda: self.pod_object() is None, timeout=180)

    def remove(self) -> None:
        """Delete the session and wait until its pod, Secret, claim and namespace are gone.

        A missing session is answered with 404, which counts as removed.
        """
        status, answer = self.operation("session.delete")
        assert status == 200 or (status, answer) == (404, {"error": "no session"}), answer
        if self.session:
            poll("the session's removal", lambda: not self._session_objects(), timeout=300)

    def _session_objects(self) -> list[str]:
        """The gateway pods, Secret and claim of the session that still exist."""
        cluster = self.browser.cluster
        result = cluster.kubectl(
            "get",
            f"--namespace={SESSIONS}",
            "pods",
            f"--selector={SESSION_LABEL}={self.session}",
            "--output=name",
        )
        assert result.returncode == 0, result.stderr
        named = cluster.kubectl(
            "get",
            f"--namespace={SESSIONS}",
            f"secret/hw-gw-{self.session}",
            f"persistentvolumeclaim/hw-home-{self.session}",
            "--output=name",
            "--ignore-not-found",
        )
        assert named.returncode == 0, named.stderr
        namespace = cluster.kubectl(
            "get", f"namespace/hw-s-{self.session}", "--output=name", "--ignore-not-found"
        )
        if namespace.returncode:
            raise AssertionError("Could not verify worker namespace removal")
        return [*result.stdout.split(), *named.stdout.split(), *namespace.stdout.split()]

    def pod_object(self) -> dict[str, Any] | None:
        """The gateway pod, or None when it does not exist.

        Another failure of kubectl is tried once more before it fails the test.
        """
        for attempt in range(2):
            result = self.browser.cluster.kubectl(
                "get", f"--namespace={SESSIONS}", "pod", self.name, "--output=json"
            )
            if result.returncode == 0:
                found: dict[str, Any] = json.loads(result.stdout)
                return found
            if "NotFound" in result.stderr:
                return None
            assert attempt == 0, result.stderr
            time.sleep(3)
        raise AssertionError("unreachable")

    def uid(self) -> str | None:
        found = self.pod_object()
        return None if found is None else str(found["metadata"]["uid"])

    def api(
        self, method: str, path: str, body: dict[str, Any] | None = None, max_time: int = 60
    ) -> tuple[int, Any]:
        return self.browser.api(self.base, method, path, self.capability, body, max_time)

    def connect(self, route: str, model: str) -> dict[str, Any]:
        """Select a model of the route and create a conversation."""
        status, catalog = self.api(
            "POST", "/settings/models/catalog", {"connection_id": route, "refresh": True}
        )
        assert status == 200, status
        status, _ = self.api(
            "POST", "/settings/models/connect", {"connection_id": route, "model_id": model}
        )
        assert status == 200, status
        self.create_conversation()
        if not isinstance(catalog, dict):
            raise AssertionError("Invalid model catalog response")
        return catalog

    def create_conversation(self) -> None:
        status, created = self.api("POST", "/sessions", {"title": "Model route"})
        assert status == 201, status
        self.conversation = created["session_id"]

    def command(self, kind: str, payload: dict[str, Any], max_time: int = 600) -> None:
        body = {
            "schema_version": "heartwood.session-command.v1",
            "command_id": f"{self.conversation}-{kind}-{uuid4().hex}",
            "session_id": self.conversation,
            "kind": kind,
            "created_at": datetime.now(UTC).isoformat(),
            "payload": payload,
        }
        # A command can start the session's worker before it answers.
        status, _ = self.api("POST", f"/sessions/{self.conversation}/commands", body, max_time)
        assert status == 200, status

    def snapshot(self) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        """Return the conversation's events and the gateway's projection of them."""
        status, answer = self.api("GET", f"/sessions/{self.conversation}/events")
        assert status == 200, status
        return answer["events"], answer["projection"]

    def events(self) -> list[dict[str, Any]]:
        return self.snapshot()[0]

    def wait(self, found: Callable[[list[dict[str, Any]]], Any], timeout: float = 420) -> Any:  # noqa: ANN401
        """Read the conversation's events until ``found`` returns a value."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            events = self.events()
            result = found(events)
            if result:
                return result
            time.sleep(3)
        raise AssertionError("Timed out waiting for the conversation observation")


def events_of(events: list[dict[str, Any]], kind: str) -> list[dict[str, Any]]:
    return [event for event in events if event["kind"] == kind]


def pending_group(events: list[dict[str, Any]]) -> str | None:
    """Return the first action set that waits for the researcher's decision."""
    resolved = {
        event["payload"].get("group_id") for event in events_of(events, "confirmation.resolved")
    }
    for event in events_of(events, "confirmation.requested"):
        group = event["payload"].get("request", {}).get("group_id")
        if group and group not in resolved:
            return str(group)
    return None


def error_codes(events: list[dict[str, Any]]) -> list[str]:
    return [str(event["payload"].get("code")) for event in events_of(events, "error.recorded")]
