# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""The ``present_view`` tool through the real OpenHands SDK, the projection and replay."""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from heartwood.cli._interactive import format_runtime_lines
from heartwood.cli._views import view_lines
from heartwood.core_adapter import DeterministicAgentBackend, SessionService
from heartwood.gateway import project_session
from heartwood.gateway._action_settings import ACTION_MODE_OPTIONS
from heartwood.gateway._model_settings import ModelProfile
from heartwood.gateway._openhands_sdk import (
    OpenHandsSdkBackend,
    _agent_context,
    _security_configuration,
)
from heartwood.gateway._view_tool import present_view_tool
from heartwood.notebook import NotebookViewModel, build_view_specs
from heartwood.notebook._views import build_view_spec
from heartwood.schemas.views import ViewRecord, view_catalog_document
from heartwood.session import CommandKind, EventKind, SessionCommand

# The adapter initializes upstream privacy-safe defaults before SDK imports.
# isort: split
from openhands.sdk import LLMStreamChunk, LocalConversation
from openhands.sdk.conversation import BaseConversation
from openhands.sdk.event import Event
from openhands.sdk.llm import LLMResponse, Message, MessageToolCall, TextContent
from openhands.sdk.settings import OpenHandsAgentSettings
from openhands.sdk.testing import TestLLM
from openhands.sdk.tool.client_tool import register_client_tools

_SESSION = "session-1"
_FIXTURES = Path(__file__).parents[3] / "fixtures" / "synthetic" / "views" / "accepted"


def _view() -> dict[str, Any]:
    return dict(json.loads((_FIXTURES / "agent-analysis-summary.json").read_text())["message"])


def _present(call_id: str, view: object) -> Message:
    return Message(
        role="assistant",
        content=[TextContent(text="")],
        tool_calls=[
            MessageToolCall(
                id=call_id,
                name="present_view",
                arguments=json.dumps(
                    {"view": view, "summary": "Show the summary", "security_risk": "LOW"}
                ),
                origin="completion",
            )
        ],
    )


def test_the_tool_description_carries_the_catalog_instructions_and_schemas() -> None:
    spec = present_view_tool()
    catalog = view_catalog_document()

    assert spec.name == "present_view"
    assert catalog["instructions"] in spec.description
    for name, schema in catalog["components"].items():
        assert json.dumps({name: schema}, sort_keys=True, separators=(",", ":"))[1:-1] in (
            spec.description
        )
    assert spec.parameters["required"] == ["view"]


def test_the_review_modes_name_the_present_view_rule() -> None:
    modes = {option.mode: option for option in ACTION_MODE_OPTIONS}
    assert modes["review-all"].automatic == ()
    for mode in ("review-changes", "review-outside-effects"):
        assert "present.view" in modes[mode].automatic
        assert "present.view" in modes[mode].description


