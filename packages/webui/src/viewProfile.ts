/*
 * This source file is part of the Heartwood open-source project
 *
 * SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
 *
 * SPDX-License-Identifier: MIT
 */

/**
 * Browser validation of Heartwood's interface view profile `heartwood.view.v1`.
 *
 * The structure comes from the profile JSON Schema that `heartwood.schemas.views` generates.
 * The rules that the schema does not encode follow the Python profile: limits, integrity,
 * bindings, templates, inputs, controls, and the refusal of URLs, markup and credential
 * phrases in agent and service views. A record passes only when every rule passes, and the
 * result is the resolved component tree that `HeartwoodView` renders.
 */

import { z } from "zod";
import type { JsonValue } from "./types";
import type {
  ChoicePickerComponent,
  ControlComponent,
  DataBinding,
  TableComponent,
  TextFieldComponent,
  ViewComponent,
  ViewMessage,
} from "./viewProfile.generated";
import { viewProfileJsonSchema } from "./viewProfileSchema.generated";

export const VIEW_PROFILE = "heartwood.view.v1";
const MAX_JSON_DEPTH = 16;
const MAX_COMPONENT_DEPTH = 12;
const MAX_RENDERED_COMPONENTS = 1000;
const MAX_DATA_MODEL_BYTES = 32 * 1024;
const MAX_DATA_MODEL_DEPTH = 8;
const MAX_ROWS = 200;
const MAX_STRING_LENGTH = 2000;
const MAX_INPUT_LENGTH = 256;
const MAX_NUMBER = 10 ** 15;

export type ViewOrigin =
  | { kind: "system" }
  | { kind: "agent" }
  | { kind: "service"; service_id: string };

/** A component with its display bindings resolved, as in the Python `ViewNode`. */
export interface ViewNode {
  component: ViewComponent;
  pointer: string;
  /** The data model path of the template item that relative bindings resolve against. */
  scope: string;
  children: ViewNode[];
  rows: Array<Record<string, JsonValue>>;
  inputValue: JsonValue;
  inputPath: string | null;
}

export interface ParsedView {
  origin: ViewOrigin;
  surfaceId: string;
  root: ViewNode;
}

export class ViewRefusal extends Error {
  constructor(
    readonly code: "VALIDATION_FAILED" | "INTEGRITY_ERROR",
    message: string,
    readonly path: string | null = null,
  ) {
    super(message);
  }
}

const refuse = (
  message: string,
  path: string | null,
  code: ViewRefusal["code"] = "VALIDATION_FAILED",
): ViewRefusal => new ViewRefusal(code, message, path);

const pointer = (...parts: Array<string | number>): string =>
  parts.map((part) => `/${part}`).join("");

type JsonSchema = Parameters<typeof z.fromJSONSchema>[0];
const definitions = viewProfileJsonSchema.$defs;

const messageSchema = z.fromJSONSchema(
  viewProfileJsonSchema as unknown as JsonSchema,
);
const componentSchemas = new Map<string, z.ZodType>();

/** The closed schema of one catalog component, which resolved values must also fit. */
const componentSchema = (name: ViewComponent["component"]): z.ZodType => {
  let schema = componentSchemas.get(name);
  if (schema === undefined) {
    schema = z.fromJSONSchema({
      $ref: `#/$defs/${name}Component`,
      $defs: definitions,
    } as unknown as JsonSchema);
    componentSchemas.set(name, schema);
  }
  return schema;
};

const identifierPattern = /^[A-Za-z0-9_-]{1,64}$/u;
const originSchema = z.union([
  z.object({ kind: z.enum(["system", "agent"]) }).strict(),
  z
    .object({
      kind: z.literal("service"),
      service_id: z.string().regex(identifierPattern),
    })
    .strict(),
]);
const recordSchema = z
  .object({
    schema_version: z.literal(VIEW_PROFILE),
    origin: originSchema,
    message: z.unknown(),
  })
  .strict();

// Profile rules ------------------------------------------------------------------------------

