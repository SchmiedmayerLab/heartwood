# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""Platform commands against a synthetic provider and console API."""

from __future__ import annotations

import argparse
import json
import logging
import ssl
import termios
import traceback
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import parse_qs
from uuid import UUID

import httpcore
import httpx
import pytest

from heartwood.cli import _build_parser, main
from heartwood.cli._identity import _client
from heartwood.cli._platform_credentials import (
    PlatformCredentialError,
    _system_backend,
    platform_credentials,
)
from heartwood.schemas.platform_projection import SESSION_STATE_LABELS, SESSION_STATES

_ISSUER = "https://id.example.test/realms/research"
_CONSOLE = "https://console.example.test"
_TOKEN = "synthetic.console.token"
_REFRESH = "synthetic.refresh"
_ROTATED = "synthetic.rotated"
_PROJECTION = json.loads(
    (
        Path(__file__).parents[3]
        / "fixtures"
        / "synthetic"
        / "platform-contract"
        / "platform-projection.json"
    ).read_text(encoding="utf-8")
)
_REQUEST = {
    "request": 7,
    "requester": "r0123456789abcdef0123456789abcdef",
    "operation_id": "op-1",
    "project_id": "demo",
    "channel": "agent",
    "session": "s1",
    "kind": "allocation.set",
    "change": {"kind": "allocation.set", "project": "demo", "category": "compute", "amount": "5"},
    "deciding_role": "administrator",
    "basis": {},
    "registry_revision": 3,
    "state": "waiting",
    "status": "queued",
    "reason": None,
    "submitted_at": "2026-12-10T10:00:00+00:00",
    "expires_at": "2026-12-17T10:00:00+00:00",
    "stale": False,
    "current": None,
    "decisions": ["approve", "deny"],
}
_REQUEST_NOW = datetime(2026, 12, 14, 12, tzinfo=UTC)
_REQUEST_DIGEST = "b" * 64
_MEMBER = "r" + "a" * 32


def _request_offer(kind: str, deciding_role: str = "administrator") -> dict[str, str]:
    return {"kind": kind, "deciding_role": deciding_role}


class _Keyring:
    priority = 1.0

    def __init__(self) -> None:
        self.values: dict[tuple[str, str], str] = {}
        self.calls: list[str] = []
        self.fail: str | None = None

    def _record(self, operation: str) -> None:
        self.calls.append(operation)
        if self.fail == operation:
            raise RuntimeError(_REFRESH)

    def get_password(self, service: str, username: str) -> str | None:
        self._record("read")
        return self.values.get((service, username))

    def set_password(self, service: str, username: str, password: str) -> None:
        if self.fail == "add-after-delete":
            self.values.pop((service, username), None)
            self.calls.append("write")
            raise RuntimeError(password)
        self._record("write")
        self.values[service, username] = password

    def delete_password(self, service: str, username: str) -> None:
        self._record("delete")
        del self.values[service, username]


class _Platform:
    """A provider that approves each device grant at the first poll, and the console API."""

    def __init__(self) -> None:
        self.device_forms: list[dict[str, str]] = []
        self.refresh_forms: list[dict[str, str]] = []
        self.keyring = _Keyring()
        self.issuer = _ISSUER
        self.authorization_endpoint: str | None = None
        self.endpoint: str | None = None
        self.verification_uri: str | None = None
        self.device_token: str | None = _REFRESH
        self.device_access_token = _TOKEN
        self.expected_access_token = _TOKEN
        self.refresh_answer = httpx.Response(
            200, json={"access_token": _TOKEN, "token_type": "Bearer", "refresh_token": _ROTATED}
        )
        self.calls: list[tuple[str, str, str | None, bytes]] = []
        self.projection: Any = json.loads(json.dumps(_PROJECTION))
        self.requests: list[dict[str, Any]] = [dict(_REQUEST)]
        self.own_requests: list[dict[str, Any]] = []
        self.administration: dict[str, Any] = {
            "schema_version": "heartwood.platform-administration.v1",
            "observed_at": _REQUEST_NOW.isoformat(),
            "researcher": _REQUEST["requester"],
            "administrator": False,
            "administration": True,
            "unit": "USD",
            "changes": [],
            "request_kinds": [_request_offer("project.request")],
            "projects": [
                {
                    "project_id": "demo",
                    "role": "researcher",
                    "members": [{"researcher": _MEMBER, "role": "researcher"}],
                    "budgets": [],
                    "changes": [],
                    "invitations": [],
                    "request_kinds": [
                        _request_offer("member.invite", "owner"),
                        _request_offer("member.remove", "owner"),
                        _request_offer("role.set", "owner"),
                        _request_offer("allocation.request"),
                    ],
                }
            ],
        }
        self.proposal_updates: dict[str, Any] = {}
        self.receipt_updates: dict[str, Any] = {}
        self.submission_answer: httpx.Response | BaseException | None = None
        self.answer: httpx.Response | None = None
        # What an applied operation reported, which only the decision's answer carries.
        self.reported: dict[str, Any] = {}
        self.now = 0.0

    def clock(self) -> SimpleNamespace:
        def sleep(seconds: float) -> None:
            self.now += seconds

        return SimpleNamespace(monotonic=lambda: self.now, sleep=sleep)

    def handle(self, request: httpx.Request) -> httpx.Response:
        if request.url.host == httpx.URL(self.issuer).host:
            return self._provider(request)
        authorization = request.headers.get("authorization")
        self.calls.append((request.method, request.url.path, authorization, request.content))
        if authorization != f"Bearer {self.expected_access_token}":
            return httpx.Response(401, json={"error": "authentication failed"})
        if request.method == "POST" and self.answer is not None:
            return self.answer
        if request.url.path == "/api/projects":
            return httpx.Response(200, json=self.projection)
        if request.url.path == "/api/administration":
            return httpx.Response(200, json=self.administration)
        if request.url.path == "/api/requests/proposals":
            change = json.loads(request.content)["change"]
            role = self.request_decider(change)
            return httpx.Response(
                200,
                json={
                    "schema_version": "heartwood.platform-change.v1",
                    "kind": change["kind"],
                    "project_id": change["project"],
                    "change": change,
                    "effects": ["A person reviews the requested change."],
                    "deciding_role": role,
                    "registry_revision": 3,
                    "basis": {"decider": role},
                    "proposed_at": _REQUEST_NOW.isoformat(),
                    "valid_until": (_REQUEST_NOW + timedelta(minutes=15)).isoformat(),
                    "proposal_sha256": _REQUEST_DIGEST,
                    **self.proposal_updates,
                },
            )
        if request.url.path == "/api/requests":
            if request.method == "POST":
                if isinstance(self.submission_answer, BaseException):
                    raise self.submission_answer
                if self.submission_answer is not None:
                    return self.submission_answer
                body = json.loads(request.content)
                change = body["change"]
                role = self.request_decider(change)
                return httpx.Response(
                    200,
                    json={
                        **_REQUEST,
                        "operation_id": body["operation_id"],
                        "kind": change["kind"],
                        "project_id": change["project"],
                        "change": change,
                        "deciding_role": role,
                        "basis": {"decider": role},
                        "channel": "cli",
                        "session": None,
                        **self.receipt_updates,
                    },
                )
            if request.url.params.get("own") == "true":
                return httpx.Response(200, json={"requests": self.own_requests})
            return httpx.Response(200, json={"requests": self.requests})
        if request.url.path == "/api/operations":
            return httpx.Response(
                200, json={"sequence": 4, "outcome": "applied", "proposal_sha256": "a" * 64}
            )
        if request.url.path == "/api/requests/7/decision":
            decision = json.loads(request.content)["decision"]
            state = "applied" if decision == "approve" else "denied"
            return httpx.Response(200, json={**_REQUEST, "state": state, **self.reported})
        return httpx.Response(404, json={"error": "not found"})

    def request_decider(self, change: dict[str, str]) -> str:
        if change["kind"] == "project.request":
            offers = self.administration["request_kinds"]
        else:
            project = next(
                item
                for item in self.administration["projects"]
                if item["project_id"] == change["project"]
            )
            offers = project["request_kinds"]
        return str(
            next(offer["deciding_role"] for offer in offers if offer["kind"] == change["kind"])
        )

    def _provider(self, request: httpx.Request) -> httpx.Response:
        name = request.url.path.rsplit("/", 1)[-1]
        if name == "openid-configuration":
            return httpx.Response(
                200,
                json={
                    "issuer": self.issuer,
                    "device_authorization_endpoint": self.authorization_endpoint
                    or f"{self.issuer}/device",
                    "token_endpoint": self.endpoint or f"{self.issuer}/token",
                },
            )
        form = {key: values[0] for key, values in parse_qs(request.content.decode()).items()}
        if name == "device":
            self.device_forms.append(form)
            return httpx.Response(
                200,
                json={
                    "device_code": "synthetic-device-code",
                    "user_code": "WDJB-MJHT",
                    "verification_uri_complete": (
                        self.verification_uri or f"{self.issuer}/activate?user_code=WDJB-MJHT"
                    ),
                    "expires_in": 600,
                    "interval": 1,
                },
            )
        if form.get("grant_type") == "refresh_token":
            self.refresh_forms.append(form)
            return self.refresh_answer
        answer = {"access_token": self.device_access_token, "token_type": "Bearer"}
        if self.device_token is not None:
            answer["refresh_token"] = self.device_token
        return httpx.Response(200, json=answer)

    def posts(self) -> list[tuple[str, bytes]]:
        return [(path, body) for method, path, _, body in self.calls if method == "POST"]


