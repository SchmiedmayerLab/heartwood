{{- /*
This source file is part of the Heartwood open-source project

SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)

SPDX-License-Identifier: MIT
*/ -}}

{{- /*
The admission policy of the gateway pods that one account creates in the sessions
namespace: the gateway pod of one session and its volume claim. A pod mounts Secrets of
its namespace, so the policy admits only the hosted gateway image with its fixed
commands, pairs the session's ServiceAccount with the session label and the session's
Secret, and lets only the init container mount that Secret. With hub, the account is the
Hub's, and the pod also carries the labels, annotations, environment and arguments of
JupyterHub's servers. Arguments: context, name, account, hub.
*/ -}}
{{- define "heartwood.gatewayPodPolicy" -}}
{{- $c := .context -}}
{{- $hub := .hub -}}
{{- $image := $c.Values.images.hostedGateway -}}
{{- $sources := ternary $c.Values.hub.trustedProxySources $c.Values.control.gateways.trustedProxySources $hub -}}
{{- $mounts := include "heartwood.hubMounts" $c | fromJson -}}
{{- $fixed := list "heartwood" "gateway" "serve" "--deployment" "/etc/heartwood/deployment/deployment.toml" "--ingress-mode" "identity-proxy" "--host" "0.0.0.0" "--port" "8888" "--tls-certificate" "/etc/heartwood/deployment/gateway-tls.crt" "--tls-key" "/etc/heartwood/deployment/gateway-tls.key" "--public-origin" -}}
apiVersion: admissionregistration.k8s.io/v1
kind: ValidatingAdmissionPolicy
metadata:
  name: {{ .name }}
  labels:
    {{- include "heartwood.labels" $c | nindent 4 }}
