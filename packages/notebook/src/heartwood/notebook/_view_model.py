# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""Notebook presentation over the gateway-owned session projection."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import cast

from heartwood.gateway import (
    DEFAULT_SESSION_ID,
    RETAINED_APPROVAL_NOTICE,
    ModelProfile,
    ModelSettingsError,
    ProjectContext,
    ProjectionActionRecord,
    ProjectionActivity,
    ProjectionApprovalGroup,
    ProjectionLifecycleState,
    ProjectionMessage,
    ProjectionModelContext,
    ProjectionResearcherNotice,
    ProjectionResearcherStatus,
    ProjectionSubagent,
    ProjectionSuggestion,
    ProjectionTask,
    ProjectionUsage,
    ProjectionView,
    SessionCatalogError,
    SessionEndNotice,
    SessionGateway,
    SessionProjection,
    approval_retry_unavailable_reason,
    retained_approval,
    retained_approval_notice,
    retained_approval_sendable,
    session_end_notice,
)
from heartwood.schemas import (
    ActionSettingsResponse,
    AuditExportResponse,
    CredentialSettingsResponse,
    LocalModelImportResponse,
    ModelArtifactsResponse,
    ModelCatalogResponse,
    ModelDownloadResponse,
    ModelRepositoryPlanResponse,
    ModelSettingsResponse,
    ModelTransferPlanResponse,
    ModelTransferResponse,
    ModelValidationResponse,
    PlatformCapabilitiesResponse,
    ProjectReadinessResponse,
    ReasoningEffortResponse,
    SkillSettingsResponse,
    SkillSummaryResponse,
    SpecialistSettingsResponse,
    StartupPlanResponse,
    WorkloadPrediction,
    WorkspaceChangesResponse,
    WorkspaceDiffResponse,
    WorkspaceFileResponse,
    WorkspaceTreeResponse,
)
from heartwood.schemas.experiments import ExperimentCollection, ExperimentExport, ExperimentRun
from heartwood.schemas.planning import PlanningEstimateRequest, PlanningProjection
from heartwood.schemas.python_environment import PythonEnvironmentSnapshot
from heartwood.schemas.usage import ProjectUsageSummary
from heartwood.schemas.workflows import (
    WorkflowCatalog,
    WorkflowControl,
    WorkflowRequest,
    WorkflowRun,
)
from heartwood.session import CommandKind, EventKind, JsonValue, SessionCommand, new_command_id


