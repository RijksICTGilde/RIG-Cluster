# Sleep-mode (slaapstand met wekken op verzoek)

Zet inactieve preview-/PR-deployments na een deadline in **slaapstand** (`replicas: 0`) en
wekt ze weer op zodra iemand de URL bezoekt, met een "applicatie wordt gestart"-pagina
zolang dat duurt. Zo geven previews die niemand bekijkt geen geheugen en CPU meer uit op
ODCN, zonder dat een ontwikkelaar iets hoeft te doen om ze weer aan te zetten.

## Belangrijk: het is slaapstand, geen sluimerstand

De applicatie **start koud op**. Er blijft niets bewaard: pods verdwijnen, en bij het
wekken start alles opnieuw. Sessies, caches en geheugen overleven de slaapstand niet.
Schrijf in Nederlandse teksten dus altijd **slaapstand** (sleep) en nooit sluimerstand
(dat is hibernate, met bewaarde staat).

## Wat het doet

| `sleep.state` | app-Deployment | wekker-Deployment |
|---|---|---|
| `awake` | zijn normale aantal instanties | niet gegenereerd |
| `sleeping` | `replicas: 0` | `replicas: 1` (alleen als er een wekker hoort te zijn) |
| `waking` | zijn normale aantal instanties | `replicas: 1` (alleen als er een wekker hoort te zijn) |

Het normale aantal is 1, of 2 als het component de dienst Hoge beschikbaarheid gebruikt
(`features/high-availability.md`). Slaapstand zet het naar nul en laat het verder met rust;
het wekken is klaar bij de eerste Ready pod.

De tussentoestand `waking` voorkomt een gat: de app start op terwijl de wekker de
laadpagina nog serveert. Zodra de app terug is, trekt de wekker zich uit het verkeer
(zijn readinessprobe gaat 503 geven) en neemt de app het over.

## De slaapstand werkt overal; de wekker is een aanvulling

De slaapstand werkt voor **elke** deployment, ook zonder webendpoint. De **wekker** (de
"applicatie wordt gestart"-pagina) bestaat alleen waar een component `publish-on-web`
heeft met standaard-TLS.

| Situatie | Wekkerpod | Wat de bezoeker ziet | Wie kan wekken |
|---|---|---|---|
| Geen web-gepubliceerd component | nee | n.v.t. | knop in de UI, API |
| Wel web, `waker: false` | nee | 503 van de router | knop in de UI, API |
| Meerdere web-componenten, geen `waker-component` | nee | 503 van de router | knop in de UI, API |
| `wake-mode: manual` | ja | uitlegpagina zonder knop | knop in de UI, API |
| `wake-mode: confirm` | ja | pagina met knop | bezoeker na een klik, plus bovenstaande |
| `wake-mode: auto` | ja | laadpagina, wekt direct | bezoeker bij het eerste verzoek, plus bovenstaande |

In `manual` en `confirm` kan geen crawler, uptime-check of linkpreview per ongeluk een
applicatie starten.

## Gebruik

Sleep-mode is een selecteerbare wizard-service met een eigen configuratiestap
("Slaapstand configuratie"). Kies hem in de wizard en vul de sectie in; bijna alle velden
zijn selectielijsten (wektype, de twee slaap-deadlines, wekker-component en de Ja/Nee-
schakelaars), alleen `match` is vrije tekst (glob-patronen, een per regel). De service
declareert die velden zelf (`catalog/sleep_mode/editables.py` + `visualizers.py`), zoals de
andere services. Onder water schrijft dat exact hetzelfde config-blok als hieronder.

Handmatig in het projectbestand kan ook, onder `services:`.

```yaml
services:
  - name: sleep-mode
    config:
      enabled: true
      match: ["PR-*"]           # glob op deploymentnaam; alleen deze slapen
      sleep-after-deploy: 48h   # deadline bij aanmaak en bij elke rollout
      sleep-after-wake: 1h      # nieuwe deadline na een wek-call
      waker: true               # een wekkerpod genereren
      waker-component: frontend # optioneel; verplicht bij meerdere web-componenten
      wake-mode: confirm        # confirm (standaard) | manual | auto
      title: "{deployment}"     # optioneel; {project} {deployment} {component}
      description: ""           # optioneel
```

