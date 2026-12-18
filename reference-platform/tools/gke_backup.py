# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""Backup plans, backups, restore plans and restores of Backup for GKE.

``gke_deployment.py`` calls the REST API v1 of Backup for GKE through this module, with
the access token of the account that gcloud uses. The OpenTofu configuration holds the
backup plan of a deployment; backups that are taken on request, restore plans and restores
exist only through these calls. A restore plan that holds restores is deleted with its
restores, which the API does only on request.

A restore brings back the objects that ``platform_backup`` selects, as the filter of the
restore. The restore plan merges into the namespaces and skips what exists, the only kind
of restore that takes a filter, and restores no cluster-scoped object.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from datetime import datetime
from typing import Any

from gke_project import BACKUP_API, REGION, Api, SetupError, _list_all, timestamp
from platform_backup import EXCLUDED, INCLUDED, STATE_NAMESPACES, Selector

# The checks, 10 seconds apart, for the end of an operation, a backup or a restore.
OPERATION_ATTEMPTS = 90
COMPLETION_ATTEMPTS = 360
_GKE_VERSION = re.compile(r"v?(\d+)\.(\d+)\.(\d+)-gke\.(\d+)")
_BACKUP_ID = re.compile(r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?")
# GKE restores a backup into a cluster of the backup's minor version or of up to this
# many minor versions above it. The patch and build count only for the API, which refuses
# a version that it does not support.
NEWER_MINOR_VERSIONS = 3


def gke_version(text: object) -> tuple[int, int, int, int] | None:
    """Return a GKE version such as 1.36.4-gke.1469000 as numbers, or None for another text."""
    found = _GKE_VERSION.fullmatch(str(text or ""))
    if found is None:
        return None
    major, minor, patch, build = (int(part) for part in found.groups())
    return major, minor, patch, build


def _selector(selector: Selector) -> dict[str, Any]:
    # Every selected kind is of the core API group, which the API names by leaving the
    # group out.
    found: dict[str, Any] = {
        "groupKind": {"resourceKind": selector.kind},
        "namespace": selector.namespace,
    }
    if selector.name:
        found["name"] = selector.name
    if selector.labels:
        found["labels"] = dict(selector.labels)
    return found


def restore_filter() -> dict[str, Any]:
    """Return the filter of a restore: what a restore of the platform brings back."""
    return {
        "inclusionFilters": [_selector(selector) for selector in INCLUDED],
        "exclusionFilters": [_selector(selector) for selector in EXCLUDED],
    }


def unusable(backup: dict[str, Any]) -> list[str]:
    """Return why a backup cannot restore the platform; empty when it can."""
    reasons = []
    if backup.get("state") != "SUCCEEDED":
        reason = f": {backup['stateReason']}" if backup.get("stateReason") else ""
        reasons.append(f"its state is {backup.get('state', 'unknown')}{reason}")
    if not backup.get("containsSecrets"):
        reasons.append("it holds no Secrets")
    if not backup.get("containsVolumeData"):
        reasons.append("it holds no volume data")
    namespaces = set((backup.get("selectedNamespaces") or {}).get("namespaces") or [])
    if not backup.get("allNamespaces") and not set(STATE_NAMESPACES) <= namespaces:
        reasons.append(f"it does not cover the namespaces {' and '.join(STATE_NAMESPACES)}")
    if gke_version((backup.get("clusterMetadata") or {}).get("gkeVersion")) is None:
        reasons.append("it names no GKE version of its cluster")
    return reasons


def _accepts(source: tuple[int, ...], target: tuple[int, ...]) -> bool:
    """Return whether a cluster of the target version can take a backup of the source."""
    return source[:2] <= target[:2] <= (source[0], source[1] + NEWER_MINOR_VERSIONS)


def _backup_version(backup: dict[str, Any]) -> tuple[int, int, int, int] | None:
    return gke_version((backup.get("clusterMetadata") or {}).get("gkeVersion"))


def version_refusal(backup: dict[str, Any], cluster_version: object) -> str | None:
    """Return why a cluster's version cannot take a backup, or None when it can."""
    source = _backup_version(backup)
    target = gke_version(cluster_version)
    if source is None or target is None:
        return f"the versions {cluster_version} of the cluster and of the backup are not comparable"
    if not _accepts(source, target):
        return (
            f"the cluster runs {cluster_version}, and a backup of a cluster at "
            f"{backup['clusterMetadata']['gkeVersion']} is restored into that minor version or "
            f"one of up to {NEWER_MINOR_VERSIONS} minor versions above it"
        )
    return None


def cluster_minor(backup: dict[str, Any], offered: Iterable[object]) -> str | None:
    """Return the lowest offered minor version, such as 1.36, that can take a backup.

    That is the minor version of the backup's cluster when it is offered. None means that
    no offered version can take the backup.
    """
    source = _backup_version(backup)
    found = {version[:2] for version in map(gke_version, offered) if version is not None}
    minors = sorted(minor for minor in found if source is not None and _accepts(source, minor))
    return f"{minors[0][0]}.{minors[0][1]}" if minors else None


class BackupService:
    """The calls of Backup for GKE for one project, in the region of its clusters."""

    def __init__(self, project: str, api: Api, sleep: Callable[[float], None]) -> None:
        """Call the API of a project through a REST caller, pausing between checks."""
        self.project = project
        self.api = api
        self.sleep = sleep
        self.location = f"projects/{project}/locations/{REGION}"

    def plan_name(self, cluster: str) -> str:
        """Return the full name of the backup plan of a deployment, named after its cluster."""
        return f"{self.location}/backupPlans/{cluster}"

    def restore_plan_name(self, cluster: str) -> str:
        """Return the full name of the restore plan of a deployment."""
        return f"{self.location}/restorePlans/{cluster}"

    def backup_name(self, cluster: str, backup: str) -> str:
        """Return the full name of a backup, given as its name under the plan or in full.

        A backup of another plan is refused, because a deployment restores from its own.
        """
        prefix = f"{self.plan_name(cluster)}/backups/"
        name = backup if "/" in backup else prefix + backup
        if not name.startswith(prefix) or not _BACKUP_ID.fullmatch(name.removeprefix(prefix)):
            raise SetupError(
                f"{backup} is not a backup of the deployment's plan {self.plan_name(cluster)}"
            )
        return name

    # Reads. Listings stand in for lookups, so an object that does not exist is no error.

    def _named(self, collection: str, key: str, name: str) -> dict[str, Any] | None:
        for item in _list_all(self.api, f"{BACKUP_API}/{self.location}/{collection}", key):
            if item.get("name") == name:
                return item
        return None

    def plan(self, name: str) -> dict[str, Any] | None:
        """Return a backup plan with its ``backups``, or None when it does not exist."""
        plan = self._named("backupPlans", "backupPlans", name)
        if plan is not None:
            plan["backups"] = _list_all(self.api, f"{BACKUP_API}/{name}/backups", "backups")
        return plan

    def backup(self, plan: str, name: str) -> dict[str, Any]:
        """Return a backup of a plan; one that does not exist fails."""
        for backup in _list_all(self.api, f"{BACKUP_API}/{plan}/backups", "backups"):
            if backup.get("name") == name:
                return backup
        raise SetupError(f"The plan {plan} holds no backup {name.rsplit('/', 1)[-1]}")

    def volume_claims(self, backup: str) -> set[tuple[str, str]]:
        """Return the namespace and name of each claim whose volume a backup holds."""
        volumes = _list_all(self.api, f"{BACKUP_API}/{backup}/volumeBackups", "volumeBackups")
        return {
            (str(volume["sourcePvc"]["namespace"]), str(volume["sourcePvc"]["name"]))
            for volume in volumes
            if volume.get("state") == "SUCCEEDED" and volume.get("sourcePvc")
        }

    def restore_plan(self, name: str) -> dict[str, Any] | None:
        """Return a restore plan with its ``restores``, or None when it does not exist."""
        plan = self._named("restorePlans", "restorePlans", name)
        if plan is not None:
            plan["restores"] = _list_all(self.api, f"{BACKUP_API}/{name}/restores", "restores")
        return plan

    # Changes. Each waits for its operation, which fails the call when it reports an error.

    def _wait(self, operation: dict[str, Any], what: str) -> None:
        for attempt in range(OPERATION_ATTEMPTS):
            if operation.get("done"):
                if operation.get("error"):
                    error = operation["error"]
                    raise SetupError(f"{what} failed: {error.get('message', error)}")
                return
            if attempt:
                self.sleep(10)
            operation = self.api("GET", f"{BACKUP_API}/{operation['name']}", None) or {}
        raise SetupError(f"{what} did not finish; its operation is {operation.get('name')}")

    def _finished(self, name: str, what: str, read: Callable[[], dict[str, Any]]) -> dict[str, Any]:
        """Wait until a backup or restore succeeded or failed and return it."""
        found: dict[str, Any] = {}
        for attempt in range(COMPLETION_ATTEMPTS):
            if attempt:
                self.sleep(10)
            found = read()
            if found.get("state") in ("SUCCEEDED", "FAILED"):
                return found
        raise SetupError(f"{what} {name} did not complete; its state is {found.get('state')}")

    def _completed(
        self, name: str, what: str, read: Callable[[], dict[str, Any]]
    ) -> dict[str, Any]:
        """Wait until a backup or restore succeeded; a failed one fails the call."""
        found = self._finished(name, what, read)
        if found.get("state") == "FAILED":
            raise SetupError(f"{what} {name} failed: {found.get('stateReason', 'no reason')}")
        return found

    def set_paused(self, plan: dict[str, Any], paused: bool) -> bool:
        """Pause or continue the schedule of a backup plan and return whether it changed."""
        schedule = plan.get("backupSchedule") or {}
        if plan.get("deactivated") or bool(schedule.get("paused")) == paused:
            return False
        self._wait(
            self.api(
                "PATCH",
                f"{BACKUP_API}/{plan['name']}?updateMask=backupSchedule.paused",
                {"backupSchedule": {"paused": paused}},
            ),
            f"The change of the schedule of {plan['name']}",
        )
        return True

    def create_backup(self, plan: str, identifier: str) -> dict[str, Any]:
        """Take a backup under a plan now, wait until it completed and return it."""
        name = f"{plan}/backups/{identifier}"
        self._wait(
            self.api("POST", f"{BACKUP_API}/{plan}/backups?backupId={identifier}", {}),
            f"The creation of the backup {identifier}",
        )
        return self._completed(name, "The backup", lambda: self.backup(plan, name))

    def delete_backup(self, name: str) -> None:
        """Delete a backup with its volume backups."""
        self._wait(
            self.api("DELETE", f"{BACKUP_API}/{name}?force=true", None),
            f"The deletion of the backup {name}",
        )

    def delete_plan(self, plan: dict[str, Any], now: datetime, delete_backups: bool) -> None:
        """Delete a backup plan, and its backups with delete_backups.

        A backup under a delete lock fails the call before anything changes. The plan's
        schedule is paused first, so it starts no backup meanwhile. A pause can be undone,
        so a deletion that stops leaves a plan that a deployment continues. Without
        delete_backups, a backup that the plan holds by then stops the deletion.
        """
        locked = [
            f"{backup['name'].rsplit('/', 1)[-1]} until {backup['deleteLockExpireTime']}"
            for backup in plan.get("backups") or []
            if (timestamp(backup.get("deleteLockExpireTime")) or now) > now
        ]
        if locked:
            raise SetupError(
                f"These backups of {plan['name']} are under a delete lock and cannot be "
                f"deleted: {', '.join(locked)}. Remove with --keep-backups."
            )
        name = plan["name"]
        self.set_paused(plan, True)
        # A backup that the schedule started just before is listed once it exists.
        for _ in range(3):
            backups = _list_all(self.api, f"{BACKUP_API}/{name}/backups", "backups")
            if not backups:
                break
            if not delete_backups:
                names = ", ".join(str(backup["name"]).rsplit("/", 1)[-1] for backup in backups)
                raise SetupError(
                    f"The backup plan {name} holds backups that its schedule took meanwhile: "
                    f"{names}. Its schedule is paused, and the backups, the plan and the "
                    "cluster are kept. Remove with --keep-backups or --delete-backups."
                )
            for backup in backups:
                self.delete_backup(str(backup["name"]))
        self._wait(
            self.api("DELETE", f"{BACKUP_API}/{name}", None), f"The deletion of the plan {name}"
        )

    def create_restore_plan(self, name: str, backup_plan: str, cluster: str) -> None:
        """Create the restore plan of a deployment for its backup plan and its new cluster."""
        identifier = name.rsplit("/", 1)[-1]
        self._wait(
            self.api(
                "POST",
                f"{BACKUP_API}/{self.location}/restorePlans?restorePlanId={identifier}",
                {
                    "backupPlan": backup_plan,
                    "cluster": cluster,
                    "restoreConfig": {
                        "volumeDataRestorePolicy": "RESTORE_VOLUME_DATA_FROM_BACKUP",
                        "namespacedResourceRestoreMode": "MERGE_SKIP_ON_CONFLICT",
                        "selectedNamespaces": {"namespaces": list(STATE_NAMESPACES)},
                        "clusterResourceRestoreScope": {"noGroupKinds": True},
                    },
                },
            ),
            f"The creation of the restore plan {name}",
        )

    def create_restore(self, plan: str, identifier: str, backup: str) -> dict[str, Any]:
        """Restore the selected objects of a backup and wait until the restore completed."""
        name = f"{plan}/restores/{identifier}"
        self._wait(
            self.api(
                "POST",
                f"{BACKUP_API}/{plan}/restores?restoreId={identifier}",
                {"backup": backup, "filter": restore_filter()},
            ),
            f"The creation of the restore {identifier}",
        )
        return self._completed(name, "The restore", self._restore_reader(plan, name))

    def finished_restore(self, plan: str, name: str) -> dict[str, Any]:
        """Wait until a restore of a plan succeeded or failed and return it."""
        return self._finished(name, "The restore", self._restore_reader(plan, name))

    def _restore_reader(self, plan: str, name: str) -> Callable[[], dict[str, Any]]:
        def read() -> dict[str, Any]:
            restores = _list_all(self.api, f"{BACKUP_API}/{plan}/restores", "restores")
            return next((item for item in restores if item.get("name") == name), {})

        return read

    def delete_restore_plan(self, name: str) -> None:
        """Delete a restore plan with its restores, which are records and hold no data."""
        self._wait(
            self.api("DELETE", f"{BACKUP_API}/{name}?force=true", None),
            f"The deletion of the restore plan {name}",
        )
