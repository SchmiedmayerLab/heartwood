/*
 * This source file is part of the Heartwood open-source project
 *
 * SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
 *
 * SPDX-License-Identifier: MIT
 */

import { Button } from "@schmiedmayerlab/grove-design-system/components/Button";
import { Input } from "@schmiedmayerlab/grove-design-system/components/Input";
import { Label } from "@schmiedmayerlab/grove-design-system/components/Label";
import { RadioGroup } from "@schmiedmayerlab/grove-design-system/components/RadioGroup";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@schmiedmayerlab/grove-design-system/components/Table";
import { useCallback, useEffect, useId, useRef, useState } from "react";
import {
  categoryLabels,
  parseAdministration,
  projectRole,
  type AdministeredProject,
  type Category,
  type PlatformAdministration,
} from "./administration";
import {
  actionBody,
  actionPath,
  actionTitle,
  confirmedOutcome,
  projectOf,
  offeredSessionOperation,
  readProposal,
  returnsCode,
  reviewBasis,
  type Draft,
  type ReviewedProposal,
} from "./administrationActions";
import { ChangeReview, WithdrawnReview } from "./ChangeReview";
import {
  changeTimeoutMilliseconds,
  readJson,
  refusal,
  sendChange,
  unknownChangeAnswer,
  type Notice,
} from "./consoleApi";
import { ConsoleRequests } from "./ConsoleRequests";
import {
  InvitationCode,
  issuedInvitation,
  useInvitationUnloadWarning,
  type IssuedInvitation,
} from "./InvitationCode";
import {
  InviteMember,
  mayManageMembers,
  MemberList,
  ProjectInvitations,
} from "./ProjectMembers";
import {
  kindLabel,
  ownRequestEffects,
  parseOwnRequests,
  requestOrigin,
  requestTime,
} from "./requestViews";
import { steadyRefreshMilliseconds, useRefreshing } from "./useRefreshing";

type Target = "create" | "withdraw" | `project:${string}`;

interface Review {
  target: Target;
  draft: Draft;
  operationId: string | null;
  proposal: number;
  result: ReviewedProposal | null;
  basis: string;
  refused: boolean;
}

const administrationDelay = () => steadyRefreshMilliseconds;

const CreateProject = ({
  mode,
  disabled,
  onReview,
}: {
  mode: "direct" | "request";
  disabled: boolean;
  onReview: (draft: Draft) => void;
}) => {
  const headingId = useId();
  const identifierId = useId();
  const billingId = useId();
  const policyId = useId();
  const [values, setValues] = useState({
    project: "",
    billing: "",
    policy: "",
  });
  const complete =
    values.project.trim() !== "" &&
    values.billing.trim() !== "" &&
    values.policy.trim() !== "";
  return (
    <form
      aria-labelledby={headingId}
      className="console-change-form"
      onSubmit={(event) => {
        event.preventDefault();
        if (!complete || disabled) return;
        onReview({
          mode,
          change: {
            kind: mode === "direct" ? "project.create" : "project.request",
            project: values.project.trim(),
            billing_attribution_ref: values.billing.trim(),
            policy_ref: values.policy.trim(),
          },
        });
      }}
    >
      <h3 id={headingId}>
        {mode === "direct" ? "Create a Project" : "Request a New Project"}
      </h3>
      {mode === "direct" && (
        <p className="console-entry-hint">
          A project created here has members only after an owner or an
          administrator invites them, and sessions launch in it once its
          inference budget has an allocation.
        </p>
      )}
      <div className="console-change-fields">
        <div className="console-change-field">
          <Label htmlFor={identifierId}>Project identifier</Label>
          <Input
            autoComplete="off"
            id={identifierId}
            value={values.project}
            onChange={(event) =>
              setValues((current) => ({
                ...current,
                project: event.target.value,
              }))
            }
          />
        </div>
        <div className="console-change-field">
          <Label htmlFor={billingId}>Billing attribution</Label>
          <Input
            autoComplete="off"
            id={billingId}
            value={values.billing}
            onChange={(event) =>
              setValues((current) => ({
                ...current,
                billing: event.target.value,
              }))
            }
          />
        </div>
        <div className="console-change-field">
          <Label htmlFor={policyId}>Policy</Label>
          <Input
            autoComplete="off"
            id={policyId}
            value={values.policy}
            onChange={(event) =>
              setValues((current) => ({
                ...current,
                policy: event.target.value,
              }))
            }
          />
        </div>
      </div>
      <Button
        disabled={disabled || !complete}
        size="sm"
        type="submit"
        variant="outline"
      >
        {mode === "direct" ? "Review creation" : "Review project request"}
      </Button>
    </form>
  );
};

