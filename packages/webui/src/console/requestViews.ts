/*
 * This source file is part of the Heartwood open-source project
 *
 * SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
 *
 * SPDX-License-Identifier: MIT
 */

/**
 * The console's system views of waiting requests, built from `GET /api/requests`.
 *
 * Each waiting request that the person may decide becomes one system view of the profile
 * `heartwood.view.v1`, with its effects, its facts and a `platform-change` control for
 * each decision the platform offers. The request's own content, such as an agent's
 * change, is shown as text and facts only; no view that an agent or a service wrote is
 * rendered.
 */

import { z } from "zod";
import type { ViewSource } from "../components/HeartwoodView";

const decisionSchema = z.enum(["approve", "deny"]);
export type Decision = z.infer<typeof decisionSchema>;

const json = z.json();

const waitingSchema = z.object({
  request: z.number().int().nonnegative(),
  requester: z.string().min(1).max(128),
  operation_id: z.string().min(1).max(128),
  project_id: z.string().min(1).max(64),
  channel: z.string().min(1).max(32),
  session: z.string().min(1).max(128).nullable(),
  kind: z.string().min(1).max(64),
  change: z.record(z.string(), json),
  deciding_role: z.enum(["owner", "administrator"]),
  basis: z.record(z.string(), json),
  submitted_at: z.iso.datetime({ offset: true }),
  expires_at: z.iso.datetime({ offset: true }),
  stale: z.boolean(),
  current: z.record(z.string(), json).nullable(),
});

const waitingWithEffectsSchema = waitingSchema.extend({
  effects: z.array(z.string().min(1).max(500)).min(1).max(8),
});
const requestSchema = waitingWithEffectsSchema.extend({
  decisions: z.array(decisionSchema).min(1).max(2),
});
export type WaitingRequest = z.infer<typeof requestSchema>;

const requestsSchema = z.object({
  requests: z.array(requestSchema).max(500),
});

/** Return the waiting requests of an answer, or null when it is not a list of them. */
export const parseRequests = (body: unknown): WaitingRequest[] | null => {
  const parsed = requestsSchema.safeParse(body);
  return parsed.success ? parsed.data.requests : null;
};

const ownRequestsSchema = z.object({
  requests: z
    .array(waitingWithEffectsSchema.extend({ state: z.literal("waiting") }))
    .max(500),
});
export type OwnRequest = z.infer<typeof ownRequestsSchema>["requests"][number];

export const parseOwnRequests = (body: unknown): OwnRequest[] | null => {
  const parsed = ownRequestsSchema.safeParse(body);
  return parsed.success ? parsed.data.requests : null;
};

/** Invitation effects describe eligibility without disclosing a named recipient. */
export const ownRequestEffects = (request: OwnRequest): string[] =>
  request.kind === "member.invite" ?
    request.effects.filter((effect) => !effect.includes("@"))
  : request.effects;

const decisionReceiptSchema = z.object({
  request: z.number().int().nonnegative(),
  operation_id: z.string().min(1),
  state: z.string(),
  status: z.string(),
  revoked: z.boolean().optional(),
});

export const readDecisionReceipt = (
  body: unknown,
  request: WaitingRequest,
  decision: Decision,
) => {
  const receipt = decisionReceiptSchema.safeParse(body);
  if (
    !receipt.success ||
    receipt.data.request !== request.request ||
    receipt.data.operation_id !== request.operation_id
  )
    return null;
  const { state, status, revoked } = receipt.data;
  const confirms =
    decision === "approve" ?
      state === "applied" &&
      status === "completed" &&
      (request.kind !== "member.remove" || revoked !== undefined)
    : state === "denied" && status === "denied";
  return confirms ? receipt.data : null;
};

const kindLabels: Record<string, string> = {
  "project.request": "New project",
  "member.invite": "Invitation",
  "member.remove": "Member removal",
  "role.set": "Role change",
  "allocation.request": "Allocation",
};

/** The name of a request's kind, or the kind itself for one the page does not know. */
export const kindLabel = (kind: string): string => kindLabels[kind] ?? kind;

/** Where a request comes from: the agent in a session, the console or the command line. */
export const requestOrigin = (
  request: Pick<OwnRequest, "channel" | "session">,
): string => {
  if (request.channel === "agent")
    return request.session === null ?
        "Agent"
      : `Agent in session ${request.session}`;
  if (request.channel === "console") return "Console";
  if (request.channel === "cli") return "Command line";
  return request.channel;
};

