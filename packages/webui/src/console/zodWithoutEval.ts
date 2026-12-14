/*
 * This source file is part of the Heartwood open-source project
 *
 * SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
 *
 * SPDX-License-Identifier: MIT
 */

import { z } from "zod";

// The console's Content Security Policy allows no eval, which zod's fast path probes with
// `new Function`; the probe alone counts as a policy violation. The console's page loads
// this module first, before any schema is built.
z.config({ jitless: true });
