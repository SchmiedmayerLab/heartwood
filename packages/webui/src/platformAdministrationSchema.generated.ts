/*
 * This source file is part of the Heartwood open-source project
 *
 * SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
 *
 * SPDX-License-Identifier: MIT
 */

/**
 * Generated from the Pydantic platform administration document.
 * Run `npm run contracts:generate` after changing a shared request or response.
 */
export const platformAdministrationJsonSchema = {
  $defs: {
    AdministeredProject: {
      additionalProperties: false,
      properties: {
        budgets: {
          items: { $ref: "#/$defs/ProjectBudget" },
          maxItems: 2,
          type: "array",
        },
        changes: {
          items: { const: "allocation.set", type: "string" },
          maxItems: 1,
          type: "array",
        },
        members: {
          items: { $ref: "#/$defs/ProjectMember" },
          maxItems: 500,
          type: "array",
        },
        project_id: {
          pattern: "^[a-z0-9]([a-z0-9-]{0,30}[a-z0-9])?$",
          type: "string",
        },
        role: {
          anyOf: [
            { enum: ["researcher", "owner"], type: "string" },
            { type: "null" },
          ],
        },
      },
      required: ["project_id", "role", "members", "budgets", "changes"],
      type: "object",
    },
    ProjectBudget: {
      additionalProperties: false,
      properties: {
        allocated: {
          pattern: "^-?(0|[1-9][0-9]{0,17})(\\.[0-9]{1,12})?$",
          type: "string",
        },
        available: {
          pattern: "^-?(0|[1-9][0-9]{0,17})(\\.[0-9]{1,12})?$",
          type: "string",
        },
        category: { enum: ["inference", "compute"], type: "string" },
        reserved: {
          pattern: "^-?(0|[1-9][0-9]{0,17})(\\.[0-9]{1,12})?$",
          type: "string",
        },
        spent: {
          pattern: "^-?(0|[1-9][0-9]{0,17})(\\.[0-9]{1,12})?$",
          type: "string",
        },
      },
      required: ["category", "allocated", "reserved", "spent", "available"],
      type: "object",
    },
    ProjectMember: {
      additionalProperties: false,
      properties: {
        researcher: {
          pattern: "^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$",
          type: "string",
        },
        role: { enum: ["researcher", "owner"], type: "string" },
      },
      required: ["researcher", "role"],
      type: "object",
    },
  },
  additionalProperties: false,
  properties: {
    administration: { type: "boolean" },
    administrator: { type: "boolean" },
    changes: {
      items: { const: "project.create", type: "string" },
      maxItems: 1,
      type: "array",
    },
    observed_at: { format: "date-time", type: "string" },
    projects: {
      items: { $ref: "#/$defs/AdministeredProject" },
      maxItems: 200,
      type: "array",
    },
    researcher: {
      pattern: "^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$",
      type: "string",
    },
    schema_version: {
      const: "heartwood.platform-administration.v1",
      type: "string",
    },
    unit: { maxLength: 16, minLength: 1, pattern: "^\\S+$", type: "string" },
  },
  required: [
    "schema_version",
    "observed_at",
    "researcher",
    "administrator",
    "administration",
    "unit",
    "changes",
    "projects",
  ],
  type: "object",
} as const;
