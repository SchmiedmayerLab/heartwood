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
launch context.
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
    SESSIONS,
    claims,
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
_CONSOLE_REDIRECT = "https://console.heartwood-platform.svc.cluster.local/oauth/callback"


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


def _console_token(cluster: Cluster, pod: str) -> str:
    """Sign the first researcher in at the console client and exchange for the control service."""
    client_secret = secret(cluster, PLATFORM, "heartwood-console-keycloak", "client-secret")
    signed_in = sign_in(
        cluster,
        pod,
        username="researcher-one",
        client_id="heartwood-console",
        client_secret=client_secret,
        redirect_uri=_CONSOLE_REDIRECT,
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


# Part 1 of the platform operations adds no member, so a rerun on a kept cluster puts the
# third researcher back into demo's membership directly in the control service's
# database. The insertion bypasses the journal and is test setup only.
_READD = """
import sqlite3, sys
with sqlite3.connect("/var/lib/heartwood-control/control.sqlite3") as connection:
    connection.execute(
        "INSERT OR IGNORE INTO member VALUES ('demo', ?, 'researcher')", (sys.argv[1],)
    )
"""


def _readd_third(cluster: Cluster) -> None:
    result = cluster.kubectl(
        "exec",
        f"--namespace={PLATFORM}",
        "heartwood-control-0",
        "--",
        "/opt/heartwood-platform/.venv/bin/python",
        "-I",
        "-c",
        _READD,
        THIRD,
    )
    assert result.returncode == 0, result.stderr


@pytest.fixture(scope="module")
def platform(cluster: Cluster, probe_image: str) -> Iterator[Platform]:
    _readd_third(cluster)
    with probe(cluster, "hw-operations-probe", probe_image) as pod:
        try:
            yield Platform(
                cluster,
                pod,
                _tokens(cluster, pod, FIRST, "researcher-one"),
                _tokens(cluster, pod, THIRD, "researcher-three"),
                _console_token(cluster, pod),
            )
        finally:
            for subject in (FIRST, THIRD):
                request(cluster, pod, "DELETE", launch_url(subject, "demo"), spawner_token(cluster))


def _mcp(platform: Platform, url: str, token: str, tool: str, **arguments: Any) -> tuple[int, Any]:  # noqa: ANN401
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
