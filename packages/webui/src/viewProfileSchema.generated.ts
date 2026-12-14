/*
 * This source file is part of the Heartwood open-source project
 *
 * SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
 *
 * SPDX-License-Identifier: MIT
 */

/**
 * Generated from the Pydantic interface view profile.
 * Run `npm run contracts:generate` after changing a shared request or response.
 */
export const viewProfileJsonSchema = {
  $defs: {
    CardComponent: {
      additionalProperties: false,
      properties: {
        child: { $ref: "#/$defs/ComponentId" },
        component: { const: "Card", type: "string" },
        id: { $ref: "#/$defs/ComponentId" },
        title: { $ref: "#/$defs/DynamicString" },
      },
      required: ["id", "component", "child"],
      type: "object",
    },
    CheckBoxComponent: {
      additionalProperties: false,
      properties: {
        component: { const: "CheckBox", type: "string" },
        id: { $ref: "#/$defs/ComponentId" },
        label: { $ref: "#/$defs/DynamicString" },
        value: { $ref: "#/$defs/DataBinding" },
      },
      required: ["id", "component", "label", "value"],
      type: "object",
    },
    ChildList: {
      anyOf: [
        {
          items: { $ref: "#/$defs/ComponentId" },
          maxItems: 200,
          type: "array",
        },
        { $ref: "#/$defs/ChildTemplate" },
      ],
    },
    ChildTemplate: {
      additionalProperties: false,
      properties: {
        componentId: { $ref: "#/$defs/ComponentId" },
        path: {
          pattern: "^/?[A-Za-z0-9_-]{1,64}(?:/[A-Za-z0-9_-]{1,64}){0,15}$",
          type: "string",
        },
      },
      required: ["componentId", "path"],
      type: "object",
    },
    ChoiceOption: {
      additionalProperties: false,
      properties: {
        label: { $ref: "#/$defs/DynamicString" },
        value: { $ref: "#/$defs/OptionValue" },
      },
      required: ["label", "value"],
      type: "object",
    },
    ChoicePickerComponent: {
      additionalProperties: false,
      properties: {
        component: { const: "ChoicePicker", type: "string" },
        id: { $ref: "#/$defs/ComponentId" },
        label: { $ref: "#/$defs/DynamicString" },
        options: {
          items: { $ref: "#/$defs/ChoiceOption" },
          maxItems: 50,
          minItems: 1,
          type: "array",
        },
        value: { $ref: "#/$defs/DataBinding" },
        variant: {
          enum: ["mutuallyExclusive", "multipleSelection"],
          type: "string",
        },
      },
      required: ["id", "component", "options", "value"],
      type: "object",
    },
    ColumnComponent: {
      additionalProperties: false,
      properties: {
        children: { $ref: "#/$defs/ChildList" },
        component: { const: "Column", type: "string" },
        id: { $ref: "#/$defs/ComponentId" },
      },
      required: ["id", "component", "children"],
      type: "object",
    },
    CommandRequest: {
      additionalProperties: false,
      properties: {
        arguments: {
          additionalProperties: { $ref: "#/$defs/ControlArgument" },
          maxProperties: 16,
          propertyNames: { $ref: "#/$defs/Identifier" },
          type: "object",
        },
        command: { $ref: "#/$defs/RequestName" },
        kind: { const: "command", type: "string" },
        reason: { $ref: "#/$defs/DataBinding" },
      },
      required: ["kind", "command"],
      type: "object",
    },
    ComponentId: { pattern: "^[A-Za-z_][A-Za-z0-9_]{0,63}$", type: "string" },
    ControlArgument: {
      anyOf: [
        { $ref: "#/$defs/InputString" },
        { $ref: "#/$defs/ViewNumber" },
        { type: "boolean" },
        { $ref: "#/$defs/DataBinding" },
      ],
    },
    ControlComponent: {
      additionalProperties: false,
      properties: {
        component: { const: "Control", type: "string" },
        id: { $ref: "#/$defs/ComponentId" },
        label: { $ref: "#/$defs/DynamicString" },
        request: { $ref: "#/$defs/ControlRequest" },
      },
      required: ["id", "component", "label", "request"],
      type: "object",
    },
    ControlRequest: {
      discriminator: {
        mapping: {
          command: "#/$defs/CommandRequest",
          "platform-change": "#/$defs/PlatformChangeRequest",
          "platform-request": "#/$defs/PlatformRequest",
        },
        propertyName: "kind",
      },
      oneOf: [
        { $ref: "#/$defs/PlatformRequest" },
        { $ref: "#/$defs/PlatformChangeRequest" },
        { $ref: "#/$defs/CommandRequest" },
      ],
    },
    CreateSurface: {
      additionalProperties: false,
      properties: {
        catalogId: { const: "heartwood.view-catalog.v1", type: "string" },
        components: {
          items: { $ref: "#/$defs/ViewComponent" },
          maxItems: 200,
          minItems: 1,
          type: "array",
        },
        dataModel: { $ref: "#/$defs/ViewDataModel", type: "object" },
        surfaceId: { $ref: "#/$defs/Identifier" },
      },
      required: ["surfaceId", "catalogId", "components"],
      type: "object",
    },
    DataBinding: {
      additionalProperties: false,
      properties: {
        "@path": {
          pattern: "^/?[A-Za-z0-9_-]{1,64}(?:/[A-Za-z0-9_-]{1,64}){0,15}$",
          type: "string",
        },
      },
      required: ["@path"],
      type: "object",
    },
    DividerComponent: {
      additionalProperties: false,
      properties: {
        axis: { enum: ["horizontal", "vertical"], type: "string" },
        component: { const: "Divider", type: "string" },
        id: { $ref: "#/$defs/ComponentId" },
      },
      required: ["id", "component"],
      type: "object",
    },
    DynamicNumber: {
      anyOf: [{ $ref: "#/$defs/ViewNumber" }, { $ref: "#/$defs/DataBinding" }],
    },
    DynamicString: {
      anyOf: [{ $ref: "#/$defs/ViewString" }, { $ref: "#/$defs/DataBinding" }],
    },
    Fact: {
      additionalProperties: false,
      properties: {
        label: { $ref: "#/$defs/DynamicString" },
        value: { $ref: "#/$defs/DynamicString" },
      },
      required: ["label", "value"],
      type: "object",
    },
    FactsComponent: {
      additionalProperties: false,
      properties: {
        component: { const: "Facts", type: "string" },
        id: { $ref: "#/$defs/ComponentId" },
        items: {
          items: { $ref: "#/$defs/Fact" },
          maxItems: 50,
          minItems: 1,
          type: "array",
        },
      },
      required: ["id", "component", "items"],
      type: "object",
    },
    Identifier: { pattern: "^[A-Za-z0-9_-]{1,64}$", type: "string" },
    InputString: { maxLength: 256, type: "string" },
    ListComponent: {
      additionalProperties: false,
      properties: {
        children: { $ref: "#/$defs/ChildList" },
        component: { const: "List", type: "string" },
        id: { $ref: "#/$defs/ComponentId" },
      },
      required: ["id", "component", "children"],
      type: "object",
    },
    MetricComponent: {
      additionalProperties: false,
      properties: {
        comparison: { $ref: "#/$defs/DynamicString" },
        component: { const: "Metric", type: "string" },
        id: { $ref: "#/$defs/ComponentId" },
        label: { $ref: "#/$defs/DynamicString" },
        unit: { $ref: "#/$defs/DynamicString" },
        value: { $ref: "#/$defs/DynamicNumber" },
      },
      required: ["id", "component", "label", "value"],
      type: "object",
    },
    OptionValue: { maxLength: 256, minLength: 1, type: "string" },
    PlatformChangeRequest: {
      additionalProperties: false,
      properties: {
        arguments: {
          additionalProperties: { $ref: "#/$defs/ControlArgument" },
          maxProperties: 16,
          propertyNames: { $ref: "#/$defs/Identifier" },
          type: "object",
        },
        kind: { const: "platform-change", type: "string" },
        operation: { $ref: "#/$defs/RequestName" },
        reason: { $ref: "#/$defs/DataBinding" },
      },
      required: ["kind", "operation"],
      type: "object",
    },
    PlatformRequest: {
      additionalProperties: false,
      properties: {
        arguments: {
          additionalProperties: { $ref: "#/$defs/ControlArgument" },
          maxProperties: 16,
          propertyNames: { $ref: "#/$defs/Identifier" },
          type: "object",
        },
        kind: { const: "platform-request", type: "string" },
        operation: { $ref: "#/$defs/RequestName" },
        reason: { $ref: "#/$defs/DataBinding" },
      },
      required: ["kind", "operation"],
      type: "object",
    },
    ProgressComponent: {
      additionalProperties: false,
      properties: {
        component: { const: "Progress", type: "string" },
        id: { $ref: "#/$defs/ComponentId" },
        label: { $ref: "#/$defs/DynamicString" },
        max: { $ref: "#/$defs/ViewNumber" },
        min: { $ref: "#/$defs/ViewNumber" },
        value: { $ref: "#/$defs/DynamicNumber" },
      },
      required: ["id", "component", "value"],
      type: "object",
    },
    ReferenceComponent: {
      additionalProperties: false,
      properties: {
        component: { const: "Reference", type: "string" },
        id: { $ref: "#/$defs/ComponentId" },
        target: { $ref: "#/$defs/ReferenceTarget" },
        title: { $ref: "#/$defs/DynamicString" },
      },
      required: ["id", "component", "target"],
      type: "object",
    },
    ReferenceTarget: {
      additionalProperties: false,
      properties: {
        id: { $ref: "#/$defs/DynamicString" },
        kind: {
          enum: [
            "project",
            "session",
            "file",
            "artifact",
            "experiment",
            "operation",
            "audit-entry",
          ],
          type: "string",
        },
      },
      required: ["kind", "id"],
      type: "object",
    },
    RequestName: {
      maxLength: 128,
      pattern: "^[a-z][a-z0-9-]*(?:\\.[a-z][a-z0-9-]*){0,3}$",
      type: "string",
    },
    RowComponent: {
      additionalProperties: false,
      properties: {
        children: { $ref: "#/$defs/ChildList" },
        component: { const: "Row", type: "string" },
        id: { $ref: "#/$defs/ComponentId" },
      },
      required: ["id", "component", "children"],
      type: "object",
    },
    StatusComponent: {
      additionalProperties: false,
      properties: {
        component: { const: "Status", type: "string" },
        id: { $ref: "#/$defs/ComponentId" },
        label: { $ref: "#/$defs/DynamicString" },
        state: {
          enum: [
            "success",
            "warning",
            "error",
            "running",
            "pending",
            "inactive",
            "unknown",
          ],
          type: "string",
        },
      },
      required: ["id", "component", "state", "label"],
      type: "object",
    },
    Tab: {
      additionalProperties: false,
      properties: {
        child: { $ref: "#/$defs/ComponentId" },
        title: { $ref: "#/$defs/DynamicString" },
      },
      required: ["title", "child"],
      type: "object",
    },
    TableColumn: {
      additionalProperties: false,
      properties: {
        key: { $ref: "#/$defs/Identifier" },
        label: { $ref: "#/$defs/ViewString" },
        type: { enum: ["text", "number", "boolean"], type: "string" },
      },
      required: ["key", "label"],
      type: "object",
    },
    TableComponent: {
      additionalProperties: false,
      properties: {
        columns: {
          items: { $ref: "#/$defs/TableColumn" },
          maxItems: 12,
          minItems: 1,
          type: "array",
        },
        component: { const: "Table", type: "string" },
        id: { $ref: "#/$defs/ComponentId" },
        rows: { $ref: "#/$defs/DataBinding" },
        sort: { $ref: "#/$defs/TableSort" },
      },
      required: ["id", "component", "columns", "rows"],
      type: "object",
    },
    TableSort: {
      additionalProperties: false,
      properties: {
        column: { $ref: "#/$defs/Identifier" },
        direction: { enum: ["ascending", "descending"], type: "string" },
      },
      required: ["column"],
      type: "object",
    },
    TabsComponent: {
      additionalProperties: false,
      properties: {
        component: { const: "Tabs", type: "string" },
        id: { $ref: "#/$defs/ComponentId" },
        tabs: {
          items: { $ref: "#/$defs/Tab" },
          maxItems: 12,
          minItems: 1,
          type: "array",
        },
      },
      required: ["id", "component", "tabs"],
      type: "object",
    },
    TextComponent: {
      additionalProperties: false,
      properties: {
        component: { const: "Text", type: "string" },
        id: { $ref: "#/$defs/ComponentId" },
        text: { $ref: "#/$defs/DynamicString" },
        variant: { enum: ["body", "caption"], type: "string" },
      },
      required: ["id", "component", "text"],
      type: "object",
    },
    TextFieldComponent: {
      additionalProperties: false,
      properties: {
        component: { const: "TextField", type: "string" },
        id: { $ref: "#/$defs/ComponentId" },
        label: { $ref: "#/$defs/DynamicString" },
        placeholder: { $ref: "#/$defs/DynamicString" },
        value: { $ref: "#/$defs/DataBinding" },
        variant: { enum: ["shortText", "longText", "number"], type: "string" },
      },
      required: ["id", "component", "label", "value"],
      type: "object",
    },
    TimelineComponent: {
      additionalProperties: false,
      properties: {
        component: { const: "Timeline", type: "string" },
        id: { $ref: "#/$defs/ComponentId" },
        items: {
          items: { $ref: "#/$defs/TimelineItem" },
          maxItems: 100,
          minItems: 1,
          type: "array",
        },
      },
      required: ["id", "component", "items"],
      type: "object",
    },
    TimelineItem: {
      additionalProperties: false,
      properties: {
        detail: { $ref: "#/$defs/DynamicString" },
        time: { $ref: "#/$defs/DynamicString" },
        title: { $ref: "#/$defs/DynamicString" },
      },
      required: ["title"],
      type: "object",
    },
    ViewComponent: {
      discriminator: {
        mapping: {
          Card: "#/$defs/CardComponent",
          CheckBox: "#/$defs/CheckBoxComponent",
          ChoicePicker: "#/$defs/ChoicePickerComponent",
          Column: "#/$defs/ColumnComponent",
          Control: "#/$defs/ControlComponent",
          Divider: "#/$defs/DividerComponent",
          Facts: "#/$defs/FactsComponent",
          List: "#/$defs/ListComponent",
          Metric: "#/$defs/MetricComponent",
          Progress: "#/$defs/ProgressComponent",
          Reference: "#/$defs/ReferenceComponent",
          Row: "#/$defs/RowComponent",
          Status: "#/$defs/StatusComponent",
          Table: "#/$defs/TableComponent",
          Tabs: "#/$defs/TabsComponent",
          Text: "#/$defs/TextComponent",
          TextField: "#/$defs/TextFieldComponent",
          Timeline: "#/$defs/TimelineComponent",
        },
        propertyName: "component",
      },
      oneOf: [
        { $ref: "#/$defs/ColumnComponent" },
        { $ref: "#/$defs/RowComponent" },
        { $ref: "#/$defs/ListComponent" },
        { $ref: "#/$defs/CardComponent" },
        { $ref: "#/$defs/TabsComponent" },
        { $ref: "#/$defs/DividerComponent" },
        { $ref: "#/$defs/TextComponent" },
        { $ref: "#/$defs/TextFieldComponent" },
        { $ref: "#/$defs/CheckBoxComponent" },
        { $ref: "#/$defs/ChoicePickerComponent" },
        { $ref: "#/$defs/FactsComponent" },
        { $ref: "#/$defs/TableComponent" },
        { $ref: "#/$defs/MetricComponent" },
        { $ref: "#/$defs/StatusComponent" },
        { $ref: "#/$defs/ProgressComponent" },
        { $ref: "#/$defs/TimelineComponent" },
        { $ref: "#/$defs/ReferenceComponent" },
        { $ref: "#/$defs/ControlComponent" },
      ],
    },
    ViewDataModel: {
      additionalProperties: { $ref: "#/$defs/ViewDataValue" },
      propertyNames: { pattern: "^[A-Za-z0-9_-]{1,64}$(?![\\s\\S])" },
      type: "object",
    },
    ViewDataValue: {
      anyOf: [
        { $ref: "#/$defs/ViewDataModel" },
        {
          items: { $ref: "#/$defs/ViewDataValue" },
          maxItems: 200,
          type: "array",
        },
        { maxLength: 2000, type: "string" },
        {
          maximum: 1000000000000000,
          minimum: -1000000000000000,
          type: "number",
        },
        { type: "boolean" },
        { type: "null" },
      ],
    },
    ViewNumber: {
      maximum: 1000000000000000,
      minimum: -1000000000000000,
      type: "number",
    },
    ViewString: { maxLength: 2000, type: "string" },
  },
  $schema: "https://json-schema.org/draft/2020-12/schema",
  additionalProperties: false,
  properties: {
    createSurface: { $ref: "#/$defs/CreateSurface" },
    version: { const: "1.0", type: "string" },
  },
  required: ["version", "createSurface"],
  type: "object",
} as const;
