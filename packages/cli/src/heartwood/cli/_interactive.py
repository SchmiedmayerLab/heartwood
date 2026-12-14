# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""Framework-neutral interaction controller for terminal clients."""

from __future__ import annotations

import json
import shlex
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import cast

from pydantic import ValidationError

from heartwood.cli._views import PressError, control_press, view_lines
from heartwood.cli._workspace_presentation import (
    format_workspace_changes,
    format_workspace_diff,
    format_workspace_file,
    format_workspace_tree,
)
from heartwood.gateway import (
    RETAINED_APPROVAL_NOTICE,
    SPECIALIST_RESULT_LABEL,
    SPECIALIST_TASK_LABEL,
    ActionSettingsError,
    ModelSettingsError,
    PlanningRecordError,
    PlanningStateError,
    ProjectionActionRecord,
    ProjectionApprovalGroup,
    SessionCatalogError,
    SessionGateway,
    SessionProjection,
    WorkspaceInspectionError,
    action_arguments_label,
    action_heading,
    action_mode_label,
    action_review_heading,
    action_risk_label,
    action_state_label,
    action_summary_label,
    action_tool_label,
    approval_retry_unavailable_reason,
    outside_review_lines,
    outside_review_title,
    planning_lines,
    platform_status_lines,
    retained_approval,
    retained_approval_notice,
    retained_approval_sendable,
    session_end_notice,
    specialist_review_lines,
)
from heartwood.gateway import (
    display_safe_text as terminal_safe_text,
)
from heartwood.schemas import (
    ActionSettingsResponse,
    PlanningReference,
    ReasoningEffortResponse,
    SpecialistSettingsResponse,
    WorkloadPrediction,
    WorkspaceChangesResponse,
    WorkspaceDiffResponse,
    WorkspaceFileResponse,
    WorkspaceTreeResponse,
)
from heartwood.schemas.planning import PlanningEstimateRequest
from heartwood.schemas.review import ResearchCorrectionRun, ResearchReviewRun
from heartwood.schemas.workflows import (
    WorkflowCatalog,
    WorkflowControl,
    WorkflowProjectBinding,
    WorkflowRequest,
    WorkflowStart,
)
from heartwood.session import (
    CommandKind,
    EventKind,
    JsonValue,
    SessionCommand,
    SessionEvent,
    new_command_id,
)


@dataclass(frozen=True, slots=True)
class InteractionResult:
    """One user interaction projected for a terminal client."""

    events: tuple[SessionEvent, ...] = ()
    projection: SessionProjection | None = None
    message: str | None = None
    exit_requested: bool = False
    error: bool = False
    replace_transcript: bool = False

    @property
    def failed(self) -> bool:
        """Return whether this interaction recorded an error."""
        outcome = None if self.projection is None else self.projection.last_command_outcome
        return (
            self.error
            or (self.projection is not None and self.projection.lifecycle.status == "error")
            or (outcome is not None and outcome.status == "rejected")
        )


@dataclass(frozen=True, slots=True)
class InteractionActivity:
    """Honest waiting copy for one blocking terminal interaction."""

    label: str
    waiting_label: str
    guidance: str


_TASK_ACTIVITY = InteractionActivity(
    label="Working on your task",
    waiting_label="Still working on your task",
    guidance="Response time depends on the selected model and task.",
)
_DEFAULT_ACTIVITY = InteractionActivity(
    label="Running the command",
    waiting_label="Still running the command",
    guidance="Heartwood is waiting for the operation to complete.",
)
_COMMAND_ACTIVITIES = {
    "/allow": InteractionActivity(
        label="Continuing the approved action set",
        waiting_label="Still continuing the action set",
        guidance="The model may need time to process the tool results.",
    ),
    "/retry": InteractionActivity(
        label="Resending the recorded approval",
        waiting_label="Still resending the recorded approval",
        guidance="Heartwood is sending the approval it recorded, once.",
    ),
    "/reject": InteractionActivity(
        label="Rejecting the action set",
        waiting_label="Still rejecting the action set",
        guidance="Heartwood is waiting for the session to settle.",
    ),
    "/press": InteractionActivity(
        label="Opening a review of the control's request",
        waiting_label="Still opening the review",
        guidance="The platform describes the request; nothing is sent before you approve it.",
    ),
    "/pause": InteractionActivity(
        label="Pausing the session",
        waiting_label="Still pausing the session",
        guidance="Heartwood is waiting for the active operation to stop safely.",
    ),
    "/resume": InteractionActivity(
        label="Resuming the session",
        waiting_label="Still resuming the session",
        guidance="Response time depends on the selected model and task.",
    ),
    "/replay": InteractionActivity(
        label="Loading the conversation",
        waiting_label="Still loading the conversation",
        guidance="A long session can take additional time to restore.",
    ),
    "/audit-export": InteractionActivity(
        label="Preparing the audit export",
        waiting_label="Still preparing the audit export",
        guidance="Large session histories can take additional time to process.",
    ),
    "/status": InteractionActivity(
        label="Checking the session",
        waiting_label="Still checking the session",
        guidance="Heartwood is waiting for the project services to respond.",
    ),
    "/files": InteractionActivity(
        label="Loading project files",
        waiting_label="Still loading project files",
        guidance="Large projects are returned within Heartwood's configured limits.",
    ),
    "/show": InteractionActivity(
        label="Loading the file",
        waiting_label="Still loading the file",
        guidance="Heartwood is applying the project read boundary.",
    ),
    "/changes": InteractionActivity(
        label="Loading project changes",
        waiting_label="Still loading project changes",
        guidance="OpenHands may need additional time to inspect a large Git project.",
    ),
    "/permissions": InteractionActivity(
        label="Updating action review",
        waiting_label="Still updating action review",
        guidance="Heartwood is waiting for the active project services to close safely.",
    ),
    "/effort": InteractionActivity(
        label="Updating reasoning effort",
        waiting_label="Still updating reasoning effort",
        guidance="Heartwood is waiting for the active project services to close safely.",
    ),
    "/specialists": InteractionActivity(
        label="Loading research specialists",
        waiting_label="Still loading research specialists",
        guidance="Heartwood is validating the bundled specialist catalog.",
    ),
}
_STABLE_WAIT_TIMEOUT_SECONDS = 3600.0
_RETAINED_APPROVAL_CHOICES = "Resend it with /retry, or withdraw it with /reject."


