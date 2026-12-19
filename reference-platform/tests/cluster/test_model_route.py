# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""The model route through LiteLLM on the cluster.

LiteLLM serves HTTPS with a certificate of the platform CA and accepts only the control
service, the supervisors of session sandboxes and the gateway pods. A key made like a
session's worker key reaches only the inference routes and its models, and LiteLLM
refuses it beyond its budget. A launch gives the session's gateway a discovery key that
may only list models, and a deletion revokes it.
"""

from __future__ import annotations

import base64
import hashlib
import json
import secrets
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from typing import Any
from uuid import uuid4

import pytest
from identity import (
    PLATFORM,
    SESSIONS,
    curl,
    delete,
    launch,
    probe,
    request,
    secret,
)
from kube import Cluster

LITELLM = "https://litellm.heartwood-platform.svc.cluster.local:4000"
SYNTHETIC = "synthetic-coder"
# The probe stands where a Heartwood gateway pod would, which LiteLLM admits.
GATEWAY_ROLE = {"heartwood.platform/role": "hosted-gateway"}
WORKER_ROUTES = ["/v1/chat/completions", "/v1/models"]
_DRAIN = "/heartwood/keys/drain"
# The largest request to the synthetic model in values-kind.yaml: 32768 input tokens at
# 0.50 and 1024 output tokens at 1.50 per million.
_WORST_CASE = 0.01792
# inference.requestTimeoutSeconds in values-kind.yaml.
_REQUEST_TIMEOUT = 45
_FENCE_CREATION = "/heartwood/keys/fence-creation"


class Proxy:
    """Calls to LiteLLM from a probe pod that LiteLLM admits."""

    def __init__(self, cluster: Cluster, pod: str) -> None:
        self.cluster = cluster
        self.pod = pod
        self.master = secret(cluster, PLATFORM, "litellm", "master-key")

    def call(
        self,
        key: str,
        method: str,
        path: str,
        body: dict[str, Any] | None = None,
        *,
        max_time: int = 60,
    ) -> tuple[int, Any]:
        return request(self.cluster, self.pod, method, f"{LITELLM}{path}", key, body, max_time)

    def generate(
        self, models: list[str], routes: list[str], budget: float, *, worker: bool = False
    ) -> str:
        body: dict[str, Any] = {"models": models, "allowed_routes": routes, "max_budget": budget}
        if worker:
            body["metadata"] = {"purpose": "worker", "heartwood_accounting": "1"}
        status, answer = self.call(
            self.master,
            "POST",
            "/key/generate",
            body,
        )
        assert status == 200, answer
        key = answer["key"]
        assert isinstance(key, str)
        return key

    def chat(
        self,
        key: str,
        model: str = SYNTHETIC,
        *,
        max_tokens: int | None = None,
        max_time: int = 60,
    ) -> tuple[int, Any]:
        body: dict[str, object] = {
            "model": model,
            "messages": [{"role": "user", "content": "Say hello."}],
        }
        if max_tokens is not None:
            body["max_tokens"] = max_tokens
        return self.call(key, "POST", "/v1/chat/completions", body, max_time=max_time)


@pytest.fixture(scope="module")
def proxy(cluster: Cluster, probe_image: str) -> Iterator[Proxy]:
    with probe(cluster, "hw-route-probe", probe_image, GATEWAY_ROLE) as pod:
        yield Proxy(cluster, pod)


def _hash(key: str) -> str:
    """Return the SHA-256 hash of a key, under which LiteLLM stores it."""
    return hashlib.sha256(key.encode()).hexdigest()


def test_litellm_serves_only_https_with_a_certificate_of_the_platform_ca(proxy: Proxy) -> None:
    assert curl(proxy.cluster, proxy.pod, f"{LITELLM}/health/liveliness").strip()
    untrusted = proxy.cluster.kubectl(
        "exec",
        f"--namespace={SESSIONS}",
        proxy.pod,
        "--",
        "curl",
        "--silent",
        "--max-time",
        "20",
        f"{LITELLM}/health/liveliness",
    )
    # 60: the certificate does not verify against the default certificate authorities.
    assert untrusted.returncode == 60
    plain = proxy.cluster.kubectl(
        "exec",
        f"--namespace={SESSIONS}",
        proxy.pod,
        "--",
        "curl",
        "--silent",
        "--max-time",
        "20",
        "http://litellm.heartwood-platform.svc.cluster.local:4000/health/liveliness",
    )
    assert plain.returncode in {52, 56}


def test_pods_without_an_allowance_cannot_reach_litellm_or_its_models(
    cluster: Cluster, probe_image: str
) -> None:
    targets = (
        "litellm.heartwood-platform.svc.cluster.local:4000",
        "synthetic-model.heartwood-platform.svc.cluster.local:8443",
    )
    with probe(cluster, "hw-route-outsider", probe_image) as pod:
        for target in targets:
            result = cluster.kubectl(
                "exec",
                f"--namespace={SESSIONS}",
                pod,
                "--",
                "curl",
                "--silent",
                "--insecure",
                "--connect-timeout",
                "5",
                f"https://{target}/",
            )
            # 28: the connection timed out, because the network policy drops it.
            assert result.returncode == 28, (target, result.returncode)
    # The gateway probe reaches LiteLLM, but not the models behind it.
    with probe(cluster, "hw-route-gateway", probe_image, GATEWAY_ROLE) as pod:
        result = cluster.kubectl(
            "exec",
            f"--namespace={SESSIONS}",
            pod,
            "--",
            "curl",
            "--silent",
            "--insecure",
            "--connect-timeout",
            "5",
            f"https://{targets[1]}/",
        )
        assert result.returncode == 28


def test_a_worker_key_reaches_only_inference_routes_and_its_models(proxy: Proxy) -> None:
    key = proxy.generate([SYNTHETIC], WORKER_ROUTES, 1.0)
    try:
        status, listed = proxy.call(key, "GET", "/v1/models")
        assert status == 200
        assert [item["id"] for item in listed["data"]] == [SYNTHETIC]
        for path in ("/key/info", "/model/info", "/health"):
            status, answer = proxy.call(key, "GET", path)
            assert status == 403, (path, answer)
        status, answer = proxy.call(key, "POST", "/key/generate", {"models": [SYNTHETIC]})
        assert status in {401, 403}, answer
        status, answer = proxy.chat(key)
        assert status == 200, answer
        assert answer["usage"]["prompt_tokens"] == 1000
    finally:
        proxy.call(proxy.master, "POST", "/key/delete", {"keys": [key]})


def test_a_model_outside_the_key_list_is_refused(proxy: Proxy) -> None:
    key = proxy.generate([SYNTHETIC], WORKER_ROUTES, 1.0)
    try:
        status, answer = proxy.chat(key, "local-model")
        assert status in {401, 403}, answer
        assert answer["error"]["type"] == "key_model_access_denied"
    finally:
        proxy.call(proxy.master, "POST", "/key/delete", {"keys": [key]})


def test_a_key_beyond_its_budget_is_refused_and_its_spending_is_recorded(proxy: Proxy) -> None:
    # One request costs 0.00125: 1000 input tokens at 0.50 and 500 output tokens at 1.50
    # per million.
    key = proxy.generate([SYNTHETIC], WORKER_ROUTES, 0.002)
    token = _hash(key)
    try:
        first = proxy.chat(key)[0]
        assert first == 200
        # The second request is admitted below the budget and ends above it.
        second = proxy.chat(key)[0]
        assert second == 200
        status, answer = proxy.chat(key)
        assert status == 422, answer
        assert answer["error"]["type"] == "budget_exceeded"
        # The control service refers to the key by its hash only.
        deadline = time.monotonic() + 60
        spend = 0.0
        while time.monotonic() < deadline:
            status, info = proxy.call(proxy.master, "GET", f"/key/info?key={token}")
            assert status == 200, info
            spend = info["info"]["spend"]
            if spend >= 0.0025:
                break
            time.sleep(5)
        assert spend == pytest.approx(0.0025)
        # A budget of the recorded spending blocks the key, as at settlement.
        status, _ = proxy.call(
            proxy.master, "POST", "/key/update", {"key": token, "max_budget": spend}
        )
        assert status == 200
        refused = proxy.chat(key)[0]
        assert refused == 422
    finally:
        status, _ = proxy.call(proxy.master, "POST", "/key/delete", {"keys": [token]})
    assert status == 200
    deleted = proxy.chat(key)[0]
    assert deleted == 401


def test_worker_key_drain_waits_for_an_admitted_stream(proxy: Proxy) -> None:
    worker = proxy.generate([SYNTHETIC], WORKER_ROUTES, 1.0, worker=True)
    release_key = proxy.generate([SYNTHETIC], WORKER_ROUTES, 1.0, worker=True)
    marker = uuid4().hex
    key = {"key": _hash(worker)}
    route = "/v1/chat/completions"

    def completion(action: str, *, stream: bool = False) -> dict[str, Any]:
        return {
            "model": SYNTHETIC,
            "messages": [{"role": "user", "content": f"synthetic:settlement:{action}:{marker}"}],
            "stream": stream,
        }

    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            stream = pool.submit(proxy.call, worker, "POST", route, completion("hold", stream=True))
            try:
                deadline = time.monotonic() + 25
                while time.monotonic() < deadline:
                    assert not stream.done(), "The stream ended before the admission fence"
                    logs = proxy.cluster.kubectl(
                        "logs", f"--namespace={PLATFORM}", "deployment/synthetic-model"
                    )
                    if f"Synthetic settlement probe is holding {marker}" in logs.stdout:
                        break
                    time.sleep(0.5)
                else:
                    pytest.fail("The synthetic provider did not admit the stream")

                status, _ = proxy.call(worker, "POST", _DRAIN, key)
                assert status in {401, 403}
                pending = proxy.call(proxy.master, "POST", _DRAIN, key)
                assert pending == (200, {"drained": False})
                status, _ = proxy.chat(worker)
                assert status in {401, 403}
                pending = proxy.call(proxy.master, "POST", _DRAIN, key)
                assert pending == (200, {"drained": False})
            finally:
                status, _ = proxy.call(release_key, "POST", route, completion("release"))
                assert status == 200

            status, body = stream.result()
            assert status == 200
            assert isinstance(body, str)
            assert "data: [DONE]" in body

        worker_spend = _expect_recorded_spend(proxy, _hash(worker), 0.00125)
        assert worker_spend == 0
        release_spend = _expect_recorded_spend(proxy, _hash(release_key), 0.00125)
        assert release_spend == 0
    finally:
        keys = [_hash(worker), _hash(release_key)]
        proxy.call(proxy.master, "POST", "/key/delete", {"keys": keys})


def _expect_recorded_spend(proxy: Proxy, token: str, amount: float) -> float:
    """Wait for the key to drain at ``amount`` and return its estimated part."""
    key = {"key": token}
    deadline = time.monotonic() + 45
    while time.monotonic() < deadline:
        status, receipt = proxy.call(proxy.master, "POST", _DRAIN, key)
        assert status == 200
        if receipt["drained"]:
            assert receipt["spend"] == pytest.approx(amount)
            replay = proxy.call(proxy.master, "POST", _DRAIN, key)
            assert replay == (200, receipt)
            estimated = receipt["estimated"]
            assert isinstance(estimated, float | int)
            return float(estimated)
        time.sleep(1)
    pytest.fail("The worker key did not drain after its request completed")


def test_creation_fence_refuses_a_never_issued_worker_key(proxy: Proxy) -> None:
    initial = "sk-" + secrets.token_hex(32)
    pending = "sk-" + secrets.token_hex(32)
    pending_hash = _hash(pending)
    key = {"key": pending_hash}
    generation: dict[str, Any] = {
        "models": [SYNTHETIC],
        "allowed_routes": WORKER_ROUTES,
        "max_budget": 1.0,
        "metadata": {"purpose": "worker", "heartwood_accounting": "1"},
    }
    status, _ = proxy.call(proxy.master, "POST", "/key/generate", {**generation, "key": initial})
    assert status == 200
    try:
        status, _ = proxy.call(initial, "POST", _FENCE_CREATION, key)
        assert status in {401, 403}
        status, _ = proxy.call(proxy.master, "GET", f"/key/info?key={pending_hash}")
        assert status == 404
        fenced = proxy.call(proxy.master, "POST", _FENCE_CREATION, key)
        assert fenced == (200, {"fenced": True})
        replay = proxy.call(proxy.master, "POST", _FENCE_CREATION, key)
        assert replay == fenced
        status, _ = proxy.call(
            proxy.master, "POST", "/key/generate", {**generation, "key": pending}
        )
        assert status >= 400
        status, _ = proxy.call(proxy.master, "GET", f"/key/info?key={pending_hash}")
        assert status == 404
    finally:
        keys = [_hash(initial), pending_hash]
        proxy.call(proxy.master, "POST", "/key/delete", {"keys": keys})


def test_finish_without_terminal_usage_is_charged_the_worst_case(proxy: Proxy) -> None:
    worker = proxy.generate([SYNTHETIC], WORKER_ROUTES, 1.0, worker=True)
    token = _hash(worker)
    body = {
        "model": SYNTHETIC,
        "messages": [{"role": "user", "content": f"synthetic:settlement:drop-usage:{uuid4().hex}"}],
        "stream": True,
    }
    try:
        status, reply = proxy.call(worker, "POST", "/v1/chat/completions", body)
        assert status == 200
        assert isinstance(reply, str)
        assert '"finish_reason":"stop"' in reply.replace(" ", "")
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            status, info = proxy.call(proxy.master, "GET", f"/key/info?key={token}")
            assert status == 200
            if info["info"]["spend"] > 0:
                break
            time.sleep(1)
        else:
            pytest.fail("The proxy did not apply the estimated spend for the interrupted response")
        # The partial charge is completed to the model's largest request, which seals it.
        estimated = _expect_recorded_spend(proxy, token, _WORST_CASE)
        assert 0 < estimated < _WORST_CASE
    finally:
        proxy.call(proxy.master, "POST", "/key/delete", {"keys": [token]})


def test_a_trickling_stream_ends_at_the_request_deadline_and_is_charged_the_worst_case(
    proxy: Proxy,
) -> None:
    worker = proxy.generate([SYNTHETIC], WORKER_ROUTES, 1.0, worker=True)
    token = _hash(worker)
    # The synthetic model sends an empty chunk each second for five minutes, so only the
    # proxy's deadline, not a read timeout, ends this stream.
    marker = uuid4().hex
    body = {
        "model": SYNTHETIC,
        "messages": [{"role": "user", "content": f"synthetic:settlement:trickle:{marker}"}],
        "stream": True,
    }
    try:
        started = time.monotonic()
        try:
            status, reply = proxy.call(worker, "POST", "/v1/chat/completions", body)
        except AssertionError:
            # curl reports the stream that the proxy ended without its last chunk.
            pass
        else:
            assert status == 200
            assert isinstance(reply, str)
            assert "data: [DONE]" not in reply
        elapsed = time.monotonic() - started
        assert _REQUEST_TIMEOUT - 1 <= elapsed < 58, elapsed
        estimated = _expect_recorded_spend(proxy, token, _WORST_CASE)
        assert 0 < estimated <= _WORST_CASE * (1 + 1e-9)
        # Ending the route also closed the upstream stream.
        deadline = time.monotonic() + 15
        while f"Synthetic settlement probe stopped trickling {marker}" not in (
            proxy.cluster.kubectl(
                "logs", f"--namespace={PLATFORM}", "deployment/synthetic-model"
            ).stdout
        ):
            assert time.monotonic() < deadline, "The upstream stream outlived the deadline"
            time.sleep(1)
    finally:
        proxy.call(proxy.master, "POST", "/key/delete", {"keys": [token]})


def test_an_estimate_not_yet_applied_counts_against_the_key_budget(proxy: Proxy) -> None:
    # A budget below one largest request: the estimate alone exhausts it.
    worker = proxy.generate([SYNTHETIC], WORKER_ROUTES, 0.01, worker=True)
    token = _hash(worker)
    body = {
        "model": SYNTHETIC,
        "messages": [{"role": "user", "content": f"synthetic:settlement:drop-usage:{uuid4().hex}"}],
        "stream": True,
    }
    try:
        status, _ = proxy.call(worker, "POST", "/v1/chat/completions", body)
        assert status == 200
        status, answer = proxy.chat(worker)
        assert status == 422, answer
        assert answer["error"]["type"] == "budget_exceeded"
        recorded = _expect_recorded_spend(proxy, token, _WORST_CASE)
        assert recorded > 0
    finally:
        proxy.call(proxy.master, "POST", "/key/delete", {"keys": [token]})


def _launch(proxy: Proxy) -> dict[str, Any]:
    """Launch the first researcher's session of demo, which starts its gateway pod.

    The gateway lists the route's models with its discovery key when it starts, so
    the key's own /v1/models calls are expected beside the test's.
    """
    return launch(proxy.cluster, proxy.pod, "researcher-one", "demo")


@pytest.fixture(scope="module")
def launched(proxy: Proxy) -> Iterator[dict[str, Any]]:
    launch = _launch(proxy)
    try:
        yield launch
    finally:
        delete(proxy.cluster, proxy.pod, "researcher-one", "demo")


def test_a_launch_gives_the_gateway_a_key_that_only_lists_models(
    proxy: Proxy, launched: dict[str, Any]
) -> None:
    discovery = secret(
        proxy.cluster, SESSIONS, launched["gateway_service_account"], "model-discovery-key"
    )
    status, listed = proxy.call(discovery, "GET", "/v1/models")
    assert status == 200, listed
    assert SYNTHETIC in {item["id"] for item in listed["data"]}
    assert proxy.chat(discovery)[0] == 403
    assert proxy.call(discovery, "GET", "/key/info")[0] == 403
    # The worker key is in the session's OpenShell provider, not in the gateway's Secret.
    result = proxy.cluster.kubectl(
        "get",
        f"--namespace={SESSIONS}",
        "secret",
        launched["gateway_service_account"],
        "--output=json",
    )
    data = json.loads(result.stdout)["data"]
    keys = [
        name for name, value in data.items() if base64.b64decode(value).decode().startswith("sk-")
    ]
    assert keys == ["model-discovery-key"]


def test_a_relaunch_replaces_the_discovery_key(proxy: Proxy, launched: dict[str, Any]) -> None:
    account = launched["gateway_service_account"]
    first = secret(proxy.cluster, SESSIONS, account, "model-discovery-key")

    def relaunch() -> str:
        _launch(proxy)
        return secret(proxy.cluster, SESSIONS, account, "model-discovery-key")

    second = relaunch()
    replaced = second != first
    assert replaced, "the launch kept the gateway's model discovery key"
    # A gateway started before the launch keeps its key until the next launch.
    assert proxy.call(first, "GET", "/v1/models")[0] == 200
    third = relaunch()
    assert proxy.call(first, "GET", "/v1/models")[0] == 401
    assert proxy.call(second, "GET", "/v1/models")[0] == 200
    assert proxy.call(third, "GET", "/v1/models")[0] == 200


def test_a_deletion_settles_and_revokes_the_keys(proxy: Proxy, launched: dict[str, Any]) -> None:
    account = launched["gateway_service_account"]
    discovery = secret(proxy.cluster, SESSIONS, account, "model-discovery-key")
    status, answer = delete(proxy.cluster, proxy.pod, "researcher-one", "demo")
    assert status == 200, answer
    assert proxy.call(discovery, "GET", "/v1/models")[0] == 401
    # Deleting a key that is gone succeeds, so a repeated settlement completes.
    status, answer = proxy.call(proxy.master, "POST", "/key/delete", {"keys": [_hash(discovery)]})
    assert status in {200, 404}, answer


def _request_rows(proxy: Proxy, token: str) -> int:
    """Count the proxy's admission records of a key, read from its database."""
    result = proxy.cluster.kubectl(
        "exec",
        f"--namespace={PLATFORM}",
        "statefulset/postgresql",
        "--",
        "psql",
        "--username=postgres",
        "--dbname=litellm",
        "--tuples-only",
        "--no-align",
        "--command",
        f"SELECT count(*) FROM heartwood_inference.request WHERE token = '{token}'",
    )
    assert result.returncode == 0, "Could not read the proxy's admission records"
    return int(result.stdout.strip())


