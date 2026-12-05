# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""Worker request accounting of the platform's LiteLLM overlay against PostgreSQL.

The overlay modules run inside the pinned proxy image. These tests load them with
stand-ins for the few proxy types they import, and run their SQL on a real PostgreSQL
server named by ``HEARTWOOD_TEST_POSTGRESQL_URL``. The proxy's own tables appear with
the columns that the overlay reads and writes.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import math
import os
import re
import sys
import types
from collections.abc import AsyncIterator, Iterator, Mapping, Sequence
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

_OVERLAY = Path(__file__).parents[2] / "images" / "litellm"
_TOKEN = "a" * 64
_MODEL = "synthetic-coder"
# 32768 input tokens at 0.50 and 1024 output tokens at 1.50 per million.
_WORST_CASE = 0.01792
_INFO: dict[str, object] = {
    "input_cost_per_token": 0.5e-6,
    "output_cost_per_token": 1.5e-6,
    "max_input_tokens": 32768,
    "max_output_tokens": 1024,
}
_DEPLOYMENT = {"model_name": _MODEL, "model_info": _INFO}


def _stand_in(name: str, **members: object) -> None:
    module = types.ModuleType(name)
    module.__dict__.update(members)
    sys.modules.setdefault(name, module)


def _load(name: str, file: str) -> types.ModuleType:
    spec = importlib.util.spec_from_file_location(name, _OVERLAY / file)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


class _Usage:
    _heartwood_has_reported_counts = False


class _UnreportedUsage(_Usage):
    pass


def _dependency(*_: object, **__: object) -> object:
    return None


_stand_in("litellm")
_stand_in("litellm.proxy")
_stand_in("litellm.repositories")
_stand_in(
    "litellm.repositories.accounting_delivery_repository",
    LedgerDatabase=object,
    LedgerTransaction=object,
)
_stand_in("litellm.types")
_stand_in("litellm.types.utils", Usage=_Usage, UnreportedUsage=_UnreportedUsage)
_stand_in(
    "fastapi",
    APIRouter=object,
    Depends=_dependency,
    Header=_dependency,
    HTTPException=Exception,
)
accounting = _load("litellm.proxy.heartwood_request_accounting", "request_accounting.py")
routes = _load("litellm.proxy.heartwood_proxy_routes", "proxy_routes.py")

_PROXY_TABLES = """
CREATE TABLE "LiteLLM_VerificationToken" (
    token text PRIMARY KEY,
    spend double precision NOT NULL DEFAULT 0,
    max_budget double precision,
    blocked boolean,
    metadata jsonb NOT NULL DEFAULT '{}',
    user_id text,
    team_id text,
    organization_id text,
    project_id text,
    agent_id text
);
CREATE TABLE "LiteLLM_SpendLogDelivery" (
    delivery_id text PRIMARY KEY,
    request_id text NOT NULL,
    state text NOT NULL DEFAULT 'pending',
    accounting_payload jsonb NOT NULL,
    is_batch boolean NOT NULL
);
"""


class Transaction:
    """The raw-query interface of the proxy's ledger transactions over psycopg."""

    def __init__(self, connection: Any) -> None:  # noqa: ANN401
        self.connection = connection

    @staticmethod
    def _statement(query: str, args: Sequence[object]) -> tuple[str, dict[str, object] | None]:
        if not args:
            return query, None
        named = re.sub(r"\$(\d+)", r"%(p\1)s", query.replace("%", "%%"))
        return named, {f"p{index}": value for index, value in enumerate(args, 1)}

    async def execute_raw(self, query: str, *args: object) -> int:
        cursor = await self.connection.execute(*self._statement(query, args))
        return int(cursor.rowcount)

    async def query_raw(self, query: str, *args: object) -> list[dict[str, object]]:
        cursor = await self.connection.execute(*self._statement(query, args))
        return list(await cursor.fetchall())


class Database:
    """A ledger database: one connection and transaction for each ``tx`` block."""

    def __init__(self, url: str) -> None:
        self.url = url

    @asynccontextmanager
    async def tx(self, *, timeout: timedelta) -> AsyncIterator[Transaction]:
        import psycopg
        from psycopg.rows import dict_row

        connection = await psycopg.AsyncConnection.connect(
            self.url, row_factory=dict_row, options=f"-c statement_timeout={timeout.seconds}s"
        )
        async with connection, connection.transaction():
            yield Transaction(connection)