def _retained_approval_choices(projection: SessionProjection) -> str:
    return (
        _RETAINED_APPROVAL_CHOICES
        if retained_approval_sendable(projection)
        else "Withdraw it with /reject."
    )


class InteractiveSession:
    """Translate terminal input into the shared gateway command contract."""

    def __init__(self, gateway: SessionGateway, *, session_id: str) -> None:
        self.gateway = gateway
        self.session_id = session_id
        self._displayed_workflow_controls: tuple[WorkflowControl, ...] = ()
        # The last approval the gateway retains unsent; only this exact command may send it.
        self._approval_retry: SessionCommand | None = None
        # The view events of the last projection this terminal read and shows, in the order
        # of their numbers under Views; /press names a view by that number.
        self._numbered_views: tuple[str, ...] = ()

    def replay(self) -> SessionProjection:
        """Return the gateway-owned session projection."""
        return self.gateway.session_projection(session_id=self.session_id)

    def shown(self, projection: SessionProjection) -> SessionProjection:
        """Record that this terminal shows ``projection``; ``/press`` takes its view numbers."""
        self._numbered_views = tuple(view.event_id for view in projection.views)
        return projection

    def pending_approval(self) -> ProjectionApprovalGroup | None:
        """Return the complete unresolved OpenHands action group."""
        return self.replay().pending_approval

    def wait_until_stable(
        self,
        *,
        poll_interval: float = 0.1,
        timeout: float = _STABLE_WAIT_TIMEOUT_SECONDS,
    ) -> SessionProjection:
        """Wait for a background run to reach an interactive boundary."""
        if poll_interval <= 0:
            raise ValueError("poll_interval must be greater than zero")
        if timeout <= 0:
            raise ValueError("timeout must be greater than zero")
        deadline = time.monotonic() + timeout
        while True:
            projection = self.replay()
            if projection.lifecycle.status != "running":
                return projection
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(
                    f"session {self.session_id} remained active for {timeout:g} seconds"
                )
            time.sleep(min(poll_interval, remaining))

    def action_settings(self) -> ActionSettingsResponse:
        """Return the shared action-review settings."""
        return self.gateway.action_settings()

    def specialist_settings(self) -> SpecialistSettingsResponse:
        """Return the shared bounded research-specialist catalog."""
        return self.gateway.specialist_settings()

    def research_workflows(self) -> WorkflowCatalog:
        """Return gateway-owned workflow choices without creating a session."""
        return self.gateway.research_workflows()

    def workflow(self, request: WorkflowRequest) -> InteractionResult:
        """Submit an explicit workflow request without substituting a newer revision."""
        events = self._handle(
            CommandKind.WORKFLOW, cast(dict[str, JsonValue], request.model_dump(mode="json"))
        )
        return InteractionResult(events=events, projection=self.replay())

    def workspace_tree(
        self,
        path: str = ".",
        *,
        depth: int | None = None,
    ) -> WorkspaceTreeResponse:
        """Return the shared bounded project tree."""
        return self.gateway.workspace_tree(path=path, depth=depth)

    def workspace_file(self, path: str) -> WorkspaceFileResponse:
        """Return one shared bounded project file."""
        return self.gateway.workspace_file(path=path)

    def workspace_changes(self) -> WorkspaceChangesResponse:
        """Return the shared changed-file list."""
        return self.gateway.workspace_changes(session_id=self.session_id)

    def workspace_diff(self, path: str) -> WorkspaceDiffResponse:
        """Return one shared bounded project diff."""
        return self.gateway.workspace_diff(session_id=self.session_id, path=path)

    def reasoning_effort(self) -> ReasoningEffortResponse:
        """Return the level this session sends from its next agent turn, and its source."""
        return self.gateway.session_reasoning_effort(self.session_id)

    def select_reasoning_effort(self, level: str | None) -> ReasoningEffortResponse:
        """Override the profile's level for this session, or None to use the profile again."""
        return self.gateway.select_session_reasoning_effort(self.session_id, level, register=True)

    def select_action_mode(self, value: str) -> ActionSettingsResponse:
        """Select an action-review mode; the gateway applies ceiling and timing rules."""
        return self.gateway.select_action_review_mode(value)

    def submit(self, line: str) -> InteractionResult:
        """Submit a prompt or slash command."""
        text = line.strip()
        if not text:
            return InteractionResult()
        if not text.startswith("/"):
            events = self._handle(CommandKind.CHAT, {"prompt": text})
            return InteractionResult(events=events, projection=self.replay())
        try:
            parts = shlex.split(text)
        except ValueError:
            return InteractionResult(message="Invalid command syntax.")
        directive = parts[0]
        if directive in {"/quit", "/exit"} and len(parts) == 1:
            return InteractionResult(exit_requested=True)
        if directive in {"/allow", "/reject"} and len(parts) in {1, 2}:
            target = self._decision_target(parts[1] if len(parts) == 2 else None)
            if target is None:
                return InteractionResult(
                    message="No actions are awaiting review.",
                    error=True,
                )
            payload: dict[str, JsonValue] = {"target_type": "action-set", "target_id": target}
            if directive == "/reject":
                events = self._handle(CommandKind.DENY, payload)
                return InteractionResult(events=events, projection=self.replay())
            projection = self.replay()
            if retained_approval(projection) is not None:
                # A new approval is refused while the recorded one waits to be sent.
                return InteractionResult(
                    message=f"{retained_approval_notice(projection)}\n"
                    + _retained_approval_choices(projection),
                    error=True,
                )
            return self._approve(self._command(CommandKind.APPROVE, payload))
        if directive == "/retry" and len(parts) == 1:
            reason = approval_retry_unavailable_reason(self.replay(), self._approval_retry)
            if reason is not None or self._approval_retry is None:
                self._approval_retry = None
                return InteractionResult(message=reason, error=True)
            return self._approve(self._approval_retry)
        if directive == "/press" and len(parts) >= 3:
            return self._press(parts[1], parts[2], parts[3:])
        if directive == "/pause" and len(parts) == 1:
            events = self._handle(CommandKind.PAUSE)
            return InteractionResult(events=events, projection=self.replay())
        if directive == "/resume" and len(parts) == 1:
            events = self._handle(CommandKind.RESUME)
            return InteractionResult(events=events, projection=self.replay())
        if directive == "/replay" and len(parts) == 1:
            return InteractionResult(projection=self.replay(), replace_transcript=True)
        if directive == "/audit-export" and len(parts) == 1:
            events = self._handle(CommandKind.AUDIT_EXPORT)
            export_path = terminal_safe_text(str(events[-1].payload["path"]))
            return InteractionResult(
                events=events,
                message=f"Audit export: {export_path}",
            )
        if directive == "/status" and len(parts) == 1:
            try:
                return InteractionResult(
                    message=format_model_status(self.gateway, session_id=self.session_id)
                )
            except ModelSettingsError as error:
                return InteractionResult(
                    message=terminal_safe_text(str(error), preserve_newlines=True)
                )
        if directive == "/specialists" and len(parts) == 1:
            return InteractionResult(message=format_specialist_settings(self.specialist_settings()))
        if directive == "/workflow":
            if len(parts) == 1:
                projection = self.replay()
                self._displayed_workflow_controls = projection.workflow_controls
                workflow_lines = format_workflow_lines(projection)
                return InteractionResult(
                    message="\n".join(workflow_lines)
                    if workflow_lines
                    else "No workflow is active. Use /workflows to inspect available analyses."
                )
            if len(parts) >= 3 and parts[1] == "start":
                try:
                    values: dict[str, str] = {}
                    for item in parts[3:]:
                        key, value = item.split("=", 1)
                        if key in values:
                            raise ValueError("Duplicate input")
                        values[key] = value
                    output = values.pop("output", "results")
                    return self.workflow(
                        WorkflowStart(
                            action="start",
                            workflow_id=parts[2],
                            inputs=values,
                            output_directory=output,
                        )
                    )
                except ValueError:
                    return InteractionResult(
                        message=(
                            "Use /workflow start WORKFLOW input=value output=results; "
                            "quote values containing spaces."
                        ),
                        error=True,
                    )
            if len(parts) == 2:
                control = next(
                    (
                        item
                        for item in self._displayed_workflow_controls
                        if item.control_id == parts[1]
                    ),
                    None,
                )
                if control is not None:
                    return self.workflow(control.request)
                return InteractionResult(
                    message="Inspect /workflow first and select one of its available actions.",
                    error=True,
                )
        if directive == "/experiments" and len(parts) == 1:
            projection = self.gateway.session_projection(session_id=self.session_id)
            lines = ["Session experiment records"]
            for experiment in projection.experiments:
                stage = experiment.definition.stage
                lines.append(
                    f"{experiment.run_id}: {stage.stage_id if stage else 'script'} "
                    f"({experiment.status})"
                )
                lines.append(f"  Environment: {experiment.definition.environment.sha256}")
                lines.append(f"  Linked events: {len(experiment.evidence)}")
                lines.extend(
                    f"  {terminal_safe_text(item.path)}: {item.sha256}"
                    for item in experiment.outputs
                )
            if not projection.experiments:
                lines.append("No experiment records in this session.")
            return InteractionResult(message="\n".join(lines))
        if directive == "/workflows" and len(parts) == 1:
            lines = ["Research workflows", ""]
            for entry in self.research_workflows().workflows:
                definition = entry.definition
                suffix = "" if entry.available else " (not yet available)"
                lines.extend(
                    (
                        f"{terminal_safe_text(definition.label)}{suffix}",
                        f"  {terminal_safe_text(definition.description)}",
                        "  Inputs: "
                        + ", ".join(terminal_safe_text(item.label) for item in definition.inputs),
                    )
                )
            return InteractionResult(message="\n".join(lines))
        try:
            if directive == "/files" and len(parts) in {1, 2}:
                tree = self.workspace_tree(parts[1] if len(parts) == 2 else ".")
                return InteractionResult(message="\n".join(format_workspace_tree(tree)))
            if directive == "/show" and len(parts) == 2:
                file = self.workspace_file(parts[1])
                return InteractionResult(message="\n".join(format_workspace_file(file)))
            if directive == "/changes" and len(parts) in {1, 2}:
                if len(parts) == 2:
                    return InteractionResult(
                        message="\n".join(format_workspace_diff(self.workspace_diff(parts[1])))
                    )
                return InteractionResult(
                    message="\n".join(format_workspace_changes(self.workspace_changes()))
                )
        except WorkspaceInspectionError as error:
            return InteractionResult(
                message=terminal_safe_text(str(error), preserve_newlines=True),
                error=True,
            )
        if directive == "/permissions" and len(parts) in {1, 2}:
            try:
                settings = (
                    self.action_settings() if len(parts) == 1 else self.select_action_mode(parts[1])
                )
            except ActionSettingsError as error:
                return InteractionResult(
                    message=terminal_safe_text(str(error), preserve_newlines=True),
                    error=True,
                )
            return InteractionResult(message=format_action_settings(settings))
        if directive == "/effort" and len(parts) in {1, 2}:
            try:
                effort = (
                    self.reasoning_effort()
                    if len(parts) == 1
                    else self.select_reasoning_effort(None if parts[1] == "profile" else parts[1])
                )
            except (ModelSettingsError, SessionCatalogError) as error:
                return InteractionResult(
                    message=terminal_safe_text(str(error), preserve_newlines=True),
                    error=True,
                )
            message = format_reasoning_effort(effort)
            if effort["supported"] or effort["session_level"] is not None:
                message += "\nSelect for this session: /effort LEVEL, or /effort profile"
            return InteractionResult(message=message)
        if directive == "/plan" and self.gateway.platform_planning is not None:
            return self._plan(parts[1:])
        if directive == "/help" and len(parts) == 1:
            return InteractionResult(
                message=command_help(planning=self.gateway.platform_planning is not None)
            )
        return InteractionResult(message=f"Unknown command: {terminal_safe_text(directive)}")

    def _plan(self, arguments: list[str]) -> InteractionResult:
        """Show or update gateway-owned planning; nothing here submits platform work."""
        usage = (
            "Use /plan, /plan refresh, /plan record FILE, "
            "or /plan estimate PREDICTION REVISION [ELEMENT ...]."
        )
        try:
            if not arguments:
                projection = self.gateway.planning()
            elif arguments == ["refresh"]:
                projection = self.gateway.refresh_planning()
            elif len(arguments) == 2 and arguments[0] == "record":
                path = self.gateway.project.require_project_path(Path(arguments[1]))
                try:
                    prediction = WorkloadPrediction.model_validate_json(path.read_bytes())
                except ValidationError:
                    return InteractionResult(
                        message="The file is not a valid workload prediction.", error=True
                    )
                projection = self.gateway.record_plan_prediction(prediction)
            elif len(arguments) >= 3 and arguments[0] == "estimate":
                elements = tuple(arguments[3:])
                projection = self.gateway.request_plan_estimate(
                    PlanningEstimateRequest(
                        prediction=PlanningReference(
                            record_id=arguments[1], revision=int(arguments[2])
                        ),
                        scope="elements" if elements else "plan",
                        element_ids=elements,
                    )
                )
            else:
                return InteractionResult(message=usage, error=True)
        except (PlanningRecordError, PlanningStateError) as error:
            return InteractionResult(message=terminal_safe_text(str(error)), error=True)
        except (OSError, ValueError):
            return InteractionResult(message=usage, error=True)
        return InteractionResult(
            message="\n".join(("Research planning", *planning_lines(projection)))
        )

    def _press(self, view: str, control: str, assignments: list[str]) -> InteractionResult:
        """Press a control of a current view; the gateway opens its review or says why not."""
        numbered = self._numbered_views
        usage = InteractionResult(
            message="Use /press VIEW CONTROL [INPUT=VALUE ...] with the numbers shown under Views.",
            error=True,
        )
        if not all(item.isdecimal() and len(item) <= 4 for item in (view, control)):
            return usage
        if not 1 <= int(view) <= len(numbered):
            return usage
        # The number names the view this terminal showed, even if another interface or the
        # agent changed the views since.
        current = next(
            (item for item in self.replay().views if item.event_id == numbered[int(view) - 1]),
            None,
        )
        if current is None:
            return InteractionResult(
                projection=self.replay(),
                message=f"View {view} changed since it was shown; check the views and press again.",
                error=True,
            )
        try:
            control_id, scope, values = control_press(current.record, int(control), assignments)
        except PressError as error:
            return InteractionResult(message=terminal_safe_text(str(error)), error=True)
        events = self._handle(
            CommandKind.CONTROL_PRESS,
            {
                "view_event_id": current.event_id,
                "control_id": control_id,
                "scope": scope,
                "values": values,
            },
        )
        refusal = next(
            (event for event in events if event.kind == EventKind.ERROR_RECORDED),
            None,
        )
        if refusal is not None:
            return InteractionResult(
                events=events,
                projection=self.replay(),
                message=terminal_safe_text(
                    f"The press was refused: {refusal.payload.get('reason', '')}"
                ),
                error=True,
            )
        return InteractionResult(
            events=events,
            projection=self.replay(),
            message="The gateway opened an outside operation review of the request. "
            "Nothing is sent until you approve it with /allow; /reject declines it.",
        )

    def _decision_target(self, requested_id: str | None) -> str | None:
        approval = self.pending_approval()
        if approval is None:
            return None
        return approval.group_id if requested_id is None else requested_id

    def _approve(self, command: SessionCommand) -> InteractionResult:
        """Send an approval, keeping it for an exact retry while the gateway retains it."""
        try:
            events = self.gateway.handle(command).events
        except Exception as error:
            projection = self.replay()
            if approval_retry_unavailable_reason(projection, command) is not None:
                self._approval_retry = None
                raise
            self._approval_retry = command
            return InteractionResult(
                projection=projection,
                message=terminal_safe_text(
                    f"{error}\n{RETAINED_APPROVAL_NOTICE}\n{_RETAINED_APPROVAL_CHOICES}",
                    preserve_newlines=True,
                ),
                error=True,
            )
        self._approval_retry = None
        return InteractionResult(events=events, projection=self.replay())

    def _handle(
        self,
        kind: CommandKind,
        payload: dict[str, JsonValue] | None = None,
    ) -> tuple[SessionEvent, ...]:
        return self.gateway.handle(self._command(kind, payload)).events

    def _command(
        self,
        kind: CommandKind,
        payload: dict[str, JsonValue] | None = None,
    ) -> SessionCommand:
        return SessionCommand(
            command_id=new_command_id(self.session_id, kind),
            session_id=self.session_id,
            kind=kind,
            actor_id="human",
            created_at=datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
            payload={} if payload is None else payload,
        )


