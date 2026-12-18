# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""Session keys in LiteLLM, the model route provider and the synthetic model."""

from __future__ import annotations

import copy
import hashlib
import json
import sqlite3
import subprocess
from collections.abc import Callable, Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest
from fakes import SYNTHETIC_PRICES
from heartwood_platform import synthetic_model
from heartwood_platform.common.serving import TlsSettings
from heartwood_platform.control.inference import (
    DISCOVERY_ROUTES,
    WORKER_ROUTES,
    InferenceSetupError,
    ManagedInference,
    RouteModel,
    SessionRoute,
    request_headroom,
)
from heartwood_platform.control.litellm import (
    UNKNOWN_KEY_DETAIL,
    InferenceGatewayError,
    LiteLLM,
    Spend,
    UnknownKeyError,
    key_hash,
)
from heartwood_platform.control.openshell import (
    OpenShellProviders,
    ProviderBinding,
    ProviderError,
    ProviderRoute,
)
from heartwood_platform.control.prices import PriceSheet
from starlette.testclient import TestClient

_PRICES = PriceSheet.model_validate_json(json.dumps(SYNTHETIC_PRICES))
# 4096 input tokens at 0.50 and 1024 output tokens at 1.50 per million.
_MODELS = (RouteModel("synthetic-coder", 4096, 1024, supports_tool_calls=True),)
_HEADROOM = Decimal("0.003584")
_MASTER = "sk-master"
_ROUTE = SessionRoute(
    "https://openshell.hw-s-abc.svc.cluster.local:8080",
    {"ca.crt": "ca", "tls.crt": "certificate", "tls.key": "private key"},
)


class FakeProxy:
    """LiteLLM's key routes, with spending recorded only when a test flushes it."""

    def __init__(self) -> None:
        self.keys: dict[str, dict[str, Any]] = {}
        self.archived: dict[str, dict[str, Any]] = {}
        self.fenced: set[str] = set()
        self.pending: set[str] = set()
        self.requests: list[tuple[str, dict[str, Any]]] = []
        self.counter = 0

    def spend(self, token: str, amount: str, *, estimated: bool = False) -> None:
        """Count spending in memory, as a request does before it is recorded.

        An estimated amount is the worst case that the proxy charged for a request that
        ended without terminal usage.
        """
        self.keys[token]["live"] += Decimal(amount)
        if estimated:
            self.keys[token]["estimated"] += Decimal(amount)

    def flush(self) -> None:
        for key in self.keys.values():
            key["spend"] = key["live"]

    def handler(self, request: httpx.Request) -> httpx.Response:
        if request.headers.get("Authorization") != f"Bearer {_MASTER}":
            return httpx.Response(401)
        body = json.loads(request.content) if request.content else {}
        self.requests.append((request.url.path, body))
        if request.url.path == "/key/generate":
            self.counter += 1
            key = body.get("key", f"sk-generated-{self.counter}")
            token = key_hash(key)
            if token in self.fenced:
                return httpx.Response(409)
            self.keys[token] = {
                **body,
                "spend": Decimal(0),
                "live": Decimal(0),
                "estimated": Decimal(0),
            }
            return httpx.Response(200, json={"key": key, "key_alias": body["key_alias"]})
        if request.url.path == "/key/update":
            fields = dict(body)
            token = fields.pop("key")
            if token not in self.keys:
                return httpx.Response(404)
            self.keys[token].update(fields)
            return httpx.Response(200, json={})
        if request.url.path == "/key/info":
            token = request.url.params["key"]
            if token in self.keys:
                entry = self.keys[token]
                status = "revoked" if entry.get("blocked") else "active"
            elif token in self.archived:
                entry = self.archived[token]
                status = "deleted"
            else:
                return httpx.Response(404)
            info = {
                "spend": float(entry["spend"]),
                "max_budget": entry["max_budget"],
                "status": status,
            }
            return httpx.Response(200, json={"key": token, "info": info})
        if request.url.path == "/heartwood/keys/drain":
            token = body["key"]
            if token not in self.keys:
                return httpx.Response(404, json={"detail": "The worker key does not exist"})
            entry = self.keys[token]
            entry["blocked"] = True
            if token in self.pending or entry["spend"] != entry["live"]:
                return httpx.Response(200, json={"drained": False})
            return httpx.Response(
                200,
                json={
                    "drained": True,
                    "spend": float(entry["spend"]),
                    "estimated": float(entry["estimated"]),
                },
            )
        if request.url.path == "/key/delete":
            for token in body["keys"]:
                if entry := self.keys.pop(token, {}):
                    self.archived[token] = entry
            return httpx.Response(200, json={"deleted_keys": body["keys"]})
        if request.url.path == "/heartwood/keys/fence-creation":
            self.fenced.add(body["key"])
            return httpx.Response(200, json={"fenced": True})
        return httpx.Response(404)


class FakeOpenShell:
    """The OpenShell command-line tool against one session gateway."""

    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.credentials: list[str] = []
        self.workspaces: set[str] = set()
        self.profiles: dict[str, dict[str, Any]] = {}
        self.profile_ids: dict[str, str] = {}
        self.profile_generation = 0
        self.providers: dict[str, str] = {}
        self.mutation_receipts: dict[str, tuple[list[str], str, dict[str, object]]] = {}
        self.provider_id = ""
        self.version = 0
        self.provider_types: dict[str, str] = {}
        self.provider_metadata: dict[str, object] = {}
        self.fail: str | None = None
        # Requests to the gateway that fail to connect, as a new or restarted gateway's
        # can, and the seconds that each of them takes.
        self.unreachable = 0
        self.unreachable_seconds = 0.0
        self.advance: Callable[[float], None] = lambda _: None
        self.timeouts: list[float] = []

    def profile_binding(self, name: str) -> str | None:
        profile = self.profiles.get(name)
        if (
            profile is None
            or profile.get("scope") != "workspace"
            or profile.get("source") != "user"
        ):
            return None
        return f"{name}:{self.profile_ids[name]}:{profile['resource_version']}"

    def metadata(self, name: str) -> dict[str, object]:
        return {
            "name": name,
            "id": self.provider_id,
            "workspace": "research",
            "profile_workspace": "research",
            "type": self.provider_types[name],
            "resource_version": self.version,
            "credential_keys": ["HEARTWOOD_PLATFORM_MODEL_KEY"],
            **self.provider_metadata,
        }

    def run(
        self, arguments: Sequence[str], environment: dict[str, str], timeout: float
    ) -> subprocess.CompletedProcess[str]:
        command = list(arguments[1:])
        self.calls.append(command)
        self.timeouts.append(timeout)
        # The key never appears in the arguments.
        assert not any(value.startswith("sk-") for value in arguments)
        home = Path(environment["XDG_CONFIG_HOME"])

        def done(
            code: int = 0, stderr: str = "", *, stdout: str = ""
        ) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(command, code, stdout, stderr)

        if self.unreachable and command[:2] != ["gateway", "add"]:
            self.unreachable -= 1
            self.advance(self.unreachable_seconds)
            return done(1, "Error: connect error: transport error")
        if self.fail is not None and command[:2] == self.fail.split():
            return done(1, "error: the gateway refused the request")
        if command[:2] == ["gateway", "add"]:
            mtls = home / "openshell" / "gateways" / "session" / "mtls"
            assert (mtls / "tls.key").read_text() == "private key"
            assert oct((mtls / "tls.key").stat().st_mode)[-3:] == "600"
            return done()
        assert command[-4:-2] == ["--gateway", "session"] or command[-2:] == [
            "--gateway",
            "session",
        ]
        if command[:2] == ["workspace", "get"]:
            if command[2] in self.workspaces:
                return done()
            return done(
                1,
                "Error:   \u00d7 code: 'Some requested entity was not found', message: "
                '"workspace not found"',
            )
        if command[:2] == ["workspace", "create"]:
            self.workspaces.add(command[3])
            return done()
        assert command[-2:] == ["--workspace", "research"]
        if command[:2] == ["profile", "list"]:
            assert command[2:4] == ["--output", "json"]
            return done(stdout=json.dumps(list(self.profiles.values())))
        if command[:2] == ["profile", "export"]:
            assert command[3:5] == ["--output", "json"]
            if command[2] not in self.profiles:
                return done(
                    1,
                    "code: 'Some requested entity was not found', message: "
                    '"provider profile not found"',
                )
            profile = self.profiles[command[2]].copy()
            if "--include-workspace-binding" in command:
                binding = self.profile_binding(command[2])
                if binding is not None:
                    profile["workspace_binding"] = binding
            return done(stdout=json.dumps(profile))
        if command[:2] in (["profile", "import"], ["profile", "update"]):
            profile = json.loads(Path(command[command.index("--file") + 1]).read_text())
            if command[1] == "update":
                assert command[2] == profile["id"]
                expected_profile = command[command.index("--expected-profile-binding") + 1]
                if self.profile_binding(command[2]) != expected_profile:
                    return done(1, "workspace provider profile binding changed")
                if profile["resource_version"] != self.profiles[command[2]]["resource_version"]:
                    return done(1, "the provider profile was modified concurrently")
            else:
                assert profile["id"] not in self.profiles
                self.profile_generation += 1
                self.profile_ids[profile["id"]] = f"profile-{self.profile_generation}"
            profile["resource_version"] = profile.get("resource_version", 0) + 1
            self.profiles[profile["id"]] = {**profile, "scope": "workspace", "source": "user"}
            return done()
        if command[:2] == ["provider", "list"]:
            assert command[2:4] == ["--output", "json"]
            entries = [self.metadata(name) for name in self.providers]
            return done(stdout=json.dumps({"providers": entries, "next_page_token": ""}))
        if command[:2] == ["provider", "get"]:
            if command[-1] not in self.workspaces:
                return done(
                    1,
                    "code: 'Some requested entity was not found', message: "
                    + json.dumps(f"workspace '{command[-1]}' not found"),
                )
            if command[2] in self.providers:
                return done()
            return done(
                1,
                "Error:   \u00d7 code: 'Some requested entity was not found', message: "
                '"provider not found"',
            )
        if command[:2] in (["provider", "create"], ["provider", "update"]):
            name = command[3] if command[1] == "create" else command[2]
            receipt_index = command.index("--binding-file") + 1
            receipt_path = Path(command[receipt_index])
            arguments_without_path = [*command[:receipt_index], *command[receipt_index + 1 :]]
            variable = command[command.index("--credential") + 1]
            credential = environment[variable]
            request_id = (
                command[command.index("--request-id") + 1] if "--request-id" in command else ""
            )
            if saved := self.mutation_receipts.get(request_id):
                previous_arguments, previous_credential, receipt = saved
                if (arguments_without_path, credential) != (
                    previous_arguments,
                    previous_credential,
                ):
                    return done(1, "request id was used with different arguments")
                if name not in self.providers or (receipt["id"], receipt["resource_version"]) != (
                    self.provider_id,
                    self.version,
                ):
                    return done(1, "saved provider revision is unavailable")
                receipt_path.write_text(json.dumps(receipt))
                return done()
            profile_id = (
                command[command.index("--type") + 1]
                if command[1] == "create"
                else self.provider_types.get(name, name)
            )
            expected_profile = command[command.index("--expected-profile-binding") + 1]
            if self.profile_binding(profile_id) != expected_profile:
                return done(1, "workspace provider profile binding changed")
            if command[1] == "create":
                if name in self.providers:
                    return done(1, "provider already exists")
                self.provider_id = f"provider-{len(self.credentials) + 1}"
                self.version = 1
                self.provider_types[name] = command[command.index("--type") + 1]
            else:
                if name not in self.providers:
                    return done(1, "provider precondition failed")
                metadata = self.metadata(name)
                if (
                    command[command.index("--expected-id") + 1] != metadata["id"]
                    or int(command[command.index("--expected-resource-version") + 1])
                    != metadata["resource_version"]
                ):
                    return done(1, "provider precondition failed")
                self.version += 1
            receipt = self.metadata(name)
            if request_id:
                self.mutation_receipts[request_id] = (arguments_without_path, credential, receipt)
            receipt_path.write_text(json.dumps(receipt))
            self.providers[name] = credential
            self.credentials.append(credential)
            return done()
        raise AssertionError(f"unexpected command {command}")


