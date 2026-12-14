/*
 * This source file is part of the Heartwood open-source project
 *
 * SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
 *
 * SPDX-License-Identifier: MIT
 */

import { act, fireEvent, render, screen } from "@testing-library/react";
import { createRef } from "react";
import { emptyProjection, syntheticOutsideOperation } from "../test/fixtures";
import { ConversationWorkspace } from "./ConversationWorkspace";

const review = (pressed: boolean) => {
  const action = syntheticOutsideOperation();
  if (action.details.kind === "outside-operation" && pressed) {
    action.details.press = {
      actorId: "Synthetic Researcher",
      controlId: "submit",
      operation: "allocation.increase",
      origin: "agent",
      viewEventId: "event-view-1",
    };
  }
  const onDecision = vi.fn();
  render(
    <ConversationWorkspace
      conversationEndRef={createRef<HTMLDivElement>()}
      actionPresentation={null}
      modelConfigured
      modelMessage=""
      projection={{
        ...emptyProjection(),
        actions: [action],
        availableCommands: ["approve", "deny"],
        pendingApproval: {
          groupId: "action-set-press",
          actions: [action],
          decision: null,
          decisionScope: "all",
        },
      }}
      prompt=""
      requestActivity={null}
      requestStatus="idle"
      onDecision={onDecision}
      onRetryApproval={null}
      onOpenSettings={vi.fn()}
      onPress={vi.fn()}
      onPauseToggle={vi.fn()}
      onPrompt={vi.fn()}
      onSubmit={vi.fn()}
    />,
  );
  return {
    allow: screen.getByRole("button", { name: /^Allow Once/u }),
    onDecision,
  };
};

const inert = (allow: HTMLElement) =>
  expect(allow).toHaveAttribute("aria-disabled", "true");
const usable = (allow: HTMLElement) =>
  expect(allow).not.toHaveAttribute("aria-disabled");
const elapse = (milliseconds: number) => {
  act(() => {
    vi.advanceTimersByTime(milliseconds);
  });
};
// A click that a pointer produced carries a click count; one from assistive technology
// does not.
const pointerClick = (element: HTMLElement) =>
  fireEvent.click(element, { detail: 1 });

describe("review of a control press", () => {
  beforeEach(() => {
    vi.useFakeTimers();
  });
  afterEach(() => {
    vi.useRealTimers();
  });

  it("arms Allow once the mouse travels and the review settles", () => {
    const { allow, onDecision } = review(true);
    inert(allow);
    pointerClick(allow);
    // A pointer event without movement, as a browser repeats after a layout change.
    fireEvent.pointerMove(window, { pointerType: "mouse", movementX: 0 });
    elapse(1_000);
    inert(allow);
    fireEvent.pointerMove(window, { pointerType: "mouse", movementX: 3 });
    inert(allow);
    fireEvent.pointerMove(window, { pointerType: "mouse", movementX: 6 });
    usable(allow);
    expect(onDecision).not.toHaveBeenCalled();
    pointerClick(allow);
    expect(onDecision).toHaveBeenCalledOnce();
  });

  it("waits for the interval after an early movement", () => {
    const { allow } = review(true);
    fireEvent.pointerMove(window, { pointerType: "mouse", movementX: 9 });
    inert(allow);
    elapse(600);
    usable(allow);
  });

  it("restarts the interval with every press, so repeated clicks never approve", () => {
    const { allow, onDecision } = review(true);
    for (let click = 0; click < 10; click += 1) {
      fireEvent.pointerMove(window, { pointerType: "mouse", movementX: 1 });
      fireEvent.pointerDown(allow, { pointerType: "mouse" });
      pointerClick(allow);
      elapse(200);
    }
    inert(allow);
    expect(onDecision).not.toHaveBeenCalled();
    // The last press was 200 milliseconds ago; the interval ends 400 later.
    fireEvent.pointerMove(window, { pointerType: "mouse", movementX: 9 });
    elapse(300);
    inert(allow);
    elapse(100);
    usable(allow);
  });

  it("takes a tap after a quiet interval and never a repeated tap", () => {
    const { allow, onDecision } = review(true);
    for (let tap = 0; tap < 8; tap += 1) {
      fireEvent.pointerDown(allow, { pointerType: "touch" });
      pointerClick(allow);
      elapse(250);
    }
    inert(allow);
    expect(onDecision).not.toHaveBeenCalled();
    elapse(600);
    // A mouse press without travel does not arm it.
    fireEvent.pointerDown(allow, { pointerType: "mouse" });
    pointerClick(allow);
    expect(onDecision).not.toHaveBeenCalled();
    elapse(600);
    fireEvent.pointerDown(allow, { pointerType: "touch" });
    pointerClick(allow);
    expect(onDecision).toHaveBeenCalledOnce();
  });

  it("shows Allow to a keyboard user after the interval, not to the pointer", () => {
    const { allow, onDecision } = review(true);
    fireEvent.keyDown(window, { key: "Tab" });
    inert(allow);
    elapse(600);
    usable(allow);
    // The pointer is still where the control was, so its click is refused.
    pointerClick(allow);
    expect(onDecision).not.toHaveBeenCalled();
  });

  it("takes a click without a pointer after the interval and announces Allow", () => {
    const { allow, onDecision } = review(true);
    const status = screen.getByText("", { selector: "[aria-live='polite']" });
    act(() => {
      allow.click();
    });
    expect(onDecision).not.toHaveBeenCalled();
    elapse(600);
    act(() => {
      allow.click();
    });
    expect(onDecision).toHaveBeenCalledOnce();
    usable(allow);
    expect(status).toHaveTextContent("Allow Once is available.");
  });

  it("neither focuses the inert Allow nor leaves focus on it", () => {
    const { allow, onDecision } = review(true);
    const heading = screen.getByRole("heading", {
      name: "Review outside operation",
    });
    // A press of the inert Allow does not focus it.
    expect(fireEvent.mouseDown(allow)).toBe(false);
    expect(fireEvent.pointerDown(allow, { pointerType: "mouse" })).toBe(false);
    act(() => {
      allow.focus();
    });
    pointerClick(allow);
    expect(onDecision).not.toHaveBeenCalled();
    expect(heading).toHaveFocus();
  });

  it("approves from the keyboard once Allow is focused after the interval", () => {
    const { allow, onDecision } = review(true);
    elapse(600);
    act(() => {
      allow.focus();
    });
    fireEvent.keyDown(allow, { key: "Enter" });
    act(() => {
      allow.click();
    });
    expect(onDecision).toHaveBeenCalledOnce();
  });

  it("leaves Allow usable in a review the agent proposed", () => {
    const { allow, onDecision } = review(false);
    usable(allow);
    pointerClick(allow);
    expect(onDecision).toHaveBeenCalledOnce();
  });
});