const SetAllocation = ({
  mode,
  project,
  disabled,
  onReview,
}: {
  mode: "direct" | "request";
  project: string;
  disabled: boolean;
  onReview: (draft: Draft) => void;
}) => {
  const categoryId = useId();
  const amountId = useId();
  const [category, setCategory] = useState<Category>("inference");
  const [amount, setAmount] = useState("");
  return (
    <form
      aria-label={`${mode === "direct" ? "Set" : "Request"} an allocation of ${project}`}
      className="console-change-form"
      onSubmit={(event) => {
        event.preventDefault();
        if (amount.trim() === "" || disabled) return;
        onReview({
          mode,
          change: {
            kind: mode === "direct" ? "allocation.set" : "allocation.request",
            project,
            category,
            amount: amount.trim(),
          },
        });
      }}
    >
      <div className="console-change-fields">
        <div className="console-change-field">
          <span className="console-change-label" id={categoryId}>
            Budget
          </span>
          <RadioGroup
            aria-labelledby={categoryId}
            options={(["inference", "compute"] as const).map((value) => ({
              label: categoryLabels[value],
              value,
            }))}
            value={category}
            onChange={(chosen) => setCategory(chosen)}
          />
        </div>
        <div className="console-change-field">
          <Label htmlFor={amountId}>Allocated amount</Label>
          <Input
            autoComplete="off"
            id={amountId}
            inputMode="decimal"
            value={amount}
            onChange={(event) => setAmount(event.target.value)}
          />
        </div>
      </div>
      <Button
        disabled={disabled || amount.trim() === ""}
        size="sm"
        type="submit"
        variant="outline"
      >
        {mode === "direct" ? "Review allocation" : "Review allocation request"}
      </Button>
    </form>
  );
};

const ProjectAdministration = ({
  document,
  project,
  unit,
  children,
  disabled,
  onReview,
}: {
  document: PlatformAdministration;
  project: AdministeredProject;
  unit: string;
  children: React.ReactNode;
  disabled: boolean;
  onReview: (draft: Draft) => void;
}) => {
  const headingId = useId();
  return (
    <li className="console-administered">
      <section aria-labelledby={headingId}>
        <h3 id={headingId}>{project.project_id}</h3>
        <p className="console-entry-text">Your role: {projectRole(project)}</p>
        <MemberList
          document={document}
          project={project}
          disabled={disabled}
          onReview={onReview}
        />
        <ProjectInvitations
          document={document}
          project={project}
          disabled={disabled}
          onReview={onReview}
        />
        {mayManageMembers(document, project) &&
          project.changes.includes("member.invite") && (
            <InviteMember
              mode="direct"
              project={project.project_id}
              disabled={disabled}
              onReview={onReview}
            />
          )}
        {document.administration &&
          project.request_kinds.some(
            (item) => item.kind === "member.invite",
          ) && (
            <InviteMember
              mode="request"
              project={project.project_id}
              disabled={disabled}
              onReview={onReview}
            />
          )}
        <Table aria-label={`Budgets of ${project.project_id} in ${unit}`}>
          <TableHeader>
            <TableRow isHoverable={false}>
              <TableHead>Budget</TableHead>
              <TableHead className="view-number">Allocated</TableHead>
              <TableHead className="view-number">Reserved</TableHead>
              <TableHead className="view-number">Spent</TableHead>
              <TableHead className="view-number">Available</TableHead>
            </TableRow>
          </TableHeader>
          <TableBody>
            {project.budgets.length === 0 ?
              <TableRow isHoverable={false}>
                <TableCell colSpan={5}>No budget has an allocation.</TableCell>
              </TableRow>
            : project.budgets.map((budget) => (
                <TableRow isHoverable={false} key={budget.category}>
                  <TableCell>{categoryLabels[budget.category]}</TableCell>
                  <TableCell className="view-number">
                    {budget.allocated}
                  </TableCell>
                  <TableCell className="view-number">
                    {budget.reserved}
                  </TableCell>
                  <TableCell className="view-number">{budget.spent}</TableCell>
                  <TableCell className="view-number">
                    {budget.available}
                  </TableCell>
                </TableRow>
              ))
            }
          </TableBody>
        </Table>
        <p className="console-entry-hint">Amounts are in {unit}.</p>
        {document.administration &&
          project.changes.includes("allocation.set") && (
            <SetAllocation
              mode="direct"
              disabled={disabled}
              project={project.project_id}
              onReview={onReview}
            />
          )}
        {document.administration &&
          project.request_kinds.some(
            (item) => item.kind === "allocation.request",
          ) && (
            <SetAllocation
              mode="request"
              disabled={disabled}
              project={project.project_id}
              onReview={onReview}
            />
          )}
        {children}
      </section>
    </li>
  );
};

