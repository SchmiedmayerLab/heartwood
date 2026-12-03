# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""Admission and completion evidence for hosted worker keys.

The proxy's accounting ledger owns all spend. These rows identify only which
admitted calls can still create a charge and which of their deliveries are pending.
"""

from __future__ import annotations

from asyncio import Lock
from collections.abc import Mapping, Sequence
from datetime import timedelta
from hashlib import sha256
from math import isfinite
from uuid import uuid4

from litellm.repositories.accounting_delivery_repository import LedgerDatabase, LedgerTransaction
from litellm.types.utils import UnreportedUsage, Usage

_TIMEOUT = timedelta(seconds=10)
_SCHEMA = "CREATE SCHEMA IF NOT EXISTS heartwood_inference"
_CREATION_FENCES = """
CREATE TABLE IF NOT EXISTS heartwood_inference.key_creation_fence (
    token text PRIMARY KEY CHECK (token ~ '^[0-9a-f]{64}$')
)
"""
_CREATION_LOCK = """
CREATE OR REPLACE FUNCTION heartwood_inference.lock_key_creation(token text)
RETURNS void LANGUAGE sql VOLATILE AS $$
    SELECT pg_advisory_xact_lock(hashtextextended('heartwood:key-creation:' || token, 0))
$$
"""
# Under READ COMMITTED the volatile trigger takes a fresh snapshot after it
# acquires the lock, even if the INSERT's original snapshot preceded the fence.
_GUARD_CREATION = """
CREATE OR REPLACE FUNCTION heartwood_inference.guard_key_creation()
RETURNS trigger LANGUAGE plpgsql VOLATILE AS $$
BEGIN
    IF TG_OP = 'UPDATE' AND NEW.token = OLD.token THEN
        RETURN NEW;
    END IF;
    IF current_setting('transaction_isolation') NOT IN ('read committed', 'read uncommitted') THEN
        RAISE EXCEPTION 'Key creation requires read committed isolation';
    END IF;
    PERFORM heartwood_inference.lock_key_creation(NEW.token);
    IF EXISTS (SELECT 1 FROM heartwood_inference.key_creation_fence WHERE token = NEW.token) THEN
        RAISE EXCEPTION 'Key creation is fenced' USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END;
