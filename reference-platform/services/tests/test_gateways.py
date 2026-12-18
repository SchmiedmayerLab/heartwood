# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""Hosted gateways that the control service launches, routes, stops and culls."""

from __future__ import annotations

import base64
import json
import threading
import tomllib
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from heartwood_platform.common.kubernetes import Kubernetes
from heartwood_platform.control.__main__ import GatewaySettings, SessionLimitSettings
from heartwood_platform.control.gateways import (
    GatewayPods,
    GatewayPodSettings,
    ReviewedGateway,
)
from heartwood_platform.control.idle import (
    RETRY_AFTER,
    ActivityClient,
    ActivityUnavailableError,
    GatewayCuller,
    SessionLimits,
)
from heartwood_platform.control.sessions import SessionError
from heartwood_platform.control.update_hold import UpdateHold
from httpx2 import Response
from pydantic import ValidationError
from test_control_app import _ALICE, _BOB, _NOW, GATEWAY_VALUES, SETTINGS, Platform, _id
from test_hosted import hosted_gateway

from heartwood.schemas.gateway_activity import (
    GatewayActivity,
    GatewayDrainRequest,
    GatewayDrainResult,
)

_NAMESPACE = "heartwood-sessions"
_PODS = f"/api/v1/namespaces/{_NAMESPACE}/pods"
_CLAIMS = f"/api/v1/namespaces/{_NAMESPACE}/persistentvolumeclaims"
_SERVICES = f"/api/v1/namespaces/{_NAMESPACE}/services"
_ROUTES = f"/apis/gateway.networking.k8s.io/v1/namespaces/{_NAMESPACE}/httproutes"
_POLICIES = f"/apis/gateway.networking.k8s.io/v1/namespaces/{_NAMESPACE}/backendtlspolicies"
_LIMITS = SessionLimits(
    idle_seconds=60,
    review_seconds=600,
    maximum_seconds=3600,
    drain_grace_seconds=120,
    notice_seconds=900,
)


@pytest.fixture
def platform(tmp_path: Path) -> Platform:
    return Platform(tmp_path)


def _run(platform: Platform, kind: str, subject: str = _ALICE, **fields: object) -> Response:
    return platform.confirm(
        {"kind": kind, "project": "demo", **fields},
        headers=platform.console(subject),
    )


def _launch(platform: Platform, subject: str = _ALICE) -> str:
    response = _run(platform, "session.launch", subject)
    assert response.status_code == 200, response.text
    session = response.json()["session"]
    assert isinstance(session, str)
    return session


def _objects(platform: Platform, collection: str) -> dict[str, dict[str, Any]]:
    return {
        path.rsplit("/", 1)[1]: item
        for path, item in platform.kubernetes.objects.items()
        if path.rsplit("/", 1)[0] == collection
    }


def test_a_launch_runs_the_pod_claim_service_and_route_of_the_session(platform: Platform) -> None:
    response = _run(platform, "session.launch")
    assert response.status_code == 200, response.text
    session = response.json()["session"]
    name = f"hw-gw-{session}"
    origin = f"https://{session}.sessions.example.test"
    assert response.json()["origin"] == origin

    pod = _objects(platform, _PODS)[name]
    labels = {"heartwood.platform/session": session, "heartwood.platform/role": "hosted-gateway"}
    assert pod["metadata"]["labels"] == labels
    spec = pod["spec"]
    assert spec["serviceAccountName"] == name
    assert (spec["hostname"], spec["subdomain"]) == (name, "hw-gateways")
    # The gateway has time to revoke its worker when the pod is deleted.
    assert spec["terminationGracePeriodSeconds"] == 240
    (container,) = spec["containers"]
    arguments = container["args"]
    assert arguments[arguments.index("--public-origin") + 1] == origin
    assert arguments[arguments.index("--base-path") + 1] == "/"
    assert arguments[-2:] == ["--trusted-proxy-source", "10.244.0.0/16"]
    assert [port["containerPort"] for port in container["ports"]] == [8888, 8444]
    assert spec["volumes"][0] == {
        "name": "source",
        "secret": {"secretName": name, "defaultMode": 0o400},
    }
    assert spec["volumes"][2]["persistentVolumeClaim"] == {"claimName": f"hw-home-{session}"}
    assert all(c["image"] == SETTINGS.image for c in spec["containers"] + spec["initContainers"])

    assert _objects(platform, _CLAIMS)[f"hw-home-{session}"]["spec"]["resources"] == {
        "requests": {"storage": "10Gi"}
    }
    service = _objects(platform, _SERVICES)[name]
    assert service["spec"]["selector"] == labels
    route = _objects(platform, _ROUTES)[name]["spec"]
    assert route["hostnames"] == [f"{session}.sessions.example.test"]
    assert route["parentRefs"] == [
        {
            "group": "gateway.networking.k8s.io",
            "kind": "Gateway",
            "name": "heartwood",
            "namespace": "heartwood-platform",
            "sectionName": "https",
        }
    ]
    assert route["rules"] == [
        {
            "matches": [{"path": {"type": "PathPrefix", "value": "/"}}],
            "backendRefs": [{"group": "", "kind": "Service", "name": name, "port": 8888}],
            "timeouts": {"request": "0s"},
        }
    ]
    # The data plane verifies the gateway's certificate against the platform CA.
    assert _objects(platform, _POLICIES)[name]["spec"] == {
        "targetRefs": [{"group": "", "kind": "Service", "name": name}],
        "validation": {
            "caCertificateRefs": [{"group": "", "kind": "ConfigMap", "name": "platform-ca"}],
            "hostname": f"{name}.hw-gateways.heartwood-sessions.svc",
        },
    }
    # The project client accepts the session host's callback.
    client = platform.keycloak.by_client_id("hw-proj-demo")
    assert f"{origin}/oauth_callback" in client["redirectUris"]
    # The pod mounts the Secret that the launch wrote before it.
    assert f"/api/v1/namespaces/{_NAMESPACE}/secrets/{name}" in platform.kubernetes.objects


