# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

from __future__ import annotations

import asyncio
import subprocess
import threading
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal, cast
from unittest.mock import Mock, patch

import pytest
from textual.containers import Vertical
from textual.css.query import NoMatches
from textual.pilot import Pilot
from textual.widgets import Input, OptionList, RichLog, Static, TabbedContent, Tree

from heartwood.cli._interactive import (
    InteractionResult,
    InteractiveSession,
    format_action_record_lines,
    format_action_settings,
    format_projection_lines,
    interaction_activity,
)
from heartwood.cli._tui import (
    ActionModeScreen,
    HeartwoodTerminalApp,
    _line_style,
    _mode_option_prompt,
    _risk_presentation,
    _unavailable_mode_summary,
)
from heartwood.cli._workflow_screen import WorkflowScreen
from heartwood.gateway import (
    ActionSettingsError,
    ProjectContext,
    ProjectionActionOutcome,
    ProjectionActionRecord,
    ProjectionAffectedPath,
    ProjectionApprovalGroup,
    ProjectionFileEditorActionDetails,
    ProjectionLifecycleState,
    ProjectionMessage,
    ProjectionOtherActionDetails,
    ProjectionOutsideContent,
    ProjectionOutsideOperationActionDetails,
    ProjectionResearcherNotice,
    ProjectionResearcherStatus,
    ProjectionSubagent,
    ProjectionSuggestion,
    ProjectionTask,
    ProjectionTaskActionDetails,
    ProjectionTerminalActionDetails,
    ProjectionUsage,
    RestGateway,
    RestRequest,
    SessionGateway,
    SessionLifecycle,
    SessionProjection,
    action_mode_label,
    action_risk_label,
    action_tool_label,
)
from heartwood.gateway._session_projection import projection_session_end
from heartwood.schemas import (
    ActionModeOptionResponse,
    ActionSettingsResponse,
    WorkspaceTreeResponse,
)
from heartwood.schemas.review import ReviewCandidate, ReviewProposals
from heartwood.session import EventKind, JsonValue


def _log_text(app: HeartwoodTerminalApp, selector: str) -> str:
    """Return a log's text, or nothing while its tab has not mounted it yet."""
    try:
        log = app.query_one(selector, RichLog)
    except NoMatches:
        return ""
    return "".join(line.text for line in log.lines)


async def _wait_for_tui(
    pilot: Pilot[None],
    condition: Callable[[], bool],
    *,
    description: str,
    timeout: float = 10.0,
) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not condition():
        if loop.time() >= deadline:
            raise AssertionError(f"Timed out waiting for {description}.")
        await pilot.pause(0.05)


def _action_mode_screen_is_ready(app: HeartwoodTerminalApp) -> bool:
    screen = app.screen
    if not isinstance(screen, ActionModeScreen):
        return False
    return any(
        isinstance(option, OptionList) and option.has_focus
        for option in screen.query("#action-mode-options")
    )


def _test_action_settings() -> ActionSettingsResponse:
    return {
        "schema_version": "heartwood.action-settings.v1",
        "review_mode": "review-all",
        "default_mode": "review-all",
        "scope": "launch",
        "scope_description": "Applies to this test project.",
        "presentation": {
            "risk_labels": {
                "low": "Low Risk",
                "medium": "Medium Risk",
                "high": "High Risk",
            },
            "state_labels": {
                "approved": "Approved",
                "awaiting-review": "Awaiting Review",
                "failed": "Failed",
                "outcome-unknown": "Outcome Unknown",
                "proposed": "Proposed",
                "rejected": "Rejected",
                "running": "Running",
                "succeeded": "Succeeded",
            },
            "tool_labels": {
                "file_editor": "File Change",
                "terminal": "Terminal Command",
            },
            "other_tool_label_template": "{tool_name} Action",
            "unknown_risk_label": "Not Classified",
            "unknown_tool_label": "Tool Action",
        },
        "change_allowed": True,
        "change_blocked_reason": None,
        "modes": [
            {
                "allowed": True,
                "automatic": [],
                "description": "Review every proposed action set.",
                "label": "Review Every Action",
                "mode": "review-all",
                "unavailable_reason": None,
            }
        ],
    }


def _approval_action(
    tool_call_id: str,
    *,
    tool_name: str,
    risk: Literal["high", "low", "medium", "unknown"] = "unknown",
    summary: str,
    arguments: dict[str, JsonValue] | None = None,
    group_id: str = "action-set-synthetic",
    sequence: int = 0,
) -> ProjectionActionRecord:
    action_arguments: dict[str, JsonValue] = {} if arguments is None else arguments
    details: (
        ProjectionTerminalActionDetails
        | ProjectionFileEditorActionDetails
        | ProjectionOtherActionDetails
    )
    if tool_name == "terminal":
        details = ProjectionTerminalActionDetails(
            command=str(action_arguments.get("command", "")),
        )
    elif tool_name == "file_editor":
        operation_value = str(action_arguments.get("command", "unknown"))
        operation = (
            cast(
                Literal["view", "create", "str_replace", "insert", "undo_edit"],
                operation_value,
            )
            if operation_value
            in {
                "view",
                "create",
                "str_replace",
                "insert",
                "undo_edit",
            }
            else "unknown"
        )
        details = ProjectionFileEditorActionDetails(
            operation=operation,
            path=(str(action_arguments["path"]) if "path" in action_arguments else None),
        )
    else:
        details = ProjectionOtherActionDetails()
    return ProjectionActionRecord(
        tool_call_id=tool_call_id,
        group_id=group_id,
        tool_name=tool_name,
        risk=risk,
        summary=summary,
        arguments=action_arguments,
        details=details,
        state="awaiting-review",
        proposed_sequence=sequence,
        updated_sequence=sequence,
    )


def test_terminal_workflow_form_starts_without_an_agent_call(tmp_path: Path) -> None:
    from textual.widgets import Button

    (tmp_path / "data.csv").write_text("x\n1\n")
    (tmp_path / "dictionary.json").write_text("{}")
    gateway = SessionGateway(project=ProjectContext(tmp_path), env={})

    async def exercise() -> None:
        session = InteractiveSession(gateway, session_id="workflow")
        app = HeartwoodTerminalApp(session)
        async with app.run_test(size=(80, 30)) as pilot:
            await pilot.pause()
            app.action_show_workflow()
            await pilot.pause()
            assert isinstance(app.screen, WorkflowScreen)
            app.screen.query_one("#workflow-input-0", Input).value = "data.csv"
            app.screen.query_one("#workflow-input-1", Input).value = "dictionary.json"
            app.screen.query_one("#workflow-output", Input).value = "x" * 513
            app.screen.query_one("#workflow-start", Button).focus()
            await pilot.press("enter")
            assert isinstance(app.screen, WorkflowScreen)
            assert session.replay().workflow is None
            app.screen.query_one("#workflow-output", Input).value = "results"
            app.screen.query_one("#workflow-start", Button).focus()
            await pilot.press("enter")
            await _wait_for_tui(
                pilot,
                lambda: session.replay().workflow is not None,
                description="workflow setup to persist",
            )
            run = session.replay().workflow
            assert run is not None
            assert run.phase == "ready"
            assert session.replay().conversation == ()
            assert session.submit("/workflow cancel").error
            session.submit("/workflow")
            cancelled = session.submit("/workflow cancel")
            assert cancelled.projection is not None
            assert cancelled.projection.workflow is not None
            assert cancelled.projection.workflow.phase == "cancelled"

    try:
        asyncio.run(exercise())
    finally:
        gateway.stop()


def test_terminal_retries_a_failed_projection_read(tmp_path: Path) -> None:
    gateway = SessionGateway(project=ProjectContext(tmp_path), env={})
    session = InteractiveSession(gateway, session_id="read-retry")
    projection = session.replay()

    async def exercise() -> None:
        app = HeartwoodTerminalApp(session)
        with patch.object(session, "replay", side_effect=[OSError("Read failed."), projection]):
            async with app.run_test(size=(80, 30)) as pilot:
                await _wait_for_tui(
                    pilot,
                    lambda: app._projection is projection,
                    description="projection refresh after a failed read",
                )

    try:
        asyncio.run(exercise())
    finally:
        gateway.stop()