/** The administration document and the console reviews it offers. */
export const ConsoleAdministration = ({
  csrfToken,
  onSignedOut,
}: {
  csrfToken: string;
  onSignedOut: () => void;
}) => {
  const { state, failures, refresh } = useRefreshing(
    "/api/administration",
    parseAdministration,
    administrationDelay,
    onSignedOut,
  );
  const own = useRefreshing(
    "/api/requests?own=true",
    parseOwnRequests,
    administrationDelay,
    onSignedOut,
  );
  const document = state.kind === "loaded" ? state.data : null;
  const ownRequests = own.state.kind === "loaded" ? own.state.data : [];
  const sectionRef = useRef<HTMLElement>(null);
  const headingRef = useRef<HTMLHeadingElement>(null);
  const ownSectionRef = useRef<HTMLElement>(null);
  const ownHeadingRef = useRef<HTMLHeadingElement>(null);
  const [review, setReview] = useState<Review | null>(null);
  const [error, setError] = useState<Notice | null>(null);
  const [sending, setSending] = useState(false);
  const sendingRef = useRef(false);
  const [done, setDone] = useState<{ target: Target; text: string } | null>(
    null,
  );
  const [invitation, setInvitation] = useState<IssuedInvitation | null>(null);
  useInvitationUnloadWarning(invitation !== null);
  const proposalRef = useRef(0);
  const currentBasis =
    review === null ? null : reviewBasis(document, ownRequests, review.draft);
  const withdrawn =
    review !== null && !review.refused && !sending && currentBasis === null;

  const propose = useCallback(
    async (
      draft: Draft,
      target: Target,
      basis: string,
      operationId: string | null,
      reason: Notice | null = null,
    ) => {
      const asked = ++proposalRef.current;
      const next = {
        draft,
        target,
        basis,
        proposal: asked,
        operationId,
        refused: false,
      };
      setError(reason);
      if (draft.mode === "session" || draft.mode === "withdraw") {
        const effects =
          draft.mode === "session" ?
            draft.offer.effects
          : [
              `Withdraw request ${draft.request.request} for ${draft.request.project_id}, submitted ${requestTime(draft.request.submitted_at)}, if it is still waiting.`,
              `Requested change: ${kindLabel(draft.request.kind)}.`,
              ...ownRequestEffects(draft.request).map(
                (effect) => `If approved: ${effect}`,
              ),
            ];
        setReview({
          ...next,
          result: {
            effects,
            proposalSha256:
              draft.mode === "session" ? draft.offer.proposal_sha256 : null,
            validUntil: null,
          },
        });
        return;
      }
      setReview({ ...next, result: null });
      let notice = reason;
      let result: ReviewedProposal | null = null;
      try {
        const response = await sendChange(
          `${actionPath(draft)}/proposals`,
          csrfToken,
          draft.mode === "request" ? { change: draft.change } : draft.change,
          AbortSignal.timeout(changeTimeoutMilliseconds),
        );
        const body = await readJson(response);
        if (response.status === 401) {
          onSignedOut();
          return;
        }
        if (response.ok) {
          result = readProposal(body, draft);
          if (result === null)
            notice = {
              tone: "warning",
              text: "The platform did not return a proposal for this operation.",
            };
        } else notice = refusal(response.status, body, "change");
      } catch {
        notice = {
          tone: "warning",
          text: "The console could not be reached. Try again.",
        };
      }
      if (asked !== proposalRef.current) return;
      setError(notice);
      setReview({ ...next, result, refused: result === null });
    },
    [csrfToken, onSignedOut],
  );

  const reviewFor = (target: Target) => (draft: Draft) => {
    if (sendingRef.current || invitation !== null) return;
    const basis = reviewBasis(document, ownRequests, draft);
    if (basis === null) return;
    setDone(null);
    const operationId =
      draft.mode === "request" || draft.mode === "withdraw" ?
        crypto.randomUUID()
      : null;
    void propose(draft, target, basis, operationId);
  };

  // The review is armed only against the current document and the latest effects.
  useEffect(() => {
    if (review === null || review.refused || sending || currentBasis === null)
      return;
    if (currentBasis === review.basis) return;
    const { draft, target, operationId } = review;
    if (draft.mode === "session") {
      const offer = offeredSessionOperation(document, draft.offer);
      if (offer !== null)
        void propose(
          { mode: "session", offer },
          target,
          currentBasis,
          operationId,
        );
    } else void propose(draft, target, currentBasis, operationId);
  }, [currentBasis, document, propose, review, sending]);

  const focusHeading = (target: Target) => {
    (target === "withdraw" ? ownHeadingRef : headingRef).current?.focus();
  };

  const close = () => {
    proposalRef.current += 1;
    sendingRef.current = false;
    setReview(null);
    setError(null);
    if (review !== null) focusHeading(review.target);
  };

  const refreshChange = (draft: Draft) => {
    if (draft.mode === "request" || draft.mode === "withdraw") own.refresh();
    else refresh();
  };

  const confirm = async () => {
    if (
      review?.result == null ||
      review.refused ||
      review.basis !== currentBasis ||
      sendingRef.current
    )
      return;
    const { draft, operationId, target, result } = review;
    if (result.validUntil !== null && result.validUntil <= Date.now()) {
      void propose(draft, target, currentBasis, crypto.randomUUID(), {
        tone: "warning",
        text: "The proposal expired. Review the updated proposal before submitting.",
      });
      return;
    }
    sendingRef.current = true;
    setSending(true);
    const attempt = { uncertain: false };
    const reportLostAnswer = () => {
      attempt.uncertain = true;
      setReview({ ...review, refused: true });
      setError({
        tone: "warning",
        text:
          returnsCode(draft) ?
            "The invitation may have changed. Check Open Invitations for the result. The code is only shown in the original response."
          : draft.mode === "request" || draft.mode === "withdraw" ?
            "The console could not confirm the request change. Check your waiting requests for the result."
          : "The console could not confirm the change. The list shows its outcome once it is refreshed.",
      });
      refreshChange(draft);
    };
    try {
      const response = await sendChange(
        actionPath(draft),
        csrfToken,
        actionBody(draft, operationId, result.proposalSha256),
        AbortSignal.timeout(changeTimeoutMilliseconds),
      );
      const body = await readJson(response);
      if (response.status === 401) {
        onSignedOut();
        return;
      }
      if (unknownChangeAnswer(response.status, body)) {
        reportLostAnswer();
        return;
      }
      if (!response.ok) {
        if (draft.mode === "request" && response.status === 409) {
          refresh();
          own.refresh();
          void propose(draft, target, currentBasis, crypto.randomUUID(), {
            tone: "warning",
            text: "The platform refused this submission. Review the updated proposal before submitting.",
          });
          return;
        }
        setError(refusal(response.status, body, "change"));
        setReview({ ...review, refused: true });
        refreshChange(draft);
        return;
      }
      const outcome = confirmedOutcome(
        draft,
        operationId,
        body,
        document?.unit ?? "",
        result.proposalSha256,
      );
      const code =
        returnsCode(draft) ?
          issuedInvitation(
            body,
            `Invitation in ${projectOf(draft)}`,
            true,
            (
              draft.mode === "direct" &&
                draft.change.kind === "invitation.replace"
            ) ?
              draft.change.invitation
            : undefined,
          )
        : null;
      if (outcome === null || (returnsCode(draft) && code === null)) {
        reportLostAnswer();
        return;
      }
      setReview(null);
      setError(null);
      setDone({ target, text: outcome });
      if (code !== null) setInvitation(code);
      else focusHeading(target);
      refreshChange(draft);
    } catch {
      reportLostAnswer();
    } finally {
      if (!attempt.uncertain) sendingRef.current = false;
      setSending(false);
    }
  };

  const reviewIn = (target: Target) => {
    if (review === null || withdrawn || review.target !== target) return null;
    const waiting =
      (review.result === null && !review.refused) ||
      (!review.refused && !sending && review.basis !== currentBasis);
    const reviewKey = `${review.proposal}:${waiting ? "pending" : "received"}`;
    return (
      <ChangeReview
        busy={waiting || sending}
        confirmable={!review.refused}
        effects={
          waiting ?
            ["The console asks the platform what the change does."]
          : (review.result?.effects ?? [])
        }
        error={error}
        key={reviewKey}
        reviewKey={reviewKey}
        reviewed={
          review.result === null ?
            []
          : [
              {
                label: "Operation sent to the platform",
                value: actionBody(
                  review.draft,
                  review.operationId,
                  review.result.proposalSha256,
                ),
              },
            ]
        }
        title={actionTitle(review.draft)}
        onCancel={close}
        onConfirm={() => void confirm()}
      />
    );
  };

  const busy = review !== null || invitation !== null;
  const listed = ownRequests.filter(
    (item) => item.requester === document?.researcher,
  );
  const createOffered =
    document?.administration && document.changes.includes("project.create");
  const newProjectOffered =
    document?.administration &&
    document.request_kinds.some((item) => item.kind === "project.request");
  const reviewedProjectGone =
    review?.target.startsWith("project:") &&
    !document?.projects.some(
      (project) => `project:${project.project_id}` === review.target,
    );
  return (
    <>
      <ConsoleRequests csrfToken={csrfToken} onSignedOut={onSignedOut}>
        <section
          aria-labelledby="console-own-requests"
          className="console-own-requests"
          ref={ownSectionRef}
        >
          <h3 id="console-own-requests" ref={ownHeadingRef} tabIndex={-1}>
            Your Waiting Requests
          </h3>
          <p className="console-project-status" role="status">
            {done?.target === "withdraw" ? done.text : null}
          </p>
          {withdrawn && review.target === "withdraw" && (
            <WithdrawnReview container={ownSectionRef} onClose={close}>
              This request is no longer available to withdraw.
            </WithdrawnReview>
          )}
          {reviewIn("withdraw")}
          {own.state.kind === "loading" && (
            <p role="status">Loading your waiting requests.</p>
          )}
          {own.state.kind === "unavailable" && (
            <div
              className="console-entry-notice console-entry-notice-warning"
              role="alert"
            >
              <p>
                Your waiting requests could not be loaded. The console tries
                again.
              </p>
              <Button size="sm" variant="outline" onClick={own.refresh}>
                Try again
              </Button>
            </div>
          )}
          {own.state.kind === "loaded" && document !== null && (
            <>
              <p
                className="console-entry-hint console-refresh-status"
                role="status"
              >
                {own.failures > 0 &&
                  "Your waiting requests could not be refreshed. The console tries again."}
              </p>
              {listed.length === 0 ?
                <p>You have no waiting requests.</p>
              : <ul>
                  {listed.map((request) => (
                    <li key={request.operation_id}>
                      <p>
                        <strong>
                          {kindLabel(request.kind)} in {request.project_id}
                        </strong>
                      </p>
                      <p>
                        Request {request.request}, submitted{" "}
                        <time dateTime={request.submitted_at}>
                          {requestTime(request.submitted_at)}
                        </time>
                      </p>
                      {ownRequestEffects(request).map((effect) => (
                        <p key={effect}>{effect}</p>
                      ))}
                      {request.stale && (
                        <p>
                          The registry changed after you submitted this request.
                        </p>
                      )}
                      <p>
                        From {requestOrigin(request)}. Decided by{" "}
                        {request.deciding_role === "owner" ?
                          "a project owner"
                        : "an administrator"}
                        .
                      </p>
                      {document.administration && (
                        <Button
                          aria-label={`Review withdrawal of request ${request.request}`}
                          disabled={busy}
                          size="sm"
                          variant="outline"
                          onClick={() =>
                            reviewFor("withdraw")({ mode: "withdraw", request })
                          }
                        >
                          Review withdrawal
                        </Button>
                      )}
                    </li>
                  ))}
                </ul>
              }
            </>
          )}
        </section>
      </ConsoleRequests>
      <section
        aria-labelledby="console-administration"
        className="console-administration"
        ref={sectionRef}
      >
        <h2 id="console-administration" ref={headingRef} tabIndex={-1}>
          Project Administration
        </h2>
        <p className="console-project-status" role="status">
          {done?.target !== "withdraw" ? done?.text : null}
        </p>
        {invitation !== null && (
          <InvitationCode
            invitation={invitation}
            onClose={() => {
              setInvitation(null);
              focusHeading("create");
            }}
          />
        )}
        {withdrawn && review.target !== "withdraw" && (
          <WithdrawnReview container={sectionRef} onClose={close}>
            The platform no longer offers this change.
          </WithdrawnReview>
        )}
        {reviewedProjectGone && review !== null && reviewIn(review.target)}
        {state.kind === "loading" && (
          <p className="console-entry-text" role="status">
            Loading the projects you may see.
          </p>
        )}
        {state.kind === "unavailable" && (
          <div
            className="console-entry-notice console-entry-notice-warning"
            role="alert"
          >
            <p>The projects could not be loaded. The console tries again.</p>
            <Button size="sm" variant="outline" onClick={refresh}>
              Try again
            </Button>
          </div>
        )}
        {document !== null && (
          <>
            <p
              className="console-entry-hint console-refresh-status"
              role="status"
            >
              {failures > 0 &&
                "The list could not be refreshed, and the console tries again."}
            </p>
            <p className="console-identifier">
              Your researcher identifier is{" "}
              <strong>{document.researcher}</strong>.
            </p>
            {!document.administration && (
              <p className="console-entry-text">
                The platform takes projects, members and allocations from its
                configuration, so they are shown here without changes.
              </p>
            )}
            <div className="console-administered">
              {createOffered && (
                <CreateProject
                  disabled={busy}
                  mode="direct"
                  onReview={reviewFor("create")}
                />
              )}
              {newProjectOffered && (
                <CreateProject
                  disabled={busy}
                  mode="request"
                  onReview={reviewFor("create")}
                />
              )}
              {reviewIn("create")}
            </div>
            {document.projects.length === 0 ?
              <p className="console-entry-text">
                You see no project here. A project owner or a platform
                administrator can add you.
              </p>
            : <ul className="console-administered-list">
                {document.projects.map((project) => {
                  const target = `project:${project.project_id}` as const;
                  return (
                    <ProjectAdministration
                      disabled={busy}
                      document={document}
                      key={project.project_id}
                      project={project}
                      unit={document.unit}
                      onReview={reviewFor(target)}
                    >
                      {reviewIn(target)}
                    </ProjectAdministration>
                  );
                })}
              </ul>
            }
          </>
        )}
      </section>
    </>
  );
};
