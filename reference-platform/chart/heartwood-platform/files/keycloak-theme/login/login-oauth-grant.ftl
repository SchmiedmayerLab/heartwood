<#--
This source file is part of the Heartwood open-source project
SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
SPDX-License-Identifier: MIT
-->
<#import "template.ftl" as layout>
<@layout.registrationLayout bodyClass="oauth"; section>
    <#if section = "header">
        <#if client.name?has_content>
            ${msg("oauthGrantTitle", advancedMsg(client.name))}
        <#else>
            ${msg("oauthGrantTitle", client.clientId)}
        </#if>
    <#elseif section = "form">
        <div id="kc-oauth">
            <p class="console-entry-text">${msg("oauthGrantRequest")}</p>
            <#if oauth.clientScopesRequested??>
                <ul class="heartwood-list">
                    <#list oauth.clientScopesRequested as clientScope>
                        <li>${advancedMsg(clientScope.consentScreenText)}<#if clientScope.parameterizedScopeParameter??>: <strong>${clientScope.parameterizedScopeParameter}</strong></#if></li>
                    </#list>
                </ul>
            </#if>
            <#if client.attributes.tosUri?? || client.attributes.policyUri??>
                <p class="console-entry-hint">
                    ${msg("oauthGrantInformation", (client.name?has_content)?then(advancedMsg(client.name!''), client.clientId))}
                    <#if client.attributes.tosUri??>${msg("oauthGrantReview")} <a href="${client.attributes.tosUri}" target="_blank" rel="noopener">${msg("oauthGrantTos")}</a></#if>
                    <#if client.attributes.policyUri??>${msg("oauthGrantReview")} <a href="${client.attributes.policyUri}" target="_blank" rel="noopener">${msg("oauthGrantPolicy")}</a></#if>
                </p>
            </#if>
            <form action="${url.oauthAction}" method="POST">
                <input type="hidden" name="code" value="${oauth.code}">
                <div class="${properties.kcFormButtonsClass!}">
                    <input class="${properties.kcButtonClass!} ${properties.kcButtonPrimaryClass!}" name="accept" id="kc-login" type="submit" value="${msg("doAccept")}">
                    <input class="${properties.kcButtonClass!} ${properties.kcButtonDefaultClass!}" name="cancel" id="kc-cancel" type="submit" value="${msg("doDecline")}">
                </div>
            </form>
        </div>
    </#if>
</@layout.registrationLayout>
