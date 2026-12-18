# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""The record with which a restore states that the backup's cluster no longer exists.

A restore into a new cluster, with ``gke_deployment.py deploy --restore`` or the test tool
``volume_copy.py restore``, creates the ConfigMap ``heartwood-restore`` in the control
service's namespace before the chart is installed. It names the backup and the time it
completed. A restore does not bring the ConfigMap back, so each cluster has the record of
the restore that created it, or none.

The control service passes the record to every gateway it launches, in the deployment
manifest. A gateway whose session journal ends with a worker attempt that ran on other
infrastructure and was prepared until that time records the attempt's revocation with
the record, because its cluster is gone. Only the operator's restore writes the record:
the control service may only read it, and no session or project content reaches it.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from heartwood_platform.common.kubernetes import Kubernetes

_LOGGER = logging.getLogger(__name__)

NAME = "heartwood-restore"
# The names of backups that a gateway's manifest accepts.
_BACKUP = re.compile(r"[A-Za-z0-9][A-Za-z0-9_./:-]{0,1023}")


@dataclass(frozen=True)
class Restore:
    """The restored backup and the time it completed."""

    backup: str
    backup_completed_at: datetime


class RestoreRecord:
    """Reads the restore record of the control service's namespace."""

    def __init__(self, kubernetes: Kubernetes, namespace: str) -> None:
        """Read the record of ``namespace``."""
        self._kubernetes = kubernetes
        self._namespace = namespace

    def read(self) -> Restore | None:
        """Return the restore that created the cluster, or None without a record.

        A record that cannot be read states nothing, so gateways keep attempts of other
        infrastructure unrevoked. A record that the Kubernetes API cannot return fails the
        launch that asked.
        """
        record: dict[str, Any] | None = self._kubernetes.get("ConfigMap", NAME, self._namespace)
        if record is None:
            return None
        try:
            data = record["data"]
            completed = datetime.fromisoformat(data["backup_completed_at"])
            backup = str(data["backup"])
        except (KeyError, TypeError, ValueError):
            _LOGGER.warning("the restore record cannot be read and states no restore")
            return None
        if completed.tzinfo is None or not _BACKUP.fullmatch(backup):
            _LOGGER.warning("the restore record cannot be read and states no restore")
            return None
        return Restore(backup, completed)
