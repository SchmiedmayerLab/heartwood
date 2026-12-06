/*
 * This source file is part of the Heartwood open-source project
 *
 * SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
 *
 * SPDX-License-Identifier: MIT
 */

import { EventSource } from "eventsource";
import {
  authenticatedFetch,
  gatewayBasePath,
  gatewayCapability,
  gatewayRequestUrl,
  joinPath,
} from "./gatewayAccess";
import { sessionProjectionResponseSchema } from "./projectionSchema";
import type {
  ActionReviewRequest,
  ActionReviewMode,
  ActionSettings,
  AuditExport,
  CommandKind,
  CustomLocalModelDownloadRequest,
  CredentialSettings,
  ExperimentCollection,
  ExperimentExport,
  JsonValue,
  LocalModelImportRequest,
  LocalModelImportResult,
  McpServerAddRequest,
  McpServerEnabledRequest,
  McpServers,
  McpServerTestRequest,
  McpServerToolsRequest,
  McpServerTest,
  McpToolChoice,
  ModelCatalog,
  ModelCatalogRequest,
  ModelConnectRequest,
  ModelArtifacts,
  ModelDownload,
  ModelDownloadRequest,
  ModelProfileDraft,
  ModelRepositoryPlan,
  ModelRepositoryRequest,
  ModelSelectionRequest,
  ModelSource,
  ModelSourceRequest,
  ReasoningEffortRequest,
  ModelSettings,
  ModelTransfer,
  ModelTransferExportRequest,
  ModelTransferImportRequest,
  ModelTransferInspectRequest,
  ModelTransferPlan,
  ModelValidation,
  ReasoningEffortState,
  PlanningEstimateRequest,
  PlanningProjection,
  ProjectReadiness,
  PythonEnvironmentSnapshot,
  SessionCreateRequest,
  StartupPlan,
  SessionCommand,
  SessionEvent,
  SessionList,
  SessionProjection,
  SessionRenameRequest,
  SessionSummary,
  SkillInspectRequest,
  SkillInstallRequest,
  SkillLocalInspectRequest,
  SkillLocalInstallRequest,
  SkillRefreshRequest,
  SkillSettings,
  SkillSummary,
  SignInDisplay,
  SpecialistSettings,
  WorkflowCatalog,
  SubscriptionDeviceLoginRequest,
  SubscriptionDeviceLogin,
  SubscriptionDevicePollRequest,
  WorkspaceChanges,
  WorkspaceDiff,
  WorkspaceFile,
  WorkspaceTree,
} from "./types";

const noopCleanup = (): void => undefined;

export type SessionStreamState =
  "connecting" | "connected" | "reconnecting" | "degraded";

export interface SessionStreamObserver {
  onProjection: (projection: SessionProjection) => void;
  onState?: (state: SessionStreamState) => void;
  onError?: (error: Error) => void;
}

export interface SessionProjectionResponse {
  events: SessionEvent[];
  projection: SessionProjection;
}

