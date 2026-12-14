# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""Research planning against the deterministic platform budget and estimate fake."""

from __future__ import annotations

import hashlib
import json
import re
import socket
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from threading import Thread
from typing import Any, Literal, cast
from uuid import uuid4

import pytest
import tomli_w
from fastmcp import FastMCP
from mcp.types import ToolAnnotations
from pydantic import BaseModel

from heartwood.cli._interactive import InteractiveSession
from heartwood.gateway import (
    GatewayClosedError,
    McpPlanningClient,
    PlanningDiscovery,
    PlanningRecordError,
    PlanningServiceError,
    PlanningStateError,
    PlatformPlanning,
    ProjectContext,
    SessionGateway,
    planning_lines,
)
from heartwood.gateway._access import AccessUnavailableError, TokenExchangeRefusedError
from heartwood.gateway._deployment import ProjectDeployment, load_project_deployment
from heartwood.gateway._experiment_store import ExperimentStore
from heartwood.gateway._mcp_policy import McpServerError
from heartwood.gateway._platform_planning import PlatformPlanningBinding
from heartwood.gateway._project import ProjectStateError
from heartwood.gateway._rest import RestGateway, RestRequest
from heartwood.gateway.platform_conformance import McpEndpoint
from heartwood.gateway.platform_fakes import (
    BUDGETS_AUDIENCE,
    OTHER_PROJECT_ID,
    PROJECT_ID,
    SYNTHETIC_LAUNCH_CONTEXTS,
    RunningFakes,
    running_platform_fakes,
    serve,
)
from heartwood.notebook import NotebookSession, build_planning_spec
from heartwood.schemas import (
    BudgetObservation,
    PlatformAuthorization,
    PlatformEstimate,
    PlatformMcpServiceProfile,
    PlatformOperationObservation,
    ResearcherDecision,
    WorkloadPrediction,
)
from heartwood.schemas.planning import PlanningEstimateRequest, PlanningProjection
from packages.gateway.tests.test_experiment_store import after, start
from packages.gateway.tests.tls_fixtures import certificate_authority, serve_tls

_EXAMPLES = Path(__file__).parents[3] / "fixtures/synthetic/platform-contract"
_LAUNCH = SYNTHETIC_LAUNCH_CONTEXTS[0]
_START = datetime(2026, 7, 1, tzinfo=UTC)
_STATES = json.loads((_EXAMPLES / "failure-states.json").read_text("utf-8"))["states"]


def _prediction(revision: int) -> WorkloadPrediction:
    return WorkloadPrediction.model_validate_json(
        (_EXAMPLES / f"research-plan.r{revision}.prediction.json").read_text("utf-8")
    )


@dataclass
class _Clock:
    now: datetime = _START

    def __call__(self) -> datetime:
        return self.now


@pytest.fixture(autouse=True)
def _loopback_without_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")


@pytest.fixture
def clock() -> _Clock:
    return _Clock()


@pytest.fixture
def fakes(clock: _Clock) -> Iterator[RunningFakes]:
    with running_platform_fakes() as running:
        running.budgets.clock = clock
        yield running


def _client(fakes: RunningFakes, *, project_id: str = PROJECT_ID) -> McpPlanningClient:
    token = fakes.issuer.exchange(audience=BUDGETS_AUDIENCE)
    return McpPlanningClient(McpEndpoint(fakes.budgets_profile, token), project_id=project_id)


def _gateway(tmp_path: Path, binding: PlatformPlanningBinding | None) -> SessionGateway:
    root = tmp_path / "project"
    root.mkdir(parents=True, exist_ok=True)
    identity = uuid4()
    project = ProjectContext(
        root, protected_state=tmp_path / "protected" / str(identity), project_id=identity
    )
    return SessionGateway(project=project, env={}, platform_planning=binding)


@pytest.fixture
def gateway(tmp_path: Path, fakes: RunningFakes, clock: _Clock) -> Iterator[SessionGateway]:
    instance = _gateway(tmp_path, PlatformPlanningBinding(_LAUNCH, _client(fakes), clock))
    try:
        yield instance
    finally:
        instance.stop()


def _estimate(gateway: SessionGateway, revision: int, *elements: str) -> PlanningProjection:
    return gateway.request_plan_estimate(
        PlanningEstimateRequest(
            prediction=_prediction(revision).prediction,
            scope="elements" if elements else "plan",
            element_ids=elements,
        )
    )


def _codes(projection: PlanningProjection) -> list[str]:
    return [item.code for item in projection.outcomes]


def test_discovery_reads_the_budgets_of_the_launch_context(gateway: SessionGateway) -> None:
    before = gateway.planning()
    assert before.offered is True
    assert before.services is not None
    assert before.services.budgets == "unchecked"

    projection = gateway.refresh_planning()

    assert projection.services is not None
    assert (projection.services.budgets, projection.services.estimates) == (
        "available",
        "available",
    )
    assert projection.launch == _LAUNCH
    assert {item.budget_id: item.available for item in projection.budgets} == {
        "budget-compute": "40",
        "budget-inference": "13",
    }
    assert {item.project_context_id for item in projection.budgets} == {"launch-synthetic-1"}
    assert projection.outcomes == ()


def test_complete_plan_and_element_estimates_stay_linked_without_double_counting(
    gateway: SessionGateway,
) -> None:
    gateway.record_plan_prediction(_prediction(1))
    _estimate(gateway, 1)
    projection = _estimate(gateway, 1, "batch")

    (plan,) = projection.plans
    (revision,) = plan.revisions
    whole, batch = revision.overview.estimates
    assert (whole.scope, whole.total.coverage, whole.total.expected) == ("plan", "complete", "24.7")
    assert (whole.total.lower, whole.total.upper) == ("18.54", "37.05")
    assert set(whole.covered_element_ids) == {"exploration", "batch", "inference"}
    # Breakdowns are part of the total, so together they equal it.
    assert all(item.included_in_total for item in whole.element_estimates)
    amounts = []
    for item in whole.element_estimates:
        assert item.cost.expected is not None
        amounts.append(Decimal(item.cost.expected))
    assert sum(amounts) == Decimal("24.7")
    assert (batch.scope, batch.covered_element_ids, batch.total.expected) == (
        "elements",
        ("batch",),
        "19.8",
    )
    assert whole.focus_evidence[0].dataset == "SKU Price"
    # Only complete-plan estimates are compared; the element quote is not added to them.
    assert [row.estimate_id for row in plan.comparison] == [whole.estimate_id]
    assert [item.state for item in revision.estimates] == ["current", "current"]
    assert projection.outcomes == ()


def test_unsupported_work_stays_unknown_and_is_never_counted_as_zero(
    gateway: SessionGateway, fakes: RunningFakes
) -> None:
    fakes.budgets.estimate_kinds = frozenset({"exploration", "batch"})
    gateway.record_plan_prediction(_prediction(1))

    projection = _estimate(gateway, 1)

    (estimate,) = projection.plans[0].revisions[0].overview.estimates
    assert (estimate.total.coverage, estimate.total.expected) == ("partial", "23.4")
    assert estimate.total.limitations == ("The platform does not estimate inference work.",)
    inference = next(
        item for item in estimate.element_estimates if item.element_ids == ("inference",)
    )
    assert inference.cost.coverage == "unknown"
    assert inference.cost.expected is None
    assert _codes(projection) == ["HW-PLAN-005"]


def test_a_revised_plan_compares_runtime_configurations(gateway: SessionGateway) -> None:
    gateway.record_plan_prediction(_prediction(1))
    _estimate(gateway, 1)
    gateway.record_plan_prediction(_prediction(2))

    projection = _estimate(gateway, 2)

    comparison = projection.plans[0].comparison
    assert [row.prediction.revision for row in comparison] == [1, 2]
    assert [row.total.expected for row in comparison] == ["24.7", "22.5"]
    assert [row.runtime_profile_refs for row in comparison] == [
        ("synthetic-batch-small", "synthetic-coder", "synthetic-exploration-small"),
        ("synthetic-batch-gpu", "synthetic-coder", "synthetic-exploration-small"),
    ]
    assert all(row.comparable and row.state == "current" for row in comparison)


def test_expired_estimates_and_changed_budgets_ask_for_a_new_comparison(
    gateway: SessionGateway, fakes: RunningFakes, clock: _Clock
) -> None:
    gateway.refresh_planning()
    gateway.record_plan_prediction(_prediction(1))
    _estimate(gateway, 1)

    # Other work consumes the same allocation while the plan is being reviewed.
    clock.now += timedelta(minutes=1)
    fakes.budgets.record_spending("budget-compute", "30")
    changed = gateway.refresh_planning()
    clock.now += timedelta(hours=2)
    expired = gateway.planning()

    assert _codes(changed) == ["HW-PLAN-004"]
    assert {item.budget_id: item.available for item in changed.budgets}["budget-compute"] == "10"
    assert _codes(expired) == ["HW-PLAN-003", "HW-PLAN-004"]
    assert expired.plans[0].comparison[0].state == "expired"

    renewed = _estimate(gateway, 1)

    # The newer estimate replaces the stale one in the outcomes; both stay recorded.
    assert len(renewed.plans[0].revisions[0].overview.estimates) == 2
    assert renewed.outcomes == ()


