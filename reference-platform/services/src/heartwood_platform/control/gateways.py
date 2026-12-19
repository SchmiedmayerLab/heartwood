# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""The hosted gateway of a session: its pod, volume claim, Service, route and backend TLS.

Each object carries a name derived from the session alone, so a launch that is
interrupted at any step and repeated finds the objects it created and adds only the
missing ones: one pod, one claim, one Service, one route and one backend TLS policy. The
policy makes the Gateway data plane verify the gateway's serving certificate against
the platform CA under the gateway's own name. A stop deletes the route, the policy, the
Service and the pod and keeps the claim, so the next launch continues on the same
volume. The pod mounts the session's gateway Secret, which the launch writes before it
creates the pod.
"""

from __future__ import annotations

import string
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from urllib.parse import urlsplit

from heartwood_platform.common.kubernetes import Kubernetes
from heartwood_platform.control.gateway_certificates import gateway_host
from heartwood_platform.control.sessions import SessionError, gateway_account

SESSION_LABEL = "heartwood.platform/session"
ROLE_LABEL = "heartwood.platform/role"
ROLE = "hosted-gateway"
WEB_PORT = 8888
ACTIVITY_PORT = 8444
CONFIGURE = "/usr/local/libexec/heartwood-hosted-configure"
_DEPLOYMENT = "/etc/heartwood/deployment"
_ROUTES = "gateway.networking.k8s.io"
_USER = 10001
# A stopping gateway revokes its session's worker before it ends. With the Kubernetes
# driver, the calls of a revocation take at most about 405 seconds: 15 to connect, 90 to
# delete the sandbox, 90 to observe its absence, 90 for the absence of its pods and 60 each
# for the removal of its staging pod and its claims. The pod has this long before it is
# killed.
STOP_GRACE_SECONDS = 420
# The callback path of a gateway served at the root of its origin.
CALLBACK_PATH = "/oauth_callback"
# The mounts of the gateway container and its init container: the init container copies
# the Secret's files into the memory volume and creates the research and state
# directories on the claim, which the gateway mounts by subdirectory.
_MOUNTS = (
    ("work", f"{_DEPLOYMENT}", "deployment", True),
    ("work", "/etc/heartwood/native", "native", False),
    ("home", "/research", "research", False),
    ("home", "/var/lib/heartwood", "state", False),
    ("tmp", "/tmp", "", False),
)
_INIT_MOUNTS = (
    ("source", "/etc/heartwood/source", "", True),
    ("work", "/etc/heartwood/work", "", False),
    ("home", "/var/lib/heartwood-home", "", False),
)


@dataclass(frozen=True)
class ParentGateway:
    """The installation's Gateway, to which every session route attaches."""

    name: str
    namespace: str
    section: str | None = None


@dataclass(frozen=True)
class GatewayPodSettings:
    """What the control service needs to run the hosted gateways of sessions."""

    namespace: str
    # The headless Service of the gateway pods, under which each pod's name and its
    # serving certificate's names are.
    service: str
    image: str
    # The browser-visible origin of a session, containing ``{session}`` in its host.
    origin_template: str
    parent: ParentGateway
    trusted_proxy_sources: tuple[str, ...]
    resources: dict[str, dict[str, str]]
    init_resources: dict[str, dict[str, str]]
    storage_capacity: str
    storage_class: str | None = None
    # How long a launch waits for the previous pod of a session to disappear, longer than
    # the pod's grace period.
    removal_timeout_seconds: float = 480.0
    # The ConfigMap with the platform CA certificate as ca.crt in the namespace, against
    # which the Gateway data plane verifies each gateway.
    ca_config_map: str = "platform-ca"
    container_security_context: dict[str, Any] = field(
        default_factory=lambda: {
            "capabilities": {"drop": ["ALL"]},
            "allowPrivilegeEscalation": False,
            "readOnlyRootFilesystem": True,
            "runAsNonRoot": True,
            "runAsUser": _USER,
            "runAsGroup": _USER,
            "seccompProfile": {"type": "RuntimeDefault"},
        }
    )


_FINISHED = frozenset({"Succeeded", "Failed"})


@dataclass(frozen=True)
class RunningGateway:
    """A gateway pod of a session, when the cluster created it, and whether it finished."""

    session: str
    uid: str
    created_at: datetime
    # The pod failed or exited and serves nothing until the next launch replaces it.
    finished: bool = False
    terminating: bool = False
    # The gateway container started at some time, so work can have run in it.
    started: bool = True


