/*
 * This source file is part of the Heartwood open-source project
 *
 * SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
 *
 * SPDX-License-Identifier: MIT
 */

import { describe, expect, it } from "vitest";
import type { PlatformProjection } from "../platformProjection.generated";
import { platformProjectionJsonSchema } from "../platformProjectionSchema.generated";
import { projectionFixture as readFixture } from "../test/projectionFixture";
import { parseViewRecord, viewNodes } from "../viewProfile";
import {
  parseProjection,
  projectView,
  sessionAddress,
  sessionStateLabels,
} from "./projectViews";

const projection = (): PlatformProjection => {
  const parsed = parseProjection(structuredClone(projectionFixture));
  if (parsed === null) throw new Error("the fixture is a projection");
  return parsed;
};

const project = (name: string) => {
  const found = projection().projects.find((item) => item.project_id === name);
  if (found === undefined) throw new Error(`No project ${name}`);
  return found;
};

const projectionFixture = readFixture();

describe("the console's project views", () => {
  it("names every state of the shared vocabulary", () => {
    const states = platformProjectionJsonSchema.$defs.SessionState.enum;
    expect(Object.keys(sessionStateLabels)).toEqual([...states]);
  });

  it("accepts the shared fixture and refuses what is not a projection", () => {
    expect(projection().projects).toHaveLength(7);
    const changed = structuredClone(projectionFixture) as {
      projects: Array<{ session: { state: string } | null }>;
    };
    const session = changed.projects[1]?.session;
    if (session) session.state = "paused";
    expect(parseProjection(changed)).toBeNull();
    expect(parseProjection({ projects: [] })).toBeNull();
    expect(parseProjection(null)).toBeNull();
  });

  it("builds one system view of the profile for every project", () => {
    for (const item of projection().projects) {
      const { view, offers } = projectView(item);
      const parsed = parseViewRecord(view.record);
      expect(parsed.origin).toEqual({ kind: "system" });
      const controls = [...viewNodes(parsed.root)].flatMap((node) =>
        node.component.component === "Control" ? [node.component] : [],
      );
      // Each offered operation is one platform-change control, and nothing else is.
      expect(controls.map((control) => control.request)).toEqual(
        item.operations.map((offer) => ({
          kind: "platform-change",
          operation: offer.operation.kind,
          arguments: { project: item.project_id },
        })),
      );
      expect(
        controls.map((control) => offers.get(control.id)?.operation),
      ).toEqual(item.operations.map((offer) => offer.operation));
    }
  });

  it("shows the state, the startup step and the failure", () => {
    const texts = (name: string) =>
      [
        ...viewNodes(
          parseViewRecord(projectView(project(name)).view.record).root,
        ),
      ]
        .flatMap((node) =>
          node.component.component === "Text" ?
            [node.component.text as string]
          : [],
        )
        .join("\n");
    expect(texts("demo")).toContain("No session.");
    expect(texts("analysis")).toContain("Starting.");
    expect(texts("analysis")).toContain("Step 2 of 3: Preparing the gateway");
    expect(texts("imaging")).toContain("Draining.");
    expect(texts("notes")).toContain("Stopping.");
    expect(texts("survey")).toContain("Stopped.");
    expect(texts("trial")).toContain(
      "Failed. The gateway image cannot be pulled.",
    );
  });

  it("opens only a serving session at an https origin", () => {
    const cohort = project("cohort").session;
    const starting = project("analysis").session;
    expect(cohort && sessionAddress(cohort)).toBe(
      "https://0000000000000002.sessions.example.test/",
    );
    expect(starting && sessionAddress(starting)).toBeNull();
    if (cohort === null) throw new Error("cohort has a session");
    expect(sessionAddress({ ...cohort, origin: null })).toBeNull();
    expect(
      sessionAddress({ ...cohort, origin: "http://cohort.example.test" }),
    ).toBeNull();
    expect(sessionAddress({ ...cohort, origin: "not a url" })).toBeNull();
  });
});
