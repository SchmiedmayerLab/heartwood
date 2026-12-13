# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""Heartwood's restricted A2UI profile ``heartwood.view.v1`` for interface views.

A view is one complete A2UI 1.0 ``createSurface`` message whose components come from the
Heartwood catalog ``heartwood.view-catalog.v1``. The models here are the single source of
the catalog document, the profile JSON Schema and the profile rules. A ``ViewRecord`` is
valid only when its message passes every profile rule for its origin, so renderers can
trust a parsed record without repeating any check.

``validate_view`` is the check at write: it adds Heartwood's limits on the raw document,
the message type check and structural A2UI validation with ``a2ui-core``, which the
optional ``a2ui`` extra installs.
"""

from __future__ import annotations

import json
import re
import unicodedata
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from functools import cache
from typing import Annotated, Any, Literal, Self

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    PrivateAttr,
    TypeAdapter,
    ValidationError,
    WithJsonSchema,
    model_validator,
)

__all__ = [
    "A2UI_PROTOCOL_VERSION",
    "CREDENTIAL_PHRASES",
    "MAX_COMPONENTS",
    "MAX_COMPONENT_DEPTH",
    "MAX_DATA_MODEL_BYTES",
    "MAX_DATA_MODEL_DEPTH",
    "MAX_INPUT_LENGTH",
    "MAX_JSON_DEPTH",
    "MAX_RENDERED_COMPONENTS",
    "MAX_ROWS",
    "MAX_STRING_LENGTH",
    "MAX_VIEW_BYTES",
    "REFERENCE_KIND_LABELS",
    "STATUS_LABELS",
    "VIEW_CATALOG_ID",
    "VIEW_PROFILE",
    "CardComponent",
    "CheckBoxComponent",
    "ChildTemplate",
    "ChoiceOption",
    "ChoicePickerComponent",
    "ColumnComponent",
    "CommandRequest",
    "ControlComponent",
    "ControlRefusedError",
    "ControlRequest",
    "CreateSurface",
    "DataBinding",
    "DividerComponent",
    "Fact",
    "FactsComponent",
    "ListComponent",
    "MetricComponent",
    "PlatformChangeRequest",
    "PlatformRequest",
    "ProgressComponent",
    "ReferenceComponent",
    "ReferenceTarget",
    "ResolvedControl",
    "RowComponent",
    "StatusComponent",
    "Tab",
    "TableColumn",
    "TableComponent",
    "TableSort",
    "TabsComponent",
    "TextComponent",
    "TextFieldComponent",
    "TimelineComponent",
    "TimelineItem",
    "ViewComponent",
    "ViewMessage",
    "ViewNode",
    "ViewOrigin",
    "ViewRecord",
    "ViewRefusedError",
    "control_summary",
    "format_number",
    "literal",
    "origin_label",
    "resolve_control",
    "validate_view",
    "view_catalog_document",
    "view_profile_schema",
]

VIEW_PROFILE = "heartwood.view.v1"
VIEW_CATALOG_ID = "heartwood.view-catalog.v1"
A2UI_PROTOCOL_VERSION = "1.0"

MAX_VIEW_BYTES = 64 * 1024
"""UTF-8 size of one recorded view document."""
MAX_JSON_DEPTH = 16
"""Nesting of objects and arrays in the raw document."""
MAX_COMPONENTS = 200
"""Components listed in one view."""
MAX_COMPONENT_DEPTH = 12
"""Nesting of components below ``root``, counting expanded templates."""
MAX_RENDERED_COMPONENTS = 1000
"""Components after every template is expanded."""
MAX_DATA_MODEL_BYTES = 32 * 1024
"""UTF-8 size of the data model as compact JSON."""
MAX_DATA_MODEL_DEPTH = 8
"""Nesting of objects and arrays in the data model."""
MAX_ROWS = 200
"""Items of any data model array, which bounds table rows and template items."""
MAX_STRING_LENGTH = 2000
"""Characters of any string in the message or the data model."""
MAX_INPUT_LENGTH = 256
"""Characters of a value that a control may pass to a request field."""
MAX_NUMBER = 10**15
"""Magnitude of any number, which stays exact in JavaScript and renders in every interface."""

_IDENTIFIER = r"^[A-Za-z0-9_-]{1,64}$"
_NAME = r"^[a-z][a-z0-9-]*(?:\.[a-z][a-z0-9-]*){0,3}$"
_POINTER = r"^/?[A-Za-z0-9_-]{1,64}(?:/[A-Za-z0-9_-]{1,64}){0,15}$"

type Identifier = Annotated[str, Field(pattern=_IDENTIFIER)]
type ComponentId = Annotated[
    str,
    Field(
        pattern=r"^[A-Za-z_][A-Za-z0-9_]{0,63}$",
        description="An ASCII Unicode identifier (UAX #31), as A2UI requires.",
    ),
]
type RequestName = Annotated[str, Field(pattern=_NAME, max_length=128)]
type ViewString = Annotated[str, Field(max_length=MAX_STRING_LENGTH)]
type InputString = Annotated[str, Field(max_length=MAX_INPUT_LENGTH)]
type OptionValue = Annotated[str, Field(min_length=1, max_length=MAX_INPUT_LENGTH)]
_VIEW_NUMBER_SCHEMA = {"type": "number", "minimum": -MAX_NUMBER, "maximum": MAX_NUMBER}
# The bounds on a union need their own JSON Schema; Pydantic would emit "ge" and "le",
# which are not JSON Schema keywords, so validators of the generated schema ignored them.
type ViewNumber = Annotated[
    int | float,
    Field(ge=-MAX_NUMBER, le=MAX_NUMBER),
    WithJsonSchema(_VIEW_NUMBER_SCHEMA),
]


class _ViewModel(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        strict=True,
        allow_inf_nan=False,
        hide_input_in_errors=True,
        serialize_by_alias=True,
        validate_by_alias=True,
        validate_by_name=False,
    )

    @model_validator(mode="before")
    @classmethod
    def _no_null(cls, data: object) -> object:
        if isinstance(data, dict) and any(value is None for value in data.values()):
            raise ValueError("Properties may not be null; omit an optional property instead")
        return data


class DataBinding(_ViewModel):
    """A JSON Pointer into the view's data model; relative inside a template item."""

    path: Annotated[str, Field(pattern=_POINTER)] = Field(alias="@path")


type DynamicString = ViewString | DataBinding
type DynamicNumber = ViewNumber | DataBinding


class ChildTemplate(_ViewModel):
    """Repeat one component for each item of a data model array."""

    component_id: ComponentId = Field(alias="componentId")
    path: Annotated[str, Field(pattern=_POINTER)]


