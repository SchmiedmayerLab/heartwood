/*
 * This source file is part of the Heartwood open-source project
 *
 * SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
 *
 * SPDX-License-Identifier: MIT
 */

/* eslint-disable */
/**
 * Generated from the gateway-owned Pydantic session projection.
 * Run `npm run contracts:generate` after changing a shared request or response.
 */

export type JsonValue =
  | string
  | number
  | boolean
  | null
  | JsonValue[]
  | {
      [k: string]: JsonValue;
    };
export type ProjectionActionDetails =
  | ProjectionTerminalActionDetails
  | ProjectionFileEditorActionDetails
  | ProjectionTaskActionDetails
  | ProjectionOutsideOperationActionDetails
  | ProjectionOutsideResultActionDetails
  | ProjectionOtherActionDetails;
/**
 * Events emitted by a Heartwood session.
 *
 * The stream translates OpenHands conversation events so every surface renders
 * the same turns. ``MODEL_CALL_DECISION_RECORDED`` records route authorization
 * before task submission or a continuation that may call the model;
 * ``POLICY_DECISION_RECORDED`` records that the policy or review mode governing
 * that dispatch changed since the session's previous one.
 * ``ACTION_DISPATCH_STARTED`` is journaled before an approved action set is handed
 * to the backend; without its resolution, the set's outcome is unknown.
 * ``VIEW_PRESENTED`` records a validated interface view that a session shows.
 */
export type EventKind =
  | "command.received"
  | "approval.recorded"
  | "policy.decision.recorded"
  | "model_call.decision.recorded"
  | "user_message.recorded"
  | "agent_message.emitted"
  | "tool_call.proposed"
  | "confirmation.requested"
  | "action_dispatch.started"
  | "confirmation.resolved"
  | "tool.execution.recorded"
  | "agent.lifecycle.updated"
  | "task.plan.updated"
  | "model.usage.updated"
  | "subagent.updated"
  | "session.paused"
  | "session.resumed"
  | "session.closed"
  | "audit.export.recorded"
  | "audit.evidence.recorded"
  | "error.recorded"
  | "worker_attempt.recorded"
  | "external_action.recorded"
  | "external_result.recorded"
  | "workflow.updated"
  | "workflow.execution.recorded"
  | "view.presented";
export type Reference = string;
export type ExperimentPath = string;
export type Digest = string;
export type ExperimentStatus =
  "started" | "interrupted" | "resumed" | "succeeded" | "failed" | "cancelled";
/**
 * Commands accepted by a Heartwood session.
 */
export type CommandKind =
  | "approve"
  | "deny"
  | "chat"
  | "pause"
  | "resume"
  | "replay"
  | "audit.export"
  | "workflow"
  | "control.press";
export type WorkflowIdentifier = string;
export type ReviewCategory = "coding" | "statistical" | "reproducibility";
export type ReviewSeverity = "low" | "medium" | "high" | "critical";
export type ResearchText = string;
export type WorkflowInputValue = string;
export type PythonExecutable = string;
export type ReviewVerification =
  "verified" | "rejected" | "unsupported" | "stale" | "unavailable";
export type Sha256 = string;
export type EvaluationIdentifier = string;
export type ReviewExecutionPlan = ParallelReviewPlan | ParallelReviewTrialPlan;
export type WorkflowText = string;

/**
 * Complete session projection owned by the gateway.
 */
export interface SessionProjection {
  actions: ProjectionActionRecord[];
  activity: ProjectionActivity[];
  availableCommands: ("chat" | "pause" | "resume" | "approve" | "deny")[];
  context: ProjectionModelContext;
  conversation: ProjectionMessage[];
  eventCount: number;
  experiments: ExperimentRun[];
  lastCommandOutcome: ProjectionCommandOutcome | null;
  lifecycle: ProjectionLifecycleState;
  /**
   * Return whether the projected session is paused.
   */
  paused: boolean;
  pendingApproval: ProjectionApprovalGroup | null;
  researcherNotice: ProjectionResearcherNotice | null;
  researcherStatus: ProjectionResearcherStatus;
  reviewExecution: ProjectionReviewExecution | null;
  revision: number;
  schema_version: "heartwood.session-projection.v1";
  sessionEnd: ProjectionSessionEnd | null;
  sessionId: string;
  streamEpoch: string;
  streamRevision: number;
  streamingText: string;
  subagents: ProjectionSubagent[];
  suggestions: ProjectionSuggestion[];
  taskPlan: ProjectionTask[];
  usage: ProjectionUsage | null;
  usageByPurpose: ProjectionUsage[];
  views: ProjectionView[];
  workflow: WorkflowRun | null;
  workflowControls: WorkflowControl[];
  workspaceRevision: number;
}
/**
 * One versioned action record correlated across the OpenHands lifecycle.
 */
