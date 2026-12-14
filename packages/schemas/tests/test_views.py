# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""The view profile accepts its fixtures, refuses everything outside it, and stays A2UI 1.0."""

from __future__ import annotations

import copy
import hashlib
import json
import random
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

import pytest
from a2ui.core import A2uiError
from a2ui.core.processing import MessageProcessor, MessageProcessorOptions
from a2ui.core.validation import STRICT_VALIDATION
from jsonschema import Draft202012Validator
from pydantic import ValidationError
from referencing import Registry, Resource

from heartwood.schemas import platform_schema_documents, views
from heartwood.schemas.views import (
    VIEW_CATALOG_ID,
    ReferenceComponent,
    ViewMessage,
    ViewOrigin,
    ViewRecord,
    ViewRefusedError,
    format_number,
    validate_view,
    view_catalog_document,
    view_profile_schema,
)

_FIXTURES = Path(__file__).parents[3] / "fixtures" / "synthetic" / "views"
_A2UI = Path(__file__).parent / "fixtures" / "a2ui-v1.0"
_A2UI_BASE = "https://a2ui.org/specification/v1_0/"
_A2UI_SHA256 = {
    "agent_to_renderer.json": "2f575f783fdda0e4d175fe5d331661655e4a4901613262322792dae7e823761d",
    "catalog_definition.json": "836a48b2deb7ae76c3b68cb4e79c2faa24cba36d4d5396474894796797364d44",
    "common_types.json": "c4e78305be1de73eecb37f8179ba169730250611703683af291b18135a6430dc",
}
_ACCEPTED = sorted((_FIXTURES / "accepted").glob("*.json"))
_REFUSED: list[dict[str, Any]] = json.loads((_FIXTURES / "refused.json").read_text())
_AGENT = ViewOrigin(kind="agent")
_SYSTEM = ViewOrigin(kind="system")


def _a2ui_schema(name: str) -> dict[str, Any]:
    content = (_A2UI / name).read_bytes()
    assert hashlib.sha256(content).hexdigest() == _A2UI_SHA256[name]
    schema: dict[str, Any] = json.loads(content)
    return schema


def _a2ui_validator(schema: str) -> Draft202012Validator:
    catalog = {**view_catalog_document(), "$id": _A2UI_BASE + "catalog.json"}
    resources = [
        (_A2UI_BASE + name, Resource.from_contents(_a2ui_schema(name))) for name in _A2UI_SHA256
    ]
    registry = Registry().with_resources(
        [*resources, (_A2UI_BASE + "catalog.json", Resource.from_contents(catalog))]
    )
    return Draft202012Validator(_a2ui_schema(schema), registry=registry)


def _a2ui_core_accepts(message: Any) -> bool:  # noqa: ANN401
    processor = MessageProcessor(
        [views._a2ui_catalog()],
        options=MessageProcessorOptions(validation_config=STRICT_VALIDATION),
    )
    try:
        processor.process_messages(message if isinstance(message, list) else [message])
    except A2uiError:
        return False
    except TypeError:
        # a2ui-core raises plain errors on some malformed documents.
        return False
    return True


def _text_view(text: object, **data: object) -> dict[str, Any]:
    return {
        "version": "1.0",
        "createSurface": {
            "surfaceId": "summary",
            "catalogId": VIEW_CATALOG_ID,
            "components": [
                {"id": "root", "component": "Column", "children": ["text"]},
                {"id": "text", "component": "Text", "text": text},
            ],
            "dataModel": data,
        },
    }


def _refused(document: object, origin: ViewOrigin = _AGENT) -> ViewRefusedError:
    raw = document if isinstance(document, str | bytes) else json.dumps(document)
    with pytest.raises(ViewRefusedError) as refusal:
        validate_view(raw, origin)
    return refusal.value


@pytest.mark.parametrize("path", _ACCEPTED, ids=lambda path: path.stem)
def test_accepted_fixtures_pass_every_layer_and_round_trip(path: Path) -> None:
    document = json.loads(path.read_text())
    record = ViewRecord.model_validate_json(path.read_text())
    assert record.model_dump(mode="json", exclude_unset=True) == document
    assert validate_view(json.dumps(document["message"]), record.origin) == record
    assert _a2ui_core_accepts(document["message"])
    errors = list(_a2ui_validator("agent_to_renderer.json").iter_errors(document["message"]))
    assert errors == []


