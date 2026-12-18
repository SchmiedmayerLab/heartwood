# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""The programs and the selection of the volume copy tool of the cluster tests."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import state
import volume_copy


def _program(program: str, root: Path, stdin: bytes | None = None) -> bytes:
    return subprocess.run(
        [sys.executable, "-I", "-c", program, str(root)],
        input=stdin,
        capture_output=True,
        check=True,
    ).stdout


def _volume(root: Path) -> None:
    (root / "bucket" / "nested").mkdir(parents=True)
    (root / "bucket" / "object").write_bytes(b"\x00\xff" * 70000)
    (root / "bucket" / "nested" / "empty").write_bytes(b"")
    (root / "bucket" / "line\nbreak").write_text("a name with a line break")
    (root / "private").mkdir(mode=0o700)
    (root / "private" / "key").write_text("secret")
    (root / "private" / "key").chmod(0o600)
    (root / "link").symlink_to("bucket/object")
    os.utime(root / "bucket" / "object", ns=(1_800_000_000_123456789, 1_800_000_000_123456789))


def test_a_packed_volume_is_unpacked_with_the_same_files_modes_and_times(tmp_path: Path) -> None:
    source, target = tmp_path / "source", tmp_path / "target"
    source.mkdir()
    target.mkdir()
    _volume(source)
    _program(volume_copy.UNPACK, target, _program(volume_copy.PACK, source))

    digests = json.loads(_program(volume_copy.DIGEST, source))
    assert json.loads(_program(volume_copy.DIGEST, target)) == digests
    assert set(digests) == {
        "bucket/",
        "bucket/nested/",
        "bucket/nested/empty",
        "bucket/object",
        "bucket/line\nbreak",
        "private/",
        "private/key",
        "link",
    }
    assert (target / "link").readlink() == Path("bucket/object")
    assert (target / "private").stat().st_mode & 0o777 == 0o700
    assert (target / "private" / "key").stat().st_mode & 0o777 == 0o600
    assert (target / "bucket" / "object").stat().st_mtime_ns == 1_800_000_000_123456789
    # A changed byte, mode or link target changes the digest of its entry only.
    (target / "bucket" / "object").write_bytes(b"\x00\xff" * 69999 + b"\x00\xfe")
    (target / "private" / "key").chmod(0o640)
    changed = json.loads(_program(volume_copy.DIGEST, target))
    assert {path for path in digests if digests[path] != changed[path]} == {
        "bucket/object",
        "private/key",
    }


# The value travels as hex, because an argument cannot hold a null byte.
_SET = "import os, sys; os.setxattr(sys.argv[1], sys.argv[2], bytes.fromhex(sys.argv[3]))"
_GET = "import os, sys; sys.stdout.buffer.write(os.getxattr(sys.argv[1], sys.argv[2]))"


def _attribute(path: Path, name: str, value: str | None = None) -> bytes:
    """Set a user attribute of a path, or read it, in a process of its own."""
    program, arguments = (
        (_GET, [name]) if value is None else (_SET, [name, value.encode("latin-1").hex()])
    )
    command = [sys.executable, "-I", "-c", program, str(path), *arguments]
    return subprocess.run(command, capture_output=True, check=True).stdout


@pytest.mark.skipif(sys.platform != "linux", reason="extended attributes are copied on Linux")
def test_user_attributes_of_files_and_directories_are_copied(tmp_path: Path) -> None:
    source, target = tmp_path / "source", tmp_path / "target"
    source.mkdir()
    target.mkdir()
    _volume(source)
    try:
        _attribute(source / "bucket", "user.policy", '{"seal": "1"}')
        _attribute(source / "bucket" / "object", "user.etag", "\x00binary\xff")
    except subprocess.CalledProcessError:
        pytest.skip("the file system of the test directory has no user attributes")
    _program(volume_copy.UNPACK, target, _program(volume_copy.PACK, source))
    assert _attribute(target / "bucket", "user.policy") == b'{"seal": "1"}'
    assert _attribute(target / "bucket" / "object", "user.etag") == b"\x00binary\xff"
    digests = json.loads(_program(volume_copy.DIGEST, source))
    assert json.loads(_program(volume_copy.DIGEST, target)) == digests
    _attribute(target / "bucket", "user.policy", '{"seal": "2"}')
    assert json.loads(_program(volume_copy.DIGEST, target))["bucket/"] != digests["bucket/"]


