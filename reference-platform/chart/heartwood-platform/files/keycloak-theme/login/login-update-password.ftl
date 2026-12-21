<#--
This source file is part of the Heartwood open-source project
SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
SPDX-License-Identifier: MIT

The new password of a local account, which an administrator can request by email.
-->
<#import "template.ftl" as layout>
<@layout.registrationLayout displayMessage=!messagesPerField.existsError('password','password-confirm'); section>
    <#if section = "header">
        ${msg("updatePasswordTitle")}
    <#elseif section = "form">
        <form id="kc-passwd-update-form" class="${properties.kcFormClass!}" onsubmit="login.disabled = true; return true;" action="${url.loginAction}" method="post">
            <#list ["password", "password-confirm"] as field>
                <#if messagesPerField.existsError(field)>
                    <p class="console-entry-notice console-entry-notice-warning" id="input-error-${field}" role="alert">${kcSanitize(messagesPerField.get(field))?no_esc}</p>
                </#if>
            </#list>
            <div class="${properties.kcFormGroupClass!}">
                <label for="password-new" class="${properties.kcLabelClass!}">${msg("passwordNew")}</label>
                <input type="password" id="password-new" name="password-new" class="${properties.kcInputClass!}" autofocus autocomplete="new-password" dir="ltr"<#if messagesPerField.existsError('password')> aria-invalid="true" aria-describedby="input-error-password"</#if>>
            </div>
            <div class="${properties.kcFormGroupClass!}">
                <label for="password-confirm" class="${properties.kcLabelClass!}">${msg("passwordConfirm")}</label>
                <input type="password" id="password-confirm" name="password-confirm" class="${properties.kcInputClass!}" autocomplete="new-password" dir="ltr"<#if messagesPerField.existsError('password-confirm')> aria-invalid="true" aria-describedby="input-error-password-confirm"</#if>>
            </div>
            <div class="${properties.kcFormOptionsClass!}">
                <label class="${properties.kcLabelClass!}"><input type="checkbox" id="logout-sessions" name="logout-sessions" value="on"> ${msg("logoutOtherSessions")}</label>
            </div>
            <div class="${properties.kcFormButtonsClass!}">
                <input name="login" class="${properties.kcButtonClass!} ${properties.kcButtonPrimaryClass!}" type="submit" value="${msg("doSubmit")}">
                <#if isAppInitiatedAction??>
                    <button class="${properties.kcButtonClass!} ${properties.kcButtonDefaultClass!}" type="submit" name="cancel-aia" value="true">${msg("doCancel")}</button>
                </#if>
            </div>
        </form>
    </#if>
</@layout.registrationLayout>
