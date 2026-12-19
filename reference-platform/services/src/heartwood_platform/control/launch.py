# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""The launch flow: from an authorized researcher and project to a launch context."""

from __future__ import annotations

import hmac
import logging
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Protocol
from weakref import WeakValueDictionary

import httpx
from pydantic import BaseModel, ConfigDict

from heartwood.schemas import PlatformLaunchContext
from heartwood_platform.control.budgets import InsufficientBudgetError, Ledger
from heartwood_platform.control.gateway_certificates import GatewayCertificates
from heartwood_platform.control.gateways import GatewayPods, ReviewedGateway
from heartwood_platform.control.hosted import HostedGateway, SessionEnd
from heartwood_platform.control.idle import SessionLimits
from heartwood_platform.control.inference import SessionRoute
from heartwood_platform.control.keycloak import project_client
from heartwood_platform.control.litellm import InferenceGatewayError, Spend
from heartwood_platform.control.openshell import ProviderError
from heartwood_platform.control.project_data import ProjectData, ProjectDataVolume
from heartwood_platform.control.registry import NotAMemberError, Project, Registry, Session
from heartwood_platform.control.sessions import ProvisionedSession, SessionError

_LOGGER = logging.getLogger(__name__)
# What a platform component raises when it does not answer as expected.
_COMPONENT_ERRORS = (httpx.HTTPError, SessionError, InferenceGatewayError, ProviderError)


class ProjectClients(Protocol):
    """The identity provider operations that a launch needs."""

    def ensure_project_client(self, project: str) -> None:
        """Create the client of a project unless it exists."""

    def ensure_project_scope(self, project: str) -> object:
        """Create the client scope of a project unless it exists, for the command line."""

    def add_redirect_uri(self, project: str, uri: str) -> None:
        """Register a redirect URI with the client of a project."""

    def remove_redirect_uri(self, project: str, uri: str) -> None:
        """Remove a redirect URI from the client of a project."""

    def rotate_client_secret(self, project: str) -> None:
        """Replace the secret of a project's client."""

    def client_secret(self, project: str) -> str:
        """Return the secret of the client of a project."""


class SessionNamespaces(Protocol):
    """The cluster operations that a launch needs."""

    def provision(self, session: str) -> ProvisionedSession:
        """Bring the namespace of a session to its full state."""

    def write_gateway_secret(self, session: str, files: dict[str, str]) -> None:
        """Replace the configuration Secret of a session's Heartwood gateway."""

    def remove_gateway_secret(self, session: str) -> None:
        """Delete the configuration Secret of a session's Heartwood gateway."""

    def remove(self, session: str) -> None:
        """Delete everything of a session."""


class SessionInference(Protocol):
    """The model route of sessions: their keys, and what each session incurred."""

    # The largest cost of one request, which a session's key budget leaves free.
    headroom: Decimal

    def prepare(
        self, session: str, project: str, reservation: Decimal, route: SessionRoute
    ) -> dict[str, str]:
        """Give a session its keys and return the files for its gateway's Secret."""

    def rotate(self, session: str, project: str, route: SessionRoute) -> None:
        """Replace the key of a session's workers."""

    def settle(self, session: str) -> Spend:
        """Stop the inference of a session and return the amount it incurred.

        A deletion that fails after settling settles again when it is repeated, so a
        repeated call returns the same amount.
        """

    def launch_closed(self, session: str) -> bool:
        """Return whether a session has started closing and cannot launch."""

    def forget(self, session: str) -> None:
        """Remove what is kept about a deleted session's inference."""


def session_holder(session: str) -> str:
    """Return the holder of a session's reservation in the ledger."""
    return f"session:{session}"


class Launch(BaseModel):
    """The session of one researcher and project, which its gateway's Secret carries."""

    model_config = ConfigDict(frozen=True)

    session: str
    # The researcher identifier, which names the researcher in operations and paths.
    researcher: str
    project: str
    client_id: str
    redirect_uri: str
    launch_context: PlatformLaunchContext
    namespace: str
    namespace_uid: str
    # Identifies the cluster in the infrastructure identity of the gateway.
    kube_system_uid: str
    gateway_service_account: str
    openshell_endpoint: str
    # The session's read-only copy of the project's catalog objects, if the project has any.
    project_data: ProjectDataVolume | None = None


