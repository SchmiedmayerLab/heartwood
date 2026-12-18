# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

# ruff: noqa: E501

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import re
import subprocess
import sys
import tomllib
from pathlib import Path
from types import ModuleType
from typing import Any, cast

import pytest


def _workflow(path: str) -> dict[str, Any]:
    yaml = importlib.import_module("yaml")
    document = yaml.load(
        Path(path).read_text(encoding="utf-8"),
        Loader=yaml.BaseLoader,
    )
    assert isinstance(document, dict)
    return cast(dict[str, Any], document)


def _release_verifier() -> ModuleType:
    path = Path("deploy/verify_release_candidate.py")
    spec = importlib.util.spec_from_file_location("verify_release_candidate", path)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _declared_version() -> str:
    metadata = tomllib.loads(Path("VERSION.toml").read_text(encoding="utf-8"))
    version = metadata.get("version")
    assert isinstance(version, str)
    return version


@pytest.mark.parametrize(
    "version",
    [
        "0.1.0",
        "1.0.0",
        "0.2.0-beta.1",
        "2.3.4-rc.1",
        "2.3.4+build.7",
        "2.3.4-rc.1+build.7",
    ],
)
def test_release_versions_accept_strict_semver(version: str) -> None:
    assert _release_verifier().valid_semver(version)


@pytest.mark.parametrize(
    "version",
    ["v1.0.0", "01.0.0", "1.01.0", "1.0.01", "1.0", "1.0.0-01", "edge", ""],
)
def test_release_versions_reject_non_semver(version: str) -> None:
    assert not _release_verifier().valid_semver(version)


@pytest.mark.parametrize(
    ("version", "expected"),
    [
        ("0.2.0", False),
        ("0.2.0+build.7", False),
        ("0.2.0-alpha.1", True),
        ("0.2.0-beta.1", True),
        ("0.2.0-rc.1+build.7", True),
        ("0.2.0-preview.1", True),
    ],
)
def test_release_versions_classify_every_semver_prerelease(version: str, expected: bool) -> None:
    assert _release_verifier().is_prerelease(version) is expected


@pytest.mark.parametrize(
    ("version", "expected"),
    [
        ("0.2.0", "0.2.0"),
        ("0.2.0-alpha.1", "0.2.0a1"),
        ("0.2.0-beta.1", "0.2.0b1"),
        ("0.2.0-preview.1", "0.2.0rc1"),
        ("0.2.0-rc.1", "0.2.0rc1"),
        ("0.2.0-dev.1", "0.2.0.dev1"),
        ("0.2.0-beta.1+BUILD-07", "0.2.0b1+build.7"),
    ],
)
def test_release_versions_map_to_canonical_python_metadata(version: str, expected: str) -> None:
    assert _release_verifier().python_package_version(version) == expected


def test_release_versions_reject_unrepresentable_python_prerelease() -> None:
    with pytest.raises(ValueError, match="Python packages support prerelease identifiers"):
        _release_verifier().python_package_version("0.2.0-canary.1")