export interface ProjectionActionRecord {
  actionId: string | null;
  affectedPaths: ProjectionAffectedPath[];
  arguments: {
    [k: string]: JsonValue;
  };
  automaticRule: string | null;
  decision: ("approved" | "rejected") | null;
  details: ProjectionActionDetails;
  groupId: string | null;
  outcome: ProjectionActionOutcome | null;
  proposedSequence: number;
  risk: "high" | "low" | "medium" | "unknown";
  schema_version: "heartwood.action-record.v1";
  state:
    | "proposed"
    | "awaiting-review"
    | "approved"
    | "rejected"
    | "running"
    | "succeeded"
    | "failed"
    | "outcome-unknown";
  summary: string;
  summarySource: "model" | "gateway";
  toolCallId: string;
  toolName: string;
  updatedSequence: number;
}
/**
 * Project-relative path attributed to a typed mutating action.
 */
export interface ProjectionAffectedPath {
  effect: "created" | "modified" | "deleted" | "unknown";
  path: string;
  provenance: "file-editor-action";
}
/**
 * Typed terminal arguments from one OpenHands action.
 */
export interface ProjectionTerminalActionDetails {
  command: string;
  isInput: boolean;
  kind: "terminal";
  reset: boolean;
  timeout: number | null;
}
/**
 * Typed file-editor arguments from one OpenHands action.
 */
export interface ProjectionFileEditorActionDetails {
  kind: "file-editor";
  operation:
    "view" | "create" | "str_replace" | "insert" | "undo_edit" | "unknown";
  path: string | null;
}
/**
 * Typed sequential-specialist arguments from one OpenHands action.
 */
export interface ProjectionTaskActionDetails {
  capability: ("advisory" | "project-actions") | null;
  description: string | null;
  kind: "task";
  prompt: string | null;
  resume: string | null;
  roleLabel: string | null;
  subagentType: string | null;
}
/**
 * A gateway-issued operation that leaves the sandbox for a deployment service.
 *
 * ``press`` is set when a researcher's control press, not a worker call, proposed it.
 */
export interface ProjectionOutsideOperationActionDetails {
  destination: string;
  expiresAt: string;
  inputs: ProjectionOutsideInput[];
  kind: "outside-operation";
  operation: ProjectionPlatformOperation | null;
  press: ProjectionControlPress | null;
  request: ProjectionOutsideContent;
  serviceId: string;
}
/**
 * One immutable input submitted with an outside operation by reference and digest.
 */
export interface ProjectionOutsideInput {
  reference: string;
  sha256: string;
  sizeBytes: number;
}
/**
 * A platform operation's reviewed description and what the platform reported for it.
 *
 * ``status`` is absent until the gateway sent the operation.
 */
export interface ProjectionPlatformOperation {
  backendOperationRef: string | null;
  diagnostic: string | null;
  estimate: ProjectionOperationEstimate | null;
  kind: "submit" | "cancel";
  observedLimitations: string[];
  operationId: string;
  platformRecordRef: string | null;
  projectContextId: string | null;
  proposal: ProjectionOperationProposal | null;
  status:
    | (
        | "submitted"
        | "queued"
        | "running"
        | "completed"
        | "failed"
        | "cancelled"
        | "denied"
        | "unknown"
      )
    | null;
  targetOperationId: string | null;
  targetSummary: string | null;
}
/**
 * The estimate an operation refers to, as recorded when the operation was proposed.
 */