def test_unavailable_service_keeps_recorded_planning_visible(
    gateway: SessionGateway, fakes: RunningFakes
) -> None:
    gateway.refresh_planning()
    gateway.record_plan_prediction(_prediction(1))
    _estimate(gateway, 1)
    fakes.budgets.available = False

    projection = gateway.refresh_planning()
    estimate = _estimate(gateway, 1, "batch")

    assert projection.services is not None
    assert projection.services.budgets == "unavailable"
    assert _codes(projection) == ["HW-PLAN-001"]
    assert len(projection.budgets) == 2
    assert len(estimate.plans[0].revisions[0].overview.estimates) == 1
    assert _codes(estimate) == ["HW-PLAN-001"]

    fakes.budgets.available = True
    assert gateway.refresh_planning().outcomes == ()


def test_the_platform_refuses_another_billing_binding(
    tmp_path: Path, fakes: RunningFakes, clock: _Clock
) -> None:
    # A client that names another platform project still holds project A's token.
    gateway = _gateway(
        tmp_path,
        PlatformPlanningBinding(_LAUNCH, _client(fakes, project_id=OTHER_PROJECT_ID), clock),
    )
    try:
        projection = gateway.refresh_planning()
        with pytest.raises(PlanningRecordError):
            gateway.record_plan_prediction(
                _prediction(1).model_copy(update={"project_context_id": "launch-synthetic-2"})
            )
    finally:
        gateway.stop()

    assert projection.services is not None
    assert projection.services.budgets == "refused"
    assert _codes(projection) == ["HW-PLAN-002"]
    assert projection.budgets == ()


@dataclass
class _ScriptedClient:
    """A planning client that returns fixed records, for checks of Heartwood's own rules."""

    discovery: PlanningDiscovery = field(default_factory=lambda: PlanningDiscovery(True, True))
    observations: tuple[BudgetObservation, ...] = ()
    answer: PlatformEstimate | None = None
    estimates: int = 0

    def discover(self) -> PlanningDiscovery:
        return self.discovery

    def budgets(self) -> tuple[BudgetObservation, ...]:
        return self.observations

    def estimate(
        self,
        prediction: WorkloadPrediction,  # noqa: ARG002
        *,
        scope: Literal["plan", "elements"],  # noqa: ARG002
        element_ids: Sequence[str],  # noqa: ARG002
    ) -> PlatformEstimate:
        self.estimates += 1
        if self.answer is None:
            raise PlanningServiceError("unavailable")
        return self.answer


@pytest.mark.parametrize(
    "arrival_order",
    [
        ("baseline", "estimate", "drop"),
        ("baseline", "drop", "estimate"),
        ("drop", "estimate", "baseline"),
    ],
)
@pytest.mark.parametrize(
    ("minutes_from_creation", "budget_changed"), [(-1, False), (0, False), (1, True)]
)
def test_budget_change_uses_observation_time(
    tmp_path: Path,
    clock: _Clock,
    arrival_order: tuple[str, ...],
    minutes_from_creation: int,
    budget_changed: bool,
) -> None:
    example = PlanningProjection.model_validate_json(
        (_EXAMPLES / "planning-projection.json").read_text("utf-8")
    )
    estimate = example.plans[0].revisions[0].overview.estimates[0]
    baseline = example.budgets[0].model_copy(
        update={
            "observed_at": estimate.created_at - timedelta(minutes=2),
            "spent": "0",
            "available": "50",
            "platform_record_ref": "synthetic-budget:budget-compute:1",
        },
    )
    drop = example.budgets[0].model_copy(
        update={"observed_at": estimate.created_at + timedelta(minutes=minutes_from_creation)},
    )
    observations = {"baseline": baseline, "drop": drop}
    clock.now = estimate.created_at + timedelta(minutes=2)
    client = _ScriptedClient(answer=estimate)
    gateway = _gateway(tmp_path, PlatformPlanningBinding(_LAUNCH, client, clock))
    try:
        gateway.record_plan_prediction(_prediction(1))
        for record in arrival_order:
            if record == "estimate":
                _estimate(gateway, 1)
            else:
                client.observations = (observations[record],)
                gateway.refresh_planning()
        projection = gateway.planning()
    finally:
        gateway.stop()

    (state,) = projection.plans[0].revisions[0].estimates
    assert projection.budgets == (drop,)
    assert state.budget_changed == budget_changed
    assert _codes(projection) == (["HW-PLAN-004"] if budget_changed else [])


@pytest.mark.parametrize("reverse_delivery", [False, True])
@pytest.mark.parametrize(
    ("drop_minute", "has_later_observation"),
    [(0, True), (1, True), (0, False)],
    ids=["baseline-tie", "later-tie", "no-later-observation"],
)
def test_budget_change_with_conflicting_observations_at_one_instant(
    tmp_path: Path,
    clock: _Clock,
    reverse_delivery: bool,
    drop_minute: int,
    has_later_observation: bool,
) -> None:
    example = PlanningProjection.model_validate_json(
        (_EXAMPLES / "planning-projection.json").read_text("utf-8")
    )
    estimate = example.plans[0].revisions[0].overview.estimates[0]
    baseline = example.budgets[0].model_copy(update={"observed_at": estimate.created_at})
    drop = baseline.model_copy(
        update={
            "observed_at": estimate.created_at + timedelta(minutes=drop_minute),
            "spent": "45",
            "available": "5",
            "platform_record_ref": "synthetic-budget:budget-compute:3",
        }
    )
    observations: tuple[BudgetObservation, ...] = (baseline, drop)
    if has_later_observation:
        later = baseline.model_copy(
            update={"observed_at": estimate.created_at + timedelta(minutes=1)}
        )
        observations += (later,)
    clock.now = estimate.created_at + timedelta(minutes=2)
    client = _ScriptedClient(answer=estimate)
    gateway = _gateway(tmp_path, PlatformPlanningBinding(_LAUNCH, client, clock))
    try:
        gateway.record_plan_prediction(_prediction(1))
        _estimate(gateway, 1)
        for observation in reversed(observations) if reverse_delivery else observations:
            client.observations = (observation,)
            gateway.refresh_planning()
        projection = gateway.planning()
    finally:
        gateway.stop()

    (state,) = projection.plans[0].revisions[0].estimates
    assert state.budget_changed == has_later_observation
    assert _codes(projection) == (["HW-PLAN-004"] if has_later_observation else [])


@pytest.mark.parametrize("reverse_delivery", [False, True])
def test_newer_estimate_supersedes_budget_warning_in_either_delivery_order(
    tmp_path: Path, clock: _Clock, reverse_delivery: bool
) -> None:
    example = PlanningProjection.model_validate_json(
        (_EXAMPLES / "planning-projection.json").read_text("utf-8")
    )
    original = example.plans[0].revisions[0].overview.estimates[0]
    renewed = original.model_copy(
        update={
            "estimate_id": "estimate-renewed",
            "created_at": original.created_at + timedelta(minutes=2),
        }
    )
    drop = example.budgets[0].model_copy(
        update={"observed_at": original.created_at + timedelta(minutes=1)}
    )
    baseline = drop.model_copy(
        update={
            "observed_at": original.created_at - timedelta(minutes=1),
            "spent": "0",
            "available": "50",
            "platform_record_ref": "synthetic-budget:budget-compute:1",
        }
    )
    clock.now = original.created_at + timedelta(minutes=3)
    client = _ScriptedClient(observations=(baseline,))
    gateway = _gateway(tmp_path, PlatformPlanningBinding(_LAUNCH, client, clock))
    try:
        gateway.record_plan_prediction(_prediction(1))
        gateway.refresh_planning()
        client.observations = (drop,)
        gateway.refresh_planning()
        delivery = (renewed, original) if reverse_delivery else (original, renewed)
        for estimate in delivery:
            client.answer = estimate
            _estimate(gateway, 1)
        projection = gateway.planning()
    finally:
        gateway.stop()

    assert {
        state.estimate_id: state.budget_changed
        for state in projection.plans[0].revisions[0].estimates
    } == {original.estimate_id: True, renewed.estimate_id: False}
    assert _codes(projection) == []


