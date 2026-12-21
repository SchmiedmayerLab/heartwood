# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""Entry point of the control service: python -m heartwood_platform.control CONFIGURATION."""

from __future__ import annotations

import hashlib
import hmac
import logging
import ssl
import sys
import tempfile
import threading
from collections.abc import Callable, Collection
from datetime import timedelta
from decimal import Decimal
from functools import partial
from pathlib import Path
from typing import Any, Literal, Self
from urllib.parse import urlsplit

import httpx
from cryptography import x509
from pydantic import BaseModel, ConfigDict, Field, model_validator
from starlette.applications import Starlette

from heartwood_platform.common.kubernetes import Kubernetes, in_cluster_client
from heartwood_platform.common.serving import TlsSettings, access_without_query, serve
from heartwood_platform.common.subjects import Subject
from heartwood_platform.common.tokens import (
    BrokeredSignIn,
    ConsoleUser,
    ResearcherTokens,
    ServiceTokens,
)
from heartwood_platform.control.administration import Administration
from heartwood_platform.control.app import create_app
from heartwood_platform.control.budgets import Allocation, Category, Ledger
from heartwood_platform.control.gateway_certificates import GatewayCertificates
from heartwood_platform.control.gateways import (
    ACTIVITY_PORT,
    GatewayPods,
    GatewayPodSettings,
    ParentGateway,
)
from heartwood_platform.control.hosted import (
    WORKER_WORKSPACE,
    ActivityListener,
    HostedGateway,
    HostedGatewaySettings,
    sandbox_digests,
)
from heartwood_platform.control.idle import ActivityClient, GatewayCuller, SessionLimits
from heartwood_platform.control.inference import (
    InferenceSetupError,
    ManagedInference,
    RouteModel,
    request_headroom,
)
from heartwood_platform.control.invitations import InvitationPolicy, Invitations
from heartwood_platform.control.journal import Journal
from heartwood_platform.control.keycloak import Keycloak, failure
from heartwood_platform.control.launch import LaunchService
from heartwood_platform.control.litellm import LiteLLM
from heartwood_platform.control.openshell import OpenShellProviders, ProviderRoute
from heartwood_platform.control.operations import Amount, Operations, ProjectId, Reference
from heartwood_platform.control.prices import PriceSheet
from heartwood_platform.control.project_data import ProjectData, ProjectDataSettings
from heartwood_platform.control.projection import Projections
from heartwood_platform.control.registry import Project, Registry
from heartwood_platform.control.requests import RequestLimits, Requests
from heartwood_platform.control.researchers import read_key, researcher_id
from heartwood_platform.control.restore_record import RestoreRecord
from heartwood_platform.control.sessions import ApiServerAddress, Sessions, SessionSettings
from heartwood_platform.control.update_hold import UpdateHold

_LOGGER = logging.getLogger(__name__)


class _Settings(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class KeycloakSettings(_Settings):
    """How the control service reaches Keycloak."""

    url: str = Field(pattern=r"^https://[^/]+$")
    # The platform CA, the only authority the control service trusts for Keycloak.
    ca_file: Path
    issuer: str
    realm: str
    client_id: str
    client_secret_file: Path


# A lowercase DNS name with at least two labels, as the chart accepts for console.host.
_HOST = r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)+"


class ConsoleClientSettings(_Settings):
    """The Keycloak client of the platform console and its addresses on the console's host.

    Both addresses name the same host, without a port, user information, query or
    fragment, so the client accepts the console's callback and front page and nothing else.
    """

    client_id: str = Field(min_length=1)
    redirect_uri: str = Field(pattern=rf"^https://{_HOST}/oauth/callback$")
    post_logout_redirect_uri: str = Field(pattern=rf"^https://{_HOST}/$")

    @model_validator(mode="after")
    def _one_host(self) -> Self:
        if urlsplit(self.redirect_uri).netloc != urlsplit(self.post_logout_redirect_uri).netloc:
            raise ValueError("the console client's addresses name different hosts")
        return self


