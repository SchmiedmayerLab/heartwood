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
import termios
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import parse_qs

import httpx
import pytest

from heartwood.cli import _build_parser, main
from heartwood.schemas.platform_projection import SESSION_STATE_LABELS, SESSION_STATES

_ISSUER = "https://id.example.test/realms/research"
_CONSOLE = "https://console.example.test"
_TOKEN = "synthetic.console.token"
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


class _Platform:
    """A provider that approves each device grant at the first poll, and the console API."""

    def __init__(self) -> None:
        self.device_forms: list[dict[str, str]] = []
        self.calls: list[tuple[str, str, str | None, bytes]] = []
        self.projection: Any = json.loads(json.dumps(_PROJECTION))
        self.requests: list[dict[str, Any]] = [dict(_REQUEST)]
        self.answer: httpx.Response | None = None
        # What an applied operation reported, which only the decision's answer carries.
        self.reported: dict[str, Any] = {}
        self.now = 0.0

    def clock(self) -> SimpleNamespace:
        def sleep(seconds: float) -> None:
            self.now += seconds

        return SimpleNamespace(monotonic=lambda: self.now, sleep=sleep)

    def handle(self, request: httpx.Request) -> httpx.Response:
        if request.url.host == "id.example.test":
            return self._provider(request)
        authorization = request.headers.get("authorization")
        self.calls.append((request.method, request.url.path, authorization, request.content))
        if authorization != f"Bearer {_TOKEN}":
            return httpx.Response(401, json={"error": "authentication failed"})
        if request.method == "POST" and self.answer is not None:
            return self.answer
        if request.url.path == "/api/projects":
            return httpx.Response(200, json=self.projection)
        if request.url.path == "/api/requests":
            return httpx.Response(200, json={"requests": self.requests})
        if request.url.path == "/api/operations":
            return httpx.Response(200, json={"sequence": 4, "outcome": "accepted"})
        if request.url.path == "/api/requests/7/decision":
            decision = json.loads(request.content)["decision"]
            state = "applied" if decision == "approve" else "denied"
            return httpx.Response(200, json={**_REQUEST, "state": state, **self.reported})
        return httpx.Response(404, json={"error": "not found"})

    def _provider(self, request: httpx.Request) -> httpx.Response:
        name = request.url.path.rsplit("/", 1)[-1]
        if name == "openid-configuration":
            return httpx.Response(
                200,
                json={
                    "issuer": _ISSUER,
                    "device_authorization_endpoint": f"{_ISSUER}/device",
                    "token_endpoint": f"{_ISSUER}/token",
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
                    "verification_uri_complete": f"{_ISSUER}/activate?user_code=WDJB-MJHT",
                    "expires_in": 600,
                    "interval": 1,
                },
            )
        return httpx.Response(
            200, json={"access_token": _TOKEN, "token_type": "Bearer", "expires_in": 300}
        )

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
    monkeypatch.chdir(tmp_path)
    return synthetic


@pytest.fixture
def terminal(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> _Terminal:
    standard_input = _Terminal(capsys)
    monkeypatch.setattr("sys.stdin", standard_input)
    monkeypatch.setattr("termios.tcflush", standard_input.flush_input)
    return standard_input


def _run(*arguments: str) -> int:
    return main(
        [
            "platform",
            *arguments,
            "--console",
            _CONSOLE,
            "--issuer",
            _ISSUER,
            "--client-id",
            "heartwood-cli",
        ]
    )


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
    assert platform.posts() == [("/api/operations", operation.encode())]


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
def test_an_old_sign_in_prints_the_consoles_fresh_sign_in(
    platform: _Platform, capsys: pytest.CaptureFixture[str]
) -> None:
    platform.answer = httpx.Response(
        403,
        json={
            "error": "the change needs a sign-in within the last 900 seconds",
            "code": "sign-in-not-recent",
            "sign_in_url": f"{_CONSOLE}/oauth/sign-in?fresh=1",
        },
    )

    assert _run("decide", "7", "approve") == 1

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
        assert _run(*arguments) == 0
    assert _run("decide", "7", "deny") == 0

    captured = capsys.readouterr()
    shown = "".join(out + err for out, err in terminal.before_prompt)
    assert _TOKEN not in captured.out + captured.err + shown + caplog.text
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