def test_capabilities_that_are_not_offered_are_not_assumed(tmp_path: Path, clock: _Clock) -> None:
    client = _ScriptedClient(discovery=PlanningDiscovery(False, False))
    gateway = _gateway(tmp_path, PlatformPlanningBinding(_LAUNCH, client, clock))
    try:
        gateway.record_plan_prediction(_prediction(1))
        refreshed = gateway.refresh_planning()
        projection = _estimate(gateway, 1)
    finally:
        gateway.stop()

    assert refreshed.services is not None
    assert (refreshed.services.budgets, refreshed.services.estimates) == (
        "not-offered",
        "not-offered",
    )
    assert client.estimates == 0
    assert projection.plans[0].revisions[0].overview.estimates == ()
    assert projection.outcomes == ()


def test_an_estimate_tool_that_is_not_read_only_is_never_called() -> None:
    server = FastMCP("Synthetic planning service")
    calls: list[str] = []

    def get_budgets(project_id: str) -> dict[str, Any]:
        calls.append(project_id)
        return {"budgets": []}

    def estimate_workload(project_id: str) -> dict[str, Any]:
        calls.append(project_id)
        return {}

    read_only = ToolAnnotations(
        read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False
    )
    persisting = read_only.model_copy(update={"read_only_hint": False})
    server.tool(get_budgets, annotations=read_only)
    server.tool(estimate_workload, annotations=persisting)
    with serve(server.http_app(path="/mcp", json_response=True, stateless_http=True)) as origin:
        profile = _profile(f"{origin}/mcp")
        client = McpPlanningClient(McpEndpoint(profile), project_id=PROJECT_ID)

        assert client.discover() == PlanningDiscovery(budgets=True, estimates=False)
    assert calls == []


def _profile(url: str) -> PlatformMcpServiceProfile:
    return PlatformMcpServiceProfile.model_validate_json(
        json.dumps(
            {
                "service_id": "synthetic-planning",
                "url": url,
                "credential_ref": "synthetic-planning-token",
                "authority_ref": "synthetic-platform",
                "policy_ref": "synthetic-policy-v1",
                "supported_protocol_versions": ["2025-11-25"],
            }
        )
    )


def test_platform_records_must_match_the_launch_context_and_request(
    tmp_path: Path, fakes: RunningFakes, clock: _Clock
) -> None:
    gateway = _gateway(tmp_path, PlatformPlanningBinding(_LAUNCH, _client(fakes), clock))
    try:
        gateway.record_plan_prediction(_prediction(1))
        genuine = _estimate(gateway, 1).plans[0].revisions[0].overview.estimates[0]
    finally:
        gateway.stop()
    substituted = genuine.model_copy(
        update={"project_context_id": "launch-synthetic-2", "estimate_id": "est-substituted"}
    )
    other_scope = genuine.model_copy(update={"estimate_id": "est-other"})
    observation = BudgetObservation.model_validate_json(
        json.dumps(
            {
                "project_context_id": "launch-synthetic-2",
                "budget_id": "budget-compute-b",
                "observed_at": "2026-07-01T00:00:00Z",
                "denomination": {"kind": "currency", "unit": "USD"},
                "allocated": "5",
                "reserved": "0",
                "spent": "0",
                "available": "5",
                "platform_record_ref": "synthetic-budget:budget-compute-b:1",
            }
        )
    )
    client = _ScriptedClient(observations=(observation,), answer=substituted)
    scripted = _gateway(tmp_path / "scripted", PlatformPlanningBinding(_LAUNCH, client, clock))
    try:
        scripted.record_plan_prediction(_prediction(1))
        refused_budget = scripted.refresh_planning()
        refused_estimate = _estimate(scripted, 1)
        client.answer = other_scope
        wrong_scope = _estimate(scripted, 1, "batch")
    finally:
        scripted.stop()

    assert refused_budget.budgets == ()
    assert _codes(refused_budget) == ["HW-PLAN-001"]
    assert refused_estimate.plans[0].revisions[0].overview.estimates == ()
    assert _codes(refused_estimate) == ["HW-PLAN-001"]
    assert wrong_scope.plans[0].revisions[0].overview.estimates == ()


def test_prediction_revisions_are_immutable_and_chained(gateway: SessionGateway) -> None:
    with pytest.raises(PlanningRecordError, match="superseded"):
        gateway.record_plan_prediction(_prediction(2))
    gateway.record_plan_prediction(_prediction(1))
    gateway.record_plan_prediction(_prediction(1))
    changed = _prediction(1).model_copy(update={"uncertainty": "Changed after review."})

    with pytest.raises(PlanningRecordError, match="already recorded"):
        gateway.record_plan_prediction(changed)
    with pytest.raises(PlanningRecordError, match="not recorded"):
        gateway.request_plan_estimate(PlanningEstimateRequest(prediction=_prediction(2).prediction))
    with pytest.raises(PlanningRecordError, match="Name existing elements"):
        _estimate(gateway, 1, "unknown-element")
    assert len(gateway.planning().plans[0].revisions) == 1


def _proposal(estimate: PlatformEstimate, operations: dict[str, tuple[str, ...]]) -> bytes:
    request = {
        "service_id": "synthetic-jobs",
        "protocol": "ga4gh-tes",
        "request_ref": "project://requests/bootstrap.json",
        "request_sha256": hashlib.sha256(b"synthetic request").hexdigest(),
    }
    document = {
        "schema_version": "heartwood.operation-set-proposal.v1",
        "project_context_id": estimate.project_context_id,
        "proposal": {"record_id": "cohort-proposal", "revision": estimate.prediction.revision},
        "plan": estimate.plan.model_dump(mode="json"),
        "prediction": estimate.prediction.model_dump(mode="json"),
        "created_at": "2026-07-01T00:00:00Z",
        "operations": [
            {
                "operation_id": operation_id,
                "element_ids": list(elements),
                "description": f"Synthetic {operation_id} operation",
                "resource_limits": [],
                "data_scope": "Synthetic cohort extract",
                "destination": "project://results",
                "estimate_ids": [estimate.estimate_id],
                "request": request,
            }
            for operation_id, elements in operations.items()
        ],
        "estimates": [estimate.model_dump(mode="json")],
    }
    return json.dumps(document, indent=2).encode()


def _record[T: BaseModel](model: type[T], **values: object) -> T:
    return model.model_validate_json(json.dumps(values))


def test_approval_scope_survives_revisions_and_platform_denials_stay_visible(
    gateway: SessionGateway,
) -> None:
    gateway.refresh_planning()
    gateway.record_plan_prediction(_prediction(1))
    estimate = _estimate(gateway, 1).plans[0].revisions[0].overview.estimates[0]
    document = _proposal(estimate, {"op-explore": ("exploration",), "op-batch": ("batch",)})
    digest = hashlib.sha256(document).hexdigest()
    planning = gateway.platform_planning
    assert planning is not None
    proposal = {"record_id": "cohort-proposal", "revision": 1}

    planning.link_operation_set(document, reference="project://proposals/cohort-1.json")
    planning.link_platform_record(
        _record(
            ResearcherDecision,
            project_context_id=_LAUNCH.project_context_id,
            decision_id="decision-1",
            proposal=proposal,
            document_sha256=digest,
            decision="approved",
            decided_at="2026-07-01T00:05:00Z",
            actor_ref="synthetic-researcher",
            audit_ref="session:planning/audit/42",
        )
    )
    # The researcher approved, and the platform still refused: approval is not admission.
    planning.link_platform_record(
        _record(
            PlatformAuthorization,
            project_context_id=_LAUNCH.project_context_id,
            authorization_id="authorization-1",
            proposal=proposal,
            document_sha256=digest,
            status="denied",
            observed_at="2026-07-01T00:06:00Z",
            budget_id="budget-compute",
            reason="Synthetic allocation is committed to other work.",
            platform_record_ref="synthetic-audit:authorization-1",
        )
    )
    planning.link_platform_record(
        _record(
            PlatformOperationObservation,
            project_context_id=_LAUNCH.project_context_id,
            operation_id="op-batch",
            service_id="synthetic-jobs",
            backend_operation_ref="op-batch",
            observed_at="2026-07-01T00:06:00Z",
            status="denied",
            platform_record_ref="synthetic-audit:op-batch",
        )
    )
    first = gateway.planning()
    gateway.record_plan_prediction(_prediction(2))
    revised = gateway.planning()

    reviews = {item.element_id: item for item in first.plans[0].revisions[0].elements}
    assert {key: (item.review, item.platform) for key, item in reviews.items()} == {
        "exploration": ("approved", "denied"),
        "batch": ("approved", "denied"),
        # Agreeing to a proposal does not approve elements it does not contain.
        "inference": ("requires-review", "not-requested"),
    }
    assert first.plans[0].revisions[0].overview.researcher_decisions[0].audit_ref == (
        "session:planning/audit/42"
    )
    assert _codes(first) == ["HW-PLAN-006", "HW-PLAN-006"]
    later = {item.element_id: item for item in revised.plans[0].revisions[1].elements}
    assert {key: item.review for key, item in later.items()} == {
        "exploration": "unchanged-since-approval",
        "batch": "requires-review",
        "inference": "requires-review",
    }
    assert later["exploration"].approved_in == _prediction(1).prediction
    # Denials in the superseded revision no longer need attention in the latest one.
    assert _codes(revised) == []


