/*
 * This source file is part of the Heartwood open-source project
 *
 * SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
 *
 * SPDX-License-Identifier: MIT
 */

import { fileURLToPath } from "node:url";
import react from "@vitejs/plugin-react";
import { defineConfig } from "vitest/config";

// The default build is the session gateway's page in dist/. The console mode builds the
// platform console's page in dist-console/, so neither bundle contains the other page.
export default defineConfig(({ mode }) => ({
  base: "./",
  plugins: [react()],
  build:
    mode === "console" ?
      {
        outDir: "dist-console",
        rollupOptions: {
          input: fileURLToPath(new URL("./console.html", import.meta.url)),
        },
      }
    : {},
  server: {
    host: "127.0.0.1",
    port: 5173,
  },
  preview: {
    host: "127.0.0.1",
    port: 4173,
  },
  test: {
    coverage: {
      exclude: [
        "src/e2e/**/*",
        "src/main.tsx",
        "src/console/main.tsx",
        "src/test/**/*",
        "src/types.ts",
      ],
      include: ["src/**/*.{ts,tsx}"],
      provider: "v8",
      reporter: ["text", "lcov"],
      thresholds: {
        branches: 80,
        functions: 80,
        lines: 80,
        statements: 80,
      },
    },
    environment: "jsdom",
    exclude: ["src/e2e/**/*", "node_modules/**/*", "dist/**/*"],
    globals: true,
    setupFiles: ["./src/test/setup.ts"],
  },
}));
