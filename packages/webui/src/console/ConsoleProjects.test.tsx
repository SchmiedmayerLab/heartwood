/*
 * This source file is part of the Heartwood open-source project
 *
 * SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
 *
 * SPDX-License-Identifier: MIT
 */

import { act, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  projectionFixture as readFixture,
  requestPath,
} from "../test/projectionFixture";
import {
  changingRefreshMilliseconds,
  ConsoleProjects,
  failedRefreshMilliseconds,
  observedAt,
  retryMilliseconds,
  steadyRefreshMilliseconds,
} from "./ConsoleProjects";

const proposal_sha256 = "a".repeat(64);

const projectionFixture = readFixture();

const answer = (status: number, body: unknown): Response =>
  new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });

const empty = { ...projectionFixture, projects: [] };
// Without a session that changes on its own or has failed, the list asks again only
// after 30 seconds, so a test on real timers sees no refresh it did not cause.
const steady = {
  ...projectionFixture,
  projects: projectionFixture.projects.filter(
    (project) =>
      project.session === null ||
      !["starting", "draining", "stopping", "failed"].includes(
        project.session.state,
      ),
  ),
};

/** Answer each request in order with the next answer for its path. */
const mockFetch = (answers: Record<string, Array<Response | Error>>) => {
  const fetchMock = vi.fn((input: RequestInfo | URL, _init?: RequestInit) => {
    const path = requestPath(input);
    const next = answers[path]?.shift();
    if (next === undefined) return new Promise<Response>(() => undefined);
    if (next instanceof Error) return Promise.reject(next);
    return Promise.resolve(next);
  });
  vi.stubGlobal("fetch", fetchMock);
  return fetchMock;
};

const settle = () =>
  act(() => new Promise((resolve) => window.setTimeout(resolve, 650)));

const section = (name: string) => screen.getByRole("region", { name });

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