def test_linked_records_must_bind_the_reviewed_proposal(gateway: SessionGateway) -> None:
    gateway.record_plan_prediction(_prediction(1))
    estimate = _estimate(gateway, 1).plans[0].revisions[0].overview.estimates[0]
    document = _proposal(estimate, {"op-batch": ("batch",)})
    planning = gateway.platform_planning
    assert planning is not None
    planning.link_operation_set(document, reference="project://proposals/cohort-1.json")
    planning.link_operation_set(document, reference="project://proposals/cohort-1.json")

    with pytest.raises(PlanningRecordError):
        planning.link_platform_record(
            _record(
                ResearcherDecision,
                project_context_id=_LAUNCH.project_context_id,
                decision_id="decision-1",
                proposal={"record_id": "cohort-proposal", "revision": 1},
                document_sha256=hashlib.sha256(document + b" ").hexdigest(),
                decision="approved",
                decided_at="2026-07-01T00:05:00Z",
                actor_ref="synthetic-researcher",
                audit_ref="session:planning/audit/42",
            )
        )
    with pytest.raises(PlanningRecordError, match="different record"):
        planning.link_operation_set(document + b"\n", reference="project://proposals/other.json")
    with pytest.raises(PlanningRecordError, match="invalid"):
        planning.link_operation_set(b"{", reference="project://proposals/broken.json")


def test_planning_state_survives_a_gateway_restart(
    tmp_path: Path, fakes: RunningFakes, clock: _Clock
) -> None:
    root = tmp_path / "project"
    root.mkdir()
    identity = uuid4()
    project = ProjectContext(
        root, protected_state=tmp_path / "protected" / str(identity), project_id=identity
    )
    binding = PlatformPlanningBinding(_LAUNCH, _client(fakes), clock)
    first = SessionGateway(project=project, env={}, platform_planning=binding)
    try:
        first.refresh_planning()
        first.record_plan_prediction(_prediction(1))
        expected = _estimate(first, 1)
    finally:
        first.stop()
    second = SessionGateway(project=project, env={}, platform_planning=binding)
    try:
        restored = second.planning()
    finally:
        second.stop()

    assert restored.plans == expected.plans
    assert restored.budgets == expected.budgets
    assert not (root / ".heartwood").exists()


def test_rest_routes_share_the_projection_and_hide_an_unoffered_service(
    tmp_path: Path, gateway: SessionGateway
) -> None:
    rest = RestGateway(gateway)
    body = (_EXAMPLES / "research-plan.r1.prediction.json").read_text("utf-8")

    recorded = rest.handle(RestRequest("POST", "/project/planning/predictions", body))
    estimated = rest.handle(
        RestRequest(
            "POST",
            "/project/planning/estimates",
            json.dumps({"prediction": {"record_id": "cohort-prediction", "revision": 1}}),
        )
    )
    viewed = rest.handle(RestRequest("GET", "/project/planning"))
    invalid = rest.handle(RestRequest("POST", "/project/planning/estimates", "{}"))

    assert recorded.status_code == estimated.status_code == viewed.status_code == 200
    assert viewed.body == gateway.planning().model_dump(mode="json")
    assert invalid.status_code == 422

    plain = _gateway(tmp_path / "plain", None)
    try:
        assert plain.planning() == PlanningProjection(offered=False)
        refused = RestGateway(plain).handle(RestRequest("POST", "/project/planning/refresh"))
    finally:
        plain.stop()
    assert refused.status_code == 404


def test_platform_planning_getter_rejects_access_after_shutdown(
    tmp_path: Path, clock: _Clock
) -> None:
    gateway = _gateway(tmp_path, PlatformPlanningBinding(_LAUNCH, _ScriptedClient(), clock))
    try:
        planning = gateway.platform_planning
        assert planning is not None
        expected = gateway.planning()
        assert planning.projection() == expected
    finally:
        gateway.stop()

    with pytest.raises(GatewayClosedError, match="shutting down or stopped"):
        _ = gateway.platform_planning


def test_planning_requires_protected_state(tmp_path: Path, clock: _Clock) -> None:
    with pytest.raises(ValueError, match="protected state"):
        SessionGateway(
            project=ProjectContext(tmp_path),
            env={},
            platform_planning=PlatformPlanningBinding(_LAUNCH, _ScriptedClient(), clock),
        )


def _produce(
    code: str, gateway: SessionGateway, fakes: RunningFakes, clock: _Clock
) -> PlanningProjection:
    """Bring the plan into the state that reports ``code``."""
    gateway.record_plan_prediction(_prediction(1))
    if code == "HW-PLAN-001":
        fakes.budgets.available = False
        return gateway.refresh_planning()
    planning = gateway.platform_planning
    assert planning is not None
    if code == "HW-PLAN-002":
        # The token is for project A; the platform refuses a request naming project B.
        planning.client = _client(fakes, project_id=OTHER_PROJECT_ID)
        return gateway.refresh_planning()
    if code == "HW-PLAN-005":
        fakes.budgets.estimate_kinds = frozenset({"exploration", "batch"})
        return _estimate(gateway, 1)
    gateway.refresh_planning()
    estimate = _estimate(gateway, 1).plans[0].revisions[0].overview.estimates[0]
    if code == "HW-PLAN-003":
        clock.now += timedelta(hours=2)
        return gateway.planning()
    if code == "HW-PLAN-004":
        clock.now += timedelta(minutes=1)
        fakes.budgets.set_allocation("budget-compute", "25")
        return gateway.refresh_planning()
    document = _proposal(estimate, {"op-batch": ("batch",)})
    planning.link_operation_set(document, reference="project://proposals/cohort-1.json")
    planning.link_platform_record(
        _record(
            PlatformAuthorization,
            project_context_id=_LAUNCH.project_context_id,
            authorization_id="authorization-1",
            proposal={"record_id": "cohort-proposal", "revision": 1},
            document_sha256=hashlib.sha256(document).hexdigest(),
            status="denied",
            observed_at="2026-07-01T00:06:00Z",
            reason="Synthetic allocation is committed to other work.",
            platform_record_ref="synthetic-audit:authorization-1",
        )
    )
    return gateway.planning()


_AGENT_TOOLS = "Agent planning tools: "


@pytest.mark.parametrize(
    "state",
    [item for item in _STATES if item["surface"] == "planning"],
    ids=lambda item: item["code"],
)
def test_planning_outcomes_show_the_same_diagnostic_in_every_interface(
    gateway: SessionGateway, fakes: RunningFakes, clock: _Clock, state: dict[str, str]
) -> None:
    projection = _produce(state["code"], gateway, fakes, clock)
    browser = RestGateway(gateway).handle(RestRequest("GET", "/project/planning")).body
    terminal = InteractiveSession(gateway, session_id="planning").submit("/plan")
    notebook = build_planning_spec(NotebookSession(gateway=gateway).planning())

    assert [item.diagnostic for item in projection.outcomes] == [state["diagnostic"]]
    assert [item["diagnostic"] for item in cast(list[Any], browser["outcomes"])] == [
        state["diagnostic"]
    ]
    shown = {"terminal": (terminal.message or "").splitlines(), "notebook": notebook.items}
    for interface, lines in shown.items():
        outcomes = [item for item in lines if not item.startswith(_AGENT_TOOLS)]
        assert set(re.findall(r"HW-[A-Z]+-\d{3}", "\n".join(outcomes))) == {state["code"]}, (
            interface
        )
        assert any(line.startswith(f"{state['diagnostic']} (") for line in lines), interface


def test_every_interface_reports_planning_tools_unavailable_without_a_worker(
    gateway: SessionGateway,
) -> None:
    # This gateway has no isolated worker, so no session's agent receives the planning tools.
    expected = "HW-MCP-004: planning tools run only in isolated worker sessions"
    browser = RestGateway(gateway).handle(RestRequest("GET", "/project/planning")).body
    terminal = InteractiveSession(gateway, session_id="planning").submit("/plan")
    notebook = build_planning_spec(NotebookSession(gateway=gateway).planning())

    assert browser["agent_tools"] == {
        "availability": "unavailable",
        "unavailable_reason": "planning tools run only in isolated worker sessions",
        "unavailable_code": "HW-MCP-004",
    }
    for interface, lines in {
        "terminal": (terminal.message or "").splitlines(),
        "notebook": notebook.items,
    }.items():
        assert [item for item in lines if item.startswith(_AGENT_TOOLS)] == [
            _AGENT_TOOLS + expected
        ], interface


