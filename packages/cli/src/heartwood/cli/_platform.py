# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""Platform sessions and request decisions from a terminal, through the platform console.

Routine commands refresh a sign-in from the operating system credential store. Decisions
always start their own in-memory device sign-in. The platform enforces the recent
sign-in bound for decisions and administrator changes.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import sys
from pathlib import Path
from typing import Literal, NoReturn
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from heartwood.cli._identity import (
    DeviceEndpoints,
    DeviceTokens,
    IdentityTokenError,
    _client,
    device_endpoints,
    device_tokens,
    endpoint_origin,
    parse_endpoint,
    printable,
    read_bounded,
    refresh_device_tokens,
    url_contains_secret,
    validate_issuer,
)
from heartwood.cli._platform_credentials import (
    PlatformCredentialError,
    platform_credentials,
)
from heartwood.gateway import display_safe_text
from heartwood.gateway._transport import require_protected_transport
from heartwood.schemas import JsonValue
from heartwood.schemas.platform_projection import (
    SESSION_STATE_LABELS,
    OfferedOperation,
    PlatformProjection,
)

# The console's scope alone: a token that also names a project is refused by the console
# and by every gateway.
SCOPES = ("openid", "svc-console")
SIGN_IN_NOT_RECENT = "sign-in-not-recent"
_MAXIMUM_RESPONSE_BYTES = 1_048_576
# A launch or deletion takes longer than a read; the console's route allows 90 seconds.
_CHANGE_TIMEOUT = httpx.Timeout(10.0, read=120.0)
_SIGN_IN_URL_LENGTH = 2048
_MAY_COMPLETE = (
    "the change may still complete, so check with `heartwood platform sessions` or `requests`"
)
_KINDS = {"launch": "session.launch", "stop": "session.stop", "delete": "session.delete"}
# The words of the console page's review and its outcome notices.
_TITLES = {
    "session.launch": "Launch Session",
    "session.stop": "Stop Session",
    "session.delete": "Delete Session",
}
_OUTCOMES = {
    "session.launch": "The launch was accepted. The session opens when its gateway is ready.",
    "session.stop": "The session was stopped.",
    "session.delete": "The session was deleted.",
}
_ROLES = {"owner": "Owner", "researcher": "Researcher"}
_FRESH_SIGN_IN = (
    "A decision needs a recent sign-in. Confirm the code in a private window or in a browser "
    "that is not signed in, so that the identity provider asks for your password."
)


class PlatformCommandError(RuntimeError):
    """A platform command that changed nothing, described for the terminal."""


class _NotRecentError(PlatformCommandError):
    def __init__(self, sign_in_url: str | None) -> None:
        super().__init__("the sign-in is older than the platform allows for this change")
        self.sign_in_url = sign_in_url


class WaitingRequest(BaseModel):
    """A request that waits for the person's decision, as the console lists it."""

    model_config = ConfigDict(extra="ignore", strict=True, frozen=True, hide_input_in_errors=True)

    request: int = Field(ge=0)
    requester: str
    project_id: str
    kind: str
    change: dict[str, JsonValue]
    deciding_role: Literal["owner", "administrator"]
    submitted_at: str
    expires_at: str
    stale: bool
    current: dict[str, JsonValue] | None
    # The decisions the platform accepts from the person now.
    decisions: tuple[Literal["approve", "deny"], ...] = Field(min_length=1)


class _WaitingRequests(BaseModel):
    model_config = ConfigDict(extra="ignore", strict=True, hide_input_in_errors=True)

    requests: list[WaitingRequest] = Field(max_length=1000)


