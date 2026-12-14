#!/usr/bin/env bash
# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

# Pushes a local image to the registry of a kind cluster that create-cluster.sh created
# and prints the reference, pinned by digest, under which the cluster pulls it.
# With REPOSITORY, IMAGE is a reference by digest in a remote registry, and its index with
# every platform is copied to REPOSITORY in the cluster's registry under the same digest.
# With --oci-layout, use the saved OCI layout on Docker's containerd image store.
# Usage: push-image.sh [--oci-layout] NAME IMAGE [REPOSITORY]

set -euo pipefail

oci_layout=false
if [[ "${1:-}" == "--oci-layout" ]]; then
  oci_layout=true
  shift
fi

name="${1:?cluster name is required}"
image="${2:?image is required}"
registry="${name}-registry.internal"
crane_image="gcr.io/go-containerregistry/crane:v0.22.1@sha256:1f968817b95790bed063f71175aa6b8ff879fa17064020415f3e18bb6e6a36e1"

repository="${3:-}"
if [[ "${oci_layout}" == true ]]; then
  if [[ -n "${repository}" ]]; then
    echo "--oci-layout requires a local image." >&2
    exit 1
  fi
  oci_layout="$(docker info --format '{{json .DriverStatus}}' | jq -r '
    any((. // [])[]; . == ["driver-type", "io.containerd.snapshotter.v1"])
  ')"
fi

# The push runs in a container on the kind network. The Docker daemon cannot reach a
# registry on the host's loopback address when it runs in a virtual machine.
if [[ -n "${repository}" ]]; then
  if [[ ! "${image}" =~ @(sha256:[0-9a-f]{64})$ ]]; then
    echo "A copied image is named by digest: ${image}" >&2
    exit 1
  fi
  digest="${BASH_REMATCH[1]}"
  docker run --rm --network kind "${crane_image}" \
    copy --insecure "${image}" "${registry}:5000/${repository}:candidate" >&2
  copied="$(docker run --rm --network kind "${crane_image}" \
    digest --insecure "${registry}:5000/${repository}:candidate")"
  if [[ "${copied}" != "${digest}" ]]; then
    echo "The copy of ${image} has the digest ${copied}." >&2
    exit 1
  fi
  reference="${registry}:5000/${repository}@${digest}"
else
  repository="${image##*/}"
  repository="${repository%%[:@]*}"
  archive="$(mktemp -d)"
  trap 'rm -rf "${archive}"' EXIT
  destination="${registry}:5000/${repository}:candidate"
  if [[ "${oci_layout}" == true ]]; then
    # Crane reads the native descriptors and blobs when given a layout directory.
    docker save "${image}" | tar -xf - -C "${archive}"
    if ! jq -es 'length == 1 and .[0].imageLayoutVersion == "1.0.0"' \
        "${archive}/oci-layout" >/dev/null 2>&1 ||
       ! expected="$(jq -ers '
          select(length == 1 and .[0].schemaVersion == 2)
          | .[0].manifests | select(type == "array" and length == 1) | .[0]
          | select(.mediaType | IN(
              "application/vnd.oci.image.manifest.v1+json",
              "application/vnd.oci.image.index.v1+json",
              "application/vnd.docker.distribution.manifest.v2+json",
              "application/vnd.docker.distribution.manifest.list.v2+json"))
          | .digest | select(type == "string" and test("^sha256:[0-9a-f]{64}$"))
        ' "${archive}/index.json" 2>/dev/null)" ||
       [[ ! -f "${archive}/blobs/sha256/${expected#sha256:}" ]]; then
      echo "The saved image must contain one OCI layout image or index descriptor." >&2
      exit 1
    fi
    source=/image
  else
    docker save --output "${archive}/image.tar" "${image}"
    chmod 0644 "${archive}/image.tar"
    source=/image/image.tar
  fi
  chmod 0755 "${archive}"
  reference="$(docker run --rm --network kind --volume "${archive}:/image:ro" "${crane_image}" \
    push --insecure "${source}" "${destination}")"
  if [[ "${oci_layout}" == true ]]; then
    if [[ "${reference}" != "${destination%:*}@${expected}" ]]; then
      echo "The pushed image digest differs from the OCI layout." >&2
      exit 1
    fi
    resolved="$(docker run --rm --network kind "${crane_image}" digest --insecure "${destination}")"
    if [[ "${resolved}" != "${expected}" ]]; then
      echo "The registry image digest differs from the OCI layout." >&2
      exit 1
    fi
  fi
fi
if [[ ! "${reference}" =~ ^${registry}:5000/${repository}@sha256:[0-9a-f]{64}$ ]]; then
  echo "The registry returned no digest for ${image}." >&2
  exit 1
fi
echo "${reference}"
