# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""Tests of public TLS persistence against a simulated Secret Manager."""

from __future__ import annotations

import base64
import importlib
import json
import re
import sys
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from gke_project import ApiError

gke_tls_store = importlib.import_module("gke_tls_store")
_DOMAIN = "dev.example.test"
_URL = "https://secretmanager.googleapis.com/v1/projects/test-project/secrets/heartwood-public-tls"
_NAME = "projects/123456789012/secrets/heartwood-public-tls"


def _pair(label: str) -> dict[str, str]:
    return {
        "tls.crt": base64.b64encode(label.encode()).decode(),
        "tls.key": base64.b64encode(f"key-{label}".encode()).decode(),
    }


def _encode(data: object) -> str:
    return base64.b64encode(json.dumps(data).encode()).decode()


def _validity(data: dict[str, str], domain: str, *, stored: bool) -> tuple[datetime, datetime]:
    assert domain == _DOMAIN
    for label, day in (
        ("expired", 1),
        ("first", 2),
        ("same-date", 2),
        ("renewal", 3),
        ("short", 4),
    ):
        if data == _pair(label) and (stored or label != "expired"):
            issued = datetime(2026, 1, day, tzinfo=UTC)
            return issued, issued + timedelta(days=30 if label == "short" else 90)
    raise ValueError("sensitive validation detail")


class SecretManager:
    def __init__(self) -> None:
        self.aliases: dict[str, str] = {}
        self.etag = '"original"'
        self.versions: list[str] = []
        self.writes: list[str] = []
        self.listed: int | None = None
        self.probe_error: Exception | None = None
        self.race = ""
        self.store = gke_tls_store.Store("test-project", _DOMAIN, self)

    def __call__(self, method: str, url: str, body: dict[str, Any] | None) -> dict[str, Any]:
        if method == "GET":
            assert body is None
            if url == _URL:
                metadata: dict[str, Any] = {"etag": self.etag}
                if self.aliases:
                    metadata["versionAliases"] = self.aliases.copy()
                return metadata
            if url == _URL + "/versions?pageSize=1":
                latest = len(self.versions) if self.listed is None else self.listed
                if not latest:
                    return {}
                return {"versions": [{"name": f"{_NAME}/versions/{latest}", "state": "ENABLED"}]}
            match = re.fullmatch(r"/versions/([1-9][0-9]*):access", url.removeprefix(_URL))
            assert match
            version = int(match[1])
            if version > len(self.versions):
                raise self.probe_error or ApiError("sensitive API detail", 404)
            return {"payload": {"data": self.versions[version - 1]}}

        self.writes.append(method)
        assert body is not None
        if method == "POST":
            assert url == _URL + ":addVersion"
            if self.race == "add":
                self.versions.append(_encode(_pair("renewal")))
            self.versions.append(body["payload"]["data"])
            if self.race == "etag":
                self.etag = '"changed"'
            if self.race == "alias":
                self.aliases["current"] = "2"
            return {"name": f"{_NAME}/versions/{len(self.versions)}"}

        assert method == "PATCH"
        assert url == _URL + "?updateMask=version_aliases"
        assert body.keys() == {"etag", "versionAliases"}
        if self.race == "patch":
            self.etag = '"changed"'
        if self.race == "during-confirm":
            self.versions.append(_encode(_pair("renewal")))
        if body["etag"] != self.etag:
            raise RuntimeError("sensitive API detail")
        if self.race == "empty-response":
            return {}
        self.aliases = body["versionAliases"].copy()
        self.etag = '"updated"'
        if not self.aliases:
            return {"etag": self.etag}
        return {"versionAliases": self.aliases.copy(), "etag": self.etag}


@pytest.fixture
def manager(monkeypatch: pytest.MonkeyPatch) -> SecretManager:
    monkeypatch.setattr(gke_tls_store, "validity", _validity)
    return SecretManager()


def test_first_save_and_repeat(manager: SecretManager) -> None:
    assert manager.store.load() is None
    manager.store.save(_pair("first"))
    assert manager.aliases == {"current": "1"}
    assert json.loads(base64.b64decode(manager.versions[0])) == _pair("first")
    assert manager.store.load() == _pair("first")
    manager.store.save(_pair("first"))
    assert manager.writes == ["POST", "PATCH"]


@pytest.mark.parametrize("empty", [True, False])
def test_confirm_preserves_aliases(manager: SecretManager, empty: bool) -> None:
    if not empty:
        manager.versions = [_encode(_pair("first")), _encode(_pair("renewal"))]
        manager.aliases = {"current": "2", "archive": "1"}
    aliases = manager.aliases.copy()
    pair = manager.store.load()
    assert not manager.writes
    manager.store.confirm(pair)
    assert manager.writes == ["PATCH"]
    assert manager.aliases == aliases