class IdentityProviderSettings(_Settings):
    """The claims of a realm in which people sign in at an institution's identity provider.

    Without these settings the realm has local accounts: a console token's email counts
    with its ``email_verified`` claim, and only ``administrators`` hold that role.
    """

    # The realm role that the provider's claims grant at each sign-in and that grants the
    # administrator role, named in a console token's realm_access.roles.
    administrator_role: str = Field(min_length=1)
    # The claim of a console token with the email address the provider released at the
    # sign-in, which counts as verified.
    email_claim: str = Field(min_length=1)
    # The longest a Keycloak sign-in lasts, the realm's SSO session maximum: a recorded
    # realm role counts for this long after the token that named it.
    role_lifetime_seconds: int = Field(ge=60, le=2_592_000)


_LONGEST_SESSION_SECONDS = 27 * 86_400
# After a failure of its writes into Keycloak at the start, the service waits this long,
# twice as long after each further failure, up to the longest wait.
_STARTUP_FIRST_RETRY_SECONDS = 5.0
_STARTUP_LONGEST_RETRY_SECONDS = 30.0


class SessionLimitSettings(_Settings):
    """How long a project's gateways may stay idle, keep only open reviews, or run at all."""

    idle_seconds: int = Field(default=3600, ge=1, le=2_592_000)
    # Without a review limit, an open review keeps a gateway until the maximum duration.
    review_seconds: int | None = Field(default=21_600, ge=0, le=2_592_000)
    maximum_seconds: int = Field(default=43_200, ge=1, le=_LONGEST_SESSION_SECONDS)
    # After the maximum duration, how long a busy gateway has before it stops anyway.
    drain_grace_seconds: int = Field(default=300, ge=0, le=86_400)
    # How long before the maximum duration the researcher sees a notice of the end.
    notice_seconds: int = Field(default=900, ge=1, le=86_400)

    @model_validator(mode="after")
    def _within_certificate(self) -> Self:
        # A gateway's serving certificate is valid for 30 days from its launch; a gateway
        # stops well before, so the data plane and the culler can still verify it.
        if self.maximum_seconds + self.drain_grace_seconds > _LONGEST_SESSION_SECONDS:
            raise ValueError("the maximum duration and the drain grace exceed 27 days")
        # A notice as long as the session would show from its start.
        if self.notice_seconds >= self.maximum_seconds:
            raise ValueError("the notice time must be shorter than the maximum duration")
        return self

    def limits(self) -> SessionLimits:
        """Return the limits for the culler."""
        return SessionLimits(
            self.idle_seconds,
            self.review_seconds,
            self.maximum_seconds,
            self.drain_grace_seconds,
            self.notice_seconds,
        )


class ProjectSessionLimitSettings(_Settings):
    """A project's session limits; each field it leaves out follows ``gateways.limits``.

    The fields are checked together with the deployment's after they are merged.
    """

    idle_seconds: int | None = Field(default=None, ge=1, le=2_592_000)
    review_seconds: int | None = Field(default=None, ge=0, le=2_592_000)
    maximum_seconds: int | None = Field(default=None, ge=1, le=_LONGEST_SESSION_SECONDS)
    drain_grace_seconds: int | None = Field(default=None, ge=0, le=86_400)
    notice_seconds: int | None = Field(default=None, ge=1, le=86_400)


class ProjectSettings(_Settings):
    """One project of the registry."""

    id: ProjectId
    billing_attribution_ref: Reference
    policy_ref: Reference
    members: frozenset[Subject] = frozenset()
    owners: frozenset[Subject] = frozenset()
    # The amounts allocated to each category of the project's work.
    budgets: dict[Category, Amount] = Field(default_factory=dict)
    # The project's session limits; each field it leaves out follows ``gateways.limits``.
    session_limits: ProjectSessionLimitSettings | None = None


