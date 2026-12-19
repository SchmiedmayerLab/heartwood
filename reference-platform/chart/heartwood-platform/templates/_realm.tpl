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
The client of the platform console and the addresses to which Keycloak returns the
browser after a sign-in and a sign-out, all on console.host, as JSON. The realm file
creates the client with them, and the control service writes them into the existing
client at each start, because Keycloak keeps an imported realm.
*/ -}}
{{- define "heartwood.consoleClient" -}}
{{- $host := include "heartwood.consoleHost" . -}}
{{- dict "client_id" "heartwood-console" "redirect_uri" (printf "https://%s/oauth/callback" $host) "post_logout_redirect_uri" (printf "https://%s/" $host) | toJson -}}
{{- end }}

{{- /*
The realm that Keycloak imports at its first start.
A realm file that lists client scopes replaces the built-in ones, so
files/keycloak-client-scopes.json holds the built-in scopes of the pinned Keycloak
release, and the default scope lists below repeat that release's defaults.
*/ -}}
{{- define "heartwood.realm" -}}
{{- $scopes := .Files.Get "files/keycloak-client-scopes.json" | fromJsonArray -}}
{{- $provider := include "heartwood.identityProvider" . | fromJson -}}
{{- $services := list "control" "data" "jobs" -}}
{{- range $service := $services -}}
{{- $scope := include "heartwood.audienceScope" (dict "name" (printf "svc-%s" $service) "audience" (printf "heartwood-%s" $service)) | fromJson -}}
{{- /* The control service's tokens carry the email address that the identity provider released at the sign-in. */ -}}
{{- if and $provider (eq $service "control") -}}
{{- $_ := set $scope "protocolMappers" (append $scope.protocolMappers $provider.emailMapper) -}}
{{- end -}}
{{- $scopes = append $scopes $scope -}}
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
{{- $consoleClient := include "heartwood.consoleClient" . | fromJson -}}
{{- /* The platform console signs people in with the authorization code flow and PKCE, which Keycloak requires of it, and exchanges their tokens for the control service. */ -}}
{{- $console := dict "clientId" $consoleClient.client_id "name" "Heartwood Console" "publicClient" false "secret" "${HEARTWOOD_CONSOLE_CLIENT_SECRET}" "standardFlowEnabled" true "directAccessGrantsEnabled" false "serviceAccountsEnabled" false "redirectUris" (list $consoleClient.redirect_uri) "attributes" (dict "standard.token.exchange.enabled" "true" "post.logout.redirect.uris" $consoleClient.post_logout_redirect_uri "pkce.code.challenge.method" "S256") "defaultClientScopes" $defaults "optionalClientScopes" (list "svc-control") -}}
{{- /* With an identity provider, the console's tokens carry the administrators' realm role through an explicit scope mapping and no other role. */ -}}
{{- if $provider -}}
{{- $_ := set $console "fullScopeAllowed" false -}}
{{- end -}}
{{- $clients = append $clients $console -}}
{{- /* The command line client signs in with the device authorization grant, for one project or, with svc-console, for the console. Without full scope, its tokens name only the audiences of the requested scopes, such as one project's client, and no client of the user's default roles, such as account. */ -}}
{{- $clients = append $clients (dict "clientId" "heartwood-cli" "name" "Heartwood command line" "publicClient" true "fullScopeAllowed" false "standardFlowEnabled" false "directAccessGrantsEnabled" false "attributes" (dict "oauth2.device.authorization.grant.enabled" "true") "defaultClientScopes" $defaults "optionalClientScopes" (append $projectScopes "svc-console")) -}}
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
{{- /*
Keycloak lets an administrator without manage-realm, such as the control service with
manage-clients, write only the protocol mapper types this attribute lists. The control
service creates the scope of a project added later with its audience mapper.
*/ -}}
{{- $realmAttributes := dict "allowedProtocolMapperTypesForClientAdministrators" "oidc-audience-mapper" -}}
{{- /* The Heartwood themes of templates/keycloak.yaml give Keycloak's pages and emails the console's look. */ -}}
{{- $realm := merge (dict "realm" "heartwood" "displayName" "Heartwood" "loginTheme" "heartwood" "emailTheme" "heartwood" "enabled" true "attributes" $realmAttributes "verifyEmail" .Values.keycloak.verifyEmail "clientScopes" $scopes "defaultDefaultClientScopes" (list "role_list" "saml_organization" "AuthnContextClassRef" "profile" "email" "roles" "web-origins" "acr" "basic") "defaultOptionalClientScopes" (list "offline_access" "address" "phone" "microprofile-jwt" "organization") "clients" $clients "users" $users) $bruteForce -}}
{{- if $provider -}}
{{- $realm = merge $realm (omit $provider "emailMapper") -}}
{{- end -}}
{{- $realm | toPrettyJson -}}
{{- end }}

