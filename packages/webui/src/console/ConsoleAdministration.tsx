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
import type {
  AdministeredProject,
  PlatformAdministration,
} from "../platformAdministration.generated";
import {
  categoryLabels,
  changeTitles,
  memberRole,
  parseAdministration,
  projectRole,
  type Category,
  type DirectChange,
} from "./administration";
import { ChangeReview, WithdrawnReview } from "./ChangeReview";
import { readJson, refusal, sendChange, type Notice } from "./consoleApi";
import { steadyRefreshMilliseconds, useRefreshing } from "./useRefreshing";

/** Where a review belongs: the project creation, or one project. */
type Target = { kind: "create" } | { kind: "project"; project: string };

interface Review {
  target: Target;
  operation: DirectChange;
  proposal: number;
  /** The platform's effects, or null while the proposal is on its way. */
  effects: string[] | null;
  /** The state of the target when the proposal was asked for. */
  basis: string;
  /** Set when the platform refused the proposal; such a review only closes. */
  refused: boolean;
}

const administrationDelay = () => steadyRefreshMilliseconds;

const basisOf = (
  document: PlatformAdministration | null,
  operation: DirectChange,
): string => {
  const project = document?.projects.find(
    (item) => item.project_id === operation.project,
  );
  return JSON.stringify(project ?? null);
};

const sameOperation = (value: unknown, operation: DirectChange): boolean =>
  typeof value === "object" &&
  value !== null &&
  Object.keys(value).length === Object.keys(operation).length &&
  Object.entries(operation).every(
    ([key, field]) =>
      Object.hasOwn(value, key) && Reflect.get(value, key) === field,
  );

const appliedReceipt = (body: unknown): boolean =>
  typeof body === "object" &&
  body !== null &&
  "outcome" in body &&
  body.outcome === "applied" &&
  "sequence" in body &&
  typeof body.sequence === "number" &&
  Number.isSafeInteger(body.sequence) &&
  body.sequence >= 0;

const outcome = (operation: DirectChange, unit: string): string =>
  operation.kind === "project.create" ?
    `Project ${operation.project} was created.`
  : `The ${operation.category} allocation of ${operation.project} is ${operation.amount} ${unit}.`;

const CreateProject = ({
  disabled,
  onReview,
}: {
  disabled: boolean;
  onReview: (operation: DirectChange) => void;
}) => {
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
      aria-labelledby="console-create-project"
      className="console-change-form"
      onSubmit={(event) => {
        event.preventDefault();
        if (!complete) return;
        onReview({
          kind: "project.create",
          project: values.project.trim(),
          billing_attribution_ref: values.billing.trim(),
          policy_ref: values.policy.trim(),
        });
      }}
    >
      <h3 id="console-create-project">Create a Project</h3>
      <p className="console-entry-hint">
        A project created here has members only after an owner or an
        administrator invites them, and sessions launch in it once its inference
        budget has an allocation.
      </p>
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
        Review creation
      </Button>
    </form>
  );
};

