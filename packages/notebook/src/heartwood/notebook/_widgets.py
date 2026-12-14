# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""Optional widget rendering for the shared session projection."""

from __future__ import annotations

import html
import importlib
import json
from collections.abc import Callable
from dataclasses import dataclass
from types import ModuleType
from typing import TYPE_CHECKING, Protocol, cast

from heartwood.gateway import (
    SPECIALIST_RESULT_LABEL,
    SPECIALIST_TASK_LABEL,
    ProjectionSubagent,
    action_arguments_label,
    action_heading,
    action_review_heading,
    action_risk_label,
    action_state_label,
    action_summary_label,
    action_tool_label,
    display_safe_text,
    outside_review_lines,
    planning_lines,
    platform_status_lines,
    retained_approval_notice,
    specialist_review_lines,
)
from heartwood.notebook._view_model import NotebookViewModel
from heartwood.schemas import JsonValue, ProjectReadinessResponse
from heartwood.schemas.planning import PlanningProjection

if TYPE_CHECKING:
    from heartwood.notebook._views import ViewWidgetSpec


@dataclass(frozen=True, slots=True)
class WidgetSpec:
    """Deterministic widget section specification used when widgets are unavailable."""

    title: str
    items: tuple[str, ...]


class _WidgetFactory(Protocol):
    def __call__(self, *args: object, **kwargs: object) -> object:
        """Create one widget object."""


def build_widget_spec(view_model: NotebookViewModel) -> tuple[WidgetSpec, ...]:
    """Build deterministic widget section specifications."""
    workflow_sections: tuple[WidgetSpec, ...] = ()
    run = view_model.workflow
    if run is not None:
        checks = (
            ()
            if run.evaluation is None
            else tuple(f"{check.check_id}: {check.status}" for check in run.evaluation.checks)
        )
        workflow_sections = (
            WidgetSpec(
                "Research Workflow",
                (
                    f"{run.binding.workflow_id}: {run.stage_id} ({run.phase})",
                    *checks,
                    *(
                        (view_model.projection.review_execution.summary,)
                        if view_model.projection.review_execution is not None
                        else ()
                    ),
                    *(
                        (
                            "Review limitation: "
                            + run.research_review.unavailable_reason.replace("-", " "),
                        )
                        if run.research_review is not None
                        and run.research_review.unavailable_reason
                        else ()
                    ),
                    *(
                        (f"Research review: {run.research_review.status}",)
                        if run.research_review is not None
                        else ()
                    ),
                    *(
                        tuple(
                            f"{item.verification}: {item.verified_claim or item.reason}"
                            for item in run.research_review.assessment.findings
                        )
                        if run.research_review is not None
                        and run.research_review.assessment is not None
                        else ()
                    ),
                    *(control.label for control in view_model.workflow_controls),
                ),
            ),
            WidgetSpec(
                "Analysis Artifacts",
                tuple(f"{item.artifact_id}: {item.path}" for item in run.binding.artifacts),
            ),
            *(
                WidgetSpec(
                    f"Corrections: {series.stage_id}",
                    (
                        (series.stop_reason or "running").replace("-", " "),
                        *(
                            "\n".join(
                                (
                                    f"Attempt {index}/{series.maximum_attempts}: {attempt.status}",
                                    *(
                                        (attempt.unavailable_reason.replace("-", " "),)
                                        if attempt.unavailable_reason
                                        else ()
                                    ),
                                    *(
                                        tuple(
                                            f"{check.status.replace('_', ' ')}: {check.reason}"
                                            for check in attempt.assessment.checks
                                        )
                                        if attempt.assessment is not None
                                        else ()
                                    ),
                                    *(item.path for item in attempt.plan.outputs),
                                )
                            )
                            for index, attempt in enumerate(series.attempts, start=1)
                        ),
                    ),
                )
                for series in run.corrections
            ),
        )
    if view_model.experiments:
        workflow_sections += (
            WidgetSpec(
                "Experiment Records",
                tuple(
                    "\n".join(
                        (
                            f"{experiment.run_id}: {experiment.status}",
                            f"Environment: {experiment.definition.environment.sha256}",
                            f"Linked events: {len(experiment.evidence)}",
                            *(f"{item.path}: {item.sha256}" for item in experiment.outputs),
                        )
                    )
                    for experiment in view_model.experiments
                ),
            ),
        )
    return (
        WidgetSpec(
            "Conversation",
            _conversation_items(view_model),
        ),
        WidgetSpec(
            "Activity",
            tuple(
                f"{item.sequence:03d} {item.label}: {item.detail}" for item in view_model.activity
            ),
        ),
        WidgetSpec(
            "Action Review",
            _approval_items(view_model),
        ),
        WidgetSpec(
            "Agent Actions",
            _action_items(view_model),
        ),
        WidgetSpec(
            "Tasks",
            tuple(f"{task.status_label}: {task.title}" for task in view_model.task_plan),
        ),
        *workflow_sections,
        WidgetSpec(
            "Suggested Next Steps",
            tuple(
                f"{suggestion.label}: {suggestion.prompt}" for suggestion in view_model.suggestions
            ),
        ),
        WidgetSpec(
            "Runtime",
            _runtime_items(view_model),
        ),
        WidgetSpec(
            "Specialists",
            tuple(_specialist_item(agent) for agent in view_model.subagents),
        ),
    )