export interface ProjectionOperationEstimate {
  coverage: ("complete" | "partial" | "unknown") | null;
  elementId: string | null;
  estimateId: string | null;
  expected: string | null;
  limitation: string | null;
  lower: string | null;
  planId: string | null;
  planRevision: number | null;
  state: "current" | "expired" | "missing" | "not-offered";
  unit: string | null;
  upper: string | null;
  validUntil: string | null;
}
/**
 * What the platform reported it would run; platform text, never an instruction.
 */
export interface ProjectionOperationProposal {
  dataScope: string;
  description: string;
  destination: string;
  limitations: string[];
  resourceLimits: ProjectionResourceLimit[];
  runtimeProfile: string | null;
}
/**
 * One hard limit the platform states for an operation; the platform enforces it.
 */
export interface ProjectionResourceLimit {
  maximum: string;
  metric: string;
  unit: string;
}
/**
 * The control a researcher pressed in a view, which opened an outside operation.
 */
export interface ProjectionControlPress {
  actorId: string;
  controlId: string;
  operation: string;
  origin: "system" | "agent" | "service";
  viewEventId: string;
}
/**
 * Exact JSON that leaves the session: its identity and a bounded leading preview.
 *
 * The size and digest describe the canonical UTF-8 JSON bound by the review.
 * The complete content remains in the action record's exact arguments.
 */
export interface ProjectionOutsideContent {
  preview: string;
  sha256: string;
  sizeBytes: number;
  truncated: boolean;
}
/**
 * A gateway-issued release of an outside result to the worker and its model route.
 */
export interface ProjectionOutsideResultActionDetails {
  content: ProjectionOutsideContent;
  expiresAt: string;
  kind: "outside-result";
  modelRoute: {
    [k: string]: JsonValue;
  };
  press: ProjectionOutsideContent | null;
}
/**
 * Typed fallback for an OpenHands tool without a specialized renderer.
 */
export interface ProjectionOtherActionDetails {
  kind: "other";
}
/**
 * Bounded private result of an executed action.
 */
export interface ProjectionActionOutcome {
  exitCode: number;
  result: string | null;
  resultTruncated: boolean;
  summary: string;
}
export interface ProjectionActivity {
  detail: string;
  kind: EventKind;
  label: string;
  sequence: number;
}
export interface ProjectionModelContext {
  modelDecision: string | null;
  modelEndpoint: string | null;
  modelReason: string | null;
}
export interface ProjectionMessage {
  content: string;
  detail: string | null;
  id: string;
  label: string;
  role: "user" | "agent" | "trace";
  sequence: number;
  technicalDetail: string | null;
}
/**
 * One shared projection derived from the scientific execution journal.
 */
export interface ExperimentRun {
  attempt: number;
  definition: ExperimentDefinition;
  evidence: ExperimentEvidence[];
  exit_code: number | null;
  outputs: ExperimentFile[];
  run_id: string;
  schema_version: "heartwood.experiment-run.v1";
  started_at: string;
  status: ExperimentStatus;
  updated_at: string;
}
/**
 * Immutable execution inputs; retries cannot silently change an experiment.
 */
export interface ExperimentDefinition {
  actor_ref: Reference;
  /**
   * @maxItems 256
   */
  code: ExperimentFile[];
  /**
   * @maxItems 256
   */
  code_output_paths: ExperimentPath[];
  entry_point: ExperimentPath | null;
  environment: ExperimentEnvironment;
  git_dirty: boolean | null;
  git_revision: string | null;
  /**
   * @maxItems 256
   */
  inputs: ExperimentFile[];
  invocation_sha256: Digest;
  /**
   * @maxItems 256
   */
  output_paths: ExperimentPath[];
  parameters_sha256: Digest;
  source: "python" | "shell" | "heartwood";
  stage: ExperimentStage | null;
}
/**
 * A declared project file observed at a boundary, without its contents.
 */
export interface ExperimentFile {
  path: ExperimentPath;
  sha256: Digest;
  size_bytes: number;
}
/**
 * Fingerprint of an environment description, not an environment attestation.
 */
export interface ExperimentEnvironment {
  kind: "python" | "container" | "declared";
  sha256: Digest;
  source: "observed" | "declared";
}
/**
 * Association with the owning Heartwood session and research stage.
 */
