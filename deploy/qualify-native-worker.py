# This source file is part of the Heartwood open-source project
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
# SPDX-License-Identifier: MIT

"""Run installed native-worker tests using verified candidate build artifacts."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tomllib
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from qualification_evidence import (
    DRILLS,
    MANIFEST,
    cases,
    drill_results,
    failures,
    image_source,
    records_service,
    write_checksums,
)

ROOT = Path(__file__).resolve().parents[1]


def run(arguments: list[str]) -> None:
    """Require successful execution of an outside build operation."""
    subprocess.run(arguments, check=True)


def digest(path: Path) -> str:
    """Identify exact artifact bytes before image assembly."""
    return hashlib.sha256(path.read_bytes()).hexdigest()


def controller_socket_group(image: str) -> str:
    """Read the mounted socket's Linux group, including when Docker runs in a VM."""
    return subprocess.check_output(
        [
            "docker",
            "run",
            "--rm",
            "--user",
            f"{os.getuid()}:{os.getgid()}",
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges",
            "--network",
            "none",
            "--read-only",
            "--mount",
            "type=bind,src=/var/run/docker.sock,dst=/run/docker.sock,readonly",
            image,
            "-c",
            "import os, stat; s = os.stat('/run/docker.sock'); "
            "assert stat.S_ISSOCK(s.st_mode), 'Docker control path is not a socket'; "
            "print(s.st_gid)",
        ],
        text=True,
        timeout=60,
    ).strip()


def embedded_build_records(image: str) -> dict[str, Any]:
    """Read the build records a candidate image retains about its own contents."""
    records: dict[str, Any] = json.loads(
        subprocess.check_output(
            [
                "docker",
                "run",
                "--rm",
                "--cap-drop",
                "ALL",
                "--security-opt",
                "no-new-privileges",
                "--network",
                "none",
                "--read-only",
                "--entrypoint",
                "/opt/heartwood/.venv/bin/python",
                image,
                "-I",
                "-c",
                "import json; from pathlib import Path; "
                "root = Path('/opt/heartwood/qualification'); print(json.dumps({"
                "'sdk': json.loads((root / 'build-record.json').read_text()), "
                "'application': "
                "json.loads((root / 'application-build-record.json').read_text())}))",
            ],
            text=True,
            timeout=60,
        )
    )
    return records


def verified_gateway(artifacts: Path) -> tuple[dict[str, Any], dict[str, Any]]:
    """Require gateway artifacts that the current reviewed manifest and builder produced."""
    manifest_path = ROOT / "images/worker/candidate/gateway.json"
    manifest = json.loads(manifest_path.read_text())
    record = json.loads((artifacts / "gateway-build-record.json").read_text())
    if (
        record["manifest_sha256"] != digest(manifest_path)
        or record["builder_sha256"] != digest(ROOT / "deploy/build-worker-candidate.py")
        or record["source_revision"] != manifest["source"]["revision"]
        or record["version"] != manifest["version"]
        or record.get("cli_version") != "openshell " + manifest["version"]
        or record["architecture"] not in {"amd64", "arm64"}
        or set(record["binaries"]) != {"openshell", "openshell-gateway"}
    ):
        raise ValueError("Gateway artifacts do not match the current reviewed manifest")
    for name, expected in record["binaries"].items():
        if Path(name).name != name or digest(artifacts / "bin" / name) != expected:
            raise ValueError("Gateway binary digest mismatch")
    dockerfile = artifacts / "deploy/docker/Dockerfile.gateway"
    prebuilt = (
        artifacts
        / "deploy/docker/.build/prebuilt-binaries"
        / record["architecture"]
        / "openshell-gateway"
    )
    if (
        digest(dockerfile) != record["dockerfile_sha256"]
        or digest(prebuilt) != record["binaries"]["openshell-gateway"]
    ):
        raise ValueError("Gateway packaging inputs differ from their build record")
    return manifest, record


