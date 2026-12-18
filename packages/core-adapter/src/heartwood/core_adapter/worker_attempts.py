# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""Trusted worker identities and their transitions in the existing session journal."""

from __future__ import annotations

import hashlib
import json
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from datetime import datetime
from threading import RLock
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import AnyHttpUrl, AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from heartwood.schemas import ModelDataHandling, PolicyProfile
from heartwood.schemas.experiments import Digest, Reference
from heartwood.session import EventKind, SessionEvent, validate_session_id

ImageDigest = Annotated[str, Field(pattern=r"^sha256:[0-9a-f]{64}$")]

# A passing outside runtime observation admits work for this long before the next one.
_RUNTIME_OBSERVATION_SECONDS = 1.0


class WorkerAttemptError(ValueError):
    """Worker identity or lifecycle cannot authorize the requested operation."""


class WorkerControlPlaneError(WorkerAttemptError):
    """An attempt cannot be reconciled against the infrastructure configured now."""


class WorkerGatewayCapabilityError(WorkerAttemptError):
    """The sandbox gateway did not report every deletion behavior worker evidence needs.

    The launcher raises it before any sandbox, volume or deletion request.
    """


class _WorkerRecord(BaseModel):
    model_config = ConfigDict(
        extra="forbid", frozen=True, revalidate_instances="always", hide_input_in_errors=True
    )


class WorkerControlPlane(_WorkerRecord):
    """Stable identities of the sandbox control plane and container runtime of one launch."""

    control_plane_sha256: Digest
    # The Docker daemon, or the cluster and namespace with the Kubernetes driver.
    container_runtime_sha256: Digest


class WorkerAttemptIntent(_WorkerRecord):
    """Gateway-issued identity retained before contacting the sandbox control plane."""

    project_id: UUID
    session_id: str
    attempt_id: UUID
    conversation_id: UUID
    image_digest: ImageDigest
    gateway_policy_sha256: Digest
    sandbox_policy_sha256: Digest
    input_manifest_sha256: Digest
    # The declared handling of the model route the attempt was launched for.
    model_data_handling: ModelDataHandling | None = None
    # Absent only in attempts recorded before launches retained it; never inferred later.
    control_plane: WorkerControlPlane | None = None

    @model_validator(mode="after")
    def _session_identity(self) -> Self:
        validate_session_id(self.session_id)
        return self


def gateway_policy_sha256(policy_profile: PolicyProfile) -> str:
    """Fingerprint the gateway policy a worker attempt is issued under and checked against."""
    policy = json.dumps(
        policy_profile.model_dump(mode="json"), sort_keys=True, separators=(",", ":")
    )
    return hashlib.sha256(policy.encode()).hexdigest()


_GatewayCapability = Annotated[
    str, Field(max_length=128, pattern=r"^openshell(?:\.[a-z0-9-]+){2,}$")
]


class WorkerGatewayReport(_WorkerRecord):
    """Sandbox gateway behavior reported to a trusted launcher, and its decision.

    A refused report omits what the gateway did not report unambiguously.
    """

    decision: Literal["accepted", "refused"]
    version: str | None = Field(default=None, min_length=1, max_length=128)
    driver: str | None = Field(default=None, min_length=1, max_length=128)
    capabilities: tuple[_GatewayCapability, ...] = Field(default=(), max_length=128)

    @model_validator(mode="after")
    def _accepted(self) -> Self:
        if self.decision == "accepted" and (self.version is None or self.driver is None):
            raise ValueError("an accepted gateway report requires its version and driver")
        return self


class WorkerRuntimeBinding(_WorkerRecord):
    """Runtime identity observed by the trusted launcher, never by the worker."""

    sandbox_id: Reference
    generation: Reference | None = None
    endpoint: AnyHttpUrl
    image_digest: ImageDigest
    sandbox_policy_sha256: Digest
    gateway: WorkerGatewayReport | None = None

    @model_validator(mode="after")
    def _origin(self) -> Self:
        url = self.endpoint
        if url.username or url.password or url.path != "/" or url.query or url.fragment:
            raise ValueError("worker endpoint must be a complete origin without credentials")
        if self.gateway is not None and self.gateway.decision != "accepted":
            raise ValueError("a runtime can be bound only through an accepted gateway")
        return self


