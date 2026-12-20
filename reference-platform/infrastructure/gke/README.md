<!--

This source file is part of the Heartwood open-source project

SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)

SPDX-License-Identifier: MIT

-->

# GKE Infrastructure

This OpenTofu configuration defines the Google Kubernetes Engine (GKE) cluster for the reference platform.
With the spend limit function in `spend-limit/` and the deployment function in `deployment/`, it holds every cloud-specific setting of that deployment.
`../../tools/gke_deployment.py` deploys, backs up, suspends, resumes and removes the platform on it, each with one command, restores a backup into a new cluster, and upgrades a release from inside the cluster for [continuous deployment](#continuous-deployment).

## Deploy

> [!WARNING]
> The deployment creates billable resources: the cluster with its management fee, the system node and its disks, the reserved address, the load balancer and, while a GPU task runs, an NVIDIA L4 node.
> Remove the deployment when it is not in use.

In a project that [Project Setup](#project-setup) prepared, from the repository root:

```bash
python3 reference-platform/tools/gke_deployment.py deploy --project PROJECT \
  --images values-published.yaml --values deployment.yaml
```

`--images` takes the chart values that pin the platform images by digest, as `python3 reference-platform/tools/publish_images.py values RECORD` writes them from the verified record of a published commit. The image file follows the deployment values so its pins and commit take precedence.
`--values` takes the chart values of the deployment, such as projects, researchers, administrators, the model route and, without a DNS zone, the console host and the session domain; it can be given more than once.
`--control-plane-allowlist CIDR` names an IPv4 address range that may connect to the address of the Kubernetes API, as [Control Plane Access](#control-plane-access) describes; it can be given more than once.
`--continuous-deployment` installs what [rollouts](#rollout) from the project's deployment function need.
`--qualification` lets the identity of the [GKE qualification](#gke-qualification-from-github) administer the cluster.
`--provider-client-secret SECRET` provides the client secret of an [institutional sign-in](../../README.md#institutional-sign-in) from the secret `SECRET` in the project's Secret Manager, as [Identity Provider Client Secret](#identity-provider-client-secret) describes.

The command:

1. initializes OpenTofu with the state bucket `gs://PROJECT-heartwood-state`, from which another machine can continue, and plans this configuration; the state lies at the bucket's root, or under the object prefix given with `--state-prefix`;
2. renders the chart with all values, with a stand-in pod range before the first apply, and stops when the chart refuses them; with `--provider-client-secret`, reads the client secret;
3. shows the project's resources with their estimated cost, the estimated cost per hour of the deployment once the platform runs and of each GPU node, and the planned changes, and asks before it creates or changes any resource; when the plan has no changes, it first fetches the cluster's credentials into the kubeconfig, which selects the cluster's context, to compare the release;
4. when the plan changes resources and keeps the cluster that the state names, neither creating nor replacing it, fetches the cluster's credentials into the kubeconfig that `KUBECONFIG` selects and, when the cluster has an installed release, takes the [update hold](#update-hold);
5. applies the plan and fetches the cluster's credentials;
6. when the cluster has an installed release, takes the update hold, or renews the hold of step 4 for its whole lifetime;
7. installs the [cluster prerequisites](../../README.md#cluster-prerequisites) with the data plane Service as a load balancer at the reserved address, checks the node requirements with `check-node-requirements.sh`, given the pod process limit that the `system` node pool configures, writes or checks the Secret with the identity provider's client secret when the values name one, and, under the hold, starts the platform's writers that an interrupted [backup](#backup-on-request) left stopped;
8. before it upgrades an installed release, waits until the control service stopped every session gateway;
9. installs or upgrades the chart release `heartwood-platform` with `values-gke.yaml`, the image values, the deployment's values and the values that follow from the OpenTofu outputs: the chart's Gateway with the GatewayClass `heartwood`, the namespace and pod labels of the Envoy data plane, and the pod address range as the trusted proxy source;
10. with `--continuous-deployment`, installs the namespace `heartwood-deployment` with the rights and admission policies of [rollouts](#rollout) and records the deployed commit; without the option, removes them; with `--qualification`, binds `cluster-admin` to the qualification identity in the ClusterRoleBinding `heartwood-qualification`; without the option, removes that binding;
11. deletes the hold;
12. waits until the platform's deployments are available and its stateful sets are rolled out, the certificate is issued when a DNS zone is given, the Gateway is programmed and its load balancer has the reserved address;
13. completes a TLS handshake with the console host at the reserved address, and prints the addresses.

In the handshake, a certificate from Let's Encrypt must be trusted by the machine that runs the command and name the host; a certificate of the platform CA, of the Let's Encrypt staging environment or from the operator's `control.gateways.gateway.certificateSecret` is not verified, and the output says so.

Before it changes a cluster that it keeps, the command reads the release through the cluster's Kubernetes API and, when one is installed, takes the update hold, so it stops without a change when that API does not answer.

With `--qualification` the command always asks before it grants cluster administration, unless given `--yes`.
Otherwise a second run with the same inputs and a matching certificate store reports no changes: OpenTofu plans no change, and the release's description holds a digest of the chart, the prerequisite scripts with their pinned sources, every values file and the certificate request of its last installation.
The run still applies the prerequisites again and checks the node requirements and the platform's health.
Where the node proxy answers NotFound for the kubelet configuration, the node check takes the pod process limit of the `system` node pool. It is the node pool's setting; the kubelet's own value is not read.
An interrupted run can be started again and continues from the state it finds.
A release that an interrupted run left pending is rolled back to its last deployed revision first, or uninstalled when its first installation did not finish; a run with `--restore` does neither, as [Restore](#restore) describes.
OpenTofu releases its state lock when it is interrupted; a lock that remains after a machine stopped is released with `tofu force-unlock` and the lock ID from the error.
`--yes` skips the question.
`remove` takes the same `--state-prefix`, and refuses an existing cluster unless the state owns it and its name, location and cluster CA match. Reconcile a rotated CA with the state before removal.

### Identity Provider Client Secret

When the chart values set `keycloak.identityProvider.clientSecretName`, Keycloak does not start without that Secret in `heartwood-platform`, so the command needs it before it installs the chart.
With `--provider-client-secret SECRET`, it reads the latest version of the secret `SECRET` in the project's Secret Manager before it asks, which needs the Secret Manager API in the project and `roles/secretmanager.secretAccessor` restricted to that secret for the account that runs the command. `gke_project.py setup --provider-client-secret SECRET` prepares the container and scoped operator access. Register the provider with the institution and add the issued credential to the named secret through a private input process before deployment. Setup leaves existing secret versions intact.
Once the cluster and the namespace exist, it creates or replaces the Secret named by `clientSecretName` with that value under the key `client-secret`, without one trailing newline, with a server-side apply.
The value passes only through the standard output of `gcloud` and the standard input of `kubectl`, and is in no command line, file, log or OpenTofu state.
A later run with the option writes the value again, also without a question when nothing else changes, which leaves an unchanged Secret as it is and lets a new version take effect in Keycloak within about a minute.

Without the option, the Secret must exist with the key `client-secret`, created as [Provider Registration](../../README.md#provider-registration) describes or by a [restore](#restore).
Otherwise the command stops before it installs the chart, names the Secret, and keeps the infrastructure, so a run with the option continues.
The command refuses `--provider-client-secret` when the values name no identity provider.

### Credentials

The commands pass their environment unchanged to `tofu`, `gcloud`, `kubectl` and `helm`, and need no particular way of signing in.
The operator either acts as `heartwood-operator` through service account impersonation, as [Operator Credentials](#operator-credentials) describes, or provides a short-lived access token of that account in `CLOUDSDK_AUTH_ACCESS_TOKEN` for `gcloud` and in `GOOGLE_OAUTH_ACCESS_TOKEN` for OpenTofu.
With impersonation, OpenTofu acts as the operator from the application default credentials of `gcloud auth application-default login`.
With `CLOUDSDK_AUTH_ACCESS_TOKEN` set, `gke-gcloud-auth-plugin` gives `kubectl` and Helm that token and caches none.
An access token expires after one hour, and a deployment can take longer.
The step that runs when the token expires fails with an authentication error; the command stops and can be run again with a new token.
OpenTofu can then fail to release its state lock as well; the next run reports the lock, which `tofu force-unlock` with the lock ID releases.

### Control Plane Access

The Kubernetes API has two endpoints.
Its address accepts connections only from the cluster's nodes and from the ranges of `--control-plane-allowlist`; without the option it accepts no other address, and the address ranges of other Google Cloud customers are never included.
A later deployment replaces the ranges with the ones it is given.
The DNS-based endpoint of the cluster accepts a request from any address only with a Google Cloud credential that holds `container.clusters.connect` on the cluster, and Kubernetes then authorizes the request as for the other endpoint.
The commands fetch the cluster's credentials with `gcloud container clusters get-credentials --dns-endpoint`, so they need no range in the allowlist; `roles/container.admin` of `heartwood-operator` holds the permission.
A tool that uses the address, such as `kubectl` with credentials fetched without `--dns-endpoint`, needs its address in the allowlist.

### Update Hold

An upgrade restarts the platform's services, which ends agent turns that run through them.
Before `deploy` changes a cluster with an installed release, with OpenTofu or by installing the prerequisites, it creates the ConfigMap `heartwood-update-hold` in `heartwood-platform`, the [update hold](../../README.md#update-hold) of the control service, with its drain off: the service launches no session, and running gateways stay.
The command keeps the hold until the release and the record of the deployed commit are in place, also in a run that changes neither, so no rollout changes the cluster meanwhile.
A hold taken before OpenTofu changed the cluster is renewed afterwards for its whole lifetime; when it is gone or changed by then, the command stops before it installs the prerequisites.
An apply that takes longer than the hold's two hours leaves the cluster to a rollout that starts after the hold ended.
Before it upgrades the release, the command switches the hold's drain on, so the service stops each gateway in which no command, agent turn, outside submission or model transfer runs, and the command checks every 10 seconds whether a gateway pod is left in any namespace and upgrades the release once none is.
A gateway that runs work keeps running, and so does one whose listener does not answer the drain; when one is left after 30 minutes, the command deletes the hold and fails without changing the release, and its output names the gateway pods that were left.
The control service also stops gateways with open reviews and outside operations of unknown outcome, and the stop ends processes that commands left running in the background of the session's workers, as the [update hold](../../README.md#update-hold) of the control service describes.
Only the control service stops gateways: when gateways run and it has no ready replica, the command fails at the first check and names the label of the gateway pods, which an operator then deletes, ending the work in them, before deploying again.
The command deletes the hold when it ends, also after a failure; a hold that it cannot delete, or that a stopped machine left, ends two hours after it was taken or renewed.
While another command holds the platform, the command stops before OpenTofu changes the cluster or the cluster prerequisites are installed, and names the holder and the time at which the hold ends.
A first installation takes no hold.
Researchers launch their sessions again after the update, on the same volumes.

### Public Host Names

With `--dns-zone ZONE --dns-name NAME`, the platform answers at host names in a Cloud DNS zone of the project with a certificate from Let's Encrypt:

| Host | Use |
|---|---|
| `NAME` | Console |
| `id.NAME` | Sign-in |
| `<session>.sessions.NAME` | Sessions |

OpenTofu creates an A record for each host with the reserved address, and the service account `CLUSTER-dns01` with `roles/dns.admin` on that zone only.
The prerequisites then include cert-manager, which acts as that service account through Workload Identity and answers DNS-01 challenges in the zone.
The command requests the Certificate `heartwood-public` in `heartwood-platform` for the three hosts, sets `console.host`, `keycloak.url`, `control.gateways.sessionDomain` and `control.gateways.gateway.certificateSecret`, waits until the certificate is issued, and prints the three addresses.
cert-manager renews the certificate before it expires.

The account that runs OpenTofu needs `roles/dns.admin` on the zone to create the records and to grant the zone role; `gke_project.py setup --dns-zone ZONE` grants it to the operator on that zone only.
For repeated test deployments, `--staging-certificate` requests the certificate from the Let's Encrypt staging environment, whose certificates browsers do not trust.

Remove the previous installation when switching between trusted service and staging or internal certificates. The deployment tool refuses a test installation while the trusted Certificate or its Secret remains.

Without a DNS zone, the console host and the session domain come from `--values`, the listeners present certificates of the platform CA, and the operator points those names at the printed address.

#### Retained Public Certificate

Each project has one trusted public host set.
Run `gke_project.py setup --dns-zone ZONE --public-tls` to prepare the persistent Secret Manager secret `heartwood-public-tls` and scoped operator roles. Setup creates an empty container only if none exists, keeps it outside the cluster and OpenTofu state, and reads no secret values.
Run the deployment tool with the locked Python environment in `reference-platform/services` for certificate validation.
The operator and the renewal workload need the project custom role `heartwoodCertificate` scoped to that secret and its versions with `secretmanager.secrets.get`, `secretmanager.secrets.update`, `secretmanager.versions.list`, `secretmanager.versions.access` and `secretmanager.versions.add`.
The update permission lets the writer advance a version alias and also permits other metadata changes.
The workload uses the GKE workload identity principal for the Kubernetes ServiceAccount `heartwood-platform/heartwood-public-tls`.
It has no Kubernetes API token.
Keep secret administration and retirement separate from these grants.

Setup binds the operator's certificate role using an IAM condition restricted to the dedicated secret and its versions. Setup also grants `heartwoodCertificatePolicyManager`, with only `secretmanager.secrets.getIamPolicy` and `secretmanager.secrets.setIamPolicy`, conditional on that exact secret. An administrator or operator uses that policy access to manage the renewal workload's separate grant on the secret. Do not grant the workload access while qualification fixtures exist.
The operator also needs `resourcemanager.projects.get`, `resourcemanager.projects.getIamPolicy` and `serviceusage.services.use` on the project.
For trusted service, qualification and projects with Secret Manager enabled, the command checks the workload’s direct project and secret grants.
Check inherited access, the custom role definition and permission changes that are still propagating separately.
The command refuses trusted deployment while the qualification binding exists.

For the first issuance, check for a retained pair before using `--initialize-certificate` with an empty secret.
On a rebuild the command validates the public chain, all three host names, key and lifetime before creating the Kubernetes Secret once, ahead of the Certificate.
A missing or unreadable store stops deployment.
A certificate in its final third of validity or past expiry needs renewal.
A running installation keeps its own Secret.
The operator saves the current pair and checks it again before removing the cluster.
Each trusted deployment and rollout runs the renewal Job and waits for it to confirm its permissions and the stored pair.
Use the operator deployment to configure the certificate project and the console's Envoy connection policy before the first continuous rollout.

The `heartwood-public-tls` CronJob checks every ten minutes and saves renewals.
Each version contains one JSON object with the base64 values of `tls.crt` and `tls.key`.
The `current` alias selects the accepted version.
An unchanged pair adds no version.
An older certificate, an earlier expiry or a concurrent alias change stops the save.
Check failed Jobs and compare the accepted certificate with the live one before dismantling the installation.
If the newest version and the alias disagree or versions exist without an alias, validate their host names, public trust, key and dates before assigning `current` to the verified version.
Never print the payload or key.

Use `--staging-certificate` for tests.
It selects a separate Certificate and Secret and omits the renewal writer.
Before switching to fixtures, verify the saved copy and remove the trusted installation using the deployment tool. With the operator credentials, set the workload access for the next installation while no cluster exists:

```bash
python3 reference-platform/tools/gke_tls_access.py --project PROJECT --mode fixtures
```

The command shows the exact policy change and checks the complete project cluster inventory before updating it. It refuses an existing cluster. Use `--mode trusted` on an empty project before a trusted installation, after confirming that fixture and qualification access is gone. It changes only the exact workload's certificate role on the dedicated secret. Review inherited and alternate access separately.
The chart refuses a trusted certificate with the cluster test fixtures or the synthetic model. A cluster administrator can act as a workload in its namespaces.
Keep the workload grant revoked throughout qualification, including cluster recreation under the same name.

## GPU Nodes

The GPU node pool adds spot nodes in the cluster's zone by default.
The OpenTofu variable `gpu_provisioning` selects `spot` or `on-demand` nodes, and `gpu_zones` lists the zones of the region in which the pool may add nodes.
`gpu_node_count_max` bounds the pool's nodes in each of its zones.
The deployment tool passes its environment to OpenTofu, so each `deploy` sets these variables as `TF_VAR_` environment variables:

```bash
TF_VAR_gpu_provisioning=on-demand TF_VAR_gpu_zones='["us-central1-a","us-central1-b"]' \
  python3 reference-platform/tools/gke_deployment.py deploy --project PROJECT \
  --images values-published.yaml --values deployment.yaml
```

A `deploy` without them plans the default pool again.
A change of the provisioning model replaces the pool, `gpu-l4-spot` or `gpu-l4-on-demand`, which has no node while no GPU task runs.
`gpu.nodeSelector` in `values-gke.yaml` selects the pool's nodes by their accelerator label, so GPU tasks run on the pool with either provisioning model.

Each GPU task runs in one zone.
Its workspace claim uses the StorageClass `standard-rwo`, which creates the Persistent Disk once the first pod that uses the claim is scheduled, in the zone of that pod's node.
That pod is the task's worker, and the task's executor runs on the worker's node because of its required pod affinity.
Different tasks can run in different zones.
The worker's Job does not retry, so a worker that a spot preemption stops ends its task instead of starting again in another zone.

## Continuous Deployment

A commit of `main` whose images the Native Qualification workflow published reaches an environment's cluster in three steps, each of which decides one thing:

```mermaid
flowchart LR
    Job["GitHub Actions job<br/>in the GitHub environment"] -->|"identity token,<br/>record and attestation"| Function["Deployment function<br/>in the project"]
    Function -->|"creates through the<br/>DNS-based endpoint"| Rollout["Rollout Job<br/>in the cluster"]
    Rollout -->|"helm upgrade"| Release["Release<br/>heartwood-platform"]
```

GitHub decides who and what may deploy, with the protection rules of the environment.
The [deployment function](#deployment-function) decides whether the commit is deployed: only a published and attested commit that is ahead of the deployed one.
The [rollout](#rollout) in the cluster upgrades the release.
The job holds no cloud secret and never connects to the Kubernetes API.

### Deployment Workflow

[`platform-deployment.yml`](../../../.github/workflows/platform-deployment.yml) is a reusable workflow that deploys one commit to one environment.
Its job runs in the GitHub environment of that name, with the steps of [`platform_deployment.py`](../../tools/platform_deployment.py).
It downloads the commit's verified record of published images from the Native Qualification run and the record's attestation, and obtains an identity token of the deployment identity for the function through workload identity federation; no key is stored and no credential file is written.
It sends the request to the function, as a validation in a dry run, and asks the function until the rollout ended; a failed rollout fails the job with its reason.
It then asks the console for the commit it runs and for whether it presents itself as a development preview, as the environment should, and checks that the console and the sign-in at the identity provider answer.
One deployment of an environment runs at a time, and a dry run waits apart from the deployments, so it never replaces one that waits.

[`continuous-deployment.yml`](../../../.github/workflows/continuous-deployment.yml) starts it for `dev` after every run of the Native Qualification workflow on `main`, once that run ended.
It deploys the run's commit when the job that verifies the published images passed, also when a later job of the run failed, and passes a run without verified images over.
When a newer commit was deployed meanwhile, the function refuses the older one and the run ends without an error.
A manual run takes a commit of `main`, the Native Qualification run that published and verified its images, and `dry_run`, which is on by default and checks the request without starting a rollout.

The GitHub environment needs these settings, which the workflow does not create:

| Setting | Value |
|---|---|
| Deployment branches | For `dev`, the branch `main` only |
| Variables `WORKLOAD_IDENTITY_PROVIDER`, `DEPLOYMENT_SERVICE_ACCOUNT`, `DEPLOYMENT_FUNCTION_URL` | As `gke_project.py setup --deployment` prints them |
| Variable `CONSOLE_URL` | The console's address, `https://NAME` of `--dns-name` |
| Secrets | None |

The deployment of `dev` sets the chart value `deployment.preview` to `true` in a file of `deploy --values`, so the console states that the installation is a development preview; a rollout keeps the value, and the workflow's check fails without it.
The check needs the [public host names](#public-host-names), because it reaches the console and the identity provider from outside the cluster.

Google Cloud accepts the job's token only under the [provider's condition](#deployments-from-github): from this workflow file, called by `continuous-deployment.yml`, on the environment's ref, in a job that GitHub admitted to the environment.

### Rollout

A rollout upgrades the release from inside the cluster to the images of one published commit.
It runs as the Job `heartwood-rollout` in the namespace `heartwood-deployment`, from the deployment image `heartwood-deployment` of that commit, which holds the chart, Helm, kubectl and `gke_deployment.py` with the tools it imports.
The Job's container receives the commit's record of published images in `HEARTWOOD_ROLLOUT_RECORD` and the commit that the deployment function found deployed in `HEARTWOOD_ROLLOUT_OVER`, and runs `gke_deployment.py rollout`, which:

1. refuses a cluster without an installed release and a record of its deployment, because the first installation is the operator's `deploy --continuous-deployment`;
2. takes the [update hold](#update-hold) with its drain off, under which no other command changes the release, and starts the platform's writers that an interrupted [backup](#backup-on-request) left stopped;
3. reads the commit that the release runs from the values of the last revision that Helm deployed and refuses a release without one, corrects the record when it names another commit, and refuses when that commit is no longer the one that the function compared, so a deployment that ended meanwhile is not replaced by an older commit;
4. refuses a cluster whose recorded digest differs from the digest of its own commit's cluster prerequisite scripts, `values-gke.yaml` and OpenTofu configuration, because a rollout changes none of them; `deploy` with that commit applies them and records the new digest;
5. refuses a record with an image outside the registry of `images.platformServices` of the installed release;
6. switches the hold's drain on and waits for the session gateways as `deploy` does, and fails without changing the release when a gateway still runs work after 30 minutes;
7. rolls a release that an interrupted upgrade left pending back to the last deployed revision, and refuses a release that a removal left unfinished;
8. runs `helm upgrade --reset-then-reuse-values --rollback-on-failure` with the chart of its image and one values file with the record's image pins and commit, so the values of the last release stay: the operator's, the cluster facts and the GKE values;
9. records the commit in the ConfigMap `heartwood-deployment`, because the release runs it from then on;
10. waits until the platform's deployments are available, its stateful sets are rolled out and the Gateway is programmed;
11. checks the renewal Job on a trusted installation and records success before releasing the hold.

Helm runs in the cluster, so the chart's lookups keep the credentials and the certificate authority of the first installation, as in an upgrade by `deploy`.
A failed upgrade is rolled back to the last deployed revision.
A rollout whose pod Kubernetes terminates, for example when its node is drained, stops Helm and deletes the hold; the next rollout rolls the pending release back.
A pod that ends without that, such as one whose node is lost, leaves the hold until it ends two hours after it was taken, or until an operator deletes the ConfigMap.
An operator installation clears the previous rollout confirmation before it changes the release.
The ConfigMap keeps the deployed commit in `commit`, the digest of step 4 in `fingerprint`, and the last rollout in `rollout` with its commit, its `outcome` and, after a refusal of steps 1 to 7, the reason; any other failure is in the Job's log.
A rollout writes the commit only under the hold, and its outcome as a key of its own; the digest is written by `deploy` alone.
The revision of an upgrade that was interrupted or failed names a commit that Helm did not deploy, so the record keeps the commit of the last deployed revision until an upgrade succeeds.

`deploy --continuous-deployment` installs these objects right after it installed or upgraded the release:

| Object | Content |
|---|---|
| Namespace `heartwood-deployment` | Enforces the restricted Pod Security level |
| ServiceAccount `heartwood-deployer` with the ClusterRoleBinding `heartwood-deployer` | The identity of the Job, with `cluster-admin`, because the chart holds cluster-wide roles and admission policies |
| Role and RoleBinding `heartwood-deployment-function` | The service account `heartwood-deployment-function@PROJECT.iam.gserviceaccount.com` may create Jobs, read and delete the Job `heartwood-rollout` and read the ConfigMap `heartwood-deployment`, in this namespace only |
| ValidatingAdmissionPolicy `heartwood-rollout-jobs` | Admits in the namespace only the Job `heartwood-rollout`, whose pod template meets the rules of `heartwood-rollout-pods` |
| ValidatingAdmissionPolicy `heartwood-rollout-pods` | Admits in the namespace only pods that run as `heartwood-deployer` with one container of the image `heartwood-deployment` by digest from the registry of the release's platform services image, without a command, arguments, lifecycle hook or probe of its own, without init or ephemeral containers, with no variable but `HEARTWOOD_ROLLOUT_RECORD` and `HEARTWOOD_ROLLOUT_OVER` by value, and with no volume but empty directories and the volume `kube-api-access-*` with the ServiceAccount's token, the cluster's CA certificate and the namespace, which Kubernetes adds |
| ValidatingAdmissionPolicy `heartwood-rollout-connections` | Refuses in the namespace, to everyone, the subresources `pods/exec`, `pods/attach`, `pods/portforward` and `pods/proxy`, with which the Kubernetes API runs a command in, attaches to, forwards a port of or proxies a request to a pod, because the pod of a rollout holds the token of `heartwood-deployer` |
| ConfigMap `heartwood-deployment` | The commit of `deployment.commit` of the last revision of the release that Helm deployed and the digest of what a rollout leaves as it is |

The three policies have the failure policy `Fail`.
The command installs the namespace and the policies first, and the ServiceAccount and the function's rights only once the API server refuses a Job of another shape, because a new policy takes effect a moment after its creation.
The image's repository follows from `images.platformServices` of the release, which has to be the published `heartwood-platform-services` image.
A release whose values name no commit records none, and no rollout starts until a deployment with the values of `publish_images.py values`.
`deploy` installs the images of `--images` whichever commit is deployed and records their commit, so a deployment with the values of an older commit replaces a newer one that a rollout installed.
A deployment without `--continuous-deployment` deletes the namespace, the ClusterRoleBinding and the policies, and says so when it removed them.

### Deployment Function

The function `heartwood-deployment`, deployed from `deployment/` by the [project setup](#deployments-from-github), starts [rollouts](#rollout).
Cloud Run admits a request only with an identity token of a member with an invoker role, which the function's own policy gives to the deployment identity alone.
The function decides what is deployed.

`POST /deployments` takes a JSON object:

| Field | Content |
|---|---|
| `environment` | The environment, which has to be the function's own |
| `commit` | The full commit to deploy |
| `images` | The digest of each image of the commit, by image name |
| `record` | The text of the commit's record of published images, `published-images.json` |
| `attestations` | One to 30 Sigstore bundles of the record's attestation, as `gh attestation download` writes them |
| `github_token` | A GitHub token that may read the repository, with which the function compares the commits; the function sends it to GitHub alone |
| `validate_only` | `true` checks everything and starts nothing |

The function starts a rollout only after every check passes:

1. The record names the commit, every image under the commit's tag by digest in the repository's registry, and no source ref, as a record from `main`.
2. The digests of the request are exactly the record's.
3. A bundle verifies against Sigstore's public instance, with a signing certificate that names the Native Qualification workflow of the repository on `refs/heads/main` as signer, the repository by name and by identifier, that ref and the commit, and with a statement that names the digest of the record.
4. No rollout Job runs.
5. The cluster's ConfigMap `heartwood-deployment` records a deployed commit; the first installation is the operator's.
6. The requested commit matches the deployed one or GitHub compares it as ahead of that commit.

It then deletes a finished Job `heartwood-rollout` by its UID and creates the Job with the deployment image of the record, the record in `HEARTWOOD_ROLLOUT_RECORD`, the deployed commit that it compared in `HEARTWOOD_ROLLOUT_OVER` and the commit as an annotation.
The Job has one name, so of two requests at once one is refused.
The function reads the Job before the deployed commit and deletes only the Job it read, so a rollout that ran in between is not replaced by an older commit.
For the deployed commit, the function returns `deployed` only when the last Job succeeded with the requested image record and the cluster recorded success. Otherwise the function starts a new rollout to reconcile the installation, unless the request only validates it.

| Answer | Status | Meaning |
|---|---|---|
| `outcome` `started` | 202 | The rollout Job was created |
| `outcome` `deployed` | 200 | The last rollout of this commit and image record succeeded |
| `outcome` `valid` | 200 | With `validate_only`: every check passed |
| `error` `invalid-request`, `environment`, `invalid-record` | 400 | The request or its record is malformed or for another environment |
| `error` `invalid-request` | 413 | The request is larger than 1 MiB |
| `error` `not-found`, `method-not-allowed` | 404, 405 | Another path than `/deployments`, or another method than `GET` and `POST` |
| `error` `unverified-record` | 403 | No bundle attests the record for the commit |
| `error` `commit-not-in-record`, `digest-not-in-record` | 409 | The commit or a digest is not the record's |
| `error` `no-deployed-commit` | 409 | The cluster records no deployed commit |
| `error` `older`, `diverged` | 409 | The commit is behind the deployed one, or not a descendant of it |
| `error` `running` | 409 | A rollout runs |
| `error` `github-unavailable`, `verification-unavailable`, `cluster-unavailable` | 502 | GitHub, Sigstore's trust root or the cluster did not answer as expected |

`GET /deployments` answers with `deployed`, the deployed commit, and `rollout`, the last rollout Job with its `commit`, its `state` (`running`, `succeeded` or `failed`) and, for a rollout that refused its cluster, the `reason`.

The function reads the cluster's DNS-based endpoint from the GKE API and calls the Kubernetes API there with its own access token, which Google's metadata server issues; it holds no key and no kubeconfig.
In the cluster it may create, read and delete the Job and read the ConfigMap, as [Rollout](#rollout) lists, and the admission policies there admit only the Job of the published deployment image.
Its log names each refusal and each started commit, and no token and no request body.

## Suspend and Resume

> [!WARNING]
> A suspension ends every agent turn and batch task that runs on the cluster and discards the data on the nodes' own storage.

```bash
python3 reference-platform/tools/gke_deployment.py suspend --project PROJECT
python3 reference-platform/tools/gke_deployment.py resume --project PROJECT
```

`suspend` removes every node of the cluster and keeps the cluster, the disks of the platform's volumes, the reserved address, the load balancer and every Kubernetes object.
While another command holds the platform with the [update hold](#update-hold), it stops before it asks and names the holder.
It shows the project's resources with their estimated cost and the node pools it changes, and asks before it changes anything.
It then disables autoscaling of every node pool, so the autoscaler cannot add a node to one pool while another is resized, and resizes the pools' managed instance groups to zero through Compute Engine, as the [spend limit](#spend-limit) function resizes them, because GKE's own resize of a node pool to zero has replaced the pool's node instead of removing it.
It waits until the instance groups hold no instance, and fails when the target size of a group was raised again meanwhile.
It ends with an inventory of the project, each resource with its estimated cost, and exits with a non-zero status when a VM of the cluster is left.
The cost of what stays continues: the cluster management fee, the disks, the address and the forwarding rule.
With a [backup plan](#backup-and-restore), `suspend` pauses the plan's schedule, because a cluster without nodes takes no backup, and `resume` continues it; the spend limit function does not pause it, so backups fail until `suspend` runs, which pauses it also when no node is left, or the cluster is resumed.

While another command holds the platform with the [update hold](#update-hold), `resume` stops before it asks and names the holder, because it starts writers that a backup stopped; when the cluster has an installed release, it starts them under a hold of its own once a node is ready, and stops there when another command took the hold meanwhile; running `resume` again continues.
It shows the project's resources and the estimated cost of the running deployment, and asks before it enables autoscaling of each node pool again with the bounds of the OpenTofu state.
The autoscaler then adds nodes for the platform's pending pods.
When no node is ready within six minutes, the command resizes the instance groups of each pool whose lower bound is above zero, the `system` pool, to that bound.
It waits until the platform is healthy as `deploy` does: the deployments are available, the stateful sets are rolled out, the Gateway is programmed with its load balancer at the reserved address, and a TLS handshake with the console host completes.
[Suspension](../../README.md#suspension) describes what the platform keeps and what researchers see afterwards.

Both commands take `--state-prefix` and `--yes`, and can be run again after an interruption; a cluster that is already suspended or running is checked again without a question.

## Backup and Restore

> [!WARNING]
> A backup holds every credential of the platform and all of its data.
> A backup plan and its backups are billed until they are deleted, also after the cluster is removed.

The platform's state lies on the volumes of its cluster.
With `--backup`, the deployment keeps a backup plan of [Backup for GKE](https://cloud.google.com/kubernetes-engine/docs/add-on/backup-for-gke/concepts/backup-for-gke), which stores backups outside the cluster, in the cluster's region.
The option is off by default; a deployment without it has no plan, no agent in the cluster and no cost of either.

```bash
python3 reference-platform/tools/gke_project.py setup --project PROJECT --backup
python3 reference-platform/tools/gke_deployment.py deploy --project PROJECT \
  --images values-published.yaml --values deployment.yaml --backup
```

`setup --backup` enables the Backup for GKE API and grants the operator `roles/gkebackup.admin`.
`deploy --backup` enables the Backup for GKE agent in the cluster and creates the plan, named after the cluster.
`--backup` is given on every run of such a deployment, like the DNS options; a run that would delete the plan stops before it asks.
Each such run continues a paused schedule once the platform is healthy.
`--backup-schedule CRON` sets the schedule in UTC, daily at 09:17 by default, and `--backup-retain-days DAYS` the days after which a backup is deleted, 30 by default.

The plan covers the namespaces `heartwood-platform` and `heartwood-sessions`, with their Secrets and a Persistent Disk snapshot of each volume: the databases of the control, data and job services, PostgreSQL with the Keycloak and LiteLLM data, the object store, and the home volume of each session.
The session namespaces `hw-s-*` and the job namespaces `hw-jobs-*` are outside the plan, because the control service and the chart create them again.
The fee of a plan counts its namespaces, so the plan costs the same for any number of sessions and projects; `deploy` and the [cost check](#cost-check) show the estimate.
A backup holds at most 1,000 volume claims of a namespace.

### Scheduled Backups

A scheduled backup runs while the platform runs and does not stop it.
Each volume is backed up as it was on disk at one moment, as after a loss of power, which every store of the platform recovers from at its next start.
The volumes of one backup are not taken at the same moment, so an operation that changed two stores during the backup can be in one and not in the other.
After a restore from a scheduled backup, the platform settles such operations as follows:

| Stores | State after the restore |
|---|---|
| A compute reservation without a job record, or with a job record that is settled | The job service settles the reservation at its next reconciliation: at no run time without a record, with the recorded run time otherwise |
| A session whose worker key the model proxy does not have | The control service counts the key's whole budget as estimated spending; the session launches with nothing left to spend, or is deleted |
| A session that is marked for revocation | The control service removes its access at its start, and settles it then or at the next start |
| A member without a Keycloak user, or a user without membership | The person signs in as a new user or is not a member; an administrator invites them again |
| An object store without an object of the data catalog | The catalog is part of the chart values, and the installation of the chart that follows the restore writes every catalog object into the store again |
| An object store with an object that the catalog does not name | The object is not listed and not copied; a batch task of the project that names its identifier still reads it |
| An object store without all objects of a mounted dataset version | The chart does not write mounted versions, and sessions mount what the store holds, also those launched before the version is published again; `deploy --restore` names the projects that mount a version; publish and verify each version again with the store's root account, as [Restore Into a New Cluster](../../README.md#restore-into-a-new-cluster) describes |

The cost check and `deploy` warn when no backup succeeded since the last two scheduled times, when the schedule is paused and when the plan is deactivated.

### Backup on Request

```bash
python3 reference-platform/tools/gke_deployment.py backup --project PROJECT
```

`backup` takes a backup that is exact across the stores.
While another command holds the platform with the [update hold](#update-hold), it stops before it asks and names the holder.
It takes the update hold itself until the platform's writers run again, so no deployment, rollout or resumption starts them while the backup is taken.
It asks, and then stops the console, the control service, every session's gateway, the job and data services, the model proxy, Keycloak, the object store and PostgreSQL, takes a backup under the plan, checks that it succeeded and holds the Secrets and a volume of every bound claim, starts the platform again and waits until it is healthy.
A gateway that stops revokes its session's worker first, within the pod's grace period of 420 seconds, and the command waits up to 480 seconds for the gateways to end.
It then reads the journals on the volume of every session gateway, also of sessions stopped before, with pods that mount 20 volumes read only at a time, and stops without a backup when a journal does not end with its worker revoked or ends with an unfinished append, naming the session and the conversation.
It also stops without a backup when the volume of a session gateway is being deleted or is in a phase other than bound or pending, because its journals cannot be read.
The gateway revokes a worker of its own infrastructure when the session is launched again.
In a cluster restored from a backup, launching the session again lets its gateway record that the earlier infrastructure was removed, with the ConfigMap `heartwood-restore`.
Any other worker that ran on other infrastructure needs the steps of [`HW-WORKER-002`](../../../documentation/reference/troubleshooting.md#hw-worker-002-worker-attempt-ran-on-other-sandbox-infrastructure); the backup can be repeated afterwards.
The platform is unavailable meanwhile: turns in progress end as after a [suspension](../../README.md#suspension), sessions read as stopped until their researchers launch them again, and a batch task that writes results meanwhile can fail.
The platform also starts again when the backup fails or the command is interrupted, and the command then deletes that backup, which is not exact; when it cannot, it names the backup.
Writers that a backup left stopped, for example when its machine stopped, are started by the next `backup`, rollout, or `deploy` or `resume` of a cluster with an installed release, each under its update hold.
The command prints the backup's name and the time at which its retention ends.

### Restore

```bash
python3 reference-platform/tools/gke_deployment.py deploy --project PROJECT \
  --images values-published.yaml --values deployment.yaml --backup --restore BACKUP
```

`deploy --restore` restores a backup into a new cluster of the same project and region.
`BACKUP` is the name of a backup of the deployment's plan, as `backup` and `remove --keep-backups` print it and the cost check lists the newest ones; the other arguments are those of the lost deployment.
The command:

1. reads the backup and stops before any change when it did not succeed, holds no Secrets or volume data, lacks one of the two namespaces or holds no volume of the control service's database or of PostgreSQL;
2. plans the import of the kept plan into the OpenTofu state when the state does not hold it, which the apply after the question performs, and plans the cluster at the Kubernetes minor version of the backup's cluster, because Backup for GKE restores into the backup's minor version or one of up to three minor versions above it; when the release channel no longer offers that version, it plans the lowest offered one in that range, and it stops before any change when the channel offers none;
3. shows the cost, the changes and the backup with its time, and asks;
4. creates the cluster and installs the prerequisites as `deploy` does;
5. stops when the cluster already holds the release or a volume claim of the platform, or runs a minor version below the backup's or more than three above it; Backup for GKE refuses the restore into a version that it does not support;
6. creates the two namespaces, pauses the plan's schedule, and creates a restore plan and a restore, which brings back the volume claims of both namespaces with their volumes, the Secrets of `heartwood-platform` and the realm file `keycloak-realm`, and checks that every claim is bound and the Secrets exist;
7. stops when the chart of this checkout, the issuer or the PostgreSQL image differs from what the restored objects record;
   it then writes the ConfigMap `heartwood-restore` with the backup's name and completion time, which states that the backup's cluster no longer exists, and stops instead when the cluster holds a session namespace `hw-s-*`;
8. installs the chart, waits until the platform is healthy, deletes the restore plan, continues the plan's schedule and names the projects that mount a dataset version.

Nothing else comes from the backup: no pod, Job, Service, route, policy or cluster-scoped object.
The chart finds the restored Secrets and keeps their values, so the databases, the platform CA, the actor key and the researcher identifiers stay valid.
The tool restores a trusted public certificate separately from Secret Manager. The restore filters exclude both public certificate Secrets and temporary cert-manager private keys. Helm's records of the lost release are left out, so the chart is installed anew.

A run that was interrupted is given again with the same arguments.
It checks the restored state, restores what is missing, and never uninstalls or rolls back the release: it deletes Helm's records of an unfinished installation and installs again over the restored state.
Until the restore is complete, a run without `--restore` stops before it installs or uninstalls the chart.
Once the platform runs, later runs leave `--restore` out; a run with it is refused, because the cluster holds the platform.

After a restore:

- every session reads as stopped; a launch creates its namespace again and gives it a new worker key that carries the spending of the earlier one;
- a turn that ran at the backup reads as interrupted, with the outcome of its approved actions unknown, and no approved action is sent again; the researcher continues in a new conversation.
  After an exact backup, the journal records the revocation of the turn's worker by the stopping gateway.
  After a scheduled backup, the session's gateway records it at its first launch with the ConfigMap `heartwood-restore`, because the worker's cluster no longer exists;
- a batch task that ran at the backup ends as failed, and its reservation is settled for the time until the loss was observed, at most its run time limit;
- a session whose worker key was being replaced at the backup can refuse to launch, because the replacement cannot be completed in a new cluster; it can be deleted, which settles its reservation.

A restore does not bring back:

- changes after the backup: projects, members, allocations, spending, datasets, job records and the work of sessions;
- removals and rotations after the backup: a removed member, a deleted user, a rotated client secret or model key and a signed-out session are as they were at the backup, so repeat them;
- turns and batch tasks that were in progress, the session namespaces with their sandboxes and project data copies, which a launch creates again, and the task records and logs of the executor;
- the public certificate, Helm's history and invitations and requests that expired meanwhile.

A restore into another project or region, and a restore into a cluster that runs the platform, are not offered.
To return a running platform to a backup, remove the deployment with `--keep-backups` and restore.

### Protection of Backups

Whoever can restore a backup into a cluster administers that platform and reads its data: the backup holds the Keycloak database with its credentials and signing keys, the LiteLLM master key and virtual keys, the key of the platform CA, the actor key, the researcher identifier key and the operator's Secrets of `heartwood-platform`.
Access to backups is access to the roles of Backup for GKE in the project.
Grant `roles/gkebackup.admin`, `roles/gkebackup.backupAdmin` and `roles/gkebackup.restoreAdmin` only to those who operate the deployment; `setup --no-backup` removes the operator's `roles/gkebackup.admin`.
Backups are encrypted at rest with keys that Google manages, and Backup for GKE stores them in a project that Google manages, so they do not appear among the project's disk snapshots.

## Remove

> [!WARNING]
> The removal deletes every volume of the platform with its data.

```bash
python3 reference-platform/tools/gke_deployment.py remove --project PROJECT
```

While another command holds the platform with the [update hold](#update-hold), the command stops before it asks and names the holder.
It shows the project's resources with their estimated cost and asks before it deletes anything.
After the question it takes the hold itself, with its drain off, when the cluster has an installed release, and keeps it through the final backup of `--keep-backups` and the uninstallation, so no rollout starts the platform's writers again or upgrades the release meanwhile.
For trusted service the command stops the dedicated cert-manager controller, waits for its pods to exit and confirms the final certificate in Secret Manager before it removes the release.
If removal fails, the command attempts to restore the controller replicas. Check renewal before returning the cluster to service.
It then:

1. uninstalls the chart release;
2. deletes the namespaces `heartwood-platform`, `heartwood-sessions`, `hw-s-*` and `hw-jobs-*` with their volume claims, and waits until every PersistentVolume is gone, so the Persistent Disks behind them are deleted;
3. removes the cluster prerequisites, which waits until the load balancer of the data plane is deleted;
4. runs `tofu destroy`, which deletes the cluster, its node pools, the address, the DNS records, the network, and the service accounts with their IAM bindings.

While the deployment's backup plan holds backups, the command needs one of two options and stops without a question otherwise:

- `--delete-backups` deletes the backups and the plan before the cluster: it pauses the plan's schedule, so the schedule starts no backup meanwhile, and stops before it deletes anything when a backup is under a delete lock;
- `--keep-backups` first takes a [backup with the platform stopped](#backup-on-request), pauses the plan's schedule and keeps the plan and its backups outside the OpenTofu state.
  A cluster without ready nodes, or one that no longer holds the deployed release with the platform's volumes, Secrets and realm file after an interrupted removal, takes no final backup, which the command states before it asks; without any backup it stops.

A plan without backups is deleted with the deployment; when its schedule took a backup by the time the command pauses it, the command stops before it deletes the plan or the cluster and then needs one of the two options.
With `--keep-backups` the command ends with the kept plan, each backup with its size and the time at which Backup for GKE deletes it, and their estimated cost; `remove --delete-backups` deletes them later, also when the cluster is gone.

It ends with an inventory of the project, each resource with its estimated cost.
When a resource of the deployment is left, the command names it and exits with a non-zero status.
Unless `--keep-backups` is given, a backup plan or backup of the deployment that is left counts as well.
The resources of the deployment are the cluster, the VMs and boot disks of its node pools, the disks that the Persistent Disk CSI driver created for volume claims in the platform's namespaces, the address `CLUSTER-gateway`, and the forwarding rules at that address or of the Service `envoy-gateway-system/heartwood-sessions-gateway`.
A repeated run skips the steps in the cluster once the project’s cluster list no longer contains it.
When the cluster is provisioning, stopping or failed, removal stops until the cluster is gone or its API is accessible for certificate verification.
What the project setup created stays: the operator, spend limit and deployment service accounts, the state bucket, the budget, the spend limit function, and the workload identity pool and the deployment function of a setup with `--deployment`.
The Compute Engine and Kubernetes Engine APIs stay enabled, because other resources in the project can depend on them.
`--yes` skips the question.

## Prerequisites

- OpenTofu 1.13 or later, the Google Cloud CLI (`gcloud`) with `gke-gcloud-auth-plugin`, Python 3.12 or later, and OpenSSL.
- For the deploy and remove commands also kubectl, Helm, bash, curl and jq.
- An existing Google Cloud project that is linked to a billing account, with quota for one NVIDIA L4 GPU in the chosen region, spot by default or on-demand, as [GPU Nodes](#gpu-nodes) describes.
- For the project setup, a `gcloud` sign-in of your own account with Owner, or with Editor and Project IAM Admin, on that project, without service account impersonation. No role on the billing account is needed.
- For the deploy and remove commands, the credentials that [Credentials](#credentials) describes.

## Project Setup

> [!WARNING]
> The setup creates resources that are billed to the project: the state bucket, the spend limit function with its build and container image, and their logs.

From the repository root:

```bash
python3 reference-platform/tools/gke_project.py setup --project PROJECT
```

The command shows the signed-in account, its roles, the billing account, the VMs and clusters in the project, and the changes it will make, and asks before it changes anything.
It then:

- enables the APIs that the configuration, the state bucket and the spend limit need;
- creates the operator service account `heartwood-operator` with the roles below;
- creates the state bucket `gs://PROJECT-heartwood-state` in `us-central1` with object versioning, uniform bucket-level access and public access prevention;
- sets up the spend limit described below;
- grants the operator `roles/gkebackup.viewer`, with which the cost check and a removal list the backup plans and backups of the project;
- with `--backup`, enables the Backup for GKE API and grants the operator `roles/gkebackup.admin`, which a deployment with [backups](#backup-and-restore) needs; with `--no-backup`, it removes that role of the operator; omitting either flag preserves the existing grant;
- with `--dns-zone ZONE`, grants the operator `roles/dns.admin` on that Cloud DNS managed zone, and removes a binding of that role for the operator on the project; a signed-in account that is not Owner and holds neither `roles/dns.admin` nor `roles/iam.securityAdmin` on the project receives `roles/dns.admin`, which setting the zone's IAM policy needs;
- with `--dns-zone-domain DOMAIN`, creates or verifies the public managed zone and prints the authoritative nameservers for delegation;
- with `--public-tls`, prepares the retained certificate store and scoped operator roles;
- with `--provider-client-secret SECRET`, prepares the credential's secret container and scope-restricted operator accessor;
- with `--deployment ENVIRONMENT`, prepares [deployments from GitHub](#deployments-from-github);
- with `--qualification`, prepares the [GKE qualification from GitHub](#gke-qualification-from-github).

For a public development installation, supply the managed zone, console hostname and existing institutional client registration's secret name in one setup:

```bash
python3 reference-platform/tools/gke_project.py setup --project PROJECT \
    --dns-zone ZONE --dns-zone-domain example.org --dns-name dev.example.org \
    --public-tls --provider-client-secret PROVIDER_SECRET --deployment dev
```

The institution must delegate the zone if it is new, register the client and issue the credential. Add the credential to the named Secret Manager secret before deployment, without exposing its value. Use `--github-variable-dir DIRECTORY` with an existing output directory to export the nonsecret cloud-derived variables for each selected environment. After approval of the environment protections and the file contents, apply each file through GitHub's environment-variable interface, for example `gh variable set --env dev --env-file DIRECTORY/dev.env --repo SchmiedmayerLab/heartwood`. Qualification model profiles and credential provisioning remain separate. Setup makes no GitHub changes. Retain the store and state across cluster removal.

The command lists every account, grant and resource it will add before it asks.
It adds missing bindings, enables disabled APIs and creates resources that do not exist.
`--yes` skips the question.
The command stops before any change when `gcloud` impersonates a service account, through `CLOUDSDK_AUTH_IMPERSONATE_SERVICE_ACCOUNT` or the `auth/impersonate_service_account` property, because it runs as your own account.
The command ends with a line that states whether the spend limit is active, and exits with a non-zero status when a requested spend limit is not active.
With `--deployment`, a further line states whether the deployment function is deployed, and the status is non-zero when it is not.
With `--qualification`, a further line states whether the qualification's GitHub environment can sign in to the project, and the status is non-zero when it cannot.

### Grants

| Member | Role | Scope |
|---|---|---|
| `heartwood-operator` | `roles/container.admin`, `roles/compute.admin`, `roles/iam.serviceAccountAdmin`, `roles/iam.serviceAccountUser`, `roles/serviceusage.serviceUsageAdmin`, `roles/logging.viewer` | Project |
| `heartwood-operator` | `roles/storage.objectAdmin` | Project, conditional on the state bucket and its objects |
| `heartwood-operator` | `roles/resourcemanager.projectIamAdmin`, with a condition that allows granting and revoking only `roles/container.defaultNodeServiceAccount` | Project |
| `heartwood-operator` | `roles/pubsub.publisher`, to publish a test notification, with the spend limit only | Project |
| `heartwood-operator` | `roles/dns.admin`, with `--dns-zone` only | The managed zone `ZONE` |
| `heartwood-operator` | `heartwoodCertificate` and `heartwoodCertificatePolicyManager`, with `--public-tls` | Conditional access to the dedicated TLS secret |
| `heartwood-operator` | `roles/secretmanager.secretAccessor`, with `--provider-client-secret` | Conditional access to the named provider secret |
| `heartwood-operator` | `roles/gkebackup.viewer`, and `roles/gkebackup.admin` with `--backup` only | Project |
| Signed-in account | `roles/iam.serviceAccountTokenCreator`, without `--encrypt-to` | `heartwood-operator` |
| Signed-in account | `roles/pubsub.admin` and `roles/run.admin` with the spend limit, `roles/iam.serviceAccountAdmin` for the bindings on service accounts, and `roles/dns.admin` with `--dns-zone` for the zone's IAM policy, when it is not Owner | Project |
| `heartwood-spend-limit` | `roles/container.clusterAdmin`, `roles/compute.instanceAdmin.v1`, `roles/run.invoker` | Project |
| `heartwood-spend-limit-build` | `roles/cloudbuild.builds.builder` | Project |
| Pub/Sub service agent of the project | `roles/iam.serviceAccountTokenCreator`, which projects created before April 2021 need for push deliveries | `heartwood-spend-limit` |
| Tokens of the workload identity pool `github` with the environment of `--deployment` | `roles/iam.workloadIdentityUser` | `heartwood-deployment` |
| `heartwood-deployment` | `roles/run.invoker`, as the only member of that role in the function's own policy | The function `heartwood-deployment` |
| `heartwood-deployment-function` | The custom role `heartwoodDeploymentFunction` with `container.clusters.get` and `container.clusters.connect` | Project |
| `heartwood-deployment-build` | `roles/cloudbuild.builds.builder` | Project |
| Signed-in account | `roles/iam.workloadIdentityPoolAdmin` and `roles/run.admin` with `--deployment`, when it is not Owner | Project |
| Tokens of the workload identity pool `github` with the environment `gke-qualification` | `roles/iam.workloadIdentityUser`, with `--qualification` | `heartwood-qualification` |
| `heartwood-qualification` | The custom role `heartwoodQualification` with `container.clusters.get` and `container.clusters.connect`, with `--qualification` | Project |
| `heartwood-qualification` | `roles/artifactregistry.writer`, with `--qualification` | The repository `heartwood-qualification` |
| `heartwood-operator` | Custom role `heartwoodQualificationRegistryPolicyManager` with repository IAM read and update permissions, with `--qualification` | The repository `heartwood-qualification` |
| `heartwood-reference-nodes`, the nodes' service account that OpenTofu creates | `roles/artifactregistry.reader`, with `--qualification` | The repository `heartwood-qualification` |
| Signed-in account | `roles/iam.workloadIdentityPoolAdmin` and `roles/artifactregistry.admin` with `--qualification`, when it is not Owner | Project |

If a selected setup feature needs to create or update a custom role and the signed-in account is not Owner, setup checks and grants missing `roles/iam.roleAdmin` to that account. Exact matching roles are reused.

With its own roles, the operator can create and change clusters, node pools, VMs, networks, disks and load balancers, create service accounts, enable APIs, read logs, and list, read and write objects in the OpenTofu state bucket.
Setup replaces the operator's unconditional project-wide DNS grant with the managed-zone grant and removes unconditional backup management when explicitly requested with `--no-backup`. It reports other legacy unconditional storage, IAM and secret grants for separate cleanup after verifying scoped access.
Its own conditional Project IAM Admin grant lets it grant and revoke only the GKE node role on the project. With public TLS setup it may manage the policy of the dedicated certificate secret. With qualification setup it may manage the policy of the disposable qualification repository. Its other roles do not let it grant other project roles, create or delete buckets, change DNS zones other than the zone of `--dns-zone`, or change billing.
These limits apply to the operator's own roles only.
Service Account Admin and Service Account User on the project let the operator act as every service account of the project and use that account's roles, so its effective access includes the roles of all service accounts in the project.
In many projects, the Compute Engine default service account holds Editor, and the operator can then use Editor through it.

Setup adds the conditional Project IAM Admin binding even if `heartwood-operator` already has an unconditional binding for that role.
The unconditional binding stays in place and continues to allow changes to other project roles.
Before removing it manually, verify that the operator has a separate binding that limits changes to `roles/container.defaultNodeServiceAccount`.

The command reads only direct bindings of the signed-in account.
An account that is Owner through a group, a folder or the organization still receives the three roles of its row, which add no access that Owner lacks.

### Deployments From GitHub

`setup --deployment ENVIRONMENT` lets the deployment workflow of the repository deploy the platform to this project from the GitHub environment of that name, without a stored credential.
The environments, the ref of the workflow runs that may deploy each and the workflow that calls the deployment workflow for each are in `DEPLOYMENT_ENVIRONMENTS` of `gke_project.py`: `dev` from `continuous-deployment.yml` on `refs/heads/main`.
The command creates:

- the workload identity pool `github` with the provider `heartwood` for tokens of `https://token.actions.githubusercontent.com` ([workload identity federation](../../../documentation/reference/glossary.md));
- the service account `heartwood-deployment`, the deployment identity, which tokens of the pool with the environment may act as, and whose only role is the invoker role on the deployment function;
- the service account `heartwood-deployment-function`, as which the [deployment function](#deployment-function) runs, with a custom role that lets it read the project's clusters and connect to their DNS-based endpoint, and no other role;
- the service account `heartwood-deployment-build`, which builds the function;
- the Cloud Run function `heartwood-deployment` in `us-central1`, which admits only callers with an invoker role.

The provider accepts a token only under this condition, which the command shows before it asks and sets again when it differs:

```text
assertion.repository_id == '1292868982' && assertion.repository_owner_id == '286150337' && assertion.environment == 'dev' && assertion.ref == 'refs/heads/main' && assertion.job_workflow_ref == 'SchmiedmayerLab/heartwood/.github/workflows/platform-deployment.yml@refs/heads/main' && assertion.workflow_ref == 'SchmiedmayerLab/heartwood/.github/workflows/continuous-deployment.yml@refs/heads/main'
```

The numeric identifiers name the repository and its owner also after a rename, the environment claim is present only in a job that GitHub admitted to that environment, the job's workflow reference names the reusable deployment workflow on the environment's ref, and the run's workflow reference names the workflow that calls it.
The provider names no audience of its own, so it accepts only tokens that were requested for its resource name.
The command removes every other member from the invoker role in the function's own policy, and stops before any change when the pool, the provider or the role is deleted or disabled or the provider names audiences or signing keys of its own.
A member with an invoker role on the whole project can call the function as well: `heartwood-spend-limit`, whose role the spend limit grants on the project, and accounts with Owner or Editor.
The function checks every request in the same way, whoever sends it.
It ends with the values for the variables of the GitHub environment:

| Variable | Value |
|---|---|
| `WORKLOAD_IDENTITY_PROVIDER` | The resource name of the provider, `projects/NUMBER/locations/global/workloadIdentityPools/github/providers/heartwood` |
| `DEPLOYMENT_SERVICE_ACCOUNT` | `heartwood-deployment@PROJECT.iam.gserviceaccount.com` |
| `DEPLOYMENT_FUNCTION_URL` | The address of the function |
| `CONSOLE_URL` | The public console URL, printed when `--dns-name` is supplied |

A run without `--deployment` leaves this setup as it is.
The function runs the source of the commit from which it was set up, with that commit's list of published images.
After a change to `deployment/` or to the checks of a record in `publish_images.py`, such as a further published image, run the setup again; until then the function refuses records of the new form with `invalid-record`.

### GKE Qualification From GitHub

Project setup prepares the qualification repository and grants the operator policy management on that repository only. During `deploy --qualification`, the operator verifies the owned cluster and dedicated node service account, grants repository reader access to that identity, and checks it before admitting the qualification identity to the cluster. A cluster rebuild does not require another administrator setup to restore the nodes' read access.

`setup --qualification` lets the [GKE qualification workflow](../../../.github/workflows/gke-qualification.yml) sign in to this project from the GitHub environment `gke-qualification`, without a stored credential.
The workflow qualifies a release candidate on the project's cluster, as [Release Qualification on GKE](../../README.md#release-qualification-on-gke) describes.
The command creates:

- the workload identity pool `github`, unless [deployments from GitHub](#deployments-from-github) created it, with the provider `heartwood-qualification` for tokens of `https://token.actions.githubusercontent.com`;
- the service account `heartwood-qualification`, which tokens of the pool with the environment `gke-qualification` may act as, with a custom role that lets it read the project's clusters and connect to their DNS-based endpoint;
- the Docker repository `heartwood-qualification` of Artifact Registry in `us-central1`, which holds the qualification's own test images and deletes each image 14 days after it was pushed; the service account may write to it, and the service account of the cluster's nodes may read it.

The provider accepts a token only under this condition, which the command shows before it asks and sets again when it differs:

```text
assertion.repository_id == '1292868982' && assertion.repository_owner_id == '286150337' && assertion.environment == 'gke-qualification' && assertion.ref == 'refs/heads/main' && assertion.job_workflow_ref == 'SchmiedmayerLab/heartwood/.github/workflows/gke-qualification.yml@refs/heads/main' && assertion.workflow_ref == 'SchmiedmayerLab/heartwood/.github/workflows/gke-qualification.yml@refs/heads/main'
```

The nodes' service account is created by [deployment](#deploy), which verifies the cluster and grants that identity read access to the repository before admitting qualification. Project setup can complete before the cluster exists.
The provider names no audience of its own, and the command stops before any change when the pool, the provider or the role is deleted or disabled or the provider names audiences or signing keys of its own.
What the service account may do in a cluster follows from Kubernetes RBAC alone.
The qualification installs chart values, launches a session and creates cluster-wide objects around it, which needs the rights of `cluster-admin`.
[`deploy --qualification`](#deploy) binds `cluster-admin` to `heartwood-qualification@PROJECT.iam.gserviceaccount.com` in the ClusterRoleBinding `heartwood-qualification`, which stays between runs, and a deployment without the option removes it.
The provider accepts every job of the qualification workflow on main in the environment `gke-qualification`; the environment's required reviewers decide which of those jobs start.
Right after the checkout, the workflow therefore stops unless the environment requires reviewers, does not let administrators bypass them, and one of them approved the run, which it reads through the GitHub API with the job's token; it reports whether self-review is allowed.
It also stops before it builds images when the service account may not administer the cluster or kubectl cannot check it.

The command ends with the values for the variables of the GitHub environment:

| Variable | Value |
|---|---|
| `WORKLOAD_IDENTITY_PROVIDER` | The resource name of the provider, `projects/NUMBER/locations/global/workloadIdentityPools/github/providers/heartwood-qualification` |
| `QUALIFICATION_SERVICE_ACCOUNT` | `heartwood-qualification@PROJECT.iam.gserviceaccount.com` |
| `QUALIFICATION_REGISTRY` | `us-central1-docker.pkg.dev/PROJECT/heartwood-qualification` |
| `GKE_PROJECT`, `GKE_LOCATION`, `GKE_CLUSTER` | The project and the zone and name of the cluster of this configuration by default, `us-central1-a` and `heartwood-reference` |

A run without `--qualification` leaves this setup as it is.
The repository is billed for its stored images.

### Operator Credentials

By default the command creates no service account key.
It lets the signed-in account act as `heartwood-operator` through service account impersonation, which needs `roles/iam.serviceAccountTokenCreator` on that service account.
Setting that binding needs a role such as Owner or Service Account Admin; when the signed-in account holds neither, the command grants it `roles/iam.serviceAccountAdmin` on the project.
To act as the service account:

```bash
export GOOGLE_IMPERSONATE_SERVICE_ACCOUNT=heartwood-operator@PROJECT.iam.gserviceaccount.com    # OpenTofu
export CLOUDSDK_AUTH_IMPERSONATE_SERVICE_ACCOUNT=heartwood-operator@PROJECT.iam.gserviceaccount.com  # gcloud
```

A single `gcloud` command can instead take `--impersonate-service-account=heartwood-operator@PROJECT.iam.gserviceaccount.com`.

For an operator machine without a Google Cloud sign-in, the command can write one key that only that machine can read.
On the operator machine, create a key pair and a certificate:

```bash
openssl req -x509 -newkey rsa:3072 -nodes -days 30 -subj /CN=heartwood-credential-transfer \
  -keyout transfer-key.pem -out transfer-certificate.pem
```

Copy `transfer-certificate.pem` to the machine that runs the setup and pass it with `--encrypt-to`:

```bash
python3 reference-platform/tools/gke_project.py setup --project PROJECT --encrypt-to transfer-certificate.pem
```

The command creates the key in a temporary directory, encrypts it to the certificate with `openssl smime`, writes only the encrypted file `heartwood-gke-credentials.pem` (or the file given with `--output`), and removes the plain key also when a step fails.
When the service account already has a key, the command keeps it and writes no file; `--new-key` creates a new key and deletes the earlier keys after the encrypted file is written.
On the operator machine, decrypt the key:

```bash
openssl smime -decrypt -binary -inform PEM -in heartwood-gke-credentials.pem \
  -inkey transfer-key.pem -out heartwood-gke-credentials.json
```

OpenTofu reads the key from `GOOGLE_APPLICATION_CREDENTIALS=heartwood-gke-credentials.json`, and `gcloud auth activate-service-account --key-file=heartwood-gke-credentials.json` signs `gcloud` in with it.

A service account key grants the service account's roles to whoever holds the file until the key is deleted.
Keep the certificate, the private transfer key and the decrypted key outside the repository checkout, and delete the service account key with `--new-key` or in the console when it is no longer needed.
The command checks the output directory before it creates a key, and deletes a new key again when the encryption or the copy fails.

### Spend Limit

A Google Cloud budget only sends alerts; it does not stop spending.
The command therefore connects a monthly budget to a function that suspends the project's compute:

- The budget `PROJECT monthly` covers the project's cost before credits, 1000 USD by default or the amount given with `--budget`.
  It sends emails at 25, 50, 80 and 100 percent of the amount and at a forecast of 100 percent to the signed-in account or the address given with `--alert-email`; the billing account's administrators are not notified.
  The command creates or updates only this budget; other budgets of the billing account stay as they are.
- The budget publishes its notifications to the Pub/Sub topic `heartwood-spend-limit`, which triggers the Cloud Run function `heartwood-spend-limit` in `us-central1`, deployed from `spend-limit/`.
- Once a notification reports a cost at or above the budget amount, the function disables autoscaling on every GKE node pool, resizes the pool's managed instance groups to zero through Compute Engine and stops every other started VM.
  It skips Autopilot clusters, and VMs with a local SSD, whose data stopping would discard, and reports them in its log.
  In a cluster with node auto-provisioning, the limit has no lasting effect, because GKE can create node pools again.
  A VM in a managed instance group outside GKE is started again by its group.
- An invocation fails, and Pub/Sub delivers the notification again, when at its end a node pool still has an instance, a VM has not stopped or a listing was incomplete.
  A node pool of a cluster whose GKE operation still runs at that point stays as it is until a later delivery.
  A notification older than 30 minutes is ignored.

Cost data reaches the budget with a delay of several hours or more, so the suspension follows the limit with that delay and the cost at that time can exceed the amount.
Clusters, persistent disks, reserved addresses, load balancers and Kubernetes objects are kept, and their cost continues after a suspension: the cluster management fee, the disks, the addresses and the forwarding rules.
Data on the nodes themselves is lost with the nodes; [Suspension](../../README.md#suspension) describes what the platform keeps.
After a suspension, autoscaling of the node pools stays disabled until `gke_deployment.py resume`, `tofu apply` or a manual change enables it again.

To continue in a month in which the limit was reached, run the setup again with a higher `--budget`.
A notification is accepted for 30 minutes after it was sent and its invocation can then run for up to 9 more minutes, the function's timeout, so wait 40 minutes after raising the budget before you [resume](#suspend-and-resume) with `gke_deployment.py resume`.

`--no-budget` sets up no budget, topic or function and leaves an existing spend limit as it is.

## Resources

| Resource | Configuration |
|---|---|
| Cluster | Zonal GKE Standard cluster, `REGULAR` release channel, control plane version 1.36, no default node pool (which needs 1.36.4-gke.1469000 or later) |
| Network | Dedicated VPC network and subnet with secondary ranges for pods and services |
| Network policy | Dataplane V2 (`ADVANCED_DATAPATH`), which enforces Kubernetes NetworkPolicy |
| Node image | Ubuntu with containerd on both node pools; the sandbox needs Landlock, which the kernel of Container-Optimized OS does not have; unlike Container-Optimized OS, the Ubuntu image has a package manager and a writable root file system |
| DNS | kube-dns without NodeLocal DNSCache; the platform's network policies allow DNS to the pods labelled `k8s-app=kube-dns`, and with the cache a pod under an egress policy cannot resolve names |
| Workload identity | Workload Identity pool `PROJECT.svc.id.goog`; node pools expose the GKE metadata server to pods |
| System node pool | `t2d-standard-8` nodes. Their cores start a worker within the gateway's 30-second limit for its first check, which `e2-standard-4` nodes did not. A batch task's executor has to fit on the node of its worker, which a four-core node that also runs the platform did not allow. The pool is autoscaled from one to three; the pool is created without nodes and receives its first node from the autoscaler within a few minutes |
| GPU node pool | `g2-standard-8` nodes with one NVIDIA L4 GPU each, spot by default or on-demand, in the cluster's zone by default or in the zones of `gpu_zones`, autoscaled from zero to one in each zone, as [GPU Nodes](#gpu-nodes) describes; GKE installs the driver, and on the Ubuntu image with Secure Boot GKE installed it and `nvidia-smi` reported an NVIDIA L4; the pool taints its nodes with `nvidia.com/gpu=present:NoSchedule`; the worker and the executor of a GPU task both run on one node of the pool, because they share the task's ReadWriteOnce workspace claim. An executor that does not fit on its worker's node waits there, and the autoscaler cannot help, because a new node does not satisfy the affinity. With `gpu_node_count_max` above 1, the worker of a second GPU task can land on a node whose GPU is in use, and its executor then waits for that GPU. Spot capacity is per zone: an attempt to create a spot L4 node in the cluster's zone has failed because the zone had no capacity, and the pool then stays without a node until capacity returns |
| Pod process limit | The kubelet of both node pools limits each pod to `pod_pids_limit` processes, 4096 by default |
| Gateway address | Reserved regional external address `CLUSTER-gateway`, which the load balancer of the Envoy Gateway data plane uses; `install-prerequisites.sh --load-balancer` gives it to the data plane Service |
| DNS records | With `dns_zone`, A records in that Cloud DNS zone for `dns_name`, `id.<dns_name>` and `*.sessions.<dns_name>`, each with the Gateway address |
| DNS-01 identity | With `dns_zone`, the service account `CLUSTER-dns01` with `roles/dns.admin` on that zone only, which the Kubernetes service account `cert-manager/cert-manager` uses through Workload Identity to answer the DNS-01 challenges of the platform's certificate |
| Node identity | Dedicated service account with the role `roles/container.defaultNodeServiceAccount` only |
| Access | Nodes have public addresses; the address of the control plane accepts connections from the nodes and the ranges of `control_plane_allowlist` only, and its DNS-based endpoint accepts requests that IAM authorizes, as [Control Plane Access](#control-plane-access) describes |
| Backup plan | With `backup_enabled`, the Backup for GKE agent in the cluster and a backup plan in the cluster's region, named after the cluster, for the namespaces `heartwood-platform` and `heartwood-sessions` with Secrets and volume data, on `backup_cron_schedule` with `backup_retain_days`; no restore plan, which `gke_deployment.py` creates and deletes for a restore |
| APIs | Compute Engine and Kubernetes Engine, left enabled on removal |

The configuration creates no service account keys.
Variables in `variables.tf` set the project, region, zone, cluster name, machine types, autoscaler bounds, pod process limit, the control plane allowlist, the optional DNS zone and name, the Kubernetes minor version at which the cluster is created, and the backup plan with its schedule and retention and a kept plan to import.
The chart values for this cluster are in `../../chart/heartwood-platform/values-gke.yaml`.

## Cost Check

```bash
python3 reference-platform/tools/gke_project.py cost --project PROJECT
```

The command lists the project's clusters with their node pools and running nodes, its VMs, disks, reserved addresses, forwarding rules, and backup plans with their backups, each with an estimated cost per hour, and the total per hour and per 30 days.
A backup plan is priced by the namespaces of its latest backup, at 9.00 USD per namespace and month, and its backups by their stored size, at 0.045 USD per GiB and month.
For each plan the command prints its state, its schedule, the number of its backups, the time of its last successful backup and its three newest backups by name, and warns when the plan is deactivated, its schedule is paused, or no backup succeeded since the last two scheduled times.
The command fails when it cannot list the backup plans, which `roles/gkebackup.viewer` allows.
The estimates come from a table of `us-central1` list prices in the tool, without discounts, credits, the GKE free tier, network traffic and taxes; a resource that is not in the table is reported as not estimated and left out of the total.
When the project's log is readable, the command also shows the latest cost and budget that the spend limit function received, with its time.
The command changes nothing.
The billing reports in the Google Cloud console remain the reference for the actual cost.

## Checks

Continuous integration checks the configuration offline with `tofu fmt -check`, `tofu validate` and `tofu test`, which contact no cloud provider.
The tests in `tests/` plan the configuration against a mock Google provider and check its network policy enforcement, Workload Identity, node metadata, node service account role, GPU node pool, pod process limit, Gateway address, DNS records, DNS-01 identity, control plane access, the backup plan and the absence of service account keys and restore plans.
The tests of `gke_project.py`, `gke_deployment.py`, the cluster prerequisite scripts, the spend limit function in `spend-limit/` and the deployment function in `deployment/` run against simulated Google Cloud, Backup for GKE, OpenTofu, Kubernetes, Helm, GitHub and Sigstore interfaces.
The restore stage of the cluster tests restores the platform's state into a new kind cluster with a [test tool](../../README.md#restore-stage) in place of Backup for GKE.
[`test_rollout_admission.py`](../../tests/cluster/test_rollout_admission.py) installs the rights and admission policies of [rollouts](#rollout) on the kind cluster and sends the function's Job and Jobs of other shapes as the function's user, and pods of other shapes and connections to pods of the namespace as the cluster administrator.

## Individual Steps

The first steps of the deploy command can also be run one at a time from the repository root:

```bash
tofu -chdir=reference-platform/infrastructure/gke init -backend-config=bucket=PROJECT-heartwood-state
tofu -chdir=reference-platform/infrastructure/gke apply -var project_id=PROJECT
gcloud container clusters get-credentials heartwood-reference --location us-central1-a --project PROJECT --dns-endpoint
bash reference-platform/cluster/install-prerequisites.sh CONTEXT --load-balancer ADDRESS
bash reference-platform/cluster/check-node-requirements.sh CONTEXT 4096 \
  "$(gcloud container node-pools describe system --cluster heartwood-reference --location us-central1-a --project PROJECT --format='value(config.kubeletConfig.podPidsLimit)')"
```

OpenTofu keeps the state in the state bucket, which keeps earlier versions of it.
`tofu output` prints the Gateway address, the pod address range and the other values that the chart installation needs.

Deleting a cluster leaves the Persistent Disks of its dynamically provisioned volumes in the project.
Load balancers that Services of type `LoadBalancer`, Ingress or Gateway resources created also stay, and they keep the network from being deleted.
By hand, uninstall the chart, delete every PersistentVolumeClaim, wait until every PersistentVolume is gone, run `remove-prerequisites.sh`, and then `tofu destroy -var project_id=PROJECT`.
