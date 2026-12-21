# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""Publish the platform images of one commit and pin them in chart values.

``build`` builds the worker, runtime and hosted gateway images with
``images/worker/build-candidate-images.sh``, packages the sandbox gateway image from a
verified gateway build, and builds the platform services, Funnel, LiteLLM and deployment
images, each as ``heartwood-<name>:publish``. The deployment image runs the rollout of
the commit's chart in a cluster; no chart value names it.
It needs no registry credential.
``push`` pushes each image to ``REGISTRY/heartwood-<name>:sha-<commit>``, refuses to
replace a tag that already exists, and writes a record with the digest of each push.
``values`` verifies the attestations of a record and of each image in it with
``gh attestation verify`` and writes chart values that pin the images by digest and name
the commit in ``deployment.commit``, which the console reports.

A record of images published from main has no ``source_ref`` field. A record of images
published from another branch names that branch's ref in ``source_ref``. ``push`` and
``values`` take the ref with ``--source-ref``, which defaults to main, and ``values``,
``read_record`` and ``parse_record`` accept a record only from the ref they are given.

Usage: publish_images.py build --commit COMMIT --wheels DIRECTORY
           --gateway-artifacts DIRECTORY --output BUILD
       publish_images.py push BUILD --registry REGISTRY --output RECORD [--source-ref REF]
       publish_images.py values RECORD [--output VALUES] [--repository OWNER/NAME]
           [--source-ref REF]
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import re
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

# The repository root. A copy of this file outside the repository, such as the one that the
# deployment function carries for the checks of a record, lies less deep and builds nothing.
_PATH = Path(__file__).resolve()
ROOT = _PATH.parents[2] if len(_PATH.parents) > 2 else _PATH.parent
VALUES = ROOT / "reference-platform/chart/heartwood-platform/values-published.yaml"
WORKFLOW = ".github/workflows/native-qualification.yml"
MAIN = "refs/heads/main"
# The image of the rollout Job, which runs outside the chart's release.
DEPLOYMENT = "deployment"
IMAGES = (
    "worker",
    "runtime",
    "hosted-gateway",
    "sandbox-gateway",
    "platform-services",
    "funnel",
    "litellm",
    DEPLOYMENT,
)
_COMMIT = re.compile(r"[0-9a-f]{40}")
_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
_REGISTRY = re.compile(r"[a-z0-9]+([.-][a-z0-9]+)*(:[0-9]+)?(/[a-z0-9]+([._-][a-z0-9]+)*)+")
_PYTHON = "/opt/heartwood/.venv/bin/python"
_PUSHED = re.compile(r"digest: (sha256:[0-9a-f]{64}) ")
_BRANCH = re.compile(r"refs/heads/[A-Za-z0-9._-]+(/[A-Za-z0-9._-]+)*")
_HEADER = """\
# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

# Images that the Native Qualification workflow published for commit {commit}, pinned by
# digest. reference-platform/tools/publish_images.py values wrote this file from that
# run's record after it verified the attestations of the record and of each image.
"""
_BRANCH_HEADER = """\
# The images were published from {source_ref} for tests of that branch.
# Release workflows accept only images published from main.
"""


class RecordError(Exception):
    """A record of published images is incomplete or malformed."""


def source_ref(ref: str) -> str:
    """Return a branch ref that images may be published from, or raise RecordError."""
    if not _BRANCH.fullmatch(ref) or ".." in ref:
        raise RecordError(f"{ref} is not the ref of a branch")
    return ref


def _output(arguments: list[str]) -> str:
    return subprocess.run(arguments, check=True, capture_output=True, text=True).stdout


def _run(arguments: list[str]) -> None:
    subprocess.run(arguments, check=True)


def _native() -> Any:  # noqa: ANN401
    """Load the Docker qualification's runner, which owns the gateway packaging."""
    specification = importlib.util.spec_from_file_location(
        "native_qualification", ROOT / "deploy/qualify-native-worker.py"
    )
    assert specification is not None
    assert specification.loader is not None
    module = importlib.util.module_from_spec(specification)
    # The runner imports its sibling modules in deploy/.
    if str(ROOT / "deploy") not in sys.path:
        sys.path.insert(0, str(ROOT / "deploy"))
    specification.loader.exec_module(module)
    return module


def _services_image(artifacts: Path, record: dict[str, Any], tag: str) -> None:
    _run(
        [
            "docker",
            "build",
            "--platform",
            f"linux/{record['architecture']}",
            "--build-context",
            f"openshell-cli={artifacts.resolve() / 'bin'}",
            "--build-arg",
            f"OPENSHELL_CLI_SHA256={record['binaries']['openshell']}",
            "--file",
            str(ROOT / "reference-platform/services/Dockerfile"),
            "--tag",
            tag,
            str(ROOT),
        ]
    )


