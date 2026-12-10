# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""Views the agent presents: admission, review rule, limits, records and replay."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from uuid import uuid4

import pytest

from heartwood.adapters.platform import GenericPlatformAdapter
from heartwood.core_adapter import (
    BackendConfirmationRequestEvent,
    BackendConfirmationResolutionEvent,
    BackendErrorCode,
    BackendErrorEvent,
    BackendEvent,
    BackendToolCallEvent,
    BackendToolExecutionEvent,
    DeterministicAgentBackend,
    PendingActionGroup,
    ProposedToolCall,
    SessionService,
    ToolExecution,
    pending_action_group,
)
from heartwood.core_adapter.agent_views import (
    MAX_CURRENT_VIEWS,
    MAX_VIEW_REPAIRS,
    MAX_VIEWS_PER_TURN,
    PRESENT_VIEW_TOOL,
    ViewRefusal,
    agent_view,
    current_views,
    presented_views,
    view_digest,
)
from heartwood.core_adapter.external_actions import ExternalActionAdapter
from heartwood.core_adapter.session_activity import session_activity
from heartwood.core_adapter.workflow_runtime import workflow_admission_reason
from heartwood.schemas import ActionReviewMode
from heartwood.schemas.views import ViewOrigin, ViewRecord
from heartwood.session import CommandKind, EventKind, JsonValue, SessionCommand, SessionEvent

_SESSION = "session-views"
_FIXTURES = Path(__file__).parents[3] / "fixtures" / "synthetic" / "views" / "accepted"


def _message(surface_id: str = "analysis-summary", **changes: Any) -> dict[str, Any]:  # noqa: ANN401
    document = json.loads((_FIXTURES / "agent-analysis-summary.json").read_text())["message"]
    document["createSurface"]["surfaceId"] = surface_id
    document["createSurface"].update(changes)
    return dict(document)


def _view_call(name: str, view: JsonValue, *, risk: str = "low") -> ProposedToolCall:
    return ProposedToolCall(
        tool_call_id=name,
        action_id=f"action-{name}",
        tool_name=PRESENT_VIEW_TOOL,
        risk=risk,  # type: ignore[arg-type]
        summary="Show the analysis summary",
        arguments={"view": view, "summary": "Show the analysis summary", "security_risk": "LOW"},
        review_class="view",
    )


def _command_call(name: str) -> ProposedToolCall:
    return ProposedToolCall(
        tool_call_id=name,
        action_id=f"action-{name}",
        tool_name="terminal",
        kind="terminal",
        risk="low",
        summary="List files",
        arguments={"command": "ls"},
        review_class="workspace",
    )


