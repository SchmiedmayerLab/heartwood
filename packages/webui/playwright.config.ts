/*
 * This source file is part of the Heartwood open-source project
 *
 * SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
 *
 * SPDX-License-Identifier: MIT
 */

import { defineConfig, devices } from "@playwright/test";

const capturingDocumentation = Boolean(
  process.env.HEARTWOOD_DOCUMENTATION_SCREENSHOTS,
);

export default defineConfig({
  testDir: "./src/e2e",
  webServer: [
    {
      command: "npm run preview -- --port 4173 --strictPort",
      reuseExistingServer: !process.env.CI && !capturingDocumentation,
      url: "http://127.0.0.1:4173",
    },
    // The platform console's page, built by npm run build:console.
    {
      command: "npm run preview -- --mode console --port 4174 --strictPort",
      reuseExistingServer: !process.env.CI && !capturingDocumentation,
      url: "http://127.0.0.1:4174/console.html",
    },
  ],
  use: {
    baseURL: "http://127.0.0.1:4173",
    trace: "retain-on-failure",
  },
  projects: [
    {
      name: "chromium",
      use: { ...devices["Desktop Chrome"] },
    },
  ],
});
