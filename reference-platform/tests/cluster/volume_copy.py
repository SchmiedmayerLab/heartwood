# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""Copy the state that a restore brings back out of a cluster and into a new one.

This is a tool of the cluster tests, not a backup of the platform: it stands in for the
backup service of a cloud provider on clusters that have none, such as kind, so that the
restore test exercises what the chart and the services do with restored state.

`save` stops the platform's writers, as an exact backup does, and writes to a directory
the manifests of the objects that `platform_backup.restored` selects and the files of
each selected volume claim. `restore` runs against a new cluster before the chart is
installed: it creates the two namespaces of the platform's state, applies the Secrets and
the realm file, creates each claim again and writes its files back, and writes the
restore record, as a restore with Backup for GKE does. A pod per claim reads
or writes the files as the user that owns them, with their modes, modification times,
symbolic links and `user.*` extended attributes, which hold the metadata of the object
store. The digest of every file is recorded at `save` and compared after `restore`.

The directory holds the platform's Secrets and data in the clear, so it stays on the
machine of the test and is deleted with it.

Usage: python3 volume_copy.py save|restore --context CONTEXT --directory DIRECTORY
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools"))

import platform_backup

PYTHON = "/opt/heartwood-platform/.venv/bin/python"
_HELPER = "hw-volume-copy"
# The user of a helper pod before the owner of a volume's files is known.
_ANY_USER = 65532
# Metadata that belongs to one cluster and is not copied into another.
_CLUSTER_ANNOTATIONS = (
    "kubectl.kubernetes.io/last-applied-configuration",
    "pv.kubernetes.io/",
    "volume.kubernetes.io/",
    "volume.beta.kubernetes.io/",
)

# Prints the user and group that own the files of a volume: those of its first entry that
# root does not own, or of the volume's directory.
OWNER = """
import os, sys
root = sys.argv[1]
found = [os.lstat(os.path.join(root, name)) for name in sorted(os.listdir(root))]
owned = [entry for entry in found if entry.st_uid] or [os.lstat(root)]
print(owned[0].st_uid, owned[0].st_gid)
"""

# Shared by the programs below: the user.* attributes of a path, where the platform of
# the interpreter has them.
_ATTRIBUTES = """
import base64, hashlib, json, os, stat, sys
def attributes(path):
    if not hasattr(os, "listxattr"):
        return {}
    found = {}
    for name in sorted(os.listxattr(path, follow_symlinks=False)):
        if name.startswith("user."):
            value = os.getxattr(path, name, follow_symlinks=False)
            found[name] = base64.b64encode(value).decode()
    return found
def entries(root):
    for directory, directories, names in os.walk(root):
        directories.sort()
        for name in sorted(directories) + sorted(names):
            path = os.path.join(directory, name)
            yield path, os.path.relpath(path, root), os.lstat(path)
"""

# Prints the digest of each directory, file and symbolic link below a directory, with its
# mode and attributes, as {path: digest}.
DIGEST = (
    _ATTRIBUTES
    + """
found = {}
for path, relative, status in entries(sys.argv[1]):
    digest = hashlib.sha256(oct(stat.S_IMODE(status.st_mode)).encode())
    if stat.S_ISLNK(status.st_mode):
        digest.update(b"link" + os.readlink(path).encode())
    elif stat.S_ISREG(status.st_mode):
        with open(path, "rb") as stream:
            for block in iter(lambda: stream.read(1 << 20), b""):
                digest.update(block)
    elif not stat.S_ISDIR(status.st_mode):
        continue
    digest.update(json.dumps(attributes(path), sort_keys=True).encode())
    found[relative + ("/" if stat.S_ISDIR(status.st_mode) else "")] = digest.hexdigest()
print(json.dumps(found, sort_keys=True))
"""
)

