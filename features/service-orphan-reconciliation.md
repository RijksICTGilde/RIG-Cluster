# Service-orphan reconciliation (rapport-eerst opruiming van DB's, Keycloak-clients, MinIO-buckets)

> Het geheel van de verwijderpaden, met de invarianten en de gevallen van oktober 2026, staat in [`features/futures/verwijderpaden-in-kaart.md`](futures/verwijderpaden-in-kaart.md).

## Probleem

Deletes uit het pre-#123 tijdperk rapporteerden succes terwijl service-resources
bleven staan. De idempotente delete-API ("already absent" o.b.v. het projectbestand)
ruimt die historische wezen nooit op. Geïnventariseerd op productie 2026-06-11:

- **Keycloak realm `regel-k4c-odcn-production`: 74 PR-genummerde clients vs 11
  actieve previews → ~63 wezen, allemaal `public` clients** (PR's uit de 200-300
  reeks, maanden dood). Mild security-relevant: live OIDC-entrypoints met
  redirect-URI's naar dode preview-hosts.
- Realm `wies-odcn-production`: 50 clients — zelfde patroon, nog niet geauditeerd.
- rig-db: 7 wees-databases voor regel-k4c (`regel_k4c_pr104` t/m `pr128`) +
  `regel_k4c_pr748_v1` (clone-restant); cluster-totaal 55 databases incl. de
  bekende `marked_for_deletion`-backlog die geen purge-scheduler heeft.
- MinIO-buckets: nog niet geïnventariseerd, zelfde verdenking.

De huidige delete-flow is sinds #123 WEL schoon (bewijs: pr777 op 2026-06-11 —
ArgoCD-app, pods, database én Keycloak-clients allemaal verwijderd en geverifieerd).
Dit gaat puur om historisch afval.

## Ontwerp-eisen

1. **Rapport-eerst, nooit direct purgen.** `waggl_9et_productie` (live prod-DB!)
   stond ooit onterecht als marked_for_deletion — een blinde purge had hem
   gedropt. Sweep produceert een rapport; verwijdering alleen vanaf een
   bevestigde lijst.
2. Inventariseer per service: pg_database (rig-db), Keycloak clients per realm
   (admin-API of read-only SQL op de keycloak-DB), MinIO buckets (mc ls).
3. Match tegen de waarheid: live deployments uit alle projectbestanden
   (zad-projects repo) — zelfde bron als de delete-API gebruikt.
4. Let op naamgevingsvarianten: `_v1`-suffixen (clone-generaties),
   `-public`/`-private` clientparen, deployment- vs componentnamen.
5. Het bestaande orphan-detect is een stub (zie geheugen rig-db reconciliation)
   — dit vervangt/implementeert die.
6. Hergebruik de verificatie-aanpak van #123: k8s/service-API is ground truth,
   niet de eigen administratie.

## Inventarisatie-queries (de specificatie)

```bash
# Databases
kubectl -n rig-prd-operations exec rig-db-1 -- psql -U postgres -tAc \
  "SELECT datname FROM pg_database WHERE datistemplate=false ORDER BY datname"

# Keycloak clients per realm (read-only)
kubectl -n rig-prd-operations exec rig-db-1 -- psql -U postgres -d keycloak -tAc \
  "SELECT r.name, c.client_id, c.public_client FROM client c
   JOIN realm r ON c.realm_id=r.id ORDER BY r.name, c.client_id"
```

## Relatie met bestaand werk

- #123 (honest delete) — de flow vooruit is schoon; dit ruimt het verleden op.
- Geheugen: `project_rigdb_restarts_reconciliation` (purge-gap, waggl-waarschuwing),
  `project_incident_20260610_netpol` (context van deze week).
- Nachtelijke cleaner bestaat al voor deployments; dit is de service-laag eronder.

## Implementatie (2026-06-11)

### Sweep (rapport, nul mutaties)

```bash
curl -X GET "https://<opi>/api/v2/admin/orphans/report" -H "Authorization: Bearer $ZAD_TOKEN"
```

Inventariseert databases (rig-db), Keycloak realms/clients en MinIO-buckets en
classificeert tegen de live projectbestanden:

