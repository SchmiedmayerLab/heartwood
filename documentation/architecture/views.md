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
| `Column`, `Row`, `List` | `children` as a list of identifiers or a template over a data model array | Grove layout | Stacked lines; list items with a dash | Vertical and horizontal boxes |
| `Card` | `child`, optional `title` | Grove `Card` | Title in brackets, indented child | Framed box with a heading |
| `Tabs` | Titled tabs with one child each | Grove `Tabs` | Sections in order | Tab widget |
| `Divider` | `axis` | Separator | Rule line | Rule |
| `Text` | `text`, `variant` `body` or `caption` | Safe text without links or images | Text lines | Paragraph |
| `Facts` | Label and value pairs | Definition list | Aligned pairs | Table |
| `Table` | Typed columns, rows from a data model array, optional sort | Grove `Table` | Fixed-width table, at most 20 rows with a count of the rest | HTML table |
| `Metric` | `label`, numeric `value`, optional `unit` and `comparison` | Metric block | One line | Label and value |
| `Status` | `state` from a fixed set, `label` | `StatusDot` and `Badge` | State word and label | State word and label |
| `Progress` | `value` between `min` and `max`, optional `label` | Grove `Progress` | Percentage | Progress bar |
| `Timeline` | Ordered items with `title`, optional `time` and `detail` | List | List | Ordered list |
| `Reference` | Typed `target` (project, session, file, artifact, experiment, operation or audit entry) with `id`, optional `title` | Link that trusted code resolves | Kind, identifier and title | Kind, identifier and title |
| `TextField` | `label`, `placeholder`, bound `value`, `variant` `shortText`, `longText` or `number` | Grove `Input` or `Textarea` in `Field` | Label with the current value | Text widget |
| `CheckBox` | `label`, bound boolean `value` | Grove `Checkbox` | Checkbox mark and label | Checkbox widget |
| `ChoicePicker` | Optional `label`, `variant` `mutuallyExclusive` or `multipleSelection`, fixed `options` with values of 1 to 256 characters, bound `value` | Grove `RadioGroup`, `Select` or `CheckboxGroup` | Marked options | Radio buttons or multiple selection |
| `Control` | `label` and one typed `request` | Grove `Button` | Numbered option naming its effect | Button |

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
The `a2ui` extra of `heartwood-schemas` installs `a2ui-core`, pinned to one exact version, and only the gateway depends on it.
Without the extra, validation at write fails closed.
The terminal and notebook renderers parse recorded views with the same models and do not use `a2ui-core`.

`validate_view` accepts raw message JSON, and `ViewRecord.model_validate_json` accepts raw record JSON.
Both entry points refuse duplicate keys, check numeric tokens for the magnitude limit, and refuse nonzero numbers that would round to zero.
Pydantic's generic adapters and validation of decoded objects apply the profile to the values available after decoding.
The exported profile schema and the catalog's `#/$defs/ViewDataModel` schema constrain object keys, array lengths, string lengths, and numeric magnitudes throughout the data model.
The standard A2UI message schema leaves the initial data model open.

## Rendering

Each interface renders a view from the recorded document with trusted code, and the profile defines the rendering of every component in the catalog table.
Metrics and numeric table cells display integral values without a fraction and other numbers in positional notation, such as `0.0000001`.
Terminal table cells use scientific notation when the positional form exceeds the cell width.
The terminal renderer produces plain text lines and the notebook renderer `ipywidgets`, both through `display_safe_text`, so markup, control characters and ANSI sequences render as inert, visible text.
The notebook builds HTML only from escaped strings and shows input labels as escaped HTML, because `ipywidgets` typesets input descriptions as math.
Agent and service views render in a marked frame with a header that names their origin; in the terminal, every line of the view carries the frame and is wrapped inside it to the width the caller passes.

## Compatibility

The catalog document records `protocolVersion` `"1.0"`.
Tests check every accepted fixture against the pinned A2UI 1.0 JSON Schemas with the Heartwood catalog, so a recorded view can be processed by another A2UI 1.0 renderer that implements the catalog.
A new A2UI protocol version is adopted as a new profile and catalog version, such as `heartwood.view.v2`.
The shared fixtures are in `fixtures/synthetic/views`.
