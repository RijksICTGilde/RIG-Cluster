# Env-vars en aliassen via de API

De omgevingsvariabelen en aliassen van een component zijn nu ook via de REST-API te
beheren, per stuk, naast de portalwegen: de wizard en de bewerkmodals voor aliassen,
en voor env-vars sinds RC-388 het venster achter een verse step-up (zie
[omgevingsvariabelen-achter-step-up.md](omgevingsvariabelen-achter-step-up.md)).

## Waarom dit er niet al was

`user-env-vars` en `aliases` waren de enige twee geregistreerde services zonder ook maar
één endpoint. Dat was geen vergissing. De generieke config-routes
(`PUT/DELETE /projects/{p}/services/{svc}/config/...`) schrijven het config-blok in een
`services:`-lijst, en deze twee services schrijven juist een **eigen property op het
component** (`user-env-vars:`, `aliases:`). De generieke machinerie zou dus het verkeerde
ding adresseren, en `_accepts_config_at` in `opi/api/v2/router.py` sluit ze daarom
bewust uit.

Wat ontbrak was een endpoint voor de owned-property-vorm. Dat is wat hier staat.

## De endpoints

Twee padvormen, vijf operaties per vorm:

```
componentniveau            /api/v2/projects/{project}/services/{svc}/values/component/{component}
deployment/componentniveau /api/v2/projects/{project}/services/{svc}/values/deployment/{deployment}/component/{component}
```

| operatie | methode + pad | body |
|---|---|---|
| lezen | `GET .../values/...` | - |
| toevoegen (1..n) | `POST .../values/...` | `{"values": {"NAAM": "waarde", ...}}` |
| wijzigen (1..n) | `PATCH .../values/...` | `{"values": {...}}` |
| verwijderen (1) | `DELETE .../values/.../{key}` | - |
| verwijderen (n) | `POST .../values/.../:delete` | `{"keys": [...]}` |
| alles verwijderen | `DELETE .../values/...` | - |

Bulk is de basisvorm: een mapping van lengte 1 is het enkelvoudige geval, dus er is geen
aparte enkelvoudige variant. `POST .../:delete` volgt de bestaande actie-conventie
(`:upsert-deployment`, `:refresh`).

**Toevoegen faalt op een bestaande naam (409), wijzigen en verwijderen op een ontbrekende
(404).** Anders overschrijft een typefout stil een waarde, en omdat de opgeslagen vorm
versleuteld is, ziet niemand dat terug in de diff. Zie "Validatie" voor de vorm van die
twee antwoorden.

### Lezen: dezelfde vorm, met maskering waar dat moet

Er was geen leesendpoint, met als argument dat een waarde teruglezen het geheim zou
uitleveren dat deze endpoints versleuteld houden. Dat argument klopt voor een
env-varwaarde en **niet** voor een alias: een alias is een verwijzing naar een
platformvariabele, de waarde *is* de koppeling. Zonder leespad waren `zad env list` en
`zad alias list` onmogelijk, terwijl de `explanation` van de dienst wél naar dit pad
verwijst als de plek waar zijn variabelen staan (RC-66).

`GET` op hetzelfde pad geeft daarom `{"service", "target", "component", "deployment",
"values"}`, met `values` in dezelfde vorm als de `POST` erop schrijft:

```jsonc
// GET .../services/aliases/values/component/backend
{"values": {"POSTGRES_HOST": "$DATABASE_SERVER_HOST", "LEGACY_LITERAL": "***"}}

// GET .../services/user-env-vars/values/component/backend
{"values": {"API_TOKEN": "***", "DEBUG": "***"}}
```

Wat getoond mag worden bepaalt **de dienst zelf**, per waarde
(`Service.owned_value_is_secret`, `opi/services/catalog/base.py`): standaard is elke
waarde een geheim, en alleen `aliases` zegt iets anders - voor een waarde die een
verwijzing naar een bestaande platformvariabele is. Dat oordeel kan pas ná ontsleutelen
vallen, want in het bestand is alles versleuteld; dat is precies waarom één regel op de
opslagvorm elke alias als `***` teruggaf.