class WorkerControlPlaneRemoval(_WorkerRecord):
    """A platform's statement that the infrastructure of earlier attempts no longer exists.

    A restore of the session's state into new infrastructure states it: every attempt
    prepared at or before the time the restored backup completed ran on infrastructure
    that the restore replaced. The deployment manifest carries it, never project content.
    """

    reason: Literal["restored-from-backup"]
    backup: str = Field(min_length=1, max_length=1024, pattern=r"^[A-Za-z0-9][A-Za-z0-9_./:-]*$")
    backup_completed_at: AwareDatetime


class WorkerRevocationEvidence(_WorkerRecord):
    """Reference to an outside observer's retained service-revocation evidence.

    With the outcome `control-plane-removed`, nothing observed the worker's absence: the
    platform stated that the attempt's infrastructure no longer exists, and the gateway on
    the control plane named here, which differs from the attempt's, recorded that statement.
    """

    attempt_id: UUID
    sandbox_id: Reference | None
    observer_id: Reference
    evidence_sha256: Digest
    outcome: Literal["revoked", "not-created", "control-plane-removed"]
    gateway: WorkerGatewayReport | None = None
    removal: WorkerControlPlaneRemoval | None = None
    control_plane: WorkerControlPlane | None = None

    @model_validator(mode="after")
    def _removal(self) -> Self:
        removed = self.outcome == "control-plane-removed"
        if removed != (self.removal is not None) or removed != (self.control_plane is not None):
            raise ValueError(
                "only a removed control plane is recorded with the platform statement and the "
                "recording control plane"
            )
        return self


class WorkerAttemptRecord(_WorkerRecord):
    """One complete lifecycle observation, containing no worker credential."""

    # Version 2 names the control plane and container runtime in the intent; version 1
    # records remain readable but cannot be reconciled against any infrastructure.
    schema_version: Literal["heartwood.worker-attempt.v1", "heartwood.worker-attempt.v2"] = (
        "heartwood.worker-attempt.v2"
    )
    phase: Literal["prepared", "active", "fenced", "revoked"]
    intent: WorkerAttemptIntent
    runtime: WorkerRuntimeBinding | None = None
    revocation: WorkerRevocationEvidence | None = None

    @model_validator(mode="after")
    def _binding(self) -> Self:
        if (self.schema_version == "heartwood.worker-attempt.v2") != (
            self.intent.control_plane is not None
        ):
            raise ValueError("only version 2 attempts identify their control plane")
        if self.phase == "prepared" and self.runtime is not None:
            raise ValueError("prepared attempts cannot claim an observed runtime")
        if self.phase == "active" and self.runtime is None:
            raise ValueError("active attempts require an observed runtime")
        if self.runtime is not None and (
            self.runtime.image_digest != self.intent.image_digest
            or self.runtime.sandbox_policy_sha256 != self.intent.sandbox_policy_sha256
        ):
            raise ValueError("runtime does not match the authorized image and policy")
        if (self.phase == "revoked") != (self.revocation is not None):
            raise ValueError("revocation evidence is required only for revoked attempts")
        if self.revocation is not None:
            evidence = self.revocation
            if evidence.attempt_id != self.intent.attempt_id:
                raise ValueError("revocation evidence belongs to another attempt")
            if evidence.outcome == "control-plane-removed":
                if self.intent.control_plane is None:
                    raise ValueError("only an attempt that names its control plane is removed")
                if evidence.control_plane == self.intent.control_plane:
                    raise ValueError("a removed control plane cannot record its own removal")
                if evidence.sandbox_id != (self.runtime.sandbox_id if self.runtime else None):
                    raise ValueError("revocation evidence belongs to another runtime")
            elif self.runtime is None:
                if (evidence.sandbox_id is None) != (evidence.outcome == "not-created"):
                    raise ValueError("revoked runtimes require an observed sandbox identity")
            elif evidence.sandbox_id != self.runtime.sandbox_id or evidence.outcome != "revoked":
                raise ValueError("revocation evidence belongs to another runtime")
        return self


