/*
 * This source file is part of the Heartwood open-source project
 *
 * SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
 *
 * SPDX-License-Identifier: MIT
 */

import { acceptedViewRecords, refusedViewCases } from "./test/viewFixtures";
import type { JsonValue } from "./types";
import { parseViewRecord, viewNodes, ViewRefusal } from "./viewProfile";
import { viewProfileJsonSchema } from "./viewProfileSchema.generated";

const record = (message: unknown, origin: unknown = { kind: "agent" }) => ({
  schema_version: "heartwood.view.v1",
  origin,
  message,
});

const refusal = (value: unknown): ViewRefusal => {
  try {
    parseViewRecord(value);
  } catch (error) {
    if (error instanceof ViewRefusal) return error;
    throw error;
  }
  throw new Error("The view was accepted");
};

const textView = (text: JsonValue, data: Record<string, JsonValue> = {}) => ({
  version: "1.0",
  createSurface: {
    surfaceId: "summary",
    catalogId: "heartwood.view-catalog.v1",
    components: [
      { id: "root", component: "Column", children: ["text"] },
      { id: "text", component: "Text", text },
    ],
    dataModel: data,
  },
});

describe("view profile", () => {
  it.each(Object.entries(acceptedViewRecords))(
    "accepts the shared fixture %s",
    (_name, fixture) => {
      const parsed = parseViewRecord(fixture);
      expect(parsed.root.component.id).toBe("root");
    },
  );

  it("covers every catalog component with the shared fixtures", () => {
    const used = new Set(
      Object.values(acceptedViewRecords).flatMap((fixture) =>
        [...viewNodes(parseViewRecord(fixture).root)].map(
          (node) => node.component.component,
        ),
      ),
    );
    const catalog = viewProfileJsonSchema.$defs.ViewComponent.oneOf.map(
      (entry) => entry.$ref.replace("#/$defs/", "").replace(/Component$/u, ""),
    );
    const byName = (left: string, right: string) => left.localeCompare(right);
    expect([...used].sort(byName)).toEqual([...catalog].sort(byName));
  });

  it.each(refusedViewCases.map((entry) => [entry.name, entry] as const))(
    "refuses the shared refused fixture %s",
    (_name, entry) => {
      expect(refusal(record(entry.message, entry.origin))).toBeInstanceOf(
        ViewRefusal,
      );
    },
  );

  it.each([
    [
      "an unversioned message",
      { createSurface: textView("Summary").createSurface },
    ],
    [
      "a v0.8 message",
      { beginRendering: { surfaceId: "summary", root: "root" } },
    ],
    ["a v0.9 message", { ...textView("Summary"), version: "v0.9" }],
    ["a renderer operation", { type: "createSurface", surfaceId: "summary" }],
    ["a list of messages", [textView("Summary")]],
  ])("refuses %s", (_name, message) => {
    expect(refusal(record(message)).code).toBe("VALIDATION_FAILED");
  });

  it("refuses records without the profile version or with a forged origin", () => {
    expect(
      refusal({ origin: { kind: "system" }, message: textView("Summary") }),
    ).toBeInstanceOf(ViewRefusal);
    expect(
      refusal(record(textView("Summary"), { kind: "service" })),
    ).toBeInstanceOf(ViewRefusal);
    expect(
      refusal(record(textView("Summary"), { kind: "agent", service_id: "x" })),
    ).toBeInstanceOf(ViewRefusal);
  });

  // The same wording as the Python profile tests in packages/schemas/tests/test_views.py.
  it.each([
    "File: results.csv",
    "Ratio 2:1 at 09:30:15",
    "A token budget of 12,000 tokens",
    "Secret Santa list",
    "p < 0.05 and n<10",
    "p<alpha",
    "[1] (see above)",
    "Credentialed access was granted",
    "ID tokenization finished",
    "Pincode 560001",
    "We call the API. Key findings follow",
    "Access\nKey results",
    "api. key",
    "A passwordless sign-in",
    "<3 samples",
    "1<x<2",
    "x<y, then z>0",
    "a<b => c",
    "x<=y and z>0",
    "Groups <b and c> were merged",
    "tel: none, sms: none, urn: none",
  ])("accepts ordinary wording %j in agent views", (text) => {
    expect(() => parseViewRecord(record(textView(text)))).not.toThrow();
    expect(() =>
      parseViewRecord(record(textView({ "@path": "/note" }, { note: text }))),
    ).not.toThrow();
  });

  it.each([
    "https://example.org/a",
    "see HTTP://Example.org",
    "(javascript:alert(1))",
    "mailto:a@b",
    "data:text/html;base64,AAAA",
    "file:/etc/passwd",
    "tel:+15550100",
    "www.example.org",
    "contact researcher@example.org",
    "//example.org/path",
    "<https:x>",
    "<b>bold</b>",
    "x<img src=x>",
    "<!-- comment -->",
    "[label](target)",
    "![image](target)",
    "</b>",
    "<svg/onload=1>",
    "<a\nhref='x'>",
    "＜b＞",
    "<img 1 src=x>",
    "n<m, alpha=0.05, d>0.5",
    "<details open>",
    "  [ref]: target",
    "Password",
    "api-key",
    "API_KEY",
    "apikey",
    "api‑key",
    "pässword",
    "PIN code",
    "password123",
  ])("refuses %j in agent and service views", (text) => {
    for (const origin of [
      { kind: "agent" },
      { kind: "service", service_id: "control-service" },
    ]) {
      expect(refusal(record(textView(text), origin)).path).toBe(
        "/createSurface/components/1/text",
      );
      expect(
        refusal(record(textView({ "@path": "/note" }, { note: text }), origin))
          .path,
      ).toBe("/createSurface/dataModel/note");
    }
    expect(() =>
      parseViewRecord(record(textView(text), { kind: "system" })),
    ).not.toThrow();
  });

  it("resolves display bindings and template items", () => {
    const parsed = parseViewRecord(
      acceptedViewRecords["agent-analysis-summary"],
    );
    const texts = [...viewNodes(parsed.root)].flatMap((node) =>
      node.component.component === "Text" ? [node.component.text] : [],
    );
    expect(texts.every((text) => typeof text === "string")).toBe(true);
  });

  it("refuses bound values that do not fit and oversized views", () => {
    expect(
      refusal(record(textView({ "@path": "/note" }, { note: 3 }))).message,
    ).toBe("Bound value does not fit the component");
    expect(
      refusal(record(textView("x".repeat(2001)), { kind: "system" })).code,
    ).toBe("VALIDATION_FAILED");
    const long = Array.from({ length: 20 }, () => "y".repeat(1990));
    expect(
      refusal(record(textView("Summary", { long }), { kind: "system" }))
        .message,
    ).toBe("Data model exceeds 32768 bytes");
  });

  // Cases where Python's re and JavaScript's RegExp differ, with the Python profile's verdicts.
  it.each([
    ["credentıal", false],
    ["apı key", false],
    ["www.ıx", false],
    ["<ı>", false],
    ["passwordı", true],
    ["<b\u0085>", false],
    ["<div\u001cx>", false],
    ["javascript:\u0085", true],
    ["a\r[x]: y", true],
    ["a [x]: y", true],
  ])("decides %j as the Python profile does", (text, accepted) => {
    const decide = () => parseViewRecord(record(textView(text)));
    if (accepted) expect(decide).not.toThrow();
    else expect(decide).toThrow(ViewRefusal);
  });

  it("refuses unpaired surrogates", () => {
    expect(
      refusal(record(textView("\ud800"), { kind: "system" })).message,
    ).toBe("View strings must be valid Unicode");
  });

  it("refuses numbers beyond the limit in components", () => {
    const withComponent = (component: Record<string, unknown>) => {
      const message = textView("Summary");
      const surface = message.createSurface as {
        components: Array<Record<string, unknown>>;
      };
      (surface.components[0]?.children as string[]).push(
        component.id as string,
      );
      surface.components.push(component);
      return record(message, { kind: "system" });
    };
    for (const value of [10 ** 15 + 2, -(10 ** 16), 1e300]) {
      expect(
        refusal(
          withComponent({
            id: "metric",
            component: "Metric",
            label: "Rows",
            value,
          }),
        ),
      ).toBeInstanceOf(ViewRefusal);
    }
    expect(
      refusal(
        withComponent({
          id: "progress",
          component: "Progress",
          value: 0,
          max: 1e17,
        }),
      ),
    ).toBeInstanceOf(ViewRefusal);
    expect(() =>
      parseViewRecord(
        withComponent({
          id: "metric",
          component: "Metric",
          label: "Rows",
          value: 10 ** 15,
        }),
      ),
    ).not.toThrow();
  });

  it("refuses deep nesting without exhausting the stack", () => {
    let nested: unknown = [];
    for (let level = 0; level < 30_000; level += 1) nested = [nested];
    expect(
      refusal(
        record(textView({ "@path": "/deep" }, { deep: nested as JsonValue })),
      ).message,
    ).toBe("View nests deeper than 16 levels");
  });

  it("accepts records as the gateway projects them, with defaults filled in", () => {
    const components = Array.from({ length: 199 }, (_, index) => ({
      id: `t${index}`,
      component: "Text",
      text: "x".repeat(270),
      variant: "body",
    }));
    const message = {
      version: "1.0",
      createSurface: {
        surfaceId: "long",
        catalogId: "heartwood.view-catalog.v1",
        components: [
          {
            id: "root",
            component: "Column",
            children: components.map((component) => component.id),
          },
          ...components,
        ],
        dataModel: {},
      },
    };
    // Larger than 64 KiB only because of the filled-in variant.
    expect(JSON.stringify(message).length).toBeGreaterThan(64 * 1024);
    expect(() =>
      parseViewRecord(record(message, { kind: "system" })),
    ).not.toThrow();
  });
});