class HeldDatabase(Database):
    """Holds the first transaction open after its body until ``release`` is set."""

    def __init__(self, url: str) -> None:
        super().__init__(url)
        self.inside = asyncio.Event()
        self.release = asyncio.Event()

    @asynccontextmanager
    async def tx(self, *, timeout: timedelta) -> AsyncIterator[Transaction]:
        async with super().tx(timeout=timeout) as transaction:
            yield transaction
            self.inside.set()
            await self.release.wait()


class FailingDatabase(Database):
    """Fails the next ``failures`` transactions before they start."""

    def __init__(self, url: str) -> None:
        super().__init__(url)
        self.failures = 0

    @asynccontextmanager
    async def tx(self, *, timeout: timedelta) -> AsyncIterator[Transaction]:
        if self.failures:
            self.failures -= 1
            raise ConnectionError("the database is unavailable")
        async with super().tx(timeout=timeout) as transaction:
            yield transaction


class ScriptedDatabase(Database):
    """Fails transactions in a scripted order: before start, or after commit."""

    def __init__(self, url: str, *script: str) -> None:
        super().__init__(url)
        self.script = list(script)

    @asynccontextmanager
    async def tx(self, *, timeout: timedelta) -> AsyncIterator[Transaction]:
        step = self.script.pop(0) if self.script else "ok"
        if step == "before":
            raise ConnectionError("the database is unavailable")
        async with super().tx(timeout=timeout) as transaction:
            yield transaction
        if step == "after":
            raise ConnectionError("the commit reply was lost")


async def _set_budget(database: Database, budget: float | None) -> None:
    async with database.tx(timeout=timedelta(seconds=10)) as transaction:
        await transaction.execute_raw(
            'UPDATE "LiteLLM_VerificationToken" SET max_budget = $2::double precision '
            "WHERE token = $1",
            _TOKEN,
            budget,
        )


@pytest.fixture
def database() -> Iterator[Database]:
    url = os.environ.get("HEARTWOOD_TEST_POSTGRESQL_URL")
    if not url:
        # The platform service tests in CI run with a PostgreSQL service.
        if os.environ.get("CI"):
            pytest.fail("HEARTWOOD_TEST_POSTGRESQL_URL names no PostgreSQL server")
        pytest.skip("HEARTWOOD_TEST_POSTGRESQL_URL names no PostgreSQL server")
    os.environ[accounting.REQUEST_TIMEOUT_VARIABLE] = "600"

    async def reset() -> None:
        async with Database(url).tx(timeout=timedelta(seconds=10)) as transaction:
            for statement in (
                "DROP SCHEMA IF EXISTS heartwood_inference CASCADE",
                'DROP TABLE IF EXISTS "LiteLLM_SpendLogDelivery", "LiteLLM_VerificationToken"',
                *_PROXY_TABLES.split(";")[:-1],
            ):
                await transaction.execute_raw(statement)
            await transaction.execute_raw(
                'INSERT INTO "LiteLLM_VerificationToken" (token, max_budget, metadata, user_id) '
                "VALUES ($1, 1, $2::jsonb, 'researcher')",
                _TOKEN,
                json.dumps({"purpose": "worker", "heartwood_accounting": "1"}),
            )
        await accounting.install(Database(url))

    asyncio.run(reset())
    yield Database(url)
    os.environ.pop(accounting.REQUEST_TIMEOUT_VARIABLE, None)


async def _admit(database: Database) -> Any:  # noqa: ANN401
    admission, call = await accounting.admit(
        database, _TOKEN, accounting.fresh_call_id(), _MODEL, _WORST_CASE
    )
    assert admission == "admitted"
    return call


async def _try(database: Database, request_id: str) -> str:
    """Return the outcome of one admission."""
    admission, _ = await accounting.admit(database, _TOKEN, request_id, _MODEL, _WORST_CASE)
    return str(admission)


