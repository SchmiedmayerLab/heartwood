#!/usr/bin/env bash
# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

# Creates a kind cluster with Calico and the Agent Sandbox controller from pinned,
# hash-verified upstream manifests, and a local registry NAME-registry.internal for images that
# are built for the cluster. Every kubectl call names the cluster's context, and kind
# writes to the kubeconfig that KUBECONFIG selects.
# With --gpu-node, the cluster has a second node NAME-worker that stands in for a GPU
# node: it carries the label heartwood.platform/simulated-gpu=true and the taint
# nvidia.com/gpu=present:NoSchedule, and advertises one nvidia.com/gpu, but has no GPU.
# The control plane node then carries no taint, so every other workload runs there.
# The cluster also runs Envoy Gateway from its pinned release manifest, with the
# GatewayClass heartwood, whose data plane Service heartwood-sessions-gateway in
# envoy-gateway-system receives the session hosts <session>.sessions.heartwood.test and
# the console host console.sessions.heartwood.test.
# Usage: create-cluster.sh NAME [--gpu-node]

set -euo pipefail

name="${1:?cluster name is required}"
shift
gpu_node=false
for option in "$@"; do
  case "${option}" in
    --gpu-node) gpu_node=true ;;
    *)
      echo "Usage: create-cluster.sh NAME [--gpu-node]" >&2
      exit 2
      ;;
  esac
done
cluster_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
context="kind-${name}"

node_image="kindest/node:v1.37.0@sha256:a1ed56cfb0e7b93589bdf97c8cd566405a265939e3620fc4f5de89adff580ae5"
calico_url="https://raw.githubusercontent.com/projectcalico/calico/v3.33.1/manifests/calico.yaml"
calico_sha256="3368e62807b949438842e31f46c9b6df741731b4c755d0a622dd062b2cb20495"
agent_sandbox_url="https://github.com/kubernetes-sigs/agent-sandbox/releases/download/v1.0.3/sandbox.yaml"
agent_sandbox_sha256="725fafdabe6aac202a89dc57f1cfe0e2e92f3164c8c2bd343fffca52f7039d96"
envoy_gateway_url="https://github.com/envoyproxy/gateway/releases/download/v1.10.0/install.yaml"
envoy_gateway_sha256="f87f4d59b983aa760da52a2a0002c612028106fe69beefdf3d30cfb03905944e"
# The controller image that the manifest names by tag, and the data plane image that
# Envoy Gateway v1.10.0 deploys by default, each pinned by the digest of its index.
envoy_gateway_image="docker.io/envoyproxy/gateway:v1.10.0@sha256:c2243d43518bed91d3ed8c2db849a4b7a14ac9b96eb019f2ab104bb1ca8572b1"
envoy_proxy_image="docker.io/envoyproxy/envoy:distroless-v1.40.2@sha256:09ca6f2140a61ad8df11779a4a30d52b48433d444466328494f9188c9c35eded"
registry_image="registry:3.1.2@sha256:82f6ff4a7f982960c8aa51617fea3aabc485df6e55cce80d22deb1de36f1bc3c"
registry="${name}-registry.internal"

# A cluster or registry left from an earlier run, for example after kind delete cluster
# without delete-cluster.sh, would stop this script after the new cluster exists and
# leave it without a network or registry, so the script refuses before it creates anything.
clusters="$(kind get clusters)"
if grep --quiet --line-regexp --fixed-strings -- "${name}" <<<"${clusters}" ||
  docker container inspect "${name}-registry" >/dev/null 2>&1; then
  echo "A kind cluster or registry named ${name} exists; remove both with delete-cluster.sh ${name}." >&2
  exit 1
fi

downloads="$(mktemp -d)"
trap 'rm -rf "${downloads}"' EXIT

fetch() {
  local file="${downloads}/$1" expected="$3" actual
  curl --fail --silent --show-error --location --retry 3 --output "${file}" "$2"
  actual="$(openssl dgst -sha256 -r "${file}" | cut -d ' ' -f 1)"
  if [[ "${actual}" != "${expected}" ]]; then
    echo "SHA-256 mismatch for $2: ${actual}" >&2
    exit 1
  fi
}

fetch calico.yaml "${calico_url}" "${calico_sha256}"
fetch agent-sandbox.yaml "${agent_sandbox_url}" "${agent_sandbox_sha256}"
fetch envoy-gateway.yaml "${envoy_gateway_url}" "${envoy_gateway_sha256}"
# The manifest also names envoyproxy/ratelimit by tag, which Envoy Gateway deploys only
# for a Gateway with rate limits; the chart's Gateway has none.
# The verified manifest names the controller image by tag three times: in its
# Deployment, in its certificate Job and as the shutdown manager of the data plane pods.
manifest="${downloads}/envoy-gateway.yaml"
if [[ "$(grep -c '^ *image: envoyproxy/gateway:v1.10.0$' "${manifest}")" != 3 ]]; then
  echo "The Envoy Gateway manifest does not name its controller image as expected" >&2
  exit 1
