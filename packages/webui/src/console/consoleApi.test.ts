/*
 * This source file is part of the Heartwood open-source project
 *
 * SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
 *
 * SPDX-License-Identifier: MIT
 */

import { describe, expect, it } from "vitest";
import { signInUrl } from "./consoleApi";

describe("signInUrl", () => {
  it("takes only a path on the console's own origin", () => {
    expect(signInUrl({ sign_in_url: "/oauth/sign-in?fresh=1" })).toBe(
      "/oauth/sign-in?fresh=1",
    );
    const absolute = new URL("/oauth/sign-in?fresh=1", window.location.origin);
    expect(signInUrl({ sign_in_url: absolute.href })).toBe(
      absolute.pathname + absolute.search,
    );
    absolute.username = "another-user";
    for (const url of [
      absolute.href,
      window.location.origin + "//attacker.example/sign-in",
      "//attacker.example/sign-in",
      "/\\attacker.example/sign-in",
      "/\t/attacker.example/sign-in",
      "/\n\\attacker.example/sign-in",
      "https://attacker.example/sign-in",
      "oauth/sign-in",
    ])
      expect(signInUrl({ sign_in_url: url })).toBeUndefined();
    expect(signInUrl({ error: "refused" })).toBeUndefined();
    expect(signInUrl(null)).toBeUndefined();
  });
});
