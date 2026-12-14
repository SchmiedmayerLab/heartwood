# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""Text rendering of recorded interface views for the terminal.

Every string is shown through ``display_safe_text``, so markup, control characters and
ANSI sequences stay inert. The lines are plain text: callers must not interpret them as
Rich markup. Agent and service views carry a header naming their origin and a frame on
every line, so their content cannot pass for Heartwood's own output.
"""

from __future__ import annotations

import unicodedata
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from itertools import count

from heartwood.gateway import display_safe_text
from heartwood.schemas import JsonValue
from heartwood.schemas.views import (
    REFERENCE_KIND_LABELS,
    STATUS_LABELS,
    CardComponent,
    CheckBoxComponent,
    ChoicePickerComponent,
    ColumnComponent,
    ControlComponent,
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

MAX_TABLE_ROWS = 20
MAX_CELL_WIDTH = 24
_FRAME = "│ "


def view_lines(
    record: ViewRecord,
    *,
    visible_references: Collection[tuple[str, str]] = (),
    width: int = 80,
) -> tuple[str, ...]:
    """Render a recorded view as terminal lines.

    ``visible_references`` lists the ``(kind, id)`` targets the viewer may open; every
    other reference renders as unavailable without its title. Controls are numbered in
    document order, and inputs show the identifier that ``control_press`` takes. Lines
    of agent and service views are wrapped to ``width`` columns inside the frame, so the
    terminal never wraps them out of it.
    """
    controls = count(1)
    body = list(_lines(record.root, lambda key: key in visible_references, controls))
    label = origin_label(record.origin)
    if label is None:
        return tuple(body)
    framed = (_FRAME + part for line in body for part in _wrap(line, width - len(_FRAME)))
    return (f"┌ {display_safe_text(label)}", *framed, "└")


def _wrap(line: str, width: int) -> Iterator[str]:
    """Split a line into parts of at most ``width`` terminal columns."""
    part: list[str] = []
    used = 0
    for character in line:
        columns = 2 if unicodedata.east_asian_width(character) in {"W", "F"} else 1
        if part and used + columns > width:
            yield "".join(part)
            part, used = [], 0
        part.append(character)
        used += columns
    yield "".join(part)


def _text(value: object) -> str:
    return display_safe_text(literal(value))


def _indent(lines: Iterator[str]) -> Iterator[str]:
    return (f"  {line}" for line in lines)


def _lines(
    node: ViewNode, visible: Callable[[tuple[str, str]], bool], controls: Iterator[int]
) -> Iterator[str]:
    component = node.component
    if isinstance(component, ColumnComponent | RowComponent):
        for child in node.children:
            yield from _lines(child, visible, controls)
    elif isinstance(component, ListComponent):
        for child in node.children:
            lines = list(_lines(child, visible, controls))
            if lines:
                yield f"- {lines[0]}"
                yield from (f"  {line}" for line in lines[1:])
    elif isinstance(component, CardComponent):
        if component.title is not None:
            yield f"[{_text(component.title)}]"
        yield from _indent(_lines(node.children[0], visible, controls))
    elif isinstance(component, TabsComponent):
        for tab, child in zip(component.tabs, node.children, strict=True):
            yield f"{_text(tab.title)}:"
            yield from _indent(_lines(child, visible, controls))
    elif isinstance(component, DividerComponent):
        yield "│" if component.axis == "vertical" else "─" * 32
    elif isinstance(component, TextComponent):
        text = display_safe_text(literal(component.text), preserve_newlines=True)
        yield from text.split("\n")
    elif isinstance(component, FactsComponent):
        pairs = [(_text(item.label), _text(item.value)) for item in component.items]
        width = max(len(label) for label, _ in pairs)
        yield from (f"{label + ':':<{width + 1}} {value}" for label, value in pairs)
    elif isinstance(component, TableComponent):
        yield from _table(component, node.rows)
    elif isinstance(component, MetricComponent):
        value = format_number(literal(component.value))
        unit = "" if component.unit is None else f" {_text(component.unit)}"
        comparison = "" if component.comparison is None else f" ({_text(component.comparison)})"
        yield f"{_text(component.label)}: {value}{unit}{comparison}"
    elif isinstance(component, ProgressComponent):
        share = (literal(component.value) - component.minimum) / (
            component.maximum - component.minimum
        )
        label = "Progress" if component.label is None else _text(component.label)
        yield f"{label}: {round(share * 100)}%"
    elif isinstance(component, TimelineComponent):
        for item in component.items:
            time = "" if item.time is None else f"{_text(item.time)}  "
            yield f"- {time}{_text(item.title)}"
            if item.detail is not None:
                yield f"  {_text(item.detail)}"
    elif isinstance(component, ReferenceComponent):
        yield _reference(component, visible)
    elif isinstance(component, TextFieldComponent):
        if isinstance(node.input_value, str) and node.input_value:
            shown = display_safe_text(node.input_value)
        elif component.placeholder is not None:
            shown = f"({_text(component.placeholder)})"
        else:
            shown = "(empty)"
        yield f"{_text(component.label)} [{_input_name(node)}]: {shown}"
    elif isinstance(component, CheckBoxComponent):
        mark = "x" if node.input_value is True else " "
        yield f"[{mark}] {_text(component.label)} [{_input_name(node)}]"
    elif isinstance(component, ChoicePickerComponent):
        selected = node.input_value if isinstance(node.input_value, list) else []
        marks = ("(•)", "( )") if component.variant == "mutuallyExclusive" else ("[x]", "[ ]")
        label = "" if component.label is None else f"{_text(component.label)} "
        yield f"{label}[{_input_name(node)}]:"
        for option in component.options:
            mark = marks[0] if option.value in selected else marks[1]
            yield f"  {mark} {_text(option.label)} = {display_safe_text(option.value)}"
    elif isinstance(component, ControlComponent):
        summary = display_safe_text(control_summary(component.request))
        yield f"{next(controls)}) {_text(component.label)}  [{summary}]"
    elif isinstance(component, StatusComponent):
        yield f"{STATUS_LABELS[component.state]}: {_text(component.label)}"


def _input_name(node: ViewNode) -> str:
    """Name an input as ``/press`` takes it: by identifier, inside a template by its path."""
    return node.component.identifier if not node.scope else display_safe_text(node.input_path)


def _reference(component: ReferenceComponent, visible: Callable[[tuple[str, str]], bool]) -> str:
    kind = REFERENCE_KIND_LABELS[component.target.kind]
    identifier = literal(component.target.identifier)
    if not visible((component.target.kind, identifier)):
        return f"{kind}: unavailable"
    title = "" if component.title is None else f": {_text(component.title)}"
    return f"{kind} {display_safe_text(identifier)}{title}"


def _cell(value: object) -> str:
    if value is None:
        return "-"
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, int | float):
        number = format_number(value)
        return number if len(number) <= MAX_CELL_WIDTH else repr(value)
    text = display_safe_text(value)
    return text if len(text) <= MAX_CELL_WIDTH else text[: MAX_CELL_WIDTH - 1] + "…"


def _table(component: TableComponent, rows: tuple[Mapping[str, JsonValue], ...]) -> Iterator[str]:
    ordered = list(rows)
    if component.sort is not None:
        key = component.sort.column
        present = [row for row in ordered if row.get(key) is not None]
        absent = [row for row in ordered if row.get(key) is None]
        present.sort(
            key=lambda row: row[key],  # type: ignore[arg-type, return-value]
            reverse=component.sort.direction == "descending",
        )
        ordered = present + absent
    headers = [_cell(column.label) for column in component.columns]
    cells = [
        [_cell(row.get(column.key)) for column in component.columns]
        for row in ordered[:MAX_TABLE_ROWS]
    ]
    widths = [max(len(text) for text in column) for column in zip(headers, *cells, strict=False)]
    yield "  ".join(text.ljust(width) for text, width in zip(headers, widths, strict=True)).rstrip()
    yield "  ".join("-" * width for width in widths)
    for row in cells:
        yield "  ".join(text.ljust(width) for text, width in zip(row, widths, strict=True)).rstrip()
    if len(ordered) > MAX_TABLE_ROWS:
        yield f"… {len(ordered) - MAX_TABLE_ROWS} more rows"
    elif not ordered:
        yield "No rows"


class PressError(ValueError):
    """A terminal press that names no control of the view or an input it cannot set."""


def control_press(
    record: ViewRecord, number: int, assignments: Sequence[str]
) -> tuple[str, str, dict[str, JsonValue]]:
    """Return the control identifier, template scope and values of a terminal press.

    ``number`` is the control's number in ``view_lines``, and each assignment sets an
    input by its identifier, or by its data model path inside a template, as
    ``INPUT=VALUE``: text as written, ``yes`` or ``no`` for a checkbox, and option values
    separated by commas for a choice. The gateway checks every value again.
    """
    controls = [node for node in record.root.walk() if isinstance(node.component, ControlComponent)]
    if not 1 <= number <= len(controls):
        raise PressError(f"The view has no control {number}")
    control = controls[number - 1]
    inputs: dict[str, list[ViewNode]] = {}
    for node in record.root.walk():
        if node.input_path is not None:
            inputs.setdefault(node.component.identifier, []).append(node)
            inputs.setdefault(node.input_path, []).append(node)
    values: dict[str, JsonValue] = {}
    for assignment in assignments:
        name, separator, text = assignment.partition("=")
        found = inputs.get(name, [])
        if not separator:
            raise PressError(f"Set an input as INPUT=VALUE: {assignment}")
        if not found:
            raise PressError(f"The view has no input {name}")
        if len(found) != 1:
            raise PressError(f"Input {name} repeats in a template; name it by its data model path")
        node = found[0]
        assert node.input_path is not None
        component = node.component
        if isinstance(component, CheckBoxComponent):
            if text not in {"yes", "no"}:
                raise PressError(f"Set {name} to yes or no")
            values[node.input_path] = text == "yes"
        elif isinstance(component, ChoicePickerComponent):
            values[node.input_path] = [item for item in text.split(",") if item]
        else:
            values[node.input_path] = text
    assert isinstance(control.component, ControlComponent)
    return control.component.identifier, control.scope, values
