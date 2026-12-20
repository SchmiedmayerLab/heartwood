<#--
This source file is part of the Heartwood open-source project
SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
SPDX-License-Identifier: MIT
-->
<#import "template.ftl" as layout>
<@layout.registrationLayout; section>
    <#if section = "header">
        ${msg("pageExpiredTitle")}
    <#elseif section = "form">
        <p class="console-entry-text" id="instruction1">${msg("pageExpiredMsg1")}</p>
        <div class="${properties.kcFormButtonsClass!}">
            <a class="${properties.kcButtonClass!} ${properties.kcButtonPrimaryClass!}" id="loginContinueLink" href="${url.loginAction}">${msg("doContinue")}</a>
            <a class="${properties.kcButtonClass!} ${properties.kcButtonDefaultClass!}" id="loginRestartLink" href="${url.loginRestartFlowUrl}">${msg("restartLoginTooltip")}</a>
        </div>
    </#if>
</@layout.registrationLayout>
