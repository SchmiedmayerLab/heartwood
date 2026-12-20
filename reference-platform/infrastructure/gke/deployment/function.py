# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""Starts the rollout of a published commit in the project's cluster.

An HTTP function behind IAM: Cloud Run admits only a caller with an invoker role, which
the function's own policy gives to the deployment identity of one GitHub environment
alone. The function itself decides what is deployed, whoever calls it.

``POST /deployments`` takes the environment, a commit, the digest of each platform image,
the commit's record of published images with its attestation bundles, and a GitHub token
that may read the repository. The function starts a rollout only when:

- the request names the environment of this function;
- the record is one of images published for that commit, and a bundle verifies it against
  Sigstore's public instance as attested by the publishing workflow of the repository,
  on the source ref of the environment, for that commit;
- the request's digests are exactly the record's;
- no rollout runs;
- the cluster records a deployed commit, and the request either reconciles that commit
  or names a commit that GitHub compares as ahead of it.

It then creates the Job ``heartwood-rollout`` in the cluster with the deployment image of
the record and the deployed commit that it compared, and answers ``started``. A request
for the deployed commit answers ``deployed`` only when the last Job and its recorded
outcome confirm success for the requested record. Otherwise it retries the rollout. With
``validate_only`` the function answers ``valid`` after every check and starts nothing. A
refusal answers with its code in ``error``.

``GET /deployments`` answers with the deployed commit and the last rollout: its commit,
whether it runs, succeeded or failed, and the reason of a refusal by the rollout.

The function reaches the Kubernetes API through the cluster's DNS-based endpoint as its
own service account, whose rights in the cluster are the Job ``heartwood-rollout`` and
the ConfigMap ``heartwood-deployment`` in the namespace ``heartwood-deployment``. It logs
no token and no request body.

``reference-platform/tools/gke_project.py setup --deployment`` deploys this file as
``main.py`` of a Cloud Run function, next to ``publish_images.py``.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import urllib.error
import urllib.request
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

# The function runtime installs these from requirements.txt; the platform services, whose
# type check covers this file, do not depend on them.
import functions_framework  # type: ignore[import-not-found]
import publish_images
from sigstore.models import Bundle  # type: ignore[import-not-found]
from sigstore.verify import Verifier, policy  # type: ignore[import-not-found]

if TYPE_CHECKING:
    from flask import Request  # type: ignore[import-not-found]

ENVIRONMENT = os.environ["DEPLOYMENT_ENVIRONMENT"]
PROJECT = os.environ["DEPLOYMENT_PROJECT"]
LOCATION = os.environ["DEPLOYMENT_CLUSTER_LOCATION"]
CLUSTER = os.environ["DEPLOYMENT_CLUSTER"]
# The repository whose published commits are deployed, as OWNER/NAME, and its numeric
# identifier, which stays the same when the repository is renamed or transferred.
REPOSITORY = os.environ["DEPLOYMENT_REPOSITORY"]
REPOSITORY_ID = os.environ["DEPLOYMENT_REPOSITORY_ID"]
# The ref whose published commits this environment runs.
SOURCE_REF = os.environ["DEPLOYMENT_SOURCE_REF"]

NAMESPACE = "heartwood-deployment"
JOB = "heartwood-rollout"
MARKER = "heartwood-deployment"
DEPLOYER = "heartwood-deployer"
COMMIT_ANNOTATION = "heartwood.platform/commit"
_ISSUER = "https://token.actions.githubusercontent.com"
_METADATA = (
    "http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/token"
)
_COMMIT = re.compile(r"[0-9a-f]{40}")
_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
_FIELDS = {
    "environment",
    "commit",
    "images",
    "record",
    "attestations",
    "github_token",
    "validate_only",
}
# A record is about 2 KiB and a bundle about 12 KiB; gh attestation download writes at
# most 30 bundles of one file.
_RECORD_BYTES = 16 * 1024
_BUNDLE_BYTES = 64 * 1024
_BUNDLES = 30
_REQUEST_BYTES = 1024 * 1024

# Calls an HTTP API: method, URL, headers and body; returns the status and the answer.
Http = Callable[[str, str, dict[str, str], bytes | None], tuple[int, bytes]]