def test_terminal_plan_commands_record_estimate_and_hide_without_planning(
    tmp_path: Path, gateway: SessionGateway
) -> None:
    (gateway.project.root / "plan.json").write_bytes(
        (_EXAMPLES / "research-plan.r1.prediction.json").read_bytes()
    )
    terminal = InteractiveSession(gateway, session_id="planning")

    recorded = terminal.submit("/plan record plan.json")
    estimated = terminal.submit("/plan estimate cohort-prediction 1 batch")
    outside = terminal.submit("/plan record ../outside.json")
    malformed = terminal.submit("/plan estimate cohort-prediction one")
    zero = terminal.submit("/plan estimate cohort-prediction 0")
    (gateway.project.root / "broken.json").write_text("{}")
    broken = terminal.submit("/plan record broken.json")

    assert not recorded.error
    assert "Revision 1: prediction cohort-prediction revision 1" in (recorded.message or "")
    assert "for elements batch: 19.8 USD (from 15.84 USD to 29.7 USD), complete coverage" in (
        estimated.message or ""
    )
    assert outside.error
    assert malformed.error
    assert zero.error
    assert (zero.message or "").startswith("Use /plan")
    assert broken.message == "The file is not a valid workload prediction."
    assert "/plan" in (terminal.submit("/help").message or "")

    plain = _gateway(tmp_path / "plain", None)
    try:
        hidden = InteractiveSession(plain, session_id="planning")
        assert "/plan" not in (hidden.submit("/help").message or "")
        assert (hidden.submit("/plan").message or "").startswith("Unknown command")
    finally:
        plain.stop()


def _browser_example(
    gateway: SessionGateway, fakes: RunningFakes, clock: _Clock
) -> PlanningProjection:
    gateway.refresh_planning()
    gateway.record_plan_prediction(_prediction(1))
    _estimate(gateway, 1)
    _estimate(gateway, 1, "batch")
    gateway.record_plan_prediction(_prediction(2))
    _estimate(gateway, 2)
    clock.now += timedelta(minutes=1)
    fakes.budgets.record_spending("budget-compute", "30")
    return gateway.refresh_planning()


def test_browser_example_is_the_gateway_projection(
    gateway: SessionGateway, fakes: RunningFakes, clock: _Clock
) -> None:
    # The browser tests render this file, so it must stay what the gateway produces.
    projection = _browser_example(gateway, fakes, clock)
    example = json.loads((_EXAMPLES / "planning-projection.json").read_text("utf-8"))

    assert projection.model_dump(mode="json") == example


def _revised(prediction: WorkloadPrediction, revision: int) -> WorkloadPrediction:
    return prediction.model_copy(
        update={
            "prediction": prediction.prediction.model_copy(update={"revision": revision}),
            "plan": prediction.plan.model_copy(update={"revision": revision}),
            "supersedes": prediction.prediction,
        }
    )


def _approve(
    gateway: SessionGateway,
    estimate: PlatformEstimate,
    *,
    operation_id: str = "op-explore",
    **decision: object,
) -> str:
    document = _proposal(estimate, {operation_id: ("exploration",)})
    planning = gateway.platform_planning
    assert planning is not None
    planning.link_operation_set(document, reference="project://proposals/cohort.json")
    digest = hashlib.sha256(document).hexdigest()
    planning.link_platform_record(
        _record(
            ResearcherDecision,
            **{
                "project_context_id": _LAUNCH.project_context_id,
                "decision_id": "decision-1",
                "proposal": {
                    "record_id": "cohort-proposal",
                    "revision": estimate.prediction.revision,
                },
                "document_sha256": digest,
                "decision": "approved",
                "decided_at": "2026-07-01T00:05:00Z",
                "actor_ref": "synthetic-researcher",
                "audit_ref": "session:planning/audit/42",
                **decision,
            },
        )
    )
    return digest


def test_an_approval_carries_through_every_unchanged_revision(gateway: SessionGateway) -> None:
    gateway.record_plan_prediction(_prediction(1))
    estimate = _estimate(gateway, 1).plans[0].revisions[0].overview.estimates[0]
    _approve(gateway, estimate)
    gateway.record_plan_prediction(_prediction(2))
    third = _revised(_prediction(2), 3)
    gateway.record_plan_prediction(third)

    revisions = gateway.planning().plans[0].revisions

    exploration = [
        next(item for item in revision.elements if item.element_id == "exploration")
        for revision in revisions
    ]
    assert [item.review for item in exploration] == [
        "approved",
        "unchanged-since-approval",
        "unchanged-since-approval",
    ]
    assert exploration[2].approved_in == _prediction(1).prediction


def test_a_withdrawn_approval_requires_review_again(gateway: SessionGateway) -> None:
    gateway.record_plan_prediction(_prediction(1))
    estimate = _estimate(gateway, 1).plans[0].revisions[0].overview.estimates[0]
    digest = _approve(gateway, estimate)
    planning = gateway.platform_planning
    assert planning is not None
    planning.link_platform_record(
        _record(
            ResearcherDecision,
            project_context_id=_LAUNCH.project_context_id,
            decision_id="decision-2",
            proposal={"record_id": "cohort-proposal", "revision": 1},
            document_sha256=digest,
            decision="withdrawn",
            decided_at="2026-07-01T00:07:00Z",
            actor_ref="synthetic-researcher",
            audit_ref="session:planning/audit/43",
        )
    )

    elements = gateway.planning().plans[0].revisions[0].elements
    assert next(item for item in elements if item.element_id == "exploration").review == (
        "requires-review"
    )


def test_withdrawing_a_revision_decision_blocks_inherited_approval(gateway: SessionGateway) -> None:
    original = _prediction(1)
    gateway.record_plan_prediction(original)
    _approve(gateway, _estimate(gateway, 1).plans[0].revisions[0].overview.estimates[0])
    second = _revised(original, 2)
    gateway.record_plan_prediction(second)
    estimate = _estimate(gateway, 2).plans[0].revisions[1].overview.estimates[0]
    _approve(gateway, estimate, operation_id="second-op", decision_id="approved-second")
    _approve(
        gateway,
        estimate,
        operation_id="second-op",
        decision_id="withdrawn-second",
        decision="withdrawn",
        decided_at="2026-07-01T00:07:00Z",
    )
    view = gateway.record_plan_prediction(_revised(second, 3))
    reviews = [revision.elements[0] for revision in view.plans[0].revisions]
    assert [item.review for item in reviews] == ["approved", "requires-review", "requires-review"]
    assert [item.approved_in for item in reviews] == [original.prediction, None, None]


def test_approval_follows_the_declared_prediction_predecessor(gateway: SessionGateway) -> None:
    original = _prediction(1)
    gateway.record_plan_prediction(original)
    _approve(gateway, _estimate(gateway, 1).plans[0].revisions[0].overview.estimates[0])
    root = original.model_copy(
        update={"prediction": original.prediction.model_copy(update={"record_id": "independent"})}
    )
    gateway.record_plan_prediction(root)
    changed = _revised(original, 2)
    evidence = changed.evidence[0].model_copy(update={"description": "Corrected measurement"})
    gateway.record_plan_prediction(
        changed.model_copy(update={"evidence": (evidence, *changed.evidence[1:])})
    )
    view = gateway.record_plan_prediction(_revised(original, 3))
    first, independent, changed_branch, sibling = view.plans[0].revisions
    assert first.elements[0].review == "approved"
    assert independent.elements[0].review == "requires-review"
    assert changed_branch.elements[0].review == "requires-review"
    assert sibling.elements[0].review == "unchanged-since-approval"
    assert sibling.elements[0].approved_in == original.prediction


