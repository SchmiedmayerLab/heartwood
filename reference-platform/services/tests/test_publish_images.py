# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""Tests of the image publication record and the chart values that pin it."""

from __future__ import annotations

import argparse
import importlib
import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

publish_images = importlib.import_module("publish_images")

_TOOLS = Path(__file__).resolve().parents[2] / "tools"
_CHART = Path(__file__).resolve().parents[2] / "chart" / "heartwood-platform"
_COMMIT = "0123456789abcdef0123456789abcdef01234567"
_REGISTRY = "ghcr.io/example-owner"
_BRANCH = "refs/heads/branch-image-publishing"


def _digest(index: int) -> str:
    return "sha256:" + f"{index:x}" * 64


def _record() -> dict[str, Any]:
    return {
        "commit": _COMMIT,
        "images": {
            name: {
                "repository": f"{_REGISTRY}/heartwood-{name}",
                "tag": f"sha-{_COMMIT}",
                "digest": _digest(index + 1),
            }
            for index, name in enumerate(publish_images.IMAGES)
        },
        "worker_interpreter": "/opt/heartwood/python/cpython-3.12.15/bin/python3.12",
    }


def _write(path: Path, record: dict[str, Any]) -> Path:
    path.write_text(json.dumps(record), encoding="utf-8")
    return path


def test_push_records_the_digest_of_each_push() -> None:
    tags: dict[str, str] = {}
    pushed: list[tuple[str, str]] = []

    def push_image(local: str, reference: str) -> str:
        pushed.append((local, reference))
        tags[reference] = _digest(len(tags) + 1)
        return tags[reference]

    published = publish_images.push(_REGISTRY, _COMMIT, tags.get, push_image)

    assert published == _record()["images"]
    assert pushed[0] == ("heartwood-worker:publish", f"{_REGISTRY}/heartwood-worker:sha-{_COMMIT}")


def test_push_never_replaces_an_existing_commit_tag() -> None:
    existing = {f"{_REGISTRY}/heartwood-funnel:sha-{_COMMIT}": _digest(1)}
    pushed: list[str] = []

    def push_image(_local: str, reference: str) -> str:
        pushed.append(reference)
        return _digest(1)

    with pytest.raises(publish_images.RecordError, match="already exists for funnel"):
        publish_images.push(_REGISTRY, _COMMIT, existing.get, push_image)
    assert pushed == []


def test_push_refuses_a_tag_that_names_another_digest() -> None:
    def push_image(_local: str, _reference: str) -> str:
        return _digest(1)

    tags = iter([None] * len(publish_images.IMAGES) + [_digest(2)])
    with pytest.raises(publish_images.RecordError, match="does not resolve to the pushed digest"):
        publish_images.push(_REGISTRY, _COMMIT, lambda _: next(tags), push_image)


@pytest.mark.parametrize(
    ("results", "existing", "expected_calls", "error"),
    [
        (["unknown blob", ""], None, 2, None),
        (["unknown blob", "unknown blob", "unknown blob"], None, 3, "unknown blob"),
        (["unauthorized"], None, 1, "unauthorized"),
        (["unknown blob"], _digest(2), 1, "refusing to replace it"),
    ],
)
def test_push_retries_only_a_missing_blob_for_an_unpublished_tag(
    monkeypatch: pytest.MonkeyPatch,
    results: list[str],
    existing: str | None,
    expected_calls: int,
    error: str | None,
) -> None:
    local = "heartwood-hosted-gateway:publish"
    target = f"{_REGISTRY}/heartwood-hosted-gateway:sha-{_COMMIT}"
    tag_calls: list[list[str]] = []
    push_calls: list[list[str]] = []
    delays: list[float] = []
    replies = iter(results)

    def run(
        arguments: list[str], *, capture_output: bool, text: bool
    ) -> subprocess.CompletedProcess[str]:
        assert capture_output
        assert text
        push_calls.append(arguments)
        failure = next(replies)
        output = "" if failure else f"latest: digest: {_digest(1)} size: 100"
        return subprocess.CompletedProcess(arguments, int(bool(failure)), output, failure)

    monkeypatch.setattr(publish_images, "_run", tag_calls.append)
    monkeypatch.setattr(publish_images.subprocess, "run", run)
    monkeypatch.setattr(publish_images.time, "sleep", delays.append)
    monkeypatch.setattr(publish_images, "_registry_digest", lambda _reference: existing)

    if error is None:
        assert publish_images._push_image(local, target) == _digest(1)
    else:
        with pytest.raises(publish_images.RecordError, match=error):
            publish_images._push_image(local, target)

    assert tag_calls == [["docker", "tag", local, target]]
    assert push_calls == [["docker", "push", target]] * expected_calls
    assert delays == ([2] if existing else [2, 4][: expected_calls - 1])


