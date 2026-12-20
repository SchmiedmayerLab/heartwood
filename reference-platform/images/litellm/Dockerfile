# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

# The source overlay applies to this exact non-root release.
FROM ghcr.io/berriai/litellm-non_root:v1.110.0@sha256:825dc1814bbdb30f8800ea5f5b8f405a265747c6f3feeb765f28dbcc60049196

USER root
RUN --mount=type=bind,source=.,target=/patch,ro \
    /app/.venv/bin/python -B /patch/apply_patches.py && \
    /app/.venv/bin/python -B /patch/check_model_connections.py
USER 65534:65534
