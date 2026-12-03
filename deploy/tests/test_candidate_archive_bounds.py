# This source file is part of the Heartwood open-source project
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
# SPDX-License-Identifier: MIT

from __future__ import annotations

import importlib.util
import io
import tarfile
from pathlib import Path
from types import ModuleType

import pytest


@pytest.fixture(params=["build-records-fixture", "build-worker-candidate"])
def builder(request: pytest.FixtureRequest) -> ModuleType:
    script = Path(__file__).resolve().parents[1] / f"{request.param}.py"
    spec = importlib.util.spec_from_file_location(script.stem, script)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _checkout(
    builder: ModuleType,
    tmp_path: Path,
    *,
    pax_comment: str = "",
    payload_pax: dict[str, str] | None = None,
    payload_type: bytes = tarfile.REGTYPE,
) -> Path:
    expected = tmp_path / "expected"
    expected.mkdir()
    (expected / "payload").write_bytes(b"x")
    archive = tmp_path / "source.tar.gz"
    with tarfile.open(
        archive, "w:gz", pax_headers={"comment": pax_comment} if pax_comment else None
    ) as bundle:
        root = tarfile.TarInfo("upstream")
        root.type = tarfile.DIRTYPE
        bundle.addfile(root)
        payload = tarfile.TarInfo("upstream/payload")
        payload.type = payload_type
        payload.size = 1
        payload.pax_headers = payload_pax or {}
        bundle.addfile(payload, io.BytesIO(b"x"))
    cache = tmp_path / "cache"
    cache.mkdir()
    staging = tmp_path / "staging"
    if hasattr(builder, "source_checkout"):
        source = {"url": archive.as_uri(), "tree_sha256": builder.tree_digest(expected)}
        return builder.source_checkout(source, staging, cache)[0]
    source = {"url": archive.as_uri(), "tree_sha256": builder._tree_digest(expected)}
    return builder._source(source, staging, cache=cache)


def test_ordinary_pax_archive_is_accepted(builder: ModuleType, tmp_path: Path) -> None:
    checkout = _checkout(
        builder, tmp_path, pax_comment="Synthetic fixture", payload_pax={"size": "1"}
    )
    assert (checkout / "payload").read_bytes() == b"x"


