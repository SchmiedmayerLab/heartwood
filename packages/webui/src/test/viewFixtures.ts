/*
 * This source file is part of the Heartwood open-source project
 *
 * SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
 *
 * SPDX-License-Identifier: MIT
 */

import { readdirSync, readFileSync } from "node:fs";
import { resolve } from "node:path";
import type { JsonValue, ProjectionView } from "../types";

// The shared view fixtures, read at run time because the image build type-checks this
// package without them. The terminal and notebook tests render the same records.
const directory = resolve(
  import.meta.dirname,
  "../../../../fixtures/synthetic/views",
);

const readJson = (path: string): unknown =>
  JSON.parse(readFileSync(resolve(directory, path), "utf8"));

/** The shared accepted view records of `fixtures/synthetic/views/accepted`, by name. */
export const acceptedViewRecords = Object.fromEntries(
  readdirSync(resolve(directory, "accepted"))
    .filter((name) => name.endsWith(".json"))
    .map((name) => [
      name.slice(0, -".json".length),
      readJson(`accepted/${name}`) as Record<string, JsonValue>,
    ]),
);

/** The shared refused documents, each with the origin it is refused for. */
export const refusedViewCases = readJson("refused.json") as Array<{
  name: string;
  origin: unknown;
  message: unknown;
}>;

/**
 * The terminal rendering of each accepted fixture, without frame marks or indentation,
 * as `packages/cli/scripts/export_view_lines.py` writes it.
 */
export const terminalLines = Object.fromEntries(
  Object.entries(
    readJson("terminal-lines.json") as Record<string, string[]>,
  ).map(([name, lines]) => [
    name,
    lines.map((line) => line.replace(/^[┌│└] ?/u, "").trim()),
  ]),
);

/** A projected view of a record, as the session projection lists it. */
export const projectedView = (
  record: unknown,
  eventId = "event-view-1",
): ProjectionView => ({
  eventId,
  record: record as ProjectionView["record"],
  sequence: 12,
  toolCallId: "call-view-1",
  viewSha256: "a".repeat(64),
});
