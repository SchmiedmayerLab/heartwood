# This source file is part of the Heartwood open-source project
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
# SPDX-License-Identifier: MIT

from __future__ import annotations

import argparse
import importlib.util
import io
import json
import subprocess
import tarfile
from pathlib import Path
from types import ModuleType

import pytest

_WAIT_FOR_GATEWAY = [
    "kubectl",
    "--context",
    "kind-test",
    "wait",
    "--namespace",
    "heartwood-sessions",
    "--for=condition=Ready",
    "--timeout=300s",
    "pod/hw-gw-test",
]


_SCHEDULING_EVENTS = [
    "kubectl", "--context", "kind-test", "get", "events", "--namespace", "test-session",
    "--request-timeout=5s", "--field-selector=reason=FailedScheduling", "--output=json",
]  # fmt: skip


@pytest.fixture
def qualifier(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    script = Path(__file__).resolve().parents[1] / "qualify-kubernetes-worker.py"
    monkeypatch.syspath_prepend(str(script.parent))
    spec = importlib.util.spec_from_file_location(script.stem, script)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "_native", lambda: None)
    return module


@pytest.mark.parametrize(
    ("launch_error", "cleanup_error", "reported_error"),
    [
        pytest.param(RuntimeError, None, RuntimeError, id="lost-launch-response"),
        pytest.param(RuntimeError, ValueError, RuntimeError, id="cleanup-failure"),
        pytest.param(KeyboardInterrupt, None, KeyboardInterrupt, id="interrupted-launch"),
        pytest.param(RuntimeError, KeyboardInterrupt, RuntimeError, id="interrupted-cleanup"),
        pytest.param(RuntimeError, SystemExit, RuntimeError, id="exited-cleanup"),
    ],
)
def test_failed_launch_still_deletes_the_session(
    qualifier: ModuleType,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    launch_error: type[BaseException],
    cleanup_error: type[BaseException] | None,
    reported_error: type[BaseException],
) -> None:
    (tmp_path / "images.json").write_text('{"image_references": {"controller": "test-image"}}')
    events: list[str] = []

    def output(arguments: list[str], **_options: object) -> str:
        if arguments[0] == "kubectl":
            assert "--for=delete" not in arguments
            if "--wait=false" in arguments:
                events.append("remove launcher")
            if "clusterrole/hw-qualification-fixture" in arguments:
                events.append("remove cluster fixture")
        return "{}"

    def launch(_cluster: object, kind: str) -> None:
        events.append(kind)
        if kind == "session.launch":
            raise launch_error("synthetic launch failure")
        if cleanup_error is not None:
            raise cleanup_error("synthetic cleanup failure")

    monkeypatch.setattr(qualifier, "_output", output)
    monkeypatch.setattr(qualifier, "_launch", launch)
    with pytest.raises(reported_error, match="synthetic launch failure"):
        qualifier.run(argparse.Namespace(cluster="test", output=tmp_path))

    assert events == [
        "session.launch",
        "session.delete",
        "remove launcher",
        "remove cluster fixture",
    ]


@pytest.mark.parametrize("cases_failed", [False, True], ids=["passed-cases", "failed-cases"])
def test_interrupted_cleanup_propagates_after_running_cases(
    qualifier: ModuleType,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    cases_failed: bool,
) -> None:
    (tmp_path / "images.json").write_text('{"image_references": {"controller": "test-image"}}')
    archive = io.BytesIO()
    with tarfile.open(fileobj=archive, mode="w"):
        pass

    events: list[str] = []

    def launch(_cluster: object, kind: str) -> dict[str, str]:
        events.append(kind)
        if kind == "session.delete":
            raise KeyboardInterrupt("synthetic cleanup interruption")
        assert kind == "session.launch"
        return {"namespace": "test-session", "gateway_service_account": "hw-gw-test"}

    def output(arguments: list[str], **options: object) -> str:
        if arguments == _WAIT_FOR_GATEWAY:
            events.append("gateway ready")
        if arguments == _SCHEDULING_EVENTS:
            assert options["timeout"] == 10
            events.append("capture scheduling")
            return '{"items":[]}'
        return "{}"

    def run(command: list[str], **_options: object) -> subprocess.CompletedProcess[bytes]:
        returncode = int(cases_failed and "pytest" in command)
        return subprocess.CompletedProcess(command, returncode, stdout=archive.getvalue())

    monkeypatch.setattr(qualifier, "_output", output)
    monkeypatch.setattr(qualifier, "_launch", launch)
    monkeypatch.setattr(
        qualifier, "_fixture_objects", lambda *_args: events.append("create fixture")
    )
    monkeypatch.setattr(qualifier, "_cluster_record", lambda *_args: {})
    monkeypatch.setattr(qualifier.subprocess, "run", run)
    with pytest.raises(KeyboardInterrupt, match="synthetic cleanup interruption"):
        qualifier.run(argparse.Namespace(cluster="test", output=tmp_path))
    assert events == [
        "session.launch",
        "gateway ready",
        "create fixture",
        *(["capture scheduling"] if cases_failed else []),
        "session.delete",
    ]


