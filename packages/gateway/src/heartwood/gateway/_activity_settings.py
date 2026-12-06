# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""Deployment settings of the platform's activity listener."""

from __future__ import annotations

import ssl
from pathlib import Path
from typing import Annotated

from cryptography import x509
from pydantic import BaseModel, ConfigDict, Field, field_validator


class ActivityListenerDeployment(BaseModel):
    """The manifest's ``[activity_listener]`` table."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    host: str = Field(min_length=1, max_length=255)
    port: Annotated[int, Field(ge=1, le=65535)]
    certificate_file: Path
    key_file: Path
    client_ca_file: Path
    client_subject: str = Field(min_length=1, max_length=1024)
    reopen_after_seconds: Annotated[int, Field(ge=1, le=3600)] = 120

    @field_validator("certificate_file", "key_file", "client_ca_file")
    @classmethod
    def _absolute(cls, path: Path) -> Path:
        if not path.is_absolute():
            raise ValueError("listener files are absolute paths")
        return path

    @field_validator("client_subject")
    @classmethod
    def _subject(cls, subject: str) -> str:
        try:
            name = x509.Name.from_rfc4514_string(subject)
        except ValueError:
            raise ValueError("client_subject is not an RFC 4514 distinguished name") from None
        if not name.rdns:
            raise ValueError("client_subject names at least one attribute")
        return subject

    @property
    def expected_subject(self) -> x509.Name:
        """Return the client subject as a parsed distinguished name."""
        return x509.Name.from_rfc4514_string(self.client_subject)

    def server_context(self) -> ssl.SSLContext:
        """Return a TLS 1.3 context that requires a client certificate from the authority."""
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.minimum_version = ssl.TLSVersion.TLSv1_3
        context.verify_mode = ssl.CERT_REQUIRED
        # Without session tickets, every connection verifies the client certificate again.
        context.num_tickets = 0
        context.load_cert_chain(self.certificate_file, self.key_file)
        context.load_verify_locations(cafile=self.client_ca_file)
        return context
