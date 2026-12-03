# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""Verify and summarize one real-model Heartwood coding-agent acceptance run."""

from __future__ import annotations

import argparse
import json
import os
import tomllib
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

from heartwood.audit import AuditLog
from heartwood.gateway import (
    GpuDevice,
    managed_inference_client,
    managed_model_token_budgets,
    minimum_compute_capability_for_model,
)
from heartwood.gateway._gateway import _served_model_context
from heartwood.session import SessionEvent

_TEST_ID = "heartwood.coding-agent-e2e.v1"
_REQUIRED_EVENT_KINDS = {
    "confirmation.requested",
    "confirmation.resolved",
    "model_call.decision.recorded",
    "tool.execution.recorded",
    "tool_call.proposed",
}


def probe_runtime_inference(env: Mapping[str, str]) -> dict[str, object]:
    """Check short inference and record the window exposed by the GPU server."""
    model_id = env["HEARTWOOD_MANAGED_MODEL_ALIAS"]
    with managed_inference_client(env, timeout=300) as client:
        if "HEARTWOOD_GPU_CONFIGURATION_ID" in env:
            response = client.get("models")
            response.raise_for_status()
            context = _served_model_context(response.json(), model_id)
            if context is None:
                raise ValueError(f"GPU runtime did not report a context window for {model_id}")
        else:
            context = int(env["HEARTWOOD_LOCAL_MODEL_CONTEXT"])
        response = client.post(
            "chat/completions",
            json={
                "model": model_id,
                "messages": [{"role": "user", "content": "Reply briefly that inference is ready."}],
                "max_tokens": 256,
                "temperature": 0,
            },
        )
        response.raise_for_status()
        result = response.json()
    message = result["choices"][0]["message"]
    content = message.get("content") or message.get("reasoning_content")
    if not isinstance(content, str) or not content.strip():
        raise ValueError("direct model inference returned no content")
    return {
        "content_nonempty": True,
        "model": result.get("model"),
        "runtime_context_window": context,
    }