@dataclass(frozen=True, slots=True)
class NotebookViewModel:
    """Notebook presentation of one authoritative gateway projection."""

    projection: SessionProjection
    # When the presentation was made, which decides whether the session end notice shows.
    now: datetime = field(default_factory=lambda: datetime.now(UTC))
    # The gateway's reasoning-effort projection for this session, when it is known.
    reasoning_effort: ReasoningEffortResponse | None = None

    @property
    def session_end_notice(self) -> SessionEndNotice | None:
        """Return the notice of the platform's session end, from its notice time."""
        return session_end_notice(self.projection.session_end, self.now)

    @property
    def workflow(self) -> WorkflowRun | None:
        """Return the authoritative research run."""
        return self.projection.workflow

    @property
    def workflow_controls(self) -> tuple[WorkflowControl, ...]:
        """Return exact stage requests for explicit researcher selection."""
        return self.projection.workflow_controls

    @property
    def experiments(self) -> tuple[ExperimentRun, ...]:
        """Return the same session provenance records shown in the terminal and browser."""
        return self.projection.experiments

    @property
    def session_id(self) -> str:
        """Return the projected session identifier."""
        return self.projection.session_id

    @property
    def event_count(self) -> int:
        """Return the number of durable events represented by the projection."""
        return self.projection.event_count

    @property
    def revision(self) -> int:
        """Return the last durable event sequence represented by the projection."""
        return self.projection.revision

    @property
    def activity(self) -> tuple[ProjectionActivity, ...]:
        """Return gateway-labeled session activity."""
        return self.projection.activity

    @property
    def conversation(self) -> tuple[ProjectionMessage, ...]:
        """Return the shared conversation and trace presentation."""
        return self.projection.conversation

    @property
    def actions(self) -> tuple[ProjectionActionRecord, ...]:
        """Return correlated OpenHands actions and their current outcomes."""
        return self.projection.actions

    @property
    def pending_approval(self) -> ProjectionApprovalGroup | None:
        """Return the one atomic action group awaiting a decision."""
        return self.projection.pending_approval

    @property
    def context(self) -> ProjectionModelContext:
        """Return the active model-routing context."""
        return self.projection.context

    @property
    def lifecycle(self) -> ProjectionLifecycleState:
        """Return the shared lifecycle and available transitions."""
        return self.projection.lifecycle

    @property
    def researcher_status(self) -> ProjectionResearcherStatus:
        """Return the shared researcher-facing session state."""
        return self.projection.researcher_status

    @property
    def researcher_notice(self) -> ProjectionResearcherNotice | None:
        """Return the latest non-lifecycle outcome that requires attention."""
        return self.projection.researcher_notice

    @property
    def task_plan(self) -> tuple[ProjectionTask, ...]:
        """Return the shared task plan."""
        return self.projection.task_plan

    @property
    def usage(self) -> ProjectionUsage | None:
        """Return accumulated model usage when available."""
        return self.projection.usage

    @property
    def usage_by_purpose(self) -> tuple[ProjectionUsage, ...]:
        """Return OpenHands usage separated by runtime purpose."""
        return self.projection.usage_by_purpose

    @property
    def subagents(self) -> tuple[ProjectionSubagent, ...]:
        """Return projected parent and specialist-agent lineage."""
        return self.projection.subagents

    @property
    def views(self) -> tuple[ProjectionView, ...]:
        """Return the session's current views, the most recently presented last."""
        return self.projection.views

    @property
    def suggestions(self) -> tuple[ProjectionSuggestion, ...]:
        """Return deterministic next-step suggestions from the gateway."""
        return self.projection.suggestions

    @property
    def streaming_text(self) -> str:
        """Return transient model output not yet represented by a final event."""
        return self.projection.streaming_text

    @property
    def available_commands(
        self,
    ) -> tuple[str, ...]:
        """Return commands allowed by the shared lifecycle projection."""
        return self.projection.available_commands

    @property
    def paused(self) -> bool:
        """Return whether the projected session is paused."""
        return self.projection.paused


