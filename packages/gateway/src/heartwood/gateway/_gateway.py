# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""Session gateway orchestration and model-profile ownership."""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, ExitStack, contextmanager, nullcontext, suppress
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from functools import wraps
from pathlib import Path
from threading import Event, Lock, RLock, Thread
from typing import TYPE_CHECKING, Concatenate, Literal, Protocol, cast
from uuid import uuid4

import httpx

from heartwood.adapters.platform import select_platform_adapter
from heartwood.audit import (
    AuditCheckpointVerification,
    AuditVerification,
    CheckpointSigner,
    CheckpointSignerError,
    CheckpointSignerProfile,
    CheckpointSignerRegistry,
    create_audit_checkpoint,
    discover_checkpoint_signer_registry,
    verify_audit_checkpoint,
)
from heartwood.core_adapter import (
    AgentBackend,
    BackendErrorCode,
    BackendErrorEvent,
    BackendEvent,
    BackendEventSink,
    CommandConflictError,
    DeterministicAgentBackend,
    FileSessionStore,
    PendingActionGroup,
    SessionRecoveryError,
    SessionResult,
    SessionService,
    TokenDeltaSink,
)
from heartwood.core_adapter.action_review import effective_review_mode, is_tightening
from heartwood.core_adapter.checkpoint_evidence import SessionCheckpointEvidence
from heartwood.core_adapter.external_actions import ExternalActionAdapter
from heartwood.core_adapter.session_activity import worker_replacement_blocker
from heartwood.core_adapter.worker_attempts import (
    WorkerAttemptError,
    WorkerControlPlaneError,
    current_worker_attempt,
)
from heartwood.gateway._access import CAPABILITY_ACTOR, OPERATOR_ACTOR, ServiceTokens
from heartwood.gateway._action_presentation import action_presentation
from heartwood.gateway._action_settings import (
    ACTION_MODE_LAUNCH_SCOPE_DESCRIPTION,
    ACTION_MODE_OPTIONS,
    ACTION_MODE_SCOPE_DESCRIPTION,
    ActionSettings,
    ActionSettingsError,
    LaunchActionSettingsStore,
)
from heartwood.gateway._credential_isolation import (
    CredentialIsolation,
    assess_credential_isolation,
)
from heartwood.gateway._credentials import CredentialStore, CredentialStoreError
from heartwood.gateway._deployment import (
    DeploymentError,
    ProjectDeployment,
    load_project_deployment,
    read_manifest_sha256,
)
from heartwood.gateway._experiment_store import ExperimentStore
from heartwood.gateway._gateway_activity import ActivityState, SessionSignals, session_signals
from heartwood.gateway._gpu_environment import (
    GpuEnvironment,
)
from heartwood.gateway._lifecycle import GatewayClosedError, GatewayOperations, gateway_operation
from heartwood.gateway._local_model_contract import (
    managed_model_native_tool_calling,
    managed_model_request_body,
    managed_model_token_budgets,
)
from heartwood.gateway._local_model_lifecycle import LocalModelLifecycle
from heartwood.gateway._local_models import (
    HuggingFaceModelRepository,
)
from heartwood.gateway._managed_inference import (
    managed_inference_client,
    require_managed_base_url,
    runtime_socket_path,
)
from heartwood.gateway._mcp_policy import McpDestination, McpServerError
from heartwood.gateway._mcp_servers import (
    McpOutsideAdapter,
    McpServerManager,
    advance_outside_calls,
)
from heartwood.gateway._model_artifacts import (
    ModelArtifactCatalog,
    load_model_artifact_catalog,
)
from heartwood.gateway._model_catalog import (
    BUILT_IN_MODEL_CONNECTIONS,
    ModelCatalog,
    ModelCatalogEntry,
    ModelCatalogError,
    ModelCatalogService,
    ModelConnection,
    ProviderEffortEvidence,
    active_model_connections,
    custom_model_connection,
    data_handling_summary,
    declared_api_mode,
    declared_input_limit,
    effective_reasoning_profile,
    matching_model_connection,
    reasoning_effort_projection,
    require_supported_reasoning_effort,
    route_data_handling,
    route_policy_decision,
)
from heartwood.gateway._model_settings import (
    MODEL_PRESETS,
    ModelProfile,
    ModelSettings,
    ModelSettingsError,
    align_model_profile_request_endpoint,
)
from heartwood.gateway._model_snapshots import (
    ModelSnapshot,
    ModelSnapshotCatalog,
    ModelTier,
    load_model_snapshot_catalog,
)
from heartwood.gateway._openhands_models import prepare_openhands_import
from heartwood.gateway._platform_planning import (
    HostedPlanningClient,
    PlanningNotOfferedError,
    PlatformPlanning,
    PlatformPlanningBinding,
    not_offered_projection,
)
from heartwood.gateway._project import ProjectContext, ProjectStateError
from heartwood.gateway._project_activity import ProjectActivity
from heartwood.gateway._project_config import (
    LocalModelSelection,
    ProjectActionSettingsStore,
    ProjectConfig,
    ProjectConfigError,
    ProjectConfigStore,
    ProjectModelSettingsStore,
)
from heartwood.gateway._readiness import (
    CapabilityNotOfferedError,
    DeploymentReadiness,
    EffectivePolicy,
    inspect_deployment,
    model_source_configuration,
    model_source_for_connection,
    model_source_options,
)
from heartwood.gateway._session_catalog import (
    DEFAULT_SESSION_ID,
    SessionCatalog,
    SessionCatalogError,
)
from heartwood.gateway._session_projection import (
    ProjectionSessionEnd,
    SessionLifecycle,
    SessionProjection,
    command_unavailable_reason,
    project_session,
    projection_session_end,
)
from heartwood.gateway._skill_settings import SkillManager, SkillSettingsError
from heartwood.gateway._startup import InterfaceKind, StartupPlan, plan_startup
from heartwood.gateway._stream import EventStreamHub, GatewayEventStream
from heartwood.gateway._subscriptions import (
    OpenHandsOpenAISubscription,
    SubscriptionError,
    SubscriptionProvider,
)
from heartwood.gateway._view_tool import present_view_tool
from heartwood.gateway._workspace import WorkspaceInspector
from heartwood.gateway.worker_sessions import (
    ManagedWorkerSession,
    WorkerPlanFactory,
    WorkerReconciler,
    WorkerSessionRequest,
)
from heartwood.model_policy import ModelPolicyEngine, PolicyInputError, validate_policy_restriction
from heartwood.persistence import DurableFileError, write_private_text_atomic
from heartwood.schemas import (
    ActionReviewMode,
    ActionSettingsResponse,
    AuditExportResponse,
    CredentialSettingsResponse,
    JsonValue,
    LocalModelImportResponse,
    McpServerAddRequest,
    McpServerEnabledRequest,
    McpServersResponse,
    McpServerTestRequest,
    McpServerTestResponse,
    McpServerToolsRequest,
    ModelArtifactsResponse,
    ModelCallDecision,
    ModelCatalogResponse,
    ModelDataHandling,
    ModelDownloadResponse,
    ModelRepositoryPlanResponse,
    ModelSettingsResponse,
    ModelTransferPlanResponse,
    ModelTransferResponse,
    ModelValidationResponse,
    PlatformCapabilitiesResponse,
    PolicyProfile,
    ProjectReadinessResponse,
    ReasoningEffort,
    ReasoningEffortResponse,
    SessionListResponse,
    SessionSummaryResponse,
    SignInDisplayResponse,
    SkillSettingsResponse,
    SkillSummaryResponse,
    SpecialistSettingsResponse,
    StartupPlanResponse,
    SubscriptionDeviceLoginResponse,
    WorkloadPrediction,
    WorkspaceChangesResponse,
    WorkspaceDiffResponse,
    WorkspaceFileResponse,
    WorkspaceTreeResponse,
    api_response,
)
from heartwood.schemas.evaluation import EvaluationRuntimeObservation
from heartwood.schemas.experiments import (
    ExperimentCollection,
    ExperimentExport,
    ExperimentExportBinding,
)
from heartwood.schemas.gateway_activity import (
    DrainReason,
    GatewayActivity,
    GatewayDrainRequest,
    GatewayDrainResult,
)
from heartwood.schemas.parallel_reviews import ParallelReviewPlan
from heartwood.schemas.planning import PlanningEstimateRequest, PlanningProjection
from heartwood.schemas.python_environment import PythonEnvironmentSnapshot
from heartwood.schemas.review import (
    ResearchReviewRun,
    ReviewAssessment,
    ReviewCorrectionAssessment,
    ReviewCorrectionPlan,
    ReviewSnapshot,
    ReviewSubmission,
)
from heartwood.schemas.usage import ProjectUsageSummary
from heartwood.schemas.workflows import (
    WorkflowCatalog,
    WorkflowOutcomeStatus,
    WorkflowProjectBinding,
    WorkflowRun,
    WorkflowStageEvaluation,
)
from heartwood.session import (
    CommandKind,
    EventKind,
    SessionCommand,
    SessionEvent,
    validate_session_id,
)
from heartwood.skills import (
    SkillArtifactStore,
    SkillCatalogError,
    SkillSourceRegistry,
    configured_skill_source_registry,
)

if TYPE_CHECKING:
    from heartwood.gateway._openhands_sdk import WorkerConversationContext
    from heartwood.gateway._research_evaluation import ParallelReviewPreparer
    from heartwood.gateway._specialists import SpecialistCatalog

_RESERVED_MODEL_PROFILE_IDS = {"heartwood"}
# The bundled llama.cpp chat template supports native tools for these Qwen2.5 Q4_K_M weights.
_NATIVE_LLAMA_CPP_ARTIFACT_SHA256 = (
    "65b8fcd92af6b4fefa935c625d1ac27ea29dcb6ee14589c55a8f115ceaaa1423"
)
# Decisions of one command, when its service is replaced before the command is accepted.
_COMMAND_ATTEMPTS = 2
# How long a command waits for its session's earlier worker service to finish closing.
_RELEASE_WAIT_SECONDS = 10.0
# Unresolved worker reconciliation is retried after these waits, doubling up to the maximum.
_RECONCILIATION_RETRY_SECONDS = 30.0
_RECONCILIATION_RETRY_MAX_SECONDS = 600.0
_PROJECTED_COMMANDS = frozenset(
    {
        CommandKind.APPROVE.value,
        CommandKind.CHAT.value,
        CommandKind.DENY.value,
        CommandKind.PAUSE.value,
        CommandKind.RESUME.value,
    }
)
# Commands a session that cannot continue refuses before any service or worker is prepared.
_UNRECOVERABLE_CHECKED_COMMANDS = _PROJECTED_COMMANDS | {
    CommandKind.CONTROL_PRESS.value,
    CommandKind.WORKFLOW.value,
}
# Commands that may continue agent execution; pause and denial always remain available.
_DISPATCH_COMMANDS = frozenset(
    {
        CommandKind.APPROVE.value,
        CommandKind.CHAT.value,
        CommandKind.RESUME.value,
        CommandKind.WORKFLOW.value,
    }
)
_STREAMING_COMMANDS = frozenset(
    {
        CommandKind.APPROVE.value,
        CommandKind.CHAT.value,
        CommandKind.RESUME.value,
    }
)

SessionServiceFactory = Callable[[Path, str], SessionService]


@dataclass(frozen=True, slots=True)
class GatewaySessionSnapshot:
    """One coherent durable-event and interface-projection snapshot."""

    events: tuple[SessionEvent, ...]
    projection: SessionProjection


class _SessionReleasingError(SessionRecoveryError):
    """A session's earlier worker service is still closing, so no new service may start."""

    def __init__(self, session_id: str) -> None:
        super().__init__(f"session {session_id} is still closing its earlier worker; retry shortly")


class _SerializedStateOwner(Protocol):
    _state_lock: AbstractContextManager[object]


def _serialized_state[StateOwner: _SerializedStateOwner, **Parameters, Return](
    method: Callable[Concatenate[StateOwner, Parameters], Return],
) -> Callable[Concatenate[StateOwner, Parameters], Return]:
    @wraps(method)
    def locked(
        self: StateOwner,
        *args: Parameters.args,
        **kwargs: Parameters.kwargs,
    ) -> Return:
        with self._state_lock:
            return method(self, *args, **kwargs)

    return cast(Callable[Concatenate[StateOwner, Parameters], Return], locked)


class _ModelSettingsStore(Protocol):
    def load(self) -> ModelSettings:
        """Load model settings."""

    def save(self, settings: ModelSettings) -> None:
        """Persist model settings."""


class _ActionSettingsStore(Protocol):
    def load(self) -> ActionSettings:
        """Load action settings."""

    def save(self, settings: ActionSettings) -> None:
        """Persist action settings."""


@dataclass(frozen=True, slots=True)
class _ServiceConfiguration:
    """Configuration snapshot that owns one cached agent service."""

    model_settings: ModelSettings
    model_source: str | None
    policy_profile: PolicyProfile
    local_model: LocalModelSelection | None
    managed_inference: bool
    data_handling: ModelDataHandling | None
    # The session's override; a change replaces that session's service at its next command.
    session_reasoning_effort: str | None = None
    # Catalog changes that allow or refuse this level also replace the service.
    reasoning_effort_error: str | None = None


class _UnconfiguredAgentBackend:
    """Fail clearly until a model profile has been selected."""

    @property
    def backend_id(self) -> str:
        return "unconfigured"

    @property
    def configuration_error(self) -> str | None:
        return (
            "no active model profile; inspect connections with `heartwood models list` "
            "and select one with `heartwood models connect`"
        )

    @property
    def model_endpoint(self) -> str:
        return "https://model.local.invalid/v1/chat/completions"

    @property
    def model_id(self) -> str:
        """Return the declared model identifier used for result disclosure review."""
        return "unconfigured"

    @property
    def model_profile_id(self) -> str:
        return "unconfigured"

    @property
    def capability_tier(self) -> str:
        return "supervised"

    @property
    def reasoning_effort(self) -> str | None:
        return None

    @property
    def credential_reference(self) -> str | None:
        return None

    @property
    def continuation_requires_model_authorization(self) -> bool:
        return False

    def bind_runtime(
        self,
        *,
        event_sink: BackendEventSink,  # noqa: ARG002
        token_sink: TokenDeltaSink,  # noqa: ARG002
    ) -> None:
        return None

    def wait_for_idle(self, timeout: float) -> bool:  # noqa: ARG002
        """An unconfigured backend cannot have background work."""
        return True

    def reconcile(
        self,
        *,
        session_id: str,  # noqa: ARG002
        known_source_event_ids: frozenset[str],  # noqa: ARG002
    ) -> tuple[BackendEvent, ...]:
        return ()

    def pending_action_group(
        self,
        *,
        session_id: str,  # noqa: ARG002
    ) -> PendingActionGroup | None:
        return None

    def conversation_readable(self, *, session_id: str) -> bool:  # noqa: ARG002
        return False

    def submit_context(self, *, session_id: str, content: str) -> tuple[BackendEvent, ...]:
        """Use this backend's existing admission behavior for reviewed context."""
        return self.submit_turn(session_id=session_id, prompt=content)

    def submit_turn(
        self,
        *,
        session_id: str,  # noqa: ARG002
        prompt: str,  # noqa: ARG002
    ) -> tuple[BackendEvent, ...]:
        return (
            BackendErrorEvent(
                error_code=BackendErrorCode.RUNTIME_UNAVAILABLE,
            ),
        )

    def resolve_confirmation(
        self,
        *,
        session_id: str,  # noqa: ARG002
        action_group_id: str,  # noqa: ARG002
        approved: bool,  # noqa: ARG002
        reason: str | None = None,  # noqa: ARG002
    ) -> tuple[BackendEvent, ...]:
        return (
            BackendErrorEvent(
                error_code=BackendErrorCode.RUNTIME_UNAVAILABLE,
            ),
        )

    def pause(self, *, session_id: str) -> tuple[BackendEvent, ...]:  # noqa: ARG002
        return (
            BackendErrorEvent(
                error_code=BackendErrorCode.RUNTIME_UNAVAILABLE,
            ),
        )

    def resume(self, *, session_id: str) -> tuple[BackendEvent, ...]:  # noqa: ARG002
        return ()

    def close(self) -> None:
        return None


