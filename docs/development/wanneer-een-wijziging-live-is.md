# Wanneer een wijziging live is

Van "OPI schrijft naar git" tot "de pods draaien de nieuwe versie" zitten tientallen
beslispunten, en ze beantwoorden dezelfde vier vragen elk net anders: is deze uitrol klaar,
mislukt, nog bezig, of overgenomen. Dit document beantwoordt die vragen een keer, als het
contract waaraan een wijziging in dat pad getoetst wordt.

Het contract (R1 tot en met R6) is het doel. De code van vandaag haalt het niet overal; waar
hij afwijkt staat hieronder onder "Waar de code vandaag afwijkt", met per afwijking de test
die het huidige gedrag vastpint. Zolang zo'n kop er staat, is de afwijking bekend en bewust
vastgelegd, geen bug om terloops te repareren.

Fase 1 legt dit vast en verandert geen gedrag. De fasen daarna lossen de afwijkingen op; elke
fase haalt zijn kop hier weg en zet zijn test om naar het doelgedrag.

Wat hier NIET in staat: de verwijderpaden en hun wachten
(`wait_for_application_deletion`, `wait_for_resource_absence`, de orphan sweep). Die hebben
een eigen contract en zijn volgens `features/task-supersede.md` bewust anders.

## 1. Begrippen

Elk begrip met het veld waar het staat, en de lezer die het hoort te lezen. De lezers staan
in `opi/services/argocd_operation.py`; lees een veld nooit zelf uit de payload.

| Begrip | Waar het staat | Lezer |
|---|---|---|
| vergeleken revisie | `status.sync.revision`, of `status.sync.revisions` bij een multi-source Application | `compared_revisions` |
| uitgerolde revisie | `status.operationState.syncResult.revision` | `read_sync_operation().revision` |
| versheid | `status.reconciledAt` tegenover het tijdstip dat onze eigen refresh teruggaf | `ArgoManager.status_reflects_refresh` |
| lopende operation | `.operation` (aanwezigheid) en `status.operationState.phase` | `read_sync_operation().ongoing`, `.attached`, `.blocks_next_sync` |
| vastgelopen operation | de lopende operation, plus `startedAt` tegen de drempel | `is_stuck`, `operation_age_seconds` |
| terminale conditie | `status.conditions[].type` in ComparisonError, InvalidSpecError, SyncError, UnknownError | `terminal_condition_message` (in `opi/manager/argo_manager.py`) |
| resource `Synced` per Deployment | `status.resources[]` met kind Deployment en die naam | `deployment_resource_synced` |
| `observedGeneration` | `status.observedGeneration` van de Deployment in het cluster | `_deployment_generation_applied` in `opi/services/oom_watcher.py` |
| de huidige ReplicaSet | het `pod-template-hash`-label van de ReplicaSet die bij de huidige spec hoort | `_current_replica_set` in `opi/services/oom_watcher.py` |

Een multi-source Application, en `user-applications` is dat in alle drie de overlays, laat
`status.sync.revision` leeg en vult `revisions`. Een lezer die alleen `revision` leest, leest
daar niets. Hetzelfde geldt voor de UITGEROLDE revisie: op de sandbox gemeten vult
`status.operationState.syncResult` daar `revisions` en laat hij `revision` leeg, en
`read_sync_operation` kent alleen `revision`. De uitgerolde revisie van de umbrella is voor
OPI dus niet leesbaar; zie D3.

## 2. Het contract

### R1 Klaar

Een deployment staat live als, op een verse status (R2), de UITGEROLDE revisie onze commit is
of een nakomeling daarvan (R3), er geen operation loopt, en de Application `Healthy` is.

ArgoCD's health voor een Deployment eist zelf al `observedGeneration >= generation` en dat de
bijgewerkte replicas beschikbaar zijn (gitops-engine, `health_deployment.go`). OPI leest de
pods daarom niet om "klaar" te bepalen, alleen om de reden van een probleem te noemen. Dat
haalt kubectl uit het oordeel: een blinde kubectl kan geen uitrol groen of rood maken.

### R2 Vers

Een status is alleen bewijs, voor klaar EN voor mislukt, als hij is gereconcilieerd na onze
eigen geslaagde refresh. Geen refresh-tijdstip betekent nooit vers: dan opnieuw verversen, en
niet oordelen op wat er ligt.

De reconcile VAN onze refresh telt mee: argocd-server beantwoordt een `?refresh=` GET pas
zodra de controller de refresh-annotatie heeft weggehaald, en dat doet hij in dezelfde patch
die `reconciledAt` schrijft.

### R3 Een revisieregel

