#!/usr/bin/env bash
# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

set -euo pipefail

if ! command -v jq >/dev/null; then
  echo "Heartwood runtime requires jq for agent JSON inspection" >&2
  exit 69
fi

project="${HEARTWOOD_SMOKE_PROJECT:-/tmp/heartwood-offline-project}"
session_id="${HEARTWOOD_SESSION_ID:-session-offline-stack}"
rejected_session_id="${session_id}-rejected"
automatic_session_id="${session_id}-automatic"
risky_session_id="${session_id}-risky"
request_log="${HEARTWOOD_MODEL_REQUEST_LOG:-/tmp/heartwood-local-model-requests.jsonl}"
audit_copy="${HEARTWOOD_AUDIT_EXPORT:-/tmp/heartwood-audit-export.jsonl}"
transcript="${HEARTWOOD_TRANSCRIPT:-/tmp/heartwood-offline-transcript.txt}"
automatic_transcript="${HEARTWOOD_AUTOMATIC_TRANSCRIPT:-/tmp/heartwood-automatic-transcript.txt}"
risky_transcript="${HEARTWOOD_RISKY_TRANSCRIPT:-/tmp/heartwood-risky-transcript.txt}"
heartwood_python="${HEARTWOOD_PYTHON:-python}"
script_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
runtime_root="$(cd "${script_dir}/../../.." && pwd)"

export HEARTWOOD_SESSION_ID="${session_id}"
export HEARTWOOD_MODEL_REQUEST_LOG="${request_log}"
export HEARTWOOD_RUNTIME_ROOT="${runtime_root}"
export HEARTWOOD_UNUSED_MODEL_API_KEY="synthetic-unused-model-key"
export LITELLM_LOCAL_MODEL_COST_MAP="True"
export OPENHANDS_SUPPRESS_BANNER="1"
export HEARTWOOD_LOCAL_MODEL_CONTEXT=32768

if [[ -z "${HEARTWOOD_LOCAL_RUNTIME_SOCKET:-}" ]]; then
  mkdir -p "${project}"
  export HEARTWOOD_LOCAL_RUNTIME_PROFILE=stub-unix
  exec "${heartwood_python}" "${script_dir}/qualify_runtime.py" \
    --project "${project}" --log "${request_log}.runtime.log" \
    --runtime "${script_dir}/start_local_runtime.sh" -- bash "${BASH_SOURCE[0]}"
fi

rm -rf "${project}"
rm -f "${request_log}" "${audit_copy}" "${transcript}" \
  "${automatic_transcript}" "${risky_transcript}"
mkdir -p "${project}/input"
cp "${runtime_root}/fixtures/synthetic/omop-like/"*.csv \
  "${project}/input/"
cd "${project}"
printf '.heartwood/\n' > .gitignore
git init >/dev/null
git config user.email heartwood@example.invalid
git config user.name "Heartwood Test"
git add .gitignore input
git -c commit.gpgsign=false commit -m "Synthetic inputs" >/dev/null

heartwood models refresh heartwood | tee -a "${transcript}"
heartwood models connect heartwood heartwood-managed-runtime \
  | tee -a "${transcript}"
heartwood models add inactive-smoke \
  --model openai/heartwood-inactive-runtime \
  --base-url http://127.0.0.1:8765/v1 \
  --policy-endpoint http://127.0.0.1:8765/v1/chat/completions \
  --credential-kind environment \
  --api-key-env HEARTWOOD_UNUSED_MODEL_API_KEY | tee -a "${transcript}"
heartwood models validate heartwood | tee -a "${transcript}"
heartwood --session-id "${session_id}" \
  --prompt "Build the synthetic target-condition cohort for concept 201826 with the repository-verified cohort Skill. Use the localized OMOP reference tables, minimum age 18, aggregate count floor 20, and write cohort-summary.json. Report the cohort definition and quality checks without row-level values." \
  | tee -a "${transcript}"
heartwood --session-id "${session_id}" allow | tee -a "${transcript}"
heartwood --session-id "${session_id}" allow | tee -a "${transcript}"
heartwood --session-id "${rejected_session_id}" \
  --prompt "Propose the bounded synthetic action for rejection." | tee -a "${transcript}"
heartwood --session-id "${rejected_session_id}" reject | tee -a "${transcript}"
heartwood --session-id "${automatic_session_id}" \
  --prompt "Run the bounded low-risk automatic integration check." \
  | tee "${automatic_transcript}" | tee -a "${transcript}"
heartwood --session-id "${automatic_session_id}" allow \
  | tee -a "${automatic_transcript}" | tee -a "${transcript}"
heartwood --session-id "${risky_session_id}" \
  --prompt "Propose the medium-risk network check for review." \
  | tee "${risky_transcript}" | tee -a "${transcript}"
heartwood --session-id "${risky_session_id}" reject \
  | tee -a "${risky_transcript}" | tee -a "${transcript}"
heartwood --session-id "${session_id}" audit export \
  --output "${audit_copy}" | tee -a "${transcript}"
heartwood files list | tee -a "${transcript}"
heartwood files show cohort-summary.json | tee -a "${transcript}"
heartwood --session-id "${session_id}" changes | tee -a "${transcript}"
heartwood --session-id "${session_id}" changes cohort-summary.json \
  | tee -a "${transcript}"

"${heartwood_python}" - <<'PY'
from pathlib import Path

