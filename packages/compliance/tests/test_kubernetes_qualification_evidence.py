# This source file is part of the Heartwood open-source project
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
# SPDX-License-Identifier: MIT

"""Kubernetes qualification evidence passes only for a complete run with its inputs."""

from __future__ import annotations

import ast
import base64
import copy
import hashlib
import http.server
import importlib
import importlib.util
import json
import os
import re
import subprocess
import sys
import threading
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import ModuleType
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

_ROOT = Path(__file__).resolve().parents[3]
_COMMIT = "1" * 40
_KIND = "synthetic-kubernetes"
_RUNNER = "deploy/qualify-kubernetes-worker.py"
_DOCKERFILE = "images/worker/candidate/kubernetes-controller.Dockerfile"


@pytest.fixture
def evidence(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    monkeypatch.syspath_prepend(str(_ROOT / "deploy"))
    return importlib.import_module("qualification_evidence")


def _manifest(evidence: ModuleType) -> dict[str, Any]:
    image = {
        "revision": _COMMIT,
        "repo_digests": [],
        "build_records": {"sdk": {"wheels": {}}, "application": {"commit": _COMMIT}},
    }
    return {
        "qualification_kind": _KIND,
        "source": {"commit": _COMMIT, "tree_clean": True},
        "image_sources": {"worker": image, "runtime": copy.deepcopy(image)},
        "qualification_sources_unchanged": True,
        "returncode": 0,
        "session_removed": True,
        "cases": [
            {"id": identifier, "outcome": "passed", "seconds": 1.5}
            for identifier in sorted(evidence.EXPECTED_CASES[_KIND])
        ],
    }


def _session_kept(manifest: dict[str, Any]) -> None:
    manifest["session_removed"] = False


def _case_missing(manifest: dict[str, Any]) -> None:
    manifest["cases"].pop()


def _case_failed(manifest: dict[str, Any]) -> None:
    manifest["cases"][0]["outcome"] = "failed"


def _other_image(manifest: dict[str, Any]) -> None:
    manifest["image_sources"]["worker"]["revision"] = "2" * 40


def _sources_changed(manifest: dict[str, Any]) -> None:
    manifest["qualification_sources_unchanged"] = False


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        (_session_kept, "the session namespace was not removed"),
        (_case_missing, "the executed cases differ from the expected set"),
        (_case_failed, "not every case passed"),
        (_other_image, "the worker image was not built from the source commit"),
        (_sources_changed, "qualification sources changed during the run"),
    ],
)
def test_only_a_complete_kubernetes_run_qualifies_its_commit(
    evidence: ModuleType, change: Callable[[dict[str, Any]], None], reason: str
) -> None:
    manifest = _manifest(evidence)

    assert evidence.failures(manifest) == []
    change(manifest)
    assert evidence.failures(manifest) == [reason]


def test_every_replaced_docker_value_names_a_platform_requirement(evidence: ModuleType) -> None:
    for entry in evidence.KUBERNETES_PLATFORM_REQUIREMENTS:
        assert set(entry) == {"docker_evidence", "kubernetes_evidence", "platform_requirement"}
        assert entry["docker_evidence"]
        assert entry["platform_requirement"]
    assert all(evidence.KUBERNETES_CASES_NOT_RUN.values())


def _local_imports(path: Path) -> set[str]:
    """Name the repository files a qualification module imports."""
    found: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text())):
        names = (
            [alias.name for alias in node.names]
            if isinstance(node, ast.Import)
            else [node.module]
            if isinstance(node, ast.ImportFrom) and node.module
            else []
        )
        for name in names:
            for candidate in (
                _ROOT / "deploy/tests" / f"{name}.py",
                _ROOT / "deploy" / f"{name}.py",
                _ROOT / (name.replace(".", "/") + ".py"),
            ):
                if candidate.is_file() and not name.startswith("heartwood"):
                    found.add(candidate.relative_to(_ROOT).as_posix())
    return found


