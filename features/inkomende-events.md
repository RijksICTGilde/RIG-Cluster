# Inkomende events: een systeem buiten ZAD meldt een wijziging

## Wat het is

Een systeem buiten ZAD (de vault, de mailrelay, straks een registry of Keycloak) meldt zelf
dat er iets veranderd is. Een dienst vertaalt dat ruwe bericht naar wat ZAD moet doen, en de
generieke laag voert dat uit. Er zijn twee soorten uitkomst: een deployment, of een deel van
zijn componenten, herstarten met de operatie uit
[deployment-herstarten.md](deployment-herstarten.md), of een rij die de dienst zelf
wegschrijft (`record`), voor een melding die niets hoeft te herstarten.

## Waarvoor

ZAD hoort pas van een wijziging als die via ZAD gaat. Verandert een key in de vault, dan
merkt de draaiende pod dat niet: hij leest zijn keys bij het starten. Pollen is geen optie
die de gebruiker wil, dus het andere systeem meldt het.

Generieke code noemt geen enkele bron bij naam. Een bron is een declaratie van een dienst,
en `tests/test_incoming_events.py` meet dat met een bron die alleen in die toetsen bestaat.

## Een bron declareren

Een dienst declareert zijn bronnen met de haak `event_sources()`, net als zijn andere
haken (zie `docs/development/services.md`). Een `EventSource` noemt:

| veld | wat het is |
|---|---|
| `name` | de naam in het pad van de HTTP-ingang |
| `translate` | de handler: een ruw bericht in, een lijst `RestartRequest` uit |
| `record` | de andere uitkomst: schrijft het bericht weg en zegt hoeveel rijen dat waren |
| `service_accounts` | de service accounts die de HTTP-ingang mogen gebruiken, als `namespace/naam` |
| `signature_key` | de gedeelde sleutel van de handtekening-guard, als de bron die gebruikt |
| `socket_port` | de poort van de socket-ingang, als die er is |
| `socket_sender` | de pod-labels van de enige toegestane afzender op die socket |
| `max_message_bytes` | een eigen bodylimiet, voor een afzender die events bundelt |

Een bron declareert precies één van `translate` en `record`: de declaratie weigert een bron
die er twee of geen noemt.

Een `RestartRequest` noemt het project, de deployment, eventueel de componenten, en een
oorzaak in gewone taal ("key gewijzigd in de vault"). Hij bevat nooit een waarde uit het
bericht: die oorzaak komt in de auditrij terecht.

Een bron bestaat alleen op een cluster waar de dienst er is: `available_on_cluster` filtert
de lijst.

## De twee ingangen, en hun guard

**HTTP**: `POST /api/internal/events/{source}`, met het bericht als body (hoogstens 8 KiB).
De afzender bewijst wie hij is met het service-accounttoken van zijn eigen pod, in een
`Authorization: Bearer`-header; een TokenReview controleert dat tegen het cluster. Zonder
token 401, een token dat het cluster niet kent 401, een onbekende bron (of een bron zonder
HTTP-ingang) 404, een ander service account 403, een onbereikbare API-server 503. OPI heeft
één ingress, dus dit pad is ook van buiten bereikbaar: de TokenReview is de guard, niet het
netwerk.

Omdat het pad publiek bereikbaar is, staan de twee foutemmers van dit project eromheen
(`opi/http/rate_limiter.py`), net als bij elke andere token-ingang: beide weigeren met 429
als een afzender te veel mislukte pogingen doet. Dat gebeurt vóór een TokenReview, dus
kostbare API-aanroepen worden afgetopt. Zie de rate_limiter-documentatie voor hoe beide emmers
samen werken.

Het pad staat onder `/api/` omdat dat de subtree is die dit project aanhoudt voor een
aanroeper die zich met een token legitimeert in plaats van met een sessie: de
CSRF-middleware en de autorisatie-middleware lezen hem zo. Een pad daarbuiten geeft "CSRF
token missing" voordat de handler iets ziet, en dat is op de sandbox gemeten.

OPI's service account heeft daarvoor `create` op `tokenreviews` nodig. Op de sandbox staat
die regel in de cluster-role van OPI; op odcn dekt Capsule hem niet (een TokenReview is
cluster-scoped), dus daar moet hij los worden gegeven voordat de HTTP-ingang in gebruik
gaat.

