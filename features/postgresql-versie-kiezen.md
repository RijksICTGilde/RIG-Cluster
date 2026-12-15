# PostgreSQL-versie kiezen: 17 of 18

Een project kiest bij het toevoegen van de `postgresql-database`-service op welke
PostgreSQL-versie zijn database komt. Dat geldt voor beide soorten database: bij een
gedeelde database wijst de versie de gedeelde server aan, bij een eigen cluster het image
van dat cluster. Elke versie heeft zijn eigen gedeelde CNPG-cluster:

| Versie | Gedeelde cluster | Host (sandbox) |
|---|---|---|
| 17 | `rig-db` | `rig-db-rw.rig-system.svc.cluster.local` |
| 18 | `rig-db18` | `rig-db18-rw.rig-system.svc.cluster.local` |

Welke servers een cluster heeft, staat in één sleutel `postgres_servers` in zijn
clusterconfiguratie (`opi/core/cluster_config.py`): een entry per major-versie, met de
`host` en de `cnpg_cluster` waarvan de pods bereikbaar moeten zijn.

De keuze bepaalt waar OPI de database, de rol en de grants aanmaakt, en welke host in
`DATABASE_SERVER_HOST` van het deployment-secret komt.

## Kiezen

In het portaal staat het veld **PostgreSQL-versie** in de sectie *Database*, onder
**Soort database**. Een nieuwe
database krijgt standaard de nieuwste versie die alle clusters van het project aanbieden.
Dat geldt voor beide manieren om de database toe te voegen: de aanmaakwizard en *Services beheren*
op een bestaand project. In YAML of via de API:

```yaml
services:
  - postgresql-database:
      config:
        version: "18"
```

**Een ontbrekend veld betekent 17.** Dat is wat elk project vandaag draait, dus bestaande
projectbestanden hoefden niet te worden aangepast en er is geen schemamigratie voor deze stap.

## De keuze ligt vast

Na het toevoegen is de versie niet meer te wijzigen. Overstappen vereist datamigratie
(dump en restore): als het veld zonder migratie veranderde, zou de database op de andere server
leeg blijven. Elke schrijfweg (wizard, `PUT`/`POST` van het projectbestand, de V2-API, reprocess)
weigert de wijziging met:

> De PostgreSQL-versie ligt vast zodra de database is toegevoegd. Overstappen gaat via een
> dump en restore.

In het portaal is het veld daarom alleen-lezen zodra de database er staat, wat het portaal
afleidt uit de diensten zoals ze bij het openen van het formulier waren en niet uit
"bewerken", want ook toevoegen gebeurt in een bewerkscherm. De harde
weigering zit server-side in de wijzigingsregel `locked` op de instelbare velden
(`opi/services/catalog/config_settings.py`), die `check_setting_changes` toepast.

Een project dat de service *verwijdert* en later opnieuw toevoegt, kiest opnieuw: dan is er
geen vorige waarde om tegen te vergelijken. De oude database is op dat moment gemarkeerd
voor uitgestelde verwijdering en wordt niet meeverhuisd.

## Beschikbaarheid per cluster

Een cluster biedt een versie aan zodra die in zijn `postgres_servers` staat. Vandaag staan
17 en 18 in alle vier de clusters (`local`, `sandboxed-local`, `odcn-production`,
`odcn-staging`): `postgres_servers_in(<operations-namespace>)` bouwt die lijst uit
`SHARED_POSTGRES_CLUSTERS`, waar de CNPG-clusternaam per versie staat. Een cluster dat er
minder heeft, noemt zijn eigen lijst. Op een cluster zonder 18 toont het portaal die versie
niet, en weigert OPI de waarde ook via de API:

> PostgreSQL 18 is op cluster '...' nog niet beschikbaar

De tenant-baseline krijgt een egressregel per entry in `postgres_servers`, naar
`cnpg.io/cluster: <cnpg_cluster>` op poort 5432. Die geldt voor elke tenant op dat cluster,
niet alleen voor de projecten die 18 kozen: de baseline wordt per namespace uit de clusterconfiguratie
gerenderd, en hem per project smaller maken zou het gegenereerde manifest laten afhangen van
een serviceconfig. Dezelfde afweging als bij seaweedfs; de regel opent één poort op één
gelabelde podset, en de database weigert een rol die niet van het project zelf is.

## Een eigen cluster (`scope: project`)

