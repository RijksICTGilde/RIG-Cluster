# Een project wijzigen: één pad

Een projectbestand wijzigen had tien ingangen met drie merges, drie validatiesets, een
eigen uitrolscope per ingang en elk een eigen manier om een fout om te zetten. RC-483
bracht de portaalingangen naar één use case; RC-530 bracht de merge zelf naar één engine,
zette de weging op het verschil in plaats van op wat een route zegt te doen, en haalde de
muterende v1-API weg.

## De pijplijn

```
ingang (UI-formulier | API-body)
   |  vertaalt invoer -> submission in de vorm van een projectbestand, plus de editables
   |  die deze ingang mag schrijven; en uitkomst of exception -> zijn eigen antwoord
   v
opi/forms/editables/engine.py        apply_edit(stored, submission, flow, context)
   validators -> converter.write -> enforcers -> merge op de opgeslagen staat
   (afwezig = ongewijzigd, verwijderen expliciet) -> write set (default-deny)
   -> generators -> lifecycle-hooks (PRE_SAVE) -> transients weg -> normalisatie
   v
opi/manager/project/update.py        update_project(ProjectChange, EditAuthority)
   verse read als CAS-basis -> guards -> weging uit het verschil (weighing.py)
   -> goedkeuringsaanvragen -> store.save -> uitrolscope uit het verschil
   v
de uitrol als taak rollout_project (queue_rollout)
```

De engine raakt geen git, geen HTTP en geen request: in en uit gaan dicts. Dat is wat hem
op platte data toetsbaar maakt, en wat een UI-formulier en een API-body door hetzelfde
pad laat lopen.

Een API-route komt binnen via `edit_project_file` (`opi/http/project_edit.py`): die
valideert de veldenkaart, draait de engine en zet elke weigering om in het
foutantwoord van `api-editable-validation.md`. Een portaalroute die zijn eigen weigering
rendert gebruikt `run_entrance` uit dezelfde module: dezelfde entrance, dezelfde engine en
dezelfde opslag, met de `RequestAuthority` van de sessie in plaats van de `ApiAuthority`
van een sleutel.

## Wie er door loopt

| ingang | hoe hij de engine bereikt |
|---|---|
| bewerkwizard `POST /forms/wizard/{flow}/submit` (bewerkmodus) | `apply_write_paths` + `update_project` |
| bewerkmodal `POST /projects/{p}/modal-wizard/{flow}/step\|skip\|confirm` | `apply_modal_edit` -> `apply_edit` -> `update_project` |
| goedkeuringsroute `POST /admin/approvals/{p}/modal-wizard/{flow}/step/{sectie}` | `record_approval_decision` |
| v2 `POST`/`DELETE .../services/postgresql-database/schemas` | `edit_project_file` -> `apply_edit` -> `update_project` |
| de gegenereerde `PUT`/`PATCH`/`DELETE .../services/{svc}/config/{laag}` (59 routes) | `_write_service_config` -> `edit_project_file` |
| de gegenereerde values-routes van `user-env-vars` en `aliases` (15 routes) | `_write_component_values` -> `edit_project_file` |
| v2 `POST`/`PATCH`/`DELETE .../components` en `POST .../deployments/{d}/components` | `_write_component` -> `edit_project_file` |
| v2 `POST .../services` | `add_service_entrance` -> `edit_project_file` |
| de muterende bijlage-acties (5 routes) | de handler van de dienst -> `edit_project_file` |
| v2 `POST :upsert-deployment` en `PUT .../image` | `upsert_deployment_entrance` / `update_image_entrance` -> `edit_project_file` |
| v1 `POST .../images/push` (het deel dat de image zet) | `update_image_entrance` -> `edit_project_file` |
| de leden- en tokenroutes (6 in de API, 6 in het portaal) | `opi/http/member_edit.py` -> `update_project` |
| v2 `POST /projects` (aanmaken) | `create_project_file`: de ene write zonder `before` |
| portaal, een resource-pin vrijgeven | `apply_edit` -> `update_project` |
| portaal, env-vars-venster `POST .../env-vars` | `values_entrance` -> `run_entrance` -> `update_project` (zie `env-vars-en-service-values-een-pad.md`) |
| portaal, een component verwijderen `POST .../delete-component/{c}` | `delete_component_entrance` -> `run_entrance`, dezelfde entrance als de v2-DELETE |
| portaal, een bijlage verwijderen `POST .../attachments/{id}/delete` | `remove_attachment_entrance` -> `run_entrance`, dezelfde entrance als de bijlage-actie |

