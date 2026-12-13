# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""Worked examples verify native requests, exact reviewed bytes, and shared projections."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from jsonschema import Draft202012Validator, FormatChecker

from heartwood.schemas import (
    PlanningOverview,
    platform_schema_documents,
    verify_reviewed_operation_set,
)

_EXAMPLES = Path(__file__).parents[3] / "fixtures" / "synthetic" / "platform-contract"


@pytest.mark.parametrize("kind", ["exploration", "batch", "inference"])
def test_worked_examples_bind_real_reviewed_and_native_bytes(kind: str) -> None:
    content = (_EXAMPLES / f"{kind}.overview.json").read_bytes()
    overview = PlanningOverview.model_validate_json(content)
    Draft202012Validator(
        platform_schema_documents()["planning-overview.schema.json"],
        format_checker=FormatChecker(),
    ).validate(json.loads(content))
    for envelope in overview.operation_sets:
        verify_reviewed_operation_set(envelope, (_EXAMPLES / envelope.document_ref).read_bytes())
        for operation in envelope.proposal.operations:
            request = operation.request
            exact_bytes = (_EXAMPLES / request.request_ref).read_bytes()
            assert hashlib.sha256(exact_bytes).hexdigest() == request.request_sha256
    assert overview.estimates[0].total == overview.operation_sets[0].proposal.estimates[0].total
    assert overview.researcher_decisions[0].decision == "approved"
    if kind == "batch":
        assert overview.authorizations[0].status == "denied"
        assert overview.operations[0].status == "denied"
        assert overview.budgets[0].available == "-1"
    if kind == "inference":
        assert overview.estimates[0].total.expected is None
        assert overview.budgets[0].available is None
    if kind == "exploration":
        assert overview.estimates[0].element_estimates[0].included_in_total
        assert overview.authorizations[0].reservation_ref is not None
        assert overview.operations[0].status == "running"


def test_the_platform_projection_example_validates_and_its_rules_refuse_mismatches() -> None:
    from pydantic import ValidationError

    from heartwood.schemas._platform_contract import validate_platform_document
    from heartwood.schemas.platform_projection import SESSION_STATES, PlatformProjection

    content = (_EXAMPLES / "platform-projection.json").read_bytes()
    projection = validate_platform_document("platform-projection.schema.json", content)
    assert isinstance(projection, PlatformProjection)
    validator = Draft202012Validator(
        platform_schema_documents()["platform-projection.schema.json"],
        format_checker=FormatChecker(),
    )
    document = json.loads(content)
    validator.validate(document)
    states = {project.session.state for project in projection.projects if project.session}
    assert states == set(SESSION_STATES)
    # The schema refuses a state outside the vocabulary.
    starting = document["projects"][1]
    assert starting["session"]["state"] == "starting"
    changed = json.loads(content)
    changed["projects"][1]["session"]["state"] = "paused"
    assert not validator.is_valid(changed)
    # The parser refuses what JSON Schema cannot express.
    changes: tuple[Callable[[Any], object], ...] = (
        # A starting session without its progress.
        lambda item: item["projects"][1]["session"].update(startup=None),
        # A running session with progress.
        lambda item: item["projects"][2]["session"].update(
            startup={"step": 1, "steps": 3, "description": "Waiting for a node"}
        ),
        # A step beyond the steps.
        lambda item: item["projects"][1]["session"]["startup"].update(step=4),
        # An operation on another project.
        lambda item: item["projects"][1]["operations"][0]["operation"].update(project="demo"),
        # A project listed twice.
        lambda item: item["projects"].append(item["projects"][0]),
        # A failure of a session that did not fail.
        lambda item: item["projects"][2]["session"].update(failure="The gateway stopped."),
    )
    for change in changes:
        changed = json.loads(content)
        change(changed)
        with pytest.raises(ValidationError):
            PlatformProjection.model_validate_json(json.dumps(changed))


def test_the_platform_administration_example_validates_and_its_rules_refuse_mismatches() -> None:
    from pydantic import ValidationError

    from heartwood.schemas._platform_contract import validate_platform_document
    from heartwood.schemas.platform_administration import PlatformAdministration

    content = (_EXAMPLES / "platform-administration.json").read_bytes()
    administration = validate_platform_document("platform-administration.schema.json", content)
    assert isinstance(administration, PlatformAdministration)
    validator = Draft202012Validator(
        platform_schema_documents()["platform-administration.schema.json"],
        format_checker=FormatChecker(),
    )
    document = json.loads(content)
    validator.validate(document)
    # The schema refuses a change the document does not know and an amount that is not one.
    changed = json.loads(content)
    changed["projects"][0]["changes"] = ["session.launch"]
    assert not validator.is_valid(changed)
    changed = json.loads(content)
    changed["projects"][0]["budgets"][0]["allocated"] = "1e3"
    assert not validator.is_valid(changed)
    # The parser refuses offered changes without administration, a repeated project,
    # member or budget, and more members than the document lists.
    refused = [
        {**document, "administration": False},
        {**document, "projects": [document["projects"][0]] * 2},
        {
            **document,
            "projects": [
                {**document["projects"][0], "members": document["projects"][0]["members"] * 2}
            ],
        },
        {
            **document,
            "projects": [
                {**document["projects"][0], "budgets": document["projects"][0]["budgets"][:1] * 2}
            ],
        },
        {
            **document,
            "projects": [
                {
                    **document["projects"][2],
                    "project_id": f"p{index}",
                    "members": [
                        {"researcher": f"r{index:04d}{member:028d}", "role": "researcher"}
                        for member in range(500)
                    ],
                }
                for index in range(11)
            ],
        },
    ]
    for item in refused:
        with pytest.raises(ValidationError):
            PlatformAdministration.model_validate_json(json.dumps(item))
    # Without administration the same projects are shown without any change.
    read_only = {
        **document,
        "administration": False,
        "changes": [],
        "projects": [{**project, "changes": []} for project in document["projects"]],
    }
    assert PlatformAdministration.model_validate_json(json.dumps(read_only)).administration is False
