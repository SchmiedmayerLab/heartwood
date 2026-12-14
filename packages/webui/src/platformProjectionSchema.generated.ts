/*
 * This source file is part of the Heartwood open-source project
 *
 * SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
 *
 * SPDX-License-Identifier: MIT
 */

/**
 * Generated from the Pydantic platform projection.
 * Run `npm run contracts:generate` after changing a shared request or response.
 */
export const platformProjectionJsonSchema = {
  $defs: {
    OfferedOperation: {
      additionalProperties: false,
      properties: {
        effects: {
          items: {
            maxLength: 500,
            minLength: 1,
            pattern: "\\S",
            type: "string",
          },
          maxItems: 8,
          minItems: 1,
          type: "array",
        },
        operation: { $ref: "#/$defs/SessionOperation" },
        proposal_sha256: { pattern: "^[0-9a-f]{64}$", type: "string" },
      },
      required: ["proposal_sha256", "operation", "effects"],
      type: "object",
    },
    PlatformProject: {
      additionalProperties: false,
      properties: {
        operations: {
          items: { $ref: "#/$defs/OfferedOperation" },
          maxItems: 3,
          type: "array",
        },
        project_id: {
          pattern: "^[a-z0-9]([a-z0-9-]{0,30}[a-z0-9])?$",
          type: "string",
        },
        role: { enum: ["researcher", "owner"], type: "string" },
        session: {
          anyOf: [{ $ref: "#/$defs/PlatformSession" }, { type: "null" }],
        },
      },
      required: ["project_id", "role", "session", "operations"],
      type: "object",
    },
    PlatformSession: {
      additionalProperties: false,
      properties: {
        ends_at: {
          anyOf: [{ format: "date-time", type: "string" }, { type: "null" }],
        },
        failure: {
          anyOf: [
            { maxLength: 500, minLength: 1, pattern: "\\S", type: "string" },
            { type: "null" },
          ],
        },
        origin: {
          anyOf: [
            {
              pattern: "^https://[A-Za-z0-9.-]+(:[0-9]{1,5})?$",
              type: "string",
            },
            { type: "null" },
          ],
        },
        session_id: {
          pattern: "^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$",
          type: "string",
        },
        started_at: {
          anyOf: [{ format: "date-time", type: "string" }, { type: "null" }],
        },
        startup: {
          anyOf: [{ $ref: "#/$defs/SessionStartup" }, { type: "null" }],
        },
        state: { $ref: "#/$defs/SessionState" },
      },
      required: [
        "session_id",
        "state",
        "origin",
        "started_at",
        "ends_at",
        "startup",
        "failure",
      ],
      type: "object",
    },
    SessionOperation: {
      additionalProperties: false,
      properties: {
        kind: {
          enum: ["session.launch", "session.stop", "session.delete"],
          type: "string",
        },
        project: {
          pattern: "^[a-z0-9]([a-z0-9-]{0,30}[a-z0-9])?$",
          type: "string",
        },
      },
      required: ["kind", "project"],
      type: "object",
    },
    SessionStartup: {
      additionalProperties: false,
      properties: {
        description: {
          maxLength: 500,
          minLength: 1,
          pattern: "\\S",
          type: "string",
        },
        step: { maximum: 20, minimum: 1, type: "integer" },
        steps: { maximum: 20, minimum: 1, type: "integer" },
      },
      required: ["step", "steps", "description"],
      type: "object",
    },
    SessionState: {
      enum: [
        "starting",
        "running",
        "draining",
        "stopping",
        "stopped",
        "failed",
      ],
      type: "string",
    },
  },
  additionalProperties: false,
  properties: {
    observed_at: { format: "date-time", type: "string" },
    projects: {
      items: { $ref: "#/$defs/PlatformProject" },
      maxItems: 200,
      type: "array",
    },
    researcher: {
      pattern: "^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$",
      type: "string",
    },
    schema_version: {
      const: "heartwood.platform-projection.v1",
      type: "string",
    },
  },
  required: ["schema_version", "observed_at", "researcher", "projects"],
  type: "object",
} as const;
