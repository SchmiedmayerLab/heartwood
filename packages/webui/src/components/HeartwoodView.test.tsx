/*
 * This source file is part of the Heartwood open-source project
 *
 * SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
 *
 * SPDX-License-Identifier: MIT
 */

import { fireEvent, render, screen, within } from "@testing-library/react";
import {
  acceptedViewRecords,
  projectedView,
  refusedViewCases,
} from "../test/viewFixtures";
import type { JsonValue } from "../types";
import * as profile from "../viewProfile";
import { HeartwoodView } from "./HeartwoodView";

const fixture = (name: string): Record<string, JsonValue> => {
  const record = acceptedViewRecords[name];
  if (record === undefined) throw new Error(`No fixture ${name}`);
  return record;
};

const statusWords = {
  success: "OK",
  warning: "Warning",
  error: "Error",
  running: "Running",
  pending: "Pending",
  inactive: "Inactive",
  unknown: "Unknown",
};

/** The text every interface shows for a resolved node, as the terminal renders it. */
const expectedTexts = (node: profile.ViewNode): string[] => {
  const component = node.component;
  const strings = (...values: unknown[]) =>
    values.flatMap((value) =>
      typeof value === "string" || typeof value === "number" ?
        [String(value)]
      : [],
    );
  switch (component.component) {
    case "Card":
      return strings(component.title);
    case "Tabs":
      return component.tabs.flatMap((tab) => strings(tab.title));
    case "Text":
      return strings(component.text);
    case "Facts":
      return component.items.flatMap((item) => strings(item.label, item.value));
    case "Table":
      return [
        ...component.columns.map((column) => column.label),
        ...node.rows.flatMap((row) =>
          component.columns.flatMap((column) => {
            const cell = row[column.key];
            return (
              cell === undefined || cell === null ? ["-"]
              : typeof cell === "boolean" ? [cell ? "yes" : "no"]
              : strings(cell)
            );
          }),
        ),
      ];
    case "Metric":
      return strings(
        component.label,
        component.value,
        component.unit,
        component.comparison,
      );
    case "Status":
      return [statusWords[component.state], ...strings(component.label)];
    case "Progress":
      return strings(component.label);
    case "Timeline":
      return component.items.flatMap((item) =>
        strings(item.title, item.time, item.detail),
      );
    case "Reference":
      return ["unavailable"];
    case "TextField":
    case "CheckBox":
      return strings(component.label);
    case "ChoicePicker":
      return [
        ...strings(component.label),
        ...component.options.flatMap((option) => strings(option.label)),
      ];
    case "Control":
      return [...strings(component.label), profile.controlSummary(component)];
    default:
      return [];
  }
};

