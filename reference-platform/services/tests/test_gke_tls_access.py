# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""Exercise public TLS IAM preflight with an offline operator API."""

from __future__ import annotations

import importlib
from typing import Any
from unittest.mock import Mock, call

import pytest

gke_project = importlib.import_module("gke_project")
access = importlib.import_module("gke_tls_access")

_PROJECT = "test-project"
_RESOURCE = "https://cloudresourcemanager.googleapis.com/v1/projects/test-project"
_SECRET = (
    "https://secretmanager.googleapis.com/v1/projects/test-project/secrets/heartwood-public-tls"
)
_DESCRIPTION = {"projectNumber": "123456789012"}
_POOL = (
    "iam.googleapis.com/projects/123456789012/locations/global/"
    "workloadIdentityPools/test-project.svc.id.goog"
)
_WORKLOAD = f"principal://{_POOL}/subject/ns/heartwood-platform/sa/heartwood-public-tls"
_ROLE = "projects/test-project/roles/heartwoodCertificate"
_OPERATOR = "serviceAccount:heartwood-operator@test-project.iam.gserviceaccount.com"
_GRANT = {"role": _ROLE, "members": [_OPERATOR, _WORKLOAD]}


@pytest.mark.parametrize("trusted", [False, True])
def test_direct_grants(trusted: bool) -> None:
    other = {
        "role": "roles/viewer",
        "members": [
            _WORKLOAD + "-other",
            f"principalSet://{_POOL}/namespace/another",
            _WORKLOAD.replace("test-project", "another-project"),
        ],
    }
    grant = _GRANT if trusted else {"role": _ROLE, "members": [_OPERATOR]}
    api = Mock(side_effect=[_DESCRIPTION, {"bindings": [other]}, {"bindings": [grant]}])
    access.check_access(_PROJECT, api, trusted=trusted)
    assert api.call_args_list == [
        call("GET", _RESOURCE, None),
        call("POST", _RESOURCE + ":getIamPolicy", {"options": {"requestedPolicyVersion": 3}}),
        call("GET", _SECRET + ":getIamPolicy?options.requestedPolicyVersion=3", None),
    ]


@pytest.mark.parametrize("policy", [{}, {"etag": "opaque"}, {"bindings": []}])
def test_fixture_without_grants(policy: object) -> None:
    access.check_access(_PROJECT, Mock(side_effect=[_DESCRIPTION, {}, policy]), trusted=False)


@pytest.mark.parametrize("trusted", [False, True])
@pytest.mark.parametrize("index", [0, 1, 2])
@pytest.mark.parametrize(
    "error",
    [
        gke_project.ApiError("private", 403),
        gke_project.ApiError("private", 404),
        gke_project.SetupError("private 404"),
        OSError("private"),
    ],
)
def test_request_failure(trusted: bool, index: int, error: Exception) -> None:
    answers: list[object] = [_DESCRIPTION, {}, {"bindings": [_GRANT]} if trusted else {}]
    answers[index] = error
    api = Mock(side_effect=answers)
    if index == 2 and not trusted and getattr(error, "status", None) == 404:
        access.check_access(_PROJECT, api, trusted=False)
        return
    with pytest.raises(gke_project.SetupError) as caught:
        access.check_access(_PROJECT, api, trusted=trusted)
    assert "private" not in str(caught.value)
    assert caught.value.__context__ is None


@pytest.mark.parametrize(
    "description",
    [
        {},
        {"projectNumber": True},
        {"projectNumber": "0"},
        {"projectNumber": "123/456"},
        {**_DESCRIPTION, "projectId": "another-project"},
    ],
)
def test_ambiguous_project(description: object) -> None:
    with pytest.raises(gke_project.SetupError):
        access.check_access(_PROJECT, Mock(side_effect=[description]), trusted=False)


@pytest.mark.parametrize(
    "bindings",
    [
        [],
        [{"role": _ROLE, "members": [_OPERATOR]}],
        [{**_GRANT, "role": "projects/another-project/roles/heartwoodCertificate"}],
        [{**_GRANT, "role": "roles/secretmanager.admin"}],
        [{**_GRANT, "condition": {"expression": "true"}}],
        [_GRANT, {**_GRANT, "role": "roles/secretmanager.secretAccessor"}],
        [_GRANT, _GRANT],
        [{**_GRANT, "members": [_WORKLOAD, _WORKLOAD]}],
    ],
)
def test_trusted_requires_exact_grant(bindings: object) -> None:
    api = Mock(side_effect=[_DESCRIPTION, {}, {"bindings": bindings}])
    with pytest.raises(gke_project.SetupError):
        access.check_access(_PROJECT, api, trusted=True)


