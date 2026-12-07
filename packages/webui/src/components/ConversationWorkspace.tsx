/*
 * This source file is part of the Heartwood open-source project
 *
 * SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
 *
 * SPDX-License-Identifier: MIT
 */

import { Badge } from "@schmiedmayerlab/grove-design-system/components/Badge";
import { Button } from "@schmiedmayerlab/grove-design-system/components/Button";
import { Textarea } from "@schmiedmayerlab/grove-design-system/components/Textarea";
import { Tooltip } from "@schmiedmayerlab/grove-design-system/components/Tooltip";
import {
  CircleCheck,
  CirclePause,
  CirclePlay,
  CircleX,
  Clock3,
  ExternalLink,
  ListChecks,
  LoaderCircle,
  MessageSquareText,
  Send,
  Settings,
  TerminalSquare,
} from "lucide-react";
import {
  useCallback,
  useEffect,
  useRef,
  useState,
  type RefObject,
} from "react";
import {
  actionCountLabel,
  actionArgumentsLabel,
  actionHeading,
  actionRiskPresentation,
  actionStateLabel,
  actionToolLabel,
  modelProposedOperation,
  platformOperationLines,
  platformStatusLines,
  retainedApprovalSendable,
  specialistModelFields,
  specialistResultLabel,
  specialistTaskLabel,
  summarySourceLabel,
} from "../actionPresentation";
import type { RequestActivity as RequestActivityState } from "../requestActivity";
import type {
  ActionPresentation,
  ConversationMessage,
  ProjectionActionRecord,
  ProjectionApprovalGroup,
  ProjectionSuggestion,
  SessionProjection,
} from "../types";
import { HeartwoodView, type ViewPress } from "./HeartwoodView";
import {
  displayBoundedSafeText,
  displaySafeText,
  SafeMarkdown,
} from "./SafeMarkdown";

interface ConversationWorkspaceProps {
  conversationEndRef: RefObject<HTMLDivElement | null>;
  actionPresentation: ActionPresentation | null;
  modelConfigured: boolean;
  modelMessage: string;
  projection: SessionProjection | null;
  prompt: string;
  requestActivity: RequestActivityState | null;
  requestStatus: "idle" | "busy" | "error";
  onDecision: (
    decision: "approve" | "deny",
    approval: ProjectionApprovalGroup,
  ) => void;
  /** Resends the exact approval this window recorded, when the gateway still retains it. */
  onRetryApproval: (() => void) | null;
  onOpenSettings: () => void;
  onPauseToggle: () => void;
  /** Sends a press of a control in one of the session's views. */
  onPress: (press: ViewPress) => void;
  onPrompt: (prompt: string) => void;
  onSubmit: () => void;
}

