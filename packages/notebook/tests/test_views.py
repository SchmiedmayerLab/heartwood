# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""Notebook widget renderings of the shared view fixtures."""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path

import pytest

from heartwood.notebook import _views
from heartwood.notebook._views import ViewWidgetSpec, build_view_spec, render_view
from heartwood.schemas.views import ViewRecord

_FIXTURES = Path(__file__).parents[3] / "fixtures" / "synthetic" / "views" / "accepted"


def _record(name: str) -> ViewRecord:
    return ViewRecord.model_validate_json((_FIXTURES / f"{name}.json").read_text())


def _walk(spec: ViewWidgetSpec) -> Iterator[ViewWidgetSpec]:
    yield spec
    for child in spec.children:
        yield from _walk(child)


def _markup(spec: ViewWidgetSpec) -> str:
    return "".join(item.html for item in _walk(spec))


def test_every_component_has_a_widget_from_the_fixtures() -> None:
    kinds: set[str] = set()
    for path in sorted(_FIXTURES.glob("*.json")):
        kinds.update(item.kind for item in _walk(build_view_spec(_record(path.stem))))
    assert kinds == {
        "box",
        "row",
        "tabs",
        "html",
        "text",
        "textarea",
        "checkbox",
        "choice",
        "choices",
        "progress",
        "button",
    }
    allocations = build_view_spec(_record("system-allocations"))
    tabs = next(item for item in _walk(allocations) if item.kind == "tabs")
    assert tabs.titles == ("Compute", "Storage")
    progress = next(item for item in _walk(allocations) if item.kind == "progress")
    assert (progress.value, progress.minimum, progress.maximum) == (47.5, 0, 200)
    form = list(_walk(build_view_spec(_record("agent-request-form"))))
    choices = next(item for item in form if item.kind == "choices")
    assert choices.options == (("GPU", "gpu"), ("Large memory", "large-memory"))
    assert choices.value == ["gpu"]
    button = next(item for item in form if item.kind == "button")
    assert button.description == "Review request"
    assert button.tooltip == "Opens a review of platform request allocation.increase"
    summary = _markup(build_view_spec(_record("agent-analysis-summary")))
    for fragment in (
        "<th>Arm</th>",
        "<td>Treatment</td>",
        "<strong>0.81</strong>",
        "<th>Token budget</th>",
    ):
        assert fragment in summary
    audit = _markup(build_view_spec(_record("system-audit")))
    assert "<strong>OK</strong> Hash chain verified" in audit
    assert "<small>2026-01-15T09:12:30Z</small> Action set approved<br>Two file changes" in audit
    assert "<hr>" in _markup(build_view_spec(_record("system-project-home")))


def test_widgets_build_with_ipywidgets() -> None:
    pytest.importorskip("ipywidgets")
    for path in sorted(_FIXTURES.glob("*.json")):
        widget = render_view(_record(path.stem))
        assert type(widget).__name__ == "VBox"


def test_widget_rendering_falls_back_to_the_specification(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_views, "_load_widgets", lambda: None)
    assert render_view(_record("system-audit")) == build_view_spec(_record("system-audit"))


def test_references_show_a_title_only_when_visible() -> None:
    hidden = _markup(build_view_spec(_record("system-files")))
    assert "results/summary.csv" not in hidden
    assert hidden.count("File: unavailable") == 3
    shown = _markup(
        build_view_spec(
            _record("system-files"), visible_references={("file", "results/summary.csv")}
        )
    )
    assert "File <code>results/summary.csv</code>: results/summary.csv" in shown


def test_agent_and_service_views_are_framed_and_named() -> None:
    agent = build_view_spec(_record("agent-analysis-summary"))
    assert agent.frame == "origin"
    assert "Agent view: composed by the agent" in agent.children[0].html
    service = build_view_spec(_record("service-allocation-status"))
    assert "Service view from control-service" in service.children[0].html
    system = build_view_spec(_record("system-audit"))
    assert system.frame == ""
    assert "view:" not in _markup(system).lower()


def test_strings_are_escaped_and_control_characters_visible() -> None:
    document = json.loads((_FIXTURES / "system-audit.json").read_text())
    document["message"]["createSurface"]["components"][1]["text"] = (
        "<script>x</script> \x1b[31m & [l](t)"
    )
    markup = _markup(build_view_spec(ViewRecord.model_validate(document)))
    assert "&lt;script&gt;x&lt;/script&gt; \\x1b[31m &amp; [l](t)" in markup
    assert "<script>" not in markup


def test_input_labels_never_reach_typeset_widget_descriptions() -> None:
    widgets = pytest.importorskip("ipywidgets")
    pending = [render_view(_record("agent-request-form")), render_view(_record("system-members"))]
    labels = []
    while pending:
        widget = pending.pop()
        pending.extend(getattr(widget, "children", ()))
        if isinstance(widget, widgets.Button):
            continue
        assert getattr(widget, "description", "") == ""
        if isinstance(widget, widgets.HTML):
            labels.append(widget.value)
    assert "Additional hours" in labels
    assert "Notify me when decided" in labels


def test_session_views_render_after_the_sections(monkeypatch: pytest.MonkeyPatch) -> None:
    from heartwood.core_adapter.agent_views import presented_view_payload
    from heartwood.gateway import project_session
    from heartwood.notebook import NotebookViewModel, build_view_specs, render_views, render_widgets
    from heartwood.session import EventKind, SessionEvent

    record = _record("agent-analysis-summary")
    event = SessionEvent(
        event_id="event-0",
        session_id="session-1",
        sequence=0,
        kind=EventKind.VIEW_PRESENTED,
        occurred_at="2026-12-01T00:00:00Z",
        payload=presented_view_payload("call-1", record),
    )
    view_model = NotebookViewModel(project_session((event,), session_id="session-1"))

    assert build_view_specs(view_model) == (build_view_spec(record),)
    pytest.importorskip("ipywidgets")
    (widget,) = render_views(view_model).children  # type: ignore[attr-defined]
    assert type(widget).__name__ == "VBox"
    sections = render_widgets(view_model).children  # type: ignore[attr-defined]
    assert "Views" in sections[-2].value
    monkeypatch.setattr("heartwood.notebook._widgets._load_widgets", lambda: None)
    assert render_views(view_model) == (build_view_spec(record),)