def test_controller_image_and_source_list_hold_everything_the_cases_import() -> None:
    dockerfile = (_ROOT / _DOCKERFILE).read_text()
    copied: set[str] = set()
    for line in dockerfile.splitlines():
        words = [word for word in line.split() if not word.startswith("--")]
        if words[:1] == ["COPY"] and "--from=" not in line:
            for source in words[1:-1]:
                copied.update(path.relative_to(_ROOT).as_posix() for path in _ROOT.glob(source))
    listed = set(re.findall(r'^    "([^"]+)",$', (_ROOT / _RUNNER).read_text(), re.MULTILINE))
    pending = {"deploy/tests/test_worker_kubernetes_integration.py"}
    needed: set[str] = set()
    while pending:
        path = pending.pop()
        needed.add(path)
        pending |= _local_imports(_ROOT / path) - needed
    assert "deploy/tests/worker_native_fixture.py" in needed
    assert "deploy/tests/test_worker_lifecycle_integration.py" in needed
    # The run hashes every module of the cases, and the controller image contains each.
    tls_fixture = "packages/audit/tests/tls_fixture.py"
    assert "COPY --from=records-tls-fixture /tls_fixture.py" in dockerfile
    assert needed <= copied | {tls_fixture}
    assert needed <= listed
    assert {_RUNNER, _DOCKERFILE, "deploy/qualification_evidence.py"} <= listed
    assert all((_ROOT / name).is_file() for name in listed)


def _workflow(name: str) -> dict[str, Any]:
    yaml = importlib.import_module("yaml")
    workflow: dict[str, Any] = yaml.load(
        (_ROOT / ".github/workflows" / name).read_text(), Loader=yaml.BaseLoader
    )
    return workflow


def _selected(workflow: str, changed: str, output: Path) -> bool:
    selection = _workflow(workflow)["jobs"]["scope"]["steps"][1]["run"]
    comparison = '"$(git diff --name-only --no-renames HEAD^1 HEAD)"'
    output.write_text("")
    subprocess.run(
        ["bash", "-e", "-o", "pipefail", "-c", selection.replace(comparison, '"${CHANGED}"')],
        env={
            "EVENT_NAME": "pull_request",
            "CHANGED": changed,
            "GITHUB_OUTPUT": str(output),
            "PATH": os.environ["PATH"],
        },
        capture_output=True,
        text=True,
        check=True,
    )
    return output.read_text() == "required=true\n"


def test_cluster_stage_runs_after_the_candidate_build_it_downloads(tmp_path: Path) -> None:
    cluster = _workflow("kubernetes-qualification.yml")
    jobs = cluster["jobs"]
    steps = {
        name: {step["name"]: step for step in jobs[name]["steps"]} for name in ("images", "cluster")
    }

    # Without the candidate build's artifacts in the same run the stage cannot start.
    assert set(cluster["on"]) == {"workflow_call"}
    assert cluster["permissions"] == {"contents": "read"}
    for job, name in (
        ("images", "worker-dependency-candidate"),
        ("cluster", "worker-gateway-candidate"),
        ("cluster", "kubernetes-qualification-images"),
    ):
        assert any(
            step.get("with", {}).get("name") == name + "-${{ github.sha }}"
            for step in steps[job].values()
        )
    verify = steps["cluster"]["Verify the evidence for this commit"]
    assert '--commit "${GITHUB_SHA}"' in verify["run"]
    # The check of the stage keeps its name and requires every cluster job.
    assert jobs["qualification"]["name"] == "Kubernetes qualification"
    assert jobs["qualification"]["needs"] == ["scope", "images", "cluster"]
    assert jobs["qualification"]["if"] == "${{ !cancelled() }}"
    for caller in ("pull-request-validation.yml", "native-qualification.yml"):
        job = _workflow(caller)["jobs"]["kubernetes-qualification"]
        if caller == "native-qualification.yml":
            assert job["needs"] == ["native-qualification", "verify-published-images"]
            assert job["with"]["published-images"] == "${{ github.ref == 'refs/heads/main' }}"
        else:
            assert job["needs"] == "native-qualification"
            assert "published-images" not in job.get("with", {})
        assert job["uses"] == "./.github/workflows/kubernetes-qualification.yml"
    # Every change that selects the cluster stage also selects the candidate build.
    output = tmp_path / "output"
    for changed in (
        ".github/workflows/kubernetes-qualification.yml",
        ".github/workflows/worker-candidate.yml",
        ".github/workflows/pull-request-validation.yml",
        "packages/gateway/changed.py",
        "packages/schemas/changed.py",
        "deploy/changed.py",
        "images/changed",
        "reference-platform/changed",
    ):
        assert _selected("kubernetes-qualification.yml", changed, output)
        assert _selected("worker-candidate.yml", changed, output)
    assert not _selected("kubernetes-qualification.yml", "documentation/index.md", output)