export interface ExperimentStage {
  correction_id: Reference | null;
  session_id: Reference;
  stage_id: Reference;
  tool_call_id: Reference | null;
  workflow_run_id: Reference;
  workflow_sha256: Digest;
}
/**
 * A link to an existing session event, never a copy of its command or result.
 */
export interface ExperimentEvidence {
  event_id: string;
  event_sha256: Digest;
  kind: Reference;
}
/**
 * Gateway-owned outcome of the most recently accepted command.
 */
export interface ProjectionCommandOutcome {
  commandId: string;
  commandKind: CommandKind;
  errorCode: string | null;
  message: string | null;
  status: "accepted" | "rejected";
}
export interface ProjectionLifecycleState {
  canPause: boolean;
  canResume: boolean;
  canSteer: boolean;
  /**
   * User-visible state of the OpenHands conversation.
   */
  status:
    | "idle"
    | "running"
    | "paused"
    | "waiting-for-confirmation"
    | "finished"
    | "error";
}
/**
 * One decision that applies to every listed OpenHands action.
 */
export interface ProjectionApprovalGroup {
  actions: ProjectionActionRecord[];
  decision: ("approved" | "denied") | null;
  decisionScope: "all";
  groupId: string;
}
/**
 * A non-lifecycle outcome that every interface must present.
 */
export interface ProjectionResearcherNotice {
  code: "request-not-applied" | "worker-replacement-unavailable";
  detail: string;
  label: string;
  noticeId: string;
  tone: "attention" | "danger";
}
/**
 * Stable researcher-facing state derived from the session lifecycle.
 */
export interface ProjectionResearcherStatus {
  code:
    | "ready"
    | "working"
    | "waiting-for-review"
    | "paused"
    | "complete"
    | "denied"
    | "recoverable-failure"
    | "terminal-failure";
  detail: string;
  label: string;
  recoverable: boolean;
  tone: "neutral" | "progress" | "attention" | "success" | "danger";
}
/**
 * One shared description of requested versus admitted advisory concurrency.
 */
export interface ProjectionReviewExecution {
  budget: ExecutionBudget;
  purpose: "qualified-review" | "qualification-trial";
  reviewers: string[];
  status:
    | "preview"
    | "authorized"
    | "admitted"
    | "assessed"
    | "unavailable"
    | "cancelled";
  summary: string;
  workers: number;
}
/**
 * Observed admission limits, not a provider-side spending or preemption cap.
 */
export interface ExecutionBudget {
  maximum_actions: number;
  maximum_model_calls: number;
  maximum_reported_cost_usd: number;
  maximum_seconds: number;
  maximum_tokens: number;
}
/**
 * When the platform stops this gateway, and from when interfaces show a notice.
 */
export interface ProjectionSessionEnd {
  endsAt: string;
  finalNoticeAt: string;
  noticeAt: string;
}
export interface ProjectionSubagent {
  agentName: string;
  invocationId: string;
  nativeExecution: NativeTaskExecution | null;
  parentActionId: string;
  parentSessionId: string;
  resultSummary: string | null;
  reviewProposals: ReviewProposals | null;
  roleLabel: string;
  status: "proposed" | "running" | "completed" | "error" | "rejected";
  statusLabel: string;
  taskId: string | null;
  taskSummary: string | null;
}
/**
 * Observed native task lifetime, not queue time or provider request concurrency.
 */
export interface NativeTaskExecution {
  clock_id: string;
  finished_seconds: number;
  started_seconds: number;
}
/**
 * Structured model output has no authority to select a reviewer or evidence snapshot.
 */
export interface ReviewProposals {
  /**
   * @maxItems 32
   */
  candidates: ReviewCandidate[];
}
/**
 * A model proposal cannot assign itself verification or a final disposition.
 */
export interface ReviewCandidate {
  /**
   * @minItems 1
   * @maxItems 16
   */
  artifact_ids: WorkflowIdentifier[];
  candidate_id: WorkflowIdentifier;
  category: ReviewCategory;
  condition: WorkflowIdentifier;
  severity: ReviewSeverity;
  summary: ResearchText;
}
/**
 * One bounded task suggestion derived from the authoritative session state.
 */
