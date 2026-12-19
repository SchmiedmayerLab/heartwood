# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""Run one stage of the cluster tests against an installed platform, one file at a time.

Each file runs in its own pytest process with a time limit and writes its log and JUnit
report to the output directory; summary.txt lists the outcome of each file. The exit
status is non-zero when a file fails, collects no test or reaches its time limit.
--wrapper names a program that runs each pytest process, for example one that supplies
fresh cluster credentials. The stages are those of the Kubernetes Qualification workflow;
hosted-local-route is the hosted stage's last step, which needs the platform upgraded to
the local model route first. The worker stage runs the two hosted worker tests that the
workflow's worker stage runs to observe published images; the managed worker qualification
of deploy/qualify-kubernetes-worker.py, the rest of that stage, runs on its own, on GKE as
an attended run. The suspend stage updates the platform with a rollout, on kind only, and
removes every node of the cluster and adds nodes again; off kind it runs the command lines
of --suspend-command and --resume-command for that. The restore-seed stage runs the seed
phase of the restore test and writes the file of --restore-record; after the platform was
backed up and restored into a new cluster, the restore-verify stage reads that file and
checks the restored platform, with --restore-stores-only only what holds for a backup
taken at another time. Units are named after their files, so give each stage its own
output directory.

Usage: python ../tests/cluster/run_stage.py STAGE --cluster-context CONTEXT --output DIRECTORY
[--cluster-profile gke] [--staging-image IMAGE] [--time-limit SECONDS] [--wrapper PROGRAM]
[--suspend-command COMMAND --resume-command COMMAND]
[--restore-record FILE [--restore-stores-only]]
from reference-platform/services, after uv sync --locked.
"""

from __future__ import annotations

import argparse
import contextlib
import os
import signal
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

from kube import PROFILES

_TESTS = Path(__file__).resolve().parent
_SERVICES = _TESTS.parents[1] / "services"
_BATCH_RECONCILIATION = (
    "test_gateway_lifetimes.py"
    "::test_the_next_launch_reconciles_an_operation_left_submitting_before_a_new_dispatch"
)
_LOCAL_ROUTE = "test_a_stopped_local_runtime_fails_the_hosted_worker_without_fallback"
_HOSTED = ("test_hosted_recovery.py", "test_hosted_worker.py", "test_hosted_gateways.py")
_END_TO_END = ("test_end_to_end.py",)
_GATEWAYS = (
    "test_console_sign_in.py",
    "test_console_sessions.py",
    "test_platform_commands.py",
    "test_console_requests.py",
    "test_gateway_lifetimes.py",
)
_OBSERVED = (
    "test_hosted_worker.py::test_the_gateway_discovers_the_route_models_with_its_discovery_key",
    "test_hosted_worker.py::test_an_approved_tool_call_runs_in_the_worker_through_the_model_route",
)
# The update of the platform and the removal of every node, on a cluster of their own.
_SUSPEND = ("test_platform_update.py", "test_suspend_resume.py")
# The restore into a new cluster, in two phases with the backup and the restore between.
_RESTORE = ("test_restore.py",)
# The sign-in through an identity provider, on an installation with
# values-identity-provider.yaml.
_IDENTITY_PROVIDER = ("test_identity_provider.py",)
STAGES = (
    "platform",
    "hosted",
    "hosted-local-route",
    "end-to-end",
    "gateways",
    "worker",
    "identity-provider",
    "suspend",
    "restore-seed",
    "restore-verify",
)


@dataclass(frozen=True)
class Unit:
    """One pytest process: its name for the log and report, and its test arguments."""

    name: str
    arguments: tuple[str, ...]


def _path(test: str) -> str:
    return f"../tests/cluster/{test}"


def platform_files(directory: Path = _TESTS) -> list[str]:
    """The test files of the platform stage: every file that no other stage names."""
    named = {*_HOSTED, *_END_TO_END, *_GATEWAYS, *_IDENTITY_PROVIDER, *_SUSPEND, *_RESTORE}
    return sorted(path.name for path in directory.glob("test_*.py") if path.name not in named)


def units(stage: str, directory: Path = _TESTS) -> list[Unit]:
    """The pytest processes of a stage, in the order they run."""
    if stage == "platform":
        return [Unit(Path(name).stem, (_path(name),)) for name in platform_files(directory)]
    if stage == "hosted":
        return [
            Unit(
                Path(name).stem,
                (_path(name), "-k", f"not {_LOCAL_ROUTE}")
                if name == "test_hosted_worker.py"
                else (_path(name),),
            )
            for name in _HOSTED
        ]
    if stage == "hosted-local-route":
        return [
            Unit(
                "test_hosted_worker_local_route", (_path(f"test_hosted_worker.py::{_LOCAL_ROUTE}"),)
            )
        ]
    if stage == "end-to-end":
        return [
            Unit("test_end_to_end", (_path("test_end_to_end.py"),)),
            Unit("test_gateway_lifetimes", (_path(_BATCH_RECONCILIATION),)),
        ]
    if stage == "gateways":
        return [
            Unit(
                Path(name).stem,
                (_path(name), "--deselect", _path(_BATCH_RECONCILIATION).removeprefix("../"))
                if name == "test_gateway_lifetimes.py"
                else (_path(name),),
            )
            for name in _GATEWAYS
        ]
    if stage in ("identity-provider", "suspend"):
        names = _IDENTITY_PROVIDER if stage == "identity-provider" else _SUSPEND
        return [Unit(Path(name).stem, (_path(name),)) for name in names]
    if stage in ("restore-seed", "restore-verify"):
        phase = stage.removeprefix("restore-")
        return [
            Unit(f"test_restore_{phase}", (_path(name), "--restore-phase", phase))
            for name in _RESTORE
        ]
    if stage == "worker":
        return [Unit("test_hosted_worker_observed", tuple(_path(test) for test in _OBSERVED))]
    raise ValueError(f"unknown stage {stage!r}")


def command(unit: Unit, options: argparse.Namespace, output: Path) -> list[str]:
    """The command of one pytest process, run from reference-platform/services."""
    arguments = [*([options.wrapper] if options.wrapper else []), sys.executable, "-m", "pytest"]
    arguments += ["-c", "pyproject.toml", "--rootdir=..", *unit.arguments]
    arguments += ["--cluster-context", options.cluster_context]
    arguments += ["--cluster-profile", options.cluster_profile]
    if options.staging_image:
        arguments += ["--staging-image", options.staging_image]
    for option in ("suspend_command", "resume_command", "restore_record"):
        if getattr(options, option):
            arguments += [f"--{option.replace('_', '-')}", getattr(options, option)]
    if options.restore_stores_only:
        arguments.append("--restore-stores-only")
    arguments += ["-o", "junit_family=xunit1", "--junitxml", str(output / f"{unit.name}.xml")]
    arguments += ["-p", "no:cacheprovider", "-v", "--tb=short"]
    return arguments


def _stop(process: subprocess.Popen[bytes]) -> None:
    """Interrupt a pytest process, which then tears down its fixtures and writes its report.

    A further interrupt of the runner moves on to the next, harder signal.
    """
    for signum, seconds in ((signal.SIGINT, 120), (signal.SIGTERM, 30), (signal.SIGKILL, None)):
        with contextlib.suppress(ProcessLookupError):
            os.killpg(process.pid, signum)
        try:
            process.wait(timeout=seconds)
            return
        except (subprocess.TimeoutExpired, KeyboardInterrupt):
            continue


def run(unit: Unit, options: argparse.Namespace, output: Path) -> tuple[str, int]:
    """Run one unit within the time limit; return its outcome and its duration."""
    started = time.monotonic()
    with (output / f"{unit.name}.log").open("w", encoding="utf-8") as log:
        process = subprocess.Popen(
            command(unit, options, output),
            cwd=_SERVICES,
            stdout=log,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        try:
            code = process.wait(timeout=options.time_limit)
        except subprocess.TimeoutExpired:
            _stop(process)
            log.write(f"\nTIME LIMIT of {options.time_limit} seconds reached\n")
            return "time limit", round(time.monotonic() - started)
        finally:
            # Also when the runner itself is interrupted, so no test keeps changing the cluster.
            if process.poll() is None:
                _stop(process)
    # pytest exits with 0 when every test passed or was skipped, and 5 when it collected none.
    outcome = {0: "passed", 5: "no tests"}.get(code, f"failed ({code})")
    return outcome, round(time.monotonic() - started)


def main(arguments: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run one stage of the cluster tests.")
    parser.add_argument("stage", choices=STAGES)
    parser.add_argument("--cluster-context", required=True)
    parser.add_argument("--cluster-profile", choices=PROFILES, default="kind")
    parser.add_argument("--staging-image", help="an image of sessions.stagingImages")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--time-limit", type=int, default=3600, help="seconds per file")
    parser.add_argument("--wrapper", help="a program that runs each pytest process")
    parser.add_argument("--suspend-command", help="a command line that removes every node")
    parser.add_argument("--resume-command", help="a command line that adds the nodes again")
    parser.add_argument("--restore-record", help="the file of the restore test's seed phase")
    parser.add_argument(
        "--restore-stores-only",
        action="store_true",
        help="verify only what holds for a backup taken at another time than the record",
    )
    options = parser.parse_args(arguments)
    # A terminated runner stops its pytest process as an interrupted one does.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    output = options.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    failed = False
    with (output / "summary.txt").open("w", encoding="utf-8") as summary:
        for unit in units(options.stage):
            outcome, seconds = run(unit, options, output)
            line = f"{unit.name:<34} {seconds:>5}s  {outcome}"
            print(line, flush=True)
            summary.write(line + "\n")
            failed |= outcome != "passed"
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