def test_terminal_ignores_a_projection_read_finishing_during_unmount(tmp_path: Path) -> None:
    from textual import events
    from textual.message import Message

    gateway = SessionGateway(project=ProjectContext(tmp_path), env={})
    armed = threading.Event()
    release = threading.Event()
    delivered = threading.Event()
    gated_reader: list[int] = []

    class GatedSession(InteractiveSession):
        def replay(self) -> SessionProjection:
            projection = super().replay()
            if not armed.is_set():
                return projection
            gated_reader.append(threading.get_ident())
            assert release.wait(timeout=10)
            # A changed projection must be rendered, which needs the conversation widget.
            return projection.model_copy(update={"revision": projection.revision + 1})

    session = GatedSession(gateway, session_id="shutdown")
    app = HeartwoodTerminalApp(session)
    finish_from_worker = app._finish_from_worker

    def record_delivery(callback: Callable[..., None], *args: object, **kwargs: object) -> None:
        finish_from_worker(callback, *args, **kwargs)
        if threading.get_ident() in gated_reader:
            assert len(args) == 1
            assert isinstance(args[0], SessionProjection)
            delivered.set()

    def finish_read_after_conversation_is_removed(message: Message) -> None:
        # Runs on the app thread during shutdown: once the widgets are gone, let the
        # blocked projection read complete and queue its result before shutdown continues.
        if not (isinstance(message, events.Unmount) and armed.is_set()):
            return
        if release.is_set():
            return
        if not app.default_screen.query("#conversation"):
            release.set()
            assert delivered.wait(timeout=10)

    async def exercise() -> SessionProjection | None:
        async with app.run_test(
            size=(80, 30), message_hook=finish_read_after_conversation_is_removed
        ) as pilot:
            await _wait_for_tui(
                pilot,
                lambda: app._projection is not None and not app._projection_read_in_flight,
                description="initial projection read",
            )
            armed.set()
            app._sync_projection()
            await _wait_for_tui(
                pilot, lambda: bool(gated_reader), description="gated projection read"
            )
            initial_projection = app._projection
        return initial_projection

    try:
        with patch.object(app, "_finish_from_worker", record_delivery):
            initial_projection = asyncio.run(exercise())
    finally:
        release.set()
        gateway.stop()
    assert delivered.is_set()
    assert app._projection is initial_projection


@pytest.mark.parametrize("close_loop", [False, True], ids=["app-detached", "loop-closed"])
def test_terminal_ignores_a_worker_result_after_app_exit(tmp_path: Path, close_loop: bool) -> None:
    gateway = SessionGateway(project=ProjectContext(tmp_path), env={})
    release = threading.Event()
    returned = threading.Event()
    applied = threading.Event()

    class ExitingApp(HeartwoodTerminalApp):
        def on_mount(self) -> None:
            super().on_mount()
            self.exit()

    app = ExitingApp(InteractiveSession(gateway, session_id="shutdown"))

    def finish() -> None:
        assert release.wait(timeout=10)
        app._finish_from_worker(applied.set)
        returned.set()

    worker = threading.Thread(target=finish)

    async def exercise() -> None:
        await app.run_async(headless=True)
        assert app._loop is None
        if not close_loop:
            release.set()
            assert await asyncio.to_thread(returned.wait, 10)

    worker.start()
    try:
        asyncio.run(exercise())
    finally:
        release.set()
        worker.join(timeout=10)
        gateway.stop()
    assert returned.is_set()
    assert not applied.is_set()


def test_terminal_ignores_a_worker_result_before_mount(tmp_path: Path) -> None:
    gateway = SessionGateway(project=ProjectContext(tmp_path), env={})
    app = HeartwoodTerminalApp(InteractiveSession(gateway, session_id="shutdown"))
    apply_result = Mock()

    try:
        app._finish_from_worker(apply_result)
    finally:
        gateway.stop()

    apply_result.assert_not_called()


def test_terminal_propagates_worker_scheduling_failure_on_open_loop(tmp_path: Path) -> None:
    gateway = SessionGateway(project=ProjectContext(tmp_path), env={})
    app = HeartwoodTerminalApp(InteractiveSession(gateway, session_id="shutdown"))
    error = RuntimeError("Worker result scheduling failed.")

    async def exercise() -> None:
        loop = asyncio.get_running_loop()
        apply_result = Mock()
        with (
            patch.object(app, "_worker_result_loop", loop),
            patch.object(loop, "call_soon_threadsafe", side_effect=error),
            pytest.raises(RuntimeError) as raised,
        ):
            app._finish_from_worker(apply_result)
        assert raised.value is error
        apply_result.assert_not_called()

    try:
        asyncio.run(exercise())
    finally:
        gateway.stop()


def test_terminal_activity_status_is_not_refreshed_during_shutdown(tmp_path: Path) -> None:
    from textual import events
    from textual.message import Message

    gateway = SessionGateway(project=ProjectContext(tmp_path), env={})
    app = HeartwoodTerminalApp(InteractiveSession(gateway, session_id="shutdown"))
    refreshed: list[bool] = []

    def tick_after_status_is_removed(message: Message) -> None:
        # Runs on the app thread, as the activity timer does, once shutdown removed #status.
        if refreshed or not isinstance(message, events.Unmount):
            return
        if not app.default_screen.query("#status"):
            app._refresh_working_status()
            refreshed.append(True)

    async def exercise() -> None:
        async with app.run_test(size=(80, 30), message_hook=tick_after_status_is_removed) as pilot:
            await _wait_for_tui(
                pilot, lambda: app._projection is not None, description="first projection"
            )
            app._set_busy(True, activity=interaction_activity("inspect the project"))

    try:
        asyncio.run(exercise())
    finally:
        gateway.stop()
    assert refreshed


def test_terminal_ignores_workspace_selections_during_shutdown(tmp_path: Path) -> None:
    from textual import events
    from textual.message import Message

    gateway = SessionGateway(project=ProjectContext(tmp_path), env={})
    app = HeartwoodTerminalApp(InteractiveSession(gateway, session_id="shutdown"))
    handled: list[str] = []

    def select_after_preview_is_removed(message: Message) -> None:
        if not isinstance(message, events.Unmount):
            return
        if "file" not in handled and not app.default_screen.query("#file-preview"):
            app._show_workspace_file("analysis.py")
            handled.append("file")
        if "diff" not in handled and not app.default_screen.query("#change-preview"):
            app._show_workspace_diff("analysis.py")
            handled.append("diff")

    async def exercise() -> None:
        async with app.run_test(message_hook=select_after_preview_is_removed) as pilot:
            await _wait_for_tui(
                pilot, lambda: app._projection is not None, description="first projection"
            )

    try:
        asyncio.run(exercise())
    finally:
        gateway.stop()
    assert set(handled) == {"file", "diff"}
    assert app._selected_file_path is None
    assert app._selected_change_path is None


def test_plain_workflow_setup_and_keyboard_stage_controls(tmp_path: Path) -> None:
    (tmp_path / "data sample.csv").write_text("x\n1\n")
    (tmp_path / "dictionary.json").write_text("{}")
    gateway = SessionGateway(project=ProjectContext(tmp_path), env={})
    session = InteractiveSession(gateway, session_id="workflow")

    async def exercise() -> None:
        assert session.submit("/workflow start dataset-readiness invalid").error
        assert session.submit("/workflow start dataset-readiness data=a data=b").error
        assert session.replay().workflow is None
        result = session.submit(
            '/workflow start dataset-readiness data="data sample.csv" '
            'dictionary=dictionary.json output="analysis results"'
        )
        assert result.projection is not None
        assert result.projection.workflow is not None
        assert result.projection.workflow.binding.output_directory == "analysis results"
        assert not result.projection.conversation
        app = HeartwoodTerminalApp(session)
        async with app.run_test(size=(80, 30)) as pilot:
            await pilot.pause()
            app.action_show_workflow()
            await pilot.pause()
            assert isinstance(app.screen, WorkflowScreen)
            choices = app.screen.query_one("#workflow-actions", OptionList)
            choices.highlighted = 1
            choices.focus()
            await pilot.press("enter")
            await _wait_for_tui(
                pilot,
                lambda: (run := session.replay().workflow) is not None and run.phase == "cancelled",
                description="workflow cancellation to persist",
            )
            assert not session.replay().conversation
            # The test does not leave while the workflow command still runs.
            await _wait_for_tui(pilot, lambda: not app._busy, description="the workflow command")

    try:
        asyncio.run(exercise())
    finally:
        gateway.stop()


def test_terminal_workflow_catalog_preserves_shared_availability(tmp_path: Path) -> None:
    gateway = SessionGateway(project=ProjectContext(tmp_path), env={})
    try:
        session = InteractiveSession(gateway, session_id="catalog")
        assert session.research_workflows() == gateway.research_workflows()
        result = session.submit("/workflows")
        assert result.message is not None
        for entry in gateway.research_workflows().workflows:
            suffix = "" if entry.available else " (not yet available)"
            assert entry.definition.label + suffix in result.message
        assert not result.events
        assert not gateway._services
        assert list(tmp_path.iterdir()) == []
    finally:
        gateway.stop()


