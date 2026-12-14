/*
 * This source file is part of the Heartwood open-source project
 *
 * SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
 *
 * SPDX-License-Identifier: MIT
 */

/* eslint-disable */
/**
 * Generated from the Pydantic platform projection.
 * Run `npm run contracts:generate` after changing a shared request or response.
 */

/**
 * The projects and sessions of the person a console token names.
 */
export interface PlatformProjection {
  observed_at: string;
  /**
   * @maxItems 200
   */
  projects: PlatformProject[];
  /**
   * The person's researcher identifier.
   */
  researcher: string;
  schema_version: "heartwood.platform-projection.v1";
}
/**
 * A project of which the person is a member, with the person's session in it.
 */
export interface PlatformProject {
  /**
   * @maxItems 3
   */
  operations: OfferedOperation[];
  project_id: string;
  role: "researcher" | "owner";
  session: PlatformSession | null;
}
/**
 * An operation the platform offers now, with what it does.
 */
export interface OfferedOperation {
  /**
   * @minItems 1
   * @maxItems 8
   */
  effects: string[];
  operation: SessionOperation;
  proposal_sha256: string;
}
/**
 * A session operation, exactly as the console sends it to the platform.
 */
export interface SessionOperation {
  kind: "session.launch" | "session.stop" | "session.delete";
  project: string;
}
/**
 * The person's session in one project and the state of its gateway.
 */
export interface PlatformSession {
  /**
   * When the platform stops the current gateway at the latest.
   */
  ends_at: string | null;
  /**
   * Why the gateway failed, when it did.
   */
  failure: string | null;
  /**
   * Where the session's gateway serves.
   */
  origin: string | null;
  session_id: string;
  /**
   * When the current gateway started.
   */
  started_at: string | null;
  /**
   * The startup progress while starting.
   */
  startup: SessionStartup | null;
  /**
   * `starting` until the gateway is ready, `running` while it serves, `draining` while the platform waits for its work to end before it stops it, `stopping` while it is removed, `stopped` without a gateway, and `failed` when the gateway stopped with an error or cannot start.
   */
  state:
    "starting" | "running" | "draining" | "stopping" | "stopped" | "failed";
}
/**
 * How far a starting session's gateway is, as a step of a fixed sequence.
 */
export interface SessionStartup {
  /**
   * What the current step waits for.
   */
  description: string;
  /**
   * The current step, from 1.
   */
  step: number;
  steps: number;
}