def validate_worker_transition(
    previous: WorkerAttemptRecord | None, current: WorkerAttemptRecord
) -> None:
    """Reject lifecycle skips and changes to a retained execution identity."""
    if current.phase == "prepared":
        if previous is not None and previous.phase != "revoked":
            raise WorkerAttemptError("previous worker access has not been revoked")
        if previous is not None and (
            current.intent.project_id != previous.intent.project_id
            or current.intent.session_id != previous.intent.session_id
            or current.intent.conversation_id != previous.intent.conversation_id
        ):
            raise WorkerAttemptError("replacement changed the project, session, or conversation")
        return
    if (
        previous is None
        or current.intent != previous.intent
        or current.schema_version != previous.schema_version
    ):
        raise WorkerAttemptError("worker attempt identity changed")
    allowed = {"prepared": {"active", "fenced"}, "active": {"fenced"}, "fenced": {"revoked"}}
    if current.phase not in allowed.get(previous.phase, set()):
        raise WorkerAttemptError("worker attempt transition is not authorized")
    if previous.runtime is not None and current.runtime != previous.runtime:
        raise WorkerAttemptError("worker runtime identity changed")
    if previous.runtime is None and current.runtime is not None and current.phase != "active":
        raise WorkerAttemptError("worker runtime was not bound before fencing")


def _require_removal_covers(record: WorkerAttemptRecord, prepared: SessionEvent | None) -> None:
    """Accept a removed control plane only for an attempt prepared before the restored backup.

    The statement covers the infrastructure that ran attempts prepared at or before the
    time its backup completed. A later attempt ran on infrastructure the restore did not
    replace, so the statement is no evidence for it.
    """
    removal = record.revocation.removal if record.revocation else None
    if removal is None:
        return
    try:
        prepared_at = None if prepared is None else datetime.fromisoformat(prepared.occurred_at)
        covered = prepared_at is not None and prepared_at <= removal.backup_completed_at
    except (TypeError, ValueError):
        # A time without a zone cannot be compared with the statement.
        covered = False
    if not covered:
        raise WorkerControlPlaneError(
            "worker attempt was not prepared before the backup that the platform restored"
        )


def _reduce_worker_attempts(
    events: Sequence[SessionEvent],
) -> tuple[WorkerAttemptRecord | None, SessionEvent | None]:
    """Return the current attempt and the event that journaled its preparation."""
    current = None
    prepared = None
    attempts: set[UUID] = set()
    for event in events:
        if event.kind != EventKind.WORKER_ATTEMPT_RECORDED:
            continue
        candidate = WorkerAttemptRecord.model_validate(event.payload)
        if candidate.intent.session_id != event.session_id:
            raise WorkerAttemptError("worker attempt belongs to another session")
        if current is not None and candidate.intent.project_id != current.intent.project_id:
            raise WorkerAttemptError("worker attempt belongs to another project")
        validate_worker_transition(current, candidate)
        if candidate.phase == "prepared":
            if candidate.intent.attempt_id in attempts:
                raise WorkerAttemptError("worker attempt identity was reused")
            attempts.add(candidate.intent.attempt_id)
            prepared = event
        _require_removal_covers(candidate, prepared)
        current = candidate
    return current, prepared


def current_worker_attempt(events: Sequence[SessionEvent]) -> WorkerAttemptRecord | None:
    """Reduce verified journal events; replay itself grants no live capability."""
    return _reduce_worker_attempts(events)[0]


def validate_worker_record(events: Sequence[SessionEvent], record: WorkerAttemptRecord) -> None:
    """Reject a record that cannot follow the verified journal events.

    A removed control plane is refused with `WorkerControlPlaneError` for an attempt
    prepared after the restored backup.
    """
    current, prepared = _reduce_worker_attempts(events)
    validate_worker_transition(current, record)
    _require_removal_covers(record, prepared)


