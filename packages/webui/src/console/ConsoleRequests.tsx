/*
 * This source file is part of the Heartwood open-source project
 *
 * SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
 *
 * SPDX-License-Identifier: MIT
 */

import { Button } from "@schmiedmayerlab/grove-design-system/components/Button";
import { useCallback, useId, useMemo, useRef, useState } from "react";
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

const denyEffects = [
  "The request is denied, and nothing changes.",
  "The requester sees the decision.",
];

/** An invitation that an approval issued, whose code this answer alone carries. */
interface IssuedInvitation {
  code: string;
  expiresAt: string;
}

const issuedInvitation = (body: unknown): IssuedInvitation | null => {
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
    return { code: invitation.code, expiresAt: invitation.expires_at };
  return null;
};

/**
 * The code of an invitation that an approval issued. It is shown once, here, and lives
 * only in this component's state; closing it removes it from the page.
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
        The invitation was issued. Its code is shown only now: give it to the
        invited person, who redeems it once after signing in with the email
        address the invitation is bound to.
      </p>
      <pre tabIndex={0}>{invitation.code}</pre>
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

const outcomes: Record<Decision, string> = {
  approve: "The request was approved and applied.",
  deny: "The request was denied.",
};

const RequestSection = ({
  request,
  csrfToken,
  onDecided,
  onReviewing,
  onSignedOut,
}: {
  request: WaitingRequest;
  csrfToken: string;
  onDecided: (decision: Decision, invitation: IssuedInvitation | null) => void;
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
  // After a lost answer the decision may have been applied, so it is not sent again.
  const [unconfirmed, setUnconfirmed] = useState(false);
  const onPress = useCallback(
    (press: ViewPress) => {
      const decision = decisions.get(press.control_id);
      if (decision === undefined) return;
      setError(null);
      setUnconfirmed(false);
      setReviewing(decision);
      onReviewing(request);
    },
    [decisions, onReviewing, request],
  );
  const close = () => {
    setReviewing(null);
    onReviewing(null);
    setError(null);
    setUnconfirmed(false);
    headingRef.current?.focus();
  };
  const sendingRef = useRef(false);
  const confirm = async (decision: Decision) => {
    if (sendingRef.current) return;
    sendingRef.current = true;
    setBusy(true);
    const lost = () => {
      const invitation =
        decision === "approve" && request.kind === "member.invite";
      setUnconfirmed(invitation);
      setError({
        tone: "warning",
        text:
          invitation ?
            "The console could not confirm the decision. The invitation may have been issued, and its code is not shown again. An owner can revoke it among the project's open invitations."
          : "The console could not confirm the decision. The list shows its outcome once it is refreshed.",
      });
    };
    try {
      const response = await sendChange(
        `/api/requests/${String(request.request)}/decision`,
        csrfToken,
        { decision },
      );
      const body = await readJson(response);
      if (response.status === 401) {
        onSignedOut();
        return;
      }
      if (!response.ok) {
        if (body === null || response.status === 503 || response.status === 504)
          lost();
        else setError(refusal(response.status, body, "decision"));
        return;
      }
      // The next list leaves the request out, which removes this section; the list
      // shows the outcome and an issued invitation's code.
      setReviewing(null);
      onReviewing(null);
      onDecided(decision, issuedInvitation(body));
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
          disabled={busy || reviewing !== null}
          systemChanges
          view={view}
          onPress={onPress}
        />
        {reviewing === null ?
          null
        : !offered ?
          <WithdrawnReview container={sectionRef} onClose={close}>
            The registry changed since the request was submitted, so it can only
            be denied.
          </WithdrawnReview>
        : <ChangeReview
            busy={busy}
            confirmable={!unconfirmed}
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

interface Outcome {
  key: number;
  text: string;
  invitation: IssuedInvitation | null;
}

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
  const [outcome, setOutcome] = useState<Outcome | null>(null);
  // The request whose review is open, so a refresh that removes it says so.
  const [reviewed, setReviewed] = useState<WaitingRequest | null>(null);
  const shown = state.kind === "loaded" ? state.data : [];
  const decided = (
    request: WaitingRequest,
    decision: Decision,
    invitation: IssuedInvitation | null,
  ) => {
    setOutcome({
      key: request.request,
      text: `${kindLabel(request.kind)} in ${request.project_id}: ${outcomes[decision]}`,
      invitation,
    });
    headingRef.current?.focus();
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
        {outcome?.text}
      </p>
      {outcome?.invitation ?
        <InvitationCode
          invitation={outcome.invitation}
          onClose={() => {
            setOutcome(null);
            headingRef.current?.focus();
          }}
        />
      : null}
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
            {kindLabel(reviewed.kind)} in {reviewed.project_id} no longer waits
            for a decision. It was withdrawn, decided by another person or
            expired.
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
                key={request.request}
                request={request}
                onDecided={(decision, invitation) =>
                  decided(request, decision, invitation)
                }
                onReviewing={setReviewed}
                onSignedOut={onSignedOut}
              />
            ))}
          </ul>)}
    </section>
  );
};
