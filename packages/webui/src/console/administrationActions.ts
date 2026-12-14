/*
 * This source file is part of the Heartwood open-source project
 *
 * SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
 *
 * SPDX-License-Identifier: MIT
 */

import { z } from "zod";
import {
  changeTitles,
  type Change,
  type PlatformAdministration,
  type SessionOffer,
} from "./administration";
import { operationReceiptSchema, pendingRevocationNotice } from "./consoleApi";
import type { OwnRequest } from "./requestViews";

export type Draft =
  | { mode: "direct" | "request"; change: Change }
  | { mode: "session"; offer: SessionOffer }
  | { mode: "withdraw"; request: OwnRequest };

export const projectOf = (draft: Draft): string => {
  if (draft.mode === "session") return draft.offer.operation.project;
  if (draft.mode === "withdraw") return draft.request.project_id;
  return draft.change.project;
};

export const actionTitle = (draft: Draft): string => {
  if (draft.mode === "withdraw") return "Withdraw Request";
  if (draft.mode === "session") return changeTitles[draft.offer.operation.kind];
  if (draft.mode === "request") {
    if (draft.change.kind === "member.invite") return "Request Invitation";
    if (draft.change.kind === "member.remove") return "Request Member Removal";
    if (draft.change.kind === "role.set") return "Request Role Change";
  }
  return changeTitles[draft.change.kind];
};

export const actionPath = (draft: Draft): string =>
  draft.mode === "withdraw" ? "/api/requests/withdrawals"
  : draft.mode === "request" ? "/api/requests"
  : "/api/operations";

export const actionBody = (
  draft: Draft,
  operationId: string | null,
  proposalSha256: string | null,
) => {
  if (draft.mode === "withdraw")
    return {
      operation_id: operationId,
      target_operation_id: draft.request.operation_id,
    };
  if (draft.mode === "session")
    return {
      operation: draft.offer.operation,
      proposal_sha256: draft.offer.proposal_sha256,
    };
  if (draft.mode === "request")
    return {
      operation_id: operationId,
      change: draft.change,
      proposal_sha256: proposalSha256,
    };
  return { operation: draft.change, proposal_sha256: proposalSha256 };
};

export const sessionOffers = (
  document: PlatformAdministration,
  project: PlatformAdministration["projects"][number],
  member: PlatformAdministration["projects"][number]["members"][number],
): SessionOffer[] =>
  (
    document.administrator &&
    member.researcher !== document.researcher &&
    member.session === true
  ) ?
    (member.offers ?? []).filter(
      ({ operation }) =>
        operation.researcher === member.researcher &&
        operation.project === project.project_id,
    )
  : [];

export const offeredSessionOperation = (
  document: PlatformAdministration | null,
  requested: SessionOffer,
): SessionOffer | null => {
  const { project, researcher, kind } = requested.operation;
  const entry = document?.projects.find((item) => item.project_id === project);
  const member = entry?.members.find((item) => item.researcher === researcher);
  if (document === null || entry === undefined || member === undefined)
    return null;
  return (
    sessionOffers(document, entry, member).find(
      (offer) => offer.operation.kind === kind,
    ) ?? null
  );
};

export const reviewBasis = (
  document: PlatformAdministration | null,
  own: OwnRequest[],
  draft: Draft,
): string | null => {
  if (document === null) return null;
  if (draft.mode === "withdraw") {
    const listed = own.find(
      (item) => item.operation_id === draft.request.operation_id,
    );
    return (
        document.administration && listed?.requester === document.researcher
      ) ?
        JSON.stringify(listed)
      : null;
  }
  const project = document.projects.find(
    (item) => item.project_id === projectOf(draft),
  );
  if (draft.mode === "session") {
    const offered = offeredSessionOperation(document, draft.offer);
    return offered === null ? null : JSON.stringify(offered);
  }
  if (!document.administration) return null;
  const { change } = draft;
  if (change.kind === "project.create")
    return document.changes.includes(change.kind) ?
        JSON.stringify(project ?? null)
      : null;
  if (change.kind === "project.request") {
    const offer = document.request_kinds.find(
      (item) => item.kind === change.kind,
    );
    return offer ? JSON.stringify([project ?? null, offer]) : null;
  }
  if (project === undefined) return null;
  if (
    draft.mode === "request" &&
    !project.request_kinds.some((item) => item.kind === change.kind)
  )
    return null;
  if (
    draft.mode === "direct" &&
    !project.changes.some((kind) => kind === change.kind)
  )
    return null;
  if (change.kind === "member.remove" || change.kind === "role.set") {
    const member = project.members.find(
      (item) => item.researcher === change.researcher,
    );
    if (
      member === undefined ||
      (change.kind === "role.set" && member.role === change.role)
    )
      return null;
  }
  if (
    draft.mode === "direct" &&
    change.kind !== "allocation.set" &&
    !document.administrator &&
    project.role !== "owner"
  )
    return null;
  if (
    change.kind === "invitation.revoke" ||
    change.kind === "invitation.replace"
  ) {
    const invitation = project.invitations.find(
      (item) => item.id === change.invitation,
    );
    if (
      invitation === undefined ||
      (change.kind === "invitation.replace" &&
        (!invitation.allow_replace ||
          invitation.inviter !== document.researcher))
    )
      return null;
  }
  return JSON.stringify(project);
};

