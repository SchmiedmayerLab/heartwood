#!/usr/bin/env bash

# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

set -euo pipefail

draft_id="${1:?expected a draft release ID}"
[[ "${draft_id}" =~ ^[1-9][0-9]*$ ]]
# Compare the reviewed notes and uploads while allowing download counters to advance.
gh api "repos/${GITHUB_REPOSITORY}/releases/${draft_id}" |
  jq -ecS --argjson id "${draft_id}" --arg version "${RELEASE_VERSION}" \
    --arg commit "${GITHUB_SHA}" --argjson prerelease "${PRERELEASE}" '
    if .id != $id or .draft != true or .tag_name != $version
       or .target_commitish != $commit or .prerelease != $prerelease then
      error("release draft identity or classification changed")
    elif any(.assets[]; .state != "uploaded" or (.id | type != "number" or . <= 0 or floor != .)
             or (.digest | test("^sha256:[0-9a-f]{64}$") | not)) then
      error("release draft has an incomplete asset")
    else
      {id, name, body, assets: [.assets[] | {id, name, label, size, content_type, digest}] | sort_by(.id)}
    end'
