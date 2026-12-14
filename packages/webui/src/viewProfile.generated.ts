/*
 * This source file is part of the Heartwood open-source project
 *
 * SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
 *
 * SPDX-License-Identifier: MIT
 */

/* eslint-disable */
/**
 * Generated from the Pydantic interface view profile.
 * Run `npm run contracts:generate` after changing a shared request or response.
 */

export type ViewComponent =
  | ColumnComponent
  | RowComponent
  | ListComponent
  | CardComponent
  | TabsComponent
  | DividerComponent
  | TextComponent
  | TextFieldComponent
  | CheckBoxComponent
  | ChoicePickerComponent
  | FactsComponent
  | TableComponent
  | MetricComponent
  | StatusComponent
  | ProgressComponent
  | TimelineComponent
  | ReferenceComponent
  | ControlComponent;
export type ChildList = ComponentId[] | ChildTemplate;
/**
 * An ASCII Unicode identifier (UAX #31), as A2UI requires.
 */
export type ComponentId = string;
export type DynamicString = ViewString | DataBinding;
export type ViewString = string;
export type OptionValue = string;
export type Identifier = string;
export type DynamicNumber = ViewNumber | DataBinding;
export type ViewNumber = number;
export type ControlRequest =
  PlatformRequest | PlatformChangeRequest | CommandRequest;
export type ControlArgument = InputString | ViewNumber | boolean | DataBinding;
export type InputString = string;
export type RequestName = string;
export type ViewDataValue =
  ViewDataModel1 | ViewDataValue[] | string | number | boolean | null;

/**
 * One A2UI 1.0 createSurface message of Heartwood's profile heartwood.view.v1. This schema covers structure; the profile also limits sizes, resolves bindings, and refuses URLs, markup and credential phrases in agent and service views.
 */
export interface ViewMessage {
  createSurface: CreateSurface;
  version: "1.0";
}
/**
 * The complete view: components and initial data model.
 */
export interface CreateSurface {
  catalogId: "heartwood.view-catalog.v1";
  /**
   * @minItems 1
   * @maxItems 200
   */
  components: ViewComponent[];
  dataModel?: ViewDataModel;
  /**
   * Names the view within its session; the gateway derives renderer surface IDs.
   */
  surfaceId: string;
}
/**
 * Children stacked vertically.
 */
export interface ColumnComponent {
  children: ChildList;
  component: "Column";
  id: ComponentId;
}
/**
 * Repeat one component for each item of a data model array.
 */
export interface ChildTemplate {
  componentId: ComponentId;
  path: string;
}
/**
 * Children placed side by side where space allows.
 */
export interface RowComponent {
  children: ChildList;
  component: "Row";
  id: ComponentId;
}
/**
 * Children shown as list items.
 */
export interface ListComponent {
  children: ChildList;
  component: "List";
  id: ComponentId;
}
/**
 * One child in a bordered group with an optional title.
 */
export interface CardComponent {
  child: ComponentId;
  component: "Card";
  id: ComponentId;
  title?: DynamicString;
}
/**
 * A JSON Pointer into the view's data model; relative inside a template item.
 */
export interface DataBinding {
  "@path": string;
}
/**
 * Titled sections, of which the browser and notebook show one at a time.
 */
export interface TabsComponent {
  component: "Tabs";
  id: ComponentId;
  /**
   * @minItems 1
   * @maxItems 12
   */
  tabs: Tab[];
}
/**
 * One titled tab with one child.
 */
export interface Tab {
  child: ComponentId;
  title: DynamicString;
}
/**
 * A separating rule.
 */
export interface DividerComponent {
  axis?: "horizontal" | "vertical";
  component: "Divider";
  id: ComponentId;
}
/**
 * Plain text; links, images and markup never render.
 */
export interface TextComponent {
  component: "Text";
  id: ComponentId;
  text: DynamicString;
  variant?: "body" | "caption";
}
/**
 * A text input that writes only to the view's data model.
 */
export interface TextFieldComponent {
  component: "TextField";
  id: ComponentId;
  label: DynamicString;
  placeholder?: DynamicString;
  value: DataBinding;
  variant?: "shortText" | "longText" | "number";
}
/**
 * A boolean input that writes only to the view's data model.
 */
export interface CheckBoxComponent {
  component: "CheckBox";
  id: ComponentId;
  label: DynamicString;
  value: DataBinding;
}
/**
 * A choice among fixed options that writes only to the view's data model.
 */