def verify_run(
    *,
    events_path: Path,
    audit_path: Path,
    artifact_path: Path,
    replay_path: Path,
    inference_path: Path,
) -> dict[str, object]:
    """Validate the complete acceptance contract and return its evidence summary."""
    events = tuple(
        SessionEvent.model_validate_json(line)
        for line in events_path.read_text(encoding="utf-8").splitlines()
        if line
    )
    if not events:
        raise ValueError("coding-agent session has no events")
    if [event.sequence for event in events] != list(range(len(events))):
        raise ValueError("coding-agent session event sequence is not contiguous")
    kinds = {str(event.kind) for event in events}
    missing = sorted(_REQUIRED_EVENT_KINDS - kinds)
    if missing:
        raise ValueError(f"coding-agent session is missing events: {', '.join(missing)}")
    errors = [
        str(event.payload.get("reason", "unknown"))
        for event in events
        if event.kind == "error.recorded"
    ]
    if errors:
        raise ValueError(f"coding-agent session recorded errors: {errors}")

    requested = {
        str(request["tool_call_id"])
        for event in events
        if event.kind == "confirmation.requested"
        and (request := _mapping(event.payload.get("request")))
        and "tool_call_id" in request
    }
    resolved = {
        str(event.payload.get("tool_call_id"))
        for event in events
        if event.kind == "confirmation.resolved"
    }
    if requested != resolved:
        raise ValueError("coding-agent session has unresolved or unmatched approvals")
    decisions = {
        str(event.payload.get("decision"))
        for event in events
        if event.kind == "confirmation.resolved"
    }
    if decisions != {"approved", "denied"}:
        raise ValueError(
            "coding-agent qualification must record one approved and one denied action set: "
            f"{sorted(decisions)}"
        )

    tool_executions = [event for event in events if event.kind == "tool.execution.recorded"]
    terminal_executions = [
        event for event in tool_executions if event.payload.get("tool_name") == "terminal"
    ]
    if not 1 <= len(tool_executions) <= 3:
        raise ValueError("coding-agent session must have one to three tool executions")
    if not 1 <= len(terminal_executions) <= 3:
        raise ValueError("coding-agent session must execute the terminal tool")
    if any(not isinstance(event.payload.get("exit_code"), int) for event in tool_executions):
        raise ValueError("coding-agent tool execution has no valid exit code")
    if any(event.payload["exit_code"] != 0 for event in tool_executions):
        raise ValueError("coding-agent tool execution failed")
    completed_with_message = any(
        event.kind == "agent_message.emitted"
        and isinstance(event.payload.get("content"), str)
        and bool(str(event.payload["content"]).strip())
        for event in events
    )
    completed_with_finish = any(
        event.payload.get("tool_name") == "finish" and event.payload.get("exit_code") == 0
        for event in tool_executions
    )
    if not completed_with_message and not completed_with_finish:
        raise ValueError("coding-agent session has no successful completion action or message")

    routes = [
        decision.get("decision")
        for event in events
        if event.kind == "model_call.decision.recorded"
        and (decision := _mapping(event.payload.get("decision")))
    ]
    if not routes or set(routes) != {"allow"}:
        raise ValueError(f"coding-agent model route was not consistently allowed: {routes}")
    review_modes = {
        profile.get("action_review_mode")
        for event in events
        if event.kind == "model_call.decision.recorded"
        and (profile := _mapping(event.payload.get("model_profile")))
    }
    if review_modes != {"review-all"}:
        raise ValueError(f"coding-agent session used unexpected review modes: {review_modes}")

    cohort = json.loads(artifact_path.read_text(encoding="utf-8"))
    summary = cohort["summary"]
    expected_summary = {
        "source_participant_count": 24,
        "participant_count": 20,
        "source_condition_occurrence_count": 39,
        "condition_occurrence_count": 35,
    }
    observed_summary = {key: summary.get(key) for key in expected_summary}
    if observed_summary != expected_summary:
        raise ValueError(f"coding-agent artifact is incorrect: {observed_summary}")
    if cohort["quality_checks"].get("aggregate_only_output") is not True:
        raise ValueError("coding-agent artifact contains row-level output")
    if cohort["export_guard"].get("exportable") is not True:
        raise ValueError("coding-agent artifact unexpectedly failed its count floor")
    if not artifact_path.read_bytes().endswith(b"\n"):
        raise ValueError("coding-agent artifact does not end with a newline")
    exact_path = artifact_path.with_name("heartwood-exact-output.txt")
    if not exact_path.is_file() or exact_path.read_bytes() != b"heartwood-agent-exact-ok":
        raise ValueError("coding-agent exact-content artifact is incorrect")
    rejected_path = artifact_path.with_name("heartwood-rejected-output.txt")
    if rejected_path.exists():
        raise ValueError("coding-agent rejected action modified the project")

    inference = json.loads(inference_path.read_text(encoding="utf-8"))
    if inference.get("content_nonempty") is not True:
        raise ValueError("direct model inference did not return content")
    context = inference.get("runtime_context_window")
    if type(context) is not int:
        raise ValueError("qualification has no configured runtime context")
    expected_input, expected_output = managed_model_token_budgets(context)
    agent_states = list(events_path.parent.glob("openhands/*/base_state.json"))
    if len(agent_states) != 1:
        raise ValueError("qualification requires one persisted OpenHands agent for the session")
    state = _mapping(json.loads(agent_states[0].read_text(encoding="utf-8")))
    llm = _mapping(_mapping(state.get("agent")).get("llm"))
    if (llm.get("max_input_tokens"), llm.get("max_output_tokens")) != (
        expected_input,
        expected_output,
    ):
        raise ValueError("effective agent token limits do not match the managed runtime budget")
    native_tool_calling = llm.get("native_tool_calling")
    if type(native_tool_calling) is not bool:
        raise ValueError("qualification has no effective agent tool mode")

    replay = replay_path.read_text(encoding="utf-8")
    replay_markers = {
        "approved action set": "Action set approved",
        "rejected action set": "Action set rejected",
        "terminal completion": "terminal completed",
        "terminal action": "[Succeeded] Model-proposed command: $",
    }
    missing_replay_markers = sorted(
        label for label, marker in replay_markers.items() if marker not in replay
    )
    if missing_replay_markers:
        raise ValueError(
            "fresh-process replay is missing projection markers: "
            f"{', '.join(missing_replay_markers)}"
        )

    audit = AuditLog(audit_path)
    audit_events = audit.read()
    audit.verify(audit_events)
    if len(audit_events) != len(events):
        raise ValueError("audit export and replay event counts disagree")
    if [event.event_type for event in audit_events] != [str(event.kind) for event in events]:
        raise ValueError("audit export and replay event kinds disagree")
    audit_text = audit_path.read_text(encoding="utf-8")
    for sensitive_value in (
        str(artifact_path.resolve().parent),
        "target-condition-concept-id",
        "Call the terminal tool",
        "heartwood-agent-exact-ok",
        "this-action-must-remain-rejected",
    ):
        if sensitive_value in audit_text:
            raise ValueError("audit export contains unsanitized task content")

    return {
        "event_count": len(events),
        "audit_event_count": len(audit_events),
        "tool_execution_count": len(tool_executions),
        "agent_token_limits": {
            "runtime_context_window": context,
            "max_input_tokens": expected_input,
            "max_output_tokens": expected_output,
        },
        "agent_tool_mode": (
            "openhands-native" if native_tool_calling else "openhands-prompt-conversion"
        ),
        "checks": {
            "model_loaded_and_inferred": True,
            "tool_call_proposed": True,
            "grouped_approval_recorded": True,
            "grouped_rejection_recorded": True,
            "file_modified_and_verified": True,
            "exact_content_verified": True,
            "fresh_process_replay_verified": True,
            "audit_export_verified": True,
        },
    }


def _mapping(value: object) -> dict[str, Any]:
    return cast(dict[str, Any], value) if isinstance(value, dict) else {}


