# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""Hash chains of JSON records.

Each record names its position, the hash of the record before it and its own hash. A
record's hash is the SHA-256 digest of its canonical JSON with its own hash field set to
null, so changing any field of a record, or removing, inserting or reordering records,
breaks the chain. The session audit log and the operation journal of a platform use these
functions.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from typing import Literal

HashChainFailure = Literal["sequence gap", "previous hash mismatch", "hash mismatch"]


class HashChainError(ValueError):
    """A record breaks its chain; ``index`` is its position and ``failure`` the broken link."""

    def __init__(self, index: int, failure: HashChainFailure) -> None:
        """Name the first record that breaks the chain and how it breaks it."""
        super().__init__(f"{failure} at record {index}")
        self.index = index
        self.failure: HashChainFailure = failure


def canonical_json(value: object) -> str:
    """Return the canonical JSON text of a value: sorted keys, no spaces, ASCII only."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def record_hash(record: Mapping[str, object], *, hash_field: str) -> str:
    """Return the hash of a record, computed with its ``hash_field`` set to null."""
    payload = {**record, hash_field: None}
    return f"sha256:{hashlib.sha256(canonical_json(payload).encode('utf-8')).hexdigest()}"


def verify_hash_chain(
    records: Sequence[Mapping[str, object]],
    *,
    sequence_field: str,
    previous_field: str,
    hash_field: str,
) -> str | None:
    """Verify that records form one chain from position zero and return its last hash.

    Raises ``HashChainError`` for the first record whose position, link or hash is wrong.
    """
    previous: str | None = None
    for index, record in enumerate(records):
        sequence = record.get(sequence_field)
        if not isinstance(sequence, int) or isinstance(sequence, bool) or sequence != index:
            raise HashChainError(index, "sequence gap")
        if record.get(previous_field) != previous:
            raise HashChainError(index, "previous hash mismatch")
        current = record.get(hash_field)
        if current != record_hash(record, hash_field=hash_field):
            raise HashChainError(index, "hash mismatch")
        assert isinstance(current, str)
        previous = current
    return previous