export interface HeartwoodClient {
  getProjectReadiness(): Promise<ProjectReadiness>;
  getStartupPlan(): Promise<StartupPlan>;
  initializeProject(): Promise<StartupPlan>;
  listSessions(): Promise<SessionList>;
  ensureDefaultSession(): Promise<SessionSummary>;
  createSession(title?: string): Promise<SessionSummary>;
  getSession(sessionId: string): Promise<SessionSummary>;
  renameSession(sessionId: string, title: string): Promise<SessionSummary>;
  getAuditExport(sessionId: string): Promise<AuditExport>;
  getWorkspaceTree(
    sessionId: string,
    path?: string,
    depth?: number,
  ): Promise<WorkspaceTree>;
  getWorkspaceFile(sessionId: string, path: string): Promise<WorkspaceFile>;
  getWorkspaceChanges(sessionId: string): Promise<WorkspaceChanges>;
  getWorkspaceDiff(sessionId: string, path: string): Promise<WorkspaceDiff>;
  postCommand(command: SessionCommand): Promise<SessionProjectionResponse>;
  replayEvents(
    sessionId: string,
    afterSequence?: number,
  ): Promise<SessionProjectionResponse>;
  streamSession(
    sessionId: string,
    afterSequence: number | undefined,
    observer: SessionStreamObserver,
  ): () => void;
  getActionSettings(): Promise<ActionSettings>;
  selectActionReviewMode(mode: ActionReviewMode): Promise<ActionSettings>;
  getModelSettings(): Promise<ModelSettings>;
  forgetCredential(connectionId: string): Promise<CredentialSettings>;
  startSubscriptionDeviceLogin(
    connectionId: string,
  ): Promise<SubscriptionDeviceLogin>;
  pollSubscriptionDeviceLogin(
    connectionId: string,
    loginId: string,
  ): Promise<SubscriptionDeviceLogin>;
  configureModelSource(sourceId: ModelSource): Promise<ModelSettings>;
  discoverModels(request: ModelCatalogRequest): Promise<ModelCatalog>;
  connectModel(request: ModelConnectRequest): Promise<ModelSettings>;
  saveModelProfile(profile: ModelProfileDraft): Promise<ModelSettings>;
  selectModelProfile(profileId: string): Promise<ModelSettings>;
  selectReasoningEffort(level: string | null): Promise<ModelSettings>;
  getSessionReasoningEffort(sessionId: string): Promise<ReasoningEffortState>;
  selectSessionReasoningEffort(
    sessionId: string,
    level: string | null,
  ): Promise<ReasoningEffortState>;
  removeModelProfile(profileId: string): Promise<ModelSettings>;
  validateModelProfile(profileId?: string): Promise<ModelValidation>;
  getModelArtifacts(): Promise<ModelArtifacts>;
  inspectModelRepository(
    request: ModelRepositoryRequest,
  ): Promise<ModelRepositoryPlan>;
  downloadLocalModel(modelId: string): Promise<ModelDownload>;
  downloadCustomLocalModel(
    request: CustomLocalModelDownloadRequest,
  ): Promise<ModelDownload>;
  importLocalModel(
    request: LocalModelImportRequest,
  ): Promise<LocalModelImportResult>;
  inspectModelBundle(
    request: ModelTransferInspectRequest,
  ): Promise<ModelTransferPlan>;
  exportLocalModel(request: ModelTransferExportRequest): Promise<ModelTransfer>;
  importModelBundle(
    request: ModelTransferImportRequest,
  ): Promise<ModelTransfer>;
  cancelModelTransfer(transferId: string): Promise<ModelTransfer>;
  getSkillSettings(): Promise<SkillSettings>;
  getSpecialistSettings(): Promise<SpecialistSettings>;
  getSignInDisplay(): Promise<SignInDisplay>;
  getResearchWorkflows(): Promise<WorkflowCatalog>;
  getVerificationEnvironment(): Promise<PythonEnvironmentSnapshot>;
  getExperimentRecords(): Promise<ExperimentCollection>;
  getExperimentExport(): Promise<ExperimentExport>;
  getPlanning(): Promise<PlanningProjection>;
  refreshPlanning(): Promise<PlanningProjection>;
  requestPlanEstimate(
    request: PlanningEstimateRequest,
  ): Promise<PlanningProjection>;
  refreshSkills(sourceId?: string): Promise<SkillSettings>;
  inspectSkill(name: string, sourceId?: string): Promise<SkillSummary>;
  installSkill(
    name: string,
    sourceId: string | null,
    expectedTreeSha256: string,
  ): Promise<SkillSettings>;
  inspectLocalSkill(source: string): Promise<SkillSummary>;
  installLocalSkill(
    source: string,
    expectedTreeSha256: string,
  ): Promise<SkillSettings>;
  removeSkill(name: string): Promise<SkillSettings>;
  getMcpServers(): Promise<McpServers>;
  addMcpServer(request: McpServerAddRequest): Promise<McpServers>;
  testMcpServer(
    serverId: string,
    token: string | null,
    remember: boolean,
  ): Promise<McpServerTest>;
  selectMcpTools(serverId: string, tools: McpToolChoice[]): Promise<McpServers>;
  setMcpServerEnabled(serverId: string, enabled: boolean): Promise<McpServers>;
  disconnectMcpServer(serverId: string): Promise<McpServers>;
}

export const createCommand = (
  sessionId: string,
  kind: CommandKind,
  payload: Record<string, JsonValue> = {},
): SessionCommand => ({
  schema_version: "heartwood.session-command.v1",
  command_id: `${sessionId}-${kind}-${crypto.randomUUID().replaceAll("-", "")}`,
  session_id: sessionId,
  kind,
  actor_id: "human",
  created_at: new Date().toISOString().replace(/\.\d{3}Z$/, "Z"),
  payload,
});

export class GatewayClient implements HeartwoodClient {
  constructor(private readonly basePath = gatewayBasePath()) {}

  async getProjectReadiness(): Promise<ProjectReadiness> {
    return parseJsonResponse<ProjectReadiness>(
      await authenticatedFetch(this.basePath, this.url("/project/readiness")),
    );
  }