- `match` is het enige selectiemechanisme: zo laat je `main` met rust en slapen alleen de
  `PR-*` previews. Een lege `match` laat niets slapen.
- Duur-notatie: `48h`, `90m`, `30s`, `2d`. Een typefout faalt luid bij het laden.

### Clusterbrede default

De service bezit zelf een clusterbrede default (in het servicepackage, niet in
`core/cluster_config.py`). Standaard staat sleep-mode **overal uit**; op `sandboxed-local`
staat hij aan zodat de sandbox het gedrag laat zien. Een project overschrijft de default
per sleutel. Zet hem pas op `odcn-production` aan als de werking daar bevestigd is: een
clusterbrede regel raakt iedereen tegelijk.

### Welk component krijgt de wekker

Er komt **één wekker per deployment**. Volgorde:

1. Staat `waker-component` gezet en heeft dat component `publish-on-web`, dan die.
2. Anders, heeft precies één component `publish-on-web`, dan die.
3. Anders (nul, of twee of meer web-componenten zonder `waker-component`): **geen wekker**,
   met een waarschuwing in de logs die de kandidaten opsomt. De deployment slaapt gewoon en
   is te wekken via de knop of de API.

   Is er wel een web-component maar krijgt de deployment toch geen wekker, dan staat dat ook
   op de deploymentpagina, onder "Slaapstand": welke componenten in aanmerking komen, dat elk
   adres tijdens de slaapstand een 503 geeft, en dat je bij "Slaapstand configuratie" onder
   "Wekker-component" het component kiest dat bezoekers als eerste openen. De melding
   verschijnt ook als de deployment nog wakker is, zodat je het weet voor de 503 er is, en
   alleen voor deployments die de slaapstand raakt (onder `match`, of met de hand in slaap
   gezet).

Verwijst `waker-component` naar een niet-bestaand component, dan faalt de config luid.

## Wekken en handmatig slapen (toggle)

Twee transities, elk één implementatie (`sleep_mode.flow.wake` / `sleep_mode.flow.sleep`):

```
POST /api/sleep-mode/{project}/{deployment}/wake       # wektoken, voor de wekkerpod
GET  /api/sleep-mode/{project}/{deployment}/status     # wektoken, voor de wekkerpod
POST /projects/{project}/deployments/{deployment}/wake  # sessie + CSRF, voor de UI-knop
POST /projects/{project}/deployments/{deployment}/sleep # sessie + CSRF, voor de UI-knop
```

- De UI toont precies **één** knop per deployment, afhankelijk van de status (alleen voor
  `admin`/`owner`, alleen voor deployments die onder `match` vallen):
  - `awake` → **"Deployment slapen"** (handmatig in slaapstand, `awake -> sleeping`),
  - `sleeping`/`waking` → **"Applicatie wekken"** (`sleeping -> waking`).

  De twee vormen samen een toggle: er staat er altijd maar één. Handmatig slapen zet, net
  als de sweeper, een wektoken op de deployment als er een wekker komt, zodat de deployment
  daarna weer gewekt kan worden. Wakken zet de volgende deadline op `sleep-after-wake`, dus
  na een handmatige wake valt de deployment vanzelf weer in slaapstand.
- Een **rollout wekt de deployment**: een image-update of een upsert zet de staat op
  `awake` met een verse `sleep-after-deploy`-deadline. Nieuwe inhoud op nul replicas is
  niet uitgerold -- er start geen pod, dus niets pakt hem op. Sleep-mode doet dat zelf via
  zijn `@on(ActionEvent.REDEPLOY)`-handler (zie
  `features/redeploy-clears-recorded-state.md`); tot RC-37 riep
  `project_manager` deze dienst daarvoor bij naam aan.
- De API-endpoints kennen **twee manieren om je te legitimeren**, omdat er twee soorten
  aanroepers zijn. De wekkerpod stuurt een **wektoken per deployment** (`X-Wake-Token`):
  een gelekt wektoken kan één deployment wekken en verder niets. Een projecteigenaar stuurt
  de **project-API-key** (`X-API-Key`), gecontroleerd tegen het project uit de URL: de
  sleutel van een ander project wordt geweigerd. Beide headers staan als parameter in
  `/openapi.json`, zodat een gegenereerde client ze kan vinden. Het endpoint accepteert
  alleen `sleeping -> waking`; al het andere is een no-op.

### Hoe een wekactie eindigt