@pytest.mark.parametrize(
    "diagnostic_error",
    [
        pytest.param(None, id="events-captured"),
        pytest.param(
            subprocess.TimeoutExpired(_SCHEDULING_EVENTS, 10, stderr="private diagnostic text"),
            id="events-timed-out",
        ),
        pytest.param(KeyboardInterrupt(), id="events-interrupted"),
        pytest.param(SystemExit(2), id="events-exited"),
    ],
)
def test_failed_gateway_wait_still_deletes_the_session(
    qualifier: ModuleType,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    diagnostic_error: BaseException | None,
) -> None:
    (tmp_path / "images.json").write_text('{"image_references": {"controller": "test-image"}}')
    events: list[str] = []
    wait_error = subprocess.CalledProcessError(1, _WAIT_FOR_GATEWAY)
    artifact = tmp_path / "worker-scheduling-events.jsonl"
    private = "synthetic private event text"
    pod = {"kind": "Pod", "namespace": "test-session", "name": "research--probe-0123456789ab"}
    event = {
        "involvedObject": pod, "reason": "FailedScheduling", "type": "Warning",
        "message": f"0/1 nodes are available: 1 Insufficient cpu. {private}",
    }  # fmt: skip

    def output(arguments: list[str], **options: object) -> str:
        if arguments == _WAIT_FOR_GATEWAY:
            events.append("gateway wait")
            raise wait_error
        if arguments == _SCHEDULING_EVENTS:
            events.append("capture scheduling")
            assert options["timeout"] == 10
            if diagnostic_error is not None:
                raise diagnostic_error
            return json.dumps(
                {"items": [event, {**event, "involvedObject": {**pod, "name": "unrelated"}}]}
            )
        if arguments[3:] == ["wait", "--for=delete", "namespace/test-session", "--timeout=300s"]:
            events.append("wait for namespace deletion")
        if "--wait=false" in arguments:
            events.append("remove launcher")
        if "clusterrole/hw-qualification-fixture" in arguments:
            events.append("remove cluster fixture")
        return "{}"

    def launch(_cluster: object, kind: str) -> dict[str, str]:
        events.append(kind)
        if kind == "session.delete":
            assert artifact.exists() is (diagnostic_error is None)
        return {"namespace": "test-session", "gateway_service_account": "hw-gw-test"}

    monkeypatch.setattr(qualifier, "_output", output)
    monkeypatch.setattr(qualifier, "_launch", launch)
    monkeypatch.setattr(
        qualifier, "_fixture_objects", lambda *_args: pytest.fail("fixture started")
    )
    with pytest.raises(subprocess.CalledProcessError) as raised:
        qualifier.run(argparse.Namespace(cluster="test", output=tmp_path))
    assert raised.value is wait_error
    assert events == [
        "session.launch",
        "gateway wait",
        "capture scheduling",
        "session.delete",
        "wait for namespace deletion",
        "remove launcher",
        "remove cluster fixture",
    ]
    if diagnostic_error is None:
        assert json.loads(artifact.read_text()) == {
            "namespace": "test-session",
            "name": "research--probe-0123456789ab",
            "type": "Warning",
            "message": "insufficient cpu",
        }
    else:
        assert capsys.readouterr().err == "Worker scheduling diagnostics unavailable\n"


@pytest.mark.parametrize(
    ("kind", "status", "body", "removed"),
    [
        pytest.param("session.delete", 404, '{"error": "no session"}', True, id="no-session"),
        pytest.param("session.delete", 404, '{"error": "other"}', False, id="other-404"),
        pytest.param("session.delete", 404, "not found", False, id="page-404"),
        pytest.param("session.delete", 403, '{"error": "no session"}', False, id="forbidden"),
        pytest.param("session.launch", 404, '{"error": "no session"}', False, id="launch-404"),
    ],
)
def test_a_missing_session_counts_as_deleted(
    qualifier: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
    status: int,
    body: str,
    removed: bool,
) -> None:
    monkeypatch.setattr(qualifier, "_call", lambda *_args: {"status": status, "body": body})
    if removed:
        assert qualifier._launch(None, kind) == {}
    else:
        with pytest.raises(RuntimeError, match=f"answered {status}"):
            qualifier._launch(None, kind)
