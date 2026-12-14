# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""Write the terminal rendering of every accepted view fixture, for the browser's tests.

The browser compares the numbers, table cells and shares it shows with these lines. Run
with ``--check`` to fail when the file is not current.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from heartwood.cli._views import view_lines
from heartwood.schemas.views import ViewRecord

_VIEWS = Path(__file__).resolve().parents[3] / "fixtures" / "synthetic" / "views"
OUTPUT = _VIEWS / "terminal-lines.json"
# Wide enough that no framed line wraps, so each line is one component's text.
_WIDTH = 1000


def rendered() -> str:
    """Return the file content: each fixture's lines by its name, without frame marks."""
    lines = {
        path.stem: list(view_lines(ViewRecord.model_validate_json(path.read_text()), width=_WIDTH))
        for path in sorted((_VIEWS / "accepted").glob("*.json"))
    }
    return json.dumps(lines, ensure_ascii=False, indent=2) + "\n"


def main() -> None:
    """Write the file, or with ``--check`` exit with status 1 when it is stale."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="Fail when the file is stale")
    arguments = parser.parse_args()
    content = rendered()
    if arguments.check:
        current = OUTPUT.read_text() if OUTPUT.exists() else ""
        if current != content:
            sys.exit(f"{OUTPUT} is stale; run {Path(__file__).name}")
        return
    OUTPUT.write_text(content)


if __name__ == "__main__":
    main()