Onze commit, of een nakomeling daarvan. Een nakomeling telt mee omdat de deployments-repo
door elk project gedeeld wordt: een commit van een andere taak na de onze is normaal. Dezelfde
regel voor de umbrella (`user-applications`), het projectniveau en de deployment-applicaties.

### R4 Tijdelijk, definitief, applicatie

Vier uitkomsten, en elke fout valt in precies een ervan.

| Uitkomst | Wat erin valt | Wat OPI doet |
|---|---|---|
| **tijdelijk** | een transportfout van ArgoCD of kubectl, een git-storing, een status die nog niet vers is, een Application die nog niet zichtbaar is | opnieuw proberen met backoff, binnen het budget |
| **definitief mislukt** | een terminale conditie of een render-fout op een verse status, een sync die op onze revisie faalt na een herstelsync, een image-pull met een auth-fout | de taak faalt, de wijziging blijft openstaan |
| **applicatieprobleem** | CrashLoop, image niet gevonden, niet gereed binnen de wacht, een replica die niet past, OOM na het tune-budget | uitgerold, niet gezond: de taak slaagt met de reden erbij |
| **verwijderd** | de Application verdween tijdens de wacht | geen uitkomst om op te melden, de deployment is weg |

Is het budget op terwijl het nog tijdelijk was, dan is de uitkomst mislukt met
`error_category: InternalError`, en blijft de wijziging openstaan.

### R5 Wat de gebruiker ziet

Een afgeleide toestand per deployment, DEZELFDE in de API, de projectpagina, het paneel en
het dashboard: `opgeslagen`, `wordt uitgerold`, `uitgerold`, `uitgerold, niet gezond`, of
`mislukt` met de reden, plus de feiten van diensten zoals slapen en uit. Een openstaande
wijziging blijft zichtbaar tot hij live is volgens R1.

### R6 Een ingang

Elke uitrol is een taak in de rij, met zijn scope in `affects_deployments`. De regels voor
wijken en wegstrepen (`opi/services/tasks/task_supersede.py`) gelden daarmee voor alle. Buiten
een taakhandler roept niemand `process_project_from_git` aan.

## 3. Tijdsgrenzen

| Grens | Waarde | Plek | Nodig voor het contract |
|---|---|---|---|
| poll | 2 s | `POLL_INTERVAL_SECONDS` | ja |
| wacht per deployment-app | 300 s | `APPLICATION_SYNC_TIMEOUT_SECONDS` | ja, het budget van R4 |
| wacht projectniveau | 240 s | `PROJECT_LEVEL_SYNC_TIMEOUT_SECONDS` | ja |
| budget login en refresh projectniveau | 600 s | `ARGOCD_RECOVERY_BUDGET_SECONDS` | kandidaat: R4 wil een budget, niet twee |
| Application verschijnt | 360 s | `APPLICATION_CREATION_TIMEOUT_SECONDS` | ja |
| eigen refresh bij `Progressing` | elke 60 s | `REFRESH_EVERY_SECONDS` | ja |
| refresh-call | tot 120 s | `opi/connectors/argo.py` | ja |
| status-call | 10 s, connect-retry 30 s | `opi/connectors/argo.py` | ja |
| umbrella-bewaker | 6 rondes, ondergrens 1 s | `UMBRELLA_REFRESH_MAX_ATTEMPTS`, `UMBRELLA_REFRESH_MIN_INTERVAL_SECONDS` | ja |
| health-check | grace 30 s, stoppen na 120 s, stall-melding na 45 s | `opi/services/oom_watcher.py` | ja, voor de reden |
| vastgelopen operation | 300 s (controller 600 s) | `STUCK_OPERATION_THRESHOLD_SECONDS` | ja |
| platform-retry | 5 pogingen, 30/60/120/120 s, venster 900 s | `opi/runtime/tasks/platform_rounds.py` | ja |
| taak | 1800 s | `TASK_WORKER_MAX_DURATION` | ja |
| tweede wacht `create_project` | 15 x 2 s | `opi/runtime/tasks/simple_background.py` | **kandidaat om weg te halen**: zie D10 |
| herstelsync | elke 60 s, backoff 60 tot 1800 s, 5 per ronde | `opi/services/argocd_resync.py` | ja |
| wake | poll 5 s, opgeven na 10 min, re-render niet vaker dan 120 s | `opi/services/catalog/sleep_mode/flow.py` | ja |

## 4. Wie start een uitrol

