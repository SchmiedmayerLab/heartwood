# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""Member invitations: codes shown once, stored as digests, redeemed once by their subject."""

from __future__ import annotations

import hashlib
import json
import secrets
import sqlite3
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path
from threading import Barrier, Event
from typing import Any

import pytest
from heartwood_platform.common.tokens import ConsoleUser, Researcher
from heartwood_platform.control.invitations import email_digest
from heartwood_platform.control.operations import Operation
from heartwood_platform.control.registry import RegistryState
from heartwood_platform.control.requests import DecisionBody, OperationScopeError, PlatformRequest
from httpx2 import Response
from test_control_app import _ALICE, _BOB, Platform, _id
from test_operations import _ADMIN, _OUTSIDER, _OWNER, _platform
from test_requests import (
    _ALLOCATION,
    _REMOVE,
    _ROLE,
    _decide,
    _propose,
    _quote,
    _request,
    _session,
    _since,
    _submit,
)

_EMAIL = "Invitee@Example.invalid"


@pytest.fixture
def platform(tmp_path: Path) -> Platform:
    return _platform(tmp_path)


def _invite(platform: Platform, inviter: str, **fields: Any) -> Response:  # noqa: ANN401
    return platform.confirm(
        {"kind": "member.invite", "project": "demo", "email": _EMAIL, **fields},
        headers=platform.console(inviter),
    )


def _redeem(platform: Platform, subject: str, code: str, **claims: Any) -> Response:  # noqa: ANN401
    return platform.client.post(
        "/v1/invitations/redemption",
        json={"code": code},
        headers=platform.console(subject, **claims),
    )


def _replace(
    platform: Platform, issuer: str, invitation: str, *, project: str = "demo"
) -> Response:
    return platform.confirm(
        {"kind": "invitation.replace", "project": project, "invitation": invitation},
        headers=platform.console(issuer),
    )


def _stored(platform: Platform) -> bytes:
    """Every byte the control database holds."""
    return (platform.registry._path).read_bytes()


def _operation(entry: dict[str, object]) -> dict[str, Any]:
    operation = entry["operation"]
    assert isinstance(operation, dict)
    return operation


def _journal_text(platform: Platform) -> str:
    return json.dumps(platform.journal.entries())


# Issuing


@pytest.mark.parametrize("inviter", [_OWNER, _ADMIN])
def test_an_owner_or_administrator_receives_the_code_once_and_nothing_stores_it(
    platform: Platform, inviter: str
) -> None:
    invited = _invite(platform, inviter, role="owner", email=_EMAIL)

    assert invited.status_code == 200, invited.text
    body = invited.json()
    assert body["outcome"] == "applied"
    code = body["invitation"]["code"]
    assert len(code) == 32
    assert body["invitation"]["expires_at"] == (platform.now + timedelta(hours=72)).isoformat()
    (entry,) = platform.journal.entries()
    assert entry["operation"] == {
        "kind": "member.invite",
        "project": "demo",
        "role": "owner",
        "email_bound": True,
        "invitation": body["invitation"]["id"],
    }
    # Neither the code nor the email address is kept: the database holds their digests.
    for secret in (code, _EMAIL, _EMAIL.lower()):
        assert secret.encode() not in _stored(platform)
        assert secret not in _journal_text(platform)


def test_a_researcher_invites_by_request_and_the_decider_alone_receives_the_code(
    platform: Platform,
) -> None:
    assert _invite(platform, _ALICE).status_code == 403
    session = _session(platform, _ALICE)
    change = {"kind": "member.invite", "project": "demo", "role": "researcher", "email": _EMAIL}
    proposed = _propose(platform, session, change)
    assert proposed.json()["change"] == change
    assert proposed.json()["basis"] == {
        "deciding_role": "owner",
        "requester_since": _since(platform, _ALICE),
    }
    assert _EMAIL not in " ".join(proposed.json()["effects"])
    submitted = _submit(platform, session, change, "operation-1")
    request = submitted.json()
    assert request["deciding_role"] == "owner"
    # A session sees whether its request binds an address, never the address.
    assert request["change"]["email_bound"] is True
    assert _EMAIL not in submitted.text
    observe = "/v1/requests/operations/operation-1?project_id=demo"
    waiting = platform.client.get(observe, headers=session)
    assert waiting.json()["request"]["change"]["email_bound"] is True
    assert _EMAIL not in waiting.text
    waiting_console = platform.client.get(observe, headers=platform.console(_ALICE))
    assert waiting_console.json()["request"]["change"]["email"] == _EMAIL
    # The decider sees the address in the listing; the address waits in the database
    # only while the request does.
    (listed,) = platform.client.get("/v1/requests", headers=platform.console(_OWNER)).json()[
        "requests"
    ]
    assert listed["change"]["email"] == _EMAIL
    assert _EMAIL.encode() in _stored(platform)

    approved = _decide(platform, _OWNER, request["request"], "approve")

    assert approved.status_code == 200, approved.text
    code = approved.json()["invitation"]["code"]
    assert approved.json()["state"] == "applied"
    # The invitation's report is nested and leaves the request's own expiry as it was.
    assert approved.json()["expires_at"] == request["expires_at"]
    assert approved.json()["invitation"]["expires_at"] != request["expires_at"]
    assert _EMAIL.encode() not in _stored(platform)
    assert approved.json()["change"]["email_bound"] is True
    # The requester's observation, which a session's agent reads, has no code, nor has the
    # journal or any later listing.
    observed = platform.client.get(observe, headers=session)
    assert observed.json()["status"] == "completed"
    assert code not in observed.text
    assert _EMAIL not in observed.text
    assert code not in _journal_text(platform)
    assert _EMAIL not in _journal_text(platform)
    assert code.encode() not in _stored(platform)
    repeated = _decide(platform, _OWNER, request["request"], "approve")
    assert repeated.status_code == 409
    assert repeated.json() == {"error": "the request is applied"}
    assert len(platform.invitations.open("demo")) == 1
    assert _redeem(platform, _OUTSIDER, code, email=_EMAIL, email_verified=True).status_code == 200