def configure_platform(parser: argparse.ArgumentParser) -> None:
    """Attach the commands that manage the person's platform sessions and decide requests."""
    parser.set_defaults(ephemeral=False)
    connection = argparse.ArgumentParser(add_help=False)
    connection.add_argument(
        "--console", required=True, help="Origin of the platform console, such as https://host."
    )
    connection.add_argument("--issuer", required=True, help="OpenID Connect issuer URL.")
    connection.add_argument("--client-id", required=True, help="Public client of this command.")
    authentication = argparse.ArgumentParser(add_help=False, parents=[connection])
    authentication.add_argument(
        "--ca-file", type=Path, help="PEM certificate authorities for the provider and console."
    )
    authentication.add_argument(
        "--timeout",
        type=float,
        default=600.0,
        help="Seconds to wait for the sign-in; the provider's code lifetime also applies.",
    )
    routine = argparse.ArgumentParser(add_help=False, parents=[authentication])
    routine.add_argument(
        "--ephemeral",
        action="store_true",
        help="Run a device sign-in in memory without accessing the credential store.",
    )
    commands = parser.add_subparsers(
        dest="platform_command", required=True, metavar="<platform-command>"
    )
    commands.add_parser(
        "sign-in", parents=[authentication], help="Establish or renew the cached platform sign-in."
    )
    commands.add_parser(
        "sign-out",
        parents=[connection],
        help="Remove the platform's cached sign-in on this device.",
    )
    commands.add_parser(
        "projects", parents=[routine], help="List your projects and what each offers now."
    )
    commands.add_parser("sessions", parents=[routine], help="List your sessions and states.")
    for name, summary in (
        ("launch", "Launch your session in a project after confirming the proposal."),
        ("stop", "Stop your session in a project after confirming the proposal."),
        ("delete", "Delete your session in a project after confirming the proposal."),
    ):
        commands.add_parser(name, parents=[routine], help=summary).add_argument("project")
    commands.add_parser(
        "requests", parents=[routine], help="List the requests that wait for your decision."
    )
    decide = commands.add_parser(
        "decide",
        parents=[authentication],
        help="Approve or deny a request after a fresh sign-in and confirmation at a terminal.",
    )
    decide.add_argument("request", type=_request_number, metavar="REQUEST")
    decide.add_argument("decision", choices=("approve", "deny"))


def _request_number(value: str) -> int:
    if not value.isdecimal() or len(value) > 18:
        raise argparse.ArgumentTypeError("expected the request number that `requests` lists")
    return int(value)


def handle_platform(args: argparse.Namespace) -> int:
    """Run one platform command using a cached or fresh device sign-in."""
    command = args.platform_command
    changing = command in _KINDS or command == "decide"
    if changing and not sys.stdin.isatty():
        print(
            "This change needs confirmation at a terminal, and standard input is not one. "
            "Nothing was changed.",
            file=sys.stderr,
        )
        return 1
    try:
        console = _console_origin(args.console)
        validate_issuer(args.issuer)
        if command == "sign-out":
            with platform_credentials(console, args.issuer, args.client_id, SCOPES) as credentials:
                credentials.delete()
            print("Signed out of the platform CLI on this device.")
            return 0
        if command == "decide":
            print(_FRESH_SIGN_IN, file=sys.stderr)
        with _client(args.ca_file) as http:
            token = _access_token(http, args, console, fresh=command == "decide" or args.ephemeral)
            if command == "sign-in":
                print("Signed in to the platform CLI.")
                return 0
            api = _Console(http, console, token)
            if command == "projects":
                print(api.redact(format_projects(api.projection())))
            elif command == "sessions":
                print(api.redact(format_sessions(api.projection())))
            elif command == "requests":
                print(api.redact(format_requests(api.waiting())))
            elif command in _KINDS:
                _operate(api, _KINDS[command], args.project)
            else:
                _decide(api, args.request, args.decision)
    except PlatformCredentialError as error:
        print(f"Platform sign-in storage failed: {error}.", file=sys.stderr)
        if command != "sign-out":
            print("Use --ephemeral on a routine command for an in-memory sign-in.", file=sys.stderr)
        return 1
    except IdentityTokenError as error:
        print(f"Sign-in failed: {error}", file=sys.stderr)
        return 1
    except _NotRecentError as error:
        print(f"The platform refused the change: {error}.", file=sys.stderr)
        where = error.sign_in_url or "the platform console"
        print(
            f"Sign in again at {where}, which asks for your password, then run the command "
            "again and confirm its code in that browser.",
            file=sys.stderr,
        )
        return 1
    except PlatformCommandError as error:
        print(f"Platform command failed: {error}", file=sys.stderr)
        return 1
    return 0


