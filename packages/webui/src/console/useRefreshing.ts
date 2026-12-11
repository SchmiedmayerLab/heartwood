/*
 * This source file is part of the Heartwood open-source project
 *
 * SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
 *
 * SPDX-License-Identifier: MIT
 */

import { useCallback, useEffect, useState } from "react";
import { readJson } from "./consoleApi";

/**
 * How often the console asks again: while a session changes on its own, while one has
 * failed, which can recover or crash again, and otherwise. After failed requests it waits
 * twice as long each time, from the changing interval up to the steady one.
 */
export const changingRefreshMilliseconds = 2000;
export const failedRefreshMilliseconds = 10000;
export const steadyRefreshMilliseconds = 30000;

/** The wait before the next request after a number of consecutive failed requests. */
export const retryMilliseconds = (failures: number): number =>
  Math.min(
    changingRefreshMilliseconds * 2 ** (failures - 1),
    steadyRefreshMilliseconds,
  );

export type Refreshed<T> =
  { kind: "loading" } | { kind: "loaded"; data: T } | { kind: "unavailable" };

/**
 * A console document that the page asks for again while its tab is visible. Each
 * answer, failed or not, schedules the next request after `delay(data)`, or after the
 * backoff while requests fail, and no timer runs while a request is on its way. A hidden
 * tab asks nothing, so it keeps no sign-in alive; it asks again when shown. A failed
 * refresh keeps the document shown.
 */
export const useRefreshing = <T>(
  path: string,
  parse: (body: unknown) => T | null,
  delay: (data: T) => number,
  onSignedOut: () => void,
): { state: Refreshed<T>; failures: number; refresh: () => void } => {
  const [state, setState] = useState<Refreshed<T>>({ kind: "loading" });
  const [generation, setGeneration] = useState(0);
  const refresh = useCallback(() => setGeneration((value) => value + 1), []);
  // The request whose answer arrived last.
  const [settled, setSettled] = useState(-1);
  // Consecutive failed requests, which lengthen the wait before the next one.
  const [failures, setFailures] = useState(0);
  const [hidden, setHidden] = useState(() => document.hidden);

  useEffect(() => {
    const changed = () => {
      setHidden(document.hidden);
      if (!document.hidden) refresh();
    };
    document.addEventListener("visibilitychange", changed);
    return () => document.removeEventListener("visibilitychange", changed);
  }, [refresh]);

  useEffect(() => {
    const subscription = { active: true };
    const requested = generation;
    void (async () => {
      let next: Refreshed<T>;
      try {
        const response = await fetch(path, {
          credentials: "same-origin",
          headers: { Accept: "application/json" },
        });
        if (response.status === 401) {
          if (subscription.active) onSignedOut();
          return;
        }
        const data = response.ok ? parse(await readJson(response)) : null;
        next =
          data === null ? { kind: "unavailable" } : { kind: "loaded", data };
      } catch {
        next = { kind: "unavailable" };
      }
      if (!subscription.active) return;
      setState((current) =>
        next.kind === "unavailable" && current.kind === "loaded" ?
          current
        : next,
      );
      setFailures((value) => (next.kind === "unavailable" ? value + 1 : 0));
      setSettled(requested);
    })();
    return () => {
      subscription.active = false;
    };
  }, [generation, onSignedOut, parse, path]);

  const wait =
    failures > 0 ? retryMilliseconds(failures)
    : state.kind === "loaded" ? delay(state.data)
    : steadyRefreshMilliseconds;
  const waiting = settled === generation;
  useEffect(() => {
    if (!waiting || hidden) return undefined;
    const timer = window.setTimeout(refresh, wait);
    return () => window.clearTimeout(timer);
  }, [hidden, refresh, wait, waiting]);

  return { state, failures, refresh };
};
