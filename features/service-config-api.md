# Unified service-config API

A registry-driven REST surface to configure any platform service, so a service's
config is reachable through the API and not only through the web wizard. It closes
the gap where the API could *select* services (by name) but only the UI could set
their config (keycloak template, storage mounts, health-check probes, and so on).

## Explicit, typed, per-service endpoints

Each configurable service gets its **own** endpoint whose request body **is** that
service's typed config model. The fields and enum values are therefore documented
explicitly per service in the OpenAPI spec (`/openapi.json`) -- so a client (CLI/UI)
can be generated from it -- instead of a generic config dict whose real shape is only
known at request time.

The routes are generated at startup from the service registry, so adding a service
to the registry adds its config endpoints automatically. Nothing hardcodes a service
name.

## Endpoints

All under `/api/v2`. The catalog list is project-independent and needs no API key;
the project-scoped calls require the project's `X-API-Key`.

| Method + path | Purpose |
|---|---|
| `GET /services` | List services with `config_schema_version`, the `targets` each accepts, and whether it is `configurable`. |
| `GET /projects/{p}/services/{service}/config` | Read the service's current config across every target it is set on. |
| `PUT /projects/{p}/services/{service}/config/project` | **Upsert** project-level config. Body = the service's config model. Async. |
| `PUT /projects/{p}/services/{service}/config/component/{component}` | Upsert component-level config. Async. |
| `PUT /projects/{p}/services/{service}/config/deployment/{deployment}` | Upsert deployment-level config. Async. |
| `DELETE /projects/{p}/services/{service}/config/{target}[/{name}]` | Clear the config at a target (keeps the service selected). Async. |
| `PATCH /projects/{p}/services/{service}/config/{target}[/{name}]` | Add or remove single entries in a config that IS a list. Async. |
| `PATCH /projects/{p}/services/{service}/config/{target}[/{name}]/{list}` | Add or remove single entries in a named list INSIDE a config object. Async. |

