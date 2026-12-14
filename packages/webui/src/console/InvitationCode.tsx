/*
 * This source file is part of the Heartwood open-source project
 *
 * SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
 *
 * SPDX-License-Identifier: MIT
 */

import { Button } from "@schmiedmayerlab/grove-design-system/components/Button";
import { useCallback, useId, useLayoutEffect, useState } from "react";
import { z } from "zod";

export interface IssuedInvitation {
  label: string;
  bound: boolean;
  code: string;
  expiresAt: string;
}

const receiptSchema = z.object({
  invitation: z.object({
    id: z.string().regex(/^[a-f0-9]{16}$/),
    code: z.string().min(1),
    expires_at: z.iso.datetime({ offset: true }),
  }),
});

export const issuedInvitation = (
  body: unknown,
  label: string,
  bound: boolean,
  expectedId?: string,
): IssuedInvitation | null => {
  const parsed = receiptSchema.safeParse(body);
  if (!parsed.success) return null;
  const { id, code, expires_at } = parsed.data.invitation;
  if (expectedId !== undefined && id !== expectedId) return null;
  return { label, bound, code, expiresAt: expires_at };
};

/** A code is held in React state by the review that received it. */
export const useInvitationUnloadWarning = (showsCode: boolean) => {
  // Install the navigation guard before an issued code is painted.
  useLayoutEffect(() => {
    if (!showsCode) return undefined;
    const ask = (event: BeforeUnloadEvent) => event.preventDefault();
    window.addEventListener("beforeunload", ask);
    return () => window.removeEventListener("beforeunload", ask);
  }, [showsCode]);
};

export const InvitationCode = ({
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
            void (async () => {
              try {
                await navigator.clipboard.writeText(invitation.code);
                setCopied(true);
              } catch {
                setCopied(false);
              }
            })();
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
