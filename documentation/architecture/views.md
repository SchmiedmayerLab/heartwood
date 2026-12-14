<!--
This source file is part of the Heartwood open-source project
SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
SPDX-License-Identifier: MIT
-->

# Interface Views

An interface view combines tables, metrics, status, references to Heartwood records and controls in one declarative document.
Views use [A2UI](https://github.com/a2ui-project/a2ui/tree/main/specification/v1_0), a declarative user-interface format whose documents name components from a catalog.
Heartwood accepts only its restricted profile `heartwood.view.v1` of A2UI protocol version 1.0 with the component catalog `heartwood.view-catalog.v1`.
No view property holds HTML, a script, a style, a URL or a function, so trusted code in each interface decides how every part renders.

`heartwood-schemas` owns the profile in `heartwood.schemas.views`.
Pydantic models for every component and for the profile's restrictions are the single source of the catalog document, the profile JSON Schema and the profile rules.
The [platform contract bundle](../operate/platform-contract.md#contract-artifacts) exports the profile schema as `view.schema.json` and the catalog as `view-catalog.json`.

## View Records

A view is one complete A2UI `createSurface` message with `version` `"1.0"`, the Heartwood `catalogId`, every component and the initial data model.
A view record adds the view's origin outside the A2UI message, so a message cannot claim its own origin:

| Origin | Producer | Trust |
|---|---|---|
| `system` | Trusted Heartwood code, from projections | Trusted presentation of projected data |
| `agent` | The agent | Untrusted content in a marked frame |
| `service` | A platform service, named by its destination identifier | Untrusted content in a marked frame |

A parsed `ViewRecord` is valid only when its message passes every profile rule for its origin.
Parsing resolves the component tree from `root`, including templates over data model arrays, so renderers never repeat a check.

## Component Catalog

Components that share a name with the A2UI basic catalog keep its property shapes where the profile allows them.
Every component schema is closed, and the catalog declares no functions and no property of type `Action`.

| Component | Properties | Browser (Grove) | Terminal | Notebook |
|---|---|---|---|---|
| `Column`, `Row`, `List` | `children` as a list of identifiers or a template over a data model array | Stacked, wrapping row, bulleted list | Stacked lines; list items with a dash | Vertical and horizontal boxes |
| `Card` | `child`, optional `title` | Grove `Card` | Title in brackets, indented child | Framed box with a heading |
| `Tabs` | Titled tabs with one child each | Grove `Tabs`, one tab shown at a time | Sections in order | Tab widget |
| `Divider` | `axis` | Grove `Separator` | Rule line | Rule |
| `Text` | `text`, `variant` `body` or `caption` | Plain text; links, addresses and images stay text | Text lines | Paragraph |
| `Facts` | Label and value pairs | Definition list | Aligned pairs | Table |
| `Table` | Typed columns, rows from a data model array, optional sort | Grove `Table` in a scrollable region, every row | Fixed-width table, at most 20 rows with a count of the rest | HTML table |
| `Metric` | `label`, numeric `value`, optional `unit` and `comparison` | Metric block | One line | Label and value |
| `Status` | `state` from a fixed set, `label` | Grove `StatusDot`, state word and label | State word and label | State word and label |
| `Progress` | `value` between `min` and `max`, optional `label` | Grove `Progress` | Percentage | Progress bar |
| `Timeline` | Ordered items with `title`, optional `time` and `detail` | Ordered list | List | Ordered list |
| `Reference` | Typed `target` (project, session, file, artifact, experiment, operation or audit entry) with `id`, optional `title` | Kind and `unavailable` | Kind, identifier and title | Kind, identifier and title |
| `TextField` | `label`, `placeholder`, bound `value`, `variant` `shortText`, `longText` or `number` | Grove `Label` with `Input` or `Textarea` | Label with the current value | Text widget |
| `CheckBox` | `label`, bound boolean `value` | Grove `Checkbox` | Checkbox mark and label | Checkbox widget |
| `ChoicePicker` | Optional `label`, `variant` `mutuallyExclusive` or `multipleSelection`, fixed `options` with values of 1 to 256 characters, bound `value` | Grove `RadioGroup` or `CheckboxGroup` | Marked options | Radio buttons or multiple selection |
| `Control` | `label` and one typed `request` | Grove `Button` with its effect | Numbered option naming its effect | Button |

A reference that the viewer may not see renders as unavailable and shows neither its title nor its identifier.
The basic catalog's `Image`, `Video`, `AudioPlayer`, `Icon`, `Modal`, `Slider`, `DateTimeInput` and `Button`, and every basic catalog function, are not part of the catalog.

## Profile Rules

The profile refuses:

- every message other than one `createSurface`, including `updateComponents`, `updateDataModel`, `deleteSurface`, `callRendererFunction`, `agentFunctionResponse` and lists of messages;
- `sendDataModel`, surface and component metadata with extensions, `@catalogId`, `@checks` and `@accessibility`;
- every component outside the catalog, every unknown property, `null` in place of an omitted property, and the `obscured` text field variant;
- every function call, including `formatString`, `openUrl` and the system function `@index`;
- data model keys that start with `@` or do not match `[A-Za-z0-9_-]{1,64}`, array indexes with leading zeros in bindings, and numbers beyond 10<sup>15</sup> in magnitude;
- bindings without a data model value or with a value of the wrong type, table rows that do not match their columns, and progress values outside their bounds; and
- dangling references, components that `root` does not reach, duplicate identifiers and cycles.

### Agent and Service Views

Agent and service views are untrusted.
The profile refuses every string in their components and data model that contains, matched case-insensitively at the start of the string or after a non-alphanumeric character:

- a URL with `scheme://`, or `javascript:`, `vbscript:`, `blob:`, `magnet:`, `urn:` or `sms:` followed by a non-space character;
- `mailto:` followed by an address, `data:` followed by a media type and `/`, `file:/`, or `tel:` followed by `+` or a digit;
- a `www.` or email autolink literal; or
- a protocol-relative link such as `//example.org/path`.

It also refuses, wherever they occur in a string:

- an HTML tag without attributes or with `/` after its name, a tag with any `=` followed by a value, an element such as `script`, `style`, `iframe`, `input`, `form`, `img`, `svg`, `details`, `table` or `h1` with any attributes, a closing tag, a comment, a declaration, a processing instruction, CDATA, a bogus comment opened by `<!`, `<?` or `</` before anything but a letter, or an autolink, such as `<b>`, `</b>`, `<svg/onload=1>`, `<img 1 src=x>`, `<a title="<" href=x>`, `<details open>`, `<!doctype html>`, `<!--`, `<?xml` or `<https://example.org>`, also across a line break; and
- Markdown link or image syntax, any `](`, and link reference definitions.

A tag starts where a browser opens one: at the first `<` followed by a letter after the start of the string or after the previous `>`, and it runs to the next `>`, so a `<` inside it, as in a quoted value, does not end it.
Comparisons such as `x<y and y>z`, `x<y, then z>0`, `a<b => c`, `x<=y and z>0`, `p<alpha` and `1<x<2` start none of these forms and are accepted, as is a bare-word form with another name, such as `<b and c>`.
A comparison that contains an assignment before the closing `>`, such as `n<m, alpha=0.05, d>0.5`, is refused; writing it with spaces, as in `n < m`, avoids that.
Strings are compared after Unicode compatibility decomposition (NFKD), with accents and other combining marks, format characters and Hangul fillers removed.
Ordinary colons, as in `File: results.csv`, `Data: 3 samples` or `10:00`, are accepted.
Only `Reference` targets that trusted code resolves lead anywhere.

The profile has no secret input kind.
It refuses every string in agent and service views that contains a credential phrase from a fixed list, such as password, passphrase, API key, access token, bearer token, private key or credential, matched case-insensitively from the start of a word, with plurals and with no letter following, so `password123` is refused while `passwordless` is accepted.
The words of a phrase may be joined by spaces, tabs, underscores, dashes, one `.` or `/` without spaces beside it, or nothing, as in `api-key`, `api.key` or `apikey`; a newline, comma, colon, semicolon or sentence end between them does not join them.
Ordinary wording such as a token budget, session tokens, credentialed access or ID tokenization is accepted.

### Controls

A `Control` carries one typed request and has no A2UI action:

| Request kind | Effect | Allowed in |
|---|---|---|
| `platform-request` | Opens a review of a platform request that another person decides | Every view |
| `platform-change` | Opens a review of a direct platform change | System views |
| `command` | Runs a gateway command that the projection lists as available | System views |

Request arguments are short literals or bindings to an input or to a short data model value.
A text field bound to a request field takes at most 256 characters, and a multiple-selection choice picker passes the list of chosen option values.
No argument may bind a `longText` text field, and no input writes to the path of another input or within it.
Only system views may bind a free-text `reason`, and it must bind a text field.
Input components write only to the view's local data model; their values reach nothing until a person presses a control that binds them.

### Limits

| Limit | Value |
|---|---|
| Document size | 64 KiB |
| Document nesting | 16 levels |
| Components | 200 listed, 1000 components and table rows after template expansion |
| Component nesting below `root` | 12 levels |
| Data model | 32 KiB, 8 levels |
| Array items, which bound table rows and template items | 200 |
| String length | 2000 characters |
| Values passed to a request field | 256 characters |
| Number magnitude | 10<sup>15</sup> |

## Validation

Validation at write, `validate_view`, runs in a fixed order, and a document passes only when every step passes:

1. Heartwood's limits on the raw document, then strict JSON parsing that refuses duplicate keys and checks numeric tokens before accepting rounded values.
2. The message type check, which accepts only one `createSurface` message.
3. Structural A2UI validation with [`a2ui-core`](https://github.com/a2ui-project/a2ui/tree/main/python/a2ui_core), using only the Heartwood catalog, strict validation and a new processor for each document.
4. The profile rules for the view's origin.

A refusal carries an A2UI error code and a JSON Pointer to the failing field where one exists.
Heartwood's own checks report `VALIDATION_FAILED` or `INTEGRITY_ERROR`; `a2ui-core` refusals keep its code, such as `CATALOG_NOT_FOUND` or `RECURSION_LIMIT_EXCEEDED`.
Unprintable characters in the refusal text and path are escaped.

`a2ui-core` accepts parts of A2UI that the profile refuses, among them accessibility attributes, extensions, `sendDataModel`, per-component catalogs, `@`-prefixed data model keys and other message types.
The shared fixtures record, for every refused document, whether `a2ui-core` alone refuses it, so an `a2ui-core` update is adopted only when these expectations still hold.
The `a2ui` extra of `heartwood-schemas` installs `a2ui-core`, pinned to one exact version, and only the gateway and its core adapter depend on it.
Without the extra, validation at write fails closed.
The terminal and notebook renderers parse recorded views with the same models and do not use `a2ui-core`; the browser validates them with its own copy of the profile, described under [Browser](#browser).

`validate_view` accepts raw message JSON, and `ViewRecord.model_validate_json` accepts raw record JSON.
Both entry points refuse duplicate keys, check numeric tokens for the magnitude limit, and refuse nonzero numbers that would round to zero.
Pydantic's generic adapters and validation of decoded objects apply the profile to the values available after decoding.
The exported profile schema and the catalog's `#/$defs/ViewDataModel` schema constrain object keys, array lengths, string lengths, and numeric magnitudes throughout the data model.
The standard A2UI message schema leaves the initial data model open.

## Agent Views

The agent presents a view by calling the fixed client tool `present_view`, which every session's agent receives on the same OpenHands client-tool path as the research service tools.
Its argument `view` is one `createSurface` message, and its description carries the catalog's instructions and a concise summary of each component schema generated from the profile models.
A call is a local action of the session: it never creates an outside operation and reaches no service.

The session checks every `present_view` call in a pending action set before any decision applies to the set.
It validates the message, serialized as compact UTF-8 JSON, with `validate_view` for origin `agent` and then checks the view limits:

| Limit | Value |
|---|---|
| Current views per origin | 8; a view that replaces one of them does not count again |
| Views the agent presents between two researcher messages | 4 |

A refused call never runs, in every review mode.
The gateway rejects its complete action set under the actor `gateway`, and every action in the set returns the refusal to the agent in place of a result, for example:

```text
Heartwood refused the present_view call: VALIDATION_FAILED at /createSurface/components/1/text: Agent and service views may not contain URLs, links or markup. No action in this set ran. Correct the view and call present_view again.
```

The `approval.recorded` event of that decision carries `refusal` with the tool call, the A2UI error code, the JSON Pointer of the failing field where one exists, the message, and the [repair](#view-repair) fields `format_error` and `repair`.
No view is recorded, and the conversation shows the set as refused with the same text.
A set that also holds an outside operation, a result release or a tool bound to an outside service waits for the researcher, and a researcher who approves a set with a refused call rejects it the same way.

### View Repair

A view that the profile refuses is a format error, which the agent can correct, and so is a new view beyond the current-view limit, which the agent can turn into a replacement by reusing a `surfaceId`.
When the gateway itself refuses a set for a format error, it continues the agent's run, so the model receives the refusal as the call's result and can call `present_view` again with a corrected view.
The refusal text then ends with `Correct the view and call present_view again.`

| Refusal | Code | Format error |
|---|---|---|
| The call does not pass exactly one `view` argument, or the view is not JSON | `VALIDATION_FAILED` | Yes, unless the turn already presented its 4 views |
| `validate_view` refuses the view, including its document limits | `VALIDATION_FAILED`, `INTEGRITY_ERROR` or the `a2ui-core` code | Yes, unless the turn already presented its 4 views |
| A new view beyond the 8 current views | `VALIDATION_FAILED` | Yes, unless the turn already presented its 4 views |
| The 4 views between two researcher messages are already presented | `VALIDATION_FAILED` | No; no call can succeed before the researcher writes |
| Validation fails unexpectedly | `VALIDATION_FAILED` | No |

The gateway continues at most two runs between two researcher messages; a later refusal ends the turn, and the agent reads it when the researcher next writes.
A refusal in a decision of the researcher, for a set that waited because it holds outside work, ends the turn, and so does a researcher's rejection of a valid view.
The decision's `refusal` records `format_error` and `repair`, the number of the repair the decision started within the turn, or `null` when the refusal asks for no repair.
`repair` is recorded with the decision before the refusal is delivered, so a repair counts toward the bound even when no continuation follows, such as after a restart that interrupted the delivery or a continuation that failed.

The continuation is authorized like a resumed turn, before the refusal is sent.
The gateway records a model route decision for the refusal's command, the workflow's run and stage limits apply, and a refused authorization ends the turn with a refusal that asks for no repair.
A continuation that fails after the refusal reached the agent is recorded as an error of the refusal's command that does not change the session's state, unless the failure is fatal to the session, which is recorded as such; the refusal stays delivered, and the turn ends.
The continued run calls the model through the session's model route, its usage counts toward the session's model usage, and a repaired view counts toward the views between two researcher messages.
Like the run after an approval, it has OpenHands' step limit for one run.
A refusal whose delivery a restart interrupted reaches the agent after the restart without a continuation and without the request to call again.

A call that the profile and limits accept waits for review like every other action, except under rule `present.view`:

| Mode | A valid `present_view` call |
|---|---|
| `review-all` | Waits for the researcher |
| `review-changes` | Allowed automatically when it is the only action in its set |
| `review-outside-effects` | Allowed automatically when it is the only action in its set |

A set with two views or with any other action waits for the researcher in every mode, and an analyzer rating other than low or medium sends the call to the researcher as well.
OpenHands answers an approved call with its client-tool acknowledgement.

### Presented and Current Views

A call that ran is recorded as one `view.presented` event after its execution:

```text
tool_call_id  call-1
view_sha256   SHA-256 digest of the record's canonical JSON
record        {"schema_version": "heartwood.view.v1", "origin": {"kind": "agent"}, "message": {"version": "1.0", "createSurface": {...}}}
```

The record holds the validated message with the profile's defaults filled in.
The session projection lists the current views in `views`, the most recently presented last, each with the identifier and sequence of its event, the tool call, the digest and the record.
The record omits unset optional properties, as the digest does, so interfaces receive it in the form the profile accepts.
A later view of the same origin with the same `surfaceId` replaces the earlier one; a view of another origin never replaces it.
Current views follow from the journal alone, so a replayed session shows the same views.
A recorded view that the current profile no longer accepts is left out of the current views.

The content-minimized audit record of `view.presented` keeps the tool call, the digest and the origin, and authenticates the complete event by hash like every audit record.
The audit record of a refusal keeps its tool call, error code, `format_error` and `repair`; the path and message can contain text the agent wrote and stay in the session journal.

### Control Presses

A researcher presses a `Control` of a current view with the gateway command `control.press`, which every interface sends.
It names the view by the identifier of its `view.presented` event, the control by its component identifier and, inside a template, the data model path of the template item, and carries the values the researcher entered for the inputs the control binds, by data model path.
The gateway refuses a press on a view that is no longer current, a value for an input the control does not bind, and a session whose worker is not admitted.

The gateway resolves the request from the recorded view and the submitted values:

| Argument | Value passed |
|---|---|
| Literal | As written in the view |
| Binding to a `shortText` text field | The entered text, at most 256 characters for each value |
| Binding to a `number` text field | The entered text as a decimal number, such as `20` or `2.5`, at most 10<sup>15</sup> in magnitude |
| Binding to a checkbox | `true` or `false` |
| Binding to a mutually exclusive choice picker | The value of the one chosen option |
| Binding to a multiple-selection choice picker | The list of chosen option values, at most 50, each of at most 256 characters |
| Binding to another data model value | That value |

Only `platform-request` controls of agent and service views are pressed; system views send no press.
The gateway sends the request to the request tool of a [platform operation destination](../operate/platform-contract.md#platform-job-operations) that the researcher enabled for the session, with `change` holding the request kind from `operation` as `kind` beside the resolved arguments, so a control may not name an argument `kind`.
The press is refused without such a tool, with more than one, when the researcher disabled its research service during the session, and when the platform's proposal describes no `platform_change` of the requested kind.
It calls only the platform's read-only proposal tool and opens one [outside operation](../use/actions-audit.md#outside-operations-and-result-releases) review in the session.
The review's proposal records the press: the view event and digest, the control, the view's origin as the gateway recorded it, the researcher as actor, the submitted values and the resolved arguments.
Nothing is submitted before the researcher approves the review; the gateway then dispatches the request through the destination's operation profile, observes it and reconciles it after a restart like any outside operation.
Before the review opens and again before dispatch, the gateway applies the current view rules to the press: the view must still be current under the current profile, with the same origin and digest, and the control must resolve to the same request, so an approval of a press whose view was replaced meanwhile is refused.
A press is not proposed again: its review closes as expired once it outlives its validity of five minutes, its view is replaced, or the session's worker changes, for example after a gateway restart, and a new press opens a new review.
An approval of such a review closes it and says why, so the researcher presses the control again.

The platform's observation goes to the researcher's review and the action record.
The agent receives a press's values and result only through the [result release](../use/actions-audit.md#outside-operations-and-result-releases) the gateway proposes once the operation is terminal: its content is the observation, and it carries the control, the request kind and the resolved arguments as `press`.
The content-minimized audit record of the operation keeps the view event, the origin and the actor of the press, without its values.

## Rendering

Each interface renders a view from the recorded document with trusted code, and the profile defines the rendering of every component in the catalog table.
In session views, every interface renders a `Reference` as unavailable; the [platform console](#platform-console) links a session reference to the running session.
Every interface writes numbers from their value alone, because JSON does not keep `12.0` apart from `12`: an integral value without a fraction, such as `12`, and any other value in positional notation from its shortest round-trip form, such as `0.0000001`; `format_number` in `heartwood.schemas.views` is the rule, and the browser follows it.
Terminal table cells use scientific notation when the positional form exceeds the cell width.
The terminal renderer produces plain text lines and the notebook renderer `ipywidgets`, both through `display_safe_text`, so markup, control characters and ANSI sequences render as inert, visible text.
The notebook builds HTML only from escaped strings and shows input labels as escaped HTML, because `ipywidgets` typesets input descriptions as math.
Agent and service views render in a marked frame with a header that names their origin; in the terminal, every line of the view carries the frame and is wrapped inside it to the width the caller passes.
The terminal shows the session's current views under **Views** with the session state, numbered, with each control numbered and each input followed by its component identifier; `/press VIEW CONTROL [INPUT=VALUE ...]` presses a control, with an input inside a template shown and named by its data model path.
The view number names the view the terminal last showed, and a press is refused when that view has changed since.
The notebook shows them after its sections and through `render_views`; given `press=session.press`, each control is a button that sends the press with the current values of the input widgets it binds and shows the outcome beside it, and without it the buttons are disabled.

### Browser

The browser shows the session's current views under **Views** in the conversation, each through the one component `HeartwoodView`, which renders the catalog with [Grove](https://github.com/SchmiedmayerLab/grove-ts) components.
Before anything of a view renders, the browser validates its record with its own copy of the profile in `packages/webui/src/viewProfile.ts`: the structure from the profile JSON Schema that `contracts:generate` exports from `heartwood.schemas.views`, and the profile rules for nesting, string, number, component and data model limits, integrity, bindings, inputs, controls, and URLs, markup and credential phrases in agent and service views.
The 64 KiB document limit applies at write; the projected record carries the profile's defaults and is not measured again.
The renderer has one entry for each catalog component and renders nothing of a view that names any other component.
A record that the browser refuses, or that fails to render, shows only its digest and a reason code, never part of its content.
Text renders as React text nodes, so links, URLs, email addresses, Markdown images and markup appear as the characters they are.
Input values stay in the view's component and reach nothing until a press; a view that a later view replaces is rendered anew, without the earlier values.
A `platform-request` control of an agent or service view sends `control.press` with the values of the inputs it binds, and the review that the gateway opens takes keyboard focus on its heading; in a session, controls of system views are shown with their effect and disabled.
The review of a press can appear where the researcher clicked, so its Allow control stays inert until 600 milliseconds have passed without a press since the review appeared.
A pointer click then needs the pointer placed anew: the mouse travelled 8 pixels since its last press, or a touch or pen pointer comes down after that interval, which also presses Allow.
Every press before that restarts the interval, so repeated clicks or taps where the control was approve nothing.
A press of the inert Allow does not focus it, and a refused click returns focus to the review heading, so a later Space or Enter cannot approve it either.
A click without a pointer, from the keyboard on a focused Allow or from assistive technology, presses Allow once the interval has passed, and a polite status announces when Allow becomes available.
A control that a view lists more than once at the same template item is shown disabled with a note, because the gateway refuses its press.
Each view is named by its first text, or by its surface identifier; the name of an agent or service view starts with its origin label.
A `HeartwoodView` host may also resolve references and apply the `platform-change` controls of system views, as the platform console does.
The browser does not use A2UI's own web renderer: the profile allows one `createSurface` message and no actions, functions or data model updates, so the parts that renderer adds are not needed.

### Platform Console

The platform console builds one system view for each project of the signed-in person from the platform's [console projection](../operate/platform-contract.md#console-projection) and renders it with `HeartwoodView`.
It renders no agent or service view.
Each view shows the person's role, the session's state with its start, its latest end and, while it starts, the startup step as progress, and the reason of a failure.
The `Reference` of a running or draining session links to its gateway.
Each operation that the projection offers is a `platform-change` control; its press opens the console's review, which shows the effects and the exact operation, and the operation is sent only when the person confirms it.
The review appears where the person pressed, so its confirm control follows the same inert interval and pointer rules as a session's Allow.
The console also builds one system view for each platform request that waits for the person's decision, with the request's effects and facts as text and one `platform-change` control for each decision the platform offers; a request that a session's agent sent is shown as data, never as a view of the agent.
The same review shows the requested change and the exact decision before the console sends it.

Project Administration displays the caller's role, members and budgets from the [administration document](reference-platform.md#project-administration).
The console builds these tables and forms from platform data.
It shows creation or allocation controls only when the document offers those changes.
Each control opens the shared review with the effects from the proposal and the exact operation sent on confirmation.

## Compatibility

The catalog document records `protocolVersion` `"1.0"`.
Tests check every accepted fixture against the pinned A2UI 1.0 JSON Schemas with the Heartwood catalog, so a recorded view can be processed by another A2UI 1.0 renderer that implements the catalog.
A new A2UI protocol version is adopted as a new profile and catalog version, such as `heartwood.view.v2`.
The shared fixtures are in `fixtures/synthetic/views`.