  async getStartupPlan(): Promise<StartupPlan> {
    return parseJsonResponse<StartupPlan>(
      await authenticatedFetch(
        this.basePath,
        this.url("/project/startup?interface=web"),
      ),
    );
  }

  async initializeProject(): Promise<StartupPlan> {
    return parseJsonResponse<StartupPlan>(
      await authenticatedFetch(this.basePath, this.url("/project/initialize"), {
        method: "POST",
      }),
    );
  }

  async listSessions(): Promise<SessionList> {
    return parseJsonResponse<SessionList>(
      await authenticatedFetch(this.basePath, this.url("/sessions")),
    );
  }

  async ensureDefaultSession(): Promise<SessionSummary> {
    return parseJsonResponse<SessionSummary>(
      await authenticatedFetch(this.basePath, this.url("/sessions/default"), {
        method: "POST",
      }),
    );
  }

  async createSession(title?: string): Promise<SessionSummary> {
    const request: SessionCreateRequest = title === undefined ? {} : { title };
    return parseJsonResponse<SessionSummary>(
      await authenticatedFetch(this.basePath, this.url("/sessions"), {
        body: JSON.stringify(request),
        headers: { "Content-Type": "application/json" },
        method: "POST",
      }),
    );
  }

  async getSession(sessionId: string): Promise<SessionSummary> {
    return parseJsonResponse<SessionSummary>(
      await authenticatedFetch(
        this.basePath,
        this.url(`/sessions/${encodeURIComponent(sessionId)}`),
      ),
    );
  }

  async renameSession(
    sessionId: string,
    title: string,
  ): Promise<SessionSummary> {
    const request: SessionRenameRequest = { title };
    return parseJsonResponse<SessionSummary>(
      await authenticatedFetch(
        this.basePath,
        this.url(`/sessions/${encodeURIComponent(sessionId)}`),
        {
          body: JSON.stringify(request),
          headers: { "Content-Type": "application/json" },
          method: "PATCH",
        },
      ),
    );
  }

  async getAuditExport(sessionId: string): Promise<AuditExport> {
    return parseJsonResponse<AuditExport>(
      await authenticatedFetch(
        this.basePath,
        this.url(`/sessions/${encodeURIComponent(sessionId)}/audit-export`),
      ),
    );
  }

  async getWorkspaceTree(
    sessionId: string,
    path = ".",
    depth?: number,
  ): Promise<WorkspaceTree> {
    const query = new URLSearchParams({ path });
    if (depth !== undefined) query.set("depth", String(depth));
    return parseJsonResponse<WorkspaceTree>(
      await authenticatedFetch(
        this.basePath,
        this.url(
          `/sessions/${encodeURIComponent(sessionId)}/workspace/tree?${query.toString()}`,
        ),
      ),
    );
  }

  async getWorkspaceFile(
    sessionId: string,
    path: string,
  ): Promise<WorkspaceFile> {
    const query = new URLSearchParams({ path });
    return parseJsonResponse<WorkspaceFile>(
      await authenticatedFetch(
        this.basePath,
        this.url(
          `/sessions/${encodeURIComponent(sessionId)}/workspace/file?${query.toString()}`,
        ),
      ),
    );
  }

  async getWorkspaceChanges(sessionId: string): Promise<WorkspaceChanges> {
    return parseJsonResponse<WorkspaceChanges>(
      await authenticatedFetch(
        this.basePath,
        this.url(
          `/sessions/${encodeURIComponent(sessionId)}/workspace/changes`,
        ),
      ),
    );
  }

  async getWorkspaceDiff(
    sessionId: string,
    path: string,
  ): Promise<WorkspaceDiff> {
    const query = new URLSearchParams({ path });
    return parseJsonResponse<WorkspaceDiff>(
      await authenticatedFetch(
        this.basePath,
        this.url(
          `/sessions/${encodeURIComponent(sessionId)}/workspace/diff?${query.toString()}`,
        ),
      ),
    );
  }

  async postCommand(
    command: SessionCommand,
  ): Promise<SessionProjectionResponse> {
    const response = await authenticatedFetch(
      this.basePath,
      this.url(`/sessions/${command.session_id}/commands`),
      {
        body: JSON.stringify(command),
        headers: { "Content-Type": "application/json" },
        method: "POST",
      },
    );
    return parseResponse(response);
  }

