/*
 * This source file is part of the Heartwood open-source project
 *
 * SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
 *
 * SPDX-License-Identifier: MIT
 */

// A signed-out visit goes straight to the sign-in, except after a sign-out in this
// browser, which would otherwise sign the person in again through a live provider
// session, and after an automatic sign-in of this tab that returned without a session.
const signedOutKey = "heartwood-console-signed-out";
const attemptKey = "heartwood-console-sign-in-attempt";

/** How long an automatic sign-in of a tab blocks the next one. */
export const attemptWindowMilliseconds = 120_000;

export type AutomaticSignIn =
  "started" | "signed-out" | "repeated" | "unavailable";

/** Remember that the person signed out in this browser. */
export const recordSignOut = (): void => {
  try {
    window.localStorage.setItem(signedOutKey, "1");
  } catch {
    // Without storage, every later visit shows the signed-out page instead.
  }
};

/** Forget the sign-out and the tab's automatic sign-in once a session exists. */
export const recordSignIn = (): void => {
  try {
    window.localStorage.removeItem(signedOutKey);
    window.sessionStorage.removeItem(attemptKey);
  } catch {
    // Nothing to forget without storage.
  }
};

/**
 * Decide whether a signed-out visit may start a sign-in, and record the attempt.
 * Only "started" lets the caller send the browser to the sign-in; without storage
 * no attempt can be recorded, so no sign-in starts and nothing can repeat.
 */
export const beginAutomaticSignIn = (
  now: number = Date.now(),
): AutomaticSignIn => {
  try {
    if (window.localStorage.getItem(signedOutKey) !== null) return "signed-out";
    const previous = Number(window.sessionStorage.getItem(attemptKey));
    if (
      Number.isFinite(previous) &&
      previous > 0 &&
      Math.abs(now - previous) < attemptWindowMilliseconds
    )
      return "repeated";
    window.sessionStorage.setItem(attemptKey, String(now));
    return window.sessionStorage.getItem(attemptKey) === String(now) ?
        "started"
      : "unavailable";
  } catch {
    return "unavailable";
  }
};