export interface ReviewedProposal {
  effects: string[];
  proposalSha256: string | null;
  validUntil: number | null;
}

const effectsSchema = z.object({
  effects: z.array(z.string().min(1)).min(1),
});
const directProposalSchema = effectsSchema.extend({
  proposal_sha256: z.string().regex(/^[a-f0-9]{64}$/),
  valid_until: z.iso.datetime({ offset: true }),
});

const requestProposalSchema = directProposalSchema.extend({
  deciding_role: z.enum(["owner", "administrator"]),
});

export const readProposal = (
  body: unknown,
  draft: Draft,
): ReviewedProposal | null => {
  if (draft.mode !== "direct" && draft.mode !== "request") return null;
  if (typeof body !== "object" || body === null) return null;
  const echoed: unknown = Reflect.get(
    body,
    draft.mode === "request" ? "change" : "operation",
  );
  const { change } = draft;
  if (
    typeof echoed !== "object" ||
    echoed === null ||
    Object.keys(echoed).length !== Object.keys(change).length ||
    !Object.entries(change).every(
      ([key, field]) =>
        Object.hasOwn(echoed, key) && Reflect.get(echoed, key) === field,
    )
  )
    return null;
  if (draft.mode === "request") {
    const parsed = requestProposalSchema.safeParse(body);
    if (!parsed.success) return null;
    const { deciding_role, effects, proposal_sha256, valid_until } =
      parsed.data;
    return {
      effects: [
        ...effects,
        deciding_role === "owner" ?
          "A project owner decides this request."
        : "An administrator decides this request.",
      ],
      proposalSha256: proposal_sha256,
      validUntil: Date.parse(valid_until),
    };
  }
  const parsed = directProposalSchema.safeParse(body);
  return parsed.success ?
      {
        effects: parsed.data.effects,
        proposalSha256: parsed.data.proposal_sha256,
        validUntil: Date.parse(parsed.data.valid_until),
      }
    : null;
};

const submissionSchema = z.object({
  request: z.number().int().nonnegative(),
  operation_id: z.string(),
  state: z.literal("waiting"),
  status: z.literal("queued"),
  project_id: z.string(),
  kind: z.string(),
});
const withdrawalSchema = z.object({
  operation_id: z.string(),
  status: z.literal("completed"),
  request: z.object({
    request: z.number().int().nonnegative(),
    operation_id: z.string(),
    state: z.enum(["withdrawn", "applied", "denied", "expired"]),
    status: z.string(),
  }),
});

const withdrawalStatuses = {
  withdrawn: "cancelled",
  applied: "completed",
  denied: "denied",
  expired: "failed",
} as const;

const memberRemovalReceipt = operationReceiptSchema.extend({
  outcome: z.enum(["applied", "failed"]),
  revoked: z.boolean(),
});

export const confirmedOutcome = (
  draft: Draft,
  operationId: string | null,
  body: unknown,
  unit: string,
  proposalSha256: string | null,
): string | null => {
  if (draft.mode === "request") {
    const saved = submissionSchema.safeParse(body);
    return (
        saved.success &&
          saved.data.operation_id === operationId &&
          saved.data.project_id === draft.change.project &&
          saved.data.kind === draft.change.kind
      ) ?
        "Your request is waiting for a decision."
      : null;
  }
  if (draft.mode === "withdraw") {
    const result = withdrawalSchema.safeParse(body);
    if (
      !result.success ||
      result.data.operation_id !== operationId ||
      result.data.request.request !== draft.request.request ||
      result.data.request.operation_id !== draft.request.operation_id ||
      result.data.request.status !==
        withdrawalStatuses[result.data.request.state]
    )
      return null;
    const state = result.data.request.state;
    return state === "withdrawn" ?
        "Your request was withdrawn."
      : `Your request was already ${state === "applied" ? "approved" : state}.`;
  }
  if (draft.mode === "direct" && draft.change.kind === "member.remove") {
    const removal = memberRemovalReceipt.safeParse(body);
    if (!removal.success || removal.data.proposal_sha256 !== proposalSha256)
      return null;
    const { outcome, revoked } = removal.data;
    if (outcome === "applied" && revoked) return "The member was removed.";
    if (outcome === "failed" && !revoked) return pendingRevocationNotice;
    return null;
  }
  const receipt = operationReceiptSchema.safeParse(body);
  if (!receipt.success || receipt.data.proposal_sha256 !== proposalSha256)
    return null;
  if (draft.mode === "session")
    return draft.offer.operation.kind === "session.stop" ?
        "The session stop was accepted."
      : "The session was deleted.";
  const { change } = draft;
  switch (change.kind) {
    case "project.create":
      return `Project ${change.project} was created.`;
    case "allocation.set":
      return `The ${change.category} allocation of ${change.project} is ${change.amount} ${unit}.`;
    case "member.invite":
      return "The invitation was issued.";
    case "invitation.replace":
      return "The invitation code was replaced.";
    case "invitation.revoke":
      return "The invitation was revoked.";
    case "role.set":
      return "The member's role was changed.";
    default:
      return null;
  }
};

export const returnsCode = (draft: Draft): boolean =>
  draft.mode === "direct" &&
  (draft.change.kind === "member.invite" ||
    draft.change.kind === "invitation.replace");
