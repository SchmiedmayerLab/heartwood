#!/usr/bin/env bash

# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

set -euo pipefail

# The release-by-tag endpoint only serves published releases. List releases to include drafts.
gh api --paginate --slurp "repos/${GITHUB_REPOSITORY}/releases?per_page=100" |
  jq -ers --arg version "${RELEASE_VERSION}" --arg commit "${GITHUB_SHA}" '
    if length != 1 or (.[0] | type != "array" or length == 0 or any(.[]; type != "array")) then
      error("unexpected GitHub release list")
    else
      [.[0][][] | select(.tag_name == $version)] |
      if length == 0 then ""
      elif length != 1 then error("multiple releases match \($version)")
      else
        .[0] |
        if .draft != true then error("release \($version) is not a draft")
        elif .target_commitish != $commit then error("existing draft targets a different commit")
        elif (.id | type != "number" or . <= 0 or floor != .) then error("invalid draft release ID")
        else .id
        end
      end
    end
  '
