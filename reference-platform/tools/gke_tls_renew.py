# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""Save the mounted public TLS pair using the pod's GKE workload identity."""

from __future__ import annotations

import base64
import json
import sys
from contextlib import closing
from functools import partial
from http.client import HTTPConnection, HTTPSConnection
from pathlib import Path
from typing import Any

from gke_tls_store import Store

_TLS = Path("/etc/heartwood-public-tls")
_HOST = "secretmanager.googleapis.com"
_PERMISSIONS = [
    "secretmanager.secrets.get",
    "secretmanager.secrets.update",
    "secretmanager.versions.access",
    "secretmanager.versions.add",
    "secretmanager.versions.list",
]
_TOKEN_PATH = "/computeMetadata/v1/instance/service-accounts/default/token"


def _request(
    connection: HTTPConnection,
    method: str,
    path: str,
    headers: dict[str, str],
    body: dict[str, Any] | None = None,
) -> dict[str, Any]:
    # Direct connections ignore proxy settings and never follow redirects.
    with closing(connection):
        data = json.dumps(body).encode() if body is not None else None
        connection.request(method, path, body=data, headers=headers)
        with connection.getresponse() as response:
            if response.status != 200:
                raise RuntimeError
            result = json.load(response)
            if not isinstance(result, dict) or "error" in result:
                raise RuntimeError
            return result


def _token() -> str:
    result = _request(
        HTTPConnection("metadata.google.internal", timeout=10),
        "GET",
        _TOKEN_PATH,
        {"Metadata-Flavor": "Google"},
    )
    token = result.get("access_token")
    if not isinstance(token, str) or not token or not token.isprintable() or " " in token:
        raise RuntimeError
    return token


def _api(token: str, method: str, url: str, body: dict[str, Any] | None) -> dict[str, Any]:
    origin = f"https://{_HOST}"
    if not url.startswith(f"{origin}/v1/projects/") or method not in {"GET", "POST", "PATCH"}:
        raise ValueError("Unexpected Secret Manager request")
    return _request(
        HTTPSConnection(_HOST, timeout=20),
        method,
        url.removeprefix(origin),
        {"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        body,
    )


def main() -> int:
    """Save a renewal or fail the Job without exposing credentials or response bodies."""
    try:
        project, domain = sys.argv[1:]
        pair = {
            name: base64.b64encode((_TLS / name).read_bytes()).decode("ascii")
            for name in ("tls.crt", "tls.key")
        }
        api = partial(_api, _token())
        # Even a no-op check must detect lost permission to publish the next renewal.
        url = f"https://{_HOST}/v1/projects/{project}/secrets/heartwood-public-tls"
        result = api("POST", url + ":testIamPermissions", {"permissions": _PERMISSIONS})
        if set(result.get("permissions", [])) != set(_PERMISSIONS):
            raise RuntimeError
        Store(project, domain, api).save(pair)
    except Exception:
        print("Could not save the public TLS certificate.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