def command_help(*, planning: bool = False) -> str:
    """Return the commands common to terminal clients; /plan only where planning is offered."""
    return (
        "/allow  /reject  /retry  /press  /permissions  /effort  /pause  /resume  /status  "
        "/specialists  /workflows  /workflow  /experiments  "
        + ("/plan  " if planning else "")
        + "/files  /show  /changes  /replay  /audit-export  /help  /exit"
    )


def interaction_activity(line: str) -> InteractionActivity:
    """Describe client-side waiting without inventing agent workflow steps."""
    directive = line.strip().split(maxsplit=1)[0] if line.strip() else ""
    if not directive.startswith("/"):
        return _TASK_ACTIVITY
    return _COMMAND_ACTIVITIES.get(directive, _DEFAULT_ACTIVITY)


def format_action_arguments(arguments: dict[str, JsonValue]) -> tuple[str, ...]:
    """Render exact action arguments consistently across terminal clients."""
    if not arguments:
        return ()
    return tuple(
        terminal_safe_text(line)
        for line in json.dumps(arguments, indent=2, sort_keys=True).splitlines()
    )


def format_projection_lines(
    projection: SessionProjection,
    *,
    include_pending_review: bool = True,
    after_sequence: int | None = None,
    now: datetime | None = None,
) -> tuple[str, ...]:
    """Render the shared projection without reconstructing session state.

    ``after_sequence`` filters only persisted conversation messages. Transient
    streaming text and current runtime state are always rendered in full; ``now``
    decides whether the session end notice shows.
    """
    lines = list(
        format_conversation_lines(
            projection,
            after_sequence=after_sequence,
        )
    )
    if projection.streaming_text:
        lines.append(
            f"[...] Agent: {terminal_safe_text(projection.streaming_text, preserve_newlines=True)}"
        )
    lines.extend(format_runtime_lines(projection, now=now))
    approval = projection.pending_approval
    if approval is not None and include_pending_review:
        label = "action" if len(approval.actions) == 1 else "actions"
        outside_title = (
            outside_review_title(approval.actions[0]) if len(approval.actions) == 1 else None
        )
        retained = approval.decision == "approved"
        lines.append(
            f"Approval not sent: {outside_title}"
            if retained
            else f"Review {outside_title}:"
            if outside_title
            else f"Review {len(approval.actions)} {label} as one OpenHands action set:"
        )
        if retained:
            lines.append(retained_approval_notice(projection))
        for index, action in enumerate(approval.actions, 1):
            tool_label = terminal_safe_text(action_tool_label(action.tool_name))
            risk_label = action_risk_label(action.risk)
            summary = action_review_heading(action)
            lines.append(f"  {index}. {summary} [{tool_label} · {risk_label}]")
            lines.extend(f"     {line}" for line in outside_review_lines(action))
            if action.summary:
                lines.append(
                    f"     {action_summary_label(action)}: {terminal_safe_text(action.summary)}"
                )
            lines.extend(f"     {line}" for line in specialist_review_lines(action))
            if argument_lines := format_action_arguments(action.arguments):
                lines.append(f"     {action_arguments_label(action)}:")
                lines.extend(f"       {line}" for line in argument_lines)
        lines.extend(
            (
                *(
                    ("Resend the recorded approval: /retry",)
                    if retained_approval_sendable(projection)
                    else ()
                ),
                "Reject the review to withdraw it: /reject",
            )
            if retained
            else (
                "Allow the complete set once: /allow",
                "Reject the complete set: /reject",
            )
        )
    return tuple(lines)


