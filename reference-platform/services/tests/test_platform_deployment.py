# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""Tests of the deployment workflow's client against a simulated GitHub CLI, deployment
function and console."""

from __future__ import annotations

import importlib.util
import json
import socket
import sys
from collections.abc import Callable
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
import yaml

_ROOT = Path(__file__).resolve().parents[3]
_TOOLS = _ROOT / "reference-platform/tools"
_REPOSITORY = "example-owner/heartwood"
_COMMIT = "b" * 40
_RUN = "4242"
_FUNCTION = "https://heartwood-deployment-abc123-uc.a.run.app"
_CONSOLE = "https://dev.heartwood.example.org"
_ISSUER = "https://id.dev.heartwood.example.org/realms/heartwood"
_TOKENS = {"DEPLOYMENT_ID_TOKEN": "identity-token", "GITHUB_TOKEN": "github-token"}


def _load() -> ModuleType:
    if str(_TOOLS) not in sys.path:
        sys.path.insert(0, str(_TOOLS))
    specification = importlib.util.spec_from_file_location(
        "platform_deployment", _TOOLS / "platform_deployment.py"
    )
    assert specification is not None
    assert specification.loader is not None
    module = importlib.util.module_from_spec(specification)
    specification.loader.exec_module(module)
    return module


platform_deployment = _load()
publish_images = sys.modules["publish_images"]


def _record(commit: str = _COMMIT) -> dict[str, Any]:
    return {
        "commit": commit,
        "images": {
            name: {
                "repository": f"ghcr.io/example-owner/heartwood-{name}",
                "tag": f"sha-{commit}",
                "digest": "sha256:" + f"{index + 1:x}" * 64,
            }
            for index, name in enumerate(publish_images.IMAGES)
        },
        "worker_interpreter": "/opt/heartwood/python/bin/python3.12",
    }


class GitHub:
    """The GitHub CLI: the run, its jobs, its artifact and the record's attestation."""

    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.run: dict[str, Any] = {
            "id": int(_RUN),
            "path": ".github/workflows/native-qualification.yml",
            "head_branch": "main",
            "head_sha": _COMMIT,
            "event": "push",
            "conclusion": "failure",
            "head_repository": {"full_name": _REPOSITORY},
        }
        self.jobs: list[dict[str, Any]] = [
            {"name": "Native Worker Qualification", "conclusion": "success", "head_sha": _COMMIT},
            {
                "name": "Verify the published platform images",
                "conclusion": "success",
                "head_sha": _COMMIT,
            },
            {"name": "Kubernetes Qualification", "conclusion": "failure", "head_sha": _COMMIT},
        ]
        self.record = _record()
        self.bundles = [{"mediaType": "application/vnd.dev.sigstore.bundle.v0.3+json"}]

    def __call__(self, arguments: list[str], directory: Path | None) -> str:
        self.calls.append(arguments)
        assert arguments[0] == "gh"
        if arguments[1:] == ["api", f"repos/{_REPOSITORY}/actions/runs/{_RUN}"]:
            return json.dumps(self.run)
        if arguments[1:4] == ["api", "--paginate", "--slurp"]:
            assert arguments[4] == f"repos/{_REPOSITORY}/actions/runs/{_RUN}/jobs"
            # Two pages, as the API returns the jobs of a large run.
            return json.dumps([{"jobs": self.jobs[:1]}, {"jobs": self.jobs[1:]}])
        if arguments[1:3] == ["run", "download"]:
            assert arguments[3:7] == [_RUN, "--repo", _REPOSITORY, "--name"]
            assert arguments[7] == f"verified-platform-images-{_COMMIT}"
            output = Path(arguments[9])
            (output / "published-images.json").write_text(json.dumps(self.record, indent=2) + "\n")
            (output / "published-values.yaml").write_text("images: {}\n")
            return ""
        if arguments[1:3] == ["attestation", "download"]:
            assert arguments[3:] == ["published-images.json", "--repo", _REPOSITORY]
            assert directory is not None
            if self.bundles:
                (directory / ("sha256:" + "a" * 64 + ".jsonl")).write_text(
                    "".join(json.dumps(bundle) + "\n" for bundle in self.bundles)
                )
            return ""
        raise AssertionError(f"unexpected command {arguments}")


