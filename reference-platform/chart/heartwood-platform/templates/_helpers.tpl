{{- /*
This source file is part of the Heartwood open-source project

SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)

SPDX-License-Identifier: MIT
*/ -}}

{{- define "heartwood.labels" -}}
app.kubernetes.io/name: heartwood-platform
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
helm.sh/chart: {{ printf "%s-%s" .Chart.Name .Chart.Version }}
{{- end }}

{{- /* Selector labels of one component. Arguments: context, component. */ -}}
{{- define "heartwood.selector" -}}
app.kubernetes.io/name: heartwood-platform
app.kubernetes.io/instance: {{ .context.Release.Name }}
app.kubernetes.io/component: {{ .component }}
{{- end }}

{{- /*
A generated credential, base64-encoded. An existing Secret keeps its value, so an
upgrade does not rotate it. Arguments: context, name, key.
*/ -}}
{{- define "heartwood.credential" -}}
{{- $existing := lookup "v1" "Secret" .context.Release.Namespace .name -}}
{{- if and $existing (hasKey ($existing.data | default dict) .key) -}}
{{- index $existing.data .key -}}
{{- else -}}
{{- randAlphaNum 40 | b64enc -}}
{{- end -}}
{{- end }}

{{- /* The issuer of the realm's tokens, from which the control service derives researcher identifiers. */ -}}
{{- define "heartwood.issuer" -}}
{{- printf "%s/realms/heartwood" (include "heartwood.keycloakUrl" .) -}}
{{- end }}

{{- /*
Refuses an installation whose issuer differs from the one that an earlier installation
recorded on the Secret of the researcher identifier key. The control service derives the
researcher identifiers from the issuer and the key, so another issuer names every
researcher anew, also when the Secret was restored from a backup. Arguments: context,
recorded.
*/ -}}
{{- define "heartwood.recordedIssuer" -}}
{{- $issuer := include "heartwood.issuer" .context -}}
{{- if and .recorded (ne .recorded $issuer) -}}
{{- fail (printf "the issuer of the realm's tokens is %s, and the Secret heartwood-researcher-ids records %s. The researcher identifiers follow from the issuer, so the records and sessions of every researcher would no longer match. Install with the keycloak.url of the earlier installation. To change the issuer and give every researcher a new identifier, remove the annotation heartwood.platform/issuer from the Secret and upgrade." $issuer .recorded) -}}
{{- end -}}
{{- end }}

{{- /*
The headless Service of the Heartwood gateway pods. A gateway pod has the host name
hw-gw-<session> under it, and its serving certificate carries that name.
*/ -}}
{{- define "heartwood.gatewayService" -}}
hw-gateways
{{- end }}

{{- /* The LiteLLM master key, which LiteLLM requires to start with sk-. */ -}}
{{- define "heartwood.litellmMasterKey" -}}
{{- $existing := lookup "v1" "Secret" .Release.Namespace "litellm" -}}
{{- if and $existing (hasKey ($existing.data | default dict) "master-key") -}}
{{- index $existing.data "master-key" -}}
{{- else -}}
{{- printf "sk-%s" (randAlphaNum 48) | b64enc -}}
{{- end -}}
{{- end }}

{{- define "heartwood.keycloakUrl" -}}
{{- .Values.keycloak.url | default (printf "https://keycloak.%s.svc.cluster.local:8443" .Release.Namespace) -}}
{{- end }}

{{- /* The address at which pods of the cluster reach Keycloak, which its certificate names. */ -}}
{{- define "heartwood.keycloakService" -}}
{{- printf "keycloak.%s.svc.cluster.local" .Release.Namespace -}}
{{- end }}

{{- /*
The host of a public keycloak.url that the chart's Gateway serves, or nothing when
keycloak.url is empty or the operator provides the Gateway. The host lies outside the
session domain, where the wildcard listener and session routes would claim it, and is
not the console's host.
*/ -}}
{{- define "heartwood.keycloakHost" -}}
{{- if and .Values.keycloak.url .Values.control.gateways.gateway.create -}}
{{- $host := trimPrefix "https://" .Values.keycloak.url -}}
{{- $domain := .Values.control.gateways.sessionDomain -}}
{{- if contains ":" $host -}}
{{- fail "keycloak.url names a port, while the chart's Gateway serves Keycloak on port 443; leave the port out" -}}
{{- end -}}
{{- if or (eq $host $domain) (hasSuffix (printf ".%s" $domain) $host) -}}
{{- fail "keycloak.url names a host inside control.gateways.sessionDomain, whose wildcard listener and session routes would claim it; choose a host outside the session domain" -}}
{{- end -}}
{{- if eq $host (include "heartwood.consoleHost" .) -}}
{{- fail "keycloak.url names the console's host; Keycloak needs a host of its own" -}}
{{- end -}}
{{- $host -}}
{{- end -}}
{{- end }}