OPI rondt een wekactie zelf af. Na de commit van `waking` wacht `flow.finish_wake` tot de
app een ready pod heeft (elke 5 seconden gevraagd, tot de `waking`-deadline), zet dan
`awake`, commit dat, en de reprocess daarna ruimt de wekker op. De knop in de UI doet dat
in dezelfde taak, zodat je op het scherm ziet waar op gewacht wordt; het wek-endpoint plant
het na zijn antwoord in met `BackgroundTasks`, zodat de wekkerpod niet langer wacht dan
eerst.

De eerste reprocess (die van `waking`) wacht niet op de ArgoCD-health
(`wait_for_healthy=False`): in die toestand kan de applicatie nooit Healthy worden, want
voor de app terug is, is de app niet ready, en daarna de wekker niet. Dat wachten liep dus
altijd af op de 300s-time-out en meldde een sync-fout voor een uitrol waar niets mis mee
was. Het pushen, de ArgoCD-refresh en de render-controle blijven staan, dus een kapotte
kustomization faalt nog steeds direct. De tweede reprocess wacht wel: de wekker is dan weg,
en dat wachten is de bevestiging dat de app weer draait.

### De wekker en de health van de Application

Het wekker-Deployment draagt `argocd.argoproj.io/ignore-healthcheck: "true"`, dus ArgoCD
laat het buiten de health van de Application. Dat moet, want `/__zad/ready` is bewust
omgekeerd: zodra de app terug is, antwoordt de wekker 503 en is zijn pod niet ready. Zonder
de annotatie hield een wekker die er nog stond (zijn prune zit in de laatste fase van de
sync) de hele Application op Progressing, en daarmee elke wacht die op health wacht. De
annotatie werkt op een direct kind van een Application en zit in ArgoCD sinds v2.14.

De wekker-ConfigMap en het wake-token-Secret dragen `zad.rig/config-hash: ignore`, zodat
het opruimen van de wekker de `checksum/config` van de applicatie niet verandert. Zonder
dat rolde de app bij elke wekactie twee keer uit: een keer voor de wake, en een keer zodra
de wekker werd opgeruimd. Bij `Recreate` zit tussen die twee een gat zonder pod, en in dat
gat stuurde de wekker een nieuwe wake. Het label alleen was niet genoeg: de hash hing ook
af van de PLAATS van de uitgezonderde documenten in de render, en de plugin rekent hem
daarom zonder document-scheidingen. Zie
[config-hash-pod-restart.md](config-hash-pod-restart.md).

Komt de app niet voor de deadline terug (`SLEEP_MODE_WAKING_TIMEOUT_MINUTES`, standaard
10), dan wijzigt de afronding niets en faalt de taak met die melding; de sweeper zet de
deployment daarna terug op `awake`.

### Een wake die niet aankomt, kan opnieuw

Een wekker die om een wake vraagt terwijl het projectbestand `awake` zegt en de app geen ready pod heeft, bewijst dat de render nooit aankwam.

Beide kanten lossen dat op, en elke kant helpt los van de andere:

- **De wekker** meldt zijn eigen wake als mislukt zodra OPI langer dan 2 minuten
  (`awakeWithoutAppGrace` in `main.go`) `awake` meldt terwijl de app niet terug is. Die
  marge dekt het moment tussen de commit van `awake` en de render die de wekker weghaalt.
  Daarna doet de bestaande retry het werk: na `errorRetryAfter` (60 s) stuurt het
  eerstvolgende bezoek of de eerstvolgende klik een nieuwe wek-call. Een `waking` laat hem
  wachten zoals eerst, want dan is OPI er nog mee bezig.
- **OPI** zet op zo'n wek-call een `refresh_deployment` in de rij in plaats van niets te
  doen: het bestand klopt al, maar het cluster draait nog de slaapstand-render. Dat gebeurt
  alleen voor een aanroeper met een wektoken (een sessie of API-sleutel bewijst niets over
  de render), alleen in `awake` met een app die niet ready is, nooit zolang er al een
  refresh voor die deployment open staat, en hooguit één keer per
  `SLEEP_MODE_RERENDER_MIN_INTERVAL_SECONDS` (standaard 120). Het antwoord is dan `202` met
  `state` en `sleep_state` op `awake`; zonder taak blijft het `200`.

