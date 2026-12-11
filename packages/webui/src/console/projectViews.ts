/*
 * This source file is part of the Heartwood open-source project
 *
 * SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
 *
 * SPDX-License-Identifier: MIT
 */

/**
 * The console's system views, built from the platform projection.
 *
 * The projection `heartwood.platform-projection.v1` is validated with the JSON Schema that
 * `contracts:generate` exports from `heartwood.schemas.platform_projection`. Each project
 * becomes one system view of the profile `heartwood.view.v1`, which `HeartwoodView`
 * validates again before it renders. Each operation the projection offers is a
 * `platform-change` control whose identifier names the offer.
 */

import { z } from "zod";
import type { ViewSource } from "../components/HeartwoodView";
import type {
  OfferedOperation,
  PlatformProject,
  PlatformProjection,
  PlatformSession,
} from "../platformProjection.generated";
import { platformProjectionJsonSchema } from "../platformProjectionSchema.generated";

export type SessionState = PlatformSession["state"];

/** The word every interface shows for a session state, as in `SESSION_STATE_LABELS`. */
export const sessionStateLabels: Record<SessionState, string> = {
  starting: "Starting",
  running: "Running",
  draining: "Draining",
  stopping: "Stopping",
  stopped: "Stopped",
  failed: "Failed",
};

const stateExplanations: Record<SessionState, string> = {
  starting: "The session opens when its gateway is ready.",
  running: "The session is open for work.",
  draining:
    "The session reached its maximum duration and stops when its work ends.",
  stopping: "The session's gateway is being removed.",
  stopped: "The session's files and settings stay until you delete it.",
  failed: "The session's gateway failed.",
};

/** States that change on their own, for which the console asks again soon. */
export const changingStates: ReadonlySet<SessionState> = new Set([
  "starting",
  "draining",
  "stopping",
]);

const projectionSchema = z.fromJSONSchema(
  platformProjectionJsonSchema as unknown as Parameters<
    typeof z.fromJSONSchema
  >[0],
) as z.ZodType<PlatformProjection>;

/** Return the projection in a response body, or null when it is not one. */
export const parseProjection = (body: unknown): PlatformProjection | null => {
  const parsed = projectionSchema.safeParse(body);
  return parsed.success ? parsed.data : null;
};

const operationWords = {
  "session.launch": { control: "Launch", title: "Launch Session" },
  "session.stop": { control: "Stop", title: "Stop Session" },
  "session.delete": { control: "Delete", title: "Delete Session" },
} as const;

export type OperationKind = OfferedOperation["operation"]["kind"];

/** The heading and the confirm label of an operation's review. */
export const operationTitle = (kind: OperationKind): string =>
  operationWords[kind].title;

const controlId = (kind: OperationKind): string => kind.replace(".", "_");

const roles = { owner: "Owner", researcher: "Researcher" } as const;

const time = (value: string): string =>
  new Date(value).toLocaleString(undefined, {
    dateStyle: "medium",
    timeStyle: "short",
  });

/** The address where a session serves, while its gateway serves. */
export const sessionAddress = (session: PlatformSession): string | null => {
  if (session.origin === null) return null;
  if (session.state !== "running" && session.state !== "draining") return null;
  try {
    const url = new URL(session.origin);
    return url.protocol === "https:" ? url.origin + "/" : null;
  } catch {
    return null;
  }
};

const summary = (session: PlatformSession | null): string => {
  if (session === null)
    return "No session. Launch one to work in this project.";
  const explanation =
    session.state === "failed" && session.failure !== null ?
      session.failure
    : stateExplanations[session.state];
  return `${sessionStateLabels[session.state]}. ${explanation}`;
};

export interface ProjectView {
  view: ViewSource;
  /** The offered operation that each control of the view names. */
  offers: Map<string, OfferedOperation>;
}

/** Build the system view of one project and its session. */
export const projectView = (project: PlatformProject): ProjectView => {
  const session = project.session;
  const components: Array<Record<string, unknown>> = [];
  const children: string[] = ["summary", "facts"];
  components.push({ id: "summary", component: "Text", text: summary(session) });
  const facts: Array<{ label: string; value: string }> = [
    { label: "Role", value: roles[project.role] },
  ];
  if (session !== null) {
    facts.push({ label: "Session", value: session.session_id });
    if (session.started_at !== null)
      facts.push({ label: "Started", value: time(session.started_at) });
    if (session.ends_at !== null)
      facts.push({ label: "Stops by", value: time(session.ends_at) });
  }
  components.push({ id: "facts", component: "Facts", items: facts });
  if (session?.startup) {
    const { step, steps, description } = session.startup;
    children.push("startup", "startup_step");
    components.push(
      {
        // The console shows the step, not a share; the bar names the step too.
        id: "startup",
        component: "Progress",
        label: `Step ${step} of ${steps}: ${description}`,
        value: step - 1,
        min: 0,
        max: steps,
      },
      {
        id: "startup_step",
        component: "Text",
        variant: "caption",
        text: `Step ${step} of ${steps}: ${description}`,
      },
    );
  }
  const actions: string[] = [];
  if (session !== null && sessionAddress(session) !== null) {
    actions.push("open");
    components.push({
      id: "open",
      component: "Reference",
      target: { kind: "session", id: session.session_id },
      title: "Open session",
    });
  }
  const offers = new Map<string, OfferedOperation>();
  for (const offer of project.operations) {
    const id = controlId(offer.operation.kind);
    offers.set(id, offer);
    actions.push(id);
    components.push({
      id,
      component: "Control",
      label: operationWords[offer.operation.kind].control,
      request: {
        kind: "platform-change",
        operation: offer.operation.kind,
        arguments: { project: offer.operation.project },
      },
    });
  }
  if (actions.length > 0) {
    children.push("actions");
    components.push({ id: "actions", component: "Row", children: actions });
  }
  components.unshift({ id: "root", component: "Column", children });
  return {
    view: {
      // One identity for each project, so a refreshed projection updates the rendered
      // view in place and keeps the focus on its controls.
      eventId: `project-${project.project_id}`,
      record: {
        schema_version: "heartwood.view.v1",
        origin: { kind: "system" },
        message: {
          version: "1.0",
          createSurface: {
            surfaceId: `project-${project.project_id}`,
            catalogId: "heartwood.view-catalog.v1",
            components,
          },
        },
      },
    },
    offers,
  };
};