class NotebookSession:
    """Notebook API over the same gateway state used by terminal and browser clients."""

    def __init__(
        self,
        *,
        project: ProjectContext | None = None,
        session_id: str = DEFAULT_SESSION_ID,
        gateway: SessionGateway | None = None,
    ) -> None:
        gateway_project = getattr(gateway, "project", None)
        if project is None and isinstance(gateway_project, ProjectContext):
            self.project = gateway_project
        else:
            self.project = ProjectContext.current() if project is None else project
        if (
            isinstance(gateway_project, ProjectContext)
            and gateway_project.root != self.project.root
        ):
            raise ValueError("notebook project must match the injected gateway project")
        self.session_id = session_id
        self.gateway = SessionGateway(project=self.project) if gateway is None else gateway
        # The last approval the gateway retains unsent; only this exact command may send it.
        self._approval_retry: SessionCommand | None = None

    def chat(self, prompt: str) -> NotebookViewModel:
        """Submit one message and return the current session projection."""
        return self._handle(CommandKind.CHAT, {"prompt": prompt})

    def research_workflows(self) -> WorkflowCatalog:
        """Return the gateway-owned workflow choices without starting model work."""
        return self.gateway.research_workflows()

    def experiment_records(self) -> ExperimentCollection:
        """Read workflow and script records for this project without starting model work."""
        return self.gateway.experiment_records()

    def verification_environment(self, *, python: str | None = None) -> PythonEnvironmentSnapshot:
        """Inspect the same isolated Python used by independent result verification."""
        return self.gateway.verification_environment(python=python)

    def export_experiments(self) -> ExperimentExport:
        """Return the gateway's verified canonical scientific export and its digest."""
        return self.gateway.export_experiments()

    def usage_summary(self) -> ProjectUsageSummary:
        """Return content-free project usage counts after verifying every session's history."""
        return self.gateway.usage_summary()

    def planning(self) -> PlanningProjection:
        """Return the gateway's plans, platform estimates, budgets and planning outcomes."""
        return self.gateway.planning()

    def refresh_planning(self) -> PlanningProjection:
        """Discover the platform's planning capabilities and read its current budgets."""
        return self.gateway.refresh_planning()

    def record_plan_prediction(self, prediction: WorkloadPrediction) -> PlanningProjection:
        """Record one immutable workload prediction revision."""
        return self.gateway.record_plan_prediction(prediction)

    def request_plan_estimate(self, request: PlanningEstimateRequest) -> PlanningProjection:
        """Ask the platform for an estimate; it reserves and authorizes nothing."""
        return self.gateway.request_plan_estimate(request)

    def workflow(self, request: WorkflowRequest) -> NotebookViewModel:
        """Submit a typed request, retaining the revision and evidence the researcher saw."""
        return self._handle(
            CommandKind.WORKFLOW, cast(dict[str, JsonValue], request.model_dump(mode="json"))
        )

    def model_settings(self) -> ModelSettingsResponse:
        """Return non-secret model profiles and presets."""
        return self.gateway.model_settings()

    def initialize_project(self) -> StartupPlanResponse:
        """Confirm the current directory and create private project state."""
        return self.gateway.initialize_project(interface="notebook")

    def project_readiness(self) -> ProjectReadinessResponse:
        """Return the shared project setup and compute readiness report."""
        return self.gateway.project_readiness()

    def startup_plan(self) -> StartupPlanResponse:
        """Return the shared notebook startup and recovery projection."""
        return self.gateway.startup_plan(interface="notebook")

    def platform_capabilities(self) -> PlatformCapabilitiesResponse:
        """Return capabilities for the detected execution environment."""
        return self.gateway.platform_capabilities()

    def configure_model_source(self, source_id: str) -> ModelSettingsResponse:
        """Prepare the same project model source used by terminal and browser clients."""
        return self.gateway.configure_model_source(source_id)

    def discover_models(
        self,
        connection_id: str,
        *,
        token: str | None = None,
        base_url: str | None = None,
        refresh: bool = False,
        remember: bool = False,
    ) -> ModelCatalogResponse:
        """Discover models through the shared authorized connection catalog."""
        return self.gateway.discover_models(
            connection_id,
            token=token,
            base_url=base_url,
            refresh=refresh,
            remember=remember,
        )

    def connect_model(
        self,
        connection_id: str,
        model_id: str,
        *,
        token: str | None = None,
        base_url: str | None = None,
        manual: bool = False,
        remember: bool = False,
    ) -> ModelSettingsResponse:
        """Select a discovered model through the shared connection workflow."""
        return self.gateway.connect_model(
            connection_id,
            model_id,
            token=token,
            base_url=base_url,
            manual=manual,
            remember=remember,
        )

    def credential_settings(self) -> CredentialSettingsResponse:
        """Return non-secret credential-store and binding status."""
        return self.gateway.credential_settings()

    def forget_credential(self, connection_id: str) -> CredentialSettingsResponse:
        """Forget a process or saved credential for one connection."""
        return self.gateway.forget_credential(connection_id)

    def save_model_profile(self, profile: ModelProfile) -> ModelSettingsResponse:
        """Add or update one non-secret model profile."""
        return self.gateway.save_model_profile(profile)

    def select_model_profile(self, profile_id: str) -> ModelSettingsResponse:
        """Select the model profile used by subsequent turns."""
        return self.gateway.select_model_profile(profile_id)

    def reasoning_effort(self) -> ReasoningEffortResponse:
        """Return the level this session sends from its next agent turn, and its source."""
        return self.gateway.session_reasoning_effort(self.session_id)

    def select_reasoning_effort(self, level: str | None) -> ReasoningEffortResponse:
        """Override the profile's level for this session, or None to use the profile again."""
        return self.gateway.select_session_reasoning_effort(self.session_id, level, register=True)

    def select_profile_reasoning_effort(self, level: str | None) -> ModelSettingsResponse:
        """Select the active profile's level for every session, or None to remove it."""
        return self.gateway.select_reasoning_effort(level)

    def validate_model_profile(
        self,
        profile_id: str | None = None,
    ) -> ModelValidationResponse:
        """Validate credential availability and route authorization."""
        return self.gateway.validate_model_profile(profile_id)

    def model_artifacts(self) -> ModelArtifactsResponse:
        """Return default and user-selected Heartwood-managed model choices."""
        return self.gateway.model_artifacts()

    def inspect_model_repository(
        self,
        repository: str,
        *,
        revision: str | None = None,
    ) -> ModelRepositoryPlanResponse:
        """Inspect supported candidates from one Hugging Face model repository."""
        return self.gateway.inspect_model_repository(repository, revision=revision)

    def download_local_model(self, model_id: str) -> ModelDownloadResponse:
        """Start a recommended Heartwood-managed model download."""
        return self.gateway.download_local_model(model_id)

    def download_custom_local_model(
        self,
        repository: str,
        *,
        revision: str | None = None,
    ) -> ModelDownloadResponse:
        """Start one inspected user-selected Heartwood-managed model download."""
        return self.gateway.download_custom_local_model(
            repository,
            revision=revision,
        )

    def import_local_model(
        self,
        source: Path,
        *,
        source_repository: str,
        source_revision: str,
        license_posture: str,
        context_window: int = 32_768,
    ) -> LocalModelImportResponse:
        """Import and select a reviewed Heartwood-managed model through the shared gateway."""
        return self.gateway.import_local_model(
            source,
            source_repository=source_repository,
            source_revision=source_revision,
            license_posture=license_posture,
            context_window=context_window,
        )

    def inspect_model_bundle(self, path: Path) -> ModelTransferPlanResponse:
        """Inspect one portable model bundle without changing project state."""
        return self.gateway.inspect_local_model_bundle(path)

    def export_local_model(self, path: Path) -> ModelTransferResponse:
        """Start a verified export of the selected model."""
        return self.gateway.export_local_model(path)

    def import_model_bundle(
        self,
        path: Path,
        *,
        approved: bool,
        manifest_sha256: str,
    ) -> ModelTransferResponse:
        """Start an atomic bundle import after explicit license review."""
        return self.gateway.import_local_model_bundle(
            path,
            approved=approved,
            manifest_sha256=manifest_sha256,
        )

    def model_transfer_status(self, transfer_id: str) -> ModelTransferResponse:
        """Return current byte progress for one model transfer."""
        return self.gateway.model_transfer_status(transfer_id)

    def cancel_model_transfer(self, transfer_id: str) -> ModelTransferResponse:
        """Request cooperative cancellation of one active model transfer."""
        return self.gateway.cancel_model_transfer(transfer_id)

    def action_settings(self) -> ActionSettingsResponse:
        """Return the shared action-review settings."""
        return self.gateway.action_settings()

    def skill_settings(self) -> SkillSettingsResponse:
        """Return the shared bundled, installed, and catalog Skill projection."""
        return self.gateway.skill_settings()

    def refresh_skills(self, source_id: str | None = None) -> SkillSettingsResponse:
        """Refresh signed Skill sources and apply current revocations."""
        return self.gateway.refresh_skills(source_id)

    def inspect_skill(
        self,
        name: str,
        *,
        source_id: str | None = None,
    ) -> SkillSummaryResponse:
        """Inspect one signed catalog Skill without installing it."""
        return self.gateway.inspect_skill(name, source_id=source_id)

    def install_skill(
        self,
        name: str,
        *,
        source_id: str | None,
        expected_tree_sha256: str,
        approved: bool,
    ) -> SkillSettingsResponse:
        """Install one digest-pinned signed Skill after explicit approval."""
        return self.gateway.install_skill(
            name,
            source_id=source_id,
            expected_tree_sha256=expected_tree_sha256,
            approved=approved,
        )

    def inspect_local_skill(self, source: Path) -> SkillSummaryResponse:
        """Inspect one project-local unreviewed Skill."""
        return self.gateway.inspect_local_skill(source)

    def install_local_skill(
        self,
        source: Path,
        *,
        expected_tree_sha256: str,
        approved: bool,
    ) -> SkillSettingsResponse:
        """Install one digest-pinned project-local Skill after approval."""
        return self.gateway.install_local_skill(
            source,
            expected_tree_sha256=expected_tree_sha256,
            approved=approved,
        )

    def remove_skill(self, name: str) -> SkillSettingsResponse:
        """Remove one installed Skill from the shared project state."""
        return self.gateway.remove_skill(name)

    def specialist_settings(self) -> SpecialistSettingsResponse:
        """Return the same bounded specialist catalog used by terminal and browser clients."""
        return self.gateway.specialist_settings()

    def select_action_review_mode(self, mode: str) -> ActionSettingsResponse:
        """Select a deployment-allowed action-review mode."""
        return self.gateway.select_action_review_mode(mode)

    def browser_url(self, *, port: int = 8767) -> str | None:
        """Return the supported browser URL, or ``None`` on terminal-only platforms."""
        return self.gateway.startup_plan(interface="web", port=port)["access_url"]

    def files(
        self,
        path: str = ".",
        *,
        depth: int | None = None,
    ) -> WorkspaceTreeResponse:
        """Return the same bounded project tree used by terminal and browser clients."""
        return self.gateway.workspace_tree(path=path, depth=depth)

    def file(self, path: str) -> WorkspaceFileResponse:
        """Return one bounded read-only project file."""
        return self.gateway.workspace_file(path=path)

    def changes(self) -> WorkspaceChangesResponse:
        """Return Git or structured session-derived project changes."""
        return self.gateway.workspace_changes(session_id=self.session_id)

    def diff(self, path: str) -> WorkspaceDiffResponse:
        """Return one bounded project diff."""
        return self.gateway.workspace_diff(session_id=self.session_id, path=path)

    def close(self) -> None:
        """Release active conversations and process-scoped credentials."""
        self.gateway.stop()

    def __enter__(self) -> NotebookSession:
        """Return this session for a managed notebook context."""
        return self

    def __exit__(
        self,
        _exception_type: object,
        _exception: object,
        _traceback: object,
    ) -> None:
        """Release resources when leaving a managed notebook context."""
        self.close()

    def approve(self, *, group_id: str) -> NotebookViewModel:
        """Allow every action in the pending OpenHands action group once."""
        projection = self._view_model().projection
        if retained_approval(projection) is not None:
            # A new approval is refused while the recorded one waits to be sent.
            raise RuntimeError(
                f"{retained_approval_notice(projection)} "
                + (
                    _RETAINED_APPROVAL_CHOICES
                    if retained_approval_sendable(projection)
                    else "Withdraw it with session.deny(group_id=...)."
                )
            )
        return self._approve(
            self._command(CommandKind.APPROVE, {"target_type": "action-set", "target_id": group_id})
        )

    def retry(self) -> NotebookViewModel:
        """Resend the approval this notebook recorded but could not send, as the same command."""
        # A reconciled read records an expiry that happened since the approval was kept.
        reason = approval_retry_unavailable_reason(
            self.gateway.session_projection(session_id=self.session_id), self._approval_retry
        )
        if reason is not None or self._approval_retry is None:
            self._approval_retry = None
            raise RuntimeError(reason)
        return self._approve(self._approval_retry)

    def _approve(self, command: SessionCommand) -> NotebookViewModel:
        try:
            self.gateway.handle(command)
        except Exception as error:
            if approval_retry_unavailable_reason(self._view_model().projection, command) is None:
                self._approval_retry = command
                error.add_note(f"{RETAINED_APPROVAL_NOTICE} {_RETAINED_APPROVAL_CHOICES}")
            else:
                self._approval_retry = None
            raise
        self._approval_retry = None
        return self._view_model()

    def deny(self, *, group_id: str) -> NotebookViewModel:
        """Reject every action in the pending OpenHands action group."""
        return self._handle(
            CommandKind.DENY,
            {"target_type": "action-set", "target_id": group_id},
        )

    def press(
        self,
        view_event_id: str,
        control_id: str,
        scope: str = "",
        values: dict[str, JsonValue] | None = None,
    ) -> NotebookViewModel:
        """Press a control of a current view, as its button in ``render_views`` does.

        ``values`` maps the data model path of each input the control binds to its value.
        The gateway opens an outside operation review of the request, which nothing sends
        before ``approve``. Raise ``RuntimeError`` with the reason when it refuses the press.
        """
        command = self._command(
            CommandKind.CONTROL_PRESS,
            {
                "view_event_id": view_event_id,
                "control_id": control_id,
                "scope": scope,
                "values": {} if values is None else values,
            },
        )
        events = self.gateway.handle(command).events
        refusal = next((event for event in events if event.kind == EventKind.ERROR_RECORDED), None)
        if refusal is not None:
            raise RuntimeError(f"The press was refused: {refusal.payload.get('reason', '')}")
        return self._view_model()

    def pause(self) -> NotebookViewModel:
        """Pause the session."""
        return self._handle(CommandKind.PAUSE)

    def resume(self) -> NotebookViewModel:
        """Resume the session."""
        return self._handle(CommandKind.RESUME)

    def audit_export(self) -> AuditExportResponse:
        """Create and return the same scrubbed audit export used by the browser."""
        self._handle(CommandKind.AUDIT_EXPORT)
        return self.gateway.audit_export(self.session_id)

    def replay(self) -> NotebookViewModel:
        """Return the gateway projection reconstructed from persisted state."""
        self.project.initialize()
        return self._view_model()

    def _handle(
        self,
        kind: CommandKind,
        payload: dict[str, JsonValue] | None = None,
    ) -> NotebookViewModel:
        command = self._command(kind, payload)
        self.gateway.handle(command)
        return self._view_model()

    def _view_model(self) -> NotebookViewModel:
        projection = self.gateway.persisted_session_projection(session_id=self.session_id)
        try:
            effort: ReasoningEffortResponse | None = self.gateway.session_reasoning_effort(
                self.session_id
            )
        except (ModelSettingsError, SessionCatalogError):
            effort = None
        return build_view_model(projection, reasoning_effort=effort)

    def _command(
        self,
        kind: CommandKind,
        payload: dict[str, JsonValue] | None,
    ) -> SessionCommand:
        return SessionCommand(
            command_id=new_command_id(self.session_id, kind),
            session_id=self.session_id,
            kind=kind,
            actor_id="human",
            created_at=_utc_now(),
            payload={} if payload is None else payload,
        )


_RETAINED_APPROVAL_CHOICES = (
    "Resend it with session.retry(), or withdraw it with session.deny(group_id=...)."
)


def build_view_model(
    projection: SessionProjection,
    now: datetime | None = None,
    *,
    reasoning_effort: ReasoningEffortResponse | None = None,
) -> NotebookViewModel:
    """Wrap the gateway-owned projections without reducing session events."""
    return NotebookViewModel(
        projection=projection, now=now or datetime.now(UTC), reasoning_effort=reasoning_effort
    )


def _utc_now() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")