def _access_token(
    http: httpx.Client, args: argparse.Namespace, console: str, *, fresh: bool
) -> str:
    def sign_in(endpoints: DeviceEndpoints) -> DeviceTokens:
        return device_tokens(
            http,
            endpoints,
            client_id=args.client_id,
            scopes=list(SCOPES),
            timeout_seconds=args.timeout,
            include_refresh=not fresh,
        )

    if fresh:
        return sign_in(device_endpoints(http, args.issuer)).access_token

    with platform_credentials(console, args.issuer, args.client_id, SCOPES) as credentials:
        cached = credentials.load()
        endpoints = device_endpoints(http, args.issuer)
        if cached is not None:
            if not printable(cached):
                raise PlatformCredentialError("the cached sign-in is unusable; run sign-out")
            refreshed = refresh_device_tokens(
                http, endpoints, client_id=args.client_id, refresh_token=cached
            )
            if refreshed is not None:
                if refreshed.refresh_token is not None and refreshed.refresh_token != cached:
                    credentials.save(refreshed.refresh_token)
                return refreshed.access_token
            credentials.delete()
        tokens = sign_in(endpoints)
        if tokens.refresh_token is None:
            raise PlatformCredentialError("the identity provider issued no refresh credential")
        credentials.save(tokens.refresh_token)
        return tokens.access_token


class _Console:
    """The console API with one command's bearer token, which never leaves this object."""

    def __init__(self, http: httpx.Client, origin: str, token: str) -> None:
        self._http = http
        self._origin = origin
        self._token = token

    def __repr__(self) -> str:
        return f"_Console({self._origin!r})"

    def redact(self, text: str) -> str:
        """Remove the active bearer from text, rendered JSON, and percent-encoded echoes."""
        escaped = json.dumps(self._token)[1:-1]
        redacted = text.replace(escaped, "[redacted]").replace(self._token, "[redacted]")
        if not url_contains_secret(redacted, self._token):
            return redacted
        # Drop only the affected lines without decoding unrelated text or changing its meaning.
        return "\n".join(
            "[redacted]" if url_contains_secret(line, self._token) else line
            for line in redacted.split("\n")
        )

    def projection(self) -> PlatformProjection:
        _, content = self._call("GET", "/api/projects")
        try:
            return PlatformProjection.model_validate_json(content)
        except ValidationError:
            pass
        raise PlatformCommandError("the console returned an unusable projection")

    def waiting(self) -> list[WaitingRequest]:
        _, content = self._call("GET", "/api/requests")
        try:
            return _WaitingRequests.model_validate_json(content).requests
        except ValidationError:
            pass
        raise PlatformCommandError("the console returned an unusable request list")

    def send(self, path: str, body: str) -> dict[str, object]:
        _, content = self._call("POST", path, body)
        try:
            answer = json.loads(content)
        except ValueError:
            answer = None
        if not isinstance(answer, dict):
            raise PlatformCommandError(f"the console returned an unusable answer; {_MAY_COMPLETE}")
        return answer

    def _call(self, method: str, path: str, body: str | None = None) -> tuple[int, bytes]:
        changing = body is not None
        headers = {"authorization": f"Bearer {self._token}", "accept": "application/json"}
        if changing:
            headers["content-type"] = "application/json"
        try:
            status, content = read_bounded(
                self._http,
                method,
                f"{self._origin}{path}",
                _MAXIMUM_RESPONSE_BYTES,
                headers=headers,
                content=body,
                timeout=_CHANGE_TIMEOUT if changing else self._http.timeout,
            )
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.InvalidURL):
            # Nothing reached the console.
            failure = "the console could not be reached"
        except httpx.HTTPError:
            # A change may have reached the console before the connection broke.
            failure = "the console's answer did not arrive"
            if changing:
                failure += f"; {_MAY_COMPLETE}"
        else:
            if content is None:
                raise PlatformCommandError(
                    "the console returned an unusable answer"
                    + (f"; {_MAY_COMPLETE}" if changing else "")
                )
            if status != 200:
                self._refused(status, content, changing=changing)
            return status, content
        raise PlatformCommandError(failure)

    def _refused(self, status: int, content: bytes, *, changing: bool) -> NoReturn:
        again = ""
        if status == 401:
            again = "; run the command again. Use sign-out first to clear a cached sign-in"
        elif changing and status >= 500:
            # The console, or the route in front of it, stops waiting before a launch ends.
            again = f"; {_MAY_COMPLETE}"
        try:
            answer = json.loads(content)
        except ValueError:
            answer = None
        if not isinstance(answer, dict):
            raise PlatformCommandError(f"the console answered {status}{again}")
        if status == 403 and answer.get("code") == SIGN_IN_NOT_RECENT:
            link = answer.get("sign_in_url")
            url = (
                parse_endpoint(link)
                if isinstance(link, str) and len(link) <= _SIGN_IN_URL_LENGTH
                else None
            )
            offered = (
                str(url)
                if url is not None
                and endpoint_origin(url) == self._origin
                and not url_contains_secret(str(url), self._token)
                else None
            )
            raise _NotRecentError(offered)
        error = answer.get("error")
        reason = display_safe_text(self.redact(error))[:500] if isinstance(error, str) else ""
        raise PlatformCommandError(
            f"the console answered {status}" + (f": {reason}" if reason else "") + again
        )