@pytest.mark.parametrize(
    ("version", "expected"),
    [("0.2.0", "false\n"), ("0.2.0-beta.1", "true\n")],
)
def test_release_prerelease_output_is_workflow_safe(version: str, expected: str) -> None:
    result = subprocess.run(
        [
            sys.executable,
            "deploy/verify_release_candidate.py",
            "--version",
            version,
            "--print-prerelease",
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    assert result.stdout == expected
    assert result.stderr == ""


def test_release_source_versions_match_candidate() -> None:
    assert _release_verifier().source_version_errors(Path.cwd(), _declared_version()) == []


def test_every_checkout_initializes_the_pinned_skill_source() -> None:
    checkouts = 0
    for workflow_path in sorted(Path(".github/workflows").glob("*.yml")):
        workflow = _workflow(str(workflow_path))
        for job in cast(dict[str, Any], workflow.get("jobs", {})).values():
            if not isinstance(job, dict):
                continue
            for step in job.get("steps", []):
                if not isinstance(step, dict) or not str(step.get("uses", "")).startswith(
                    "actions/checkout@"
                ):
                    continue
                checkouts += 1
                options = step.get("with", {})
                assert isinstance(options, dict)
                assert options.get("submodules") == "true", workflow_path
    assert checkouts > 0

    validation = Path(".github/workflows/validate.yml").read_text(encoding="utf-8")
    assert "Verify Curated Skill Source" in validation
    assert "https://github.com/SchmiedmayerLab/heartwood-skills.git" in validation


def test_release_source_versions_reject_other_candidate() -> None:
    errors = _release_verifier().source_version_errors(Path.cwd(), "999.999.999")
    assert errors
    assert f"packages/cli/pyproject.toml: {_declared_version()}" in errors
    assert f"reference-platform/services/pyproject.toml: {_declared_version()}" in errors
    assert any(
        error.startswith("reference-platform/services/uv.lock:heartwood-schemas: ")
        for error in errors
    )


def test_current_release_guides_match_declared_version() -> None:
    assert _release_verifier().source_version_errors(Path.cwd(), _declared_version()) == []


def test_python_packages_publish_pep_561_markers() -> None:
    for package_metadata in Path("packages").glob("*/pyproject.toml"):
        namespace_root = package_metadata.parent / "src" / "heartwood"
        modules = [
            path
            for path in namespace_root.iterdir()
            if path.is_dir() and path.name != "__pycache__"
        ]
        assert modules, package_metadata.parent
        assert all((module / "py.typed").is_file() for module in modules), package_metadata.parent


def test_support_policies_define_current_ownership() -> None:
    support = Path("documentation/operate/support.md").read_text(encoding="utf-8")
    releases = Path("documentation/contribute/releases.md").read_text(encoding="utf-8")
    navigation = Path("zensical.toml").read_text(encoding="utf-8")

    assert "latest stable release is the maintained release line" in support
    assert "Before `1.0.0`" in support
    assert "Repository `CODEOWNERS` identifies the current maintainer" in support
    assert "configured `release` environment requires explicit maintainer approval" in support
    assert "protected `release` environment is the release-authority boundary" in releases
    assert '"Support and Compatibility" = "operate/support.md"' in navigation


def test_prerelease_sources_use_semver_and_python_lock_uses_pep440(
    tmp_path: Path,
) -> None:
    version = "0.2.0-beta.1"
    (tmp_path / "VERSION.toml").write_text(f'version = "{version}"\n', encoding="utf-8")
    (tmp_path / "docker-bake.hcl").write_text(
        f'variable "HEARTWOOD_VERSION" {{\n  default = "{version}"\n}}\n',
        encoding="utf-8",
    )
    python_package = tmp_path / "packages" / "cli"
    python_module = python_package / "src" / "heartwood" / "cli"
    python_module.mkdir(parents=True)
    (python_package / "pyproject.toml").write_text(
        f'[project]\nname = "heartwood-cli"\nversion = "{version}"\n',
        encoding="utf-8",
    )
    (python_module / "__init__.py").write_text(f'__version__ = "{version}"\n', encoding="utf-8")
    web_package = tmp_path / "packages" / "webui"
    web_package.mkdir(parents=True)
    (web_package / "package.json").write_text(f'{{"version": "{version}"}}\n', encoding="utf-8")
    (web_package / "package-lock.json").write_text(
        f'{{"version": "{version}", "packages": {{"": {{"version": "{version}"}}}}}}\n',
        encoding="utf-8",
    )
    (tmp_path / "uv.lock").write_text(
        "\n".join(
            (
                "[[package]]",
                'name = "heartwood-cli"',
                'version = "0.2.0b1"',
                "",
                "[[package]]",
                'name = "heartwood-skill-catalog"',
                'version = "0.1.0"',
                "",
            )
        ),
        encoding="utf-8",
    )
    documentation = {
        "platforms/containers.md": "\n".join(
            (
                f"heartwood:{version}",
                f"heartwood:{version}-gpu-nvidia",
                f"heartwood:{version}-terra",
                f"heartwood:{version}-terra-gpu-nvidia",
            )
        ),
        "platforms/carina.md": f"releases/download/{version}/heartwood-installer",
        "platforms/native-linux.md": f"releases/download/{version}/heartwood-installer",
        "platforms/terra.md": (f"heartwood:{version}-terra\nheartwood:{version}-terra-gpu-nvidia"),
        "models/offline.md": f"heartwood:{version}",
        "contribute/releases.md": version,
    }
    docs = tmp_path / "documentation"
    for name, content in documentation.items():
        path = docs / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    (tmp_path / "README.md").write_text(f"heartwood:{version}\n", encoding="utf-8")

    assert _release_verifier().source_version_errors(tmp_path, version) == []


def test_main_validation_owns_release_readiness_dependencies() -> None:
    workflow = Path(".github/workflows/main-validation.yml").read_text(encoding="utf-8")
    pull_request_workflow = Path(".github/workflows/pull-request-validation.yml").read_text(
        encoding="utf-8"
    )
    dependency_review = Path(".github/workflows/dependency-review.yml").read_text(encoding="utf-8")
    called_workflows = {
        "capable-model": "capable-model.yml",
        "containers": "container-image.yml",
        "documentation": "documentation.yml",
        "secrets": "gitleaks.yml",
        "gpu-containers": "gpu-container-image.yml",
        "native-assets": "native-release.yml",
        "python": "python.yml",
        "reference-platform": "reference-platform.yml",
        "validation": "validate.yml",
        "web-ui": "web-ui.yml",
    }
    for called_workflow in called_workflows.values():
        assert f"uses: ./.github/workflows/{called_workflow}" in workflow
        component = Path(f".github/workflows/{called_workflow}").read_text(encoding="utf-8")
        assert "  workflow_call:" in component
        assert "  push:" not in component
        assert "  pull_request:" not in component
        workflow_header = component.split("jobs:", maxsplit=1)[0]
        if "concurrency:" in workflow_header:
            assert "${{ github.workflow }}-${{ github.ref }}" in workflow_header
    readiness = workflow.split("  release-ready:\n", maxsplit=1)[1]
    assert "name: Release Candidate Ready" in readiness
    for job_id in called_workflows:
        assert f"      - {job_id}" in readiness
    assert 'to_entries | all(.value.result == "success")' in readiness
    assert "group: main-validation-${{ github.ref }}" in workflow
    assert "  pull_request:" not in workflow
    assert "cancel-in-progress: true" in workflow
    assert "  pull_request:" in pull_request_workflow
    assert "  push:" not in pull_request_workflow
    assert "name: Release Candidate Ready" in pull_request_workflow
    assert "uses: ./.github/workflows/codeql.yml" not in pull_request_workflow
    assert "uses: ./.github/workflows/container-image.yml" not in pull_request_workflow
    assert "uses: ./.github/workflows/capable-model.yml" in pull_request_workflow
    assert "uses: ./.github/workflows/gpu-container-pr-validation.yml" in pull_request_workflow
    assert 'to_entries | all(.value.result == "success")' in pull_request_workflow
    assert '.result == "skipped"' not in pull_request_workflow
    assert "group: dependency-review-${{ github.ref }}" in dependency_review
    assert "cancel-in-progress: true" in dependency_review


def test_every_pull_request_runs_capable_model_acceptance_before_merge() -> None:
    workflow = _workflow(".github/workflows/pull-request-validation.yml")
    triggers = cast(dict[str, Any], workflow["on"])

    assert triggers["pull_request"] == ""
    assert "push" not in triggers
    assert workflow["permissions"] == {"contents": "read"}
    assert workflow["concurrency"] == {
        "group": "pull-request-validation-${{ github.ref }}",
        "cancel-in-progress": "true",
    }
    jobs = cast(dict[str, Any], workflow["jobs"])
    assert jobs["capable-model"] == {
        "name": "Capable Model Acceptance",
        "uses": "./.github/workflows/capable-model.yml",
    }
    release_ready = cast(dict[str, Any], jobs["release-ready"])
    assert "capable-model" in cast(list[str], release_ready["needs"])


def test_reusable_validation_workflows_use_the_supported_release_line() -> None:
    validation = Path(".github/workflows/validate.yml").read_text(encoding="utf-8")
    entrypoints = (
        Path(".github/workflows/main-validation.yml").read_text(encoding="utf-8"),
        Path(".github/workflows/pull-request-validation.yml").read_text(encoding="utf-8"),
    )

    assert validation.count("SchmiedmayerLab/.github/.github/workflows/") == 3
    assert validation.count("# v0.5") == 3
    # The three reusable workflows come from one commit of the organization's release line.
    assert (
        len(set(re.findall(r"SchmiedmayerLab/\.github/[^@]+@([0-9a-f]{40}) # v0\.5", validation)))
        == 1
    )
    markdown_job = validation.split("  markdown-links:\n", maxsplit=1)[1].split(
        "\n  yamllint:\n", maxsplit=1
    )[0]
    assert "contents: read" in markdown_job
    assert "pull-requests: read" in markdown_job
    for entrypoint in entrypoints:
        validation_job = entrypoint.split("  validation:\n", maxsplit=1)[1].split(
            "\n  web-ui:\n", maxsplit=1
        )[0]
        assert "contents: read" in validation_job
        assert "pull-requests: read" in validation_job


def test_python_coverage_upload_uses_oidc_and_fails_closed() -> None:
    python = Path(".github/workflows/python.yml").read_text(encoding="utf-8")
    entrypoints = (
        Path(".github/workflows/main-validation.yml").read_text(encoding="utf-8"),
        Path(".github/workflows/pull-request-validation.yml").read_text(encoding="utf-8"),
    )

    assert "  id-token: write" in python.split("jobs:", maxsplit=1)[0]
    codecov = python.split("      - name: Upload coverage to Codecov\n", maxsplit=1)[1]
    assert "          fail_ci_if_error: true" in codecov
    assert "          use_oidc: true" in codecov
    assert "token:" not in codecov
    expected_job = """  python:
    name: Python
    permissions:
      contents: read
      id-token: write
    uses: ./.github/workflows/python.yml
"""
    for entrypoint in entrypoints:
        assert expected_job in entrypoint


def test_pull_request_validation_has_no_optional_job_placeholders() -> None:
    pull_request = Path(".github/workflows/pull-request-validation.yml").read_text(encoding="utf-8")
    smoke = Path(".github/workflows/container-smoke.yml").read_text(encoding="utf-8")
    gpu = Path(".github/workflows/gpu-container-pr-validation.yml").read_text(encoding="utf-8")
    capable = Path(".github/workflows/capable-model.yml").read_text(encoding="utf-8")

    assert "Container Images" not in pull_request
    assert "GPU Coding-Agent Qualification" not in pull_request
    assert "Promote GPU Channel Tags" not in pull_request
    assert pull_request.count("    if:") == 1
    assert "    if: ${{ always() }}" in pull_request
    assert "\n    if:" not in smoke
    assert "\n    if:" not in gpu
    assert "runner: ubuntu-24.04" in smoke
    assert "runner: ubuntu-24.04-arm" in smoke
    assert "cache_scope: runtime-amd64" in smoke
    assert "cache_scope: runtime-arm64" in smoke
    assert "uses: docker/bake-action@" in smoke
    assert "runtime.cache-from=type=gha,scope=${{ matrix.cache_scope }}" in smoke
    assert "runtime.cache-to=type=gha,scope=${{ matrix.cache_scope }},mode=min" in smoke
    assert "docker compose -f images/generic/compose.yaml run --rm heartwood" in smoke
    assert "runner: ubuntu-24.04" in gpu
    assert "uses: ./.github/actions/reclaim-runner-disk" in gpu
    assert "runs-on: heartwood-ubuntu-large" in capable
    assert "uses: docker/bake-action@" in capable
    assert "uses: docker/bake-action@" in gpu
    assert "cache-from=type=gha" not in gpu
    assert "cache-to=type=gha" not in gpu


def test_dependency_updates_share_the_weekly_group_and_cooldown() -> None:
    config = _workflow(".github/dependabot.yml")
    group = config["multi-ecosystem-groups"]["weekly-dependencies"]
    assert group["schedule"]["interval"] == "weekly"
    updates = config["updates"]
    by_ecosystem = {entry["package-ecosystem"]: entry for entry in updates}
    assert set(by_ecosystem) == {"docker", "github-actions", "npm", "opentofu", "pip", "uv"}
    assert set(by_ecosystem["docker"]["directories"]) == {
        "/images",
        "/images/platform",
        "/images/worker/candidate",
        "/reference-platform/images/deployment",
        "/reference-platform/images/funnel",
        "/reference-platform/services",
    }
    assert by_ecosystem["opentofu"]["directory"] == "/reference-platform/infrastructure/gke"
    # Each Cloud Run function pins its direct dependencies in its own requirements file.
    functions = {
        f"/{path.parent.as_posix()}"
        for path in Path("reference-platform/infrastructure/gke").glob("*/requirements.txt")
    }
    assert set(by_ecosystem["pip"]["directories"]) == functions
    assert len(functions) == 2
    for entry in updates:
        assert entry["multi-ecosystem-group"] == "weekly-dependencies"
        assert entry["cooldown"]["default-days"] == "7"


def test_dependency_updates_can_resolve_the_local_workspace_sources() -> None:
    # Dependabot relocks the workspace from a plain clone, so every local wheel the lock
    # references must be committed, and the patched packages are left to reviewed patch sets.
    sources = tomllib.loads(Path("pyproject.toml").read_text(encoding="utf-8"))["tool"]["uv"][
        "sources"
    ]
    local = {name: source["path"] for name, source in sources.items() if "path" in source}
    assert local
    tracked = subprocess.run(
        ["git", "ls-files", "--error-unmatch", *local.values()],
        capture_output=True,
        text=True,
        check=False,
    )
    assert tracked.returncode == 0, tracked.stderr
    updates = _workflow(".github/dependabot.yml")["updates"]
    (uv,) = [entry for entry in updates if entry["package-ecosystem"] == "uv"]
    assert {rule["dependency-name"] for rule in uv["ignore"]} == set(local)


def test_large_runner_scope_for_capable_model_and_kubernetes_qualification() -> None:
    workflow_root = Path(".github/workflows")
    workflows = {
        path.name: path.read_text(encoding="utf-8") for path in workflow_root.glob("*.yml")
    }
    assert not [name for name, text in workflows.items() if "blacksmith-" in text]
    reclaiming = {
        name for name, text in workflows.items() if "./.github/actions/reclaim-runner-disk" in text
    }
    assert reclaiming == {
        "gpu-container-image.yml",
        "gpu-container-pr-validation.yml",
        "gpu-container-pr.yml",
    }
    large = {name for name, text in workflows.items() if "heartwood-ubuntu-large" in text}
    assert large == {"capable-model.yml", "kubernetes-qualification.yml"}
    cluster = _workflow(".github/workflows/kubernetes-qualification.yml")["jobs"]["cluster"]
    assert cluster["runs-on"] == (
        "${{ (matrix.stage == 'end-to-end' || matrix.stage == 'suspend' || matrix.stage == 'restore' "
        "|| matrix.stage == 'worker' "
        "|| (matrix.stage == 'gateways' && !inputs.release-lifetimes)) "
        "&& 'heartwood-ubuntu-large' || 'ubuntu-24.04' }}"
    )
    # Full release qualification selects only gateways and keeps the standard runner.
    assert cluster["strategy"]["matrix"]["stage"] == (
        "${{ inputs.release-lifetimes && fromJSON('[\"gateways\"]') "
        '|| fromJSON(\'["platform","hosted","end-to-end","gateways","suspend","restore","worker"]\') }}'
    )
    lifetimes = _workflow(".github/workflows/create-release.yml")["jobs"]["gateway-lifetimes"]
    assert lifetimes["uses"] == "./.github/workflows/kubernetes-qualification.yml"
    assert lifetimes["with"] == {"published-images": "true", "release-lifetimes": "true"}
    capable = workflows["capable-model.yml"]
    assert capable.count("runs-on: heartwood-ubuntu-large") == 1
    assert "runs-on: ubuntu-24.04" not in capable
    assert "minimum_kib=$((30 * 1024 * 1024))" in capable
    assert '--env HEARTWOOD_LOCAL_MODEL_THREADS="$(nproc)"' in capable
    for workflow_name in ("gpu-container-image.yml", "gpu-container-pr-validation.yml"):
        workflow = workflows[workflow_name]
        assert "target: runtime-gpu-nvidia\n            runner: ubuntu-24.04" in workflow
        assert "target: terra-runtime-gpu-nvidia\n            runner: ubuntu-24.04" in workflow
    manual = workflows["gpu-container-pr.yml"]
    assert "runs-on: ubuntu-24.04" in manual
    assert "targets: terra-runtime-gpu-nvidia" in manual
    assert "targets: runtime-gpu-nvidia" not in manual
    action = Path(".github/actions/reclaim-runner-disk/action.yml").read_text(encoding="utf-8")
    assert "/usr/local/lib/android" in action
    assert "docker image prune --all --force" in action


def test_release_gate_is_fail_fast_and_uses_readiness_check() -> None:
    workflow = Path(".github/workflows/create-release.yml").read_text(encoding="utf-8")
    validation = Path(".github/workflows/validate.yml").read_text(encoding="utf-8")
    assert "--required-check 'Release Candidate Ready'" in workflow
    assert "--required-check 'Analyze (python)'" in workflow
    assert "--required-check 'Analyze (javascript-typescript)'" in workflow
    assert "python3 deploy/verify_model_sources.py --source-root ." in workflow
    assert 'skill_revision="$(git rev-parse HEAD:vendor/heartwood-skills)"' in workflow
    assert "fetch --no-tags --unshallow origin main" in workflow
    assert "merge-base --is-ancestor" in workflow
    assert "curated Skill revision is not published on heartwood-skills/main" in workflow
    assert (
        "python3 deploy/verify_model_sources.py --source-root . --allow-unavailable" in validation
    )
    assert "for attempt in" not in workflow
    assert "sleep 30" not in workflow
    assert "release-required-checks.txt" not in workflow


@pytest.mark.parametrize(
    ("state", "expected_calls"),
    [
        ("missing", ["create 42", "upload 42"]),
        ("matching draft", ["delete 42", "create 42", "upload 42"]),
        ("replacement visible by tag", ["create 42", "upload 42"]),
        ("upload redirected", ["create 42", "upload 42"]),
        ("wrong commit", []),
        ("published", []),
        ("duplicate", []),
        ("malformed", []),
        ("forbidden", []),
        ("network error", []),
    ],
)
def test_draft_recovery_writes_only_after_a_successful_lookup(
    tmp_path: Path, state: str, expected_calls: list[str]
) -> None:
    jobs = _workflow(".github/workflows/create-release.yml")["jobs"]
    prepare_steps = jobs["prepare"]["steps"]
    attestation = next(
        i
        for i, step in enumerate(prepare_steps)
        if step.get("name") == "Attest native release assets"
    )
    tag_check = "python3 deploy/verify_release_tag.py --allow-missing"
    assert any(tag_check in step.get("run", "") for step in prepare_steps[:attestation])
    create = prepare_steps[-1]["run"]
    assert tag_check in create

    sha = "1" * 40
    release = {
        "id": 42,
        "draft": state != "published",
        "target_commitish": "2" * 40 if state == "wrong commit" else sha,
        "tag_name": "0.7.0",
    }
    unrelated = {"id": 41, "tag_name": "0.7.0-beta.1"}
    pages = [[unrelated], [release]]
    if state in {
        "missing",
        "forbidden",
        "network error",
        "replacement visible by tag",
        "upload redirected",
    }:
        pages[1].clear()
    if state == "duplicate":
        pages[1].append(release | {"id": 43})
    draft_snapshot = release | {"draft": True, "prerelease": False, "assets": []}
    (tmp_path / "deploy").symlink_to(Path("deploy").resolve(), target_is_directory=True)
    (tmp_path / "dist").mkdir()
    (tmp_path / "dist" / "candidate.tar.gz").write_bytes(b"candidate")

    completed = subprocess.run(
        [
            "bash",
            "-e",
            "-c",
            """
python3() { return 0; }
gh() {
  case "$*" in
    'api --paginate --slurp repos/local/heartwood/releases?per_page=100')
      if [[ -e "$RUNNER_TEMP/created" ]]; then
        jq -n --argjson draft "$CREATED_DRAFT" '[[$draft | .id = 43]]'
        return
      fi
      printf '%s\n' "$RESPONSE"
      case "$STATE" in
        forbidden) echo 'HTTP 403' >&2; return 1 ;;
        'network error') echo 'connection timed out' >&2; return 1 ;;
      esac ;;
    'api --method DELETE repos/local/heartwood/releases/42') echo 'delete 42' >> "$RUNNER_TEMP/writes" ;;
    'api --method POST repos/local/heartwood/releases '*)
      touch "$RUNNER_TEMP/created"
      echo 'create 42' >> "$RUNNER_TEMP/writes"
      echo 42 ;;
    'api repos/local/heartwood/releases/42') echo "$CREATED_DRAFT" ;;
    *) return 99 ;;
  esac
}
curl() {
  cat >/dev/null
  [[ "${@: -1}" == https://uploads.github.com/repos/local/heartwood/releases/42/assets ]] || return 99
  echo 'upload 42' >> "$RUNNER_TEMP/writes"
  if [[ "$STATE" == 'upload redirected' ]]; then echo 302; else echo 201; fi
}
export -f gh
"""
            + create,
        ],
        cwd=tmp_path,
        env={
            **os.environ,
            "GITHUB_REPOSITORY": "local/heartwood",
            "GITHUB_SHA": sha,
            "PRERELEASE": "false",
            "RELEASE_VERSION": "0.7.0",
            "RESPONSE": "{}" if state == "malformed" else json.dumps(pages),
            "STATE": state,
            "RUNNER_TEMP": str(tmp_path),
            "GITHUB_OUTPUT": str(tmp_path / "output"),
            "CREATED_DRAFT": json.dumps(draft_snapshot),
            "GH_TOKEN": "test-token",
        },
        capture_output=True,
        text=True,
        check=False,
    )
    success = bool(expected_calls) and state != "upload redirected"
    assert (completed.returncode == 0) is success, completed.stderr
    writes = tmp_path / "writes"
    assert (writes.read_text().splitlines() if writes.exists() else []) == expected_calls
    if success:
        prepared = (tmp_path / "prepared-draft.json").read_bytes()
        assert (tmp_path / "output").read_text() == (
            f"id=42\nsha256={hashlib.sha256(prepared).hexdigest()}\n"
        )
    else:
        assert not (tmp_path / "output").exists()


@pytest.mark.parametrize(
    "change",
    [
        "unchanged",
        "prerelease",
        "draft replaced before approval",
        "wrong recorded digest",
        "hash failure",
        "draft replaced",
        "asset replaced",
        "asset digest",
        "changed label",
        "changed notes",
        "tag moved",
        "tag missing",
        "wrong bytes",
    ],
)
def test_publish_revalidates_the_approved_draft(tmp_path: Path, change: str) -> None:
    jobs = _workflow(".github/workflows/create-release.yml")["jobs"]
    steps = jobs["publish"]["steps"]
    verify = next(
        step for step in steps if step["name"] == "Verify candidate, editable draft, and assets"
    )
    publish = steps[-1]
    promotion = next(
        step for step in steps if step["name"] == "Publish immutable release image tags"
    )
    assert steps.index(verify) < steps.index(promotion) < steps.index(publish)
    assert jobs["prepare"]["outputs"] == {
        "draft_id": "${{ steps.draft.outputs.id }}",
        "draft_sha256": "${{ steps.draft.outputs.sha256 }}",
    }
    assert (
        verify["env"]["DRAFT_ID"]
        == publish["env"]["DRAFT_ID"]
        == "${{ needs.prepare.outputs.draft_id }}"
    )
    assert verify["env"]["PREPARED_DRAFT_SHA256"] == "${{ needs.prepare.outputs.draft_sha256 }}"
    assert publish["env"]["VERIFIED_TAG_SHA"] == "${{ steps.tag.outputs.sha }}"

    sha = "1" * 40
    tag = "2" * 40
    prerelease = change == "prerelease"
    version = "0.7.0-beta.1" if prerelease else "0.7.0"
    for directory in ("deploy", "images"):
        (tmp_path / directory).symlink_to(Path(directory).resolve(), target_is_directory=True)
    dist = tmp_path / "dist"
    dist.mkdir()
    wheel = tomllib.loads(Path("images/gpu/compatibility.toml").read_text())["runtime"][
        "vllm_wheel_filename"
    ]
    names = [
        "SHA256SUMS",
        "heartwood-installer",
        "heartwood-native.tar.gz",
        wheel,
        "native-qualification-evidence.tar.gz",
        "native-qualification-evidence.sigstore.jsonl",
        "agent-safety-drills.json",
        "published-image-evidence.tar.gz",
        "gateway-lifetime-evidence.tar.gz",
    ]
    assets = []
    for asset_id, name in enumerate(names, start=1):
        data = name.encode()
        (dist / name).write_bytes(data)
        (tmp_path / f"asset-{asset_id}").write_bytes(data)
        assets.append(
            {
                "id": asset_id,
                "name": name,
                "state": "uploaded",
                "size": len(data),
                "digest": f"sha256:{hashlib.sha256(data).hexdigest()}",
            }
        )
    draft = {
        "id": 42,
        "draft": True,
        "tag_name": version,
        "target_commitish": sha,
        "prerelease": prerelease,
        "body": "Reviewed notes",
        "assets": assets,
    }
    if change == "wrong recorded digest":
        assets[0]["digest"] = "sha256:" + "0" * 64
    record = tmp_path / "release.json"
    record.write_text(json.dumps(draft))
    if change == "wrong bytes":
        (tmp_path / "asset-1").write_bytes(b"other bytes")

    # Serve the release and its assets by numeric ID. A replacement with the same
    # version remains discoverable by name while the old ID returns a missing response.
    commands = r"""
gh() {
  case "$*" in
    'api repos/local/heartwood/git/ref/heads/main --jq .object.sha') echo "$GITHUB_SHA" ;;
    'api --paginate --slurp repos/local/heartwood/releases?per_page=100') jq '[[.]]' release.json ;;
    'api repos/local/heartwood/releases/'*)
      jq -e --argjson id "${2##*/}" 'select(.id == $id)' release.json ;;
    'api -H Accept: application/octet-stream repos/local/heartwood/releases/assets/'*)
      cat "asset-${4##*/}" ;;
    'api --method PATCH '*) echo "$*" >> writes ;;
    *) return 99 ;;
  esac
}
export -f gh
python3() {
  if [[ "$1" == deploy/verify_release_tag.py ]]; then
    [[ -n "$TAG_SHA" ]] && echo "$TAG_SHA"
  else
    command python3 "$@"
  fi
}
sha256sum() {
  if [[ "${HASH_FAILURE:-}" == yes ]]; then
    return 1
  fi
  command sha256sum "$@"
}
"""
    env = {
        **os.environ,
        "GITHUB_REPOSITORY": "local/heartwood",
        "GITHUB_SHA": sha,
        "PRERELEASE": str(prerelease).lower(),
        "RELEASE_VERSION": version,
        "DRAFT_ID": "42",
        "TAG_SHA": tag,
        "RUNNER_TEMP": str(tmp_path),
        "GITHUB_OUTPUT": str(tmp_path / "output"),
        "PATH": f"{Path(sys.executable).parent}{os.pathsep}{os.environ['PATH']}",
    }

    def run(step: dict[str, Any]) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", "-e", "-o", "pipefail", "-c", commands + step["run"]],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
        )

    prepared = run({"run": 'bash deploy/release_draft_snapshot.sh "${DRAFT_ID}"'})
    assert prepared.returncode == 0, prepared.stderr
    env["PREPARED_DRAFT_SHA256"] = hashlib.sha256(prepared.stdout.encode()).hexdigest()
    if change == "draft replaced before approval":
        draft["id"] = 43
        record.write_text(json.dumps(draft))
    if change == "hash failure":
        env.update(HASH_FAILURE="yes", PREPARED_DRAFT_SHA256="")
    verified = run(verify)
    if change in {
        "wrong bytes",
        "wrong recorded digest",
        "draft replaced before approval",
        "hash failure",
    }:
        assert verified.returncode != 0
        assert not (tmp_path / "writes").exists()
        return
    assert verified.returncode == 0, verified.stderr
    env["VERIFIED_TAG_SHA"] = tag
    if change == "draft replaced":
        draft["id"] = 43
    elif change == "asset replaced":
        assets[0]["id"] = 99  # Identical name and digest, different upload.
    elif change == "asset digest":
        assets[0]["digest"] = "sha256:" + "0" * 64
    elif change == "changed label":
        assets[0]["label"] = "different label"
    elif change == "changed notes":
        draft["body"] = "different notes"
    elif change == "tag moved":
        env["TAG_SHA"] = "3" * 40
    elif change == "tag missing":
        env["TAG_SHA"] = ""
    # Download counters and the API's array order do not change the approved assets.
    assets[0]["download_count"] = 1
    assets.reverse()
    record.write_text(json.dumps(draft))

    result = run(publish)
    writes = tmp_path / "writes"
    if change in {"unchanged", "prerelease"}:
        assert result.returncode == 0, result.stderr
        assert writes.read_text().splitlines() == [
            "api --method PATCH repos/local/heartwood/releases/42 -F draft=false "
            f"-F prerelease={str(prerelease).lower()} -f make_latest={str(not prerelease).lower()} --silent"
        ]
    else:
        assert result.returncode != 0
        assert not writes.exists()


@pytest.mark.parametrize("state", ["success", "failure", "in_progress", "skipped", "main advanced"])
def test_draft_and_image_promotion_recheck_current_commit_readiness(
    tmp_path: Path, state: str
) -> None:
    workflow = _workflow(".github/workflows/create-release.yml")
    jobs = workflow["jobs"]
    name = "Verify release readiness on the exact commit"
    gate = next(step for step in jobs["verify"]["steps"] if step.get("name") == name)
    for job, write in (
        ("prepare", "Create draft GitHub Release with assets"),
        ("publish", "Publish immutable release image tags"),
        ("publish", "Publish immutable GitHub Release"),
    ):
        assert jobs[job]["permissions"]["checks"] == "read"
        steps = jobs[job]["steps"]
        selected = next(i for i, step in enumerate(steps) if step.get("name") == write)
        assert steps[selected - 1] == gate

    requirements = [
        "Release Candidate Ready",
        "Analyze (python)",
        "Analyze (javascript-typescript)",
    ]
    checks = [
        {"name": name, "id": index, "status": "completed", "conclusion": "success"}
        for index, name in enumerate(requirements, start=1)
    ]
    if state not in {"success", "main advanced"}:
        checks.append(
            {
                "name": requirements[0],
                "id": 4,
                "status": "in_progress" if state == "in_progress" else "completed",
                "conclusion": None if state == "in_progress" else state,
            }
        )
    response = tmp_path / "check-runs.json"
    response.write_text(json.dumps([{"check_runs": checks}]))
    sha = "1" * 40
    completed = subprocess.run(
        [
            "bash",
            "-e",
            "-c",
            """gh() {
  case "$*" in
    'api repos/local/heartwood/git/ref/heads/main --jq .object.sha') printf '%s\\n' "$MAIN_SHA" ;;
    "api --paginate --slurp repos/local/heartwood/commits/$EXPECTED_SHA/check-runs?per_page=100")
      cat "$CHECK_RUNS" ;;
    *) return 1 ;;
  esac
}
"""
            + gate["run"],
        ],
        env={
            **os.environ,
            "PATH": f"{Path(sys.executable).parent}{os.pathsep}{os.environ['PATH']}",
            "GITHUB_REPOSITORY": "local/heartwood",
            "GITHUB_SHA": sha,
            "EXPECTED_SHA": sha,
            "MAIN_SHA": "2" * 40 if state == "main advanced" else sha,
            "CHECK_RUNS": str(response),
            "RELEASE_VERSION": tomllib.loads(Path("VERSION.toml").read_text())["version"],
        },
        capture_output=True,
        text=True,
    )
    assert completed.returncode == {"success": 0, "in_progress": 2}.get(state, 1), completed.stdout
    assert ("all required checks passed" in completed.stdout) is (state == "success")
    if state == "main advanced":
        assert "no longer the tip of main" in completed.stderr
    elif state != "success":
        assert "Release Candidate Ready" in completed.stdout


def test_documentation_is_validated_continuously_and_published_from_releases() -> None:
    documentation = Path(".github/workflows/documentation.yml").read_text(encoding="utf-8")
    publication = Path(".github/workflows/publish-documentation.yml").read_text(encoding="utf-8")
    publisher = Path("deploy/publish-versioned-documentation.sh").read_text(encoding="utf-8")
    pyproject = Path("pyproject.toml").read_text(encoding="utf-8")
    release = Path(".github/workflows/create-release.yml").read_text(encoding="utf-8")

    assert "  workflow_call:" in documentation
    assert "  workflow_dispatch:" in documentation
    assert "  push:" not in documentation
    assert "  pull_request:" not in documentation
    assert "  release:" not in documentation
    assert "zensical build --clean --strict" in documentation
    assert "uv run --no-sync bash deploy/tests/versioned_documentation_smoke.sh" in documentation
    assert "gh release view" not in documentation
    assert "actions/upload-pages-artifact" not in documentation
    assert "pages: write" not in documentation
    assert "id-token: write" not in documentation
    assert "  workflow_call:" in publication
    assert "  workflow_dispatch:" in publication
    assert "ref: refs/tags/${{ inputs.version }}" in publication
    assert "--json isDraft,isPrerelease,tagName,targetCommitish" in publication
    assert 'channel="preview"' in publication
    assert 'channel="stable"' in publication
    assert "DOCUMENTATION_BRANCH: gh-pages" in publication
    assert "${DOCUMENTATION_COMMIT}:refs/heads/${DOCUMENTATION_BRANCH}" in publication
    assert "deploy/publish-versioned-documentation.sh" in publication
    assert "${RUNNER_TEMP}/verify_release_candidate.py" in publication
    assert 'python3 "${RUNNER_TEMP}/verify_release_candidate.py"' in publication
    assert "published-site/${RELEASE_VERSION}/index.html" in publication
    assert "published-site/${DOCUMENTATION_CHANNEL}/index.html" in publication
    assert 'git rev-parse --verify "${DOCUMENTATION_BRANCH}^{commit}"' in publication
    assert "actions/upload-pages-artifact@" in publication
    assert "actions/deploy-pages@" in publication
    assert "Verify the deployed documentation" in publication
    assert '"${documentation_root}/${path}"' in publication
    assert '"${documentation_root}/versions.json"' in publication
    assert "name: github-pages" in publication
    assert "group: github-pages" in publication
    mike_requirement = (
        "mike @ git+https://github.com/squidfunk/mike.git@0f62791256ebeba60d20d2f1d8fe6ec3b7d1e2b3"
    )
    assert mike_requirement in pyproject
    assert mike_requirement in publication
    assert 'python3 "${release_verifier}" --version "${version}" --version-only' in publisher
    assert "git check-ref-format --branch" in publisher
    assert 'git remote get-url -- "${remote}"' in publisher
    assert "published documentation for ${version} differs" in publisher
    assert 'git push -- "${remote}" "refs/heads/${branch}:refs/heads/${branch}"' in publisher
    release_checkout = publication.index("- name: Checkout the exact release")
    release_verification = publication.index("- name: Verify the published release and channel")
    authentication = publication.index("- name: Enable version store authentication")
    artifact_validation = publication.index("- name: Stage the complete Pages artifact")
    push = publication.index("- name: Push the validated version store")
    assert "persist-credentials: false" in publication[release_checkout:release_verification]
    assert release_checkout < release_verification < artifact_validation < authentication < push
    assert "persist-credentials: true" in publication[authentication:push]
    assert "DOCUMENTATION_COMMIT: ${{ steps.version_store.outputs.commit }}" in publication
    assert "prerelease: ${{ steps.release.outputs.prerelease }}" in release
    assert "--print-prerelease" in release
    assert "-F draft=true" in release
    assert "-f make_latest=false" in release
    assert "needs: [verify, publish]" in release
    assert "if: needs.verify.outputs.prerelease == 'false'" not in release
    documentation_job = release.split("  documentation:\n", maxsplit=1)[1]
    assert "contents: write" in documentation_job
    assert "uses: ./.github/workflows/publish-documentation.yml" in release


def test_release_checks_require_latest_successful_run() -> None:
    verifier = _release_verifier()
    payload = {
        "check_runs": [
            {"id": 1, "name": "Python", "status": "completed", "conclusion": "success"},
            {"id": 2, "name": "Python", "status": "completed", "conclusion": "failure"},
            {"id": 3, "name": "Containers", "status": "in_progress", "conclusion": None},
        ]
    }
    incomplete, failed = verifier.check_status(payload, ["Python", "Containers", "Native"])
    assert incomplete == ["Containers", "Native"]
    assert failed == ["Python: failure"]


def test_release_checks_accept_paginated_successes() -> None:
    verifier = _release_verifier()
    payload = [
        {
            "check_runs": [
                {"id": 1, "name": "Python", "status": "completed", "conclusion": "success"}
            ]
        },
        {
            "check_runs": [
                {"id": 2, "name": "Containers", "status": "completed", "conclusion": "success"}
            ]
        },
    ]
    assert verifier.check_status(payload, ["Python", "Containers"]) == ([], [])


def test_release_checks_accept_successful_commit_status() -> None:
    verifier = _release_verifier()
    checks: dict[str, object] = {"check_runs": []}
    statuses = {"statuses": [{"context": "CodeQL", "state": "success"}]}
    assert verifier.check_status(checks, ["CodeQL"], statuses) == ([], [])


def test_release_checks_reject_failed_commit_status() -> None:
    verifier = _release_verifier()
    checks: dict[str, object] = {"check_runs": []}
    statuses = {"statuses": [{"context": "CodeQL", "state": "failure"}]}
    assert verifier.check_status(checks, ["CodeQL"], statuses) == ([], ["CodeQL: failure"])


def _fake_registry(tmp_path: Path) -> tuple[dict[str, str], Path, Path]:
    docker = tmp_path / "docker"
    state = tmp_path / "published"
    log = tmp_path / "commands"
    docker.write_text(
        """#!/usr/bin/env bash
set -euo pipefail
printf '%s\\n' "$*" >> "${FAKE_DOCKER_LOG}"
ref="${@: -1}"
digest_for() {
  case "$1" in
    *@sha256:*) printf '%s\\n' "${1##*@}" ;;
    *-terra-gpu-nvidia) printf 'sha256:%064d\\n' 4 ;;
    *-terra) printf 'sha256:%064d\\n' 2 ;;
    *-gpu-nvidia) printf 'sha256:%064d\\n' 3 ;;
    *) printf 'sha256:%064d\\n' 1 ;;
  esac
}
if [[ "$*" == *" inspect --raw "* ]]; then
  case "$(digest_for "${ref}")" in
    *[24]) printf '%s\\n' '{"mediaType":"application/vnd.docker.distribution.manifest.v2+json","config":{"mediaType":"application/vnd.docker.container.image.v1+json"}}' ;;
    *3) printf '%s\\n' '{"manifests":[{"platform":{"os":"linux","architecture":"amd64"}}]}' ;;
    *) printf '%s\\n' '{"manifests":[{"platform":{"os":"linux","architecture":"amd64"}},{"platform":{"os":"linux","architecture":"arm64"}}]}' ;;
  esac
  exit 0
fi
if [[ "$*" == *" imagetools create "* ]]; then
  previous=""
  for argument in "$@"; do
    if [[ "${previous}" == "--tag" ]]; then
      printf '%s\\n' "${argument}" >> "${FAKE_DOCKER_STATE}"
      if [[ "${argument}" == "registry.example/heartwood:1.2.3_build.4" && -n "${FAKE_DOCKER_AMBIGUOUS_RESULT:-}" ]]; then
        echo "ERROR: connection lost after upload" >&2
        exit 1
      fi
      break
    fi
    previous="${argument}"
  done
  exit 0
fi
if [[ "${ref}" != *":sha-"* && "${ref}" != *"@sha256:"* ]]; then
  if [[ -n "${FAKE_DOCKER_TARGET_ERROR:-}" ]]; then
    printf '%s\\n' "${FAKE_DOCKER_TARGET_ERROR}" >&2
    exit 1
  fi
  if ! grep --fixed-strings --line-regexp "${ref}" "${FAKE_DOCKER_STATE}" >/dev/null 2>&1; then
    printf 'ERROR: %s: not found\\n' "${ref}" >&2
    exit 1
  fi
fi
if [[ "${ref}" == "registry.example/heartwood:1.2.3_build.4" ]]; then
  case "${FAKE_DOCKER_AMBIGUOUS_RESULT:-}" in
    conflicting) printf 'Digest: sha256:%064d\\n' 9; exit 0 ;;
    unavailable) echo "ERROR: unexpected status code: 503 Service Unavailable" >&2; exit 1 ;;
  esac
fi
printf '%s\\n' 'Name: fake' "Digest: $(digest_for "${ref}")"
""",
        encoding="utf-8",
    )
    docker.chmod(0o755)
    state.write_text("", encoding="utf-8")
    env = {
        **os.environ,
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "FAKE_DOCKER_LOG": str(log),
        "FAKE_DOCKER_STATE": str(state),
    }
    return env, state, log


def _promotion(mode: str) -> list[str]:
    return [
        "deploy/promote-release-images.sh",
        mode,
        "1.2.3+build.4",
        "a" * 40,
        "registry.example/heartwood",
    ]


def test_release_image_promotion_is_complete_and_idempotent(tmp_path: Path) -> None:
    env, state, log = _fake_registry(tmp_path)
    output = tmp_path / "github-output"
    subprocess.run(_promotion("verify"), check=True, env={**env, "GITHUB_OUTPUT": str(output)})
    verified = output.read_text(encoding="utf-8").strip().removeprefix("release_image_digests=")
    assert verified == ",".join(f"sha256:{index:064d}" for index in (1, 2, 3, 4))
    assert state.read_text(encoding="utf-8") == ""

    promote = {**env, "RELEASE_IMAGE_DIGESTS": verified}
    subprocess.run(_promotion("promote"), check=True, env=promote)
    subprocess.run(_promotion("promote"), check=True, env=promote)

    published = state.read_text(encoding="utf-8").splitlines()
    assert published == [
        "registry.example/heartwood:1.2.3_build.4",
        "registry.example/heartwood:1.2.3_build.4-terra",
        "registry.example/heartwood:1.2.3_build.4-gpu-nvidia",
        "registry.example/heartwood:1.2.3_build.4-terra-gpu-nvidia",
    ]
    creates = [line for line in log.read_text(encoding="utf-8").splitlines() if " create " in line]
    assert len(creates) == 4
    assert sum("--prefer-index=false" in line for line in creates) == 2
    assert all("registry.example/heartwood@sha256:" in line for line in creates)


@pytest.mark.parametrize(
    "error", ["ERROR: unexpected status code: 503 Service Unavailable", "docker not found"]
)
def test_release_image_promotion_never_writes_when_target_lookup_is_inconclusive(
    tmp_path: Path, error: str
) -> None:
    env, state, log = _fake_registry(tmp_path)
    existing = "registry.example/heartwood:1.2.3_build.4\n"
    state.write_text(existing, encoding="utf-8")
    verified = ",".join(f"sha256:{index:064d}" for index in (1, 2, 3, 4))

    result = subprocess.run(
        _promotion("promote"),
        check=False,
        capture_output=True,
        text=True,
        env={**env, "RELEASE_IMAGE_DIGESTS": verified, "FAKE_DOCKER_TARGET_ERROR": error},
    )

    assert result.returncode == 1
    assert "cannot determine whether the release image tag exists" in result.stderr
    assert state.read_text(encoding="utf-8") == existing
    assert "imagetools create" not in log.read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("target_state", "expected_exit"),
    [("matching", 0), ("conflicting", 1), ("unavailable", 1)],
)
def test_release_image_promotion_rechecks_target_after_ambiguous_create(
    tmp_path: Path, target_state: str, expected_exit: int
) -> None:
    env, _, log = _fake_registry(tmp_path)
    sleep = tmp_path / "sleep"
    sleep.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    sleep.chmod(0o755)
    verified = ",".join(f"sha256:{index:064d}" for index in (1, 2, 3, 4))

    result = subprocess.run(
        _promotion("promote"),
        check=False,
        capture_output=True,
        text=True,
        env={
            **env,
            "RELEASE_IMAGE_DIGESTS": verified,
            "FAKE_DOCKER_AMBIGUOUS_RESULT": target_state,
        },
    )

    assert result.returncode == expected_exit, result.stderr
    commands = [line.split() for line in log.read_text(encoding="utf-8").splitlines()]
    target = "registry.example/heartwood:1.2.3_build.4"
    assert [
        command
        for command in commands
        if command[:3] == ["buildx", "imagetools", "create"] and target in command
    ] == [
        [
            "buildx",
            "imagetools",
            "create",
            "--tag",
            target,
            f"registry.example/heartwood@sha256:{1:064d}",
        ]
    ]