class WorkerAttemptLease:
    """Process-local admission backed by a retained binding and session writer ownership."""

    def __init__(self, record: WorkerAttemptRecord, *, owns_writer: Callable[[], bool]) -> None:
        """Create admission only after a trusted binding is durably recorded."""
        if record.phase != "active" or record.runtime is None or not owns_writer():
            raise WorkerAttemptError("worker admission requires an owned active binding")
        self._intent = record.intent
        self._runtime = record.runtime
        self._owns_writer = owns_writer
        self._fenced = False
        self._history_integrity_failed = False
        self._on_fenced: Callable[[], None] | None = None
        self._runtime_observer: Callable[[WorkerRuntimeBinding], None] | None = None
        self._runtime_observed: float | None = None
        self._lock = RLock()

    @property
    def intent(self) -> WorkerAttemptIntent:
        """Return the immutable identity retained before launch."""
        return self._intent

    @property
    def runtime(self) -> WorkerRuntimeBinding:
        """Return the immutable runtime observed by the launcher."""
        return self._runtime

    @property
    def active(self) -> bool:
        """Observe local admission; this does not attest that a remote runtime stopped."""
        with self._lock:
            return not self._fenced and self._owns_writer()

    def ensure_active(self) -> None:
        """Reject stale work before dispatch and again before admitting its result.

        Local fencing and writer ownership are checked on every call. The outside
        runtime observer is a control-plane request, so it runs without the lease lock,
        which fencing needs, and its passing result is reused for a short interval.
        """
        with self._lock:
            if not self.active:
                raise WorkerAttemptError("worker attempt admission is closed")
            observer, observed = self._runtime_observer, self._runtime_observed
        started = time.monotonic()
        if observer is None or (
            observed is not None and started - observed < _RUNTIME_OBSERVATION_SECONDS
        ):
            return
        try:
            observer(self._runtime)
        except Exception:
            self.fence()
            raise WorkerAttemptError("native runtime observation closed worker admission") from None
        with self._lock:
            if not self.active:
                raise WorkerAttemptError("worker attempt admission is closed")
            self._runtime_observed = started

    def require_runtime_observation(self, observer: Callable[[WorkerRuntimeBinding], None]) -> None:
        """Bind one outside runtime observer before admitting the worker connection."""
        with self._lock:
            if self._runtime_observer is not None:
                raise WorkerAttemptError("worker runtime observer cannot be replaced")
            if not self.active:
                raise WorkerAttemptError("worker attempt admission is closed")
            self._runtime_observer = observer
        self.ensure_active()

    @property
    def history_integrity_failed(self) -> bool:
        """Report a contradiction detected by the trusted worker reader."""
        with self._lock:
            return self._history_integrity_failed

    def fence(self, *, history_integrity_failed: bool = False) -> None:
        """Permanently close this capability without claiming infrastructure revocation."""
        with self._lock:
            notify = None if self._fenced else self._on_fenced
            self._fenced = True
            self._history_integrity_failed |= history_integrity_failed
        if notify is not None:
            notify()

    def on_fenced(self, notify: Callable[[], None]) -> None:
        """Tell the trusted launcher once that this capability closed.

        Fencing can run with or without session locks held, including before a fence is
        journaled, and on transport threads, but never under this lease's lock. The
        callback runs once, on the first fence, and must return without waiting for the
        control plane or for session state.
        """
        with self._lock:
            if self._on_fenced is not None:
                raise WorkerAttemptError("worker fencing observer cannot be replaced")
            self._on_fenced = notify
            fenced = self._fenced
        if fenced:
            notify()

    @contextmanager
    def admit_callback(self) -> Iterator[None]:
        """Serialize a bounded callback with fencing; never hold across worker I/O."""
        self.ensure_active()
        with self._lock:
            if not self.active:
                raise WorkerAttemptError("worker attempt admission is closed")
            yield