def test_plain_terminal_marks_bounded_action_output_as_truncated() -> None:
    action = _approval_action(
        "tool-1",
        tool_name="terminal",
        summary="Run focused tests",
        arguments={"command": "pytest tests/test_analysis.py"},
    ).model_copy(
        update={
            "affected_paths": (
                ProjectionAffectedPath(
                    path="results/report.txt",
                    effect="modified",
                ),
            ),
            "decision": "approved",
            "state": "failed",
            "outcome": ProjectionActionOutcome(
                exit_code=1,
                summary="terminal failed",
                result="synthetic failure\n",
                result_truncated=True,
            ),
        }
    )

    rendered = "\n".join(format_action_record_lines(action))

    assert "$ pytest tests/test_analysis.py" in rendered
    assert "decision approved (complete action set)" in rendered
    assert '"command":"pytest tests/test_analysis.py"' in rendered
    assert "modified results/report.txt (file-editor-action)" in rendered
    assert "synthetic failure" in rendered
    assert "[output truncated]" in rendered


def test_plain_terminal_renders_every_typed_action_and_automatic_decision() -> None:
    automatic_action = _approval_action(
        "view-1",
        tool_name="file_editor",
        summary="View a file",
    ).model_copy(
        update={"decision": "approved", "state": "succeeded", "automatic_rule": "read.file-view"}
    )
    researcher_action = automatic_action.model_copy(update={"automatic_rule": None})
    assert format_action_record_lines(automatic_action) != format_action_record_lines(
        researcher_action
    )
    assert any("read.file-view" in line for line in format_action_record_lines(automatic_action))

    file_action = _approval_action(
        "file-1",
        tool_name="file_editor",
        summary="Edit a file",
    ).model_copy(
        update={
            "group_id": None,
            "decision": "approved",
            "state": "succeeded",
            "affected_paths": (
                ProjectionAffectedPath(
                    path="results/summary.txt",
                    effect="created",
                ),
            ),
        }
    )
    specialist_action = _approval_action(
        "task-1",
        tool_name="task",
        summary="Delegate the analysis",
    ).model_copy(
        update={
            "details": ProjectionTaskActionDetails(subagent_type="research-planner"),
        }
    )
    other_action = _approval_action(
        "other-1",
        tool_name="synthetic_tool",
        summary="Run a custom action",
        arguments={"target": "results"},
    )

    rendered = "\n".join(
        line
        for action in (file_action, specialist_action, other_action)
        for line in format_action_record_lines(action)
    )

    assert "[Succeeded] Model-proposed file operation: unknown path unavailable" in rendered
    assert "created results/summary.txt (file-editor-action)" in rendered
    # A heading without a catalog role names the model as the author of its text.
    assert "[Awaiting Review] Model-provided specialist name: research-planner" in rendered
    assert "Model-provided summary: Run a custom action" in rendered
    assert '    Exact arguments proposed by the model: {"target":"results"}' in rendered
    assert "arguments: " not in rendered


def test_terminal_projection_renders_control_sequences_visibly() -> None:
    action = _approval_action(
        "tool-control",
        tool_name="terminal",
        summary="Run\x1b]0;spoofed\x07 command",
        arguments={"command": "printf '\\033]0;spoofed\\007'"},
    ).model_copy(
        update={
            "state": "failed",
            "decision": "approved",
            "outcome": ProjectionActionOutcome(
                exit_code=1,
                summary="failed\x9b31m",
                result="before\x1b]0;spoofed\x07after\u202e",
            ),
        }
    )
    projection = SessionProjection(
        session_id="terminal-controls",
        event_count=1,
        revision=0,
        conversation=(
            ProjectionMessage(
                id="message-control",
                sequence=0,
                role="agent",
                label="Agent\x1b[31m",
                content="message\x1b]0;spoofed\x07\u202e",
            ),
        ),
        actions=(action,),
        streaming_text="stream\x1b[2J",
    )

    rendered = "\n".join(format_projection_lines(projection))

    assert "\x1b" not in rendered
    assert "\x07" not in rendered
    assert "\x9b" not in rendered
    assert "\u202e" not in rendered
    assert "\\x1b" in rendered
    assert "\\x07" in rendered
    assert "\\x9b" in rendered
    assert "\\u202e" in rendered


def test_invalid_workspace_command_does_not_end_the_interactive_session(
    tmp_path: Path,
) -> None:
    gateway = SessionGateway(
        project=ProjectContext(tmp_path),
        env={},
        backend_id="deterministic",
    )
    session_id = gateway.default_session()["session_id"]
    session = InteractiveSession(gateway, session_id=session_id)

    rejected = session.submit("/show ../outside.txt")
    continued = session.submit("/help")

    assert rejected.error is True
    assert rejected.message is not None
    assert rejected.message.startswith("HW-WORKSPACE-001:")
    assert continued.error is False
    assert continued.message is not None
    assert "/files" in continued.message


def test_interactive_workspace_commands_share_the_gateway_inspector(
    tmp_path: Path,
) -> None:
    (tmp_path / "analysis.py").write_text("answer = 42\n", encoding="utf-8")
    gateway = SessionGateway(
        project=ProjectContext(tmp_path),
        env={},
        backend_id="deterministic",
    )
    session = InteractiveSession(
        gateway,
        session_id=gateway.default_session()["session_id"],
    )

    files = session.submit("/files")
    nested_files = session.submit("/files .")
    shown = session.submit("/show analysis.py")
    changes = session.submit("/changes")
    diff = session.submit("/changes analysis.py")
    unknown = session.submit("/future-command")

    assert files.message is not None
    assert "analysis.py" in files.message
    assert nested_files.message is not None
    assert "analysis.py" in nested_files.message
    assert shown.message is not None
    assert "answer = 42" in shown.message
    assert changes.message is not None
    assert "Project changes" in changes.message
    assert diff.message is not None
    assert "analysis.py" in diff.message
    assert unknown.message == "Unknown command: /future-command"


def test_interactive_session_stable_wait_has_a_deterministic_deadline() -> None:
    class RunningSession(InteractiveSession):
        def __init__(self) -> None:
            self.session_id = "running"
            self.replay_count = 0

        def replay(self) -> SessionProjection:
            self.replay_count += 1
            return SessionProjection(
                session_id=self.session_id,
                event_count=1,
                revision=0,
                lifecycle=ProjectionLifecycleState(status=SessionLifecycle.RUNNING),
            )

    session = RunningSession()
    now = 0.0
    sleeps: list[float] = []

    def monotonic() -> float:
        return now

    def sleep(duration: float) -> None:
        nonlocal now
        sleeps.append(duration)
        now += duration

    with (
        patch("heartwood.cli._interactive.time.monotonic", side_effect=monotonic),
        patch("heartwood.cli._interactive.time.sleep", side_effect=sleep),
        pytest.raises(
            TimeoutError,
            match=r"session running remained active for 0\.5 seconds",
        ),
    ):
        session.wait_until_stable(poll_interval=0.2, timeout=0.5)

    assert sleeps == pytest.approx([0.2, 0.2, 0.1])
    assert session.replay_count == 4


def test_interactive_session_uses_gateway_commands_and_persisted_replay(
    tmp_path: Path,
) -> None:
    gateway = SessionGateway(
        project=ProjectContext(tmp_path),
        env={},
        backend_id="deterministic",
    )
    gateway.start()
    try:
        session = InteractiveSession(gateway, session_id="terminal")

        task = session.submit("summarize the synthetic cohort")
        locked = session.submit("/permissions review-changes")
        tightened = session.submit("/permissions review-all")
        stale = session.submit("/allow action-set-not-displayed")
        allowed = session.submit("/allow")
        session.wait_until_stable()
        invalid = session.submit("/allow")
        replay = session.submit("/replay")

        assert not task.failed
        assert task.projection is not None
        assert any(
            message.role == "user" and "summarize" in message.content
            for message in task.projection.conversation
        )
        assert locked.error
        assert not tightened.error
        assert stale.failed
        assert not any(
            str(event.kind) == EventKind.APPROVAL_RECORDED.value for event in stale.events
        )
        assert not allowed.failed
        assert any(
            str(event.kind) == EventKind.CONFIRMATION_RESOLVED.value
            and event.payload.get("decision") == "approved"
            for event in allowed.events
        )
        assert invalid.message == "No actions are awaiting review."
        assert invalid.error
        assert replay.events == ()
        assert replay.projection == session.replay()
        assert replay.replace_transcript

        audit_export = session.submit("/audit-export")
        assert audit_export.projection is None
        assert audit_export.message is not None
        assert audit_export.message.startswith("Audit export: ")
        assert audit_export.message.endswith("audit-export.jsonl")
        assert audit_export.events[-1].kind == EventKind.AUDIT_EXPORT_RECORDED

        action_settings = session.submit("/permissions")
        specialists = session.submit("/specialists")
        selected = session.submit("/permissions review-outside-effects")
        assert "Review Every Action" in (action_settings.message or "")
        assert "/permissions review-changes" in (action_settings.message or "")
        assert "Research Planner" in (specialists.message or "")
        assert "Analysis Implementer" in (specialists.message or "")
        assert "Not available in this release" in (specialists.message or "")
        assert selected.failed
        assert gateway.action_settings()["review_mode"] == "review-all"
    finally:
        gateway.stop()


