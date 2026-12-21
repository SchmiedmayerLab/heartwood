# syntax=docker/dockerfile:1.7
# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

# The image of the rollout Job, which upgrades the platform's release from inside the
# cluster: Python, kubectl and Helm with the chart, the deployment tools and the files of
# one commit whose digest tells whether a rollout of the chart alone is enough. It holds
# no credential. Build it with the repository root as context.
FROM registry.k8s.io/kubectl:v1.37.3@sha256:82f06779a0dcd86225ffdb96c005418b9716093a39907a5ecf686d7a22e6b788 AS kubectl

FROM scratch AS helm-amd64
ADD --checksum=sha256:d1c0278d46beab79582d7e50f5b3dc206944ba8e577cde618513fd07daa53983 \
    https://get.helm.sh/helm-v4.3.2-linux-amd64.tar.gz /helm.tar.gz

FROM scratch AS helm-arm64
ADD --checksum=sha256:df31cb61680ef728f82c770e5280dd565617bee6b039d37e85c677288be4bbb0 \
    https://get.helm.sh/helm-v4.3.2-linux-arm64.tar.gz /helm.tar.gz

FROM helm-${TARGETARCH} AS helm

FROM ghcr.io/astral-sh/uv:0.13.7-python3.12-trixie-slim@sha256:d4a752dd52f42e0c508bb0b6a912f15922bb32e42f66af30671c3fdc0d759f21

ARG TARGETARCH
COPY --from=kubectl --chmod=0555 /bin/kubectl /usr/local/bin/kubectl
RUN --mount=type=bind,from=helm,target=/mnt/helm \
    tar --extract --gzip --file /mnt/helm/helm.tar.gz --directory /usr/local/bin \
        --strip-components 1 "linux-${TARGETARCH}/helm" \
    && chown root:root /usr/local/bin/helm && chmod 0555 /usr/local/bin/helm

# The paths keep the layout of the repository, which the tools resolve from their own path.
WORKDIR /opt/heartwood
COPY reference-platform/chart/heartwood-platform reference-platform/chart/heartwood-platform
COPY reference-platform/cluster/prerequisites.sh reference-platform/cluster/install-prerequisites.sh \
     reference-platform/cluster/
COPY reference-platform/infrastructure/gke/*.tf reference-platform/infrastructure/gke/
COPY reference-platform/tools/gke_deployment.py reference-platform/tools/gke_project.py \
     reference-platform/tools/gke_backup.py reference-platform/tools/platform_backup.py \
     reference-platform/tools/gke_tls_access.py reference-platform/tools/gke_tls_material.py reference-platform/tools/gke_tls_store.py \
     reference-platform/tools/publish_images.py reference-platform/tools/

# Helm keeps its cache and configuration below the home directory, which the Job mounts
# as an empty volume. The rollout's own lines reach the Job's log as they are written, in
# order with the output of Helm and kubectl.
ENV HOME=/tmp \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1
USER 65532:65532
ENTRYPOINT ["python3", "/opt/heartwood/reference-platform/tools/gke_deployment.py"]
CMD ["rollout"]