{{- /* The Secret of the certificate that every listener of the chart's Gateway presents. */ -}}
{{- define "heartwood.listenerCertificate" -}}
{{- if eq .Values.control.gateways.gateway.certificateSecret "heartwood-sessions-tls" -}}
{{- fail "control.gateways.gateway.certificateSecret names heartwood-sessions-tls, the Secret of the generated certificate; name a Secret of your own" -}}
{{- end -}}
{{- .Values.control.gateways.gateway.certificateSecret | default "heartwood-sessions-tls" -}}
{{- end }}

{{- /* Security context of a container under the restricted Pod Security Standard. */ -}}
{{- define "heartwood.containerSecurityContext" -}}
allowPrivilegeEscalation: false
capabilities:
  drop: [ALL]
{{- end }}

{{- /* Pod security context for a fixed non-root user. Argument: the user and group ID. */ -}}
{{- define "heartwood.podSecurityContext" -}}
runAsNonRoot: true
runAsUser: {{ . }}
runAsGroup: {{ . }}
fsGroup: {{ . }}
seccompProfile:
  type: RuntimeDefault
{{- end }}

{{- define "heartwood.storageClass" -}}
{{- with .Values.storageClassName }}
storageClassName: {{ . }}
{{- end }}
{{- end }}

{{- /* The network of one host address. Argument: an IPv4 or IPv6 address. */ -}}
{{- define "heartwood.hostCidr" -}}
{{- printf "%s/%d" . (ternary 128 32 (contains ":" .)) -}}
{{- end }}

{{- /*
The addresses under which pods reach the Kubernetes API server, as a JSON list of
{cidr, port}. Without configured addresses, the Service address and the endpoints of the
API server are read from the cluster.
*/ -}}
{{- define "heartwood.apiServer" -}}
{{- $apiServer := .Values.sessions.apiServer -}}
{{- if not $apiServer -}}
{{- $service := lookup "v1" "Service" "default" "kubernetes" -}}
{{- if $service -}}
{{- $apiServer = append $apiServer (dict "cidr" (include "heartwood.hostCidr" $service.spec.clusterIP) "port" 443) -}}
{{- end -}}
{{- $slice := lookup "discovery.k8s.io/v1" "EndpointSlice" "default" "kubernetes" -}}
{{- if $slice -}}
{{- range $endpoint := $slice.endpoints -}}
{{- range $address := $endpoint.addresses -}}
{{- $apiServer = append $apiServer (dict "cidr" (include "heartwood.hostCidr" $address) "port" (index $slice.ports 0).port) -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- if not $apiServer -}}
{{- fail "sessions.apiServer is empty and the API server addresses cannot be read from the cluster" -}}
{{- end -}}
{{- toJson $apiServer -}}
{{- end }}

{{- /*
Egress of the Funnel server and workers: DNS and the API server.
Arguments: context, apiServer (a list of {cidr, port}).
*/ -}}
{{- define "heartwood.jobsEgress" -}}
- to:
    - namespaceSelector:
        matchLabels:
          kubernetes.io/metadata.name: kube-system
      podSelector:
        matchLabels:
          k8s-app: kube-dns
  ports:
    - protocol: UDP
      port: 53
    - protocol: TCP
      port: 53
{{- range .apiServer }}
- to:
    - ipBlock:
        cidr: {{ .cidr }}
  ports:
    - protocol: TCP
      port: {{ int .port }}
{{- end }}
{{- end }}

{{- /* The environment of a versitygw admin client with the root account. */ -}}
{{- define "heartwood.versitygwAdmin" -}}
- name: ADMIN_ENDPOINT_URL
  value: https://versitygw:7070
# The admin client verifies the store against the platform CA alone, mounted here.
- name: SSL_CERT_FILE
  value: /etc/platform-ca/ca.crt
- name: ADMIN_ACCESS_KEY
  valueFrom:
    secretKeyRef:
      name: versitygw-root
      key: access-key
- name: ADMIN_SECRET_KEY
  valueFrom:
    secretKeyRef:
      name: versitygw-root
      key: secret-key
{{- end }}

{{- /*
The resources that the control service writes in the sessions namespace: the
ServiceAccount, Secret, pod, claim, Service, route and BackendTLSPolicy of each gateway.
*/ -}}
{{- define "heartwood.controlSessionResources" -}}
{{- $resources := list "serviceaccounts" "secrets" "pods" "persistentvolumeclaims" "services" "httproutes" "backendtlspolicies" -}}
{{- range $index, $resource := $resources }}{{ if $index }}, {{ end }}'{{ $resource }}'{{ end -}}
{{- end }}

{{- /* The host of the platform console, which may not be empty. */ -}}
{{- define "heartwood.consoleHost" -}}
{{- required "console.host must name the console's host, which the Gateway of control.gateways serves" .Values.console.host -}}
{{- end }}

{{- /* The data plane addresses of control.gateways, which may not be empty. */ -}}
{{- define "heartwood.trustedProxySources" -}}
{{- if not .trustedProxySources -}}
{{- fail "control.gateways.trustedProxySources must name the addresses of the Gateway data plane" -}}
{{- end -}}
{{- .trustedProxySources | toJson -}}
{{- end }}