Het lezen is **synchroon** (het leest het projectbestand, er valt niets in de wachtrij te
zetten), kent dus geen `rollout`-parameter en geeft 200. Een component of deployment dat
er niet is, is een 404; opgeslagen waarden die niet te ontsleutelen zijn een 422, want dat
is iets anders dan "er zijn er geen".

### Een eigen omgevingsvariabele is niet terug te lezen, en dat blijft zo

Dit is de vraag die het vaakst terugkomt, dus hier staat het antwoord én de reden.

`aliases` kan uit de waarde zelf afleiden dat er niets te verbergen valt; `user-env-vars`
kan dat niet. `APP_MODE=productie` en een databasewachtwoord zijn dezelfde soort tekst.
Er is een tijdje een markering per waarde geweest waarmee de schrijver kon zeggen "deze is
geen geheim", precies om een typefout in zo'n variabele vindbaar te maken. Die is er weer
uit gehaald.

**De afweging.** Een omgevingsvariabele kán een geheim bevatten, en een leespad is voor een
geautomatiseerde client die het aangepraat krijgt net zo makkelijk te bereiken als voor de
eigenaar van het project zelf. Het gemak van terugleren weegt daar niet tegenop. Dus:

> De waarden van `user-env-vars` worden nooit teruggegeven, omdat ze geheimen kunnen
> bevatten. Zetten en wijzigen kan; teruglezen niet. Er is geen vlag, geen parameter en
> geen uitzondering per waarde.

Wat je wél krijgt zijn de **namen**, en daar is het leesendpoint ook voor: welke variabelen
een component heeft, en of degene die je zojuist schreef er staat.

**Aliassen doen dat wel, en dat verschil is geen inconsistentie.** Een alias is een
verwijzing naar een platformvariabele (`$DATABASE_SERVER_HOST`); de waarde *is* de
koppeling en is per definitie geen geheim, dus maskeren zou juist verbergen waar de lezer
naar vroeg. Een aliaswaarde die géén verwijzing is, wordt wél gemaskeerd. Het oordeel ligt
bij de dienst (`Service.owned_value_is_secret`), nooit bij het verzoek.

De reden staat vastgelegd bij `Service.owned_value_is_secret` en bij
`_make_values_read_endpoint`, want dat zijn de twee plekken waar iemand hem later zou
willen omdraaien.

### Aliassen hebben geen deploymentniveau

`user-env-vars` heeft endpoints op **beide** niveaus, `aliases` **alleen op
componentniveau**. Dat is geen omissie maar de vorm van het projectbestand: het
`deployment-component`-object in `opi/schemas/project_v2.json` heeft
`additionalProperties: false` en geen `aliases`-property.

Er is bewust voor gekozen (8 augustus 2026, opdrachtgever) daar **geen schemawijziging**
voor te doen. Aliassen op deploymentniveau zou een nieuwe `x-zad-schema-version` plus een
legacy-patch vragen, en het aliasmechanisme verdwijnt op termijn sowieso ten gunste van
env-vars; die investering is het niet waard.

Een aanroep op `/services/aliases/values/deployment/...` geeft daarom een 404: er is geen
route, en dus ook geen schrijfactie die het schema alsnog zou breken. Om te voorkomen dat
een client dat pas uit die 404 hoeft af te leiden, meldt `GET /api/v2/services` het nu per
service:

```json
{"name": "aliases",        "value_targets": ["component"]}
{"name": "user-env-vars",  "value_targets": ["component", "deployment-component"]}
```

## De opslagvorm

Dit is het lastigste deel, en waar een naïeve implementatie een geheim in plaintext in git
zet. Beide velden worden **hetzelfde** opgeslagen: **één** AGE-blok voor de hele set, met
`KEY=value`-regels erbinnen.