Drie writes lopen bewust NIET door de engine, elk met zijn reden in
`own_writers.json`:

- **het bestandsdeel van een deployment verwijderen** is de afsluiting van een teardown en
  hangt aan de bevestiging dat de manifests en de ArgoCD-app weg zijn. In het verzoek
  schrijven zou het entry weghalen terwijl de resources nog staan, en dan vraagt niemand de
  verwijdering nog aan.
- **de wizard-create** blijft in zijn taak: de gebruiker kijkt naar het voortgangspaneel
  waarin die stap staat, en het afgeronde bestand wordt al in het verzoek gevalideerd.
- **de sanitize-pass en de tuner** schrijven wat het cluster meldde, geen waarde die de
  aanroeper meegeeft. Dat zijn systeemschrijvers, net als de slaapstand en een restore.

Welke routes nog hun eigen weg hebben staat niet in deze tekst maar in
`operations-manager/python/tests/golden/own_writers.json`: de ratchet eronder meet het, en
de lijst kan alleen krimpen.

## De engine

`opi/forms/editables/engine.py` neemt drie dingen:

- **`stored`**: het projectbestand zoals git het nu heeft. Dezelfde read is de
  compare-and-swap-basis van de opslag.
- **`submission`**: wat deze wijziging zegt, in de vorm van een projectbestand. Een
  formulier bouwt hem uit zijn velden, een API-ingang met `build_submission` uit zijn body,
  of met een eigen functie als de wijziging afhangt van wat er staat (een entry toevoegen
  aan een lijst die hij niet meestuurt).
- **`EditFlow`**: de editables die deze ingang mag schrijven. `flow.write_paths` leidt
  daaruit de paden af; wat geen editable noemt wordt nooit geschreven. Daarnaast het doel
  (`FlowTarget`), de selectie (`ListSelectable`) en de `post_merge`-stappen.

Plus een `EditContext` met wat dit ene verzoek verder weet: de projectnaam, de selectie,
de lijsten zoals de ingang ze toonde (voor de doelverschuivingsguard) en de gestageerde
bijlagen.

Wat erin zit en waarom het data is en geen UI:

| stap | waar |
|---|---|
| veldvalidators, converters, enforcers | `validate_fields`, `convert_fields`, `enforce_rules` in de engine |
| redacted secrets terugzetten | `forms/wizard/secrets.py` |
| platform-fields en hidden-members terug | `ServiceAdapter`, `forms/wizard/members.py` |
| doelverschuiving weigeren | `guard_target_still_points_at_the_same_item` |
| lijstitem toevoegen of bijwerken | `apply_list_item_merge` |
| een selectie terugvlechten | `splice_selection` |
| write set, default-deny | `forms/wizard/write_set.py`, op editables |
| afhankelijke generators | `apply_dependent_generators` |
| PRE_SAVE-hooks | `forms/editables/lifecycle.py` |
| transients weg | `forms/editables/transients.py` |
| normalisatie van service-entries en literal scalars | `services/schema_migration.py`, `services/project_utils.py` |

Eén boomwandeling, `walk_editables` in `forms/editables/tree.py`, neemt zowel een
`EditableVisualizer` als een kale `Editable`. Daardoor hebben de write set, de hooks, de
resolvers en de transients de UI-laag niet meer nodig, terwijl het portaal zijn
visualizers gewoon kan blijven meegeven.

## Wat `update_project` doet

1. Een verse read uit git, die ook de CAS-basis van de opslag is.
2. De `apply` van de ingang: de engine, op die verse staat.
3. De guards uit `ProjectChange.guards`, een `frozenset[EditGuard]`:

   | guard | wat hij doet |
   |---|---|
   | `PLATFORM_FIELDS` | zet elk serviceconfigveld terug dat het platform zelf schrijft |
   | `HIDDEN_MEMBERS` | zet de service accounts en tokenhashes terug die het teamformulier niet draagt |
   | `APPROVAL_REQUESTS` | legt een aanvraag vast voor alles wat het project vraagt en niet heeft |
   | `WEIGHING` | weegt elke handeling die de wijziging vraagt, uit het verschil |
   | `STEP_UP` | eist een verse tweede factor voor een wijziging die productie raakt |

4. De opslag via `ProjectStore.save`, die als enige valideert en commit. Het commitbericht
   is een string of een callable: een ingang die pas na de merge weet wat hij deed (de
   upsert, die een create van een update onderscheidt en de velden noemt) geeft die
   callable mee, en `ProjectChange.message()` vraagt hem na de merge.
