# argocd-rig — eigen Argo CD image met namespace-sync en health-fixes

Upstream Argo CD **v3.5.13** (sinds `v3.5.13-rig1`, nu `v3.5.13-rig2`; daarvoor v3.5.6 en v3.5.1) plus patches, in vier groepen:
- **correctheid**: de cluster-cache loopt niet stuk (en verliest geen namespaces) als één
  namespace weggaat of RBAC-restricted is (0001/0002);
- **verse status**: `status.health` in de Application CR wordt direct bijgewerkt bij
  cluster-events, zodat de API dezelfde gezondheid rapporteert als de UI-tree (0003/0004);
- **incremental namespace sync** (0005–0007, sinds `v3.5.1-rig2`): een project
  aanmaken/verwijderen synct alleen de betreffende namespace bij in plaats van de complete
  clustercache te invalideren. Dít was de minutenlange hang van `user-applications` na elke
  projectaanmaak. Staat in deze image **standaard aan**;
  `ARGOCD_ENABLE_INCREMENTAL_NAMESPACE_SYNC=false` op de controller is de nooduitknop.
  Sinds `v3.5.6-rig3` stopt een verwijderd project ook echt zijn watches (0009).
- **CVE's** (0008, sinds `v3.5.6-rig2`): `golang.org/x/net` naar v0.64.0 (sinds `v3.5.13-rig2`, daarvoor v0.62.0) en geen `pebble` in de image.

De vorige iteratie van deze image (`v3.3.12-rig1`, branch `rig/ns-sync`) was gebaseerd op
v3.3.12, gelijk aan de Red Hat build die productie draait
(`registry.redhat.io/openshift-gitops-1/argocd-rhel9@sha256:5058a825...`). De v3.5-basis
loopt dus vóór op de vendor-build in productie; eerst in `sandboxed-local` draaien.

Relevant omdat `argocd-default-cluster-config` 47 namespaces in het `namespaces`-veld heeft:
we draaien in **namespace-mode**, precies het pad dat de cache-bug raakt.

## Inhoud van de patches

