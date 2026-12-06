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
from heartwood.core_adapter import BackendErrorEvent, DeterministicAgentBackend, SessionService
from heartwood.gateway import project_session
from heartwood.gateway._action_settings import ACTION_MODE_OPTIONS
from heartwood.gateway._local_model_contract import (
    MINIMUM_AGENT_RUNTIME_CONTEXT_WINDOW,
    managed_model_token_budgets,
)
from heartwood.gateway._model_settings import ModelProfile
from heartwood.gateway._openhands_sdk import (
    OpenHandsSdkBackend,
    _analyzed_risk,
    _security_configuration,
    _tool_call,
)
from heartwood.gateway._remote_workspace import _admit_client_tools, _client_tool_contract
from heartwood.gateway._view_tool import present_view_tool
from heartwood.notebook import NotebookViewModel, build_view_specs
from heartwood.notebook._views import build_view_spec
from heartwood.schemas.views import ViewRecord, view_catalog_document
from heartwood.session import CommandKind, EventKind, SessionCommand

# The adapter initializes upstream privacy-safe defaults before SDK imports.
# isort: split
from openhands.sdk import LLMStreamChunk, LocalConversation
from openhands.sdk.conversation import BaseConversation
from openhands.sdk.event import ActionEvent, Event
from openhands.sdk.llm import LLMResponse, Message, MessageToolCall, TextContent
from openhands.sdk.security import SecurityRisk
from openhands.sdk.testing import TestLLM
from openhands.sdk.tool.client_tool import (
    ClientTool,
    extract_client_tool_specs,
    register_client_tools,
)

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
    lines = spec.description.splitlines()
    for name in (*catalog["components"], "ReferenceTarget", "TableColumn"):
        assert any(line.startswith(f"{name} {{") for line in lines)
    assert "ReferenceTarget {kind: project|" in spec.description
    assert spec.parameters["required"] == ["view"]


def test_a_worker_admits_the_tool_and_its_calls_are_classified_as_views() -> None:
    spec = present_view_tool()
    worker_tools = register_client_tools([spec])
    # The specification a worker conversation carries passes the gateway's admission.
    _admit_client_tools(
        [item.model_dump(mode="json") for item in extract_client_tool_specs(worker_tools)],
        _client_tool_contract([spec]),
    )
    tool = ClientTool.from_spec(spec)
    arguments = {"view": _view(), "summary": "Show the summary", "security_risk": "LOW"}
    event = ActionEvent(
        id="action-1",
        thought=[],
        action=tool.action_type.model_validate({"view": _view()}),
        tool_name="present_view",
        tool_call_id="call-1",
        tool_call=MessageToolCall(
            id="call-1", name="present_view", arguments=json.dumps(arguments), origin="completion"
        ),
        llm_response_id="response-1",
        security_risk=SecurityRisk.LOW,
        summary="Show the summary",
    )
    analyzer, _policy = _security_configuration()
    call = _tool_call(event, analyzed_risk=_analyzed_risk(analyzer, event))
    assert (call.review_class, call.risk, call.kind) == ("view", "low", "other")
    # The same name on another tool's action is not a view.
    other = event.model_copy(update={"tool_call": event.tool_call.model_copy(update={"name": "x"})})
    assert _tool_call(other).review_class == "other"


@pytest.mark.parametrize(
    "native_tool_calling",
    [
        True,
        pytest.param(
            False,
            marks=pytest.mark.xfail(
                strict=True,
                reason="With tools as prompt text the view tool exceeds the fixed prompt "
                "budget of the minimum window; the remedy awaits a decision.",
            ),
        ),
    ],
    ids=["native", "text"],
)
def test_the_agent_tools_fit_the_smallest_supported_context_window(
    tmp_path: Path, native_tool_calling: bool
) -> None:
    """The fixed prompt, with the view tool, leaves room for the researcher's turn."""
    workspace = tmp_path / "project"
    workspace.mkdir()
    input_tokens, output_tokens = managed_model_token_budgets(MINIMUM_AGENT_RUNTIME_CONTEXT_WINDOW)
    backend = OpenHandsSdkBackend(
        profile=ModelProfile(
            profile_id="managed",
            model="openai/local-model",
            # Nothing listens here; the budget is checked before the first request.
            base_url="http://127.0.0.1:9/v1",
            policy_endpoint="http://127.0.0.1:9/v1/chat/completions",
            credential_kind="none",
            max_input_tokens=input_tokens,
            max_output_tokens=output_tokens,
        ),
        workspace=workspace,
        persistence_dir=tmp_path / "openhands",
        conversation_key="budget",
        env={},
        native_tool_calling=native_tool_calling,
    )
    try:
        tools = [tool.name for tool in backend._get_conversation().state.agent.tools]
        assert "present_view" in tools
        (started, *_rest) = backend.submit_turn(
            session_id=_SESSION,
            prompt="Summarize the synthetic cohort in data/cohort.csv and show the result.",
        )
        assert not isinstance(started, BackendErrorEvent), started
    finally:
        backend.close()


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
        analyzer, policy = _security_configuration()
        conversation = LocalConversation(
            # The production agent, with the tools every local session receives.
            agent=backend._build_agent(llm, skills=[], workspace=project),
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
        # Interfaces receive the record without null in place of omitted properties.
        document = projection.model_dump(mode="json", by_alias=True)["views"][0]["record"]
        assert document == view.record.model_dump(mode="json", by_alias=True, exclude_none=True)
        assert "service_id" not in document["origin"]
        assert ViewRecord.model_validate(document) == view.record

        terminal = format_runtime_lines(projection)
        lines = view_lines(view.record)
        start = terminal.index("View 1") + 1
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