# Writes every directory, file and symbolic link below a directory to standard output:
# a line of JSON for each, followed by the content of a file.
PACK = (
    _ATTRIBUTES
    + """
out = sys.stdout.buffer
for path, relative, status in entries(sys.argv[1]):
    entry = {"path": relative, "mode": stat.S_IMODE(status.st_mode), "mtime": status.st_mtime_ns}
    if stat.S_ISLNK(status.st_mode):
        entry.update(kind="link", target=os.readlink(path))
    elif stat.S_ISDIR(status.st_mode):
        entry.update(kind="directory", attributes=attributes(path))
    elif stat.S_ISREG(status.st_mode):
        entry.update(kind="file", size=status.st_size, attributes=attributes(path))
    else:
        continue
    out.write(json.dumps(entry).encode() + b"\\n")
    if entry["kind"] == "file":
        remaining = entry["size"]
        with open(path, "rb") as stream:
            while remaining:
                block = stream.read(min(remaining, 1 << 20))
                if not block:
                    sys.exit(f"{relative} became shorter while it was read")
                out.write(block)
                remaining -= len(block)
out.flush()
"""
)

# Reads the stream of PACK from standard input and creates its entries below a directory.
UNPACK = """
import base64, json, os, sys
root, stream, directories = sys.argv[1], sys.stdin.buffer, []
def attributes(path, entry):
    for name, value in entry.get("attributes", {}).items():
        os.setxattr(path, name, base64.b64decode(value), follow_symlinks=False)
while line := stream.readline():
    entry = json.loads(line)
    path = os.path.join(root, entry["path"])
    if not os.path.abspath(path).startswith(os.path.abspath(root) + os.sep):
        sys.exit(f"{entry['path']} lies outside the volume")
    if entry["kind"] == "link":
        os.symlink(entry["target"], path)
        continue
    if entry["kind"] == "directory":
        os.mkdir(path, 0o700)
        directories.append((path, entry))
    else:
        remaining = entry["size"]
        with open(path, "wb") as target:
            while remaining:
                block = stream.read(min(remaining, 1 << 20))
                if not block:
                    sys.exit(f"the stream ended within {entry['path']}")
                target.write(block)
                remaining -= len(block)
        os.chmod(path, entry["mode"])
        os.utime(path, ns=(entry["mtime"], entry["mtime"]))
    attributes(path, entry)
# A directory takes its mode and time once its entries exist.
for path, entry in reversed(directories):
    os.chmod(path, entry["mode"])
    os.utime(path, ns=(entry["mtime"], entry["mtime"]))
"""