def test_fixtures_cover_the_catalog_and_every_origin() -> None:
    records = [ViewRecord.model_validate_json(path.read_text()) for path in _ACCEPTED]
    used = {node.component.component for record in records for node in record.root.walk()}
    assert used == set(view_catalog_document()["components"])
    assert {record.origin.kind for record in records} == {"system", "agent", "service"}
    system = {path.stem for path in _ACCEPTED if path.stem.startswith("system-")}
    assert system == {
        f"system-{name}"
        for name in (
            "project-home",
            "sessions",
            "members",
            "allocations",
            "requests",
            "audit",
            "files",
            "changes",
            "planning",
        )
    }


@pytest.mark.parametrize("case", _REFUSED, ids=lambda case: case["name"])
def test_refused_fixtures_record_what_a2ui_core_accepts(case: dict[str, Any]) -> None:
    # An a2ui-core update must keep every expectation here before it is adopted.
    assert _a2ui_core_accepts(case["message"]) == (case["a2ui_core"] == "accepts")
    refusal = _refused(case["message"], ViewOrigin.model_validate(case["origin"]))
    assert refusal.code == case["code"]
    if "path" in case:
        assert refusal.path == case["path"]
    if case["a2ui_core"] == "accepts" and not isinstance(case["message"], list):
        message = case["message"]
        if set(message) == {"version", "createSurface"}:
            # The parsed record path, without a2ui-core, refuses the same document.
            with pytest.raises(ValueError, match=r"."):
                ViewRecord.model_validate({"origin": case["origin"], "message": message})


def test_catalog_is_an_a2ui_catalog_that_a2ui_core_loads() -> None:
    catalog = view_catalog_document()
    _a2ui_validator("catalog_definition.json").validate(catalog)
    assert catalog["catalogId"] == VIEW_CATALOG_ID
    assert catalog["protocolVersion"] == "1.0"
    assert catalog["functions"] == {}
    for name, schema in catalog["components"].items():
        assert schema["additionalProperties"] is False, name
        assert schema["properties"]["component"]["const"] == name
    assert views._a2ui_catalog().catalog_id == VIEW_CATALOG_ID
    serialized = json.dumps(catalog)
    for absent in ("Image", "Video", "AudioPlayer", "Icon", "Modal", "Slider", "Button"):
        assert f'"{absent}"' not in serialized
    assert "obscured" not in serialized
    assert "Action" not in serialized


def test_generated_documents_come_from_the_models_and_stay_in_the_bundle() -> None:
    documents = platform_schema_documents()
    assert documents["view.schema.json"] == view_profile_schema()
    assert documents["view-catalog.json"] == view_catalog_document()
    Draft202012Validator.check_schema(view_profile_schema())
    profile = Draft202012Validator(view_profile_schema())
    for path in _ACCEPTED:
        profile.validate(json.loads(path.read_text())["message"])
    assert not profile.is_valid(_text_view("Summary") | {"extra": True})
    assert not profile.is_valid(_text_view(None))
    assert view_profile_schema()["properties"] == ViewMessage.model_json_schema()["properties"]


def test_the_profile_schema_bounds_numbers_in_components() -> None:
    profile = Draft202012Validator(view_profile_schema())
    for value in (10**15 + 2, -(10**16), 1e300):
        metric = {"id": "metric", "component": "Metric", "label": "Rows", "value": value}
        assert not profile.is_valid(_with_component(metric))
    assert profile.is_valid(
        _with_component({"id": "metric", "component": "Metric", "label": "Rows", "value": 10**15})
    )


@pytest.mark.parametrize(
    "text",
    [
        "File: results.csv",
        "Data: 3 samples",
        "10:00",
        "Ratio 2:1 at 09:30:15",
        "A token budget of 12,000 tokens",
        "Tokens used: 410",
        "Secret Santa list",
        "Keys of the table: arm, n",
        "p < 0.05 and n<10",
        "p<alpha",
        "x < y and y > z",
        "[1] (see above)",
        "Cells [a][b] were merged",
        "Credentialed access was granted",
        "Credentialing review",
        "ID tokenization finished",
        "Access keywords: cohort, arm",
        "Pincode 560001",
        "Session tokens: 4,210",
        "API tokens used: 3",
        "We call the API. Key findings follow",
        "Restricted access. Key points:",
        "API access: tokens used 410",
        "Patient ID, token count 5",
        "The data are private; key variables are age and sex",
        "Access\nKey results",
        "auth: token budget exceeded",
        "Recovery: code 3 failed",
        "api. key",
        "A passwordless sign-in",
        "<3 samples",
        "R <- 5",
        "1<x<2",
        "x<y and y>z",
        "x<y, then z>0",
        "if n<k -> stop",
        "a<b => c",
        "n<m in cohort A; effect d>0.5",
        "a<b and c>d",
        "x<=y and z>0",
        "a<b, c>=d",
        "Groups <b and c> were merged",
        "Use the passing tests",
        "tel: none, sms: none, urn: none",
    ],
)
def test_ordinary_wording_is_accepted_in_agent_views(text: str) -> None:
    validate_view(json.dumps(_text_view(text)), _AGENT)
    validate_view(json.dumps(_text_view({"@path": "/note"}, note=text)), _AGENT)