class RouteModelSettings(_Settings):
    """A model of the route, named like its runtime profile in the price sheet."""

    name: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
    max_input_tokens: int = Field(gt=0, le=10_000_000)
    max_output_tokens: int = Field(gt=0, le=10_000_000)
    supports_tool_calls: bool = False


class InferenceSettings(_Settings):
    """The model route of sessions and how much of its budget each session reserves."""

    session_reservation: Amount
    # The LiteLLM proxy, reached over HTTPS with a certificate of the platform CA.
    litellm_url: str = Field(pattern=r"^https://[^/\s]+$")
    master_key_file: Path
    models: tuple[RouteModelSettings, ...] = Field(min_length=1)
    # How long a settlement waits for the proxy to record the last requests' spending.
    settle_wait_seconds: float = Field(default=25.0, ge=0, le=600)
    # The pinned OpenShell command-line tool, which manages the sessions' providers.
    openshell_cli: Path

    @model_validator(mode="after")
    def _validate(self) -> Self:
        if Decimal(self.session_reservation) == 0:
            raise ValueError("session_reservation must be positive")
        return self


class RequestSettings(_Settings):
    """How many platform requests may wait, and how long each waits for its decision."""

    waiting_per_session: int = Field(default=5, ge=1, le=100)
    waiting_per_requester: int = Field(default=10, ge=1, le=1000)
    lifetime_hours: int = Field(default=168, ge=1, le=24 * 90)


class InvitationSettings(_Settings):
    """How long an invitation remains open."""

    lifetime_hours: int = Field(default=72, ge=1, le=24 * 30)


class ApiServerSettings(_Settings):
    """An address under which pods reach the Kubernetes API server."""

    cidr: str
    port: int


class SessionNamespaceSettings(_Settings):
    """How the control service provisions session namespaces."""

    control_namespace: str
    control_account: str
    gateway_namespace: str
    openshell_objects_file: Path
    openshell_gateway_image: str
    api_server: tuple[ApiServerSettings, ...]
    quota: dict[str, str]
    container_defaults: dict[str, str]
    container_default_requests: dict[str, str]
    platform_ca_file: Path
    actor_key_file: Path
    openshell_repository: str = ""