class _ViewBackend(DeterministicAgentBackend):
    """Propose one scripted action set per researcher message and record decisions."""

    def __init__(self, *groups: tuple[ProposedToolCall, ...], continues: bool = False) -> None:
        super().__init__()
        self._script = list(groups)
        # Whether the agent proposes the next scripted set after one ran, in the same turn.
        self.continues = continues
        self._group: tuple[ProposedToolCall, ...] = ()
        self.reasons: list[str | None] = []
        self.executed: list[str] = []
        self.exit_code = 0
        self.resumed = 0
        self.unconfigured_after_proposal = False
        self.resume_failure: BackendEvent | Exception | None = None
        self._configuration_error: str | None = None

    @property
    def configuration_error(self) -> str | None:
        return self._configuration_error

    @property
    def continuation_requires_model_authorization(self) -> bool:
        return True

    def resume(self, *, session_id: str) -> tuple[BackendEvent, ...]:  # noqa: ARG002
        """Continue the turn: the agent proposes its next scripted set."""
        self.resumed += 1
        if isinstance(self.resume_failure, Exception):
            raise self.resume_failure
        if self.resume_failure is not None:
            return (self.resume_failure,)
        return self._propose()

    def pending_action_group(self, *, session_id: str) -> PendingActionGroup | None:  # noqa: ARG002
        return pending_action_group(self._group)

    def submit_turn(self, *, session_id: str, prompt: str) -> tuple[BackendEvent, ...]:  # noqa: ARG002
        if self._group or not self._script:
            return (BackendErrorEvent(error_code=BackendErrorCode.INVALID_STATE),)
        return self._propose()

    def _propose(self) -> tuple[BackendEvent, ...]:
        if not self._script:
            return ()
        self._group = self._script.pop(0)
        if self.unconfigured_after_proposal:
            self._configuration_error = "the model route is no longer configured"
        group = pending_action_group(self._group)
        assert group is not None
        return (
            *(BackendToolCallEvent(tool_call=action) for action in self._group),
            *(
                BackendConfirmationRequestEvent(tool_call=action, action_group_id=group.group_id)
                for action in self._group
            ),
        )

    def resolve_confirmation(
        self,
        *,
        session_id: str,
        action_group_id: str,
        approved: bool,
        reason: str | None = None,
    ) -> tuple[BackendEvent, ...]:
        group = self.pending_action_group(session_id=session_id)
        if group is None or group.group_id != action_group_id:
            return (BackendErrorEvent(error_code=BackendErrorCode.INVALID_STATE),)
        self._group = ()
        self.reasons.append(reason)
        resolved: list[BackendEvent] = [
            BackendConfirmationResolutionEvent(
                tool_call=action, action_group_id=group.group_id, approved=approved
            )
            for action in group.actions
        ]
        if approved:
            for action in group.actions:
                self.executed.append(action.tool_call_id)
                resolved.append(
                    BackendToolExecutionEvent(
                        tool_execution=ToolExecution(
                            tool_call_id=action.tool_call_id,
                            action_id=action.action_id,
                            tool_name=action.tool_name,
                            exit_code=self.exit_code,
                            summary="Tool call dispatched to client.",
                        )
                    )
                )
            if self.continues:
                resolved.extend(self._propose())
        return tuple(resolved)


def _service(
    tmp_path: Path, backend: _ViewBackend, mode: ActionReviewMode | None
) -> SessionService:
    return SessionService.local_default(
        tmp_path,
        session_id=_SESSION,
        backend=backend,
        policy_profile=GenericPlatformAdapter().default_policy_profile(),
        env={},
        clock=lambda: "2026-01-01T00:00:00Z",
        worker_project_id=uuid4(),
        action_review_mode=lambda: mode,
        credentials_isolated=lambda: True,
    )


def _command(kind: CommandKind, command_id: str, **payload: JsonValue) -> SessionCommand:
    return SessionCommand(
        command_id=command_id,
        session_id=_SESSION,
        kind=kind,
        created_at="2026-01-01T00:00:00Z",
        payload=payload,
    )


def _chat(service: SessionService, command_id: str = "chat-1") -> None:
    service.handle(_command(CommandKind.CHAT, command_id, prompt="Summarize the cohort."))


def _approve(service: SessionService, command_id: str = "approve-1") -> None:
    group = service.backend.pending_action_group(session_id=_SESSION)
    assert group is not None
    service.handle(
        _command(
            CommandKind.APPROVE, command_id, target_type="action-set", target_id=group.group_id
        )
    )


def _decisions(events: tuple[SessionEvent, ...]) -> list[dict[str, JsonValue]]:
    return [event.payload for event in events if event.kind == EventKind.APPROVAL_RECORDED]


def test_a_valid_view_alone_is_presented_under_the_present_view_rule(tmp_path: Path) -> None:
    backend = _ViewBackend((_view_call("view-1", _message()),))
    service = _service(tmp_path, backend, "review-changes")
    _chat(service)

    (decision,) = _decisions(service.replay_events())
    assert decision["actor_id"] == "gateway"
    assert decision["review"] == {"mode": "review-changes", "rule": "present.view"}
    (view,) = current_views(service.replay_events())
    assert view.tool_call_id == "view-1"
    assert view.record.origin == ViewOrigin(kind="agent")
    assert view.record.message.create_surface.surface_id == "analysis-summary"
    assert view.view_sha256 == view_digest(view.record)
    assert backend.executed == ["view-1"]
    assert not any(
        event.kind == EventKind.EXTERNAL_ACTION_RECORDED for event in service.replay_events()
    )


