/*
 * This source file is part of the Heartwood open-source project
 *
 * SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
 *
 * SPDX-License-Identifier: MIT
 */

import "./theme.css";
import { followSystemTheme } from "../console/systemTheme";

// The login theme loads this script in the page head, so the appearance applies before
// the page renders.
followSystemTheme();