Wijzigen is dus altijd **ontsleutelen -> muteren -> opnieuw versleutelen**; een blok kun je
niet per regel bewerken. `opi/services/component_values.py` is de enige implementatie
daarvan, en een dienst verklaart alleen nog *dat* hij zo'n waardenmap bezit
(`owned_values_map`, `opi/services/catalog/base.py`).

### Aliassen waren een uitzondering (RC-106)

Tot RC-106 werden aliassen **per sleutel** bewaard: een mapping met leesbare namen en elke
waarde apart versleuteld, gedeclareerd met `ValueStorage.PER_VALUE`. Dat onderscheid was
nooit een keuze over aliassen zelf, en het lekte overal doorheen -- elke lezer moest een
eigen ontsleutelstap doen en kon die vergeten. Dat gebeurde ook: er stond een AGE-blok als
waarde op de componentkaart, en in het bewerkveld stond `__opi-redacted-secret__` omdat de
sessieredactie afdaalde in de mapping en per aliasnaam oordeelde. `user-env-vars` ontsprong
die dans alleen omdat dat één blok is en dus nooit een afdaling werd.

De dienst zegt bovendien zelf dat een alias die naar platformvariabelen verwijst géén geheim
is (`AliasesService.owned_value_is_secret`), en de validator weigert een alias zonder
verwijzing -- dus de versleuteling per waarde beschermde iets wat per definitie geen geheim
was.

**Lezen** kent daarom drie vormen, **schrijven** nog maar één:

| vorm | gelezen | geschreven |
|---|---|---|
| één AGE-blok | ja | ja |
| onversleutelde mapping | ja (blijft geldig in het projectschema) | nee |
| mapping met een AGE-blok per waarde | ja (de vorm van voor RC-106) | nee |

Er is geen migratie: een project met de vorm per sleutel blijft leesbaar en wordt bij de
eerste bewerking als blok weggeschreven.

Eén gevolg is zichtbaar op de API. Een waarde die niet heelhuids door een `KEY=value`-regel
komt -- omringende aanhalingstekens -- is nu ook voor aliassen een 422. Dat was hij voor
`user-env-vars` al; aliassen ontsnapten eraan omdat hun waarde nooit als zo'n regel werd
teruggelezen.

## Fail-closed

Deze twee valkuilen zaten er al, en de keuze hierin is bewust:

1. **`KeyValueConverter._maybe_encrypt` ving breed af en gaf dan de plaintext terug**
   met een warning (`opi/forms/editables/converters.py`). Voor een formulier leek dat
   verdedigbaar; voor een schrijfpad is het fail-open op een geheim. Dat was de reden om
   hem hier niet te hergebruiken: `component_values.py` is een eigen, fail-closed
   schrijfhelper. **Die aparte wijziging is RC-463**: de converter heet nu `_encrypt` en
   gooit `AgeEncryptionError` zonder projectsleutel, dus beide paden zijn fail-closed.
2. **`UserEnvVarsEncryptGenerator` liep alleen over `components[*]`**, terwijl dezelfde
   service ook `deployments[*]/components[*]/user-env-vars` bezit. De generator was de
   vangnetlaag voor wanneer er niets anders versleuteld had, en een vangnet dat de helft
   van de lagen dekt laat de andere helft in plaintext in git belanden. Eerst gerepareerd
   over beide lagen, en met RC-463 weg: de wizard heeft vanaf zijn eerste stap een
   projectsleutel, dus de converter versleutelt meteen en er valt niets te repareren.

Concreet betekent fail-closed hier:

- geen publieke sleutel op het project -> er wordt **niets** geschreven, de taak faalt;
- een opgeslagen waarde die zich als AGE-versleuteld aandient maar niet ontsleutelt ->
  fout, niet "geef de ciphertext maar door" (dat zou hem bij de volgende schrijfactie als
  plaintext terugzetten).

## Geen commit zonder wijziging

AGE is niet deterministisch: dezelfde waarde opnieuw versleutelen geeft andere ciphertext.
Zonder maatregel zou elke aanroep een commit in `zad-projects` opleveren, ook als er niets
veranderde. De vergelijking gebeurt daarom **na ontsleutelen**, op de platte waarden. Levert
dat hetzelfde op, dan geeft de wijzigingsfunctie `None` terug: geen commit, geen uitrol, en
`changed: false` in het taakresultaat.