def test_an_invitation_to_an_unknown_project_is_refused(platform: Platform) -> None:
    refused = _invite(platform, _ADMIN, project="absent")
    assert refused.status_code == 404


# Redemption


@pytest.mark.parametrize(("issuer", "recipient"), [(_OWNER, _OUTSIDER), (_ADMIN, _ADMIN)])
def test_redemption_makes_the_redeemer_a_member_once(
    platform: Platform, issuer: str, recipient: str
) -> None:
    code = _invite(platform, issuer, role="owner").json()["invitation"]["code"]

    redeemed = _redeem(platform, recipient, code, email=_EMAIL, email_verified=True)

    assert redeemed.status_code == 200, redeemed.text
    assert redeemed.json()["project"] == "demo"
    assert redeemed.json()["role"] == "owner"
    with platform.registry.change() as state:
        assert state.role(recipient, "demo") == "owner"
    entry = platform.journal.entries()[-1]
    assert entry["outcome"] == "applied"
    assert entry["actor"] == _id(recipient)
    assert _operation(entry)["kind"] == "invitation.redeem"
    # Single use: the code names no invitation any more, for anybody.
    for subject in (recipient, "0b9f5d1e-7c64-4f0e-9d53-6f6f3f0f1a20"):
        again = _redeem(platform, subject, code)
        assert again.status_code == 404
        assert again.json() == {"error": "no valid invitation has this code"}


def test_a_member_does_not_redeem_an_invitation_to_their_project(platform: Platform) -> None:
    code = _invite(platform, _OWNER).json()["invitation"]["code"]
    assert _redeem(platform, _ALICE, code, email=_EMAIL, email_verified=True).status_code == 409
    # The invitation stays open for somebody else.
    assert _redeem(platform, _OUTSIDER, code, email=_EMAIL, email_verified=True).status_code == 200


def test_a_project_token_redeems_nothing(platform: Platform) -> None:
    code = _invite(platform, _OWNER).json()["invitation"]["code"]
    session = _session(platform, _ALICE)
    refused = platform.client.post(
        "/v1/invitations/redemption", json={"code": code}, headers=session
    )
    assert refused.status_code == 403


@pytest.mark.parametrize(
    ("claims", "status"),
    [
        ({"email": "invitee@example.invalid", "email_verified": True}, 200),
        ({"email": _EMAIL, "email_verified": True}, 200),
        ({"email": "other@example.invalid", "email_verified": True}, 403),
        ({"email": _EMAIL, "email_verified": False}, 403),
        ({"email": _EMAIL}, 403),
        ({}, 403),
    ],
)
def test_a_code_bound_to_an_email_address_needs_that_verified_claim(
    platform: Platform, claims: dict[str, Any], status: int
) -> None:
    code = _invite(platform, _OWNER, email=_EMAIL).json()["invitation"]["code"]
    redeemed = _redeem(platform, _OUTSIDER, code, **claims)
    assert redeemed.status_code == status, redeemed.text
    if status == 403:
        assert redeemed.json() == {
            "error": "the invitation is bound to another verified email address"
        }
        assert platform.journal.entries()[-1]["outcome"] == "refused"
        # The invitation stays for the address it names.
        assert _redeem(platform, _BOB, code, email=_EMAIL, email_verified=True).status_code == 409


@pytest.mark.parametrize(
    "fields", [{}, {"email": " "}, {"email": _EMAIL, "any_email": False}, {"any_email": True}]
)
def test_direct_and_requested_invitations_require_a_named_recipient(
    platform: Platform, fields: dict[str, object]
) -> None:
    change = {"kind": "member.invite", "project": "demo", **fields}
    direct = platform.confirm(change, headers=platform.console(_OWNER))
    assert direct.status_code == 422
    assert _propose(platform, platform.console(_ALICE), change).status_code == 422


def test_blank_code_is_refused(platform: Platform) -> None:
    assert _redeem(platform, _OUTSIDER, " ").status_code == 422


def test_only_issuer_can_replace_an_unused_code(platform: Platform) -> None:
    original = _invite(platform, _OWNER).json()["invitation"]
    assert _replace(platform, _ADMIN, original["id"]).status_code == 404
    platform.now += timedelta(hours=1)
    replaced = _replace(platform, _OWNER, original["id"])
    assert replaced.status_code == 200, replaced.text
    replacement = replaced.json()["invitation"]
    assert replacement["expires_at"] == original["expires_at"]
    assert replacement["id"] == original["id"]
    assert replacement["code"] not in _journal_text(platform)
    assert replacement["code"].encode() not in _stored(platform)
    assert _redeem(platform, _OUTSIDER, original["code"]).status_code == 404
    assert _redeem(platform, _OUTSIDER, replacement["code"]).status_code == 403
    assert (
        _redeem(
            platform, _OUTSIDER, replacement["code"], email=_EMAIL, email_verified=True
        ).status_code
        == 200
    )


