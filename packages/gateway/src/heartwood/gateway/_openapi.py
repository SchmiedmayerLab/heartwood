# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""Describe the existing gateway transport using its owning Python contracts.

This inventory describes routes; it neither dispatches requests nor authorizes them.
The REST and ASGI adapters remain the implementation of the transport.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from importlib.metadata import version
from typing import Any, Literal, NotRequired, TypedDict

from pydantic import TypeAdapter

from heartwood import schemas as api
from heartwood.gateway._access import CAPABILITY_HEADER, LaunchRequest, LaunchResponse
from heartwood.gateway._gateway import GatewaySessionSnapshot
from heartwood.gateway._session_projection import SessionProjection
from heartwood.schemas.experiments import ExperimentCollection, ExperimentExport
from heartwood.schemas.planning import PlanningEstimateRequest, PlanningProjection
from heartwood.schemas.python_environment import PythonEnvironmentSnapshot
from heartwood.schemas.usage import ProjectUsageSummary
from heartwood.schemas.workflows import WorkflowCatalog
from heartwood.session import SessionCommand


class GatewayError(TypedDict):
    """An application error, optionally carrying a stable diagnostic code."""

    error: str
    code: NotRequired[str]


@dataclass(frozen=True)
class _Operation:
    method: str
    path: str
    summary: str
    response: Any
    request: Any = None
    status: int = 200
    errors: tuple[int, ...] = ()