export const ConversationWorkspace = ({
  conversationEndRef,
  actionPresentation,
  modelConfigured,
  modelMessage,
  projection,
  prompt,
  requestActivity,
  requestStatus,
  onDecision,
  onRetryApproval,
  onOpenSettings,
  onPauseToggle,
  onPress,
  onPrompt,
  onSubmit,
}: ConversationWorkspaceProps) => {
  const conversation = projection?.conversation ?? [];
  // A retained approval stays in review: it can be retried or rejected, never approved anew.
  const pendingApproval =
    (
      projection?.pendingApproval?.decision === null ||
      projection?.pendingApproval?.decision === "approved"
    ) ?
      projection.pendingApproval
    : null;
  const paused = projection?.paused ?? false;
  const availableCommands = projection?.availableCommands ?? [];
  const canChat = availableCommands.includes("chat");
  const canPause = availableCommands.includes("pause");
  const canResume = availableCommands.includes("resume");
  const running = projection?.lifecycle.status === "running";
  const completedActions =
    projection?.actions.filter(
      (action) =>
        action.state !== "awaiting-review" && action.state !== "proposed",
    ) ?? [];
  const composerRef = useRef<HTMLTextAreaElement>(null);
  const previousApprovalIdRef = useRef<string | null>(
    pendingApproval?.groupId ?? null,
  );

  useEffect(() => {
    if (pendingApproval !== null) {
      previousApprovalIdRef.current = pendingApproval.groupId;
      return;
    }
    if (
      previousApprovalIdRef.current === null ||
      !modelConfigured ||
      !canChat ||
      requestStatus === "busy"
    )
      return;
    previousApprovalIdRef.current = null;
    composerRef.current?.focus();
  }, [canChat, modelConfigured, pendingApproval, requestStatus]);

  const selectSuggestion = (suggestion: ProjectionSuggestion): void => {
    onPrompt(suggestion.prompt);
    window.requestAnimationFrame(() => composerRef.current?.focus());
  };

  return (
    <section className="conversation-workspace" aria-label="Agent conversation">
      {!modelConfigured ?
        <div className="configuration-banner" role="status">
          <span>{modelMessage}</span>
          <Button size="sm" variant="outline" onClick={onOpenSettings}>
            <Settings size={15} />
            Open settings
          </Button>
        </div>
      : null}

      <div
        aria-label="Conversation transcript"
        className="conversation-list"
        role="log"
        tabIndex={0}
      >
        {conversation.length === 0 && !projection?.streamingText ?
          <EmptyConversation
            disabled={!modelConfigured || !canChat}
            suggestions={projection?.suggestions ?? []}
            onSelect={selectSuggestion}
          />
        : conversation.map((message) => (
            <ConversationItem key={message.id} message={message} />
          ))
        }
        <ActionHistory
          actions={completedActions}
          actionPresentation={actionPresentation}
        />
        {projection !== null && projection.views.length > 0 ?
          <section
            aria-labelledby="session-views-heading"
            className="session-views"
          >
            <h2 id="session-views-heading">Views</h2>
            {projection.views.map((view) => (
              <HeartwoodView
                disabled={requestStatus === "busy" || pendingApproval !== null}
                key={view.eventId}
                view={view}
                onPress={onPress}
              />
            ))}
          </section>
        : null}
        {projection?.streamingText ?
          <StreamingMessage content={projection.streamingText} />
        : null}
        {requestStatus === "busy" && requestActivity !== null ?
          <RequestActivity activity={requestActivity} />
        : null}
        <ResearcherNotice projection={projection} />
        <RuntimeStatus projection={projection} />
        <div ref={conversationEndRef} aria-hidden="true" />
      </div>

      <div className="composer-area">
        {pendingApproval ?
          <ApprovalRequest
            actionPresentation={actionPresentation}
            approval={pendingApproval}
            canApprove={availableCommands.includes("approve")}
            canDeny={availableCommands.includes("deny")}
            busy={requestStatus === "busy"}
            onDecision={onDecision}
            onRetry={onRetryApproval}
            sendable={
              projection === null || retainedApprovalSendable(projection)
            }
          />
        : (
          conversation.length > 0 &&
          projection !== null &&
          projection.suggestions.length > 0 &&
          !running
        ) ?
          <SuggestionActions
            compact
            disabled={!modelConfigured || !canChat}
            suggestions={projection.suggestions}
            onSelect={selectSuggestion}
          />
        : null}
        <div className="composer">
          <Textarea
            aria-label="Task"
            ref={composerRef}
            disabled={
              !modelConfigured ||
              !canChat ||
              pendingApproval !== null ||
              requestStatus === "busy"
            }
            placeholder={
              paused ? "Resume the session to continue"
              : !modelConfigured ?
                "Choose an authorized model to start"
              : running ?
                "Send guidance while Heartwood is working"
              : "Ask Heartwood to work in this project"
            }
            value={prompt}
            onChange={(event) => onPrompt(event.target.value)}
            onKeyDown={(event) => {
              if (event.key === "Enter" && !event.shiftKey) {
                event.preventDefault();
                onSubmit();
              }
            }}
          />
          <div className="composer-actions">
            <Tooltip tooltip={canResume ? "Resume agent" : "Pause agent"}>
              <Button
                aria-label={canResume ? "Resume agent" : "Pause agent"}
                disabled={
                  !modelConfigured ||
                  (!canPause && !canResume) ||
                  requestStatus === "busy"
                }
                size="sm"
                variant="ghost"
                onClick={onPauseToggle}
              >
                {canResume ?
                  <CirclePlay size={18} />
                : <CirclePause size={18} />}
              </Button>
            </Tooltip>
            <Tooltip tooltip={running ? "Send guidance" : "Send task"}>
              <Button
                aria-label={running ? "Send guidance" : "Send task"}
                disabled={
                  !prompt.trim() ||
                  !modelConfigured ||
                  !canChat ||
                  pendingApproval !== null ||
                  requestStatus === "busy"
                }
                isPending={requestStatus === "busy"}
                size="sm"
                onClick={onSubmit}
              >
                <Send size={17} />
              </Button>
            </Tooltip>
          </div>
        </div>
      </div>
    </section>
  );
};

