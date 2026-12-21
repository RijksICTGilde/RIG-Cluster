# ArgoCD Refresh Performance Issue

## Problem

After the operations manager creates a new project, it triggers a synchronous refresh of the `user-applications` ArgoCD application. This refresh can take **2+ minutes** due to ArgoCD's cluster cache invalidation, blocking the entire project creation flow at ~85% progress.

## Root Cause Analysis (2026-02-27)

### What happens during project creation

1. Operations manager commits ArgoCD resources (Application, AppProject, Repository secret) to git
2. Calls `GET /api/v1/applications/user-applications?refresh=normal` - **this is synchronous and blocks until done**
3. Tries to refresh the individual project application

### Why the refresh is slow

The ArgoCD application controller periodically invalidates its cluster cache (~every 1-1.5 hours). When a refresh request arrives during or just after a cache invalidation, the controller must first complete a full cluster resync before processing the refresh.

**Observed timeline (testw-03o creation):**

| Time | Event |
|------|-------|
| 12:40:11 | Cluster cache invalidated ("Notifying settings subscribers") |
| 12:40:11 | Full cluster resync starts - lists every resource type in every namespace |
| 12:40:25 | Operations manager sends refresh request - **blocked waiting for resync** |
| 12:40:33 | Kubernetes API client-side throttling kicks in (~1s delays per request) |
| 12:42:11 | Cluster resync completes after ~2 minutes |
| 12:42:12 | Refresh finally processed - git fetch 1s, manifest generation 2.6s |

The actual work (git fetch + CMP manifest generation) takes **~4 seconds**. The **~107 seconds** of delay is entirely the cluster resync + API throttling.

### Why the API gets throttled

The controller lists every resource type (including OpenShift CRDs, Kyverno, Elastic, OCS, external-secrets, etc.) across every managed namespace. The Kubernetes API applies client-side rate limiting, adding ~1 second delays per throttled request. With many CRD types and namespaces, these delays compound.

### Current ArgoCD controller settings

```
--status-processors 20
--operation-processors 10
--kubectl-parallelism-limit 10
--repo-server-timeout-seconds 180
```

These are reasonable values. The parallelism doesn't help because the bottleneck is the cluster cache resync which must complete before any reconciliation can proceed.

### Current resource exclusions (argocd-cm)

Only minimal exclusions are configured:
- Endpoints, EndpointSlice
- APIService
- Lease
- SelfSubjectReview, TokenReview

## Impact

- Project creation shows 85% progress for 2+ minutes with no feedback
- The `user-applications` refresh has no HTTP timeout, so the operations manager blocks indefinitely
- If the refresh coincides with a cache invalidation, the delay is unavoidable

## Potential Improvements to Investigate

### Short term (operations manager)

- **Add HTTP timeout** to `_make_authenticated_request` - don't let the refresh block indefinitely
- **Don't block on `user-applications` refresh** - fire the refresh, then poll for the child application to appear instead of waiting for the synchronous response
- **Poll for child app with `wait_for_application_created`** - the infrastructure flow already does this with a 120s timeout; regular apps should too

### Medium term (ArgoCD configuration)

- **Expand `resource.exclusions`** - exclude OpenShift-specific CRDs that projects don't use (machine.openshift.io, ocs.openshift.io, maps.k8s.elastic.co, etc.) to reduce cluster resync time
- **Investigate cache invalidation trigger** - settings notifications happen frequently but only some trigger full invalidation; understand what triggers the actual invalidation

### Long term (architecture)

- **Consider ApplicationSet** - instead of app-of-apps with CMP, use an ApplicationSet with a Git generator to auto-discover project folders; this avoids the heavy `user-applications` manifest generation entirely
- **Webhook-driven sync** - configure GitHub webhooks to notify ArgoCD directly on push, rather than relying on the operations manager to trigger refresh
- **Separate ArgoCD instances** - if the number of projects keeps growing, consider splitting the workload across multiple ArgoCD instances to reduce cache resync scope

