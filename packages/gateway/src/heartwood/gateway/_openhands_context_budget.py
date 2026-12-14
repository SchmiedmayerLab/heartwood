# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""Admission checks shared by agents using the OpenHands summary condenser."""

from collections.abc import Sequence

from openhands.sdk import LLM
from openhands.sdk.context.condenser.llm_summarizing_condenser import (
    ContextTokenCountError,
    MissingContextLimitError,
    RetainedContextBudgetError,
    retained_context_budget,
)
from openhands.sdk.event import Event, LLMConvertibleEvent, SystemPromptEvent

from heartwood.core_adapter import BackendErrorCode

AGENT_TURN_TOKEN_RESERVE = 2_048


def fixed_prompt_error(
    events: Sequence[Event],
    llm: LLM,
    *,
    keep_first: int,
    configured_limit: int | None,
) -> BackendErrorCode | None:
    """Check that the retained prefix leaves room for the newest researcher turn."""
    kept = [event for event in events if isinstance(event, LLMConvertibleEvent)][:keep_first]
    if not any(isinstance(event, SystemPromptEvent) for event in kept):
        return BackendErrorCode.INVALID_STATE
    try:
        retained_context_budget(
            kept, llm, configured_limit=configured_limit, reserve=AGENT_TURN_TOKEN_RESERVE
        )
    except MissingContextLimitError:
        return BackendErrorCode.MODEL_CONFIGURATION_INVALID
    except ContextTokenCountError:
        return BackendErrorCode.INVALID_STATE
    except RetainedContextBudgetError:
        return BackendErrorCode.MODEL_INPUT_WINDOW_TOO_SMALL
    return None
