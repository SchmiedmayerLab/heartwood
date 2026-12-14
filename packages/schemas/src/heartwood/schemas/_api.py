# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""Strict request models and typed JSON responses shared by every interface."""

from __future__ import annotations

import json
from copy import deepcopy
from typing import Annotated, Literal, NotRequired, TypedDict, cast

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    TypeAdapter,
    with_config,
)

from heartwood.schemas._connections import DataDestination, RetentionAuthority
from heartwood.schemas._platform_metadata import ReasoningEffort
from heartwood.schemas._records import ActionReviewMode, CapabilityTier
from heartwood.schemas.experiments import ExperimentCollection, ExperimentExport
from heartwood.schemas.planning import PlanningEstimateRequest, PlanningProjection
from heartwood.schemas.python_environment import PythonEnvironmentSnapshot
from heartwood.schemas.workflows import WorkflowCatalog, WorkflowRequest

__all__ = [
    "ActionModeOptionResponse",
    "ActionPresentationResponse",
    "ActionReviewRequest",
    "ActionSettingsResponse",
    "ApiRequest",
    "AuditExportResponse",
    "CredentialBindingStatusResponse",
    "CredentialIsolationResponse",
    "CredentialSettingsResponse",
    "CredentialStoreAvailabilityResponse",
    "CustomLocalModelDownloadRequest",
    "EffectivePolicyResponse",
    "GpuCapacityResponse",
    "GpuEnvironmentResponse",
    "LocalModelChoiceResponse",
    "LocalModelImportRequest",
    "LocalModelImportResponse",
    "McpAuthenticationResponse",
    "McpCapabilityResponse",
    "McpDestinationResponse",
    "McpDiscoveredToolResponse",
    "McpOperationResponse",
    "McpOperationsResponse",
    "McpOptionalCapabilityResponse",
    "McpSelectedToolResponse",
    "McpServerAddRequest",
    "McpServerEnabledRequest",
    "McpServerResponse",
    "McpServerTestRequest",
    "McpServerTestResponse",
    "McpServerToolsRequest",
    "McpServersResponse",
    "McpToolAnnotationsResponse",
    "McpToolChoice",
    "ModelArtifactResponse",
    "ModelArtifactsResponse",
    "ModelCatalogEntryResponse",
    "ModelCatalogRequest",
    "ModelCatalogResponse",
    "ModelConnectRequest",
    "ModelConnectionResponse",
    "ModelDataHandlingResponse",
    "ModelDownloadRequest",
    "ModelDownloadResponse",
    "ModelPresetResponse",
    "ModelProfileRequest",
    "ModelProfileResponse",
    "ModelRepositoryPlanResponse",
    "ModelRepositoryRequest",
    "ModelSelectionRequest",
    "ModelSettingsResponse",
    "ModelSnapshotResponse",
    "ModelSourceOptionResponse",
    "ModelSourceRequest",
    "ModelTransferExportRequest",
    "ModelTransferImportRequest",
    "ModelTransferInspectRequest",
    "ModelTransferPlanResponse",
    "ModelTransferResponse",
    "ModelValidationResponse",
    "PlatformCapabilitiesResponse",
    "PolicyDecisionResponse",
    "ProjectReadinessResponse",
    "ReadinessCheckResponse",
    "ReasoningEffortRequest",
    "ReasoningEffortResponse",
    "SessionCreateRequest",
    "SessionListResponse",
    "SessionRenameRequest",
    "SessionSummaryResponse",
    "SignInDisplayResponse",
    "SkillInspectRequest",
    "SkillInstallRequest",
    "SkillLocalInspectRequest",
    "SkillLocalInstallRequest",
    "SkillRefreshRequest",
    "SkillSettingsResponse",
    "SkillSummaryResponse",
    "SpecialistRoleResponse",
    "SpecialistSettingsResponse",
    "StartupPlanResponse",
    "SubscriptionDeviceLoginRequest",
    "SubscriptionDeviceLoginResponse",
    "SubscriptionDevicePollRequest",
    "WorkspaceChangeResponse",
    "WorkspaceChangesResponse",
    "WorkspaceDiffResponse",
    "WorkspaceFileResponse",
    "WorkspaceLimitsResponse",
    "WorkspaceTreeEntryResponse",
    "WorkspaceTreeResponse",
    "api_contract_schema",
    "api_response",
]

type CredentialKind = Literal["environment", "file", "managed-identity", "none"]
type CredentialStatus = Literal["available", "configured", "missing"]
type CredentialIsolationStatus = Literal[
    "not-configured",
    "not-required",
    "review-required",
    "qualified",
]
type CredentialIsolationBoundary = Literal[
    "none",
    "credential-free",
    "application-scrubbed",
    "platform-isolated",
]
type InterfaceKind = Literal["terminal", "web", "notebook"]
type LocalModelQualification = Literal["unvalidated", "qualified"]
type LocalModelRuntime = Literal["llama-cpp", "vllm"]
type LocalModelTier = Literal["standard", "powerful", "maximum"]
type ModelSource = Literal[
    "anthropic",
    "custom",
    "heartwood",
    "openai",
    "openai-subscription",
    "stanford-ai-api-gateway",
]
type ToolCallParser = Literal["hermes", "muse_glimmer", "openai", "qwen3_coder"]
type ReasoningParser = Literal["muse_glimmer"]