const RequestActivity = ({ activity }: { activity: RequestActivityState }) => {
  const [elapsed, setElapsed] = useState(0);
  useEffect(() => {
    const started = Date.now();
    const timer = window.setInterval(
      () => setElapsed(Math.floor((Date.now() - started) / 1000)),
      1000,
    );
    return () => window.clearInterval(timer);
  }, []);
  const waiting = elapsed >= 10;
  const label = waiting ? activity.waitingLabel : activity.label;
  return (
    <div
      aria-atomic="true"
      aria-label={waiting ? `${label}. ${activity.guidance}` : label}
      aria-live="polite"
      className="request-activity"
      role="status"
    >
      <LoaderCircle
        aria-hidden="true"
        className="request-activity-icon"
        size={17}
      />
      <div>
        <strong>{label}</strong>
        {waiting ?
          <span>{activity.guidance}</span>
        : null}
      </div>
      {waiting ?
        <small aria-hidden="true">{elapsed}s elapsed</small>
      : null}
    </div>
  );
};

const EmptyConversation = ({
  disabled,
  suggestions,
  onSelect,
}: {
  disabled: boolean;
  suggestions: readonly ProjectionSuggestion[];
  onSelect: (suggestion: ProjectionSuggestion) => void;
}) => (
  <div className="conversation-empty">
    <span className="empty-icon" aria-hidden="true">
      <MessageSquareText size={22} />
    </span>
    <h2>Start an analysis</h2>
    <SuggestionActions
      disabled={disabled}
      suggestions={suggestions}
      onSelect={onSelect}
    />
  </div>
);

const SuggestionActions = ({
  compact = false,
  disabled,
  suggestions,
  onSelect,
}: {
  compact?: boolean;
  disabled: boolean;
  suggestions: readonly ProjectionSuggestion[];
  onSelect: (suggestion: ProjectionSuggestion) => void;
}) => {
  if (suggestions.length === 0) return null;
  return (
    <div
      aria-label="Suggested next steps"
      className={compact ? "suggestion-actions compact" : "suggestion-actions"}
    >
      {suggestions.map((suggestion) => (
        <Button
          disabled={disabled}
          key={suggestion.suggestionId}
          size="sm"
          variant="outline"
          onClick={() => onSelect(suggestion)}
        >
          {suggestion.label}
        </Button>
      ))}
    </div>
  );
};

const ConversationItem = ({ message }: { message: ConversationMessage }) => {
  if (message.role === "trace") {
    return (
      <div className="trace-message">
        <TerminalSquare size={15} aria-hidden="true" />
        <div>
          <strong>{displaySafeText(message.content)}</strong>
          {message.detail ?
            <span>{displaySafeText(message.detail)}</span>
          : null}
          {message.technicalDetail ?
            <details className="trace-details">
              <summary>Exact action details</summary>
              <pre tabIndex={0}>{displaySafeText(message.technicalDetail)}</pre>
            </details>
          : null}
        </div>
      </div>
    );
  }
  return (
    <article className={`conversation-message ${message.role}`}>
      <div className="conversation-meta">
        <small>{displaySafeText(message.label)}</small>
        {message.detail ?
          <span>{displaySafeText(message.detail)}</span>
        : null}
      </div>
      {message.role === "agent" ?
        <SafeMarkdown content={message.content} />
      : <p>{displaySafeText(message.content)}</p>}
    </article>
  );
};

const StreamingMessage = ({ content }: { content: string }) => {
  const rendered = displayBoundedSafeText(content);
  return (
    <article
      aria-label="Agent response in progress"
      className="conversation-message agent streaming-message"
    >
      <div className="conversation-meta">
        <small>Agent</small>
        <span>Responding</span>
      </div>
      <p>{rendered.text}</p>
      {rendered.truncated ?
        <span className="markdown-truncated" role="note">
          The in-progress response is too large to display completely.
        </span>
      : null}
      <span aria-hidden="true" className="streaming-cursor" />
    </article>
  );
};

const ResearcherNotice = ({
  projection,
}: {
  projection: SessionProjection | null;
}) => {
  const notice = projection?.researcherNotice;
  if (notice === undefined || notice === null) return null;
  return (
    <section
      aria-label="Request outcome"
      className={`researcher-notice ${notice.tone}`}
      role="alert"
    >
      <CircleX aria-hidden="true" size={16} />
      <div>
        <strong>{displaySafeText(notice.label)}</strong>
        <p>{displaySafeText(notice.detail)}</p>
      </div>
    </section>
  );
};