def test_each_cluster_test_module_runs_in_exactly_one_stage() -> None:
    job = _workflow("kubernetes-qualification.yml")["jobs"]["cluster"]
    stages = {
        stage: job["env"][stage.upper().replace("-", "_") + "_TESTS"].split()
        for stage in ("platform", "hosted", "end-to-end", "gateways", "suspend", "restore")
    }
    modules = {path.name for path in (_ROOT / "reference-platform/tests/cluster").glob("test_*.py")}
    prefix = "../tests/cluster/"
    platform = stages["platform"]
    ignored = {item.removeprefix("--ignore=" + prefix) for item in platform[1:]}
    named = [
        item.removeprefix(prefix)
        for stage in ("hosted", "end-to-end", "gateways", "suspend", "restore")
        for item in stages[stage]
    ]

    (release, routine) = re.findall(r"fromJSON\('([^']+)'\)", job["strategy"]["matrix"]["stage"])
    assert json.loads(release) == ["gateways"]
    assert set(json.loads(routine)) == {*stages, "worker"}
    # The platform stage runs every module that another stage does not.
    assert platform[0] == "../tests/cluster"
    assert all(item.startswith("--ignore=" + prefix) for item in platform[1:])
    # The identity provider stage needs its own installation and runs outside the workflow.
    manual = {"test_identity_provider.py"}
    assert ignored == set(named) | manual
    assert set(named) | manual <= modules
    assert len(named) == len(set(named))
    # The update by a rollout runs on a platform that no earlier test changed, and the
    # removal of every node follows it on the same cluster.
    assert stages["suspend"] == [
        prefix + "test_platform_update.py",
        prefix + "test_suspend_resume.py",
    ]
    steps = {step["name"]: step for step in job["steps"]}
    create = steps["Create the kind cluster with Calico, Agent Sandbox and Envoy Gateway"]
    assert create["env"]["CLUSTER_OPTION"] == (
        "${{ matrix.stage == 'platform' && '--gpu-node' || '' }}"
    )
    chart = steps["Test the installed chart"]
    assert chart["if"] == "matrix.stage != 'worker'"
    for stage in stages:
        variable = stage.upper().replace("-", "_") + "_TESTS"
        assert f'"${{{variable}}}"' in chart["run"]
    assert 'tests+=(--deselect "${BATCH_RECONCILIATION_TEST#../}")' in chart["run"]
    assert 'suspend) read -ra tests <<<"${SUSPEND_TESTS}" ;;' in chart["run"]
    assert 'tests=("${END_TO_END_TESTS}" "${BATCH_RECONCILIATION_TEST}")' in chart["run"]
    path, case = job["env"]["BATCH_RECONCILIATION_TEST"].split("::")
    assert path == prefix + "test_gateway_lifetimes.py"
    assert (
        case == "test_the_next_launch_reconciles_an_operation_left_submitting_before_a_new_dispatch"
    )
    assert (
        "inputs.published-images && matrix.stage == 'hosted'"
        in chart["env"]["PUBLISHED_IMAGE_RECORD"]
    )
    assert '"${tests[@]}"' in chart["run"]
    for name in (
        "Qualify managed workers on the Kubernetes driver",
        "Verify the evidence for this commit",
    ):
        assert steps[name]["if"] == "matrix.stage == 'worker'"