class Route:
    """ManagedInference with a fake proxy and a fake OpenShell gateway."""

    def __init__(self, tmp_path: Path) -> None:
        self.proxy = FakeProxy()
        self.openshell = FakeOpenShell()
        self.sleeps: list[float] = []
        self.now = 0.0
        self.openshell.advance = self.advance
        client = httpx.Client(
            base_url="https://litellm.test:4000", transport=httpx.MockTransport(self.proxy.handler)
        )
        self.providers = OpenShellProviders(
            Path("/usr/local/bin/openshell"),
            ProviderRoute(
                name="platform-route",
                workspace="research",
                placeholder_env="HEARTWOOD_PLATFORM_MODEL_KEY",
                host="litellm.heartwood-platform.svc.cluster.local",
                port=4000,
                path="/v1/chat/completions",
                binaries=("/usr/local/bin/python3.12",),
            ),
            tmp_path,
            run=self.openshell.run,
            sleep=self.sleep,
            clock=lambda: self.now,
            wall_clock=lambda: 1_800_000_000.0,
        )
        self.database = tmp_path / "control.sqlite3"
        self.litellm = LiteLLM(client, lambda: _MASTER)
        self.inference = self.configured(_MODELS)

    def configured(self, models: tuple[RouteModel, ...]) -> ManagedInference:
        return ManagedInference(
            self.database,
            self.litellm,
            self.providers,
            models,
            _PRICES,
            settle_wait_seconds=25,
            poll_seconds=5,
            sleep=self.sleep,
            monotonic=lambda: self.now,
        )

    def advance(self, seconds: float) -> None:
        self.now += seconds

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds
        # LiteLLM records the spending of the last requests during the wait.
        self.proxy.flush()

    def worker_key(self) -> tuple[str, dict[str, Any]]:
        (found,) = [
            (token, key)
            for token, key in self.proxy.keys.items()
            if key["metadata"]["purpose"] == "worker"
        ]
        return found


@pytest.fixture
def route(tmp_path: Path) -> Route:
    return Route(tmp_path)


def _worker(route: Route, token: str) -> bool:
    return bool(route.proxy.keys[token]["metadata"]["purpose"] == "worker")


def test_the_headroom_is_the_largest_cost_of_one_request() -> None:
    assert request_headroom(_MODELS, _PRICES) == _HEADROOM
    two = (*_MODELS, RouteModel("synthetic-coder", 8192, 1024))
    assert request_headroom(two, _PRICES) == Decimal("0.005632")
    for models in (
        (),
        (RouteModel("unpriced", 1, 1),),
        (RouteModel("synthetic-batch-small", 1, 1),),
    ):
        with pytest.raises(InferenceSetupError):
            request_headroom(models, _PRICES)


def test_a_launch_gives_the_worker_key_to_the_provider_and_a_discovery_key_to_the_gateway(
    route: Route,
) -> None:
    files = route.inference.prepare("abc", "demo", Decimal("0.006"), _ROUTE)

    token, worker = route.worker_key()
    assert worker["models"] == ["synthetic-coder"]
    assert worker["allowed_routes"] == list(WORKER_ROUTES)
    assert worker["max_budget"] == pytest.approx(0.006 - 0.003584)
    assert worker["metadata"] == {
        "session": "abc",
        "project": "demo",
        "purpose": "worker",
        "heartwood_accounting": "1",
    }
    assert worker["max_parallel_requests"] == 1
    (discovery,) = [key for key in route.proxy.keys.values() if key is not worker]
    assert discovery["allowed_routes"] == list(DISCOVERY_ROUTES)
    assert discovery["models"] == ["synthetic-coder"]
    assert key_hash(files["model-discovery-key"]) in route.proxy.keys
    # Only the provider holds the worker key, under the route's endpoint and programs.
    assert route.openshell.providers == {"platform-route": "sk-generated-1"}
    assert key_hash(route.openshell.providers["platform-route"]) == token
    profile = route.openshell.profiles["platform-route"]
    assert profile["endpoints"] == [
        {
            "host": "litellm.heartwood-platform.svc.cluster.local",
            "port": 4000,
            "path": "/v1/chat/completions",
            "protocol": "rest",
            "enforcement": "enforce",
            "rules": [{"allow": {"method": "POST", "path": "/v1/chat/completions"}}],
        }
    ]
    assert profile["credentials"][0]["env_vars"] == ["HEARTWOOD_PLATFORM_MODEL_KEY"]
    assert profile["binaries"] == ["/usr/local/bin/python3.12"]
    assert route.openshell.workspaces == {"research"}
    # The control service keeps no key, and its scratch registrations are gone.
    database = (Path(route.providers._scratch) / "control.sqlite3").read_bytes()
    assert b"sk-generated" not in database
    assert not list(Path(route.providers._scratch).glob("openshell-*"))