def _console_origin(value: str) -> str:
    url = parse_endpoint(value)
    if url is None or urlsplit(value).path not in {"", "/"} or "?" in value:
        raise PlatformCommandError("the console is an http(s) origin without path or query")
    origin = endpoint_origin(url)
    try:
        require_protected_transport(origin)
    except ValueError:
        raise PlatformCommandError("the console must use HTTPS or loopback") from None
    return origin


def _confirm(question: str) -> bool:
    # Only an answer typed after the prompt counts; input typed ahead of it is discarded.
    import termios  # POSIX only, like the terminal it flushes.

    with contextlib.suppress(OSError, ValueError, termios.error):
        termios.tcflush(sys.stdin.fileno(), termios.TCIFLUSH)
    print(f"{question} Type yes to confirm: ", end="", file=sys.stderr, flush=True)
    return sys.stdin.readline().strip().lower() == "yes"


def _compact(value: object) -> str:
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False)


def _operate(api: _Console, kind: str, project_id: str) -> None:
    projection = api.projection()
    project = next((item for item in projection.projects if item.project_id == project_id), None)
    if project is None:
        raise PlatformCommandError(f"{display_safe_text(project_id)} is not among your projects")
    offer = next((item for item in project.operations if item.operation.kind == kind), None)
    if offer is None:
        state = (
            "has no session"
            if project.session is None
            else f"has a session in the state {SESSION_STATE_LABELS[project.session.state]}"
        )
        raise PlatformCommandError(
            f"the platform offers no {kind} in {project_id} now; the project {state}"
        )
    body = _compact(offer.operation.model_dump(mode="json"))
    print(api.redact(format_proposal(offer)), file=sys.stderr)
    if not _confirm(f"{_TITLES[kind]} in {project_id}?"):
        print("Nothing was changed.")
        return
    api.send("/api/operations", body)
    print(_OUTCOMES[kind])
    if kind == "session.launch":
        print("Run `heartwood platform sessions` to follow its start.")


def _decide(api: _Console, number: int, decision: str) -> None:
    request = next((item for item in api.waiting() if item.request == number), None)
    if request is None:
        raise PlatformCommandError(f"request {number} does not wait for your decision")
    if request.stale and decision == "approve":
        raise PlatformCommandError(
            f"request {number} is stale: the registry changed since it was submitted, "
            "and the platform accepts only a denial"
        )
    if decision not in request.decisions:
        raise PlatformCommandError(
            f"you do not decide request {number}, which "
            + (
                "an owner of its project"
                if request.deciding_role == "owner"
                else "an administrator"
            )
            + " decides; the platform accepts only a denial from you"
        )
    body = _compact({"decision": decision})
    print(api.redact(format_decision(request, body)), file=sys.stderr)
    if not _confirm(f"{decision.capitalize()} request {number}?"):
        print("Nothing was changed.")
        return
    answer = api.send(f"/api/requests/{number}/decision", body)
    state = answer.get("state")
    print(
        f"Request {number} is {display_safe_text(api.redact(state))}."
        if isinstance(state, str)
        else f"Request {number} was decided."
    )
    invitation = answer.get("invitation")
    if isinstance(invitation, dict) and all(
        isinstance(invitation.get(name), str) for name in ("id", "code", "expires_at")
    ):
        # The decision's answer is the only place where the platform shows the code.
        fields = [display_safe_text(invitation.get(name)) for name in ("id", "code", "expires_at")]
        print(api.redact(f"Invitation {fields[0]}: code {fields[1]}, expires {fields[2]}"))
        print(
            "The platform shows this code only once; if it is lost, request a replacement "
            "invitation."
        )


