# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""Operating system storage for platform CLI refresh credentials."""

from __future__ import annotations

import hashlib
import json
import sys
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from functools import partial
from pathlib import Path
from typing import cast

from heartwood.gateway._credentials import KeyringBackend
from heartwood.persistence import DurableFileError, native_file_lock

_SERVICE = "org.heartwood.platform"
_UNAVAILABLE = "the operating system credential store is unavailable or locked"


class PlatformCredentialError(RuntimeError):
    """A safe description of a local credential or locking failure."""


class PlatformCredentials:
    """One local sign-in for a console, issuer, public client and scope."""

    def __init__(self, backend: KeyringBackend, account: str) -> None:
        self._backend = backend
        self._account = account

    def load(self) -> str | None:
        """Read the refresh credential, if present."""
        return _store_call(partial(self._backend.get_password, _SERVICE, self._account))

    def save(self, refresh_token: str) -> None:
        """Save a new or rotated refresh credential."""
        _store_call(
            partial(self._backend.set_password, _SERVICE, self._account, refresh_token),
            f"{_UNAVAILABLE}; if the entry was lost, the next command starts a new device sign-in",
        )

    def delete(self) -> None:
        """Remove the refresh credential. An empty slot is already signed out."""
        if self.load() is not None:
            _store_call(partial(self._backend.delete_password, _SERVICE, self._account))


def _store_call[T](operation: Callable[[], T], message: str = _UNAVAILABLE) -> T:
    try:
        return operation()
    except Exception:
        # Backend exceptions can contain credentials, including in their traceback.
        pass
    raise PlatformCredentialError(message)


def _system_backend() -> KeyringBackend:
    # Bypass keyring's configurable discovery, including third-party and file backends.
    if sys.platform == "darwin":
        from keyring.backends.macOS import Keyring
    elif sys.platform == "linux":
        from keyring.backends.SecretService import Keyring
    else:
        raise PlatformCredentialError(_UNAVAILABLE)
    create_backend = cast(Callable[[], KeyringBackend], Keyring)
    backend = create_backend()
    if backend.priority <= 0:
        raise PlatformCredentialError(_UNAVAILABLE)
    return backend


def _lock_dir() -> Path:
    return Path.home() / ".local" / "state" / "heartwood" / "platform-sign-ins"


@contextmanager
def platform_credentials(
    console: str, issuer: str, client_id: str, scopes: tuple[str, ...]
) -> Iterator[PlatformCredentials]:
    """Serialize refresh, replacement and sign-out for one slot across CLI processes."""
    account = hashlib.sha256(json.dumps([console, issuer, client_id, scopes]).encode()).hexdigest()
    backend = _store_call(_system_backend)
    with ExitStack() as stack:
        # The native lock carries only the slot hash. Hold it through the grant and save,
        # so another command cannot reuse a rotated token or undo a completed sign-out.
        try:
            stack.enter_context(
                native_file_lock(_lock_dir() / f"{account}.lock", timeout=0, reentrant=False)
            )
        except (OSError, RuntimeError, DurableFileError):
            raise PlatformCredentialError(
                "the platform sign-in lock is unavailable; retry after other commands finish"
            ) from None
        yield PlatformCredentials(backend, account)
