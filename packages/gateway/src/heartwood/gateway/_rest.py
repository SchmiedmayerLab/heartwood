# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""REST-style request handling for the session gateway."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import cast
from urllib.parse import parse_qs, urlsplit

from pydantic import BaseModel, ValidationError

from heartwood.core_adapter import (
    CommandConflictError,
    SessionOwnershipError,
    SessionRecoveryError,
)
from heartwood.gateway._action_settings import ActionSettingsError
from heartwood.gateway._credentials import CredentialStoreError
from heartwood.gateway._gateway import SessionGateway
from heartwood.gateway._lifecycle import GatewayClosedError, GatewayDrainedError
from heartwood.gateway._local_model_contract import DEFAULT_LOCAL_CONTEXT_WINDOW
from heartwood.gateway._local_models import ModelRepositoryError
from heartwood.gateway._mcp_policy import McpServerError
from heartwood.gateway._model_artifacts import ModelArtifactError
from heartwood.gateway._model_catalog import ModelCatalogError
from heartwood.gateway._model_settings import (
    ModelSettingsError,
    model_profile_from_mapping,
)
from heartwood.gateway._model_transfer import ModelTransferError
from heartwood.gateway._platform_planning import (
    PlanningNotOfferedError,
    PlanningRecordError,
    PlanningStateError,
)
from heartwood.gateway._project import ProjectStateError
from heartwood.gateway._project_activity import ProjectOwnershipError
from heartwood.gateway._project_config import ProjectConfigError
from heartwood.gateway._session_catalog import SessionCatalogError, SessionNotFoundError
from heartwood.gateway._skill_settings import SkillSettingsError
from heartwood.gateway._startup import InterfaceKind
from heartwood.gateway._workspace import WorkspaceInspectionError
from heartwood.persistence import NativeLockUnavailableError
from heartwood.schemas import (
    ActionReviewRequest,
    CustomLocalModelDownloadRequest,
    JsonValue,
    LocalModelImportRequest,
    McpServerAddRequest,
    McpServerEnabledRequest,
    McpServerTestRequest,
    McpServerToolsRequest,
    ModelCatalogRequest,
    ModelConnectRequest,
    ModelDownloadRequest,
    ModelProfileRequest,
    ModelRepositoryRequest,
    ModelSelectionRequest,
    ModelSourceRequest,
    ModelTransferExportRequest,
    ModelTransferImportRequest,
    ModelTransferInspectRequest,
    ReasoningEffortRequest,
    SessionCreateRequest,
    SessionRenameRequest,
    SkillInspectRequest,
    SkillInstallRequest,
    SkillLocalInspectRequest,
    SkillLocalInstallRequest,
    SkillRefreshRequest,
    SubscriptionDeviceLoginRequest,
    SubscriptionDevicePollRequest,
    WorkloadPrediction,
)
from heartwood.schemas.planning import PlanningEstimateRequest
from heartwood.session import SessionCommand, validate_session_id

_PLANNING_ROUTES = {
    ("GET", ("project", "planning")): "view",
    ("POST", ("project", "planning", "refresh")): "refresh",
    ("POST", ("project", "planning", "predictions")): "prediction",
    ("POST", ("project", "planning", "estimates")): "estimate",
}


@dataclass(frozen=True, slots=True)
class RestRequest:
    """Minimal REST request envelope for gateway tests and adapters."""

    method: str
    path: str
    body: str = ""
    actor_id: str = "human"
    # A display value of the request's sign-in, for the interface only.
    display_name: str | None = None


@dataclass(frozen=True, slots=True)
class RestResponse:
    """Minimal REST response envelope."""

    status_code: int
    body: dict[str, JsonValue]