type ChildList = Annotated[list[ComponentId], Field(max_length=MAX_COMPONENTS)] | ChildTemplate


class _Component(_ViewModel):
    identifier: ComponentId = Field(alias="id")


class ColumnComponent(_Component):
    """Children stacked vertically."""

    component: Literal["Column"]
    children: ChildList


class RowComponent(_Component):
    """Children placed side by side where space allows."""

    component: Literal["Row"]
    children: ChildList


class ListComponent(_Component):
    """Children shown as list items."""

    component: Literal["List"]
    children: ChildList


class CardComponent(_Component):
    """One child in a bordered group with an optional title."""

    component: Literal["Card"]
    child: ComponentId
    title: DynamicString | None = None


class Tab(_ViewModel):
    """One titled tab with one child."""

    title: DynamicString
    child: ComponentId


class TabsComponent(_Component):
    """Titled sections, of which the browser and notebook show one at a time."""

    component: Literal["Tabs"]
    tabs: Annotated[list[Tab], Field(min_length=1, max_length=12)]


class DividerComponent(_Component):
    """A separating rule."""

    component: Literal["Divider"]
    axis: Literal["horizontal", "vertical"] = "horizontal"


class TextComponent(_Component):
    """Plain text; links, images and markup never render."""

    component: Literal["Text"]
    text: DynamicString
    variant: Literal["body", "caption"] = "body"


class TextFieldComponent(_Component):
    """A text input that writes only to the view's data model."""

    component: Literal["TextField"]
    label: DynamicString
    value: DataBinding
    placeholder: DynamicString | None = None
    variant: Literal["shortText", "longText", "number"] = "shortText"


class CheckBoxComponent(_Component):
    """A boolean input that writes only to the view's data model."""

    component: Literal["CheckBox"]
    label: DynamicString
    value: DataBinding


class ChoiceOption(_ViewModel):
    """One option of a choice picker."""

    label: DynamicString
    value: OptionValue


class ChoicePickerComponent(_Component):
    """A choice among fixed options that writes only to the view's data model."""

    component: Literal["ChoicePicker"]
    label: DynamicString | None = None
    variant: Literal["mutuallyExclusive", "multipleSelection"] = "mutuallyExclusive"
    options: Annotated[list[ChoiceOption], Field(min_length=1, max_length=50)]
    value: DataBinding

    @model_validator(mode="after")
    def _unique_options(self) -> Self:
        values = [option.value for option in self.options]
        if len(set(values)) != len(values):
            raise ValueError("Choice option values must be unique")
        return self


class Fact(_ViewModel):
    """One label and value pair."""

    label: DynamicString
    value: DynamicString


class FactsComponent(_Component):
    """Label and value pairs."""

    component: Literal["Facts"]
    items: Annotated[list[Fact], Field(min_length=1, max_length=50)]


class TableColumn(_ViewModel):
    """A typed table column that reads one key of each row."""

    key: Identifier
    label: ViewString
    value_type: Literal["text", "number", "boolean"] = Field(default="text", alias="type")


class TableSort(_ViewModel):
    """The initial sort order of a table."""

    column: Identifier
    direction: Literal["ascending", "descending"] = "ascending"


class TableComponent(_Component):
    """Rows of a data model array of objects in typed columns."""

    component: Literal["Table"]
    columns: Annotated[list[TableColumn], Field(min_length=1, max_length=12)]
    rows: DataBinding
    sort: TableSort | None = None

    @model_validator(mode="after")
    def _known_columns(self) -> Self:
        keys = [column.key for column in self.columns]
        if len(set(keys)) != len(keys):
            raise ValueError("Table column keys must be unique")
        if self.sort is not None and self.sort.column not in keys:
            raise ValueError("Table sort must name one of its columns")
        return self


class MetricComponent(_Component):
    """One number with a label, an optional unit and an optional comparison."""

    component: Literal["Metric"]
    label: DynamicString
    value: DynamicNumber
    unit: DynamicString | None = None
    comparison: DynamicString | None = None


class StatusComponent(_Component):
    """A state from a fixed set with a label."""

    component: Literal["Status"]
    state: Literal["success", "warning", "error", "running", "pending", "inactive", "unknown"]
    label: DynamicString


class ProgressComponent(_Component):
    """A value between fixed bounds."""

    component: Literal["Progress"]
    label: DynamicString | None = None
    value: DynamicNumber
    minimum: ViewNumber = Field(default=0, alias="min")
    maximum: ViewNumber = Field(default=1, alias="max")

    @model_validator(mode="after")
    def _ordered_bounds(self) -> Self:
        if not self.minimum < self.maximum:
            raise ValueError("Progress bounds must satisfy min < max")
        return self


class TimelineItem(_ViewModel):
    """One timeline entry."""

    title: DynamicString
    time: DynamicString | None = None
    detail: DynamicString | None = None


class TimelineComponent(_Component):
    """Ordered entries with an optional time."""

    component: Literal["Timeline"]
    items: Annotated[list[TimelineItem], Field(min_length=1, max_length=100)]


class ReferenceTarget(_ViewModel):
    """A Heartwood record that trusted code resolves for the viewer."""

    kind: Literal[
        "project", "session", "file", "artifact", "experiment", "operation", "audit-entry"
    ]
    identifier: DynamicString = Field(alias="id")


class ReferenceComponent(_Component):
    """A link to a Heartwood record; unavailable when the viewer may not see it."""

    component: Literal["Reference"]
    target: ReferenceTarget
    title: DynamicString | None = None


type ControlArgument = InputString | ViewNumber | bool | DataBinding


class _Request(_ViewModel):
    arguments: Annotated[dict[Identifier, ControlArgument], Field(max_length=16)] = Field(
        default_factory=dict
    )
    reason: DataBinding | None = Field(
        default=None, description="Free-text reason input; system views only."
    )


class PlatformRequest(_Request):
    """A platform request that another person decides; opens a review, never dispatches."""

    kind: Literal["platform-request"]
    operation: RequestName


class PlatformChangeRequest(_Request):
    """A direct platform change, reviewed before it applies; system views only."""

    kind: Literal["platform-change"]
    operation: RequestName


class CommandRequest(_Request):
    """A gateway command the projection lists as available; system views only."""

    kind: Literal["command"]
    command: RequestName


type ControlRequest = Annotated[
    PlatformRequest | PlatformChangeRequest | CommandRequest, Field(discriminator="kind")
]


class ControlComponent(_Component):
    """A labelled control that carries one typed request; it has no A2UI action."""

    component: Literal["Control"]
    label: DynamicString
    request: ControlRequest


type ViewComponent = Annotated[
    ColumnComponent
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
    | ControlComponent,
    Field(discriminator="component"),
]

_INPUTS = (TextFieldComponent, CheckBoxComponent, ChoicePickerComponent)


