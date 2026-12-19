/*
 * This source file is part of the Heartwood open-source project
 *
 * SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
 *
 * SPDX-License-Identifier: MIT
 */

import { Button } from "@schmiedmayerlab/grove-design-system/components/Button";
import { useCallback, useEffect, useRef, useState } from "react";
import { HeartwoodMark } from "../components/HeartwoodMark";
import {
  beginAutomaticSignIn,
  recordSignIn,
  recordSignOut,
} from "./automaticSignIn";
import { ConsoleAdministration } from "./ConsoleAdministration";
import { ConsoleProjects } from "./ConsoleProjects";

export const signInPath = "/oauth/sign-in";
export const freshSignInPath = "/oauth/sign-in?fresh=1";

interface Notice {
  tone: "info" | "warning";
  text: string;
  link?: string;
}

type ConsoleState =
  | { kind: "loading" }
  | { kind: "redirecting" }
  | { kind: "signed-out"; notice: Notice | null }
  | {
      kind: "signed-in";
      name: string | null;
      csrfToken: string;
      notice?: Notice;
    }
  | { kind: "unavailable" };

// A failed sign-in, and an automatic sign-in of this tab that came back without a
// session, after which the page waits.
const failedNotice: Notice = {
  tone: "warning",
  text: "The sign-in did not complete. Sign in again to continue.",
};

const callbackNotices: Record<string, Notice> = {
  failed: failedNotice,
  unavailable: {
    tone: "warning",
    text: "The identity provider could not be reached. Try to sign in again later.",
  },
};

/**
 * Read the outcome that the sign-in callback adds to the address. A page with an
 * outcome never starts a sign-in by itself, so a failed one cannot repeat.
 */
const readCallbackOutcome = (): {
  returned: boolean;
  notice: Notice | null;
} => {
  const parameters = new URLSearchParams(window.location.search);
  const outcome = parameters.get("sign-in");
  if (outcome === null) return { returned: false, notice: null };
  return { returned: true, notice: callbackNotices[outcome] ?? null };
};

const isRecord = (value: unknown): value is Record<string, unknown> =>
  typeof value === "object" && value !== null;

const readJson = async (
  response: Response,
): Promise<Record<string, unknown>> => {
  try {
    const body: unknown = await response.json();
    return isRecord(body) ? body : {};
  } catch {
    return {};
  }
};

/** What the console reports about the installation without a sign-in. */
interface Deployment {
  commit: string | null;
  preview: boolean;
  // Whether Keycloak delegates sign-in to an institution's identity provider.
  identityProvider: boolean | null;
}

/** Ask once for the installation's commit and whether it is a development preview. */
const useDeployment = (): Deployment | null => {
  const [deployment, setDeployment] = useState<Deployment | null>(null);
  useEffect(() => {
    const subscription = { active: true };
    void (async () => {
      try {
        const response = await fetch("/api/deployment", {
          headers: { Accept: "application/json" },
        });
        const body = await readJson(response);
        if (subscription.active && response.ok)
          setDeployment({
            commit:
              (
                typeof body.commit === "string" &&
                /^[0-9a-f]{40}$/.test(body.commit)
              ) ?
                body.commit
              : null,
            preview: body.preview === true,
            identityProvider:
              typeof body.identity_provider === "boolean" ?
                body.identity_provider
              : null,
          });
      } catch {
        // Without an answer the page shows nothing about the installation.
      }
    })();
    return () => {
      subscription.active = false;
    };
  }, []);
  return deployment;
};