def test_terminal_and_browser_consume_the_same_gateway_projection(tmp_path: Path) -> None:
    gateway = SessionGateway(
        project=ProjectContext(tmp_path),
        env={},
        backend_id="deterministic",
    )
    session = InteractiveSession(gateway, session_id="shared-projection")
    try:
        session.submit("inspect the synthetic workspace")

        terminal_projection = session.replay()
        browser_response = RestGateway(gateway).handle(
            RestRequest(
                method="GET",
                path="/sessions/shared-projection/projection",
            )
        )

        assert browser_response.status_code == 200
        assert browser_response.body == terminal_projection.safe_dict()
    finally:
        gateway.stop()


def test_textual_terminal_submits_without_blocking_and_replays_session(
    tmp_path: Path,
) -> None:
    gateway = SessionGateway(
        project=ProjectContext(tmp_path),
        env={},
        backend_id="deterministic",
    )
    gateway.start()

    async def exercise() -> None:
        session = InteractiveSession(gateway, session_id="tui")
        app = HeartwoodTerminalApp(session)
        async with app.run_test(size=(64, 22)) as pilot:
            composer = app.query_one("#composer", Input)
            await _wait_for_tui(
                pilot,
                lambda: composer.has_focus,
                description="the composer to receive initial focus",
            )
            composer.value = "inspect the synthetic workspace"
            await pilot.press("enter")
            approval = app.query_one("#approval", Vertical)
            options = app.query_one("#approval-options", OptionList)
            await _wait_for_tui(
                pilot,
                lambda: approval.display and composer.disabled and options.has_focus,
                description="the action review to receive focus",
            )

            assert composer.disabled
            assert approval.display
            assert options.has_focus
            conversation = app.query_one("#conversation", RichLog)
            assert str(conversation.lines).count("You: inspect the synthetic workspace") == 1

            await pilot.press("enter")
            await _wait_for_tui(
                pilot,
                lambda: (
                    not app.query_one("#approval", Vertical).display
                    and not app.query_one("#composer", Input).disabled
                ),
                description="the rejected action set to return control to the composer",
            )

            assert app.query_one("#composer", Input).disabled is False
            assert any(
                message.role == "trace" and message.content == "Action set rejected (1 action)"
                for message in session.replay().conversation
            )
            assert len(conversation.lines) > 0
            assert str(conversation.lines).count("You: inspect the synthetic workspace") == 1
            assert session.replay().event_count > 0

            composer.value = "/replay"
            await pilot.press("enter")
            await asyncio.wait_for(app.workers.wait_for_complete(), timeout=10.0)
            await pilot.pause()
            assert app.query_one("#composer", Input).disabled is False
            assert str(conversation.lines).count("You: inspect the synthetic workspace") == 1

    try:
        asyncio.run(exercise())
    finally:
        gateway.stop()


def test_textual_terminal_inspects_files_and_changes_without_a_local_reducer(
    tmp_path: Path,
) -> None:
    analysis = tmp_path / "analysis.py"
    analysis.write_text("answer = 41\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(["git", "add", "analysis.py"], cwd=tmp_path, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Heartwood Test",
            "-c",
            "user.email=heartwood@example.invalid",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-qm",
            "Add synthetic analysis",
        ],
        cwd=tmp_path,
        check=True,
    )
    analysis.write_text("answer = 42\n", encoding="utf-8")
    markup_name = "[not-a-style].txt"
    (tmp_path / markup_name).write_text("literal filename\n", encoding="utf-8")
    gateway = SessionGateway(
        project=ProjectContext(tmp_path),
        env={},
        backend_id="deterministic",
    )
    gateway.start()

    async def exercise() -> None:
        app = HeartwoodTerminalApp(InteractiveSession(gateway, session_id="workspace-tui"))
        async with app.run_test(size=(80, 24)) as pilot:
            tree = app.query_one("#file-tree", Tree)
            await _wait_for_tui(
                pilot,
                lambda: (
                    {node.data for node in tree.root.children if node.data is not None}
                    >= {"analysis.py", markup_name}
                ),
                description="the bounded project tree",
            )
            markup_node = next(node for node in tree.root.children if node.data == markup_name)
            assert str(markup_node.label) == markup_name

            app.action_show_files()
            assert app.query_one("#workspace-tabs", TabbedContent).active == "files-pane"
            file_node = next(node for node in tree.root.children if node.data == "analysis.py")
            tree.select_node(file_node)
            tree.action_select_cursor()
            await _wait_for_tui(
                pilot,
                lambda: "answer = 42" in _log_text(app, "#file-preview"),
                description="the selected file preview",
            )

            app.action_show_changes()
            assert app.query_one("#workspace-tabs", TabbedContent).active == "changes-pane"
            changes = app.query_one("#change-list", OptionList)
            await _wait_for_tui(
                pilot,
                lambda: any(path == "analysis.py" for path in app._change_paths.values()),
                description="the changed-file list",
            )
            changes.highlighted = next(
                index
                for index, path in enumerate(app._change_paths.values())
                if path == "analysis.py"
            )
            await _wait_for_tui(
                pilot,
                lambda: "answer = 42" in _log_text(app, "#change-preview"),
                description="the selected change preview",
            )

            analysis.write_text("answer = 43\n", encoding="utf-8")
            app._request_workspace_overview()
            await _wait_for_tui(
                pilot,
                lambda: (
                    "answer = 43" in _log_text(app, "#file-preview")
                    and "answer = 43" in _log_text(app, "#change-preview")
                ),
                description="the preserved file and change selections after refresh",
            )

            with (
                patch.object(app.session, "workspace_file", side_effect=OSError("Read failed.")),
                patch.object(app.session, "workspace_diff", side_effect=OSError("Diff failed.")),
            ):
                app._request_workspace_overview()
                await _wait_for_tui(
                    pilot,
                    lambda: (
                        "Read failed." in _log_text(app, "#file-preview")
                        and "Diff failed." in _log_text(app, "#change-preview")
                    ),
                    description="the refreshed previews to report their read failures",
                )

    try:
        asyncio.run(exercise())
    finally:
        gateway.stop()


def test_textual_terminal_discards_a_stale_workspace_overview(
    tmp_path: Path,
) -> None:
    (tmp_path / "current.txt").write_text("current\n", encoding="utf-8")
    gateway = SessionGateway(
        project=ProjectContext(tmp_path),
        env={},
        backend_id="deterministic",
    )
    gateway.start()

    async def exercise() -> None:
        session = InteractiveSession(gateway, session_id="workspace-generation")
        app = HeartwoodTerminalApp(session)
        async with app.run_test(size=(80, 24)) as pilot:
            await asyncio.wait_for(app.workers.wait_for_complete(), timeout=10.0)
            current = session.workspace_tree()
            changes = session.workspace_changes()
            stale = cast(
                WorkspaceTreeResponse,
                {
                    **current,
                    "entries": [
                        {
                            "path": "stale.txt",
                            "name": "stale.txt",
                            "kind": "file",
                            "depth": 1,
                            "size_bytes": 6,
                        }
                    ],
                },
            )
            app._workspace_overview_generation = 100

            app._finish_workspace_overview(stale, changes, None, 99)
            tree = app.query_one("#file-tree", Tree)
            assert all(node.data != "stale.txt" for node in tree.root.children)

            app._finish_workspace_overview(current, changes, None, 100)
            await pilot.pause()
            assert any(node.data == "current.txt" for node in tree.root.children)

    try:
        asyncio.run(exercise())
    finally:
        gateway.stop()