def test_observation_replay_and_late_delivery_preserve_reports(gateway: SessionGateway) -> None:
    original = _prediction(1)
    gateway.record_plan_prediction(original)
    _approve(gateway, _estimate(gateway, 1).plans[0].revisions[0].overview.estimates[0])
    planning = gateway.platform_planning
    assert planning is not None
    completed = _record(
        PlatformOperationObservation,
        project_context_id=_LAUNCH.project_context_id,
        operation_id="op-explore",
        service_id="synthetic-jobs",
        backend_operation_ref="run-2",
        observed_at="2026-07-01T00:07:00Z",
        status="completed",
        platform_record_ref="report-7",
    )
    corrected = completed.model_copy(update={"platform_record_ref": "report-7-corrected"})
    earlier = completed.model_copy(
        update={
            "observed_at": completed.observed_at - timedelta(minutes=1),
            "status": "running",
            "platform_record_ref": "report-6",
        }
    )
    for report in (completed, corrected, earlier, completed):
        planning.link_platform_record(report)
    revision = gateway.planning().plans[0].revisions[0]
    assert revision.overview.operations == (corrected,)
    reports = revision.observation_evidence
    assert [item.platform_record_ref for item in reports] == [
        "report-7",
        "report-7-corrected",
        "report-6",
    ]
    assert len({item.reference for item in reports}) == 3
    prediction = _revised(original, 2)
    citation = prediction.evidence[0].model_copy(update={"reference": reports[0].reference})
    view = gateway.record_plan_prediction(
        prediction.model_copy(update={"evidence": (citation, *prediction.evidence[1:])})
    )
    assert view.plans[0].revisions[1].observation_evidence == (reports[0],)
    with pytest.raises(PlanningRecordError):
        planning.link_platform_record(earlier.model_copy(update={"service_id": "unrelated"}))


def test_a_later_authorization_replaces_an_earlier_denial(gateway: SessionGateway) -> None:
    gateway.record_plan_prediction(_prediction(1))
    estimate = _estimate(gateway, 1).plans[0].revisions[0].overview.estimates[0]
    digest = _approve(gateway, estimate)
    planning = gateway.platform_planning
    assert planning is not None
    for identity, status, observed in (
        ("authorization-1", "denied", "2026-07-01T00:06:00Z"),
        ("authorization-2", "authorized", "2026-07-01T00:08:00Z"),
    ):
        planning.link_platform_record(
            _record(
                PlatformAuthorization,
                project_context_id=_LAUNCH.project_context_id,
                authorization_id=identity,
                proposal={"record_id": "cohort-proposal", "revision": 1},
                document_sha256=digest,
                status=status,
                observed_at=observed,
                reason="Synthetic platform decision.",
                platform_record_ref=f"synthetic-audit:{identity}",
            )
        )

    projection = gateway.planning()
    elements = projection.plans[0].revisions[0].elements
    assert next(item for item in elements if item.element_id == "exploration").platform == (
        "authorized"
    )
    assert projection.outcomes == ()
    lines = InteractiveSession(gateway, session_id="planning").submit("/plan").message or ""
    assert "Platform authorization authorization-2 on proposal cohort-proposal revision 1" in lines
    assert "audit session:planning/audit/42" in lines


def test_each_launch_context_keeps_its_own_planning_records(
    tmp_path: Path, fakes: RunningFakes, clock: _Clock
) -> None:
    root = tmp_path / "project"
    root.mkdir()
    identity = uuid4()
    project = ProjectContext(
        root, protected_state=tmp_path / "protected" / str(identity), project_id=identity
    )
    first = SessionGateway(
        project=project,
        env={},
        platform_planning=PlatformPlanningBinding(_LAUNCH, _client(fakes), clock),
    )
    try:
        first.refresh_planning()
        first.record_plan_prediction(_prediction(1))
        expected = _estimate(first, 1)
    finally:
        first.stop()
    later = _LAUNCH.model_copy(update={"project_context_id": "launch-synthetic-3"})
    observation = expected.budgets[0].model_copy(
        update={"project_context_id": "launch-synthetic-3"}
    )
    second = SessionGateway(
        project=project,
        env={},
        platform_planning=PlatformPlanningBinding(
            later, _ScriptedClient(observations=(observation,)), clock
        ),
    )
    try:
        refreshed = second.refresh_planning()
    finally:
        second.stop()
    third = SessionGateway(
        project=project,
        env={},
        platform_planning=PlatformPlanningBinding(_LAUNCH, _client(fakes), clock),
    )
    try:
        restored = third.planning()
    finally:
        third.stop()

    assert refreshed.plans == ()
    assert [item.project_context_id for item in refreshed.budgets] == ["launch-synthetic-3"]
    assert restored.plans == expected.plans


def test_an_estimate_naming_unknown_elements_is_discarded(
    tmp_path: Path, fakes: RunningFakes, clock: _Clock
) -> None:
    gateway = _gateway(tmp_path, PlatformPlanningBinding(_LAUNCH, _client(fakes), clock))
    try:
        gateway.record_plan_prediction(_prediction(1))
        genuine = _estimate(gateway, 1).plans[0].revisions[0].overview.estimates[0]
    finally:
        gateway.stop()
    wire = genuine.model_dump(mode="json")
    wire["estimate_id"] = "est-ghost"
    wire["element_estimates"].append(
        {
            "element_ids": ["ghost"],
            "cost": {"denomination": {"kind": "currency", "unit": "USD"}, "coverage": "complete"}
            | {"expected": "1"},
            "included_in_total": False,
        }
    )
    client = _ScriptedClient(answer=PlatformEstimate.model_validate_json(json.dumps(wire)))
    scripted = _gateway(tmp_path / "scripted", PlatformPlanningBinding(_LAUNCH, client, clock))
    try:
        scripted.record_plan_prediction(_prediction(1))
        projection = _estimate(scripted, 1)
    finally:
        scripted.stop()

    assert projection.plans[0].revisions[0].overview.estimates == ()
    assert _codes(projection) == ["HW-PLAN-001"]


def test_an_expired_platform_token_reports_unavailable_planning(
    tmp_path: Path, fakes: RunningFakes, clock: _Clock
) -> None:
    token = fakes.issuer.exchange(audience=BUDGETS_AUDIENCE, lifetime_seconds=-3600)
    client = McpPlanningClient(McpEndpoint(fakes.budgets_profile, token), project_id=PROJECT_ID)
    gateway = _gateway(tmp_path, PlatformPlanningBinding(_LAUNCH, client, clock))
    try:
        projection = gateway.refresh_planning()
    finally:
        gateway.stop()

    assert projection.services is not None
    assert (projection.services.budgets, projection.services.estimates) == (
        "unavailable",
        "unavailable",
    )
    assert [(item.code, item.subject) for item in projection.outcomes] == [
        ("HW-PLAN-001", "planning service")
    ]


def test_a_refused_budget_read_stays_reported_after_a_later_estimate(
    gateway: SessionGateway, fakes: RunningFakes
) -> None:
    gateway.record_plan_prediction(_prediction(1))
    planning = gateway.platform_planning
    assert planning is not None
    estimating = planning.client
    planning.client = _client(fakes, project_id=OTHER_PROJECT_ID)
    gateway.refresh_planning()
    planning.client = estimating

    projection = _estimate(gateway, 1)

    assert projection.services is not None
    assert (projection.services.budgets, projection.services.estimates) == (
        "refused",
        "available",
    )
    assert [(item.code, item.subject) for item in projection.outcomes] == [
        ("HW-PLAN-002", "budget service")
    ]


def test_damaged_planning_records_need_recovery_in_every_interface(
    gateway: SessionGateway,
) -> None:
    gateway.record_plan_prediction(_prediction(1))
    journal = gateway.project.state_root / "planning.jsonl"
    journal.write_text(journal.read_text("utf-8").replace("cohort-analysis", "cohort-a", 1))
    with journal.open("a", encoding="utf-8") as file:
        file.write('{"schema_version": "heartwood.planning-entry.v1", "kind": "unknown"}\n')

    with pytest.raises(PlanningStateError):
        gateway.planning()
    response = RestGateway(gateway).handle(RestRequest("GET", "/project/planning"))
    terminal = InteractiveSession(gateway, session_id="planning").submit("/plan")

    assert response.status_code == 409
    assert terminal.error
    assert terminal.message == "Persisted planning record is invalid"


