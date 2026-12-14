# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""Trusted widget rendering of recorded interface views for the notebook.

A view becomes a tree of ``ViewWidgetSpec`` entries, which ``render_view`` turns into
``ipywidgets`` when they are installed. HTML entries are built only from escaped text:
every string passes ``display_safe_text`` and ``html.escape``. Input labels are escaped
HTML beside the input, because ipywidgets typesets input descriptions as math; options,
tab titles and button text are plain text. Inputs keep their values in the widget;
controls render as buttons that send the gateway's control press command with the values
of the inputs they bind, and as disabled buttons where no session is given.
Agent and service views sit in a dashed frame under a header naming their origin.
"""

from __future__ import annotations

import html
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass
from types import ModuleType
from typing import Literal

from heartwood.gateway import display_safe_text
from heartwood.notebook._widgets import _factory, _load_widgets
from heartwood.schemas import JsonValue
from heartwood.schemas.views import (
    REFERENCE_KIND_LABELS,
    STATUS_LABELS,
    CardComponent,
    CheckBoxComponent,
    ChoicePickerComponent,
    ColumnComponent,
    ControlComponent,
    DataBinding,
    DividerComponent,
    FactsComponent,
    ListComponent,
    MetricComponent,
    ProgressComponent,
    ReferenceComponent,
    RowComponent,
    StatusComponent,
    TableComponent,
    TabsComponent,
    TextComponent,
    TextFieldComponent,
    TimelineComponent,
    ViewNode,
    ViewRecord,
    control_summary,
    format_number,
    literal,
    origin_label,
)

type WidgetKind = Literal[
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
]


@dataclass(frozen=True, slots=True)
class ViewWidgetSpec:
    """One widget of a rendered view, deterministic for tests and environments without widgets.

    ``html`` holds escaped markup for ``html`` entries; ``description`` is a plain-text
    label; ``value`` the current input or progress value; ``options`` and ``titles`` the
    plain-text choices and tab titles; ``frame`` marks a card or an agent or service view.
    """

    kind: WidgetKind
    html: str = ""
    description: str = ""
    placeholder: str = ""
    value: JsonValue = None
    options: tuple[tuple[str, str], ...] = ()
    titles: tuple[str, ...] = ()
    minimum: float = 0
    maximum: float = 1
    tooltip: str = ""
    frame: Literal["", "card", "origin"] = ""
    children: tuple[ViewWidgetSpec, ...] = ()
    # An input's data model path; a control's identifier, template scope and bound paths.
    path: str = ""
    control: tuple[str, str] | None = None
    binds: tuple[str, ...] = ()


type Press = Callable[[str, str, dict[str, JsonValue]], object]
"""Send a press of a control, named by its identifier and scope, with input values."""


def build_view_spec(
    record: ViewRecord, *, visible_references: Collection[tuple[str, str]] = ()
) -> ViewWidgetSpec:
    """Describe a recorded view as widgets; unlisted references render as unavailable."""
    body = _spec(record.root, visible_references)
    label = origin_label(record.origin)
    if label is None:
        return body
    header = ViewWidgetSpec("html", html=f"<p><strong>{_escape(label)}</strong></p>")
    return ViewWidgetSpec("box", frame="origin", children=(header, body))


def render_view(
    record: ViewRecord,
    *,
    visible_references: Collection[tuple[str, str]] = (),
    press: Press | None = None,
) -> object:
    """Render a view with ``ipywidgets`` if installed, otherwise return its specification.

    With ``press``, each control's button sends a press with the current values of the
    inputs the control binds.
    """
    spec = build_view_spec(record, visible_references=visible_references)
    widgets = _load_widgets()
    return spec if widgets is None else _widget(spec, widgets, press, {})


def _escape(value: object, *, preserve_newlines: bool = False) -> str:
    return html.escape(display_safe_text(value, preserve_newlines=preserve_newlines))


def _plain(value: object) -> str:
    return display_safe_text(literal(value))


def _html(markup: str) -> ViewWidgetSpec:
    return ViewWidgetSpec("html", html=markup)


def _spec(node: ViewNode, visible: Collection[tuple[str, str]]) -> ViewWidgetSpec:
    component = node.component
    children = tuple(_spec(child, visible) for child in node.children)
    if isinstance(component, ColumnComponent | ListComponent):
        return ViewWidgetSpec("box", children=children)
    if isinstance(component, RowComponent):
        return ViewWidgetSpec("row", children=children)
    if isinstance(component, CardComponent):
        title = (
            ()
            if component.title is None
            else (_html(f"<h4>{_escape(literal(component.title))}</h4>"),)
        )
        return ViewWidgetSpec("box", frame="card", children=(*title, *children))
    if isinstance(component, TabsComponent):
        titles = tuple(_plain(tab.title) for tab in component.tabs)
        return ViewWidgetSpec("tabs", titles=titles, children=children)
    if isinstance(component, DividerComponent):
        return _html("<hr>")
    if isinstance(component, TextComponent):
        size = "0.85em" if component.variant == "caption" else "1em"
        text = _escape(literal(component.text), preserve_newlines=True)
        return _html(f'<p style="font-size: {size}; white-space: pre-wrap">{text}</p>')
    if isinstance(component, FactsComponent):
        rows = "".join(
            f"<tr><th>{_escape(literal(item.label))}</th><td>{_escape(literal(item.value))}</td></tr>"
            for item in component.items
        )
        return _html(f"<table>{rows}</table>")
    if isinstance(component, TableComponent):
        return _html(_table(component, node.rows))
    if isinstance(component, MetricComponent):
        unit = "" if component.unit is None else f" {_escape(literal(component.unit))}"
        comparison = (
            ""
            if component.comparison is None
            else f"<br><small>{_escape(literal(component.comparison))}</small>"
        )
        return _html(
            f"<p>{_escape(literal(component.label))}<br>"
            f"<strong>{_escape(format_number(literal(component.value)))}{unit}</strong>{comparison}</p>"
        )
    if isinstance(component, StatusComponent):
        return _html(
            f"<p><strong>{_escape(STATUS_LABELS[component.state])}</strong> "
            f"{_escape(literal(component.label))}</p>"
        )
    if isinstance(component, ProgressComponent):
        return ViewWidgetSpec(
            "progress",
            description="" if component.label is None else _plain(component.label),
            value=literal(component.value),
            minimum=component.minimum,
            maximum=component.maximum,
        )
    if isinstance(component, TimelineComponent):
        items = "".join(
            _timeline_item(item.title, item.time, item.detail) for item in component.items
        )
        return _html(f"<ol>{items}</ol>")
    if isinstance(component, ReferenceComponent):
        return _html(f"<p>{_reference(component, visible)}</p>")
    if isinstance(component, TextFieldComponent):
        return ViewWidgetSpec(
            "textarea" if component.variant == "longText" else "text",
            description=_plain(component.label),
            placeholder="" if component.placeholder is None else _plain(component.placeholder),
            value=node.input_value if isinstance(node.input_value, str) else "",
            path=node.input_path or "",
        )
    if isinstance(component, CheckBoxComponent):
        return ViewWidgetSpec(
            "checkbox",
            description=_plain(component.label),
            value=node.input_value is True,
            path=node.input_path or "",
        )
    if isinstance(component, ChoicePickerComponent):
        selected = node.input_value if isinstance(node.input_value, list) else []
        return ViewWidgetSpec(
            "choice" if component.variant == "mutuallyExclusive" else "choices",
            description="" if component.label is None else _plain(component.label),
            options=tuple((_plain(option.label), option.value) for option in component.options),
            value=selected,
            path=node.input_path or "",
        )
    assert isinstance(component, ControlComponent)
    return ViewWidgetSpec(
        "button",
        description=_plain(component.label),
        tooltip=display_safe_text(control_summary(component.request)),
        control=(component.identifier, node.scope),
        binds=tuple(
            argument.path if argument.path.startswith("/") else f"{node.scope}/{argument.path}"
            for argument in component.request.arguments.values()
            if isinstance(argument, DataBinding)
        ),
    )


def _timeline_item(title: object, time: object, detail: object) -> str:
    when = "" if time is None else f"<small>{_escape(literal(time))}</small> "
    note = "" if detail is None else f"<br>{_escape(literal(detail))}"
    return f"<li>{when}{_escape(literal(title))}{note}</li>"


def _reference(component: ReferenceComponent, visible: Collection[tuple[str, str]]) -> str:
    kind = _escape(REFERENCE_KIND_LABELS[component.target.kind])
    identifier = literal(component.target.identifier)
    if (component.target.kind, identifier) not in visible:
        return f"{kind}: unavailable"
    title = "" if component.title is None else f": {_escape(literal(component.title))}"
    return f"{kind} <code>{_escape(identifier)}</code>{title}"


def _cell(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "yes" if value else "no"
    return _escape(format_number(value) if isinstance(value, int | float) else value)


def _table(component: TableComponent, rows: tuple[Mapping[str, JsonValue], ...]) -> str:
    ordered = list(rows)
    if component.sort is not None:
        key = component.sort.column
        present = [row for row in ordered if row.get(key) is not None]
        present.sort(
            key=lambda row: row[key],  # type: ignore[arg-type, return-value]
            reverse=component.sort.direction == "descending",
        )
        ordered = present + [row for row in ordered if row.get(key) is None]
    head = "".join(f"<th>{_escape(column.label)}</th>" for column in component.columns)
    body = "".join(
        "<tr>"
        + "".join(f"<td>{_cell(row.get(column.key))}</td>" for column in component.columns)
        + "</tr>"
        for row in ordered
    )
    return f"<table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table>"


def _widget(
    spec: ViewWidgetSpec,
    module: ModuleType,
    press: Press | None,
    inputs: dict[str, tuple[ViewWidgetSpec, object]],
) -> object:
    """Build the widget of ``spec``; ``inputs`` collects input widgets by data model path."""
    children = [_widget(child, module, press, inputs) for child in spec.children]

    def make(name: str, **kwargs: object) -> object:
        return _factory(module, name)(**kwargs)

    if spec.kind in {"box", "row"}:
        border = {"origin": "2px dashed", "card": "1px solid"}.get(spec.frame, "")
        layout = make("Layout", border=border, padding="4px")
        return make("VBox" if spec.kind == "box" else "HBox", children=children, layout=layout)
    if spec.kind == "tabs":
        return make("Tab", children=children, titles=spec.titles)
    if spec.kind == "html":
        return make("HTML", value=spec.html)
    if spec.kind == "button":
        # Button text is plain text; widget descriptions of inputs are typeset as math.
        button = make(
            "Button",
            description=spec.description,
            tooltip=spec.tooltip,
            disabled=press is None or spec.control is None,
        )
        if press is not None and spec.control is not None:
            control_id, scope = spec.control

            outcome = make("HTML", value="")

            def send(_button: object) -> None:
                values = {
                    path: _input_value(*inputs[path]) for path in spec.binds if path in inputs
                }
                # One press at a time from this button.
                button.disabled = True  # type: ignore[attr-defined]
                try:
                    press(control_id, scope, values)
                except Exception as error:  # The outcome is shown beside the button.
                    outcome.value = _escape(str(error))  # type: ignore[attr-defined]
                else:
                    outcome.value = _escape(  # type: ignore[attr-defined]
                        "The gateway opened an outside operation review of the request."
                    )
                finally:
                    button.disabled = False  # type: ignore[attr-defined]

            button.on_click(send)  # type: ignore[attr-defined]
            return make("HBox", children=[button, outcome])
        return button
    if spec.kind in {"text", "textarea"}:
        widget = make(
            "Textarea" if spec.kind == "textarea" else "Text",
            value=spec.value,
            placeholder=spec.placeholder,
        )
    elif spec.kind == "checkbox":
        widget = make("Checkbox", value=spec.value, indent=False)
    elif spec.kind == "choice":
        choice = spec.value[0] if isinstance(spec.value, list) and spec.value else None
        widget = make("RadioButtons", options=spec.options, value=choice)
    elif spec.kind == "choices":
        choices = tuple(spec.value) if isinstance(spec.value, list) else ()
        widget = make("SelectMultiple", options=spec.options, value=choices)
    else:
        widget = make("FloatProgress", value=spec.value, min=spec.minimum, max=spec.maximum)
    if spec.path:
        inputs[spec.path] = (spec, widget)
    if not spec.description:
        return widget
    # Labels go into escaped HTML because ipywidgets typesets input descriptions as math.
    label = make("HTML", value=_escape(spec.description))
    return make("HBox", children=[label, widget])


def _input_value(spec: ViewWidgetSpec, widget: object) -> JsonValue:
    """Read an input widget's value in the form the input writes to the data model."""
    value = getattr(widget, "value", None)
    if spec.kind == "choice":
        return [] if value is None else [str(value)]
    if spec.kind == "choices":
        return [str(item) for item in value or ()]
    if spec.kind == "checkbox":
        return value is True
    return "" if value is None else str(value)
