# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""The control service's activity client against a local listener with mutual TLS."""

from __future__ import annotations

import ssl
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
from heartwood_platform.control.__main__ import ActivityClientSettings, _activity_client
from heartwood_platform.control.idle import ActivityClient, ActivityUnavailableError

from heartwood.schemas.gateway_activity import GatewayActivity

_NOW = datetime.now(UTC)
_REPORT = GatewayActivity.model_validate(
    {
        "observed_at": _NOW,
        "admission": "open",
        "last_command_at": None,
        "commands": 0,
        "running_turns": 0,
        "open_reviews": 0,
        "oldest_review_age_seconds": None,
        "outside_operations": {"submitting": 0, "unknown": 0},
        "model_transfers": 0,
        "client_connections": 0,
        "idle_seconds": 7,
    }
).model_dump_json()


class Authority:
    """A throwaway CA that signs server and client certificates."""

    def __init__(self, name: str) -> None:
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
        self.certificate = (
            x509.CertificateBuilder()
            .subject_name(self.name)
            .issuer_name(self.name)
            .public_key(self.key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(_NOW - timedelta(days=1))
            .not_valid_after(_NOW + timedelta(days=1))
            .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
            .sign(self.key, hashes.SHA256())
        )

    def write(self, path: Path) -> Path:
        path.write_bytes(self.certificate.public_bytes(serialization.Encoding.PEM))
        return path

    def issue(self, directory: Path, stem: str, subject: x509.Name, *, server: str | None) -> Path:
        """Write a certificate and key, for a server name or as a client."""
        key = ec.generate_private_key(ec.SECP256R1())
        builder = (
            x509.CertificateBuilder()
            .subject_name(subject)
            .issuer_name(self.name)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(_NOW - timedelta(days=1))
            .not_valid_after(_NOW + timedelta(days=1))
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        )
        if server is None:
            builder = builder.add_extension(
                x509.ExtendedKeyUsage([ExtendedKeyUsageOID.CLIENT_AUTH]), critical=False
            )
        else:
            builder = builder.add_extension(
                x509.SubjectAlternativeName([x509.DNSName(server)]), critical=False
            ).add_extension(
                x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False
            )
        certificate = builder.sign(self.key, hashes.SHA256())
        (directory / f"{stem}.crt").write_bytes(
            certificate.public_bytes(serialization.Encoding.PEM)
        )
        (directory / f"{stem}.key").write_bytes(
            key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            )
        )
        return directory / stem


_CLIENT = x509.Name(
    [
        x509.NameAttribute(NameOID.ORGANIZATION_NAME, "Heartwood"),
        x509.NameAttribute(NameOID.COMMON_NAME, "heartwood-control"),
    ]
)


class Listener:
    """A TLS 1.3 server that requires a client certificate and records its subject."""

    def __init__(self, certificate: Path, client_ca: Path) -> None:
        self.subjects: list[x509.Name] = []
        recorded = self.subjects

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                assert isinstance(self.connection, ssl.SSLSocket)
                peer = self.connection.getpeercert(binary_form=True)
                assert peer is not None
                recorded.append(x509.load_der_x509_certificate(peer).subject)
                body = _REPORT.encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_: object) -> None:
                pass

        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.minimum_version = ssl.TLSVersion.TLSv1_3
        context.verify_mode = ssl.CERT_REQUIRED
        context.load_cert_chain(f"{certificate}.crt", f"{certificate}.key")
        context.load_verify_locations(cafile=client_ca)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.socket = context.wrap_socket(self.server.socket, server_side=True)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def authority() -> Authority:
    return Authority("Synthetic Platform CA")


@contextmanager
def _listener(tmp_path: Path, authority: Authority, name: str) -> Iterator[Listener]:
    server = authority.issue(
        tmp_path,
        "server",
        x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)]),
        server=name,
    )
    listener = Listener(server, authority.write(tmp_path / "client-ca.crt"))
    try:
        yield listener
    finally:
        listener.close()


def _client(
    tmp_path: Path, authority: Authority, trusted: Path, port: int
) -> tuple[ActivityClient, ActivityClientSettings]:
    client = authority.issue(tmp_path, "client", _CLIENT, server=None)
    settings = ActivityClientSettings(
        certificate_file=Path(f"{client}.crt"),
        key_file=Path(f"{client}.key"),
        ca_file=tmp_path / "client-ca.crt",
    )
    return (
        ActivityClient(_activity_client(settings, trusted), lambda _: "localhost", port),
        settings,
    )


def test_the_client_presents_its_certificate_whose_subject_the_gateway_expects(
    tmp_path: Path, authority: Authority
) -> None:
    with _listener(tmp_path, authority, "localhost") as listener:
        client, settings = _client(
            tmp_path, authority, authority.write(tmp_path / "ca.crt"), listener.port
        )
        assert client.activity("abc").idle_seconds == 7
        assert listener.subjects == [_CLIENT]
        # The gateway parses the configured subject and compares it with the certificate's.
        assert x509.Name.from_rfc4514_string(settings.subject()) == _CLIENT


def test_a_server_certificate_for_another_name_is_refused(
    tmp_path: Path, authority: Authority
) -> None:
    with _listener(tmp_path, authority, "hw-gw-other.test") as listener:
        client, _ = _client(
            tmp_path, authority, authority.write(tmp_path / "ca.crt"), listener.port
        )
        with pytest.raises(ActivityUnavailableError):
            client.activity("abc")
        assert listener.subjects == []


def test_a_server_certificate_of_a_foreign_authority_is_refused(
    tmp_path: Path, authority: Authority
) -> None:
    with _listener(tmp_path, authority, "localhost") as listener:
        foreign = Authority("Foreign CA").write(tmp_path / "foreign.crt")
        client, _ = _client(tmp_path, authority, foreign, listener.port)
        with pytest.raises(ActivityUnavailableError):
            client.activity("abc")
        assert listener.subjects == []
