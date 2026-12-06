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
    "Child": "id",
    "ChildList": "ids|template",
    "ComponentId": "id",
    "ControlRequest": "request",
    "DataBinding": "binding",
    "DynamicNumber": "number",
    "DynamicString": "text",
    "Identifier": "key",
    "InputString": "text",
    "RequestName": "name",
    "ViewNumber": "number",
    "ViewString": "text",
}
# Records that only system views carry, and the request union, which the text describes.
_LEFT_OUT = frozenset({"CommandRequest", "PlatformChangeRequest", "PlatformRequest"})


def _type(schema: Mapping[str, Any]) -> str:
    """Name a property's type in a word or two, from its JSON Schema."""
    if "$ref" in schema:
        name = str(schema["$ref"]).rsplit("/", 1)[-1]
        return _TYPE_NAMES.get(name, name)
    if "enum" in schema:
        return "|".join(str(value) for value in schema["enum"])
    if "const" in schema:
        return json.dumps(schema["const"])
    branches = schema.get("anyOf", schema.get("oneOf"))
    if branches is not None:
        return "|".join(_type(branch) for branch in branches)
    if schema.get("type") == "array":
        return f"[{_type(schema['items'])}]"
    return str(schema.get("type", "value"))


def _entry(name: str, schema: Mapping[str, Any], *, component: bool) -> str:
    """Summarize one component or record by its properties; ? marks an optional one."""
    required = set(schema.get("required", ()))
    properties = ", ".join(
        f"{key}{'' if key in required else '?'}: {_type(value)}"
        for key, value in schema["properties"].items()
        if not (component and key in {"id", "component"})
    )
    return f"{name} {{{properties}}}"


@cache
def present_view_tool() -> ClientToolSpec:
    """Return the fixed specification of the ``present_view`` tool.

    Each component is summarized from its schema in the generated catalog, so the
    description stays within the fixed prompt budget of the smallest supported window,
    also for models that read tools as prompt text.
    """
    from openhands.sdk.tool.client_tool import ClientToolSpec

    catalog = view_catalog_document()
    summaries = [
        *(_entry(name, schema, component=True) for name, schema in catalog["components"].items()),
        *(
            _entry(name, schema, component=False)
            for name, schema in catalog["$defs"].items()
            if "properties" in schema and name not in _LEFT_OUT
        ),
    ]
    description = (
        "Show the researcher a view of tables, metrics and references to Heartwood records.\n"
        f"{catalog['instructions']}\n"
        'Shape: {"version": "1.0", "createSurface": {"surfaceId", "catalogId", '
        '"components": [...], "dataModel": {...}}}\n'
        'Components have "id" and "component"; text or numbers may be bindings '
        '{"@path": "/x"}; a template is {"componentId", "path"}; a Control request is '
        '{"kind": "platform-request", "operation", "arguments"?}.\n'
        "The same surfaceId replaces a view. You may show "
        f"{MAX_CURRENT_VIEWS} views and present {MAX_VIEWS_PER_TURN} per researcher message. "
        '"Tool call dispatched to client." means it is shown; a refusal names the error '
        "code and field and ends the turn.\n"
        "Components and records (? optional):\n" + "\n".join(summaries)
    )
    return ClientToolSpec(
        name=PRESENT_VIEW_TOOL,
        description=description,
        parameters={
            "type": "object",
            "properties": {
                "view": {
                    "type": "object",
                    "description": "One A2UI 1.0 createSurface message.",
                }
            },
            "required": ["view"],
            "additionalProperties": False,
        },
    )


__all__ = ["present_view_tool"]
