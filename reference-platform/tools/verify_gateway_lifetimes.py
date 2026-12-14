# This source file is part of the Heartwood open-source project
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
# SPDX-License-Identifier: MIT

"""Require a complete, passing JUnit report for the release lifetime tests."""

import argparse
import math
import xml.etree.ElementTree as ET
from pathlib import Path

STREAM = "test_event_streams_stay_open_through_the_route"
TURN = "test_a_long_agent_turn_without_browser_traffic_is_not_stopped"


def verify(report: Path) -> None:
    """Check both cases and the monotonic observation each recorded."""
    root = ET.parse(report).getroot()
    (suite,) = root.findall("testsuite")
    cases = suite.findall("testcase")
    if (
        suite.get("tests") != "2"
        or any(suite.get(count) != "0" for count in ("errors", "failures", "skipped"))
        or [case.get("name") for case in cases] != [STREAM, TURN]
        or any(
            case.get("classname") != "tests.cluster.test_gateway_lifetimes"
            or any(case.find(outcome) is not None for outcome in ("error", "failure", "skipped"))
            for case in cases
        )
    ):
        raise ValueError("expected two successful gateway lifetime tests")

    for case, minimum in zip(cases, (1800, 7200), strict=True):
        properties = case.findall("./properties/property[@name='monotonic_seconds']")
        if len(properties) != 1 or "value" not in properties[0].attrib:
            raise ValueError(
                f"missing or ambiguous gateway lifetime measurement for {case.get('name')}"
            )
        duration = float(properties[0].attrib["value"])
        if not math.isfinite(duration) or duration < minimum:
            raise ValueError(f"gateway lifetime measurement is shorter than {minimum} seconds")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("report", type=Path)
    verify(parser.parse_args().report)