class Copy:
    """Runs kubectl against one cluster for the steps of a copy."""

    def __init__(self, context: str) -> None:
        self.context = context

    def kubectl(self, *arguments: str, document: object = None) -> str:
        """Run kubectl and return its output; a failed command raises."""
        result = subprocess.run(
            ["kubectl", "--context", self.context, *arguments],
            input=None if document is None else json.dumps(document),
            capture_output=True,
            text=True,
            timeout=900,
            check=False,
        )
        if result.returncode != 0:
            raise RuntimeError(f"kubectl {' '.join(arguments[:4])} failed: {result.stderr.strip()}")
        return result.stdout

    def _items(self, namespace: str, kind: str) -> list[dict[str, Any]]:
        listed = json.loads(self.kubectl(f"--namespace={namespace}", "get", kind, "--output=json"))
        items: list[dict[str, Any]] = listed["items"]
        return items

    def selected(self) -> list[dict[str, Any]]:
        """Return the manifests of the objects that a restore brings back."""
        found = []
        for namespace in platform_backup.STATE_NAMESPACES:
            for kind in ("persistentvolumeclaims", "secrets", "configmaps"):
                found += [
                    item for item in self._items(namespace, kind) if platform_backup.restored(item)
                ]
        return found

    def _helper(
        self, namespace: str, claim: str, image: str, user: int, group: int, read_only: bool
    ) -> None:
        """Run the helper pod of a claim as a user and wait until it is ready."""
        self.kubectl(
            f"--namespace={namespace}", "delete", "pod", _HELPER, "--ignore-not-found", "--wait"
        )
        pod = {
            "apiVersion": "v1",
            "kind": "Pod",
            "metadata": {"name": _HELPER, "namespace": namespace},
            "spec": {
                "restartPolicy": "Never",
                "automountServiceAccountToken": False,
                "enableServiceLinks": False,
                "terminationGracePeriodSeconds": 0,
                "securityContext": {
                    "runAsNonRoot": True,
                    "runAsUser": user,
                    "runAsGroup": group,
                    "fsGroup": group,
                    "seccompProfile": {"type": "RuntimeDefault"},
                },
                "containers": [
                    {
                        "name": "copy",
                        "image": image,
                        "command": ["sleep", "3600"],
                        "securityContext": {
                            "allowPrivilegeEscalation": False,
                            "readOnlyRootFilesystem": True,
                            "capabilities": {"drop": ["ALL"]},
                        },
                        "resources": {"requests": {"cpu": "10m", "memory": "64Mi"}},
                        "volumeMounts": [
                            {"name": "data", "mountPath": "/data", "readOnly": read_only}
                        ],
                    }
                ],
                "volumes": [
                    {
                        "name": "data",
                        "persistentVolumeClaim": {"claimName": claim, "readOnly": read_only},
                    }
                ],
            },
        }
        self.kubectl("apply", "--filename=-", document=pod)
        self.kubectl(
            f"--namespace={namespace}",
            "wait",
            "--for=condition=Ready",
            f"pod/{_HELPER}",
            "--timeout=600s",
        )

    def _program(self, namespace: str, program: str) -> list[str]:
        command = ["kubectl", "--context", self.context, f"--namespace={namespace}", "exec"]
        return [*command, "--stdin", _HELPER, "--", PYTHON, "-I", "-c", program, "/data"]

    def _run(self, namespace: str, program: str) -> str:
        result = subprocess.run(
            self._program(namespace, program),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=1800,
            check=False,
        )
        if result.returncode != 0:
            raise RuntimeError(f"The helper pod in {namespace} failed: {result.stderr.strip()}")
        return result.stdout

    def _remove_helper(self, namespace: str) -> None:
        self.kubectl(
            f"--namespace={namespace}", "delete", "pod", _HELPER, "--ignore-not-found", "--wait"
        )

    def save(self, directory: Path) -> None:
        """Stop the writers and write the selected objects and volumes to a directory."""
        if (directory / "objects.json").exists():
            raise RuntimeError(f"{directory} already holds a copy")
        (directory / "volumes").mkdir(parents=True)
        # The image of the helper pods, read before the control service stops.
        control = json.loads(
            self.kubectl(
                f"--namespace={platform_backup.PLATFORM}",
                "get",
                "statefulset",
                "heartwood-control",
                "--output=json",
            )
        )
        image = control["spec"]["template"]["spec"]["containers"][0]["image"]
        platform_backup.stop_writers(self.kubectl)
        objects = self.selected()
        volumes: dict[str, Any] = {}
        for item in objects:
            if item["kind"] != "PersistentVolumeClaim":
                continue
            namespace, claim = item["metadata"]["namespace"], item["metadata"]["name"]
            if item.get("status", {}).get("phase") != "Bound":
                raise RuntimeError(f"The claim {namespace}/{claim} is not bound")
            self._helper(namespace, claim, image, _ANY_USER, _ANY_USER, read_only=True)
            user, group = (int(part) for part in self._run(namespace, OWNER).split())
            self._helper(namespace, claim, image, user, group, read_only=True)
            digests = json.loads(self._run(namespace, DIGEST))
            with (directory / "volumes" / f"{namespace}.{claim}").open("wb") as stream:
                packed = subprocess.run(
                    self._program(namespace, PACK),
                    stdin=subprocess.DEVNULL,
                    stdout=stream,
                    stderr=subprocess.PIPE,
                    timeout=3600,
                    check=False,
                )
            if packed.returncode != 0:
                raise RuntimeError(f"Reading {namespace}/{claim} failed: {packed.stderr.decode()}")
            self._remove_helper(namespace)
            volumes[f"{namespace}/{claim}"] = {"user": user, "group": group, "files": digests}
            print(f"Saved {namespace}/{claim}: {len(digests)} entries", flush=True)
        record = {
            "image": image,
            "objects": [_portable(item) for item in objects],
            # Every worker attempt in the copied journals was prepared before this time.
            "completed_at": datetime.now(UTC).isoformat(),
        }
        (directory / "objects.json").write_text(json.dumps({**record, "volumes": volumes}))

    def restore(self, directory: Path) -> None:
        """Put a saved copy into a cluster that does not hold the platform."""
        record = json.loads((directory / "objects.json").read_text())
        for namespace in platform_backup.STATE_NAMESPACES:
            if self._items(namespace, "persistentvolumeclaims"):
                raise RuntimeError(f"The cluster already holds volume claims in {namespace}")
        namespaces = platform_backup.state_namespaces()
        self.kubectl("apply", "--filename=-", document=_list(namespaces))
        claims = [item for item in record["objects"] if item["kind"] == "PersistentVolumeClaim"]
        others = [item for item in record["objects"] if item["kind"] != "PersistentVolumeClaim"]
        self.kubectl("apply", "--filename=-", document=_list(others))
        for item in claims:
            namespace, claim = item["metadata"]["namespace"], item["metadata"]["name"]
            volume = record["volumes"][f"{namespace}/{claim}"]
            self.kubectl("apply", "--filename=-", document=item)
            # The pod is the first consumer of the claim, which binds it to a new volume.
            self._helper(
                namespace, claim, record["image"], volume["user"], volume["group"], read_only=False
            )
            with (directory / "volumes" / f"{namespace}.{claim}").open("rb") as stream:
                written = subprocess.run(
                    self._program(namespace, UNPACK),
                    stdin=stream,
                    capture_output=True,
                    timeout=3600,
                    check=False,
                )
            if written.returncode != 0:
                raise RuntimeError(f"Writing {namespace}/{claim} failed: {written.stderr.decode()}")
            if json.loads(self._run(namespace, DIGEST)) != volume["files"]:
                raise RuntimeError(f"The files of {namespace}/{claim} differ from the saved ones")
            self._remove_helper(namespace)
            print(f"Restored {namespace}/{claim}: {len(volume['files'])} entries", flush=True)
        for _ in range(60):
            phases = {
                item["status"].get("phase")
                for namespace in platform_backup.STATE_NAMESPACES
                for item in self._items(namespace, "persistentvolumeclaims")
            }
            if phases <= {"Bound"}:
                break
            time.sleep(5)
        else:
            raise RuntimeError("A restored claim did not stay bound")
        # The copied cluster was deleted, so no worker of it runs any more.
        completed = datetime.fromisoformat(record["completed_at"])
        platform_backup.record_restore(
            self.kubectl, f"volume-copy-{completed.strftime('%Y%m%dT%H%M%SZ')}", completed
        )