class RestGateway:
    """Handle REST-style session command and replay requests."""

    def __init__(self, gateway: SessionGateway) -> None:
        self.gateway = gateway

    def handle(self, request: RestRequest) -> RestResponse:
        """Handle a REST-style request."""
        try:
            return self._handle(request)
        except GatewayClosedError as error:
            return _error(503, error)
        except ProjectOwnershipError as error:
            return _error(409, error)
        except NativeLockUnavailableError:
            return _error(409, "project storage does not support required process locks")

    def _handle(self, request: RestRequest) -> RestResponse:
        """Dispatch one request after applying shared boundary error handling."""
        parsed = urlsplit(request.path)
        parts = tuple(part for part in parsed.path.split("/") if part)
        if parts == ("sessions",) and request.method == "GET":
            return RestResponse(status_code=200, body=_json_object(self.gateway.sessions()))
        if parts == ("sessions",) and request.method == "POST":
            return self._handle_session_creation(body=request.body)
        if parts == ("sessions", "default") and request.method == "POST":
            return RestResponse(status_code=200, body=_json_object(self.gateway.default_session()))
        if parts == ("project", "readiness") and request.method == "GET":
            try:
                readiness = self.gateway.project_readiness()
            except ProjectConfigError as error:
                return _error(422, error)
            return RestResponse(status_code=200, body=_json_object(readiness))
        if parts == ("project", "capabilities") and request.method == "GET":
            return RestResponse(
                status_code=200,
                body=_json_object(self.gateway.platform_capabilities()),
            )
        if parts == ("project", "usage-summary") and request.method == "GET":
            try:
                summary = self.gateway.usage_summary()
            except ProjectStateError as error:
                return _error(422, error)
            return RestResponse(status_code=200, body=_json_object(summary.model_dump(mode="json")))
        if parts == ("project", "startup") and request.method == "GET":
            query = parse_qs(parsed.query)
            interface = query.get("interface", ["web"])[0]
            if interface not in {"terminal", "web", "notebook"}:
                return _error(422, "interface must be terminal, web, or notebook")
            try:
                port = _optional_int(query.get("port", [None])[0]) or 8767
                startup = self.gateway.startup_plan(
                    interface=cast(InterfaceKind, interface),
                    port=port,
                )
            except (ProjectConfigError, ValueError) as error:
                return _error(422, error)
            return RestResponse(status_code=200, body=_json_object(startup))
        if parts == ("project", "initialize") and request.method == "POST":
            try:
                startup = self.gateway.initialize_project()
            except (ProjectConfigError, OSError) as error:
                return _error(422, error)
            return RestResponse(status_code=200, body=_json_object(startup))
        if len(parts) == 2 and parts[0] == "sessions" and request.method == "GET":
            try:
                session_id = validate_session_id(parts[1])
                session = self.gateway.session(session_id)
            except SessionNotFoundError as error:
                return _error(404, error)
            except SessionCatalogError as error:
                return _error(422, error)
            except ValueError as error:
                return _error(422, error)
            return RestResponse(status_code=200, body=_json_object(session))
        if len(parts) == 2 and parts[0] == "sessions" and request.method == "PATCH":
            try:
                session_id = validate_session_id(parts[1])
            except ValueError as error:
                return _error(422, error)
            return self._handle_session_rename(session_id=session_id, body=request.body)
        if parts == ("settings", "actions") and request.method == "GET":
            try:
                action_settings = self.gateway.action_settings()
            except ActionSettingsError as error:
                return _error(422, error)
            return RestResponse(status_code=200, body=_json_object(action_settings))
        if parts == ("settings", "actions", "review") and request.method == "PUT":
            return self._handle_action_review(body=request.body)
        if parts == ("settings", "models") and request.method == "GET":
            try:
                model_settings = self.gateway.model_settings()
            except (CredentialStoreError, ModelSettingsError) as error:
                return _error(422, error)
            return RestResponse(status_code=200, body=_json_object(model_settings))
        if parts == ("settings", "credentials") and request.method == "GET":
            try:
                credential_settings = self.gateway.credential_settings()
            except CredentialStoreError as error:
                return _error(422, error)
            return RestResponse(status_code=200, body=_json_object(credential_settings))
        if (
            len(parts) == 3
            and parts[:2] == ("settings", "credentials")
            and request.method == "DELETE"
        ):
            try:
                credential_settings = self.gateway.forget_credential(parts[2])
            except (CredentialStoreError, ModelCatalogError) as error:
                return _error(422, error)
            return RestResponse(status_code=200, body=_json_object(credential_settings))
        if parts == ("settings", "skills") and request.method == "GET":
            try:
                skill_settings = self.gateway.skill_settings()
            except SkillSettingsError as error:
                return _error(422, error)
            return RestResponse(status_code=200, body=_json_object(skill_settings))
        if parts == ("research", "environment") and request.method == "GET":
            try:
                return RestResponse(
                    status_code=200,
                    body=_json_object(
                        self.gateway.verification_environment().model_dump(mode="json")
                    ),
                )
            except ValueError:
                return _error(503, "The verification Python environment could not be inspected")
        if parts == ("research", "workflows") and request.method == "GET":
            return RestResponse(
                status_code=200,
                body=_json_object(self.gateway.research_workflows().model_dump(mode="json")),
            )
        if (
            parts in {("research", "experiments"), ("research", "experiments", "export")}
            and request.method == "GET"
        ):
            try:
                result = (
                    self.gateway.export_experiments()
                    if parts[-1] == "export"
                    else self.gateway.experiment_records()
                )
                return RestResponse(
                    status_code=200, body=_json_object(result.model_dump(mode="json"))
                )
            except ValueError:
                return _error(409, "Experiment records require integrity recovery")
        if (request.method, parts) in _PLANNING_ROUTES:
            return self._handle_planning(_PLANNING_ROUTES[request.method, parts], request.body)
        if parts == ("settings", "identity") and request.method == "GET":
            return RestResponse(
                status_code=200,
                body=_json_object(self.gateway.sign_in_display(request.display_name)),
            )
        if parts == ("settings", "specialists") and request.method == "GET":
            try:
                specialist_settings = self.gateway.specialist_settings()
            except SkillSettingsError as error:
                return _error(422, error)
            return RestResponse(status_code=200, body=_json_object(specialist_settings))
        if parts == ("settings", "skills", "inspect") and request.method == "POST":
            return self._handle_skill_inspection(body=request.body)
        if parts == ("settings", "skills", "install") and request.method == "POST":
            return self._handle_skill_install(body=request.body, actor_id=request.actor_id)
        if parts == ("settings", "skills", "refresh") and request.method == "POST":
            return self._handle_skill_refresh(body=request.body)
        if parts == ("settings", "skills", "local", "inspect") and request.method == "POST":
            return self._handle_local_skill_inspection(body=request.body)
        if parts == ("settings", "skills", "local", "install") and request.method == "POST":
            return self._handle_local_skill_install(body=request.body, actor_id=request.actor_id)
        if len(parts) == 3 and parts[:2] == ("settings", "skills") and request.method == "DELETE":
            try:
                skill_settings = self.gateway.remove_skill(parts[2], actor_id=request.actor_id)
            except SkillSettingsError as error:
                return _error(422, error)
            return RestResponse(status_code=200, body=_json_object(skill_settings))
        if parts == ("settings", "mcp-servers") and request.method == "GET":
            return RestResponse(
                status_code=200, body=_json_object(self.gateway.mcp_server_settings())
            )
        if parts == ("settings", "mcp-servers") and request.method == "POST":
            return self._handle_mcp_server_add(body=request.body)
        if len(parts) >= 3 and parts[:2] == ("settings", "mcp-servers"):
            return self._handle_mcp_server(parts[2], parts[3:], request)
        if parts == ("settings", "models", "artifacts") and request.method == "GET":
            return RestResponse(status_code=200, body=_json_object(self.gateway.model_artifacts()))
        if parts == ("settings", "models", "catalog") and request.method == "POST":
            return self._handle_model_catalog(body=request.body)
        if parts == ("settings", "models", "subscription", "device") and request.method == "POST":
            return self._handle_subscription_device_login(body=request.body)
        if (
            parts == ("settings", "models", "subscription", "device", "poll")
            and request.method == "POST"
        ):
            return self._handle_subscription_device_poll(body=request.body)
        if parts == ("settings", "models", "repository") and request.method == "POST":
            return self._handle_model_repository(body=request.body)
        if parts == ("settings", "models", "source") and request.method == "PUT":
            return self._handle_model_source(body=request.body)
        if parts == ("settings", "models", "downloads") and request.method == "POST":
            payload = _request_body(ModelDownloadRequest, request.body)
            if isinstance(payload, RestResponse):
                return payload
            try:
                download = self.gateway.download_local_model(payload.model_id)
            except (ModelArtifactError, ModelRepositoryError) as error:
                return _error(422, error)
            return RestResponse(status_code=202, body=_json_object(download))
        if parts == ("settings", "models", "downloads", "custom") and request.method == "POST":
            return self._handle_custom_model_download(body=request.body)
        if parts == ("settings", "models", "imports") and request.method == "POST":
            return self._handle_local_model_import(body=request.body)
        if parts == ("settings", "models", "transfers", "inspect") and request.method == "POST":
            inspect_payload = _request_body(ModelTransferInspectRequest, request.body)
            if isinstance(inspect_payload, RestResponse):
                return inspect_payload
            try:
                plan = self.gateway.inspect_local_model_bundle(Path(inspect_payload.path))
            except (ModelRepositoryError, ModelTransferError, OSError) as error:
                return _error(422, error)
            return RestResponse(status_code=200, body=_json_object(plan))
        if parts == ("settings", "models", "transfers", "exports") and request.method == "POST":
            export_payload = _request_body(ModelTransferExportRequest, request.body)
            if isinstance(export_payload, RestResponse):
                return export_payload
            try:
                transfer = self.gateway.export_local_model(Path(export_payload.path))
            except (ModelRepositoryError, ModelTransferError, ProjectConfigError, OSError) as error:
                return _error(422, error)
            return RestResponse(status_code=202, body=_json_object(transfer))
        if parts == ("settings", "models", "transfers", "imports") and request.method == "POST":
            import_payload = _request_body(ModelTransferImportRequest, request.body)
            if isinstance(import_payload, RestResponse):
                return import_payload
            try:
                transfer = self.gateway.import_local_model_bundle(
                    Path(import_payload.path),
                    approved=import_payload.approved,
                    manifest_sha256=import_payload.manifest_sha256,
                )
            except (ModelRepositoryError, ModelTransferError, ProjectConfigError, OSError) as error:
                return _error(422, error)
            return RestResponse(status_code=202, body=_json_object(transfer))
        if (
            len(parts) == 4
            and parts[:3] == ("settings", "models", "transfers")
            and request.method == "DELETE"
        ):
            try:
                transfer = self.gateway.cancel_model_transfer(parts[3])
            except ModelTransferError as error:
                return _error(404, error)
            return RestResponse(status_code=200, body=_json_object(transfer))
        if parts == ("settings", "models", "validation") and request.method == "GET":
            profile_id = parse_qs(parsed.query).get("profile_id", [None])[0]
            try:
                validation = self.gateway.validate_model_profile(profile_id)
            except (CredentialStoreError, ModelSettingsError) as error:
                return _error(422, error)
            return RestResponse(status_code=200, body=_json_object(validation))
        if parts == ("settings", "models", "profiles") and request.method == "POST":
            return self._handle_model_profile(body=request.body)
        if parts == ("settings", "models", "connect") and request.method == "POST":
            return self._handle_model_connection(body=request.body)
        if parts == ("settings", "models", "active") and request.method == "PUT":
            return self._handle_model_selection(body=request.body)
        if parts == ("settings", "models", "reasoning-effort") and request.method == "PUT":
            return self._handle_reasoning_effort(body=request.body)
        if (
            len(parts) == 4
            and parts[:3] == ("settings", "models", "profiles")
            and request.method == "DELETE"
        ):
            try:
                model_settings = self.gateway.remove_model_profile(parts[3])
            except ModelSettingsError as error:
                return _error(422, error)
            return RestResponse(status_code=200, body=_json_object(model_settings))
        if len(parts) == 4 and parts[0] == "sessions" and parts[2] == "workspace":
            if request.method != "GET":
                return _error(405, "method is not allowed for workspace route")
            try:
                session_id = validate_session_id(parts[1])
                self.gateway.session(session_id)
                query = parse_qs(parsed.query)
                path = query.get("path", [None])[0]
                response: object
                if parts[3] == "tree":
                    try:
                        depth = _optional_int(query.get("depth", [None])[0])
                    except ValueError:
                        return _error(400, "depth query parameter must be an integer")
                    response = self.gateway.workspace_tree(path=path or ".", depth=depth)
                elif parts[3] == "file":
                    if path is None:
                        return _error(422, "path query parameter is required")
                    response = self.gateway.workspace_file(path=path)
                elif parts[3] == "changes":
                    response = self.gateway.workspace_changes(session_id=session_id)
                elif parts[3] == "diff":
                    if path is None:
                        return _error(422, "path query parameter is required")
                    response = self.gateway.workspace_diff(
                        session_id=session_id,
                        path=path,
                    )
                else:
                    return _error(404, "unknown workspace route")
            except SessionNotFoundError as error:
                return _error(404, error)
            except (SessionCatalogError, WorkspaceInspectionError, ValueError) as error:
                return _error(422, error)
            return RestResponse(status_code=200, body=_json_object(response))
        if len(parts) != 3 or parts[0] != "sessions":
            return _error(404, "unknown gateway route")
        try:
            session_id = validate_session_id(parts[1])
        except ValueError as error:
            return _error(422, error)
        resource = parts[2]
        if resource == "reasoning-effort" and request.method in {"GET", "PUT"}:
            return self._handle_session_reasoning_effort(
                session_id=session_id, method=request.method, body=request.body
            )
        if request.method == "GET" and resource == "audit-export":
            try:
                export = self.gateway.audit_export(session_id)
            except SessionCatalogError as error:
                return _error(404, error)
            return RestResponse(status_code=200, body=_json_object(export))
        if request.method == "POST" and resource == "commands":
            return self._handle_command(
                session_id=session_id, body=request.body, actor_id=request.actor_id
            )
        if request.method == "GET" and resource == "projection":
            try:
                projection = self.gateway.session_projection(session_id=session_id)
            except (SessionOwnershipError, SessionRecoveryError) as error:
                return _error(409, error)
            return RestResponse(
                status_code=200,
                body=_json_object(projection.safe_dict()),
            )
        if request.method == "GET" and resource == "events":
            query = parse_qs(parsed.query)
            try:
                after = _optional_int(query.get("after", [None])[0])
            except ValueError:
                return _error(400, "after query parameter must be an integer")
            try:
                # A blank or repeated value is refused instead of reading unsettled events.
                settled = parse_qs(parsed.query, keep_blank_values=True).get("settled", ["false"])
                if settled not in (["true"], ["false"]):
                    return _error(400, "settled query parameter must be true or false")
                if settled == ["true"]:
                    snapshot = self.gateway.settled_session_snapshot(
                        session_id=session_id, after_sequence=after
                    )
                    if snapshot is None:
                        return _error(409, "session execution is still settling")
                else:
                    snapshot = self.gateway.session_snapshot(
                        session_id=session_id, after_sequence=after
                    )
            except (SessionOwnershipError, SessionRecoveryError) as error:
                return _error(409, error)
            return RestResponse(
                status_code=200,
                body={
                    "events": [event.model_dump(mode="json") for event in snapshot.events],
                    "projection": _json_object(snapshot.projection.safe_dict()),
                },
            )
        return _error(405, "method is not allowed for gateway route")

    def _handle_planning(self, route: str, body: str) -> RestResponse:
        try:
            if route == "view":
                projection = self.gateway.planning()
            elif route == "refresh":
                projection = self.gateway.refresh_planning()
            elif route == "prediction":
                prediction = _request_body(WorkloadPrediction, body)
                if isinstance(prediction, RestResponse):
                    return prediction
                projection = self.gateway.record_plan_prediction(prediction)
            else:
                estimate = _request_body(PlanningEstimateRequest, body)
                if isinstance(estimate, RestResponse):
                    return estimate
                projection = self.gateway.request_plan_estimate(estimate)
        except PlanningNotOfferedError as error:
            return _error(404, error)
        except PlanningRecordError as error:
            return _error(422, error)
        except PlanningStateError as error:
            return _error(409, error)
        return RestResponse(status_code=200, body=_json_object(projection.model_dump(mode="json")))

    def _handle_session_creation(self, *, body: str) -> RestResponse:
        payload = _request_body(SessionCreateRequest, body or "{}")
        if isinstance(payload, RestResponse):
            return payload
        try:
            session = self.gateway.create_session(payload.title)
        except SessionCatalogError as error:
            return _error(422, error)
        return RestResponse(status_code=201, body=_json_object(session))

    def _handle_session_rename(self, *, session_id: str, body: str) -> RestResponse:
        payload = _request_body(SessionRenameRequest, body)
        if isinstance(payload, RestResponse):
            return payload
        try:
            session = self.gateway.rename_session(session_id, payload.title)
        except SessionNotFoundError as error:
            return _error(404, error)
        except SessionCatalogError as error:
            return _error(422, error)
        return RestResponse(status_code=200, body=_json_object(session))

    def _handle_command(self, *, session_id: str, body: str, actor_id: str) -> RestResponse:
        try:
            command = SessionCommand.model_validate_json(body).model_copy(
                update={"actor_id": actor_id}
            )
        except ValidationError as error:
            if error.errors()[0]["type"] == "json_invalid":
                return _error(400, "request body must be valid JSON")
            return _error(422, _validation_reason(error))
        except ValueError:
            return _error(400, "request body must be valid JSON")
        if command.session_id != session_id:
            return _error(409, "command session does not match route session")
        try:
            result = self.gateway.handle(command)
        except (CommandConflictError, SessionOwnershipError, SessionRecoveryError) as error:
            return _error(409, error)
        except SkillSettingsError as error:
            return _error(422, error)
        snapshot = self.gateway.session_snapshot(session_id=session_id)
        return RestResponse(
            status_code=200,
            body={
                "events": [event.model_dump(mode="json") for event in result.events],
                "projection": _json_object(snapshot.projection.safe_dict()),
            },
        )

    def _handle_action_review(self, *, body: str) -> RestResponse:
        payload = _request_body(ActionReviewRequest, body)
        if isinstance(payload, RestResponse):
            return payload
        try:
            action_settings = self.gateway.select_action_review_mode(payload.mode)
        except ActionSettingsError as error:
            return _error(422, error)
        return RestResponse(status_code=200, body=_json_object(action_settings))

    def _handle_model_profile(self, *, body: str) -> RestResponse:
        payload = _request_body(ModelProfileRequest, body)
        if isinstance(payload, RestResponse):
            return payload
        try:
            profile = model_profile_from_mapping(payload.model_dump(mode="python"))
            model_settings = self.gateway.save_model_profile(profile)
        except ModelSettingsError as error:
            return _error(422, error)
        return RestResponse(status_code=200, body=_json_object(model_settings))

    def _handle_model_repository(self, *, body: str) -> RestResponse:
        payload = _request_body(ModelRepositoryRequest, body)
        if isinstance(payload, RestResponse):
            return payload
        try:
            inspection = self.gateway.inspect_model_repository(
                payload.repository,
                revision=payload.revision,
            )
        except ModelRepositoryError as error:
            return _error(422, error)
        return RestResponse(status_code=200, body=_json_object(inspection))

    def _handle_custom_model_download(self, *, body: str) -> RestResponse:
        payload = _request_body(CustomLocalModelDownloadRequest, body)
        if isinstance(payload, RestResponse):
            return payload
        try:
            download = self.gateway.download_custom_local_model(
                payload.repository,
                revision=payload.revision,
            )
        except ModelRepositoryError as error:
            return _error(422, error)
        return RestResponse(status_code=202, body=_json_object(download))

    def _handle_local_model_import(self, *, body: str) -> RestResponse:
        payload = _request_body(LocalModelImportRequest, body)
        if isinstance(payload, RestResponse):
            return payload
        try:
            imported = self.gateway.import_local_model(
                Path(payload.path),
                source_repository=payload.repository,
                source_revision=payload.revision,
                license_posture=payload.license,
                context_window=payload.context_window or DEFAULT_LOCAL_CONTEXT_WINDOW,
            )
        except (ModelRepositoryError, ModelSettingsError, ProjectConfigError, OSError) as error:
            return _error(422, error)
        return RestResponse(status_code=201, body=_json_object(imported))

    def _handle_model_source(self, *, body: str) -> RestResponse:
        payload = _request_body(ModelSourceRequest, body)
        if isinstance(payload, RestResponse):
            return payload
        try:
            model_settings = self.gateway.configure_model_source(payload.source_id)
        except (ModelCatalogError, ModelSettingsError, ProjectConfigError) as error:
            return _error(422, error)
        return RestResponse(status_code=200, body=_json_object(model_settings))

    def _handle_model_connection(self, *, body: str) -> RestResponse:
        payload = _request_body(ModelConnectRequest, body)
        if isinstance(payload, RestResponse):
            return payload
        try:
            model_settings = self.gateway.connect_model(
                payload.connection_id,
                payload.model_id,
                token=payload.token,
                base_url=payload.base_url,
                manual=payload.manual,
                remember=payload.remember,
            )
        except (CredentialStoreError, ModelCatalogError, ModelSettingsError) as error:
            return _error(422, error)
        return RestResponse(status_code=200, body=_json_object(model_settings))

    def _handle_model_catalog(self, *, body: str) -> RestResponse:
        payload = _request_body(ModelCatalogRequest, body)
        if isinstance(payload, RestResponse):
            return payload
        try:
            catalog = self.gateway.discover_models(
                payload.connection_id,
                token=payload.token,
                base_url=payload.base_url,
                refresh=payload.refresh,
                remember=payload.remember,
            )
        except (CredentialStoreError, ModelCatalogError) as error:
            return _error(422, error)
        return RestResponse(status_code=200, body=_json_object(catalog))

    def _handle_subscription_device_login(self, *, body: str) -> RestResponse:
        payload = _request_body(SubscriptionDeviceLoginRequest, body)
        if isinstance(payload, RestResponse):
            return payload
        try:
            login = self.gateway.start_subscription_device_login(payload.connection_id)
        except ModelCatalogError as error:
            return _error(422, error)
        return RestResponse(status_code=201, body=_json_object(login))

    def _handle_subscription_device_poll(self, *, body: str) -> RestResponse:
        payload = _request_body(SubscriptionDevicePollRequest, body)
        if isinstance(payload, RestResponse):
            return payload
        try:
            login = self.gateway.poll_subscription_device_login(
                payload.connection_id,
                payload.login_id,
            )
        except ModelCatalogError as error:
            return _error(422, error)
        return RestResponse(status_code=200, body=_json_object(login))

    def _handle_model_selection(self, *, body: str) -> RestResponse:
        payload = _request_body(ModelSelectionRequest, body)
        if isinstance(payload, RestResponse):
            return payload
        try:
            model_settings = self.gateway.select_model_profile(payload.profile_id)
        except ModelSettingsError as error:
            return _error(422, error)
        return RestResponse(status_code=200, body=_json_object(model_settings))

    def _handle_reasoning_effort(self, *, body: str) -> RestResponse:
        payload = _request_body(ReasoningEffortRequest, body)
        if isinstance(payload, RestResponse):
            return payload
        try:
            model_settings = self.gateway.select_reasoning_effort(payload.reasoning_effort)
        except ModelSettingsError as error:
            return _error(422, error)
        return RestResponse(status_code=200, body=_json_object(model_settings))

    def _handle_session_reasoning_effort(
        self, *, session_id: str, method: str, body: str
    ) -> RestResponse:
        try:
            if method == "GET":
                effort = self.gateway.session_reasoning_effort(session_id)
            else:
                payload = _request_body(ReasoningEffortRequest, body)
                if isinstance(payload, RestResponse):
                    return payload
                effort = self.gateway.select_session_reasoning_effort(
                    session_id, payload.reasoning_effort
                )
        except SessionNotFoundError as error:
            return _error(404, error)
        except (ModelSettingsError, SessionCatalogError) as error:
            return _error(422, error)
        return RestResponse(status_code=200, body=_json_object(effort))

    def _handle_mcp_server_add(self, *, body: str) -> RestResponse:
        payload = _request_body(McpServerAddRequest, body)
        if isinstance(payload, RestResponse):
            return payload
        try:
            settings = self.gateway.add_mcp_server(payload)
        except (CredentialStoreError, ProjectConfigError, McpServerError) as error:
            return _error(422, error)
        return RestResponse(status_code=200, body=_json_object(settings))

    def _handle_mcp_server(
        self, server_id: str, rest: tuple[str, ...], request: RestRequest
    ) -> RestResponse:
        try:
            if rest == () and request.method == "DELETE":
                result: object = self.gateway.disconnect_mcp_server(server_id)
            elif rest == ("test",) and request.method == "POST":
                test = _request_body(McpServerTestRequest, request.body)
                if isinstance(test, RestResponse):
                    return test
                result = self.gateway.test_mcp_server(server_id, test)
            elif rest == ("tools",) and request.method == "PUT":
                tools = _request_body(McpServerToolsRequest, request.body)
                if isinstance(tools, RestResponse):
                    return tools
                result = self.gateway.select_mcp_tools(server_id, tools)
            elif rest == ("enabled",) and request.method == "PUT":
                enabled = _request_body(McpServerEnabledRequest, request.body)
                if isinstance(enabled, RestResponse):
                    return enabled
                result = self.gateway.set_mcp_server_enabled(server_id, enabled)
            else:
                return _error(404, "unknown research service route")
        except (CredentialStoreError, ProjectConfigError, McpServerError) as error:
            return _error(422, error)
        return RestResponse(status_code=200, body=_json_object(result))

    def _handle_skill_inspection(self, *, body: str) -> RestResponse:
        payload = _request_body(SkillInspectRequest, body)
        if isinstance(payload, RestResponse):
            return payload
        try:
            summary = self.gateway.inspect_skill(payload.name, source_id=payload.source_id)
        except SkillSettingsError as error:
            return _error(422, error)
        return RestResponse(status_code=200, body=_json_object(summary))

    def _handle_skill_install(self, *, body: str, actor_id: str) -> RestResponse:
        payload = _request_body(SkillInstallRequest, body)
        if isinstance(payload, RestResponse):
            return payload
        try:
            skill_settings = self.gateway.install_skill(
                payload.name,
                source_id=payload.source_id,
                expected_tree_sha256=payload.expected_tree_sha256,
                approved=payload.approved,
                actor_id=actor_id,
            )
        except SkillSettingsError as error:
            return _error(422, error)
        return RestResponse(status_code=200, body=_json_object(skill_settings))

    def _handle_skill_refresh(self, *, body: str) -> RestResponse:
        payload = _request_body(SkillRefreshRequest, body)
        if isinstance(payload, RestResponse):
            return payload
        try:
            skill_settings = self.gateway.refresh_skills(payload.source_id)
        except SkillSettingsError as error:
            return _error(422, error)
        return RestResponse(status_code=200, body=_json_object(skill_settings))

    def _handle_local_skill_inspection(self, *, body: str) -> RestResponse:
        payload = _request_body(SkillLocalInspectRequest, body)
        if isinstance(payload, RestResponse):
            return payload
        try:
            summary = self.gateway.inspect_local_skill(Path(payload.source))
        except SkillSettingsError as error:
            return _error(422, error)
        return RestResponse(status_code=200, body=_json_object(summary))

    def _handle_local_skill_install(self, *, body: str, actor_id: str) -> RestResponse:
        payload = _request_body(SkillLocalInstallRequest, body)
        if isinstance(payload, RestResponse):
            return payload
        try:
            skill_settings = self.gateway.install_local_skill(
                Path(payload.source),
                expected_tree_sha256=payload.expected_tree_sha256,
                approved=payload.approved,
                actor_id=actor_id,
            )
        except SkillSettingsError as error:
            return _error(422, error)
        return RestResponse(status_code=200, body=_json_object(skill_settings))