class Refusal(Exception):  # noqa: N818
    """A request that the function does not carry out, with its code and HTTP status."""

    def __init__(self, status: int, code: str, detail: str) -> None:
        """Name the refusal for the caller."""
        super().__init__(detail)
        self.status = status
        self.code = code
        self.detail = detail


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_: object, **__: object) -> None:
        return None


def _http(method: str, url: str, headers: dict[str, str], body: bytes | None) -> tuple[int, bytes]:
    """Send one request; a redirect is answered as it is, so no token follows it."""
    request = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.build_opener(_NoRedirect).open(request, timeout=30) as response:
            return int(response.status), response.read()
    except urllib.error.HTTPError as error:
        return error.code, error.read()


def verify_record(record: bytes, bundles: list[dict[str, Any]], commit: str) -> bool:
    """Return whether a bundle attests the record as published for the commit.

    The signing certificate must name the publishing workflow of the repository at the
    source ref as its signer, the repository by name and by identifier, the source ref and
    the commit, and the attested statement must name the record's digest.
    """
    signer = f"https://github.com/{REPOSITORY}/{publish_images.WORKFLOW}@{SOURCE_REF}"
    expected = policy.AllOf(
        [
            policy.Identity(identity=signer, issuer=_ISSUER),
            policy.OIDCSourceRepositoryURI(f"https://github.com/{REPOSITORY}"),
            policy.OIDCSourceRepositoryIdentifier(REPOSITORY_ID),
            policy.OIDCSourceRepositoryRef(SOURCE_REF),
            policy.OIDCSourceRepositoryDigest(commit),
        ]
    )
    digest = hashlib.sha256(record).hexdigest()
    verifier = Verifier.production()
    for bundle in bundles:
        try:
            kind, payload = verifier.verify_dsse(Bundle.from_json(json.dumps(bundle)), expected)
            statement = json.loads(payload)
            subjects = statement.get("subject", [])
            if (
                kind == "application/vnd.in-toto+json"
                and statement.get("predicateType") == "https://slsa.dev/provenance/v1"
                and any(subject.get("digest", {}).get("sha256") == digest for subject in subjects)
            ):
                return True
        except Exception as error:
            # A bundle that does not verify counts for nothing; the next one is tried.
            print(f"An attestation bundle did not verify: {type(error).__name__}")
    return False