const ActionHistory = ({
  actions,
  actionPresentation,
}: {
  actions: ProjectionActionRecord[];
  actionPresentation: ActionPresentation | null;
}) => {
  if (actions.length === 0) return null;
  return (
    <section aria-label="Agent actions" className="action-history">
      <h2>
        Agent actions <span>{actions.length}</span>
      </h2>
      <ol>
        {actions.map((action) => {
          const risk = actionRiskPresentation(action.risk, actionPresentation);
          const tool = actionToolLabel(action.toolName, actionPresentation);
          return (
            <li key={action.toolCallId} data-state={action.state}>
              <details
                className="action-row"
                open={action.state === "failed" || undefined}
              >
                <summary>
                  <ActionStateIcon state={action.state} />
                  <strong className="action-row-title">
                    {displaySafeText(actionHeading(action))}
                  </strong>
                  <span className="action-row-tool">{tool}</span>
                  <Badge className={risk.className} variant="outline">
                    {risk.label}
                  </Badge>
                  <Badge className="action-row-state" variant="secondary">
                    {actionStateLabel(action.state, actionPresentation)}
                  </Badge>
                </summary>
                <div className="action-row-details">
                  <div className="approval-action-meta">
                    {action.outcome !== null ?
                      <span>
                        Exit {action.outcome.exitCode} ·{" "}
                        {displaySafeText(action.outcome.summary)}
                      </span>
                    : null}
                    {action.automaticRule !== null ?
                      <span>
                        Allowed automatically · rule{" "}
                        {displaySafeText(action.automaticRule)}
                      </span>
                    : action.groupId !== null ?
                      <span>
                        Complete action set ·{" "}
                        {action.decision ?? "decision pending"}
                      </span>
                    : null}
                  </div>
                  <PlatformLines lines={platformStatusLines(action)} />
                  {action.affectedPaths.length > 0 ?
                    <p>
                      {displaySafeText(
                        action.affectedPaths
                          .map(
                            (path) =>
                              `${path.effect}: ${path.path} (${path.provenance})`,
                          )
                          .join(", "),
                      )}
                    </p>
                  : null}
                  {Object.keys(action.arguments).length > 0 ?
                    <details className="trace-details">
                      <summary>{actionArgumentsLabel(action)}</summary>
                      <pre tabIndex={0}>
                        {displaySafeText(
                          JSON.stringify(action.arguments, null, 2),
                        )}
                      </pre>
                    </details>
                  : null}
                  {action.outcome?.result ?
                    <details className="trace-details">
                      <summary>
                        Action output
                        {action.outcome.resultTruncated ? " (truncated)" : ""}
                      </summary>
                      <pre tabIndex={0}>
                        {displaySafeText(action.outcome.result)}
                      </pre>
                    </details>
                  : null}
                  <ActionTechnicalDetails action={action} />
                </div>
              </details>
            </li>
          );
        })}
      </ol>
    </section>
  );
};

const ActionStateIcon = ({
  state,
}: {
  state: ProjectionActionRecord["state"];
}) =>
  state === "succeeded" ?
    <CircleCheck
      aria-hidden="true"
      className="action-state-success"
      size={17}
    />
  : state === "failed" || state === "rejected" || state === "outcome-unknown" ?
    <CircleX aria-hidden="true" className="action-state-error" size={17} />
  : <Clock3 aria-hidden="true" className="action-state-pending" size={17} />;

const ActionTechnicalDetails = ({
  action,
}: {
  action: ProjectionActionRecord;
}) => {
  const details = [
    `Tool call: ${action.toolCallId}`,
    ...(action.actionId === null ? [] : [`Action: ${action.actionId}`]),
    ...(action.groupId === null ? [] : [`Action set: ${action.groupId}`]),
  ];
  return (
    <details className="trace-details">
      <summary>Technical details</summary>
      <pre tabIndex={0}>{displaySafeText(details.join("\n"))}</pre>
    </details>
  );
};

// Shared wording with the gateway's RETAINED_APPROVAL_NOTICE and retry reasons.
const retainedApprovalNotice =
  "Your approval is recorded but was not sent. Nothing is sent until that same approval is retried, and rejecting the review withdraws it.";
const retainedElsewhereNotice =
  "This approval was made in another window or before Heartwood restarted, so only rejecting the review, or waiting until it expires, ends it here.";
const unsendableApprovalNotice =
  "Your approval is recorded but was not sent. This session cannot continue, so the approval can no longer be sent; rejecting the review withdraws it.";

const outsideReviewCopy = {
  "outside-operation": {
    title: "Outside operation",
    heading: "Review outside operation",
    introduction:
      "Allow sends this request to the service once. Reject sends nothing.",
    effect: "Leaves the sandbox",
    contentLabel: "Request sent to the service",
  },
  "outside-result": {
    title: "Outside result release",
    heading: "Review outside result release",
    introduction:
      "Allow sends this content to the worker and its model once. Reject sends nothing.",
    effect: "Leaves Heartwood for the model route",
    contentLabel: "Content sent to the worker and its model",
  },
} as const;

const pressOrigins = {
  agent: "an agent view",
  service: "a service view",
  system: "a Heartwood view",
} as const;

