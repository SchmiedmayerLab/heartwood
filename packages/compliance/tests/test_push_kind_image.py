# This source file is part of the Heartwood open-source project
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
# SPDX-License-Identifier: MIT

from __future__ import annotations

import gzip
import hashlib
import io
import json
import os
import subprocess
import tarfile
from pathlib import Path
from typing import Any

import pytest

_SCRIPT = Path(__file__).resolve().parents[3] / "reference-platform/cluster/push-image.sh"
_DESTINATION = "heartwood-registry.internal:5000/heartwood-qualification-controller"
_IMAGE = "heartwood-qualification-controller:qualification-test"
_OCI = "application/vnd.oci.image."
_LAYOUT_ERROR = "The saved image must contain one OCI layout image or index descriptor."
_FAKE_DOCKER = r"""#!/bin/bash
set -euo pipefail
fixture="${PUSH_FIXTURE}"
case "$1" in
  info)
    [[ "$2" == --format && "$3" == '{{json .DriverStatus}}' ]]
    printf 'info\n' >> "${fixture}/calls"
    printf '%s\n' "${PUSH_DRIVER_STATUS}"
    ;;
  save)
    if [[ "$2" == --output ]]; then
      printf 'save-archive\n' >> "${fixture}/calls"
      cp "${fixture}/dual-format.tar" "$3"
    else
      printf 'save-stream\n' >> "${fixture}/calls"
      cat "${fixture}/dual-format.tar"
    fi
    ;;
  run)
    shift
    [[ "$1 $2 $3" == "--rm --network kind" ]]
    shift 3
    if [[ "$1" == --volume ]]; then
      mount="${2%:/image:ro}"
      shift 2
      [[ "$1" == gcr.io/go-containerregistry/crane:v0.22.1@sha256:* ]]
      [[ "$2 $3" == "push --insecure" && "$#" == 5 ]]
      [[ "$5" == "${PUSH_DESTINATION}:candidate" ]]
      if [[ "$4" == "/image" ]]; then
        printf 'push-layout\n' >> "${fixture}/calls"
        cp -R "${mount}" "${fixture}/pushed"
      else
        [[ "$4" == "/image/image.tar" && -f "${mount}/image.tar" ]]
        printf 'push-archive\n' >> "${fixture}/calls"
      fi
      printf '%s@%s\n' "${PUSH_DESTINATION}" "${PUSH_REPORTED}"
    else
      [[ "$1" == gcr.io/go-containerregistry/crane:v0.22.1@sha256:* ]]
      [[ "$2 $3 $4" == "digest --insecure ${PUSH_DESTINATION}:candidate" ]]
      printf 'digest\n' >> "${fixture}/calls"
      printf '%s\n' "${PUSH_RESOLVED}"
    fi
    ;;
  *) exit 2 ;;
esac
"""