def format_conversation_lines(
    projection: SessionProjection,
    *,
    after_sequence: int | None = None,
) -> tuple[str, ...]:
    """Render persisted conversation messages after an optional sequence cursor."""
    lines: list[str] = []
    for message in projection.conversation:
        if after_sequence is not None and message.sequence <= after_sequence:
            continue
        prefix = f"[{message.sequence:03d}]"
        lines.append(
            f"{prefix} {terminal_safe_text(message.label)}: "
            f"{terminal_safe_text(message.content, preserve_newlines=True)}"
        )
        if message.detail:
            lines.append(f"  {terminal_safe_text(message.detail, preserve_newlines=True)}")
        if message.technical_detail:
            lines.extend(
                f"    {terminal_safe_text(line)}" for line in message.technical_detail.splitlines()
            )
    return tuple(lines)


def format_workflow_lines(projection: SessionProjection) -> tuple[str, ...]:
    """Render shared workflow state and exact available commands without reducing events."""
    run = projection.workflow
    if run is None:
        return ()
    lines = [
        f"Research workflow: {terminal_safe_text(run.binding.workflow_id)}",
        f"Stage: {terminal_safe_text(run.stage_id)} ({run.phase})",
    ]
    if run.evaluation is not None:
        lines.extend(
            f"  {terminal_safe_text(check.check_id)}: {check.status}"
            for check in run.evaluation.checks
        )
    lines.extend(format_research_review_lines(run.research_review))
    if projection.review_execution is not None:
        lines.append(terminal_safe_text(projection.review_execution.summary))
    lines.extend(format_research_correction_lines(run.corrections))
    lines.extend(format_workflow_artifact_lines(run.binding))
    lines.extend(
        f"  /workflow {control.control_id} - {terminal_safe_text(control.label)}"
        for control in projection.workflow_controls
    )
    return tuple(lines)


