# This source file is part of the Heartwood open-source project
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
# SPDX-License-Identifier: MIT

from __future__ import annotations

import argparse
import importlib.util
import io
import subprocess
import tarfile
from pathlib import Path
from types import ModuleType

import pytest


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


def test_interrupted_cleanup_propagates_after_successful_run(
    qualifier: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "images.json").write_text('{"image_references": {"controller": "test-image"}}')
    archive = io.BytesIO()
    with tarfile.open(fileobj=archive, mode="w"):
        pass

    def launch(_cluster: object, kind: str) -> dict[str, str]:
        if kind == "session.delete":
            raise KeyboardInterrupt("synthetic cleanup interruption")
        assert kind == "session.launch"
        return {"namespace": "test-session"}

    def run(command: list[str], **_options: object) -> subprocess.CompletedProcess[bytes]:
        return subprocess.CompletedProcess(command, 0, stdout=archive.getvalue())

    monkeypatch.setattr(qualifier, "_output", lambda *_args, **_options: "{}")
    monkeypatch.setattr(qualifier, "_launch", launch)
    monkeypatch.setattr(qualifier, "_fixture_objects", lambda *_args: None)
    monkeypatch.setattr(qualifier, "_cluster_record", lambda *_args: {})
    monkeypatch.setattr(qualifier.subprocess, "run", run)
    with pytest.raises(KeyboardInterrupt, match="synthetic cleanup interruption"):
        qualifier.run(argparse.Namespace(cluster="test", output=tmp_path))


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
