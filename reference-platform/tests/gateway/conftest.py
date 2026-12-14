# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""Setup of the tests that run a Heartwood gateway against the reference platform's services.

They run in the application workspace, which has the gateway, and import the reference
platform's services and their test helpers from the source tree, so neither lock holds
the other's packages: uv run pytest --no-cov reference-platform/tests/gateway
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[3]
for _path in (
    _ROOT / "reference-platform" / "services" / "tests",
    _ROOT / "reference-platform" / "services" / "src",
    _ROOT,
):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))


@pytest.fixture(autouse=True)
def _loopback_without_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
