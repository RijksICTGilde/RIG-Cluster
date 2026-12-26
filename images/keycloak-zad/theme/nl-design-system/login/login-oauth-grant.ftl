<#import "template.ftl" as layout>
<#import "nldd-commons.ftl" as nldd>
<#-- `session_code` is the field the consent endpoint reads; the base template of 26.8.3 still posts `code`. -->
<#macro consentForm name id text appearance="secondary">
    <@nldd.choiceForm action=url.oauthAction name=name value="true" id=id text=text appearance=appearance>
        <input type="hidden" name="session_code" value="${oauth.code}"/>
    </@nldd.choiceForm>
</#macro>
<#assign clientName = client.name?has_content?then(advancedMsg(client.name!""), client.clientId)>
<@layout.registrationLayout bodyClass="oauth"; section>
    <#if section == "header">
        <#if client.attributes.logoUri??>
            <img id="kc-client-logo" src="${client.attributes.logoUri}" alt=""/>
        </#if>
        ${msg("oauthGrantTitle", clientName)}
    <#elseif section == "form">
        <nldd-container id="kc-oauth" gap="16">
            <#if zadDeviceUserCode??>
                <@nldd.instruction>${msg("zadDeviceUserCodeCheck", msg("doNo"))}</@nldd.instruction>
                <nldd-box>
                    <nldd-container padding="16">
                        <nldd-text id="kc-device-user-code" size="lg" weight="bold">${zadDeviceUserCode}</nldd-text>
                    </nldd-container>
                </nldd-box>
            </#if>
            <nldd-title size="5" heading-level="2" text="${msg('oauthGrantRequest')}"></nldd-title>
            <#if oauth.clientScopesRequested??>
                <nldd-rich-text>
                    <ul>
                        <#list oauth.clientScopesRequested as clientScope>
                            <li>${advancedMsg(clientScope.consentScreenText)}<#if clientScope.parameterizedScopeParameter??>: <strong>${clientScope.parameterizedScopeParameter}</strong></#if></li>
                        </#list>
                    </ul>
                </nldd-rich-text>
            </#if>
            <#if client.attributes.policyUri?? || client.attributes.tosUri??>
                <nldd-rich-text>
                    <p>
                        ${msg("oauthGrantInformation", clientName)}
                        <#if client.attributes.tosUri??>
                            ${msg("oauthGrantReview")}
                            <a href="${client.attributes.tosUri}" target="_blank" rel="noopener">${msg("oauthGrantTos")}</a>
                        </#if>
                        <#if client.attributes.policyUri??>
                            ${msg("oauthGrantReview")}
                            <a href="${client.attributes.policyUri}" target="_blank" rel="noopener">${msg("oauthGrantPolicy")}</a>
                        </#if>
                    </p>
                </nldd-rich-text>
            </#if>
            <nldd-container gap="8">
                <@consentForm name="accept" id="kc-login" appearance="primary" text=msg("doYes")/>
                <@consentForm name="cancel" id="kc-cancel" text=msg("doNo")/>
            </nldd-container>
        </nldd-container>
    </#if>
</@layout.registrationLayout>
