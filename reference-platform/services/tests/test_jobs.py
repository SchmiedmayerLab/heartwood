# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""The job service over MCP, against a deterministic TES executor."""

from __future__ import annotations

import itertools
import json
import logging
import sqlite3
import threading
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest
from fakes import SigningKey
from heartwood_platform.common.tokens import ResearcherTokens
from heartwood_platform.control.budgets import Allocation
from heartwood_platform.jobs import app
from heartwood_platform.jobs.app import MCP_PATH, UNAVAILABLE, create_jobs_app
from heartwood_platform.jobs.objects import DRS_ID, ObjectNotFoundError
from heartwood_platform.jobs.platform import (
    BudgetAmount,
    ControlBudgets,
    JobSettlement,
    JobUsage,
    NoSessionError,
    NotAMemberError,
)
from heartwood_platform.jobs.records import Records
from heartwood_platform.jobs.service import (
    OPERATION_TAG,
    SCHEDULING_REPORT_SECONDS,
    JobService,
    ProjectPolicy,
    ServiceSettings,
)
from heartwood_platform.jobs.tes import (
    TERMINAL,
    TaskFilter,
    TaskNotFoundError,
    TesExecutor,
    TesExecutorLog,
    TesServiceInfo,
    TesTask,
    TesTaskList,
    TesTaskLog,
    TesTaskView,
    View,
)
from starlette.testclient import TestClient
from test_control_app import Platform

from heartwood.schemas import (
    PlatformOperationCapabilities,
    PlatformOperationObservation,
    PlatformOperationProposal,
)

ISSUER = "https://keycloak.example.test/realms/heartwood"
AUDIENCE = "heartwood-jobs"
ALICE = "0b9f5d1e-7c64-4f0e-9d53-6f6f3f0f1a01"
BOB = "0b9f5d1e-7c64-4f0e-9d53-6f6f3f0f1a02"
CAROL = "0b9f5d1e-7c64-4f0e-9d53-6f6f3f0f1a03"
IMAGE = "registry.example.test/task@sha256:" + "a" * 64
_ACCEPT = {"Accept": "application/json, text/event-stream"}
_START = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)
_DEADLINE = 600


@dataclass
class _Task:
    task: TesTask
    state: str = "QUEUED"
    logs: tuple[TesTaskLog, ...] = ()
    created: datetime = _START


@dataclass
class FakeExecutor:
    """A TES executor in memory, with paging, lost replies and refusals."""

    tasks: dict[str, _Task] = field(default_factory=dict)
    cancelled: list[str] = field(default_factory=list)
    # "lost": the task is created and the reply times out; "refused": HTTP 400;
    # "unreachable": the connection fails before anything is created.
    failure: str | None = None
    page_size: int = 2
    clock: Callable[[], datetime] = lambda: _START
    _ids: Iterator[int] = field(default_factory=itertools.count)

    def service_info(self) -> TesServiceInfo:
        return TesServiceInfo(id="fake", name="fake executor")

    def create(self, task: TesTask) -> str:
        if self.failure == "unreachable":
            raise httpx.ConnectError("unreachable")
        if self.failure == "refused":
            request = httpx.Request("POST", "https://executor/v1/tasks")
            raise httpx.HTTPStatusError(
                "refused", request=request, response=httpx.Response(400, request=request)
            )
        identifier = f"task-{next(self._ids):04d}"
        self.tasks[identifier] = _Task(task, created=self.clock())
        if self.failure == "lost":
            raise httpx.ReadTimeout("lost reply")
        return identifier

    def get(self, task_id: str, view: View = "BASIC") -> TesTaskView:
        found = self.tasks.get(task_id)
        if found is None:
            raise TaskNotFoundError
        return TesTaskView(
            id=task_id,
            state=found.state,  # type: ignore[arg-type]
            tags=found.task.tags,
            creation_time=found.created.isoformat(),
            logs=found.logs if view == "FULL" else None,
        )

    def list(
        self, page_token: str | None = None, view: View = "BASIC", filters: TaskFilter | None = None
    ) -> TesTaskList:
        chosen = filters or TaskFilter()
        identifiers = [
            identifier
            for identifier, item in sorted(self.tasks.items())
            if (chosen.state is None or item.state == chosen.state)
            and (chosen.tag_key is None or item.task.tags.get(chosen.tag_key) == chosen.tag_value)
        ]
        # Like Funnel, a page token is the last identifier of the previous page.
        remaining = [item for item in identifiers if page_token is None or item > page_token]
        page = remaining[: self.page_size]
        return TesTaskList(
            tasks=tuple(self.get(item, view) for item in page),
            next_page_token=page[-1] if len(remaining) > self.page_size else None,
        )

    def cancel(self, task_id: str) -> None:
        found = self.tasks.get(task_id)
        if found is None:
            raise TaskNotFoundError
        self.cancelled.append(task_id)
        if found.state not in TERMINAL:
            found.state = "CANCELED"

    def advance(self, task_id: str, state: str, *logs: TesTaskLog) -> None:
        self.tasks[task_id].state = state
        self.tasks[task_id].logs = logs


@dataclass
class FakeObjects:
    """The objects of each project, and the expiry of each URL handed out."""

    objects: dict[str, set[str]] = field(
        default_factory=lambda: {"demo": {"cohort.data.csv"}, "other": {"panel.data.csv"}}
    )
    expiries: list[tuple[str, int]] = field(default_factory=list)

    def input_url(self, project: str, object_id: str, expires: int) -> str:
        if DRS_ID.fullmatch(object_id) is None or object_id not in self.objects[project]:
            raise ObjectNotFoundError
        self.expiries.append(("input", expires))
        return f"https://store.example.test/{project}/{object_id}?signature=input"

    def output_url(self, project: str, operation_id: str, name: str, expires: int) -> str:
        self.expiries.append(("output", expires))
        return f"https://store.example.test/{project}/results/{operation_id}/{name}?signature=out"

    def output_location(self, project: str, operation_id: str) -> str:
        return f"s3://hw-project-{project}/results/{operation_id}/"


class FakeContexts:
    """Alice is a member of demo and other, Bob and Carol of demo; Bob has no session."""

    def context(self, subject: str, project: str) -> str:
        members = {"demo": {ALICE, BOB, CAROL}, "other": {ALICE}}
        if subject not in members.get(project, set()):
            raise NotAMemberError
        if subject == BOB:
            raise NoSessionError
        return f"session-{project}"


