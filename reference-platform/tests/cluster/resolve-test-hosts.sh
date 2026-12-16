#!/usr/bin/env bash
# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

# Test harness only, not part of a platform installation. Makes the host names of the
# cluster tests, <session>.sessions.heartwood.test and console.sessions.heartwood.test,
# resolve inside a cluster that runs kube-dns, such as GKE, to the data plane Service
# heartwood-sessions-gateway in envoy-gateway-system, as the CoreDNS rewrite of
# create-cluster.sh does on kind. A CoreDNS in the namespace heartwood-test-dns answers the
# zone heartwood.test, and kube-dns forwards that zone to it. The script refuses to replace
# a kube-dns configuration that holds other settings. Run it again after the data plane
# Service changes its address; --remove undoes it.
# Usage: resolve-test-hosts.sh CONTEXT [--remove]

set -euo pipefail

context="${1:?kubectl context is required}"
action="${2:-}"
if [[ $# -gt 2 || (-n "${action}" && "${action}" != --remove) ]]; then
  echo "Usage: resolve-test-hosts.sh CONTEXT [--remove]" >&2
  exit 2
fi
kubectl=(kubectl --context "${context}")
namespace=heartwood-test-dns
coredns_image="registry.k8s.io/coredns/coredns:v1.12.0"

# The kube-dns configuration may be absent or hold only the stub domain of this script.
# shellcheck disable=SC2016 # A Go template, which kubectl expands.
current="$("${kubectl[@]}" --namespace kube-system get configmap kube-dns --ignore-not-found \
  --output go-template='{{range $key, $value := .data}}{{$key}}={{$value}}{{"\n"}}{{end}}')"
if [[ -n "${current}" && ! "${current}" =~ ^stubDomains=\{\"heartwood\.test\":\ ?\[\"[0-9a-f.:]+\"\]\}$ ]]; then
  echo "The kube-dns ConfigMap in kube-system holds other settings; it is left unchanged" >&2
  exit 1
fi

if [[ "${action}" == --remove ]]; then
  if [[ -n "${current}" ]]; then
    "${kubectl[@]}" --namespace kube-system patch configmap kube-dns --type json \
      --patch '[{"op": "remove", "path": "/data/stubDomains"}]'
  fi
  "${kubectl[@]}" delete namespace "${namespace}" --ignore-not-found
  exit 0
fi

if ! "${kubectl[@]}" --namespace kube-system get deployment kube-dns >/dev/null 2>&1; then
  echo "The cluster runs no kube-dns, whose stub domains this script configures" >&2
  exit 1
fi
address="$("${kubectl[@]}" --namespace envoy-gateway-system get service heartwood-sessions-gateway \
  --output jsonpath='{.spec.clusterIP}')"
if [[ ! "${address}" =~ ^[0-9a-f.:]+$ ]]; then
  echo "The data plane Service heartwood-sessions-gateway has no cluster address" >&2
  exit 1
fi

# CoreDNS listens on an unprivileged port as a non-root user; its Service answers on 53.
# A session host has only an A record; other names of the zone do not exist.
"${kubectl[@]}" apply --filename - <<MANIFEST
apiVersion: v1
kind: Namespace
metadata:
  name: ${namespace}
  labels:
    pod-security.kubernetes.io/enforce: restricted
---
apiVersion: v1
kind: ConfigMap
metadata:
  name: corefile
  namespace: ${namespace}
data:
  Corefile: |
    heartwood.test:5353 {
        template IN A heartwood.test {
            match "^[a-z0-9]{1,40}[.]sessions[.]heartwood[.]test[.]$"
            answer "{{ .Name }} 30 IN A ${address}"
            fallthrough
        }
        template IN AAAA heartwood.test {
            match "^[a-z0-9]{1,40}[.]sessions[.]heartwood[.]test[.]$"
            rcode NOERROR
            fallthrough
        }
        template ANY ANY heartwood.test {
            match "^[a-z0-9]{1,40}[.]sessions[.]heartwood[.]test[.]$"
            rcode NOERROR
            fallthrough
        }
        template ANY ANY heartwood.test {
            rcode NXDOMAIN
        }
    }
---
apiVersion: apps/v1
kind: Deployment
metadata:
  name: dns
  namespace: ${namespace}
spec:
  replicas: 1
  selector:
    matchLabels:
      app: dns
  template:
    metadata:
      labels:
        app: dns
      annotations:
        heartwood.test/address: "${address}"
    spec:
      automountServiceAccountToken: false
      securityContext:
        runAsNonRoot: true
        runAsUser: 65532
        runAsGroup: 65532
        seccompProfile:
          type: RuntimeDefault
      containers:
        - name: coredns
          image: ${coredns_image}
          args: [-conf, /etc/coredns/Corefile]
          ports:
            - {containerPort: 5353, protocol: UDP}
            - {containerPort: 5353, protocol: TCP}
          readinessProbe:
            tcpSocket:
              port: 5353
          # The CoreDNS binary carries the file capability NET_BIND_SERVICE, without which
          # it does not start, also on an unprivileged port.
          securityContext:
            allowPrivilegeEscalation: false
            readOnlyRootFilesystem: true
            capabilities:
              drop: [ALL]
              add: [NET_BIND_SERVICE]
          volumeMounts:
            - {name: corefile, mountPath: /etc/coredns, readOnly: true}
      volumes:
        - name: corefile
          configMap:
            name: corefile
---
apiVersion: v1
kind: Service
metadata:
  name: dns
  namespace: ${namespace}
spec:
  selector:
    app: dns
  ports:
    - {name: udp, port: 53, targetPort: 5353, protocol: UDP}
    - {name: tcp, port: 53, targetPort: 5353, protocol: TCP}
MANIFEST
"${kubectl[@]}" --namespace "${namespace}" rollout status deployment/dns --timeout 180s
server="$("${kubectl[@]}" --namespace "${namespace}" get service dns --output jsonpath='{.spec.clusterIP}')"
"${kubectl[@]}" --namespace kube-system create configmap kube-dns \
  --from-literal=stubDomains="{\"heartwood.test\": [\"${server}\"]}" --dry-run=client --output yaml |
  "${kubectl[@]}" apply --filename -
echo "kube-dns forwards heartwood.test to ${server}; the test hosts resolve to ${address}"
