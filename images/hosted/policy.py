# This source file is part of the Heartwood open-source project
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
# SPDX-License-Identifier: MIT

"""Record the effective sandbox policy digest of the session's workers in the manifest.

The OpenShell gateway admits a worker with the digest of its effective policy, which
covers the endpoints of the providers the worker attaches, stamped with the identity of
each provider object. That identity is particular to the session's OpenShell gateway,
so the digest is learned there: the init container creates a sandbox with the worker
image, the manifest's policy and the model route's provider, reads the digest of its
admission, removes the sandbox and writes the digest into the manifest's [worker] table.

Usage: policy.py DEPLOYMENT_DIRECTORY NATIVE_CONFIG_HOME
"""

from __future__ import annotations

import hashlib
import json
import re
import secrets
import signal
import sys
import tomllib
from pathlib import Path

import grpc
import openshell
from google.protobuf.json_format import ParseDict

# The message types of the pinned SDK, which the worker launcher uses as well.
from openshell._proto import openshell_pb2, sandbox_pb2

_DIGEST = re.compile(r'^sandbox_policy_sha256 = "[0-9a-f]{64}"$', re.MULTILINE)


def main() -> None:
    """Learn the digest and write it into the manifest."""
    # A stopped init container still removes its probe.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    deployment, native = Path(sys.argv[1]), Path(sys.argv[2])
    manifest = deployment / "deployment.toml"
    text = manifest.read_text(encoding="utf-8")
    worker = tomllib.loads(text)["worker"]
    gateway = native / "openshell" / "gateways" / worker["gateway"]
    endpoint = json.loads((gateway / "metadata.json").read_text(encoding="utf-8"))
    client = openshell.SandboxClient(
        endpoint["gateway_endpoint"].removeprefix("https://").rstrip("/"),
        tls=openshell.TlsConfig(
            ca_path=gateway / "mtls" / "ca.crt",
            cert_path=gateway / "mtls" / "tls.crt",
            key_path=gateway / "mtls" / "tls.key",
        ),
        timeout=30,
    )
    content = (deployment / Path(worker["policy_path"]).name).read_text(encoding="utf-8")
    if hashlib.sha256(content.encode()).hexdigest() != worker["policy_file_sha256"]:
        raise SystemExit("the worker policy is not the one the manifest names")
    policy = ParseDict(json.loads(content), sandbox_pb2.SandboxPolicy())
    workspace = worker["workspace"]
    # The gateway refuses a name that a deletion found absent, so each probe has its own;
    # a name has at most 19 characters.
    name = f"probe-{secrets.token_hex(6)}"
    labels = {"heartwood.project": "policy-probe", "heartwood.attempt": secrets.token_hex(16)}
    spec = openshell_pb2.SandboxSpec(
        template=openshell_pb2.SandboxTemplate(
            image=f"{worker['image_repository']}@{worker['image_digest']}",
            resources={"limits": {"cpu": worker["cpu"], "memory": worker["memory"]}},
            labels={**labels, "heartwood.role": "policy-probe"},
        ),
        policy=policy,
        providers=[worker["provider"]],
        environment={
            "SESSION_API_KEY": secrets.token_urlsafe(32),
            "HEARTWOOD_SKILL_PLATFORM": "generic",
        },
        command=[
            "/opt/heartwood/.venv/bin/python",
            "-I",
            "-B",
            "-u",
            "/opt/heartwood/images/worker/launch.py",
        ],
    )

    def remove_probe(sandbox_id: str | None) -> None:
        try:
            observed = client.get(name, workspace=workspace)
        except grpc.RpcError as error:
            if error.code() != grpc.StatusCode.NOT_FOUND:
                raise
            if sandbox_id is not None:
                return
        else:
            if (
                dict(observed.labels) != labels
                or not observed.id
                or (sandbox_id is not None and observed.id != sandbox_id)
            ):
                raise RuntimeError("the sandbox at the probe name does not match this policy probe")
            sandbox_id = observed.id
        deleted = client.delete(name, workspace=workspace, allow_missing=True, timeout_seconds=60)
        if sandbox_id is None:
            # After a lost create reply, the gateway's ALREADY_ABSENT records a name fence.
            if deleted.outcome == openshell.DeletionOutcome.ALREADY_ABSENT:
                return
            # A create that reached the gateway first may be found by deletion.
            if (
                deleted.outcome
                not in (openshell.DeletionOutcome.COMPLETED, openshell.DeletionOutcome.ACCEPTED)
                or not deleted.sandbox_id
            ):
                raise RuntimeError("the OpenShell gateway did not resolve the missing policy probe")
            sandbox_id = deleted.sandbox_id
        elif deleted.sandbox_id not in (None, sandbox_id):
            raise RuntimeError("the OpenShell gateway deleted a different sandbox than the probe")
        client.wait_deleted(
            name,
            workspace=workspace,
            expected_sandbox_id=sandbox_id,
            timeout_seconds=60,
        )

    sandbox_id = None
    try:
        created = client.create(workspace=workspace, name=name, labels=labels, spec=spec)
        sandbox_id = created.id
        ready = client.wait_ready(name, workspace=workspace, timeout_seconds=180)
        admission = ready.status.configuration_admission
        if (
            ready.id != sandbox_id
            or admission.state != openshell_pb2.CONFIGURATION_ADMISSION_STATE_ACCEPTED
            or re.fullmatch(r"[0-9a-f]{64}", admission.policy_hash) is None
        ):
            raise SystemExit("the session's OpenShell gateway did not admit the worker policy")
        digest = admission.policy_hash
    except BaseException as error:
        if (
            sandbox_id is None
            and isinstance(error, grpc.RpcError)
            and error.code() == grpc.StatusCode.ALREADY_EXISTS
        ):
            raise
        # A create may have reached the gateway before its reply was lost.
        try:
            remove_probe(sandbox_id)
        except BaseException as cleanup_error:
            raise error from cleanup_error
        raise
    remove_probe(sandbox_id)
    updated, count = _DIGEST.subn(f'sandbox_policy_sha256 = "{digest}"', text)
    if count != 1:
        raise SystemExit("the manifest names no sandbox policy digest")
    manifest.write_text(updated, encoding="utf-8")


if __name__ == "__main__":
    main()