def test_a_relaunch_keeps_the_worker_key_with_the_current_models(route: Route) -> None:
    remaining = RouteModel("local-model", 4096, 1024)
    route.inference = route.configured((*_MODELS, remaining))
    route.inference.prepare("abc", "demo", Decimal("0.006"), _ROUTE)
    first, _ = route.worker_key()
    previous_discovery = {token for token, key in route.proxy.keys.items() if token != first}

    route.inference = route.configured((remaining,))
    files = route.inference.prepare("abc", "demo", Decimal("0.006"), _ROUTE)

    assert route.worker_key()[0] == first
    assert ("/key/update", {"key": first, "models": ["local-model"]}) in route.proxy.requests
    assert route.worker_key()[1]["models"] == ["local-model"]
    assert route.proxy.keys[key_hash(files["model-discovery-key"])]["models"] == ["local-model"]
    # A gateway started before keeps the previous discovery key until the next launch.
    assert previous_discovery <= set(route.proxy.keys)
    assert key_hash(files["model-discovery-key"]) in route.proxy.keys
    route.inference.prepare("abc", "demo", Decimal("0.006"), _ROUTE)
    assert not previous_discovery & set(route.proxy.keys)
    assert route.openshell.credentials == ["sk-generated-1"]


def test_lost_workspace_is_recreated_using_the_distinct_lookup_diagnostics(route: Route) -> None:
    route.inference.prepare("abc", "demo", Decimal("0.006"), _ROUTE)
    old, _ = route.worker_key()
    route.openshell.workspaces.clear()
    route.openshell.providers.clear()
    route.openshell.profiles.clear()

    route.inference.prepare("abc", "demo", Decimal("0.006"), _ROUTE)

    new, _ = route.worker_key()
    assert new != old
    assert key_hash(route.openshell.providers["platform-route"]) == new
    assert route.openshell.workspaces == {"research"}


@pytest.mark.parametrize(
    ("lookup", "message"),
    [("workspace", "workspace 'research' not found"), ("provider", "workspace not found")],
)
def test_unexpected_not_found_diagnostic_does_not_authorize_provisioning(
    route: Route, lookup: str, message: str
) -> None:
    route.inference.prepare("abc", "demo", Decimal("0.006"), _ROUTE)
    route.openshell.calls.clear()

    def run(
        arguments: Sequence[str], environment: dict[str, str], timeout: float
    ) -> subprocess.CompletedProcess[str]:
        if list(arguments[1:3]) == [lookup, "get"]:
            diagnostic = "code: 'Some requested entity was not found', message: " + json.dumps(
                message
            )
            return subprocess.CompletedProcess(arguments, 1, "", diagnostic)
        return route.openshell.run(arguments, environment, timeout)

    route.providers._runner = run
    with pytest.raises(ProviderError, match=f"look up the {lookup}"):
        route.providers.apply(_ROUTE.endpoint, _ROUTE.client, "sk-unused", None)
    assert all(call[1] != "create" for call in route.openshell.calls)
    assert route.openshell.credentials == ["sk-generated-1"]


@pytest.mark.parametrize(
    "metadata",
    [
        {"config_keys": ["UPSTREAM_BASE_URL"]},
        {"profile_workspace": ""},
        {"profile_workspace": "another-workspace"},
        {"id": "same-name-replacement"},
        {"resource_version": 2},
        {"config_keys": ["OTHER_OPTION"]},
        {"credential_expires_at_ms": {"HEARTWOOD_PLATFORM_MODEL_KEY": 1_799_999_999_999}},
        {"credential_expires_at_ms": {"HEARTWOOD_PLATFORM_MODEL_KEY": 1_800_000_000_000}},
        {"credential_expires_at_ms": {"HEARTWOOD_PLATFORM_MODEL_KEY": "1800000000001"}},
        {"credential_expires_at_ms": {"unknown": 1_800_000_000_001}},
    ],
)
def test_relaunch_refuses_unverified_provider_configuration_or_expiry(
    route: Route, metadata: dict[str, object]
) -> None:
    route.inference.prepare("abc", "demo", Decimal("0.006"), _ROUTE)
    keys = copy.deepcopy(route.proxy.keys)
    route.openshell.provider_metadata = metadata
    route.inference = route.configured(_MODELS)
    with pytest.raises(ProviderError):
        route.inference.prepare("abc", "demo", Decimal("0.006"), _ROUTE)

    assert route.proxy.keys == keys
    assert route.openshell.credentials == ["sk-generated-1"]


def test_worker_credential_with_one_millisecond_remaining_can_be_reused(route: Route) -> None:
    route.inference.prepare("abc", "demo", Decimal("0.006"), _ROUTE)
    worker, _ = route.worker_key()
    route.openshell.provider_metadata = {
        "credential_expires_at_ms": {"HEARTWOOD_PLATFORM_MODEL_KEY": 1_800_000_000_001}
    }
    route.inference.prepare("abc", "demo", Decimal("0.006"), _ROUTE)

    assert route.worker_key()[0] == worker
    assert route.openshell.credentials == ["sk-generated-1"]


def test_relaunch_repairs_the_profile_without_changing_the_worker_key(route: Route) -> None:
    route.inference.prepare("abc", "demo", Decimal("0.006"), _ROUTE)
    token, worker = route.worker_key()
    route.proxy.spend(token, "0.001")
    expected_key = copy.deepcopy(worker)
    profile = route.openshell.profiles["platform-route"]
    expected_profile = copy.deepcopy(profile)
    profile["endpoints"][0]["host"] = "stale.example.test"
    profile["binaries"].append("/extra-program")
    profile["files"] = [{"path": "stale", "content": "synthetic"}]

    route.inference.prepare("abc", "demo", Decimal("0.006"), _ROUTE)
    route.inference.prepare("abc", "demo", Decimal("0.006"), _ROUTE)

    assert route.openshell.profiles["platform-route"] == {**expected_profile, "resource_version": 2}
    assert sum(call[:2] == ["profile", "update"] for call in route.openshell.calls) == 1
    assert route.worker_key() == (token, expected_key)
    assert route.openshell.credentials == ["sk-generated-1"]


@pytest.mark.parametrize(
    "conflict",
    ["stale_version", "attached_binding", "incorrect_export", "wrong_type", "shadowed", "rebound"],
)
def test_conflicting_profile_relaunch_refuses_without_rotating(
    route: Route,
    conflict: str,
) -> None:
    route.inference.prepare("abc", "demo", Decimal("0.006"), _ROUTE)
    keys = copy.deepcopy(route.proxy.keys)
    profile = route.openshell.profiles["platform-route"]
    profile["binaries"].append("/stale")
    if conflict == "wrong_type":
        route.openshell.provider_types["platform-route"] = "different"
    if conflict == "shadowed":
        route.openshell.profiles["platform-fallback"] = {**profile, "scope": "platform"}
    updates = 0

    def run(
        arguments: Sequence[str], environment: dict[str, str], timeout: float
    ) -> subprocess.CompletedProcess[str]:
        nonlocal updates
        if list(arguments[1:3]) == ["profile", "update"]:
            updates += 1
            if conflict == "stale_version":
                profile["resource_version"] += 1
            if conflict == "attached_binding":
                return subprocess.CompletedProcess(
                    arguments, 1, "", "attached sandbox binding conflict"
                )
            if conflict == "incorrect_export":
                return subprocess.CompletedProcess(arguments, 0, "", "")
        result = route.openshell.run(arguments, environment, timeout)
        if conflict == "rebound" and updates and list(arguments[1:3]) == ["provider", "list"]:
            document = json.loads(result.stdout)
            document["providers"][0]["id"] = "replacement"
            result.stdout = json.dumps(document)
        return result

    route.providers._runner = run
    with pytest.raises(ProviderError):
        route.inference.prepare("abc", "demo", Decimal("0.006"), _ROUTE)

    assert updates == (0 if conflict in {"wrong_type", "shadowed"} else 1)
    assert route.proxy.keys == keys
    assert route.openshell.credentials == ["sk-generated-1"]


def test_relaunch_refuses_when_the_provider_disappears_during_a_matching_export(
    route: Route,
) -> None:
    route.inference.prepare("abc", "demo", Decimal("0.006"), _ROUTE)
    keys = copy.deepcopy(route.proxy.keys)

    def run(
        arguments: Sequence[str], environment: dict[str, str], timeout: float
    ) -> subprocess.CompletedProcess[str]:
        if list(arguments[1:3]) == ["profile", "export"]:
            route.openshell.providers.clear()
        return route.openshell.run(arguments, environment, timeout)

    route.providers._runner = run
    with pytest.raises(ProviderError, match="changed during profile reconciliation"):
        route.inference.prepare("abc", "demo", Decimal("0.006"), _ROUTE)

    assert route.proxy.keys == keys
    assert route.openshell.credentials == ["sk-generated-1"]