def gateway_image(
    artifacts: Path, manifest: dict[str, Any], record: dict[str, Any], output: Path
) -> str:
    """Package the verified gateway binary with the upstream Dockerfile and return the image."""
    dockerfile = artifacts / "deploy/docker/Dockerfile.gateway"
    prebuilt = (
        artifacts
        / "deploy/docker/.build/prebuilt-binaries"
        / record["architecture"]
        / "openshell-gateway"
    )
    # Artifact services discard execute bits. Normalize a private packaging copy,
    # preserving both the supplied artifacts and the upstream Dockerfile bytes.
    packaging = output / "gateway"
    packaged_binary = packaging / prebuilt.relative_to(artifacts)
    packaged_binary.parent.mkdir(parents=True)
    shutil.copyfile(prebuilt, packaged_binary)
    packaged_binary.chmod(0o555)
    packaged_dockerfile = packaging / dockerfile.relative_to(artifacts)
    shutil.copyfile(dockerfile, packaged_dockerfile)
    if (
        digest(packaged_binary) != record["binaries"]["openshell-gateway"]
        or digest(packaged_dockerfile) != record["dockerfile_sha256"]
    ):
        raise ValueError("Gateway packaging inputs changed during staging")
    run(
        [
            "docker",
            "buildx",
            "build",
            "--load",
            "--file",
            str(packaged_dockerfile),
            "--build-arg",
            "GATEWAY_BASE_IMAGE=" + manifest["images"]["gateway_base"],
            "--iidfile",
            str(output / "gateway-image-id"),
            str(packaging),
        ]
    )
    return (output / "gateway-image-id").read_text().strip()


def build_reference(reference: str, image_id: str, local_tag: str) -> str:
    """Build from a publication pin directly or give a local candidate a build tag."""
    if re.fullmatch(r"[^@]+@sha256:[0-9a-f]{64}", reference):
        return reference
    run(["docker", "tag", image_id, local_tag])
    return local_tag


def timestamp() -> str:
    """Record run boundaries in Coordinated Universal Time."""
    return datetime.now(UTC).isoformat(timespec="seconds")


