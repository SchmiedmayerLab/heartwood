<!--
This source file is part of the Heartwood open-source project
SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
SPDX-License-Identifier: MIT
-->

# Platform Contract Examples

All workloads, identities, prices, requests, and observations here are synthetic.
These files demonstrate draft message relationships; they never authorize or submit work.

| Example | Outcome |
|---|---|
| `exploration.overview.json` | Researcher-approved bounded work receives a platform authorization and reservation; the backend is running. |
| `batch.overview.json` | Researcher approval remains visible, but the platform denies submission after other work consumes the budget. |
| `inference.overview.json` | Price and available budget remain unknown, with explicit explanations; the platform denies authorization. |

`research-plan.r1.prediction.json` and `research-plan.r2.prediction.json` are two revisions of one plan for the deterministic budget fake.
Each covers a bounded interactive exploration, a batch with an explicit task count, runtime and retry allowance, and inference with an explicit model and token counts.
The second revision moves the batch to a GPU runtime profile and leaves the other elements unchanged.
`planning-projection.json` is the gateway's planning projection after both revisions were estimated and other work spent from the compute budget; the browser tests render it, and a gateway test checks that it matches what the gateway produces.

Read the prediction, estimates, reviewed operation set, researcher decision, platform authorization, and budget/backend observations in that order.
The proposal includes its reviewed estimate snapshot.
The component estimate is already included in the plan total, so it is not another charge.
The native request files belong to a synthetic test service; real integrations retain their existing provider or scheduler payloads.

Each `*.proposal.json` and `*.native-request.json` is the exact document referenced by its overview.
Tests verify the SHA-256 bindings against these files, including rejection when reviewed bytes change.
Formatting changes to a proposal change its hash and require updating its review envelope and decisions.

From the repository root, check an overview without contacting a service:

```bash
uv run python packages/adapters/scripts/check_platform_response.py planning-overview.schema.json fixtures/synthetic/platform-contract/batch.overview.json
```

This checks structure and linked-record consistency.
Authentication, freshness, policy enforcement, and budget enforcement remain platform/runtime responsibilities.

## Immediate and Pending Results

`mcp-tasks.json` contains captured exchanges for the published MCP Tasks extension (2026-07-28).
The immediate and completed asynchronous estimates contain the same estimate as `exploration.overview.json`.
A separate operation demonstrates a cancellation acknowledgement followed by a working task and an independently running backend with additional observed spending.
Task status, backend status, and budget observations are separate facts.

```bash
uv run python packages/adapters/scripts/check_platform_response.py mcp-tasks fixtures/synthetic/platform-contract/mcp-tasks.json
```

The checker validates individual exchanges against the pinned upstream definitions and Heartwood profile checks.
It does not contact the server, establish transition history, or authenticate the captured declarations.

## Failure States

`failure-states.json` lists each coded failure state of the platform contract with the diagnostic Heartwood shows for it.
The gateway tests produce these states, using the deterministic service fakes for the model failures, and check the terminal and notebook presentation; the browser tests render the same file.
Entries with the `model-discovery` surface are failures of model setup, which the terminal, browser and notebook report.

## Console Projection

`platform-projection.json` is the console projection of one researcher with a project without a session and one project for each session state.
A control service test checks that it matches what the reference platform projects from gateway pods in those states, the schema tests validate it, and the browser tests render it.

## Administration Document

`platform-administration.json` is the administration document of an administrator who owns one project, sees another as administrator and sees a project created at run time without members or budgets.
A control service test checks that it matches what the reference platform builds from such a registry, the schema tests validate it, and the browser tests render it.

## Activity and Drain

`gateway-activity.idle.json` is an activity report of a gateway idle for 90 minutes, and `gateway-activity.review.json` one whose only activity is a review open for 29 hours.
`gateway-drain-request.json` is an idle drain with a one-hour idle limit and a one-day review limit, and `gateway-drain-request.update.json` is a drain for a platform update; `gateway-drain.drained.json` and `gateway-drain.busy.json` are the two kinds of answer.
A gateway test produces the idle report and the drained answer from a gateway with a fixed clock, and the schema tests validate every example.

```bash
uv run python packages/adapters/scripts/check_platform_response.py gateway-drain.schema.json fixtures/synthetic/platform-contract/gateway-drain.busy.json
```