$$
"""
_CREATION_TRIGGER = """
CREATE OR REPLACE TRIGGER heartwood_key_creation_fence
BEFORE INSERT OR UPDATE OF token ON "LiteLLM_VerificationToken"
FOR EACH ROW WHEN (NEW.token ~ '^[0-9a-f]{64}$')
EXECUTE FUNCTION heartwood_inference.guard_key_creation()
"""
_FENCE_CREATION = """
INSERT INTO heartwood_inference.key_creation_fence (token)
SELECT $1::text FROM heartwood_inference.lock_key_creation($1::text)
ON CONFLICT (token) DO NOTHING
"""
_CREATION_FENCED = "SELECT 1 FROM heartwood_inference.key_creation_fence WHERE token = $1"
_REQUESTS = """
CREATE TABLE IF NOT EXISTS heartwood_inference.request (
    id text PRIMARY KEY,
    token text NOT NULL REFERENCES "LiteLLM_VerificationToken"(token) ON DELETE CASCADE,
    sealed boolean NOT NULL DEFAULT false,
    has_delivery boolean NOT NULL DEFAULT false
)
"""
_REQUESTS_INDEX = """
CREATE INDEX IF NOT EXISTS request_token ON heartwood_inference.request (token)
"""
_DELIVERIES = """
CREATE TABLE IF NOT EXISTS heartwood_inference.pending_delivery (
    id text PRIMARY KEY,
    request_id text NOT NULL REFERENCES heartwood_inference.request(id) ON DELETE CASCADE
)
"""
_DELIVERIES_INDEX = """
CREATE INDEX IF NOT EXISTS pending_delivery_request
ON heartwood_inference.pending_delivery (request_id)
"""
_LOCK_KEY = """
SELECT blocked, spend FROM "LiteLLM_VerificationToken"
WHERE token = $1 AND metadata->>'purpose' = 'worker' AND metadata->>'heartwood_accounting' = '1'
FOR UPDATE
"""


class MissingWorkerKeyError(Exception):
    """The proxy has no matching worker key."""


class AccountingProducer:
    """An in-process owner of one or more durable accounting deliveries."""

    def __init__(self, request: RequestAccounting) -> None:
        """Associate the writer with the authenticated admission."""
        self.request = request
        self.deliveries = 0


class RequestAccounting:
    """Close a durable admission only after the route and its producers finish."""

    def __init__(self, database: LedgerDatabase, call_id: str) -> None:
        """Hold a request open while its route can schedule accounting work."""
        self.database = database
        self.call_id = call_id
        self.dispatched = False
        self._pending: set[AccountingProducer] = set()
        self.success: AccountingProducer | None = None
        self._closing_lock = Lock()
        self._route_done = False
        self._saw_terminal_receipt = False
        self._has_delivery = False
        self._sealed = False

    def register(self) -> AccountingProducer:
        """Register a producer before handing its work to an asynchronous queue."""
        if self._route_done:
            raise ValueError("accounting was scheduled after the route closed")
        producer = AccountingProducer(self)
        self._pending.add(producer)
        return producer

    def expect_success(self) -> None:
        """Register the assembled success writer before its callback is scheduled."""
        if self.success is None:
            self.success = self.register()

    async def finish_success(self) -> None:
        """Confirm the success callback durably enqueued its charge record."""
        if self.success is None or self.success.deliveries != 1:
            raise ValueError("the success accounting producer has no durable receipt")
        await self.finish(self.success)

    async def finish(self, producer: AccountingProducer) -> None:
        """Accept a producer's durable enqueue or an explicit no-charge outcome."""
        self._pending.remove(producer)
        self._saw_terminal_receipt = True
        self._has_delivery |= producer.deliveries > 0
        await self._try_seal()

    async def close_route(self) -> None:
        """Declare that response handling can no longer start a new producer."""
        self._route_done = True
        await self._try_seal()

    async def _try_seal(self) -> None:
        async with self._closing_lock:
            if (
                self._sealed
                or not self._route_done
                or self._pending
                or not self._saw_terminal_receipt
            ):
                return
            async with self.database.tx(timeout=_TIMEOUT) as transaction:
                await seal(transaction, self.call_id, no_charge=not self._has_delivery)
            self._sealed = True


def fresh_call_id() -> str:
    """Assign an identity independent of headers supplied by the caller."""
    return f"hw-{uuid4().hex}"


def has_reported_chat_usage(usage: object) -> bool:
    """Distinguish actual token counts from missing counts normalized to zero."""
    return (
        isinstance(usage, Usage)
        and not isinstance(usage, UnreportedUsage)
        and usage._heartwood_has_reported_counts
    )


def is_worker(metadata: object) -> bool:
    """Identify a key minted for a Heartwood worker from its authenticated metadata."""
    return isinstance(metadata, Mapping) and metadata.get("purpose") == "worker"


def mark_success(logging: object) -> None:
    """Register asynchronous writes on the logging object created by the proxy."""
    accounting = getattr(logging, "_heartwood_accounting", None)
    if isinstance(accounting, RequestAccounting):
        accounting.expect_success()


def token_hash(token: str) -> str:
    """Match the database identity used by the proxy for a virtual key."""
    return sha256(token.encode()).hexdigest() if token.startswith("sk-") else token


async def install(database: LedgerDatabase) -> None:
    """Install tracking before the proxy can admit a worker request."""
    async with database.tx(timeout=_TIMEOUT) as transaction:
        for statement in (
            _SCHEMA,
            _REQUESTS,
            _REQUESTS_INDEX,
            _DELIVERIES,
            _DELIVERIES_INDEX,
            _CREATION_FENCES,
            _CREATION_LOCK,
            _GUARD_CREATION,
            _CREATION_TRIGGER,
        ):
            await transaction.execute_raw(statement)


