# syntax=docker/dockerfile:1.7
# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

# The platform console's page, built from the web interface package as for the gateway image.
FROM --platform=$BUILDPLATFORM node:24-trixie-slim@sha256:8ec5d7557396cfe32d21c3f9c13072355ceab22b584578ca4bb28af31120cffe AS webui-build

WORKDIR /src/packages/webui
COPY packages/webui/package.json packages/webui/package-lock.json packages/webui/.npmrc ./
RUN --mount=type=cache,target=/root/.npm \
    npm ci --no-audit --fund=false
COPY packages/webui ./
RUN npm run build:console

# publish_images.py build-services supplies the verified gateway candidate CLI.
FROM ghcr.io/astral-sh/uv:0.13.7-python3.12-trixie-slim@sha256:d4a752dd52f42e0c508bb0b6a912f15922bb32e42f66af30671c3fdc0d759f21

ENV UV_PROJECT_ENVIRONMENT=/opt/heartwood-platform/.venv \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never

# The paths keep the layout of the repository, so the locked path of heartwood-schemas resolves.
WORKDIR /opt/heartwood-platform/reference-platform/services
COPY packages/schemas /opt/heartwood-platform/packages/schemas
COPY reference-platform/services/pyproject.toml reference-platform/services/uv.lock \
     reference-platform/services/.python-version ./
COPY reference-platform/services/src ./src
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --no-editable

COPY reference-platform/tools/gke_tls_material.py reference-platform/tools/gke_tls_store.py \
     reference-platform/tools/gke_tls_renew.py /opt/heartwood-platform/tools/

# The console's page and its assets, which hold no data and need no sign-in.
COPY --from=webui-build /src/packages/webui/dist-console /opt/heartwood-platform/console

ARG OPENSHELL_CLI_SHA256
COPY --from=openshell-cli --chmod=0555 /openshell /usr/local/bin/openshell
RUN echo "${OPENSHELL_CLI_SHA256}  /usr/local/bin/openshell" | sha256sum --check --strict \
    && openshell provider update --help | grep -q -- '--expected-resource-version'

USER 65532:65532
ENTRYPOINT ["/opt/heartwood-platform/.venv/bin/python", "-I", "-m"]
CMD ["heartwood_platform.control", "/etc/heartwood-control/configuration.json"]