def test_the_replacement_endpoint_reports_redemption_only_to_the_authorized_issuer(
    platform: Platform,
) -> None:
    original = _invite(platform, _OWNER, role="owner").json()["invitation"]
    redeemed = _redeem(platform, _OUTSIDER, original["code"], email=_EMAIL, email_verified=True)
    assert redeemed.status_code == 200
    with platform.registry.change() as state:
        revision = state.revision()
        member_since = state.member_since(_OUTSIDER, "demo")
        assert member_since == revision

    conflict = _replace(platform, _OWNER, original["id"])
    assert conflict.status_code == 409
    assert conflict.json() == {"error": "the invitation was already redeemed"}
    # A refused review makes no change and writes no decision.
    for nonissuer in (_ADMIN, _OUTSIDER):
        refused = _replace(platform, nonissuer, original["id"])
        assert refused.status_code == 404
        assert refused.json() == {"error": "no open invitation"}

    audit = platform.client.get("/v1/journal", headers=platform.console(_ADMIN))
    assert audit.status_code == 200
    entries = audit.json()["entries"]
    assert [
        (entry["actor"], entry["operation"], entry["outcome"])
        for entry in entries
        if entry["operation"]["kind"] == "invitation.redeem"
    ] == [
        (
            _id(_OUTSIDER),
            {
                "kind": "invitation.redeem",
                "invitation": original["id"],
                "project": "demo",
                "role": "owner",
            },
            "applied",
        )
    ]
    assert [
        (entry["outcome"], entry["reason"])
        for entry in entries
        if entry["operation"]["kind"] == "invitation.replace"
    ] == []
    assert original["code"] not in audit.text
    assert _EMAIL.lower() not in audit.text.lower()

    with platform.registry.change() as state:
        assert state.revision() == revision
        assert state.member_since(_OUTSIDER, "demo") == member_since
        assert state.role(_OUTSIDER, "demo") == "owner"
        state.set_role(_OWNER, "demo", "researcher")
    for invitation in (original["id"], "0" * 16):
        refused = _replace(platform, _OWNER, invitation)
        assert refused.status_code == 403
        assert refused.json() == {"error": "the operation needs the owner role"}


def test_other_unavailable_invitations_have_the_same_replacement_response(
    platform: Platform,
) -> None:
    revoked = _invite(platform, _ADMIN).json()["invitation"]["id"]
    expired = _invite(platform, _ADMIN).json()["invitation"]["id"]
    revocation = platform.confirm(
        {"kind": "invitation.revoke", "project": "demo", "invitation": revoked},
        headers=platform.console(_ADMIN),
    )
    assert revocation.status_code == 200
    wrong_project = _replace(platform, _ADMIN, expired, project="other")
    assert wrong_project.status_code == 404
    assert wrong_project.json() == {"error": "no open invitation"}
    platform.now += timedelta(hours=72)
    for invitation in (revoked, expired, "0" * 16):
        refused = _replace(platform, _ADMIN, invitation)
        assert refused.status_code == 404
        assert refused.json() == {"error": "no open invitation"}


def test_interrupted_replacement_leaves_original_code_valid(platform: Platform) -> None:
    original = _invite(platform, _OWNER).json()["invitation"]
    with pytest.raises(RuntimeError, match="interrupted"), platform.registry.change() as state:  # noqa: PT012
        replacement = platform.invitations.replace(state, "demo", original["id"], _OWNER)
        raise RuntimeError("interrupted")
    assert _redeem(platform, _OUTSIDER, replacement.code).status_code == 404
    assert (
        _redeem(
            platform, _OUTSIDER, original["code"], email=_EMAIL, email_verified=True
        ).status_code
        == 200
    )