export interface ChoicePickerComponent {
  component: "ChoicePicker";
  id: ComponentId;
  label?: DynamicString;
  /**
   * @minItems 1
   * @maxItems 50
   */
  options: ChoiceOption[];
  value: DataBinding;
  variant?: "mutuallyExclusive" | "multipleSelection";
}
/**
 * One option of a choice picker.
 */
export interface ChoiceOption {
  label: DynamicString;
  value: OptionValue;
}
/**
 * Label and value pairs.
 */
export interface FactsComponent {
  component: "Facts";
  id: ComponentId;
  /**
   * @minItems 1
   * @maxItems 50
   */
  items: Fact[];
}
/**
 * One label and value pair.
 */
export interface Fact {
  label: DynamicString;
  value: DynamicString;
}
/**
 * Rows of a data model array of objects in typed columns.
 */
export interface TableComponent {
  /**
   * @minItems 1
   * @maxItems 12
   */
  columns: TableColumn[];
  component: "Table";
  id: ComponentId;
  rows: DataBinding;
  sort?: TableSort;
}
/**
 * A typed table column that reads one key of each row.
 */
export interface TableColumn {
  key: Identifier;
  label: ViewString;
  type?: "text" | "number" | "boolean";
}
/**
 * The initial sort order of a table.
 */
export interface TableSort {
  column: Identifier;
  direction?: "ascending" | "descending";
}
/**
 * One number with a label, an optional unit and an optional comparison.
 */
export interface MetricComponent {
  comparison?: DynamicString;
  component: "Metric";
  id: ComponentId;
  label: DynamicString;
  unit?: DynamicString;
  value: DynamicNumber;
}
/**
 * A state from a fixed set with a label.
 */
export interface StatusComponent {
  component: "Status";
  id: ComponentId;
  label: DynamicString;
  state:
    | "success"
    | "warning"
    | "error"
    | "running"
    | "pending"
    | "inactive"
    | "unknown";
}
/**
 * A value between fixed bounds.
 */
export interface ProgressComponent {
  component: "Progress";
  id: ComponentId;
  label?: DynamicString;
  max?: number;
  min?: number;
  value: DynamicNumber;
}
/**
 * Ordered entries with an optional time.
 */
export interface TimelineComponent {
  component: "Timeline";
  id: ComponentId;
  /**
   * @minItems 1
   * @maxItems 100
   */
  items: TimelineItem[];
}
/**
 * One timeline entry.
 */
export interface TimelineItem {
  detail?: DynamicString;
  time?: DynamicString;
  title: DynamicString;
}
/**
 * A link to a Heartwood record; unavailable when the viewer may not see it.
 */
export interface ReferenceComponent {
  component: "Reference";
  id: ComponentId;
  target: ReferenceTarget;
  title?: DynamicString;
}
/**
 * A Heartwood record that trusted code resolves for the viewer.
 */
export interface ReferenceTarget {
  id: DynamicString;
  kind:
    | "project"
    | "session"
    | "file"
    | "artifact"
    | "experiment"
    | "operation"
    | "audit-entry";
}
/**
 * A labelled control that carries one typed request; it has no A2UI action.
 */
export interface ControlComponent {
  component: "Control";
  id: ComponentId;
  label: DynamicString;
  request: ControlRequest;
}
/**
 * A platform request that another person decides; opens a review, never dispatches.
 */
export interface PlatformRequest {
  arguments?: {
    [k: string]: ControlArgument;
  };
  kind: "platform-request";
  operation: RequestName;
  reason?: DataBinding1;
}
/**
 * A JSON Pointer into the view's data model; relative inside a template item.
 */
export interface DataBinding1 {
  "@path": string;
}
/**
 * A direct platform change, reviewed before it applies; system views only.
 */
export interface PlatformChangeRequest {
  arguments?: {
    [k: string]: ControlArgument;
  };
  kind: "platform-change";
  operation: RequestName;
  reason?: DataBinding2;
}
/**
 * A JSON Pointer into the view's data model; relative inside a template item.
 */
export interface DataBinding2 {
  "@path": string;
}
/**
 * A gateway command the projection lists as available; system views only.
 */
export interface CommandRequest {
  arguments?: {
    [k: string]: ControlArgument;
  };
  command: RequestName;
  kind: "command";
  reason?: DataBinding3;
}
/**
 * A JSON Pointer into the view's data model; relative inside a template item.
 */
export interface DataBinding3 {
  "@path": string;
}
/**
 * Keys match [A-Za-z0-9_-]{1,64}; never start with @.
 */
export interface ViewDataModel {
  [k: string]: ViewDataValue;
}
export interface ViewDataModel1 {
  [k: string]: ViewDataValue;
}