  async replayEvents(
    sessionId: string,
    afterSequence?: number,
  ): Promise<SessionProjectionResponse> {
    const query = afterSequence === undefined ? "" : `?after=${afterSequence}`;
    const response = await authenticatedFetch(
      this.basePath,
      this.url(`/sessions/${encodeURIComponent(sessionId)}/events${query}`),
    );
    return parseResponse(response);
  }

  async getActionSettings(): Promise<ActionSettings> {
    return parseJsonResponse<ActionSettings>(
      await authenticatedFetch(this.basePath, this.url("/settings/actions")),
    );
  }

  async selectActionReviewMode(
    mode: ActionReviewMode,
  ): Promise<ActionSettings> {
    const request: ActionReviewRequest = { mode };
    return parseJsonResponse<ActionSettings>(
      await authenticatedFetch(
        this.basePath,
        this.url("/settings/actions/review"),
        {
          body: JSON.stringify(request),
          headers: { "Content-Type": "application/json" },
          method: "PUT",
        },
      ),
    );
  }

  async getModelSettings(): Promise<ModelSettings> {
    return parseJsonResponse<ModelSettings>(
      await authenticatedFetch(this.basePath, this.url("/settings/models")),
    );
  }

  async forgetCredential(connectionId: string): Promise<CredentialSettings> {
    return parseJsonResponse<CredentialSettings>(
      await authenticatedFetch(
        this.basePath,
        this.url(`/settings/credentials/${encodeURIComponent(connectionId)}`),
        { method: "DELETE" },
      ),
    );
  }

  async startSubscriptionDeviceLogin(
    connectionId: string,
  ): Promise<SubscriptionDeviceLogin> {
    const request: SubscriptionDeviceLoginRequest = {
      connection_id: connectionId,
      terms_accepted: true,
    };
    return parseJsonResponse<SubscriptionDeviceLogin>(
      await authenticatedFetch(
        this.basePath,
        this.url("/settings/models/subscription/device"),
        {
          body: JSON.stringify(request),
          headers: { "Content-Type": "application/json" },
          method: "POST",
        },
      ),
    );
  }

  async pollSubscriptionDeviceLogin(
    connectionId: string,
    loginId: string,
  ): Promise<SubscriptionDeviceLogin> {
    const request: SubscriptionDevicePollRequest = {
      connection_id: connectionId,
      login_id: loginId,
    };
    return parseJsonResponse<SubscriptionDeviceLogin>(
      await authenticatedFetch(
        this.basePath,
        this.url("/settings/models/subscription/device/poll"),
        {
          body: JSON.stringify(request),
          headers: { "Content-Type": "application/json" },
          method: "POST",
        },
      ),
    );
  }

  async configureModelSource(sourceId: ModelSource): Promise<ModelSettings> {
    const request: ModelSourceRequest = { source_id: sourceId };
    return parseJsonResponse<ModelSettings>(
      await authenticatedFetch(
        this.basePath,
        this.url("/settings/models/source"),
        {
          body: JSON.stringify(request),
          headers: { "Content-Type": "application/json" },
          method: "PUT",
        },
      ),
    );
  }

  async discoverModels(request: ModelCatalogRequest): Promise<ModelCatalog> {
    return parseJsonResponse<ModelCatalog>(
      await authenticatedFetch(
        this.basePath,
        this.url("/settings/models/catalog"),
        {
          body: JSON.stringify(request),
          headers: { "Content-Type": "application/json" },
          method: "POST",
        },
      ),
    );
  }

  async connectModel(request: ModelConnectRequest): Promise<ModelSettings> {
    return parseJsonResponse<ModelSettings>(
      await authenticatedFetch(
        this.basePath,
        this.url("/settings/models/connect"),
        {
          body: JSON.stringify(request),
          headers: { "Content-Type": "application/json" },
          method: "POST",
        },
      ),
    );
  }

  async saveModelProfile(profile: ModelProfileDraft): Promise<ModelSettings> {
    return parseJsonResponse<ModelSettings>(
      await authenticatedFetch(
        this.basePath,
        this.url("/settings/models/profiles"),
        {
          body: JSON.stringify(profile),
          headers: { "Content-Type": "application/json" },
          method: "POST",
        },
      ),
    );
  }

  async selectModelProfile(profileId: string): Promise<ModelSettings> {
    const request: ModelSelectionRequest = { profile_id: profileId };
    return parseJsonResponse<ModelSettings>(
      await authenticatedFetch(
        this.basePath,
        this.url("/settings/models/active"),
        {
          body: JSON.stringify(request),
          headers: { "Content-Type": "application/json" },
          method: "PUT",
        },
      ),
    );
  }

