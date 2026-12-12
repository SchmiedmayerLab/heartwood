# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""Write the JSON Schema of the administration document ``heartwood.platform-administration.v1``."""

from __future__ import annotations

import json
import sys

from heartwood.schemas.platform_administration import PlatformAdministration


def main() -> None:
    """Write a deterministic schema document to standard output."""
    json.dump(
        PlatformAdministration.model_json_schema(mode="serialization"),
        sys.stdout,
        sort_keys=True,
        separators=(",", ":"),
    )
    sys.stdout.write("\n")


if __name__ == "__main__":
    main()
