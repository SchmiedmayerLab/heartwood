/*
 * This source file is part of the Heartwood open-source project
 *
 * SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
 *
 * SPDX-License-Identifier: MIT
 */

import { Button } from "@schmiedmayerlab/grove-design-system/components/Button";
import {
  useCallback,
  useEffect,
  useId,
  useMemo,
  useRef,
  useState,
  type RefObject,
} from "react";
import { useAllowArmed } from "../components/allowArming";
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
import {
  changingStates,
  operationTitle,
  parseProjection,
  projectView,
  sessionAddress,
} from "./projectViews";

/**
 * How often the console asks again: while a session changes on its own, while one has
 * failed, which can recover or crash again, and otherwise. After failed requests it waits
 * twice as long each time, from the changing interval up to the steady one.
 */
export const changingRefreshMilliseconds = 2000;
export const failedRefreshMilliseconds = 10000;
export const steadyRefreshMilliseconds = 30000;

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

/** The wait before the next request after a number of consecutive failed requests. */
export const retryMilliseconds = (failures: number): number =>
  Math.min(
    changingRefreshMilliseconds * 2 ** (failures - 1),
    steadyRefreshMilliseconds,
  );

const outcomes = {
  "session.launch":
    "The launch was accepted. The session opens when its gateway is ready.",
  "session.stop": "The session was stopped.",
  "session.delete": "The session was deleted.",
} as const;

interface Notice {
  tone: "info" | "warning";
  text: string;
  link?: string;
}

type Projects =
  | { kind: "loading" }
  | { kind: "loaded"; projection: PlatformProjection }
  | { kind: "unavailable" };

const readJson = async (response: Response): Promise<unknown> => {
  try {
    return (await response.json()) as unknown;
  } catch {
    return null;
  }
};

const errorText = (body: unknown): string | null =>
  (
    typeof body === "object" &&
    body !== null &&
    "error" in body &&
    typeof body.error === "string"
  ) ?
    body.error
  : null;

const signInUrl = (body: unknown): string | undefined =>
  (
    typeof body === "object" &&
    body !== null &&
    "sign_in_url" in body &&
    typeof body.sign_in_url === "string" &&
    body.sign_in_url.startsWith("/")
  ) ?
    body.sign_in_url
  : undefined;

/**
 * The review of one offered operation: its effects and the exact operation the console
 * sends. It opens where the person pressed, so its confirm control stays inert until the
 * pointer is placed anew, as a session's Allow does.
 */
const OperationReview = ({
  offer,
  busy,
  error,
  onCancel,
  onConfirm,
}: {
  offer: OfferedOperation;
  busy: boolean;
  error: Notice | null;
  onCancel: () => void;
  onConfirm: () => void;
}) => {
  const headingId = useId();
  const operationId = useId();
  const headingRef = useRef<HTMLHeadingElement>(null);
  const kind = offer.operation.kind;
  const reviewKey = `${offer.operation.project}:${kind}`;
  const { armed, isArmed, takesClick } = useAllowArmed(reviewKey, true);
  useEffect(() => {
    headingRef.current?.focus();
  }, [reviewKey]);
  const keepInertUnfocused = (event: { preventDefault: () => void }) => {
    if (!isArmed()) event.preventDefault();
  };
  const title = operationTitle(kind);
  return (
    <section
      aria-busy={busy}
      aria-labelledby={headingId}
      className="console-review"
    >
      <h4 id={headingId} ref={headingRef} tabIndex={-1}>
        {title}
      </h4>
      <ul className="console-review-effects">
        {offer.effects.map((effect) => (
          <li key={effect}>{effect}</li>
        ))}
      </ul>
      <p className="console-review-label" id={operationId}>
        Operation sent to the platform
      </p>
      <pre aria-labelledby={operationId} tabIndex={0}>
        {JSON.stringify(offer.operation, null, 2)}
      </pre>
      {error === null ? null : (
        <p
          className="console-entry-notice console-entry-notice-warning"
          role="alert"
        >
          {error.text}
          {error.link === undefined ? null : (
            <>
              {" "}
              <a href={error.link}>Sign in again</a>
            </>
          )}
        </p>
      )}
      <div className="console-review-actions">
        <p aria-live="polite" className="visually-hidden">
          {armed ? `${title} is available.` : ""}
        </p>
        <Button disabled={busy} size="sm" variant="outline" onClick={onCancel}>
          Cancel
        </Button>
        <Button
          aria-disabled={armed ? undefined : true}
          className={armed ? undefined : "console-confirm-inert"}
          isPending={busy}
          size="sm"
          onClick={(event) => {
            // A click without a pointer, from the keyboard or assistive technology, has
            // no detail.
            if (takesClick(event.detail !== 0)) onConfirm();
            else headingRef.current?.focus();
          }}
          onMouseDown={keepInertUnfocused}
          onPointerDown={keepInertUnfocused}
        >
          {title}
        </Button>
      </div>
    </section>
  );
};

