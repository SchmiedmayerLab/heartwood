# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

# Image of the Funnel server and worker, built from the pinned source with the recorded patches.
# prepare_funnel.py prepares the build context CONTEXT and builds from it:
#   python3 reference-platform/tools/prepare_funnel.py CONTEXT --image TAG --test
# The target test runs the tests of the packages that the patches change.
# The images are those of funnel.json.

FROM golang:1.27.4-alpine@sha256:70bd7ddea8b6cbe5d6943cde279d6b67feb10cc924fb9100d1d8757c1575b280 AS build
ENV CGO_ENABLED=0 GOTOOLCHAIN=local GOFLAGS="-buildvcs=false -mod=readonly"
WORKDIR /src
COPY funnel/go.mod funnel/go.sum ./
# Modules are verified against go.sum.
RUN --mount=type=cache,target=/go/pkg/mod go mod download && go mod verify
COPY funnel/ ./
# The job service explains a task whose worker pod stayed unscheduled by this system log.
RUN grep -qF '"error": "worker pod scheduling timed out"' internal/compute/kubernetes/reconcile.go
ARG FUNNEL_VERSION
ARG FUNNEL_REVISION
RUN --mount=type=cache,target=/go/pkg/mod --mount=type=cache,target=/root/.cache/go-build \
    test -n "${FUNNEL_VERSION}" && test -n "${FUNNEL_REVISION}" && \
    go build -trimpath -o /out/funnel -ldflags "-s -w \
      -X github.com/calypr/funnel/version.Version=${FUNNEL_VERSION} \
      -X github.com/calypr/funnel/version.GitCommit=${FUNNEL_REVISION}" .

FROM build AS test
ARG FUNNEL_TESTS
RUN --mount=type=cache,target=/go/pkg/mod --mount=type=cache,target=/root/.cache/go-build \
    test -n "${FUNNEL_TESTS}" && go test -count=1 ${FUNNEL_TESTS} && \
    go test -count=1 -run '^TestRunAppliesGPUCountOnlyToExecutorContainer$' ./internal/worker

# The server runs as a non-root user and the worker as root in its own user namespace.
# The pod templates set both.
FROM gcr.io/distroless/static-debian13@sha256:4c2cd1dee442c9a99924a378c7c126fac8fef14771579ef567c3f2bdd7a5122a
COPY --from=build /out/funnel /app/funnel
COPY funnel/License.txt /usr/share/doc/funnel/License.txt
ENTRYPOINT ["/app/funnel"]
