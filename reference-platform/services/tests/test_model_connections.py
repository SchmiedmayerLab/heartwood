# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""The bound on connecting to a model backend in the platform's LiteLLM overlay."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType

import pytest

_OVERLAY = Path(__file__).parents[2] / "images" / "litellm"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "heartwood_model_connections", _OVERLAY / "model_connections.py"
    )
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


connections = _load()


def test_a_connection_attempt_takes_at_most_the_bound(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(connections.CONNECT_TIMEOUT_VARIABLE, "5")
    # LiteLLM passes the request timeout as the connect timeout of a model call.
    assert connections.bounded_connect(600.0) == 5
    assert connections.bounded_connect(None) == 5
    # A call whose own limit is shorter keeps it.
    assert connections.bounded_connect(2.0) == 2


@pytest.mark.parametrize("value", [None, "", "zero", "0", "-1", "nan", "inf"])
def test_the_proxy_refuses_a_missing_or_invalid_bound(
    monkeypatch: pytest.MonkeyPatch, value: str | None
) -> None:
    if value is None:
        monkeypatch.delenv(connections.CONNECT_TIMEOUT_VARIABLE, raising=False)
    else:
        monkeypatch.setenv(connections.CONNECT_TIMEOUT_VARIABLE, value)
    with pytest.raises(RuntimeError, match="must be a positive number"):
        connections.connect_timeout()
    with pytest.raises(RuntimeError, match="must be a positive number"):
        connections.bounded_connect(600.0)
