/*
 * This source file is part of the Heartwood open-source project
 *
 * SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
 *
 * SPDX-License-Identifier: MIT
 */

import { Button } from "@schmiedmayerlab/grove-design-system/components/Button";
import { Card } from "@schmiedmayerlab/grove-design-system/components/Card";
import { Checkbox } from "@schmiedmayerlab/grove-design-system/components/Checkbox";
import { CheckboxGroup } from "@schmiedmayerlab/grove-design-system/components/CheckboxGroup";
import { Input } from "@schmiedmayerlab/grove-design-system/components/Input";
import { Label } from "@schmiedmayerlab/grove-design-system/components/Label";
import { Progress } from "@schmiedmayerlab/grove-design-system/components/Progress";
import { RadioGroup } from "@schmiedmayerlab/grove-design-system/components/RadioGroup";
import { Separator } from "@schmiedmayerlab/grove-design-system/components/Separator";
import { SideLabel } from "@schmiedmayerlab/grove-design-system/components/SideLabel";
import { StatusDot } from "@schmiedmayerlab/grove-design-system/components/StatusDot";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@schmiedmayerlab/grove-design-system/components/Table";
import {
  Tabs,
  TabsContent,
  TabsList,
  TabsTrigger,
} from "@schmiedmayerlab/grove-design-system/components/Tabs";
import { Textarea } from "@schmiedmayerlab/grove-design-system/components/Textarea";
import { ShieldAlert } from "lucide-react";
import {
  Component,
  createContext,
  use,
  useId,
  useMemo,
  useState,
  type ErrorInfo,
  type ReactNode,
} from "react";
import type { JsonValue, ProjectionView } from "../types";
import {
  boundInputPaths,
  controlSummary,
  originLabel,
  parseViewRecord,
  viewNodes,
  ViewRefusal,
  type ParsedView,
  type ViewNode,
} from "../viewProfile";
import type {
  DynamicNumber,
  DynamicString,
  ViewComponent,
} from "../viewProfile.generated";
import { displaySafeText } from "./SafeMarkdown";

/** The payload of the gateway command `control.press`. */
export interface ViewPress {
  view_event_id: string;
  control_id: string;
  scope: string;
  values: Record<string, JsonValue>;
}

/** A view to render: its record, the identity under which it renders, and its digest. */
export type ViewSource = Pick<ProjectionView, "eventId" | "record"> & {
  viewSha256?: string;
};

/** A Heartwood record that a `Reference` names. */
export interface ReferenceTarget {
  kind: keyof typeof referenceLabels;
  id: string;
}

interface HeartwoodViewProps {
  view: ViewSource;
  /** Whether controls are unavailable, for example while a command is in flight. */
  disabled: boolean;
  onPress: (press: ViewPress) => void;
  /**
   * Whether the host reviews and applies the `platform-change` controls of system views,
   * as the platform console does. Without it, system views send no press.
   */
  systemChanges?: boolean;
  /** The address of a referenced record that the viewer may open, or null. */
  resolveReference?: (target: ReferenceTarget) => string | null;
}

const statusLabels = {
  success: "OK",
  warning: "Warning",
  error: "Error",
  running: "Running",
  pending: "Pending",
  inactive: "Inactive",
  unknown: "Unknown",
} as const;

const statusDots = {
  success: "success",
  warning: "warning",
  error: "destructive",
  running: "primary",
  pending: "default",
  inactive: "default",
  unknown: "default",
} as const;

const referenceLabels = {
  project: "Project",
  session: "Session",
  file: "File",
  artifact: "Artifact",
  experiment: "Experiment record",
  operation: "Operation",
  "audit-entry": "Audit entry",
} as const;

/** A resolved display value; validation leaves no binding in a display property. */
/**
 * Write a view number as every interface shows it, from its value alone, as
 * `heartwood.schemas.views.format_number` does: an integral value without a fraction,
 * any other value in positional notation from its shortest round-trip form.
 */