@pytest.mark.parametrize("update", [False, True])
@pytest.mark.parametrize("change", ["revision", "replacement", "platform"])
def test_openshell_mutation_requires_the_verified_workspace_profile(
    route: Route, update: bool, change: str
) -> None:
    client = {"ca.crt": "ca", "tls.crt": "cert", "tls.key": "private key"}
    expected = (
        route.providers.apply("https://gateway.test", client, "sk-initial", None)
        if update
        else None
    )

    def run(
        arguments: Sequence[str], environment: dict[str, str], timeout: float
    ) -> subprocess.CompletedProcess[str]:
        if list(arguments[1:3]) in (["provider", "create"], ["provider", "update"]):
            profile = route.openshell.profiles["platform-route"]
            if change == "revision":
                profile["resource_version"] += 1
            elif change == "replacement":
                route.openshell.profile_ids["platform-route"] = "replacement"
            else:
                profile["scope"] = "platform"
        return route.openshell.run(arguments, environment, timeout)

    route.providers._runner = run
    with pytest.raises(ProviderError):
        route.providers.apply("https://gateway.test", client, "sk-next", expected)
    assert route.openshell.credentials == (["sk-initial"] if update else [])


def test_openshell_profile_repair_refuses_replacement_at_the_same_revision(route: Route) -> None:
    endpoint = "https://gateway.test"
    client = {"ca.crt": "ca", "tls.crt": "cert", "tls.key": "private key"}
    expected = route.providers.apply(endpoint, client, "sk-initial", None)
    profile_id = "platform-route"
    route.openshell.profiles[profile_id]["binaries"].append("/stale")
    replacement = {
        **route.openshell.profiles[profile_id],
        "binaries": ["/replacement"],
    }
    original_binding = route.openshell.profile_binding(profile_id)

    def run(
        arguments: Sequence[str], environment: dict[str, str], timeout: float
    ) -> subprocess.CompletedProcess[str]:
        if list(arguments[1:3]) == ["profile", "update"]:
            assert arguments[arguments.index("--expected-profile-binding") + 1] == original_binding
            route.openshell.profiles[profile_id] = replacement
            route.openshell.profile_ids[profile_id] = "replacement"
        return route.openshell.run(arguments, environment, timeout)

    route.providers._runner = run
    with pytest.raises(ProviderError, match="profile binding changed"):
        route.providers.reconcile(endpoint, client, expected)

    assert route.openshell.profiles[profile_id] == replacement
    assert route.openshell.credentials == ["sk-initial"]


@pytest.mark.parametrize(("update", "receipt_version"), [(False, 2), (True, 1), (True, 3)])
def test_openshell_requires_the_exact_mutation_receipt_revision(
    route: Route, update: bool, receipt_version: int
) -> None:
    client = {"ca.crt": "ca", "tls.crt": "cert", "tls.key": "private key"}
    expected = (
        route.providers.apply("https://gateway.test", client, "sk-initial", None)
        if update
        else None
    )

    def run(
        arguments: Sequence[str], environment: dict[str, str], timeout: float
    ) -> subprocess.CompletedProcess[str]:
        result = route.openshell.run(arguments, environment, timeout)
        if result.returncode == 0 and "--binding-file" in arguments:
            receipt = Path(arguments[arguments.index("--binding-file") + 1])
            document = json.loads(receipt.read_bytes())
            document["resource_version"] = receipt_version
            receipt.write_text(json.dumps(document))
        return result

    route.providers._runner = run
    with pytest.raises(ProviderError, match="different provider revision"):
        route.providers.apply("https://gateway.test", client, "sk-next", expected)


@pytest.mark.parametrize("update", [False, True])
def test_openshell_replays_the_original_mutation_after_a_lost_receipt(
    route: Route, update: bool
) -> None:
    endpoint = "https://gateway.test"
    client = {"ca.crt": "ca", "tls.crt": "cert", "tls.key": "private key"}
    expected = route.providers.apply(endpoint, client, "sk-initial", None) if update else None
    profile_binding = route.providers.prepare_mutation(endpoint, client, expected)
    lost_receipt = False

    def run(
        arguments: Sequence[str], environment: dict[str, str], timeout: float
    ) -> subprocess.CompletedProcess[str]:
        nonlocal lost_receipt
        if list(arguments[1:3]) != ["gateway", "add"]:
            assert list(arguments[1:3]) == ["provider", "update" if update else "create"]
            assert arguments[arguments.index("--request-id") + 1] == request_id
        response = route.openshell.run(arguments, environment, timeout)
        if not lost_receipt and response.returncode == 0 and "--binding-file" in arguments:
            receipt = Path(arguments[arguments.index("--binding-file") + 1])
            receipt.unlink()
            lost_receipt = True
        return response

    request_id = "7d6d1866-c245-4949-8f47-5c3ec0fcad69"
    route.providers._runner = run

    def apply() -> ProviderBinding:
        return route.providers.apply(
            endpoint,
            client,
            "sk-next",
            expected,
            request_id=request_id,
            profile_binding=profile_binding,
        )

    with pytest.raises(ProviderError, match="did not confirm the provider mutation"):
        apply()
    assert apply().version == (2 if update else 1)
    assert route.openshell.credentials == (["sk-initial", "sk-next"] if update else ["sk-next"])
    with pytest.raises(ProviderError, match="different arguments"):
        route.providers.apply(
            endpoint,
            client,
            "sk-next",
            expected,
            request_id=request_id,
            profile_binding=f"{profile_binding}-changed",
        )
    route.openshell.version += 1
    with pytest.raises(ProviderError, match="saved provider revision is unavailable"):
        apply()


def test_settlement_blocks_the_key_waits_for_its_spending_and_records_it(route: Route) -> None:
    route.inference.prepare("abc", "demo", Decimal("0.006"), _ROUTE)
    token, _ = route.worker_key()
    # Two requests: the second ended above the key's budget of 0.002416.
    route.proxy.spend(token, "0.00125")
    route.proxy.spend(token, "0.00125")

    incurred = route.inference.settle("abc")

    assert incurred == Spend(Decimal("0.0025"))
    drained = [body for path, body in route.proxy.requests if path == "/heartwood/keys/drain"]
    assert drained == [{"key": token}, {"key": token}]
    assert route.sleeps == [5]
    assert route.proxy.keys == {}
    # A repeated settlement after the keys are gone returns the recorded amount.
    assert route.inference.settle("abc") == Spend(Decimal("0.0025"))
    route.inference.forget("abc")
    assert route.inference.settle("abc") == Spend(Decimal(0))


def test_settlement_waits_when_a_stream_outlasts_equal_spend_readings(route: Route) -> None:
    route.inference.prepare("abc", "demo", Decimal("0.006"), _ROUTE)
    token, _ = route.worker_key()
    route.proxy.pending.add(token)

    def sleep(seconds: float) -> None:
        assert route.proxy.keys[token]["blocked"] is True
        route.sleep(seconds)
        if len(route.sleeps) <= 1:
            assert route.proxy.keys[token]["spend"] == 0
            return
        route.proxy.spend(token, "0.00125")
        route.proxy.flush()
        route.proxy.pending.remove(token)

    route.inference._sleep = sleep

    assert route.inference.settle("abc") == Spend(Decimal("0.00125"))
    assert route.sleeps == [5, 5]


def test_settlement_charges_the_whole_budget_of_a_worker_key_the_proxy_does_not_have(
    route: Route,
) -> None:
    route.inference.prepare("abc", "demo", Decimal("0.006"), _ROUTE)
    token, _ = route.worker_key()
    # The proxy's database is from before the session's first launch.
    route.proxy.keys.clear()

    budget = Decimal("0.006") - _HEADROOM
    assert route.inference.settle("abc") == Spend(budget, budget)

    # The key cannot be created afterwards, and a restart keeps the settlement.
    assert token in route.proxy.fenced
    reopened = route.configured(_MODELS)
    assert reopened.settled("abc")
    assert reopened.settle("abc") == Spend(budget, budget)


def test_a_launch_replaces_a_worker_key_the_proxy_does_not_have_with_nothing_to_spend(
    route: Route,
) -> None:
    route.inference.prepare("abc", "demo", Decimal("0.006"), _ROUTE)
    old, _ = route.worker_key()
    # A restore into a new cluster: the proxy's database is from before the session's
    # first launch, and the session's new OpenShell gateway has no provider.
    route.proxy.keys.clear()
    route.openshell.providers.clear()

    files = route.inference.prepare("abc", "demo", Decimal("0.006"), _ROUTE)

    new, key = route.worker_key()
    assert new != old
    assert old in route.proxy.fenced
    assert key["max_budget"] == 0
    assert key_hash(route.openshell.providers["platform-route"]) == new
    assert key_hash(files["model-discovery-key"]) in route.proxy.keys
    # The session's deletion settles the lost key's whole budget as an estimate.
    budget = Decimal("0.006") - _HEADROOM
    assert route.inference.settle("abc") == Spend(budget, budget)


