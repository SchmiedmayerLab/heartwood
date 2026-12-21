<#--
This source file is part of the Heartwood open-source project
SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
SPDX-License-Identifier: MIT
-->
<#import "template.ftl" as layout>
<@layout.registrationLayout; section>
    <#if section = "header">
        ${msg("logoutConfirmTitle")}
    <#elseif section = "form">
        <p class="console-entry-text">${msg("logoutConfirmHeader")}</p>
        <form action="${url.logoutConfirmAction}" method="POST" onsubmit="confirmLogout.disabled = true; return true;">
            <input type="hidden" name="session_code" value="${logoutConfirm.code}">
            <div class="${properties.kcFormButtonsClass!}">
                <input class="${properties.kcButtonClass!} ${properties.kcButtonPrimaryClass!}" name="confirmLogout" id="kc-logout" type="submit" value="${msg("doLogout")}">
                <#if !logoutConfirm.skipLink && (client.baseUrl)?has_content>
                    <a class="${properties.kcButtonClass!} ${properties.kcButtonDefaultClass!}" href="${client.baseUrl}">${msg("backToApplication")}</a>
                </#if>
            </div>
        </form>
    </#if>
</@layout.registrationLayout>