export const formatNumber = (value: number): string => {
  if (Number.isInteger(value)) return value.toFixed(0);
  const shortest = String(value);
  const exponent = shortest.indexOf("e-");
  if (exponent === -1) return shortest;
  const sign = shortest.startsWith("-") ? "-" : "";
  const digits = shortest.slice(sign.length, exponent).replace(".", "");
  const zeros = Number(shortest.slice(exponent + 2)) - 1;
  return `${sign}0.${"0".repeat(zeros)}${digits}`;
};

const text = (value: DynamicString | DynamicNumber | undefined): string =>
  typeof value === "string" ? displaySafeText(value)
  : typeof value === "number" ? formatNumber(value)
  : "";

interface ViewContextValue {
  view: ViewSource;
  /** Controls that a view lists more than once; the gateway refuses their presses. */
  repeatedControls: Set<string>;
  prefixId: string;
  positions: Map<ViewNode, number>;
  parsed: ParsedView;
  values: Record<string, JsonValue>;
  setValue: (path: string, value: JsonValue) => void;
  disabled: boolean;
  onPress: (press: ViewPress) => void;
  systemChanges: boolean;
  resolveReference: ((target: ReferenceTarget) => string | null) | undefined;
}

const ViewContext = createContext<ViewContextValue | null>(null);
const useView = (): ViewContextValue => {
  const context = use(ViewContext);
  if (context === null) throw new Error("A view node renders inside a view");
  return context;
};

/** An identifier for one rendered node from its position in the tree, unique on the page. */
const useElementId = (node: ViewNode, part = ""): string => {
  const { prefixId, positions } = useView();
  return `${prefixId}-${positions.get(node) ?? -1}${part}`;
};

// A view may list the same child twice, so positions name the rendered children.
const Children = ({ node }: { node: ViewNode }) =>
  node.children.map((child, index) => (
    // eslint-disable-next-line @eslint-react/no-array-index-key
    <ViewNodeContent key={index} node={child} />
  ));

/** Round as Python's round does, so a share reads as in the terminal. */
const roundHalfEven = (value: number): number => {
  const floor = Math.floor(value);
  const rest = value - floor;
  if (rest !== 0.5) return Math.round(value);
  return floor % 2 === 0 ? floor : floor + 1;
};

const cell = (value: JsonValue | undefined): string =>
  value === null || value === undefined ? "-"
  : typeof value === "boolean" ?
    value ? "yes"
    : "no"
  : typeof value === "string" ? displaySafeText(value)
  : typeof value === "number" ? formatNumber(value)
  : "";

/** Compare strings by code point, as Python does. */
const compareCodePoints = (left: string, right: string): number => {
  let first = 0;
  let second = 0;
  while (first < left.length && second < right.length) {
    const a = left.codePointAt(first) ?? 0;
    const b = right.codePointAt(second) ?? 0;
    if (a !== b) return a < b ? -1 : 1;
    first += a > 0xffff ? 2 : 1;
    second += b > 0xffff ? 2 : 1;
  }
  return Math.sign(left.length - first - (right.length - second));
};

// Column keys such as "constructor" must not read the prototype.
const cellValue = (row: Record<string, JsonValue>, key: string): JsonValue =>
  Object.hasOwn(row, key) ? (row[key] ?? null) : null;

const sortedRows = (node: ViewNode) => {
  const component = node.component;
  if (component.component !== "Table" || component.sort === undefined) {
    return node.rows;
  }
  const key = component.sort.column;
  const direction = component.sort.direction === "descending" ? -1 : 1;
  const present = node.rows.filter((row) => cellValue(row, key) !== null);
  const absent = node.rows.filter((row) => cellValue(row, key) === null);
  present.sort((left, right) => {
    const a = cellValue(left, key) as string | number | boolean;
    const b = cellValue(right, key) as string | number | boolean;
    if (typeof a === "string" && typeof b === "string") {
      return compareCodePoints(a, b) * direction;
    }
    return (
      a < b ? -direction
      : a > b ? direction
      : 0
    );
  });
  return [...present, ...absent];
};

