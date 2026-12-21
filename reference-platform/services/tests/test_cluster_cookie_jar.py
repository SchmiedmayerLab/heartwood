# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""The cookie jar rewrite that ends a Keycloak session in the identity provider's cluster test."""

from __future__ import annotations

import subprocess
from pathlib import Path

from test_identity_provider import _DROP_COOKIES_OF_THE_PLATFORM_REALM

_HOST = "keycloak.heartwood-platform.svc.cluster.local"
_HEADER = "# Netscape HTTP Cookie File\n# https://curl.se/docs/http-cookies.html\n\n"
_PLATFORM = "/realms/heartwood/"
_INSTITUTION = "/realms/synthetic-institution/"


def _cookie(path: str, name: str, *, http_only: bool = False, value: str = "value") -> str:
    host = f"#HttpOnly_{_HOST}" if http_only else _HOST
    return "\t".join((host, "FALSE", path, "TRUE", "0", name, value)) + "\n"


def _drop(jar: Path) -> subprocess.CompletedProcess[str]:
    command = ["sh", "-c", _DROP_COOKIES_OF_THE_PLATFORM_REALM, "sh", str(jar)]
    return subprocess.run(command, capture_output=True, text=True, check=False)


def test_the_jar_keeps_every_cookie_but_the_platform_realms(tmp_path: Path) -> None:
    kept = [
        _cookie(_INSTITUTION, "AUTH_SESSION_ID", http_only=True),
        _cookie(_INSTITUTION, "KEYCLOAK_IDENTITY", http_only=True),
        _cookie(_INSTITUTION, "KEYCLOAK_SESSION"),
        _cookie("/realms/heartwood-other/", "KEYCLOAK_SESSION"),
    ]
    dropped = [
        _cookie(_PLATFORM, "KEYCLOAK_SESSION", value=""),
        _cookie(_PLATFORM, "KEYCLOAK_IDENTITY", http_only=True),
        _cookie(_PLATFORM, "AUTH_SESSION_ID", http_only=True),
        _cookie(f"{_PLATFORM}protocol/openid-connect/auth", "KC_RESTART"),
    ]
    jar = tmp_path / "jar"
    jar.write_text(_HEADER + dropped[0] + kept[0] + "".join(dropped[1:] + kept[1:]))
    assert _drop(jar).returncode == 0
    assert jar.read_text() == _HEADER + "".join(kept)
    assert not list(tmp_path.glob("jar.*"))


def test_a_jar_without_the_institutions_session_is_refused(tmp_path: Path) -> None:
    jar = tmp_path / "jar"
    kept = _cookie(_INSTITUTION, "AUTH_SESSION_ID", http_only=True)
    jar.write_text(_HEADER + _cookie(_PLATFORM, "KEYCLOAK_IDENTITY", http_only=True) + kept)
    result = _drop(jar)
    assert result.returncode == 1
    assert "realm synthetic-institution" in result.stderr
    assert jar.read_text() == _HEADER + kept


def test_a_jar_without_the_platform_realms_session_is_refused(tmp_path: Path) -> None:
    jar = tmp_path / "jar"
    jar.write_text(_HEADER + _cookie(_INSTITUTION, "KEYCLOAK_IDENTITY", http_only=True))
    result = _drop(jar)
    assert result.returncode == 1
    assert "realm heartwood" in result.stderr
