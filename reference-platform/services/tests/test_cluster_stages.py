# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""The stage runner of the cluster tests, against the stages of the qualification workflow."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

import pytest
import run_stage
import yaml

_ROOT = Path(__file__).resolve().parents[3]
_WORKFLOW = _ROOT / ".github" / "workflows" / "kubernetes-qualification.yml"


def _workflow() -> dict[str, str]:
    workflow = yaml.safe_load(_WORKFLOW.read_text(encoding="utf-8"))
    environment = workflow["jobs"]["cluster"]["env"]
    assert isinstance(environment, dict)
    return {key: str(value) for key, value in environment.items()}


def _arguments(stage: str) -> list[list[str]]:
    return [list(unit.arguments) for unit in run_stage.units(stage)]


def test_the_platform_stage_runs_every_file_that_the_workflow_does_not_ignore() -> None:
    words = _workflow()["PLATFORM_TESTS"].split()
    assert words[0] == "../tests/cluster"
    ignored = {word.removeprefix("--ignore=../tests/cluster/") for word in words[1:]}
    every = {path.name for path in run_stage._TESTS.glob("test_*.py")}
    assert set(run_stage.platform_files()) == every - ignored
    assert _arguments("platform") == [
        [f"../tests/cluster/{name}"] for name in sorted(every - ignored)
    ]


def test_the_other_stages_run_the_tests_of_the_workflow() -> None:
    environment = _workflow()
    local_route = environment["LOCAL_ROUTE_TEST"].strip()
    batch = environment["BATCH_RECONCILIATION_TEST"].strip()
    hosted = environment["HOSTED_TESTS"].split()
    assert [arguments[0] for arguments in _arguments("hosted")] == hosted
    assert ["-k", f"not {local_route.split('::')[-1]}"] in [
        arguments[1:] for arguments in _arguments("hosted")
    ]
    assert _arguments("hosted-local-route") == [[local_route]]
    assert _arguments("end-to-end") == [[environment["END_TO_END_TESTS"].strip()], [batch]]
    gateways = _arguments("gateways")
    assert [arguments[0] for arguments in gateways] == environment["GATEWAYS_TESTS"].split()
    assert gateways[-1][1:] == ["--deselect", batch.removeprefix("../")]
    assert _arguments("identity-provider") == [["../tests/cluster/test_identity_provider.py"]]
    assert _arguments("suspend") == [[test] for test in environment["SUSPEND_TESTS"].split()]
    # The workflow runs the two phases of the restore test around its copy of the state.
    restore = environment["RESTORE_TESTS"].strip()
    workflow = _WORKFLOW.read_text(encoding="utf-8")
    for phase in ("seed", "verify"):
        assert _arguments(f"restore-{phase}") == [[restore, "--restore-phase", phase]]
        assert f'"${{RESTORE_TESTS}}" --restore-phase {phase}' in workflow
    observed = _WORKFLOW.read_text(encoding="utf-8")
    (worker,) = _arguments("worker")
    assert all(test in observed for test in worker)


def _options() -> argparse.Namespace:
    return argparse.Namespace(
        cluster_context="gke_project_zone_cluster",
        cluster_profile="gke",
        staging_image="registry.example.test/worker@sha256:" + "0" * 64,
        time_limit=30,
        wrapper=None,
        suspend_command=None,
        resume_command=None,
        restore_record=None,
        restore_stores_only=False,
    )


def test_each_process_names_the_cluster_and_writes_its_own_report(tmp_path: Path) -> None:
    options = _options()
    options.wrapper = "/usr/local/bin/with-credentials"
    unit = run_stage.Unit("test_example", ("../tests/cluster/test_example.py",))
    command = run_stage.command(unit, options, tmp_path)
    assert command[:4] == [options.wrapper, sys.executable, "-m", "pytest"]
    text = " ".join(command)
    assert "--cluster-context gke_project_zone_cluster --cluster-profile gke" in text
    assert f"--staging-image {options.staging_image}" in text
    assert f"--junitxml {tmp_path / 'test_example.xml'}" in text
    assert "--suspend-command" not in command


def test_the_node_removal_commands_reach_each_process(tmp_path: Path) -> None:
    options = _options()
    options.suspend_command = "python3 gke_deployment.py suspend --project synthetic --yes"
    options.resume_command = "python3 gke_deployment.py resume --project synthetic --yes"
    unit = run_stage.Unit("test_suspend_resume", ("../tests/cluster/test_suspend_resume.py",))
    command = run_stage.command(unit, options, tmp_path)
    assert command[command.index("--suspend-command") + 1] == options.suspend_command
    assert command[command.index("--resume-command") + 1] == options.resume_command


@pytest.mark.parametrize(
    ("program", "outcome", "status"),
    [
        ("print('passed')", "passed", 0),
        ("import sys; sys.exit(1)", "failed (1)", 1),
        ("import sys; sys.exit(5)", "no tests", 1),
        ("import time; time.sleep(60)", "time limit", 1),
    ],
)
def test_the_stage_fails_unless_every_file_passes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, program: str, outcome: str, status: int
) -> None:
    monkeypatch.setattr(run_stage, "command", lambda *_: [sys.executable, "-c", program])
    monkeypatch.setattr(
        run_stage, "units", lambda _: [run_stage.Unit("test_example", ("example",))]
    )
    output = tmp_path / "results"
    arguments = ["end-to-end", "--cluster-context", "context", "--output", str(output)]
    assert run_stage.main([*arguments, "--time-limit", "2"]) == status
    summary = (output / "summary.txt").read_text(encoding="utf-8")
    assert summary.startswith("test_example")
    assert summary.rstrip().endswith(outcome)
    assert (output / "test_example.log").exists()
    if outcome == "time limit":
        assert "TIME LIMIT" in (output / "test_example.log").read_text(encoding="utf-8")


def test_the_record_of_the_restore_test_reaches_each_process(tmp_path: Path) -> None:
    options = _options()
    options.restore_record = "/tmp/restore-record.json"
    options.restore_stores_only = True
    (unit,) = run_stage.units("restore-verify")
    command = run_stage.command(unit, options, tmp_path)
    assert command[command.index("--restore-phase") + 1] == "verify"
    assert command[command.index("--restore-record") + 1] == options.restore_record
    assert "--restore-stores-only" in command
    assert f"--junitxml {tmp_path / 'test_restore_verify.xml'}" in " ".join(command)


def test_an_unknown_stage_is_refused() -> None:
    with pytest.raises(ValueError, match="unknown stage"):
        run_stage.units("everything")
