/*
 * This source file is part of the Heartwood open-source project
 *
 * SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
 *
 * SPDX-License-Identifier: MIT
 */

import { Button } from "@schmiedmayerlab/grove-design-system/components/Button";
import {
  useEffect,
  useId,
  useRef,
  useState,
  type ReactNode,
  type RefObject,
} from "react";
import { useAllowArmed } from "../components/allowArming";
import type { Notice } from "./consoleApi";

/** A JSON document the review shows exactly, such as the body the console sends. */
export interface ReviewedJson {
  label: string;
  value: unknown;
}

const ReviewedBlock = ({ item }: { item: ReviewedJson }) => {
  const labelId = useId();
  return (
    <>
      <p className="console-review-label" id={labelId}>
        {item.label}
      </p>
      <pre aria-labelledby={labelId} tabIndex={0}>
        {JSON.stringify(item.value, null, 2)}
      </pre>
    </>
  );
};

/**
 * The review of one change in the console: its title, its effects and the exact JSON the
 * console sends. It opens where the person pressed, so its confirm control stays inert
 * until the pointer is placed anew, as a session's Allow does. Every change the console
 * makes is confirmed here and nowhere else.
 */
export const ChangeReview = ({
  reviewKey,
  title,
  effects,
  reviewed,
  busy,
  error,
  confirmable = true,
  onCancel,
  onConfirm,
}: {
  /** Identifies the reviewed change; a new key opens a new review. */
  reviewKey: string;
  title: string;
  effects: readonly string[];
  reviewed: readonly ReviewedJson[];
  busy: boolean;
  error: Notice | null;
  /** False when the confirm control must not send again, such as after a lost answer. */
  confirmable?: boolean;
  onCancel: () => void;
  onConfirm: () => void;
}) => {
  const headingId = useId();
  const headingRef = useRef<HTMLHeadingElement>(null);
  const { armed, isArmed, takesClick } = useAllowArmed(reviewKey, true);
  useEffect(() => {
    headingRef.current?.focus();
  }, [confirmable, reviewKey]);
  const keepInertUnfocused = (event: { preventDefault: () => void }) => {
    if (!isArmed()) event.preventDefault();
  };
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
        {effects.map((effect) => (
          <li key={effect}>{effect}</li>
        ))}
      </ul>
      {reviewed.map((item) => (
        <ReviewedBlock item={item} key={item.label} />
      ))}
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
          {armed && confirmable ? `${title} is available.` : ""}
        </p>
        <Button disabled={busy} size="sm" variant="outline" onClick={onCancel}>
          {confirmable ? "Cancel" : "Close"}
        </Button>
        {confirmable ?
          <Button
            aria-disabled={armed ? undefined : true}
            className={armed ? undefined : "console-confirm-inert"}
            isPending={busy}
            size="sm"
            onClick={(event) => {
              // A click without a pointer, from the keyboard or assistive technology,
              // has no detail.
              if (takesClick(event.detail !== 0)) onConfirm();
              else headingRef.current?.focus();
            }}
            onMouseDown={keepInertUnfocused}
            onPointerDown={keepInertUnfocused}
          >
            {title}
          </Button>
        : null}
      </div>
    </section>
  );
};

/**
 * The place of a review whose change a refresh withdrew. When the focus was in the
 * review, or fell to the page with it, the message takes the focus; otherwise it is
 * announced and the focus stays where the person works.
 */
export const WithdrawnReview = ({
  container,
  children,
  onClose,
}: {
  container: RefObject<HTMLElement | null>;
  children: ReactNode;
  onClose: () => void;
}) => {
  const messageRef = useRef<HTMLParagraphElement>(null);
  // Read while the review is still in the page, before this replaces it.
  const [takesFocus] = useState(() => {
    const active = document.activeElement;
    return (
      active === null ||
      active === document.body ||
      container.current?.contains(active) === true
    );
  });
  useEffect(() => {
    if (takesFocus) messageRef.current?.focus();
  }, [takesFocus]);
  return (
    <section className="console-review" role={takesFocus ? undefined : "alert"}>
      <p ref={messageRef} tabIndex={-1}>
        {children}
      </p>
      <Button size="sm" variant="outline" onClick={onClose}>
        Close
      </Button>
    </section>
  );
};