class Cluster:
    """The Job and the ConfigMap of rollouts in the project's cluster."""

    def __init__(self, http: Http) -> None:
        """Call Google Cloud and the cluster through ``http``."""
        self._http = http
        self._token = ""
        self._endpoint = ""

    def _json(
        self, method: str, url: str, body: dict[str, Any] | None = None
    ) -> tuple[int, dict[str, Any]]:
        if not self._token:
            try:
                status, answer = self._http("GET", _METADATA, {"Metadata-Flavor": "Google"}, None)
                token = json.loads(answer).get("access_token") if status == 200 else None
            except (OSError, ValueError, AttributeError):
                token = None
            if not isinstance(token, str) or not token:
                raise Refusal(502, "cluster-unavailable", "the function received no token")
            self._token = token
        headers = {"Authorization": f"Bearer {self._token}", "Accept": "application/json"}
        data = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(body).encode()
        try:
            status, answer = self._http(method, url, headers, data)
            parsed = json.loads(answer or b"{}")
        except (OSError, ValueError) as error:
            raise Refusal(502, "cluster-unavailable", type(error).__name__) from None
        return status, parsed if isinstance(parsed, dict) else {}

    def _call(
        self, method: str, path: str, body: dict[str, Any] | None = None
    ) -> tuple[int, dict[str, Any]]:
        """Call the Kubernetes API at the cluster's DNS-based endpoint."""
        if not self._endpoint:
            url = (
                f"https://container.googleapis.com/v1/projects/{PROJECT}/locations/{LOCATION}"
                f"/clusters/{CLUSTER}"
            )
            status, cluster = self._json("GET", url)
            endpoint = (
                cluster.get("controlPlaneEndpointsConfig", {})
                .get("dnsEndpointConfig", {})
                .get("endpoint", "")
            )
            if status != 200 or not re.fullmatch(r"[a-z0-9.-]+\.gke\.goog", str(endpoint)):
                raise Refusal(
                    502, "cluster-unavailable", f"the cluster names no DNS endpoint ({status})"
                )
            self._endpoint = str(endpoint)
        return self._json(method, f"https://{self._endpoint}{path}", body)

    def deployed(self) -> tuple[str | None, dict[str, Any]]:
        """Return the deployed commit, or None without one, and the last rollout's record."""
        status, found = self._call("GET", f"/api/v1/namespaces/{NAMESPACE}/configmaps/{MARKER}")
        if status == 404:
            return None, {}
        if status != 200:
            raise Refusal(
                502, "cluster-unavailable", f"the deployed commit is unreadable ({status})"
            )
        data = found.get("data") or {}
        commit = str(data.get("commit", ""))
        try:
            rollout = json.loads(data.get("rollout") or "{}")
        except ValueError:
            rollout = {}
        return (commit if _COMMIT.fullmatch(commit) else None), (
            rollout if isinstance(rollout, dict) else {}
        )

    def job(self) -> dict[str, Any] | None:
        """Return the rollout Job, or None when the cluster has none."""
        status, found = self._call("GET", f"/apis/batch/v1/namespaces/{NAMESPACE}/jobs/{JOB}")
        if status == 404:
            return None
        if status != 200:
            raise Refusal(502, "cluster-unavailable", f"the rollout Job is unreadable ({status})")
        return found

    def start(self, job: dict[str, Any], finished: dict[str, Any] | None) -> None:
        """Create the rollout Job, in place of a finished one.

        The Job has one name, so of two requests that create it one is refused. A
        finished Job is deleted by its UID, so a Job that another request created
        meanwhile stays.
        """
        jobs = f"/apis/batch/v1/namespaces/{NAMESPACE}/jobs"
        if finished is not None:
            status, _ = self._call(
                "DELETE",
                f"{jobs}/{JOB}",
                {
                    "apiVersion": "v1",
                    "kind": "DeleteOptions",
                    "propagationPolicy": "Background",
                    "preconditions": {"uid": finished["metadata"]["uid"]},
                },
            )
            if status == 409:
                raise Refusal(409, "running", "another rollout started meanwhile")
            if status not in (200, 202, 404):
                raise Refusal(502, "cluster-unavailable", f"the last Job stays ({status})")
        status, _ = self._call("POST", jobs, job)
        if status == 409:
            raise Refusal(409, "running", "a rollout runs")
        if status not in (200, 201, 202):
            raise Refusal(502, "cluster-unavailable", f"the Job was not created ({status})")


def job_state(job: dict[str, Any]) -> str:
    """Return whether a Job runs, succeeded or failed."""
    for condition in job.get("status", {}).get("conditions", []):
        if condition.get("status") == "True" and condition.get("type") in ("Complete", "Failed"):
            return "succeeded" if condition["type"] == "Complete" else "failed"
    return "running"


def rollout_job(record: str, image: str, commit: str, over: str) -> dict[str, Any]:
    """Return the Job that rolls a record out, as the cluster's admission policy admits it.

    ``over`` is the deployed commit with which the record's commit was compared; the
    rollout refuses when another commit is deployed by the time it holds the platform.
    """
    return {
        "apiVersion": "batch/v1",
        "kind": "Job",
        "metadata": {
            "name": JOB,
            "namespace": NAMESPACE,
            "annotations": {COMMIT_ANNOTATION: commit},
        },
        "spec": {
            # A failed rollout is not repeated; the next request starts the next one.
            "backoffLimit": 0,
            # The rollout bounds each of its steps; this ends a Job that hangs.
            "activeDeadlineSeconds": 7200,
            "template": {
                # The cluster autoscaler does not remove the node under a rollout.
                "metadata": {
                    "annotations": {"cluster-autoscaler.kubernetes.io/safe-to-evict": "false"}
                },
                "spec": {
                    "serviceAccountName": DEPLOYER,
                    "restartPolicy": "Never",
                    "securityContext": {
                        "runAsNonRoot": True,
                        "runAsUser": 65532,
                        "runAsGroup": 65532,
                        "seccompProfile": {"type": "RuntimeDefault"},
                    },
                    "containers": [
                        {
                            "name": "rollout",
                            "image": image,
                            "env": [
                                {"name": "HEARTWOOD_ROLLOUT_RECORD", "value": record},
                                {"name": "HEARTWOOD_ROLLOUT_OVER", "value": over},
                            ],
                            "securityContext": {
                                "allowPrivilegeEscalation": False,
                                "capabilities": {"drop": ["ALL"]},
                                "readOnlyRootFilesystem": True,
                            },
                            "resources": {
                                "requests": {"cpu": "100m", "memory": "256Mi"},
                                "limits": {"memory": "512Mi"},
                            },
                            # Helm keeps its cache below the home directory, /tmp.
                            "volumeMounts": [{"name": "tmp", "mountPath": "/tmp"}],
                        }
                    ],
                    "volumes": [{"name": "tmp", "emptyDir": {"sizeLimit": "64Mi"}}],
                },
            },
        },
    }