| Plek | Wat | Via de rij |
|---|---|---|
| `queue_rollout` in `opi/http/task_helpers.py` | `rollout_project`, de gewone weg vanuit een v2-endpoint | ja |
| de oudere taaksoorten uit `PROCESSING_TASK_TYPES` | elk met een eigen aanroep van `process_project_from_git`, in `task_handlers_components.py`, `task_handlers_operations.py`, `task_handlers_project.py`, `catalog/attachments/task.py` en `runtime/backup/backup_tasks.py` | ja, maar zonder de platform-retry |
| `queue_automated_refresh` in `opi/services/tasks/async_task_service.py` | de OOM-watcher, en een wake die niet aankwam | ja |
| `trigger_reprocessing` in `opi/services/resource_tuning_service.py` | de wekker-wake, `finish_wake`, de slaap-sweeper, de nachtelijke tuner, `opi/api/resource_router.py` en `catalog/deployment_shutdown/flow.py` | **nee**, zie D7 |
| `opi/api/router.py` | v1 self-service aanmaken, inline | **nee**, zie D7 |

Wijken werkt alleen voor taken in de rij. Wat buiten de rij uitrolt wijkt nooit, en laat ook
niemand wijken.

## 5. Waar de code vandaag afwijkt

### D1. Klaar kijkt niet naar versheid of revisie

`wait_for_application_synced` en `wait_for_infrastructure_ready` beeindigen de wacht op
`Synced` plus `Healthy` voordat `status_reflects_refresh` of `ExpectedRevision.is_applied`
getoetst is. Een `Healthy` van de vorige uitrol kan een uitrol groen maken die ArgoCD nog niet
toepaste. Dezelfde onderbouwing aan de FOUTKANT is er wel: `_judgeable` in
`create_health_check_callback` en `_deployment_generation_applied` eisen daar dat de nieuwe
spec is toegepast.

Vastgepind door `test_wait_verdicts.py`. Lost op in fase 2.

### D2. Een mislukte refresh maakt elke status vers

`ArgoConnector.refresh_application` geeft `None` bij elke fout, en `status_reflects_refresh`
noemt zonder drempel alles vers. Daarmee worden de terminale conditie, de gefaalde operation
en `_render_already_proven` beoordeeld op een status van voor onze push.

Vastgepind door `test_wait_verdicts.py`. Lost op in fase 2.

### D3. Drie revisieregels, en geen kijkt naar wat werkelijk uitgerold is

`_keep_umbrella_refreshed` eist gelijkheid, `ExpectedRevision.is_applied` accepteert een
nakomeling van de VERGELEKEN revisie, en `_project_level_already_applied` toetst of de map
ongewijzigd is sinds `sync.revision`. De uitgerolde revisie, wat de API als
`rolled_out_revision` toont, beslist nergens.

Daarbovenop is de uitgerolde revisie van de umbrella niet eens leesbaar: `read_sync_operation`
leest `syncResult.revision`, en een multi-source sync-resultaat vult `revisions`.

Vastgepind door `test_revision_rules.py` en `test_payload_builder.py`. Lost op in fase 2.

### D4. "Verwerkt" is gepusht, niet live

`ProjectManager._record_reconciliation` draait nadat de manifests en de ArgoCD-resources
gepusht zijn, dus VOOR de ArgoCD-wacht. En `_unrolled_rollout` telt alleen een
`rollout_project` die `failed` of `cancelled` eindigde: een `refresh_deployment` of een
`upsert_deployment` die na zijn eigen push faalt, laat `pending_rollout` op nul.

Vastgepind door `test_pending_rollout_meaning.py`. Lost op in fase 4.

### D5. Opnieuw proberen hangt af van de taaksoort en van de connector

`rounds_until_the_platform_answers` draait alleen om `handle_rollout_project` en de twee
deletes. En `PLATFORM_FAILURES` kent `ArgoTransportError` niet, dus een ArgoCD die de hele
wacht weg was eindigt als een sync-fout in plaats van als een platformstoring. Het
projectniveau heeft daarbovenop een eigen budget van 600 s voor login en refresh, dat de
deployment-applicaties niet hebben.

Vastgepind door `test_retry_classification.py` en `test_wait_verdicts.py`. Lost op in fase 3.

### D6. Vier afleidingen van de status, die het oneens zijn

`_deployment_dashboard_status` noemt een terminale conditie, een gefaalde of vastgelopen
operation, en een `Progressing` van 300 s of langer `Degraded`; `_collapse_argo_status` in de
API doet dat geen van alle. `_fetch_argocd_deployment_status` (de projectpagina) en
`argocd_overview._summarize` (het paneel) vallen voor `last_sync` terug op `reconciledAt`, de
API niet. En `sync_revision` in de API leest alleen `sync.revision`, dus hij is leeg voor een
multi-source Application.