const boundary = "(?<![a-z0-9])";
const tag = "[a-z][a-z0-9:-]*";
// Elements that act on bare-word attributes or change how later text is parsed.
const elements =
  "script|style|textarea|title|plaintext|xmp|noscript|iframe|frame|object|embed|form|" +
  "input|button|select|option|meta|link|base|svg|math|img|video|audio|source|body|html|" +
  "head|template|marquee|details|dialog|h[1-6]|table|div|span|font|br|hr|noembed|noframes";

// Python's \s for text also matches U+001C to U+001F and U+0085; JavaScript's does not.
const space = String.raw`\s\x1c-\x1f\x85`;

/** The same forms as `_URL_PATTERNS` in `heartwood.schemas.views`. */
const urlPattern = new RegExp(
  [
    String.raw`(?<![a-z0-9+.-])[a-z0-9+.-]+://`,
    boundary +
      String.raw`(?:javascript|vbscript|blob|magnet|urn|sms):[^${space}]`,
    boundary + String.raw`mailto:[^${space}@]+@`,
    boundary + String.raw`data:[a-z0-9.+-]+/`,
    boundary + String.raw`file:/`,
    boundary + String.raw`tel:[+0-9]`,
    boundary + String.raw`www\.[a-z0-9-]`,
    boundary + String.raw`//[a-z0-9-]+\.[a-z0-9]`,
    String.raw`(?<![a-z0-9.!#$%&'*+/=?^_${"`"}{|}~-])` +
      String.raw`[a-z0-9.!#$%&'*+/=?^_${"`"}{|}~-]+@[a-z0-9](?:[a-z0-9_-]*[a-z0-9])?` +
      String.raw`(?:\.[a-z0-9](?:[a-z0-9_-]*[a-z0-9])?)+`,
    String.raw`<${tag}[${space}]*>`,
    String.raw`<${tag}/[^>]*>`,
    String.raw`(?:^|>)(?:[^<>]|<(?![a-z]))*<[a-z][^>=]*=[${space}]*[^${space}>][^>]*>`,
    String.raw`(?:^|>)(?:[^<>]|<(?![a-z]))*<(?:${elements})[${space}][^>]*>`,
    String.raw`</[a-z][^>]*>`,
    String.raw`<[!?]`,
    String.raw`</[^a-z>]`,
    String.raw`<[a-z][a-z0-9+.-]{1,31}:[^${space}<>]*>`,
    String.raw`\]\(`,
  ].join("|"),
  "i",
);
// A Markdown link reference definition at the start of a line; as in Python, only a
// line feed starts a line.
const linkDefinitionPattern = /(?:^|\n) {0,3}\[[^\]\n]+\]:/i;

const credentialPhrases = [
  "access key",
  "access token",
  "api key",
  "auth token",
  "bearer token",
  "client secret",
  "credential",
  "id token",
  "one time code",
  "passcode",
  "passphrase",
  "password",
  "passwd",
  "pin code",
  "private key",
  "recovery code",
  "refresh token",
  "secret key",
  "shared secret",
  "signing key",
  "ssh key",
];
const dashes = "‐-―-";
const separator = `(?:[./]|[ \\t_${dashes}]*)`;
const separatorRequired = `(?:[./]|[ \\t_${dashes}]+)`;
const credentialPattern = new RegExp(
  `${boundary}(?:${credentialPhrases
    .map((phrase) =>
      phrase
        .split(" ")
        .join(phrase === "pin code" ? separatorRequired : separator),
    )
    .join("|")})(?:e?s)?(?![a-z])`,
  "i",
);
// Format characters, combining marks and Hangul fillers removed after NFKD.
// Format characters, combining marks and Hangul fillers removed after NFKD. Both follow
// the Unicode version of the runtime, as the Python profile follows its unicodedata.
const hiddenCharacters = new RegExp(
  String.raw`[\p{Cf}\p{Mn}\p{Me}\u115f\u1160\u3164\uffa0]`,
  "gu",
);

