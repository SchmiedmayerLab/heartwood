# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""Verify the GitHub release tag and print its annotated tag object SHA."""

from __future__ import annotations

import argparse
import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from verify_release_candidate import valid_semver


def _get_json(url: str, token: str) -> dict[str, Any]:
    request = urllib.request.Request(url, headers={"Accept": "application/vnd.github+json"})
    request.add_unredirected_header("Authorization", f"Bearer {token}")
    with urllib.request.urlopen(request, timeout=20) as response:
        if response.status != 200 or response.url != url:
            raise ValueError("unexpected GitHub API response")
        payload = json.load(response)
    if not isinstance(payload, dict):
        raise ValueError("expected a GitHub API object")
    return payload


def verify_release_tag(version: str, commit: str, *, allow_missing: bool = False) -> str | None:
    """Require a verified, annotated tag directly targeting the release commit."""
    if not valid_semver(version):
        raise ValueError("invalid release version")
    if re.fullmatch(r"[0-9a-f]{40}", commit) is None:
        raise ValueError("invalid release commit SHA")

    base = f"{os.environ['GITHUB_API_URL']}/repos/{os.environ['GITHUB_REPOSITORY']}/git"
    token = os.environ["GH_TOKEN"]
    ref_url = f"{base}/ref/tags/{urllib.parse.quote(version, safe='')}"
    try:
        ref = _get_json(ref_url, token)
    except urllib.error.HTTPError as error:
        if error.code != 404 or error.url != ref_url:
            raise
        if allow_missing:
            return None
        raise ValueError(f"release tag {version} is missing; push the signed tag first") from error

    match ref:
        case {"ref": name, "object": {"type": "tag", "sha": str() as tag_sha}} if (
            name == f"refs/tags/{version}" and re.fullmatch(r"[0-9a-f]{40}", tag_sha)
        ):
            pass
        case _:
            raise ValueError(f"release tag {version} must be an annotated tag")

    tag = _get_json(f"{base}/tags/{tag_sha}", token)
    match tag:
        case {
            "sha": sha,
            "tag": name,
            "object": {"type": "commit", "sha": target},
            "verification": {"verified": True},
        } if sha == tag_sha and name == version and target == commit:
            return tag_sha
        case _:
            raise ValueError(
                f"release tag {version} must have a GitHub-verified signature "
                f"and point directly to {commit}"
            )


def main() -> None:
    """Check the workflow version tag against its candidate commit."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--allow-missing", action="store_true")
    args = parser.parse_args()
    try:
        tag_sha = verify_release_tag(
            os.environ["RELEASE_VERSION"],
            os.environ["GITHUB_SHA"],
            allow_missing=args.allow_missing,
        )
    except (OSError, ValueError) as error:
        parser.exit(1, f"could not verify release tag: {error}\n")
    if tag_sha is not None:
        print(tag_sha)


if __name__ == "__main__":
    main()
