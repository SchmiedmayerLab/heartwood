<!--

This source file is part of the Heartwood open-source project

SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)

SPDX-License-Identifier: MIT

-->

# GKE Infrastructure

This OpenTofu configuration defines the Google Kubernetes Engine (GKE) cluster for the reference platform.
It holds every cloud-specific setting of that deployment.

Continuous integration checks it offline with `tofu fmt -check`, `tofu validate` and `tofu test`, which contact no cloud provider.
The tests in `tests/` plan the configuration against a mock Google provider and check its network policy enforcement, Workload Identity, node metadata, node service account role, GPU node pool, pod process limit, Gateway address, DNS records, DNS-01 identity and the absence of service account keys.
`../../tools/gke_project.py` prepares a project for this configuration and reports its cost.
Its tests and the tests of the spend limit function in `spend-limit/` run against simulated Google Cloud interfaces.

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
| GPU node pool | `g2-standard-8` spot nodes with one NVIDIA L4 GPU each, autoscaled from zero to one; GKE installs the driver, and on the Ubuntu image with Secure Boot GKE installed it and `nvidia-smi` reported an NVIDIA L4; the pool taints its nodes with `nvidia.com/gpu=present:NoSchedule`; the worker and the executor of a GPU task both run on one node of the pool, because they share the task's ReadWriteOnce workspace claim. An executor that does not fit on its worker's node waits there, and the autoscaler cannot help, because a new node does not satisfy the affinity. With `gpu_node_count_max` above 1, the worker of a second GPU task can land on a node whose GPU is in use, and its executor then waits for that GPU. Spot capacity is per zone: an attempt to create a spot L4 node in the cluster's zone has failed because the zone had no capacity, and the pool then stays without a node until capacity returns |
| Pod process limit | The kubelet of both node pools limits each pod to `pod_pids_limit` processes, 4096 by default |
| Gateway address | Reserved regional external address `CLUSTER-gateway`, which the load balancer of the Envoy Gateway data plane uses; `install-prerequisites.sh --load-balancer` gives it to the data plane Service |
| DNS records | With `dns_zone`, A records in that Cloud DNS zone for `dns_name`, `id.<dns_name>` and `*.sessions.<dns_name>`, each with the Gateway address |
| DNS-01 identity | With `dns_zone`, the service account `CLUSTER-dns01` with `roles/dns.admin` on that zone only, which the Kubernetes service account `cert-manager/cert-manager` uses through Workload Identity to answer the DNS-01 challenges of the platform's certificate |
| Node identity | Dedicated service account with the role `roles/container.defaultNodeServiceAccount` only |
| Access | Nodes have public addresses; the control plane endpoint accepts authenticated requests from any address |
| APIs | Compute Engine and Kubernetes Engine, left enabled on removal |

The configuration creates no service account keys.
Variables in `variables.tf` set the project, region, zone, cluster name, machine types, autoscaler bounds, pod process limit, and the optional DNS zone and name.
The chart values for this cluster are in `../../chart/heartwood-platform/values-gke.yaml`.

## Prerequisites

- OpenTofu 1.13 or later, the Google Cloud CLI (`gcloud`), Python 3.12 or later, and OpenSSL.
- An existing Google Cloud project that is linked to a billing account, with quota for one spot NVIDIA L4 GPU in the chosen region.
- A `gcloud` sign-in of your own account with Owner, or with Editor and Project IAM Admin, on that project, without service account impersonation. No role on the billing account is needed.
- Application default credentials from the same sign-in for OpenTofu: `gcloud auth application-default login`.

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
- sets up the spend limit described below.

The command lists every account, grant and resource it will add before it asks.
It grants only the roles that are missing, enables only the APIs that are disabled, and creates only what does not exist, so a repeated run changes nothing that is in place.
`--yes` skips the question.
The command stops before any change when `gcloud` impersonates a service account, through `CLOUDSDK_AUTH_IMPERSONATE_SERVICE_ACCOUNT` or the `auth/impersonate_service_account` property, because it runs as your own account.
The command ends with a line that states whether the spend limit is active, and exits with a non-zero status when a requested spend limit is not active.

### Grants

| Member | Role | Scope |
|---|---|---|
| `heartwood-operator` | `roles/container.admin`, `roles/compute.admin`, `roles/iam.serviceAccountAdmin`, `roles/iam.serviceAccountUser`, `roles/serviceusage.serviceUsageAdmin`, `roles/logging.viewer`, `roles/storage.objectAdmin` | Project |
| `heartwood-operator` | `roles/resourcemanager.projectIamAdmin`, with a condition that allows granting and revoking only `roles/container.defaultNodeServiceAccount` | Project |
| `heartwood-operator` | `roles/pubsub.publisher`, to publish a test notification, with the spend limit only | Project |
| Signed-in account | `roles/iam.serviceAccountTokenCreator`, without `--encrypt-to` | `heartwood-operator` |
| Signed-in account | `roles/pubsub.admin` and `roles/run.admin` with the spend limit, and `roles/iam.serviceAccountAdmin` for the bindings on service accounts, when it is not Owner | Project |
| `heartwood-spend-limit` | `roles/container.clusterAdmin`, `roles/compute.instanceAdmin.v1`, `roles/run.invoker` | Project |
| `heartwood-spend-limit-build` | `roles/cloudbuild.builds.builder` | Project |
| Pub/Sub service agent of the project | `roles/iam.serviceAccountTokenCreator`, which projects created before April 2021 need for push deliveries | `heartwood-spend-limit` |