def build_services(arguments: argparse.Namespace) -> None:
    """Build the services image with the CLI from a verified gateway candidate."""
    _, record = _native().verified_gateway(arguments.gateway_artifacts)
    _services_image(arguments.gateway_artifacts, record, arguments.tag)


def build_images(wheels: Path, artifacts: Path, commit: str, work: Path) -> None:
    """Build every image of the commit as heartwood-<name>:publish."""
    _run(
        [
            "bash",
            str(ROOT / "images/worker/build-candidate-images.sh"),
            str(wheels),
            commit,
            "publish",
        ]
    )
    native = _native()
    manifest, record = native.verified_gateway(artifacts.resolve())
    gateway = native.gateway_image(artifacts.resolve(), manifest, record, work)
    _run(["docker", "tag", gateway, "heartwood-sandbox-gateway:publish"])
    _services_image(artifacts, record, "heartwood-platform-services:publish")
    funnel = work / "funnel"
    _run(
        [
            sys.executable,
            str(ROOT / "reference-platform/tools/prepare_funnel.py"),
            str(funnel),
            "--image",
            "heartwood-funnel:publish",
        ]
    )
    _run(
        [
            "docker",
            "build",
            "--tag",
            "heartwood-litellm:publish",
            str(ROOT / "reference-platform/images/litellm"),
        ]
    )
    _run(
        [
            "docker",
            "build",
            "--file",
            str(ROOT / "reference-platform/images/deployment/Dockerfile"),
            "--tag",
            "heartwood-deployment:publish",
            str(ROOT),
        ]
    )


def interpreter(worker: str) -> str:
    """Return the resolved path of the worker image's interpreter."""
    return _output(
        [
            "docker",
            "run",
            "--rm",
            "--network",
            "none",
            "--read-only",
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges",
            "--entrypoint",
            _PYTHON,
            worker,
            "-I",
            "-c",
            "from pathlib import Path;import sys;print(Path(sys.executable).resolve())",
        ]
    ).strip()


