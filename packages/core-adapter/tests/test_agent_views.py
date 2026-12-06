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
    MAX_VIEWS_PER_TURN,
    PRESENT_VIEW_TOOL,
    agent_view,
    current_views,
    presented_views,
    view_digest,
)
from heartwood.core_adapter.external_actions import ExternalActionAdapter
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
    assert reason.endswith("No action in this set ran.")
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
    assert "message" not in audited
    assert "path" not in audited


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
    assert backend.executed == []
    assert backend.reasons[0] is not None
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
    for index in range(len(calls)):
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
