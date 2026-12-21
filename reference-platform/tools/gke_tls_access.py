# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""Check or prepare the renewal workload's direct IAM grant for a GKE environment."""

from __future__ import annotations

import argparse
import copy
import json
import re
import sys
from collections.abc import Callable
from typing import Any

from gke_project import (
    QUALIFICATION,
    QUALIFICATION_ROLE,
    Api,
    ApiError,
    Gcloud,
    SetupError,
    ask,
    google_api,
    project_id,
    run_command,
)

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
        if "condition" in binding and (
            not isinstance(binding["condition"], dict)
            or not isinstance(binding["condition"].get("expression"), str)
            or not binding["condition"]["expression"].strip()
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


def _workload_policy(
    project: str, api: Api, *, allow_missing: bool
) -> tuple[str, str, dict[str, Any], list[str]]:
    """Read and validate the direct project and secret policies."""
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
        allow_missing=allow_missing,
    )
    roles = _roles(policy, project, pool)
    return secret, f"principal://{pool}/{_SUBJECT}", policy, roles


def check_access(project: str, api: Api, *, trusted: bool) -> None:
    """Require the secret-scoped certificate role for trusted service and no grant for fixtures."""
    _, _, _, roles = _workload_policy(project, api, allow_missing=not trusted)
    if trusted and roles != [f"projects/{project}/roles/heartwoodCertificate"]:
        raise SetupError(
            "Grant the public TLS workload only heartwoodCertificate on heartwood-public-tls."
        )
    if not trusted and roles:
        raise SetupError("Revoke the public TLS workload grant before deploying fixtures.")


def prepare_access(
    project: str,
    api: Api,
    empty_project: Callable[[], bool],
    confirm: Callable[[str], bool],
    *,
    trusted: bool,
    out: Callable[[str], None] = print,
) -> None:
    """Prepare the exact workload binding only between owned cluster installations.

    The existing cluster must have been removed through the deployment's reviewed procedure.
    Check inherited access and retained certificate identity separately before approving changes.
    """
    if not empty_project():
        raise SetupError("Remove the previous installation and verify the empty project first.")
    secret, principal, policy, roles = _workload_policy(project, api, allow_missing=False)
    role = f"projects/{project}/roles/heartwoodCertificate"
    if roles not in ([], [role]):
        raise SetupError("Unexpected direct public TLS grant; review the existing policy.")
    if bool(roles) == trusted:
        out("The public TLS workload grant is already configured for the selected mode.")
        return
    if not isinstance(policy.get("etag"), str) or not policy["etag"]:
        raise SetupError("Cannot verify the certificate policy etag.")
    updated = copy.deepcopy(policy)
    bindings = updated.setdefault("bindings", [])
    # A change is limited to one exact principal in one unconditional role binding.
    matching = [
        binding for binding in bindings if binding["role"] == role and "condition" not in binding
    ]
    if len(matching) > 1:
        raise SetupError("The certificate policy has ambiguous role bindings.")
    if trusted:
        if matching:
            matching[0]["members"].append(principal)
        else:
            bindings.append({"role": role, "members": [principal]})
    else:
        if not matching or principal not in matching[0]["members"]:
            raise SetupError("The certificate policy differs from its verified grant.")
        binding = matching[0]
        binding["members"].remove(principal)
        if not binding["members"]:
            bindings.remove(binding)
    action = "Grant" if trusted else "Revoke"
    out(f"{action} {role} for {principal} on {_SECRET} in {project}.")
    if not confirm("Apply this certificate policy change? [y/N] "):
        out("Stopped; nothing changed.")
        return
    current = _workload_policy(project, api, allow_missing=False)
    if current[:2] != (secret, principal) or current[2] != policy:
        raise SetupError("The certificate policy changed before the approved update.")
    if not empty_project():
        raise SetupError("The cluster inventory changed before the policy update.")
    try:
        api("POST", f"{secret}:setIamPolicy", {"policy": updated})
    except Exception:
        raise SetupError("Certificate policy update failed; verify the current policy.") from None
    verified = _workload_policy(project, api, allow_missing=False)

    def bindings_key(document: dict[str, Any]) -> list[str]:
        return sorted(
            json.dumps({**binding, "members": sorted(binding["members"])}, sort_keys=True)
            for binding in document.get("bindings", [])
        )

    if (
        verified[:2] != (secret, principal)
        or verified[3] != ([role] if trusted else [])
        or bindings_key(verified[2]) != bindings_key(updated)
    ):
        raise SetupError(
            "The certificate policy after the change differs from the approved policy."
        )
    out("The direct public TLS workload grant is confirmed.")


def project_empty(project: str, api: Api) -> bool:
    """Require a complete cluster inventory across all locations."""
    result = _read(
        api,
        f"https://container.googleapis.com/v1/projects/{project}/locations/-/clusters",
        "container.clusters.list",
    )
    clusters = result.get("clusters", [])
    missing = result.get("missingZones", [])
    if (
        result.keys() - {"clusters", "missingZones"}
        or not isinstance(clusters, list)
        or (not isinstance(missing, list) or missing)
    ):
        raise SetupError("Cannot verify complete project cluster inventory.")
    return not clusters


def main() -> int:
    """Prepare workload access as the operator between installations."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", required=True, type=project_id)
    parser.add_argument("--mode", required=True, choices=("trusted", "fixtures"))
    parser.add_argument("--yes", action="store_true", help="confirm the shown policy change")
    options = parser.parse_args()
    api = google_api(options.project, Gcloud(run_command))
    try:
        prepare_access(
            options.project,
            api,
            lambda: project_empty(options.project, api),
            lambda prompt: options.yes or (ask(prompt) or "").strip().lower() == "y",
            trusted=options.mode == "trusted",
        )
    except (SetupError, OSError):
        print(
            "Certificate access could not be prepared; verify the project and policy.",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
