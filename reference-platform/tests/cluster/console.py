# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""A browser at the platform console, which the Gateway serves on its own host.

The browser is the curl cookie jar of a ``browser.Browser`` in a probe pod. The CSRF token
reaches curl through a file that only the probe reads, like every other secret.
"""

from __future__ import annotations

import json
from typing import Any
from urllib.parse import parse_qs, urlsplit

from browser import Browser
from identity import curl, private_file

CONSOLE = "https://console.sessions.heartwood.test"


def fetch(
    browser: Browser,
    url: str,
    *,
    method: str = "GET",
    headers: tuple[str, ...] = (),
    body: str | None = None,
    max_time: int = 60,
) -> tuple[int, dict[str, list[str]], str]:
    """Send one request with the browser's cookies; return status, headers and body.

    Redirects are not followed. Header names are lowercase.
    """
    with private_file(browser.cluster, browser.pod, "\n".join(("Accept: */*", *headers))) as path:
        arguments = ["--cookie", browser.jar, "--cookie-jar", browser.jar, "--include"]
        arguments += ["--request", method, "--header", f"@{path}"]
        arguments += ["--write-out", "\n%{http_code}"]
        if body is not None:
            arguments += ["--data-binary", "@-"]
        output = curl(
            browser.cluster, browser.pod, *arguments, url, text_input=body or "", max_time=max_time
        )
    response, _, status = output.rpartition("\n")
    # kubectl's output arrives with universal newlines, so header lines end in "\n".
    head, _, text = response.replace("\r\n", "\n").partition("\n\n")
    found: dict[str, list[str]] = {}
    for line in head.split("\n")[1:]:
        name, _, value = line.partition(":")
        found.setdefault(name.strip().lower(), []).append(value.strip())
    return int(status), found, text


def sign_in(
    browser: Browser, *, fresh: bool = False, base: str = CONSOLE
) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
    """Sign in at the console through Keycloak; return the headers of the start and the callback.

    A browser with a live Keycloak session returns at once, unless ``fresh`` asks for the
    password again.
    """
    status, started, _ = fetch(browser, f"{base}/oauth/sign-in{'?fresh=1' if fresh else ''}")
    assert status == 302, status
    (location,) = started["location"]
    assert parse_qs(urlsplit(location).query)["redirect_uri"] == [f"{base}/oauth/callback"]
    callback = browser.keycloak(location)
    assert callback.startswith(f"{base}/oauth/callback?"), callback.partition("?")[0]
    status, finished, _ = fetch(browser, callback)
    assert status == 302, status
    assert finished["location"] == ["/"]
    return started, finished


def session(browser: Browser, *, base: str = CONSOLE) -> tuple[int, dict[str, Any]]:
    """Return the console's session answer; an answer that is no JSON object reads as empty.

    While the data plane or the console restarts, the answer can be an error page.
    """
    status, _, text = fetch(browser, f"{base}/api/session")
    try:
        answer = json.loads(text)
    except ValueError:
        return status, {}
    return status, answer if isinstance(answer, dict) else {}


def change(
    browser: Browser,
    path: str,
    body: dict[str, Any],
    *,
    csrf: str | None,
    origin: str | None = CONSOLE,
    content_type: str = "application/json",
) -> tuple[int, dict[str, Any]]:
    """Send a state-changing console request as the page does, with each protection given."""
    headers = [f"Content-Type: {content_type}"]
    if origin is not None:
        headers.append(f"Origin: {origin}")
    if csrf is not None:
        headers.append(f"X-Heartwood-CSRF: {csrf}")
    status, _, text = fetch(
        browser, f"{CONSOLE}{path}", method="POST", headers=tuple(headers), body=json.dumps(body)
    )
    answer = json.loads(text)
    assert isinstance(answer, dict)
    return status, answer


def review(browser: Browser, operation: dict[str, Any]) -> dict[str, Any]:
    """Build the confirmation for the operation control reviewed."""
    status, proposal = change(browser, "/api/operations/proposals", operation, csrf=csrf(browser))
    assert status == 200, (status, proposal)
    assert proposal["operation"] == operation
    assert proposal["effects"]
    return {"operation": operation, "proposal_sha256": proposal["proposal_sha256"]}


def submit_launch(
    browser: Browser, confirmation: dict[str, Any]
) -> tuple[int, dict[str, Any] | None]:
    """Submit a launch once. The caller follows the projection if it gets no launch result."""
    status, _, text = fetch(
        browser,
        f"{CONSOLE}/api/operations",
        method="POST",
        headers=(
            "Content-Type: application/json",
            f"Origin: {CONSOLE}",
            f"X-Heartwood-CSRF: {csrf(browser)}",
        ),
        body=json.dumps(confirmation),
        # Let the console's 60-second control timeout and the route's 90-second
        # deadline answer before curl gives up. The kubectl runner allows 300 seconds.
        max_time=120,
    )
    # Provisioning may continue after a gateway error, whose body can be plain text.
    if status in {502, 503, 504}:
        return status, None
    assert status == 200, (status, text[:300])
    answer = json.loads(text)
    assert isinstance(answer, dict)
    assert answer.get("proposal_sha256") == confirmation["proposal_sha256"]
    assert answer.get("outcome") == "applied"
    return status, answer


def csrf(browser: Browser) -> str:
    status, answer = session(browser)
    assert status == 200, answer
    token = answer["csrf_token"]
    assert isinstance(token, str)
    return token
