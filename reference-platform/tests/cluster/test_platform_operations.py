# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""Removal of a project member through the control service's platform operations.

The first researcher holds the administrator role and signs in at the console client.
The third researcher is a member of project demo only. Both launch a session in demo and
obtain tokens for the control, data and job services. After the administrator removes the
third researcher, the catalog, DRS and job services and the control service each refuse
the third researcher's tokens, which were issued before the removal and have not expired,
while the same calls succeed for the first researcher. The catalog answers the former
member's tool call with a tool error, because the control service refuses the member's
launch context. The second researcher leaves demo and joins it again by an invitation
bound to their verified email address, which the console token that Keycloak issues
carries; the fixture adds the third researcher back the same way on a kept cluster.
"""

from __future__ import annotations

import time
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

import pytest
from identity import (
    CONTROL,
    FIRST,
    PLATFORM,
    SECOND,
    SESSIONS,
    claims,
    console_redirect,
    exchange,
    launch_url,
    probe,
    request,
    researcher,
    secret,
    sign_in,
    spawner_token,
)
from kube import Cluster

THIRD = "6d1f7c0a-51a4-4d0b-9c1e-0c5a6e2f0003"
_DATA = "https://heartwood-data.heartwood-platform.svc.cluster.local:8443"
_JOBS = "https://heartwood-jobs.heartwood-platform.svc.cluster.local:8443"
_OBJECT = "synthetic-cohort.participants.csv"


@dataclass(frozen=True)
class Member:
    """The service tokens of one researcher's session in project demo."""

    subject: str
    session: str
    control: str
    data: str
    jobs: str


@dataclass(frozen=True)
class Platform:
    cluster: Cluster
    pod: str
    first: Member
    third: Member
    console: str


def _tokens(cluster: Cluster, pod: str, subject: str, username: str) -> Member:
    status, launch = request(
        cluster, pod, "PUT", launch_url(subject, "demo"), spawner_token(cluster)
    )
    assert status == 200, launch
    client_secret = secret(
        cluster, SESSIONS, f"hw-gw-{launch['session']}", "keycloak-client-secret"
    )
    signed_in = sign_in(
        cluster,
        pod,
        username=username,
        client_id="hw-proj-demo",
        client_secret=client_secret,
        redirect_uri=launch["redirect_uri"],
    )
    exchanged = {}
    for service in ("control", "data", "jobs"):
        status, answer = exchange(
            cluster,
            pod,
            client_id="hw-proj-demo",
            client_secret=client_secret,
            subject_token=signed_in["access_token"],
            service=service,
            audience=f"heartwood-{service}",
        )
        assert status == 200, answer.get("error_description")
        exchanged[service] = answer["access_token"]
    return Member(subject, launch["session"], **exchanged)


def _console_token(cluster: Cluster, pod: str, username: str = "researcher-one") -> str:
    """Sign a researcher in at the console client and exchange for the control service."""
    client_secret = secret(cluster, PLATFORM, "heartwood-console-keycloak", "client-secret")
    signed_in = sign_in(
        cluster,
        pod,
        username=username,
        client_id="heartwood-console",
        client_secret=client_secret,
        redirect_uri=console_redirect(cluster),
        # The console client requires PKCE.
        pkce=True,
    )
    status, answer = exchange(
        cluster,
        pod,
        client_id="heartwood-console",
        client_secret=client_secret,
        subject_token=signed_in["access_token"],
        service="control",
        audience="heartwood-control",
    )
    assert status == 200, answer.get("error_description")
    token = answer["access_token"]
    assert claims(token)["azp"] == "heartwood-console"
    assert isinstance(token, str)
    return token


def _email(username: str) -> str:
    """Return the verified address that the realm gives a synthetic researcher."""
    return f"{username}@example.invalid"


def _invite(cluster: Cluster, pod: str, console: str, username: str) -> str:
    """Invite a researcher to demo by their verified email address and return the code."""
    status, invited = request(
        cluster,
        pod,
        "POST",
        f"{CONTROL}/v1/operations",
        console,
        {"kind": "member.invite", "project": "demo", "email": _email(username)},
    )
    assert status == 200, invited
    code = invited["invitation"]["code"]
    assert isinstance(code, str)
    return code


def _redeem(cluster: Cluster, pod: str, console: str, code: str) -> tuple[int, Any]:
    return request(
        cluster, pod, "POST", f"{CONTROL}/v1/invitations/redemption", console, {"code": code}
    )


def _ensure_member(cluster: Cluster, pod: str, console: str, subject: str, username: str) -> None:
    """Make a seeded researcher a member of demo again, for a rerun on a kept cluster.

    The launch answers 403 only to a subject who is not a member, so a fresh cluster,
    which seeds the researchers into demo, records no redemption.
    """
    status, _ = request(cluster, pod, "PUT", launch_url(subject, "demo"), spawner_token(cluster))
    if status != 403:
        assert status == 200
        return
    code = _invite(cluster, pod, console, username)
    status, answer = _redeem(cluster, pod, _console_token(cluster, pod, username), code)
    assert status == 200, answer