Bij een eigen cluster bepaalt de versie het image van dat cluster:
`ghcr.io/cloudnative-pg/postgresql:<versie>`. De tag zelf staat sinds RC-638 in de
platform-`images.yaml` (`postgres-17`, `postgres-18`), zodat de scan hem ziet; vastpinnen op
een minor is een apart besluit. Een ontbrekende versie is ook daar 17, dus bestaande
projecten blijven op dezelfde major, niet per se op dezelfde tag.

De keuzelijst biedt er elke platformversie aan en niet alleen de versies uit
`postgres_servers`: een eigen cluster heeft geen gedeelde server nodig en draait overal waar
de CNPG-operator die versie kent.

Noemt het projectbestand zelf een `image` (een bestaand project, of een eigen registry), dan
wint dat image. Staat er dan ook een `version` met een andere major in, dan wordt het opslaan
geweigerd:

> image '...' is PostgreSQL 17, en version staat op 18: laat image weg, of noem dezelfde versie

Zegt de tag niets over de major (een eigen naam, of een digest), dan is er niets te
vergelijken en blijft het image staan. Zie `features/postgresql-scope-and-schemas.md`.

## Wat er niet mee verandert

- OPI's eigen metadatabase staat op `rig-db` en blijft daar.
- De platformrollen en -databases (Keycloak, Forgejo, de mailrelay, de platformback-up en
  OPI zelf) staan op `rig-db`. `rig-db18` heeft geen `managed.roles`.
- Alle servers gebruiken hetzelfde superuser-secret `postgres-admin-credentials`, dus OPI
  heeft geen extra instelling nodig. De adminverbinding voor een tenantdatabase gaat naar de
  host uit de lijst, niet naar `DATABASE_HOST`: dat is OPI's eigen database, die vandaag op
  dezelfde server staat (`DATABASE_HOST=rig-db-rw` op sandbox, staging en productie) maar daar
  niet aan vastzit.
- De opruimingssweep en de inventarisatie lopen over elke server in de lijst
  (`opi/jobs/shared_postgres.py`). Antwoordt een server niet, dan degradeert het rapport met
  die fout erin en blijft een markering staan tot de volgende ronde; een onbereikbare server is
  niet hetzelfde als "bestaat niet".

## Een versie toevoegen

1. Zet de CNPG-clusternaam in `SHARED_POSTGRES_CLUSTERS` in `opi/core/cluster_config.py`,
   en de versie erbij in de `PostgresVersion`-Literal ernaast.
2. Zet de CNPG-image voor die major als `postgres-<versie>` in
   `opi/services/catalog/platform/images.yaml`, op dezelfde kale major-tag. Een eigen
   cluster zonder eigen `image` leest zijn tag daar (`postgres_image_for_version`); zonder
   de entry geeft die een `KeyError` en weigert `test_every_supported_version_has_an_entry`.
3. Zet de versie in `postgres_servers` van elk cluster dat haar krijgt. Clusters die
   `postgres_servers_in()` gebruiken, krijgen haar daarmee meteen.
4. Maak de infra-manifesten voor die CNPG-cluster, naar het voorbeeld van
   `infrastructure/bootstrap/infrastructure/postgresql/database18/`, en hang ze in de
   `kustomization.yaml` van de clusters die haar krijgen.
5. Voeg de OPI-egressregel toe in
   `bootstrap/rig-system/kustomize/operations-manager/overlays/<cluster>/network-policy.yaml`.
   Die laag rolt met `task deploy-operations-manager` uit, niet via ArgoCD.
6. Noem de imagetag als uitzondering in `TestVasteVersies` (`tests/test_image_layer_guard.py`).
7. Zet `postgresql-client-<versie>` in beide Dockerfiles als de nieuwe versie hoger is.
   `pg_dump` weigert een server die nieuwer is, dus falen klonen en back-up zonder deze stap.
8. Publiceer het backup-image met `task publish-backup-image` en zet de digest in
   `opi/services/catalog/platform/images.yaml` (`rig-backup`) en in
   `infrastructure/bootstrap/infrastructure/postgresql/database/base/platform-backup-cronjob.yaml`.
   De backup-pods gebruiken die digest; zonder deze stap faalt backup op de nieuwe server.

Verder is er niets: de keuzelijst in het portaal, de guard, de hosts, de egressregels van de
tenant-baseline en de sweep lezen allemaal uit `postgres_servers`.

## Buiten deze functie

Datamigratie van een bestaand 17-project naar 18. Dat is een dump en een restore, en gaat
vandaag met de hand.
