<!--
This source file is part of the Heartwood open-source project
SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
SPDX-License-Identifier: MIT
-->

# Glossary

**A2UI**
: A declarative user-interface format in which an agent or service sends JSON messages that name components from a catalog; Heartwood accepts only its restricted [view profile](../architecture/views.md).

**Action set**
: One or more tool calls from a single OpenHands confirmation callback, decided together; an approval binds the complete ordered set and its arguments.

**Agent**
: Software that uses a model and tools iteratively to pursue a task rather than returning only one text response.

**Agent Sandbox**
: A Kubernetes project whose controller creates and manages sandbox pods from Sandbox resources; the OpenShell Kubernetes driver uses it.

**Agent Skills**
: An open directory format for agent instructions and optional scripts, references, assets, and tool declarations; Heartwood loads it through OpenHands.

**Air-gapped environment**
: A compute environment whose deployment boundary prevents outbound and external network access; moving artifacts into it requires a separately approved process.

**AppArmor**
: A Linux security module that confines programs with per-program profiles; worker container inspection refuses a custom AppArmor profile.

**Application programming interface (API)**
: A structured way for software components to communicate.

**Attestation**
: A signed statement, here a GitHub artifact attestation, that binds an artifact digest to the repository, workflow, and commit that produced it.

**Audit checkpoint**
: A canonical audit export whose metadata and signer identity are authenticated by a deployment-approved public-key signature and bound to its deployment identifier, session, creation time, and retention declaration.

**Audit export**
: A scrubbed JSON Lines representation of the tamper-evident session audit chain.

**Authorization Domain**
: A Terra access restriction that limits a workspace and its data to members of named groups.

**Backup for GKE**
: A Google Cloud service that stores the Kubernetes objects and Persistent Disk snapshots of selected namespaces of a GKE cluster outside the cluster and restores them into a cluster; the Kubernetes reference platform can use it as an option of its GKE deployment.

**Backup plan**
: The Backup for GKE resource that names the cluster, the namespaces, the schedule and the retention of a series of backups.

**Calico**
: A Kubernetes network plugin that enforces NetworkPolicy; the Kubernetes cluster stage installs it on kind.

**Candidate build**
: A reproducible build of worker, application, or sandbox gateway artifacts from pinned upstream sources and reviewed patches, used for native qualification.

**Carina**
: Stanford's research-computing platform using project storage and Slurm-managed compute.

**cert-manager**
: A Kubernetes controller that requests and renews certificates, here from Let's Encrypt, and stores them in Secrets.

**ChatGPT subscription connection**
: Account-based access to supported Codex models through OpenHands, separate from OpenAI API billing and API keys.

**Codex Responses API**
: The Responses API transport used by OpenHands for supported models reached through a ChatGPT subscription connection.

**Container**
: A packaged Linux filesystem and process environment run by software such as Docker.

**Context window**
: The token budget available to a model for instructions, conversation history, project content, tool results, and output.

**Contract bundle**
: The versioned platform contract export: OpenAPI, JSON Schemas, and `contract.json` with artifact digests.

**Credential binding**
: A non-secret identifier that tells Heartwood where an authorized process or platform supplies a provider credential.

**Credential placeholder**
: A stand-in value the sandbox's inference transport substitutes for the real provider credential, so the worker never holds that credential.

**Crash consistency**
: The property of a volume backup that holds what was on the disk at one moment, as after a loss of power; a database recovers from it as from a crash, and several volumes backed up this way need not show the same moment.

**Cross-site request forgery (CSRF)**
: An attack in which another page makes a browser send a request with the cookies of a site where the person is signed in; the platform console refuses such requests by their origin and a per-session token.

**CUDA**
: NVIDIA's software platform and application binary interface for GPU computing.

**Data Repository Service (DRS)**
: A GA4GH interface that addresses data objects by identifier and resolves them to checksums and access URLs.

**Dependency lock**
: A file recording exact dependency versions and artifact hashes; Heartwood uses `pylock.toml` to reconstruct Python analysis environments.

