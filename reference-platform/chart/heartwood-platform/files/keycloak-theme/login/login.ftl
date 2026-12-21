<#--
This source file is part of the Heartwood open-source project
SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
SPDX-License-Identifier: MIT

The password form of a realm without an identity provider. A realm without a password
credential shows only the listed identity providers.
-->
<#import "template.ftl" as layout>
<#assign failed = messagesPerField.existsError('username','password')>
<@layout.registrationLayout displayMessage=!failed displayInfo=realm.password && realm.registrationAllowed && !registrationDisabled??; section>
    <#if section = "header">
        ${msg("loginAccountTitle")}
    <#elseif section = "form">
        <#if realm.password>
            <form id="kc-form-login" class="${properties.kcFormClass!}" onsubmit="login.disabled = true; return true;" action="${url.loginAction}" method="post">
                <#if failed>
                    <p class="console-entry-notice console-entry-notice-warning" id="input-error" role="alert">${kcSanitize(messagesPerField.getFirstError('username','password'))?no_esc}</p>
                </#if>
                <#if !usernameHidden??>
                    <div class="${properties.kcFormGroupClass!}">
                        <label for="username" class="${properties.kcLabelClass!}"><#if !realm.loginWithEmailAllowed>${msg("username")}<#elseif !realm.registrationEmailAsUsername>${msg("usernameOrEmail")}<#else>${msg("email")}</#if></label>
                        <input id="username" class="${properties.kcInputClass!}" name="username" value="${(login.username!'')}" type="text" autofocus autocomplete="username" dir="ltr"<#if failed> aria-invalid="true" aria-describedby="input-error"</#if>>
                    </div>
                </#if>
                <div class="${properties.kcFormGroupClass!}">
                    <label for="password" class="${properties.kcLabelClass!}">${msg("password")}</label>
                    <input id="password" class="${properties.kcInputClass!}" name="password" type="password" autocomplete="current-password" dir="ltr"<#if usernameHidden??> autofocus</#if><#if failed> aria-invalid="true" aria-describedby="input-error"</#if>>
                </div>
                <#if (realm.rememberMe && !usernameHidden??) || realm.resetPasswordAllowed>
                    <div class="${properties.kcFormOptionsClass!}">
                        <#if realm.rememberMe && !usernameHidden??>
                            <label class="${properties.kcLabelClass!}"><input id="rememberMe" name="rememberMe" type="checkbox"<#if login.rememberMe??> checked</#if>> ${msg("rememberMe")}</label>
                        </#if>
                        <#if realm.resetPasswordAllowed>
                            <a href="${url.loginResetCredentialsUrl}">${msg("doForgotPassword")}</a>
                        </#if>
                    </div>
                </#if>
                <div class="${properties.kcFormButtonsClass!}">
                    <input type="hidden" id="id-hidden-input" name="credentialId"<#if auth.selectedCredential?has_content> value="${auth.selectedCredential}"</#if>>
                    <input class="${properties.kcButtonClass!} ${properties.kcButtonPrimaryClass!}" name="login" id="kc-login" type="submit" value="${msg("doLogIn")}">
                </div>
            </form>
        </#if>
    <#elseif section = "info">
        ${msg("noAccount")} <a href="${url.registrationUrl}">${msg("doRegister")}</a>
    <#elseif section = "socialProviders">
        <#if social?? && social.providers?has_content>
            <div class="${properties.kcFormButtonsClass!}" id="kc-social-providers">
                <#list social.providers as p>
                    <a class="${properties.kcButtonClass!} ${properties.kcButtonDefaultClass!}" id="social-${p.alias}" href="${p.loginUrl}">${p.displayName!}</a>
                </#list>
            </div>
        </#if>
    </#if>
</@layout.registrationLayout>