class CreateSurface(_ViewModel):
    """The complete view: components and initial data model."""

    surface_id: Identifier = Field(
        alias="surfaceId",
        description="Names the view within its session; the gateway derives renderer surface IDs.",
    )
    catalog_id: Literal["heartwood.view-catalog.v1"] = Field(alias="catalogId")
    components: Annotated[list[ViewComponent], Field(min_length=1, max_length=MAX_COMPONENTS)]
    data_model: dict[str, JsonValue] = Field(
        default_factory=dict,
        alias="dataModel",
        description="Keys match [A-Za-z0-9_-]{1,64}; never start with @.",
    )


class ViewMessage(_ViewModel):
    """One A2UI 1.0 ``createSurface`` message of the profile ``heartwood.view.v1``."""

    model_config = ConfigDict(title="Heartwood view profile heartwood.view.v1")

    version: Literal["1.0"]
    create_surface: CreateSurface = Field(alias="createSurface")


class ViewOrigin(BaseModel):
    """Who produced a view; recorded by the gateway outside the A2UI message."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, hide_input_in_errors=True)

    kind: Literal["system", "agent", "service"]
    service_id: Identifier | None = Field(
        default=None, description="The platform service's destination ID; services only."
    )

    @model_validator(mode="after")
    def _service_identifier(self) -> Self:
        if (self.kind == "service") != (self.service_id is not None):
            raise ValueError("A service origin, and only a service origin, names its service")
        return self

    @property
    def trusted(self) -> bool:
        """Whether trusted Heartwood code produced the view from projections."""
        return self.kind == "system"


@dataclass(frozen=True, slots=True)
class ViewNode:
    """A component with its display bindings resolved, ready to render.

    Display properties hold data model values in place of bindings. An input's
    ``value`` keeps its binding; ``input_value`` is the current value and
    ``input_path`` the absolute data model path it writes to. ``rows`` are a
    table's resolved rows. ``scope`` is the data model path of the template item
    that relative bindings resolve against, empty outside templates. ``children``
    follow the component's own order; a card's child and each tab's child count too.
    """

    component: ViewComponent
    pointer: str
    scope: str = ""
    children: tuple[ViewNode, ...] = ()
    rows: tuple[Mapping[str, JsonValue], ...] = ()
    input_value: JsonValue = None
    input_path: str | None = None

    def walk(self) -> Iterator[ViewNode]:
        """Yield this node and every descendant in document order."""
        yield self
        for child in self.children:
            yield from child.walk()


class ViewRefusedError(ValueError):
    """A view outside the profile; ``code`` is the A2UI error code, ``path`` a JSON Pointer."""

    def __init__(self, code: str, message: str, path: str | None = None) -> None:
        """Keep the A2UI code and the failing location with a readable reason.

        Characters that are not printable in the message and path, which can come from
        the refused document, are escaped so a refusal is safe to show and log.
        """
        super().__init__(_printable(message))
        self.code = code
        self.path = None if path is None else _printable(path)


def _printable(text: str) -> str:
    return "".join(
        character if character.isprintable() else f"\\u{ord(character):04x}" for character in text
    )


class ViewRecord(BaseModel):
    """A view message with its origin; valid only when the message passes the profile."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, hide_input_in_errors=True)

    schema_version: Literal["heartwood.view.v1"] = "heartwood.view.v1"
    origin: ViewOrigin
    message: ViewMessage
    _root: ViewNode = PrivateAttr()

    @classmethod
    def model_validate_json(
        cls,
        json_data: str | bytes | bytearray,
        *,
        strict: bool | None = None,
        extra: Literal["allow", "ignore", "forbid"] | None = None,
        context: Any = None,  # noqa: ANN401 - matches Pydantic's validation context
        by_alias: bool | None = None,
        by_name: bool | None = None,
    ) -> Self:
        """Decode and validate a raw record, checking numbers before rounding."""
        try:
            text = json_data.decode() if isinstance(json_data, bytes | bytearray) else json_data
            parsed = json.loads(text, object_pairs_hook=_unique_keys, parse_float=_parse_view_float)
            _compact_json(parsed)
        except ViewRefusedError as error:
            raise ValidationError.from_exception_data(
                cls.__name__,
                [{"type": "value_error", "input": None, "ctx": {"error": error}}],
                input_type="json",
                hide_input=True,
            ) from None
        except (ValueError, TypeError, RecursionError) as error:
            raise ValidationError.from_exception_data(
                cls.__name__,
                [{"type": "json_invalid", "input": None, "ctx": {"error": str(error)}}],
                input_type="json",
                hide_input=True,
            ) from None
        return cls.model_validate(
            parsed,
            strict=strict,
            extra=extra,
            context=context,
            by_alias=by_alias,
            by_name=by_name,
        )

    @model_validator(mode="after")
    def _profile(self) -> Self:
        self._root = _check_profile(self.message, self.origin)
        return self

    @property
    def root(self) -> ViewNode:
        """The resolved component tree from ``root``."""
        return self._root


def literal[T](value: T | DataBinding) -> T:
    """Return a resolved display value; bindings never remain in a resolved node."""
    if isinstance(value, DataBinding):
        raise TypeError("Display binding was not resolved")
    return value


STATUS_LABELS = {
    "success": "OK",
    "warning": "Warning",
    "error": "Error",
    "running": "Running",
    "pending": "Pending",
    "inactive": "Inactive",
    "unknown": "Unknown",
}
"""The state word every interface shows for a ``Status`` state."""

REFERENCE_KIND_LABELS = {
    "project": "Project",
    "session": "Session",
    "file": "File",
    "artifact": "Artifact",
    "experiment": "Experiment record",
    "operation": "Operation",
    "audit-entry": "Audit entry",
}
"""The label every interface shows for a ``Reference`` target kind."""


def origin_label(origin: ViewOrigin) -> str | None:
    """Name the origin of an agent or service view; system views carry no mark."""
    if origin.kind == "agent":
        return "Agent view: composed by the agent, not verified by Heartwood"
    if origin.kind == "service":
        return f"Service view from {origin.service_id}: not verified by Heartwood"
    return None


def format_number(value: float) -> str:
    """Write a view number as every interface shows it, from its value alone.

    JSON does not keep ``12.0`` apart from ``12``, so an integral value is written without a
    fraction, and every other value in positional notation from its shortest round-trip
    form, such as ``0.0000001`` for ``1e-07``.
    """
    if float(value).is_integer():
        return str(int(value))
    return format(Decimal(repr(float(value))), "f")