def test_an_unknown_successor_of_an_interrupted_rotation_is_settled_within_the_budget(
    route: Route,
) -> None:
    route.inference.prepare("abc", "demo", Decimal("0.006"), _ROUTE)
    old, _ = route.worker_key()
    route.proxy.spend(old, "0.001")
    route.openshell.fail = "provider update"
    with pytest.raises(ProviderError):
        route.inference.rotate("abc", "demo", _ROUTE)
    # The proxy's database is from before the rotation created the successor.
    successor = next(token for token in route.proxy.keys if token != old and _worker(route, token))
    del route.proxy.keys[successor]

    budget = Decimal("0.006") - _HEADROOM
    assert route.inference.settle("abc") == Spend(budget, budget - Decimal("0.001"))
    assert successor in route.proxy.fenced


def test_another_failure_of_the_drain_keeps_the_record_of_an_unmeasured_worker_key(
    route: Route,
) -> None:
    route.inference.prepare("abc", "demo", Decimal("0.006"), _ROUTE)

    def unavailable(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/heartwood/keys/drain":
            return httpx.Response(503)
        return route.proxy.handler(request)

    failing = LiteLLM(
        httpx.Client(
            base_url="https://litellm.test:4000", transport=httpx.MockTransport(unavailable)
        ),
        lambda: _MASTER,
    )
    route.litellm = failing
    with pytest.raises(InferenceGatewayError, match="keys/drain with 503"):
        route.configured(_MODELS).settle("abc")
    assert not route.configured(_MODELS).settled("abc")


def test_rotation_carries_the_spending_and_replaces_the_provider_credential(route: Route) -> None:
    route.inference.prepare("abc", "demo", Decimal("0.006"), _ROUTE)
    old, _ = route.worker_key()
    route.proxy.spend(old, "0.00125")

    route.inference.rotate("abc", "demo", _ROUTE)

    new, key = route.worker_key()
    assert new != old
    assert old not in route.proxy.keys
    assert key["max_budget"] == pytest.approx(0.002416 - 0.00125)
    assert len(route.openshell.credentials) == 2
    assert key_hash(route.openshell.credentials[-1]) == new
    route.proxy.spend(new, "0.001")
    assert route.inference.settle("abc") == Spend(Decimal("0.00225"))


def test_settlement_reports_estimated_spending_carried_across_a_rotation(route: Route) -> None:
    route.inference.prepare("abc", "demo", Decimal("0.006"), _ROUTE)
    old, _ = route.worker_key()
    # The proxy charged one request with usage and the worst case of one without.
    route.proxy.spend(old, "0.00125")
    route.proxy.spend(old, "0.001", estimated=True)

    route.inference.rotate("abc", "demo", _ROUTE)
    new, key = route.worker_key()
    assert key["max_budget"] == pytest.approx(0.002416 - 0.00225)
    route.proxy.spend(new, "0.0005", estimated=True)

    expected = Spend(Decimal("0.00275"), Decimal("0.0015"))
    assert route.inference.settle("abc") == expected
    # The recorded settlement keeps the estimated part after a restart.
    assert route.configured(_MODELS).settle("abc") == expected


def test_a_pre_admission_failure_keeps_the_previous_key_fenced(route: Route) -> None:
    route.inference.prepare("abc", "demo", Decimal("0.006"), _ROUTE)
    old, _ = route.worker_key()
    route.proxy.spend(old, "0.00125")
    route.openshell.fail = "provider update"

    with pytest.raises(ProviderError):
        route.inference.rotate("abc", "demo", _ROUTE)

    key = route.proxy.keys[old]
    assert key["max_budget"] == pytest.approx(0.002416)
    assert key["blocked"] is True
    assert route.openshell.providers["platform-route"] == "sk-generated-1"
    route.openshell.fail = None
    route.inference.rotate("abc", "demo", _ROUTE)
    assert route.worker_key()[0] != old


def test_rotation_replays_a_reply_lost_after_installing_the_new_key(route: Route) -> None:
    route.inference.prepare("abc", "demo", Decimal("0.006"), _ROUTE)
    old, _ = route.worker_key()
    route.proxy.spend(old, "0.00125")
    attempts: list[str] = []

    def lose_first_reply(
        arguments: Sequence[str], environment: dict[str, str], timeout: float
    ) -> subprocess.CompletedProcess[str]:
        response = route.openshell.run(arguments, environment, timeout)
        if arguments[1:3] != ["provider", "update"]:
            return response
        assert response.returncode == 0
        attempts.append(arguments[arguments.index("--request-id") + 1])
        if len(attempts) == 1:
            raise subprocess.TimeoutExpired(list(arguments), timeout)
        return response

    route.providers._runner = lose_first_reply
    with pytest.raises(ProviderError, match="did not finish"):
        route.inference.rotate("abc", "demo", _ROUTE)

    successor = route.openshell.providers["platform-route"]
    token = key_hash(successor)
    assert route.proxy.keys[old]["blocked"] is True
    assert token in route.proxy.keys
    assert successor.encode() not in route.database.read_bytes()
    route.proxy.spend(token, "0.001")
    restarted = route.configured(_MODELS)
    restarted.rotate("abc", "demo", _ROUTE)

    assert len(attempts) == 2
    assert attempts[0] == attempts[1]
    assert len(route.openshell.credentials) == 2
    assert route.worker_key()[0] == token
    assert restarted.settle("abc") == Spend(Decimal("0.00225"))
    assert route.proxy.keys == {}


def test_settlement_drains_a_successor_with_an_uncertain_installation(route: Route) -> None:
    route.inference.prepare("abc", "demo", Decimal("0.006"), _ROUTE)
    old, _ = route.worker_key()
    route.proxy.spend(old, "0.00125")

    def lose_reply(
        arguments: Sequence[str], environment: dict[str, str], timeout: float
    ) -> subprocess.CompletedProcess[str]:
        response = route.openshell.run(arguments, environment, timeout)
        if arguments[1:3] == ["provider", "update"]:
            assert response.returncode == 0
            raise subprocess.TimeoutExpired(list(arguments), timeout)
        return response

    route.providers._runner = lose_reply
    with pytest.raises(ProviderError):
        route.inference.rotate("abc", "demo", _ROUTE)

    successor = key_hash(route.openshell.providers["platform-route"])
    route.proxy.spend(successor, "0.001")
    route.proxy.pending.add(successor)
    restarted = route.configured(_MODELS)
    with pytest.raises(InferenceGatewayError, match="unaccounted requests"):
        restarted.settle("abc")
    with pytest.raises(InferenceSetupError, match="no key to rotate"):
        restarted.rotate("abc", "demo", _ROUTE)
    route.proxy.pending.remove(successor)
    assert restarted.settle("abc") == Spend(Decimal("0.00225"))
    assert len(route.openshell.credentials) == 2
    assert route.proxy.keys == {}


def test_rotation_reuses_the_successor_after_its_creation_reply_is_lost(route: Route) -> None:
    route.inference.prepare("abc", "demo", Decimal("0.006"), _ROUTE)
    old, _ = route.worker_key()
    issued: list[str] = []

    def lose_creation_reply(request: httpx.Request) -> httpx.Response:
        response = route.proxy.handler(request)
        if request.url.path == "/key/generate":
            issued.append(key_hash(response.json()["key"]))
            return httpx.Response(503)
        return response

    route.litellm._client._transport = httpx.MockTransport(lose_creation_reply)
    with pytest.raises(InferenceGatewayError, match="key/generate with 503"):
        route.inference.rotate("abc", "demo", _ROUTE)

    assert len(issued) == 1
    assert route.proxy.keys[old]["blocked"] is True
    assert len(route.openshell.credentials) == 1
    restarted = route.configured(_MODELS)
    restarted.rotate("abc", "demo", _ROUTE)
    assert route.worker_key()[0] == issued[0]
    assert len(issued) == 1


def test_settlement_fences_a_successor_create_that_has_not_committed(route: Route) -> None:
    route.inference.prepare("abc", "demo", Decimal("0.006"), _ROUTE)
    waiting: list[httpx.Request] = []

    def defer_create(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/key/generate":
            waiting.append(request)
            return httpx.Response(503)
        return route.proxy.handler(request)

    route.litellm._client._transport = httpx.MockTransport(defer_create)
    with pytest.raises(InferenceGatewayError, match="key/generate with 503"):
        route.inference.rotate("abc", "demo", _ROUTE)

    restarted = route.configured(_MODELS)
    assert restarted.settle("abc") == Spend(Decimal(0))
    (late_create,) = waiting
    assert route.proxy.handler(late_create).status_code == 409
    assert route.proxy.keys == {}


def test_rotation_never_installs_an_archived_successor(route: Route) -> None:
    route.inference.prepare("abc", "demo", Decimal("0.006"), _ROUTE)
    old, _ = route.worker_key()
    route.openshell.fail = "provider update"
    with pytest.raises(ProviderError):
        route.inference.rotate("abc", "demo", _ROUTE)

    successor = next(
        key
        for key in route.proxy.keys
        if key != old and (route.proxy.keys[key]["metadata"]["purpose"] == "worker")
    )
    route.litellm.delete_key(successor)
    route.openshell.fail = None
    restarted = route.configured(_MODELS)
    with pytest.raises(InferenceGatewayError, match="no longer active"):
        restarted.rotate("abc", "demo", _ROUTE)
    assert route.proxy.keys[old]["blocked"] is True
    assert len(route.openshell.credentials) == 1


def test_rotation_keeps_the_original_profile_after_successor_creation_is_uncertain(
    route: Route,
) -> None:
    route.inference.prepare("abc", "demo", Decimal("0.006"), _ROUTE)
    old, _ = route.worker_key()
    handler = route.proxy.handler

    def lose_create_reply(request: httpx.Request) -> httpx.Response:
        answer = handler(request)
        if request.url.path == "/key/generate":
            return httpx.Response(503)
        return answer

    route.litellm._client._transport = httpx.MockTransport(lose_create_reply)
    with pytest.raises(InferenceGatewayError, match="key/generate with 503"):
        route.inference.rotate("abc", "demo", _ROUTE)

    route.openshell.profile_ids["platform-route"] = "another-profile"
    restarted = route.configured(_MODELS)
    with pytest.raises(ProviderError, match="workspace provider profile binding changed"):
        restarted.rotate("abc", "demo", _ROUTE)
    assert route.proxy.keys[old]["blocked"] is True
    assert len(route.openshell.credentials) == 1


def test_rotation_refuses_replay_after_gateway_configuration_changes(route: Route) -> None:
    route.inference.prepare("abc", "demo", Decimal("0.006"), _ROUTE)
    route.openshell.fail = "provider update"
    with pytest.raises(ProviderError):
        route.inference.rotate("abc", "demo", _ROUTE)
    route.openshell.fail = None
    calls = len(route.openshell.calls)

    restarted = route.configured(_MODELS)
    restarted._providers = OpenShellProviders(
        Path("/usr/local/bin/openshell"),
        replace(route.providers._route, placeholder_env="RENAMED_WORKER_KEY"),
        route.database.parent,
        run=route.openshell.run,
    )
    with pytest.raises(InferenceGatewayError, match="provider configuration changed"):
        restarted.rotate("abc", "demo", _ROUTE)
    assert len(route.openshell.calls) == calls


def test_automatic_rotation_validates_the_profile_before_mutating_the_old_key(route: Route) -> None:
    route.inference.prepare("abc", "demo", Decimal("0.006"), _ROUTE)
    token, worker = route.worker_key()
    previous = worker.copy()
    route.openshell.providers.clear()
    route.openshell.fail = "profile export"
    changed = route.configured((RouteModel("local-model", 4096, 1024),))

    with pytest.raises(ProviderError):
        changed.prepare("abc", "demo", Decimal("0.006"), _ROUTE)
    assert route.worker_key() == (token, previous)
    assert changed._rotation("abc") is None


def test_rotation_refuses_to_replace_an_unresolved_gateway_admission(route: Route) -> None:
    route.inference.prepare("abc", "demo", Decimal("0.006"), _ROUTE)
    attempts: list[str] = []

    def refuse_admission_retry(
        arguments: Sequence[str], environment: dict[str, str], timeout: float
    ) -> subprocess.CompletedProcess[str]:
        if arguments[1:3] != ["provider", "update"]:
            return route.openshell.run(arguments, environment, timeout)
        request_id = arguments[arguments.index("--request-id") + 1]
        reason = "mutation remains unresolved" if request_id in attempts else "mutation interrupted"
        attempts.append(request_id)
        return subprocess.CompletedProcess(arguments, 1, "", reason)

    route.providers._runner = refuse_admission_retry
    with pytest.raises(ProviderError, match="mutation interrupted"):
        route.inference.rotate("abc", "demo", _ROUTE)
    restarted = route.configured(_MODELS)
    with pytest.raises(ProviderError, match="mutation remains unresolved"):
        restarted.rotate("abc", "demo", _ROUTE)
    assert len(attempts) == 2
    assert attempts[0] == attempts[1]
    assert len(route.openshell.credentials) == 1
    assert restarted.settle("abc") == Spend(Decimal(0))


def test_settlement_of_an_empty_session_prevents_a_later_launch(route: Route) -> None:
    assert route.inference.settle("abc") == Spend(Decimal(0))
    restarted = route.configured(_MODELS)
    with pytest.raises(InferenceSetupError, match="closing or settled"):
        restarted.prepare("abc", "demo", Decimal("0.006"), _ROUTE)
    assert route.proxy.requests == []


def test_rotation_saves_its_receipt_before_retrying_old_key_deletion(route: Route) -> None:
    route.inference.prepare("abc", "demo", Decimal("0.006"), _ROUTE)
    old, _ = route.worker_key()
    route.proxy.spend(old, "0.00125")
    lost = False

    def lose_retirement_reply(request: httpx.Request) -> httpx.Response:
        nonlocal lost
        response = route.proxy.handler(request)
        if not lost and request.url.path == "/key/delete":
            lost = True
            return httpx.Response(503)
        return response

    route.litellm._client._transport = httpx.MockTransport(lose_retirement_reply)
    with pytest.raises(InferenceGatewayError, match="key/delete with 503"):
        route.inference.rotate("abc", "demo", _ROUTE)

    new, _ = route.worker_key()
    assert new != old
    restarted = route.configured(_MODELS)
    restarted.rotate("abc", "demo", _ROUTE)
    assert route.worker_key()[0] == new
    assert len(route.openshell.credentials) == 2
    assert restarted.settle("abc") == Spend(Decimal("0.00125"))


def test_rotation_does_not_retry_after_the_gateway_receipt_can_expire(route: Route) -> None:
    route.inference.prepare("abc", "demo", Decimal("0.006"), _ROUTE)
    old, _ = route.worker_key()
    route.openshell.fail = "provider update"
    with pytest.raises(ProviderError):
        route.inference.rotate("abc", "demo", _ROUTE)

    with sqlite3.connect(route.database) as connection:
        expired = datetime.now(UTC) - timedelta(days=1)
        connection.execute(
            "UPDATE session_key_rotation SET attempted_at = ?", (expired.isoformat(),)
        )
    route.openshell.fail = None
    calls = len(route.openshell.calls)
    restarted = route.configured(_MODELS)
    with pytest.raises(InferenceSetupError, match="receipt can no longer be replayed"):
        restarted.rotate("abc", "demo", _ROUTE)
    assert len(route.openshell.calls) == calls
    assert route.proxy.keys[old]["blocked"] is True
    assert restarted.settle("abc") == Spend(Decimal(0))


def test_a_rotation_whose_new_key_is_refused_keeps_the_previous_key_fenced(route: Route) -> None:
    route.inference.prepare("abc", "demo", Decimal("0.006"), _ROUTE)
    old, _ = route.worker_key()
    handler = route.proxy.handler

    def refuse_generate(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/key/generate":
            return httpx.Response(500)
        return handler(request)

    route.proxy.handler = refuse_generate  # type: ignore[method-assign]
    route.inference._proxy._client._transport = httpx.MockTransport(refuse_generate)

    with pytest.raises(InferenceGatewayError):
        route.inference.rotate("abc", "demo", _ROUTE)

    token, key = route.worker_key()
    assert token == old
    assert key["max_budget"] == pytest.approx(0.002416)
    assert key["blocked"] is True


def test_unaccounted_admissions_keep_settlement_pending_after_the_deadline(route: Route) -> None:
    route.inference.prepare("abc", "demo", Decimal("0.006"), _ROUTE)
    token, _ = route.worker_key()

    route.proxy.pending.add(token)
    with pytest.raises(InferenceGatewayError, match="still has unaccounted requests"):
        route.inference.settle("abc")
    assert route.sleeps == [5] * 5
    assert token in route.proxy.keys
    assert not route.inference.settled("abc")


def test_a_lost_provider_gets_a_rotated_key_at_the_next_launch(route: Route) -> None:
    route.inference.prepare("abc", "demo", Decimal("0.006"), _ROUTE)
    old, _ = route.worker_key()
    route.openshell.providers.clear()

    route.inference.prepare("abc", "demo", Decimal("0.006"), _ROUTE)

    new, _ = route.worker_key()
    assert new != old
    assert key_hash(route.openshell.providers["platform-route"]) == new


def test_a_failed_provider_creation_is_reported_and_completed_by_the_next_launch(
    route: Route,
) -> None:
    route.openshell.fail = "provider create"
    with pytest.raises(ProviderError, match="could not create the provider: error: the gateway"):
        route.inference.prepare("abc", "demo", Decimal("0.006"), _ROUTE)
    route.openshell.fail = None

    route.inference.prepare("abc", "demo", Decimal("0.006"), _ROUTE)

    token, _ = route.worker_key()
    assert key_hash(route.openshell.providers["platform-route"]) == token
    assert (
        len([key for key in route.proxy.keys.values() if key["metadata"]["purpose"] == "worker"])
        == 1
    )


def test_a_new_gateway_that_refuses_connections_at_first_gets_the_provider(
    route: Route,
) -> None:
    route.openshell.unreachable = 3

    route.inference.prepare("abc", "demo", Decimal("0.006"), _ROUTE)

    token, _ = route.worker_key()
    assert key_hash(route.openshell.providers["platform-route"]) == token
    assert route.sleeps == [0.5, 1.0, 2.0]


def test_a_gateway_that_never_accepts_connections_fails_within_the_time_bound(
    route: Route,
) -> None:
    # Each refused attempt takes five seconds.
    route.openshell.unreachable = 1000
    route.openshell.unreachable_seconds = 5.0
    for check in (
        lambda: route.providers.apply(_ROUTE.endpoint, _ROUTE.client, "sk-new", None),
        lambda: route.providers.reconcile(_ROUTE.endpoint, _ROUTE.client, None),
    ):
        route.sleeps.clear()
        route.openshell.timeouts.clear()
        before, start = route.openshell.unreachable, route.now
        with pytest.raises(ProviderError, match="could not reach the session's OpenShell gateway"):
            check()
        # The pauses grow up to eight seconds, and the attempts end within 60 seconds.
        assert route.sleeps == [0.5, 1.0, 2.0, 4.0, 8.0, 8.0]
        assert route.now - start == pytest.approx(58.5)
        assert before - route.openshell.unreachable == 7
        # No attempt may run beyond the bound; the first call registers the gateway.
        assert route.openshell.timeouts[1:] == [60, 54.5, 48.5, 41.5, 32.5, 19.5, 6.5]
    assert route.openshell.providers == {}


def test_an_unreachable_restarted_gateway_keeps_the_running_sessions_key(route: Route) -> None:
    route.inference.prepare("abc", "demo", Decimal("0.006"), _ROUTE)
    token, _ = route.worker_key()
    keys = set(route.proxy.keys)

    # The gateway restarts: it accepts connections after three attempts, and the provider
    # is still there.
    route.openshell.unreachable = 3
    route.inference.prepare("abc", "demo", Decimal("0.006"), _ROUTE)
    assert route.worker_key()[0] == token
    assert route.openshell.credentials == ["sk-generated-1"]

    # A gateway that stays unreachable fails the launch and rotates nothing.
    route.openshell.unreachable = 1000
    with pytest.raises(ProviderError, match="could not reach the session's OpenShell gateway"):
        route.inference.prepare("abc", "demo", Decimal("0.006"), _ROUTE)
    route.openshell.unreachable = 0
    assert route.worker_key()[0] == token
    assert token in route.proxy.keys
    assert route.openshell.credentials == ["sk-generated-1"]
    assert key_hash(route.openshell.providers["platform-route"]) == token
    # Only discovery keys were added.
    added = [route.proxy.keys[item] for item in set(route.proxy.keys) - keys]
    assert {key["metadata"]["purpose"] for key in added} <= {"discovery"}


def test_a_failed_provider_lookup_rotates_nothing(route: Route) -> None:
    route.inference.prepare("abc", "demo", Decimal("0.006"), _ROUTE)
    token, _ = route.worker_key()
    route.openshell.fail = "provider get"

    with pytest.raises(ProviderError, match="could not look up the provider"):
        route.inference.prepare("abc", "demo", Decimal("0.006"), _ROUTE)

    assert route.worker_key()[0] == token
    assert route.openshell.credentials == ["sk-generated-1"]


def test_a_tool_that_does_not_finish_is_a_provider_error(route: Route) -> None:
    def hang(
        arguments: Sequence[str], _: dict[str, str], timeout: float
    ) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired(list(arguments), timeout)

    route.providers._runner = hang
    with pytest.raises(ProviderError, match="did not finish within 60 seconds"):
        route.inference.prepare("abc", "demo", Decimal("0.006"), _ROUTE)


def test_a_settled_session_gets_no_new_key(route: Route) -> None:
    route.inference.prepare("abc", "demo", Decimal("0.006"), _ROUTE)
    route.inference.settle("abc")
    with pytest.raises(InferenceSetupError):
        route.inference.prepare("abc", "demo", Decimal("0.006"), _ROUTE)
    with pytest.raises(InferenceSetupError):
        route.inference.rotate("abc", "demo", _ROUTE)


def test_the_proxy_client_refuses_keys_without_models_and_hides_answers() -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"error": "sk-echoed-secret"})

    proxy = LiteLLM(
        httpx.Client(base_url="https://litellm.test", transport=httpx.MockTransport(handler)),
        lambda: _MASTER,
    )
    with pytest.raises(ValueError, match="names its models"):
        proxy.generate_key(
            alias="a", models=(), allowed_routes=WORKER_ROUTES, max_budget=Decimal(1), metadata={}
        )
    with pytest.raises(InferenceGatewayError) as caught:
        proxy.update_key("token", max_budget=Decimal(1))
    assert "sk-echoed" not in str(caught.value)


@pytest.mark.parametrize("spend", [float("inf"), float("nan"), -1.0, "0.1", True])
def test_the_proxy_client_refuses_amounts_that_are_not_spending(spend: object) -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=json.dumps({"info": {"spend": spend}}))

    proxy = LiteLLM(
        httpx.Client(base_url="https://litellm.test", transport=httpx.MockTransport(handler)),
        lambda: _MASTER,
    )
    with pytest.raises(InferenceGatewayError):
        proxy.key_info("token")


