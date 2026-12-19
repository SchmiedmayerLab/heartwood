# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""The logical state of the platform's stores, to compare before and after an operation.

`snapshot` reads every store of the platform through kubectl and returns its parts, each
a mapping from the key of a row to the digest of the row:

- `control/TABLE`, `data/TABLE` and `jobs/TABLE`: each row of each table of the SQLite
  databases of the control, data and job services, keyed by the primary key, or by the
  row ID in a table without one;
- `keycloak/users`, `keycloak/clients`, `keycloak/realms` and `keycloak/credentials`:
  Keycloak's users, clients, realms and the users' credentials, keyed by their IDs;
- `keycloak/role-mappings` and `keycloak/group-memberships`: each user's realm and client
  roles and groups, keyed by the user and the role or group;
- `keycloak/keys`: each key provider of a realm with its configuration, which holds the
  realm's signing keys, keyed by the provider's ID;
- `litellm/keys`: each LiteLLM virtual key with its spend, budget and blocked flag,
  keyed by the key's hash;
- `objects`: each file of the object store with its content and each directory, both with
  their `user.*` extended attributes, which hold the metadata of objects and buckets, keyed
  by the path, which ends in `/` for a directory;
- `claims`: each persistent volume claim with its volume and phase, keyed by its
  namespace and name.

Keys and rows are digests, so a snapshot holds no content, name or secret of the stores.
`row_key` computes the key of known values, and `differences` names the rows that one
snapshot adds, removes or changes against another.
The object store is read by a pod that mounts its claim read-only on its node.

`homes` reads the home volume of each session without a gateway pod in the same way: each
file with its content and attributes, keyed by the session's claim and the path. It is
not part of `snapshot`, because a running gateway keeps writing to its home volume.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from kube import Cluster

PLATFORM = "heartwood-platform"
# The service, its pod and container, and its database.
SQLITE = (
    ("control", "heartwood-control-0", "control", "/var/lib/heartwood-control/control.sqlite3"),
    ("data", "heartwood-data-0", "data", "/var/lib/heartwood-data/data.sqlite3"),
    ("jobs", "heartwood-jobs-0", "jobs", "/var/lib/heartwood-jobs/jobs.sqlite3"),
)
PYTHON = "/opt/heartwood-platform/.venv/bin/python"
OBJECT_STORE = "versitygw-0"
OBJECT_CLAIM = "data-versitygw-0"
# The copy of the object store's accounts that versitygw writes before each change of an
# account, with the accounts as they were before that change. Versitygw never reads it.
IAM_BACKUP = "iam/users.json.backup"
_READER = "hw-state-reader"
SESSIONS = "heartwood-sessions"
_HOME_PREFIX = "hw-home-"
# The user of the gateway pods, which owns the files of the home volumes.
_HOME_USER = 10001

Snapshot = dict[str, dict[str, str]]

# Shared by the programs that run in the pods: the key of a row from its key values.
_KEY = """
import hashlib, json
def key(values):
    return hashlib.sha256(json.dumps(list(values), default=str).encode()).hexdigest()[:24]
"""

# Reads every table of a SQLite database, opened read-only, as {table: {key: digest}}.
SQLITE_READER = (
    _KEY
    + """
import sqlite3, sys
database = sqlite3.connect("file:" + sys.argv[1] + "?mode=ro", uri=True)
found = {}
tables = database.execute(
    "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
).fetchall()
for (table,) in tables:
    columns = database.execute(f'PRAGMA table_info("{table}")').fetchall()
    primary = [f'"{column[1]}"' for column in sorted(columns, key=lambda c: c[5]) if column[5]]
    keys = primary or ["rowid"]
    rows = {}
    for row in database.execute(f'SELECT {", ".join(keys)}, * FROM "{table}"'):
        rows[key(row[: len(keys)])] = hashlib.sha256(repr(row[len(keys):]).encode()).hexdigest()
    found[table] = rows
print(json.dumps(found))
"""
)