### Wat er daarom geweigerd wordt aan de randen van een waarde

De no-op-detectie hierboven werkt alleen als een waarde er hetzelfde uit komt als hij erin
ging. Twee normalisaties op het leespad doen dat niet:

| normalisatie | waar | raakt |
|---|---|---|
| `decrypt_age_content_sync` doet `.strip()` op de plaintext (dat moet: de armored vorm eindigt op een newline) | beide vormen | witruimte aan begin/eind |
| `validate_and_parse_env_vars` leest `KEY=value` zoals een shell dat doet en haalt één paar omringende aanhalingstekens weg | alleen `BLOCK` (`user-env-vars`) | `"q"` -> `q`, `'q'` -> `q` |

Een waarde die daardoor verandert zou twee beloftes tegelijk breken: hij komt anders terug
dan hij geschreven is, en de opgeslagen set zou nooit gelijk zijn aan de gevraagde - dus
elke aanroep zou opnieuw committen in `zad-projects`, precies de churn die hierboven
uitgesloten is.

De API weigert zulke waarden daarom met een **422**, voordat er iets in de wachtrij komt:

- randwitruimte (`" x "`, `"x "`, `" x"`, een waarde die alleen uit spaties bestaat) op
  **beide** velden;
- een paar omringende aanhalingstekens (`"q"`, `'q'`, `""`) alleen op `user-env-vars`;
  bij aliassen blijven die gewoon staan.

Aanhalingstekens *binnen* een waarde (`say "hi" now`), een `=` in de waarde en een lege
waarde zijn gewoon toegestaan. De melding noemt de naam en nooit de waarde.

Bewust niet gekozen: de waarde stil normaliseren (dan krijgt de workload iets anders dan
gevraagd), of hem quoten/escapen op het schrijfpad (zelfde probleem, plus een tweede
opslagvorm om te lezen). De controle staat in `validate_value_for_storage`
(`opi/services/component_values.py`) en wordt zowel door de route als door
`ProjectManager.set_component_values` aangeroepen, zodat er geen schrijfpad omheen loopt.
Toetsen: `TestStorageFidelity` in `tests/test_component_values.py`, plus de 422-toetsen in
`tests/test_component_values_api.py` en de weigering op het schrijfpad in
`tests/test_component_values_manager.py`.

## Twee lagen blijven apart

`user-env-vars` bestaat op twee niveaus die bij het uitrollen samengevoegd worden
(deployment-component wint per sleutel). Die merge betekent alleen iets zolang beide
waarden op hun eigen plek staan. Eén service die beide lagen bezit is precies de situatie
waarin je ze per ongeluk naar één plek schrijft, dus dat is apart vastgelegd in
`tests/test_component_values_manager.py`.

## Rollout en asynchroon

Net als de omliggende endpoints:

- **202** met een taak-id en een `Location`-header; het resultaat via `/api/tasks/{id}`.
  Sinds RC-530 schrijft de route in het verzoek en is die taak de UITROL
  (`rollout_project`): een 202 betekent dat de waarden er al staan. Verandert de opgeslagen
  set niet, of is er niets uit te rollen, dan is het antwoord nog steeds 202, met
  `changed: false`, en meldt de taak een ronde die hij niet hoefde te maken.
- **`?rollout=false`** slaat de uitrol over: de wijziging gaat wel het projectbestand in en
  wordt gecommit, maar er worden geen manifesten gegenereerd en er bereikt niets het
  cluster. Uitrollen doe je dan later met
  `POST /api/v2/projects/{project}/:refresh`. De taak komt er wel, en meldt de overgeslagen
  ronde.
- **403** als dit component op productie staat en de aanroeper geen verse tweede factor
  heeft (RC-530, B6): het antwoord is het problemdetail `urn:zad:step-up-required`.