With its own roles, the operator can create and change clusters, node pools, VMs, networks, disks and load balancers, create service accounts, enable APIs, read logs, and read and write objects in the project's buckets, which includes the OpenTofu state.
Its own roles let it grant and revoke only the GKE node role on the project, and they do not let it grant other project roles, create or delete buckets, change DNS zones, or change billing.
These limits apply to the operator's own roles only.
Service Account Admin and Service Account User on the project let the operator act as every service account of the project and use that account's roles, so its effective access includes the roles of all service accounts in the project.
In many projects, the Compute Engine default service account holds Editor, and the operator can then use Editor through it.

The command never removes grants.
A project that was prepared with broader operator roles keeps them until they are removed by hand.
A conditional binding of a role next to an unconditional binding of the same role for the same member has no effect, because the unconditional binding already grants the role.

The command reads only direct bindings of the signed-in account.
An account that is Owner through a group, a folder or the organization still receives the three roles of its row, which add no access that Owner lacks.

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
Data on the nodes themselves is lost with the nodes.
After a suspension, autoscaling of the node pools stays disabled until `tofu apply` or a manual change enables it again.

To continue in a month in which the limit was reached, run the setup again with a higher `--budget`.
A notification is accepted for 30 minutes after it was sent and its invocation can then run for up to 9 more minutes, the function's timeout, so wait 40 minutes after raising the budget before you resume.
Then resume in two steps:

1. Run `tofu apply`, which enables autoscaling of the node pools again with their bounds.
2. Resize the instance group of the `system` node pool to one node:

   ```bash
   gcloud container node-pools describe system --cluster CLUSTER --zone ZONE --project PROJECT \
     --format='value(instanceGroupUrls)'
   gcloud compute instance-groups managed resize GROUP --size 1 --zone ZONE --project PROJECT
   ```

   `GROUP` is the last part of the URL that the first command prints.

`--no-budget` sets up no budget, topic or function and leaves an existing spend limit as it is.

## Apply

> [!WARNING]
> The apply creates billable resources: the cluster with its management fee, the system nodes, the disks and, when a GPU task runs, a spot NVIDIA L4 node.
> Check the cost with `gke_project.py cost` after changes and remove the cluster when it is not in use.

From the repository root, with the state bucket that the setup created:

```bash
tofu -chdir=reference-platform/infrastructure/gke init -backend-config=bucket=PROJECT-heartwood-state
tofu -chdir=reference-platform/infrastructure/gke apply -var project_id=PROJECT
```

A second apply of the unchanged configuration reported no changes on a cluster.
OpenTofu keeps the state in the state bucket, which keeps earlier versions of it.

To use the cluster with `kubectl`:

```bash
gcloud container clusters get-credentials heartwood-reference --zone us-central1-a --project PROJECT
```

## Cost Check

```bash
python3 reference-platform/tools/gke_project.py cost --project PROJECT
```

The command lists the project's clusters with their node pools and running nodes, its VMs, disks, reserved addresses and forwarding rules, each with an estimated cost per hour, and the total per hour and per 30 days.
The estimates come from a table of `us-central1` list prices in the tool, without discounts, credits, the GKE free tier, network traffic and taxes; a resource that is not in the table is reported as not estimated and left out of the total.
When the project's log is readable, the command also shows the latest cost and budget that the spend limit function received, with its time.
The command changes nothing.
The billing reports in the Google Cloud console remain the reference for the actual cost.

## Remove

Deleting a cluster leaves the Persistent Disks of its dynamically provisioned volumes in the project.
Load balancers that Services of type `LoadBalancer`, Ingress or Gateway resources created also stay, and they keep the network from being deleted.
Uninstall the chart, delete every PersistentVolumeClaim, wait until every PersistentVolume is gone, then run:

```bash
tofu -chdir=reference-platform/infrastructure/gke destroy -var project_id=PROJECT
```

Removal deletes the cluster, its node pools, the network, the node service account and its IAM bindings.
What the project setup created stays: the operator and spend limit service accounts, the state bucket, the budget and the spend limit function.
The Compute Engine and Kubernetes Engine APIs stay enabled, because other resources in the project can depend on them.