const SetAllocation = ({
  project,
  disabled,
  onReview,
}: {
  project: string;
  disabled: boolean;
  onReview: (operation: DirectChange) => void;
}) => {
  const categoryId = useId();
  const amountId = useId();
  const [category, setCategory] = useState<Category>("inference");
  const [amount, setAmount] = useState("");
  return (
    <form
      aria-label={`Set an allocation of ${project}`}
      className="console-change-form"
      onSubmit={(event) => {
        event.preventDefault();
        if (amount.trim() === "") return;
        onReview({
          kind: "allocation.set",
          project,
          category,
          amount: amount.trim(),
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
        Review allocation
      </Button>
    </form>
  );
};

const ProjectAdministration = ({
  project,
  unit,
  children,
  disabled,
  onReview,
}: {
  project: AdministeredProject;
  unit: string;
  children: React.ReactNode;
  disabled: boolean;
  onReview: (operation: DirectChange) => void;
}) => {
  const headingId = useId();
  return (
    <li className="console-administered">
      <section aria-labelledby={headingId}>
        <h3 id={headingId}>{project.project_id}</h3>
        <p className="console-entry-text">Your role: {projectRole(project)}</p>
        <Table aria-label={`Members of ${project.project_id}`}>
          <TableHeader>
            <TableRow isHoverable={false}>
              <TableHead>Member</TableHead>
              <TableHead>Role</TableHead>
            </TableRow>
          </TableHeader>
          <TableBody>
            {project.members.length === 0 ?
              <TableRow isHoverable={false}>
                <TableCell colSpan={2}>The project has no members.</TableCell>
              </TableRow>
            : project.members.map((member) => (
                <TableRow isHoverable={false} key={member.researcher}>
                  <TableCell className="console-identifier">
                    {member.researcher}
                  </TableCell>
                  <TableCell>{memberRole(member.role)}</TableCell>
                </TableRow>
              ))
            }
          </TableBody>
        </Table>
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
        {project.changes.includes("allocation.set") && (
          <SetAllocation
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

/**
 * The projects the signed-in person may see, with their members and budgets, from
 * `GET /api/administration`. An administrator creates projects and sets allocations here;
 * each change asks the platform for its effects first and is sent unchanged after the
 * person confirms it. Without administration the section only shows.
 */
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
  const document = state.kind === "loaded" ? state.data : null;
  const sectionRef = useRef<HTMLElement>(null);
  const headingRef = useRef<HTMLHeadingElement>(null);
  const [review, setReview] = useState<Review | null>(null);
  const [error, setError] = useState<Notice | null>(null);
  const [sending, setSending] = useState(false);
  const sendingRef = useRef(false);
  const [done, setDone] = useState<string | null>(null);
  // The latest proposal request; an older answer is ignored.
  const proposalRef = useRef(0);
  const currentBasis =
    review === null ? "" : basisOf(document, review.operation);
  const withdrawn =
    review !== null &&
    (review.target.kind === "create" ?
      document?.changes.includes("project.create") !== true
    : !document?.projects.some(
        (project) =>
          project.project_id === review.operation.project &&
          project.changes.includes("allocation.set"),
      ));

  const propose = useCallback(
    async (operation: DirectChange, target: Target, basis: string) => {
      const asked = ++proposalRef.current;
      setError(null);
      setReview({
        target,
        operation,
        proposal: asked,
        effects: null,
        basis,
        refused: false,
      });
      let notice: Notice | null = null;
      let effects: string[] | null = null;
      try {
        const response = await sendChange(
          "/api/operations/proposals",
          csrfToken,
          operation,
        );
        const body = await readJson(response);
        if (response.status === 401) {
          onSignedOut();
          return;
        }
        if (
          response.ok &&
          typeof body === "object" &&
          body !== null &&
          "operation" in body &&
          sameOperation(body.operation, operation) &&
          "effects" in body &&
          Array.isArray(body.effects) &&
          body.effects.length > 0 &&
          body.effects.every((item) => typeof item === "string")
        )
          effects = body.effects;
        else if (response.ok)
          notice = {
            tone: "warning",
            text: "The platform did not return a proposal for this operation.",
          };
        else notice = refusal(response.status, body, "change");
      } catch {
        notice = {
          tone: "warning",
          text: "The console could not be reached. Try again.",
        };
      }
      if (asked !== proposalRef.current) return;
      setError(notice);
      setReview({
        target,
        operation,
        proposal: asked,
        effects: effects ?? [],
        basis,
        refused: effects === null,
      });
    },
    [csrfToken, onSignedOut],
  );

  const reviewFor = (target: Target) => (operation: DirectChange) => {
    setDone(null);
    void propose(operation, target, basisOf(document, operation));
  };

  // A refresh that changes what a review was proposed against asks for its proposal
  // again, so a review shows the effects as of the last refresh.
  useEffect(() => {
    if (review === null || review.refused || sending || withdrawn) return;
    if (currentBasis !== review.basis)
      void propose(review.operation, review.target, currentBasis);
  }, [currentBasis, propose, review, sending, withdrawn]);

  const close = () => {
    proposalRef.current += 1;
    setReview(null);
    setError(null);
    headingRef.current?.focus();
  };

  const confirm = async () => {
    if (
      review?.effects == null ||
      review.refused ||
      review.basis !== currentBasis ||
      withdrawn ||
      sendingRef.current
    )
      return;
    const { operation } = review;
    sendingRef.current = true;
    setSending(true);
    const reportLostAnswer = () => {
      setReview({ ...review, refused: true });
      setError({
        tone: "warning",
        text: "The console could not confirm the change. The list shows its outcome once it is refreshed.",
      });
      refresh();
    };
    try {
      const response = await sendChange(
        "/api/operations",
        csrfToken,
        operation,
      );
      const body = await readJson(response);
      if (response.status === 401) {
        onSignedOut();
        return;
      }
      if (body === null || response.status >= 500) {
        reportLostAnswer();
        return;
      }
      if (!response.ok) {
        setError(refusal(response.status, body, "change"));
        refresh();
        return;
      }
      if (!appliedReceipt(body)) {
        reportLostAnswer();
        return;
      }
      setReview(null);
      setError(null);
      setDone(outcome(operation, document?.unit ?? ""));
      headingRef.current?.focus();
      refresh();
    } catch {
      reportLostAnswer();
    } finally {
      sendingRef.current = false;
      setSending(false);
    }
  };

  const reviewIn = (target: Target) => {
    if (review === null || withdrawn) return null;
    const same =
      review.target.kind === target.kind &&
      (target.kind === "create" ||
        (review.target.kind === "project" &&
          review.target.project === target.project));
    if (!same) return null;
    const waiting =
      review.effects === null ||
      (!review.refused && review.basis !== currentBasis);
    // The settling interval starts with the actual proposal, including after a refresh.
    const reviewKey = `${review.proposal}:${waiting ? "pending" : "received"}`;
    return (
      <ChangeReview
        busy={waiting || sending}
        confirmable={!review.refused}
        effects={
          waiting ?
            ["The console asks the platform what the change does."]
          : (review.effects ?? [])
        }
        error={error}
        key={reviewKey}
        reviewKey={reviewKey}
        reviewed={[
          { label: "Operation sent to the platform", value: review.operation },
        ]}
        title={changeTitles[review.operation.kind]}
        onCancel={close}
        onConfirm={() => void confirm()}
      />
    );
  };

  const busy = review !== null || sending;
  return (
    <section
      aria-labelledby="console-administration"
      className="console-administration"
      ref={sectionRef}
    >
      <h2 id="console-administration" ref={headingRef} tabIndex={-1}>
        Project Administration
      </h2>
      <p className="console-project-status" role="status">
        {done}
      </p>
      {withdrawn && !sending && (
        <WithdrawnReview container={sectionRef} onClose={close}>
          The platform no longer offers this change.
        </WithdrawnReview>
      )}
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
          {!document.administration && (
            <p className="console-entry-text">
              The platform takes projects, members and allocations from its
              configuration, so they are shown here without changes.
            </p>
          )}
          {document.changes.includes("project.create") && (
            <div className="console-administered">
              <CreateProject
                disabled={busy}
                onReview={reviewFor({ kind: "create" })}
              />
              {reviewIn({ kind: "create" })}
            </div>
          )}
          {document.projects.length === 0 ?
            <p className="console-entry-text">
              You see no project here. A project owner or a platform
              administrator can add you.
            </p>
          : <ul className="console-administered-list">
              {document.projects.map((project) => (
                <ProjectAdministration
                  disabled={busy}
                  key={project.project_id}
                  project={project}
                  unit={document.unit}
                  onReview={reviewFor({
                    kind: "project",
                    project: project.project_id,
                  })}
                >
                  {reviewIn({ kind: "project", project: project.project_id })}
                </ProjectAdministration>
              ))}
            </ul>
          }
        </>
      )}
    </section>
  );
};