@pytest.mark.parametrize("verified", ["", "sha256:" + "9" * 64])
def test_release_image_promotion_refuses_candidates_that_changed_after_verification(
    tmp_path: Path, verified: str
) -> None:
    env, state, _ = _fake_registry(tmp_path)

    result = subprocess.run(
        _promotion("promote"),
        check=False,
        capture_output=True,
        text=True,
        env={**env, "RELEASE_IMAGE_DIGESTS": verified},
    )

    assert result.returncode == 1
    assert "differ from the verified digests" in result.stderr
    assert state.read_text(encoding="utf-8") == ""


# A tag can be moved to other code; a full commit SHA cannot. The trailing version comment
# is what Dependabot reads and updates together with the SHA.
_PINNED_ACTION = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_./-]+@[0-9a-f]{40} # v\d+(\.\d+){0,2}")
_USES_LINE = re.compile(r"^\s*(?:-\s+)?uses:\s*(.*)$")


def test_every_action_is_pinned_by_commit_with_its_version() -> None:
    paths = [
        *sorted(Path(".github/workflows").glob("*.y*ml")),
        *sorted(Path(".github/actions").glob("*/action.y*ml")),
    ]
    unpinned: list[str] = []
    references = 0
    for path in paths:
        lines = path.read_text(encoding="utf-8").splitlines()
        scanned: list[str] = []
        for number, line in enumerate(lines, start=1):
            match = _USES_LINE.match(line)
            if match is None or match.group(1).startswith("./"):
                continue
            scanned.append(match.group(1).partition(" #")[0].strip("'\""))
            if _PINNED_ACTION.fullmatch(match.group(1)) is None:
                unpinned.append(f"{path}:{number}: {match.group(1)}")
        # The parsed file names exactly the references the line scan saw, so no reference
        # escapes the scan through another YAML form or hides in a script.
        document = _workflow(str(path))
        jobs = document.get("jobs") or {"composite": document.get("runs", {})}
        parsed = [
            uses
            for job in jobs.values()
            for uses in [
                job.get("uses", ""),
                *(step.get("uses", "") for step in job.get("steps", [])),
            ]
            if uses and not uses.startswith("./")
        ]
        assert sorted(parsed) == sorted(scanned), path
        references += len(scanned)

    assert references > 0
    assert unpinned == []
    # Dependabot keeps the pins current in the workflows and the composite actions.
    updates = _workflow(".github/dependabot.yml")["updates"]
    (actions,) = [entry for entry in updates if entry["package-ecosystem"] == "github-actions"]
    assert actions["directories"] == ["/", "/.github/actions/*"]


def test_the_pinned_action_check_refuses_a_tag() -> None:
    assert _PINNED_ACTION.fullmatch("actions/checkout@" + "a" * 40 + " # v7")
    assert _PINNED_ACTION.fullmatch("o/r/.github/workflows/x.yml@" + "a" * 40 + " # v0.5")
    for unpinned in (
        "actions/checkout@v7",
        "actions/checkout@" + "a" * 40,
        "actions/checkout@" + "a" * 39 + " # v7",
        "actions/checkout@main # v7",
        "docker://alpine:3",
    ):
        assert _PINNED_ACTION.fullmatch(unpinned) is None, unpinned