def test_lost_create_confirmation_does_not_adopt_the_provider_on_relaunch(route: Route) -> None:
    def lose_confirmation(
        arguments: Sequence[str], environment: dict[str, str], timeout: float
    ) -> subprocess.CompletedProcess[str]:
        result = route.openshell.run(arguments, environment, timeout)
        if arguments[1:3] == ["provider", "create"]:
            Path(arguments[arguments.index("--binding-file") + 1]).unlink()
        return result

    route.providers._runner = lose_confirmation
    with pytest.raises(ProviderError, match="did not confirm"):
        route.inference.prepare("abc", "demo", Decimal("0.006"), _ROUTE)
    route.inference = route.configured(_MODELS)
    with pytest.raises(ProviderError, match="recorded binding"):
        route.inference.prepare("abc", "demo", Decimal("0.006"), _ROUTE)
    assert len(route.openshell.credentials) == 1
    assert len(route.proxy.keys) == 1


def test_relaunch_refuses_a_provider_without_recorded_ownership(route: Route) -> None:
    route.inference.prepare("abc", "demo", Decimal("0.006"), _ROUTE)
    with sqlite3.connect(route.database) as connection:
        connection.execute("DELETE FROM session_provider")
    route.inference = route.configured(_MODELS)
    with pytest.raises(ProviderError, match="recorded binding"):
        route.inference.prepare("abc", "demo", Decimal("0.006"), _ROUTE)
    assert len(route.openshell.credentials) == 1


