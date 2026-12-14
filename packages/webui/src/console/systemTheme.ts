/*
 * This source file is part of the Heartwood open-source project
 *
 * SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
 *
 * SPDX-License-Identifier: MIT
 */

const darkSchemeQuery = "(prefers-color-scheme: dark)";

/** Apply the system appearance to the page and follow its changes; the console has no toggle. */
export const followSystemTheme = (): (() => void) => {
  const query = window.matchMedia(darkSchemeQuery);
  const apply = (dark: boolean) => {
    const theme = dark ? "dark" : "light";
    document.documentElement.dataset.theme = theme;
    document.documentElement.style.colorScheme = theme;
  };
  apply(query.matches);
  const update = (event: MediaQueryListEvent) => apply(event.matches);
  query.addEventListener("change", update);
  return () => query.removeEventListener("change", update);
};