def format_workflow_artifact_lines(binding: WorkflowProjectBinding) -> tuple[str, ...]:
    """Use the recorded artifact locations in both terminal presentations."""
    return (
        "Analysis artifacts:",
        *(
            f"  {terminal_safe_text(item.artifact_id)}: {terminal_safe_text(item.path)}"
            for item in binding.artifacts
        ),
    )


def format_research_correction_lines(
    corrections: tuple[ResearchCorrectionRun, ...],
) -> tuple[str, ...]:
    """Show retained attempts and their independent checks in both terminal views."""
    lines: list[str] = []
    for series in corrections:
        state = (series.stop_reason or "running").replace("-", " ")
        lines.append(f"Corrections for {terminal_safe_text(series.stage_id)}: {state}")
        for index, attempt in enumerate(series.attempts, start=1):
            lines.append(f"  Attempt {index}/{series.maximum_attempts}: {attempt.status}")
            if attempt.unavailable_reason:
                lines.append(f"    {attempt.unavailable_reason.replace('-', ' ')}")
            if attempt.assessment:
                lines.extend(
                    f"    {check.status.replace('_', ' ')}: {terminal_safe_text(check.reason)}"
                    for check in attempt.assessment.checks
                )
            lines.extend(f"    {terminal_safe_text(item.path)}" for item in attempt.plan.outputs)
    return tuple(lines)