@pytest.mark.parametrize("change", ["identity", "version"])
def test_rotation_racing_with_a_provider_change_cannot_replace_its_key(
    route: Route, change: str
) -> None:
    route.inference.prepare("abc", "demo", Decimal("0.006"), _ROUTE)
    old, _ = route.worker_key()

    def race(
        arguments: Sequence[str], environment: dict[str, str], timeout: float
    ) -> subprocess.CompletedProcess[str]:
        if arguments[1:3] == ["provider", "update"]:
            if change == "identity":
                route.openshell.provider_id = "replacement"
            else:
                route.openshell.version += 1
        return route.openshell.run(arguments, environment, timeout)

    route.providers._runner = race
    with pytest.raises(ProviderError, match="precondition failed"):
        route.inference.rotate("abc", "demo", _ROUTE)
    assert route.proxy.keys[old]["blocked"] is True
    assert key_hash(route.openshell.providers["platform-route"]) == old
    assert len(route.openshell.credentials) == 1


# The synthetic model.


@pytest.fixture
def synthetic(tmp_path: Path) -> TestClient:
    key = tmp_path / "api-key"
    key.write_text("synthetic-key\n")
    settings = synthetic_model.Settings(
        models=("synthetic-coder",),
        api_key_file=key,
        tls=TlsSettings(certificate_file=Path("/unused/tls.crt"), key_file=Path("/unused/tls.key")),
    )
    return TestClient(synthetic_model.create_app(settings), raise_server_exceptions=False)