const checkUntrustedString = (value: string, path: string): void => {
  // Python's case-insensitive matching treats the dotless i as i; JavaScript's does not.
  const normalized = value
    .normalize("NFKD")
    .replace(hiddenCharacters, "")
    .replaceAll("\u0131", "i");
  if (urlPattern.test(normalized) || linkDefinitionPattern.test(normalized)) {
    throw refuse(
      "Agent and service views may not contain URLs, links or markup",
      path,
    );
  }
  if (credentialPattern.test(normalized)) {
    throw refuse("Agent and service views may not ask for credentials", path);
  }
};

// Limits count code points, as Python's len does.
// eslint-disable-next-line @typescript-eslint/no-misused-spread
const characterCount = (value: string): number => [...value].length;
const utf8Bytes = (value: unknown): number =>
  new TextEncoder().encode(JSON.stringify(value)).length;

const isObject = (value: unknown): value is Record<string, JsonValue> =>
  typeof value === "object" && value !== null && !Array.isArray(value);

/** Whether a value nests deeper than `limit`, without descending further than that. */
const nestsDeeper = (value: unknown, limit: number): boolean => {
  if (!Array.isArray(value) && !isObject(value)) return false;
  if (limit === 0) return true;
  const items: unknown[] = Array.isArray(value) ? value : Object.values(value);
  return items.some((item) => nestsDeeper(item, limit - 1));
};

const checkDataModel = (
  value: JsonValue,
  path: string,
  depth: number,
  untrusted: boolean,
): void => {
  if (isObject(value) || Array.isArray(value)) {
    if (depth >= MAX_DATA_MODEL_DEPTH) {
      throw refuse("Data model nests too deeply", path);
    }
  }
  if (isObject(value)) {
    for (const [key, item] of Object.entries(value)) {
      if (key.startsWith("@")) {
        throw refuse("Data model keys may not start with @", `${path}/${key}`);
      }
      if (!identifierPattern.test(key)) {
        throw refuse(
          "Data model keys must match [A-Za-z0-9_-]{1,64}",
          `${path}/${key}`,
        );
      }
      checkDataModel(item, `${path}/${key}`, depth + 1, untrusted);
    }
  } else if (Array.isArray(value)) {
    if (value.length > MAX_ROWS) {
      throw refuse(`Data model arrays hold at most ${MAX_ROWS} items`, path);
    }
    value.forEach((item: JsonValue, index) =>
      checkDataModel(item, `${path}/${index}`, depth + 1, untrusted),
    );
  } else if (typeof value === "string") {
    if (characterCount(value) > MAX_STRING_LENGTH) {
      throw refuse("Data model string is too long", path);
    }
    if (untrusted) checkUntrustedString(value, path);
  } else if (
    typeof value === "number" &&
    !(Number.isFinite(value) && Math.abs(value) <= MAX_NUMBER)
  ) {
    throw refuse(
      `Data model numbers must be finite and at most ${MAX_NUMBER}`,
      path,
    );
  }
};

/** Every string of a value with its pointer, including object keys. */
function* strings(value: unknown, path: string): Generator<[string, string]> {
  if (typeof value === "string") {
    yield [path, value];
  } else if (Array.isArray(value)) {
    for (const [index, item] of value.entries()) {
      yield* strings(item, `${path}/${index}`);
    }
  } else if (isObject(value)) {
    for (const [key, item] of Object.entries(value)) {
      yield [path, key];
      yield* strings(item, `${path}/${key}`);
    }
  }
}

const componentRefs = (component: ViewComponent): string[] => {
  switch (component.component) {
    case "Column":
    case "Row":
    case "List":
      return Array.isArray(component.children) ?
          component.children
        : [component.children.componentId];
    case "Card":
      return [component.child];
    case "Tabs":
      return component.tabs.map((tab) => tab.child);
    default:
      return [];
  }
};