| Patch | Herkomst |
|---|---|
| `0001-cherry-pick-PR-27528.patch` | Upstream PR [argoproj/argo-cd#27528](https://github.com/argoproj/argo-cd/pull/27528) — cluster sync blijft leven als een namespace verdwijnt of RBAC-restricted is. Nog steeds niet gemerged upstream (ook niet in release-3.5); paste schoon toe op v3.5.13. |
| `0002-fix-drop-stranded-GVK-on-error-and-cap-sync-warnings.patch` | Twee fixes uit onze review op die PR, met regressietests (groen onder `-race`): (1) GVK wordt uit `apisMeta` verwijderd bij een error in `startMissingWatches`, anders blijft die tot de volgende full resync ongewatcht; (2) cap op sync-warnings (max 50 + "... and N more"), anders groeit `ConnectionState.Message` bij 47 namespaces naar honderden KB's. |
| `0003-fix-refresh-app-health-from-cluster-cache-on-tree-on.patch` | Eigen fix: het tree-only refreshpad van de application-controller (cluster-events op child-resources, zoals pods die Ready worden) herberekent nu ook `status.health`, via dezelfde `setApplicationHealth` als het volledige vergelijkingspad. Daarvoor bleef de health in de CR — wat de API serveert — achterlopen op de resource tree die de UI toont, tot de volgende volledige comparison. Met regressietest (`TestTreeOnlyRefreshUpdatesHealth`). Kandidaat om te upstreamen (issue nodig). |
| `0004-test-adapt-carried-cache-tests-to-release-3.5-base.patch` | Aanpassing van de meegenomen tests aan de v3.5-basis (kubetest-importpad, `strings`-import in `cluster_test.go`). |
| `0005-cherry-pick-PR-25229-incremental-namespace-sync.patch` | Upstream PR [argoproj/argo-cd#25229](https://github.com/argoproj/argo-cd/pull/25229) (incremental namespace sync; nog open en upstream conflicterend), gesquasht en zelf verzoend met onze 27528-carry — het wachten op de auteur ("rebaset op 27528") duurde sinds juli en de minutenhang bij elke projectaanmaak was het bestaansrecht van deze image. Verzoening: één per-namespace-SSAR-helper (`checkNamespacePermission`, mét API-group) en het incrementele pad volgt exact dezelfde skip/warn-semantiek als de volledige sync (`handleNamespacedListError`). Bevat ook twee eigen fixes: een lock op de `namespaceCancels`-write en initialisatie van `watchCtx`/`namespaceCancels` in `startMissingWatches` (upstream zou panieken bij een incrementele add voor een ná de full sync verschenen CRD). |
| `0006-chore-enable-incremental-namespace-sync-by-default.patch` | Zet de feature default aan; `ARGOCD_ENABLE_INCREMENTAL_NAMESPACE_SYNC=false` blijft werken als nooduitknop. |
| `0007-test-pass-incremental-namespace-sync-flag-at-release.patch` | Vijf `NewApplicationController`-callsites die alleen op release-3.5 bestaan krijgen het nieuwe ctor-argument. |
| `0008-chore-bump-golang.org-x-net-to-v0.64.0-and-drop-pebb.patch` | `golang.org/x/net` van v0.59.0 naar v0.64.0 voor de CVE's die Trivy meldt (v0.64.0 sinds `v3.5.13-rig2`, voor CVE-2026-97044 / GO-2026-7051; de stdlib-kant daarvan is al gefixt in de Go 1.26.12 waarmee we bouwen); `go mod tidy` schuift de rest van de `x/`-familie mee. Daarnaast weg: `/usr/bin/pebble`, dat buiten dpkg om in de Ubuntu-basis staat, door niets wordt gebruikt en eigen Go-CVE's heeft. Vervalt zodra upstream een release met x/net v0.64.0 heeft (v3.5.13 zit nog op v0.59.0; bij de rebase op v3.5.13 conflicteerde alleen `go.mod`, omdat upstream zelf otel en `x/crypto` had opgehoogd). |
| `0009-fix-stop-the-watches-of-a-removed-namespace-after-a-.patch` | Eigen fix op de 25229-carry, gemeten in productie op 17 november 2026: `RemoveNamespace` stopte alleen watches die via de incrementele add waren gestart, want alleen dat pad registreerde een per-namespace cancel. Na een volledige sync (dus na elke resync) bleven de watches van een verwijderd project draaien, kregen 403 zodra de namespace weg was, en probeerden dat elke seconde opnieuw per API-type. Dat verzadigde de client-side limiter (QPS 50), waardoor de incrementele add van een nieuw project meer dan 19 minuten duurde en OPI opgaf. Nu registreren `sync()` en `startMissingWatches` ook een cancel per namespace, stopt een watch zelf als zijn namespace niet meer beheerd wordt, en logt `RemoveNamespace` "Stop syncing namespace". Het gat zit ook in upstream PR 25229. |

De patches zijn de bron van waarheid: `task src:verify` bewijst dat de build-worktree exact
`v3.5.13` + deze patches is.

## Gebruik

De image wordt gebouwd uit een **git worktree** van de argo-cd checkout, standaard
`../../../argo-cd-rig-3.5.13` naast deze repo, op branch `rig/ns-sync-3.5.13`. Bestaat die branch niet
(bijv. op een andere machine), dan bouwt `task src:prepare` hem op uit tag `v3.5.13` + `patches/`.

```bash
cd images/argocd-rig

task src:prepare     # build-worktree klaarzetten
task src:verify      # bewijzen dat worktree == v3.3.12 + patches/
task build           # image bouwen voor de host-arch → argocd-rig:v3.3.12-rig1
task test            # smoke test, incl. willekeurige-UID check
task load-kind       # image in kind cluster rig-sandbox laden
task cr-snippet      # YAML voor de ArgoCD CR
```

Naar de registry (amd64 voor ODCN en arm64 voor de CMP-sidecar op kind, vraagt om bevestiging):

```bash
task publish         # linux/amd64,linux/arm64 → ghcr.io/minbzk/base-images/argocd-rig:v3.5.13-rig2
```

Branch naar de fork pushen:

```bash
task push-branch REMOTE=rig
```

Handige overrides: `ARGOCD_REPO`, `ARGOCD_SRC`, `BRANCH`, `BASE_TAG`, `IMAGE_TAG`,
`PLATFORM`, `PUBLISH_PLATFORM`, `KIND_CLUSTER_NAME`, `REGISTRY_IMAGE`.

## Uitrollen

`task cr-snippet` toont de exacte CR-wijziging. Kort:

- **sandboxed-local** (kind): `spec.image: argocd-rig`, `spec.version: v3.3.12-rig1` — image staat
  na `task load-kind` lokaal op de node, tag is niet `latest` dus de pull policy is `IfNotPresent`.
- **odcn-production**: `spec.image: ghcr.io/minbzk/base-images/argocd-rig`, `spec.version: v3.3.12-rig1`.

Alle componenten volgen `spec.image`, inclusief de repo-server: die terugpinnen op een
vendor-build laat de handtekening-eis op de AppProjects stil niet afdwingen, want de
repo-server oordeelt dan met een andere ArgoCD-versie dan de controller (RC-352,
`operations-manager/python/tests/test_argocd_repo_server_volgt_de_controller.py` houdt dat
weg). De cmp-sidecar heeft een eigen image en blijft ongemoeid.

> [!WARNING]
> De `sops-plugin` component doet `op: replace` op `/spec/repo`. Alles wat je onder `spec.repo`
> in `argocd-deployment.yaml` zet, wordt daardoor **stil weggegooid**. Wat je onder `spec.repo`
> nodig hebt, hoort als patch in de `kustomization.yaml` van de overlay, ná de component, zoals
> de odcn-production overlay dat al doet voor `spec.repo.env` (met dezelfde waarschuwing erbij).
> Verifieer altijd met `kustomize build <overlay> | grep -A2 '^  repo:'` vóór het uitrollen.
>
> Bij deze uitrol bleek de sandbox daar al langer last van te hebben: de repo-server env vars
> (waaronder `ARGOCD_REPO_SERVER_PLUGIN_USE_MANIFEST_GENERATE_PATHS`, issue #130) en de
> `ARGOCD_EXEC_TIMEOUT` van de cmp-sidecar waren nooit actief. Die staan nu als patch in
> `overlays/sandboxed-local/kustomization.yaml`. Nog steeds dood in de sandbox-CR, niet
> aangeraakt omdat het runtime-gedrag verandert: `spec.repo.annotations` (kyverno-excludes),
> `spec.repo.resources` (repo-server draait zonder limits) en de securityContext +
> `kube-api-access` volumeMount van de cmp-sidecar.

## Risico's (eerst in `sandboxed-local` testen)

1. **Willekeurige UID.** De upstream image draait `USER 999`; OpenShift kent een eigen UID uit de
   namespace-range toe (voor de cmp-sidecar moesten we al `runAsUser: 1001620000` zetten). De
   upstream image is daar minder op gehard dan de Red Hat build. `task test` draait de image daarom
   onder UID `1001620000` met gid 0. Gemeten op de arm64 build van `v3.3.12-rig1`:
   `argocd`, `git`, `helm` en `kustomize` werken, en `/home/argocd` is schrijfbaar (de Dockerfile doet
   `chown argocd:0` + `chmod g=u`). Enige afwijking: er is **geen `/etc/passwd`-entry** voor de
   toegekende UID, dus `getpwuid()` faalt — `id` klaagt. Dat blijft cosmetisch zolang `HOME` en
   `USER` uit de env komen (dat doet de Dockerfile), maar het is wél het verschil met de Red Hat
   build. Let op: kind ≠ OpenShift SCC, dus dit vervangt de sandbox-test niet.
2. **Honoreert de operator `spec.image`?** Sommige operator-versies negeren dat veld ten gunste van
   eigen `RELATED_IMAGE_*` env vars. Na uitrol verifiëren met de kubectl-regel uit `task cr-snippet`.
3. **Support.** Controller en server draaien met een eigen image buiten Red Hat support.

Optioneel later, los van de image-uitrol terug te draaien: feature flag via `spec.controller.env`
→ `ARGOCD_ENABLE_INCREMENTAL_NAMESPACE_SYNC=true`, pas nadat 25229 gemerged/gerebaset is.