@pytest.mark.parametrize(
    ("mode", "actions"),
    [
        ("review-all", (_view_call("view-1", _message()),)),
        ("review-changes", (_view_call("view-1", _message()), _command_call("command-1"))),
        (
            "review-changes",
            (_view_call("view-1", _message()), _view_call("view-2", _message("second"))),
        ),
        ("review-changes", (_view_call("view-1", _message(), risk="high"),)),
    ],
)
def test_a_view_waits_for_the_researcher_in_review_all_and_beside_another_action(
    tmp_path: Path, mode: ActionReviewMode, actions: tuple[ProposedToolCall, ...]
) -> None:
    backend = _ViewBackend(actions)
    service = _service(tmp_path, backend, mode)
    _chat(service)

    assert _decisions(service.replay_events()) == []
    assert current_views(service.replay_events()) == ()

    _approve(service)
    (decision,) = _decisions(service.replay_events())
    assert (decision["actor_id"], decision["decision"]) == ("human", "approved")
    presented = [view.tool_call_id for view in current_views(service.replay_events())]
    assert presented == [
        action.tool_call_id for action in actions if action.tool_name == "present_view"
    ]


@pytest.mark.parametrize("mode", ["review-all", "review-changes"])
@pytest.mark.parametrize(
    ("view", "code", "path"),
    [
        (
            _message(components=[{"id": "root", "component": "Image", "url": "x"}]),
            "VALIDATION_FAILED",
            "/createSurface/components/0",
        ),
        (
            _message(
                components=[{"id": "root", "component": "Text", "text": "See https://example.org"}]
            ),
            "VALIDATION_FAILED",
            "/createSurface/components/0/text",
        ),
        ("not a view", "VALIDATION_FAILED", None),
    ],
)
def test_a_refused_view_never_runs_and_returns_its_error_code(
    tmp_path: Path, mode: ActionReviewMode, view: JsonValue, code: str, path: str | None
) -> None:
    backend = _ViewBackend((_view_call("view-1", view), _command_call("command-1")))
    service = _service(tmp_path, backend, mode)
    _chat(service)

    events = service.replay_events()
    (decision,) = _decisions(events)
    assert (decision["actor_id"], decision["decision"]) == ("gateway", "denied")
    refusal = decision["refusal"]
    assert isinstance(refusal, dict)
    assert (refusal["tool_call_id"], refusal["code"]) == ("view-1", code)
    if path is not None:
        assert str(refusal["path"]).startswith(path)
    (reason,) = backend.reasons
    assert reason is not None
    assert reason.startswith(f"Heartwood refused the present_view call: {code}")
    # A malformed view is a format error, which the agent may correct in the same turn.
    assert reason.endswith(
        "No action in this set ran. Correct the view and call present_view again."
    )
    assert (refusal["format_error"], refusal["repair"]) == (True, 1)
    assert backend.resumed == 1
    assert backend.executed == []
    assert presented_views(events) == ()
    # The audit keeps the code of the refusal; its message stays in the session journal.
    (refused,) = [
        record
        for record in service.audit_log.read()
        if record.event_type == EventKind.APPROVAL_RECORDED
    ]
    audited = refused.payload["refusal"]
    assert isinstance(audited, dict)
    assert (audited["tool_call_id"], audited["code"]) == ("view-1", code)
    assert (audited["format_error"], audited["repair"]) == (True, 1)
    assert "message" not in audited
    assert "path" not in audited


def _repairs(events: tuple[SessionEvent, ...]) -> list[int | None]:
    return [
        refusal.repair
        for decision in _decisions(events)
        if (refusal := ViewRefusal.from_payload(decision.get("refusal"))) is not None
    ]


def _repair_routes(events: tuple[SessionEvent, ...]) -> list[JsonValue]:
    return [
        event.payload["decision"]
        for event in events
        if event.kind == EventKind.MODEL_CALL_DECISION_RECORDED
        and str(cast(dict[str, JsonValue], event.payload["decision"])["decision_id"]).startswith(
            "view-refusal-"
        )
    ]