  async selectReasoningEffort(level: string | null): Promise<ModelSettings> {
    const request: ReasoningEffortRequest = { reasoning_effort: level };
    return parseJsonResponse<ModelSettings>(
      await authenticatedFetch(
        this.basePath,
        this.url("/settings/models/reasoning-effort"),
        {
          body: JSON.stringify(request),
          headers: { "Content-Type": "application/json" },
          method: "PUT",
        },
      ),
    );
  }

  async getSessionReasoningEffort(
    sessionId: string,
  ): Promise<ReasoningEffortState> {
    return parseJsonResponse<ReasoningEffortState>(
      await authenticatedFetch(
        this.basePath,
        this.url(`/sessions/${encodeURIComponent(sessionId)}/reasoning-effort`),
      ),
    );
  }

  async selectSessionReasoningEffort(
    sessionId: string,
    level: string | null,
  ): Promise<ReasoningEffortState> {
    const request: ReasoningEffortRequest = { reasoning_effort: level };
    return parseJsonResponse<ReasoningEffortState>(
      await authenticatedFetch(
        this.basePath,
        this.url(`/sessions/${encodeURIComponent(sessionId)}/reasoning-effort`),
        {
          body: JSON.stringify(request),
          headers: { "Content-Type": "application/json" },
          method: "PUT",
        },
      ),
    );
  }

  async removeModelProfile(profileId: string): Promise<ModelSettings> {
    return parseJsonResponse<ModelSettings>(
      await authenticatedFetch(
        this.basePath,
        this.url(`/settings/models/profiles/${encodeURIComponent(profileId)}`),
        { method: "DELETE" },
      ),
    );
  }

  async validateModelProfile(profileId?: string): Promise<ModelValidation> {
    const query =
      profileId === undefined ? "" : (
        `?profile_id=${encodeURIComponent(profileId)}`
      );
    return parseJsonResponse<ModelValidation>(
      await authenticatedFetch(
        this.basePath,
        this.url(`/settings/models/validation${query}`),
      ),
    );
  }

  async getModelArtifacts(): Promise<ModelArtifacts> {
    return parseJsonResponse<ModelArtifacts>(
      await authenticatedFetch(
        this.basePath,
        this.url("/settings/models/artifacts"),
      ),
    );
  }

  async inspectModelRepository(
    request: ModelRepositoryRequest,
  ): Promise<ModelRepositoryPlan> {
    return parseJsonResponse<ModelRepositoryPlan>(
      await authenticatedFetch(
        this.basePath,
        this.url("/settings/models/repository"),
        {
          body: JSON.stringify(request),
          headers: { "Content-Type": "application/json" },
          method: "POST",
        },
      ),
    );
  }

  async downloadLocalModel(modelId: string): Promise<ModelDownload> {
    const request: ModelDownloadRequest = { model_id: modelId };
    return parseJsonResponse<ModelDownload>(
      await authenticatedFetch(
        this.basePath,
        this.url("/settings/models/downloads"),
        {
          body: JSON.stringify(request),
          headers: { "Content-Type": "application/json" },
          method: "POST",
        },
      ),
    );
  }

  async downloadCustomLocalModel(
    request: CustomLocalModelDownloadRequest,
  ): Promise<ModelDownload> {
    return parseJsonResponse<ModelDownload>(
      await authenticatedFetch(
        this.basePath,
        this.url("/settings/models/downloads/custom"),
        {
          body: JSON.stringify(request),
          headers: { "Content-Type": "application/json" },
          method: "POST",
        },
      ),
    );
  }

  async importLocalModel(
    request: LocalModelImportRequest,
  ): Promise<LocalModelImportResult> {
    return parseJsonResponse<LocalModelImportResult>(
      await authenticatedFetch(
        this.basePath,
        this.url("/settings/models/imports"),
        {
          body: JSON.stringify(request),
          headers: { "Content-Type": "application/json" },
          method: "POST",
        },
      ),
    );
  }

  async inspectModelBundle(
    request: ModelTransferInspectRequest,
  ): Promise<ModelTransferPlan> {
    return parseJsonResponse<ModelTransferPlan>(
      await authenticatedFetch(
        this.basePath,
        this.url("/settings/models/transfers/inspect"),
        {
          body: JSON.stringify(request),
          headers: { "Content-Type": "application/json" },
          method: "POST",
        },
      ),
    );
  }

