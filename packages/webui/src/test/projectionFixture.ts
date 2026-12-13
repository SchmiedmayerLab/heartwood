/*
 * This source file is part of the Heartwood open-source project
 *
 * SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
 *
 * SPDX-License-Identifier: MIT
 */

import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import type { PlatformAdministration } from "../platformAdministration.generated";
import type { PlatformProjection } from "../platformProjection.generated";

/**
 * The shared console projection with a project in every session state, read at run time
 * because the image build type-checks this package without the repository fixtures. A
 * control service test checks that the reference platform projects the same document.
 */
export const projectionFixture = (): PlatformProjection =>
  JSON.parse(
    readFileSync(
      resolve(
        import.meta.dirname,
        "../../../../fixtures/synthetic/platform-contract/platform-projection.json",
      ),
      "utf8",
    ),
  ) as PlatformProjection;

/** The path of a fetch request, as the console's page names it. */
export const requestPath = (input: RequestInfo | URL): string =>
  typeof input === "string" ? input
  : input instanceof URL ? input.pathname
  : new URL(input.url).pathname;

/** The shared administration document of an administrator, read like the projection. */
export const administrationFixture = (): PlatformAdministration =>
  JSON.parse(
    readFileSync(
      resolve(
        import.meta.dirname,
        "../../../../fixtures/synthetic/platform-contract/platform-administration.json",
      ),
      "utf8",
    ),
  ) as PlatformAdministration;