/**
 * The place of a review whose operation a refresh withdrew. When the focus was in the
 * review, or fell to the page with it, the message takes the focus; otherwise it is
 * announced and the focus stays where the person works.
 */
const WithdrawnReview = ({
  project,
  onClose,
}: {
  project: RefObject<HTMLElement | null>;
  onClose: () => void;
}) => {
  const messageRef = useRef<HTMLParagraphElement>(null);
  // Read while the review is still in the page, before this replaces it.
  const [takesFocus] = useState(() => {
    const active = document.activeElement;
    return (
      active === null ||
      active === document.body ||
      project.current?.contains(active) === true
    );
  });
  useEffect(() => {
    if (takesFocus) messageRef.current?.focus();
  }, [takesFocus]);
  return (
    <section className="console-review" role={takesFocus ? undefined : "alert"}>
      <p ref={messageRef} tabIndex={-1}>
        The platform no longer offers this operation for the session.
      </p>
      <Button size="sm" variant="outline" onClick={onClose}>
        Close
      </Button>
    </section>
  );
};

const ProjectSection = ({
  project,
  csrfToken,
  onChanged,
  onSignedOut,
}: {
  project: PlatformProject;
  csrfToken: string;
  onChanged: () => void;
  onSignedOut: () => void;
}) => {
  const headingId = useId();
  const headingRef = useRef<HTMLHeadingElement>(null);
  const sectionRef = useRef<HTMLElement>(null);
  const { view, offers } = useMemo(() => projectView(project), [project]);
  const [reviewing, setReviewing] = useState<OfferedOperation | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<Notice | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const session = project.session;
  // An offer that the current projection no longer makes cannot be confirmed.
  const current =
    reviewing === null ? null : (
      ([...offers.values()].find(
        (offer) => offer.operation.kind === reviewing.operation.kind,
      ) ?? null)
    );
  const onPress = useCallback(
    (press: ViewPress) => {
      const offer = offers.get(press.control_id);
      if (offer === undefined) return;
      setError(null);
      setNotice(null);
      setReviewing(offer);
    },
    [offers],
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
    try {
      const response = await fetch("/api/operations", {
        method: "POST",
        credentials: "same-origin",
        headers: {
          Accept: "application/json",
          "Content-Type": "application/json",
          "X-Heartwood-CSRF": csrfToken,
        },
        body: JSON.stringify(offer.operation),
      });
      const body = await readJson(response);
      if (response.status === 401) {
        onSignedOut();
        return;
      }
      if (!response.ok) {
        const reason = errorText(body) ?? "HTTP " + String(response.status);
        setError({
          tone: "warning",
          text: `The platform refused the operation: ${reason}.`,
          link: signInUrl(body),
        });
        return;
      }
      setReviewing(null);
      setNotice(outcomes[offer.operation.kind]);
      headingRef.current?.focus();
      onChanged();
    } catch {
      setError({
        tone: "warning",
        text: "The console could not be reached. Try again.",
      });
    } finally {
      sendingRef.current = false;
      setBusy(false);
    }
  };
  return (
    <li className="console-project" data-state={session?.state ?? "none"}>
      <section aria-labelledby={headingId} ref={sectionRef}>
        <h3 id={headingId} ref={headingRef} tabIndex={-1}>
          {project.project_id}
        </h3>
        <HeartwoodView
          disabled={busy || reviewing !== null}
          resolveReference={resolveReference}
          systemChanges
          view={view}
          onPress={onPress}
        />
        <p className="console-project-status" role="status">
          {notice}
        </p>
        {reviewing === null ?
          null
        : current === null ?
          <WithdrawnReview project={sectionRef} onClose={close} />
        : <OperationReview
            busy={busy}
            error={error}
            offer={current}
            onCancel={close}
            onConfirm={() => void confirm(current)}
          />
        }
      </section>
    </li>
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
  const [projects, setProjects] = useState<Projects>({ kind: "loading" });
  const [generation, setGeneration] = useState(0);
  const refresh = useCallback(() => setGeneration((value) => value + 1), []);
  // The request whose answer arrived last; each answer, failed or not, schedules the next
  // request, and no timer runs while a request is on its way.
  const [settled, setSettled] = useState(-1);
  // Consecutive failed requests, which lengthen the wait before the next one.
  const [failures, setFailures] = useState(0);
  const [hidden, setHidden] = useState(() => document.hidden);

  // A hidden tab asks nothing, so it keeps no sign-in alive; it asks again when shown.
  useEffect(() => {
    const changed = () => {
      setHidden(document.hidden);
      if (!document.hidden) refresh();
    };
    document.addEventListener("visibilitychange", changed);
    return () => document.removeEventListener("visibilitychange", changed);
  }, [refresh]);

  useEffect(() => {
    const subscription = { active: true };
    const requested = generation;
    void (async () => {
      let next: Projects;
      try {
        const response = await fetch("/api/projects", {
          credentials: "same-origin",
          headers: { Accept: "application/json" },
        });
        if (response.status === 401) {
          if (subscription.active) onSignedOut();
          return;
        }
        const projection =
          response.ok ? parseProjection(await readJson(response)) : null;
        next =
          projection === null ?
            { kind: "unavailable" }
          : { kind: "loaded", projection };
      } catch {
        next = { kind: "unavailable" };
      }
      if (!subscription.active) return;
      setProjects((current) =>
        // A failed refresh keeps the projects shown, and the next one tries again.
        next.kind === "unavailable" && current.kind === "loaded" ?
          current
        : next,
      );
      setFailures((value) => (next.kind === "unavailable" ? value + 1 : 0));
      setSettled(requested);
    })();
    return () => {
      subscription.active = false;
    };
  }, [generation, onSignedOut]);

  const states =
    projects.kind === "loaded" ?
      projects.projection.projects.flatMap((project) =>
        project.session === null ? [] : [project.session.state],
      )
    : [];
  const delay =
    failures > 0 ? retryMilliseconds(failures)
    : states.some((state) => changingStates.has(state)) ?
      changingRefreshMilliseconds
    : states.includes("failed") ? failedRefreshMilliseconds
    : steadyRefreshMilliseconds;
  const waiting = settled === generation;
  useEffect(() => {
    if (!waiting || hidden) return undefined;
    const timer = window.setTimeout(refresh, delay);
    return () => window.clearTimeout(timer);
  }, [delay, hidden, refresh, waiting]);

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
        (projects.projection.projects.length === 0 ?
          <p className="console-entry-text">
            You are not a member of a project. A project owner or a platform
            administrator can add you.
          </p>
        : <ul className="console-project-list">
            {projects.projection.projects.map((project) => (
              <ProjectSection
                csrfToken={csrfToken}
                key={project.project_id}
                project={project}
                onChanged={refresh}
                onSignedOut={onSignedOut}
              />
            ))}
          </ul>)}
    </section>
  );
};
