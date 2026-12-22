# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""Local checks of the restore harness with the Gateway hosts of a public installation."""

from __future__ import annotations

import json
from subprocess import CompletedProcess
from typing import TypedDict
from unittest.mock import Mock
from urllib.parse import urlencode

import console
import pytest
from browser import DOMAIN, Browser, Server
from kube import Cluster
from test_console_sign_in import _served
from test_restore import _GatewayHosts
from test_restore import gateway_hosts as installed_gateway_hosts

_CONSOLE_HOST = "console.example.test"
_SESSION_DOMAIN = "sessions.example.test"


gateway_hosts = installed_gateway_hosts


class _ConsoleOptions(TypedDict, total=False):
    base: str


@pytest.fixture(scope="module")
def cluster() -> Cluster:
    fake = Mock(spec=Cluster)
    listeners = [
        {"name": "keycloak", "protocol": "HTTPS", "port": 443, "hostname": "id.example.test"},
        {"name": "console", "protocol": "HTTPS", "port": 443, "hostname": _CONSOLE_HOST},
        {"name": "https", "protocol": "HTTPS", "port": 443, "hostname": f"*.{_SESSION_DOMAIN}"},
    ]
    fake.kubectl.return_value = CompletedProcess(
        args=[], returncode=0, stdout=json.dumps({"spec": {"listeners": listeners}}), stderr=""
    )
    return fake


def test_restore_uses_the_installed_gateway_hosts(gateway_hosts: _GatewayHosts) -> None:
    assert gateway_hosts == (_SESSION_DOMAIN, f"https://{_CONSOLE_HOST}")


@pytest.mark.parametrize("domain", [None, _SESSION_DOMAIN])
def test_server_launch_checks_the_exact_https_origin(
    domain: str | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    browser = Mock(spec=Browser)
    server = (
        Server(browser, "demo")
        if domain is None
        else Server(browser, "demo", session_domain=domain)
    )
    origin = f"https://session.{domain or DOMAIN}"
    launch = Mock(return_value=(200, {"session": "session", "origin": origin}))
    monkeypatch.setattr(server, "launch", launch)
    monkeypatch.setattr(server, "wait_served", Mock())
    server.start()
    browser.launch.assert_called_once_with(origin)

    for invalid in (
        origin.replace("https:", "http:"),
        f"{origin}:443",
        f"{origin}/",
        f"{origin}.other.test",
    ):
        launch.return_value = (200, {"session": "session", "origin": invalid})
        with pytest.raises(AssertionError):
            server.start()
    browser.launch.assert_called_once_with(origin)


@pytest.mark.parametrize("origin", [None, f"https://{_CONSOLE_HOST}"])
def test_console_sign_in_uses_one_origin(
    origin: str | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    base = origin or console.CONSOLE
    callback = f"{base}/oauth/callback"
    location = f"https://id.example.test/auth?{urlencode({'redirect_uri': callback})}"
    browser = Mock(spec=Browser)
    browser.keycloak.return_value = f"{callback}?code=fixture"
    fetch = Mock(
        side_effect=[
            (200, {}, ""),
            (302, {"location": [location]}, ""),
            (302, {"location": ["/"]}, ""),
            (200, {}, '{"name":"researcher"}'),
        ]
    )
    monkeypatch.setattr(console, "fetch", fetch)
    options: _ConsoleOptions = {"base": origin} if origin else {}
    _served(browser, **options)
    console.sign_in(browser, **options)
    assert console.session(browser, **options) == (200, {"name": "researcher"})
    assert [call.args[1] for call in fetch.call_args_list] == [
        f"{base}/healthz",
        f"{base}/oauth/sign-in",
        f"{callback}?code=fixture",
        f"{base}/api/session",
    ]