# Keep one row per implemented REST operation, in the order of the owning handler.
_REST_OPERATIONS = (
    _Operation("GET", "/sessions", "List project sessions", api.SessionListResponse),
    _Operation(
        "POST",
        "/sessions",
        "Create a session",
        api.SessionSummaryResponse,
        api.SessionCreateRequest,
        201,
        (422,),
    ),
    _Operation(
        "POST", "/sessions/default", "Get or create the default session", api.SessionSummaryResponse
    ),
    _Operation(
        "GET",
        "/project/readiness",
        "Inspect project readiness",
        api.ProjectReadinessResponse,
        errors=(422,),
    ),
    _Operation(
        "GET",
        "/project/capabilities",
        "Inspect platform capabilities",
        api.PlatformCapabilitiesResponse,
    ),
    _Operation(
        "GET",
        "/project/usage-summary",
        "Summarize project usage without content",
        ProjectUsageSummary,
        errors=(422,),
    ),
    _Operation(
        "GET",
        "/project/startup",
        "Inspect the next startup step",
        api.StartupPlanResponse,
        errors=(422,),
    ),
    _Operation(
        "POST",
        "/project/initialize",
        "Initialize project state",
        api.StartupPlanResponse,
        errors=(422,),
    ),
    _Operation(
        "GET",
        "/sessions/{session_id}",
        "Inspect a session",
        api.SessionSummaryResponse,
        errors=(404, 422),
    ),
    _Operation(
        "PATCH",
        "/sessions/{session_id}",
        "Rename a session",
        api.SessionSummaryResponse,
        api.SessionRenameRequest,
        errors=(404, 422),
    ),
    _Operation(
        "GET",
        "/settings/actions",
        "Inspect action review settings",
        api.ActionSettingsResponse,
        errors=(422,),
    ),
    _Operation(
        "PUT",
        "/settings/actions/review",
        "Select an action review mode",
        api.ActionSettingsResponse,
        api.ActionReviewRequest,
        errors=(422,),
    ),
    _Operation(
        "GET",
        "/settings/models",
        "Inspect model settings",
        api.ModelSettingsResponse,
        errors=(422,),
    ),
    _Operation(
        "GET",
        "/settings/credentials",
        "Inspect credential status",
        api.CredentialSettingsResponse,
        errors=(422,),
    ),
    _Operation(
        "DELETE",
        "/settings/credentials/{connection_id}",
        "Forget a saved credential",
        api.CredentialSettingsResponse,
        errors=(422,),
    ),
    _Operation(
        "GET",
        "/settings/skills",
        "Inspect Skill settings",
        api.SkillSettingsResponse,
        errors=(422,),
    ),
    _Operation(
        "GET",
        "/research/environment",
        "Inspect the verification environment",
        PythonEnvironmentSnapshot,
        errors=(503,),
    ),
    _Operation("GET", "/research/workflows", "List research workflows", WorkflowCatalog),
    _Operation("GET", "/research/experiments", "Read experiment records", ExperimentCollection),
    _Operation(
        "GET", "/research/experiments/export", "Export experiment records", ExperimentExport
    ),
    _Operation(
        "GET", "/project/planning", "Inspect research plans and budgets", PlanningProjection
    ),
    _Operation(
        "POST",
        "/project/planning/refresh",
        "Read the platform's planning capabilities and budgets",
        PlanningProjection,
        errors=(404, 409),
    ),
    _Operation(
        "POST",
        "/project/planning/predictions",
        "Record a workload prediction revision",
        PlanningProjection,
        api.WorkloadPrediction,
        errors=(404, 409, 422),
    ),
    _Operation(
        "POST",
        "/project/planning/estimates",
        "Request a platform estimate",
        PlanningProjection,
        PlanningEstimateRequest,
        errors=(404, 409, 422),
    ),
    _Operation(
        "GET",
        "/settings/identity",
        "Read the display name of the signed-in researcher",
        api.SignInDisplayResponse,
    ),
    _Operation(
        "GET",
        "/settings/specialists",
        "Inspect specialist settings",
        api.SpecialistSettingsResponse,
    ),
    _Operation(
        "POST",
        "/settings/skills/inspect",
        "Inspect a signed Skill",
        api.SkillSummaryResponse,
        api.SkillInspectRequest,
        errors=(422,),
    ),
    _Operation(
        "POST",
        "/settings/skills/install",
        "Install a reviewed signed Skill",
        api.SkillSettingsResponse,
        api.SkillInstallRequest,
        errors=(422,),
    ),
    _Operation(
        "POST",
        "/settings/skills/refresh",
        "Refresh signed Skill catalogs",
        api.SkillSettingsResponse,
        api.SkillRefreshRequest,
        errors=(422,),
    ),
    _Operation(
        "POST",
        "/settings/skills/local/inspect",
        "Inspect a local Skill",
        api.SkillSummaryResponse,
        api.SkillLocalInspectRequest,
        errors=(422,),
    ),
    _Operation(
        "POST",
        "/settings/skills/local/install",
        "Install a reviewed local Skill",
        api.SkillSettingsResponse,
        api.SkillLocalInstallRequest,
        errors=(422,),
    ),
    _Operation(
        "DELETE",
        "/settings/skills/{name}",
        "Remove a Skill",
        api.SkillSettingsResponse,
        errors=(422,),
    ),
    _Operation(
        "GET",
        "/settings/mcp-servers",
        "Inspect research MCP servers",
        api.McpServersResponse,
    ),
    _Operation(
        "POST",
        "/settings/mcp-servers",
        "Add a research MCP server",
        api.McpServersResponse,
        api.McpServerAddRequest,
        errors=(422,),
    ),
    _Operation(
        "DELETE",
        "/settings/mcp-servers/{server_id}",
        "Disconnect a research MCP server",
        api.McpServersResponse,
        errors=(404, 422),
    ),
    _Operation(
        "POST",
        "/settings/mcp-servers/{server_id}/test",
        "Test a research MCP server and list its tools",
        api.McpServerTestResponse,
        api.McpServerTestRequest,
        errors=(404, 422),
    ),
    _Operation(
        "PUT",
        "/settings/mcp-servers/{server_id}/tools",
        "Select reviewed research MCP tools",
        api.McpServersResponse,
        api.McpServerToolsRequest,
        errors=(404, 422),
    ),
    _Operation(
        "PUT",
        "/settings/mcp-servers/{server_id}/enabled",
        "Enable or disable a research MCP server",
        api.McpServersResponse,
        api.McpServerEnabledRequest,
        errors=(404, 422),
    ),
    _Operation(
        "GET",
        "/settings/models/artifacts",
        "Inspect model artifacts and progress",
        api.ModelArtifactsResponse,
    ),
    _Operation(
        "POST",
        "/settings/models/catalog",
        "Discover authorized models",
        api.ModelCatalogResponse,
        api.ModelCatalogRequest,
        errors=(422,),
    ),
    _Operation(
        "POST",
        "/settings/models/subscription/device",
        "Start a subscription device login",
        api.SubscriptionDeviceLoginResponse,
        api.SubscriptionDeviceLoginRequest,
        201,
        (422,),
    ),
    _Operation(
        "POST",
        "/settings/models/subscription/device/poll",
        "Poll a subscription device login",
        api.SubscriptionDeviceLoginResponse,
        api.SubscriptionDevicePollRequest,
        errors=(422,),
    ),
    _Operation(
        "POST",
        "/settings/models/repository",
        "Inspect a model repository",
        api.ModelRepositoryPlanResponse,
        api.ModelRepositoryRequest,
        errors=(422,),
    ),
    _Operation(
        "PUT",
        "/settings/models/source",
        "Select a model source",
        api.ModelSettingsResponse,
        api.ModelSourceRequest,
        errors=(422,),
    ),
    _Operation(
        "POST",
        "/settings/models/downloads",
        "Start a catalog model download",
        api.ModelDownloadResponse,
        api.ModelDownloadRequest,
        202,
        (422,),
    ),
    _Operation(
        "POST",
        "/settings/models/downloads/custom",
        "Start an inspected repository download",
        api.ModelDownloadResponse,
        api.CustomLocalModelDownloadRequest,
        202,
        (422,),
    ),
    _Operation(
        "POST",
        "/settings/models/imports",
        "Import local model weights",
        api.LocalModelImportResponse,
        api.LocalModelImportRequest,
        201,
        (422,),
    ),
    _Operation(
        "POST",
        "/settings/models/transfers/inspect",
        "Inspect a portable model bundle",
        api.ModelTransferPlanResponse,
        api.ModelTransferInspectRequest,
        errors=(422,),
    ),
    _Operation(
        "POST",
        "/settings/models/transfers/exports",
        "Start a model bundle export",
        api.ModelTransferResponse,
        api.ModelTransferExportRequest,
        202,
        (422,),
    ),
    _Operation(
        "POST",
        "/settings/models/transfers/imports",
        "Import a reviewed model bundle",
        api.ModelTransferResponse,
        api.ModelTransferImportRequest,
        202,
        (422,),
    ),
    _Operation(
        "DELETE",
        "/settings/models/transfers/{transfer_id}",
        "Cancel a model transfer",
        api.ModelTransferResponse,
        errors=(404,),
    ),
    _Operation(
        "GET",
        "/settings/models/validation",
        "Validate a model profile",
        api.ModelValidationResponse,
        errors=(422,),
    ),
    _Operation(
        "POST",
        "/settings/models/profiles",
        "Save a model profile",
        api.ModelSettingsResponse,
        api.ModelProfileRequest,
        errors=(422,),
    ),
    _Operation(
        "POST",
        "/settings/models/connect",
        "Connect a selected model",
        api.ModelSettingsResponse,
        api.ModelConnectRequest,
        errors=(422,),
    ),
    _Operation(
        "PUT",
        "/settings/models/active",
        "Select the active model profile",
        api.ModelSettingsResponse,
        api.ModelSelectionRequest,
        errors=(422,),
    ),
    _Operation(
        "PUT",
        "/settings/models/reasoning-effort",
        "Select the active model profile's reasoning effort",
        api.ModelSettingsResponse,
        api.ReasoningEffortRequest,
        errors=(422,),
    ),
    _Operation(
        "DELETE",
        "/settings/models/profiles/{profile_id}",
        "Remove a model profile",
        api.ModelSettingsResponse,
        errors=(422,),
    ),
    _Operation(
        "GET",
        "/sessions/{session_id}/workspace/tree",
        "Inspect the project file tree",
        api.WorkspaceTreeResponse,
        errors=(404, 422),
    ),
    _Operation(
        "GET",
        "/sessions/{session_id}/workspace/file",
        "Preview a project file",
        api.WorkspaceFileResponse,
        errors=(404, 422),
    ),
    _Operation(
        "GET",
        "/sessions/{session_id}/workspace/changes",
        "Inspect project changes",
        api.WorkspaceChangesResponse,
        errors=(404, 422),
    ),
    _Operation(
        "GET",
        "/sessions/{session_id}/workspace/diff",
        "Preview a file diff",
        api.WorkspaceDiffResponse,
        errors=(404, 422),
    ),
    _Operation(
        "GET",
        "/sessions/{session_id}/reasoning-effort",
        "Read a session's reasoning effort and its source",
        api.ReasoningEffortResponse,
        errors=(422,),
    ),
    _Operation(
        "PUT",
        "/sessions/{session_id}/reasoning-effort",
        "Select or clear a session's reasoning-effort override",
        api.ReasoningEffortResponse,
        api.ReasoningEffortRequest,
        errors=(404, 422),
    ),
    _Operation(
        "GET",
        "/sessions/{session_id}/audit-export",
        "Read a generated audit export",
        api.AuditExportResponse,
        errors=(404, 422),
    ),
    _Operation(
        "POST",
        "/sessions/{session_id}/commands",
        "Submit a session command",
        GatewaySessionSnapshot,
        SessionCommand,
        errors=(422,),
    ),
    _Operation(
        "GET",
        "/sessions/{session_id}/projection",
        "Read the current session projection",
        SessionProjection,
        errors=(422,),
    ),
    _Operation(
        "GET",
        "/sessions/{session_id}/events",
        "Replay session events and current projection",
        GatewaySessionSnapshot,
        errors=(422,),
    ),
)