def test_textual_terminal_appends_persisted_messages_and_replaces_transient_state() -> None:
    class ProjectionSession(InteractiveSession):
        def __init__(self) -> None:
            self.session_id = "incremental"
            self.projection = SessionProjection(
                session_id=self.session_id,
                event_count=1,
                revision=0,
                stream_epoch="process-a",
                stream_revision=1,
                lifecycle=ProjectionLifecycleState(status=SessionLifecycle.RUNNING),
                conversation=(
                    ProjectionMessage(
                        id="user-1",
                        sequence=0,
                        role="user",
                        label="You",
                        content="Inspect the synthetic project",
                    ),
                ),
                streaming_text="Inspecting",
                usage=ProjectionUsage(
                    usage_id="total",
                    purpose_label="Total Model Activity",
                    model_name="synthetic-model",
                    call_count=1,
                    prompt_tokens=10,
                    completion_tokens=2,
                ),
            )

        def replay(self) -> SessionProjection:
            return self.projection

        def action_settings(self) -> ActionSettingsResponse:
            return _test_action_settings()

    async def exercise() -> None:
        session = ProjectionSession()
        app = HeartwoodTerminalApp(session)
        async with app.run_test(size=(72, 24)) as pilot:
            conversation = app.query_one("#conversation", RichLog)
            streaming = app.query_one("#streaming", Static)
            details = app.query_one("#projection-details", RichLog)
            await _wait_for_tui(
                pilot,
                lambda: (
                    "You: Inspect the synthetic project" in str(conversation.lines)
                    and "Agent: Inspecting" in str(streaming.render())
                ),
                description="the initial projection",
            )
            first_rendered_line = conversation.lines[0]

            session.projection = session.projection.model_copy(
                update={
                    "event_count": 2,
                    "revision": 1,
                    "stream_revision": 2,
                    "lifecycle": ProjectionLifecycleState(status=SessionLifecycle.FINISHED),
                    "conversation": (
                        *session.projection.conversation,
                        ProjectionMessage(
                            id="agent-1",
                            sequence=1,
                            role="agent",
                            label="Agent",
                            content="Inspection complete",
                        ),
                    ),
                    "streaming_text": "",
                    "usage": ProjectionUsage(
                        usage_id="total",
                        purpose_label="Total Model Activity",
                        model_name="synthetic-model",
                        call_count=2,
                        prompt_tokens=20,
                        completion_tokens=5,
                    ),
                }
            )
            app._apply_projection(session.projection)
            await _wait_for_tui(
                pilot,
                lambda: "2 calls · 25 tokens" in str(details.lines),
                description="the updated projection details",
            )

            assert conversation.lines[0] is first_rendered_line
            assert str(conversation.lines).count("You: Inspect the synthetic project") == 1
            assert str(conversation.lines).count("Agent: Inspection complete") == 1
            assert not streaming.display
            assert "2 calls · 25 tokens" in str(details.lines)

    asyncio.run(exercise())


def test_textual_terminal_resets_on_stream_handoff_and_rejects_retired_epoch() -> None:
    class HandoffSession(InteractiveSession):
        def __init__(self) -> None:
            self.session_id = "handoff"
            self.projection = SessionProjection(
                session_id=self.session_id,
                event_count=1,
                revision=0,
                stream_epoch="first-process",
                stream_revision=4,
                conversation=(
                    ProjectionMessage(
                        id="old-message",
                        sequence=0,
                        role="agent",
                        label="Agent",
                        content="Old process response",
                    ),
                ),
                streaming_text="Stale partial response",
            )

        def replay(self) -> SessionProjection:
            return self.projection

        def action_settings(self) -> ActionSettingsResponse:
            return _test_action_settings()

    async def exercise() -> None:
        session = HandoffSession()
        app = HeartwoodTerminalApp(session)
        async with app.run_test(size=(72, 22)) as pilot:
            conversation = app.query_one("#conversation", RichLog)
            streaming = app.query_one("#streaming", Static)
            await _wait_for_tui(
                pilot,
                lambda: "Old process response" in str(conversation.lines),
                description="the first stream epoch",
            )
            first_epoch = session.projection
            restarted = first_epoch.model_copy(
                update={
                    "stream_epoch": "restarted-process",
                    "stream_revision": 0,
                    "conversation": (
                        ProjectionMessage(
                            id="fresh-message",
                            sequence=0,
                            role="agent",
                            label="Agent",
                            content="Fresh process response",
                        ),
                    ),
                    "streaming_text": "Fresh partial response",
                }
            )
            session.projection = restarted
            app._apply_projection(restarted)

            assert "Old process response" not in str(conversation.lines)
            assert "Fresh process response" in str(conversation.lines)
            assert "Fresh partial response" in str(streaming.render())

            delayed = first_epoch.model_copy(
                update={
                    "stream_revision": 5,
                    "streaming_text": "Delayed stale response",
                }
            )
            app._apply_projection(delayed)

            assert app._projection == restarted
            assert "Fresh process response" in str(conversation.lines)
            assert "Delayed stale response" not in str(streaming.render())

    asyncio.run(exercise())


def test_textual_gateway_reads_run_outside_the_event_loop(tmp_path: Path) -> None:
    gateway = SessionGateway(
        project=ProjectContext(tmp_path),
        env={},
        backend_id="deterministic",
    )
    gateway.start()

    class RecordingSession(InteractiveSession):
        def __init__(self) -> None:
            super().__init__(gateway, session_id="threaded-reads")
            self.replay_threads: list[int] = []
            self.action_settings_threads: list[int] = []

        def replay(self) -> SessionProjection:
            self.replay_threads.append(threading.get_ident())
            return super().replay()

        def pending_approval(self) -> ProjectionApprovalGroup | None:
            raise AssertionError("key handlers must use the cached session projection")

        def action_settings(self) -> ActionSettingsResponse:
            self.action_settings_threads.append(threading.get_ident())
            return super().action_settings()

    async def exercise() -> None:
        event_loop_thread = threading.get_ident()
        session = RecordingSession()
        app = HeartwoodTerminalApp(session)
        async with app.run_test(size=(72, 22)) as pilot:
            await _wait_for_tui(
                pilot,
                lambda: bool(
                    session.replay_threads
                    and session.action_settings_threads
                    and app._projection is not None
                ),
                description="the initial gateway reads",
            )

            app.action_focus_composer()
            app.action_pause()
            await _wait_for_tui(
                pilot,
                lambda: not app._busy,
                description="the pause command",
            )

            app.action_show_permissions()
            await _wait_for_tui(
                pilot,
                lambda: _action_mode_screen_is_ready(app),
                description="the action review mode screen",
            )

            assert event_loop_thread not in session.replay_threads
            assert event_loop_thread not in session.action_settings_threads

    try:
        asyncio.run(exercise())
    finally:
        gateway.stop()


def test_line_formatter_renders_the_gateway_owned_atomic_action_set() -> None:
    projection = SessionProjection(
        session_id="terminal-batch",
        event_count=3,
        revision=2,
        conversation=(
            ProjectionMessage(
                id="proposal",
                sequence=1,
                role="trace",
                label="Trace",
                content="Proposed terminal command",
                detail="Run the synthetic cohort command",
            ),
        ),
        task_plan=(
            ProjectionTask(
                title="Inspect the synthetic cohort",
                status="done",
                status_label="Complete",
            ),
            ProjectionTask(
                title="Write the aggregate result",
                status="in-progress",
                status_label="In Progress",
            ),
        ),
        pending_approval=ProjectionApprovalGroup(
            group_id="action-set-synthetic",
            actions=(
                _approval_action(
                    "tool-1",
                    tool_name="terminal",
                    risk="medium",
                    summary="Run the synthetic cohort command",
                    arguments={"command": "python run.py --output cohort-summary.json"},
                ),
                _approval_action(
                    "tool-2",
                    tool_name="file_editor",
                    risk="unknown",
                    summary="Write the aggregate result",
                    arguments={
                        "command": "create",
                        "path": "cohort-summary.txt",
                        "file_text": "heartwood-corrected-review-ok\n",
                    },
                ),
            ),
        ),
        usage=ProjectionUsage(
            usage_id="total",
            purpose_label="Total Model Activity",
            model_name="synthetic-model",
            call_count=2,
            prompt_tokens=120,
            completion_tokens=30,
        ),
        usage_by_purpose=(
            ProjectionUsage(
                usage_id="agent",
                purpose_label="Primary Agent",
                model_name="synthetic-model",
                call_count=2,
                prompt_tokens=120,
                completion_tokens=30,
            ),
        ),
        subagents=(
            ProjectionSubagent(
                invocation_id="task-call-1",
                task_id="task-1",
                agent_name="research-planner",
                role_label="Research Planner",
                status="completed",
                status_label="Complete",
                parent_session_id="session-test",
                parent_action_id="action-1",
                task_summary="Review the synthetic analysis plan",
                result_summary="Plan review completed",
                review_proposals=ReviewProposals(
                    candidates=(
                        ReviewCandidate(
                            candidate_id="syntax-1",
                            condition="python-source-invalid",
                            category="coding",
                            severity="high",
                            summary="Inspect source\u202e",
                            artifact_ids=("program",),
                        ),
                    )
                ),
            ),
        ),
    )

    lines = format_projection_lines(projection)
    rendered = "\n".join(lines)

    assert "Review 2 actions as one OpenHands action set:" in rendered
    assert "Run the synthetic cohort command" in rendered
    assert '"command": "python run.py --output cohort-summary.json"' in rendered
    assert "Write the aggregate result" in rendered
    assert '"file_text": "heartwood-corrected-review-ok\\n"' in rendered
    assert "Model activity: 2 calls · 150 tokens · synthetic-model" in rendered
    assert "Primary Agent: 2 calls · 150 tokens" in rendered
    assert "Task plan:" in rendered
    assert "[x] Inspect the synthetic cohort (Complete)" in rendered
    assert "[ ] Write the aggregate result (In Progress)" in rendered
    assert "Research Planner: Complete" in rendered
    assert "Model-provided task: Review the synthetic analysis plan" in rendered
    assert "Model-provided result: Plan review completed" in rendered
    assert "Unverified review proposal: Inspect source\\u202e" in rendered
    assert "\u202e" not in rendered
    assert "task-call-1" not in rendered
    assert lines[-2:] == (
        "Allow the complete set once: /allow",
        "Reject the complete set: /reject",
    )
    assert "tool-1" not in rendered

    filtered = "\n".join(format_projection_lines(projection, after_sequence=1))
    assert "Proposed terminal command" not in filtered
    assert "Model activity: 2 calls · 150 tokens · synthetic-model" in filtered
    assert "Review 2 actions as one OpenHands action set:" in filtered