def test_correction_rechecks_evidence_and_cites_one_historical_observation(
    tmp_path: Path, clock: _Clock
) -> None:
    example = json.loads((_EXAMPLES / "planning-projection.json").read_text())
    estimate = _record(
        PlatformEstimate, **example["plans"][0]["revisions"][0]["overview"]["estimates"][0]
    )
    gateway = _gateway(
        tmp_path, PlatformPlanningBinding(_LAUNCH, _ScriptedClient(answer=estimate), clock)
    )
    try:
        original = _prediction(1)
        gateway.record_plan_prediction(original)
        _estimate(gateway, 1)
        _approve(gateway, estimate)
        planner = gateway.platform_planning
        assert planner is not None
        for status, minute in (("running", 6), ("completed", 7)):
            planner.link_platform_record(
                _record(
                    PlatformOperationObservation,
                    project_context_id=_LAUNCH.project_context_id,
                    operation_id="op-explore",
                    service_id="synthetic-jobs",
                    backend_operation_ref="run-2",
                    observed_at=f"2026-07-01T00:0{minute}:00Z",
                    status=status,
                    platform_record_ref=f"synthetic-audit:run-2/{minute}",
                )
            )
        running, completed = gateway.planning().plans[0].revisions[0].observation_evidence
        assert running.reference != completed.reference
        revised = _revised(original, 2)
        cited = revised.evidence[0].model_copy(
            update={"kind": "correction", "reference": running.reference}
        )
        view = gateway.record_plan_prediction(
            revised.model_copy(update={"evidence": (cited, *revised.evidence[1:])})
        )
        first, second = view.plans[0].revisions
        assert first.elements[0].review == "approved"
        assert first.overview.operations[0].status == "completed"
        assert second.elements[0].review == "requires-review"
        assert second.elements[0].approved_in is None
        assert second.observation_evidence == (running,)
        assert running.platform_record_ref == "synthetic-audit:run-2/6"
        assert (running.service_id, running.backend_operation_ref) == ("synthetic-jobs", "run-2")
        assert running.reference == second.overview.prediction.evidence[0].reference
        assert build_planning_spec(view).items == planning_lines(view)

        foreign = _LAUNCH.model_copy(update={"project_context_id": "other-context"})
        other = PlatformPlanning(
            PlatformPlanningBinding(foreign, _ScriptedClient(), clock),
            journal_path=gateway.project.state_root / "planning.jsonl",
            contains_file=gateway.project.contains,
            run_ids=set,
            agent_tools_unavailable=McpServerError("mcp-worker-required"),
        )
        evidence = tuple(
            item.model_copy(update={"project_context_id": "other-context"})
            for item in (cited, *original.evidence[1:])
        )
        with pytest.raises(PlanningRecordError, match="observation is not recorded"):
            other.record_prediction(
                original.model_copy(
                    update={"project_context_id": "other-context", "evidence": evidence}
                )
            )
    finally:
        gateway.stop()


@pytest.mark.parametrize("record_id", ["July pilot", "July @ pilot\n測定", "x" * 600])
def test_every_recorded_prediction_id_can_be_cited(
    tmp_path: Path, clock: _Clock, record_id: str
) -> None:
    gateway = _gateway(tmp_path, PlatformPlanningBinding(_LAUNCH, _ScriptedClient(), clock))
    try:
        wire = _prediction(1).model_dump(mode="json")
        wire["prediction"]["record_id"] = record_id
        first = _record(WorkloadPrediction, **wire)
        gateway.record_plan_prediction(first)
        correction = _revised(first, 2).model_dump(mode="json")
        correction["evidence"][0].update(kind="correction", reference=f"prediction:{record_id}@1")
        updated = gateway.record_plan_prediction(_record(WorkloadPrediction, **correction))
        assert (
            updated.plans[0].revisions[-1].overview.prediction.evidence[0].reference
            == f"prediction:{record_id}@1"
        )
    finally:
        gateway.stop()


@pytest.mark.parametrize(
    ("version", "damage", "message"),
    [
        ("v1", None, "earlier evidence references"),
        ("v1", "plan", "Persisted planning record is invalid"),
        ("v1", "evidence", "Persisted planning record is invalid"),
        ("v1", "reference", "Persisted planning record is invalid"),
        ("v1", "record", "Persisted planning record is invalid"),
        ("v2", None, "Persisted planning record is invalid"),
    ],
)
def test_legacy_reference_is_distinct_from_journal_corruption(
    tmp_path: Path, clock: _Clock, version: str, damage: str | None, message: str
) -> None:
    gateway = _gateway(tmp_path, PlatformPlanningBinding(_LAUNCH, _ScriptedClient(), clock))
    try:
        gateway.record_plan_prediction(_prediction(1))
        journal = gateway.project.state_root / "planning.jsonl"
        entry = json.loads(journal.read_bytes())
        entry["schema_version"] = f"heartwood.planning-entry.{version}"
        entry["record"]["evidence"][0]["reference"] = "sample.csv"
        if damage == "plan":
            del entry["record"]["plan"]
        elif damage == "evidence":
            entry["record"]["evidence"] = {}
        elif damage == "reference":
            entry["record"]["evidence"][0]["reference"] = " "
        elif damage == "record":
            entry["record"] = [entry["record"]]
        with journal.open("a") as file:
            file.write(json.dumps(entry) + "\n")
        before = journal.read_bytes()
        with pytest.raises(PlanningStateError, match=message):
            gateway.planning()
        with pytest.raises(PlanningStateError, match=message):
            gateway.record_plan_prediction(_prediction(2))
        assert journal.read_bytes() == before
    finally:
        gateway.stop()


def test_evidence_resolves_within_the_project(tmp_path: Path, clock: _Clock) -> None:
    gateway = _gateway(tmp_path, PlatformPlanningBinding(_LAUNCH, _ScriptedClient(), clock))
    try:
        gateway.planning()
        (gateway.project.root / "escape").symlink_to(tmp_path)
        store = ExperimentStore(gateway.project.state_root / "experiments.jsonl")
        event = start()
        store.append(event)
        store.append(after(event))
        original = _prediction(1)
        sample = original.evidence[-1]

        def with_reference(reference: str) -> WorkloadPrediction:
            evidence = (*original.evidence[:-1], sample.model_copy(update={"reference": reference}))
            return original.model_copy(update={"evidence": evidence})

        for reference in (
            "project://escape/report",
            f"experiment-run:{uuid4()}",
            "prediction:missing@1",
        ):
            with pytest.raises(PlanningRecordError):
                gateway.record_plan_prediction(with_reference(reference))
        gateway.record_plan_prediction(with_reference(f"experiment-run:{event.run_id}"))
        projection = gateway.record_plan_prediction(_prediction(2))
        lines = planning_lines(projection)
        assert any(f"experiment-run:{event.run_id}" in line for line in lines)
        assert any("prediction:cohort-prediction@1" in line for line in lines)
        assert build_planning_spec(projection).items == lines
    finally:
        gateway.stop()