/** Every catalog component; a component outside this table never renders. */
const renderers: {
  [Name in ViewComponent["component"]]: (props: {
    node: ViewNode;
    component: Extract<ViewComponent, { component: Name }>;
  }) => ReactNode;
} = {
  Column: ({ node }) => (
    <div className="view-column">
      <Children node={node} />
    </div>
  ),
  Row: ({ node }) => (
    <div className="view-row">
      <Children node={node} />
    </div>
  ),
  List: ({ node }) => (
    <ul className="view-list">
      {node.children.map((child, index) => (
        // eslint-disable-next-line @eslint-react/no-array-index-key
        <li key={index}>
          <ViewNodeContent node={child} />
        </li>
      ))}
    </ul>
  ),
  Card: ({ node, component }) => (
    <Card className="view-card">
      {component.title === undefined ? null : (
        <h3 className="view-card-title">{text(component.title)}</h3>
      )}
      <div className="view-card-body">
        <Children node={node} />
      </div>
    </Card>
  ),
  Tabs: ({ node, component }) => (
    <Tabs className="view-tabs" defaultValue="0">
      <TabsList>
        {component.tabs.map((tab, index) => (
          <TabsTrigger
            // eslint-disable-next-line @eslint-react/no-array-index-key
            key={index}
            value={String(index)}
          >
            {text(tab.title)}
          </TabsTrigger>
        ))}
      </TabsList>
      {node.children.map((child, index) => (
        // Every tab stays mounted and the inactive ones are hidden by style.
        <TabsContent
          forceMount
          // eslint-disable-next-line @eslint-react/no-array-index-key
          key={index}
          value={String(index)}
        >
          <ViewNodeContent node={child} />
        </TabsContent>
      ))}
    </Tabs>
  ),
  Divider: ({ component }) => (
    <Separator
      className="view-divider"
      decorative
      orientation={component.axis ?? "horizontal"}
    />
  ),
  Text: ({ component }) => (
    <p
      className={
        component.variant === "caption" ? "view-text view-caption" : "view-text"
      }
    >
      {text(component.text)}
    </p>
  ),
  Facts: ({ component }) => (
    <dl className="view-facts">
      {component.items.map((item, index) => (
        // Labels may repeat, so the position identifies each pair.
        // eslint-disable-next-line @eslint-react/no-array-index-key
        <div key={index}>
          <dt>{text(item.label)}</dt>
          <dd>{text(item.value)}</dd>
        </div>
      ))}
    </dl>
  ),
  Table: ({ node, component }) => {
    const rows = sortedRows(node);
    const label = component.columns.map((column) => column.label).join(", ");
    return (
      <div
        aria-label={displaySafeText(`Table of ${label}`)}
        className="view-table"
        role="region"
        tabIndex={0}
      >
        <Table>
          <TableHeader>
            <TableRow isHoverable={false}>
              {component.columns.map((column) => (
                <TableHead
                  className={
                    column.type === "number" ? "view-number" : undefined
                  }
                  key={column.key}
                >
                  {displaySafeText(column.label)}
                </TableHead>
              ))}
            </TableRow>
          </TableHeader>
          <TableBody>
            {rows.length === 0 ?
              <TableRow isHoverable={false}>
                <TableCell colSpan={component.columns.length}>
                  No rows
                </TableCell>
              </TableRow>
            : rows.map((row, index) => (
                // Rows have no identity of their own, so their position names them.
                // eslint-disable-next-line @eslint-react/no-array-index-key
                <TableRow isHoverable={false} key={index}>
                  {component.columns.map((column) => (
                    <TableCell
                      className={
                        column.type === "number" ? "view-number" : undefined
                      }
                      key={column.key}
                    >
                      {cell(cellValue(row, column.key))}
                    </TableCell>
                  ))}
                </TableRow>
              ))
            }
          </TableBody>
        </Table>
      </div>
    );
  },
  Metric: ({ component }) => (
    <div className="view-metric">
      <span>{text(component.label)}</span>
      <strong>
        {text(component.value)}
        {component.unit === undefined ? null : ` ${text(component.unit)}`}
      </strong>
      {component.comparison === undefined ? null : (
        <small>{text(component.comparison)}</small>
      )}
    </div>
  ),
  Status: ({ component }) => (
    <p className="view-status">
      <StatusDot aria-hidden status={statusDots[component.state]} />
      <strong>{statusLabels[component.state]}</strong>
      <span>{text(component.label)}</span>
    </p>
  ),
  Progress: ({ component }) => {
    const minimum = component.min ?? 0;
    const maximum = component.max ?? 1;
    const share = roundHalfEven(
      (((component.value as number) - minimum) / (maximum - minimum)) * 100,
    );
    const label =
      component.label === undefined ? "Progress" : text(component.label);
    return (
      <div className="view-progress">
        <span>
          {label}: {share}%
        </span>
        <Progress aria-label={label} color="primary" max={100} value={share} />
      </div>
    );
  },
  Timeline: ({ component }) => (
    <ol className="view-timeline">
      {component.items.map((item, index) => (
        // Entries may repeat, so the position identifies each one.
        // eslint-disable-next-line @eslint-react/no-array-index-key
        <li key={index}>
          {item.time === undefined ? null : <small>{text(item.time)}</small>}
          <span>{text(item.title)}</span>
          {item.detail === undefined ? null : (
            <span className="view-caption">{text(item.detail)}</span>
          )}
        </li>
      ))}
    </ol>
  ),
  // A reference is unavailable unless the host resolves it for the viewer, as the
  // console does for a running session; the terminal and the notebook resolve none.
  Reference: function ViewReference({ component }) {
    const { resolveReference } = useView();
    const label = referenceLabels[component.target.kind];
    const identifier = component.target.id;
    const href =
      typeof identifier === "string" ?
        (resolveReference?.({ kind: component.target.kind, id: identifier }) ??
        null)
      : null;
    if (href === null) {
      return <p className="view-reference">{label}: unavailable</p>;
    }
    return (
      <p className="view-reference view-reference-link">
        <Button asChild size="sm">
          <a href={href}>
            {component.title === undefined ? label : text(component.title)}
          </a>
        </Button>
      </p>
    );
  },
  TextField: function ViewTextField({ node, component }) {
    const { values, setValue } = useView();
    const path = node.inputPath ?? "";
    const current = values[path] ?? node.inputValue;
    const id = useElementId(node);
    const props = {
      id,
      placeholder:
        component.placeholder === undefined ?
          undefined
        : text(component.placeholder),
      value: typeof current === "string" ? current : "",
    };
    return (
      <div className="view-field">
        <Label htmlFor={id}>{text(component.label)}</Label>
        {component.variant === "longText" ?
          <Textarea
            {...props}
            onChange={(event) => setValue(path, event.target.value)}
          />
        : <Input
            {...props}
            inputMode={component.variant === "number" ? "decimal" : undefined}
            onChange={(event) => setValue(path, event.target.value)}
          />
        }
      </div>
    );
  },
  CheckBox: function ViewCheckBox({ node, component }) {
    const { values, setValue } = useView();
    const path = node.inputPath ?? "";
    // The same Grove label as the options of a multiple selection, so both align.
    return (
      <SideLabel label={text(component.label)}>
        <Checkbox
          checked={(values[path] ?? node.inputValue) === true}
          onCheckedChange={(checked) => setValue(path, checked === true)}
        />
      </SideLabel>
    );
  },
  ChoicePicker: function ViewChoicePicker({ node, component }) {
    const { values, setValue } = useView();
    const path = node.inputPath ?? "";
    const current = values[path] ?? node.inputValue;
    const selected = Array.isArray(current) ? (current as string[]) : [];
    const labelId = useElementId(node, "-label");
    const options = component.options.map((option) => ({
      label: text(option.label),
      value: option.value,
    }));
    return (
      <div className="view-field">
        {component.label === undefined ? null : (
          <span className="view-field-label" id={labelId}>
            {text(component.label)}
          </span>
        )}
        {component.variant === "multipleSelection" ?
          <CheckboxGroup
            aria-label={component.label === undefined ? "Options" : undefined}
            aria-labelledby={
              component.label === undefined ? undefined : labelId
            }
            options={options}
            role="group"
            value={selected}
            onChange={(chosen) => setValue(path, chosen)}
          />
        : <RadioGroup
            aria-label={component.label === undefined ? "Options" : undefined}
            aria-labelledby={
              component.label === undefined ? undefined : labelId
            }
            options={options}
            value={selected[0] ?? ""}
            onChange={(chosen) => setValue(path, [chosen])}
          />
        }
      </div>
    );
  },
  Control: function ViewControl({ node, component }) {
    const {
      view,
      parsed,
      values,
      disabled,
      onPress,
      repeatedControls,
      systemChanges,
    } = useView();
    const summaryId = useElementId(node, "-summary");
    const repeated = repeatedControls.has(controlKey(node));
    // Agent and service views press only platform requests, which the gateway reviews;
    // system views press only platform changes, and only for a host that reviews them.
    const pressable =
      !repeated &&
      (parsed.origin.kind === "system" ?
        systemChanges && component.request.kind === "platform-change"
      : component.request.kind === "platform-request");
    const press = () => {
      const bound = boundInputPaths(node, parsed.root);
      const inputs = new Map(
        [...viewNodes(parsed.root)].map((item) => [item.inputPath, item]),
      );
      const entered: Record<string, JsonValue> = {};
      for (const path of bound) {
        const value = values[path] ?? inputs.get(path)?.inputValue ?? null;
        if (value !== null) entered[path] = value;
      }
      onPress({
        view_event_id: view.eventId,
        control_id: component.id,
        scope: node.scope,
        values: entered,
      });
    };
    return (
      <div className="view-control">
        <Button
          aria-describedby={summaryId}
          disabled={disabled || !pressable}
          size="sm"
          variant="outline"
          onClick={press}
        >
          {text(component.label)}
        </Button>
        <span className="view-caption" id={summaryId}>
          {displaySafeText(controlSummary(component))}
          {repeated ?
            ". This control appears more than once in the view, so it cannot be pressed."
          : null}
        </span>
      </div>
    );
  },
};

