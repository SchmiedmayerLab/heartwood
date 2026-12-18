# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""The state helper of the cluster tests: its readers, its keys and its comparison."""

from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
import state
from kube import Cluster


def _read(program: str, path: Path) -> dict[str, Any]:
    output = subprocess.run(
        [sys.executable, "-I", "-c", program, str(path)], capture_output=True, text=True, check=True
    ).stdout
    found: dict[str, Any] = json.loads(output)
    return found


def _database(path: Path) -> sqlite3.Connection:
    database = sqlite3.connect(path)
    database.executescript(
        """
        CREATE TABLE project (id TEXT PRIMARY KEY, budget REAL);
        CREATE TABLE member (subject TEXT, project TEXT, role TEXT, PRIMARY KEY (project, subject));
        CREATE TABLE journal (entry TEXT);
        INSERT INTO project VALUES ('demo', 10.0), ('other', 5.0);
        INSERT INTO member VALUES ('subject-1', 'demo', 'owner');
        INSERT INTO member VALUES ('subject-2', 'demo', 'researcher');
        INSERT INTO journal VALUES ('first'), ('second');
        """
    )
    database.commit()
    return database


def test_the_sqlite_reader_keys_rows_by_primary_key_or_row_id(tmp_path: Path) -> None:
    path = tmp_path / "control.sqlite3"
    _database(path).close()
    tables = _read(state.SQLITE_READER, path)
    assert set(tables) == {"project", "member", "journal"}
    assert set(tables["project"]) == {state.row_key("demo"), state.row_key("other")}
    # A composite key in the order of the primary key's declaration.
    assert set(tables["member"]) == {
        state.row_key("demo", "subject-1"),
        state.row_key("demo", "subject-2"),
    }
    assert set(tables["journal"]) == {state.row_key(1), state.row_key(2)}


def test_a_changed_and_an_added_row_are_named_by_their_keys(tmp_path: Path) -> None:
    path = tmp_path / "control.sqlite3"
    database = _database(path)
    before = {f"control/{table}": rows for table, rows in _read(state.SQLITE_READER, path).items()}
    database.execute("UPDATE project SET budget = 12.0 WHERE id = 'demo'")
    database.execute("INSERT INTO journal VALUES ('third')")
    database.commit()
    database.close()
    after = {f"control/{table}": rows for table, rows in _read(state.SQLITE_READER, path).items()}
    found = state.differences(before, after)
    assert found == {
        "control/journal": state.Change(added=frozenset({state.row_key(3)})),
        "control/project": state.Change(changed=frozenset({state.row_key("demo")})),
    }
    assert state.describe(found) == "control/journal: 1 added\ncontrol/project: 1 changed"


def test_equal_snapshots_have_no_differences() -> None:
    snapshot = {"claims": {"a": "1"}, "objects": {}}
    assert state.differences(snapshot, snapshot) == {}
    assert state.describe({}) == "no differences"


def test_a_part_present_on_one_side_only_is_added_or_removed() -> None:
    found = state.differences({"jobs/operation": {"a": "1"}}, {"data/operation": {"b": "2"}})
    assert found == {
        "data/operation": state.Change(added=frozenset({"b"})),
        "jobs/operation": state.Change(removed=frozenset({"a"})),
    }


def _set_attribute(path: Path, name: str, value: str) -> None:
    """Set an extended attribute; the attribute functions of os exist on Linux only."""
    program = "import os, sys; os.setxattr(sys.argv[1], sys.argv[2], sys.argv[3].encode())"
    subprocess.run([sys.executable, "-I", "-c", program, str(path), name, value], check=True)


@pytest.mark.skipif(sys.platform != "linux", reason="extended attributes are read on Linux")
def test_the_object_reader_digests_content_and_user_attributes(tmp_path: Path) -> None:
    root = tmp_path / "data"
    item = root / "buckets" / "project-demo" / "datasets" / "table.csv"
    item.parent.mkdir(parents=True)
    item.write_bytes(b"a,b\n1,2\n")
    _set_attribute(item, "user.content-type", "text/csv")
    key = state.row_key("buckets/project-demo/datasets/table.csv")
    bucket = state.row_key("buckets/project-demo/")
    first = _read(state.OBJECT_READER, root)
    assert set(first) == {
        key,
        bucket,
        state.row_key("buckets/"),
        state.row_key("buckets/project-demo/datasets/"),
    }
    _set_attribute(item, "user.content-type", "text/plain")
    second = _read(state.OBJECT_READER, root)
    assert second[key] != first[key]
    item.write_bytes(b"a,b\n1,3\n")
    assert _read(state.OBJECT_READER, root)[key] not in {first[key], second[key]}
    # The metadata of a bucket is an attribute of its directory.
    _set_attribute(item.parents[1], "user.policy", "{}")
    assert _read(state.OBJECT_READER, root)[bucket] != first[bucket]