Schrijven gaat sinds RC-530 via de editables-engine en `update_project`
(`opi/http/component_values_edit.py`), die de wijziging ook weegt; de ronde decrypt ->
bewerking -> encrypt zit in de merge, op de staat waarop de opslag landt. De taakhandler
`handle_configure_service_values` blijft staan voor een taak die al in de rij stond. Het
env-vars-venster van het portaal loopt door dezelfde entrance, met de authority van de
sessie; zie
[env-vars-en-service-values-een-pad.md](env-vars-en-service-values-een-pad.md). Daar staat
ook de operatie `replace`, die het venster gebruikt en die geen endpoint heeft: de API
adresseert per sleutel, zodat twee clients niet elkaars sleutels weggooien.

Een gelijktijdige wijziging die ook na opnieuw toepassen niet samen te voegen is, komt
terug als `error_type: "conflict"` en niet als `internal_error`.

## Validatie

- **Namen** moeten voldoen aan `^[A-Za-z_][A-Za-z0-9_]*$` - voor aliassen net zo goed als
  voor env-vars: een alias wórdt een omgevingsvariabele.
- **Waarden** mogen geen newline, carriage return of null-byte bevatten, want env-vars gaan
  als `KEY=value`-regels over de lijn.
- **Waarden die de opslagvorm niet byte-voor-byte overleven worden geweigerd** (zie
  hieronder).
- **Een aliaswaarde moet naar een bestaande platformvariabele verwijzen.** `$DATABASE_SERVER_HOST`
  mag, `$BESTAAT_ECHT_NIET` niet, en een waarde zonder enige verwijzing ook niet. Die regel
  bestond al (`categorize_alias`) maar sloeg pas toe bij het uitrollen, zodat een typefout
  pas zichtbaar werd als de container opkwam (RC-66). Voor een **eigen** env-var geldt hij
  bewust niet: een dollarteken in een wachtwoord is geen typefout. De regel staat in
  `opi/services/catalog/aliases/references.py` en hangt onder
  `Service.validate_owned_value`, en de route en het env-vars-venster vragen hem via
  `check_values_storable` (`opi/http/component_values_edit.py`), zodat ze dezelfde toets doen.
- Beide leveren een **422** op voordat er iets in de wachtrij komt. Een naam die in het
  *pad* staat (de enkelvoudige delete) wordt op dezelfde manier afgekeurd.
- Een onbekend project, component of deployment is een **404** op het verzoek zelf, niet een
  taak die minuten later faalt.
- **Een naam die er al is, is bij POST een 409** (RC-589). Dat is geen fout in de invoer maar
  een botsing met de huidige stand, en de code zegt dus wat de client moet doen: PATCH. De body
  noemt de namen als data, zodat niemand de Nederlandse melding hoeft te lezen:
  `{"detail": {"detail": "Bestaat al: A. ...", "existing": ["A"]}}`.
- **Een naam die er niet is, is bij PATCH en DELETE een 404**, met `{"detail": {"detail":
  "Onbekende naam/namen: A.", "unknown": ["A"]}}`, net zoals een onbekend component of
  deployment op hetzelfde pad. Geldt ook voor de enkelvoudige delete met de naam in het pad.
- Foutmeldingen noemen wel de naam, nooit de waarde.

## Voorbeelden

Alle aanroepen gaan met de projectsleutel (`X-API-Key`).

```bash
KEY=<project api key>
BASE=https://zad.sandbox.rijksapp.dev/api/v2/projects/mijnproject/services
```

### Env-vars op een component

