# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""Requests from a session that an administrator decides in the platform console.

The second researcher, a member of demo without the administrator role, launches a
session through the console. Its gateway's project token then sends allocation requests
with the operation binding that a Heartwood gateway adds to the calls of the session's
agent. The first researcher, an administrator, finds them in the console's list and
decides them there. values-kind.yaml bounds the decider's sign-in to 60 seconds, so
the administrator signs in again before each decision.
"""

from __future__ import annotations

import json
import re
import secrets
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

import console
import pytest
from browser import Browser, poll
from console import CONSOLE
from heartwood_platform.control.gateways import GatewayPodSettings
from identity import (
    CONTROL,
    SECOND,
    SESSIONS,
    SessionTokens,
    load_researcher_identifiers,
    probe,
    request,
    researcher,
    secret,
)
from kube import Cluster
from test_console_sessions import _offer, _project, _send, _signed_in


@dataclass(frozen=True)
class Agent:
    """The project token of the second researcher's session in demo, as its gateway holds it.

    The module's tests outlast a token's lifetime, so the token is renewed before it expires,
    as a gateway does.
    """

    tokens: SessionTokens
    session: str

    @property
    def token(self) -> str:
        """The control service token, valid for at least another minute."""
        return self.tokens["control"]


@pytest.fixture(scope="module")
def pod(cluster: Cluster, probe_image: str) -> Iterator[str]:
    load_researcher_identifiers(cluster)
    with probe(cluster, "hw-console-requests-probe", probe_image) as name:
        yield name


@contextmanager
def _launched(cluster: Cluster, pod: str) -> Iterator[None]:
    """Launch the second researcher's stopped session in demo for the block, then stop it."""
    browser = _signed_in(cluster, pod, "researcher-two")

    def launch_offer() -> dict[str, Any] | None:
        # A session that is still stopping offers no launch.
        project = _project(browser, "demo")
        kinds = {offer["operation"]["kind"] for offer in project["operations"]}
        return _offer(project, "session.launch") if "session.launch" in kinds else None

    # A pod stopped while it starts can stay terminating for its grace period, which the
    # control service's own wait for a previous pod's removal outlasts.
    _send(
        browser,
        poll(
            "the launch offer of the stopped session",
            launch_offer,
            timeout=GatewayPodSettings.removal_timeout_seconds,
        ),
    )
    try:
        yield
    finally:
        _send(browser, _offer(_project(browser, "demo"), "session.stop"))


@pytest.fixture(scope="module")
def agent(cluster: Cluster, pod: str) -> Iterator[Agent]:
    """Launch the second researcher's session and take its gateway's project token.

    The session is stopped once the token is taken, because a request needs the session
    but not its running gateway, and it is deleted at the end. A stop removes the
    session's redirect URI from the project client, so each renewal of the token
    launches the session again for its sign-in and stops it afterwards.
    """
    browser = _signed_in(cluster, pod, "researcher-two")
    demo = _project(browser, "demo")
    if demo["session"] is not None:
        _send(browser, _offer(demo, "session.delete"))
    session = _send(browser, _offer(_project(browser, "demo"), "session.launch"))["session"]
    try:
        client_secret = secret(cluster, SESSIONS, f"hw-gw-{session}", "keycloak-client-secret")
        _send(browser, _offer(_project(browser, "demo"), "session.stop"))
        tokens = SessionTokens(
            cluster,
            pod,
            username="researcher-two",
            client_id="hw-proj-demo",
            client_secret=client_secret,
            redirect_uri=f"https://{session}.sessions.heartwood.test/oauth_callback",
            services=("control",),
            around=lambda: _launched(cluster, pod),
        )
        yield Agent(tokens, session)
    finally:
        fresh = _signed_in(cluster, pod, "researcher-two")
        current = _project(fresh, "demo")
        if current["session"] is not None:
            _send(fresh, _offer(current, "session.delete"))


def _change(amount: str) -> dict[str, str]:
    return {
        "kind": "allocation.request",
        "project": "demo",
        "category": "compute",
        "amount": amount,
    }


def _allocated(cluster: Cluster, pod: str, agent: Agent) -> str:
    """Return demo's compute allocation, as a proposal's effects name it.

    A proposal of the current amount is refused, so a second amount is asked for then.
    """
    refused: object = None
    for amount in ("1", "2"):
        status, proposed = request(
            cluster,
            pod,
            "POST",
            f"{CONTROL}/v1/requests/proposals",
            agent.token,
            {"project_id": "demo", "change": _change(amount)},
        )
        if status == 409:
            refused = proposed
            continue
        assert status == 200, proposed
        found = re.search(rf"changes from (\S+) to {amount} ", proposed["effects"][0])
        assert found is not None, proposed["effects"]
        return found.group(1)
    raise AssertionError(f"no proposal named the allocation: {refused}")


def _submit(cluster: Cluster, pod: str, agent: Agent, amount: str | None = None) -> str:
    """Propose and submit an allocation request as the session's gateway does."""
    change = _change(amount or f"{secrets.randbelow(1000) + 1100}")
    status, proposed = request(
        cluster,
        pod,
        "POST",
        f"{CONTROL}/v1/requests/proposals",
        agent.token,
        {"project_id": "demo", "change": change},
    )
    assert status == 200, proposed
    operation = str(uuid.uuid4())
    status, submitted = request(
        cluster,
        pod,
        "POST",
        f"{CONTROL}/v1/requests",
        agent.token,
        {"project_id": "demo", "operation_id": operation, "change": change},
    )
    assert status == 200, submitted
    assert submitted["state"] == "waiting"
    return operation


