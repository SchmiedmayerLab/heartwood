# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""Keep the public TLS certificate in a dedicated Secret Manager secret."""

from __future__ import annotations

import base64
import json
import re
from collections.abc import Callable
from datetime import datetime
from typing import Any

from gke_tls_material import validity

_SECRET = "heartwood-public-tls"
_VERSION = r"[1-9][0-9]{0,18}"
_VERSION_NAME = rf"projects/[^/]+/secrets/{_SECRET}/versions/({_VERSION})"
_RECONCILE = "Reconcile the TLS versions and current alias manually before retrying."


class Store:
    """Read and advance the current alias of the project's public TLS secret."""

    def __init__(
        self,
        project: str,
        domain: str,
        api: Callable[[str, str, dict[str, Any] | None], Any],
    ) -> None:
        """Use the operator's or the cluster job's authenticated REST caller."""
        self._url = f"https://secretmanager.googleapis.com/v1/projects/{project}/secrets/{_SECRET}"
        self._domain = domain
        self._api = api

    def _request(
        self, method: str, suffix: str = "", body: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        # Discard the caller's exception context, which can contain the response body.
        try:
            response = self._api(method, self._url + suffix, body)
        except Exception:
            response = None
        if not isinstance(response, dict) or "error" in response:
            raise RuntimeError(f"Secret Manager {method} failed for {_SECRET}.")
        return response

    def _metadata(self) -> tuple[str, dict[str, str]]:
        secret = self._request("GET")
        etag = secret.get("etag")
        aliases = secret.get("versionAliases", {})
        if not isinstance(etag, str) or not etag.strip() or not isinstance(aliases, dict):
            raise RuntimeError("Invalid TLS secret metadata.")
        if any(not re.fullmatch(_VERSION, str(value)) for value in aliases.values()):
            raise RuntimeError("Invalid TLS secret version alias.")
        return etag, aliases.copy()

    def _validate(self, data: object, *, stored: bool) -> tuple[dict[str, str], datetime, datetime]:
        try:
            if not isinstance(data, dict) or data.keys() != {"tls.crt", "tls.key"}:
                raise ValueError
            pair = data.copy()
            if not all(isinstance(value, str) for value in pair.values()):
                raise ValueError
            issued, expires = validity(pair, self._domain, stored=stored)
            return pair, issued, expires
        except ValueError:
            pass
        source = "stored" if stored else "live"
        raise RuntimeError(f"Invalid {source} TLS certificate or key.")

    def _check_successor(self, aliases: dict[str, str]) -> None:
        # Numbered access is strongly consistent after an add, even before the
        # version list or alias reflects it. Only the operator preserves HTTP status.
        successor = int(aliases.get("current", "0")) + 1
        try:
            self._api("GET", f"{self._url}/versions/{successor}:access", None)
        except Exception as error:
            if getattr(error, "status", None) == 404:
                return
        else:
            raise RuntimeError(_RECONCILE)
        raise RuntimeError(f"Secret Manager GET failed for {_SECRET}.")

    def _check_listing(self, aliases: dict[str, str]) -> None:
        # The renewal Job cannot distinguish a missing version from an API failure.
        # Require the newest listed version and the alias to agree before writing.
        page = self._request("GET", "/versions?pageSize=1")
        versions = page.get("versions", [])
        if "current" not in aliases:
            if versions != [] or page.get("nextPageToken") or page.get("totalSize"):
                raise RuntimeError(_RECONCILE)
            return
        match versions:
            case [{"name": str(name), "state": "ENABLED"}]:
                version = re.fullmatch(_VERSION_NAME, name)
                if version and version[1] == str(aliases["current"]):
                    return
        raise RuntimeError(_RECONCILE)

    def _baseline(
        self, aliases: dict[str, str]
    ) -> tuple[dict[str, str], datetime, datetime] | None:
        if "current" not in aliases:
            return None

        version = self._request("GET", f"/versions/{aliases['current']}:access")
        try:
            data = json.loads(base64.b64decode(version["payload"]["data"], validate=True))
        except Exception:
            data = None
        return self._validate(data, stored=True)

    def load(self) -> dict[str, str] | None:
        """Return the validated stored pair, possibly expired, or None for an empty secret."""
        _, aliases = self._metadata()
        baseline = self._baseline(aliases)
        self._check_successor(aliases)
        return baseline[0] if baseline else None

    def confirm(self, data: dict[str, str] | None) -> None:
        """After operator approval, confirm the baseline before bootstrap or teardown."""
        etag, aliases = self._metadata()
        baseline = self._baseline(aliases)
        if (baseline[0] if baseline else None) != data:
            raise RuntimeError("The stored TLS material changed. Check the current alias.")
        self._check_successor(aliases)
        # Reads can return stale aliases. Require the service to accept the same etag.
        self._patch_aliases(etag, aliases)
        # A concurrent add can leave the secret etag unchanged.
        self._check_successor(aliases)

    def save(self, data: dict[str, str]) -> None:
        """Publish a validated first certificate or a strictly newer renewal."""
        data, issued, expires = self._validate(data, stored=False)
        etag, aliases = self._metadata()
        baseline = self._baseline(aliases)
        self._check_listing(aliases)
        if baseline:
            previous, previous_issued, previous_expiry = baseline
            if data == previous:
                return
            if issued <= previous_issued:
                raise RuntimeError("The live TLS certificate is not newer than the stored one.")
            if expires < previous_expiry:
                raise RuntimeError("The live TLS certificate expires before the stored one.")

        encoded = base64.b64encode(json.dumps(data).encode()).decode("ascii")
        added = self._request("POST", ":addVersion", {"payload": {"data": encoded}})
        match = re.fullmatch(_VERSION_NAME, str(added.get("name")))
        if not match or int(match[1]) <= int(aliases.get("current", "0")):
            raise RuntimeError("Invalid TLS version returned by Secret Manager.")
        version = match[1]
        if self._metadata() != (etag, aliases):
            raise RuntimeError("TLS secret metadata changed during save. Check the current alias.")
        # A stale list or concurrent add must never let us skip a version.
        if int(version) != int(aliases.get("current", "0")) + 1:
            raise RuntimeError(_RECONCILE)
        aliases["current"] = version
        self._patch_aliases(etag, aliases)

    def _patch_aliases(self, etag: str, aliases: dict[str, str]) -> None:
        updated = self._request(
            "PATCH", "?updateMask=version_aliases", {"versionAliases": aliases, "etag": etag}
        )
        # Secret Manager can omit an empty alias map from the returned secret.
        if not updated.get("etag") or updated.get("versionAliases", {}) != aliases:
            raise RuntimeError("Secret Manager did not confirm the TLS version aliases.")