/** The model validators of the Python profile that the JSON Schema cannot express. */
const checkModelRules = (component: ViewComponent, path: string): void => {
  const unique = (values: string[]) => new Set(values).size === values.length;
  if (
    component.component === "ChoicePicker" &&
    !unique(component.options.map((option) => option.value))
  ) {
    throw refuse("Choice option values must be unique", path);
  }
  if (component.component === "Table") {
    const keys = component.columns.map((column) => column.key);
    if (!unique(keys)) throw refuse("Table column keys must be unique", path);
    if (component.sort !== undefined && !keys.includes(component.sort.column)) {
      throw refuse("Table sort must name one of its columns", path);
    }
  }
  if (
    component.component === "Progress" &&
    (component.min ?? 0) >= (component.max ?? 1)
  ) {
    throw refuse("Progress bounds must satisfy min < max", path);
  }
};

const checkIntegrity = (components: ViewComponent[]): Map<string, number> => {
  const indexes = new Map<string, number>();
  components.forEach((component, index) => {
    if (indexes.has(component.id)) {
      throw refuse(
        `Duplicate component ID ${component.id}`,
        pointer("createSurface", "components", index, "id"),
        "INTEGRITY_ERROR",
      );
    }
    indexes.set(component.id, index);
  });
  if (!indexes.has("root")) {
    throw refuse("Missing root component", null, "INTEGRITY_ERROR");
  }
  const reachable = new Set(["root"]);
  const pending = ["root"];
  for (
    let identifier = pending.pop();
    identifier !== undefined;
    identifier = pending.pop()
  ) {
    const index = indexes.get(identifier) ?? -1;
    const component = components[index];
    if (component === undefined) continue;
    for (const reference of componentRefs(component)) {
      if (!indexes.has(reference)) {
        throw refuse(
          `Component ${identifier} references unknown component ${reference}`,
          pointer("createSurface", "components", index),
          "INTEGRITY_ERROR",
        );
      }
      if (!reachable.has(reference)) {
        reachable.add(reference);
        pending.push(reference);
      }
    }
  }
  components.forEach((component, index) => {
    if (!reachable.has(component.id)) {
      throw refuse(
        `Component ${component.id} is not reachable from root`,
        pointer("createSurface", "components", index),
        "INTEGRITY_ERROR",
      );
    }
  });
  return indexes;
};

const MISSING = Symbol("missing");
const indexPattern = /^(?:0|[1-9]\d*)$/u;

export const absolutePath = (path: string, scope: string): string =>
  path.startsWith("/") ? path : `${scope}/${path}`;

const lookup = (
  data: Record<string, JsonValue>,
  path: string,
): JsonValue | typeof MISSING => {
  let current: JsonValue = data;
  const parts = path.split("/");
  // Leading and trailing slashes do not name a key, as in Python's path.strip("/").
  while (parts[0] === "") parts.shift();
  while (parts.at(-1) === "") parts.pop();
  for (const part of parts.length === 0 ? [""] : parts) {
    if (isObject(current)) {
      if (!Object.hasOwn(current, part)) return MISSING;
      current = current[part] as JsonValue;
    } else if (
      Array.isArray(current) &&
      indexPattern.test(part) &&
      Number(part) < current.length
    ) {
      current = current[Number(part)] as JsonValue;
    } else {
      return MISSING;
    }
  }
  return current;
};

const isBinding = (value: unknown): value is DataBinding =>
  isObject(value) &&
  Object.keys(value).length === 1 &&
  typeof value["@path"] === "string";

const inputComponents = new Set(["TextField", "CheckBox", "ChoicePicker"]);
type InputComponent =
  | TextFieldComponent
  | ChoicePickerComponent
  | (ViewComponent & { component: "CheckBox" });

const isInput = (component: ViewComponent): component is InputComponent =>
  inputComponents.has(component.component);

class Resolver {
  rendered = 0;
  readonly inputs = new Map<string, InputComponent>();

  constructor(
    private readonly components: ViewComponent[],
    private readonly data: Record<string, JsonValue>,
    private readonly indexes: Map<string, number>,
  ) {}