@pytest.mark.parametrize(
    "step",
    [
        ("POST", _CLAIMS),
        ("POST", _PODS),
        ("PATCH", f"{_SERVICES}/{{name}}"),
        ("PATCH", f"{_POLICIES}/{{name}}"),
        ("PATCH", f"{_ROUTES}/{{name}}"),
    ],
)
def test_a_launch_interrupted_at_each_step_and_repeated_yields_one_of_each(
    platform: Platform, step: tuple[str, str]
) -> None:
    session = platform.registry.session(_ALICE, "demo", create=True)
    assert session is not None
    method, path = step
    failing = (method, path.format(name=f"hw-gw-{session.id}"))
    platform.kubernetes.failing.add(failing)
    with pytest.raises(httpx.HTTPStatusError):
        platform.launches.launch(_ALICE, "demo")
    platform.kubernetes.failing.discard(failing)

    assert _launch(platform) == session.id
    assert _launch(platform) == session.id
    for collection in (_PODS, _CLAIMS, _SERVICES, _ROUTES, _POLICIES):
        assert len(_objects(platform, collection)) == 1, collection


def test_a_launch_keeps_a_running_pod_and_replaces_a_finished_one(platform: Platform) -> None:
    session = _launch(platform)
    pod_path = f"{_PODS}/hw-gw-{session}"
    first = platform.kubernetes.objects[pod_path]["metadata"]["uid"]
    _launch(platform)
    assert platform.kubernetes.objects[pod_path]["metadata"]["uid"] == first

    platform.kubernetes.objects[pod_path]["status"] = {"phase": "Failed"}
    _launch(platform)
    assert platform.kubernetes.objects[pod_path]["metadata"]["uid"] != first


def _session_end(platform: Platform, session: str) -> object:
    secret = platform.kubernetes.objects[f"/api/v1/namespaces/{_NAMESPACE}/secrets/hw-gw-{session}"]
    manifest = tomllib.loads(base64.b64decode(secret["data"]["deployment.toml"]).decode())
    return manifest.get("session_end")


def test_the_manifest_ends_the_session_at_the_maximum_duration_from_the_pod_start(
    tmp_path: Path,
) -> None:
    # The project's own limits name the end; other projects keep the deployment's.
    project = SessionLimitSettings(maximum_seconds=7200, notice_seconds=600).limits()
    platform = Platform(
        tmp_path,
        hosted=hosted_gateway(),
        limits=lambda name: project if name == "demo" else SessionLimitSettings().limits(),
    )
    # A new pod starts with the launch.
    session = _launch(platform)
    from_launch = {"ends_at": "2026-11-19T14:00:00Z", "notice_seconds": 600}
    assert _session_end(platform, session) == from_launch
    pod = platform.kubernetes.objects[f"{_PODS}/hw-gw-{session}"]
    # A relaunch keeps the running pod, and with it the end from the pod's creation.
    pod["metadata"]["creationTimestamp"] = "2026-11-19T10:00:00Z"
    _launch(platform)
    assert _session_end(platform, session) == {
        "ends_at": "2026-11-19T12:00:00Z",
        "notice_seconds": 600,
    }
    # A finished pod and a stopping one are replaced, so the end counts from the launch.
    pod["status"] = {"phase": "Failed"}
    _launch(platform)
    assert _session_end(platform, session) == from_launch
    pod = platform.kubernetes.objects[f"{_PODS}/hw-gw-{session}"]
    pod["metadata"]["creationTimestamp"] = "2026-11-19T10:00:00Z"
    pod["metadata"]["deletionTimestamp"] = "2026-11-19T11:59:00Z"
    _launch(platform)
    assert _session_end(platform, session) == from_launch
    # Another project's session ends after the deployment's maximum duration.
    other = _run(platform, "session.launch", project="other")
    assert other.status_code == 200, other.text
    assert _session_end(platform, other.json()["session"]) == {
        "ends_at": "2026-11-20T00:00:00Z",
        "notice_seconds": 900,
    }


def test_stop_deletes_the_route_service_and_pod_and_keeps_the_volume(platform: Platform) -> None:
    session = _launch(platform)
    name = f"hw-gw-{session}"
    response = _run(platform, "session.stop")
    assert response.status_code == 200, response.text
    assert name not in _objects(platform, _PODS)
    assert name not in _objects(platform, _SERVICES)
    assert name not in _objects(platform, _ROUTES)
    assert name not in _objects(platform, _POLICIES)
    assert f"hw-home-{session}" in _objects(platform, _CLAIMS)
    assert f"/api/v1/namespaces/hw-s-{session}" in platform.kubernetes.objects
    deleted = [path for path, _ in platform.kubernetes.deletions]
    # The UID-conditional pod deletion succeeds before cleanup of shared names.
    assert deleted.index(f"{_PODS}/{name}") < deleted.index(f"{_ROUTES}/{name}")
    # The next launch starts the gateway again on the same volume.
    assert _launch(platform) == session
    assert name in _objects(platform, _PODS)


@pytest.mark.parametrize("kind", ["session.stop", "session.delete"])
def test_browser_confirmation_refuses_the_gateway_relaunched_by_cli(
    platform: Platform, kind: str
) -> None:
    session = _launch(platform)
    browser = platform.console(_ALICE)
    cli = {**browser, "x-heartwood-interface": "cli"}

    def offer(headers: dict[str, str], action: str) -> dict[str, Any]:
        document = platform.client.get("/v1/projects", headers=headers).json()
        project = next(item for item in document["projects"] if item["project_id"] == "demo")
        reviewed = next(
            item for item in project["operations"] if item["operation"]["kind"] == action
        )
        return {key: reviewed[key] for key in ("operation", "proposal_sha256")}

    stale = offer(browser, kind)
    pod = f"{_PODS}/hw-gw-{session}"
    old_uid = platform.kubernetes.objects[pod]["metadata"]["uid"]
    for action in ("session.stop", "session.launch"):
        applied = platform.client.post("/v1/operations", headers=cli, json=offer(cli, action))
        assert applied.status_code == 200
    new_uid = platform.kubernetes.objects[pod]["metadata"]["uid"]
    assert old_uid != new_uid
    deletions = list(platform.kubernetes.deletions)
    refused = platform.client.post("/v1/operations", headers=browser, json=stale)
    assert refused.status_code == 409
    assert platform.kubernetes.objects[pod]["metadata"]["uid"] == new_uid
    assert platform.kubernetes.deletions == deletions
    assert offer(browser, kind)["proposal_sha256"] != stale["proposal_sha256"]


