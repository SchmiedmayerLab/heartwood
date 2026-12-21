/*
 * This source file is part of the Heartwood open-source project
 *
 * SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
 *
 * SPDX-License-Identifier: MIT
 */

import { Button } from "@schmiedmayerlab/grove-design-system/components/Button";
import { useCallback, useId, useMemo, useRef, useState } from "react";
import {
  HeartwoodView,
  type ReferenceTarget,
  type ViewPress,
} from "../components/HeartwoodView";
import type {
  OfferedOperation,
  PlatformProject,
  PlatformProjection,
} from "../platformProjection.generated";
import { ChangeReview, WithdrawnReview } from "./ChangeReview";
import {
  changeTimeoutMilliseconds,
  operationReceiptSchema,
  readJson,
  refusal,
  sendChange,
  unknownChangeAnswer,
  type Notice,
} from "./consoleApi";
import {
  changingStates,
  operationTitle,
  parseProjection,
  projectView,
  sessionAddress,
} from "./projectViews";
import { RedeemInvitation } from "./RedeemInvitation";
import {
  changingRefreshMilliseconds,
  failedRefreshMilliseconds,
  steadyRefreshMilliseconds,
  useRefreshing,
} from "./useRefreshing";

export {
  changingRefreshMilliseconds,
  failedRefreshMilliseconds,
  retryMilliseconds,
  steadyRefreshMilliseconds,
} from "./useRefreshing";

/** The time of a shown list, with its date when it is not from today. */
export const observedAt = (value: string, now = new Date()): string => {
  const observed = new Date(value);
  return observed.toDateString() === now.toDateString() ?
      observed.toLocaleTimeString()
    : observed.toLocaleString(undefined, {
        dateStyle: "medium",
        timeStyle: "short",
      });
};

const outcomes = {
  "session.launch":
    "The launch was accepted. The session opens when its gateway is ready.",
  "session.stop": "The session was stopped.",
  "session.delete": "The session was deleted.",
} as const;

const ProjectSection = ({
  project,
  listed,
  csrfToken,
  onChanged,
  onRetaining,
  onSignedOut,
}: {
  project: PlatformProject;
  listed: boolean;
  csrfToken: string;
  onChanged: () => void;
  onRetaining: (project: PlatformProject, retain: boolean) => void;
  onSignedOut: () => void;
}) => {
  const headingId = useId();
  const headingRef = useRef<HTMLHeadingElement>(null);
  const sectionRef = useRef<HTMLElement>(null);
  const { view, offers } = useMemo(() => projectView(project), [project]);
  const [reviewing, setReviewing] = useState<{
    offer: OfferedOperation;
    sessionId: string | null;
  } | null>(null);
  const [busy, setBusy] = useState(false);
  const [frozen, setFrozen] = useState(false);
  const [error, setError] = useState<Notice | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const session = project.session;
  const sessionId = session?.session_id ?? null;
  // An offer that the current projection no longer makes cannot be confirmed.
  const current =
    busy || frozen ? (reviewing?.offer ?? null)
    : reviewing === null ? null
    : ([...offers.values()].find(
        (offer) => offer.operation.kind === reviewing.offer.operation.kind,
      ) ?? null);
  const reviewKey = JSON.stringify([
    current,
    busy || frozen ? reviewing?.sessionId : sessionId,
  ]);
  const onPress = useCallback(
    (press: ViewPress) => {
      const offer = offers.get(press.control_id);
      if (offer === undefined) return;
      setError(null);
      setNotice(null);
      setReviewing({ offer, sessionId });
    },
    [offers, sessionId],
  );
  const resolveReference = useCallback(
    (target: ReferenceTarget): string | null =>
      (
        session !== null &&
        target.kind === "session" &&
        target.id === session.session_id
      ) ?
        sessionAddress(session)
      : null,
    [session],
  );
  const close = () => {
    if (busy) return;
    sendingRef.current = false;
    onRetaining(project, false);
    setFrozen(false);
    setReviewing(null);
    setError(null);
    headingRef.current?.focus();
  };
  // A second press while the operation is on its way sends nothing.
  const sendingRef = useRef(false);
  const confirm = async (offer: OfferedOperation) => {
    if (sendingRef.current) return;
    sendingRef.current = true;
    setBusy(true);
    setReviewing({ offer, sessionId });
    onRetaining(project, true);
    const attempt = { uncertain: false };
    const lost = () => {
      attempt.uncertain = true;
      setFrozen(true);
      setError({
        tone: "warning",
        text: "The console could not confirm the operation. Check the refreshed session for its result.",
      });
      onChanged();
    };
    try {
      const response = await sendChange(
        "/api/operations",
        csrfToken,
        { operation: offer.operation, proposal_sha256: offer.proposal_sha256 },
        AbortSignal.timeout(changeTimeoutMilliseconds),
      );
      const body = await readJson(response);
      if (response.status === 401) {
        onSignedOut();
        return;
      }
      if (unknownChangeAnswer(response.status, body)) {
        lost();
        return;
      }
      if (!response.ok) {
        setError(refusal(response.status, body, "operation"));
        onChanged();
        return;
      }
      const receipt = operationReceiptSchema.safeParse(body);
      if (
        !receipt.success ||
        receipt.data.proposal_sha256 !== offer.proposal_sha256
      ) {
        lost();
        return;
      }
      setReviewing(null);
      setNotice(outcomes[offer.operation.kind]);
      headingRef.current?.focus();
      onChanged();
    } catch {
      lost();
    } finally {
      if (!attempt.uncertain) {
        sendingRef.current = false;
        onRetaining(project, false);
      }
      setBusy(false);
    }
  };
  return (
    <li className="console-project" data-state={session?.state ?? "none"}>
      <section aria-labelledby={headingId} ref={sectionRef}>
        <h3 id={headingId} ref={headingRef} tabIndex={-1}>
          {project.project_id}
        </h3>
        {listed && (
          <HeartwoodView
            disabled={busy || reviewing !== null}
            resolveReference={resolveReference}
            systemChanges
            view={view}
            onPress={onPress}
          />
        )}
        <p className="console-project-status" role="status">
          {notice}
        </p>
        {reviewing === null ?
          null
        : current === null ?
          <WithdrawnReview container={sectionRef} onClose={close}>
            The platform no longer offers this operation for the session.
          </WithdrawnReview>
        : <ChangeReview
            busy={busy}
            confirmable={!frozen}
            effects={current.effects}
            error={error}
            key={reviewKey}
            reviewKey={reviewKey}
            reviewed={[
              {
                label: "Operation sent to the platform",
                value: current.operation,
              },
            ]}
            title={operationTitle(current.operation.kind)}
            onCancel={close}
            onConfirm={() => void confirm(current)}
          />
        }
      </section>
    </li>
  );
};