def _configuration(root: Path, configuration_id: str) -> dict[str, Any]:
    matrix_path = Path(
        os.environ.get(
            "HEARTWOOD_GPU_COMPATIBILITY_MATRIX",
            root / "images/gpu/compatibility.toml",
        )
    )
    with matrix_path.open("rb") as file:
        matrix = tomllib.load(file)
    for item in matrix.get("configurations", []):
        if isinstance(item, dict) and item.get("configuration_id") == configuration_id:
            return item
    raise ValueError(f"unknown GPU qualification configuration: {configuration_id}")


def verify_gpu_inventory(configuration: dict[str, Any], runtime: dict[str, Any]) -> None:
    """Check the exact CUDA-visible devices against the requested hardware row."""
    devices = runtime.get("visible_gpus")
    if not isinstance(devices, list) or len(devices) != configuration["gpu_count"]:
        raise ValueError("observed CUDA-visible GPU count differs from the qualification row")
    expected_name = configuration["gpu_model"].casefold().removeprefix("nvidia ")
    minimum_memory = configuration["minimum_gpu_memory_bytes"]
    minimum_capability = minimum_compute_capability_for_model(
        model_id=configuration["model_snapshot"], precision=configuration["precision"]
    )
    for ordinal, raw_device in enumerate(devices):
        device = _mapping(raw_device)
        name = device.get("name")
        memory = device.get("total_memory_bytes")
        capability = device.get("compute_capability")
        if not isinstance(name, str) or name.casefold().removeprefix("nvidia ") != expected_name:
            raise ValueError("observed CUDA-visible GPU name differs from the qualification row")
        if type(memory) is not int or memory < minimum_memory:
            raise ValueError("observed per-device GPU memory is below the qualification minimum")
        if (
            not isinstance(capability, list)
            or len(capability) != 2
            or any(type(part) is not int for part in capability)
        ):
            raise ValueError("qualification requires an observed GPU compute capability")
        major, minor = capability
        observed = GpuDevice(
            index=ordinal,
            name=name,
            total_memory_bytes=memory,
            free_memory_bytes=0,
            driver_version=str(runtime.get("driver_version", "")),
            compute_capability=(major, minor),
        )
        if issue := observed.modern_vllm_issue:
            raise ValueError(issue)
        if minimum_capability is not None and (major, minor) < minimum_capability:
            raise ValueError("observed GPU compute capability is below the model minimum")


def _report(summary: dict[str, object], root: Path) -> dict[str, object]:
    configuration_id = os.environ.get("HEARTWOOD_GPU_CONFIGURATION_ID")
    configuration = _configuration(root, configuration_id) if configuration_id is not None else None
    limits = _mapping(summary.get("agent_token_limits"))
    if configuration is not None:
        if limits.get("runtime_context_window") != configuration.get("context_window"):
            raise ValueError("served runtime context differs from the GPU qualification row")
        if summary.get("agent_tool_mode") != configuration.get("agent_tool_mode"):
            raise ValueError("effective agent tool mode differs from the GPU qualification row")
    runtime_metadata_path = os.environ.get("HEARTWOOD_QUALIFICATION_RUNTIME_METADATA")
    runtime_metadata = (
        json.loads(Path(runtime_metadata_path).read_text(encoding="utf-8"))
        if runtime_metadata_path
        else {}
    )
    if configuration is not None:
        verify_gpu_inventory(configuration, _mapping(runtime_metadata))
    return {
        "schema_version": "heartwood.coding-agent-qualification.v1",
        "qualification_test": _TEST_ID,
        "status": "passed",
        "recorded_at": datetime.now(UTC).replace(microsecond=0).isoformat(),
        "evidence_scope": "hardware" if configuration is not None else "runtime",
        "target_platform": None if configuration is None else configuration.get("platform"),
        "configuration_id": configuration_id,
        "configuration": configuration,
        "runtime": runtime_metadata,
        "model": {
            "repository": os.environ.get("HEARTWOOD_QUALIFICATION_MODEL_REPOSITORY"),
            "revision": os.environ.get("HEARTWOOD_QUALIFICATION_MODEL_REVISION"),
            "runtime_profile": os.environ.get("HEARTWOOD_LOCAL_RUNTIME_PROFILE"),
        },
        **summary,
    }


def main() -> int:
    """Run acceptance checks and write a portable qualification record."""
    parser = argparse.ArgumentParser()
    parser.add_argument("--events", type=Path, required=True)
    parser.add_argument("--audit", type=Path, required=True)
    parser.add_argument("--artifact", type=Path, required=True)
    parser.add_argument("--replay", type=Path, required=True)
    parser.add_argument("--inference", type=Path, required=True)
    parser.add_argument("--report", type=Path, required=True)
    parser.add_argument("--root", type=Path, required=True)
    args = parser.parse_args()
    summary = verify_run(
        events_path=args.events,
        audit_path=args.audit,
        artifact_path=args.artifact,
        replay_path=args.replay,
        inference_path=args.inference,
    )
    report = _report(summary, args.root.resolve())
    args.report.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    args.report.chmod(0o600)
    print(f"Heartwood coding-agent qualification passed: {args.report}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