def test_a_malformed_view_is_repaired_in_the_same_turn(tmp_path: Path) -> None:
    backend = _ViewBackend(
        (_view_call("view-1", "not a view"),), (_view_call("view-2", _message()),)
    )
    service = _service(tmp_path, backend, "review-changes")
    _chat(service)

    events = service.replay_events()
    refusal, approval = _decisions(events)
    assert (refusal["decision"], approval["decision"]) == ("denied", "approved")
    assert _repairs(events) == [1]
    # The continuation is journaled as a model route decision of the refusal's command.
    (route,) = _repair_routes(events)
    assert cast(dict[str, JsonValue], route)["decision"] == "allow"
    assert backend.resumed == 1
    assert [view.tool_call_id for view in presented_views(events)] == ["view-2"]


def test_view_repairs_stop_at_the_bound_and_restart_with_the_next_turn(tmp_path: Path) -> None:
    attempts = MAX_VIEW_REPAIRS + 1
    backend = _ViewBackend(
        *((_view_call(f"view-{index}", "not a view"),) for index in range(attempts)),
        (_view_call("view-next", "not a view"),),
    )
    service = _service(tmp_path, backend, "review-changes")
    _chat(service)

    events = service.replay_events()
    assert _repairs(events) == [*range(1, attempts), None]
    assert len(_repair_routes(events)) == MAX_VIEW_REPAIRS
    assert backend.resumed == MAX_VIEW_REPAIRS
    assert backend.reasons[-1] is not None
    assert backend.reasons[-1].endswith("No action in this set ran.")

    _chat(service, "chat-2")
    assert _repairs(service.replay_events())[attempts:] == [1]


def test_a_repair_that_the_model_route_refuses_does_not_continue(tmp_path: Path) -> None:
    backend = _ViewBackend(
        (_view_call("view-1", "not a view"),), (_view_call("view-2", _message()),)
    )
    backend.unconfigured_after_proposal = True
    service = _service(tmp_path, backend, "review-changes")
    _chat(service)

    events = service.replay_events()
    # The continuation is authorized before the refusal is sent, so the refusal asks for
    # no repair.
    assert _repairs(events) == [None]
    assert backend.resumed == 0
    assert backend.reasons[-1] is not None
    assert backend.reasons[-1].endswith("No action in this set ran.")
    assert any(
        event.kind == EventKind.ERROR_RECORDED
        and event.payload.get("reason") == "the model route is no longer configured"
        for event in events
    )
    assert presented_views(events) == ()


@pytest.mark.parametrize(
    "failure",
    [
        RuntimeError("synthetic worker failure"),
        BackendErrorEvent(error_code=BackendErrorCode.INVALID_STATE),
    ],
)
def test_a_continuation_that_fails_keeps_the_delivered_refusal(
    tmp_path: Path, failure: BackendEvent | Exception
) -> None:
    backend = _ViewBackend(
        (_view_call("view-1", "not a view"),), (_view_call("view-2", _message()),)
    )
    backend.resume_failure = failure
    service = _service(tmp_path, backend, "review-changes")
    _chat(service)

    events = service.replay_events()
    (decision,) = _decisions(events)
    assert (decision["decision"], _repairs(events)) == ("denied", [1])
    assert backend.resumed == 1
    assert backend.pending_action_group(session_id=_SESSION) is None
    (error,) = [event.payload for event in events if event.kind == EventKind.ERROR_RECORDED]
    assert error["command_id"] == decision["command_id"]
    assert error["group_id"] == decision["group_id"]
    assert error["affects_lifecycle"] is False
    assert "automatic_review" not in error
    assert not service.store.unresolved_command_ids()


def test_a_fatal_continuation_error_keeps_its_meaning(tmp_path: Path) -> None:
    backend = _ViewBackend(
        (_view_call("view-1", "not a view"),), (_view_call("view-2", _message()),)
    )
    backend.resume_failure = BackendErrorEvent(
        error_code=BackendErrorCode.MODEL_INPUT_WINDOW_TOO_SMALL
    )
    service = _service(tmp_path, backend, "review-changes")
    _chat(service)

    events = service.replay_events()
    assert _repairs(events) == [1]
    (error,) = [event.payload for event in events if event.kind == EventKind.ERROR_RECORDED]
    assert error["code"] == BackendErrorCode.MODEL_INPUT_WINDOW_TOO_SMALL.value
    assert "group_id" not in error
    assert session_activity(events).fatal


def _errors(events: tuple[SessionEvent, ...]) -> list[dict[str, JsonValue]]:
    return [event.payload for event in events if event.kind == EventKind.ERROR_RECORDED]


