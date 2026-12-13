/*
 * This source file is part of the Heartwood open-source project
 *
 * SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
 *
 * SPDX-License-Identifier: MIT
 */

/**
 * The administration document `heartwood.platform-administration.v1` and the direct
 * changes the console builds from it.
 *
 * The document is validated with the JSON Schema that `contracts:generate` exports from
 * `heartwood.schemas.platform_administration`. The console offers a change only when the
 * document names it, and the control service decides it again when it arrives.
 */

import { z } from "zod";
import type {
  AdministeredProject,
  PlatformAdministration,
} from "../platformAdministration.generated";
import { platformAdministrationJsonSchema } from "../platformAdministrationSchema.generated";

const administrationSchema = z.fromJSONSchema(
  platformAdministrationJsonSchema as unknown as Parameters<
    typeof z.fromJSONSchema
  >[0],
) as z.ZodType<PlatformAdministration>;

/** Return the document in a response body, or null when it is not one. */
export const parseAdministration = (
  body: unknown,
): PlatformAdministration | null => {
  const parsed = administrationSchema.safeParse(body);
  return parsed.success ? parsed.data : null;
};

export type Category = "inference" | "compute";

/** A direct change the console sends, exactly as the control service takes it. */
export type DirectChange =
  | {
      kind: "project.create";
      project: string;
      billing_attribution_ref: string;
      policy_ref: string;
    }
  | {
      kind: "allocation.set";
      project: string;
      category: Category;
      amount: string;
    };

export const changeTitles: Record<DirectChange["kind"], string> = {
  "project.create": "Create Project",
  "allocation.set": "Set Allocation",
};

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
