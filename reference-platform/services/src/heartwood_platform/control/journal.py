# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""The operation journal: hash-chained entries for the decisions on platform operations.

An entry records who asked for which operation through which channel, and its outcome:
applied, refused with the reason, or failed. An operation that acts outside the database
gets an accepted entry when it is decided and a second entry, naming the first as its
decision, with the outcome of the action. A request that another person decides gets a
waiting entry when it is submitted, with its operation identifier, the digest of the
proposal it was submitted on and, from a session, the session; each later entry about
it, a decision, a withdrawal or its expiry, names the waiting entry as its request.
Each entry names the hash of the entry before it, so a changed, removed or reordered
entry breaks the chain; removing the newest entries is not detected, because nothing
records the expected newest entry. The control service verifies the chain at start and
refuses to start on a broken one. Entries name researchers by their researcher
identifiers and hold no subject.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator, Mapping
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

Outcome = Literal[
    "accepted", "applied", "refused", "failed", "waiting", "denied", "withdrawn", "expired"
]
# The channel of a console token from the console's page or from the command line client
# through the console, of a project token from a session's gateway, and of the control
# service's own decisions, such as idle stops.
Channel = Literal["console", "cli", "agent", "platform"]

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
        operation: Mapping[str, object],
        outcome: Outcome,
        reason: str | None = None,
        decision: int | None = None,
        request: int | None = None,
        operation_id: str | None = None,
        session: str | None = None,
        proposal_sha256: str | None = None,
    ) -> dict[str, object]:
        """Append an entry in the caller's write transaction and return it.

        The entry commits with the change it records, or not at all. ``decision`` is the
        sequence of the accepted entry whose outcome this entry records, and ``request``
        the sequence of the waiting entry of the request it decides, withdraws or expires.
        ``operation_id``, ``session`` and ``proposal_sha256`` bind an entry of a request
        to the operation that sent it. The initial decision on a confirmed direct
        operation also records its review in ``proposal_sha256``.
        """
        row = connection.execute(
            "SELECT sequence, entry FROM operation_journal ORDER BY sequence DESC LIMIT 1"
        ).fetchone()
        previous: str | None = None
        sequence = 0
        if row is not None:
            last = _entry(row[0], row[1])
            # The newest entry is checked before the chain grows from it.
            if last.get("sequence") != row[0] or last.get("entry_hash") != record_hash(
                last, hash_field="entry_hash"
            ):
                raise JournalIntegrityError(f"the journal entry {row[0]} was changed")
            previous = str(last["entry_hash"])
            sequence = row[0] + 1
        entry: dict[str, object] = {
            "sequence": sequence,
            "recorded_at": recorded_at.isoformat(),
            "actor": actor,
            "channel": channel,
            "operation": dict(operation),
            "outcome": outcome,
            "reason": reason,
            "decision": decision,
            "request": request,
            "operation_id": operation_id,
            "session": session,
            "proposal_sha256": proposal_sha256,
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
        entries = [_entry(row[0], row[1]) for row in rows]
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


def _entry(sequence: int, text: str) -> dict[str, object]:
    try:
        entry = json.loads(text)
    except ValueError:
        entry = None
    if not isinstance(entry, dict):
        raise JournalIntegrityError(f"the journal entry {sequence} is not a JSON object")
    return entry