_ERROR_DESCRIPTIONS = {
    400: "Malformed request, query, ingress metadata, JSON, or UTF-8 body.",
    401: "The launch capability or the verified identity is missing or invalid.",
    403: "The request does not satisfy the configured ingress boundary.",
    404: "The resource or configured ingress path is unavailable.",
    409: "Storage locking, project or session ownership, integrity recovery, or command conflict.",
    413: "The request body exceeds 1 MiB.",
    422: "The request or current configuration fails validation.",
    503: (
        "The gateway is shutting down or stopped, or the verification environment or the "
        "identity provider is unavailable."
    ),
}
_STREAM_DESCRIPTION = (
    "Each update contains durable events and the current projection. Transient text can change "
    "the projection without adding events. Reconnect with the last observed durable sequence "
    "in the after query parameter. SSE does not emit event IDs or consume Last-Event-ID. "
    "Shutdown closes existing streams and rejects new connections: SSE returns 503, "
    "and WebSockets close with code 1012. "
    "Reconnect to a new gateway instance to continue from the last observed sequence."
)


def gateway_openapi(*, api_version: str | None = None) -> dict[str, Any]:
    """Return an OpenAPI 3.1 description of implemented gateway HTTP operations.

    The document version identifies the application release, not an additional wire version.
    All paths are relative to the deployment's browser-visible gateway base URL.
    """
    security: list[dict[str, list[str]]] = [{"CapabilityHeader": []}, {"IdentityBearer": []}]
    types: dict[tuple[Any, Literal["validation", "serialization"]], TypeAdapter[Any]] = {}
    for operation in _REST_OPERATIONS:
        types[operation.response, "serialization"] = TypeAdapter(operation.response)
        if operation.request is not None:
            types[operation.request, "validation"] = TypeAdapter(operation.request)
    types[GatewayError, "serialization"] = TypeAdapter(GatewayError)
    types[LaunchRequest, "validation"] = TypeAdapter(LaunchRequest)
    types[LaunchResponse, "serialization"] = TypeAdapter(LaunchResponse)
    refs, definitions = TypeAdapter.json_schemas(
        [(record, mode, adapter) for (record, mode), adapter in types.items()],
        ref_template="#/components/schemas/{model}",
    )
    error_ref = refs[GatewayError, "serialization"]
    paths: dict[str, Any] = {}
    for operation in _REST_OPERATIONS:
        response = refs[operation.response, "serialization"]
        errors = sorted({400, 401, 403, 404, 409, 413, 503, *operation.errors})
        description: dict[str, Any] = {
            "operationId": _operation_id(operation.method, operation.path),
            "summary": operation.summary,
            "tags": [operation.path.split("/")[1]],
            "responses": {
                str(operation.status): {
                    "description": operation.summary + ".",
                    "content": {"application/json": {"schema": response}},
                },
                **_errors(errors, error_ref),
            },
        }
        parameters = _parameters(operation.path)
        if operation.path == "/sessions/{session_id}/events":
            parameters.append(
                {
                    "name": "settled",
                    "in": "query",
                    "required": False,
                    "schema": {"type": "boolean", "default": False},
                    "description": (
                        "Read the owning gateway's settled run. "
                        "Returns 409 without a local run or during publication."
                    ),
                }
            )
        if parameters:
            description["parameters"] = parameters
        if operation.request is not None:
            description["requestBody"] = {
                "required": operation.request is not api.SessionCreateRequest,
                "content": {
                    "application/json": {
                        "schema": refs[operation.request, "validation"],
                    }
                },
            }
        if operation.path.endswith("/commands"):
            description["description"] = (
                "The gateway replaces client-supplied actor_id with the principal of the "
                "request: human for the launch capability, or with identity-proxy ingress an "
                "actor derived from the verified issuer and subject. Command IDs support "
                "idempotent retries; conflicting reuse is rejected. The payload is a generic "
                "JSON object; command-specific rules are enforced by the gateway. Approval "
                "decisions bind the complete ordered action set, including tools and exact "
                "structured arguments. Changed action contents require a new decision."
            )
        paths.setdefault(operation.path, {})[operation.method.lower()] = description

    snapshot_ref = refs[GatewaySessionSnapshot, "serialization"]
    paths["/launch"] = {
        "post": {
            "operationId": "exchange_launch",
            "summary": "Exchange a one-time launch token for an origin-scoped capability",
            "security": [],
            "requestBody": {
                "required": True,
                "content": {"application/json": {"schema": refs[LaunchRequest, "validation"]}},
            },
            "responses": {
                "200": {
                    "description": "Capability returned without setting a cookie. Never log it.",
                    "content": {
                        "application/json": {"schema": refs[LaunchResponse, "serialization"]}
                    },
                },
                **_errors([400, 404], error_ref),
                "403": {
                    "description": "Invalid or already consumed launch token, or rejected ingress.",
                    "content": {"application/json": {"schema": error_ref}},
                },
            },
        }
    }

    stream_path = "/sessions/{session_id}/events/stream"
    paths[stream_path] = {
        "get": {
            "operationId": "get_sessions_session_id_events_stream",
            "summary": "Stream session snapshots as server-sent events",
            "description": _STREAM_DESCRIPTION,
            "parameters": _parameters(stream_path),
            "responses": {
                "200": {
                    "description": "A stream of heartwood-session-events events.",
                    "content": {"text/event-stream": {"schema": {"type": "string"}}},
                },
                **_errors([400, 401, 403, 404, 409, 422, 503], error_ref),
            },
            "x-sse-event": {"name": "heartwood-session-events", "dataSchema": snapshot_ref},
        }
    }
    return {
        "openapi": "3.1.0",
        "jsonSchemaDialect": "https://json-schema.org/draft/2020-12/schema",
        "info": {
            "title": "Heartwood Gateway API",
            "version": api_version if api_version is not None else version("heartwood-gateway"),
            "description": (
                "Implemented per-project gateway operations. Set the server URL to the exact "
                "browser-visible gateway base path. Protected API and stream requests require a "
                "capability and valid deployment ingress; /launch exchanges a one-time token. "
                "With identity-proxy ingress the gateway verifies one researcher with OpenID "
                "Connect and records an actor derived from its issuer and subject; in the "
                "other modes the platform authenticates users and the gateway records one "
                "human principal. "
                "Platform estimates and budgets have draft schemas but no runtime "
                "HTTP endpoints. An operator-bound deployment policy limits project preferences, "
                "and approvals bind exact action contents. A valid request "
                "schema, gateway capability, or researcher approval never grants platform "
                "authorization. Request bodies are bounded to 1 MiB UTF-8."
            ),
        },
        "servers": [{"url": "/", "description": "Replace with the configured gateway base URL."}],
        "security": security,
        "paths": paths,
        "components": {
            "schemas": definitions.get("$defs", {}),
            "securitySchemes": {
                "CapabilityHeader": {"type": "apiKey", "in": "header", "name": CAPABILITY_HEADER},
                "IdentityBearer": {
                    "type": "http",
                    "scheme": "bearer",
                    "bearerFormat": "JWT",
                    "description": (
                        "Identity-proxy ingress only: an access token of the configured issuer "
                        "whose audience contains the gateway's client and whose subject is the "
                        "bound researcher."
                    ),
                },
            },
        },
        "x-websocket": {
            "path": "/sessions/{session_id}/events",
            "description": _STREAM_DESCRIPTION + " The stream sends snapshots only; submit "
            "commands through HTTP. The exact configured Origin header is required. "
            "Authenticate with the capability header, with a bearer token header under "
            "identity-proxy ingress, or, after connection, a JSON frame with "
            "type=authenticate and capability. No events are sent before authorization; the "
            "authentication frame is limited to 8192 bytes and must arrive within five seconds.",
            "parameters": _parameters("/sessions/{session_id}/events"),
            "security": security,
            "messageSchema": snapshot_ref,
            "rejectedCloseCode": 1008,
            "shutdownCloseCode": 1012,
        },
    }


