# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""Admission checks shared by agents using the OpenHands summary condenser."""

from collections.abc import Sequence

from openhands.sdk import LLM
from openhands.sdk.context.condenser.utils import get_total_token_count
from openhands.sdk.event import Event, LLMConvertibleEvent, SystemPromptEvent

from heartwood.core_adapter import BackendErrorCode

AGENT_TURN_TOKEN_RESERVE = 2_048


def condenser_token_limit(llm: LLM, configured_limit: int | None) -> int | None:
    """Match the SDK's smaller configured and resolved input limits."""
    return min(
        (
            limit
            for limit in (configured_limit, llm.effective_max_input_tokens)
            if limit is not None
        ),
        default=None,
    )


def fixed_prompt_error(
    events: Sequence[Event], llm: LLM, *, keep_first: int, limit: int
) -> BackendErrorCode | None:
    """Check that the retained prefix leaves room for the newest researcher turn."""
    kept = [event for event in events if isinstance(event, LLMConvertibleEvent)][:keep_first]
    if not any(isinstance(event, SystemPromptEvent) for event in kept):
        return BackendErrorCode.INVALID_STATE
    count = get_total_token_count(kept, llm)
    if count <= 0:
        return BackendErrorCode.INVALID_STATE
    if count + AGENT_TURN_TOKEN_RESERVE > limit // 2:
        return BackendErrorCode.MODEL_INPUT_WINDOW_TOO_SMALL
    return None
