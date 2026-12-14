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
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import { HeartwoodView, type ViewPress } from "../components/HeartwoodView";
import { ChangeReview, WithdrawnReview } from "./ChangeReview";
import { readJson, refusal, sendChange, type Notice } from "./consoleApi";
import {
  decisionTitle,
  kindLabel,
  parseRequests,
  requestView,
  type Decision,
  type WaitingRequest,
} from "./requestViews";
import { steadyRefreshMilliseconds, useRefreshing } from "./useRefreshing";

/**
 * How long the page waits for a decision's answer: longer than the console's 60-second
 * wait for the control service and shorter than its route's 90 seconds. A decision
 * without an answer by then counts as lost, so a hung connection holds no review.
 */
export const decisionTimeoutMilliseconds = 75000;

const denyEffects = [
  "The request is denied, and nothing changes.",
  "The requester sees the decision.",
];

/** An invitation that an approval issued, whose code this answer alone carries. */
interface IssuedInvitation {
  /** The request whose approval issued it. */
  request: number;
  label: string;
  bound: boolean;
  code: string;
  expiresAt: string;
}

const issuedInvitation = (
  request: WaitingRequest,
  body: unknown,
): IssuedInvitation | null => {
  if (typeof body !== "object" || body === null || !("invitation" in body))
    return null;
  const invitation = body.invitation;
  if (
    typeof invitation === "object" &&
    invitation !== null &&
    "code" in invitation &&
    typeof invitation.code === "string" &&
    "expires_at" in invitation &&
    typeof invitation.expires_at === "string"
  )
    return {
      request: request.request,
      label: `${kindLabel(request.kind)} in ${request.project_id}`,
      bound:
        (typeof request.change.email === "string" &&
          request.change.email !== "") ||
        request.change.email_bound === true,
      code: invitation.code,
      expiresAt: invitation.expires_at,
    };
  return null;
};

/**
 * The code of an invitation that an approval issued. It is shown once, here, and lives
 * only in the list's state until the person closes it; no later decision replaces it.
 */
const InvitationCode = ({
  invitation,
  onClose,
}: {
  invitation: IssuedInvitation;
  onClose: () => void;
}) => {
  const headingId = useId();
  const [copied, setCopied] = useState<boolean | null>(null);
  const focus = useCallback((element: HTMLHeadingElement | null) => {
    element?.focus();
  }, []);
  return (
    <section
      aria-labelledby={headingId}
      className="console-review console-invitation-code"
    >
      <h3 id={headingId} ref={focus} tabIndex={-1}>
        Invitation Code
      </h3>
      <p>
        {invitation.label}: the invitation was issued. Its code is shown only
        now. Give it to the invited person, who redeems it once after signing in
        {invitation.bound ?
          " with the email address the invitation is bound to."
        : "."}
      </p>
      <pre tabIndex={0}>{invitation.code}</pre>
      <p>
        Signing out, leaving or reloading this page removes the code, and the
        console cannot show it again.
      </p>
      <p>
        It can be redeemed until{" "}
        <time dateTime={invitation.expiresAt}>
          {new Date(invitation.expiresAt).toLocaleString(undefined, {
            dateStyle: "medium",
            timeStyle: "short",
          })}
        </time>
        .
      </p>
      <p aria-live="polite">
        {copied === true ?
          "The code was copied."
        : copied === false ?
          "The code could not be copied. Select it and copy it instead."
        : ""}
      </p>
      <div className="console-review-actions">
        <Button
          size="sm"
          variant="outline"
          onClick={() => {
            navigator.clipboard.writeText(invitation.code).then(
              () => setCopied(true),
              () => setCopied(false),
            );
          }}
        >
          Copy code
        </Button>
        <Button size="sm" variant="outline" onClick={onClose}>
          Close
        </Button>
      </div>
    </section>
  );
};

/**
 * An invitation approval whose answer was lost. The invitation may have been issued, so
 * the notice stays until the person closes it, also after the request leaves the list.
 */
const LostInvitation = ({
  label,
  onClose,
}: {
  label: string;
  onClose: () => void;
}) => {
  const focus = useCallback((element: HTMLParagraphElement | null) => {
    element?.focus();
  }, []);
  return (
    <div
      className="console-entry-notice console-entry-notice-warning"
      role="alert"
    >
      <p ref={focus} tabIndex={-1}>
        {label}: the console could not confirm the approval. The invitation may
        have been issued, and its code is not shown again, so the console does
        not send the approval again. An owner of the project or an administrator
        can revoke an open invitation.
      </p>
      <Button size="sm" variant="outline" onClick={onClose}>
        Close
      </Button>
    </div>
  );
};

const outcomes: Record<Decision, string> = {
  approve: "The request was approved and applied.",
  deny: "The request was denied.",
};