fi
sed -i.tag "s|^\( *image: \)envoyproxy/gateway:v1.10.0$|\1${envoy_gateway_image}|" "${manifest}"
if grep -q 'envoyproxy/gateway:v1.10.0$' "${manifest}"; then
  echo "The Envoy Gateway manifest still names its controller image by tag" >&2
  exit 1
fi

config="${cluster_dir}/kind-config.yaml"
if [[ "${gpu_node}" == true ]]; then
  config="${downloads}/kind-config.yaml"
  { cat "${cluster_dir}/kind-config.yaml"; echo "  - role: worker"; } > "${config}"
fi
kind create cluster --name "${name}" --image "${node_image}" --config "${config}" --wait 0s

# The registry serves only the kind network, where the nodes reach it by name without
# TLS. push-image.sh pushes to it from a container on that network. Its name on the
# network has a dot, because the worker deployment accepts an image repository only
# on localhost or on a host name with a dot.
docker run --detach --name "${name}-registry" --network kind --network-alias "${registry}" \
  "${registry_image}" >/dev/null
for node in $(kind get nodes --name "${name}"); do
  # On hosts with DMI, the kind node bind-mounts files over its product name and UUID in
  # /sys. The kernel then refuses a new sysfs mount in a user namespace, so pods with
  # hostUsers: false, such as the Funnel workers and executors, cannot create their
  # sandbox. No node of the cluster needs a UUID of its own.
  docker exec "${node}" bash -euc '
    while targets="$(findmnt --raw --noheadings --output TARGET | grep "^/sys/devices/virtual/dmi/id/")"; do
      for target in ${targets}; do umount "${target}"; done
    done'
  docker exec "${node}" mkdir -p "/etc/containerd/certs.d/${registry}:5000"
  docker exec --interactive "${node}" \
    sh -c "cat > '/etc/containerd/certs.d/${registry}:5000/hosts.toml'" <<EOF
[host."http://${registry}:5000"]
EOF
done

kubectl --context "${context}" apply --filename "${downloads}/calico.yaml"
kubectl --context "${context}" --namespace kube-system rollout status daemonset/calico-node --timeout 300s
kubectl --context "${context}" --namespace kube-system rollout status deployment/calico-kube-controllers --timeout 300s
kubectl --context "${context}" wait --for condition=Ready node --all --timeout 180s
if [[ "${gpu_node}" == true ]]; then
  node="${name}-worker"
  kubectl --context "${context}" taint node "${name}-control-plane" \
    node-role.kubernetes.io/control-plane:NoSchedule-
  kubectl --context "${context}" label node "${node}" heartwood.platform/simulated-gpu=true
  kubectl --context "${context}" taint node "${node}" nvidia.com/gpu=present:NoSchedule
  # Without a device plugin, the node advertises the extended resource through its
  # status, and the kubelet keeps it and derives the allocatable amount.
  kubectl --context "${context}" patch node "${node}" --subresource=status --type=json \
    --patch '[{"op": "add", "path": "/status/capacity/nvidia.com~1gpu", "value": "1"}]'
  allocatable=""
  for _ in $(seq 30); do
    allocatable="$(kubectl --context "${context}" get node "${node}" \
      --output 'jsonpath={.status.allocatable.nvidia\.com/gpu}')"
    [[ "${allocatable}" == 1 ]] && break
    sleep 2
  done
  if [[ "${allocatable}" != 1 ]]; then
    echo "The node does not advertise an allocatable GPU" >&2
    exit 1
  fi
fi

# Resolve the session hosts and the console host at the Gateway's data plane Service.
# Keep kind's existing DNS plugins and change only this new cluster's Corefile.
dns=(kubectl --context "${context}" --namespace kube-system)
"${dns[@]}" get configmap coredns -o json | python3 -c '
import json, sys
config = json.load(sys.stdin)
core = config["data"]["Corefile"]
root = ".:53 {"
if core.count(root) != 1:
    sys.exit("Expected one root server block in the kind Corefile")
rule = r"rewrite stop name regex ^([a-z0-9]{1,40}[.]sessions[.]heartwood[.]test)[.]$ heartwood-sessions-gateway.envoy-gateway-system.svc.cluster.local. answer auto"
print(json.dumps({"data": {"Corefile": core.replace(root, root + "\n    " + rule)}}))
' | "${dns[@]}" patch configmap coredns --type merge --patch-file /dev/stdin

kubectl --context "${context}" apply --filename "${downloads}/agent-sandbox.yaml"
kubectl --context "${context}" --namespace agent-sandbox-system rollout status deployment --timeout 240s

# The manifest carries the Gateway API CRDs, which exceed the size of the annotation
# that client-side apply writes.
kubectl --context "${context}" apply --server-side --filename "${downloads}/envoy-gateway.yaml"
kubectl --context "${context}" --namespace envoy-gateway-system rollout status deployment/envoy-gateway --timeout 300s
kubectl --context "${context}" apply --filename - <<EOF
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
        type: ClusterIP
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
kubectl --context "${context}" wait --for condition=Accepted gatewayclass/heartwood --timeout 120s
