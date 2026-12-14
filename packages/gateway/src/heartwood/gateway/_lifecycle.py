# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""Admission and draining of calls owned by one gateway instance."""

import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from functools import wraps
from threading import Condition, get_ident
from typing import Concatenate, Protocol, cast

from heartwood.gateway._diagnostics import diagnostic_for


class GatewayClosedError(RuntimeError):
    """Raised when a caller enters a gateway after shutdown admission closes."""


class GatewayDrainedError(GatewayClosedError):
    """Raised for a command or model transfer start while a platform drain closed admission."""

    def __init__(
        self,
        detail: str = (
            "the platform is stopping this idle gateway and accepts no commands; "
            "send the command again after the session restarts"
        ),
    ) -> None:
        diagnostic = diagnostic_for("gateway-drained")
        self.code = diagnostic.code
        self.detail = detail
        super().__init__(f"{self.code}: {self.detail}")


_TRANSFER_REFUSED = (
    "the platform is stopping this idle gateway and starts no model download or transfer; "
    "start it again after the session restarts"
)


class GatewayOperations:
    """Let accepted calls finish without admitting new calls during shutdown.

    Session commands are also counted, so a platform drain can close their admission in
    one step with its check that nothing runs. Commands that arrive while that check runs
    wait for its outcome: they are refused after ``drained`` and admitted after ``busy``.
    """

    def __init__(
        self,
        *,
        on_enter: Callable[[], None] | None = None,
        clock: Callable[[], float] = time.time,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._condition = Condition()
        self._active: dict[int, int] = {}
        self._closing = False
        self._on_enter = on_enter
        self.clock = clock
        self.monotonic = monotonic
        self._commands = 0
        self._imports = 0
        self.last_import_end: float | None = None
        self._deciding = False
        self._drained_until: float | None = None
        self.started_at = clock()
        self.last_command_at: float | None = None
        self.last_command_end: float | None = None

    @contextmanager
    def enter(self) -> Iterator[None]:
        thread_id = get_ident()
        with self._condition:
            depth = self._active.get(thread_id, 0)
            if self._closing and depth == 0:
                raise GatewayClosedError("gateway is shutting down or stopped")
            self._active[thread_id] = depth + 1
        try:
            if depth == 0 and self._on_enter is not None:
                self._on_enter()
            yield
        finally:
            with self._condition:
                depth = self._active[thread_id] - 1
                if depth:
                    self._active[thread_id] = depth
                else:
                    del self._active[thread_id]
                    self._condition.notify_all()

    @contextmanager
    def command(self) -> Iterator[None]:
        """Admit one session command unless a drain closed command admission."""
        with self._condition:
            self._condition.wait_for(lambda: not self._deciding)
            if self._drained_locked():
                raise GatewayDrainedError
            self._commands += 1
            self.last_command_at = self.clock()
        try:
            yield
        finally:
            with self._condition:
                self._commands -= 1
                self.last_command_end = self.clock()

    @contextmanager
    def model_transfer(self) -> Iterator[None]:
        """Admit the start of a model download or bundle transfer unless a drain closed it.

        The start runs while admission is held, so a drain that follows counts the
        transfer, and a start never falls between a drain's check and its close.
        """
        with self._condition:
            self._condition.wait_for(lambda: not self._deciding)
            if self._drained_locked():
                raise GatewayDrainedError(_TRANSFER_REFUSED)
            yield

    @contextmanager
    def local_import(self) -> Iterator[None]:
        """Admit and count a model import that copies files in the calling request.

        Like a session command, it waits while a drain decides, is refused after
        ``drained``, and keeps the gateway busy until it returns.
        """
        with self._condition:
            self._condition.wait_for(lambda: not self._deciding)
            if self._drained_locked():
                raise GatewayDrainedError(_TRANSFER_REFUSED)
            self._imports += 1
        try:
            yield
        finally:
            with self._condition:
                self._imports -= 1
                self.last_import_end = self.clock()

    @property
    def imports(self) -> int:
        """Return the number of model imports in progress in requests."""
        with self._condition:
            return self._imports

    @property
    def commands(self) -> int:
        """Return the number of session commands in progress."""
        with self._condition:
            return self._commands

    @property
    def drained(self) -> bool:
        """Return whether a drain holds command admission closed."""
        with self._condition:
            return self._drained_locked()

    def drain(
        self, busy: Callable[[], tuple[str, ...]], *, reopen_after: float
    ) -> tuple[str, tuple[str, ...], float | None]:
        """Close command admission when no command runs and ``busy`` reports nothing.

        No command is admitted between the check and the close, and drains run one at a
        time. A check that fails leaves admission open. Returns the outcome, the reasons
        for ``busy``, and the wall-clock time admission reopens after ``drained``.
        """
        with self._condition:
            self._condition.wait_for(lambda: not self._deciding)
            if self._closing:
                raise GatewayClosedError("gateway is shutting down or stopped")
            if self._commands:
                self._drained_until = None
                return "busy", ("command",), None
            self._deciding = True
        drained = False
        try:
            reasons = busy()
            drained = not reasons
        finally:
            with self._condition:
                self._deciding = False
                drained = drained and not self._closing
                self._drained_until = self.monotonic() + reopen_after if drained else None
                self._condition.notify_all()
        if not drained:
            if not reasons:
                # Shutdown began while the check ran.
                raise GatewayClosedError("gateway is shutting down or stopped")
            return "busy", reasons, None
        return "drained", (), self.clock() + reopen_after

    def _drained_locked(self) -> bool:
        if self._drained_until is not None and self.monotonic() >= self._drained_until:
            self._drained_until = None
        return self._drained_until is not None

    def close_admission(self) -> None:
        with self._condition:
            if get_ident() in self._active:
                raise RuntimeError("cannot stop the gateway from inside an active gateway call")
            self._closing = True

    def wait_for_idle(self, *, timeout: float) -> None:
        with self._condition:
            if not self._condition.wait_for(lambda: not self._active, timeout=timeout):
                raise TimeoutError("gateway calls are still active; shutdown is incomplete")


class _OperationOwner(Protocol):
    _operations: GatewayOperations


def gateway_operation[Owner: _OperationOwner, **Parameters, Return](
    method: Callable[Concatenate[Owner, Parameters], Return],
) -> Callable[Concatenate[Owner, Parameters], Return]:
    @wraps(method)
    def admitted(self: Owner, *args: Parameters.args, **kwargs: Parameters.kwargs) -> Return:
        with self._operations.enter():
            return method(self, *args, **kwargs)

    return cast(Callable[Concatenate[Owner, Parameters], Return], admitted)