async def _deliver(database: Database, request_id: str, spend: float) -> str:
    """Enqueue a real delivery as the proxy's ledger insert does."""
    delivery = uuid4().hex
    async with database.tx(timeout=timedelta(seconds=10)) as transaction:
        await transaction.execute_raw(
            'INSERT INTO "LiteLLM_SpendLogDelivery" (delivery_id, request_id, '
            "accounting_payload, is_batch) VALUES ($1, $2, $3::jsonb, false)",
            delivery,
            request_id,
            json.dumps({"spend": spend, "metadata": {"accounting_entities": {"api_key": _TOKEN}}}),
        )
        await accounting.expect_delivery(transaction, request_id, _TOKEN, delivery, spend)
    return delivery


async def _apply(database: Database) -> list[Mapping[str, Any]]:
    """Apply pending deliveries to the key's spend, as the proxy's ledger worker does."""
    async with database.tx(timeout=timedelta(seconds=10)) as transaction:
        rows = await transaction.query_raw(
            'SELECT delivery_id, accounting_payload FROM "LiteLLM_SpendLogDelivery" '
            "WHERE state = 'pending' FOR UPDATE"
        )
        for row in rows:
            payload: Mapping[str, Any] = row["accounting_payload"]  # type: ignore[assignment]
            await transaction.execute_raw(
                'UPDATE "LiteLLM_VerificationToken" SET spend = spend + $2::double precision '
                "WHERE token = $1",
                payload["metadata"]["accounting_entities"]["api_key"],
                payload["spend"],
            )
        identifiers = [str(row["delivery_id"]) for row in rows]
        await transaction.execute_raw(
            "UPDATE \"LiteLLM_SpendLogDelivery\" SET state = 'applied' "
            "WHERE delivery_id = ANY($1::text[])",
            identifiers,
        )
        await accounting.mark_applied(transaction, identifiers)
    return [row["accounting_payload"] for row in rows]  # type: ignore[misc]


async def _request(database: Database, request_id: str) -> Mapping[str, object]:
    async with database.tx(timeout=timedelta(seconds=10)) as transaction:
        (row,) = await transaction.query_raw(
            "SELECT sealed, has_delivery, charged, estimated FROM heartwood_inference.request "
            "WHERE id = $1",
            request_id,
        )
    return row


async def _sealed(database: Database, request_id: str) -> Mapping[str, object]:
    """Wait a few seconds for a request to be sealed, as a fallback task does."""
    async with asyncio.timeout(5):
        while not (row := await _request(database, request_id))["sealed"]:
            await asyncio.sleep(0.05)
    return row


async def _waiting() -> None:
    """Wait until an admission of the test key waits for an open outcome."""
    async with asyncio.timeout(5):
        while _TOKEN not in accounting._WAITING:
            await asyncio.sleep(0.01)


async def _drain(database: Database) -> tuple[float, float] | None:
    result: tuple[float, float] | None = await accounting.drain(database, _TOKEN)
    return result


def test_the_worst_case_is_the_largest_declared_request_of_any_deployment() -> None:
    larger = {
        "model_info": {**_INFO, "max_output_tokens": 2048},
    }
    assert accounting.worst_case_cost([_DEPLOYMENT]) == pytest.approx(_WORST_CASE)
    assert accounting.worst_case_cost([_DEPLOYMENT, larger]) == pytest.approx(0.019456)
    info = _INFO
    refused: list[object] = [
        None,
        [],
        [{"model_name": _MODEL}],
        [{"model_info": {**info, "max_input_tokens": None}}],
        [{"model_info": {**info, "max_output_tokens": True}}],
        [{"model_info": {**info, "input_cost_per_token": -1e-6}}],
        [{"model_info": {**info, "output_cost_per_token": math.inf}}],
        [{"model_info": {key: value for key, value in info.items() if key != "max_input_tokens"}}],
    ]
    for deployments in refused:
        with pytest.raises(ValueError, match="worker"):
            accounting.worst_case_cost(deployments)


