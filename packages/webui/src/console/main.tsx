/*
 * This source file is part of the Heartwood open-source project
 *
 * SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
 *
 * SPDX-License-Identifier: MIT
 */

import "./zodWithoutEval";
import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import "../grove.css";
import "../styles.css";
import "./console.css";
import { ConsoleEntry } from "./ConsoleEntry";
import { followSystemTheme } from "./systemTheme";

const root = document.getElementById("root");

if (root === null) {
  throw new Error("Heartwood console root element is missing.");
}

followSystemTheme();
createRoot(root).render(
  <StrictMode>
    <ConsoleEntry />
  </StrictMode>,
);
