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
} from "react";
import { HeartwoodView, type ViewPress } from "../components/HeartwoodView";
import { ChangeReview, WithdrawnReview } from "./ChangeReview";
import {
  changeTimeoutMilliseconds,
  pendingRevocationNotice,
  readJson,
  refusal,
  sendChange,
  unknownChangeAnswer,
  type Notice,
} from "./consoleApi";
import {
  InvitationCode,
  issuedInvitation,
  useInvitationUnloadWarning,
  type IssuedInvitation,
} from "./InvitationCode";
import {
  decisionTitle,
  kindLabel,
  parseRequests,
  readDecisionReceipt,
  requestView,
  type Decision,
  type WaitingRequest,
} from "./requestViews";
import { steadyRefreshMilliseconds, useRefreshing } from "./useRefreshing";

const denyEffects = [
  "The request is denied, and nothing changes.",
  "The requester sees the decision.",
];

type RequestInvitation = IssuedInvitation & { request: number };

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
  listed,
  csrfToken,
  blocked,
  onDecided,
  onLost,
  onRefused,
  onRetaining,
  onReviewing,
  onSignedOut,
}: {
  request: WaitingRequest;
  listed: boolean;
  csrfToken: string;
  /** Set while the review of another request is open, so one review is open at a time. */
  blocked: boolean;
  onDecided: (message: string, invitation: RequestInvitation | null) => void;
  /**
   * Reports a decision whose answer was lost, and whether it was an invitation approval,
   * whose code is lost with it. The list asks again at once, so an applied request
   * leaves it soon; until then the control service refuses a second decision.
   */
  onLost: (invitation: boolean) => void;
  /** Asks for the list again after a refusal, which may come from a changed request. */
  onRefused: () => void;
  onRetaining: (request: WaitingRequest | null) => void;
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
  const [submittedRequest, setSubmittedRequest] =
    useState<WaitingRequest | null>(null);
  const [frozen, setFrozen] = useState(false);
  const sendingRef = useRef(false);
  const [error, setError] = useState<Notice | null>(null);
  const onPress = useCallback(
    (press: ViewPress) => {
      const decision = decisions.get(press.control_id);
      if (decision === undefined) return;
      sendingRef.current = false;
      setError(null);
      setReviewing(decision);
      onReviewing(request);
    },
    [decisions, onReviewing, request],
  );
  const close = () => {
    if (busy) return;
    sendingRef.current = false;
    setSubmittedRequest(null);
    setFrozen(false);
    onRetaining(null);
    setReviewing(null);
    onReviewing(null);
    setError(null);
    headingRef.current?.focus();
  };
  const confirm = async (decision: Decision) => {
    if (sendingRef.current) return;
    sendingRef.current = true;
    setBusy(true);
    setSubmittedRequest(request);
    onRetaining(request);
    const invitationApproval =
      decision === "approve" && request.kind === "member.invite";
    const attempt = { uncertain: false };
    const lost = () => {
      attempt.uncertain = true;
      if (invitationApproval) {
        // The list keeps the notice, and the review closes so nothing is sent again.
        setSubmittedRequest(null);
        setReviewing(null);
        onRetaining(null);
        onReviewing(null);
        onLost(true);
        return;
      }
      setFrozen(true);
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
        AbortSignal.timeout(changeTimeoutMilliseconds),
      );
      const body = await readJson(response);
      if (response.status === 401) {
        onSignedOut();
        return;
      }
      // The console answers 502 when the control service did not answer in time, and
      // the decision may still have been applied.
      if (unknownChangeAnswer(response.status, body)) {
        lost();
        return;
      }
      if (!response.ok) {
        setError(refusal(response.status, body, "decision"));
        onRefused();
        return;
      }
      const receipt = readDecisionReceipt(body, request, decision);
      if (receipt === null) {
        lost();
        return;
      }
      const invitation =
        invitationApproval ?
          issuedInvitation(
            body,
            `${kindLabel(request.kind)} in ${request.project_id}`,
            typeof request.change.email === "string" ||
              request.change.email_bound === true,
          )
        : null;
      // An approved invitation without a usable code is as lost as a lost answer.
      if (invitationApproval && invitation === null) {
        lost();
        return;
      }
      // The next list leaves the request out, which removes this section; the list
      // shows the outcome and an issued invitation's code.
      setReviewing(null);
      onReviewing(null);
      onDecided(
        (
          receipt.revoked === false &&
            decision === "approve" &&
            request.kind === "member.remove"
        ) ?
          pendingRevocationNotice
        : outcomes[decision],
        invitation === null ? null : (
          { ...invitation, request: request.request }
        ),
      );
    } catch {
      lost();
    } finally {
      if (!attempt.uncertain) {
        sendingRef.current = false;
        setSubmittedRequest(null);
        onRetaining(null);
      }
      setBusy(false);
    }
  };
  // A decision the current list no longer offers cannot be confirmed.
  const reviewed = submittedRequest ?? request;
  const offered = reviewing !== null && reviewed.decisions.includes(reviewing);
  const effects = reviewing === "approve" ? reviewed.effects : denyEffects;
  const reviewKey = JSON.stringify([
    reviewed.request,
    reviewing,
    reviewed.change,
    effects,
  ]);
  return (
    <li className="console-request">
      <section aria-labelledby={headingId} ref={sectionRef}>
        <h3 id={headingId} ref={headingRef} tabIndex={-1}>
          {kindLabel(request.kind)} in {request.project_id}
        </h3>
        {listed && (
          <HeartwoodView
            disabled={busy || reviewing !== null || blocked}
            systemChanges
            view={view}
            onPress={onPress}
          />
        )}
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
            confirmable={!frozen}
            effects={effects}
            error={error}
            key={reviewKey}
            reviewKey={reviewKey}
            reviewed={[
              { label: "Requested change", value: reviewed.change },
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
  children,
  csrfToken,
  onSignedOut,
}: {
  children?: React.ReactNode;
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
  const [issued, setIssued] = useState<RequestInvitation[]>([]);
  const [lost, setLost] = useState<Array<{ request: number; label: string }>>(
    [],
  );
  // The request whose review is open, so a refresh that removes it says so.
  const [reviewed, setReviewed] = useState<WaitingRequest | null>(null);
  const [retained, setRetained] = useState<WaitingRequest | null>(null);
  const listed = useMemo(
    () => (state.kind === "loaded" ? state.data : []),
    [state],
  );
  const retainedIsMissing =
    retained !== null &&
    !listed.some((item) => item.request === retained.request);
  const shown = retainedIsMissing ? [...listed, retained] : listed;
  // A reviewed request that left the list and came back has a new section without a
  // review, so it no longer holds the other sections' controls.
  const goneRef = useRef(false);
  useEffect(() => {
    if (reviewed === null || retained !== null) {
      goneRef.current = false;
      return;
    }
    const present = listed.some((item) => item.request === reviewed.request);
    if (!present) goneRef.current = true;
    else if (goneRef.current) {
      goneRef.current = false;
      setReviewed(null);
    }
  }, [listed, retained, reviewed]);
  useInvitationUnloadWarning(issued.length > 0);
  const label = (request: WaitingRequest) =>
    `${kindLabel(request.kind)} in ${request.project_id}`;
  const decided = (
    request: WaitingRequest,
    message: string,
    invitation: RequestInvitation | null,
  ) => {
    setOutcome(`${label(request)}: ${message}`);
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
                listed={
                  !retainedIsMissing || request.request !== retained.request
                }
                onDecided={(message, invitation) =>
                  decided(request, message, invitation)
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
                onRetaining={setRetained}
                onReviewing={setReviewed}
                onSignedOut={onSignedOut}
              />
            ))}
          </ul>)}
      {children}
    </section>
  );
};