def test_create_release_requires_full_gateway_lifetimes_from_the_current_attempt() -> None:
    workflow = _workflow("kubernetes-qualification.yml")
    job = workflow["jobs"]["cluster"]
    steps = {step["name"]: step for step in job["steps"]}
    release = _workflow("create-release.yml")["jobs"]
    assert workflow["on"]["workflow_call"]["inputs"]["release-lifetimes"]["default"] == "false"
    assert job["env"]["HEARTWOOD_CONNECTION_SECONDS"] == (
        "${{ inputs.release-lifetimes && 1800 || 360 }}"
    )
    assert job["env"]["HEARTWOOD_TURN_SECONDS"] == (
        "${{ inputs.release-lifetimes && 7200 || 840 }}"
    )
    assert job["timeout-minutes"] == (
        "${{ matrix.stage == 'gateways' && (inputs.release-lifetimes && 210 || 75) || 60 }}"
    )
    gate_job = release["gateway-lifetimes"]
    assert gate_job["needs"] == "verify"
    assert gate_job["uses"] == "./.github/workflows/kubernetes-qualification.yml"
    assert gate_job["with"] == {
        "published-images": "true",
        "release-lifetimes": "true",
    }
    assert steps["Download the pinned gateway build"]["if"] == "${{ !inputs.release-lifetimes }}"
    image_build = (
        "Build the gateway and controller images and push them with the worker and OpenShell images"
    )
    assert steps[image_build]["if"] == "${{ !inputs.release-lifetimes }}"
    assert steps["Prepare the pinned runtime images for the lifetime tests"]["if"] == (
        "inputs.release-lifetimes"
    )
    archive = steps["Retain full gateway lifetime evidence"]["with"]
    assert archive["name"] == "gateway-lifetimes-${{ github.run_attempt }}-${{ github.sha }}"
    for job_name, gate in (
        ("prepare", "Attest native release assets"),
        ("publish", "Verify candidate, editable draft, and assets"),
    ):
        assert "gateway-lifetimes" in release[job_name]["needs"]
        by_name = {step["name"]: step for step in release[job_name]["steps"]}
        download = "Require full gateway lifetime evidence from this attempt"
        assert list(by_name).index(download) < list(by_name).index(gate)
        assert by_name[download]["with"] == {"name": archive["name"], "path": "dist"}
    assert archive["path"] in by_name[gate]["run"]


@pytest.mark.parametrize(
    ("event", "ref", "protected", "published", "passes"),
    [
        ("workflow_dispatch", "refs/heads/main", "true", "true", True),
        ("push", "refs/heads/main", "true", "true", False),
        ("workflow_dispatch", "refs/heads/other", "true", "true", False),
        ("workflow_dispatch", "refs/heads/main", "false", "true", False),
        ("workflow_dispatch", "refs/heads/main", "true", "false", False),
    ],
)
def test_full_gateway_lifetimes_require_protected_main_and_published_images(
    tmp_path: Path, event: str, ref: str, protected: str, published: str, passes: bool
) -> None:
    script = _workflow("kubernetes-qualification.yml")["jobs"]["scope"]["steps"][1]["run"]
    output = tmp_path / "output"
    completed = subprocess.run(
        ["bash", "-e", "-c", script],
        env={
            "EVENT_NAME": event,
            "GITHUB_REF": ref,
            "GITHUB_REF_PROTECTED": protected,
            "GITHUB_OUTPUT": str(output),
            "PUBLISHED_IMAGES": published,
            "RELEASE_LIFETIMES": "true",
        },
        capture_output=True,
        text=True,
    )
    assert (completed.returncode == 0) is passes
    assert output.exists() is passes
    if passes:
        assert output.read_text() == "required=true\n"