Een oude wekker met nieuwe OPI vraagt niet opnieuw en gedraagt zich als eerst; een nieuwe
wekker met oude OPI toont een fout in plaats van een eeuwige spinner. Bestaande wekkerpods
draaien hun oude binary tot ze opnieuw worden aangemaakt.

### Wat de twee endpoints antwoorden

Beide antwoorden hebben sinds RC-119 een responsemodel, dus de velden en hun toegestane
waarden staan met een omschrijving per waarde in `/openapi.json` (als `enum` plus
`x-choices`, dezelfde sleutel die de configvelden gebruiken).

Er staan twee velden in, want één woord kan geen twee dingen betekenen:

| Veld | Waarden | Wat het is |
|---|---|---|
| `state` (op `/status`) | `starting` \| `ready` | Het pollcontract van de wekker en verder niets: `ready` betekent dat de app achter de wekker een ready pod heeft. **Bevroren** — de wekker-image komt los uit de registry en kan ouder zijn dan deze code. |
| `state` (op `/wake`) | `awake` \| `sleeping` \| `waking` \| `disabled` | De slaaptoestand na de aanroep, dezelfde waarde als `sleep_state`. Blijft bestaan voor bestaande aanroepers; nieuwe code leest `sleep_state`. |
| `sleep_state` (op allebei) | `awake` \| `sleeping` \| `waking` \| `disabled` | De echte slaaptoestand, hetzelfde woord op beide endpoints. `disabled` = slaapstand geldt niet voor deze deployment. De wekker leest dit veld sinds RC-549 ook, maar **optioneel**: ontbreekt het, dan gedraagt hij zich als voorheen. |

`disabled` is het antwoord dat er niet was. Stond slaapstand uit, dan gaf `/status` een
hardgecodeerde `starting` terug zonder naar een pod of naar de opgeslagen toestand te
kijken — een client zag dus altijd "start op". Nu zegt `sleep_state` wat er aan de hand is,
en er wordt geen pod voor bevraagd: er valt niets ready te zijn.

Ook `/wake` zegt `disabled` voor een deployment die niet onder `match` valt. Dat was de
opgeslagen toestand (`awake`), terwijl `/status` diezelfde situatie al `disabled` noemde —
precies de splitsing die dit veld moest opheffen. De aanroep blijft een no-op met een 200
en er wordt niets weggeschreven.

## Beveiliging van de wek-call

Per deployment wordt een wektoken gemunt, AGE-versleuteld op
`deployments[].sleep.wake-token` gezet (zodat OPI hem kan teruglezen) en als SOPS-secret in
de namespace gerenderd voor de wekkerpod (`envFrom`). Blast radius bij lekken: één
deployment wekken. Tweede laag: het endpoint accepteert alleen de overgang
`sleeping -> waking` voor een matchende deployment; al het andere is een no-op.

Het token is **van de deployment, niet van de slaapronde**: hij wordt bij de eerste
slaapronde gemunt en daarna hergebruikt, en een wake laat hem staan. Tot RC-268 muntte elke
slaapronde een nieuw token, terwijl de wekkerpod zijn token eenmalig via `envFrom` leest en
niet herstart. Gemeten op 16-10-2026 (PR-omgevingen `wies/pr-460` en `wies/pr-689`): de
wekkers stuurden het vorige token en kregen 401s, dus waren niet meer te wekken.

De project-API-key mag hetzelfde endpoint gebruiken, en dat is geen verruiming van het
wektoken maar van wie er nog meer bij mag: die sleutel kan toch al alles met dit project.
Zonder die weg kon de eigenaar zijn eigen deployment niet wekken via de API — het wektoken
staat versleuteld in het projectbestand en wordt door geen enkel endpoint uitgedeeld, dus
de twee `zadctl service sleep-mode`-commando's waren onbruikbaar.

## Onder de motorkap

- **Twee Deployments achter één Service.** De wekker draagt hetzelfde `app`-label en
  `component: application` als de app, plus `zad-role: waker`. Hij landt daardoor
  automatisch achter dezelfde Service en Ingress; er verandert niets aan de Route,
  cert-manager of de ArgoCD Application.
- **Waarom geen sidecar?** `replicas: 0` betekent nul pods, dus een sidecar (een container
  ín de pod) is óók weg. Wie het verzoek wil opvangen moet buiten de geschaalde workload
  leven — een aparte, altijd draaiende pod.
