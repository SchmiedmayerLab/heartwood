# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

from __future__ import annotations

from collections.abc import Callable

import pytest

from heartwood.schemas.hash_chain import HashChainError, record_hash, verify_hash_chain

_FIELDS = {"sequence_field": "sequence", "previous_field": "previous", "hash_field": "hash"}


def _chain(*values: str) -> list[dict[str, object]]:
    records: list[dict[str, object]] = []
    previous: str | None = None
    for sequence, value in enumerate(values):
        record: dict[str, object] = {
            "sequence": sequence,
            "value": value,
            "previous": previous,
            "hash": None,
        }
        record["hash"] = record_hash(record, hash_field="hash")
        previous = str(record["hash"])
        records.append(record)
    return records


def test_a_chain_verifies_and_returns_its_last_hash() -> None:
    records = _chain("first", "second", "third")
    assert verify_hash_chain(records, **_FIELDS) == records[-1]["hash"]
    assert verify_hash_chain([], **_FIELDS) is None


def test_the_hash_ignores_the_hash_field_and_key_order() -> None:
    record = {"b": 1, "a": "x", "hash": "anything"}
    assert record_hash(record, hash_field="hash") == record_hash(
        {"hash": None, "a": "x", "b": 1}, hash_field="hash"
    )
    assert record_hash(record, hash_field="hash").startswith("sha256:")


def _relink(records: list[dict[str, object]]) -> None:
    records[2].update(previous=records[0]["hash"])


@pytest.mark.parametrize(
    ("change", "index", "failure"),
    [
        (lambda records: records[1].update(value="changed"), 1, "hash mismatch"),
        (lambda records: records.pop(1), 1, "sequence gap"),
        (lambda records: records.reverse(), 0, "sequence gap"),
        (_relink, 2, "previous hash mismatch"),
        (lambda records: records[0].update(sequence=True), 0, "sequence gap"),
    ],
)
def test_a_changed_chain_fails_at_the_first_broken_record(
    change: Callable[[list[dict[str, object]]], object], index: int, failure: str
) -> None:
    records = _chain("first", "second", "third")
    change(records)
    with pytest.raises(HashChainError) as raised:
        verify_hash_chain(records, **_FIELDS)
    assert (raised.value.index, raised.value.failure) == (index, failure)
