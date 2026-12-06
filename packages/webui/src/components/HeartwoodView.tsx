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

interface HeartwoodViewProps {
  view: ProjectionView;
  /** Whether controls are unavailable, for example while a command is in flight. */
  disabled: boolean;
  onPress: (press: ViewPress) => void;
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
const text = (value: DynamicString | DynamicNumber | undefined): string =>
  typeof value === "string" || typeof value === "number" ?
    displaySafeText(String(value))
  : "";

interface ViewContextValue {
  view: ProjectionView;
  parsed: ParsedView;
  values: Record<string, JsonValue>;
  setValue: (path: string, value: JsonValue) => void;
  disabled: boolean;
  onPress: (press: ViewPress) => void;
}

const ViewContext = createContext<ViewContextValue | null>(null);
const useView = (): ViewContextValue => {
  const context = use(ViewContext);
  if (context === null) throw new Error("A view node renders inside a view");
  return context;
};

/** An identifier for one rendered node, unique within the page. */
const elementId = (view: ProjectionView, node: ViewNode, part = ""): string =>
  `view-${view.eventId}${node.pointer}${node.scope}${part}`.replace(
    /[^A-Za-z0-9_-]/gu,
    "-",
  );

const Children = ({ node }: { node: ViewNode }) =>
  node.children.map((child) => (
    <ViewNodeContent key={`${child.pointer}${child.scope}`} node={child} />
  ));

const cell = (value: JsonValue | undefined): string =>
  value === null || value === undefined ? "-"
  : typeof value === "boolean" ?
    value ? "yes"
    : "no"
  : typeof value === "string" || typeof value === "number" ?
    displaySafeText(String(value))
  : "";

const sortedRows = (node: ViewNode) => {
  const component = node.component;
  if (component.component !== "Table" || component.sort === undefined) {
    return node.rows;
  }
  const key = component.sort.column;
  const direction = component.sort.direction === "descending" ? -1 : 1;
  const present = node.rows.filter((row) => (row[key] ?? null) !== null);
  const absent = node.rows.filter((row) => (row[key] ?? null) === null);
  present.sort((left, right) => {
    const a = left[key] as string | number | boolean;
    const b = right[key] as string | number | boolean;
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
      {node.children.map((child) => (
        <li key={`${child.pointer}${child.scope}`}>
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
  Tabs: function ViewTabs({ node, component }) {
    const { view } = useView();
    return (
      <Tabs className="view-tabs" defaultValue="0">
        <TabsList>
          {component.tabs.map((tab, index) => (
            <TabsTrigger
              id={elementId(view, node, `-tab-${index}`)}
              key={tab.child}
              value={String(index)}
            >
              {text(tab.title)}
            </TabsTrigger>
          ))}
        </TabsList>
        {node.children.map((child, index) => (
          // Every tab stays mounted, so a hidden tab keeps its rendered inputs.
          <TabsContent
            forceMount
            key={`${child.pointer}${child.scope}`}
            value={String(index)}
          >
            <ViewNodeContent node={child} />
          </TabsContent>
        ))}
      </Tabs>
    );
  },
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
                      {cell(row[column.key])}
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
    const share = Math.round(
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
  // No browser view resolves records for the viewer yet, so every reference is
  // unavailable, as in the terminal and the notebook.
  Reference: ({ component }) => (
    <p className="view-reference">
      {referenceLabels[component.target.kind]}: unavailable
    </p>
  ),
  TextField: function ViewTextField({ node, component }) {
    const { view, values, setValue } = useView();
    const path = node.inputPath ?? "";
    const current = values[path] ?? node.inputValue;
    const id = elementId(view, node);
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
    const { view, values, setValue } = useView();
    const path = node.inputPath ?? "";
    const id = elementId(view, node);
    return (
      <div className="view-checkbox">
        <Checkbox
          checked={(values[path] ?? node.inputValue) === true}
          id={id}
          onCheckedChange={(checked) => setValue(path, checked === true)}
        />
        <Label htmlFor={id}>{text(component.label)}</Label>
      </div>
    );
  },
  ChoicePicker: function ViewChoicePicker({ node, component }) {
    const { view, values, setValue } = useView();
    const path = node.inputPath ?? "";
    const current = values[path] ?? node.inputValue;
    const selected = Array.isArray(current) ? (current as string[]) : [];
    const labelId = elementId(view, node, "-label");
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
    const { view, parsed, values, disabled, onPress } = useView();
    const summaryId = elementId(view, node, "-summary");
    // Only platform requests of agent and service views are pressed; the gateway refuses
    // every other press, and system views send none.
    const pressable =
      parsed.origin.kind !== "system" &&
      component.request.kind === "platform-request";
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
        </span>
      </div>
    );
  },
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
  view: ProjectionView;
  code: string;
}) => (
  <article
    aria-label="View not shown"
    className="heartwood-view heartwood-view-unavailable"
  >
    <p>This view cannot be shown in the browser.</p>
    <dl>
      <dt>View SHA-256</dt>
      <dd>{displaySafeText(view.viewSha256)}</dd>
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
}: HeartwoodViewProps & { parsed: ParsedView }) => {
  const [values, setValues] = useState<Record<string, JsonValue>>({});
  const context = useMemo<ViewContextValue>(
    () => ({
      view,
      parsed,
      values,
      setValue: (path, value) =>
        setValues((current) => ({ ...current, [path]: value })),
      disabled,
      onPress,
    }),
    [disabled, onPress, parsed, values, view],
  );
  const label = originLabel(parsed.origin);
  return (
    <ViewContext value={context}>
      <article
        aria-label={label ?? "Heartwood view"}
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
}: HeartwoodViewProps) => {
  const parsed = useMemo(() => {
    try {
      return parseViewRecord(view.record);
    } catch (error) {
      if (error instanceof ViewRefusal) return error;
      throw error;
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
        view={view}
        onPress={onPress}
      />
    </ViewBoundary>
  );
};
