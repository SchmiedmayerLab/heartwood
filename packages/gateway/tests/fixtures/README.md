<!--
This source file is part of the Heartwood open-source project
SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
SPDX-License-Identifier: MIT
-->

# SDK Compatibility Fixtures

`openhands-1.41.0-pending.json` contains a synthetic `TestLLM` conversation captured with OpenHands SDK and tools 1.41.0.
The conversation stopped at `AlwaysConfirm` with one pending terminal action; no tool action was approved or executed.
Temporary paths are normalized to `/synthetic/project`, and the system-prompt text is replaced with a short synthetic instruction.
The base-state schema, event schemas, pending action, and Heartwood persistence marker retain their original structure.

The fixture verifies rejection before model or tool work and byte-preservation of the original records when no SDK migration is supported.
It is not evidence that the current runtime can resume a 1.41.0 conversation.

## Hosted MCP Tool Inputs

`hosted-mcp-tools.json` supplies selectable tool definitions and destination allowlists for the hosted worker prompt test.
The catalog and batch-job inputs come from the FastMCP registrations at `33fb1051f`.
The platform-request inputs follow the control service's FastMCP registrations and narrower `SessionChange` union at `0977c5607`.
The destination uses the earlier gateway's operation profile, which has no `request_tool` field.
The gateway uses the capability, proposal and observation hooks directly.
Only the selectable tools contribute to the worker prompt.

The fixture uses synthetic endpoints and leaves out response schemas and protocol metadata.
The gateway fingerprints reviewed definitions, so the fixture's generated tool-name suffixes can differ from a live deployment.