def test_revoke_before_fixtures() -> None:
    api = Mock(side_effect=[_DESCRIPTION, {}, {"bindings": [_GRANT]}])
    with pytest.raises(gke_project.SetupError, match="Revoke"):
        access.check_access(_PROJECT, api, trusted=False)


@pytest.mark.parametrize("trusted", [False, True])
def test_project_grant_even_without_store(trusted: bool) -> None:
    secret = {"bindings": [_GRANT]} if trusted else gke_project.ApiError("missing", 404)
    api = Mock(side_effect=[_DESCRIPTION, {"bindings": [_GRANT]}, secret])
    with pytest.raises(gke_project.SetupError, match="project-level"):
        access.check_access(_PROJECT, api, trusted=trusted)


@pytest.mark.parametrize("index", [1, 2])
@pytest.mark.parametrize(
    "member",
    [
        "allUsers",
        "allAuthenticatedUsers",
        "serviceAccount:test-project.svc.id.goog[heartwood-platform/heartwood-public-tls]",
        f"principalSet://{_POOL}/*",
        f"principalSet://{_POOL}/namespace/heartwood-platform",
        f"principal://{_POOL}/subject/ns/heartwood-platform/sa/*",
        f"principalSet://{_POOL}/kubernetes.cluster/cluster",
        f"principal://{_POOL}/kubernetes.serviceaccount.uid/123",
    ],
)
def test_overlapping_identity(index: int, member: str) -> None:
    answers: list[object] = [_DESCRIPTION, {}, {}]
    answers[index] = {"bindings": [{"role": _ROLE, "members": [member]}]}
    with pytest.raises(gke_project.SetupError):
        access.check_access(_PROJECT, Mock(side_effect=answers), trusted=False)


@pytest.mark.parametrize(
    "policy",
    [
        None,
        [],
        {"error": {"code": 404}},
        {"unexpected": True},
        {"version": 2},
        {"bindings": [{**_GRANT, "unknown": True}]},
        {"bindings": None},
        {"bindings": [None]},
        {"bindings": [{}]},
        {"bindings": [{**_GRANT, "members": _WORKLOAD}]},
        {"bindings": [{**_GRANT, "members": [None]}]},
    ],
)
def test_malformed_policy(policy: object) -> None:
    with pytest.raises(gke_project.SetupError):
        access.check_access(_PROJECT, Mock(side_effect=[_DESCRIPTION, {}, policy]), trusted=False)


@pytest.mark.parametrize("trusted", [True, False])
@pytest.mark.parametrize("index", [1, 2])
def test_qualification_has_only_its_project_role(trusted: bool, index: int) -> None:
    account = "serviceAccount:heartwood-qualification@test-project.iam.gserviceaccount.com"
    grant = {"members": [account], "role": "projects/test-project/roles/heartwoodQualification"}
    project = {"bindings": [grant]}
    secret = {"bindings": [_GRANT] if trusted else []}
    access.check_access(
        _PROJECT, Mock(side_effect=[_DESCRIPTION, project, secret]), trusted=trusted
    )
    policies = [_DESCRIPTION, project, secret]
    (project if index == 1 else secret)["bindings"].append(
        {"members": [account], "role": "roles/secretmanager.secretAccessor"}
    )
    with pytest.raises(gke_project.SetupError, match="qualification account"):
        access.check_access(_PROJECT, Mock(side_effect=policies), trusted=trusted)


def test_prepare_access_grants_only_the_exact_workload_between_installations() -> None:
    before: dict[str, Any] = {
        "etag": "prior",
        "bindings": [{"role": _ROLE, "members": [_OPERATOR]}],
    }
    after = {"etag": "new", "bindings": [_GRANT]}
    api = Mock(
        side_effect=[
            _DESCRIPTION,
            {},
            before,
            _DESCRIPTION,
            {},
            before,
            {},
            _DESCRIPTION,
            {},
            after,
        ]
    )
    access.prepare_access(_PROJECT, api, lambda: True, lambda _: True, trusted=True)
    assert (
        call("POST", _SECRET + ":setIamPolicy", {"policy": {**before, "bindings": [_GRANT]}})
        in api.call_args_list
    )
    assert before["bindings"][0]["members"] == [_OPERATOR]


