# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""Keycloak addresses, redirects and pages in the cluster tests, with and without keycloak.url."""

from __future__ import annotations

import identity
import pytest
from identity import _IDENTIFIERS, KEYCLOAK, in_cluster, keycloak_message
from kube import Cluster

_PUBLIC = "https://id.dev.example.org"
_ACTION = "/realms/heartwood/login-actions/authenticate?session_code=a&execution=b"


def test_a_url_at_a_public_issuer_is_sent_to_keycloaks_service(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(_IDENTIFIERS, "issuer", f"{_PUBLIC}/realms/heartwood")
    assert in_cluster(f"{_PUBLIC}{_ACTION}") == f"{KEYCLOAK}{_ACTION}"
    # The console's redirect URI and other hosts stay as they are.
    callback = "https://dev.example.org/oauth/callback?code=c"
    assert in_cluster(callback) == callback
    assert (
        in_cluster(f"http://id.dev.example.org{_ACTION}") == f"http://id.dev.example.org{_ACTION}"
    )


def test_a_url_at_the_in_cluster_issuer_is_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(_IDENTIFIERS, "issuer", f"{KEYCLOAK}/realms/heartwood")
    assert in_cluster(f"{KEYCLOAK}{_ACTION}") == f"{KEYCLOAK}{_ACTION}"


def test_an_error_page_names_keycloaks_message() -> None:
    page = """<h1 class="pf-v5-c-title pf-m-3xl" id="kc-page-title">        We are sorry...
</h1>
        <div id="kc-error-message">
            <p class="instruction">Invalid parameter: redirect_uri</p>
        </div>"""
    assert keycloak_message(page) == "Invalid parameter: redirect_uri"


def test_a_login_page_names_its_feedback_or_else_its_heading() -> None:
    feedback = """<span class="pf-v5-c-helper-text__item-text pf-m-error kc-feedback-text">
                            Invalid username or password.
                        </span>"""
    assert keycloak_message(feedback) == "Invalid username or password."
    heading = '<h1 class="pf-v5-c-title" id="kc-page-title">Sign in to your account</h1>'
    assert keycloak_message(heading) == "Sign in to your account"


class _FakeCurl:
    """Answers curl calls in order with (page, redirect URL) and records the requests."""

    def __init__(self, answers: list[tuple[str, str]]) -> None:
        self.answers = answers
        self.requests: list[tuple[str, bool]] = []

    def __call__(self, _cluster: object, _pod: str, *arguments: str, text_input: str = "") -> str:
        self.requests.append((arguments[-1], bool(text_input)))
        page, location = self.answers.pop(0)
        return f"{page}\n{location}"


def _follow(
    monkeypatch: pytest.MonkeyPatch, answers: list[tuple[str, str]], url: str
) -> tuple[str, _FakeCurl]:
    fake = _FakeCurl(answers)
    monkeypatch.setattr(identity, "curl", fake)
    monkeypatch.setitem(_IDENTIFIERS, "issuer", f"{_PUBLIC}/realms/heartwood")
    page = identity._keycloak_page(
        Cluster("context"), "pod", "/scratch/jar", url, {"username": "researcher"}
    )
    return page, fake


def test_a_redirect_to_the_public_host_reaches_keycloaks_service(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    page, fake = _follow(
        monkeypatch,
        [("", f"{_PUBLIC}/realms/heartwood/device/status"), ("approved", "")],
        f"{_PUBLIC}{_ACTION}",
    )
    assert page == "approved"
    # The form goes with the first request alone.
    assert fake.requests == [
        (f"{KEYCLOAK}{_ACTION}", True),
        (f"{KEYCLOAK}/realms/heartwood/device/status", False),
    ]


def test_a_relative_redirect_resolves_against_keycloaks_service(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, fake = _follow(
        monkeypatch, [("", "/realms/heartwood/device/consent"), ("consent", "")], _PUBLIC + _ACTION
    )
    assert fake.requests[1] == (f"{KEYCLOAK}/realms/heartwood/device/consent", False)


def test_endless_redirects_end_after_a_bound(monkeypatch: pytest.MonkeyPatch) -> None:
    answers = [("", f"{_PUBLIC}/realms/heartwood/loop")] * (identity._KEYCLOAK_REQUESTS + 1)
    with pytest.raises(AssertionError, match="still redirected after 10 requests"):
        _follow(monkeypatch, answers, f"{_PUBLIC}{_ACTION}")
