# Herstelsync na een mislukte sync

ArgoCD probeert een revisie die al eens faalde niet opnieuw: `Skipping auto-sync: failed
previous sync attempt`, zolang de render niet verandert. Een sync die op de
`--sync-timeout=600` van de controller strandde is daarmee definitief half klaar, en de
`retry` uit ons Application-sjabloon (4 pogingen, tot 30s) is dan al op. OPI start daarom
zelf de sync die ArgoCD overslaat.

## Wanneer OPI dat doet

Een Application komt in aanmerking als alle vier waar zijn:

* `status.operationState.phase` is `Failed` of `Error`;
* `status.operationState.syncResult.revision` is gelijk aan `status.sync.revision`, dus de
  revisie die faalde is nog steeds de revisie waartegen vergeleken wordt. Is git inmiddels
  verder, dan beslist de volgende render en zegt de oude mislukking niets;
* er hangt geen `.operation` meer aan de Application, dus de controller heeft er geen in
  handen;
* de Application heeft zelf `syncPolicy.automated`. Staat auto-sync uit, dan had ArgoCD deze
  revisie ook niet gesynchroniseerd, en zou een herstelsync iemand overrulen die auto-sync
  tijdens een incident uitzette.

En een vijfde voorwaarde, die de API niet zelf stelt: een sync met prune mag niet elke
resource van de Application verwijderen zolang `syncPolicy.automated.allowEmpty` uit staat.
`allowEmpty` bereikt alleen `autoSync` in de controller en niet de `POST .../sync` van de API
(nagekeken in argo-cd v3.5.6: de controle staat in `controller/appcontroller.go` en nergens in
`server/application/application.go`), dus OPI spiegelt hem zelf: staat op elke resource in
`status.resources` `requiresPruning`, dan gaat er geen herstelsync. Een Application zonder
vergeleken resources telt daar niet onder, want prune heeft dan niets te verwijderen.

De herstelsync is `POST /api/v1/applications/{name}/sync` zonder revisie in de body, met
`prune: true` als en alleen als de Application zelf `syncPolicy.automated.prune` aan heeft:
precies wat auto-sync zelf had gedaan, en niets meer. ArgoCD weigert een sync naar een
expliciete revisie zolang auto-sync aanstaat (`Cannot sync to <sha>: auto-sync currently set
to <branch>`), en de doelrevisie van de Application is precies de revisie die auto-sync had
gebruikt. Prune verwijdert alleen wat niet meer in git staat, en de Applications
die hiervoor in aanmerking komen rendert OPI zelf. De RBAC hangt aan `role:zad-opi`
(`applications, sync`).

De logica staat in `opi/services/argocd_resync.py`.

## Twee plekken waar het gebeurt

**Tijdens een verwerking.** `wait_for_application_synced` stuurt bij een verse
`Failed`/`Error` op de huidige revisie één herstelsync en wacht daarna gewoon door. Zolang
er een `.operation` aan de Application hangt is de `Failed` in `operationState` geschiedenis:
ArgoCD overschrijft die stand pas als de controller de nieuwe sync oppakt, dus die telt in de
wacht niet als mislukking. Faalt het daarna nog eens, dan eindigt de wacht rood zoals eerst.
Zo blijft een echt kapotte uitrol snel rood, en komt een uitrol die alleen op tijd strandde
vanzelf goed.

**Op de achtergrond.** `opi/runtime/periodic/failed_sync_reconciler.py` leest elke minuut
de Applications van het eigen cluster (`CLUSTER_MANAGER`) en synct wat in aanmerking komt.
Alleen de Applications die OPI zelf rendert: in diezelfde namespace staan ook de
platform-Applications (`production-infrastructure`, `user-applications`,
`ron-infrastructure` en hun tegenhangers per cluster), en hun render komt uit
`RIG-Cluster.git/infrastructure` en uit de argo-applications-repo. De rem die ArgoCD daar op
zette is niet van OPI om op te heffen. De twee kenmerken waaraan hij ze herkent komen uit het
sjabloon: het label `project: <projectnaam>` en het source-plugin `kustomize-sops-v1.0` (de
platform-apps gebruiken `kustomize-sops-platform-v1.0`).
Herstel hangt daarmee niet af van iemand die op refresh drukt, bijvoorbeeld als de
verwerking die de sync startte al lang is afgelopen.

* **Backoff per Application**: de eerste poging gaat direct, daarna 1, 2, 4, ... minuten tot
  een plafond van 30, en vanaf daar elke poging op het plafond. De teller gaat terug naar
  nul als de revisie verandert of de Application niet meer faalt.
* **Hooguit 5 herstelsyncs per ronde**, zodat de eerste ronde op een cluster met veel echt
  kapotte apps ArgoCD niet overspoelt.
* Een ronde die de Applications niet kon lezen (kubectl onbereikbaar, een time-out, een
  andere fout of onleesbare JSON) doet niets en laat de backoff staan. Zou zo'n ronde als
  "niets faalt" gelden, dan begon elke ladder na elke mislukte leesronde weer bij een minuut.
* De backoff-stand staat in het geheugen. Na een herstart van OPI begint de teller opnieuw,
  en dat kost één extra sync van de render die al in git staat. OPI draait met één replica;
  gaat dat naar meer, dan hoort die stand in de database.

## Instelling en metingen

| wat | waar |
|---|---|
| aan/uit | `ARGOCD_RESYNC_AFTER_FAILED_SYNC` in `opi/core/config.py`, standaard aan |
| aantal herstelsyncs | metric `opi_argocd_resync_after_failed_sync_total`, label `result` (`accepted` of `rejected`) |
| per sync | een logregel met de Application, de revisie en de melding van ArgoCD |

Er is geen dry-run-stand: de actie is een sync met prune van de render die al in git staat.

## Wat een gebruiker ziet

Op de deployment staat de mislukte sync al als `SyncOperation` met de melding van ArgoCD
(`opi/services/deployment_diagnostics.py`). Loopt er een herstel, dan staat erbij hoe vaak
OPI de sync opnieuw startte en hoe laat de volgende poging is. Geen nieuw paneel.

## Verwante documenten

* `features/vastgelopen-sync-breekt-af.md` - de drie grendels op een sync die niet afbreekt;
  dit document gaat over de sync die wel afbrak en daarna bleef liggen.
* `features/sleep-mode.md` - de waker, wiens prune in de laatste fase van de sync zit en
  daardoor precies het ding is dat bij een time-out blijft staan.
