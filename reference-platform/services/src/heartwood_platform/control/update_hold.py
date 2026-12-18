# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""The update hold, with which a command announces a change of the platform.

A rollout, a backup, and a deployment, a resumption or a removal of a cluster with an
installed release create the ConfigMap ``heartwood-update-hold`` in the control service's
namespace before they change the platform, and delete it afterwards. Its ``expires_at``
bounds the hold, so a command that stopped without deleting it holds nothing back for
longer. While the hold is in force, the control service launches no session. Once the
hold's ``drain`` is on, which a deployment or a rollout switches on right before it
changes the release, the service also stops each gateway that answers a drain for an
update, with the session's volume kept.

A ConfigMap whose ``expires_at`` cannot be read is in force until it is deleted, and a
``drain`` other than ``false`` counts as on. A hold that cannot be read from the
Kubernetes API fails the launch or the sweep that asked.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from heartwood_platform.common.kubernetes import Kubernetes

_LOGGER = logging.getLogger(__name__)

NAME = "heartwood-update-hold"


class UpdateHold:
    """Reads whether a command holds the platform with the update hold."""

    def __init__(
        self,
        kubernetes: Kubernetes,
        namespace: str,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        """Read the hold of the control service's ``namespace``."""
        self._kubernetes = kubernetes
        self._namespace = namespace
        self._clock = clock

    def held(self) -> bool:
        """Return whether the hold exists and has not expired."""
        return self._in_force() is not None

    def draining(self) -> bool:
        """Return whether the hold is in force and its drain is on."""
        hold = self._in_force()
        return hold is not None and (hold.get("data") or {}).get("drain") != "false"

    def _in_force(self) -> dict[str, Any] | None:
        """Return the hold when it exists and has not expired."""
        hold: dict[str, Any] | None = self._kubernetes.get("ConfigMap", NAME, self._namespace)
        if hold is None:
            return None
        try:
            expires = datetime.fromisoformat(hold["data"]["expires_at"])
            return hold if self._clock() < expires else None
        except (KeyError, TypeError, ValueError):
            # A time without an offset cannot be compared and counts as unreadable.
            _LOGGER.warning("the update hold names no expiry and stays in force until deleted")
            return hold