@pytest.mark.parametrize(
    ("job", "step"),
    [
        ("images", "Require the published record for this commit"),
        ("cluster", "Select the verified platform images"),
    ],
)
@pytest.mark.parametrize(
    ("record", "passes"),
    [
        ({"commit": _COMMIT}, True),
        ({"commit": "2" * 40}, False),
        ({"commit": _COMMIT, "source_ref": "refs/heads/topic"}, False),
    ],
)
def test_published_images_are_installed_only_from_a_main_record(
    tmp_path: Path, job: str, step: str, record: dict[str, str], passes: bool
) -> None:
    steps = _workflow("kubernetes-qualification.yml")["jobs"][job]["steps"]
    (script,) = (item["run"] for item in steps if item.get("name") == step)
    for directory in ("test-results", "test-results/kubernetes-qualification"):
        (tmp_path / directory).mkdir(parents=True, exist_ok=True)
        (tmp_path / directory / "published-images.json").write_text(
            json.dumps(record | {"images": {}})
        )
    completed = subprocess.run(
        ["bash", "-e", "-c", script],
        cwd=tmp_path,
        env={
            "PATH": os.environ["PATH"],
            "GITHUB_SHA": _COMMIT,
            "GITHUB_ENV": str(tmp_path / "env"),
        },
        capture_output=True,
        text=True,
    )
    assert (completed.returncode == 0) is passes


@pytest.mark.parametrize(
    "change", ["", "short stream", "short turn", "skipped", "failed", "partial", "duplicate"]
)
def test_lifetime_evidence_requires_both_passing_full_duration_cases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    monkeypatch.syspath_prepend(str(_ROOT / "reference-platform/tools"))
    verifier = importlib.import_module("verify_gateway_lifetimes")
    job = _workflow("kubernetes-qualification.yml")["jobs"]["cluster"]
    lifetime_tests = job["env"]["LIFETIME_TESTS"]
    selected = [test.split("::")[-1] for test in lifetime_tests.split()]
    assert selected == [verifier.STREAM, verifier.TURN]
    platform = tmp_path / "reference-platform"
    services = platform / "services"
    services.mkdir(parents=True)
    (services / "pyproject.toml").write_bytes(
        (_ROOT / "reference-platform/services/pyproject.toml").read_bytes()
    )
    cluster = platform / "tests/cluster"
    cluster.mkdir(parents=True)
    (cluster / "conftest.py").write_text(
        "def pytest_addoption(parser):\n"
        '    parser.addoption("--cluster-context")\n'
        '    parser.addoption("--staging-image")\n'
    )
    outcome = {
        "skipped": "pytest.skip('fixture')",
        "failed": "pytest.fail('fixture')",
        "duplicate": "record_property('monotonic_seconds', 7210)",
    }.get(change, "")
    stream_time = 360 if change == "short stream" else 1800.1
    turn_time = 840 if change == "short turn" else 7200.1
    (cluster / "test_gateway_lifetimes.py").write_text(
        "import pytest\n"
        f"def {verifier.STREAM}(record_property):\n"
        f"    record_property('monotonic_seconds', {stream_time})\n"
        f"def {verifier.TURN}(record_property):\n"
        f"    record_property('monotonic_seconds', {turn_time})\n"
        f"    {outcome}\n"
    )
    if change == "partial":
        lifetime_tests = lifetime_tests.split()[0]
    chart = next(step for step in job["steps"] if step["name"] == "Test the installed chart")
    selection, _, preparation = chart["run"].partition("uv sync --locked\n")
    _, _, invocation = preparation.partition("uv run pytest")
    # Run the workflow's exact pytest invocation from services. Only CI's dependency
    # setup and cluster log follower are omitted in this synthetic checkout.
    completed = subprocess.run(
        [
            "bash",
            "-e",
            "-c",
            'uv() { shift 2; "${PYTHON}" -m pytest "$@"; }\n'
            f"{selection}uv run pytest{invocation}",
        ],
        cwd=services,
        env={
            **os.environ,
            "PYTHON": sys.executable,
            "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
            "PYTEST_ADDOPTS": "",
            "RELEASE_LIFETIMES": "true",
            "LIFETIME_TESTS": lifetime_tests,
            "WORKER_IMAGE": "unused",
        },
        capture_output=True,
        text=True,
    )
    assert completed.returncode == (1 if change == "failed" else 0), completed.stdout
    report = tmp_path / "test-results/kubernetes-qualification/platform-chart.xml"
    if change:
        with pytest.raises(ValueError, match="gateway lifetime"):
            verifier.verify(report)
    else:
        verifier.verify(report)