def _main(
    *argv: str,
    environ: dict[str, str] | None = None,
    call: Any = None,  # noqa: ANN401
    runner: Any = None,  # noqa: ANN401
) -> int:
    def unexpected(*_: object) -> Any:  # noqa: ANN401
        raise AssertionError("the command starts no request or command")

    status: int = platform_deployment.main(
        list(argv), environ if environ is not None else {}, call or unexpected, runner or unexpected
    )
    return status


def _outputs(path: Path) -> dict[str, str]:
    return dict(line.split("=", 1) for line in path.read_text().splitlines())


def test_a_run_that_verified_its_images_names_the_published_commit(tmp_path: Path) -> None:
    github = GitHub()
    outputs = tmp_path / "outputs"
    status = _main(
        "published",
        "--repository",
        _REPOSITORY,
        "--run",
        _RUN,
        environ={"GITHUB_OUTPUT": str(outputs)},
        runner=github,
    )
    # The run failed in a later job; the verification of its images is what counts.
    assert status == 0
    assert _outputs(outputs) == {"verified": "true", "commit": _COMMIT, "run": _RUN}


@pytest.mark.parametrize(
    "change",
    [
        lambda github: github.jobs[1].update(conclusion="failure"),
        lambda github: github.jobs[1].update(conclusion="skipped"),
        lambda github: github.jobs.pop(1),
        lambda github: github.jobs[1].update(head_sha="c" * 40),
    ],
)
def test_a_run_without_verified_images_fails_or_is_skipped(
    tmp_path: Path,
    change: Callable[[GitHub], object],
    capsys: pytest.CaptureFixture[str],
) -> None:
    github = GitHub()
    change(github)
    arguments = ("published", "--repository", _REPOSITORY, "--run", _RUN)
    assert _main(*arguments, runner=github) == 1
    assert "did not publish and verify" in capsys.readouterr().err
    outputs = tmp_path / "outputs"
    status = _main(
        *arguments,
        "--skip-unpublished",
        environ={"GITHUB_OUTPUT": str(outputs)},
        runner=github,
    )
    assert status == 0
    assert _outputs(outputs) == {"verified": "false", "commit": "", "run": _RUN}