def _withdraw(cluster: Cluster, pod: str, agent: Agent, operation: str) -> dict[str, Any]:
    status, observed = request(
        cluster,
        pod,
        "POST",
        f"{CONTROL}/v1/requests/withdrawals",
        agent.token,
        {
            "project_id": "demo",
            "operation_id": str(uuid.uuid4()),
            "target_operation_id": operation,
        },
    )
    assert status == 200, observed
    assert isinstance(observed, dict)
    return observed


def _listed(browser: Browser, *, own: bool = False) -> dict[str, dict[str, Any]]:
    """Return the requested console queue by operation identifier."""
    suffix = "?own=true" if own else ""
    status, headers, text = console.fetch(browser, f"{CONSOLE}/api/requests{suffix}")
    assert status == 200, text[:300]
    assert headers["cache-control"] == ["no-store"]
    return {item["operation_id"]: item for item in json.loads(text)["requests"]}


def test_a_member_proposes_submits_lists_and_withdraws_their_request_in_the_console(
    cluster: Cluster, pod: str
) -> None:
    member = _signed_in(cluster, pod, "researcher-two")
    change = {
        "kind": "project.request",
        "project": f"requested-{uuid.uuid4().hex[:8]}",
        "billing_attribution_ref": "synthetic-billing",
        "policy_ref": "synthetic-policy",
    }
    csrf = console.csrf(member)
    status, proposal = console.change(
        member, "/api/requests/proposals", {"change": change}, csrf=csrf
    )
    assert status == 200, proposal
    assert proposal["deciding_role"] == "administrator"
    assert proposal["effects"]
    operation = str(uuid.uuid4())
    status, request = console.change(
        member,
        "/api/requests",
        {
            "change": change,
            "operation_id": operation,
            "proposal_sha256": proposal["proposal_sha256"],
        },
        csrf=csrf,
    )
    assert status == 200, request
    assert request["state"] == "waiting"
    waiting = _listed(member, own=True)[operation]
    assert waiting["requester"] == researcher(SECOND)
    assert waiting["decisions"] == []
    assert waiting["effects"] == proposal["effects"]
    assert operation not in _listed(member)

    status, withdrawn = console.change(
        member,
        "/api/requests/withdrawals",
        {"operation_id": str(uuid.uuid4()), "target_operation_id": operation},
        csrf=csrf,
    )
    assert status == 200, withdrawn
    assert withdrawn["status"] == "completed"
    assert withdrawn["request"]["state"] == "withdrawn"
    assert operation not in _listed(member, own=True)


def _decide(cluster: Cluster, pod: str, number: int, decision: str) -> dict[str, Any]:
    # A fresh sign-in, because decisions need one within the 60 seconds of values-kind.yaml.
    administrator = _signed_in(cluster, pod, "researcher-one")
    status, answer = console.change(
        administrator,
        f"/api/requests/{number}/decision",
        {"decision": decision},
        csrf=console.csrf(administrator),
    )
    assert status == 200, answer
    return answer


def test_an_agent_request_waits_in_the_console_until_it_is_withdrawn(
    cluster: Cluster, pod: str, agent: Agent
) -> None:
    operation = _submit(cluster, pod, agent)
    administrator = _signed_in(cluster, pod, "researcher-one")
    listed = _listed(administrator)[operation]
    assert (listed["requester"], listed["channel"], listed["session"]) == (
        researcher(SECOND),
        "agent",
        agent.session,
    )
    assert listed["kind"] == "allocation.request"
    assert listed["decisions"] == ["approve", "deny"]
    assert listed["effects"][0].startswith("The compute allocation of demo changes from")

    observed = _withdraw(cluster, pod, agent, operation)

    assert observed["status"] == "completed"
    assert observed["request"]["state"] == "withdrawn"
    assert operation not in _listed(administrator)


def test_a_decided_request_is_not_withdrawn(cluster: Cluster, pod: str, agent: Agent) -> None:
    operation = _submit(cluster, pod, agent)
    administrator = _signed_in(cluster, pod, "researcher-one")
    number = _listed(administrator)[operation]["request"]

    assert _decide(cluster, pod, number, "deny")["state"] == "denied"

    assert operation not in _listed(administrator)
    observed = _withdraw(cluster, pod, agent, operation)
    assert observed["request"]["state"] == "denied"
    assert observed["reason"].endswith("was already denied; nothing was withdrawn.")


def test_an_approved_request_applies_its_change(cluster: Cluster, pod: str, agent: Agent) -> None:
    before = _allocated(cluster, pod, agent)
    amount = f"{secrets.randbelow(1000) + 1100}"
    operation = _submit(cluster, pod, agent, amount)
    administrator = _signed_in(cluster, pod, "researcher-one")
    number = _listed(administrator)[operation]["request"]

    try:
        assert _decide(cluster, pod, number, "approve")["state"] == "applied"
        assert _allocated(cluster, pod, agent) == amount
    finally:
        # Later modules of the stage find demo's allocation as it was.
        restorer = _signed_in(cluster, pod, "researcher-one")
        status, answer = console.change(
            restorer,
            "/api/operations",
            console.review(
                restorer,
                {
                    "kind": "allocation.set",
                    "project": "demo",
                    "category": "compute",
                    "amount": before,
                },
            ),
            csrf=console.csrf(restorer),
        )
        assert status == 200, answer

    status, observed = request(
        cluster,
        pod,
        "GET",
        f"{CONTROL}/v1/requests/operations/{operation}?project_id=demo",
        agent.token,
    )
    assert status == 200, observed
    assert (observed["status"], observed["request"]["state"]) == ("completed", "applied")
    assert operation not in _listed(administrator)
