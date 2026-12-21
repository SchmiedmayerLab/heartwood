# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""Check the renewal workload's direct IAM grants before deploying on GKE."""

from __future__ import annotations

import re
from typing import Any

from gke_project import QUALIFICATION, QUALIFICATION_ROLE, Api, ApiError, SetupError

_NAMESPACE = "heartwood-platform"
_SECRET = "heartwood-public-tls"
_SUBJECT = f"subject/ns/{_NAMESPACE}/sa/{_SECRET}"
_INVALID = "Cannot verify the public TLS workload's IAM policy."


def _read(
    api: Api,
    url: str,
    permission: str,
    *,
    body: dict[str, Any] | None = None,
    allow_missing: bool = False,
) -> dict[str, Any]:
    # API errors can include response bodies. Drop the exception context as well.
    try:
        result = api("GET" if body is None else "POST", url, body)
    except ApiError as error:
        if allow_missing and error.status == 404:
            return {}
    except Exception:
        pass
    else:
        if isinstance(result, dict) and "error" not in result:
            return result
    raise SetupError(f"Cannot check public TLS access. Verify the resource and {permission}.")


def _check_member(member: str, project: str, pool: str) -> bool:
    """Match the named principal and refuse grants that may also cover it."""
    if member == f"principal://{pool}/{_SUBJECT}":
        return True
    if member in (
        "allUsers",
        "allAuthenticatedUsers",
        f"serviceAccount:{project}.svc.id.goog[{_NAMESPACE}/{_SECRET}]",
    ):
        raise SetupError("A public or alternate IAM grant may include the public TLS workload.")
    # A cluster selector or service account UID cannot be ruled out before deployment.
    # Only a different named subject or namespace in this pool is unambiguous.
    principal = f"principal://{pool}/"
    group = f"principalSet://{pool}/"
    if member.startswith(principal):
        if re.fullmatch(r"subject/ns/[a-z0-9-]+/sa/[a-z0-9.-]+", member.removeprefix(principal)):
            return False
        raise SetupError("Cannot exclude the public TLS workload from an IAM grant.")
    if member.startswith(group):
        target = member.removeprefix(group)
        if target == f"namespace/{_NAMESPACE}" or not re.fullmatch(r"namespace/[a-z0-9-]+", target):
            raise SetupError("A workload identity grant may include the public TLS workload.")
    return False


def _roles(
    policy: dict[str, Any], project: str, pool: str, *, project_policy: bool = False
) -> list[str]:
    # IAM can omit the bindings field when the policy is empty.
    bindings = policy.get("bindings", [])
    if policy.keys() - {"bindings", "etag", "version", "auditConfigs"}:
        raise SetupError(_INVALID)
    if not isinstance(bindings, list) or policy.get("version", 0) not in (0, 1, 3):
        raise SetupError(_INVALID)
    roles = []
    for binding in bindings:
        if not isinstance(binding, dict) or binding.keys() - {"role", "members", "condition"}:
            raise SetupError(_INVALID)
        role, members = binding.get("role"), binding.get("members")
        if (
            not isinstance(role, str)
            or not role.strip()
            or not isinstance(members, list)
            or not members
        ):
            raise SetupError(_INVALID)
        for member in members:
            if not isinstance(member, str) or not member or member.strip() != member:
                raise SetupError(_INVALID)
            if member == f"serviceAccount:{QUALIFICATION}@{project}.iam.gserviceaccount.com" and (
                not project_policy or role != f"projects/{project}/roles/{QUALIFICATION_ROLE}"
            ):
                raise SetupError("Check the qualification account's public TLS access.")
            if _check_member(member, project, pool):
                if "condition" in binding:
                    raise SetupError("The public TLS workload has a conditional IAM grant.")
                roles.append(role)
    return roles


def check_access(project: str, api: Api, *, trusted: bool) -> None:
    """Require the secret-scoped certificate role for trusted service and no grant for fixtures."""
    resource = f"https://cloudresourcemanager.googleapis.com/v1/projects/{project}"
    description = _read(api, resource, "resourcemanager.projects.get")
    number = description.get("projectNumber")
    if not isinstance(number, str) or not re.fullmatch(r"[1-9][0-9]*", number):
        raise SetupError("Cannot verify the project number for the public TLS workload.")
    if description.get("projectId", project) != project:
        raise SetupError("The public TLS project does not match the deployment project.")
    pool = (
        f"iam.googleapis.com/projects/{number}/locations/global/"
        f"workloadIdentityPools/{project}.svc.id.goog"
    )
    policy = _read(
        api,
        f"{resource}:getIamPolicy",
        "resourcemanager.projects.getIamPolicy",
        body={"options": {"requestedPolicyVersion": 3}},
    )
    if _roles(policy, project, pool, project_policy=True):
        raise SetupError("Remove project-level IAM grants for the public TLS workload.")

    secret = f"https://secretmanager.googleapis.com/v1/projects/{project}/secrets/{_SECRET}"
    policy = _read(
        api,
        f"{secret}:getIamPolicy?options.requestedPolicyVersion=3",
        "secretmanager.secrets.getIamPolicy",
        allow_missing=not trusted,
    )
    roles = _roles(policy, project, pool)
    if trusted and roles != [f"projects/{project}/roles/heartwoodCertificate"]:
        raise SetupError(
            "Grant the public TLS workload only heartwoodCertificate on heartwood-public-tls."
        )
    if not trusted and roles:
        raise SetupError("Revoke the public TLS workload grant before deploying fixtures.")
