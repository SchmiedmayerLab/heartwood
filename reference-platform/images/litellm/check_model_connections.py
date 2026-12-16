# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""Check the connect bound in the patched proxy image, so a changed LiteLLM fails the build.

The aiohttp transport must take each attempt's connect timeouts from the bound, and report
an attempt that reaches it as ConnectionNotEstablishedError, which LiteLLM's
AsyncHTTPHandler does not retry and which is no timeout.
"""

import asyncio
import os

import aiohttp
import httpx
from litellm.llms.custom_httpx import aiohttp_transport
from litellm.llms.custom_httpx.heartwood_model_connections import (
    CONNECT_TIMEOUT_VARIABLE,
    ConnectionNotEstablishedError,
)


class _Session:
    """Records the timeout of a request instead of sending it."""

    closed = False

    def __init__(self) -> None:
        self.timeout: aiohttp.ClientTimeout | None = None

    def request(self, **arguments: object) -> object:
        timeout = arguments["timeout"]
        assert isinstance(timeout, aiohttp.ClientTimeout)
        self.timeout = timeout
        raise aiohttp.ConnectionTimeoutError("Connection timeout to host")


async def _check() -> None:
    os.environ[CONNECT_TIMEOUT_VARIABLE] = "5"
    session = _Session()
    transport = aiohttp_transport.LiteLLMAiohttpTransport(client=lambda: session)  # type: ignore[arg-type,return-value]
    request = httpx.Request(
        "POST",
        "https://model.invalid/v1/chat/completions",
        extensions={"timeout": {"connect": 600.0, "read": 600.0, "write": 600.0, "pool": 600.0}},
    )
    try:
        await transport.handle_async_request(request)
    except ConnectionNotEstablishedError:
        pass
    else:
        raise AssertionError("a connect timeout is not reported as ConnectionNotEstablishedError")
    assert session.timeout is not None
    assert session.timeout.sock_connect == 5, session.timeout
    # The connect limit covers the name resolution and every address of the host.
    assert session.timeout.connect == 5, session.timeout
    assert session.timeout.sock_read == 600, session.timeout
    retried_or_timeout = (httpx.ConnectError, httpx.TimeoutException)
    assert not issubclass(ConnectionNotEstablishedError, retried_or_timeout)


if __name__ == "__main__":
    asyncio.run(_check())
    print("The connect bound of the proxy's aiohttp transport is in place.")