@pytest.mark.skipif(sys.platform != "linux", reason="extended attributes are read on Linux")
def test_a_rewritten_backup_of_the_accounts_is_named_by_its_key(tmp_path: Path) -> None:
    # Versitygw writes its accounts to iam/users.json and, before each change, the previous
    # accounts to iam/users.json.backup; an update that keeps the accounts changes the copy.
    root = tmp_path / "data"
    (root / "iam").mkdir(parents=True)
    accounts = b'{"accessAccounts":{"heartwood-data":{},"hw-jobs-demo":{}}}'
    (root / "iam" / "users.json").write_bytes(accounts)
    (root / state.IAM_BACKUP).write_bytes(b'{"accessAccounts":{"hw-jobs-demo":{}}}')
    before = {"objects": _read(state.OBJECT_READER, root)}
    (root / state.IAM_BACKUP).write_bytes(accounts)
    after = {"objects": _read(state.OBJECT_READER, root)}
    assert state.differences(before, after) == {
        "objects": state.Change(changed=frozenset({state.row_key(state.IAM_BACKUP)}))
    }


@pytest.mark.skipif(sys.platform != "linux", reason="extended attributes are read on Linux")
@pytest.mark.skipif(sys.platform == "linux" and os.geteuid() == 0, reason="root reads any mode")
def test_the_object_reader_fails_on_an_unreadable_directory_other_than_lost_and_found(
    tmp_path: Path,
) -> None:
    root = tmp_path / "data"
    (root / "lost+found").mkdir(parents=True)
    (root / "lost+found").chmod(0)
    bucket = root / "buckets" / "project-demo"
    bucket.mkdir(parents=True)
    try:
        assert state.row_key("buckets/project-demo/") in _read(state.OBJECT_READER, root)
        bucket.chmod(0)
        with pytest.raises(subprocess.CalledProcessError):
            _read(state.OBJECT_READER, root)
    finally:
        bucket.chmod(0o700)
        (root / "lost+found").chmod(0o700)


def test_keycloak_rows_are_digested_in_the_database() -> None:
    # Clients hold their secrets and key providers their keys, and the other rows can hold
    # a line break; each query selects the row's key and a digest PostgreSQL computes.
    for part in (
        "keycloak/clients",
        "keycloak/keys",
        "keycloak/credentials",
        "keycloak/role-mappings",
        "keycloak/group-memberships",
    ):
        query = state._POSTGRES[part][1]
        found = re.match(r"SELECT [\w.]+(?: \|\| '\|' \|\| [\w.]+)?, md5\(", query)
        assert found is not None, part
        # The digest's parenthesis closes where the selected columns end.
        depth = 1
        end = found.end()
        while depth:
            depth += {"(": 1, ")": -1}.get(query[end], 0)
            end += 1
        assert query[end:].startswith(" FROM "), part


@dataclass(frozen=True)
class Kubectl(Cluster):
    """A cluster whose kubectl answers from a table of argument fragments."""

    answers: dict[str, str] = field(default_factory=dict)
    calls: list[list[str]] = field(default_factory=list)

    def kubectl(self, *arguments: str, **_: Any) -> subprocess.CompletedProcess[str]:  # noqa: ANN401
        self.calls.append(list(arguments))
        joined = " ".join(arguments)
        for fragment, output in self.answers.items():
            if fragment in joined:
                return subprocess.CompletedProcess(list(arguments), 0, output, "")
        return subprocess.CompletedProcess(list(arguments), 1, "", "not found")


def test_postgres_rows_are_keyed_by_their_first_column_and_digested() -> None:
    cluster = Kubectl(
        "kind-synthetic",
        answers={
            "--dbname=keycloak": "id-1\tid-1|realm|researcher-one\nid-2\tid-2|realm|other\n",
            "--dbname=litellm": "hash-1\thash-1|0.25|10|f\n",
        },
    )
    found = state.postgres_rows(cluster)
    assert set(found) == {
        "keycloak/users",
        "keycloak/clients",
        "keycloak/realms",
        "keycloak/credentials",
        "keycloak/role-mappings",
        "keycloak/group-memberships",
        "keycloak/keys",
        "litellm/keys",
    }
    assert set(found["keycloak/users"]) == {state.row_key("id-1"), state.row_key("id-2")}
    assert set(found["litellm/keys"]) == {state.row_key("hash-1")}
    # Only digests leave the database.
    assert "researcher-one" not in json.dumps(found)
    assert all(call[:2] == ["exec", "--namespace=heartwood-platform"] for call in cluster.calls)


def test_a_failed_read_fails_the_snapshot() -> None:
    with pytest.raises(RuntimeError, match="kubectl exec"):
        state.postgres_rows(Kubectl("kind-synthetic"))


def test_claims_are_keyed_by_namespace_and_name() -> None:
    claims = {
        "items": [
            {
                "metadata": {"namespace": "heartwood-platform", "name": "data-heartwood-control-0"},
                "spec": {"volumeName": "pvc-1"},
                "status": {"phase": "Bound"},
            }
        ]
    }
    found = state.claims(
        Kubectl("kind-synthetic", answers={"get persistentvolumeclaims": json.dumps(claims)})
    )
    assert set(found) == {state.row_key("heartwood-platform", "data-heartwood-control-0")}
    rebound = json.loads(json.dumps(claims))
    rebound["items"][0]["spec"]["volumeName"] = "pvc-2"
    other = state.claims(
        Kubectl("kind-synthetic", answers={"get persistentvolumeclaims": json.dumps(rebound)})
    )
    assert state.differences({"claims": found}, {"claims": other}) == {
        "claims": state.Change(changed=frozenset(found))
    }