def control_summary(request: ControlRequest) -> str:
    """Say what pressing a control does, in the words every interface uses."""
    if isinstance(request, PlatformRequest):
        return f"Opens a review of platform request {request.operation}"
    if isinstance(request, PlatformChangeRequest):
        return f"Opens a review of platform change {request.operation}"
    return f"Runs command {request.command}"


# Profile rules ------------------------------------------------------------------------------

_BOUNDARY = r"(?<![a-z0-9])"
_TAG = r"[a-z][a-z0-9:-]*"
# Elements that act on bare-word attributes or change how later text is parsed.
_ELEMENTS = (
    "script|style|textarea|title|plaintext|xmp|noscript|iframe|frame|object|embed|form|"
    "input|button|select|option|meta|link|base|svg|math|img|video|audio|source|body|html|"
    "head|template|marquee|details|dialog|h[1-6]|table|div|span|font|br|hr|noembed|noframes"
)
_URL_PATTERNS = re.compile(
    "|".join(
        (
            # A scheme, matched from the start of a run of scheme characters to stay linear.
            r"(?<![a-z0-9+.-])[a-z0-9+.-]+://",
            _BOUNDARY + r"(?:javascript|vbscript|blob|magnet|urn|sms):\S",
            _BOUNDARY + r"mailto:[^\s@]+@",
            _BOUNDARY + r"data:[a-z0-9.+-]+/",
            _BOUNDARY + r"file:/",
            _BOUNDARY + r"tel:[+0-9]",
            _BOUNDARY + r"www\.[a-z0-9-]",
            _BOUNDARY + r"//[a-z0-9-]+\.[a-z0-9]",
            # An email address, matched only from the start of a run of address characters,
            # which keeps the search linear.
            r"(?<![a-z0-9.!#$%&'*+/=?^_`{|}~-])"
            + r"[a-z0-9.!#$%&'*+/=?^_`{|}~-]+@[a-z0-9](?:[a-z0-9_-]*[a-z0-9])?"
            + r"(?:\.[a-z0-9](?:[a-z0-9_-]*[a-z0-9])?)+",
            # HTML. A browser opens a tag at the first "<" and a letter after the start of
            # the string or after the previous ">", and the tag runs to the next ">", with
            # "<" allowed inside it. Refused: a tag without attributes or with "/" after its
            # name, a tag with any "=" followed by a value, a known element with any
            # attributes, a closing tag, comments, declarations, processing instructions,
            # CDATA, bogus comments and autolinks. A "<" followed by prose words without "=", as in
            # "x<y and y>z", is not refused; "n<m, alpha=0.05, d>0.5" is.
            rf"<{_TAG}\s*>",
            rf"<{_TAG}/[^>]*>",
            # Anchored at the tag a browser opens, and the first "=" decides, which keeps the
            # search linear.
            r"(?:^|>)(?:[^<>]|<(?![a-z]))*<[a-z][^>=]*=\s*[^\s>][^>]*>",
            rf"(?:^|>)(?:[^<>]|<(?![a-z]))*<(?:{_ELEMENTS})\s[^>]*>",
            r"</[a-z][^>]*>",
            # Comments, declarations, CDATA and the bogus comments that "<!", "<?" and "</"
            # before anything but a letter or ">" open.
            r"<[!?]",
            r"</[^a-z>]",
            r"<[a-z][a-z0-9+.-]{1,31}:[^\s<>]*>",
            # Markdown inline and reference links and images, and link definitions.
            r"\]\(",
            r"(?m:^ {0,3}\[[^\]\n]+\]:)",
        )
    ),
    re.IGNORECASE,
)

CREDENTIAL_PHRASES = (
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
)
"""Phrases that agent and service views may not contain, as whole words with plurals.

Words of a phrase may be joined by spaces, tabs, underscores and dashes, by one "." or
"/", or, except in "pin code", by nothing. A letter may not follow the phrase.
"""

# Words of a phrase join with one "." or "/" and no space beside it, or with a run of
# spaces, tabs, "_" and dashes; never across a newline or sentence punctuation.
_DASHES = "\u2010-\u2015-"
_SEPARATOR = rf"(?:[./]|[ \t_{_DASHES}]*)"
_SEPARATOR_REQUIRED = rf"(?:[./]|[ \t_{_DASHES}]+)"
_CREDENTIAL_PATTERN = re.compile(
    _BOUNDARY
    + "(?:"
    + "|".join(
        # "pincode" is a postal code, so that phrase needs a separator.
        (_SEPARATOR_REQUIRED if phrase == "pin code" else _SEPARATOR).join(
            map(re.escape, phrase.split())
        )
        for phrase in CREDENTIAL_PHRASES
    )
    + r")(?:e?s)?(?![a-z])",
    re.IGNORECASE,
)

_FILLERS = frozenset("\u115f\u1160\u3164\uffa0")
_IDENTIFIER_PATTERN = re.compile(_IDENTIFIER)


def _refuse(message: str, path: str | None, code: str = "VALIDATION_FAILED") -> ViewRefusedError:
    return ViewRefusedError(code, message, path)


def _pointer(*parts: object) -> str:
    return "".join(f"/{part}" for part in parts)


def _check_untrusted_string(value: str, path: str) -> None:
    # Compatibility forms, accents, invisible format characters, combining marks and
    # fillers must not hide a match.
    value = "".join(
        character
        for character in unicodedata.normalize("NFKD", value)
        if unicodedata.category(character) not in {"Cf", "Mn", "Me"} and character not in _FILLERS
    )
    if _URL_PATTERNS.search(value):
        raise _refuse("Agent and service views may not contain URLs, links or markup", path)
    if _CREDENTIAL_PATTERN.search(value):
        raise _refuse("Agent and service views may not ask for credentials", path)


def _check_data_model(value: JsonValue, path: str, depth: int, *, untrusted: bool) -> None:
    if isinstance(value, dict):
        if depth >= MAX_DATA_MODEL_DEPTH:
            raise _refuse("Data model nests too deeply", path)
        for key, item in value.items():
            if key.startswith("@"):
                raise _refuse("Data model keys may not start with @", f"{path}/{key}")
            if not _IDENTIFIER_PATTERN.fullmatch(key):
                raise _refuse("Data model keys must match [A-Za-z0-9_-]{1,64}", f"{path}/{key}")
            _check_data_model(item, f"{path}/{key}", depth + 1, untrusted=untrusted)
    elif isinstance(value, list):
        if depth >= MAX_DATA_MODEL_DEPTH:
            raise _refuse("Data model nests too deeply", path)
        if len(value) > MAX_ROWS:
            raise _refuse(f"Data model arrays hold at most {MAX_ROWS} items", path)
        for index, item in enumerate(value):
            _check_data_model(item, f"{path}/{index}", depth + 1, untrusted=untrusted)
    elif isinstance(value, str):
        if len(value) > MAX_STRING_LENGTH:
            raise _refuse("Data model string is too long", path)
        if untrusted:
            _check_untrusted_string(value, path)
    elif (
        isinstance(value, int | float)
        and not isinstance(value, bool)
        and not -MAX_NUMBER <= value <= MAX_NUMBER
    ):
        raise _refuse(f"Data model numbers must be finite and at most {MAX_NUMBER}", path)