class Jobs:
    """The job service with two projects; ``other`` holds a GPU entitlement and no budget."""

    def __init__(self, directory: Path) -> None:
        self.now = _START
        self.key = SigningKey()
        self.executors = {"demo": FakeExecutor(), "other": FakeExecutor()}
        self.objects = FakeObjects()
        self.control = Platform(directory)

        def call_control(request: httpx.Request) -> httpx.Response:
            response = self.control.client.request(
                request.method,
                request.url.path,
                content=request.content,
                headers=dict(request.headers),
            )
            return httpx.Response(response.status_code, content=response.content)

        self.budgets = ControlBudgets(
            httpx.Client(
                base_url="https://control.test", transport=httpx.MockTransport(call_control)
            ),
            lambda: "jobs-token",
        )
        policy = ProjectPolicy(
            gpu=False, max_cpu_cores=4, max_ram_gb=8, max_disk_gb=10, max_runtime_seconds=7200
        )
        for executor in self.executors.values():
            executor.clock = lambda: self.now
        executors: dict[str, TesExecutor] = dict(self.executors)
        self.service = JobService(
            Records(directory / "jobs.sqlite3"),
            executors,
            {"demo": policy, "other": ProjectPolicy(**{**policy.__dict__, "gpu": True})},
            self.objects,
            self.budgets,
            ServiceSettings(
                images=frozenset({IMAGE}),
                start_deadline_seconds=_DEADLINE,
                cpu_profile="synthetic-batch-small",
                gpu_profile="synthetic-batch-gpu",
                drs_host="heartwood-data.example.test",
            ),
            clock=lambda: self.now,
        )
        self.app = create_jobs_app(
            self.service, ResearcherTokens(ISSUER, AUDIENCE, self.key.key_set), FakeContexts()
        )

    def headers(self, subject: str = ALICE, project: str = "demo") -> dict[str, str]:
        token = self.key.token(iss=ISSUER, aud=AUDIENCE, sub=subject, azp=f"hw-proj-{project}")
        return {"Authorization": f"Bearer {token}", **_ACCEPT}

    def call(
        self,
        client: TestClient,
        tool: str,
        arguments: dict[str, Any],
        headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        response = client.post(
            MCP_PATH,
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": tool, "arguments": arguments},
            },
            headers=headers or self.headers(),
        )
        assert response.status_code == 200, response.text
        result = response.json()["result"]
        assert isinstance(result, dict)
        return result

    def observe(
        self,
        client: TestClient,
        tool: str,
        arguments: dict[str, Any],
        **kwargs: Any,  # noqa: ANN401
    ) -> PlatformOperationObservation:
        result = self.call(client, tool, arguments, **kwargs)
        assert result["isError"] is False, result
        return PlatformOperationObservation.model_validate_json(
            json.dumps(result["structuredContent"])
        )

    def error(self, client: TestClient, tool: str, arguments: dict[str, Any], **kwargs: Any) -> str:  # noqa: ANN401
        result = self.call(client, tool, arguments, **kwargs)
        assert result["isError"] is True, result
        return str(result["content"][0]["text"])


def task(operation_id: str = "op-1", project: str = "demo", **changes: Any) -> dict[str, Any]:  # noqa: ANN401
    return {
        "project_id": project,
        "operation_id": operation_id,
        "name": "count rows",
        "image": IMAGE,
        "command": ["sh", "-c", "wc -l < /inputs/cohort.csv > /outputs/count.txt"],
        "resources": {"cpu_cores": 2, "ram_gb": 1, "max_runtime_seconds": 600},
        "inputs": [{"object_id": "cohort.data.csv", "path": "/inputs/cohort.csv"}],
        "outputs": [{"name": "count.txt", "path": "/outputs/count.txt"}],
        **changes,
    }


@pytest.fixture
def jobs(tmp_path: Path) -> Iterator[tuple[Jobs, TestClient]]:
    service = Jobs(tmp_path)
    with TestClient(service.app) as client:
        yield service, client


def test_tools_declare_the_four_annotations(jobs: tuple[Jobs, TestClient]) -> None:
    service, client = jobs
    response = client.post(
        MCP_PATH,
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        headers=service.headers(),
    )
    tools = {tool["name"]: tool["annotations"] for tool in response.json()["result"]["tools"]}
    hints = ("readOnlyHint", "destructiveHint", "idempotentHint", "openWorldHint")
    assert {name: tuple(value[hint] for hint in hints) for name, value in tools.items()} == {
        "describe_operations": (True, False, True, False),
        "propose_task": (True, False, True, False),
        "get_task": (True, False, True, False),
        "create_task": (False, False, True, False),
        "cancel_task": (False, True, True, False),
    }


def test_discovery_reports_operations_and_the_gpu_entitlement(
    jobs: tuple[Jobs, TestClient],
) -> None:
    service, client = jobs
    for project, status in (("demo", "not-permitted"), ("other", "available")):
        result = service.call(
            client,
            "describe_operations",
            {"project_id": project},
            headers=service.headers(project=project),
        )
        declared = PlatformOperationCapabilities.model_validate_json(
            json.dumps(result["structuredContent"])
        )
        assert [item.operation for item in declared.operations] == [
            "submit",
            "status",
            "cancel",
            "proposal",
        ]
        assert declared.optional_capabilities[0].status == status


def test_a_proposal_shows_limits_data_scope_and_destination_and_submits_nothing(
    jobs: tuple[Jobs, TestClient],
) -> None:
    service, client = jobs
    arguments = {
        key: value for key, value in task().items() if key not in {"project_id", "operation_id"}
    }
    result = service.call(
        client,
        "propose_task",
        {"project_id": "demo", "tool": "create_task", "arguments": arguments},
    )
    proposal = PlatformOperationProposal.model_validate_json(
        json.dumps(result["structuredContent"])
    )
    assert any("0.18" in item and "demo-compute" in item for item in proposal.limitations)
    assert service.control.ledger.balances("demo")[0].reserved == 0
    assert proposal.runtime_profile_ref == "synthetic-batch-small"
    assert {item.metric: item.maximum for item in proposal.resource_limits} == {
        "cpu": "2",
        "memory": "1",
        "disk": "1",
        "duration": "600",
    }
    assert (
        proposal.data_scope == "Project objects drs://heartwood-data.example.test/cohort.data.csv"
    )
    assert "s3://hw-project-demo/results/" in proposal.destination
    assert service.executors["demo"].tasks == {}
    # A GPU request outside the entitlement is described with its denial.
    arguments["resources"] = {"gpu_count": 1, "gpu_type": "nvidia-l4"}
    result = service.call(
        client,
        "propose_task",
        {"project_id": "demo", "tool": "create_task", "arguments": arguments},
    )
    proposal = PlatformOperationProposal.model_validate_json(
        json.dumps(result["structuredContent"])
    )
    assert proposal.runtime_profile_ref == "synthetic-batch-gpu"
    assert any("no GPU entitlement" in item for item in proposal.limitations)


def test_a_repeated_operation_identifier_returns_the_existing_task(
    jobs: tuple[Jobs, TestClient],
) -> None:
    service, client = jobs
    first = service.observe(client, "create_task", task())
    second = service.observe(client, "create_task", task())

    assert first.status == second.status == "queued"
    assert first.backend_operation_ref == second.backend_operation_ref == "task-0000"
    assert first.project_context_id == "session-demo"
    assert len(service.executors["demo"].tasks) == 1
    created = service.executors["demo"].tasks["task-0000"].task
    assert created.tags == {OPERATION_TAG: "op-1"}
    assert [item.path for item in created.inputs] == ["/inputs/cohort.csv"]
    # Different content under the same identifier is a conflict and starts nothing.
    changed = task(command=["true"])
    assert "conflict" in service.error(client, "create_task", changed)
    assert len(service.executors["demo"].tasks) == 1


def test_urls_expire_shortly_after_the_task_needs_them(jobs: tuple[Jobs, TestClient]) -> None:
    service, client = jobs
    service.observe(client, "create_task", task())
    assert service.objects.expiries == [("input", _DEADLINE + 360), ("output", _DEADLINE + 960)]


