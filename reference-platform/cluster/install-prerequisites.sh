#!/usr/bin/env bash
# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

# Installs the cluster prerequisites of the platform into the cluster of a kubeconfig
# context, from the pinned and hash-verified sources in prerequisites.sh: the Agent
# Sandbox controller, Envoy Gateway with the Gateway API resources, and the GatewayClass
# heartwood with its EnvoyProxy. The data plane Service heartwood-sessions-gateway in
# envoy-gateway-system is of type ClusterIP, or with --load-balancer of type
# LoadBalancer at the given reserved address.
# With --dns01, it also installs cert-manager, whose controller acts as the Google
# service account ACCOUNT through Workload Identity, and the ClusterIssuers letsencrypt
# and letsencrypt-staging, which answer DNS-01 challenges in the Cloud DNS zone ZONE of
# the project PROJECT.
# Every kubectl call names the context, and kubectl reads the kubeconfig that KUBECONFIG
# selects. A repeated run applies the same objects again: objects in place stay as they
# are, and the certificate Job of Envoy Gateway, which deletes itself after it ran,
# runs again.
# Usage: install-prerequisites.sh CONTEXT [--load-balancer ADDRESS]
#          [--dns01 PROJECT ZONE ACCOUNT]

set -euo pipefail

usage() {
  echo "Usage: install-prerequisites.sh CONTEXT [--load-balancer ADDRESS] [--dns01 PROJECT ZONE ACCOUNT]" >&2
  exit 2
}

context="${1:-}"
[[ -n "${context}" && "${context}" != -* ]] || usage
shift
address=""
dns_project=""
while (($#)); do
  case "$1" in
    --load-balancer)
      [[ "${2:-}" =~ ^[0-9]{1,3}(\.[0-9]{1,3}){3}$ ]] || usage
      address="$2"
      shift 2
      ;;
    --dns01)
      (($# >= 4)) || usage
      dns_project="$2" dns_zone="$3" dns_account="$4"
      [[ "${dns_project}" =~ ^[a-z][a-z0-9-]{4,28}[a-z0-9]$ && "${dns_zone}" =~ ^[a-z]([a-z0-9-]{0,61}[a-z0-9])?$ &&
        "${dns_account}" =~ ^[a-z][a-z0-9-]{4,28}[a-z0-9]@[a-z0-9-]+\.iam\.gserviceaccount\.com$ ]] || usage
      shift 4
      ;;
    *) usage ;;
  esac
done
cluster_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=SCRIPTDIR/prerequisites.sh
source "${cluster_dir}/prerequisites.sh"
cluster() { kubectl --context "${context}" "$@"; }

downloads="$(mktemp -d)"
trap 'rm -rf "${downloads}"' EXIT
fetch_prerequisites "${downloads}"

cluster apply --filename "${downloads}/agent-sandbox.yaml"
cluster --namespace agent-sandbox-system rollout status deployment --timeout 300s

# The manifest carries the Gateway API CRDs, which exceed the size of the annotation
# that client-side apply writes.
cluster apply --server-side --filename "${downloads}/envoy-gateway.yaml"
cluster --namespace envoy-gateway-system rollout status deployment/envoy-gateway --timeout 300s
service="type: ClusterIP"
if [[ -n "${address}" ]]; then
  # The cloud provider gives the load balancer the reserved address.
  service="type: LoadBalancer
        loadBalancerIP: ${address}"
fi
cluster apply --filename - <<EOF
apiVersion: gateway.envoyproxy.io/v1alpha1
kind: EnvoyProxy
metadata:
  name: heartwood
  namespace: envoy-gateway-system
spec:
  provider:
    type: Kubernetes
    kubernetes:
      envoyDeployment:
        container:
          image: ${envoy_proxy_image}
      envoyService:
        name: heartwood-sessions-gateway
        ${service}
---
apiVersion: gateway.networking.k8s.io/v1
kind: GatewayClass
metadata:
  name: heartwood
spec:
  controllerName: gateway.envoyproxy.io/gatewayclass-controller
  parametersRef:
    group: gateway.envoyproxy.io
    kind: EnvoyProxy
    name: heartwood
    namespace: envoy-gateway-system
EOF
cluster wait --for condition=Accepted gatewayclass/heartwood --timeout 120s

[[ -n "${dns_project}" ]] || exit 0

cluster apply --filename "${downloads}/cert-manager.yaml"
# The GKE metadata server lets the controller act as the Google service account that
# this annotation names. A changed annotation takes effect for new pods.
annotation='iam\.gke\.io/gcp-service-account'
if [[ "$(cluster --namespace cert-manager get serviceaccount cert-manager \
  --output "jsonpath={.metadata.annotations.${annotation}}")" != "${dns_account}" ]]; then
  cluster --namespace cert-manager annotate serviceaccount cert-manager --overwrite \
    "iam.gke.io/gcp-service-account=${dns_account}"
  cluster --namespace cert-manager rollout restart deployment/cert-manager
fi
cluster --namespace cert-manager rollout status deployment --timeout 300s

issuers="$(for issuer in letsencrypt:acme-v02 letsencrypt-staging:acme-staging-v02; do
  cat <<EOF
---
apiVersion: cert-manager.io/v1
kind: ClusterIssuer
metadata:
  name: ${issuer%%:*}
spec:
  acme:
    server: https://${issuer#*:}.api.letsencrypt.org/directory
    privateKeySecretRef:
      name: ${issuer%%:*}-account
    solvers:
      - dns01:
          cloudDNS:
            project: ${dns_project}
            hostedZoneName: ${dns_zone}
EOF
done)"
# The webhook admits the ClusterIssuers once its serving certificate is in place, which
# can follow its rollout by a few seconds.
for attempt in $(seq 30); do
  if cluster apply --filename - <<<"${issuers}"; then
    break
  fi
  if ((attempt == 30)); then
    echo "The cert-manager webhook did not admit the ClusterIssuers" >&2
    exit 1
  fi
  sleep 5
done
cluster wait --for condition=Ready clusterissuer/letsencrypt clusterissuer/letsencrypt-staging \
  --timeout 300s