def test_a_launch_reviewed_while_stopped_expires_when_the_gateway_restarts(
    platform: Platform,
) -> None:
    session = _launch(platform)
    assert _run(platform, "session.stop").status_code == 200
    headers = platform.console(_ALICE)
    change = {"kind": "session.launch", "project": "demo"}
    review = platform.client.post("/v1/operations/proposals", headers=headers, json=change).json()
    assert _launch(platform) == session
    refused = platform.client.post(
        "/v1/operations",
        headers=headers,
        json={"operation": change, "proposal_sha256": review["proposal_sha256"]},
    )
    assert refused.status_code == 409


@pytest.mark.parametrize("administration", [False, True], ids=["project", "administrator"])
@pytest.mark.parametrize("initial", ["terminating", "absent", "active"])
def test_delete_offer_refuses_a_changed_gateway(
    platform: Platform, administration: bool, initial: str
) -> None:
    session = _launch(platform)
    name = f"hw-gw-{session}"
    path = f"{_PODS}/{name}"
    pod = platform.kubernetes.objects[path]
    if initial == "terminating":
        pod["metadata"]["deletionTimestamp"] = _NOW.isoformat()
    if initial == "absent":
        del platform.kubernetes.objects[path]
    if administration:
        platform.registry.set_administrators([_BOB])
    headers = platform.console(_BOB if administration else _ALICE)

    def offer() -> dict[str, Any]:
        endpoint = "/v1/administration" if administration else "/v1/projects"
        response = platform.client.get(endpoint, headers=headers)
        assert response.status_code == 200
        project = next(p for p in response.json()["projects"] if p["project_id"] == "demo")
        if administration:
            member = next(m for m in project["members"] if m["researcher"] == _id(_ALICE))
            offers = member["offers"]
        else:
            offers = project["operations"]
        delete = next(o for o in offers if o["operation"]["kind"] == "session.delete")
        return {key: delete[key] for key in ("operation", "proposal_sha256")}

    stale = offer()
    if initial != "active":
        pod["metadata"]["uid"] = "replacement"
    pod["metadata"]["deletionTimestamp"] = _NOW.isoformat()
    platform.kubernetes.objects[path] = pod
    deletions = list(platform.kubernetes.deletions)
    refused = platform.client.post("/v1/operations", headers=headers, json=stale)
    assert refused.status_code == 409
    assert platform.kubernetes.deletions == deletions
    assert _objects(platform, _PODS)[name] == pod
    assert name in _objects(platform, _ROUTES)
    assert name in _objects(platform, _SERVICES)
    assert f"hw-home-{session}" in _objects(platform, _CLAIMS)
    fresh = offer()
    assert fresh["proposal_sha256"] != stale["proposal_sha256"]
    assert platform.client.post("/v1/operations", headers=headers, json=fresh).status_code == 200