const decisionWords = {
  approve: { control: "Approve", title: "Approve Request" },
  deny: { control: "Deny", title: "Deny Request" },
} as const;

/** The heading and the confirm label of a decision's review. */
export const decisionTitle = (decision: Decision): string =>
  decisionWords[decision].title;

const roleWords: Record<string, string> = {
  owner: "an owner",
  administrator: "an administrator",
  researcher: "a researcher",
};

const word = (value: unknown): string =>
  typeof value === "string" ?
    (roleWords[value] ?? value)
  : JSON.stringify(value);

/** What changed in the registry since a stale request was submitted. */
export const staleText = (request: WaitingRequest): string => {
  const current = request.current ?? {};
  const prefix =
    "The registry changed since the request was submitted, so it can only be denied.";
  if (typeof current.refused === "string")
    return `${prefix} It can no longer be applied: ${current.refused}.`;
  const changed: string[] = [];
  const differs = (key: string) =>
    JSON.stringify(current[key]) !== JSON.stringify(request.basis[key]);
  if (differs("allocated"))
    changed.push(`the allocation is now ${word(current.allocated)}`);
  if (differs("member_role"))
    changed.push(`the member is now ${word(current.member_role)}`);
  if (differs("deciding_role"))
    changed.push(`it is now decided by ${word(current.deciding_role)}`);
  if (differs("member_since") || differs("requester_since"))
    changed.push("a membership it names ended or began again");
  if (differs("project_exists")) changed.push("the project exists now");
  return changed.length === 0 ?
      prefix
    : `${prefix} Since then ${changed.join(", and ")}.`;
};

export const requestTime = (value: string): string =>
  new Date(value).toLocaleString(undefined, {
    dateStyle: "medium",
    timeStyle: "short",
  });

export interface RequestView {
  view: ViewSource;
  /** The decision that each control of the view names. */
  decisions: Map<string, Decision>;
}

/** Build the system view of one waiting request. */
export const requestView = (request: WaitingRequest): RequestView => {
  const components: Array<Record<string, unknown>> = [];
  const children: string[] = [];
  request.effects.forEach((effect, index) => {
    const id = `effect_${String(index)}`;
    children.push(id);
    components.push({ id, component: "Text", text: effect });
  });
  if (request.stale) {
    children.push("stale");
    components.push({
      id: "stale",
      component: "Text",
      text: staleText(request),
    });
  } else if (!request.decisions.includes("approve")) {
    children.push("deny_only");
    components.push({
      id: "deny_only",
      component: "Text",
      text: `${request.deciding_role === "owner" ? "The project's owners" : "Administrators"} decide this request, so you can only deny it.`,
    });
  }
  const facts: Array<{ label: string; value: string }> = [
    { label: "Project", value: request.project_id },
    { label: "Requester", value: request.requester },
    { label: "From", value: requestOrigin(request) },
  ];
  if (request.channel === "agent")
    facts.push({ label: "Operation", value: request.operation_id });
  facts.push(
    {
      label: "Decided by",
      value: request.deciding_role === "owner" ? "Owner" : "Administrator",
    },
    { label: "Submitted", value: requestTime(request.submitted_at) },
    { label: "Expires", value: requestTime(request.expires_at) },
  );
  children.push("facts");
  components.push({ id: "facts", component: "Facts", items: facts });
  const decisions = new Map<string, Decision>();
  const actions: string[] = [];
  for (const decision of request.decisions) {
    const id = decision;
    decisions.set(id, decision);
    actions.push(id);
    components.push({
      id,
      component: "Control",
      label: decisionWords[decision].control,
      request: {
        kind: "platform-change",
        operation: `request.${decision}`,
        arguments: { request: request.request },
      },
    });
  }
  children.push("actions");
  components.push({ id: "actions", component: "Row", children: actions });
  components.unshift({ id: "root", component: "Column", children });
  return {
    view: {
      // One identity for each request, so a refreshed list updates the rendered view in
      // place and keeps the focus on its controls.
      eventId: `request-${String(request.request)}`,
      record: {
        schema_version: "heartwood.view.v1",
        origin: { kind: "system" },
        message: {
          version: "1.0",
          createSurface: {
            surfaceId: `request-${String(request.request)}`,
            catalogId: "heartwood.view-catalog.v1",
            components,
          },
        },
      },
    },
    decisions,
  };
};
