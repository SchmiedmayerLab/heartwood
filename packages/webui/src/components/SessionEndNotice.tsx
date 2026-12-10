/*
 * This source file is part of the Heartwood open-source project
 *
 * SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
 *
 * SPDX-License-Identifier: MIT
 */

import { useEffect, useState } from "react";
import type { ProjectionSessionEnd } from "../types";

// How often the notice checks the time.
const TICK_MILLISECONDS = 15_000;

interface SessionEndPresentation {
  label: string;
  detail: string;
  // The time left, which changes every minute and stays outside the live region.
  remaining: string | null;
  final: boolean;
}

/** Present the platform's session end at `now`, or nothing before its notice time. */
export const sessionEndPresentation = (
  end: ProjectionSessionEnd,
  now: number,
): SessionEndPresentation | null => {
  if (now < Date.parse(end.noticeAt)) return null;
  const endsAt = Date.parse(end.endsAt);
  if (now >= endsAt) {
    return {
      label: "Session Ending",
      detail:
        "The maximum session duration was reached, and the platform stops this session.",
      remaining: null,
      final: true,
    };
  }
  const minutes = Math.ceil((endsAt - now) / 60_000);
  const at = new Date(endsAt).toLocaleTimeString([], {
    hour: "2-digit",
    minute: "2-digit",
  });
  return {
    label: `Session Ends at ${at}`,
    detail:
      "The platform stops this session at its maximum duration, also while the agent works. Files and the session history stay for the next launch.",
    remaining: `${minutes} minute${minutes === 1 ? "" : "s"} left`,
    final: now >= Date.parse(end.finalNoticeAt),
  };
};

/** The current time, renewed while the component is mounted. */
const useNow = (): number => {
  const [now, setNow] = useState(Date.now);
  useEffect(() => {
    const timer = window.setInterval(() => {
      setNow(Date.now());
    }, TICK_MILLISECONDS);
    return () => {
      window.clearInterval(timer);
    };
  }, []);
  return now;
};

/** Show the platform's session end from its notice time; mounted only for a session with an end. */
export const SessionEndNotice = ({ end }: { end: ProjectionSessionEnd }) => {
  const now = useNow();
  const notice = sessionEndPresentation(end, now);
  if (notice === null) return null;
  // The live region holds only what changes with the stage: the final notice replaces
  // the first one as an alert, so it is announced again, and the minutes left are outside.
  return (
    <div
      className={
        notice.final ?
          "connection-notice session-end final"
        : "connection-notice session-end"
      }
    >
      <div
        className="connection-notice-copy"
        key={notice.final ? "final" : "notice"}
        role={notice.final ? "alert" : "status"}
      >
        <strong>{notice.label}</strong>
        <span>{notice.detail}</span>
      </div>
      {notice.remaining === null ? null : (
        <span className="session-end-remaining">{notice.remaining}</span>
      )}
    </div>
  );
};
