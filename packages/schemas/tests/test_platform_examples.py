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