class GatewayTlsSettings(_Settings):
    """How the control service signs the serving certificates of the session gateways."""

    # The issuing CA that the init container writes, as tls.crt and tls.key.
    issuer_directory: Path
    # The headless Service of the gateway pods in the gateway namespace.
    service: str = Field(pattern=r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$")


class ParentGatewaySettings(_Settings):
    """The installation's Gateway, to which every session route attaches."""

    name: str = Field(pattern=r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$")
    namespace: str = Field(pattern=r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$")
    section: str | None = Field(default=None, pattern=r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$")


class ActivityClientSettings(_Settings):
    """The client certificate with which the control service calls the activity listeners."""

    certificate_file: Path
    key_file: Path
    # The authority of the client certificate, which each gateway receives with the
    # certificate's subject.
    ca_file: Path

    def subject(self) -> str:
        """Return the client certificate's subject in RFC 4514 form."""
        certificate = x509.load_pem_x509_certificate(self.certificate_file.read_bytes())
        if not certificate.subject.rdns:
            raise ValueError("the activity client certificate has an empty subject")
        return certificate.subject.rfc4514_string()


class GatewaySettings(_Settings):
    """How the control service runs each session's hosted gateway."""

    image: str = Field(pattern=r"^[^@\s]+@sha256:[0-9a-f]{64}$")
    # The origin of a session, with ``{session}`` in its host, such as
    # ``https://{session}.sessions.example.org``.
    origin_template: str = Field(
        pattern=r"^https://[a-z0-9.-]*\{session\}[a-z0-9.-]*(:[0-9]{1,5})?$"
    )
    parent: ParentGatewaySettings
    # The addresses of the Gateway data plane, from which a gateway accepts proxy headers.
    trusted_proxy_sources: tuple[str, ...] = Field(min_length=1)
    resources: dict[str, dict[str, str]]
    init_resources: dict[str, dict[str, str]]
    storage_capacity: str = Field(pattern=r"^[1-9][0-9]*(Mi|Gi|Ti)$")
    storage_class: str | None = None
    activity: ActivityClientSettings
    limits: SessionLimitSettings = SessionLimitSettings()
    # How often the control service checks the running gateways.
    sweep_seconds: float = Field(default=60.0, ge=1, le=3600)


class Settings(_Settings):
    """The configuration file of the control service."""

    platform_id: Reference
    database: Path
    audience: str
    # Service accounts of platform operators, which may rotate project client secrets.
    operator_callers: frozenset[str] = frozenset()
    # Service accounts of platform services that read researchers' launch contexts.
    context_callers: frozenset[str] = frozenset()
    # Service accounts that reserve and settle the compute budgets of batch tasks: the
    # job service.
    job_callers: frozenset[str] = frozenset()
    # The key of the researcher identifiers in operations, paths and launches.
    researcher_id_key_file: Path
    keycloak: KeycloakSettings
    # The serving certificate from the platform CA; the service serves only HTTPS.
    tls: TlsSettings
    # The files of each session's hosted gateway.
    hosted: HostedGatewaySettings
    sessions: SessionNamespaceSettings
    gateway_tls: GatewayTlsSettings
    projects: tuple[ProjectSettings, ...]
    # managed: the projects seed the registry once, and platform operations change it.
    # values: the projects replace the registry at every start, and platform operations
    # change sessions only.
    registry_mode: Literal["managed", "values"] = "managed"
    # Subjects that the operator grants the administrator role, in both modes.
    administrators: frozenset[Subject] = frozenset()
    # With an institution's identity provider, the realm role that also grants the
    # administrator role and the claim of the provider's email address.
    identity_provider: IdentityProviderSettings | None = None
    # The client of the platform console, whose tokens name the person and no project, and
    # whose redirect URIs the service writes into Keycloak at each start.
    console: ConsoleClientSettings
    # How long before a decision on a request, or a change that only the administrator
    # role allows, the person may have last entered their password.
    recent_sign_in_seconds: int = Field(default=900, ge=1, le=86_400)
    requests: RequestSettings = RequestSettings()
    invitations: InvitationSettings = InvitationSettings()
    synthetic_prices: PriceSheet
    inference: InferenceSettings
    # How project data volumes are filled; without it, sessions get none.
    project_data: ProjectDataSettings | None = None
    # How the control service runs the sessions' gateways.
    gateways: GatewaySettings

    @model_validator(mode="after")
    def _validate(self) -> Self:
        identifiers = [project.id for project in self.projects]
        if len(set(identifiers)) != len(identifiers):
            raise ValueError("project identifiers must be unique")
        names = [model.name for model in self.inference.models]
        if len(set(names)) != len(names):
            raise ValueError("model names must be unique")
        if self.hosted.model_route.model not in names:
            raise ValueError("the worker's model is not a model of the route")
        if self.project_data is not None and self.project_data.workspace != WORKER_WORKSPACE:
            raise ValueError(
                f"project data volumes are attached to the workspace {WORKER_WORKSPACE}"
            )
        try:
            headroom = request_headroom(route_models(self), self.synthetic_prices)
        except InferenceSetupError as error:
            raise ValueError(str(error)) from None
        if Decimal(self.inference.session_reservation) <= headroom:
            raise ValueError(
                "session_reservation must exceed the largest cost of one request, "
                f"{headroom} for the route's models"
            )
        for project in self.projects:
            merged_limits(self.gateways.limits, project.session_limits)
        return self


def merged_limits(
    deployment: SessionLimitSettings, project: ProjectSessionLimitSettings | None
) -> SessionLimitSettings:
    """Return a project's limits: the fields it sets, and the deployment's for the others."""
    if project is None:
        return deployment
    return SessionLimitSettings.model_validate(
        deployment.model_dump() | project.model_dump(include=project.model_fields_set)
    )


def project_limits(
    settings: GatewaySettings, projects: tuple[ProjectSettings, ...]
) -> Callable[[str], SessionLimits]:
    """Return the limits of each project, and the deployment's for a project not in values."""
    limits = {
        project.id: merged_limits(settings.limits, project.session_limits).limits()
        for project in projects
    }
    default = settings.limits.limits()
    return lambda project: limits.get(project, default)


def route_models(settings: Settings) -> tuple[RouteModel, ...]:
    """Return the models of the route."""
    return tuple(
        RouteModel(
            model.name, model.max_input_tokens, model.max_output_tokens, model.supports_tool_calls
        )
        for model in settings.inference.models
    )


def _inference(settings: Settings, ca_file: Path) -> ManagedInference:
    route = settings.hosted.model_route
    endpoint = urlsplit(route.endpoint)
    assert endpoint.hostname is not None
    master_key = settings.inference.master_key_file
    proxy = LiteLLM(
        httpx.Client(
            base_url=settings.inference.litellm_url,
            timeout=30,
            verify=ssl.create_default_context(cafile=ca_file),
        ),
        lambda: master_key.read_text(encoding="utf-8").strip(),
    )
    providers = OpenShellProviders(
        settings.inference.openshell_cli,
        ProviderRoute(
            name=route.provider,
            workspace=WORKER_WORKSPACE,
            placeholder_env=route.placeholder_env,
            host=endpoint.hostname,
            port=endpoint.port or 443,
            path=endpoint.path,
            binaries=route.binaries,
        ),
        Path(tempfile.gettempdir()),
    )
    return ManagedInference(
        settings.database,
        proxy,
        providers,
        route_models(settings),
        settings.synthetic_prices,
        settle_wait_seconds=settings.inference.settle_wait_seconds,
    )


def _record_role(registry: Registry, caller: ConsoleUser, identifier: Callable[[str], str]) -> None:
    """Record a console token's realm role, and log a change of the administrator role.

    The log names the researcher identifier, never the subject or the token.
    """
    changed = registry.record_administrator_role(
        caller.subject, holds=caller.administrator_role, issued_at=caller.issued_at
    )
    if changed is not None:
        _LOGGER.info(
            "researcher %s %s the administrator role through the identity provider",
            identifier(caller.subject),
            "gained" if changed else "lost",
        )


def load_registry(
    registry: Registry,
    ledger: Ledger,
    projects: tuple[ProjectSettings, ...],
    administrators: frozenset[str],
    *,
    administrator_role: bool = False,
) -> frozenset[str]:
    """Apply the chart values at start: administrators always, projects as the mode says.

    In the values mode the projects, members, owners and budgets replace the registry's at
    every start; in the managed mode they seed it once. The configured project identifiers
    stay reserved for the chart in either mode. Without ``administrator_role``, no realm
    role grants the administrator role, so the administrators it granted are forgotten.
    """
    configured_projects = frozenset(project.id for project in projects)
    registry.set_administrators(administrators)
    if not administrator_role:
        registry.clear_administrator_roles()
    if not registry.needs_seed():
        return configured_projects
    registry.synchronize(
        Project(
            project.id,
            project.billing_attribution_ref,
            project.policy_ref,
            project.members,
            project.owners,
        )
        for project in projects
    )
    ledger.synchronize(
        Allocation(project.id, category, Decimal(amount))
        for project in projects
        for category, amount in project.budgets.items()
    )
    # Marked last, so a start that stops before this seeds again.
    registry.mark_seeded()
    return configured_projects


def _activity_client(settings: ActivityClientSettings, ca_file: Path) -> httpx.Client:
    """Return a client that trusts the platform CA alone and presents the client certificate."""
    context = ssl.create_default_context(cafile=ca_file)
    context.minimum_version = ssl.TLSVersion.TLSv1_3
    context.load_cert_chain(settings.certificate_file, settings.key_file)
    # A short timeout for each connection, read and write keeps a sweep over gateways
    # whose listeners do not answer short.
    return httpx.Client(verify=context, timeout=5)


def console_client_update(
    keycloak: Keycloak, settings: ConsoleClientSettings
) -> Callable[[], bool]:
    """Return the write of the configured redirect URIs into the console client."""
    return lambda: keycloak.set_redirect_uris(
        settings.client_id,
        redirect_uri=settings.redirect_uri,
        post_logout_redirect_uri=settings.post_logout_redirect_uri,
    )


def startup_write(
    keycloak: Keycloak,
    console: ConsoleClientSettings,
    project_ids: Callable[[], list[str]],
    session_redirect_uris: Callable[[str], Collection[str]],
) -> Callable[[], None]:
    """Return the writes into Keycloak at the start of the service.

    They write the console client's redirect URIs and create the client scope of every
    project in the registry, which Keycloak's imported realm lacks for a project added
    after the first installation. They also reduce the redirect URIs of each project's
    client to the callbacks of the project's sessions in the registry on the current
    session domain, so a callback of an earlier session domain, which no stop or removal
    of a session removes, does not stay valid.
    """
    update_console = console_client_update(keycloak, console)

    def write() -> None:
        if update_console():
            _LOGGER.info("the console client's redirect URIs are updated")
        for project in project_ids():
            if keycloak.ensure_project_scope(project):
                _LOGGER.info("the command line client gains the scope of project %s", project)
            if keycloak.keep_redirect_uris(project, partial(session_redirect_uris, project)):
                _LOGGER.info("the client of project %s loses redirect URIs of no session", project)

    return write


class StartupWrites:
    """The writes into Keycloak that the service makes at its start before it is ready.

    Keycloak imports the realm only when it does not exist, so after a change of the
    console's host the existing client still names the earlier host, and a project added
    since has no client scope, until ``run`` writes them. After a change of the session
    domain, the project clients keep the callbacks of the earlier domain until ``run``
    removes them. Keycloak may still be starting,
    as after an upgrade that restarts it too, so ``run`` tries again after a failure,
    waiting longer each time.
    ``ready`` is set once the writes succeeded, and the service reports itself ready only
    then, so a rollout that cannot write them does not finish.
    """

    def __init__(
        self,
        write: Callable[[], None],
        first_wait: float = _STARTUP_FIRST_RETRY_SECONDS,
        longest_wait: float = _STARTUP_LONGEST_RETRY_SECONDS,
    ) -> None:
        """Make the writes of ``write``."""
        self._write = write
        self._first_wait = first_wait
        self._longest_wait = longest_wait
        self.ready = threading.Event()

    def run(self, stopped: threading.Event) -> None:
        """Write until it succeeds or ``stopped`` is set."""
        wait = self._first_wait
        while True:
            try:
                self._write()
                self.ready.set()
                return
            # Any failure, so that the thread does not end before the writes succeeded.
            except Exception as error:
                _LOGGER.warning(
                    "the writes into Keycloak at the start failed with %s;"
                    " they are retried in %.0f seconds",
                    failure(error),
                    wait,
                )
            if stopped.wait(wait):
                return
            wait = min(wait * 2, self._longest_wait)


def build(
    settings: Settings, kubernetes: Kubernetes
) -> tuple[Starlette, GatewayCuller, StartupWrites]:
    """Assemble the application and its background work from its configuration.

    The background work is the culler of the gateways it runs and the writes into
    Keycloak that the service makes at its start.
    """
    ledger = Ledger(settings.database, settings.synthetic_prices.denomination)
    provider = settings.identity_provider
    registry = Registry(
        settings.database,
        managed=settings.registry_mode == "managed",
        role_lifetime=timedelta(seconds=provider.role_lifetime_seconds)
        if provider is not None
        else None,
    )
    journal = Journal(settings.database)
    # A changed or removed journal entry stops the service before it serves.
    journal.verify()
    configured_projects = load_registry(
        registry,
        ledger,
        settings.projects,
        settings.administrators,
        administrator_role=provider is not None,
    )
    client = httpx.Client(
        base_url=settings.keycloak.url,
        timeout=30,
        verify=ssl.create_default_context(cafile=settings.keycloak.ca_file),
    )
    secret_file = settings.keycloak.client_secret_file
    keycloak = Keycloak(
        client,
        settings.keycloak.realm,
        settings.keycloak.client_id,
        lambda: secret_file.read_text(encoding="utf-8").strip(),
    )

    def keys() -> dict[str, Any]:
        path = f"/realms/{settings.keycloak.realm}/protocol/openid-connect/certs"
        response = client.get(path)
        response.raise_for_status()
        document = response.json()
        assert isinstance(document, dict)
        return document

    namespaces = settings.sessions
    openshell_objects = namespaces.openshell_objects_file.read_text(encoding="utf-8")
    sessions = Sessions(
        kubernetes,
        SessionSettings(
            control_namespace=namespaces.control_namespace,
            control_account=namespaces.control_account,
            gateway_namespace=namespaces.gateway_namespace,
            openshell_objects=openshell_objects,
            openshell_gateway_image=namespaces.openshell_gateway_image,
            api_server=tuple(
                ApiServerAddress(address.cidr, address.port) for address in namespaces.api_server
            ),
            quota=namespaces.quota,
            container_defaults=namespaces.container_defaults,
            container_default_requests=namespaces.container_default_requests,
            platform_ca=namespaces.platform_ca_file.read_text(encoding="utf-8"),
            actor_key=read_key(namespaces.actor_key_file),
            openshell_repository=namespaces.openshell_repository,
        ),
        registry.node_reader_session_ids,
    )
    supervisor, sandbox = sandbox_digests(openshell_objects)
    configured = settings.gateways
    gateways = GatewayPods(
        kubernetes,
        GatewayPodSettings(
            namespace=namespaces.gateway_namespace,
            service=settings.gateway_tls.service,
            image=configured.image,
            origin_template=configured.origin_template,
            parent=ParentGateway(
                configured.parent.name, configured.parent.namespace, configured.parent.section
            ),
            trusted_proxy_sources=configured.trusted_proxy_sources,
            resources=configured.resources,
            init_resources=configured.init_resources,
            storage_capacity=configured.storage_capacity,
            storage_class=configured.storage_class,
        ),
    )
    hosted = HostedGateway(
        settings.hosted,
        issuer=settings.keycloak.issuer,
        supervisor=supervisor,
        sandbox=sandbox,
        models=route_models(settings),
        activity=ActivityListener(
            ACTIVITY_PORT,
            configured.activity.subject(),
            configured.activity.ca_file.read_text(encoding="utf-8"),
        ),
        restore=RestoreRecord(kubernetes, namespaces.control_namespace).read,
    )
    project_data = (
        None
        if settings.project_data is None
        else ProjectData(
            kubernetes,
            settings.project_data,
            # The data service serves HTTPS with a certificate of the platform CA.
            httpx.Client(
                timeout=30,
                verify=ssl.create_default_context(cafile=namespaces.platform_ca_file),
            ),
        )
    )
    researcher_key = read_key(settings.researcher_id_key_file).encode()
    issuer = settings.keycloak.issuer
    # The launch writes the end that the culler enforces, from the same limits.
    limits = project_limits(configured, settings.projects)
    update_hold = UpdateHold(kubernetes, namespaces.control_namespace)
    launches = LaunchService(
        registry,
        keycloak,
        sessions,
        settings.platform_id,
        lambda subject: researcher_id(issuer, subject, researcher_key),
        hosted=hosted,
        ledger=ledger,
        session_reservation=Decimal(settings.inference.session_reservation),
        inference=_inference(settings, settings.sessions.platform_ca_file),
        project_data=project_data,
        certificates=GatewayCertificates(
            settings.gateway_tls.issuer_directory,
            settings.gateway_tls.service,
            namespaces.gateway_namespace,
        ),
        gateways=gateways,
        limits=limits,
        update_hold=update_hold.held,
    )
    launches.reconcile_grants()
    # Running gateways keep their pods across a restart of the control service.
    launches.reconcile_gateways()
    operations = Operations(
        registry,
        journal,
        launches,
        ledger,
        lambda subject: researcher_id(issuer, subject, researcher_key),
        invitations=Invitations(
            registry,
            journal,
            lambda subject: researcher_id(issuer, subject, researcher_key),
            # A key of its own, derived from the researcher identifier key.
            hmac.new(researcher_key, b"heartwood-invitation-email", hashlib.sha256).digest(),
            InvitationPolicy(
                lifetime=timedelta(hours=settings.invitations.lifetime_hours),
            ),
        ),
        recent_sign_in=timedelta(seconds=settings.recent_sign_in_seconds),
        configured_projects=configured_projects,
        project_created=keycloak.ensure_project_scope,
    )
    requests = Requests(
        registry,
        journal,
        operations,
        ledger,
        lambda subject: researcher_id(issuer, subject, researcher_key),
        RequestLimits(
            per_session=settings.requests.waiting_per_session,
            per_requester=settings.requests.waiting_per_requester,
            lifetime=timedelta(hours=settings.requests.lifetime_hours),
        ),
    )
    startup = StartupWrites(
        startup_write(keycloak, settings.console, registry.project_ids, launches.redirect_uris)
    )
    application = create_app(
        launches,
        ResearcherTokens(
            settings.keycloak.issuer,
            settings.audience,
            keys,
            console_client=settings.console.client_id,
            brokered=BrokeredSignIn(provider.administrator_role, provider.email_claim)
            if provider is not None
            else None,
        ),
        settings.synthetic_prices,
        ledger,
        Projections(
            registry,
            gateways,
            limits,
            lambda subject: researcher_id(issuer, subject, researcher_key),
        ),
        operators=ServiceTokens(
            kubernetes.review_token, settings.audience, settings.operator_callers
        )
        if settings.operator_callers
        else None,
        contexts=ServiceTokens(kubernetes.review_token, settings.audience, settings.context_callers)
        if settings.context_callers
        else None,
        jobs=ServiceTokens(kubernetes.review_token, settings.audience, settings.job_callers)
        if settings.job_callers
        else None,
        operations=operations,
        administration=Administration(
            registry,
            ledger,
            lambda subject: researcher_id(issuer, subject, researcher_key),
            requests,
            operations.invitations,
            gateways,
        ),
        requests=requests,
        administrator_roles=(
            lambda caller: _record_role(
                registry, caller, lambda subject: researcher_id(issuer, subject, researcher_key)
            )
        )
        if provider is not None
        else None,
        ready=startup.ready.is_set,
    )
    culler = GatewayCuller(
        gateways,
        ActivityClient(
            _activity_client(configured.activity, namespaces.platform_ca_file),
            gateways.pod_host,
        ),
        registry.sessions,
        limits,
        operations,
        launched=launches.launched_at,
        update_drain=update_hold.draining,
    )
    return application, culler, startup


def main() -> None:
    """Serve the control service with the configuration file named on the command line."""
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")
    logging.getLogger("uvicorn.access").addFilter(access_without_query)
    settings = Settings.model_validate_json(Path(sys.argv[1]).read_text(encoding="utf-8"))
    application, culler, startup = build(settings, Kubernetes(in_cluster_client()))
    threading.Thread(
        target=startup.run,
        args=(threading.Event(),),
        name="startup-writes",
        daemon=True,
    ).start()
    threading.Thread(
        target=culler.run,
        args=(settings.gateways.sweep_seconds, threading.Event()),
        name="gateway-culler",
        daemon=True,
    ).start()
    serve(application, settings.tls)


if __name__ == "__main__":
    main()