def test_a_worker_request_carries_the_declared_output_limit_and_nothing_else(proxy: Proxy) -> None:
    worker = proxy.generate([SYNTHETIC], WORKER_ROUTES, 1.0, worker=True)
    token = _hash(worker)
    marker = uuid4().hex
    content = f"synthetic:settlement:limit:{marker}"
    try:
        # Without a limit the proxy sends the model's maxOutputTokens from values-kind.yaml.
        status, _ = proxy.call(
            worker,
            "POST",
            "/v1/chat/completions",
            {"model": SYNTHETIC, "messages": [{"role": "user", "content": content}]},
        )
        assert status == 200
        logs = proxy.cluster.kubectl(
            "logs", f"--namespace={PLATFORM}", "deployment/synthetic-model"
        ).stdout
        assert f"probe {marker} received max_tokens=1024 max_completion_tokens=None" in logs

        # A larger limit, or a field outside the worker's request, is refused before
        # admission, so it leaves no admission record and reaches no model.
        refused = uuid4().hex
        for extra in ({"max_tokens": 1025}, {"max_tokens": 1, "extra_body": {"max_tokens": 4096}}):
            body = {
                "model": SYNTHETIC,
                "messages": [{"role": "user", "content": f"synthetic:settlement:limit:{refused}"}],
                **extra,
            }
            status, _ = proxy.call(worker, "POST", "/v1/chat/completions", body)
            assert status == 400, extra
        # The proxy would take the model of a query string over the body's.
        body = {
            "model": SYNTHETIC,
            "messages": [{"role": "user", "content": f"synthetic:settlement:limit:{refused}"}],
        }
        status, _ = proxy.call(worker, "POST", "/v1/chat/completions?model=local-model", body)
        assert status == 400
        rows = _request_rows(proxy, token)
        assert rows == 1
        logs = proxy.cluster.kubectl(
            "logs", f"--namespace={PLATFORM}", "deployment/synthetic-model"
        ).stdout
        assert f"probe {refused} received" not in logs
    finally:
        proxy.call(proxy.master, "POST", "/key/delete", {"keys": [token]})
