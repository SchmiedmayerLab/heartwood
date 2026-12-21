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
import { useId, useRef, useState } from "react";
import { z } from "zod";
import {
  changeTimeoutMilliseconds,
  errorText,
  readJson,
  sendChange,
  type Notice,
} from "./consoleApi";

const receipt = z.object({
  project: z.string().min(1),
  role: z.enum(["researcher", "owner"]),
  sequence: z.number().int().nonnegative(),
});

const refusals: Readonly<Partial<Record<number, string>>> = {
  403: "The console refused the request. Reload the page or sign in again before retrying.",
  404: "This invitation code is invalid, expired, or already used.",
  409: "You are already a member of the invited project.",
  422: "Enter the full invitation code you received.",
  429: "Too many attempts. Wait before trying again.",
};

export const RedeemInvitation = ({
  csrfToken,
  onChanged,
  onSignedOut,
}: {
  csrfToken: string;
  onChanged: () => void;
  onSignedOut: () => void;
}) => {
  const inputId = useId();
  const inputRef = useRef<HTMLInputElement>(null);
  const sendingRef = useRef(false);
  const [pending, setPending] = useState(false);
  const [notice, setNotice] = useState<Notice | null>(null);

  const redeem = async () => {
    if (sendingRef.current || inputRef.current === null) return;
    const code = inputRef.current.value.trim();
    if (code === "") return;
    inputRef.current.value = "";
    sendingRef.current = true;
    setPending(true);
    setNotice(null);

    const unconfirmed = () => {
      setNotice({
        tone: "warning",
        text: "The console could not confirm redemption. Check your projects before trying again.",
      });
      onChanged();
    };
    try {
      const response = await sendChange(
        "/api/invitations/redemption",
        csrfToken,
        { code },
        AbortSignal.timeout(changeTimeoutMilliseconds),
      );
      if (response.status === 401) {
        onSignedOut();
        return;
      }
      const body = await readJson(response);
      if (!response.ok) {
        const reason = errorText(body);
        const refusal = refusals[response.status];
        if (
          refusal === undefined ||
          reason === null ||
          (response.status === 404 &&
            reason !== "no valid invitation has this code")
        ) {
          unconfirmed();
          return;
        }
        const text =
          (
            reason ===
            "the invitation is bound to another verified email address"
          ) ?
            "Sign in with the account the invitation was sent to."
          : reason === "the registry follows the chart values" ?
            "This installation does not accept invitations."
          : refusal;
        setNotice({ tone: "warning", text });
        if (response.status === 404 || response.status === 409) onChanged();
        return;
      }
      const result = receipt.safeParse(body);
      if (!result.success) {
        unconfirmed();
        return;
      }
      setNotice({ tone: "info", text: `You joined ${result.data.project}.` });
      onChanged();
    } catch {
      unconfirmed();
    } finally {
      sendingRef.current = false;
      setPending(false);
    }
  };

  return (
    <details>
      <summary>Redeem an Invitation</summary>
      <form
        className="console-change-form"
        onSubmit={(event) => {
          event.preventDefault();
          void redeem();
        }}
      >
        <div className="console-change-field">
          <Label htmlFor={inputId}>Invitation code</Label>
          <Input
            id={inputId}
            ref={inputRef}
            type="password"
            autoComplete="off"
            required
            disabled={pending}
          />
        </div>
        <div>
          <Button type="submit" isPending={pending}>
            Redeem invitation
          </Button>
        </div>
        <div role="status">
          {notice !== null && (
            <p
              className={`console-entry-notice console-entry-notice-${notice.tone}`}
            >
              {notice.text}
            </p>
          )}
        </div>
      </form>
    </details>
  );
};
