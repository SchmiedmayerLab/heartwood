/*
 * This source file is part of the Heartwood open-source project
 *
 * SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
 *
 * SPDX-License-Identifier: MIT
 */

import { act, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { administrationFixture, requestPath } from "../test/projectionFixture";
import { ConsoleAdministration } from "./ConsoleAdministration";
import { steadyRefreshMilliseconds } from "./useRefreshing";

const answer = (status: number, body: unknown): Response =>
  new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });

const fixture = administrationFixture();
const readOnly = {
  ...fixture,
  administrator: false,
  administration: false,
  changes: [],
  projects: fixture.projects.map((project) => ({ ...project, changes: [] })),
};
const allocation = {
  kind: "allocation.set",
  project: "demo",
  category: "compute",
  amount: "70",
};
const allocationEffects = [
  "The compute allocation of demo changes from 40 to 70 USD.",
];

/** Answer each request in order with the next answer for its path. */
const mockFetch = (
  answers: Record<string, Array<Response | Error | Promise<Response>>>,
) => {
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

const deferredAnswer = () => {
  let resolve: (response: Response) => void = () => undefined;
  const response = new Promise<Response>((finish) => {
    resolve = finish;
  });
  return { response, resolve };
};

const sent = (fetchMock: ReturnType<typeof mockFetch>, path: string) =>
  fetchMock.mock.calls.filter(([input]) => requestPath(input) === path);

const settle = () =>
  act(() => new Promise((resolve) => window.setTimeout(resolve, 650)));

const show = () =>
  render(<ConsoleAdministration csrfToken="csrf-1" onSignedOut={vi.fn()} />);

/** Fill in demo's allocation form and ask for its review. */
const reviewAllocation = async () => {
  const demo = await screen.findByRole("region", { name: "demo" });
  fireEvent.click(within(demo).getByRole("radio", { name: "Compute" }));
  fireEvent.change(within(demo).getByLabelText("Allocated amount"), {
    target: { value: "70" },
  });
  fireEvent.click(
    within(demo).getByRole("button", { name: "Review allocation" }),
  );
  return demo;
};

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

describe("ConsoleAdministration", () => {
  it("shows each project's members and budgets and the offered changes", async () => {
    mockFetch({ "/api/administration": [answer(200, fixture)] });
    show();
    const demo = await screen.findByRole("region", { name: "demo" });
    expect(demo).toHaveTextContent("Your role: Owner");
    const members = within(demo).getByRole("table", {
      name: "Members of demo",
    });
    expect(within(members).getAllByRole("row")).toHaveLength(6);
    expect(
      within(demo).getByRole("table", { name: "Budgets of demo in USD" }),
    ).toHaveTextContent("Compute40004");
    expect(screen.getByRole("region", { name: "other" })).toHaveTextContent(
      "Your role: Administrator, not a member",
    );
    expect(screen.getByRole("region", { name: "fresh" })).toHaveTextContent(
      "The project has no members.",
    );
    expect(
      screen.getByRole("form", { name: "Create a Project" }),
    ).toBeVisible();
    expect(
      within(demo).getByRole("form", { name: "Set an allocation of demo" }),
    ).toBeVisible();
    // The console renders no view of an agent or a service here.
    expect(screen.queryByRole("article")).toBeNull();
  });

  it("shows projects without any change when the registry is not administered", async () => {
    mockFetch({ "/api/administration": [answer(200, readOnly)] });
    show();
    expect(
      await screen.findByText(
        /takes projects, members and allocations from its configuration/,
      ),
    ).toBeVisible();
    expect(screen.queryByRole("form")).toBeNull();
    expect(screen.queryByRole("button", { name: /Review/ })).toBeNull();
    expect(screen.getByRole("region", { name: "demo" })).toBeVisible();
  });

  it("says that a person sees no project", async () => {
    mockFetch({
      "/api/administration": [
        answer(200, { ...readOnly, administration: true, projects: [] }),
      ],
    });
    show();
    expect(await screen.findByText(/You see no project here/)).toBeVisible();
  });

  it("shows the platform's effects and the exact operation and sends it once after the review settles", async () => {
    const fetchMock = mockFetch({
      "/api/administration": [answer(200, fixture), answer(200, fixture)],
      "/api/operations/proposals": [
        answer(200, { operation: allocation, effects: allocationEffects }),
      ],
      "/api/operations": [answer(200, { sequence: 0, outcome: "applied" })],
    });
    show();
    const demo = await reviewAllocation();
    expect(
      await within(demo).findByText(allocationEffects[0] ?? ""),
    ).toBeVisible();
    const review = within(demo).getByRole("region", {
      name: "Set Allocation",
    });
    expect(review).toHaveTextContent(
      '{ "kind": "allocation.set", "project": "demo", "category": "compute", "amount": "70" }',
    );
    expect(sent(fetchMock, "/api/operations/proposals")[0]?.[1]).toMatchObject({
      method: "POST",
      body: JSON.stringify(allocation),
      headers: { "X-Heartwood-CSRF": "csrf-1" },
    });
    // Other changes wait while the review is open.
    expect(
      screen.getByRole("button", { name: "Review creation" }),
    ).toBeDisabled();
    const confirm = within(review).getByRole("button", {
      name: "Set Allocation",
    });
    expect(confirm).toHaveAttribute("aria-disabled", "true");
    fireEvent.click(confirm);
    expect(sent(fetchMock, "/api/operations")).toHaveLength(0);
    await settle();
    fireEvent.click(confirm);
    fireEvent.click(confirm);
    expect(
      await screen.findByText("The compute allocation of demo is 70 USD."),
    ).toBeVisible();
    const operations = sent(fetchMock, "/api/operations");
    expect(operations).toHaveLength(1);
    expect(operations[0]?.[1]).toMatchObject({
      body: JSON.stringify(allocation),
    });
    expect(
      screen.getByRole("heading", { name: "Project Administration" }),
    ).toHaveFocus();
    await vi.waitFor(() =>
      expect(sent(fetchMock, "/api/administration")).toHaveLength(2),
    );
  });

  it("reviews a new project with the exact operation", async () => {
    const creation = {
      kind: "project.create",
      project: "trial",
      billing_attribution_ref: "grant-t",
      policy_ref: "policy-1",
    };
    const fetchMock = mockFetch({
      "/api/administration": [answer(200, fixture)],
      "/api/operations/proposals": [
        answer(200, {
          operation: creation,
          effects: ["Project trial is created without members."],
        }),
      ],
      "/api/operations": [answer(200, { sequence: 5, outcome: "applied" })],
    });
    show();
    const form = await screen.findByRole("form", { name: "Create a Project" });
    expect(
      within(form).getByRole("button", { name: "Review creation" }),
    ).toBeDisabled();
    fireEvent.change(within(form).getByLabelText("Project identifier"), {
      target: { value: " trial " },
    });
    fireEvent.change(within(form).getByLabelText("Billing attribution"), {
      target: { value: "grant-t" },
    });
    fireEvent.change(within(form).getByLabelText("Policy"), {
      target: { value: "policy-1" },
    });
    fireEvent.click(
      within(form).getByRole("button", { name: "Review creation" }),
    );
    expect(
      await screen.findByText("Project trial is created without members."),
    ).toBeVisible();
    const review = screen.getByRole("region", {
      name: "Create Project",
    });
    await settle();
    fireEvent.click(
      within(review).getByRole("button", { name: "Create Project" }),
    );
    expect(await screen.findByText("Project trial was created.")).toBeVisible();
    expect(sent(fetchMock, "/api/operations")[0]?.[1]).toMatchObject({
      body: JSON.stringify(creation),
    });
  });

  it("shows a refused proposal with the fresh sign-in and sends nothing", async () => {
    const fetchMock = mockFetch({
      "/api/administration": [answer(200, fixture)],
      "/api/operations/proposals": [
        answer(403, {
          error: "the change needs a sign-in within the last 900 seconds",
          code: "sign-in-not-recent",
          sign_in_url: "/oauth/sign-in?fresh=1",
        }),
      ],
    });
    show();
    const demo = await reviewAllocation();
    const alert = await within(demo).findByRole("alert");
    expect(alert).toHaveTextContent(
      "The platform refused the change: the change needs a sign-in within the last 900 seconds.",
    );
    expect(
      within(alert).getByRole("link", { name: "Sign in again" }),
    ).toHaveAttribute("href", "/oauth/sign-in?fresh=1");
    expect(
      within(demo).queryByRole("button", { name: "Set Allocation" }),
    ).toBeNull();
    fireEvent.click(within(demo).getByRole("button", { name: "Close" }));
    expect(sent(fetchMock, "/api/operations")).toHaveLength(0);
    expect(
      screen.getByRole("heading", { name: "Project Administration" }),
    ).toHaveFocus();
  });

  it("settles after the proposal arrives and again after a refresh changes it", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const initial = deferredAnswer();
    const replacement = deferredAnswer();
    const changed = structuredClone(fixture);
    const demoBudgets = changed.projects[0]?.budgets ?? [];
    for (const budget of demoBudgets)
      if (budget.category === "compute") budget.allocated = "55";
    const fetchMock = mockFetch({
      "/api/administration": [answer(200, fixture), answer(200, changed)],
      "/api/operations/proposals": [initial.response, replacement.response],
      "/api/operations": [answer(200, { sequence: 1, outcome: "applied" })],
    });
    show();
    const demo = await reviewAllocation();
    const clickConfirm = () =>
      fireEvent.click(
        within(demo).getByRole("button", { name: "Set Allocation" }),
      );

    await act(() => vi.advanceTimersByTimeAsync(650));
    await act(async () => {
      initial.resolve(
        answer(200, { operation: allocation, effects: allocationEffects }),
      );
      await initial.response;
    });
    expect(within(demo).getByText(allocationEffects[0] ?? "")).toBeVisible();
    clickConfirm();
    expect(sent(fetchMock, "/api/operations")).toHaveLength(0);

    await act(() => vi.advanceTimersByTimeAsync(steadyRefreshMilliseconds));
    expect(sent(fetchMock, "/api/operations/proposals")).toHaveLength(2);
    await act(() => vi.advanceTimersByTimeAsync(650));
    const effect = "The compute allocation of demo changes from 55 to 70 USD.";
    await act(async () => {
      replacement.resolve(
        answer(200, { operation: allocation, effects: [effect] }),
      );
      await replacement.response;
    });
    expect(within(demo).getByText(effect)).toBeVisible();
    clickConfirm();
    expect(sent(fetchMock, "/api/operations")).toHaveLength(0);

    await act(() => vi.advanceTimersByTimeAsync(650));
    clickConfirm();
    expect(
      await screen.findByText("The compute allocation of demo is 70 USD."),
    ).toBeVisible();
    expect(sent(fetchMock, "/api/operations")).toHaveLength(1);
  });

  it("closes a review when a refresh removes its project", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const remaining = {
      ...fixture,
      projects: fixture.projects.filter(
        (project) => project.project_id !== "demo",
      ),
    };
    const fetchMock = mockFetch({
      "/api/administration": [answer(200, fixture), answer(200, remaining)],
      "/api/operations/proposals": [
        answer(200, { operation: allocation, effects: allocationEffects }),
      ],
    });
    show();
    const form = await screen.findByRole("form", { name: "Create a Project" });
    for (const [label, value] of [
      ["Project identifier", "trial"],
      ["Billing attribution", "grant-t"],
      ["Policy", "policy-1"],
    ] as const)
      fireEvent.change(within(form).getByLabelText(label), {
        target: { value },
      });
    const create = within(form).getByRole("button", {
      name: "Review creation",
    });
    const demo = await reviewAllocation();
    await within(demo).findByText(allocationEffects[0] ?? "");
    await act(() => vi.advanceTimersByTimeAsync(steadyRefreshMilliseconds));
    expect(
      await screen.findByText("The platform no longer offers this change."),
    ).toHaveFocus();
    expect(screen.queryByRole("button", { name: "Set Allocation" })).toBeNull();
    expect(create).toBeDisabled();
    fireEvent.click(screen.getByRole("button", { name: "Close" }));
    expect(create).toBeEnabled();
    expect(sent(fetchMock, "/api/operations")).toHaveLength(0);
  });

  it("cannot confirm effects for a different operation", async () => {
    const fetchMock = mockFetch({
      "/api/administration": [answer(200, fixture)],
      "/api/operations/proposals": [
        answer(200, {
          operation: { ...allocation, amount: "80" },
          effects: allocationEffects,
        }),
      ],
    });
    show();
    const demo = await reviewAllocation();
    expect(await within(demo).findByRole("alert")).toHaveTextContent(
      "The platform did not return a proposal for this operation.",
    );
    expect(screen.queryByRole("button", { name: "Set Allocation" })).toBeNull();
    expect(sent(fetchMock, "/api/operations")).toHaveLength(0);
  });

  it.each([
    ["the control service is unavailable", 502, { error: "unavailable" }],
    ["the outcome is missing", 200, { sequence: 0 }],
    ["the outcome is not applied", 200, { sequence: 0, outcome: "failed" }],
    ["the sequence is missing", 200, { outcome: "applied" }],
    ["the sequence is a string", 200, { sequence: "0", outcome: "applied" }],
    ["the sequence is negative", 200, { sequence: -1, outcome: "applied" }],
    ["the sequence is fractional", 200, { sequence: 1.5, outcome: "applied" }],
    [
      "the sequence exceeds JavaScript's safe range",
      200,
      { sequence: Number.MAX_SAFE_INTEGER + 1, outcome: "applied" },
    ],
  ] as const)(
    "refreshes without replay when %s",
    async (_label, status, receipt) => {
      vi.useFakeTimers({ shouldAdvanceTime: true });
      const fetchMock = mockFetch({
        "/api/administration": [answer(200, fixture), answer(200, fixture)],
        "/api/operations/proposals": [
          answer(200, { operation: allocation, effects: allocationEffects }),
        ],
        "/api/operations": [answer(status, receipt)],
      });
      show();
      const demo = await reviewAllocation();
      await within(demo).findByText(allocationEffects[0] ?? "");
      const review = within(demo).getByRole("region", {
        name: "Set Allocation",
      });
      await act(() => vi.advanceTimersByTimeAsync(650));
      fireEvent.click(
        within(review).getByRole("button", { name: "Set Allocation" }),
      );
      expect(await within(review).findByRole("alert")).toHaveTextContent(
        "The console could not confirm the change. The list shows its outcome once it is refreshed.",
      );
      expect(
        within(review).queryByRole("button", { name: "Set Allocation" }),
      ).toBeNull();
      await vi.waitFor(() =>
        expect(sent(fetchMock, "/api/administration")).toHaveLength(2),
      );
      expect(
        screen.queryByText("The compute allocation of demo is 70 USD."),
      ).toBeNull();
      expect(sent(fetchMock, "/api/operations")).toHaveLength(1);
      expect(sent(fetchMock, "/api/operations/proposals")).toHaveLength(1);
    },
  );

  it("refuses an answer that is not an administration document", async () => {
    mockFetch({ "/api/administration": [answer(200, { projects: [] })] });
    show();
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "The projects could not be loaded. The console tries again.",
    );
  });
});