class SessionGateway:
    """Own session services, streams, settings, and the OpenHands adapter."""

    def __init__(
        self,
        *,
        project: ProjectContext | None = None,
        service_factory: SessionServiceFactory | None = None,
        env: Mapping[str, str] | None = None,
        settings_store: _ModelSettingsStore | None = None,
        action_settings_store: _ActionSettingsStore | None = None,
        artifact_catalog: ModelArtifactCatalog | None = None,
        snapshot_catalog: ModelSnapshotCatalog | None = None,
        model_connections: Sequence[ModelConnection] | None = None,
        model_catalog_service: ModelCatalogService | None = None,
        model_repository: HuggingFaceModelRepository | None = None,
        credential_store: CredentialStore | None = None,
        checkpoint_signer_registry: CheckpointSignerRegistry | None = None,
        checkpoint_signer_factory: Callable[[CheckpointSignerProfile], CheckpointSigner]
        | None = None,
        checkpoint_evidence_factory: Callable[[str], SessionCheckpointEvidence] | None = None,
        external_actions_factory: Callable[[str], ExternalActionAdapter] | None = None,
        mcp_destinations: Sequence[McpDestination] | None = None,
        service_tokens: ServiceTokens | None = None,
        sign_in_revision: Callable[[], int] | None = None,
        service_sign_in_binding: Callable[[], object | None] | None = None,
        bound_service_tokens: Callable[[str, str], tuple[str, object] | None] | None = None,
        platform_planning: PlatformPlanningBinding | None = None,
        subscription_provider: SubscriptionProvider | None = None,
        workspace_inspector: WorkspaceInspector | None = None,
        skill_source_registry: SkillSourceRegistry | None = None,
        parallel_review_preparer: ParallelReviewPreparer | None = None,
        deployment_policy: PolicyProfile | None = None,
        deployment: ProjectDeployment | None = None,
        worker_plan_factory: WorkerPlanFactory | None = None,
        worker_reconciler: WorkerReconciler | None = None,
        backend_id: str = "auto",
    ) -> None:
        prepare_openhands_import()
        if deployment is not None:
            if (
                deployment_policy is not None
                or model_connections is not None
                or mcp_destinations is not None
                or (project is not None and project != deployment.project)
            ):
                raise ValueError(
                    "A deployment binding supplies its own project, policy, model connections "
                    "and MCP destinations"
                )
            project, deployment_policy = deployment.project, deployment.policy
            mcp_destinations = deployment.mcp_destinations
            if deployment.planning is not None:
                if platform_planning is not None or service_tokens is None:
                    raise ValueError(
                        "A deployment's planning service needs the gateway identity and "
                        "no other planning binding"
                    )
                assert deployment.platform_launch is not None
                platform_planning = PlatformPlanningBinding(
                    deployment.platform_launch,
                    HostedPlanningClient(
                        deployment.planning,
                        service_tokens,
                        project_id=deployment.platform_launch.project_id,
                    ),
                )
            model_connections = (*BUILT_IN_MODEL_CONNECTIONS, *deployment.model_connections)
        self._deployment = deployment
        # A manifest change that cannot apply safely stops dispatch until the next start.
        self._deployment_refusal: str | None = None
        self.project = ProjectContext.current() if project is None else project
        if checkpoint_evidence_factory is not None and (
            self.project.protected_state is None or service_factory is not None
        ):
            raise ValueError(
                "Managed checkpoint evidence requires protected state and owned services"
            )
        self._checkpoint_evidence_factory = checkpoint_evidence_factory
        if worker_plan_factory is not None and (
            self.project.protected_state is None
            or service_factory is not None
            or backend_id not in {"auto", "openhands", "openhands-sdk"}
        ):
            raise ValueError(
                "Managed workers require protected state and the native gateway backend"
            )
        if external_actions_factory is not None and (
            self.project.protected_state is None
            or worker_plan_factory is None
            or service_factory is not None
        ):
            raise ValueError("Outside services require protected state and owned native workers")
        if worker_reconciler is not None and worker_plan_factory is None:
            raise ValueError("Worker reconciliation requires managed workers")
        if external_actions_factory is not None and mcp_destinations:
            raise ValueError(
                "Research MCP servers and another outside service cannot share a gateway"
            )
        self._external_actions_factory = external_actions_factory
        # Worker sessions receive planning tools only when no other outside service shares
        # the gateway, and the planning projection reports the same condition. Research
        # services report their own availability from ``worker_available`` below.
        planning_tools_unavailable: McpServerError | None = None
        if worker_plan_factory is None:
            planning_tools_unavailable = McpServerError(
                "mcp-worker-required", "planning tools run only in isolated worker sessions"
            )
        elif external_actions_factory is not None:
            planning_tools_unavailable = McpServerError(
                "mcp-planning-outside-service",
                "planning tools are not offered while the embedding supplies another outside "
                "service",
            )
        self._agent_tool_sessions = planning_tools_unavailable is None
        if platform_planning is not None and self.project.protected_state is None:
            raise ValueError("Platform planning requires protected state")
        self._planning = (
            PlatformPlanning(
                platform_planning,
                journal_path=self.project.state_root / "planning.jsonl",
                contains_file=self.project.contains,
                run_ids=lambda: {str(run.run_id) for run in self.experiment_records().runs},
                agent_tools_unavailable=planning_tools_unavailable,
            )
            if platform_planning is not None
            else None
        )
        self._worker_plan_factory = worker_plan_factory
        self._worker_reconciler = worker_reconciler
        self._worker_sessions: dict[int, ManagedWorkerSession] = {}
        # Sessions whose earlier attempt is being revoked outside the state lock.
        self._reconciling: set[str] = set()
        # Sessions whose earlier attempt awaits observed revocation; no service is cached for
        # them, so no command can take them out of the runtime retry.
        self._unreconciled: set[str] = set()
        self._reconciliation_stopped = Event()
        self._reconciliation: Thread | None = None
        self._project_activity = ProjectActivity(self.project)
        self._operations = GatewayOperations(on_enter=self._project_activity.acquire_existing)
        self.sessions_root = self.project.sessions_dir
        self.env = dict(os.environ if env is None else env)
        self.backend_id = backend_id
        from heartwood.gateway._review_qualification import QUALIFICATION_ENV

        qualification_path = self.env.get(QUALIFICATION_ENV)
        if parallel_review_preparer is not None and qualification_path is not None:
            raise ValueError("Configure only one deployment review evidence source")
        self._review_qualification_path = Path(qualification_path) if qualification_path else None
        self._parallel_review_preparer = parallel_review_preparer or (
            self._qualified_review_preparer if self._review_qualification_path is not None else None
        )
        self._checkpoint_signer_registry_override = checkpoint_signer_registry
        self._checkpoint_signer_registry_cache: CheckpointSignerRegistry | None = None
        self._checkpoint_signer_factory = checkpoint_signer_factory
        # Lock order, outermost first: a session's command lock, model activity, the state lock, the
        # project-configuration lock, a session service's locks, then the stream lock. A
        # backend read and a worker session's command hold neither the state nor the
        # configuration lock, so one session's worker cannot delay another session.
        self._state_lock: AbstractContextManager[object] = RLock()
        self._stream_lock = RLock()
        self._stream_epoch = uuid4().hex
        adapter = select_platform_adapter(self.env)
        self._platform_capabilities = adapter.capabilities()
        self._deployment_policy = deployment_policy
        self.config_store = ProjectConfigStore(
            self.project,
            ProjectConfig(
                platform_id=adapter.adapter_id,
                policy=deployment_policy or adapter.default_policy_profile(),
            ),
            deployment_policy=deployment_policy,
            initialize_project=self._project_activity.initialize,
        )
        self.settings_store = settings_store or ProjectModelSettingsStore(self.config_store)
        # Review can loosen only through state that research-directory content cannot write.
        self.action_settings_store = action_settings_store or (
            ProjectActionSettingsStore(self.config_store)
            if self.project.protected_state is not None
            else LaunchActionSettingsStore()
        )
        self._base_model_connections = (
            BUILT_IN_MODEL_CONNECTIONS if model_connections is None else tuple(model_connections)
        )
        self.model_catalog_service = model_catalog_service or ModelCatalogService(env=self.env)
        self._custom_credential_base_url: str | None = None
        self._provider_effort = ProviderEffortEvidence(
            self.project.state_root / "model-effort.json"
        )
        self._model_connections: dict[str, ModelConnection] = {}
        self._reload_model_connections()
        self.credential_store = credential_store or CredentialStore(
            project_root=self.project.root,
            capabilities=replace(
                self._platform_capabilities,
                credential_backends=tuple(
                    backend
                    for backend in self._platform_capabilities.credential_backends
                    if backend in self.config_store.default.policy.allowed_credential_backends
                ),
            ),
            env=self.env,
            use_system_keyring=env is None,
        )
        self.mcp_servers = McpServerManager(
            config_store=self.config_store,
            credential_store=self.credential_store,
            destinations=() if mcp_destinations is None else mcp_destinations,
            deployment_current=self._mcp_deployment_current,
            service_tokens=service_tokens,
            sign_in_revision=sign_in_revision,
            sign_in_binding=service_sign_in_binding,
            bound_service_tokens=bound_service_tokens,
            # A command-line gateway manages the servers of a deployment whose sessions run
            # in workers; it binds tools to sessions only with a worker of its own.
            worker_available=worker_plan_factory is not None
            or (deployment is not None and deployment.worker is not None),
            project_id=(
                self._planning.launch.project_id
                if self._planning is not None
                else None
                if self.project.project_id is None
                else str(self.project.project_id)
            ),
        )
        # The research service adapter of each worker session, by service identity.
        self._mcp_adapters: dict[int, McpOutsideAdapter] = {}
        self.subscription_provider = subscription_provider or OpenHandsOpenAISubscription()
        self.workspace_inspector = workspace_inspector or WorkspaceInspector(self.project)
        resource_root = _runtime_resource_root()
        local_runtime_resources = resource_root / "images" / "generic" / "local-runtime"
        self.local_models = LocalModelLifecycle(
            project=self.project,
            env=self.env,
            config_store=self.config_store,
            artifact_catalog=artifact_catalog
            or load_model_artifact_catalog(local_runtime_resources / "model-catalog.toml"),
            snapshot_catalog=snapshot_catalog
            or load_model_snapshot_catalog(local_runtime_resources / "snapshots.toml"),
            model_repository=model_repository
            or HuggingFaceModelRepository(token=self.env.get("HF_TOKEN")),
            state_lock=self._state_lock,
            authorize_selection=self._require_permitted_route,
            on_selection_changed=self._reset_services,
            clock=lambda: self._operations.clock(),
            admit_transfer=lambda: self._operations.model_transfer(),
        )
        self.local_model_manager = self.local_models.local_model_manager
        self.model_transfer_manager = self.local_models.model_transfer_manager
        bundled_skills_dir = resource_root / "vendor" / "heartwood-skills" / "skills"
        if skill_source_registry is None:
            try:
                skill_source_registry, _ = configured_skill_source_registry(self.env)
            except SkillCatalogError as error:
                raise SkillSettingsError(str(error)) from error
        self.skill_manager = SkillManager(
            bundled_dir=bundled_skills_dir,
            store=SkillArtifactStore(self.project.skills_dir),
            source_registry=skill_source_registry,
            cache_dir=self.project.cache_dir / "skills",
            audit_path=self.project.audit_dir / "skill-installations.jsonl",
            platform_id=adapter.adapter_id,
        )
        self._specialist_catalog_cache: SpecialistCatalog | None = None
        self._service_factory = service_factory
        self.session_catalog = SessionCatalog(self.sessions_root)
        self._services: dict[str, SessionService] = {}
        # Worker services detached from the cache whose close finishes outside the state lock,
        # with the configuration to restore if that close fails and the session stays owned.
        self._releasing: dict[str, tuple[SessionService, _ServiceConfiguration | None]] = {}
        # Serializes commands to one session; taken before every other gateway lock.
        self._session_command_locks: dict[str, Lock] = {}
        self._session_command_locks_lock = Lock()
        self._service_configurations: dict[str, _ServiceConfiguration] = {}
        self._streams = EventStreamHub(clock=lambda: self._operations.clock())
        self._streaming_text: dict[str, str] = {}
        self._stream_revisions: dict[str, int] = {}
        self._streaming_active: set[str] = set()
        self._streaming_boundary_sequences: dict[str, int] = {}
        self._published_stream_sequences: dict[str, int] = {}
        self._pending_stream_events: dict[str, dict[int, SessionEvent]] = {}

    @gateway_operation
    def start(self) -> None:
        """Initialize SDK modules before concurrent requests enter its import graph."""
        from importlib import import_module

        import_module("openhands.sdk")

    @gateway_operation
    @_serialized_state
    def initialize_project(self, *, interface: InterfaceKind = "web") -> StartupPlanResponse:
        """Confirm the current directory as the project and create private state."""
        self._project_activity.initialize()
        return self.startup_plan(interface=interface)

    def stop(self) -> None:
        """Close admission, drain accepted calls, and stop owned background workers."""
        self._reconciliation_stopped.set()
        self._operations.close_admission()
        self.local_model_manager.request_stop()
        self.model_transfer_manager.request_stop()
        self._operations.wait_for_idle(timeout=5)
        self._streams.close_all()
        errors: list[Exception] = []
        try:
            for close in (
                self.local_model_manager.close,
                self.model_transfer_manager.close,
                self._reset_services,
                self._finish_releases,
            ):
                try:
                    close()
                except Exception as error:
                    errors.append(error)
        finally:
            self.credential_store.clear_process_values()
        if len(errors) == 1:
            raise errors[0]
        if errors:
            raise ExceptionGroup("unable to stop all gateway workers", errors)
        self._project_activity.close()

    @gateway_operation
    def reconcile_workers(self) -> dict[str, str]:
        """Revoke worker attempts that an ended gateway process left unrevoked.

        Returns each session whose attempt remains fenced, with the diagnostic check that
        explains why. Sessions whose revocation was not observed are retried while the
        gateway runs, with backoff, until revocation is observed or the gateway stops.
        """
        unresolved = self._reconcile_workers(None)
        pending = tuple(
            session for session, check in unresolved.items() if check == "worker-revocation"
        )
        if pending and self._reconciliation is None:
            self._reconciliation = Thread(
                target=self._retry_worker_reconciliation,
                args=(pending,),
                daemon=True,
                name="worker-reconciliation",
            )
            self._reconciliation.start()
        return unresolved

    def _retry_worker_reconciliation(self, pending: tuple[str, ...]) -> None:
        delay = _RECONCILIATION_RETRY_SECONDS
        while pending and not self._reconciliation_stopped.wait(delay):
            try:
                with self._operations.enter():
                    unresolved = self._reconcile_workers(pending)
            except GatewayClosedError:
                return
            pending = tuple(
                session for session, check in unresolved.items() if check == "worker-revocation"
            )
            delay = min(delay * 2, _RECONCILIATION_RETRY_MAX_SECONDS)

    def _reconcile_workers(self, session_ids: tuple[str, ...] | None) -> dict[str, str]:
        reconciler = self._worker_reconciler
        if reconciler is None:
            return {}
        unresolved: dict[str, str] = {}
        if session_ids is None:
            with self._state_lock:
                session_ids = tuple(summary.session_id for summary in self.session_catalog.list())
        for session_id in session_ids:
            with self._state_lock:
                # A session this process already serves, or still closes, revokes its own
                # attempt.
                if (
                    session_id in self._services
                    or session_id in self._releasing
                    or session_id in self._reconciling
                ):
                    continue
                try:
                    retained = current_worker_attempt(
                        FileSessionStore(self.sessions_root, session_id).replay_events()
                    )
                    if retained is None or retained.phase == "revoked":
                        self._unreconciled.discard(session_id)
                        continue
                    service = self._default_service(
                        session_id, self._service_configuration(session_id)
                    )
                except Exception:
                    unresolved[session_id] = "worker-revocation"
                    self._unreconciled.add(session_id)
                    continue
                self._reconciling.add(session_id)
            # The control plane is asked without the state lock, so other sessions and
            # settings do not wait for it; commands to this session are refused meanwhile.
            # The service is never cached, so neither a read nor a command reaches it, and
            # a later command starts a replacement only through a new service.
            try:
                service.revoke_worker(reconciler)
            except WorkerControlPlaneError:
                unresolved[session_id] = "worker-control-plane"
            except Exception:
                unresolved[session_id] = "worker-revocation"
            finally:
                with suppress(Exception):
                    self._close_service(service)
                with self._state_lock:
                    self._reconciling.discard(session_id)
                    if unresolved.get(session_id) == "worker-revocation":
                        self._unreconciled.add(session_id)
                    else:
                        self._unreconciled.discard(session_id)
        return unresolved

    @gateway_operation
    def handle(self, command: SessionCommand) -> SessionResult:
        """Handle one command and publish emitted events.

        A command waits while a platform drain decides and is refused after it drained.
        """
        if {"experiment_export", "checkpoint_context"}.intersection(command.payload):
            raise CommandConflictError("Checkpoint bindings must be computed by the gateway")
        with self._operations.command():
            return self._handle_command(command)

    @gateway_operation
    def activity(self) -> GatewayActivity:
        """Report what runs in this gateway, without session or project content."""
        return self._activity_state().report()

    @gateway_operation
    def drain(self, request: GatewayDrainRequest, *, reopen_after: float) -> GatewayDrainResult:
        """Close session command admission if nothing keeps the gateway busy for the request.

        An ``idle`` request drains a gateway that is idle under the project's limits, and
        an ``update`` request one in which no work runs that a stop would end. The check
        and the close are one step: a command either runs before it, and the answer is
        ``busy``, or waits for it and is refused after ``drained``. Admission reopens
        after ``reopen_after`` seconds unless the gateway stops first.
        """

        def busy() -> tuple[DrainReason, ...]:
            state = self._activity_state()
            if request.purpose == "update":
                return state.update_reasons()
            # The request's own check requires the idle limit of an idle drain.
            assert request.idle_limit_seconds is not None
            return state.busy_reasons(
                idle_limit_seconds=request.idle_limit_seconds,
                review_limit_seconds=request.review_limit_seconds,
            )

        status, reasons, reopens = self._operations.drain(busy, reopen_after=reopen_after)
        return GatewayDrainResult(
            status=cast(Literal["drained", "busy"], status),
            reasons=cast(tuple[DrainReason, ...], reasons),
            reopens_at=None if reopens is None else datetime.fromtimestamp(reopens, UTC),
        )

    def _activity_state(self) -> ActivityState:
        signals: list[SessionSignals] = []
        for summary in self.session_catalog.list():
            session_id = summary.session_id
            # Each journal is read under the state lock, as a session read does, so a
            # served session's report is complete and other sessions keep their turn.
            with self._state_lock:
                service = self._services.get(session_id)
                # A worker that still closes or is being revoked can still run its turn.
                served = (
                    service is not None
                    or session_id in self._releasing
                    or session_id in self._reconciling
                )
                events = (
                    FileSessionStore(self.sessions_root, session_id).replay_events()
                    if service is None
                    else service.replay_complete_reports()
                )
            signals.append(session_signals(events, served=served))
        operations = self._operations
        return ActivityState(
            observed_at=operations.clock(),
            drained=operations.drained,
            commands=operations.commands,
            last_command_at=operations.last_command_at,
            sessions=tuple(signals),
            model_transfers=(
                self.local_model_manager.downloading()
                + self.model_transfer_manager.running()
                + operations.imports
            ),
            client_connections=self._streams.connection_count(),
            last_activity_at=max(
                moment
                for moment in (
                    operations.started_at,
                    operations.last_command_end,
                    self._streams.last_closed_at,
                    self.local_model_manager.last_finished_at,
                    self.model_transfer_manager.last_finished_at,
                    operations.last_import_end,
                    *(session.last_event_at for session in signals),
                )
                if moment is not None
            ),
        )

    def _handle_command(self, command: SessionCommand) -> SessionResult:
        """Handle one command; a session's worker answers without the gateway's locks.

        The gateway and configuration locks cover resolving the service and deciding
        availability. A worker session's command runs after they are released, so a
        stalled worker delays no other session or settings call. The model activity
        lease refuses conflicting model changes for either kind of command. Commands to one
        session stay serialized, and a command refused because its service was replaced
        meanwhile, which accepts nothing, is decided again with the current service.
        """
        command_kind = str(command.kind)
        starting_workflow = (
            command_kind == CommandKind.WORKFLOW.value and command.payload.get("action") == "start"
        )
        if command_kind == CommandKind.AUDIT_EXPORT.value or starting_workflow:
            # An audit export and a workflow start run no turn: they record the export, or a
            # workflow in a session without other history, or a refusal. Like the commands
            # below, they wait a bounded time for an earlier worker's service to close. A
            # workflow start also replaces a revoked worker's service first, and a session
            # that cannot continue refuses it.
            for attempt in range(_COMMAND_ATTEMPTS):
                self._await_release(command.session_id)
                with self._state_lock, self.config_store.locked():
                    try:
                        if starting_workflow:
                            self._ensure_session_locked(command.session_id)
                            stored = self._admit_stored_locked(command)
                            if stored is not None:
                                return stored
                            self._require_records_free_locked(command.session_id)
                        return self._handle_stored_command(
                            command, starting_workflow=starting_workflow
                        )
                    except _SessionReleasingError:
                        if attempt + 1 < _COMMAND_ATTEMPTS:
                            continue
                        raise
            raise AssertionError("unreachable")  # pragma: no cover
        with (
            self._session_commands(command.session_id),
            self.config_store.model_activity(session_id=command.session_id),
        ):
            for attempt in range(_COMMAND_ATTEMPTS):
                self._await_release(command.session_id)
                reconciled = self._reconcile_before_lock(command.session_id)
                with ExitStack() as locks:
                    locks.enter_context(self._state_lock)
                    locks.enter_context(self.config_store.locked())
                    try:
                        admitted = self._admit_command_locked(command, reconciled)
                    except _SessionReleasingError:
                        if attempt + 1 < _COMMAND_ATTEMPTS:
                            continue
                        raise
                    if isinstance(admitted, SessionResult):
                        return admitted
                    service, unavailable_reason, state_reconciled, streaming = admitted
                    if id(service) in self._worker_sessions:
                        locks.close()
                    try:
                        result = (
                            service.handle(command, reconcile_before_command=not state_reconciled)
                            if unavailable_reason is None
                            else service.handle(
                                command,
                                unavailable_reason=unavailable_reason,
                                retained_dispatch_refusal=self._deployment_refusal,
                                reconcile_before_command=not state_reconciled,
                            )
                        )
                    except Exception as error:
                        self._end_command_stream(command.session_id, streaming)
                        replaced = (
                            isinstance(error, RuntimeError)
                            and self._services.get(command.session_id) is not service
                            and service.store.command_record(command.command_id) is None
                        )
                        if replaced and attempt + 1 < _COMMAND_ATTEMPTS:
                            continue
                        raise
                    if result.replayed:
                        if streaming == "started":
                            with self._stream_lock:
                                self._streaming_active.discard(command.session_id)
                    else:
                        self._publish_committed_events(
                            session_id=command.session_id, events=result.events
                        )
                    return result
        raise AssertionError("unreachable")  # pragma: no cover

    def _await_release(self, session_id: str) -> None:
        """Wait, holding no gateway lock, a bounded time for the session's earlier worker."""
        with self._state_lock:
            self._settle_releases_locked()
            released = self._releasing.get(session_id)
            worker = None if released is None else self._worker_sessions.get(id(released[0]))
        if worker is not None:
            worker.wait_closed(_RELEASE_WAIT_SECONDS)

    @contextmanager
    def _session_commands(self, session_id: str) -> Iterator[None]:
        with self._session_command_locks_lock:
            lock = self._session_command_locks.setdefault(session_id, Lock())
        with lock:
            yield

    def _admit_command_locked(
        self, command: SessionCommand, reconciled: SessionService | None
    ) -> SessionResult | tuple[SessionService, str | None, bool, str | None]:
        """Resolve the live service and the command's availability under the state lock.

        A command a fatal session state refuses is recorded here with a storage service.
        Otherwise this returns the service, the refusal reason, whether the service was
        reconciled, and whether the command started streaming transient text.
        """
        command_kind = str(command.kind)
        self._ensure_session_locked(command.session_id)
        deployment_refusal = (
            self._deployment_change_refusal() if command_kind in _DISPATCH_COMMANDS else None
        )
        stored = self._admit_stored_locked(command)
        if stored is not None:
            return stored
        service = self._service(command.session_id)
        all_events = self._reconciled_session_events(
            session_id=command.session_id, service=service, reconciled=reconciled
        )
        with self._stream_lock:
            projection = self._snapshot_from_events_locked(
                session_id=command.session_id, all_events=all_events
            ).projection
            unavailable_reason = deployment_refusal or (
                command_unavailable_reason(projection, command_kind)
                if command_kind in _PROJECTED_COMMANDS
                else None
            )
            streaming: str | None = None
            if unavailable_reason is None and command_kind in _STREAMING_COMMANDS:
                streaming = (
                    "continued" if command.session_id in self._streaming_active else "started"
                )
                self._streaming_active.add(command.session_id)
        # A first read skipped under the lock is the service's own to perform.
        state_reconciled = service is reconciled or self._read_under_lock(service)
        return service, unavailable_reason, state_reconciled, streaming

    def _admit_stored_locked(self, command: SessionCommand) -> SessionResult | None:
        """Replace a revoked worker's service, and record a command the session cannot run.

        Only a command replaces a revoked worker's service; a read keeps it. It is replaced
        first, so a session the revoked worker left unable to continue records its refusal
        without that service, whose backend this closes. A service whose close already
        failed still owns the session's records, so such a session records the refusal with
        it instead of retrying the close; any other command retries the close. Returns the
        recorded result of a command that a session which cannot continue refuses, or the
        withdrawal it admits.
        """
        revoked = self._worker_revoked(command.session_id)
        close_failed = (
            revoked and self._worker_sessions[id(self._services[command.session_id])].close_failed
        )
        if revoked and not close_failed:
            self._retire_service_locked(command.session_id)
        command_kind = str(command.kind)
        unrecoverable = False
        if command_kind in _UNRECOVERABLE_CHECKED_COMMANDS:
            persisted_events = FileSessionStore(
                self.sessions_root, command.session_id
            ).replay_events()
            persisted_projection = project_session(persisted_events, session_id=command.session_id)
            unrecoverable = (
                persisted_projection.lifecycle.status == SessionLifecycle.ERROR
                and not persisted_projection.lifecycle.can_steer
            )
        if not unrecoverable:
            if close_failed:
                self._retire_service_locked(command.session_id)
            return None
        # A session that cannot continue is never given a worker: a refusal, and the
        # withdrawal it still admits, which sends nothing, are recorded by its cached service
        # or by a service without a backend, once no other owner holds the session's records.
        self._require_records_free_locked(command.session_id)
        return self._handle_stored_command(
            command,
            unavailable_reason=_unrecoverable_refusal(
                persisted_events, persisted_projection, command_kind
            ),
            unrecoverable=True,
        )

    def _require_records_free_locked(self, session_id: str) -> None:
        """Refuse, as retryable, while an earlier worker's revocation is not yet observed.

        Until then a reconciliation or a closing service holds the session's records, or
        the session waits for the sandbox control plane to answer.
        """
        if session_id in self._unreconciled:
            raise SessionRecoveryError(
                f"session {session_id} waits for revocation of a worker an earlier gateway left; "
                "retry once the sandbox control plane answers"
            )
        self._refuse_while_held_locked(session_id)

    def _refuse_while_held_locked(self, session_id: str) -> None:
        """Refuse, as retryable, while a reconciliation or a closing service holds the records."""
        if session_id in self._reconciling:
            raise SessionRecoveryError(
                f"session {session_id} is revoking a worker an earlier gateway left; retry shortly"
            )
        self._settle_releases_locked()
        if session_id in self._releasing:
            raise _SessionReleasingError(session_id)

    def _ensure_session_locked(self, session_id: str) -> None:
        self._project_activity.initialize()
        if session_id == DEFAULT_SESSION_ID:
            self.session_catalog.default()
        else:
            self.session_catalog.ensure(session_id)

    def _end_command_stream(self, session_id: str, streaming: str | None) -> None:
        if streaming != "started":
            return
        with self._stream_lock:
            self._streaming_active.discard(session_id)
            if self._streaming_text.pop(session_id, None) is not None:
                self._advance_stream_revision(session_id)
                self._streams.notify(session_id=session_id)

    def _handle_stored_command(
        self,
        command: SessionCommand,
        *,
        starting_workflow: bool = False,
        unavailable_reason: str | None = None,
        unrecoverable: bool = False,
    ) -> SessionResult:
        """Handle a command that only reads or writes durable state, under the state lock.

        Only a session that cannot continue binds a storage service to the deployment's
        trusted records, which a withdrawal and an expiry it records require.
        """
        self._ensure_session_locked(command.session_id)
        # A service whose deferred close failed is cached again here and records the command.
        self._refuse_while_held_locked(command.session_id)
        service = self._services.get(command.session_id)
        storage_service = service is None
        close_service = False
        if service is None:
            service = self._storage_service(command.session_id, checkpoint_evidence=unrecoverable)
            if self._worker_plan_factory is not None:
                # This gateway launches workers, so a revoked one does not refuse the command.
                service.admit_worker_replacement()
        try:
            # Earlier durable events are published before the command's own.
            self._publish_committed_events(
                session_id=command.session_id, events=service.replay_events()
            )
            result = (
                service.handle(command, reconcile_before_command=True)
                if unavailable_reason is None
                else service.handle(
                    command,
                    unavailable_reason=unavailable_reason,
                    retained_dispatch_refusal=unavailable_reason,
                    reconcile_before_command=True,
                )
            )
            if not result.replayed:
                self._publish_committed_events(session_id=command.session_id, events=result.events)
            if (
                starting_workflow
                and not result.replayed
                and any(event.kind == EventKind.WORKFLOW_UPDATED for event in result.events)
            ):
                # The next service must construct its SDK with the persisted
                # workflow's structured finish contract, not a cached default.
                close_service = True
            return result
        finally:
            if storage_service:
                service.close(record_closure=False)
            elif close_service:
                self._close_service(service)
                if self._services.get(command.session_id) is service:
                    self._services.pop(command.session_id, None)
                    self._service_configurations.pop(command.session_id, None)

    @gateway_operation
    def sessions(self) -> SessionListResponse:
        """Return persisted sessions ordered by recent activity."""
        return api_response(
            SessionListResponse,
            {"sessions": [summary.safe_dict() for summary in self.session_catalog.list()]},
        )

    @gateway_operation
    def create_session(self, title: str | None = None) -> SessionSummaryResponse:
        """Create and return one empty session."""
        self._project_activity.initialize()
        return api_response(SessionSummaryResponse, self.session_catalog.create(title).safe_dict())

    @gateway_operation
    def default_session(self) -> SessionSummaryResponse:
        """Return the shared first session, creating it when needed."""
        self._project_activity.initialize()
        return api_response(SessionSummaryResponse, self.session_catalog.default().safe_dict())

    @gateway_operation
    def session(self, session_id: str) -> SessionSummaryResponse:
        """Return one persisted session summary."""
        return api_response(
            SessionSummaryResponse,
            self.session_catalog.get(session_id).safe_dict(),
        )

    @gateway_operation
    def rename_session(self, session_id: str, title: str) -> SessionSummaryResponse:
        """Rename one persisted session."""
        return api_response(
            SessionSummaryResponse,
            self.session_catalog.rename(session_id, title).safe_dict(),
        )

    @gateway_operation
    def audit_export(self, session_id: str) -> AuditExportResponse:
        """Return a generated scrubbed audit export for browser delivery."""
        self.session_catalog.get(session_id)
        store = FileSessionStore(self.sessions_root, session_id)
        try:
            content = store.read_audit_export()
        except (DurableFileError, OSError) as error:
            msg = f"audit export is not available for session: {session_id}"
            raise SessionCatalogError(msg) from error
        return api_response(
            AuditExportResponse,
            {
                "filename": f"{session_id}-audit.jsonl",
                "content": content,
            },
        )

    @gateway_operation
    def verify_audit(self, session_id: str) -> AuditVerification:
        """Fully verify the paired session and audit history."""
        self.session_catalog.get(session_id)
        _content, verification = FileSessionStore(
            self.sessions_root,
            session_id,
        ).verified_audit_export()
        return verification

    @gateway_operation
    def copy_audit_export(self, session_id: str, output: Path) -> Path:
        """Write a generated export to a caller-selected non-state path safely."""
        resolved = self._resolve_audit_path(output, label="copy destination")
        if resolved == self.project.state_root or self.project.state_root in resolved.parents:
            raise ProjectStateError("audit copies cannot overwrite private Heartwood state")
        content = self.audit_export(session_id)["content"]
        try:
            write_private_text_atomic(resolved, content, secure_parent=False)
        except (DurableFileError, OSError) as error:
            raise ProjectStateError("unable to write the audit copy safely") from error
        return resolved

    @gateway_operation
    @_serialized_state
    def create_audit_checkpoint(
        self,
        *,
        session_id: str,
        output: Path,
        deployment_id: str,
        retention_policy_id: str,
        retain_until: str,
        include_experiments: bool = False,
    ) -> AuditCheckpointVerification:
        """Generate and sign an authoritative export outside the agent project."""
        resolved_output = self._deployment_owned_path(output, label="checkpoint output")
        if resolved_output.exists() or resolved_output.is_symlink():
            raise ProjectStateError("audit checkpoint output already exists")
        profile = self.active_checkpoint_signer()
        signer = (
            profile.signer()
            if self._checkpoint_signer_factory is None
            else profile.validating_signer(self._checkpoint_signer_factory(profile))
        )
        snapshot = self.export_experiments().jsonl if include_experiments else None
        payload: dict[str, JsonValue] = {}
        if snapshot is not None:
            binding = ExperimentExportBinding.from_content(snapshot.encode("utf-8"))
            payload["experiment_export"] = cast(
                dict[str, JsonValue], binding.model_dump(mode="json")
            )
        self._handle_command(
            SessionCommand(
                command_id=f"audit-checkpoint-{uuid4().hex}",
                session_id=session_id,
                kind=CommandKind.AUDIT_EXPORT,
                actor_id=OPERATOR_ACTOR,
                created_at=(
                    datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")
                ),
                payload=payload,
            )
        )
        content = self.audit_export(session_id)["content"]
        return create_audit_checkpoint(
            audit_content=content,
            session_id=session_id,
            output=resolved_output,
            deployment_id=deployment_id,
            retention_policy_id=retention_policy_id,
            retain_until=retain_until,
            signer=signer,
            experiment_content=snapshot,
        )

    @gateway_operation
    def checkpoint_signers(self) -> tuple[CheckpointSignerProfile, ...]:
        """Return deployment-approved signer profiles without resolving credentials."""
        return self._checkpoint_signer_registry().profiles

    @gateway_operation
    def default_checkpoint_signer(self) -> CheckpointSignerProfile:
        """Return the deployment-owned default without changing project selection."""
        return self._checkpoint_signer_registry().profile()

    @gateway_operation
    def active_checkpoint_signer(self) -> CheckpointSignerProfile:
        """Resolve the project selection or deployment-owned default profile."""
        config = self.config_store.load()
        return self._permitted_checkpoint_signer(
            config.audit_settings.signer_profile, config.policy
        )

    @gateway_operation
    def select_checkpoint_signer(self, profile_id: str | None) -> CheckpointSignerProfile:
        """Persist a project selection after deployment-registry and policy validation."""
        profile = self._permitted_checkpoint_signer(profile_id, self.config_store.load().policy)
        self.config_store.select_checkpoint_signer(profile_id)
        return profile

    def _permitted_checkpoint_signer(
        self, profile_id: str | None, policy: PolicyProfile
    ) -> CheckpointSignerProfile:
        permitted = policy.allowed_checkpoint_signer_profiles
        if profile_id is None and permitted is not None and len(permitted) == 1:
            # A policy that fixes one signer replaces the registry default.
            profile_id = permitted[0]
        profile = self._checkpoint_signer_registry().profile(profile_id)
        if permitted is not None and profile.profile_id not in permitted:
            raise CheckpointSignerError(
                "the deployment policy does not permit this checkpoint signer profile"
            )
        return profile

    @gateway_operation
    def verify_audit_checkpoint(
        self,
        *,
        bundle: Path,
        public_key: Path | None = None,
    ) -> AuditCheckpointVerification:
        """Verify an authoritative export with a deployment-owned public key."""
        resolved_bundle = self._deployment_owned_path(bundle, label="checkpoint bundle")
        profile = self.active_checkpoint_signer() if public_key is None else None
        key = profile.trusted_public_key if profile is not None else public_key
        if key is None:  # pragma: no cover - branch is constrained above
            raise ProjectStateError("trusted public key is unavailable")
        resolved_key = self._deployment_owned_path(key, label="trusted public key")
        verification = verify_audit_checkpoint(
            bundle=resolved_bundle,
            public_key=resolved_key,
        )
        if profile is not None:
            profile.validate_signature(verification.checkpoint.signature)
        return verification

    def _checkpoint_signer_registry(self) -> CheckpointSignerRegistry:
        if self._checkpoint_signer_registry_cache is not None:
            return self._checkpoint_signer_registry_cache
        registry = self._checkpoint_signer_registry_override or discover_checkpoint_signer_registry(
            self.env
        )
        if registry.source is not None:
            self._deployment_owned_path(registry.source, label="signer registry")
        for profile in registry.profiles:
            if profile.trusted_ca_bundle is not None:
                self._deployment_owned_path(profile.trusted_ca_bundle, label="signer CA bundle")
            self._deployment_owned_path(
                profile.trusted_public_key,
                label="trusted public key",
            )
            if profile.authorization_token_file is not None:
                self._deployment_owned_path(
                    profile.authorization_token_file,
                    label="signer authorization token",
                )
        self._checkpoint_signer_registry_cache = registry
        return registry

    def _deployment_owned_path(self, path: Path, *, label: str) -> Path:
        resolved = self._resolve_audit_path(path, label=label)
        if resolved == self.project.root or self.project.root in resolved.parents:
            raise ProjectStateError(f"audit {label} must be outside the Heartwood project")
        return resolved

    @staticmethod
    def _resolve_audit_path(path: Path, *, label: str) -> Path:
        expanded = path.expanduser()
        absolute = expanded if expanded.is_absolute() else Path.cwd() / expanded
        if absolute.is_symlink():
            raise ProjectStateError(f"audit {label} must not be a symbolic link")
        try:
            resolved = absolute.resolve()
        except (OSError, RuntimeError) as error:
            raise ProjectStateError(f"audit {label} is unavailable") from error
        return resolved

    @gateway_operation
    def workspace_tree(
        self,
        *,
        path: str = ".",
        depth: int | None = None,
    ) -> WorkspaceTreeResponse:
        """Return the bounded project tree shared by every interface."""
        self._project_activity.initialize()
        return self.workspace_inspector.tree(path, depth=depth)

    @gateway_operation
    def workspace_file(self, *, path: str) -> WorkspaceFileResponse:
        """Return one bounded read-only project file."""
        self._project_activity.initialize()
        return self.workspace_inspector.file(path)

    @gateway_operation
    def workspace_changes(self, *, session_id: str) -> WorkspaceChangesResponse:
        """Return Git or structured session-derived project changes."""
        projection = self.session_projection(session_id=session_id)
        return self.workspace_inspector.changes(projection)

    @gateway_operation
    def workspace_diff(
        self,
        *,
        session_id: str,
        path: str,
    ) -> WorkspaceDiffResponse:
        """Return one bounded project diff."""
        projection = self.session_projection(session_id=session_id)
        return self.workspace_inspector.diff(projection, path)

    @gateway_operation
    @_serialized_state
    def replay_events(
        self,
        *,
        session_id: str,
        after_sequence: int | None = None,
    ) -> tuple[SessionEvent, ...]:
        """Replay persisted events for a session."""
        self._project_activity.initialize()
        events = FileSessionStore(self.sessions_root, session_id).replay_events()
        return (
            events
            if after_sequence is None
            else tuple(event for event in events if event.sequence > after_sequence)
        )

    @gateway_operation
    def session_projection(self, *, session_id: str) -> SessionProjection:
        """Return the sole interface projection for one session."""
        return self._session_snapshot(session_id=session_id).projection

    @gateway_operation
    def wait_for_session_idle(self, *, session_id: str, timeout: float = 0) -> bool:
        """Observe a settled session before evaluating it or admitting a new stage.

        Waiting holds neither gateway nor session command locks, so a concurrent
        pause remains available. Replacing the service invalidates this observation.
        """
        with self._state_lock:
            service = self._service(session_id)
        if not service.wait_for_idle(timeout):
            return False
        reconciled = self._reconcile_before_lock(session_id)
        with self._state_lock:
            if self._services.get(session_id) is not service or not service.wait_for_idle(0):
                return False
            if reconciled is not service:
                service.reconcile()
            return True

    @gateway_operation
    @_serialized_state
    def evaluation_observation(self, *, session_id: str) -> EvaluationRuntimeObservation:
        """Capture the session's client runtime, distinct from declared server metadata."""
        return self._evaluation_observation(self._service(session_id))

    @gateway_operation
    @_serialized_state
    def bind_evaluation_observer(
        self, *, session_id: str
    ) -> Callable[[str], EvaluationRuntimeObservation]:
        """Bind a read-only observer for admission callbacks in an already owned session.

        Calling the returned reader does not acquire gateway or session command
        locks. Replacing or closing the service revokes it; observation neither
        acquires ownership nor grants authority to execute work.
        """
        service = self._service(session_id)

        return self._owned_evaluation_observer(session_id, service)

    def _owned_evaluation_observer(
        self, session_id: str, service: SessionService
    ) -> Callable[[str], EvaluationRuntimeObservation]:
        """Construct an observation capability without acquiring locks or session ownership."""

        def owned() -> bool:
            return self._services.get(session_id) is service and service.store.owns_writer

        if not owned():
            raise ValueError("Runtime observation requires an owned session")

        def observe(requested_session_id: str) -> EvaluationRuntimeObservation:
            if requested_session_id != session_id or not owned():
                raise ValueError("Runtime observation no longer owns the requested session")
            result = self._evaluation_observation(service)
            if not owned():
                raise ValueError("Session ownership changed during runtime observation")
            return result

        return observe

    def _qualified_review_preparer(
        self, run: WorkflowRun, snapshot: ReviewSnapshot, session_id: str, now: datetime
    ) -> ParallelReviewPlan:
        """Reassess deployment evidence without reentering gateway or native agent locks."""
        from heartwood.gateway._review_qualification import (
            load_review_qualifications,
            qualified_review_plan,
        )

        service = self._services.get(session_id)
        path = self._review_qualification_path
        if service is None or path is None:
            raise ValueError("Qualified review requires its owned runtime and deployment evidence")
        observe = self._owned_evaluation_observer(session_id, service)
        runtime = observe(session_id)
        result = qualified_review_plan(
            evidence=load_review_qualifications(path, project_root=self.project.root),
            project_root=self.project.root,
            run=run,
            snapshot=snapshot,
            session_id=session_id,
            runtime=runtime,
            now=now,
        )
        if observe(session_id) != runtime:
            raise ValueError("Review runtime changed while reading deployment evidence")
        return result

    @staticmethod
    def _evaluation_observation(service: SessionService) -> EvaluationRuntimeObservation:
        """Read one service's actual configuration without entering gateway state machinery."""
        from heartwood.gateway._openhands_sdk import OpenHandsSdkBackend

        policy = json.dumps(
            service.policy_profile.model_dump(mode="json"), sort_keys=True, separators=(",", ":")
        )
        digest = hashlib.sha256(policy.encode()).hexdigest()
        backend = service.backend
        if isinstance(backend, OpenHandsSdkBackend):
            return backend.evaluation_observation(
                platform=service.platform_adapter.adapter_id,
                policy_fingerprint=digest,
                action_review=service.action_review_mode(),
            )
        return EvaluationRuntimeObservation(
            backend=backend.backend_id,
            source=(
                "deterministic"
                if isinstance(backend, DeterministicAgentBackend)
                else "unconfigured"
                if isinstance(backend, _UnconfiguredAgentBackend)
                else "injected"
            ),
            request_model=None,
            openhands_version=None,
            model_options_fingerprint=None,
            platform=service.platform_adapter.adapter_id,
            policy_fingerprint=digest,
            action_review=service.action_review_mode(),
        )

    @gateway_operation
    def research_workflows(self) -> WorkflowCatalog:
        """Return maintained workflow choices and runtime support without starting work."""
        from heartwood.gateway._research_evaluation import ResearchStageEvaluator

        return ResearchStageEvaluator.catalog()

    @gateway_operation
    def verification_environment(self, *, python: str | None = None) -> PythonEnvironmentSnapshot:
        """Inspect server Python or an explicitly selected interpreter, without project writes."""
        from heartwood.gateway.python_environment import inspect_verification_environment

        if python is None:
            return inspect_verification_environment()
        executable = Path(python).expanduser()
        if not executable.is_absolute():
            executable = self.project.root / executable
        return inspect_verification_environment(executable)

    @gateway_operation
    @_serialized_state
    def prepare_research_review(self, artifacts: Mapping[str, str]) -> ReviewSnapshot:
        """Capture explicitly selected review context without model work or state mutation."""
        from heartwood.gateway._research_review import ResearchReviewEvaluator

        return ResearchReviewEvaluator(self.workspace_inspector).prepare(artifacts)

    @gateway_operation
    @_serialized_state
    def assess_research_review(
        self, snapshot: ReviewSnapshot, submissions: Sequence[ReviewSubmission]
    ) -> ReviewAssessment:
        """Independently assess associated reviewer proposals without authorizing corrections."""
        from heartwood.gateway._research_review import ResearchReviewEvaluator

        return ResearchReviewEvaluator(self.workspace_inspector).assess(snapshot, submissions)

    @gateway_operation
    @_serialized_state
    def prepare_research_correction(
        self, review: ResearchReviewRun, *, output_directory: str
    ) -> ReviewCorrectionPlan:
        """Declare fresh outputs for verified defects; do not allocate or authorize execution."""
        from heartwood.gateway._research_review import ResearchReviewEvaluator

        return ResearchReviewEvaluator(self.workspace_inspector).prepare_correction(
            review, output_directory=output_directory
        )

    @gateway_operation
    @_serialized_state
    def assess_research_correction(
        self, review: ResearchReviewRun, plan: ReviewCorrectionPlan
    ) -> ReviewCorrectionAssessment:
        """Recheck declared correction bytes without attesting execution or scientific validity."""
        from heartwood.gateway._research_review import ResearchReviewEvaluator

        return ResearchReviewEvaluator(self.workspace_inspector).assess_correction(review, plan)

    @gateway_operation
    def usage_summary(self) -> ProjectUsageSummary:
        """Return content-free usage counts after verifying every session's history."""
        from heartwood.gateway._usage_summary import project_usage_summary

        return project_usage_summary(
            self.project, platform_id=self._platform_capabilities.platform_id
        )

    @gateway_operation
    @_serialized_state
    def experiment_records(self) -> ExperimentCollection:
        """Synchronize committed stage records and query the shared project provenance store."""
        store = self._experiment_store()
        if store is None:
            return ExperimentCollection()
        return ExperimentCollection(runs=store.runs())

    @gateway_operation
    @_serialized_state
    def export_experiments(self) -> ExperimentExport:
        """Return a verified scientific export without model work or new observations."""
        store = self._experiment_store()
        content = store.export() if store is not None else b""
        return ExperimentExport(sha256=hashlib.sha256(content).hexdigest(), jsonl=content.decode())

    @gateway_operation
    def planning(self) -> PlanningProjection:
        """Return plans, platform estimates, budget observations and planning outcomes.

        Planning holds no gateway state lock, so a slow platform delays no other operation.
        """
        if self._planning is None:
            return not_offered_projection()
        return self._planner().projection()

    @gateway_operation
    def refresh_planning(self) -> PlanningProjection:
        """Discover the platform's planning capabilities and read its current budgets."""
        planner = self._planner()
        planner.refresh()
        return planner.projection()

    @gateway_operation
    def record_plan_prediction(self, prediction: WorkloadPrediction) -> PlanningProjection:
        """Record one immutable workload prediction revision for the launch context."""
        planner = self._planner()
        planner.record_prediction(prediction)
        return planner.projection()

    @gateway_operation
    def request_plan_estimate(self, request: PlanningEstimateRequest) -> PlanningProjection:
        """Ask the platform to estimate a recorded prediction; nothing is reserved or run."""
        planner = self._planner()
        planner.request_estimate(request)
        return planner.projection()

    @property
    @gateway_operation
    def platform_planning(self) -> PlatformPlanning | None:
        """Return the planning state an embedding links reviewed proposals and records to."""
        return self._planning

    def _planner(self) -> PlatformPlanning:
        if self._planning is None:
            raise PlanningNotOfferedError("Platform planning is not offered by this deployment")
        self._project_activity.initialize()
        return self._planning

    def _experiment_store(self) -> ExperimentStore | None:
        from heartwood.core_adapter.workflow_provenance import workflow_experiment_events

        if not self.project.state_exists():
            return None
        self._project_activity.initialize()
        store = ExperimentStore(self.project.state_root / "experiments.jsonl")
        store.synchronize(
            record
            for summary in sorted(self.session_catalog.list(), key=lambda item: item.session_id)
            for record in workflow_experiment_events(
                FileSessionStore(self.sessions_root, summary.session_id).replay_events()
            )
        )
        return store

    @gateway_operation
    @_serialized_state
    def prepare_research_workflow(
        self, workflow_id: str, *, inputs: Mapping[str, str], output_directory: str
    ) -> WorkflowProjectBinding:
        """Bind project-local workflow inputs without starting model or tool work."""
        from heartwood.gateway._research_evaluation import ResearchStageEvaluator

        return ResearchStageEvaluator(self.workspace_inspector).prepare(
            workflow_id, inputs=inputs, output_directory=output_directory
        )

    @gateway_operation
    @_serialized_state
    def evaluate_research_stage(
        self,
        binding: WorkflowProjectBinding,
        stage_id: str,
        *,
        model_status: WorkflowOutcomeStatus | None,
    ) -> WorkflowStageEvaluation:
        """Evaluate current artifacts without granting stage or tool approval."""
        from heartwood.gateway._research_evaluation import ResearchStageEvaluator

        return ResearchStageEvaluator(self.workspace_inspector).evaluate(
            binding, stage_id, model_status=model_status
        )

    @gateway_operation
    @_serialized_state
    def persisted_session_projection(self, *, session_id: str) -> SessionProjection:
        """Project committed Heartwood events without reconciling OpenHands state."""
        with self._stream_lock:
            self._project_activity.initialize()
            events = FileSessionStore(self.sessions_root, session_id).replay_events()
            return project_session(
                events,
                session_id=session_id,
                streaming_text=self._streaming_text.get(session_id, ""),
                stream_epoch=self._stream_epoch,
                stream_revision=self._stream_revisions.get(session_id, 0),
                parallel_reviews_available=self._parallel_review_preparer is not None,
                session_end=self._session_end(),
            )

    @gateway_operation
    def session_snapshot(
        self,
        *,
        session_id: str,
        after_sequence: int | None = None,
    ) -> GatewaySessionSnapshot:
        """Return events and projection from one serialized gateway snapshot."""
        return self._session_snapshot(
            session_id=session_id,
            after_sequence=after_sequence,
        )

    @gateway_operation
    def settled_session_snapshot(
        self, *, session_id: str, after_sequence: int | None = None
    ) -> GatewaySessionSnapshot | None:
        """Read the owning gateway's journal after command and final callback publication."""
        with self._session_command_locks_lock:
            command_lock = self._session_command_locks.get(session_id)
        if command_lock is None:
            raise SessionRecoveryError("No locally owned session run")
        if not command_lock.acquire(blocking=False):
            return None
        try:
            with self._state_lock:
                service = self._services.get(session_id)
                if service is None or not service.store.owns_writer:
                    raise SessionRecoveryError("No locally owned session run")
                if not service.wait_for_idle(0):
                    return None
                return self._snapshot_from_events_locked(
                    session_id=session_id,
                    all_events=service.replay_complete_reports(),
                    after_sequence=after_sequence,
                )
        finally:
            command_lock.release()

    @gateway_operation
    def websocket(
        self,
        *,
        session_id: str,
        after_sequence: int | None = None,
    ) -> GatewayEventStream:
        """Connect an event stream with replay."""
        with self._reconciled_session(session_id) as all_events, self._stream_lock:
            snapshot = self._snapshot_from_events_locked(
                session_id=session_id,
                all_events=all_events,
                after_sequence=after_sequence,
            )
            return self._streams.connect(
                session_id=session_id,
                replay_events=snapshot.events,
            )

    @gateway_operation
    def open_event_stream(
        self,
        *,
        session_id: str,
        after_sequence: int | None = None,
    ) -> tuple[GatewayEventStream, GatewaySessionSnapshot]:
        """Connect a stream and capture its first coherent snapshot atomically."""
        with self._reconciled_session(session_id) as all_events, self._stream_lock:
            snapshot = self._snapshot_from_events_locked(
                session_id=session_id,
                all_events=all_events,
                after_sequence=after_sequence,
            )
            stream = self._streams.connect(
                session_id=session_id,
                initial_changed=False,
            )
            return stream, snapshot

    @gateway_operation
    def model_settings(self) -> ModelSettingsResponse:
        """Return API-safe settings, connections, and advanced presets."""
        settings = self.settings_store.load()
        config = self.config_store.load()
        credential_env = self._credential_environment(strict=False)
        credential_bindings = sorted(self._credential_binding_ids())
        safe_settings = settings.safe_dict(credential_env)
        profiles = safe_settings.get("profiles", [])
        has_subscription_profile = isinstance(profiles, list) and any(
            isinstance(profile, dict) and profile.get("auth_type") == "subscription"
            for profile in profiles
        )
        has_subscription_connection = any(
            connection.protocol == "subscription" for connection in self._model_connections.values()
        )
        subscription_status = (
            self._subscription_credential_status()
            if has_subscription_profile or has_subscription_connection
            else None
        )
        if isinstance(profiles, list):
            for profile in profiles:
                if isinstance(profile, dict) and profile.get("auth_type") == "subscription":
                    profile["credential_status"] = subscription_status
        credential_isolation = self._credential_isolation(
            settings,
            model_source=config.model_source,
        )
        data_handling = self._route_data_handling(settings)
        try:
            active = settings.profile()
        except ModelSettingsError:
            active = None
        return api_response(
            ModelSettingsResponse,
            {
                **safe_settings,
                "reasoning_effort": (
                    None
                    if active is None
                    else reasoning_effort_projection(
                        active,
                        self._model_connections.values(),
                        self._provider_effort.native_efforts,
                    )
                ),
                "model_source": config.model_source,
                "source_options": [
                    option.safe_dict(selected=option.source_id == config.model_source)
                    for option in model_source_options(self.env)
                ],
                "connections": [
                    self._safe_connection(connection, credential_env, subscription_status)
                    for connection in sorted(
                        self._model_connections.values(),
                        key=lambda connection: connection.presentation_order,
                    )
                ],
                "presets": [preset.safe_dict() for preset in MODEL_PRESETS],
                "credential_store": self.credential_store.availability().safe_dict(),
                "credential_bindings": [
                    self.credential_store.status(binding).safe_dict()
                    for binding in credential_bindings
                ],
                "credential_isolation": credential_isolation.safe_dict(),
                **_data_handling_fields(data_handling),
            },
        )

    @gateway_operation
    def credential_settings(self) -> CredentialSettingsResponse:
        """Return non-secret credential storage and binding state."""
        bindings = sorted(self._credential_binding_ids())
        return api_response(
            CredentialSettingsResponse,
            {
                "store": self.credential_store.availability().safe_dict(),
                "bindings": [
                    self.credential_store.status(binding).safe_dict() for binding in bindings
                ],
            },
        )

    @gateway_operation
    @_serialized_state
    def forget_credential(self, connection_id: str) -> CredentialSettingsResponse:
        """Forget the process and persisted token for one model connection."""
        connection = self._model_connections.get(connection_id)
        if connection is None:
            raise ModelCatalogError(f"unknown model connection: {connection_id}")
        if connection.protocol == "subscription":
            try:
                self.subscription_provider.logout()
            except SubscriptionError as error:
                raise ModelCatalogError(str(error)) from error
            self._reset_services()
            return self.credential_settings()
        if connection.credential_kind != "environment" or connection.api_key_env is None:
            raise ModelCatalogError("this model connection has no forgettable credential")
        self.credential_store.forget(connection.api_key_env)
        return self.credential_settings()

    @gateway_operation
    def login_subscription(
        self,
        connection_id: str,
        *,
        model_id: str,
        force_login: bool = False,
        open_browser: bool = True,
        auth_method: Literal["browser", "device_code"] = "browser",
    ) -> ModelSettingsResponse:
        """Run the OpenHands interactive subscription login flow."""
        connection = self._subscription_connection(connection_id)
        if auth_method not in {"browser", "device_code"}:
            raise ModelCatalogError("unsupported subscription login method")
        try:
            self.subscription_provider.login(
                model=connection.provider_model_id(model_id),
                force_login=force_login,
                open_browser=open_browser,
                auth_method=auth_method,
            )
        except SubscriptionError as error:
            raise ModelCatalogError(str(error)) from error
        return self.model_settings()

    @gateway_operation
    @_serialized_state
    def start_subscription_device_login(
        self,
        connection_id: str,
    ) -> SubscriptionDeviceLoginResponse:
        """Start an OpenHands device-code flow for browser and remote clients."""
        self._subscription_connection(connection_id)
        try:
            return api_response(
                SubscriptionDeviceLoginResponse,
                self.subscription_provider.start_device_login().safe_dict(),
            )
        except SubscriptionError as error:
            raise ModelCatalogError(str(error)) from error

    @gateway_operation
    @_serialized_state
    def poll_subscription_device_login(
        self,
        connection_id: str,
        login_id: str,
    ) -> SubscriptionDeviceLoginResponse:
        """Poll one OpenHands device-code flow."""
        self._subscription_connection(connection_id)
        try:
            return api_response(
                SubscriptionDeviceLoginResponse,
                self.subscription_provider.poll_device_login(login_id).safe_dict(),
            )
        except SubscriptionError as error:
            raise ModelCatalogError(str(error)) from error

    @gateway_operation
    def deployment_readiness(self) -> DeploymentReadiness:
        """Inspect the project with every resolvable credential binding."""
        return inspect_deployment(
            self.project,
            self._credential_environment(strict=False),
            bundled_skills_dir=self.skill_manager.bundled_dir,
            bundled_skill_digests=self.skill_manager.bundled_digests,
            policy=self.effective_policy(),
            config_store=self.config_store,
            model_connections=self._model_connections.values(),
            deployment_connections=(
                () if self._deployment is None else self._deployment.model_connections
            ),
        )

    @gateway_operation
    def effective_policy(self) -> EffectivePolicy:
        """Return the policy in force and the trusted configuration it came from."""
        self._deployment_change_refusal()
        try:
            policy = self.config_store.load().policy
        except ProjectConfigError:
            policy = self.config_store.default.policy
        if self._deployment_policy is None:
            return EffectivePolicy("platform", policy)
        deployment = self._deployment
        if deployment is None:
            return EffectivePolicy("deployment", policy, change_refused=self._deployment_refusal)
        return EffectivePolicy(
            "deployment",
            policy,
            manifest=None if deployment.manifest is None else str(deployment.manifest),
            manifest_sha256=deployment.manifest_sha256,
            # The manifest, not the launch path that built clients, owns these controls.
            **deployment.controls(),
            change_refused=self._deployment_refusal,
        )

    @gateway_operation
    def project_readiness(self) -> ProjectReadinessResponse:
        """Return content-free project diagnostics for presentation adapters."""
        return api_response(ProjectReadinessResponse, self.deployment_readiness().safe_dict())

    @gateway_operation
    def platform_capabilities(self) -> PlatformCapabilitiesResponse:
        """Return capabilities owned by the detected platform adapter."""
        return api_response(
            PlatformCapabilitiesResponse,
            self._platform_capabilities.safe_dict(),
        )

    @gateway_operation
    def startup(
        self,
        *,
        interface: InterfaceKind,
        port: int = 8767,
    ) -> StartupPlan:
        """Plan the next action with every resolvable credential binding."""
        return plan_startup(
            self.project,
            interface=interface,
            port=port,
            env=self._credential_environment(strict=False),
            readiness=self.deployment_readiness(),
        )

    @gateway_operation
    def startup_plan(
        self,
        *,
        interface: InterfaceKind,
        port: int = 8767,
    ) -> StartupPlanResponse:
        """Return the shared startup plan for presentation adapters."""
        return api_response(
            StartupPlanResponse,
            self.startup(interface=interface, port=port).safe_dict(),
        )

    @gateway_operation
    def configure_model_source(self, model_source: str) -> ModelSettingsResponse:
        """Prepare one shared model source and its deployment policy."""
        with self.config_store.model_activity("changing the model source"):
            self._configure_model_source(model_source)
            return self.model_settings()

    @_serialized_state
    def _configure_model_source(self, model_source: str) -> None:
        self.config_store.update(lambda current: self._source_configuration(current, model_source))
        self._reload_model_connections()
        self._reset_services()

    def _source_configuration(self, current: ProjectConfig, model_source: str) -> ProjectConfig:
        option = next(
            (
                candidate
                for candidate in model_source_options(self.env)
                if candidate.source_id == model_source
            ),
            None,
        )
        if option is None:
            raise CapabilityNotOfferedError
        return model_source_configuration(current, option.source_id, self.env)

    @gateway_operation
    def prepare_model_setup(self, model_source: str) -> AbstractContextManager[None]:
        """Prepare a source only if discovery needs a different policy or connection set."""
        return self._prepare_model_setup(model_source)

    @contextmanager
    def _prepare_model_setup(self, model_source: str) -> Iterator[None]:
        with self._operations.enter():
            current = self.config_store.load()
            candidate = self._source_configuration(current, model_source)
            if _model_source_access(current) == _model_source_access(candidate):
                yield
                return
            with (
                self.config_store.model_activity("preparing model setup"),
                self._state_lock,
                self.config_store.locked(),
            ):
                configured = self.config_store.configured
                before = self.config_store.load()
                prepared = self._source_configuration(before, model_source)
                if prepared != before:
                    self.config_store.save(prepared)
                    self._reload_model_connections()
                    self._reset_services()
            try:
                yield
            except BaseException:
                if prepared != before:
                    self._restore_model_setup(before, prepared, configured=configured)
                raise

    def _restore_model_setup(
        self, before: ProjectConfig, prepared: ProjectConfig, *, configured: bool
    ) -> None:
        try:
            with (
                self.config_store.model_activity("restoring model setup"),
                self._state_lock,
                self.config_store.locked(),
            ):
                current = self.config_store.load()
                current_profiles = current.model_settings
                if (
                    _model_source_access(current) != _model_source_access(prepared)
                    or current.model_source != prepared.model_source
                    or current_profiles.active_profile != prepared.model_settings.active_profile
                    or any(
                        profile not in current_profiles.profiles
                        for profile in before.model_settings.profiles
                        if profile.profile_id == before.model_settings.active_profile
                    )
                ):
                    return
                restored = replace(
                    current,
                    platform_id=before.platform_id,
                    policy=before.policy,
                    additional_connections=before.additional_connections,
                    model_source=before.model_source,
                    model_settings=replace(
                        current_profiles, active_profile=before.model_settings.active_profile
                    ),
                )
                self.config_store.restore(
                    None if not configured and restored == before else restored
                )
                self._reload_model_connections()
                self._reset_services()
        except ModelSettingsError:
            # Another session can start after preparation. Leave its route in place.
            return

    @gateway_operation
    def discover_models(
        self,
        connection_id: str,
        *,
        token: str | None = None,
        base_url: str | None = None,
        refresh: bool = False,
        remember: bool = False,
    ) -> ModelCatalogResponse:
        """Authorize and discover every model exposed by one connection."""
        connection = self._resolve_model_connection(
            connection_id,
            token=token,
            base_url=base_url,
        )
        catalog, credential_env = self._list_connection(
            connection, token=token, refresh=refresh, remember=remember
        )
        payload = catalog.safe_dict(credential_env)
        if connection.protocol == "subscription":
            safe_connection = payload.get("connection")
            if isinstance(safe_connection, dict):
                safe_connection["credential_status"] = self._subscription_credential_status()
        return api_response(ModelCatalogResponse, payload)

    def _list_connection(
        self,
        connection: ModelConnection,
        *,
        token: str | None,
        refresh: bool,
        remember: bool,
    ) -> tuple[ModelCatalog, dict[str, str]]:
        if connection.protocol not in {"static", "subscription"}:
            self._authorize_model_catalog(connection)
        if token is not None:
            self._remember_runtime_credential(connection, token, remember=remember)
            refresh = True
        elif remember:
            if connection.credential_kind != "environment" or connection.api_key_env is None:
                raise ModelCatalogError("this model connection has no credential to remember")
            resolved = self.credential_store.resolve(connection.api_key_env)
            if resolved is None:
                raise ModelCatalogError("the provider credential is unavailable")
            self._remember_runtime_credential(connection, resolved, remember=True)
        credential_env = self._credential_environment()
        if connection.connection_id == "custom-api" and connection.api_key_env is not None:
            credential_env.pop(connection.api_key_env, None)
            if key := self._custom_api_key(connection.base_url):
                credential_env[connection.api_key_env] = key
        api_key = connection.resolve_api_key(credential_env)
        catalog = self._discover_connection(
            connection,
            api_key=api_key,
            refresh=refresh,
        )
        return catalog, credential_env

    def _discover_connection(
        self, connection: ModelConnection, *, api_key: str | None, refresh: bool
    ) -> ModelCatalog:
        if self._provider_effort.applies(connection):
            self._project_activity.initialize()
        return self.model_catalog_service.discover(
            connection, api_key=api_key, refresh=refresh, effort_evidence=self._provider_effort
        )

    @gateway_operation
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
        """Select a discovered model and materialize its OpenHands profile."""
        with self.config_store.model_activity("connecting a model"):
            return self._connect_model(
                connection_id,
                model_id,
                token=token,
                base_url=base_url,
                manual=manual,
                remember=remember,
            )

    def _connect_model(
        self,
        connection_id: str,
        model_id: str,
        *,
        token: str | None,
        base_url: str | None,
        manual: bool,
        remember: bool,
    ) -> ModelSettingsResponse:
        self._prepare_model_connection(connection_id)
        connection = self._resolve_model_connection(
            connection_id,
            token=token,
            base_url=base_url,
        )
        if manual:
            catalog: ModelCatalog | None = self.model_catalog_service.manual(connection, model_id)
            if token is not None:
                self._authorize_model_catalog(connection)
                self._remember_runtime_credential(connection, token, remember=remember)
        else:
            # A platform can withdraw a model at any time, so its selection rereads the list.
            catalog = (
                None
                if connection.source == "platform" or token is not None
                else self.model_catalog_service.cached(connection.connection_id)
            )
        if catalog is None or catalog.connection != connection:
            catalog, _ = self._list_connection(
                connection, token=token, refresh=connection.source == "platform", remember=remember
            )
        entry = _catalog_entry(catalog, model_id)
        request_endpoint = connection.request_endpoint(entry.execution_model)
        max_input_tokens = max_output_tokens = None
        if connection.connection_id == "heartwood":
            max_input_tokens, max_output_tokens = self._running_managed_model_budgets(
                connection, entry.execution_model
            )
        profile = ModelProfile(
            profile_id=connection.connection_id,
            model=entry.execution_model,
            policy_endpoint=request_endpoint,
            capability_tier=(
                "experimental" if entry.availability == "experimental" else "supervised"
            ),
            base_url=connection.base_url,
            credential_kind=connection.credential_kind,
            auth_type=("subscription" if connection.protocol == "subscription" else "api_key"),
            subscription_vendor=connection.subscription_vendor,
            api_key_env=connection.api_key_env,
            api_key_file=connection.api_key_file,
            api_version=connection.api_version,
            aws_region_name=connection.aws_region_name,
            aws_profile_name=connection.aws_profile_name,
            max_input_tokens=max_input_tokens,
            max_output_tokens=max_output_tokens,
            description=f"{connection.label}: {entry.display_name}",
        )
        with self._state_lock:
            current = self.settings_store.load()
            previous = next(
                (stored for stored in current.profiles if stored.profile_id == profile.profile_id),
                None,
            )
            if (
                previous is not None
                and connection.matches_profile(previous)
                and previous.model == profile.model
                and previous.max_input_tokens == profile.max_input_tokens
                and previous.max_output_tokens == profile.max_output_tokens
            ):
                profile = replace(
                    profile,
                    reasoning_effort=previous.reasoning_effort,
                    reasoning_efforts=previous.reasoning_efforts,
                )
            settings = current.with_profile(profile).selecting(profile.profile_id)
            source = self._model_source_for_connection(connection)
            if connection.connection_id == "custom-api":
                with self.config_store.locked():
                    policy = self._custom_policy(connection, self._policy_profile())
                    self._save_model_selection(source, settings, policy=policy)
                self._activate_custom_credential(connection, previous)
                self._model_connections[connection_id] = connection
            else:
                self._save_model_selection(source, settings)
            self._reset_services()
            return self.model_settings()

    @gateway_operation
    def action_settings(self) -> ActionSettingsResponse:
        """Return the review mode for new action sets and what the deployment allows."""
        try:
            policy_allowed = self.config_store.load().policy.allowed_action_review_modes
            selected = self.action_settings_store.load().review_mode
            isolated = self._credentials_isolated(
                self.settings_store.load(), model_source=self.config_store.load().model_source
            )
        except (ProjectConfigError, ModelSettingsError) as error:
            raise ActionSettingsError(str(error)) from error
        sandboxed = self._worker_plan_factory is not None
        blocking_sessions = self._active_service_session_ids()
        stored = isinstance(self.action_settings_store, ProjectActionSettingsStore)
        return api_response(
            ActionSettingsResponse,
            {
                "schema_version": "heartwood.action-settings.v1",
                "review_mode": effective_review_mode(
                    selected,
                    allowed=policy_allowed,
                    sandboxed=sandboxed,
                    credentials_isolated=isolated,
                ),
                "default_mode": effective_review_mode(
                    None,
                    allowed=policy_allowed,
                    sandboxed=sandboxed,
                    credentials_isolated=isolated,
                ),
                "scope": "project" if stored else "launch",
                "scope_description": (
                    ACTION_MODE_SCOPE_DESCRIPTION
                    if stored
                    else ACTION_MODE_LAUNCH_SCOPE_DESCRIPTION
                ),
                "presentation": action_presentation(),
                "change_allowed": not blocking_sessions,
                "change_blocked_reason": (
                    None
                    if not blocking_sessions
                    else "Finish or resolve active session work before reducing review. "
                    "A stricter mode can be selected at any time."
                ),
                "modes": [
                    {
                        **option.safe_dict(),
                        "allowed": (
                            reason := _review_mode_unavailable_reason(
                                option.mode,
                                allowed=policy_allowed,
                                sandboxed=sandboxed,
                                credentials_isolated=isolated,
                            )
                        )
                        is None,
                        "unavailable_reason": reason,
                    }
                    for option in ACTION_MODE_OPTIONS
                ],
            },
        )

    @gateway_operation
    @_serialized_state
    def select_action_review_mode(self, mode: str) -> ActionSettingsResponse:
        """Select a review mode within the deployment ceiling and execution boundary."""
        current = self.action_settings()["review_mode"]
        # Only a stored selection touches project state; a launch selection stays in memory.
        stored = isinstance(self.action_settings_store, ProjectActionSettingsStore)
        try:
            with self.config_store.locked() if stored else nullcontext():
                policy_allowed = self.config_store.load().policy.allowed_action_review_modes
                settings = self.action_settings_store.load().selecting(mode)
                selected = cast(ActionReviewMode, mode)
                reason = _review_mode_unavailable_reason(
                    selected,
                    allowed=policy_allowed,
                    sandboxed=self._worker_plan_factory is not None,
                    credentials_isolated=self._credentials_isolated(
                        self.settings_store.load(),
                        model_source=self.config_store.load().model_source,
                    ),
                )
                if reason is not None:
                    raise ActionSettingsError(reason)
                if not is_tightening(current, selected) and self._active_service_session_ids():
                    raise ActionSettingsError(
                        "action review can be reduced only while no session is active"
                    )
                self.action_settings_store.save(settings)
        except (ProjectConfigError, ModelSettingsError) as error:
            raise ActionSettingsError(str(error)) from error
        return self.action_settings()

    @gateway_operation
    def save_model_profile(self, profile: ModelProfile) -> ModelSettingsResponse:
        """Add or replace a non-secret profile and reset active services."""
        profile = self._declared_request_endpoint(align_model_profile_request_endpoint(profile))
        self._require_listed_platform_model(profile)
        profile.validate()
        require_supported_reasoning_effort(
            profile,
            self._model_connections.values(),
            self._provider_effort.native_efforts,
        )
        with self.config_store.model_activity("saving a model profile"):
            return self._save_model_profile(profile)

    @_serialized_state
    def _save_model_profile(self, profile: ModelProfile) -> ModelSettingsResponse:
        if profile.profile_id in _RESERVED_MODEL_PROFILE_IDS:
            raise ModelSettingsError(
                f"model profile id is reserved by Heartwood: {profile.profile_id}"
            )
        current = self.settings_store.load()
        settings = current.with_profile(profile)
        self._require_permitted_route(settings, previous=current)
        self.settings_store.save(settings)
        self._reset_services()
        return self.model_settings()

    @gateway_operation
    def select_model_profile(self, profile_id: str) -> ModelSettingsResponse:
        """Select a profile and reset active services."""
        with self.config_store.model_activity("selecting a model profile"):
            self._require_listed_platform_model(self.settings_store.load().profile(profile_id))
            return self._select_model_profile(profile_id)

    @_serialized_state
    def _select_model_profile(self, profile_id: str) -> ModelSettingsResponse:
        settings = self.settings_store.load().selecting(profile_id)
        self._save_model_selection(self._model_source_for_profile(settings.profile()), settings)
        self._reset_services()
        return self.model_settings()

    @gateway_operation
    def select_reasoning_effort(self, level: str | None) -> ModelSettingsResponse:
        """Select the active profile's reasoning effort, or None for the model default.

        Every interface calls this one operation; the level applies from each session's
        next agent turn, and a level the route does not declare is refused.
        """
        with self.config_store.model_activity("changing the reasoning effort"), self._state_lock:
            current = self.settings_store.load()
            profile = replace(
                current.profile(), reasoning_effort=cast(ReasoningEffort | None, level)
            )
            profile.validate()
            require_supported_reasoning_effort(
                profile,
                self._model_connections.values(),
                self._provider_effort.native_efforts,
            )
            settings = current.with_profile(profile)
            self._require_permitted_route(settings, previous=current)
            self.settings_store.save(settings)
            self._reset_services()
            return self.model_settings()

    @gateway_operation
    def session_reasoning_effort(self, session_id: str) -> ReasoningEffortResponse:
        """Return the level a session sends from its next agent turn, and its source.

        A session without stored metadata, such as one no command has created yet, uses
        the profile's level.
        """
        validate_session_id(session_id)
        profile = self.settings_store.load().profile()
        return reasoning_effort_projection(
            profile,
            self._model_connections.values(),
            self._provider_effort.native_efforts,
            session_level=self.session_catalog.reasoning_effort(session_id),
        )

    @gateway_operation
    def select_session_reasoning_effort(
        self, session_id: str, level: str | None, *, register: bool = False
    ) -> ReasoningEffortResponse:
        """Override the profile's level for one session, or None to use the profile again.

        The override applies from the session's next agent turn, when the session's
        changed service configuration replaces its service, and is checked against the
        active route as a profile level is; other sessions are unaffected. A local
        interface that owns the session passes ``register`` so a session no command has
        created yet is registered once the level is accepted.
        """
        with self.config_store.model_activity(
            "changing its reasoning effort", session_id=session_id
        ):
            if not register:
                self.session_catalog.get(session_id)
            profile = self.settings_store.load().profile()
            if level is not None:
                effective = effective_reasoning_profile(profile, level)
                effective.validate()
                require_supported_reasoning_effort(
                    effective,
                    self._model_connections.values(),
                    self._provider_effort.native_efforts,
                )
            if register:
                self.session_catalog.ensure(session_id)
            self.session_catalog.select_reasoning_effort(session_id, level)
            return self.session_reasoning_effort(session_id)

    @gateway_operation
    def remove_model_profile(self, profile_id: str) -> ModelSettingsResponse:
        """Remove a profile and reset active services."""
        if profile_id in _RESERVED_MODEL_PROFILE_IDS:
            raise ModelSettingsError(f"model profile is managed by Heartwood: {profile_id}")
        with self.config_store.model_activity("removing a model profile"), self._state_lock:
            current = self.settings_store.load()
            settings = current.without_profile(profile_id)
            source = self.config_store.load().model_source
            self._save_model_selection(
                None if source == profile_id else source, settings, previous=current
            )
            self._reset_services()
            return self.model_settings()

    @gateway_operation
    def validate_model_profile(
        self,
        profile_id: str | None = None,
    ) -> ModelValidationResponse:
        """Validate credential availability and platform route authorization."""
        profile = self.settings_store.load().profile(profile_id)
        data_handling = route_data_handling(profile, self._model_connections.values())
        decision = self._route_decision(profile)
        return api_response(
            ModelValidationResponse,
            {
                "profile": profile.safe_dict(),
                "credential_status": (
                    self._subscription_credential_status()
                    if profile.auth_type == "subscription"
                    else profile.credential_status(self._credential_environment())
                ),
                "credential_isolation": assess_credential_isolation(
                    profile,
                    self._platform_capabilities,
                    model_source=self._model_source_for_profile(profile),
                    model_connections=self._model_connections.values(),
                ).safe_dict(),
                **_data_handling_fields(data_handling),
                "action_review_mode": self.action_settings()["review_mode"],
                "policy_decision": decision.model_dump(mode="json"),
            },
        )

    @gateway_operation
    def model_artifacts(self) -> ModelArtifactsResponse:
        """Return normalized local choices, source metadata, and download status."""
        return self.local_models.model_artifacts()

    @gateway_operation
    def gpu_environment(self, *, refresh: bool = False) -> GpuEnvironment:
        """Return the shared GPU and scheduler inventory for this deployment."""
        return self.local_models.gpu_environment(refresh=refresh)

    @gateway_operation
    def recommend_managed_model(
        self,
        *,
        maximum_tier: ModelTier,
        requested_gpus: int | None = None,
        gpu_environment: GpuEnvironment | None = None,
    ) -> ModelSnapshot | None:
        """Choose one qualified catalog model for the detected resource envelopes."""
        return self.local_models.recommend_managed_model(
            maximum_tier=maximum_tier,
            requested_gpus=requested_gpus,
            gpu_environment=gpu_environment,
        )

    @gateway_operation
    def inspect_model_repository(
        self,
        repository: str,
        *,
        revision: str | None = None,
    ) -> ModelRepositoryPlanResponse:
        """Build one automatic download plan without downloading model weights."""
        return self.local_models.inspect_model_repository(repository, revision=revision)

    @gateway_operation
    def download_local_model(self, model_id: str) -> ModelDownloadResponse:
        """Start a known local-model download into project storage."""
        self._project_activity.initialize()
        return self.local_models.download_local_model(model_id)

    @gateway_operation
    def download_custom_local_model(
        self,
        repository: str,
        *,
        revision: str | None = None,
    ) -> ModelDownloadResponse:
        """Resolve and start one user-selected Hugging Face model download."""
        self._project_activity.initialize()
        return self.local_models.download_custom_local_model(repository, revision=revision)

    @gateway_operation
    def download_local_model_now(
        self,
        model_id: str,
        *,
        progress_callback: Callable[[int, int], None] | None = None,
    ) -> Path:
        """Download and verify a known model, selecting it when agent-compatible."""
        self._project_activity.initialize()
        return self.local_models.download_local_model_now(
            model_id,
            progress_callback=progress_callback,
        )

    @gateway_operation
    def download_custom_local_model_now(
        self,
        repository: str,
        *,
        revision: str | None = None,
        progress_callback: Callable[[int, int], None] | None = None,
    ) -> Path:
        """Resolve, download, verify, and select one user-selected model."""
        self._project_activity.initialize()
        return self.local_models.download_custom_local_model_now(
            repository,
            revision=revision,
            progress_callback=progress_callback,
        )

    @gateway_operation
    def import_local_model(
        self,
        source: Path,
        *,
        source_repository: str,
        source_revision: str,
        license_posture: str,
        context_window: int,
    ) -> LocalModelImportResponse:
        """Import and select a reviewed local GGUF file or vLLM snapshot.

        The copy runs outside the state lock and counts as a model transfer, so a drain
        neither waits for it nor answers ``drained`` while it runs.
        """
        self._project_activity.initialize()
        with self._operations.local_import():
            return self.local_models.import_local_model(
                source,
                source_repository=source_repository,
                source_revision=source_revision,
                license_posture=license_posture,
                context_window=context_window,
            )

    @gateway_operation
    def inspect_local_model_bundle(self, path: Path) -> ModelTransferPlanResponse:
        """Inspect one portable model bundle without changing project state."""
        return self.local_models.inspect_local_model_bundle(path)

    @gateway_operation
    def export_local_model(self, path: Path) -> ModelTransferResponse:
        """Start a verified export of the selected Heartwood-managed model."""
        self._project_activity.initialize()
        return self.local_models.export_local_model(path)

    @gateway_operation
    def import_local_model_bundle(
        self,
        path: Path,
        *,
        approved: bool,
        manifest_sha256: str,
    ) -> ModelTransferResponse:
        """Start an atomic model-bundle import after explicit review."""
        self._project_activity.initialize()
        return self.local_models.import_local_model_bundle(
            path,
            approved=approved,
            manifest_sha256=manifest_sha256,
        )

    @gateway_operation
    def cancel_model_transfer(self, transfer_id: str) -> ModelTransferResponse:
        """Request cancellation of one active model transfer."""
        return self.local_models.cancel_model_transfer(transfer_id)

    @gateway_operation
    def model_transfer_status(self, transfer_id: str) -> ModelTransferResponse:
        """Return one shared model-transfer status snapshot."""
        return self.local_models.model_transfer_status(transfer_id)

    @gateway_operation
    def mcp_server_settings(self) -> McpServersResponse:
        """Return research MCP servers, the deployment destinations and enabled tool sets."""
        return api_response(McpServersResponse, self.mcp_servers.settings())

    @gateway_operation
    def add_mcp_server(self, request: McpServerAddRequest) -> McpServersResponse:
        """Add a server at an approved origin without contacting or enabling it."""
        return api_response(
            McpServersResponse,
            self.mcp_servers.add(
                request.server_id, request.label, request.url, request.token, request.remember
            ),
        )

    @gateway_operation
    def test_mcp_server(
        self, server_id: str, request: McpServerTestRequest
    ) -> McpServerTestResponse:
        """Connect to a server, list its tools and compare them with the reviewed definitions."""
        return api_response(
            McpServerTestResponse,
            self.mcp_servers.test(server_id, request.token, request.remember),
        )

    @gateway_operation
    def select_mcp_tools(
        self, server_id: str, request: McpServerToolsRequest
    ) -> McpServersResponse:
        """Record the researcher's review of tool definitions from the latest test."""
        return api_response(
            McpServersResponse,
            self.mcp_servers.select_tools(
                server_id,
                [(item.name, item.sha256) for item in request.tools],
                token=request.token,
                remember=request.remember,
            ),
        )

    @gateway_operation
    def set_mcp_server_enabled(
        self, server_id: str, request: McpServerEnabledRequest
    ) -> McpServersResponse:
        """Enable or disable a server; running sessions refuse calls to a disabled server."""
        return api_response(
            McpServersResponse, self.mcp_servers.set_enabled(server_id, request.enabled)
        )

    @gateway_operation
    def disconnect_mcp_server(self, server_id: str) -> McpServersResponse:
        """Remove a server and forget its token; completed remote work is not undone."""
        return api_response(McpServersResponse, self.mcp_servers.disconnect(server_id))

    @gateway_operation
    def skill_settings(self) -> SkillSettingsResponse:
        """Return the shared bundled, installed, and signed-catalog projection."""
        return api_response(
            SkillSettingsResponse,
            {"skills": [summary.safe_dict() for summary in self.skill_manager.summaries()]},
        )

    @gateway_operation
    @_serialized_state
    def refresh_skills(self, source_id: str | None = None) -> SkillSettingsResponse:
        """Refresh signed Skill sources and apply their current revocation state."""
        self._project_activity.initialize()
        try:
            self.skill_manager.refresh(source_id)
        finally:
            # A failure after a persisted revocation must not leave sessions with the Skill.
            self._reset_services()
        return self.skill_settings()

    @gateway_operation
    def sign_in_display(self, display_name: str | None) -> SignInDisplayResponse:
        """Return the display value of the request's sign-in for the interface.

        The access method supplies the value from process memory; the gateway records
        nothing of it.
        """
        return api_response(SignInDisplayResponse, {"display_name": display_name})

    @gateway_operation
    def specialist_settings(self) -> SpecialistSettingsResponse:
        """Return the validated research-specialist catalog."""
        return api_response(
            SpecialistSettingsResponse,
            self._specialist_catalog().safe_dict(),
        )

    @gateway_operation
    def inspect_skill(self, name: str, *, source_id: str | None = None) -> SkillSummaryResponse:
        """Verify one signed catalog entry without installing its archive."""
        summary = self.skill_manager.inspect_catalog(name, source_id=source_id)
        return api_response(SkillSummaryResponse, summary.safe_dict())

    @gateway_operation
    @_serialized_state
    def install_skill(
        self,
        name: str,
        *,
        source_id: str | None,
        expected_tree_sha256: str,
        approved: bool,
        actor_id: str = CAPABILITY_ACTOR,
    ) -> SkillSettingsResponse:
        """Install one signed, digest-pinned Skill after explicit approval by one actor."""
        self._project_activity.initialize()
        self.skill_manager.install_catalog(
            name,
            source_id=source_id,
            expected_tree_sha256=expected_tree_sha256,
            approved=approved,
            actor_id=actor_id,
        )
        self._reset_services()
        return self.skill_settings()

    @gateway_operation
    def inspect_local_skill(self, source: Path) -> SkillSummaryResponse:
        """Verify one advanced local Skill without assigning repository review."""
        summary = self.skill_manager.inspect_local(self._project_skill_source(source))
        return api_response(SkillSummaryResponse, summary.safe_dict())

    @gateway_operation
    @_serialized_state
    def install_local_skill(
        self,
        source: Path,
        *,
        expected_tree_sha256: str,
        approved: bool,
        actor_id: str = CAPABILITY_ACTOR,
    ) -> SkillSettingsResponse:
        """Install one digest-pinned local, unreviewed Skill after approval by one actor."""
        self._project_activity.initialize()
        self.skill_manager.install_local(
            self._project_skill_source(source),
            expected_tree_sha256=expected_tree_sha256,
            approved=approved,
            actor_id=actor_id,
        )
        self._reset_services()
        return self.skill_settings()

    def _project_skill_source(self, source: Path) -> Path:
        try:
            return self.project.require_project_path(source)
        except ProjectStateError as error:
            raise SkillSettingsError(str(error)) from error

    @gateway_operation
    @_serialized_state
    def remove_skill(self, name: str, *, actor_id: str = CAPABILITY_ACTOR) -> SkillSettingsResponse:
        """Remove one installed extension for one actor and reset active conversations."""
        try:
            self.skill_manager.remove(name, actor_id=actor_id)
        finally:
            # A failure after the index change must not leave sessions with the Skill.
            self._reset_services()
        return self.skill_settings()

    @_serialized_state
    def _service(self, session_id: str) -> SessionService:
        self._require_records_free_locked(session_id)
        configuration = self._service_configuration(session_id)
        service = self._services.get(session_id)
        if service is not None and self._service_configurations.get(session_id) != configuration:
            self._retire_service_locked(session_id)
            service = None
        if service is None:
            if self._service_factory is not None:
                service = self._service_factory(self.sessions_root, session_id)
            else:
                service = self._default_service(session_id, configuration)
            self._services[session_id] = service
            self._service_configurations[session_id] = configuration
        return service

    def _retire_service_locked(self, session_id: str) -> None:
        """Close and forget a session's cached service before another replaces it.

        A service whose close fails stays cached and owned. One whose worker finishes the
        close on its own thread is detached, and no service starts for the session until
        that close settles.
        """
        service = self._services[session_id]
        closed = self._close_service(service)
        self._services.pop(session_id, None)
        previous = self._service_configurations.pop(session_id, None)
        self._discard_transient_state(session_id)
        if not closed:
            self._releasing[session_id] = (service, previous)
            raise _SessionReleasingError(session_id)

    def _worker_revoked(self, session_id: str) -> bool:
        """Return whether the session's cached service holds only a revoked worker attempt.

        Such a service refuses every command that would act on the session, so the next
        command other than an audit export replaces it before the gateway checks whether the
        session can continue, and the new service may admit a replacement worker; a read
        alone does not. When the revoked worker left a run, a pause or a review open, or the
        session recorded an unrecoverable outcome, a service without a backend records a
        command that would act on the session, or this service does once its close has
        failed; a refusal names that work.
        """
        service = self._services.get(session_id)
        worker = None if service is None else self._worker_sessions.get(id(service))
        return worker is not None and worker.replaceable

    def _service_configuration(self, session_id: str | None = None) -> _ServiceConfiguration:
        config = self.config_store.load()
        model_settings = (
            config.model_settings
            if isinstance(self.settings_store, ProjectModelSettingsStore)
            else self.settings_store.load()
        )
        session_level = (
            None if session_id is None else self.session_catalog.reasoning_effort(session_id)
        )
        effort_error = None
        if session_id is not None and model_settings.active_profile is not None:
            effective = effective_reasoning_profile(model_settings.profile(), session_level)
            try:
                require_supported_reasoning_effort(
                    effective,
                    self._model_connections.values(),
                    self._provider_effort.native_efforts,
                )
            except ModelSettingsError as error:
                effort_error = str(error)
        return _ServiceConfiguration(
            model_settings=model_settings,
            model_source=config.model_source,
            policy_profile=config.policy,
            local_model=config.local_model,
            managed_inference=config.model_source == "heartwood",
            data_handling=self._route_data_handling(model_settings),
            session_reasoning_effort=session_level,
            reasoning_effort_error=effort_error,
        )

    def _default_service(
        self,
        session_id: str,
        configuration: _ServiceConfiguration,
    ) -> SessionService:
        from heartwood.gateway._research_evaluation import ResearchStageEvaluator

        checkpoint_evidence = self._checkpoint_evidence(session_id)
        worker: ManagedWorkerSession | None = None

        def worker_context() -> WorkerConversationContext:
            if worker is None:
                raise ValueError("Managed worker session is unavailable")
            return worker.context()

        mcp_adapter: McpOutsideAdapter | None = None
        if self._agent_tool_sessions:
            # Worker sessions receive research service tools, and planning tools when the
            # deployment offers planning; both run through outside review.
            bound = self.mcp_servers.bound_tools()
            mcp_adapter = (
                McpOutsideAdapter(self.mcp_servers, bound, planning=self._planning)
                if bound or self._planning is not None
                else None
            )
        backend = self._backend(
            model_settings=configuration.model_settings,
            selected_model=configuration.local_model,
            managed_inference=configuration.managed_inference,
            session_reasoning_effort=configuration.session_reasoning_effort,
            reasoning_effort_error=configuration.reasoning_effort_error,
            session_id=session_id,
            worker_context=worker_context if self._worker_plan_factory is not None else None,
        )
        service = SessionService.local_default(
            self.sessions_root,
            session_id=session_id,
            backend=backend,
            policy_profile=configuration.policy_profile,
            live_policy=self._policy_profile,
            model_data_handling=configuration.data_handling,
            env=self.env,
            worker_project_id=self.project.project_id,
            checkpoint_evidence=checkpoint_evidence,
            action_review_mode=lambda: self.action_settings_store.load().review_mode,
            # The boundary of the route this session's backend was built with, not a later one.
            credentials_isolated=lambda: self._credentials_isolated(
                configuration.model_settings, model_source=configuration.model_source
            ),
            external_actions=(
                self._external_actions_factory(session_id)
                if self._external_actions_factory is not None
                else mcp_adapter
            ),
            workflow_evaluator=ResearchStageEvaluator(
                self.workspace_inspector,
                parallel_review_preparer=self._parallel_review_preparer,
            ),
            event_sink=lambda events: self._publish_background_events(
                session_id=session_id,
                events=events,
            ),
            token_sink=lambda delta: self._publish_token_delta(
                session_id=session_id,
                delta=delta,
                pending_progress=service.pending_progress_events,
            ),
        )
        if self._worker_plan_factory is not None:
            from heartwood.gateway._openhands_sdk import OpenHandsSdkBackend

            if isinstance(backend, OpenHandsSdkBackend):
                assert backend.specialist_catalog is not None
                worker = ManagedWorkerSession(
                    service,
                    WorkerSessionRequest(
                        project=self.project,
                        session_id=session_id,
                        profile=backend.profile,
                        policy=service.policy_profile,
                        skills=self.skill_manager,
                        specialists=backend.specialist_catalog,
                        client_tools=(
                            present_view_tool(),
                            *(() if mcp_adapter is None else mcp_adapter.client_tools),
                        ),
                    ),
                    self._worker_plan_factory,
                )
                self._worker_sessions[id(service)] = worker
                if mcp_adapter is not None:
                    self._mcp_adapters[id(service)] = mcp_adapter
        if self._parallel_review_preparer is not None:
            from heartwood.gateway._openhands_sdk import OpenHandsSdkBackend
            from heartwood.gateway._workflow_review_execution import bind_workflow_review_execution

            if isinstance(backend, OpenHandsSdkBackend):
                bind_workflow_review_execution(backend, service)
        return service

    def _checkpoint_evidence(self, session_id: str) -> SessionCheckpointEvidence | None:
        if self._checkpoint_evidence_factory is None:
            return None
        checkpoint_evidence = self._checkpoint_evidence_factory(session_id)
        if (
            checkpoint_evidence.records.scope.project_id != self.project.project_id
            or checkpoint_evidence.records.scope.session_id != session_id
        ):
            raise ValueError("Checkpoint evidence does not authorize this project and session")
        return checkpoint_evidence

    def _storage_service(self, session_id: str, *, checkpoint_evidence: bool) -> SessionService:
        """Build an uncached service for commands that only access durable state.

        It never records a session closure, so it adds nothing to the journal on its own.
        Only a session that cannot continue binds it to the deployment's trusted records,
        which a withdrawal and an expiry it records require; an audit export or a workflow
        start needs none.
        """
        from heartwood.gateway._research_evaluation import ResearchStageEvaluator

        configuration = self._service_configuration()
        return SessionService.local_default(
            self.sessions_root,
            session_id=session_id,
            backend=_UnconfiguredAgentBackend(),
            policy_profile=configuration.policy_profile,
            env=self.env,
            worker_project_id=self.project.project_id,
            checkpoint_evidence=(
                self._checkpoint_evidence(session_id) if checkpoint_evidence else None
            ),
            workflow_evaluator=ResearchStageEvaluator(
                self.workspace_inspector,
                parallel_review_preparer=self._parallel_review_preparer,
            ),
        )

    def _backend(
        self,
        *,
        model_settings: ModelSettings,
        selected_model: LocalModelSelection | None,
        session_id: str,
        worker_context: Callable[[], WorkerConversationContext] | None = None,
        managed_inference: bool = False,
        session_reasoning_effort: str | None = None,
        reasoning_effort_error: str | None = None,
    ) -> AgentBackend:
        backend_id = self.backend_id
        if backend_id in {"deterministic", "deterministic-local"}:
            return DeterministicAgentBackend(
                persistence_path=(self.sessions_root / session_id / ".deterministic-backend.json"),
            )
        if backend_id not in {"auto", "openhands", "openhands-sdk"}:
            msg = f"unsupported agent backend: {backend_id}"
            raise ValueError(msg)
        try:
            profile = model_settings.profile()
        except ModelSettingsError:
            return _UnconfiguredAgentBackend()
        selected_model = selected_model if profile.is_local else None
        connection = (
            self._model_connections.get("heartwood")
            if managed_inference
            else matching_model_connection(profile, self._model_connections.values())
        )
        declared = None if connection is None else connection.declared_model(profile.model)
        if managed_inference:
            if connection is None:
                raise SessionRecoveryError("The Heartwood-managed model connection is unavailable")
            try:
                require_managed_base_url(profile.base_url)
                input_tokens, output_tokens = self._running_managed_model_budgets(
                    connection, profile.model
                )
            except ValueError as error:
                raise SessionRecoveryError(str(error)) from error
            profile = replace(
                profile, max_input_tokens=input_tokens, max_output_tokens=output_tokens
            )
        elif declared is not None:
            # Declared limits take precedence; OpenHands resolves any limit left unset.
            profile = replace(
                profile,
                max_input_tokens=declared_input_limit(declared) or profile.max_input_tokens,
                max_output_tokens=declared.max_output_tokens or profile.max_output_tokens,
            )
        if reasoning_effort_error is not None:
            # Build a backend that can record the refusal without configuring a disallowed level.
            profile = replace(profile, reasoning_effort=None)
        else:
            profile = effective_reasoning_profile(profile, session_reasoning_effort)
        tool_parser = self.env.get("HEARTWOOD_VLLM_TOOL_PARSER") if managed_inference else None
        native_tool_calling = None if declared is None else declared.supports_tool_calls
        if selected_model is not None:
            if selected_model.resolved_runtime(self.project) == "llama-cpp":
                native_tool_calling = (
                    managed_inference
                    and selected_model.artifact_sha256 == _NATIVE_LLAMA_CPP_ARTIFACT_SHA256
                    and self.env.get("HEARTWOOD_LOCAL_RUNTIME_ARTIFACT_ID")
                    == selected_model.artifact_id
                )
            else:
                native_tool_calling = managed_model_native_tool_calling(
                    selected_model.tool_call_parser
                )
        elif tool_parser:
            native_tool_calling = managed_model_native_tool_calling(tool_parser)
        from heartwood.core_adapter.workflow_runtime import workflow_run
        from heartwood.gateway._openhands_sdk import OpenHandsSdkBackend

        return OpenHandsSdkBackend(
            profile=profile,
            workspace=self.project.root,
            verified_skills=self.skill_manager.active_skill_manifests(),
            specialist_catalog=self._specialist_catalog(),
            persistence_dir=self.sessions_root / session_id / "openhands",
            conversation_key=f"{self.project.root}#{session_id}",
            credential_environment_names=tuple(
                configured_profile.api_key_env
                for configured_profile in model_settings.profiles
                if configured_profile.credential_kind == "environment"
                and configured_profile.api_key_env is not None
            ),
            env={} if worker_context is not None else self._credential_environment(strict=False),
            worker_context=worker_context,
            managed_inference=managed_inference,
            llm_extra_body=managed_model_request_body(
                selected_model.model_type if selected_model is not None else None
            ),
            native_tool_calling=native_tool_calling,
            api_mode=None if declared is None else declared_api_mode(declared),
            structured_task_outcomes=(
                workflow_run(FileSessionStore(self.sessions_root, session_id).replay_events())
                is not None
            ),
            reasoning_effort_error=reasoning_effort_error,
        )

    def _specialist_catalog(self) -> SpecialistCatalog:
        catalog = self._specialist_catalog_cache
        if catalog is not None:
            return catalog
        from heartwood.gateway._specialists import load_specialist_catalog

        catalog = load_specialist_catalog(
            _runtime_resource_root() / "agents" / "verified",
            self.skill_manager.bundled_dir,
            platform_id=self.skill_manager.platform_id,
            bundled_digests=self.skill_manager.bundled_digests,
        )
        self._specialist_catalog_cache = catalog
        return catalog

    def _publish_background_events(
        self,
        *,
        session_id: str,
        events: tuple[SessionEvent, ...],
    ) -> None:
        """Publish events committed by the supervised OpenHands worker."""
        if not events:
            return
        last_sequence = max(event.sequence for event in events)
        with self._stream_lock:
            watermark = self._published_stream_sequences.get(session_id, -1)
        if last_sequence - watermark > sum(event.sequence > watermark for event in events):
            # A final report can overtake a progress notification. Apply its committed
            # lifecycle before a steered run can produce tokens.
            journal = FileSessionStore(self.sessions_root, session_id).verified_events()
            recovered = tuple(
                event for event in journal if watermark < event.sequence < last_sequence
            )
            events = (*recovered, *events)
        self._publish_committed_events(session_id=session_id, events=events)

    def _publish_token_delta(
        self,
        *,
        session_id: str,
        delta: str,
        pending_progress: Callable[[], tuple[SessionEvent, ...]] | None = None,
    ) -> None:
        """Update transient visible model text without writing the event log."""
        if not delta:
            return
        with self._stream_lock:
            if pending_progress is not None:
                self._apply_pending_streaming_boundaries(session_id, pending_progress())
            if session_id not in self._streaming_active:
                return
            self._streaming_text[session_id] = self._streaming_text.get(session_id, "") + delta
            self._advance_stream_revision(session_id)
            self._streams.notify(session_id=session_id)

    def _apply_pending_streaming_boundaries(
        self, session_id: str, events: tuple[SessionEvent, ...]
    ) -> None:
        """Apply committed boundaries before carrying text across a delayed observer."""
        if not events:
            return
        watermark = max(
            self._published_stream_sequences.get(session_id, -1),
            self._streaming_boundary_sequences.get(session_id, -1),
        )
        last_progress = max(event.sequence for event in events)
        pending = self._pending_stream_events.get(session_id, {})
        boundaries = {
            event.sequence: event
            for event in (*pending.values(), *events)
            if watermark < event.sequence <= last_progress
            and (_starts_streaming_text(event) or _clears_streaming_text(event))
        }
        for sequence in sorted(boundaries):
            self._apply_streaming_boundary(session_id, boundaries[sequence])
            self._streaming_boundary_sequences[session_id] = sequence

    def _session_snapshot(
        self,
        *,
        session_id: str,
        after_sequence: int | None = None,
    ) -> GatewaySessionSnapshot:
        with self._reconciled_session(session_id) as all_events, self._stream_lock:
            return self._snapshot_from_events_locked(
                session_id=session_id,
                all_events=all_events,
                after_sequence=after_sequence,
            )

    def _reconcile_before_lock(self, session_id: str) -> SessionService | None:
        """Read a session's backend before the state lock is taken.

        The session's worker answers this read, so it must not delay other sessions or
        settings. That includes a service's first read, which can launch its worker; a
        session whose journal suffices gets no service, and one that only records a
        fatal state is read under the lock by a storage service.
        """
        with self._state_lock:
            self._project_activity.initialize()
            service = self._services.get(session_id)
            if service is None and self._session_reconciler_locked(session_id)[0] == "service":
                service = self._service(session_id)
            worker = None if service is None else self._worker_sessions.get(id(service))
        if service is None or (worker is not None and worker.preparing):
            # A worker preparation in progress opens the backend; its journal is read instead.
            return None
        try:
            service.reconcile()
            adapter = self._mcp_adapters.get(id(service))
            if adapter is not None:
                advance_outside_calls(service, adapter)
        except RuntimeError:
            with self._state_lock:
                if self._services.get(session_id) is service:
                    raise
            return None
        return service

    @contextmanager
    def _reconciled_session(self, session_id: str) -> Iterator[tuple[SessionEvent, ...]]:
        """Hold the state lock with one session's reconciled durable events."""
        reconciled = self._reconcile_before_lock(session_id)
        with self._state_lock:
            yield self._reconciled_session_events(session_id=session_id, reconciled=reconciled)

    def _reconciled_session_events(
        self,
        *,
        session_id: str,
        service: SessionService | None = None,
        reconciled: SessionService | None = None,
    ) -> tuple[SessionEvent, ...]:
        """Resolve the service and reconcile durable state without holding the stream lock.

        A service read before the lock is not read again. A worker session's first read,
        which can launch its worker, is left to that session, outside this lock.
        """
        self._project_activity.initialize()
        close_service = False
        if service is not None:
            active_service = service
        else:
            reconciler, persisted = self._session_reconciler_locked(session_id)
            if reconciler == "journal":
                return persisted
            close_service = reconciler == "storage"
            try:
                active_service = (
                    self._storage_service(session_id, checkpoint_evidence=True)
                    if close_service
                    else self._service(session_id)
                )
            except _SessionReleasingError:
                return FileSessionStore(self.sessions_root, session_id).replay_events()
        try:
            if active_service is not reconciled and self._read_under_lock(active_service):
                active_service.reconcile()
            return active_service.replay_complete_reports()
        finally:
            if close_service:
                active_service.close(record_closure=False)

    def _read_under_lock(self, service: SessionService) -> bool:
        """Return whether reading this service cannot launch a worker."""
        return service.backend_opened or id(service) not in self._worker_sessions

    def _session_reconciler_locked(
        self, session_id: str
    ) -> tuple[Literal["journal", "storage", "service"], tuple[SessionEvent, ...]]:
        """Return what reconciles a session, its journal alone, a storage or a live service.

        A session whose earlier worker service is still closing, whose attempt left by an
        earlier gateway is not yet revoked, or whose revoked worker left no open work, is
        read from its journal.
        """
        self._settle_releases_locked()
        served = session_id in self._services
        if served and not self._worker_revoked(session_id):
            return "service", ()
        store = FileSessionStore(self.sessions_root, session_id)
        persisted = store.replay_events()
        persisted_projection = project_session(persisted, session_id=session_id)
        lifecycle = persisted_projection.lifecycle.status
        unresolved_command_ids = store.unresolved_command_ids()
        if (
            session_id in self._releasing
            or session_id in self._reconciling
            or session_id in self._unreconciled
            or (
                lifecycle
                not in {
                    SessionLifecycle.RUNNING,
                    SessionLifecycle.PAUSED,
                    SessionLifecycle.WAITING_FOR_CONFIRMATION,
                }
                and not unresolved_command_ids
            )
        ):
            return "journal", persisted
        # A revoked worker's service with open work is read, never replaced, by a read.
        if served:
            return "service", ()
        if (
            lifecycle == SessionLifecycle.ERROR
            and not persisted_projection.lifecycle.can_steer
            and unresolved_command_ids
        ):
            return "storage", persisted
        return "service", persisted

    def _snapshot_from_events_locked(
        self,
        *,
        session_id: str,
        all_events: tuple[SessionEvent, ...],
        after_sequence: int | None = None,
    ) -> GatewaySessionSnapshot:
        """Publish and project one durable event snapshot while holding the stream lock."""
        with self._stream_lock:
            self._publish_committed_events(
                session_id=session_id,
                events=all_events,
            )
            events = (
                all_events
                if after_sequence is None
                else tuple(event for event in all_events if event.sequence > after_sequence)
            )
            return GatewaySessionSnapshot(
                events=events,
                projection=project_session(
                    all_events,
                    session_id=session_id,
                    streaming_text=self._streaming_text.get(session_id, ""),
                    stream_epoch=self._stream_epoch,
                    stream_revision=self._stream_revisions.get(session_id, 0),
                    parallel_reviews_available=self._parallel_review_preparer is not None,
                    session_end=self._session_end(),
                ),
            )

    def _update_streaming_state(
        self,
        *,
        session_id: str,
        events: tuple[SessionEvent, ...],
    ) -> None:
        boundary_sequence = self._streaming_boundary_sequences.get(session_id, -1)
        for event in events:
            if event.sequence > boundary_sequence:
                self._apply_streaming_boundary(session_id, event)
        if events and events[-1].sequence >= boundary_sequence:
            self._streaming_boundary_sequences.pop(session_id, None)

    def _apply_streaming_boundary(self, session_id: str, event: SessionEvent) -> None:
        if _starts_streaming_text(event):
            self._streaming_active.add(session_id)
        if _clears_streaming_text(event):
            self._streaming_active.discard(session_id)
            if self._streaming_text.pop(session_id, None) is not None:
                self._advance_stream_revision(session_id)

    def _publish_committed_events(
        self,
        *,
        session_id: str,
        events: tuple[SessionEvent, ...],
    ) -> tuple[SessionEvent, ...]:
        """Publish each durable sequence once and apply transient boundaries in order."""
        if not events:
            return ()
        with self._stream_lock:
            watermark = self._published_stream_sequences.get(session_id, -1)
            pending = self._pending_stream_events.setdefault(session_id, {})
            for event in events:
                if event.sequence > watermark:
                    pending[event.sequence] = event
            next_sequence = watermark + 1
            unpublished_events: list[SessionEvent] = []
            while next_sequence in pending:
                event = pending.pop(next_sequence)
                unpublished_events.append(event)
                next_sequence += 1
            unpublished = tuple(unpublished_events)
            if not unpublished:
                if not pending:
                    self._pending_stream_events.pop(session_id, None)
                return ()
            self._update_streaming_state(session_id=session_id, events=unpublished)
            self._published_stream_sequences[session_id] = unpublished[-1].sequence
            if not pending:
                self._pending_stream_events.pop(session_id, None)
            self._streams.publish(session_id=session_id, events=unpublished)
            return unpublished

    def _advance_stream_revision(self, session_id: str) -> None:
        self._stream_revisions[session_id] = self._stream_revisions.get(session_id, 0) + 1

    def _policy_profile(self) -> PolicyProfile:
        return self.config_store.load().policy

    def _mcp_deployment_current(self) -> bool:
        """Check the active manifest without taking the gateway lock during observation."""
        deployment = self._deployment
        if self._deployment_refusal is not None:
            return False
        if deployment is None or deployment.manifest is None:
            return True
        try:
            return read_manifest_sha256(deployment.manifest) == deployment.manifest_sha256
        except DeploymentError:
            return False

    def _session_end(self) -> ProjectionSessionEnd | None:
        """Return when the platform stops this gateway, as its manifest sets it."""
        end = None if self._deployment is None else self._deployment.session_end
        return None if end is None else projection_session_end(end.ends_at, end.notice_seconds)

    @_serialized_state
    def _deployment_change_refusal(self) -> str | None:
        """Apply a narrowing manifest change before dispatch, and refuse any other change."""
        deployment = self._deployment
        if deployment is None or deployment.manifest is None or self._deployment_refusal:
            return self._deployment_refusal
        try:
            if read_manifest_sha256(deployment.manifest) == deployment.manifest_sha256:
                return None
            updated = load_project_deployment(
                deployment.manifest, project_root=self.project.root, env=self.env
            )
            unchanged = replace(
                updated, policy=deployment.policy, manifest_sha256=deployment.manifest_sha256
            )
            # Credential backends bind the credential store when the gateway starts.
            if (
                unchanged != deployment
                or updated.policy.allowed_credential_backends
                != deployment.policy.allowed_credential_backends
            ):
                raise DeploymentError(
                    "deployment-change", "the manifest changed more than its policy"
                )
            try:
                validate_policy_restriction(updated.policy, deployment.policy)
                self.config_store.apply_deployment_policy(updated.policy)
            except (PolicyInputError, ProjectConfigError) as error:
                raise DeploymentError(
                    "deployment-change",
                    "the changed manifest policy is wider or conflicts with project settings",
                ) from error
        except ProjectStateError as error:
            self._deployment_refusal = (
                str(error)
                if isinstance(error, DeploymentError)
                else str(DeploymentError("deployment-manifest", str(error)))
            )
            return self._deployment_refusal
        self._deployment = updated
        self._deployment_policy = updated.policy
        return None

    def _prepare_model_connection(self, connection_id: str) -> None:
        if connection_id in self._model_connections:
            return
        try:
            model_source = model_source_for_connection(connection_id)
        except ProjectConfigError:
            return
        available_sources = {option.source_id for option in model_source_options(self.env)}
        if model_source not in available_sources:
            raise CapabilityNotOfferedError
        try:
            self._configure_model_source(model_source)
        except ProjectConfigError as error:
            raise ModelCatalogError(str(error)) from error

    @_serialized_state
    def _resolve_model_connection(
        self,
        connection_id: str,
        *,
        token: str | None,
        base_url: str | None,
    ) -> ModelConnection:
        connection = self._model_connections.get(connection_id)
        if connection is None:
            raise ModelCatalogError(f"unknown model connection: {connection_id}")
        if connection_id != "custom-api":
            if base_url is not None:
                raise ModelCatalogError("base_url is only accepted for Custom API")
            return connection
        if base_url is None:
            raise ModelCatalogError("Custom API requires a server URL")
        normalized = base_url.strip().rstrip("/")
        # A candidate credential belongs to its own origin until selection succeeds.
        return custom_model_connection(
            normalized, has_token=bool(token or self._custom_api_key(normalized))
        )

    def _custom_api_key(self, base_url: str | None) -> str | None:
        candidate = self.credential_store.process_value(_custom_catalog_binding(base_url))
        if candidate is not None:
            return candidate
        with suppress(ModelSettingsError):
            if self.settings_store.load().profile(
                "custom-api"
            ).base_url == base_url and self._custom_credential_base_url in {None, base_url}:
                return self.credential_store.resolve("HEARTWOOD_CUSTOM_MODEL_API_KEY")
        return self.env.get("HEARTWOOD_CUSTOM_MODEL_API_KEY")

    def _activate_custom_credential(
        self, connection: ModelConnection, previous: ModelProfile | None
    ) -> None:
        binding = "HEARTWOOD_CUSTOM_MODEL_API_KEY"
        candidate = _custom_catalog_binding(connection.base_url)
        if connection.api_key_env is not None and (
            key := self.credential_store.process_value(candidate)
        ):
            self.credential_store.save(binding, key)
            self._custom_credential_base_url = connection.base_url
            self.credential_store.discard_process_value(candidate)
        elif previous is None or previous.base_url != connection.base_url:
            self.credential_store.discard_process_value(binding)
            self._custom_credential_base_url = None

    def _running_managed_model_budgets(
        self, connection: ModelConnection, execution_model: str
    ) -> tuple[int, int]:
        """Resolve the full window of a launcher-owned model route."""
        try:
            runtime_socket_path(self.env)
        except ValueError as error:
            raise ModelCatalogError(str(error)) from error

        declared = connection.declared_model(execution_model)
        context = None if declared is None else declared.context_window_tokens
        bound_context = self.env.get("HEARTWOOD_LOCAL_MODEL_CONTEXT")
        if bound_context is not None:
            try:
                context = int(bound_context)
            except ValueError:
                raise ModelCatalogError(
                    "HEARTWOOD_LOCAL_MODEL_CONTEXT is invalid. Enter a token count."
                ) from None
        if context is None:
            context = self._served_managed_model_context(
                connection, connection.provider_model_id(execution_model)
            )
        try:
            return managed_model_token_budgets(context)
        except ValueError as error:
            raise ModelCatalogError(str(error)) from error

    def _served_managed_model_context(self, connection: ModelConnection, model_id: str) -> int:
        self._authorize_model_catalog(connection)
        try:
            with managed_inference_client(self.env) as client:
                response = client.get("models")
                response.raise_for_status()
                payload = response.json()
        except (httpx.HTTPError, OSError, ValueError) as error:
            raise ModelCatalogError(
                "could not read the managed runtime's served model metadata"
            ) from error
        context = _served_model_context(payload, model_id)
        if context is None:
            raise ModelCatalogError(
                "managed runtime context is unknown; set HEARTWOOD_LOCAL_MODEL_CONTEXT "
                "to the launcher-configured window"
            )
        return context

    def _declared_request_endpoint(self, profile: ModelProfile) -> ModelProfile:
        """Move a platform profile to the request path its model declaration selects."""
        connection = self._model_connections.get(profile.profile_id)
        if connection is None or connection.source != "platform":
            return profile
        try:
            declared = replace(profile, policy_endpoint=connection.request_endpoint(profile.model))
        except ModelCatalogError:
            return profile
        # Only the path suffix may change; another origin or route stays as saved.
        return (
            declared
            if connection.matches_profile(declared)
            and _same_route_base(profile.policy_endpoint, declared.policy_endpoint)
            else profile
        )

    def _require_listed_platform_model(self, profile: ModelProfile) -> None:
        """Refuse a platform route whose model the platform no longer lists for this identity."""
        connection = matching_model_connection(profile, self._model_connections.values())
        if connection is None or connection.source != "platform":
            return
        self.discover_models(connection.connection_id, refresh=True)
        catalog = self.model_catalog_service.cached(connection.connection_id)
        if catalog is None:  # pragma: no cover - discovery caches its result
            raise ModelCatalogError("model catalog did not cache the discovery result")
        _catalog_entry(catalog, connection.provider_model_id(profile.model))

    def _subscription_connection(self, connection_id: str) -> ModelConnection:
        connection = self._model_connections.get(connection_id)
        if connection is None:
            raise ModelCatalogError(f"unknown model connection: {connection_id}")
        if (
            connection.protocol != "subscription"
            or connection.connection_id != self.subscription_provider.connection_id
        ):
            raise ModelCatalogError("this model connection does not support account sign-in")
        return connection

    def _subscription_credential_status(self) -> str:
        try:
            return "available" if self.subscription_provider.credential_available() else "missing"
        except SubscriptionError:
            return "missing"

    def _safe_connection(
        self,
        connection: ModelConnection,
        credential_env: Mapping[str, str],
        subscription_status: str | None,
    ) -> dict[str, object]:
        payload = connection.safe_dict(credential_env)
        if connection.protocol == "subscription":
            payload["credential_status"] = subscription_status or "missing"
        return payload

    def _custom_policy(self, connection: ModelConnection, current: PolicyProfile) -> PolicyProfile:
        if connection.catalog_endpoint is None or connection.policy_endpoint is None:
            raise ModelCatalogError("Custom API requires catalog and completion endpoints")
        if self._deployment_policy is not None:
            # Route selection never adds authority to an operator-owned ceiling.
            # Existing catalog and inference admission check the current policy.
            return current
        adapter = select_platform_adapter(self.env)
        if "custom" not in adapter.capabilities().model_sources:
            raise CapabilityNotOfferedError
        default_policy = adapter.default_policy_profile()
        if current.platform_id != adapter.adapter_id or current.policy_id not in {
            default_policy.policy_id,
            f"{adapter.adapter_id}-custom-api",
        }:
            return current
        credential_allowlist = default_policy.credential_allowlist
        if connection.credential_reference is not None:
            credential_allowlist = (
                *credential_allowlist,
                connection.credential_reference,
            )
        responses_endpoints = (
            (connection.policy_endpoint.removesuffix("/chat/completions") + "/responses",)
            if connection.policy_endpoint.endswith("/chat/completions")
            else ()
        )
        return default_policy.model_copy(
            update={
                "policy_id": f"{adapter.adapter_id}-custom-api",
                "allowed_model_endpoints": tuple(
                    dict.fromkeys(
                        (
                            *default_policy.allowed_model_endpoints,
                            connection.policy_endpoint,
                            *responses_endpoints,
                        )
                    )
                ),
                "allowed_model_catalog_endpoints": (
                    *default_policy.allowed_model_catalog_endpoints,
                    connection.catalog_endpoint,
                ),
                "credential_allowlist": tuple(dict.fromkeys(credential_allowlist)),
                "allowed_data_destinations": current.allowed_data_destinations,
                "notes": "Generic project policy for one explicitly selected Custom API route.",
            }
        )

    def _authorize_model_catalog(self, connection: ModelConnection) -> None:
        if connection.catalog_endpoint is None:
            raise ModelCatalogError("model connection does not define a catalog endpoint")
        policy = self._policy_profile()
        if connection.connection_id == "custom-api":
            policy = self._custom_policy(connection, policy)
        # Discovery sends no project content, so data-destination restrictions do not apply.
        catalog_policy = policy.model_copy(
            update={
                "allowed_model_endpoints": policy.allowed_model_catalog_endpoints,
                "allowed_data_destinations": None,
            }
        )
        decision = ModelPolicyEngine(catalog_policy).evaluate(
            endpoint=connection.catalog_endpoint,
            capability_tier="supervised",
            credential_reference=connection.credential_reference,
            decision_id=f"model-catalog-{connection.connection_id}",
            purpose=f"model catalog {connection.connection_id}",
        )
        if decision.decision != "allow":
            raise ModelCatalogError(f"model catalog discovery denied: {decision.reason}")

    def _remember_runtime_credential(
        self,
        connection: ModelConnection,
        token: str,
        *,
        remember: bool,
    ) -> None:
        if connection.credential_kind != "environment" or connection.api_key_env is None:
            raise ModelCatalogError("this model connection does not accept an API key")
        if not token.strip():
            raise ModelCatalogError("API key must not be empty")
        if remember and connection.connection_id == "custom-api":
            raise ModelCatalogError(
                "Custom service tokens are process-only because they are tied to a server URL"
            )
        binding = (
            _custom_catalog_binding(connection.base_url)
            if connection.connection_id == "custom-api"
            else connection.api_key_env
        )
        try:
            self.credential_store.save(binding, token, remember=remember)
        except CredentialStoreError as error:
            raise ModelCatalogError(str(error)) from error

    def _credential_environment(self, *, strict: bool = True) -> dict[str, str]:
        credential_env = self.credential_store.environment(
            tuple(self._credential_binding_ids()),
            tolerate_backend_errors=not strict,
        )
        if self._custom_credential_base_url is None:
            return credential_env
        with suppress(ModelSettingsError):
            if self.settings_store.load().profile("custom-api").base_url == (
                self._custom_credential_base_url
            ):
                return credential_env
        binding = "HEARTWOOD_CUSTOM_MODEL_API_KEY"
        credential_env.pop(binding, None)
        if key := self.env.get(binding):
            credential_env[binding] = key
        return credential_env

    def _credential_binding_ids(self) -> set[str]:
        bindings = {
            connection.api_key_env
            for connection in self._model_connections.values()
            if connection.credential_kind == "environment" and connection.api_key_env is not None
        }
        try:
            settings = self.settings_store.load()
        except ModelSettingsError:
            return bindings
        bindings.update(
            profile.api_key_env
            for profile in settings.profiles
            if profile.credential_kind == "environment" and profile.api_key_env is not None
        )
        return bindings

    @_serialized_state
    def _active_service_session_ids(self) -> tuple[str, ...]:
        active: list[str] = []
        for session_id, service in self._services.items():
            projection = project_session(
                service.replay_complete_reports(),
                session_id=session_id,
                streaming_text=self._streaming_text.get(session_id, ""),
                stream_epoch=self._stream_epoch,
                stream_revision=self._stream_revisions.get(session_id, 0),
            )
            if projection.lifecycle.status in {
                SessionLifecycle.RUNNING,
                SessionLifecycle.PAUSED,
                SessionLifecycle.WAITING_FOR_CONFIRMATION,
            }:
                active.append(session_id)
        return tuple(sorted(active))

    @_serialized_state
    def _reset_services(self) -> None:
        """Detach every cached service; a worker's close finishes outside the state lock.

        A service whose close fails stays cached and owned, so a later reset or stop
        retries it; a worker close retries an unobserved revocation itself.
        """
        self._settle_releases_locked()
        services = tuple(self._services.items())
        failed: dict[str, SessionService] = {}
        configurations = dict(self._service_configurations)
        self._services.clear()
        self._service_configurations.clear()
        failed_configurations: dict[str, _ServiceConfiguration] = {}
        errors: list[Exception] = []
        for session_id, service in services:
            configuration = configurations.get(session_id)
            try:
                closed = self._close_service(service)
            except Exception as error:
                failed[session_id] = service
                if configuration is not None:
                    failed_configurations[session_id] = configuration
                errors.append(error)
                continue
            if not closed:
                self._releasing[session_id] = (service, configuration)
            self._discard_transient_state(session_id)
        self._services = failed
        self._service_configurations = failed_configurations
        if errors:
            raise ExceptionGroup("unable to close all session services", errors)

    def _finish_releases(self) -> None:
        """Make each worker close attempt revocation once more, and wait a bounded time.

        A close that still fails leaves its session owned, and a later stop retries it.
        """
        with self._state_lock:
            workers = [
                self._worker_sessions[id(service)] for service, _ in self._releasing.values()
            ]
        for worker in workers:
            worker.stop_retrying()
            worker.close()
        for worker in workers:
            worker.wait_closed()
        with self._state_lock:
            failed = self._settle_releases_locked()
            errors = [
                WorkerAttemptError(f"worker close is still in progress for session {session_id}")
                for session_id in self._releasing
                if session_id not in failed
            ] + [
                WorkerAttemptError(f"worker close failed for session {session_id}")
                for session_id in failed
            ]
        if errors:
            raise ExceptionGroup("unable to close all session services", errors)

    def _settle_releases_locked(self) -> tuple[str, ...]:
        """Forget closed worker services, and cache again those whose deferred close failed.

        A service is cached again only once its attempt's revocation is recorded; one whose
        close stopped retrying an unobserved revocation stays detached and refused.
        Returns the sessions whose close failed.
        """
        failed: list[str] = []
        for session_id, (service, configuration) in tuple(self._releasing.items()):
            worker = self._worker_sessions[id(service)]
            if worker.closing:
                continue
            if worker.wait_closed(0):
                del self._releasing[session_id]
                self._worker_sessions.pop(id(service), None)
                self._mcp_adapters.pop(id(service), None)
                continue
            failed.append(session_id)
            if worker.revocation_pending:
                continue
            del self._releasing[session_id]
            self._services[session_id] = service
            if configuration is not None:
                self._service_configurations[session_id] = configuration
        return tuple(failed)

    def _discard_transient_state(self, session_id: str) -> None:
        with self._stream_lock:
            had_transient_state = (
                session_id in self._streaming_active or session_id in self._streaming_text
            )
            self._streaming_active.discard(session_id)
            self._streaming_text.pop(session_id, None)
            if had_transient_state:
                self._advance_stream_revision(session_id)
                self._streams.notify(session_id=session_id)

    def _close_service(self, service: SessionService) -> bool:
        """Close a service; return false when its worker finishes the close on its own thread."""
        worker = self._worker_sessions.get(id(service))
        if worker is None:
            service.close()
            return True
        if not worker.close():
            return False
        self._worker_sessions.pop(id(service), None)
        self._mcp_adapters.pop(id(service), None)
        return True

    @_serialized_state
    def _save_model_selection(
        self,
        source: str | None,
        settings: ModelSettings,
        *,
        previous: ModelSettings | None = None,
        policy: PolicyProfile | None = None,
    ) -> None:
        self._require_permitted_route(settings, previous=previous, policy=policy)
        if policy is not None:
            if not isinstance(self.settings_store, ProjectModelSettingsStore):
                self.settings_store.save(settings)
            self.config_store.update(
                lambda current: replace(
                    current.with_model_selection(source, settings), policy=policy
                )
            )
            return
        if isinstance(self.settings_store, ProjectModelSettingsStore):
            self.settings_store.save_selection(source, settings)
            return
        self.settings_store.save(settings)
        self.config_store.select_model_source(source, settings)

    def _route_data_handling(self, settings: ModelSettings) -> ModelDataHandling | None:
        try:
            profile = settings.profile()
        except ModelSettingsError:
            return None
        return route_data_handling(profile, self._model_connections.values())

    def _route_decision(self, profile: ModelProfile) -> ModelCallDecision:
        """Return the policy decision that each model call through this route receives."""
        return route_policy_decision(
            profile, self._policy_profile(), self._model_connections.values()
        )

    def _require_permitted_route(
        self,
        settings: ModelSettings,
        *,
        previous: ModelSettings | None = None,
        policy: PolicyProfile | None = None,
    ) -> None:
        """Refuse to select a route that the policy refuses before each model call.

        A write given the `previous` settings is checked only when it changes the active
        route, so editing or removing another profile never depends on the active one.
        """
        if settings.active_profile is None:
            return
        if (
            previous is not None
            and previous.active_profile == settings.active_profile
            and previous.profile() == settings.profile()
        ):
            return
        policy = self._policy_profile() if policy is None else policy
        allowed = policy.allowed_data_destinations
        data_handling = self._route_data_handling(settings)
        if allowed is not None:
            if data_handling is None:
                raise ModelSettingsError(
                    "this deployment requires declared data handling; the selected route has none"
                )
            if data_handling.destination not in allowed:
                raise ModelSettingsError(
                    f"this deployment does not permit the {data_handling.destination} "
                    "data destination"
                )
        decision = route_policy_decision(
            settings.profile(), policy, self._model_connections.values()
        )
        if decision.decision != "allow":
            raise ModelSettingsError(f"the policy does not permit this route: {decision.reason}")

    def _credentials_isolated(self, settings: ModelSettings, *, model_source: str | None) -> bool:
        """Return whether a model route keeps its credential from the agent tool runtime."""
        if self.backend_id in {"deterministic", "deterministic-local"}:
            # The deterministic backend calls no model and holds no credential.
            return True
        return self._credential_isolation(
            settings, model_source=model_source
        ).unattended_actions_allowed

    def _credential_isolation(
        self,
        settings: ModelSettings,
        *,
        model_source: str | None,
    ) -> CredentialIsolation:
        try:
            profile = settings.profile()
        except ModelSettingsError:
            profile = None
        return assess_credential_isolation(
            profile,
            self._platform_capabilities,
            model_source=model_source,
            model_connections=self._model_connections.values(),
        )

    @_serialized_state
    def _reload_model_connections(self) -> None:
        configured = self.config_store.load().additional_connections
        allowed_connection_ids = {option.connection_id for option in model_source_options(self.env)}
        loaded = active_model_connections(
            self._base_model_connections,
            configured,
            allowed_connection_ids=allowed_connection_ids,
        )
        previous_ids = set(self._model_connections)
        self._model_connections = {connection.connection_id: connection for connection in loaded}
        for connection_id in previous_ids | set(self._model_connections):
            self.model_catalog_service.invalidate(connection_id)

    def _model_source_for_connection(self, connection: ModelConnection) -> str:
        try:
            return model_source_for_connection(connection.connection_id)
        except ProjectConfigError:
            if connection.source == "platform":
                return connection.connection_id
            raise

    def _model_source_for_profile(self, profile: ModelProfile) -> str:
        if profile.is_local:
            return "heartwood"
        connection = matching_model_connection(profile, self._model_connections.values())
        if connection is not None:
            return self._model_source_for_connection(connection)
        return "custom"