**HTTP met een handtekening**: dezelfde ingang, voor een afzender die geen eigen
service-accounttoken heeft. De bron noemt dan een `signature_key` en de kopregel waarin de
afzender hem zet (`signature_header`; de mailbron noemt `X-Signature`). De guard is
`base64(HMAC-SHA256(body))` in die kopregel, vergeleken met `hmac.compare_digest`. De
generieke laag leest de naam van de kopregel van de bron en noemt dus geen afzender. Geen
of een foute handtekening is 401 en telt af in dezelfde twee foutemmers; de sleutel wordt
per bericht gelezen, zodat een rotatie landt zonder herstart.
De mailrelay gebruikt deze weg: hij draait met `automountServiceAccountToken: false` en
deelt het beheerderswachtwoord al met OPI, dus er komt geen nieuw geheim bij en het
wachtwoord zelf gaat niet over de lijn.

**Socket**: een TCP-listener op de poort die de bron declareert, één bericht per regel, voor
een systeem dat alleen regels over een socket schrijft (het audit device van OpenBao). Een
raw socket heeft geen authenticatie, dus de guard is een NetworkPolicy op OPI die alleen de
afzender van de bron toelaat. Declareert een bron geen afzender, dan gaat de poort niet
open: een open poort zonder guard is erger dan een bron die niet werkt. Een regel boven de
grens sluit de verbinding en laat de listener staan, en de inhoud van een bericht komt nooit
in de log.

## De bronnen die er zijn

| bron | wie meldt | langs welke weg |
|---|---|---|
| `vault` | het socket-audit-device van OpenBao, bij elke schrijfactie op een secret van een project | de socket, alleen voor de pods van OpenBao |
| `send-email` | de mailrelay, bij elke definitief geweigerde ontvanger | HTTP, met de handtekening als guard; de uitkomst is een rij, zie [send-email.md](send-email.md) |

De vault is de eerste bron, en zijn vertaling staat in zijn eigen pakket
(`opi/services/catalog/vault/events.py`): hij leest het pad, de namespace en de operatie van
een auditregel en zegt welke deployments die wijziging raakt. Zie `features/vault.md`.

## Samenvoegen

Wie in de UI drie keys achter elkaar opslaat wil één herstart. Events van dezelfde bron
voor dezelfde deployment die binnen `INCOMING_EVENT_WINDOW_SECONDS` (standaard 5 seconden)
na de eerste aankomen worden daarom samengevoegd tot één herstart: de componenten samen, de
oorzaken achter elkaar. De sleutel is bron plus project plus deployment, dus twee bronnen
die dezelfde deployment melden geven twee herstarts: wat de een meldt zegt niets over of de
melding van de ander al is uitgevoerd. Het venster wordt niet verlengd door een later
event, anders stelt een systeem dat blijft melden de herstart eindeloos uit.

## Wat in de log staat

Elke herstart door een event levert één auditrij op, met `system:<bron>` als actor, de
oorzaak in de samenvatting, en per component wat de herstart deed. Zo staat in de log
waarom een pod herstartte. Zie [audit.md](audit.md).

## Productie, en een gemist event

Een event herstart ook een productie-deployment, **zonder step-up**: de step-up is voor
mensen in ZAD, en wie in het andere systeem de wijziging deed had daar al de rechten voor.
Zie [rollen-en-rechten.md](rollen-en-rechten.md).

**Uitzondering: de vault-bron.** Die herstart een productie-deployment NIET, want een
developer mag daar schrijven maar een productie-deployment herstarten is `ops` plus een
step-up. Dat zou een automatische herstart van een vault-wijziging aan de lagere rol geven.
Zie [vault.md](vault.md).

Een gemist event wordt niet ingehaald. Was OPI even weg, of viel een herstart binnen zijn
venster toen OPI stopte, dan gebeurt er niets meer: de knop "Deployment herstarten" op de
deploymentpagina is wat je dan hebt. Een bron mag niet afhangen van OPI: valt de socket weg,
dan moet de afzender gewoon door blijven werken en bij een volgende regel opnieuw verbinden
(bij de vault: `skip_test` op het audit device, zie [vault.md](vault.md)).

## Waar het vandaan komt

- De declaratie: `opi/services/incoming_events/declaration.py`, de haak
  `Service.event_sources()`
- De bronnen van dit exemplaar: `opi/services/incoming_events/sources.py`
- Aannemen, samenvoegen, uitvoeren en de auditrij: `opi/services/incoming_events/runner.py`
- De socket-ingang: `opi/services/incoming_events/listener.py`, gestart in de lifespan van
  `opi/server.py`
- De HTTP-ingang: `opi/api/internal_events_router.py`, met de TokenReview in
  `KubectlConnector.review_token`
- De vertaling van de vault-bron: `opi/services/catalog/vault/events.py`
- De verwerking van de mailbron: `opi/services/catalog/send_email/delivery_failures.py`
- Toetsen: `tests/test_incoming_events.py` (de generieke laag) en `tests/test_vault_events.py`
  (de vault-bron)