export interface ProjectionSuggestion {
  kind: "task" | "follow-up" | "recovery";
  label: string;
  prompt: string;
  suggestionId:
    | "inspect-project"
    | "plan-project"
    | "continue-plan"
    | "review-changes"
    | "verify-work"
    | "recover-task"
    | "identify-next-step";
}
export interface ProjectionTask {
  status: "todo" | "in-progress" | "done" | "superseded";
  statusLabel: string;
  title: string;
}
export interface ProjectionUsage {
  accumulatedCost: number;
  cacheReadTokens: number;
  cacheWriteTokens: number;
  callCount: number;
  completionTokens: number;
  contextWindow: number | null;
  modelName: string;
  promptTokens: number;
  purposeLabel: string;
  reasoningTokens: number;
  usageId: string;
}
/**
 * One current view of the session, named by the event that recorded it.
 */
export interface ProjectionView {
  eventId: string;
  /**
   * A heartwood.view.v1 view record: its origin and A2UI message.
   */
  record: {
    [k: string]: any;
  };
  sequence: number;
  toolCallId: string;
  viewSha256: string;
}
/**
 * Authoritative stage snapshot stored in the paired session and audit journal.
 */
export interface WorkflowRun {
  binding: WorkflowProjectBinding;
  completed: WorkflowStageEvaluation[];
  /**
   * @maxItems 32
   */
  corrections: ResearchCorrectionRun[];
  created_at: string;
  evaluation: WorkflowStageEvaluation | null;
  parallel_review_plan: ReviewExecutionPlan | null;
  phase: "ready" | "running" | "review" | "blocked" | "completed" | "cancelled";
  research_review: ResearchReviewRun | null;
  revision: number;
  run_id: string;
  stage_id: WorkflowIdentifier;
  stage_started_at: string | null;
  stage_usage_baseline: ExecutionUsage | null;
  started_sequence: number | null;
}
/**
 * Project-relative inputs and output location; never an external workspace root.
 */
export interface WorkflowProjectBinding {
  /**
   * @minItems 1
   * @maxItems 64
   */
  artifacts: ResearchArtifactPath[];
  /**
   * @minItems 1
   * @maxItems 32
   */
  inputs: WorkflowBoundInput[];
  output_directory: string;
  python_executable: PythonExecutable | null;
  workflow_fingerprint: string;
  workflow_id: WorkflowIdentifier;
}
/**
 * A resolved file location for a workflow or a proposed correction output.
 */
export interface ResearchArtifactPath {
  artifact_id: WorkflowIdentifier;
  path: ExperimentPath;
}
/**
 * Private researcher input, bound to the bytes accepted at preparation.
 */
export interface WorkflowBoundInput {
  input_id: WorkflowIdentifier;
  kind: "file" | "text";
  sha256: string;
  value: WorkflowInputValue;
}
/**
 * Content-minimized checks and assessment, not permission to advance a stage.
 */
export interface WorkflowStageEvaluation {
  artifacts: WorkflowValueFingerprint[];
  assessment: WorkflowStageAssessment;
  checks: WorkflowCheckResult[];
}
/**
 * Digest of one bound input or output, without retaining its content.
 */
export interface WorkflowValueFingerprint {
  artifact_id: WorkflowIdentifier;
  sha256: string;
}
/**
 * Evidence eligibility, separate from the researcher's permission to advance.
 */
export interface WorkflowStageAssessment {
  evidence_fingerprint: string;
  evidence_satisfied: boolean;
  reasons: string[];
  researcher_review_required: boolean;
  stage_id: WorkflowIdentifier;
  workflow_fingerprint: string;
}
/**
 * Gateway evaluator result bound to the exact inputs it inspected.
 */
export interface WorkflowCheckResult {
  check_id: WorkflowIdentifier;
  evaluator_id: WorkflowIdentifier;
  inspected: WorkflowValueFingerprint[];
  status: "passed" | "failed" | "not_run";
}
/**
 * Explicit bounded correction consent, using the existing stage's cumulative budget.
 */
export interface ResearchCorrectionRun {
  /**
   * @minItems 1
   * @maxItems 3
   */
  attempts: ResearchCorrectionAttempt[];
  correction_id: Reference;
  maximum_attempts: number;
  review: ResearchReviewRun;
  stage_id: WorkflowIdentifier;
  stop_reason:
    | ("corrected" | "attempt-limit" | "budget" | "unavailable" | "cancelled")
    | null;
}
/**
 * One journaled parent-agent attempt and its independently observed result.
 */