const RequestSection = ({
  request,
  csrfToken,
  blocked,
  onDecided,
  onLost,
  onRefused,
  onReviewing,
  onSignedOut,
}: {
  request: WaitingRequest;
  csrfToken: string;
  /** Set while the review of another request is open, so one review is open at a time. */
  blocked: boolean;
  onDecided: (decision: Decision, invitation: IssuedInvitation | null) => void;
  /**
   * Reports a decision whose answer was lost, and whether it was an invitation approval,
   * whose code is lost with it. The list asks again at once, so an applied request
   * leaves it soon; until then the control service refuses a second decision.
   */
  onLost: (invitation: boolean) => void;
  /** Asks for the list again after a refusal, which may come from a changed request. */
  onRefused: () => void;
  /** Names the request while its review is open, so a refresh that removes it says so. */
  onReviewing: (request: WaitingRequest | null) => void;
  onSignedOut: () => void;
}) => {
  const headingId = useId();
  const headingRef = useRef<HTMLHeadingElement>(null);
  const sectionRef = useRef<HTMLElement>(null);
  const { view, decisions } = useMemo(() => requestView(request), [request]);
  const [reviewing, setReviewing] = useState<Decision | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<Notice | null>(null);
  const onPress = useCallback(
    (press: ViewPress) => {
      const decision = decisions.get(press.control_id);
      if (decision === undefined) return;
      setError(null);
      setReviewing(decision);
      onReviewing(request);
    },
    [decisions, onReviewing, request],
  );
  const close = () => {
    setReviewing(null);
    onReviewing(null);
    setError(null);
    headingRef.current?.focus();
  };
  const sendingRef = useRef(false);
  const confirm = async (decision: Decision) => {
    if (sendingRef.current) return;
    sendingRef.current = true;
    setBusy(true);
    const invitationApproval =
      decision === "approve" && request.kind === "member.invite";
    const lost = () => {
      if (invitationApproval) {
        // The list keeps the notice, and the review closes so nothing is sent again.
        setReviewing(null);
        onReviewing(null);
        onLost(true);
        return;
      }
      onLost(false);
      setError({
        tone: "warning",
        text: "The console could not confirm the decision. The list shows its outcome once it is refreshed.",
      });
    };
    try {
      const response = await sendChange(
        `/api/requests/${String(request.request)}/decision`,
        csrfToken,
        { decision },
        AbortSignal.timeout(decisionTimeoutMilliseconds),
      );
      const body = await readJson(response);
      if (response.status === 401) {
        onSignedOut();
        return;
      }
      // The console answers 502 when the control service did not answer in time, and
      // the decision may still have been applied.
      if (body === null || response.status >= 500) {
        lost();
        return;
      }
      if (!response.ok) {
        setError(refusal(response.status, body, "decision"));
        onRefused();
        return;
      }
      const invitation = issuedInvitation(request, body);
      // An approved invitation without a usable code is as lost as a lost answer.
      if (invitationApproval && invitation === null) {
        lost();
        return;
      }
      // The next list leaves the request out, which removes this section; the list
      // shows the outcome and an issued invitation's code.
      setReviewing(null);
      onReviewing(null);
      onDecided(decision, invitation);
    } catch {
      lost();
    } finally {
      sendingRef.current = false;
      setBusy(false);
    }
  };
  // A decision the current list no longer offers cannot be confirmed.
  const offered = reviewing !== null && request.decisions.includes(reviewing);
  return (
    <li className="console-request">
      <section aria-labelledby={headingId} ref={sectionRef}>
        <h3 id={headingId} ref={headingRef} tabIndex={-1}>
          {kindLabel(request.kind)} in {request.project_id}
        </h3>
        <HeartwoodView
          disabled={busy || reviewing !== null || blocked}
          systemChanges
          view={view}
          onPress={onPress}
        />
        {reviewing === null ?
          null
        : !offered ?
          <WithdrawnReview container={sectionRef} onClose={close}>
            {request.stale ?
              "The registry changed since the request was submitted, so it can only be denied."
            : "You no longer decide this request, so it can only be denied."}
          </WithdrawnReview>
        : <ChangeReview
            busy={busy}
            effects={reviewing === "approve" ? request.effects : denyEffects}
            error={error}
            reviewKey={`${String(request.request)}:${reviewing}`}
            reviewed={[
              { label: "Requested change", value: request.change },
              {
                label: `Decision sent for request ${String(request.request)}`,
                value: { decision: reviewing },
              },
            ]}
            title={decisionTitle(reviewing)}
            onCancel={close}
            onConfirm={() => void confirm(reviewing)}
          />
        }
      </section>
    </li>
  );
};

const requestsDelay = () => steadyRefreshMilliseconds;

/**
 * The waiting requests that the signed-in person may decide, from `GET /api/requests`,
 * asked for again every 30 seconds while the tab is visible and after each decision.
 * A request that its requester withdrew, or that was decided or expired, leaves the
 * list with the next answer.
 */
