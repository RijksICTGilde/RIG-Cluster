<#import "template.ftl" as layout>
<#import "nldd-commons.ftl" as nldd>

<#-- Wat de IdpReachabilityAuthenticator toont als de identity provider geen antwoord geeft.
     De knop blijft staan: de controle is de blik van Keycloak, niet die van de gebruiker.
     Zie features/keycloak-foutmeldingen.md. -->
<@layout.registrationLayout displayMessage=false displayInfo=false; section>
    <#if section == "header">
        ${msg("loginAccountTitle")}
    <#elseif section == "form">
        <nldd-container gap="24">
            <nldd-banner variant="warning" text="${msg('zadIdpUnreachableTitle', zadIdpName)}"
                         supporting-text="${msg('zadIdpUnreachableText', zadIdpName)}"></nldd-banner>
            <@nldd.choiceForm action=url.loginAction name="tryAnyway" value="true"
                              id="kc-idp-try-anyway"
                              text=msg("zadIdpUnreachableTryAnyway", zadIdpName)/>
            <@nldd.backToApplication/>
        </nldd-container>
    </#if>
</@layout.registrationLayout>