def _strings(value: object, path: str) -> Iterator[tuple[str, str]]:
    if isinstance(value, str):
        yield path, value
    elif isinstance(value, dict):
        for key, item in value.items():
            yield path, str(key)
            yield from _strings(item, f"{path}/{key}")
    elif isinstance(value, list | tuple):
        for index, item in enumerate(value):
            yield from _strings(item, f"{path}/{index}")


def _component_refs(component: ViewComponent) -> tuple[str, ...]:
    if isinstance(component, ColumnComponent | RowComponent | ListComponent):
        children = component.children
        return (children.component_id,) if isinstance(children, ChildTemplate) else tuple(children)
    if isinstance(component, CardComponent):
        return (component.child,)
    if isinstance(component, TabsComponent):
        return tuple(tab.child for tab in component.tabs)
    return ()


def _check_integrity(components: Sequence[ViewComponent]) -> dict[str, int]:
    indexes: dict[str, int] = {}
    for index, component in enumerate(components):
        if component.identifier in indexes:
            raise _refuse(
                f"Duplicate component ID {component.identifier!r}",
                _pointer("createSurface", "components", index, "id"),
                "INTEGRITY_ERROR",
            )
        indexes[component.identifier] = index
    if "root" not in indexes:
        raise _refuse("Missing root component", None, "INTEGRITY_ERROR")
    reachable = {"root"}
    pending = ["root"]
    while pending:
        identifier = pending.pop()
        index = indexes[identifier]
        for reference in _component_refs(components[index]):
            if reference not in indexes:
                raise _refuse(
                    f"Component {identifier!r} references unknown component {reference!r}",
                    _pointer("createSurface", "components", index),
                    "INTEGRITY_ERROR",
                )
            if reference not in reachable:
                reachable.add(reference)
                pending.append(reference)
    for index, component in enumerate(components):
        if component.identifier not in reachable:
            raise _refuse(
                f"Component {component.identifier!r} is not reachable from root",
                _pointer("createSurface", "components", index),
                "INTEGRITY_ERROR",
            )
    return indexes


_MISSING = object()
_INDEX = re.compile(r"0|[1-9][0-9]*")


def _absolute(path: str, scope: str) -> str:
    return path if path.startswith("/") else f"{scope}/{path}"


def _lookup(data: Mapping[str, JsonValue], path: str) -> object:
    current: object = data
    for part in path.strip("/").split("/"):
        if isinstance(current, dict):
            current = current.get(part, _MISSING)
        elif isinstance(current, list) and _INDEX.fullmatch(part) and int(part) < len(current):
            current = current[int(part)]
        else:
            return _MISSING
        if current is _MISSING:
            return _MISSING
    return current


@dataclass(slots=True)
class _Resolver:
    message: ViewMessage
    indexes: dict[str, int]
    input_paths: dict[str, ViewComponent]
    rendered: int = 0

    @property
    def data(self) -> dict[str, JsonValue]:
        return self.message.create_surface.data_model

    def node(self, identifier: str, scope: str, depth: int) -> ViewNode:
        index = self.indexes[identifier]
        pointer = _pointer("createSurface", "components", index)
        if depth > MAX_COMPONENT_DEPTH:
            raise _refuse("Components nest too deeply or form a cycle", pointer)
        self.rendered += 1
        if self.rendered > MAX_RENDERED_COMPONENTS:
            raise _refuse("View expands to too many components", pointer)
        component = self.message.create_surface.components[index]
        resolved = self._resolve_display(component, scope, pointer)
        children = tuple(self._children(component, scope, depth, pointer))
        if isinstance(component, TableComponent):
            rows = self._rows(component, scope, pointer)
            self.rendered += len(rows)
            if self.rendered > MAX_RENDERED_COMPONENTS:
                raise _refuse("View expands to too many components and table rows", pointer)
            return ViewNode(resolved, pointer, scope, children, rows=rows)
        if isinstance(component, _INPUTS):
            path = _absolute(component.value.path, scope)
            value = self._input_value(component, path, pointer)
            if any(
                other == path or other.startswith(f"{path}/") or path.startswith(f"{other}/")
                for other in self.input_paths
            ):
                raise _refuse(f"Another input already writes to or within {path}", pointer)
            self.input_paths[path] = component
            return ViewNode(resolved, pointer, scope, children, input_value=value, input_path=path)
        return ViewNode(resolved, pointer, scope, children)

    def _children(
        self, component: ViewComponent, scope: str, depth: int, pointer: str
    ) -> Iterator[ViewNode]:
        children = getattr(component, "children", None)
        if isinstance(children, ChildTemplate):
            path = _absolute(children.path, scope)
            items = _lookup(self.data, path)
            if not isinstance(items, list):
                raise _refuse("Template path must name a data model array", pointer)
            for item in range(len(items)):
                yield self.node(children.component_id, f"{path}/{item}", depth + 1)
            return
        for reference in _component_refs(component):
            yield self.node(reference, scope, depth + 1)

    def _resolve_display(self, component: ViewComponent, scope: str, pointer: str) -> ViewComponent:
        document = component.model_dump(mode="json", exclude_none=True)
        keep = {"value"} if isinstance(component, _INPUTS) else set()
        if isinstance(component, TableComponent):
            keep.add("rows")
        if isinstance(component, ControlComponent):
            keep.add("request")

        def substitute(value: object) -> object:
            if isinstance(value, dict):
                if set(value) == {"@path"}:
                    found = _lookup(self.data, _absolute(str(value["@path"]), scope))
                    if found is _MISSING:
                        raise _refuse(f"Binding {value['@path']} has no data model value", pointer)
                    return found
                return {key: substitute(item) for key, item in value.items()}
            if isinstance(value, list):
                return [substitute(item) for item in value]
            return value

        resolved = {
            key: value if key in keep else substitute(value) for key, value in document.items()
        }
        try:
            return type(component).model_validate(resolved, strict=True)
        except ValidationError as error:
            location = _validation_pointer(resolved, tuple(error.errors()[0]["loc"]))
            raise _refuse(
                f"Bound value does not fit {location or 'the component'}", pointer + location
            ) from None

    def _rows(
        self, table: TableComponent, scope: str, pointer: str
    ) -> tuple[Mapping[str, JsonValue], ...]:
        rows = _lookup(self.data, _absolute(table.rows.path, scope))
        if not isinstance(rows, list):
            raise _refuse("Table rows must name a data model array", pointer)
        types = {column.key: column.value_type for column in table.columns}
        for row in rows:
            if not isinstance(row, dict) or not set(row) <= set(types):
                raise _refuse(
                    "Table rows must be objects with only the table's column keys", pointer
                )
            for key, item in row.items():
                if item is not None and not _has_type(item, types[key]):
                    raise _refuse(f"Table cell {key} does not match its column type", pointer)
        return tuple(rows)

    def _input_value(self, component: ViewComponent, path: str, pointer: str) -> JsonValue:
        value = _lookup(self.data, path)
        if value is _MISSING:
            return None
        if isinstance(component, TextFieldComponent):
            valid = isinstance(value, str) and len(value) <= MAX_STRING_LENGTH
        elif isinstance(component, CheckBoxComponent):
            valid = isinstance(value, bool)
        else:
            assert isinstance(component, ChoicePickerComponent)
            allowed = {option.value for option in component.options}
            valid = (
                isinstance(value, list)
                and all(isinstance(item, str) and item in allowed for item in value)
                and (component.variant == "multipleSelection" or len(value) <= 1)
            )
        if not valid:
            raise _refuse("Input's current value does not match the input", pointer)
        return value  # type: ignore[return-value]


