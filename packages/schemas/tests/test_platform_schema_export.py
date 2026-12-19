# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""Verify platform schema exports are reproducible and use their owning contracts."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from heartwood.schemas import platform_schema_documents, schema_for
from heartwood.schemas._upstream import platform_contract_notices


def test_platform_schemas_use_existing_records_and_isolate_mutations() -> None:
    documents = platform_schema_documents()
    assert (
        documents["model-connections.schema.json"]["properties"]
        == schema_for("model-connections.v1")["properties"]
    )
    assert (
        documents["policy-profile.schema.json"]["properties"]
        == schema_for("policy-profile.v1")["properties"]
    )
    documents["policy-profile.schema.json"]["properties"].clear()
    assert platform_schema_documents()["policy-profile.schema.json"]["properties"]


def test_platform_export_is_deterministic_and_preserves_existing_files(tmp_path: Path) -> None:
    script = Path(__file__).parents[1] / "scripts" / "export_platform_schemas.py"
    first, second = tmp_path / "first", tmp_path / "second"
    for destination in (first, second):
        subprocess.run([sys.executable, str(script), str(destination)], check=True)
    expected = platform_schema_documents()
    notices = platform_contract_notices()
    assert sorted(path.name for path in first.iterdir()) == sorted({*expected, *notices})
    for name, schema in expected.items():
        assert json.loads((first / name).read_text()) == schema
        assert (first / name).read_bytes() == (second / name).read_bytes()
    for name, content in notices.items():
        assert (first / name).read_bytes() == content == (second / name).read_bytes()
    sentinel = first / "review-notes.txt"
    sentinel.write_text("preserve this review")
    result = subprocess.run(
        [sys.executable, str(script), str(first)], capture_output=True, check=False
    )
    assert result.returncode != 0
    assert sentinel.read_text() == "preserve this review"


def test_annotation_profile_requires_explicit_hints_without_granting_authority() -> None:
    from jsonschema import Draft202012Validator

    schema = platform_schema_documents()["mcp-tool-annotations.schema.json"]
    validator = Draft202012Validator(schema)
    hints = dict.fromkeys(schema["required"], False)
    assert validator.is_valid(hints)
    assert validator.is_valid({**hints, "title": "Synthetic tool", "approved": True})
    # Unknown properties are not verified or translated into an authorization.
    for hint in hints:
        assert not validator.is_valid({key: value for key, value in hints.items() if key != hint})
        assert not validator.is_valid({**hints, hint: "true"})


def test_usage_summary_schema_is_a_current_content_free_artifact() -> None:
    from jsonschema import Draft202012Validator

    from heartwood.schemas import platform_contract_index
    from heartwood.schemas.usage import ProjectUsageSummary

    schema_name = "usage-summary.schema.json"
    documents = platform_schema_documents()
    schema = documents[schema_name]
    assert (
        schema["properties"]
        == (ProjectUsageSummary.model_json_schema(mode="serialization")["properties"])
    )
    index = platform_contract_index(documents)
    assert index["contract_version"] == "0.4.0"
    artifact = next(item for item in index["artifacts"] if item["path"] == schema_name)
    assert artifact["maturity"] == "current"
    validator = Draft202012Validator(schema)
    failed = {
        "schema_version": "heartwood.project-usage-summary.v1",
        "summary_id": "0" * 32,
        "release_version": "0.5.1",
        "platform_id": "generic",
        "audit_verification": "failed",
        "counts": None,
    }
    assert validator.is_valid(failed)
    for change in (
        {"summary_id": "/home/researcher/project"},
        {"platform_id": "Synthetic Platform"},
        {"session_title": "Cohort analysis"},
    ):
        assert not validator.is_valid({**failed, **change})


def test_gateway_activity_messages_are_current_artifacts_with_valid_examples() -> None:
    from jsonschema import Draft202012Validator

    from heartwood.schemas import platform_contract_index
    from heartwood.schemas._platform_contract import validate_platform_document

    documents = platform_schema_documents()
    index = {item["path"]: item for item in platform_contract_index(documents)["artifacts"]}
    examples = Path(__file__).parents[3] / "fixtures/synthetic/platform-contract"
    for schema_name, pattern in (
        ("gateway-activity.schema.json", "gateway-activity.*.json"),
        ("gateway-drain-request.schema.json", "gateway-drain-request*.json"),
        ("gateway-drain.schema.json", "gateway-drain.*.json"),
    ):
        assert index[schema_name]["maturity"] == "current"
        validator = Draft202012Validator(documents[schema_name])
        files = sorted(examples.glob(pattern))
        assert files
        for path in files:
            document = json.loads(path.read_text())
            assert validator.is_valid(document), path.name
            validate_platform_document(schema_name, path.read_bytes())
    activity = Draft202012Validator(documents["gateway-activity.schema.json"])
    idle = json.loads((examples / "gateway-activity.idle.json").read_text())
    # Reports carry counts and times only.
    assert not activity.is_valid({**idle, "session_id": "session-1"})
    assert not activity.is_valid({**idle, "open_reviews": -1})