**Deployment manifest**
: An operator-owned TOML file outside the research directory that binds one project to protected external state, a policy ceiling, and optionally a managed worker and checkpoint evidence.

**Device-code sign-in**
: An OAuth flow in which one interface displays a short-lived code that the user enters on a separate provider sign-in page.

**DNS-01 challenge**
: A certificate challenge in which a certificate authority, such as Let's Encrypt, checks control of a domain through a TXT record in its DNS zone; a wildcard certificate needs it.

**Docker**
: Container software; the managed worker's reference driver launches sandboxes through a local Docker socket.

**Drain**
: A platform request that closes a gateway's session command admission when nothing runs, so the platform can stop the gateway without interrupting work; admission reopens after a timeout if no stop follows.

**Ed25519**
: A public-key signature algorithm supported by Heartwood checkpoint signers and used by the explicit local fallback.

**Embedding launcher**
: A trusted Python program that constructs the gateway itself and can supply dependencies that `heartwood gateway serve` does not, such as an outside-service adapter; the native qualification fixture is one.

**Fencing**
: Closing a worker attempt's authority in the gateway so its responses and requests are no longer admitted; a fenced attempt stays recorded until revocation is observed.

**FinOps Open Cost and Usage Specification (FOCUS)**
: A vendor-neutral specification for technology cost and usage data; its pricing and cost definitions inform the platform contract without replacing platform estimation, authorization, or spending controls.

**Funnel**
: An open-source implementation of the GA4GH Task Execution Service; the Kubernetes reference platform runs one Funnel server per project as the executor of batch tasks.

**Gateway API**
: The Kubernetes routing API whose `Gateway` objects receive traffic, whose `HTTPRoute` objects route hosts and paths to Services, and whose `BackendTLSPolicy` objects make the data plane verify a Service's TLS certificate; the reference platform's control service creates one route and one policy per running session.

**GGUF**
: A single-file model format commonly used with llama.cpp and quantized CPU inference.

**Global Alliance for Genomics and Health (GA4GH)**
: A standards organization whose interfaces include the Task Execution Service, Workflow Execution Service, and Data Repository Service used by research platforms.

**Graphics processing unit (GPU)**
: Specialized compute hardware used to accelerate model inference.

**Hardware security module (HSM)**
: A protected hardware or managed service boundary that performs cryptographic operations without exporting private keys.

**Heartwood-managed model**
: A model whose files and inference runtime Heartwood manages on the compute environment where Heartwood is running, such as a workstation container, Terra runtime, or Carina allocation.

**Hugging Face**
: A model repository service used by Heartwood to inspect public metadata and download supported model artifacts.

**Identity brokering**
: Sign-in in which one identity provider, such as the Kubernetes reference platform's Keycloak, sends the person to another provider, such as an institution's sign-in service, and issues its own tokens from the answer.

**Ingress**
: The validated network route through which a browser or API client reaches the Heartwood gateway, such as direct loopback, a Jupyter proxy, or an explicitly trusted platform proxy.

**Interface view**
: A declarative A2UI document of the profile `heartwood.view.v1` that the terminal, browser, and notebook render with trusted code; its record names whether Heartwood, the agent, or a platform service produced it.

**Invitation**
: A single-use code that lets the person with the named verified email address join a Kubernetes reference platform project with a specified role. The issuing owner or administrator receives the code once.

**Isolated worker**
: The researcher-facing name for a managed worker; sessions that run in one can use `review-outside-effects`.

**JSON Lines**
: A text format that stores one JSON value on each line so records can be appended and processed incrementally.

**JSON Pointer**
: A string such as `/rows/0/name` that names one value inside a JSON document; view bindings and refusal locations use it.

**JSON Web Token (JWT)**
: A signed token that carries claims such as issuer, audience, subject and expiry; platform services verify it before acting on a request.

**Keycloak**
: An open-source identity provider; the Kubernetes reference platform uses it for researcher sign-in and for exchanging researcher tokens for platform service tokens.

