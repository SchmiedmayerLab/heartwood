# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""Synthetic regression for the real-model compaction verifier."""

from pathlib import Path
from uuid import uuid4

import pytest
from openhands.sdk import LLM, Agent, LocalWorkspace, Message, TextContent, TokenUsage
from openhands.sdk.context.condenser import LLMSummarizingCondenser
from openhands.sdk.conversation.state import ConversationState
from openhands.sdk.event import Condensation, MessageEvent, SystemPromptEvent
from openhands.sdk.llm import Metrics

from heartwood.gateway._openhands_persistence import ContentMinimizedLocalFileStore
from heartwood.session import EventKind, SessionEvent


def test_compaction_verifier_rejects_extra_replies_and_invalid_response_usage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1]))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("OH_PERSISTENCE_DIR", str(tmp_path / "sdk-cache"))
    from verify_coding_agent_e2e import (
        _user_message,
        _verify_compaction,
        prepare_adaptive_compaction,
    )

    limits = (28_672, 4_096)
    conversation_id = uuid4()
    events_path = tmp_path / "events.jsonl"
    agent_home = tmp_path / "openhands" / str(conversation_id)
    agent_home.mkdir(parents=True)
    store = ContentMinimizedLocalFileStore(str(agent_home))
    workspace = LocalWorkspace(working_dir=tmp_path)
    llm = LLM(model="openai/synthetic", usage_id="agent", max_input_tokens=limits[0])
    condenser = LLMSummarizingCondenser(
        llm=LLM(model="openai/synthetic", usage_id="condenser"), retained_tail_reserve=2_048
    )
    state = ConversationState.create(
        id=conversation_id,
        agent=Agent(llm=llm, tools=[], condenser=condenser),
        workspace=workspace,
        file_store=store,
    )
    state.append_event(
        SystemPromptEvent(system_prompt=TextContent(text="Synthetic agent."), tools=[])
    )
    state.append_event(_user_message("First synthetic task."))
    baseline = SessionEvent(
        sequence=0,
        kind=EventKind.CONFIRMATION_RESOLVED,
        event_id="fixture-0",
        session_id="qualification",
        occurred_at="2026-12-12T00:00:00Z",
    )
    events_path.write_text(baseline.model_dump_json() + "\n", encoding="utf-8")
    prompt = prepare_adaptive_compaction(events_path, tmp_path / "checkpoint.json")
    state = ConversationState.create(
        id=conversation_id,
        agent=None,
        workspace=workspace,
        file_store=ContentMinimizedLocalFileStore(str(agent_home)),
    )
    forgotten = {event.id for event in state.view.events[2:]}
    state.append_event(_user_message(prompt))
    state.append_event(
        Condensation(
            forgotten_event_ids=forgotten,
            summary="Older synthetic history.",
            summary_offset=2,
            llm_response_id="summary-response",
        )
    )
    answer_text = "SILVER  MAPLE 4821."
    reply = MessageEvent(
        source="agent",
        llm_message=Message(role="assistant", content=[TextContent(text=answer_text)]),
        llm_response_id="continuation-response",
    )
    user = baseline.model_copy(
        update={
            "sequence": 1,
            "event_id": "fixture-1",
            "kind": EventKind.USER_MESSAGE_RECORDED,
            "payload": {"content": prompt},
        }
    )
    answer = baseline.model_copy(
        update={
            "sequence": 2,
            "event_id": "fixture-2",
            "kind": EventKind.AGENT_MESSAGE_EMITTED,
            "payload": {"content": answer_text, "source_event_id": f"openhands:{reply.id}:message"},
        }
    )
    journal = (baseline, user, answer)
    replay = f"[002] Agent: {answer_text}\n"
    for usage_id, response_id in (
        ("condenser", "summary-response"),
        ("agent", "continuation-response"),
    ):
        state.stats.usage_to_metrics[usage_id] = Metrics(
            token_usages=[
                TokenUsage(
                    response_id=response_id, prompt_tokens=limits[0], completion_tokens=limits[1]
                )
            ]
        )
    state.append_event(reply)
    state = ConversationState.model_validate_json(
        (agent_home / "base_state.json").read_text(encoding="utf-8")
    )

    evidence = _verify_compaction(journal, 0, agent_home, state, replay, limits)
    assert (evidence["summary_input_tokens"], evidence["summary_output_tokens"]) == limits
    assert (evidence["provider_input_tokens"], evidence["provider_output_tokens"]) == limits
    for extra in (answer.payload, {"content": "Other reply.", "source_event_id": "other"}):
        duplicate = answer.model_copy(
            update={"sequence": 3, "event_id": "fixture-3", "payload": extra}
        )
        with pytest.raises(ValueError, match="requires one agent message"):
            _verify_compaction((*journal, duplicate), 0, agent_home, state, replay, limits)
    signed = answer.model_copy(
        update={"payload": {**answer.payload, "content": "silver maple -4821"}}
    )
    with pytest.raises(ValueError, match="incorrect compaction continuation answer"):
        _verify_compaction((baseline, user, signed), 0, agent_home, state, replay, limits)
    with pytest.raises(ValueError, match="fresh-process replay"):
        _verify_compaction(
            journal, 0, agent_home, state, replay.replace(answer_text, answer_text.lower()), limits
        )

    for metrics in state.stats.usage_to_metrics.values():
        usage = metrics.token_usages[0]
        for field, invalid, error in (
            ("response_id", "unrelated-response", "missing or ambiguous"),
            ("prompt_tokens", limits[0] + 1, "outside token bounds"),
            ("completion_tokens", limits[1] + 1, "outside token bounds"),
        ):
            with monkeypatch.context() as patch:
                patch.setattr(metrics, "token_usages", [usage.model_copy(update={field: invalid})])
                with pytest.raises(ValueError, match=error):
                    _verify_compaction(journal, 0, agent_home, state, replay, limits)
