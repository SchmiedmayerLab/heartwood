/*
 * This source file is part of the Heartwood open-source project
 *
 * SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
 *
 * SPDX-License-Identifier: MIT
 */

import { z } from "zod";
import type {
  AdministeredProject,
  MemberSessionOffer,
  PlatformAdministration,
} from "../platformAdministration.generated";
import { platformAdministrationJsonSchema } from "../platformAdministrationSchema.generated";

export type {
  AdministeredProject,
  PlatformAdministration,
} from "../platformAdministration.generated";

export type Category = "inference" | "compute";
export type MemberRole = "owner" | "researcher";

interface ProjectChange {
  kind: "project.create" | "project.request";
  project: string;
  billing_attribution_ref: string;
  policy_ref: string;
}
interface AllocationChange {
  kind: "allocation.set" | "allocation.request";
  project: string;
  category: Category;
  amount: string;
}
type MemberChange =
  | { kind: "member.invite"; project: string; email: string; role: MemberRole }
  | { kind: "member.remove"; project: string; researcher: string }
  | { kind: "role.set"; project: string; researcher: string; role: MemberRole };
interface InvitationChange {
  kind: "invitation.revoke" | "invitation.replace";
  project: string;
  invitation: string;
}
export type Change =
  ProjectChange | AllocationChange | MemberChange | InvitationChange;
export type SessionOffer = MemberSessionOffer;

const administrationSchema = z.fromJSONSchema(
  platformAdministrationJsonSchema as unknown as Parameters<
    typeof z.fromJSONSchema
  >[0],
) as z.ZodType<PlatformAdministration>;

export const parseAdministration = (
  body: unknown,
): PlatformAdministration | null => {
  const parsed = administrationSchema.safeParse(body);
  return parsed.success ? parsed.data : null;
};

export const changeTitles = {
  "project.create": "Create Project",
  "project.request": "Request Project",
  "allocation.set": "Set Allocation",
  "allocation.request": "Request Allocation",
  "member.invite": "Invite Member",
  "member.remove": "Remove Member",
  "role.set": "Change Role",
  "invitation.revoke": "Revoke Invitation",
  "invitation.replace": "Replace Code",
  "session.stop": "Stop Session",
  "session.delete": "Delete Session",
} satisfies Record<Change["kind"] | SessionOffer["operation"]["kind"], string>;

export const categoryLabels: Record<Category, string> = {
  inference: "Inference",
  compute: "Compute",
};

const roleLabels = { owner: "Owner", researcher: "Researcher" } as const;

/** The person's relation to a project, in the words of the console. */
export const projectRole = (project: AdministeredProject): string =>
  project.role === null ?
    "Administrator, not a member"
  : roleLabels[project.role];

/** The member's role, in the words of the console. */
export const memberRole = (role: "owner" | "researcher"): string =>
  roleLabels[role];
