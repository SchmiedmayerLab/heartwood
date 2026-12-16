# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""The bound on connecting to a model backend.

LiteLLM gives a model call one timeout for connecting and for each read, the request
timeout. A backend whose network drops connection attempts instead of refusing them
would hold the call for that whole time. The proxy's HTTP transport bounds each
connection attempt by ``HEARTWOOD_MODEL_CONNECT_TIMEOUT_SECONDS`` and reports an attempt
that reaches the bound as a connection error, as it reports a refused connection.
Reads keep the request timeout.
"""

from __future__ import annotations

import os
from math import isfinite, nan

CONNECT_TIMEOUT_VARIABLE = "HEARTWOOD_MODEL_CONNECT_TIMEOUT_SECONDS"


def connect_timeout() -> float:
    """Return the configured bound of one connection attempt, refusing a missing value."""
    try:
        seconds = float(os.environ[CONNECT_TIMEOUT_VARIABLE])
    except (KeyError, ValueError):
        seconds = nan
    if not isfinite(seconds) or seconds <= 0:
        raise RuntimeError(f"{CONNECT_TIMEOUT_VARIABLE} must be a positive number of seconds")
    return seconds


def bounded_connect(requested: float | None) -> float:
    """Return the time a connection attempt may take: the call's own limit, at most the bound."""
    bound = connect_timeout()
    return bound if requested is None else min(requested, bound)