# Reads every file below a directory with its content and its user.* attributes. Further
# arguments precede the path in the key of each row.
OBJECT_READER = (
    _KEY
    + """
import os, sys
root, prefix = sys.argv[1], sys.argv[2:]
found = {}
def attributes(path, digest):
    for attribute in sorted(os.listxattr(path, follow_symlinks=False)):
        if attribute.startswith("user."):
            value = os.getxattr(path, attribute, follow_symlinks=False)
            digest.update(b"\\0" + attribute.encode() + b"\\0" + value)
def refuse(error):
    # Only the file system's own lost+found, which holds no object, may stay unread.
    if error.filename != os.path.join(root, "lost+found"):
        raise error
for directory, directories, names in os.walk(root, onerror=refuse):
    for name in directories:
        # Buckets and directory objects keep their metadata on the directory.
        path = os.path.join(directory, name)
        digest = hashlib.sha256(b"directory")
        attributes(path, digest)
        found[key([*prefix, os.path.relpath(path, root) + "/"])] = digest.hexdigest()
    for name in names:
        path = os.path.join(directory, name)
        digest = hashlib.sha256()
        with open(path, "rb") as stream:
            for block in iter(lambda: stream.read(1 << 20), b""):
                digest.update(block)
        attributes(path, digest)
        found[key([*prefix, os.path.relpath(path, root)])] = digest.hexdigest()
print(json.dumps(found))
"""
)

# Each query returns the key and the text of each row, or a digest of a row whose text can
# hold a line break or a secret, so no client secret or key material leaves the database;
# the text is digested here.
_POSTGRES = {
    "keycloak/users": (
        "keycloak",
        "SELECT id, concat_ws('|', id, realm_id, username, email, enabled, federation_link) "
        "FROM user_entity",
    ),
    "keycloak/clients": (
        "keycloak",
        "SELECT id, md5(concat_ws('|', id, realm_id, client_id, enabled, secret, protocol)) "
        "FROM client",
    ),
    "keycloak/realms": ("keycloak", "SELECT id, concat_ws('|', id, name, enabled) FROM realm"),
    "keycloak/credentials": (
        "keycloak",
        "SELECT entry.id, md5(entry::text) FROM credential AS entry",
    ),
    "keycloak/role-mappings": (
        "keycloak",
        "SELECT entry.user_id || '|' || entry.role_id, md5(entry::text) "
        "FROM user_role_mapping AS entry",
    ),
    "keycloak/group-memberships": (
        "keycloak",
        "SELECT entry.user_id || '|' || entry.group_id, md5(entry::text) "
        "FROM user_group_membership AS entry",
    ),
    "keycloak/keys": (
        "keycloak",
        "SELECT component.id, md5(concat_ws('|', component.id, component.parent_id, "
        "component.provider_id, string_agg(config.name || '=' || coalesce(config.value, ''), '|' "
        "ORDER BY config.name, config.value))) FROM component "
        "LEFT JOIN component_config AS config "
        "ON config.component_id = component.id "
        "WHERE component.provider_type = 'org.keycloak.keys.KeyProvider' GROUP BY component.id",
    ),
    "litellm/keys": (
        "litellm",
        "SELECT token, concat_ws('|', token, spend, max_budget, blocked) "
        'FROM "LiteLLM_VerificationToken"',
    ),
}


def row_key(*values: Any) -> str:  # noqa: ANN401
    """The key under which a snapshot holds the row with these key values."""
    return hashlib.sha256(json.dumps(list(values), default=str).encode()).hexdigest()[:24]


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _run(cluster: Cluster, *arguments: str) -> str:
    result = cluster.kubectl(*arguments)
    if result.returncode != 0:
        raise RuntimeError(f"kubectl {' '.join(arguments[:4])} failed: {result.stderr.strip()}")
    return result.stdout