@pytest.mark.parametrize(
    ("headers", "project", "message"),
    [
        ({"subject": ALICE, "project": "other"}, "demo", "not the project of the token"),
        ({"subject": BOB, "project": "other"}, "other", "not a member"),
        ({"subject": BOB, "project": "demo"}, "demo", "no session"),
    ],
)
def test_calls_for_another_project_or_without_membership_are_refused(
    jobs: tuple[Jobs, TestClient], headers: dict[str, str], project: str, message: str
) -> None:
    service, client = jobs
    for tool, arguments in (
        ("create_task", task(project=project)),
        ("get_task", {"project_id": project, "operation_id": "op-1"}),
        ("describe_operations", {"project_id": project}),
    ):
        assert message in service.error(client, tool, arguments, headers=service.headers(**headers))
    assert all(not executor.tasks for executor in service.executors.values())


def test_an_unavailable_control_service_is_logged_by_name(
    jobs: tuple[Jobs, TestClient],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    service, client = jobs

    def unavailable(*_: object) -> str:
        request = httpx.Request("POST", "https://control.test/v1/projects/demo/launch-context")
        raise httpx.HTTPStatusError(
            "bad gateway", request=request, response=httpx.Response(502, request=request)
        )

    monkeypatch.setattr(FakeContexts, "context", unavailable)
    with caplog.at_level(logging.WARNING, logger=app.__name__):
        assert service.error(client, "describe_operations", {"project_id": "demo"}) == UNAVAILABLE
    assert [record.getMessage() for record in caplog.records if record.name == app.__name__] == [
        "the control service is unavailable: HTTPStatusError with HTTP status 502"
    ]


def test_an_unavailable_store_is_logged_by_host_without_its_presigned_url(
    jobs: tuple[Jobs, TestClient],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    service, client = jobs

    def unavailable(*_: object) -> str:
        request = httpx.Request("HEAD", "https://store.example.test/demo/x?X-Amz-Signature=sig")
        raise httpx.ReadTimeout("no reply", request=request)

    monkeypatch.setattr(service.objects, "input_url", unavailable)
    with caplog.at_level(logging.WARNING, logger=app.__name__):
        assert service.error(client, "create_task", task()) == UNAVAILABLE
    assert [record.getMessage() for record in caplog.records if record.name == app.__name__] == [
        "the component at store.example.test is unavailable: ReadTimeout"
    ]


def test_an_unavailable_component_without_a_request_is_logged_as_such(
    jobs: tuple[Jobs, TestClient],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    service, client = jobs

    def unavailable(*_: object) -> str:
        raise httpx.DecodingError("invalid reply")

    monkeypatch.setattr(service.objects, "input_url", unavailable)
    with caplog.at_level(logging.WARNING, logger=app.__name__):
        assert service.error(client, "create_task", task()) == UNAVAILABLE
    assert [record.getMessage() for record in caplog.records if record.name == app.__name__] == [
        "a platform component is unavailable: DecodingError"
    ]


@pytest.mark.parametrize(
    "claims",
    [{"aud": "heartwood-control"}, {"azp": "heartwood-cli"}, {"exp": 1}, {"iss": "https://x"}],
)
def test_tokens_for_another_service_or_without_a_project_are_refused(
    jobs: tuple[Jobs, TestClient], claims: dict[str, Any]
) -> None:
    service, client = jobs
    token = service.key.token(**{"iss": ISSUER, "aud": AUDIENCE, "sub": ALICE, **claims})
    response = client.post(
        MCP_PATH,
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        headers={"Authorization": f"Bearer {token}", **_ACCEPT},
    )
    assert response.status_code == 401


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"resources": {"gpu_count": 1}}, "no GPU entitlement"),
        ({"image": "registry.example.test/other@sha256:" + "b" * 64}, "image is not one"),
        ({"resources": {"cpu_cores": 8}}, "limit for CPU cores"),
        ({"resources": {"max_runtime_seconds": 86400}}, "limit for run time"),
        ({"inputs": [{"object_id": "panel.data.csv", "path": "/inputs/p.csv"}]}, "no object"),
    ],
)
def test_requests_outside_entitlements_limits_or_project_data_are_denied(
    jobs: tuple[Jobs, TestClient], changes: dict[str, Any], reason: str
) -> None:
    service, client = jobs
    observed = service.observe(client, "create_task", task(**changes))

    assert observed.status == "denied"
    assert any(reason in item for item in observed.limitations)
    assert service.executors["demo"].tasks == {}
    assert service.control.ledger.held("job/demo/op-1") is None
    # The refusal is the operation's outcome: repeating it reports the same denial.
    assert service.observe(client, "create_task", task(**changes)).status == "denied"


def test_a_budget_without_availability_denies_the_task(jobs: tuple[Jobs, TestClient]) -> None:
    service, client = jobs
    observed = service.observe(
        client,
        "create_task",
        task(project="other", inputs=[{"object_id": "panel.data.csv", "path": "/inputs/p.csv"}]),
        headers=service.headers(project="other"),
    )
    assert observed.status == "denied"
    assert observed.limitations == ("The project has no budget other-compute.",)
    assert service.executors["other"].tasks == {}


@pytest.mark.parametrize(
    "tags", [{"_WORKER_SA": "funnel-server"}, {"heartwood-operation": "other"}, {"bad key": "x"}]
)
def test_reserved_and_invalid_task_tags_are_rejected(
    jobs: tuple[Jobs, TestClient], tags: dict[str, str]
) -> None:
    service, client = jobs
    assert "invalid task arguments" in service.error(client, "create_task", task(tags=tags))
    assert service.executors["demo"].tasks == {}


@pytest.mark.parametrize(
    "changes",
    [
        {"inputs": [{"object_id": "cohort.data.csv", "path": "/inputs/../etc/passwd"}]},
        {"outputs": [{"name": "count.txt", "path": "/tmp/count.txt"}]},
        {"outputs": [{"name": "../count.txt", "path": "/outputs/count.txt"}]},
        {"inputs": [{"object_id": "s3://bucket/key", "path": "/inputs/x"}]},
        {"command": []},
    ],
)
def test_malformed_requests_are_refused(
    jobs: tuple[Jobs, TestClient], changes: dict[str, Any]
) -> None:
    service, client = jobs
    service.error(client, "create_task", task(**changes))
    assert service.executors["demo"].tasks == {}


def test_a_completed_task_settles_its_reservation_with_its_run_time(
    jobs: tuple[Jobs, TestClient],
) -> None:
    service, client = jobs
    service.observe(client, "create_task", task())
    held = service.control.ledger.held("job/demo/op-1")
    assert held is not None
    assert held.amount == Decimal("0.18")
    executor = service.executors["demo"]
    executor.advance("task-0000", "RUNNING")
    started = _START
    service.now = started + timedelta(seconds=20)
    assert (
        service.observe(client, "get_task", {"project_id": "demo", "operation_id": "op-1"}).status
        == "running"
    )
    service.now = started + timedelta(seconds=30)
    log = TesTaskLog(
        start_time=started.isoformat(),
        end_time=(started + timedelta(seconds=25)).isoformat(),
        logs=(TesExecutorLog(exit_code=0),),
    )
    executor.advance("task-0000", "COMPLETE", log)
    observed = service.observe(client, "get_task", {"project_id": "demo", "operation_id": "op-1"})

    assert observed.status == "completed"
    balance = service.control.ledger.balances("demo")[0]
    assert balance.reserved == 0
    assert balance.spent == Decimal("0.0075")
    assert any("for 25 seconds of run time" in item for item in observed.limitations)