def qualify(
    worker: str,
    runtime: str,
    artifacts: Path,
    records: Path,
    output: Path,
    *,
    model_profile: Path | None = None,
) -> None:
    """Assemble the trusted controller and retain the installed test outcome."""
    started_at = timestamp()
    invocation = {
        "worker_image": worker,
        "runtime_image": runtime,
        "gateway_artifacts": str(artifacts),
        "records_artifacts": str(records),
        "output": str(output),
        "model_profile": None if model_profile is None else str(model_profile),
    }
    profile = None
    if model_profile is not None:
        from worker_model_profile import QualificationModelProfile

        profile = QualificationModelProfile.load(model_profile)
        if sys.stdin.isatty():
            raise ValueError("Supply the qualification credential through protected stdin")
    source_paths = (
        ROOT / "deploy/qualify-native-worker.py",
        ROOT / "deploy/qualification_evidence.py",
        ROOT / "deploy/worker_model_profile.py",
        ROOT / "deploy/tests/test_worker_model_integration.py",
        ROOT / "deploy/tests/test_worker_native_integration.py",
        ROOT / "deploy/tests/test_worker_external_integration.py",
        ROOT / "deploy/tests/test_worker_pair_integration.py",
        ROOT / "deploy/tests/test_worker_lifecycle_integration.py",
        ROOT / "deploy/tests/external_service_fixture.py",
        ROOT / "deploy/tests/worker_native_fixture.py",
        ROOT / "deploy/tests/worker_telemetry.py",
        ROOT / "deploy/tests/worker_hostile_probe.py",
        ROOT / "deploy/tests/worker_network_probe.py",
        ROOT / "deploy/tests/worker_network_qualification.py",
        ROOT / "images/worker/candidate/symlink-workspace.Dockerfile",
        ROOT / "images/worker/candidate/replacement-worker.Dockerfile",
        ROOT / "images/worker/candidate/controller.Dockerfile",
        ROOT / "deploy/tests/checkpoint_records_integration.py",
        ROOT / "deploy/tests/checkpoint_transport_integration.py",
        ROOT / "packages/audit/tests/tls_fixture.py",
        ROOT / "deploy/build-records-fixture.py",
        ROOT / "images/worker/candidate/records.json",
    )
    artifacts, records, output = artifacts.resolve(), records.resolve(), output.resolve()
    if any("," in str(path) for path in (artifacts, records, output)):
        raise ValueError("Docker paths must not contain commas")
    manifest, record = verified_gateway(artifacts)
    records_manifest_path = ROOT / "images/worker/candidate/records.json"
    records_manifest = json.loads(records_manifest_path.read_text())
    records_build = json.loads((records / "records-build-record.json").read_text())
    if (
        records_build["purpose"] != "qualification-only"
        or records_build["manifest_sha256"] != digest(records_manifest_path)
        or records_build["builder_sha256"] != digest(ROOT / "deploy/build-records-fixture.py")
        or records_build["architecture"] != record["architecture"]
        or records_build["builder_image"] != records_manifest["builder"]
        or records_build["sources"] != records_manifest["sources"]
        or set(records_build["files"])
        != {
            "bin/versitygw",
            "LICENSE.versitygw",
            "NOTICE.versitygw",
            "versitygw-source.tar.gz",
        }
    ):
        raise ValueError("Records artifacts do not match the reviewed build inputs")
    for name, expected in records_build["files"].items():
        if digest(records / name) != expected:
            raise ValueError("Records artifact digest mismatch")
    source_hashes = {str(path.relative_to(ROOT)): digest(path) for path in source_paths}
    release_version = tomllib.loads((ROOT / "VERSION.toml").read_text())["version"]
    source = {
        "commit": subprocess.check_output(
            ["git", "-C", str(ROOT), "rev-parse", "HEAD"], text=True
        ).strip(),
        "tree_clean": not subprocess.check_output(
            ["git", "-C", str(ROOT), "status", "--porcelain"], text=True
        ).strip(),
    }
    image_ids, image_sources = {}, {}
    for name, image in (("worker", worker), ("runtime", runtime)):
        inspected = json.loads(subprocess.check_output(["docker", "image", "inspect", image]))[0]
        image_ids[name] = inspected["Id"]
        image_sources[name] = image_source(inspected, embedded_build_records(inspected["Id"]))
    host = json.loads(
        subprocess.check_output(
            [
                "docker",
                "info",
                "--format",
                '{"kernel":{{json .KernelVersion}},"os":{{json .OSType}},'
                '"architecture":{{json .Architecture}},"docker_version":{{json .ServerVersion}}}',
            ],
            text=True,
        )
    )
    if set(host) != {"kernel", "os", "architecture", "docker_version"} or not all(
        isinstance(value, str) and value for value in host.values()
    ):
        raise ValueError("Docker host identity is incomplete")
    output.mkdir(parents=True, exist_ok=False, mode=0o700)
    image_ids["gateway"] = gateway_image(artifacts, manifest, record, output)
    name = "hw-controller-" + uuid4().hex[:12]
    runtime_tag = build_reference(runtime, image_ids["runtime"], name + ":runtime")
    worker_tag = build_reference(worker, image_ids["worker"], name + ":worker")
    run(
        [
            "docker",
            "buildx",
            "build",
            "--load",
            "--network",
            "none",
            "--file",
            str(ROOT / "images/worker/candidate/symlink-workspace.Dockerfile"),
            "--build-arg",
            "WORKER_IMAGE=" + worker_tag,
            "--iidfile",
            str(output / "symlink-workspace-image-id"),
            str(ROOT),
        ]
    )
    image_ids["symlink_workspace"] = (output / "symlink-workspace-image-id").read_text().strip()
    run(
        [
            "docker",
            "buildx",
            "build",
            "--load",
            "--network",
            "none",
            "--file",
            str(ROOT / "images/worker/candidate/replacement-worker.Dockerfile"),
            "--build-arg",
            "WORKER_IMAGE=" + worker_tag,
            "--iidfile",
            str(output / "replacement-worker-image-id"),
            str(ROOT / "images/worker/candidate"),
        ]
    )
    image_ids["replacement_worker"] = (output / "replacement-worker-image-id").read_text().strip()
    # Keep the alias with the retained images; removing its last tag could delete an input image.
    run(
        [
            "docker",
            "buildx",
            "build",
            "--load",
            "--file",
            str(ROOT / "images/worker/candidate/controller.Dockerfile"),
            "--build-arg",
            "RUNTIME_IMAGE=" + runtime_tag,
            "--build-arg",
            "DOCKER_CLIENT_IMAGE=" + manifest["images"]["docker_client"],
            "--build-context",
            "worker-qualification-tools=" + str(artifacts),
            "--build-context",
            "records-qualification-tools=" + str(records),
            "--build-context",
            "records-tls-fixture=" + str(ROOT / "packages/audit/tests"),
            "--iidfile",
            str(output / "controller-image-id"),
            str(ROOT),
        ]
    )
    image_ids["controller"] = (output / "controller-image-id").read_text().strip()
    socket_group = controller_socket_group(image_ids["controller"])
    if not socket_group.isdecimal():
        raise ValueError("Docker socket group is not a numeric Linux group identifier")
    network = name + "-network"
    subnet_id = uuid4().hex[:10]
    subnet = f"fd{subnet_id[:2]}:{subnet_id[2:6]}:{subnet_id[6:]}:1::/64"
    arguments = [
        "docker",
        "run",
        "--rm",
        "--name",
        name,
        "--label",
        "heartwood-qualification-owner=" + name,
        "--user",
        f"{os.getuid()}:{os.getgid()}",
        "--group-add",
        socket_group,
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges",
        "--read-only",
        "--pids-limit",
        "512",
        "--memory",
        "3g",
        "--network",
        "bridge",
        "--mount",
        f"type=bind,src={output},dst={output}",
        "--mount",
        "type=bind,src=/var/run/docker.sock,dst=/run/docker.sock",
        "--tmpfs",
        "/tmp:rw,nosuid,nodev",
        "--workdir",
        str(output),
    ]
    environment = {
        "HW_CONTROLLER_NAME": name,
        "HW_CONTROLLER_IMAGE": image_ids["controller"],
        "HW_QUALIFICATION_NETWORK": network,
        "HW_WORKER_IMAGE": image_ids["worker"],
        "HW_SYMLINK_WORKSPACE_IMAGE": image_ids["symlink_workspace"],
        "HW_REPLACEMENT_WORKER_IMAGE": image_ids["replacement_worker"],
        "HW_GATEWAY_IMAGE": image_ids["gateway"],
        "HW_QUALIFICATION_OUTPUT": str(output),
        "OPENHANDS_SUPPRESS_BANNER": "1",
        "LITELLM_LOCAL_MODEL_COST_MAP": "True",
    }
    if profile is not None:
        execution = uuid4().hex
        if "GITHUB_RUN_ID" in os.environ:
            execution = (
                f"{os.environ['GITHUB_RUN_ID']}.{os.environ['GITHUB_RUN_ATTEMPT']}.{execution}"
            )
        environment["HW_QUALIFICATION_EXECUTION_ID"] = execution
        profile_path = output / "requested-model-profile.json"
        profile_path.write_text(json.dumps(profile.mapping(), indent=2) + "\n")
        profile_path.chmod(0o600)
        environment["HW_MODEL_QUALIFICATION_PROFILE"] = str(profile_path)
    # Check the operator transport before creating fixtures. Retain Docker's own
    # diagnosis rather than hiding it in several identical fixture exceptions.
    with (output / "controller-preflight.log").open("w") as log:
        log.write(f"Supplementary Docker socket group: {socket_group}\n")
        log.flush()
        subprocess.run(
            [
                *arguments,
                "--entrypoint",
                "/usr/local/bin/docker",
                image_ids["controller"],
                "version",
                "--format",
                "{{.Server.Version}}",
            ],
            stdout=log,
            stderr=subprocess.STDOUT,
            check=True,
            timeout=60,
        )
    if profile is not None:
        arguments.append("--interactive")
    for key, value in environment.items():
        arguments.extend(["--env", f"{key}={value}"])
    arguments.extend(
        [
            image_ids["controller"],
            "-m",
            "pytest",
            "-o",
            "addopts=",
            "-o",
            "pythonpath=/opt/qualification",
            "-p",
            "no:cacheprovider",
            "-v",
            "--junitxml=" + str(output / "junit.xml"),
            *(
                ["-s", "--tb=short", "/opt/qualification/tests/test_worker_model_integration.py"]
                if profile is not None
                else [
                    "/opt/qualification/tests/test_worker_native_integration.py",
                    "/opt/qualification/tests/test_worker_external_integration.py",
                    "/opt/qualification/tests/test_worker_pair_integration.py",
                    "/opt/qualification/tests/test_worker_lifecycle_integration.py",
                ]
            ),
        ]
    )
    run(
        [
            "docker",
            "network",
            "create",
            "--driver",
            "bridge",
            "--ipv6",
            "--subnet",
            subnet,
            "--label",
            "heartwood-qualification-owner=" + name,
            network,
        ]
    )
    try:
        with (output / "qualification.log").open("w") as log:
            result = subprocess.run(
                arguments,
                stdin=sys.stdin if profile is not None else subprocess.DEVNULL,
                stdout=log,
                stderr=subprocess.STDOUT,
            )
    finally:
        observed = json.loads(subprocess.check_output(["docker", "network", "inspect", network]))[0]
        if observed["Labels"].get("heartwood-qualification-owner") != name:
            raise RuntimeError("Refusing cleanup of a network with changed ownership")
        retained = bool(observed["Containers"])
        if not retained:
            run(["docker", "network", "rm", network])
        (output / "network.json").write_text(
            json.dumps(
                {
                    "id": observed["Id"],
                    "name": network,
                    "ipv6_subnet": subnet,
                    "retained_for_attached_resources": retained,
                },
                indent=2,
            )
            + "\n"
        )
    sources_unchanged = source_hashes == {
        str(path.relative_to(ROOT)): digest(path) for path in source_paths
    }
    evidence: dict[str, Any] = {
        "qualification_kind": "capable-model-native" if profile else "synthetic-native",
        "release_version": release_version,
        "source": source,
        **({"execution_id": environment["HW_QUALIFICATION_EXECUTION_ID"]} if profile else {}),
        "started_at": started_at,
        "finished_at": timestamp(),
        "invocation": invocation,
        "requested_model_profile": profile.mapping() if profile else None,
        "host": host,
        "controller_socket_group": socket_group,
        "qualification_sources": source_hashes,
        "qualification_sources_unchanged": sources_unchanged,
        "images": image_ids,
        "image_sources": image_sources,
        "gateway_build": record,
        "records_build": records_build,
        "returncode": result.returncode,
        "network_retained": retained,
        "cases": cases(output / "junit.xml"),
        "records_service": records_service(output),
        "sensitive_data_ready": False,
    }
    evidence["failures"] = failures(evidence)
    evidence["passed"] = not evidence["failures"]
    (output / MANIFEST).write_text(json.dumps(evidence, indent=2) + "\n")
    (output / DRILLS).write_text(json.dumps(drill_results(output), indent=2) + "\n")
    write_checksums(output)
    if evidence["failures"]:
        raise RuntimeError(
            "Native qualification failed: "
            + "; ".join(evidence["failures"])
            + "; inspect qualification.log and junit.xml"
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--worker-image", required=True)
    parser.add_argument("--runtime-image", required=True)
    parser.add_argument("--gateway-artifacts", required=True, type=Path)
    parser.add_argument("--records-artifacts", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument(
        "--model-profile",
        type=Path,
        help="Run explicit capable-model qualification; supply its credential through stdin",
    )
    args = parser.parse_args()
    qualify(
        args.worker_image,
        args.runtime_image,
        args.gateway_artifacts,
        args.records_artifacts,
        args.output,
        model_profile=args.model_profile,
    )
