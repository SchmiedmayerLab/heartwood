/*
 * This source file is part of the Heartwood open-source project
 *
 * SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
 *
 * SPDX-License-Identifier: MIT
 */

import type { Page } from "@playwright/test";

/** Wait until finite animations and transitions have finished and a frame has painted. */
export const settle = async (page: Page): Promise<void> => {
  await page.evaluate(async () => {
    const finite = document
      .getAnimations()
      .filter(
        (animation) =>
          animation.effect?.getComputedTiming().endTime !== Infinity,
      );
    // A cancelled animation rejects its promise; it has stopped all the same.
    await Promise.allSettled(finite.map((animation) => animation.finished));
    await new Promise((resolve) =>
      requestAnimationFrame(() => requestAnimationFrame(resolve)),
    );
  });
};