type Projects =
  | { kind: "loading" }
  | { kind: "loaded"; projection: PlatformProjection }
  | { kind: "unavailable" };

/** Ask again soon while a session changes on its own or has failed. */
const projectsDelay = (projection: PlatformProjection): number => {
  const states = projection.projects.flatMap((project) =>
    project.session === null ? [] : [project.session.state],
  );
  return (
    states.some((state) => changingStates.has(state)) ?
      changingRefreshMilliseconds
    : states.includes("failed") ? failedRefreshMilliseconds
    : steadyRefreshMilliseconds
  );
};

/**
 * The signed-in person's projects and sessions, from `GET /api/projects`. The list is
 * asked for again every two seconds while a session changes on its own, after each
 * change, and otherwise every 30 seconds.
 */
export const ConsoleProjects = ({
  csrfToken,
  onSignedOut,
}: {
  csrfToken: string;
  onSignedOut: () => void;
}) => {
  const { state, failures, refresh } = useRefreshing(
    "/api/projects",
    parseProjection,
    projectsDelay,
    onSignedOut,
  );
  const projects: Projects =
    state.kind === "loaded" ?
      { kind: "loaded", projection: state.data }
    : state;

  const [retainedProjects, setRetainedProjects] = useState<PlatformProject[]>(
    [],
  );
  const retainProject = (project: PlatformProject, retain: boolean) => {
    setRetainedProjects((current) =>
      retain ?
        [...current, project]
      : current.filter((item) => item.project_id !== project.project_id),
    );
  };
  const listed = projects.kind === "loaded" ? projects.projection.projects : [];
  const listedIds = new Set(listed.map((project) => project.project_id));
  // Keep the same keyed section if a refresh removes a project with an unsettled review.
  const shown = [
    ...listed,
    ...retainedProjects.filter((project) => !listedIds.has(project.project_id)),
  ];

  return (
    <section aria-labelledby="console-projects" className="console-projects">
      <h2 id="console-projects">Projects</h2>
      {projects.kind === "loading" && (
        <p className="console-entry-text" role="status">
          Loading your projects.
        </p>
      )}
      {projects.kind === "unavailable" && (
        <div
          className="console-entry-notice console-entry-notice-warning"
          role="alert"
        >
          <p>Your projects could not be loaded. The console tries again.</p>
          <Button size="sm" variant="outline" onClick={refresh}>
            Try again
          </Button>
        </div>
      )}
      {projects.kind === "loaded" && (
        // The live region stays rendered, so its first message is announced.
        <p className="console-entry-hint console-refresh-status" role="status">
          {failures > 0 && (
            <>
              The list could not be refreshed. It shows the state at{" "}
              <time dateTime={projects.projection.observed_at}>
                {observedAt(projects.projection.observed_at)}
              </time>
              , and the console tries again.
            </>
          )}
        </p>
      )}
      {projects.kind === "loaded" &&
        (shown.length === 0 ?
          <p className="console-entry-text">
            You are not a member of a project. A project owner or a platform
            administrator can add you.
          </p>
        : <ul className="console-project-list">
            {shown.map((project) => (
              <ProjectSection
                csrfToken={csrfToken}
                key={project.project_id}
                project={project}
                listed={listedIds.has(project.project_id)}
                onChanged={refresh}
                onRetaining={retainProject}
                onSignedOut={onSignedOut}
              />
            ))}
          </ul>)}
      <RedeemInvitation
        csrfToken={csrfToken}
        onChanged={refresh}
        onSignedOut={onSignedOut}
      />
    </section>
  );
};