5. De uitrolscope, uit het verschil tussen voor en na.

## De weging, uit het verschil

Geen ingang weet wat zijn merge raakte, en wie in eigen woorden zegt wat hij doet kan het
te smal zeggen. `opi/manager/project/weighing.py` leest daarom per gebied af wat een
wijziging vraagt:

| gebied dat bewoog | handeling |
|---|---|
| `display-name`, `description`, `source-code`, `domains`, `users` | `project.edit` |
| de ledenlijst | `member.manage` |
| een component erbij | `component.add` |
| een component weg | `component.delete`, op dat component |
| een component gewijzigd | `component.update` |
| alleen `user-env-vars` of `aliases` van een component | `service.write-values` |
| een deployment erbij of gewijzigd | `deployment.write`, op die deployment |
| alleen de images van een deployment | `deployment.image-replace`, op die deployment |
| een component erbij in een deployment | `component.link` |
| een deployment weg | `deployment.delete`, op die deployment |
| een clone-from erbij of gewijzigd | `deployment.clone-from`, op de BRON |
| een dienst erbij | `service.add` |
| de config van een dienst | `service.configure` |
| de schemalijst van de database | `database.schema-manage` |
| de registries | `registry.add` |
| de bijlagencatalogus (onder `data`, niet onder `config`) | `attachment.manage` |
| een productiemarkering | `environment.set` |

Twee dingen daarbij:

- **Alleen images is geen deployment schrijven.** Dezelfde regel als `image_only_upsert`
  op de upsert, maar uit het verschil in plaats van uit de body: dat is wat een pijplijn
  met `ops-ci` op productie mag. Wat de image-vervanging zelf meeschrijft hoort daarbij: de
  disable die de redeploy-haken opheffen (RC-37), de slaapstand van de deployment, de
  registry waar het nieuwe image uit komt (een gedocumenteerd veld van die route) en de
  generatie en revisies die een storage-recreate bumpt. Wogen die als `deployment.write`,
  dan kreeg de pijplijn 403 op precies het herstelgeval waarvoor die haken bestaan.
  De `size` van een volume valt er NIET buiten: die staat in hetzelfde blok als de
  generatie, maar is een instelling van de aanroeper met een eigen route, dus een wijziging
  daarvan weegt `deployment.write`.
- **De weging leest de NA-staat, de rollen de opgeslagen staat.** Een deployment die nog
  niet bestaat heeft geen markering in de store, en alleen op de staat die de wijziging
  oplevert is te lezen wat er geschreven wordt. De rollen komen uit het opgeslagen
  project, dus een wijziging kan zich niet de rechten geven waartegen hij gewogen wordt.

Een gebied dat geen regel hierboven dekt wordt niet gewogen door de pijplijn; daar geldt
nog de poort van de route die de wijziging aanbood.

## Step-up

`save_requires_step_up` (`opi/services/step_up.py`) beslist of een opslag een verse tweede
factor vraagt, op elke ingang: een deployment of een component op productie verwijderen,
een productiemarkering zetten of verlagen, de ledenlijst wijzigen, en sinds RC-530 ook de
values (`user-env-vars`, `aliases`) van een component dat op productie staat. Dat laatste
zat alleen op de route van het env-vars-venster.

Op een API-ingang wordt die weigering hetzelfde 403-problemdetail dat een route-poort geeft
(`urn:zad:step-up-required`, met `action`, `reason` en `remedy`): `edit_project_file` vangt
de `StepUpRequiredError` en laat hem door `verify_api_step_up` renderen. Daarvoor draagt
`save_requires_step_up` een `StepUpDemand` met de handeling en het doelwit, zodat het
portaal zijn dialoogtekst houdt en de API de handeling kan noemen.

## De uitrolscope

`deployments_touched(before, after)` in `opi/services/project_utils.py` is de enige regel.
Hij leunt bewust naar breed, want een scope die te smal is laat het cluster achter het
projectbestand terwijl een te brede alleen tijd kost:

- een verschil buiten `deployments` en `components` is projectbreed (`None`);
- een VERWIJDERDE deployment is projectbreed, want een gescopete ronde haalt zijn
  manifesten er niet uit;
- anders: de deployments met een gewijzigd eigen blok, plus de deployments die een
  gewijzigd component gebruiken.