def _conversation_items(view_model: NotebookViewModel) -> tuple[str, ...]:
    items = [
        f"{message.label}: {message.content}" + (f"\n{message.detail}" if message.detail else "")
        for message in view_model.conversation
    ]
    if view_model.streaming_text:
        items.append(f"Agent (working): {view_model.streaming_text}")
    return tuple(items)


def _approval_items(view_model: NotebookViewModel) -> tuple[str, ...]:
    group = view_model.pending_approval
    if group is None:
        return ()
    action_label = "action" if len(group.actions) == 1 else "actions"
    items = [
        f"Approval not sent: {retained_approval_notice(view_model.projection)}"
        if group.decision == "approved"
        else f"Review {len(group.actions)} {action_label} as one complete set: pending"
    ]
    for index, action in enumerate(group.actions, 1):
        heading = action_review_heading(action)
        lines = [
            f"{index}. {heading}",
            f"{action_tool_label(action.tool_name)} · {action_risk_label(action.risk)}",
            *outside_review_lines(action),
        ]
        if action.summary:
            lines.append(f"{action_summary_label(action)}: {action.summary}")
        lines.extend(specialist_review_lines(action))
        if action.arguments:
            lines.append(
                f"{action_arguments_label(action)}:\n"
                + json.dumps(action.arguments, indent=2, sort_keys=True)
            )
        items.append("\n".join(lines))
    return tuple(items)


def _action_items(view_model: NotebookViewModel) -> tuple[str, ...]:
    items: list[str] = []
    for action in view_model.actions:
        label = action_heading(action)
        outcome = (
            ""
            if action.outcome is None
            else f" · exit {action.outcome.exit_code}: {action.outcome.summary}"
        )
        truncated = (
            " · output truncated"
            if action.outcome is not None and action.outcome.result_truncated
            else ""
        )
        lines = [f"{action_state_label(action.state)}: {label}{outcome}{truncated}"]
        lines.extend(platform_status_lines(action))
        if action.automatic_rule is not None:
            lines.append(f"Allowed automatically (rule {action.automatic_rule})")
        elif action.group_id is not None:
            lines.append(f"Complete action set decision: {action.decision or 'pending'}")
        if action.arguments:
            lines.append(
                f"{action_arguments_label(action)}:\n"
                + json.dumps(action.arguments, indent=2, sort_keys=True)
            )
        if action.affected_paths:
            lines.append(
                "Paths: "
                + ", ".join(
                    f"{path.effect} {path.path} ({path.provenance})"
                    for path in action.affected_paths
                )
            )
        if action.outcome is not None and action.outcome.result:
            lines.append(f"Output:\n{action.outcome.result}")
        items.append("\n".join(lines))
    return tuple(items)


def _runtime_items(view_model: NotebookViewModel) -> tuple[str, ...]:
    items = [f"Status: {view_model.researcher_status.label}"]
    if (end := view_model.session_end_notice) is not None:
        items.append(end.text())
    if view_model.reasoning_effort is not None:
        items.append(f"Reasoning effort: {view_model.reasoning_effort['summary']}")
    if view_model.researcher_notice is not None:
        items.append(f"{view_model.researcher_notice.label}: {view_model.researcher_notice.detail}")
    if view_model.usage is not None:
        usage = view_model.usage
        items.append(
            f"Usage: {usage.prompt_tokens} input, "
            f"{usage.completion_tokens} output tokens across "
            f"{usage.call_count} calls ({usage.model_name})"
        )
    items.extend(
        f"{usage.purpose_label}: {usage.call_count} calls, "
        f"{usage.prompt_tokens + usage.completion_tokens} tokens"
        for usage in view_model.usage_by_purpose
    )
    return tuple(items)


def _specialist_item(agent: ProjectionSubagent) -> str:
    details = [f"{agent.role_label}: {agent.status_label}"]
    if agent.task_summary is not None:
        details.append(f"{SPECIALIST_TASK_LABEL}: {agent.task_summary}")
    if agent.result_summary is not None:
        details.append(f"{SPECIALIST_RESULT_LABEL}: {agent.result_summary}")
    if agent.review_proposals is not None:
        details.extend(
            f"Unverified review proposal: {candidate.summary}"
            for candidate in agent.review_proposals.candidates
        )
    return "\n".join(details)