const outsideCopyFor = (action: ProjectionActionRecord | undefined) =>
  (
    action?.details.kind === "outside-operation" ||
    action?.details.kind === "outside-result"
  ) ?
    outsideReviewCopy[action.details.kind]
  : null;

const OutsideReview = ({ action }: { action: ProjectionActionRecord }) => {
  const details = action.details;
  if (details.kind !== "outside-operation" && details.kind !== "outside-result")
    return null;
  const copy = outsideReviewCopy[details.kind];
  const content =
    details.kind === "outside-operation" ? details.request : details.content;
  return (
    <div className="approval-outside">
      <p className="approval-outside-effect">
        <ExternalLink aria-hidden="true" />
        {copy.effect}
      </p>
      <dl>
        {details.kind === "outside-operation" ?
          <>
            <dt>Service</dt>
            <dd>{displaySafeText(details.serviceId)}</dd>
            <dt>Destination</dt>
            <dd>{displaySafeText(details.destination)}</dd>
            <dt>Operation</dt>
            <dd>{displaySafeText(action.toolName)}</dd>
            {details.press === null ? null : (
              <>
                <dt>Requested from</dt>
                <dd>
                  {displaySafeText(
                    `Control ${details.press.controlId} in ${pressOrigins[details.press.origin]}`,
                  )}
                </dd>
                <dt>Pressed by</dt>
                <dd>{displaySafeText(details.press.actorId)}</dd>
              </>
            )}
            <dt>Inputs</dt>
            <dd>
              {details.inputs.length === 0 ?
                "None"
              : <ul>
                  {details.inputs.map((input) => (
                    <li key={input.reference}>
                      {displaySafeText(input.reference)} ·{" "}
                      {input.sizeBytes.toLocaleString()} bytes · SHA-256{" "}
                      {input.sha256}
                    </li>
                  ))}
                </ul>
              }
            </dd>
          </>
        : <>
            <dt>Model route</dt>
            <dd>
              <pre tabIndex={0} aria-label="Model route">
                {displaySafeText(JSON.stringify(details.modelRoute, null, 2))}
              </pre>
            </dd>
          </>
        }
        <dt>Content size</dt>
        <dd>{content.sizeBytes.toLocaleString()} bytes of canonical JSON</dd>
        <dt>Content SHA-256</dt>
        <dd>{content.sha256}</dd>
        <dt>Review valid until</dt>
        <dd>
          <time dateTime={details.expiresAt}>
            {new Date(details.expiresAt).toLocaleString()}
          </time>
        </dd>
      </dl>
      <p>
        {copy.contentLabel}
        {content.truncated ?
          ` (preview truncated after the first ${content.preview.length.toLocaleString()} characters; open “Complete reviewed proposal” for all of it)`
        : null}
      </p>
      <pre tabIndex={0} aria-label={copy.contentLabel}>
        {displaySafeText(content.preview)}
      </pre>
      <PlatformLines lines={platformOperationLines(action)} />
    </div>
  );
};

/** List a platform operation's description and status; platform text is labelled. */
const PlatformLines = ({ lines }: { lines: string[] }) =>
  lines.length === 0 ?
    null
  : <ul className="platform-operation" aria-label="Platform operation">
      {lines.map((line, index) => (
        // Platform text can repeat, so the position identifies each line.
        // eslint-disable-next-line @eslint-react/no-array-index-key
        <li key={index}>{displaySafeText(line)}</li>
      ))}
    </ul>;