{{- /*
The realm role that grants the administrator role of the control service, which the
identity provider's claims give at each sign-in.
*/ -}}
{{- define "heartwood.administratorRole" -}}heartwood-administrator{{- end }}

{{- /* The claim of the control service's tokens with the email address that the identity provider released. */ -}}
{{- define "heartwood.providerEmailClaim" -}}provider_email{{- end }}

{{- /*
The parts of the realm with which Keycloak delegates every sign-in to one OpenID Connect
identity provider, as JSON, or the empty object without keycloak.identityProvider.alias.

The browser flow keeps a live Keycloak session and otherwise sends the browser to the
provider; it has no password form, so a failed redirect ends the sign-in. Keycloak takes
the time of the person's sign-in from the provider's auth_time, refuses every answer whose
identity token carries none, and forwards a client's max_age, refusing an answer whose
auth_time is older. A first sign-in
creates the account from the provider's claims without a form, also without an email
address or a name, and ends with an error when another account has the same user name or
email address, without linking to it. Every required action is disabled, so no account
enters a password, a second factor or any profile value in Keycloak. The provider's claims set the
names and the email address at each sign-in, and its mappers set the administrators' realm
role and the session note with the email address it released. The client secret stays in
Keycloak's file vault: the realm names it, and Keycloak reads the file at each use.
emailMapper is the protocol mapper that puts that address into the control service's
tokens.
*/ -}}
{{- define "heartwood.identityProvider" -}}
{{- $values := .Values.keycloak.identityProvider -}}
{{- if not $values.alias -}}
{{- $set := dict "displayName" $values.displayName "issuer" $values.issuer "authorizationUrl" $values.authorizationUrl "tokenUrl" $values.tokenUrl "userInfoUrl" $values.userInfoUrl "jwksUrl" $values.jwksUrl "clientId" $values.clientId "clientSecretName" $values.clientSecretName "emailDomains" $values.emailDomains "inCluster" $values.inCluster "administrators.values" $values.administrators.values "administratorGroups.values" $values.administratorGroups.values -}}
{{- range $key := keys $set | sortAlpha -}}
{{- if get $set $key -}}
{{- fail (printf "keycloak.identityProvider.%s is set without keycloak.identityProvider.alias, which turns the identity provider on" $key) -}}
{{- end -}}
{{- end -}}
{{- dict | toJson -}}
{{- else -}}
{{- if .Values.researchers -}}
{{- fail "researchers must be empty with keycloak.identityProvider.alias: the realm has no local accounts" -}}
{{- end -}}
{{- if .Values.keycloak.verifyEmail -}}
{{- fail "keycloak.verifyEmail must be false with keycloak.identityProvider.alias: the realm sends no verification mail" -}}
{{- end -}}
{{- if not (or $values.administrators.values $values.administratorGroups.values .Values.control.administrators) -}}
{{- fail "keycloak.identityProvider needs an administrator: name one in keycloak.identityProvider.administrators.values, keycloak.identityProvider.administratorGroups.values or control.administrators" -}}
{{- end -}}
{{- range $key, $value := omit $values "administrators" "administratorGroups" "scopes" -}}
{{- if contains "${" (toString $value) -}}
{{- fail (printf "keycloak.identityProvider.%s must not contain ${, which Keycloak replaces at import" $key) -}}
{{- end -}}
{{- end -}}
{{- $alias := $values.alias -}}
{{- $config := dict "syncMode" "FORCE" "clientAuthMethod" "client_secret_basic" "clientSecret" "${vault.identity-provider-client-secret}" "pkceEnabled" "true" "pkceMethod" "S256" "validateSignature" "true" "useJwksUrl" "true" "disableUserInfo" "false" "backchannelSupported" "false" "passMaxAge" "true" "filteredByClaim" "true" "claimFilterName" "auth_time" "claimFilterValue" "[0-9]{1,10}" "loginHint" "false" "acceptsPromptNoneForwardFromClient" "false" "defaultScope" (join " " $values.scopes) -}}
{{- range $name := list "issuer" "authorizationUrl" "tokenUrl" "userInfoUrl" "jwksUrl" "clientId" -}}
{{- $_ := set $config $name (required (printf "keycloak.identityProvider.%s is required with keycloak.identityProvider.alias" $name) (index $values $name)) -}}
{{- end -}}
{{- if not (has "openid" $values.scopes) -}}
{{- fail "keycloak.identityProvider.scopes must include openid" -}}
{{- end -}}
{{- $_ := required "keycloak.identityProvider.clientSecretName must name the operator's Secret with the client secret" $values.clientSecretName -}}
{{- $provider := dict "alias" $alias "displayName" ($values.displayName | default $alias) "providerId" "oidc" "enabled" true "trustEmail" true "storeToken" false "addReadTokenRoleOnCreate" false "linkOnly" false "hideOnLogin" true "firstBrokerLoginFlowAlias" "heartwood first broker login" "config" $config -}}
{{- $role := include "heartwood.administratorRole" . -}}
{{- /* The email address the provider released, as a note of the Keycloak session. */ -}}
{{- /* Without emailDomains, any address; otherwise only an address in one of these domains, compared without regard to case. */ -}}
{{- $address := ".+" -}}
{{- with $values.emailDomains -}}
{{- $domains := list -}}
{{- range $domain := . -}}
{{- $domains = append $domains (regexQuoteMeta $domain) -}}
{{- end -}}
{{- $address = printf "(?i)[^@\\s]+@(%s)" (join "|" $domains) -}}
{{- end -}}
{{- $mappers := list (dict "name" "provider email" "identityProviderAlias" $alias "identityProviderMapper" "oidc-user-session-note-idp-mapper" "config" (dict "syncMode" "FORCE" "claims" (list (dict "key" "email" "value" $address) | toJson) "are.claim.values.regex" "true")) -}}
{{- range $index, $value := $values.administrators.values -}}
{{- $mappers = append $mappers (dict "name" (printf "administrator %d" $index) "identityProviderAlias" $alias "identityProviderMapper" "oidc-role-idp-mapper" "config" (dict "syncMode" "FORCE" "claim" $values.administrators.claim "claim.value" $value "role" $role)) -}}
{{- end -}}
{{- range $index, $value := $values.administratorGroups.values -}}
{{- $mappers = append $mappers (dict "name" (printf "administrator group %d" $index) "identityProviderAlias" $alias "identityProviderMapper" "oidc-role-idp-mapper" "config" (dict "syncMode" "FORCE" "claim" $values.administratorGroups.claim "claim.value" $value "role" $role)) -}}
{{- end -}}
{{- $execution := dict "authenticatorFlow" false "userSetupAllowed" false -}}
{{- $browser := dict "alias" "heartwood browser" "description" "A live Keycloak session, or the identity provider" "providerId" "basic-flow" "topLevel" true "builtIn" false "authenticationExecutions" (list (merge (dict "authenticator" "auth-cookie" "requirement" "ALTERNATIVE" "priority" 10) $execution) (merge (dict "authenticator" "identity-provider-redirector" "authenticatorConfig" "heartwood identity provider" "requirement" "ALTERNATIVE" "priority" 20) $execution)) -}}
{{- $firstSignIn := dict "alias" "heartwood first broker login" "description" "An account from the identity provider's claims, without a form and without linking to another account" "providerId" "basic-flow" "topLevel" true "builtIn" false "authenticationExecutions" (list (merge (dict "authenticator" "idp-create-user-if-unique" "authenticatorConfig" "heartwood create user" "requirement" "REQUIRED" "priority" 10) $execution)) -}}
{{- $configs := list (dict "alias" "heartwood identity provider" "config" (dict "defaultProvider" $alias)) (dict "alias" "heartwood create user" "config" (dict "require.password.update.after.registration" "false")) -}}
{{- /*
Every required action that Keycloak 26.8 registers in a new realm, disabled, so that no
account can be asked for, or ask itself through kc_action for, a password, a second
factor, a profile or email change or an account link. A realm file with this list gets
only these actions, and a later Keycloak release that adds an action to existing realms
adds it after them.
*/ -}}
{{- $actions := list -}}
{{- range $index, $action := list (list "VERIFY_EMAIL" "Verify Email") (list "UPDATE_PROFILE" "Update Profile") (list "CONFIGURE_TOTP" "Configure OTP") (list "UPDATE_PASSWORD" "Update Password") (list "TERMS_AND_CONDITIONS" "Terms and Conditions") (list "delete_account" "Delete Account") (list "delete_credential" "Delete Credential") (list "update_user_locale" "Update User Locale") (list "UPDATE_EMAIL" "Update Email") (list "CONFIGURE_RECOVERY_AUTHN_CODES" "Recovery Authentication Codes") (list "webauthn-register" "Webauthn Register") (list "webauthn-register-passwordless" "Webauthn Register Passwordless") (list "VERIFY_PROFILE" "Verify Profile") (list "idp_link" "Linking Identity Provider") -}}
{{- $actions = append $actions (dict "alias" (index $action 0) "name" (index $action 1) "providerId" (index $action 0) "enabled" false "defaultAction" false "priority" (mul 10 (add1 $index)) "config" dict) -}}
{{- end -}}
{{- $emailMapper := dict "name" "provider email" "protocol" "openid-connect" "protocolMapper" "oidc-usersessionmodel-note-mapper" "consentRequired" false "config" (dict "user.session.note" "email" "claim.name" (include "heartwood.providerEmailClaim" .) "jsonType.label" "String" "access.token.claim" "true" "id.token.claim" "false" "userinfo.token.claim" "false" "introspection.token.claim" "true") -}}
{{- dict "identityProviders" (list $provider) "identityProviderMappers" $mappers "roles" (dict "realm" (list (dict "name" $role "description" "The administrator role of the Heartwood control service"))) "scopeMappings" (list (dict "client" "heartwood-console" "roles" (list $role))) "authenticationFlows" (list $browser $firstSignIn) "authenticatorConfig" $configs "browserFlow" "heartwood browser" "requiredActions" $actions "ssoSessionMaxLifespan" (int .Values.keycloak.sessionMaxSeconds) "emailMapper" $emailMapper | toJson -}}
{{- end -}}
{{- end }}

