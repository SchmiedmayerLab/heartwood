<!--

This source file is part of the Heartwood open-source project

SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)

SPDX-License-Identifier: MIT

-->

# Kubernetes Reference Platform

This directory holds code of the Kubernetes reference platform, a deployment for synthetic and open data.
It is kept apart from the Heartwood application packages under `packages/`.
[Reference Platform](../documentation/architecture/reference-platform.md) describes its architecture, trust boundaries and design decisions.

## Layout

| Path | Content |
|---|---|
| `chart/heartwood-platform/` | Helm chart of the platform; `values-kind.yaml` and `values-gke.yaml` hold the cluster-specific values |
| `cluster/` | The kind cluster fixture with its configuration, creation and deletion scripts and chart installation script, and for any cluster the [cluster prerequisites](#cluster-prerequisites), the node requirement check and the network policy controls |
| `images/funnel/` | Build of the Funnel image: `funnel.json` with the pinned source and its recorded patches, the patches and the `Dockerfile` |
| `images/deployment/` | `Dockerfile` of the deployment image, which holds the chart, Helm, kubectl and the deployment tools of one commit and upgrades a release from inside its cluster; its build context is the repository root |
| `images/litellm/` | Docker build context for the platform proxy, based on the pinned non-root LiteLLM release |
| `infrastructure/gke/` | OpenTofu configuration of the GKE cluster, and the spend limit function and the deployment function of its project; see its [README](infrastructure/gke/README.md) |
| `services/` | Python project `heartwood-reference-platform` with its own `pyproject.toml` and `uv.lock`; package `heartwood_platform` in `src/`, service and chart template tests in `tests/`, and the `Dockerfile` of the platform services image |
| `tests/cluster/` | Tests that run against a cluster with the chart installed |
| `tests/gateway/` | Tests that run a Heartwood gateway against the platform services in one process, in the application workspace |
| `tools/` | `check_cloud_boundary.py`, the cloud boundary check, `render_openshell.py` with its values file, `prepare_funnel.py`, which prepares the Funnel build, `publish_images.py`, which publishes the platform images and pins them in chart values, `gke_project.py`, which prepares a Google Cloud project for the GKE configuration and for deployments from GitHub and reports its cost, `gke_deployment.py`, which deploys the platform on GKE, backs it up, restores it into a new cluster, removes it and upgrades a release from inside the cluster, with `gke_backup.py` for the calls of Backup for GKE, `platform_backup.py`, which defines what a restore brings back and how the platform's writers stop, and `platform_deployment.py`, with which a GitHub Actions job asks an environment's deployment function for a rollout |

## Separation Rules

- `services/` is its own uv project outside the application workspace.
  No application package can depend on it, and its dependencies stay out of the application lock.
- The platform services may depend on `heartwood-schemas`, by path, and on no other application package.
- Nothing in `packages/` may import `heartwood_platform`.
  Only the tests in `tests/gateway/` import both, from the source tree.
- Application packages contain no cloud-specific code.

## Cloud Boundary Check

`tools/check_cloud_boundary.py` enforces the separation rules.
It fails when:

- an application package depends on a cloud infrastructure SDK, such as `google-cloud-*`, `google-auth`, `boto3` or `azure-*`, or on `heartwood-reference-platform`;
- a source file under `packages/*/src` imports such an SDK or `heartwood_platform`, including literal `importlib.import_module` and `__import__` calls;
- a source file under `packages/*/src` names a cloud infrastructure host such as `*.googleapis.com`, `*.amazonaws.com` or `*.azure.com`, a cloud metadata host or address, a GKE annotation or label, or a cloud storage class;
- the platform services depend on or import an application package other than `heartwood-schemas`.

Research platform adapters and model provider names in model routing are outside its scope.
Exceptions are listed in `ALLOWLIST` in the script, each with its reason.
An exception that no longer matches a finding also fails the check.

## Chart

The chart `chart/heartwood-platform` installs the platform into the namespace `heartwood-platform` and creates the namespace `heartwood-sessions`, and with the Funnel executor one namespace `hw-jobs-<project>` for each project.
The platform is for synthetic and open data only, as [Permitted Data](#permitted-data) states.

| Component | Content |
|---|---|
| PostgreSQL | One StatefulSet with a role and a database for Keycloak and for LiteLLM |
| Keycloak | One Deployment that serves HTTPS on port 8443 and imports the realm `heartwood` at its first start |
| Control service | One StatefulSet that serves HTTPS on port 8443, with the project registry, the platform operations, the provisioning of session namespaces and the session gateways |
| Platform console | One Deployment that serves HTTPS on port 8443 on the host `console.host`, see [Platform Console](#platform-console) |
| Session Gateway | With `control.gateways.gateway.create`, the Gateway (Kubernetes Gateway API) of the session hosts and the console host, see [Hosted Gateways](#hosted-gateways) |
| LiteLLM | The proxy of the model route, one Deployment that serves HTTPS on port 4000, with one virtual key for each session's workers |
| Synthetic model | With `inference.syntheticModel.enabled`, a deterministic model behind LiteLLM for tests |
| Local model | With `inference.localModel.enabled`, `llama-server` from `images.modelRuntime` behind LiteLLM |
| Data service | One StatefulSet that serves HTTPS on port 8443, with the project data catalog, the DRS read endpoints and the MCP catalog tools |
| Job service | With `projects`, one StatefulSet that serves HTTPS on port 8443, with the MCP tools of batch tasks, see [Job Service](#job-service) |
| Job executors | With `jobs.executor` set to `funnel`, one Funnel server from `images.funnel` for each project in `hw-jobs-<project>`, see [Job Executors](#job-executors) |
| versitygw | S3-compatible object store that serves HTTPS on port 7070, with one bucket `hw-project-<id>` for each entry in `projects` |
| Platform certificate authority | Secret `platform-ca` with the key, ConfigMap `platform-ca` with the certificate, which the control service copies into each session namespace and each gateway Secret, and the Secrets `keycloak-tls`, `heartwood-control-tls`, `heartwood-data-tls`, `versitygw-tls`, `litellm-tls`, `heartwood-jobs-tls`, `synthetic-model-tls`, `llama-server-tls` and `heartwood-console-tls` with the serving certificates of those services, with `control.gateways.gateway.create` and without `control.gateways.gateway.certificateSecret` the Secret `heartwood-sessions-tls` with the certificate of the session hosts, the console host and the host of a public `keycloak.url`, and the Secret `funnel-server-tls` of each project's Funnel server |
| Session roles | Six fixed ClusterRoles for session namespaces, the ServiceAccount and rights of the control service, and the ServiceAccount `heartwood-operator`, which identifies platform operators at the control service and has no Kubernetes rights |
| Admission policies | `heartwood-control-scope`, `heartwood-staging-shape`, `heartwood-staging-names`, `heartwood-session-services`, `heartwood-control-gateways`, `heartwood-session-routes`, `heartwood-project-data-copy` and `heartwood-funnel-worker-jobs` |
| OpenShell objects | `files/openshell-session.json`, the objects of one session namespace |

Every image in `values.yaml` is pinned by digest or has no default, and `values.schema.json` rejects an image reference without a digest.
`images.litellm` requires the digest of the proxy built from `images/litellm/`.
`images.platformServices` has no default and is set at installation to the image built from `services/Dockerfile`.
`images.openshellGateway` and `images.hostedGateway` have no default either.
`images.hostedGateway` is the `hosted-gateway-image` stage of `images/Dockerfile`, and `control.worker.image` names the worker image by digest.
`values-kind.yaml` sets `images.openshellGateway` to the published OpenShell 0.1.9 gateway, `sessions.stagingImages` and `control.worker.image` to a pinned agnhost test image, and `control.modelRoute.binaries` to that image's program `/agnhost`.
These four values let Helm render a test deployment without the built worker images. Supply the services, hosted gateway, and LiteLLM proxy images at installation.
The [Kubernetes Qualification workflow](../.github/workflows/kubernetes-qualification.yml) installs the chart with the gateway that `images/worker/candidate/gateway.json` builds with its recorded patches, the built hosted gateway image, the worker image of the qualification in `control.worker.image`, and that worker image and the replacement worker image by digest in `sessions.stagingImages`.
`images.openshellRepository` names a repository, such as a mirror, from which session pods pull the OpenShell supervisor and sandbox runtime images under their upstream names and digests; empty pulls them from `ghcr.io/nvidia/openshell`.
Helm generates every credential at the first installation and keeps the existing value on an upgrade.
The chart renders no credential from a fixed value.
PostgreSQL keeps the credentials of the first installation and the Keycloak realm on its volume, so a new installation after `helm uninstall` needs the volume claims of the old one deleted first.
It creates the roles and databases of Keycloak and LiteLLM only when its volume is new.

### Keycloak

Keycloak serves only HTTPS, with a certificate that the platform CA signs for the names of its Service (`keycloak`, `keycloak.heartwood-platform`, and the `.svc` and `.svc.cluster.local` forms), valid for 825 days.
Helm creates the certificate together with the CA and keeps both on an upgrade.
The issuer of every token is `https://keycloak.heartwood-platform.svc.cluster.local:8443/realms/heartwood`, or the `keycloak.url` value.
The control service and the bootstrap Job verify Keycloak against the platform CA alone.
A gateway does the same with `ca_file` in its `[identity]` table.
The control service writes the CA certificate as `platform-ca.crt` into the gateway's Secret `hw-gw-<session>`, and `ca_file` names a regular copy of it, such as one that an init container makes, because a file in a Secret or ConfigMap volume is a symbolic link that the operator file checks refuse.
The certificates are not renewed automatically.
Deleting the Secret `keycloak-tls`, `heartwood-control-tls`, `heartwood-data-tls` or `versitygw-tls` and running `helm upgrade` issues a new serving certificate, and deleting the Secret `platform-ca` replaces the CA and every serving certificate together.
Keycloak reads its certificate files again every minute, so it serves a new certificate within a few minutes, after the kubelet updates the Secret volume.
After a new CA, the control and data services and running gateways need a restart once Keycloak and the control service serve the new certificates.
versitygw reads its certificate at start, so it needs a restart after its certificate is replaced.
The copies of the CA certificate in session namespaces and gateway Secrets are rewritten at the next launch of each session.
A `keycloak.url` with another host name needs a listener certificate for that name, which [Access From Outside the Cluster](#access-from-outside-the-cluster) describes.
With a `keycloak.url`, the control service writes `provider_url` with Keycloak's in-cluster address `https://keycloak.heartwood-platform.svc.cluster.local:8443/realms/heartwood` into each gateway's `[identity]` table, so a gateway reads discovery, tokens and keys there with the platform CA and sends the browser to the public issuer.
The other platform services call Keycloak at its in-cluster address in any case and compare only the issuer.

Keycloak's pages and emails use the Heartwood login and email themes, which give them the platform console's look in the system's light or dark appearance.
The themes are the files under `files/keycloak-theme`, which the ConfigMap `keycloak-theme` mounts at `/opt/keycloak/themes/heartwood` in the upstream Keycloak image, and the realm import sets them as the realm's `loginTheme` and `emailTheme`.
The login theme replaces Keycloak's page frame and the pages of its sign-in, device sign-in, consent, sign-out, error and information steps, and keeps Keycloak's other pages and messages, so error texts and other languages stay Keycloak's.
Its stylesheet and script are built from the web interface package with `npm run keycloak-theme`, which names each file by a hash of its content, because Keycloak lets browsers cache theme files for 30 days under a path that changes only with its own version.
The same command writes the class lists of the theme's buttons, fields and labels from the markup of Grove's Button, Input and Label.
It fails when a template or `theme.properties` names a class that the stylesheet does not define, a console class that `console.css` does not define or the console page does not use, or a property that `theme.properties` lacks.
The Web UI workflow runs it with `--check`, which also fails when the committed theme files differ from a build.
A changed theme restarts Keycloak, which caches the theme's templates.
Keycloak imports the realm only at its first start, so a realm that exists keeps Keycloak's own themes until an administrator sets `loginTheme` and `emailTheme` to `heartwood` through the admin API.

### Keycloak Realm

The realm import creates the client scopes `svc-control`, `svc-data` and `svc-jobs`, each with one audience, and one scope `project-<id>` with the audience `hw-proj-<id>` for each project, an optional scope of `heartwood-cli`.
It creates the client `heartwood-control` with the role `manage-clients` and the optional scope `kc-admin-api`, the audience clients `heartwood-data` and `heartwood-jobs`, and the public client `heartwood-cli`.
The realm attribute `allowedProtocolMapperTypesForClientAdministrators` lets an administrator without `manage-realm` write audience mappers, which the control service needs to create the scope of a project added later; Keycloak refuses such an administrator any other protocol mapper type.
An installation whose realm Keycloak imported without this attribute needs it set in Keycloak, with a temporary administrator as described below, before the control service can create a project scope.
`heartwood-cli` has full scope turned off, so its tokens name only the audiences of the requested scopes, such as `hw-proj-<id>`; the default roles of an account created in Keycloak add no `account` audience to them, and a gateway refuses a token with any other audience.
Keycloak imports the realm at its first start only, so an existing installation keeps full scope on `heartwood-cli` until it is turned off in Keycloak.
The realm import also creates the confidential client `heartwood-console` of the [platform console](#platform-console), with the authorization code flow and required PKCE (S256), the redirect URI `https://<console.host>/oauth/callback`, the post-logout redirect URI `https://<console.host>/`, standard token exchange and the optional scope `svc-control`; Helm generates its secret in the Secret `heartwood-console-keycloak`.
The client scope `svc-console` adds the audience `heartwood-console`, is an optional scope of `heartwood-cli` and shows the text "Act as you in the Heartwood console" on the consent page of a device sign-in.
Without an [institutional identity provider](#institutional-sign-in), the realm import creates one account for each entry in `researchers`, with the entry's `subject` as the identifier of the account and the subject of its tokens.
The accounts are synthetic, and `projects[].members` names them by subject.
Helm generates the password of each account at the first installation and stores it in the Secret `keycloak-researchers` under the user name.
`files/keycloak-client-scopes.json` holds the built-in client scopes of the pinned Keycloak release, because a realm file that lists client scopes replaces the built-in ones.
The Job `keycloak-bootstrap` disables the temporary administrator that Keycloak creates at its first start.
Keycloak skips the import when the realm exists, so a later change to the realm, other than the console client's addresses and the project scopes, needs a temporary administrator from `kc.sh bootstrap-admin`.
An account added to `researchers` after the first installation gets a password in the Secret and no account in Keycloak until it is created that way.

Because Keycloak keeps the realm it imported, the control service makes three changes to it with its role `manage-clients` at each start, before it reports itself ready:

- It makes the redirect URI and the post-logout redirect URI of the current `console.host` the only addresses of `heartwood-console`, which removes any other address of that client, so an upgrade that changes `console.host` also changes them in Keycloak.
- It creates the scope `project-<id>` as the realm file defines it for every project of its registry, unless the scope exists, and makes it an optional scope of `heartwood-cli`, unless it is one already. It does the same after `project.create` and at each launch of a session in the project. A scope that an administrator removed from `heartwood-cli` is therefore attached again at the next start or launch.
- It removes from the client `hw-proj-<id>` of every project of its registry each redirect URI that is not the callback of one of the project's sessions in the registry on the current `control.gateways.sessionDomain`, so after a change of the session domain no callback of the earlier domain stays valid.
  It adds no callback: a stopped session gets its callback again at its next launch, and a session whose gateway kept running across a change of the session domain signs researchers in again after a stop and its next launch.

The registry holds the projects of `projects` in the values mode of `control.registryMode`, as in [Control Service](#control-service), and the projects of the first installation and of `project.create` in the default managed mode, where a `projects` entry added later has no effect.
After any failure, such as while an upgrade restarts Keycloak, the control service tries again after 5 seconds, waiting twice as long after each further failure, up to 30 seconds.
Until these changes succeed, `/healthz` answers HTTP 503, so a rollout or `helm upgrade --wait` does not finish while a sign-in at a new console host would fail with `Invalid parameter: redirect_uri` or while a callback of an earlier session domain is still valid.

A new realm has brute-force detection turned on with a temporary lockout.
From the fifth failed sign-in of an account, Keycloak refuses that account's sign-ins for one minute after each failure, one minute longer for every five failures, up to fifteen minutes; two failures within one second also lock it for a minute.
A successful sign-in or twelve hours without a failure reset the count.
The lockout is never permanent, so failed sign-ins by someone else delay an account's sign-in by at most fifteen minutes at a time and cannot disable it.
An administrator unlocks an account early in the administration console or with `kcadm.sh`.
No client of a new realm accepts the password grant (direct access grants): the realm file lists Keycloak's built-in client `admin-cli` without it, and Keycloak creates the other built-in clients, `account`, `account-console`, `broker`, `realm-management` and `security-admin-console`, without it.
The platform signs people in only with the authorization code flow and the device authorization grant, and its services use client credentials and token exchange.
A realm that exists keeps its settings, so an existing installation keeps brute-force detection off and the password grant of `admin-cli` until an administrator changes them in Keycloak.

### Institutional Sign-In

With `keycloak.identityProvider.alias`, Keycloak delegates every sign-in to one OpenID Connect provider, such as an institution's sign-in service, and remains the issuer of the platform's tokens ([identity brokering](../documentation/reference/glossary.md)).
The console, the session gateways and the platform services verify tokens as without a provider.
The realm then has no local researcher accounts and no password form: the sign-in page sends the browser to the provider, and the chart refuses a non-empty `researchers` and a `keycloak.verifyEmail` of `true`.
Without an alias, the realm keeps the local accounts of `researchers`, as [Keycloak Realm](#keycloak-realm) describes.

| Value | Content |
|---|---|
| `alias` | The provider's name in the realm and in its redirect URI, lowercase letters, digits and hyphens |
| `displayName` | The provider's name on Keycloak's pages, such as an error page |
| `issuer`, `authorizationUrl`, `tokenUrl`, `userInfoUrl`, `jwksUrl` | The provider's issuer and endpoints from its discovery document |
| `clientId` | The client that the provider registered for the platform |
| `clientSecretName` | The Secret in `heartwood-platform` with the client secret under the key `client-secret`, which the operator creates |
| `scopes` | The scopes Keycloak requests, including `openid` and the scopes that release the email address, the names and the group claim |
| `emailDomains` | The domains of the email addresses that the platform takes from the provider; empty takes any address |
| `inCluster` | Whether the provider runs in the cluster with a certificate of the platform CA, `false` by default |
| `administrators.claim`, `administrators.values` | A claim that the provider assigns and a person cannot change, `sub` by default, and the values that name people who hold the administrator role from their first sign-in |
| `administratorGroups.claim`, `administratorGroups.values` | The claim that lists a person's groups, `groups` by default, and the groups whose members hold the administrator role |
| `keycloak.sessionMaxSeconds` | The longest a Keycloak sign-in lasts, 36000 by default, the realm's SSO session maximum |

A dot in a claim name names a nested claim.
The group claim is a JSON array of group names or a string with a single group; a string that lists several groups, separated by spaces, matches none of them.
The chart refuses a provider without any administrator: `administrators.values`, `administratorGroups.values` and `control.administrators` cannot all be empty.
The schema refuses `$`, `{` and `}` in these values, and the chart refuses `${` in any of them, because Keycloak replaces such placeholders with its environment when it imports the realm.
It refuses provider settings without an `alias` too, including `administrators.values`, `administratorGroups.values`, `emailDomains` and `inCluster`, which would otherwise leave the local accounts in place without an error.
A deployment's values look like this, with a public `keycloak.url` as [Access From Outside the Cluster](#access-from-outside-the-cluster) describes:

```yaml
researchers: []
keycloak:
  url: https://id.dev.example.org
  identityProvider:
    alias: example
    displayName: Example University
    issuer: https://login.example.org
    authorizationUrl: https://login.example.org/oidc/authorize
    tokenUrl: https://login.example.org/oidc/token
    userInfoUrl: https://login.example.org/oidc/userinfo
    jwksUrl: https://login.example.org/oidc/keys
    clientId: heartwood-dev
    clientSecretName: example-sign-in
    scopes: [openid, profile, email, entitlements]
    emailDomains: [example.org]
    administrators:
      claim: preferred_username
      values: [first-admin]
    administratorGroups:
      claim: groups
      values: ["example:heartwood-admins"]
```

#### Provider Registration

The platform is registered at the provider as a [relying party](../documentation/reference/glossary.md) with these settings:

- The redirect URI `https://<host of keycloak.url>/realms/heartwood/broker/<alias>/endpoint`.
- The authorization code flow with PKCE (S256), and client authentication with `client_secret_basic`.
- The scopes of `scopes`, so that the provider releases `email`, the names (`given_name` and `family_name`), and the group claim for the groups of `administratorGroups`.
- The claims in the identity token or at the userinfo endpoint; Keycloak reads both.
- `auth_time` in every identity token, without which Keycloak refuses the sign-in.
- No refresh token grant and no logout settings, which Keycloak does not use.

The provider's `sub` identifies a person's account in the realm, so a subject that changes, such as a pairwise subject after a change of the redirect URI's host, gives the person a new account.

The client secret stays out of the chart values: the operator creates the Secret before the installation, with a command that reads the secret without showing it and writes it without a trailing newline.

```bash
printf 'Client secret: '; stty -echo; IFS= read -r secret; stty echo; printf '\n'
printf '%s' "${secret}" | kubectl --namespace heartwood-platform create secret generic example-sign-in \
  --from-file=client-secret=/dev/stdin
unset secret
```

On GKE, `gke_deployment.py deploy --provider-client-secret SECRET` creates it from Secret Manager in the run that creates the cluster, as [Identity Provider Client Secret](infrastructure/gke/README.md#identity-provider-client-secret) describes.

Keycloak reads the secret from its file vault (`KC_VAULT=file`) at each use, so the secret is in no chart value, Helm release, ConfigMap, realm file or Keycloak database row.
The Keycloak pod mounts the Secret and does not start without it.
A replaced value takes effect once the kubelet updates the volume, within about a minute, without a restart.
A provider uses a publicly trusted certificate.
With `inCluster: true`, for a provider in the cluster such as the synthetic one of the [cluster tests](#identity-provider-stage), Keycloak also trusts the platform CA and may call its own Service.

#### Sign-In Through the Provider

The realm's browser flow `heartwood browser` keeps a live Keycloak session and otherwise sends the browser to the provider.
It has no other step, so a sign-in whose redirect fails ends with Keycloak's error page.
The console, the session gateways and the command line's device sign-in all use this flow.
Keycloak calls the provider's token, userinfo and key endpoints from its pod, so the cluster's egress needs to reach the provider.

A person's first sign-in creates an account from the provider's claims, with the user name from `preferred_username`, or else the email address or the subject, and shows no form, also when the provider releases no email address or name.
When another account has the same user name or email address, the sign-in ends on a Keycloak page that says that an account with that email address already exists and that an administrator can resolve the conflict; the operator then finds the account that the provider gave the same address.
At each sign-in, Keycloak takes the names and the email address from the provider again; when the provider's address of a person changes to one that another account holds, that person's sign-in ends with an error until the other account changes.
Every required action of the realm is disabled, so no account sets a password, a second factor, a profile value or an email address in Keycloak, also not through `kc_action` in an authorization request.
Password attempts happen at the provider, which throttles them; Keycloak's brute-force detection covers the password form of a local account that [Restoring Access](#restoring-access) creates.

The public route serves three paths of Keycloak's broker, each for `GET` alone, which a sign-in needs together: `/realms/heartwood/broker/<alias>/login`, to which the browser flow redirects before Keycloak sends the browser on to the provider; `/realms/heartwood/broker/<alias>/endpoint`, the redirect URI at which the provider returns its answer in the query; and `/realms/heartwood/broker/after-first-broker-login`, at which a first sign-in ends after it created the account.
The redirect URI alone does not complete a sign-in.

#### Email Addresses

The provider's `email` claim, as the provider released it at the sign-in, reaches the control service in the claim `provider_email` of its tokens, and an [invitation](#invitations) takes this address as verified.
Keycloak's own `email` and `email_verified` claims count for nothing, and the provider's `email_verified` is not consulted, so the invitations rely on the provider releasing only addresses that the institution assigns or verifies.
`emailDomains` bounds that trust: an address outside the named domains, compared without regard to case, counts as no address.
A person for whom the provider releases no address, or one outside the domains, signs in but cannot redeem an invitation.
The address is a note of the Keycloak session, set when the session reaches the provider, so an address that the provider stops releasing, or that moves outside `emailDomains`, stays in the tokens of that session until it ends, at most `keycloak.sessionMaxSeconds` after the sign-in.

#### Fresh Sign-In

Keycloak takes a person's sign-in time from the `auth_time` of the provider's identity token, so the control service's [recent sign-in bound](#platform-operations) counts the last password entry at the provider.
The provider's settings filter on that claim: Keycloak refuses every answer whose identity token carries no `auth_time`, for the console, the command line's device sign-in and the session gateways alike, whatever the authorization request carried.
A fresh console sign-in sends `prompt=login` and a `max_age` of `control.recentSignInSeconds`, which Keycloak forwards to the provider, and Keycloak refuses the provider's answer when its `auth_time` is older.
An administrator change or a decision therefore needs a password entry at the provider within the bound: a provider that ignores `prompt=login` and `max_age` ends the fresh sign-in with an error once its last authentication is older than the bound, and a browser that removes them from the request gets the old `auth_time`, which the control service refuses.
The bound follows the provider's clock; the control service also refuses an `auth_time` more than a minute ahead of its own clock.

#### Sign-Out

A sign-out at the console ends the Keycloak session, and with it the console's and the gateways' sign-ins.
The provider's own session stays, because the realm names no end-session endpoint of the provider, so a sign-in in the same browser can pass the provider without a password while that session lasts.

#### Administrators by Provider Claims

The realm role `heartwood-administrator` grants the control service's administrator role.
Keycloak sets it at each sign-in through the provider from the provider's claims: one mapper for each entry of `administrators.values`, which applies when `administrators.claim` equals the value, and one for each entry of `administratorGroups.values`, which applies when `administratorGroups.claim` names the group.
The person holds the realm role when any mapper applies and loses it when none does, so a person named in `administrators` holds it from the first sign-in, and a former group member loses it at the first sign-in through the provider after the membership ended.
The mappers remove the role only when they run, so removing every administrator mapper removes nobody's role.
The console's client carries the role through an explicit scope mapping and carries no other realm role.

A sign-in within a live Keycloak session does not reach the provider and runs no mapper, so a person keeps the role until the Keycloak session ends, at most `keycloak.sessionMaxSeconds` after the sign-in at the provider.
To remove it sooner, an administrator deletes the person's role mapping and ends the person's sessions through the admin API, as in [Restoring Access](#restoring-access): `DELETE /admin/realms/heartwood/users/<id>/role-mappings/realm` with the role and `POST /admin/realms/heartwood/users/<id>/logout`.
Access tokens issued before then keep the role until they expire, within five minutes, and the person's next sign-in grants it again while a mapper still applies, so the membership at the provider or the mapper is changed as well.

The control service records the role from each console token in its registry, with the token's issue time.
A token issued before the recorded one changes nothing, so a replayed older token restores no role, and a record counts for `keycloak.sessionMaxSeconds` after its token, the longest the Keycloak sign-in behind it can last.
The service logs each gain and loss of the role that a token reports, with the person's researcher identifier, and logs nothing when a record expires; the journal records the decisions that the role allowed.
A console request whose token repeats the record reads it without the database's write lock.
`control.administrators` still names Keycloak subjects that hold the administrator role in any case.
A change to `administrators` or `administratorGroups` after the first installation needs a change of the provider's mappers through the admin API, as [Existing Installations](#existing-installations) describes.

#### A Person Without a Project

Any account of the provider may sign in.
A person who is no member of a project and holds no administrator role sees no project, no session and no request, cannot launch a session, request a project or make any change, and can redeem an invitation bound to the address that the provider released.

#### Existing Installations

Keycloak imports the realm only when it does not exist and keeps it afterwards, so it applies no later change of these values.
On an installation whose realm exists, adding the provider values would leave Keycloak's sign-in unchanged while the control service takes invitation addresses only from `provider_email`, which no token then carries, so no invitation could be redeemed.
Removing the values from a brokered installation would leave the provider's sign-in in Keycloak while the control service again trusts Keycloak's `email` and `email_verified`.
A changed `keycloak.sessionMaxSeconds` would move the control service's bound but not the realm's.
The chart therefore compares the provider's settings, the flows, the required actions and the session maximum of the realm file with those of the installed ConfigMap `keycloak-realm`, and refuses an upgrade that changes them.

A change of the provider's settings, its mappers or `keycloak.sessionMaxSeconds` is applied through the admin API, as in [Restoring Access](#restoring-access); the operator then deletes the ConfigMap `keycloak-realm` and upgrades with the new values, which the chart then does not compare.
Adding or removing the identity provider needs a new installation: uninstall, delete the release's volume claims, which hold the data of Keycloak, LiteLLM and the control service, and install again.
The control service's registry names members and `control.administrators` by subjects of the old realm, and the project clients that it created in Keycloak are gone with the old database, so the new installation starts without them.
The control service cannot tell which realm Keycloak imported, so the chart's check is the only one.
It compares nothing when the ConfigMap is missing, such as after `helm uninstall` with kept volume claims, and tools that render the chart without a cluster connection, such as `helm template`, never run it.
A first installation that failed leaves the ConfigMap behind, also when Keycloak never imported the realm; to continue with other provider values, delete the ConfigMap `keycloak-realm`, and the PostgreSQL volume claim when Keycloak did start, and install again.
The refusal names the realm file's settings that differ, and a chart of another version than the installed realm file's can differ without a change of the values.

#### Restoring Access

When the provider's settings are wrong, such as a changed endpoint, or the provider is unavailable, nobody can sign in, and Keycloak's log names the broker's error.
An expired client secret is replaced in the operator's Secret, as above.
For any other change, the operator creates a temporary administrator client in the realm `master` with a generated secret and calls Keycloak's admin API through a port forward, because the public route serves neither `/admin` nor the realm `master`.
The secret lives only in this shell; a new shell repeats the first block with another client ID, and the cleanup deletes every temporary client:

```bash
secret="$(openssl rand -hex 32)"
printf '%s\n' "${secret}" | kubectl --namespace heartwood-platform exec --stdin deployment/keycloak -- sh -c \
  'read -r SECRET && export SECRET JAVA_OPTS_KC_HEAP=-Xmx256m KC_HTTP_MANAGEMENT_PORT=9001 &&
  /opt/keycloak/bin/kc.sh bootstrap-admin service --client-id recovery-admin --client-secret:env SECRET --no-prompt'
kubectl --namespace heartwood-platform get configmap platform-ca --output 'jsonpath={.data.ca\.crt}' > platform-ca.crt
kubectl --namespace heartwood-platform port-forward deployment/keycloak 8443:8443 &
sleep 3
# The client's tokens last 60 seconds, so each request takes a new one.
admin() {
  local token
  token="$(curl --silent --cacert platform-ca.crt --resolve keycloak:8443:127.0.0.1 \
    --config <(printf 'user = "recovery-admin:%s"\n' "${secret}") --data grant_type=client_credentials \
    https://keycloak:8443/realms/master/protocol/openid-connect/token | jq --raw-output .access_token)"
  curl --silent --show-error --fail-with-body --cacert platform-ca.crt --resolve keycloak:8443:127.0.0.1 \
    --config <(printf 'header = "Authorization: Bearer %s"\n' "${token}") "$@"
}
realm=https://keycloak:8443/admin/realms/heartwood
admin "${realm}/identity-provider/instances/example"
```

With `admin`, these requests restore sign-in:

| Request | Effect |
|---|---|
| `GET` and `PUT ${realm}/identity-provider/instances/<alias>` | Read and correct the provider's settings |
| `GET` and `PUT ${realm}/identity-provider/instances/<alias>/mappers/<id>` | Read and correct an administrator mapper |
| `PUT ${realm}` with `{"browserFlow": "browser"}` | Bind Keycloak's built-in browser flow, which shows the password form to every account that has a password |
| `PUT ${realm}` with `{"browserFlow": "heartwood browser"}` | Bind the provider's flow again |

While the provider is unavailable, a local account lets an operator sign in with the built-in flow.
The realm's accounts have no passwords, so the local account is the only one that the password form admits:

```bash
admin --request POST --header 'Content-Type: application/json' \
  --data '{"username": "recovery", "enabled": true, "firstName": "Recovery", "lastName": "Account"}' "${realm}/users"
account="$(admin "${realm}/users?username=recovery&exact=true" | jq --raw-output '.[0].id')"
printf 'Password: '; stty -echo; IFS= read -r password; stty echo; printf '\n'
admin --request PUT --header 'Content-Type: application/json' \
  --data @<(jq --null-input --arg value "${password}" '{type: "password", value: $value, temporary: false}') \
  "${realm}/users/${account}/reset-password"
unset password
```

The account holds the administrator role once its identifier, `${account}`, is in `control.administrators` and the control service restarts.
Afterwards the operator binds the provider's flow again, deletes the local account and the temporary client, removes its identifier from `control.administrators`, and cleans up:

```bash
admin --request PUT --header 'Content-Type: application/json' --data '{"browserFlow": "heartwood browser"}' "${realm}"
admin --request DELETE "${realm}/users/${account}"
client="$(admin 'https://keycloak:8443/admin/realms/master/clients?clientId=recovery-admin' | jq --raw-output '.[0].id')"
admin --request DELETE "https://keycloak:8443/admin/realms/master/clients/${client}"
unset secret account client realm
unset -f admin
kill %1
rm platform-ca.crt
```

### Control Service

The control service keeps the project registry in a SQLite database on its volume: projects with their billing binding and policy, their members with the role `researcher` or `owner`, the administrators, and one session for each researcher and project.
A member is an OpenID Connect subject in the form the provider issues it: 1 to 255 characters without control or format characters and without leading or trailing whitespace.
`projects[].members` names a project's researchers and `projects[].owners` its owners; a subject in both is an owner.
`control.administrators` names the subjects that hold the administrator role, and the service replaces the administrators with it at each start.
With an [institutional identity provider](#administrators-by-provider-claims), the realm role `heartwood-administrator` also grants the role, at each sign-in.

`control.registryMode` selects the source of projects, members, owners and budgets:

| Mode | At start | Platform operations |
|---|---|---|
| `managed` (default) | The chart value `projects` seeds the registry and the budgets at the first start; later starts keep the registry's state | Every kind, and invitations |
| `values` | The chart value `projects` replaces the projects, members, owners and budgets at each start | Session launch, stop and deletion; project, member, invitation, role and allocation changes are refused |

In the managed mode a later change to `projects` has no effect; members join by [invitation](#invitations), and an approved `project.request` makes its requester the owner of the new project.
Set `control.registryMode: values` to turn off project administration and requests while keeping session launch, stop and deletion available.

When upgrading a 0.6.0 control database, move the existing database aside and start the service to reseed the registry from the chart values.
The current member records require a role and the registry revision at which the membership began.

A project that `project.create` adds has no bucket, datasets or job policy, because the chart creates those from `projects`; the control service creates its client scope `project-<id>`, as [Keycloak Realm](#keycloak-realm) describes.
The control service reserves identifiers from the current chart, including entries added after the managed registry's initial seed.
Its first session needs an inference allocation with enough available budget for the session reservation.
At each start the service revokes the session of every subject who is no longer a member of its project, as a member removal does.

#### Platform Operations

`POST /v1/operations` takes `{"operation": ..., "proposal_sha256": ...}`. The operation names its `kind` and `project`.
The caller sends a Keycloak access token that the console client `heartwood-console` obtained by token exchange for `heartwood-control`; the token names the person, and the operation names the project.
The service decides each operation from the registry and the kind of token alone:

| Kind | Fields | Allowed for |
|---|---|---|
| `project.create` | `billing_attribution_ref`, `policy_ref` | Administrators |
| `allocation.set` | `category` (`inference` or `compute`), `amount` | Administrators |
| `member.invite` | `role` (`researcher` by default or `owner`), `email` | Administrators and the project's owners, see [Invitations](#invitations) |
| `invitation.replace` | `invitation` | The issuer with current owner or administrator access |
| `invitation.revoke` | `invitation` | Administrators and the project's owners |
| `member.remove` | `researcher` | Administrators and the project's owners |
| `role.set` | `researcher`, `role` (`researcher` or `owner`) | Administrators and the project's owners |
| `session.launch`, `session.stop`, `session.delete` | `researcher`, optional | Administrators for any member's session; members for their own session |

`researcher` names a researcher by researcher identifier; a session operation without it names the caller's own session.
A token of a project client makes no direct change, and the values mode refuses project, member, invitation, role and allocation changes.
A decision on a request, and an operation that only the administrator role allows, such as `allocation.set` or a member change in a project the administrator does not own, needs a recent sign-in: the token's `auth_time` must be at most `control.recentSignInSeconds` old, 900 by default.
Otherwise the service answers HTTP 403 with the `code` `sign-in-not-recent` and the bound in `recent_sign_in_seconds`, and journals the refusal; each refused request writes one entry, and a decision's entry names its request.
The console asks once more after a refresh when the new token carries a later sign-in time, so one browser attempt can write two entries.
A decision is first checked for who may decide.
A refused operation answers HTTP 403 with the reason, an operation on a researcher, project or session that does not exist HTTP 404, a `project.create` of an existing project HTTP 409, and an invalid operation HTTP 422.
An operation that is carried out answers the confirmed `proposal_sha256` and the `sequence` and `outcome` of its newest journal entry; `session.launch` adds the `session` and its `origin`, and `member.remove` adds `revoked`.
When the revocation fails, `revoked` is `false` and the outcome `failed`; the next start completes it, and so does a repeated `member.remove` of the former member by an owner or an administrator.
A start fails while the gateway or the namespace of a session marked for revocation cannot be removed.
Once both are gone, a start goes on when the session cannot be settled or cleaned up, as while the proxy or Keycloak is still starting, and the session stays marked with its reservation.
`POST /v1/operations/proposals` returns the typed `operation`, its `effects`, a `proposal_sha256` and a `valid_until` time. Session offers in the project and administration documents also carry the digest.
It applies the same authorization, recent sign-in and registry checks as the operation, and retains the review for confirmation. Control checks the caller, interface, operation, effects and reviewed state before consuming the digest in the transaction that records the decision. An expired, changed or already used review requires a new proposal.

`session.stop` deletes the gateway's route, Service and pod, as [Hosted Gateways](#hosted-gateways) describes, and removes the session's gateway Secret and its redirect URI; the volume claim, the namespace, the keys and the reservation stay, and the next launch writes the Secret and the redirect URI again.
`session.delete` also removes the volume claim.
`member.remove` deletes the membership and marks the member's session in the project for revocation in one transaction, then revokes the session: it removes the namespace with the OpenShell gateway and the sandboxes, which deletes the member's session workspace in that project, settles and deletes the LiteLLM keys, deletes the gateway Secret and ServiceAccount, removes the redirect URI and deletes the session record.
The removal, and the revocation at start, delete the gateway's pod, route, Service and volume claim `hw-home-<session>` with it.
Removal holds the session lock from confirmation through cleanup, so it revokes a launch already admitted under the old membership.
A session awaiting revocation cannot supply a launch context or act on platform requests, including after the member rejoins.
A member who rejoins can start a new session once the old session has been revoked.
Keycloak still issues and accepts the former member's exchanged tokens until they expire, because it does not consult the registry; the control, data and job services check membership with the registry on every call and refuse them.

#### Hosted Gateways

The control service runs each session's Heartwood gateway behind the installation's Gateway (Kubernetes Gateway API).
The chart configures it from these values:

| Value | Content |
|---|---|
| `control.gateways.sessionDomain` | The DNS domain of the session hosts |
| `control.gateways.gateway.create` | Whether the chart renders the Gateway; otherwise the operator provides it |
| `control.gateways.gateway.name`, `gateway.namespace` | The Gateway to which the routes attach; with `create`, in the release namespace |
| `control.gateways.gateway.className` | The GatewayClass of the chart's Gateway |
| `control.gateways.gateway.listener` | The listener of the Gateway that every route names |
| `control.gateways.gateway.certificateSecret` | A `kubernetes.io/tls` Secret in the release namespace that every listener of the chart's Gateway presents; empty selects the generated `heartwood-sessions-tls` |
| `control.gateways.dataPlane.namespace`, `dataPlane.podLabels` | The pods of the Gateway data plane, which alone reach a gateway's web port |
| `control.gateways.trustedProxySources` | The addresses of the data plane, from which a gateway accepts proxy headers |
| `control.gateways.clusterServiceAnnotations` | The annotations that the cluster adds to every new Service; admission accepts a new Service of the control service only without annotations or with exactly these |
| `control.gateways.resources`, `storage` | The resources of a gateway container and the size and StorageClass of its volume claim |
| `control.gateways.limits`, `sweepSeconds` | The idle shutdown below |

With `gateway.create`, the chart's Gateway serves HTTPS on port 443 for `*.<sessionDomain>` and accepts routes from `heartwood-sessions` only.
Its listeners present the certificate in the Secret `gateway.certificateSecret`, or else one that the chart generates from the platform CA in the Secret `heartwood-sessions-tls`.
The generated certificate is valid for 825 days and kept on upgrades while the CA and the host names stay; deleting the Secret and upgrading the chart issues a new one.

`session.launch` prepares the session, as [Session Namespaces](#session-namespaces) describes, and then creates five objects in `heartwood-sessions`, each named after the session:

| Object | Name | Content |
|---|---|---|
| Volume claim | `hw-home-<session>` | The research and state directories of the gateway |
| Pod | `hw-gw-<session>` | The hosted gateway image with the ServiceAccount and Secret `hw-gw-<session>`, the host name `hw-gw-<session>` under the Service `hw-gateways`, the web port 8888 and the activity port 8444 |
| Service | `hw-gw-<session>` | Port 8888 of the session's gateway pod, selected by its session and role labels |
| `BackendTLSPolicy` | `hw-gw-<session>` | The data plane's verification of the gateway's serving certificate for `hw-gw-<session>.hw-gateways.heartwood-sessions.svc` against the platform CA in the ConfigMap `platform-ca` of `heartwood-sessions` |
| `HTTPRoute` | `hw-gw-<session>` | The session's host to that Service, attached to the installation's Gateway, with one path match of `/` and no request timeout, so a command that waits for the session's worker and the event streams of the session are not ended by the data plane |

Each session has its own host `<session>.<control.gateways.sessionDomain>`, so pages of different sessions are different browser origins.
The data plane needs the policy, because the gateway serves only HTTPS.
The gateway serves at the root of that origin, accepts proxy headers only from `trusted_proxy_sources`, and its redirect URI is `<origin>/oauth_callback`.
Because every name derives from the session, a launch that stops at any step and runs again finds what it created and adds only what is missing; a running pod stays as it is, and a pod that finished or is being deleted is replaced.
A launch returns once the pod exists, before the gateway is ready.
A running gateway keeps the files of its Secret from its start, so a rotated client secret reaches it at its next stop and launch.
At each start the service applies the Service and route of every running gateway of a session again without touching its pod, and stops the gateway pods of sessions that its registry does not hold, for example after its database was restored; their claims stay, because they hold research data, and the service logs a warning that names each session.

The service reads each running gateway's activity report every `sweep_seconds` from its [activity listener](../documentation/operate/platform-contract.md#activity-and-drain), at `hw-gw-<session>.hw-gateways.heartwood-sessions.svc:8444`.
It verifies the gateway's serving certificate against the platform CA and presents its client certificate from the Secret `heartwood-activity-client`; each gateway's manifest names that certificate's authority and the subject the service reads from it.
Helm creates the certificate and an authority of its own at the first installation and keeps the Secret on upgrades; the authority's key is not kept, so nothing can issue another client certificate that the gateways accept.
The certificate is valid for 825 days.
Deleting the Secret and upgrading the chart creates a new certificate and authority; the control service uses them after its next restart, and running gateways accept them only after their next stop and launch.
The service reads the certificate, its key and the authority once at start.
Each field of a project's `projects[].sessionLimits` replaces the same field of `control.gateways.limits`:

| Limit | Default | Rule |
|---|---|---|
| `idle_seconds` | 3600 | A gateway whose own idle time reached the limit is asked to drain and stopped when it answers `drained` |
| `review_seconds` | 21600 | A gateway whose only activity is open reviews older than the limit is asked to drain with the limit and stopped when it answers `drained`; the reviews stay in the session journal for the next launch |
| `maximum_seconds` | 43200 | A gateway whose pod is that old is asked to drain and stopped when it answers `drained`, or after `drain_grace_seconds` (300) whatever it answers |
| `notice_seconds` | 900 | How long before the maximum duration the researcher's terminal, browser and notebook show a notice of the end; shorter than `maximum_seconds` |

The maximum duration and the drain grace together are at most 27 days, so a gateway stops while its 30-day serving certificate is valid.
At each launch the service writes the end of the maximum duration into the gateway's manifest as its [`[session_end]`](../documentation/reference/configuration.md#session-end), counted from the creation of a running pod that the launch keeps, or from the launch for a new pod, a moment before the cluster records the pod's creation.
A running gateway keeps the end from its start, while the service applies changed limits at once.
A lowered maximum duration can therefore stop a running gateway before its notice shows, and a raised one leaves its notice, which then reads that the session is ending, until its next stop and launch.
A stop by the platform stops only the pod it judged, and sends no drain to another; when the researcher stopped and launched the session meanwhile, the stop is journaled as `refused`.

A `busy` answer keeps the gateway running until a later check.
A launch counts as activity, so a gateway launched within the idle limit is not stopped for idleness, also when its pod kept running.
The service keeps the time of each launch in memory, so a restart forgets it, and it keeps the time of a failed stop for the pod it concerns.
A gateway whose listener does not answer is not stopped for idleness, and the maximum duration still applies, also to a pod that never becomes ready, such as one whose image cannot be pulled.
A gateway whose pod failed or exited is stopped at the next check.
Each stop is journaled as `session.stop` with the actor and channel `platform`, the `session`, and the rule (`idle`, `review-limit`, `maximum-duration`, `pod-failed` or `update`) as reason, and it keeps the volume claim, the namespace and the OpenShell gateway.
A stop that fails is tried again after 15 minutes.
Exhausting the session's inference reservation stops no gateway; the session's key budget stops its model calls.

#### Update Hold

Every rollout, a backup on request, and a deployment, a resumption or a removal of a cluster with an installed release announce themselves with the ConfigMap `heartwood-update-hold` in `heartwood-platform`, whose `expires_at` holds the time at which the hold ends when the command does not delete it first.
Its `drain` is `false` while the deployment changes what the release depends on, and the deployment sets it to `true` right before it waits for the gateways and upgrades the release; a value other than `false` counts as `true`.
The control service reads the ConfigMap before a launch prepares its session, again after the launch created the gateway's pod, and at each check of the gateways; its Role `heartwood-control-operator-records` allows reading this ConfigMap and the [restore record](#restore-into-a-new-cluster), and no other.
While the hold is in force, a launch is refused with HTTP 503 and journaled as `refused`, and the console shows the refusal; a launch that the hold overtakes stops the gateway that it created and leaves the session as after a stop, so a deployment that counts the gateways ten seconds after it switched the hold's drain on misses none.
While its drain is on as well:

- at each check, the service asks every running gateway to drain for the update, with the `purpose` `update` of the [drain request](../documentation/operate/platform-contract.md#activity-and-drain), and stops a gateway that answers `drained` with the reason `update`;
- a gateway whose container has not started, as the service reads its pod at that moment, is stopped without a drain, because nothing ran in it;
- a gateway that answers `busy`, because a command, an agent turn, the submission of an outside operation or a model transfer runs, keeps running and is asked again at the next check; its limits still apply.

An open review, an open event stream and recent activity do not keep a gateway through an update, because a stop ends no work of theirs: reviews stay in the session journal.
Neither does an outside operation whose outcome is unknown; it stays in the session journal, and the next launch reconciles it.
A process that a command left running in the background of the session's worker ends with the stop, because the gateway revokes its worker when it stops.
A gateway whose listener does not answer the drain keeps running, so a single such gateway keeps a deployment waiting until its 30-minute deadline, after which the deployment fails without changing the release.
The stop keeps the session's volume, so the researcher launches the session again after the update and continues on it.
A hold whose `expires_at` is missing or cannot be read stays in force until the ConfigMap is deleted, and a hold that the service cannot read from the Kubernetes API fails the launch or the check that asked.

#### Access From Outside the Cluster

With the defaults, Keycloak's address is its in-cluster name and the listener certificate comes from the platform CA, so only clients in the cluster that trust that CA sign in.
For people outside the cluster, the operator chooses three host names and sets these values, the last one with `control.gateways.gateway.create`:

| Value | Content |
|---|---|
| `console.host` | The console's host, such as `console.dev.example.org` |
| `control.gateways.sessionDomain` | The domain of the session hosts, such as `sessions.dev.example.org` |
| `keycloak.url` | `https://` and Keycloak's host, such as `https://id.dev.example.org`, outside the session domain and other than the console's host |
| `control.gateways.gateway.certificateSecret` | A Secret with a publicly trusted certificate for `*.<sessionDomain>`, `console.host` and Keycloak's host |

The DNS records of `console.host`, Keycloak's host and `*.<sessionDomain>` name the external address of the Gateway.
The operator provides the certificate Secret and replaces it before it expires.

With `keycloak.url` and `gateway.create`, the chart adds to its Gateway a listener `keycloak` for Keycloak's host, which accepts routes from the release namespace only, and an HTTPRoute `keycloak` to the Keycloak Service for these path prefixes:

| Path prefix | Use |
|---|---|
| `/realms/heartwood/protocol/openid-connect` | Authorization, token, keys, sign-out and device authorization endpoints |
| `/realms/heartwood/login-actions` | The login forms and their actions |
| `/realms/heartwood/device` | The verification page of a device sign-in |
| `/realms/heartwood/.well-known` | The discovery document |
| `/resources` | The theme files of the login pages |
| `/realms/heartwood/broker/<alias>/login`, `/realms/heartwood/broker/<alias>/endpoint` and `/realms/heartwood/broker/after-first-broker-login`, exact paths, `GET` alone | With an [identity provider](#sign-in-through-the-provider), the redirect to the provider, the provider's redirect back and the end of a first sign-in |

The administration console under `/admin`, the admin REST API, the realm `master`, the account console, client registration and the broker's other paths have no route, so they stay reachable only inside the cluster.
The token endpoint is reachable from outside, as the device sign-in of the command line needs it.
It accepts no password grant in a new realm, and the login form is subject to the realm's brute-force detection, as [Keycloak Realm](#keycloak-realm) describes; an existing realm keeps its settings, so an administrator applies them before Keycloak's host is published.
The BackendTLSPolicy `keycloak` verifies Keycloak's serving certificate for `keycloak.heartwood-platform.svc.cluster.local` against the platform CA, and Keycloak's network policy admits the pods of `control.gateways.dataPlane` on port 8443.
The chart sets no proxy header option on Keycloak, so Keycloak trusts no `Forwarded` or `X-Forwarded-*` header and takes the addresses it issues from `keycloak.url` in `KC_HOSTNAME`.
The chart refuses a `keycloak.url` whose host is not a lowercase DNS name.
With `gateway.create`, it also refuses a Keycloak host inside the session domain, where the wildcard listener and session routes would claim it, one that equals `console.host`, and a `keycloak.url` with a port.
When the operator provides the Gateway, the chart writes `provider_url` but no listener, route, BackendTLSPolicy or network policy rule for Keycloak.
The operator then adds a listener for Keycloak's host, a route limited to the path prefixes above, a BackendTLSPolicy against the ConfigMap `platform-ca` with the host name `keycloak.heartwood-platform.svc.cluster.local`, and a NetworkPolicy that admits the data plane to Keycloak on port 8443.

Researcher identifiers and the actors of gateway records derive from the issuer, so changing `keycloak.url` on an existing installation separates later records from earlier ones of the same person; set it before the first installation.
A changed `console.host` reaches the console client in the existing realm through the control service, as [Keycloak Realm](#keycloak-realm) describes.

When the console and the session hosts share a registrable domain, as in the example, they belong to the same site, and `SameSite=Strict` does not keep a session page's requests from carrying the console's cookie.
The console and the gateways set `__Host-` cookies, which have no `Domain` attribute, so a session host can neither set nor overwrite the console's cookies.
Every state-changing console request with the session cookie needs an `Origin` exactly equal to the console's origin, a JSON body and the session's CSRF token, as [Console Requests](../documentation/operate/security.md#console-requests) on the security page describes.
Keycloak's host is in the same site as the session hosts when it shares their registrable domain as well; session hosts under a registrable domain of their own put the console and Keycloak on another site.

#### Session States

`GET /v1/projects` answers a console token with the [console projection](../documentation/operate/platform-contract.md#console-projection) of the person it names: each project of which the person is a member, the role there, and the person's own session in it.
A project token is refused with HTTP 403, and nobody's projection names another person's session.
The projection carries at most 200 projects and only `https` origins; a person whose projection exceeds that receives HTTP 503, and the service logs the number of errors.
The service reads each session's state from its gateway pod:

| State | Pod |
|---|---|
| `starting` | Not ready; the step is waiting for a node, preparing the gateway in the init container, or starting the gateway until its readiness probe passes, also again after a failing probe |
| `running` | Ready |
| `draining` | Ready and older than the project's `maximum_seconds`, so the service stops it within `drain_grace_seconds` |
| `stopping` | Being deleted |
| `stopped` | None |
| `failed` | Exited, or a container waits because its image cannot be pulled, it cannot be created or started, or it exits after it starts |

A failed gateway can recover on its own, for example when its image becomes available, and then reports its state again.
The projection offers `session.launch` without a session and for a stopped one, `session.delete` for every session, and `session.stop` for a session that is neither stopped nor stopping; each offer carries its effects for the console to show before the person confirms it.
For a session marked for revocation, the projection keeps the session identifier and available cleanup operations, hides the gateway origin and omits the launch offer.

#### Platform Requests

A member asks for a change that another person decides with a platform request.
The requester never decides their own request, and the decider approves or denies it with a console token.

| Kind | Fields | Decided by | Applied as |
|---|---|---|---|
| `project.request` | `project`, `billing_attribution_ref`, `policy_ref` | An administrator | `project.create`, with the requester as the project's owner |
| `member.invite` | `project`, `role`, `email` | Another owner of the project, or an administrator when the requester is the only owner | `member.invite`, whose code the decider receives |
| `member.remove` | `project`, `researcher` | Another owner of the project, or an administrator when the requester is the only owner | `member.remove` |
| `role.set` | `project`, `researcher`, `role` | Another owner of the project, or an administrator when the requester is the only owner | `role.set` |
| `allocation.request` | `project`, `category`, `amount` | An administrator | `allocation.set` |

The requester of `project.request` is a member of a project, and the requester of the other kinds is a member of the named project.
A kind that has no decider other than the requester is not offered to that requester and is refused, so an administrator's own `project.request` needs a second administrator.
The values mode offers no request kind and refuses every request.
`GET /v1/projects/{project}/request-kinds` lists the kinds the caller may send for a project, each with its `deciding_role`.

A request starts with a proposal: `POST /v1/requests/proposals` takes `{"change": ...}` and answers `heartwood.platform-change.v1` with the exact change, its effects, the deciding role, the registry revision, the `basis` and its validity of 15 minutes.
The `basis` records the registry state the change depends on.
For an invitation request it records the deciding role and the revision at which the requester's membership began.
Other requests can also depend on the named member's role and membership revision, whether the project exists, or the current allocation.
A person who leaves and rejoins has a new membership revision.
The service records each proposal, at most 20 for each requester, because a submission carries only the change.
`POST /v1/requests` takes `{"operation_id": ..., "change": ...}` and queues the request while its proposal is valid and the `basis` is unchanged, and each proposal is submitted once.
Without a valid proposal it answers HTTP 409, and with a changed `basis` HTTP 409 with the `current` state; the requester then proposes again.
A change that would leave the registry as it is, such as a `role.set` to the member's current role, is refused as a request with HTTP 409, while the direct `role.set` accepts it.
Each registry change advances the registry revision; only a change to the `basis` makes a proposal or a request stale.
The `operation_id` is the requester's own: the same identifier with the same change returns the existing request, with another change it answers HTTP 409, and after `GET /v1/requests/operations/{operation_id}` reported it as never received, a submission under it answers HTTP 409.
The service records such an identifier only for a member or a requester with an earlier request, and at most 100 for each requester over the registry's lifetime, because each stays refused; further ones answer HTTP 429.
A refused submission is recorded under its identifier with its reason, so reading it again reports the refusal and records no such identifier; a repeated submission with the same change is refused again as it was, with the note that the identifier is spent and a new attempt needs a new identifier.
At the limit, a gateway whose submission was lost before the service received it gets a tool error from the observation tool and keeps that outcome unknown, so it holds that session's further calls to the request tools; the requester continues in another Heartwood session.
At most `control.requests.waitingPerRequester` requests of one requester and `control.requests.waitingPerSession` requests of one session wait at once; another submission answers HTTP 429.
A request that nobody decides within `control.requests.lifetimeHours` expires.

The endpoints also accept the project token of a session, for the session's project only and only while the token's subject is a member of it.
A body with a project token carries the Heartwood operation binding, `project_id` with the session's project and `operation_id`; without it the service refuses the request with HTTP 403.
Sessions send requests through the [request tools](#request-tools) on the MCP endpoint, which take the same token and binding.
A request with a project token is recorded with the channel `agent`, the session and the operation identifier.
Project tokens send requests only: administrator kinds, session operations and administrator role changes are not request kinds, and a project token decides no request.

`GET /v1/requests/operations/{operation_id}` reports the requester's operation with a `status` of the operation observation: `queued` while the request waits, `completed` when it was approved and applied, `denied`, `cancelled` when the requester withdrew it, and `failed` when it expired or the identifier was never received.
`POST /v1/requests/withdrawals` takes its own `operation_id` and the `target_operation_id` of the request, withdraws the request while it waits and reports `completed` with the request's state; a repeated withdrawal reports the same, and one request has one withdrawal.
`GET /v1/requests` lists the waiting requests that the console caller may decide, each marked `stale` with the `current` state when its `basis` changed.
Each listed request also names its `effects` as submitted and the `decisions` the caller may send: `approve` and `deny` for its decider while it is not stale, and `deny` alone otherwise.
`POST /v1/requests/{request}/decision` takes `{"decision": "approve"}` or `{"decision": "deny"}`.
An approval applies the requested operation as the decider's own, checked like a direct operation of the decider, in the transaction that marks the request applied; a stale request answers HTTP 409 with the current state, and its decider can deny it.
An administrator may deny any waiting request, so the list of an administrator also holds the requests of other people that owners decide, with `deny` alone.

#### Invitations

Members join a project by invitation.
`member.invite` issues an invitation for a project and a role, and its answer carries `invitation` with the invitation's `id`, the `code` and its `expires_at`; an approved invitation request returns the same `invitation` in the answer to the approval.
Nothing returns the code again: the request's observation, the request listings and the journal never hold it, and the database keeps only its SHA-256 digest.
Each invitation requires the recipient's email address and stores its keyed digest.
The proposal response echoes the submitted address to the requester.
For a waiting request, the approving decider and the requester can see the address in the console. Session responses and listings for an administrator who may only deny show `email_bound`.
Decision, withdrawal and expiry remove the address from the stored request and its subsequent responses.
Removed values are overwritten in the database file.
The issuer can submit `invitation.replace` with the project and invitation identifier while they retain owner or administrator access.
For an open invitation, the operation invalidates the previous code and returns the replacement once, with the same identifier, recipient, role and expiry.
In the response to `invitation.replace`, only the issuer with current authority receives HTTP 409 with the already-redeemed reason.
This includes confirmation of an unexpired replacement review when the reviewed code was redeemed in the meantime.
When reviewing a replacement, other callers with permission to manage members receive the same HTTP 404 as for a missing, expired or revoked invitation.
Confirmation with a mismatched or expired review returns the ordinary stale-proposal response.
An invitation is valid for `control.invitations.lifetimeHours`, 72 by default.
`invitation.revoke` with the `invitation` identifier revokes an open invitation of the project, for its owners and administrators, and `GET /v1/projects/{project}/invitations` lists the open ones to them with their identifier, role, `email_bound`, inviter and expiry, without codes or addresses.

Keycloak imports the chart's `keycloak.verifyEmail` realm setting at first installation.
With `true`, the realm needs an SMTP server, which the chart does not configure, to send verification mail, which uses the Heartwood email theme of [Keycloak](#keycloak).
On a realm with verification mail disabled, a user can redeem an invitation once an administrator has marked their address as verified.
With an [institutional identity provider](#email-addresses), the address is the one that the provider released at the sign-in.

A person who signed in at the console client redeems a code with `POST /v1/invitations/redemption`, which takes `{"code": ...}` with a console token.
The redemption makes the token's subject a member of the project with the invitation's role, once; a used, expired or unknown code answers HTTP 404, a project token HTTP 403, and a member of the project HTTP 409, which leaves the invitation open.
Redemption requires a token whose `email` claim matches the named address, compared without regard to case, and whose `email_verified` claim is true.
A token with a missing, mismatched or unverified address receives HTTP 403.
Each subject may fail 5 redemptions within 15 minutes; further attempts answer HTTP 429 before the code is looked at and are not journaled.
The values mode refuses invitations and redemptions.

#### Request Tools

The MCP endpoint `/mcp` also serves platform requests to a session's gateway as an operation service, with the researcher's token exchanged for `heartwood-control`:

| Tool | Role | Takes | Answers |
|---|---|---|---|
| `describe_platform_operations` | Capabilities, read-only | `project_id` | `heartwood.platform-operation-capabilities.v1` with the tools and the `request_kinds` the session's researcher may send, each with its deciding role |
| `propose_platform_change` | Proposal, read-only | `project_id`, `tool`, `arguments` | `heartwood.platform-operation-proposal.v1` with the effects as description and the `platform_change`; it records the proposal as `POST /v1/requests/proposals` does |
| `submit_platform_change` | Submission | `project_id`, `operation_id`, `change` | `heartwood.platform-operation-observation.v1`: `queued` for a waiting request, `denied` with the reason for a refused one, which stays recorded under the identifier |
| `get_platform_change` | Observation, read-only | `project_id`, `operation_id` | The observation of the request, the refused submission or the withdrawal, or `failed` for an identifier never received |
| `withdraw_platform_change` | Cancellation | `project_id`, `operation_id`, `target_operation_id` | `completed`, with a limitation that says whether the request was withdrawn or had been decided before |

The `change` of a submission can request a researcher invitation, a member removal or an allocation within the session's project.
Role changes, owner invitations and new project requests require a console token.
An operation identifier used for another change, or observed before its submission, is a tool error.
Each observation names the session's launch context as `project_context_id`, the request as `backend_operation_ref` and its waiting journal entry as `platform_record_ref`.

The control service writes the request tools into each hosted gateway's deployment manifest as an `[[mcp_destinations]]` entry with the service identifier `heartwood-control`, the selectable tools `submit_platform_change` and `withdraw_platform_change`, `get_platform_change` as observation tool, the operation profile of `describe_platform_operations`, `propose_platform_change` and `withdraw_platform_change`, the platform CA and the token exchange of the planning service.
A researcher adds it as a research service at `https://heartwood-control.<release namespace>.svc.cluster.local:8443/mcp` and enables its tools; the gateway then shows each request of a worker as a proposal with its platform change, submits it after the researcher approves it, observes it as `queued` until a person decides it in the console, and releases the decision to the worker after a further review.
The journal entries of such a request carry the gateway's operation identifier and the session, by which they are found.

#### Operation Journal

The service journals the decision on each operation that an authenticated caller sends, in the transaction that decides it, in the operation journal in its database.
An entry holds its `sequence`, `recorded_at`, the `actor` as researcher identifier, or `platform` for the service's own decisions, the `channel` (`console` for a console token, `cli` for a console token of a command line call that the console names with `X-Heartwood-Interface: cli`, `agent` for a project token, `platform` for the service's own decisions), the `operation`, the `outcome`, the `reason` of a refusal or failure, or the rule of a stop by the platform, the `decision` it completes, the `request` it decides, withdraws or expires, the `operation_id`, `session` and `proposal_sha256` of a request, the `previous_hash` of the entry before it and its own `entry_hash`.
A refused operation has one entry with the outcome `refused`.
An invitation's entry records its `invitation` identifier and `email_bound`.
Replacement and revocation use the kinds `invitation.replace` and `invitation.revoke`.
The journal available to administrators records successful redemption as `invitation.redeem` with the redeemer as actor, the invitation identifier, the project and the granted role.
Refused replacements of unavailable invitations use the generic journal reason `no open invitation`.
These entries omit the recipient address and the code.
A refused redemption uses the outcome `refused`.
An invitation that nobody redeems before its lifetime ends uses the outcome `expired`.
A submitted request has an entry with the outcome `waiting`, whose sequence is the request's identifier in `POST /v1/requests/{request}/decision`; its decision, withdrawal or expiry appends an entry with the outcome of the applied operation, `denied`, `withdrawn` or `expired`, whose `request` names it.
For a confirmed direct operation, the initial applied or accepted entry carries its `proposal_sha256`. A completion names the accepted entry in `decision`.
The `proposal_sha256` of a waiting entry is the SHA-256 digest of the canonical JSON of the request's `heartwood.platform-change.v1`, with an invitation's email address replaced by its keyed digest; it is not the digest that a Heartwood gateway computes over its own review record, and the journal entry and the gateway's records are linked by `operation_id` and `session`.
Project, role and allocation changes commit with one entry with the outcome `applied`.
A member removal and a session operation commit an entry with the outcome `accepted` before they act, with the membership removal in the same transaction, and then append a second entry whose `decision` is the sequence of the first and whose outcome is `applied`, `refused` or `failed`.
An accepted entry without a second entry shows an operation whose outcome was not recorded, for example because the service stopped while it acted.
The hash is the SHA-256 digest of the entry's canonical JSON with `entry_hash` set to null, computed with the hash chain functions of `heartwood.schemas.hash_chain` that the session audit log also uses.
The service verifies the whole chain at each start and does not start when an entry was changed or removed or is not a JSON object, and it checks the newest entry before each append, refusing the operation with HTTP 500 when it was changed.
Entries name researchers by researcher identifier and hold no subject.
`GET /v1/journal` returns every entry to an administrator's console token.

The journal has these limits:

- It is not signed, so a party that can write the database can replace the whole chain with a consistent one.
- Nothing records its expected newest entry, so removing the newest entries leaves a chain that verifies.
- It grows by one refused entry for each refused request of any authenticated caller, without a rate limit, and the service verifies the whole chain at each start and for each `GET /v1/journal`, so both take longer as it grows.

Platform operations, the service's paths, the journal and the console projections name a researcher by a researcher identifier: `r` followed by 32 hexadecimal digits of the HMAC-SHA-256 of the issuer, a zero byte and the subject, under the key in the Secret `heartwood-researcher-ids`.
So the subject appears neither in these URLs nor in access logs that record them.
The service finds the subject of an identifier among the members and the holders of sessions.
Helm generates the key at the first installation, keeps it on upgrades and leaves it in place on `helm uninstall`; a render without cluster access, such as `helm template`, generates a new value.
Only the control service mounts it.
Replacing the key renames every researcher, so journal entries and other records under the earlier identifiers do not match the new identifiers.

The service serves only HTTPS on port 8443, with a certificate that the platform CA signs for the names of its Service (`heartwood-control`, `heartwood-control.heartwood-platform`, and the `.svc` and `.svc.cluster.local` forms), valid for 825 days and kept on an upgrade like the certificate of Keycloak.
It checks its certificate files every minute and serves a changed certificate to new connections without a restart; a certificate that does not load with its key leaves the previous one in use.
Its callers verify it against the platform CA alone.
A Heartwood gateway reaches its MCP endpoint as the planning service of its `[planning]` table, with `ca_file` naming a copy of `platform-ca.crt`, `private_address`, because the Service has a cluster address, and a `launch_context_file` holding the `launch_context` member of `launch.json`.

| Request | Caller | Result |
|---|---|---|
| `POST /v1/researchers/{researcher}/projects/{project}/model-key` | Platform operator | A new worker key of the session's model route with the remaining budget, see [Model Route](#model-route) |
| `POST /v1/projects/{project}/client-secret` | Platform operator | A new secret of the project client, generated by Keycloak and written to the gateway Secrets of the members' sessions; the reply lists the rewritten sessions and those that could not be prepared, see [Recovery and Client Secret Rotation](#recovery-and-client-secret-rotation) |
| `GET /v1/launch-context` | Heartwood gateway | The launch context of the researcher and project that the token names |
| `POST /v1/operations` | Platform console | Apply one platform operation, see [Platform Operations](#platform-operations) |
| `POST /v1/operations/proposals` | Platform console | Review a direct operation and its effects |
| `GET /v1/projects` | Platform console | The caller's own projects and sessions, see [Session States](#session-states) |
| `GET /v1/administration` | Platform console | Projects visible to the caller, with member roles, budgets and offered changes |
| `GET /v1/journal` | Platform console | The operation journal, to administrators |
| `POST /v1/invitations/redemption` | Platform console | Join a project with an invitation code, see [Invitations](#invitations) |
| `GET /v1/projects/{project}/invitations` | Platform console | The project's open invitations, to its owners and administrators |
| `GET /v1/projects/{project}/request-kinds`, `POST /v1/requests/proposals`, `POST /v1/requests`, `GET /v1/requests/operations/{operation_id}`, `POST /v1/requests/withdrawals` | Platform console or Heartwood gateway | Propose, submit, observe and withdraw a request, see [Platform Requests](#platform-requests) |
| `GET /v1/requests`, `POST /v1/requests/{request}/decision` | Platform console | List and decide waiting requests |
| `POST /v1/projects/{project}/membership` | Platform service | `{"member": true}` or `{"member": false}` for the subject that the JSON body names, `{"subject": ...}`, for the data service |
| `POST /v1/projects/{project}/launch-context` | Platform service | The launch context identifier of the session of the researcher whose subject the JSON body names, `{"subject": ...}`, for the data service and the job service; HTTP 403 for a non-member and 404 without a session |
| `POST /v1/projects/{project}/job-quotes` | Job service | Price of a runtime profile and run time limit in seconds |
| `GET /v1/projects/{project}/job-reservations` | Job service | The operations of the project whose reservations are held |
| `PUT /v1/projects/{project}/job-reservations/{operation}` | Job service | Hold the full price of the limit or refuse admission |
| `POST /v1/projects/{project}/job-reservations/{operation}/settlement` | Job service | Charge observed seconds and release the hold. Zero seconds releases an unused reservation. |
| `/mcp`, MCP over streamable HTTP | Heartwood gateway | The read-only tools `get_budgets` and `estimate_workload`, and the [request tools](#request-tools) |

A platform operator sends a projected service account token with the audience `heartwood-control`.
The service verifies it with a TokenReview and accepts it for the rotations only from the service accounts in `control.operatorCallers`.
A platform service sends the same kind of token for a membership or a launch context, and the service accepts it only from the ServiceAccounts of the data service and the job service and from the service accounts in `control.contextCallers`.
A Heartwood gateway sends a Keycloak access token that the project client obtained by token exchange.
The service verifies its signature, issuer, expiry and type, requires `heartwood-control` as its only audience, and takes the project from the authorized party `hw-proj-<project>` and the researcher from the subject.
A platform console sends a token with the authorized party `heartwood-console`, verified the same way, which names the person and no project and carries the Keycloak session's `auth_time`.
Every request is checked against the registry, and the billing binding of a launch context comes from the registry only.

The control service prices synthetic work from the price sheet in the chart value `syntheticPrices`.
Each entry of `skuPrices` is a row of the FOCUS SKU Price dataset, with the column names of the draft revision that the [platform contract](../documentation/operate/platform-contract.md#launch-context-budgets-and-estimates) pins, such as `SkuPriceId`, `UnitPrice`, `UnitPriceType`, `PricingUnit`, `PricingCurrency` and the effective period.
The prices in `values.yaml` are synthetic examples, and the sheet claims no FOCUS conformance.
Each entry of `runtimeProfiles` names a runtime profile of workload predictions, the kind of work it runs and the price of each measure: the seconds of exploration, the task seconds of batch work including the retry allowance, and the input and output tokens of inference.
A GPU job is batch work on a GPU runtime profile, and the runtime profile of inference is the model name.
`quantityPerPricingUnit` converts a measure to the pricing unit, such as 1000000 tokens for a price per million tokens.
Prices and quantities are decimal strings with at most 18 integer and 12 fractional digits.
The service does not start with a sheet that has unknown fields, values of another JSON type, prices that are negative or not such decimal strings, duplicate identifiers, rates of unknown prices, a missing measure or more than one currency.

The MCP tool `estimate_workload` takes `project_id`, `scope`, `prediction` and `element_ids` and returns a `heartwood.platform-estimate.v1` document for the whole plan or for the named elements.
The tool is listed as read-only, and an estimate reserves nothing and authorizes nothing.
Each element has a cost range with its coverage.
Work without a price, with a quantity in another unit, without an expected quantity or with a quantity of more digits has an unknown cost with the reason, and the total then covers the priced elements with partial coverage.
Each estimate has a new identity, its creation time, a validity of `estimateValiditySeconds` that ends no later than the prices it used, and a FOCUS evidence reference with a digest for each price it used.
Expected costs and upper bounds are rounded up and lower bounds down to six decimal places, so an expected cost or upper bound above zero is never reported as `"0"`.
A prediction has at most 500 elements, and estimates are not stored.

Every MCP request carries an exchanged token, verified like the token of `GET /v1/launch-context`, and the researcher must be a member of the token's project.
A request without such a token receives HTTP 401, and a request during which the keys of Keycloak cannot be fetched receives HTTP 502.
Both tools refuse a `project_id` other than the token's project and a researcher without a session in the project, and `estimate_workload` refuses a prediction whose `project_context_id` is not the launch context of that session.
Every price applies to every project, because `SkuPriceEligibility` must be `{"IsGlobalScope": true}`.

### Platform Console

The chart runs the platform console from the platform services image, on the host `console.host`, behind the Gateway of `control.gateways`.
`console.host` has no default, and the chart does not render without it.
Its HTTPRoute attaches to the Gateway's listener `console.listener`; when the chart creates the Gateway, it adds that listener for the host, with the certificate of the session hosts' listener.
The route allows a request 90 seconds, longer than the 60 seconds that the console waits for the control service, because a session launch or deletion takes longer than the data plane's default timeout.
The kind and managed GKE installations enable `console.envoyBackendTrafficPolicy`, which retires idle Envoy upstream connections after three seconds, before the console's five-second keep-alive interval expires.
The data plane verifies the console's serving certificate against the platform CA, as for the session gateways.
The console is one replica and keeps its sessions in memory, so a restart signs everyone out.
Its ServiceAccount has no role and no token, and the pod mounts only the client secret of `heartwood-console` and its serving certificate: the console holds no Kubernetes, identity-administration or inference credential.

The console signs people in as the confidential client `heartwood-console` with the authorization code flow and PKCE.
`/oauth/sign-in` starts a sign-in, and `/oauth/sign-in?fresh=1` starts one that asks for the password within a live Keycloak session, with `max_age=0`; with an [identity provider](#fresh-sign-in), with `prompt=login` and a `max_age` of `control.recentSignInSeconds`, which Keycloak forwards to the provider.
The page at `/` loads without the session cookie and asks `GET /api/session` for the signed-in person and the session's CSRF token.
Without a session, the page sends the browser to `/oauth/sign-in`.
It shows its signed-out state instead after a sign-out in that browser, until the next sign-in, after a callback that reports a failed sign-in or an unreachable provider, after a console session that ended while the page was open, when the browser offers no storage to record the attempt, and when an automatic sign-in in the same tab returned without a session within the last two minutes, so a sign-in that cannot complete never repeats.
The console does not contact Keycloak before it sends the browser there, so with Keycloak or the provider unreachable the browser shows its own error at their address; Back returns to the console, which checks the session again and, within the two minutes, shows its signed-out state.
`POST /api/sign-out` ends the console session and the Keycloak session.
`GET /api/deployment` answers without a sign-in with `commit`, the commit of the installation's published images from `deployment.commit`, or `null` when the value is empty, `preview` from `deployment.preview`, and `identity_provider`, whether Keycloak delegates sign-in to an [identity provider](#institutional-sign-in).
With `deployment.preview`, the page states above its content that the installation is a development preview, with the first twelve characters of the commit.
Once signed in, the page shows the person's projects and sessions from `GET /api/projects` as [system views](../documentation/architecture/views.md#platform-console), with the session state and the startup progress, a link to a running session, and launch, stop and delete, each after a review of its effects and the exact operation.
Below them, the page lists the requests that wait for the person's decision from `GET /api/requests`, each with its effects, its requester, where it came from (the agent of a session with the session and the operation identifier, the console or the command line) and its times; Approve and Deny open the same review with the requested change and the exact decision, and an approved invitation request shows its code once.
Project Administration lists the members, roles and budgets of each project visible to the signed-in person.
Administrators see all projects and can create a registry project or set an inference or compute allocation after reviewing the platform's proposal.
In values mode, the section displays the registry from the chart and provides no change controls.
While its tab is visible, the page asks for the projects again every two seconds while a session starts, drains or stops, every ten seconds while one has failed, and every 30 seconds otherwise, and for the requests every 30 seconds and after each decision, so a withdrawn, expired or elsewhere decided request leaves the list; after failed requests it waits 2, 4, 8 and 16 seconds, then 30.
It asks for the administration view every 30 seconds and after a project or allocation change.
The console API forwards these requests to the control service with a token that the console exchanges for `heartwood-control`:

| Console request | Control service request |
|---|---|
| `GET /api/projects` | `GET /v1/projects` |
| `POST /api/invitations/redemption` | `POST /v1/invitations/redemption` |
| `GET /api/administration` | `GET /v1/administration` |
| `POST /api/operations` | `POST /v1/operations` |
| `POST /api/operations/proposals` | `POST /v1/operations/proposals` |
| `POST /api/requests/{request}/decision` | `POST /v1/requests/{request}/decision` |
| `GET /api/requests` | `GET /v1/requests` |

A browser sends the session cookie, and each `POST` also needs the console's `Origin`, a JSON body and the CSRF token in `X-Heartwood-CSRF`.
The command line client sends `Authorization: Bearer` with a token of a device sign-in with the scope `svc-console`, whose `aud` is exactly `heartwood-console`.
The console forwards such a call with `X-Heartwood-Interface: cli`, so the journal records the channel `cli`; the control service accepts that header only with a console token.
`heartwood platform` is that client: it lists projects, sessions and waiting requests, launches, stops and deletes a session and decides a request, each after the person confirms the printed proposal at a terminal; see [Platform Sessions and Requests](../documentation/reference/cli.md#platform-sessions-and-requests).
A refusal of the [recent sign-in bound](#platform-operations) reaches the caller with `sign_in_url`, the console's fresh sign-in; for a browser session the console first refreshes its tokens and asks the control service once more.
[Platform Console](../documentation/operate/security.md#platform-console) on the security page describes the cookies, the checks and their limits.

### Budgets

Each project has one budget for each category of its work, `inference` and `compute`, with the amount that `projects[].budgets` allocates to it in the currency of the price sheet.
The service keeps the budgets in its database together with the reservations of running work and the spending of settled work.
A budget's available amount is its allocation minus its reservations and its spending.
In the values mode the service sets the allocations to the chart values at each start, so a changed value changes the availability of the budget, and a budget that is no longer listed has nothing allocated.
In the managed mode the chart values seed the allocations at the first start, and an administrator changes them with `allocation.set`.

A session reserves `control.inference.sessionReservation` of its project's inference budget at its first launch, or the available amount when less is left, and keeps the reservation until it is deleted.
A launch of a session without a reservation is refused with HTTP 409 when the budget has nothing available, before anything is provisioned.
Each reservation is one database transaction that checks the available amount, so concurrent launches cannot reserve more than a budget holds.
Deleting a session settles its reservation: the service records what the session incurred, also when it exceeds the reservation, and releases the rest.

The MCP tool `get_budgets` takes `project_id` and returns `{"budgets": [...]}`, one `heartwood.budget-observation.v1` document for each budget of the project, with the allocated, reserved, spent and available amounts, the observation time and the launch context of the researcher's session.
Its `platform_record_ref` changes with every change of the budget.
Reading the budgets reserves nothing and admits no work.

### Project Clients

At a launch the service creates the Keycloak client `hw-proj-<project>` unless it exists: a confidential client with the authorization code flow and standard token exchange, without direct access grants and without a service account, and with the optional scopes `svc-control`, `svc-data` and `svc-jobs`.
It adds the redirect URI of the session's gateway, `https://<session>.<control.gateways.sessionDomain>/oauth_callback`, and serializes the updates of one client, because Keycloak replaces the whole client on an update.
A stop or deletion of the session removes that redirect URI, and each start of the control service removes every redirect URI that is not the callback of a session in its registry on the current session domain, as [Keycloak Realm](#keycloak-realm) describes.
Its Keycloak role `manage-clients` covers every client of the realm.

### Permitted Data

The reference platform is for synthetic and open data only.
For a platform-mounted interactive dataset, set `projects[].interactiveDataset` to its `id`, `version` (the SHA-256 digest of its verified content manifest), logical byte `size`, object count `objects`, and the platform mount account name `reader`.
Publish and verify the version under `datasets/<id>/<version>/` in the project bucket before granting it.
Preserve the version after retirement.
The bucket policy seals each admitted version against writes and deletes.
On upgrade the policy writer reads the project bucket policies, preserves their seals and withdraws reader grants for retired versions and removed projects.
The active reader can read objects and list its version prefix.
Install the Mountpoint S3 CSI driver before the chart, with driver authentication through that account and `mountpointPod.podLabels` set to `heartwood.platform/role: dataset-reader`, so that the store client and its credential stay outside the worker pod.
The chart admits these Mountpoint pods from the platform-managed `mount-s3` namespace to the store.
The store presents a certificate of the platform CA, and `mount-s3` starts with a cleared environment and reads only its image's trust bundle `/etc/pki/ca-trust/extracted/pem/tls-ca-bundle.pem`, so CA environment variables do not reach it.
The chart therefore writes the platform CA to the ConfigMap `platform-ca` in `mount-s3`, and its MutatingAdmissionPolicy `heartwood-dataset-reader-ca` mounts that certificate read-only over the trust bundle of each labeled single-container Mountpoint pod at creation.
These pods trust only the platform CA, so a driver installation that labels its pods this way serves only the platform's dataset volumes.
A Mountpoint pod created before a CA rotation keeps the previous certificate until the driver recreates it.
When a project has a mounted dataset, the chart needs Kubernetes 1.36 or later, which serves the `admissionregistration.k8s.io/v1` MutatingAdmissionPolicy API, and an existing `mount-s3` namespace; the installation fails without either.

A launch gives a member's session the project's configured version. A session receives the version at `/data` through a read-only claim. Reapplying a changed configuration restarts control, which removes sessions whose membership or version grant expired. The session namespace owns the static volume. Namespace deletion retires the claim and volume while the underlying objects remain in the project bucket. Projects without a mount grant use the catalog copy path. Batch tasks stage their declared inputs.

The chart loads the synthetic datasets in `files/datasets/`, and the cluster tests write further synthetic objects into the project buckets.
The platform is not set up for controlled, sensitive or identifiable data, and such data must not be loaded into it.

### Data Service

The data service serves the catalog of the projects' synthetic and open datasets.
Each entry of `projects[].datasets` names a dataset, its description, its creation time and its files, which the chart reads from `files/datasets/<dataset>/<file>`.
The chart computes the size and the SHA-256 checksum of each file, and the bootstrap Job `heartwood-data-bootstrap` writes the files into the project's bucket under `datasets/<dataset>/<file>`.
An object's DRS identifier is `<dataset>.<file>`, so a dataset identifier names one dataset on the whole platform.
The files in `files/datasets` are synthetic.
The bootstrap Job reads all dataset files from one ConfigMap, so together they may hold at most 768 KiB, and rendering fails above that.
Projects with datasets need `sessions.attemptStorageClass.provisioner`, whose StorageClass `heartwood-project-data` holds the project data volumes; rendering fails without it.

The service serves only HTTPS on port 8443, with a certificate that the platform CA signs for the names of its Service, like the control service.

| Request | Caller | Result |
|---|---|---|
| `GET /ga4gh/drs/v1/service-info` | Anyone who reaches the service | The GA4GH service information of the DRS 1.5 service |
| `GET /ga4gh/drs/v1/objects/{object_id}` | Heartwood gateway | The DRS object: name, size, SHA-256 checksum, media type, creation time and the access method `https` |
| `GET /ga4gh/drs/v1/objects/{object_id}/access/https` | Heartwood gateway | A URL that reads the object from versitygw |
| `POST /v1/volume-plans` | Control service | Every object of a project with its path in a project data volume, its checksum and a URL, and the digest of the volume's content |
| `/mcp`, MCP over streamable HTTP | Heartwood gateway | The read-only catalog tools `list_datasets`, `list_objects`, `resolve_object` and `get_operation` |

A Heartwood gateway sends a Keycloak access token that the project client obtained by token exchange for the audience `heartwood-data`, verified like the tokens of the control service.
The project comes from the token: an object of another project does not exist for the caller and receives HTTP 404, and a researcher who is not a member of the project receives HTTP 403.
The control service sends a projected service account token with the audience `heartwood-data`, which the data service verifies with a TokenReview, and names the researcher and the project.
The data service asks the control service's registry for the membership on every call of the DRS endpoints, and each catalog tool asks it for the launch context, which it refuses to a non-member, so a removed member is refused while their token is valid; when the control service is unavailable, the DRS endpoints answer HTTP 502 and the catalog tools answer with a tool error.
A volume plan names a researcher whose membership the control service checked under the session's lock during the launch, so the data service does not ask the control service back.

A URL is a presigned S3 request of the data service's versitygw account `heartwood-data`, signed for one object and the method `GET`.
It stays valid for 300 seconds, which covers starting the copy pod, plus one second for each MiB of the object, up to one hour.
The account reads the objects of every project bucket through the bucket policies of [Bucket Policies](#bucket-policies) and can neither write nor list.
Its key lives in the Secret `versitygw-data`; the root account of versitygw in `versitygw-root` is used by versitygw, by the hook Jobs that create the buckets and accounts, write the objects and set the bucket policies, and by an operator who publishes a mounted dataset version again after a restore, as [Restore Into a New Cluster](#restore-into-a-new-cluster) describes.

The catalog tools follow Heartwood's operation binding for research MCP servers.
Each takes `project_id` and `operation_id`, requires an exchanged token for `heartwood-data` of a project member, refuses a `project_id` other than the token's project, and returns a `heartwood.platform-operation-observation.v1` that names the launch context of the researcher's session, which the service reads from the control service.
`list_datasets` returns up to ten of the project's datasets from an offset on, fewer when their encoded text would exceed 8 KiB, in the observation's `result`, each with its name, the first 500 characters of its description and its number of objects, and the offset of the next datasets.
`list_objects` returns up to ten objects of one dataset from an offset on, each with its DRS identifier, size, checksum, media type and its path below `/data`, where workers read the project data volume, and the offset of the next objects.
The answers stay far below the gateway's limit on a tool result, which counts the observation twice, as structured content and as text.
`operation_id` must be a UUID, as the gateway sends it.
`resolve_object` returns the DRS object of one identifier with its path, and denies an identifier that names no object of the project, as `list_objects` denies a dataset the project does not have.
The service keeps each observation by researcher, project and operation identifier in a SQLite database on its volume: a repeated identifier with the same request returns the kept observation, and one with another request is refused.
`get_operation` reports a kept operation and records an identifier it has not seen as failed, so that identifier is refused afterwards.

The control service writes the catalog into each hosted gateway's deployment manifest as an `[[mcp_destinations]]` entry with the service identifier `heartwood-data`, the three selectable tools, `get_operation` as observation tool, a result limit of 32 KiB, the platform CA and the token exchange for `svc-data`.
A researcher adds it as a research service at `https://heartwood-data.<release namespace>.svc.cluster.local:8443/mcp`, reviews and selects its tools, and enables it; each call is then an outside operation with its own review and result release.
The control service answers the data service's request for a launch context with the context's identifier only.

### Project Data Volumes

At each launch the control service fills the session's project data volume with the objects of the researcher's project:

1. It asks the data service for the access plan of the researcher and project.
2. It applies the network policy `hw-project-data-copy-egress`, which lets pods with the label `heartwood.platform/role=project-data-copy` reach DNS and versitygw, and creates the volume claim `hw-project-volume-<digest>` with the StorageClass `heartwood-project-data`, named after the first 16 hexadecimal digits of the content digest.
3. It runs a copy Job in the session namespace with the platform services image, the platform CA certificate and the claim, and writes the plan into a Secret that the Job owns, so deleting the Job deletes the plan.
   The copy pod runs under the restricted Pod Security Standard without a service account token and without a credential of versitygw.
   It downloads each object over HTTPS, verifies its size and checksum, and writes it to `data/<dataset>/<file>` in the volume, readable by every user.
4. It deletes the Job and the Secret when the Job ends; a Job that a restart of the control service left behind is deleted with its Secret ten minutes after it ended.
   A failed Job is run again with a new plan and new URLs, up to three times, and then the launch fails.
   A copy fails when the object store does not hold an object of the catalog, so no volume is completed without it: the launch of a session that needs a new copy is refused, and a session that holds a complete volume of the same content launches without a copy.
   The Job `heartwood-data-bootstrap` writes every catalog object again at each installation and upgrade of the chart, after which the refused launch completes.
5. After a successful copy it adds the labels with which the OpenShell driver attaches the claim to the sandboxes of the workspace `research`, and deletes the session's claims of earlier content.

A launch with an unchanged catalog reuses the filled claim.
The claim carries the labels `heartwood.platform/session` and `heartwood.platform/project` and the annotation `heartwood.platform/content-sha256`.
`launch.json` names it in `project_data` with its UID, its content digest, the mount path `/data`, the sub-path `data` and the number of objects.
The gateway's deployment manifest declares it in `[worker.project_data]` with the project of the launch context, so the gateway mounts the volume's `data` directory read-only at `/data` in each worker and admission checks it; the default worker policy in `control.worker.policy` lists `/data` read-only.
A project without datasets has no project data volume.
Until they expire, the URLs of a plan are readable by the ServiceAccount `openshell-certgen` of the OpenShell certificate Job, which reads Secrets of the session namespace, and by cluster administrators.
The admission policy `heartwood-project-data-copy` keeps the label `heartwood.platform/role=project-data-copy`, which admits a pod to versitygw, to the pods that the Job controller creates for the control service's copy Jobs.

### Job Service

The job service, `python -m heartwood_platform.jobs`, runs batch tasks on the TES executor of each project and serves MCP tools that follow the operation profile of the [platform contract](../documentation/operate/platform-contract.md#platform-job-operations).
A Heartwood gateway calls them with a researcher's token exchanged for the audience `heartwood-jobs`, verified like the control service's tokens.
The project comes from the token's authorized party, and the service asks the control service for the launch context of the researcher's session in that project, with its own projected service account token.
A non-member, a member without a session, and a `project_id` other than the token's project are refused, and every observation carries the session's `project_context_id`.

| Tool | Annotations | Result |
|---|---|---|
| `describe_operations` | read-only | The operations, the permission each requires, and the GPU capability: available only to projects with a GPU entitlement |
| `propose_task` | read-only | A `heartwood.platform-operation-proposal.v1` document for `create_task` arguments: limits of CPU cores, memory, disk, duration and GPUs, the runtime profile of the price sheet, the data scope and the results location; nothing is submitted |
| `create_task` | side effects, idempotent | Submits one task per operation identifier and returns its observation |
| `get_task` | read-only | The observation of an operation; an identifier that the service never received is reported as failed and refused afterwards |
| `cancel_task` | side effects, destructive, idempotent | Cancels the queued or running task of `target_operation_id`, as an operation of its own that reports the TES state it observed |

A task runs one container image, which must be one of the task images that the platform lists by digest.
Its inputs are project objects by DRS identifier `<dataset>.<file>`, read below `/inputs`; its outputs are files below `/outputs`, written to `results/<operation>/<name>` in the project's bucket.
An identifier `<dataset>.<file>` names the object `datasets/<dataset>/<file>` of the project's bucket, where the data service stores the catalog's objects.
The service holds one object store account for each project and gives the executor only presigned URLs for single objects.
It checks that each input exists before it submits the task.
An input URL expires 360 seconds after the start deadline, and an output URL 360 seconds after the start deadline plus the task's run time limit, which covers the service's wait for the executor's report of an unscheduled task and its next refresh.
Task tags may not start with an underscore, which Funnel reads as instructions, or with `heartwood`; the service tags each task with `heartwood-operation` and its operation identifier.

An operation belongs to the researcher who sent it: another member of the project can neither observe nor cancel it.
A repeated operation identifier with the same arguments returns the existing task, and other arguments or another researcher are a conflict.
A request outside the project's entitlements or limits is recorded and reported as denied, and no task is created.
The limits include the GPUs of one task and the number of tasks that may wait or run at once.
A request with an image that the platform does not run, or with an input that the project does not hold, is denied in the same way.
An operation's observations carry the launch context that it was received in.
The platform does not select GPU types, so a request that names one is denied.
The service records each submission in its SQLite database before it reserves the budget and calls the executor.
It runs as one replica and serializes the operations of each project.
When the executor's reply is lost or is a server error, a repetition or the status finds the task by its operation tag and a creation time no earlier than 60 seconds before the record; a task that is not found within 120 seconds is reported as failed.
A client error from the executor is reported as failed at once.
At start and then every `reconcile_seconds`, 60 by default, the service lists each project's tasks that may still run and cancels those that no operation recorded, such as a task created around the service with the executor's credential, and those whose operation has ended.
A proposal whose description or data scope is longer than 8192 characters is refused, because the researcher reviews it in full.

| TES state | Status |
|---|---|
| `QUEUED`, `INITIALIZING` | queued |
| `RUNNING`, `PAUSED`, `CANCELING` | running |
| `COMPLETE` | completed |
| `EXECUTOR_ERROR`, `SYSTEM_ERROR`, `PREEMPTED` | failed |
| `CANCELED` | cancelled |
| `UNKNOWN` | unknown |

A reported state never moves back to an earlier one.
A task starts when its Funnel worker runs, and `jobs.startDeadlineSeconds`, 600 by default, bounds the wait for it, including the time to add a node to an autoscaled pool.
The worker pod requests no GPU, so on a new GPU node it starts once the node is ready; the executor, which requests the GPU, then waits for the node's GPU driver and device plugin, and that wait counts against the task's run time limit.
The Funnel server fails a task whose worker pod no node has taken for that long, measured from the pod's condition `PodScheduled=False`, with its `Kubernetes.Timeout` and the system log `worker pod scheduling timed out`, and the service reports that the task's worker could not be scheduled on any node before the start deadline, which also covers other causes of an unschedulable worker pod, such as a node selector that matches no pool, an untolerated taint or a workspace claim that cannot be bound.
The Funnel server checks only the worker's pod; the worker reports the task as running once it dispatches the executor, so an executor that never gets a GPU keeps the task running until the service cancels it at the run time limit, with that limit as the reason.
The service waits 60 seconds beyond the deadline for that report, four reconcile periods of the Funnel server, which reconciles every 15 seconds, and then cancels a task that has not started for another reason, reporting that it did not start within the deadline plus those 60 seconds.
It also cancels a task that runs longer than its run time limit, and reports each cancelled task as failed with the reason.
The cluster autoscaler's events, such as `NotTriggerScaleUp` or `FailedScaleUp`, do not reach the report, because neither the job service nor the Funnel server may read events.
A failure carries a fixed explanation: an exit code, a task that ran out of memory, a task killed with exit code 137 without an out-of-memory report, as when its pod is deleted or evicted, an input that could not be downloaded, an output that was not written, an image that could not be pulled, a task whose worker could not be scheduled, or a lost worker.
System logs and task output are not passed on, because system logs contain presigned URLs.

The service reserves a project's compute budget through the `JobBudgets` interface, for the task's hard limits at submission, and settles the reservation by its holder, `job/<project>/<operation>`, with the task's run time when the task ends.
The job service authenticates with its service account and reserves the full compute price of the task's run time limit before it submits the task to the executor.
Settlement sums the durations of individual TES attempts, excluding gaps between retries, and rounds the total up once to whole seconds.
The service saves attempt timestamps on each observation. A running observation supplies a missing start, and a later executor timestamp supersedes it.
A queued cancellation without a start incurs zero. If the task disappears, the service uses the time it observed the loss to close the last open attempt, and no later time than the task's start plus its run time limit.
The ledger charges those seconds at the unit price and seconds per pricing unit saved at admission, rounds the charge up to six decimal places, and releases the unused reservation.
The ledger records its denomination, including whether it is a currency or allocation unit. Restarting it requires a price sheet in that same denomination.
Repeated requests for the same operation preserve its original reservation or settlement.
The job service settles an identifier in the ledger before it reports it as never received.
At each reconciliation it reads the project's held reservations and settles those of operations that it has no record of, at no run time, and those of operations that it recorded as settled, with their recorded run time.
The ledger and the job records differ in this way only when they come from different times, as after a restore from a [scheduled backup](infrastructure/gke/README.md#scheduled-backups).

An incompatible jobs database or a ledger without a recorded denomination stops startup.
To retain access to existing work, use the compatible service version to finish active jobs and settle outstanding reservations.
Before starting fresh state, stop the services and preserve the jobs and control data volumes together, including their SQLite journals. Use separate volumes for a fresh installation.

The control service writes the job service into each hosted gateway's deployment manifest as an `[[mcp_destinations]]` entry with the service identifier `heartwood-jobs`, the selectable tools `create_task` and `cancel_task`, `get_task` as observation tool, the operation profile of `describe_operations`, `propose_task` and `cancel_task`, a call time limit of 60 seconds, the platform CA and the token exchange for `svc-jobs`.
A researcher adds it as a research service at `https://heartwood-jobs.<release namespace>.svc.cluster.local:8443/mcp` and enables its tools; the gateway then shows each submission and cancellation of a worker as a proposal from `propose_task`, submits it after the researcher approves it, observes it with `get_task`, and releases its result to the worker after a further review.

The executor is reached only through the `TesExecutor` interface, with five operations: service information, create, get, list and cancel.
The deployed implementation calls a TES 1.1 HTTP API over HTTPS with a CA file and a Basic credential, and sends the colon of `:cancel` encoded.

### Job Executors

The chart value `jobs.executor` selects the executor of the job service; `funnel`, the only value, installs one Funnel server for each project, from `images.funnel`, in the namespace `hw-jobs-<project>`.
The network policies and the admission policy select pods by the role labels `heartwood.platform/role` `funnel-server`, `funnel-worker` and `funnel-executor`.

| Object in `hw-jobs-<project>` | Content |
|---|---|
| Namespace | Pod Security `restricted`, the label `heartwood.platform/jobs` |
| ResourceQuota `jobs` | `jobs.quota` |
| Deployment `funnel-server` | UID 65532, read-only root filesystem, BoltDB on the claim `funnel-db`, TLS on both ports with the certificate `funnel-server-tls` that the platform CA signs for the Service's names |
| Secret `funnel-server-config` | The server's configuration, with the job service's password as the only Basic user, `TaskAccess: OwnerOrAdmin`, `Server.WorkerCredentialKeyFile` and only the HTTP storage backend |
| Secret `funnel-worker-key` | The key from which the server derives each task's worker credential |
| ConfigMap `funnel-worker-config` | The worker's configuration: the server's gRPC address, the platform CA and the credential file that the task's Secret provides; it holds no credential. Workers move the files of their tasks with presigned URLs over HTTPS and trust the platform CA alone (`SSL_CERT_FILE`) |
| ServiceAccounts | `funnel-server` and `funnel-worker` with a token, `funnel-executor` without |
| Role `funnel-server` | `jobs` `create, list, get, delete`; `persistentvolumeclaims` `create`; `pods` `get, list`; `secrets` `create, delete` |
| Role `funnel-worker` | `jobs` `create`; `pods` `watch`; `pods/log` `get` |
| NetworkPolicies | Default deny of ingress and egress; the server receives port 9090 from workers and port 8000 from the job service, and reaches DNS and the API server; workers reach the server's port 9090, the object store, DNS and the API server; executor pods reach nothing |

For each task, the server creates the worker Job from `files/funnel/worker-job.yaml`, the workspace claim `<task>-workspace` and the Secret `funnel-worker-credential-<task>`, which only that worker Job mounts.
The worker creates the executor Job from `files/funnel/executor-job.yaml`: the task image as the only container, as `funnel-executor` without a token, with `hostUsers: false`, the task's CPU and memory as requests and limits, and the workspace claim.
Funnel sets the executor container's `nvidia.com/gpu` request and limit to the GPU count admitted by the job service.
For a positive count in a GPU-entitled project, the worker and executor templates add the toleration for `nvidia.com/gpu=present:NoSchedule` and the node selector `gpu.nodeSelector`, which `values-gke.yaml` sets to the accelerator label of the NVIDIA L4 node pool.
Funnel passes the validated GPU count to both templates.
CPU tasks receive no GPU toleration and no node selector.
The worker and the executor of a task share its ReadWriteOnce workspace claim, so the executor template requires the node of the task's worker pod through a pod affinity on its role and task labels.
A GPU task therefore runs on one GPU node, and a CPU task on one node without the GPU taint.
An executor that does not fit on its worker's node waits for that node; the cluster autoscaler cannot help, because a new node does not satisfy the affinity.
The kind platform stage covers this placement with a simulated GPU node; with the GKE profile of the cluster tests, the same tests select the nodes of the installed `gpu.nodeSelector`, see [Cluster Tests on GKE](#cluster-tests-on-gke).
Worker and executor run as root in their own user namespaces, without capabilities and without privilege escalation; the server runs as a non-root user.

The ValidatingAdmissionPolicy `heartwood-funnel-worker-jobs` applies to the Jobs that a `funnel-worker` ServiceAccount creates in a jobs namespace.
A worker's token is bound to its pod, whose name is its task identifier with a suffix, and a Job of that worker must:

- carry exactly the executor labels of that task, apart from the selector labels that the API server adds to its pod template, a name `<task>-<index>`, and no selector of its own;
- run as `funnel-executor` without a ServiceAccount token, in a user namespace;
- mount only the claim `<task>-workspace` of that task, and no other volume;
- have one container, no init or ephemeral containers, no pull secrets, no environment from Secrets or ConfigMaps, and no node, scheduling, runtime class, proc mount or host name of its own;
- require the node of the task's worker pod through exactly one pod affinity term on the labels `heartwood.platform/role: funnel-worker` and `heartwood.platform/task: <task>` with the topology key `kubernetes.io/hostname`, and no other affinity;
- tolerate nothing and select no node, except that a Job whose container requests GPUs in the namespace of a project with the GPU entitlement, labeled `heartwood.platform/gpu: "true"`, may tolerate exactly the GPU nodes' taint `nvidia.com/gpu=present:NoSchedule`, with the operator `Exists`, or `Equal` and the value `present`, and may select nodes by exactly `gpu.nodeSelector`.

The chart's schema restricts the keys and values of `gpu.nodeSelector` to label syntax, because the policy compares the selector with them.

A worker cannot change a Job, and each Job runs one pod once, without a pod failure policy and without a restart policy or restart rules of its container.
The quota bounds the number of Jobs in the namespace and allows GPUs only to a project with the GPU entitlement.
A worker can read the logs of every pod in its namespace, including the executor logs of other tasks of the same project.
A session namespace that the control service creates may not carry the jobs label.
The job service holds the Secret `heartwood-jobs-executors` with its password at each project's server, and `heartwood-jobs-store` with its account `hw-jobs-<project>` at the object store.
The hook Job `heartwood-jobs-store` creates these accounts, and each account reads its project bucket's objects and writes below `results/` through the bucket policies of [Bucket Policies](#bucket-policies).
The job service runs as one replica with its records on the claim `data-heartwood-jobs-0` and its certificate `heartwood-jobs-tls`; gateways in the sessions namespace reach it on port 8443.
It reaches Keycloak for the keys of researchers' tokens, the control service with a projected token of the audience `heartwood-control`, the project servers, and the object store.

### Bucket Policies

versitygw keeps one policy for each bucket, and writing a policy replaces the previous one.
So one hook Job, `heartwood-bucket-policies`, writes the policy of each project bucket with the statements of every account that reaches it, after the hooks that create the accounts.
In each bucket `hw-project-<project>`, the data service's account reads every object, and the project's job account `hw-jobs-<project>` reads every object and writes below `results/`.
The ConfigMap `heartwood-bucket-policies` holds these grants, and `heartwood_platform.common.bucket_policies` writes them with the root account over HTTPS.
No other Job writes a bucket policy.

### Session Namespaces

At each launch the control service brings the namespace `hw-s-<session>` to the same state, and every step can be repeated:

1. It creates the namespace with the labels `heartwood.platform/session` and `pod-security.kubernetes.io/enforce=restricted`, or reuses a namespace that carries them and `pod-security.kubernetes.io/enforce-version=latest`.
2. It binds `heartwood-session-control` to itself there, and applies the ResourceQuota and LimitRange from `sessions.quota`, `sessions.containerDefaults` and `sessions.containerDefaultRequests`.
   It also applies the ServiceAccount `hw-staging` without a mounted token, for the staging pods of the Heartwood gateway, and the ConfigMap `platform-ca` with the platform CA certificate.
3. It applies the network policies: no ingress and no egress by default; ingress to the OpenShell gateway on port 8080 from the supervisors of its sandboxes, from pods in `heartwood-sessions` that carry the session label and from the control service; egress of the OpenShell gateway and its certificate Job to DNS and to the Kubernetes API server.
4. It creates the Secret `openshell-kek` with a new 32-byte key, unless the session has one. OpenShell encrypts the provider credentials of the session with it.
5. It binds the other fixed ClusterRoles with RoleBindings and writes the OpenShell objects, with the namespace and `images.openshellGateway` in place of the placeholders, and `images.openshellRepository`, when set, in place of the repository of the supervisor and sandbox runtime images; it applies them with server-side apply, except the certificate Job, which it creates only when it is absent because the pod template of a Job cannot change.
6. It sets the subjects of `heartwood-openshell-node-reader` to the OpenShell ServiceAccounts of all sessions in the registry whose removal has not begun.
7. It creates the ServiceAccount `hw-gw-<session>` in `heartwood-sessions` and waits until the OpenShell gateway is ready.
8. It gives the session its keys of the model route, see [Model Route](#model-route), and replaces the Secret `hw-gw-<session>`.

The Secret `hw-gw-<session>` holds the gateway's deployment manifest `deployment.toml`, a `kubeconfig` for the session namespace that authenticates with the pod's ServiceAccount token, the worker policy `worker-policy.json`, the launch context `launch-context.json`, `launch.json`, the secret of the project client, the OpenShell client certificate, key and CA certificate, the platform CA certificate `platform-ca.crt`, the deployment's actor key `actor-key`, the session's discovery key `model-discovery-key`, the gateway's serving key and certificate `gateway-tls.key` and `gateway-tls.crt`, and `activity-ca.crt`, the authority of the control service's client certificate, which the activity listener trusts.
`launch.json` names the session, the launch context, the namespace with its UID, the UID of `kube-system`, the gateway ServiceAccount and the OpenShell endpoint, and carries no credential.

Deleting the session removes the session's subject from `heartwood-openshell-node-reader`, the ServiceAccount and Secret `hw-gw-<session>`, and the namespace with everything in it.

The API server addresses of the egress policy come from `sessions.apiServer`.
When that list is empty, Helm reads the address of the Service `kubernetes` and its endpoints from the cluster at installation, and rendering without a cluster fails.
The addresses are written at installation and at each upgrade.
A launch and a deletion of the same researcher and project run one after the other.
The certificates and the key of a session do not rotate while the session exists.
The control service reads the pods of every session namespace.

### Gateway Pods

Each gateway serves HTTPS on port 8888 with its own certificate.
A gateway pod has the host name `hw-gw-<session>` under the headless Service `hw-gateways` in `heartwood-sessions`, and the Gateway data plane and the control service reach it as `hw-gw-<session>.hw-gateways.heartwood-sessions.svc`.
At each start, an init container of the control service creates an issuing CA that the platform CA signs, valid for at most 825 days and no longer than the platform CA.
Its name constraints permit only DNS names under `hw-gateways.heartwood-sessions.svc` and `hw-gateways.heartwood-sessions.svc.cluster.local` and no IP address, and its extended key usage permits only server certificates, so TLS clients reject a certificate that it signs for another name or as a client certificate.
Only that init container mounts the key of the platform CA; it writes the issuing CA into a memory volume of the control service's pod, and a restart of the control service creates a new one.
At each launch of a session, the control service signs a new key and certificate for the gateway's two names, valid for 30 days, and writes them with the issuing CA's certificate into the session's Secret, so a relaunch replaces them.
The maximum duration of [Hosted Gateways](#hosted-gateways) stops a gateway while its certificate is valid.

The control service starts the gateway pod in `heartwood-sessions` with the ServiceAccount `hw-gw-<session>`, the session label, the volume claim `hw-home-<session>` and the hosted gateway image.
The init container runs `heartwood-hosted-configure`, which copies the Secret `hw-gw-<session>` into a memory volume with owner-only files, registers the session's OpenShell gateway with its client certificate, and creates the research and state directories on the claim.
The gateway mounts the copies read-only at `/etc/heartwood/deployment` and the registration at `/etc/heartwood/native` from the memory volume, and the research and state directories at `/research` and `/var/lib/heartwood` from the claim; the admission policy `heartwood-control-gateways` checks these mounts.
The gateway serves `heartwood gateway serve` with `identity-proxy` ingress at the root of its session host, and accepts proxied requests only from `control.gateways.trustedProxySources`.
The gateway's deployment manifest binds the subject itself, which the gateway compares with the subject of each token.
The gateway records an actor derived from the issuer and the subject under the deployment's actor key, as [Researcher Identity](../documentation/operate/security.md#researcher-identity) describes.
Helm generates that key at the first installation into the Secret `heartwood-actor-key`, keeps it on upgrades and leaves it in place on `helm uninstall`; a render without cluster access, such as `helm template`, generates a new value.
The control service reads the key when it starts and copies it into each gateway's Secret as `actor-key`.
Back up the Secret with the deployment's other credentials: a lost or replaced key gives every researcher new actors that nothing links to earlier records.
After replacing the key, restart the control service; a gateway keeps recording under the earlier key until its next stop and launch, which writes the new key into its Secret.

The control service writes the gateway's deployment manifest into the Secret: the identity of the researcher and the project client, the worker on the Kubernetes driver in the session namespace, the model route, and the control service as the `[planning]` service.
The `[identity]` table carries `control.sessionCheckSeconds`, 30 by default and 5 in `values-kind.yaml`, the interval at which the gateway asks Keycloak whether its browser sign-ins still hold, as [Sign-In Checks](../documentation/operate/security.md#sign-in-checks) describes.
`control.worker` sets the worker image and its sandbox policy, and `control.modelRoute` the model route of the worker, see [Model Route](#model-route).
The OpenShell gateway admits a worker with the digest of its effective policy, which covers the endpoint of the route's provider and the identity of the provider in the session's OpenShell gateway.
At each start of the gateway pod, the init container runs `heartwood-hosted-policy`: it creates a sandbox with the worker image, the policy and the provider, writes the digest of its admission into the manifest's `[worker]` table and removes the sandbox, so the gateway admits only workers of that policy.
The digest is learned from the session's own OpenShell gateway, which is trusted for the session: the check then shows that every worker runs with the effective policy of the probe, and the policy file is checked against the manifest's `policy_file_sha256` first.

A stopped session keeps its volume claim, its namespace and its OpenShell gateway, and the next launch runs the same session; the researcher signs in again, because tokens live in the gateway's memory only.

`heartwood-sessions` enforces the restricted Pod Security Standard.

### Recovery and Client Secret Rotation

A session's state lives on its volume claim and in the control service's registry, so a gateway pod that fails and a control service that restarts leave it intact.
At its start the control service applies the Service and route of every running gateway again without touching its pod, so a running gateway keeps serving across the restart.
The service stops a failed gateway pod at its next check, and the researcher launches the session again and signs in again.

The client secret of a project is rotated through the control service by a platform operator, whose ServiceAccount `heartwood-operator` has no Kubernetes rights.
`control.operatorCallers` lists the accounts that may rotate; no other caller may.
`POST /v1/projects/<project>/client-secret` replaces the secret in Keycloak, which then refuses the previous one, and writes the new secret into the Secret `hw-gw-<session>` of every session of a current member of the project.
It answers with the rewritten sessions and with the sessions it could not prepare, whose Secrets keep the previous secret until the next launch of their session writes them again.
A project without a client, because nobody has launched in it yet, has nothing to rotate and receives HTTP 409.
A former member's session keeps the previous secret, which Keycloak refuses.
A running gateway keeps the tokens it exchanged before the rotation until they expire; afterwards its exchanges fail, and the researcher's sign-in ends when the gateway can no longer refresh it, until its next stop and launch.
Deleting the gateway pods of the listed sessions ends them at once.

```bash
token="$(kubectl --namespace heartwood-platform create token heartwood-operator --audience heartwood-control)"
kubectl --namespace heartwood-platform get configmap platform-ca --output 'jsonpath={.data.ca\.crt}' > platform-ca.crt
kubectl --namespace heartwood-platform port-forward statefulset/heartwood-control 8443:8443 &
sleep 3
curl --cacert platform-ca.crt --resolve heartwood-control:8443:127.0.0.1 --request POST \
  --header @<(printf 'Authorization: Bearer %s' "${token}") https://heartwood-control:8443/v1/projects/demo/client-secret
kill %1
```

The control service logs which operator account rotated which project.

Attempt keys are generated for each worker attempt, so a new attempt never reuses the key of an earlier one.

### Suspension

Every node of the cluster can be removed while the cluster, its persistent volumes and its Kubernetes objects stay, for example to stop the cost of compute between uses.
On GKE, [`gke_deployment.py suspend` and `resume`](infrastructure/gke/README.md#suspend-and-resume) remove the nodes and add them again, and the [spend limit](infrastructure/gke/README.md#spend-limit) removes them when the project's budget is reached.
When nodes return, the platform's services start on their volumes, and the control service applies the Service and route of every running gateway again.

What the volumes hold stays:

| Store | Content |
|---|---|
| Control service database | Projects, members, administrators, allocations, reservations and the spent budgets they make up, invitations, requests, session model keys and the operation journal |
| Data and job service databases | Catalog operations, and job records with their settlement |
| PostgreSQL | The Keycloak realm with its users, clients and signing keys, and the LiteLLM virtual keys with their spend |
| Object store | The project buckets with their datasets, results and object metadata |
| Session home volumes | Each session's journal, audit log, OpenHands state and research files |

What runs and what the nodes hold themselves is lost:

- an agent turn in progress, and the workspace of the session's worker, which lives in the worker's container;
- a batch or GPU task in progress;
- memory volumes, such as the sign-ins of the gateways, which the researcher repeats;
- the weights of the [local model](#local-model), which `llama-server` downloads again at its start.

A gateway pod has no controller, so a gateway whose node is removed is gone and its session reads as `stopped`, and a gateway on a node that returns, as the nodes of the kind cluster do, starts again on it.
At its next start the gateway revokes the worker that the removal ended, and the conversation whose turn was running shows the session as failed, the approved actions of the turn with an unknown outcome, and the notice that a new worker cannot take over; it never sends such an action again.
The researcher continues in a new conversation of the same session, which starts a new worker, or stops or deletes the session.
A task whose pods were lost ends as `failed` once its Funnel server runs again and observes the loss, or at the latest at its run time limit, and the job service settles its reservation for the run time that Funnel recorded.
`tests/cluster/test_suspend_resume.py` checks this behavior; on kind it deletes the pods that ran before the nodes returned, so the gateway is gone as on GKE, and on GKE it removes and adds the nodes with the deployment tool's commands, as [Cluster Tests on GKE](#cluster-tests-on-gke) describes.

### Restore Into a New Cluster

A suspension keeps the cluster and its volumes.
When the cluster itself is gone, the state above returns only from a backup that lies outside the cluster.
The chart and the services hold no backup of their own: the backup service of the cluster's platform takes it, and on GKE the deployment tool uses Backup for GKE, as [Backup and Restore](infrastructure/gke/README.md#backup-and-restore) describes.

A restore brings back the volume claims of `heartwood-platform` and `heartwood-sessions` with their volumes, the Secrets of `heartwood-platform` except Helm's release records and the public certificate, and the ConfigMap `keycloak-realm`, into a cluster that has the [cluster prerequisites](#cluster-prerequisites) and no release.
`tools/platform_backup.py` holds this selection and the order in which the platform's writers stop for a backup that is exact across the stores; it contains no cloud-specific code.
The chart is installed afterwards.
It finds every restored Secret and keeps its value, so the generated credentials match the restored databases, and the stateful sets take the restored claims by name.
The chart refuses the installation when its issuer differs from the one that the Secret `heartwood-researcher-ids` records, because the researcher identifiers follow from the issuer, and when its realm file differs from the restored one in the settings that Keycloak imported.
PostgreSQL starts on the restored data directory, so its image must be the one that the Secret `postgresql` records; a deployment tool compares it before the installation.
The data catalog is part of the chart values, and the Job `heartwood-data-bootstrap` writes every catalog object into the project buckets at each installation and upgrade, so a restored object store that lacks one receives it.
The chart does not write the versions of [mounted datasets](#permitted-data).
A session mounts a version as the store holds it, also a session that is launched after the restore and before the version is published again.
The installation's policy writer seals each mounted version against writes and deletions before it can be published again, so only the store's root account, from the Secret `versitygw-root`, or an account with the admin role writes below a sealed version, because versitygw at the pinned version evaluates no bucket policy for either; the chart creates its other accounts with the user role.
After a restore, publish and verify a version again with that account when the backup may not hold all of it; on GKE, `deploy --restore` names the projects that mount a version.

The control service then loads the registry and the ledger from its database, applies the projects of the values as at an upgrade, and finds no gateway to keep.
Every session reads as `stopped`.
A launch creates the session's namespace again and finds its home volume; the session's new OpenShell gateway has no provider, so the control service replaces the worker key and carries the spending of the earlier key, as [Model Route](#model-route) describes.
An exact backup stops the session gateways first, and the gateway of a turn that runs revokes its worker before it ends; `tools/platform_backup.py` then reads the journals on the volume of every session gateway and stops the backup when one does not end with its worker revoked.
After a backup that did not stop the gateways, such as a scheduled one, a restored journal can end with a worker attempt that ran in the earlier cluster.
The restore therefore writes the ConfigMap `heartwood-restore` into the new cluster, which holds no session namespace yet, with the backup's name and the time it completed; nothing else writes it, the control service may only read it, and a restore does not bring it back.
The control service passes it to each gateway as the manifest's [`[worker.control_plane_removal]` statement](../documentation/architecture/system.md#worker-attempt-ownership), and the gateway records the revocation of each such attempt prepared until that time, with the outcome `control-plane-removed`.
Either way, the restored journal shows a turn that ran at the backup as interrupted.
The job service finds no task of a job that ran at the backup in the new executor, ends the job as `failed` and settles its reservation for the time until it observed the loss, at most the run time limit.

### Restore Stage

`tests/cluster/test_restore.py` checks this behavior in two phases.
The seed phase, `--restore-phase seed`, starts a turn with a running approved command and model spending, a running batch job and a session that it stops, and writes the state of every store and of the stopped session's home volume to the file of `--restore-record`.
The verify phase, `--restore-phase verify`, runs against the new cluster and checks the stores, the claims, the home volume, sign-in, the launch of both sessions, the worker key that carries the earlier spending, the interrupted turn whose approved action is not sent again, and the failed job with its settled reservation.

On kind no backup service exists, so the restore stage of the [Kubernetes Qualification workflow](../.github/workflows/kubernetes-qualification.yml) copies the state with `tests/cluster/volume_copy.py` between the phases.
The tool is test harness only and no backup of the platform.
`save` stops the writers, including the check of the gateways' journals, and writes the selected objects and the files of each selected claim to a directory, which then holds the platform's Secrets and data in the clear; `restore` puts them into a new cluster before the chart is installed, compares the digest of every file and writes the ConfigMap `heartwood-restore`.
The workflow deletes the cluster with `kind delete cluster`, which keeps the cluster's registry, and `create-cluster.sh` uses that registry again.

### Model Route

Workers reach models only through LiteLLM, which the chart installs with `images.litellm`, the platform proxy image pinned by digest.
LiteLLM serves only HTTPS on port 4000, with a certificate that the platform CA signs for the names of its Service, and keeps its keys in its own PostgreSQL database.
It runs as one replica, because it counts the spending of keys in memory before it records it.
Its administration interface is off, and only the control service holds its master key, which Helm generates into the Secret `litellm`.

`inference.models` lists the route's models and has no default.
Each model's `name` is the model name that LiteLLM offers and the runtime profile of `syntheticPrices` that prices its input and output tokens; LiteLLM records the cost of each request from these prices.
`litellmParams` are the model's LiteLLM parameters, and `apiKeySecret` names a Secret key that LiteLLM sends to the model as its API key.
`maxInputTokens` and `maxOutputTokens` are the largest input and output of one request that the model accepts, and `supportsToolCalls` declares tool support to the gateways.
LiteLLM does not enforce these limits, so they must not be lower than the limits the model itself enforces.
LiteLLM trusts the platform CA alone for the models it calls.

A hosted model, such as one on Vertex AI or Amazon Bedrock, is a model of the route with the LiteLLM parameters of its provider, the provider's credentials from a Secret through `inference.environment`, and `inference.trustPublicRoots`, with which LiteLLM also trusts the public roots of its image:

```yaml
inference:
  trustPublicRoots: true
  environment:
    - name: VERTEX_CREDENTIALS
      secretKeyRef: {name: vertex-credentials, key: credentials.json}
    - name: AWS_ACCESS_KEY_ID
      secretKeyRef: {name: bedrock-credentials, key: access-key-id}
    - name: AWS_SECRET_ACCESS_KEY
      secretKeyRef: {name: bedrock-credentials, key: secret-access-key}
  models:
    - name: hosted-gemini
      maxInputTokens: 131072
      maxOutputTokens: 8192
      supportsToolCalls: true
      litellmParams:
        model: vertex_ai/gemini-2.5-pro
        vertex_project: example-project
        vertex_location: us-central1
        vertex_credentials: os.environ/VERTEX_CREDENTIALS
    - name: hosted-claude
      maxInputTokens: 200000
      maxOutputTokens: 8192
      supportsToolCalls: true
      litellmParams:
        model: bedrock/anthropic.claude-3-5-sonnet-20240620-v1:0
        aws_region_name: us-east-1
```

Each name needs input and output token prices in `syntheticPrices`, and LiteLLM needs egress to the provider's endpoints.
The models of a deployment and their data handling are the operator's choice; the route records their declared data handling in `control.modelRoute.dataHandling`.

At its first launch a session gets one virtual key for its workers.
The key lists the route's models and only the routes `/v1/chat/completions` and `/v1/models`, so it cannot read other keys, the models' addresses or their health.
Its budget is the session's reservation minus the largest cost of one request to any model of the route, because LiteLLM checks a key's spending before each request and the last admitted request can end above the budget.
The key allows one request at a time.
LiteLLM also admits a worker request only while the key's recorded spending, its charges not yet recorded and the largest cost that its open requests can still be charged stay below that budget, so the requests of a session end within its reservation.
This holds while each request's reported usage stays within its model's `maxInputTokens` and `maxOutputTokens`.
LiteLLM accepts only the request fields that the Heartwood worker sends and a few sampling fields, refuses a query string and every `x-litellm-` header except the conversation's `x-litellm-session-id`, gives a worker request without an output limit the model's `maxOutputTokens`, and refuses with HTTP 400 one that asks for more, for more than one choice, or sets another field such as `extra_body`; the input limit rests on the provider's context window.
Prices that apply other rates to the same tokens, such as cache writes, service tiers or per-call tool fees, and reasoning tokens that a provider bills outside the output limit can also take a request above its declared worst case.
A session whose project has no more than that cost available is refused.
The control service creates the provider `control.modelRoute.provider` in the workspace `research` of the session's OpenShell gateway with the key, through the pinned OpenShell command-line tool in the platform services image, and records the key’s SHA-256 hash with the provider ID and resource version. On relaunch it verifies the recorded binding and the profile workspace before repairing a changed route profile.
The provider's profile allows the key only in `POST` requests to LiteLLM's chat completions endpoint from `control.modelRoute.binaries` of the worker image; a worker that attaches the provider sees a placeholder in `control.modelRoute.placeholderEnv`.
OpenShell identifies a program by the path that its links resolve to, so `control.modelRoute.binaries` names the worker image's interpreter by that path, which depends on the architecture; `deploy/qualify-kubernetes-worker.py images` reports it as `worker_interpreter`, and the [Kubernetes Qualification workflow](../.github/workflows/kubernetes-qualification.yml) installs the chart with it.
The value has no default, and the chart refuses to render without it, or with the stand-in program `/agnhost` of `values-kind.yaml` together with another `control.worker.image`.
Each launch also gives the session a new discovery key, which may only list the route's models; the previous key stays valid for a gateway started before the launch, and the key before it is deleted.
The gateway lists models with it through the model connection `control.modelRoute.profileId` of its manifest, trusting the platform CA alone, and the manifest declares each model's limits and tool support.
At a later launch the worker key keeps its budget and gets the route's current models, so a model removed from `inference.models` is refused from then on; a session whose OpenShell gateway lost the provider gets a rotated key.
Only the gateway's answer that the provider is not found counts as a lost provider.
While the tool cannot connect to the session's OpenShell gateway, as right after the gateway starts or restarts, the control service repeats the request with pauses that grow from half a second to eight seconds, for at most 60 seconds; a gateway it cannot reach in that time, or any other failure of the lookup, fails the launch with HTTP 502 and leaves the session's key unchanged.

LiteLLM refuses a request beyond a key's budget with HTTP 422 and the error type `budget_exceeded`, and a model outside the key's list with HTTP 403 and the error type `key_model_access_denied`.

Deleting a session closes worker-key admission. LiteLLM reports final spending after the ledger records the outcome of every admitted request. The control service adds spending from earlier keys and deletes the keys.
Completing accounting for a worker chat response requires provider-reported input and output token counts and a known price. LiteLLM records partial charges while the outcome is unresolved.
A request that ends without this evidence, such as a stream that ends without usage, a lost response or a client that disconnects, is charged the largest cost of one request to its model, from the model's `maxInputTokens` and `maxOutputTokens` and their prices, less what its partial charges already recorded.
LiteLLM records this estimated charge when the request's response ends and nothing can still report its outcome, or 30 seconds after the response ends when a scheduled report has not arrived.
The charge closes the request, so a report that arrives later is refused and the request is charged once.
A client's retry is a request of its own, so each retried attempt that ends without usage is charged its own remaining worst case, and the key's budget bounds the total.
Near the budget, one request of the key waits up to 35 seconds for an earlier request's open outcome.
A request beyond the budget is refused with HTTP 422 and the error type `budget_exceeded`; another waiting request, or one whose earlier request is still open after the wait, is refused with HTTP 429 and `Retry-After: 5`.
A database that stalls for more than 30 seconds after a response can turn a completed request into a worst-case charge, since the scheduled report then arrives after the estimate.
At its start LiteLLM charges every request that a stopped proxy left open the same way.
This relies on the single LiteLLM replica that the chart runs and replaces only after it stopped; two overlapping proxies would charge each other's running requests their worst case, which over-charges and never charges twice.
`inference.requestTimeoutSeconds`, 600 by default, bounds each worker request from its admission to the last byte of its response; LiteLLM ends a request that reaches it, and also uses the value as the timeout of its model calls.
`inference.connectTimeoutSeconds`, 10 by default, bounds how long one attempt of LiteLLM may take to obtain a connection, apart from the request timeout; the chart refuses a value that is not below `inference.requestTimeoutSeconds`.
It covers the name resolution, which the image's C library gives 5 seconds per query, every address of the host, the TLS handshake, and the wait for a free connection of LiteLLM's pool of 500 connections per host and 1000 in all; a call that waits longer than the bound for a free connection fails as a failed request.
An attempt that reaches it fails as a refused connection does, with the same LiteLLM error and HTTP status, which is 500 for the `openai` provider and can be another 5xx status for others, such as 503 for some Bedrock calls; LiteLLM's router makes up to three attempts by default, with a short wait between them, so a request to a model backend whose network drops connection attempts fails after about three times the bound instead of three times the request timeout.
An established connection keeps the request timeout for the answer.
The platform's LiteLLM image applies the bound in LiteLLM's aiohttp transport, so it bounds every call through that transport, not only those to model backends.
The image build fails unless every chat completions rule of LiteLLM's Rust bridge catalog is Python only, so chat completions stay on LiteLLM's Python path, which carries the bound.
The transport carries the model calls of the LiteLLM providers `openai`, `hosted_vllm`, `anthropic`, `bedrock`, `gemini` and `vertex_ai`; of `vertex_ai`, only the models that LiteLLM serves over HTTP, the Gemini and partner models, while legacy models such as `chat-bison` use Google's SDK over gRPC.
The proxy at its start resolves each model's provider and Vertex AI route as LiteLLM does and refuses a model outside these, such as one of `aiohttp_openai`, which opens its own connections; this check is the authoritative one.
The chart refuses a model whose provider, the prefix of its `model` parameter or its `custom_llm_provider`, is not one of these providers, and cannot tell the Vertex AI routes apart.
The exchange of credentials, by google-auth for `vertex_ai` and by botocore for `bedrock` with a role or web identity, uses the timeouts of those libraries, such as google-auth's 120 seconds.
The proxy also refuses to start without the value or with another transport.
The control service waits up to `inference.settleWaitSeconds` for the outcomes. If one is still unresolved, the session remains closed to new launches, the reservation stays held, and a repeated deletion settles it once the outcome is recorded.
The recorded amount can exceed the key's budget by up to one request.
A worker key that the proxy does not have cannot be measured, as when the proxy's database was restored from an earlier backup than the control service's.
The control service fences such a key, so it cannot be created later, and records its whole budget as estimated spending; a launch then gives the session a key with nothing left to spend, and a deletion settles the reservation.
The settled reservation records the estimated part of the amount, and `get_budgets` states it with the project's spent amount.

A platform operator rotates the worker key of a session with `POST /v1/researchers/{researcher}/projects/{project}/model-key`, accepted only from `control.operatorCallers`.
The control service drains the old key as it does during deletion, creates a key with the remaining budget, and replaces the provider's credential at the verified provider and profile revisions.
It records the new binding before deleting the old key and rewriting the gateway Secret. A retry can replay the same mutation while the gateway retains its receipt.
A worker attached to the old key fails at its next request, and the next worker uses the new key.

### Local Model

`inference.localModel` serves a model on the cluster's CPUs with `llama-server` from `images.modelRuntime`, the `runtime-image` stage of `images/Dockerfile`, which has no default.
The image holds no weights: an init container downloads `inference.localModel.model.url` over HTTPS at each start, up to `inference.localModel.model.maxBytes`, and checks its SHA-256 digest against `inference.localModel.model.sha256`.
`llama-server` serves HTTPS on port 8443 with a certificate that the platform CA signs for the names of its Service, and LiteLLM verifies it against the platform CA, so a server without that certificate receives no request.
It requires the API key that Helm generates into the Secret `llama-server`, read with `--api-key-file`, and only LiteLLM receives the key; it runs with `--no-webui`.
Its health and model list answer without the key, so the network policy admits only LiteLLM.
The model is a model of the route, listed in `inference.models` with the name `inference.localModel.alias`, `api_base` `https://llama-server.<namespace>.svc.cluster.local:8443/v1` and `apiKeySecret` `{name: llama-server, key: api-key}`.
When the runtime is not running, LiteLLM answers the model's requests with an error.

`values-kind.yaml` serves the TinyGemma test model for local route and outage tests with a 32,768-token runtime context, a 28,672-token input limit, and a 64-token reply limit.

### Network Policies

The namespaces `heartwood-platform` and `heartwood-sessions` deny ingress by default, and each namespace `hw-jobs-<project>` denies ingress and egress apart from the allowances in [Job Executors](#job-executors).
PostgreSQL accepts connections from Keycloak and LiteLLM.
Keycloak accepts connections from `heartwood-sessions`, from the control service, from the job service and from its bootstrap Job.
The control service accepts connections from `heartwood-sessions`, from the job service and from the console.
LiteLLM accepts connections on port 4000 from the control service, from the supervisors of session sandboxes and from the gateway pods in `heartwood-sessions`, and the synthetic model and `llama-server` accept connections from LiteLLM.
versitygw accepts connections from its bootstrap Job, from the hook Jobs `heartwood-jobs-store` and `heartwood-bucket-policies`, from the data bootstrap Job, from the job service, from Funnel workers in namespaces with the label `heartwood.platform/jobs` and from pods with the label `heartwood.platform/role=project-data-copy` in session namespaces.
Keycloak also accepts connections from the data service and the console.
The data service accepts connections from `heartwood-sessions` and from the control service, and the control service also accepts connections from the data service.
The policy `heartwood-jobs` lets the job service accept connections on port 8443 from `heartwood-sessions` only.
A gateway pod accepts connections on port 8888 only from the pods of the Gateway data plane that `control.gateways.dataPlane` selects, and on its activity port 8444 only from the control service, so gateways reach each other only through the data plane, where each gateway verifies its researcher.
The console accepts connections on port 8443 only from the same data plane pods, and connects only to DNS, Keycloak and the control service.

### Session Roles and Admission Policies

Session namespaces are named `hw-s-<session>`.
The control service binds the fixed ClusterRoles inside one session namespace with RoleBindings, and no principal creates Roles.
RBAC cannot name namespaces that are created at run time, so ValidatingAdmissionPolicies with failure policy `Fail` confine the principals that act in them.

`heartwood-control-scope` applies to the ServiceAccount `heartwood-control`:

- It writes only in session namespaces, ServiceAccounts and Secrets named `hw-gw-<session>` in `heartwood-sessions`, pods, Services, routes and BackendTLSPolicies named `hw-gw-<session>` and volume claims named `hw-home-<session>` there, the subjects of the ClusterRoleBinding `heartwood-openshell-node-reader`, and token reviews.
- It creates and deletes only namespaces named `hw-s-<session>`, and a new one carries the label `heartwood.platform/session` and `pod-security.kubernetes.io/enforce=restricted`, at the latest version of that standard.
- It writes only Secrets of the type `Opaque`.
- A RoleBinding pairs a fixed ClusterRole with its only allowed subject:

  | ClusterRole | Subject |
  |---|---|
  | `heartwood-openshell-sandbox`, `heartwood-openshell-peer` | ServiceAccount `openshell` of the same namespace |
  | `heartwood-openshell-certgen` | ServiceAccount `openshell-certgen` of the same namespace |
  | `heartwood-session-gateway` | ServiceAccount `hw-gw-<session>` in `heartwood-sessions` |
  | `heartwood-session-control` | ServiceAccount `heartwood-control` |

- A change to `heartwood-openshell-node-reader` adds or removes only ServiceAccounts named `openshell` in session namespaces, and changes no label, annotation, owner or finalizer.

`heartwood-staging-shape` applies to every ServiceAccount `hw-gw-*` in `heartwood-sessions`:

- A pod is named `hw-staging-*` and carries only the labels `heartwood.project`, `heartwood.attempt` and `heartwood.role` with the value `staging`, so no NetworkPolicy with allowances selects it.
- A pod uses the ServiceAccount `hw-staging` without a mounted token, runs only an image of `sessions.stagingImages`, runs as user and group `10002` with no other group and the supplemental group policy `Strict`, with the default seccomp profile, a read-only root file system and no capabilities, and mounts only volume claims named `hw-attempt-*`.
- A pod takes no environment value from a Secret, a ConfigMap or a field, and names no node, priority class or runtime class.
- A volume claim is named `hw-attempt-*`, uses the StorageClass `heartwood-attempt` and names no data source, volume or selector.
- An exec session opens only into pods named `hw-staging-*`. Attach and port-forward requests are denied.

`heartwood-staging-names` applies to the pods and Sandbox resources that a ServiceAccount creates in a namespace that carries the label `heartwood.platform/session`:
a pod or Sandbox resource whose name begins with `hw-staging`, also when the name is generated, is admitted only from a ServiceAccount `hw-gw-*` in `heartwood-sessions`.
A Heartwood gateway may open exec sessions into pods named `hw-staging-*`, so no other component, such as the OpenShell gateway or the Agent Sandbox controller for an OpenShell workspace of that name, creates a pod under such a name.
Requests of users other than ServiceAccounts, such as a cluster administrator, are outside the policy, so controllers must create pods with their own ServiceAccount credentials, as `kube-controller-manager --use-service-account-credentials` does on kind and kubeadm clusters.

`sessions.stagingImages` lists the worker images of the sessions' deployment manifests; during a change of the worker image it lists the current and the next image, and an empty list denies every pod.

`heartwood-project-data-copy` applies to pods and Jobs in session namespaces: only the control service creates Jobs named `hw-project-data-copy-*` that carry the label `heartwood.platform/role=project-data-copy`, only the Job controller creates pods with it for such a Job, no update adds it, and an update of such a pod changes neither its specification nor its labels.
The policy expects the Job controller to act as the ServiceAccount `kube-system:job-controller`, as controller managers do that run each controller with its own credentials, such as those of kubeadm and kind.

`heartwood-session-services` applies to every Service in a namespace that carries the label `heartwood.platform/session`:
the Service has the type `ClusterIP` and no external address.

Two further policies apply in `heartwood-sessions`.
`heartwood-control-gateways` applies to the pods and volume claims of the ServiceAccount `heartwood-control`:

- A pod is named `hw-gw-<session>`, carries its session label and the role label `hosted-gateway`, uses the ServiceAccount `hw-gw-<session>` of that session, and has the host name `hw-gw-<session>` under the Service `hw-gateways`.
- A pod carries only its session labels and no annotation.
- A pod runs one init container and one container of `images.hostedGateway`; the init container runs only `heartwood-hosted-configure`, and the container only `heartwood gateway serve`, which serves its manifest at the root of `https://<session>.<control.gateways.sessionDomain>` with the fixed arguments of [Gateway Pods](#gateway-pods).
- A pod mounts only its session's Secret, a memory volume, a temporary volume, the volume claim `hw-home-<session>` and the standard ServiceAccount token volume, and each container mounts exactly the volumes, paths and subdirectories of that layout, so only the init container mounts the Secret and the copies stay in the memory volume.
- A pod sets only the environment variable `HOME`, with a literal value, uses no host port, has no lifecycle hook, no exec probe, no probe of another host and the default termination message, and resolves names through the cluster's DNS only.
- A pod runs as user `10001` without host access, with the default seccomp profile, a read-only root file system and no capabilities.
- A volume claim is named `hw-home-<session>` and names no data source, volume or selector.

`heartwood-session-routes` applies to every principal:

- A route is named `hw-gw-<session>`, carries the one host `<session>.<control.gateways.sessionDomain>`, attaches to the listener `control.gateways.gateway.listener` of the installation's Gateway and to no default Gateway, has one rule with the path match `/` and no header, query or method match, no filter, and one backend, the Service `hw-gw-<session>` of the same namespace at port 8888.
- A BackendTLSPolicy is named `hw-gw-<session>`, targets the Service `hw-gw-<session>`, and verifies the host name `hw-gw-<session>.hw-gateways.heartwood-sessions.svc` against the ConfigMap `platform-ca` alone.
- A Service of the control service is named `hw-gw-<session>` and selects only that session's gateway pod at port 8888.
- When the control service creates a Service, it carries no annotations or exactly those of `control.gateways.clusterServiceAnnotations`.
  Routes and BackendTLSPolicies that the control service creates carry no annotations.
  Admission rejects these creations if a webhook adds annotations beyond those allowed for the resource.
- An update by the control service leaves the annotations of its Services, routes and BackendTLSPolicies unchanged, including those that another party set, and its Services name no application protocol.
- No Gateway API object other than an HTTPRoute or a BackendTLSPolicy is admitted, so neither another route kind nor a ReferenceGrant, which would let routes of other namespaces reach these Services.

### OpenShell Objects

`tools/render_openshell.py` renders the OpenShell chart 0.1.9, pinned by the SHA-256 digest of its archive, with the values in `tools/openshell-values.yaml`, and writes `files/openshell-session.json`.
The chart's RBAC creation is switched off, and the tool removes the Role and RoleBinding of the certificate Job.
Every object carries a namespace placeholder, and the containers of the gateway and of the certificate Job carry an image placeholder.
With `supervisor.network.additionalCaConfigMapName: platform-ca`, the gateway mounts the certificate of the session's ConfigMap `platform-ca`, and the Kubernetes driver gives it to the supervisor pod of each sandbox, which trusts it for the HTTPS destinations that the sandbox policy allows.
The driver keeps the certificate in ConfigMaps that it creates, so `heartwood-openshell-sandbox` grants `get` and `create` on ConfigMaps, as the chart's Role does with this value.
Admission accepts a ConfigMap volume of a supervisor pod only under the driver's name `openshell-additional-ca-*`.
The OpenShell gateway, which already controls the supervisors, writes these ConfigMaps.
The tool fails when the chart renders another object kind, another image, or the namespace in a new place.

```bash
cd reference-platform/services
uv run python ../tools/render_openshell.py          # writes the file
uv run python ../tools/render_openshell.py --check  # compares it with a fresh render
```

### Published Image Values

`tools/publish_images.py values` writes `chart/heartwood-platform/values-published.yaml`, which pins the [published images](../documentation/operate/platform-requirements.md#published-images) of one main-branch commit by digest: `images.platformServices`, `images.openshellGateway`, `images.hostedGateway`, `images.modelRuntime`, `images.funnel`, `images.litellm`, `control.worker.image`, `sessions.stagingImages` and the worker's interpreter in `control.modelRoute.binaries`.
It also names the commit in `deployment.commit`, which the [platform console](#platform-console) reports.
The record also names the deployment image `heartwood-deployment`, which no chart value pins.
Pass it after the cluster's values file, for example `--values values-gke.yaml --values values-published.yaml`.
The file is written and changed only in a reviewed change after a Native Qualification run on the main branch published the images, within the 90 days for which the run keeps its record:

```bash
commit=0123456789abcdef0123456789abcdef01234567  # the published commit
run="$(gh run list --repo SchmiedmayerLab/heartwood --workflow native-qualification.yml \
  --commit "${commit}" --status success --json databaseId --jq '.[0].databaseId')"
test -n "${run}"
gh run download "${run}" --repo SchmiedmayerLab/heartwood --name "published-images-${commit}" \
  --dir "${TMPDIR:-/tmp}/published-images"
python3 reference-platform/tools/publish_images.py values "${TMPDIR:-/tmp}/published-images/published-images.json"
```

`publish_images.py values` checks that the record names every image under the commit's tag by digest, runs `gh attestation verify` for the record and for each digest, bound to the Native Qualification workflow, the main branch and the commit, and only then writes the file.
The change names the commit and the run.

For images that a manual run published from another branch, pass `--source-ref refs/heads/<branch>` and an `--output` file outside the chart.
The tool then requires the record's `source_ref` to name that branch, verifies the attestations against it, and states the branch in the header of the written file.
Without `--source-ref`, it accepts only a record from main, as the release workflows do.

The workflow's `publish-images` job runs `publish_images.py build` and then `publish_images.py push`, and logs in to the registry between the two.
`build` requires a checkout of the commit without changes to tracked files and builds the images as the qualification does.
`push` refuses to replace an existing `sha-<commit>` tag, fails when the registry cannot be read, and writes the record `published-images.json` with the digest that each push reported.
With `--source-ref` naming a branch other than main, the record names that branch in `source_ref`.

## Funnel Image

The job executor is Funnel, built from the source and the patches that `images/funnel/funnel.json` records.
The manifest names the release tag, its revision and the archive of that revision.
GitHub generates revision archives on request and does not keep their bytes stable, so the manifest records `tree_sha256`, the SHA-256 digest of the extracted tree, computed over each path, its kind, its executable bit, the digest of its content and the target of each link.
`tools/prepare_funnel.py` verifies the source with the same extraction and digest as `deploy/build-worker-candidate.py`: the data filter, bounds on the archive and extracted size, no hard links, and a single root directory whose tree matches the digest.
It verifies each patch against its SHA-256 digest and applies the patches in order with `git apply`, which refuses a patch whose context does not match, isolated from the caller's git configuration.
The patched tree must then match `patched_tree_sha256`.
It writes the patched tree to `OUTPUT/funnel`, where `OUTPUT` is an empty directory and the build context of `images/funnel/Dockerfile`, and with `--image` builds the image.
With `--test` it first runs the tests of the packages that the patches change.
The Go modules are verified against the source's `go.sum`, and the build and base images are pinned by digest.

| Patch | Purpose |
|---|---|
| `0001-optional-tls-for-server-listeners-and-rpc-client.patch` | TLS on the HTTP and gRPC listeners of the server and in the gRPC client of the workers, verified against a configured CA file; without the settings Funnel behaves as the release |
| `0002-per-task-worker-credentials.patch` | A credential for each task, derived from a key file of the server and delivered to the task's worker in a Secret that the worker Job mounts; it may read only its own task, claim its execution and write its events |
| `0003-executor-template-gpu-count.patch` | Pass the validated GPU count to the executor Job template |
| `0004-worker-template-gpu-count.patch` | Pass the validated GPU count to the worker Job template |

Each entry of the manifest also names the upstream issue, or the related issue where none exists, and the upstream change that would allow its removal.
When the pin changes, `prepare_funnel.py --print-tree-digest` prints the digest of the new archive, which is recorded only after it matches a reviewed checkout of the revision.

```bash
python3 reference-platform/tools/prepare_funnel.py "${TMPDIR:-/tmp}/funnel-context" --image heartwood-funnel:candidate --test
```

## Checks

The [Reference Platform workflow](../.github/workflows/reference-platform.yml) runs the cloud boundary check, the offline OpenTofu checks, the platform service checks, the chart template tests, the OpenShell render comparison, and the Funnel build with the tests of its patched packages.
The OpenTofu checks include `tofu test`, which plans the GKE configuration against a mock provider and checks its network policy enforcement, Workload Identity, node metadata, node service account role, GPU node pool taint, Gateway address, DNS records, DNS-01 identity and the absence of service account keys.
The workflow also renders the chart with `values-gke.yaml`, stand-in Gateway and console values and a project with the GPU entitlement, and validates the objects with kubeconform in strict mode against the JSON schemas of the Kubernetes 1.36 API, the control plane version of the GKE configuration.
Those schemas omit the Gateway API and Envoy extension kinds, so kubeconform skips the routes and policies, which the chart tests check.
To run the same checks locally, with Helm and OpenSSL installed:

```bash
python3 reference-platform/tools/check_cloud_boundary.py
tofu -chdir=reference-platform/infrastructure/gke fmt -check -recursive
tofu -chdir=reference-platform/infrastructure/gke init -backend=false -lockfile=readonly
tofu -chdir=reference-platform/infrastructure/gke validate
tofu -chdir=reference-platform/infrastructure/gke test
cd reference-platform/services
uv sync --locked
uv run ruff format --check ..
uv run ruff check ..
uv run mypy
uv run pytest
uv run python ../tools/render_openshell.py --check
```

The tests in `tests/gateway/` run a Heartwood gateway against the control service in one process.
They run in the application workspace, which has the gateway, and import the services from the source tree; the [Python workflow](../.github/workflows/python.yml) runs them:

```bash
uv run pytest --no-cov reference-platform/tests/gateway
MYPYPATH=reference-platform/services/src:reference-platform/services/tests:. uv run mypy reference-platform/tests/gateway
```

## Local Cluster

The scripts in `cluster/` create the cluster that the [Kubernetes Qualification workflow](../.github/workflows/kubernetes-qualification.yml) uses.
They need Docker, kind, kubectl, Helm, curl, OpenSSL and jq.
kind writes the cluster's credentials to the kubeconfig that `KUBECONFIG` selects, and every `kubectl` call names the cluster's context.

```bash
export KUBECONFIG="${TMPDIR:-/tmp}/heartwood-kubeconfig"
bash reference-platform/cluster/create-cluster.sh heartwood --gpu-node
bash reference-platform/cluster/network-policy-controls.sh heartwood test-results/kubernetes-qualification
python3 deploy/build-worker-candidate.py --gateway --output test-results/gateway-candidate --cache test-results/gateway-cache
python3 reference-platform/tools/publish_images.py build-services --gateway-artifacts test-results/gateway-candidate --tag heartwood-platform-services:candidate
image="$(bash reference-platform/cluster/push-image.sh heartwood heartwood-platform-services:candidate)"
docker build --file images/Dockerfile --target hosted-gateway-image --tag heartwood-hosted-gateway:candidate .
hosted="$(bash reference-platform/cluster/push-image.sh heartwood heartwood-hosted-gateway:candidate)"
docker build --file images/Dockerfile --target runtime-image --tag heartwood-runtime:candidate .
runtime="$(bash reference-platform/cluster/push-image.sh heartwood heartwood-runtime:candidate)"
python3 reference-platform/tools/prepare_funnel.py "$(mktemp -d)/funnel" --image heartwood-funnel:candidate
funnel="$(bash reference-platform/cluster/push-image.sh heartwood heartwood-funnel:candidate)"
docker build --tag heartwood-litellm:candidate reference-platform/images/litellm
litellm="$(bash reference-platform/cluster/push-image.sh heartwood heartwood-litellm:candidate)"
bash reference-platform/cluster/install-chart.sh heartwood --set "images.platformServices=${image}" \
  --set "images.hostedGateway=${hosted}" --set "images.modelRuntime=${runtime}" \
  --set "images.funnel=${funnel}" --set "images.litellm=${litellm}"
(cd reference-platform/services && uv run pytest -c pyproject.toml ../tests/cluster --cluster-context kind-heartwood \
  --ignore ../tests/cluster/test_hosted_recovery.py --ignore ../tests/cluster/test_hosted_worker.py \
  --ignore ../tests/cluster/test_end_to_end.py --ignore ../tests/cluster/test_hosted_gateways.py \
  --ignore ../tests/cluster/test_gateway_lifetimes.py --ignore ../tests/cluster/test_console_sign_in.py \
  --ignore ../tests/cluster/test_console_sessions.py --ignore ../tests/cluster/test_platform_commands.py \
  --ignore ../tests/cluster/test_console_requests.py --ignore ../tests/cluster/test_platform_update.py \
  --ignore ../tests/cluster/test_suspend_resume.py)
bash reference-platform/cluster/delete-cluster.sh heartwood
```

The block runs the modules of the workflow's platform stage.
The modules that it leaves out, as the workflow's hosted, end-to-end, gateways and suspend stages run them, use Heartwood gateways that serve researchers, which require an OpenShell gateway with the recorded patches, so they run with the images of [Worker Qualification](#worker-qualification).
`test_hosted_worker.py` and `test_end_to_end.py` also need the worker image in `control.worker.image` and its interpreter in `control.modelRoute.binaries`.

`create-cluster.sh` installs Calico from a pinned manifest whose SHA-256 digest it verifies, and the cluster prerequisites with `install-prerequisites.sh`.
It also starts a registry on the kind network.
It refuses to start when a kind cluster or a registry of the same name exists, for example after `kind delete cluster`, which leaves the registry; `delete-cluster.sh` removes both.
The nodes reach it as `<name>-registry.internal`, a host name with a dot, which the worker deployment requires of an image repository.
`push-image.sh` pushes a local image to that registry and prints the reference by digest under which the cluster pulls it.
Given a repository as a third argument, it copies an image named by digest from a remote registry to that repository in the cluster's registry, with every platform of its index, and prints the reference under the same digest.
With `--gpu-node`, the cluster has a second node that stands in for a GPU node: it carries the label `heartwood.platform/simulated-gpu=true`, which `gpu.nodeSelector` in `values-kind.yaml` selects, the taint `nvidia.com/gpu=present:NoSchedule`, and a status that advertises one `nvidia.com/gpu`.
It has no GPU, so an executor container runs there as on any other node.
The control plane node then carries no taint, so every other workload runs there.
The local volumes of the cluster are bound to one node, so a worker and an executor of one task on different nodes cannot both start.
The platform stage of the Kubernetes qualification creates its cluster with this option.
On kind, the data plane Service `heartwood-sessions-gateway` in `envoy-gateway-system` is of type `ClusterIP` and receives the session hosts `<session>.sessions.heartwood.test` and the console host `console.sessions.heartwood.test` through the cluster's DNS.
`values-kind.yaml` lets the control service run the session gateways behind the chart's Gateway, with the console at `console.sessions.heartwood.test`, and sets `control.recentSignInSeconds` to 60.
Its projects demo, other and small keep the long session limits of `control.gateways.limits`, so the checks of a running gateway finish before any stop; in project idle, idle gateways and gateways with only old reviews stop after two minutes, and in project brief a session reaches its maximum duration after seven minutes.
The third researcher is a member of project demo only, and the fourth researcher, `researcher-four`, is a member of no project.
`tests/cluster/values-fixtures.yaml` holds the same projects, researchers, limits and model routes without the settings of the kind cluster, for a test installation on another cluster; a chart test keeps it equal to `values-kind.yaml` without those settings.
`test_hosted_gateways.py`, `test_console_sign_in.py`, `test_console_sessions.py`, `test_platform_commands.py`, `test_console_requests.py` and `test_gateway_lifetimes.py` check the session gateways and the console.
`test_hosted_gateways.py` launches a session of project `demo` with a console token and checks its five objects, the sign-in at the session host through the route with `__Host-` cookies, the refusal of a second researcher there, the end of an open event stream and of the sign-in within the check interval after a sign-out in the console in the same browser, the activity report over mutual TLS from the control service, the network policies of both ports after their positive controls, the admission of the gateway pods, routes, Services and BackendTLSPolicies with one refusal for each condition, the restore of a deleted route after a restart of the control service without a restart of the gateway, a launch interrupted by a restart right after it wrote the gateway Secret, and that the ServiceAccounts of the data plane pods and of the console cannot read Secrets, pods or volume claims in `heartwood-sessions`.
`test_console_sign_in.py` checks the console's cookies and response headers through the route, the refusal of a change without each CSRF protection, the refusal of a non-member at the control service, also for a forged request that names another researcher's session and for the same request with a console token sent to the control service directly, the refusal of an administrator change and of a decision on a waiting request after the bound, also with a command line token taken before it, and their acceptance after a fresh sign-in that shows the password form, a command line token for the console alone and the refusal of a project token, a console sign-in and a command line token of an account created through Keycloak's admin API with a temporary administrator client, a sign-out that ends the Keycloak session, and that the console's account has no rights and its pod mounts only its client secret and serving certificate.
`test_console_sessions.py` checks that a researcher who is a member of no project sees none and cannot launch one, and that a researcher launches a session with the operation that the console's projection offers, follows its start until it runs, opens it without input through the Keycloak session of the console sign-in, stops it and deletes it, while another member of the project without the administrator role sees nothing of the session and is refused when a forged stop or deletion names it.
It also exercises a registry-only project created and funded through the console, from invitation and launch to discovery, selection and enabling of the control service's tools through the running gateway using its token exchange.
`test_platform_commands.py` runs `heartwood platform` from the hosted gateway image in a pod of `heartwood-sessions` under a pseudo-terminal, confirms each device code with curl in a probe pod, and checks that the commands list projects and sessions and launch, stop and delete a session, journaled with the channel `cli`, that a change without a terminal is refused before the sign-in, and that a decision whose device sign-in reused a Keycloak session older than the bound is refused with the console's fresh sign-in and accepted after it.
`test_console_requests.py` checks that allocation requests that a session sends with its project token and the operation binding appear in an administrator's console list with the requester, the session and the channel `agent`, that a withdrawn request leaves the list, that a request denied in the console is not withdrawn afterwards, and that a request approved in the console is applied.
`test_gateway_lifetimes.py` keeps a server-sent event stream and a WebSocket open through the route, runs a synthetic agent turn without browser traffic over several idle limits, and checks the idle, review-limit and maximum-duration stops; `HEARTWOOD_CONNECTION_SECONDS` and `HEARTWOOD_TURN_SECONDS` set how long the streams stay open and the turn runs, and the [Kubernetes Qualification workflow](../.github/workflows/kubernetes-qualification.yml) sets both.
It also checks that a session key whose budget ends stops model calls while the researcher can still decide an open review, review an outside operation, release its result and export the audit log.
For a gateway pod that fails while the job service holds an approved submission, the test stops the project's Funnel server and then the job service with SIGSTOP through `docker exec` on the kind node and deletes the gateway pod without a grace period; within its grace period a stopping gateway would wait out its bound on the job service and record the outcome itself.
The next launch records the operation as `unknown` before the next agent turn, and once the job service continues, the gateway observes the completed task without submitting it again.
`network-policy-controls.sh` runs in the context `kind-<name>`, or in the context given with `--context`, a reachable-connection control and two blocked-connection controls, one denied by an ingress policy and one by an egress policy.
A blocked control passes only after three consecutive connection timeouts.
The reachable control then runs again, and after the policies are deleted both blocked pods must connect.
The script writes `network-policy-controls.json` and exits with an error unless every control has its expected result.

`install-chart.sh` installs the chart with `values-kind.yaml` and waits until every component is ready.
When the chart is installed with other `sessions.stagingImages`, pass one of them to the cluster tests with `--staging-image`; the default is the value in `values-kind.yaml`.
The pods that the cluster tests run use a pinned agnhost image, independent of `sessions.stagingImages`.
The cluster tests send each admission policy admitted requests and one denied request for each condition, including each ClusterRole with a subject other than its own, as the confined ServiceAccount.
They also check which connections the network policies allow, and launch sessions with `session.launch` and console tokens.
A launched session is checked for its namespace objects, its RoleBindings, a ready OpenShell gateway, an unchanged state after a second launch, and complete removal.
Requests sent from the control service's pod with its own token show that the admission policy confines it.
A synthetic researcher signs in to a project client with the authorization code flow, and the client exchanges the researcher's token for a token of one service.
The tests check the subject, the authorized party and the single audience of the exchanged token, and that Keycloak refuses an audience without its scope and the client of another project.
The command line client's device sign-in with the scope `project-demo` gives a token that the client of project demo exchanges with HTTP Basic client authentication, as the gateway does, and that the client of project other cannot exchange.
The tests check that the control service refuses the researcher's own token, a token for another service, and a researcher who is not a member of the client's project.
With an exchanged token the estimate tool prices a synthetic plan from the chart's price sheet.
The tests check that it refuses a request without a token for the control service, another project, and the launch context of another project.
The budget overview shows the chart's allocations and the reservation of each launched session, a launch and a deletion change it, and it answers only for the project of the token.
`test_tes_contract.py` holds the contract of the TES executor that the job service relies on, using only the executor's URL, CA and credential: a task that reads a presigned input and writes its output completes, a failing command is an executor error with its exit code, a missing input and an output that is not written are system errors, a cancelled task's pods are removed, cancelling a finished task leaves its state, an unknown task does not exist, tasks are listed by tag and state, and states only move forward.
`test_job_service.py` runs a synthetic batch job and a cancellation through the job service's tools with a researcher's exchanged token, and checks the refusal of another project, a GPU request and a reserved tag.
In project other, which holds the GPU entitlement, the worker and the executor of a GPU task both run on the simulated GPU node, the executor with the GPU toleration, the node selector and one `nvidia.com/gpu`, and its cancellation removes its Jobs and pods; a second GPU task completes, the pods of a CPU task run on the other node, and a request for more GPUs than the project's limit is refused.
Requests with a worker token show that the admission policy admits the node selector only for a GPU task of a project with the GPU entitlement, refuses any other selector, and admits only the pod affinity to the task's own worker pod.
It also checks that a task created around the job service is cancelled, that an executor pod has no token, no credential and no network, that a worker credential reaches only its own task, that one project's credential is refused by another project's server, and that sessions do not reach the executor API.
Requests with a token bound to a worker pod show that the admission policy admits an executor Job of the worker's own task and refuses one of another task, one that mounts another task's claim or a Secret, and one with another ServiceAccount, a token or no user namespace.
`test_end_to_end.py` runs the platform as two synthetic researchers use it.
Both sign in at the platform console and launch their sessions through its operations API: the first in projects demo and other, the second in project demo, and each gateway starts with its session's launch context.
Each researcher opens their gateways at the session hosts with the browser of the console sign-in.
In the first researcher's demo session, a worker on the OpenShell Kubernetes driver follows a script of the synthetic model through the model route: it lists, resolves and reads the project's dataset through the data catalog and the read-only data volume, where a write fails, runs a batch job and cancels a second job through the job service.
The researcher approves each call of the worker, the gateway's proposal of its outside operation and the release of its result to the worker.
The tests check the batch job's result in the project's bucket and that the proposal quotes the project's compute budget.
The second researcher is refused the first researcher's sessions, the dataset of project other and the first researcher's jobs, and the tokens of a demo session reach neither the dataset nor the jobs of project other.
The session's audit export verifies with the application's verifier and names the researcher by the keyed actor, never by subject or user name, and deleting the session settles its inference reservation.
A console sign-out ends the researcher's gateway sign-ins within the gateways' check interval.
`test_platform_update.py` and `test_suspend_resume.py` run in the workflow's suspend stage on a cluster of their own, because they update the platform and remove every node.
`test_platform_update.py` runs first.
The first researcher's session in project demo runs a synthetic agent turn whose approved command runs for two minutes, and `gke_deployment.py rollout` then runs from the test machine with a kubeconfig of the cluster, to a record of the installed images under another commit; an image whose repository is named otherwise than a published image is first copied under that name to the cluster's registry.
The test installs the record of the deployed commit that `gke_deployment.py deploy --continuous-deployment` writes, and sets a commit on the release when it has none.
Once the rollout switched the drain of its hold on, the control service refuses a launch and keeps the gateway whose turn runs; once the turn ended, it stops the gateway with the reason `update`, and the rollout upgrades the release.
The test then checks that the release and the console name the new commit, that every Secret of the release is unchanged, that the hold is gone, that the record names the commit and the rollout's outcome, that the control service may read the hold but not change or delete it, and that a relaunch shows the completed turn and continues the conversation with a new worker.
The second researcher's session in project demo runs an agent turn whose approved command is still running, and a batch job of the session runs in its executor.
The test records the state of every store with `tests/cluster/state.py`, stops every node container of the kind cluster and starts them again, and deletes the pods that ran before in the platform, session and job namespaces, so these start anew as on new nodes.
It waits until none of these earlier pods that was bound to a node is left, a new pod replaces each earlier running pod of the platform's and the jobs' workloads, and every pod of the platform's workloads reports that it is ready again; a pod that is being deleted does not count as ready.
It then checks that the stores hold the same rows apart from the job's final state, its settled reservation and its budget's revision, the journal entries of the platform's own stops and the claims of the interrupted worker attempt and of the ended task, and that the console sign-in works.
The session reads as stopped, and once it is launched again, the worker that the removal ended is revoked.
It keeps its journal and home volume, shows the interrupted turn with an unknown outcome of the approved action, refuses a second approval of that action without dispatching it, continues in a new conversation with a new worker, and stops; the job ends as failed with its reservation settled.
A stopped kind node keeps its file system with the local volumes, as a Persistent Disk keeps a volume on GKE.
Unlike on GKE, the control plane stops with the node, the same node returns, the pods of the other namespaces, such as the data plane and the cluster's DNS, start again in place, and the node's own storage keeps its content apart from memory volumes, so the test cannot show the loss of node-local data that GKE removes with the node.

### Cluster Prerequisites

Every cluster of the platform, kind and GKE alike, runs the same prerequisites from one list of pinned sources in `cluster/prerequisites.sh`.
Each manifest is downloaded from its release and verified against its SHA-256 digest, and each image that a manifest names by tag is pinned by the digest of its multi-platform index.

| Prerequisite | Version | Namespace | Installed |
|---|---|---|---|
| Agent Sandbox controller | v1.0.3 | `agent-sandbox-system` | Always |
| Envoy Gateway with the Gateway API resources | v1.10.0, data plane Envoy v1.40.2 | `envoy-gateway-system` | Always |
| cert-manager | v1.21.3 | `cert-manager` | With `--dns01` |

```bash
bash reference-platform/cluster/install-prerequisites.sh CONTEXT [--load-balancer ADDRESS] [--dns01 PROJECT ZONE ACCOUNT]
bash reference-platform/cluster/remove-prerequisites.sh CONTEXT
bash reference-platform/cluster/check-node-requirements.sh CONTEXT PIDS [CONFIGURED]
```

`install-prerequisites.sh` also creates the GatewayClass `heartwood` with the EnvoyProxy `heartwood`, which names the data plane Service `heartwood-sessions-gateway`.
That Service is of type `ClusterIP`, or with `--load-balancer` of type `LoadBalancer` at the given reserved address.
With `--dns01`, the script installs cert-manager, lets its controller act as the Google service account `ACCOUNT` through Workload Identity, and creates the ClusterIssuers `letsencrypt` and `letsencrypt-staging`, which answer DNS-01 challenges in the Cloud DNS zone `ZONE` of the project `PROJECT`.
A repeated run applies the same objects again: objects in place stay as they are, and the certificate Job of Envoy Gateway, which deletes itself after it ran, runs again.

`remove-prerequisites.sh` deletes the Gateways of the GatewayClass `heartwood` and every Service of type `LoadBalancer` in `envoy-gateway-system`, and waits until each Service is gone, which the cloud provider allows only after it has deleted the load balancer.
It then deletes the prerequisites with every object of their resource types, so the cluster's network can be removed afterwards.
An object whose controller no longer runs, for example on a cluster whose node pools are at zero, can keep its finalizer; the script reports it after a time limit and leaves it to the removal of the cluster.

`check-node-requirements.sh` checks on a ready node without taints that the kubelet limits each pod to `PIDS` processes, that the node reports support for `supplementalGroupsPolicy`, that a pod with `hostUsers: false` runs in a user namespace whose root is not the node's root, and that a pod with `supplementalGroupsPolicy: Strict` has only the groups of its security context.
It reads the kubelet's limit from the kubelet configuration that the API server's node proxy serves at `configz`.
Where the node proxy answers NotFound for it, the script checks `CONFIGURED` instead, the limit that the node's platform configures for its node pool, such as the `podPidsLimit` of a GKE node pool, and fails without it.
It is the node pool's setting; the kubelet's own value is not read.
Any other failure to read `configz` fails the check.
It exits with an error unless every requirement holds.

### Worker Qualification

`deploy/qualify-kubernetes-worker.py` runs the managed worker on the OpenShell Kubernetes driver in a session that the control service provisions.
It needs the candidate wheels and the gateway build of `deploy/build-worker-candidate.py`, Python 3.12 or later, and the tools above.
The commands below replace the chart installation and the cluster tests of the previous block on kind; [Worker Qualification on Other Clusters](#worker-qualification-on-other-clusters) covers a cluster such as GKE.

```bash
bash images/worker/build-candidate-images.sh test-results/worker-candidate "$(git rev-parse HEAD)"
python3 deploy/qualify-kubernetes-worker.py images --cluster heartwood \
  --worker-image heartwood-worker:qualification --runtime-image heartwood-runtime:qualification \
  --gateway-artifacts test-results/gateway-candidate --output test-results/kubernetes-qualification/worker
gateway="$(jq --raw-output .image_references.gateway test-results/kubernetes-qualification/worker/images.json)"
worker="$(jq --raw-output .image_references.worker test-results/kubernetes-qualification/worker/images.json)"
openshell="$(jq --raw-output .openshell_repository test-results/kubernetes-qualification/worker/images.json)"
staging="$(jq --compact-output '[.image_references.worker, .image_references.replacement_worker]' \
  test-results/kubernetes-qualification/worker/images.json)"
interpreter="$(jq --compact-output '[.worker_interpreter]' test-results/kubernetes-qualification/worker/images.json)"
hosted="$(bash reference-platform/cluster/push-image.sh heartwood heartwood-hosted-gateway:qualification)"
runtime="$(bash reference-platform/cluster/push-image.sh heartwood heartwood-runtime:qualification)"
bash reference-platform/cluster/install-chart.sh heartwood --set "images.platformServices=${image}" \
  --set "images.modelRuntime=${runtime}" --set "images.litellm=${litellm}" \
  --set "images.openshellGateway=${gateway}" --set "images.openshellRepository=${openshell}" \
  --set "images.hostedGateway=${hosted}" --set "images.funnel=${funnel}" --set "control.worker.image=${worker}" \
  --set-json "sessions.stagingImages=${staging}" --set-json "control.modelRoute.binaries=${interpreter}"
local_route_test=../tests/cluster/test_hosted_worker.py::test_a_stopped_local_runtime_fails_the_hosted_worker_without_fallback
(cd reference-platform/services && uv run pytest -c pyproject.toml ../tests/cluster \
  --ignore ../tests/cluster/test_end_to_end.py \
  --cluster-context kind-heartwood --staging-image "${worker}" -k "not ${local_route_test##*::}")
python3 deploy/qualify-kubernetes-worker.py run --context kind-heartwood \
  --output test-results/kubernetes-qualification/worker
```

Run the local-runtime outage case after the other chart tests.
Select `local-model` for the hosted worker and allow 120 seconds for CPU prompt prefill and the response.

```bash
helm --kube-context kind-heartwood --namespace heartwood-platform upgrade \
  heartwood-platform reference-platform/chart/heartwood-platform --reuse-values \
  --set-string control.modelRoute.model=local-model \
  --set inference.requestTimeoutSeconds=120 --wait --timeout 8m
(cd reference-platform/services && uv run pytest -c pyproject.toml \
  "${local_route_test}" --cluster-context kind-heartwood --staging-image "${worker}")
```

Before running the end-to-end suite, restore the `synthetic-coder` route and the 45-second kind request deadline.

```bash
helm --kube-context kind-heartwood --namespace heartwood-platform upgrade \
  heartwood-platform reference-platform/chart/heartwood-platform --reuse-values \
  --set-string control.modelRoute.model=synthetic-coder \
  --set inference.requestTimeoutSeconds=45 --wait --timeout 8m
(cd reference-platform/services && uv run pytest -c pyproject.toml \
  ../tests/cluster/test_end_to_end.py --cluster-context kind-heartwood --staging-image "${worker}")
```

`images` verifies the gateway build, packages the gateway image, builds the controller image and pushes both with the worker image to the registry of the kind cluster that `--cluster` names.
It also copies the supervisor and sandbox runtime images of the OpenShell release to the cluster's registry under their digests, so the cluster pulls every image of a worker from there, and builds and pushes the symbolic link workspace and replacement worker images of the Docker qualification.
It builds every image for `linux/amd64`, also on a host of another architecture.
`run` selects the cluster by its `--context`, checks that a known network plugin runs, launches a session through `session.launch` with a console token of its researcher, starts the controller pod with that session's gateway ServiceAccount, runs the cases, and removes the session, the controller and launcher pods and the objects around them; an attended run, described below, leaves the pods and objects for the GKE collector.
The cluster record names the image of the network plugin that runs in `kube-system`: Calico (`calico-node`), Dataplane V2 (`anetd`) or Cilium.
[Kubernetes Driver Qualification](../documentation/architecture/testing.md#kubernetes-driver-qualification) lists the cases and the evidence.

#### Worker Qualification on Other Clusters

On a cluster without the kind registry, such as a GKE cluster of [`infrastructure/gke/`](infrastructure/gke/README.md), `images --registry REGISTRY` pushes the built images below the registry path `REGISTRY` with Docker's credentials, and the cluster's nodes must be able to pull from it.
The registry's manifest chain of each pushed tag must name the local image.
The supervisor and sandbox runtime images keep the chart's upstream references, which must equal those of the verified gateway build, so `images.openshellRepository` stays empty.

`tools/oci_identity.py --from-registry` writes the node image inventory of `control.worker.runtimeImages` without access to the nodes.
It reads each image's manifest chain from the registry by digest, keeps each manifest only when its bytes match its digest, and gives every node of the cluster the same entries.
The inventory shows which manifests and image configuration the pinned references resolve to for Linux amd64; it does not show what a node has pulled, which the node mode on kind reads from each node's content store.
At admission the gateway checks each running container's image identifier against the chain of its node's entry, so a worker on a node that joined after the inventory was written is refused until the inventory is written again.

`run --attended` runs the cases for the collector of `.github/workflows/gke-qualification.yml`, which starts both, as [Release Qualification on GKE](#release-qualification-on-gke) describes.
On a GKE server, `run` requires `--attended` and `--runtime-manifests`, because the boundary case then records the pod values, the route probes and the metadata control from outside the worker.
Run it from a clean checkout of the candidate commit that the workflow is dispatched for; it refuses a checkout with changes.
After launching the session and the controller pod, it prints the lines that name them: `GKE_SESSION_NAMESPACE`, `GKE_GATEWAY_NAMESPACE`, `GKE_GATEWAY_POD`, `GKE_GATEWAY_CONTAINER`, `GKE_CONTROLLER_NAMESPACE`, `GKE_CONTROLLER_POD`, `GKE_CONTROLLER_CONTAINER`, `GKE_CONTROLLER_ACCOUNT` and `GKE_CONTROLLER_IMAGE`.
The workflow's collector checks the controller they name and announces the run directory `/qualification/output/RUN.1` of its run `RUN`.
`run` reads that directory from standard input and refuses any other form, as well as an announcement that leaves less than two hours of the pods' 12-hour lifetime, creates it in the controller, and runs the cases there with `GITHUB_RUN_ID=RUN`, `GITHUB_RUN_ATTEMPT=1`, the checkout's commit as `GITHUB_SHA` and the directory as `HW_QUALIFICATION_OUTPUT`.
The suite loads `gke_session_receipt`, which writes `session-receipt.json` there when the cases end.
`run` then deletes the session, waits up to nine minutes for its namespace to disappear, and leaves the controller and launcher pods and the objects around them, so the collector reads the case files from the controller it checked.
After the collection, `teardown --context CONTEXT` removes them, and also deletes the session through the launcher when a run was stopped before it deleted the session itself.

```bash
output=test-results/kubernetes-qualification/worker
python3 deploy/qualify-kubernetes-worker.py images --registry REGISTRY \
  --published-gateway SANDBOX_GATEWAY --worker-image WORKER --runtime-image RUNTIME \
  --gateway-artifacts test-results/gateway-candidate --output "${output}"
python3 reference-platform/tools/oci_identity.py --context CONTEXT --from-registry \
  --images "${output}/images.json" --output "${output}/runtime-manifests.json"
jq '{control:{worker:{runtimeImages:.}}}' "${output}/runtime-manifests.json" > "${output}/admission-values.json"
helm --kube-context CONTEXT --namespace heartwood-platform upgrade heartwood-platform \
  reference-platform/chart/heartwood-platform --reuse-values --values "${output}/admission-values.json" \
  --set-json "sessions.stagingImages=$(jq --compact-output \
    '[.image_references.worker, .image_references.replacement_worker]' "${output}/images.json")" \
  --wait --timeout 12m
python3 deploy/qualify-kubernetes-worker.py run --context CONTEXT --attended \
  --runtime-manifests "${output}/runtime-manifests.json" --output "${output}"
python3 deploy/qualify-kubernetes-worker.py teardown --context CONTEXT
```

The conflict case's admission webhook is served by the controller pod.
On kind the API server runs on the controller pod's node, from which Calico admits connections.
GKE's control plane reaches pods through the `konnectivity-agent` pods of `kube-system`, so the controller's ingress policy admits pods with the label `k8s-app=konnectivity-agent` in `kube-system` to the webhook port, and to no other port, while the run lasts.

### Managed Route Qualification

`tools/qualify_managed_route.py` runs one coding task with a capable model behind the model route and writes a record of the run.
It needs Python 3.12 or later and the tools of [Local Cluster](#local-cluster).
`platform` builds the images of a clean checkout, creates the kind cluster, installs the chart as [Worker Qualification](#worker-qualification) does, and records the commit and the installed image references in the ConfigMap `managed-route-build`; `--gateway-artifacts` reuses a gateway build, and `--uv` names the uv executable of the version that `deploy/build-worker-candidate.py` requires.
It reuses a cluster on which the chart is installed.
On another cluster, such as a GKE cluster installed with [published image values](#published-image-values), `record --context CONTEXT --published-images RECORD` writes `managed-route-build` instead.
It requires a clean checkout of the record's commit, verifies the record with `publish_images.py` for the branch of `--source-ref`, `refs/heads/main` by default, including its attestation, and refuses an installation whose images or worker interpreter differ from the record's pins, whose `deployment.commit` is not the record's commit, whose staging images are not the record's worker image alone, or that sets a non-empty `images.openshellRepository` or another image.
`run` selects the cluster by its `--context`, requires a clean checkout of the commit that `managed-route-build` names and refuses a cluster whose installed image references differ from the recorded ones; it reads the Keychain only after these checks.

`run` adds an OpenAI-compatible model to `inference.models` under the name `--route-model`, with the API base URL `--base-url`, the provider's model identifier `--model-id`, the request limits `--max-input-tokens` and `--max-output-tokens`, and token prices `--input-price` and `--output-price` in USD per million tokens, and makes it the worker's model.
On kind it installs the chart again with the kind values and these values; on a cluster without kind nodes it upgrades the release with `helm upgrade --reuse-values`, so the cluster's own values stay in place.
LiteLLM does not enforce the declared request limits, so they must not be lower than the limits the model itself enforces.
It then launches a session of project demo with `session.launch` and a console token of the first synthetic researcher, signs in at the session host and sends the task.
It approves each action set that the worker proposes until the turn ends or `--task-timeout` passes, reads the digest of the task's output file in the worker, stops and launches the session again and compares the replayed events with the original, and verifies the audit export with the gateway's verifier.
Deleting the session settles its reservation.
It checks the output file even when the turn failed.
The task step fails when the last terminal command fails, except for a task that allows a final failing command, such as a check of its own work, and whose output file has exactly the expected content.
The run fails unless the session reports model calls and tokens, and the settled spending is at least that usage at the given prices.

`--run-budget`, 5 by default, is the reservation of each session.
The session's key budget is that reservation minus the cost of one request of the declared largest input and output, so the recorded spending stays within the reservation while no request exceeds the declared limits.
LiteLLM records cost from the given prices and from the usage that the provider reports, so prices below the provider's, larger requests or under-reported usage can make the provider's charges exceed the limit; a spending limit on the provider's key bounds those charges.
`--project-budget` is project demo's inference allocation, which bounds the settled spending and held reservations of all runs on one cluster; a new cluster starts again from the full allocation.

The model's API key comes from the macOS login Keychain item named by `--keychain-service` and `--keychain-account`, from the environment variable named by `--api-key-env`, or from an existing Secret of `heartwood-platform` named by `--api-key-secret NAME/KEY`.
The Keychain keeps the key out of the shell's environment and history, so it is the recommended source.
A key from the Keychain or the environment reaches only the standard input of the server-side `kubectl apply` that writes it to the Secret `managed-route-provider`, which LiteLLM reads.
The run deletes that Secret at its end unless `--keep-provider-secret` is given; LiteLLM keeps the key until it restarts, and the next run writes the Secret again.

`managed-route-qualification.json` in `--output` records the commit and the deployed image references, the route, the model's context window, the reservation, the settled spending with its part estimated at the worst case, the reported usage at the given prices, the session's model usage, the counts of events, approvals, tool executions and audit records, the exit code and duration of each terminal command in order, the digests of the output file, the replayed events and the audit export, and the result of each step.
It holds no prompt, model output or credential.
Amounts are rounded to 1e-9 USD, and the spending checks treat amounts within that tolerance as equal, because the proxy records spending as binary floating point.
An exit code of -1 means the OpenHands terminal tool returned before it saw the command end: after 30 seconds without new terminal output, when the command's explicit timeout passed, or when it could not read the exit status.
The command may still run in the worker's terminal session, and the agent continues with its next step.
`--task synthetic-route` runs the procedure against the synthetic model of `values-kind.yaml` and of the test fixtures, whose fixed command writes the file that this task expects.

```bash
export KUBECONFIG="${TMPDIR:-/tmp}/heartwood-route-kubeconfig"
python3 reference-platform/tools/qualify_managed_route.py platform --cluster heartwood-route \
  --work "$(mktemp -d)/build"
python3 reference-platform/tools/qualify_managed_route.py run --context kind-heartwood-route \
  --base-url https://synthetic-model.heartwood-platform.svc.cluster.local:8443/v1 \
  --model-id synthetic-coder --input-price 0.50 --output-price 1.50 \
  --max-input-tokens 32768 --max-output-tokens 1024 --project-budget 20 \
  --task synthetic-route --api-key-secret synthetic-model/api-key --output "$(mktemp -d)/route"
```

A run with a capable model reads its key from the Keychain:

```bash
python3 reference-platform/tools/qualify_managed_route.py run --context kind-heartwood-route \
  --base-url https://provider.example/v1 --model-id MODEL \
  --input-price 3 --output-price 15 --max-input-tokens 200000 --max-output-tokens 16384 \
  --project-budget 50 --keychain-service SERVICE --keychain-account ACCOUNT \
  --output "$(mktemp -d)/route"
```

The model, its prices and the limits stay installed after the run, so the cluster serves this qualification only.
An earlier route model keeps its reference to the deleted Secret, so use one `--route-model` per cluster; a run with another route model needs a new cluster or, off kind, a fresh installation.
Delete the kind cluster with `bash reference-platform/cluster/delete-cluster.sh heartwood-route`.

On a GKE cluster with the test fixtures of [Cluster Tests on GKE](#cluster-tests-on-gke), installed from the published images of the checkout's commit, the build record comes from the record of those images:

```bash
context="$(kubectl config current-context)"
python3 reference-platform/tools/qualify_managed_route.py record --context "${context}" \
  --published-images published-images.json
python3 reference-platform/tools/qualify_managed_route.py run --context "${context}" \
  --base-url https://synthetic-model.heartwood-platform.svc.cluster.local:8443/v1 \
  --model-id synthetic-coder --input-price 0.50 --output-price 1.50 \
  --max-input-tokens 32768 --max-output-tokens 1024 --project-budget 20 \
  --task synthetic-route --api-key-secret synthetic-model/api-key --output "$(mktemp -d)/route"
```

## Cluster Tests on GKE

The cluster tests take `--cluster-profile gke` for a GKE cluster of [`infrastructure/gke/`](infrastructure/gke/README.md).
The default profile is `kind`, which the [Kubernetes Qualification workflow](../.github/workflows/kubernetes-qualification.yml) uses.
The tests need a freshly installed platform for each stage, because they change the platform's state: a second end-to-end run on the same installation fails, for example, because the data catalog is already configured.
The installation combines the test fixtures with the cluster's values and the [published image values](#published-image-values), and trusts the proxy headers of the GKE configuration's pod range.
[`gke_deployment.py deploy`](infrastructure/gke/README.md#deploy) installs it with `--values reference-platform/tests/cluster/values-fixtures.yaml` and sets the pod range from the OpenTofu outputs.
A fresh installation for a later stage replaces the release by hand after its removal:

```bash
context="$(kubectl config current-context)"
helm --kube-context "${context}" upgrade --install heartwood-platform reference-platform/chart/heartwood-platform \
  --namespace heartwood-platform --create-namespace \
  --values reference-platform/tests/cluster/values-fixtures.yaml \
  --values reference-platform/chart/heartwood-platform/values-gke.yaml \
  --values reference-platform/chart/heartwood-platform/values-published.yaml \
  --set-json 'control.gateways.trustedProxySources=["10.20.0.0/16"]' --wait --timeout 12m
bash reference-platform/tests/cluster/resolve-test-hosts.sh "${context}"
```

`resolve-test-hosts.sh` is test harness only.
It makes `<session>.sessions.heartwood.test` and `console.sessions.heartwood.test` resolve inside the cluster to the data plane Service `heartwood-sessions-gateway`, as the CoreDNS rewrite of `create-cluster.sh` does on kind: a CoreDNS in the namespace `heartwood-test-dns` answers the zone `heartwood.test`, and kube-dns forwards the zone to it.
It refuses to replace a kube-dns configuration that holds other settings, and `--remove` undoes it.

`tests/cluster/run_stage.py` runs one stage, each file in its own pytest process with a time limit, `--time-limit`, 3600 seconds by default.
It writes a log and a JUnit report for each file and `summary.txt` to `--output`, and exits with an error when a file fails, collects no test or reaches its time limit.
`--staging-image` names the published worker image of `sessions.stagingImages`.
`--wrapper` names a program that runs each pytest process, for example one that supplies a fresh credential for the cluster:

```bash
cd reference-platform/services
uv sync --locked
worker="$(uv run python -c 'import sys, yaml; print(yaml.safe_load(open(sys.argv[1]))["sessions"]["stagingImages"][0])' \
  ../chart/heartwood-platform/values-published.yaml)"
uv run python ../tests/cluster/run_stage.py platform --cluster-context "${context}" --cluster-profile gke \
  --staging-image "${worker}" --output ../../test-results/gke/platform
```

The stages `platform`, `hosted`, `end-to-end`, `gateways` and `suspend` run the test files of the workflow's stages.
`restore-seed` and `restore-verify` run the two phases of the workflow's restore stage, as [Restore on GKE](#restore-on-gke) describes.
`identity-provider` runs the sign-in through a synthetic identity provider, as [Identity Provider Stage](#identity-provider-stage) describes.
`worker` runs the two hosted worker tests that the workflow's worker stage runs to observe published images; the rest of that stage runs as [Worker Qualification on Other Clusters](#worker-qualification-on-other-clusters) describes.
Give each stage its own `--output` directory, because the reports are named after their files and `summary.txt` is written for each run.
`suspend` removes every node of the cluster and adds nodes again, so it needs an installation of its own.
Off kind, `--suspend-command` and `--resume-command` name the command lines that do this, which run from `reference-platform/services`; on GKE they are the commands of the deployment tool, with `--yes` and the deployment's `--state-prefix`:

```bash
uv run python ../tests/cluster/run_stage.py suspend --cluster-context "${context}" --cluster-profile gke \
  --staging-image "${worker}" --output ../../test-results/gke/suspend --time-limit 7200 \
  --suspend-command "python3 ../tools/gke_deployment.py suspend --project PROJECT --yes" \
  --resume-command "python3 ../tools/gke_deployment.py resume --project PROJECT --yes"
```

`hosted-local-route` is the hosted stage's last step, which needs the local model route first:

```bash
helm --kube-context "${context}" --namespace heartwood-platform upgrade heartwood-platform \
  ../chart/heartwood-platform --reuse-values --set-string control.modelRoute.model=local-model \
  --set inference.requestTimeoutSeconds=120 --wait --timeout 8m
```

The GKE profile differs from the kind profile where the cluster does:

- GKE's own admission refuses a Service with an external address, and its webhook for the annotation `cloud.google.com/neg` refuses a malformed value of it, before the platform's policies decide; the tests accept either refusal on GKE and only the platform's on kind, and also send a well-formed other value of that annotation, which only the platform refuses.
- The API server adds the node's topology labels to a pod when it binds it, which the label rules of the staging and gateway pod policies refuse in an update; the platform creates, reads and deletes these pods and never updates them, so the admission tests send updates and copies of a pod with the labels the pod was created with.
- GPU tasks run on the nodes of the installed `gpu.nodeSelector`, the NVIDIA L4 node pool, which scales from zero; a GPU task's worker must start within `jobs.startDeadlineSeconds`, which includes adding a node, and the executor's wait for the GPU driver counts against the task's run time limit.

The hosted failure cases stop the local runtime, withdraw a session's model access and interrupt model requests, so on either cluster they require an installation that serves only the synthetic fixture models.

Some tests and steps run only on kind:

- `test_gateway_lifetimes.py::test_the_next_launch_reconciles_an_operation_left_submitting_before_a_new_dispatch` stops the Funnel server and the job service with SIGSTOP from the kind node through `docker exec`.
  On GKE that needs a privileged pod, a debug container on the node or a login to the node, and the tests of a deployed platform use none of these; the test is skipped there with this reason.
- The observation of published images, which `PUBLISHED_IMAGE_RECORD` enables, reads the image manifests from the content store of each kind node through `docker exec`.
- `test_platform_update.py` upgrades the installed release with a rollout from the test machine; on GKE, the deployment's own rollout Job does that, as [Rollout](infrastructure/gke/README.md#rollout) describes.

### Release Qualification on GKE

[`.github/workflows/gke-qualification.yml`](../.github/workflows/gke-qualification.yml) produces the GKE evidence that release creation requires once [`deploy/release-model-routes.toml`](../deploy/release-model-routes.toml) lists the `gke` host, as [Agent Safety Drills](../documentation/architecture/testing.md#agent-safety-drills) describes.
It runs on a GitHub-hosted runner in the GitHub environment `gke-qualification` and signs in to the project as the identity that [`gke_project.py setup --qualification`](infrastructure/gke/README.md#gke-qualification-from-github) creates.
The environment needs these settings, which the workflow does not create:

| Setting | Value |
|---|---|
| Required reviewers | The people who may start a qualification |
| Allow administrators to bypass configured protection rules | Off |
| Deployment branches | The branch `main` only |
| Variables `WORKLOAD_IDENTITY_PROVIDER`, `QUALIFICATION_SERVICE_ACCOUNT`, `QUALIFICATION_REGISTRY`, `GKE_PROJECT`, `GKE_LOCATION`, `GKE_CLUSTER` | As `gke_project.py setup --qualification` prints them |
| Variable `GKE_ROUTE_PROFILES` | A JSON object that maps each route of the release manifest to its model profile, such as `{"openai/MODEL@HOST": {"base_url": "https://HOST/v1", "model": "openai/MODEL", "max_input_tokens": 32768, "max_output_tokens": 512, "max_iterations": 6, "deadline_seconds": 180}}` |
| Secret `GKE_ROUTE_CREDENTIALS` | A JSON object that maps each route to its API key |

A run is dispatched on main for a candidate commit, the Native Qualification run that published its images, and the platform project, researcher subject and researcher issuer of the session that the evidence must come from:

```bash
gh workflow run gke-qualification.yml --repo SchmiedmayerLab/heartwood --ref main \
  -f candidate=COMMIT -f native_run=RUN -f platform_project=demo \
  -f researcher_subject=6d1f7c0a-51a4-4d0b-9c1e-0c5a6e2f0001 \
  -f researcher_issuer=https://KEYCLOAK/realms/heartwood
```

The subject is that of `researcher-one` in `tests/cluster/values-fixtures.yaml`, whom the attended run signs in as, and the issuer is the realm's address of the installation.
Right after the checkout, the workflow checks through the GitHub API that the environment requires reviewers and does not let administrators bypass them, and that one of them approved the run, and stops otherwise; the artifact keeps the line that names the approvers in `review.txt`.
It builds the qualification's images and pushes them to the environment's registry, adds their node inventory and the replacement worker image to the installed release with `helm upgrade --reuse-values`, runs the [attended worker qualification](#worker-qualification-on-other-clusters) and its collector, and removes the controller, also after a failure or a cancellation.
Before it signs in to Google Cloud, it runs the capable-model drills of each declared route on the runner's Docker, so no cloud credential file exists while they run; the job can still request its GitHub identity token in that step, and the drills keep model actions inside the native worker's containers.
It retains the artifact `release-qualification-COMMIT` for 90 days.
Its identity acts in the cluster through the ClusterRoleBinding `heartwood-qualification`, which [`gke_deployment.py deploy --qualification`](infrastructure/gke/README.md#gke-qualification-from-github) creates and keeps.
The run stops before it builds images when the identity may not administer the cluster or kubectl cannot check it.

The runs on one cluster follow this order, because each run checks the installation it finds:

1. Install the platform with the test fixtures and the published image values of the candidate, as [Cluster Tests on GKE](#cluster-tests-on-gke) shows, with `--qualification`.
2. Dispatch the workflow.
   The run leaves the qualification's staging images and node inventory in the installed values.
3. Install the published image values again in the same way, with `--qualification` again so the binding stays, before `qualify_managed_route.py record`, which refuses an installation whose staging images are not the published worker image alone.
4. Run `qualify_managed_route.py record` and `run`, as [Managed Route Qualification](#managed-route-qualification) shows.

### Restore on GKE

On GKE, the deployment tool backs up and restores between the two phases of the [restore test](#restore-stage), on a deployment with `--backup` and the test fixtures.
Both phases take the same `--restore-record` file, which holds digests of the stores and the events of the two test conversations:

```bash
uv run python ../tests/cluster/run_stage.py restore-seed --cluster-context "${context}" --cluster-profile gke \
  --staging-image "${worker}" --output ../../test-results/gke/restore-seed --restore-record restore-record.json
python3 ../tools/gke_deployment.py remove --project PROJECT --keep-backups
python3 ../tools/gke_deployment.py deploy --project PROJECT --images IMAGES --values VALUES --backup --restore BACKUP
bash ../tests/cluster/resolve-test-hosts.sh "${context}"
uv run python ../tests/cluster/run_stage.py restore-verify --cluster-context "${context}" --cluster-profile gke \
  --staging-image "${worker}" --output ../../test-results/gke/restore-verify --restore-record restore-record.json
```

`BACKUP` is the final backup that `remove --keep-backups` took and named.
After a restore from a scheduled backup, which was taken at another time than the record, `--restore-stores-only` limits the verify phase to the checks that still hold: every store is readable, the claims have their names and are bound, and sign-in works.
When that backup holds the running researcher's conversation, the phase also launches the session and checks that every worker attempt of its journal ends revoked, and that a turn the earlier worker left open reads as interrupted.

### Identity Provider Stage

The stage `identity-provider` runs `tests/cluster/test_identity_provider.py` on an installation of its own with `tests/cluster/values-identity-provider.yaml` after the fixtures and the cluster's values.
The file names a synthetic institution as the provider and describes the Secret with its client secret, which the operator creates before the installation.
The stage runs by hand on that installation, and its last test runs `helm upgrade` on the release, which the chart refuses.
The test creates the institution as the realm `synthetic-institution` of the platform's own Keycloak, signs a named administrator, a group member and a person without a project in through it, and checks the administrator role and `provider_email` in the control service's tokens, the loss of the role after leaving the group, that the person without a project sees none, that the password and profile actions show no form, a fresh sign-in at the provider, the command line's device sign-in, that an answer without `auth_time` is refused, the refusal of an upgrade that changes the provider and, with a `keycloak.url`, that the public route serves the sign-in.
It removes the realm and the accounts afterwards, also those that an interrupted run left behind, and on an installation without a provider it skips every test.

### Unschedulable Task Installation

`test_job_service.py::test_a_task_that_no_node_takes_is_reported_as_such` runs on an installation of its own with `tests/cluster/values-unschedulable-task.yaml` after the fixtures and the cluster's values, on kind or GKE.
The file adds a label that no node carries to `gpu.nodeSelector` and sets `jobs.startDeadlineSeconds` to 30 seconds.
The test submits a GPU task, whose worker pod no node can take, and expects the task to fail as one whose worker could not be scheduled on any node.
On any other installation it skips, and the other tests of `test_job_service.py` need GPU nodes, so run only this test there:

```bash
uv run pytest -c pyproject.toml --rootdir=.. \
  "../tests/cluster/test_job_service.py::test_a_task_that_no_node_takes_is_reported_as_such" \
  --cluster-context "${context}" --cluster-profile gke
```
