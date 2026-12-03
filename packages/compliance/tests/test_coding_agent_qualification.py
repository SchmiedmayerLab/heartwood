# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""Tests for the portable real-model coding-agent qualification contract."""

from __future__ import annotations

import importlib.util
import json
import sys
import tomllib
from collections.abc import Callable, Mapping
from pathlib import Path
from types import ModuleType
from typing import Any, cast

import httpx
import pytest

from heartwood.audit import AuditLog
from heartwood.cli._interactive import format_projection_lines
from heartwood.gateway import project_session
from heartwood.session import EventKind, SessionEvent


def _root() -> Path:
    return Path(__file__).resolve().parents[3]


def _module(name: str, path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _event(sequence: int, kind: str, payload: dict[str, Any]) -> SessionEvent:
    return SessionEvent(
        event_id=f"qualification-event-{sequence:06d}",
        session_id="qualification",
        sequence=sequence,
        kind=cast(Any, kind),
        occurred_at="2026-07-20T00:00:00Z",
        payload=payload,
    )


def _acceptance_files(tmp_path: Path) -> tuple[Path, Path, Path, Path, Path]:
    events = (
        _event(
            0,
            "model_call.decision.recorded",
            {
                "decision": {"decision": "allow"},
                "model_profile": {"action_review_mode": "review-all"},
            },
        ),
        _event(
            1,
            "tool_call.proposed",
            {
                "tool_call_id": "tool-1",
                "action_id": "action-1",
                "tool_name": "terminal",
                "kind": "terminal",
                "arguments": {"command": "python synthetic_analysis.py"},
            },
        ),
        _event(
            2,
            "confirmation.requested",
            {
                "request": {
                    "group_id": "group-1",
                    "tool_call_id": "tool-1",
                    "tool_name": "terminal",
                }
            },
        ),
        _event(
            3,
            "approval.recorded",
            {
                "group_id": "group-1",
                "command_id": "approval-1",
                "decision": "approved",
                "tool_call_ids": ["tool-1"],
                "dispatch_journaled": True,
            },
        ),
        _event(
            4,
            EventKind.ACTION_DISPATCH_STARTED.value,
            {"group_id": "group-1", "command_id": "approval-1", "tool_call_ids": ["tool-1"]},
        ),
        _event(
            5,
            "confirmation.resolved",
            {
                "group_id": "group-1",
                "tool_call_id": "tool-1",
                "decision": "approved",
            },
        ),
        _event(
            6,
            "tool.execution.recorded",
            {
                "tool_call_id": "tool-1",
                "action_id": "action-1",
                "tool_name": "terminal",
                "exit_code": 0,
                "summary": "terminal completed",
            },
        ),
        _event(
            7,
            "tool.execution.recorded",
            {"tool_name": "finish", "exit_code": 0},
        ),
        _event(
            8,
            "model_call.decision.recorded",
            {
                "decision": {"decision": "allow"},
                "model_profile": {"action_review_mode": "review-all"},
            },
        ),
        _event(
            9,
            "tool_call.proposed",
            {
                "tool_call_id": "tool-2",
                "action_id": "action-2",
                "tool_name": "terminal",
                "kind": "terminal",
                "arguments": {"command": "python rejected_analysis.py"},
            },
        ),
        _event(
            10,
            "confirmation.requested",
            {
                "request": {
                    "group_id": "group-2",
                    "tool_call_id": "tool-2",
                    "tool_name": "terminal",
                }
            },
        ),
        _event(
            11,
            "confirmation.resolved",
            {
                "group_id": "group-2",
                "tool_call_id": "tool-2",
                "decision": "denied",
            },
        ),
        _event(12, "audit.export.recorded", {"scrubbed": True}),
    )
    events_path = tmp_path / "events.jsonl"
    events_path.write_text(
        "".join(event.model_dump_json() + "\n" for event in events),
        encoding="utf-8",
    )
    audit_path = tmp_path / "audit-export.jsonl"
    audit = AuditLog(audit_path)
    for event in events:
        audit.append(
            session_id=event.session_id,
            event_type=str(event.kind),
            occurred_at=event.occurred_at,
            payload={"safe": True},
        )
    artifact_path = tmp_path / "cohort-summary.json"
    artifact_path.write_text(
        json.dumps(
            {
                "summary": {
                    "source_participant_count": 24,
                    "participant_count": 20,
                    "source_condition_occurrence_count": 39,
                    "condition_occurrence_count": 35,
                },
                "quality_checks": {"aggregate_only_output": True},
                "export_guard": {"exportable": True},
            }
        )
        + "\n",
        encoding="utf-8",
    )
    (tmp_path / "heartwood-exact-output.txt").write_bytes(b"heartwood-agent-exact-ok")
    replay_path = tmp_path / "replay.txt"
    replay_lines = format_projection_lines(project_session(events, session_id="qualification"))
    replay_path.write_text(
        "\n".join(replay_lines) + "\n",
        encoding="utf-8",
    )
    inference_path = tmp_path / "inference.json"
    inference_path.write_text(
        json.dumps({"content_nonempty": True, "runtime_context_window": 32_768}) + "\n",
        encoding="utf-8",
    )
    state = tmp_path / "openhands" / "conversation" / "base_state.json"
    state.parent.mkdir(parents=True)
    state.write_text(
        json.dumps(
            {
                "agent": {
                    "llm": {
                        "max_input_tokens": 28_672,
                        "max_output_tokens": 4_096,
                        "native_tool_calling": True,
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    return events_path, audit_path, artifact_path, replay_path, inference_path


@pytest.mark.parametrize(
    ("native_tool_calling", "tool_mode"),
    [(True, "openhands-native"), (False, "openhands-prompt-conversion")],
)
def test_coding_agent_qualification_verifies_complete_acceptance_evidence(
    tmp_path: Path,
    native_tool_calling: bool,
    tool_mode: str,
) -> None:
    module = _module(
        "verify_coding_agent_e2e",
        _root() / "images/generic/scripts/verify_coding_agent_e2e.py",
    )
    verify = cast(Callable[..., dict[str, object]], module.verify_run)
    events, audit, artifact, replay, inference = _acceptance_files(tmp_path)
    state_path = tmp_path / "openhands" / "conversation" / "base_state.json"
    state = json.loads(state_path.read_text(encoding="utf-8"))
    state["agent"]["llm"]["native_tool_calling"] = native_tool_calling
    state_path.write_text(json.dumps(state), encoding="utf-8")

    summary = verify(
        events_path=events,
        audit_path=audit,
        artifact_path=artifact,
        replay_path=replay,
        inference_path=inference,
    )

    assert summary["tool_execution_count"] == 2
    assert summary["agent_tool_mode"] == tool_mode
    assert cast(dict[str, bool], summary["checks"])["audit_export_verified"] is True
    assert cast(dict[str, bool], summary["checks"])["exact_content_verified"] is True
    assert cast(dict[str, bool], summary["checks"])["grouped_rejection_recorded"] is True


@pytest.mark.parametrize(
    ("limits", "match"),
    [
        (None, "no configured runtime context"),
        (
            {
                "runtime_context_window": 32_768,
                "max_input_tokens": 16_384,
                "max_output_tokens": 2_048,
            },
            "do not match the managed runtime budget",
        ),
    ],
)
def test_coding_agent_qualification_requires_the_managed_token_split(
    tmp_path: Path, limits: object, match: str
) -> None:
    module = _module(
        "verify_coding_agent_token_split",
        _root() / "images/generic/scripts/verify_coding_agent_e2e.py",
    )
    events, audit, artifact, replay, inference = _acceptance_files(tmp_path)
    inference.write_text(
        json.dumps(
            {"content_nonempty": True, "runtime_context_window": 32_768 if limits else None}
        ),
        encoding="utf-8",
    )
    if limits:
        state = tmp_path / "openhands" / "conversation" / "base_state.json"
        state.write_text(json.dumps({"agent": {"llm": limits}}), encoding="utf-8")

    with pytest.raises(ValueError, match=match):
        module.verify_run(
            events_path=events,
            audit_path=audit,
            artifact_path=artifact,
            replay_path=replay,
            inference_path=inference,
        )


def test_coding_agent_qualification_rejects_inexact_or_rejected_output(
    tmp_path: Path,
) -> None:
    module = _module(
        "verify_coding_agent_e2e_exact_content",
        _root() / "images/generic/scripts/verify_coding_agent_e2e.py",
    )
    verify = cast(Callable[..., dict[str, object]], module.verify_run)
    events, audit, artifact, replay, inference = _acceptance_files(tmp_path)
    exact = tmp_path / "heartwood-exact-output.txt"

    exact.write_bytes(b"heartwood-agent-exact-ok\n")
    with pytest.raises(ValueError, match="exact-content artifact"):
        verify(
            events_path=events,
            audit_path=audit,
            artifact_path=artifact,
            replay_path=replay,
            inference_path=inference,
        )

    exact.write_bytes(b"heartwood-agent-exact-ok")
    (tmp_path / "heartwood-rejected-output.txt").write_text(
        "this-action-must-remain-rejected\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="rejected action modified"):
        verify(
            events_path=events,
            audit_path=audit,
            artifact_path=artifact,
            replay_path=replay,
            inference_path=inference,
        )


def test_coding_agent_qualification_requires_successful_completion(
    tmp_path: Path,
) -> None:
    module = _module(
        "verify_coding_agent_e2e_completion",
        _root() / "images/generic/scripts/verify_coding_agent_e2e.py",
    )
    verify = cast(Callable[..., dict[str, object]], module.verify_run)
    events, audit, artifact, replay, inference = _acceptance_files(tmp_path)
    payloads = [json.loads(line) for line in events.read_text(encoding="utf-8").splitlines()]
    finish = next(
        payload
        for payload in payloads
        if payload["kind"] == "tool.execution.recorded"
        and payload["payload"].get("tool_name") == "finish"
    )
    finish["payload"]["tool_name"] = "unknown"
    events.write_text(
        "".join(json.dumps(payload) + "\n" for payload in payloads),
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="no successful completion"):
        verify(
            events_path=events,
            audit_path=audit,
            artifact_path=artifact,
            replay_path=replay,
            inference_path=inference,
        )


def test_coding_agent_qualification_rejects_incomplete_replay(tmp_path: Path) -> None:
    module = _module(
        "verify_coding_agent_e2e_incomplete",
        _root() / "images/generic/scripts/verify_coding_agent_e2e.py",
    )
    verify = cast(Callable[..., dict[str, object]], module.verify_run)
    events, audit, artifact, replay, inference = _acceptance_files(tmp_path)
    replay.write_text("Action set approved (1 action)\n", encoding="utf-8")

    with pytest.raises(ValueError, match="fresh-process replay"):
        verify(
            events_path=events,
            audit_path=audit,
            artifact_path=artifact,
            replay_path=replay,
            inference_path=inference,
        )


@pytest.mark.parametrize(
    ("current_marker", "legacy_marker", "missing_label"),
    [
        ("Action set rejected", "Action set denied", "rejected action set"),
        ("[Succeeded] Model-proposed command: $", "Tool terminal exit=0", "terminal action"),
    ],
)
def test_coding_agent_qualification_requires_current_shared_projection(
    tmp_path: Path,
    current_marker: str,
    legacy_marker: str,
    missing_label: str,
) -> None:
    module = _module(
        f"verify_coding_agent_e2e_projection_{missing_label.replace(' ', '_')}",
        _root() / "images/generic/scripts/verify_coding_agent_e2e.py",
    )
    verify = cast(Callable[..., dict[str, object]], module.verify_run)
    events, audit, artifact, replay, inference = _acceptance_files(tmp_path)
    replay.write_text(
        replay.read_text(encoding="utf-8").replace(current_marker, legacy_marker),
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match=missing_label):
        verify(
            events_path=events,
            audit_path=audit,
            artifact_path=artifact,
            replay_path=replay,
            inference_path=inference,
        )


def test_coding_agent_qualification_requires_explicit_tool_exit_code(
    tmp_path: Path,
) -> None:
    module = _module(
        "verify_coding_agent_e2e_exit_code",
        _root() / "images/generic/scripts/verify_coding_agent_e2e.py",
    )
    verify = cast(Callable[..., dict[str, object]], module.verify_run)
    events, audit, artifact, replay, inference = _acceptance_files(tmp_path)
    payloads = [json.loads(line) for line in events.read_text(encoding="utf-8").splitlines()]
    execution = next(
        payload for payload in payloads if payload["kind"] == "tool.execution.recorded"
    )
    execution["payload"].pop("exit_code")
    events.write_text(
        "".join(json.dumps(payload) + "\n" for payload in payloads),
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="no valid exit code"):
        verify(
            events_path=events,
            audit_path=audit,
            artifact_path=artifact,
            replay_path=replay,
            inference_path=inference,
        )


def test_coding_agent_qualification_accepts_relative_artifact_path(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _module(
        "verify_coding_agent_e2e_relative_artifact",
        _root() / "images/generic/scripts/verify_coding_agent_e2e.py",
    )
    verify = cast(Callable[..., dict[str, object]], module.verify_run)
    events, audit, artifact, replay, inference = _acceptance_files(tmp_path)
    monkeypatch.chdir(tmp_path)

    summary = verify(
        events_path=events,
        audit_path=audit,
        artifact_path=Path(artifact.name),
        replay_path=replay,
        inference_path=inference,
    )

    assert summary["tool_execution_count"] == 2


def test_gpu_qualification_configuration_resolves_runtime_and_model() -> None:
    module = _module(
        "gpu_qualification_config",
        _root() / "images/gpu/qualification_config.py",
    )
    load = cast(Callable[[Path, str], dict[str, Any]], module.load_configuration)

    resolved = load(
        _root() / "images/gpu/compatibility.toml",
        "carina-2xl40s-muse-glimmer-30b-bf16",
    )

    assert resolved["runtime"]["cuda_version"] == "12.9"
    assert resolved["configuration"]["status"] == "unvalidated"
    assert resolved["configuration"]["tool_call_parser"] == "muse_glimmer"
    assert resolved["configuration"]["reasoning_parser"] == "muse_glimmer"
    assert resolved["configuration"]["agent_tool_mode"] == "openhands-native"
    assert resolved["configuration"]["context_window"] == 32_768
    assert resolved["configuration"]["gpu_count"] == 2
    assert resolved["configuration"]["tensor_parallel_size"] == 2
    assert resolved["configuration"]["model_revision"] == (
        "a4e59da52a7bc87ae7251dd5545c0dd437c44b68"
    )


def test_gpu_qualification_cannot_select_a_historical_terra_configuration() -> None:
    module = _module(
        "terra_gpu_qualification_config",
        _root() / "images/gpu/qualification_config.py",
    )
    matrix = _root() / "images/gpu/compatibility.toml"

    assert module.list_configurations(matrix, platform="terra") == []
    with pytest.raises(ValueError, match="unknown GPU qualification configuration"):
        module.load_configuration(matrix, "terra-2xt4-qwen3-coder-30b-awq")


def test_gpu_qualification_catalog_rejects_malformed_entries(tmp_path: Path) -> None:
    module = _module(
        "gpu_qualification_config_invalid_list",
        _root() / "images/gpu/qualification_config.py",
    )
    matrix = tmp_path / "compatibility.toml"
    matrix.write_text('configurations = ["invalid"]\n', encoding="utf-8")

    with pytest.raises(ValueError, match="malformed configuration"):
        module.list_configurations(matrix)


def test_gpu_qualification_cli_rejects_id_with_list(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _module(
        "gpu_qualification_config_conflicting_arguments",
        _root() / "images/gpu/qualification_config.py",
    )
    monkeypatch.setattr(sys, "argv", ["qualification_config.py", "profile", "--list"])

    with pytest.raises(SystemExit) as error:
        module.main()

    assert error.value.code == 2


def test_gpu_qualification_script_supports_native_runtime_and_external_matrix() -> None:
    script = (_root() / "images/gpu/coding_agent_e2e.sh").read_text(encoding="utf-8")

    assert "HEARTWOOD_GPU_COMPATIBILITY_MATRIX" in script
    assert '--matrix "${compatibility_matrix}"' in script
    assert 'HEARTWOOD_VLLM_ROOT="${vllm_root}"' in script
    assert 'verify_runtime.sh" "${vllm_root}"' in script
    assert 'verify_runtime.sh" /opt' not in script


def test_gpu_qualification_report_uses_external_matrix(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _module(
        "verify_coding_agent_e2e_external_matrix",
        _root() / "images/generic/scripts/verify_coding_agent_e2e.py",
    )
    matrix = tmp_path / "compatibility.toml"
    matrix.write_text(
        '[[configurations]]\nconfiguration_id = "external-profile"\nplatform = "terra"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("HEARTWOOD_GPU_COMPATIBILITY_MATRIX", str(matrix))

    configuration = module._configuration(_root(), "external-profile")

    assert configuration == {
        "configuration_id": "external-profile",
        "platform": "terra",
    }


@pytest.mark.parametrize("matching_alias", [True, False])
def test_gpu_inference_probe_uses_the_served_window_for_the_selected_alias(
    monkeypatch: pytest.MonkeyPatch, matching_alias: bool
) -> None:
    module = _module(
        "verify_coding_agent_e2e_gpu_probe",
        _root() / "images/generic/scripts/verify_coding_agent_e2e.py",
    )
    env = {
        "HEARTWOOD_GPU_CONFIGURATION_ID": "gpu-profile",
        "HEARTWOOD_MANAGED_MODEL_ALIAS": "selected",
        "HEARTWOOD_LOCAL_MODEL_CONTEXT": "32768",
    }
    requests: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request.url.path)
        if request.url.path == "/v1/models":
            models = [{"id": "other", "max_model_len": 32_768}]
            if matching_alias:
                models.append({"id": "selected", "max_model_len": 65_536})
            return httpx.Response(200, json={"data": models})
        assert request.url.path == "/v1/chat/completions"
        assert json.loads(request.content)["model"] == "selected"
        return httpx.Response(
            200, json={"model": "selected", "choices": [{"message": {"content": "Ready"}}]}
        )

    def private_client(socket_env: Mapping[str, str], *, timeout: float) -> httpx.Client:
        assert socket_env == env
        assert timeout > 0
        return httpx.Client(
            base_url="http://127.0.0.1:8765/v1", transport=httpx.MockTransport(handle)
        )

    monkeypatch.setattr(module, "managed_inference_client", private_client)
    if matching_alias:
        assert module.probe_runtime_inference(env)["runtime_context_window"] == 65_536
        assert requests == ["/v1/models", "/v1/chat/completions"]
    else:
        with pytest.raises(ValueError, match="did not report a context window for selected"):
            module.probe_runtime_inference(env)
        assert requests == ["/v1/models"]


@pytest.mark.parametrize("mismatch", [None, "missing", "count", "name", "memory", "context"])
def test_gpu_qualification_report_requires_matching_observed_hardware(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mismatch: str | None
) -> None:
    module = _module(
        "verify_coding_agent_e2e_gpu_inventory",
        _root() / "images/generic/scripts/verify_coding_agent_e2e.py",
    )
    configuration_id = "carina-2xl40s-muse-glimmer-30b-bf16"
    monkeypatch.setenv("HEARTWOOD_GPU_CONFIGURATION_ID", configuration_id)
    device: dict[str, object] = {
        "name": "NVIDIA L40S",
        "total_memory_bytes": 47_000_000_000,
        "compute_capability": [8, 9],
    }
    devices = [device.copy(), device.copy()]
    expected_error = None
    if mismatch == "count":
        devices.append(device.copy())
        expected_error = "GPU count"
    elif mismatch == "name":
        devices[1]["name"] = "NVIDIA L40"
        expected_error = "GPU name"
    elif mismatch == "memory":
        devices[1]["total_memory_bytes"] = 41_999_999_999
        expected_error = "per-device GPU memory"
    elif mismatch == "missing":
        expected_error = "GPU count"
    if mismatch != "missing":
        metadata = tmp_path / "runtime.json"
        metadata.write_text(
            json.dumps({"visible_gpus": devices, "driver_version": "590.48.01"}),
            encoding="utf-8",
        )
        monkeypatch.setenv("HEARTWOOD_QUALIFICATION_RUNTIME_METADATA", str(metadata))
    else:
        monkeypatch.delenv("HEARTWOOD_QUALIFICATION_RUNTIME_METADATA", raising=False)
    configuration = module._configuration(_root(), configuration_id)
    summary = {
        "agent_token_limits": {"runtime_context_window": configuration["context_window"]},
        "agent_tool_mode": configuration["agent_tool_mode"],
    }
    if mismatch == "context":
        summary["agent_token_limits"] = {"runtime_context_window": 65_536}
        expected_error = "served runtime context differs"

    if expected_error:
        with pytest.raises(ValueError, match=expected_error):
            module._report(summary, _root())
    else:
        report = module._report(summary, _root())
        assert report["status"] == "passed"
        assert report["evidence_scope"] == "hardware"
        assert report["target_platform"] == "carina"
        assert report["runtime"]["visible_gpus"] == devices


def test_gpu_compatibility_records_rejected_terra_configuration() -> None:
    with (_root() / "images/gpu/compatibility.toml").open("rb") as file:
        matrix = tomllib.load(file)

    unsupported = {
        entry["configuration_id"]: entry for entry in matrix["unsupported_configurations"]
    }
    assert set(unsupported) == {
        "terra-t4-qwen25-coder-7b-awq",
        "terra-t4-qwen25-coder-14b-awq",
        "terra-4xt4-qwen3-coder-30b-fp8",
        "terra-4xt4-qwen3-coder-30b-awq",
        "terra-4xt4-gpt-oss-20b",
        "terra-4xt4-gpt-oss-120b",
    }
    assert all(entry["platform"] == "terra" for entry in unsupported.values())
    assert all(entry["evaluated_at"] == "2026-07-21" for entry in unsupported.values())
    assert "tool-use workflow" in unsupported["terra-t4-qwen25-coder-7b-awq"]["reason"]
    assert "compute capability 8.0" in unsupported["terra-4xt4-gpt-oss-120b"]["reason"]


def test_gpu_compatibility_records_inconclusive_carina_attempts() -> None:
    with (_root() / "images/gpu/compatibility.toml").open("rb") as file:
        matrix = tomllib.load(file)

    inconclusive = {
        entry["configuration_id"]: entry for entry in matrix["inconclusive_configurations"]
    }
    assert inconclusive["carina-2xl40s-gpt-oss-120b"]["evaluated_at"] == "2026-07-22"
    assert inconclusive["carina-2xl40s-qwen3-coder-next-fp8"]["evaluated_at"] == ("2026-07-22")


def test_gpu_compatibility_retains_expired_qualifications_as_history() -> None:
    with (_root() / "images/gpu/compatibility.toml").open("rb") as file:
        matrix = tomllib.load(file)

    historical = {entry["configuration_id"]: entry for entry in matrix["historical_configurations"]}
    carina = historical["carina-l40s-qwen3-coder-30b-fp8"]
    assert carina["vllm_version"] == "0.25.1+cu129"
    assert "current packaged runtime" in carina["reason"]
    terra = historical["terra-2xt4-qwen3-coder-30b-awq"]
    assert terra["context_window"] == 18_432
    assert "32,768-token minimum" in terra["reason"]


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("model_revision", "main", "immutable commit"),
        ("evaluated_at", "July 22, 2026", "ISO date"),
    ],
)
def test_gpu_compatibility_rejects_ambiguous_attempt_evidence(
    field: str,
    value: str,
    message: str,
) -> None:
    verifier = _module(
        f"gpu_compatibility_{field}",
        _root() / "deploy/verify_gpu_compatibility.py",
    )
    attempt = {
        "configuration_id": "carina-attempt",
        "platform": "carina",
        "gpu_model": "NVIDIA L40S",
        "gpu_count": 2,
        "model_repository": "example/model",
        "model_revision": "0" * 40,
        "vllm_version": "0.25.1+cu129",
        "evaluated_at": "2026-07-22",
        "evidence": "https://example.com/evidence",
        "reason": "The bounded qualification did not complete.",
        field: value,
    }

    with pytest.raises(verifier.CompatibilityError, match=message):
        verifier._verify_nonselectable_configurations(
            [attempt],
            label="inconclusive",
            seen_ids=set(),
        )


def test_gpu_compatibility_rejects_an_empty_selectable_configuration_set(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    verifier = _module(
        "gpu_compatibility_missing_configuration",
        _root() / "deploy/verify_gpu_compatibility.py",
    )
    with (_root() / "images/gpu/compatibility.toml").open("rb") as file:
        matrix = tomllib.load(file)
    with (_root() / "images/generic/local-runtime/snapshots.toml").open("rb") as file:
        catalog = tomllib.load(file)
    matrix["configurations"].clear()

    monkeypatch.setattr(verifier, "_verify_runtime_lock", lambda _root, _runtime: None)
    monkeypatch.setattr(
        verifier,
        "_toml",
        lambda path: matrix if path.name == "compatibility.toml" else catalog,
    )

    with pytest.raises(verifier.CompatibilityError, match="has no configurations"):
        verifier.verify_repository(_root())


def test_gpu_qualification_context_can_be_bounded_by_platform_memory() -> None:
    verifier = _module(
        "gpu_compatibility_verifier",
        _root() / "deploy/verify_gpu_compatibility.py",
    )
    loader = _module(
        "gpu_qualification_config_bounded_context",
        _root() / "images/gpu/qualification_config.py",
    )
    resolved = loader.load_configuration(
        _root() / "images/gpu/compatibility.toml",
        "carina-2xl40s-muse-glimmer-30b-bf16",
    )
    with (_root() / "images/generic/local-runtime/snapshots.toml").open("rb") as file:
        snapshot = tomllib.load(file)["snapshots"][resolved["configuration"]["model_snapshot"]]

    verifier._verify_configuration(
        resolved["configuration"],
        snapshot,
        resolved["runtime"],
    )

    invalid = {
        **resolved["configuration"],
        "context_window": snapshot["maximum_context_window"] + 1,
    }
    with pytest.raises(verifier.CompatibilityError, match="within model capacity"):
        verifier._verify_configuration(invalid, snapshot, resolved["runtime"])

    invalid_eager = {**resolved["configuration"], "enforce_eager": "true"}
    with pytest.raises(verifier.CompatibilityError, match="must be a boolean"):
        verifier._verify_configuration(invalid_eager, snapshot, resolved["runtime"])