def _started(pod: dict[str, Any]) -> bool:
    """Return whether a pod's gateway container runs or ran at some time."""
    for status in pod.get("status", {}).get("containerStatuses", []):
        if status.get("name") != "gateway":
            continue
        state = status.get("state", {})
        return bool(
            "running" in state
            or "terminated" in state
            or status.get("lastState")
            or status.get("restartCount")
        )
    return False


def claim_name(session: str) -> str:
    """Return the name of the volume claim of a session's gateway."""
    return f"hw-home-{session}"


def _mounts(items: tuple[tuple[str, str, str, bool], ...]) -> list[dict[str, Any]]:
    return [
        {
            "name": name,
            "mountPath": path,
            **({"subPath": sub_path} if sub_path else {}),
            **({"readOnly": True} if read_only else {}),
        }
        for name, path, sub_path, read_only in items
    ]


@dataclass(frozen=True)
class ReviewedGateway:
    """The pod observed at confirmation, or its observed absence."""

    uid: str | None
    terminating: bool = False

    @classmethod
    def from_pod(cls, pod: dict[str, Any] | None) -> ReviewedGateway:
        """Keep a terminating pod distinct from both an active pod and an absent one."""
        if pod is None:
            return cls(None)
        metadata = pod["metadata"]
        return cls(metadata["uid"], metadata.get("deletionTimestamp") is not None)


ABSENT_GATEWAY = ReviewedGateway(None)


class GatewayReplacedError(Exception):
    """The gateway identified by a review has disappeared or been replaced."""


