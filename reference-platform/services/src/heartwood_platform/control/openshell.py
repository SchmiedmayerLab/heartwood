# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""The model route provider in the OpenShell gateway of a session.

The control service registers the session's OpenShell gateway with the session's client
certificate in a temporary directory, runs the pinned OpenShell command-line tool, and
removes the directory. The provider holds the session's virtual key; a sandbox that
attaches it sees a placeholder, which the supervisor replaces with the key only in
requests to the endpoint of the provider profile. The key reaches the tool through its
environment, never through its arguments.
"""

from __future__ import annotations

import json
import os
import subprocess
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

_GATEWAY = "session"
_TIMEOUT_SECONDS = 60
# Right after a new session's OpenShell gateway is ready, and while a restarted one starts,
# the tool can fail to connect to it for a few seconds, likely until its Service and
# network policy are in effect. A request that cannot connect is repeated with growing
# pauses until this many seconds have passed since the first attempt.
_CONNECT_SECONDS = 60.0
_CONNECT_FIRST_PAUSE_SECONDS = 0.5
_CONNECT_LONGEST_PAUSE_SECONDS = 8.0


class ProviderError(Exception):
    """The OpenShell gateway did not complete a provider operation."""


@dataclass(frozen=True)
class ProviderBinding:
    """Identity and credential revision returned by a provider mutation."""

    id: str
    version: int


@dataclass(frozen=True)
class ProviderRoute:
    """The provider that a session's workers attach for the model route."""

    # The provider's name, which the worker manifest names, and its profile identifier.
    name: str
    workspace: str
    # The environment variable through which a worker sees the placeholder of the key.
    placeholder_env: str
    host: str
    port: int
    path: str
    # Programs in the worker that may send the key.
    binaries: tuple[str, ...]

    def profile(self) -> dict[str, Any]:
        """Return the provider profile: one credential, valid only at the route's endpoint."""
        return {
            "id": self.name,
            "display_name": "Platform model route",
            "description": "",
            "category": "inference",
            "inference_capable": True,
            "credentials": [
                {
                    "name": "api_key",
                    "description": "",
                    "query_param": "",
                    "env_vars": [self.placeholder_env],
                    "required": True,
                    "auth_style": "bearer",
                    "header_name": "authorization",
                }
            ],
            "endpoints": [
                {
                    "host": self.host,
                    "port": self.port,
                    "path": self.path,
                    "protocol": "rest",
                    "enforcement": "enforce",
                    "rules": [{"allow": {"method": "POST", "path": self.path}}],
                }
            ],
            "binaries": list(self.binaries),
        }


# The arguments, the environment and the seconds that the tool may run.
Runner = Callable[[Sequence[str], dict[str, str], float], subprocess.CompletedProcess[str]]


