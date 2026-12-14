<!--
This source file is part of the Heartwood open-source project
SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
SPDX-License-Identifier: MIT
-->

# Interface View Fixtures

All projects, people, sessions and values here are synthetic.
The fixtures exercise Heartwood's [interface view profile](../../../documentation/architecture/views.md) `heartwood.view.v1` in every interface.

`accepted/` holds view records, each an origin and one A2UI `createSurface` message.
The `system-*` records are the console's system views: project home, sessions, members, allocations, requests, audit, files, changes and planning.
The `agent-*` and `service-*` records are untrusted views with the same components.
Together they use every catalog component and every origin.
Tests check each accepted record against the profile, `a2ui-core` and the pinned A2UI 1.0 JSON Schemas, and render each in the terminal, the notebook and the browser.
`terminal-lines.json` holds the terminal rendering of each accepted record, which the browser's tests compare with; `packages/cli/scripts/export_view_lines.py` writes it, and a test fails when it is stale.

`refused.json` lists documents outside the profile.
Each entry names its origin, the expected A2UI error code, an optional JSON Pointer, and whether `a2ui-core` alone accepts the message (`a2ui_core`).
Tests refuse every entry and confirm each `a2ui_core` expectation, which records the parts of A2UI that `a2ui-core` accepts and Heartwood refuses.
Cases with email addresses or other text that the fixture linter flags are written in the tests instead.