export interface ResearchCorrectionAttempt {
  assessment: ReviewCorrectionAssessment | null;
  attempt_id: Reference;
  plan: ReviewCorrectionPlan;
  started_sequence: number;
  status: "pending" | "assessed" | "unavailable" | "cancelled";
  unavailable_reason:
    | (
        | "no-structured-outcome"
        | "changed-context"
        | "invalid-evidence"
        | "admission-denied"
      )
    | null;
}
/**
 * Independently observed corrected bytes and checks bound to their proposal.
 */
export interface ReviewCorrectionAssessment {
  /**
   * @minItems 1
   * @maxItems 512
   */
  checks: ReviewCorrectionCheck[];
  plan_sha256: Digest;
  snapshot: ReviewSnapshot | null;
}
/**
 * A narrow defect recheck, not execution evidence or scientific acceptance.
 */
export interface ReviewCorrectionCheck {
  finding_id: Digest;
  reason: WorkflowIdentifier;
  status: "not_observed" | "still_observed" | "unavailable" | "stale";
}
/**
 * Exact file context authorized for a review, without its contents.
 */
export interface ReviewSnapshot {
  /**
   * @minItems 1
   * @maxItems 32
   */
  artifacts: ReviewArtifact[];
  schema_version: "heartwood.review-snapshot.v1";
}
/**
 * A named evidence role bound to one observed project file.
 */
export interface ReviewArtifact {
  artifact_id: WorkflowIdentifier;
  file: ExperimentFile;
}
/**
 * Gateway-selected findings and fresh output locations for one correction attempt.
 */
export interface ReviewCorrectionPlan {
  /**
   * @minItems 1
   * @maxItems 512
   */
  finding_ids: Digest[];
  output_directory: string;
  /**
   * @minItems 1
   * @maxItems 32
   */
  outputs: ResearchArtifactPath[];
  review_id: Reference;
  snapshot_sha256: Digest;
}
/**
 * Pre-dispatch evidence and native reviewer results retained by the workflow journal.
 */
export interface ResearchReviewRun {
  assessment: ReviewAssessment | null;
  /**
   * @maxItems 16
   */
  parallel_dispatch: ReviewDispatchAction[];
  parallel_plan: ReviewExecutionPlan | null;
  review_id: Reference;
  /**
   * @minItems 1
   * @maxItems 16
   */
  reviewer_ids: WorkflowIdentifier[];
  snapshot: ReviewSnapshot;
  started_sequence: number;
  status: "pending" | "assessed" | "unavailable" | "cancelled";
  /**
   * @maxItems 16
   */
  submissions: ReviewSubmission[];
  unavailable_reason:
    ("incomplete-review" | "invalid-review" | "no-structured-outcome") | null;
}
/**
 * A deterministic evidence projection, not an approval or a quality benchmark.
 */
export interface ReviewAssessment {
  /**
   * @maxItems 512
   */
  findings: ReviewFinding[];
  schema_version: "heartwood.review-assessment.v1";
  snapshot_sha256: Digest;
}
/**
 * One deduplicated observation; verification never grants action permission.
 */
export interface ReviewFinding {
  category: ReviewCategory;
  condition: WorkflowIdentifier;
  disposition: "open" | "not_actionable";
  evidence: ReviewArtifact[];
  finding_id: Digest;
  reason: WorkflowIdentifier;
  severity: ReviewSeverity;
  /**
   * @minItems 1
   * @maxItems 512
   */
  sources: ReviewSource[];
  verification: ReviewVerification;
  verified_claim: ResearchText | null;
}
/**
 * Retain each advisory claim without confusing it with verified evidence.
 */
export interface ReviewSource {
  candidate: ReviewCandidate;
  review_id: Reference;
  reviewer_id: Reference;
}
/**
 * Native action identity and content digest recorded before advisory dispatch.
 */
export interface ReviewDispatchAction {
  action_fingerprint: Sha256;
  event_id: string;
  reviewer_id: EvaluationIdentifier;
  tool_call_id: string;
}
/**
 * Stable preview identity; the gateway still journals consent and rechecks dispatch.
 */