```bash
# toevoegen (meerdere tegelijk)
curl -X POST "$BASE/user-env-vars/values/component/backend" \
  -H "X-API-Key: $KEY" -H "Content-Type: application/json" \
  -d '{"values": {"DATABASE_TIMEOUT": "30", "FEATURE_X": "on"}}'

# wijzigen
curl -X PATCH "$BASE/user-env-vars/values/component/backend" \
  -H "X-API-Key: $KEY" -H "Content-Type: application/json" \
  -d '{"values": {"DATABASE_TIMEOUT": "60"}}'

# er een verwijderen
curl -X DELETE "$BASE/user-env-vars/values/component/backend/FEATURE_X" -H "X-API-Key: $KEY"

# er meerdere verwijderen
curl -X POST "$BASE/user-env-vars/values/component/backend/:delete" \
  -H "X-API-Key: $KEY" -H "Content-Type: application/json" \
  -d '{"keys": ["DATABASE_TIMEOUT", "FEATURE_X"]}'

# alles weg
curl -X DELETE "$BASE/user-env-vars/values/component/backend" -H "X-API-Key: $KEY"
```

### Env-vars op een deployment-component (de override)

```bash
curl -X POST "$BASE/user-env-vars/values/deployment/deployment-1/component/backend" \
  -H "X-API-Key: $KEY" -H "Content-Type: application/json" \
  -d '{"values": {"LOG_LEVEL": "debug"}}'
```

Deze waarde wint bij het uitrollen van de gelijknamige waarde op het component; de
component-waarde blijft gewoon staan.

Dezelfde laag wordt gezet door `env_vars` op een component in de body van
`POST /api/v2/projects/{project}/:upsert-deployment`, met dezelfde validatie, dezelfde
versleutelde opslag en hetzelfde recht `service.write-values`. Dat is de weg voor een
pijplijn die een nieuwe image met zijn configuratie in één aanroep uitrolt; verwijderen
gaat alleen via de endpoints hier. Zie
[upsert-deployment-api.md](upsert-deployment-api.md).

### Aliassen (alleen op een component)

```bash
curl -X POST "$BASE/aliases/values/component/backend" \
  -H "X-API-Key: $KEY" -H "Content-Type: application/json" \
  -d '{"values": {"POSTGRES_HOST": "$DATABASE_SERVER_HOST", "POSTGRES_PORT": "$DATABASE_SERVER_PORT"}}'
```

### Meerdere wijzigingen, één uitrol

```bash
curl -X POST "$BASE/user-env-vars/values/component/backend?rollout=false" ...
curl -X POST "$BASE/aliases/values/component/backend?rollout=false" ...
curl -X POST "https://.../api/v2/projects/mijnproject/:refresh" -H "X-API-Key: $KEY"
```

## Waar het staat

| onderdeel | bestand |
|---|---|
| opslagvormen, versleutelen/ontsleutelen, operaties | `opi/services/component_values.py` |
| declaratie dat een service een waardenmap bezit | `opi/services/catalog/base.py` (`owned_values_map`) |
| de routes (registry-gedreven) | `opi/api/v2/router.py` (`_register_service_values_routes`) |
| de ingang van de API | `opi/http/component_values_edit.py` (`values_entrance`), via `opi/http/project_edit.py` |
| de ingang van het portaal | `opi/web/router_env_vars.py`, via dezelfde `values_entrance` |
| de use case (alleen nog de oude taak) | `opi/manager/service/values.py` (`set_component_values`), met de schrijfkern in `ProjectManager.set_component_values` |
| de taak (alleen nog voor wat al in de rij stond) | `opi/runtime/tasks/task_handlers_components.py` (`handle_configure_service_values`) |
| lezen (maskering per dienst) | `opi/api/v2/router.py` (`_make_values_read_endpoint`), `Service.owned_value_is_secret` |
| aliasregel (verwijzing bestaat) | `opi/services/catalog/aliases/references.py` |
| toetsen | `tests/test_component_values.py`, `tests/test_component_values_api.py`, `tests/test_component_values_manager.py`, `tests/test_component_values_read_api.py`, `tests/test_alias_reference_validation.py` |

Een service die in de toekomst ook een sleutel/waarde-property bezit, krijgt zijn endpoints
door `owned_values_map` te declareren - er staat nergens een servicenaam in de router.

## Afhankelijkheden

De `age`-binary (versleutelen/ontsleutelen) en een project met een AGE-sleutelpaar in
`config`. Beide zijn er in elk echt project; de toetsen slaan zichzelf over als `age`
ontbreekt.