export const ConsoleEntry = () => {
  const deployment = useDeployment();
  const [state, setState] = useState<ConsoleState>({ kind: "loading" });
  const [signingOut, setSigningOut] = useState(false);
  // After a sign-out, focus moves to the heading of the page's new state.
  const signedOutHeadingRef = useRef<HTMLHeadingElement>(null);
  const providerRedirectRef = useRef<string | null>(null);
  const [signedOutBySignOut, setSignedOutBySignOut] = useState(false);

  useEffect(() => {
    if (signedOutBySignOut && state.kind === "signed-out") {
      signedOutHeadingRef.current?.focus();
      const redirect = providerRedirectRef.current;
      providerRedirectRef.current = null;
      // The signed-in content and its invitation codes have unmounted at this point.
      if (redirect !== null) window.location.assign(redirect);
    }
  }, [signedOutBySignOut, state.kind]);

  // A page restored from the back-forward cache, such as after Back from the sign-in,
  // checks the session again instead of showing its state from before.
  useEffect(() => {
    const restored = (event: PageTransitionEvent) => {
      if (event.persisted) window.location.reload();
    };
    window.addEventListener("pageshow", restored);
    return () => window.removeEventListener("pageshow", restored);
  }, []);

  useEffect(() => {
    // The address keeps the outcome until the page acts on it, so an effect that runs
    // again, as in React's strict mode, reads the same outcome.
    const callback = readCallbackOutcome();
    const subscription = { active: true };
    void (async () => {
      let next: ConsoleState;
      try {
        const response = await fetch("/api/session", {
          credentials: "same-origin",
          headers: { Accept: "application/json" },
        });
        const body = await readJson(response);
        if (response.ok && typeof body.csrf_token === "string") {
          recordSignIn();
          next = {
            kind: "signed-in",
            name: typeof body.name === "string" ? body.name : null,
            csrfToken: body.csrf_token,
          };
        } else if (response.status === 401 && callback.returned) {
          next = { kind: "signed-out", notice: callback.notice };
        } else if (response.status === 401) {
          next = { kind: "redirecting" };
        } else {
          next = { kind: "unavailable" };
        }
      } catch {
        next = { kind: "unavailable" };
      }
      // Only the effect that is still current records an attempt and acts.
      if (!subscription.active) return;
      if (callback.returned) window.history.replaceState(null, "", "/");
      if (next.kind === "redirecting") {
        const automatic = beginAutomaticSignIn();
        if (automatic !== "started")
          next = {
            kind: "signed-out",
            notice: automatic === "repeated" ? failedNotice : null,
          };
      }
      setState(next);
      if (next.kind === "redirecting") window.location.assign(signInPath);
    })();
    return () => {
      subscription.active = false;
    };
  }, []);

  // The console refused the session at a later call, for example after a restart.
  const sessionEnded = useCallback(() => {
    setState((current) =>
      current.kind === "signed-in" ?
        {
          kind: "signed-out",
          notice: {
            tone: "warning",
            text: "Your console session ended. Sign in again to continue.",
          },
        }
      : current,
    );
  }, []);

  const signOut = useCallback(async (csrfToken: string) => {
    setSigningOut(true);
    // Recorded before the request, so a sign-out whose answer is lost does not lead to
    // an automatic sign-in at the next visit; the next session forgets it.
    recordSignOut();
    try {
      const response = await fetch("/api/sign-out", {
        method: "POST",
        credentials: "same-origin",
        headers: {
          Accept: "application/json",
          "Content-Type": "application/json",
          "X-Heartwood-CSRF": csrfToken,
        },
        body: "{}",
      });
      const body = await readJson(response);
      const endSession =
        typeof body.end_session_url === "string" ? body.end_session_url : null;
      if (body.signed_out === true) {
        setSignedOutBySignOut(true);
        setState({
          kind: "signed-out",
          notice: {
            tone: "info",
            text: "You signed out of the console and of your session gateways.",
          },
        });
      } else if (
        body.signed_out === false &&
        (response.ok || response.status === 503)
      ) {
        const redirect = response.ok ? endSession : null;
        providerRedirectRef.current = redirect;
        setSignedOutBySignOut(true);
        setState({
          kind: "signed-out",
          notice: {
            tone: redirect === null ? "warning" : "info",
            text:
              redirect === null ?
                "You signed out of the console, but the identity provider session could not be ended. Your session gateways stay signed in until it ends."
              : "You signed out of the console. Finish signing out at the identity provider.",
            link: endSession ?? undefined,
          },
        });
      } else {
        // The console refused the sign-out, so the session is still live.
        recordSignIn();
        setState((current) =>
          current.kind === "signed-in" ?
            {
              ...current,
              notice: {
                tone: "warning",
                text: "The sign-out did not complete. Reload the page and sign out again.",
              },
            }
          : current,
        );
      }
    } catch {
      setState({ kind: "unavailable" });
    } finally {
      setSigningOut(false);
    }
  }, []);

  return (
    <main className="console-entry">
      <header className="console-entry-header">
        <HeartwoodMark size={28} />
        <h1>Heartwood Console</h1>
      </header>
      {deployment?.preview === true && (
        <p className="console-entry-notice" role="note">
          Development preview. This installation holds synthetic and open data
          only and is updated without notice.
          {deployment.commit !== null && (
            <>
              {" "}
              It runs commit{" "}
              <code title={deployment.commit}>
                {deployment.commit.slice(0, 12)}
              </code>
              .
            </>
          )}
        </p>
      )}
      {state.kind === "loading" && (
        <p className="console-entry-text" role="status">
          Checking your sign-in.
        </p>
      )}
      {state.kind === "redirecting" && (
        <p className="console-entry-text" role="status">
          Opening the sign-in. If it does not open,{" "}
          <a href={signInPath}>sign in</a>.
        </p>
      )}
      {state.kind === "unavailable" && (
        <section className="console-entry-section" role="alert">
          <h2>The Console Is Unavailable</h2>
          <p className="console-entry-text">
            The console could not check your sign-in. Reload the page to try
            again.
          </p>
        </section>
      )}
      {state.kind === "signed-out" && (
        <section className="console-entry-section" aria-labelledby="signed-out">
          <h2 id="signed-out" ref={signedOutHeadingRef} tabIndex={-1}>
            Not Signed In
          </h2>
          {state.notice !== null && (
            <p
              className={`console-entry-notice console-entry-notice-${state.notice.tone}`}
              role={state.notice.tone === "warning" ? "alert" : "status"}
            >
              {state.notice.text}
              {state.notice.link !== undefined && (
                <>
                  {" "}
                  <a href={state.notice.link}>
                    End the identity provider session
                  </a>
                </>
              )}
            </p>
          )}
          <p className="console-entry-text">
            {deployment?.identityProvider === true ?
              "Sign in with your institution's account."
            : deployment?.identityProvider === false ?
              "Sign in with your platform account."
            : "Sign in to continue."}
          </p>
          <div className="console-entry-actions">
            <Button asChild>
              <a href={signInPath}>Sign in</a>
            </Button>
          </div>
        </section>
      )}
      {state.kind === "signed-in" && (
        <section className="console-entry-section" aria-labelledby="signed-in">
          <h2 id="signed-in">Signed In</h2>
          {state.notice !== undefined && (
            <p
              className="console-entry-notice console-entry-notice-warning"
              role="alert"
            >
              {state.notice.text}
            </p>
          )}
          <p className="console-entry-text">
            {state.name === null ?
              "You are signed in to the console."
            : <>
                You are signed in as <strong>{state.name}</strong>.
              </>
            }
          </p>
          <p className="console-entry-text">
            Signing out also signs you out of your session gateways. Agent turns
            that are running lose access to platform services within five
            minutes.
          </p>
          <div className="console-entry-actions">
            <Button
              isPending={signingOut}
              onClick={() => void signOut(state.csrfToken)}
            >
              Sign out
            </Button>
            <Button asChild variant="outline">
              <a href={freshSignInPath}>Sign in again</a>
            </Button>
          </div>
          <p className="console-entry-hint">
            Decisions on requests and administrator changes need a recent
            sign-in.
            {deployment?.identityProvider === true ?
              " Sign in again to confirm it with your institution."
            : deployment?.identityProvider === false ?
              " Sign in again to enter your password."
            : null}
          </p>
        </section>
      )}
      {state.kind === "signed-in" && (
        <ConsoleProjects
          csrfToken={state.csrfToken}
          onSignedOut={sessionEnded}
        />
      )}
      {state.kind === "signed-in" && (
        <ConsoleAdministration
          csrfToken={state.csrfToken}
          onSignedOut={sessionEnded}
        />
      )}
    </main>
  );
};