spec:
  failurePolicy: Fail
  matchConstraints:
    namespaceSelector:
      matchLabels:
        kubernetes.io/metadata.name: {{ $c.Values.sessions.namespace }}
    resourceRules:
      - apiGroups: [""]
        apiVersions: ["*"]
        operations: [CREATE, UPDATE]
        resources: [pods, persistentvolumeclaims]
  matchConditions:
    - name: {{ .account }}
      expression: request.userInfo.username == 'system:serviceaccount:{{ $c.Release.Namespace }}:{{ .account }}'
  variables:
    - name: pod
      expression: request.resource.resource == 'pods'
    - name: claim
      expression: request.resource.resource == 'persistentvolumeclaims'
    - name: session
      expression: >-
        variables.pod && has(object.metadata.labels)
        && 'heartwood.platform/session' in object.metadata.labels
        ? object.metadata.labels['heartwood.platform/session'] : ''
    - name: containers
      expression: >-
        !variables.pod ? [] : object.spec.containers
        + (has(object.spec.initContainers) ? object.spec.initContainers : [])
  validations:
    - expression: >-
        !variables.pod || (variables.session.matches('^[a-z0-9]{1,40}$')
        && has(object.spec.serviceAccountName)
        && object.spec.serviceAccountName == 'hw-gw-' + variables.session
        && object.metadata.labels['heartwood.platform/role'] == 'hosted-gateway'{{ if not $hub }}
        && object.metadata.name == 'hw-gw-' + variables.session{{ end }})
      message: a gateway pod carries its session label and the role hosted-gateway, and uses the ServiceAccount hw-gw-<session>{{ if not $hub }}, whose name it has{{ end }}
    # Clients reach a gateway by its name under the gateways' Service, which its serving
    # certificate carries.
    - expression: >-
        !variables.pod || (has(object.spec.hostname) && object.spec.hostname == 'hw-gw-' + variables.session
        && has(object.spec.subdomain) && object.spec.subdomain == {{ include "heartwood.gatewayService" $c | toJson }}
        && !has(object.spec.setHostnameAsFQDN))
      message: a gateway pod has the host name hw-gw-<session> under the gateways' Service
{{- if $hub }}
    # Network policies and Services select pods by label, so a gateway pod carries only the
    # labels of JupyterHub's servers and its own.
    - expression: >-
        !variables.pod || (object.metadata.labels.all(k, k in ['app', 'chart', 'component', 'heritage',
        'release', 'helm.sh/chart', 'heartwood.platform/session', 'heartwood.platform/role']
        || k.startsWith('app.kubernetes.io/') || k.startsWith('hub.jupyter.org/'))
        && (!('component' in object.metadata.labels) || object.metadata.labels['component'] == 'singleuser-server')
        && (!('app.kubernetes.io/component' in object.metadata.labels)
        || object.metadata.labels['app.kubernetes.io/component'] == 'singleuser-server'))
      message: a gateway pod carries only the labels of a JupyterHub server and its session labels
    # Some network plugins read pod annotations, such as additional networks. A mutating
    # webhook that adds annotations to new pods makes this rule refuse gateway pods.
    - expression: >-
        !variables.pod || !has(object.metadata.annotations)
        || object.metadata.annotations.all(k, k.startsWith('hub.jupyter.org/'))
      message: a gateway pod carries only annotations of JupyterHub
{{- else }}
    # Network policies, Services and the routes select pods by label, so a gateway pod
    # carries only its session labels and no annotation, which some network plugins read.
    - expression: >-
        !variables.pod || (object.metadata.labels.all(k, k in ['heartwood.platform/session', 'heartwood.platform/role'])
        && !has(object.metadata.annotations))
      message: a gateway pod carries only its session labels and no annotation
{{- end }}
    - expression: >-
        !variables.pod || (size(object.spec.containers) == 1
        && has(object.spec.initContainers) && size(object.spec.initContainers) == 1
        && !has(object.spec.ephemeralContainers)
        && variables.containers.all(c, c.image == {{ $image | toJson }}))
      message: a gateway pod runs one init container and one container of the hosted gateway image
    - expression: >-
        !variables.pod || (object.spec.initContainers[0].command == ['/usr/local/libexec/heartwood-hosted-configure']
        && !has(object.spec.initContainers[0].args) && !has(object.spec.initContainers[0].restartPolicy))
      message: the init container of a gateway pod runs only the configuration script
{{- if $hub }}
    - expression: >-
        !variables.pod || (!has(object.spec.containers[0].command)
        && has(object.spec.containers[0].args)
        && size(object.spec.containers[0].args) == {{ add 19 (mul 2 (len $sources)) }}
        {{- range $index, $value := $fixed }}
        && object.spec.containers[0].args[{{ $index }}] == {{ $value | toJson }}
        {{- end }}
        && object.spec.containers[0].args[17] == '--base-path'
        && object.spec.containers[0].args[16] == 'https://' + object.spec.containers[0].args[18].split('/')[2] + '.' + object.spec.containers[0].args[18].split('/')[3] + '.{{ $c.Values.hub.projectDomain }}'
        && object.spec.containers[0].args[18].matches('^/user/r[0-9a-f]{32}/[a-z0-9]([a-z0-9-]{0,30}[a-z0-9])?$')
        {{- range $index, $source := $sources }}
        && object.spec.containers[0].args[{{ add 19 (mul 2 $index) }}] == '--trusted-proxy-source'
        && object.spec.containers[0].args[{{ add 20 (mul 2 $index) }}] == {{ $source | toJson }}
        {{- end }})
      message: a gateway pod serves the session's deployment manifest behind the Hub's proxy with fixed arguments
{{- else }}
    - expression: >-
        !variables.pod || (!has(object.spec.containers[0].command)
        && has(object.spec.containers[0].args)
        && size(object.spec.containers[0].args) == {{ add 19 (mul 2 (len $sources)) }}
        {{- range $index, $value := $fixed }}
        && object.spec.containers[0].args[{{ $index }}] == {{ $value | toJson }}
        {{- end }}
        && object.spec.containers[0].args[16] == 'https://' + variables.session + '.{{ $c.Values.control.gateways.sessionDomain }}'
        && object.spec.containers[0].args[17] == '--base-path'
        && object.spec.containers[0].args[18] == '/'
        {{- range $index, $source := $sources }}
        && object.spec.containers[0].args[{{ add 19 (mul 2 $index) }}] == '--trusted-proxy-source'
        && object.spec.containers[0].args[{{ add 20 (mul 2 $index) }}] == {{ $source | toJson }}
        {{- end }})
      message: a gateway pod serves the session's deployment manifest at the root of its session host with fixed arguments
{{- end }}
    - expression: >-
        !variables.pod || variables.containers.all(c, !has(c.envFrom)
        && (!has(c.lifecycle) || (!has(c.lifecycle.postStart) && !has(c.lifecycle.preStop)))
        && (!has(c.workingDir) || c.workingDir == '/research')
        && (!has(c.env) || c.env.all(e, !has(e.valueFrom)
        && ({{ if $hub }}e.name.matches('^(JUPYTERHUB_[A-Z_]+|JPY_API_TOKEN|JUPYTER_IMAGE(_SPEC)?|MEM_(LIMIT|GUARANTEE)|CPU_(LIMIT|GUARANTEE))$')
        || {{ end }}(e.name == 'HOME' && e.value == '/tmp'))))
        && (!has(c.ports) || c.ports.all(p, !has(p.hostPort) && !has(p.hostIP)))
        && [has(c.livenessProbe) ? c.livenessProbe : {}, has(c.readinessProbe) ? c.readinessProbe : {},
        has(c.startupProbe) ? c.startupProbe : {}].all(p, !has(p.exec)
        && (!has(p.httpGet) || !has(p.httpGet.host)) && (!has(p.tcpSocket) || !has(p.tcpSocket.host)))
        && !has(c.volumeDevices)
        && (!has(c.terminationMessagePath) || c.terminationMessagePath == '/dev/termination-log')
        && (!has(c.terminationMessagePolicy) || c.terminationMessagePolicy == 'File'))
      message: a gateway pod sets only {{ if $hub }}the Hub's environment variables{{ else }}HOME{{ end }}, no host port, no lifecycle hook, no exec probe, no probe of another host and the default termination message
    # The gateway resolves Keycloak, the control service and the API server through the
    # cluster's DNS only.
    - expression: >-
        !variables.pod || (!has(object.spec.hostAliases) && !has(object.spec.dnsConfig)
        && (!has(object.spec.dnsPolicy) || object.spec.dnsPolicy == 'ClusterFirst'))
      message: a gateway pod resolves names through the cluster's DNS only
    - expression: >-
        !variables.pod || (has(object.spec.securityContext)
        && has(object.spec.securityContext.runAsNonRoot) && object.spec.securityContext.runAsNonRoot
        && has(object.spec.securityContext.seccompProfile)
        && object.spec.securityContext.seccompProfile.type == 'RuntimeDefault'
        && (!has(object.spec.securityContext.runAsUser) || object.spec.securityContext.runAsUser == 10001)
        && (!has(object.spec.hostNetwork) || !object.spec.hostNetwork)
        && (!has(object.spec.hostPID) || !object.spec.hostPID)
        && (!has(object.spec.hostIPC) || !object.spec.hostIPC)
        && (!has(object.spec.hostUsers) || !object.spec.hostUsers)
        && !has(object.spec.nodeName) && !has(object.spec.runtimeClassName)
        && variables.containers.all(c, has(c.securityContext)
        && has(c.securityContext.allowPrivilegeEscalation) && !c.securityContext.allowPrivilegeEscalation
        && (!has(c.securityContext.privileged) || !c.securityContext.privileged)
        && has(c.securityContext.readOnlyRootFilesystem) && c.securityContext.readOnlyRootFilesystem
        && has(c.securityContext.capabilities) && has(c.securityContext.capabilities.drop)
        && 'ALL' in c.securityContext.capabilities.drop && !has(c.securityContext.capabilities.add)
        && ((has(c.securityContext.runAsUser) && c.securityContext.runAsUser == 10001)
        || (!has(c.securityContext.runAsUser) && has(object.spec.securityContext.runAsUser)))
        && (!has(c.securityContext.runAsNonRoot) || c.securityContext.runAsNonRoot)
        && (!has(c.securityContext.seccompProfile) || c.securityContext.seccompProfile.type == 'RuntimeDefault')))
      message: a gateway pod runs as user 10001 without host access, with the default seccomp profile, a read-only root file system and no capabilities
    - expression: >-
        !variables.pod || (has(object.spec.volumes) && object.spec.volumes.all(v,
        (v.name == 'source' && has(v.secret) && v.secret.secretName == object.spec.serviceAccountName
        && !has(v.secret.items))
        || (v.name == 'work' && has(v.emptyDir) && has(v.emptyDir.medium) && v.emptyDir.medium == 'Memory')
        || (v.name == 'tmp' && has(v.emptyDir))
        || (v.name == 'home' && has(v.persistentVolumeClaim) && v.persistentVolumeClaim.claimName == 'hw-home-' + variables.session)
        || (v.name.startsWith('kube-api-access-') && has(v.projected) && size(v.projected.sources) == 3
        && v.projected.sources.exists(s, has(s.serviceAccountToken)
        && !has(s.serviceAccountToken.audience) && s.serviceAccountToken.path == 'token')
        && v.projected.sources.exists(s, has(s.configMap) && s.configMap.name == 'kube-root-ca.crt'
        && size(s.configMap.items) == 1 && s.configMap.items[0].key == 'ca.crt' && s.configMap.items[0].path == 'ca.crt')
        && v.projected.sources.exists(s, has(s.downwardAPI) && size(s.downwardAPI.items) == 1
        && s.downwardAPI.items[0].path == 'namespace'
        && s.downwardAPI.items[0].fieldRef.fieldPath == 'metadata.namespace'))))
      message: a gateway pod mounts only its session's Secret, a memory volume, a temporary volume, its volume claim hw-home-<session> and its ServiceAccount token
    # The init container writes the copies of the Secret into the memory volume, and the
    # container reads them only where the gateway expects them.
    - expression: >-
        !variables.pod || ({{ include "heartwood.exactMounts" (dict "container" "object.spec.containers[0]" "mounts" $mounts.main) }}
        && {{ include "heartwood.exactMounts" (dict "container" "object.spec.initContainers[0]" "mounts" $mounts.init) }})
      message: the containers of a gateway pod mount exactly the volumes and paths of the gateway layout
    - expression: >-
        !variables.claim || (object.metadata.name.matches('^hw-home-[a-z0-9]{1,40}$')
        && !has(object.spec.dataSource) && !has(object.spec.dataSourceRef)
        && !has(object.spec.volumeName) && !has(object.spec.selector))
      message: gateway volume claims are named hw-home-<session> and name no data source or volume
---
apiVersion: admissionregistration.k8s.io/v1
kind: ValidatingAdmissionPolicyBinding
metadata:
  name: {{ .name }}
  labels:
    {{- include "heartwood.labels" $c | nindent 4 }}
spec:
  policyName: {{ .name }}
  validationActions: [Deny]
{{- end }}