def test_an_entry_outside_the_volume_or_a_short_stream_fails_the_unpacking(tmp_path: Path) -> None:
    outside = json.dumps(
        {"path": "../escaped", "kind": "file", "mode": 0o600, "mtime": 0, "size": 0}
    )
    short = json.dumps({"path": "file", "kind": "file", "mode": 0o600, "mtime": 0, "size": 9})
    for stream in (outside.encode() + b"\n", short.encode() + b"\nshort"):
        with pytest.raises(subprocess.CalledProcessError):
            _program(volume_copy.UNPACK, tmp_path, stream)
    assert not (tmp_path.parent / "escaped").exists()


def test_the_owner_of_a_volume_is_the_owner_of_its_files(tmp_path: Path) -> None:
    _volume(tmp_path)
    user, group = _program(volume_copy.OWNER, tmp_path).split()
    assert (int(user), int(group)) == (os.getuid(), (tmp_path / "bucket").stat().st_gid)
    empty = tmp_path / "private" / "none"
    empty.mkdir()
    assert int(_program(volume_copy.OWNER, empty).split()[0]) == os.getuid()


def test_a_copied_manifest_leaves_out_what_belongs_to_its_cluster() -> None:
    claim: dict[str, Any] = {
        "apiVersion": "v1",
        "kind": "PersistentVolumeClaim",
        "metadata": {
            "name": "hw-home-0a1b2c",
            "namespace": "heartwood-sessions",
            "uid": "1",
            "resourceVersion": "9",
            "finalizers": ["kubernetes.io/pvc-protection"],
            "labels": {"heartwood.platform/session": "0a1b2c"},
            "annotations": {
                "pv.kubernetes.io/bind-completed": "yes",
                "volume.kubernetes.io/selected-node": "old-node",
                "volume.beta.kubernetes.io/storage-provisioner": "rancher.io/local-path",
                "kubectl.kubernetes.io/last-applied-configuration": "{}",
            },
        },
        "spec": {
            "accessModes": ["ReadWriteOnce"],
            "resources": {"requests": {"storage": "1Gi"}},
            "storageClassName": "standard",
            "volumeName": "pvc-1",
        },
        "status": {"phase": "Bound"},
    }
    assert volume_copy._portable(claim) == {
        "apiVersion": "v1",
        "kind": "PersistentVolumeClaim",
        "metadata": {
            "name": "hw-home-0a1b2c",
            "namespace": "heartwood-sessions",
            "labels": {"heartwood.platform/session": "0a1b2c"},
            "annotations": {},
        },
        "spec": {
            "accessModes": ["ReadWriteOnce"],
            "resources": {"requests": {"storage": "1Gi"}},
            "storageClassName": "standard",
        },
    }
    secret: dict[str, Any] = {
        "apiVersion": "v1",
        "kind": "Secret",
        "type": "Opaque",
        "data": {"key": "dmFsdWU="},
        "metadata": {
            "name": "heartwood-researcher-ids",
            "namespace": "heartwood-platform",
            "ownerReferences": [{"uid": "2"}],
            "annotations": {
                "meta.helm.sh/release-name": "heartwood-platform",
                "heartwood.platform/issuer": "https://id.example.test/realms/heartwood",
            },
        },
    }
    copied = volume_copy._portable(secret)
    assert copied["data"] == secret["data"]
    assert copied["type"] == "Opaque"
    # Helm's ownership and the recorded issuer stay, so the chart takes the Secret over.
    assert copied["metadata"]["annotations"] == secret["metadata"]["annotations"]
    assert "ownerReferences" not in copied["metadata"]


@pytest.mark.skipif(sys.platform != "linux", reason="extended attributes are read on Linux")
def test_the_home_reader_keys_rows_by_the_claim_and_the_path(tmp_path: Path) -> None:
    (tmp_path / "journal").write_text("events")
    command = [sys.executable, "-I", "-c", state.OBJECT_READER, str(tmp_path)]
    plain = json.loads(subprocess.run(command, capture_output=True, check=True).stdout)
    keyed = json.loads(
        subprocess.run([*command, "hw-home-0a1b2c"], capture_output=True, check=True).stdout
    )
    assert plain == {state.row_key("journal"): next(iter(plain.values()))}
    assert keyed == {state.row_key("hw-home-0a1b2c", "journal"): plain[state.row_key("journal")]}