@pytest.fixture(scope="module")
def platform(cluster: Cluster, probe_image: str) -> Iterator[Platform]:
    with probe(cluster, "hw-operations-probe", probe_image) as pod:
        console = _console_token(cluster, pod)
        _ensure_member(cluster, pod, console, THIRD, "researcher-three")
        try:
            yield Platform(
                cluster,
                pod,
                _tokens(cluster, pod, FIRST, "researcher-one"),
                _tokens(cluster, pod, THIRD, "researcher-three"),
                console,
            )
        finally:
            # The second researcher's session is launched by a test; a failing test leaves it.
            for subject in (FIRST, SECOND, THIRD):
                request(cluster, pod, "DELETE", launch_url(subject, "demo"), spawner_token(cluster))


def _mcp(
    platform: Platform,
    url: str,
    token: str,
    tool: str,
    /,
    **arguments: Any,  # noqa: ANN401
) -> tuple[int, Any]:
    body = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": tool, "arguments": arguments},
    }
    return request(platform.cluster, platform.pod, "POST", f"{url}/mcp", token, body)


def _calls(platform: Platform, member: Member) -> dict[str, tuple[int, bool | None]]:
    """Call each service once with a member's tokens: the HTTP status and the tool error."""
    catalog_status, catalog = _mcp(
        platform,
        _DATA,
        member.data,
        "list_datasets",
        project_id="demo",
        operation_id=str(uuid.uuid4()),
    )
    drs_status, _ = request(
        platform.cluster,
        platform.pod,
        "GET",
        f"{_DATA}/ga4gh/drs/v1/objects/{_OBJECT}",
        member.data,
    )
    jobs_status, jobs = _mcp(platform, _JOBS, member.jobs, "describe_operations", project_id="demo")
    control_status, _ = request(
        platform.cluster, platform.pod, "GET", f"{CONTROL}/v1/launch-context", member.control
    )
    return {
        "catalog": (
            catalog_status,
            catalog["result"]["isError"] if catalog_status == 200 else None,
        ),
        "drs": (drs_status, None),
        "jobs": (jobs_status, jobs["result"]["isError"] if jobs_status == 200 else None),
        "control": (control_status, None),
    }


_ACCEPTED = {
    "catalog": (200, False),
    "drs": (200, None),
    "jobs": (200, False),
    "control": (200, None),
}


def test_a_project_token_cannot_request_roles_or_new_projects(platform: Platform) -> None:
    token = platform.third.control
    status, answer = _mcp(
        platform, CONTROL, token, "describe_platform_operations", project_id="demo"
    )
    assert status == 200, answer
    assert answer["result"]["isError"] is False, answer
    kinds = {item["kind"] for item in answer["result"]["structuredContent"]["request_kinds"]}
    assert kinds == {"member.invite", "member.remove", "allocation.request"}

    for change, reason in (
        (
            {
                "kind": "role.set",
                "project": "demo",
                "researcher": researcher(SECOND),
                "role": "owner",
            },
            "a session cannot request role.set",
        ),
        (
            {
                "kind": "member.invite",
                "project": "demo",
                "email": "owner@example.invalid",
                "role": "owner",
            },
            "a session invites researchers only",
        ),
        (
            {
                "kind": "project.request",
                "project": "requested",
                "billing_attribution_ref": "synthetic-billing",
                "policy_ref": "synthetic-policy",
            },
            "a session cannot request project.request",
        ),
    ):
        status, answer = request(
            platform.cluster,
            platform.pod,
            "POST",
            f"{CONTROL}/v1/requests/proposals",
            token,
            {"project_id": "demo", "change": change},
        )
        assert (status, answer) == (403, {"error": reason})


def test_a_removed_member_is_refused_by_every_service_with_a_valid_token(
    platform: Platform,
) -> None:
    assert _calls(platform, platform.third) == _ACCEPTED
    assert _calls(platform, platform.first) == _ACCEPTED

    status, removed = request(
        platform.cluster,
        platform.pod,
        "POST",
        f"{CONTROL}/v1/operations",
        platform.console,
        {"kind": "member.remove", "project": "demo", "researcher": researcher(THIRD)},
    )

    assert status == 200, removed
    assert removed["outcome"] == "applied"
    assert removed["revoked"] is True
    # The tokens were issued before the removal and are still valid.
    now = time.time()
    for token in (platform.third.control, platform.third.data, platform.third.jobs):
        assert claims(token)["exp"] > now
    assert _calls(platform, platform.third) == {
        "catalog": (200, True),
        "drs": (403, None),
        "jobs": (200, True),
        "control": (403, None),
    }
    assert _calls(platform, platform.first) == _ACCEPTED
    # The session is revoked: its namespace and gateway Secret are gone.
    namespace = platform.cluster.kubectl("get", "namespace", f"hw-s-{platform.third.session}")
    assert namespace.returncode != 0 or "Terminating" in namespace.stdout
    gateway_secret = platform.cluster.kubectl(
        "get", f"--namespace={SESSIONS}", "secret", f"hw-gw-{platform.third.session}"
    )
    assert gateway_secret.returncode != 0

    status, journal = request(
        platform.cluster, platform.pod, "GET", f"{CONTROL}/v1/journal", platform.console
    )
    assert status == 200, journal
    entry = journal["entries"][-1]
    assert entry["operation"] == {
        "kind": "member.remove",
        "project": "demo",
        "researcher": researcher(THIRD),
    }
    assert (entry["actor"], entry["channel"], entry["outcome"]) == (
        researcher(FIRST),
        "console",
        "applied",
    )