def _checked(body: Any) -> dict[str, Any]:  # noqa: ANN401
    """Return a request whose fields have their types and bounds."""
    if not isinstance(body, dict) or set(body) != _FIELDS:
        raise Refusal(400, "invalid-request", f"the request has the fields {sorted(_FIELDS)}")
    images, bundles = body["images"], body["attestations"]
    valid = (
        isinstance(body["environment"], str)
        and isinstance(body["commit"], str)
        and _COMMIT.fullmatch(body["commit"]) is not None
        and isinstance(images, dict)
        and all(
            isinstance(name, str) and isinstance(digest, str) and _DIGEST.fullmatch(digest)
            for name, digest in images.items()
        )
        and isinstance(body["record"], str)
        and len(body["record"].encode()) <= _RECORD_BYTES
        and isinstance(bundles, list)
        and 1 <= len(bundles) <= _BUNDLES
        and all(
            isinstance(bundle, dict) and len(json.dumps(bundle)) <= _BUNDLE_BYTES
            for bundle in bundles
        )
        and isinstance(body["github_token"], str)
        and 0 < len(body["github_token"]) <= 512
        and body["github_token"].isascii()
        and body["github_token"].isprintable()
        and isinstance(body["validate_only"], bool)
    )
    if not valid:
        raise Refusal(400, "invalid-request", "a field has another type or size")
    return body


def _order(http: Http, token: str, deployed: str, commit: str) -> None:
    """Refuse a commit that GitHub does not compare as ahead of the deployed one."""
    url = f"https://api.github.com/repos/{REPOSITORY}/compare/{deployed}...{commit}"
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "heartwood-deployment",
    }
    try:
        status, answer = http("GET", url, headers, None)
        compared = json.loads(answer) if status == 200 else {}
    except (OSError, ValueError):
        status, compared = 0, {}
    relation = compared.get("status") if isinstance(compared, dict) else None
    if status != 200 or relation not in ("ahead", "behind", "diverged", "identical"):
        raise Refusal(502, "github-unavailable", f"GitHub did not compare the commits ({status})")
    if relation == "behind":
        raise Refusal(409, "older", f"{commit} is older than the deployed commit {deployed}")
    if relation != "ahead":
        raise Refusal(409, "diverged", f"{commit} does not follow the deployed commit {deployed}")


def _confirmed(job: dict[str, Any] | None, outcome: dict[str, Any], record: dict[str, Any]) -> bool:
    """The commit is written before workload checks, so it alone cannot confirm success."""
    commit = record["commit"]
    if (
        job is None
        or job_state(job) != "succeeded"
        or job.get("metadata", {}).get("annotations", {}).get(COMMIT_ANNOTATION) != commit
        or outcome.get("commit") != commit
        or outcome.get("outcome") != "succeeded"
    ):
        return False
    # The same commit can be published again with different image digests.
    pod = job.get("spec", {}).get("template", {}).get("spec", {})
    containers = pod.get("containers", [])
    if len(containers) != 1:
        return False
    records = [
        entry.get("value")
        for entry in containers[0].get("env", [])
        if entry.get("name") == "HEARTWOOD_ROLLOUT_RECORD"
    ]
    if len(records) != 1 or not isinstance(records[0], str):
        return False
    try:
        return bool(json.loads(records[0]) == record)
    except ValueError:
        return False


