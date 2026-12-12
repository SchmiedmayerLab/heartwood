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
   * @maxItems 1
   */
  changes: "allocation.set"[];
  /**
   * @maxItems 500
   */
  members: ProjectMember[];
  project_id: string;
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
 * A member of a project by researcher identifier, with the member's role.
 */
export interface ProjectMember {
  researcher: string;
  role: "researcher" | "owner";
}
