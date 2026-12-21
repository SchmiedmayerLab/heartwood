# This source file is part of the Heartwood open-source project
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
# SPDX-License-Identifier: MIT

from __future__ import annotations

import hashlib
import importlib
import json
import subprocess
from copy import deepcopy
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest


@pytest.fixture
def producer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1]))
    module = importlib.import_module("gke_qualification")
    publication = importlib.import_module("publish_images")
    commit = "a" * 40
    record = {
        "commit": commit,
        "worker_interpreter": "/bin/python",
        "images": {
            name: {
                "repository": f"example.invalid/heartwood-{name}",
                "tag": f"sha-{commit}",
                "digest": "sha256:" + hashlib.sha256(name.encode()).hexdigest(),
            }
            for name in publication.IMAGES
        },
    }
    path = tmp_path / "published-images.json"
    module.write(path, record)
    monkeypatch.setenv("PUBLICATION_SHA256", hashlib.sha256(path.read_bytes()).hexdigest())
    monkeypatch.setenv("GITHUB_SHA", commit)
    monkeypatch.setenv("GITHUB_RUN_ID", "18")
    monkeypatch.setenv("KUBE_CONTEXT", "example")
    worker = tmp_path / "kubernetes-worker"
    refs = {
        "worker": module.chart_pins(record)["control.worker.image"],
        "replacement_worker": "new",
    }
    module.write(worker / "images.json", {"image_references": refs})
    module.write(worker / "runtime-manifests.json", {"node": {"images": {}}})
    return module


@pytest.mark.parametrize("change", ["commit", "worker", "gateway", "publication", "dispatch"])
def test_wrong_candidate_never_mutates_helm(
    producer: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    values = installed(producer, tmp_path)
    if change == "commit":
        values["deployment"]["commit"] = "b" * 40
    elif change == "worker":
        values["control"]["worker"]["image"] = "other"
    elif change == "gateway":
        del values["images"]["hostedGateway"]
    elif change == "publication":
        (tmp_path / "published-images.json").write_text("{}")
    else:
        monkeypatch.setenv("GITHUB_SHA", "b" * 40)

    def helm(*args: str) -> bytes:
        assert args[0] == "get"
        return json.dumps(values).encode()

    monkeypatch.setattr(producer, "latest", lambda: (7, "deployed"))
    monkeypatch.setattr(producer, "release_identity", lambda revision: (str(revision), ""))
    monkeypatch.setattr(producer, "helm", helm)
    with pytest.raises(ValueError, match=r"candidate|publication"):
        producer.admit(tmp_path)
    producer.check_admission(tmp_path, restore=True)


def installed(producer: ModuleType, root: Path) -> dict[str, Any]:
    values: dict[str, Any] = {"sessions": {"stagingImages": ["original"]}}
    for key, pin in producer.chart_pins(producer.read(root / "published-images.json")).items():
        parent = values
        *path, field = key.split(".")
        for part in path:
            parent = parent.setdefault(part, {})
        parent[field] = pin
    values["control"]["worker"]["runtimeImages"] = {"original": {}}
    return values


@pytest.mark.parametrize(
    "change",
    [
        "success",
        "failed",
        "pending-upgrade",
        "foreign",
        "replaced",
        "later",
        "drift",
        "changed-target",
        "lost-publication",
        "bad-restore",
    ],
)
def test_rollback_only_our_revision(
    producer: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    original = installed(producer, tmp_path)
    releases = {7: original}
    status = "deployed"
    owner = ""
    uid = "initial"
    mutations = []

    def command(args: list[str], *, stderr: int, timeout: int) -> bytes:
        nonlocal status, owner
        assert stderr == subprocess.DEVNULL
        assert timeout > 0
        assert args[2:5] == ["example", "--namespace", "heartwood-platform"]
        if args[0] == "kubectl":
            assert args[-1].startswith("jsonpath=")
            return (uid + ":" if args[6].endswith(".v7") else "next:" + owner).encode()
        assert args[0] == "helm"
        op = args[5]
        if op == "history":
            return json.dumps([{"revision": max(releases), "status": status}]).encode()
        if op == "get":
            return json.dumps(releases[int(args[8].split("=")[1])]).encode()
        mutations.append(op)
        if op == "upgrade":
            owner = args[args.index("--labels") + 1].split("=")[1]
            overlay = producer.read(Path(args[args.index("--values") + 1]))
            releases[8] = deepcopy(original)
            releases[8]["sessions"] = overlay["sessions"]
            releases[8]["control"]["worker"].update(overlay["control"]["worker"])
            if change in {"failed", "pending-upgrade"}:
                status = change
                raise subprocess.CalledProcessError(1, args)
        else:
            assert op == "rollback"
            assert args[7] == "7"
            releases[9] = releases[8] if change == "bad-restore" else original
            status = "deployed"
        return b""

    monkeypatch.setattr(subprocess, "check_output", command)
    if change in {"failed", "pending-upgrade"}:
        with pytest.raises(subprocess.CalledProcessError):
            producer.admit(tmp_path)
    else:
        producer.admit(tmp_path)
    if change == "foreign":
        owner = "19"
    elif change == "replaced":
        uid = "another"
    elif change == "later":
        releases[9] = releases[8]
    elif change == "drift":
        releases[8]["images"]["funnel"] = "other"
    if change in {"foreign", "replaced", "later", "drift"}:
        for restore in (False, True):
            with pytest.raises(ValueError, match=r"installation|candidate"):
                producer.check_admission(tmp_path, restore=restore)
        assert mutations == ["upgrade"]
        return
    if change == "lost-publication":
        (tmp_path / "published-images.json").unlink()
        with pytest.raises(FileNotFoundError):
            producer.check_admission(tmp_path)
    if change == "changed-target":
        original["sessions"]["stagingImages"] = []
        with pytest.raises(ValueError, match="changed before rollback"):
            producer.check_admission(tmp_path, restore=True)
        assert mutations == ["upgrade"]
        return
    if change == "bad-restore":
        with pytest.raises(ValueError, match="not restored"):
            producer.check_admission(tmp_path, restore=True)
    else:
        producer.check_admission(tmp_path, restore=True)
    assert mutations == ["upgrade", "rollback"]


def test_refuse_a_different_mounted_worker_before_collection(
    producer: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(producer, "check_admission", lambda _: None)
    monkeypatch.setattr(producer, "bind", lambda: {"worker_ref": "other"})
    with pytest.raises(ValueError, match="deployed worker differs"):
        producer.bind_candidate(tmp_path)
    assert not (tmp_path / "binding.json").exists()
    worker = producer.publication_pins(tmp_path)["control.worker.image"]
    monkeypatch.setattr(producer, "bind", lambda: {"worker_ref": worker})
    producer.bind_candidate(tmp_path)
    assert producer.read(tmp_path / "binding.json") == {"worker_ref": worker}
