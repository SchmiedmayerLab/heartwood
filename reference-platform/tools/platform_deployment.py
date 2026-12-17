# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""Ask an environment's deployment function for a rollout, from a GitHub Actions job.

``published`` checks that a run of the Native Qualification workflow on main published
and verified the images of a commit. ``select`` checks the same and downloads the
commit's record of published images with the attestation bundles of the record.
``request`` sends the commit, the record's digests, the record, its bundles and the job's
GitHub token to the deployment function, which decides whether it starts a rollout.
``wait`` asks the function until the rollout of the commit ended. ``check`` asks the
platform console for the commit it runs and whether it presents itself as a development
preview, and checks that the console and the sign-in answer.

The identity token for the function is read from ``DEPLOYMENT_ID_TOKEN`` and the GitHub
token from ``GITHUB_TOKEN``. Neither is printed, and the identity token goes only to the
function's address. Each command writes its results as step outputs to the file that
``GITHUB_OUTPUT`` names.

Usage: platform_deployment.py published --repository OWNER/NAME --run ID [--commit COMMIT]
           [--skip-unpublished]
       platform_deployment.py select --repository OWNER/NAME --run ID --commit COMMIT
           --output DIRECTORY
       platform_deployment.py request --function-url URL --environment NAME
           --commit COMMIT --directory DIRECTORY [--validate-only] [--allow-superseded]
       platform_deployment.py wait --function-url URL --commit COMMIT [--timeout SECONDS]
           [--final]
       platform_deployment.py check --console-url URL --commit COMMIT [--preview]
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from publish_images import WORKFLOW, RecordError, read_record

RECORD = "published-images.json"
ATTESTATIONS = "attestations.jsonl"
VERIFICATION_JOB = "Verify the published platform images"
_COMMIT = re.compile(r"[0-9a-f]{40}")
_RUN = re.compile(r"[1-9][0-9]{0,19}")
_REPOSITORY = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9._-]+")
_ORIGIN = re.compile(r"https://[a-z0-9]([a-z0-9.-]*[a-z0-9])?(:[0-9]{1,5})?")
_POLL_SECONDS = 30
# Consecutive requests that may fail while a rollout restarts the platform's services.
_ATTEMPTS = 20

# Calls an HTTP API: method, URL, headers and body; returns the status, the answer and
# the Location header.
Http = Callable[[str, str, dict[str, str], bytes | None], tuple[int, bytes, str]]
# Runs a command in a directory and returns its standard output.
Run = Callable[[list[str], Path | None], str]