  async exportLocalModel(
    request: ModelTransferExportRequest,
  ): Promise<ModelTransfer> {
    return parseJsonResponse<ModelTransfer>(
      await authenticatedFetch(
        this.basePath,
        this.url("/settings/models/transfers/exports"),
        {
          body: JSON.stringify(request),
          headers: { "Content-Type": "application/json" },
          method: "POST",
        },
      ),
    );
  }

  async importModelBundle(
    request: ModelTransferImportRequest,
  ): Promise<ModelTransfer> {
    return parseJsonResponse<ModelTransfer>(
      await authenticatedFetch(
        this.basePath,
        this.url("/settings/models/transfers/imports"),
        {
          body: JSON.stringify(request),
          headers: { "Content-Type": "application/json" },
          method: "POST",
        },
      ),
    );
  }

  async cancelModelTransfer(transferId: string): Promise<ModelTransfer> {
    return parseJsonResponse<ModelTransfer>(
      await authenticatedFetch(
        this.basePath,
        this.url(
          `/settings/models/transfers/${encodeURIComponent(transferId)}`,
        ),
        { method: "DELETE" },
      ),
    );
  }

  async getSkillSettings(): Promise<SkillSettings> {
    return parseJsonResponse<SkillSettings>(
      await authenticatedFetch(this.basePath, this.url("/settings/skills")),
    );
  }

  async getSpecialistSettings(): Promise<SpecialistSettings> {
    return parseJsonResponse<SpecialistSettings>(
      await authenticatedFetch(
        this.basePath,
        this.url("/settings/specialists"),
      ),
    );
  }

  async getSignInDisplay(): Promise<SignInDisplay> {
    return parseJsonResponse<SignInDisplay>(
      await authenticatedFetch(this.basePath, this.url("/settings/identity")),
    );
  }

  async getResearchWorkflows(): Promise<WorkflowCatalog> {
    return parseJsonResponse<WorkflowCatalog>(
      await authenticatedFetch(this.basePath, this.url("/research/workflows")),
    );
  }

  async getVerificationEnvironment(): Promise<PythonEnvironmentSnapshot> {
    return parseJsonResponse<PythonEnvironmentSnapshot>(
      await authenticatedFetch(
        this.basePath,
        this.url("/research/environment"),
      ),
    );
  }

  async getExperimentRecords(): Promise<ExperimentCollection> {
    return parseJsonResponse<ExperimentCollection>(
      await authenticatedFetch(
        this.basePath,
        this.url("/research/experiments"),
      ),
    );
  }

  async getExperimentExport(): Promise<ExperimentExport> {
    return parseJsonResponse<ExperimentExport>(
      await authenticatedFetch(
        this.basePath,
        this.url("/research/experiments/export"),
      ),
    );
  }

  async getPlanning(): Promise<PlanningProjection> {
    return parseJsonResponse<PlanningProjection>(
      await authenticatedFetch(this.basePath, this.url("/project/planning")),
    );
  }

  async refreshPlanning(): Promise<PlanningProjection> {
    return parseJsonResponse<PlanningProjection>(
      await authenticatedFetch(
        this.basePath,
        this.url("/project/planning/refresh"),
        { method: "POST" },
      ),
    );
  }

  async requestPlanEstimate(
    request: PlanningEstimateRequest,
  ): Promise<PlanningProjection> {
    return parseJsonResponse<PlanningProjection>(
      await authenticatedFetch(
        this.basePath,
        this.url("/project/planning/estimates"),
        {
          body: JSON.stringify(request),
          headers: { "Content-Type": "application/json" },
          method: "POST",
        },
      ),
    );
  }

  async refreshSkills(sourceId?: string): Promise<SkillSettings> {
    const request: SkillRefreshRequest = { source_id: sourceId ?? null };
    return parseJsonResponse<SkillSettings>(
      await authenticatedFetch(
        this.basePath,
        this.url("/settings/skills/refresh"),
        {
          body: JSON.stringify(request),
          headers: { "Content-Type": "application/json" },
          method: "POST",
        },
      ),
    );
  }

  async inspectSkill(name: string, sourceId?: string): Promise<SkillSummary> {
    const request: SkillInspectRequest = {
      name,
      source_id: sourceId ?? null,
    };
    return parseJsonResponse<SkillSummary>(
      await authenticatedFetch(
        this.basePath,
        this.url("/settings/skills/inspect"),
        {
          body: JSON.stringify(request),
          headers: { "Content-Type": "application/json" },
          method: "POST",
        },
      ),
    );
  }

