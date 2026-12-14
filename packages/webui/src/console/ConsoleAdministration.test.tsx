/*
 * This source file is part of the Heartwood open-source project
 *
 * SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
 *
 * SPDX-License-Identifier: MIT
 */

import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  administrationFixture,
  memberAdministrationFixture,
  otherInvitation,
  otherMember,
  ownInvitation,
  requestPath,
} from "../test/projectionFixture";
import { requestsFixture } from "../test/requestsFixture";
import { ConsoleAdministration } from "./ConsoleAdministration";
import { steadyRefreshMilliseconds } from "./useRefreshing";

const proposal_sha256 = "a".repeat(64);
const reviewFields = { proposal_sha256, valid_until: "2099-01-01T00:00:00Z" };
const confirmation = (operation: unknown) => ({ operation, proposal_sha256 });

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
  answers: Record<
    string,
    Array<Response | Error | Promise<Response> | ((body: unknown) => Response)>
  >,
) => {
  const fetchMock = vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
    const path = requestPath(input);
    const next = answers[path]?.shift();
    if (next === undefined) return new Promise<Response>(() => undefined);
    if (next instanceof Error) return Promise.reject(next);
    if (typeof next === "function") {
      const body: unknown =
        typeof init?.body === "string" ? JSON.parse(init.body) : null;
      return Promise.resolve(next(body));
    }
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
        answer(200, {
          ...reviewFields,
          operation: allocation,
          effects: allocationEffects,
        }),
      ],
      "/api/operations": [
        answer(200, { proposal_sha256, sequence: 0, outcome: "applied" }),
      ],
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
      body: JSON.stringify(confirmation(allocation)),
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
          ...reviewFields,
          operation: creation,
          effects: ["Project trial is created without members."],
        }),
      ],
      "/api/operations": [
        answer(200, { proposal_sha256, sequence: 5, outcome: "applied" }),
      ],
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
      body: JSON.stringify(confirmation(creation)),
    });
  });

  it("shows a refused proposal with the fresh sign-in and sends nothing", async () => {
    const fetchMock = mockFetch({
      "/api/administration": [answer(200, fixture)],
      "/api/operations/proposals": [
        answer(403, {
          error: "the change needs a sign-in within the last 900 seconds",
          code: "sign-in-not-recent",
          sign_in_url: window.location.origin + "/oauth/sign-in?fresh=1",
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
    const updatedDigest = "b".repeat(64);
    const initial = deferredAnswer();
    const replacement = deferredAnswer();
    const changed = structuredClone(fixture);
    const demoBudgets = changed.projects[0]?.budgets ?? [];
    for (const budget of demoBudgets)
      if (budget.category === "compute") budget.allocated = "55";
    const fetchMock = mockFetch({
      "/api/administration": [answer(200, fixture), answer(200, changed)],
      "/api/operations/proposals": [initial.response, replacement.response],
      "/api/operations": [
        answer(200, {
          proposal_sha256: updatedDigest,
          sequence: 1,
          outcome: "applied",
        }),
      ],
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
        answer(200, {
          ...reviewFields,
          operation: allocation,
          effects: allocationEffects,
        }),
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
        answer(200, {
          ...reviewFields,
          operation: allocation,
          proposal_sha256: updatedDigest,
          effects: [effect],
        }),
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
    const posts = sent(fetchMock, "/api/operations");
    expect(posts).toHaveLength(1);
    expect(posts[0]?.[1]?.body).toBe(
      JSON.stringify({ operation: allocation, proposal_sha256: updatedDigest }),
    );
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
        answer(200, {
          ...reviewFields,
          operation: allocation,
          effects: allocationEffects,
        }),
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
          ...reviewFields,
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
    [
      "the digest differs",
      200,
      { proposal_sha256: "b".repeat(64), sequence: 0, outcome: "applied" },
    ],
    ["the digest is missing", 200, { sequence: 0, outcome: "applied" }],
    ["the outcome is missing", 200, { proposal_sha256, sequence: 0 }],
    [
      "the outcome is not applied",
      200,
      { proposal_sha256, sequence: 0, outcome: "failed" },
    ],
    ["the sequence is missing", 200, { outcome: "applied" }],
    [
      "the sequence is a string",
      200,
      { proposal_sha256, sequence: "0", outcome: "applied" },
    ],
    ["the sequence is negative", 200, { sequence: -1, outcome: "applied" }],
    [
      "the sequence is fractional",
      200,
      { proposal_sha256, sequence: 1.5, outcome: "applied" },
    ],
    [
      "the sequence exceeds JavaScript's safe range",
      200,
      {
        proposal_sha256,
        sequence: Number.MAX_SAFE_INTEGER + 1,
        outcome: "applied",
      },
    ],
  ] as const)(
    "refreshes without replay when %s",
    async (_label, status, receipt) => {
      vi.useFakeTimers({ shouldAdvanceTime: true });
      const fetchMock = mockFetch({
        "/api/administration": [answer(200, fixture), answer(200, fixture)],
        "/api/operations/proposals": [
          answer(200, {
            ...reviewFields,
            operation: allocation,
            effects: allocationEffects,
          }),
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

describe("member administration", () => {
  const members = memberAdministrationFixture();
  const replacement = {
    kind: "invitation.replace",
    project: "demo",
    invitation: ownInvitation,
  };
  const invite = {
    kind: "member.invite",
    project: "demo",
    role: "researcher",
    email: "named@example.test",
  };
  const codeReceipt = {
    proposal_sha256,
    sequence: 7,
    outcome: "applied",
    invitation: {
      id: ownInvitation,
      code: "example-one-time-code",
      expires_at: "2026-12-18T09:12:00Z",
    },
  };
  const [allocationRequest] = requestsFixture().requests;
  if (allocationRequest === undefined)
    throw new Error("Missing allocation request fixture");
  const waiting = {
    ...allocationRequest,
    requester: members.researcher,
    state: "waiting",
    decisions: [],
  };

  it("requires a named recipient and shows the issued code once, across a list refresh", async () => {
    const fetchMock = mockFetch({
      "/api/administration": [
        answer(200, { ...members, administrator: false }),
        answer(200, { ...members, administrator: false }),
      ],
      "/api/operations/proposals": [
        answer(200, {
          ...reviewFields,
          operation: invite,
          effects: ["Issue the named invitation."],
        }),
      ],
      "/api/operations": [answer(200, codeReceipt)],
    });
    show();
    const form = await screen.findByRole("form", { name: "Invite a Member" });
    const start = within(form).getByRole("button", {
      name: "Review invitation",
    });
    expect(start).toBeDisabled();
    fireEvent.change(within(form).getByLabelText("Recipient email"), {
      target: { value: invite.email },
    });
    fireEvent.click(start);
    const effect = await screen.findByText("Issue the named invitation.");
    expect(effect).toBeVisible();
    expect(screen.queryByText(codeReceipt.invitation.code)).toBeNull();
    await settle();
    fireEvent.click(screen.getByRole("button", { name: "Invite Member" }));
    const code = await screen.findByRole("region", { name: "Invitation Code" });
    expect(code).toHaveTextContent(codeReceipt.invitation.code);
    expect(sent(fetchMock, "/api/operations")[0]?.[1]).toMatchObject({
      body: JSON.stringify(confirmation(invite)),
    });
    expect(
      screen.queryByRole("button", { name: /Stop Session for/ }),
    ).toBeNull();
    expect(screen.queryByText("Session exists")).toBeNull();
    expect(
      screen.queryByRole("button", {
        name: `Replace code for invitation ${otherInvitation}`,
      }),
    ).toBeNull();
    fireEvent.click(within(code).getByRole("button", { name: "Close" }));
    expect(screen.queryByText(codeReceipt.invitation.code)).toBeNull();
  });

  it("leaves a lost replacement closed to confirmation even when its offer is withdrawn", async () => {
    const refreshed = {
      ...members,
      projects: members.projects.map((project) => ({
        ...project,
        invitations: [],
      })),
    };
    const fetchMock = mockFetch({
      "/api/administration": [answer(200, members), answer(200, refreshed)],
      "/api/operations/proposals": [
        answer(200, {
          ...reviewFields,
          operation: replacement,
          effects: ["Replace the code and invalidate the old one."],
        }),
      ],
      "/api/operations": [new Error("connection lost")],
    });
    show();
    fireEvent.click(
      await screen.findByRole("button", {
        name: `Replace code for invitation ${ownInvitation}`,
      }),
    );
    await screen.findByText("Replace the code and invalidate the old one.");
    await settle();
    const confirm = screen.getByRole("button", {
      name: "Replace Code",
    });
    fireEvent.click(confirm);
    fireEvent.click(confirm);
    expect(
      await screen.findByText(/The invitation may have changed/),
    ).toBeVisible();
    expect(screen.queryByRole("button", { name: "Replace Code" })).toBeNull();
    expect(sent(fetchMock, "/api/operations")).toHaveLength(1);
  });

  it.each([
    [
      `Change to Researcher for ${otherMember}`,
      "Change Role",
      {
        kind: "role.set",
        project: "demo",
        researcher: otherMember,
        role: "researcher",
      },
    ],
    [
      `Remove Member for ${otherMember}`,
      "Remove Member",
      { kind: "member.remove", project: "demo", researcher: otherMember },
    ],
    [
      `Revoke invitation ${otherInvitation}`,
      "Revoke Invitation",
      {
        kind: "invitation.revoke",
        project: "demo",
        invitation: otherInvitation,
      },
    ],
  ])(
    "reviews %s as the exact offered change",
    async (label, title, operation) => {
      const fetchMock = mockFetch({
        "/api/administration": [answer(200, members)],
        "/api/operations/proposals": [
          answer(200, {
            ...reviewFields,
            operation,
            effects: ["Apply the named change."],
          }),
        ],
        "/api/operations": [
          answer(200, {
            proposal_sha256,
            sequence: 8,
            outcome: "applied",
            revoked: true,
          }),
        ],
      });
      show();
      fireEvent.click(await screen.findByRole("button", { name: label }));
      await screen.findByText("Apply the named change.");
      const review = screen.getByRole("region", { name: title });
      await settle();
      fireEvent.click(within(review).getByRole("button", { name: title }));
      await waitFor(() => expect(review).not.toBeInTheDocument());
      await vi.waitFor(() =>
        expect(sent(fetchMock, "/api/operations")[0]?.[1]).toMatchObject({
          body: JSON.stringify(confirmation(operation)),
        }),
      );
    },
  );

  it("withholds a replacement code when the receipt names another invitation", async () => {
    const fetchMock = mockFetch({
      "/api/administration": [answer(200, members), answer(200, members)],
      "/api/operations/proposals": [
        answer(200, {
          ...reviewFields,
          operation: replacement,
          effects: ["Rotate the code."],
        }),
      ],
      "/api/operations": [
        answer(200, {
          ...codeReceipt,
          invitation: { ...codeReceipt.invitation, id: otherInvitation },
        }),
      ],
    });
    show();
    fireEvent.click(
      await screen.findByRole("button", {
        name: `Replace code for invitation ${ownInvitation}`,
      }),
    );
    await screen.findByText("Rotate the code.");
    await settle();
    const confirm = screen.getByRole("button", { name: "Replace Code" });
    fireEvent.click(confirm);
    await screen.findByText(/The invitation may have changed/);
    fireEvent.click(confirm);
    expect(screen.queryByText(codeReceipt.invitation.code)).toBeNull();
    expect(sent(fetchMock, "/api/operations")).toHaveLength(1);
  });

  it("reports that the member was removed even if the session revocation failed", async () => {
    const operation = {
      kind: "member.remove",
      project: "demo",
      researcher: otherMember,
    };
    mockFetch({
      "/api/administration": [answer(200, members), answer(200, members)],
      "/api/operations/proposals": [
        answer(200, {
          ...reviewFields,
          operation,
          effects: ["Remove the named member."],
        }),
      ],
      "/api/operations": [
        answer(200, {
          proposal_sha256,
          sequence: 8,
          outcome: "failed",
          revoked: false,
        }),
      ],
    });
    show();
    fireEvent.click(
      await screen.findByRole("button", {
        name: `Remove Member for ${otherMember}`,
      }),
    );
    await screen.findByText("Remove the named member.");
    await settle();
    fireEvent.click(screen.getByRole("button", { name: "Remove Member" }));
    expect(
      await screen.findByText(
        /The member was removed. Session revocation is still pending/,
      ),
    ).toBeVisible();
  });

  it("reviews an administrator's offered stop without asking for a proposal", async () => {
    const fetchMock = mockFetch({
      "/api/administration": [answer(200, members)],
      "/api/operations": [
        answer(200, { proposal_sha256, sequence: 8, outcome: "applied" }),
      ],
    });
    show();
    fireEvent.click(
      await screen.findByRole("button", {
        name: `Stop Session for ${otherMember}`,
      }),
    );
    const review = screen.getByRole("region", { name: "Stop Session" });
    expect(review).toHaveTextContent("Stop the other member's gateway.");
    expect(screen.queryByRole("button", { name: /Delete Session/ })).toBeNull();
    await settle();
    fireEvent.click(
      within(review).getByRole("button", { name: "Stop Session" }),
    );
    await screen.findByText("The session stop was accepted.");
    expect(sent(fetchMock, "/api/operations/proposals")).toHaveLength(0);
    expect(sent(fetchMock, "/api/operations")[0]?.[1]?.body).toBe(
      JSON.stringify(
        confirmation({
          kind: "session.stop",
          project: "demo",
          researcher: otherMember,
        }),
      ),
    );
  });

  it("uses the request-specific proposal and submission payloads, then refreshes the own queue", async () => {
    const change = {
      kind: "allocation.request",
      project: "demo",
      category: "inference",
      amount: "80",
    };
    const fetchMock = mockFetch({
      "/api/administration": [answer(200, members)],
      "/api/requests/proposals": [
        answer(200, {
          change,
          effects: ["Set the inference allocation to 80 USD if approved."],
          deciding_role: "administrator",
          proposal_sha256: "a".repeat(64),
          valid_until: new Date(Date.now() + 60_000).toISOString(),
        }),
      ],
      "/api/requests": [
        answer(200, { requests: [] }),
        (body) =>
          answer(200, {
            request: 16,
            state: "waiting",
            status: "queued",
            project_id: change.project,
            kind: change.kind,
            operation_id: (body as { operation_id: string }).operation_id,
          }),
      ],
      "/api/requests?own=true": [
        answer(200, { requests: [] }),
        answer(200, { requests: [waiting] }),
      ],
    });
    show();
    const form = await screen.findByRole("form", {
      name: "Request an allocation of demo",
    });
    expect(
      screen.getByRole("form", { name: "Request a New Project" }),
    ).toBeVisible();
    fireEvent.change(within(form).getByLabelText("Allocated amount"), {
      target: { value: change.amount },
    });
    fireEvent.click(
      within(form).getByRole("button", { name: "Review allocation request" }),
    );
    await screen.findByText(
      "Set the inference allocation to 80 USD if approved.",
    );
    const review = screen.getByRole("region", { name: "Request Allocation" });
    const payload = JSON.parse(
      within(review).getByLabelText("Operation sent to the platform")
        .textContent,
    ) as { operation_id: string; change: unknown };
    expect(payload.operation_id).toMatch(/^[a-f0-9-]{36}$/);
    expect(payload).toEqual({
      operation_id: payload.operation_id,
      change,
      proposal_sha256: "a".repeat(64),
    });
    expect(sent(fetchMock, "/api/requests/proposals")[0]?.[1]?.body).toBe(
      JSON.stringify({ change }),
    );
    await settle();
    fireEvent.click(
      within(review).getByRole("button", { name: "Request Allocation" }),
    );
    await screen.findByText("Your request is waiting for a decision.");
    expect(
      sent(fetchMock, "/api/requests").find(
        ([, init]) => init?.method === "POST",
      )?.[1]?.body,
    ).toBe(JSON.stringify(payload));
    await screen.findByRole("button", {
      name: "Review withdrawal of request 12",
    });
  });

  it("requires a new confirmation with the replacement digest after a stale request proposal", async () => {
    const change = {
      kind: "allocation.request",
      project: "demo",
      category: "inference",
      amount: "80",
    };
    const validUntil = new Date(Date.now() + 60_000).toISOString();
    const fetchMock = mockFetch({
      "/api/administration": [answer(200, members), answer(200, members)],
      "/api/requests/proposals": [
        answer(200, {
          change,
          effects: ["Set the allocation from 5 to 80."],
          deciding_role: "administrator",
          proposal_sha256: "a".repeat(64),
          valid_until: validUntil,
        }),
        answer(200, {
          change,
          effects: ["Set the allocation from 10 to 80."],
          deciding_role: "administrator",
          proposal_sha256: "b".repeat(64),
          valid_until: validUntil,
        }),
      ],
      "/api/requests": [
        answer(200, { requests: [] }),
        answer(409, {
          error:
            "the proposal is stale: the registry changed since it was proposed",
        }),
        (body) =>
          answer(200, {
            request: 16,
            state: "waiting",
            status: "queued",
            kind: change.kind,
            project_id: change.project,
            operation_id: (body as { operation_id: string }).operation_id,
          }),
      ],
    });
    show();
    const form = await screen.findByRole("form", {
      name: "Request an allocation of demo",
    });
    fireEvent.change(within(form).getByLabelText("Allocated amount"), {
      target: { value: change.amount },
    });
    fireEvent.click(
      within(form).getByRole("button", { name: "Review allocation request" }),
    );
    await screen.findByText("Set the allocation from 5 to 80.");
    await settle();
    fireEvent.click(screen.getByRole("button", { name: "Request Allocation" }));
    await screen.findByText("Set the allocation from 10 to 80.");
    const next = screen.getByRole("button", { name: "Request Allocation" });
    const posts = () =>
      sent(fetchMock, "/api/requests").filter(
        ([, init]) => init?.method === "POST",
      );
    expect(next).toHaveAttribute("aria-disabled", "true");
    fireEvent.click(next);
    expect(posts()).toHaveLength(1);
    await settle();
    fireEvent.click(next);
    await screen.findByText("Your request is waiting for a decision.");
    const submitted = posts().map(([, init]) => {
      if (typeof init?.body !== "string") throw new Error("Missing submission");
      return JSON.parse(init.body) as {
        operation_id: string;
        proposal_sha256: string;
      };
    });
    expect(submitted.map((item) => item.proposal_sha256)).toEqual([
      "a".repeat(64),
      "b".repeat(64),
    ]);
    expect(submitted[0]?.operation_id).not.toBe(submitted[1]?.operation_id);
  });

  it("withdraws a waiting request loaded from the own queue and reports an intervening decision", async () => {
    const fetchMock = mockFetch({
      "/api/administration": [answer(200, members)],
      "/api/requests?own=true": [
        answer(200, {
          requests: [
            waiting,
            {
              ...waiting,
              request: 19,
              operation_id: "second-operation",
              submitted_at: "2026-12-11T10:12:00Z",
            },
          ],
        }),
        answer(200, { requests: [] }),
      ],
      "/api/requests/withdrawals": [
        (body) =>
          answer(200, {
            operation_id: (body as { operation_id: string }).operation_id,
            status: "completed",
            request: {
              request: waiting.request,
              operation_id: waiting.operation_id,
              state: "applied",
              status: "completed",
            },
          }),
      ],
    });
    show();
    fireEvent.click(
      await screen.findByRole("button", {
        name: "Review withdrawal of request 12",
      }),
    );
    const review = screen.getByRole("region", { name: "Withdraw Request" });
    expect(review).toHaveTextContent(waiting.operation_id);
    expect(screen.getByText(/^Request 19, submitted/)).toBeVisible();
    expect(screen.getByText(/^Request 12, submitted/)).toBeVisible();
    expect(review).toHaveTextContent("Withdraw request 12 for demo, submitted");
    expect(review).not.toHaveTextContent("second-operation");
    expect(review).toHaveTextContent("Requested change: Allocation.");
    expect(review).toHaveTextContent(
      "If approved: The compute allocation of demo changes from 40 to 60 USD.",
    );
    const reviewedBody = within(review).getByLabelText(
      "Operation sent to the platform",
    ).textContent;
    await settle();
    fireEvent.click(
      within(review).getByRole("button", { name: "Withdraw Request" }),
    );
    await screen.findByText("Your request was already approved.");
    const withdrawals = sent(fetchMock, "/api/requests/withdrawals");
    expect(withdrawals).toHaveLength(1);
    expect(withdrawals[0]?.[1]?.body).toBe(
      JSON.stringify(JSON.parse(reviewedBody)),
    );

    await screen.findByText("You have no waiting requests.");
  });

  it("shows only address-free invitation effects in a withdrawal review", async () => {
    const recipient = "recipient@example.test";
    mockFetch({
      "/api/administration": [answer(200, members)],
      "/api/requests?own=true": [
        answer(200, {
          requests: [
            {
              ...waiting,
              kind: "member.invite",
              change: {
                project: "demo",
                kind: "member.invite",
                role: "researcher",
                email: recipient,
              },
              effects: [
                "An invitation to demo as a researcher is issued.",
                `Send the invitation to ${recipient}.`,
              ],
            },
          ],
        }),
      ],
    });
    show();
    fireEvent.click(
      await screen.findByRole("button", {
        name: "Review withdrawal of request 12",
      }),
    );
    const review = screen.getByRole("region", { name: "Withdraw Request" });
    expect(review).toHaveTextContent("Requested change: Invitation.");
    expect(review).toHaveTextContent(
      "If approved: An invitation to demo as a researcher is issued.",
    );
    expect(screen.queryByText(new RegExp(recipient))).toBeNull();
  });

  it("freezes a withdrawal when the receipt names a different request", async () => {
    const fetchMock = mockFetch({
      "/api/administration": [answer(200, members)],
      "/api/requests?own=true": [
        answer(200, { requests: [waiting] }),
        answer(200, { requests: [waiting] }),
      ],
      "/api/requests/withdrawals": [
        (body) =>
          answer(200, {
            operation_id: (body as { operation_id: string }).operation_id,
            status: "completed",
            request: {
              request: 19,
              operation_id: waiting.operation_id,
              state: "withdrawn",
              status: "cancelled",
            },
          }),
      ],
    });
    show();
    fireEvent.click(
      await screen.findByRole("button", {
        name: "Review withdrawal of request 12",
      }),
    );
    await settle();
    const confirm = screen.getByRole("button", { name: "Withdraw Request" });
    fireEvent.click(confirm);
    await screen.findByText(/The console could not confirm the request change/);
    fireEvent.click(confirm);
    expect(screen.queryByText("Your request was withdrawn.")).toBeNull();
    expect(sent(fetchMock, "/api/requests/withdrawals")).toHaveLength(1);
  });

  it("keeps only offered session maintenance in values mode", async () => {
    mockFetch({
      "/api/administration": [
        answer(200, {
          ...members,
          administration: false,
          changes: [],
          request_kinds: [],
          projects: members.projects.map((project) => ({
            ...project,
            changes: [],
            request_kinds: [],
            invitations: [],
          })),
        }),
      ],
      "/api/requests?own=true": [answer(200, { requests: [waiting] })],
    });
    show();
    expect(
      await screen.findByRole("button", {
        name: `Stop Session for ${otherMember}`,
      }),
    ).toBeVisible();
    expect(screen.queryByRole("form")).toBeNull();
    expect(
      screen.queryByRole("button", {
        name: /Remove Member|Replace Code|Revoke Invitation|Review withdrawal/,
      }),
    ).toBeNull();
  });
});