class GatewayPods:
    """Creates, restores and deletes the pod, claim, Service and route of each session."""

    def __init__(
        self,
        kubernetes: Kubernetes,
        settings: GatewayPodSettings,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """Manage the gateways with the service's own Kubernetes rights."""
        self._kubernetes = kubernetes
        self._settings = settings
        self._sleep = sleep
        self._clock = clock
        replacements = [
            (name, spec, conversion)
            for _, name, spec, conversion in string.Formatter().parse(settings.origin_template)
            if name is not None
        ]
        if any(replacement != ("session", "", None) for replacement in replacements):
            raise ValueError("the origin template has a field other than session")
        if "{session}" not in (urlsplit(settings.origin_template).hostname or ""):
            raise ValueError("the origin template names the session in its host")

    def origin(self, session: str) -> str:
        """Return the browser-visible origin of a session's gateway."""
        return self._settings.origin_template.format(session=session)

    def redirect_uri(self, session: str) -> str:
        """Return the sign-in callback of a session's gateway."""
        return self.origin(session) + CALLBACK_PATH

    def pod_host(self, session: str) -> str:
        """Return the name of a gateway pod that its serving certificate carries."""
        settings = self._settings
        return f"{gateway_host(session)}.{settings.service}.{settings.namespace}.svc"

    def _labels(self, session: str) -> dict[str, str]:
        return {SESSION_LABEL: session, ROLE_LABEL: ROLE}

    def _metadata(self, session: str, name: str) -> dict[str, Any]:
        return {
            "name": name,
            "namespace": self._settings.namespace,
            "labels": self._labels(session),
        }

    def claim(self, session: str) -> dict[str, Any]:
        """Return the volume claim of a session's gateway."""
        settings = self._settings
        return {
            "apiVersion": "v1",
            "kind": "PersistentVolumeClaim",
            "metadata": self._metadata(session, claim_name(session)),
            "spec": {
                "accessModes": ["ReadWriteOnce"],
                "resources": {"requests": {"storage": settings.storage_capacity}},
                **(
                    {"storageClassName": settings.storage_class}
                    if settings.storage_class is not None
                    else {}
                ),
            },
        }

    def pod(self, session: str) -> dict[str, Any]:
        """Return the pod of a session's gateway."""
        settings = self._settings
        account = gateway_account(session)
        arguments = [
            "heartwood",
            "gateway",
            "serve",
            "--deployment",
            f"{_DEPLOYMENT}/deployment.toml",
            "--ingress-mode",
            "identity-proxy",
            "--host",
            "0.0.0.0",
            "--port",
            str(WEB_PORT),
            "--tls-certificate",
            f"{_DEPLOYMENT}/gateway-tls.crt",
            "--tls-key",
            f"{_DEPLOYMENT}/gateway-tls.key",
            "--public-origin",
            self.origin(session),
            "--base-path",
            "/",
        ]
        for source in settings.trusted_proxy_sources:
            arguments += ["--trusted-proxy-source", source]
        return {
            "apiVersion": "v1",
            "kind": "Pod",
            "metadata": self._metadata(session, account),
            "spec": {
                "serviceAccountName": account,
                # The gateway creates the session's workers with its ServiceAccount token.
                "automountServiceAccountToken": True,
                "enableServiceLinks": False,
                # The name under the gateways' Service that the serving certificate carries.
                "hostname": account,
                "subdomain": settings.service,
                "restartPolicy": "Always",
                "terminationGracePeriodSeconds": STOP_GRACE_SECONDS,
                "securityContext": {
                    "runAsNonRoot": True,
                    "runAsUser": _USER,
                    "runAsGroup": _USER,
                    "fsGroup": _USER,
                    "fsGroupChangePolicy": "OnRootMismatch",
                    "seccompProfile": {"type": "RuntimeDefault"},
                },
                "initContainers": [
                    {
                        "name": "configuration",
                        "image": settings.image,
                        "command": [CONFIGURE],
                        "securityContext": settings.container_security_context,
                        "volumeMounts": _mounts(_INIT_MOUNTS),
                        "resources": settings.init_resources,
                    }
                ],
                "containers": [
                    {
                        "name": "gateway",
                        "image": settings.image,
                        "args": arguments,
                        "workingDir": "/research",
                        "env": [{"name": "HOME", "value": "/tmp"}],
                        "ports": [
                            {"name": "https", "containerPort": WEB_PORT, "protocol": "TCP"},
                            {"name": "activity", "containerPort": ACTIVITY_PORT, "protocol": "TCP"},
                        ],
                        "readinessProbe": {"tcpSocket": {"port": WEB_PORT}, "periodSeconds": 5},
                        "securityContext": settings.container_security_context,
                        "volumeMounts": _mounts(_MOUNTS),
                        "resources": settings.resources,
                    }
                ],
                "volumes": [
                    {"name": "source", "secret": {"secretName": account, "defaultMode": 0o400}},
                    {"name": "work", "emptyDir": {"medium": "Memory", "sizeLimit": "16Mi"}},
                    {"name": "home", "persistentVolumeClaim": {"claimName": claim_name(session)}},
                    {"name": "tmp", "emptyDir": {"sizeLimit": "1Gi"}},
                ],
            },
        }

    def service(self, session: str) -> dict[str, Any]:
        """Return the Service that selects a session's gateway pod for its route."""
        return {
            "apiVersion": "v1",
            "kind": "Service",
            "metadata": self._metadata(session, gateway_account(session)),
            "spec": {
                "type": "ClusterIP",
                "selector": self._labels(session),
                "ports": [
                    {
                        "name": "https",
                        "port": WEB_PORT,
                        "targetPort": WEB_PORT,
                        "protocol": "TCP",
                    }
                ],
            },
        }

    def route(self, session: str) -> dict[str, Any]:
        """Return the route from the session's host to its Service."""
        settings = self._settings
        parent = settings.parent
        host = urlsplit(self.origin(session)).hostname
        return {
            "apiVersion": f"{_ROUTES}/v1",
            "kind": "HTTPRoute",
            "metadata": self._metadata(session, gateway_account(session)),
            "spec": {
                "parentRefs": [
                    {
                        "group": _ROUTES,
                        "kind": "Gateway",
                        "name": parent.name,
                        "namespace": parent.namespace,
                        **({"sectionName": parent.section} if parent.section else {}),
                    }
                ],
                "hostnames": [host],
                "rules": [
                    {
                        "matches": [{"path": {"type": "PathPrefix", "value": "/"}}],
                        "backendRefs": [
                            {
                                "group": "",
                                "kind": "Service",
                                "name": gateway_account(session),
                                "port": WEB_PORT,
                            }
                        ],
                        # A command can wait minutes for the session's worker, and event
                        # streams stay open for the whole session, so no request
                        # timeout of the data plane ends them.
                        "timeouts": {"request": "0s"},
                    }
                ],
            },
        }

    def backend_tls(self, session: str) -> dict[str, Any]:
        """Return the policy with which the data plane verifies the gateway's certificate."""
        return {
            "apiVersion": f"{_ROUTES}/v1",
            "kind": "BackendTLSPolicy",
            "metadata": self._metadata(session, gateway_account(session)),
            "spec": {
                "targetRefs": [{"group": "", "kind": "Service", "name": gateway_account(session)}],
                "validation": {
                    "caCertificateRefs": [
                        {"group": "", "kind": "ConfigMap", "name": self._settings.ca_config_map}
                    ],
                    "hostname": self.pod_host(session),
                },
            },
        }

    def _replace_finished(self, session: str) -> None:
        """Remove a pod that no longer runs, so the launch creates it again."""
        namespace = self._settings.namespace
        name = gateway_account(session)
        existing = self._kubernetes.get("Pod", name, namespace)
        if existing is None:
            return
        metadata, phase = existing["metadata"], existing.get("status", {}).get("phase")
        if metadata.get("deletionTimestamp") is None and phase not in _FINISHED:
            return
        # A stopping or finished pod is removed; the claim stays.
        deadline = self._clock() + self._settings.removal_timeout_seconds
        while not self._kubernetes.delete("Pod", name, namespace):
            if self._clock() >= deadline:
                raise SessionError("the previous gateway pod of the session is still stopping")
            self._sleep(1.0)

    def start(self, session: str) -> bool:
        """Create what is missing of a session's gateway and leave a running pod as it is.

        Return whether this call created the pod.
        """
        kubernetes = self._kubernetes
        kubernetes.create(self.claim(session))
        self._replace_finished(session)
        created = kubernetes.create(self.pod(session))
        self.restore(session)
        return created

    def restore(self, session: str) -> None:
        """Apply the Service, backend TLS and route of a gateway, without touching its pod."""
        self._kubernetes.apply(self.service(session))
        # The policy comes before the route, so no request reaches the gateway unverified.
        self._kubernetes.apply(self.backend_tls(session))
        self._kubernetes.apply(self.route(session))

    def pod_object(self, session: str) -> dict[str, Any] | None:
        """Return a session's gateway pod as the cluster reports it, or None without one."""
        return self._kubernetes.get("Pod", gateway_account(session), self._settings.namespace)

    def pod_uid(self, session: str) -> str | None:
        """Return the UID of the active gateway pod, if present."""
        pod = ReviewedGateway.from_pod(self.pod_object(session))
        return None if pod.terminating else pod.uid

    def has_started(self, gateway: RunningGateway) -> bool:
        """Return whether a listed gateway pod has started its container by now.

        A pod that is gone or was replaced counts as started, so nothing is decided for
        it without asking the gateway that runs now.
        """
        pod = self.pod_object(gateway.session)
        return pod is None or pod["metadata"]["uid"] != gateway.uid or _started(pod)

    def started_at(self, session: str) -> datetime | None:
        """Return when the cluster created a session's pod, if a launch would keep it."""
        pod = self._kubernetes.get("Pod", gateway_account(session), self._settings.namespace)
        if (
            pod is None
            or pod["metadata"].get("deletionTimestamp") is not None
            or pod.get("status", {}).get("phase") in _FINISHED
        ):
            return None
        return datetime.fromisoformat(pod["metadata"]["creationTimestamp"])

    def stop(self, session: str, *, reviewed: ReviewedGateway | None = None) -> None:
        """Delete the route, backend TLS, Service and pod of a session; the claim stays."""
        namespace = self._settings.namespace
        name = gateway_account(session)
        # Claim the reviewed pod before touching resources shared with its replacement.
        if reviewed is not None:
            if reviewed.uid is None:
                if self.pod_object(session) is not None:
                    raise GatewayReplacedError
            elif not self._kubernetes.delete_pod_if_uid(name, namespace, reviewed.uid):
                raise GatewayReplacedError

        self._kubernetes.delete("HTTPRoute", name, namespace)
        self._kubernetes.delete("BackendTLSPolicy", name, namespace)
        self._kubernetes.delete("Service", name, namespace)
        if reviewed is None:
            self._kubernetes.delete("Pod", name, namespace)

    def remove(self, session: str, *, reviewed: ReviewedGateway | None = None) -> None:
        """Delete everything of a session's gateway, including its volume claim."""
        self.stop(session, reviewed=reviewed)
        self._kubernetes.delete(
            "PersistentVolumeClaim", claim_name(session), self._settings.namespace
        )

    def running(self) -> list[RunningGateway]:
        """Return the gateway pods of the namespace that run or wait to run."""
        return [gateway for gateway in self.gateways() if not gateway.finished]

    def gateways(self, *, include_terminating: bool = False) -> list[RunningGateway]:
        """List the gateway pods, skipping terminating pods unless requested."""
        pods = self._kubernetes.list("Pod", self._settings.namespace, f"{ROLE_LABEL}={ROLE}")
        running = []
        for pod in pods:
            metadata = pod["metadata"]
            session = metadata.get("labels", {}).get(SESSION_LABEL)
            terminating = metadata.get("deletionTimestamp") is not None
            if (
                not isinstance(session, str)
                or metadata.get("name") != gateway_account(session)
                or (terminating and not include_terminating)
            ):
                continue
            running.append(
                RunningGateway(
                    session,
                    metadata["uid"],
                    datetime.fromisoformat(metadata["creationTimestamp"]),
                    finished=pod.get("status", {}).get("phase") in _FINISHED,
                    terminating=terminating,
                    started=_started(pod),
                )
            )
        return running