def _custom_catalog_binding(base_url: str | None) -> str:
    digest = hashlib.sha256((base_url or "").encode()).hexdigest().upper()
    return f"HEARTWOOD_CUSTOM_CATALOG_{digest}"


def _model_source_access(
    config: ProjectConfig,
) -> tuple[str, PolicyProfile, tuple[ModelConnection, ...]]:
    return config.platform_id, config.policy, config.additional_connections


def _data_handling_fields(data_handling: ModelDataHandling | None) -> dict[str, object]:
    return {
        "data_handling": None if data_handling is None else data_handling.model_dump(mode="json"),
        "data_handling_summary": data_handling_summary(data_handling),
    }


def _runtime_resource_root() -> Path:
    module_dir = Path(__file__).resolve().parent
    packaged = module_dir / "_bundled"
    if packaged.is_dir():
        return packaged
    if len(module_dir.parents) > 4:
        source_root = module_dir.parents[4]
        if source_root / "packages/gateway/src/heartwood/gateway" == module_dir:
            return source_root
    raise RuntimeError("Gateway package is missing bundled runtime resources")


def _clears_streaming_text(event: SessionEvent) -> bool:
    kind = str(event.kind)
    if kind == EventKind.AGENT_MESSAGE_EMITTED.value:
        return True
    if kind == EventKind.ERROR_RECORDED.value:
        return event.payload.get("affects_lifecycle") is not False
    if kind in {
        EventKind.CONFIRMATION_REQUESTED.value,
        EventKind.SESSION_PAUSED.value,
    }:
        return True
    if kind != EventKind.AGENT_LIFECYCLE_UPDATED.value:
        return False
    return event.payload.get("status") != "running"


