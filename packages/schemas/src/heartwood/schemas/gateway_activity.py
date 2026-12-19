# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""Content-free gateway activity and drain messages for a platform's idle shutdown."""

from __future__ import annotations

from typing import Annotated, Literal, Self

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

__all__ = [
    "DrainPurpose",
    "DrainReason",
    "GatewayActivity",
    "GatewayDrainRequest",
    "GatewayDrainResult",
    "OutsideOperationCounts",
]

_Count = Annotated[int, Field(ge=0, strict=True)]
_Seconds = Annotated[int, Field(ge=0, strict=True)]
# Thirty days bound a limit from project policy.
_Limit = Annotated[int, Field(ge=0, le=2_592_000, strict=True)]
_IdleLimit = Annotated[int, Field(ge=1, le=2_592_000, strict=True)]

type DrainPurpose = Literal["idle", "update"]
type DrainReason = Literal[
    "command",
    "agent-turn",
    "review",
    "outside-operation",
    "model-transfer",
    "client-connection",
    "recent-activity",
]


class _ActivityRecord(BaseModel):
    model_config = ConfigDict(
        extra="forbid", frozen=True, json_schema_serialization_defaults_required=True
    )


class OutsideOperationCounts(_ActivityRecord):
    """Outside operations whose outcome the gateway does not know yet."""

    submitting: _Count = Field(description="Sent or being sent, without a recorded answer.")
    unknown: _Count = Field(description="Recorded as unknown until the platform is asked.")


class GatewayActivity(_ActivityRecord):
    """What runs in one gateway, served at ``GET /platform/activity``.

    The report holds counts, ages and times only: no session, conversation, file, token
    or project data.
    """

    schema_version: Literal["heartwood.gateway-activity.v1"] = "heartwood.gateway-activity.v1"
    observed_at: AwareDatetime
    admission: Literal["open", "drained"] = Field(
        description="`drained` while a drain holds session command admission closed."
    )
    last_command_at: AwareDatetime | None = Field(
        description="When the gateway last accepted a session command since it started."
    )
    commands: _Count = Field(description="Session commands in progress.")
    running_turns: _Count = Field(description="Sessions whose agent turn runs.")
    open_reviews: _Count = Field(description="Sessions with a review that waits for a decision.")
    oldest_review_age_seconds: _Seconds | None = Field(
        description="Age of the oldest open review; absent without one."
    )
    outside_operations: OutsideOperationCounts
    model_transfers: _Count = Field(
        description=(
            "Heartwood-managed model downloads, including their selection, local model "
            "imports, and model bundle imports and exports in progress."
        )
    )
    client_connections: _Count = Field(description="Open session event streams.")
    idle_seconds: _Seconds = Field(
        description=(
            "Time since the last activity, measured by the gateway; zero while any count "
            "above is not zero."
        )
    )

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        if (self.open_reviews == 0) != (self.oldest_review_age_seconds is None):
            raise ValueError("an oldest review age is reported exactly when a review is open")
        active = (
            self.commands
            or self.running_turns
            or self.open_reviews
            or self.outside_operations.submitting
            or self.outside_operations.unknown
            or self.model_transfers
            or self.client_connections
        )
        if active and self.idle_seconds:
            raise ValueError("idle time is zero while any activity is reported")
        return self


class GatewayDrainRequest(_ActivityRecord):
    """A platform's request to close session command admission, ``POST /platform/drain``."""

    schema_version: Literal["heartwood.gateway-drain-request.v1"]
    purpose: DrainPurpose = Field(
        description=(
            "`idle` drains a gateway that is idle under the project's limits. `update` drains "
            "a gateway before the platform is updated: only work that a stop would end keeps "
            "it busy, which leaves out open reviews, open event streams and recent activity."
        ),
    )
    idle_limit_seconds: _IdleLimit | None = Field(
        default=None,
        description=(
            "The project's idle limit, required for `idle`: the gateway drains only when it "
            "measured at least this much idle time itself."
        ),
    )
    review_limit_seconds: _Limit | None = Field(
        default=None,
        description=(
            "The project's review limit, for `idle`: open reviews older than this do not keep "
            "the gateway busy. Without it, every open review does."
        ),
    )

    @model_validator(mode="after")
    def _limits_of_the_purpose(self) -> Self:
        if self.purpose == "idle" and self.idle_limit_seconds is None:
            raise ValueError("an idle drain names the idle limit")
        if self.purpose == "update" and (
            self.idle_limit_seconds is not None or self.review_limit_seconds is not None
        ):
            raise ValueError("an update drain names no limit")
        return self


class GatewayDrainResult(_ActivityRecord):
    """The gateway's answer to a drain request."""

    schema_version: Literal["heartwood.gateway-drain.v1"] = "heartwood.gateway-drain.v1"
    status: Literal["drained", "busy"]
    reasons: tuple[DrainReason, ...] = Field(
        description="What keeps the gateway busy, empty after `drained`."
    )
    reopens_at: AwareDatetime | None = Field(
        description="When command admission reopens unless the gateway stops first."
    )

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        drained = self.status == "drained"
        if drained == bool(self.reasons) or drained != (self.reopens_at is not None):
            raise ValueError("a drained answer has a reopening time and a busy answer reasons")
        if len(set(self.reasons)) != len(self.reasons):
            raise ValueError("each reason is listed once")
        return self