def _run(
    arguments: Sequence[str], environment: dict[str, str], timeout: float
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        list(arguments),
        env=environment,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


class OpenShellProviders:
    """Creates and updates the model route provider in session OpenShell gateways."""

    def __init__(
        self,
        cli: Path,
        route: ProviderRoute,
        scratch: Path,
        run: Runner = _run,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], float] = time.time,
    ) -> None:
        """Run ``cli`` with registrations in temporary directories under ``scratch``."""
        self._cli = cli
        self._route = route
        self._scratch = scratch
        self._runner = run
        self._sleep = sleep
        self._clock = clock
        self._wall_clock = wall_clock

    @property
    def mutation_scope(self) -> str:
        """Return the configured workspace, provider name and credential field."""
        route = self._route
        return json.dumps((route.workspace, route.name, route.placeholder_env))

    def _call(
        self, arguments: Sequence[str], environment: dict[str, str], timeout: float
    ) -> subprocess.CompletedProcess[str]:
        try:
            return self._runner(arguments, environment, timeout)
        except subprocess.TimeoutExpired:
            raise ProviderError(
                f"the OpenShell tool did not finish within {timeout:.0f} seconds"
            ) from None

    def _session(
        self, directory: Path, endpoint: str, client: dict[str, str]
    ) -> Callable[..., subprocess.CompletedProcess[str]]:
        mtls = directory / "openshell" / "gateways" / _GATEWAY / "mtls"
        mtls.mkdir(parents=True, mode=0o700)
        for name in ("ca.crt", "tls.crt", "tls.key"):
            path = mtls / name
            path.write_text(client[name], encoding="utf-8")
            path.chmod(0o600)
        base = {"PATH": os.defpath, "HOME": str(directory), "XDG_CONFIG_HOME": str(directory)}

        def run(
            *arguments: str,
            workspace: bool = True,
            timeout: float = _TIMEOUT_SECONDS,
            **environment: str,
        ) -> subprocess.CompletedProcess[str]:
            scope = ["--gateway", _GATEWAY]
            if workspace:
                scope += ["--workspace", self._route.workspace]
            return self._call(
                [str(self._cli), *arguments, *scope], {**base, **environment}, timeout
            )

        added = self._call(
            [str(self._cli), "gateway", "add", endpoint, "--name", _GATEWAY, "--local"],
            base,
            _TIMEOUT_SECONDS,
        )
        _require(added, "register the session's OpenShell gateway")
        return run

    def prepare_mutation(
        self, endpoint: str, client: dict[str, str], expected: ProviderBinding | None
    ) -> str:
        """Verify the profile and return the binding to persist before submitting a mutation."""
        with TemporaryDirectory(dir=self._scratch, prefix="openshell-") as name:
            directory = Path(name)
            run = self._session(directory, endpoint, client)
            return self._prepare_mutation(run, directory, expected)

    def _prepare_mutation(
        self,
        run: Callable[..., subprocess.CompletedProcess[str]],
        directory: Path,
        expected: ProviderBinding | None,
    ) -> str:
        route = self._route
        found = self._connected(run, "workspace", "get", route.workspace, workspace=False)
        if _unreachable(found):
            _require(found, "reach the session's OpenShell gateway")
        if _missing(found, "workspace"):
            _require(
                run("workspace", "create", "--name", route.workspace, workspace=False),
                "create the workspace",
            )
        else:
            _require(found, "look up the workspace")
        profile_binding = self._reconcile_binding(run, directory, expected, provision=True)
        if profile_binding is None:
            raise ProviderError("the gateway did not confirm the workspace profile binding")
        return profile_binding

    def apply(
        self,
        endpoint: str,
        client: dict[str, str],
        key: str,
        expected: ProviderBinding | None,
        *,
        request_id: str | None = None,
        profile_binding: str | None = None,
    ) -> ProviderBinding:
        """Apply the provider CAS, reusing the original arguments on a durable replay."""
        if request_id is not None and (not request_id or not profile_binding):
            raise ProviderError(
                "a replayable provider mutation requires its original profile binding"
            )
        with TemporaryDirectory(dir=self._scratch, prefix="openshell-") as name:
            directory = Path(name)
            run = self._session(directory, endpoint, client)
            route = self._route
            if profile_binding is None:
                profile_binding = self._prepare_mutation(run, directory, expected)
            receipt = directory / "provider.json"
            if expected is None:
                mutation = ["create", "--name", route.name, "--type", route.name]
            else:
                mutation = [
                    "update",
                    route.name,
                    "--expected-id",
                    expected.id,
                    "--expected-resource-version",
                    str(expected.version),
                ]
            if request_id is not None:
                mutation += ["--request-id", request_id]
            result = run(
                "provider",
                *mutation,
                "--binding-file",
                str(receipt),
                "--expected-profile-binding",
                profile_binding,
                "--credential",
                route.placeholder_env,
                **{route.placeholder_env: key},
            )
            _require(result, f"{mutation[0]} the provider")
            try:
                document = json.loads(receipt.read_bytes())
            except (ValueError, OSError):
                raise ProviderError("the gateway did not confirm the provider mutation") from None
            observed = self._identity(document)
            revision = 1 if expected is None else expected.version + 1
            if observed.version != revision or (
                expected is not None and observed.id != expected.id
            ):
                raise ProviderError("the gateway returned a different provider revision")
            return observed

    def _connected(
        self,
        run: Callable[..., subprocess.CompletedProcess[str]],
        *arguments: str,
        workspace: bool = True,
    ) -> subprocess.CompletedProcess[str]:
        """Run the tool, again with growing pauses while it cannot connect to the gateway.

        No pause and no attempt extends beyond ``_CONNECT_SECONDS`` after the first
        attempt, except by the one second that an attempt may always take. The last
        result is returned.
        """
        deadline = self._clock() + _CONNECT_SECONDS
        pause = _CONNECT_FIRST_PAUSE_SECONDS
        while True:
            timeout = max(min(_TIMEOUT_SECONDS, deadline - self._clock()), 1.0)
            result = run(*arguments, workspace=workspace, timeout=timeout)
            if not _unreachable(result) or deadline - self._clock() <= pause:
                return result
            self._sleep(pause)
            pause = min(pause * 2, _CONNECT_LONGEST_PAUSE_SECONDS)

    def _binding(
        self, run: Callable[..., subprocess.CompletedProcess[str]]
    ) -> ProviderBinding | None:
        route = self._route
        found = self._connected(run, "provider", "get", route.name)
        if _unreachable(found):
            raise _error(found, "reach the session's OpenShell gateway")
        if _missing(found, "provider") or _missing(found, f"workspace '{route.workspace}'"):
            return None
        _require(found, "look up the provider")

        # The named get reports absence. The paginated list has structured identity and type.
        page: list[str] = []
        seen: set[str] = set()
        while True:
            result = run("provider", "list", "--output", "json", *page)
            document = _json_output(result, "list providers")
            if not isinstance(document, dict):
                raise ProviderError("the gateway returned an invalid provider list")
            providers = document.get("providers")
            if not isinstance(providers, list):
                raise ProviderError("the gateway returned an invalid provider list")
            for provider in providers:
                if not isinstance(provider, dict) or provider.get("name") != route.name:
                    continue
                return self._identity(provider)
            token = document.get("next_page_token")
            if not isinstance(token, str) or not token or token in seen:
                raise ProviderError("the named provider could not be verified")
            seen.add(token)
            page = ["--page-token", token]

    def _identity(self, provider: object) -> ProviderBinding:
        route = self._route
        if not isinstance(provider, dict) or provider.get("name") != route.name:
            raise ProviderError("the gateway returned a different provider")
        if (
            provider.get("workspace") != route.workspace
            or provider.get("profile_workspace") != route.workspace
            or provider.get("type") != route.name
            or provider.get("credential_keys") != [route.placeholder_env]
        ):
            raise ProviderError("the provider is not bound to the session's route profile")
        if provider.get("config_keys", []) != []:
            raise ProviderError("the session provider has unexpected configuration")
        expirations = provider.get("credential_expires_at_ms", {})
        if not isinstance(expirations, dict) or expirations.keys() - {route.placeholder_env}:
            raise ProviderError("the provider has invalid credential expiration metadata")
        if route.placeholder_env in expirations:
            expires_at_ms = expirations[route.placeholder_env]
            if type(expires_at_ms) is not int:
                raise ProviderError("the provider has invalid credential expiration metadata")
            if expires_at_ms <= self._wall_clock() * 1000:
                raise ProviderError("the session provider's worker credential has expired")
        identifier = provider.get("id")
        version = provider.get("resource_version")
        if (
            not isinstance(identifier, str)
            or not identifier
            or type(version) is not int
            or version <= 0
        ):
            raise ProviderError("the provider has no identity")
        return ProviderBinding(identifier, version)

    def _reconcile_profile(
        self,
        run: Callable[..., subprocess.CompletedProcess[str]],
        directory: Path,
        binding: ProviderBinding | None,
    ) -> str:
        route = self._route
        desired = route.profile()

        def export() -> subprocess.CompletedProcess[str]:
            return run(
                "profile", "export", route.name, "--output", "json", "--include-workspace-binding"
            )

        def read(result: subprocess.CompletedProcess[str]) -> tuple[int, str, dict[str, Any]]:
            profile = _json_output(result, "export the provider profile")
            if not isinstance(profile, dict):
                raise ProviderError("the gateway returned an invalid provider profile")
            workspace_binding = profile.pop("workspace_binding", None)
            # Compare the catalog and export before updating this scoped profile.
            catalog = _json_output(run("profile", "list", "--output", "json"), "list profiles")
            if not isinstance(catalog, list) or not all(isinstance(item, dict) for item in catalog):
                raise ProviderError("the gateway returned an invalid profile catalog")
            if [item for item in catalog if item.get("id") == route.name] != [profile]:
                raise ProviderError("the session profile is ambiguous or changed during export")
            version = profile.pop("resource_version", None)
            if (
                profile.get("id") != route.name
                or profile.pop("source", None) != "user"
                or profile.pop("scope", None) != "workspace"
                or type(version) is not int
                or version <= 0
                or not isinstance(workspace_binding, str)
                or not workspace_binding
            ):
                raise ProviderError("the gateway did not export a versioned session profile")
            return version, workspace_binding, profile

        result = export()
        path = directory / "profile.json"
        if binding is None and _missing(result, "provider profile"):
            path.write_text(json.dumps(desired), encoding="utf-8")
            _require(run("profile", "import", "--file", str(path)), "import the provider profile")
        else:
            version, workspace_binding, profile = read(result)
            if profile == desired:
                return workspace_binding
            path.write_text(json.dumps({**desired, "resource_version": version}), encoding="utf-8")
            _require(
                run(
                    "profile",
                    "update",
                    route.name,
                    "--file",
                    str(path),
                    "--expected-profile-binding",
                    workspace_binding,
                ),
                "update the provider profile",
            )
        _, workspace_binding, verified = read(export())
        if verified != desired:
            raise ProviderError("the updated provider profile differs from the session route")
        return workspace_binding

    def _reconcile_binding(
        self,
        run: Callable[..., subprocess.CompletedProcess[str]],
        directory: Path,
        expected: ProviderBinding | None,
        *,
        provision: bool,
    ) -> str | None:
        binding = self._binding(run)
        if binding is None and not provision:
            return None
        if binding != expected:
            raise ProviderError("the provider differs from the session's recorded binding")
        profile_binding = self._reconcile_profile(run, directory, binding)
        if self._binding(run) != binding:
            raise ProviderError("the session provider changed during profile reconciliation")
        return profile_binding

    def reconcile(
        self, endpoint: str, client: dict[str, str], expected: ProviderBinding | None
    ) -> bool:
        """Repair the bound profile, returning false only when the provider is absent."""
        with TemporaryDirectory(dir=self._scratch, prefix="openshell-") as name:
            directory = Path(name)
            run = self._session(directory, endpoint, client)
            return self._reconcile_binding(run, directory, expected, provision=False) is not None


def _missing(result: subprocess.CompletedProcess[str], entity: str) -> bool:
    diagnostic = " ".join(result.stderr.replace("│", " ").split())
    expected = "code: 'Some requested entity was not found', message: " + json.dumps(
        f"{entity} not found"
    )
    return result.returncode != 0 and expected in diagnostic


def _json_output(result: subprocess.CompletedProcess[str], action: str) -> object:
    _require(result, action)
    try:
        return json.loads(result.stdout)
    except ValueError:
        raise ProviderError(f"could not {action}: invalid JSON") from None


def _unreachable(result: subprocess.CompletedProcess[str]) -> bool:
    """Whether the tool could not connect to the gateway at all."""
    return result.returncode != 0 and "connect error" in result.stderr


def _error(result: subprocess.CompletedProcess[str], action: str) -> ProviderError:
    # The tool reports errors without credentials; its last line names the cause.
    lines = result.stderr.strip().splitlines()
    cause = lines[-1][:300] if lines else f"exit status {result.returncode}"
    return ProviderError(f"could not {action}: {cause}")


def _require(result: subprocess.CompletedProcess[str], action: str) -> None:
    if result.returncode != 0:
        raise _error(result, action)