@pytest.mark.parametrize("replace_first", [True, False], ids=["replace-first", "redeem-first"])
def test_replacement_and_redemption_compete_in_the_registry(
    platform: Platform, monkeypatch: pytest.MonkeyPatch, replace_first: bool
) -> None:
    original = _invite(platform, _OWNER).json()["invitation"]
    operation = {"kind": "invitation.replace", "project": "demo", "invitation": original["id"]}
    headers = platform.console(_OWNER)
    proposed = platform.client.post(
        "/v1/operations/proposals", json=operation, headers=headers
    ).json()
    confirmation = {"operation": operation, "proposal_sha256": proposed["proposal_sha256"]}
    change = platform.registry.change
    locked = Event()
    competing = Event()

    @contextmanager
    def ordered_change() -> Iterator[RegistryState]:
        if locked.is_set():
            competing.set()
            with change() as state:
                yield state
        else:
            with change() as state:
                locked.set()
                assert competing.wait(5)
                yield state

    def redeem() -> Response:
        return _redeem(platform, _OUTSIDER, original["code"], email=_EMAIL, email_verified=True)

    def replace() -> Response:
        return platform.client.post("/v1/operations", json=confirmation, headers=headers)

    first, second = (replace, redeem) if replace_first else (redeem, replace)
    with monkeypatch.context() as patch, ThreadPoolExecutor(2) as pool:
        patch.setattr(platform.registry, "change", ordered_change)
        earlier = pool.submit(first)
        assert locked.wait(5)
        later = pool.submit(second)
        assert earlier.result(timeout=10).status_code == 200
        other = later.result(timeout=10)

    if replace_first:
        assert other.status_code == 404
        with platform.registry.change() as state:
            assert state.role(_OUTSIDER, "demo") is None
        replacement = earlier.result().json()["invitation"]["code"]
        assert (
            _redeem(platform, _OUTSIDER, replacement, email=_EMAIL, email_verified=True).status_code
            == 200
        )
    else:
        assert other.status_code == 409
        assert other.json() == {"error": "the invitation was already redeemed"}
        with platform.registry.change() as state:
            row = state.connection.execute(
                "SELECT code_sha256, state FROM invitation WHERE id = ?", (original["id"],)
            ).fetchone()
            assert row == (hashlib.sha256(original["code"].encode()).hexdigest(), "redeemed")
        assert platform.journal.entries()[-1]["reason"] == "no open invitation"
        assert original["code"] not in _journal_text(platform)
    with platform.registry.change() as state:
        assert state.role(_OUTSIDER, "demo") == "researcher"
        assert state.member_since(_OUTSIDER, "demo") == state.revision()
    assert (
        sum(
            entry["outcome"] == "applied" and _operation(entry)["kind"] == "invitation.redeem"
            for entry in platform.journal.entries()
        )
        == 1
    )


def test_redeemed_outcome_requires_the_issuers_exact_unused_replacement_review(
    platform: Platform,
) -> None:
    original = _invite(platform, _OWNER).json()["invitation"]
    second = _invite(platform, _OWNER).json()["invitation"]
    operation = {"kind": "invitation.replace", "project": "demo", "invitation": original["id"]}
    headers = platform.console(_OWNER)
    review = platform.client.post("/v1/operations/proposals", headers=headers, json=operation)
    confirmation = {"operation": operation, "proposal_sha256": review.json()["proposal_sha256"]}
    for item, subject in ((original, _OUTSIDER), (second, "another-subject")):
        assert (
            _redeem(platform, subject, item["code"], email=_EMAIL, email_verified=True).status_code
            == 200
        )

    for caller, body in (
        (platform.console(_ADMIN), confirmation),
        ({**headers, "x-heartwood-interface": "cli"}, confirmation),
        (headers, {**confirmation, "operation": {**operation, "invitation": second["id"]}}),
        (headers, {**confirmation, "proposal_sha256": "0" * 64}),
    ):
        refused = platform.client.post("/v1/operations", headers=caller, json=body)
        assert refused.status_code == 409
        assert "stale" in refused.json()["error"]
    conflict = platform.client.post("/v1/operations", headers=headers, json=confirmation)
    assert conflict.json() == {"error": "the invitation was already redeemed"}
    replay = platform.client.post("/v1/operations", headers=headers, json=confirmation)
    assert replay.status_code == 409
    assert "stale" in replay.json()["error"]


@pytest.mark.parametrize("existing", [False, True], ids=["first-launch", "previous-session"])
def test_removal_finishes_old_cleanup_before_the_rejoined_members_launch(
    platform: Platform, monkeypatch: pytest.MonkeyPatch, existing: bool
) -> None:
    previous = platform.launch(_BOB, "demo")["session"] if existing else None
    invitation = _invite(platform, _OWNER).json()["invitation"]
    operation = {"kind": "member.remove", "project": "demo", "researcher": _id(_BOB)}
    headers = platform.console(_OWNER)
    review = platform.client.post("/v1/operations/proposals", headers=headers, json=operation)
    confirmation = {"operation": operation, "proposal_sha256": review.json()["proposal_sha256"]}
    accepted, resume = Event(), Event()
    revoke = platform.operations._revoke

    def paused(subject: str, project: str) -> bool:
        accepted.set()
        assert resume.wait(10)
        return revoke(subject, project)

    monkeypatch.setattr(platform.operations, "_revoke", paused)
    # Retain the actual per-session lock so the competing launch can detect contention.
    with platform.launches.serialized(_BOB, "demo"):
        lock = platform.launches._locks[(_BOB, "demo")]
    with ThreadPoolExecutor(1) as pool:
        removal = pool.submit(
            platform.client.post, "/v1/operations", headers=headers, json=confirmation
        )
        try:
            assert accepted.wait(5)
            assert (
                _redeem(
                    platform, _BOB, invitation["code"], email=_EMAIL, email_verified=True
                ).status_code
                == 200
            )

            # If cleanup does not hold the lock, finish the new launch before letting
            # cleanup run. Otherwise release cleanup first so the waiting launch can proceed.
            if lock.acquire(blocking=False):
                lock.release()
            else:
                resume.set()
            current = platform.launch(_BOB, "demo")["session"]
        finally:
            resume.set()
        receipt = removal.result(10).json()

    assert current != previous
    session = platform.registry.session(_BOB, "demo")
    assert session is not None
    assert session.id == current
    assert f"/api/v1/namespaces/hw-s-{current}" in platform.kubernetes.objects
    assert current not in platform.inference.settlements
    if previous is not None:
        assert previous in platform.inference.settlements
    assert receipt["outcome"] == "applied"
    assert receipt["revoked"] is True
    applied = platform.journal.entries()[receipt["sequence"]]
    decision = platform.journal.entries()[applied["decision"]]
    assert (
        decision["proposal_sha256"] == receipt["proposal_sha256"] == confirmation["proposal_sha256"]
    )
    assert decision["outcome"] == "accepted"
    replay = platform.client.post("/v1/operations", headers=headers, json=confirmation)
    assert replay.status_code == 409
    assert platform.registry.is_member(_BOB, "demo")


