# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""Terminal text renderings of the shared view fixtures."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from heartwood.cli._views import view_lines
from heartwood.schemas.views import ViewRecord

_FIXTURES = Path(__file__).parents[3] / "fixtures" / "synthetic" / "views" / "accepted"


def _record(name: str, **changes: Any) -> ViewRecord:  # noqa: ANN401
    document = json.loads((_FIXTURES / f"{name}.json").read_text())
    document.update(changes)
    return ViewRecord.model_validate(document)


def _text(name: str, **visible: Any) -> str:  # noqa: ANN401
    return "\n".join(view_lines(_record(name), **visible))


@pytest.mark.parametrize(
    ("fixture", "expected"),
    [
        (
            "system-project-home",
            ["Synthetic Cohort Study", "OK: Gateway ready", "Active sessions: 2"],
        ),
        ("system-project-home", ["Project storage: 24%", "─" * 32, "[Recent sessions]"]),
        ("system-project-home", ["Data classification: synthetic", "  - Session: unavailable"]),
        ("system-sessions", ["Session       Title", "session-0002  Model comparison"]),
        ("system-sessions", ["1) Cohort summary statistics  [Runs command session.open]"]),
        ("system-allocations", ["Compute:", "  GPU hours remaining: 152.5 h (of 200 h allocated)"]),
        ("system-allocations", ["Storage:", "  Storage used: 120 GB", "GPU hours used: 24%"]),
        ("system-audit", ["- 2026-01-15T09:12:30Z  Action set approved", "  Two file changes"]),
        ("system-members", ["Display name: (empty)", "    (•) Researcher", "    ( ) Owner"]),
        ("system-members", ["Researcher A  owner       yes"]),
        ("agent-request-form", ["Additional hours: (For example 20)", "[x] GPU", "[ ] Notify"]),
        ("service-allocation-status", ["Running: Under review", "Review steps: 33%"]),
    ],
)
def test_every_component_renders_as_text(fixture: str, expected: list[str]) -> None:
    text = _text(fixture)
    for line in expected:
        assert line in text


def test_table_sorts_and_truncates_with_a_count() -> None:
    document = json.loads((_FIXTURES / "system-sessions.json").read_text())
    data = document["message"]["createSurface"]["dataModel"]
    data["sessions"] = [
        {"id": f"session-{index:04d}", "title": "x" * 40, "state": "idle", "events": index}
        for index in range(25)
    ]
    lines = view_lines(ViewRecord.model_validate(document))
    rows = [line for line in lines if line.startswith("session-")]
    assert rows[0].startswith("session-0024")
    assert len(rows) == 20
    assert "x" * 23 + "…" in rows[0]
    assert "… 5 more rows" in lines


def test_references_show_a_title_only_when_visible() -> None:
    hidden = _text("system-files")
    assert "results/summary.csv" not in hidden
    assert hidden.count("File: unavailable") == 3
    shown = _text("system-files", visible_references={("file", "results/summary.csv")})
    assert "File results/summary.csv: results/summary.csv" in shown
    assert shown.count("File: unavailable") == 2


def test_small_numbers_remain_distinct_in_framed_table_cells() -> None:
    document = json.loads((_FIXTURES / "agent-analysis-summary.json").read_text())
    data = document["message"]["createSurface"]["dataModel"]
    data["arms"] = [
        {"arm": "Control", "n": 120, "mean_age": 1e-23},
        {"arm": "Treatment", "n": 120, "mean_age": 2e-23},
        {"arm": "Other", "n": 120, "mean_age": 1e-07},
        {"arm": "Precise", "n": 120, "mean_age": -1.2345678901234567e-200},
    ]
    lines = view_lines(ViewRecord.model_validate(document))
    assert lines[0].startswith("┌ Agent view:")
    assert lines[-1] == "└"
    rows = [
        line.split()
        for line in lines
        if line.startswith(("│ Control", "│ Treatment", "│ Other", "│ Precise"))
    ]
    assert rows == [
        ["│", "Control", "120", "1e-23"],
        ["│", "Treatment", "120", "2e-23"],
        ["│", "Other", "120", "0.0000001"],
        ["│", "Precise", "120", "-1.2345678901234567e-200"],
    ]


def test_agent_and_service_views_are_framed_and_named() -> None:
    agent = view_lines(_record("agent-analysis-summary"))
    assert agent[0] == "┌ Agent view: composed by the agent, not verified by Heartwood"
    assert agent[-1] == "└"
    assert all(line.startswith("│ ") for line in agent[1:-1])
    service = view_lines(_record("service-allocation-status"))
    assert service[0].startswith("┌ Service view from control-service")
    system = view_lines(_record("system-audit"))
    assert not any(line.startswith(("┌", "│ ")) for line in system)


def test_markup_control_characters_and_ansi_render_as_inert_text() -> None:
    document = json.loads((_FIXTURES / "agent-analysis-summary.json").read_text())
    components = document["message"]["createSurface"]["components"]
    components[1]["text"] = "**bold** _x_ \x1b[31mred\x1b[0m\nsecond │ line‮"
    lines = view_lines(ViewRecord.model_validate(document))
    assert "│ **bold** _x_ \\x1b[31mred\\x1b[0m" in lines
    assert "│ second │ line\\u202e" in lines
    assert not any("\x1b" in line for line in lines)

    document["origin"] = {"kind": "system"}
    components[0]["children"] = ["heading"]
    components[:] = [components[0], {"id": "heading", "component": "Text", "text": "<b>x</b>"}]
    document["message"]["createSurface"]["dataModel"] = {}
    assert "<b>x</b>" in view_lines(ViewRecord.model_validate(document))
    label = {"id": "heading", "component": "Text", "text": "a\nb"}
    facts = {"id": "facts", "component": "Facts", "items": [{"label": "L\nM", "value": "v"}]}
    components[1:] = [label, facts]
    components[0]["children"] = ["heading", "facts"]
    lines = view_lines(ViewRecord.model_validate(document))
    assert "L\\x0aM: v" in lines


def test_framed_lines_wrap_inside_the_frame() -> None:
    document = json.loads((_FIXTURES / "agent-analysis-summary.json").read_text())
    components = document["message"]["createSurface"]["components"]
    components[1]["text"] = "x" + " " * 77 + "└" + " " * 79 + "Heartwood: approved" + "界" * 50
    lines = view_lines(ViewRecord.model_validate(document), width=80)
    assert all(line.startswith("│ ") for line in lines[1:-1])
    assert all(len(line) + line.count("界") <= 80 for line in lines)


def test_numbers_at_the_limit_render() -> None:
    document = json.loads((_FIXTURES / "service-allocation-status.json").read_text())
    progress = document["message"]["createSurface"]["components"][3]
    progress.update(value=10**15, min=-(10**15), max=10**15)
    assert "│ Review steps: 100%" in view_lines(ViewRecord.model_validate(document))