{{- /*
Refuse a realm file whose identity provider settings differ from those of the installed
realm file, which Keycloak imported and keeps. Arguments: context; installed, the
installed realm file; installedChart, the chart label of its ConfigMap, or empty.
*/ -}}
{{- define "heartwood.importedRealm" -}}
{{- $installed := .installed | default "{}" | fromJson -}}
{{- $rendered := include "heartwood.realm" .context | fromJson -}}
{{- $differing := list -}}
{{- range $key := list "identityProviders" "identityProviderMappers" "authenticationFlows" "authenticatorConfig" "browserFlow" "requiredActions" "roles" "scopeMappings" "ssoSessionMaxLifespan" -}}
{{- if ne (get $installed $key | toJson) (get $rendered $key | toJson) -}}
{{- $differing = append $differing $key -}}
{{- end -}}
{{- end -}}
{{- if $differing -}}
{{- $chart := printf "%s-%s" $.context.Chart.Name $.context.Chart.Version -}}
{{- $cause := "" -}}
{{- if and .installedChart (ne .installedChart $chart) -}}
{{- $cause = printf " The installed realm file comes from the chart %s and this one is %s, whose realm file may differ without a change of the values." .installedChart $chart -}}
{{- end -}}
{{- fail (printf "the realm file differs from the one that Keycloak imported, which Keycloak keeps, in %s: the values or the chart changed.%s To change the provider's settings, apply the change through Keycloak's admin API, delete the ConfigMap keycloak-realm and upgrade. To add or remove the identity provider, install anew: uninstall, delete the release's volume claims, which hold Keycloak's, LiteLLM's and the control service's data, and install again." (join ", " $differing) $cause) -}}
{{- end -}}
{{- end }}
