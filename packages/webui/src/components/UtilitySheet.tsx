/*
 * This source file is part of the Heartwood open-source project
 *
 * SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
 *
 * SPDX-License-Identifier: MIT
 */

import { Badge } from "@schmiedmayerlab/grove-design-system/components/Badge";
import { Button } from "@schmiedmayerlab/grove-design-system/components/Button";
import { Checkbox } from "@schmiedmayerlab/grove-design-system/components/Checkbox";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@schmiedmayerlab/grove-design-system/components/Dialog";
import { Input } from "@schmiedmayerlab/grove-design-system/components/Input";
import { Progress } from "@schmiedmayerlab/grove-design-system/components/Progress";
import { RadioGroup } from "@schmiedmayerlab/grove-design-system/components/RadioGroup";
import {
  Select,
  SelectContent,
  SelectGroup,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@schmiedmayerlab/grove-design-system/components/Select";
import {
  Sheet,
  SheetContent,
  SheetDescription,
  SheetHeader,
  SheetTitle,
} from "@schmiedmayerlab/grove-design-system/components/Sheet";
import {
  Tabs,
  TabsContent,
  TabsList,
  TabsTrigger,
} from "@schmiedmayerlab/grove-design-system/components/Tabs";
import { Tooltip } from "@schmiedmayerlab/grove-design-system/components/Tooltip";
import {
  Archive,
  ArrowDownToLine,
  ArrowUpFromLine,
  Building2,
  Check,
  Cloud,
  Download,
  HardDrive,
  LoaderCircle,
  RotateCcw,
  Search,
  Server,
  ShieldCheck,
  Trash2,
} from "lucide-react";
import {
  type ComponentProps,
  Fragment,
  useEffect,
  useRef,
  useState,
} from "react";
import { modelProfileLabel } from "../modelPresentation";
import type {
  ActionReviewMode,
  ActionSettings,
  CredentialIsolation,
  CredentialKind,
  CredentialStatus,
  CustomLocalModelDownloadRequest,
  LocalModelChoice,
  LocalModelImportRequest,
  ModelArtifacts,
  ModelCatalog,
  ModelCatalogRequest,
  ModelConnectRequest,
  ModelConnection,
  ModelProfile,
  ModelProfileDraft,
  ModelRepositoryPlan,
  ModelRepositoryRequest,
  ModelSource,
  ModelSettings,
  ReasoningEffortState,
  ModelTransfer,
  ModelTransferExportRequest,
  ModelTransferImportRequest,
  ModelTransferInspectRequest,
  ModelTransferPlan,
  ModelValidation,
  ProjectReadiness,
  SessionProjection,
  SkillSettings,
  SkillSummary,
  SpecialistSettings,
  StartupPlan,
  SubscriptionDeviceLogin,
} from "../types";
import { ResearchServices } from "./ResearchServices";
import type { UtilityPanel } from "./SessionRail";

interface UtilitySheetProps {
  actionModeLockedReason: string | null;
  servicesClient: ComponentProps<typeof ResearchServices>["client"];
  actions: ActionSettings | null;
  artifacts: ModelArtifacts | null;
  panel: UtilityPanel;
  profileDraft: ModelProfileDraft;
  projection: SessionProjection | null;
  projectReadiness: ProjectReadiness | null;
  startupPlan: StartupPlan | null;
  skillApproved: boolean;
  skillBusy: boolean;
  skillCandidate: SkillSummary | null;
  skillSettings: SkillSettings | null;
  skillSource: string;
  specialistSettings: SpecialistSettings | null;
  settings: ModelSettings | null;
  validation: ModelValidation | null;
  onClose: () => void;
  onConnectModel: (request: ModelConnectRequest) => Promise<void>;
  onConfigureModelSource: (sourceId: ModelSource) => Promise<ModelSettings>;
  onDiscoverModels: (request: ModelCatalogRequest) => Promise<ModelCatalog>;
  onForgetCredential: (connectionId: string) => Promise<void>;
  onPollSubscriptionLogin: (
    connectionId: string,
    loginId: string,
  ) => Promise<SubscriptionDeviceLogin>;
  onDownload: (modelId: string) => void;
  onDownloadCustom: (request: CustomLocalModelDownloadRequest) => Promise<void>;
  onCancelModelTransfer: (transferId: string) => Promise<ModelTransfer>;
  onExportLocalModel: (
    request: ModelTransferExportRequest,
  ) => Promise<ModelTransfer>;
  onExportAudit: () => void;
  onInspectLocalSkill: () => void;
  onInspectModelBundle: (
    request: ModelTransferInspectRequest,
  ) => Promise<ModelTransferPlan>;
  onInspectModelRepository: (
    request: ModelRepositoryRequest,
  ) => Promise<ModelRepositoryPlan>;
  onImportLocalModel: (request: LocalModelImportRequest) => Promise<void>;
  onImportModelBundle: (
    request: ModelTransferImportRequest,
  ) => Promise<ModelTransfer>;
  onInitializeProject: () => Promise<void>;
  onInstallSkill: () => void;
  onProfileDraft: (profile: ModelProfileDraft) => void;
  onRefreshActivity: () => void;
  onRefreshSkills: () => void;
  onRefreshSettings: () => void;
  onRestoreFocus: () => void;
  onRemoveProfile: (profileId: string) => void;
  onRemoveSkill: (name: string) => void;
  onReviewSkill: (skill: SkillSummary) => void;
  onSaveProfile: () => void;
  onSelectActionMode: (mode: ActionReviewMode) => Promise<void>;
  onSelectProfile: (profileId: string) => void;
  onSelectReasoningEffort: (level: string | null) => void;
  onSelectSessionReasoningEffort: (level: string | null) => void;
  sessionEffort: ReasoningEffortState | null;
  onSetSkillApproved: (approved: boolean) => void;
  onSetSkillSource: (source: string) => void;
  onStartSubscriptionLogin: (
    connectionId: string,
  ) => Promise<SubscriptionDeviceLogin>;
  onValidateProfile: (profileId?: string) => void;
}

export const UtilitySheet = (props: UtilitySheetProps) => (
  <Sheet
    open={props.panel !== null}
    onOpenChange={(open) => !open && props.onClose()}
  >
    <SheetContent
      className="utility-sheet"
      size="lg"
      onCloseAutoFocus={(event) => {
        event.preventDefault();
        props.onRestoreFocus();
      }}
    >
      {props.panel === "activity" ?
        <ActivityContent {...props} />
      : null}
      {props.panel === "skills" ?
        <SkillsContent {...props} />
      : null}
      {props.panel === "specialists" ?
        <SpecialistsContent {...props} />
      : null}
      {props.panel === "services" ?
        <ResearchServices client={props.servicesClient} />
      : null}
      {props.panel === "settings" || props.panel === "action-review" ?
        <SettingsContent key={props.panel} {...props} />
      : null}
    </SheetContent>
  </Sheet>
);

const profileDraftFrom = ({
  credential_status: _credentialStatus,
  ...profile
}: ModelProfile): ModelProfileDraft => profile;

const ActivityContent = ({
  onExportAudit,
  onRefreshActivity,
  projection,
}: UtilitySheetProps) => {
  return (
    <>
      <SheetHeader>
        <SheetTitle>Activity &amp; audit</SheetTitle>
        <SheetDescription>
          {projection?.eventCount ?? 0} persisted session events
        </SheetDescription>
      </SheetHeader>
      <div className="sheet-toolbar">
        <Button size="sm" variant="outline" onClick={onRefreshActivity}>
          <RotateCcw size={15} />
          Refresh
        </Button>
        <Button size="sm" variant="outline" onClick={onExportAudit}>
          <Download size={15} />
          Export audit
        </Button>
      </div>
      <div className="activity-list">
        {!projection || projection.activity.length === 0 ?
          <p className="panel-empty">No events recorded</p>
        : projection.activity.map((item) => (
            <div className="activity-row" key={`${item.sequence}-${item.kind}`}>
              <small>{String(item.sequence).padStart(3, "0")}</small>
              <div>
                <strong>{item.label}</strong>
                {item.detail ?
                  <span>{item.detail}</span>
                : null}
              </div>
            </div>
          ))
        }
      </div>
    </>
  );
};

const SkillsContent = ({
  skillApproved,
  skillBusy,
  skillCandidate,
  skillSettings,
  skillSource,
  onInspectLocalSkill,
  onInstallSkill,
  onRefreshSkills,
  onRemoveSkill,
  onReviewSkill,
  onSetSkillApproved,
  onSetSkillSource,
}: UtilitySheetProps) => (
  <>
    <SheetHeader>
      <SheetTitle>Skills</SheetTitle>
      <SheetDescription>
        Reviewed workflows and project extensions
      </SheetDescription>
    </SheetHeader>
    <section className="panel-section skill-list">
      <div className="panel-section-heading">
        <h3>Available</h3>
        <Tooltip tooltip="Refresh verified Skill sources">
          <Button
            aria-label="Refresh verified Skill sources"
            disabled={skillBusy}
            size="sm"
            variant="outline"
            onClick={onRefreshSkills}
          >
            {skillBusy ?
              <LoaderCircle className="request-activity-icon" size={15} />
            : <RotateCcw size={15} />}
          </Button>
        </Tooltip>
      </div>
      {skillSettings?.skills.length ?
        skillSettings.skills.map((skill) => (
          <div className="skill-row" key={`${skill.source}-${skill.name}`}>
            <div>
              <strong>
                {skill.name} <Badge variant="secondary">{skill.version}</Badge>
              </strong>
              <span>{skill.description}</span>
              <small>
                {skill.review === "repository-reviewed" ?
                  "Repository reviewed"
                : "Local and unreviewed"}{" "}
                · {skill.status}
              </small>
              <small>
                {skill.controlled_data_ready ?
                  "Deployment approved for controlled data"
                : "Not approved for controlled data"}
              </small>
              {skill.revocation_reason ?
                <small className="skill-revocation">
                  {skill.revocation_reason}
                </small>
              : null}
              {skill.compatibility_reason ?
                <small className="skill-revocation">
                  {skill.compatibility_reason}
                </small>
              : null}
              {skill.unexpected_content.length > 0 ?
                <small className="skill-revocation">
                  Unverified content is not loaded; remove it:
                  {skill.unexpected_content.map((path) => (
                    <code key={path}>{path}</code>
                  ))}
                </small>
              : null}
            </div>
            {skill.source === "installed" ?
              <Tooltip tooltip={`Remove ${skill.name}`}>
                <Button
                  aria-label={`Remove ${skill.name}`}
                  size="sm"
                  variant="outline"
                  onClick={() => onRemoveSkill(skill.name)}
                >
                  <Trash2 size={15} />
                </Button>
              </Tooltip>
            : skill.installable ?
              <Tooltip tooltip={`Review ${skill.name}`}>
                <Button
                  aria-label={`Review ${skill.name}`}
                  disabled={skillBusy}
                  size="sm"
                  variant="outline"
                  onClick={() => onReviewSkill(skill)}
                >
                  <Download size={15} />
                </Button>
              </Tooltip>
            : null}
          </div>
        ))
      : <p className="panel-empty">No Skills available</p>}
    </section>

    {skillCandidate ?
      <section className="panel-section skill-review" aria-live="polite">
        <h3>Review installation</h3>
        <strong>
          {skillCandidate.name} {skillCandidate.version}
        </strong>
        <span>{skillCandidate.approval_summary}</span>
        <span>
          Tools: {skillCandidate.declared_tools.join(", ") || "None declared"}
        </span>
        <span>
          Network: {skillCandidate.requires_network ? "Required" : "Disabled"}
        </span>
        <span>Data access: {skillCandidate.data_access_summary}</span>
        <span>
          Dataset types:{" "}
          {skillCandidate.dataset_types.join(", ") || "Not declared"}
        </span>
        <span>
          Review:{" "}
          {skillCandidate.review === "repository-reviewed" ?
            "Repository reviewed"
          : "Local and unreviewed"}
        </span>
        <span>
          Controlled data:{" "}
          {skillCandidate.controlled_data_ready ?
            "Deployment approved"
          : "Not approved"}
        </span>
        <span title={skillCandidate.tree_sha256}>
          Content: {skillCandidate.tree_sha256.slice(0, 12)}
        </span>
        <label className="checkbox-control">
          <Checkbox
            checked={skillApproved}
            onCheckedChange={(checked) => onSetSkillApproved(checked === true)}
          />
          Approve this exact Skill revision
        </label>
        <Button disabled={!skillApproved || skillBusy} onClick={onInstallSkill}>
          {skillBusy ?
            <LoaderCircle className="request-activity-icon" size={15} />
          : <Download size={15} />}
          Install
        </Button>
      </section>
    : null}

    <details className="advanced-section">
      <summary>Install from this environment</summary>
      <div className="advanced-section-content">
        <label>
          Local Agent Skill directory
          <Input
            value={skillSource}
            onChange={(event) => onSetSkillSource(event.target.value)}
          />
        </label>
        <Button
          disabled={!skillSource.trim() || skillBusy}
          variant="outline"
          onClick={onInspectLocalSkill}
        >
          Inspect
        </Button>
        <small>
          Local Skills have not passed repository review. Heartwood verifies the
          complete directory and records the exact installed digest.
        </small>
      </div>
    </details>
  </>
);

const SpecialistsContent = ({ specialistSettings }: UtilitySheetProps) => {
  const available =
    specialistSettings?.specialists.filter(
      (role) => role.availability === "available",
    ) ?? [];
  const unavailable =
    specialistSettings?.specialists.filter(
      (role) => role.availability === "unavailable",
    ) ?? [];
  return (
    <>
      <SheetHeader>
        <SheetTitle>Research specialists</SheetTitle>
        <SheetDescription>
          Bounded research specialists the agent can use for focused tasks
        </SheetDescription>
      </SheetHeader>
      <section className="panel-section specialist-list">
        <h3>Available</h3>
        {available.length ?
          available.map((role) => (
            <article className="specialist-row" key={role.specialist_id}>
              <div>
                <strong>{role.label}</strong>
                <span>{role.description}</span>
                <small>{role.presentation_summary}</small>
              </div>
              {role.skills.length ?
                <div className="specialist-skills" aria-label="Verified Skills">
                  {role.skills.map((skill) => (
                    <Badge key={skill} variant="secondary">
                      {skill}
                    </Badge>
                  ))}
                </div>
              : null}
            </article>
          ))
        : <p className="panel-empty">No specialists available</p>}
      </section>
      {unavailable.length ?
        <details className="advanced-section">
          <summary>Additional roles</summary>
          <div className="advanced-section-content specialist-list">
            {unavailable.map((role) => (
              <article
                className="specialist-row unavailable"
                key={role.specialist_id}
              >
                <div>
                  <strong>{role.label}</strong>
                  <span>{role.description}</span>
                  {role.unavailable_reason ?
                    <small>{role.unavailable_reason}</small>
                  : null}
                </div>
              </article>
            ))}
          </div>
        </details>
      : null}
    </>
  );
};

const defaultEffort = "default";

const defaultEffortLabel = (effort: ReasoningEffortState): string =>
  !effort.openhands_default_known ? "Default, decided by the endpoint"
  : effort.openhands_default === null ? "Default, none sent"
  : `Default, OpenHands sends ${effort.openhands_default}`;

const ReasoningEffortControl = ({
  id,
  label,
  emptyLabel,
  value,
  effort,
  lockedReason,
  onSelect,
}: {
  id: string;
  label: string;
  emptyLabel: string;
  value: string | null;
  effort: ReasoningEffortState;
  lockedReason: string | null;
  onSelect: (level: string | null) => void;
}) => (
  <div className="reasoning-effort">
    <span id={id}>{label}</span>
    <Select
      disabled={
        (effort.supported.length === 0 && value === null) ||
        lockedReason !== null
      }
      value={value ?? defaultEffort}
      onValueChange={(selected) =>
        onSelect(selected === defaultEffort ? null : selected)
      }
    >
      <SelectTrigger aria-labelledby={id}>
        <SelectValue />
      </SelectTrigger>
      <SelectContent>
        <SelectGroup>
          <SelectItem value={defaultEffort}>{emptyLabel}</SelectItem>
          {(
            value !== null && !effort.supported.some((level) => level === value)
          ) ?
            <SelectItem value={value}>
              {value}, not supported by this route
            </SelectItem>
          : null}
          {effort.supported.map((level) => (
            <SelectItem key={level} value={level}>
              {level}
            </SelectItem>
          ))}
        </SelectGroup>
      </SelectContent>
    </Select>
    <small>{lockedReason ?? effort.summary}</small>
  </div>
);

const SettingsContent = (props: UtilitySheetProps) => {
  const {
    actions,
    artifacts,
    profileDraft,
    projectReadiness,
    settings,
    validation,
    onCancelModelTransfer,
    onConnectModel,
    onConfigureModelSource,
    onDownload,
    onDownloadCustom,
    onDiscoverModels,
    onExportLocalModel,
    onForgetCredential,
    onInspectModelBundle,
    onInspectModelRepository,
    onImportModelBundle,
    onImportLocalModel,
    onInitializeProject,
    onPollSubscriptionLogin,
    onProfileDraft,
    onRefreshSettings,
    onRemoveProfile,
    onSaveProfile,
    onSelectActionMode,
    onSelectProfile,
    onSelectReasoningEffort,
    onStartSubscriptionLogin,
    onValidateProfile,
  } = props;
  const [settingsView, setSettingsView] = useState<"actions" | "models">(
    props.panel === "action-review" ? "actions" : "models",
  );
  const [downloadConfirmation, setDownloadConfirmation] =
    useState<LocalModelChoice | null>(null);
  const localModels = artifacts ? localModelOptions(artifacts) : [];
  const recommendedModels = localModels.filter((model) => model.recommended);
  const evaluationModels = localModels.filter(
    (model) => model.catalog_source === "catalog" && !model.recommended,
  );
  const isolationStatus =
    settings === null ? null : (
      credentialIsolationStatus(settings.credential_isolation)
    );
  const activeProfile = settings?.profiles.find(
    (profile) => profile.profile_id === settings.active_profile,
  );
  const activeProfileLabel =
    settings && activeProfile ?
      modelProfileLabel(activeProfile, settings)
    : null;
  const applyPreset = (presetId: string) => {
    const preset = settings?.presets.find(
      (item) => item.preset_id === presetId,
    );
    if (!preset) return;
    onProfileDraft({
      ...profileDraft,
      model: preset.model_prefix,
      base_url: preset.base_url,
      policy_endpoint: preset.policy_endpoint ?? profileDraft.policy_endpoint,
      credential_kind: preset.credential_kind,
      auth_type: "api_key",
      subscription_vendor: null,
      api_key_env: preset.api_key_env,
      api_key_file: null,
      description: preset.description,
    });
  };
  return (
    <>
      <SheetHeader>
        <SheetTitle>
          {projectReadiness?.state === "setup-required" ?
            "Set up Heartwood"
          : "Settings"}
        </SheetTitle>
        <SheetDescription>
          {projectReadiness?.state === "setup-required" ?
            "Choose a model for this project"
          : "Project model and action review"}
        </SheetDescription>
      </SheetHeader>
      <Tabs
        value={settingsView}
        onValueChange={(value) =>
          setSettingsView(value === "actions" ? "actions" : "models")
        }
      >
        <TabsList aria-label="Settings view" className="settings-tabs" grow>
          <TabsTrigger value="models">Models</TabsTrigger>
          <TabsTrigger value="actions">Action Review</TabsTrigger>
        </TabsList>

        <TabsContent className="settings-tab-content" value="models">
          <div className="sheet-toolbar">
            <Button size="sm" variant="outline" onClick={onRefreshSettings}>
              <RotateCcw size={15} />
              Refresh
            </Button>
          </div>
          <ProjectReadinessSummary
            readiness={projectReadiness}
            startup={props.startupPlan}
            onInitialize={onInitializeProject}
          />
          {settings?.profiles.length ?
            <section className="panel-section">
              <h3>Active model</h3>
              <div className="inline-control">
                <Select
                  value={settings.active_profile ?? undefined}
                  onValueChange={onSelectProfile}
                >
                  <SelectTrigger
                    aria-label="Active model profile"
                    title={activeProfileLabel ?? undefined}
                  >
                    <SelectValue placeholder="Not configured" />
                  </SelectTrigger>
                  <SelectContent>
                    <SelectGroup>
                      {settings.profiles.map((profile) => (
                        <SelectItem
                          key={profile.profile_id}
                          value={profile.profile_id}
                        >
                          {modelProfileLabel(profile, settings)}
                        </SelectItem>
                      ))}
                    </SelectGroup>
                  </SelectContent>
                </Select>
                <Tooltip tooltip="Validate active profile">
                  <Button
                    aria-label="Validate active model profile"
                    disabled={!settings.active_profile}
                    size="sm"
                    variant="outline"
                    onClick={() =>
                      onValidateProfile(settings.active_profile ?? undefined)
                    }
                  >
                    <ShieldCheck size={16} />
                  </Button>
                </Tooltip>
              </div>
              {props.sessionEffort ?
                <ReasoningEffortControl
                  effort={props.sessionEffort}
                  emptyLabel={
                    props.sessionEffort.profile_level === null ?
                      "Use the model profile"
                    : `Use the model profile, ${props.sessionEffort.profile_level}`
                  }
                  id="session-reasoning-effort-label"
                  label="Reasoning effort for this session"
                  lockedReason={props.actionModeLockedReason}
                  value={props.sessionEffort.session_level}
                  onSelect={props.onSelectSessionReasoningEffort}
                />
              : null}
              {settings.reasoning_effort ?
                <ReasoningEffortControl
                  effort={settings.reasoning_effort}
                  emptyLabel={defaultEffortLabel(settings.reasoning_effort)}
                  id="reasoning-effort-label"
                  label="Reasoning effort for the model profile"
                  lockedReason={props.actionModeLockedReason}
                  value={settings.reasoning_effort.selected}
                  onSelect={onSelectReasoningEffort}
                />
              : null}
              <div className="validation-status">
                <Badge variant={isolationStatus?.variant ?? "outline"}>
                  {isolationStatus?.label ?? "Not configured"}
                </Badge>
                <span>Model credentials</span>
                <small>{settings.credential_isolation.summary}</small>
              </div>
              <div className="validation-status">
                <Badge variant="outline">
                  {settings.data_handling ? "Declared" : "Not declared"}
                </Badge>
                <span>Data handling</span>
                <small>{settings.data_handling_summary}</small>
              </div>
              {validation ?
                <div className="validation-status">
                  <Badge
                    variant={
                      validation.policy_decision.decision === "allow" ?
                        "secondary"
                      : "destructiveLight"
                    }
                  >
                    {validation.policy_decision.decision === "allow" ?
                      "Authorized"
                    : "Not authorized"}
                  </Badge>
                  <span>
                    {credentialStatusLabel(validation.credential_status)}
                  </span>
                  <small>
                    {validation.policy_decision.decision === "allow" ?
                      "Allowed by this environment"
                    : validation.policy_decision.reason}
                  </small>
                </div>
              : null}
            </section>
          : null}

          <section className="panel-section artifact-list">
            <h3>Models Heartwood can run</h3>
            {artifacts && recommendedModels.length ?
              (["standard", "powerful", "maximum"] as const).map((tier) => {
                const tierModels = recommendedModels.filter(
                  (model) => model.tier === tier,
                );
                return tierModels.length ?
                    <Fragment key={tier}>
                      <h4>{localTierLabel(tier)}</h4>
                      {tierModels.map((model) => {
                        const download = artifacts.downloads.find(
                          (item) => item.model_id === model.model_id,
                        );
                        return (
                          <div className="artifact-row" key={model.model_id}>
                            <div>
                              <strong>{model.label}</strong>
                              <span>
                                {localComputeLabel(model.runtime)} ·{" "}
                                {formatBytes(model.size_bytes)} ·{" "}
                                {model.context_window.toLocaleString()} tokens
                              </span>
                              <small>{model.purpose}</small>
                              <small>{model.availability_reason}</small>
                              {model.recommended_resource_envelope ?
                                <small>
                                  {model.recommended_resource_envelope}
                                </small>
                              : null}
                              <details className="model-plan-source">
                                <summary>Technical details</summary>
                                <div>
                                  <small>Precision: {model.precision}</small>
                                  <small>License: {model.license_id}</small>
                                  <small>
                                    Maximum context:{" "}
                                    {model.maximum_context_window.toLocaleString()}{" "}
                                    tokens
                                  </small>
                                  {model.tool_call_parser ?
                                    <>
                                      <small>
                                        Tool parser: {model.tool_call_parser},
                                        tensor parallelism:{" "}
                                        {model.tensor_parallel_size}
                                      </small>
                                      {model.reasoning_parser ?
                                        <small>
                                          Reasoning parser:{" "}
                                          {model.reasoning_parser}
                                        </small>
                                      : null}
                                    </>
                                  : null}
                                  <small>
                                    Revision: {model.source_revision}
                                  </small>
                                </div>
                              </details>
                              <ArtifactDownloadStatus
                                active={model.active}
                                alias={model.label}
                                download={download}
                              />
                            </div>
                            <Tooltip
                              tooltip={
                                download?.status === "ready" ?
                                  `${model.label} is ready`
                                : `Download ${model.label}`
                              }
                            >
                              <Button
                                aria-label={`Download ${model.label}`}
                                disabled={
                                  !model.available ||
                                  download?.status === "downloading" ||
                                  download?.status === "ready"
                                }
                                isPending={download?.status === "downloading"}
                                size="sm"
                                variant="outline"
                                onClick={() => setDownloadConfirmation(model)}
                              >
                                {download?.status === "ready" ?
                                  <Check size={15} />
                                : <Download size={15} />}
                              </Button>
                            </Tooltip>
                          </div>
                        );
                      })}
                    </Fragment>
                  : null;
              })
            : <p className="panel-empty">No recommended models available</p>}
          </section>

          {evaluationModels.length ?
            <details className="advanced-section">
              <summary>Models not qualified for this platform</summary>
              <div className="advanced-section-content artifact-list">
                <p className="panel-empty">
                  These pinned configurations require explicit evaluation.
                  Heartwood does not recommend them.
                </p>
                {evaluationModels.map((model) => (
                  <div className="artifact-row" key={model.model_id}>
                    <div>
                      <strong>{model.label}</strong>
                      <span>
                        {localTierLabel(model.tier)} ·{" "}
                        {formatBytes(model.size_bytes)}
                      </span>
                      <small>{model.availability_reason}</small>
                    </div>
                    <Tooltip tooltip={`Review ${model.label}`}>
                      <Button
                        aria-label={`Review download for ${model.label}`}
                        disabled={!model.available}
                        size="sm"
                        variant="outline"
                        onClick={() => setDownloadConfirmation(model)}
                      >
                        <Download size={15} />
                      </Button>
                    </Tooltip>
                  </div>
                ))}
              </div>
            </details>
          : null}

          <ModelTransferSetup
            artifacts={artifacts}
            onCancel={onCancelModelTransfer}
            onExport={onExportLocalModel}
            onImport={onImportModelBundle}
            onInspect={onInspectModelBundle}
          />

          <CustomLocalModelSetup
            downloads={artifacts?.downloads ?? []}
            onDownload={onDownloadCustom}
            onImport={onImportLocalModel}
            onInspect={onInspectModelRepository}
          />

          <ModelConnectionSetup
            settings={settings}
            onConnect={onConnectModel}
            onConfigureSource={onConfigureModelSource}
            onDiscover={onDiscoverModels}
            onForgetCredential={onForgetCredential}
            onPollSubscriptionLogin={onPollSubscriptionLogin}
            onStartSubscriptionLogin={onStartSubscriptionLogin}
            onSubscriptionComplete={onRefreshSettings}
          />

          <ModelDownloadConfirmation
            model={downloadConfirmation}
            onCancel={() => setDownloadConfirmation(null)}
            onConfirm={() => {
              if (downloadConfirmation) {
                onDownload(downloadConfirmation.model_id);
                setDownloadConfirmation(null);
              }
            }}
          />

          <details className="advanced-section">
            <summary>More options</summary>
            <div className="advanced-section-content">
              <div className="profile-list">
                {settings?.profiles
                  .filter((profile) => profile.profile_id !== "heartwood")
                  .map((profile) => (
                    <div className="profile-row" key={profile.profile_id}>
                      <button
                        type="button"
                        onClick={() =>
                          onProfileDraft(profileDraftFrom(profile))
                        }
                      >
                        <strong>{profile.profile_id}</strong>
                        <span>{profile.model}</span>
                      </button>
                      <Tooltip tooltip={`Remove ${profile.profile_id}`}>
                        <Button
                          aria-label={`Remove ${profile.profile_id}`}
                          size="sm"
                          variant="outline"
                          onClick={() => onRemoveProfile(profile.profile_id)}
                        >
                          <Trash2 size={15} />
                        </Button>
                      </Tooltip>
                    </div>
                  ))}
              </div>
              <ProfileEditor
                draft={profileDraft}
                settings={settings}
                onApplyPreset={applyPreset}
                onDraft={onProfileDraft}
                onSave={onSaveProfile}
              />
            </div>
          </details>
        </TabsContent>
        <TabsContent className="settings-tab-content" value="actions">
          <ActionReviewSettings
            actions={actions}
            lockedReason={props.actionModeLockedReason}
            onSelect={onSelectActionMode}
          />
        </TabsContent>
      </Tabs>
    </>
  );
};

const ActionReviewSettings = ({
  actions,
  lockedReason,
  onSelect,
}: {
  actions: ActionSettings | null;
  lockedReason: string | null;
  onSelect: (mode: ActionReviewMode) => Promise<void>;
}) => {
  const [pendingMode, setPendingMode] = useState<ActionReviewMode | null>(null);
  if (actions === null) {
    return (
      <section className="panel-section action-mode-section" aria-live="polite">
        <h3>Action review</h3>
        <span>Loading project settings</span>
      </section>
    );
  }
  // While session work is active the gateway accepts only a stricter mode.
  const selectedIndex = actions.modes.findIndex(
    (option) => option.mode === actions.review_mode,
  );
  const selectable = (mode: ActionReviewMode) =>
    actions.change_allowed ||
    actions.modes.findIndex((option) => option.mode === mode) <= selectedIndex;
  const available = actions.modes.filter(
    (option) => option.allowed && selectable(option.mode),
  );
  const held = actions.modes.filter(
    (option) => option.allowed && !selectable(option.mode),
  );
  const unavailable = actions.modes.filter((option) => !option.allowed);
  const effectiveLockedReason =
    lockedReason ??
    (actions.change_allowed ? null : actions.change_blocked_reason);
  const disabled = lockedReason !== null || pendingMode !== null;
  const select = async (mode: ActionReviewMode) => {
    if (mode === actions.review_mode || disabled) return;
    setPendingMode(mode);
    try {
      await onSelect(mode);
    } finally {
      setPendingMode(null);
    }
  };
  return (
    <section className="panel-section action-mode-section">
      <div className="action-mode-heading">
        <div>
          <h3>Choose when Heartwood pauses</h3>
          <p>{actions.scope_description}</p>
        </div>
        {pendingMode ?
          <LoaderCircle
            aria-label="Saving action review mode"
            className="request-activity-icon"
            size={18}
          />
        : null}
      </div>
      {effectiveLockedReason ?
        <div className="action-mode-notice" role="status">
          <ShieldCheck size={16} aria-hidden="true" />
          <span>{effectiveLockedReason}</span>
        </div>
      : null}
      <RadioGroup<ActionReviewMode>
        aria-label="Action review mode"
        className="action-mode-options"
        disabled={disabled}
        options={available.map((option) => ({
          value: option.mode,
          label: (
            <span className="action-mode-option">
              <span className="action-mode-option-heading">
                <strong>{option.label}</strong>
                {option.mode === actions.default_mode ?
                  <Badge variant="secondary">Default</Badge>
                : null}
                {pendingMode === option.mode ?
                  <span>Saving</span>
                : null}
              </span>
              <span>{option.description}</span>
            </span>
          ),
        }))}
        value={actions.review_mode}
        onChange={(mode) => void select(mode)}
      />
      {held.length ?
        <div className="action-mode-unavailable">
          <strong>Available when no session is active</strong>
          {held.map((option) => (
            <div aria-disabled="true" key={option.mode}>
              <span>{option.label}</span>
              <small>{option.description}</small>
            </div>
          ))}
        </div>
      : null}
      {unavailable.length ?
        <div className="action-mode-unavailable">
          <strong>Limited by this environment</strong>
          {unavailable.map((option) => (
            <div aria-disabled="true" key={option.mode}>
              <span>{option.label}</span>
              <small>
                {option.unavailable_reason ??
                  "Not permitted by this deployment's policy."}
              </small>
            </div>
          ))}
        </div>
      : null}
    </section>
  );
};

const ProjectReadinessSummary = ({
  readiness,
  startup,
  onInitialize,
}: {
  readiness: ProjectReadiness | null;
  startup: StartupPlan | null;
  onInitialize: () => Promise<void>;
}) => {
  if (!readiness) {
    return (
      <section className="panel-section project-readiness" aria-live="polite">
        <h3>This project</h3>
        <span>Checking setup</span>
      </section>
    );
  }
  const status = readinessStatus(readiness.state);
  const attention = readiness.checks.filter((check) => check.status !== "pass");
  return (
    <section className="panel-section project-readiness" aria-live="polite">
      <div className="project-readiness-heading">
        <div>
          <h3>This project</h3>
          <strong>{projectName(readiness.project_root)}</strong>
        </div>
        <Badge variant={status.variant}>{status.label}</Badge>
      </div>
      {startup ?
        <span>{startup.summary}</span>
      : null}
      {attention.slice(0, 2).map((check) => (
        <div className="readiness-attention" key={check.check_id}>
          <strong>{check.title ?? "Setup needs attention"}</strong>
          <span>{check.summary}</span>
          {check.code ?
            <small>{check.code}</small>
          : null}
        </div>
      ))}
      {startup && startup.phase !== "ready" ?
        <div className="project-next-step">
          <strong>Next step</strong>
          <span>{startup.next_action}</span>
        </div>
      : null}
      {startup?.phase === "project-review" ?
        <Button onClick={() => void onInitialize()}>Use this project</Button>
      : null}
      <details>
        <summary>Project details</summary>
        <div className="project-detail-content">
          <small>Platform: {readiness.platform_id}</small>
          <small>Project: {readiness.project_root}</small>
          <ul className="readiness-checks">
            {readiness.checks.map((check) => (
              <li data-status={check.status} key={check.check_id}>
                <span>{check.summary}</span>
                {check.status === "pass" ? null : (
                  <small>
                    {check.next_action ?? "Review this check and try again."}
                  </small>
                )}
              </li>
            ))}
          </ul>
        </div>
      </details>
      <EffectivePolicySummary policy={readiness.policy} />
    </section>
  );
};

type EffectivePolicy = ProjectReadiness["policy"];

// Every reported policy dimension needs a label, so a field added to the gateway
// contract fails type checking until the browser shows it.
const effectivePolicyLabels: Record<
  Exclude<keyof EffectivePolicy, "source" | "manifest" | "change_refused">,
  { label: string; unset?: string }
> = {
  manifest_sha256: { label: "Manifest SHA-256", unset: "None" },
  policy_id: { label: "Policy" },
  platform_id: { label: "Platform" },
  deny_egress_by_default: { label: "Unlisted egress denied" },
  model_endpoints: { label: "Model endpoints" },
  model_catalog_endpoints: { label: "Model catalog endpoints" },
  capability_tiers: { label: "Capability tiers" },
  action_review_modes: { label: "Review modes" },
  credential_references: { label: "Credential names" },
  credential_backends: { label: "Credential backends" },
  checkpoint_signer_profiles: {
    label: "Checkpoint signers",
    unset: "Deployment registry",
  },
  data_destinations: { label: "Data destinations", unset: "Any" },
  aggregate_count_floor: { label: "Aggregate count floor" },
  isolated_worker: { label: "Isolated worker" },
  checkpoint_evidence: { label: "Checkpoint evidence" },
};

const policyValue = (
  value: EffectivePolicy[keyof typeof effectivePolicyLabels],
  unset = "None",
) => {
  if (value === null) return unset;
  if (Array.isArray(value)) return value.length > 0 ? value.join(", ") : "None";
  if (typeof value === "boolean") return value ? "Yes" : "No";
  return String(value);
};

const EffectivePolicySummary = ({ policy }: { policy: EffectivePolicy }) => (
  <details className="effective-policy">
    <summary>Effective policy</summary>
    <div className="project-detail-content">
      <small>
        Source:{" "}
        {policy.source === "deployment" ?
          ["Operator deployment manifest", policy.manifest]
            .filter(Boolean)
            .join(" ")
        : `Platform policy (${policy.platform_id})`}
      </small>
      {(
        Object.keys(effectivePolicyLabels) as Array<
          keyof typeof effectivePolicyLabels
        >
      ).map((name) => (
        <small key={name}>
          {effectivePolicyLabels[name].label}:{" "}
          {policyValue(policy[name], effectivePolicyLabels[name].unset)}
        </small>
      ))}
    </div>
  </details>
);

const readinessStatus = (
  state: ProjectReadiness["state"],
): { label: string; variant: "destructiveLight" | "outline" | "secondary" } => {
  if (state === "ready") return { label: "Ready", variant: "secondary" };
  if (state === "setup-required")
    return { label: "Setup needed", variant: "outline" };
  if (state === "compute-required")
    return { label: "Model runtime needed", variant: "outline" };
  return { label: "Needs attention", variant: "destructiveLight" };
};

const projectName = (root: string): string => {
  const parts = root.split(/[\\/]/).filter(Boolean);
  return parts.at(-1) ?? root;
};

const localModelOptions = (catalog: ModelArtifacts): LocalModelChoice[] =>
  catalog.models;

const localComputeLabel = (runtime: LocalModelChoice["runtime"]): string =>
  runtime === "vllm" ? "Requires an NVIDIA GPU" : "Runs on CPU";

const localTierLabel = (tier: LocalModelChoice["tier"]): string => {
  if (tier === "maximum") return "Maximum capability";
  return tier.charAt(0).toUpperCase() + tier.slice(1);
};

const ModelDownloadConfirmation = ({
  model,
  onCancel,
  onConfirm,
}: {
  model: LocalModelChoice | null;
  onCancel: () => void;
  onConfirm: () => void;
}) => (
  <Dialog open={model !== null} onOpenChange={(open) => !open && onCancel()}>
    <DialogContent size="md">
      <DialogHeader>
        <DialogTitle>Download {model?.label ?? "model"}?</DialogTitle>
        <DialogDescription>
          Model weights are stored in this project and may take several minutes
          to download and start.
        </DialogDescription>
      </DialogHeader>
      {model ?
        <div className="local-model-plan">
          {model.qualification === "unvalidated" ?
            <Badge variant="warningLight">Not tested</Badge>
          : null}
          <strong>{formatBytes(model.size_bytes)} download</strong>
          <span>
            Allow up to {formatBytes(model.recommended_disk_bytes)} of
            persistent storage.
          </span>
          <small>{model.recommended_resource_envelope}</small>
          <small>
            Expected startup:{" "}
            {formatDurationRange(
              model.startup_seconds_min,
              model.startup_seconds_max,
            )}
          </small>
          <details className="model-plan-source">
            <summary>Source and runtime details</summary>
            <div>
              <small>Repository: {model.source_repository}</small>
              <small>Revision: {model.source_revision}</small>
              <small>
                {model.precision} · {model.context_window.toLocaleString()}{" "}
                token default
              </small>
              {model.tool_call_parser ?
                <small>
                  Tool parser: {model.tool_call_parser}
                  {model.reasoning_parser ?
                    ` · Reasoning parser: ${model.reasoning_parser}`
                  : ""}
                </small>
              : null}
            </div>
          </details>
        </div>
      : null}
      <DialogFooter>
        <Button variant="outline" onClick={onCancel}>
          Cancel
        </Button>
        <Button onClick={onConfirm}>
          <Download size={15} />
          Download model
        </Button>
      </DialogFooter>
    </DialogContent>
  </Dialog>
);

const formatDurationRange = (minimum: number, maximum: number): string =>
  `${formatDuration(minimum)} to ${formatDuration(maximum)}`;

const formatDuration = (seconds: number): string => {
  if (seconds < 60) return `${seconds} seconds`;
  const minutes = Math.ceil(seconds / 60);
  return `${minutes} minute${minutes === 1 ? "" : "s"}`;
};

const latestModelTransfer = (
  transfers: ModelTransfer[],
  kind: ModelTransfer["kind"],
): ModelTransfer | undefined =>
  transfers.reduce<ModelTransfer | undefined>(
    (latest, transfer) =>
      (
        transfer.kind === kind &&
        (latest === undefined || transfer.sequence > latest.sequence)
      ) ?
        transfer
      : latest,
    undefined,
  );

const ModelTransferSetup = ({
  artifacts,
  onCancel,
  onExport,
  onImport,
  onInspect,
}: {
  artifacts: ModelArtifacts | null;
  onCancel: (transferId: string) => Promise<ModelTransfer>;
  onExport: (request: ModelTransferExportRequest) => Promise<ModelTransfer>;
  onImport: (request: ModelTransferImportRequest) => Promise<ModelTransfer>;
  onInspect: (
    request: ModelTransferInspectRequest,
  ) => Promise<ModelTransferPlan>;
}) => {
  const [exportPath, setExportPath] = useState("");
  const [importPath, setImportPath] = useState("");
  const [plan, setPlan] = useState<ModelTransferPlan | null>(null);
  const [approved, setApproved] = useState(false);
  const [operation, setOperation] = useState<
    "cancel" | "export" | "import" | "inspect" | null
  >(null);
  const [exportTransferId, setExportTransferId] = useState<string | null>(null);
  const [importTransferId, setImportTransferId] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const transfers = artifacts?.transfers ?? [];
  const selected = artifacts?.models.find((model) => model.selected) ?? null;
  const exportTransfer =
    exportTransferId === null ?
      latestModelTransfer(transfers, "export")
    : transfers.find((transfer) => transfer.transfer_id === exportTransferId);
  const importTransfer =
    importTransferId === null ?
      latestModelTransfer(transfers, "import")
    : transfers.find((transfer) => transfer.transfer_id === importTransferId);

  const inspect = async () => {
    if (!importPath.trim()) return;
    setOperation("inspect");
    setError(null);
    setPlan(null);
    setApproved(false);
    try {
      setPlan(await onInspect({ path: importPath.trim() }));
    } catch (caught) {
      setError(errorMessage(caught));
    } finally {
      setOperation(null);
    }
  };

  const exportModel = async () => {
    if (!exportPath.trim()) return;
    setOperation("export");
    setError(null);
    try {
      const transfer = await onExport({ path: exportPath.trim() });
      setExportTransferId(transfer.transfer_id);
    } catch (caught) {
      setError(errorMessage(caught));
    } finally {
      setOperation(null);
    }
  };

  const importModel = async () => {
    if (!plan || !approved) return;
    setOperation("import");
    setError(null);
    try {
      const transfer = await onImport({
        approved: true,
        manifest_sha256: plan.manifest_sha256,
        path: plan.bundle_path,
      });
      setImportTransferId(transfer.transfer_id);
    } catch (caught) {
      setError(errorMessage(caught));
    } finally {
      setOperation(null);
    }
  };

  const cancel = async (transferId: string) => {
    setOperation("cancel");
    setError(null);
    try {
      await onCancel(transferId);
    } catch (caught) {
      setError(errorMessage(caught));
    } finally {
      setOperation(null);
    }
  };

  return (
    <details className="advanced-section local-model-transfer">
      <summary>Move a model between environments</summary>
      <div className="advanced-section-content local-model-form">
        <p className="panel-empty">
          Create a verified bundle in a connected environment, transfer it
          through an approved channel, then inspect and import it without a
          network connection.
        </p>
        <section className="model-transfer-section">
          <h4>Export the selected model</h4>
          <small>
            {selected ?
              `${selected.label} is selected for this project.`
            : "Select or download a model before exporting it."}
          </small>
          <label>
            New bundle path
            <Input
              placeholder="/approved-transfer/heartwood-model.zip"
              value={exportPath}
              onChange={(event) => setExportPath(event.target.value)}
            />
          </label>
          <Button
            disabled={
              !selected ||
              !exportPath.trim() ||
              operation !== null ||
              transferIsActive(exportTransfer)
            }
            isPending={operation === "export"}
            variant="outline"
            onClick={() => void exportModel()}
          >
            <ArrowUpFromLine size={15} />
            Create bundle
          </Button>
          <ModelTransferStatus
            transfer={exportTransfer}
            onCancel={(transferId) => void cancel(transferId)}
          />
        </section>
        <section className="model-transfer-section">
          <h4>Import a transferred bundle</h4>
          <label>
            Bundle path
            <Input
              placeholder="/approved-transfer/heartwood-model.zip"
              value={importPath}
              onChange={(event) => {
                setImportPath(event.target.value);
                setPlan(null);
                setApproved(false);
                setError(null);
              }}
            />
          </label>
          <Button
            disabled={!importPath.trim() || operation !== null}
            isPending={operation === "inspect"}
            variant="outline"
            onClick={() => void inspect()}
          >
            <Archive size={15} />
            Inspect bundle
          </Button>
          {plan ?
            <div className="local-model-plan" role="status">
              <strong>{plan.model.label}</strong>
              <span>
                {formatBytes(plan.model.size_bytes)} · {plan.file_count} files ·{" "}
                {localComputeLabel(plan.model.runtime)}
              </span>
              <small>Repository: {plan.model.source_repository}</small>
              <small>Revision: {plan.model.source_revision}</small>
              <small>License: {plan.model.license_posture}</small>
              {plan.warnings.length ?
                <ul className="model-transfer-warnings">
                  {plan.warnings.map((warning) => (
                    <li key={warning}>{warning}</li>
                  ))}
                </ul>
              : null}
              <label className="checkbox-control">
                <Checkbox
                  checked={approved}
                  onCheckedChange={(checked) => setApproved(checked === true)}
                />
                I reviewed the model license and transfer source
              </label>
              <Button
                disabled={
                  !approved ||
                  operation !== null ||
                  transferIsActive(importTransfer)
                }
                isPending={operation === "import"}
                onClick={() => void importModel()}
              >
                <ArrowDownToLine size={15} />
                Import model
              </Button>
            </div>
          : null}
          <ModelTransferStatus
            transfer={importTransfer}
            onCancel={(transferId) => void cancel(transferId)}
          />
        </section>
        {error ?
          <small role="alert">{error}</small>
        : null}
      </div>
    </details>
  );
};

const ModelTransferStatus = ({
  transfer,
  onCancel,
}: {
  transfer: ModelTransfer | undefined;
  onCancel: (transferId: string) => void;
}) => {
  if (!transfer) return null;
  if (transfer.status === "error") {
    return (
      <small role="alert">{transfer.error ?? "Model transfer failed"}</small>
    );
  }
  if (transfer.status === "cancelled") {
    return <small role="status">Model transfer cancelled.</small>;
  }
  if (transfer.status === "ready") {
    const label = transfer.kind === "export" ? "Bundle ready" : "Model ready";
    return (
      <small role="status">
        {transfer.result_path ?
          `${label}: ${transfer.result_path}`
        : `${label}.`}
      </small>
    );
  }
  const total = Math.max(transfer.bytes_total, 1);
  const processed = Math.min(transfer.bytes_processed, total);
  return (
    <div className="download-progress" role="status">
      <Progress
        aria-label={`${transfer.kind === "export" ? "Export" : "Import"} progress for ${transfer.label}`}
        max={total}
        value={processed}
      />
      <small>
        {transfer.phase.charAt(0).toUpperCase() + transfer.phase.slice(1)} ·{" "}
        {Math.round((processed / total) * 100)}% · {formatBytes(processed)} of{" "}
        {formatBytes(total)}
      </small>
      <Button
        disabled={transfer.status === "cancelling"}
        size="sm"
        variant="outline"
        onClick={() => onCancel(transfer.transfer_id)}
      >
        {transfer.status === "cancelling" ? "Stopping…" : "Cancel"}
      </Button>
    </div>
  );
};

const transferIsActive = (transfer: ModelTransfer | undefined): boolean =>
  transfer?.status === "running" || transfer?.status === "cancelling";

const CustomLocalModelSetup = ({
  downloads,
  onDownload,
  onImport,
  onInspect,
}: {
  downloads: ModelArtifacts["downloads"];
  onDownload: (request: CustomLocalModelDownloadRequest) => Promise<void>;
  onImport: (request: LocalModelImportRequest) => Promise<void>;
  onInspect: (request: ModelRepositoryRequest) => Promise<ModelRepositoryPlan>;
}) => {
  const modelIssueUrl =
    "https://github.com/SchmiedmayerLab/heartwood/issues/new/choose";
  const [repository, setRepository] = useState("");
  const [revision, setRevision] = useState("");
  const [plan, setPlan] = useState<ModelRepositoryPlan | null>(null);
  const [pendingOperation, setPendingOperation] = useState<
    "inspect" | "download" | "import" | null
  >(null);
  const [error, setError] = useState<string | null>(null);
  const [importPath, setImportPath] = useState("");
  const [importRepository, setImportRepository] = useState("");
  const [importRevision, setImportRevision] = useState("");
  const [importLicense, setImportLicense] = useState("");
  const [importComplete, setImportComplete] = useState(false);
  const [confirmDownload, setConfirmDownload] = useState(false);
  const pending = pendingOperation !== null;
  const modelDownload =
    plan === null ? undefined : (
      downloads.find((item) => item.model_id === plan.model.model_id)
    );

  const inspect = async () => {
    if (!repository.trim()) return;
    setPendingOperation("inspect");
    setError(null);
    setPlan(null);
    try {
      setPlan(
        await onInspect({
          repository: repository.trim(),
          ...(revision.trim() ? { revision: revision.trim() } : {}),
        }),
      );
    } catch (caught) {
      setError(errorMessage(caught));
    } finally {
      setPendingOperation(null);
    }
  };

  const download = async () => {
    if (!plan) return;
    setPendingOperation("download");
    setError(null);
    try {
      await onDownload({
        repository: plan.model.source_repository,
        revision: plan.model.source_revision,
      });
    } catch (caught) {
      setError(errorMessage(caught));
    } finally {
      setPendingOperation(null);
    }
  };

  const importModel = async () => {
    if (
      !importPath.trim() ||
      !importRepository.trim() ||
      !importRevision.trim() ||
      !importLicense.trim()
    )
      return;
    setPendingOperation("import");
    setError(null);
    setImportComplete(false);
    try {
      await onImport({
        path: importPath.trim(),
        repository: importRepository.trim(),
        revision: importRevision.trim(),
        license: importLicense.trim(),
      });
      setImportComplete(true);
    } catch (caught) {
      setError(errorMessage(caught));
    } finally {
      setPendingOperation(null);
    }
  };

  return (
    <details className="advanced-section local-model-import">
      <summary>Other model</summary>
      <div className="advanced-section-content local-model-form">
        <p className="panel-empty">
          Enter a public or authorized Hugging Face model identifier. Heartwood
          will select a supported runtime and model file for this deployment.
        </p>
        <label>
          Model repository
          <Input
            autoComplete="off"
            placeholder="owner/model"
            value={repository}
            onChange={(event) => {
              setRepository(event.target.value);
              setPlan(null);
              setError(null);
            }}
          />
        </label>
        <details className="model-plan-source">
          <summary>Version options</summary>
          <label>
            Model revision
            <Input
              autoComplete="off"
              placeholder="Optional tag, branch, or commit"
              value={revision}
              onChange={(event) => {
                setRevision(event.target.value);
                setPlan(null);
                setError(null);
              }}
            />
          </label>
        </details>
        <Button
          disabled={pending || !repository.trim()}
          isPending={pendingOperation === "inspect"}
          variant="outline"
          onClick={() => void inspect()}
        >
          <Search size={15} />
          Check model
        </Button>
        {plan ?
          <div className="local-model-plan" role="status">
            <strong>{plan.model.label}</strong>
            <span>
              {localComputeLabel(plan.model.runtime)} ·{" "}
              {formatBytes(plan.model.size_bytes)} · Up to{" "}
              {plan.model.context_window.toLocaleString()} tokens
            </span>
            <small>{plan.selection_reason}</small>
            <small>{plan.model.purpose}</small>
            {plan.model.minimum_resource_envelope ?
              <small>{plan.model.minimum_resource_envelope}</small>
            : null}
            {plan.model.recommended_resource_envelope ?
              <small>{plan.model.recommended_resource_envelope}</small>
            : null}
            <small>{plan.model.license_posture}</small>
            <details className="model-plan-source">
              <summary>Source details</summary>
              <div>
                <small>Repository: {plan.model.source_repository}</small>
                <small>Revision: {plan.model.source_revision}</small>
                <small>
                  Representation:{" "}
                  {plan.model.source_path ?? "Complete repository snapshot"}
                </small>
              </div>
            </details>
            <ArtifactDownloadStatus
              active={false}
              alias={plan.model.label}
              download={modelDownload}
            />
            <Button
              disabled={
                pending ||
                modelDownload?.status === "downloading" ||
                modelDownload?.status === "ready"
              }
              isPending={
                pendingOperation === "download" ||
                modelDownload?.status === "downloading"
              }
              onClick={() => setConfirmDownload(true)}
            >
              {modelDownload?.status === "ready" ?
                <Check size={15} />
              : <Download size={15} />}
              {modelDownload?.status === "ready" ?
                "Downloaded"
              : "Download model"}
            </Button>
            <ModelDownloadConfirmation
              model={confirmDownload ? plan.model : null}
              onCancel={() => setConfirmDownload(false)}
              onConfirm={() => {
                setConfirmDownload(false);
                void download();
              }}
            />
          </div>
        : null}
        <details className="model-plan-source">
          <summary>Import an existing model</summary>
          <div className="local-model-form">
            <p className="panel-empty">
              Use a GGUF file or vLLM model directory already visible to this
              Heartwood server. The files are copied into this project.
            </p>
            <label>
              Server path
              <Input
                value={importPath}
                onChange={(event) => setImportPath(event.target.value)}
              />
            </label>
            <label>
              Source repository
              <Input
                placeholder="owner/model"
                value={importRepository}
                onChange={(event) => setImportRepository(event.target.value)}
              />
            </label>
            <label>
              Source revision
              <Input
                placeholder="Immutable commit hash"
                value={importRevision}
                onChange={(event) => setImportRevision(event.target.value)}
              />
            </label>
            <label>
              License
              <Input
                placeholder="For example, Apache-2.0"
                value={importLicense}
                onChange={(event) => setImportLicense(event.target.value)}
              />
            </label>
            <Button
              disabled={
                pending ||
                !importPath.trim() ||
                !importRepository.trim() ||
                !importRevision.trim() ||
                !importLicense.trim()
              }
              isPending={pendingOperation === "import"}
              variant="outline"
              onClick={() => void importModel()}
            >
              Import model
            </Button>
            {pendingOperation === "import" ?
              <span role="status">
                Copying and verifying model files. Keep this page open.
              </span>
            : importComplete ?
              <span role="status">Model imported and selected</span>
            : null}
          </div>
        </details>
        {error ?
          <div className="connection-error" role="alert">
            <span>{error}</span>
            {error.includes(modelIssueUrl) ?
              <a href={modelIssueUrl} rel="noreferrer" target="_blank">
                Report an unsupported model
              </a>
            : null}
          </div>
        : null}
      </div>
    </details>
  );
};

const ModelConnectionSetup = ({
  settings,
  onConnect,
  onConfigureSource,
  onDiscover,
  onForgetCredential,
  onPollSubscriptionLogin,
  onStartSubscriptionLogin,
  onSubscriptionComplete,
}: {
  settings: ModelSettings | null;
  onConnect: (request: ModelConnectRequest) => Promise<void>;
  onConfigureSource: (sourceId: ModelSource) => Promise<ModelSettings>;
  onDiscover: (request: ModelCatalogRequest) => Promise<ModelCatalog>;
  onForgetCredential: (connectionId: string) => Promise<void>;
  onPollSubscriptionLogin: (
    connectionId: string,
    loginId: string,
  ) => Promise<SubscriptionDeviceLogin>;
  onStartSubscriptionLogin: (
    connectionId: string,
  ) => Promise<SubscriptionDeviceLogin>;
  onSubscriptionComplete: () => void;
}) => {
  const [connectionId, setConnectionId] = useState<string | null>(null);
  const [catalog, setCatalog] = useState<ModelCatalog | null>(null);
  const [selectedModel, setSelectedModel] = useState("");
  const [token, setToken] = useState("");
  const [baseUrl, setBaseUrl] = useState("");
  const [manualModel, setManualModel] = useState("");
  const [remember, setRemember] = useState(false);
  const [subscriptionLogin, setSubscriptionLogin] =
    useState<SubscriptionDeviceLogin | null>(null);
  const activeSubscriptionLoginIdRef = useRef<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [sourceError, setSourceError] = useState<string | null>(null);
  const [pending, setPending] = useState(false);
  const connections =
    settings?.connections.filter(
      (candidate) => candidate.connection_id !== "heartwood",
    ) ?? [];
  const connection = connections.find(
    (candidate) => candidate.connection_id === connectionId,
  );
  const groups = connectionGroups(connections);
  const unconfiguredSources =
    settings?.source_options.filter(
      (source) =>
        source.connection_id !== "heartwood" &&
        !connections.some(
          (candidate) => candidate.connection_id === source.connection_id,
        ),
    ) ?? [];

  useEffect(() => {
    if (subscriptionLogin?.status !== "pending") return;
    const loginId = subscriptionLogin.login_id;
    activeSubscriptionLoginIdRef.current = loginId;
    let polling = false;
    const interval = window.setInterval(() => {
      if (polling) return;
      polling = true;
      void onPollSubscriptionLogin(
        subscriptionLogin.connection_id,
        subscriptionLogin.login_id,
      )
        .then((updated) => {
          if (
            activeSubscriptionLoginIdRef.current !== loginId ||
            updated.login_id !== loginId
          )
            return;
          setSubscriptionLogin(updated);
          if (updated.status === "complete") {
            activeSubscriptionLoginIdRef.current = null;
            onSubscriptionComplete();
          }
        })
        .catch((caught: unknown) => {
          if (activeSubscriptionLoginIdRef.current !== loginId) return;
          activeSubscriptionLoginIdRef.current = null;
          setError(errorMessage(caught));
          setSubscriptionLogin(null);
        })
        .finally(() => {
          polling = false;
        });
    }, subscriptionLogin.poll_interval_seconds * 1000);
    return () => {
      window.clearInterval(interval);
      if (activeSubscriptionLoginIdRef.current === loginId) {
        activeSubscriptionLoginIdRef.current = null;
      }
    };
  }, [onPollSubscriptionLogin, onSubscriptionComplete, subscriptionLogin]);

  const selectConnection = (next: ModelConnection) => {
    activeSubscriptionLoginIdRef.current = null;
    setConnectionId(next.connection_id);
    setCatalog(null);
    setSelectedModel("");
    setToken("");
    setBaseUrl(next.base_url ?? "");
    setManualModel("");
    setRemember(false);
    setSubscriptionLogin(null);
    setError(null);
    setSourceError(null);
  };

  const configureSource = async (
    sourceId: ModelSource,
    connectionId: string,
  ): Promise<ModelConnection> => {
    const updated = await onConfigureSource(sourceId);
    const configured = updated.connections.find(
      (candidate) => candidate.connection_id === connectionId,
    );
    if (!configured) throw new Error("Configured model source is unavailable");
    return configured;
  };

  const prepareSource = async (sourceId: ModelSource, connectionId: string) => {
    setPending(true);
    setSourceError(null);
    try {
      selectConnection(await configureSource(sourceId, connectionId));
    } catch (caught) {
      setSourceError(errorMessage(caught));
    } finally {
      setPending(false);
    }
  };

  const discover = async () => {
    if (!connection) return;
    setPending(true);
    setError(null);
    setCatalog(null);
    setSelectedModel("");
    try {
      const discovered = await onDiscover({
        connection_id: connection.connection_id,
        ...(token.trim() ? { token: token.trim() } : {}),
        ...(connection.connection_id === "custom-api" ?
          { base_url: baseUrl.trim() }
        : {}),
        refresh: true,
        ...(remember ? { remember: true } : {}),
      });
      setCatalog(discovered);
      const first = discovered.models.find(
        (model) => model.availability !== "unsupported",
      );
      setSelectedModel(first?.model_id ?? "");
    } catch (caught) {
      setError(errorMessage(caught));
    } finally {
      setPending(false);
    }
  };

  const startSubscriptionLogin = async () => {
    if (!connection?.supports_login) return;
    setPending(true);
    setError(null);
    try {
      const started = await onStartSubscriptionLogin(connection.connection_id);
      activeSubscriptionLoginIdRef.current = started.login_id;
      setSubscriptionLogin(started);
    } catch (caught) {
      setError(errorMessage(caught));
    } finally {
      setPending(false);
    }
  };

  const activateModel = async (manual: boolean) => {
    if (!connection) return;
    const modelId = manual ? manualModel.trim() : selectedModel;
    if (!modelId) return;
    setPending(true);
    setError(null);
    try {
      await onConnect({
        connection_id: connection.connection_id,
        model_id: modelId,
        ...(connection.connection_id === "custom-api" ?
          { base_url: baseUrl.trim() }
        : {}),
        ...(manual ? { manual: true } : {}),
      });
      setToken("");
    } catch (caught) {
      setError(errorMessage(caught));
    } finally {
      setPending(false);
    }
  };

  return (
    <section className="panel-section model-connections">
      {unconfiguredSources.length ?
        <div className="connection-group">
          <h3>Available connections</h3>
          <div className="connection-list">
            {unconfiguredSources.map((source) => (
              <div className="connection-row" key={source.source_id}>
                <span className="connection-icon">
                  <Building2 size={16} />
                </span>
                <div>
                  <strong>{source.label}</strong>
                  <span>{source.description}</span>
                </div>
                <Button
                  disabled={pending}
                  isPending={pending}
                  size="sm"
                  variant="outline"
                  onClick={() =>
                    void prepareSource(source.source_id, source.connection_id)
                  }
                >
                  Set up
                </Button>
              </div>
            ))}
          </div>
          {sourceError ?
            <div className="connection-error" role="alert">
              {sourceError}
            </div>
          : null}
        </div>
      : null}
      {groups.map((group) =>
        group.connections.length ?
          <div className="connection-group" key={group.label}>
            <h3>{group.label}</h3>
            <div className="connection-list">
              {group.connections.map((item) => (
                <Fragment key={item.connection_id}>
                  <div
                    className={
                      item.connection_id === connectionId ?
                        "connection-row selected"
                      : "connection-row"
                    }
                  >
                    <span className="connection-icon">
                      <ConnectionIcon connection={item} />
                    </span>
                    <div>
                      <strong>{item.label}</strong>
                      <span>{connectionStatus(item)}</span>
                    </div>
                    <Button
                      aria-expanded={item.connection_id === connectionId}
                      aria-pressed={item.connection_id === connectionId}
                      disabled={pending}
                      size="sm"
                      variant="outline"
                      onClick={() => selectConnection(item)}
                    >
                      {(
                        item.credential_status === "missing" &&
                        item.supports_login
                      ) ?
                        "Sign in"
                      : (
                        item.credential_status === "missing" &&
                        item.accepts_token
                      ) ?
                        "Connect"
                      : "Choose"}
                    </Button>
                  </div>
                  {item.connection_id === connectionId && connection ?
                    <>
                      <ModelConnectionForm
                        baseUrl={baseUrl}
                        catalog={catalog}
                        connection={connection}
                        error={error}
                        manualModel={manualModel}
                        pending={pending}
                        selectedModel={selectedModel}
                        token={token}
                        remember={remember}
                        subscriptionLogin={subscriptionLogin}
                        rememberAvailable={
                          settings?.credential_store.persistence_available ===
                            true && connection.connection_id !== "custom-api"
                        }
                        onActivate={activateModel}
                        onBaseUrl={setBaseUrl}
                        onDiscover={discover}
                        onManualModel={setManualModel}
                        onRemember={setRemember}
                        onSelectedModel={setSelectedModel}
                        onStartSubscriptionLogin={startSubscriptionLogin}
                        onToken={setToken}
                      />
                      {(
                        (item.supports_login &&
                          item.credential_status === "available") ||
                        settings?.credential_bindings.some(
                          (binding) =>
                            binding.binding_id === item.api_key_env &&
                            ["keyring", "process"].includes(
                              binding.source ?? "",
                            ),
                        )
                      ) ?
                        <Button
                          size="sm"
                          variant="ghost"
                          onClick={() =>
                            void onForgetCredential(item.connection_id)
                          }
                        >
                          {item.supports_login ? "Sign out" : "Forget API key"}
                        </Button>
                      : null}
                    </>
                  : null}
                </Fragment>
              ))}
            </div>
          </div>
        : null,
      )}
    </section>
  );
};

interface ModelConnectionFormProps {
  baseUrl: string;
  catalog: ModelCatalog | null;
  connection: ModelConnection;
  error: string | null;
  manualModel: string;
  pending: boolean;
  selectedModel: string;
  subscriptionLogin: SubscriptionDeviceLogin | null;
  token: string;
  remember: boolean;
  rememberAvailable: boolean;
  onActivate: (manual: boolean) => Promise<void>;
  onBaseUrl: (value: string) => void;
  onDiscover: () => Promise<void>;
  onManualModel: (value: string) => void;
  onSelectedModel: (value: string) => void;
  onStartSubscriptionLogin: () => Promise<void>;
  onToken: (value: string) => void;
  onRemember: (value: boolean) => void;
}

const ModelConnectionForm = ({
  baseUrl,
  catalog,
  connection,
  error,
  manualModel,
  pending,
  selectedModel,
  subscriptionLogin,
  token,
  remember,
  rememberAvailable,
  onActivate,
  onBaseUrl,
  onDiscover,
  onManualModel,
  onSelectedModel,
  onStartSubscriptionLogin,
  onToken,
  onRemember,
}: ModelConnectionFormProps) => (
  <div className="connection-form">
    <div>
      <strong>{connection.label}</strong>
      <span>{connection.description}</span>
      <span>{connection.data_handling_summary}</span>
    </div>
    {connection.connection_id === "custom-api" ?
      <label>
        Server URL
        <Input
          placeholder="https://provider.example/v1"
          type="url"
          value={baseUrl}
          onChange={(event) => onBaseUrl(event.target.value)}
        />
      </label>
    : null}
    {rememberAvailable && token.trim() ?
      <label className="checkbox-row">
        <Checkbox
          checked={remember}
          onCheckedChange={(checked) => onRemember(checked === true)}
        />
        Remember securely for this project
      </label>
    : null}
    {(
      connection.accepts_token &&
      (connection.credential_status === "missing" ||
        connection.connection_id === "custom-api")
    ) ?
      <label>
        {connection.connection_id === "custom-api" ?
          "API key (optional for loopback services)"
        : "API key"}
        <Input
          autoComplete="off"
          type="password"
          value={token}
          onChange={(event) => onToken(event.target.value)}
        />
      </label>
    : null}
    {connection.supports_login && connection.credential_status === "missing" ?
      <div className="subscription-login">
        <p>
          Sign in with a ChatGPT Plus or Pro account. OpenHands manages the
          login, credential cache, and token refresh.
        </p>
        <p>
          By continuing, you agree to{" "}
          <a
            href="https://openai.com/policies/terms-of-use/"
            rel="noreferrer"
            target="_blank"
          >
            OpenAI&apos;s Terms of Use
          </a>
          .
        </p>
        {subscriptionLogin ?
          <div role="status">
            <a
              href={subscriptionLogin.verification_url}
              rel="noreferrer"
              target="_blank"
            >
              Open ChatGPT sign-in
            </a>
            <span>
              One-time code: <code>{subscriptionLogin.user_code}</code>
            </span>
            <span>
              {subscriptionLogin.status === "pending" ?
                "Waiting for sign-in..."
              : "Signed in"}
            </span>
          </div>
        : <Button
            disabled={pending}
            isPending={pending}
            onClick={() => void onStartSubscriptionLogin()}
          >
            Sign in with ChatGPT
          </Button>
        }
      </div>
    : null}
    <Button
      disabled={
        pending ||
        (connection.supports_login &&
          connection.credential_status === "missing") ||
        (connection.connection_id === "custom-api" && !baseUrl.trim()) ||
        (connection.accepts_token &&
          connection.credential_status === "missing" &&
          connection.connection_id !== "custom-api" &&
          !token.trim())
      }
      isPending={pending}
      variant="outline"
      onClick={() => void onDiscover()}
    >
      Load models
    </Button>

    {catalog ?
      <>
        <label>
          Model
          <Select
            search={{
              placeholder: "Search models",
              emptyMessage: "No matching models",
            }}
            value={selectedModel || undefined}
            onValueChange={onSelectedModel}
          >
            <SelectTrigger
              aria-label={`Models available from ${connection.label}`}
            >
              <SelectValue placeholder="Select a model" />
            </SelectTrigger>
            <SelectContent>
              <SelectGroup>
                {catalog.models.map((model) => (
                  <SelectItem
                    disabled={model.availability === "unsupported"}
                    itemText={modelOptionLabel(model)}
                    key={model.model_id}
                    value={model.model_id}
                  >
                    {modelOptionLabel(model)}
                  </SelectItem>
                ))}
              </SelectGroup>
            </SelectContent>
          </Select>
        </label>
        {catalog.models.length ?
          <ModelChoiceStatus catalog={catalog} selectedModel={selectedModel} />
        : <p className="panel-empty">No models available</p>}
        <Button
          disabled={pending || !selectedModel}
          isPending={pending}
          onClick={() => void onActivate(false)}
        >
          Use model
        </Button>
      </>
    : null}

    {error ?
      <div className="connection-error" role="alert">
        <span>{error}</span>
        {(
          connection.connection_id === "custom-api" &&
          supportsManualModelFallback(error)
        ) ?
          <>
            <label>
              Model identifier
              <Input
                value={manualModel}
                onChange={(event) => onManualModel(event.target.value)}
              />
            </label>
            <Button
              disabled={pending || !manualModel.trim()}
              onClick={() => void onActivate(true)}
            >
              Use model
            </Button>
          </>
        : null}
      </div>
    : null}
  </div>
);

const modelOptionLabel = (model: ModelCatalog["models"][number]): string => {
  const identity =
    model.display_name === model.model_id ?
      model.model_id
    : `${model.display_name} - ${model.model_id}`;
  if (model.availability === "experimental")
    return `${identity} · Experimental`;
  if (model.availability === "unsupported") return `${identity} · Unavailable`;
  return identity;
};

const ModelChoiceStatus = ({
  catalog,
  selectedModel,
}: {
  catalog: ModelCatalog;
  selectedModel: string;
}) => {
  const model = catalog.models.find(
    (entry) => entry.model_id === selectedModel,
  );
  if (!model) return null;
  const status = modelAvailabilityStatus(model.availability);
  return (
    <div className="model-choice-status" role="status">
      <Badge
        variant={model.availability === "available" ? "secondary" : "outline"}
      >
        {status.label}
      </Badge>
      <span>{status.detail}</span>
      <span className="model-choice-capability">
        {modelCapabilityText(model)}
      </span>
    </div>
  );
};

// Unknown values stay unknown; the gateway reports only what the runtime or deployment states.
const modelCapabilityText = (model: ModelCatalog["models"][number]): string => {
  const window =
    model.context_window === null ?
      "unknown"
    : `${model.context_window.toLocaleString()} tokens`;
  const tools =
    model.supports_tools === null ? "unknown"
    : model.supports_tools ? "supported"
    : "not supported";
  return `Context window: ${window}; native tool calls: ${tools}`;
};

const connectionGroups = (connections: ModelConnection[]) => {
  const groups = new Map<
    ModelConnection["group"],
    { label: string; connections: ModelConnection[] }
  >();
  connections.forEach((connection) => {
    const existing = groups.get(connection.group);
    if (existing) {
      existing.connections.push(connection);
      return;
    }
    groups.set(connection.group, {
      label: connection.group_label,
      connections: [connection],
    });
  });
  return [...groups.values()];
};

const ConnectionIcon = ({ connection }: { connection: ModelConnection }) => {
  if (connection.connection_id === "heartwood") return <HardDrive size={16} />;
  if (connection.source === "platform") return <Building2 size={16} />;
  if (connection.connection_id === "custom-api") return <Server size={16} />;
  return <Cloud size={16} />;
};

const connectionStatus = (connection: ModelConnection): string => {
  if (connection.supports_login) {
    return connection.credential_status === "missing" ?
        "ChatGPT sign-in required"
      : "Signed in with ChatGPT";
  }
  if (connection.source === "platform") {
    return connection.credential_status === "missing" ?
        "Setup required"
      : "Provided here";
  }
  if (connection.connection_id === "heartwood") return "Managed by Heartwood";
  return connection.credential_status === "missing" ?
      "Not connected"
    : "Connected";
};

const ArtifactDownloadStatus = ({
  active,
  alias,
  download,
}: {
  active: boolean;
  alias: string;
  download: ModelArtifacts["downloads"][number] | undefined;
}) => {
  if (!download) return null;
  if (download.status === "ready") {
    return (
      <small role="status">
        {active ?
          "Downloaded and running."
        : "Downloaded. Restart Heartwood to load this model."}
      </small>
    );
  }
  if (download.status === "error") {
    return <small role="alert">{download.error ?? "Download failed"}</small>;
  }
  const total = download.bytes_total;
  const downloaded = Math.min(download.bytes_downloaded, total);
  const percentage = Math.round((downloaded / total) * 100);
  return (
    <div className="download-progress" role="status">
      <Progress
        aria-label={`Download progress for ${alias}`}
        max={total}
        value={downloaded}
      />
      <small>
        {percentage}% · {formatBytes(downloaded)} of {formatBytes(total)}
      </small>
    </div>
  );
};

const ProfileEditor = ({
  draft,
  settings,
  onApplyPreset,
  onDraft,
  onSave,
}: {
  draft: ModelProfileDraft;
  settings: ModelSettings | null;
  onApplyPreset: (presetId: string) => void;
  onDraft: (profile: ModelProfileDraft) => void;
  onSave: () => void;
}) => (
  <div className="profile-editor">
    <h3>Profile</h3>
    <label>
      Preset
      <select
        aria-label="Provider preset"
        defaultValue=""
        onChange={(event) => onApplyPreset(event.target.value)}
      >
        <option value="">Custom</option>
        {settings?.presets.map((preset) => (
          <option key={preset.preset_id} value={preset.preset_id}>
            {preset.label}
          </option>
        ))}
      </select>
    </label>
    <label>
      Profile ID
      <Input
        value={draft.profile_id}
        onChange={(event) =>
          onDraft({ ...draft, profile_id: event.target.value })
        }
      />
    </label>
    <label>
      Model
      <Input
        value={draft.model}
        onChange={(event) => onDraft({ ...draft, model: event.target.value })}
      />
    </label>
    <label>
      Base URL
      <Input
        value={draft.base_url ?? ""}
        onChange={(event) =>
          onDraft({ ...draft, base_url: nullIfEmpty(event.target.value) })
        }
      />
    </label>
    <label>
      Policy endpoint
      <Input
        value={draft.policy_endpoint}
        onChange={(event) =>
          onDraft({ ...draft, policy_endpoint: event.target.value })
        }
      />
    </label>
    <label>
      Credentials
      <select
        aria-label="Credential kind"
        value={draft.credential_kind}
        onChange={(event) =>
          onDraft({
            ...draft,
            credential_kind: event.target.value as CredentialKind,
            api_key_env: null,
            api_key_file: null,
          })
        }
      >
        <option value="none">None (loopback only)</option>
        <option value="environment">Environment variable</option>
        <option value="file">Mounted file</option>
        <option value="managed-identity">Managed identity</option>
      </select>
    </label>
    {draft.credential_kind === "environment" ?
      <label>
        API key environment variable
        <Input
          value={draft.api_key_env ?? ""}
          onChange={(event) =>
            onDraft({ ...draft, api_key_env: nullIfEmpty(event.target.value) })
          }
        />
      </label>
    : null}
    {draft.credential_kind === "file" ?
      <label>
        API key file
        <Input
          value={draft.api_key_file ?? ""}
          onChange={(event) =>
            onDraft({ ...draft, api_key_file: nullIfEmpty(event.target.value) })
          }
        />
      </label>
    : null}
    <label>
      API version
      <Input
        value={draft.api_version ?? ""}
        onChange={(event) =>
          onDraft({ ...draft, api_version: nullIfEmpty(event.target.value) })
        }
      />
    </label>
    <label>
      AWS region
      <Input
        value={draft.aws_region_name ?? ""}
        onChange={(event) =>
          onDraft({
            ...draft,
            aws_region_name: nullIfEmpty(event.target.value),
          })
        }
      />
    </label>
    <label>
      AWS profile
      <Input
        value={draft.aws_profile_name ?? ""}
        onChange={(event) =>
          onDraft({
            ...draft,
            aws_profile_name: nullIfEmpty(event.target.value),
          })
        }
      />
    </label>
    <Button onClick={onSave}>Save profile</Button>
  </div>
);

const nullIfEmpty = (value: string): string | null => value.trim() || null;

const formatBytes = (value: number): string => {
  const gibibytes = value / 1024 ** 3;
  if (gibibytes >= 1) return `${gibibytes.toFixed(1)} GiB`;
  return `${(value / 1024 ** 2).toFixed(0)} MiB`;
};

const errorMessage = (error: unknown): string =>
  error instanceof Error ? error.message : String(error);

const credentialStatusLabel = (status: CredentialStatus): string =>
  ({
    available: "Credential available",
    configured: "Ready",
    missing: "Credential required",
  })[status];

const credentialIsolationStatus = (
  isolation: CredentialIsolation,
): {
  label: string;
  variant: "outline" | "secondary" | "warningLight";
} => {
  if (isolation.status === "qualified") {
    return { label: "Isolated", variant: "secondary" };
  }
  if (isolation.status === "not-required") {
    return { label: "No credential", variant: "secondary" };
  }
  if (isolation.status === "review-required") {
    return { label: "Review required", variant: "warningLight" };
  }
  return { label: "Not configured", variant: "outline" };
};

const modelAvailabilityStatus = (
  availability: ModelCatalog["models"][number]["availability"],
): { label: string; detail: string } => {
  if (availability === "available") {
    return {
      label: "Available",
      detail: "Supported by the current agent runtime",
    };
  }
  if (availability === "experimental") {
    return {
      label: "Experimental",
      detail: "Not yet verified with the current agent runtime",
    };
  }
  return {
    label: "Unavailable",
    detail: "This model does not support the required agent workflow",
  };
};

const supportsManualModelFallback = (error: string | null): boolean =>
  error?.includes("catalog is unavailable") === true ||
  error?.includes("catalog request failed") === true;