def _exec(cluster: Cluster, pod: str, container: str, *command: str) -> str:
    return _run(cluster, "exec", f"--namespace={PLATFORM}", pod, "-c", container, "--", *command)


def sqlite_tables(cluster: Cluster) -> Snapshot:
    """Each table of the SQLite databases of the control, data and job services."""
    found: Snapshot = {}
    for service, pod, container, path in SQLITE:
        tables = json.loads(_exec(cluster, pod, container, PYTHON, "-I", "-c", SQLITE_READER, path))
        found.update({f"{service}/{table}": rows for table, rows in tables.items()})
    return found


def postgres_rows(cluster: Cluster) -> Snapshot:
    """The Keycloak and LiteLLM rows of the snapshot."""
    found: Snapshot = {}
    for part, (database, query) in _POSTGRES.items():
        output = _exec(
            cluster,
            "postgresql-0",
            "postgresql",
            "psql",
            "--username=postgres",
            f"--dbname={database}",
            "--no-psqlrc",
            "--set=ON_ERROR_STOP=1",
            "--tuples-only",
            "--no-align",
            "--field-separator=\t",
            f"--command={query}",
        )
        rows: dict[str, str] = {}
        for line in output.splitlines():
            if line:
                key, _, text = line.partition("\t")
                rows[row_key(key)] = _digest(text)
        found[part] = rows
    return found


def _control_image(cluster: Cluster) -> str:
    control = json.loads(
        _run(cluster, "get", f"--namespace={PLATFORM}", "pod", "heartwood-control-0", "-o", "json")
    )
    (image,) = [
        item["image"] for item in control["spec"]["containers"] if item["name"] == "control"
    ]
    return str(image)


def _reader_pod(cluster: Cluster) -> dict[str, Any]:
    """A pod that mounts the object store's claim read-only on the store's node."""
    store = json.loads(
        _run(cluster, "get", f"--namespace={PLATFORM}", "pod", OBJECT_STORE, "-o", "json")
    )
    # The claim is ReadWriteOnce, so the reader runs on the node that has it attached.
    return _reader(cluster, PLATFORM, OBJECT_CLAIM, 65532, store["spec"]["nodeName"])


def _reader(
    cluster: Cluster, namespace: str, claim: str, user: int, node: str | None
) -> dict[str, Any]:
    """A pod that mounts a claim read-only as a user, on a node when one is given."""
    return {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {"name": _READER, "namespace": namespace},
        "spec": {
            **({"nodeName": node} if node else {}),
            "restartPolicy": "Never",
            "automountServiceAccountToken": False,
            "enableServiceLinks": False,
            "securityContext": {
                "runAsNonRoot": True,
                "runAsUser": user,
                "runAsGroup": user,
                "seccompProfile": {"type": "RuntimeDefault"},
            },
            "containers": [
                {
                    "name": "reader",
                    "image": _control_image(cluster),
                    "command": ["sleep", "3600"],
                    "securityContext": {
                        "allowPrivilegeEscalation": False,
                        "readOnlyRootFilesystem": True,
                        "capabilities": {"drop": ["ALL"]},
                    },
                    "resources": {"requests": {"cpu": "10m", "memory": "64Mi"}},
                    "volumeMounts": [{"name": "data", "mountPath": "/data", "readOnly": True}],
                }
            ],
            "volumes": [
                {
                    "name": "data",
                    "persistentVolumeClaim": {"claimName": claim, "readOnly": True},
                }
            ],
        },
    }


def objects(cluster: Cluster) -> dict[str, str]:
    """Each file of the object store's volume, with its content and its attributes."""
    return _read(cluster, _reader_pod(cluster))


