# Authorization Wall

## What it is

The `authorization-wall` is a service that puts an authentication proxy in front of a web application. It is designed for static websites or applications that have no backend capable of handling OIDC authentication themselves. When enabled, unauthenticated users are redirected to Keycloak for login before they can access the application.

## How it works

An [oauth2-proxy](https://oauth2-proxy.github.io/oauth2-proxy/) sidecar container is added to the application's deployment. All incoming traffic is routed through the proxy (port 4180) instead of directly to the application. The proxy handles the complete OIDC flow with Keycloak:

```
Browser → ingress → service:4180 → oauth2-proxy (sidecar) → app (localhost:app_port)
```

The wall is not necessarily the outermost sidecar. A component that also uses the [web application firewall](web-application-firewall.md) gets that one in front, and then the Service points at the firewall while the wall's upstream becomes the firewall's port instead of the application's. Both sidecars declare a `front_port`, and the chain is built in `manifest_order`; see `apply_manifest_contributions`.

1. User visits the application URL
2. oauth2-proxy checks for a valid session cookie
3. If no session: redirects to Keycloak login page
4. After login: Keycloak redirects back to `/oauth2/callback`
5. oauth2-proxy sets a session cookie and forwards the request to the application

## How to use it

### Prerequisites

The project must have `keycloak` configured in its services (the authorization wall reuses the project's Keycloak client credentials).

The wall authenticates, it does not authorize: it checks that there is a valid session, not
that the user may use this application. Without `restrict-access` on the keycloak service
every user who can log in to the project realm therefore gets through, SSO Rijk included.
That is a valid state and no longer refused when the wall is selected, so the portal does
not block it but warns: with a wall on the project and "toegang beperken" switched off, the
keycloak configuration step shows a message at that checkbox, and a write through the API
returns the same sentence in its `warnings`. Who may get in is decided by
[client access restriction](client-access-restriction.md): switch it on for a role check,
switch it off and the gate is taken away again on the next processing run.

### Project YAML

1. Add `authorization-wall` to the project-level `services:` section
2. Add `authorization-wall` to the component's `uses-services` list

```yaml
services:
  - keycloak:
      config:
        template: sso-support
  - authorization-wall

components:
  - name: my-static-site
    ports:
      inbound: [8080]
    uses-services:
      - publish-on-web
      - authorization-wall
```

### Banner (optional sign-in page)

By default, the authorization wall redirects directly to Keycloak without showing an intermediate page. To show a sign-in page with a custom message before the Keycloak redirect, add a `banner` in the project-level `services:` config:

```yaml
services:
  - authorization-wall:
      config:
        banner: "Welcome to our application. Please log in with your SSO account."
```

De regel hierboven klopt niet: de wall stuurt een sessieloze navigatie **niet** rechtstreeks naar Keycloak door. `--skip-provider-button` staat op `false`, dus er komt altijd eerst een inlogkaart met een knop. Dat is ook de enige plek waar de banner rendert, en er zijn projecten die dat veld zetten. Hoeveel het er zijn verandert, dus tel ze als je het nodig hebt: de `--banner`-vlag staat in de args van de `authorization-wall`-container van elke deployment. Of dat tussenscherm weg moet is een open afweging; zie `features/futures/authorization-wall-rolcontrole-in-de-proxy.md`.

### What gets generated

When `authorization-wall` is enabled for a component:

- **Deployment**: An `authorization-wall` sidecar container is added alongside the `app` container
- **Service**: Traffic is routed to port 4180 (oauth2-proxy) instead of the application port, unless another sidecar fronts the wall (see above)
- **Cookie secret**: A SOPS-encrypted Kubernetes Secret with a random cookie encryption key

No ingress changes are needed - the ingress routes to the service as normal.

## Configuration

The authorization wall is configured automatically from the project's existing Keycloak service configuration:

| Setting | Source |
|---------|--------|
| OIDC Issuer URL | Keycloak realm discovery URL |
| Client ID | Project's Keycloak client ID |
| Client Secret | Project's Keycloak client secret (from envFrom) |
| Cookie Secret | Random 32-byte key, generated on the first deploy and kept on later ones (to rotate it, see `sops-skip-unchanged-reencryption.md`) |
| Redirect URL | `https://<hostname>/oauth2/callback` |

## Resources: the service declares them, the tuner adjusts them

The sidecar's resources sit on the service itself (`SidecarSpec` in
`opi/services/catalog/authorization_wall/__init__.py`): 32Mi request and 256Mi limit of
memory, 50m request and 50m limit of CPU. That is the default a fresh sidecar renders
with, and at the same time the floor: the auto-tuner measures this container separately
and may raise or lower it, but never below the declared request. An adjusted value lives
under `sidecar-resources` on the component in the project file, see
`features/auto-resource-tuning.md`. With `auto-tune-resources: false` on the component the
wall stays on the declared values as well.

## Sessie en cookies

Er lopen drie klokken door elkaar heen, en ze horen op elkaar afgestemd te zijn.

| klok | waarde | wie zet hem |
|---|---|---|
| Keycloak access token | 5 minuten | Keycloak default (Access Token Lifespan) |
| Keycloak SSO-sessie | 30 min idle, 10 uur max | Keycloak default; alleen de platform-realm krijgt andere waarden uit `bootstrap.yaml` |
| oauth2-proxy cookie | 10 uur | `--cookie-expire` in de sidecar-template |

oauth2-proxy vernieuwt zijn sessie alleen als `--cookie-refresh` gezet is. Zonder die vlag staat er `refresh:disabled` in zijn eigen log en vernieuwt hij **nooit**: hij merkt niet dat het access token verlopen is en blijft de sessie uit het cookie dienen tot `--cookie-expire`, waarna de hele paginalading in een keer omvalt. Met een refresh korter dan de tokenlevensduur schuift de sessie bij elk verzoek mee en blijft de pagina heel.

Daarmee is de **ordening** wat deze twee vlaggen doen, en niet de getallen zelf: `--cookie-refresh=3m` ligt onder de vijf minuten van het access token, en `--cookie-expire=10h` erboven. Een refresh boven de tokenlevensduur vernieuwt nooit op tijd, en een cookiewindow korter dan een token laat de sessie bij elke tokenronde omvallen. `tests/test_manifests.py` toetst die ordening, en `tests/integration/test_authorization_wall_proxy.py` meet het gedrag tegen een echte proxy; zie `features/authorization-wall-meetopstelling.md`.

Gemeten tegen een echte proxy, met de drie klokken teruggeschaald naar seconden: zonder de vlag diende hij nog 200's op een access token dat al verlopen was, en op de cookie-grens kreeg het document een 403 en elke subresource een 401. Met de vlag bleef de hele paginalading groen.

Eerder stond hier dat de sessie-expiry de vijf minuten van het access token overneemt, en dat parallelle aanvragen op een dode sessie elkaar verdringen op een roterend refresh token. Dat is nagemeten en het klopt niet. De expiry komt van het cookie, zoals hierboven staat, en Keycloak roteert het refresh token niet: `revokeRefreshToken` staat op de default `false` en OPI zet er niets. Vijf parallelle aanvragen op een verlopen token slaagden alle vijf.

`--cookie-expire` staat op 10 uur en niet op de oauth2-proxy-default van 168 uur, omdat een cookie niet langer geldig hoort te beweren te zijn dan de Keycloak-sessie waarop het leunt. Projectrealms krijgen geen `ssoSession*`-waarden uit een blueprint, dus daar geldt Keycloak's eigen 10 uur.

`--cookie-samesite=lax` staat er expliciet omdat de browser anders zelf kiest. Strict kan niet: Keycloak komt met een top-level redirect terug op `/oauth2/callback`, en strict houdt het cookie daar tegen.

### Wat een sessieloze aanvraag terugkrijgt

| soort aanvraag | antwoord |
|---|---|
| navigatie | 403 met de inlogkaart en een knop |
| pad onder `/api/` | 401 zonder body |
| statisch bestand (op extensie) | 401 zonder body |

Die laatste twee regels zijn de kern. Eerder kreeg **elke** sessieloze aanvraag een 403 met de inlogpagina als HTML, ook een `fetch()` en ook een stylesheet. Een browser kan daar niets mee: er is geen navigatie om te volgen, en `text/html` met `nosniff` is geen CSS. Het resultaat was een halve pagina zonder opmaak, met fouten in de console die niets zeggen over de werkelijke oorzaak. De twee `--api-route`-regels maken daar een kale 401 van, zodat een mislukte subresource als mislukte subresource aankomt. De tweede matcht op extensie omdat de paden per applicatie verschillen.

Let op dat de eerste regel alleen paden onder `/api/` dekt. Een applicatie die zijn XHR elders heeft staan krijgt daar nog de HTML-pagina, en kan `/oauth2/auth` gebruiken om te toetsen of de sessie weg is (401 zonder sessie, 202 met).

`--cookie-csrf-per-request=true` dekt een losse valkuil: zonder die vlag deelt oauth2-proxy één CSRF-cookie, dat een tweede gestarte inlogpoging overschrijft, waarna de callback van de eerste afketst op een 500. Twee tabbladen die binnen het kwartier beide op Inloggen drukken is genoeg.

### Het sessiecookie splitst bij veel claims

De hele tokenset (access, id en refresh token) zit in het sessiecookie. Gemeten: een gebruiker zonder realmrollen heeft daar al 3544 van de 4096 beschikbare bytes voor nodig, en bij 80 realmrollen splitst oauth2-proxy het in `_oauth2_proxy_0` en `_oauth2_proxy_1`.

Dat verklaart de halve pagina's **niet**: een gesplitste sessie werkt, ook met de aanvragen van een paginalading parallel afgevuurd. Wat het wel doet is elk deel een enkelvoudig faalpunt maken: raakt er een deel kwijt, dan is de hele sessie weg. Dat is niet het beeld uit de productielogs, en dat verschil is het waard om vast te houden. Een kwijtgeraakt deel valt **uniform** om, dus een 403 op het document en een 401 op elke subresource, terwijl productie het document juist op 200 hield met het e-mailadres erbij. En kwijtraken onderweg is niet aangetoond: gemeten op 9 oktober 2026 tegen de echte route geeft de router een cookie van 4,1 kB in twee delen, en zelfs een deel van 7 kB, ongemoeid door. De wegen om het cookie klein te houden (`--session-cookie-minimal`, een Redis session store, of minder claims in het token) staan in `plans/authorization-wall-vervolg-sessieherstel.md`.

Wat hiermee **niet** is opgelost: de muur toont nog altijd een tussenscherm bij een sessie die stil te herstellen was, en controleert zelf geen rol. Beide staan in `features/futures/authorization-wall-rolcontrole-in-de-proxy.md`. En er is nog een geval over waarvan de oorzaak onbekend is: binnen een geauthenticeerde paginalading haalt het document de sessie wel en de subresources niet, soms negen seconden na een verse login. De splitsing hierboven was de hypothese daarvoor en die is weerlegd.

Over dat laatste geval is op 9 oktober 2026 dertig dagen Loki nageteld op `rig-prd-mpfm-w3h`. Er staan 129 403's op een stylesheet of script, en ze beginnen op 30 september 12:15:36 UTC: in de drie weken daarvoor staan er twee in totaal, op die dag elf en de dag erna 110. Dat tijdstip is tot op de seconde de `last-modified` van `/bediening.css`, dus het moment waarop een nieuwe build van de applicatie live ging. Op de dagen van de storing komt `Error loading cookied session` nul keer voor, terwijl die regel over dertig dagen 228 keer voorkomt. De storing en een afgewezen sessie zijn dus anti-gecorreleerd.

Daarbij hoort een diagnostische regel die het zoekgebied scherper maakt, gemeten met vier aanvragen op de echte route: een cookie dat aankomt en niet te gebruiken is logt **altijd** `Error loading cookied session`, en een aanvraag zonder cookie logt op dat punt niets. Staat die regel er niet, dan kwam er geen cookie aan. Voor de 403's hierboven betekent dat: de browser stuurde op de subresource geen sessiecookie mee, terwijl hij dat in diezelfde seconde op het document wel deed, op dezelfde host en dezelfde origin. Daarmee zijn de router, de proxy en de omvang van het cookie alle drie vrijgepleit, en blijft de vraag over waarom de browser dat onderscheid maakt.

## Dependencies

- `keycloak` service must be configured at the project level
- `publish-on-web` should be enabled for the component (otherwise there's no ingress to protect)