def _has_type(value: object, value_type: str) -> bool:
    if value_type == "number":
        return isinstance(value, int | float) and not isinstance(value, bool)
    if value_type == "boolean":
        return isinstance(value, bool)
    return isinstance(value, str)


def _check_progress(node: ViewNode) -> None:
    component = node.component
    if isinstance(component, ProgressComponent):
        value = literal(component.value)
        if not component.minimum <= value <= component.maximum:
            raise _refuse("Progress value lies outside its bounds", node.pointer)


def _check_controls(
    root: ViewNode,
    data: Mapping[str, JsonValue],
    inputs: Mapping[str, ViewComponent],
    *,
    untrusted: bool,
) -> None:
    for node in root.walk():
        component = node.component
        if not isinstance(component, ControlComponent):
            continue
        request = component.request
        if untrusted and not isinstance(request, PlatformRequest):
            raise _refuse(
                "Controls in agent and service views may only open a platform request review",
                node.pointer,
            )
        if request.reason is not None:
            if untrusted:
                raise _refuse(
                    "Controls in agent and service views may not bind a free-text reason",
                    node.pointer,
                )
            target = inputs.get(_absolute(request.reason.path, node.scope))
            if not isinstance(target, TextFieldComponent):
                raise _refuse("A control's reason must bind a text field", node.pointer)
        for name, argument in request.arguments.items():
            if not isinstance(argument, DataBinding):
                continue
            path = _absolute(argument.path, node.scope)
            target = inputs.get(path)
            if target is None:
                value = _lookup(data, path)
                bounded = isinstance(value, bool | int | float) or (
                    isinstance(value, str) and len(value) <= MAX_INPUT_LENGTH
                )
                if not bounded:
                    raise _refuse(
                        f"Request field {name} must bind an input or a short data model value",
                        node.pointer,
                    )
            elif isinstance(target, TextFieldComponent):
                if target.variant == "longText":
                    raise _refuse(
                        f"Request field {name} may not bind a free-text input", node.pointer
                    )
                current = _lookup(data, path)
                if isinstance(current, str) and len(current) > MAX_INPUT_LENGTH:
                    raise _refuse(
                        f"Request field {name} binds a value longer than {MAX_INPUT_LENGTH}",
                        node.pointer,
                    )


def _check_profile(message: ViewMessage, origin: ViewOrigin) -> ViewNode:
    """Apply every profile rule that the models cannot express; return the resolved tree."""
    surface = message.create_surface
    untrusted = not origin.trusted
    data_pointer = _pointer("createSurface", "dataModel")
    _check_data_model(surface.data_model, data_pointer, 0, untrusted=untrusted)
    try:
        data_bytes = len(_compact_json(surface.data_model))
    except UnicodeEncodeError:
        raise _refuse("Data model strings must be valid Unicode", data_pointer) from None
    if data_bytes > MAX_DATA_MODEL_BYTES:
        raise _refuse(f"Data model exceeds {MAX_DATA_MODEL_BYTES} bytes", data_pointer)
    indexes = _check_integrity(surface.components)
    resolver = _Resolver(message, indexes, {})
    root = resolver.node("root", "", 0)
    for node in root.walk():
        _check_progress(node)
    _check_controls(root, surface.data_model, resolver.input_paths, untrusted=untrusted)
    if untrusted:
        components = [
            component.model_dump(mode="json", exclude_none=True) for component in surface.components
        ]
        for path, value in _strings(components, _pointer("createSurface", "components")):
            _check_untrusted_string(value, path)
        _check_untrusted_string(surface.surface_id, _pointer("createSurface", "surfaceId"))
    return root


# Control presses ----------------------------------------------------------------------------

_DECIMAL = re.compile(r"-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?")


class ControlRefusedError(ValueError):
    """A press that names no control of the view or submits values the control cannot take."""


@dataclass(frozen=True, slots=True)
class ResolvedControl:
    """The request a pressed control sends, with every argument resolved to its value."""

    control: ControlComponent
    request: ControlRequest
    arguments: Mapping[str, JsonValue]


def resolve_control(
    record: ViewRecord, control_id: str, scope: str, values: Mapping[str, JsonValue]
) -> ResolvedControl:
    """Resolve a press of the control ``control_id`` in the template item ``scope``.

    ``values`` maps the data model path of each input the control binds to the value a
    person entered, in the form the input writes to the data model; an input without an
    entry keeps its recorded value. A literal argument passes as written, a binding to an
    input passes the input's typed value, and a binding to any other data model value
    passes that value. Raise ``ControlRefusedError`` for anything else.
    """
    nodes = [
        node
        for node in record.root.walk()
        if isinstance(node.component, ControlComponent)
        and node.component.identifier == control_id
        and node.scope == scope
    ]
    if len(nodes) != 1:
        raise ControlRefusedError("The view has no such control")
    node = nodes[0]
    assert isinstance(node.component, ControlComponent)
    request = node.component.request
    inputs = {item.input_path: item for item in record.root.walk() if item.input_path is not None}
    bound = {
        name: _absolute(argument.path, scope)
        for name, argument in request.arguments.items()
        if isinstance(argument, DataBinding)
    }
    for path in values:
        if path not in inputs or path not in bound.values():
            raise ControlRefusedError(f"The control binds no input at {_printable(path)}")
    data = record.message.create_surface.data_model
    arguments: dict[str, JsonValue] = {}
    for name, argument in request.arguments.items():
        if not isinstance(argument, DataBinding):
            arguments[name] = argument
            continue
        path = bound[name]
        target = inputs.get(path)
        if target is None:
            # The profile bounds a data model value that a control binds.
            arguments[name] = _lookup(data, path)  # type: ignore[assignment]
            continue
        value = values.get(path, target.input_value)
        arguments[name] = _input_argument(target.component, name, value)
    return ResolvedControl(control=node.component, request=request, arguments=arguments)