const controlKey = (node: ViewNode): string =>
  `${node.component.id}\u0000${node.scope}`;

/** The name of a view: its first text, or its surface identifier. */
const viewTitle = (parsed: ParsedView): string => {
  for (const node of viewNodes(parsed.root)) {
    if (node.component.component === "Text") {
      const title = text(node.component.text).split("\n")[0] ?? "";
      if (title.trim() !== "") return title.slice(0, 120);
    }
  }
  return displaySafeText(parsed.surfaceId);
};

const isCatalogComponent = (name: string): name is ViewComponent["component"] =>
  Object.hasOwn(renderers, name);

const ViewNodeContent = ({ node }: { node: ViewNode }) => {
  const name = node.component.component;
  if (!isCatalogComponent(name)) {
    throw new Error(
      "A view component outside the catalog reached the renderer",
    );
  }
  const Renderer = renderers[name] as (props: {
    node: ViewNode;
    component: ViewComponent;
  }) => ReactNode;
  return <Renderer component={node.component} node={node} />;
};

/** Discard everything a view rendered when any part of it fails to render. */
class ViewBoundary extends Component<
  { fallback: ReactNode; children: ReactNode },
  { failed: boolean }
> {
  override state = { failed: false };

  static getDerivedStateFromError(): { failed: boolean } {
    return { failed: true };
  }

  override componentDidCatch(_error: Error, _info: ErrorInfo): void {
    // The fallback names the view by its digest; the error text may hold view content.
  }

  override render(): ReactNode {
    return this.state.failed ? this.props.fallback : this.props.children;
  }
}