class DeploymentError(Exception):
    """A step of the deployment failed or was refused."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_: object, **__: object) -> None:
        return None


def http(
    method: str, url: str, headers: dict[str, str], body: bytes | None
) -> tuple[int, bytes, str]:
    """Send one HTTPS request without following a redirect.

    A request that gets no answer, such as one that times out, has the status 0, so the
    callers count it like an answer that is not the expected one.
    """
    request = urllib.request.Request(url, data=body, headers=headers, method=method)
    opener = urllib.request.build_opener(_NoRedirect)
    try:
        # A request for a rollout may take the deployment function its limit of 120 seconds.
        with opener.open(request, timeout=150 if method == "POST" else 60) as response:
            return int(response.status), response.read(), response.headers.get("Location", "")
    except urllib.error.HTTPError as error:
        return error.code, error.read(), error.headers.get("Location", "")
    except OSError:
        return 0, b"", ""


def run_command(arguments: list[str], directory: Path | None) -> str:
    """Run a command and return its standard output; its error output goes to the log."""
    return subprocess.run(
        arguments, cwd=directory, check=True, stdout=subprocess.PIPE, text=True
    ).stdout


def _output(environ: Mapping[str, str], **values: str) -> None:
    """Write step outputs, and print them for the log."""
    for name, value in values.items():
        print(f"{name}: {value}")
    path = environ.get("GITHUB_OUTPUT")
    if path:
        with Path(path).open("a", encoding="utf-8") as outputs:
            for name, value in values.items():
                outputs.write(f"{name}={value}\n")


def _json(text: str | bytes) -> Any:  # noqa: ANN401
    try:
        return json.loads(text)
    except ValueError:
        return None


def published(repository: str, run: str, commit: str | None, runner: Run) -> str | None:
    """Return the commit whose images a run published and verified, or None.

    The run must be one of the Native Qualification workflow of this repository on main,
    for ``commit`` when one is given, and its verification job must have succeeded.
    """
    found = _json(runner(["gh", "api", f"repos/{repository}/actions/runs/{run}"], None))
    if not isinstance(found, dict):
        raise DeploymentError(f"GitHub describes no run {run}")
    head = str(found.get("head_sha", ""))
    if (
        str(found.get("id")) != run
        or found.get("path") != WORKFLOW
        or found.get("head_branch") != "main"
        or found.get("event") not in ("push", "workflow_dispatch")
        or (found.get("head_repository") or {}).get("full_name") != repository
        or not _COMMIT.fullmatch(head)
    ):
        raise DeploymentError(f"Run {run} is no Native Qualification run of {repository} on main")
    if commit is not None and head != commit:
        raise DeploymentError(f"Run {run} is of commit {head}, not of {commit}")
    pages = _json(
        runner(
            ["gh", "api", "--paginate", "--slurp", f"repos/{repository}/actions/runs/{run}/jobs"],
            None,
        )
    )
    jobs = [
        job
        for page in (pages if isinstance(pages, list) else [])
        for job in (page.get("jobs", []) if isinstance(page, dict) else [])
    ]
    verified = [
        job
        for job in jobs
        if job.get("name") == VERIFICATION_JOB
        and job.get("conclusion") == "success"
        and job.get("head_sha") == head
    ]
    return head if verified else None


def select(repository: str, run: str, commit: str, output: Path, runner: Run) -> None:
    """Download the verified record of a commit and the bundles of its attestation."""
    if published(repository, run, commit, runner) != commit:
        raise DeploymentError(f"Run {run} did not publish and verify the images of {commit}")
    output.mkdir(parents=True, exist_ok=True)
    runner(
        [
            "gh",
            "run",
            "download",
            run,
            "--repo",
            repository,
            "--name",
            f"verified-platform-images-{commit}",
            "--dir",
            str(output),
        ],
        None,
    )
    try:
        record = read_record(output / RECORD)
    except (OSError, ValueError, RecordError) as error:
        raise DeploymentError(f"The run's record is not one of published images: {error}") from None
    if record["commit"] != commit:
        raise DeploymentError(f"The run's record is of commit {record['commit']}")
    runner(["gh", "attestation", "download", RECORD, "--repo", repository], output)
    bundles = sorted(output.glob("sha256:*.jsonl"))
    if len(bundles) != 1:
        raise DeploymentError("GitHub returned no attestation of the record")
    bundles[0].rename(output / ATTESTATIONS)


def _function(url: str, environ: Mapping[str, str]) -> tuple[str, dict[str, str]]:
    if not _ORIGIN.fullmatch(url):
        raise DeploymentError("The function's address is an https origin without a path")
    token = environ.get("DEPLOYMENT_ID_TOKEN", "")
    if not token:
        raise DeploymentError("DEPLOYMENT_ID_TOKEN holds no identity token")
    return f"{url}/deployments", {"Authorization": f"Bearer {token}", "Accept": "application/json"}


def request(arguments: argparse.Namespace, environ: Mapping[str, str], call: Http) -> None:
    """Ask the function for the rollout and report its answer as the step's outcome."""
    address, headers = _function(arguments.function_url, environ)
    token = environ.get("GITHUB_TOKEN", "")
    if not token:
        raise DeploymentError("GITHUB_TOKEN holds no token")
    text = (arguments.directory / RECORD).read_text(encoding="utf-8")
    record = read_record(arguments.directory / RECORD)
    if record["commit"] != arguments.commit:
        raise DeploymentError(f"The record is of commit {record['commit']}")
    lines = (arguments.directory / ATTESTATIONS).read_text(encoding="utf-8").splitlines()
    body = {
        "environment": arguments.environment,
        "commit": arguments.commit,
        "images": {name: image["digest"] for name, image in record["images"].items()},
        "record": text,
        "attestations": [json.loads(line) for line in lines if line.strip()],
        "github_token": token,
        "validate_only": arguments.validate_only,
    }
    status, answer, _ = call(
        "POST", address, {**headers, "Content-Type": "application/json"}, json.dumps(body).encode()
    )
    if status == 0:
        raise DeploymentError("The deployment function did not answer")
    parsed = _json(answer)
    answered = parsed if isinstance(parsed, dict) else {}
    outcome = answered.get("outcome")
    if status in (200, 202) and outcome in ("started", "deployed", "valid"):
        _output(environ, outcome=str(outcome), deployed=str(answered.get("deployed", "")))
        return
    error, detail = answered.get("error", f"HTTP {status}"), answered.get("detail", "")
    if error == "older" and arguments.allow_superseded:
        # A newer commit was deployed while this one was qualified.
        print(f"Not deployed: {detail}")
        _output(environ, outcome="superseded")
        return
    raise DeploymentError(f"The deployment function refused the request with {error}: {detail}")