def _operation_id(method: str, path: str) -> str:
    return (
        method.lower()
        + "_"
        + re.sub(r"[{}]", "", path.strip("/")).replace("/", "_").replace("-", "_")
    )


def _errors(statuses: list[int], schema: dict[str, Any]) -> dict[str, Any]:
    return {
        str(status): {
            "description": _ERROR_DESCRIPTIONS[status],
            "content": {"application/json": {"schema": schema}},
        }
        for status in statuses
    }


def _parameters(path: str) -> list[dict[str, Any]]:
    parameters: list[dict[str, Any]] = []
    for name in re.findall(r"{([^}]+)}", path):
        schema: dict[str, Any] = {"type": "string"}
        if name == "session_id":
            schema = SessionCommand.model_json_schema()["properties"]["session_id"]
        parameters.append({"name": name, "in": "path", "required": True, "schema": schema})
    queries: list[tuple[str, dict[str, Any], bool]] = []
    if path == "/project/startup":
        queries = [
            (
                "interface",
                {"type": "string", "enum": ["terminal", "web", "notebook"], "default": "web"},
                False,
            ),
            (
                "port",
                {
                    "type": "integer",
                    "minimum": 0,
                    "maximum": 65535,
                    "default": 8767,
                    "description": "Port for the startup plan; zero selects the default.",
                },
                False,
            ),
        ]
    elif path == "/settings/models/validation":
        queries = [("profile_id", {"type": "string"}, False)]
    elif path.endswith(("/events", "/events/stream")):
        queries = [("after", {"type": "integer"}, False)]
    elif path.endswith("/workspace/tree"):
        queries = [
            ("path", {"type": "string", "default": "."}, False),
            (
                "depth",
                {
                    "type": "integer",
                    "minimum": 1,
                    "description": (
                        "Maximum tree depth; must not exceed the limits reported "
                        "by the workspace response."
                    ),
                },
                False,
            ),
        ]
    elif path.endswith(("/workspace/file", "/workspace/diff")):
        queries = [("path", {"type": "string"}, True)]
    parameters.extend(
        {"name": name, "in": "query", "required": required, "schema": schema}
        for name, schema, required in queries
    )
    return parameters