The write routes exist only for the (service, target) pairs a service actually
supports -- e.g. `keycloak/config/project` exists, `keycloak/config/component/...`
does not (404). `deployment-component` is intentionally not generated: no service
accepts config there today (per-mount storage clone state is set via the image-update
endpoint's actions, which is an operation, not config).

## Een lijst bijwerken zonder de rest over te typen

Een PUT schrijft het hele blok. Bij een lijst betekent dat: één regel erbij zetten is
alle andere regels opnieuw meesturen, en wie dat niet weet wist ze. Dat is echt gebeurd
-- een project raakte zijn invites kwijt, en het projectbestand is de enige plek waar zo'n
uitnodiging staat, dus de eerste invite was daarna niet meer te reconstrueren. Een tweede
invite kostte dus de eerste.

Daarom heeft elke lijst een PATCH met `{add, remove}`, in twee smaken die dezelfde body
hebben:

- **De config IS een lijst** (`persistent-storage`, `temp-storage`, `attachments` op
  componentniveau). De PATCH staat op het configpad zelf.
- **De config BEVAT een lijst** (`invite.active`, `cross-domain-access.inbound` en
  `.outbound`, `sleep-mode.match`). De PATCH staat op het configpad plus de naam van de
  lijst. Eén route per lijst, want de twee richtingen van cross-domain-access bevatten
  verschillende regels en één body kan niet voor allebei getypeerd zijn. Alles wat naast
  de lijst in het blok staat blijft ongemoeid.

Regels, in beide smaken gelijk: `add` neemt hele entries, `remove` neemt sleutels.
Verwijderen gaat eerst, dus een sleutel die in beide lijsten staat wordt vervangen. Een
sleutel die er niet is, is een no-op. Het antwoord meldt `added`, `updated` en
`removed_count`.

De sleutel komt uit het configmodel zelf (`opi/services/config_lists.py`): `ITEM_KEY` op
een `RootModel`-lijst, `ITEM_KEYS` op een model met lijsten erin. Een lijst met platte
waarden (`sleep-mode.match` bevat globpatronen) heeft geen sleutelveld en mapt naar
`None`: de waarde IS zijn identiteit, dus `add` is een vereniging en `remove` neemt
waarden. Zo'n lijst wordt gecontroleerd door het model dat hem bezit -- de
patrooncontrole van sleep-mode -- want er is geen entrymodel om tegenaan te valideren.

```bash
# een tweede invite erbij, zonder de eerste aan te raken
curl -X PATCH https://.../api/v2/projects/algor-odc/services/invite/config/project/active \
  -H "X-API-Key: $KEY" -H "Content-Type: application/json" \
  -d '{"add": [{"key": "tweede-geheim", "realm-roles": ["editor"]}]}'

# één toegangsregel weg, de andere richting blijft staan
curl -X PATCH https://.../api/v2/projects/algor-odc/services/cross-domain-access/config/project/outbound \
  -H "X-API-Key: $KEY" -H "Content-Type: application/json" -d '{"remove": ["naar-api"]}'

# een patroon erbij; de overige sleep-mode-instellingen blijven zoals ze staan
curl -X PATCH https://.../api/v2/projects/algor-odc/services/sleep-mode/config/project/match \
  -H "X-API-Key: $KEY" -H "Content-Type: application/json" -d '{"add": ["test-*"]}'
```

Verwijderen gaat op de sleutel, en die is op te vragen met een gewone lezing van de
invite-config -- ook van een invite die iemand anders of de portal aanmaakte. Waarom de
uitnodigingscode uit een leesantwoord komt en waarom dat een besluit is en geen
vergissing, staat in de moduletoelichting van `opi/services/catalog/invite`.

## Een lijst die er altijd een is: het enkelvoudige oppervlak

**Dit is een tijdelijke gevel, geen ontwerpbesluit.** Lees eerst waarom hij er staat, want
de dag dat een tweede invite-soort zich aandient gaat hij er weer af.

`invite.active` is in het projectbestand een lijst, maar er staat er altijd precies een in.
Het formulier pinde dat al af (`INVITE_ACTIVE_EDITABLE`: min == max == 1, geen toevoeg- of
verwijderknop) en de API deed het niet: wie via de CLI of een agent een uitnodiging zette,
schreef `{"active": [{...}]}` met een haakjespaar dat nooit een tweede element kreeg, en dook
bij het lezen op index 0 voor het enige dat er was.

Dus liegt de API netjes: hij toont het enkelvoud.

```bash
# de uitnodiging zelf, geen lijst van een
curl -X PUT https://.../api/v2/projects/algor-odc/services/invite/config/project \
  -H "X-API-Key: $KEY" -H "Content-Type: application/json" \
  -d '{"default-language": "nl", "active": {"realm-roles": ["editor"], "contact-email": "beheer@x.nl"}}'
```

De OPSLAG verandert hier niet van mee. Het projectbestand houdt de lijst, `InviteConfig.active`
blijft `list[InviteEntry]`, `project_v2.json` en het vastgelegde fragment `invite.v1.0.json`
zijn ongewijzigd. Er is geen migratie, geen tweede vorm en geen schemawijziging, juist omdat
we niet weten of er nog entries bij komen.

### Een schakelaar, op de dienst, en verder nergens

De dienst declareert het zelf, zoals elke andere haak in de catalogus:

```python
class InviteService(Service):
    api_singular_lists = frozenset({"active"})
```

Meer is het niet. De generieke laag leest die verzameling en bouwt er het gevelmodel mee
(`InviteConfigSingular`, een subklasse van `InviteConfig` waarin alleen dat ene veld
enkelvoudig is), zet de conversie op de PUT en op de GET, en zet `x-api-singular: true` bij
het veld in `/openapi.json` zodat een client de afwijking in het document ziet in plaats van
hem te ontdekken. Er staat nergens een `if service == "invite"`. Alles wat de gevel doet zit
in `opi/services/config_singular.py`, en `Service.api_singular_lists` is de plek waar staat
waarom.

**Terugdraaien is de naam weghalen.** Dan is het lijstoppervlak terug, precies zoals het was,
en er verandert niets aan wat er op schijf staat. `tests/test_service_config_api.py::TestSingularConfigFacade`
meet beide kanten, zodat "we zetten hem weer uit" geen sprong in het diepe is.

### De grens: meerdere entries worden nooit verzwegen

Een gevel mag alleen bestaan zolang hij waar is. Staan er twee of meer invites in het bestand
(met de hand toegevoegd, of via de PATCH hieronder), dan toont deze laag NIET de eerste en
overschrijft hij niet de rest. Dat verschil is bij een invite onherstelbaar: het projectbestand
is de enige plek waar die uitnodiging staat, en een overschreven link is per direct ongeldig
voor iedereen die hem al had.

| Werkwoord | Bij meerdere entries |
|---|---|
| `GET .../services/invite/config` | **409**, met het aantal erbij. Liever geen antwoord dan een antwoord dat de rest verzwijgt |
| `PUT .../config/project` | **409**, vóór er iets in de wachtrij komt. Ook als de body `active` helemaal niet noemt: een PUT vervangt het hele blok, dus een body zonder de lijst wist hem net zo grondig |
| `PATCH .../config/project/active` | Gewoon uitgevoerd. Dit is de uitweg, zie hieronder |
| `DELETE .../config/project` | Gewoon uitgevoerd. Bewust niet geweigerd |

De 409 noemt de PATCH-route, want een weigering die niet vertelt wat wel werkt is een muur.

`DELETE` valt er met opzet buiten. Die zegt "wis dit configblok" en doet dat ook, met of zonder
gevel; hij houdt zich niet voor dat er een entry is. Hem ook weigeren zou een project met
meerdere invites zonder enige weg naar een schone lei zetten.

### De lijst-PATCH blijft staan, als expliciete uitweg

De PATCH op `invite.active` uit de vorige paragraaf verdwijnt niet. Die is nu twee dingen: de
manier om een entry te wijzigen zonder de rest over te typen, en de gedocumenteerde uitweg uit
het enkelvoud. Daar is de lijst gewoon een lijst, dus een tweede uitnodiging gaat hierlangs:

```bash
curl -X PATCH https://.../api/v2/projects/algor-odc/services/invite/config/project/active \
  -H "X-API-Key: $KEY" -H "Content-Type: application/json" \
  -d '{"add": [{"key": "tweede-geheim", "realm-roles": ["editor"]}]}'
```

Vanaf dat moment weigeren de PUT en de GET, tot er weer een over is. Dat is de bedoeling: de
gevel meldt zichzelf af zodra hij niet meer klopt.

### Twee plekken die hetzelfde vinden, bewust niet aan elkaar geknoopt

Het formulier pint `active` ook af op precies een. Dat is dezelfde aanleiding, maar een andere
vraag (een widget versus een request body), dus de twee zijn niet aan elkaar geknoopt. Ze
verwijzen wel naar elkaar: `INVITE_ACTIVE_EDITABLE` noemt `api_singular_lists` en andersom, zodat
wie de een omzet ook naar de ander kijkt.

## De uitnodigingscode komt terug

**Besluit, geen vergissing.** Een read van `invite.config` geeft `active.key` gewoon terug,
en een write die er een genereerde meldt hem in `generated`. Wie hier over een half jaar
langsloopt en denkt "een sleutel in een leesantwoord, dat kan niet kloppen": dat is
afgewogen en zo bedoeld.

Drie argumenten:

1. **De code IS de uitnodiging.** Je nodigt iemand uit door hem die link te sturen. Wie de
   code niet kan teruglezen kan de uitnodiging niet versturen, alleen vervangen -- en dat
   maakt een uitnodiging die al onderweg is ongeldig.
2. **Hij is niet geheim in de gewone zin.** Wie de link heeft kan hem inwisselen, dus hij is
   precies zo geheim als het kanaal waarover je hem stuurt.
3. **Verbergen voor de projecteigenaar beschermt niemand.** Die heeft de projectsleutel al,
   waarmee hij de invite kan overschrijven, de rollen kan veranderen en de dienst kan
   uitzetten.

Dit gold eerder andersom, en het is teruggedraaid. De code deed het masker overigens nooit:
de leesroute gaf de sleutel al terug terwijl de toelichtingen eromheen beloofden dat hij dat
niet deed. Wat er wél misging was iets anders: een lege sleutel werd nergens ingevuld.

### Een lege sleutel wordt gegenereerd, en die krijg je te horen

De portal vult een leeggelaten sleutel al sinds RC-13 met een willekeurige 128-bits waarde
(`post_merge`). De API-schrijfweg deed dat niet, dus wie `key: ""` stuurde -- wat het
hulpteksten-verhaal van het formulier uitnodigt -- kreeg een uitnodiging met de link
`/invite/`. Beide wegen lopen nu door dezelfde `Service.generate_missing_values`, en het
antwoord draagt wat er ingevuld is:

```json
{
  "service": "invite",
  "target": "project",
  "changed": true,
  "generated": {"services/invite/config/active[0]/key": "example-key-Xk3pQ7rL2m"},
  "status": "accepted",
  "task_id": "...",
  "task_type": "rollout_project"
}
```

Het veld is generiek (`{yaml-pad: waarde}`) en leeg zodra de aanroeper alles zelf meegaf,
wat het normale geval is. Vandaag is de uitnodigingssleutel de enige inwoner.

**Wat hier NIET onder valt:** de waarden van `user-env-vars`. Die kunnen langlevende
geheimen bevatten die met het versturen van een link niets te maken hebben, en ze blijven
ontoegankelijk via de API (`Service.owned_value_is_secret`). De twee gevallen consistent
maken is precies de fout die hier niet gemaakt moet worden.

## Velden die het platform schrijft

**De regel: de API kan configdata die OPI zelf zet nooit wissen en nooit aanpassen.**

Dezelfde klasse fout als hierboven, met een scherpere rand. Een configblok mengt twee
soorten veld: instellingen die een gebruiker kiest, en velden die OPI zelf schrijft. De
PUT dumpt met `exclude_unset=True` en vervangt het HELE blok, dus een veld dat de afzender
niet noemde verdween. Bij een instelling is dat "terug naar de standaard"; bij
platformdata was het onherstelbaar.

`keycloak.realms` is waar het pijn deed. Het bevat de realm, de inloggegevens van de
realm-admin en de OTP-seed, AGE-versleuteld en verder nergens opgeslagen. Een
`PUT /api/v2/projects/{p}/services/keycloak/config/project` met alleen
`{"template": "sso-only"}` liet letterlijk dat over. Daarna liep het project vast op de
duplicate-admin-klep in `keycloak_manager`, en de enige uitwegen waren de git-historie van
het projectbestand of een beheerder op de master-realm.

De regel is generiek en niet keycloak-specifiek: elke dienst zegt zelf welke velden van
OPI zijn, via `Service.platform_managed_fields(layer)` -- dezelfde soort haak als de
andere declaraties in de catalogus. Een dienst die niets declareert krijgt een lege
verzameling en werkt precies zoals eerst. De standaardimplementatie leest de markering van
het veld zelf, naast zijn eigen beschrijving:

```python
realms: list[KeycloakRealm] = Field(
    default_factory=list,
    json_schema_extra={PLATFORM_MANAGED: True},
    description="Per-cluster realm admin connections. Written and managed by the platform...",
)
```

Op het veld en niet in een lijst met sleutelnamen elders, om twee redenen. Het kan niet
uit de pas lopen met het veld dat het beschermt -- een hernoemd veld neemt zijn markering
mee, waar een aparte lijst stil een sleutel zou beschermen die niet meer bestaat. En het
komt in het schemafragment en in `/openapi.json` terecht (`x-platform-managed: true`), dus
een client ziet dat het veld niet van hem is in plaats van dat te ontdekken door het kwijt
te raken. Een dienst waarbij het antwoord per laag verschilt overschrijft de haak.

Wat er gebeurt, op alle drie de werkwoorden:

- **PUT met het veld erin: 422**, met een melding die het veld noemt, vóór er iets in de
  wachtrij komt. Niet stilzwijgend negeren-en-doorgaan: wie het veld meestuurde denkt dat
  hij het zette, en een schrijfactie die succes meldt terwijl ze een deel van de body
  weggooit liegt over wat ze deed.
- **PUT zonder het veld: gewoon uitgevoerd**, en de opgeslagen waarde wordt letterlijk
  meegenomen -- niet opnieuw gevalideerd en niet opnieuw gedumpt, dus geen normalisatie en
  geen default-expansie erop.
- **DELETE**: het blok houdt precies deze velden over en laat de rest vallen. "Reset mijn
  instellingen" mag niet "gooi het realm-adminwachtwoord weg" betekenen.
- **PATCH**: een lijst die het platform bezit krijgt geen route; toevoegen of weghalen is
  een wijziging als elke andere.
- **Een config die zelf een LIJST is, valt buiten deze regel.** `persistent-storage`,
  `temp-storage` en `attachments` hebben geen benoemde velden op het hoogste niveau, dus
  het platform kan er geen van bezitten en er is niets te weigeren. Dat is geen detail
  van de implementatie: de controle liep hier een tijd op een 500 omdat ze op een lijst
  naar sleutels greep, en de PUT op die drie diensten was daardoor onbruikbaar terwijl de
  PATCH ernaast bleef werken.

**De GET laat deze velden weg.** Dat hoort bij de weigering: read-modify-write is de
normale manier om dit endpoint te gebruiken, dus een client de waarde teruggeven waarvoor
hij vervolgens een 422 krijgt zou de weigering tot een valstrik maken. Meteen ook het
AGE-versleutelde realm-adminwachtwoord uit een API-antwoord, waar het niets te zoeken had.

De grens loopt bij de API, niet bij de code: `keycloak_manager` en de goedkeuringsflow
schrijven deze velden via hun eigen weg (`view.set(...)`) en blijven dat gewoon doen --
anders zou geen enkele uitrol nog een realm kunnen aanmaken. Het behoud zit daarnaast op
`ServiceAdapter.set_service_config` en zijn DELETE-broer, het ene pure mutatiepunt, zodat
een toekomstige schrijfweg die niet via een route loopt de bescherming erft in plaats van
hem te moeten onthouden.

Twee kanttekeningen bij de huidige inventaris:

- **`publish-on-web.domains`** (de domeingoedkeuringen met hun verdicthistorie) is
  gemarkeerd, maar er is vandaag geen projectniveau-configroute voor die dienst, dus geen
  enkele generieke schrijfactie kan er nu bij. De markering is vooruitlopend: het model
  voor die laag bestaat, de richtlijn is dat een laag met een model een endpoint hoort te
  krijgen, en op de dag dat iemand dat doet mag het auditspoor niet in de vuurlinie
  liggen. Het blok wordt wél door het platform geschreven als GEVOLG van een
  deployment-schrijfactie: een `PUT .../config/deployment/{d}` met een nog niet
  goedgekeurd domein maakt de aanvraag aan en meldt hem terug in `approvals`. Dat is de
  keerzijde van dezelfde regel -- de client vraagt aan, het platform beslist en schrijft
  op. Zie `features/domain-configuration.md`.
- **Bewust niet gemarkeerd**: de clone state (`generation`/`revisions`) van
  `postgresql-database` en `minio-storage` op deploymentniveau, en van de opslagdiensten
  op deployment-componentniveau. Die blokken bevatten uitsluitend platformdata, dus de
  fout "ik wilde mijn instelling wijzigen en raakte platformdata kwijt" kan er niet
  optreden -- en markeren zou de generieke PUT daar stil krachteloos maken.
  `invite.active[].key` is platform-gegenereerd maar zit IN een lijstitem; een
  veldmarkering reikt daar niet, de PATCH hierboven is die bescherming.

### Example

```bash
# keycloak (project-level). The body IS KeycloakConfig -- see its fields in the spec.
curl -X PUT https://.../api/v2/projects/algor-odc/services/keycloak/config/project \
  -H "X-API-Key: $KEY" -H "Content-Type: application/json" \
  -d '{"template": "algoritmeregister", "additional_redirect_uris": ["http://localhost:8080/*"]}'
# -> 202 Accepted: the config IS written; task_id is the ROLLOUT, also when there is
#    nothing to roll out. Poll /api/tasks/{task_id} to follow the round.

# health-check on a named component. scheme is a Literal -> the spec lists the enum.
curl -X PUT https://.../api/v2/projects/algor-odc/services/health-check/config/component/backend \
  -H "X-API-Key: $KEY" -H "Content-Type: application/json" \
  -d '{"scheme": "http", "port": 8080, "liveness-path": "/healthz"}'

# read everything
curl -H "X-API-Key: $KEY" https://.../api/v2/projects/algor-odc/services/keycloak/config

# clear
curl -X DELETE -H "X-API-Key: $KEY" \
  https://.../api/v2/projects/algor-odc/services/keycloak/config/project
```

## Toegestane waarden per veld

Het schema zegt welke velden er zijn; `x-choices` en `x-choices-source` zeggen welke waarden erin mogen. Ze worden bij het opbouwen van `/openapi.json` afgeleid uit dezelfde `values_provider` waarmee het formulier in de portal zijn keuzelijst vult (`opi/api/openapi_choices.py`), dus er is geen tweede lijst die kan gaan afwijken.

- **`x-choices`** staat op een veld met een vaste lijst en bevat per waarde `const` (de waarde), `title` (het label) en soms `description`. Kent het configmodel de keuze zelf, dan staat er ook een gewone `enum` en zijn dat dezelfde waarden; `x-choices` voegt dan alleen het label toe. Staat er geen `enum`, dan accepteert het model een breder formaat en is dit de lijst die de portal aanbiedt: `sleep-after-deploy` neemt elke duur (`90m` mag), maar biedt `4h` tot en met `168h` aan.
- **`x-choices-source`** staat op een veld waarvan de waarden uit het project komen, met `description` en, als er een endpoint voor is, `endpoint` en `path`. Een opsomming zou daar een momentopname van een willekeurig project zijn. Voorbeeld: `waker-component` van sleep-mode wijst naar `GET /api/v2/projects/{project_name}/components`, `components[].name`.
- Booleans krijgen geen keuzelijst: het formulier toont Ja/Nee, maar de API wil een echte JSON-boolean, en dat zegt het type al.
- Een standaardwaarde staat gewoon in `default`.

Elke provider die een service-configveld vult declareert zelf welke van de twee het is (`options_source` op de provider, `None` als de lijst vastligt). Zonder die declaratie komt er geen keuzelijst in de documentatie, want een projectafhankelijke lijst zonder project zou de paar overgebleven opties tonen alsof dat de toegestane waarden zijn.

## How it works

The typed body is validated by FastAPI at request time (an unknown or out-of-enum
value returns 422 immediately). Since RC-530 the write happens IN the request, through the
editables engine: `_write_service_config` builds an `ApiEntrance`
(`opi/http/service_config_edit.py`) whose write set is the services list of the target
layer plus the project-level one, and `edit_project_file` validates, merges, weighs the
change (`service.configure`, or the action the difference names) and saves. Only the
rollout goes to the queue, as `rollout_project`. A refusal that used to be a failed
`configure_service` task is a 4xx now; see
[project-wijzigen-een-pad.md](project-wijzigen-een-pad.md). The task type and its handler
stay for a task that was already queued when this version started. The mutation itself is the pure `ServiceAdapter.set_service_config` /
`remove_service_config`: it writes the same `{name, config}` (project) /
`{reference, config}` (component/deployment) records the wizard writes, finds an
existing entry with `service_entry_name` and promotes a bare-string selection in
place rather than appending a duplicate. Only the fields the caller actually sent are
written (`model_dump(exclude_unset=True)`), so an unset optional field leaves no key.

Configuring a service on a **component or deployment implicitly selects it at the
project level** (a bare-string entry in the root `services` list), so the caller does
not have to add it to the root list first -- a component service must resolve to a
project-level service (a structural check). No explicit project-level config is
assumed: if the service genuinely requires project-level config, the bare selection
fails validation there, which is a clear signal rather than a silent gap. An existing
project entry (bare or configured) is never duplicated or demoted. A bare selection
carries no config, so it does not appear in the read (`GET .../config`).

The save chokepoint (`save_and_commit_project` -> `validate_service_configs`) is the
backstop: it re-validates the block against the service's typed model, so a config
that slips past the request-time check still fails the task with `validation_error`.
The message puts the location before each reason (`registries, nummer 2: ...`, list
indexes counted from 1; the location carries field names, list indexes and dict keys,
never a value), and appends the accepted-field list only when a key is unknown
(`extra_forbidden`): for a wrong or missing value inside a field it would suggest the
field itself is not accepted. No schema-version bump and no change to the global
project schema is involved: the record shapes are already valid there. After a
successful write the project is processed (reconciled) so the config takes effect, scoped
to the deployments the config touches. A write that changed nothing is a quiet, idempotent
no-op and reconciles nothing, a `PUT` or `PATCH` of the same values included. A concurrent
change that could not be merged comes back as `error_type: "conflict"`, not as
`internal_error`.

## Which services are configurable, and where

Measured from the registry (not assumed):

| Target | Services |
|---|---|
| `project` | authorization-wall, keycloak, namespace-postgresql-database, redis, sleep-mode, minio-storage |
| `component` | attachments, health-check, metrics-scraper, persistent-storage, temp-storage, publish-on-web |
| `deployment` | minio-storage |

`namespace-redis` and `platform` carry no config by design and expose no target.
`postgresql-database` has a config model but declares it on no layer, so it is not
configurable through this endpoint (a known gap, tracked in
`docs/service-review-2026-08.md`).

## Relationship to the older endpoints

`POST /api/v2/projects/{p}/services` and its v1 twin (add-a-service-by-name) are
marked **deprecated**: the typed config endpoints select a service and set its config
in one call. The component `services: list[str]` fields on the add/update-component
endpoints stay -- they are bare-name *selection*, which this config surface does not
replace -- but per-service config now belongs here. The image-update endpoint's
per-mount storage *actions* (clone/recreate) are storage operations, not config, and
are out of scope.

## Niet hier: het geheim van een deployment vervangen

Een credential is geen config. Het wachtwoord, de secret key en het clientsecret van
een deployment worden door OPI gemaakt en staan niet in het projectbestand, dus ze gaan
niet via deze routes. Vervangen doe je met
`POST /api/v2/projects/{p}/deployments/{d}/:rotate-credentials`, beschreven in
`features/credentials-van-een-deployment-vervangen.md`.

## Dependencies

- Service registry and the `Service` config hooks (`opi/services/catalog/base.py`).
- Async task system (`opi/services/tasks/async_task_service.py`, `opi/worker_main.py`).
- The save chokepoint `ProjectManager.save_and_commit_project` ->
  `validate_service_configs`.

## Tests

- `tests/test_service_config_api.py` -- the pure core, the round-trip through the
  validation chokepoint, the endpoint helpers, a measured API-config coverage
  guard over every service, and (`TestSingularConfigFacade`) the single-entry surface
  in both directions plus its typo guard.
- `tests/test_v2_flow.py::TestSingularServiceConfigSurface` -- de HTTP-kant van het
  enkelvoud: het OpenAPI-schema zonder array, de PUT die een lijst van een wegschrijft,
  de 409 bij meerdere entries op zowel lezen als schrijven, en de PATCH die er wel bij kan.
- `tests/test_v2_flow.py::TestConfigureServiceFlow` -- the HTTP surface: the catalog
  list, the typed-body upsert/clear task payloads, the OpenAPI per-service schema,
  auth, and the 404/422 gates.
- `tests/test_openapi_config_choices.py` -- de toegestane waarden in `/openapi.json`,
  met sleep-mode als concreet geval, plus de drift-lock tussen keuzelijst en `enum` en
  de eis dat elke provider zijn bron declareert.
