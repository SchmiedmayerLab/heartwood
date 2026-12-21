<!--
This source file is part of the Heartwood open-source project
SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
SPDX-License-Identifier: MIT
-->

# Reference Platform

The Kubernetes reference platform implements the platform side of the [Platform Contract](../operate/platform-contract.md) for synthetic and open data.
One Helm chart installs it, with values for a local kind cluster and for the GKE cluster that `reference-platform/infrastructure/gke` defines; only cluster-specific values differ.
It starts one Heartwood gateway for each researcher and project, runs each worker through the OpenShell Kubernetes driver, serves project data, runs batch jobs, routes inference, and keeps estimates, allocations and spending.
Platform identity, project access, billing attribution and spending enforcement stay in the platform; Heartwood reads them and links them to its own approval records.
Independent platforms implement the same contract without this code.

This page records the architecture and the reasons for its main choices.
`reference-platform/README.md` describes the chart values, services, policies and procedures in detail, and [Platform API and Access Requirements](../operate/platform-requirements.md#kubernetes-worker-path) lists what any cluster must provide for the Kubernetes worker path.

```mermaid
flowchart TB
    User["Browser or command line"]
    subgraph Platform["heartwood-platform"]
        direction LR
        KC["Keycloak"]
        Con["Platform console"]
        Ctl["Control service"]
        Data["Data service"]
        Jobs["Job service"]
        LLM["LiteLLM"]
        Model["Model runtime"]
        S3["versitygw"]
    end
    subgraph Sessions["heartwood-sessions"]
        GW["Heartwood gateway per researcher and project"]
    end
    subgraph Session["hw-s-&lt;session&gt;"]
        direction LR
        OSG["OpenShell gateway"]
        Sup["OpenShell supervisor pods"]
        Work["Workload pods"]
        Vol["Inputs, Skills and project data volumes"]
        Copy["Project data copy pods"]
    end
    Edge["Gateway data plane"]
    Mount["Mountpoint dataset volumes"]
    subgraph Exec["hw-jobs-&lt;project&gt;"]
        Funnel["Funnel server, workers and executors"]
    end
    User --> Edge --> GW
    Edge --> Con --> Ctl
    User --> KC
    GW --> Ctl
    GW --> Data
    GW --> Jobs
    GW --> OSG --> Sup --> Work --> Vol
    Sup --> LLM --> Model
    Jobs --> Funnel --> S3
    Copy --> S3
    Mount --> S3
    Copy --> Vol
    Mount --> Vol
    classDef heartwood fill:#0b694d26,stroke:#2b8268
    classDef platform fill:#3f5b7426,stroke:#6f8fae
    class GW,Work,Vol heartwood
    class KC,Con,Edge,Ctl,Data,Jobs,LLM,Model,S3,OSG,Sup,Funnel,Copy,Mount platform
```

Green marks what Heartwood supplies, the gateway, the worker and its read-only projections, and blue marks platform and upstream components, as in [System Architecture](system.md).

## Components and Ownership

Heartwood application packages own the gateway and the worker.
Code under `reference-platform/` owns the platform services, the console, the chart and the cluster scripts.
Upstream components are deployed unchanged or with recorded patches, and the operator owns the cluster, its network plugin and its nodes.

| Component | Owner | Namespace | Role |
|---|---|---|---|
| Heartwood gateway, `hosted-gateway-image` stage of `images/Dockerfile` | Heartwood | `heartwood-sessions` | Verifies the researcher, owns the session, launches, admits and revokes workers, and authorizes outside operations |
| Heartwood worker image | Heartwood | Session namespace | OpenHands agent server in the workload pod |
| Kubernetes worker adapter, `worker_kubernetes.py` | Heartwood | In the gateway | Stages inputs, reads pods for admission and checks absence after revocation, through `kubectl` |
| Control service | Reference platform | `heartwood-platform` | Project registry with roles, platform operations and their journal, session provisioning, the session gateways and their idle shutdown, price sheet, estimates, allocations and reservations, in one process with one SQLite database |
| Platform console | Reference platform | `heartwood-platform` | Sign-in, the person's projects and sessions, session launch, stop and deletion, and decisions on platform requests, in front of the control service |
| Data service | Reference platform | `heartwood-platform` | Catalog over MCP, DRS 1.5 read endpoints and presigned object access |
| Job service | Reference platform | `heartwood-platform` | MCP tools for batch tasks, in front of each project's TES executor |
| Keycloak | Upstream | `heartwood-platform` | Identity provider and standard token exchange |
| PostgreSQL | Upstream | `heartwood-platform` | Database of Keycloak and LiteLLM |
| Gateway API implementation | Upstream, operator choice; Envoy Gateway on kind | `envoy-gateway-system` on kind | Serves the chart's Gateway, terminates TLS for the session hosts and the console host, and routes each to its backend |
| LiteLLM | Upstream | `heartwood-platform` | Model route with one virtual key per session |
| Synthetic model | Reference platform | `heartwood-platform` | Deterministic test model behind LiteLLM |
| `llama-server` or a hosted model | Upstream, operator choice | `heartwood-platform` or outside the cluster | Models behind LiteLLM |
| versitygw | Upstream | `heartwood-platform` | S3-compatible store with one bucket per project |
| Funnel | Upstream with recorded patches | `hw-jobs-<project>` | TES executor, one server per project |
| OpenShell gateway with the Kubernetes driver | Upstream with recorded patches | Session namespace | Sandbox lifecycle for one researcher and project |
| Agent Sandbox controller | Upstream | `agent-sandbox-system` | Creates workload pods from Sandbox resources |
| Mountpoint S3 CSI driver | Upstream, installed by the operator | `mount-s3` | Read-only volumes of granted dataset versions |
| Network plugin, nodes, storage classes | Operator | Cluster | NetworkPolicy enforcement, process limits, cgroup v2 and storage; Calico on kind, Dataplane V2 on GKE |

The registry, launch and budgets share one control service, so the billing binding, the allocations and the reservations live in one database, and one service holds the Keycloak client administration and the LiteLLM master key.
The platform services are Python in their own uv project, `reference-platform/services`, which no application package can depend on.
The cloud boundary check, `reference-platform/tools/check_cloud_boundary.py`, keeps cloud SDKs and cloud identifiers out of the application packages, and the GKE cluster is defined only in `reference-platform/infrastructure/gke`.

## Trust Boundaries

| Zone | Components | Trusted for |
|---|---|---|
| Researcher device | Browser or command line client | One researcher |
| Platform control | Keycloak, the console, the Gateway controller and data plane, the control, data and job services, LiteLLM, Funnel servers, versitygw | The whole platform, operated by the platform operator |
| Session | One Heartwood gateway and its OpenShell gateway and supervisors | One researcher and one project |
| Worker | Workload pod with the agent server, its tools and its model client | Nothing |

The workload pod is untrusted, as in the Docker reference adapter.
It holds no Kubernetes token, no store credential and no model key; the model key reaches the model route only through the OpenShell supervisor, which resolves a placeholder.
The Heartwood gateway and the OpenShell gateway of a session act for one researcher and project, and no gateway reaches another except through the Gateway data plane, where each gateway verifies its own researcher.
The data plane terminates the TLS of every session host and of the console host, so it sees researchers' traffic and is trusted for the whole platform.
The ServiceAccounts of the data plane pods and of the console have no access to Secrets, pods or volume claims in `heartwood-sessions`.
On the local cluster, the pinned Envoy Gateway release grants its controller get, list and watch on Secrets, ConfigMaps and Services and get, list, watch, patch and update on pods in every namespace, so the controller can read every Secret of the installation, including the platform CA key, and change the image or labels of a gateway pod; it is trusted for the whole platform.
Platform services take no claim of Heartwood as authority: they verify each token and check the registry on every call, and a launch context that Heartwood presents never sets the billing binding.

## Namespaces and Network Policies

| Namespace | Created by | Contents |
|---|---|---|
| `heartwood-platform` | Chart | Keycloak, PostgreSQL, the platform services, the console, LiteLLM, the model runtime, versitygw and the chart's Gateway |
| `heartwood-sessions` | Chart | One volume claim per researcher and project, and the gateway pod, Service, `BackendTLSPolicy` and `HTTPRoute` of each running session |
| `hw-s-<session>` | Control service, at the first launch | The session's OpenShell gateway, its sandboxes, staging and copy pods, and the attempt and project data claims |
| `hw-jobs-<project>` | Chart, with the Funnel executor | One project's Funnel server, worker Jobs and executor Jobs |
| `agent-sandbox-system` | Cluster setup; `reference-platform/cluster/install-prerequisites.sh` | Agent Sandbox controller |
| `envoy-gateway-system` | Cluster setup; `reference-platform/cluster/install-prerequisites.sh` | Envoy Gateway controller and the data plane of the chart's Gateway |
| `mount-s3` | Operator, with the Mountpoint S3 CSI driver | Mountpoint pods of dataset volumes |
| `heartwood-deployment` | Operator on GKE, with `gke_deployment.py deploy --continuous-deployment` | The rollout Job of an update, its ServiceAccount and the record of the deployed commit |

Every namespace that the chart or the control service creates denies ingress by default, and each component admits only its named callers; `agent-sandbox-system`, `envoy-gateway-system` and `mount-s3` carry no such policy from the platform.
Session and jobs namespaces also deny egress by default and enforce the restricted Pod Security level.
The driver's own policy allows supervisor pods all egress ([Kubernetes Worker Path](../operate/platform-requirements.md#kubernetes-worker-path)), and a NetworkPolicy can only add allowances, so the ingress denial of the platform's namespaces is what keeps supervisors away from platform services other than those that admit them, such as LiteLLM.
Supervisors can still reach the API server, namespaces without ingress denial, and outside addresses.
In a session namespace, the OpenShell gateway accepts its supervisors, the session's own Heartwood gateway and the control service, and reaches only DNS and the API server.
Staging pods have no network, and copy pods reach only DNS and versitygw.
Funnel workers reach their server, the object store, DNS and the API server, and executor pods of a batch task reach nothing.
`reference-platform/README.md` lists each policy.

## Kubernetes Permissions

Kubernetes RBAC cannot name namespaces that are created at run time, so the platform combines three mechanisms:

- The chart ships fixed ClusterRoles for every role in a session namespace.
- RoleBindings are the only RBAC objects created per session; no principal creates Roles or holds `escalate`.
- ValidatingAdmissionPolicies with failure policy `Fail` confine what each principal may create, bind or exec into.

| Principal | Rights | Confinement |
|---|---|---|
| Control service | Creates and deletes session namespaces; binds five fixed ClusterRoles there, `heartwood-session-control`, `heartwood-openshell-sandbox`, `heartwood-openshell-peer`, `heartwood-openshell-certgen` and `heartwood-session-gateway`; sets the subjects of the ClusterRoleBinding `heartwood-openshell-node-reader`; creates the gateway ServiceAccounts, Secrets, pods, volume claims, Services, routes and `BackendTLSPolicy` objects and the read-only dataset volumes of granted versions | `heartwood-control-scope` limits the names, labels, role and subject pairs and the volume shape, and `heartwood-control-gateways` and `heartwood-session-routes` fix the shape of each gateway pod, claim, route and policy. The control service remains the most privileged platform principal and reads every session's pods |
| Heartwood gateway `hw-gw-<session>` | `heartwood-session-gateway` in its own session namespace: pods and claims, exec, and reads of NetworkPolicies, Sandbox resources and the namespace | `heartwood-staging-shape` and `heartwood-staging-names` allow only staging pods, attempt claims and exec into staging pods |
| OpenShell gateway `openshell` | The upstream sandbox and peer rules in its own namespace, and the cluster-wide node reads and token reviews of the driver | Namespace boundary |
| OpenShell certificate Job `openshell-certgen` | Secrets `get` and `create` in its own namespace, for the session's PKI | Namespace boundary |
| Envoy Gateway controller, on kind | Cluster-wide reads of Secrets, ConfigMaps, Services and Gateway API objects and reads, patches and updates of pods, from its release manifest | None for gateway pods, whose policy confines the control service's account only |
| Funnel server and workers | Roles in their project's jobs namespace | `heartwood-funnel-worker-jobs` binds each worker's Jobs to its own task, claim and executor shape |
| Rollout Job `heartwood-deployer`, on GKE with continuous deployment | `cluster-admin`, because it upgrades the chart with its cluster-wide roles and policies | `heartwood-rollout-jobs` and `heartwood-rollout-pods` admit in `heartwood-deployment` only the Job `heartwood-rollout` with the published deployment image by digest and the image's own command, and `heartwood-rollout-connections` refuses to everyone the subresources `pods/exec`, `pods/attach`, `pods/portforward` and `pods/proxy` of every pod in `heartwood-deployment` |
| GKE qualification identity `heartwood-qualification`, a Google Cloud service account outside the cluster, on GKE with `deploy --qualification` | `cluster-admin` through the standing ClusterRoleBinding `heartwood-qualification`, because the qualification installs chart values, launches a session and creates cluster-wide objects around it | No admission policy. Its workload identity provider accepts only tokens of the repository and owner by numeric identifier, from the environment `gke-qualification`, on `refs/heads/main`, of the workflow `.github/workflows/gke-qualification.yml`; the environment's required reviewers decide which runs start, and the workflow stops unless the environment requires reviewers, does not let administrators bypass them, and one of them approved the run |
| Deployment function, a Google Cloud service account outside the cluster | Creates, reads and deletes the Job `heartwood-rollout` and reads the ConfigMap `heartwood-deployment`, in `heartwood-deployment` only | `heartwood-rollout-jobs` and `heartwood-rollout-pods` |

No principal holds `pods/ephemeralcontainers`, `pods/attach` or `pods/portforward` in a session namespace, for the reasons in [Kubernetes Worker Path](../operate/platform-requirements.md#kubernetes-worker-path).
Researchers receive no Kubernetes API access.

## Credential Handling

- Kubernetes principals authenticate with projected ServiceAccount tokens that the kubelet rotates; platform services verify each other's tokens with a TokenReview and a per-service audience, so internal calls need no client secrets.
- Researcher tokens and exchanged service tokens live in the Heartwood gateway's memory only and never enter project files, agent tools, model context, events or exports.
  After a gateway stops, the researcher signs in again at the next launch.
- Platform services never forward a researcher's token; they call each other with their own tokens and pass the researcher and project as data.
- Each project has one confidential Keycloak client, `hw-proj-<project>`, whose secret the control service writes into the Secret of each member's session; only the gateway pod's init container mounts that Secret.
- The control service holds the Keycloak role `manage-clients` and the LiteLLM master key, and no component keeps a standing Keycloak administrator.
  With that role it also writes the redirect URIs of the current console host into the client `heartwood-console` and creates the client scope `project-<id>` of each project of its registry for `heartwood-cli`, because Keycloak keeps the realm it imported at the first start.
  At the same start it removes from each project client every redirect URI other than the callbacks of the project's sessions on the current session domain, so a callback of an earlier session domain does not stay valid.
- Each session has its own LiteLLM worker key, held in the OpenShell provider store of its session and encrypted with a per-session key-encryption key; the control service keeps only its hash.
- The data service and the job service hold their own object store accounts; copy pods and Funnel workers receive only presigned URLs for single objects, executor pods receive no URL and no network, and the Mountpoint driver holds the dataset reader account outside the worker pod.
- Helm generates the chart's credentials and the platform CA at the first installation and keeps them on upgrades; the platform CA signs the serving certificates of the platform's HTTPS services.
- The control service creates each session's key-encryption key and model keys, and an issuing CA, created again at each start of the control service, from which it signs each gateway's certificate.
- Keycloak generates the project client secrets, and the OpenShell certificate Job creates each session's OpenShell PKI.
- A backup of the platform's state holds the Secrets of the platform's namespace and every volume, so it holds the credentials above except those of session namespaces; a restore brings them back, and each launch issues the credentials of a session namespace again.

## Main Flows

### Sign-In and Launch

1. The researcher signs in at the platform console through Keycloak as the confidential client `heartwood-console`, or with `heartwood platform` through a device sign-in.
2. The console shows the researcher's projects and sessions from the control service's console projection and sends a launch as a `session.launch` operation with a console token.
3. The control service checks membership, reserves the session's inference budget, brings `hw-s-<session>` with its quota, policies, RoleBindings and OpenShell objects to the same state, creates the gateway ServiceAccount, creates the session's model key and provider, registers the gateway's callback with the project client, prepares the project data, and writes the gateway's deployment manifest, launch context and credentials into the Secret `hw-gw-<session>`.
4. The control service creates the gateway's volume claim and pod, a Service that selects the pod, a `BackendTLSPolicy` with which the Gateway data plane verifies the gateway's serving certificate against the platform CA, and an `HTTPRoute` from the session's own host to that Service, all named after the session.
   The pod's init container copies the Secret into an owner-only memory volume and records the effective worker policy digest from the session's OpenShell gateway.
5. The researcher opens the session at its own HTTPS host, which carries the session's random identifier, and the gateway serves at the root of that host, signs the researcher in at `<origin>/oauth_callback` with the authorization code flow as `hw-proj-<project>` and accepts only the subject that its manifest binds.
6. `session.stop` deletes the route, the policy, the Service and the pod and keeps the volume claim, the session namespace and the OpenShell gateway, so the next launch continues the same session; `session.delete` also deletes the claim, settles the session's inference reservation and removes its namespace.

Admission policies pin each route to its session's host, the installation's Gateway, the path `/` and the session's Service, each policy to the gateway's name and the platform CA, and each pod to the fixed shape of a gateway pod; ReferenceGrants are refused in `heartwood-sessions`.
A gateway's web port accepts connections from the Gateway data plane only, and its activity port from the control service only.
The local cluster runs Envoy Gateway; a managed Gateway that supports `BackendTLSPolicy` with a ConfigMap authority in the Service's namespace can take its place.

The control service checks each running gateway's [activity report](../operate/platform-contract.md#activity-and-drain) over mutual TLS and stops gateways that stayed idle beyond the project's idle limit, whose only activity is reviews older than the project's review limit, or that reached the project's maximum session duration, and gateways whose pod failed.
Before a stop it asks the gateway to drain, and a `busy` answer defers an idle stop; at the maximum duration the gateway stops after a bounded drain grace whatever it answers.
The gateway's manifest names the end of the maximum duration, so the researcher's interfaces show a notice before it.
Each stop is a `session.stop` journal entry with the platform as actor.
While a deployment, a rollout or another command holds the platform with the update hold, the control service launches no session, and once the hold's drain is on, it stops each gateway in which no command, agent turn, outside submission or model transfer runs; the session's volume stays, and the researcher launches the session again after the update.
After a restart the control service applies the Services and routes of running gateways again and leaves their pods running.

### Platform Updates

An update of an installed release starts with the update hold, a ConfigMap in `heartwood-platform` with an expiry and a drain switch.
While it is in force, the control service launches no session; once its drain is on, the service also stops each gateway in which no command, agent turn, outside submission or model transfer runs, with the session's volume kept.
The deployment holds the platform while it changes the cluster with OpenTofu, its prerequisites and the release, switches the drain on only before an upgrade, waits until no gateway pod is left, upgrades the release with Helm and deletes the hold; when a gateway still runs work after 30 minutes, it deletes the hold and leaves the release as it is.
The hold is also the lock between the commands that take it, which are a deployment, a rollout, a backup, a resumption and a removal, because its creation fails while one exists.
The operator's `gke_deployment.py deploy` and the rollout Job of continuous deployment follow the same steps; `reference-platform/infrastructure/gke/README.md` describes both.
The rollout Job runs Helm inside the cluster from the published deployment image of the commit, so the chart's lookups keep the generated credentials and the platform CA, and it changes only the image pins and the commit of the release's values.

On GKE, a workflow that follows the publishing workflow deploys each commit of `main` whose published images were verified to the development environment, without a manual step.
A deployment function in the cluster's project starts the rollout Job.
It accepts a commit only with the commit's record of published images and an attestation that Sigstore verifies for the publishing workflow on `main`, only with the record's digests, and only when the commit is ahead of the deployed one and no rollout runs.
The function's access policy names only the deployment identity, and a workload identity pool lets only the deployment workflow of the repository, called by the continuous deployment workflow in the environment's GitHub environment, act as that identity ([workload identity federation](../reference/glossary.md)), so no stored credential and no connection from GitHub to the Kubernetes API is needed.
The workflow's job sends the request, asks the function until the rollout ended, and then asks the console, which reports the commit it runs at `GET /api/deployment` without a sign-in.
The protection rules of the GitHub environment decide who and what may deploy; the workflow and the function check only what is deployed.

### Token Exchange

For platform calls the gateway requests a standard token exchange (RFC 8693) with the scope `svc-<service>` and the audience `heartwood-<service>`, for the control, data and job services, and keeps each exchanged token in memory per scope and audience until shortly before it expires.
The exchanged token keeps the researcher's subject, carries the project client as authorized party `azp`, and has one audience.
The service verifies signature, issuer, expiry and audience, takes the project from `azp`, and checks membership in the registry.
Keycloak refuses the exchange to another project's client and refuses an audience without its scope.

### Platform Operations

The control service changes projects, members, roles, allocations and sessions through typed platform operations, decided by one function from the registry and the kind of token alone:

- A console token, which the console client `heartwood-console` obtained by token exchange for the control service, names the person; the operation names the project.
- A project token of a session's gateway names the researcher and the project of its client and makes no direct change.

A project member is a researcher or an owner, and the operator grants the administrator role by subject in the chart values.
When Keycloak delegates sign-in to an institution's identity provider, the provider's claims also grant it at each sign-in, through a realm role that the console token names and the registry records.
Administrators create projects and set allocations, owners and administrators invite and remove members and set project roles, and members launch, stop and delete their own sessions, administrators any session.
In the managed mode, the default, the chart values seed the registry once and operations and invitations change it afterwards; in the values mode the chart values replace it at every start and only session operations are offered.

An invitation is a single-use code for a project and a role that the inviting owner or administrator receives once, in the answer to the invitation.
Every invitation names a recipient email address.
The registry keeps a digest of the code and a keyed digest of the address.
Keycloak imports the chart's `keycloak.verifyEmail` setting into the realm at first installation.
The control service checks the verified email claim in the token independently of the realm setting.
Owners and administrators list and revoke open invitations.
An issuer who still has owner or administrator access can rotate the code of an open invitation in place.
A person signs in and enters the code under **Redeem an Invitation** in the console's **Projects** section.
The console sends the code to the control service with a token whose verified email matches the named address; with an institution's identity provider, the verified address is the one that the provider released at the sign-in.
The token's subject becomes a member in the same registry transaction.
Invitations expire, and failed redemptions are limited per subject.

The service journals each decision in the transaction that makes it, in the operation journal, whose entries carry the hash of the entry before them.
Registry changes commit with their entry; member removals and session operations commit an accepted entry before they act and record the outcome in a second entry.
The service verifies the chain at each start and does not start on a broken one; without signed checkpoints, removing the newest entries is not detected.
Removing a member revokes the member's session as a deletion does, which deletes the member's session workspace in that project, and the control, data and job services ask the registry on every call, so they refuse the former member's tokens, which Keycloak issued earlier and which stay valid until they expire.
`reference-platform/README.md` lists the operations and the fields of the journal.

### Project Administration

`GET /v1/administration` returns `heartwood.platform-administration.v1` for the person named by the console token.
Members see the projects they belong to, and administrators see every project.
Each project lists the caller's role, members by researcher identifier and role, and allocated, reserved, spent and available budget amounts.
The document lists the project creation and allocation changes offered to the caller and returns `administration: false` in values mode.
The control service reads the registry and ledger in a single transaction, independent of gateway state.
It returns HTTP 503 if the document would exceed 200 projects, 500 members in a project or 5,000 members in total.

### Platform Requests

A member can submit a platform request for a new project, a member invitation or removal, a project role or an allocation for another person to decide.
Owners decide member removals and project roles, and administrators decide the others and a sole owner's member requests.
The requester never decides their own request, and a kind without another decider for the caller is neither offered nor accepted.
The console sends requests with console tokens.
A session's gateway sends them through the control service's request tools, an MCP destination that the hosted manifest declares and the researcher enables.
The gateway sends the session's project token and adds the project and operation identifier to each submission.
A session can request a researcher invitation, a member removal or an allocation within its own project.
The researcher reviews each request in the session before the gateway sends it, a person decides it in the console later, and the gateway observes it as queued until then; the journal entries carry the gateway's operation identifier and the session.
Each request starts with a proposal, `heartwood.platform-change.v1`, which names the exact change, its effects, the deciding role and the registry state it depends on.
The service records its proposals and accepts a submission only while that state is unchanged, because the gateway sends a reviewed call without the proposal it reviewed.
A waiting request whose state changed is shown as stale with the current state and cannot be approved; an administrator may deny any waiting request.
Requests are bounded in number per session and per requester and expire after a configured time.
Their states map onto the operation observation's statuses: a waiting request is queued, and its decision completed, denied, cancelled or failed.
An approval applies the requested operation as the decider's own through the authorization function, in the transaction that marks the request applied.

### Worker Launch and Admission

The gateway launches each worker attempt through the session's OpenShell gateway, with its client certificate:

1. It stages the attempt's inputs and Skills into two attempt claims through a staging pod without network: it streams a tar archive through `kubectl exec` into `tar` in the pod, compares the digest of the staged tree with the archive, then removes the pod.
2. It creates the sandbox with read-only mounts of `/inputs`, `/skills` and the project data path, and a sandbox policy that keeps them read-only.
3. It reads the workload pod, the supervisor pod, the NetworkPolicies and the namespace through the API and admits the worker only when they match the [accepted values](system.md#kubernetes-worker-admission).
4. At revocation it deletes the sandbox through OpenShell and records it as revoked only after neither its pods nor its Sandbox resource exist.

The attempt's infrastructure identity is a SHA-256 digest over the API server address, its CA, the namespace name and UID, and the workspace, so a recreated namespace or another cluster yields another identity.
[Kubernetes Worker Staging](system.md#kubernetes-worker-staging) and [Kubernetes Driver Qualification](testing.md#kubernetes-driver-qualification) describe the adapter and its evidence.

### Project Data

The data service lists each project's datasets with DRS identifiers, sizes and SHA-256 checksums; the bytes live in the project's versitygw bucket.
A project has one of two data paths for interactive sessions:

- **Copied data.** At launch the control service asks the data service for presigned URLs, runs a copy Job in the session namespace that verifies each checksum and writes the objects to the volume's `data` directory, and labels the filled claim so the driver attaches it to the session's sandboxes, which mount only that directory; failed copies are retried with new URLs.
- **Mounted dataset version.** An operator grants one verified version of one dataset to a project, named by the digest of its content manifest.
  The control service creates a read-only Mountpoint volume of that version's prefix for the session's claim `hw-mounted-data`, the bucket policy seals the version against writes and deletes, and the worker holds no store credential and no route to the store.

Either way the worker reads project data read-only at `/data`, the manifest declares the claim, and admission checks its mount and project.
The researcher and the agent find datasets through the data service's read-only MCP catalog.
Batch tasks receive their declared inputs staged by the executor.

### Jobs

1. The worker proposes a task; the gateway's [outside operation](../operate/platform-contract.md#outside-operation-admission) path builds a proposal through `propose_task` with resources, run time, estimate, data scope and results location.
2. After the researcher approves it, the gateway calls `create_task` with an exchanged `heartwood-jobs` token and the operation identifier.
3. The job service checks membership and entitlements, records the submission, reserves the full compute price of the run time limit, and submits the task to the project's Funnel server with presigned input and output URLs.
4. Status maps TES states to contract states, cancellation reports what it observed, and settlement charges the observed run time and releases the rest of the reservation.

A repeated operation identifier with the same arguments returns the existing task, and the service cancels tasks that no operation recorded.
The [platform job operations](../operate/platform-contract.md#platform-job-operations) define the contract.

### Inference

The worker calls its model through the OpenShell supervisor, which replaces a placeholder with the session's LiteLLM key and sends the request to LiteLLM.
The key lists the route's models and only the routes `/v1/chat/completions` and `/v1/models`, has a budget, and allows one request at a time.
LiteLLM verifies in-cluster model runtimes against the platform CA and sends each runtime its API key, which the synthetic model and `llama-server` require.
LiteLLM bounds each attempt to connect to a model backend apart from the time a model may take to answer, so a request to an unreachable backend fails after its router's attempts of at most that bound each, with the same error whether the cluster network refuses the connection or drops it.
The gateway lists models with a separate discovery key that may only list them.

### Estimates and Budgets

The chart value `syntheticPrices` provides one price sheet, in the FOCUS SKU Price terms that the [platform contract](../operate/platform-contract.md#launch-context-budgets-and-estimates) pins, to both the control service and LiteLLM's per-model costs.
The control service's `estimate_workload` tool prices plans and their elements across exploration, batch and GPU jobs and inference, with coverage and validity, and reports unpriced work as unknown.
Each project has an `inference` and a `compute` budget; reservations and spending live in the control service's database, and every reservation is one transaction that checks availability, so concurrent sessions and jobs cannot exceed an allocation.
A session reserves the configured inference amount at its first launch, or what is available when less is left, its key's budget stays below the reservation by one request's largest cost, and deletion settles the spending that LiteLLM recorded.
LiteLLM charges a request that ends without provider-reported usage that largest cost, less its partial charges, and refuses any later report for it.
Every admitted request therefore reaches a recorded outcome, and admission counts unrecorded and open charges against the key's budget.
The spending stays within the reservation while each request's reported usage stays within its model's declared token limits; LiteLLM enforces the output limit and refuses other request fields, and the provider's context window bounds the input.
The budgets state the estimated part of the spent amount.
Heartwood reads budgets with `get_budgets` and links them to its approval records, as [Planning Against Platform Budgets](../operate/platform-contract.md#planning-against-platform-budgets) describes; it keeps no ledger and enforces no budget.

## Design Decisions

| Point | Decision | Reason |
|---|---|---|
| Sandbox gateway | One OpenShell gateway per researcher and project, in its own namespace | Every client of one OpenShell gateway has the same identity there, so a shared gateway would let one researcher's gateway manage another's sandboxes |
| Driver mode | Shared workspace mode with the release and sandbox namespace equal | Each session's objects, policies and quota stay in one namespace under the restricted Pod Security level |
| Session namespaces | Created by the control service at the first launch and deleted with the session | The launch operation is where the researcher and the project are both known and authorized |
| Project binding | The project comes from `azp`; no project claim mapper | The project client performs the exchange, so `azp` already names the project, and Keycloak refuses the exchange to another project's client |
| Service audiences | Realm-level optional scopes `svc-control`, `svc-data` and `svc-jobs`, attached to each project client | Attaching an existing scope works with `manage-clients`, and each exchanged token carries one audience |
| Internal authentication | Projected ServiceAccount tokens with one audience per service, verified by TokenReview | No client secret for internal calls |
| Browser origins | One HTTPS host per session, `<session>.<control.gateways.sessionDomain>`, under a dedicated DNS zone | Cookies and browser storage of one project's gateway are out of reach of another's |
| Researcher names | A keyed identifier of issuer and subject in platform operations, paths, the journal and the console projections; session hosts carry a random session identifier | Subjects stay out of URLs and access logs |
| Registry source | Managed at runtime by default with a one-time seed from chart values, or replaced from the chart values at each start in values mode | Managed mode allows changes without a chart upgrade, and values mode keeps projects and members under the operator's configuration |
| Platform authorization | One function decides each operation from the registry and the token kind; console tokens name the person and project tokens make no direct change | The console and the agent path share one decision, and no review in the console or in Heartwood grants platform authority |
| Recent sign-in | The control service refuses decisions and changes that only the administrator role allows when the exchanged token's `auth_time` is older than `control.recentSignInSeconds`; the console refreshes once and then offers a fresh sign-in | The control service already decides the role, so its rule follows new operation kinds; a compromised console holding refresh tokens can still make the member and owner changes of each signed-in person, but cannot decide requests or make administrator-only changes without a recent password entry |
| Gateway launch | The control service creates each session's gateway pod, claim, Service and `HTTPRoute` under names derived from the session | A launch interrupted at any step and repeated yields one of each, and the registry stays the only record of sessions |
| Idle shutdown | The gateway's own activity report and a drain before each stop, plus a maximum session duration from the pod's age | An agent turn without browser traffic counts as activity, an idle or review stop never cuts off a command that the gateway admitted, and a gateway that never reports idle still stops |
| Operation journal | Hash-chained entries in the control service's database, written in the transaction that decides an operation and verified at each start | A changed or removed entry before the newest is detected with the functions that the session audit log uses; the journal is not signed, so a party that can write the database can rewrite it or remove its newest entries |
| Member invitations | Single-use codes shown once to the issuer, stored as digests and redeemable with a console token whose verified email matches the named address | The console token supplies the verified address without a Keycloak user lookup, so the control service keeps only `manage-clients`; the code stays out of session responses and the journal |
| Platform requests | Changes that another person decides, proposed against the registry state they depend on and recorded by the control service until submission | The token limits the kinds available, and the stored proposal lets the control service refuse a submission if the state it depends on has changed |
| Institutional sign-in | Keycloak delegates every sign-in to one OpenID Connect provider (identity brokering), with a browser flow that has no password form, no local researcher accounts, every required action disabled and the provider's `auth_time` as the sign-in time | Keycloak stays the issuer, so the console, the gateways, the services and token exchange stay unchanged, and accounts, passwords and second factors stay with the institution |
| Administrators by provider claims | Keycloak mappers set the realm role `heartwood-administrator` from the provider's claims at each sign-in, and the control service records it from each console token, with the token's issue time and for at most the realm's session maximum, next to the administrators of the values | Named people hold the role from their first sign-in without a Keycloak subject known in advance, a group grants and removes it, and every decision still reads one registry and writes one journal |
| Membership checks | The data and job services ask the control service on each call, the catalog tools through the launch context | A removed member is refused at once, without waiting for the expiry of tokens that Keycloak issued earlier |
| Object store | versitygw in the cluster on kind and on GKE | One chart path and no cloud storage API or cloud identity in platform services |
| Large datasets | Read-only Mountpoint volumes of granted, sealed versions; copy at launch for small data | Large data is not copied per session, the reader credential stays outside the worker pod, and a session reads one immutable version |
| Job executor | Funnel, one server per project in its own namespace, behind the job service's `TesExecutor` interface | An existing GA4GH TES implementation, with per-project credentials, quota and policies; recorded patches add TLS, per-task worker credentials and the GPU count |
| Inference budgets | LiteLLM virtual keys with per-key budgets, model lists and route lists, one key per session | These key features are in LiteLLM's open-source edition; LiteLLM never sees a researcher token, and the platform ledger stays in the control service |
| Budget and estimation backends | A synthetic price sheet from the chart value `syntheticPrices` and a ledger of allocations, reservations and spending in the control service's SQLite database | The platform's prices and allocations are synthetic; one price sheet prices both estimates and LiteLLM's per-request costs, and each reservation checks availability in one transaction beside the registry that holds the billing binding, without an external pricing or billing service |
| Databases | SQLite on a volume for each platform service, one replica; PostgreSQL only for Keycloak and LiteLLM | Reservations are single transactions without a further database service |
| Certificates | A platform CA that Helm generates, with a name-constrained issuing CA for gateway certificates | TLS between the services, the Gateway data plane and the gateways without a certificate controller; PostgreSQL connections stay inside its network policy |
| Network policy | A network plugin that enforces NetworkPolicy; Calico on kind, Dataplane V2 on GKE | Worker confinement depends on enforced policies |
| Backup and restore | The backup service of the cluster's platform backs up the volumes and Secrets of two namespaces; a restore brings back volume claims, Secrets and the realm file into a new cluster, and the chart and the control service create everything else. On GKE this is Backup for GKE, an option of the deployment | The chart stays free of a backup controller and of cloud APIs; no pod, Job or sandbox returns from a backup, so no turn or approved action runs again, and the restore states in a ConfigMap that the backup's cluster is gone, so gateways record the revocation of the workers that ran there; session and job namespaces are created again, so the backup covers two namespaces for any number of sessions |
| Backup consistency | Scheduled backups run while the platform runs and are consistent for each store; a backup on request stops the platform's writers first. The services settle a reservation, a worker key or a revocation that the stores of a scheduled backup disagree on | Hooks of the backup service cannot stop every writer at one moment, gateway pods have no controller for them, and a stopped backup costs a few minutes without the platform |
| Rollout from GitHub | An IAM-protected function validates the request and starts a rollout Job in the cluster from a published image of the commit; the Job runs Helm | The chart creates its credentials and its CA with lookups at installation, which only Helm in the cluster keeps; the workflow holds no Kubernetes credential, the function holds no right beyond one Job and one ConfigMap, and the Job installs only images of the installed release's registry |
| Update of running sessions | An update hold with a drain for the update, and a stop that keeps each session's volume | A rollout ends no command, agent turn, outside submission or model transfer, and the researcher continues on the same volume after a launch |
| Images | Pinned by digest in the chart values; the values schema refuses a reference without one | The cluster runs exactly the qualified images, as [Published Images](../operate/platform-requirements.md#published-images) describes |

## Related Pages

- [Platform Contract](../operate/platform-contract.md) defines the interfaces that this platform implements.
- [System Architecture](system.md) describes the gateway, the worker and the Kubernetes worker admission.
- [Security and Controlled Data](../operate/security.md) describes the threat model, researcher identity and service tokens.
- [Testing and Evidence](testing.md) describes the Kubernetes driver qualification and the evidence levels.