def _registry_digest(reference: str) -> str | None:
    """Return the digest the registry serves for a reference, or None when it has none."""
    result = subprocess.run(
        ["docker", "buildx", "imagetools", "inspect", reference],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        # Only an answer that the tag does not exist counts as absent; any other failure,
        # such as a refused credential or an unreachable registry, stops the publication.
        answer = result.stderr.lower()
        if "not found" in answer or "name_unknown" in answer or "manifest_unknown" in answer:
            return None
        raise RecordError(f"the registry could not be read for {reference}: {result.stderr}")
    for line in result.stdout.splitlines():
        field, _, value = line.partition(":")
        if field == "Digest":
            return value.strip()
    raise RecordError(f"the registry named no digest for {reference}")


def _push_image(local: str, reference: str) -> str:
    """Push a local image, retrying a missing blob while its tag is still absent."""
    _run(["docker", "tag", local, reference])
    for retry_delay in (2, 4, 0):
        result = subprocess.run(["docker", "push", reference], capture_output=True, text=True)
        print(result.stdout, end="")
        if result.returncode == 0:
            break
        error = result.stderr.strip()
        if not retry_delay or error.lower() != "unknown blob":
            raise RecordError(f"the push of {reference} failed: {error}")
        time.sleep(retry_delay)
        if _registry_digest(reference) is not None:
            raise RecordError(
                f"{reference} exists after an unsuccessful push; refusing to replace it"
            )
        print(f"Retrying {reference} after the registry reported an unknown blob.", flush=True)
    pushed = _PUSHED.findall(result.stdout)
    if not pushed:
        raise RecordError(f"the push of {reference} reported no digest")
    return str(pushed[-1])


def push(
    registry: str,
    commit: str,
    digest_of: Callable[[str], str | None] = _registry_digest,
    push_image: Callable[[str, str], str] = _push_image,
) -> dict[str, dict[str, str]]:
    """Push each image under its commit tag and return the digest of each push."""
    tag = f"sha-{commit}"
    targets = {name: f"{registry}/heartwood-{name}" for name in IMAGES}
    # The tool writes a commit's tags once. After a partial publication the commit stays
    # unpublished, and the next commit publishes its own images.
    existing = [name for name in IMAGES if digest_of(f"{targets[name]}:{tag}") is not None]
    if existing:
        raise RecordError(f"{tag} already exists for {', '.join(existing)}")
    published = {}
    for name in IMAGES:
        reference = f"{targets[name]}:{tag}"
        digest = push_image(f"heartwood-{name}:publish", reference)
        # A tag that another writer moved meanwhile no longer names this push.
        if not _DIGEST.fullmatch(digest) or digest_of(reference) != digest:
            raise RecordError(f"{reference} does not resolve to the pushed digest {digest}")
        published[name] = {"repository": targets[name], "tag": tag, "digest": digest}
    return published


def build(arguments: argparse.Namespace) -> None:
    """Build the images of the checked-out commit and record what the push needs."""
    commit = arguments.commit
    if not _COMMIT.fullmatch(commit):
        raise RecordError("the commit is a full SHA-1")
    if _output(["git", "-C", str(ROOT), "rev-parse", "HEAD"]).strip() != commit:
        raise RecordError(f"the checkout is not commit {commit}")
    if subprocess.run(["git", "-C", str(ROOT), "diff", "--quiet", "HEAD"]).returncode != 0:
        raise RecordError("the checkout has changes to tracked files")
    with TemporaryDirectory() as work:
        build_images(arguments.wheels, arguments.gateway_artifacts, commit, Path(work))
    built = {"commit": commit, "worker_interpreter": interpreter("heartwood-worker:publish")}
    arguments.output.write_text(json.dumps(built, indent=2) + "\n", encoding="utf-8")


def publish(arguments: argparse.Namespace) -> None:
    """Push the built images and write the record of their digests."""
    built = json.loads(arguments.build.read_text(encoding="utf-8"))
    commit, registry = built["commit"], arguments.registry
    if not _COMMIT.fullmatch(commit) or not _REGISTRY.fullmatch(registry):
        raise RecordError("the commit is a full SHA-1 and the registry a lowercase repository path")
    ref = source_ref(arguments.source_ref)
    record = {
        "commit": commit,
        "images": push(registry, commit),
        "worker_interpreter": built["worker_interpreter"],
    }
    if ref != MAIN:
        record["source_ref"] = ref
    arguments.output.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
    read_record(arguments.output, ref)


def read_record(path: Path, ref: str = MAIN) -> dict[str, Any]:
    """Read a record of images published from a ref and require each by its commit tag's digest.

    A record from main has no source_ref field, so a record from another branch is
    accepted only by a call that names that branch.
    """
    return parse_record(path.read_text(encoding="utf-8"), ref)


def parse_record(text: str | bytes, ref: str = MAIN) -> dict[str, Any]:
    """Check the text of a record as read_record checks a record file, and return the record."""
    ref = source_ref(ref)
    record = json.loads(text)
    required = {"commit", "images", "worker_interpreter"}
    if not isinstance(record, dict) or not required <= set(record) <= {*required, "source_ref"}:
        raise RecordError(
            "the record has other fields than commit, images, source_ref and worker_interpreter"
        )
    if record.get("source_ref") == MAIN:
        raise RecordError("a record from main has no source_ref")
    recorded = record.get("source_ref", MAIN)
    if recorded != ref:
        raise RecordError(
            f"the record is from {recorded}, and only a record from {ref} is accepted"
        )
    commit, images = record["commit"], record["images"]
    if not isinstance(commit, str) or not _COMMIT.fullmatch(commit):
        raise RecordError("the record's commit is not a full SHA-1")
    if not isinstance(images, dict) or set(images) != set(IMAGES):
        raise RecordError(f"the record names other images than {', '.join(IMAGES)}")
    for name, image in images.items():
        if (
            not isinstance(image, dict)
            or set(image) != {"repository", "tag", "digest"}
            or not _REGISTRY.fullmatch(str(image["repository"]))
            or not str(image["repository"]).endswith(f"/heartwood-{name}")
            or image["tag"] != f"sha-{commit}"
            or not _DIGEST.fullmatch(str(image["digest"]))
        ):
            raise RecordError(
                f"the record's {name} image is not a repository, commit tag and digest"
            )
    binary = record["worker_interpreter"]
    if not isinstance(binary, str) or not binary.startswith("/") or "\n" in binary:
        raise RecordError("the record's worker_interpreter is not an absolute path")
    return record


def verify_attestation(subject: str, repository: str, commit: str, ref: str) -> None:
    """Require a provenance attestation of a subject by the run of a commit on a branch."""
    _run(
        [
            "gh",
            "attestation",
            "verify",
            subject,
            "--repo",
            repository,
            "--signer-workflow",
            f"{repository}/{WORKFLOW}",
            "--source-ref",
            ref,
            "--source-digest",
            commit,
        ]
    )


def chart_pins(record: dict[str, Any]) -> dict[str, str]:
    """Return each chart value that a record sets, by the value's dotted name.

    The values pin each image of the chart by digest and name the record's commit in
    deployment.commit.
    """
    pinned = {
        name: f"{image['repository']}@{image['digest']}" for name, image in record["images"].items()
    }
    return {
        "images.platformServices": pinned["platform-services"],
        "images.openshellGateway": pinned["sandbox-gateway"],
        "images.hostedGateway": pinned["hosted-gateway"],
        "images.modelRuntime": pinned["runtime"],
        "images.funnel": pinned["funnel"],
        "images.litellm": pinned["litellm"],
        "control.worker.image": pinned["worker"],
        "deployment.commit": record["commit"],
    }


def values(record: dict[str, Any]) -> str:
    """Return chart values that pin every image of a record by digest and name its commit."""
    pins = chart_pins(record)
    header = _HEADER.format(commit=record["commit"])
    if "source_ref" in record:
        header += _BRANCH_HEADER.format(source_ref=record["source_ref"])
    return header + "\n".join(
        [
            "images:",
            *(
                f"  {name.removeprefix('images.')}: {reference}"
                for name, reference in pins.items()
                if name.startswith("images.")
            ),
            "control:",
            "  worker:",
            f"    image: {pins['control.worker.image']}",
            "  modelRoute:",
            "    binaries:",
            f"      - {json.dumps(record['worker_interpreter'])}",
            "sessions:",
            "  stagingImages:",
            f"    - {pins['control.worker.image']}",
            "deployment:",
            # Quoted, because a commit of digits alone would be read as a number.
            f"  commit: {json.dumps(pins['deployment.commit'])}",
            "",
        ]
    )


def pin(
    arguments: argparse.Namespace,
    verify: Callable[[str, str, str, str], None] = verify_attestation,
) -> None:
    """Verify a record and each image in it and write the chart values that pin them."""
    ref = source_ref(arguments.source_ref)
    # The chart's values file pins only images published from main.
    if ref != MAIN and VALUES.parent in arguments.output.resolve().parents:
        raise RecordError(f"write the values of {ref} to a file outside the chart with --output")
    record = read_record(arguments.record, ref)
    # Verification is by digest, so the repositories are bound to the attesting owner here.
    owner = arguments.repository.partition("/")[0].lower()
    for name, image in record["images"].items():
        if image["repository"] != f"ghcr.io/{owner}/heartwood-{name}":
            raise RecordError(f"the record's {name} image is not under ghcr.io/{owner}")
    # The record's attestation covers the worker's interpreter, which no image attests.
    verify(str(arguments.record), arguments.repository, record["commit"], ref)
    for image in record["images"].values():
        reference = f"oci://{image['repository']}@{image['digest']}"
        verify(reference, arguments.repository, record["commit"], ref)
    arguments.output.write_text(values(record), encoding="utf-8")


def main() -> int:
    """Run the command named on the command line."""
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    services = commands.add_parser("build-services", help=build_services.__doc__)
    services.add_argument("--gateway-artifacts", required=True, type=Path)
    services.add_argument("--tag", required=True)
    built = commands.add_parser("build", help=build.__doc__)
    built.add_argument("--commit", required=True)
    built.add_argument("--wheels", required=True, type=Path)
    built.add_argument("--gateway-artifacts", required=True, type=Path)
    built.add_argument("--output", required=True, type=Path)
    pushed = commands.add_parser("push", help=publish.__doc__)
    pushed.add_argument("build", type=Path)
    pushed.add_argument("--registry", required=True, help="such as ghcr.io/OWNER")
    pushed.add_argument("--output", required=True, type=Path)
    pushed.add_argument("--source-ref", default=MAIN, help="the branch the images are from")
    pinned = commands.add_parser("values", help=pin.__doc__)
    pinned.add_argument("record", type=Path)
    pinned.add_argument("--output", type=Path, default=VALUES)
    pinned.add_argument("--repository", default="SchmiedmayerLab/heartwood")
    pinned.add_argument("--source-ref", default=MAIN, help="the branch the images are from")
    arguments = parser.parse_args()
    try:
        {"build": build, "build-services": build_services, "push": publish, "values": pin}[
            arguments.command
        ](arguments)
    except (RecordError, ValueError, subprocess.CalledProcessError) as error:
        print(f"publish_images: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