def test_concurrent_writers_record_one_version_of_a_revision(tmp_path: Path, clock: _Clock) -> None:
    path = tmp_path / "planning.jsonl"
    binding = PlatformPlanningBinding(_LAUNCH, _ScriptedClient(), clock)
    writers = [
        PlatformPlanning(
            binding,
            journal_path=path,
            contains_file=ProjectContext(tmp_path).contains,
            run_ids=set,
            agent_tools_unavailable=McpServerError("mcp-worker-required"),
        )
        for _ in range(4)
    ]
    versions = [
        _prediction(1).model_copy(update={"uncertainty": f"Synthetic writer {index}."})
        for index in range(4)
    ]
    outcomes: list[str] = []

    def write(index: int) -> None:
        try:
            writers[index].record_prediction(versions[index])
            outcomes.append("recorded")
        except PlanningRecordError:
            outcomes.append("refused")

    threads = [Thread(target=write, args=(index,)) for index in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert sorted(outcomes) == ["recorded", "refused", "refused", "refused"]
    assert len(writers[0].projection().plans[0].revisions) == 1


def test_revisions_must_name_their_predecessor_and_keep_their_plan(
    gateway: SessionGateway,
) -> None:
    gateway.record_plan_prediction(_prediction(1))
    unchained = _revised(_prediction(1), 2).model_copy(update={"supersedes": None})
    other_plan = _revised(_prediction(1), 2).model_copy(
        update={"plan": _prediction(1).plan.model_copy(update={"record_id": "other-plan"})}
    )

    with pytest.raises(PlanningRecordError, match="must name"):
        gateway.record_plan_prediction(unchained)
    with pytest.raises(PlanningRecordError, match="keep its plan"):
        gateway.record_plan_prediction(other_plan)


def test_shared_comparison_identifies_alternatives_with_the_same_revision_and_profiles() -> None:
    data = json.loads((_EXAMPLES / "planning-projection.json").read_text("utf-8"))
    first, second = data["plans"][0]["comparison"]
    second.update(
        prediction={"record_id": "pilot", "revision": 1},
        runtime_profile_refs=first["runtime_profile_refs"],
    )
    view = PlanningProjection.model_validate_json(json.dumps(data))
    rows = [line for line in planning_lines(view) if line.startswith("  Compare")]
    assert len(rows) == 2
    assert rows[0].startswith(
        "  Compare prediction cohort-prediction, revision 1, "
        "estimate est-fd5a28fae8fd16a5: 24.7 USD"
    )
    assert rows[1].startswith(
        "  Compare prediction pilot, revision 1, estimate est-b2c74310e784c1ab: 22.5 USD"
    )
    assert build_planning_spec(view).items == planning_lines(view)


def test_shared_lines_repeat_what_each_revision_and_estimate_states() -> None:
    projection = PlanningProjection.model_validate_json(
        (_EXAMPLES / "planning-projection.json").read_text("utf-8")
    )

    lines = planning_lines(projection)

    second = lines[lines.index("  Revision 2: prediction cohort-prediction revision 2") :]
    uncertainty = (
        "    Uncertainty: Batch duration depends on input sizes not yet measured at full scale."
    )
    assert lines.count(uncertainty) == 2
    assert uncertainty in second
    assert any(line.startswith("      duration: expected 7200 seconds") for line in second)
    assert (
        lines.count(
            "      Pricing assumption: Synthetic list prices; no discounts or commitments apply."
        )
        == 3
    )


def test_shared_lines_show_component_cost_limitations(
    gateway: SessionGateway, fakes: RunningFakes
) -> None:
    fakes.budgets.estimate_kinds = frozenset({"exploration", "batch"})
    gateway.record_plan_prediction(_prediction(1))
    projection = _estimate(gateway, 1)

    lines = planning_lines(projection)

    component = lines.index("      Part: inference: unknown cost")
    limitation = "Limitation: The platform does not estimate inference work."
    assert lines[component + 1] == f"        {limitation}"
    assert f"      {limitation}" in lines
    assert build_planning_spec(projection).items == lines


def _hosted_deployment(
    tmp_path: Path, url: str, ca_file: Path, **planning: object
) -> ProjectDeployment:
    """Load a manifest with an identity and a planning service, as a hosted gateway does."""
    operator = tmp_path / "operator"
    operator.mkdir(mode=0o700, parents=True, exist_ok=True)
    secret = operator / "client-secret"
    secret.write_text("synthetic-client-secret\n", encoding="utf-8")
    secret.chmod(0o600)
    actor_key = operator / "actor-key"
    actor_key.write_text("synthetic-actor-key-0123456789abcdef\n", encoding="utf-8")
    actor_key.chmod(0o600)
    launch = operator / "launch-context.json"
    launch.write_text(_LAUNCH.model_dump_json(), encoding="utf-8")
    launch.chmod(0o600)
    workspace = tmp_path / "research"
    workspace.mkdir(exist_ok=True)
    (tmp_path / "protected").mkdir(mode=0o700, exist_ok=True)
    project_id = str(uuid4())
    manifest = operator / "deployment.toml"
    manifest.write_text(
        tomli_w.dumps(
            {
                "schema_version": "heartwood.project-deployment.v1",
                "project_id": project_id,
                "workspace": str(workspace),
                "state_root": str(tmp_path / "protected" / project_id),
                "policy": {"policy_id": "deployment", "platform_id": "generic"},
                "identity": {
                    "issuer": "https://id.synthetic.invalid/realms/research",
                    "client_id": "hw-proj-synthetic",
                    "client_secret_file": str(secret),
                    "actor_key_file": str(actor_key),
                    "subject": "synthetic-researcher",
                },
                "planning": {
                    "url": url,
                    "ca_file": str(ca_file),
                    "launch_context_file": str(launch),
                    "token_exchange": {"scope": "svc-control", "audience": BUDGETS_AUDIENCE},
                    **planning,
                },
            }
        ),
        encoding="utf-8",
    )
    manifest.chmod(0o600)
    return load_project_deployment(manifest, project_root=workspace, env={})


def test_a_hosted_gateway_plans_over_tls_with_an_exchanged_token(
    tmp_path: Path, fakes: RunningFakes
) -> None:
    platform = certificate_authority(tmp_path, "platform")
    other = certificate_authority(tmp_path, "other")
    requested: list[tuple[str, str]] = []

    def tokens(scope: str, audience: str) -> str:
        requested.append((scope, audience))
        return fakes.issuer.exchange(audience=audience)

    with serve_tls(fakes.budgets.app, tmp_path / "served", platform) as origin:
        deployment = _hosted_deployment(tmp_path, f"{origin}/mcp", platform[0])
        assert deployment.platform_launch == _LAUNCH
        gateway = SessionGateway(deployment=deployment, service_tokens=tokens)
        try:
            projection = gateway.refresh_planning()
            assert projection.services is not None
            assert (projection.services.budgets, projection.services.estimates) == (
                "available",
                "available",
            )
            gateway.record_plan_prediction(_prediction(1))
            (plan,) = _estimate(gateway, 1).plans
            (revision,) = plan.revisions
            assert revision.overview.estimates
        finally:
            gateway.stop()
        assert set(requested) == {("svc-control", BUDGETS_AUDIENCE)}

        # A service whose certificate comes from another authority is not trusted.
        untrusted = _hosted_deployment(tmp_path / "other", f"{origin}/mcp", other[0])
        gateway = SessionGateway(deployment=untrusted, service_tokens=tokens)
        try:
            projection = gateway.refresh_planning()
            assert projection.services is not None
            assert projection.services.budgets == "unavailable"
        finally:
            gateway.stop()


@pytest.mark.parametrize(
    ("answer", "status"),
    [
        (None, "unavailable"),
        (TokenExchangeRefusedError, "refused"),
        (AccessUnavailableError, "unavailable"),
    ],
)
def test_a_hosted_gateway_without_an_exchanged_token_calls_no_service(
    tmp_path: Path, fakes: RunningFakes, answer: type[Exception] | None, status: str
) -> None:
    platform = certificate_authority(tmp_path, "platform")

    def tokens(_scope: str, _audience: str) -> str | None:
        if answer is not None:
            raise answer
        return None

    with serve_tls(fakes.budgets.app, tmp_path / "served", platform) as origin:
        gateway = SessionGateway(
            deployment=_hosted_deployment(tmp_path, f"{origin}/mcp", platform[0]),
            service_tokens=tokens,
        )
        try:
            projection = gateway.refresh_planning()
        finally:
            gateway.stop()
    assert projection.services is not None
    assert projection.services.budgets == status


def test_the_planning_table_requires_https_and_a_gateway_identity(tmp_path: Path) -> None:
    platform = certificate_authority(tmp_path, "platform")
    with pytest.raises(ProjectStateError, match="HTTPS"):
        _hosted_deployment(tmp_path / "plain", "http://127.0.0.1:8080/mcp", platform[0])
    with pytest.raises(ProjectStateError, match="private address"):
        _hosted_deployment(tmp_path / "private", "https://10.96.0.12:8443/mcp", platform[0])
    assert _hosted_deployment(
        tmp_path / "cluster", "https://10.96.0.12:8443/mcp", platform[0], private_address=True
    ).planning
    deployment = _hosted_deployment(
        tmp_path / "bound", "https://10.96.0.12/mcp", platform[0], private_address=True
    )
    with pytest.raises(ValueError, match="gateway identity"):
        SessionGateway(deployment=deployment)


def test_a_hosted_gateway_exchanges_no_token_for_an_unapproved_address(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    platform = certificate_authority(tmp_path, "platform")
    # The service name resolves to a cluster address.
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *_args, **_kwargs: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.96.0.12", 0))],
    )
    requested: list[str] = []

    def tokens(_scope: str, audience: str) -> str | None:
        requested.append(audience)
        return None

    url = "https://control.synthetic.invalid/mcp"
    outcomes = {}
    for private_address in (False, True):
        gateway = SessionGateway(
            deployment=_hosted_deployment(
                tmp_path / str(private_address), url, platform[0], private_address=private_address
            ),
            service_tokens=tokens,
        )
        try:
            services = gateway.refresh_planning().services
        finally:
            gateway.stop()
        assert services is not None
        outcomes[private_address] = (services.budgets, list(requested))
    # Without the opt-in no token is exchanged; with it the exchange is the next step.
    assert outcomes == {
        False: ("unavailable", []),
        True: ("unavailable", [BUDGETS_AUDIENCE]),
    }


def test_a_planning_deployment_rejects_an_unusable_certificate_bundle(tmp_path: Path) -> None:
    authority = tmp_path / "planning-ca.pem"
    authority.write_text("incomplete synthetic certificate bundle\n")
    authority.chmod(0o600)
    with pytest.raises(ProjectStateError) as refused:
        _hosted_deployment(tmp_path, "https://control.synthetic.invalid/mcp", authority)
    assert (
        str(refused.value) == "HW-DEPLOY-001: the planning certificate authority file is unusable"
    )


def test_a_planning_deployment_requires_a_valid_launch_context(tmp_path: Path) -> None:
    authority, _ = certificate_authority(tmp_path, "platform")
    launch = tmp_path / "partial-launch.json"
    launch.write_text('{"project_id": "incomplete-context"}')
    launch.chmod(0o600)
    with pytest.raises(ProjectStateError) as refused:
        _hosted_deployment(
            tmp_path,
            "https://control.synthetic.invalid/mcp",
            authority,
            launch_context_file=str(launch),
        )
    assert str(refused.value) == "HW-DEPLOY-001: the platform launch context file is unusable"
