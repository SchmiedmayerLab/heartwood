<#--
This source file is part of the Heartwood open-source project
SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
SPDX-License-Identifier: MIT
-->
<#import "template.ftl" as layout>
<@layout.registrationLayout displayMessage=false; section>
    <#if section = "header">
        ${kcSanitize(msg("errorTitle"))?no_esc}
    <#elseif section = "form">
        <p class="console-entry-notice console-entry-notice-warning" id="kc-error-message" role="alert">${kcSanitize(message.summary)?no_esc}</p>
        <#if traceId??>
            <p class="console-entry-hint" id="traceId">${msg("traceIdSupportMessage", traceId)}</p>
        </#if>
        <#if !skipLink?? && client?? && client.baseUrl?has_content>
            <div class="${properties.kcFormButtonsClass!}">
                <a class="${properties.kcButtonClass!} ${properties.kcButtonDefaultClass!}" id="backToApplication" href="${client.baseUrl}">${msg("backToApplication")}</a>
            </div>
        </#if>
    </#if>
</@layout.registrationLayout>