def test_an_identifier_reported_before_it_arrived_is_failed_for_good(
    jobs: tuple[Jobs, TestClient],
) -> None:
    service, client = jobs
    observed = service.observe(client, "get_task", {"project_id": "demo", "operation_id": "late"})
    assert observed.status == "failed"
    assert "not received" in service.error(client, "create_task", task("late"))
    assert service.executors["demo"].tasks == {}


def test_a_task_that_does_not_start_in_time_is_cancelled_and_failed(
    jobs: tuple[Jobs, TestClient],
) -> None:
    service, client = jobs
    service.observe(client, "create_task", task())
    status = {"project_id": "demo", "operation_id": "op-1"}
    # The service waits beyond the deadline for the executor's report of an unscheduled task.
    service.now = _START + timedelta(seconds=_DEADLINE + SCHEDULING_REPORT_SECONDS)
    assert service.observe(client, "get_task", status).status == "queued"
    assert service.executors["demo"].cancelled == []
    service.now = _START + timedelta(seconds=_DEADLINE + SCHEDULING_REPORT_SECONDS + 1)
    observed = service.observe(client, "get_task", status)

    assert observed.status == "failed"
    waited = _DEADLINE + SCHEDULING_REPORT_SECONDS
    assert observed.limitations[0] == f"The task did not start within {waited} seconds."
    assert service.executors["demo"].cancelled == ["task-0000"]
    balance = service.control.ledger.balances("demo")[0]
    assert balance.reserved == balance.spent == 0


def test_a_task_past_its_run_time_limit_is_cancelled_and_failed(
    jobs: tuple[Jobs, TestClient],
) -> None:
    service, client = jobs
    service.observe(client, "create_task", task())
    service.executors["demo"].advance("task-0000", "RUNNING")
    service.observe(client, "get_task", {"project_id": "demo", "operation_id": "op-1"})
    service.now = _START + timedelta(seconds=601)
    observed = service.observe(client, "get_task", {"project_id": "demo", "operation_id": "op-1"})

    assert observed.status == "failed"
    assert "run time limit of 600 seconds" in observed.limitations[0]
    assert service.executors["demo"].cancelled == ["task-0000"]


def test_a_lost_creation_reply_is_found_again_by_the_operation_tag(
    jobs: tuple[Jobs, TestClient],
) -> None:
    service, client = jobs
    executor = service.executors["demo"]
    executor.failure = "lost"
    executor.tasks = {
        f"task-x{index}": _Task(
            TesTask.model_validate(
                {
                    "name": "other",
                    "resources": {"cpu_cores": 1, "ram_gb": 1},
                    "executors": [{"image": IMAGE, "command": ["true"]}],
                    "tags": {OPERATION_TAG: f"before-{index}"},
                }
            ),
            "COMPLETE",
        )
        for index in range(3)
    }
    assert service.observe(client, "create_task", task()).status == "submitted"
    executor.failure = None

    # A repetition finds the task on a later page instead of creating a second one.
    observed = service.observe(client, "create_task", task())
    assert observed.status == "queued"
    assert observed.backend_operation_ref == "task-0000"
    assert len(executor.tasks) == 4


def test_a_submission_that_never_reached_the_executor_fails_after_the_grace_period(
    jobs: tuple[Jobs, TestClient],
) -> None:
    service, client = jobs
    service.executors["demo"].failure = "unreachable"
    assert service.observe(client, "create_task", task()).status == "submitted"
    service.executors["demo"].failure = None
    service.now = _START + timedelta(seconds=121)
    observed = service.observe(client, "get_task", {"project_id": "demo", "operation_id": "op-1"})

    assert observed.status == "failed"
    assert observed.limitations[0] == "The executor did not accept the task."
    assert service.executors["demo"].tasks == {}
    assert service.control.ledger.held("job/demo/op-1") is None


def test_reconciliation_cancels_tasks_that_no_operation_recorded(
    jobs: tuple[Jobs, TestClient],
) -> None:
    service, client = jobs
    service.observe(client, "create_task", task())
    executor = service.executors["demo"]
    # A task created around the job service, as a compromised worker could.
    stray = executor.create(
        TesTask.model_validate(
            {
                "name": "stray",
                "resources": {"cpu_cores": 1, "ram_gb": 1},
                "executors": [{"image": IMAGE, "command": ["true"]}],
            }
        )
    )
    forged = executor.create(
        TesTask.model_validate(
            {
                "name": "forged",
                "resources": {"cpu_cores": 1, "ram_gb": 1},
                "executors": [{"image": IMAGE, "command": ["true"]}],
                "tags": {OPERATION_TAG: "op-1"},
            }
        )
    )

    assert service.service.reconcile("demo") == [stray, forged]
    assert executor.tasks["task-0000"].state == "QUEUED"
    assert service.service.reconcile("demo") == []


@pytest.mark.parametrize(
    ("state", "logs", "expected"),
    [
        (
            "EXECUTOR_ERROR",
            ("OOMKilled",),
            137,
        ),
        ("EXECUTOR_ERROR", (), 137),
        ("EXECUTOR_ERROR", (), 3),
        ("SYSTEM_ERROR", ("download failed url='https://store/x?X-Amz-Signature=secret'",), None),
        ("SYSTEM_ERROR", ("execution owner Pod abc is missing",), None),
        (
            "SYSTEM_ERROR",
            (
                "level='error' msg='Kubernetes job in FAILED state' "
                "error='worker pod scheduling timed out'",
            ),
            None,
        ),
    ],
)
def test_failures_are_explained_without_passing_on_executor_logs(
    jobs: tuple[Jobs, TestClient], state: str, logs: tuple[str, ...], expected: int | None
) -> None:
    service, client = jobs
    service.observe(client, "create_task", task())
    attempt = TesTaskLog(system_logs=logs, logs=(TesExecutorLog(exit_code=expected),))
    service.executors["demo"].advance("task-0000", state, attempt)
    observed = service.observe(client, "get_task", {"project_id": "demo", "operation_id": "op-1"})

    assert observed.status == "failed"
    text = " ".join(observed.limitations)
    assert "secret" not in text
    assert "abc" not in text
    if "OOMKilled" in logs:
        assert "ran out of memory" in text
    elif expected == 137:
        assert "deleted or evicted" in text
    elif expected == 3:
        assert "exited with code 3" in text
    elif "download" in logs[0]:
        assert "input could not be downloaded" in text
    elif "scheduling timed out" in logs[0]:
        assert "The task's worker could not be scheduled on any node" in text
    else:
        assert "worker of the task was lost" in text


def test_observed_states_only_move_forward(jobs: tuple[Jobs, TestClient]) -> None:
    service, client = jobs
    service.observe(client, "create_task", task())
    executor = service.executors["demo"]
    executor.advance("task-0000", "RUNNING")
    service.observe(client, "get_task", {"project_id": "demo", "operation_id": "op-1"})
    executor.advance("task-0000", "QUEUED")
    observed = service.observe(client, "get_task", {"project_id": "demo", "operation_id": "op-1"})
    assert observed.status == "running"