def test_line_formatter_renders_catalog_specialist_approval_details() -> None:
    action = _approval_action(
        "task-1",
        tool_name="task",
        summary="Review the analysis plan",
    ).model_copy(
        update={
            "details": ProjectionTaskActionDetails(
                description="Review the analysis plan",
                prompt="Review the supplied synthetic analysis plan.",
                subagent_type="research-planner",
                role_label="Research Planner",
                capability="advisory",
            )
        }
    )
    projection = SessionProjection(
        session_id="terminal-specialist-approval",
        event_count=1,
        revision=0,
        pending_approval=ProjectionApprovalGroup(
            group_id="action-set-specialist",
            actions=(action,),
        ),
    )

    rendered = "\n".join(format_projection_lines(projection))

    assert "Specialist: Research Planner" in rendered
    assert "Capability: Advisory" in rendered
    assert "Model-provided task description: Review the analysis plan" in rendered
    assert "Model-provided task prompt: Review the supplied synthetic analysis plan." in rendered


def test_line_formatter_renders_gateway_owned_suggestions_without_internal_ids() -> None:
    projection = SessionProjection(
        session_id="terminal-suggestions",
        event_count=0,
        revision=-1,
        suggestions=(
            ProjectionSuggestion(
                suggestion_id="inspect-project",
                label="Inspect the Project",
                prompt="Inspect this project without changing files.",
                kind="task",
            ),
        ),
    )

    rendered = "\n".join(format_projection_lines(projection))

    assert "Suggested next steps:" in rendered
    assert "Inspect the Project: Inspect this project without changing files." in rendered
    assert "inspect-project" not in rendered


def test_line_formatter_renders_gateway_owned_command_notice() -> None:
    projection = SessionProjection(
        session_id="terminal-command-notice",
        event_count=0,
        revision=-1,
        lifecycle=ProjectionLifecycleState(
            status=SessionLifecycle.RUNNING,
            can_pause=True,
            can_steer=True,
        ),
        researcher_status=ProjectionResearcherStatus(
            code="working",
            label="Heartwood Is Working",
            detail="You can send guidance or pause while the task is active.",
            tone="progress",
        ),
        researcher_notice=ProjectionResearcherNotice(
            notice_id="command:pause-race:rejected",
            code="request-not-applied",
            label="Request Not Applied",
            detail="The task reached a stable boundary before pause was applied.",
            tone="attention",
        ),
    )

    rendered = "\n".join(format_projection_lines(projection))

    assert "Status: Heartwood Is Working" in rendered
    assert "Notice: Request Not Applied" in rendered
    assert "stable boundary" in rendered


def test_interaction_activity_matches_the_submitted_operation() -> None:
    assert interaction_activity("inspect the project").label == "Working on your task"
    assert "approved action set" in interaction_activity("/allow").label
    assert "model" not in interaction_activity("/reject").guidance
    assert interaction_activity("/unknown").label == "Running the command"
    assert interaction_activity("/permissions").label == "Updating action review"
    assert interaction_activity("/specialists").label == "Loading research specialists"


def test_terminal_presentation_uses_researcher_facing_labels() -> None:
    assert action_mode_label("review-all") == "Review Every Action"
    assert action_mode_label("future-mode") == "future-mode"
    assert action_tool_label("file_editor") == "File Change"
    assert action_tool_label("task") == "Specialist Review"
    assert action_tool_label("terminal") == "Terminal Command"
    assert action_tool_label("custom") == "custom Action"
    assert action_tool_label("") == "Tool Action"
    assert action_risk_label("high") == "Advisory High Risk"
    assert action_risk_label("low") == "Advisory Low Risk"
    assert action_risk_label("medium") == "Advisory Medium Risk"
    assert action_risk_label("unknown") == "Not Classified"
    assert action_risk_label("unexpected") == "Not Classified"

    assert _line_style("[001] Error: failed") == "bold red"
    assert _line_style("[001] Agent: complete") == "green"
    assert _line_style("[001] You: inspect") == "cyan"
    assert _line_style("[001] Action set approved") == "yellow"
    assert _line_style("[001] Tool: Ran Terminal Command") == "blue"
    assert _line_style("[002] Tool: Ran File Change") == "blue"
    assert _line_style("[003] Tool terminal exit=0") is None
    assert _line_style("[001] Model route allow") is None
    assert _risk_presentation("low") == ("Advisory Low Risk", "green")
    assert _risk_presentation("other") == ("Not Classified", "bold yellow")

    selected_mode: ActionModeOptionResponse = {
        "allowed": True,
        "automatic": [],
        "description": "Review every proposed action set.",
        "label": "Review Every Action",
        "mode": "review-all",
        "unavailable_reason": None,
    }
    unavailable_mode: ActionModeOptionResponse = {
        "allowed": False,
        "automatic": ["sandbox.contained"],
        "description": "Contained actions run without asking.",
        "label": "Review Outside Effects",
        "mode": "review-outside-effects",
        "unavailable_reason": "Requires an isolated worker.",
    }
    selected = _mode_option_prompt(selected_mode, selected="review-all", default="review-all")
    unavailable = _mode_option_prompt(unavailable_mode, selected="review-all", default="review-all")
    assert selected.plain == "● Review Every Action · Default"
    assert unavailable.plain == "  Review Outside Effects · Unavailable"
    assert _unavailable_mode_summary((unavailable_mode,)) == (
        "Review Outside Effects unavailable: Requires an isolated worker."
    )


def test_terminal_shows_why_a_review_mode_is_unavailable() -> None:
    settings = _test_action_settings()
    settings["modes"].append(
        {
            "allowed": False,
            "automatic": ["read.file-view"],
            "description": "Heartwood allows viewing project files.",
            "label": "Review Changes",
            "mode": "review-changes",
            "unavailable_reason": "synthetic credential boundary reason",
        }
    )

    rendered = format_action_settings(settings)

    assert "Review Changes (unavailable)" in rendered
    assert "synthetic credential boundary reason" in rendered
    assert "/permissions review-changes" not in rendered