def format_research_review_lines(review: ResearchReviewRun | None) -> tuple[str, ...]:
    """Share review presentation between plain output and the keyboard workflow dialog."""
    if review is None:
        return ()
    return (
        f"Research review: {review.status}",
        *(
            (f"Review limitation: {review.unavailable_reason.replace('-', ' ')}",)
            if review.unavailable_reason
            else ()
        ),
        *(
            tuple(
                f"  {item.verification}: {terminal_safe_text(item.verified_claim or item.reason)}"
                for item in review.assessment.findings
            )
            if review.assessment is not None
            else ()
        ),
    )


def format_runtime_lines(
    projection: SessionProjection, *, now: datetime | None = None
) -> tuple[str, ...]:
    """Render current task, usage, and specialist state from the projection.

    The session end notice shows from its notice time, judged at ``now``.
    """
    lines: list[str] = []
    lines.extend(format_workflow_lines(projection))
    end = session_end_notice(projection.session_end, now or datetime.now(UTC))
    if end is not None:
        lines.append(f"Notice: {end.text()}")
    if projection.researcher_notice is not None:
        lines.append(
            f"Notice: {terminal_safe_text(projection.researcher_notice.label)}: "
            f"{terminal_safe_text(projection.researcher_notice.detail)}"
        )
    if projection.researcher_status.code != "ready":
        lines.append(f"Status: {projection.researcher_status.label}")
    if projection.actions:
        lines.append("Agent actions:")
        for action in projection.actions:
            lines.extend(format_action_record_lines(action))
    if projection.task_plan:
        lines.append("Task plan:")
        lines.extend(
            f"  [{'x' if task.status == 'done' else ' '}] "
            f"{terminal_safe_text(task.title)} ({task.status_label})"
            for task in projection.task_plan
        )
    if projection.usage is not None:
        usage = projection.usage
        total_tokens = usage.prompt_tokens + usage.completion_tokens
        lines.append(
            f"Model activity: {usage.call_count} calls · "
            f"{total_tokens:,} tokens · {terminal_safe_text(usage.model_name)}"
        )
        lines.extend(
            f"  {terminal_safe_text(item.purpose_label)}: {item.call_count} calls · "
            f"{item.prompt_tokens + item.completion_tokens:,} tokens"
            for item in projection.usage_by_purpose
        )
    if projection.subagents:
        lines.append("Specialists:")
        for item in projection.subagents:
            lines.append(
                f"  {terminal_safe_text(item.role_label)}: {terminal_safe_text(item.status_label)}"
            )
            if item.task_summary is not None:
                lines.append(
                    f"    {SPECIALIST_TASK_LABEL}: {terminal_safe_text(item.task_summary)}"
                )
            if item.result_summary is not None:
                lines.append(
                    f"    {SPECIALIST_RESULT_LABEL}: {terminal_safe_text(item.result_summary)}"
                )
            if item.review_proposals is not None:
                lines.extend(
                    f"    Unverified review proposal: {terminal_safe_text(candidate.summary)}"
                    for candidate in item.review_proposals.candidates
                )
    if projection.views:
        lines.append("Views:")
        for number, view in enumerate(projection.views, start=1):
            lines.append(f"View {number}")
            lines.extend(view_lines(view.record))
    if projection.suggestions:
        lines.append("Suggested next steps:")
        lines.extend(
            f"  {terminal_safe_text(item.label)}: "
            f"{terminal_safe_text(item.prompt, preserve_newlines=True)}"
            for item in projection.suggestions
        )
    return tuple(lines)