def test_cancellation_is_its_own_operation_and_reports_what_it_observed(
    jobs: tuple[Jobs, TestClient],
) -> None:
    service, client = jobs
    service.observe(client, "create_task", task())
    service.executors["demo"].advance("task-0000", "RUNNING")
    arguments = {"project_id": "demo", "operation_id": "cancel-1", "target_operation_id": "op-1"}

    observed = service.observe(client, "cancel_task", arguments)

    assert observed.status == "completed"
    assert observed.backend_operation_ref == "task-0000"
    assert observed.limitations == ("Cancellation of op-1 observed TES state CANCELED.",)
    target = service.observe(client, "get_task", {"project_id": "demo", "operation_id": "op-1"})
    assert target.status == "cancelled"
    # Repeating it observes the same outcome; the status tool reports it too.
    assert service.observe(client, "cancel_task", arguments) == observed
    status = service.observe(client, "get_task", {"project_id": "demo", "operation_id": "cancel-1"})
    assert status.status == "completed"
    assert service.executors["demo"].cancelled == ["task-0000"]
    # Another target under the same identifier is a conflict.
    assert "conflict" in service.error(
        client, "cancel_task", {**arguments, "target_operation_id": "op-2"}
    )


def test_cancelling_finished_or_unknown_work(jobs: tuple[Jobs, TestClient]) -> None:
    service, client = jobs
    service.observe(client, "create_task", task())
    service.executors["demo"].advance("task-0000", "COMPLETE")
    observed = service.observe(
        client,
        "cancel_task",
        {"project_id": "demo", "operation_id": "c", "target_operation_id": "op-1"},
    )
    assert observed.limitations == ("Cancellation of op-1 observed TES state COMPLETE.",)
    assert service.executors["demo"].cancelled == []
    for target in ("missing", "c"):
        arguments = {
            "project_id": "demo",
            "operation_id": f"c-{target}",
            "target_operation_id": target,
        }
        assert "operation not found" in service.error(client, "cancel_task", arguments)


def test_another_projects_operation_cannot_be_observed_or_cancelled(
    jobs: tuple[Jobs, TestClient],
) -> None:
    service, client = jobs
    service.observe(client, "create_task", task())
    other = service.headers(project="other")
    arguments = {"project_id": "other", "operation_id": "c", "target_operation_id": "op-1"}
    assert "operation not found" in service.error(client, "cancel_task", arguments, headers=other)
    observed = service.observe(
        client, "get_task", {"project_id": "other", "operation_id": "op-1"}, headers=other
    )
    assert observed.status == "failed"
    assert service.executors["demo"].cancelled == []


def test_another_members_operations_are_neither_shown_nor_cancelled(
    jobs: tuple[Jobs, TestClient],
) -> None:
    service, client = jobs
    service.observe(client, "create_task", task())
    carol = service.headers(subject=CAROL)
    status = {"project_id": "demo", "operation_id": "op-1"}
    assert "operation not found" in service.error(client, "get_task", status, headers=carol)
    cancel = {"project_id": "demo", "operation_id": "c", "target_operation_id": "op-1"}
    assert "operation not found" in service.error(client, "cancel_task", cancel, headers=carol)
    assert "conflict" in service.error(client, "create_task", task(), headers=carol)
    assert service.executors["demo"].cancelled == []
    assert len(service.executors["demo"].tasks) == 1


def test_a_gpu_type_is_denied(jobs: tuple[Jobs, TestClient]) -> None:
    service, client = jobs
    arguments = task(
        project="other",
        resources={"gpu_count": 1, "gpu_type": "nvidia-l4"},
        inputs=[],
    )
    observed = service.observe(
        client, "create_task", arguments, headers=service.headers(project="other")
    )
    assert observed.status == "denied"
    assert observed.limitations == ("The platform does not select GPU types.",)