class _Terminal:
    """Standard input that reports a terminal and answers prompts; records what preceded them."""

    def __init__(self, capsys: pytest.CaptureFixture[str], *, terminal: bool = True) -> None:
        self.answers = ["yes\n"]
        self.terminal = terminal
        self.capsys = capsys
        self.before_prompt: list[tuple[str, str]] = []
        # Each flush of typed-ahead input, with the number of prompts answered before it.
        self.flushes: list[int] = []

    def isatty(self) -> bool:
        return self.terminal

    def fileno(self) -> int:
        return 0

    def flush_input(self, descriptor: int, queue: int) -> None:
        assert (descriptor, queue) == (0, termios.TCIFLUSH)
        self.flushes.append(len(self.before_prompt))

    def readline(self) -> str:
        self.before_prompt.append(self.capsys.readouterr())
        return self.answers.pop(0) if self.answers else ""


@pytest.fixture
def platform(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> _Platform:
    synthetic = _Platform()
    monkeypatch.setattr(
        "heartwood.cli._platform._client",
        lambda _ca_file: httpx.Client(transport=httpx.MockTransport(synthetic.handle)),
    )
    monkeypatch.setattr("heartwood.cli._identity.time", synthetic.clock())
    monkeypatch.setattr(
        "heartwood.cli._platform_credentials._system_backend", lambda: synthetic.keyring
    )
    monkeypatch.setattr(
        "heartwood.cli._platform_credentials._lock_dir", lambda: tmp_path / "sign-in-locks"
    )
    monkeypatch.chdir(tmp_path)
    return synthetic


@pytest.fixture
def terminal(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> _Terminal:
    standard_input = _Terminal(capsys)
    monkeypatch.setattr("sys.stdin", standard_input)
    monkeypatch.setattr("termios.tcflush", standard_input.flush_input)
    return standard_input


def _run(
    *arguments: str, console: str = _CONSOLE, issuer: str = _ISSUER, client: str = "heartwood-cli"
) -> int:
    return main(
        [
            "platform",
            *arguments,
            "--console",
            console,
            "--issuer",
            issuer,
            "--client-id",
            client,
        ]
    )


@pytest.fixture
def request_console(platform: _Platform, monkeypatch: pytest.MonkeyPatch) -> _Platform:
    monkeypatch.setattr(
        "heartwood.cli._platform.datetime", SimpleNamespace(now=lambda _: _REQUEST_NOW)
    )
    return platform


@pytest.mark.parametrize(
    ("kind", "project", "arguments", "fields", "decider"),
    [
        (
            "project.request",
            "new-project",
            ("--billing-attribution-ref", "grant-1", "--policy-ref", "policy-1"),
            {"billing_attribution_ref": "grant-1", "policy_ref": "policy-1"},
            "An administrator",
        ),
        (
            "member.invite",
            "demo",
            ("--email", "invitee@example.test", "--role", "researcher"),
            {"email": "invitee@example.test", "role": "researcher"},
            "A project owner",
        ),
        (
            "member.remove",
            "demo",
            ("--researcher", _MEMBER),
            {"researcher": _MEMBER},
            "A project owner",
        ),
        (
            "role.set",
            "demo",
            ("--researcher", _MEMBER, "--role", "owner"),
            {"researcher": _MEMBER, "role": "owner"},
            "A project owner",
        ),
        (
            "allocation.request",
            "demo",
            ("--category", "compute", "--amount", "4.2500"),
            {"category": "compute", "amount": "4.2500"},
            "An administrator",
        ),
    ],
)
def test_a_request_submits_only_the_reviewed_change_with_one_operation_id(
    request_console: _Platform,
    terminal: _Terminal,
    capsys: pytest.CaptureFixture[str],
    kind: str,
    project: str,
    arguments: tuple[str, ...],
    fields: dict[str, str],
    decider: str,
) -> None:
    assert _run("request", kind, project, *arguments, "--ephemeral") == 0
    assert [(method, path) for method, path, _, _ in request_console.calls] == [
        ("GET", "/api/administration"),
        ("POST", "/api/requests/proposals"),
        ("POST", "/api/requests"),
    ]
    [(proposal_path, proposal_body), (submit_path, submit_body)] = request_console.posts()
    assert (proposal_path, submit_path) == ("/api/requests/proposals", "/api/requests")
    change = {"kind": kind, "project": project, **fields}
    assert json.loads(proposal_body) == {"change": change}
    operation_id = json.loads(submit_body)["operation_id"]
    assert str(UUID(operation_id, version=4)) == operation_id
    assert json.loads(submit_body) == {
        "operation_id": operation_id,
        "change": change,
        "proposal_sha256": _REQUEST_DIGEST,
    }
    [(_, review)] = terminal.before_prompt
    assert f"{decider} decides this request." in review
    assert "A person reviews the requested change." in review
    assert "Proposal expires" in review
    rendered_change = review.split("Change sent to the platform: ", 1)[1].splitlines()[0]
    assert json.loads(rendered_change) == change
    assert terminal.flushes == [0]
    assert capsys.readouterr().out == (
        f"Request 7 is waiting for a decision (operation {operation_id}).\n"
    )


def _request_allocation() -> int:
    return _run("request", "allocation.request", "demo", "--category", "compute", "--amount", "5")


@pytest.mark.parametrize(
    "args",
    [
        ("project.request", "bad/project", "--billing-attribution-ref", "ref", "--policy-ref", "p"),
        ("project.request", "valid", "--billing-attribution-ref", "bad ref", "--policy-ref", "p"),
        ("member.invite", "demo", "--email", "someone", "--role", "owner"),
        ("member.invite", "demo", "--email", "a@example.test", "--role", "administrator"),
        ("member.remove", "demo", "--researcher", "username"),
        ("allocation.request", "demo", "--category", "compute", "--amount", "1e3"),
        ("allocation.request", "demo", "--category", "compute", "--amount=-1"),
        ("allocation.request", "demo", "--category", "storage", "--amount", "1"),
        ("session.delete", "demo"),
    ],
)
def test_invalid_request_inputs_are_refused_before_authentication(
    platform: _Platform,
    args: tuple[str, ...],
) -> None:
    with pytest.raises(SystemExit) as exited:
        _run("request", *args)
    assert exited.value.code == 2
    assert platform.device_forms == []
    assert platform.calls == []


def test_a_request_needs_a_terminal_before_authentication(
    platform: _Platform,
    terminal: _Terminal,
    capsys: pytest.CaptureFixture[str],
) -> None:
    terminal.terminal = False
    assert _request_allocation() == 1
    assert "standard input is not one" in capsys.readouterr().err
    assert platform.keyring.calls == []
    assert platform.device_forms == []
    assert platform.calls == []


def test_direct_change_availability_does_not_offer_a_request(
    request_console: _Platform,
    terminal: _Terminal,
) -> None:
    project = request_console.administration["projects"][0]
    project.update(changes=["allocation.set"], request_kinds=[])
    assert _request_allocation() == 1
    assert request_console.posts() == []
    assert terminal.before_prompt == []


def test_a_member_request_accepts_the_administrator_fallback(
    request_console: _Platform, terminal: _Terminal
) -> None:
    offers = request_console.administration["projects"][0]["request_kinds"]
    next(item for item in offers if item["kind"] == "member.remove")["deciding_role"] = (
        "administrator"
    )
    assert _run("request", "member.remove", "demo", "--researcher", _MEMBER) == 0
    [(_, review)] = terminal.before_prompt
    assert "An administrator decides this request." in review


@pytest.mark.parametrize(
    "update",
    [
        {"kind": "role.set"},
        {"project_id": "other"},
        {
            "change": {
                "kind": "allocation.request",
                "project": "demo",
                "category": "compute",
                "amount": 5,
            }
        },
        {
            "change": {
                "kind": "allocation.request",
                "project": "demo",
                "category": "compute",
                "amount": "5",
                "extra": True,
            }
        },
        {"deciding_role": "owner"},
        {"deciding_role": "researcher"},
        {"effects": []},
        {"effects": ["  "]},
        {"proposal_sha256": "B" * 64},
        {"valid_until": "2026-12-14T12:15:00"},
        {
            "valid_until": _REQUEST_NOW.isoformat(),
            "proposed_at": (_REQUEST_NOW - timedelta(minutes=1)).isoformat(),
        },
    ],
)
def test_an_unusable_request_proposal_is_refused_before_confirmation(
    request_console: _Platform,
    terminal: _Terminal,
    update: dict[str, Any],
) -> None:
    request_console.proposal_updates.update(update)
    assert _request_allocation() == 1
    assert [path for path, _ in request_console.posts()] == ["/api/requests/proposals"]
    assert terminal.before_prompt == []


def test_a_declined_request_is_never_submitted(
    request_console: _Platform,
    terminal: _Terminal,
    capsys: pytest.CaptureFixture[str],
) -> None:
    terminal.answers = ["no\n"]
    request_console.proposal_updates["effects"] = [f"Review\x1b[31m {_TOKEN}"]
    assert _request_allocation() == 0
    assert [path for path, _ in request_console.posts()] == ["/api/requests/proposals"]
    [(_, review)] = terminal.before_prompt
    assert "\\x1b[31m [redacted]" in review
    assert "\x1b" not in review
    assert _TOKEN not in review
    assert "Nothing was submitted." in capsys.readouterr().out


def test_a_request_that_expires_at_the_prompt_is_never_submitted(
    request_console: _Platform,
    terminal: _Terminal,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    times = iter([_REQUEST_NOW, _REQUEST_NOW + timedelta(minutes=15)])
    monkeypatch.setattr(
        "heartwood.cli._platform.datetime", SimpleNamespace(now=lambda _: next(times))
    )
    assert _request_allocation() == 1
    assert [path for path, _ in request_console.posts()] == ["/api/requests/proposals"]
    assert len(terminal.before_prompt) == 1


@pytest.mark.usefixtures("terminal")
@pytest.mark.parametrize(
    "update",
    [
        {"request": True},
        {"operation_id": "different"},
        {"project_id": "other"},
        {"kind": "allocation.set"},
        {"channel": "console"},
        {"status": "completed"},
        {"state": "applied"},
        {"requester": _MEMBER},
        {"deciding_role": "owner"},
        {"change": {}},
        {"basis": {}},
        {"stale": True},
    ],
)
def test_a_mismatched_receipt_names_the_original_operation_without_retrying(
    request_console: _Platform,
    capsys: pytest.CaptureFixture[str],
    update: dict[str, Any],
) -> None:
    request_console.receipt_updates.update(update)
    assert _request_allocation() == 1
    _assert_unconfirmed(request_console, capsys)


@pytest.mark.usefixtures("terminal")
def test_an_integer_in_the_receipt_does_not_match_a_reviewed_boolean(
    request_console: _Platform, capsys: pytest.CaptureFixture[str]
) -> None:
    request_console.proposal_updates["basis"] = {"project_exists": False}
    request_console.receipt_updates["basis"] = {"project_exists": 0}

    assert (
        _run(
            "request",
            "project.request",
            "new-project",
            "--billing-attribution-ref",
            "grant-1",
            "--policy-ref",
            "policy-1",
        )
        == 1
    )
    _assert_unconfirmed(request_console, capsys)


@pytest.mark.usefixtures("terminal")
@pytest.mark.parametrize(
    "answer",
    [
        httpx.ReadTimeout("response lost"),
        httpx.Response(408),
        httpx.Response(502, json={"error": "connection lost"}),
        httpx.Response(200, json={"unexpected": "reply"}),
        httpx.Response(303, headers={"location": "https://elsewhere.example.test/"}),
        KeyboardInterrupt(),
    ],
)
def test_an_ambiguous_reply_names_the_original_operation_without_retrying(
    request_console: _Platform,
    capsys: pytest.CaptureFixture[str],
    answer: httpx.Response | BaseException,
) -> None:
    request_console.submission_answer = answer
    assert _request_allocation() == (130 if isinstance(answer, KeyboardInterrupt) else 1)
    _assert_unconfirmed(request_console, capsys)


def _assert_unconfirmed(platform: _Platform, capsys: pytest.CaptureFixture[str]) -> None:
    assert [path for path, _ in platform.posts()] == ["/api/requests/proposals", "/api/requests"]
    operation_id = json.loads(platform.posts()[1][1])["operation_id"]
    output = capsys.readouterr()
    assert str(UUID(operation_id, version=4)) == operation_id
    assert f"submission is unconfirmed for operation {operation_id}." in output.err
    assert "heartwood platform requests --own" in output.err
    assert output.out == ""


@pytest.mark.usefixtures("terminal")
def test_a_stale_proposal_refusal_does_not_retry(
    request_console: _Platform,
    capsys: pytest.CaptureFixture[str],
) -> None:
    request_console.submission_answer = httpx.Response(409, json={"error": "the proposal is stale"})
    assert _request_allocation() == 1
    assert [path for path, _ in request_console.posts()] == [
        "/api/requests/proposals",
        "/api/requests",
    ]
    assert "the proposal is stale" in capsys.readouterr().err


def test_own_waiting_requests_list_recovery_operation_ids(
    platform: _Platform,
    capsys: pytest.CaptureFixture[str],
) -> None:
    platform.own_requests = [{**_REQUEST, "operation_id": "own-operation", "decisions": []}]
    assert _run("requests", "--own") == 0
    assert "operation own-operation" in capsys.readouterr().out
    assert [(method, path) for method, path, _, _ in platform.calls] == [("GET", "/api/requests")]


def test_projects_list_roles_states_and_offers_with_the_console_scope_alone(
    platform: _Platform, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _run("projects") == 0

    out = capsys.readouterr().out
    assert "demo  Owner  no session\n    Offered: Launch Session" in out
    assert "notes  Researcher  session Stopping\n    Offered: Delete Session" in out
    assert platform.device_forms == [{"client_id": "heartwood-cli", "scope": "openid svc-console"}]
    assert [(method, path) for method, path, _, _ in platform.calls] == [("GET", "/api/projects")]


@pytest.mark.usefixtures("platform")
def test_sessions_show_every_state_with_the_shared_words(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert _run("sessions") == 0

    out = capsys.readouterr().out
    states = {
        project["session"]["state"]
        for project in _PROJECTION["projects"]
        if project["session"] is not None
    }
    assert states == set(SESSION_STATES)
    for project in _PROJECTION["projects"]:
        session = project["session"]
        if session is not None:
            label = SESSION_STATE_LABELS[session["state"]]
            assert f"{project['project_id']}  {label}  {session['session_id']}" in out
    assert "Step " in out
    assert "demo" not in out


def test_no_project_and_no_session_are_reported(
    platform: _Platform, capsys: pytest.CaptureFixture[str]
) -> None:
    platform.projection["projects"] = []
    assert _run("projects") == 0
    assert _run("sessions") == 0
    assert capsys.readouterr().out == "You are a member of no project.\nYou have no session.\n"


@pytest.mark.parametrize(
    ("command", "project", "kind"),
    [
        ("launch", "demo", "session.launch"),
        ("stop", "cohort", "session.stop"),
        ("delete", "survey", "session.delete"),
    ],
)
def test_a_change_prints_the_offered_proposal_and_sends_it_unchanged_after_confirmation(
    platform: _Platform, terminal: _Terminal, command: str, project: str, kind: str
) -> None:
    (offer,) = [
        offer
        for item in _PROJECTION["projects"]
        if item["project_id"] == project
        for offer in item["operations"]
        if offer["operation"]["kind"] == kind
    ]
    operation = json.dumps(offer["operation"], separators=(",", ":"))

    assert _run(command, project) == 0

    # The proposal precedes the prompt, and nothing was sent before the confirmation.
    ((_, shown),) = terminal.before_prompt
    for effect in offer["effects"]:
        assert f"  - {effect}\n" in shown
    assert f"Operation sent to the platform: {operation}\n" in shown
    assert platform.posts() == [
        (
            "/api/operations",
            json.dumps(
                {"operation": offer["operation"], "proposal_sha256": offer["proposal_sha256"]},
                separators=(",", ":"),
            ).encode(),
        )
    ]


def test_a_declined_change_sends_nothing(
    platform: _Platform, terminal: _Terminal, capsys: pytest.CaptureFixture[str]
) -> None:
    terminal.answers = ["no\n"]

    assert _run("stop", "cohort") == 0

    assert "Nothing was changed." in capsys.readouterr().out
    assert platform.posts() == []


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        (("launch", "cohort"), "offers no session.launch in cohort now"),
        (("stop", "survey"), "offers no session.stop in survey now"),
        (("launch", "elsewhere"), "elsewhere is not among your projects"),
    ],
)
def test_a_change_that_is_not_offered_is_refused_without_a_prompt(
    platform: _Platform,
    terminal: _Terminal,
    capsys: pytest.CaptureFixture[str],
    arguments: tuple[str, ...],
    message: str,
) -> None:
    assert _run(*arguments) == 1

    assert message in capsys.readouterr().err
    assert terminal.before_prompt == []
    assert platform.posts() == []


@pytest.mark.parametrize(
    "arguments",
    [("launch", "demo"), ("stop", "cohort"), ("delete", "survey"), ("decide", "7", "approve")],
)
def test_a_change_is_refused_when_standard_input_is_not_a_terminal(
    platform: _Platform,
    terminal: _Terminal,
    capsys: pytest.CaptureFixture[str],
    arguments: tuple[str, ...],
) -> None:
    terminal.terminal = False

    assert _run(*arguments) == 1

    assert "standard input is not one. Nothing was changed." in capsys.readouterr().err
    # Without a terminal there is no sign-in and no request.
    assert platform.device_forms == []
    assert platform.calls == []


def _commands(parser: argparse.ArgumentParser) -> dict[str, argparse.ArgumentParser]:
    (action,) = [item for item in parser._actions if isinstance(item, argparse._SubParsersAction)]
    return dict(action.choices)


def test_no_platform_command_offers_a_confirmation_flag(platform: _Platform) -> None:
    for name, parser in _commands(_commands(_build_parser())["platform"]).items():
        options = {option for action in parser._actions for option in action.option_strings}
        assert not any("yes" in option or option == "-y" for option in options), name
    with pytest.raises(SystemExit) as exited:
        _run("decide", "7", "approve", "--yes")
    assert exited.value.code == 2
    with pytest.raises(SystemExit) as exited:
        _run("request", "member.remove", "demo", "--researcher", _MEMBER, "--yes")
    assert exited.value.code == 2
    assert platform.calls == []


@pytest.mark.parametrize(("decision", "state"), [("approve", "applied"), ("deny", "denied")])
def test_a_decision_asks_for_a_fresh_sign_in_and_prints_the_request_before_it(
    platform: _Platform,
    terminal: _Terminal,
    capsys: pytest.CaptureFixture[str],
    decision: str,
    state: str,
) -> None:
    assert _run("decide", "7", decision) == 0

    ((_, shown),) = terminal.before_prompt
    err = shown
    # The explanation comes before the device code.
    assert err.index("needs a recent sign-in") < err.index(f"Open {_ISSUER}/activate")
    assert "private window" in err
    assert "Request 7: allocation.set in demo" in shown
    change = json.dumps(_REQUEST["change"], separators=(",", ":"))
    assert f"  Change: {change}\n" in shown
    body = json.dumps({"decision": decision}, separators=(",", ":"))
    assert f"Decision sent to the platform for request 7: {body}\n" in shown
    assert platform.posts() == [("/api/requests/7/decision", body.encode())]
    assert f"Request 7 is {state}." in capsys.readouterr().out


def test_an_approved_invitation_shows_its_code_once(
    platform: _Platform, terminal: _Terminal, capsys: pytest.CaptureFixture[str]
) -> None:
    invite = {"kind": "member.invite", "project": "demo", "role": "researcher"}
    platform.requests = [{**_REQUEST, "kind": "member.invite", "change": invite}]
    platform.reported = {
        "invitation": {
            "id": "inv-1",
            "code": "SYNTHETIC-CODE\x1b[2J",
            "expires_at": "2026-12-14T10:00:00+00:00",
        }
    }

    assert _run("decide", "7", "approve") == 0

    out = capsys.readouterr().out
    assert (
        "Invitation inv-1: code SYNTHETIC-CODE\\x1b[2J, expires 2026-12-14T10:00:00+00:00\n" in out
    )
    assert "shows this code only once; if it is lost, request a replacement" in out
    assert "\x1b" not in out
    assert terminal.flushes == [0]


def test_input_typed_ahead_of_each_prompt_is_discarded(
    platform: _Platform, terminal: _Terminal
) -> None:
    terminal.answers = ["yes\n", "yes\n"]

    assert _run("stop", "cohort") == 0
    assert _run("decide", "7", "deny") == 0

    # Each flush comes right before its prompt.
    assert terminal.flushes == [0, 1]
    assert len(platform.posts()) == 2


def test_every_decision_runs_its_own_device_grant(platform: _Platform, terminal: _Terminal) -> None:
    terminal.answers = ["yes\n", "yes\n"]

    assert _run("decide", "7", "deny") == 0
    assert _run("decide", "7", "deny") == 0

    assert len(platform.device_forms) == 2
    assert all(form["scope"] == "openid svc-console" for form in platform.device_forms)


def test_a_stale_request_is_not_approved(
    platform: _Platform, terminal: _Terminal, capsys: pytest.CaptureFixture[str]
) -> None:
    platform.requests = [{**_REQUEST, "stale": True, "current": None, "decisions": ["deny"]}]

    assert _run("decide", "7", "approve") == 1

    assert "accepts only a denial" in capsys.readouterr().err
    assert terminal.before_prompt == []
    assert platform.posts() == []


@pytest.mark.parametrize(
    ("answer", "message"),
    [
        (
            httpx.Response(
                200, json={"outcome": "applied", "sequence": 4, "proposal_sha256": "b" * 64}
            ),
            "unusable receipt",
        ),
        (
            httpx.Response(
                200, json={"outcome": "applied", "sequence": True, "proposal_sha256": "a" * 64}
            ),
            "unusable receipt",
        ),
        (httpx.ReadTimeout("slow"), "did not arrive; the change may still complete"),
        (httpx.ReadError("reset"), "did not arrive; the change may still complete"),
        (httpx.RemoteProtocolError("closed"), "did not arrive; the change may still complete"),
        (httpx.ConnectError("refused"), "could not be reached"),
        (httpx.ConnectTimeout("slow"), "could not be reached"),
        (httpx.Response(200, text="not json"), "unusable answer; the change may still complete"),
        (
            httpx.Response(200, content=b" " * 1_048_577),
            "unusable answer; the change may still complete",
        ),
        (httpx.Response(500, text="internal"), "answered 500; the change may still complete"),
        (
            httpx.Response(502, json={"error": "the control service is unavailable"}),
            "unavailable; the change may still complete",
        ),
        (httpx.Response(504, text="upstream timeout"), "answered 504; the change may still"),
        (
            httpx.Response(401, json={"error": "authentication failed"}),
            "answered 401: authentication failed; run the command again",
        ),
    ],
)
@pytest.mark.usefixtures("terminal")
def test_an_unknown_outcome_of_a_change_is_reported_as_such(
    platform: _Platform,
    capsys: pytest.CaptureFixture[str],
    answer: httpx.Response | Exception,
    message: str,
) -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.host == "console.example.test":
            # A launch waits for the platform longer than a read.
            assert request.extensions["timeout"]["read"] >= 90
            if isinstance(answer, Exception):
                raise answer
            return answer
        return original(request)

    original = platform.handle
    platform.handle = handle  # type: ignore[method-assign]

    assert _run("launch", "demo") == 1

    err = capsys.readouterr().err
    assert message in err
    if "could not be reached" in message:
        assert "may still complete" not in err


def test_a_stale_request_is_shown_as_one_that_only_a_denial_settles(
    platform: _Platform, terminal: _Terminal
) -> None:
    platform.requests = [
        {**_REQUEST, "stale": True, "current": {"amount": "9"}, "decisions": ["deny"]}
    ]

    assert _run("decide", "7", "deny") == 0

    ((_, shown),) = terminal.before_prompt
    assert "accepts only a denial" in shown
    assert 'Current state: {"amount":"9"}' in shown


def test_a_request_that_another_role_decides_is_only_denied(
    platform: _Platform, terminal: _Terminal, capsys: pytest.CaptureFixture[str]
) -> None:
    owners = {**_REQUEST, "deciding_role": "owner", "decisions": ["deny"]}
    platform.requests = [owners]

    assert _run("requests") == 0
    assert "deny only" in capsys.readouterr().out
    assert _run("decide", "7", "approve") == 1

    assert (
        "you do not decide request 7, which an owner of its project decides; the platform"
        " accepts only a denial from you" in capsys.readouterr().err
    )
    assert terminal.before_prompt == []
    assert platform.posts() == []
    assert _run("decide", "7", "deny") == 0
    ((_, shown),) = terminal.before_prompt
    assert "Another role decides the request" in shown


@pytest.mark.usefixtures("terminal")
def test_a_request_that_administrators_decide_names_them_in_the_refusal(
    platform: _Platform, capsys: pytest.CaptureFixture[str]
) -> None:
    platform.requests = [{**_REQUEST, "decisions": ["deny"]}]

    assert _run("decide", "7", "approve") == 1

    assert "which an administrator decides" in capsys.readouterr().err
    assert platform.posts() == []


@pytest.mark.usefixtures("terminal")
def test_a_request_that_does_not_wait_for_the_person_is_refused(
    platform: _Platform, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _run("decide", "8", "approve") == 1

    assert "request 8 does not wait for your decision" in capsys.readouterr().err
    assert platform.posts() == []


@pytest.mark.usefixtures("terminal")
@pytest.mark.parametrize(
    "authority", [_CONSOLE, "HTTPS://Console.Example.TEST:443", "https://console.example.test:443"]
)
def test_an_old_sign_in_prints_the_consoles_fresh_sign_in(
    platform: _Platform, capsys: pytest.CaptureFixture[str], authority: str
) -> None:
    platform.answer = httpx.Response(
        403,
        json={
            "error": "the change needs a sign-in within the last 900 seconds",
            "code": "sign-in-not-recent",
            "sign_in_url": f"{authority}/oauth/sign-in?fresh=1",
        },
    )

    assert _run("decide", "7", "approve", console="https://CONSOLE.example.test:443/") == 1

    err = capsys.readouterr().err
    assert "older than the platform allows" in err
    assert f"Sign in again at {_CONSOLE}/oauth/sign-in?fresh=1, which asks for your password" in err


@pytest.mark.usefixtures("terminal")
@pytest.mark.parametrize(
    "url",
    [
        "https://elsewhere.example.test/oauth/sign-in",
        "https://console.example.test.evil/oauth/sign-in",
        "https://console.example.test@evil/oauth/sign-in",
        "https://@console.example.test/oauth/sign-in",
        "https://console.example.test:444/oauth/sign-in",
        "https://console.example.test\\@evil/oauth/sign-in",
        f"{_CONSOLE}/oauth/sign-in?fresh=1&next=\u00e9",
        f"{_CONSOLE}/oauth/sign-in?fresh=1#{'a' * 2048}",
        "/oauth/sign-in?fresh=1",
        5,
    ],
)
def test_a_fresh_sign_in_elsewhere_than_the_console_is_not_offered(
    platform: _Platform, capsys: pytest.CaptureFixture[str], url: object
) -> None:
    platform.answer = httpx.Response(
        403, json={"error": "old", "code": "sign-in-not-recent", "sign_in_url": url}
    )

    assert _run("stop", "cohort") == 1

    err = capsys.readouterr().err
    assert "Sign in again at the platform console" in err
    assert not isinstance(url, str) or url not in err


@pytest.mark.usefixtures("terminal")
def test_a_refusal_shows_the_consoles_reason(
    platform: _Platform, capsys: pytest.CaptureFixture[str]
) -> None:
    platform.answer = httpx.Response(403, json={"error": "not a member\x1b[2J of the project"})

    assert _run("launch", "demo") == 1

    err = capsys.readouterr().err
    assert "the console answered 403: not a member\\x1b[2J of the project" in err
    assert "\x1b" not in err


@pytest.mark.parametrize(
    "projection", [{"projects": "none"}, ["not", "an", "object"], {**_PROJECTION, "extra": 1}]
)
def test_an_unusable_projection_is_refused(
    platform: _Platform, capsys: pytest.CaptureFixture[str], projection: object
) -> None:
    platform.projection = projection

    assert _run("projects") == 1

    assert "unusable projection" in capsys.readouterr().err


@pytest.mark.parametrize(
    "console",
    [
        "http://console.example.test",
        "https://console.example.test/path",
        "https://console.example.test/?query=1",
        "https://user@console.example.test",
        "https://console.example.test:99999",
        "https://[::1",
    ],
)
def test_the_console_is_an_https_origin(
    platform: _Platform, capsys: pytest.CaptureFixture[str], console: str
) -> None:
    arguments = ["platform", "projects", "--console", console, "--issuer", _ISSUER]
    assert main([*arguments, "--client-id", "heartwood-cli"]) == 1

    assert "Platform command failed: the console" in capsys.readouterr().err
    assert platform.device_forms == []


def test_the_token_reaches_only_the_console_and_never_files_or_logs(
    platform: _Platform,
    terminal: _Terminal,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_STATE_HOME", str(home / "state"))
    terminal.answers = ["yes\n", "yes\n"]
    caplog.set_level(logging.DEBUG)

    for arguments in (("projects",), ("sessions",), ("requests",), ("stop", "cohort")):
        assert _run(*arguments, "--ephemeral") == 0
    assert _run("decide", "7", "deny") == 0

    captured = capsys.readouterr()
    shown = "".join(out + err for out, err in terminal.before_prompt)
    output = captured.out + captured.err + shown + caplog.text
    assert _TOKEN not in output
    assert _REFRESH not in output
    assert _ROTATED not in output
    assert platform.keyring.calls == []
    assert sorted(path.name for path in tmp_path.rglob("*")) == ["home"]
    assert {authorization for _, _, authorization, _ in platform.calls} == {f"Bearer {_TOKEN}"}


def test_requests_list_the_waiting_requests(
    platform: _Platform, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _run("requests") == 0
    out = capsys.readouterr().out
    assert out.startswith("7  allocation.set in demo  requested by r0123456789abcdef")
    platform.requests = []
    assert _run("requests") == 0
    assert capsys.readouterr().out == "No request waits for your decision.\n"


def test_sign_in_caches_only_the_refresh_credential_and_reuses_its_rotation(
    platform: _Platform, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _run("sign-in") == 0
    assert not platform.calls  # Signing in does not send a console operation.
    assert list(platform.keyring.values.values()) == [_REFRESH]

    assert _run("projects") == 0
    assert list(platform.keyring.values.values()) == [_ROTATED]
    assert _run("sessions") == 0
    assert len(platform.device_forms) == 1
    assert platform.refresh_forms == [
        {"grant_type": "refresh_token", "client_id": "heartwood-cli", "refresh_token": value}
        for value in (_REFRESH, _ROTATED)
    ]
    assert [path for _, path, _, _ in platform.calls] == ["/api/projects"] * 2
    for path in (tmp_path / "sign-in-locks").iterdir():
        assert path.read_bytes() == b""
    captured = capsys.readouterr()
    assert all(value not in captured.out + captured.err for value in (_TOKEN, _REFRESH, _ROTATED))


def test_refresh_without_rotation_retains_the_cached_credential(platform: _Platform) -> None:
    platform.refresh_answer = httpx.Response(
        200, json={"access_token": _TOKEN, "token_type": "Bearer"}
    )
    assert _run("sign-in") == 0
    assert _run("projects") == 0
    assert list(platform.keyring.values.values()) == [_REFRESH]
    assert platform.keyring.calls.count("write") == 1


def test_expired_grant_is_removed_before_the_replacement_is_cached(platform: _Platform) -> None:
    assert _run("sign-in") == 0
    platform.refresh_answer = httpx.Response(400, json={"error": "invalid_grant"})
    platform.device_token = _ROTATED

    assert _run("projects") == 0
    assert len(platform.device_forms) == 2
    assert platform.keyring.calls[-2:] == ["delete", "write"]
    assert list(platform.keyring.values.values()) == [_ROTATED]


@pytest.mark.parametrize(
    ("status", "answer"),
    [
        (503, {"error": "unavailable"}),
        (401, {"error": "invalid_client"}),
        (200, {"error": "invalid_grant"}),
        (200, {"access_token": _TOKEN, "token_type": "Bearer", "refresh_token": ""}),
    ],
)
def test_unusable_refresh_preserves_the_cache_and_does_not_restart_the_grant(
    platform: _Platform, status: int, answer: dict[str, str]
) -> None:
    assert _run("sign-in") == 0
    platform.refresh_answer = httpx.Response(status, json=answer)

    assert _run("projects") == 1
    assert len(platform.device_forms) == 1
    assert list(platform.keyring.values.values()) == [_REFRESH]
    assert platform.calls == []


def test_sign_out_is_scoped_and_can_be_repeated(platform: _Platform) -> None:
    alternate = {"console": "https://other-console.example.test", "client": "another-client"}
    assert _run("sign-in") == 0
    assert _run("sign-in", console=alternate["console"]) == 0
    assert _run("sign-in", client=alternate["client"]) == 0
    assert len(platform.keyring.values) == 3
    assert len(platform.device_forms) == 3

    assert _run("sign-out") == 0
    assert _run("sign-out") == 0
    assert len(platform.keyring.values) == 2
    assert len(platform.device_forms) == 3
    assert platform.refresh_forms == []
    assert platform.calls == []

    assert _run("sign-in") == 0
    assert len(platform.device_forms) == 4
    assert platform.refresh_forms == []


def test_cache_slots_are_separate_for_issuers_and_scopes(platform: _Platform) -> None:
    scopes = ("openid", "svc-console")
    with platform_credentials(_CONSOLE, _ISSUER, "heartwood-cli", scopes) as credentials:
        credentials.save(_REFRESH)
    with platform_credentials(_CONSOLE, f"{_ISSUER}-other", "heartwood-cli", scopes) as other:
        assert other.load() is None
    with platform_credentials(_CONSOLE, _ISSUER, "heartwood-cli", ("openid",)) as other:
        assert other.load() is None
    assert len(platform.keyring.values) == 1


def test_busy_cache_refuses_sign_out_without_changing_the_slot(
    platform: _Platform, capsys: pytest.CaptureFixture[str]
) -> None:
    with platform_credentials(
        _CONSOLE, _ISSUER, "heartwood-cli", ("openid", "svc-console")
    ) as credentials:
        credentials.save(_REFRESH)
        assert _run("sign-out") == 1
        assert list(platform.keyring.values.values()) == [_REFRESH]
    assert _run("sign-out") == 0
    assert platform.keyring.values == {}
    assert "retry after other commands finish" in capsys.readouterr().err


@pytest.mark.usefixtures("terminal")
def test_denied_decision_bypasses_a_warm_cache_and_prints_fresh_sign_in(
    platform: _Platform, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _run("sign-in") == 0
    platform.keyring.calls.clear()
    platform.keyring.fail = "read"
    platform.device_access_token = platform.expected_access_token = "synthetic.fresh"
    platform.answer = httpx.Response(
        403, json={"code": "sign-in-not-recent", "sign_in_url": f"{_CONSOLE}/oauth/sign-in?fresh=1"}
    )

    assert _run("decide", "7", "deny") == 1
    assert len(platform.device_forms) == 2
    assert platform.refresh_forms == []
    assert platform.keyring.calls == []
    assert list(platform.keyring.values.values()) == [_REFRESH]
    assert platform.posts() == [("/api/requests/7/decision", b'{"decision":"deny"}')]
    assert all(
        authorization == "Bearer synthetic.fresh" for _, _, authorization, _ in platform.calls
    )
    assert f"Sign in again at {_CONSOLE}/oauth/sign-in?fresh=1" in capsys.readouterr().err


def test_ephemeral_sign_in_needs_no_store_or_refresh_credential(platform: _Platform) -> None:
    assert _run("sign-in") == 0
    platform.keyring.calls.clear()
    platform.keyring.fail = "read"
    platform.device_token = None
    assert _run("projects", "--ephemeral") == 0
    assert len(platform.device_forms) == 2
    assert platform.refresh_forms == []
    assert platform.keyring.calls == []
    assert list(platform.keyring.values.values()) == [_REFRESH]


def test_discovery_cannot_forward_a_cached_credential_to_another_origin(
    platform: _Platform,
) -> None:
    assert _run("sign-in") == 0
    platform.endpoint = "https://other.example.test/token"
    assert _run("projects") == 1
    assert list(platform.keyring.values.values()) == [_REFRESH]
    assert len(platform.device_forms) == 1
    assert platform.refresh_forms == []
    assert platform.calls == []


@pytest.mark.parametrize("failure", ["read", "write", "delete"])
def test_store_failure_stops_without_using_a_plaintext_store(
    platform: _Platform,
    failure: str,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    assert _run("sign-in") == 0
    platform.keyring.fail = failure

    assert _run("sign-out" if failure == "delete" else "projects") == 1

    captured = capsys.readouterr()
    assert "operating system credential store is unavailable or locked" in captured.err
    assert _REFRESH not in captured.err
    assert len(platform.device_forms) == 1
    assert platform.calls == []
    assert all(path.read_bytes() == b"" for path in tmp_path.rglob("*") if path.is_file())


@pytest.mark.parametrize(
    ("system", "backend_path"),
    [
        ("darwin", "keyring.backends.macOS.Keyring"),
        ("linux", "keyring.backends.SecretService.Keyring"),
    ],
)
def test_platform_selects_only_the_os_backend(
    monkeypatch: pytest.MonkeyPatch, system: str, backend_path: str
) -> None:
    selected = _Keyring()
    monkeypatch.setenv("PYTHON_KEYRING_BACKEND", "keyring.backends.null.Keyring")
    monkeypatch.setattr(backend_path, lambda: selected)
    monkeypatch.setattr("sys.platform", system)
    assert _system_backend() is selected


@pytest.mark.parametrize(
    ("issuer", "console"),
    [
        ("http://127.0.0.1:8765/realm", _CONSOLE),
        (_ISSUER, "http://[::1]:8765"),
        ("http://127.2.3.4:8765/realm", "http://localhost:8766"),
    ],
)
def test_loopback_http_bypasses_environment_proxy_with_mixed_origins(
    platform: _Platform, monkeypatch: pytest.MonkeyPatch, issuer: str, console: str
) -> None:
    for name in ("http_proxy", "https_proxy", "all_proxy", "no_proxy"):
        monkeypatch.delenv(name, raising=False)
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        monkeypatch.setenv(name, "http://proxy.example.test:8345")
    monkeypatch.setenv("NO_PROXY", "")
    platform.issuer = issuer
    requested: set[tuple[str, str]] = set()

    def handle(transport: httpx.HTTPTransport, request: httpx.Request) -> httpx.Response:
        assert isinstance(transport._pool, httpcore.HTTPProxy) == (request.url.scheme == "https")
        response = platform.handle(request)
        requested.add((request.url.host, request.url.path.rsplit("/", 1)[-1]))
        return response

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", handle)
    monkeypatch.setattr("heartwood.cli._platform._client", _client)

    assert _run("projects", issuer=issuer, console=console) == 0
    assert _run("projects", issuer=issuer, console=console) == 0
    assert len(platform.device_forms) == len(platform.refresh_forms) == 1
    assert requested == {
        (httpx.URL(issuer).host, name) for name in ("openid-configuration", "device", "token")
    } | {(httpx.URL(console).host, "projects")}


@pytest.mark.parametrize("stage", ["discovery", "device", "grant", "refresh", "console"])
def test_no_request_follows_a_redirect(
    platform: _Platform, monkeypatch: pytest.MonkeyPatch, stage: str
) -> None:
    if stage == "refresh":
        assert _run("sign-in") == 0
    requested: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.host == "other.example.test":
            pytest.fail("followed a redirect to another origin")
        path = request.url.path.rsplit("/", 1)[-1]
        if path == "token":
            path = "refresh" if b"grant_type=refresh_token" in request.content else "grant"
        actual_stage = {"openid-configuration": "discovery", "projects": "console"}.get(path, path)
        requested.append(actual_stage)
        if actual_stage == stage:
            return httpx.Response(307, headers={"location": "https://other.example.test/redirect"})
        return platform.handle(request)

    monkeypatch.setattr(
        "heartwood.cli._platform._client",
        lambda _ca_file: httpx.Client(transport=httpx.MockTransport(handle), follow_redirects=True),
    )
    assert _run("projects") == 1
    assert requested[-1] == stage


def test_sign_out_clears_default_port_alias_with_exact_issuer_identity(platform: _Platform) -> None:
    assert _run("sign-in", console="HTTPS://Console.Example.TEST:443/") == 0
    assert _run("sign-out") == 0
    assert platform.keyring.values == {}
    assert _run("sign-in") == 0
    assert len(platform.device_forms) == 2
    assert platform.refresh_forms == []


def test_issuer_identity_is_exact_but_its_endpoints_use_canonical_origins(
    platform: _Platform, capsys: pytest.CaptureFixture[str]
) -> None:
    platform.authorization_endpoint = "HTTPS://ID.EXAMPLE.TEST:443/realms/research/device"
    platform.endpoint = "https://ID.EXAMPLE.TEST:443/realms/research/token"
    assert _run("projects", issuer="https://id.example.test:443/realms/research") == 1
    assert "discovery document names another issuer" in capsys.readouterr().err
    assert not platform.device_forms
    assert _run("projects") == 0
    assert len(platform.device_forms) == 1


def test_rotation_recovers_on_next_invocation_after_destructive_add_failure(
    platform: _Platform, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    assert _run("sign-in") == 0
    platform.keyring.fail = "add-after-delete"
    assert _run("projects") == 1
    assert not platform.keyring.values
    assert not platform.calls
    assert len(platform.device_forms) == len(platform.refresh_forms) == 1
    error = capsys.readouterr().err
    assert "the next command starts a new device sign-in" in error
    assert _ROTATED not in error

    platform.keyring.fail = None
    assert _run("projects") == 0
    assert len(platform.device_forms) == 2
    assert len(platform.refresh_forms) == 1
    assert list(platform.keyring.values.values()) == [_REFRESH]
    assert all(path.read_bytes() == b"" for path in tmp_path.rglob("*") if path.is_file())


def test_public_store_error_discards_the_backend_exception(platform: _Platform) -> None:
    with platform_credentials(
        _CONSOLE, _ISSUER, "heartwood-cli", ("openid", "svc-console")
    ) as credentials:
        platform.keyring.fail = "add-after-delete"
        with pytest.raises(PlatformCredentialError) as failure:
            credentials.save(_ROTATED)
    assert failure.value.__context__ is None
    assert failure.value.__cause__ is None
    assert _ROTATED not in "".join(traceback.format_exception(failure.value))


def test_console_cannot_echo_the_bearer_in_an_error_or_recovery_link(
    platform: _Platform, terminal: _Terminal, capsys: pytest.CaptureFixture[str]
) -> None:
    terminal.answers = ["yes\n", "yes\n"]
    platform.answer = httpx.Response(403, json={"error": f"rejected Bearer {_TOKEN}"})
    assert _run("stop", "cohort") == 1
    output = capsys.readouterr().err
    assert "rejected Bearer [redacted]" in output
    assert _TOKEN not in output

    platform.answer = httpx.Response(
        403,
        json={
            "code": "sign-in-not-recent",
            "sign_in_url": f"{_CONSOLE}/oauth/sign-in?token={_TOKEN.replace('.', '%2e')}",
        },
    )
    assert _run("decide", "7", "deny") == 1
    output = capsys.readouterr().err
    assert "Sign in again at the platform console" in output
    assert "token=" not in output


@pytest.mark.usefixtures("terminal")
@pytest.mark.parametrize("encoded", ["synthetic%2econsole%2Etoken", "%73ynthetic.console.token"])
def test_console_refusal_scrubs_a_percent_encoded_bearer(
    platform: _Platform, capsys: pytest.CaptureFixture[str], encoded: str
) -> None:
    platform.answer = httpx.Response(403, json={"error": f"rejected Bearer {encoded}"})

    assert _run("stop", "cohort") == 1
    error = capsys.readouterr().err
    assert "console answered 403: [redacted]" in error
    assert encoded not in error
    assert _TOKEN not in error


def test_console_success_output_scrubs_the_active_bearer(
    platform: _Platform, capsys: pytest.CaptureFixture[str]
) -> None:
    platform.requests[0]["change"] = {"message": f"received {_TOKEN}"}
    assert _run("requests") == 0
    output = capsys.readouterr().out
    assert "received [redacted]" in output
    assert _TOKEN not in output


@pytest.mark.parametrize("encoded", ["synthetic%2econsole%2Etoken", "%73ynthetic.console.token"])
def test_console_success_output_scrubs_a_percent_encoded_bearer(
    platform: _Platform, capsys: pytest.CaptureFixture[str], encoded: str
) -> None:
    platform.requests[0]["change"] = {"message": f"received {encoded}"}
    platform.requests.append({**_REQUEST, "request": 8, "change": {"path": "unrelated%2Fvalue"}})

    assert _run("requests") == 0

    output = capsys.readouterr().out
    assert "[redacted]" in output
    assert encoded not in output
    assert _TOKEN not in output
    assert '    {"path":"unrelated%2Fvalue"}' in output


def test_provider_does_not_echo_a_device_code_to_the_terminal(
    platform: _Platform, capsys: pytest.CaptureFixture[str]
) -> None:
    platform.verification_uri = f"{_ISSUER}/activate?token=synthetic%2Ddevice%2Dcode"
    assert _run("projects", "--ephemeral") == 1
    error = capsys.readouterr().err
    assert "refused the device sign-in request" in error
    assert "token=" not in error
    assert "synthetic-device-code" not in error


def test_provider_does_not_echo_the_refresh_credential_to_the_terminal(
    platform: _Platform, capsys: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture
) -> None:
    assert _run("sign-in") == 0
    caplog.set_level(logging.DEBUG)
    platform.refresh_answer = httpx.Response(
        400, json={"error": "invalid_request", "error_description": _REFRESH}
    )
    assert _run("projects") == 1
    output = capsys.readouterr()
    assert "provider refused to refresh" in output.err
    assert _REFRESH not in output.out + output.err + caplog.text
    assert list(platform.keyring.values.values()) == [_REFRESH]


def test_https_uses_the_explicit_ca_with_loopback_mount(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    ca_file = tmp_path / "test-ca.pem"
    custom_context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    create_default_context = ssl.create_default_context

    def load_context(*, cafile: str | None = None) -> ssl.SSLContext:
        if cafile == str(ca_file):
            return custom_context
        return create_default_context(cafile=cafile)

    def handle(transport: httpx.HTTPTransport, request: httpx.Request) -> httpx.Response:
        assert request.url.scheme == "https"
        assert transport._pool._ssl_context is custom_context
        return httpx.Response(200)

    monkeypatch.setattr(ssl, "create_default_context", load_context)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", handle)
    monkeypatch.setenv("NO_PROXY", "*")
    monkeypatch.setenv("no_proxy", "*")
    with _client(ca_file) as http:
        assert http.get(_CONSOLE).status_code == 200


def test_refresh_credential_in_discovery_url_is_never_requested_or_logged(
    platform: _Platform, capsys: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture
) -> None:
    assert _run("sign-in") == 0
    platform.endpoint = f"{_ISSUER}/token?value={_REFRESH}"
    caplog.set_level(logging.DEBUG)
    assert _run("projects") == 1
    error = capsys.readouterr().err
    assert "unusable token endpoint" in error
    assert _REFRESH not in error + caplog.text
    assert platform.refresh_forms == []


def test_console_ipv6_spellings_share_one_cache_slot(platform: _Platform) -> None:
    expanded = "http://[0:0:0:0:0:0:0:1]:80/"
    compact = "http://[::1]"
    assert _run("sign-in", console=expanded) == 0
    assert _run("projects", console=compact) == 0
    assert len(platform.device_forms) == len(platform.refresh_forms) == 1
    assert _run("sign-out", console=compact) == 0
    assert platform.keyring.values == {}


@pytest.mark.usefixtures("terminal")
@pytest.mark.parametrize("port", [443, 8443])
def test_ipv6_recovery_link_accepts_an_equivalent_literal(
    platform: _Platform, capsys: pytest.CaptureFixture[str], port: int
) -> None:
    link = f"https://[2001:0DB8:0:0:0:0:0:1]:{port}/oauth/sign-in?fresh=1"
    platform.answer = httpx.Response(403, json={"code": "sign-in-not-recent", "sign_in_url": link})
    assert _run("decide", "7", "deny", console=f"https://[2001:db8::1]:{port}") == 1
    assert f"Sign in again at {httpx.URL(link)}" in capsys.readouterr().err


def test_ipv6_issuer_identity_is_still_exact(
    platform: _Platform, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    platform.issuer = "http://[0:0:0:0:0:0:0:1]/realm"
    platform.endpoint = "http://[::1]/realm/token"

    # Route the response by its synthetic provider path, regardless of IPv6 spelling.
    def handle(request: httpx.Request) -> httpx.Response:
        return (
            platform._provider(request)
            if request.url.path.startswith("/realm/")
            else platform.handle(request)
        )

    monkeypatch.setattr(
        "heartwood.cli._platform._client",
        lambda _ca_file: httpx.Client(transport=httpx.MockTransport(handle)),
    )
    assert _run("sign-in", issuer="http://[::1]/realm") == 1
    assert "discovery document names another issuer" in capsys.readouterr().err
    assert _run("sign-in", issuer=platform.issuer) == 0


@pytest.mark.parametrize(
    ("stage", "echo"),
    [("grant", "synthetic-device-code"), ("refresh", _REFRESH), ("console", _TOKEN)],
)
def test_http_diagnostics_hide_raw_reason_and_header_echoes_for_credential_requests(
    platform: _Platform,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    stage: str,
    echo: str,
) -> None:
    if stage == "refresh":
        assert _run("sign-in") == 0
    # OpenHands configures these loggers when the full suite imports its SDK.
    for name in ("httpx", "httpcore"):
        caplog.set_level(logging.DEBUG, logger=name)
        monkeypatch.setattr(logging.getLogger(name), "propagate", True)
    caplog.set_level(logging.DEBUG)
    with httpx.HTTPTransport(trust_env=False) as transport:
        transport._pool._network_backend = httpcore.MockBackend(
            [
                (
                    f"HTTP/1.1 400 reason-{echo}\r\n"
                    f"X-Synthetic-Echo: header-{echo}\r\n"
                    "Content-Length: 2\r\nConnection: close\r\n\r\n{}"
                ).encode()
            ]
        )

        def handle(request: httpx.Request) -> httpx.Response:
            if (stage == "console" and request.url.path == "/api/projects") or (
                stage in {"grant", "refresh"} and request.url.path.endswith("/token")
            ):
                return transport.handle_request(request)
            return platform.handle(request)

        monkeypatch.setattr(
            "heartwood.cli._platform._client",
            lambda _ca_file: httpx.Client(transport=httpx.MockTransport(handle)),
        )
        assert _run("projects") == 1

    assert echo not in caplog.text
    assert "returned status 400" in caplog.text

    # The filter remains installed, but HTTP diagnostics outside the scoped request work normally.
    caplog.clear()
    with httpx.HTTPTransport(trust_env=False) as transport:
        transport._pool._network_backend = httpcore.MockBackend(
            [b"HTTP/1.1 200 Useful Reason\r\nX-Useful: header\r\nContent-Length: 0\r\n\r\n"]
        )
        with httpx.Client(transport=transport) as http:
            assert http.get("https://unrelated.example.test").status_code == 200
    assert any(
        record.name == "httpx" and "Useful Reason" in record.getMessage()
        for record in caplog.records
    )
    assert any(
        record.name == "httpcore.http11" and "X-Useful" in record.getMessage()
        for record in caplog.records
    )