def test_rejoining_after_failed_removal_cannot_use_the_retiring_session(
    platform: Platform,
) -> None:
    previous = platform.launch(_BOB, "demo")["session"]
    invitation = _invite(platform, _OWNER).json()["invitation"]
    failure = ("DELETE", f"/api/v1/namespaces/hw-s-{previous}")
    platform.kubernetes.failing.add(failure)
    removed = platform.confirm(
        {"kind": "member.remove", "project": "demo", "researcher": _id(_BOB)},
        headers=platform.console(_OWNER),
    ).json()
    assert removed["outcome"] == "failed"
    assert removed["revoked"] is False
    assert (
        _redeem(platform, _BOB, invitation["code"], email=_EMAIL, email_verified=True).status_code
        == 200
    )
    change = {"kind": "session.launch", "project": "demo"}
    refused = platform.confirm(change, headers=platform.console(_BOB))
    assert refused.status_code == 503
    assert refused.json() == {"error": "the session is being deleted"}

    def jobs_context() -> Response:
        return platform.client.post(
            "/v1/projects/demo/launch-context",
            headers={"Authorization": "Bearer jobs-token"},
            json={"subject": _BOB},
        )

    headers = platform.researcher(_BOB, "demo")
    researcher = Researcher(_BOB, "demo")
    context = jobs_context()
    proposal = _propose(platform, headers, _ALLOCATION)
    assert context.status_code == 404
    assert proposal.status_code == 403
    refused_request = _submit(platform, headers, _ALLOCATION, "work-request")
    assert refused_request.status_code == 403
    with pytest.raises(OperationScopeError):
        platform.requests.observe(researcher, "work-request", "demo", context_id=previous)

    # The namespace DELETE failed before local binding cleanup. Provisioning a
    # healthy session rebuilds the grant while the old session still exists.
    healthy = platform.launch(_ALICE, "demo")
    assert set(platform.registry.session_ids()) == {previous, healthy["session"]}
    binding = platform.kubernetes.kind("ClusterRoleBinding")["heartwood-openshell-node-reader"]
    assert binding["subjects"] == [
        {"kind": "ServiceAccount", "name": "openshell", "namespace": healthy["namespace"]}
    ]

    platform.kubernetes.failing.remove(failure)
    platform.launches.reconcile_grants()
    assert platform.registry.session_ids() == [healthy["session"]]
    assert f"/api/v1/namespaces/hw-s-{previous}" not in platform.kubernetes.objects
    launched = platform.confirm(change, headers=platform.console(_BOB))
    assert launched.status_code == 200
    current = launched.json()["session"]
    assert current != previous
    assert jobs_context().json() == {"project_context_id": current}
    request = _request(platform, headers, _ALLOCATION, operation_id="work-request")
    assert request["session"] == current
    with pytest.raises(OperationScopeError):
        platform.requests.observe(researcher, "work-request", "demo", context_id=previous)
    observed = platform.requests.observe(researcher, "work-request", "demo", context_id=current)
    assert observed.status == "queued"


@pytest.mark.parametrize("changed", ["expired", "rotated"])
def test_confirmation_checks_the_open_invitation_version(platform: Platform, changed: str) -> None:
    original = _invite(platform, _OWNER).json()["invitation"]
    headers = platform.console(_OWNER)
    operation = {"kind": "invitation.revoke", "project": "demo", "invitation": original["id"]}
    review = platform.client.post(
        "/v1/operations/proposals", headers=headers, json=operation
    ).json()
    if changed == "expired":
        platform.now += timedelta(hours=72)
    else:
        with platform.registry.change() as state:
            rotated = platform.invitations.replace(state, "demo", original["id"], _OWNER)
    refusal = platform.client.post(
        "/v1/operations",
        headers=headers,
        json={"operation": operation, "proposal_sha256": review["proposal_sha256"]},
    )
    assert refusal.status_code == 409
    if changed == "rotated":
        assert (
            _redeem(
                platform, _OUTSIDER, rotated.code, email=_EMAIL, email_verified=True
            ).status_code
            == 200
        )