**Key management service (KMS)**
: A managed service that controls cryptographic keys and performs authorized operations such as checkpoint signing without exposing private key material to Heartwood.

**kind**
: Kubernetes in Docker, a tool that runs a Kubernetes cluster in containers; continuous integration uses it for the Kubernetes cluster stage.

**Konnectivity**
: A proxy through which a Kubernetes control plane reaches nodes and pods; on GKE its `konnectivity-agent` pods in `kube-system` carry the control plane's connections, such as admission webhook calls, to pods.

**Kubernetes pod**
: The unit in which a Kubernetes cluster runs one or more containers that share a network identity and volumes; the OpenShell Kubernetes driver runs each sandbox as a workload pod and a supervisor pod.

**Landlock**
: A Linux security module that lets an unprivileged process restrict its own filesystem access.

**Large language model (LLM)**
: The model used by the agent to interpret requests, reason, produce text, and propose tools.

**Launch capability**
: The process-lifetime secret required for protected Heartwood gateway API requests, event streams, and WebSockets, obtained through a one-time launch exchange or supplied by an authenticated platform proxy.

**Launch context**
: A platform-issued record that binds a Heartwood gateway to a platform project and its billing or grant attribution, separate from the local research directory.

**LiteLLM**
: An open-source proxy that offers many model providers behind one OpenAI-compatible API; the Kubernetes reference platform routes worker inference through it with one budgeted virtual key per session.

**Local launch**
: Running `heartwood`, `heartwood gateway serve` without `--deployment`, or a notebook in a project folder: state lives in `.heartwood/` and agent tools run with the user's own permissions.

**Managed worker**
: An OpenHands agent server running as a non-root worker inside an OpenShell sandbox, launched and controlled by the gateway from a deployment manifest.

**MCP Tasks**
: An optional MCP extension for retrieving a delayed tool result through a task identifier. Its status is separate from the backend job and incurred spending.

**Model Context Protocol (MCP)**
: An open protocol through which an agent discovers and calls tools that an external service provides.

**Model credential boundary**
: The technical separation, or documented lack of separation, between provider authentication used for model calls and the operating-system identity that runs agent tools.

**Model transfer bundle**
: A reproducible Heartwood ZIP64 artifact containing one model's immutable source metadata, runtime settings, selected files, and per-file SHA-256 digests for verified import into another project.

**Mountpoint**
: Mountpoint for Amazon S3, a client that mounts an S3 bucket as a file system, with a CSI driver for Kubernetes; the Kubernetes reference platform uses it for read-only volumes of granted dataset versions.

**Mutual TLS (mTLS)**
: Transport Layer Security configured so both the client and server authenticate with certificates trusted by the other side.

**NetworkPolicy**
: A Kubernetes resource that allows pod traffic by label, port and direction; it takes effect only when the cluster's network plugin enforces it.

**OAuth**
: A standard authorization protocol that lets a user grant account access without giving Heartwood the account password.

**One-time code**
: The short-lived code displayed during device-code sign-in and entered on the provider's verification page.

**Open Cybersecurity Schema Framework (OCSF)**
: A shared schema for security events, used by the reference sandbox infrastructure to describe observed activity.

**OpenAI-compatible service**
: A model endpoint implementing the relevant OpenAI API request and response shapes; compatibility does not imply operation by OpenAI.

**OpenAPI**
: A machine-readable description format for HTTP APIs; Heartwood exports its gateway routes as OpenAPI 3.1.

**OpenHands**
: The upstream agent SDK and coding-tool platform used by Heartwood for conversations and tool execution.

**OpenID Connect (OIDC)**
: An identity protocol built on OAuth that supplies authenticated user claims; a gateway with `identity-proxy` ingress verifies one researcher with it, and a launch capability is not an OpenID Connect identity.

**OpenShell**
: The sandbox infrastructure that runs managed workers, enforces their filesystem and network policy outside the worker, and substitutes inference credentials.