describe("ConsoleProjects", () => {
  it("says that the person is a member of no project", async () => {
    mockFetch({ "/api/projects": [answer(200, empty)] });
    render(<ConsoleProjects csrfToken="csrf-1" onSignedOut={vi.fn()} />);
    expect(screen.getByText("Loading your projects.")).toHaveAttribute(
      "role",
      "status",
    );
    expect(
      await screen.findByText(/You are not a member of a project/),
    ).toBeVisible();
  });

  it("redeems an invitation as a signed-in nonmember and refreshes projects", async () => {
    const fetchMock = mockFetch({
      "/api/projects": [answer(200, empty), answer(200, steady)],
      "/api/invitations/redemption": [
        answer(200, { project: "demo", role: "researcher", sequence: 7 }),
      ],
    });
    render(<ConsoleProjects csrfToken="csrf-1" onSignedOut={vi.fn()} />);
    await screen.findByText(/You are not a member of a project/);
    fireEvent.click(screen.getByText("Redeem an Invitation"));
    const input = screen.getByLabelText("Invitation code");
    fireEvent.input(input, { target: { value: "synthetic-invitation-code" } });
    fireEvent.click(screen.getByRole("button", { name: "Redeem invitation" }));
    expect(fetchMock).toHaveBeenCalledWith(
      "/api/invitations/redemption",
      expect.objectContaining({
        method: "POST",
        body: JSON.stringify({ code: "synthetic-invitation-code" }),
      }),
    );
    const request = fetchMock.mock.calls.find(
      ([path]) => path === "/api/invitations/redemption",
    )?.[1];
    expect(new Headers(request?.headers).get("X-Heartwood-CSRF")).toBe(
      "csrf-1",
    );
    expect(input).toHaveValue("");
    expect(await screen.findByText("You joined demo.")).toBeVisible();
    const demo = await screen.findByRole("region", { name: "demo" });
    expect(within(demo).getByRole("button", { name: "Launch" })).toBeEnabled();
  });

  it("clears a refused invitation code without displaying it", async () => {
    const fetchMock = mockFetch({
      "/api/projects": [answer(200, empty)],
      "/api/invitations/redemption": [
        answer(403, { error: "synthetic-invitation-code" }),
      ],
    });
    render(<ConsoleProjects csrfToken="csrf-1" onSignedOut={vi.fn()} />);
    await screen.findByText(/You are not a member of a project/);
    fireEvent.click(screen.getByText("Redeem an Invitation"));
    const input = screen.getByLabelText("Invitation code");
    fireEvent.input(input, { target: { value: "synthetic-invitation-code" } });
    fireEvent.click(screen.getByRole("button", { name: "Redeem invitation" }));
    expect(
      await screen.findByText(
        /Reload the page or sign in again before retrying/,
      ),
    ).toBeVisible();
    expect(input).toHaveValue("");
    expect(screen.queryByText(/synthetic-invitation-code/)).toBeNull();
    expect(
      fetchMock.mock.calls.filter(
        ([path]) => path === "/api/invitations/redemption",
      ),
    ).toHaveLength(1);
  });

  it("renders each project as a system view with its own controls", async () => {
    mockFetch({ "/api/projects": [answer(200, projectionFixture)] });
    render(<ConsoleProjects csrfToken="csrf-1" onSignedOut={vi.fn()} />);
    const cohort = await screen.findByRole("region", { name: "cohort" });
    const view = within(cohort).getByRole("article");
    expect(view).toHaveAttribute("data-origin", "system");
    expect(
      within(cohort).getByRole("link", { name: "Open session" }),
    ).toHaveAttribute(
      "href",
      "https://0000000000000002.sessions.example.test/",
    );
    expect(
      within(cohort)
        .getAllByRole("button")
        .map((button) => button.textContent),
    ).toEqual(["Stop", "Delete"]);
    // A starting session has no link yet.
    expect(within(section("analysis")).queryByRole("link")).toBeNull();
    expect(screen.queryByText(/Agent view|Service view/)).toBeNull();
  });

  it("shows the exact operation and sends it only after the review settles", async () => {
    const fetchMock = mockFetch({
      "/api/projects": [answer(200, steady), answer(200, steady)],
      "/api/operations": [
        answer(200, { proposal_sha256, sequence: 9, outcome: "applied" }),
      ],
    });
    render(<ConsoleProjects csrfToken="csrf-1" onSignedOut={vi.fn()} />);
    const demo = await screen.findByRole("region", { name: "demo" });
    fireEvent.click(within(demo).getByRole("button", { name: "Launch" }));
    const review = within(demo).getByRole("region", {
      name: "Launch Session",
    });
    expect(within(review).getByRole("heading")).toHaveFocus();
    expect(review).toHaveTextContent(
      "Creates your session in this project and reserves part",
    );
    expect(review).toHaveTextContent(
      '{ "kind": "session.launch", "project": "demo" }',
    );
    // The view's controls wait while the review is open.
    expect(within(demo).getByRole("button", { name: "Launch" })).toBeDisabled();
    const confirm = within(review).getByRole("button", {
      name: "Launch Session",
    });
    expect(confirm).toHaveAttribute("aria-disabled", "true");
    fireEvent.click(confirm);
    expect(fetchMock).not.toHaveBeenCalledWith(
      "/api/operations",
      expect.anything(),
    );
    await settle();
    const before = fetchMock.mock.calls.filter(
      ([path]) => requestPath(path) === "/api/projects",
    ).length;
    fireEvent.click(confirm);
    expect(
      await within(demo).findByText(
        "The launch was accepted. The session opens when its gateway is ready.",
      ),
    ).toBeVisible();
    const [, init] =
      fetchMock.mock.calls.find(
        ([path]) => requestPath(path) === "/api/operations",
      ) ?? [];
    expect(init).toMatchObject({
      method: "POST",
      body: JSON.stringify({
        operation: { kind: "session.launch", project: "demo" },
        proposal_sha256,
      }),
      headers: { "X-Heartwood-CSRF": "csrf-1" },
    });
    expect(within(demo).getByRole("heading", { name: "demo" })).toHaveFocus();
    // The change asks for the projects again, once, in the effect of its next render.
    await vi.waitFor(() =>
      expect(
        fetchMock.mock.calls.filter(
          ([path]) => requestPath(path) === "/api/projects",
        ),
      ).toHaveLength(before + 1),
    );
  });

  it.each([408, 502, 200])(
    "freezes an unconfirmed session operation on HTTP %s",
    async (status) => {
      const fetchMock = mockFetch({
        "/api/projects": [answer(200, steady), answer(200, steady)],
        "/api/operations": [answer(status, { error: "no receipt" })],
      });
      render(<ConsoleProjects csrfToken="csrf-1" onSignedOut={vi.fn()} />);
      const demo = await screen.findByRole("region", { name: "demo" });
      fireEvent.click(within(demo).getByRole("button", { name: "Launch" }));
      await settle();
      const confirm = within(demo).getByRole("button", {
        name: "Launch Session",
      });
      fireEvent.click(confirm);
      await within(demo).findByText(/could not confirm the operation/);
      fireEvent.keyDown(confirm, { key: "Enter" });
      fireEvent.click(confirm);
      expect(
        within(demo).queryByRole("button", { name: "Launch Session" }),
      ).toBeNull();
      expect(
        fetchMock.mock.calls.filter(
          ([path]) => requestPath(path) === "/api/operations",
        ),
      ).toHaveLength(1);
      await vi.waitFor(() =>
        expect(
          fetchMock.mock.calls.filter(
            ([path]) => requestPath(path) === "/api/projects",
          ),
        ).toHaveLength(2),
      );
    },
  );

  it("rearms a session operation when the platform refreshes its effects", async () => {
    const updated = {
      ...steady,
      projects: steady.projects.map((project) => ({
        ...project,
        operations: project.operations.map((offer) =>
          offer.operation.kind === "session.launch" ?
            {
              ...offer,
              proposal_sha256: "b".repeat(64),
              effects: ["The reservation for this launch changed."],
            }
          : offer,
        ),
      })),
    };
    const fetchMock = mockFetch({
      "/api/projects": [answer(200, steady), answer(200, updated)],
      "/api/operations": [
        answer(200, {
          proposal_sha256: "b".repeat(64),
          sequence: 18,
          outcome: "applied",
        }),
      ],
    });
    render(<ConsoleProjects csrfToken="csrf-1" onSignedOut={vi.fn()} />);
    const demo = await screen.findByRole("region", { name: "demo" });
    fireEvent.click(within(demo).getByRole("button", { name: "Launch" }));
    await settle();
    fireEvent.keyDown(
      within(demo).getByRole("button", { name: "Launch Session" }),
      { key: "Tab" },
    );
    act(() => {
      document.dispatchEvent(new Event("visibilitychange"));
    });
    await within(demo).findByText("The reservation for this launch changed.");
    const review = within(demo).getByRole("region", { name: "Launch Session" });
    const confirm = within(review).getByRole("button", {
      name: "Launch Session",
    });
    expect(confirm).toHaveAttribute("aria-disabled", "true");
    fireEvent.click(confirm);
    expect(fetchMock).not.toHaveBeenCalledWith(
      "/api/operations",
      expect.anything(),
    );
    await settle();
    fireEvent.click(confirm);
    await within(demo).findByText(/The launch was accepted/);
  });

  it("shows a refusal in the review with the fresh sign-in", async () => {
    mockFetch({
      "/api/projects": [answer(200, steady)],
      "/api/operations": [
        answer(403, {
          error: "not a member of the project",
          sign_in_url: "/oauth/sign-in?fresh=1",
        }),
      ],
    });
    render(<ConsoleProjects csrfToken="csrf-1" onSignedOut={vi.fn()} />);
    const cohort = await screen.findByRole("region", { name: "cohort" });
    fireEvent.click(within(cohort).getByRole("button", { name: "Delete" }));
    await settle();
    fireEvent.click(
      within(cohort).getByRole("button", { name: "Delete Session" }),
    );
    const alert = await within(cohort).findByRole("alert");
    expect(alert).toHaveTextContent(
      "The platform refused the operation: not a member of the project.",
    );
    expect(
      within(alert).getByRole("link", { name: "Sign in again" }),
    ).toHaveAttribute("href", "/oauth/sign-in?fresh=1");
    fireEvent.click(within(cohort).getByRole("button", { name: "Cancel" }));
    expect(within(cohort).queryByRole("region")).toBeNull();
    expect(
      within(cohort).getByRole("heading", { name: "cohort" }),
    ).toHaveFocus();
  });

  it("freezes the review when the console cannot be reached", async () => {
    mockFetch({
      "/api/projects": [answer(200, steady)],
      "/api/operations": [new Error("offline")],
    });
    render(<ConsoleProjects csrfToken="csrf-1" onSignedOut={vi.fn()} />);
    const survey = await screen.findByRole("region", { name: "survey" });
    fireEvent.click(within(survey).getByRole("button", { name: "Launch" }));
    await settle();
    fireEvent.click(
      within(survey).getByRole("button", { name: "Launch Session" }),
    );
    expect(await within(survey).findByRole("alert")).toHaveTextContent(
      "The console could not confirm the operation.",
    );
  });

  it("signs out when the console no longer knows the session", async () => {
    const onSignedOut = vi.fn();
    mockFetch({ "/api/projects": [answer(401, { error: "not signed in" })] });
    render(<ConsoleProjects csrfToken="csrf-1" onSignedOut={onSignedOut} />);
    await vi.waitFor(() => expect(onSignedOut).toHaveBeenCalled());
  });

  it("signs out when an operation finds the session ended", async () => {
    const onSignedOut = vi.fn();
    mockFetch({
      "/api/projects": [answer(200, steady)],
      "/api/operations": [answer(401, { error: "not signed in" })],
    });
    render(<ConsoleProjects csrfToken="csrf-1" onSignedOut={onSignedOut} />);
    const cohort = await screen.findByRole("region", { name: "cohort" });
    fireEvent.click(within(cohort).getByRole("button", { name: "Stop" }));
    await settle();
    fireEvent.click(
      within(cohort).getByRole("button", { name: "Stop Session" }),
    );
    await vi.waitFor(() => expect(onSignedOut).toHaveBeenCalled());
  });

  it("closes a review whose operation the platform no longer offers", async () => {
    const stopped = structuredClone(projectionFixture);
    const cohort = stopped.projects.find(
      (project) => project.project_id === "cohort",
    );
    if (cohort === undefined) throw new Error("cohort is in the fixture");
    cohort.operations = cohort.operations.filter(
      (offer) => offer.operation.kind !== "session.stop",
    );
    vi.useFakeTimers({ shouldAdvanceTime: true });
    mockFetch({
      "/api/projects": [answer(200, projectionFixture), answer(200, stopped)],
    });
    render(<ConsoleProjects csrfToken="csrf-1" onSignedOut={vi.fn()} />);
    const region = await screen.findByRole("region", { name: "cohort" });
    fireEvent.click(within(region).getByRole("button", { name: "Stop" }));
    await act(() => vi.advanceTimersByTimeAsync(changingRefreshMilliseconds));
    await within(region).findByText(
      "The platform no longer offers this operation for the session.",
    );
    // The focus stays in the project instead of falling back to the page, so the
    // message is read once, as the focused element, and not again as an alert.
    expect(within(region).queryByRole("alert")).toBeNull();
    expect(
      within(region).getByText(
        "The platform no longer offers this operation for the session.",
      ),
    ).toHaveFocus();
    fireEvent.click(within(region).getByRole("button", { name: "Close" }));
    expect(
      within(region).queryByText(/no longer offers this operation/),
    ).toBeNull();
  });

  it("leaves the focus where the person works when another review is withdrawn", async () => {
    const stopped = structuredClone(projectionFixture);
    const cohort = stopped.projects.find(
      (project) => project.project_id === "cohort",
    );
    if (cohort === undefined) throw new Error("cohort is in the fixture");
    cohort.operations = [];
    vi.useFakeTimers({ shouldAdvanceTime: true });
    mockFetch({
      "/api/projects": [answer(200, projectionFixture), answer(200, stopped)],
    });
    render(<ConsoleProjects csrfToken="csrf-1" onSignedOut={vi.fn()} />);
    const region = await screen.findByRole("region", { name: "cohort" });
    fireEvent.click(within(region).getByRole("button", { name: "Stop" }));
    const elsewhere = within(section("survey")).getByRole("button", {
      name: "Launch",
    });
    elsewhere.focus();
    await act(() => vi.advanceTimersByTimeAsync(changingRefreshMilliseconds));
    expect(await within(region).findByRole("alert")).toHaveTextContent(
      "The platform no longer offers this operation for the session.",
    );
    expect(elsewhere).toHaveFocus();
  });

  it("asks again soon while a session changes, and rarely otherwise", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const fetchMock = mockFetch({
      "/api/projects": [
        answer(200, projectionFixture),
        answer(200, steady),
        answer(200, steady),
      ],
    });
    render(<ConsoleProjects csrfToken="csrf-1" onSignedOut={vi.fn()} />);
    await screen.findByRole("region", { name: "analysis" });
    await act(() => vi.advanceTimersByTimeAsync(changingRefreshMilliseconds));
    await vi.waitFor(() =>
      expect(screen.queryByRole("region", { name: "analysis" })).toBeNull(),
    );
    await act(() => vi.advanceTimersByTimeAsync(changingRefreshMilliseconds));
    expect(fetchMock).toHaveBeenCalledTimes(2);
    await act(() => vi.advanceTimersByTimeAsync(steadyRefreshMilliseconds));
    expect(fetchMock).toHaveBeenCalledTimes(3);
  });

  it("waits longer after each failure at load and offers to try again", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const fetchMock = mockFetch({
      "/api/projects": [
        answer(502, { error: "the control service is unavailable" }),
        new Error("offline"),
        new Error("offline"),
        answer(200, projectionFixture),
      ],
    });
    const calls = () =>
      fetchMock.mock.calls.filter(
        ([path]) => requestPath(path) === "/api/projects",
      ).length;
    render(<ConsoleProjects csrfToken="csrf-1" onSignedOut={vi.fn()} />);
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("Your projects could not be loaded.");
    expect(retryMilliseconds(1)).toBe(2000);
    // 2 s after the first failure, 4 s after the second. Each check before a retry is
    // half the wait early, because the fake clock also moves with real time.
    await act(() => vi.advanceTimersByTimeAsync(1000));
    expect(calls()).toBe(1);
    await act(() => vi.advanceTimersByTimeAsync(1100));
    expect(calls()).toBe(2);
    await act(() => vi.advanceTimersByTimeAsync(2000));
    expect(calls()).toBe(2);
    await act(() => vi.advanceTimersByTimeAsync(2100));
    expect(calls()).toBe(3);
    // A person may ask at once.
    fireEvent.click(
      within(await screen.findByRole("alert")).getByRole("button", {
        name: "Try again",
      }),
    );
    await screen.findByRole("region", { name: "cohort" });
    expect([3, 4, 5, 6].map(retryMilliseconds)).toEqual([
      8000, 16000, 30000, 30000,
    ]);
  });

  it("keeps the list after a failed refresh and says how old it is", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    mockFetch({
      "/api/projects": [
        answer(200, projectionFixture),
        new Error("offline"),
        answer(502, { error: "the control service is unavailable" }),
        answer(200, projectionFixture),
      ],
    });
    render(<ConsoleProjects csrfToken="csrf-1" onSignedOut={vi.fn()} />);
    await screen.findByRole("region", { name: "cohort" });
    await act(() => vi.advanceTimersByTimeAsync(changingRefreshMilliseconds));
    const stale = await screen.findByText(/The list could not be refreshed\./);
    expect(stale).toHaveAttribute("role", "status");
    expect(stale.querySelector("time")).toHaveAttribute(
      "dateTime",
      projectionFixture.observed_at,
    );
    expect(screen.getByRole("region", { name: "cohort" })).toBeVisible();
    expect(screen.queryByText(/could not be loaded/)).toBeNull();
    // The second failure waits 4 s, and an answer clears the note.
    await act(() => vi.advanceTimersByTimeAsync(changingRefreshMilliseconds));
    await act(() =>
      vi.advanceTimersByTimeAsync(2 * changingRefreshMilliseconds),
    );
    await vi.waitFor(() =>
      expect(screen.queryByText(/could not be refreshed/)).toBeNull(),
    );
  });

  it("sends no second request while one is on its way", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    let hidden = false;
    vi.spyOn(document, "hidden", "get").mockImplementation(() => hidden);
    // The second request, sent when the tab is shown, gets no answer for a while.
    const fetchMock = mockFetch({ "/api/projects": [answer(200, steady)] });
    render(<ConsoleProjects csrfToken="csrf-1" onSignedOut={vi.fn()} />);
    await screen.findByRole("region", { name: "cohort" });
    hidden = true;
    act(() => {
      document.dispatchEvent(new Event("visibilitychange"));
    });
    hidden = false;
    act(() => {
      document.dispatchEvent(new Event("visibilitychange"));
    });
    await vi.waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(2));
    await act(() => vi.advanceTimersByTimeAsync(3 * steadyRefreshMilliseconds));
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it("names the date of a list that is not from today", () => {
    const now = new Date(2026, 10, 19, 15, 0);
    expect(observedAt(new Date(2026, 10, 19, 12, 0).toISOString(), now)).toBe(
      new Date(2026, 10, 19, 12, 0).toLocaleTimeString(),
    );
    expect(observedAt(new Date(2026, 10, 18, 12, 0).toISOString(), now)).toBe(
      new Date(2026, 10, 18, 12, 0).toLocaleString(undefined, {
        dateStyle: "medium",
        timeStyle: "short",
      }),
    );
  });

  it("asks a failed session again after ten seconds", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const failedOnly = {
      ...projectionFixture,
      projects: projectionFixture.projects.filter(
        (project) =>
          project.session === null || project.session.state === "failed",
      ),
    };
    const fetchMock = mockFetch({
      "/api/projects": [answer(200, failedOnly), answer(200, failedOnly)],
    });
    render(<ConsoleProjects csrfToken="csrf-1" onSignedOut={vi.fn()} />);
    await screen.findByRole("region", { name: "trial" });
    await act(() => vi.advanceTimersByTimeAsync(failedRefreshMilliseconds / 2));
    expect(fetchMock).toHaveBeenCalledTimes(1);
    await act(() =>
      vi.advanceTimersByTimeAsync(failedRefreshMilliseconds / 2 + 100),
    );
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it("asks nothing while the tab is hidden and asks again when it is shown", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    let hidden = false;
    vi.spyOn(document, "hidden", "get").mockImplementation(() => hidden);
    const fetchMock = mockFetch({
      "/api/projects": [answer(200, steady), answer(200, steady)],
    });
    render(<ConsoleProjects csrfToken="csrf-1" onSignedOut={vi.fn()} />);
    await screen.findByRole("region", { name: "cohort" });
    hidden = true;
    act(() => {
      document.dispatchEvent(new Event("visibilitychange"));
    });
    await act(() => vi.advanceTimersByTimeAsync(3 * steadyRefreshMilliseconds));
    expect(fetchMock).toHaveBeenCalledTimes(1);
    hidden = false;
    act(() => {
      document.dispatchEvent(new Event("visibilitychange"));
    });
    await vi.waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(2));
  });

  it("sends an operation once however often its confirm control is pressed", async () => {
    const pending: Array<(response: Response) => void> = [];
    const fetchMock = vi.fn((input: RequestInfo | URL, _init?: RequestInit) =>
      requestPath(input) === "/api/operations" ?
        new Promise<Response>((resolve) => {
          pending.push(resolve);
        })
      : Promise.resolve(answer(200, steady)),
    );
    vi.stubGlobal("fetch", fetchMock);
    render(<ConsoleProjects csrfToken="csrf-1" onSignedOut={vi.fn()} />);
    const demo = await screen.findByRole("region", { name: "demo" });
    fireEvent.click(within(demo).getByRole("button", { name: "Launch" }));
    await settle();
    const confirm = within(demo).getByRole("button", {
      name: "Launch Session",
    });
    fireEvent.click(confirm);
    fireEvent.click(confirm);
    fireEvent.keyDown(confirm, { key: "Enter" });
    fireEvent.click(confirm);
    for (const resolve of pending)
      resolve(
        answer(200, { proposal_sha256, sequence: 9, outcome: "applied" }),
      );
    await within(demo).findByText(/The launch was accepted/);
    expect(
      fetchMock.mock.calls.filter(
        ([path]) => requestPath(path) === "/api/operations",
      ),
    ).toHaveLength(1);
  });
});