def test_an_unreadable_registry_stops_the_publication(monkeypatch: pytest.MonkeyPatch) -> None:
    def refused(arguments: list[str], **_: Any) -> subprocess.CompletedProcess[str]:  # noqa: ANN401
        return subprocess.CompletedProcess(arguments, 1, "", "ERROR: unauthorized")

    def absent(arguments: list[str], **_: Any) -> subprocess.CompletedProcess[str]:  # noqa: ANN401
        return subprocess.CompletedProcess(arguments, 1, "", "ERROR: ghcr.io/o/r:tag: not found")

    monkeypatch.setattr(publish_images.subprocess, "run", refused)
    with pytest.raises(publish_images.RecordError, match="could not be read"):
        publish_images._registry_digest("ghcr.io/o/r:tag")
    monkeypatch.setattr(publish_images.subprocess, "run", absent)
    assert publish_images._registry_digest("ghcr.io/o/r:tag") is None
    for answer in ("NAME_UNKNOWN: repository name not known", "MANIFEST_UNKNOWN: manifest unknown"):

        def unknown(
            arguments: list[str],
            answer: str = answer,
            **_: Any,  # noqa: ANN401
        ) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(arguments, 1, "", f"ERROR: {answer}")

        monkeypatch.setattr(publish_images.subprocess, "run", unknown)
        assert publish_images._registry_digest("ghcr.io/o/r:tag") is None