def start(
    body: Any,  # noqa: ANN401
    http: Http = _http,
    verify: Callable[[bytes, list[dict[str, Any]], str], bool] = verify_record,
) -> tuple[dict[str, Any], int]:
    """Check a request and start its rollout; return the answer and its HTTP status."""
    request = _checked(body)
    commit = request["commit"]
    if request["environment"] != ENVIRONMENT:
        raise Refusal(400, "environment", f"this function deploys the environment {ENVIRONMENT}")
    try:
        record = publish_images.parse_record(request["record"], SOURCE_REF)
    except (publish_images.RecordError, ValueError) as error:
        raise Refusal(400, "invalid-record", str(error)) from None
    if record["commit"] != commit:
        raise Refusal(409, "commit-not-in-record", f"the record is of commit {record['commit']}")
    owner = REPOSITORY.partition("/")[0].lower()
    for name, image in record["images"].items():
        if image["repository"] != f"ghcr.io/{owner}/heartwood-{name}":
            raise Refusal(400, "invalid-record", f"the {name} image is not under ghcr.io/{owner}")
    published = {name: image["digest"] for name, image in record["images"].items()}
    if request["images"] != published:
        differing = sorted(
            name
            for name in set(published) | set(request["images"])
            if published.get(name) != request["images"].get(name)
        )
        raise Refusal(
            409,
            "digest-not-in-record",
            f"the digests of {', '.join(differing)} are not the published record's",
        )
    try:
        verified = verify(request["record"].encode(), request["attestations"], commit)
    except Exception as error:
        # The trust root of Sigstore could not be loaded.
        raise Refusal(502, "verification-unavailable", type(error).__name__) from None
    if not verified:
        raise Refusal(403, "unverified-record", f"no attestation verifies the record for {commit}")
    cluster = Cluster(http)
    # The Job is read before the deployed commit. A rollout that ends after this reading
    # is replaced only by the UID read here, so the commit is never compared with a
    # deployed commit that a rollout this request did not see has replaced meanwhile.
    current = cluster.job()
    if current is not None and job_state(current) == "running":
        raise Refusal(409, "running", "a rollout runs")
    deployed, recorded = cluster.deployed()
    if deployed is None:
        raise Refusal(
            409,
            "no-deployed-commit",
            "the cluster records no deployed commit; gke_deployment.py deploy "
            "--continuous-deployment installs the first one",
        )
    answer = {"environment": ENVIRONMENT, "commit": commit, "deployed": deployed}
    if deployed != commit:
        _order(http, request["github_token"], deployed, commit)
    elif _confirmed(current, recorded, record):
        return {**answer, "outcome": "deployed"}, 200
    if request["validate_only"]:
        return {**answer, "outcome": "valid"}, 200
    deployment = record["images"][publish_images.DEPLOYMENT]
    image = f"{deployment['repository']}@{deployment['digest']}"
    cluster.start(rollout_job(request["record"], image, commit, deployed), current)
    print(f"Started the rollout of {commit} over {deployed}.")
    return {**answer, "outcome": "started"}, 202


def status(http: Http = _http) -> tuple[dict[str, Any], int]:
    """Return the deployed commit and the last rollout."""
    cluster = Cluster(http)
    job = cluster.job()
    deployed, recorded = cluster.deployed()
    rollout = None
    if job is not None:
        commit = str(job.get("metadata", {}).get("annotations", {}).get(COMMIT_ANNOTATION, ""))
        state = job_state(job)
        reason = ""
        if state == "succeeded" and (
            deployed != commit
            or recorded.get("commit") != commit
            or recorded.get("outcome") != "succeeded"
        ):
            state = "failed"
            reason = "The cluster no longer confirms this rollout."
        elif state == "failed" and recorded.get("commit") == commit:
            reason = str(recorded.get("reason", ""))[:1000]
        rollout = {"commit": commit, "state": state, "reason": reason}
    return {"environment": ENVIRONMENT, "deployed": deployed, "rollout": rollout}, 200


@functions_framework.http  # type: ignore[untyped-decorator]
def deployment(request: Request) -> tuple[dict[str, Any], int]:
    """Answer a request to start a rollout or to report the last one."""
    try:
        if request.path.rstrip("/") != "/deployments":
            raise Refusal(404, "not-found", "the function serves /deployments")
        if request.method == "GET":
            return status()
        if request.method == "POST":
            if (request.content_length or 0) > _REQUEST_BYTES:
                raise Refusal(413, "invalid-request", "the request is too large")
            return start(request.get_json(silent=True))
        raise Refusal(405, "method-not-allowed", "the function takes GET and POST")
    except Refusal as refusal:
        print(f"Refused with {refusal.code}: {refusal.detail}")
        return {"error": refusal.code, "detail": refusal.detail}, refusal.status