  node(identifier: string, scope: string, depth: number): ViewNode {
    const index = this.indexes.get(identifier) ?? -1;
    const component = this.components[index];
    const path = pointer("createSurface", "components", index);
    if (component === undefined) {
      throw refuse(`Unknown component ${identifier}`, null, "INTEGRITY_ERROR");
    }
    if (depth > MAX_COMPONENT_DEPTH) {
      throw refuse("Components nest too deeply or form a cycle", path);
    }
    this.rendered += 1;
    if (this.rendered > MAX_RENDERED_COMPONENTS) {
      throw refuse("View expands to too many components", path);
    }
    const resolved = this.resolveDisplay(component, scope, path);
    const children = this.children(component, scope, depth, path);
    const node: ViewNode = {
      component: resolved,
      pointer: path,
      scope,
      children,
      rows: [],
      inputValue: null,
      inputPath: null,
    };
    if (component.component === "Table") {
      node.rows = this.rows(component, scope, path);
      this.rendered += node.rows.length;
      if (this.rendered > MAX_RENDERED_COMPONENTS) {
        throw refuse(
          "View expands to too many components and table rows",
          path,
        );
      }
    }
    if (isInput(component)) {
      const inputPath = absolutePath(component.value["@path"], scope);
      node.inputValue = this.inputValue(component, inputPath, path);
      for (const other of this.inputs.keys()) {
        if (
          other === inputPath ||
          other.startsWith(`${inputPath}/`) ||
          inputPath.startsWith(`${other}/`)
        ) {
          throw refuse(
            `Another input already writes to or within ${inputPath}`,
            path,
          );
        }
      }
      this.inputs.set(inputPath, component);
      node.inputPath = inputPath;
    }
    return node;
  }

  private children(
    component: ViewComponent,
    scope: string,
    depth: number,
    path: string,
  ): ViewNode[] {
    if (
      (component.component === "Column" ||
        component.component === "Row" ||
        component.component === "List") &&
      !Array.isArray(component.children)
    ) {
      const template = component.children;
      const itemsPath = absolutePath(template.path, scope);
      const items = lookup(this.data, itemsPath);
      if (!Array.isArray(items)) {
        throw refuse("Template path must name a data model array", path);
      }
      return items.map((_, item) =>
        this.node(template.componentId, `${itemsPath}/${item}`, depth + 1),
      );
    }
    return componentRefs(component).map((reference) =>
      this.node(reference, scope, depth + 1),
    );
  }

  private resolveDisplay(
    component: ViewComponent,
    scope: string,
    path: string,
  ): ViewComponent {
    const keep = new Set<string>();
    if (isInput(component)) keep.add("value");
    if (component.component === "Table") keep.add("rows");
    if (component.component === "Control") keep.add("request");
    const substitute = (value: unknown): unknown => {
      if (isBinding(value)) {
        const found = lookup(this.data, absolutePath(value["@path"], scope));
        if (found === MISSING) {
          throw refuse(
            `Binding ${value["@path"]} has no data model value`,
            path,
          );
        }
        return found;
      }
      if (Array.isArray(value)) return value.map(substitute);
      if (isObject(value)) {
        return Object.fromEntries(
          Object.entries(value).map(([key, item]) => [key, substitute(item)]),
        );
      }
      return value;
    };
    const resolved = Object.fromEntries(
      Object.entries(component).map(([key, value]) => [
        key,
        keep.has(key) ? value : substitute(value),
      ]),
    );
    if (!componentSchema(component.component).safeParse(resolved).success) {
      throw refuse("Bound value does not fit the component", path);
    }
    return resolved as unknown as ViewComponent;
  }