def _read(cluster: Cluster, pod: dict[str, Any], *prefix: str) -> dict[str, str]:
    """The files of the claim that a reader pod mounts, keyed by a prefix and their paths."""
    namespace = pod["metadata"]["namespace"]
    _delete_reader(cluster, namespace)
    cluster.apply(pod)
    try:
        _run(
            cluster,
            "wait",
            f"--namespace={namespace}",
            "--for=condition=Ready",
            f"pod/{_READER}",
            "--timeout=300s",
        )
        program = (PYTHON, "-I", "-c", OBJECT_READER, "/data", *prefix)
        found: dict[str, str] = json.loads(
            _run(
                cluster, "exec", f"--namespace={namespace}", _READER, "-c", "reader", "--", *program
            )
        )
        return found
    finally:
        _delete_reader(cluster, namespace)


def _delete_reader(cluster: Cluster, namespace: str) -> None:
    cluster.kubectl(
        "delete", f"--namespace={namespace}", "pod", _READER, "--ignore-not-found", "--wait"
    )


def homes(cluster: Cluster) -> dict[str, str]:
    """Each file of the home volume of each session whose gateway does not run.

    A row is keyed by the claim and the path. The home volume of a session with a gateway
    pod is left out, because the gateway writes to it.
    """
    pods = json.loads(_run(cluster, "get", f"--namespace={SESSIONS}", "pods", "-o", "json"))
    mounted = {
        volume["persistentVolumeClaim"]["claimName"]
        for pod in pods["items"]
        for volume in pod["spec"].get("volumes", [])
        if "persistentVolumeClaim" in volume
    }
    claims = json.loads(
        _run(cluster, "get", f"--namespace={SESSIONS}", "persistentvolumeclaims", "-o", "json")
    )
    found: dict[str, str] = {}
    for item in claims["items"]:
        name = item["metadata"]["name"]
        if name.startswith(_HOME_PREFIX) and name not in mounted:
            found.update(_read(cluster, _reader(cluster, SESSIONS, name, _HOME_USER, None), name))
    return found


def claims(cluster: Cluster) -> dict[str, str]:
    """Each persistent volume claim of the cluster with its volume and phase."""
    items = json.loads(
        _run(cluster, "get", "persistentvolumeclaims", "--all-namespaces", "-o", "json")
    )
    found: dict[str, str] = {}
    for item in items["items"]:
        metadata = item["metadata"]
        row = [metadata["namespace"], metadata["name"], item["spec"].get("volumeName", "")]
        found[row_key(metadata["namespace"], metadata["name"])] = _digest(
            json.dumps([*row, item.get("status", {}).get("phase", "")])
        )
    return found


def snapshot(cluster: Cluster) -> Snapshot:
    """The logical state of every store of the platform."""
    found = sqlite_tables(cluster)
    found.update(postgres_rows(cluster))
    found["objects"] = objects(cluster)
    found["claims"] = claims(cluster)
    return found


@dataclass(frozen=True)
class Change:
    """The keys of the rows that a part gained, lost and changed."""

    added: frozenset[str] = frozenset()
    removed: frozenset[str] = frozenset()
    changed: frozenset[str] = frozenset()

    def __str__(self) -> str:
        counts = (("added", self.added), ("removed", self.removed), ("changed", self.changed))
        return ", ".join(f"{len(keys)} {name}" for name, keys in counts if keys)


def differences(
    before: Mapping[str, Mapping[str, str]], after: Mapping[str, Mapping[str, str]]
) -> dict[str, Change]:
    """The parts whose rows differ between two snapshots, with the keys of those rows."""
    found = {}
    for part in sorted(set(before) | set(after)):
        old, new = before.get(part, {}), after.get(part, {})
        change = Change(
            added=frozenset(new.keys() - old.keys()),
            removed=frozenset(old.keys() - new.keys()),
            changed=frozenset(key for key in old.keys() & new.keys() if old[key] != new[key]),
        )
        if change.added or change.removed or change.changed:
            found[part] = change
    return found


def describe(found: Mapping[str, Change]) -> str:
    """One line for each part that differs, for an assertion message."""
    return "\n".join(f"{part}: {change}" for part, change in found.items()) or "no differences"
