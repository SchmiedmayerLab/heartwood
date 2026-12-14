/*
 * This source file is part of the Heartwood open-source project
 *
 * SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
 *
 * SPDX-License-Identifier: MIT
 */

import AccessibilityScanner from "@axe-core/playwright";
import { expect, test, type Page } from "@playwright/test";

// The console's own policy, so a page that needs anything else fails here.
const contentSecurityPolicy =
  "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'";
test.use({ baseURL: "http://127.0.0.1:4174" });

// Set to a directory to keep a screenshot of each layout.
const screenshotDirectory = process.env.HEARTWOOD_CONSOLE_SCREENSHOTS;

const openConsole = async (page: Page, signedIn: boolean): Promise<void> => {
  await page.route("**/console.html", async (route) => {
    const response = await route.fetch();
    await route.fulfill({
      response,
      headers: {
        ...response.headers(),
        "content-security-policy": contentSecurityPolicy,
      },
    });
  });
  await page.route("**/api/session", (route) =>
    signedIn ?
      route.fulfill({
        json: { name: "Synthetic Researcher", csrf_token: "synthetic-csrf" },
      })
    : route.fulfill({ status: 401, json: { error: "not signed in" } }),
  );
  await page.addInitScript(() => {
    document.addEventListener("securitypolicyviolation", (event) => {
      const recorded = window as unknown as { violations?: string[] };
      recorded.violations = [
        ...(recorded.violations ?? []),
        event.violatedDirective,
      ];
    });
  });
  await page.goto("/console.html");
};

const policyViolations = (page: Page): Promise<string[]> =>
  page.evaluate(
    () => (window as unknown as { violations?: string[] }).violations ?? [],
  );

for (const [name, colorScheme, width, height] of [
  ["light", "light", 1440, 900],
  ["dark", "dark", 1440, 900],
  ["phone-light", "light", 390, 844],
  ["phone-dark", "dark", 390, 844],
] as const)
  for (const signedIn of [true, false])
    test(`renders the console entry ${signedIn ? "signed in" : "signed out"} in ${name}`, async ({
      page,
    }) => {
      await page.emulateMedia({ colorScheme });
      await page.setViewportSize({ width, height });
      await openConsole(page, signedIn);
      await expect(page.locator("html")).toHaveAttribute(
        "data-theme",
        colorScheme,
      );
      if (signedIn) {
        await expect(page.getByText("Synthetic Researcher")).toBeVisible();
        await expect(
          page.getByRole("button", { name: "Sign out" }),
        ).toBeVisible();
      } else {
        await expect(page.getByRole("link", { name: "Sign in" })).toBeVisible();
      }
      await expect(page.locator("body")).toHaveJSProperty("scrollWidth", width);
      const results = await new AccessibilityScanner({ page }).analyze();
      expect(results.violations).toEqual([]);
      expect(await policyViolations(page)).toEqual([]);
      if (screenshotDirectory !== undefined)
        await page.screenshot({
          path: `${screenshotDirectory}/${signedIn ? "signed-in" : "signed-out"}-${name}.png`,
          fullPage: true,
        });
    });

test("follows a change of the system appearance without a toggle", async ({
  page,
}) => {
  await page.emulateMedia({ colorScheme: "light" });
  await openConsole(page, true);
  await expect(page.locator("html")).toHaveAttribute("data-theme", "light");
  await page.emulateMedia({ colorScheme: "dark" });
  await expect(page.locator("html")).toHaveAttribute("data-theme", "dark");
  await expect(page.getByRole("button", { name: /mode/ })).toHaveCount(0);
});