def activity_listener_openapi(*, api_version: str | None = None) -> dict[str, Any]:
    """Return an OpenAPI 3.1 description of the platform's activity listener."""
    from heartwood.schemas.gateway_activity import (
        GatewayActivity,
        GatewayDrainRequest,
        GatewayDrainResult,
    )

    adapters: tuple[tuple[Any, Literal["validation", "serialization"]], ...] = (
        (GatewayActivity, "serialization"),
        (GatewayDrainRequest, "validation"),
        (GatewayDrainResult, "serialization"),
        (GatewayError, "serialization"),
    )
    refs, definitions = TypeAdapter.json_schemas(
        [(record, mode, TypeAdapter(record)) for record, mode in adapters],
        ref_template="#/components/schemas/{model}",
    )
    error = {"content": {"application/json": {"schema": refs[GatewayError, "serialization"]}}}
    unavailable = {"description": "The gateway is shutting down or stopped.", **error}
    unknown = {
        "description": "A session journal cannot be read; activity is unknown and nothing closes.",
        **error,
    }
    return {
        "openapi": "3.1.0",
        "jsonSchemaDialect": "https://json-schema.org/draft/2020-12/schema",
        "info": {
            "title": "Heartwood Activity Listener",
            "version": api_version if api_version is not None else version("heartwood-gateway"),
            "description": (
                "A second gateway listener that the deployment manifest enables. It accepts "
                "only TLS 1.3 connections with a client certificate from the configured "
                "authority and exactly the configured subject, and closes any other "
                "connection before reading a request. Reports hold counts, ages and times, "
                "never session, conversation, file, token or project data."
            ),
        },
        "servers": [{"url": "/", "description": "Replace with the listener's address."}],
        "security": [{"PlatformClientCertificate": []}],
        "paths": {
            "/platform/activity": {
                "get": {
                    "operationId": "get_platform_activity",
                    "summary": "Report what runs in the gateway",
                    "responses": {
                        "200": {
                            "description": "The activity report.",
                            "content": {
                                "application/json": {
                                    "schema": refs[GatewayActivity, "serialization"]
                                }
                            },
                        },
                        "404": {"description": "The path is not a listener call.", **error},
                        "405": {"description": "The method is not the call's method.", **error},
                        "500": unknown,
                        "503": unavailable,
                    },
                }
            },
            "/platform/drain": {
                "post": {
                    "operationId": "post_platform_drain",
                    "summary": "Close command and model transfer admission if nothing runs",
                    "description": (
                        "An idle request drains a gateway that is idle under the project's "
                        "limits, and an update request one in which no work runs that a "
                        "stop would end. "
                        "The check and the close are one step. A session command or the "
                        "start of a model download, import or bundle transfer that arrives "
                        "meanwhile waits for the answer; after drained it is refused with "
                        "HW-INGRESS-006 until admission reopens at reopens_at."
                    ),
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {"schema": refs[GatewayDrainRequest, "validation"]}
                        },
                    },
                    "responses": {
                        "200": {
                            "description": "Drained, or busy with the reasons.",
                            "content": {
                                "application/json": {
                                    "schema": refs[GatewayDrainResult, "serialization"]
                                }
                            },
                        },
                        "400": {"description": "The request body is not valid JSON.", **error},
                        "404": {"description": "The path is not a listener call.", **error},
                        "405": {"description": "The method is not the call's method.", **error},
                        "413": {"description": "The request body exceeds 4 KiB.", **error},
                        "422": {"description": "The request fails validation.", **error},
                        "500": unknown,
                        "503": unavailable,
                    },
                }
            },
        },
        "components": {
            "schemas": definitions.get("$defs", {}),
            "securitySchemes": {
                "PlatformClientCertificate": {
                    "type": "mutualTLS",
                    "description": (
                        "A client certificate issued by client_ca_file of the manifest's "
                        "[activity_listener] table whose subject equals client_subject."
                    ),
                }
            },
        },
    }