def format_action_record_lines(action: ProjectionActionRecord) -> tuple[str, ...]:
    """Render one correlated action record without reconstructing its state."""
    lines = [f"  [{action_state_label(action.state)}] {action_heading(action)}"]
    lines.extend(f"    {line}" for line in platform_status_lines(action))
    if action.automatic_rule is not None:
        lines.append(
            "    allowed automatically (rule " + terminal_safe_text(action.automatic_rule) + ")"
        )
    elif action.group_id is not None:
        lines.append(f"    decision {action.decision or 'pending'} (complete action set)")
    if action.arguments:
        lines.append(
            f"    {action_arguments_label(action)}: "
            + terminal_safe_text(
                json.dumps(action.arguments, sort_keys=True, separators=(",", ":"))
            )
        )
    if action.outcome is not None:
        lines.append(
            f"    exit {action.outcome.exit_code} · {terminal_safe_text(action.outcome.summary)}"
        )
        if action.outcome.result:
            lines.extend(
                f"      {terminal_safe_text(line)}" for line in action.outcome.result.splitlines()
            )
        if action.outcome.result_truncated:
            lines.append("      [output truncated]")
    if action.affected_paths:
        lines.append(
            "    paths: "
            + ", ".join(
                f"{item.effect} {terminal_safe_text(item.path)} ({item.provenance})"
                for item in action.affected_paths
            )
        )
    return tuple(lines)


