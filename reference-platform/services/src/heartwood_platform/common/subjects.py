# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""OpenID Connect subjects accepted by the platform services."""

from __future__ import annotations

import unicodedata
from typing import Annotated

from pydantic import AfterValidator, StringConstraints


def _plain_subject(value: str) -> str:
    if value.strip() != value or any(
        unicodedata.category(character) in {"Cc", "Cf", "Cs"} for character in value
    ):
        raise ValueError("a subject has no control or format characters or surrounding spaces")
    return value


# Any OpenID Connect subject, as the gateways accept it.
type Subject = Annotated[
    str, StringConstraints(min_length=1, max_length=255), AfterValidator(_plain_subject)
]