def _list(items: list[dict[str, Any]]) -> dict[str, Any]:
    return {"apiVersion": "v1", "kind": "List", "items": items}


def _portable(item: dict[str, Any]) -> dict[str, Any]:
    """Return a manifest without what belongs to the cluster it was read from."""
    metadata = item["metadata"]
    kept: dict[str, Any] = {
        "apiVersion": item["apiVersion"],
        "kind": item["kind"],
        "metadata": {
            "name": metadata["name"],
            "namespace": metadata["namespace"],
            "labels": metadata.get("labels") or {},
            "annotations": {
                key: value
                for key, value in (metadata.get("annotations") or {}).items()
                if not key.startswith(_CLUSTER_ANNOTATIONS)
            },
        },
    }
    if item["kind"] == "PersistentVolumeClaim":
        kept["spec"] = {key: value for key, value in item["spec"].items() if key != "volumeName"}
    else:
        kept.update({key: item[key] for key in ("type", "data", "immutable") if key in item})
    return kept


def main(arguments: list[str] | None = None) -> int:
    """Run the command named on the command line."""
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("command", choices=("save", "restore"))
    parser.add_argument("--context", required=True, help="kubectl context of the cluster")
    parser.add_argument("--directory", type=Path, required=True, help="directory of the copy")
    options = parser.parse_args(arguments)
    copy = Copy(options.context)
    try:
        getattr(copy, options.command)(options.directory)
    except (RuntimeError, OSError, subprocess.TimeoutExpired) as error:
        print(f"volume_copy: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