- **Het projectbestand is de bron van waarheid.** Geen `ignoreDifferences`, geen
  `kubectl scale` buiten ArgoCD om, `selfHeal` blijft aan. Elke overgang schrijft eerst
  naar het projectbestand en commit dat; pas daarna worden manifesten hergenereerd (alleen
  die deployment, `argocd_resources_changed=False`).
- **Een kloon erft de slaapstand niet.** `deployments[].sleep` is het verslag van sleep-mode
  over *die ene* deployment: welke slaapt, en met welk wektoken. Een preview die uit een
  slapende bron wordt gekloond (ZAD actions doet dat) kwam daardoor slapend ter wereld, op
  `replicas: 0` voordat iemand ernaar kon kijken, met het wektoken van de bron erbij -- dus
  een token dat twee deployments wekte in plaats van een. De kloon laat die sleutel nu weg.
  Generieke code noemt daarvoor geen dienst: sleep-mode declareert de sleutel zelf via
  `Service.deployment_runtime_keys()`, en `registry.deployment_runtime_keys()` verzamelt ze.
  Aanmaken vuurt bovendien dezelfde `ActionEvent.REDEPLOY`-hook als een image-update, dus de
  slaapklok begint in de commit die de deployment aanmaakt in plaats van bij de volgende
  sweep.
- **De auto-tuner laat een slapende deployment staan.** Een slapende deployment heeft alleen
  nog de wekker als pod, en die is geen maat voor de app: op staging mat de tuner op 24
  november 2026 de wekker van `jh-vkd/staging` (8Mi) en zette de hub op 25Mi, waarna
  JupyterHub niet meer startte. De tuner meet de deployment niet zolang sleep-mode
  `expects_no_application_pods` meldt, en meet buiten de slaapstand alleen pods van het
  component zelf, nooit `{naam}-waker-...`. Zie `features/auto-resource-tuning.md`.
- **Commit-storm voorkomen.** De wekker doet single-flight (één wek-call per slaapronde),
  het wek-endpoint is idempotent, en de sweeper paced tussen projecten.
