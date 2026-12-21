#!/usr/bin/env bash
# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

# Removes what install-prerequisites.sh installed from the cluster of a kubeconfig
# context. It deletes the Gateways of the GatewayClass heartwood and every Service of
# type LoadBalancer in envoy-gateway-system, and waits until each such Service is gone,
# which the cloud provider's finalizer allows only after it has deleted the load
# balancer. It then deletes the GatewayClass, the EnvoyProxy, the ClusterIssuers,
# cert-manager, Envoy Gateway with the Gateway API resources and the Agent Sandbox
# controller, with every object of their resource types; an object that is not gone within
# its time limit is reported and left, and only the load balancers fail the script. A
# repeated run skips what is gone. kubectl reads the kubeconfig that KUBECONFIG selects.
# Usage: remove-prerequisites.sh CONTEXT

set -euo pipefail

context="${1:?context is required}"
cluster_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=SCRIPTDIR/prerequisites.sh
source "${cluster_dir}/prerequisites.sh"
cluster() { kubectl --context "${context}" "$@"; }

downloads="$(mktemp -d)"
trap 'rm -rf "${downloads}"' EXIT
fetch_prerequisites "${downloads}"

if cluster get crd gateways.gateway.networking.k8s.io >/dev/null 2>&1; then
  cluster get gateways.gateway.networking.k8s.io --all-namespaces --output \
    'jsonpath={range .items[?(@.spec.gatewayClassName=="heartwood")]}{.metadata.namespace}{" "}{.metadata.name}{"\n"}{end}' |
    while read -r namespace name; do
      [[ -n "${name}" ]] || continue
      cluster --namespace "${namespace}" delete gateways.gateway.networking.k8s.io "${name}" \
        --ignore-not-found --wait --timeout 300s
    done
fi

# Envoy Gateway deletes the data plane Service of a deleted Gateway; a Service that is
# left, for example because the controller was not running, is deleted here. Either way
# the Service is gone only after the cloud provider has released its load balancer.
cluster --namespace envoy-gateway-system get services --ignore-not-found --output \
  'jsonpath={range .items[?(@.spec.type=="LoadBalancer")]}{.metadata.name}{"\n"}{end}' |
  while read -r name; do
    [[ -n "${name}" ]] || continue
    cluster --namespace envoy-gateway-system delete service "${name}" \
      --ignore-not-found --wait --timeout 600s
  done

# The load balancers are gone. A controller that no longer runs, for example on a cluster
# whose node pools are at zero, cannot remove the finalizers of its objects, so the
# remaining deletions wait a bounded time and leave what is left to the cluster's removal.
remove() {
  if ! cluster "$@"; then
    echo "Not removed within its time limit, left for the removal of the cluster: $*" >&2
  fi
}
if cluster get crd envoyproxies.gateway.envoyproxy.io >/dev/null 2>&1; then
  remove delete gatewayclasses.gateway.networking.k8s.io heartwood --ignore-not-found --wait --timeout 120s
  remove --namespace envoy-gateway-system delete envoyproxies.gateway.envoyproxy.io heartwood \
    --ignore-not-found --wait --timeout 120s
fi
if cluster get crd clusterissuers.cert-manager.io >/dev/null 2>&1; then
  remove delete clusterissuers.cert-manager.io letsencrypt letsencrypt-staging \
    --ignore-not-found --wait --timeout 120s
fi
remove delete --filename "${downloads}/cert-manager.yaml" --ignore-not-found --wait --timeout 600s
remove delete --filename "${downloads}/envoy-gateway.yaml" --ignore-not-found --wait --timeout 600s
remove delete --filename "${downloads}/agent-sandbox.yaml" --ignore-not-found --wait --timeout 600s