def test_a_lost_reservation_reply_is_settled_by_its_holder(
    jobs: tuple[Jobs, TestClient],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service, client = jobs
    reserve = service.budgets.reserve

    def lose_reply(project: str, operation: str, usage: JobUsage) -> BudgetAmount:
        reserve(project, operation, usage)
        raise httpx.ReadTimeout("lost reply")

    monkeypatch.setattr(service.budgets, "reserve", lose_reply)
    observed = service.observe(client, "create_task", task())

    assert observed.status == "failed"
    assert observed.limitations[0] == "The budget could not be reserved."
    balance = service.control.ledger.balances("demo")[0]
    assert balance.reserved == balance.spent == 0
    assert service.executors["demo"].tasks == {}


def test_a_server_error_on_creation_leaves_the_task_to_be_found(
    jobs: tuple[Jobs, TestClient], monkeypatch: pytest.MonkeyPatch
) -> None:
    service, client = jobs
    executor = service.executors["demo"]
    original = executor.create

    def create(created: TesTask) -> str:
        original(created)
        request = httpx.Request("POST", "https://executor/v1/tasks")
        raise httpx.HTTPStatusError(
            "bad gateway", request=request, response=httpx.Response(502, request=request)
        )

    monkeypatch.setattr(executor, "create", create)
    assert service.observe(client, "create_task", task()).status == "submitted"
    observed = service.observe(client, "get_task", {"project_id": "demo", "operation_id": "op-1"})
    assert observed.status == "queued"
    assert observed.backend_operation_ref == "task-0000"


def test_a_refused_creation_fails_and_releases_the_reservation(
    jobs: tuple[Jobs, TestClient],
) -> None:
    service, client = jobs
    service.executors["demo"].failure = "refused"
    observed = service.observe(client, "create_task", task())
    assert observed.status == "failed"
    assert service.control.ledger.held("job/demo/op-1") is None


def test_a_task_planted_with_a_later_operations_tag_is_not_adopted(
    jobs: tuple[Jobs, TestClient],
) -> None:
    service, client = jobs
    executor = service.executors["demo"]
    planted = executor.create(_sleeping({OPERATION_TAG: "op-1"}))
    service.now = _START + timedelta(hours=1)
    executor.failure = "unreachable"
    assert service.observe(client, "create_task", task()).status == "submitted"
    executor.failure = None

    assert service.service.reconcile("demo") == [planted]
    observed = service.observe(client, "get_task", {"project_id": "demo", "operation_id": "op-1"})
    assert observed.status == "submitted"


def test_an_unfinished_enforced_cancellation_is_sent_again(
    jobs: tuple[Jobs, TestClient], monkeypatch: pytest.MonkeyPatch
) -> None:
    service, client = jobs
    service.observe(client, "create_task", task())
    executor = service.executors["demo"]
    calls: list[str] = []
    monkeypatch.setattr(executor, "cancel", calls.append)
    service.now = _START + timedelta(seconds=_DEADLINE + SCHEDULING_REPORT_SECONDS + 1)
    status = {"project_id": "demo", "operation_id": "op-1"}
    assert service.observe(client, "get_task", status).status == "failed"
    service.observe(client, "get_task", status)
    assert calls == ["task-0000", "task-0000"]


def test_a_task_that_completes_before_its_deadline_cancellation_is_completed(
    jobs: tuple[Jobs, TestClient], monkeypatch: pytest.MonkeyPatch
) -> None:
    service, client = jobs
    service.observe(client, "create_task", task())
    executor = service.executors["demo"]
    executor.advance("task-0000", "RUNNING")
    service.observe(client, "get_task", {"project_id": "demo", "operation_id": "op-1"})
    monkeypatch.setattr(executor, "cancel", lambda _: executor.advance("task-0000", "COMPLETE"))
    service.now = _START + timedelta(seconds=601)
    observed = service.observe(client, "get_task", {"project_id": "demo", "operation_id": "op-1"})
    assert observed.status == "completed"


def test_cancelling_a_task_that_the_executor_lost(jobs: tuple[Jobs, TestClient]) -> None:
    service, client = jobs
    service.observe(client, "create_task", task())
    service.executors["demo"].advance("task-0000", "RUNNING")
    service.observe(client, "get_task", {"project_id": "demo", "operation_id": "op-1"})
    del service.executors["demo"].tasks["task-0000"]
    cancel = {"project_id": "demo", "operation_id": "c", "target_operation_id": "op-1"}
    observed = service.observe(client, "cancel_task", cancel)
    assert observed.limitations == ("Cancellation of op-1 observed status failed.",)
    target = service.observe(client, "get_task", {"project_id": "demo", "operation_id": "op-1"})
    assert target.status == "failed"
    assert "no longer has the task" in target.limitations[0]


def test_a_proposal_too_long_to_review_is_refused(jobs: tuple[Jobs, TestClient]) -> None:
    service, client = jobs
    arguments = {"name": "long", "image": IMAGE, "command": ["x" * 4096] * 3}
    message = service.error(
        client,
        "propose_task",
        {"project_id": "demo", "tool": "create_task", "arguments": arguments},
    )
    assert "too long" in message


def test_reconciliation_goes_on_after_a_failure(
    jobs: tuple[Jobs, TestClient], monkeypatch: pytest.MonkeyPatch
) -> None:
    service, _ = jobs
    executor = service.executors["demo"]
    first, second = executor.create(_sleeping({})), executor.create(_sleeping({}))
    original = executor.cancel

    def cancel(task_id: str) -> None:
        if task_id == first:
            raise TaskNotFoundError
        original(task_id)

    monkeypatch.setattr(executor, "cancel", cancel)
    assert service.service.reconcile("demo") == [second]


def _sleeping(tags: dict[str, str]) -> TesTask:
    return TesTask.model_validate(
        {
            "name": "stray",
            "resources": {"cpu_cores": 1, "ram_gb": 1},
            "executors": [{"image": IMAGE, "command": ["sleep", "600"]}],
            "tags": tags,
        }
    )


def test_a_proposal_takes_null_for_optional_arguments(jobs: tuple[Jobs, TestClient]) -> None:
    service, client = jobs
    arguments = {
        "name": "n",
        "image": IMAGE,
        "command": ["true"],
        "resources": None,
        "inputs": None,
    }
    result = service.call(
        client,
        "propose_task",
        {"project_id": "demo", "tool": "create_task", "arguments": arguments},
    )
    assert result["isError"] is False


def test_a_finished_task_whose_cancellation_is_refused_is_observed(
    jobs: tuple[Jobs, TestClient], monkeypatch: pytest.MonkeyPatch
) -> None:
    service, client = jobs
    service.observe(client, "create_task", task())
    executor = service.executors["demo"]
    executor.advance("task-0000", "RUNNING")
    service.observe(client, "get_task", {"project_id": "demo", "operation_id": "op-1"})

    def refuse(_: str) -> None:
        executor.advance("task-0000", "COMPLETE")
        request = httpx.Request("POST", "https://executor/v1/tasks/task-0000%3Acancel")
        raise httpx.HTTPStatusError(
            "conflict", request=request, response=httpx.Response(409, request=request)
        )

    monkeypatch.setattr(executor, "cancel", refuse)
    cancel = {"project_id": "demo", "operation_id": "c", "target_operation_id": "op-1"}
    observed = service.observe(client, "cancel_task", cancel)
    assert observed.limitations == ("Cancellation of op-1 observed TES state COMPLETE.",)


def test_a_tagged_task_of_another_operation_is_never_adopted(
    jobs: tuple[Jobs, TestClient], monkeypatch: pytest.MonkeyPatch
) -> None:
    service, client = jobs
    executor = service.executors["demo"]
    other = executor.create(_sleeping({OPERATION_TAG: "op-other"}))
    listing = executor.list
    # An executor that ignores the tag filter.
    monkeypatch.setattr(
        executor,
        "list",
        lambda token=None, view="BASIC", filters=None: listing(token, view),  # noqa: ARG005
    )
    executor.failure = "unreachable"
    assert service.observe(client, "create_task", task()).status == "submitted"
    executor.failure = None
    observed = service.observe(client, "get_task", {"project_id": "demo", "operation_id": "op-1"})
    assert observed.status == "submitted"
    assert observed.backend_operation_ref != other


def test_a_task_whose_record_ended_is_cancelled(jobs: tuple[Jobs, TestClient]) -> None:
    service, client = jobs
    service.observe(client, "create_task", task())
    executor = service.executors["demo"]
    lost = executor.tasks.pop("task-0000")
    status = {"project_id": "demo", "operation_id": "op-1"}
    assert service.observe(client, "get_task", status).status == "failed"
    # The executor reports the task again, still running.
    executor.tasks["task-0000"] = lost
    assert service.service.reconcile("demo") == ["task-0000"]


def test_observations_carry_the_launch_context_of_their_submission(
    jobs: tuple[Jobs, TestClient], monkeypatch: pytest.MonkeyPatch
) -> None:
    service, client = jobs
    service.observe(client, "create_task", task())
    monkeypatch.setattr(FakeContexts, "context", lambda *_: "session-renewed")
    observed = service.observe(client, "get_task", {"project_id": "demo", "operation_id": "op-1"})
    assert observed.project_context_id == "session-demo"


def test_gpu_counts_and_active_tasks_are_bounded(jobs: tuple[Jobs, TestClient]) -> None:
    service, client = jobs
    other = service.headers(project="other")
    many = task(project="other", inputs=[], resources={"gpu_count": 2})
    observed = service.observe(client, "create_task", many, headers=other)
    assert observed.limitations == ("The request exceeds the project's limit of 1 GPUs.",)
    for index in range(4):
        assert service.observe(client, "create_task", task(f"busy-{index}")).status == "queued"
    observed = service.observe(client, "create_task", task("busy-4"))
    assert observed.status == "denied"
    assert observed.limitations == ("The project already runs 4 tasks, its limit.",)


def test_an_executor_that_returns_another_operations_task_fails_the_submission(
    jobs: tuple[Jobs, TestClient], monkeypatch: pytest.MonkeyPatch
) -> None:
    service, client = jobs
    service.observe(client, "create_task", task())
    executor = service.executors["demo"]
    original = executor.create

    def reused(created: TesTask) -> str:
        original(created)
        return "task-0000"

    monkeypatch.setattr(executor, "create", reused)
    observed = service.observe(client, "create_task", task("op-2"))
    assert observed.status == "failed"
    assert observed.limitations[0] == "The executor did not accept the task."
    first = service.observe(client, "get_task", {"project_id": "demo", "operation_id": "op-1"})
    assert first.backend_operation_ref == "task-0000"
    # The task the executor created for op-2 has no record and is cancelled.
    assert service.service.reconcile("demo") == ["task-0001"]


def test_reconciliation_replays_a_lost_settlement_after_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    jobs = Jobs(tmp_path)
    settle = jobs.budgets.settle

    def lose_reply(project: str, operation: str, usage: JobUsage) -> JobSettlement:
        settle(project, operation, usage)
        raise httpx.ReadTimeout("lost reply")

    monkeypatch.setattr(jobs.budgets, "settle", lose_reply)
    with TestClient(jobs.app) as client:
        jobs.observe(client, "create_task", task())
        jobs.executors["demo"].advance(
            "task-0000",
            "COMPLETE",
            TesTaskLog(
                start_time=_START.isoformat(), end_time=(_START + timedelta(seconds=10)).isoformat()
            ),
        )
        result = jobs.observe(client, "get_task", {"project_id": "demo", "operation_id": "op-1"})
        assert "The reservation is not settled yet." in result.limitations
    before = jobs.control.ledger.balances("demo")[0]
    assert before.spent == Decimal("0.003")
    restarted = Jobs(tmp_path)
    restarted.service.reconcile("demo")
    assert restarted.control.ledger.balances("demo")[0] == before
    assert not Records(tmp_path / "jobs.sqlite3").open_submissions("demo")


def test_interrupted_reservation_releases_without_an_executor_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    jobs = Jobs(tmp_path)
    reserve = jobs.budgets.reserve

    def interrupt(project: str, operation: str, usage: JobUsage) -> BudgetAmount:
        reserve(project, operation, usage)
        raise RuntimeError("interrupted before saving the reservation")

    monkeypatch.setattr(jobs.budgets, "reserve", interrupt)
    with TestClient(jobs.app) as client:
        assert jobs.call(client, "create_task", task())["isError"]
    assert jobs.control.ledger.balances("demo")[0].reserved == Decimal("0.18")
    assert not jobs.executors["demo"].tasks
    restarted = Jobs(tmp_path)
    restarted.service.reconcile("demo")
    with TestClient(restarted.app) as client:
        replay = restarted.observe(client, "create_task", task())
        assert replay.status == "failed"
    assert not restarted.executors["demo"].tasks
    balance = restarted.control.ledger.balances("demo")[0]
    assert balance.reserved == balance.spent == 0


def test_incompatible_jobs_database_is_preserved(tmp_path: Path) -> None:
    jobs = Jobs(tmp_path)
    with TestClient(jobs.app) as client:
        jobs.observe(client, "create_task", task())
    path = tmp_path / "jobs.sqlite3"
    with sqlite3.connect(path) as database:
        database.execute("ALTER TABLE operation DROP COLUMN incurred")
    original = path.read_bytes()
    with pytest.raises(ValueError, match="Incompatible jobs database"):
        Records(path)
    assert path.read_bytes() == original
    assert Records(tmp_path / "fresh.sqlite3").get("demo", "op-1") is None


def test_attempt_times_supersede_poll_times_and_exclude_retry_gaps(
    jobs: tuple[Jobs, TestClient],
) -> None:
    service, client = jobs
    service.observe(client, "create_task", task())
    args = {"project_id": "demo", "operation_id": "op-1"}
    executor = service.executors["demo"]
    executor.advance("task-0000", "RUNNING")
    service.now = _START + timedelta(seconds=5)
    service.observe(client, "get_task", args)
    service.now = _START + timedelta(seconds=120)

    def attempt(start: float, end: float) -> TesTaskLog:
        return TesTaskLog(
            start_time=(_START + timedelta(seconds=start)).isoformat(),
            end_time=(_START + timedelta(seconds=end)).isoformat(),
        )

    executor.advance("task-0000", "COMPLETE", attempt(0, 10.25), attempt(100, 110.25))
    result = service.observe(client, "get_task", args)
    assert any("0.0063 USD for 21 seconds" in msg for msg in result.limitations)
    assert service.observe(client, "get_task", args) == result
    assert service.control.ledger.balances("demo")[0].spent == Decimal("0.0063")


def test_concurrent_submissions_admit_and_settle_only_one_job(
    jobs: tuple[Jobs, TestClient],
) -> None:
    service, client = jobs
    service.control.ledger.synchronize([Allocation("demo", "compute", Decimal("0.2"))])
    initial = service.control.ledger.balances("demo")[0]
    headers = service.headers()
    start = threading.Barrier(2)

    def submit(operation: str) -> PlatformOperationObservation:
        start.wait(timeout=5)
        return service.observe(client, "create_task", task(operation), headers=headers)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(submit, ("job-a", "job-b")))
    (admitted,) = [item for item in results if item.status == "queued"]
    (denied,) = [item for item in results if item.status == "denied"]
    assert any("0.02 USD available" in message for message in denied.limitations)
    executor = service.executors["demo"]
    assert list(executor.tasks) == [admitted.backend_operation_ref]
    assert service.control.ledger.balances("demo")[0].job_reservations == (1, Decimal("0.18"))
    executor.advance(
        "task-0000",
        "COMPLETE",
        TesTaskLog(
            start_time=_START.isoformat(), end_time=(_START + timedelta(seconds=10)).isoformat()
        ),
    )
    for _ in range(2):
        assert (
            service.observe(
                client, "get_task", {"project_id": "demo", "operation_id": admitted.operation_id}
            ).status
            == "completed"
        )
        assert service.observe(client, "create_task", task(denied.operation_id)).status == "denied"
    balance = service.control.ledger.balances("demo")[0]
    assert (balance.reserved, balance.spent, balance.available) == (
        Decimal(0),
        Decimal("0.003"),
        Decimal("0.197"),
    )
    assert balance.revision == initial.revision + 2
    assert len(executor.tasks) == 1