def format_model_status(gateway: SessionGateway, *, session_id: str) -> str:
    """Format the active model route without exposing credentials."""
    validation = gateway.validate_model_profile()
    profile = validation["profile"]
    decision = validation["policy_decision"]
    return "\n".join(
        (
            f"Model: {terminal_safe_text(profile['model'])}",
            f"Credentials: {validation['credential_status']}",
            format_reasoning_effort(gateway.session_reasoning_effort(session_id)).splitlines()[0],
            f"Action review: {action_mode_label(validation['action_review_mode'])}",
            f"Policy: {decision['decision']} ({terminal_safe_text(decision['reason'])})",
        )
    )


def reasoning_effort_label(projection: ReasoningEffortResponse | None) -> str:
    """Return the gateway's one-line level and source for terminal clients."""
    if projection is None:
        return "Reasoning effort: no active model profile"
    return f"Reasoning effort: {terminal_safe_text(projection['label'])}"


def format_reasoning_effort(projection: ReasoningEffortResponse | None) -> str:
    """Format the gateway's reasoning-effort projection for terminal clients."""
    if projection is None:
        return reasoning_effort_label(None)
    return "\n".join(
        (reasoning_effort_label(projection), terminal_safe_text(projection["summary"]))
    )


def format_action_settings(settings: ActionSettingsResponse) -> str:
    """Format gateway-owned action-mode metadata for terminal interfaces."""
    lines = [
        "Action review",
        "",
        terminal_safe_text(settings["scope_description"], preserve_newlines=True),
        "",
    ]
    if not settings["change_allowed"] and settings["change_blocked_reason"]:
        lines.extend(
            (
                terminal_safe_text(
                    settings["change_blocked_reason"],
                    preserve_newlines=True,
                ),
                "",
            )
        )
    selected = settings["review_mode"]
    for item in settings["modes"]:
        marker = "*" if item["mode"] == selected else " "
        default = " (default)" if item["mode"] == settings["default_mode"] else ""
        allowed = item["allowed"]
        availability = "" if allowed else " (unavailable)"
        lines.append(f"{marker} {terminal_safe_text(item['label'])}{default}{availability}")
        lines.append(f"  {terminal_safe_text(item['description'], preserve_newlines=True)}")
        if not allowed and (reason := item["unavailable_reason"]):
            lines.append(f"  {terminal_safe_text(reason, preserve_newlines=True)}")
        else:
            lines.append(f"  Select: /permissions {terminal_safe_text(item['mode'])}")
        lines.append("")
    return "\n".join(lines).rstrip()


def format_specialist_settings(settings: SpecialistSettingsResponse) -> str:
    """Format the gateway-owned specialist catalog for terminal clients."""
    lines = ["Research specialists", ""]
    for availability, heading in (
        ("available", "Available"),
        ("unavailable", "Not available in this release"),
    ):
        roles = [role for role in settings["specialists"] if role["availability"] == availability]
        if not roles:
            continue
        lines.append(heading)
        for role in roles:
            lines.append(f"  {terminal_safe_text(role['label'])}")
            lines.append(f"    {terminal_safe_text(role['description'], preserve_newlines=True)}")
            if role["skills"]:
                lines.append(
                    "    Skills: "
                    + ", ".join(terminal_safe_text(skill) for skill in role["skills"])
                )
            if availability == "available":
                lines.append(f"    {terminal_safe_text(role['presentation_summary'])}")
            elif role["unavailable_reason"]:
                lines.append(
                    "    "
                    + terminal_safe_text(
                        role["unavailable_reason"],
                        preserve_newlines=True,
                    )
                )
        lines.append("")
    return "\n".join(lines).rstrip()
