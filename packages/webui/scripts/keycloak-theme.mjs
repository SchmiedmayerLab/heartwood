/*
 * This source file is part of the Heartwood open-source project
 *
 * SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
 *
 * SPDX-License-Identifier: MIT
 */

// Build the Keycloak login theme's stylesheet and script and write them into the chart,
// which ships the theme to Keycloak in a ConfigMap. The class lists of theme.properties
// that stand for Grove's Button, Input and Label are taken from the markup that those
// components render, so the theme follows a change of the console's components.
// Keycloak serves theme files under a path that changes only with its own version and
// lets browsers keep them for 30 days, so each built file's name carries a hash of its
// content and theme.properties names the current files. Every class that the theme's
// templates and theme.properties name must be defined by the stylesheet. With --check,
// fail when the committed files differ from a build.

import { createHash } from "node:crypto";
import { mkdir, readdir, readFile, rm, writeFile } from "node:fs/promises";
import { dirname, join, relative, resolve } from "node:path";

import { Button } from "@schmiedmayerlab/grove-design-system/components/Button";
import { Input } from "@schmiedmayerlab/grove-design-system/components/Input";
import { Label } from "@schmiedmayerlab/grove-design-system/components/Label";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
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
// Classes of the templates that no rule styles: hooks for Keycloak's scripts and
// markup that only carries the console's structure.
const unstyled = new Set(["heartwood-mark"]);
const checkOnly = process.argv.includes("--check");

const entities = { amp: "&", quot: '"', "#x27": "'", lt: "<", gt: ">" };

/** The class list of a component's rendered root element, which must be `tag`. */
const classes = (tag, component, props = {}, ...children) => {
  const markup = renderToStaticMarkup(
    createElement(component, props, ...children),
  );
  const match = /^<([a-z]+)[^>]* class="([^"]*)"/.exec(markup);
  if (match?.[1] !== tag)
    throw new Error(`${markup} is no ${tag} element with a class attribute.`);
  return match[2]
    .replace(/&(amp|quot|#x27|lt|gt);/g, (_, name) => entities[name])
    .split(/\s+/)
    .filter(Boolean);
};

/** Replace the value of a `key = value` line of theme.properties. */
const setProperty = (text, key, value) => {
  const line = new RegExp(`^${key} ?=.*$`, "m");
  if (!line.test(text)) throw new Error(`theme.properties has no ${key} line.`);
  // The spaces around = keep each class name a separate word for the Tailwind scan.
  return text.replace(line, () => (value ? `${key} = ${value}` : `${key} =`));
};

// The shared classes of both button variants form kcButtonClass; each variant adds its own.
const primaryButton = classes("button", Button, {}, "x");
const outlineButton = classes("button", Button, { variant: "outline" }, "x");
const sharedButton = primaryButton.filter((name) =>
  outlineButton.includes(name),
);
const derived = {
  kcButtonClass: sharedButton,
  kcButtonPrimaryClass: primaryButton.filter(
    (name) => !sharedButton.includes(name),
  ),
  kcButtonDefaultClass: outlineButton.filter(
    (name) => !sharedButton.includes(name),
  ),
  kcInputClass: classes("input", Input),
  kcLabelClass: classes("label", Label, {}, "x"),
};

const committedProperties = await readFile(properties, "utf8");
let themeProperties = committedProperties;
for (const [key, names] of Object.entries(derived))
  themeProperties = setProperty(themeProperties, key, names.join(" "));
// The stylesheet build scans theme.properties for the class names it needs, so a
// changed component's classes are written, or reported, before the build.
if (themeProperties !== committedProperties) {
  if (checkOnly) {
    console.error(
      "The Keycloak theme's component classes are stale; run npm run keycloak-theme:\n  " +
        relative(repositoryRoot, properties),
    );
    process.exit(1);
  }
  await writeFile(properties, themeProperties);
}

await build({
  root: packageDirectory,
  mode: "keycloak-theme",
  logLevel: "warn",
});

const expected = new Map();
let stylesheet = "";
for (const output of outputs) {
  const content = await readFile(
    join(packageDirectory, "dist-keycloak-theme", output.built),
    "utf8",
  );
  if (output.directory === "css") stylesheet = content;
  const hash = createHash("sha256").update(content).digest("hex").slice(0, 12);
  const [name, extension] = output.built.split("/")[1].split(".");
  const file = `${output.directory}/${name}-${hash}.${extension}`;
  expected.set(join(login, "resources", file), content);
  themeProperties = themeProperties.replace(
    new RegExp(`^${output.key}=.*$`, "m"),
    () => `${output.key}=${file}`,
  );
}
expected.set(properties, themeProperties);

// Every class of the templates and of theme.properties needs a rule of the stylesheet,
// so a removed utility or theme rule fails here. A console class needs its rule in
// console.css and a use in ConsoleEntry.tsx, the console page whose frame and notices
// the theme repeats, because theme.css names some of them in its own selectors.
const named = new Set();
const keys = new Set();
for (const name of await readdir(login)) {
  if (!name.endsWith(".ftl")) continue;
  const template = await readFile(join(login, name), "utf8");
  for (const [, value] of template.matchAll(/class="([^"]*)"/g))
    for (const word of value.replace(/\$\{[^}]*\}/g, " ").split(/\s+/))
      if (word) named.add(word);
  for (const [, key] of template.matchAll(/properties\.(kc\w+)/g))
    keys.add(key);
}
// A property that a template names but theme.properties lacks renders as no class.
const missingKeys = [...keys].filter(
  (key) => !new RegExp(`^${key} ?=`, "m").test(themeProperties),
);
if (missingKeys.length > 0) {
  console.error(
    `The Keycloak theme's templates name properties that theme.properties lacks:\n  ${missingKeys.join("\n  ")}`,
  );
  process.exit(1);
}
const consoleStyles = await readFile(
  join(packageDirectory, "src/console/console.css"),
  "utf8",
);
const consolePage = await readFile(
  join(packageDirectory, "src/console/ConsoleEntry.tsx"),
  "utf8",
);
const word = (name) =>
  `${name.replace(/[^a-zA-Z0-9_-]/g, (character) => `\\${character}`)}(?![a-zA-Z0-9_-])`;
for (const [, value] of themeProperties.matchAll(/^kc\w* ?= ?(.*)$/gm))
  for (const word of value.split(/\s+/)) if (word) named.add(word);
const escaped = (name) =>
  name.replace(/[^a-zA-Z0-9_-]/g, (character) => `\\${character}`);
const undefinedClasses = [...named].filter((name) => {
  if (unstyled.has(name)) return false;
  if (name.startsWith("console-"))
    return !(
      new RegExp(`\\.${word(name)}`).test(consoleStyles) &&
      new RegExp(`(?<![a-zA-Z0-9_-])${word(name)}`).test(consolePage)
    );
  return !new RegExp(`\\.${escaped(escaped(name))}(?![a-zA-Z0-9_\\\\-])`).test(
    stylesheet,
  );
});
if (undefinedClasses.length > 0) {
  console.error(
    `The Keycloak theme names classes that its stylesheet, or for a console class console.css and ConsoleEntry.tsx, do not define:\n  ${undefinedClasses.join("\n  ")}`,
  );
  process.exit(1);
}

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
present.set(properties, committedProperties);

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
