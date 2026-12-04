# Foutmeldingen van Keycloak

Op 4 december 2026 lag de DNS van SSO Rijk eruit: de drie nameservers van `overheid-i.nl` (`ns1` tot en met `ns3.ssonet.nl`) gaven geen antwoord. Gebruikers kregen van Keycloak "Er is een fout opgetreden. Er is een interne serverfout opgetreden.", wat niets zegt over wat er mis is of wat ze kunnen doen.

Deze feature heeft twee delen:

1. **Foutteksten in gewone taal.** Het thema overschrijft de kale teksten van Keycloak voor een interne fout en voor de fouten van de broker, en de foutpagina toont een tijdstip.
2. **Een pagina als de identity provider niet antwoordt.** In de browser-flow van `rig-platform` staat een controle vóór de redirect naar SSO Rijk. Antwoordt SSO Rijk niet, dan ziet de gebruiker een pagina die dat zegt, in plaats van een foutmelding van de browser.

## 1. Foutteksten in gewone taal

De teksten staan in `images/keycloak-zad/theme/nl-design-system/login/messages/messages_{nl,en}.properties`. `error.ftl` toont ze ongewijzigd, plus een regel met het tijdstip (`errorTime`), zodat een melding bij support de regel in de log van Keycloak terugvindt.

| Sleutel van Keycloak | Wanneer |
|---|---|
| `internalServerError` | Een exception zonder eigen foutpad |
| `couldNotSendAuthenticationRequestMessage`, `unexpectedErrorHandlingRequestMessage` | Het verzoek naar de identity provider lukt niet |
| `unexpectedErrorHandlingResponseMessage`, `identityProviderInvalidResponseMessage` | Het antwoord van de identity provider is niet te verwerken |
| `identityProviderUnexpectedErrorMessage`, `identityProviderAuthenticationFailedMessage` | Inloggen bij de identity provider mislukt |

**De teksten noemen geen SSO Rijk.** Het thema geldt ook in de projectrealms, en daar is de identity provider `rig-platform`, niet SSO Rijk. Ze zeggen "de inlogdienst".

**Het thema kent alleen de sleutel, niet de oorzaak.** Een `internalServerError` kan van alles zijn, dus die tekst zegt niet dat SSO Rijk stuk is. Dat zegt alleen de pagina van deel 2, en die weet het omdat hij het meet.

De teksten tonen geen technische details. Wat er mis ging staat in de log van Keycloak.

## 2. De pagina als de identity provider niet antwoordt

```
External IDP Redirector (browser-flow van rig-platform)
   +-- auth-cookie                     ALTERNATIVE   een lopende sessie gaat door
   +-- zad-idp-reachability            ALTERNATIVE   antwoordt SSO Rijk? zo nee: de pagina
   +-- identity-provider-redirector    ALTERNATIVE   naar SSO Rijk
```

De authenticator `zad-idp-reachability` zoekt de login-URL van identity provider `sso-rijk` op (`singleSignOnServiceUrl` bij SAML, `authorizationUrl` bij OIDC, zoals in de sandbox) en kijkt of die host oplost en een TCP-verbinding aanneemt.

| Uitkomst | Wat de gebruiker ziet |
|---|---|
| Host antwoordt | Niets: de flow gaat door naar de redirector |
| Naam lost niet op, verbinding geweigerd, of geen antwoord binnen 3 seconden | De pagina "SSO Rijk is nu niet bereikbaar", met de knop "Toch inloggen met SSO Rijk" |
| Geen identity provider `sso-rijk` in de realm, of geen URL die te lezen is | Niets: de flow gaat door |

**De controle laat door als hij twijfelt.** Alleen een mislukte lookup, een geweigerde verbinding of een timeout telt als onbereikbaar.

**De knop blijft altijd staan.** De controle is de blik van Keycloak in het cluster, niet die van de gebruiker. Op 22 oktober 2026 werkte SSO Rijk vanuit Citrix wel en van buiten niet. De knop doet een POST naar de flow, en de flow gaat dan door naar de redirector.

**De uitkomst wordt 30 seconden onthouden**, per host en per Keycloak-pod. Een verlopen uitkomst kost één controle, niet één per wachtende login.

**De controle zet de storingsstand niet aan.** Inloggen met een code per mail blijft een besluit van een platformbeheerder; zie [sso-rijk-uitwijk.md](sso-rijk-uitwijk.md) en `docs/operations/sso-rijk-is-stuk.md`.

### Wat de controle meldt

- In de log van Keycloak een `WARN` op het moment dat de host niet meer antwoordt, en een `INFO` als hij weer antwoordt. Eén regel per omslag, niet per login.
- De teller `rig_keycloak_idp_unreachable_total{realm, idp}` telt de logins die de pagina kregen; zie [keycloak-rig-metrics.md](keycloak-rig-metrics.md). Een alert daarop is nog niet ingericht.

### Hoe de controle in de flow komt

De blauwdrukken van `rig-platform` (`opi/configs/keycloak/bootstrap.yaml`, `-sandbox` en `-local`) zetten `idpReachabilityCheck: true` op de flow "External IDP Redirector". De yaml-handler roept dan `KeycloakConnector.ensure_idp_reachability_check` aan. Die zet de controle op de prioriteit van de cookie plus 10 en de redirector op de cookie plus 20: in een bestaande flow staat de redirector direct na de cookie, dus zonder die verschuiving komt de controle erachter terecht.

Een projectrealm krijgt de controle niet. Zijn identity provider is `rig-platform`, ons eigen Keycloak.

Draait er een Keycloak-image zonder de authenticator, dan slaat de connector de stap over en logt hij een waarschuwing, zoals bij de magic link. De image moet dus eerst gebouwd en gepind zijn: zie [keycloak-eigen-image.md](keycloak-eigen-image.md) en `docs/operations/uitrollen.md`.

## Waar het staat

| Wat | Waar |
|---|---|
| De authenticator en de controle | `images/keycloak-zad/extensions/custom-mapper/src/main/java/nl/minbzk/rig/keycloak/reachability/` |
| De pagina | `images/keycloak-zad/theme/nl-design-system/login/zad-idp-unreachable.ftl` |
| De teksten | `images/keycloak-zad/theme/nl-design-system/login/messages/messages_{nl,en}.properties` |
| Het tijdstip op de foutpagina | `images/keycloak-zad/theme/nl-design-system/login/error.ftl` |
| De stap in de flow plaatsen | `KeycloakConnector.ensure_idp_reachability_check` |
| Toetsen | `tests/test_keycloak_idp_reachability.py`, de Java-toetsen in `reachability/`, en `test_ensure_idp_reachability_check_runs_before_the_redirector` in de groep `keycloak_live` |