def test_textual_terminal_offers_only_modes_the_launch_can_apply(
    tmp_path: Path,
) -> None:
    gateway = SessionGateway(
        project=ProjectContext(tmp_path),
        env={},
        backend_id="deterministic",
    )
    gateway.start()

    async def exercise() -> None:
        session = InteractiveSession(gateway, session_id="permissions")
        app = HeartwoodTerminalApp(session)
        async with app.run_test(size=(72, 24)) as pilot:
            composer = app.query_one("#composer", Input)
            await _wait_for_tui(
                pilot,
                lambda: composer.has_focus,
                description="the composer to receive initial focus",
            )
            composer.value = "/permissions"
            await pilot.press("enter")
            await _wait_for_tui(
                pilot,
                lambda: _action_mode_screen_is_ready(app),
                description="the action review mode screen",
            )

            assert isinstance(app.screen, ActionModeScreen)
            options = app.screen.query_one("#action-mode-options", OptionList)
            assert options.has_focus
            assert options.highlighted == 0

            assert not options.get_option_at_index(1).disabled
            assert options.get_option_at_index(2).disabled
            await pilot.press("enter")
            await _wait_for_tui(
                pilot,
                lambda: app.query_one("#composer", Input).has_focus,
                description="the review mode selection to close",
            )

            assert gateway.action_settings()["review_mode"] == "review-all"
            assert "Review Every Action" in str(app.query_one("#status", Static).render())
            assert app.query_one("#composer", Input).has_focus

            async def select_review_changes() -> None:
                composer.value = "/permissions"
                await pilot.press("enter")
                await _wait_for_tui(
                    pilot,
                    lambda: _action_mode_screen_is_ready(app),
                    description="the action review mode screen to reopen",
                )
                await pilot.press("down", "enter")

            # A mode offered when the screen opened can be refused when it is applied.
            with (
                patch.object(
                    session, "select_action_mode", side_effect=ActionSettingsError("Mode locked.")
                ) as select,
                patch.object(app, "notify") as notify,
            ):
                await select_review_changes()
                await _wait_for_tui(pilot, lambda: notify.called, description="the mode refusal")
                select.assert_called_once_with("review-changes")
                notify.assert_called_once_with(
                    "Mode locked.", title="Action Review", severity="error"
                )
            assert gateway.action_settings()["review_mode"] == "review-all"

            with patch.object(app, "notify") as notify:
                await select_review_changes()
                await _wait_for_tui(pilot, lambda: notify.called, description="the mode change")
                notify.assert_called_once_with(
                    "Using Review Changes for the next action set.", title="Action Review"
                )
            assert gateway.action_settings()["review_mode"] == "review-changes"
            assert "Review Changes" in str(app.query_one("#status", Static).render())

    try:
        asyncio.run(exercise())
    finally:
        gateway.stop()


@pytest.mark.parametrize(
    ("failure", "notice"),
    [
        (ActionSettingsError("Invalid project settings."), "Invalid project settings."),
        (OSError("Internal path details."), "Action review settings are unavailable"),
    ],
)
def test_textual_terminal_reports_action_settings_load_failure(
    failure: Exception, notice: str
) -> None:
    class InvalidSettingsSession(InteractiveSession):
        def __init__(self) -> None:
            self.session_id = "invalid-settings"

        def replay(self) -> SessionProjection:
            return SessionProjection(
                session_id=self.session_id,
                event_count=0,
                revision=-1,
            )

        def action_settings(self) -> ActionSettingsResponse:
            raise failure

    async def exercise() -> None:
        app = HeartwoodTerminalApp(InvalidSettingsSession())
        async with app.run_test(size=(72, 20)) as pilot:
            with patch.object(app, "notify") as notify:
                app.action_show_permissions()
                await _wait_for_tui(
                    pilot,
                    lambda: notify.called,
                    description="the action settings error",
                )

            notify.assert_called_once_with(
                notice,
                title="Action Review",
                severity="error",
            )

    asyncio.run(exercise())


def test_textual_terminal_groups_multiple_actions_under_one_keyboard_decision() -> None:
    class BatchSession(InteractiveSession):
        def __init__(self) -> None:
            self.session_id = "batch"
            self.submitted: list[str] = []
            self.resolved = False
            self.projection = SessionProjection(
                session_id=self.session_id,
                event_count=2,
                revision=1,
                pending_approval=ProjectionApprovalGroup(
                    group_id="action-set-batch",
                    actions=(
                        _approval_action(
                            "tool-1",
                            tool_name="terminal",
                            risk="medium",
                            summary="Run cohort",
                            group_id="action-set-batch",
                        ),
                        _approval_action(
                            "tool-2",
                            tool_name="file_editor",
                            risk="unknown",
                            summary="Write result",
                            group_id="action-set-batch",
                        ),
                    ),
                ),
            )

        def replay(self) -> SessionProjection:
            return self.projection

        def action_settings(self) -> ActionSettingsResponse:
            return _test_action_settings()

        def submit(self, line: str) -> InteractionResult:
            self.submitted.append(line)
            self.resolved = True
            self.projection = self.projection.model_copy(
                update={"pending_approval": None, "revision": 2}
            )
            return InteractionResult(projection=self.projection)

    async def exercise() -> None:
        session = BatchSession()
        app = HeartwoodTerminalApp(session)
        async with app.run_test(size=(64, 22)) as pilot:
            await _wait_for_tui(
                pilot,
                lambda: (
                    app.query_one("#approval", Vertical).display
                    and app.query_one("#approval-options", OptionList).has_focus
                ),
                description="the grouped action review",
            )
            title = str(app.query_one("#approval-title", Static).render())
            assert "Review Agent Actions · 2 Actions" in title
            assert app.query_one("#approval-options", OptionList).has_focus
            assert app.query_one("#composer", Input).disabled

            await pilot.press("enter")
            await _wait_for_tui(
                pilot,
                lambda: bool(session.submitted),
                description="the grouped action decision to be submitted",
            )

            assert session.submitted == ["/reject action-set-batch"]
            assert not app.query_one("#approval", Vertical).display
            assert not app.query_one("#composer", Input).disabled

    asyncio.run(exercise())


def test_textual_terminal_restores_action_review_after_busy_projection_race() -> None:
    class PendingSession(InteractiveSession):
        def __init__(self) -> None:
            self.session_id = "pending-race"
            self.projection = SessionProjection(
                session_id=self.session_id,
                event_count=0,
                revision=-1,
            )

        def replay(self) -> SessionProjection:
            return self.projection

        def action_settings(self) -> ActionSettingsResponse:
            return _test_action_settings()

    async def exercise() -> None:
        session = PendingSession()
        app = HeartwoodTerminalApp(session)
        async with app.run_test(size=(64, 22)) as pilot:
            await _wait_for_tui(
                pilot,
                lambda: app.query_one("#composer", Input).has_focus,
                description="the initial composer focus",
            )
            app._set_busy(True, activity=interaction_activity("inspect the project"))
            session.projection = SessionProjection(
                session_id=session.session_id,
                event_count=1,
                revision=0,
                pending_approval=ProjectionApprovalGroup(
                    group_id="action-set-race",
                    actions=(
                        _approval_action(
                            "tool-race",
                            tool_name="file_editor",
                            summary="Write the synthetic result",
                            group_id="action-set-race",
                        ),
                    ),
                ),
            )
            app._apply_projection(session.projection)
            app._set_busy(False)
            await pilot.pause()

            assert app.query_one("#approval", Vertical).display
            assert app.query_one("#composer", Input).disabled
            assert app.query_one("#approval-options", OptionList).has_focus

    asyncio.run(exercise())


def test_terminal_review_shows_commands_and_paths_without_model_summaries() -> None:
    command = "python summarize.py --output summary.json"
    path = "results/summary.txt"
    projection = SessionProjection(
        session_id="summaryless-review",
        event_count=4,
        revision=3,
        pending_approval=ProjectionApprovalGroup(
            group_id="action-set-synthetic",
            actions=(
                _approval_action(
                    "command", tool_name="terminal", summary="", arguments={"command": command}
                ),
                _approval_action(
                    "edit",
                    tool_name="file_editor",
                    summary="",
                    arguments={"command": "create", "path": path},
                ),
            ),
        ),
    )
    lines = "\n".join(format_projection_lines(projection))
    # The command, path and arguments are the model's proposal and say so.
    assert f"Model-proposed command: $ {command}" in lines
    assert f"Model-proposed file operation: create {path}" in lines
    assert "Exact arguments proposed by the model:" in lines
    assert "Model-provided summary:" not in lines

    class ReviewSession(InteractiveSession):
        def __init__(self) -> None:
            self.session_id = projection.session_id

        def replay(self) -> SessionProjection:
            return projection

        def action_settings(self) -> ActionSettingsResponse:
            return _test_action_settings()

    async def exercise() -> None:
        app = HeartwoodTerminalApp(ReviewSession())
        async with app.run_test(size=(100, 30)) as pilot:
            await _wait_for_tui(
                pilot,
                lambda: (
                    app.query_one("#approval", Vertical).display
                    and any(
                        command in line.text
                        for line in app.query_one("#approval-actions", RichLog).lines
                    )
                ),
                description="the action review without model summaries",
            )
            rendered = "\n".join(
                line.text for line in app.query_one("#approval-actions", RichLog).lines
            )
            assert f"Model-proposed command: $ {command}" in rendered
            assert f"Model-proposed file operation: create {path}" in rendered
            assert "Exact arguments proposed by the model:" in rendered
            assert "Model-provided summary:" not in rendered

    asyncio.run(exercise())