def test_concurrent_issuer_rotations_leave_one_redeemable_code(platform: Platform) -> None:
    original = _invite(platform, _OWNER).json()["invitation"]
    operation = {"kind": "invitation.replace", "project": "demo", "invitation": original["id"]}
    headers = platform.console(_OWNER)
    review = platform.client.post("/v1/operations/proposals", headers=headers, json=operation)
    digest = review.json()["proposal_sha256"]
    start = Barrier(2, timeout=5)

    def replace() -> Response:
        start.wait()
        return platform.client.post(
            "/v1/operations",
            headers=headers,
            json={"operation": operation, "proposal_sha256": digest},
        )

    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(lambda _: replace(), range(2)))
    applied, stale = sorted(results, key=lambda response: response.status_code)
    assert (applied.status_code, stale.status_code) == (200, 409)
    replacement = applied.json()["invitation"]
    assert replacement["id"] == original["id"]
    for item, expected in ((original, 404), (replacement, 200)):
        assert (
            _redeem(
                platform, _OUTSIDER, item["code"], email=_EMAIL, email_verified=True
            ).status_code
            == expected
        )


def test_the_invitation_table_requires_a_recipient_digest(platform: Platform) -> None:
    original = _invite(platform, _OWNER).json()["invitation"]
    with (
        pytest.raises(sqlite3.IntegrityError, match="NOT NULL constraint failed"),
        platform.registry.change() as state,
    ):
        state.connection.execute(
            "UPDATE invitation SET email_sha256 = NULL WHERE id = ?", (original["id"],)
        )


def test_an_invitation_expires_after_its_lifetime(platform: Platform) -> None:
    invited = _invite(platform, _OWNER).json()
    platform.now += timedelta(hours=72)

    expired = _redeem(platform, _OUTSIDER, invited["invitation"]["code"])

    assert expired.status_code == 404
    outcomes = [
        (entry["outcome"], _operation(entry).get("invitation"))
        for entry in platform.journal.entries()
    ]
    assert ("expired", invited["invitation"]["id"]) in outcomes
    assert outcomes[-1] == ("refused", invited["invitation"]["id"])


def test_an_invitation_can_expire_while_redemption_waits_for_the_write_lock(
    platform: Platform, monkeypatch: pytest.MonkeyPatch
) -> None:
    invited = _invite(platform, _OWNER).json()["invitation"]
    platform.now += timedelta(hours=72, seconds=-1)
    change = platform.registry.change
    competing = Event()

    @contextmanager
    def contended_change() -> Iterator[RegistryState]:
        competing.set()
        with change() as state:
            yield state

    monkeypatch.setattr(platform.registry, "change", contended_change)
    with ThreadPoolExecutor(1) as pool:
        with change() as state:
            revision = state.revision()
            redemption = pool.submit(
                _redeem, platform, _OUTSIDER, invited["code"], email=_EMAIL, email_verified=True
            )
            assert competing.wait(5)
            platform.now += timedelta(seconds=1)
        refused = redemption.result(timeout=10)
    assert refused.status_code == 404
    assert refused.json() == {"error": "no valid invitation has this code"}
    with change() as state:
        assert state.role(_OUTSIDER, "demo") is None
        assert state.revision() == revision
    assert [entry["outcome"] for entry in platform.journal.entries()] == [
        "applied",
        "expired",
        "refused",
    ]


def test_failed_redemptions_are_limited_per_subject(platform: Platform) -> None:
    code = _invite(platform, _OWNER).json()["invitation"]["code"]
    for attempt in range(5):
        assert _redeem(platform, _OUTSIDER, f"wrong-code-{attempt:010d}").status_code == 404
    entries = len(platform.journal.entries())
    # Over the limit, even the right code is refused, and nothing is journaled.
    limited = _redeem(platform, _OUTSIDER, code)
    assert limited.status_code == 429
    assert len(platform.journal.entries()) == entries
    # Another subject has its own limit.
    assert _redeem(platform, _BOB, f"wrong-code-{0:010d}").status_code == 404
    platform.now += timedelta(minutes=15)
    assert _redeem(platform, _OUTSIDER, code, email=_EMAIL, email_verified=True).status_code == 200


def test_the_values_mode_refuses_invitations_and_offers_no_invitation_request(
    tmp_path: Path,
) -> None:
    platform = _platform(tmp_path, managed=False)
    assert _invite(platform, _OWNER).status_code == 403
    kinds = platform.client.get(
        "/v1/projects/demo/request-kinds", headers=platform.console(_ALICE)
    ).json()
    assert kinds == {"request_kinds": []}
    with platform.registry.change() as state:
        issued = platform.invitations.create(state, "demo", "researcher", _EMAIL, _OWNER)
    refused = _redeem(platform, _OUTSIDER, issued.code, email=_EMAIL, email_verified=True)
    assert refused.status_code == 403
    assert refused.json() == {"error": "the registry follows the chart values"}


# Membership generations


def test_a_member_who_left_and_joined_again_makes_an_earlier_request_stale(
    platform: Platform,
) -> None:
    request = _request(platform, platform.console(_ALICE), _REMOVE)
    before = _since(platform, _BOB)
    assert _decide(platform, _OWNER, request["request"], "deny").status_code == 200
    waiting = _request(platform, platform.console(_ALICE), _REMOVE)
    removed = platform.confirm(_REMOVE, headers=platform.console(_OWNER))
    assert removed.status_code == 200
    code = _invite(platform, _OWNER).json()["invitation"]["code"]
    assert _redeem(platform, _BOB, code, email=_EMAIL, email_verified=True).status_code == 200
    with platform.registry.change() as state:
        assert state.role(_BOB, "demo") == "researcher"
    after = _since(platform, _BOB)
    assert after != before

    stale = _decide(platform, _OWNER, waiting["request"], "approve")

    assert stale.status_code == 409
    assert stale.json()["current"] == {
        "deciding_role": "owner",
        "member_role": "researcher",
        "member_since": after,
        "requester_since": _since(platform, _ALICE),
    }
    # A new proposal about the current membership is accepted.
    console = platform.console(_ALICE)
    quote = _quote(_propose(platform, console, _REMOVE))
    assert _submit(platform, console, _REMOVE, proposal_sha256=quote).status_code == 200