@pytest.mark.parametrize(
    "change",
    [
        {"path": ".github/workflows/other.yml"},
        {"head_branch": "feature"},
        {"event": "pull_request"},
        {"head_repository": {"full_name": "fork/heartwood"}},
        {"head_sha": "main"},
        {"id": 7},
    ],
)
def test_only_a_native_qualification_run_of_the_repository_on_main_counts(
    change: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    github = GitHub()
    github.run.update(change)
    arguments = ("published", "--repository", _REPOSITORY, "--run", _RUN, "--skip-unpublished")
    assert _main(*arguments, runner=github) == 1
    assert "is no Native Qualification run" in capsys.readouterr().err


def test_a_run_of_another_commit_than_the_requested_one_is_refused(
    capsys: pytest.CaptureFixture[str],
) -> None:
    arguments = ("published", "--repository", _REPOSITORY, "--run", _RUN, "--commit", "c" * 40)
    assert _main(*arguments, runner=GitHub()) == 1
    assert "not of " + "c" * 40 in capsys.readouterr().err


def test_select_downloads_the_verified_record_and_its_bundles(tmp_path: Path) -> None:
    github = GitHub()
    output = tmp_path / "published"
    status = _main(
        "select",
        "--repository",
        _REPOSITORY,
        "--run",
        _RUN,
        "--commit",
        _COMMIT,
        "--output",
        str(output),
        runner=github,
    )
    assert status == 0
    assert json.loads((output / "published-images.json").read_text()) == github.record
    assert (output / "attestations.jsonl").read_text() == json.dumps(github.bundles[0]) + "\n"
    assert not list(output.glob("sha256:*"))


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (lambda github: github.record.update(commit="c" * 40), "is not one of published images"),
        (
            lambda github: github.record["images"].pop("deployment"),
            "is not one of published images",
        ),
        (lambda github: github.bundles.clear(), "no attestation of the record"),
        (lambda github: github.jobs.pop(1), "did not publish and verify"),
    ],
)
def test_select_fails_without_a_record_of_the_commit_and_its_attestation(
    tmp_path: Path,
    change: Callable[[GitHub], object],
    message: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    github = GitHub()
    change(github)
    arguments = ("select", "--repository", _REPOSITORY, "--run", _RUN, "--commit", _COMMIT)
    assert _main(*arguments, "--output", str(tmp_path / "published"), runner=github) == 1
    assert message in capsys.readouterr().err


class Function:
    """The deployment function: one answer for each request, with what it received."""

    def __init__(self, *answers: tuple[int, Any]) -> None:
        self.answers = list(answers)
        self.requests: list[tuple[str, str, dict[str, str], Any]] = []

    def __call__(
        self, method: str, url: str, headers: dict[str, str], body: bytes | None
    ) -> tuple[int, bytes, str]:
        self.requests.append((method, url, headers, None if body is None else json.loads(body)))
        status, answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        return status, answer if isinstance(answer, bytes) else json.dumps(answer).encode(), ""


def _selected(tmp_path: Path) -> Path:
    directory = tmp_path / "published"
    arguments = ("select", "--repository", _REPOSITORY, "--run", _RUN, "--commit", _COMMIT)
    assert _main(*arguments, "--output", str(directory), runner=GitHub()) == 0
    return directory


def _request(directory: Path, *extra: str) -> tuple[str, ...]:
    return (
        "request",
        "--function-url",
        _FUNCTION,
        "--environment",
        "dev",
        "--commit",
        _COMMIT,
        "--directory",
        str(directory),
        *extra,
    )


def test_a_request_sends_the_record_its_digests_and_bundles_to_the_function(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = _selected(tmp_path)
    function = Function((202, {"outcome": "started", "deployed": "a" * 40}))
    outputs = tmp_path / "outputs"
    environ = {**_TOKENS, "GITHUB_OUTPUT": str(outputs)}
    assert _main(*_request(directory), environ=environ, call=function) == 0
    ((method, url, headers, body),) = function.requests
    assert (method, url) == ("POST", f"{_FUNCTION}/deployments")
    assert headers["Authorization"] == "Bearer identity-token"
    record = _record()
    assert body == {
        "environment": "dev",
        "commit": _COMMIT,
        "images": {name: image["digest"] for name, image in record["images"].items()},
        # The text of the record, whose digest the attestation names.
        "record": (directory / "published-images.json").read_text(),
        "attestations": [{"mediaType": "application/vnd.dev.sigstore.bundle.v0.3+json"}],
        "github_token": "github-token",
        "validate_only": False,
    }
    assert _outputs(outputs) == {"outcome": "started", "deployed": "a" * 40}
    # Neither token reaches the log.
    printed = capsys.readouterr()
    assert "identity-token" not in printed.out + printed.err
    assert "github-token" not in printed.out + printed.err


def test_a_validation_asks_for_no_rollout(tmp_path: Path) -> None:
    function = Function((200, {"outcome": "valid", "deployed": "a" * 40}))
    outputs = tmp_path / "outputs"
    environ = {**_TOKENS, "GITHUB_OUTPUT": str(outputs)}
    arguments = _request(_selected(tmp_path), "--validate-only")
    assert _main(*arguments, environ=environ, call=function) == 0
    assert function.requests[0][3]["validate_only"] is True
    assert _outputs(outputs)["outcome"] == "valid"


@pytest.mark.parametrize(
    ("status", "answer"),
    [
        (409, {"error": "running", "detail": "a rollout runs"}),
        (409, {"error": "older", "detail": "older than the deployed commit"}),
        (403, {"error": "unverified-record", "detail": "no attestation verifies the record"}),
        (403, b"<html>Forbidden</html>"),
        (200, {"outcome": "other"}),
    ],
)
def test_a_refusal_fails_the_request_with_its_reason(
    tmp_path: Path,
    status: int,
    answer: dict[str, str] | bytes,
    capsys: pytest.CaptureFixture[str],
) -> None:
    function = Function((status, answer))
    assert _main(*_request(_selected(tmp_path)), environ=_TOKENS, call=function) == 1
    error = capsys.readouterr().err
    assert "refused the request" in error
    if isinstance(answer, dict) and "error" in answer:
        assert f"{answer['error']}: {answer['detail']}" in error
    assert "identity-token" not in error


def test_a_request_without_an_answer_has_the_status_zero() -> None:
    # A port on which nothing listens: the connection is refused.
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    assert platform_deployment.http("GET", f"http://127.0.0.1:{port}/", {}, None) == (0, b"", "")


def test_a_wait_outlasts_requests_without_an_answer(tmp_path: Path) -> None:
    function = Function((0, b""), (0, b""), _rollout("succeeded", deployed=_COMMIT))
    succeeded, outputs, sleeps = _wait(function, tmp_path)
    assert succeeded
    assert outputs == {"state": "succeeded"}
    assert len(sleeps) == 2


def test_a_request_that_the_function_does_not_answer_fails(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    function = Function((0, b""))
    assert _main(*_request(_selected(tmp_path)), environ=_TOKENS, call=function) == 1
    assert "did not answer" in capsys.readouterr().err


def test_a_superseded_commit_ends_the_automatic_deployment_without_an_error(
    tmp_path: Path,
) -> None:
    function = Function((409, {"error": "older", "detail": "older than the deployed commit"}))
    outputs = tmp_path / "outputs"
    environ = {**_TOKENS, "GITHUB_OUTPUT": str(outputs)}
    arguments = _request(_selected(tmp_path), "--allow-superseded")
    assert _main(*arguments, environ=environ, call=function) == 0
    assert _outputs(outputs) == {"outcome": "superseded"}
    # Only an older commit is passed over.
    running = Function((409, {"error": "running", "detail": "a rollout runs"}))
    assert _main(*arguments, environ=environ, call=running) == 1


def test_a_record_that_changed_since_its_download_fails_the_request(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = _selected(tmp_path)
    record = _record()
    del record["images"]["deployment"]
    (directory / "published-images.json").write_text(json.dumps(record))
    assert _main(*_request(directory), environ=_TOKENS) == 1
    assert "the record names other images" in capsys.readouterr().err


@pytest.mark.parametrize("missing", ["DEPLOYMENT_ID_TOKEN", "GITHUB_TOKEN"])
def test_a_request_needs_both_tokens(tmp_path: Path, missing: str) -> None:
    environ = {name: value for name, value in _TOKENS.items() if name != missing}
    assert _main(*_request(_selected(tmp_path)), environ=environ) == 1


@pytest.mark.parametrize(
    "url", ["http://function.example.test", f"{_FUNCTION}/deployments", "function", f"{_FUNCTION}/"]
)
def test_the_identity_token_goes_only_to_an_https_origin(tmp_path: Path, url: str) -> None:
    arguments = list(_request(_selected(tmp_path)))
    arguments[2] = url
    assert _main(*arguments, environ=_TOKENS) == 1


def _rollout(state: str, reason: str = "", deployed: str = "a" * 40) -> tuple[int, Any]:
    rollout = {"commit": _COMMIT, "state": state, "reason": reason}
    return 200, {"environment": "dev", "deployed": deployed, "rollout": rollout}


def _wait(
    function: Function, tmp_path: Path, *extra: str, seconds: float = 30
) -> tuple[bool, dict[str, str], list[float]]:
    outputs = tmp_path / "outputs"
    sleeps: list[float] = []
    time = [0.0]

    def sleep(duration: float) -> None:
        sleeps.append(duration)
        time[0] += seconds

    arguments = platform_deployment.parse(
        ["wait", "--function-url", _FUNCTION, "--commit", _COMMIT, *extra]
    )
    try:
        platform_deployment.wait(
            arguments,
            {**_TOKENS, "GITHUB_OUTPUT": str(outputs)},
            function,
            sleep=sleep,
            clock=lambda: time[0],
        )
    except platform_deployment.DeploymentError as error:
        return False, {"error": str(error)}, sleeps
    return True, _outputs(outputs), sleeps


def test_the_wait_ends_when_the_rollout_succeeded_and_the_commit_is_deployed(
    tmp_path: Path,
) -> None:
    function = Function(
        _rollout("running"),
        (503, b""),
        _rollout("running"),
        _rollout("succeeded", deployed=_COMMIT),
    )
    succeeded, outputs, sleeps = _wait(function, tmp_path)
    assert succeeded
    assert outputs == {"state": "succeeded"}
    assert sleeps == [30, 30, 30]
    assert all(request[:2] == ("GET", f"{_FUNCTION}/deployments") for request in function.requests)
    assert all(
        request[2]["Authorization"] == "Bearer identity-token" for request in function.requests
    )


def test_a_failed_rollout_fails_the_wait_with_its_reason(tmp_path: Path) -> None:
    function = Function(
        _rollout("running"), _rollout("failed", "1 session gateway(s) still ran work")
    )
    succeeded, outputs, _ = _wait(function, tmp_path)
    assert not succeeded
    assert "failed: 1 session gateway(s) still ran work" in outputs["error"]
    without_reason = Function(_rollout("failed"))
    assert "the log of the rollout Job" in _wait(without_reason, tmp_path)[1]["error"]


def test_a_rollout_that_succeeded_without_deploying_the_commit_fails_the_wait(
    tmp_path: Path,
) -> None:
    succeeded, outputs, _ = _wait(Function(_rollout("succeeded")), tmp_path)
    assert not succeeded
    assert "failed" in outputs["error"]


def test_a_rollout_that_still_runs_at_the_end_of_the_time_is_left_to_the_next_step(
    tmp_path: Path,
) -> None:
    function = Function(_rollout("running"))
    succeeded, outputs, sleeps = _wait(function, tmp_path, "--timeout", "3000", seconds=30)
    assert succeeded
    assert outputs == {"state": "running"}
    assert len(sleeps) == 100
    # The last step of the job fails instead.
    succeeded, outputs, _ = _wait(Function(_rollout("running")), tmp_path, "--final")
    assert not succeeded
    assert "still runs" in outputs["error"]


def test_the_wait_fails_for_another_rollout_or_a_function_that_stops_answering(
    tmp_path: Path,
) -> None:
    other = (200, {"deployed": "a" * 40, "rollout": {"commit": "c" * 40, "state": "running"}})
    assert "runs no rollout of" in _wait(Function(other), tmp_path)[1]["error"]
    none = (200, {"deployed": "a" * 40, "rollout": None})
    assert "runs no rollout of" in _wait(Function(none), tmp_path)[1]["error"]
    succeeded, outputs, sleeps = _wait(Function((401, {"error": "unauthorized"})), tmp_path)
    assert not succeeded
    assert "does not answer (HTTP 401)" in outputs["error"]
    assert len(sleeps) == 19


class Console:
    """The console and the identity provider behind the Gateway."""

    def __init__(self) -> None:
        self.deployment: tuple[int, Any] = (200, {"commit": _COMMIT, "preview": True})
        self.unavailable = 0
        self.health: Any = {"status": "ok"}
        self.session = 401
        self.location = f"{_ISSUER}/protocol/openid-connect/auth?client_id=heartwood-console"
        self.issuer = _ISSUER
        self.requests: list[str] = []

    def __call__(
        self, method: str, url: str, headers: dict[str, str], body: bytes | None
    ) -> tuple[int, bytes, str]:
        assert method == "GET"
        assert body is None
        assert "Authorization" not in headers
        self.requests.append(url)
        if url == f"{_CONSOLE}/api/deployment":
            if self.unavailable:
                self.unavailable -= 1
                return 503, b"no healthy upstream", ""
            return self.deployment[0], json.dumps(self.deployment[1]).encode(), ""
        if url == f"{_CONSOLE}/healthz":
            return 200, json.dumps(self.health).encode(), ""
        if url == f"{_CONSOLE}/api/session":
            body = json.dumps({"error": "not signed in", "sign_in_url": "/oauth/sign-in"}).encode()
            return self.session, body, ""
        if url == f"{_CONSOLE}/oauth/sign-in":
            return 302, b"", self.location
        assert url == f"{_ISSUER}/.well-known/openid-configuration"
        return 200, json.dumps({"issuer": self.issuer}).encode(), ""


def _check(console: Console, *extra: str) -> tuple[bool, str, list[float]]:
    arguments = platform_deployment.parse(
        ["check", "--console-url", _CONSOLE, "--commit", _COMMIT, *extra]
    )
    sleeps: list[float] = []
    try:
        platform_deployment.check(arguments, console, sleep=sleeps.append)
    except platform_deployment.DeploymentError as error:
        return False, str(error), sleeps
    return True, "", sleeps


def test_the_check_passes_when_the_console_runs_the_commit_and_the_sign_in_answers() -> None:
    console = Console()
    console.unavailable = 2
    succeeded, _, sleeps = _check(console, "--preview")
    assert succeeded
    # The console restarted with the release and answered at the third request.
    assert sleeps == [30, 30]
    assert console.requests[-4:] == [
        f"{_CONSOLE}/healthz",
        f"{_CONSOLE}/api/session",
        f"{_CONSOLE}/oauth/sign-in",
        f"{_ISSUER}/.well-known/openid-configuration",
    ]


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (
            {"deployment": (200, {"commit": "a" * 40, "preview": True})},
            "reports commit " + "a" * 40,
        ),
        ({"deployment": (200, {"commit": None, "preview": False})}, "reports commit None"),
        ({"unavailable": 100}, "does not report its deployment (HTTP 503)"),
        ({"health": {"status": "starting"}}, "health check"),
        ({"session": 200}, "session check"),
        ({"location": "/oauth/sign-in?fresh=1"}, "without a redirect"),
        (
            {"location": "http://id.example.test/protocol/openid-connect/auth?x"},
            "without a redirect",
        ),
        ({"issuer": "https://other.example.test/realms/heartwood"}, "discovery"),
    ],
)
def test_the_check_fails_when_the_console_or_the_sign_in_is_not_as_deployed(
    change: dict[str, Any], message: str
) -> None:
    console = Console()
    for name, value in change.items():
        setattr(console, name, value)
    succeeded, error, _ = _check(console, "--preview")
    assert not succeeded
    assert message in error


def test_the_check_waits_for_a_console_that_still_reports_the_commit_before() -> None:
    console = Console()
    answers = iter([(200, {"commit": "a" * 40, "preview": True})] * 2)
    current = console.deployment
    read = console.__call__

    def stale_first(
        method: str, url: str, headers: dict[str, str], body: bytes | None
    ) -> tuple[int, bytes, str]:
        # The console of the release before answers until its pod is replaced.
        console.deployment = next(answers, current)
        return read(method, url, headers, body)

    arguments = platform_deployment.parse(
        ["check", "--console-url", _CONSOLE, "--commit", _COMMIT, "--preview"]
    )
    sleeps: list[float] = []
    platform_deployment.check(arguments, stale_first, sleep=sleeps.append)
    assert sleeps == [30, 30]


def test_the_check_requires_the_preview_state_of_the_environment() -> None:
    # The development environment has to say that it is a preview, and no other may.
    hidden = Console()
    hidden.deployment = (200, {"commit": _COMMIT, "preview": False})
    succeeded, error, _ = _check(hidden, "--preview")
    assert not succeeded
    assert "deployment.preview has to be true" in error
    assert _check(hidden)[0]
    succeeded, error, _ = _check(Console())
    assert not succeeded
    assert "deployment.preview has to be false" in error


@pytest.mark.parametrize(
    "argv",
    [
        ["published", "--repository", "owner", "--run", _RUN],
        ["published", "--repository", _REPOSITORY, "--run", "latest"],
        ["select", "--repository", _REPOSITORY, "--run", _RUN, "--commit", "main", "--output", "x"],
        ["wait", "--function-url", _FUNCTION, "--commit", "b" * 39],
    ],
)
def test_malformed_arguments_are_refused(argv: list[str]) -> None:
    with pytest.raises(SystemExit):
        platform_deployment.parse(argv)


# The workflows.

_WORKFLOWS = _ROOT / ".github/workflows"


def _workflow(name: str) -> dict[Any, Any]:
    loaded: dict[Any, Any] = yaml.safe_load((_WORKFLOWS / name).read_text(encoding="utf-8"))
    return loaded


def test_the_deployment_job_runs_in_the_environment_with_an_identity_token_only() -> None:
    text = (_WORKFLOWS / "platform-deployment.yml").read_text(encoding="utf-8")
    workflow = _workflow("platform-deployment.yml")
    assert workflow["permissions"] == {}
    (job,) = workflow["jobs"].values()
    assert job["environment"] == "${{ inputs.environment }}"
    assert job["permissions"] == {
        "contents": "read",
        "actions": "read",
        "attestations": "read",
        "id-token": "write",
    }
    # A dry run waits apart from the deployments, so it cannot replace one that waits.
    assert job["concurrency"] == {
        "group": "platform-deployment-${{ inputs.environment }}"
        "${{ inputs.dry_run && '-dry-run' || '' }}",
        "cancel-in-progress": False,
    }
    # No secret is stored for the deployment, and no credential file is written.
    assert "secrets." not in text
    identities = [
        step for step in job["steps"] if "google-github-actions/auth" in step.get("uses", "")
    ]
    assert len(identities) == 2
    for step in identities:
        assert step["uses"] == (
            "google-github-actions/auth@7c6bc770dae815cd3e89ee6cdf493a5fab2cc093"
        )
        assert step["with"] == {
            "workload_identity_provider": "${{ vars.WORKLOAD_IDENTITY_PROVIDER }}",
            "service_account": "${{ vars.DEPLOYMENT_SERVICE_ACCOUNT }}",
            "token_format": "id_token",
            "id_token_audience": "${{ vars.DEPLOYMENT_FUNCTION_URL }}",
            "id_token_include_email": True,
            "create_credentials_file": False,
            "export_environment_variables": False,
        }
    # Every action is pinned by commit, and no step connects to the cluster.
    for step in job["steps"]:
        if "uses" in step:
            assert len(step["uses"].partition("@")[2]) == 40, step["uses"]
        for tool in ("kubectl", "helm", "gcloud"):
            assert tool not in step.get("run", "")
    # Values of the event reach the commands as variables, never as text of a script.
    for step in job["steps"]:
        assert "${{" not in step.get("run", "")


def test_the_trigger_deploys_dev_from_a_verified_run() -> None:
    workflow = _workflow("continuous-deployment.yml")
    assert workflow["permissions"] == {}
    published, dev = workflow["jobs"]["published"], workflow["jobs"]["dev"]
    assert published["permissions"] == {"actions": "read", "contents": "read"}
    assert dev["needs"] == "published"
    assert dev["if"] == "needs.published.outputs.verified == 'true'"
    assert dev["uses"] == "./.github/workflows/platform-deployment.yml"
    assert dev["with"]["environment"] == "dev"
    # The development environment presents itself as a preview, which the job checks.
    assert dev["with"]["preview"] is True
    assert dev["with"]["commit"] == "${{ needs.published.outputs.commit }}"
    for step in published["steps"]:
        assert "${{" not in step.get("run", "")
    # The cloud's trust names this workflow file and the environment of the job.
    gke_project = _load_tool("gke_project")
    assert gke_project.DEPLOYMENT_WORKFLOW == ".github/workflows/platform-deployment.yml"
    assert gke_project.DEPLOYMENT_ENVIRONMENTS["dev"][1] == (
        ".github/workflows/continuous-deployment.yml"
    )
    assert (
        (_workflow("native-qualification.yml")["jobs"]["verify-published-images"]["name"])
        == platform_deployment.VERIFICATION_JOB
    )


def test_a_manual_run_checks_the_request_unless_asked_to_deploy() -> None:
    workflow = _workflow("continuous-deployment.yml")
    # PyYAML reads the key "on" as true.
    inputs = workflow[True]["workflow_dispatch"]["inputs"]
    assert inputs["dry_run"]["default"] is True
    assert workflow["jobs"]["dev"]["with"]["dry_run"] == (
        "${{ github.event_name == 'workflow_dispatch' && inputs.dry_run }}"
    )


def test_every_native_qualification_run_on_main_is_followed_by_a_deployment() -> None:
    workflow = _workflow("continuous-deployment.yml")
    assert workflow[True]["workflow_run"] == {
        "workflows": [_workflow("native-qualification.yml")["name"]],
        "types": ["completed"],
        "branches": ["main"],
    }
    published, dev = workflow["jobs"]["published"], workflow["jobs"]["dev"]
    (step,) = [step for step in published["steps"] if "run" in step]
    assert step["env"]["COMMIT"] == "${{ inputs.commit || github.event.workflow_run.head_sha }}"
    assert step["env"]["RUN"] == "${{ inputs.run || github.event.workflow_run.id }}"
    # Only a run that follows the qualification passes an unpublished commit over, and
    # the deployment follows the verification, not the conclusion of the run.
    assert step["env"]["AUTOMATIC"] == "${{ github.event_name == 'workflow_run' }}"
    assert "--skip-unpublished" in step["run"]
    assert "conclusion" not in json.dumps(workflow)
    assert dev["with"]["run"] == "${{ needs.published.outputs.run }}"
    assert dev["with"]["allow_superseded"] == "${{ github.event_name == 'workflow_run' }}"


def _load_tool(name: str) -> ModuleType:
    specification = importlib.util.spec_from_file_location(
        f"{name}_for_workflows", _TOOLS / f"{name}.py"
    )
    assert specification is not None
    assert specification.loader is not None
    module = importlib.util.module_from_spec(specification)
    sys.modules[f"{name}_for_workflows"] = module
    specification.loader.exec_module(module)
    return module