@pytest.mark.parametrize(("started", "seconds"), [(False, 0), (True, 25)])
def test_canceling_does_not_establish_a_task_start(
    jobs: tuple[Jobs, TestClient], started: bool, seconds: int
) -> None:
    service, client = jobs
    service.observe(client, "create_task", task())
    args = {"project_id": "demo", "operation_id": "op-1"}
    executor = service.executors["demo"]
    if started:
        service.now = _START + timedelta(seconds=5)
        executor.advance("task-0000", "RUNNING")
        service.observe(client, "get_task", args)
    service.now = _START + timedelta(seconds=10)
    executor.advance("task-0000", "CANCELING")
    service.observe(client, "get_task", args)
    held = service.control.ledger.balances("demo")[0]
    assert held.reserved == Decimal("0.18")
    service.now = _START + timedelta(seconds=30)
    executor.advance("task-0000", "CANCELED")
    for _ in range(2):
        observed = service.observe(client, "get_task", args)
        assert observed.status == "cancelled"
        assert any(f"for {seconds} seconds of run time" in msg for msg in observed.limitations)
        balance = service.control.ledger.balances("demo")[0]
        assert balance.reserved == 0
        assert balance.spent == Decimal("0.0003") * seconds
        assert balance.revision == held.revision + 1


def test_loss_after_restart_settles_only_observed_attempt_intervals(tmp_path: Path) -> None:
    jobs = Jobs(tmp_path)
    args = {"project_id": "demo", "operation_id": "op-1"}
    with TestClient(jobs.app) as client:
        jobs.observe(client, "create_task", task())
        jobs.now = _START + timedelta(seconds=105)
        jobs.executors["demo"].advance(
            "task-0000",
            "RUNNING",
            TesTaskLog(
                start_time=_START.isoformat(), end_time=(_START + timedelta(seconds=10)).isoformat()
            ),
            TesTaskLog(start_time=(_START + timedelta(seconds=100)).isoformat()),
        )
        assert jobs.observe(client, "get_task", args).status == "running"
        # A subsequent response without logs cannot erase the known retry gap.
        jobs.executors["demo"].advance("task-0000", "RUNNING")
        jobs.observe(client, "get_task", args)
    held = jobs.control.ledger.balances("demo")[0]
    restarted = Jobs(tmp_path)
    restarted.now = _START + timedelta(seconds=110)
    with TestClient(restarted.app) as client:
        for _ in range(2):
            restarted.service.reconcile("demo")
            observed = restarted.observe(client, "get_task", args)
            assert observed.status == "failed"
            assert any("0.006 USD for 20 seconds" in msg for msg in observed.limitations)
            balance = restarted.control.ledger.balances("demo")[0]
            assert balance.reserved == 0
            assert balance.spent == Decimal("0.006")
            assert balance.revision == held.revision + 1
            restarted.now += timedelta(seconds=60)


