/*
 * This source file is part of the Heartwood open-source project
 *
 * SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
 *
 * SPDX-License-Identifier: MIT
 */

import { act, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { requestPath } from "../test/projectionFixture";
import { decisionReceipt, requestsFixture } from "../test/requestsFixture";
import { changeTimeoutMilliseconds } from "./consoleApi";
import { ConsoleRequests } from "./ConsoleRequests";
import { staleText } from "./requestViews";
import { steadyRefreshMilliseconds } from "./useRefreshing";

const answer = (status: number, body: unknown): Response =>
  new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });

const fixture = requestsFixture();
const without = (request: number) => ({
  requests: fixture.requests.filter((item) => item.request !== request),
});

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

const sent = (fetchMock: ReturnType<typeof mockFetch>, path: string) =>
  fetchMock.mock.calls.filter(([input]) => requestPath(input) === path);

const settle = () =>
  act(() => new Promise((resolve) => window.setTimeout(resolve, 650)));

const show = () =>
  render(<ConsoleRequests csrfToken="csrf-1" onSignedOut={vi.fn()} />);

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

describe("ConsoleRequests", () => {
  it("says that no request waits for a decision", async () => {
    mockFetch({ "/api/requests": [answer(200, { requests: [] })] });
    show();
    expect(
      await screen.findByText("No request waits for your decision."),
    ).toBeVisible();
  });

  it("renders each request as a system view with its origin and effects", async () => {
    mockFetch({ "/api/requests": [answer(200, fixture)] });
    show();
    const allocation = await screen.findByRole("region", {
      name: "Allocation in demo",
    });
    const view = within(allocation).getByRole("article");
    expect(view).toHaveAttribute("data-origin", "system");
    expect(allocation).toHaveTextContent(
      "The compute allocation of demo changes from 40 to 60 USD.",
    );
    expect(allocation).toHaveTextContent("Agent in session 0000000000000001");
    expect(allocation).toHaveTextContent(
      "5f1c9a0e-2b7d-4c3e-9a61-0d2f4b6c8e10",
    );
    expect(allocation).toHaveTextContent("r1f0c2a4b6d8e0f1a2b3c4d5e6f708192");
    expect(
      within(allocation)
        .getAllByRole("button")
        .map((button) => button.textContent),
    ).toEqual(["Approve", "Deny"]);
    expect(
      screen.getByRole("region", { name: "Invitation in cohort" }),
    ).toHaveTextContent("Console");
    // The views are the console's own; nothing an agent or a service wrote renders.
    for (const article of screen.getAllByRole("article"))
      expect(article).toHaveAttribute("data-origin", "system");
  });

  it("offers only a denial of a stale request and says what changed", async () => {
    mockFetch({ "/api/requests": [answer(200, fixture)] });
    show();
    const role = await screen.findByRole("region", {
      name: "Member removal in demo",
    });
    expect(role).toHaveTextContent("Command line");
    expect(role).toHaveTextContent(
      "The registry changed since the request was submitted, so it can only be denied. Since then the member is now an owner.",
    );
    expect(
      within(role)
        .getAllByRole("button")
        .map((button) => button.textContent),
    ).toEqual(["Deny"]);
  });

  it("words a request that can no longer be applied", () => {
    const request = fixture.requests.find((item) => item.request === 12);
    if (request === undefined) throw new Error("the fixture lists request 12");
    expect(
      staleText({
        ...request,
        stale: true,
        current: { refused: "not a member of the project" },
      }),
    ).toBe(
      "The registry changed since the request was submitted, so it can only be denied. It can no longer be applied: not a member of the project.",
    );
  });

  it("shows the exact change and decision and sends it once after the review settles", async () => {
    const fetchMock = mockFetch({
      "/api/requests": [answer(200, fixture), answer(200, without(12))],
      "/api/requests/12/decision": [
        answer(200, decisionReceipt(12, "applied")),
      ],
    });
    show();
    const allocation = await screen.findByRole("region", {
      name: "Allocation in demo",
    });
    fireEvent.click(
      within(allocation).getByRole("button", { name: "Approve" }),
    );
    const review = within(allocation).getByRole("region", {
      name: "Approve Request",
    });
    expect(within(review).getByRole("heading")).toHaveFocus();
    expect(review).toHaveTextContent(
      "The compute allocation of demo changes from 40 to 60 USD.",
    );
    expect(review).toHaveTextContent(
      '{ "kind": "allocation.request", "project": "demo", "category": "compute", "amount": "60" }',
    );
    expect(review).toHaveTextContent("Decision sent for request 12");
    expect(review).toHaveTextContent('{ "decision": "approve" }');
    const confirm = within(review).getByRole("button", {
      name: "Approve Request",
    });
    expect(confirm).toHaveAttribute("aria-disabled", "true");
    fireEvent.click(confirm);
    expect(sent(fetchMock, "/api/requests/12/decision")).toHaveLength(0);
    await settle();
    fireEvent.click(confirm);
    fireEvent.click(confirm);
    expect(
      await screen.findByText(
        "Allocation in demo: The request was approved and applied.",
      ),
    ).toBeVisible();
    const decisions = sent(fetchMock, "/api/requests/12/decision");
    expect(decisions).toHaveLength(1);
    expect(decisions[0]?.[1]).toMatchObject({
      method: "POST",
      body: '{"decision":"approve"}',
      headers: { "X-Heartwood-CSRF": "csrf-1" },
    });
    expect(screen.getByRole("heading", { name: "Requests" })).toHaveFocus();
    // The decision asks for the list again, which no longer holds the request.
    await vi.waitFor(() =>
      expect(
        screen.queryByRole("region", { name: "Allocation in demo" }),
      ).toBeNull(),
    );
    expect(sent(fetchMock, "/api/requests")).toHaveLength(2);
    // The person's own decision is not reported as withdrawn by somebody else.
    expect(screen.queryByText(/no longer waits/)).toBeNull();
  });

  it("describes a denial before it is sent", async () => {
    mockFetch({ "/api/requests": [answer(200, fixture)] });
    show();
    const role = await screen.findByRole("region", {
      name: "Member removal in demo",
    });
    fireEvent.click(within(role).getByRole("button", { name: "Deny" }));
    const review = within(role).getByRole("region", { name: "Deny Request" });
    expect(review).toHaveTextContent(
      "The request is denied, and nothing changes.",
    );
    expect(review).toHaveTextContent('{ "decision": "deny" }');
  });

  it("shows an approved invitation's code once", async () => {
    mockFetch({
      "/api/requests": [answer(200, fixture), answer(200, without(14))],
      "/api/requests/14/decision": [
        answer(200, {
          ...decisionReceipt(14, "applied"),
          invitation: {
            id: "0123456789abcdef",
            code: "synthetic-invitation-code",
            expires_at: "2026-12-14T09:30:00+00:00",
          },
        }),
      ],
    });
    show();
    const invitation = await screen.findByRole("region", {
      name: "Invitation in cohort",
    });
    fireEvent.click(
      within(invitation).getByRole("button", { name: "Approve" }),
    );
    await settle();
    fireEvent.click(
      within(invitation).getByRole("button", { name: "Approve Request" }),
    );
    const code = await screen.findByRole("region", { name: "Invitation Code" });
    expect(code).toHaveTextContent("synthetic-invitation-code");
    expect(within(code).getByRole("heading")).toHaveFocus();
    fireEvent.click(within(code).getByRole("button", { name: "Close" }));
    expect(screen.queryByText("synthetic-invitation-code")).toBeNull();
    expect(screen.getByRole("heading", { name: "Requests" })).toHaveFocus();
  });

  it.each([
    ["a connection that failed", new Error("offline")],
    [
      "the console's report of an unanswered control service",
      answer(502, { error: "the control service is unavailable" }),
    ],
  ])(
    "sends an invitation approval no second time after %s",
    async (_, lostAnswer) => {
      vi.useFakeTimers({ shouldAdvanceTime: true });
      const fetchMock = mockFetch({
        "/api/requests": [answer(200, fixture), answer(200, without(14))],
        "/api/requests/14/decision": [lostAnswer],
      });
      show();
      const invitation = await screen.findByRole("region", {
        name: "Invitation in cohort",
      });
      fireEvent.click(
        within(invitation).getByRole("button", { name: "Approve" }),
      );
      await act(() => vi.advanceTimersByTimeAsync(650));
      fireEvent.click(
        within(invitation).getByRole("button", { name: "Approve Request" }),
      );
      const alert = await screen.findByRole("alert");
      expect(alert).toHaveTextContent(
        "Invitation in cohort: the console could not confirm the approval. The invitation may have been issued, and its code is not shown again, so the console does not send the approval again.",
      );
      expect(within(alert).getByText(/could not confirm/)).toHaveFocus();
      expect(
        screen.queryByRole("button", { name: "Approve Request" }),
      ).toBeNull();
      // The notice stays when the applied request leaves the list.
      await vi.waitFor(() =>
        expect(
          screen.queryByRole("region", { name: "Invitation in cohort" }),
        ).toBeNull(),
      );
      expect(screen.getByRole("alert")).toHaveTextContent(
        "The invitation may have been issued",
      );
      expect(screen.queryByText(/no longer waits/)).toBeNull();
      expect(sent(fetchMock, "/api/requests/14/decision")).toHaveLength(1);
      // The lost answer asked for the list again at once.
      expect(sent(fetchMock, "/api/requests")).toHaveLength(2);
      fireEvent.click(
        within(screen.getByRole("alert")).getByRole("button", {
          name: "Close",
        }),
      );
      expect(screen.queryByRole("alert")).toBeNull();
      expect(screen.getByRole("heading", { name: "Requests" })).toHaveFocus();
    },
  );

  it("keeps an invitation code shown through a later decision", async () => {
    mockFetch({
      "/api/requests": [
        answer(200, fixture),
        answer(200, without(14)),
        answer(200, { requests: [] }),
      ],
      "/api/requests/14/decision": [
        answer(200, {
          ...decisionReceipt(14, "applied"),
          invitation: {
            id: "0123456789abcdef",
            code: "synthetic-invitation-code",
            expires_at: "2026-12-14T09:30:00+00:00",
          },
        }),
      ],
      "/api/requests/12/decision": [answer(200, decisionReceipt(12, "denied"))],
    });
    show();
    const invitation = await screen.findByRole("region", {
      name: "Invitation in cohort",
    });
    fireEvent.click(
      within(invitation).getByRole("button", { name: "Approve" }),
    );
    await settle();
    fireEvent.click(
      within(invitation).getByRole("button", { name: "Approve Request" }),
    );
    const code = await screen.findByRole("region", { name: "Invitation Code" });
    expect(code).toHaveTextContent(
      "Invitation in cohort: the invitation was issued.",
    );
    expect(code).toHaveTextContent(
      "after signing in with the email address the invitation is bound to.",
    );
    const allocation = await screen.findByRole("region", {
      name: "Allocation in demo",
    });
    fireEvent.click(within(allocation).getByRole("button", { name: "Deny" }));
    await settle();
    fireEvent.click(
      within(allocation).getByRole("button", { name: "Deny Request" }),
    );
    expect(
      await screen.findByText("Allocation in demo: The request was denied."),
    ).toBeVisible();
    expect(screen.getByText("synthetic-invitation-code")).toBeVisible();
  });

  it("asks for the list again after a refusal", async () => {
    const fetchMock = mockFetch({
      "/api/requests": [answer(200, fixture), answer(200, without(12))],
      "/api/requests/12/decision": [
        answer(409, { error: "the request is applied" }),
      ],
    });
    show();
    const allocation = await screen.findByRole("region", {
      name: "Allocation in demo",
    });
    fireEvent.click(
      within(allocation).getByRole("button", { name: "Approve" }),
    );
    await settle();
    fireEvent.click(
      within(allocation).getByRole("button", { name: "Approve Request" }),
    );
    expect(
      await screen.findByText(
        /Allocation in demo no longer waits for a decision\. It was decided, withdrawn by its requester or expired\./,
      ),
    ).toBeVisible();
    expect(sent(fetchMock, "/api/requests")).toHaveLength(2);
  });

  it("says that a person who no longer decides a request may only deny it", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const demoted = {
      requests: fixture.requests.map((item) =>
        item.request === 12 ? { ...item, decisions: ["deny" as const] } : item,
      ),
    };
    mockFetch({
      "/api/requests": [answer(200, fixture), answer(200, demoted)],
    });
    show();
    const allocation = await screen.findByRole("region", {
      name: "Allocation in demo",
    });
    fireEvent.click(
      within(allocation).getByRole("button", { name: "Approve" }),
    );
    await act(() => vi.advanceTimersByTimeAsync(steadyRefreshMilliseconds));
    expect(
      await within(allocation).findByText(
        "You no longer decide this request, so it can only be denied.",
      ),
    ).toHaveFocus();
  });

  it("drops a lost approval's notice once a later approval of the request arrives", async () => {
    mockFetch({
      "/api/requests": [
        answer(200, fixture),
        answer(200, fixture),
        answer(200, without(14)),
      ],
      "/api/requests/14/decision": [
        answer(502, { error: "the control service is unavailable" }),
        answer(200, {
          ...decisionReceipt(14, "applied"),
          invitation: {
            id: "0123456789abcdef",
            code: "synthetic-invitation-code",
            expires_at: "2026-12-14T09:30:00+00:00",
          },
        }),
      ],
    });
    show();
    const invitation = await screen.findByRole("region", {
      name: "Invitation in cohort",
    });
    fireEvent.click(
      within(invitation).getByRole("button", { name: "Approve" }),
    );
    await settle();
    fireEvent.click(
      within(invitation).getByRole("button", { name: "Approve Request" }),
    );
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "The invitation may have been issued",
    );
    // The list asked again still holds the request, so it was not applied.
    const again = await screen.findByRole("region", {
      name: "Invitation in cohort",
    });
    fireEvent.click(within(again).getByRole("button", { name: "Approve" }));
    await settle();
    fireEvent.click(
      within(again).getByRole("button", { name: "Approve Request" }),
    );
    expect(
      await screen.findByRole("region", { name: "Invitation Code" }),
    ).toHaveTextContent("synthetic-invitation-code");
    expect(
      screen.queryByText(/The invitation may have been issued/),
    ).toBeNull();
  });

  it.each([
    { ...decisionReceipt(14, "applied"), request: 12 },
    { ...decisionReceipt(14, "applied"), operation_id: "another-operation" },
    decisionReceipt(14, "denied"),
  ])(
    "withholds an invitation code when the approval receipt does not confirm this request",
    async (receipt) => {
      const fetchMock = mockFetch({
        "/api/requests": [answer(200, fixture), answer(200, fixture)],
        "/api/requests/14/decision": [
          answer(200, {
            ...receipt,
            invitation: {
              id: "0123456789abcdef",
              code: "synthetic-unconfirmed-code",
              expires_at: "2026-12-14T09:30:00+00:00",
            },
          }),
        ],
      });
      show();
      const invitation = await screen.findByRole("region", {
        name: "Invitation in cohort",
      });
      fireEvent.click(
        within(invitation).getByRole("button", { name: "Approve" }),
      );
      await settle();
      const confirm = within(invitation).getByRole("button", {
        name: "Approve Request",
      });
      fireEvent.click(confirm);
      await screen.findByText(/The invitation may have been issued/);
      fireEvent.click(confirm);
      expect(screen.queryByText("synthetic-unconfirmed-code")).toBeNull();
      expect(sent(fetchMock, "/api/requests/14/decision")).toHaveLength(1);
    },
  );

  it("reports pending session revocation after approving a member removal", async () => {
    const removable = {
      requests: fixture.requests.map((item) =>
        item.request === 15 ?
          { ...item, stale: false, current: null, decisions: ["approve"] }
        : item,
      ),
    };
    mockFetch({
      "/api/requests": [answer(200, removable), answer(200, without(15))],
      "/api/requests/15/decision": [
        answer(200, { ...decisionReceipt(15, "applied"), revoked: false }),
      ],
    });
    show();
    const request = await screen.findByRole("region", {
      name: "Member removal in demo",
    });
    fireEvent.click(within(request).getByRole("button", { name: "Approve" }));
    await settle();
    fireEvent.click(
      within(request).getByRole("button", { name: "Approve Request" }),
    );
    expect(
      await screen.findByText(
        /The member was removed. Session revocation is still pending/,
      ),
    ).toBeVisible();
  });

  it("treats an approved invitation without a code as lost", async () => {
    mockFetch({
      "/api/requests": [answer(200, fixture), answer(200, without(14))],
      "/api/requests/14/decision": [
        answer(200, decisionReceipt(14, "applied")),
      ],
    });
    show();
    const invitation = await screen.findByRole("region", {
      name: "Invitation in cohort",
    });
    fireEvent.click(
      within(invitation).getByRole("button", { name: "Approve" }),
    );
    await settle();
    fireEvent.click(
      within(invitation).getByRole("button", { name: "Approve Request" }),
    );
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "The invitation may have been issued, and its code is not shown again",
    );
    expect(
      screen.queryByRole("region", { name: "Invitation Code" }),
    ).toBeNull();
  });

  it("clears the outcome of an earlier decision when a later answer is lost", async () => {
    mockFetch({
      "/api/requests": [
        answer(200, fixture),
        answer(200, without(15)),
        answer(200, without(15)),
      ],
      "/api/requests/15/decision": [answer(200, decisionReceipt(15, "denied"))],
      "/api/requests/12/decision": [new Error("offline")],
    });
    show();
    const removal = await screen.findByRole("region", {
      name: "Member removal in demo",
    });
    fireEvent.click(within(removal).getByRole("button", { name: "Deny" }));
    await settle();
    fireEvent.click(
      within(removal).getByRole("button", { name: "Deny Request" }),
    );
    expect(
      await screen.findByText(
        "Member removal in demo: The request was denied.",
      ),
    ).toBeVisible();
    const allocation = screen.getByRole("region", {
      name: "Allocation in demo",
    });
    fireEvent.click(within(allocation).getByRole("button", { name: "Deny" }));
    await settle();
    fireEvent.click(
      within(allocation).getByRole("button", { name: "Deny Request" }),
    );
    expect(await within(allocation).findByRole("alert")).toBeVisible();
    expect(screen.queryByText(/The request was denied\./)).toBeNull();
  });

  it("keeps one review open at a time", async () => {
    mockFetch({ "/api/requests": [answer(200, fixture)] });
    show();
    const allocation = await screen.findByRole("region", {
      name: "Allocation in demo",
    });
    const invitation = screen.getByRole("region", {
      name: "Invitation in cohort",
    });
    fireEvent.click(
      within(allocation).getByRole("button", { name: "Approve" }),
    );
    for (const name of ["Approve", "Deny"])
      expect(within(invitation).getByRole("button", { name })).toBeDisabled();
    fireEvent.click(within(allocation).getByRole("button", { name: "Cancel" }));
    for (const name of ["Approve", "Deny"])
      expect(within(invitation).getByRole("button", { name })).toBeEnabled();
  });

  it("says why a request that owners decide can only be denied", async () => {
    const owners = {
      requests: fixture.requests.map((item) =>
        item.request === 14 || item.request === 12 ?
          { ...item, decisions: ["deny" as const] }
        : item,
      ),
    };
    mockFetch({ "/api/requests": [answer(200, owners)] });
    show();
    const invitation = await screen.findByRole("region", {
      name: "Invitation in cohort",
    });
    expect(invitation).toHaveTextContent(
      "The project's owners decide this request, so you can only deny it.",
    );
    expect(
      screen.getByRole("region", { name: "Allocation in demo" }),
    ).toHaveTextContent(
      "Administrators decide this request, so you can only deny it.",
    );
    expect(
      within(invitation)
        .getAllByRole("button")
        .map((button) => button.textContent),
    ).toEqual(["Deny"]);
  });

  it("asks before the page is left while an invitation code is shown", async () => {
    mockFetch({
      "/api/requests": [answer(200, fixture), answer(200, without(14))],
      "/api/requests/14/decision": [
        answer(200, {
          ...decisionReceipt(14, "applied"),
          invitation: {
            id: "0123456789abcdef",
            code: "synthetic-invitation-code",
            expires_at: "2026-12-14T09:30:00+00:00",
          },
        }),
      ],
    });
    const { container } = show();
    const leave = () => {
      const event = new Event("beforeunload", { cancelable: true });
      window.dispatchEvent(event);
      return event.defaultPrevented;
    };
    const invitation = await screen.findByRole("region", {
      name: "Invitation in cohort",
    });
    expect(leave()).toBe(false);
    fireEvent.click(
      within(invitation).getByRole("button", { name: "Approve" }),
    );
    await settle();
    let guardedWhenShown: boolean | undefined;
    const observer = new MutationObserver(() => {
      if (!screen.queryByRole("region", { name: "Invitation Code" })) return;
      guardedWhenShown = leave();
      observer.disconnect();
    });
    observer.observe(container, { childList: true, subtree: true });
    fireEvent.click(
      within(invitation).getByRole("button", { name: "Approve Request" }),
    );
    const code = await screen
      .findByRole("region", { name: "Invitation Code" })
      .finally(() => observer.disconnect());
    expect(code).toHaveTextContent(
      "Signing out, leaving or reloading this page removes the code",
    );
    expect(guardedWhenShown).toBe(true);
    fireEvent.click(within(code).getByRole("button", { name: "Close" }));
    expect(leave()).toBe(false);
  });

  it("counts a decision without an answer in time as lost", async () => {
    const controller = new AbortController();
    const timeout = vi
      .spyOn(AbortSignal, "timeout")
      .mockReturnValue(controller.signal);
    const fetchMock = vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
      if (requestPath(input) === "/api/requests")
        return Promise.resolve(answer(200, fixture));
      // The connection hangs until the page gives up.
      return new Promise<Response>((_, reject) => {
        init?.signal?.addEventListener("abort", () => {
          reject(new DOMException("timed out", "TimeoutError"));
        });
      });
    });
    vi.stubGlobal("fetch", fetchMock);
    show();
    const allocation = await screen.findByRole("region", {
      name: "Allocation in demo",
    });
    fireEvent.click(within(allocation).getByRole("button", { name: "Deny" }));
    await settle();
    fireEvent.click(
      within(allocation).getByRole("button", { name: "Deny Request" }),
    );
    expect(timeout).toHaveBeenCalledWith(changeTimeoutMilliseconds);
    expect(changeTimeoutMilliseconds).toBeGreaterThan(60000);
    expect(changeTimeoutMilliseconds).toBeLessThan(90000);
    // The review waits for the answer and holds the other requests.
    expect(
      within(
        screen.getByRole("region", { name: "Invitation in cohort" }),
      ).getByRole("button", { name: "Approve" }),
    ).toBeDisabled();
    act(() => {
      controller.abort();
    });
    expect(await within(allocation).findByRole("alert")).toHaveTextContent(
      "The console could not confirm the decision.",
    );
    // The review may be closed again, which releases the other requests.
    fireEvent.click(within(allocation).getByRole("button", { name: "Close" }));
    expect(
      within(
        screen.getByRole("region", { name: "Invitation in cohort" }),
      ).getByRole("button", { name: "Approve" }),
    ).toBeEnabled();
  });

  it("freezes the review after a lost answer", async () => {
    mockFetch({
      "/api/requests": [answer(200, fixture)],
      "/api/requests/12/decision": [new Error("offline")],
    });
    show();
    const allocation = await screen.findByRole("region", {
      name: "Allocation in demo",
    });
    fireEvent.click(within(allocation).getByRole("button", { name: "Deny" }));
    await settle();
    fireEvent.click(
      within(allocation).getByRole("button", { name: "Deny Request" }),
    );
    expect(await within(allocation).findByRole("alert")).toHaveTextContent(
      "The console could not confirm the decision. The list shows its outcome once it is refreshed.",
    );
    expect(
      within(allocation).queryByRole("button", { name: "Deny Request" }),
    ).toBeNull();
  });

  it("shows a refusal for an old sign-in with the fresh sign-in", async () => {
    mockFetch({
      "/api/requests": [answer(200, fixture)],
      "/api/requests/12/decision": [
        answer(403, {
          error: "the change needs a sign-in within the last 900 seconds",
          code: "sign-in-not-recent",
          sign_in_url: "/oauth/sign-in?fresh=1",
        }),
      ],
    });
    show();
    const allocation = await screen.findByRole("region", {
      name: "Allocation in demo",
    });
    fireEvent.click(
      within(allocation).getByRole("button", { name: "Approve" }),
    );
    await settle();
    fireEvent.click(
      within(allocation).getByRole("button", { name: "Approve Request" }),
    );
    const alert = await within(allocation).findByRole("alert");
    expect(alert).toHaveTextContent(
      "The platform refused the decision: the change needs a sign-in within the last 900 seconds.",
    );
    expect(
      within(alert).getByRole("link", { name: "Sign in again" }),
    ).toHaveAttribute("href", "/oauth/sign-in?fresh=1");
  });

  it("says so when a request leaves the list during its review", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    mockFetch({
      "/api/requests": [answer(200, fixture), answer(200, without(12))],
    });
    show();
    const allocation = await screen.findByRole("region", {
      name: "Allocation in demo",
    });
    fireEvent.click(
      within(allocation).getByRole("button", { name: "Approve" }),
    );
    await act(() => vi.advanceTimersByTimeAsync(steadyRefreshMilliseconds));
    expect(
      await screen.findByText(
        /Allocation in demo no longer waits for a decision\. It was decided, withdrawn by its requester or expired\./,
      ),
    ).toHaveFocus();
    // The other requests wait until the message is closed.
    const invitation = screen.getByRole("region", {
      name: "Invitation in cohort",
    });
    expect(
      within(invitation).getByRole("button", { name: "Approve" }),
    ).toBeDisabled();
    fireEvent.click(screen.getByRole("button", { name: "Close" }));
    expect(screen.getByRole("heading", { name: "Requests" })).toHaveFocus();
    expect(
      within(invitation).getByRole("button", { name: "Approve" }),
    ).toBeEnabled();
  });

  it("releases the other requests when a reviewed request returns to the list", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    mockFetch({
      "/api/requests": [
        answer(200, fixture),
        answer(200, without(12)),
        answer(200, fixture),
      ],
    });
    show();
    const allocation = await screen.findByRole("region", {
      name: "Allocation in demo",
    });
    fireEvent.click(
      within(allocation).getByRole("button", { name: "Approve" }),
    );
    await act(() => vi.advanceTimersByTimeAsync(steadyRefreshMilliseconds));
    expect(await screen.findByText(/no longer waits/)).toBeVisible();
    await act(() => vi.advanceTimersByTimeAsync(steadyRefreshMilliseconds));
    await vi.waitFor(() =>
      expect(screen.queryByText(/no longer waits/)).toBeNull(),
    );
    const invitation = screen.getByRole("region", {
      name: "Invitation in cohort",
    });
    expect(
      within(invitation).getByRole("button", { name: "Approve" }),
    ).toBeEnabled();
  });

  it("holds the other requests while a decision is on its way", async () => {
    mockFetch({ "/api/requests": [answer(200, fixture)] });
    show();
    const allocation = await screen.findByRole("region", {
      name: "Allocation in demo",
    });
    fireEvent.click(within(allocation).getByRole("button", { name: "Deny" }));
    await settle();
    // The decision has no answer yet.
    fireEvent.click(
      within(allocation).getByRole("button", { name: "Deny Request" }),
    );
    const removal = screen.getByRole("region", {
      name: "Member removal in demo",
    });
    expect(
      within(removal).getByRole("button", { name: "Deny" }),
    ).toBeDisabled();
  });

  it("withdraws an approval whose request turned stale during its review", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const stale = {
      requests: fixture.requests.map((item) =>
        item.request === 12 ?
          {
            ...item,
            stale: true,
            current: { ...item.basis, allocated: "55" },
            decisions: ["deny" as const],
          }
        : item,
      ),
    };
    mockFetch({
      "/api/requests": [answer(200, fixture), answer(200, stale)],
    });
    show();
    const allocation = await screen.findByRole("region", {
      name: "Allocation in demo",
    });
    fireEvent.click(
      within(allocation).getByRole("button", { name: "Approve" }),
    );
    await act(() => vi.advanceTimersByTimeAsync(steadyRefreshMilliseconds));
    expect(
      await within(allocation).findByText(
        "The registry changed since the request was submitted, so it can only be denied.",
        { selector: "p[tabindex]" },
      ),
    ).toHaveFocus();
    expect(allocation).toHaveTextContent(
      "Since then the allocation is now 55.",
    );
    expect(
      within(allocation).queryByRole("button", { name: "Approve Request" }),
    ).toBeNull();
  });

  it("asks again every 30 seconds, and nothing while the tab is hidden", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const fetchMock = mockFetch({
      "/api/requests": [
        answer(200, fixture),
        answer(200, fixture),
        answer(200, fixture),
      ],
    });
    show();
    await screen.findByRole("region", { name: "Allocation in demo" });
    await act(() =>
      vi.advanceTimersByTimeAsync(steadyRefreshMilliseconds - 100),
    );
    expect(sent(fetchMock, "/api/requests")).toHaveLength(1);
    await act(() => vi.advanceTimersByTimeAsync(200));
    expect(sent(fetchMock, "/api/requests")).toHaveLength(2);
    vi.spyOn(document, "hidden", "get").mockReturnValue(true);
    act(() => {
      document.dispatchEvent(new Event("visibilitychange"));
    });
    await act(() => vi.advanceTimersByTimeAsync(steadyRefreshMilliseconds * 3));
    expect(sent(fetchMock, "/api/requests")).toHaveLength(2);
    vi.spyOn(document, "hidden", "get").mockReturnValue(false);
    act(() => {
      document.dispatchEvent(new Event("visibilitychange"));
    });
    await act(() => vi.advanceTimersByTimeAsync(10));
    expect(sent(fetchMock, "/api/requests")).toHaveLength(3);
  });

  it("refuses an answer that is not a list of requests", async () => {
    mockFetch({ "/api/requests": [answer(200, { requests: [{}] })] });
    show();
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "The requests could not be loaded. The console tries again.",
    );
  });

  it("signs out when the console no longer knows the session", async () => {
    mockFetch({ "/api/requests": [answer(401, { error: "not signed in" })] });
    const onSignedOut = vi.fn();
    render(<ConsoleRequests csrfToken="csrf-1" onSignedOut={onSignedOut} />);
    await vi.waitFor(() => expect(onSignedOut).toHaveBeenCalled());
  });
});
