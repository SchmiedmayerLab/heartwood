# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""The operation journal: one hash-chained entry for each platform operation.

An entry records who asked for which operation through which channel, and its outcome:
applied, refused with the reason, or failed. Each entry names the hash of the entry
before it, so a changed, removed or reordered entry breaks the chain. The control
service verifies the chain at start and refuses to start on a broken one. Entries
name researchers by their researcher identifiers and hold no subject.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Literal

from heartwood.schemas.hash_chain import (
    HashChainError,
    canonical_json,
    record_hash,
    verify_hash_chain,
)

Outcome = Literal["applied", "refused", "failed"]
# The channel of a console token, and of a project token from a session's gateway.
Channel = Literal["console", "session"]

_SCHEMA = """
CREATE TABLE IF NOT EXISTS operation_journal (
    sequence INTEGER PRIMARY KEY,
    entry TEXT NOT NULL
) STRICT
"""
_CHAIN = {
    "sequence_field": "sequence",
    "previous_field": "previous_hash",
    "hash_field": "entry_hash",
}


class JournalIntegrityError(Exception):
    """The journal's hash chain is broken."""


class Journal:
    """The hash-chained operation journal in the control service's database."""

    def __init__(self, path: Path) -> None:
        """Open the journal in the database at a path."""
        self._path = path
        with self._transaction() as connection:
            connection.execute(_SCHEMA)

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        connection = sqlite3.connect(self._path, timeout=30, isolation_level=None)
        try:
            connection.execute("BEGIN IMMEDIATE")
            yield connection
            connection.execute("COMMIT")
        except BaseException:
            if connection.in_transaction:
                connection.execute("ROLLBACK")
            raise
        finally:
            connection.close()

    @staticmethod
    def append(
        connection: sqlite3.Connection,
        *,
        recorded_at: datetime,
        actor: str,
        channel: Channel,
        operation: dict[str, object],
        outcome: Outcome,
        reason: str | None = None,
    ) -> dict[str, object]:
        """Append an entry in the caller's write transaction and return it.

        The entry commits with the change it records, or not at all.
        """
        row = connection.execute(
            "SELECT sequence, entry FROM operation_journal ORDER BY sequence DESC LIMIT 1"
        ).fetchone()
        previous: str | None = None
        sequence = 0
        if row is not None:
            last = json.loads(row[1])
            # The newest entry is checked before the chain grows from it.
            if last.get("sequence") != row[0] or last.get("entry_hash") != record_hash(
                last, hash_field="entry_hash"
            ):
                raise JournalIntegrityError(f"the journal entry {row[0]} was changed")
            previous = last["entry_hash"]
            sequence = row[0] + 1
        entry: dict[str, object] = {
            "sequence": sequence,
            "recorded_at": recorded_at.isoformat(),
            "actor": actor,
            "channel": channel,
            "operation": operation,
            "outcome": outcome,
            "reason": reason,
            "previous_hash": previous,
            "entry_hash": None,
        }
        entry["entry_hash"] = record_hash(entry, hash_field="entry_hash")
        connection.execute(
            "INSERT INTO operation_journal VALUES (?, ?)", (sequence, canonical_json(entry))
        )
        return entry

    def entries(self) -> list[dict[str, object]]:
        """Return every entry after verifying the whole chain."""
        with self._transaction() as connection:
            rows = connection.execute(
                "SELECT sequence, entry FROM operation_journal ORDER BY sequence"
            ).fetchall()
        entries: list[dict[str, object]] = [json.loads(row[1]) for row in rows]
        try:
            verify_hash_chain(entries, **_CHAIN)
        except HashChainError as error:
            raise JournalIntegrityError(
                f"the journal entry {rows[error.index][0]} breaks the chain: {error.failure}"
            ) from None
        return entries

    def verify(self) -> str | None:
        """Verify the whole chain and return the hash of its newest entry."""
        entries = self.entries()
        return None if not entries else str(entries[-1]["entry_hash"])