class ApiRequest(BaseModel):
    """Base for immutable request bodies accepted at public boundaries."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


class SessionCreateRequest(ApiRequest):
    """Create one session with an optional title."""

    title: str | None = None


class SessionRenameRequest(ApiRequest):
    """Rename one existing session."""

    title: str = Field(min_length=1)


class ActionReviewRequest(ApiRequest):
    """Select the action-review mode."""

    mode: ActionReviewMode


class ModelDownloadRequest(ApiRequest):
    """Download one catalog model."""

    model_id: str = Field(min_length=1)


class ModelRepositoryRequest(ApiRequest):
    """Inspect one Hugging Face model repository."""

    repository: str = Field(min_length=1)
    revision: str | None = None


class CustomLocalModelDownloadRequest(ModelRepositoryRequest):
    """Download one automatically inspected Hugging Face model."""


class LocalModelImportRequest(ApiRequest):
    """Import reviewed local model weights into project storage."""

    path: str = Field(min_length=1)
    repository: str = Field(min_length=1)
    revision: str = Field(min_length=1)
    license: str = Field(min_length=1)
    context_window: int | None = Field(default=None, ge=2_048)


class ModelTransferInspectRequest(ApiRequest):
    """Inspect one portable Heartwood model bundle without importing it."""

    path: str = Field(min_length=1)


class ModelTransferExportRequest(ApiRequest):
    """Export the selected Heartwood-managed model to one new bundle path."""

    path: str = Field(min_length=1)


class ModelTransferImportRequest(ModelTransferInspectRequest):
    """Import one inspected bundle after explicit license review."""

    approved: bool
    manifest_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class ModelSourceRequest(ApiRequest):
    """Select one approachable model-source path."""

    source_id: ModelSource


class ModelCatalogRequest(ApiRequest):
    """Discover models from one configured connection."""

    connection_id: str = Field(min_length=1)
    token: str | None = None
    base_url: str | None = None
    refresh: bool = False
    remember: bool = False


class ModelConnectRequest(ApiRequest):
    """Connect one discovered or manually entered model."""

    connection_id: str = Field(min_length=1)
    model_id: str = Field(min_length=1)
    token: str | None = None
    base_url: str | None = None
    manual: bool = False
    remember: bool = False


class ModelProfileRequest(ApiRequest):
    """Create or replace one API-safe model profile."""

    profile_id: str = Field(min_length=1)
    model: str = Field(min_length=1)
    policy_endpoint: str = Field(min_length=1)
    capability_tier: CapabilityTier = "supervised"
    base_url: str | None = None
    credential_kind: CredentialKind = "environment"
    auth_type: Literal["api_key", "subscription"] = "api_key"
    subscription_vendor: str | None = None
    api_key_env: str | None = None
    api_key_file: str | None = None
    api_version: str | None = None
    aws_region_name: str | None = None
    aws_profile_name: str | None = None
    max_input_tokens: int | None = Field(default=None, ge=1)
    max_output_tokens: int | None = Field(default=None, ge=1)
    reasoning_effort: str | None = Field(default=None, min_length=1)
    reasoning_efforts: list[str] = Field(default_factory=list)
    description: str | None = None


class ReasoningEffortRequest(ApiRequest):
    """Select a profile or session reasoning effort; null removes the selection."""

    reasoning_effort: str | None = Field(min_length=1)


class SubscriptionDeviceLoginRequest(ApiRequest):
    """Start an explicitly accepted subscription device login."""

    connection_id: str = Field(min_length=1)
    terms_accepted: Literal[True]


class SubscriptionDevicePollRequest(ApiRequest):
    """Poll one subscription device login."""

    connection_id: str = Field(min_length=1)
    login_id: str = Field(min_length=1)


class ModelSelectionRequest(ApiRequest):
    """Select one saved model profile."""

    profile_id: str = Field(min_length=1)


class SkillInspectRequest(ApiRequest):
    """Inspect one Skill from a deployment-approved signed source."""

    name: str = Field(min_length=1)
    source_id: str | None = Field(default=None, min_length=1)


class SkillInstallRequest(SkillInspectRequest):
    """Install one explicitly approved signed Skill revision."""

    approved: bool
    expected_tree_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class SkillLocalInspectRequest(ApiRequest):
    """Inspect one advanced local Agent Skill source."""

    source: str = Field(min_length=1)


class SkillLocalInstallRequest(SkillLocalInspectRequest):
    """Install one explicitly approved local, unreviewed Skill revision."""

    approved: bool
    expected_tree_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class SkillRefreshRequest(ApiRequest):
    """Refresh all configured signed sources or one named source."""

    source_id: str | None = Field(default=None, min_length=1)


class McpServerAddRequest(ApiRequest):
    """Add one research MCP server at a deployment-approved origin."""

    server_id: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{0,23}$")
    label: str = Field(min_length=1, max_length=80)
    url: str = Field(min_length=1, max_length=512)
    token: str | None = None
    remember: bool = False


class McpServerTestRequest(ApiRequest):
    """Connect to one research MCP server and list its tools."""

    token: str | None = None
    remember: bool = False


class McpToolChoice(ApiRequest):
    """One tool and the digest of the definition the researcher reviewed."""

    name: str = Field(min_length=1, max_length=40)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class McpServerToolsRequest(ApiRequest):
    """Select reviewed tool definitions of one research MCP server."""

    tools: list[McpToolChoice] = Field(max_length=64)
    token: str | None = None
    remember: bool = False


class McpServerEnabledRequest(ApiRequest):
    """Enable or disable one research MCP server for new sessions."""

    enabled: bool


@with_config(ConfigDict(extra="forbid", strict=True))
class _ApiResponse(TypedDict):
    """Inherited strict validation configuration for response mappings."""


class SessionSummaryResponse(_ApiResponse):
    """Researcher-facing session summary."""

    session_id: str
    title: str
    status: Literal["empty", "idle", "waiting", "paused", "error", "recovery-required"]
    created_at: str
    updated_at: str
    event_count: int


class SessionListResponse(_ApiResponse):
    """Ordered session collection."""

    sessions: list[SessionSummaryResponse]


class AuditExportResponse(_ApiResponse):
    """Downloadable scrubbed audit export."""

    filename: str
    content: str


class WorkspaceLimitsResponse(_ApiResponse):
    """Applied workspace-inspection limits."""

    max_tree_entries: int
    max_tree_depth: int
    max_file_bytes: int
    max_file_lines: int
    max_change_entries: int
    max_diff_bytes: int


class WorkspaceTreeEntryResponse(_ApiResponse):
    """One safe project entry in a bounded workspace tree."""

    path: str
    name: str
    kind: Literal["directory", "file", "unsupported"]
    depth: int
    size_bytes: int | None


class WorkspaceTreeResponse(_ApiResponse):
    """Bounded project tree with private state removed."""

    schema_version: Literal["heartwood.workspace-tree.v1"]
    path: str
    status: Literal["available", "truncated"]
    entries: list[WorkspaceTreeEntryResponse]
    truncated: bool
    limits: WorkspaceLimitsResponse


class WorkspaceFileResponse(_ApiResponse):
    """Bounded read-only project file."""

    schema_version: Literal["heartwood.workspace-file.v1"]
    path: str
    status: Literal["available", "binary", "truncated", "unavailable", "unsupported"]
    content: str | None
    size_bytes: int | None
    bytes_read: int
    line_count: int
    truncated: bool
    message: str | None


class WorkspaceChangeResponse(_ApiResponse):
    """One changed project path from Git or structured session evidence."""

    path: str
    status: Literal["added", "deleted", "modified"]
    source: Literal["git", "session-action"]
    action_ids: list[str]


class WorkspaceChangesResponse(_ApiResponse):
    """Bounded changed-file list for one project and session."""

    schema_version: Literal["heartwood.workspace-changes.v1"]
    status: Literal["available", "non-git", "truncated", "unavailable", "unsupported"]
    source: Literal["git", "session-actions", "unavailable"]
    changes: list[WorkspaceChangeResponse]
    truncated: bool
    message: str | None
    limits: WorkspaceLimitsResponse


class WorkspaceDiffResponse(_ApiResponse):
    """Bounded read-only original and modified file contents."""

    schema_version: Literal["heartwood.workspace-diff.v1"]
    path: str
    status: Literal[
        "available",
        "binary",
        "truncated",
        "unavailable",
        "non-git",
        "unsupported",
    ]
    source: Literal["git", "session-action", "unavailable"]
    original: str | None
    modified: str | None
    truncated: bool
    message: str | None


class ActionModeOptionResponse(_ApiResponse):
    """One review mode, the rules it applies automatically, and its availability."""

    mode: ActionReviewMode
    label: str
    description: str
    automatic: list[str]
    allowed: bool
    unavailable_reason: str | None


class ActionPresentationResponse(_ApiResponse):
    """Shared researcher-facing action terminology."""

    risk_labels: dict[str, str]
    state_labels: dict[str, str]
    tool_labels: dict[str, str]
    other_tool_label_template: str
    unknown_risk_label: str
    unknown_tool_label: str


class ActionSettingsResponse(_ApiResponse):
    """The review mode for new action sets and each mode the deployment permits."""

    schema_version: Literal["heartwood.action-settings.v1"]
    review_mode: ActionReviewMode
    default_mode: ActionReviewMode
    scope: Literal["project", "launch"]
    scope_description: str
    presentation: ActionPresentationResponse
    change_allowed: bool
    change_blocked_reason: str | None
    modes: list[ActionModeOptionResponse]


class ReadinessCheckResponse(_ApiResponse):
    """One project readiness result and optional recovery guidance."""

    check_id: str
    status: Literal["pass", "warning", "fail"]
    summary: str
    code: NotRequired[str]
    title: NotRequired[str]
    next_action: NotRequired[str]
    documentation_path: NotRequired[str]


class EffectivePolicyResponse(_ApiResponse):
    """The policy in force for a project and the trusted configuration that bounds it."""

    source: Literal["deployment", "platform"]
    manifest: str | None
    manifest_sha256: str | None
    policy_id: str
    platform_id: str
    deny_egress_by_default: bool
    model_endpoints: list[str]
    model_catalog_endpoints: list[str]
    capability_tiers: list[CapabilityTier]
    action_review_modes: list[ActionReviewMode]
    credential_references: list[str]
    credential_backends: list[Literal["process", "keyring", "mounted-file", "managed-identity"]]
    checkpoint_signer_profiles: list[str] | None
    data_destinations: list[DataDestination] | None
    aggregate_count_floor: int
    isolated_worker: Literal["required", "configured", "not-configured"]
    checkpoint_evidence: Literal["required", "configured", "not-configured"]
    change_refused: str | None


class ProjectReadinessResponse(_ApiResponse):
    """Content-free project readiness projection."""

    state: Literal["ready", "setup-required", "compute-required", "recovery-required"]
    platform_id: str
    project_root: str
    state_root: str
    evidence: list[str]
    checks: list[ReadinessCheckResponse]
    policy: EffectivePolicyResponse


class PlatformCapabilitiesResponse(_ApiResponse):
    """Capabilities owned by one deployment adapter."""

    platform_id: str
    display_name: str
    interfaces: list[InterfaceKind]
    browser_route: Literal["direct", "jupyter-proxy", "unavailable"]
    ingress_modes: list[
        Literal["direct-loopback", "jupyter-proxy", "trusted-proxy", "identity-proxy"]
    ]
    default_ingress_mode: Literal[
        "direct-loopback", "jupyter-proxy", "trusted-proxy", "identity-proxy"
    ]
    managed_runtimes: list[Literal["llama-cpp", "vllm"]]
    scheduler: Literal["none", "provisioned", "slurm"]
    persistent_storage: str
    credential_backends: list[Literal["process", "keyring", "mounted-file", "managed-identity"]]
    model_sources: list[
        Literal[
            "anthropic",
            "custom",
            "heartwood",
            "openai",
            "openai-subscription",
            "stanford-ai-api-gateway",
        ]
    ]
    platform_isolated_model_sources: list[
        Literal[
            "anthropic",
            "custom",
            "heartwood",
            "openai",
            "openai-subscription",
            "stanford-ai-api-gateway",
        ]
    ]
    managed_model_connections: list[str]
    validation_level: Literal["ci", "ci-and-live-synthetic"]


class StartupPlanResponse(_ApiResponse):
    """Shared startup decision for one interaction surface."""

    phase: Literal[
        "project-review",
        "connection-required",
        "credential-required",
        "model-required",
        "compute-required",
        "ready",
        "recovery-required",
    ]
    interface: InterfaceKind
    platform_id: str
    project_root: str
    state_root: str
    summary: str
    next_action: str
    access_url: str | None
    requires_compute: bool
    requires_confirmation: bool
    interface_supported: bool
    readiness: ProjectReadinessResponse
    capabilities: PlatformCapabilitiesResponse


class ModelProfileResponse(_ApiResponse):
    """API-safe model profile without credential material."""

    profile_id: str
    model: str
    policy_endpoint: str
    capability_tier: CapabilityTier
    base_url: str | None
    credential_kind: CredentialKind
    auth_type: Literal["api_key", "subscription"]
    subscription_vendor: str | None
    api_key_env: str | None
    api_key_file: str | None
    api_version: str | None
    aws_region_name: str | None
    aws_profile_name: str | None
    max_input_tokens: int | None
    max_output_tokens: int | None
    reasoning_effort: ReasoningEffort | None
    reasoning_efforts: list[ReasoningEffort]
    description: str | None
    credential_status: NotRequired[CredentialStatus]


class ModelDataHandlingResponse(_ApiResponse):
    """Declared content destination and retention authority of one model route."""

    destination: DataDestination
    retention_authority: RetentionAuthority
    route: str


class ModelConnectionResponse(_ApiResponse):
    """API-safe model connection metadata."""

    connection_id: str
    label: str
    protocol: Literal["anthropic", "openai", "openai-compatible", "static", "subscription"]
    model_prefix: str
    source: Literal["built-in", "platform", "user"]
    credential_kind: CredentialKind
    policy_endpoint: str | None
    catalog_endpoint: str | None
    base_url: str | None
    api_key_env: str | None
    api_key_file: str | None
    api_version: str | None
    aws_region_name: str | None
    aws_profile_name: str | None
    description: str
    static_models: list[str]
    subscription_vendor: str | None
    data_handling: ModelDataHandlingResponse | None
    data_handling_summary: str
    group: Literal[
        "compatible-service",
        "heartwood-managed",
        "hosted-provider",
        "research-environment",
    ]
    group_label: str
    accepts_token: bool
    supports_login: bool
    auth_type: Literal["api_key", "subscription"]
    credential_status: CredentialStatus


class ModelCatalogEntryResponse(_ApiResponse):
    """One normalized provider model."""

    model_id: str
    display_name: str
    execution_model: str
    availability: Literal["available", "experimental", "unsupported"]
    reason: str
    context_window: int | None
    supports_tools: bool | None


class ModelCatalogResponse(_ApiResponse):
    """Discovered models for one connection."""

    schema_version: Literal["heartwood.model-catalog.v1"]
    connection: ModelConnectionResponse
    models: list[ModelCatalogEntryResponse]
    refreshed_at: int


class SubscriptionDeviceLoginResponse(_ApiResponse):
    """Non-secret subscription device-login state."""

    schema_version: Literal["heartwood.subscription-login.v1"]
    login_id: str
    connection_id: str
    verification_url: str
    user_code: str
    poll_interval_seconds: int
    status: Literal["pending", "complete"]


class CredentialStoreAvailabilityResponse(_ApiResponse):
    """Credential-store capabilities without credential values."""

    backends: list[Literal["process", "keyring"]]
    default_backend: Literal["process", "keyring", "deployment"]
    persistence_available: bool
    persistence_description: str


class CredentialBindingStatusResponse(_ApiResponse):
    """Non-secret status for one credential binding."""

    binding_id: str
    configured: bool
    source: Literal["environment", "keyring", "process", "unavailable"] | None
    error: str | None


class CredentialSettingsResponse(_ApiResponse):
    """Credential-store and binding status."""

    store: CredentialStoreAvailabilityResponse
    bindings: list[CredentialBindingStatusResponse]


class McpToolAnnotationsResponse(_ApiResponse):
    """Behavior hints a server advertises for a tool; never authorization."""

    read_only: bool | None
    destructive: bool | None
    idempotent: bool | None
    open_world: bool | None


class McpAuthenticationResponse(_ApiResponse):
    """Authentication state the gateway judges from the token it holds."""

    status: Literal["missing", "valid", "expired", "unknown-expiry"]
    expires_at: str | None


class McpSelectedToolResponse(_ApiResponse):
    """One researcher-selected tool and its reviewed definition digest."""

    name: str
    worker_tool: str
    description: str
    sha256: str
    parameters: str
    definition: str
    annotations: McpToolAnnotationsResponse
    status: Literal["ready", "changed", "missing", "disallowed", "unsupported"]


class McpServerResponse(_ApiResponse):
    """One research MCP server without credential values or references."""

    server_id: str
    label: str
    url: str
    origin: str
    service_id: str | None
    destination: Literal["allowed", "refused"]
    enabled: bool
    authentication: McpAuthenticationResponse
    tools: list[McpSelectedToolResponse]
    enabled_tools: list[str]


class McpDestinationResponse(_ApiResponse):
    """One deployment-approved origin and the tools researchers may select there."""

    service_id: str
    origin: str
    tools: list[str]
    max_result_bytes: int
    credential_binding: str
    private_address: bool


class McpServersResponse(_ApiResponse):
    """Research MCP servers, destinations and availability."""

    availability: Literal["available", "unavailable"]
    unavailable_reason: str | None
    unavailable_code: str | None
    destinations: list[McpDestinationResponse]
    credential_store: CredentialStoreAvailabilityResponse
    servers: list[McpServerResponse]


class McpDiscoveredToolResponse(_ApiResponse):
    """One tool listed by a test; listing authorizes nothing."""

    name: str
    description: str
    sha256: str
    parameters: str
    definition: str
    annotations: McpToolAnnotationsResponse
    allowed: bool
    accepts_operation_binding: bool
    selected: bool
    changed: bool


class McpCapabilityResponse(_ApiResponse):
    """Whether a server advertises a capability Heartwood does not use."""

    advertised: bool
    support: Literal["unsupported"]


class McpOperationResponse(_ApiResponse):
    """One operation a platform service declares, with the permission it requires.

    ``consistent`` is false when the declared operation differs from the role the
    deployment gives the tool or from its read-only hint.
    """

    tool: str
    operation: Literal["submit", "status", "cancel", "proposal"]
    required_permission: str
    permitted: bool | None
    listed: bool
    read_only: bool | None
    consistent: bool


class McpOptionalCapabilityResponse(_ApiResponse):
    """An optional platform capability; one the service does not declare is unavailable."""

    capability: Literal["gpu-resources", "dataset-attachment", "application-discovery"]
    status: Literal["available", "not-permitted", "unavailable"]
    reason: str | None


class McpOperationsResponse(_ApiResponse):
    """What a platform operation service declares; discovery authorizes nothing."""

    status: Literal["available", "unavailable"]
    operations: list[McpOperationResponse]
    capabilities: list[McpOptionalCapabilityResponse]
    limitations: list[str]


class McpServerTestResponse(_ApiResponse):
    """The result of connecting to one server and listing its tools."""

    server: McpServerResponse
    tools: list[McpDiscoveredToolResponse]
    resources: McpCapabilityResponse
    prompts: McpCapabilityResponse
    operations: McpOperationsResponse | None


class CredentialIsolationResponse(_ApiResponse):
    """Model-authentication isolation relative to agent tools."""

    status: CredentialIsolationStatus
    boundary: CredentialIsolationBoundary
    summary: str


class ModelPresetResponse(_ApiResponse):
    """Advanced non-secret provider defaults."""

    preset_id: str
    label: str
    model_prefix: str
    credential_kind: CredentialKind
    api_key_env: str | None
    base_url: str | None
    policy_endpoint: str | None
    description: str


class ModelSourceOptionResponse(_ApiResponse):
    """One approachable model-source option."""

    source_id: ModelSource
    connection_id: str
    label: str
    description: str
    selected: bool


class ReasoningEffortResponse(_ApiResponse):
    """Reasoning effort sent from the next agent turn of a session or of the profile."""

    # The level Heartwood sends: the session's override, otherwise the profile's level.
    selected: ReasoningEffort | None
    source: Literal["session", "profile"] | None
    profile_level: ReasoningEffort | None
    session_level: ReasoningEffort | None
    supported: list[ReasoningEffort]
    # Derived, never recorded: the level OpenHands sends when Heartwood sends none.
    openhands_default: str | None
    openhands_default_known: bool
    # A short level and source for status lines, such as "low (this session)".
    label: str
    summary: str


class ModelSettingsResponse(_ApiResponse):
    """Complete API-safe model configuration."""

    schema_version: Literal["heartwood.model-settings.v1"]
    active_profile: str | None
    model_source: str | None
    profiles: list[ModelProfileResponse]
    connections: list[ModelConnectionResponse]
    presets: list[ModelPresetResponse]
    source_options: list[ModelSourceOptionResponse]
    credential_store: CredentialStoreAvailabilityResponse
    credential_bindings: list[CredentialBindingStatusResponse]
    credential_isolation: CredentialIsolationResponse
    data_handling: ModelDataHandlingResponse | None
    data_handling_summary: str
    reasoning_effort: ReasoningEffortResponse | None


class PolicyDecisionResponse(_ApiResponse):
    """Relevant fields from a model policy decision."""

    schema_version: Literal["heartwood.model-call-decision.v1"]
    decision_id: str
    policy_profile_id: str
    decision: str
    endpoint: str
    capability_tier: CapabilityTier
    reason: str


class ModelValidationResponse(_ApiResponse):
    """Selected model, credential, confirmation, and policy validation."""

    profile: ModelProfileResponse
    credential_status: CredentialStatus
    credential_isolation: CredentialIsolationResponse
    data_handling: ModelDataHandlingResponse | None
    data_handling_summary: str
    action_review_mode: ActionReviewMode
    policy_decision: PolicyDecisionResponse


class ModelArtifactResponse(_ApiResponse):
    """Pinned single-file local model metadata."""

    artifact_id: str
    runtime_profile: str
    purpose: str
    source_repository: str
    source_path: str
    source_revision: str
    artifact_format: str
    artifact_size_bytes: int
    minimum_free_bytes: int
    artifact_sha256: str
    license_posture: str
    model_alias: str
    context_window: int
    minimum_resource_envelope: str | None
    recommended_resource_envelope: str | None
    tier: LocalModelTier
    qualification: LocalModelQualification
    validated_platforms: list[str]
    qualification_test: str | None
    qualification_date: str | None
    qualification_evidence: str | None
    recommended: bool


class ModelDownloadResponse(_ApiResponse):
    """Background model download status."""

    model_id: str
    status: Literal["downloading", "error", "ready"]
    bytes_downloaded: int
    bytes_total: int
    path: str | None
    error: str | None


class LocalModelChoiceResponse(_ApiResponse):
    """One normalized local model choice."""

    model_id: str
    label: str
    purpose: str
    runtime: LocalModelRuntime
    source_repository: str
    source_revision: str
    source_path: str | None
    size_bytes: int
    minimum_free_bytes: int
    license_id: str
    license_posture: str
    catalog_source: Literal["catalog", "transferred", "user-selected"]
    model_type: str | None
    context_window: int
    maximum_context_window: int
    precision: str
    tier: LocalModelTier
    qualification: LocalModelQualification
    minimum_gpu_count: int
    minimum_gpu_memory_bytes: int
    recommended_cpu_count: int
    recommended_ram_bytes: int
    recommended_disk_bytes: int
    tool_call_parser: ToolCallParser | None
    reasoning_parser: ReasoningParser | None
    tensor_parallel_size: int
    startup_seconds_min: int
    startup_seconds_max: int
    download_policy: str | None
    allow_patterns: list[str]
    ignore_patterns: list[str]
    validated_platforms: list[str]
    qualification_test: str | None
    qualification_date: str | None
    qualification_evidence: str | None
    artifact_sha256: str | None
    minimum_resource_envelope: str | None
    recommended_resource_envelope: str | None
    active: bool
    available: bool
    selected: bool
    availability_reason: str
    recommended: bool


class GpuCapacityResponse(_ApiResponse):
    """One currently visible or requestable GPU capacity."""

    label: str
    gpu_model: str
    gpu_count: int
    gpu_memory_bytes: int
    allocation_required: bool
    partition: str | None


class GpuEnvironmentResponse(_ApiResponse):
    """Platform GPU capacities used for local-model recommendations."""

    platform_id: str
    capacities: list[GpuCapacityResponse]


class ModelRepositoryPlanResponse(_ApiResponse):
    """Automatic runtime and resource plan for a model repository."""

    model: LocalModelChoiceResponse
    selection_reason: str


class LocalModelImportResponse(_ApiResponse):
    """Completed local-model import."""

    model: LocalModelChoiceResponse
    path: str
    status: Literal["ready"]


class ModelTransferResponse(_ApiResponse):
    """Background model export or import status."""

    transfer_id: str
    kind: Literal["export", "import"]
    status: Literal["cancelled", "cancelling", "error", "ready", "running"]
    phase: Literal["preparing", "verifying", "exporting", "importing", "selecting", "complete"]
    model_id: str
    label: str
    bytes_processed: int
    bytes_total: int
    bundle_path: str
    sequence: int
    result_path: str | None
    warnings: list[str]
    error: str | None


class ModelTransferPlanResponse(_ApiResponse):
    """Content-safe bundle metadata shown before import approval."""

    bundle_path: str
    bundle_size_bytes: int
    manifest_sha256: str
    file_count: int
    runtime_profile: Literal["llama-cpp-cpu", "vllm-cuda"]
    model: LocalModelChoiceResponse
    warnings: list[str]


class ModelSnapshotResponse(_ApiResponse):
    """Pinned multi-file local model metadata."""

    snapshot_id: str
    runtime_profile: str
    purpose: str
    source_repository: str
    source_revision: str
    expected_size_bytes: int
    minimum_free_bytes: int
    license_id: str
    license_posture: str
    model_alias: str
    precision: str
    tier: LocalModelTier
    qualification: LocalModelQualification
    minimum_gpu_count: int
    minimum_gpu_memory_bytes: int
    recommended_cpu_count: int
    recommended_ram_bytes: int
    recommended_disk_bytes: int
    context_window: int
    maximum_context_window: int
    tool_call_parser: ToolCallParser
    reasoning_parser: ReasoningParser | None
    tensor_parallel_size: int
    startup_seconds_min: int
    startup_seconds_max: int
    download_policy: str
    allow_patterns: list[str]
    ignore_patterns: list[str]
    validated_platforms: list[str]
    qualification_test: str | None
    qualification_date: str | None
    qualification_evidence: str | None
    minimum_resource_envelope: str | None
    recommended_resource_envelope: str | None
    recommended: bool


class ModelArtifactsResponse(_ApiResponse):
    """Complete local model catalog and current environment status."""

    schema_version: Literal["heartwood.local-model-catalog.v2"]
    snapshot_schema_version: Literal["heartwood.model-snapshot-catalog.v3"]
    artifacts: list[ModelArtifactResponse]
    snapshots: list[ModelSnapshotResponse]
    models: list[LocalModelChoiceResponse]
    downloads: list[ModelDownloadResponse]
    transfers: list[ModelTransferResponse]
    gpu_environment: GpuEnvironmentResponse


class SkillSummaryResponse(_ApiResponse):
    """One bundled, signed-catalog, installed, or local-candidate Skill."""

    name: str
    skill_id: str
    version: str
    description: str
    source: Literal["bundled", "catalog", "installed", "local-candidate"]
    source_id: str
    review: Literal["repository-reviewed", "local-unreviewed"]
    status: Literal["available", "active", "revoked", "unsupported"]
    approval_summary: str
    declared_tools: list[str]
    requires_network: bool
    phi_risk: Literal["none", "reads-phi", "writes-outside-boundary"]
    data_access_summary: str
    dataset_types: list[str]
    controlled_data_ready: bool
    tree_sha256: str
    source_revision: str | None
    archive_size: int | None
    revocation_reason: str | None
    compatibility_reason: str | None
    unexpected_content: list[str]
    installable: bool


class SkillSettingsResponse(_ApiResponse):
    """Bundled and explicitly installed Skills."""

    skills: list[SkillSummaryResponse]


class SignInDisplayResponse(_ApiResponse):
    """A display value for the signed-in researcher, shown in the interface only.

    ``display_name`` comes from the identity token's ``name`` claim, or else its
    ``preferred_username`` claim. It identifies nobody, the gateway keeps it in memory
    only, and records never carry it.
    """

    display_name: Annotated[str, Field(min_length=1, max_length=128)] | None


class SpecialistRoleResponse(_ApiResponse):
    """One bounded research specialist exposed by the shared gateway."""

    specialist_id: str
    label: str
    description: str
    presentation_summary: Annotated[str, Field(min_length=1)]
    capability: Literal["advisory", "project-actions"]
    availability: Literal["available", "unavailable"]
    unavailable_reason: str | None
    model_route: Literal["inherit"]
    tools: list[str]
    skills: list[str]
    permission_mode: Literal["always_confirm"]
    max_iterations: Annotated[int, Field(gt=0)]
    max_budget_usd: Annotated[float, Field(gt=0)]


class SpecialistSettingsResponse(_ApiResponse):
    """Validated research-specialist catalog shared by every interface."""

    specialists: list[SpecialistRoleResponse]


type ApiResponse = (
    ActionSettingsResponse
    | AuditExportResponse
    | CredentialSettingsResponse
    | LocalModelImportResponse
    | ModelArtifactsResponse
    | ModelCatalogResponse
    | ModelDownloadResponse
    | ModelRepositoryPlanResponse
    | ModelSettingsResponse
    | ModelTransferPlanResponse
    | ModelTransferResponse
    | ModelValidationResponse
    | PlatformCapabilitiesResponse
    | ProjectReadinessResponse
    | ReasoningEffortResponse
    | SessionListResponse
    | SessionSummaryResponse
    | SignInDisplayResponse
    | McpServerResponse
    | McpServersResponse
    | McpServerTestResponse
    | SkillSettingsResponse
    | SkillSummaryResponse
    | SpecialistSettingsResponse
    | StartupPlanResponse
    | SubscriptionDeviceLoginResponse
    | WorkspaceChangesResponse
    | WorkspaceDiffResponse
    | WorkspaceFileResponse
    | WorkspaceTreeResponse
)

type PublicApiContract = (
    ApiResponse
    | ExperimentCollection
    | PlanningProjection
    | PlanningEstimateRequest
    | PythonEnvironmentSnapshot
    | ExperimentExport
    | WorkflowCatalog
    | WorkflowRequest
    | ActionReviewRequest
    | CustomLocalModelDownloadRequest
    | LocalModelImportRequest
    | McpServerAddRequest
    | McpServerEnabledRequest
    | McpServerTestRequest
    | McpServerToolsRequest
    | McpToolChoice
    | ModelCatalogRequest
    | ModelConnectRequest
    | ModelDownloadRequest
    | ModelProfileRequest
    | ModelRepositoryRequest
    | ModelSelectionRequest
    | ModelSourceRequest
    | ReasoningEffortRequest
    | ModelTransferExportRequest
    | ModelTransferImportRequest
    | ModelTransferInspectRequest
    | SessionCreateRequest
    | SessionRenameRequest
    | SkillInspectRequest
    | SkillInstallRequest
    | SkillLocalInspectRequest
    | SkillLocalInstallRequest
    | SkillRefreshRequest
    | SubscriptionDeviceLoginRequest
    | SubscriptionDevicePollRequest
)

_PUBLIC_API_CONTRACT_ADAPTER: TypeAdapter[PublicApiContract] = TypeAdapter(PublicApiContract)
_RESPONSE_ADAPTERS: dict[type[object], object] = {}


def api_response[ResponseT: ApiResponse](
    response_type: type[ResponseT],
    value: object,
) -> ResponseT:
    """Validate one API response and preserve its precise mapping type."""
    serialized = json.dumps(value, separators=(",", ":"))
    return _response_adapter(response_type).validate_json(serialized, strict=True)


def _response_adapter[ResponseT: ApiResponse](
    response_type: type[ResponseT],
) -> TypeAdapter[ResponseT]:
    """Compile each response validator once per process."""
    cached = _RESPONSE_ADAPTERS.get(response_type)
    if cached is not None:
        return cast(TypeAdapter[ResponseT], cached)
    adapter = TypeAdapter(response_type)
    _RESPONSE_ADAPTERS[response_type] = adapter
    return adapter


def api_contract_schema() -> dict[str, JsonValue]:
    """Return the complete browser-facing JSON Schema contract."""
    return deepcopy(_PUBLIC_API_CONTRACT_ADAPTER.json_schema(mode="serialization"))