@pytest.mark.parametrize(
    ("required", "results", "passes"),
    [
        ("false", {"scope": "success", "images": "skipped", "cluster": "skipped"}, True),
        ("true", {"scope": "success", "images": "success", "cluster": "success"}, True),
        ("true", {"scope": "success", "images": "success", "cluster": "failure"}, False),
        ("true", {"scope": "success", "images": "failure", "cluster": "skipped"}, False),
        ("", {"scope": "failure", "images": "skipped", "cluster": "skipped"}, False),
    ],
)
def test_the_stage_check_passes_only_when_the_stage_passed_or_was_not_required(
    required: str, results: dict[str, str], passes: bool
) -> None:
    (step,) = _workflow("kubernetes-qualification.yml")["jobs"]["qualification"]["steps"]
    completed = subprocess.run(
        ["bash", "-e", "-o", "pipefail", "-c", step["run"]],
        env={
            "REQUIRED": required,
            "RESULTS": json.dumps({name: {"result": value} for name, value in results.items()}),
            "PATH": os.environ["PATH"],
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert (completed.returncode == 0) is passes


def test_the_session_is_launched_with_a_console_token_of_its_researcher(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.syspath_prepend(str(_ROOT / "deploy"))
    spec = importlib.util.spec_from_file_location("kubernetes_runner", _ROOT / _RUNNER)
    assert spec is not None
    assert spec.loader is not None
    runner = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(runner)
    redirect = "https://console.example.test/oauth/callback"
    signed_in: dict[str, str] = {}
    operations: list[tuple[str | None, Any]] = []

    class Keycloak(http.server.BaseHTTPRequestHandler):
        """Keycloak's sign-in, token and exchange endpoints, and the control service."""

        def _answer(self, status: int, body: dict[str, Any], **headers: str) -> None:
            data = json.dumps(body).encode()
            self.send_response(status)
            for name, value in headers.items():
                self.send_header(name, value)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self) -> None:
            query = parse_qs(urlsplit(self.path).query)
            assert self.path.startswith("/realm/auth?")
            assert query["client_id"] == ["heartwood-console"]
            assert query["redirect_uri"] == [redirect]
            assert query["code_challenge_method"] == ["S256"]
            signed_in.update(state=query["state"][0], challenge=query["code_challenge"][0])
            page = (
                f'<form id="kc-form-login" action="http://{self.headers["Host"]}'
                '/realm/login?session=1&amp;tab=2">'
            ).encode()
            self.send_response(200)
            self.send_header("Set-Cookie", "KC_RESTART=synthetic; Path=/realm")
            self.send_header("Content-Length", str(len(page)))
            self.end_headers()
            self.wfile.write(page)

        def do_POST(self) -> None:
            body = self.rfile.read(int(self.headers["Content-Length"])).decode()
            if self.path == "/v1/operations/proposals":
                assert self.headers["Authorization"] == "Bearer control-token"
                self._answer(200, {"operation": json.loads(body), "proposal_sha256": "a" * 64})
                return
            if self.path == "/v1/operations":
                operations.append((self.headers["Authorization"], json.loads(body)))
                self._answer(
                    200,
                    {
                        "session": "0123456789abcdef",
                        "origin": "https://example",
                        "proposal_sha256": "a" * 64,
                        "outcome": "applied",
                        "sequence": 1,
                    },
                )
                return
            form = {name: values[0] for name, values in parse_qs(body).items()}
            if self.path == "/realm/login?session=1&tab=2":
                # The form keeps the cookie of the sign-in page.
                assert self.headers["Cookie"] == "KC_RESTART=synthetic"
                assert form == {"username": "researcher-one", "password": "synthetic-password"}
                location = f"{redirect}?state={signed_in['state']}&code=synthetic-code"
                self._answer(302, {}, Location=location)
                return
            assert self.path == "/realm/token"
            assert form["client_id"] == "heartwood-console"
            assert form["client_secret"] == "synthetic-client-secret"
            if form["grant_type"] == "authorization_code":
                verifier = hashlib.sha256(form["code_verifier"].encode()).digest()
                challenge = base64.urlsafe_b64encode(verifier).rstrip(b"=").decode()
                assert challenge == signed_in["challenge"]
                assert (form["code"], form["redirect_uri"]) == ("synthetic-code", redirect)
                self._answer(200, {"access_token": "console-sign-in"})
                return
            assert form["grant_type"] == "urn:ietf:params:oauth:grant-type:token-exchange"
            assert form["subject_token"] == "console-sign-in"
            assert (form["audience"], form["scope"]) == ("heartwood-control", "svc-control")
            self._answer(200, {"access_token": "control-token"})

        def log_message(self, *_arguments: object) -> None:
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Keycloak)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    origin = f"http://127.0.0.1:{server.server_port}"
    monkeypatch.setattr(runner, "_CONTROL", origin)
    monkeypatch.setattr(runner, "_REALM", origin + "/realm")
    launch = {"session": "0123456789abcdef", "namespace": "hw-s-0123456789abcdef"}
    realm = {"clients": [{"clientId": "heartwood-console", "redirectUris": [redirect]}]}
    sent: list[str] = []
    arguments_sent: list[str] = []

    def encoded(value: str) -> str:
        return base64.b64encode(value.encode()).decode()

    class Cluster:
        def json(self, *arguments: str) -> dict[str, Any]:
            kind, name, _, namespace = arguments
            return {
                ("configmap", "platform-ca", "heartwood-platform"): {
                    "data": {"ca.crt": _authority()}
                },
                ("configmap", "keycloak-realm", "heartwood-platform"): {
                    "data": {"heartwood-realm.json": json.dumps(realm)}
                },
                ("secret", "heartwood-console-keycloak", "heartwood-platform"): {
                    "data": {"client-secret": encoded("synthetic-client-secret")}
                },
                ("secret", "keycloak-researchers", "heartwood-platform"): {
                    "data": {"researcher-one": encoded("synthetic-password")}
                },
                ("secret", f"hw-gw-{launch['session']}", "heartwood-sessions"): {
                    "data": {"launch.json": encoded(json.dumps(launch))}
                },
            }[(kind, name, namespace)]

        def kubectl(self, *arguments: str, stdin: str | None = None) -> str:
            assert stdin is not None
            arguments_sent.extend(arguments)
            # The first attempt reaches the pod shortened, as kubectl exec can deliver it.
            delivered = stdin[:-3] if not sent else stdin
            sent.append(delivered)
            script, *values = arguments[arguments.index("-c") + 1 :]
            return subprocess.run(
                [sys.executable, "-I", "-c", script, *values],
                input=delivered,
                capture_output=True,
                text=True,
                check=True,
            ).stdout

    try:
        launched = runner._launch(Cluster(), "session.launch")
    finally:
        server.shutdown()
    # The launch fields come from the gateway Secret's launch.json.
    assert launched == {**launch, "launch_requests": 1}
    assert len(sent) == 2
    # Only the complete input reached the pod, and the operation carried the exchanged token.
    assert operations == [
        (
            "Bearer control-token",
            {
                "operation": {"kind": "session.launch", "project": "demo"},
                "proposal_sha256": "a" * 64,
            },
        )
    ]
    # The password and the client secret reach the pod on standard input alone.
    assert not any(
        secret in argument
        for argument in arguments_sent
        for secret in ("synthetic-password", "synthetic-client-secret")
    )


def _authority() -> str:
    """Return a synthetic CA certificate, which the launch script loads as its trust."""
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Synthetic Platform CA")])
    now = datetime.now(UTC)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=1))
        .not_valid_after(now + timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .sign(key, hashes.SHA256())
    )
    return certificate.public_bytes(serialization.Encoding.PEM).decode()