@pytest.mark.parametrize(
    "text",
    [
        "https://example.org/a",
        "see HTTP://Example.org",
        "ftp://files",
        "(javascript:alert(1))",
        "vbscript:run",
        "blob:abc",
        "magnet:?xt=1",
        "urn:isbn:1",
        "sms:5550100",
        "mailto:a@b",
        "data:text/html;base64,AAAA",
        "file:/etc/passwd",
        "file:///home",
        "tel:+15550100",
        "tel:5550100",
        "www.example.org",
        "contact researcher@example.org",
        "<https:x>",
        "<b>bold</b>",
        "x<img src=x>",
        "<!-- comment -->",
        "[label](target)",
        "![image](target)",
        "<script>alert(1)</script>",
        "</b>",
        "<!doctype html>",
        "<?xml version",
        "<img src=x onerror=y>",
        "<svg/onload=1>",
        "<b/ >",
        "<x:y>",
        '<a href="x">',
        "<a\nhref='x'>",
        "<b\n>",
        "<img src = x onerror=y>",
        "\uff1cb\uff1e",
        "<a href=x 1>",
        "<img 1 src=x>",
        "<img src=x onerror=alert(1) 1>",
        "<img src=x onerror=alert(1) #>",
        '<img src="x"onerror="y">',
        "<img src=x onerror=alert`1`>",
        '<img src=x onerror=alert(1)//">',
        "<a href=x @click=y>",
        "<p style=color:red .>",
        "<xss onpointerenter=alert(1) 1>",
        "<a href=&#106;avascript&#58;alert(1) ->",
        "n<m, alpha=0.05, d>0.5",
        "<style x>@import'\\2f\\2f evil.example\\2f x';",
        "<style media>*{display:none}",
        "<input required>",
        "<textarea x>",
        "<plaintext x>",
        "<form x><input x><button x>Send",
        "<h1 x>Heartwood: approved",
        "<details open>",
        "<iframe sandbox>",
        "<script async>alert(1)",
        "<STYLE media>",
        "  [ref]: target",
    ],
)
def test_urls_links_and_markup_are_refused_in_agent_and_service_views(text: str) -> None:
    for origin in (_AGENT, ViewOrigin(kind="service", service_id="control-service")):
        assert _refused(_text_view(text), origin).path == "/createSurface/components/1/text"
        bound = _text_view({"@path": "/note"}, note=text)
        assert _refused(bound, origin).path == "/createSurface/dataModel/note"
    validate_view(json.dumps(_text_view(text)), _SYSTEM)


@pytest.mark.parametrize(
    "text",
    [
        "Password",
        "passwords",
        "Your API keys",
        "api-key",
        "API_KEY",
        "apikey",
        "Access-Tokens",
        "bearer token",
        "SSH keys",
        "secret key",
        "private keys",
        "client secrets",
        "one-time code",
        "Credentials",
        "passphrase",
        "api.key",
        "api/key",
        "api\u2013key",
        "p\u00e4ssword",
        "PIN code",
        "api\u2011key",
        "api\u2010key",
        "passw\u00f6rd",
        "password123",
        "Password1",
        "API key 2",
    ],
)
def test_credential_phrases_are_refused_in_agent_views(text: str) -> None:
    refusal = _refused(_text_view(text))
    assert "credentials" in str(refusal)
    validate_view(json.dumps(_text_view(text)), _SYSTEM)


def _with_component(component: dict[str, Any], **data: object) -> dict[str, Any]:
    message = _text_view("Summary", **data)
    message["createSurface"]["components"][0]["children"].append(component["id"])
    message["createSurface"]["components"].append(component)
    return message