def wait(
    arguments: argparse.Namespace,
    environ: Mapping[str, str],
    call: Http,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> None:
    """Ask the function until the rollout of the commit succeeded, failed or the time is up.

    At the end of the time, a rollout that still runs is the step's outcome ``running``,
    so a following step can wait on with a new identity token; with ``--final`` it fails.
    """
    address, headers = _function(arguments.function_url, environ)
    deadline = clock() + arguments.timeout
    failures = 0
    while True:
        status, answer, _ = call("GET", address, headers, None)
        parsed = _json(answer)
        rollout = parsed.get("rollout") if status == 200 and isinstance(parsed, dict) else None
        if status != 200 or not isinstance(parsed, dict):
            failures += 1
            if failures >= _ATTEMPTS:
                raise DeploymentError(f"The deployment function does not answer (HTTP {status})")
        elif isinstance(rollout, dict) and rollout.get("commit") == arguments.commit:
            failures = 0
            state = rollout.get("state")
            if state == "succeeded" and parsed.get("deployed") == arguments.commit:
                _output(environ, state="succeeded")
                return
            if state in ("succeeded", "failed"):
                reason = rollout.get("reason") or "the log of the rollout Job has the detail"
                raise DeploymentError(f"The rollout of {arguments.commit} failed: {reason}")
        else:
            raise DeploymentError(f"The cluster runs no rollout of {arguments.commit}")
        if clock() >= deadline:
            if arguments.final:
                raise DeploymentError(f"The rollout of {arguments.commit} still runs")
            _output(environ, state="running")
            return
        sleep(_POLL_SECONDS)


def check(
    arguments: argparse.Namespace,
    call: Http,
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    """Check that the console runs the commit and that the console and the sign-in answer."""
    console = arguments.console_url
    if not _ORIGIN.fullmatch(console):
        raise DeploymentError("The console's address is an https origin without a path")
    accept = {"Accept": "application/json"}

    def answer(path: str) -> tuple[int, Any, str]:
        status, body, location = call("GET", f"{console}{path}", accept, None)
        return status, _json(body), location

    # The console restarts with the release; its route answers again, and with the new
    # commit, within minutes.
    for attempt in range(_ATTEMPTS):
        status, deployment, _ = answer("/api/deployment")
        reported = status == 200 and isinstance(deployment, dict)
        if reported and deployment.get("commit") == arguments.commit:
            break
        if attempt == _ATTEMPTS - 1:
            if reported:
                raise DeploymentError(
                    f"The console reports commit {deployment.get('commit')}, not {arguments.commit}"
                )
            raise DeploymentError(f"The console does not report its deployment (HTTP {status})")
        sleep(_POLL_SECONDS)
    # An environment that follows a branch says so on its page, and no other one does.
    if deployment.get("preview") is not arguments.preview:
        raise DeploymentError(
            f"The console reports preview {deployment.get('preview')}; the environment's "
            f"chart value deployment.preview has to be {str(arguments.preview).lower()}"
        )
    status, health, _ = answer("/healthz")
    if status != 200 or health != {"status": "ok"}:
        raise DeploymentError(f"The console's health check answers HTTP {status}")
    status, session, _ = answer("/api/session")
    if status != 401 or not isinstance(session, dict) or "sign_in_url" not in session:
        raise DeploymentError(f"The console's session check answers HTTP {status}")
    # The sign-in sends the browser to the identity provider, whose discovery document
    # names the issuer that the redirect names.
    status, _, location = answer("/oauth/sign-in")
    issuer, separator, _ = location.partition("/protocol/openid-connect/auth?")
    if status != 302 or not separator or not issuer.startswith("https://"):
        raise DeploymentError(f"The console's sign-in answers HTTP {status} without a redirect")
    status, body, _ = call("GET", f"{issuer}/.well-known/openid-configuration", accept, None)
    discovery = _json(body)
    if status != 200 or not isinstance(discovery, dict) or discovery.get("issuer") != issuer:
        raise DeploymentError(f"The identity provider's discovery answers HTTP {status}")
    print(f"The console at {console} runs commit {arguments.commit}; the sign-in answers.")


def _pattern(pattern: re.Pattern[str], name: str) -> Callable[[str], str]:
    def checked(value: str) -> str:
        if not pattern.fullmatch(value):
            raise argparse.ArgumentTypeError(f"{value!r} is not {name}")
        return value

    return checked


def parse(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse the command line."""
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    commit = _pattern(_COMMIT, "a full commit")
    run = _pattern(_RUN, "a run identifier")
    repository = _pattern(_REPOSITORY, "a repository as OWNER/NAME")
    found = commands.add_parser("published", help=published.__doc__)
    found.add_argument("--commit", type=commit)
    found.add_argument(
        "--skip-unpublished",
        action="store_true",
        help="end without an error when the run published no verified images",
    )
    selected = commands.add_parser("select", help=select.__doc__)
    selected.add_argument("--commit", required=True, type=commit)
    selected.add_argument("--output", required=True, type=Path)
    for command in (found, selected):
        command.add_argument("--repository", required=True, type=repository)
        command.add_argument("--run", required=True, type=run)
    requested = commands.add_parser("request", help=request.__doc__)
    requested.add_argument("--environment", required=True)
    requested.add_argument("--directory", required=True, type=Path)
    requested.add_argument("--validate-only", action="store_true")
    requested.add_argument(
        "--allow-superseded",
        action="store_true",
        help="end without an error when a newer commit is deployed",
    )
    waited = commands.add_parser("wait", help=(wait.__doc__ or "").splitlines()[0])
    waited.add_argument("--timeout", type=int, default=3300, help="seconds to wait")
    waited.add_argument("--final", action="store_true", help="fail when the rollout still runs")
    for command in (requested, waited):
        command.add_argument("--function-url", required=True)
    checked = commands.add_parser("check", help=check.__doc__)
    checked.add_argument("--console-url", required=True)
    checked.add_argument(
        "--preview",
        action="store_true",
        help="the console has to present itself as a development preview; without, it must not",
    )
    for command in (requested, waited, checked):
        command.add_argument("--commit", required=True, type=commit)
    return parser.parse_args(argv)


def main(
    argv: list[str] | None = None,
    environ: Mapping[str, str] = os.environ,
    call: Http = http,
    runner: Run = run_command,
) -> int:
    """Run the command named on the command line."""
    arguments = parse(argv)
    try:
        if arguments.command == "published":
            commit = published(arguments.repository, arguments.run, arguments.commit, runner)
            if commit is None and not arguments.skip_unpublished:
                raise DeploymentError(
                    f"Run {arguments.run} did not publish and verify the images of its commit"
                )
            _output(
                environ,
                verified=str(commit is not None).lower(),
                commit=commit or "",
                run=arguments.run,
            )
        elif arguments.command == "select":
            select(arguments.repository, arguments.run, arguments.commit, arguments.output, runner)
        elif arguments.command == "request":
            request(arguments, environ, call)
        elif arguments.command == "wait":
            wait(arguments, environ, call)
        else:
            check(arguments, call)
    except (
        DeploymentError,
        RecordError,
        OSError,
        ValueError,
        subprocess.CalledProcessError,
    ) as error:
        print(f"platform_deployment: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