def test_services_build_consumes_the_verified_cli(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[list[str]] = []
    checked: list[Path] = []
    native = publish_images._native()

    def verify(artifacts: Path) -> tuple[dict[str, object], dict[str, object]]:
        checked.append(artifacts)
        return {}, {"architecture": "arm64", "binaries": {"openshell": "c" * 64}}

    monkeypatch.setattr(native, "verified_gateway", verify)
    monkeypatch.setattr(publish_images, "_native", lambda: native)
    monkeypatch.setattr(publish_images, "_run", calls.append)
    publish_images.build_services(
        argparse.Namespace(gateway_artifacts=tmp_path, tag="services:test")
    )
    assert checked == [tmp_path]
    [build] = calls
    assert build[build.index("--build-context") + 1] == f"openshell-cli={tmp_path / 'bin'}"
    assert build[build.index("--build-arg") + 1] == "OPENSHELL_CLI_SHA256=" + "c" * 64
    assert build[build.index("--platform") + 1] == "linux/arm64"
    dockerfile = Path(build[build.index("--file") + 1]).read_text()
    assert (
        "COPY --from=openshell-cli --chmod=0555 /openshell /usr/local/bin/openshell" in dockerfile
    )
    assert "sha256sum --check --strict" in dockerfile


def test_main_build_uses_the_proxy_dockerfile_context(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    commands: list[list[str]] = []
    native = publish_images._native()
    record = {"architecture": "amd64", "binaries": {"openshell": "c" * 64}}
    monkeypatch.setattr(native, "verified_gateway", lambda _: ({}, record))
    monkeypatch.setattr(native, "gateway_image", lambda *_: "verified-gateway")
    monkeypatch.setattr(publish_images, "_native", lambda: native)
    monkeypatch.setattr(publish_images, "_run", commands.append)

    publish_images.build_images(tmp_path / "wheels", tmp_path / "artifacts", _COMMIT, tmp_path)

    assert [
        "docker",
        "build",
        "--tag",
        "heartwood-litellm:publish",
        str(_TOOLS.parent / "images/litellm"),
    ] in commands
    # The deployment image takes the chart and the tools from the repository root.
    assert [
        "docker",
        "build",
        "--file",
        str(_TOOLS.parent / "images/deployment/Dockerfile"),
        "--tag",
        "heartwood-deployment:publish",
        str(_TOOLS.parents[1]),
    ] in commands


def test_the_record_names_the_deployment_image_and_no_chart_value_pins_it() -> None:
    record = _record()
    assert "deployment" in record["images"]
    assert record["images"]["deployment"]["digest"] not in publish_images.values(record)


def test_the_attestation_matrix_covers_every_image_of_the_record() -> None:
    workflow = yaml.safe_load(
        (_TOOLS.parents[1] / ".github/workflows/native-qualification.yml").read_text(
            encoding="utf-8"
        )
    )
    subjects = workflow["jobs"]["image-attestation"]["strategy"]["matrix"]["subject"]
    assert subjects == [*publish_images.IMAGES, "record"]


def test_the_gateway_packaging_of_the_qualification_loads() -> None:
    native = publish_images._native()

    assert callable(native.verified_gateway)
    assert callable(native.gateway_image)


@pytest.mark.parametrize(
    "change",
    [
        lambda record: record.pop("worker_interpreter"),
        lambda record: record.update(commit="main"),
        lambda record: record["images"].pop("funnel"),
        lambda record: record["images"].pop("litellm"),
        lambda record: record["images"]["worker"].update(digest="sha256:short"),
        lambda record: record["images"]["worker"].update(tag="latest"),
        lambda record: record["images"]["worker"].update(
            repository=f"{_REGISTRY}/heartwood-runtime"
        ),
        lambda record: record.update(worker_interpreter="python3"),
        lambda record: record["images"]["worker"].update(
            repository="registry.example.test/example-owner/heartwood-worker"
        ),
    ],
)
def test_values_refuse_an_incomplete_or_malformed_record(
    tmp_path: Path,
    change: Any,  # noqa: ANN401
) -> None:
    record = _record()
    change(record)
    arguments = argparse.Namespace(
        record=_write(tmp_path / "record.json", record),
        output=tmp_path / "values.yaml",
        repository="example-owner/heartwood",
        source_ref=publish_images.MAIN,
    )

    with pytest.raises(publish_images.RecordError):
        publish_images.pin(arguments, lambda *_: None)
    assert not arguments.output.exists()


def test_values_are_written_only_after_every_attestation_verifies(tmp_path: Path) -> None:
    arguments = argparse.Namespace(
        record=_write(tmp_path / "record.json", _record()),
        output=tmp_path / "values.yaml",
        repository="example-owner/heartwood",
        source_ref=publish_images.MAIN,
    )
    verified: list[tuple[str, str, str, str]] = []

    def verify(subject: str, repository: str, commit: str, ref: str) -> None:
        verified.append((subject, repository, commit, ref))
        if subject.startswith(f"oci://{_REGISTRY}/heartwood-litellm@"):
            raise subprocess.CalledProcessError(1, "gh")

    with pytest.raises(subprocess.CalledProcessError):
        publish_images.pin(arguments, verify)
    assert not arguments.output.exists()
    main = publish_images.MAIN
    assert verified[:2] == [
        (str(arguments.record), "example-owner/heartwood", _COMMIT, main),
        (
            f"oci://{_REGISTRY}/heartwood-worker@{_digest(1)}",
            "example-owner/heartwood",
            _COMMIT,
            main,
        ),
    ]


def test_verification_binds_the_workflow_branch_and_commit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    commands: list[list[str]] = []
    monkeypatch.setattr(publish_images, "_run", commands.append)

    for ref in (publish_images.MAIN, _BRANCH):
        publish_images.verify_attestation(
            "oci://ghcr.io/o/heartwood-worker@" + _digest(1), "o/heartwood", _COMMIT, ref
        )

    assert commands == [
        [
            "gh",
            "attestation",
            "verify",
            "oci://ghcr.io/o/heartwood-worker@" + _digest(1),
            "--repo",
            "o/heartwood",
            "--signer-workflow",
            "o/heartwood/.github/workflows/native-qualification.yml",
            "--source-ref",
            ref,
            "--source-digest",
            _COMMIT,
        ]
        for ref in (publish_images.MAIN, _BRANCH)
    ]


@pytest.mark.parametrize("ref", [publish_images.MAIN, _BRANCH])
def test_a_record_names_the_branch_of_images_from_another_branch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ref: str
) -> None:
    built = tmp_path / "built.json"
    built.write_text(
        json.dumps({"commit": _COMMIT, "worker_interpreter": _record()["worker_interpreter"]})
    )
    monkeypatch.setattr(publish_images, "push", lambda *_: _record()["images"])
    arguments = argparse.Namespace(
        build=built, registry=_REGISTRY, output=tmp_path / "record.json", source_ref=ref
    )

    publish_images.publish(arguments)

    expected = _record() | ({} if ref == publish_images.MAIN else {"source_ref": ref})
    assert json.loads(arguments.output.read_text(encoding="utf-8")) == expected


@pytest.mark.parametrize("ref", ["refs/heads/../main", "refs/tags/v1.0.0", "main", "refs/heads/"])
def test_images_are_published_only_from_a_branch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ref: str
) -> None:
    built = _write(tmp_path / "built.json", {"commit": _COMMIT, "worker_interpreter": "/python"})
    monkeypatch.setattr(publish_images, "push", lambda *_: pytest.fail("pushed"))
    arguments = argparse.Namespace(
        build=built, registry=_REGISTRY, output=tmp_path / "record.json", source_ref=ref
    )

    with pytest.raises(publish_images.RecordError, match="is not the ref of a branch"):
        publish_images.publish(arguments)
    assert not arguments.output.exists()