def test_tar_metadata_is_bounded_independently_of_content(
    builder: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    limit_name = (
        "MAX_METADATA_BYTES" if hasattr(builder, "source_checkout") else "_MAX_METADATA_BYTES"
    )
    monkeypatch.setattr(builder, limit_name, 128)
    with pytest.raises(ValueError, match=r"unsafe|unreadable") as failure:
        _checkout(builder, tmp_path, pax_comment="Synthetic metadata " * 16)
    assert isinstance(failure.value.__cause__, tarfile.ReadError)
    assert str(failure.value.__cause__) == "Tar metadata exceeds its size limit"


@pytest.mark.parametrize(
    ("size_field", "payload_type"),
    [
        pytest.param(b"\xff" * 12, tarfile.REGTYPE, id="negative-base256"),
        pytest.param(b"0000000000-1", tarfile.REGTYPE, id="signed-octal"),
        pytest.param(b"00000000_01\0", tarfile.REGTYPE, id="underscore-octal"),
        pytest.param(b"00000000008\0", tarfile.REGTYPE, id="non-octal-digit"),
        pytest.param(b"\0" * 12, tarfile.REGTYPE, id="missing"),
        pytest.param(b"\0" * 12, tarfile.CONTTYPE, id="missing-contiguous"),
    ],
)
def test_later_invalid_size_is_refused_at_header_admission(
    builder: ModuleType,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    size_field: bytes,
    payload_type: bytes,
) -> None:
    validate_header = builder._SourceTarInfo._validate_header

    def validate_size(buf: bytes) -> None:
        # Exercise the parser hook with an ordinary archive and substitute only at validation.
        if buf.startswith(b"upstream/payload\0"):
            buf = buf[:124] + size_field + buf[136:]
        validate_header(buf)

    monkeypatch.setattr(builder._SourceTarInfo, "_validate_header", staticmethod(validate_size))
    with pytest.raises(ValueError, match=r"unsafe|unreadable") as failure:
        _checkout(builder, tmp_path, payload_type=payload_type)
    assert isinstance(failure.value.__cause__, tarfile.ReadError)
    assert str(failure.value.__cause__).endswith("tar member size")
    root = tmp_path / "staging/upstream"
    assert root.is_dir()
    assert list(root.iterdir()) == []


@pytest.mark.parametrize(
    "size_field", [b"      1 \0\0\0\0", b"\x80" + b"\0" * 10 + b"\x01"], ids=["octal", "base256"]
)
def test_padded_octal_and_positive_base256_are_accepted(
    builder: ModuleType, size_field: bytes
) -> None:
    header = bytearray(tarfile.TarInfo("payload").tobuf())
    header[124:136] = size_field
    header[148:156] = b" " * 8
    header[148:156] = f"{sum(header):06o}\0 ".encode("ascii")
    assert builder._SourceTarInfo.frombuf(bytes(header), "utf-8", "strict").size == 1


@pytest.mark.parametrize("size", ["-1", "invalid", "0_1"])
def test_invalid_pax_size_is_refused(builder: ModuleType, tmp_path: Path, size: str) -> None:
    with pytest.raises(ValueError, match=r"unsafe|unreadable") as failure:
        _checkout(builder, tmp_path, payload_pax={"size": size})
    assert isinstance(failure.value.__cause__, tarfile.ReadError)
    assert str(failure.value.__cause__).endswith("PAX member size")
    assert not (tmp_path / "staging/upstream/payload").exists()


@pytest.mark.parametrize(
    ("decoder", "payload_type", "payload_pax"),
    [
        ("_proc_sparse", tarfile.GNUTYPE_SPARSE, None),
        ("_proc_gnusparse_00", tarfile.REGTYPE, {"GNU.sparse.size": "1"}),
        ("_proc_gnusparse_01", tarfile.REGTYPE, {"GNU.sparse.map": "0,1"}),
        ("_proc_gnusparse_10", tarfile.REGTYPE, {"GNU.sparse.major": "1", "GNU.sparse.minor": "0"}),
    ],
    ids=["gnu", "pax-0.0", "pax-0.1", "pax-1.0"],
)
def test_sparse_members_are_refused_before_decoding(
    builder: ModuleType,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    decoder: str,
    payload_type: bytes,
    payload_pax: dict[str, str] | None,
) -> None:
    def must_not_decode(*_args: object) -> None:
        pytest.fail("tarfile entered a sparse decoder")

    monkeypatch.setattr(tarfile.TarInfo, decoder, must_not_decode)
    with pytest.raises(ValueError, match=r"unsafe|unreadable") as failure:
        _checkout(builder, tmp_path, payload_type=payload_type, payload_pax=payload_pax)
    assert isinstance(failure.value.__cause__, tarfile.ReadError)
    assert str(failure.value.__cause__) == "Sparse tar members are unsupported"
    assert not (tmp_path / "staging/upstream/payload").exists()


@pytest.mark.parametrize("case", ["extended-header", "padding"])
def test_decompressed_limit_covers_header_reads_and_padding_seeks(
    builder: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    limit_name = "MAX_TAR_BYTES" if hasattr(builder, "source_checkout") else "_MAX_TAR_BYTES"
    limit = 2 * tarfile.BLOCKSIZE
    # Two blocks fit the root and file headers. With one extra byte, only the file data fits.
    monkeypatch.setattr(builder, limit_name, limit if case == "extended-header" else limit + 1)

    with pytest.raises(ValueError, match=r"unsafe|unreadable") as failure:
        _checkout(builder, tmp_path, pax_comment="x" * limit if case == "extended-header" else "")
    assert isinstance(failure.value.__cause__, tarfile.ReadError)
    if case == "extended-header":
        assert "Decompressed tar stream exceeds its size limit" in str(failure.value.__cause__)
        assert list((tmp_path / "staging").iterdir()) == []
    else:
        assert "Invalid seek in bounded tar stream" in str(failure.value.__cause__)