- **De single-flight gaat weer los zodra die wek voorbij is** (RC-549, kaartje #494). Tot
  dan bleef hij staan tot de app terug was *en* weer sliep; werd de app in die ronde nooit
  ready, dan stuurde de pod nooit meer een wek-call. Op productie duurde dat drie dagen.
  Nu laat de wekker los als OPI na zijn geslaagde wek-call `sleep_state: sleeping` meldt
  (de sweeper heeft de `waking` opgegeven), en een *mislukte* wek-call na 60 seconden
  (`errorRetryAfter`), bij het eerstvolgende bezoek of de eerstvolgende klik, zodat een
  even onbereikbare OPI geen wekker blijvend uitschakelt.
  Alleen een status die ná de wek-call is opgehaald telt mee, anders zou een poll die al
  onderweg was elke bezoeker opnieuw laten wekken.
- **Een open tab valt terug na een verlopen wek** (RC-555). In `confirm` toont de pagina de
  knop opnieuw, in `auto` herlaadt ze.
- **`POST /__zad/wake` neemt alleen POST aan** (RC-555). `405` voor andere methoden; voorkomt
  onbedoelde wakes via `<img src>`-tags.
- **De wekker vraagt alleen door als er iemand wacht.** Zie de volgende sectie; dat is de
  reden dat een slapende deployment niet 28.800 statusverzoeken per dag kost.

De sweeper (`SLEEP_MODE_SWEEP_MINUTES`, standaard 30 min) doet per ronde: een matchende
`awake` deployment zonder deadline krijgt er een (`sleep-after-deploy`); een `awake` met
verlopen deadline gaat `sleeping`; een deployment die te lang (`SLEEP_MODE_WAKING_TIMEOUT_MINUTES`,
standaard 10) in `waking` staat gaat terug naar `awake` (kapot image dat nooit terugkwam);
en een deployment die nog binnen die tijd in `waking` staat wordt afgerond zodra de app
terug is. Dat laatste is het vangnet, niet de normale weg: een wekactie rondt zichzelf af
(zie "Hoe een wekactie eindigt"). De sweeper, de afronding en de statusroute vragen de
gereedheid alle drie via dezelfde functie (`flow.app_is_ready`).

## Hoe vaak de wekker het vraagt (twee snelheden)

Er zijn twee lussen en ze gaan naar verschillende plekken. De **browsertab** pollt elke
2 seconden `/__zad/status` op de wekkerpod zelf; dat verkeer bereikt OPI nooit. De
**wekkerpod** pollt `GET /api/sleep-mode/{p}/{d}/status` op OPI, en dat is de lus die geld
kost: elk verzoek doet in `flow.status` een `kubectl get deployments`, dus een aanroep op
de apiserver.

Die lus stond op één vaste snelheid van 3 seconden, voor de hele levensduur van de pod.
Een slapende deployment zonder een enkele bezoeker kostte daarmee **1200 verzoeken per uur
en 28.800 per dag**, voor een antwoord dat niemand las — precies het omgekeerde van waar
slaapstand voor bestaat.

De pod kent nu twee snelheden:

| Situatie | Interval | Waarom |
|---|---|---|
| Er wacht iemand | `ZAD_POLL_INTERVAL_SEC` (3s) | Wie op "starten" drukt wil niet minutenlang naar een pagina kijken |
| Er wacht niemand | 30s (`idlePollInterval` in `main.go`) | Niemand leest het antwoord, maar de pod moet het wél zelf blijven ontdekken |

"Er wacht iemand" is precies twee dingen, en niets anders:

1. een recent verzoek op `/__zad/status` of op de wekkerpagina zelf — de tab pollt elke
   2 seconden, dus dat betekent dat er een mens naar een spinner kijkt (het venster is drie
   keer het snelle interval, zodat één weggevallen verzoek de pod niet halverwege een wacht
   terugzet);
2. een wek-verzoek dat déze pod heeft gestuurd en dat nog loopt — de app start koud op
   terwijl er verkeer aankomt, dus de overdracht moet meteen gezien worden, ook als die
   bezoeker zijn tab dichtdoet. Een wek die is *mislukt* loopt niet, en houdt de snelle
   cadans dus niet voor de rest van het podleven vast.

De kubelet-probes (`/__zad/healthz`, `/__zad/ready`) tellen bewust **niet** mee: die komen
constant langs, en zouden betekenen dat er altijd iemand wacht.

Twee eigenschappen die hieraan vastzitten:

- **Wie wacht, wacht niet langer dan eerst.** Een bezoeker die aankomt terwijl de pod op
  zijn trage cadans zit, zet niet alleen de snelle cadans aan maar duwt ook direct een
  check door (`kick`), zodat er geen deel van de trage pauze bij zijn wachttijd komt. De
  overhead blijft in beide gevallen begrensd door het snelle interval (≤3s).
- **De pod stopt nooit met vragen, en dat is het hele punt.** Een deployment kan van
  buitenaf gewekt worden — via `zadctl`, via de API, via het portaal — zonder dat er ergens
  een browser is. `/__zad/ready` is bewust omgekeerd (200 zolang de app *niet* terug is),
  dus een pod die zou stoppen met vragen blijft 200 antwoorden en blijft in de EndpointSlice
  staan terwijl de app draait: een wekpagina vóór een applicatie die allang wakker is. Dat
  is de reden dat de trage cadans een *vertraging* is en geen pauze;
  `TestWokenFromOutside` in `images/zad-waker/main_test.go` dekt precies dat geval en valt
  om als de trage doorpoll verdwijnt.

## Het wekkerimage

`images/zad-waker/` (Go, distroless, non-root UID 1001). Gepubliceerd naar
`ghcr.io/minbzk/base-images/zad-waker`; OPI's ghcr->RCR-rewrite regelt de pull op ODCN.

- **Publiceren naar ghcr:** `task publish-waker` (multi-platform build + push met een
  CalVer-tag plus `latest`, net als de andere base-images). Dat is de enige bouwweg: elk
  cluster pullt de gepubliceerde image.
- **Gepind op een digest** in `opi/services/catalog/sleep_mode/images.yaml`, de standaard
  van `SLEEP_MODE_WAKER_IMAGE`. Een tag in ghcr is te overschrijven, een digest niet, dus
  elke wekkerpod draait dezelfde binary.

Hetzelfde image draagt sinds RC-524 de uitgezet-pagina: `ZAD_WAKE_MODE=disabled` geeft op
elk pad een vaste pagina met HTTP 503, belt OPI niet en heeft geen token nodig. Een
publicatie van dit image raakt dus beide pagina's.

Beide pagina's zijn sinds RC-549 opgebouwd met het NLDD Designsysteem, met de echte
`<nldd-*>`-componenten. De bundel, de stylesheets en de fonts zitten in de binary
(`go:embed`) en worden geserveerd onder `/__zad/assets/<inhoudshash>/`, met een
`immutable`-cacheheader. De pagina haalt dus niets van een CDN en niets bij OPI: dat moet
ook niet kunnen, want ze staat vóór de applicatie van iemand anders. Om diezelfde reden
draagt ze geen `nldd-top-navigation-bar` met het Rijkslogo.

De NLDD-versie is dezelfde als die van `images/keycloak-zad/theme`; dat bewaakt
`operations-manager/python/tests/test_zad_waker_nldd_pin.py`. De kaart van de
authorization wall (`manifests/sidecar-authorization-wall.yaml.jinja`) volgt nog de oude,
met de hand nagebouwde stijl.

**Een wijziging in `images/zad-waker/` is een eigen uitrolstap.** Het image komt los uit de
registry, dus een nieuwe OPI-versie brengt geen nieuwe wekker mee en omgekeerd:

1. `task publish-waker`;
2. de digest van die publicatie in `opi/services/catalog/sleep_mode/images.yaml` zetten
   (`docker buildx imagetools inspect ghcr.io/minbzk/base-images/zad-waker:latest` noemt hem);
3. een OPI-release, want die pin zit in de code. Bestaande wekkerpods draaien nog de oude
   binary tot hun project opnieuw wordt verwerkt. Wie een draaiende wekker meteen wil
   verversen doet `kubectl -n <ns> rollout restart deploy/<waker>`.

Er is geen speciale zorg voor "oud en nieuw naast elkaar": beide versies lezen hetzelfde,
bevroren `state`-contract (`starting | ready`), dus een oude wekker blijft correct werken —
hij pollt alleen nog op de vaste 3 seconden tot hij vervangen is. Andersom geldt hetzelfde:
een nieuwe wekker voor een oude OPI die nog geen `sleep_state` stuurt, blijft zich gedragen
zoals de wekker van voor RC-549.

## Configuratie (settings)

Operationele toggles (env-overschrijfbaar), in `opi/core/config.py`:

| Setting | Standaard | Betekenis |
|---|---|---|
| `SLEEP_MODE_SCHEDULER_ENABLED` | `True` | Start de sweeper |
| `SLEEP_MODE_SWEEP_MINUTES` | `30` | Interval van de sweeper |
| `SLEEP_MODE_PACE_SECONDS` | `15` | Pauze tussen gewijzigde projecten |
| `SLEEP_MODE_WAKING_TIMEOUT_MINUTES` | `10` | Terug naar `awake` als `waking` vastloopt |
| `SLEEP_MODE_RERENDER_MIN_INTERVAL_SECONDS` | `120` | Minimale pauze tussen twee re-renders van een wake die niet aankwam |
| `SLEEP_MODE_WAKER_IMAGE` | de pin uit `sleep_mode/images.yaml` | Wekkerimage |

Deze settings horen in de standaard OPI-configmap, niet ad-hoc als env. Ze staan in de
overlays `bootstrap/rig-system/kustomize/operations-manager/overlays/*/configmap.yaml`.
`SLEEP_MODE_WAKER_IMAGE` zet geen enkele overlay nog sinds RC-566: de pin uit
`sleep_mode/images.yaml` geldt overal, en op ODCN herschrijft OPI die ghcr-referentie naar
de RCR-spiegel. De sandbox zet wel `SLEEP_MODE_SWEEP_MINUTES=1` (snelle cyclus voor de E2E).

## Afhankelijkheden

- [Diensten die elkaars toestand kennen](deployment-state-and-health.md) - sleep-mode
  meldt via `deployment_state()` dat een deployment slaapt, zodat de gezondheidscheck nul
  pods niet als storing leest en de deploymentweergave het uitlegt. Sinds RC-35 draagt dat
  feit ook de badge "Slaapstand", die op de deploymentkaart in de plaats komt van het
  groene `Healthy` -- een slapende deployment werd anders "gezond" genoemd met een blok
  eronder dat zei dat hij sliep. Een deployment die *gewekt* wordt krijgt geen badge: zijn
  pods horen terug te komen, dus juist daar moet de gezondheidsuitspraak zichtbaar blijven.
- `publish-on-web` (standaard-TLS) op het te wekken component, voor de wekker.
- De tenant-netpol staat egress naar de ops-namespace toe, dus de wekker bereikt de
  OPI-API over cluster-interne DNS.

## Bewuste beperkingen

- **Eén wekker per deployment.** Heeft een deployment meerdere web-gepubliceerde
  componenten, dan krijgen de overige hostnames tijdens de slaapstand een 503 van de
  router. Wie de wekker-hostname bezoekt wekt wél de hele deployment (alle componenten
  schalen samen omhoog). Zet `waker-component` op het component dat mensen als eerste
  bezoeken, meestal de frontend.
- De wekker werkt alleen voor HTTP-componenten met `publish-on-web`. Passthrough en eigen
  TLS vallen af, want de wekker heeft dat certificaat niet. De slaapstand werkt daar wél.
- Niet-browserclients krijgen de HTML-pagina in plaats van een `503` met `Retry-After`.
  Voor previews acceptabel, later te verfijnen.
- **Geen inactiviteitsdetectie**, en dat kan ook niet: de tenant-Prometheus ziet geen
  node-/routerjobs. Een preview die de hele dag gebruikt wordt gaat na de deadline toch in
  slaapstand en moet één keer opnieuw gewekt worden.
- Kort venster waarin app en wekker allebei achter de Service zitten. De pagina vangt dat
  op door te herladen zodra het antwoord geen geldige JSON is.
- Databases en PVC's slapen niet mee. Een preview met een eigen CNPG-cluster houdt zijn
  Postgres-pod, dus de besparing is gedeeltelijk.
- De applicatie start **koud** op. Sessies, caches en geheugen overleven de slaapstand niet.
- Wektijd is de git-round-trip plus de opstarttijd van de app — de prijs van het
  projectbestand als enige bron van waarheid, bewust gekozen.

## Architectuur (het servicepackage)

Alles zit in `opi/services/catalog/sleep_mode/` (de service bezit al zijn eigen config,
manifests, state, token, router en sweeper):

| Bestand | Inhoud |
|---|---|
| `__init__.py` | `SleepModeService` (declaratiehub) + bindt de wekknop op de ServiceDefinition |
| `config_model.py` | Pydantic-configmodel + duur-parsing (drift-locked schemafragment) |
| `config.py` | Service-eigen clusterdefault + merge + `load()` |
| `state.py` | Runtime-state `deployments[].sleep` lezen/schrijven |
| `token.py` | Wektoken munten, AGE-versleutelen, teruglezen, vergelijken |
| `secret.py` | `WakeTokenSecret` (SOPS-secret in de wekkerpod) |
| `service.py` | De pure, idempotente toestandsovergangen |
| `manifests.py` | Wekker-componentselectie + values-dicts |
| `actions.py` | De wekknop (`DeploymentAction`) |
| `flow.py` | Wake/finish-wake/status-orchestratie (git) die beide ingangen delen |
| `router.py` | De API-router |
| `scheduler.py` | De sweeper |

## Slaapstand is niet hetzelfde als uitgezet

De slaapstand komt **vanzelf** terug: bij het eerste bezoek, en bij een uitrol. Dat is het
hele punt ervan. Daarom is er een tweede, apart mechanisme voor een deployment die juist
niet vanzelf terug moet komen: `deployments[].shutdown`, bewust gezet door een mens, per
deployment, en alleen op te heffen met de knop "Aanzetten". Zie
`features/applicatie-uitzetten.md`.

Staat een deployment uit, dan raakt de slaapstand hem niet meer:

- de sweeper slaat hem over (`plan_sweep`), dus er wordt geen deadline gestempeld en geen
  vastgelopen `waking` teruggedraaid;
- `flow.wake` weigert met `DeploymentShutDownError`; de API-route antwoordt 409, ook met een
  geldig wektoken;
- er wordt geen wekker gegenereerd. In plaats daarvan staat de uitgezet-pagina achter
  dezelfde Service, uit hetzelfde image met `ZAD_WAKE_MODE=disabled`;
- de knoppen "Deployment slapen" en "Applicatie wekken" verdwijnen uit het actiesblok.