@pytest.mark.parametrize("recordable", [True, False])
def test_a_journal_failure_after_delivery_keeps_the_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, recordable: bool
) -> None:
    backend = _ViewBackend(
        (_view_call("view-1", "not a view"),), (_view_call("view-2", _message()),)
    )
    service = _service(tmp_path, backend, "review-changes")
    translate, record = service._translate_backend_events, service._record_event

    def failing_translate(stream: tuple[BackendEvent, ...], **kwargs: Any) -> list[SessionEvent]:  # noqa: ANN401
        if backend.resumed:
            raise OSError("synthetic journal failure")
        return translate(stream, **kwargs)

    def failing_record(kind: EventKind, payload: dict[str, JsonValue]) -> SessionEvent:
        if backend.resumed and kind == EventKind.ERROR_RECORDED:
            raise OSError("synthetic journal failure")
        return record(kind, payload)

    monkeypatch.setattr(service, "_translate_backend_events", failing_translate)
    if not recordable:
        monkeypatch.setattr(service, "_record_event", failing_record)
    _chat(service)

    events = service.replay_events()
    (decision,) = _decisions(events)
    assert (decision["decision"], _repairs(events)) == ("denied", [1])
    (reason,) = backend.reasons
    assert reason is not None
    assert reason.endswith("Correct the view and call present_view again.")
    errors = _errors(events)
    assert not any(error.get("automatic_review") == "not-applied" for error in errors)
    if recordable:
        (error,) = errors
        assert error["reason"] == "the run did not continue after the refused view"
        assert (error["command_id"], error["group_id"]) == (
            decision["command_id"],
            decision["group_id"],
        )
        assert error["backend_id"] == backend.backend_id
        assert error["affects_lifecycle"] is False
    else:
        assert errors == []
    assert not service.store.unresolved_command_ids()