def _starts_streaming_text(event: SessionEvent) -> bool:
    return (
        str(event.kind) == EventKind.AGENT_LIFECYCLE_UPDATED.value
        and event.payload.get("status") == "running"
    )


def _unrecoverable_refusal(
    events: tuple[SessionEvent, ...], projection: SessionProjection, command_kind: str
) -> str | None:
    """Return why a session that cannot continue refuses a command, if it does.

    A session whose revoked worker left work that no replacement can continue is refused
    for that reason, as the service refuses a command such a worker's retained work blocks.
    """
    reason = command_unavailable_reason(projection, command_kind)
    if reason is None:
        return None
    attempt = current_worker_attempt(events)
    blocker = (
        worker_replacement_blocker(events)
        if attempt is not None and attempt.phase == "revoked"
        else None
    )
    return reason if blocker is None else f"{blocker}; continue in a new session"


def _review_mode_unavailable_reason(
    mode: ActionReviewMode, *, allowed: Sequence[str], sandboxed: bool, credentials_isolated: bool
) -> str | None:
    """Explain why the execution boundary, ceiling or credential boundary excludes a mode.

    A launch without isolated workers can never apply sandbox review, whatever its policy
    lists, so that is the reason reported; the policy is named only where it is the limit.
    """
    if mode == "review-outside-effects" and not sandboxed:
        return "Requires sessions that run in an isolated worker."
    if mode not in allowed:
        return "Not permitted by this deployment's policy."
    if mode != "review-all" and not sandboxed and not credentials_isolated:
        return (
            "Unavailable until the selected model route is credential-free or platform-isolated: "
            "a model credential is otherwise not isolated from the agent tool runtime."
        )
    return None


def _same_route_base(first: str, second: str) -> bool:
    def base(endpoint: str) -> str:
        return endpoint.removesuffix("/chat/completions").removesuffix("/responses")

    return base(first) == base(second)


def _served_model_context(payload: object, model_id: str) -> int | None:
    """Read vLLM's full served window for exactly one model alias."""
    models = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(models, list):
        return None
    # Catalog compatibility can expose an input limit with different semantics.
    contexts = [
        model.get("max_model_len")
        for model in models
        if isinstance(model, dict) and model.get("id") == model_id
    ]
    context = contexts[0] if len(contexts) == 1 else None
    return context if type(context) is int else None


def _catalog_entry(catalog: ModelCatalog, model_id: str) -> ModelCatalogEntry:
    selected = model_id.strip()
    for entry in catalog.models:
        if selected in {entry.model_id, entry.execution_model}:
            if entry.availability == "unsupported":
                raise ModelCatalogError(
                    f"model is unavailable for OpenHands: {entry.reason}",
                    code=BackendErrorCode.MODEL_CONFIGURATION_INVALID,
                )
            return entry
    raise ModelCatalogError(
        f"model is not in the model list for this identity: {model_id}",
        code=BackendErrorCode.MODEL_CONFIGURATION_INVALID,
    )