def test_controls_in_agent_views_only_open_platform_request_reviews() -> None:
    hours = {"id": "hours", "component": "TextField", "label": "Hours", "variant": "number"}
    request = {
        "id": "go",
        "component": "Control",
        "label": "Request hours",
        "request": {
            "kind": "platform-request",
            "operation": "allocation.increase",
            "arguments": {"hours": {"@path": "/hours"}, "unit": "gpu-hours", "count": 2},
        },
    }
    message = _with_component({**hours, "value": {"@path": "/hours"}})
    message["createSurface"]["components"][0]["children"].append("go")
    message["createSurface"]["components"].append(request)
    validate_view(json.dumps(message), _AGENT)

    for kind, name in (("command", "command"), ("platform-change", "operation")):
        changed = copy.deepcopy(message)
        changed["createSurface"]["components"][-1]["request"] = {"kind": kind, name: "chat"}
        assert "platform request" in str(_refused(changed))
        validate_view(json.dumps(changed), _SYSTEM)

    unbound = copy.deepcopy(message)
    unbound["createSurface"]["components"][-1]["request"]["arguments"] = {
        "hours": {"@path": "/missing"}
    }
    assert "must bind an input" in str(_refused(unbound, _SYSTEM))
    long_value = _with_component(request, hours="x" * 300)
    assert "must bind an input" in str(_refused(long_value, _SYSTEM))


def test_reason_binds_a_text_field_in_system_views_only() -> None:
    reason = {
        "id": "why",
        "component": "TextField",
        "label": "Reason",
        "variant": "longText",
        "value": {"@path": "/why"},
    }
    control: dict[str, Any] = {
        "id": "go",
        "component": "Control",
        "label": "Review",
        "request": {"kind": "platform-change", "operation": "x.y", "reason": {"@path": "/why"}},
    }
    message = _with_component(reason)
    message["createSurface"]["components"][0]["children"].append("go")
    message["createSurface"]["components"].append(control)
    validate_view(json.dumps(message), _SYSTEM)
    control["request"]["reason"] = {"@path": "/other"}
    assert "reason must bind a text field" in str(_refused(message, _SYSTEM))


def test_limits_on_the_raw_document_are_checked_before_parsing() -> None:
    assert "bytes" in str(_refused(" " * (views.MAX_VIEW_BYTES + 1)))
    deep = _text_view("Summary", nested=json.loads("[" * 20 + "]" * 20))
    assert "nests deeper" in str(_refused(deep))
    assert "strict JSON" in str(_refused('{"version": "1.0", "version": "1.0"}'))
    assert "strict JSON" in str(_refused('{"version": NaN}'))
    assert "UTF-8" in str(_refused(b"\xff"))
    assert "one createSurface message object" in str(_refused("[]"))


def test_limits_on_components_strings_data_model_and_rows() -> None:
    many = _text_view("Summary")
    surface = many["createSurface"]
    surface["components"][0]["children"] = [f"t{index}" for index in range(views.MAX_COMPONENTS)]
    surface["components"][1:] = [
        {"id": f"t{index}", "component": "Text", "text": "x"}
        for index in range(views.MAX_COMPONENTS)
    ]
    assert "List should have at most" in str(_refused(many, _SYSTEM))

    nested = _text_view("Summary")
    components = nested["createSurface"]["components"]
    components[:] = [
        {"id": "root" if index == 0 else f"c{index}", "component": "Card", "child": f"c{index + 1}"}
        for index in range(views.MAX_COMPONENT_DEPTH + 1)
    ]
    components.append(
        {"id": f"c{views.MAX_COMPONENT_DEPTH + 1}", "component": "Text", "text": "deep"}
    )
    assert "nest too deeply" in str(_refused(nested, _SYSTEM))

    expanded = _with_component(
        {"id": "list", "component": "List", "children": {"componentId": "item", "path": "/items"}},
        items=[{"a": index} for index in range(views.MAX_ROWS)],
    )
    expanded["createSurface"]["components"].append(
        {"id": "item", "component": "List", "children": {"componentId": "cell", "path": "/items"}}
    )
    expanded["createSurface"]["components"].append({"id": "cell", "component": "Divider"})
    assert "too many components" in str(_refused(expanded, _SYSTEM))

    too_long = "x" * (views.MAX_STRING_LENGTH + 1)
    assert _refused(_text_view(too_long), _SYSTEM).path == "/createSurface/components/1/text"
    assert "string is too long" in str(_refused(_text_view("x", note=too_long), _SYSTEM))
    rows = [{"n": index} for index in range(views.MAX_ROWS + 1)]
    assert "at most 200 items" in str(_refused(_text_view("x", rows=rows), _SYSTEM))
    deep_data: dict[str, Any] = {}
    cursor = deep_data
    for _ in range(views.MAX_DATA_MODEL_DEPTH):
        cursor["a"] = {}
        cursor = cursor["a"]
    assert "nests too deeply" in str(_refused(_text_view("x", deep=deep_data), _SYSTEM))
    wide = {f"k{index}": "x" * 1500 for index in range(22)}
    assert "Data model exceeds" in str(_refused(_text_view("x", **wide), _SYSTEM))


