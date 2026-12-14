/*
 * This source file is part of the Heartwood open-source project
 *
 * SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
 *
 * SPDX-License-Identifier: MIT
 */

import fs from "node:fs";
import { join } from "node:path";

/** Publish only the requested files, keeping their previous contents until all replacements succeed. */
export function publishScreenshots(
  source: string,
  destination: string,
  filenames: readonly string[],
): void {
  fs.mkdirSync(destination, { recursive: true });
  const transaction = join(destination, ".heartwood-screenshots");
  // Reserve one transaction per destination. A failed rollback leaves its backups here.
  fs.mkdirSync(transaction);
  const next = join(transaction, "next");
  const previous = join(transaction, "previous");
  const replaced: string[] = [];
  const backups = new Set<string>();
  let keepBackups = false;
  try {
    fs.mkdirSync(next);
    fs.mkdirSync(previous);
    for (const filename of filenames) {
      fs.copyFileSync(join(source, filename), join(next, filename));
      const target = join(destination, filename);
      const existing = fs.lstatSync(target, { throwIfNoEntry: false });
      if (existing !== undefined) {
        if (!existing.isFile()) {
          throw new Error(
            `Screenshot destination is not a regular file: ${target}`,
          );
        }
        fs.linkSync(target, join(previous, filename));
        backups.add(filename);
      }
    }

    for (const filename of filenames) {
      fs.renameSync(join(next, filename), join(destination, filename));
      replaced.push(filename);
    }
  } catch (error) {
    const rollbackErrors = [];
    for (const filename of replaced.toReversed()) {
      const target = join(destination, filename);
      try {
        if (backups.has(filename))
          fs.renameSync(join(previous, filename), target);
        else fs.unlinkSync(target);
      } catch (rollbackError) {
        rollbackErrors.push(rollbackError);
      }
    }
    if (rollbackErrors.length > 0) {
      keepBackups = true;
      throw new AggregateError(
        [error, ...rollbackErrors],
        `Could not restore every screenshot. Recovery files are in ${transaction}`,
        { cause: error },
      );
    }
    throw error;
  } finally {
    if (!keepBackups) fs.rmSync(transaction, { force: true, recursive: true });
  }
}
