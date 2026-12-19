<!--
This source file is part of the Heartwood open-source project
SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
SPDX-License-Identifier: MIT
-->

# Security and Controlled Data

Heartwood controls what an agent may do inside a research environment; the environment's identity, network, storage and data-governance controls remain the authoritative boundary.
No Heartwood configuration establishes institutional approval, HIPAA compliance, or readiness to process protected health information or other sensitive data.

## Threat Model

Heartwood treats the following as untrusted input: model output, tool output, research files, Skill content, external service responses, and, in an isolated deployment, everything the worker reports.
It trusts the operator who writes the [deployment manifest](index.md#deployment-manifest), the platform proxy that authenticates researchers, the gateway process and the host it runs on.
The threats it addresses are an agent that proposes harmful actions, content that injects instructions, other operating-system users and network clients reaching the gateway, and a worker that tries to claim authority it was not given.
A compromised host, platform proxy, model provider or sandbox control plane is outside what Heartwood can detect.

There are two execution shapes.
State placement is a separate choice: a deployment manifest without a `[worker]` table moves canonical state outside the research directory but keeps local execution.

### Local Execution

OpenHands tools run in the gateway process, as the operating-system user who started Heartwood.
The file editor rejects paths outside the project and inside `.heartwood/`.
Terminal commands are not confined: an approved command can read anything that user can read, including `.heartwood/` settings, installed Skills, session records, audit files and browser profiles, and can inspect same-user processes.

Local execution protects against other operating-system users and against callers without the [launch capability](#launch-capability).
It does not protect against the agent's own approved commands, other processes running as the same user, or a privileged administrator.
For that reason no review mode allows a terminal command automatically in local execution, and every reduced mode also requires the [credential gate](#model-credential-isolation).

### Isolated Worker

A deployment manifest with a `[worker]` table runs the complete OpenHands agent server, model client, tools and subprocesses as a worker inside an OpenShell sandbox on a local Docker engine.
The gateway, canonical state, deployment authority, provider credentials, signer material and management sockets stay outside the worker's mounts and process identity.
The worker receives only the inputs selected in the manifest and verified Skills, both read-only, plus a private writable workspace, home and temporary directory.

The isolated worker passes native qualification against Heartwood's patched OpenShell [sandbox gateway build](platform-requirements.md#sandbox-gateway); see [Testing and Evidence](../architecture/testing.md#installed-native-integration).
Heartwood checks a deployment's sandbox gateway only by the capabilities it reports; the operator compares the deployed build with the qualification record.

## Sandbox Enforcement

The sandbox and the surrounding infrastructure enforce everything that constrains code running inside the worker:

- filesystem access limited to the projected volumes, with inputs and Skills mounted read-only;
- a non-root process identity with `no-new-privileges` and every Linux capability dropped;
- Docker `network=none` for the worker container, with network access only through the sandbox's deny-by-default policy and inference transport;
- CPU and memory limits from the manifest and a process limit;
- substitution of the real provider credential outside the worker, which holds only an `openshell:resolve:env:` placeholder; and
- deletion of the sandbox when the gateway revokes the attempt.

Heartwood sets no expiry on the provider credential behind that placeholder.
Credential lifetime, rotation and detachment are the operator's OpenShell provider configuration; native qualification checks only that its own fixture's expired credential is refused.

The worker's attempt key, `SESSION_API_KEY`, authenticates only requests to that worker's own agent server.
Agent commands do not inherit it, but they run as the worker user that started the agent server, so code in the worker may be able to read the key from that process's start-up environment under `/proc`; native qualification records whether it can.
The key grants no authority beyond what code in the worker already has.

Heartwood does not inspect commands the worker runs.
In [`review-outside-effects`](#action-review), these controls are the only limit on what an automatically allowed command can do inside the worker.

## Gateway Enforcement

The gateway enforces everything that decides authority, independently of anything the worker reports:

- the deployment manifest's paths, ownership and policy ceiling, before any store opens;
- the three required capabilities reported for the sandbox gateway's one compute driver, which must be the implementation the manifest's `driver` selects, and stops with `HW-WORKER-001` otherwise; this relies on the gateway's self-report and does not verify its behavior, so the operator must still confirm that the deployed gateway is the [qualified build](platform-requirements.md#sandbox-gateway);
- outside inspection of the worker container, which rejects an unexpected image, a network other than `none`, privileged mode, any retained capability, a missing `no-new-privileges`, a shared host or container process, IPC, user or cgroup namespace, a device, a bind mount, mounts that expose withheld host paths, missing CPU and memory limits or process limit, and any security option other than `no-new-privileges`, AppArmor `docker-default`, or an SELinux `container_t` type with individual categories;
- admission of the sandbox's accepted policy hash and process generation against `sandbox_policy_sha256`;
- worker attempts bound to project, session, image, policy and input-manifest identity, journaled and fenced so that only one attempt can write a session;
- worker responses admitted only when every conversation setting equals what the gateway sent, so a worker cannot select the agent, model client, security analyzer or secret source the gateway constructs;
- a 120-second deadline per worker request and fixed size limits per response, with a fenced attempt on violation;
- action review, outside authorization and audit records, which a worker message cannot create or settle; and
- revocation of a fenced attempt and removal of its volumes, and of attempts left by an earlier gateway process at the next `gateway serve --deployment` start.

The [Kubernetes admission](../architecture/system.md#kubernetes-worker-admission) inspects the pods the OpenShell Kubernetes driver creates, also from outside the worker, and lists its accepted values next to the Docker values.
It differs from Docker inspection in these points:

- A pod has no network mode.
  Admission confirms that the driver's two NetworkPolicies exist with the driver's rules.
  It refuses any other NetworkPolicy of the namespace that selects the workload pod and has a rule.
  Cluster-wide and plugin-specific policies are not read.
  The Kubernetes API does not report whether the cluster's network plugin enforces the policies.
- The process limit is the kubelet's `podPidsLimit`, a node setting that no pod field reports.
- The cgroup namespace is not reported.
  Container runtimes on cgroup version 2 give each container a private one.
- The driver sets no AppArmor profile and no SELinux options, so the node's defaults apply.
  Admission refuses a pod that sets either, and the pod does not report the profile in effect.
  The `restricted` Pod Security level is the namespace's label; exemptions configured in the API server and pods created before the label was set are not visible to admission.
- A persistent volume claim can be backed by a host path.
  Only the cluster-scoped PersistentVolume shows that, and admission compares the claim names in the pod.
- CPU and memory limits are compared with the manifest for the `agent` container only.
  The driver sets none on the init containers and the supervisor pod.
- Admission reads the pods once.
  A principal with `pods/ephemeralcontainers`, `pods/exec`, or `pods/attach` in the namespace, or one that can patch pods, can change or enter a pod afterwards.
- [Staging](../architecture/system.md#kubernetes-worker-staging) runs in a pod, which cannot disable its own network.
  The gateway requires NetworkPolicies that select the staging pod, cover ingress and egress, and allow nothing, and it relies on the cluster's network plugin to enforce them.
  Only `networking.k8s.io` NetworkPolicies of the namespace are read; a cluster-wide or plugin-specific policy that allows traffic is not visible to the gateway.
- The staging pod runs as user `10002` with every capability dropped, where the Docker preparation container runs as user `0` with `FOWNER`.
  The staged files belong to user `10002`, so the worker, user `10001`, has no write permission on them.
- Admission does not compare container commands, node placement, or tolerations.
- The attempt key is a plain environment value in the workload pod and in its Sandbox resource.
  Every principal that can read them can read the key, as with `docker inspect` on Docker.

The platform must therefore provide an enforcing network plugin, a kubelet process limit, nodes on cgroup version 2 with a default AppArmor or SELinux confinement for containers, and access rules for the sandbox namespace.
For staging it must also provide, in the sandbox namespace, a service account `hw-staging` without permissions, a storage class `heartwood-attempt`, and NetworkPolicies that deny the staging pods all traffic.

An uncertain revocation keeps the attempt fenced and the session's writer ownership retained until outside reconciliation observes that its resources are gone.
After a recorded revocation, the next task can start a replacement worker in a new sandbox; it shares no credential, placeholder, conversation memory or workspace file with the revoked worker.
A gateway restarted with a changed worker image in its manifest continues a settled session in a replacement worker launched from that image; a session the earlier worker left waiting for review, running or paused is refused and continues in a new session.
Rotating the provider credential in the sandbox gateway does not update a worker that is already attached: its next model request fails and Heartwood records the provider failure, so nothing runs with a stale route.
After the gateway restarts and revokes that worker, the session continues in a replacement worker that attaches the rotated credential.
The system architecture describes [attempt ownership](../architecture/system.md#worker-attempt-ownership) and the [response limits](../architecture/system.md#budgets-and-deadlines).

## Action Review

The agent loop pauses before every registered action set.
The gateway then either waits for the researcher or records its own decision under the actor `gateway` and one named rule.
Model risk ratings and model-written summaries are not inputs to that decision.

| Mode | Allowed automatically | Applies when | Residual exposure |
|---|---|---|---|
| `review-all` | Nothing | Always | None beyond the researcher's own decisions |
| `review-changes` | A set containing only file views of paths the gateway resolved inside the project (rule `read.file-view`), or only task-tracker updates (rule `plan.task-tracker`), or one view the agent presents (rule `present.view`) | The model route is credential-free or platform-isolated, or the session runs in an isolated worker | Viewed file content reaches the model route without a per-file decision; an agent view appears without a decision |
| `review-outside-effects` | A set containing only file views, task-tracker updates, file edits and terminal commands (rule `sandbox.contained`), or one view the agent presents (rule `present.view`) | The session runs in an admitted, active worker attempt with a live lease | Code runs unreviewed on mounted inputs, can alter or delete the worker workspace, and can send content to the admitted model endpoint; an agent view appears without a decision |

An action set with any other tool, or with an action that the deterministic OpenHands policy-rail and pattern analyzers rate high or cannot assess, waits for the researcher in every mode.
Outside operations and result releases are never allowed automatically; see [Outside Authorization](#outside-authorization).
A researcher approval never overrides deployment policy, and no mode requires an outside approval before every local operation until an executor that mediates each operation separately from the worker is qualified.
[Actions and Audit History](../use/actions-audit.md#review-modes) describes how researchers select a mode and read automatic decisions.

### Deployment Ceiling

`allowed_action_review_modes` in the manifest's `[policy]` table lists every mode the deployment permits and must include `review-all`.
It can contain only modes the platform policy permits, plus `review-outside-effects` when the manifest has a `[worker]` section; any other entry stops the launch with `HW-DEPLOY-002`.
When it is omitted, those same modes are permitted.
A session in an isolated worker with no selection then uses `review-outside-effects`, so in-worker commands run without a researcher decision.
List the modes explicitly, and list only `review-all` until a mode has passed the [action-review evaluation](../architecture/testing.md#action-review-evaluation) for the deployment.

The gateway reads the ceiling from the manifest each time it loads the project.
A project policy can list fewer modes; the modes in force are those both lists permit.
A stored selection that the ceiling no longer permits is replaced by `review-all` when the project loads, recorded in each session before its next model dispatch and reported as `HW-SETUP-003`.
At decision time the ceiling is applied again, and any mode outside it, unknown, or not applicable to the session resolves to `review-all`.

Without a deployment manifest, the built-in workstation and container, Terra and Carina policies permit `review-all` and `review-changes`.
State is then inside the research directory, so the gateway keeps the researcher's selection in process memory and ignores any review mode in `.heartwood/config.toml`.
`--review-mode` on `heartwood` or `heartwood gateway serve` makes the same selection at start and stops with the reason when the ceiling, worker or credential gate refuses it.

### Deployment Policy

The manifest's `[policy]` table narrows the detected platform adapter's policy; it never replaces it.
At launch, Heartwood refuses a manifest whose policy permits a review mode, capability tier, credential backend, credential name or model endpoint the platform does not, or a lower aggregate count floor, with `HW-DEPLOY-002`.
A platform that offers **Other compatible service** already lets its own setup add any compatible endpoint and credential name, so on the workstation/container and Terra adapters a manifest may name such a route; on Carina it may use only the loopback and Stanford AI API Gateway routes.
`allowed_credential_backends` limits where provider credentials may come from: without `process`, interfaces cannot enter a credential and only bindings in the trusted launch environment resolve, and without `keyring` nothing is read from or saved to a system credential store.
`allowed_checkpoint_signer_profiles` limits the signer registry's profiles a project may select; a list with one profile fixes it, and a project cannot select or store another.
An omitted `allowed_action_review_modes`, `allowed_credential_backends` or `allowed_checkpoint_signer_profiles` would permit anything, so it follows the platform policy, and removing such a line widens the policy.
The optional `[requirements]` table makes a missing control a launch failure with `HW-DEPLOY-003`: `isolated_worker = true` requires a `[worker]` section, the separately mediated executor that review of registered tool calls does not replace, and `checkpoint_evidence = true` requires an `[evidence]` section in `required` mode.

`heartwood doctor --deployment`, the browser's project details and the notebook bridge's `project_readiness()` report the same effective policy, its source, the manifest digest and whether the manifest requires or configures an isolated worker and checkpoint evidence; `render_policy()` displays it in a notebook.
The gateway rereads the manifest before each command that can continue agent work.
A change that only narrows the policy applies before that command, and a change to the policy or to the review mode in force, whether it comes from the manifest or from a selection in any interface, is recorded as a `policy.decision.recorded` event before the session's next model dispatch.
Any other manifest change, including a change to `allowed_credential_backends` or the removal of a restricting line, stops dispatch with `HW-DEPLOY-004` until the gateway restarts, so loosening always requires the operator to restart under the changed manifest.

### Failure Behavior

The gateway asks the researcher whenever it cannot establish that a rule applies: the session is paused or the researcher's last command paused, denied or was refused; the selection, ceiling or credential boundary cannot be read; the worker attempt is missing, fenced, revoked or being replaced; the action set is not fully journaled; or the session has an unresolved outcome.
A decision is computed once, when the review request is journaled, and bound to the pending set's identity.
A set whose request was journaled before a restart or a mode change waits for the researcher.
An automatic decision that cannot be completed, for example because required checkpoint evidence is unavailable, is withdrawn: the journal records that it was not applied, and the set waits for the researcher.

## Outside Authorization

An outside operation is a request to a platform service prepared through a trusted embedding's adapter; a result release discloses that operation's result to the worker and its model route.
`heartwood gateway serve` installs the adapter for [research MCP servers](platform-contract.md#research-mcp-servers) when the deployment manifest lists MCP destinations and a worker.
Other services need an embedding launcher that supplies an adapter, as the native qualification fixture does.
Each needs its own researcher decision bound to the exact proposal digest, including the request, input digests, destination, worker identity, policy revision and a five-minute validity interval.
No review mode decides either one.

Before submission or delivery, the gateway rechecks the live worker attempt, current policy, validity interval and input contents.
The decision and dispatch intent are journaled before the service is contacted, and with managed evidence, retained outside the gateway first.
An approved operation is sent only by an exact retry of its own approval command; reads, reconciliation and restarts never send it.
A Heartwood approval is necessary, never sufficient: the destination service authenticates the caller and enforces its own authorization.
For a [platform job](platform-contract.md#platform-job-operations), the platform's proposal is untrusted text shown as the platform's, and a cancellation reaches the service with the target identifier from the gateway's record of an operation the session sent, never from the worker's text.
The [Platform Contract](platform-contract.md#outside-operation-admission) defines the embedding interface.

## Credentials

Provider and research service credentials are excluded from project configuration, browser storage, command arguments, durable session events, logs and audit exports.
Heartwood resolves process values, operator bindings, optional system-keyring entries or platform identity only for named provider calls.
Provider failures are reduced to a typed category before persistence, so raw provider exception text is not retained.
Custom compatible-service tokens remain process-only; project-scoped keyring persistence is explicit and requires a working system credential store.
For **Sign in with ChatGPT**, OpenHands owns the user-level OAuth credential and transport, and Heartwood stores only a non-secret subscription reference.

### Model Credential Isolation

The credential gate reports one boundary for the active model route:

| Boundary | Meaning | Reduced review outside an isolated worker |
|---|---|---|
| Credential-free | No model credential is placed in the Heartwood process, as with an unauthenticated local model server | Permitted |
| Application-scrubbed | The credential is in the Heartwood process but excluded from tool inputs, project state, terminal environments, interfaces, events, logs and audits | Refused; `review-all` applies |
| Platform-isolated | A separately authorized transport keeps the credential outside the identity that runs agent tools, with live synthetic qualification for that platform and model source | Permitted |

Application scrubbing is not process isolation: the local model client and tools share one operating-system identity.
No built-in adapter claims a platform-isolated model source.
An isolated worker never holds the provider credential, so `review-outside-effects` does not depend on this gate.

Local terminals receive an explicit environment instead of the gateway's: executable and virtual-environment paths, locale and terminal settings, temporary directories, selected CUDA and Slurm variables, thread limits and public certificate paths.
`TERMINAL_ENVIRONMENT_NAMES` in the gateway defines the exact names, and `HEARTWOOD_TERMINAL_ENV_ALLOWLIST` in the trusted launch environment adds comma-separated names.
Configured provider credential names and the gateway capability stay excluded even when listed; proxy variables are excluded unless explicitly listed.
The allowlist does not stop a local command from reading same-user process memory, credential files, keyrings or cloud metadata services.

A Heartwood-managed local model server listens on an owner-only Unix socket in an owner-only directory outside the project, with no TCP fallback.
That protects it from other operating-system users, not from same-user processes; an isolated worker cannot reach it.

Removing a credential from Heartwood settings does not revoke it at its issuer or in running processes.
Rotating a sandbox provider credential is not revocation: confirm acknowledged detachment or worker revocation, neither of which recalls requests already forwarded.
OpenShell's `stable_placeholder` provider capability allows value-only rotation without replacing the worker; qualify it against the deployed gateway before relying on it.

### Repository Secret Scan

The **Secret Scan** workflow runs a pinned, checksum-verified gitleaks release and reports findings in redacted form.
Pull-request and main-branch validation scan the history reachable from the commit they validate.
A scheduled run every day at 10:17 UTC, and every manual run of the workflow, scans the complete history of every branch and tag, including branches without a pull request.
That run fails when its checkout lacks a branch or tag the repository advertises, so a partial checkout cannot pass as a complete scan.
A finding fails the workflow without printing the matched value.
Removing a detected secret from history and rotating it remain manual incident steps; a scan does not show that a value was never exposed.

## Gateway Ingress

The gateway accepts traffic through one configured ingress mode:

- `direct-loopback` binds to loopback and rejects forwarding headers;
- `jupyter-proxy` binds to loopback, requires the exact external origin and stripped prefix, and validates the route metadata of `jupyter-server-proxy`;
- `trusted-proxy` accepts only configured source ranges with one complete forwarded client, host, protocol and prefix set, and can require an exact non-secret identity assertion header; and
- `identity-proxy` binds to a non-loopback address, accepts only configured source ranges, keeps the external base path, and verifies the researcher as described in [Researcher Identity](#researcher-identity).

Every mode validates host, origin, WebSocket origin, path, query encoding and base path, and rejects duplicated security headers, undeclared forwarding metadata, encoded or traversing paths and wildcard origins.
Request bodies are limited to 1 MiB of UTF-8.
Browser responses set a restrictive content security policy, same-origin framing, no referrer, MIME-sniffing protection, and a permissions policy that disables camera, geolocation and microphone.
In `identity-proxy` mode the forwarded client, host, protocol, port and prefix headers are optional.
The host, the first protocol value, the first port value and the prefix must match the external origin and base path when present; `X-Real-IP` and `X-Forwarded-Server` are accepted and unused.
A top-level `GET` navigation to the gateway's root, `identity/login` or `oauth_callback` may arrive from another site in that mode, because a sign-in returns through the identity provider.
Heartwood does not terminate public TLS.
With `--tls-certificate` and `--tls-key`, `heartwood gateway serve` accepts only TLS connections on its port, so a proxy can reach it over TLS and must verify its certificate; the options require an `https` public origin.
Outside `identity-proxy` mode Heartwood does not authenticate end users; the platform proxy must do so and strip client-supplied forwarding and identity headers.

## Activity Listener

The [activity listener](platform-contract.md#activity-and-drain) runs only when the deployment manifest contains an [`[activity_listener]`](../reference/configuration.md#activity-listener) table, and listens on its own address and port.
It accepts only TLS 1.3 with a client certificate that chains to `client_ca_file` and whose subject equals `client_subject` exactly.
A connection without a certificate, with a certificate from another authority, or with another subject is closed before the gateway reads a request, so no call is answered.
The listener does not check certificate revocation; a compromised client key is replaced by issuing the listener's authority anew.
Its caller can read the activity report and close session command admission for at most `reopen_after_seconds` per drain, and nothing else: it cannot send commands, read sessions or change settings.
The report contains counts, ages and times only.
The gateway contains no platform-specific caller authentication, and the listener needs no platform account rights.
Network policy should admit only the platform's control service to the listener port.

## Launch Capability

Every API request, server-sent event stream and WebSocket requires a process-lifetime capability.
`heartwood gateway serve` prints one launch link after it owns a listening socket; the browser removes the fragment token and exchanges it once through `POST /launch` for a capability kept in tab-scoped `sessionStorage` under the gateway base path.
The browser sends it in `X-Heartwood-Capability`, or in the first WebSocket frame within five seconds and 8192 bytes; no cookie is set and redirects are rejected.
Automation supplies the capability through `--capability-fd`, at most 4096 bytes, which the gateway reads and closes; environment delivery is rejected.
Access logging is disabled, and a request without the capability receives `HW-INGRESS-003`.

The capability separates the researcher's browser from other operating-system users and from requests that lack it.
It does not separate the researcher from same-user processes, from scripts on the same origin, or from another person sharing the account.
Every accepted command records the launching principal, `human`, as its actor; a command cannot claim another actor, and the actor `gateway` is reserved for automatic review decisions.
Use separate authenticated origins for mutually untrusted projects; in Jupyter proxy mode, notebook content on the same origin is trusted.

## Researcher Identity

With `identity-proxy` ingress the gateway is a confidential OpenID Connect client bound to one subject of one issuer by the manifest's [`[identity]` table](../reference/configuration.md#identity).
The subject may take any form the provider issues, such as a UUID, `auth0|...`, a number, an opaque string or an e-mail address.
It replaces the launch link: every API request, server-sent event stream and WebSocket needs a sign-in capability or an access token, and a request with neither receives `HW-INGRESS-004`.

A browser that opens the gateway's URL is redirected to `identity/login` and from there to the provider's authorization endpoint with a `state`, a `nonce` and a PKCE challenge.
The gateway seals these values into the sign-in cookie with a key that exists only in its process, and keeps no record of a sign-in in progress.
A gateway at the root of an `https` public origin names its sign-in and login cookies `__Host-heartwood-sign-in` and `__Host-heartwood-login`, so the browser accepts them only from that origin; a gateway under a base path or on an `http` origin names them `heartwood-sign-in` and `heartwood-login`.
The provider returns the browser to `oauth_callback`, which accepts the request only with that cookie, unaltered, at most ten minutes old, with a `state` equal to the sealed one and not used before.
The gateway then redeems the code with its client secret, verifies the ID token and removes the cookie.
The gateway accepts RS256 and ES256 signatures made with the provider's published keys, and requires the configured issuer, an audience that names its client, an unexpired lifetime, the `nonce` of this sign-in and the bound subject.
An access token that is a JSON Web Token must carry the same issuer and subject and name the client as audience or authorized party.
The browser then receives a one-time launch token in the URL fragment and exchanges it at `POST /launch` for a capability of that sign-in, which it sends as in the [launch capability](#launch-capability) flow.
A sign-in ends when its refresh token expires, when the provider reports that time, and otherwise when its access token expires.

Other clients send `Authorization: Bearer` with an access token of the same issuer whose `aud` is exactly the gateway's client, as a string or a one-element list, and whose `sub` is the bound subject.
A token that also names another audience, such as another project's client, the platform console or `account`, is refused, so the gateway never holds a token that another service accepts.
An event stream or WebSocket that a bearer token opened closes when the token expires, and the client opens it again with a new token.
The gateway accepts a request with a token up to 30 seconds past its expiry, for clock differences, but opens no stream with such a token.
A token that carries a `nonce`, `at_hash` or `c_hash` claim, or a `typ` claim of `ID`, is an identity token and is refused as a bearer token.
The gateway compares the token's `iss` and `sub` claims with the bound issuer and subject exactly, character for character, for the browser sign-in and for bearer tokens.

Every accepted command records the researcher's actor, `oidc-` followed by the hexadecimal HMAC-SHA-256 of the issuer, a zero byte and the subject, each encoded as UTF-8, under the deployment's actor key.
The same subject at two issuers yields two actors, two deployments with different keys yield two actors for the same researcher, and a command cannot claim another actor.
Session events, audit records and audit exports carry this actor and neither the subject nor the issuer.
Skill installation, decision and removal records name the same actor.
Without the key, knowing an issuer and a subject, such as an e-mail address, is not enough to compute the actor.
Every gateway of the deployment holds the key in a file, so whoever can read a gateway's files can compute the actor of any researcher whose subject they know.

The operator provides the key as a credential, the file that `actor_key_file` names in the [`[identity]` table](../reference/configuration.md#identity), and the gateway does not start without it.
Keep a backup of the key with the deployment's other credentials.
A lost key cannot be recovered: a gateway with a new key records new actors, and nothing links them to the earlier records of the same researcher.
Replacing the key has the same effect, so a rotation starts a new series of actors for every researcher; keep the old key to compute the earlier actors when a researcher's records must be found.
Of the gateway's files, only the deployment manifest, which the operator protects, contains the subject.
A platform that places the subject in the gateway's base path or public origin exposes it in URLs, the redirect URI and proxy logs; on the reference platform, each session host carries a random session identifier, and the gateway serves at the root of that host.

After a browser sign-in, the session header shows **Signed in as** with the identity token's `name` claim, or else its `preferred_username` claim, as a display value.
The gateway keeps that value in memory with the sign-in, removes control and format characters other than the zero-width joiners, shortens it to 128 characters, and never writes it to session records, audit records or exports; it identifies nobody and authorizes nothing.
A request with a bearer token has no identity token, so it has no display value.

Records that name the same researcher by another actor, such as the subject itself, remain readable and are not rewritten.
An outside approval that was authorized under another actor and not dispatched is not dispatched for the current actor: a retry of that approval is refused with a message that it was recorded for another actor, and the researcher denies it to withdraw it.

### Sign-In Checks

The gateway asks the provider whether each browser sign-in in use still holds, with a refresh grant, every `session_check_seconds` of the [`[identity]` table](../reference/configuration.md#identity), 30 seconds by default.
A sign-in counts as in use while a request presents its capability or one of its event streams or WebSockets is open.
In the background, the gateway refreshes each sign-in that was in use since the previous check.
A sign-in that was not in use is not refreshed in the background; the next request that presents its capability, including the opening of an event stream, waits for a refresh first when the sign-in's last check is older than the interval.
Such a request waits at most five seconds for a check of another request or of the background that is in progress; after that it receives `HW-INGRESS-005` and is not served.
When the provider refuses the refresh, because the researcher signed out, an administrator ended the session or the session expired, the gateway ends the sign-in.
Its event streams and WebSockets then close within about one second, later requests with its capability receive `HW-INGRESS-004`, and the service tokens exchanged for it are discarded.
An agent turn that runs at that moment keeps running, and its calls to platform services that need a service token are refused with `HW-INGRESS-004` while no other sign-in is live.
After a sign-out at the provider, a gateway therefore stops serving that sign-in within one interval and about one second.
A sign-in that nothing uses is not checked, so an agent turn that runs without an open tab keeps the service tokens exchanged for it after a sign-out until they expire, at most five minutes on the reference platform, and its next exchange is refused.

A refresh extends the provider's session.
While a tab keeps an event stream open, the gateway refreshes its sign-in at every check, so the provider's idle timeout does not end the session of an unattended workstation with an open tab; the session lasts until a sign-out, until an administrator ends it, or until the provider's maximum session lifetime.
Shorten that maximum at the provider where unattended workstations are a concern.

While the provider cannot be reached, the gateway keeps every sign-in until its own expiry and serves its requests, because it cannot tell an outage from a sign-out.
A request whose own check finds the provider unreachable is served, and for the next five seconds requests of every sign-in are served without asking the provider.
A request that needs a check therefore waits at most about 15 seconds: up to five seconds for another check in progress and the provider timeout of about ten seconds.
The background check asks again at the next interval, and ends its round at an unreachable or slow answer, so the other sign-ins in use wait for the next interval.
For these checks, a timeout or rate limit answer, a server error or redirect from the token endpoint, and an answer the gateway cannot use count as unreachable.
A sign-out at the provider during an outage therefore takes effect at the first check after the provider answers again.

### Service Tokens

A platform service whose [destination](../reference/configuration.md#mcp-destinations) or [planning table](../reference/configuration.md#planning-service) declares a `token_exchange` receives a token that the gateway obtains by OAuth token exchange.
The gateway authenticates as its client and presents the researcher's access token as the subject token, with the scope and audience from the manifest; neither value comes from a request, the agent or project content.
The service receives a token with its own audience, the gateway's client as authorized party and the researcher as subject, as the [platform contract](platform-contract.md#service-tokens) specifies.
The subject token is the access token of the latest browser sign-in, which the gateway refreshes; while no browser sign-in is live, it is the latest-expiring access token that a client presented as a bearer token, until that token expires.
The gateway sends an exchanged token only when its issuer, its single audience, its authorized party and its subject are the ones requested; otherwise it reports the provider as unusable.
An exchanged token that expires within 30 seconds is reported as unusable.
The gateway uses an exchanged token until 30 seconds before it expires and discards it when the sign-in it was exchanged for ends.
Without a live sign-in the gateway requests no token, and a call to that service is refused with `HW-INGRESS-004` until the researcher signs in again.
A refusal by the provider is reported as `HW-INGRESS-004` and an unreachable provider as `HW-INGRESS-005`, both without the provider's text.

### Token Handling

The gateway keeps the researcher's access and refresh tokens, exchanged service tokens, the client secret, authorization codes and capabilities in process memory.
They are not written to project files, protected state, events, audit exports or logs, and they are not passed to agent tools or to the model.
Without a [`[worker]`](../reference/configuration.md#deployment-manifest) table, agent tools run as the gateway's operating-system user and can read the client secret file and, where the operating system permits it, the gateway's memory.
A deployment with `[identity]` should therefore also configure a worker.

- One gateway accepts one subject of one issuer; a token of any other person, or of the same subject at another issuer, is refused.
- A restart of the gateway ends every sign-in, and the researcher signs in again.
- The gateway holds at most eight sign-ins and drops the oldest beyond that.
- A sign-in completes only in the browser that started it; a second sign-in started in the same browser replaces the first.
- The login cookie that the callback sets for one minute authorizes nothing; it lets the page load once so that it can exchange the launch token.
- The launch token in the URL fragment and the capability in the browser's session storage are readable by every script on the gateway's origin.
- Gateways of several researchers that share one origin under different paths are therefore separated only while nothing else on that origin serves pages a researcher controls.
- Static responses forbid framing, so another page cannot embed the gateway; a script on the same origin can still open the gateway in another window and read its launch token.
- With an `http` public origin, the authorization code, the launch token, the capability, bearer tokens that clients present and the cookies cross the network between the client and the proxy unencrypted, and the cookies carry no `Secure` attribute.
- An event stream or WebSocket closes about one second after the sign-in that opened it ends, or after the bearer token that opened it expires.
- An unsigned token, a token signed with a shared secret, and a token signed with a key the provider does not publish are refused.
- When the provider cannot be reached or answers with an unusable document, the request receives `HW-INGRESS-005` without the provider's text, and the gateway asks the provider for its discovery document or keys again after five seconds at the earliest.

## Platform Console

The [Kubernetes reference platform](../architecture/reference-platform.md) runs a platform console that signs people in as the confidential OpenID Connect client `heartwood-console`, on its own host.

### Console Sign-In

A sign-in uses the authorization code flow with PKCE, a `state` and a `nonce`.
The console seals these values into the cookie `__Host-heartwood-console-sign-in` with a key that exists only in its process; the cookie is `HttpOnly`, `Secure`, `SameSite=Lax` and `Path=/`, lives ten minutes, and each `state` is accepted once.
`Lax` lets the cookie arrive with Keycloak's redirect, a top-level navigation from another site.
The callback redeems the code with the client secret and verifies the identity token: an RS256 signature with the realm's published keys, the issuer, the console as audience, the console as authorized party when the token names one or names several audiences, the lifetime and the `nonce` of this sign-in.
The console remembers each `state` whose code gave tokens for ten minutes, up to the 1024 most recent, and refuses it at a second callback; a callback whose code Keycloak refuses leaves no record.
The console keeps the access and refresh tokens, a CSRF token and the last exchanged control service token in process memory, under a digest of the session cookie's random value, and does not keep the identity token.
The session cookie `__Host-heartwood-console` is `HttpOnly`, `Secure`, `SameSite=Strict` and `Path=/`, without `Max-Age`, and the browser accepts it only from the console's host.
A navigation to `/oauth/sign-in` from the console's own page in a browser with a console session starts a sign-in that replaces that session when it completes; the old cookie value then authorizes nothing.
This start carries the `Strict` cookie, and the transaction holds a digest of its value, because Keycloak's redirect to the callback may not carry it.
A navigation to it from another site carries no `Strict` cookie, so its sign-in adds a session and replaces none.
The new session counts toward the person's bound of five sessions.
Tokens never reach the browser's storage, a response or a log line of the console; the console's access log lines leave out the query, which carries the authorization code at the callback.
A Gateway data plane that logs request paths with their query records the callback's single-use code and `state`; the code is bound to the sign-in's PKCE verifier and redeemed only with the client secret.

Pages and their assets load without the session cookie and carry no data; the page asks `GET /api/session` for the signed-in person and the CSRF token.
A session ends with its refresh token, when Keycloak refuses a refresh, at a sign-out, and when the console restarts.
The console keeps at most five sessions of one person and 1000 in all, and ends the least recently used beyond either bound.
A sign-in that creates no session after its code was redeemed, because its identity token does not verify or its `state` was used meanwhile, keeps its tokens in no session; the console discards them, and they never leave its memory.

### Console Requests

Pages of sibling hosts on the same site, such as session hosts under the same domain, still send `SameSite=Strict` cookies.
Every state-changing request with the session cookie therefore also needs an `Origin` equal to the console's origin, the content type `application/json` and the session's CSRF token in `X-Heartwood-CSRF`, which the console compares in constant time.
A request that carries both the session cookie and an `Authorization` header is refused.
The command line client sends a bearer token whose `aud` is exactly `heartwood-console`, as a string or a one-element list, whose authorized party is `heartwood-cli` and whose `typ` is `Bearer`.
A token that also names a project's client or `account` is refused, so a token that a gateway accepts never reaches the console, and the reverse.
The console exchanges the session's access token, or the bearer token, for a token of the control service with the scope `svc-control`, and the control service authorizes every call.
`GET /api/deployment` needs no sign-in and answers with the commit of the installation's published images, whether the installation is a development preview and whether Keycloak delegates sign-in to an identity provider, and with nothing about a person or a project.
Every response carries `Content-Security-Policy: default-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'`, `X-Frame-Options: DENY`, `X-Content-Type-Options: nosniff`, `Referrer-Policy: no-referrer` and `Strict-Transport-Security: max-age=31536000`; API and sign-in answers carry `Cache-Control: no-store`.

### Console Projects and Sessions

The control service answers `GET /v1/projects` with the projects of which the person that the console token names is a member and that person's own session in each; it reads the person from the signed token alone, and no parameter names another person or session.
A project token is refused there.
Every launch, stop and deletion that the page sends is decided again by the control service when it arrives.
A forged console request that names another researcher's session is refused, as is one for a project of which the caller is not a member.
An administrator is the exception: the administrator role may act on any member's session with a recent sign-in.
The page renders only system views that it builds from the projection, and it sends an operation only after the person confirms its review, whose confirm control stays inert until the pointer is placed anew, as a session's Allow does.
Its link to a running or draining session opens only an `https` origin from the projection.
A visible console tab asks for the projects every 30 seconds, and more often while a session changes, so the console refreshes the session's tokens before they expire.
Each refresh renews the Keycloak session, so an open, visible console tab keeps the person signed in to the console and to the session gateways until the Keycloak session's maximum lifetime, also when nobody uses the workstation.
A hidden tab asks nothing until it is shown again, so while it is hidden the Keycloak session's idle timeout applies as without the console.

### Project Administration

The administration document lists project members, roles and budget amounts for each project the caller belongs to, or for every project when the caller is a platform administrator.
Only administrators with a recent sign-in may create a project or set an allocation.
The proposal and the operation each check authorization and the sign-in time independently.
The console requests a new proposal when the reviewed project changes in a refresh.
Control checks the confirmed operation and its effects against the caller's stored proposal in the transaction that accepts or applies it.
A stale review requires a new confirmation. The initial journal entry records the confirmed proposal digest.

In `control.registryMode: values`, the document offers no administration changes and the control service refuses project, member, invitation, role and allocation changes or requests.
Launch, stop and deletion remain available to authorized callers.
Hosted gateways retain the control destination in both modes.
In managed mode, a project token can request a researcher invitation, member removal or an allocation for that session's own project.
The service refuses role changes, owner invitations and new project requests from project tokens.

### Console Decisions

The page lists only the waiting requests that the control service names for the person in `GET /v1/requests`, with the decisions that the control service offers; it sends a decision only after the person confirms its review, which shows the requested change and the exact decision.
A request that an agent sent is shown as text and facts, never as a view of the agent.
An invitation request names its recipient's address only to its decider; an administrator who may only deny it sees whether it is bound to an address.
The code of an invitation that an approval issues reaches the page only in the answer to that approval, is shown once, and stays in the page's memory until the person closes it.
A sign-out, a reload, leaving the page or the end of the console session removes it for good; while a code is shown, the browser asks before a reload or a navigation away from the page.
The console removes the code and signs out locally before opening the identity provider's sign-out page.
If the browser cancels that navigation, the signed-out console keeps a link to finish signing out at the provider.
The page waits 75 seconds for a decision's answer, longer than the console waits for the control service, and treats a decision without an answer as lost.
When the answer to an invitation approval is lost, the page does not send the approval again, because the invitation may have been issued; an owner of the project or an administrator can revoke an open invitation.

### Recent Sign-In

The control service refuses a decision on a request, and a change that only the administrator role allows, when the exchanged token's `auth_time` is older than `control.recentSignInSeconds`, and journals each refused request it receives; a browser attempt that the console asks again after a refresh can therefore write two refused entries.
For a browser session, the console then refreshes its tokens and asks once more when the new token carries a later sign-in time, and otherwise answers with the URL of a fresh sign-in, which asks Keycloak for the password with `max_age=0`.
When Keycloak delegates sign-in to an institution's identity provider, as Institutional Sign-In in `reference-platform/README.md` describes, `auth_time` is the time of the last password entry at the provider, and Keycloak refuses every answer of the provider without it.
A fresh sign-in then sends `prompt=login` and a `max_age` of `control.recentSignInSeconds` instead, which Keycloak forwards, refusing the provider's answer when its `auth_time` is older, so a provider that ignores `prompt=login` and `max_age` ends the fresh sign-in with an error once its last authentication is older than the bound.
The bound follows the provider's clock, and the control service refuses an `auth_time` more than a minute ahead of its own.
`auth_time` is a property of the Keycloak session: a password entry in any client of the session, such as a fresh sign-in in another tab, makes every token of that session recent at its next refresh or exchange.
A stolen console cookie or refresh token therefore passes the bound as soon as the person enters the password anywhere in that session.
The bound limits how long after a password entry a decision can happen; it does not bind the decision to the device where the password was entered.
A device sign-in reuses a live browser session without asking for the password.
A device sign-in that someone else started and the person confirmed after a recent password entry gives a token that passes the bound; the consent page, which names the console scope, is the only barrier.

### Command Line Platform Commands

[`heartwood platform`](../reference/cli.md#platform-sessions-and-requests) calls the console API with a bearer token of its own device sign-in for the scopes `openid` and `svc-console`, never together with a project's scope.
Routine commands store only the refresh credential in macOS Keychain or Linux Secret Service, scoped to the console origin, issuer, client and console scopes.
Access tokens stay in process memory, and a provider-issued replacement refresh credential replaces the saved one before a routine command calls the console.
On Linux, a process running as the same user can access that user's unlocked Secret Service collection.
Use `--ephemeral` to keep a routine command's sign-in in process memory.
The CLI requires one of these operating system stores for persistence and has no plaintext fallback.
CLI `sign-out` removes the local refresh credential for the connection.
Console sign-out ends the Keycloak session; an institution's identity provider to which Keycloak delegates sign-in keeps its own session.
A launch, stop, deletion or decision is sent only after the person types `yes` at a terminal, and is refused when standard input is not a terminal; no option skips the confirmation.
Every decision starts a new device grant and keeps its tokens in process memory.
Before a decision, the command asks the person to confirm the code in a private window or a browser without a session, because a device sign-in in a browser with a live Keycloak session gives a token with that session's sign-in time; the control service's bound then refuses an old one, and the command prints the console's fresh sign-in.
A process running as the person can type a terminal confirmation.
A decision also requires the person to complete the new device grant in their browser.
Device-code phishing is the limit stated under [Recent Sign-In](#recent-sign-in): whoever started a code that the person confirmed after a recent password entry holds a token with the person's decision rights until the bound passes.
The console forwards a command line call with `X-Heartwood-Interface: cli`, and the control service records the channel `cli` in its journal; it accepts the header only with a console token, and the header grants nothing.

### Console Sign-Out

A sign-out ends the console session first and then posts the session's refresh token with the client secret to Keycloak's logout endpoint, which ends the whole Keycloak session, with every gateway sign-in in it; Keycloak accepts an expired refresh token while the session lives.
The gateways then end their sign-ins within their [check interval](#sign-in-checks).
A running agent turn can no longer exchange service tokens, and its calls to the control, data and job services fail once its exchanged tokens expire, at most five minutes on the reference platform; the console states this next to its sign-out button.
When the console holds no session for the cookie, after a restart or an eviction, or when Keycloak refuses the refresh token, the console sends the browser to Keycloak's end-session endpoint, where the person confirms the sign-out.
When Keycloak cannot be reached, the console ends its own session, reports that the identity provider session could not be ended, and offers the end-session endpoint; the gateways keep their sign-ins until Keycloak answers again, as [Sign-In Checks](#sign-in-checks) describes.

### Gateway Data Plane

The console and the session gateways of the reference platform are served behind one Gateway of the Kubernetes Gateway API.
Its data plane terminates TLS for every session host and the console host, so it sees the traffic of every researcher, and it verifies the serving certificates of the gateways and the console against the platform CA.
The ServiceAccounts of the data plane pods and of the console cannot get, list or watch Secrets, pods or volume claims in `heartwood-sessions`, which `test_hosted_gateways.py` checks on the local cluster.
The Envoy Gateway release that the local cluster pins grants its controller get, list and watch on Secrets, ConfigMaps and Services and get, list, watch, patch and update on pods in every namespace.
The controller can therefore read every Secret of the installation, among them the platform CA key, the Keycloak client secrets, the researcher identifier and actor keys and each gateway Secret in `heartwood-sessions`.
It can also change the mutable fields of a gateway pod, such as its container image or the labels that its session Service selects; the admission policy `heartwood-control-gateways` confines only what the control service's account creates and updates, so it does not apply to the controller's changes to gateway pods.
The controller is trusted for the whole platform.
With another Gateway implementation, the rights of its controller apply instead.

### Platform Backups

A backup of the reference platform's state holds the Secrets of the namespace `heartwood-platform` and every volume of the platform.
It contains the Keycloak database with its credentials and signing keys, the LiteLLM master key and virtual keys, the key of the platform CA, the actor key, the researcher identifier key, the operator's Secrets, the project data in the object store and every session's home volume.
Whoever can restore a backup into a cluster administers that platform and reads its data, so access to backups needs the protection of the deployment's most sensitive credentials.
On GKE, access is the roles of Backup for GKE in the project, as the section Protection of Backups of `reference-platform/infrastructure/gke/README.md` describes.
A restore returns members, users, client secrets, model keys and Keycloak sessions as they were at the backup: a member who was removed afterwards is a member again, and a secret that was rotated afterwards has its earlier value.
After a restore, repeat the removals and rotations made since the backup.
The copy that the cluster tests' `volume_copy.py` writes holds the same content in the clear and is for test clusters with synthetic data only.

## Model Content

Prompts, selected project content, tool results and summaries go to the active model route.
Policy denies unlisted endpoints, but infrastructure egress controls and provider agreements are authoritative; confirm data eligibility for the exact endpoint, account, model and deployment.

The browser renders agent responses as untrusted GitHub-Flavored Markdown: it removes raw HTML and unsafe link protocols, does not fetch model-provided images, shows invisible control characters, and opens external links only on explicit action without a referrer.

The GPU runtime's optional outlines cache is disabled by default and does not use `diskcache`.
Do not enable unbounded runtime caches, share them between users, or place them inside an agent-writable project.

## Skills and Instructions

Reviewed external Skill packages install only from deployment-approved TUF roots, after verification of signatures, expiry, rollback state, target hashes, the complete file manifest, declared policy and OpenHands compatibility.
Approval binds the exact tree digest, installation is atomic, and a signed revocation prevents later activation.
Only the deployment-owned system Skill registry can approve a digest for controlled data.
The agent receives each verified active Skill directory individually, never a parent directory that OpenHands would scan for more Skills.
Content placed beside an installed Skill in the project store, including another Skill directory or an interrupted installation, is not loaded; Heartwood names it in the Skill list, in `heartwood doctor` and in the gateway log.
Release-bundled Skills must match the complete-tree digests pinned in the Heartwood release; an edited or missing bundled Skill stops Skill use, and unpinned entries beside them are reported and never loaded.
Container and worker images install that directory and the pin root-owned.
Source checkouts and native installations leave both writable by the runtime user, so the pin detects drift there but cannot stop that account, or a terminal command it approves, from rewriting the installation.
Verification establishes source and integrity, not that instructions are safe for a dataset; see [Skill Trust and Distribution](../architecture/skills.md).

## Audit Data

The audit log is hash-chained and its export is scrubbed, but operational metadata can still be sensitive; store and delete it under the project's records policy.
A signed checkpoint authenticates one export against a key obtained through a separate channel.
It does not enforce retention or prove that no events were removed before it was created.
Managed evidence additionally verifies each checkpoint against independently retained history, and the signer, not the gateway, publishes checkpoint ordinals.
See [Audit Checkpoints and Retention](audit-checkpoints.md).

## Security Limits

Native qualification runs synthetic and benign workloads, and no deployment of Heartwood is qualified for sensitive or regulated data.
Synthetic qualification, CI validation and a running sandbox are evidence for an institutional review, not institutional approval.
Review modes do not constrain a compromised isolated worker, which can act inside its sandbox without an approval.
A released outside result reaches the model as a user-role message; the envelope that labels it is not an instruction boundary.
Outside `identity-proxy` ingress Heartwood does not verify individual identities.
Heartwood does not attribute commands to individual people behind one gateway or replace platform authorization.
Heartwood provides no quarantine, steward-approved output release, encrypted execution storage or records-system retention enforcement.

## Deployment Security Checklist

Confirm each control before researchers add project data, and again after each update:

- authenticate every user before they reach the execution environment, and isolate projects and users with platform permissions;
- keep the gateway on loopback, behind one configured authenticated proxy, or in `identity-proxy` mode behind a proxy with a declared source range, and keep the launch link and capability private to the researcher;
- deny network egress except reviewed model and package endpoints;
- keep provider secrets in a keyring, mounted secret or managed identity, and production checkpoint keys in an independently authorized signer;
- list `allowed_action_review_modes` explicitly, with only the modes evaluated for the deployment;
- for an isolated worker, confirm that the sandbox gateway is the [qualified build](platform-requirements.md#sandbox-gateway) and record its version;
- pin release artifacts, images, model revisions and Skill versions;
- collect content-minimized operational logs outside project outputs;
- validate backup, retention, deletion and incident-response procedures; and
- complete synthetic end-to-end validation before any controlled-data decision.

Describe a deployment as suitable for a data class only when the institution can point to the platform controls, agreements, security review and validation evidence for it.