def test_a_repair_that_policy_denies_asks_for_no_repair(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend = _ViewBackend(
        (_view_call("view-1", "not a view"),), (_view_call("view-2", _message()),)
    )
    service = _service(tmp_path, backend, "review-changes")
    decide = service.model_route_decision

    def deny_repairs(*, decision_id: str, purpose: str) -> Any:  # noqa: ANN401
        decision = decide(decision_id=decision_id, purpose=purpose)
        if decision_id.startswith("view-refusal-"):
            return decision.model_copy(update={"decision": "deny"})
        return decision

    monkeypatch.setattr(service, "model_route_decision", deny_repairs)
    _chat(service)

    events = service.replay_events()
    assert _repairs(events) == [None]
    (route,) = _repair_routes(events)
    assert cast(dict[str, JsonValue], route)["decision"] == "deny"
    assert backend.resumed == 0
    assert backend.reasons[-1] is not None
    assert backend.reasons[-1].endswith("No action in this set ran.")


def test_a_repair_past_the_workflow_limits_asks_for_no_repair(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The workflow's run and stage limits apply to the repair as to any continuation."""
    backend = _ViewBackend(
        (_view_call("view-1", "not a view"),), (_view_call("view-2", _message()),)
    )
    service = _service(tmp_path, backend, "review-changes")

    def limited(*args: Any, **kwargs: Any) -> str | None:  # noqa: ANN401
        command = args[2]
        if command is not None and command.command_id.startswith("view-refusal-"):
            return "The workflow run reached its model-call limit"
        return workflow_admission_reason(*args, **kwargs)

    monkeypatch.setattr("heartwood.core_adapter._service.workflow_admission_reason", limited)
    _chat(service)

    events = service.replay_events()
    assert _repairs(events) == [None]
    assert backend.resumed == 0
    assert any(
        error.get("reason") == "The workflow run reached its model-call limit"
        for error in _errors(events)
    )


def test_a_researcher_rejection_of_the_repaired_view_ends_the_turn(tmp_path: Path) -> None:
    backend = _ViewBackend(
        (_view_call("view-1", "not a view"),), (_view_call("view-2", _message()),)
    )
    service = _service(tmp_path, backend, "review-all")
    _chat(service)
    # The repaired view waits for the researcher, who rejects it.
    group = backend.pending_action_group(session_id=_SESSION)
    assert group is not None
    service.handle(
        _command(CommandKind.DENY, "deny-1", target_type="action-set", target_id=group.group_id)
    )

    events = service.replay_events()
    refusal, rejection = _decisions(events)
    assert (refusal["actor_id"], rejection["actor_id"]) == ("gateway", "human")
    assert "refusal" not in rejection
    assert backend.resumed == 1
    assert backend.reasons[-1] is None
    assert presented_views(events) == ()


def test_a_stale_worker_lease_ends_the_repair_and_keeps_the_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend = _ViewBackend(
        (_view_call("view-1", "not a view"),), (_view_call("view-2", _message()),)
    )
    service = _service(tmp_path, backend, "review-changes")
    request = service._worker_request

    def stale_after_delivery(call: Callable[[], Any], *, stale: Any) -> Any:  # noqa: ANN401
        # The attempt's admission closed while the refusal was delivered.
        return stale if backend.reasons else request(call, stale=stale)

    monkeypatch.setattr(service, "_worker_request", stale_after_delivery)
    _chat(service)

    events = service.replay_events()
    assert _repairs(events) == [1]
    assert backend.resumed == 0
    assert BackendErrorCode.WORKER_STOPPED.value in {error.get("code") for error in _errors(events)}
    assert not any(error.get("automatic_review") == "not-applied" for error in _errors(events))


def test_a_researcher_approval_of_a_refused_view_rejects_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A set that waited, such as one requested before a restart, still never runs."""
    backend = _ViewBackend((_view_call("view-1", "not a view"),))
    service = _service(tmp_path, backend, "review-all")
    with monkeypatch.context() as patch:
        patch.setattr(service, "_review_automatically_locked", lambda _events: ())
        _chat(service)
    assert _decisions(service.replay_events()) == []

    _approve(service)

    (decision,) = _decisions(service.replay_events())
    assert (decision["actor_id"], decision["decision"]) == ("human", "denied")
    assert isinstance(decision["refusal"], dict)
    # A refusal in a decision of the researcher ends the turn.
    assert decision["refusal"]["repair"] is None
    assert backend.resumed == 0
    assert backend.executed == []
    assert backend.reasons[0] is not None
    assert backend.reasons[0].endswith("No action in this set ran.")
    assert presented_views(service.replay_events()) == ()


def test_a_later_view_with_the_same_surface_replaces_the_earlier_one(tmp_path: Path) -> None:
    backend = _ViewBackend(
        (_view_call("view-1", _message("summary")),),
        (_view_call("view-2", _message("details")),),
        (_view_call("view-3", _message("summary")),),
    )
    service = _service(tmp_path, backend, "review-changes")
    for index in range(3):
        _chat(service, f"chat-{index}")

    assert [view.tool_call_id for view in presented_views(service.replay_events())] == [
        "view-1",
        "view-2",
        "view-3",
    ]
    assert [view.tool_call_id for view in current_views(service.replay_events())] == [
        "view-2",
        "view-3",
    ]


def test_a_view_of_another_origin_is_never_replaced() -> None:
    message = _message("status")
    service_record = ViewRecord.model_validate(
        {"origin": {"kind": "service", "service_id": "allocations"}, "message": message}
    )
    agent_record = ViewRecord.model_validate({"origin": {"kind": "agent"}, "message": message})

    def event(sequence: int, record: ViewRecord) -> SessionEvent:
        return SessionEvent(
            event_id=f"event-{sequence}",
            session_id=_SESSION,
            sequence=sequence,
            kind=EventKind.VIEW_PRESENTED,
            occurred_at="2026-01-01T00:00:00Z",
            payload={
                "tool_call_id": f"call-{sequence}",
                "view_sha256": view_digest(record),
                "record": record.model_dump(mode="json", exclude_none=True),
            },
        )

    views = current_views((event(0, service_record), event(1, agent_record)))
    assert [view.record.origin.kind for view in views] == ["service", "agent"]


def test_views_beyond_the_turn_limit_are_refused(tmp_path: Path) -> None:
    calls = [
        (_view_call(f"view-{index}", _message(f"surface-{index}")),)
        for index in range(MAX_VIEWS_PER_TURN + 1)
    ]
    backend = _ViewBackend(*calls, continues=True)
    service = _service(tmp_path, backend, "review-changes")
    _chat(service)

    events = service.replay_events()
    assert len(presented_views(events)) == MAX_VIEWS_PER_TURN
    refusal = _decisions(events)[-1]["refusal"]
    assert isinstance(refusal, dict)
    assert refusal["tool_call_id"] == f"view-{MAX_VIEWS_PER_TURN}"
    assert str(refusal["message"]).startswith(f"The agent may present at most {MAX_VIEWS_PER_TURN}")
    # A view limit is not a format error, so the turn ends.
    assert (refusal["format_error"], refusal["repair"]) == (False, None)
    assert backend.resumed == 0

    # A researcher message starts a new turn.
    backend._script.append((_view_call("view-next", _message("surface-0")),))
    _chat(service, "chat-2")
    assert current_views(service.replay_events())[-1].tool_call_id == "view-next"


def test_new_views_beyond_the_current_limit_are_refused_and_replacements_are_not(
    tmp_path: Path,
) -> None:
    calls = [
        (_view_call(f"view-{index}", _message(f"surface-{index}")),)
        for index in range(MAX_CURRENT_VIEWS + 1)
    ]
    calls.append((_view_call("replacement", _message("surface-0")),))
    backend = _ViewBackend(*calls)
    service = _service(tmp_path, backend, "review-changes")
    # The refused view's repair, in the same turn, is the replacement.
    for index in range(MAX_CURRENT_VIEWS + 1):
        _chat(service, f"chat-{index}")

    events = service.replay_events()
    current = current_views(events)
    assert len(current) == MAX_CURRENT_VIEWS
    assert current[-1].tool_call_id == "replacement"
    refusals = [
        refusal
        for decision in _decisions(events)
        if isinstance(refusal := decision.get("refusal"), dict)
    ]
    assert [refusal["tool_call_id"] for refusal in refusals] == [f"view-{MAX_CURRENT_VIEWS}"]
    # Reusing a surfaceId satisfies the limit, so the agent may repair the call.
    assert (refusals[0]["format_error"], refusals[0]["repair"]) == (True, 1)
    assert backend.resumed == 1


def test_the_audit_export_keeps_the_digest_and_the_presenting_event_only(
    tmp_path: Path,
) -> None:
    backend = _ViewBackend((_view_call("view-1", _message()),))
    service = _service(tmp_path, backend, "review-changes")
    _chat(service)
    (presented,) = [
        event for event in service.replay_events() if event.kind == EventKind.VIEW_PRESENTED
    ]

    (audited,) = [
        record
        for record in service.audit_log.read()
        if record.event_type == EventKind.VIEW_PRESENTED
    ]
    assert audited.sequence == presented.sequence
    assert {
        key: value for key, value in audited.payload.items() if key != "session_event_hash"
    } == {
        "tool_call_id": "view-1",
        "view_sha256": presented.payload["view_sha256"],
        "origin": {"kind": "agent"},
    }
    assert "Cohort summary" not in json.dumps(
        [record.payload for record in service.audit_log.read()]
    )


def test_current_views_are_the_same_after_replay(tmp_path: Path) -> None:
    def run(service_factory: Callable[[], SessionService]) -> SessionService:
        service = service_factory()
        _chat(service)
        return service

    backend = _ViewBackend((_view_call("view-1", _message()),))
    service = run(lambda: _service(tmp_path, backend, "review-changes"))
    before = current_views(service.replay_events())
    service.close()

    reopened = _service(tmp_path, _ViewBackend(), "review-changes")
    try:
        after = current_views(reopened.replay_events())
    finally:
        reopened.close()
    assert after == before
    assert after[0].record.root == before[0].record.root


def test_a_set_with_outside_work_and_a_refused_view_waits_and_is_refused(
    tmp_path: Path,
) -> None:
    service_call = ProposedToolCall(
        tool_call_id="record-1",
        action_id="action-record-1",
        tool_name="propose_record",
        risk="low",
        summary="Record the result",
        arguments={"record": "synthetic"},
    )
    backend = _ViewBackend((_view_call("view-1", "not a view"), service_call))
    service = _service(tmp_path, backend, "review-changes")
    service._external_actions = cast(
        ExternalActionAdapter, SimpleNamespace(tool_names=frozenset({"propose_record"}))
    )
    _chat(service)
    assert _decisions(service.replay_events()) == []

    _approve(service)

    (decision,) = _decisions(service.replay_events())
    assert (decision["actor_id"], decision["decision"]) == ("human", "denied")
    assert backend.executed == []
    assert backend.reasons[0] is not None
    assert backend.resumed == 0


def test_an_interrupted_refusal_still_returns_the_refusal_after_restart(tmp_path: Path) -> None:
    class _Interrupted(BaseException):
        """Stands in for the process stopping where it is raised."""

    backend = _ViewBackend((_view_call("view-1", "not a view"),))
    service = _service(tmp_path, backend, "review-all")

    def interrupt(event: SessionEvent, *, required: bool = False) -> tuple[SessionEvent, ...]:
        del event, required
        del service._checkpoint_boundary
        raise _Interrupted

    service._checkpoint_boundary = interrupt  # type: ignore[method-assign, assignment]
    with pytest.raises(_Interrupted):
        _chat(service)
    assert backend.reasons == []
    service.close()

    restarted = _service(tmp_path, backend, "review-all")
    try:
        restarted.reconcile()
        (reason,) = backend.reasons
        assert reason is not None
        assert reason.startswith("Heartwood refused the present_view call: VALIDATION_FAILED")
        # Recovery delivers the refusal without continuing the run.
        assert backend.resumed == 0
        assert not restarted.store.unresolved_command_ids()
        assert presented_views(restarted.replay_events()) == ()
    finally:
        restarted.close()


def test_a_denied_or_failed_view_records_nothing(tmp_path: Path) -> None:
    backend = _ViewBackend((_view_call("view-1", _message()),), (_view_call("view-2", _message()),))
    service = _service(tmp_path, backend, "review-all")
    _chat(service)
    group = backend.pending_action_group(session_id=_SESSION)
    assert group is not None
    service.handle(
        _command(CommandKind.DENY, "deny-1", target_type="action-set", target_id=group.group_id)
    )
    assert backend.reasons == [None]

    backend.exit_code = 1
    _chat(service, "chat-2")
    _approve(service)

    assert backend.executed == ["view-2"]
    assert presented_views(service.replay_events()) == ()


def test_the_size_limit_applies_to_the_view_as_compact_utf8() -> None:
    view = _message()
    view["createSurface"]["dataModel"]["notes"] = ["数" * 1000] * 10
    record = agent_view({"view": view})
    assert record.message.create_surface.data_model["notes"] == ["数" * 1000] * 10


def test_a_stop_between_the_view_and_its_execution_record_keeps_one_view(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class _Interrupted(BaseException):
        """Stands in for the process stopping where it is raised."""

    backend = _ViewBackend((_view_call("view-1", _message()),))
    service = _service(tmp_path, backend, "review-all")
    _chat(service)
    record_event = service._record_event

    def stop_at_execution(kind: EventKind, payload: dict[str, JsonValue]) -> SessionEvent:
        if kind == EventKind.TOOL_EXECUTION_RECORDED:
            raise _Interrupted
        return record_event(kind, payload)

    monkeypatch.setattr(service, "_record_event", stop_at_execution)
    with pytest.raises(_Interrupted):
        _approve(service)
    monkeypatch.undo()
    assert len(presented_views(service.replay_events())) == 1
    service.close()

    # The backend reports the execution again after the restart.
    restarted = _service(tmp_path, backend, "review-all")
    try:
        restarted._accept_backend_events(
            (
                BackendToolExecutionEvent(
                    tool_execution=ToolExecution(
                        tool_call_id="view-1",
                        action_id="action-view-1",
                        tool_name=PRESENT_VIEW_TOOL,
                        exit_code=0,
                        summary="Tool call dispatched to client.",
                    )
                ),
            )
        )
        events = restarted.replay_events()
        assert [view.tool_call_id for view in presented_views(events)] == ["view-1"]
        assert [
            event.payload["tool_call_id"]
            for event in events
            if event.kind == EventKind.TOOL_EXECUTION_RECORDED
        ] == ["view-1"]
    finally:
        restarted.close()
