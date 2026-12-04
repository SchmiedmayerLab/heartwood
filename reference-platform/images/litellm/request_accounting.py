# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""Admission and completion evidence for hosted worker keys.

The proxy's accounting ledger owns all spend. These rows identify which admitted
calls can still create a charge, which of their deliveries are pending, and what each
call has been charged so far.

A call that ends without terminal usage evidence is charged the largest cost of one
request to its model, as declared in the model's information, less what its earlier
deliveries already charged. That estimated delivery seals the call, so a real delivery
that arrives later is refused and nothing is charged twice.
"""

from __future__ import annotations

import json
import logging
import os
from asyncio import Event, Lock, Task, get_running_loop, wait_for
from collections.abc import Iterable, Mapping, Sequence
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from math import isfinite, nan
from typing import Literal
from uuid import uuid4

from anyio import CancelScope
from litellm.repositories.accounting_delivery_repository import LedgerDatabase, LedgerTransaction
from litellm.types.utils import UnreportedUsage, Usage

_TIMEOUT = timedelta(seconds=10)
# The configured bound on one admitted worker request, from admission to its last byte.
REQUEST_TIMEOUT_VARIABLE = "HEARTWOOD_WORKER_REQUEST_TIMEOUT_SECONDS"
# How long a closed route waits for its scheduled producers before the worst case is
# charged. Producers write their ledger rows right after the response ends.
RECEIPT_GRACE_SECONDS = 30.0
# How long admission waits for an earlier request's open outcome near the key's budget:
# the receipt grace period and time for the estimate's transaction.
ADMISSION_WAIT_SECONDS = 35.0
_LOGGER = logging.getLogger(__name__)
# The event loop keeps only weak references to tasks.
_FALLBACKS: set[Task[None]] = set()
# The one admission of each key that waits for an open outcome, woken when a request of
# this process seals. The proxy runs as one replica.
_WAITING: dict[str, Event] = {}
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
    model text NOT NULL,
    worst_case double precision NOT NULL CHECK (worst_case >= 0 AND worst_case < 'Infinity'),
    charged double precision NOT NULL DEFAULT 0,
    estimated double precision,
    sealed boolean NOT NULL DEFAULT false,
    has_delivery boolean NOT NULL DEFAULT false
)
"""
_REQUESTS_INDEX = """
CREATE INDEX IF NOT EXISTS request_token ON heartwood_inference.request (token)
"""
_OPEN_REQUESTS_INDEX = """
CREATE INDEX IF NOT EXISTS open_request_token ON heartwood_inference.request (token)
WHERE NOT sealed
"""
_DELIVERIES = """
CREATE TABLE IF NOT EXISTS heartwood_inference.pending_delivery (
    id text PRIMARY KEY,
    request_id text NOT NULL REFERENCES heartwood_inference.request(id) ON DELETE CASCADE,
    amount double precision NOT NULL
)
"""
_DELIVERIES_INDEX = """
CREATE INDEX IF NOT EXISTS pending_delivery_request
ON heartwood_inference.pending_delivery (request_id)
"""
_LOCK_KEY = """
SELECT blocked, spend, max_budget FROM "LiteLLM_VerificationToken"
WHERE token = $1 AND metadata->>'purpose' = 'worker' AND metadata->>'heartwood_accounting' = '1'
FOR UPDATE
"""
_LOCK_OPEN_REQUEST = """
SELECT request.token, request.model, request.worst_case, request.charged,
    worker_key.user_id, worker_key.team_id, worker_key.organization_id,
    worker_key.project_id, worker_key.agent_id
FROM heartwood_inference.request AS request
JOIN "LiteLLM_VerificationToken" AS worker_key ON worker_key.token = request.token
WHERE request.id = $1 AND NOT request.sealed
FOR UPDATE OF request
"""
# What the key's spend does not show yet: enqueued charges, and what open requests can
# still be charged up to their worst case.
_UNAPPLIED = """
SELECT COALESCE((
    SELECT SUM(pending.amount)
    FROM heartwood_inference.pending_delivery AS pending
    JOIN heartwood_inference.request AS request ON request.id = pending.request_id
    WHERE request.token = $1
), 0) AS amount, COALESCE((
    SELECT SUM(GREATEST(worst_case - charged, 0))
    FROM heartwood_inference.request
    WHERE token = $1 AND NOT sealed
), 0) AS open
"""
_ORPHANS = "SELECT id FROM heartwood_inference.request WHERE NOT sealed ORDER BY id"
_ENQUEUE_ESTIMATE = """
INSERT INTO "LiteLLM_SpendLogDelivery" (delivery_id, request_id, accounting_payload, is_batch)
VALUES ($1, $2, $3::jsonb, false)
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

    def __init__(self, database: LedgerDatabase, call_id: str, token: str = "") -> None:
        """Hold a request open while its route can schedule accounting work."""
        self.database = database
        self.call_id = call_id
        self.token = token
        self.dispatched = False
        self._pending: set[AccountingProducer] = set()
        self.success: AccountingProducer | None = None
        self._closing_lock = Lock()
        self._route_done = False
        self._saw_terminal_receipt = False
        # A producer ended without proving its outcome, so its charge may be incomplete.
        self._unproven = False
        self._has_delivery = False
        self._sealed = False
        self._sealed_event = Event()
        self._fallback: Task[None] | None = None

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

    async def release(self, producer: object) -> None:
        """Note that a producer's callback ended without proving a terminal outcome.

        A producer that already finished is unaffected. Any other leaves the call to the
        worst-case charge.
        """
        if isinstance(producer, AccountingProducer) and producer in self._pending:
            self._pending.discard(producer)
            self._unproven = True
            await self._try_seal()

    async def close_route(self) -> None:
        """Declare that response handling can no longer start a new producer.

        A route that leaves producers running gets a bounded grace period; after it, or at
        once when nothing can still report an outcome, the call is charged its worst case.
        """
        self._route_done = True
        try:
            await self._try_seal()
        finally:
            if not self._sealed and self._fallback is None:
                self._fallback = get_running_loop().create_task(self._charge_after_grace())
                _FALLBACKS.add(self._fallback)
                self._fallback.add_done_callback(_FALLBACKS.discard)

    async def _charge_after_grace(self) -> None:
        while not self._sealed:
            with suppress(TimeoutError):
                await wait_for(self._sealed_event.wait(), RECEIPT_GRACE_SECONDS)
            if self._sealed:
                return
            try:
                await self._try_seal(estimate=True)
            except Exception:
                # The database may be unavailable; the next attempt or a restart retries.
                _LOGGER.exception("Could not settle worker request %s", self.call_id)

    async def _try_seal(self, *, estimate: bool = False) -> None:
        async with self._closing_lock:
            if self._sealed or not self._route_done:
                return
            if not estimate and self._pending:
                return
            # A proven outcome is sealed as such, also when an earlier seal failed.
            if self._saw_terminal_receipt and not self._unproven and not self._pending:
                try:
                    async with self.database.tx(timeout=_TIMEOUT) as transaction:
                        await seal(transaction, self.call_id, no_charge=not self._has_delivery)
                except ValueError:
                    # The recorded deliveries contradict the outcome.
                    await charge_worst_case(self.database, self.call_id)
            else:
                await charge_worst_case(self.database, self.call_id)
            self._sealed = True
            self._sealed_event.set()
            if (waiting := _WAITING.get(self.token)) is not None:
                waiting.set()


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


async def release_producer(producer: object) -> None:
    """End a producer handed to a callback once that callback returns or fails.

    A failed settlement is logged and left to the route's fallback or the next start,
    so it does not replace the callback's own exception.
    """
    if isinstance(producer, AccountingProducer):
        try:
            await producer.request.release(producer)
        except Exception:
            _LOGGER.exception("Could not settle worker request %s", producer.request.call_id)


def mark_success(logging: object) -> None:
    """Register asynchronous writes on the logging object created by the proxy."""
    accounting = getattr(logging, "_heartwood_accounting", None)
    if isinstance(accounting, RequestAccounting):
        accounting.expect_success()


def token_hash(token: str) -> str:
    """Match the database identity used by the proxy for a virtual key."""
    return sha256(token.encode()).hexdigest() if token.startswith("sk-") else token


def _cost(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("a worker accounting amount is not a number")
    if not isfinite(value) or value < 0:
        raise ValueError("a worker accounting amount is negative or not finite")
    return float(value)


def worst_case_cost(deployments: Iterable[Mapping[str, object]] | None) -> float:
    """Return the largest cost of one request to any deployment of a model.

    Each deployment's model information declares its largest input and output token
    counts and their prices; a deployment without all four refuses the estimate.
    """
    costs = []
    for deployment in deployments or ():
        info = deployment.get("model_info")
        if not isinstance(info, Mapping):
            raise ValueError("a worker model has no model information")
        tokens = (info.get("max_input_tokens"), info.get("max_output_tokens"))
        if any(isinstance(count, bool) or not isinstance(count, int) for count in tokens):
            raise ValueError("a worker model does not declare its largest request")
        costs.append(
            _cost(tokens[0]) * _cost(info.get("input_cost_per_token"))
            + _cost(tokens[1]) * _cost(info.get("output_cost_per_token"))
        )
    if not costs:
        raise ValueError("a worker model has no deployment")
    return _cost(max(costs))


def output_limit(deployments: Iterable[Mapping[str, object]] | None) -> int:
    """Return the largest output that every deployment of a model declares."""
    limits = []
    for deployment in deployments or ():
        info = deployment.get("model_info")
        limit = info.get("max_output_tokens") if isinstance(info, Mapping) else None
        if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
            raise ValueError("a worker model does not declare its largest output")
        limits.append(limit)
    if not limits:
        raise ValueError("a worker model has no deployment")
    return min(limits)


# The fields of a worker's chat request: what the Heartwood worker's OpenHands client
# sends for its agent and condenser calls, a few sampling and tool-choice fields, whose
# answers the output limit still bounds, and the metadata the proxy adds. Any other
# field could reach the provider unchecked, such as an extra_body with its own output
# limit.
WORKER_REQUEST_FIELDS = frozenset(
    {
        "model",
        "messages",
        "stream",
        "stream_options",
        "tools",
        "tool_choice",
        "parallel_tool_calls",
        "max_tokens",
        "max_completion_tokens",
        "n",
        "stop",
        "reasoning_effort",
        # The client's conversation id as a provider cache hint: it can only make
        # cached input cheaper.
        "prompt_cache_key",
        "temperature",
        "top_p",
        "seed",
        "metadata",
    }
)


def _positive_at_most(value: object, limit: int) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and 0 < value <= limit


# The one LiteLLM header the worker's OpenHands client sends: the conversation's id,
# which the proxy records as the request's session id for logs and spend records. In
# the pinned proxy it otherwise feeds only features this deployment does not enable
# (agent session rate limits, session deployment affinity, the auto and complexity
# routers), so it cannot select a model, key, budget, route, retry, timeout or callback.
WORKER_HEADERS = frozenset({"x-litellm-session-id"})


def worker_transport_refusal(query: str, headers: Iterable[str]) -> str | None:
    """Say why a worker request's URL or headers are refused, or return None.

    The proxy reads a model and an API version from the query string, after the body
    is checked, and other LiteLLM headers change how it handles a request. The worker
    sends no query string and of the LiteLLM headers only ``WORKER_HEADERS``.
    """
    if query:
        return "A worker request may not have a query string"
    litellm_headers = sorted(
        name
        for name in headers
        if name.lower().startswith("x-litellm-") and name.lower() not in WORKER_HEADERS
    )
    if litellm_headers:
        return f"A worker request may not set {', '.join(litellm_headers)}"
    return None


def bound_worker_request(
    client: Mapping[str, object], data: dict[str, object], limit: int
) -> str | None:
    """Keep a worker request within its model's declared output, or say why not.

    ``client`` is the body as the worker sent it and ``data`` the request that the proxy
    forwards. Only ``WORKER_REQUEST_FIELDS`` are accepted, one choice, and an output
    limit up to the declared maximum. A request without an output limit gets the
    maximum, so no answer can exceed the declared worst case.
    """
    unknown = sorted(set(client) - WORKER_REQUEST_FIELDS)
    if unknown:
        return f"A worker request may not set {', '.join(unknown)}"
    if client.get("n") is not None and not _positive_at_most(client.get("n"), 1):
        return "A worker request may ask for one choice"
    options = client.get("stream_options")
    if options is not None and (
        not isinstance(options, Mapping) or set(options) - {"include_usage"}
    ):
        return "A worker request may set only include_usage in stream_options"
    limits = [
        client.get(field)
        for field in ("max_tokens", "max_completion_tokens")
        if client.get(field) is not None
    ]
    if not all(_positive_at_most(value, limit) for value in limits):
        return f"A worker request may ask for at most {limit} output tokens"
    if not limits:
        data["max_tokens"] = limit
    return None


def request_timeout() -> float:
    """Return the configured bound of one worker request, refusing a missing value."""
    try:
        seconds = float(os.environ[REQUEST_TIMEOUT_VARIABLE])
    except (KeyError, ValueError):
        seconds = nan
    if not isfinite(seconds) or seconds <= 0:
        raise RuntimeError(f"{REQUEST_TIMEOUT_VARIABLE} must be a positive number of seconds")
    return seconds


async def install(database: LedgerDatabase) -> None:
    """Install tracking and settle requests that a stopped proxy left open.

    The proxy runs as one replica that is replaced only after the previous one stopped,
    so no open request has an owner left when it starts. If two proxies overlapped, the
    sweep would charge the other's running requests their worst case and refuse their
    real deliveries: an over-charge, never a double charge.

    Tables of an earlier layout are refused here rather than at the first request.
    """
    request_timeout()
    async with database.tx(timeout=_TIMEOUT) as transaction:
        for statement in (
            _SCHEMA,
            _REQUESTS,
            _REQUESTS_INDEX,
            _OPEN_REQUESTS_INDEX,
            _DELIVERIES,
            _DELIVERIES_INDEX,
            _CREATION_FENCES,
            _CREATION_LOCK,
            _GUARD_CREATION,
            _CREATION_TRIGGER,
        ):
            await transaction.execute_raw(statement)
        await transaction.query_raw(
            "SELECT id, token, model, worst_case, charged, estimated, sealed, has_delivery "
            "FROM heartwood_inference.request LIMIT 0"
        )
        await transaction.query_raw(
            "SELECT id, request_id, amount FROM heartwood_inference.pending_delivery LIMIT 0"
        )
    await sweep(database)


async def sweep(database: LedgerDatabase) -> int:
    """Charge the worst case of every open request and return how many were open."""
    async with database.tx(timeout=_TIMEOUT) as transaction:
        orphans = [str(row["id"]) for row in await transaction.query_raw(_ORPHANS)]
    for request_id in orphans:
        await charge_worst_case(database, request_id)
    return len(orphans)


async def fence_creation(database: LedgerDatabase, token: str) -> None:
    """Commit a durable tombstone after any earlier insertion has finished."""
    async with database.tx(timeout=_TIMEOUT) as transaction:
        await transaction.execute_raw(_FENCE_CREATION, token)


async def creation_fenced(database: LedgerDatabase, token: str) -> bool:
    """Check the writer for a replay that could have skipped INSERT."""
    async with database.tx(timeout=_TIMEOUT) as transaction:
        return bool(await transaction.query_raw(_CREATION_FENCED, token))


async def admit(
    database: LedgerDatabase, token: str, request_id: str, model: str, worst_case: float
) -> tuple[Literal["admitted", "closed", "over-budget", "busy"], RequestAccounting]:
    """Record an authenticated request and its worst case before starting model work.

    The key needs a budget. Its recorded spend, its enqueued charges and the worst case
    that its open requests can still be charged must be below it. The proxy's own budget
    check counts only charges that its process made, so it misses estimated charges and
    a request whose outcome is still open.

    Near the budget, one admission of the key waits for an earlier request's open
    outcome, up to ``ADMISSION_WAIT_SECONDS``; another admission, or one still blocked
    after the wait, leaves the key busy. Only each database attempt is shielded, so a
    caller that goes away stops waiting.

    An attempt that fails after it may have committed hands the request to the route's
    retrying settlement, which charges a committed admission its worst case.
    """
    worst_case = _cost(worst_case)
    accounting = RequestAccounting(database, request_id, token)
    loop = get_running_loop()
    deadline = loop.time() + ADMISSION_WAIT_SECONDS
    wake: Event | None = None
    try:
        while True:
            if wake is not None:
                # A seal during the next attempt then wakes the wait after it.
                wake.clear()
            try:
                with CancelScope(shield=True):
                    admission = await _try_admit(database, token, request_id, model, worst_case)
            except Exception:
                with CancelScope(shield=True), suppress(Exception):
                    await accounting.close_route()
                raise
            if admission is not None:
                return admission, accounting
            remaining = deadline - loop.time()
            if remaining <= 0 or (wake is None and token in _WAITING):
                return "busy", accounting
            if wake is None:
                wake = _WAITING[token] = Event()
                continue
            # Requests sealed by another process or the sweep wake no one, so poll too.
            with suppress(TimeoutError):
                await wait_for(wake.wait(), min(remaining, 1.0))
    finally:
        if wake is not None and _WAITING.get(token) is wake:
            del _WAITING[token]


async def _try_admit(
    database: LedgerDatabase, token: str, request_id: str, model: str, worst_case: float
) -> Literal["admitted", "closed", "over-budget"] | None:
    async with database.tx(timeout=_TIMEOUT) as transaction:
        keys = await transaction.query_raw(_LOCK_KEY, token)
        if not keys or keys[0]["blocked"] is True:
            return "closed"
        budget = keys[0]["max_budget"]
        if budget is None:
            # A worker key without a budget could exceed any reservation.
            return "closed"
        ((pending, open_requests),) = [
            (_cost(row["amount"]), _cost(row["open"]))
            for row in await transaction.query_raw(_UNAPPLIED, token)
        ]
        committed = _cost(keys[0]["spend"]) + pending
        if committed >= _cost(budget):
            return "over-budget"
        if committed + open_requests >= _cost(budget):
            return None
        await transaction.execute_raw(
            "INSERT INTO heartwood_inference.request (id, token, model, worst_case) "
            "VALUES ($1, $2, $3, $4::double precision)",
            request_id,
            token,
            model,
            worst_case,
        )
        return "admitted"


async def expect_delivery(
    transaction: LedgerTransaction, request_id: str, token: str, delivery_id: str, spend: object
) -> None:
    """Record the delivery and its charge in the same transaction that enqueues it.

    A sealed request refuses the delivery, which rolls back the enqueue with it.
    """
    updated = await transaction.execute_raw(
        "UPDATE heartwood_inference.request "
        "SET has_delivery = true, charged = charged + $3::double precision "
        "WHERE id = $1 AND token = $2 AND NOT sealed",
        request_id,
        token,
        _cost(spend),
    )
    if updated != 1:
        raise ValueError("accounting delivery has no open inference request")
    await transaction.execute_raw(
        "INSERT INTO heartwood_inference.pending_delivery (id, request_id, amount) "
        "VALUES ($1, $2, $3::double precision)",
        delivery_id,
        request_id,
        _cost(spend),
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


def _estimate_payload(
    request_id: str, row: Mapping[str, object], amount: float
) -> dict[str, object]:
    """Describe an estimated charge the way the ledger projects a spend log row."""
    token, model = str(row["token"]), str(row["model"])
    return {
        "request_id": request_id,
        "call_type": "acompletion",
        "api_key": token,
        "spend": amount,
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "startTime": datetime.now(UTC).isoformat(),
        "model": model,
        "model_group": model,
        "custom_llm_provider": "",
        "status": "failure",
        "metadata": {
            "status": "failure",
            "heartwood_estimated": True,
            "accounting_entities": {
                "api_key": token,
                "user": row["user_id"],
                "team_id": row["team_id"],
                "organization_id": row["organization_id"],
                "project_id": row["project_id"],
                "agent_id": row["agent_id"],
            },
        },
    }


async def charge_worst_case(database: LedgerDatabase, request_id: str) -> float | None:
    """Seal an open request with an estimated delivery that completes its worst case.

    The delivery charges what earlier deliveries left of the worst case. It returns
    that amount, or None when the request was already sealed.
    """
    async with database.tx(timeout=_TIMEOUT) as transaction:
        rows = await transaction.query_raw(_LOCK_OPEN_REQUEST, request_id)
        if not rows:
            return None
        row = rows[0]
        amount = max(_cost(row["worst_case"]) - _cost(row["charged"]), 0.0)
        if amount > 0:
            delivery_id = uuid4().hex
            await transaction.execute_raw(
                _ENQUEUE_ESTIMATE,
                delivery_id,
                request_id,
                json.dumps(_estimate_payload(request_id, row, amount)),
            )
            await transaction.execute_raw(
                "INSERT INTO heartwood_inference.pending_delivery (id, request_id, amount) "
                "VALUES ($1, $2, $3::double precision)",
                delivery_id,
                request_id,
                amount,
            )
        await transaction.execute_raw(
            "UPDATE heartwood_inference.request SET sealed = true, "
            "estimated = $2::double precision, charged = charged + $2::double precision, "
            "has_delivery = has_delivery OR $2::double precision > 0 WHERE id = $1",
            request_id,
            amount,
        )
    _LOGGER.warning(
        "Charged %s for worker request %s, which ended without terminal usage", amount, request_id
    )
    return amount


async def drain(database: LedgerDatabase, token: str) -> tuple[float, float] | None:
    """Close admission and read spend once all admitted requests are accounted for.

    The second amount is the part of the spend that estimated deliveries charged.
    """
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
        (estimate,) = await transaction.query_raw(
            "SELECT COALESCE(SUM(estimated), 0) AS estimated "
            "FROM heartwood_inference.request WHERE token = $1",
            token,
        )
        return float(spend), _cost(estimate["estimated"])