@pytest.mark.parametrize(
    ("recorded", "accepted"),
    [
        # A consumer that names no branch, such as a release, accepts only main.
        (_BRANCH, publish_images.MAIN),
        (None, _BRANCH),
        ("refs/heads/other-branch", _BRANCH),
        (publish_images.MAIN, publish_images.MAIN),
    ],
)
def test_a_record_is_accepted_only_from_the_named_branch(
    tmp_path: Path, recorded: str | None, accepted: str
) -> None:
    record = _record() | ({} if recorded is None else {"source_ref": recorded})
    path = _write(tmp_path / "record.json", record)

    with pytest.raises(publish_images.RecordError):
        publish_images.read_record(path, accepted)
    arguments = argparse.Namespace(
        record=path,
        output=tmp_path / "values.yaml",
        repository="example-owner/heartwood",
        source_ref=accepted,
    )
    with pytest.raises(publish_images.RecordError):
        publish_images.pin(arguments, lambda *_: pytest.fail("verified"))
    assert not arguments.output.exists()


def test_the_chart_values_never_pin_branch_images(tmp_path: Path) -> None:
    arguments = argparse.Namespace(
        record=_write(tmp_path / "record.json", _record() | {"source_ref": _BRANCH}),
        output=publish_images.VALUES,
        repository="example-owner/heartwood",
        source_ref=_BRANCH,
    )
    before = publish_images.VALUES.read_bytes() if publish_images.VALUES.exists() else None

    with pytest.raises(publish_images.RecordError, match="outside the chart"):
        publish_images.pin(arguments, lambda *_: pytest.fail("verified"))
    after = publish_images.VALUES.read_bytes() if publish_images.VALUES.exists() else None
    assert after == before