@pytest.mark.parametrize("outcome", ["deny", "withdraw"])
def test_a_closed_invitation_request_keeps_no_address(platform: Platform, outcome: str) -> None:
    console = platform.console(_ALICE)
    change = {"kind": "member.invite", "project": "demo", "email": _EMAIL}
    quote = _quote(_propose(platform, console, change))
    submitted = _submit(platform, console, change, "operation-1", proposal_sha256=quote)
    assert submitted.status_code == 200
    request = submitted.json()
    # The requester in the console sees the address of their waiting request.
    assert request["change"]["email"] == _EMAIL
    if outcome == "deny":
        assert _decide(platform, _OWNER, request["request"], "deny").status_code == 200
    else:
        withdrawn = platform.client.post(
            "/v1/requests/withdrawals",
            json={"operation_id": "withdrawal-1", "target_operation_id": "operation-1"},
            headers=console,
        )
        assert withdrawn.status_code == 200
    assert _EMAIL.encode() not in _stored(platform)
    # A repeated submission still finds the request by its keyed digest.
    repeated = _submit(platform, console, change, "operation-1", proposal_sha256=quote)
    assert repeated.status_code == 200
    assert repeated.json()["change"]["email_bound"] is True


def test_email_digests_are_keyed_and_normalized() -> None:
    key, other = secrets.token_bytes(32), secrets.token_bytes(32)
    assert email_digest("Strasse@Example.invalid", key) == email_digest(
        "STRASSE@example.invalid", key
    )
    # Distinct mailboxes keep distinct digests.
    assert email_digest("stra\u00dfe@example.invalid", key) != email_digest(
        "strasse@example.invalid", key
    )
    assert email_digest("re\u0301sume@example.invalid", key) == email_digest(
        "r\u00e9sume@example.invalid", key
    )
    assert email_digest(_EMAIL, key) != email_digest(_EMAIL, other)
    assert email_digest(_EMAIL, key) != hashlib.sha256(_EMAIL.lower().encode()).hexdigest()


# Revocation and listing


def test_an_owner_lists_and_revokes_open_invitations(platform: Platform) -> None:
    bound = _invite(platform, _OWNER, email=_EMAIL).json()["invitation"]
    second = _invite(platform, _ADMIN, role="owner").json()["invitation"]
    redeemed = _invite(platform, _OWNER).json()["invitation"]
    assert (
        _redeem(
            platform, _OUTSIDER, redeemed["code"], email=_EMAIL, email_verified=True
        ).status_code
        == 200
    )

    listed = platform.client.get("/v1/projects/demo/invitations", headers=platform.console(_OWNER))

    assert listed.status_code == 200, listed.text
    assert listed.json() == {
        "invitations": [
            {
                "invitation": bound["id"],
                "role": "researcher",
                "email_bound": True,
                "inviter": _id(_OWNER),
                "created_at": platform.now.isoformat(),
                "expires_at": bound["expires_at"],
            },
            {
                "invitation": second["id"],
                "role": "owner",
                "email_bound": True,
                "inviter": _id(_ADMIN),
                "created_at": platform.now.isoformat(),
                "expires_at": second["expires_at"],
            },
        ]
    }
    for secret in (bound["code"], second["code"], _EMAIL):
        assert secret not in listed.text

    revoked = platform.confirm(
        {"kind": "invitation.revoke", "project": "demo", "invitation": bound["id"]},
        headers=platform.console(_OWNER),
    )

    assert revoked.status_code == 200, revoked.text
    entry = platform.journal.entries()[-1]
    assert entry["operation"] == {
        "kind": "invitation.revoke",
        "project": "demo",
        "invitation": bound["id"],
    }
    assert entry["outcome"] == "applied"
    assert _redeem(
        platform, _BOB, bound["code"], email=_EMAIL, email_verified=True
    ).status_code == (404)
    remaining = platform.client.get(
        "/v1/projects/demo/invitations", headers=platform.console(_ADMIN)
    ).json()["invitations"]
    assert [item["invitation"] for item in remaining] == [second["id"]]
    # A revoked, redeemed or unknown invitation is not revoked again.
    for invitation in (bound["id"], redeemed["id"], "0" * 16):
        again = platform.confirm(
            {"kind": "invitation.revoke", "project": "demo", "invitation": invitation},
            headers=platform.console(_OWNER),
        )
        assert again.status_code == 404


@pytest.mark.parametrize("caller", ["researcher", "outsider", "project token"])
def test_only_owners_and_administrators_list_invitations(platform: Platform, caller: str) -> None:
    _invite(platform, _OWNER)
    headers = {
        "researcher": platform.console(_ALICE),
        "outsider": platform.console(_OUTSIDER),
        "project token": _session(platform, _OWNER),
    }[caller]
    listed = platform.client.get("/v1/projects/demo/invitations", headers=headers)
    assert listed.status_code == 403


