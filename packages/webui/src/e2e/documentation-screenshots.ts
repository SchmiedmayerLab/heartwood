/*
 * This source file is part of the Heartwood open-source project
 *
 * SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
 *
 * SPDX-License-Identifier: MIT
 */

import { join } from "node:path";
import { expect, type Page } from "@playwright/test";
import { writeBrowserFrame } from "../../scripts/browser-frame";
import { settle } from "./settle";

export const documentationScreenshotDirectory =
  process.env.HEARTWOOD_DOCUMENTATION_SCREENSHOTS;
export const documentationThemes = ["light", "dark"] as const;
type Theme = (typeof documentationThemes)[number];
const desktopViewport = { width: 1440, height: 1024 };

export async function prepareDocumentationScreenshot(page: Page, theme: Theme) {
  await page.setViewportSize(desktopViewport);
  await page.emulateMedia({ colorScheme: theme });
  await page.context().route(/https?:\/\//u, async (route) => {
    const url = new URL(route.request().url());
    if (url.hostname === "127.0.0.1" && ["4173", "4174"].includes(url.port)) {
      await route.fallback();
      return;
    }
    await route.abort("blockedbyclient");
    throw new Error(
      `Unexpected non-loopback screenshot resource: ${url.origin}`,
    );
  });
}

export async function captureDocumentationScreenshot(
  page: Page,
  scene: string,
  theme: Theme,
): Promise<void> {
  if (!documentationScreenshotDirectory) {
    throw new Error(
      "Use npm run screenshots:docs to capture documentation screenshots",
    );
  }
  expect(page.viewportSize()).toEqual(desktopViewport);
  await expect(page.locator("html")).toHaveAttribute("data-theme", theme);
  await expect(page.locator("body")).toHaveJSProperty(
    "scrollWidth",
    desktopViewport.width,
  );
  await page.evaluate(() => document.fonts.ready.then(() => undefined));
  await settle(page);
  const image = await page.screenshot({ animations: "disabled", scale: "css" });
  await writeBrowserFrame(
    page,
    image,
    theme,
    join(documentationScreenshotDirectory, `${scene}-${theme}.png`),
  );
}
