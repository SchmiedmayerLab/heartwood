# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""The fixed ``present_view`` client tool every session's agent receives.

Its description carries the view catalog's instructions and component schemas, generated
from the profile models, so the agent composes views against the same contract the
session validates. A call reaches the session's action review like every other action;
OpenHands answers an approved call with its client-tool acknowledgement.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from functools import cache
from typing import TYPE_CHECKING, Any

from heartwood.core_adapter.agent_views import (
    MAX_CURRENT_VIEWS,
    MAX_VIEWS_PER_TURN,
    PRESENT_VIEW_TOOL,
)
from heartwood.schemas.views import view_catalog_document

if TYPE_CHECKING:
    from openhands.sdk.tool.client_tool import ClientToolSpec


# Short names for the profile's shared types; every other reference keeps its model name.
_TYPE_NAMES = {
    "Child": "component id",
    "ChildList": 'component ids or {"componentId", "path"} template',
    "ComponentId": "component id",
    "ControlArgument": "text, number, boolean or binding",
    "DataBinding": "binding",
    "DynamicNumber": "number or binding",
    "DynamicString": "text or binding",
    "Identifier": "key",
    "InputString": "text",
    "RequestName": "dotted name",
    "ViewNumber": "number",
    "ViewString": "text",
}


def _type(schema: Mapping[str, Any]) -> str:
    """Name a property's type in a few words, from its JSON Schema."""
    if "$ref" in schema:
        name = str(schema["$ref"]).rsplit("/", 1)[-1]
        return _TYPE_NAMES.get(name, name)
    if "enum" in schema:
        return "|".join(str(value) for value in schema["enum"])
    if "const" in schema:
        return json.dumps(schema["const"])
    branches = schema.get("anyOf", schema.get("oneOf"))
    if branches is not None:
        return " or ".join(_type(branch) for branch in branches)
    if schema.get("type") == "array":
        return f"list of {_type(schema['items'])}"
    if schema.get("type") == "object":
        return f"map of {_type(schema.get('additionalProperties', {}))}"
    return str(schema.get("type", "value"))


def _entry(name: str, schema: Mapping[str, Any], *, component: bool) -> str:
    """Summarize one component or record: description, then properties; ? marks optional."""
    required = set(schema.get("required", ()))
    properties = ", ".join(
        f"{key}{'' if key in required else '?'}: {_type(value)}"
        for key, value in schema["properties"].items()
        if not (component and key in {"id", "component"})
    )
    return f"- {name}: {schema.get('description', '').rstrip('.')}. {{{properties}}}"


@cache
def present_view_tool() -> ClientToolSpec:
    """Return the fixed specification of the ``present_view`` tool.

    Each component is summarized from its schema in the generated catalog, so the
    description stays within the fixed prompt budget of the smallest supported window.
    """
    from openhands.sdk.tool.client_tool import ClientToolSpec

    catalog = view_catalog_document()
    components = "\n".join(
        _entry(name, schema, component=True) for name, schema in catalog["components"].items()
    )
    records = "\n".join(
        _entry(name, schema, component=False)
        for name, schema in catalog["$defs"].items()
        if "properties" in schema
    )
    description = (
        "Show the researcher a view in this session: tables, metrics, status, facts, "
        "timelines and references to Heartwood records, laid out with the Heartwood view "
        "catalog. The argument view is one A2UI 1.0 createSurface message.\n"
        f"{catalog['instructions']}\n"
        'Every component has an "id" and a "component" name. A binding is '
        '{"@path": "/pointer"} into the dataModel.\n'
        "A later view with the same surfaceId replaces the earlier one. The session shows at "
        f"most {MAX_CURRENT_VIEWS} of your views, and you may present at most "
        f"{MAX_VIEWS_PER_TURN} views between two researcher messages. The researcher may "
        'review the call first. The result "Tool call dispatched to client." means the '
        "view is shown. A refused call returns the A2UI error code and the JSON Pointer of "
        "the failing field, and the turn ends until the researcher writes again.\n"
        f"Components:\n{components}\nRecords used by components:\n{records}"
    )
    return ClientToolSpec(
        name=PRESENT_VIEW_TOOL,
        description=description,
        parameters={
            "type": "object",
            "properties": {
                "view": {
                    "type": "object",
                    "description": (
                        'One createSurface message: {"version": "1.0", "createSurface": '
                        '{"surfaceId", "catalogId": "heartwood.view-catalog.v1", '
                        '"components", "dataModel"}}.'
                    ),
                }
            },
            "required": ["view"],
            "additionalProperties": False,
        },
    )


__all__ = ["present_view_tool"]
