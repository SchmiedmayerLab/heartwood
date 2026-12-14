/*
 * This source file is part of the Heartwood open-source project
 *
 * SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
 *
 * SPDX-License-Identifier: MIT
 */

/** The console API as the page uses it: answers, refusals and changes. */

import { z } from "zod";

// Longer than the console's control-service timeout and shorter than its route.
export const changeTimeoutMilliseconds = 75000;

export const operationReceiptSchema = z.object({
  proposal_sha256: z.string().regex(/^[a-f0-9]{64}$/),
  sequence: z.number().int().nonnegative(),
  outcome: z.literal("applied"),
});

export const pendingRevocationNotice =
  "The member was removed. Session revocation is still pending and will be retried when the platform restarts.";

export const unknownChangeAnswer = (status: number, body: unknown): boolean =>
  body === null || status === 408 || status >= 500;

export interface Notice {
  tone: "info" | "warning";
  text: string;
  link?: string;
}

/** Return the JSON body of an answer, or null when it has none. */
export const readJson = async (response: Response): Promise<unknown> => {
  try {
    return (await response.json()) as unknown;
  } catch {
    return null;
  }
};

/** The reason of a refusal, as the console and the control service word it. */
export const errorText = (body: unknown): string | null =>
  (
    typeof body === "object" &&
    body !== null &&
    "error" in body &&
    typeof body.error === "string"
  ) ?
    body.error
  : null;

/** Return the console sign-in path from a relative or absolute same-origin response. */
export const signInUrl = (body: unknown): string | undefined => {
  if (
    typeof body !== "object" ||
    body === null ||
    !("sign_in_url" in body) ||
    typeof body.sign_in_url !== "string"
  )
    return undefined;
  try {
    const raw = body.sign_in_url;
    const url =
      raw.startsWith("/") ? new URL(raw, window.location.origin) : new URL(raw);
    if (
      url.origin === window.location.origin &&
      !url.username &&
      !url.password &&
      url.pathname === "/oauth/sign-in" &&
      !url.hash &&
      (url.search === "" || url.search === "?fresh=1")
    ) {
      return url.pathname + url.search;
    }
  } catch {
    return undefined;
  }
  return undefined;
};

/** The notice of a change the platform refused. */
export const refusal = (
  status: number,
  body: unknown,
  what: string,
): Notice => ({
  tone: "warning",
  text: `The platform refused the ${what}: ${errorText(body) ?? "HTTP " + String(status)}.`,
  link: signInUrl(body),
});

/** Send a change to the console API with the session's CSRF token. */
export const sendChange = (
  path: string,
  csrfToken: string,
  body: unknown,
  signal?: AbortSignal,
): Promise<Response> =>
  fetch(path, {
    method: "POST",
    credentials: "same-origin",
    signal,
    headers: {
      Accept: "application/json",
      "Content-Type": "application/json",
      "X-Heartwood-CSRF": csrfToken,
    },
    body: JSON.stringify(body),
  });
