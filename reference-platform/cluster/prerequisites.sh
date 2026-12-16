# shellcheck shell=bash
# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

# The pinned sources of the cluster prerequisites that every cluster of the platform
# runs: the Agent Sandbox controller, Envoy Gateway with the Gateway API resources, and
# cert-manager for clusters that obtain public certificates. Each manifest is pinned by
# its SHA-256 digest, and each image that a manifest names by tag is pinned by the
# digest of its multi-platform index. install-prerequisites.sh and
# remove-prerequisites.sh source this file, and create-cluster.sh sources it for fetch.
# It defines variables and functions only.

# shellcheck disable=SC2034 # The sourcing scripts use the variables.
agent_sandbox_url="https://github.com/kubernetes-sigs/agent-sandbox/releases/download/v1.0.3/sandbox.yaml"
agent_sandbox_sha256="725fafdabe6aac202a89dc57f1cfe0e2e92f3164c8c2bd343fffca52f7039d96"
envoy_gateway_url="https://github.com/envoyproxy/gateway/releases/download/v1.10.0/install.yaml"
envoy_gateway_sha256="f87f4d59b983aa760da52a2a0002c612028106fe69beefdf3d30cfb03905944e"
cert_manager_url="https://github.com/cert-manager/cert-manager/releases/download/v1.21.3/cert-manager.yaml"
cert_manager_sha256="c04a51295adda2b1a775146751f973e787190778c7f35180861d9678876e5c74"
# The data plane image that Envoy Gateway v1.10.0 deploys by default, which the
# EnvoyProxy heartwood names by digest.
envoy_proxy_image="docker.io/envoyproxy/envoy:distroless-v1.40.2@sha256:09ca6f2140a61ad8df11779a4a30d52b48433d444466328494f9188c9c35eded"
# Each line names a manifest, an image reference by tag as the manifest writes it, the
# number of times it occurs there, and the digest that replaces the tag's resolution.
# The Envoy Gateway manifest names its controller image in its Deployment, in its
# certificate Job and as the shutdown manager of the data plane pods. It also names
# envoyproxy/ratelimit by tag, which Envoy Gateway deploys only for a Gateway with rate
# limits; the chart's Gateway has none. cert-manager names the HTTP-01 solver image in an
# argument of its controller.
pinned_images="\
agent-sandbox.yaml registry.k8s.io/agent-sandbox/agent-sandbox-controller:v1.0.3 1 sha256:8c8f5814c16bd68631af0496a5fa4eb9bedce4d032de88b956130a041d9f438e
envoy-gateway.yaml envoyproxy/gateway:v1.10.0 3 sha256:c2243d43518bed91d3ed8c2db849a4b7a14ac9b96eb019f2ab104bb1ca8572b1
cert-manager.yaml quay.io/jetstack/cert-manager-cainjector:v1.21.3 1 sha256:083d0e906f8eb44e255fe4ff817ae54e49f9ed82e22f1011bb4e9e4f4b8a641f
cert-manager.yaml quay.io/jetstack/cert-manager-controller:v1.21.3 1 sha256:9f4f96a33c7774cef24466fcd85031997531a03a8d117f151126baa8d1290dcc
cert-manager.yaml quay.io/jetstack/cert-manager-webhook:v1.21.3 1 sha256:055ac8e9de6a0ba6763794838fe38944acc650f68ebe1b01dd8be079e580f458
cert-manager.yaml quay.io/jetstack/cert-manager-acmesolver:v1.21.3 1 sha256:c8c1225bb2fe8ab37a330b77f0d8c2ee6a41210fcb54fc07ca606ab9a022b8b7"

# Downloads URL to DIRECTORY/FILE and fails unless the file has the SHA-256 digest.
# Usage: fetch DIRECTORY FILE URL SHA256
fetch() {
  local file="$1/$2" url="$3" expected="$4" actual
  curl --fail --silent --show-error --location --retry 3 --output "${file}" "${url}"
  actual="$(openssl dgst -sha256 -r "${file}" | cut -d ' ' -f 1)"
  if [[ "${actual}" != "${expected}" ]]; then
    echo "SHA-256 mismatch for ${url}: ${actual}" >&2
    exit 1
  fi
}

# Replaces each occurrence of the image reference TAGGED in FILE with TAGGED@DIGEST and
# fails unless TAGGED occurs exactly COUNT times and every occurrence was replaced.
# Usage: pin_image FILE TAGGED COUNT DIGEST
pin_image() {
  local file="$1" tagged="$2" count="$3" pinned="$2@$4" pattern
  if [[ "$(grep -o -F -- "${tagged}" "${file}" | wc -l | tr -d ' ')" != "${count}" ]]; then
    echo "$(basename "${file}") does not name ${tagged} ${count} time(s)" >&2
    exit 1
  fi
  pattern="$(printf '%s' "${tagged}" | sed 's/[.[\*^$|/]/\\&/g')"
  sed -i.tag "s|${pattern}|${pinned}|g" "${file}"
  rm -f "${file}.tag"
  if [[ "$(grep -o -F -- "${pinned}" "${file}" | wc -l | tr -d ' ')" != "${count}" ]]; then
    echo "$(basename "${file}") still names ${tagged} by tag" >&2
    exit 1
  fi
}

# Downloads the verified manifests to DIRECTORY/agent-sandbox.yaml,
# DIRECTORY/envoy-gateway.yaml and DIRECTORY/cert-manager.yaml, each with its images
# pinned by digest. It fetches all three also for a cluster without cert-manager, so
# installation and removal verify the same set; removal deletes the objects of the
# manifests that this file pins now.
# Usage: fetch_prerequisites DIRECTORY
fetch_prerequisites() {
  local file tagged count digest
  fetch "$1" agent-sandbox.yaml "${agent_sandbox_url}" "${agent_sandbox_sha256}"
  fetch "$1" envoy-gateway.yaml "${envoy_gateway_url}" "${envoy_gateway_sha256}"
  fetch "$1" cert-manager.yaml "${cert_manager_url}" "${cert_manager_sha256}"
  while read -r file tagged count digest; do
    pin_image "$1/${file}" "${tagged}" "${count}" "${digest}"
  done <<<"${pinned_images}"
}