  async installSkill(
    name: string,
    sourceId: string | null,
    expectedTreeSha256: string,
  ): Promise<SkillSettings> {
    const request: SkillInstallRequest = {
      approved: true,
      expected_tree_sha256: expectedTreeSha256,
      name,
      source_id: sourceId,
    };
    return parseJsonResponse<SkillSettings>(
      await authenticatedFetch(
        this.basePath,
        this.url("/settings/skills/install"),
        {
          body: JSON.stringify(request),
          headers: { "Content-Type": "application/json" },
          method: "POST",
        },
      ),
    );
  }

  async inspectLocalSkill(source: string): Promise<SkillSummary> {
    const request: SkillLocalInspectRequest = { source };
    return parseJsonResponse<SkillSummary>(
      await authenticatedFetch(
        this.basePath,
        this.url("/settings/skills/local/inspect"),
        {
          body: JSON.stringify(request),
          headers: { "Content-Type": "application/json" },
          method: "POST",
        },
      ),
    );
  }

  async installLocalSkill(
    source: string,
    expectedTreeSha256: string,
  ): Promise<SkillSettings> {
    const request: SkillLocalInstallRequest = {
      approved: true,
      expected_tree_sha256: expectedTreeSha256,
      source,
    };
    return parseJsonResponse<SkillSettings>(
      await authenticatedFetch(
        this.basePath,
        this.url("/settings/skills/local/install"),
        {
          body: JSON.stringify(request),
          headers: { "Content-Type": "application/json" },
          method: "POST",
        },
      ),
    );
  }

  async removeSkill(name: string): Promise<SkillSettings> {
    return parseJsonResponse<SkillSettings>(
      await authenticatedFetch(
        this.basePath,
        this.url(`/settings/skills/${encodeURIComponent(name)}`),
        {
          method: "DELETE",
        },
      ),
    );
  }

  async getMcpServers(): Promise<McpServers> {
    return parseJsonResponse<McpServers>(
      await authenticatedFetch(
        this.basePath,
        this.url("/settings/mcp-servers"),
      ),
    );
  }

  async addMcpServer(request: McpServerAddRequest): Promise<McpServers> {
    return this.sendMcp<McpServers>("", "POST", request);
  }

  async testMcpServer(
    serverId: string,
    token: string | null,
    remember: boolean,
  ): Promise<McpServerTest> {
    return this.sendMcp<McpServerTest>(
      `/${encodeURIComponent(serverId)}/test`,
      "POST",
      { remember, token } satisfies McpServerTestRequest,
    );
  }

  async selectMcpTools(
    serverId: string,
    tools: McpToolChoice[],
  ): Promise<McpServers> {
    return this.sendMcp<McpServers>(
      `/${encodeURIComponent(serverId)}/tools`,
      "PUT",
      { tools } satisfies McpServerToolsRequest,
    );
  }

  async setMcpServerEnabled(
    serverId: string,
    enabled: boolean,
  ): Promise<McpServers> {
    return this.sendMcp<McpServers>(
      `/${encodeURIComponent(serverId)}/enabled`,
      "PUT",
      { enabled } satisfies McpServerEnabledRequest,
    );
  }

  async disconnectMcpServer(serverId: string): Promise<McpServers> {
    return parseJsonResponse<McpServers>(
      await authenticatedFetch(
        this.basePath,
        this.url(`/settings/mcp-servers/${encodeURIComponent(serverId)}`),
        { method: "DELETE" },
      ),
    );
  }

  private async sendMcp<Response>(
    suffix: string,
    method: "POST" | "PUT",
    request: object,
  ): Promise<Response> {
    return parseJsonResponse<Response>(
      await authenticatedFetch(
        this.basePath,
        this.url(`/settings/mcp-servers${suffix}`),
        {
          body: JSON.stringify(request),
          headers: { "Content-Type": "application/json" },
          method,
        },
      ),
    );
  }