describe("HeartwoodView", () => {
  it.each(Object.keys(acceptedViewRecords))(
    "renders the shared fixture %s with its terminal content",
    (name) => {
      const record = fixture(name);
      const { container } = render(
        <HeartwoodView
          disabled={false}
          view={projectedView(record)}
          onPress={vi.fn()}
        />,
      );
      const parsed = profile.parseViewRecord(record);
      const content = container.textContent;
      for (const node of profile.viewNodes(parsed.root)) {
        for (const expected of expectedTexts(node)) {
          expect(content).toContain(expected);
        }
      }
      const section = container.querySelector("article") ?? container;
      expect(section).toHaveAttribute("data-origin", parsed.origin.kind);
      const label = profile.originLabel(parsed.origin);
      if (label === null) {
        expect(content).not.toContain("not verified by Heartwood");
      } else {
        expect(within(section).getByText(label)).toBeVisible();
      }
      expect(container.querySelector("a, img, script, iframe")).toBeNull();
    },
  );

  it("shows links, autolinks, email addresses and images as plain text", () => {
    const text = [
      "https://example.org/a",
      "www.example.org",
      "researcher@example.org",
      "[label](target)",
      "![image](target.png)",
      "<img src=x onerror=alert(1)>",
      "<b>bold</b>",
    ].join("\n");
    const record = {
      schema_version: "heartwood.view.v1",
      origin: { kind: "system" },
      message: {
        version: "1.0",
        createSurface: {
          surfaceId: "links",
          catalogId: "heartwood.view-catalog.v1",
          components: [
            { id: "root", component: "Column", children: ["text", "facts"] },
            { id: "text", component: "Text", text },
            {
              id: "facts",
              component: "Facts",
              items: [{ label: "Site", value: { "@path": "/site" } }],
            },
          ],
          dataModel: { site: "https://example.org" },
        },
      },
    };
    const { container } = render(
      <HeartwoodView
        disabled={false}
        view={projectedView(record)}
        onPress={vi.fn()}
      />,
    );
    expect(container.querySelector("a, img, b")).toBeNull();
    expect(container.querySelector(".view-text")?.textContent).toBe(text);
    expect(screen.getByText("https://example.org")).toBeVisible();
  });

  it.each(refusedViewCases.map((entry) => [entry.name, entry] as const))(
    "renders nothing of the refused fixture %s",
    (_name, entry) => {
      const { container } = render(
        <HeartwoodView
          disabled={false}
          view={projectedView({
            schema_version: "heartwood.view.v1",
            origin: entry.origin as JsonValue,
            message: entry.message as JsonValue,
          })}
          onPress={vi.fn()}
        />,
      );
      const section = screen.getByRole("article", { name: "View not shown" });
      expect(section).toHaveTextContent("a".repeat(64));
      expect(container.textContent).toMatch(
        new RegExp(
          `^This view cannot be shown in the browser\\.View SHA-256${"a".repeat(64)}Reason(?:VALIDATION_FAILED|INTEGRITY_ERROR)$`,
          "u",
        ),
      );
      expect(
        container.querySelector("button, input, textarea, table"),
      ).toBeNull();
    },
  );

  it("refuses components outside the catalog when validation is bypassed", () => {
    const parsed = profile.parseViewRecord(fixture("agent-analysis-summary"));
    const root = parsed.root;
    const smuggled = {
      ...root,
      children: [
        ...root.children,
        {
          ...root.children[0],
          component: { id: "image", component: "Image", url: "x.png" },
        },
      ],
    } as unknown as profile.ViewNode;
    const spy = vi
      .spyOn(profile, "parseViewRecord")
      .mockReturnValue({ ...parsed, root: smuggled });
    const { container } = render(
      <HeartwoodView
        disabled={false}
        view={projectedView(fixture("agent-analysis-summary"))}
        onPress={vi.fn()}
      />,
    );
    expect(screen.getByText("COMPONENT_NOT_IN_CATALOG")).toBeVisible();
    expect(container.textContent).not.toContain("Cohort summary");
    expect(container.querySelector("img, table")).toBeNull();
    spy.mockRestore();
  });

  it("sends a press with the values of the inputs the control binds", () => {
    const onPress = vi.fn();
    render(
      <HeartwoodView
        disabled={false}
        view={projectedView(fixture("agent-request-form"), "event-form")}
        onPress={onPress}
      />,
    );
    fireEvent.change(screen.getByLabelText("Additional hours"), {
      target: { value: "20" },
    });
    fireEvent.click(screen.getByRole("checkbox", { name: "Large memory" }));
    fireEvent.click(
      screen.getByRole("checkbox", { name: "Notify me when decided" }),
    );
    // Entering values transmits nothing; only a press does.
    expect(onPress).not.toHaveBeenCalled();
    const control = screen.getByRole("button", { name: "Review request" });
    expect(control).toHaveAccessibleDescription(
      "Opens a review of platform request allocation.increase",
    );
    fireEvent.click(control);
    expect(onPress).toHaveBeenCalledExactlyOnceWith({
      view_event_id: "event-form",
      control_id: "submit",
      scope: "",
      values: {
        "/request/hours": "20",
        "/request/partitions": ["gpu", "large-memory"],
        "/request/notify": true,
      },
    });
  });

  it("disables controls while busy and in system views", () => {
    const { rerender } = render(
      <HeartwoodView
        disabled
        view={projectedView(fixture("agent-request-form"))}
        onPress={vi.fn()}
      />,
    );
    expect(
      screen.getByRole("button", { name: "Review request" }),
    ).toBeDisabled();
    rerender(
      <HeartwoodView
        disabled={false}
        view={projectedView(fixture("system-requests"))}
        onPress={vi.fn()}
      />,
    );
    expect(
      screen.getByRole("button", { name: "Review approval" }),
    ).toBeDisabled();
  });

  it("keeps nothing of a replaced view", () => {
    const record = fixture("agent-request-form");
    const { container, rerender } = render(
      <HeartwoodView
        disabled={false}
        view={projectedView(record, "event-first")}
        onPress={vi.fn()}
      />,
    );
    const first = screen.getByLabelText("Additional hours");
    fireEvent.change(first, { target: { value: "20" } });
    rerender(
      <HeartwoodView
        disabled={false}
        view={projectedView(record, "event-second")}
        onPress={vi.fn()}
      />,
    );
    // The replacing view is a new tree; no element of the first one remains.
    expect(container.contains(first)).toBe(false);
    expect(screen.getByLabelText("Additional hours")).toHaveValue("");
  });

  it("shows only the digest when a view fails to render", () => {
    const parsed = profile.parseViewRecord(fixture("agent-analysis-summary"));
    // A table without rows fails inside its renderer, after other parts rendered.
    for (const node of profile.viewNodes(parsed.root)) {
      if (node.component.component === "Table") {
        node.rows = null as unknown as profile.ViewNode["rows"];
      }
    }
    const spy = vi.spyOn(profile, "parseViewRecord").mockReturnValue(parsed);
    const error = vi
      .spyOn(console, "error")
      .mockImplementation(() => undefined);
    const { container } = render(
      <HeartwoodView
        disabled={false}
        view={projectedView(fixture("agent-analysis-summary"))}
        onPress={vi.fn()}
      />,
    );
    expect(screen.getByText("RENDERING_FAILED")).toBeVisible();
    expect(container.textContent).not.toContain("Cohort summary");
    spy.mockRestore();
    error.mockRestore();
  });

  it("treats any validation failure as a refusal", () => {
    const spy = vi.spyOn(profile, "parseViewRecord").mockImplementation(() => {
      throw new RangeError("Maximum call stack size exceeded");
    });
    const { container } = render(
      <HeartwoodView
        disabled={false}
        view={projectedView(fixture("system-planning"))}
        onPress={vi.fn()}
      />,
    );
    expect(screen.getByText("VALIDATION_FAILED")).toBeVisible();
    expect(container.textContent).not.toContain("Research planning");
    spy.mockRestore();
  });

  it("names each repeated component apart", () => {
    const record = {
      schema_version: "heartwood.view.v1",
      origin: { kind: "agent" },
      message: {
        version: "1.0",
        createSurface: {
          surfaceId: "repeated",
          catalogId: "heartwood.view-catalog.v1",
          components: [
            { id: "root", component: "Column", children: ["submit", "submit"] },
            {
              id: "submit",
              component: "Control",
              label: "Review request",
              request: {
                kind: "platform-request",
                operation: "allocation.increase",
              },
            },
          ],
          dataModel: {},
        },
      },
    };
    render(
      <HeartwoodView
        disabled={false}
        view={projectedView(record)}
        onPress={vi.fn()}
      />,
    );
    const controls = screen.getAllByRole("button", { name: "Review request" });
    expect(controls).toHaveLength(2);
    const described = controls.map((control) =>
      control.getAttribute("aria-describedby"),
    );
    expect(new Set(described).size).toBe(2);
  });

  it("marks every tab but the selected one inactive", () => {
    render(
      <HeartwoodView
        disabled={false}
        view={projectedView(fixture("system-allocations"))}
        onPress={vi.fn()}
      />,
    );
    const panels = document.querySelectorAll('[role="tabpanel"]');
    expect(
      [...panels].map((panel) => panel.getAttribute("data-state")),
    ).toEqual(["active", "inactive"]);
    for (const panel of panels) {
      expect(panel).toHaveAccessibleName(/^(?:Compute|Storage)$/u);
    }
    fireEvent.mouseDown(screen.getByRole("tab", { name: "Storage" }));
    expect(
      [...panels].map((panel) => panel.getAttribute("data-state")),
    ).toEqual(["inactive", "active"]);
  });
});