def build_policy_spec(readiness: ProjectReadinessResponse) -> WidgetSpec:
    """Describe every dimension of the effective policy the gateway reports."""

    def value(item: object) -> str:
        if item is None:
            return "not set"
        if isinstance(item, list):
            return ", ".join(str(entry) for entry in item) or "none"
        return str(item)

    return WidgetSpec(
        "Effective Policy",
        tuple(
            f"{name.replace('_', ' ').capitalize()}: {value(item)}"
            for name, item in readiness["policy"].items()
        ),
    )


def build_planning_spec(projection: PlanningProjection) -> WidgetSpec:
    """Describe plans, estimates, budgets and outcomes with the terminal's lines."""
    return WidgetSpec("Research Planning", planning_lines(projection))


def render_planning(projection: PlanningProjection) -> object:
    """Render planning if ``ipywidgets`` is installed, otherwise its specification."""
    spec = build_planning_spec(projection)
    widgets = _load_widgets()
    if widgets is None:
        return spec
    return _factory(widgets, "HTML")(value=_section_html(spec.title, spec.items))


def render_policy(readiness: ProjectReadinessResponse) -> object:
    """Render the effective policy if ``ipywidgets`` is installed, otherwise its specification."""
    spec = build_policy_spec(readiness)
    widgets = _load_widgets()
    if widgets is None:
        return spec
    return _factory(widgets, "HTML")(value=_section_html(spec.title, spec.items))


def build_view_specs(view_model: NotebookViewModel) -> tuple[ViewWidgetSpec, ...]:
    """Describe the session's current views as widgets, the most recently presented last."""
    # The view renderer builds on this module's widget loading, so it is imported here.
    from heartwood.notebook._views import build_view_spec

    return tuple(build_view_spec(view.record) for view in view_model.views)


def render_views(
    view_model: NotebookViewModel,
    *,
    press: Callable[[str, str, str, dict[str, JsonValue]], object] | None = None,
) -> object:
    """Render the current views with ``ipywidgets`` if installed, otherwise their specifications.

    With ``press``, such as ``NotebookSession.press``, a control's button sends the view's
    event identifier, the control, its template scope and the values of its inputs.
    """
    from heartwood.notebook._views import render_view

    widgets = _load_widgets()
    if widgets is None:
        return build_view_specs(view_model)

    def bound(event_id: str) -> Callable[[str, str, dict[str, JsonValue]], object] | None:
        if press is None:
            return None
        return lambda control_id, scope, values: press(event_id, control_id, scope, values)

    return _factory(widgets, "VBox")(
        [render_view(view.record, press=bound(view.event_id)) for view in view_model.views]
    )


def render_widgets(
    view_model: NotebookViewModel,
    *,
    press: Callable[[str, str, str, dict[str, JsonValue]], object] | None = None,
) -> object:
    """Render ``ipywidgets`` if installed, otherwise return widget specifications.

    The current views follow the sections; without ``ipywidgets``, ``build_view_specs``
    describes them. ``press`` connects their controls as in ``render_views``.
    """
    widgets = _load_widgets()
    if widgets is None:
        return build_widget_spec(view_model)
    html_widget = _factory(widgets, "HTML")
    vbox = _factory(widgets, "VBox")
    sections = [
        html_widget(value=_section_html(spec.title, spec.items))
        for spec in build_widget_spec(view_model)
    ]
    if view_model.views:
        sections.append(html_widget(value="<section><h3>Views</h3></section>"))
        sections.append(render_views(view_model, press=press))
    return vbox(sections)


def _load_widgets() -> ModuleType | None:
    try:
        return importlib.import_module("ipywidgets")
    except ImportError:
        return None


def _factory(module: ModuleType, name: str) -> _WidgetFactory:
    candidate = getattr(module, name)
    if not callable(candidate):
        msg = f"ipywidgets.{name} is not callable"
        raise TypeError(msg)
    return cast(_WidgetFactory, candidate)


def _section_html(title: str, items: tuple[str, ...]) -> str:
    escaped_title = html.escape(display_safe_text(title))
    if not items:
        return f"<section><h3>{escaped_title}</h3><p>None</p></section>"
    rendered_items = "".join(
        (
            '<li><pre style="margin: 0; overflow-wrap: anywhere; '
            f'white-space: pre-wrap">{html.escape(display_safe_text(item, preserve_newlines=True))}'
            "</pre></li>"
        )
        for item in items
    )
    return f"<section><h3>{escaped_title}</h3><ul>{rendered_items}</ul></section>"