  streamSession(
    sessionId: string,
    afterSequence: number | undefined,
    observer: SessionStreamObserver,
  ): () => void {
    const onError = observer.onError ?? noopCleanup;
    const onState = observer.onState ?? noopCleanup;
    const query = afterSequence === undefined ? "" : `?after=${afterSequence}`;
    const path = `/sessions/${encodeURIComponent(sessionId)}/events${query}`;
    let closed = false;
    let cleanup = (): void => {
      closed = true;
    };
    onState("connecting");
    if ("WebSocket" in window) {
      const socket = new WebSocket(this.websocketUrl(path));
      let fallbackOpen = false;
      const openFallback = (): void => {
        if (closed || fallbackOpen) {
          return;
        }
        fallbackOpen = true;
        onState("reconnecting");
        cleanup = this.openSse(sessionId, afterSequence, observer);
      };
      socket.onopen = (): void => {
        const capability = gatewayCapability(this.basePath);
        if (capability !== null) {
          socket.send(JSON.stringify({ type: "authenticate", capability }));
        }
      };
      socket.onmessage = (message): void => {
        let payload: SessionProjectionResponse;
        try {
          payload = parseProjectionPayload(String(message.data));
        } catch (caught) {
          onError(asError(caught));
          socket.close(1002, "invalid Heartwood projection");
          openFallback();
          return;
        }
        onState("connected");
        observer.onProjection(payload.projection);
      };
      socket.onclose = (): void => openFallback();
      socket.onerror = (): void => {
        socket.close();
        openFallback();
      };
      cleanup = (): void => {
        closed = true;
        socket.close();
      };
      return (): void => {
        closed = true;
        cleanup();
      };
    }
    cleanup = this.openSse(sessionId, afterSequence, observer);
    return (): void => {
      closed = true;
      cleanup();
    };
  }

  private openSse(
    sessionId: string,
    afterSequence: number | undefined,
    observer: SessionStreamObserver,
  ): () => void {
    const onError = observer.onError ?? noopCleanup;
    const onState = observer.onState ?? noopCleanup;
    if (!("fetch" in window)) {
      onState("degraded");
      onError(
        new Error(
          "Live session updates are unavailable in this browser. Reload the session to check for updates.",
        ),
      );
      return noopCleanup;
    }
    const query = afterSequence === undefined ? "" : `?after=${afterSequence}`;
    const source = new EventSource(
      this.url(
        `/sessions/${encodeURIComponent(sessionId)}/events/stream${query}`,
      ),
      {
        maxBufferSize: 4 * 1024 * 1024,
        fetch: (input, init) => authenticatedFetch(this.basePath, input, init),
      },
    );
    source.onopen = (): void => onState("connected");
    source.onerror = (): void => {
      if (source.readyState === EventSource.CLOSED) {
        onState("degraded");
        onError(
          new Error(
            "Live session updates stopped. Reload the session to reconnect.",
          ),
        );
      } else {
        onState("reconnecting");
      }
    };
    source.addEventListener("heartwood-session-events", (message): void => {
      let payload: SessionProjectionResponse;
      try {
        payload = parseProjectionPayload(
          (message as MessageEvent<string>).data,
        );
      } catch (caught) {
        source.close();
        onState("degraded");
        onError(asError(caught));
        return;
      }
      onState("connected");
      observer.onProjection(payload.projection);
    });
    return (): void => {
      source.close();
    };
  }

  private url(path: string): string {
    return joinPath(this.basePath, path);
  }

  private websocketUrl(path: string): string {
    const url = gatewayRequestUrl(this.basePath, this.url(path));
    url.protocol = url.protocol === "https:" ? "wss:" : "ws:";
    return url.toString();
  }
}

// Gateway refusals such as ingress checks carry a stable diagnostic code beside the message.
const gatewayError = async (response: Response): Promise<Error> => {
  let error = `Gateway request failed with status ${response.status}`;
  try {
    const payload = (await response.json()) as {
      code?: string;
      error?: string;
    };
    if (payload.error !== undefined) {
      error =
        payload.code === undefined ?
          payload.error
        : `${payload.code}: ${payload.error}`;
    }
  } catch {
    // Preserve the gateway status when an upstream proxy returns HTML/text.
  }
  return new Error(error);
};

const parseResponse = async (
  response: Response,
): Promise<SessionProjectionResponse> => {
  if (!response.ok) {
    throw await gatewayError(response);
  }
  return parseProjectionPayload(await response.text());
};

const asError = (value: unknown): Error =>
  value instanceof Error ? value : new Error(String(value));

const parseJsonResponse = async <Value>(response: Response): Promise<Value> => {
  if (!response.ok) {
    throw await gatewayError(response);
  }
  return (await response.json()) as Value;
};

const parseProjectionPayload = (payload: string): SessionProjectionResponse => {
  let decoded: unknown;
  try {
    decoded = JSON.parse(payload) as unknown;
  } catch {
    throw new Error(
      "Heartwood could not read the session update. Refresh the page to reconnect.",
    );
  }
  const parsed = sessionProjectionResponseSchema.safeParse(decoded);
  if (!parsed.success) {
    throw new Error("Gateway response included an invalid session projection");
  }
  return parsed.data;
};
