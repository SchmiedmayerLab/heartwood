{{- /*
This source file is part of the Heartwood open-source project

SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)

SPDX-License-Identifier: MIT
*/ -}}

{{- /*
A client scope that adds one client to the audience of a token. Arguments: name, audience,
and consent, the text of the consent page, which shows the scope only when it is given.
*/ -}}
{{- define "heartwood.audienceScope" -}}
{{- $mapper := dict "name" "audience" "protocol" "openid-connect" "protocolMapper" "oidc-audience-mapper" "consentRequired" false "config" (dict "included.client.audience" .audience "access.token.claim" "true" "introspection.token.claim" "true") -}}
{{- $attributes := dict "include.in.token.scope" "true" "display.on.consent.screen" "false" -}}
{{- if .consent -}}
{{- $attributes = dict "include.in.token.scope" "true" "display.on.consent.screen" "true" "consent.screen.text" .consent -}}
{{- end -}}
{{- dict "name" .name "protocol" "openid-connect" "attributes" $attributes "protocolMappers" (list $mapper) | toJson -}}
{{- end }}

{{- /*
The realm that Keycloak imports at its first start.
A realm file that lists client scopes replaces the built-in ones, so
files/keycloak-client-scopes.json holds the built-in scopes of the pinned Keycloak
release, and the default scope lists below repeat that release's defaults.
*/ -}}
{{- define "heartwood.realm" -}}
{{- $scopes := .Files.Get "files/keycloak-client-scopes.json" | fromJsonArray -}}
{{- $services := list "control" "data" "jobs" -}}
{{- range $service := $services -}}
{{- $scopes = append $scopes (include "heartwood.audienceScope" (dict "name" (printf "svc-%s" $service) "audience" (printf "heartwood-%s" $service)) | fromJson) -}}
{{- end -}}
{{- /* The command line client's tokens for the platform console, which the console exchanges for the control service. */ -}}
{{- $scopes = append $scopes (include "heartwood.audienceScope" (dict "name" "svc-console" "audience" "heartwood-console" "consent" "Act as you in the Heartwood console") | fromJson) -}}
{{- $projectScopes := list -}}
{{- range $project := .Values.projects -}}
{{- $projectScopes = append $projectScopes (printf "project-%s" $project.id) -}}
{{- $scopes = append $scopes (include "heartwood.audienceScope" (dict "name" (printf "project-%s" $project.id) "audience" (printf "hw-proj-%s" $project.id)) | fromJson) -}}
{{- end -}}
{{- $defaults := list "basic" "roles" "web-origins" "acr" "profile" "email" -}}
{{- $clients := list -}}
{{- /* The control service: audience of exchanged tokens, and a service account that manages clients. */ -}}
{{- $clients = append $clients (dict "clientId" "heartwood-control" "publicClient" false "secret" "${HEARTWOOD_CONTROL_CLIENT_SECRET}" "standardFlowEnabled" false "directAccessGrantsEnabled" false "serviceAccountsEnabled" true "defaultClientScopes" (append $defaults "service_account") "optionalClientScopes" (list "kc-admin-api")) -}}
{{- range $service := list "data" "jobs" -}}
{{- $clients = append $clients (dict "clientId" (printf "heartwood-%s" $service) "bearerOnly" true) -}}
{{- end -}}
{{- $consoleHost := include "heartwood.consoleHost" . -}}
{{- /* The platform console signs people in with the authorization code flow and PKCE, which Keycloak requires of it, and exchanges their tokens for the control service. */ -}}
{{- $clients = append $clients (dict "clientId" "heartwood-console" "publicClient" false "secret" "${HEARTWOOD_CONSOLE_CLIENT_SECRET}" "standardFlowEnabled" true "directAccessGrantsEnabled" false "serviceAccountsEnabled" false "redirectUris" (list (printf "https://%s/oauth/callback" $consoleHost)) "attributes" (dict "standard.token.exchange.enabled" "true" "post.logout.redirect.uris" (printf "https://%s/" $consoleHost) "pkce.code.challenge.method" "S256") "defaultClientScopes" $defaults "optionalClientScopes" (list "svc-control")) -}}
{{- /* The command line client signs in with the device authorization grant, for one project or, with svc-console, for the console. Without full scope, its tokens name only the audiences of the requested scopes, such as one project's client, and no client of the user's default roles, such as account. */ -}}
{{- $clients = append $clients (dict "clientId" "heartwood-cli" "publicClient" true "fullScopeAllowed" false "standardFlowEnabled" false "directAccessGrantsEnabled" false "attributes" (dict "oauth2.device.authorization.grant.enabled" "true") "defaultClientScopes" $defaults "optionalClientScopes" (append $projectScopes "svc-console")) -}}
{{- /*
Keycloak creates the built-in client admin-cli of a new realm with the password grant
unless the realm file lists it, and creates the other built-in clients either way, none
of them with that grant. The platform signs nobody in with a password grant in this
realm, so the file lists admin-cli with the settings Keycloak gives it, without the grant.
*/ -}}
{{- $clients = append $clients (dict "clientId" "admin-cli" "name" "${client_admin-cli}" "enabled" true "publicClient" true "fullScopeAllowed" true "standardFlowEnabled" false "directAccessGrantsEnabled" false "alwaysDisplayInConsole" false "protocol" "openid-connect" "attributes" (dict "client.use.lightweight.access.token.enabled" "true")) -}}
{{- $serviceAccount := dict "username" "service-account-heartwood-control" "enabled" true "serviceAccountClientId" "heartwood-control" "clientRoles" (dict "realm-management" (list "manage-clients")) -}}
{{- $users := list $serviceAccount -}}
{{- /*
Synthetic researchers. The identifier of a user is the subject of its tokens, and the
registry lists members by subject. Keycloak reads each password from its environment.
*/ -}}
{{- range $index, $researcher := .Values.researchers -}}
{{- $password := dict "type" "password" "temporary" false "value" (printf "${HEARTWOOD_RESEARCHER_PASSWORD_%d}" $index) -}}
{{- $users = append $users (dict "id" $researcher.subject "username" $researcher.username "enabled" true "emailVerified" true "email" (printf "%s@example.invalid" $researcher.username) "firstName" "Synthetic" "lastName" "Researcher" "credentials" (list $password)) -}}
{{- end -}}
{{- /*
Brute-force detection: from the fifth failed sign-in of a user, Keycloak refuses that
user's sign-ins for one minute after each failure, one minute longer for every five
failures, up to fifteen minutes. Two failures within a second also lock the user for a
minute. A successful sign-in or twelve hours without a failure reset the count. The
lockout is temporary, so failures from someone else cannot disable an account for good.
*/ -}}
{{- $bruteForce := dict "bruteForceProtected" true "permanentLockout" false "maxTemporaryLockouts" 0 "bruteForceStrategy" "MULTIPLE" "failureFactor" 5 "waitIncrementSeconds" 60 "maxFailureWaitSeconds" 900 "maxDeltaTimeSeconds" 43200 "quickLoginCheckMilliSeconds" 1000 "minimumQuickLoginWaitSeconds" 60 -}}
{{- merge (dict "realm" "heartwood" "enabled" true "verifyEmail" .Values.keycloak.verifyEmail "clientScopes" $scopes "defaultDefaultClientScopes" (list "role_list" "saml_organization" "AuthnContextClassRef" "profile" "email" "roles" "web-origins" "acr" "basic") "defaultOptionalClientScopes" (list "offline_access" "address" "phone" "microprofile-jwt" "organization") "clients" $clients "users" $users) $bruteForce | toPrettyJson -}}
{{- end }}
