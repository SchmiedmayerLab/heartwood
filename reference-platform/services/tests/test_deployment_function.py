# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""Tests of the decisions of the deployment function.

The function imports the Functions Framework and sigstore, which are not dependencies of
the platform services. The tests load it with stand-in modules, and a simulated metadata
server, GKE API, Kubernetes API and GitHub API answer its requests.
"""

from __future__ import annotations

import hashlib
import http.server
import importlib.util
import json
import sys
import threading
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

_GKE = Path(__file__).resolve().parents[2] / "infrastructure" / "gke"
_SOURCE = _GKE / "deployment" / "function.py"
_TOOLS = Path(__file__).resolve().parents[2] / "tools"
_REPOSITORY = "example-owner/heartwood"
_DEPLOYED = "a" * 40
_COMMIT = "b" * 40
_ENDPOINT = "gke-0123abcd-123456789012.us-central1.gke.goog"
_JOBS = "/apis/batch/v1/namespaces/heartwood-deployment/jobs"
_MARKER = "/api/v1/namespaces/heartwood-deployment/configmaps/heartwood-deployment"


class Sigstore:
    """Stand-in for sigstore: a bundle verifies when it names the expected policy."""

    def __init__(self) -> None:
        self.policies: list[Any] = []
        self.unavailable = False

    def modules(self) -> dict[str, ModuleType]:
        models, verify = ModuleType("sigstore.models"), ModuleType("sigstore.verify")
        models.Bundle = SimpleNamespace(from_json=json.loads)  # type: ignore[attr-defined]

        def rule(name: str) -> Any:  # noqa: ANN401
            return lambda *values, **named: (name, *values, *sorted(named.items()))

        verify.policy = SimpleNamespace(  # type: ignore[attr-defined]
            AllOf=lambda rules: tuple(rules),
            **{
                name: rule(name)
                for name in (
                    "Identity",
                    "OIDCSourceRepositoryURI",
                    "OIDCSourceRepositoryIdentifier",
                    "OIDCSourceRepositoryRef",
                    "OIDCSourceRepositoryDigest",
                )
            },
        )
        verify.Verifier = SimpleNamespace(production=self._verifier)  # type: ignore[attr-defined]
        return {
            "sigstore": ModuleType("sigstore"),
            "sigstore.models": models,
            "sigstore.verify": verify,
        }

    def _verifier(self) -> SimpleNamespace:
        if self.unavailable:
            raise ConnectionError("the trust root is unreachable")
        return SimpleNamespace(verify_dsse=self._verify)

    def _verify(self, bundle: dict[str, Any], expected: Any) -> tuple[str, bytes]:  # noqa: ANN401
        self.policies.append(expected)
        if bundle.get("signed_for") != json.loads(json.dumps(expected)):
            raise ValueError("the certificate names another identity")
        return bundle["kind"], json.dumps(bundle["statement"]).encode()


class World:
    """The metadata server, the GKE API, the cluster and GitHub, with every request."""

    def __init__(self) -> None:
        self.requests: list[tuple[str, str]] = []
        self.headers: list[dict[str, str]] = []
        self.marker: dict[str, Any] | None = {"commit": _DEPLOYED, "fingerprint": "sha256:0"}
        self.job: dict[str, Any] | None = None
        self.created: list[dict[str, Any]] = []
        self.deleted: list[dict[str, Any]] = []
        self.compared = "ahead"
        self.github_status = 200
        self.endpoint: Any = _ENDPOINT
        self.statuses: dict[tuple[str, str], int] = {}
        self.uids = 0
        self.metadata: tuple[int, bytes] = (
            200,
            json.dumps({"access_token": "cluster-token"}).encode(),
        )
        # A Job that another request creates after this one read the cluster.
        self.concurrent_job: dict[str, Any] | None = None

    def __call__(
        self, method: str, url: str, headers: dict[str, str], body: bytes | None
    ) -> tuple[int, bytes]:
        self.requests.append((method, url))
        self.headers.append(headers)
        if url.startswith("http://metadata.google.internal/"):
            assert headers == {"Metadata-Flavor": "Google"}
            return self.metadata
        if url.startswith("https://api.github.com/"):
            assert headers["Authorization"] == "Bearer github-token"
            assert url == (
                f"https://api.github.com/repos/{_REPOSITORY}/compare/{_DEPLOYED}...{_COMMIT}"
            )
            return self.github_status, json.dumps({"status": self.compared}).encode()
        assert headers["Authorization"] == "Bearer cluster-token"
        if url.startswith("https://container.googleapis.com/"):
            assert url.endswith(
                "/v1/projects/synthetic-project/locations/us-central1-a/clusters/heartwood-reference"
            )
            config = {"dnsEndpointConfig": {"endpoint": self.endpoint}}
            return 200, json.dumps({"controlPlaneEndpointsConfig": config}).encode()
        prefix = f"https://{_ENDPOINT}"
        assert url.startswith(prefix)
        path = url.removeprefix(prefix)
        if (method, path) in self.statuses:
            return self.statuses[method, path], b"{}"
        if (method, path) == ("GET", _MARKER):
            if self.marker is None:
                return 404, b"{}"
            return 200, json.dumps({"data": self.marker}).encode()
        if (method, path) == ("GET", f"{_JOBS}/heartwood-rollout"):
            return (200, json.dumps(self.job).encode()) if self.job else (404, b"{}")
        if (method, path) == ("DELETE", f"{_JOBS}/heartwood-rollout"):
            assert body is not None
            options = json.loads(body)
            self.deleted.append(options)
            if self.job is None:
                return 404, b"{}"
            if options["preconditions"]["uid"] != self.job["metadata"]["uid"]:
                return 409, b"{}"
            self.job = None
            return 200, b"{}"
        if (method, path) == ("POST", _JOBS):
            assert body is not None
            if self.concurrent_job is not None:
                self.job = self.concurrent_job
            if self.job is not None:
                return 409, b"{}"
            self.uids += 1
            self.job = json.loads(body)
            self.job["metadata"]["uid"] = f"uid-{self.uids}"
            self.created.append(json.loads(body))
            return 201, body
        raise AssertionError(f"unexpected request {method} {url}")

    def finish(self, outcome: str) -> None:
        assert self.job is not None
        self.job["status"] = {"conditions": [{"type": outcome, "status": "True"}]}

    def kubernetes(self) -> list[tuple[str, str]]:
        prefix = f"https://{_ENDPOINT}"
        return [
            (method, url.removeprefix(prefix))
            for method, url in self.requests
            if url.startswith(prefix)
        ]


@pytest.fixture
def sigstore() -> Sigstore:
    return Sigstore()


def load_function(sigstore: Sigstore, monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    """Load the function with its settings and with stand-ins for what its runtime installs."""
    for name, value in {
        "DEPLOYMENT_ENVIRONMENT": "dev",
        "DEPLOYMENT_PROJECT": "synthetic-project",
        "DEPLOYMENT_CLUSTER_LOCATION": "us-central1-a",
        "DEPLOYMENT_CLUSTER": "heartwood-reference",
        "DEPLOYMENT_REPOSITORY": _REPOSITORY,
        "DEPLOYMENT_REPOSITORY_ID": "4242",
        "DEPLOYMENT_SOURCE_REF": "refs/heads/main",
    }.items():
        monkeypatch.setenv(name, value)
    framework = ModuleType("functions_framework")
    framework.http = lambda handler: handler  # type: ignore[attr-defined]
    for name, module in {"functions_framework": framework, **sigstore.modules()}.items():
        monkeypatch.setitem(sys.modules, name, module)
    # The function is deployed next to publish_images.py.
    monkeypatch.syspath_prepend(str(_TOOLS))
    specification = importlib.util.spec_from_file_location("deployment_function", _SOURCE)
    assert specification is not None
    assert specification.loader is not None
    module = importlib.util.module_from_spec(specification)
    specification.loader.exec_module(module)
    return module


@pytest.fixture
def function(sigstore: Sigstore, monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    return load_function(sigstore, monkeypatch)


def test_the_checks_of_a_record_load_from_the_functions_flat_source_directory(
    function: ModuleType,
) -> None:
    # The setup deploys publish_images.py next to main.py, two directories less deep
    # than in the repository.
    path = "/workspace/publish_images.py"
    source = (_TOOLS / "publish_images.py").read_text(encoding="utf-8")
    deployed: dict[str, Any] = {"__file__": path, "__name__": "publish_images"}
    exec(compile(source, path, "exec"), deployed)
    record = json.dumps(_record(function))
    assert deployed["parse_record"](record) == function.publish_images.parse_record(record)
    assert deployed["WORKFLOW"] == ".github/workflows/native-qualification.yml"


def _record(function: ModuleType, commit: str = _COMMIT) -> dict[str, Any]:
    return {
        "commit": commit,
        "images": {
            name: {
                "repository": f"ghcr.io/example-owner/heartwood-{name}",
                "tag": f"sha-{commit}",
                "digest": "sha256:" + f"{index + 1:x}" * 64,
            }
            for index, name in enumerate(function.publish_images.IMAGES)
        },
        "worker_interpreter": "/opt/heartwood/python/bin/python3.12",
    }


def _request(function: ModuleType, **changes: Any) -> dict[str, Any]:  # noqa: ANN401
    record = changes.pop("record_document", None) or _record(function)
    text = json.dumps(record, indent=2) + "\n"
    request = {
        "environment": "dev",
        "commit": _COMMIT,
        "images": {name: image["digest"] for name, image in record["images"].items()},
        "record": text,
        "attestations": [{"bundle": 1}],
        "github_token": "github-token",
        "validate_only": False,
    }
    return request | changes


def _verified(record: bytes, bundles: list[dict[str, Any]], commit: str) -> bool:
    assert commit == _COMMIT
    assert bundles == [{"bundle": 1}]
    assert json.loads(record)["commit"] == commit
    return True


def _refused(function: ModuleType, world: World, request: dict[str, Any]) -> Any:  # noqa: ANN401
    with pytest.raises(function.Refusal) as refusal:
        function.start(request, http=world, verify=_verified)
    assert world.created == []
    return refusal.value


def test_a_newer_published_commit_starts_the_rollout_job(function: ModuleType) -> None:
    world = World()
    request = _request(function)
    answer, status = function.start(request, http=world, verify=_verified)
    assert status == 202
    assert answer == {
        "environment": "dev",
        "commit": _COMMIT,
        "deployed": _DEPLOYED,
        "outcome": "started",
    }
    (job,) = world.created
    assert (job["metadata"]["name"], job["metadata"]["namespace"]) == (
        "heartwood-rollout",
        "heartwood-deployment",
    )
    assert job["metadata"]["annotations"] == {"heartwood.platform/commit": _COMMIT}
    assert job["spec"]["backoffLimit"] == 0
    assert job["spec"]["template"]["metadata"]["annotations"] == {
        "cluster-autoscaler.kubernetes.io/safe-to-evict": "false"
    }
    pod = job["spec"]["template"]["spec"]
    assert pod["serviceAccountName"] == "heartwood-deployer"
    assert pod["restartPolicy"] == "Never"
    (container,) = pod["containers"]
    deployment = _record(function)["images"]["deployment"]
    assert container["image"] == f"{deployment['repository']}@{deployment['digest']}"
    # The record reaches the rollout byte for byte, and the image runs its own command.
    assert container["env"] == [
        {"name": "HEARTWOOD_ROLLOUT_RECORD", "value": request["record"]},
        # The deployed commit that the function compared, which the rollout checks again.
        {"name": "HEARTWOOD_ROLLOUT_OVER", "value": _DEPLOYED},
    ]
    assert "command" not in container
    assert "args" not in container
    assert pod["volumes"] == [{"name": "tmp", "emptyDir": {"sizeLimit": "64Mi"}}]
    # What the restricted Pod Security level requires.
    assert pod["securityContext"]["runAsNonRoot"] is True
    assert pod["securityContext"]["seccompProfile"] == {"type": "RuntimeDefault"}
    assert container["securityContext"] == {
        "allowPrivilegeEscalation": False,
        "capabilities": {"drop": ["ALL"]},
        "readOnlyRootFilesystem": True,
    }
    # The function touches the Job and the ConfigMap of rollouts and nothing else, and
    # reads the Job before the deployed commit.
    assert world.kubernetes() == [
        ("GET", f"{_JOBS}/heartwood-rollout"),
        ("GET", _MARKER),
        ("POST", _JOBS),
    ]
    # The caller's GitHub token goes to GitHub alone.
    for (_, url), headers in zip(world.requests, world.headers, strict=True):
        assert ("github-token" in json.dumps(headers)) == url.startswith("https://api.github.com/")


def test_a_validation_checks_everything_and_starts_nothing(function: ModuleType) -> None:
    world = World()
    answer, status = function.start(
        _request(function, validate_only=True), http=world, verify=_verified
    )
    assert (status, answer["outcome"]) == (200, "valid")
    assert world.created == []
    assert ("GET", f"{_JOBS}/heartwood-rollout") in world.kubernetes()
    assert any(url.startswith("https://api.github.com/") for _, url in world.requests)


def test_only_a_confirmed_rollout_of_the_same_record_is_idempotent(function: ModuleType) -> None:
    world = World()
    request = _request(function)
    function.start(request, http=world, verify=_verified)
    world.finish("Complete")
    world.marker = {
        "commit": _COMMIT,
        "rollout": json.dumps({"commit": _COMMIT, "outcome": "succeeded"}),
    }
    answer, status = function.start(request, http=world, verify=_verified)
    assert (status, answer["outcome"]) == (200, "deployed")
    assert len(world.created) == 1
    assert world.deleted == []

    republished = _record(function)
    next(iter(republished["images"].values()))["digest"] = "sha256:" + "f" * 64
    answer, status = function.start(
        _request(function, record_document=republished), http=world, verify=_verified
    )
    assert (status, answer["outcome"]) == (202, "started")


@pytest.mark.parametrize(
    ("condition", "rollout"),
    [
        ("Failed", {"commit": _COMMIT, "outcome": "failed"}),
        ("Failed", {"commit": _COMMIT, "outcome": "succeeded"}),
        ("Complete", {"commit": _COMMIT, "outcome": "failed"}),
        ("Complete", {"commit": _DEPLOYED, "outcome": "succeeded"}),
        ("Complete", {}),
        (None, {}),
        (None, {"commit": _COMMIT, "outcome": "failed"}),
    ],
)
def test_an_unconfirmed_deployed_commit_is_reconciled(
    function: ModuleType, condition: str | None, rollout: dict[str, str]
) -> None:
    world = World()
    request = _request(function)
    if condition:
        function.start(request, http=world, verify=_verified)
        world.finish(condition)
        world.created.clear()
    world.marker = {"commit": _COMMIT}
    if rollout:
        world.marker["rollout"] = json.dumps(rollout)
    answer, status = function.start(request | {"validate_only": True}, http=world, verify=_verified)
    assert (status, answer["outcome"]) == (200, "valid")
    assert world.created == world.deleted == []

    answer, status = function.start(request, http=world, verify=_verified)
    assert (status, answer["outcome"]) == (202, "started")
    assert len(world.created) == 1
    container = world.created[0]["spec"]["template"]["spec"]["containers"][0]
    assert {entry["name"]: entry["value"] for entry in container["env"]} == {
        "HEARTWOOD_ROLLOUT_RECORD": request["record"],
        "HEARTWOOD_ROLLOUT_OVER": _COMMIT,
    }
    world.created.clear()
    assert _refused(function, world, request).code == "running"


@pytest.mark.parametrize(("compared", "code"), [("behind", "older"), ("diverged", "diverged")])
def test_a_commit_that_does_not_follow_the_deployed_one_is_refused(
    function: ModuleType, compared: str, code: str
) -> None:
    world = World()
    world.compared = compared
    refusal = _refused(function, world, _request(function))
    assert (refusal.status, refusal.code) == (409, code)
    assert _DEPLOYED in refusal.detail


@pytest.mark.parametrize(("status", "compared"), [(404, "ahead"), (200, "newer"), (500, "ahead")])
def test_an_order_that_github_does_not_answer_is_refused(
    function: ModuleType, status: int, compared: str
) -> None:
    world = World()
    world.github_status, world.compared = status, compared
    refusal = _refused(function, world, _request(function))
    assert (refusal.status, refusal.code) == (502, "github-unavailable")
    assert "github-token" not in refusal.detail


def test_a_digest_that_the_record_does_not_name_is_refused(function: ModuleType) -> None:
    world = World()
    request = _request(function)
    request["images"]["worker"] = "sha256:" + "f" * 64
    refusal = _refused(function, world, request)
    assert (refusal.status, refusal.code) == (409, "digest-not-in-record")
    assert "worker" in refusal.detail
    # Nothing of the cluster is read for a request that names other digests.
    assert world.requests == []


@pytest.mark.parametrize("change", ["missing", "added"])
def test_the_digests_cover_exactly_the_images_of_the_record(
    function: ModuleType, change: str
) -> None:
    request = _request(function)
    if change == "missing":
        del request["images"]["litellm"]
    else:
        request["images"]["other"] = "sha256:" + "f" * 64
    refusal = _refused(function, World(), request)
    assert refusal.code == "digest-not-in-record"


def test_a_record_of_another_commit_is_refused(function: ModuleType) -> None:
    request = _request(function, record_document=_record(function, "c" * 40))
    refusal = _refused(function, World(), request)
    assert (refusal.status, refusal.code) == (409, "commit-not-in-record")


def test_a_record_that_no_attestation_verifies_is_refused(function: ModuleType) -> None:
    world = World()
    with pytest.raises(function.Refusal) as refusal:
        function.start(_request(function), http=world, verify=lambda *_: False)
    assert (refusal.value.status, refusal.value.code) == (403, "unverified-record")
    assert world.requests == []


def test_an_unreachable_trust_root_refuses_the_request(
    function: ModuleType, sigstore: Sigstore
) -> None:
    sigstore.unavailable = True
    world = World()
    with pytest.raises(function.Refusal) as refusal:
        function.start(_request(function), http=world)
    assert (refusal.value.status, refusal.value.code) == (502, "verification-unavailable")
    assert world.requests == []


@pytest.mark.parametrize(
    "change",
    [
        lambda record: record.update(source_ref="refs/heads/feature"),
        lambda record: record["images"].pop("deployment"),
        lambda record: record["images"]["worker"].update(tag="latest"),
        lambda record: record["images"]["worker"].update(
            repository="ghcr.io/other-owner/heartwood-worker"
        ),
    ],
)
def test_a_record_that_is_not_one_of_the_repositorys_main_images_is_refused(
    function: ModuleType,
    change: Any,  # noqa: ANN401
) -> None:
    record = _record(function)
    change(record)
    request = _request(function, record_document=record)
    refusal = _refused(function, World(), request)
    assert (refusal.status, refusal.code) == (400, "invalid-record")


def test_a_request_for_another_environment_is_refused(function: ModuleType) -> None:
    refusal = _refused(function, World(), _request(function, environment="prod"))
    assert (refusal.status, refusal.code) == (400, "environment")


@pytest.mark.parametrize(
    "change",
    [
        {"commit": "main"},
        {"commit": 7},
        {"images": []},
        {"images": {"worker": "latest"}},
        {"record": "x" * 20_000},
        {"record": {}},
        {"attestations": []},
        {"attestations": [{}] * 31},
        {"attestations": ["bundle"]},
        {"attestations": [{"bundle": "x" * 70_000}]},
        {"github_token": ""},
        {"github_token": "token\nwith a line break"},
        {"validate_only": "true"},
        {"extra": 1},
    ],
)
def test_a_malformed_request_is_refused_before_anything_is_read(
    function: ModuleType, change: dict[str, Any]
) -> None:
    world = World()
    refusal = _refused(function, world, _request(function, **change))
    assert (refusal.status, refusal.code) == (400, "invalid-request")
    assert world.requests == []
    bodies: tuple[Any, ...] = (None, [], "request", {"commit": _COMMIT})
    for body in bodies:
        with pytest.raises(function.Refusal, match="the request has the fields"):
            function.start(body, http=world, verify=_verified)


@pytest.mark.parametrize("marker", [None, {}, {"commit": ""}, {"commit": "main"}])
def test_a_cluster_without_a_deployed_commit_is_left_to_the_operator(
    function: ModuleType, marker: dict[str, Any] | None
) -> None:
    world = World()
    world.marker = marker
    refusal = _refused(function, world, _request(function))
    assert (refusal.status, refusal.code) == (409, "no-deployed-commit")


def test_a_second_request_is_refused_while_a_rollout_runs(function: ModuleType) -> None:
    world = World()
    function.start(_request(function), http=world, verify=_verified)
    with pytest.raises(function.Refusal) as refusal:
        function.start(_request(function), http=world, verify=_verified)
    assert (refusal.value.status, refusal.value.code) == (409, "running")
    assert len(world.created) == 1
    assert world.deleted == []
    # Also a validation reports the rollout that runs.
    with pytest.raises(function.Refusal) as validation:
        function.start(_request(function, validate_only=True), http=world, verify=_verified)
    assert validation.value.code == "running"


def test_a_rollout_that_ran_during_the_request_is_not_replaced(function: ModuleType) -> None:
    world = World()
    function.start(_request(function), http=world, verify=_verified)
    world.finish("Failed")
    answer = world.__call__

    def meanwhile(
        method: str, url: str, headers: dict[str, str], body: bytes | None
    ) -> tuple[int, bytes]:
        if url.startswith("https://api.github.com/"):
            # While GitHub compares the commits, another request's rollout of a newer
            # commit replaces the finished Job, runs and ends.
            assert world.job is not None
            world.job["metadata"]["uid"] = "uid-newer"
            assert world.marker is not None
            world.marker["commit"] = "c" * 40
        return answer(method, url, headers, body)

    with pytest.raises(function.Refusal) as refusal:
        function.start(_request(function), http=meanwhile, verify=_verified)
    # The Job read before the comparison is gone, so nothing is deleted or started.
    assert (refusal.value.status, refusal.value.code) == (409, "running")
    assert world.deleted[-1]["preconditions"] == {"uid": "uid-1"}
    assert world.job is not None
    assert world.job["metadata"]["uid"] == "uid-newer"
    assert len(world.created) == 1


def test_two_requests_at_once_start_one_rollout(function: ModuleType) -> None:
    world = World()
    # The other request creates the Job after this one found none.
    world.concurrent_job = {"metadata": {"name": "heartwood-rollout", "uid": "uid-other"}}
    with pytest.raises(function.Refusal) as refusal:
        function.start(_request(function), http=world, verify=_verified)
    assert refusal.value.code == "running"
    assert world.created == []


@pytest.mark.parametrize("outcome", ["Complete", "Failed"])
def test_a_finished_job_is_replaced_by_its_uid(function: ModuleType, outcome: str) -> None:
    world = World()
    function.start(_request(function), http=world, verify=_verified)
    world.finish(outcome)
    answer, status = function.start(_request(function), http=world, verify=_verified)
    assert (status, answer["outcome"]) == (202, "started")
    assert world.deleted == [
        {
            "apiVersion": "v1",
            "kind": "DeleteOptions",
            "propagationPolicy": "Background",
            "preconditions": {"uid": "uid-1"},
        }
    ]
    assert len(world.created) == 2


def test_a_finished_job_that_another_request_replaced_stays(function: ModuleType) -> None:
    world = World()
    function.start(_request(function), http=world, verify=_verified)
    world.finish("Failed")
    world.statuses["DELETE", f"{_JOBS}/heartwood-rollout"] = 409
    with pytest.raises(function.Refusal) as refusal:
        function.start(_request(function), http=world, verify=_verified)
    assert refusal.value.code == "running"
    assert len(world.created) == 1


@pytest.mark.parametrize(
    ("request_", "status"),
    [(("GET", _MARKER), 403), (("GET", f"{_JOBS}/heartwood-rollout"), 500), (("POST", _JOBS), 403)],
)
def test_a_cluster_that_refuses_the_function_stops_the_request(
    function: ModuleType, request_: tuple[str, str], status: int
) -> None:
    world = World()
    world.statuses[request_] = status
    refusal = _refused(function, world, _request(function))
    assert (refusal.status, refusal.code) == (502, "cluster-unavailable")
    assert str(status) in refusal.detail


@pytest.mark.parametrize("metadata", [(500, b""), (200, b"not JSON"), (200, b"[]"), (200, b"{}")])
def test_a_function_without_a_token_of_its_account_stops_the_request(
    function: ModuleType, metadata: tuple[int, bytes]
) -> None:
    world = World()
    world.metadata = metadata
    refusal = _refused(function, world, _request(function))
    assert (refusal.status, refusal.code) == (502, "cluster-unavailable")
    assert world.kubernetes() == []


def test_a_redirect_is_answered_as_it_is_and_no_token_follows_it(function: ModuleType) -> None:
    seen: list[str] = []

    class Redirecting(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            seen.append(self.path)
            self.send_response(302)
            self.send_header("Location", f"http://{self.headers['Host']}/elsewhere")
            self.end_headers()

        def log_message(self, *_: object) -> None:
            return None

    with http.server.HTTPServer(("127.0.0.1", 0), Redirecting) as server:
        thread = threading.Thread(target=server.handle_request)
        thread.start()
        status, _ = function._http(
            "GET",
            f"http://127.0.0.1:{server.server_port}/start",
            {"Authorization": "Bearer cluster-token"},
            None,
        )
        thread.join(timeout=5)
    assert status == 302
    assert seen == ["/start"]


@pytest.mark.parametrize("endpoint", [None, "", "198.51.100.7", "cluster.example.test"])
def test_only_the_dns_endpoint_of_gke_is_called(function: ModuleType, endpoint: Any) -> None:  # noqa: ANN401
    world = World()
    world.endpoint = endpoint
    refusal = _refused(function, world, _request(function))
    assert (refusal.status, refusal.code) == (502, "cluster-unavailable")
    assert world.kubernetes() == []


def test_the_status_reports_the_deployed_commit_and_the_last_rollout(
    function: ModuleType,
) -> None:
    world = World()
    assert function.status(http=world) == (
        {"environment": "dev", "deployed": _DEPLOYED, "rollout": None},
        200,
    )
    function.start(_request(function), http=world, verify=_verified)
    assert function.status(http=world)[0]["rollout"] == {
        "commit": _COMMIT,
        "state": "running",
        "reason": "",
    }
    world.finish("Failed")
    assert world.marker is not None
    world.marker["rollout"] = json.dumps(
        {"commit": _COMMIT, "outcome": "failed", "reason": "1 session gateway(s) still ran work"}
    )
    assert function.status(http=world)[0]["rollout"] == {
        "commit": _COMMIT,
        "state": "failed",
        "reason": "1 session gateway(s) still ran work",
    }
    # The reason of another commit's rollout is not this Job's.
    world.marker["rollout"] = json.dumps({"commit": "c" * 40, "reason": "other"})
    assert function.status(http=world)[0]["rollout"]["reason"] == ""
    world.finish("Complete")
    for stale in ("not JSON", "{}", json.dumps({"commit": _COMMIT, "outcome": "failed"})):
        world.marker = {"commit": _COMMIT, "rollout": stale}
        assert function.status(http=world)[0]["rollout"]["state"] == "failed"
    world.marker = {
        "commit": _COMMIT,
        "rollout": json.dumps({"commit": _COMMIT, "outcome": "succeeded"}),
    }
    assert function.status(http=world)[0] == {
        "environment": "dev",
        "deployed": _COMMIT,
        "rollout": {"commit": _COMMIT, "state": "succeeded", "reason": ""},
    }


def _bundle(function: ModuleType, record: bytes, **changes: Any) -> dict[str, Any]:  # noqa: ANN401
    signer = (
        f"https://github.com/{_REPOSITORY}/.github/workflows/native-qualification.yml"
        "@refs/heads/main"
    )
    signed_for = [
        [
            "Identity",
            ["identity", signer],
            ["issuer", "https://token.actions.githubusercontent.com"],
        ],
        ["OIDCSourceRepositoryURI", f"https://github.com/{_REPOSITORY}"],
        ["OIDCSourceRepositoryIdentifier", "4242"],
        ["OIDCSourceRepositoryRef", "refs/heads/main"],
        ["OIDCSourceRepositoryDigest", _COMMIT],
    ]
    del function
    bundle = {
        "signed_for": signed_for,
        "kind": "application/vnd.in-toto+json",
        "statement": {
            "predicateType": "https://slsa.dev/provenance/v1",
            "subject": [
                {
                    "name": "published-images.json",
                    "digest": {"sha256": hashlib.sha256(record).hexdigest()},
                }
            ],
        },
    }
    return bundle | changes


def test_a_record_is_verified_for_the_workflow_the_ref_the_repository_and_the_commit(
    function: ModuleType,
) -> None:
    record = b'{"commit": "record"}\n'
    assert function.verify_record(record, [_bundle(function, record)], _COMMIT)
    # A bundle that does not verify is passed over for one that does.
    other = _bundle(function, record, signed_for=[])
    assert function.verify_record(record, [other, _bundle(function, record)], _COMMIT)
    assert not function.verify_record(record, [other], _COMMIT)
    # A verified statement about another file, or of another kind, attests nothing here.
    assert not function.verify_record(record, [_bundle(function, b"other")], _COMMIT)
    for change in (
        {"kind": "text/plain"},
        {"statement": {"predicateType": "https://example.test/other", "subject": []}},
        {"statement": "not a statement"},
    ):
        assert not function.verify_record(record, [_bundle(function, record, **change)], _COMMIT)
    # The policy names the commit of the request.
    assert not function.verify_record(record, [_bundle(function, record)], "c" * 40)


def _http_request(method: str, path: str, body: Any = None, length: int = 10) -> Any:  # noqa: ANN401
    return SimpleNamespace(
        method=method, path=path, content_length=length, get_json=lambda **_: body
    )


def test_the_function_serves_one_path_and_answers_refusals_with_their_code(
    function: ModuleType, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    world = World()
    monkeypatch.setattr(function, "_http", world)
    monkeypatch.setattr(function.start, "__defaults__", (world, _verified))
    monkeypatch.setattr(function.status, "__defaults__", (world,))
    assert function.deployment(_http_request("GET", "/deployments"))[1] == 200
    answer, status = function.deployment(_http_request("POST", "/deployments/", _request(function)))
    assert (status, answer["outcome"]) == (202, "started")
    answer, status = function.deployment(_http_request("POST", "/deployments", _request(function)))
    assert (status, answer["error"]) == (409, "running")
    assert function.deployment(_http_request("POST", "/deployments", {}))[1] == 400
    assert function.deployment(_http_request("POST", "/deployments", None, 2_000_000))[1] == 413
    assert function.deployment(_http_request("GET", "/other"))[1] == 404
    assert function.deployment(_http_request("DELETE", "/deployments"))[1] == 405
    # The log names refusals and the started commit, and no token.
    log = capsys.readouterr().out
    assert "Refused with running" in log
    assert f"Started the rollout of {_COMMIT}" in log
    assert "github-token" not in log
    assert "cluster-token" not in log