export interface ParallelReviewPlan {
  case_id: EvaluationIdentifier;
  /**
   * @minItems 6
   */
  evidence: ReviewQualificationEvidence[];
  parallel_configuration_fingerprint: Sha256;
  policy: ParallelReviewPolicy;
  purpose?: "qualified-review";
  scope: ReviewExecutionScope;
  sequential_configuration_fingerprint: Sha256;
  suite_fingerprint: Sha256;
  valid_until: string;
}
/**
 * Bind each retained result's content, not just its mutable filename or identity.
 */
export interface ReviewQualificationEvidence {
  record_fingerprint: Sha256;
  run_id: string;
}
/**
 * A non-regression gate with an explicit latency benefit and consumption allowance.
 */
export interface ParallelReviewPolicy {
  maximum_age_days?: number;
  maximum_cost_ratio?: number;
  maximum_token_ratio?: number;
  maximum_workers?: number;
  minimum_latency_reduction?: number;
  minimum_repeats?: number;
}
/**
 * The exact session work a researcher may authorize, not a standing permission.
 */
export interface ReviewExecutionScope {
  budget: ExecutionBudget;
  project_fingerprint: Sha256;
  /**
   * @minItems 2
   * @maxItems 16
   */
  reviewer_ids: EvaluationIdentifier[];
  revision: number;
  session_id: EvaluationIdentifier;
  snapshot_fingerprint: Sha256;
  stage_id: EvaluationIdentifier;
  workers: number;
  workflow_id: EvaluationIdentifier;
  workflow_run_id: EvaluationIdentifier;
}
/**
 * One experimental benchmark admission, never evidence of a qualified route.
 */
export interface ParallelReviewTrialPlan {
  case_id: EvaluationIdentifier;
  configuration_fingerprint: Sha256;
  purpose?: "qualification-trial";
  reservation_fingerprint: Sha256;
  runtime_fingerprint: Sha256;
  scope: ReviewExecutionScope;
  seed: number;
  suite_fingerprint: Sha256;
  trial_id: string;
  valid_until: string;
}
/**
 * Gateway-associated reviewer output for one immutable review context.
 */
export interface ReviewSubmission {
  /**
   * @maxItems 32
   */
  candidates: ReviewCandidate[];
  review_id: Reference;
  reviewer_id: Reference;
  schema_version: "heartwood.review-submission.v1";
  snapshot_sha256: Digest;
}
/**
 * Observed consumption; unavailable provider measurements remain unknown.
 */
export interface ExecutionUsage {
  elapsed_seconds: number;
  input_tokens?: number | null;
  model_calls?: number | null;
  output_tokens?: number | null;
  proposed_actions?: number | null;
  reported_cost_usd?: number | null;
}
/**
 * A presentation affordance carrying the exact revision-bound command to submit.
 */
export interface WorkflowControl {
  control_id:
    | "run"
    | "evaluate"
    | "accept"
    | "decline"
    | "cancel"
    | "request-review"
    | "correct"
    | "prepare-parallel-review"
    | "request-parallel-review";
  label: WorkflowText;
  request:
    | WorkflowTransition
    | WorkflowReviewRequest
    | WorkflowReview
    | WorkflowCorrectionRequest;
}
/**
 * Apply a transition only to the exact run and revision the researcher saw.
 */
export interface WorkflowTransition {
  action: "run" | "evaluate" | "cancel" | "prepare-parallel-review";
  revision: number;
  run_id: string;
}
/**
 * Request advisory review; parallel work requires the exact journaled preview.
 */
export interface WorkflowReviewRequest {
  action: "request-review";
  parallel_review_fingerprint: string | null;
  revision: number;
  run_id: string;
}
/**
 * Accept or reject checked stage evidence, never the underlying tool actions.
 */
export interface WorkflowReview {
  action: "review";
  approved: boolean;
  evidence_fingerprint: string;
  revision: number;
  run_id: string;
}
/**
 * Authorize bounded parent-agent corrections without approving their tool actions.
 */
export interface WorkflowCorrectionRequest {
  action: "correct";
  maximum_attempts: number;
  revision: number;
  run_id: string;
}