def test_delete_reviewed_without_a_pod_refuses_one_appearing_at_cleanup(
    platform: Platform, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = _launch(platform)
    path = f"{_PODS}/hw-gw-{session}"
    pod = platform.kubernetes.objects.pop(path)
    remove = GatewayPods.remove

    def appeared(
        gateways: GatewayPods, session: str, *, reviewed: ReviewedGateway | None = None
    ) -> None:
        pod["metadata"]["uid"] = "new-uid"
        pod["metadata"]["deletionTimestamp"] = _NOW.isoformat()
        platform.kubernetes.objects[path] = pod
        remove(gateways, session, reviewed=reviewed)

    monkeypatch.setattr(GatewayPods, "remove", appeared)
    resources = set(platform.kubernetes.objects)
    deletions = list(platform.kubernetes.deletions)
    response = _run(platform, "session.delete")
    assert response.status_code == 409
    assert set(platform.kubernetes.objects) == resources | {path}
    assert platform.kubernetes.deletions == deletions
    assert platform.kubernetes.objects[path]["metadata"]["uid"] == "new-uid"


@pytest.mark.parametrize("kind", ["session.stop", "session.delete"])
def test_precondition_refuses_a_pod_replaced_at_deletion(
    platform: Platform, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    session = _launch(platform)
    pod = f"{_PODS}/hw-gw-{session}"
    if kind == "session.delete":
        platform.kubernetes.objects[pod]["metadata"]["deletionTimestamp"] = _NOW.isoformat()
    delete = Kubernetes.delete_pod_if_uid

    def replaced(kube: Kubernetes, name: str, namespace: str, uid: str) -> bool:
        platform.kubernetes.objects[pod]["metadata"]["uid"] = "new-uid"
        return delete(kube, name, namespace, uid)

    monkeypatch.setattr(Kubernetes, "delete_pod_if_uid", replaced)
    resources = set(platform.kubernetes.objects)
    response = _run(platform, kind)
    assert response.status_code == 409
    assert set(platform.kubernetes.objects) == resources
    assert platform.kubernetes.objects[pod]["metadata"]["uid"] == "new-uid"
    accepted, refused = platform.journal.entries()[-2:]
    assert accepted["outcome"] == "accepted"
    assert refused["outcome"] == "refused"
    assert refused["decision"] == accepted["sequence"]


def test_delete_removes_the_volume_claim_too(platform: Platform) -> None:
    session = _launch(platform)
    response = _run(platform, "session.delete")
    assert response.status_code == 200, response.text
    for collection in (_PODS, _CLAIMS, _SERVICES, _ROUTES, _POLICIES):
        assert _objects(platform, collection) == {}, collection
    assert platform.registry.session(_ALICE, "demo") is None
    assert f"/api/v1/namespaces/hw-s-{session}" not in platform.kubernetes.objects


def test_a_restart_restores_routes_without_restarting_running_pods(platform: Platform) -> None:
    session = _launch(platform)
    name = f"hw-gw-{session}"
    uid = platform.kubernetes.objects[f"{_PODS}/{name}"]["metadata"]["uid"]
    del platform.kubernetes.objects[f"{_ROUTES}/{name}"]
    # A pod and claim whose session the registry lost, such as after a database restore.
    pods = GatewayPods(Kubernetes(platform.kubernetes.client()), SETTINGS)
    orphan = pods.pod("0123456789abcdef")
    orphan["metadata"] |= {"creationTimestamp": "2026-11-19T11:00:00Z", "uid": "uid-orphan"}
    platform.kubernetes.objects[f"{_PODS}/hw-gw-0123456789abcdef"] = orphan
    platform.kubernetes.objects[f"{_CLAIMS}/hw-home-0123456789abcdef"] = pods.claim(
        "0123456789abcdef"
    )

    platform.launches.reconcile_gateways()

    assert platform.kubernetes.objects[f"{_PODS}/{name}"]["metadata"]["uid"] == uid
    assert name in _objects(platform, _ROUTES)
    assert set(_objects(platform, _PODS)) == {name}
    # The claim holds research data and stays for the operator.
    assert "hw-home-0123456789abcdef" in _objects(platform, _CLAIMS)
    assert f"{_PODS}/{name}" not in [path for path, _ in platform.kubernetes.deletions]


class FakeActivity:
    """Activity reports and drain answers of the gateways, by session."""

    def __init__(self) -> None:
        self.reports: dict[str, GatewayActivity | None] = {}
        self.drained: dict[str, bool | None] = {}
        self.drains: list[tuple[str, GatewayDrainRequest]] = []

    def activity(self, session: str) -> GatewayActivity:
        report = self.reports.get(session)
        if report is None:
            raise ActivityUnavailableError("unreachable")
        return report

    def drain(self, session: str, request: GatewayDrainRequest) -> GatewayDrainResult:
        self.drains.append((session, request))
        drained = self.drained.get(session, True)
        if drained is None:
            raise ActivityUnavailableError("unreachable")
        return GatewayDrainResult(
            status="drained" if drained else "busy",
            reasons=() if drained else ("agent-turn",),
            reopens_at=_NOW + timedelta(minutes=2) if drained else None,
        )


def _report(**counts: Any) -> GatewayActivity:  # noqa: ANN401
    values: dict[str, Any] = {
        "observed_at": _NOW,
        "admission": "open",
        "last_command_at": None,
        "commands": 0,
        "running_turns": 0,
        "open_reviews": 0,
        "oldest_review_age_seconds": None,
        "outside_operations": {"submitting": 0, "unknown": 0},
        "model_transfers": 0,
        "client_connections": 0,
        "idle_seconds": 0,
    } | counts
    return GatewayActivity.model_validate(values)


class Culling:
    def __init__(self, platform: Platform) -> None:
        self.platform = platform
        self.activity = FakeActivity()
        self.now = _NOW
        gateways = GatewayPods(Kubernetes(platform.kubernetes.client()), SETTINGS)
        self.culler = GatewayCuller(
            gateways,
            self.activity,  # type: ignore[arg-type]
            platform.registry.sessions,
            lambda _project: _LIMITS,
            platform.operations,
            clock=lambda: self.now,
            update_drain=UpdateHold(
                Kubernetes(platform.kubernetes.client()),
                "heartwood-platform",
                clock=lambda: self.now,
            ).draining,
        )

    def running(self) -> set[str]:
        return {name.removeprefix("hw-gw-") for name in _objects(self.platform, _PODS)}


@pytest.fixture
def culling(platform: Platform) -> Culling:
    return Culling(platform)


def test_an_idle_gateway_is_drained_and_stopped_with_the_platform_as_actor(
    culling: Culling,
) -> None:
    platform = culling.platform
    session = _launch(platform)
    culling.activity.reports[session] = _report(idle_seconds=59)
    assert culling.culler.sweep() == []
    assert culling.activity.drains == []

    culling.activity.reports[session] = _report(idle_seconds=60)
    assert culling.culler.sweep() == [(session, "idle")]
    assert culling.activity.drains[0][1].idle_limit_seconds == 60
    assert culling.activity.drains[0][1].review_limit_seconds == 600
    assert culling.running() == set()
    # The volume, the namespace and the sandbox gateway stay.
    assert f"hw-home-{session}" in _objects(platform, _CLAIMS)
    assert f"/apis/apps/v1/namespaces/hw-s-{session}/statefulsets/openshell" in (
        platform.kubernetes.objects
    )
    accepted, applied = platform.journal.entries()[-2:]
    for entry in (accepted, applied):
        assert entry["actor"] == "platform"
        assert entry["channel"] == "platform"
        assert entry["reason"] == "idle"
        assert entry["operation"] == {
            "kind": "session.stop",
            "project": "demo",
            "researcher": _id(_ALICE),
        }
    assert (accepted["outcome"], applied["outcome"]) == ("accepted", "applied")
    assert applied["decision"] == accepted["sequence"]


def test_a_busy_answer_defers_the_stop(culling: Culling) -> None:
    session = _launch(culling.platform)
    culling.activity.reports[session] = _report(idle_seconds=600)
    culling.activity.drained[session] = False
    assert culling.culler.sweep() == []
    assert culling.running() == {session}


def test_a_long_agent_turn_without_browser_traffic_is_not_stopped(culling: Culling) -> None:
    session = _launch(culling.platform)
    culling.activity.reports[session] = _report(running_turns=1)
    # Sweeps across several idle limits, within the maximum duration.
    for minute in range(0, 50, 5):
        culling.now = _NOW + timedelta(minutes=minute)
        assert culling.culler.sweep() == []
    assert culling.activity.drains == []
    assert culling.running() == {session}


def test_reviews_beyond_the_review_limit_alone_drain_and_stop_the_gateway(
    culling: Culling,
) -> None:
    session = _launch(culling.platform)
    culling.activity.reports[session] = _report(open_reviews=1, oldest_review_age_seconds=599)
    assert culling.culler.sweep() == []
    culling.activity.reports[session] = _report(
        open_reviews=1, oldest_review_age_seconds=600, running_turns=1
    )
    assert culling.culler.sweep() == []
    assert culling.activity.drains == []

    culling.activity.reports[session] = _report(open_reviews=1, oldest_review_age_seconds=600)
    culling.activity.drained[session] = False
    assert culling.culler.sweep() == []
    culling.activity.drained[session] = True
    assert culling.culler.sweep() == [(session, "review-limit")]
    assert all(request.review_limit_seconds == 600 for _, request in culling.activity.drains)
    assert culling.running() == set()


def test_an_unknown_activity_stops_nothing_before_the_maximum_duration(culling: Culling) -> None:
    session = _launch(culling.platform)
    assert culling.culler.sweep() == []
    assert culling.running() == {session}


def test_the_maximum_duration_stops_a_busy_gateway_after_the_drain_grace(
    culling: Culling,
) -> None:
    session = _launch(culling.platform)
    created = datetime(2026, 11, 19, 12, 0, tzinfo=UTC)
    culling.activity.reports[session] = _report(running_turns=1)
    culling.activity.drained[session] = False
    culling.now = created + timedelta(seconds=3599)
    assert culling.culler.sweep() == []
    assert culling.activity.drains == []

    culling.now = created + timedelta(seconds=3600)
    assert culling.culler.sweep() == []
    assert culling.activity.drains[-1][1].review_limit_seconds == 0
    # After the grace, neither a busy answer nor an unreachable listener keeps it.
    culling.activity.drained[session] = None
    culling.now = created + timedelta(seconds=3720)
    assert culling.culler.sweep() == [(session, "maximum-duration")]
    assert culling.running() == set()
    assert culling.platform.journal.entries()[-1]["reason"] == "maximum-duration"


def test_the_maximum_duration_stops_a_drained_gateway_at_once(culling: Culling) -> None:
    session = _launch(culling.platform)
    culling.now = datetime(2026, 11, 19, 13, 0, tzinfo=UTC)
    assert culling.culler.sweep() == [(session, "maximum-duration")]


def test_each_gateway_is_culled_on_its_own_report(culling: Culling) -> None:
    platform = culling.platform
    alice, bob = _launch(platform, _ALICE), _launch(platform, _BOB)
    culling.activity.reports[alice] = _report(idle_seconds=60)
    culling.activity.reports[bob] = _report(client_connections=1)
    assert culling.culler.sweep() == [(alice, "idle")]
    assert culling.running() == {bob}


_HOLD = "/api/v1/namespaces/heartwood-platform/configmaps/heartwood-update-hold"


def _hold(
    platform: Platform,
    expires_at: object = "2026-11-19T13:00:00+00:00",
    drain: str | None = "true",
) -> None:
    """Create the update hold of a deployment that runs at the tests' time."""
    data: dict[str, object] = {} if expires_at is None else {"expires_at": expires_at}
    if drain is not None:
        data["drain"] = drain
    platform.kubernetes.objects[_HOLD] = {
        "kind": "ConfigMap",
        "metadata": {"name": "heartwood-update-hold", "namespace": "heartwood-platform"},
        "data": data,
    }


def _start(platform: Platform, session: str) -> None:
    """Report the gateway container of a session's pod as running."""
    pod = platform.kubernetes.objects[f"{_PODS}/hw-gw-{session}"]
    pod["status"] = {"containerStatuses": [{"name": "gateway", "state": {"running": {}}}]}


def test_an_update_hold_stops_each_gateway_that_drains_for_the_update(culling: Culling) -> None:
    platform = culling.platform
    idle, busy = _launch(platform), _launch(platform, _BOB)
    for session in (idle, busy):
        _start(platform, session)
        # Recent activity and an open event stream keep neither gateway for an update.
        culling.activity.reports[session] = _report(client_connections=1)
    culling.activity.drained[busy] = False
    _hold(platform)

    assert culling.culler.sweep() == [(idle, "update")]
    assert culling.running() == {busy}
    update = [request for session, request in culling.activity.drains if session == idle]
    assert [(request.purpose, request.idle_limit_seconds) for request in update] == [
        ("update", None)
    ]
    # The volume stays for the next launch, and the journal names the rule.
    assert f"hw-home-{idle}" in _objects(platform, _CLAIMS)
    accepted, applied = platform.journal.entries()[-2:]
    for entry in (accepted, applied):
        assert (entry["actor"], entry["channel"], entry["reason"]) == (
            "platform",
            "platform",
            "update",
        )
    assert applied["outcome"] == "applied"

    # The busy gateway stops once its work ended.
    culling.activity.drained[busy] = True
    assert culling.culler.sweep() == [(busy, "update")]


def test_an_update_hold_stops_a_gateway_whose_container_never_started(culling: Culling) -> None:
    session = _launch(culling.platform)
    _hold(culling.platform)
    assert culling.culler.sweep() == [(session, "update")]
    assert culling.activity.drains == []


def test_a_gateway_that_does_not_answer_is_kept_through_an_update(culling: Culling) -> None:
    session = _launch(culling.platform)
    _start(culling.platform, session)
    culling.activity.drained[session] = None
    _hold(culling.platform)
    assert culling.culler.sweep() == []
    assert culling.running() == {session}


def test_a_gateway_that_work_keeps_through_an_update_still_ends_at_its_maximum(
    culling: Culling,
) -> None:
    session = _launch(culling.platform)
    _start(culling.platform, session)
    culling.activity.drained[session] = False
    _hold(culling.platform, "2026-11-20T12:00:00+00:00")
    culling.now = _NOW + timedelta(seconds=3600 + 120)
    assert culling.culler.sweep() == [(session, "maximum-duration")]


def test_without_a_hold_or_after_its_expiry_gateways_follow_their_limits_alone(
    culling: Culling,
) -> None:
    session = _launch(culling.platform)
    _start(culling.platform, session)
    culling.activity.reports[session] = _report(client_connections=1)
    assert culling.culler.sweep() == []
    _hold(culling.platform, "2026-11-19T12:00:00+00:00")
    assert culling.culler.sweep() == []
    assert culling.activity.drains == []
    assert culling.running() == {session}


def test_a_hold_without_its_drain_refuses_launches_and_stops_no_gateway(
    culling: Culling,
) -> None:
    platform = culling.platform
    session = _launch(platform)
    _start(platform, session)
    _hold(platform, drain="false")
    assert culling.culler.sweep() == []
    assert culling.activity.drains == []
    assert culling.running() == {session}
    response = _run(platform, "session.launch", subject=_BOB)
    assert response.status_code == 503
    # The deployment switches the drain on before it changes the release.
    _hold(platform)
    assert culling.culler.sweep() == [(session, "update")]


@pytest.mark.parametrize("drain", [None, "", "False", "no"])
def test_a_drain_other_than_false_counts_as_on(culling: Culling, drain: str | None) -> None:
    session = _launch(culling.platform)
    _hold(culling.platform, drain=drain)
    assert culling.culler.sweep() == [(session, "update")]


@pytest.mark.parametrize("expires_at", [None, "soon", "2026-11-19T13:00:00", 5])
def test_a_hold_without_a_readable_expiry_stays_in_force(
    culling: Culling, expires_at: object
) -> None:
    session = _launch(culling.platform)
    _hold(culling.platform, expires_at)
    assert culling.culler.sweep() == [(session, "update")]


def test_a_launch_during_an_update_is_refused_and_journaled(platform: Platform) -> None:
    _hold(platform)
    response = _run(platform, "session.launch")
    assert response.status_code == 503
    assert response.json()["error"] == (
        "the platform is being updated; launch the session again in a few minutes"
    )
    assert _objects(platform, _PODS) == {}
    assert platform.registry.session(_ALICE, "demo") is None
    accepted, refused = platform.journal.entries()[-2:]
    assert (accepted["outcome"], refused["outcome"]) == ("accepted", "refused")
    assert refused["reason"] == response.json()["error"]

    # The launch succeeds on the same volume once the deployment released the hold.
    del platform.kubernetes.objects[_HOLD]
    assert _run(platform, "session.launch").status_code == 200


def test_a_hold_taken_while_a_launch_prepares_its_session_leaves_no_gateway(
    platform: Platform, monkeypatch: pytest.MonkeyPatch
) -> None:
    prepare = platform.launches._prepare

    def held_meanwhile(*arguments: Any, **options: Any) -> Any:  # noqa: ANN401
        launch = prepare(*arguments, **options)
        # A deployment takes the hold while the session's namespace is provisioned.
        _hold(platform)
        return launch

    monkeypatch.setattr(platform.launches, "_prepare", held_meanwhile)
    response = _run(platform, "session.launch")
    assert response.status_code == 503
    assert "the platform is being updated" in response.json()["error"]
    # The launch stopped the gateway that it had created: no pod, Service or route is
    # left, and the volume stays.
    for collection in (_PODS, _SERVICES, _ROUTES, _POLICIES):
        assert _objects(platform, collection) == {}, collection
    assert len(_objects(platform, _CLAIMS)) == 1
    # The session is as after a stop, and launches once the hold is gone.
    assert platform.registry.session(_ALICE, "demo") is not None
    monkeypatch.undo()
    del platform.kubernetes.objects[_HOLD]
    assert _run(platform, "session.launch").status_code == 200
    assert len(_objects(platform, _PODS)) == 1


def test_a_launch_of_a_running_session_during_a_hold_keeps_its_gateway(
    platform: Platform, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = _launch(platform)
    uid = platform.kubernetes.objects[f"{_PODS}/hw-gw-{session}"]["metadata"]["uid"]
    prepare = platform.launches._prepare

    def held_meanwhile(*arguments: Any, **options: Any) -> Any:  # noqa: ANN401
        launch = prepare(*arguments, **options)
        _hold(platform)
        return launch

    monkeypatch.setattr(platform.launches, "_prepare", held_meanwhile)
    # The pod was there before the hold, so the deployment's drain decides about it.
    assert _run(platform, "session.launch").status_code == 200
    assert platform.kubernetes.objects[f"{_PODS}/hw-gw-{session}"]["metadata"]["uid"] == uid


def test_a_gateway_that_started_since_the_listing_is_asked_to_drain(
    culling: Culling, monkeypatch: pytest.MonkeyPatch
) -> None:
    platform = culling.platform
    session = _launch(platform)
    _hold(platform)
    listed = culling.culler._gateways.gateways

    def started_meanwhile(**options: Any) -> Any:  # noqa: ANN401
        gateways = listed(**options)
        # The container starts after the sweep listed its pod as waiting.
        _start(platform, session)
        return gateways

    monkeypatch.setattr(culling.culler._gateways, "gateways", started_meanwhile)
    culling.activity.drained[session] = False
    assert culling.culler.sweep() == []
    assert [request.purpose for _, request in culling.activity.drains] == ["update"]
    assert culling.running() == {session}


def test_a_session_stopped_for_an_update_launches_again_on_its_volume(culling: Culling) -> None:
    platform = culling.platform
    session = _launch(platform)
    _hold(platform)
    assert culling.culler.sweep() == [(session, "update")]
    del platform.kubernetes.objects[_HOLD]
    assert _launch(platform) == session
    assert set(_objects(platform, _CLAIMS)) == {f"hw-home-{session}"}
    assert culling.running() == {session}


def test_a_hold_that_cannot_be_read_fails_the_launch_and_the_sweep(culling: Culling) -> None:
    platform = culling.platform
    session = _launch(platform)
    platform.kubernetes.failing.add(("GET", _HOLD))
    assert _run(platform, "session.launch", _BOB).status_code == 502
    assert platform.registry.session(_BOB, "demo") is None
    with pytest.raises(httpx.HTTPStatusError):
        culling.culler.sweep()
    assert culling.running() == {session}


def test_a_gateway_pod_without_a_session_is_stopped(culling: Culling) -> None:
    session = _launch(culling.platform)
    culling.platform.registry.delete_session(_ALICE, "demo")
    assert culling.culler.sweep() == []
    assert session not in culling.running()


def test_the_activity_client_calls_the_listener_of_the_session(platform: Platform) -> None:
    del platform
    requests: list[httpx.Request] = []
    report = _report(idle_seconds=5).model_dump_json()

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == "/platform/activity":
            return httpx.Response(200, content=report)
        body = json.loads(request.content)
        assert body == {
            "schema_version": "heartwood.gateway-drain-request.v1",
            "purpose": "idle",
            "idle_limit_seconds": 60,
            "review_limit_seconds": None,
        }
        return httpx.Response(
            200,
            json={"schema_version": "heartwood.gateway-drain.v1", "status": "busy"}
            | {"reasons": ["recent-activity"], "reopens_at": None},
        )

    gateways = GatewayPods(Kubernetes(httpx.Client()), SETTINGS)
    client = ActivityClient(httpx.Client(transport=httpx.MockTransport(handle)), gateways.pod_host)
    assert client.activity("abc").idle_seconds == 5
    request = GatewayDrainRequest(
        schema_version="heartwood.gateway-drain-request.v1",
        purpose="idle",
        idle_limit_seconds=60,
    )
    assert client.drain("abc", request).status == "busy"
    assert [str(request.url) for request in requests] == [
        "https://hw-gw-abc.hw-gateways.heartwood-sessions.svc:8444/platform/activity",
        "https://hw-gw-abc.hw-gateways.heartwood-sessions.svc:8444/platform/drain",
    ]


@pytest.mark.parametrize(
    "response",
    [httpx.Response(500), httpx.Response(200, json={"schema_version": "other"})],
)
def test_an_unusable_activity_answer_is_unavailable(response: httpx.Response) -> None:
    client = ActivityClient(
        httpx.Client(transport=httpx.MockTransport(lambda _: response)), lambda _: "gateway"
    )
    with pytest.raises(ActivityUnavailableError):
        client.activity("abc")


def test_gateway_settings_name_the_session_in_the_origin_host() -> None:
    values = dict(GATEWAY_VALUES)
    assert GatewaySettings.model_validate(values).limits.idle_seconds == 3600
    GatewaySettings.model_validate(
        values | {"origin_template": "https://{session}.sessions.example.test:8443"}
    )
    for origin in (
        "https://sessions.example.test",
        "https://x.test/{session}",
        "https://{session}.Sessions.example.test",
        "https://{session}.*.example.test",
        "https://user@{session}.sessions.example.test",
    ):
        with pytest.raises(ValidationError):
            GatewaySettings.model_validate(values | {"origin_template": origin})


def test_a_gateway_replaced_during_a_sweep_is_not_stopped(
    culling: Culling, monkeypatch: pytest.MonkeyPatch
) -> None:
    platform = culling.platform
    session = _launch(platform)
    culling.activity.reports[session] = _report(idle_seconds=600)
    pods = GatewayPods(Kubernetes(platform.kubernetes.client()), SETTINGS)
    judged = pods.running()

    # The researcher stops and launches again after the culler listed the pod.
    _run(platform, "session.stop")
    _launch(platform)
    monkeypatch.setattr(GatewayPods, "gateways", lambda _self: judged)
    assert culling.culler.sweep() == []
    assert culling.running() == {session}
    # The replacement receives no drain, and no stop is journaled.
    assert culling.activity.drains == []
    assert all(entry["actor"] != "platform" for entry in platform.journal.entries())


def test_a_stop_of_a_replaced_gateway_is_refused(platform: Platform) -> None:
    session = _launch(platform)
    assert not platform.operations.platform_stop(_ALICE, "demo", "idle", "uid-of-another-pod")
    assert f"hw-gw-{session}" in _objects(platform, _PODS)
    entry = platform.journal.entries()[-1]
    assert (entry["actor"], entry["outcome"]) == ("platform", "refused")
    assert entry["reason"] == "the gateway was stopped or replaced"


def test_a_failing_gateway_leaves_the_others_to_the_sweep(culling: Culling) -> None:
    platform = culling.platform
    alice, bob = _launch(platform, _ALICE), _launch(platform, _BOB)
    for session in (alice, bob):
        culling.activity.reports[session] = _report(idle_seconds=600)
    # Alice's stop fails at the Kubernetes API; Bob's gateway is still stopped.
    platform.kubernetes.failing.add(("DELETE", f"{_ROUTES}/hw-gw-{alice}"))
    assert culling.culler.sweep() == [(bob, "idle")]
    outcomes = [entry["outcome"] for entry in platform.journal.entries()[-4:]]
    assert outcomes == ["accepted", "failed", "accepted", "applied"]
    assert culling.running() == {alice}
    platform.kubernetes.failing.clear()
    # A failed stop is tried again after a while, so it journals at that rate.
    assert culling.culler.sweep() == []
    culling.now += RETRY_AFTER
    assert culling.culler.sweep() == [(alice, "idle")]


def test_a_launch_replaces_a_pod_that_is_being_deleted(platform: Platform) -> None:
    session = _launch(platform)
    pod_path = f"{_PODS}/hw-gw-{session}"
    first = platform.kubernetes.objects[pod_path]["metadata"]["uid"]
    platform.kubernetes.objects[pod_path]["metadata"]["deletionTimestamp"] = "2026-11-19T12:01:00Z"
    gateways = GatewayPods(Kubernetes(platform.kubernetes.client()), SETTINGS)
    # A pod that is being deleted no longer counts as running.
    assert gateways.running() == []
    _launch(platform)
    assert platform.kubernetes.objects[pod_path]["metadata"]["uid"] != first


def test_session_limits_stop_gateways_before_their_certificates_expire() -> None:
    SessionLimitSettings(maximum_seconds=27 * 86_400, drain_grace_seconds=0)
    with pytest.raises(ValidationError):
        SessionLimitSettings(maximum_seconds=27 * 86_400, drain_grace_seconds=1)


def test_the_end_notice_is_shorter_than_the_maximum_duration() -> None:
    SessionLimitSettings(maximum_seconds=901, notice_seconds=900)
    with pytest.raises(ValidationError, match="notice time"):
        SessionLimitSettings(maximum_seconds=600)


@pytest.mark.parametrize(
    "template",
    [
        "https://{session}.{x}.test",
        "https://{session}.{session.x}.test",
        "https://{session!r}.test",
        "https://{session[0]}.test",
        "https://{session:>20}.test",
    ],
)
def test_an_origin_template_with_another_field_is_refused(template: str) -> None:
    with pytest.raises(ValueError, match="other than session"):
        GatewayPods(
            Kubernetes(httpx.Client()),
            GatewayPodSettings(**{**SETTINGS.__dict__, "origin_template": template}),
        )


class FakeTime:
    """A monotonic clock that only the injected sleep advances."""

    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps = 0

    def sleep(self, seconds: float) -> None:
        self.sleeps += 1
        self.now += seconds


def _timed(platform: Platform, time: FakeTime, timeout: float = 120.0) -> GatewayPods:
    settings = GatewayPodSettings(**{**SETTINGS.__dict__, "removal_timeout_seconds": timeout})
    return GatewayPods(
        Kubernetes(platform.kubernetes.client()), settings, sleep=time.sleep, clock=lambda: time.now
    )


def test_a_launch_waits_while_the_previous_pod_stops(platform: Platform) -> None:
    session = _launch(platform)
    pod_path = f"{_PODS}/hw-gw-{session}"
    first = platform.kubernetes.objects[pod_path]["metadata"]["uid"]
    platform.kubernetes.objects[pod_path]["status"] = {"phase": "Succeeded"}
    platform.kubernetes.terminating[pod_path] = 3
    time = FakeTime()
    _timed(platform, time).start(session)
    # Three deletions find it stopping, a fourth removes it, and a fifth confirms absence.
    assert time.sleeps == 4
    assert platform.kubernetes.objects[pod_path]["metadata"]["uid"] != first


def test_a_launch_fails_when_the_previous_pod_does_not_stop_in_time(platform: Platform) -> None:
    session = _launch(platform)
    pod_path = f"{_PODS}/hw-gw-{session}"
    platform.kubernetes.objects[pod_path]["status"] = {"phase": "Failed"}
    platform.kubernetes.terminating[pod_path] = 1000
    time = FakeTime()
    with pytest.raises(SessionError, match="still stopping"):
        _timed(platform, time, timeout=10.0).start(session)
    assert time.now >= 10.0
    assert time.sleeps == 10


def test_a_platform_stop_of_a_terminating_pod_is_refused(platform: Platform) -> None:
    session = _launch(platform)
    pod_path = f"{_PODS}/hw-gw-{session}"
    uid = platform.kubernetes.objects[pod_path]["metadata"]["uid"]
    platform.kubernetes.objects[pod_path]["metadata"]["deletionTimestamp"] = "2026-11-19T12:01:00Z"
    assert not platform.operations.platform_stop(_ALICE, "demo", "idle", uid)
    assert platform.journal.entries()[-1]["outcome"] == "refused"


def test_a_failed_pod_is_stopped_as_a_platform_stop(culling: Culling) -> None:
    platform = culling.platform
    session = _launch(platform)
    platform.kubernetes.objects[f"{_PODS}/hw-gw-{session}"]["status"] = {"phase": "Failed"}
    pods = GatewayPods(Kubernetes(platform.kubernetes.client()), SETTINGS)
    assert pods.running() == []
    assert culling.culler.sweep() == [(session, "pod-failed")]
    assert culling.activity.drains == []
    assert _objects(platform, _PODS) == {}
    assert _objects(platform, _ROUTES) == {}
    assert f"hw-home-{session}" in _objects(platform, _CLAIMS)
    entry = platform.journal.entries()[-1]
    assert (entry["actor"], entry["reason"], entry["outcome"]) == (
        "platform",
        "pod-failed",
        "applied",
    )
    # The journal names the session of a platform stop.
    assert entry["session"] == session


def test_an_orphan_gateway_stops_and_keeps_its_claim(culling: Culling) -> None:
    platform = culling.platform
    session = _launch(platform)
    # The registry lost the session, for example after its database was restored.
    platform.registry.delete_session(_ALICE, "demo")
    assert culling.culler.sweep() == []
    assert culling.running() == set()
    assert f"hw-home-{session}" in _objects(platform, _CLAIMS)
    assert all(entry["actor"] != "platform" for entry in platform.journal.entries())


def test_a_launch_counts_as_activity(platform: Platform) -> None:
    session = _launch(platform)
    culling = Culling(platform)
    culling.culler = GatewayCuller(
        GatewayPods(Kubernetes(platform.kubernetes.client()), SETTINGS),
        culling.activity,  # type: ignore[arg-type]
        platform.registry.sessions,
        lambda _project: _LIMITS,
        platform.operations,
        clock=lambda: culling.now,
        launched=lambda _session: _NOW,
    )
    culling.activity.reports[session] = _report(idle_seconds=600)
    culling.now = _NOW + timedelta(seconds=59)
    assert culling.culler.sweep() == []
    culling.now = _NOW + timedelta(seconds=60)
    assert culling.culler.sweep() == [(session, "idle")]


def test_the_launch_service_records_each_launch(platform: Platform) -> None:
    session = _launch(platform)
    assert platform.launches.launched_at(session) == _NOW
    assert platform.launches.launched_at("0123456789abcdef") is None


def test_the_culler_sweeps_until_it_is_stopped(
    culling: Culling, monkeypatch: pytest.MonkeyPatch
) -> None:
    stopped = threading.Event()
    sweeps: list[int] = []

    def sweep() -> list[tuple[str, str]]:
        sweeps.append(1)
        if len(sweeps) == 2:
            raise RuntimeError("the Kubernetes API failed")
        if len(sweeps) == 3:
            stopped.set()
        return []

    monkeypatch.setattr(culling.culler, "sweep", sweep)
    culling.culler.run(0.0, stopped)
    # A failed sweep does not end the loop.
    assert len(sweeps) == 3


def test_a_replaced_pod_is_checked_again_without_the_retry_wait(culling: Culling) -> None:
    platform = culling.platform
    session = _launch(platform)
    culling.activity.reports[session] = _report(idle_seconds=600)
    platform.kubernetes.failing.add(("DELETE", f"{_ROUTES}/hw-gw-{session}"))
    assert culling.culler.sweep() == []
    platform.kubernetes.failing.clear()
    # The researcher stops and launches again, so the new pod is not held back.
    _run(platform, "session.stop")
    _launch(platform)
    culling.activity.reports[session] = _report(idle_seconds=600)
    culling.now = _NOW + timedelta(seconds=60)
    assert culling.culler.sweep() == [(session, "idle")]


def test_a_stop_forgets_the_launch(platform: Platform) -> None:
    session = _launch(platform)
    _run(platform, "session.stop")
    assert platform.launches.launched_at(session) is None
    _launch(platform)
    _run(platform, "session.delete")
    assert platform.launches.launched_at(session) is None