const RuntimeStatus = ({
  projection,
}: {
  projection: SessionProjection | null;
}) => {
  if (
    projection === null ||
    (projection.lifecycle.status === "idle" &&
      projection.researcherStatus.code === "ready" &&
      projection.taskPlan.length === 0 &&
      projection.usage === null &&
      projection.subagents.length === 0)
  ) {
    return null;
  }
  const completedTasks = projection.taskPlan.filter(
    (task) => task.status === "done",
  ).length;
  const totalTokens =
    (projection.usage?.promptTokens ?? 0) +
    (projection.usage?.completionTokens ?? 0);
  const summary = [
    ...(projection.taskPlan.length > 0 ?
      [`Plan: ${completedTasks} of ${projection.taskPlan.length} complete`]
    : []),
    ...(projection.usage ? [`${totalTokens.toLocaleString()} tokens`]
    : projection.usageByPurpose.length > 0 ? ["Model activity"]
    : []),
    ...(projection.subagents.length > 0 ?
      [
        `${projection.subagents.length} ${
          projection.subagents.length === 1 ? "specialist" : "specialists"
        }`,
      ]
    : []),
  ];
  return (
    <section aria-label="Agent status" className="runtime-status" role="status">
      <div className="runtime-status-heading">
        {projection.lifecycle.status === "running" ?
          <LoaderCircle
            aria-hidden="true"
            className="request-activity-icon"
            size={15}
          />
        : <ListChecks aria-hidden="true" size={15} />}
        <strong>{displaySafeText(projection.researcherStatus.label)}</strong>
        <p>{displaySafeText(projection.researcherStatus.detail)}</p>
      </div>
      {summary.length > 0 ?
        <details className="runtime-status-details">
          <summary>{summary.join(" · ")}</summary>
          {projection.taskPlan.length > 0 ?
            <section aria-label="Plan">
              <h3>Plan</h3>
              <ol>
                {projection.taskPlan.map((task, index) => (
                  // OpenHands task projections do not expose a stable task identifier.
                  // eslint-disable-next-line @eslint-react/no-array-index-key
                  <li data-status={task.status} key={`${index}-${task.title}`}>
                    <span>{displaySafeText(task.title)}</span>
                    <small>{displaySafeText(task.statusLabel)}</small>
                  </li>
                ))}
              </ol>
            </section>
          : null}
          {projection.usage !== null || projection.usageByPurpose.length > 0 ?
            <section aria-label="Model activity">
              <h3>Model activity</h3>
              {projection.usage ?
                <p className="runtime-status-metrics">
                  {totalTokens.toLocaleString()} tokens ·{" "}
                  {displaySafeText(projection.usage.modelName)}
                  {projection.usage.contextWindow === null ?
                    ""
                  : ` · ${projection.usage.contextWindow.toLocaleString()} context limit`
                  }
                  {projection.usage.accumulatedCost <= 0 ?
                    ""
                  : ` · $${projection.usage.accumulatedCost.toFixed(2)} reported cost`
                  }
                  {` · ${projection.usage.callCount.toLocaleString()} calls`}
                </p>
              : null}
              {projection.usageByPurpose.length > 0 ?
                <ul>
                  {projection.usageByPurpose.map((usage) => (
                    <li key={usage.usageId}>
                      <span>{displaySafeText(usage.purposeLabel)}</span>
                      <small>
                        {usage.callCount.toLocaleString()} calls ·{" "}
                        {(
                          usage.promptTokens + usage.completionTokens
                        ).toLocaleString()}{" "}
                        tokens
                      </small>
                    </li>
                  ))}
                </ul>
              : null}
            </section>
          : null}
          {projection.subagents.length > 0 ?
            <section aria-label="Specialists" className="runtime-subagents">
              <h3>Specialists</h3>
              <ul>
                {projection.subagents.map((subagent) => (
                  <li key={subagent.invocationId}>
                    <span>
                      {displaySafeText(subagent.roleLabel)} (
                      {displaySafeText(subagent.statusLabel)})
                    </span>
                    {subagent.taskSummary ?
                      <small>
                        {specialistTaskLabel}:{" "}
                        {displaySafeText(subagent.taskSummary)}
                      </small>
                    : null}
                    {subagent.resultSummary ?
                      <small>
                        {specialistResultLabel}:{" "}
                        {displaySafeText(subagent.resultSummary)}
                      </small>
                    : null}
                    {subagent.reviewProposals?.candidates.length ?
                      <details className="trace-details">
                        <summary>Unverified review proposals</summary>
                        <ul>
                          {subagent.reviewProposals.candidates.map(
                            (candidate) => (
                              <li key={candidate.candidate_id}>
                                {displaySafeText(candidate.summary)}
                              </li>
                            ),
                          )}
                        </ul>
                      </details>
                    : null}
                    <details className="trace-details">
                      <summary>Technical details</summary>
                      <pre tabIndex={0}>
                        {displaySafeText(
                          [
                            `Invocation: ${subagent.invocationId}`,
                            `Parent session: ${subagent.parentSessionId}`,
                            `Parent action: ${subagent.parentActionId}`,
                          ].join("\n"),
                        )}
                      </pre>
                    </details>
                  </li>
                ))}
              </ul>
            </section>
          : null}
        </details>
      : null}
    </section>
  );
};

/** How long a review opened by a press keeps Allow inert without any press. */
const pressReviewSettleMilliseconds = 600;
/** How far a mouse travels, in total, to count as placed anew. */
const pressReviewMouseTravel = 8;

/**
 * Whether Allow may be used in a review. A review that a control press opened appears where
 * the researcher just pressed, so Allow stays inert until 600 milliseconds have passed
 * without a press since the review appeared. A pointer click then needs the pointer placed
 * anew: the mouse travelled 8 pixels since its last press, or a touch or pen pointer comes
 * down after that quiet interval. Every press before that restarts the interval, so
 * repeated clicks or taps never approve. A click without a pointer, from the keyboard or
 * assistive technology, approves once the interval passed; a key shows Allow as available,
 * but never arms it for the pointer that is still where the control was.
 */