def test_bindings_resolve_against_template_items_and_inputs_keep_their_value() -> None:
    record = ViewRecord.model_validate_json(
        (_FIXTURES / "accepted" / "system-files.json").read_text()
    )
    references = [
        node for node in record.root.walk() if isinstance(node.component, ReferenceComponent)
    ]
    assert [node.scope for node in references] == ["/files/0", "/files/1", "/files/2"]
    assert [
        views.literal(node.component.title)
        for node in references
        if isinstance(node.component, ReferenceComponent)
    ] == [
        "data/synthetic_cohort.csv",
        "results/summary.csv",
        "notebooks/analysis.ipynb",
    ]
    form = ViewRecord.model_validate_json(
        (_FIXTURES / "accepted" / "agent-request-form.json").read_text()
    )
    inputs = {node.input_path: node.input_value for node in form.root.walk() if node.input_path}
    assert inputs == {
        "/request/hours": "",
        "/request/partitions": ["gpu"],
        "/request/notify": False,
    }
    with pytest.raises(TypeError, match="not resolved"):
        views.literal(views.DataBinding.model_validate({"@path": "/x"}))


def test_origin_names_a_service_only_for_service_views() -> None:
    assert ViewOrigin(kind="service", service_id="control-service").trusted is False
    assert ViewOrigin(kind="system").trusted is True
    with pytest.raises(ValueError, match="service"):
        ViewOrigin(kind="service")
    with pytest.raises(ValueError, match="service"):
        ViewOrigin(kind="agent", service_id="control-service")