def format_proposal(offer: OfferedOperation) -> str:
    """Return an offered operation's review, with the exact operation that is sent."""
    operation = offer.operation.model_dump(mode="json")
    lines = [
        _TITLES[offer.operation.kind],
        *(f"  - {effect}" for effect in offer.effects),
        f"Operation sent to the platform: {_compact(operation)}",
    ]
    return "\n".join(display_safe_text(line) for line in lines)


def format_decision(request: WaitingRequest, body: str) -> str:
    """Return a waiting request with the exact decision that is sent."""
    lines = [
        f"Request {request.request}: {request.kind} in {request.project_id}",
        f"  Requested by {request.requester}, decided by the {request.deciding_role} role",
        f"  Submitted {request.submitted_at}, expires {request.expires_at}",
        f"  Change: {_compact(request.change)}",
    ]
    if request.stale:
        lines.append(
            "  The registry changed since the request was submitted; the platform accepts "
            "only a denial."
        )
        if request.current is not None:
            lines.append(f"  Current state: {_compact(request.current)}")
    elif request.decisions == ("deny",):
        lines.append("  Another role decides the request; the platform accepts only a denial.")
    lines.append(f"Decision sent to the platform for request {request.request}: {body}")
    return "\n".join(display_safe_text(line) for line in lines)


def format_projects(projection: PlatformProjection) -> str:
    """Return each project with the person's role, session state and offered operations."""
    if not projection.projects:
        return "You are a member of no project."
    lines = []
    for project in projection.projects:
        state = (
            "no session"
            if project.session is None
            else f"session {SESSION_STATE_LABELS[project.session.state]}"
        )
        offered = ", ".join(_TITLES[item.operation.kind] for item in project.operations)
        lines.append(f"{project.project_id}  {_ROLES[project.role]}  {state}")
        lines.append(f"    Offered: {offered or 'nothing'}")
    return "\n".join(display_safe_text(line) for line in lines)


def format_sessions(projection: PlatformProjection) -> str:
    """Return the person's session in each project with its state and progress."""
    lines = []
    for project in projection.projects:
        session = project.session
        if session is None:
            continue
        lines.append(
            f"{project.project_id}  {SESSION_STATE_LABELS[session.state]}  {session.session_id}"
        )
        if session.startup is not None:
            startup = session.startup
            lines.append(f"    Step {startup.step} of {startup.steps}: {startup.description}")
        if session.failure is not None:
            lines.append(f"    {session.failure}")
        if session.origin is not None and session.state in {"running", "draining"}:
            lines.append(f"    {session.origin}")
        if session.started_at is not None:
            lines.append(f"    Started {session.started_at.isoformat()}")
        if session.ends_at is not None:
            lines.append(f"    Ends by {session.ends_at.isoformat()}")
    if not lines:
        return "You have no session."
    return "\n".join(display_safe_text(line) for line in lines)


def format_requests(requests: list[WaitingRequest]) -> str:
    """Return the requests that wait for the person's decision."""
    if not requests:
        return "No request waits for your decision."
    lines = []
    for request in requests:
        lines.append(
            f"{request.request}  {request.kind} in {request.project_id}  "
            f"requested by {request.requester}  expires {request.expires_at}"
            + (
                "  stale"
                if request.stale
                else "  deny only"
                if request.decisions == ("deny",)
                else ""
            )
        )
        lines.append(f"    {_compact(request.change)}")
    return "\n".join(display_safe_text(line) for line in lines)