def test_a_task_lost_long_after_it_stopped_is_charged_to_its_run_time_limit_at_most(
    tmp_path: Path,
) -> None:
    jobs = Jobs(tmp_path)
    args = {"project_id": "demo", "operation_id": "op-1"}
    with TestClient(jobs.app) as client:
        jobs.observe(client, "create_task", task())
        jobs.now = _START + timedelta(seconds=30)
        jobs.executors["demo"].advance(
            "task-0000",
            "RUNNING",
            TesTaskLog(start_time=(_START + timedelta(seconds=20)).isoformat()),
        )
        assert jobs.observe(client, "get_task", args).status == "running"
    # The records are restored into a new cluster days later, whose executor has no task.
    restored = Jobs(tmp_path)
    restored.now = _START + timedelta(days=3)
    restored.service.reconcile("demo")
    with TestClient(restored.app) as client:
        observed = restored.observe(client, "get_task", args)
    assert observed.status == "failed"
    assert "The executor no longer has the task." in observed.limitations
    assert any("0.18 USD for 600 seconds of run time" in item for item in observed.limitations)
    balance = restored.control.ledger.balances("demo")[0]
    assert (balance.reserved, balance.spent) == (Decimal(0), Decimal("0.18"))


def test_a_lost_retry_is_charged_within_the_run_time_limit_of_the_task(tmp_path: Path) -> None:
    jobs = Jobs(tmp_path)
    args = {"project_id": "demo", "operation_id": "op-1"}
    with TestClient(jobs.app) as client:
        jobs.observe(client, "create_task", task())
        jobs.now = _START + timedelta(seconds=400)
        jobs.executors["demo"].advance(
            "task-0000",
            "RUNNING",
            TesTaskLog(
                start_time=_START.isoformat(),
                end_time=(_START + timedelta(seconds=300)).isoformat(),
            ),
            TesTaskLog(start_time=(_START + timedelta(seconds=350)).isoformat()),
        )
        assert jobs.observe(client, "get_task", args).status == "running"
        del jobs.executors["demo"].tasks["task-0000"]
        jobs.now = _START + timedelta(days=3)
        observed = jobs.observe(client, "get_task", args)
    # 300 seconds of the first attempt, and the second from 350 to the limit at 600.
    assert any("for 550 seconds of run time" in item for item in observed.limitations)


def test_asking_about_an_operation_the_records_lack_releases_its_reservation(
    jobs: tuple[Jobs, TestClient],
) -> None:
    service, client = jobs
    # The ledger is from a later time than the records: it holds the reservation of a
    # submission that the records do not have.
    service.budgets.reserve("demo", "lost", JobUsage("synthetic-batch-small", 600))
    assert service.control.ledger.balances("demo")[0].reserved == Decimal("0.18")

    observed = service.observe(client, "get_task", {"project_id": "demo", "operation_id": "lost"})

    assert observed.status == "failed"
    assert observed.limitations == ("The service never received this operation.",)
    balance = service.control.ledger.balances("demo")[0]
    assert (balance.reserved, balance.spent) == (Decimal(0), Decimal(0))
    assert "not received" in service.error(client, "create_task", task("lost"))
    assert service.executors["demo"].tasks == {}


def test_an_unknown_operation_is_not_failed_for_good_while_the_ledger_is_unavailable(
    jobs: tuple[Jobs, TestClient], monkeypatch: pytest.MonkeyPatch
) -> None:
    service, client = jobs
    settle = service.budgets.settle

    def unavailable(*_: object) -> JobSettlement:
        raise httpx.ConnectError("no route")

    monkeypatch.setattr(service.budgets, "settle", unavailable)
    arguments = {"project_id": "demo", "operation_id": "late"}
    assert "unavailable" in service.error(client, "get_task", arguments)
    monkeypatch.setattr(service.budgets, "settle", settle)
    # Nothing was recorded, so the operation can still arrive.
    assert service.observe(client, "create_task", task("late")).status == "queued"


def test_reconciliation_releases_a_reservation_that_no_record_holds(tmp_path: Path) -> None:
    jobs = Jobs(tmp_path)
    jobs.budgets.reserve("demo", "lost", JobUsage("synthetic-batch-small", 600))
    with TestClient(jobs.app) as client:
        jobs.observe(client, "create_task", task("open"))
        assert jobs.control.ledger.balances("demo")[0].reserved == Decimal("0.36")

        jobs.service.reconcile("demo")

        # The open submission keeps its reservation, and the other one is released and
        # cannot be submitted afterwards.
        assert jobs.budgets.held("demo") == ["open"]
        balance = jobs.control.ledger.balances("demo")[0]
        assert (balance.reserved, balance.spent) == (Decimal("0.18"), Decimal(0))
        assert jobs.observe(client, "create_task", task("lost")).status == "denied"
    assert jobs.executors["demo"].tasks.keys() == {"task-0000"}


def test_reconciliation_settles_again_when_the_ledger_is_older_than_a_settled_record(
    tmp_path: Path,
) -> None:
    jobs = Jobs(tmp_path)
    args = {"project_id": "demo", "operation_id": "op-1"}
    with TestClient(jobs.app) as client:
        jobs.observe(client, "create_task", task())
        # The ledger's backup is from this time, with the reservation held.
        backup = (tmp_path / "control.sqlite3").read_bytes()
        jobs.executors["demo"].advance(
            "task-0000",
            "COMPLETE",
            TesTaskLog(
                start_time=_START.isoformat(), end_time=(_START + timedelta(seconds=25)).isoformat()
            ),
        )
        settled = jobs.observe(client, "get_task", args)
    assert jobs.control.ledger.balances("demo")[0].spent == Decimal("0.0075")
    (tmp_path / "control.sqlite3").write_bytes(backup)
    restored = Jobs(tmp_path)
    assert restored.control.ledger.balances("demo")[0].reserved == Decimal("0.18")

    for _ in range(2):
        restored.service.reconcile("demo")
        balance = restored.control.ledger.balances("demo")[0]
        assert (balance.reserved, balance.spent) == (Decimal(0), Decimal("0.0075"))
    with TestClient(restored.app) as client:
        assert restored.observe(client, "get_task", args).limitations == settled.limitations


def test_reconciliation_goes_on_when_the_held_reservations_cannot_be_listed(
    jobs: tuple[Jobs, TestClient], monkeypatch: pytest.MonkeyPatch
) -> None:
    service, client = jobs
    service.observe(client, "create_task", task())

    def unavailable(_: str) -> list[str]:
        raise httpx.ConnectError("no route")

    monkeypatch.setattr(service.budgets, "held", unavailable)
    assert service.service.reconcile("demo") == []
    assert service.control.ledger.balances("demo")[0].reserved == Decimal("0.18")