**OpenTelemetry Protocol (OTLP)**
: A standard protocol for exporting telemetry such as logs, metrics and traces to a collector.

**Operation journal**
: The control service's hash-chained record of platform operations in the Kubernetes reference platform: an entry for each decision, applied, accepted or refused, and for the outcome of each accepted operation, with the actor's researcher identifier, the channel and the operation.

**Operator-bound deployment**
: A project started with `heartwood gateway serve --deployment` and an operator's deployment manifest, with protected state outside the research directory and optionally an isolated worker.

**Outside operation**
: A gateway-issued request from a session to a deployment service outside the sandbox, authorized by the researcher against its exact content; no review mode allows it automatically.

**Planning service**
: A platform service that reports budget observations and produces cost estimates for workload predictions; the platform keeps the accounts and decides admission.

**Platform job service**
: A research MCP server that runs work, such as batch or GPU jobs, which the gateway proposes with the platform's description and estimate, sends after review, reconciles by operation identifier, and can cancel by naming an earlier operation.

**Platform operation**
: A typed change that the Kubernetes reference platform's control service authorizes, applies and journals, such as a member removal or a session launch.

**Platform request**
: A platform operation that a member asks for and another person decides in the Kubernetes reference platform, such as a project role or an allocation; it waits until an owner or administrator approves or denies it, its requester withdraws it, or it expires.

**Pilot evaluation**
: A bounded trial in which a small group of researchers uses one standard research environment so the deployment can record installation, workflow, reproducibility, and support evidence before a wider rollout.

**Pod Security level**
: One of the Kubernetes Pod Security Standards `privileged`, `baseline`, and `restricted`, which a namespace label makes the cluster enforce on every pod created in that namespace.

**Project**
: The process current directory and its descendants that define the research-file boundary. Managed workers receive selected projections rather than the complete directory.

**Project state**
: Private configuration, sessions, models, Skills, logs, caches, runtime files and audit artifacts in local `.heartwood/` or an operator-bound external directory; raw provider credentials are excluded.

**Proof Key for Code Exchange (PKCE)**
: An OAuth extension in which the client that starts a sign-in proves, when it redeems the authorization code, that it is the same client.

**Protected health information (PHI)**
: Individually identifiable health information protected under applicable policy or law.

**Qualification evidence**
: The commit-bound record of a qualification run: `qualification.json`, test results, per-case evidence files, and `SHA256SUMS`, checked by `deploy/qualification_evidence.py`.

**Quantization**
: A lower-precision model representation, such as AWQ, GPTQ, or FP8, used to reduce memory and storage requirements.

**Realm role**
: A role that Keycloak grants to accounts of a realm and lists in their tokens; on the Kubernetes reference platform, the role `heartwood-administrator` grants the administrator role of the control service.

**Reconciliation**
: Settling a worker attempt whose outcome is uncertain, such as after a gateway stop, by observing the sandbox outside the worker and recording revocation or keeping the attempt fenced.

**Records service**
: The deployment-owned storage service that retains signed audit checkpoints outside the project.

**Relying party**
: An application registered at an OpenID Connect provider that receives its sign-ins, such as the reference platform's Keycloak at an institution's provider.

**Research MCP server**
: An MCP server at a deployment-approved origin that the gateway calls as a client; its selected tools reach a worker as client tools, and every call is an outside operation.

**Research Skill**
: A versioned instruction package with declared tools, metadata, and workflow guidance available to the OpenHands agent.

**Research specialist**
: A bounded OpenHands child agent that performs one focused planning or review task for the parent agent within inherited or narrower project, credential, model, network, policy, and confirmation boundaries.

**Responses API**
: OpenAI's current API shape for model responses, tool calls, and related agent interactions.

**Restore plan**
: The Backup for GKE resource that names the backup plan, the target cluster and what restores of that plan bring back; the reference platform's deployment tool creates one for a restore and deletes it afterwards.

**Result release**
: A separate researcher decision that discloses an outside operation's result, by exact content, to the worker and its model route.