def test_confirm_refuses_changed_baseline(manager: SecretManager) -> None:
    manager.versions = [_encode(_pair("renewal"))]
    manager.aliases = {"current": "1"}
    for previous in (None, _pair("first")):
        with pytest.raises(RuntimeError, match="changed"):
            manager.store.confirm(previous)
    assert not manager.writes


def test_empty_response_cannot_confirm_empty_secret(manager: SecretManager) -> None:
    manager.race = "empty-response"
    with pytest.raises(RuntimeError, match="did not confirm"):
        manager.store.confirm(None)
    assert manager.writes == ["PATCH"]


def test_missing_dependency_is_distinct_from_invalid_material(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager = SecretManager()
    monkeypatch.setitem(sys.modules, "certifi", None)
    with pytest.raises(RuntimeError, match="certifi"):
        manager.store.save(_pair("first"))
    assert not manager.writes


@pytest.mark.parametrize("empty", [True, False])
def test_confirm_refuses_stale_metadata(manager: SecretManager, empty: bool) -> None:
    if not empty:
        manager.versions = [_encode(_pair("first"))]
        manager.aliases = {"current": "1"}
    manager.race = "patch"
    with pytest.raises(RuntimeError, match="PATCH"):
        manager.store.confirm(manager.store.load())
    assert manager.writes == ["PATCH"]


def test_renewal_uses_current_and_keeps_other_aliases(manager: SecretManager) -> None:
    manager.versions = [_encode(_pair("expired"))]
    manager.aliases = {"current": "1", "archive": "1"}
    assert manager.store.load() == _pair("expired")
    manager.store.save(_pair("renewal"))
    assert manager.aliases == {"current": "2", "archive": "1"}
    assert manager.store.load() == _pair("renewal")


@pytest.mark.parametrize(("current", "live"), [("renewal", "first"), ("first", "same-date")])
def test_refuse_older_or_equal(manager: SecretManager, current: str, live: str) -> None:
    manager.versions = [_encode(_pair(current))]
    manager.aliases = {"current": "1"}
    with pytest.raises(RuntimeError, match="not newer"):
        manager.store.save(_pair(live))
    assert not manager.writes


def test_refuse_newer_certificate_that_expires_sooner(manager: SecretManager) -> None:
    manager.versions = [_encode(_pair("first"))]
    manager.aliases = {"current": "1"}
    with pytest.raises(RuntimeError, match="expires before"):
        manager.store.save(_pair("short"))
    assert not manager.writes


def test_missing_alias_with_versions_requires_manual_reconciliation(manager: SecretManager) -> None:
    manager.versions = [_encode(_pair("renewal"))]
    with pytest.raises(RuntimeError, match="manually"):
        manager.store.load()
    with pytest.raises(RuntimeError, match="manually"):
        manager.store.confirm(None)
    with pytest.raises(RuntimeError, match="manually"):
        manager.store.save(_pair("first"))
    assert not manager.writes


@pytest.mark.parametrize("alias", ["latest", "0", "-1", "1/other", ""])
def test_reject_invalid_alias(manager: SecretManager, alias: str) -> None:
    manager.aliases = {"current": alias}
    with pytest.raises(RuntimeError, match="version alias"):
        manager.store.save(_pair("first"))
    assert not manager.writes


def test_missing_etag_blocks_first_add(manager: SecretManager) -> None:
    manager.etag = ""
    with pytest.raises(RuntimeError, match="metadata"):
        manager.store.save(_pair("first"))
    assert not manager.writes


def test_inaccessible_version_is_not_an_empty_secret(manager: SecretManager) -> None:
    manager.aliases = {"current": "1"}
    with pytest.raises(RuntimeError, match="GET"):
        manager.store.load()
    with pytest.raises(RuntimeError, match="GET"):
        manager.store.save(_pair("renewal"))
    assert not manager.writes


@pytest.mark.parametrize(
    "payload",
    ["!", "eA==", _encode(None), _encode(_pair("invalid")), _encode({**_pair("first"), "x": "y"})],
)
def test_invalid_baseline_blocks_read_and_write(manager: SecretManager, payload: str) -> None:
    manager.aliases = {"current": "1"}
    manager.versions = [payload]
    with pytest.raises(RuntimeError, match="Invalid stored"):
        manager.store.load()
    with pytest.raises(RuntimeError, match="Invalid stored"):
        manager.store.save(_pair("renewal"))
    assert not manager.writes


@pytest.mark.parametrize(
    "live", [_pair("expired"), _pair("invalid"), {}, {**_pair("first"), "x": "y"}]
)
def test_invalid_live_material_never_written(manager: SecretManager, live: dict[str, str]) -> None:
    manager.aliases = {"current": "1"}
    manager.versions = [_encode(live)]
    with pytest.raises(RuntimeError, match="Invalid live") as error:
        manager.store.save(live)
    assert "sensitive" not in str(error.value)
    assert error.value.__context__ is None
    assert not manager.writes


@pytest.mark.parametrize("race", ["etag", "alias"])
def test_changed_metadata_after_add_prevents_patch(manager: SecretManager, race: str) -> None:
    manager.aliases = {"current": "1"}
    manager.versions = [_encode(_pair("first"))]
    manager.race = race
    with pytest.raises(RuntimeError, match="metadata changed"):
        manager.store.save(_pair("renewal"))
    assert manager.writes == ["POST"]


@pytest.mark.parametrize("empty", [True, False])
def test_concurrent_add(manager: SecretManager, empty: bool) -> None:
    if not empty:
        manager.versions = [_encode(_pair("expired"))]
        manager.aliases = {"current": "1"}
    manager.race = "add"
    with pytest.raises(RuntimeError, match="manually"):
        manager.store.save(_pair("first"))
    assert manager.writes == ["POST"]


def test_failed_patch_leaves_first_version_unpublished(manager: SecretManager) -> None:
    manager.race = "patch"
    with pytest.raises(RuntimeError, match="PATCH") as error:
        manager.store.save(_pair("first"))
    assert "sensitive" not in str(error.value)
    assert error.value.__context__ is None
    assert not manager.aliases
    with pytest.raises(RuntimeError, match="manually"):
        manager.store.save(_pair("renewal"))
    assert manager.writes == ["POST", "PATCH"]


def test_failed_renewal_blocks_rebuild_and_removal(manager: SecretManager) -> None:
    manager.versions = [_encode(_pair("first"))]
    manager.aliases = {"current": "1"}
    manager.race = "patch"
    with pytest.raises(RuntimeError, match="PATCH"):
        manager.store.save(_pair("renewal"))
    assert len(manager.versions) == 2
    assert manager.aliases == {"current": "1"}
    manager.race = ""
    rebuild = gke_tls_store.Store("test-project", _DOMAIN, manager)
    # The listing still agrees with the stale alias after the interrupted save.
    manager.listed = 1
    with pytest.raises(RuntimeError, match="manually"):
        rebuild.load()
    with pytest.raises(RuntimeError, match="manually"):
        rebuild.confirm(_pair("first"))
    manager.listed = None
    with pytest.raises(RuntimeError, match="manually"):
        rebuild.save(_pair("first"))
    assert manager.writes == ["POST", "PATCH"]
    manager.aliases["current"] = "2"
    assert rebuild.load() == _pair("renewal")
    rebuild.confirm(_pair("renewal"))


def test_unlisted_first_version_blocks_initialization(manager: SecretManager) -> None:
    manager.versions = [_encode(_pair("first"))]
    manager.listed = 0
    with pytest.raises(RuntimeError, match="manually"):
        manager.store.load()
    with pytest.raises(RuntimeError, match="manually"):
        manager.store.confirm(None)
    assert not manager.writes


def test_add_during_confirmation_blocks_removal(manager: SecretManager) -> None:
    manager.versions = [_encode(_pair("first"))]
    manager.aliases = {"current": "1"}
    manager.race = "during-confirm"
    with pytest.raises(RuntimeError, match="manually"):
        manager.store.confirm(_pair("first"))


@pytest.mark.parametrize("listed", [0, 1])
def test_save_refuses_listing_behind_current(manager: SecretManager, listed: int) -> None:
    manager.versions = [_encode(_pair("expired")), _encode(_pair("first"))]
    manager.aliases = {"current": "2"}
    manager.listed = listed
    with pytest.raises(RuntimeError, match="manually"):
        manager.store.save(_pair("renewal"))
    assert not manager.writes


@pytest.mark.parametrize("error", [ApiError("sensitive", 403), RuntimeError("sensitive 404")])
def test_probe_requires_explicit_not_found(manager: SecretManager, error: Exception) -> None:
    manager.probe_error = error
    with pytest.raises(RuntimeError, match="GET") as failure:
        manager.store.load()
    assert "sensitive" not in str(failure.value)
    assert failure.value.__context__ is None
    with pytest.raises(RuntimeError, match="GET"):
        manager.store.confirm(None)
    assert not manager.writes