def test_real_sdk_session_presents_a_view_in_every_interface_and_after_replay(
    tmp_path: Path,
) -> None:
    """A refused view returns its error to the agent; the corrected view appears everywhere."""
    project = tmp_path / "project"
    project.mkdir()
    received: list[str] = []

    class RecordingModel(TestLLM):
        def completion(
            self, messages: list[Message], *args: object, **kwargs: object
        ) -> LLMResponse:
            received.append(json.dumps([message.model_dump(mode="json") for message in messages]))
            return super().completion(messages, *args, **kwargs)  # type: ignore[arg-type]

    refused = _view()
    refused["createSurface"]["components"][1]["text"] = "Read https://example.org first"
    llm = RecordingModel.from_messages(
        [
            _present("refused", refused),
            _present("presented", _view()),
            Message(role="assistant", content=[TextContent(text="Done.")]),
        ],
        max_input_tokens=65_536,
    )

    def factory(
        callback: Callable[[Event], None], _tokens: Callable[[LLMStreamChunk], None]
    ) -> BaseConversation:
        settings = OpenHandsAgentSettings(
            llm=llm,
            tools=register_client_tools([present_view_tool()]),
            agent_context=_agent_context([]),
            enable_classify_and_switch_llm_tool=False,
            tool_concurrency_limit=1,
        )
        analyzer, policy = _security_configuration()
        conversation = LocalConversation(
            agent=settings.create_agent(),
            workspace=project,
            persistence_dir=tmp_path / "openhands",
            callbacks=[callback],
            visualizer=None,
            delete_on_close=False,
        )
        conversation.set_security_analyzer(analyzer)
        conversation.set_confirmation_policy(policy)
        backend._security_analyzer = analyzer
        return conversation

    backend = OpenHandsSdkBackend(
        profile=ModelProfile(
            profile_id="synthetic",
            model="openai/synthetic",
            base_url="http://127.0.0.1:8765/v1",
            policy_endpoint="http://127.0.0.1:8765/v1/chat/completions",
            credential_kind="none",
        ),
        workspace=project,
        persistence_dir=tmp_path / "openhands",
        conversation_key="present-view-conformance",
        env={},
        conversation_factory=factory,
    )
    service = SessionService.local_default(
        tmp_path / "sessions",
        session_id=_SESSION,
        backend=backend,
        env={},
        action_review_mode=lambda: "review-changes",
        credentials_isolated=lambda: True,
    )

    def chat(command_id: str, prompt: str) -> None:
        service.handle(
            SessionCommand(
                command_id=command_id,
                session_id=_SESSION,
                kind=CommandKind.CHAT,
                created_at="2026-12-01T00:00:00Z",
                payload={"prompt": prompt},
            )
        )

    def settled(condition: Callable[[], bool]) -> None:
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            if condition() and backend.wait_for_idle(0):
                return
            time.sleep(0.05)
        pytest.fail("the session never settled")

    def decisions() -> list[dict[str, Any]]:
        return [
            event.payload
            for event in service.replay_events()
            if event.kind == EventKind.APPROVAL_RECORDED
        ]

    try:
        chat("chat-1", "Show the cohort summary.")
        settled(lambda: len(decisions()) == 1)
        (refusal,) = decisions()
        assert (refusal["actor_id"], refusal["decision"]) == ("gateway", "denied")
        assert refusal["refusal"]["tool_call_id"] != ""
        assert refusal["refusal"]["code"] == "VALIDATION_FAILED"
        assert refusal["refusal"]["path"] == "/createSurface/components/1/text"
        assert not any(event.kind == EventKind.VIEW_PRESENTED for event in service.replay_events())

        chat("chat-2", "Correct the view.")
        settled(lambda: len(received) == 3)
        # The agent received the refusal with its code and location as the call's result.
        assert "Heartwood refused the present_view call: VALIDATION_FAILED at " in received[1]
        assert "/createSurface/components/1/text" in received[1]

        approvals = decisions()
        assert approvals[1]["actor_id"] == "gateway"
        assert approvals[1]["review"] == {"mode": "review-changes", "rule": "present.view"}
        events = service.replay_events()
        assert not any(event.kind == EventKind.EXTERNAL_ACTION_RECORDED for event in events)
        projection = project_session(events, session_id=_SESSION)
        (view,) = projection.views
        assert view.record == ViewRecord.model_validate(
            {"origin": {"kind": "agent"}, "message": _view()}
        )

        terminal = format_runtime_lines(projection)
        lines = view_lines(view.record)
        start = terminal.index("Views:") + 1
        assert terminal[start : start + len(lines)] == lines
        notebook = build_view_specs(NotebookViewModel(projection))
        assert notebook == (build_view_spec(view.record),)
        service.audit_log.verify()
    finally:
        service.close()

    replayed = SessionService.local_default(
        tmp_path / "sessions",
        session_id=_SESSION,
        backend=DeterministicAgentBackend(),
        env={},
    )
    try:
        again = project_session(replayed.replay_events(), session_id=_SESSION)
    finally:
        replayed.close()
    assert again.views == projection.views
    assert format_runtime_lines(again)[start : start + len(lines)] == lines
    assert build_view_specs(NotebookViewModel(again)) == notebook