def test_validation_without_the_extra_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    import builtins

    real_import = builtins.__import__

    def without_a2ui(name: str, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        if name.startswith("a2ui"):
            raise ImportError(name)
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", without_a2ui)
    with pytest.raises(RuntimeError, match="a2ui extra"):
        validate_view(json.dumps(_text_view("Summary")), _SYSTEM)


def test_invalid_unicode_and_refusal_text_fail_as_refusals() -> None:
    assert "valid Unicode" in str(_refused('{"version": "1.0"}\ud800'))
    surrogate = json.dumps(_text_view("x", note="\ud800"))
    assert "valid Unicode" in str(_refused(surrogate, _SYSTEM))
    assert "finite" in str(_refused(json.dumps(_text_view("x"))[:-2] + ', "n": 1e400}}', _SYSTEM))
    escape = _refused(json.dumps({"version": "1.0", "\x1b[2J": {}}), _SYSTEM)
    assert escape.path == "/\\u001b[2J"
    assert "\x1b" not in str(escape)


@pytest.mark.parametrize(
    "text",
    [
        "\uff50assword",
        "pass\u200bword",
        "pass\ufe0fword",
        "pass\u034fword",
        "pa\u115fssword",
        "\uff41\uff50\uff49 \uff4b\uff45\uff59",
    ],
)
def test_compatibility_forms_cannot_hide_a_credential_phrase(text: str) -> None:
    assert "credentials" in str(_refused(_text_view(text)))


def test_table_rows_count_toward_the_expansion_limit() -> None:
    table = {
        "id": "cell",
        "component": "Table",
        "columns": [{"key": "n", "label": "N", "type": "number"}],
        "rows": {"@path": "/rows"},
    }
    message = _with_component(
        {"id": "list", "component": "List", "children": {"componentId": "cell", "path": "/items"}},
        items=[{} for _ in range(6)],
        rows=[{"n": index} for index in range(views.MAX_ROWS)],
    )
    message["createSurface"]["components"].append(table)
    assert "table rows" in str(_refused(message, _SYSTEM))
    message["createSurface"]["dataModel"]["items"] = [{} for _ in range(4)]
    validate_view(json.dumps(message), _SYSTEM)


@pytest.mark.parametrize("value", ["1", True])
def test_bound_values_are_validated_strictly(value: object) -> None:
    message = _with_component(
        {"id": "progress", "component": "Progress", "value": {"@path": "/v"}}, v=value
    )
    refusal = _refused(message, _SYSTEM)
    assert refusal.path == "/createSurface/components/2/value"
    assert "0x" not in str(refusal)
    assert str(refusal) == "Bound value does not fit /value"


def test_markup_search_stays_linear_on_adversarial_strings() -> None:
    import time

    started = time.monotonic()
    for text in ("<a " + "=" * 1997, "ab-" * 666, "a." * 1000, "=" * 2000, "<a" * 1000):
        views._check_untrusted_string(text[: views.MAX_STRING_LENGTH], "/x")
    assert time.monotonic() - started < 0.5


_MARKUP = (
    '<a title="<" href=x>',
    "<img alt='<' src=x onerror=alert(1)>",
    "<a < href=x>",
    "<a <1 href=x>",
    '<a "<" href=x>',
    "<style <>",
    "x > y <a href=x>",
    "<noembed x>",
    "<noframes x>",
    "</a foo>",
    "x </0.5href=x> y",
    "<! x>",
    "<a href=x 1>",
    '<img src="x"onerror="y">',
    "<details open>",
)
_COMPARISONS = (
    "x<y and y>z",
    "x<y, then z>0",
    "if n<k -> stop",
    "a<b => c",
    "n<m in cohort A; effect d>0.5",
    "p<alpha",
    "1<x<2",
    "a<b and c>d",
    "x<=y and z>0",
    "a<b, c>=d",
    "k=3 and n<m, d>2",
    "a=b; c<d; e>f",
)


class _MarkupOracle(HTMLParser):
    """Python's HTML tokenizer, which reports what a browser would treat as markup."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self.markup = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        # An empty value counts as no value: HTMLParser reports "<m 0.5=>" with an empty
        # value, as the specification's missing-attribute-value case does.
        if tag in _ELEMENTS or any(value for _, value in attrs):
            self.markup = True

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.handle_starttag(tag, attrs)

    def handle_endtag(self, _tag: str) -> None:
        self.markup = True

    def handle_comment(self, _data: str) -> None:
        self.markup = True

    def handle_decl(self, _decl: str) -> None:
        self.markup = True

    def handle_pi(self, _data: str) -> None:
        self.markup = True

    def unknown_decl(self, _data: str) -> None:
        self.markup = True


_ELEMENTS = frozenset(views._ELEMENTS.replace("h[1-6]", "h1|h2|h3|h4|h5|h6").split("|"))


def _is_markup(text: str) -> bool:
    oracle = _MarkupOracle()
    oracle.feed(text)
    oracle.close()
    return oracle.markup


def _markup_corpus() -> list[str]:
    generator = random.Random(386)
    names = ["a", "b", "x", "y", "m", "p", "xss", "img", "style", "details", "svg", "h1"]
    fragments = [" ", "\n", "=", '"', "'", "<", ">", "x", "src", "href=x", '"<"', "'>'", "1"]
    fragments += ["/", "<1", "and", "=>", "-", ";", ",", "0.5", '=""', "= y", "on=alert(1)"]
    prose = ["", "x", "n", "1", "p", "a ", "k=3 and ", "x > y ", "if "]
    corpus = []
    for _ in range(3000):
        text = generator.choice(prose) + "<" + generator.choice(["", "", "", "/", "!", "?"])
        text += generator.choice(names)
        text += "".join(generator.choice(fragments) for _ in range(generator.randint(0, 6)))
        text += ">" if generator.random() < 0.8 else ""
        corpus.append(text + generator.choice(["", " z", "0.5", " <b>", " end"]))
    return corpus


def _refuses(text: str) -> bool:
    try:
        views._check_untrusted_string(text, "/x")
    except ViewRefusedError:
        return True
    return False


def test_every_string_a_browser_reads_as_markup_is_refused() -> None:
    corpus = [*_MARKUP, *_COMPARISONS, *_markup_corpus()]
    assert [text for text in corpus if _is_markup(text) and not _refuses(text)] == []
    assert all(_is_markup(text) for text in _MARKUP)
    assert [text for text in _COMPARISONS if _refuses(text)] == []


def _accepted(name: str) -> ViewRecord:
    return ViewRecord.model_validate_json((_FIXTURES / "accepted" / f"{name}.json").read_text())


def test_a_press_resolves_literals_bindings_and_typed_input_values() -> None:
    form = _accepted("agent-request-form")
    resolved = views.resolve_control(
        form, "submit", "", {"/request/hours": "2.5", "/request/notify": True}
    )
    assert isinstance(resolved.request, views.PlatformRequest)
    assert resolved.arguments == {
        "hours": 2.5,
        "partitions": ["gpu"],
        "notify": True,
        "unit": "gpu-hours",
    }
    members = _accepted("system-members")
    invite = views.resolve_control(members, "invite", "", {"/invite/name": "Researcher C"})
    # A mutually exclusive choice passes its one option value.
    assert invite.arguments == {"display_name": "Researcher C", "role": "researcher"}


@pytest.mark.parametrize(
    ("values", "message"),
    [
        ({"/request/hours": "1e3"}, "decimal number"),
        ({"/request/hours": "1" * 17}, "magnitude"),
        ({"/request/hours": "3", "/request/notify": "yes"}, "true or false"),
        ({"/request/hours": "3", "/request/partitions": ["gpu", "gpu"]}, "option twice"),
        ({"/request/hours": "3", "/request": {}}, "binds no input"),
    ],
)
def test_a_press_refuses_values_its_inputs_cannot_hold(
    values: dict[str, Any], message: str
) -> None:
    with pytest.raises(views.ControlRefusedError, match=message):
        views.resolve_control(_accepted("agent-request-form"), "submit", "", values)


def test_a_press_needs_one_option_of_an_exclusive_choice() -> None:
    with pytest.raises(views.ControlRefusedError, match="Choose one option"):
        views.resolve_control(
            _accepted("system-members"), "invite", "", {"/invite/name": "C", "/invite/role": []}
        )
    with pytest.raises(views.ControlRefusedError, match="no such control"):
        views.resolve_control(_accepted("system-members"), "invite", "/members/0", {})


def test_a_press_in_a_template_resolves_against_its_item() -> None:
    record = ViewRecord.model_validate(
        {
            "origin": {"kind": "agent"},
            "message": {
                "version": "1.0",
                "createSurface": {
                    "surfaceId": "rows",
                    "catalogId": "heartwood.view-catalog.v1",
                    "components": [
                        {
                            "id": "root",
                            "component": "List",
                            "children": {"componentId": "ask", "path": "/rows"},
                        },
                        {
                            "id": "ask",
                            "component": "Control",
                            "label": "Ask",
                            "request": {
                                "kind": "platform-request",
                                "operation": "allocation.increase",
                                "arguments": {"hours": {"@path": "hours"}},
                            },
                        },
                    ],
                    "dataModel": {"rows": [{"hours": 2}, {"hours": 5}]},
                },
            },
        }
    )
    assert views.resolve_control(record, "ask", "/rows/1", {}).arguments == {"hours": 5}
    with pytest.raises(views.ControlRefusedError, match="no such control"):
        views.resolve_control(record, "ask", "", {})


@pytest.mark.parametrize(
    ("value", "invalid_path"),
    [
        (10**15 + 1, ""),
        ("x" * 2001, ""),
        (10**15, None),
        ("x" * 2000, None),
        (None, None),
        ([None] * 200, None),
        ([None] * 201, ""),
        ({"a_Z-0": True}, None),
        ({"x" * 64: True}, None),
        ({"x" * 65: True}, "/" + "x" * 65),
        ({"": True}, "/"),
        ({"@key": True}, "/@key"),
        ({"name\n": True}, r"/name\u000a"),
    ],
)
def test_exported_data_model_schemas_match_nested_limits(
    value: object, invalid_path: str | None
) -> None:
    documents = platform_schema_documents()
    profile = Draft202012Validator(documents["view.schema.json"])
    catalog = Draft202012Validator(
        {
            "$defs": documents["view-catalog.json"]["$defs"],
            "$ref": "#/$defs/ViewDataModel",
        }
    )
    data = {"rows": [{"value": value}]}
    message = _text_view("Summary", **data)
    accepted = invalid_path is None
    assert profile.is_valid(message) is accepted
    assert catalog.is_valid(data) is accepted
    if invalid_path is None:
        validate_view(json.dumps(message), _SYSTEM)
    else:
        assert (
            _refused(message, _SYSTEM).path
            == f"/createSurface/dataModel/rows/0/value{invalid_path}"
        )


def test_duplicate_data_model_key_cannot_hide_an_oversized_integer() -> None:
    raw = json.dumps(_text_view("Summary", n="NUMBER")).replace(
        '"n": "NUMBER"', f'"n": {10**15 + 1}, "n": 0'
    )
    assert "duplicate object key" in str(_refused(raw, _SYSTEM))
    with pytest.raises(ValidationError, match="duplicate object key"):
        ViewRecord.model_validate_json(f'{{"origin": {{"kind": "system"}}, "message": {raw}}}')


@pytest.mark.parametrize("recorded", [False, True], ids=["validate-view", "view-record"])
def test_oversized_json_integer_is_refused(recorded: bool) -> None:
    raw = json.dumps(_text_view("Summary", n=10**309))
    if recorded:
        with pytest.raises(ValidationError, match="Data model numbers must be finite"):
            ViewRecord.model_validate_json(f'{{"origin": {{"kind": "system"}}, "message": {raw}}}')
    else:
        assert _refused(raw, _SYSTEM).path == "/createSurface/dataModel/n"


@pytest.mark.parametrize(
    "token",
    ["1e-400", "-1e-400", "1000000000000000.01", "-1000000000000000.01", "1e-99999999999999999999"],
)
@pytest.mark.parametrize("in_component", [True, False], ids=["component", "data-model"])
@pytest.mark.parametrize("recorded", [False, True], ids=["validate-view", "view-record"])
def test_raw_json_numbers_cannot_round_into_the_profile(
    token: str, in_component: bool, recorded: bool
) -> None:
    if in_component:
        metric = {"id": "metric", "component": "Metric", "label": "Rows", "value": "NUMBER"}
        message = _with_component(metric)
    else:
        message = _text_view("Summary", rows=[{"n": "NUMBER"}])
    raw = json.dumps(message).replace('"NUMBER"', token)

    if recorded:
        with pytest.raises(ValidationError):
            ViewRecord.model_validate_json(f'{{"origin": {{"kind": "system"}}, "message": {raw}}}')
    else:
        _refused(raw, _SYSTEM)


@pytest.mark.parametrize(
    "token",
    ["-0.0", "0e-400", "3e-324", "0.81", "1e15", "-1000000000000000.0", "0e-99999999999999999999"],
)
def test_raw_json_numbers_within_the_profile_keep_their_values(token: str) -> None:
    metric = {"id": "metric", "component": "Metric", "label": "Rows", "value": "NUMBER"}
    raw = json.dumps(_with_component(metric)).replace('"NUMBER"', token)
    record = validate_view(raw, _SYSTEM)
    assert (
        ViewRecord.model_validate_json(f'{{"origin": {{"kind": "system"}}, "message": {raw}}}')
        == record
    )
    assert record.model_dump(mode="json")["message"]["createSurface"]["components"][-1][
        "value"
    ] == float(token)


def test_long_raw_json_number_uses_its_normalized_value() -> None:
    token = "-1" + "0" * 4301 + "e-4301"
    raw = json.dumps(_text_view("Summary", n="NUMBER")).replace('"NUMBER"', token)
    record = validate_view(raw, _SYSTEM)
    assert record.message.create_surface.data_model == {"n": -1.0}
    assert (
        ViewRecord.model_validate_json(f'{{"origin": {{"kind": "system"}}, "message": {raw}}}')
        == record
    )


@pytest.mark.parametrize(
    ("value", "text"),
    [
        (12, "12"),
        (12.0, "12"),
        (-0.0, "0"),
        (0.81, "0.81"),
        (1e-07, "0.0000001"),
        (2.5e-10, "0.00000000025"),
        (1e15, "1000000000000000"),
        (123456789012345.6, "123456789012345.6"),
    ],
)
def test_numbers_are_written_from_their_value(value: float, text: str) -> None:
    assert format_number(value) == text


@pytest.mark.parametrize(("length", "accepted"), [(0, False), (1, True), (256, True), (257, False)])
def test_choice_option_value_boundaries_allow_empty_selection(length: int, accepted: bool) -> None:
    picker = {
        "id": "choice",
        "component": "ChoicePicker",
        "options": [{"label": "Example", "value": "x" * length}],
        "value": {"@path": "/choice"},
    }
    message = _with_component(picker, choice=[])
    recorded = json.dumps({"origin": _SYSTEM.model_dump(exclude_unset=True), "message": message})
    profile = Draft202012Validator(platform_schema_documents()["view.schema.json"])
    assert profile.is_valid(message) is accepted
    assert _a2ui_core_accepts(message) is accepted
    if accepted:
        record = ViewRecord.model_validate_json(recorded)
        assert validate_view(json.dumps(message), _SYSTEM) == record
        choice = next(node for node in record.root.walk() if node.component.identifier == "choice")
        assert choice.input_value == []
    else:
        _refused(message, _SYSTEM)
        with pytest.raises(ValidationError):
            ViewRecord.model_validate_json(recorded)
