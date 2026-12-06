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

describe("review of a control press", () => {
  beforeEach(() => {
    vi.useFakeTimers();
  });
  afterEach(() => {
    vi.useRealTimers();
  });

  it("keeps Allow inert until the pointer moves and the review settles", () => {
    const { allow, onDecision } = review(true);
    expect(allow).toBeDisabled();
    // A pointer event without movement, as a browser repeats after a layout change.
    fireEvent.pointerMove(window, { movementX: 0, movementY: 0 });
    act(() => {
      vi.advanceTimersByTime(1_000);
    });
    expect(allow).toBeDisabled();
    fireEvent.click(allow);
    expect(onDecision).not.toHaveBeenCalled();
    fireEvent.pointerMove(window, { movementX: 4, movementY: 1 });
    expect(allow).toBeEnabled();
  });

  it("waits for the settle interval after an early movement", () => {
    const { allow } = review(true);
    fireEvent.pointerMove(window, { movementX: 4, movementY: 1 });
    expect(allow).toBeDisabled();
    act(() => {
      vi.advanceTimersByTime(600);
    });
    expect(allow).toBeEnabled();
  });

  it("arms Allow for a keyboard user", () => {
    const { allow } = review(true);
    fireEvent.keyDown(window, { key: "Tab" });
    act(() => {
      vi.advanceTimersByTime(600);
    });
    expect(allow).toBeEnabled();
  });

  it("leaves Allow usable in a review the agent proposed", () => {
    expect(review(false).allow).toBeEnabled();
  });
});