Vastgepind door `test_status_readers.py`. Lost op in fase 4.

### D7. Uitrollen buiten de rij

`trigger_reprocessing` en de v1 self-service roepen `process_project_from_git` zelf aan: geen
claim-grendel, geen wijken, geen `pending_rollout`, geen retry. Een wake uit de wekker rolt
twee keer uit, beide keren buiten de rij.

Vastgepind door `test_retry_classification.py` en `test_sleep_mode_readiness.py`. Lost op in
fase 5.

### D8. Wat "mislukt" is voor de applicatie hangt af van het soort fout, en blind is gezond

Een image dat niet bestaat, een CrashLoop of niet gereed binnen de wacht is een geslaagde
uitrol met een waarschuwing; een auth-fout op hetzelfde image is een mislukte
(`_report_image_pull_failures`). En `check_pod_health` geeft met een niet-verbonden kubectl een
leeg resultaat terug, wat de aanroeper leest als "geen probleem".

Vastgepind door `test_round_outcomes.py` en `test_retry_classification.py`. Het blinde deel
lost op in fase 3; of een image dat niet te pullen is als mislukt moet tellen is een open punt
(punt 2 hieronder).

### D9. "Uitgerold" zonder bewijs

Met `wait_for_healthy=False` meldt `_refresh_and_wait` "uitgerold" na de refresh en de render,
zonder dat iets bewijst dat ArgoCD synct. `app_is_ready` telt een ready pod van welke generatie
dan ook. En `update_image_and_regenerate` doet na de push twee refreshes en wacht niet.

Vastgepind door `test_round_outcomes.py` en `test_sleep_mode_readiness.py`. Lost op in fase 2
en 5.

### D10. Dubbele wacht

Na een geslaagde ronde van `create_project` wacht `_monitor_argocd_and_deployment` nog eens tot
30 s op `Synced` plus `Healthy` of `Progressing`, over `list_applications()` van alle
Applications. Die wacht eindigt nooit rood en bewijst niets wat de eerste wacht niet al bewees.

Vastgepind door `test_create_project_waits.py`. Lost op in fase 6.

## 6. Hoe je dit toetst

De karakteriseringstests staan in `operations-manager/python/tests/rollout_contract/`. Elke
test roept de echte functie aan, met een nep-connector of nep-kubectl aan de rand, en bouwt
zijn payload met `argo_application(...)` uit de `conftest.py` van die map.

Een test die een afwijking hierboven vastpint draagt
`@pytest.mark.contract_deviation("D<n>")`. `test_contract_document.py` leest de koppen
`### D<n>.` uit dit document en de markers uit de tests, en faalt in beide richtingen: een
afwijking zonder test, en een marker zonder kop. Zo kan dit document niet verouderen zonder dat
een test rood wordt.

`test_rollout_state_readers_ratchet.py` is een ratchet: een gate met een baseline die alleen
kan krimpen (hoofdstuk 11 van `coding-rules.md`). Hij telt per bestand onder `opi/` wie zelf de
stand van ArgoCD leest en wie zelf een uitrol start, en faalt op een nieuw bestand, op een
hoger aantal, en op een lager aantal dat niet in dezelfde wijziging uit de baseline is gehaald.
Elke fase laat die baseline krimpen.

De doorlooptijd meet `task bench-rollout`, zie `features/rollout-metingen.md`.

## 7. Open punten

Deze beslissingen horen bij fase 2 en later; tot dan legt fase 1 alleen het gedrag van vandaag
vast.

1. **R1: ArgoCD's health of een eigen controle.** R1 hierboven neemt ArgoCD's `Healthy` op een
   verse status met onze uitgerolde revisie als genoeg, en kubectl alleen voor de reden. Het
   alternatief is dat OPI `observedGeneration` en de pods van de nieuwe ReplicaSet zelf leest.
2. **Applicatieproblemen.** Blijft een image dat niet te pullen is een geslaagde uitrol met een
   waarschuwing (taak groen, toestand "uitgerold, niet gezond"), of telt dat als mislukt?
3. **Betekenis van `pending_rollout`.** Van "gepusht" naar "live" (fase 4) verandert wat de
   zad-cli en de banner lezen: een wijziging met een applicatieprobleem blijft dan openstaan.
4. **Retry-budget.** Fase 3 zet de platform-retry om elke uitrollende taak en rekent een
   ArgoCD-storing mee. Blijft het venster 15 minuten, tegen een taakgrens van 30 minuten?
5. **Wake als taak.** Fase 5 laat de wekker een taak zetten in plaats van inline uit te rollen.
   Dat voegt de claim-latentie van de rij toe aan de laadpagina van een wake.