  private rows(
    table: TableComponent,
    scope: string,
    path: string,
  ): Array<Record<string, JsonValue>> {
    const rows = lookup(this.data, absolutePath(table.rows["@path"], scope));
    if (!Array.isArray(rows)) {
      throw refuse("Table rows must name a data model array", path);
    }
    const types = new Map(
      table.columns.map((column) => [column.key, column.type ?? "text"]),
    );
    for (const row of rows) {
      if (!isObject(row) || Object.keys(row).some((key) => !types.has(key))) {
        throw refuse(
          "Table rows must be objects with only the table's column keys",
          path,
        );
      }
      for (const [key, item] of Object.entries(row)) {
        if (item !== null && !hasType(item, types.get(key) as string)) {
          throw refuse(
            `Table cell ${key} does not match its column type`,
            path,
          );
        }
      }
    }
    return rows as Array<Record<string, JsonValue>>;
  }

  private inputValue(
    component: InputComponent,
    inputPath: string,
    path: string,
  ): JsonValue {
    const value = lookup(this.data, inputPath);
    if (value === MISSING) return null;
    let valid: boolean;
    if (component.component === "TextField") {
      valid =
        typeof value === "string" && characterCount(value) <= MAX_STRING_LENGTH;
    } else if (component.component === "CheckBox") {
      valid = typeof value === "boolean";
    } else {
      const allowed = new Set(component.options.map((option) => option.value));
      valid =
        Array.isArray(value) &&
        value.every(
          (item: JsonValue) => typeof item === "string" && allowed.has(item),
        ) &&
        (component.variant === "multipleSelection" || value.length <= 1);
    }
    if (!valid) {
      throw refuse("Input's current value does not match the input", path);
    }
    return value;
  }
}

const hasType = (value: JsonValue, type: string): boolean =>
  type === "number" ? typeof value === "number"
  : type === "boolean" ? typeof value === "boolean"
  : typeof value === "string";

function* walk(node: ViewNode): Generator<ViewNode> {
  yield node;
  for (const child of node.children) yield* walk(child);
}

export const viewNodes = walk;

const checkProgress = (node: ViewNode): void => {
  const component = node.component;
  if (component.component !== "Progress") return;
  const value = component.value as number;
  if (!((component.min ?? 0) <= value && value <= (component.max ?? 1))) {
    throw refuse("Progress value lies outside its bounds", node.pointer);
  }
};

const checkControls = (
  root: ViewNode,
  data: Record<string, JsonValue>,
  inputs: Map<string, InputComponent>,
  untrusted: boolean,
): void => {
  for (const node of walk(root)) {
    const component = node.component;
    if (component.component !== "Control") continue;
    const request = component.request;
    if (untrusted && request.kind !== "platform-request") {
      throw refuse(
        "Controls in agent and service views may only open a platform request review",
        node.pointer,
      );
    }
    if (request.reason !== undefined) {
      if (untrusted) {
        throw refuse(
          "Controls in agent and service views may not bind a free-text reason",
          node.pointer,
        );
      }
      const target = inputs.get(
        absolutePath(request.reason["@path"], node.scope),
      );
      if (target?.component !== "TextField") {
        throw refuse("A control's reason must bind a text field", node.pointer);
      }
    }
    for (const [name, argument] of Object.entries(request.arguments ?? {})) {
      if (!isBinding(argument)) continue;
      const path = absolutePath(argument["@path"], node.scope);
      const target = inputs.get(path);
      const value = lookup(data, path);
      if (target === undefined) {
        const bounded =
          typeof value === "boolean" ||
          typeof value === "number" ||
          (typeof value === "string" &&
            characterCount(value) <= MAX_INPUT_LENGTH);
        if (!bounded) {
          throw refuse(
            `Request field ${name} must bind an input or a short data model value`,
            node.pointer,
          );
        }
      } else if (target.component === "TextField") {
        if (target.variant === "longText") {
          throw refuse(
            `Request field ${name} may not bind a free-text input`,
            node.pointer,
          );
        }
        if (
          typeof value === "string" &&
          characterCount(value) > MAX_INPUT_LENGTH
        ) {
          throw refuse(
            `Request field ${name} binds a value longer than ${MAX_INPUT_LENGTH}`,
            node.pointer,
          );
        }
      }
    }
  }
};