**Review mode**
: The gateway setting that decides which paused action sets it allows under a named rule and which wait for the researcher: `review-all`, `review-changes`, or `review-outside-effects`, limited by the deployment's `allowed_action_review_modes` ceiling.

**Revocation**
: Removing a worker attempt's sandbox and credentials; revocation evidence is the outside observation, retained by the gateway, that the sandbox is gone.

**safetensors**
: A tensor-storage format designed to load model weights without executing serialized code.

**Sandbox gateway**
: The OpenShell control-plane service that creates, inspects, and deletes sandboxes; Heartwood requires it to report the capabilities native revocation depends on.

**SELinux**
: A Linux mandatory access control system; worker container inspection accepts only the runtime's standard confined container label.

**Semantic Versioning (SemVer)**
: A major.minor.patch version scheme that communicates public-contract compatibility. Heartwood defines its pre-1.0 conventions in the support policy and platform contract.

**Server-sent events (SSE)**
: A one-way HTTP event stream from the gateway to an interface; Heartwood reconnects using an explicit event cursor.

**Service account impersonation**
: A Google Cloud mechanism in which a signed-in account that holds the Service Account Token Creator role on a service account obtains short-lived credentials of that service account, so no service account key is needed.

**SHA-256**
: A cryptographic hash function Heartwood uses to verify that model files and other artifacts have not changed.

**Slurm**
: A scheduler that allocates compute resources for jobs on platforms such as Stanford Carina.

**Standard research environment**
: One recorded combination of Heartwood release, platform base image, compute shape, model routes, storage layout, and update policy that a deployment supports for a group of researchers.

**Task Execution Service (TES)**
: A GA4GH interface for submitting a batch task to an executor, reading its state and cancelling it.

**Tensor parallelism**
: A runtime layout that divides one model across a fixed number of GPUs.

**Terra**
: A cloud platform for biomedical research workspaces, data, workflows, and interactive Jupyter compute.

**The Update Framework (TUF)**
: A signed metadata system that protects software distribution against repository compromise, rollback, freeze, and artifact-substitution attacks.

**Token exchange**
: An OAuth grant in which a client presents one token and receives another for a named audience; a hosted gateway uses it to obtain a platform service's token for the signed-in researcher.

**uv**
: A Python package and environment manager used by Heartwood to install locked analysis dependencies in a separate environment.

**ValidatingAdmissionPolicy**
: A Kubernetes resource that accepts or refuses API requests by declarative rules; the Kubernetes reference platform uses such policies to confine what its principals create, bind or open, including in namespaces created at run time.

**versitygw**
: An open-source S3-compatible object store gateway; the Kubernetes reference platform runs it in the cluster for project data and job results.

**vLLM**
: A GPU-oriented inference server used by supported Heartwood NVIDIA deployments.

**Wheel**
: A prebuilt Python package file (`.whl`) that can be installed without running a source-build backend.

**Worker attempt**
: One gateway-issued launch of a managed worker, journaled with its identity, image, and policy before the sandbox is created and moved through `prepared`, `active`, `fenced`, and `revoked`.

**Workload Identity**
: The GKE mechanism through which a Kubernetes service account acts as a Google service account without a key.

**Workload identity federation**
: The Google Cloud mechanism through which a workload outside Google Cloud, such as a GitHub Actions job, exchanges a token of its own identity provider for short-lived Google credentials without a service account key; a workload identity pool and its provider state which tokens are accepted.

**Workload prediction**
: One revision of a research plan's elements, such as exploration, batch, and inference work, with their quantities, runtime profiles, assumptions, and uncertainty, which a platform prices into an estimate.

**Workflow Description Language (WDL)**
: A workflow language used by Terra to describe analysis tasks and their inputs, outputs and dependencies.

**Writer lease**
: The operating-system lock that gives one process write ownership of a session.

**ZIP64**
: An extension of the ZIP archive format that supports files and archives larger than the original ZIP size limits.