def test_prepare_access_revokes_only_the_exact_workload() -> None:
    other = {"role": "roles/viewer", "members": [_OPERATOR]}
    before = {"etag": "prior", "bindings": [_GRANT, other]}
    after = {"etag": "new", "bindings": [{"role": _ROLE, "members": [_OPERATOR]}, other]}
    api = Mock(
        side_effect=[
            _DESCRIPTION,
            {},
            before,
            _DESCRIPTION,
            {},
            before,
            {},
            _DESCRIPTION,
            {},
            after,
        ]
    )
    access.prepare_access(_PROJECT, api, lambda: True, lambda _: True, trusted=False)
    assert (
        call(
            "POST", _SECRET + ":setIamPolicy", {"policy": {**before, "bindings": after["bindings"]}}
        )
        in api.call_args_list
    )


def test_prepare_access_refuses_existing_cluster_or_changed_inventory() -> None:
    api = Mock()
    with pytest.raises(gke_project.SetupError, match="empty project"):
        access.prepare_access(_PROJECT, api, lambda: False, lambda _: True, trusted=True)
    api.assert_not_called()
    policy = {"etag": "old", "bindings": []}
    api = Mock(side_effect=[_DESCRIPTION, {}, policy, _DESCRIPTION, {}, policy])
    with pytest.raises(gke_project.SetupError, match="inventory changed"):
        access.prepare_access(
            _PROJECT, api, Mock(side_effect=[True, False]), lambda _: True, trusted=True
        )
    assert len(api.call_args_list) == 6


def test_prepare_access_does_not_write_when_denied_or_policy_changed() -> None:
    before = {"etag": "prior", "bindings": []}
    api = Mock(side_effect=[_DESCRIPTION, {}, before])
    access.prepare_access(_PROJECT, api, lambda: True, lambda _: False, trusted=True)
    assert len(api.call_args_list) == 3
    api = Mock(
        side_effect=[_DESCRIPTION, {}, before, _DESCRIPTION, {}, {"etag": "new", "bindings": []}]
    )
    with pytest.raises(gke_project.SetupError, match="policy changed"):
        access.prepare_access(_PROJECT, api, lambda: True, lambda _: True, trusted=True)
    assert len(api.call_args_list) == 6


@pytest.mark.parametrize("condition", [None, {}, {"expression": ""}])
def test_prepare_access_rejects_malformed_conditional_binding(condition: object) -> None:
    policy = {
        "etag": "old",
        "bindings": [
            {"role": _ROLE, "members": [_OPERATOR], "condition": condition},
        ],
    }
    api = Mock(side_effect=[_DESCRIPTION, {}, policy])
    with pytest.raises(gke_project.SetupError):
        access.prepare_access(_PROJECT, api, lambda: True, lambda _: True, trusted=True)
    assert len(api.call_args_list) == 3


@pytest.mark.parametrize(
    "response",
    [
        {"missingZones": ["us-central1-a"]},
        {"clusters": None},
        {"missingZones": None},
        {"unexpected": []},
    ],
)
def test_empty_project_rejects_incomplete_cluster_inventory(response: dict[str, object]) -> None:
    with pytest.raises(gke_project.SetupError):
        access.project_empty(_PROJECT, Mock(return_value=response))


def test_second_complete_cluster_inventory_is_the_last_read_before_policy_write() -> None:
    before = {"etag": "prior", "bindings": []}
    after = {"etag": "new", "bindings": [{"role": _ROLE, "members": [_WORKLOAD]}]}
    inventory = f"https://container.googleapis.com/v1/projects/{_PROJECT}/locations/-/clusters"
    api = Mock(
        side_effect=[
            {},
            _DESCRIPTION,
            {},
            before,
            _DESCRIPTION,
            {},
            before,
            {},
            {},
            _DESCRIPTION,
            {},
            after,
        ]
    )
    access.prepare_access(
        _PROJECT, api, lambda: access.project_empty(_PROJECT, api), lambda _: True, trusted=True
    )
    assert api.call_args_list[7] == call("GET", inventory, None)
    assert api.call_args_list[8] == call(
        "POST",
        _SECRET + ":setIamPolicy",
        {"policy": {"etag": "prior", "bindings": after["bindings"]}},
    )
