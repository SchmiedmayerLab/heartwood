# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""Worker-key lifecycle endpoints of the platform's inference proxy."""

import logging
from collections.abc import Callable
from hmac import compare_digest
from typing import Annotated

from anyio import CancelScope, current_time
from fastapi import APIRouter, Depends, Header, HTTPException
from litellm.proxy.heartwood_request_accounting import (
    MissingWorkerKeyError,
    RequestAccounting,
    drain,
    fence_creation,
    request_timeout,
)
from litellm.repositories.accounting_delivery_repository import LedgerDatabase
from pydantic import BaseModel, Field
from starlette.types import ASGIApp, Receive, Scope, Send

REQUEST_ACCOUNTING = "heartwood.request_accounting"
_REQUEST_DEADLINE = "heartwood.request_deadline"
_LOGGER = logging.getLogger(__name__)


def start_deadline(scope: Scope) -> None:
    """Bound an admitted worker request, including its response stream, from now on."""
    deadline = scope.get(_REQUEST_DEADLINE)
    if not isinstance(deadline, CancelScope):
        raise RuntimeError("the worker request has no deadline")
    deadline.deadline = current_time() + request_timeout()


class WorkerAccountingMiddleware:
    """Keep accounting open until the ASGI response and streaming code finish."""

    def __init__(self, app: ASGIApp) -> None:
        """Wrap the installed proxy's full response lifetime."""
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Record route completion without treating HTTP completion as spend proof.

        Admission arms the request's deadline, which ends the route and its upstream
        stream when it passes.
        """
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        try:
            with CancelScope() as deadline:
                scope[_REQUEST_DEADLINE] = deadline
                await self.app(scope, receive, send)
            if deadline.cancelled_caught:
                _LOGGER.warning("A worker request reached its deadline and was ended")
        finally:
            accounting = scope.get(REQUEST_ACCOUNTING)
            if isinstance(accounting, RequestAccounting):
                with CancelScope(shield=True):
                    await accounting.close_route()


class WorkerKeyHash(BaseModel):
    """The canonical token hash of a worker key."""

    key: Annotated[str, Field(min_length=64, max_length=64, pattern="^[a-f0-9]{64}$")]


def drain_routes(
    database: Callable[[], LedgerDatabase | None],
    master_key: Callable[[], str | None],
) -> APIRouter:
    """Bind key lifecycle endpoints to the proxy's writer and master key."""
    router = APIRouter()

    def require_writer(
        authorization: Annotated[str | None, Header()] = None,
    ) -> LedgerDatabase:
        configured_key = master_key()
        if (
            not configured_key
            or authorization is None
            or not compare_digest(authorization.encode(), f"Bearer {configured_key}".encode())
        ):
            raise HTTPException(403, "The proxy master key is required")
        writer = database()
        if writer is None:
            raise HTTPException(503, "The accounting database is unavailable")
        return writer

    @router.post("/heartwood/keys/drain")
    async def drain_worker_key(
        request: WorkerKeyHash,
        writer: Annotated[LedgerDatabase, Depends(require_writer)],
    ) -> dict[str, bool | float]:
        try:
            drained = await drain(writer, request.key)
        except MissingWorkerKeyError as error:
            raise HTTPException(404, "The worker key does not exist") from error
        if drained is None:
            return {"drained": False}
        spend, estimated = drained
        return {"drained": True, "spend": spend, "estimated": estimated}

    @router.post("/heartwood/keys/fence-creation")
    async def fence_worker_key(
        request: WorkerKeyHash,
        writer: Annotated[LedgerDatabase, Depends(require_writer)],
    ) -> dict[str, bool]:
        await fence_creation(writer, request.key)
        return {"fenced": True}

    return router