_KEY = {"Authorization": "Bearer synthetic-key"}
_TOOLS = [{"type": "function", "function": {"name": name}} for name in ("terminal", "finish")]


def _complete(client: TestClient, messages: list[dict[str, Any]], **body: Any) -> Any:  # noqa: ANN401
    response = client.post(
        "/v1/chat/completions",
        json={"model": "synthetic-coder", "messages": messages, "tools": _TOOLS, **body},
        headers=_KEY,
    )
    assert response.status_code == 200, response.text
    return response.json()


def test_the_synthetic_model_calls_the_terminal_and_then_finishes(synthetic: TestClient) -> None:
    user = {"role": "user", "content": "Record the value."}
    first = _complete(synthetic, [user])
    (call,) = first["choices"][0]["message"]["tool_calls"]
    assert (call["function"]["name"], json.loads(call["function"]["arguments"])) == (
        "terminal",
        {"command": synthetic_model.COMMAND},
    )
    assert first["usage"] == synthetic_model.USAGE
    assistant = {"role": "assistant", "content": "", "tool_calls": [call]}
    result = {"role": "tool", "tool_call_id": call["id"], "content": "done"}
    second = _complete(synthetic, [user, assistant, result])
    assert second["choices"][0]["message"]["tool_calls"][0]["function"]["name"] == "finish"
    # A new user message starts again.
    third = _complete(synthetic, [user, assistant, result, {"role": "user", "content": "Again."}])
    (again,) = third["choices"][0]["message"]["tool_calls"]
    assert again["function"]["name"] == "terminal"
    assert again["id"] != call["id"]
    plain = synthetic.post(
        "/v1/chat/completions",
        json={"model": "synthetic-coder", "messages": [user]},
        headers=_KEY,
    ).json()
    assert plain["choices"][0]["message"]["content"] == synthetic_model.TEXT


def test_a_script_makes_the_synthetic_model_call_offered_tools_in_order(
    synthetic: TestClient,
) -> None:
    steps = [
        ["list_datasets", {}],
        ["finish", {"message": "Waiting."}],
        ["terminal", {"command": "ls"}],
    ]
    user = {
        "role": "user",
        "content": [{"type": "text", "text": f"Run. {synthetic_model.SCRIPT} {json.dumps(steps)}"}],
    }
    # The gateway writes a server identifier's hyphens as underscores.
    tools = [
        *_TOOLS,
        {"type": "function", "function": {"name": "heartwood_data__list_datasets_0a1b2c3d"}},
    ]
    messages: list[dict[str, Any]] = [user]
    called = []
    for _ in steps:
        answer = _complete(synthetic, messages, tools=tools)
        (call,) = answer["choices"][0]["message"]["tool_calls"]
        called.append((call["function"]["name"], json.loads(call["function"]["arguments"])))
        messages += [
            {"role": "assistant", "content": "", "tool_calls": [call]},
            {"role": "tool", "tool_call_id": call["id"], "content": "done"},
            # A later user message, such as a released result, continues the script.
            {"role": "user", "content": "Result."},
        ]
    assert called == [
        ("heartwood_data__list_datasets_0a1b2c3d", {}),
        ("finish", {"message": "Waiting."}),
        ("terminal", {"command": "ls"}),
    ]
    # A used-up script, and a tool that is not offered, are answered with the text.
    ended = _complete(synthetic, messages, tools=tools)
    assert ended["choices"][0]["message"]["content"] == synthetic_model.TEXT
    # Each call of the conversation has its own identifier.
    assert len({message["tool_calls"][0]["id"] for message in messages[1::3]}) == len(steps)
    # A later message with a script starts that script.
    again = {"role": "user", "content": f'{synthetic_model.SCRIPT} [["terminal", {{}}]]'}
    restarted = _complete(synthetic, [*messages, again], tools=tools)
    assert restarted["choices"][0]["message"]["tool_calls"][0]["function"]["name"] == "terminal"
    unoffered = _complete(synthetic, [user])
    assert unoffered["choices"][0]["message"]["content"] == synthetic_model.TEXT
    # Two MCP tools of the same name leave the step without a tool.
    twice = [*tools, {"type": "function", "function": {"name": "other__list_datasets_0a1b2c3e"}}]
    ambiguous = _complete(synthetic, [user], tools=twice)
    assert ambiguous["choices"][0]["message"]["content"] == synthetic_model.TEXT


def test_the_synthetic_model_streams_and_interrupts_on_request(synthetic: TestClient) -> None:
    user = {"role": "user", "content": "Record the value."}
    streamed = synthetic.post(
        "/v1/chat/completions",
        json={"model": "synthetic-coder", "messages": [user], "tools": _TOOLS, "stream": True},
        headers=_KEY,
    )
    events = [line for line in streamed.text.splitlines() if line.startswith("data: ")]
    assert events[-1] == "data: [DONE]"
    assert json.loads(events[1][6:])["usage"] == synthetic_model.USAGE
    interrupted = {"role": "user", "content": f"Please stop: {synthetic_model.INTERRUPT}"}

    def answer(stream: bool) -> str:
        response = synthetic.post(
            "/v1/chat/completions",
            json={"model": "synthetic-coder", "messages": [interrupted], "stream": stream},
            headers=_KEY,
        )
        return response.text

    # The answer ends after its first part, without the end of the stream or a document.
    cut = answer(stream=True)
    assert cut.startswith("data: ")
    assert "[DONE]" not in cut
    assert "usage" not in cut
    with pytest.raises(json.JSONDecodeError):
        json.loads(answer(stream=False))


def test_the_synthetic_model_accepts_only_its_key_and_models(synthetic: TestClient) -> None:
    assert synthetic.get("/v1/models").status_code == 401
    assert synthetic.get("/v1/models", headers={"Authorization": "Bearer other"}).status_code == 401
    listed = synthetic.get("/v1/models", headers=_KEY).json()
    assert [item["id"] for item in listed["data"]] == ["synthetic-coder"]
    unknown = synthetic.post(
        "/v1/chat/completions", json={"model": "other", "messages": []}, headers=_KEY
    )
    assert unknown.status_code == 404
    assert hashlib.sha256(b"synthetic-key").hexdigest() not in json.dumps(listed)


@pytest.mark.parametrize(
    ("reply", "expected"),
    [
        ({"drained": False}, None),
        (
            {"drained": True, "spend": 0.00225, "estimated": 0.001},
            Spend(Decimal("0.00225"), Decimal("0.001")),
        ),
        ({"drained": True, "spend": 0.00225}, InferenceGatewayError),
        ({"drained": True, "spend": 0.00225, "estimated": -1}, InferenceGatewayError),
        ({"drained": True, "spend": 0.001, "estimated": 0.002}, InferenceGatewayError),
        (
            {"drained": True, "spend": 0.30000000000000004, "estimated": 0.30000000000000010},
            Spend(Decimal("0.30000000000000004"), Decimal("0.3000000000000001")),
        ),
    ],
)
def test_a_drain_reply_names_its_estimated_part(
    reply: dict[str, object], expected: Spend | type[Exception] | None
) -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=reply)

    client = httpx.Client(base_url="https://litellm.test", transport=httpx.MockTransport(handler))
    proxy = LiteLLM(client, lambda: _MASTER)
    if isinstance(expected, type):
        with pytest.raises(expected):
            proxy.drain_key("a" * 64)
    else:
        assert proxy.drain_key("a" * 64) == expected


@pytest.mark.parametrize(
    ("answer", "unknown"),
    [
        (httpx.Response(404, json={"detail": "The worker key does not exist"}), True),
        # A proxy without the route answers 404 as well, and names no key.
        (httpx.Response(404, json={"detail": "Not Found"}), False),
        (httpx.Response(404, text="not found"), False),
        (httpx.Response(404, json=["The worker key does not exist"]), False),
    ],
)
def test_only_the_drain_routes_own_answer_reports_an_unknown_key(
    answer: httpx.Response, unknown: bool
) -> None:
    client = httpx.Client(
        base_url="https://litellm.test", transport=httpx.MockTransport(lambda _: answer)
    )
    proxy = LiteLLM(client, lambda: _MASTER)
    with pytest.raises(InferenceGatewayError) as raised:
        proxy.drain_key("a" * 64)
    assert isinstance(raised.value, UnknownKeyError) == unknown


def test_the_unknown_key_detail_is_the_one_that_the_drain_route_answers() -> None:
    # The proxy image installs the route; its answer for a missing key is the contract.
    source = Path(__file__).resolve().parents[2] / "images" / "litellm" / "proxy_routes.py"
    answer = f'raise HTTPException(404, "{UNKNOWN_KEY_DETAIL}")'
    assert answer in source.read_text(encoding="utf-8")