def test_a_member_rejoins_by_an_invitation_bound_to_their_verified_email(
    platform: Platform,
) -> None:
    second = _console_token(platform.cluster, platform.pod, "researcher-two")
    # Keycloak's console token carries the verified address that binds the invitation.
    # Checked before the removal, so the likeliest failure leaves the membership, which
    # other cluster tests rely on, as it was.
    assert claims(second)["email"] == _email("researcher-two")
    assert claims(second)["email_verified"] is True
    # The second researcher, whose membership the other tests of this module set up
    # themselves, leaves demo; an earlier run may have left them out already.
    status, removed = request(
        platform.cluster,
        platform.pod,
        "POST",
        f"{CONTROL}/v1/operations",
        platform.console,
        {"kind": "member.remove", "project": "demo", "researcher": researcher(SECOND)},
    )
    assert status in (200, 404), removed
    code = _invite(platform.cluster, platform.pod, platform.console, "researcher-two")

    status, redeemed = _redeem(platform.cluster, platform.pod, second, code)

    assert status == 200, redeemed
    assert (redeemed["project"], redeemed["role"]) == ("demo", "researcher")
    status, journal = request(
        platform.cluster, platform.pod, "GET", f"{CONTROL}/v1/journal", platform.console
    )
    assert status == 200, journal
    entry = journal["entries"][-1]
    assert entry["operation"]["kind"] == "invitation.redeem"
    assert (entry["actor"], entry["outcome"]) == (researcher(SECOND), "applied")
    assert code not in str(journal)
    assert _email("researcher-two") not in str(journal)


def test_a_session_requests_an_allocation_that_an_administrator_denies(
    platform: Platform,
) -> None:
    _ensure_member(platform.cluster, platform.pod, platform.console, SECOND, "researcher-two")
    second = _tokens(platform.cluster, platform.pod, SECOND, "researcher-two")
    change = {
        "kind": "allocation.request",
        "project": "demo",
        "category": "compute",
        "amount": "61",
    }
    status, proposed = _mcp(
        platform,
        CONTROL,
        second.control,
        "propose_platform_change",
        project_id="demo",
        tool="submit_platform_change",
        arguments={"change": change},
    )
    assert status == 200, proposed
    assert proposed["result"]["isError"] is False, proposed
    assert proposed["result"]["structuredContent"]["platform_change"]["deciding_role"] == (
        "administrator"
    )
    operation = str(uuid.uuid4())
    # The operation binding, which a Heartwood gateway adds, names the session's project.
    status, submitted = _mcp(
        platform,
        CONTROL,
        second.control,
        "submit_platform_change",
        project_id="demo",
        operation_id=operation,
        change=change,
    )
    assert status == 200, submitted
    queued = submitted["result"]["structuredContent"]
    assert (queued["status"], queued["project_context_id"]) == ("queued", second.session)
    request_id = int(queued["backend_operation_ref"].removeprefix("request-"))

    status, denied = request(
        platform.cluster,
        platform.pod,
        "POST",
        f"{CONTROL}/v1/requests/{request_id}/decision",
        platform.console,
        {"decision": "deny"},
    )

    assert status == 200, denied
    status, observed = _mcp(
        platform,
        CONTROL,
        second.control,
        "get_platform_change",
        project_id="demo",
        operation_id=operation,
    )
    assert status == 200, observed
    assert observed["result"]["structuredContent"]["status"] == "denied"
    status, journal = request(
        platform.cluster, platform.pod, "GET", f"{CONTROL}/v1/journal", platform.console
    )
    assert status == 200, journal
    # The journal entries are found by the gateway's operation identifier and session.
    (waiting,) = [entry for entry in journal["entries"] if entry["operation_id"] == operation]
    assert (waiting["outcome"], waiting["channel"], waiting["session"]) == (
        "waiting",
        "agent",
        second.session,
    )
    assert journal["entries"][-1]["request"] == waiting["sequence"]


def test_a_project_token_makes_no_direct_change_and_reads_no_journal(platform: Platform) -> None:
    body = {"kind": "allocation.set", "project": "demo", "category": "compute", "amount": "60"}
    status, answer = request(
        platform.cluster,
        platform.pod,
        "POST",
        f"{CONTROL}/v1/operations",
        platform.first.control,
        body,
    )
    assert status == 403
    assert answer == {"error": "a project token makes no direct change"}
    status, refused = request(
        platform.cluster, platform.pod, "GET", f"{CONTROL}/v1/journal", platform.first.control
    )
    assert status == 403
    assert refused == {"error": "the journal needs the administrator role"}