const UnavailableView = ({
  view,
  code,
}: {
  view: ViewSource;
  code: string;
}) => (
  <article
    aria-label="View not shown"
    className="heartwood-view heartwood-view-unavailable"
  >
    <p>This view cannot be shown in the browser.</p>
    <dl>
      {view.viewSha256 === undefined ? null : (
        <>
          <dt>View SHA-256</dt>
          <dd>{displaySafeText(view.viewSha256)}</dd>
        </>
      )}
      <dt>Reason</dt>
      <dd>{code}</dd>
    </dl>
  </article>
);

const RenderedView = ({
  view,
  parsed,
  disabled,
  onPress,
  systemChanges = false,
  resolveReference,
}: HeartwoodViewProps & { parsed: ParsedView }) => {
  const [values, setValues] = useState<Record<string, JsonValue>>({});
  const prefixId = useId();
  const positions = useMemo(
    () =>
      new Map([...viewNodes(parsed.root)].map((node, index) => [node, index])),
    [parsed],
  );
  const repeatedControls = useMemo(() => {
    const seen = new Set<string>();
    const repeated = new Set<string>();
    for (const node of viewNodes(parsed.root)) {
      if (node.component.component !== "Control") continue;
      const key = controlKey(node);
      if (seen.has(key)) repeated.add(key);
      seen.add(key);
    }
    return repeated;
  }, [parsed]);
  const context = useMemo<ViewContextValue>(
    () => ({
      view,
      repeatedControls,
      prefixId,
      positions,
      parsed,
      values,
      setValue: (path, value) =>
        setValues((current) => ({ ...current, [path]: value })),
      disabled,
      onPress,
      systemChanges,
      resolveReference,
    }),
    [
      disabled,
      resolveReference,
      systemChanges,
      prefixId,
      onPress,
      parsed,
      positions,
      repeatedControls,
      values,
      view,
    ],
  );
  const label = originLabel(parsed.origin);
  return (
    <ViewContext value={context}>
      <article
        // Agent and service views keep their origin in the name, before the title.
        aria-label={
          label === null ? viewTitle(parsed) : `${label}. ${viewTitle(parsed)}`
        }
        className="heartwood-view"
        data-origin={parsed.origin.kind}
      >
        {label === null ? null : (
          <p className="heartwood-view-origin">
            <ShieldAlert aria-hidden="true" />
            {displaySafeText(label)}
          </p>
        )}
        <ViewNodeContent node={parsed.root} />
      </article>
    </ViewContext>
  );
};

