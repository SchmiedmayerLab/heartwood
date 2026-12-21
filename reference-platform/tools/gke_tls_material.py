# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""Check the public TLS Secret of a GKE deployment in memory."""

from __future__ import annotations

import base64
import ssl
from collections.abc import Callable
from datetime import UTC, datetime
from itertools import pairwise
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from cryptography.hazmat.primitives.asymmetric.types import PrivateKeyTypes
    from cryptography.x509.verification import PolicyBuilder


def _dependencies() -> tuple[PolicyBuilder, Callable[[bytes, None], PrivateKeyTypes]]:
    # Other deployment commands run with only the standard library.
    try:
        import certifi
        from cryptography import x509
        from cryptography.hazmat.primitives.serialization import load_pem_private_key
        from cryptography.x509.verification import PolicyBuilder, Store

        # Load only certifi. Some legacy roots have nonpositive serial numbers,
        # which cryptography is dropping under RFC 5280.
        bundle = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        bundle.load_verify_locations(cadata=certifi.contents())
        roots = [
            x509.load_der_x509_certificate(der)
            for info, der in zip(bundle.get_ca_certs(), bundle.get_ca_certs(True), strict=True)
            if int(str(info["serialNumber"]), 16) > 0
        ]
        if not roots:
            raise ValueError
        return PolicyBuilder().store(Store(roots)), load_pem_private_key
    except (ImportError, OSError, ValueError, KeyError, TypeError, AttributeError):
        pass
    raise RuntimeError(
        "Public TLS validation requires cryptography and the certifi public CA bundle."
    )


def check_dependencies() -> None:
    """Check that TLS validation can run before the first certificate exists."""
    _dependencies()


def validity(data: dict[str, str], domain: str, *, stored: bool) -> tuple[datetime, datetime]:
    """Return the validated leaf's UTC issuance and expiration times."""
    policy, load_key = _dependencies()
    from cryptography import x509

    try:
        now = datetime.now(UTC)
        certificates = base64.b64decode(data["tls.crt"], validate=True)
        private = base64.b64decode(data["tls.key"], validate=True)
        chain = x509.load_pem_x509_certificates(certificates)
        # The PEM loaders ignore unrelated blocks, including keys in the public chain.
        if certificates.count(b"-----BEGIN ") != len(chain) or private.count(b"-----BEGIN ") != 1:
            raise ValueError
        key = load_key(private, None)
        leaf = chain[0]
        if key.public_key() != leaf.public_key():
            raise ValueError

        names = leaf.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
        expected = {domain, f"id.{domain}", f"*.sessions.{domain}"}
        if len(names) != len(expected) or set(names.get_values_for_type(x509.DNSName)) != expected:
            raise ValueError

        start, end = leaf.not_valid_before_utc, leaf.not_valid_after_utc
        if start > now or start >= end or (now >= end and not stored):
            raise ValueError
        when = now
        if now >= end:
            # An expired baseline must have had a valid path to a root still trusted today.
            when = max(cert.not_valid_before_utc for cert in chain)

        verifier = policy.time(when).build_server_verifier(x509.DNSName(domain))
        verifier.verify(leaf, chain[1:])
        # A trusted root can end the verified path before its cross-signed copy.
        # The supplied certificates must still form one ordered chain.
        if len(set(chain)) != len(chain):
            raise ValueError
        for child, issuer in pairwise(chain):
            child.verify_directly_issued_by(issuer)
        return start, end
    except Exception:
        # Discard parser diagnostics and their exception context before reporting failure.
        pass
    raise ValueError("Invalid public TLS material")


def validate(data: dict[str, str], domain: str, *, stored: bool = False) -> datetime:
    """Return UTC notBefore, allowing expired material only for stored comparisons."""
    start, _ = validity(data, domain, stored=stored)
    return start


def reusable(data: dict[str, str], domain: str) -> bool:
    """Check trust and return whether the certificate precedes its renewal window."""
    start, end = validity(data, domain, stored=True)
    return datetime.now(UTC) < end - (end - start) / 3
