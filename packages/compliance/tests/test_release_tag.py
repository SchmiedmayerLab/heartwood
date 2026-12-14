# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

from __future__ import annotations

import importlib
import urllib.error
from email.message import Message
from pathlib import Path
from types import ModuleType
from unittest.mock import Mock, call

import pytest

_VERSION = "0.7.0-beta.1+build"
_COMMIT = "1" * 40
_TAG_SHA = "2" * 40
_BASE = "https://example.test/repos/owner/repo/git"
_REF_URL = f"{_BASE}/ref/tags/0.7.0-beta.1%2Bbuild"
_TAG_URL = f"{_BASE}/tags/{_TAG_SHA}"
_REF = {"ref": f"refs/tags/{_VERSION}", "object": {"type": "tag", "sha": _TAG_SHA}}
_TAG = {
    "sha": _TAG_SHA,
    "tag": _VERSION,
    "object": {"type": "commit", "sha": _COMMIT},
    "verification": {"verified": True},
}


@pytest.fixture
def verifier(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[3] / "deploy"))
    monkeypatch.setenv("GITHUB_API_URL", "https://example.test")
    monkeypatch.setenv("GITHUB_REPOSITORY", "owner/repo")
    monkeypatch.setenv("GH_TOKEN", "test-token")
    return importlib.import_module("verify_release_tag")


@pytest.mark.parametrize("allow_missing", [False, True])
def test_accepts_exact_signed_tag(
    verifier: ModuleType, monkeypatch: pytest.MonkeyPatch, *, allow_missing: bool
) -> None:
    get_json = Mock(side_effect=[_REF, _TAG])
    monkeypatch.setattr(verifier, "_get_json", get_json)

    assert verifier.verify_release_tag(_VERSION, _COMMIT, allow_missing=allow_missing) == _TAG_SHA
    assert get_json.call_args_list == [call(_REF_URL, "test-token"), call(_TAG_URL, "test-token")]


def test_only_reference_404_can_mean_missing(
    verifier: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    missing = urllib.error.HTTPError(_REF_URL, 404, "Not Found", Message(), None)
    get_json = Mock(side_effect=missing)
    monkeypatch.setattr(verifier, "_get_json", get_json)

    assert verifier.verify_release_tag(_VERSION, _COMMIT, allow_missing=True) is None
    with pytest.raises(ValueError, match="is missing"):
        verifier.verify_release_tag(_VERSION, _COMMIT)

    get_json.side_effect = [
        _REF,
        urllib.error.HTTPError(_TAG_URL, 404, "Not Found", Message(), None),
    ]
    with pytest.raises(urllib.error.HTTPError, match="404"):
        verifier.verify_release_tag(_VERSION, _COMMIT, allow_missing=True)


@pytest.mark.parametrize(
    "error",
    [
        urllib.error.HTTPError(_REF_URL, 403, "Forbidden", Message(), None),
        urllib.error.HTTPError("https://example.test/other", 404, "Not Found", Message(), None),
        urllib.error.URLError("network unavailable"),
    ],
)
def test_request_errors_fail_closed(
    verifier: ModuleType, monkeypatch: pytest.MonkeyPatch, error: OSError
) -> None:
    monkeypatch.setattr(verifier, "_get_json", Mock(side_effect=error))
    with pytest.raises(type(error), match=str(error)):
        verifier.verify_release_tag(_VERSION, _COMMIT, allow_missing=True)


@pytest.mark.parametrize(
    ("ref", "tag"),
    [
        (_REF | {"object": {"type": "commit", "sha": _COMMIT}}, _TAG),
        (_REF | {"ref": f"refs/tags/{_VERSION}.other"}, _TAG),
        (_REF, _TAG | {"tag": "0.7.1"}),
        (_REF, _TAG | {"sha": "3" * 40}),
        (_REF, _TAG | {"object": {"type": "commit", "sha": "3" * 40}}),
        (_REF, _TAG | {"object": {"type": "tag", "sha": _COMMIT}}),
        (_REF, _TAG | {"verification": {"verified": False}}),
        (_REF, _TAG | {"verification": {"verified": 1}}),
    ],
)
def test_rejects_other_tags_even_when_absence_is_allowed(
    verifier: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    ref: dict[str, object],
    tag: dict[str, object],
) -> None:
    monkeypatch.setattr(verifier, "_get_json", Mock(side_effect=[ref, tag]))
    with pytest.raises(ValueError, match=r"release tag .* must"):
        verifier.verify_release_tag(_VERSION, _COMMIT, allow_missing=True)