def _dual_format_archive(path: Path, case: str) -> tuple[str, dict[str, bytes]]:
    files: dict[str, bytes] = {}

    def blob(content: bytes, media_type: str) -> dict[str, Any]:
        digest = hashlib.sha256(content).hexdigest()
        files[f"blobs/sha256/{digest}"] = content
        return {"digest": f"sha256:{digest}", "mediaType": media_type, "size": len(content)}

    def layer(name: str) -> bytes:
        output = io.BytesIO()
        with tarfile.open(fileobj=output, mode="w") as archive:
            entry = tarfile.TarInfo(name)
            entry.size = 1
            archive.addfile(entry, io.BytesIO(b"x"))
        return output.getvalue()

    plain = [layer("base"), layer("controller")]
    layers = [
        blob(gzip.compress(plain[0], mtime=0), _OCI + "layer.v1.tar+gzip"),
        blob(plain[1], _OCI + "layer.v1.tar"),
    ]
    config = blob(
        json.dumps(
            {
                "architecture": "amd64",
                "os": "linux",
                "rootfs": {
                    "type": "layers",
                    "diff_ids": ["sha256:" + hashlib.sha256(data).hexdigest() for data in plain],
                },
            }
        ).encode(),
        _OCI + "config.v1+json",
    )
    selected = blob(
        json.dumps(
            {
                "schemaVersion": 2,
                "mediaType": _OCI + "manifest.v1+json",
                "config": config,
                "layers": layers,
            }
        ).encode(),
        _OCI + "manifest.v1+json",
    )
    if case == "index":
        selected = blob(
            json.dumps(
                {
                    "schemaVersion": 2,
                    "mediaType": _OCI + "index.v1+json",
                    "manifests": [
                        {**selected, "platform": {"os": "linux", "architecture": "amd64"}}
                    ],
                }
            ).encode(),
            _OCI + "index.v1+json",
        )
    files["manifest.json"] = json.dumps(
        [
            {
                "Config": "blobs/" + config["digest"].replace(":", "/"),
                "RepoTags": [_IMAGE],
                "Layers": ["blobs/" + layer["digest"].replace(":", "/") for layer in layers],
            }
        ]
    ).encode()
    if case != "missing":
        files["oci-layout"] = b'{"imageLayoutVersion":"1.0.0"}'
    entries = [selected, selected] if case == "ambiguous" else [selected]
    if case == "unsupported":
        entries = [{**selected, "mediaType": _OCI + "config.v1+json"}]
    if case != "no-index":
        files["index.json"] = json.dumps({"schemaVersion": 2, "manifests": entries}).encode()
    if case == "no-blob":
        del files["blobs/" + selected["digest"].replace(":", "/")]
    with tarfile.open(path, "w") as archive:
        for name, data in files.items():
            entry = tarfile.TarInfo(name)
            entry.size = len(data)
            archive.addfile(entry, io.BytesIO(data))
    return selected["digest"], files


@pytest.mark.parametrize(
    ("case", "calls", "error"),
    [
        ("manifest", "info save-stream push-layout digest", None),
        ("index", "info save-stream push-layout digest", None),
        ("legacy", "save-archive push-archive", None),
        ("classic", "info save-archive push-archive", None),
        ("missing", "info save-stream", _LAYOUT_ERROR),
        ("no-index", "info save-stream", _LAYOUT_ERROR),
        ("no-blob", "info save-stream", _LAYOUT_ERROR),
        ("ambiguous", "info save-stream", _LAYOUT_ERROR),
        ("unsupported", "info save-stream", _LAYOUT_ERROR),
        (
            "reported",
            "info save-stream push-layout",
            "The pushed image digest differs from the OCI layout.",
        ),
        (
            "resolved",
            "info save-stream push-layout digest",
            "The registry image digest differs from the OCI layout.",
        ),
    ],
)
def test_push_uses_the_requested_image_transport(
    tmp_path: Path, case: str, calls: str, error: str | None
) -> None:
    digest, files = _dual_format_archive(tmp_path / "dual-format.tar", case)
    docker = tmp_path / "docker"
    docker.write_text(_FAKE_DOCKER)
    docker.chmod(0o700)
    other_digest = "sha256:" + "f" * 64
    options = [] if case == "legacy" else ["--oci-layout"]
    result = subprocess.run(
        ["bash", str(_SCRIPT), *options, "heartwood", _IMAGE],
        env={
            **os.environ,
            "PATH": str(tmp_path) + os.pathsep + os.environ["PATH"],
            "PUSH_FIXTURE": str(tmp_path),
            "PUSH_DESTINATION": _DESTINATION,
            "PUSH_DRIVER_STATUS": (
                '[["Backing Filesystem","extfs"]]'
                if case == "classic"
                else '[["driver-type","io.containerd.snapshotter.v1"]]'
            ),
            "PUSH_REPORTED": other_digest if case == "reported" else digest,
            "PUSH_RESOLVED": other_digest if case == "resolved" else digest,
        },
        capture_output=True,
        text=True,
        check=False,
        timeout=15,
    )
    assert (tmp_path / "calls").read_text().split() == calls.split()
    if error is None:
        assert result.returncode == 0
        assert result.stderr == ""
        assert result.stdout == f"{_DESTINATION}@{digest}\n"
    else:
        assert result.returncode == 1
        assert result.stdout == ""
        assert result.stderr == error + "\n"
    if "push-layout" in calls:
        # The fake Crane receives the native index and every original blob intact.
        for name, content in files.items():
            assert (tmp_path / "pushed" / name).read_bytes() == content
