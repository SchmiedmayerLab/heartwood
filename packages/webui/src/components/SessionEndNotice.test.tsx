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
    expect(first?.remaining).toBe("12 minutes left");
    expect(sessionEndPresentation(end, minutesBefore(4))).toMatchObject({
      final: true,
      label: first?.label,
      remaining: "4 minutes left",
    });
    expect(sessionEndPresentation(end, minutesBefore(0.5))?.remaining).toBe(
      "1 minute left",
    );
    expect(sessionEndPresentation(end, minutesBefore(0))).toMatchObject({
      label: "Session Ending",
      remaining: null,
    });
  });

  it("announces the notice at its notice time and again near the end, not each minute", () => {
    vi.useFakeTimers();
    vi.setSystemTime(minutesBefore(15.1));
    const { container } = render(<SessionEndNotice end={end} />);
    // The live region exists before its notice time, so its first content is announced.
    const status = screen.getByRole("status");
    expect(status).toBeEmptyDOMElement();

    act(() => {
      vi.advanceTimersByTime(15_000);
    });
    expect(screen.getByRole("status")).toBe(status);
    expect(status).toHaveTextContent(/^Session Ends at /u);
    expect(status).not.toHaveTextContent("left");
    expect(container).toHaveTextContent("15 minutes left");

    act(() => {
      vi.advanceTimersByTime(60_000);
    });
    // The countdown changes, and the live region keeps its element and its text.
    expect(container).toHaveTextContent("14 minutes left");
    expect(screen.getByRole("status")).toBe(status);
    expect(screen.queryByRole("alert")).toBeNull();

    act(() => {
      vi.advanceTimersByTime(9 * 60_000);
    });
    expect(status).toBeEmptyDOMElement();
    expect(screen.getByRole("alert")).toHaveTextContent(/^Session Ends at /u);
    expect(container).toHaveTextContent("5 minutes left");
  });

  it("names the day of an end whose notice can start more than 12 hours ahead", () => {
    const long: ProjectionSessionEnd = {
      ...end,
      noticeAt: "2026-11-19T04:00:00Z",
    };
    const short = sessionEndPresentation(end, minutesBefore(10));
    const named = sessionEndPresentation(long, minutesBefore(10));
    expect(short?.label).not.toMatch(/Nov/u);
    expect(named?.label).toMatch(/Nov/u);
    // The label does not change as the end comes closer.
    expect(sessionEndPresentation(long, minutesBefore(19 * 60))?.label).toBe(
      named?.label,
    );
  });
});