const checkProfile = (message: ViewMessage, origin: ViewOrigin): ViewNode => {
  const surface = message.createSurface;
  const untrusted = origin.kind !== "system";
  const data = (surface.dataModel ?? {}) as Record<string, JsonValue>;
  const dataPointer = pointer("createSurface", "dataModel");
  checkDataModel(data, dataPointer, 0, untrusted);
  if (utf8Bytes(data) > MAX_DATA_MODEL_BYTES) {
    throw refuse(
      `Data model exceeds ${MAX_DATA_MODEL_BYTES} bytes`,
      dataPointer,
    );
  }
  surface.components.forEach((component, index) =>
    checkModelRules(component, pointer("createSurface", "components", index)),
  );
  const indexes = checkIntegrity(surface.components);
  const resolver = new Resolver(surface.components, data, indexes);
  const root = resolver.node("root", "", 0);
  for (const node of walk(root)) checkProgress(node);
  checkControls(root, data, resolver.inputs, untrusted);
  if (untrusted) {
    for (const [path, value] of strings(
      surface.components,
      pointer("createSurface", "components"),
    )) {
      checkUntrustedString(value, path);
    }
    checkUntrustedString(
      surface.surfaceId,
      pointer("createSurface", "surfaceId"),
    );
  }
  return root;
};

/**
 * Validate a recorded view before anything of it renders; throw `ViewRefusal` otherwise.
 *
 * The record is the `record` of a projected view: its profile version, its origin as the
 * gateway recorded it, and one A2UI `createSurface` message.
 */
export const parseViewRecord = (record: unknown): ParsedView => {
  const envelope = recordSchema.safeParse(record);
  if (!envelope.success) {
    throw refuse("A view record names its profile, origin and message", null);
  }
  const { message, origin } = envelope.data;
  // The 64 KiB limit applies to the document as written, which the gateway checked; the
  // projected record has the profile's defaults filled in, so its size differs.
  if (nestsDeeper(message, MAX_JSON_DEPTH)) {
    throw refuse(`View nests deeper than ${MAX_JSON_DEPTH} levels`, null);
  }
  if (!messageSchema.safeParse(message).success) {
    throw refuse("View is outside the profile", null);
  }
  const parsed = message as ViewMessage;
  for (const [path, value] of strings(parsed, "")) {
    if (!value.isWellFormed()) {
      throw refuse("View strings must be valid Unicode", path);
    }
    if (characterCount(value) > MAX_STRING_LENGTH) {
      throw refuse("View string is too long", path);
    }
  }
  return {
    origin,
    surfaceId: parsed.createSurface.surfaceId,
    root: checkProfile(parsed, origin),
  };
};

/** Name the origin of an agent or service view; system views carry no mark. */
export const originLabel = (origin: ViewOrigin): string | null =>
  origin.kind === "agent" ?
    "Agent view: composed by the agent, not verified by Heartwood"
  : origin.kind === "service" ?
    `Service view from ${origin.service_id}: not verified by Heartwood`
  : null;

/** Say what pressing a control does, in the words every interface uses. */
export const controlSummary = (control: ControlComponent): string => {
  const request = control.request;
  return (
    request.kind === "platform-request" ?
      `Opens a review of platform request ${request.operation}`
    : request.kind === "platform-change" ?
      `Opens a review of platform change ${request.operation}`
    : `Runs command ${request.command}`
  );
};

/** The data model paths of the inputs a control binds, as a press names them. */
export const boundInputPaths = (node: ViewNode, root: ViewNode): string[] => {
  const component = node.component as ControlComponent;
  const inputs = new Set(
    [...walk(root)].flatMap((item) =>
      item.inputPath === null ? [] : [item.inputPath],
    ),
  );
  return Object.values(component.request.arguments ?? {}).flatMap(
    (argument) => {
      if (!isBinding(argument)) return [];
      const path = absolutePath(argument["@path"], node.scope);
      return inputs.has(path) ? [path] : [];
    },
  );
};