def _input_argument(component: ViewComponent, name: str, value: JsonValue) -> JsonValue:
    """Type an input's value for the request field ``name``, or refuse it."""
    if isinstance(component, CheckBoxComponent):
        if value is None:
            return False
        if not isinstance(value, bool):
            raise ControlRefusedError(f"Request field {name} takes true or false")
        return value
    if isinstance(component, ChoicePickerComponent):
        allowed = {option.value for option in component.options}
        chosen = [] if value is None else value
        if not isinstance(chosen, list) or not all(
            isinstance(item, str) and item in allowed for item in chosen
        ):
            raise ControlRefusedError(f"Request field {name} takes options of its choice")
        if len(set(chosen)) != len(chosen):
            raise ControlRefusedError(f"Request field {name} names an option twice")
        if component.variant == "multipleSelection":
            return list(chosen)
        if len(chosen) != 1:
            raise ControlRefusedError(f"Choose one option for request field {name}")
        return chosen[0]
    assert isinstance(component, TextFieldComponent)
    if not isinstance(value, str):
        raise ControlRefusedError(f"Request field {name} has no text")
    if len(value) > MAX_INPUT_LENGTH:
        raise ControlRefusedError(
            f"Request field {name} takes at most {MAX_INPUT_LENGTH} characters"
        )
    if component.variant != "number":
        return value
    text = value.strip()
    if _DECIMAL.fullmatch(text) is None:
        raise ControlRefusedError(f"Request field {name} takes a decimal number")
    number = float(text) if "." in text else int(text)
    if abs(number) > MAX_NUMBER:
        raise ControlRefusedError(f"Request field {name} exceeds {MAX_NUMBER} in magnitude")
    return number


# Validation at write ------------------------------------------------------------------------


def _compact_json(value: object) -> bytes:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()


def _json_depth(text: str) -> int:
    depth = deepest = 0
    in_string = escaped = False
    for character in text:
        if in_string:
            if escaped:
                escaped = False
            elif character == "\\":
                escaped = True
            elif character == '"':
                in_string = False
        elif character == '"':
            in_string = True
        elif character in "[{":
            depth += 1
            deepest = max(deepest, depth)
        elif character in "]}":
            depth -= 1
    return deepest


def _unique_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    keys = [key for key, _ in pairs]
    if len(set(keys)) != len(keys):
        raise ValueError("duplicate object key")
    return dict(pairs)


def _refuse_constant(name: str) -> None:
    raise ValueError(f"non-finite number {name}")


def _parse_view_float(token: str) -> float:
    try:
        exact = Decimal(token)
    except InvalidOperation:
        # Even an exponent outside Decimal's range leaves a zero significand unchanged.
        significand = token.lower().partition("e")[0]
        if not significand.strip("-0."):
            return float(token)
        raise _refuse("View number is outside the supported range", None) from None
    if exact.copy_abs() > MAX_NUMBER:
        raise _refuse(f"View numbers must be finite and at most {MAX_NUMBER} in magnitude", None)
    value = float(token)
    if value == 0 and not exact.is_zero():
        raise _refuse("View number is too small in magnitude to represent", None)
    return value


def _parse(document: str | bytes) -> dict[str, Any]:
    try:
        raw = document.encode() if isinstance(document, str) else document
    except UnicodeEncodeError:
        raise _refuse("View is not valid Unicode", None) from None
    if len(raw) > MAX_VIEW_BYTES:
        raise _refuse(f"View exceeds {MAX_VIEW_BYTES} bytes", None)
    try:
        text = raw.decode()
    except UnicodeDecodeError:
        raise _refuse("View is not UTF-8 text", None) from None
    if _json_depth(text) > MAX_JSON_DEPTH:
        raise _refuse(f"View nests deeper than {MAX_JSON_DEPTH} levels", None)
    try:
        parsed = json.loads(
            text,
            object_pairs_hook=_unique_keys,
            parse_constant=_refuse_constant,
            parse_float=_parse_view_float,
        )
    except ViewRefusedError:
        raise
    except ValueError as error:
        raise _refuse(f"View is not strict JSON: {error}", None) from None
    try:
        _compact_json(parsed)
    except UnicodeEncodeError:
        raise _refuse("View strings must be valid Unicode", None) from None
    except ValueError:
        raise _refuse("View numbers must be finite", None) from None
    if not isinstance(parsed, dict):
        raise _refuse("A view is one createSurface message object", None)
    other = sorted(set(parsed) - {"version", "createSurface"})
    if "createSurface" not in parsed or other:
        name = other[0] if other else "createSurface"
        raise _refuse("A view is exactly one createSurface message", _pointer(name))
    return parsed


def _validation_pointer(document: object, location: tuple[int | str, ...]) -> str:
    """Map a Pydantic error location to a JSON Pointer, skipping union and tag labels."""
    parts: list[str] = []
    current = document
    for part in location:
        found = (isinstance(current, dict) and part in current) or (
            isinstance(current, list) and isinstance(part, int) and part < len(current)
        )
        if not found:
            continue
        current = current[part]  # type: ignore[index]
        parts.append(str(part))
    return _pointer(*parts)


@cache
def _a2ui_catalog() -> Any:  # noqa: ANN401 - a2ui-core is optional, so its type stays local
    from a2ui.core.catalog import Catalog

    return Catalog.from_json(view_catalog_document())


def _check_a2ui_core(message: dict[str, Any]) -> None:
    try:
        from a2ui.core import A2uiError
        from a2ui.core.processing import MessageProcessor, MessageProcessorOptions
        from a2ui.core.validation import STRICT_VALIDATION
    except ImportError:
        raise RuntimeError("View validation requires the a2ui extra of heartwood-schemas") from None
    processor = MessageProcessor(
        [_a2ui_catalog()], options=MessageProcessorOptions(validation_config=STRICT_VALIDATION)
    )
    try:
        processor.process_messages([message])
    except A2uiError as error:
        # a2ui-core reports component and data model paths relative to createSurface.
        path = error.path if isinstance(error.path, str) else ""
        pointer = (
            f"/createSurface{path}" if path.startswith(("/components/", "/dataModel")) else None
        )
        raise _refuse(str(error)[:500], pointer, error.code or "VALIDATION_FAILED") from None
    except Exception:  # Any other a2ui-core failure is a refusal, never a pass.
        raise _refuse("A2UI validation failed on this document", None) from None


