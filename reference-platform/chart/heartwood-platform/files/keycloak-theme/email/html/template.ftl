<#--
This source file is part of the Heartwood open-source project
SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
SPDX-License-Identifier: MIT

The frame of every HTML email: the console's colors and column in a table layout with
inline styles and no external resources. The message body comes from Keycloak's
localized messages; its paragraphs and links receive inline styles here, so each link
reads as the console's primary button. Mail clients that support the dark appearance
take the console's dark colors.
-->
<#macro emailLayout>
<#assign font = "Inter, ui-sans-serif, system-ui, -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif">
<#assign content><#nested></#assign>
<#assign content = content?markup_string
    ?replace("<p>", "<p style=\"margin: 0 0 12px; line-height: 1.5;\">")
    ?replace("<a ", "<a style=\"display: inline-block; padding: 10px 16px; border-radius: 6px; background-color: #0b694d; color: #ffffff; font-weight: 500; text-decoration: none; overflow-wrap: anywhere;\" ")>
<!DOCTYPE html>
<html lang="${locale.language}" dir="${(ltr)?then('ltr','rtl')}">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="color-scheme" content="light dark">
<meta name="supported-color-schemes" content="light dark">
<style>
@media (prefers-color-scheme: dark) {
  body, .heartwood-page { background-color: #0a0a0a !important; }
  .heartwood-text { color: #f5f5f7 !important; }
  .heartwood-text a { background-color: #4cc792 !important; color: #07140e !important; }
}
</style>
</head>
<body style="margin: 0; padding: 0; background-color: #f7f7f8;">
<table role="presentation" class="heartwood-page" width="100%" cellpadding="0" cellspacing="0" border="0" style="background-color: #f7f7f8;">
<tr>
<td align="center" style="padding: 48px 16px;">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="max-width: 720px;">
<tr>
<td class="heartwood-text" style="padding: 0 0 32px; font-family: ${font}; font-size: 24px; font-weight: 600; line-height: 1.25; color: #1d1d1f;">${realmName!""}</td>
</tr>
<tr>
<td class="heartwood-text" style="font-family: ${font}; font-size: 16px; line-height: 1.5; color: #1d1d1f;">
${content?no_esc}
</td>
</tr>
</table>
</td>
</tr>
</table>
</body>
</html>
</#macro>