export const ConsoleRequests = ({
  csrfToken,
  onSignedOut,
}: {
  csrfToken: string;
  onSignedOut: () => void;
}) => {
  const { state, failures, refresh } = useRefreshing(
    "/api/requests",
    parseRequests,
    requestsDelay,
    onSignedOut,
  );
  const listRef = useRef<HTMLElement>(null);
  const headingRef = useRef<HTMLHeadingElement>(null);
  const [outcome, setOutcome] = useState<string | null>(null);
  // Issued codes and lost invitation approvals stay until the person closes them.
  const [issued, setIssued] = useState<IssuedInvitation[]>([]);
  const [lost, setLost] = useState<Array<{ request: number; label: string }>>(
    [],
  );
  // The request whose review is open, so a refresh that removes it says so.
  const [reviewed, setReviewed] = useState<WaitingRequest | null>(null);
  const shown = useMemo(
    () => (state.kind === "loaded" ? state.data : []),
    [state],
  );
  // A reviewed request that left the list and came back has a new section without a
  // review, so it no longer holds the other sections' controls.
  const goneRef = useRef(false);
  useEffect(() => {
    if (reviewed === null) {
      goneRef.current = false;
      return;
    }
    const listed = shown.some((item) => item.request === reviewed.request);
    if (!listed) goneRef.current = true;
    else if (goneRef.current) {
      goneRef.current = false;
      setReviewed(null);
    }
  }, [reviewed, shown]);
  // Install the navigation guard before an issued code is painted.
  const showsCode = issued.length > 0;
  useLayoutEffect(() => {
    if (!showsCode) return undefined;
    const ask = (event: BeforeUnloadEvent) => {
      event.preventDefault();
    };
    window.addEventListener("beforeunload", ask);
    return () => window.removeEventListener("beforeunload", ask);
  }, [showsCode]);
  const label = (request: WaitingRequest) =>
    `${kindLabel(request.kind)} in ${request.project_id}`;
  const decided = (
    request: WaitingRequest,
    decision: Decision,
    invitation: IssuedInvitation | null,
  ) => {
    setOutcome(`${label(request)}: ${outcomes[decision]}`);
    // A later decision that arrived settles an earlier lost answer for the request.
    setLost((current) =>
      current.filter((item) => item.request !== request.request),
    );
    if (invitation !== null) setIssued((current) => [...current, invitation]);
    else headingRef.current?.focus();
    refresh();
  };
  return (
    <section
      aria-labelledby="console-requests"
      className="console-requests"
      ref={listRef}
    >
      <h2 id="console-requests" ref={headingRef} tabIndex={-1}>
        Requests
      </h2>
      <p className="console-project-status" role="status">
        {outcome}
      </p>
      {issued.map((invitation) => (
        <InvitationCode
          invitation={invitation}
          key={invitation.request}
          onClose={() => {
            setIssued((current) =>
              current.filter((item) => item.request !== invitation.request),
            );
            headingRef.current?.focus();
          }}
        />
      ))}
      {lost.map((item) => (
        <LostInvitation
          key={item.request}
          label={item.label}
          onClose={() => {
            setLost((current) =>
              current.filter((entry) => entry.request !== item.request),
            );
            headingRef.current?.focus();
          }}
        />
      ))}
      {state.kind === "loading" && (
        <p className="console-entry-text" role="status">
          Loading the requests that wait for your decision.
        </p>
      )}
      {state.kind === "unavailable" && (
        <div
          className="console-entry-notice console-entry-notice-warning"
          role="alert"
        >
          <p>The requests could not be loaded. The console tries again.</p>
          <Button size="sm" variant="outline" onClick={refresh}>
            Try again
          </Button>
        </div>
      )}
      {state.kind === "loaded" && (
        <p className="console-entry-hint console-refresh-status" role="status">
          {failures > 0 &&
            "The list could not be refreshed, and the console tries again."}
        </p>
      )}
      {reviewed !== null &&
        !shown.some((item) => item.request === reviewed.request) && (
          <WithdrawnReview
            container={listRef}
            onClose={() => {
              setReviewed(null);
              headingRef.current?.focus();
            }}
          >
            {label(reviewed)} no longer waits for a decision. It was decided,
            withdrawn by its requester or expired.
          </WithdrawnReview>
        )}
      {state.kind === "loaded" &&
        (shown.length === 0 ?
          <p className="console-entry-text">
            No request waits for your decision.
          </p>
        : <ul className="console-request-list">
            {shown.map((request) => (
              <RequestSection
                csrfToken={csrfToken}
                blocked={
                  reviewed !== null && reviewed.request !== request.request
                }
                key={request.request}
                request={request}
                onDecided={(decision, invitation) =>
                  decided(request, decision, invitation)
                }
                onLost={(invitation) => {
                  // The outcome of an earlier decision no longer describes the list.
                  setOutcome(null);
                  if (invitation)
                    setLost((current) => [
                      ...current.filter(
                        (item) => item.request !== request.request,
                      ),
                      { request: request.request, label: label(request) },
                    ]);
                  refresh();
                }}
                onRefused={refresh}
                onReviewing={setReviewed}
                onSignedOut={onSignedOut}
              />
            ))}
          </ul>)}
    </section>
  );
};