def test_branch_images_are_verified_against_the_branch_and_marked(tmp_path: Path) -> None:
    record = _record() | {"source_ref": _BRANCH}
    arguments = argparse.Namespace(
        record=_write(tmp_path / "record.json", record),
        output=tmp_path / "values.yaml",
        repository="example-owner/heartwood",
        source_ref=_BRANCH,
    )
    refs: set[str] = set()

    publish_images.pin(arguments, lambda *verified: refs.add(verified[3]))

    assert publish_images.read_record(arguments.record, _BRANCH) == record
    assert refs == {_BRANCH}
    written = arguments.output.read_text(encoding="utf-8")
    assert f"# The images were published from {_BRANCH} for tests of that branch." in written
    assert written.endswith(publish_images.values(_record()).partition("\nimages:")[2])
    assert "published from" not in publish_images.values(_record())


def test_the_chart_runs_the_pinned_images(tmp_path: Path) -> None:
    arguments = argparse.Namespace(
        record=_write(tmp_path / "record.json", _record()),
        output=tmp_path / "values-published.yaml",
        repository="example-owner/heartwood",
        source_ref=publish_images.MAIN,
    )
    publish_images.pin(arguments, lambda *_: None)
    pinned = yaml.safe_load(arguments.output.read_text(encoding="utf-8"))
    worker = f"{_REGISTRY}/heartwood-worker@{_digest(1)}"

    assert pinned["control"]["worker"]["image"] == worker
    assert pinned["sessions"]["stagingImages"] == [worker]
    assert pinned["control"]["modelRoute"]["binaries"] == [_record()["worker_interpreter"]]
    models = (
        'inference.models=[{"name":"synthetic-coder","maxInputTokens":32768,'
        '"maxOutputTokens":4096,"litellmParams":{"model":"openai/synthetic-coder",'
        '"api_base":"https://models.example.test/v1"}}]'
    )
    output = subprocess.run(
        [
            "helm",
            "template",
            "heartwood-platform",
            str(_CHART),
            "--namespace",
            "heartwood-platform",
            "--values",
            str(_CHART / "values-kind.yaml"),
            "--values",
            str(arguments.output),
            "--set-json",
            models,
            "--set-json",
            'sessions.apiServer=[{"cidr":"10.96.0.1/32","port":443}]',
        ],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    rendered = {
        container["image"]
        for item in yaml.safe_load_all(output)
        if item is not None and item["kind"] in {"Deployment", "StatefulSet", "Job"}
        for container in item["spec"]["template"]["spec"]["containers"]
    }
    for name in ("platform-services", "funnel", "litellm"):
        image = _record()["images"][name]
        assert f"{image['repository']}@{image['digest']}" in rendered, name
    # The control service starts the hosted gateway, the worker and the sandbox gateway from
    # its settings.
    for name in ("hosted-gateway", "sandbox-gateway", "worker"):
        image = _record()["images"][name]
        assert f"{image['repository']}@{image['digest']}" in output, name
    # The console reports the commit of the pinned images.
    assert pinned["deployment"] == {"commit": _COMMIT}
    (console,) = [
        json.loads(item["data"]["configuration.json"])
        for item in yaml.safe_load_all(output)
        if item is not None
        and item["kind"] == "ConfigMap"
        and item["metadata"]["name"] == "heartwood-console"
    ]
    assert console["deployment"] == {"commit": _COMMIT, "preview": False}


def test_a_commit_of_digits_alone_stays_a_string_in_the_values() -> None:
    record = _record()
    record["commit"] = "1" * 40
    assert yaml.safe_load(publish_images.values(record))["deployment"]["commit"] == "1" * 40
