<#--
This source file is part of the Heartwood open-source project
SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
SPDX-License-Identifier: MIT
-->
<#import "template.ftl" as layout>
<@layout.registrationLayout displayMessage=false; section>
    <#if section = "header">
        <#if messageHeader??>
            ${kcSanitize(msg("${messageHeader}"))?no_esc}
        <#else>
            ${message.summary}
        </#if>
    <#elseif section = "form">
        <#-- Without a header of its own, the message is the page's title and is not repeated. -->
        <#if messageHeader?? || requiredActions??>
            <p class="console-entry-text" id="kc-info-message">${message.summary}<#if requiredActions??><#list requiredActions>: <strong><#items as reqActionItem>${kcSanitize(msg("requiredAction.${reqActionItem}"))?no_esc}<#sep>, </#items></strong></#list></#if></p>
        </#if>
        <#if !skipLink??>
            <#if pageRedirectUri?has_content>
                <div class="${properties.kcFormButtonsClass!}">
                    <a class="${properties.kcButtonClass!} ${properties.kcButtonDefaultClass!}" href="${pageRedirectUri}">${msg("backToApplication")}</a>
                </div>
            <#elseif actionUri?has_content>
                <div class="${properties.kcFormButtonsClass!}">
                    <a class="${properties.kcButtonClass!} ${properties.kcButtonPrimaryClass!}" href="${actionUri}">${msg("proceedWithAction")}</a>
                </div>
            <#elseif (client.baseUrl)?has_content>
                <div class="${properties.kcFormButtonsClass!}">
                    <a class="${properties.kcButtonClass!} ${properties.kcButtonDefaultClass!}" href="${client.baseUrl}">${msg("backToApplication")}</a>
                </div>
            </#if>
        </#if>
    </#if>
</@layout.registrationLayout>
