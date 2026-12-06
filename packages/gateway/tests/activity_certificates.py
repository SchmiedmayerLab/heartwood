# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""Synthetic activity authority, listener certificate and client certificates for tests."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from ipaddress import ip_address
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from heartwood.gateway._activity_settings import ActivityListenerDeployment

CLIENT_SUBJECT = "CN=heartwood-control,O=Synthetic Platform"


def _key_pem(key: ec.EllipticCurvePrivateKey) -> bytes:
    return key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )


@dataclass(frozen=True)
class _Authority:
    key: ec.EllipticCurvePrivateKey
    certificate: x509.Certificate

    @classmethod
    def create(cls, name: str) -> _Authority:
        key = ec.generate_private_key(ec.SECP256R1())
        subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
        now = datetime.now(UTC)
        certificate = (
            x509.CertificateBuilder()
            .subject_name(subject)
            .issuer_name(subject)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(minutes=1))
            .not_valid_after(now + timedelta(days=1))
            .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
            .add_extension(
                x509.KeyUsage(False, False, False, False, False, True, True, False, False),
                critical=True,
            )
            .add_extension(
                x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False
            )
            .sign(key, hashes.SHA256())
        )
        return cls(key, certificate)

    def issue(self, directory: Path, name: str, subject: x509.Name, *, server: bool) -> None:
        key = ec.generate_private_key(ec.SECP256R1())
        now = datetime.now(UTC)
        builder = (
            x509.CertificateBuilder()
            .subject_name(subject)
            .issuer_name(self.certificate.subject)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(minutes=1))
            .not_valid_after(now + timedelta(days=1))
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .add_extension(
                x509.ExtendedKeyUsage(
                    [ExtendedKeyUsageOID.SERVER_AUTH if server else ExtendedKeyUsageOID.CLIENT_AUTH]
                ),
                critical=False,
            )
            .add_extension(
                x509.AuthorityKeyIdentifier.from_issuer_public_key(self.key.public_key()),
                critical=False,
            )
        )
        if server:
            builder = builder.add_extension(
                x509.SubjectAlternativeName([x509.IPAddress(ip_address("127.0.0.1"))]),
                critical=False,
            )
        certificate = builder.sign(self.key, hashes.SHA256())
        (directory / f"{name}.crt").write_bytes(
            certificate.public_bytes(serialization.Encoding.PEM)
        )
        key_path = directory / f"{name}.key"
        key_path.write_bytes(_key_pem(key))
        key_path.chmod(0o600)

    def write(self, path: Path) -> Path:
        path.write_bytes(self.certificate.public_bytes(serialization.Encoding.PEM))
        return path


@dataclass(frozen=True)
class Credentials:
    directory: Path
    settings: ActivityListenerDeployment


def _subject(text: str) -> x509.Name:
    return x509.Name.from_rfc4514_string(text)


def activity_credentials(directory: Path) -> Credentials:
    """Write an activity authority, the listener's certificate and client certificates."""
    directory.mkdir(mode=0o700)
    authority = _Authority.create("Synthetic Activity CA")
    other = _Authority.create("Synthetic Other CA")
    authority.issue(directory, "listener", _subject("CN=heartwood-activity"), server=True)
    authority.issue(directory, "control", _subject(CLIENT_SUBJECT), server=False)
    authority.issue(
        directory, "other-subject", _subject("CN=heartwood-control,O=Other"), server=False
    )
    other.issue(directory, "other-authority", _subject(CLIENT_SUBJECT), server=False)
    settings = ActivityListenerDeployment(
        host="127.0.0.1",
        port=8444,
        certificate_file=directory / "listener.crt",
        key_file=directory / "listener.key",
        client_ca_file=authority.write(directory / "ca.crt"),
        client_subject=CLIENT_SUBJECT,
        reopen_after_seconds=30,
    )
    # Port 0 binds an ephemeral test port; the manifest requires a real one.
    return Credentials(directory, settings.model_copy(update={"port": 0}))