def validate_view(document: str | bytes, origin: ViewOrigin) -> ViewRecord:
    """Validate a view at write and return its record; raise ``ViewRefusedError`` otherwise.

    The order is fixed: limits on the raw document, the message type, structural A2UI
    validation with ``a2ui-core`` in a new processor, then the profile rules. A document
    passes only when every step passes.
    """
    parsed = _parse(document)
    _check_a2ui_core(parsed)
    try:
        message = ViewMessage.model_validate(parsed)
    except ValidationError as error:
        first = error.errors()[0]
        raise _refuse(
            f"View is outside the profile: {first['msg']}",
            _validation_pointer(parsed, tuple(first["loc"])),
        ) from None
    root = _check_profile(message, origin)
    record = ViewRecord.model_construct(origin=origin, message=message)
    record._root = root
    return record


# Generated documents ------------------------------------------------------------------------

_CATALOG_INSTRUCTIONS = """\
Compose one complete createSurface message with version "1.0", catalogId \
"heartwood.view-catalog.v1", every component and the data model. The component with id \
"root" is the top of the view.
Use only the components of this catalog. There are no functions, actions, images, styles or \
accessibility attributes, and no keys that start with @ other than @path bindings.
Text is plain: do not write URLs, email addresses, Markdown links or images, or HTML. Point \
to Heartwood records with Reference components instead.
Never ask for passwords, tokens, keys or other credentials.
Put rows of a Table and the items of a repeated child in data model arrays and bind them \
with {"@path": "/name"}; inside a template, relative paths name fields of the item.
A Control opens a review of a platform request; it never runs anything by itself."""


def _without_null(schema: Any) -> Any:  # noqa: ANN401 - JSON Schema fragment
    """Drop the null branch and default of optional properties, which messages omit."""
    if isinstance(schema, list):
        return [_without_null(item) for item in schema]
    if not isinstance(schema, dict):
        return schema
    branches = schema.get("anyOf")
    if isinstance(branches, list) and {"type": "null"} in branches:
        rest = [branch for branch in branches if branch != {"type": "null"}]
        schema = {key: value for key, value in schema.items() if key not in {"anyOf", "default"}}
        schema.update(rest[0] if len(rest) == 1 else {"anyOf": rest})
    return {key: _without_null(value) for key, value in schema.items()}


def _data_model_definitions() -> dict[str, Any]:
    """Describe the recursive data model in both exported documents."""
    value = {"$ref": "#/$defs/ViewDataValue"}
    return {
        "ViewDataModel": {
            "type": "object",
            # Match fullmatch even in validators where $ can precede a final newline.
            "propertyNames": {"pattern": _IDENTIFIER + r"(?![\s\S])"},
            "additionalProperties": value,
        },
        "ViewDataValue": {
            "anyOf": [
                {"$ref": "#/$defs/ViewDataModel"},
                {"type": "array", "items": value, "maxItems": MAX_ROWS},
                {"type": "string", "maxLength": MAX_STRING_LENGTH},
                dict(_VIEW_NUMBER_SCHEMA),
                {"type": "boolean"},
                {"type": "null"},
            ]
        },
    }


def view_profile_schema() -> dict[str, Any]:
    """Return the JSON Schema of a profile message."""
    schema: dict[str, Any] = _without_null(ViewMessage.model_json_schema(mode="validation"))
    definitions = schema["$defs"]
    definitions["CreateSurface"]["properties"]["dataModel"].pop("additionalProperties")
    definitions["CreateSurface"]["properties"]["dataModel"]["$ref"] = "#/$defs/ViewDataModel"
    del definitions["JsonValue"]
    definitions.update(_data_model_definitions())
    schema["$schema"] = "https://json-schema.org/draft/2020-12/schema"
    schema["description"] = (
        "One A2UI 1.0 createSurface message of Heartwood's profile heartwood.view.v1. "
        "This schema covers structure; the profile also limits sizes, resolves bindings, "
        "and refuses URLs, markup and credential phrases in agent and service views."
    )
    return schema


def _catalog_property(name: str, schema: Any) -> Any:  # noqa: ANN401 - JSON Schema fragment
    if name == "children":
        return {"$ref": "common_types.json#/$defs/ChildList"}
    if name == "child":
        return {"$ref": "common_types.json#/$defs/Child"}
    return _catalog_refs(schema)


def _catalog_refs(schema: Any, *, names: bool = False) -> Any:  # noqa: ANN401 - JSON Schema
    """Point bindings at A2UI's ``DataBinding`` and drop generated titles, not property names."""
    if isinstance(schema, list):
        return [_catalog_refs(item) for item in schema]
    if not isinstance(schema, dict):
        return schema
    if schema.get("$ref") == "#/$defs/DataBinding":
        return {"$ref": "common_types.json#/$defs/DataBinding"}
    return {
        key: _catalog_refs(value, names=not names and key == "properties")
        for key, value in schema.items()
        if names or key != "title"
    }


def view_catalog_document() -> dict[str, Any]:
    """Return the catalog ``heartwood.view-catalog.v1`` in A2UI 1.0 catalog format.

    Component schemas are closed. Children use A2UI's ``Child`` and ``ChildList`` types and
    bindings its ``DataBinding``, so A2UI validators find references; the catalog declares
    no functions.
    """
    generated = _without_null(TypeAdapter(ViewComponent).json_schema(mode="validation"))
    definitions: dict[str, Any] = generated["$defs"]
    components: dict[str, Any] = {}
    leaves: dict[str, Any] = {}
    for name, schema in definitions.items():
        component = schema.get("properties", {}).get("component", {}).get("const")
        if component is None:
            if name not in {"DataBinding", "ChildTemplate", "ChildList"}:
                leaves[name] = _catalog_refs(schema)
            continue
        entry = _catalog_refs({key: value for key, value in schema.items() if key != "properties"})
        entry["properties"] = {
            key: _catalog_property(key, value) for key, value in schema["properties"].items()
        }
        components[component] = entry
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "catalogId": VIEW_CATALOG_ID,
        "protocolVersion": A2UI_PROTOCOL_VERSION,
        "title": "Heartwood view catalog",
        "description": "Components of Heartwood's restricted A2UI profile heartwood.view.v1.",
        "instructions": _CATALOG_INSTRUCTIONS,
        "components": components,
        "functions": {},
        "$defs": {
            "anyComponent": {
                "oneOf": [{"$ref": f"#/components/{name}"} for name in components],
                "discriminator": {"propertyName": "component"},
            },
            "anyFunction": {"not": {}},
            **leaves,
            **_data_model_definitions(),
        },
    }