## Hoeveel het nog voorkomt (RC-418)

De verloren-refresh-detectie is gebleven en is te meten: `opi_argocd_umbrella_refresh_lost_total`
telt elke ronde waarin `user-applications` nog op een oudere revisie stond dan de onze, en de
fase `argo_umbrella` van [rollout-metingen](./rollout-metingen.md) zegt wat de wacht erop kostte.

De teller stijgt ook als elke refresh hard is: hij telt net zo goed de vlag die opgaat in
een reconcile die zijn revisie al had opgehaald. Gemeten op de sandbox, 11 december 2026:
drie keer in een aanmaakstorm van drie projecten, terwijl alle refreshes hard waren en de
bewaker in elke taak op zijn eigen commit uitkwam. Hij meet dus "nog niet bij", niet "nog
een gewone refresh".

`user-applications` is een multi-source Application; ArgoCD zet de vergeleken revisie in
`status.sync.revisions` (niet in `revision`). De bewaker leest daarom beide velden (RC-500).

Sinds RC-577 is elke ronde van de bewaker een **harde** refresh (`refresh=hard` in plaats van
`refresh=normal`): alleen die lost HEAD opnieuw op, en een gewone refresh las dezelfde
gecachte HEAD waarmee de vorige ronde al niets opleverde. De verdeling hard/gewoon per
aanroep staat in
[argocd-vastgelopen-verwijdering.md](./argocd-vastgelopen-verwijdering.md).

De ondergrens tussen twee refreshes is van 5 naar 1 seconde gegaan. De refresh zelf blijft
hangen tot een reconcile klaar is, dus die grens is er alleen voor het geval de call meteen
terugkomt; vier van die vijf seconden waren wachten zonder dat er iets gebeurde. Een gemeten
verloren refresh kostte circa 18 seconden.

## Ondiepe clones (RC-666)

De repo-server houdt een clone per repo-URL per replica. Elk project krijgt zijn eigen URL
(de projectnaam als userinfo, zie `make_argocd_repository_url_unique`), zodat ArgoCD de
credentials per project uit elkaar houdt. Dat is een bewuste keuze en blijft zo: het geheugen
en de schijf van de repo-server groeien dus mee met het aantal projecten.

Om die groei klein te houden draagt elk repo-secret dat OPI schrijft `depth: "1"`
(`manifests/argo-repository-https.yaml.jinja` en `manifests/argo-repository.yaml.jinja`, ook
het secret van de infrastructuur-app). ArgoCD haalt dan alleen de commit op die hij rendert
(`git fetch origin <sha> --depth 1`) in plaats van de hele geschiedenis. Een gebruiker kan de
waarde niet zetten; er is geen veld in het projectbestand.

De gemeten verhouding op de deployments-repo van productie (15 december 2026): een volle clone
is ongeveer 420 MB (`.git` 332 MB plus werkboom), een ondiepe ongeveer 112 MB. De werkboom
blijft, alleen de geschiedenis valt weg.

Twee dingen om te weten:

- **`strict` signing gaat hier niet mee samen.** `signatureKeys` op een AppProject wordt in
  ArgoCD v3.5.6 een `SourceIntegrity`-policy met mode `head`: alleen de commit die gerenderd
  wordt, wordt gecontroleerd, en die zit in een ondiepe clone. Mode `strict` loopt de
  geschiedenis af en ziet op een ondiepe clone alleen de commits die er staan: hij geeft geen
  fout, hij controleert stil minder. Zie
  [ondertekende-gitops-commits.md](./ondertekende-gitops-commits.md).
- **Een bestaand secret krijgt de sleutel pas bij de volgende reprocess van zijn project**, en
  een bestaande clone pas bij een nieuwe repo-server-pod. Hoeveel secrets hem al hebben, zie je
  in de kloon van `zad-argo-user-applications` met `grep -rl 'depth:' --include='*argo-repository*.sops.yaml'`:
  SOPS laat de sleutelnamen leesbaar staan, dus dat hoeft niet ontsleuteld te worden.
