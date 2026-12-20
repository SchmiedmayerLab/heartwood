<#--
This source file is part of the Heartwood open-source project
SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
SPDX-License-Identifier: MIT

The page frame of every login page: the platform console's header and column, the page's
title, Keycloak's message and the page's content. It keeps the base theme's scripts that
end a sign-in that another tab completed.
-->
<#import "mark.ftl" as brand>
<#macro registrationLayout bodyClass="" displayInfo=false displayMessage=true displayRequiredFields=false>
<!DOCTYPE html>
<html lang="${lang}"<#if realm.internationalizationEnabled> dir="${(locale.rtl)?then('rtl','ltr')}"</#if>>
<head>
    <meta charset="utf-8">
    <#if properties.meta?has_content>
        <#list properties.meta?split(' ') as meta>
            <meta name="${meta?split('==')[0]}" content="${meta?split('==')[1]}">
        </#list>
    </#if>
    <title>${msg("loginTitle", (realm.displayName!realm.name))}</title>
    <link rel="icon" type="image/svg+xml" href="${url.resourcesPath}/img/heartwood-favicon.svg">
    <#list properties.styles?split(' ') as style>
        <link href="${url.resourcesPath}/${style}" rel="stylesheet">
    </#list>
    <#list properties.scripts?split(' ') as script>
        <script src="${url.resourcesPath}/${script}"></script>
    </#list>
    <#if scripts??>
        <#list scripts as script>
            <script src="${script}"></script>
        </#list>
    </#if>
    <script type="module">
        <#outputformat "JavaScript">
        import { startSessionPolling } from ${(url.resourcesPath + "/js/authChecker.js")?c};

        startSessionPolling(${url.ssoLoginInOtherTabsUrl?c});
        </#outputformat>
    </script>
    <#if authenticationSession??>
        <script type="module">
            <#outputformat "JavaScript">
            import { checkAuthSession } from ${(url.resourcesPath + "/js/authChecker.js")?c};

            checkAuthSession(${authenticationSession.authSessionIdHash?c});
            </#outputformat>
        </script>
    </#if>
</head>
<body data-page-id="login-${pageId}">
<main class="console-entry">
    <header class="console-entry-header">
        <@brand.mark size=28/>
        <h1>${realm.displayName!realm.name}</h1>
    </header>
    <section class="console-entry-section" aria-labelledby="kc-page-title">
        <h2 id="kc-page-title"><#nested "header"></h2>
        <#if auth?has_content && auth.showUsername() && !auth.showResetCredentials()>
            <#nested "show-username">
            <p class="console-entry-text" id="kc-username">
                <strong id="kc-attempted-username">${auth.attemptedUsername}</strong>
                <a id="reset-login" href="${url.loginRestartFlowUrl}">${msg("restartLoginTooltip")}</a>
            </p>
        </#if>
        <#-- App-initiated actions do not show warnings about the need to complete the action. -->
        <#if displayMessage && message?has_content && (message.type != 'warning' || !isAppInitiatedAction??)>
            <#if message.type = 'error' || message.type = 'warning'>
                <p class="${properties.kcAlertClass!} console-entry-notice-warning" role="alert">${kcSanitize(message.summary)?no_esc}</p>
            <#else>
                <p class="${properties.kcAlertClass!}" role="status">${kcSanitize(message.summary)?no_esc}</p>
            </#if>
        </#if>
        <#nested "form">
        <#if auth?has_content && auth.showTryAnotherWayLink()>
            <form id="kc-select-try-another-way-form" action="${url.loginAction}" method="post">
                <input type="hidden" name="tryAnotherWay" value="on">
                <button class="heartwood-link" type="submit" id="try-another-way">${msg("doTryAnotherWay")}</button>
            </form>
        </#if>
        <#nested "socialProviders">
        <#if displayInfo>
            <div id="kc-info" class="console-entry-hint">
                <#nested "info">
            </div>
        </#if>
    </section>
</main>
</body>
</html>
</#macro>
