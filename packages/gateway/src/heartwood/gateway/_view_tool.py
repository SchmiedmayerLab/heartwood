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
from functools import cache
from typing import TYPE_CHECKING

from heartwood.core_adapter.agent_views import (
    MAX_CURRENT_VIEWS,
    MAX_VIEWS_PER_TURN,
    PRESENT_VIEW_TOOL,
)
from heartwood.schemas.views import view_catalog_document

if TYPE_CHECKING:
    from openhands.sdk.tool.client_tool import ClientToolSpec


@cache
def present_view_tool() -> ClientToolSpec:
    """Return the fixed specification of the ``present_view`` tool."""
    from openhands.sdk.tool.client_tool import ClientToolSpec

    catalog = view_catalog_document()
    definitions = {
        name: value
        for name, value in catalog["$defs"].items()
        if name not in {"anyComponent", "anyFunction"}
    }
    schemas = json.dumps(
        {"components": catalog["components"], "$defs": definitions},
        sort_keys=True,
        separators=(",", ":"),
    )
    description = (
        "Show the researcher a view in this session: tables, metrics, status, facts, "
        "timelines and references to Heartwood records, laid out with the Heartwood view "
        "catalog. The argument view is one A2UI 1.0 createSurface message.\n"
        f"{catalog['instructions']}\n"
        'A child is a component id; children is a list of component ids or a template {"'
        'componentId": id, "path": "/array"}; a binding is {"@path": "/pointer"} into the '
        "dataModel.\n"
        "A later view with the same surfaceId replaces the earlier one. The session shows at "
        f"most {MAX_CURRENT_VIEWS} of your views, and you may present at most "
        f"{MAX_VIEWS_PER_TURN} views between two researcher messages. The researcher may "
        "review the call before the view is shown. A refused view returns its A2UI error "
        "code and the JSON Pointer of the failing field.\n"
        f"Component schemas: {schemas}"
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