const useAllowArmed = (
  groupId: string,
  openedByPress: boolean,
): {
  armed: boolean;
  /** Whether a pointer may use Allow now, read at a press before React renders. */
  isArmed: () => boolean;
  /** Whether a click of Allow approves; `fromPointer` is false for a click without one. */
  takesClick: (fromPointer: boolean) => boolean;
} => {
  // The review that shows Allow as available, for the pointer or the keyboard.
  const [availableGroup, setAvailableGroup] = useState<string | null>(null);
  // The review whose Allow a pointer may press, read at the click itself.
  const pointerArmedRef = useRef<string | null>(null);
  const quietSinceRef = useRef<number | null>(null);
  const settled = useCallback(
    (): boolean =>
      quietSinceRef.current !== null &&
      performance.now() - quietSinceRef.current >=
        pressReviewSettleMilliseconds,
    [],
  );
  const armPointer = useCallback((): void => {
    pointerArmedRef.current = groupId;
    setAvailableGroup(groupId);
  }, [groupId]);
  useEffect(() => {
    if (!openedByPress) return undefined;
    quietSinceRef.current = performance.now();
    let placed = false;
    let keyed = false;
    let travel = 0;
    let timer = 0;
    const check = () => {
      if (!settled()) return;
      if (placed) armPointer();
      else if (keyed) setAvailableGroup(groupId);
    };
    const restart = () => {
      window.clearTimeout(timer);
      timer = window.setTimeout(check, pressReviewSettleMilliseconds);
    };
    restart();
    const onPointerMove = (event: PointerEvent) => {
      if (event.pointerType !== "mouse") return;
      // Browsers repeat pointer events without movement when the layout changes.
      travel += Math.abs(event.movementX) + Math.abs(event.movementY);
      if (travel < pressReviewMouseTravel) return;
      placed = true;
      check();
    };
    const onPointerDown = (event: PointerEvent) => {
      if (pointerArmedRef.current === groupId) return;
      // A tap places a touch or pen pointer anew without moving it.
      if (event.pointerType !== "mouse" && settled()) {
        armPointer();
        return;
      }
      quietSinceRef.current = performance.now();
      placed = false;
      travel = 0;
      setAvailableGroup(null);
      restart();
    };
    const onKeyDown = () => {
      keyed = true;
      check();
    };
    window.addEventListener("pointermove", onPointerMove);
    window.addEventListener("pointerdown", onPointerDown, { capture: true });
    window.addEventListener("keydown", onKeyDown);
    return () => {
      window.clearTimeout(timer);
      window.removeEventListener("pointermove", onPointerMove);
      window.removeEventListener("pointerdown", onPointerDown, {
        capture: true,
      });
      window.removeEventListener("keydown", onKeyDown);
    };
  }, [armPointer, groupId, openedByPress, settled]);
  return {
    armed: !openedByPress || availableGroup === groupId,
    isArmed: () => !openedByPress || pointerArmedRef.current === groupId,
    takesClick: (fromPointer) => {
      if (!openedByPress || pointerArmedRef.current === groupId) return true;
      if (fromPointer || !settled()) return false;
      setAvailableGroup(groupId);
      return true;
    },
  };
};

