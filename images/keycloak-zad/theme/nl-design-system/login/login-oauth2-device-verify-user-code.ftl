<#import "template.ftl" as layout>
<#import "nldd-commons.ftl" as nldd>
<@layout.registrationLayout; section>
    <#if section == "header">
        ${msg("oauth2DeviceVerificationTitle")}
    <#elseif section == "form">
        <nldd-form>
            <form id="kc-user-verify-device-user-code-form" action="${url.oauth2DeviceVerificationAction}" method="post">
                <@nldd.field name="device_user_code" label=msg("verifyOAuth2DeviceUserCode") autocomplete="off"
                             autofocus=true/>
                <@nldd.actions submitText=msg("doSubmit")/>
            </form>
        </nldd-form>
    </#if>
</@layout.registrationLayout>