@pytest.mark.parametrize("value", [None, "", "0", "-1", "nan", "inf", "ten"])
def test_the_proxy_refuses_to_start_without_a_request_bound(
    value: str | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    variable = accounting.REQUEST_TIMEOUT_VARIABLE
    if value is None:
        monkeypatch.delenv(variable, raising=False)
    else:
        monkeypatch.setenv(variable, value)

    with pytest.raises(RuntimeError, match=variable):
        asyncio.run(accounting.install(object()))
    monkeypatch.setenv(variable, "45")
    assert accounting.request_timeout() == 45


def test_a_route_that_closes_without_a_receipt_is_charged_its_worst_case(
    database: Database,
) -> None:
    async def scenario() -> None:
        call = await _admit(database)
        assert await _drain(database) is None

        await call.close_route()

        row = await _request(database, call.call_id)
        assert row["sealed"] is True
        assert row["estimated"] == pytest.approx(_WORST_CASE)
        assert await _drain(database) is None, "an unapplied estimate keeps the key pending"
        (payload,) = await _apply(database)
        assert payload["metadata"]["heartwood_estimated"] is True
        assert payload["metadata"]["accounting_entities"]["user"] == "researcher"
        assert payload["model"] == _MODEL
        assert await _drain(database) == pytest.approx((_WORST_CASE, _WORST_CASE))

    asyncio.run(scenario())


def test_an_unproven_delivery_is_completed_to_the_worst_case(database: Database) -> None:
    async def scenario() -> None:
        call = await _admit(database)
        producer = call.register()
        # The producer charges a partial amount but cannot prove the outcome.
        await _deliver(database, call.call_id, 0.004)
        producer.deliveries += 1
        await call.release(producer)
        assert (await _request(database, call.call_id))["sealed"] is False

        await call.close_route()

        row = await _request(database, call.call_id)
        assert row["estimated"] == pytest.approx(_WORST_CASE - 0.004)
        assert row["charged"] == pytest.approx(_WORST_CASE)
        await _apply(database)
        spend, estimated = await accounting.drain(database, _TOKEN)
        assert spend == pytest.approx(_WORST_CASE)
        assert estimated == pytest.approx(_WORST_CASE - 0.004)

    asyncio.run(scenario())


def test_a_charge_above_the_worst_case_adds_no_estimate(database: Database) -> None:
    async def scenario() -> None:
        call = await _admit(database)
        producer = call.register()
        await _deliver(database, call.call_id, 0.02)
        await call.release(producer)
        await call.close_route()

        row = await _request(database, call.call_id)
        assert (row["sealed"], row["estimated"]) == (True, 0)
        await _apply(database)
        assert await _drain(database) == pytest.approx((0.02, 0))

    asyncio.run(scenario())


def test_a_terminal_receipt_seals_without_an_estimate(database: Database) -> None:
    async def scenario() -> None:
        call = await _admit(database)
        call.expect_success()
        await _deliver(database, call.call_id, 0.00125)
        call.success.deliveries += 1
        await call.close_route()
        assert (await _request(database, call.call_id))["sealed"] is False

        await call.finish_success()

        row = await _request(database, call.call_id)
        assert (row["sealed"], row["estimated"]) == (True, None)
        await _apply(database)
        assert await _drain(database) == pytest.approx((0.00125, 0))

    asyncio.run(scenario())


def test_a_late_real_delivery_is_refused_after_the_estimate(database: Database) -> None:
    async def scenario() -> None:
        call = await _admit(database)
        call.expect_success()
        await call.close_route()
        # No producer reports within the grace period.
        await call._try_seal(estimate=True)

        with pytest.raises(ValueError, match="no open inference request"):
            await _deliver(database, call.call_id, 0.00125)

        async with database.tx(timeout=timedelta(seconds=10)) as transaction:
            (count,) = await transaction.query_raw(
                'SELECT COUNT(*) AS deliveries FROM "LiteLLM_SpendLogDelivery"'
            )
        assert count["deliveries"] == 1, "the refused delivery rolled back its enqueue"
        assert (await _request(database, call.call_id))["charged"] == pytest.approx(_WORST_CASE)
        await _apply(database)
        assert await _drain(database) == pytest.approx((_WORST_CASE, _WORST_CASE))

    asyncio.run(scenario())


def test_a_delivery_racing_with_the_estimate_waits_and_is_refused(database: Database) -> None:
    async def scenario() -> None:
        call = await _admit(database)
        held = HeldDatabase(database.url)
        estimate = asyncio.create_task(accounting.charge_worst_case(held, call.call_id))
        await held.inside.wait()
        delivery = asyncio.create_task(_deliver(database, call.call_id, 0.00125))
        await asyncio.sleep(0.5)
        assert not delivery.done(), "the delivery waits for the estimate's row lock"

        held.release.set()
        assert await estimate == pytest.approx(_WORST_CASE)
        with pytest.raises(ValueError, match="no open inference request"):
            await delivery
        await _apply(database)
        assert await _drain(database) == pytest.approx((_WORST_CASE, _WORST_CASE))

    asyncio.run(scenario())


def test_a_delivery_committed_first_reduces_the_estimate(database: Database) -> None:
    async def scenario() -> None:
        call = await _admit(database)
        held = HeldDatabase(database.url)
        delivery = asyncio.create_task(_deliver(held, call.call_id, 0.00125))
        await held.inside.wait()
        estimate = asyncio.create_task(accounting.charge_worst_case(database, call.call_id))
        await asyncio.sleep(0.5)
        assert not estimate.done(), "the estimate waits for the delivery's row lock"

        held.release.set()
        await delivery
        assert await estimate == pytest.approx(_WORST_CASE - 0.00125)
        await _apply(database)
        assert await _drain(database) == pytest.approx((_WORST_CASE, _WORST_CASE - 0.00125))

    asyncio.run(scenario())


def test_a_running_producer_gets_a_grace_period(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(accounting, "RECEIPT_GRACE_SECONDS", 0.2)

    async def scenario() -> None:
        reporting = await _admit(database)
        reporting.expect_success()
        silent = await _admit(database)
        silent.expect_success()
        await reporting.close_route()
        await silent.close_route()
        assert not (await _request(database, silent.call_id))["sealed"]

        await _deliver(database, reporting.call_id, 0.00125)
        reporting.success.deliveries += 1
        await reporting.finish_success()
        row = await _sealed(database, silent.call_id)

        assert (await _request(database, reporting.call_id))["estimated"] is None
        assert (row["sealed"], row["estimated"]) == (True, pytest.approx(_WORST_CASE))
        await _apply(database)
        assert await _drain(database) == pytest.approx((_WORST_CASE + 0.00125, _WORST_CASE))

    asyncio.run(scenario())


def test_a_restarted_proxy_settles_requests_left_open(database: Database) -> None:
    async def scenario() -> None:
        open_call = await _admit(database)
        partial = await _admit(database)
        await _deliver(database, partial.call_id, 0.003)
        sealed = await _admit(database)
        await sealed.close_route()
        await _apply(database)

        # The previous proxy stopped before the open requests reached a terminal state.
        assert await accounting.sweep(database) == 2

        assert (await _request(database, open_call.call_id))["estimated"] == pytest.approx(
            _WORST_CASE
        )
        assert (await _request(database, partial.call_id))["estimated"] == pytest.approx(
            _WORST_CASE - 0.003
        )
        assert (await _request(database, sealed.call_id))["estimated"] == pytest.approx(_WORST_CASE)
        await _apply(database)
        assert await _drain(database) == pytest.approx((3 * _WORST_CASE, 3 * _WORST_CASE - 0.003))
        assert await accounting.sweep(database) == 0

    asyncio.run(scenario())


def test_the_deadline_ends_an_admitted_stream_and_charges_its_worst_case(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(accounting.REQUEST_TIMEOUT_VARIABLE, "0.5")
    sent: list[Mapping[str, object]] = []

    async def stream_forever(scope: dict[str, Any], receive: object, send: Any) -> None:  # noqa: ANN401
        del receive
        call = await _admit(database)
        scope[routes.REQUEST_ACCOUNTING] = call
        routes.start_deadline(scope)
        await send({"type": "http.response.start", "status": 200, "headers": []})
        while True:
            await send({"type": "http.response.body", "body": b"data: {}\n\n", "more_body": True})
            await asyncio.sleep(0.05)

    async def send(message: Mapping[str, object]) -> None:
        sent.append(message)

    async def receive() -> Mapping[str, object]:
        await asyncio.Event().wait()
        return {}

    async def scenario() -> Any:  # noqa: ANN401
        scope: dict[str, Any] = {"type": "http"}
        middleware = routes.WorkerAccountingMiddleware(stream_forever)
        await asyncio.wait_for(middleware(scope, receive, send), timeout=10)
        return scope[routes.REQUEST_ACCOUNTING]

    call = asyncio.run(scenario())

    assert sent[0]["type"] == "http.response.start"
    assert all(message.get("more_body") for message in sent[1:])
    row = asyncio.run(_request(database, call.call_id))
    assert (row["sealed"], row["estimated"]) == (True, pytest.approx(_WORST_CASE))


def test_a_request_without_admission_has_no_deadline(database: Database) -> None:
    del database
    with pytest.raises(RuntimeError, match="no deadline"):
        routes.start_deadline({"type": "http"})


def test_enqueued_estimates_count_against_the_key_budget(database: Database) -> None:
    async def scenario() -> None:
        async with database.tx(timeout=timedelta(seconds=10)) as transaction:
            await transaction.execute_raw(
                'UPDATE "LiteLLM_VerificationToken" SET max_budget = 0.015 WHERE token = $1',
                _TOKEN,
            )
        first = await _admit(database)
        await first.close_route()

        # The estimate is enqueued but not applied, so the proxy's spend counter lacks it.
        refused = await _try(database, "hw-next")
        assert refused == "over-budget"
        await _apply(database)
        refused = await _try(database, "hw-next")
        assert refused == "over-budget"
        assert await _drain(database) == pytest.approx((_WORST_CASE, _WORST_CASE))
        closed = await _try(database, "hw-next")
        assert closed == "closed"

    asyncio.run(scenario())


def test_admission_waits_for_an_open_request_near_the_key_budget(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        async with database.tx(timeout=timedelta(seconds=10)) as transaction:
            await transaction.execute_raw(
                'UPDATE "LiteLLM_VerificationToken" SET max_budget = 0.015 WHERE token = $1',
                _TOKEN,
            )
        reporting = await _admit(database)
        reporting.expect_success()
        await reporting.close_route()

        # The open request may still be charged its worst case, which would leave too little.
        waiting = asyncio.create_task(
            accounting.admit(database, _TOKEN, "hw-next", _MODEL, _WORST_CASE)
        )
        await _waiting()
        assert not waiting.done()
        await _deliver(database, reporting.call_id, 0.00125)
        reporting.success.deliveries += 1
        await reporting.finish_success()
        admission, silent = await waiting
        assert admission == "admitted"

        # A request without an outcome is refused once its estimate is recorded.
        monkeypatch.setattr(accounting, "RECEIPT_GRACE_SECONDS", 0.2)
        silent.expect_success()
        await silent.close_route()
        refused = await _try(database, "hw-last")
        assert refused == "over-budget"
        assert (await _request(database, "hw-next"))["estimated"] == pytest.approx(_WORST_CASE)

    asyncio.run(scenario())


def test_a_key_whose_earlier_request_stays_open_is_busy(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(accounting, "ADMISSION_WAIT_SECONDS", 0.5)

    async def scenario() -> None:
        async with database.tx(timeout=timedelta(seconds=10)) as transaction:
            await transaction.execute_raw(
                'UPDATE "LiteLLM_VerificationToken" SET max_budget = 0.015 WHERE token = $1',
                _TOKEN,
            )
        streaming = await _admit(database)
        busy = await _try(database, "hw-next")
        assert busy == "busy"
        assert not (await _request(database, streaming.call_id))["sealed"]

    asyncio.run(scenario())


def test_a_proven_outcome_whose_seal_failed_is_sealed_without_an_estimate(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(accounting, "RECEIPT_GRACE_SECONDS", 0.2)

    async def scenario() -> None:
        failing = FailingDatabase(database.url)
        call = await _admit(failing)
        call.expect_success()
        await _deliver(database, call.call_id, 0.00125)
        call.success.deliveries += 1
        await call.close_route()

        failing.failures = 1
        with pytest.raises(ConnectionError):
            await call.finish_success()

        row = await _sealed(database, call.call_id)
        assert (row["sealed"], row["estimated"]) == (True, None)
        await _apply(database)
        assert await _drain(database) == pytest.approx((0.00125, 0))

    asyncio.run(scenario())


def test_a_failed_settlement_does_not_replace_the_callback_error(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(accounting, "RECEIPT_GRACE_SECONDS", 0.2)

    async def scenario() -> None:
        failing = FailingDatabase(database.url)
        call = await _admit(failing)
        producer = call.register()
        await call.close_route()

        failing.failures = 1
        await accounting.release_producer(producer)
        assert not (await _request(database, call.call_id))["sealed"]

        row = await _sealed(database, call.call_id)
        assert (row["sealed"], row["estimated"]) == (True, pytest.approx(_WORST_CASE))

    asyncio.run(scenario())


def test_a_worker_request_is_bounded_by_the_declared_output() -> None:
    assert accounting.output_limit([_DEPLOYMENT]) == 1024
    with pytest.raises(ValueError, match="largest output"):
        accounting.output_limit([{"model_info": {**_INFO, "max_output_tokens": 0}}])
    # What the worker's OpenHands client sends for an agent call with native tools.
    agent = {
        "model": _MODEL,
        "messages": [],
        "tools": [],
        "stop": ["</function"],
        "stream": True,
        "stream_options": {"include_usage": True},
        "max_completion_tokens": 1024,
        "reasoning_effort": "high",
        "prompt_cache_key": "conversation",
        "metadata": {},
    }
    forwarded: dict[str, object] = dict(agent)
    assert accounting.bound_worker_request(agent, forwarded, 1024) is None
    assert forwarded == agent
    unbounded: dict[str, object] = {"model": _MODEL, "messages": []}
    assert accounting.bound_worker_request(dict(unbounded), unbounded, 1024) is None
    assert unbounded["max_tokens"] == 1024
    assert accounting.bound_worker_request({"n": 1, "max_tokens": 10}, {}, 1024) is None
    refusals: list[dict[str, object]] = [
        {"max_tokens": 1025},
        {"max_tokens": 0},
        {"max_tokens": True},
        {"max_completion_tokens": 1.5},
        {"n": 4, "max_tokens": 1024},
        {"n": True},
        {"max_tokens": 1, "extra_body": {"max_tokens": 100000, "n": 8}},
        {"max_new_tokens": 100000},
        {"num_predict": 100000},
        {"candidate_count": 8},
        {"stream_options": {"include_usage": True, "chunk_size": 1}},
        {"stream_options": "include_usage"},
    ]
    for refused in refusals:
        data = dict(refused)
        assert accounting.bound_worker_request(refused, data, 1024) is not None, refused
        assert data == refused, "a refused request is left unchanged"


def test_a_worker_key_without_a_budget_is_refused(database: Database) -> None:
    asyncio.run(_set_budget(database, None))
    assert asyncio.run(_try(database, "hw-next")) == "closed"


def test_an_earlier_table_layout_refuses_to_start(database: Database) -> None:
    async def scenario() -> None:
        async with database.tx(timeout=timedelta(seconds=10)) as transaction:
            await transaction.execute_raw(
                "ALTER TABLE heartwood_inference.request DROP COLUMN estimated"
            )
        with pytest.raises(Exception, match="estimated"):
            await accounting.install(database)

    asyncio.run(scenario())


def test_an_admission_whose_commit_reply_was_lost_is_settled_by_the_fallback(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(accounting, "RECEIPT_GRACE_SECONDS", 0.2)

    async def scenario() -> None:
        # The admission commits but its reply is lost, and the first settlement fails too.
        lossy = ScriptedDatabase(database.url, "after", "before")
        with pytest.raises(ConnectionError, match="commit reply"):
            await accounting.admit(lossy, _TOKEN, "hw-lost", _MODEL, _WORST_CASE)
        assert not (await _request(database, "hw-lost"))["sealed"]

        row = await _sealed(database, "hw-lost")
        assert (row["sealed"], row["estimated"]) == (True, pytest.approx(_WORST_CASE))
        # An admission that never committed leaves nothing to settle.
        failed = ScriptedDatabase(database.url, "before")
        with pytest.raises(ConnectionError, match="unavailable"):
            await accounting.admit(failed, _TOKEN, "hw-never", _MODEL, _WORST_CASE)
        async with database.tx(timeout=timedelta(seconds=10)) as transaction:
            rows = await transaction.query_raw(
                "SELECT id FROM heartwood_inference.request WHERE id = 'hw-never'"
            )
        assert rows == []

    asyncio.run(scenario())


def test_concurrent_admissions_of_one_key_near_its_budget(database: Database) -> None:
    async def scenario() -> None:
        await _set_budget(database, 0.015)
        first = await _admit(database)
        waiting = asyncio.create_task(_try(database, "hw-second"))
        await _waiting()
        # Only one admission of a key waits; another is answered at once.
        assert await _try(database, "hw-third") == "busy"
        assert not waiting.done()

        first.expect_success()
        await _deliver(database, first.call_id, 0.00125)
        first.success.deliveries += 1
        await first.close_route()
        await first.finish_success()
        assert await asyncio.wait_for(waiting, 5) == "admitted"
        assert accounting._WAITING == {}

    asyncio.run(scenario())


def test_admissions_far_below_the_budget_run_concurrently(database: Database) -> None:
    async def scenario() -> None:
        outcomes = await asyncio.gather(*(_try(database, f"hw-{index}") for index in range(5)))
        assert outcomes == ["admitted"] * 5

    asyncio.run(scenario())


def test_a_drain_closes_a_waiting_admission(database: Database) -> None:
    async def scenario() -> None:
        await _set_budget(database, 0.015)
        await _admit(database)
        waiting = asyncio.create_task(_try(database, "hw-second"))
        await _waiting()

        assert await _drain(database) is None
        assert await asyncio.wait_for(waiting, 5) == "closed"

    asyncio.run(scenario())


def test_a_caller_that_goes_away_stops_waiting(database: Database) -> None:
    async def scenario() -> None:
        await _set_budget(database, 0.015)
        await _admit(database)
        waiting = asyncio.create_task(_try(database, "hw-second"))
        await _waiting()

        waiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting
        assert accounting._WAITING == {}
        async with database.tx(timeout=timedelta(seconds=10)) as transaction:
            rows = await transaction.query_raw(
                "SELECT id FROM heartwood_inference.request WHERE id = 'hw-second'"
            )
        assert rows == []

    asyncio.run(scenario())


def test_a_worker_request_has_no_query_string_or_proxy_headers() -> None:
    # The headers that the worker's OpenHands client sends in a conversation.
    client = [
        "authorization",
        "content-type",
        "user-agent",
        "x-stainless-retry-count",
        "X-LiteLLM-Session-Id",
    ]
    assert accounting.worker_transport_refusal("", client) is None
    assert "query string" in accounting.worker_transport_refusal("model=other", client)
    assert "query string" in accounting.worker_transport_refusal("api-version=1", client)
    for header in ("X-LiteLLM-Tags", "x-litellm-trace-id", "x-litellm-timeout"):
        refusal = accounting.worker_transport_refusal("", [*client, header])
        assert refusal is not None
        assert header in refusal


# Requests of the Heartwood worker's pinned OpenHands client in a conversation, recorded
# by the recorder of packages/gateway/tests/test_platform_route_requests.py for a plain,
# a prompt-tool, a reasoning and a manual-thinking Claude model. Header values other
# than the ones the proxy reads are blanked.
_WORKER_REQUESTS = json.loads(
    (Path(__file__).parent / "fixtures" / "worker-requests.json").read_text(encoding="utf-8")
)


@pytest.mark.parametrize("request_index", range(len(_WORKER_REQUESTS)))
def test_recorded_worker_requests_pass_the_worker_checks(request_index: int) -> None:
    recorded = _WORKER_REQUESTS[request_index]
    path, _, query = recorded["path"].partition("?")
    assert path == "/v1/chat/completions"
    assert accounting.worker_transport_refusal(query, recorded["headers"]) is None
    # The proxy adds its metadata before the check.
    client = {**recorded["body"], "metadata": {}}
    forwarded = dict(client)
    assert accounting.bound_worker_request(client, forwarded, 1024) is None
    assert forwarded == client, "a bounded request keeps its own output limit"
    assert any(name == "x-litellm-session-id" for name in recorded["headers"])