from heartwood.gateway import ProjectContext, SessionGateway
from heartwood.gateway._skill_settings import load_verified_skills

# Use the gateway's own selection so the installed bundled Skills are checked against the pin.
gateway = SessionGateway(project=ProjectContext(Path.cwd()))
try:
    selected = gateway.skill_manager.active_skill_manifests()
    names = {skill.name for skill in load_verified_skills(selected)}
finally:
    gateway.stop()
expected = {"aggregate-export", "baseline-model", "omop-cohort-summary", "workload-prediction"}
if names != expected:
    raise SystemExit(f"verified Skills were not selected for OpenHands: {sorted(names)}")
PY

test -s "${request_log}"
grep -q '"path": "/v1/chat/completions"' "${request_log}"
grep -q "Policy: allow" "${transcript}"
grep -q "build the aggregate synthetic target-condition cohort" "${transcript}"
grep -q "as one OpenHands action set" "${transcript}"
grep -q "Allow the complete set once: /allow" "${transcript}"
grep -q "Action set approved" "${transcript}"
grep -q "Research Planner: Complete" "${transcript}"
grep -Fq '[Succeeded] Model-proposed command: $' "${transcript}"
grep -q "Action set rejected" "${transcript}"
grep -q "Agent: The synthetic target-condition cohort summary is ready for review." "${transcript}"
grep -q "Project files · ." "${transcript}"
grep -q "File · cohort-summary.json · available" "${transcript}"
grep -q "Project changes · Git" "${transcript}"
grep -q "A  cohort-summary.json" "${transcript}"
grep -q "Change · cohort-summary.json · available" "${transcript}"
grep -Fq '[Succeeded] Model-proposed command: $' "${automatic_transcript}"
grep -q "as one OpenHands action set" "${automatic_transcript}"
grep -q "run a medium-risk network command" "${risky_transcript}"
grep -q "Terminal Command · Advisory Medium Risk" "${risky_transcript}"
grep -q "as one OpenHands action set" "${risky_transcript}"
grep -q "Reject the complete set: /reject" "${risky_transcript}"
grep -q "Action set rejected" "${risky_transcript}"
"${heartwood_python}" - <<'PY'
import json
import os
from pathlib import Path

workspace = Path.cwd() / ".heartwood" / "sessions"
base_session_id = os.environ.get("HEARTWOOD_SESSION_ID", "session-offline-stack")
session_id = base_session_id + "-automatic"
events = [
    json.loads(line)
    for line in (workspace / session_id / "events.jsonl").read_text(encoding="utf-8").splitlines()
]
kinds = {event["kind"] for event in events}
if not {"confirmation.requested", "approval.recorded"}.issubset(kinds):
    raise SystemExit("low-risk hint bypassed action review")
if not {"tool_call.proposed", "tool.execution.recorded"}.issubset(kinds):
    raise SystemExit(f"low-risk automatic session is incomplete: {sorted(kinds)}")
approved_events = [
    json.loads(line)
    for line in (workspace / base_session_id / "events.jsonl")
    .read_text(encoding="utf-8")
    .splitlines()
]
executions = [
    event["payload"]
    for event in approved_events + events
    if event["kind"] == "tool.execution.recorded"
]
tool_names = [execution.get("tool_name") for execution in executions]
if (
    len(executions) != 4
    or tool_names.count("task") != 1
    or tool_names.count("terminal") != 3
    or any(execution.get("exit_code") != 0 for execution in executions)
):
    raise SystemExit(f"unexpected tool execution records: {executions}")
decision = next(event for event in events if event["kind"] == "model_call.decision.recorded")
if decision["payload"]["model_profile"]["action_review_mode"] != "review-all":
    raise SystemExit("action confirmation mode was not recorded")
PY
"${heartwood_python}" - <<'PY'
import json
import os
from pathlib import Path

project = Path.cwd()
workspace = project / ".heartwood" / "sessions"
session_id = os.environ.get("HEARTWOOD_SESSION_ID", "session-offline-stack")
artifact = project / "cohort-summary.json"
payload = json.loads(artifact.read_text(encoding="utf-8"))
summary = payload["summary"]
checks = payload["quality_checks"]
if summary["source_participant_count"] != 24 or summary["participant_count"] != 20:
    raise SystemExit(f"unexpected reference cohort summary: {summary}")
if summary["source_condition_occurrence_count"] != 39:
    raise SystemExit(f"unexpected source condition count: {summary}")
if summary["condition_occurrence_count"] != 35:
    raise SystemExit(f"unexpected reference condition count: {summary}")
if not all(checks.values()):
    raise SystemExit(f"reference analysis failed quality checks: {checks}")
if checks["aggregate_only_output"] is not True or not payload["export_guard"]["exportable"]:
    raise SystemExit("reference analysis violated aggregate output expectations")
PY
test -s "${audit_copy}"
if grep -Fq "Plan the supplied synthetic target-condition cohort workflow" "${audit_copy}" \
  || grep -Fq "SPECIALIST REVIEW COMPLETE" "${audit_copy}"; then
  echo "specialist prompt or result leaked into the audit export" >&2
  exit 1
fi
heartwood actions | tee -a "${transcript}"
"${heartwood_python}" "${runtime_root}/images/generic/scripts/terra_jupyter_demo_smoke.py" \
  | tee -a "${transcript}"
grep -q "Terra-style Jupyter demo smoke: ok" "${transcript}"
