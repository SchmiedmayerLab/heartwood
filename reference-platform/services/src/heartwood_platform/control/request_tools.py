# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""Platform requests as MCP tools of an operation profile, for Heartwood gateways.

A session's gateway reaches them on the control service's MCP endpoint with the
researcher's exchanged token, which names the session's project. The gateway adds the
operation binding, ``project_id`` and ``operation_id``, to each submission and
withdrawal. The tools adapt the request service: the capability tool lists the request
kinds the caller may send, the proposal tool describes a submission and carries its
``heartwood.platform-change.v1``, the submission queues the request for a person, the
observation reports it in the statuses of the operation observation, and the withdrawal
names the request it withdraws. A refused submission is reported as denied, so the
gateway shows the reason; an identifier conflict is a tool error.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import datetime
from typing import Any, Literal

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.server.dependencies import get_access_token
from mcp.types import ToolAnnotations
from pydantic import ValidationError

from heartwood.schemas import (
    PlatformOperationCapabilities,
    PlatformOperationCapability,
    PlatformOperationObservation,
    PlatformOperationProposal,
    PlatformRequestKind,
)
from heartwood_platform.common.tokens import Researcher
from heartwood_platform.control.operations import OperationRefusedError
from heartwood_platform.control.requests import (
    IdentifierError,
    Observed,
    OperationId,
    OperationScopeError,
    ProposalBody,
    Requests,
    SessionChange,
    SubmissionBody,
    WithdrawalBody,
    observation,
)

SERVICE_ID = "heartwood-control"
SUBMIT_TOOL = "submit_platform_change"
WITHDRAW_TOOL = "withdraw_platform_change"
_PERMISSION = "membership of the project; another person decides each request"
_READ_ONLY = ToolAnnotations(
    read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False
)
# A repeated operation identifier returns the same request.
_SUBMIT = ToolAnnotations(
    read_only_hint=False, destructive_hint=False, idempotent_hint=True, open_world_hint=False
)
# A withdrawal ends a waiting request, and repeating it observes the same outcome.
_WITHDRAW = ToolAnnotations(
    read_only_hint=False, destructive_hint=True, idempotent_hint=True, open_world_hint=False
)


def add_request_tools(
    server: FastMCP,
    requests: Requests,
    context_id: Callable[[str, str], str],
    clock: Callable[[], datetime],
) -> None:
    """Register the request tools; ``context_id`` names a member's launch context."""

    def caller(project_id: str) -> tuple[Researcher, str]:
        token = get_access_token()
        if token is None:
            raise ToolError("authentication required")
        researcher = Researcher(token.claims["sub"], token.claims["project"])
        if project_id != researcher.project:
            raise ToolError("project_id is not the project of the token")
        return researcher, context_id(researcher.subject, researcher.project)

    def report(observed: Observed, context: str) -> PlatformOperationObservation:
        return observation(
            observed, service_id=SERVICE_ID, project_context_id=context, observed_at=clock()
        )

    @server.tool(annotations=_READ_ONLY)
    def describe_platform_operations(project_id: str) -> PlatformOperationCapabilities:
        """Declare the request tools and the request kinds this session may send.

        Each request is decided by a person other than the requester. Administrator
        operations, session operations, role changes, invitations with the owner role and
        new projects are not requests from a session.
        """
        researcher, _ = caller(project_id)
        operations: tuple[tuple[str, Literal["submit", "status", "cancel", "proposal"]], ...] = (
            (SUBMIT_TOOL, "submit"),
            ("get_platform_change", "status"),
            (WITHDRAW_TOOL, "cancel"),
            ("propose_platform_change", "proposal"),
        )
        return PlatformOperationCapabilities(
            service_id=SERVICE_ID,
            operations=tuple(
                PlatformOperationCapability(
                    tool=tool, operation=role, required_permission=_PERMISSION, permitted=True
                )
                for tool, role in operations
            ),
            request_kinds=tuple(
                PlatformRequestKind(kind=kind, deciding_role=deciding)
                for kind, deciding in requests.offered(researcher, project_id)
            ),
            limitations=(
                "A submitted request waits until a person decides it, its requester"
                " withdraws it, or it expires.",
            ),
        )

    @server.tool(annotations=_READ_ONLY)
    def propose_platform_change(
        project_id: str, tool: str, arguments: dict[str, Any]
    ) -> PlatformOperationProposal:
        """Describe the request that submit_platform_change would queue; nothing is sent."""
        # Read-only for the registry: it records the proposal, at most a bounded number per
        # requester, because the submission that the gateway sends carries only the change.
        researcher, context = caller(project_id)
        if tool != SUBMIT_TOOL:
            raise ToolError("no proposal for this tool")
        try:
            body = ProposalBody.model_validate_json(
                json.dumps({"project_id": project_id, "change": arguments.get("change")})
            )
            proposed = requests.propose(researcher, body, context_id=context)
        except ValidationError:
            raise ToolError("invalid change") from None
        except OperationRefusedError as refused:
            raise ToolError(refused.reason) from None
        return PlatformOperationProposal(
            service_id=SERVICE_ID,
            tool=tool,
            description=" ".join(proposed.effects)[:512],
            data_scope="No project data",
            destination=f"Registry of project {project_id}",
            limitations=(
                f"An {proposed.deciding_role} other than the requester decides the request.",
                "The proposal is valid until " + proposed.valid_until.isoformat() + ".",
            ),
            platform_change=proposed,
        )

    @server.tool(annotations=_SUBMIT)
    def submit_platform_change(
        project_id: str, operation_id: OperationId, change: SessionChange
    ) -> PlatformOperationObservation:
        """Queue a proposed request for the person who decides it, once per operation identifier.

        The observation reports it as queued while it waits.
        """
        researcher, context = caller(project_id)
        body = SubmissionBody.model_validate(
            {
                "project_id": project_id,
                "operation_id": operation_id,
                "change": change.model_dump(mode="json"),
            }
        )
        try:
            submitted = requests.submit(researcher, body, context_id=context)
        except (IdentifierError, OperationScopeError) as error:
            raise ToolError(error.reason) from None
        except OperationRefusedError as refused:
            # The refusal is recorded under the identifier, so the observation tool reports
            # it the same way.
            return report(Observed(operation_id, "denied", refused.reason), context)
        return report(Observed.from_request(submitted), context)

    @server.tool(annotations=_READ_ONLY)
    def get_platform_change(
        project_id: str, operation_id: OperationId
    ) -> PlatformOperationObservation:
        """Report an operation; an identifier never received is reported failed for good."""
        researcher, context = caller(project_id)
        try:
            observed = requests.observe(researcher, operation_id, project_id, context_id=context)
        except OperationRefusedError as refused:
            raise ToolError(refused.reason) from None
        return report(observed, context)

    @server.tool(annotations=_WITHDRAW)
    def withdraw_platform_change(
        project_id: str, operation_id: OperationId, target_operation_id: OperationId
    ) -> PlatformOperationObservation:
        """Withdraw a waiting request of this session's requester; report what was observed."""
        researcher, context = caller(project_id)
        body = WithdrawalBody(
            project_id=project_id,
            operation_id=operation_id,
            target_operation_id=target_operation_id,
        )
        try:
            observed = requests.withdraw(researcher, body, context_id=context)
        except OperationRefusedError as refused:
            raise ToolError(refused.reason) from None
        return report(observed, context)