/**
 * Render one recorded view of the session with Grove.
 *
 * The record is validated with the browser profile before anything of it renders. A record
 * that the profile refuses, or that names a component outside the catalog, shows only its
 * digest. Input values stay in this component; only a press of a control sends them, as the
 * gateway command `control.press`.
 */
export const HeartwoodView = ({
  view,
  disabled,
  onPress,
  systemChanges,
  resolveReference,
}: HeartwoodViewProps) => {
  const parsed = useMemo(() => {
    try {
      return parseViewRecord(view.record);
    } catch (error) {
      // Any failure of validation is a refusal; nothing of the record renders.
      return error instanceof ViewRefusal ? error : (
          new ViewRefusal("VALIDATION_FAILED", "View validation failed")
        );
    }
  }, [view.record]);
  if (parsed instanceof ViewRefusal) {
    return <UnavailableView code={parsed.code} view={view} />;
  }
  if (
    [...viewNodes(parsed.root)].some(
      (node) => !isCatalogComponent(node.component.component),
    )
  ) {
    return <UnavailableView code="COMPONENT_NOT_IN_CATALOG" view={view} />;
  }
  return (
    <ViewBoundary
      fallback={<UnavailableView code="RENDERING_FAILED" view={view} />}
      key={view.eventId}
    >
      <RenderedView
        disabled={disabled}
        key={view.eventId}
        parsed={parsed}
        resolveReference={resolveReference}
        systemChanges={systemChanges}
        view={view}
        onPress={onPress}
      />
    </ViewBoundary>
  );
};
