# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""The managed model route of sessions: virtual keys in LiteLLM and their settlement.

Each session has one virtual key for its workers and one for model discovery by its
Heartwood gateway. The worker key lists the route's models and only the inference routes,
and its budget is the session's reservation minus the cost of one request, because the
proxy checks spending before a request and the last admitted request can end above the
budget. The key lives only in the provider of the session's OpenShell gateway. The
discovery key may only list models. The control service keeps the hashes of both keys.

The proxy charges a request that ends without terminal usage the largest cost of one
request to its model, so that request also ends within the reservation. Settlement
reports that estimated part of the spend separately.

A worker key that the proxy does not have cannot be measured, as when the proxy's database
was restored from an earlier backup than the control service's. Such a key is fenced and
counts as having spent its whole budget, as an estimate, so the session can still launch
with nothing left to spend, or be deleted.
"""

from __future__ import annotations

import secrets
import sqlite3
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal, localcontext
from pathlib import Path
from uuid import uuid4

from heartwood_platform.control.litellm import (
    InferenceGatewayError,
    LiteLLM,
    Spend,
    UnknownKeyError,
    key_hash,
)
from heartwood_platform.control.openshell import OpenShellProviders, ProviderBinding
from heartwood_platform.control.prices import PriceSheet

# The routes of a worker key: requests and the model list.
WORKER_ROUTES = ("/v1/chat/completions", "/v1/models")
DISCOVERY_ROUTES = ("/v1/models",)
# The discovery key cannot call a model; its budget is the smallest amount nonetheless.
_DISCOVERY_BUDGET = Decimal("0.000001")
_PRECISION = 60
# OpenShell retains successful mutation receipts for 24 hours. Stop retrying
# before the server could accept the same request ID as a new mutation.
_ROTATION_REPLAY_WINDOW = timedelta(hours=23)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS session_key (
    session TEXT PRIMARY KEY,
    token TEXT NOT NULL,
    discovery TEXT,
    retired TEXT,
    max_budget TEXT NOT NULL,
    carried TEXT NOT NULL,
    carried_estimated TEXT NOT NULL,
    settled TEXT,
    settled_estimated TEXT,
    created_at TEXT NOT NULL,
    CHECK ((settled IS NULL) = (settled_estimated IS NULL))
) STRICT
"""

_ROTATION_SCHEMA = """
CREATE TABLE IF NOT EXISTS session_key_rotation (
    session TEXT PRIMARY KEY,
    operation_id TEXT NOT NULL,
    old_token TEXT NOT NULL,
    new_token TEXT NOT NULL,
    expected_id TEXT,
    expected_version TEXT,
    mutation_scope TEXT NOT NULL,
    measured TEXT,
    measured_estimated TEXT,
    profile_binding TEXT NOT NULL,
    attempted_at TEXT,
    installed INTEGER NOT NULL,
    CHECK ((expected_id IS NULL) = (expected_version IS NULL)),
    CHECK ((measured IS NULL) = (measured_estimated IS NULL))
) STRICT
"""


class InferenceSetupError(Exception):
    """The route's models or prices do not allow a budgeted session key."""


@dataclass(frozen=True)
class RouteModel:
    """A model of the route and the largest request it accepts."""

    name: str
    max_input_tokens: int
    max_output_tokens: int
    supports_tool_calls: bool = False


def request_headroom(models: tuple[RouteModel, ...], prices: PriceSheet) -> Decimal:
    """Return the largest cost of one request to any model of the route.

    Each model's runtime profile in the price sheet has the model's name and prices its
    input and output tokens.
    """
    if not models:
        raise InferenceSetupError("the model route has no model")
    costs = []
    for model in models:
        profile = prices.profile(model.name)
        if profile is None or profile.kind != "inference":
            raise InferenceSetupError(f"the price sheet has no inference price for {model.name}")
        tokens = {"input_tokens": model.max_input_tokens, "output_tokens": model.max_output_tokens}
        with localcontext(prec=_PRECISION):
            costs.append(
                sum(
                    (
                        Decimal(tokens[rate.measure])
                        * Decimal(prices.price(rate.sku_price_id).unit_price)
                        / Decimal(rate.quantity_per_pricing_unit)
                        for rate in profile.rates
                    ),
                    Decimal(0),
                )
            )
    return max(costs)


