/*
 * This source file is part of the Heartwood open-source project
 *
 * SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
 *
 * SPDX-License-Identifier: MIT
 */

import { act, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { ProjectionSessionEnd } from "../types";
import { SessionEndNotice, sessionEndPresentation } from "./SessionEndNotice";

const end: ProjectionSessionEnd = {
  endsAt: "2026-11-20T00:00:00Z",
  noticeAt: "2026-11-19T23:45:00Z",
  finalNoticeAt: "2026-11-19T23:55:00Z",
};
const minutesBefore = (minutes: number): number =>
  Date.parse(end.endsAt) - minutes * 60_000;

describe("session end notice", () => {
  afterEach(() => {
    vi.useRealTimers();
  });

  it("presents the end from its notice time and turns final near it", () => {
    expect(sessionEndPresentation(end, minutesBefore(16))).toBeNull();
    const first = sessionEndPresentation(end, minutesBefore(12));
    expect(first?.final).toBe(false);
    expect(first?.label).toMatch(/^Session Ends at /u);
    expect(first?.detail).toContain("In 12 minutes");
    expect(sessionEndPresentation(end, minutesBefore(4))).toMatchObject({
      final: true,
      label: "Session Ends in 4 Minutes",
    });
    expect(sessionEndPresentation(end, minutesBefore(0.5))?.label).toBe(
      "Session Ends in 1 Minute",
    );
    expect(sessionEndPresentation(end, minutesBefore(0))?.label).toBe(
      "Session Ending",
    );
  });

  it("appears as status at its notice time and again as an alert near the end", () => {
    vi.useFakeTimers();
    vi.setSystemTime(minutesBefore(15.1));
    render(<SessionEndNotice end={end} />);
    expect(screen.queryByRole("status")).toBeNull();

    act(() => {
      vi.advanceTimersByTime(15_000);
    });
    expect(screen.getByRole("status")).toHaveTextContent("In 15 minutes");
    expect(screen.queryByRole("alert")).toBeNull();

    act(() => {
      vi.advanceTimersByTime(10 * 60_000);
    });
    expect(screen.queryByRole("status")).toBeNull();
    expect(screen.getByRole("alert")).toHaveTextContent(
      "Session Ends in 5 Minutes",
    );
  });
});
