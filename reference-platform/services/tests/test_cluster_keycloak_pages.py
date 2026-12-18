# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""The cluster tests' handling of Keycloak's addresses and pages, with and without keycloak.url."""

from __future__ import annotations

import pytest
from identity import _IDENTIFIERS, KEYCLOAK, in_cluster, keycloak_message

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
