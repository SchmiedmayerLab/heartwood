# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""Exercise public TLS Secret validation with an in-memory certificate chain."""

from __future__ import annotations

import base64
import ssl
import sys
from datetime import UTC, datetime, timedelta
from unittest.mock import Mock

import certifi
import gke_tls_material
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

_DOMAIN = "dev.example.test"
_NAMES = [x509.DNSName(name) for name in (f"id.{_DOMAIN}", _DOMAIN, f"*.sessions.{_DOMAIN}")]
_NOW = datetime(2026, 12, 19, tzinfo=UTC)
_DAY = timedelta(days=1)
_PEM = serialization.Encoding.PEM
_ERROR = "^Invalid public TLS material$"


def _certificate(
    name: str,
    key: ec.EllipticCurvePrivateKey,
    issuer: str,
    signer: ec.EllipticCurvePrivateKey,
    start: datetime,
    end: datetime,
    names: list[x509.GeneralName] | None = None,
) -> x509.Certificate:
    ca = names is None
    builder = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)]))
        .issuer_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, issuer)]))
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(start)
        .not_valid_after(end)
        .add_extension(x509.BasicConstraints(ca=ca, path_length=None), critical=True)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(signer.public_key()), critical=False
        )
        .add_extension(
            x509.KeyUsage(True, False, False, False, False, ca, ca, False, False), critical=True
        )
    )
    if names is not None:
        builder = builder.add_extension(x509.SubjectAlternativeName(names), critical=False)
        builder = builder.add_extension(
            x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False
        )
    return builder.sign(signer, hashes.SHA256())


@pytest.fixture
def root(monkeypatch: pytest.MonkeyPatch) -> ec.EllipticCurvePrivateKey:
    key = ec.generate_private_key(ec.SECP256R1())
    cert = _certificate("Root", key, "Root", key, _NOW - 365 * _DAY, _NOW + 365 * _DAY)

    monkeypatch.setattr(certifi, "contents", lambda: cert.public_bytes(_PEM).decode())
    monkeypatch.setattr(gke_tls_material, "datetime", Mock(now=lambda tz: _NOW.astimezone(tz)))
    return key


def _secret(
    root: ec.EllipticCurvePrivateKey,
    *,
    start: datetime = _NOW - _DAY,
    names: list[x509.GeneralName] | None = None,
    include_issuer: bool = True,
    issuer_end: datetime = _NOW + 180 * _DAY,
) -> dict[str, str]:
    issuer = ec.generate_private_key(ec.SECP256R1())
    intermediate = _certificate("Issuer", issuer, "Root", root, _NOW - 180 * _DAY, issuer_end)
    key = ec.generate_private_key(ec.SECP256R1())
    leaf = _certificate(
        _DOMAIN,
        key,
        "Issuer",
        issuer,
        start,
        start + 90 * _DAY,
        list(_NAMES) if names is None else names,
    )
    chain = leaf.public_bytes(_PEM)
    if include_issuer:
        chain += intermediate.public_bytes(_PEM)
    private = key.private_bytes(
        _PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    )
    return {
        "tls.crt": base64.b64encode(chain).decode(),
        "tls.key": base64.b64encode(private).decode(),
    }


@pytest.mark.parametrize(
    ("age", "expected"),
    [
        (timedelta(0), True),
        (60 * _DAY - timedelta(seconds=1), True),
        (60 * _DAY, False),
        (89 * _DAY, False),
    ],
)
def test_renewal_window(root: ec.EllipticCurvePrivateKey, age: timedelta, expected: bool) -> None:
    data = _secret(root, start=_NOW - age)
    assert gke_tls_material.validate(data, _DOMAIN) == _NOW - age
    assert gke_tls_material.reusable(data, _DOMAIN) is expected


def test_expired_baseline_with_expired_issuer(root: ec.EllipticCurvePrivateKey) -> None:
    start = _NOW - 100 * _DAY
    data = _secret(root, start=start, issuer_end=_NOW - 20 * _DAY)
    with pytest.raises(ValueError, match=_ERROR):
        gke_tls_material.validate(data, _DOMAIN)
    assert gke_tls_material.validate(data, _DOMAIN, stored=True) == start
    assert not gke_tls_material.reusable(data, _DOMAIN)


def _reject(data: dict[str, str]) -> None:
    with pytest.raises(ValueError, match=_ERROR) as error:
        gke_tls_material.validate(data, _DOMAIN)
    assert error.value.__context__ is None
    with pytest.raises(ValueError, match=_ERROR):
        gke_tls_material.validate(data, _DOMAIN, stored=True)
    with pytest.raises(ValueError, match=_ERROR):
        gke_tls_material.reusable(data, _DOMAIN)