def test_terminal_review_distinguishes_an_outside_operation() -> None:
    action = _approval_action(
        "outside-operation-synthetic",
        tool_name="synthetic-analysis",
        summary="Submit synthetic analysis",
        arguments={"request": {"arguments": {"cohort": "aggregate"}}},
    ).model_copy(
        update={
            "summary_source": "gateway",
            "details": ProjectionOutsideOperationActionDetails(
                service_id="synthetic-service",
                destination="synthetic-results",
                request=ProjectionOutsideContent(
                    preview='{\n  "cohort": "aggregate"\n}',
                    size_bytes=22,
                    sha256="a" * 64,
                ),
                expires_at="2026-01-01T00:05:00+00:00",
            ),
        }
    )
    projection = SessionProjection(
        session_id="outside-review",
        event_count=4,
        revision=3,
        pending_approval=ProjectionApprovalGroup(
            group_id="action-set-synthetic", actions=(action,)
        ),
    )
    expected = (
        "Leaves the sandbox",
        "Destination: synthetic-results",
        "Gateway-provided summary: Submit synthetic analysis",
        '"cohort": "aggregate"',
    )
    lines = "\n".join(format_projection_lines(projection))
    assert "Review Outside Operation:" in lines
    assert "OpenHands action set" not in lines
    assert "Model-provided summary:" not in lines
    assert all(item in lines for item in expected)

    class ReviewSession(InteractiveSession):
        def __init__(self) -> None:
            self.session_id = projection.session_id

        def replay(self) -> SessionProjection:
            return projection

        def action_settings(self) -> ActionSettingsResponse:
            return _test_action_settings()

    async def exercise() -> None:
        app = HeartwoodTerminalApp(ReviewSession())
        async with app.run_test(size=(120, 40)) as pilot:
            await _wait_for_tui(
                pilot,
                lambda: (
                    app.query_one("#approval", Vertical).display
                    and len(app.query_one("#approval-actions", RichLog).lines) > 0
                ),
                description="the outside operation review",
            )
            assert str(app.query_one("#approval-title", Static).render()) == (
                "Review Outside Operation"
            )
            rendered = "\n".join(
                line.text for line in app.query_one("#approval-actions", RichLog).lines
            )
            assert "Model-provided summary:" not in rendered
            assert all(item in rendered for item in expected)

    asyncio.run(exercise())


def test_textual_terminal_keeps_the_first_long_action_visible() -> None:
    class LongBatchSession(InteractiveSession):
        def __init__(self) -> None:
            self.session_id = "long-batch"
            self.projection = SessionProjection(
                session_id=self.session_id,
                event_count=8,
                revision=7,
                pending_approval=ProjectionApprovalGroup(
                    group_id="action-set-long",
                    actions=tuple(
                        _approval_action(
                            f"tool-{index}",
                            tool_name="terminal",
                            risk="medium",
                            summary=f"Review step {index}",
                            arguments={
                                "command": (
                                    f"python analyze.py --step {index} --output result-{index}.json"
                                )
                            },
                            group_id="action-set-long",
                            sequence=index,
                        )
                        for index in range(1, 9)
                    ),
                ),
            )

        def replay(self) -> SessionProjection:
            return self.projection

        def action_settings(self) -> ActionSettingsResponse:
            return _test_action_settings()

    async def exercise() -> None:
        app = HeartwoodTerminalApp(LongBatchSession())
        async with app.run_test(size=(64, 18)) as pilot:
            await _wait_for_tui(
                pilot,
                lambda: (
                    app.query_one("#approval", Vertical).display
                    and "1. Model-proposed command: $ python"
                    in str(app.query_one("#approval-actions", RichLog).lines)
                ),
                description="the long action review",
            )
            action_log = app.query_one("#approval-actions", RichLog)

            assert action_log.auto_scroll is False
            assert action_log.scroll_y == 0
            assert "1. Model-proposed command: $ python" in str(action_log.lines)
            assert app.query_one("#approval-options", OptionList).highlighted == 0

    asyncio.run(exercise())


def test_textual_terminal_reports_delayed_activity_without_claiming_agent_progress() -> None:
    class IdleSession(InteractiveSession):
        def __init__(self) -> None:
            self.session_id = "activity"

        def replay(self) -> SessionProjection:
            return SessionProjection(
                session_id=self.session_id,
                event_count=0,
                revision=-1,
            )

        def action_settings(self) -> ActionSettingsResponse:
            return _test_action_settings()

    async def exercise() -> None:
        app = HeartwoodTerminalApp(IdleSession())
        assert app._idle_status("ready") == "Ready · Action Review; Reasoning effort: loading"
        async with app.run_test(size=(72, 20)):
            app._set_busy(
                True,
                activity=interaction_activity("inspect the project"),
            )
            app._busy_started -= 11
            app._refresh_working_status()

            status = str(app.query_one("#status", Static).render())
            assert "Still working on your task" in status
            assert "elapsed" in status
            assert "managed models can take several minutes" not in status

    asyncio.run(exercise())


_SESSION_END = projection_session_end(datetime(2026, 11, 20, tzinfo=UTC), 900)


def test_plain_output_shows_the_session_end_from_its_notice_time() -> None:
    projection = SessionProjection(
        session_id="ending", event_count=0, revision=-1, session_end=_SESSION_END
    )

    def rendered(minutes: int) -> str:
        return "\n".join(
            format_projection_lines(
                projection, now=_SESSION_END.ends_at - timedelta(minutes=minutes)
            )
        )

    assert "Session Ends" not in rendered(20)
    assert "Notice: Session Ends at 00:00 UTC: 12 minutes left. The platform stops" in rendered(12)
    assert "Notice: Session Ends at 00:00 UTC: 3 minutes left. " in rendered(3)


class _EndingSession(InteractiveSession):
    """A session whose platform set an end."""

    def replay(self) -> SessionProjection:
        return super().replay().model_copy(update={"session_end": _SESSION_END})


def test_the_terminal_announces_the_session_end_and_keeps_the_review_as_it_counts_down(
    tmp_path: Path,
) -> None:
    gateway = SessionGateway(project=ProjectContext(tmp_path), env={}, backend_id="deterministic")
    gateway.start()
    now = [_SESSION_END.ends_at - timedelta(minutes=20)]

    async def exercise() -> None:
        app = HeartwoodTerminalApp(_EndingSession(gateway, session_id="ending"), lambda: now[0])
        async with app.run_test(size=(100, 30)) as pilot:
            composer = app.query_one("#composer", Input)
            await _wait_for_tui(pilot, lambda: composer.has_focus, description="the composer")
            composer.value = "inspect the synthetic workspace"
            await pilot.press("enter")
            options = app.query_one("#approval-options", OptionList)
            await _wait_for_tui(
                pilot,
                lambda: app.query_one("#approval", Vertical).display and options.has_focus,
                description="the action review",
            )
            # The researcher moves to Allow Once and has not decided yet.
            await pilot.press("down")
            assert options.highlighted == 1

            def details() -> str:
                log = app.query_one("#projection-details", RichLog)
                return "\n".join(line.text for line in log.lines)

            def titles() -> list[str]:
                return [notification.title for notification in app._notifications]

            def shows(text: str) -> Callable[[], bool]:
                return lambda: text in details()

            assert "Session Ends" not in details()
            assert titles() == []
            for minutes in (12, 11):
                now[0] = _SESSION_END.ends_at - timedelta(minutes=minutes)
                left = f"{minutes} minutes left"
                await _wait_for_tui(pilot, shows(left), description=f"the notice with {left}")
                # Textual commits queued notifications after the details update.
                await pilot.pause()
                assert titles() == ["Session Ends at 00:00 UTC"]
                # The countdown and its notifications leave the review selection and focus in place.
                assert options.highlighted == 1
                assert options.has_focus
            now[0] = _SESSION_END.ends_at - timedelta(minutes=4)
            await _wait_for_tui(
                pilot, lambda: "4 minutes left" in details(), description="the final notice"
            )
            await pilot.pause()
            assert titles() == ["Session Ends at 00:00 UTC", "Session Ends at 00:00 UTC"]
            assert [n.severity for n in app._notifications] == ["warning", "error"]
            assert options.highlighted == 1
            assert options.has_focus

    try:
        asyncio.run(exercise())
    finally:
        gateway.stop()