const ApprovalRequest = ({
  actionPresentation,
  approval,
  busy,
  canApprove,
  canDeny,
  onDecision,
  onRetry,
  sendable,
}: {
  actionPresentation: ActionPresentation | null;
  approval: ProjectionApprovalGroup;
  busy: boolean;
  canApprove: boolean;
  canDeny: boolean;
  onDecision: (
    decision: "approve" | "deny",
    approval: ProjectionApprovalGroup,
  ) => void;
  onRetry: (() => void) | null;
  /** Whether a retained approval's retry can still send it. */
  sendable: boolean;
}) => {
  const headingRef = useRef<HTMLHeadingElement>(null);
  useEffect(() => {
    headingRef.current?.focus();
  }, [approval.groupId]);
  const openedByPress = approval.actions.some(
    (action) =>
      action.details.kind === "outside-operation" &&
      action.details.press !== null,
  );
  const {
    armed: allowArmed,
    isArmed: allowIsArmed,
    takesClick: allowTakesClick,
  } = useAllowArmed(approval.groupId, openedByPress);
  // A press of the inert Allow neither focuses it nor leaves focus on it, so a later
  // Space or Enter cannot approve what the pointer could not.
  const keepInertAllowUnfocused = (event: { preventDefault: () => void }) => {
    if (!allowIsArmed()) event.preventDefault();
  };
  const countLabel = actionCountLabel(approval.actions.length);
  const outsideCopy =
    approval.actions.length === 1 ? outsideCopyFor(approval.actions[0]) : null;
  const allowLabel =
    approval.actions.length === 1 ? "Allow Once" : "Allow All Once";
  const rejectLabel = approval.actions.length === 1 ? "Reject" : "Reject All";
  const retained = approval.decision === "approved";
  return (
    <section
      className="approval-request"
      aria-labelledby="action-review-heading"
      aria-busy={busy}
    >
      <div className="approval-copy">
        <div className="approval-introduction">
          <h2 id="action-review-heading" ref={headingRef} tabIndex={-1}>
            {retained ?
              "Approval not sent"
            : (outsideCopy?.heading ?? `Review ${countLabel}`)}
          </h2>
          <p>
            {retained ?
              sendable ?
                retainedApprovalNotice
              : unsendableApprovalNotice
            : (outsideCopy?.introduction ??
              (approval.actions.length === 1 ?
                "Allow runs it once. Reject skips it."
              : "Allow runs all of them once. Reject runs none."))
            }
          </p>
          {retained && sendable && onRetry === null ?
            <p>{retainedElsewhereNotice}</p>
          : null}
        </div>
        <ol className="approval-batch-list" role="list">
          {approval.actions.map((control) => {
            const risk = actionRiskPresentation(
              control.risk,
              actionPresentation,
            );
            const tool = actionToolLabel(control.toolName, actionPresentation);
            const specialist =
              control.details.kind === "task" ? control.details : null;
            const outside = outsideCopyFor(control);
            const operation = modelProposedOperation(control);
            return (
              <li key={control.toolCallId}>
                <div className="approval-action-heading">
                  <strong>
                    {displaySafeText(
                      operation?.label ??
                        outside?.title ??
                        specialist?.roleLabel ??
                        tool,
                    )}
                  </strong>
                  <Badge className={risk.className} variant="outline">
                    {risk.label}
                  </Badge>
                </div>
                {control.summary ?
                  <p>
                    {summarySourceLabel(control)}:{" "}
                    {displaySafeText(control.summary)}
                  </p>
                : null}
                {outside === null ?
                  <div className="approval-action-meta">
                    <span>{tool}</span>
                    {specialist?.capability ?
                      <span>
                        {specialist.capability === "advisory" ?
                          "Advisory review"
                        : "Project actions"}
                      </span>
                    : null}
                  </div>
                : <OutsideReview action={control} />}
                {specialistModelFields(control).map((field) => (
                  <p className="approval-action-objective" key={field.label}>
                    {field.label}: {displaySafeText(field.value)}
                  </p>
                ))}
                {operation !== null ?
                  <code className="approval-action-command">
                    {displaySafeText(operation.value)}
                  </code>
                : null}
                {Object.keys(control.arguments).length > 0 ?
                  <details className="approval-details">
                    <summary>{actionArgumentsLabel(control)}</summary>
                    <pre tabIndex={0} aria-label={`Arguments for ${tool}`}>
                      {displaySafeText(
                        JSON.stringify(control.arguments, null, 2),
                      )}
                    </pre>
                  </details>
                : null}
              </li>
            );
          })}
        </ol>
      </div>
      <div className="approval-actions">
        {openedByPress && !retained ?
          <p aria-live="polite" className="visually-hidden">
            {allowArmed ? `${allowLabel} is available.` : ""}
          </p>
        : null}
        <Button
          aria-label={`${rejectLabel} (${countLabel})`}
          disabled={busy || !canDeny}
          size="sm"
          variant="outline"
          onClick={() => onDecision("deny", approval)}
        >
          {rejectLabel}
        </Button>
        {retained ?
          sendable ?
            <Button
              disabled={busy || onRetry === null}
              size="sm"
              onClick={() => onRetry?.()}
            >
              Retry request
            </Button>
          : null
        : <Button
            aria-disabled={allowArmed ? undefined : true}
            aria-label={`${allowLabel} (${countLabel})`}
            className={allowArmed ? undefined : "approval-allow-inert"}
            disabled={busy || !canApprove}
            size="sm"
            onClick={(event) => {
              // An inert Allow stays hit-testable, so a tap can arm it and then press it.
              // A click without a pointer, from assistive technology, has no detail.
              if (allowTakesClick(event.detail !== 0)) {
                onDecision("approve", approval);
              } else {
                headingRef.current?.focus();
              }
            }}
            onMouseDown={keepInertAllowUnfocused}
            onPointerDown={keepInertAllowUnfocused}
          >
            {allowLabel}
          </Button>
        }
      </div>
    </section>
  );
};