Een lege lijst betekent "geen enkele deployment hoeft iets". De taak komt er dan nog steeds,
met die lege lijst als scope, en meldt een ronde die hij niet hoefde te maken: zo heeft elk
antwoord dezelfde vorm en polt de aanroeper altijd een taak. Wie met deze lijst een ronde
versmalt, legt dezelfde lijst vast als de taakscope
(`opi.services.tasks.task_supersede.scope_of`); een lege scope dekt niets en verdringt dus
geen wachtende ronde.

De uitrol zelf is de taak `rollout_project`, via `queue_rollout`
(`opi/http/task_helpers.py`): hij wist de OOM-tunestaat van de deployments die hij
verwerkt, verwerkt ze, en bewaakt ze daarna.

## Het schrijfmoment

Voor een ingang die door de engine loopt gebeuren de merge, de weging en de opslag IN het
verzoek; alleen de uitrol gaat de rij in. Daarmee is een validatie- of autorisatiefout een
synchroon antwoord (409, 422, 403) in plaats van een taak die een moment later mislukt, en
vangt de CAS van de store een gelijktijdige write.

Wat dat voor de schemaroutes betekende: `POST .../schemas` gaf een 202 die niet zei of het
schema er kwam ("acceptatie is geen aanmaak"), en nu is 409 een conflict, 404 een project
zonder database, 422 een naam die niet past, en betekent 202 dat het schema er IS, met de
taak-id van de uitrol. Een wijziging die niets verandert (een al gemarkeerd schema nog eens
markeren) geeft ook 202, met `changed: false`: de taak meldt dan een overgeslagen ronde.

Elke omgebouwde groep volgt diezelfde vorm. Het antwoord noemt wat er geschreven is en de
taak-id van de UITROL:

| groep | antwoord | wat 4xx werd |
|---|---|---|
| service-config (PUT/PATCH/DELETE) | `ServiceConfigWrittenResponse`: `changed`, `removed`, de patch-tellers, `generated`, `approvals`, `warnings` | 422 bij een onbekend doel, geen patchbare lijst, of een dienst die eerst een projectbesluit vraagt |
| values | `ServiceValuesWrittenResponse`: `changed` per laag en component | 422 bij een naam die er niet is (delete, patch), 403 bij values op productie zonder verse factor |
| componenten | `ComponentWrittenResponse`: het component of de referentie, `deployments_updated`, `uncoupled_from`, `warnings` | 409 bij een naam die al bestaat of een component dat nog in gebruik is (met `used_by`), 404 bij een onbekend component of deployment, 422 voor de rest |
| een dienst selecteren | `ServiceSelectedResponse`: `services_added`, `services_skipped`, `components_updated` | 422 bij een onbekende dienst of component |
| bijlagen | onveranderd (deze acties schreven al in het verzoek) | onveranderd |
| de portaaldeletes van een component en een bijlage | het voortgangspaneel van de uitrol, zoals eerst | 409 bij een component of bijlage die nog in gebruik is of bij een gelijktijdige write, 404 als hij er ondertussen niet meer is, 422 bij een afgekeurd bestand; eerst waren dit mislukte taken in hetzelfde paneel |

Het is altijd een 202 met een taak-id, ook als de wijziging de cluster niets te doen laat of
de aanroeper `rollout=false` gaf: een route die voor RC-530 een 202 met een taak-id gaf,
geeft dat nog. De taak meldt dan een overgeslagen ronde, en bij `rollout=false` telt hij mee
in `pending_rollout` tot een refresh het bestand leest.

## Fouten

De use cases raisen typed exceptions uit `opi/manager/project/errors.py`. Elke exception
draagt het `error_type` dat de API en de taakuitslag altijd al gebruikten, zodat een ingang
geen eigen tabel nodig heeft:

| exception | wat de ingang ermee doet |
|---|---|
| `StepUpRequiredError` | de wizard geeft 403, de modal de step-up-dialoog |
| `ProjectChangeError` | de API leest `error_type` en kiest zijn statuscode |
| `ProjectSchemaError`, `ProjectIntegrityError`, `ConflictError` (uit de store) | her-render met de melding |
| `MemberListRefusedError` | het portaal 403, de API 422 met `errors` |
| `ImmutableFlowError` | 400: de flow verklaart een veld dat geen ingang mag schrijven |

## De volgorde van de grendels

`update_project` zet ze in deze volgorde, en die volgorde is zelf een regel:

1. **PLATFORM_FIELDS** en **HIDDEN_MEMBERS** zetten terug wat geen ingang mag schrijven.
   Vóór de weging, want ze draaien een wijziging van de aanroeper terug en wat teruggedraaid
   is vraagt niets meer.
2. **de weging** en **de step-up**, op het verschil dat er dan staat: wat de INGANG deed.
3. **APPROVAL_REQUESTS** als laatste. Een aanvraag is bijhouding van het platform en vraagt
   niets van de aanroeper. Stond hij ervoor, dan las het verschil een subdomein op aanvraag
   als "er is een dienst geselecteerd" (`service.add`), en kreeg een pijplijntoken 403 op het
   webadres van zijn eigen deployment. Vastgelegd in
   `tests/test_upsert_body_doelwitten.py`.

## Een project dat wordt verwijderd

`edit_project_file` weigert met 409 zolang er een `delete_project`-taak van het project
open staat (`pending`, `claimed` of `running`). Het projectbestand bestaat in dat venster
nog, want de verwijdering commit het als laatste stap weg, dus zonder deze grendel werd de
wijziging gewoon aangenomen en weggeschreven met een 202, maar verdampte bij die laatste
stap, en eindigde de uitroltaak erna rood op `Project file not found`. Die taak wachtte
namelijk toch al: een verwijdertaak heeft geen `deployment_name`, dus zijn scope is
projectbreed en elke taak van het project overlapt ermee.

De vraag gaat naar `AsyncTaskService.has_open_task`, via de taakservice uit de
applicatiestaat, net als elke andere taakvraag in een route. Dit is dezelfde bron als de
deployment-grendel in `verwijderde-deployment-geen-zombie.md`: daar slaat
`process_project` de deployments over, hier wordt de wijziging niet aangenomen.

## De gates

Twee ratchets houden vast wat er bereikt is, en kunnen alleen krimpen:

- `tests/test_projectbestand_schrijvers.py` meet per module de aanroepen van
  `save_and_commit_project`, `mutate_and_commit_project` en de drie schrijvers van de
  store, tegen `tests/golden/project_writers.json`. Elke regel noemt waarom die module
  geen gebruikerswijziging schrijft: de tuner, de observatie, de slaapstand, een restore,
  de keycloak-manager, de teardown, de sanitize-pass en de processing-save zijn
  systeemschrijvers; de `*_mutations`-modules staan er nog voor een taak van een oud type
  die al in de rij stond.
- `tests/test_muterende_ingangen.py` meet per muterende route achter een credential of hij
  een ingang van de engine is, tegen `tests/golden/own_writers.json`. Dat zijn de routes
  achter de projectsleutel, het usertoken EN de portaalsessie: de drie portaalwrites die
  buiten de engine schreven (het env-vars-venster, het verwijderen van een component en van
  een bijlage) droegen geen van de API-markeringen, en werden daardoor niet gemeten.

## Wat nog niet dicht is

- **Een taakhandler schrijft nog zelf.** Een taak van een oud type die al in de rij stond
  blijft werken omdat zijn handler en zijn mutation blijven staan; de mutation draait wel
  dezelfde `apply_`-functie als de ingang, dus de wijziging zelf is er één. Zodra zo'n
  taak niet meer kan voorkomen, kan de mutation weg.
- **`create_self_service_project`** staat nog in `opi/api/router.py` en schrijft zijn
  eerste bestand zelf. Hij is niet gerouteerd, en was dat al niet voordat RC-530 begon:
  alleen een toets roept hem aan. Het weghalen hoort bij een opschoonronde.
- **De weging van een leden- of tokenwijziging komt niet uit het verschil.**
  `MEMBER_MANAGE` en `TOKEN_MANAGE` verlenen beide alleen aan een admin, terwijl een lid
  zijn eigen persoonlijke token uitgeeft en intrekt zonder dat te zijn. De route houdt dus
  zijn eigen `@action` en zijn altijd-step-up, en de drie regels die het verschil niet kan
  uitdrukken staan in `api_token_service`. Rechten op paden zouden dit oplossen.
- **Een gelijktijdige wijziging in een hele lijst gaat in de bewerkwizard nog verloren**:
  de bewerkflow verklaart `deployments`, `components`, `services` en `users` als hele
  lijsten, en de sessie draagt de lijst zoals hij was toen de wizard openging. Dichtmaken
  vraagt dat de opslag vergelijkt met de versie waaruit de SESSIE gezaaid is in plaats van
  met een verse read. Vastgelegd in `tests/test_wizard_edit_write_paths.py`.
