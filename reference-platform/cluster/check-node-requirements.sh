#!/usr/bin/env bash
# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

# Checks on a schedulable node of the cluster of a kubeconfig context what the platform
# needs from its nodes: the kubelet limits each pod to PIDS processes, a pod with
# hostUsers: false runs in a user namespace whose root is not the node's root, and a pod
# with supplementalGroupsPolicy: Strict has only the groups of its security context. It
# reads the kubelet configuration through the API server's node proxy and runs two
# short-lived pods on the node in the namespace hw-node-requirements, which it deletes
# afterwards. It prints one line per requirement and exits non-zero unless every
# requirement holds.
# Where the node proxy answers NotFound for the kubelet configuration (configz), the script
# checks CONFIGURED instead, the pod process limit that the node's platform configures for
# its node pool, such as the podPidsLimit of a GKE node pool. It is the node pool's
# setting; the kubelet's own value is not read. Without CONFIGURED, or on any other failure
# to read configz, the check fails.
# Usage: check-node-requirements.sh CONTEXT PIDS [CONFIGURED]

set -euo pipefail

context="${1:?context is required}"
pids="${2:?expected pod process limit is required}"
configured="${3:-}"
namespace="hw-node-requirements"
image="registry.k8s.io/e2e-test-images/agnhost:2.53@sha256:99c6b4bb4a1e1df3f0b3752168c89358794d02258ebebc26bf21c29399011a85"
cluster() { kubectl --context "${context}" "$@"; }

# The first ready node without taints, where the platform's own pods run.
node="$(cluster get nodes --output json | jq --raw-output '
  [.items[] | select((.spec.taints // []) == [] and (.spec.unschedulable // false) == false)
    | select(any(.status.conditions[]; .type == "Ready" and .status == "True"))
    | .metadata.name] | first // empty')"
if [[ -z "${node}" ]]; then
  echo "No ready node without taints" >&2
  exit 1
fi
echo "Node ${node}"

passed=true
# Prints REQUIREMENT with the OBSERVED value and an optional SOURCE of it, and records a
# failure unless OBSERVED is EXPECTED.
check() {
  local requirement="$1" observed="$2" expected="$3" source="${4:+ ($4)}"
  if [[ "${observed}" == "${expected}" ]]; then
    echo "${requirement}: ${observed}${source}"
  else
    echo "${requirement}: ${observed}${source}, expected ${expected}"
    passed=false
  fi
}

# kubectl's error output is shown and decides whether the configured limit applies: only
# when the node proxy answers NotFound for configz, not on any other failure.
errors_file="$(mktemp)"
status=0
configz="$(cluster get --raw "/api/v1/nodes/${node}/proxy/configz" 2>"${errors_file}")" || status=$?
errors="$(<"${errors_file}")"
rm -f "${errors_file}"
if [[ -n "${errors}" ]]; then
  echo "${errors}" >&2
fi
if ((status == 0)); then
  limit="$(jq --raw-output '.kubeletconfig.podPidsLimit // "unknown"' <<<"${configz}" 2>/dev/null)" || limit=""
  check "Pod process limit" "${limit:-unknown}" "${pids}"
elif [[ "${errors}" == *"Error from server (NotFound)"* && -n "${configured}" ]]; then
  check "Pod process limit" "${configured}" "${pids}" \
    "configured for the node pool; the node proxy answers NotFound for configz"
elif [[ "${errors}" == *"Error from server (NotFound)"* ]]; then
  echo "Pod process limit: unknown, the node proxy answers NotFound for configz and no configured limit was given, expected ${pids}"
  passed=false
else
  echo "Pod process limit: unknown, configz could not be read, expected ${pids}"
  passed=false
fi
check "Supplemental groups policy support" \
  "$(cluster get node "${node}" --output json | jq --raw-output '.status.features.supplementalGroupsPolicy // false')" \
  true

# A namespace that an earlier run left, active or terminating, is deleted first, because a
# terminating namespace refuses new pods. The run deletes its own namespace before it ends.
cluster delete namespace "${namespace}" --ignore-not-found --wait --timeout 180s >/dev/null
cluster create namespace "${namespace}" >/dev/null
trap 'cluster delete namespace "${namespace}" --ignore-not-found --wait --timeout 180s >/dev/null 2>&1 || true' EXIT

# Runs COMMAND in a pod with SPEC on the node and prints its output.
run() {
  local name="$1" spec="$2" command="$3" phase=""
  cluster --namespace "${namespace}" delete pod "${name}" --ignore-not-found --wait >/dev/null
  cluster --namespace "${namespace}" apply --filename - >/dev/null <<EOF
apiVersion: v1
kind: Pod
metadata:
  name: ${name}
spec:
  nodeName: ${node}
  restartPolicy: Never
  automountServiceAccountToken: false
  ${spec}
  containers:
    - name: check
      image: ${image}
      command: [sh, -c, '${command}']
EOF
  for _ in $(seq 60); do
    phase="$(cluster --namespace "${namespace}" get pod "${name}" --output 'jsonpath={.status.phase}')"
    [[ "${phase}" == Succeeded || "${phase}" == Failed ]] && break
    sleep 2
  done
  if [[ "${phase}" != Succeeded ]]; then
    echo "pod ${name} ended in phase ${phase:-unknown}"
    return
  fi
  cluster --namespace "${namespace}" logs "${name}"
}

# In a user namespace, the pod's user 0 maps to an unprivileged user of the node:
# /proc/self/uid_map reads "0 HOST COUNT" with HOST not 0.
check "User namespace of a pod with hostUsers: false" \
  "$(run user-namespace 'hostUsers: false' 'cat /proc/self/uid_map' |
    awk 'NF == 3 { print ($1 == 0 && $2 != 0) ? "separate" : "host" } NF != 3 { print }')" \
  separate
# A kubelet without support for the policy rejects the pod. With it, the container has
# only the groups of its security context.
check "Groups of a pod with supplementalGroupsPolicy: Strict" \
  "$(run strict-groups \
    'securityContext: {runAsUser: 1000, runAsGroup: 1000, supplementalGroups: [2000], supplementalGroupsPolicy: Strict}' \
    'id -G')" \
  "1000 2000"

[[ "${passed}" == true ]]