async def fence_creation(database: LedgerDatabase, token: str) -> None:
    """Commit a durable tombstone after any earlier insertion has finished."""
    async with database.tx(timeout=_TIMEOUT) as transaction:
        await transaction.execute_raw(_FENCE_CREATION, token)


async def creation_fenced(database: LedgerDatabase, token: str) -> bool:
    """Check the writer for a replay that could have skipped INSERT."""
    async with database.tx(timeout=_TIMEOUT) as transaction:
        return bool(await transaction.query_raw(_CREATION_FENCED, token))


async def admit(database: LedgerDatabase, token: str, request_id: str) -> bool:
    """Record an authenticated request before starting model work."""
    async with database.tx(timeout=_TIMEOUT) as transaction:
        keys = await transaction.query_raw(_LOCK_KEY, token)
        if not keys or keys[0]["blocked"] is True:
            return False
        await transaction.execute_raw(
            "INSERT INTO heartwood_inference.request (id, token) VALUES ($1, $2)", request_id, token
        )
        return True


async def expect_delivery(
    transaction: LedgerTransaction, request_id: str, token: str, delivery_id: str
) -> None:
    """Record the delivery in the same transaction that enqueues it."""
    updated = await transaction.execute_raw(
        "UPDATE heartwood_inference.request SET has_delivery = true "
        "WHERE id = $1 AND token = $2 AND NOT sealed",
        request_id,
        token,
    )
    if updated != 1:
        raise ValueError("accounting delivery has no open inference request")
    await transaction.execute_raw(
        "INSERT INTO heartwood_inference.pending_delivery (id, request_id) VALUES ($1, $2)",
        delivery_id,
        request_id,
    )


async def mark_applied(transaction: LedgerTransaction, delivery_ids: Sequence[str]) -> None:
    """Clear only deliveries applied in the current ledger transaction."""
    await transaction.execute_raw(
        "DELETE FROM heartwood_inference.pending_delivery WHERE id = ANY($1::text[])",
        list(delivery_ids),
    )


async def seal(transaction: LedgerTransaction, request_id: str, *, no_charge: bool = False) -> None:
    """Record a terminal outcome backed by a delivery or a proven zero charge."""
    updated = await transaction.execute_raw(
        "UPDATE heartwood_inference.request SET sealed = true WHERE id = $1 AND has_delivery = $2",
        request_id,
        not no_charge,
    )
    if updated != 1:
        raise ValueError("inference request has no matching terminal accounting evidence")


async def drain(database: LedgerDatabase, token: str) -> float | None:
    """Close admission and read spend once all admitted requests are accounted for."""
    async with database.tx(timeout=_TIMEOUT) as transaction:
        keys = await transaction.query_raw(_LOCK_KEY, token)
        if not keys:
            raise MissingWorkerKeyError
        if keys[0]["blocked"] is not True:
            await transaction.execute_raw(
                'UPDATE "LiteLLM_VerificationToken" SET blocked = true WHERE token = $1', token
            )
        if await transaction.query_raw(
            """SELECT 1 FROM heartwood_inference.request AS request
            WHERE token = $1 AND (
                NOT sealed OR EXISTS (
                    SELECT 1 FROM heartwood_inference.pending_delivery WHERE request_id = request.id
                )
            ) LIMIT 1""",
            token,
        ):
            return None
        # An accounting transaction updating this key must commit before we
        # acquire the lock, or wait until after we have checked its delivery.
        spend = keys[0]["spend"]
        if isinstance(spend, bool) or not isinstance(spend, (float, int)):
            raise ValueError("invalid recorded inference spend")
        if not isfinite(spend) or spend < 0:
            raise ValueError("invalid recorded inference spend")
        return float(spend)