@dataclass(frozen=True)
class SessionRoute:
    """Where the session's OpenShell gateway is and how to authenticate to it."""

    endpoint: str
    client: dict[str, str]


@dataclass(frozen=True)
class _Keys:
    token: str
    discovery: str | None
    # The discovery key before the current one, which a gateway started before the
    # last launch may still hold; the next launch deletes it.
    retired: str | None
    max_budget: Decimal
    carried: Spend
    settled: Spend | None
    binding: ProviderBinding | None = None


@dataclass(frozen=True)
class _Rotation:
    operation_id: str
    old_token: str
    new_token: str
    expected: ProviderBinding | None
    mutation_scope: str
    profile_binding: str
    measured: Spend | None = None
    attempted_at: datetime | None = None
    installed: bool = False


class ManagedInference:
    """Creates, rotates and settles the virtual keys of sessions."""

    def __init__(
        self,
        database: Path,
        proxy: LiteLLM,
        providers: OpenShellProviders,
        models: tuple[RouteModel, ...],
        prices: PriceSheet,
        *,
        settle_wait_seconds: float,
        poll_seconds: float = 5.0,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        """Keep the key hashes in ``database`` and call the proxy and the OpenShell gateways.

        Settlement and rotation fence the key and poll for the proxy's final receipts
        within ``settle_wait_seconds``.
        """
        self._database = database
        self._proxy = proxy
        self._providers = providers
        self._models = tuple(model.name for model in models)
        self.headroom = request_headroom(models, prices)
        self._settle_wait = settle_wait_seconds
        self._poll = poll_seconds
        self._sleep = sleep
        self._clock = clock
        self._monotonic = monotonic
        with self._transaction() as connection:
            connection.execute(_SCHEMA)
            connection.execute(_ROTATION_SCHEMA)
            connection.execute(
                "CREATE TABLE IF NOT EXISTS session_inference_close"
                " (session TEXT PRIMARY KEY) STRICT"
            )
            connection.execute(
                "CREATE TABLE IF NOT EXISTS session_provider (session TEXT PRIMARY KEY,"
                " provider_id TEXT NOT NULL, resource_version TEXT NOT NULL) STRICT"
            )

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        connection = sqlite3.connect(self._database, timeout=30, isolation_level=None)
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

    def _keys(self, session: str) -> _Keys | None:
        with self._transaction() as connection:
            row = connection.execute(
                "SELECT token, discovery, retired, max_budget, carried, carried_estimated,"
                " settled, settled_estimated, provider_id, resource_version"
                " FROM session_key"
                " LEFT JOIN session_provider USING(session)"
                " WHERE session = ?",
                (session,),
            ).fetchone()
        if row is None:
            return None
        return _Keys(
            row[0],
            row[1],
            row[2],
            Decimal(row[3]),
            Spend(Decimal(row[4]), Decimal(row[5])),
            None if row[6] is None else Spend(Decimal(row[6]), Decimal(row[7])),
            None if row[8] is None else ProviderBinding(row[8], int(row[9])),
        )

    def _is_closing(self, session: str) -> bool:
        with self._transaction() as connection:
            return (
                connection.execute(
                    "SELECT 1 FROM session_inference_close WHERE session = ?", (session,)
                ).fetchone()
                is not None
            )

    def _store(self, session: str, keys: _Keys, *, installed_rotation: str | None = None) -> None:
        with self._transaction() as connection:
            connection.execute(
                "INSERT INTO session_key VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
                " ON CONFLICT (session) DO UPDATE SET token = excluded.token,"
                " discovery = excluded.discovery, retired = excluded.retired,"
                " max_budget = excluded.max_budget, carried = excluded.carried,"
                " carried_estimated = excluded.carried_estimated, settled = excluded.settled,"
                " settled_estimated = excluded.settled_estimated",
                (
                    session,
                    keys.token,
                    keys.discovery,
                    keys.retired,
                    str(keys.max_budget),
                    str(keys.carried.amount),
                    str(keys.carried.estimated),
                    None if keys.settled is None else str(keys.settled.amount),
                    None if keys.settled is None else str(keys.settled.estimated),
                    self._clock().isoformat(),
                ),
            )

            if keys.binding is not None:
                connection.execute(
                    "INSERT INTO session_provider VALUES (?, ?, ?) ON CONFLICT(session) DO UPDATE"
                    " SET provider_id = excluded.provider_id,"
                    " resource_version = excluded.resource_version",
                    (session, keys.binding.id, str(keys.binding.version)),
                )
            if installed_rotation is not None:
                updated = connection.execute(
                    "UPDATE session_key_rotation SET installed = 1"
                    " WHERE session = ? AND operation_id = ? AND installed = 0",
                    (session, installed_rotation),
                ).rowcount
                if updated != 1:
                    raise InferenceSetupError("the installed key has no pending rotation")

    def _rotation(self, session: str) -> _Rotation | None:
        with self._transaction() as connection:
            row = connection.execute(
                "SELECT operation_id, old_token, new_token, expected_id, expected_version,"
                " mutation_scope, measured, measured_estimated, profile_binding, attempted_at,"
                " installed FROM session_key_rotation WHERE session = ?",
                (session,),
            ).fetchone()
        if row is None:
            return None
        return _Rotation(
            row[0],
            row[1],
            row[2],
            None if row[3] is None else ProviderBinding(row[3], int(row[4])),
            row[5],
            row[8],
            None if row[6] is None else Spend(Decimal(row[6]), Decimal(row[7])),
            None if row[9] is None else datetime.fromisoformat(row[9]),
            bool(row[10]),
        )

    def _start_rotation(
        self,
        session: str,
        token: str,
        expected: ProviderBinding | None,
        profile_binding: str,
    ) -> _Rotation:
        operation_id = str(uuid4())
        new_token = key_hash(self._proxy.rotation_key(operation_id))
        scope = self._providers.mutation_scope
        with self._transaction() as connection:
            connection.execute(
                "INSERT INTO session_key_rotation"
                " VALUES (?, ?, ?, ?, ?, ?, ?, NULL, NULL, ?, NULL, 0)",
                (
                    session,
                    operation_id,
                    token,
                    new_token,
                    None if expected is None else expected.id,
                    None if expected is None else str(expected.version),
                    scope,
                    profile_binding,
                ),
            )
        return _Rotation(operation_id, token, new_token, expected, scope, profile_binding)

    def _save_rotation_progress(self, session: str, rotation: _Rotation) -> None:
        with self._transaction() as connection:
            updated = connection.execute(
                "UPDATE session_key_rotation"
                " SET measured = ?, measured_estimated = ?, attempted_at = ?"
                " WHERE session = ? AND operation_id = ? AND installed = 0",
                (
                    None if rotation.measured is None else str(rotation.measured.amount),
                    None if rotation.measured is None else str(rotation.measured.estimated),
                    None if rotation.attempted_at is None else rotation.attempted_at.isoformat(),
                    session,
                    rotation.operation_id,
                ),
            ).rowcount
            if updated != 1:
                raise InferenceSetupError("the pending key rotation changed")

    def _remove_rotation(self, session: str, rotation: _Rotation) -> None:
        with self._transaction() as connection:
            connection.execute(
                "DELETE FROM session_key_rotation WHERE session = ? AND operation_id = ?",
                (session, rotation.operation_id),
            )

    def _retire_worker_key(self, token: str) -> None:
        self._proxy.fence_key_creation(token)
        self._proxy.delete_key(token)

    def _generate(
        self, session: str, project: str, max_budget: Decimal, *, requested_key: str | None = None
    ) -> str:
        return self._proxy.generate_key(
            alias=f"hw-session-{session}-{secrets.token_hex(4)}",
            models=self._models,
            allowed_routes=WORKER_ROUTES,
            max_budget=max_budget,
            metadata={
                "session": session,
                "project": project,
                "purpose": "worker",
                "heartwood_accounting": "1",
            },
            # One request at a time: the proxy checks the spending before a request and
            # counts its cost when it ends, so the budget leaves room for one request.
            max_parallel_requests=1,
            requested_key=requested_key,
        )

    def prepare(
        self, session: str, project: str, reservation: Decimal, route: SessionRoute
    ) -> dict[str, str]:
        """Give a session its worker key and a new discovery key.

        The worker key is created at the first launch and kept afterwards, with the
        route's current models, so a model removed from the route is refused at once. A
        session whose OpenShell gateway lost the provider gets a rotated key. The reply
        holds the files for the gateway's Secret.
        """
        keys = self._keys(session)
        if self._is_closing(session) or (keys is not None and keys.settled is not None):
            raise InferenceSetupError("the session's inference is closing or settled")
        if keys is None:
            # The budget leaves room for the request that ends above it.
            with localcontext(prec=_PRECISION):
                budget = reservation - self.headroom
            key = self._generate(session, project, budget)
            keys = _Keys(key_hash(key), None, None, budget, Spend(Decimal(0)), None)
            self._store(session, keys)
            binding = self._providers.apply(route.endpoint, route.client, key, None)
            keys = replace(keys, binding=binding)
            self._store(session, keys)
        else:
            if (rotation := self._rotation(session)) is not None:
                keys = self._resume_rotation(session, project, keys, route, rotation)
            present = self._providers.reconcile(route.endpoint, route.client, keys.binding)
            if present:
                self._proxy.update_key(keys.token, models=self._models)
            else:
                keys = self._rotate(session, project, keys, route, None)
        discovery = self._proxy.generate_key(
            alias=f"hw-discovery-{session}-{secrets.token_hex(4)}",
            models=self._models,
            allowed_routes=DISCOVERY_ROUTES,
            max_budget=_DISCOVERY_BUDGET,
            metadata={"session": session, "project": project, "purpose": "discovery"},
        )
        # The gateway started before this launch keeps the previous discovery key until
        # it stops; the key before it is deleted.
        self._store(
            session,
            replace(keys, discovery=key_hash(discovery), retired=keys.discovery),
        )
        if keys.retired is not None:
            self._proxy.delete_key(keys.retired)
        return {"model-discovery-key": discovery}

    def _measure(self, token: str, budget: Decimal) -> Spend:
        """Return the spend only after the proxy has accounted for every admission.

        A key that the proxy does not have is fenced, so it cannot be created later, and
        its whole ``budget`` is returned as an estimate.
        """
        deadline = self._monotonic() + self._settle_wait
        while True:
            try:
                spend = self._proxy.drain_key(token)
            except UnknownKeyError:
                self._proxy.fence_key_creation(token)
                return Spend(budget, budget)
            if spend is not None:
                return spend
            remaining = deadline - self._monotonic()
            if remaining <= 0:
                break
            self._sleep(min(self._poll, remaining))
        raise InferenceGatewayError("the worker key still has unaccounted requests")

    def _rotate(
        self,
        session: str,
        project: str,
        keys: _Keys,
        route: SessionRoute,
        expected: ProviderBinding | None,
    ) -> _Keys:
        profile_binding = self._providers.prepare_mutation(route.endpoint, route.client, expected)
        rotation = self._start_rotation(session, keys.token, expected, profile_binding)
        return self._resume_rotation(session, project, keys, route, rotation)

    def _resume_rotation(
        self,
        session: str,
        project: str,
        keys: _Keys,
        route: SessionRoute,
        rotation: _Rotation,
    ) -> _Keys:
        if rotation.installed:
            if keys.token != rotation.new_token:
                raise InferenceSetupError("the installed rotation does not match the worker key")
            self._retire_worker_key(rotation.old_token)
            self._remove_rotation(session, rotation)
            return keys
        if keys.token != rotation.old_token:
            raise InferenceSetupError("the pending rotation does not match the worker key")
        if rotation.mutation_scope != self._providers.mutation_scope:
            raise InferenceGatewayError("the provider configuration changed during key rotation")

        spend = rotation.measured
        if spend is None:
            spend = self._measure(rotation.old_token, _remaining(keys, keys.carried))
            rotation = replace(rotation, measured=spend)
            self._save_rotation_progress(session, rotation)
        carried = _add(keys.carried, spend)
        budget = _remaining(keys, carried)

        key = self._proxy.rotation_key(rotation.operation_id)
        if key_hash(key) != rotation.new_token:
            raise InferenceSetupError("the proxy master key changed during the worker key rotation")
        attempted = rotation.attempted_at
        if attempted is not None and self._clock() - attempted >= _ROTATION_REPLAY_WINDOW:
            raise InferenceSetupError("the provider's rotation receipt can no longer be replayed")
        info = self._proxy.key_info(rotation.new_token)
        if info is not None and info.status != "active":
            raise InferenceGatewayError("the replacement worker key is no longer active")
        if info is None:
            if attempted is not None:
                raise InferenceGatewayError("the replacement worker key is missing during rotation")
            self._generate(session, project, budget, requested_key=key)
        if attempted is None:
            rotation = replace(rotation, attempted_at=self._clock())
            self._save_rotation_progress(session, rotation)
        binding = self._providers.apply(
            route.endpoint,
            route.client,
            key,
            rotation.expected,
            request_id=rotation.operation_id,
            profile_binding=rotation.profile_binding,
        )
        rotated = replace(keys, token=rotation.new_token, carried=carried, binding=binding)
        self._store(session, rotated, installed_rotation=rotation.operation_id)
        self._retire_worker_key(rotation.old_token)
        self._remove_rotation(session, rotation)
        return rotated

    def rotate(self, session: str, project: str, route: SessionRoute) -> None:
        """Replace the worker key of a session; the new key keeps the remaining budget.

        Workers attached to the previous key fail; the next worker uses the new key.
        """
        keys = self._keys(session)
        if keys is None or keys.settled is not None or self._is_closing(session):
            raise InferenceSetupError("the session has no key to rotate")
        if (rotation := self._rotation(session)) is not None:
            self._resume_rotation(session, project, keys, route, rotation)
            return
        present = self._providers.reconcile(route.endpoint, route.client, keys.binding)
        self._rotate(session, project, keys, route, keys.binding if present else None)

    def settle(self, session: str) -> Spend:
        """Stop a session's inference and return what all of its keys incurred.

        The amount is recorded before the keys are deleted, so a repeated call returns it.
        """
        with self._transaction() as connection:
            connection.execute(
                "INSERT OR IGNORE INTO session_inference_close VALUES (?)", (session,)
            )
        keys = self._keys(session)
        if keys is None:
            return Spend(Decimal(0))
        rotation = self._rotation(session)
        if keys.settled is None:
            budget = _remaining(keys, keys.carried)
            if rotation is None or rotation.installed:
                spend = self._measure(keys.token, budget)
            else:
                current = rotation.measured
                spend = self._measure(keys.token, budget) if current is None else current
                if rotation.attempted_at is not None:
                    # A lost provider reply may mean the successor served requests.
                    successor = _remaining(keys, _add(keys.carried, spend))
                    spend = _add(spend, self._measure(rotation.new_token, successor))
            keys = replace(keys, settled=_add(keys.carried, spend))
            self._store(session, keys)
        self._retire_worker_key(keys.token)
        for token in (keys.discovery, keys.retired):
            if token is not None:
                self._proxy.delete_key(token)
        if rotation is not None:
            remaining = rotation.old_token if rotation.installed else rotation.new_token
            self._retire_worker_key(remaining)
            self._remove_rotation(session, rotation)
        assert keys.settled is not None
        return keys.settled

    def settled(self, session: str) -> bool:
        """Return whether a session's inference is settled and its keys are gone."""
        keys = self._keys(session)
        return keys is not None and keys.settled is not None

    def launch_closed(self, session: str) -> bool:
        """Return whether deletion has started, even before spending can be settled."""
        return self._is_closing(session) or self.settled(session)

    def forget(self, session: str) -> None:
        """Remove the record of a deleted session's keys."""
        with self._transaction() as connection:
            connection.execute("DELETE FROM session_key WHERE session = ?", (session,))
            connection.execute("DELETE FROM session_provider WHERE session = ?", (session,))
            connection.execute("DELETE FROM session_key_rotation WHERE session = ?", (session,))
            connection.execute("DELETE FROM session_inference_close WHERE session = ?", (session,))


def _remaining(keys: _Keys, carried: Spend) -> Decimal:
    """Return the budget of a session's worker key after what earlier keys carried."""
    with localcontext(prec=_PRECISION):
        return max(keys.max_budget - carried.amount, Decimal(0))


def _add(first: Spend, second: Spend) -> Spend:
    with localcontext(prec=_PRECISION):
        return Spend(first.amount + second.amount, first.estimated + second.estimated)