| Classificatie | Betekenis | Verwijderbaar |
|---|---|---|
| `expected` | hoort bij een live deployment | nee |
| `system` | platform-infrastructuur (system-DB's, Keycloak built-ins, backup-buckets) | nee |
| `orphan_candidate` | projectnaamgeving, geen live deployment | **alleen via confirm** |
| `in_use_anomaly` | lijkt wees maar heeft actieve connecties | nee — onderzoeken |
| `unknown` | matcht geen naamgevingsconventie | nee |

Naast de resources per service weegt de sweep de **ArgoCD-Applications in de map van een
bestaand project** (sectie `argocd_applications`). De map zelf is `expected` zolang het
project bestaat, dus wat erin stond werd niet gewogen: de projectapplicatie
`{project}-project` van een project zonder deployment op dit cluster bleef achter, wees naar
een verdwenen namespace en stond voorgoed op Unknown (#600). Verwacht zijn een Application
per live deployment op dit cluster, plus de projectapplicatie als het project hier minstens
één deployment heeft; de rest is `orphan_candidate`. De map `{project}-infrastructure`,
`_bootstrap` en de mappen van onbekende projecten blijven bij `gitops_folders`: daar is de
hele map het onderwerp.

Voor een **realm** geldt de naamregel strikt: alleen een realm die precies
`{project}-{cluster}` heet, met ervoor een naam die een project ook echt kan
dragen (`validate_project_name`), kan `orphan_candidate` worden. Een met de hand
aangemaakte realm zonder die vorm (bijvoorbeeld `amt-test`, of `a_b-{cluster}`
met een underscore) is `unknown` en wordt nooit voorgesteld. `master`, de
system-realms en het platformrealm blijven `system`.

Een bevestigde realm wordt na de grace-periode door de reconciliation verwijderd,
samen met zijn project-admin in het master-realm en zijn platform-client in
`rig-platform`. Dat zijn exact de stappen die ook een projectverwijdering zet
(`delete_project_realm_resources`). De purge weigert `master`, de system-realms
en het platformrealm altijd, ook als er een mark op staat. Is de realm zelf al weg, dan
draaien de andere twee stappen alsnog: een realm die eerder halverwege verdween liet zijn
admin en platform-client achter, en geen rapport toont die twee.

De sectie `postgresql_roles` noemt de read-only rollen (`<gebruikersnaam>_ro`) per server.
Zo'n rol wordt alleen `orphan_candidate` als niets hem claimt: zijn eigenaar bestaat niet
meer, hij staat zelf niet in de expected set (een deployment `x-ro` heeft de gewone
gebruiker `<project>_x_ro`), hij bezit geen database en hij heeft geen open verbinding. Een
rol met een verbinding, of een rol waarvan die telling niet lukte, is `in_use_anomaly` en
dus niet bevestigbaar. Het entry draagt `readonly_of`, de naam van zijn eigenaar.

Het rapport bevat ook `stale_marks`: marks waarvan de resource al weg is of
juist weer in de verwachte set zit. Een database- of rolmark heet alleen weg als elke
gedeelde PostgreSQL zijn inventaris gaf en niemand de naam heeft. Antwoordde een server
niet, dan blijft die mark buiten `stale_marks` en staat de reden in `errors`.

### Bevestigen (start grace-periode)

```bash
curl -X POST "https://<opi>/api/v2/admin/orphans/confirm" \
  -H "Authorization: Bearer $ZAD_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"items": [{"type": "postgresql_database", "name": "regel_k4c_pr104"},
                 {"type": "keycloak_client", "name": "regel-k4c-pr250-public", "realm": "regel-k4c-odcn-production"},
                 {"type": "postgresql_user", "name": "regel_k4c_pr104_ro"},
                 {"type": "keycloak_realm", "name": "bouwm-75c-odcn-production"}]}'
```

Bevestigbare types: `postgresql_database`, `postgresql_user`, `minio_bucket`,
`keycloak_client` (met `realm`), `keycloak_realm` en `argocd_application`.

Een bevestigde Application wordt gemarkeerd met het project en het pad uit het rapport:

```bash
curl -X POST "https://<opi>/api/v2/admin/orphans/confirm" \
  -H "Authorization: Bearer $ZAD_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"items": [{"type": "argocd_application", "name": "kalis-orb-project"}]}'
```

De purge haalt daarna alleen het git-bestand weg uit `zad-argo-user-applications`, plus de
AppProject als geen Application in die map hem nog noemt, en bouwt de kustomization opnieuw.
De Application zelf verwijdert ArgoCD, na een hard refresh van `user-applications`: precies
zoals het deployment-pad het doet. Gegenereerde bestanden zijn machine-eigendom, dus dit
gaat met dezelfde naamfuncties als de schrijver en nooit met een handmatige edit.

Naast het token van de platformbeheerder vraagt de route een verse step-up
(`features/platformbeheer-via-de-api.md`). Dat geldt ook voor het rapport.

De sweep wordt server-side opnieuw uitgevoerd; alleen items die op dat moment
`orphan_candidate` zijn worden geaccepteerd. Daarna geldt de normale
grace-periode (`DELETION_GRACE_PERIOD_DAYS`, 7 dagen) en verwijdert
`POST /api/v2/admin/reconciliation/trigger?dry_run=false` ze definitief.

De nachtelijke reconciliation (03:00) doet dat ook vanzelf: op sandbox, staging en
productie staat `RECONCILIATION_DRY_RUN=false` in de configmap van de operations-manager.
Zonder die regel is de standaard dry-run, en logt de nachtelijke run alleen wat hij zou
verwijderen.

Een bevestigde read-only rol krijgt `readonly_of` uit het rapport in zijn metadata. De purge
zet hem daarmee achter zijn eigenaar en weigert hem bij actieve verbindingen
(`features/yaml-diff-driven-deletion.md`).

Kloonrestanten van een gemarkeerde gebruiker hoeven hier niet meer langs: de nachtrun
markeert ze zelf en ruimt ze in de volgende ronde op
(`features/yaml-diff-driven-deletion.md`).

### Veiligheidslagen (lessen van waggl-9et)

1. `build_expected_resources` (`opi/services/expected_resources.py`) leest
   schema v1 én v2/v2.2 (catalog-componenten + legacy deployment-level blokken +
   clone-generaties), en dekt naast de dataresources ook `namespace`,
   `deployment_manifests` en `keycloak_realm`. Die drie hebben daarmee dezelfde
   bescherming als een database of bucket: ze staan in de verwachte set zolang
   een live deployment ze claimt, en de purge raakt ze dan niet aan.
2. Purge hercontroleert de verwachte set op het moment van verwijderen:
   een mark waarvan de resource weer in de YAML staat wordt ge-unmarkt.
3. Een database met actieve connecties wordt NOOIT gedropt door de purge
   (geweigerd + gerapporteerd); alleen de expliciete projectverwijdering
   mag connecties termineren.
4. `cleanup/trigger` (project-scoped) heeft dezelfde bescherming als de
   volledige reconcile.
5. Een mark verdwijnt zodra de deployment terug is: `process_project` haalt na
   een geslaagde provisioning de marks van die deployment weg, voor zover het
   projectbestand ze weer claimt. Je hoeft dus niet op de reconciliation te
   wachten na een verwijderen-en-opnieuw-aanmaken met dezelfde naam. Mislukt de
   provisioning, dan blijft de mark staan; is de marks-database onbereikbaar,
   dan faalt de provisioning daar niet op en doet de reconciliation het later.

### In het audit log

Elke echte handeling van de reconciliation op een gemarkeerde resource staat als rij in
het audit log: wat er verwijderd is, welke mark is weggehaald omdat de resource weer in
gebruik is, en welke purge geweigerd werd. Een dry-run schrijft geen enkele rij. De
velden, de uitkomsten en een voorbeeldsamenvatting staan in
[`features/audit.md`](audit.md) onder "Rijen buiten een verzoek".

### Bekende beperking (geparkeerd)

Resources van **volledig verwijderde projecten** (geen projectbestand meer)
classificeren als `unknown` en zijn dus niet via confirm op te ruimen: er is
geen actuele waarheid die de naam claimt. Dit geldt niet meer voor hun realms,
die wel op naamvorm te herkennen zijn en sindsdien bevestigbaar zijn. Concreet
op productie: `bouwm_75c_main`, `bouwm_75c_production`, `bouwm_nr1_main` van de
verwijderde projecten bouwm-75c/bouwm-nr1
(pre-#123 deletes; verwijdering aantoonbaar in zad-projects git-history:
`git log --diff-filter=D --name-only -- projects/`).

Geparkeerd idee: die git-history als extra waarheidsbron voeden aan de sweep,
zodat resources van aantoonbaar-verwijderde projecten `orphan_candidate`
worden met de delete-commit als bewijs. Tot die tijd: handmatige opruiming.
