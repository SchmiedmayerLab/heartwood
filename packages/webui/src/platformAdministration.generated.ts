/*
 * This source file is part of the Heartwood open-source project
 *
 * SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
 *
 * SPDX-License-Identifier: MIT
 */

/* eslint-disable */
/**
 * Generated from the Pydantic platform administration document.
 * Run `npm run contracts:generate` after changing a shared request or response.
 */

/**
 * The projects, members and budgets the person a console token names may see.
 */
export interface PlatformAdministration {
  /**
   * Whether the platform changes projects, members and allocations at run time.
   */
  administration: boolean;
  /**
   * Whether the person holds the administrator role.
   */
  administrator: boolean;
  /**
   * The direct changes outside a project the platform offers the person.
   *
   * @maxItems 1
   */
  changes: "project.create"[];
  observed_at: string;
  /**
   * @maxItems 200
   */
  projects: AdministeredProject[];
  /**
   * @maxItems 1
   */
  request_kinds: PlatformRequestKind[];
  /**
   * The person's researcher identifier.
   */
  researcher: string;
  schema_version: "heartwood.platform-administration.v1";
  /**
   * The denomination of the budget amounts.
   */
  unit: string;
}
/**
 * A project the person may see, with what the platform offers the person to change.
 */
export interface AdministeredProject {
  /**
   * @maxItems 2
   */
  budgets: ProjectBudget[];
  /**
   * The direct changes of this project the platform offers the person.
   *
   * @maxItems 6
   */
  changes: (
    | "allocation.set"
    | "member.invite"
    | "invitation.revoke"
    | "invitation.replace"
    | "member.remove"
    | "role.set"
  )[];
  /**
   * @maxItems 200
   */
  invitations: ProjectInvitation[];
  /**
   * @maxItems 500
   */
  members: ProjectMember[];
  project_id: string;
  /**
   * @maxItems 4
   */
  request_kinds: PlatformRequestKind[];
  /**
   * The person's role in the project; null for an administrator who is not a member.
   */
  role: ("researcher" | "owner") | null;
}
/**
 * The state of one budget of a project, in the denomination of the price sheet.
 */
export interface ProjectBudget {
  allocated: string;
  available: string;
  category: "inference" | "compute";
  reserved: string;
  spent: string;
}
/**
 * An open invitation with its issuer's researcher identifier.
 */
export interface ProjectInvitation {
  allow_replace: boolean;
  expires_at: string;
  id: string;
  inviter: string;
  role: "researcher" | "owner";
}
/**
 * A member of a project by researcher identifier, with the member's role.
 */
export interface ProjectMember {
  offers?: MemberSessionOffer[] | null;
  researcher: string;
  role: "researcher" | "owner";
  session?: boolean | null;
}
/**
 * A session operation with its effects, offered to an administrator.
 */
export interface MemberSessionOffer {
  /**
   * @minItems 1
   * @maxItems 8
   */
  effects: string[];
  operation: MemberSessionOperation;
  proposal_sha256: string;
}
/**
 * A stop or deletion that names the member whose session it affects.
 */
export interface MemberSessionOperation {
  kind: "session.stop" | "session.delete";
  project: string;
  researcher: string;
}
/**
 * A kind of request the caller may send, and the role of the person who decides it.
 */
export interface PlatformRequestKind {
  deciding_role: string;
  kind: string;
}