class PlatformUpdatingError(SessionError):
    """A command holds the platform with the update hold, and no session launches meanwhile."""

    def __init__(self) -> None:
        """Name the refusal for the researcher."""
        super().__init__("the platform is being updated; launch the session again in a few minutes")


class NoSessionError(Exception):
    """The researcher has not launched a session in the project."""


class UnknownProjectError(Exception):
    """The registry holds no such project."""


class NoClientError(Exception):
    """The project has no Keycloak client yet, because nobody has launched in it."""


@dataclass
class Rotation:
    """The sessions whose gateway Secrets a rotation rewrote, and those it could not."""

    rewritten: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)


class LaunchService:
    """Authorizes launches against the registry and prepares the project client."""

    def __init__(
        self,
        registry: Registry,
        clients: ProjectClients,
        sessions: SessionNamespaces,
        platform_id: str,
        researcher_id: Callable[[str], str],
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        hosted: HostedGateway | None = None,
        *,
        ledger: Ledger,
        session_reservation: Decimal,
        inference: SessionInference | None = None,
        project_data: ProjectData | None = None,
        certificates: GatewayCertificates | None = None,
        gateways: GatewayPods,
        limits: Callable[[str], SessionLimits],
        update_hold: Callable[[], bool] = lambda: False,
    ) -> None:
        """Launch sessions of one platform; ``hosted`` renders their gateways' files.

        ``researcher_id`` returns the researcher identifier of a subject, which names
        the researcher in operations and in the operator's paths.

        Each session reserves ``session_reservation`` of its project's inference budget
        in ``ledger`` at its first launch, or what is left of it, and settles the
        reservation with what ``inference`` measured when it is deleted. Without an
        inference route a session incurs nothing.

        ``project_data`` fills their project data volumes, and ``certificates`` signs a new
        serving certificate of the gateway at each launch. A launch runs the session's
        gateway pod, Service and route through ``gateways``, and a stop deletes them.
        ``limits`` returns each project's session limits, from which a gateway's manifest
        names when the platform stops it. While ``update_hold`` returns that a command
        holds the platform with the update hold, a launch is refused.
        """
        self._registry = registry
        self._clients = clients
        self._sessions = sessions
        self._platform_id = platform_id
        self._researcher_id = researcher_id
        self._clock = clock
        self._hosted = hosted
        self._ledger = ledger
        self._session_reservation = session_reservation
        self._inference = inference
        self._project_data = project_data
        self._certificates = certificates
        self._gateways = gateways
        self._limits = limits
        self._update_hold = update_hold
        # When each session was last launched, which the culler counts as activity.
        self._launched: dict[str, datetime] = {}
        # A launch waits for the session's namespace. A deletion that ran meanwhile
        # would leave what the launch writes afterwards, so both hold one lock for
        # each researcher and project.
        self._locks: WeakValueDictionary[tuple[str, str], threading.RLock] = WeakValueDictionary()
        self._locks_guard = threading.Lock()

    @contextmanager
    def serialized(self, subject: str, project: str) -> Iterator[None]:
        """Hold the session lock across its review decision and the action it accepts."""
        with self._locks_guard:
            lock = self._locks.setdefault((subject, project), threading.RLock())
        with lock:
            yield

    def subject_of(self, researcher: str) -> str:
        """Return the subject of a researcher identifier: a member or a session holder.

        Raises ``NotAMemberError`` for an identifier that names nobody the registry knows,
        or more than one subject.
        """
        presented = researcher.encode()
        # Every candidate is compared, and an identifier that two subjects share names
        # neither of them.
        matches = [
            subject
            for subject in self._registry.subjects()
            if hmac.compare_digest(self._researcher_id(subject).encode(), presented)
        ]
        if len(matches) != 1:
            raise NotAMemberError(researcher)
        return matches[0]

    def _redirect_uri(self, session: Session) -> str:
        return self._gateways.redirect_uri(session.id)

    def redirect_uris(self, project: str) -> set[str]:
        """Return the sign-in callbacks of a project's sessions on the current session domain."""
        return {self._redirect_uri(session) for session in self._registry.sessions_of(project)}

    def _context(self, project: Project, session_id: str) -> PlatformLaunchContext:
        # The billing binding comes from the registry and never from the caller.
        return PlatformLaunchContext(
            project_context_id=session_id,
            platform_id=self._platform_id,
            project_id=project.id,
            billing_attribution_ref=project.billing_attribution_ref,
            authority_ref=self._platform_id,
            policy_ref=project.policy_ref,
            issued_at=self._clock(),
        )

    def launch(self, subject: str, project: str) -> Launch:
        """Prepare a member's session, creating it at the first launch, and run its gateway.

        Every step can be repeated, so a launch that failed midway is completed by the
        next one. The pod, claim, Service and route have names derived from the session,
        so a repeated launch yields one of each, and a running gateway keeps running.
        Membership is checked under the session's lock, so the revocation of a member
        removed meanwhile runs after any launch that saw the membership. A launch during
        an update of the platform raises ``PlatformUpdatingError`` and leaves no gateway.
        The hold is read before anything is prepared, and again after the gateway's pod
        was created: a deployment counts the gateways some seconds after it took the
        hold, so a pod of this launch is either there to be counted or the hold is
        visible here, and the launch then stops the gateway it created.
        """
        with self.serialized(subject, project):
            found = self._registry.project(subject, project)
            if self._update_hold():
                raise PlatformUpdatingError
            launch = self._prepare(found, subject, project)
            created = self._gateways.start(launch.session)
            if created and self._update_hold():
                self.stop(subject, project)
                raise PlatformUpdatingError
            self._launched[launch.session] = self._clock()
            return launch

    def observed_gateway(self, session: str) -> ReviewedGateway:
        """Return the observed gateway incarnation for a session review."""
        return ReviewedGateway.from_pod(self._gateways.pod_object(session))

    def launched_at(self, session: str) -> datetime | None:
        """Return when this process last launched a session's gateway."""
        return self._launched.get(session)

    def origin(self, session: str) -> str:
        """Return the browser-visible origin of a session's gateway."""
        return self._gateways.origin(session)

    def reconcile_gateways(self) -> None:
        """Keep the running gateways of current sessions and stop those of no session.

        The Service and route of a running gateway are applied again, and its pod stays
        as it is, so a restart of the control service restarts no gateway.
        """
        sessions = set(self._registry.session_ids())
        for running in self._gateways.running():
            if running.session in sessions:
                self._gateways.restore(running.session)
            else:
                # The registry has no such session, for example after its database was
                # restored, so the claim, which holds research data, stays.
                _LOGGER.warning(
                    "the gateway of session %s has no session and stops; its claim stays",
                    running.session,
                )
                self._gateways.stop(running.session)

    def _dataset_selection(self, project: str) -> str | None:
        return self._project_data.selection(project) if self._project_data else None

    def reconcile_grants(self) -> None:
        """Revoke the sessions of former members and of replaced datasets at startup.

        This also completes a revocation that failed when a member was removed. A session
        whose access could not be removed fails the start. Once its gateway and namespace
        are gone, a failure to settle or to clean up, as while the proxy or the identity
        provider is still starting, is logged, and the session stays marked for the next
        start or a repeated removal of the member.
        """
        failures: list[Exception] = []
        for subject, project, selection, member, retiring in self._registry.session_grants():
            if retiring or not member or selection != self._dataset_selection(project):
                with self.serialized(subject, project):
                    session = self._registry.session(subject, project)
                    if session is None:
                        continue
                    try:
                        self._end_access(session)
                    except _COMPONENT_ERRORS as error:
                        failures.append(error)
                        continue
                    try:
                        self._close(session, namespace_removed=True)
                    except _COMPONENT_ERRORS as error:
                        _LOGGER.warning(
                            "the access of the revoked session %s is removed; closing it"
                            " failed and is retried at the next start: %s",
                            session.id,
                            type(error).__name__,
                        )
        if failures:
            raise ExceptionGroup("could not retire all revoked sessions", failures)

    def _prepare(
        self, found: Project, subject: str, project: str, *, rotate_model_key: bool = False
    ) -> Launch:
        with self._registry.change() as state:
            existed = state.session_id(subject, project) is not None
            if existed and state.is_retiring(subject, project):
                raise SessionError("the session is being deleted")
        session = self._registry.session(
            subject, project, create=True, selection=self._dataset_selection(project)
        )
        assert session is not None
        if self._inference is not None and self._inference.launch_closed(session.id):
            raise SessionError("the session is being deleted")
        # Admission: a session runs only with a reservation, which it keeps until it is
        # deleted. A relaunch keeps the reservation of the first launch, and a refused
        # first launch leaves no session behind.
        minimum = Decimal(0) if self._inference is None else self._inference.headroom
        try:
            reservation = self._ledger.reserve(
                project,
                "inference",
                session_holder(session.id),
                self._session_reservation,
                minimum=minimum,
            )
        except InsufficientBudgetError:
            if not existed:
                self._registry.delete_session(subject, project)
            raise
        provisioned = self._sessions.provision(session.id)
        model_files: dict[str, str] = {}
        if self._inference is not None:
            route = SessionRoute(provisioned.openshell_endpoint, provisioned.openshell_client)
            if rotate_model_key:
                self._inference.rotate(session.id, project, route)
            model_files = self._inference.prepare(session.id, project, reservation.amount, route)
        redirect_uri = self._redirect_uri(session)
        self._clients.ensure_project_client(project)
        self._clients.ensure_project_scope(project)
        self._clients.add_redirect_uri(project, redirect_uri)
        volume = (
            None
            if self._project_data is None
            else self._project_data.mount(
                session.id, provisioned.namespace, provisioned.namespace_uid, project
            )
            if self._dataset_selection(project)
            else self._project_data.fill(session.id, provisioned.namespace, subject, project)
        )
        launch = Launch(
            session=session.id,
            researcher=self._researcher_id(subject),
            project=project,
            client_id=project_client(project),
            redirect_uri=redirect_uri,
            launch_context=self._context(found, session.id),
            namespace=provisioned.namespace,
            namespace_uid=provisioned.namespace_uid,
            kube_system_uid=provisioned.kube_system_uid,
            gateway_service_account=provisioned.gateway_account,
            openshell_endpoint=provisioned.openshell_endpoint,
            project_data=volume,
        )
        hosted = (
            {}
            if self._hosted is None
            else self._hosted.files(
                session=session.id,
                subject=subject,
                client_id=launch.client_id,
                namespace=launch.namespace,
                launch_context=launch.launch_context,
                project_data=volume,
                session_end=self._session_end(session.id, project),
            )
        )
        tls = {} if self._certificates is None else self._certificates.issue(session.id)
        # The gateway pod mounts this Secret, the only place of the session's credentials.
        self._sessions.write_gateway_secret(
            session.id,
            {
                **hosted,
                **model_files,
                **tls,
                "launch.json": launch.model_dump_json(),
                "keycloak-client-secret": self._clients.client_secret(project),
                **{
                    f"openshell-{name}": value
                    for name, value in provisioned.openshell_client.items()
                },
            },
        )
        return launch

    def _session_end(self, session: str, project: str) -> SessionEnd:
        """Return when the platform stops a session's gateway at the maximum duration.

        The duration counts from the pod's creation, as the culler counts it: a running
        pod keeps its start, and a new pod starts with this launch, a moment before the
        cluster records its creation.
        """
        limits = self._limits(project)
        started = self._gateways.started_at(session) or self._clock()
        return SessionEnd(
            started + timedelta(seconds=limits.maximum_seconds), limits.notice_seconds
        )

    def stop(
        self,
        subject: str,
        project: str,
        *,
        pod: str | None = None,
        reviewed: ReviewedGateway | None = None,
    ) -> None:
        """Stop a session until its next launch, keeping its namespace, keys and reservation.

        The gateway's route, Service and pod are deleted, and its volume claim stays.
        The gateway Secret and the redirect URI are removed, so the gateway can neither
        start again nor sign a researcher in; the next launch writes both again. With
        ``pod``, only that gateway pod is stopped: a session whose gateway was stopped or
        replaced meanwhile answers ``NoSessionError``.
        """
        with self.serialized(subject, project):
            session = self._registry.session(subject, project)
            if session is None:
                raise NoSessionError
            if pod is not None and self._gateways.pod_uid(session.id) != pod:
                raise NoSessionError
            self._gateways.stop(session.id, reviewed=reviewed)
            self._launched.pop(session.id, None)
            self._sessions.remove_gateway_secret(session.id)
            self._clients.remove_redirect_uri(project, self._redirect_uri(session))

    def is_member(self, subject: str, project: str) -> bool:
        """Return whether a subject is a member of a project."""
        return self._registry.is_member(subject, project)

    def context(self, subject: str, project: str) -> PlatformLaunchContext:
        """Return the launch context of a member's session unless it is awaiting revocation."""
        with self._registry.change() as state:
            found = state.project(subject, project)
            session_id = state.session_id(subject, project)
            if session_id is None or state.is_retiring(subject, project):
                raise NoSessionError
            return self._context(found, session_id)

    def rotate_client_secret(self, project: str) -> Rotation:
        """Replace the secret of a project's client and rewrite the gateway Secrets.

        Each session of a current member is prepared again under its lock, which writes
        the new secret into its gateway Secret. A running gateway keeps the previous
        secret, which Keycloak refuses after the rotation, until it starts again at its
        next stop and launch. A session that cannot be prepared is reported, and the others are
        still rewritten.
        """
        if not self._registry.has_project(project):
            raise UnknownProjectError
        try:
            self._clients.rotate_client_secret(project)
        except LookupError:
            raise NoClientError from None
        rotation = Rotation()
        for listed in self._registry.sessions_of(project):
            with self.serialized(listed.subject, project):
                try:
                    found = self._registry.project(listed.subject, project)
                except NotAMemberError:
                    # A former member's session cannot start again, so its Secret stays.
                    continue
                session = self._registry.session(listed.subject, project)
                if session is None or self._ledger.held(session_holder(session.id)) is None:
                    # Deleted meanwhile, or never admitted: preparing it would create or
                    # admit it, and a rotation starts no work.
                    continue
                try:
                    self._prepare(found, listed.subject, project)
                except _COMPONENT_ERRORS:
                    rotation.failed.append(session.id)
                    continue
            rotation.rewritten.append(session.id)
        return rotation

    def rotate_model_key(self, subject: str, project: str) -> Launch:
        """Replace the model key of a member's session and rewrite its gateway Secret.

        The session's running workers fail at their next model request, and the next
        worker uses the new key with the remaining budget.
        """
        with self.serialized(subject, project):
            found = self._registry.project(subject, project)
            session = self._registry.session(subject, project)
            if (
                session is None
                or self._inference is None
                or self._ledger.held(session_holder(session.id)) is None
            ):
                raise NoSessionError
            return self._prepare(found, subject, project, rotate_model_key=True)

    def delete(
        self,
        subject: str,
        project: str,
        *,
        revoke: bool = False,
        reviewed: ReviewedGateway | None = None,
    ) -> None:
        """Remove the session of a researcher in a project, whether or not it exists."""
        with self.serialized(subject, project):
            session = self._registry.session(subject, project)
            if session is None:
                return
            if revoke:
                self._end_access(session, reviewed)
            else:
                self._stop_gateway(session, reviewed)
            self._close(session, namespace_removed=revoke)

    def _stop_gateway(self, session: Session, reviewed: ReviewedGateway | None) -> None:
        # The gateway stops first, so it serves nothing of a session being deleted.
        self._gateways.remove(session.id, reviewed=reviewed)
        self._launched.pop(session.id, None)

    def _end_access(self, session: Session, reviewed: ReviewedGateway | None = None) -> None:
        """Stop a revoked session's gateway, mark the session and delete its namespace."""
        self._stop_gateway(session, reviewed)
        self._registry.mark_retiring(session.id)
        # Expired access must end even if later accounting or identity cleanup fails.
        self._sessions.remove(session.id)

    def _close(self, session: Session, *, namespace_removed: bool) -> None:
        """Settle a session whose gateway is gone and remove what is left of it."""
        # Settled first, so a deletion that fails afterwards keeps the record of
        # what the session incurred, and a repeated deletion completes the rest.
        incurred = (
            Spend(Decimal(0)) if self._inference is None else self._inference.settle(session.id)
        )
        self._ledger.settle(
            session_holder(session.id), incurred.amount, estimated=incurred.estimated
        )
        if not namespace_removed:
            self._sessions.remove(session.id)
        self._clients.remove_redirect_uri(session.project, self._redirect_uri(session))
        self._registry.delete_session(session.subject, session.project)
        if self._inference is not None:
            self._inference.forget(session.id)
