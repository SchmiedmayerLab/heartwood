/*
 * This source file is part of the Heartwood open-source project
 *
 * SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
 *
 * SPDX-License-Identifier: MIT
 */

import fs from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { publishScreenshots } from "./screenshot-output";

const filenames = ["existing.png", "new.png", "last.png"];
let root: string;
let source: string;
let destination: string;

beforeEach(() => {
  root = fs.mkdtempSync(join(tmpdir(), "heartwood-screenshot-output-"));
  source = join(root, "generated");
  destination = join(root, "destination");
  fs.mkdirSync(source);
  fs.mkdirSync(destination);
  for (const filename of filenames) {
    fs.writeFileSync(join(source, filename), `generated ${filename}`);
  }
  fs.writeFileSync(join(destination, "existing.png"), "original");
  fs.writeFileSync(join(destination, "last.png"), "last original");
  fs.writeFileSync(join(destination, "unrelated.png"), "unrelated");
  fs.writeFileSync(join(destination, "existing.png.license"), "license");
});

afterEach(() => {
  vi.restoreAllMocks();
  fs.rmSync(root, { force: true, recursive: true });
});

test("publishes the requested screenshots and preserves other files", () => {
  publishScreenshots(source, destination, filenames);

  for (const filename of filenames) {
    expect(fs.readFileSync(join(destination, filename), "utf8")).toBe(
      `generated ${filename}`,
    );
  }
  expect(fs.readFileSync(join(destination, "unrelated.png"), "utf8")).toBe(
    "unrelated",
  );
  expect(
    fs.readFileSync(join(destination, "existing.png.license"), "utf8"),
  ).toBe("license");
  expect(fs.existsSync(join(destination, ".heartwood-screenshots"))).toBe(
    false,
  );
});

test("rolls back earlier replacements and creations after a late publish failure", () => {
  const rename = fs.renameSync;
  const lateError = new Error("simulated late destination failure");
  vi.spyOn(fs, "renameSync").mockImplementation((from, to) => {
    if (to === join(destination, "last.png")) throw lateError;
    rename(from, to);
  });

  expect(() => publishScreenshots(source, destination, filenames)).toThrow(
    lateError,
  );
  expect(fs.readFileSync(join(destination, "existing.png"), "utf8")).toBe(
    "original",
  );
  expect(fs.existsSync(join(destination, "new.png"))).toBe(false);
  expect(fs.readFileSync(join(destination, "last.png"), "utf8")).toBe(
    "last original",
  );
  expect(fs.readFileSync(join(destination, "unrelated.png"), "utf8")).toBe(
    "unrelated",
  );
  expect(
    fs.readFileSync(join(destination, "existing.png.license"), "utf8"),
  ).toBe("license");
  expect(fs.existsSync(join(destination, ".heartwood-screenshots"))).toBe(
    false,
  );
});