def test_invalid_chain_or_dates(root: ec.EllipticCurvePrivateKey) -> None:
    untrusted = ec.generate_private_key(ec.SECP256R1())
    _reject(_secret(untrusted))
    _reject(_secret(untrusted, start=_NOW - 100 * _DAY))
    _reject(_secret(root, include_issuer=False))
    _reject(_secret(root, start=_NOW + _DAY))
    _reject(_secret(root, issuer_end=_NOW - timedelta(hours=1)))
    _reject(_secret(root, start=_NOW - 100 * _DAY, issuer_end=_NOW - 110 * _DAY))


def test_operator_trust_does_not_authorize_staging(
    root: ec.EllipticCurvePrivateKey, monkeypatch: pytest.MonkeyPatch
) -> None:
    staging = ec.generate_private_key(ec.SECP256R1())
    cert = _certificate("Root", staging, "Root", staging, _NOW - _DAY, _NOW + 90 * _DAY)

    def local_roots(context: ssl.SSLContext) -> None:
        context.load_verify_locations(cadata=cert.public_bytes(_PEM).decode())

    monkeypatch.setattr(ssl.SSLContext, "load_default_certs", local_roots)
    assert gke_tls_material.reusable(_secret(root), _DOMAIN)
    _reject(_secret(staging))


@pytest.mark.filterwarnings("error")
def test_preflight_with_public_bundle() -> None:
    gke_tls_material.check_dependencies()


@pytest.mark.parametrize("contents", ["", "invalid CA bundle"])
def test_unusable_trust_bundle(monkeypatch: pytest.MonkeyPatch, contents: str) -> None:
    monkeypatch.setattr(certifi, "contents", lambda: contents)
    with pytest.raises(RuntimeError, match="certifi") as failure:
        gke_tls_material.check_dependencies()
    assert failure.value.__context__ is None


@pytest.mark.parametrize("missing", ["certifi", "cryptography"])
def test_missing_dependency(
    root: ec.EllipticCurvePrivateKey, monkeypatch: pytest.MonkeyPatch, missing: str
) -> None:
    data = _secret(root)
    monkeypatch.setitem(sys.modules, missing, None)
    with pytest.raises(RuntimeError, match=missing):
        gke_tls_material.check_dependencies()
    with pytest.raises(RuntimeError, match=missing):
        gke_tls_material.validate(data, _DOMAIN)


def test_shorter_trusted_path_with_cross_signed_root(root: ec.EllipticCurvePrivateKey) -> None:
    other = ec.generate_private_key(ec.SECP256R1())
    cross = _certificate("Root", root, "Other", other, _NOW - 180 * _DAY, _NOW + 180 * _DAY)
    anchor = _certificate("Other", other, "Other", other, _NOW - 365 * _DAY, _NOW + 365 * _DAY)
    data = _secret(root)
    chain = base64.b64decode(data["tls.crt"])
    # An unrelated certificate cannot follow the issuer.
    _reject({**data, "tls.crt": base64.b64encode(chain + anchor.public_bytes(_PEM)).decode()})
    chain += cross.public_bytes(_PEM) + anchor.public_bytes(_PEM)
    data["tls.crt"] = base64.b64encode(chain).decode()
    assert gke_tls_material.reusable(data, _DOMAIN)


@pytest.mark.parametrize(
    "names",
    [
        _NAMES[:-1],
        [*_NAMES[:2], x509.DNSName(f"host.sessions.{_DOMAIN}")],
        [*_NAMES, x509.DNSName("other.example.test")],
        [*_NAMES, _NAMES[0]],
        [*_NAMES, x509.UniformResourceIdentifier("https://example.test")],
    ],
)
def test_exact_names(root: ec.EllipticCurvePrivateKey, names: list[x509.GeneralName]) -> None:
    _reject(_secret(root, names=names))


def test_invalid_secret(root: ec.EllipticCurvePrivateKey) -> None:
    data = _secret(root)
    _reject({})
    _reject({**data, "tls.key": _secret(root)["tls.key"]})
    for field in ("tls.crt", "tls.key"):
        _reject({**data, field: "!" + data[field]})
        _reject({**data, field: base64.b64encode(b"private diagnostic").decode()})


@pytest.mark.parametrize(
    ("field", "extra"), [("tls.key", "tls.key"), ("tls.crt", "tls.key"), ("tls.crt", "tls.crt")]
)
def test_extra_pem_blocks(root: ec.EllipticCurvePrivateKey, field: str, extra: str) -> None:
    data = _secret(root)
    combined = base64.b64decode(data[field]) + base64.b64decode(data[extra])
    _reject({**data, field: base64.b64encode(combined).decode()})