def _request_body[RequestT: BaseModel](
    request_type: type[RequestT],
    body: str,
) -> RequestT | RestResponse:
    try:
        return request_type.model_validate_json(body)
    except ValidationError as error:
        if error.errors()[0]["type"] == "json_invalid":
            return _error(400, "request body must be valid JSON")
        return _error(422, _validation_reason(error))


def _validation_reason(error: ValidationError) -> str:
    issue = error.errors(include_url=False)[0]
    issue_type = issue["type"]
    location = issue["loc"]
    field = ".".join(str(part) for part in location)
    if issue_type == "model_type":
        return "request body must be an object"
    if issue_type == "extra_forbidden":
        return f"request contains unsupported fields: {field}"
    if issue_type == "missing":
        return f"{field} is required"
    if field == "terms_accepted":
        return "ChatGPT terms must be accepted before sign-in"
    if issue_type == "string_type":
        return f"{field} must be a string"
    if issue_type == "bool_type":
        return f"{field} must be a boolean"
    if issue_type == "int_type":
        return f"{field} must be an integer"
    message = issue["msg"]
    return f"{field}: {message}" if field else message


def _optional_int(value: str | None) -> int | None:
    if value is None:
        return None
    return int(value)


def _error(status_code: int, reason: object) -> RestResponse:
    if isinstance(reason, GatewayDrainedError):
        return RestResponse(
            status_code=status_code, body={"code": reason.code, "error": reason.detail}
        )
    if isinstance(reason, McpServerError):
        return RestResponse(
            status_code=status_code, body={"code": reason.code, "error": reason.detail}
        )
    if isinstance(reason, ModelCatalogError) and reason.code is not None:
        # Clients show the stable code the same way as the terminal message does.
        return RestResponse(
            status_code=status_code, body={"code": reason.code, "error": reason.detail}
        )
    return RestResponse(status_code=status_code, body={"error": str(reason)})


def _json_object(value: object) -> dict[str, JsonValue]:
    decoded = json.loads(json.dumps(value))
    if not isinstance(decoded, dict):  # pragma: no cover - callers pass mappings
        msg = "expected a JSON object"
        raise TypeError(msg)
    return cast(dict[str, JsonValue], decoded)
