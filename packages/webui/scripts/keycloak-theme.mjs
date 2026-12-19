/*
 * This source file is part of the Heartwood open-source project
 *
 * SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
 *
 * SPDX-License-Identifier: MIT
 */

// Build the stylesheet and script of the Keycloak login theme and write them into the
// chart, which ships the theme to Keycloak in a ConfigMap. Keycloak serves theme files
// under a path that changes only with its own version and lets browsers keep them for
// 30 days, so each file name carries a hash of its content and theme.properties names
// the current files. With --check, fail when the committed files differ from a build.

import { createHash } from "node:crypto";
import { mkdir, readdir, readFile, rm, writeFile } from "node:fs/promises";
import { dirname, join, relative, resolve } from "node:path";

import { build } from "vite";

const packageDirectory = resolve(dirname(resolve(process.argv[1])), "..");
const repositoryRoot = resolve(packageDirectory, "../..");
const login = join(
  repositoryRoot,
  "reference-platform/chart/heartwood-platform/files/keycloak-theme/login",
);
const properties = join(login, "theme.properties");
// Each built file, its directory under resources/ and the theme.properties key naming it.
const outputs = [
  { built: "css/theme.css", directory: "css", key: "styles" },
  { built: "js/theme.js", directory: "js", key: "scripts" },
];
const checkOnly = process.argv.includes("--check");

await build({
  root: packageDirectory,
  mode: "keycloak-theme",
  logLevel: "warn",
});

const expected = new Map();
let themeProperties = await readFile(properties, "utf8");
for (const output of outputs) {
  const content = await readFile(
    join(packageDirectory, "dist-keycloak-theme", output.built),
    "utf8",
  );
  const hash = createHash("sha256").update(content).digest("hex").slice(0, 12);
  const [name, extension] = output.built.split("/")[1].split(".");
  const file = `${output.directory}/${name}-${hash}.${extension}`;
  expected.set(join(login, "resources", file), content);
  const line = new RegExp(`^${output.key}=.*$`, "m");
  if (!line.test(themeProperties))
    throw new Error(`theme.properties has no ${output.key} line.`);
  themeProperties = themeProperties.replace(line, `${output.key}=${file}`);
}
expected.set(properties, themeProperties);

// The files that a build writes, and any earlier build's files that it replaces.
const present = new Map();
for (const output of outputs) {
  const directory = join(login, "resources", output.directory);
  const names = await readdir(directory).catch(() => []);
  for (const name of names) {
    const path = join(directory, name);
    present.set(path, await readFile(path, "utf8"));
  }
}
present.set(properties, await readFile(properties, "utf8"));

const stale = [...expected].filter(
  ([path, content]) => present.get(path) !== content,
);
const superseded = [...present.keys()].filter((path) => !expected.has(path));

if (checkOnly) {
  const paths = [...stale.map(([path]) => path), ...superseded];
  if (paths.length > 0) {
    console.error(
      "The Keycloak theme files are stale; run npm run keycloak-theme:\n  " +
        paths.map((path) => relative(repositoryRoot, path)).join("\n  "),
    );
    process.exit(1);
  }
} else {
  for (const path of superseded) await rm(path);
  for (const [path, content] of stale) {
    await mkdir(dirname(path), { recursive: true });
    await writeFile(path, content);
  }
}
