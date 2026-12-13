/*
 * This source file is part of the Heartwood open-source project
 *
 * SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
 *
 * SPDX-License-Identifier: MIT
 */

import type { WaitingRequest } from "../console/requestViews";

/**
 * Waiting requests as the control service lists them to a decider: an agent's allocation
 * request, an invitation request from the console and a member removal from the
 * command line that turned stale. Synthetic identifiers only.
 */
export const requestsFixture = (): { requests: WaitingRequest[] } => ({
  requests: [
    {
      request: 12,
      requester: "r1f0c2a4b6d8e0f1a2b3c4d5e6f708192",
      operation_id: "5f1c9a0e-2b7d-4c3e-9a61-0d2f4b6c8e10",
      project_id: "demo",
      channel: "agent",
      session: "0000000000000001",
      kind: "allocation.request",
      change: {
        kind: "allocation.request",
        project: "demo",
        category: "compute",
        amount: "60",
      },
      deciding_role: "administrator",
      basis: {
        deciding_role: "administrator",
        requester_since: 3,
        allocated: "40",
      },
      submitted_at: "2026-12-11T09:12:00+00:00",
      expires_at: "2026-12-18T09:12:00+00:00",
      stale: false,
      current: null,
      effects: ["The compute allocation of demo changes from 40 to 60 USD."],
      decisions: ["approve", "deny"],
    },
    {
      request: 14,
      requester: "r2a1b3c5d7e9f0a1b2c3d4e5f60718293",
      operation_id: "8d2e4f60-1a3b-4c5d-8e9f-a0b1c2d3e4f5",
      project_id: "cohort",
      channel: "console",
      session: null,
      kind: "member.invite",
      change: {
        kind: "member.invite",
        project: "cohort",
        role: "researcher",
        email: "new.member@example.test",
      },
      deciding_role: "owner",
      basis: {
        deciding_role: "owner",
        requester_since: 5,
      },
      submitted_at: "2026-12-11T09:30:00+00:00",
      expires_at: "2026-12-18T09:30:00+00:00",
      stale: false,
      current: null,
      effects: [
        "An invitation to cohort as a researcher is issued, which a person with the named verified email address can redeem once.",
      ],
      decisions: ["approve", "deny"],
    },
    {
      request: 15,
      requester: "r2a1b3c5d7e9f0a1b2c3d4e5f60718293",
      operation_id: "c3d4e5f6-0718-4293-a1b2-c3d4e5f60718",
      project_id: "demo",
      channel: "cli",
      session: null,
      kind: "member.remove",
      change: {
        kind: "member.remove",
        project: "demo",
        researcher: "r3b2c4d6e8f0a1b2c3d4e5f6071829304",
      },
      deciding_role: "owner",
      basis: {
        deciding_role: "owner",
        requester_since: 5,
        member_role: "researcher",
        member_since: 7,
      },
      submitted_at: "2026-12-11T08:05:00+00:00",
      expires_at: "2026-12-18T08:05:00+00:00",
      stale: true,
      current: {
        deciding_role: "owner",
        requester_since: 5,
        member_role: "owner",
        member_since: 7,
      },
      effects: [
        "Researcher r3b2c4d6e8f0a1b2c3d4e5f6071829304 is removed from demo, and their session in it is revoked.",
      ],
      decisions: ["deny"],
    },
  ],
});

export const decisionReceipt = (
  request: number,
  state: "applied" | "denied",
) => {
  const waiting = requestsFixture().requests.find(
    (item) => item.request === request,
  );
  if (waiting === undefined)
    throw new Error(`Missing request fixture ${request}`);
  return {
    request,
    operation_id: waiting.operation_id,
    state,
    status: state === "applied" ? "completed" : "denied",
  };
};
