/*
 * This source file is part of the Heartwood open-source project
 *
 * SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
 *
 * SPDX-License-Identifier: MIT
 */

import { useCallback, useEffect, useRef, useState } from "react";

/** How long a review opened by a press keeps Allow inert without any press. */
const pressReviewSettleMilliseconds = 600;
/** How far a mouse travels, in total, to count as placed anew. */
const pressReviewMouseTravel = 8;

/**
 * Whether Allow may be used in a review. A review that a control press opened appears where
 * the researcher just pressed, so Allow stays inert until 600 milliseconds have passed
 * without a press since the review appeared. A pointer click then needs the pointer placed
 * anew: the mouse travelled 8 pixels since its last press, or a touch or pen pointer comes
 * down after that quiet interval. Every press before that restarts the interval, so
 * repeated clicks or taps never approve. A click without a pointer, from the keyboard or
 * assistive technology, approves once the interval passed; a key shows Allow as available,
 * but never arms it for the pointer that is still where the control was.
 */
export const useAllowArmed = (
  groupId: string,
  openedByPress: boolean,
): {
  armed: boolean;
  /** Whether a pointer may use Allow now, read at a press before React renders. */
  isArmed: () => boolean;
  /** Whether a click of Allow approves; `fromPointer` is false for a click without one. */
  takesClick: (fromPointer: boolean) => boolean;
} => {
  // The review that shows Allow as available, for the pointer or the keyboard.
  const [availableGroup, setAvailableGroup] = useState<string | null>(null);
  // The review whose Allow a pointer may press, read at the click itself.
  const pointerArmedRef = useRef<string | null>(null);
  const quietSinceRef = useRef<number | null>(null);
  const settled = useCallback(
    (): boolean =>
      quietSinceRef.current !== null &&
      performance.now() - quietSinceRef.current >=
        pressReviewSettleMilliseconds,
    [],
  );
  const armPointer = useCallback((): void => {
    pointerArmedRef.current = groupId;
    setAvailableGroup(groupId);
  }, [groupId]);
  useEffect(() => {
    if (!openedByPress) return undefined;
    quietSinceRef.current = performance.now();
    let placed = false;
    let keyed = false;
    let travel = 0;
    let timer = 0;
    const check = () => {
      if (!settled()) return;
      if (placed) armPointer();
      else if (keyed) setAvailableGroup(groupId);
    };
    const restart = () => {
      window.clearTimeout(timer);
      timer = window.setTimeout(check, pressReviewSettleMilliseconds);
    };
    restart();
    const onPointerMove = (event: PointerEvent) => {
      if (event.pointerType !== "mouse") return;
      // Browsers repeat pointer events without movement when the layout changes.
      travel += Math.abs(event.movementX) + Math.abs(event.movementY);
      if (travel < pressReviewMouseTravel) return;
      placed = true;
      check();
    };
    const onPointerDown = (event: PointerEvent) => {
      if (pointerArmedRef.current === groupId) return;
      // A tap places a touch or pen pointer anew without moving it.
      if (event.pointerType !== "mouse" && settled()) {
        armPointer();
        return;
      }
      quietSinceRef.current = performance.now();
      placed = false;
      travel = 0;
      setAvailableGroup(null);
      restart();
    };
    const onKeyDown = () => {
      keyed = true;
      check();
    };
    window.addEventListener("pointermove", onPointerMove);
    window.addEventListener("pointerdown", onPointerDown, { capture: true });
    window.addEventListener("keydown", onKeyDown);
    return () => {
      window.clearTimeout(timer);
      window.removeEventListener("pointermove", onPointerMove);
      window.removeEventListener("pointerdown", onPointerDown, {
        capture: true,
      });
      window.removeEventListener("keydown", onKeyDown);
    };
  }, [armPointer, groupId, openedByPress, settled]);
  return {
    armed: !openedByPress || availableGroup === groupId,
    isArmed: () => !openedByPress || pointerArmedRef.current === groupId,
    takesClick: (fromPointer) => {
      if (!openedByPress || pointerArmedRef.current === groupId) return true;
      if (fromPointer || !settled()) return false;
      setAvailableGroup(groupId);
      return true;
    },
  };
};