def test_standalone_invitation_authorization_and_listing_share_the_registry_transaction(
    platform: Platform, monkeypatch: pytest.MonkeyPatch
) -> None:
    created = _invite(platform, _OWNER)
    assert created.status_code == 200
    original = platform.registry.change
    transactions = []

    @contextmanager
    def change() -> Iterator[RegistryState]:
        with original() as state:
            transactions.append(state)
            yield state

    monkeypatch.setattr(platform.registry, "change", change)
    endpoint = "/v1/projects/demo/invitations"
    headers = platform.console(_OWNER)
    listed = platform.client.get(endpoint, headers=headers)
    assert listed.status_code == 200
    assert listed.json()["invitations"][0]["invitation"] == created.json()["invitation"]["id"]
    assert len(transactions) == 1

    with original() as state:
        state.set_role(_OWNER, "demo", "researcher")
    refused = platform.client.get(endpoint, headers=headers)
    assert refused.status_code == 403
    assert "invitations" not in refused.json()
    assert len(transactions) == 2


def test_a_requester_who_left_and_joined_again_makes_their_request_stale(
    platform: Platform,
) -> None:
    request = _request(platform, platform.console(_ALICE), _ROLE)
    with platform.registry.change() as state:
        state.remove_member(_ALICE, "demo")
    code = _invite(platform, _OWNER).json()["invitation"]["code"]
    assert _redeem(platform, _ALICE, code, email=_EMAIL, email_verified=True).status_code == 200

    stale = _decide(platform, _OWNER, request["request"], "approve")

    assert stale.status_code == 409
    assert stale.json()["current"]["requester_since"] == _since(platform, _ALICE)
    assert stale.json()["current"]["requester_since"] != request["basis"]["requester_since"]


def test_an_expired_invitation_request_keeps_no_address(platform: Platform) -> None:
    console = platform.console(_ALICE)
    change = {"kind": "member.invite", "project": "demo", "email": _EMAIL}
    _request(platform, console, change, operation_id="operation-1")
    assert _EMAIL.encode() in _stored(platform)
    platform.now += timedelta(days=7)

    observed = platform.client.get("/v1/requests/operations/operation-1", headers=console)

    assert observed.json()["status"] == "failed"
    assert observed.json()["request"]["change"]["email_bound"] is True
    assert _EMAIL.encode() not in _stored(platform)
    assert platform.journal.entries()[-1]["outcome"] == "expired"


def _assert_request_closed_without_an_invitation(
    platform: Platform, sequence: int, outcome: str
) -> None:
    with platform.registry.change() as state:
        status, change = state.connection.execute(
            "SELECT state, change FROM platform_request WHERE sequence = ?", (sequence,)
        ).fetchone()
        assert status == outcome
        assert json.loads(change) == {
            "kind": "member.invite",
            "project": "demo",
            "role": "researcher",
            "email_bound": True,
        }
        assert state.connection.execute("SELECT count(*) FROM invitation").fetchone() == (0,)
    assert _EMAIL.encode() not in _stored(platform)
    entries = [entry for entry in platform.journal.entries() if entry["request"] == sequence]
    assert [entry["outcome"] for entry in entries if entry["outcome"] != "refused"] == [outcome]
    assert _EMAIL not in json.dumps(entries)


@pytest.mark.parametrize("decision", ["approve", "deny"])
def test_deciding_an_expired_invitation_request_commits_expiry(
    platform: Platform, decision: str
) -> None:
    change = {"kind": "member.invite", "project": "demo", "email": _EMAIL}
    request = _request(platform, platform.console(_ALICE), change, operation_id="operation-1")
    assert _EMAIL.encode() in _stored(platform)
    platform.now += timedelta(days=7)

    for _ in range(2):
        refused = _decide(platform, _OWNER, request["request"], decision)
        assert refused.status_code == 409
        assert refused.json() == {"error": "the request is expired"}
        _assert_request_closed_without_an_invitation(platform, request["request"], "expired")


@pytest.mark.parametrize("outcome", ["expired", "denied"])
def test_approval_rechecks_invitation_request_after_the_first_transaction(
    platform: Platform, monkeypatch: pytest.MonkeyPatch, outcome: str
) -> None:
    change = {"kind": "member.invite", "project": "demo", "email": _EMAIL}
    request = _request(platform, platform.console(_ALICE), change, operation_id="operation-1")
    operation = platform.requests._operation

    def close_before_applying(waiting: PlatformRequest) -> Operation:
        assert waiting.state == "waiting"
        if outcome == "expired":
            platform.now += timedelta(days=7)
        else:
            closed, _ = platform.requests.decide(
                ConsoleUser(_OWNER, auth_time=int(platform.now.timestamp())),
                waiting.sequence,
                DecisionBody(decision="deny"),
            )
            assert closed.state == "denied"
        return operation(waiting)

    monkeypatch.setattr(platform.requests, "_operation", close_before_applying)

    refused = _decide(platform, _OWNER, request["request"], "approve")

    assert refused.status_code == 409
    assert refused.json() == {"error": f"the request is {outcome}"}
    _assert_request_closed_without_an_invitation(platform, request["request"], outcome)
