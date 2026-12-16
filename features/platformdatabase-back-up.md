# Back-up van de platformdatabase

## Wat het is

Een CronJob naast `rig-db` die elke nacht een logische dump maakt van de databases van het
platform zelf, versleuteld via Kopia naar de bestaande back-upbestemming. Het back-upsysteem
van OPI beschermt de gegevens van projecten; dit beschermt de gegevens waarmee het platform
zelf werkt.

Wat er in zit, en waarom dat niet opnieuw te maken is:

| Database | Wat erin staat |
|---|---|
| `keycloak` | De realms, clients en de lokale accounts die via uitnodigingen zijn aangemaakt. Die accounts staan nergens anders. |
| `operations_manager` | De gebruikers, het subdomeinregister, de runs en de verwijdermarkeringen van OPI. |
| `mailrelay` | De accounts en de wachtrij van de mailrelay (Stalwart), die geen PVC gebruikt. |
| `forgejo` | Alleen op de sandbox: daar is Forgejo de GitOps-bron. Op productie staat die database niet op dit cluster en slaat de run hem over. |

De projectdatabases op hetzelfde cluster staan hier NIET in: die hebben hun eigen back-up via
OPI (`features/backup-system.md`).

## Hoe het werkt

```
02:30 Europe/Amsterdam
  |
  CronJob rig-db-platform-backup (namespace van het platform)
  |
  +-- pg_dump -Fc per database --> emptyDir /dump
  |     leest met de rol platform_backup (pg_read_all_data)
  |
  +-- kopia snapshot per database --> bucket rig-platform-db
  |     identiteit <database>@rig-db, eigen bewaarregel per database
  |
  +-- kopia maintenance run --full
```

De CronJob staat in `infrastructure/bootstrap/infrastructure/postgresql/database/base/platform-backup-cronjob.yaml`
en komt dus mee in beide overlays. Hij loopt los van OPI: een storing of een stilstaande OPI
raakt deze back-up niet.

Per database een eigen Kopia-identiteit (`<database>@rig-db`) en dus een eigen snapshotlijst.
Daarmee is herstel per database mogelijk zonder de andere drie aan te raken.

De dump in de `emptyDir` is onversleuteld, dus hij staat er zo kort mogelijk: na de snapshot
weg, en via een `trap` ook als de run afbreekt. Anders zou een mislukte run zijn dump op de
node laten staan zolang de pod in de historie blijft. De pod krijgt geen API-token
(`automountServiceAccountToken: false`): hij praat alleen met postgres en met de bestemming.

`concurrencyPolicy: Forbid`: liever een gemiste nacht dan twee runs die elkaars dump
overschrijven. `backoffLimit: 1`, dus één herkansing, en `activeDeadlineSeconds: 3600`.

### De image

`ghcr.io/minbzk/base-images/rig-backup`, vastgezet op een digest. De image wordt alleen als
`latest` gepubliceerd, dus een digest om een nachtelijke taak vast te zetten. Een nieuwe
image komt hier pas in als iemand de digest bijwerkt.

### Credentials

Geen geheim staat als `value` in de podspec en geen geheim gaat door argv:

| Wat | Waar het staat | Hoe het gelezen wordt |
|---|---|---|
| Databaserol | `platform-backup-credentials` (`username`, `password`) | `PGUSER` en `PGPASSWORD` via `secretKeyRef` |
| Kopia-repository | `platform-backup-credentials` (`KOPIA_PASSWORD`) | kopia leest `KOPIA_PASSWORD` uit de omgeving |
| S3-bestemming | `operations-manager-env-secrets` (`BACKUP_S3_ENDPOINT`, `BACKUP_S3_ACCESS_KEY`, `BACKUP_S3_SECRET_KEY`) | kopia leest `AWS_ACCESS_KEY_ID` en `AWS_SECRET_ACCESS_KEY` uit de omgeving, mc zijn bestemming uit `MC_HOST_<alias>` |

De S3-sleutels komen uit het geheim dat OPI ook gebruikt, zodat er één plek is om de
bestemming te wisselen. `platform-backup-credentials` wordt per cluster gegenereerd uit
`infrastructure/bootstrap/infrastructure/secrets/templates/platform-backup-secret.yaml`
(`task generate-infrastructure-secrets-for-cluster`), zoals elk ander platformgeheim.

**Raak je `KOPIA_PASSWORD` kwijt, dan zijn deze back-ups onleesbaar.** Hij staat daarom in
hetzelfde SOPS-bestand als het wachtwoord van de leesrol: één bestand per cluster om te
bewaren.

Het wachtwoord van de leesrol roteert mee in de gewone ronde: `platform-backup` staat als
`cnpg-secret` in de tabel van `scripts/secret_rotate.py`, zonder herstart, want de CronJob
leest het secret bij zijn volgende run. `KOPIA_PASSWORD` roteert daar niet mee: een nieuwe
waarde maakt de bestaande snapshots onleesbaar in plaats van ze om te sleutelen, dus die
wissel hoort bij een nieuwe repository.

### De leesrol en niet de superuser

`platform_backup` is een managed role in `cluster.yaml` met alleen `pg_read_all_data`. De pod
kan dus niets wijzigen in de databases die hij leest. Dat is bewust anders dan het
superuser-secret dat er al stond: een nachtelijke pod met schrijfrechten op alle
platformdatabases is een staand risico, en lezen is alles wat een dump nodig heeft.

Komt de rol een object tegen dat hij niet mag lezen, dan faalt `pg_dump` zichtbaar in plaats
van een halve dump af te leveren. Nagemeten op PostgreSQL 17 met deze image: een dump door
deze rol van een database die hij niet bezit is volledig, en `pg_restore` zet alle rijen
terug.

### Bewaarregel

`kopia policy set` per database: 14 dagelijks, 8 wekelijks, 6 maandelijks, en `keep-latest`
ook op 14 zodat twee runs op één dag elkaar niet opruimen. Daarna `kopia snapshot expire
--delete`.

`kopia maintenance run --full` sluit de run af. Zonder dat maakt het verlopen van een
snapshot geen ruimte vrij: de manifests gaan uit de lijst, de blobs blijven in de bucket.
Het onderhoud hangt aan een eigen Kopia-identiteit (`platform-backup@rig-db`) en niet aan de
podnaam, want die is elke nacht anders en dan draait het onderhoud nooit.

### Persoonsgegevens, en hoe lang ze blijven staan

De dump bevat persoonsgegevens: de accounts in `keycloak` (e-mailadres en naam), in
`operations_manager` de tabel `users` (`email`, `full_name`) en de `created_by` van het
subdomeinregister en van de taken, en in `mailrelay` de wachtrij. De bewaarregel hierboven
bepaalt hoe lang ze terug te zetten zijn: **zes maanden** na de nacht waarin ze gedumpt zijn,
want dat is de langste regel. Een gebruiker die uit het platform verwijderd wordt staat tot
zes maanden later nog in een snapshot.

Fysiek uit de bucket zijn ze later dan dat. De bucket heeft versioning (zie hieronder), dus
de versleutelde blob die `kopia maintenance` na die zes maanden weghaalt blijft nog tot 210
dagen als oudere objectversie staan, tot de lifecycle-regel hem opruimt. Wie de S3-sleutel en
het Kopia-wachtwoord heeft, haalt die versie er met zijn version ID nog uit. De bewaartermijn
in de opslag is dus uiterlijk ongeveer dertien maanden, niet zes. Dat staat ook in
`docs/operations/backup-beleid.md` paragraaf 4, waar de bewaartermijnen van het platform bij elkaar
staan.

### De bucket en object lock

De run maakt `rig-platform-db` aan met `mc mb --with-lock`. Object lock is in S3 en in MinIO
alleen bij het aanmaken van een bucket aan te zetten, dus die keuze valt nu of nooit.
Nagemeten tegen MinIO `RELEASE.2025-09-07` met mc `RELEASE.2025-08-13T08-35-41Z`, dezelfde
release als in deze image: op een bestaande bucket antwoordt `mc retention set` met "Object
Lock configuration cannot be enabled on existing buckets".

Er staat GEEN default retention op de bucket. Dat is bewust: met een vergrendelde termijn op
elk object kan `kopia maintenance` zijn eigen verlopen blobs niet meer opruimen, en welke
modus en welke termijn het worden is een open beslissing (`TODO.md`, onveranderlijke
back-upopslag). Wat hier nu staat is dus de mogelijkheid en niet de bescherming: wordt die
termijn later gezet, dan hoeft de bucket niet opnieuw.

Object lock zet versioning aan, en dat heeft een gevolg dat anders stil doorgroeit: elke blob
die `kopia maintenance` weghaalt blijft als oudere versie in de bucket staan. De run zet
daarom eenmalig een lifecycle-regel die oudere versies na 210 dagen opruimt, ruim na de
langste bewaarregel (6 maandelijkse momenten, ongeveer 185 dagen). Een oudere versie bestaat
alleen van een blob die Kopia al had laten vallen, dus die marge is er voor de zekerheid en
niet omdat 185 dagen te kort zou zijn. De regel komt er alleen als de bucket nog geen
lifecycle-configuratie heeft: `mc ilm rule add` krijgt elke keer een nieuwe ID en zou zich
anders elke nacht opstapelen.

Een bucket `rig-platform-db` die al bestaat van voor deze wijziging heeft geen lock en krijgt
die ook niet: `mc mb --with-lock --ignore-existing` laat hem staan zoals hij is. Wil je de
lock daar wel, dan is het `mc rb` en de volgende run. Op productie bestaat de bucket nog
niet.

### Netwerk

De pod praat met `rig-db-rw` in zijn eigen namespace, wat het bestaande beleid al toestaat.
Naar de back-upbestemming staat een eigen regel in
`backup-destination/controller/overlays/odcn/network-policies/minio-networkpolicy.yaml`: die
MinIO laat alleen tenant-namespaces binnen, en deze CronJob draait in de platformnamespace.
De regel is smal gehouden op het podlabel `app.kubernetes.io/name: rig-db-platform-backup`,
niet op de hele namespace.

## Bewaking

Deze CronJob loopt los van OPI, en tot RC-596 meldde niets dat hij was mislukt of niet had
gedraaid. Op de sandbox slaagde hij in oktober 2026 een week lang geen enkele keer, en
niemand zag het.

OPI kijkt nu zelf mee. Elke tick van de back-upscheduler (`BACKUP_SCHEDULER_INTERVAL`,
standaard 600 seconden) leest hij deze CronJob in zijn eigen namespace en beoordeelt drie
regels:

| Regel | Wanneer |
|---|---|
| Uitgebleven | `status.lastSuccessfulTime`, of `metadata.creationTimestamp` zolang er nog nooit een run slaagde, is ouder dan een dag plus `BACKUP_SCHEDULE_CATCH_UP_SECONDS`. |
| Laatste run mislukt | `status.lastScheduleTime` is later dan `lastSuccessfulTime` en `status.active` is leeg: de run van vannacht is klaar en niet geslaagd. Een run die nog loopt is geen fout. |
| Niet te lezen | De CronJob is weg of niet te lezen, twee ticks op rij. Eén haperende aanroep is geen melding; twee betekent dat niemand kan zien of de back-up draait. |

Is er een reden, dan volgt een ERROR, die de [log watcher](log-watcher.md) omzet in een
melding, hoogstens één per `BACKUP_OVERDUE_LOG_INTERVAL_HOURS`:

```
Platform database backup overdue (CronJob rig-db-platform-backup in rig-system): last successful run was 30 hours ago
```

Daarnaast staan er twee gauges zonder labels op `/metrics`, ook voordat er voor het eerst
gekeken is, want een reeks die er niet is lijkt op een back-up waar niemand naar kijkt:
`opi_platform_backup_last_success_timestamp_seconds` en `opi_platform_backup_unknown`. Zie
`features/scheduled-backups.md` voor de tabel naast die van de projectback-ups.

De periode van één dag staat vast in de code, want het schema is `30 2 * * *`. Een toets
houdt het manifest daaraan (`tests/test_rig_db_platform_backup.py`), zodat iemand die het
schema wijzigt de melding niet ongemerkt laat afwijken.

**Geen kube-state-metrics.** Die zou `kube_cronjob_status_last_successful_time` kunnen
leveren, maar staat op odcn-staging en odcn-production op `replicas: 0` met uitgecommentarieerde
RBAC, en een PrometheusRule wordt daar door niets geëvalueerd. De weg die op alle drie de
clusters werkt is deze: OPI leest de toestand zelf. Het gevolg om te kennen is dat een
stilstaande OPI ook dit niet meldt, net als bij de projectback-ups.

OPI leest alleen, en alleen deze CronJob: `platform-backup-reader` in
`bootstrap/rig-system/kustomize/operations-manager/base/` geeft `namespace-manager` een
`get` op `batch/cronjobs` in de namespace van OPI, in elke overlay.

## Herstel van één database

Herstel is een taak, en gaat met de adminrol en niet met de leesrol van de back-up. De taak
past een Job toe uit
`infrastructure/bootstrap/infrastructure/postgresql/database/restore/platform-restore-job.yaml`
in de namespace van het platform, wacht erop en toont de log. Dat manifest staat bewust in
geen enkele kustomization: ArgoCD rolt het niet uit, het draait alleen als iemand de taak
start.

```bash
# De laatste snapshot van keycloak terugzetten in keycloak_restore
task platform-backup:restore DB=keycloak

# Of een ander herstelpunt, met de snapshot-id uit de log van een eerdere run
task platform-backup:restore DB=keycloak SNAPSHOT=<snapshot-id>

# De herstelde database weer opruimen
task platform-backup:restore-drop DB=keycloak
```

`DB` is een van `keycloak`, `operations_manager`, `mailrelay` of `forgejo`; iets anders
weigert de Job. Het doel is altijd `<db>_restore`, nooit de draaiende database, en bestaat
dat al, dan stopt de Job in plaats van eroverheen te schrijven. De database die het platform
gebruikt wissel je daarna bewust, en niet als bijwerking van een herstel.

De taak wacht tot de Job klaar is en ruimt hem daarna op. Duurt dat langer dan `TIMEOUT`
(standaard de 3600 seconden van `activeDeadlineSeconds`), dan stopt de taak met een
foutmelding en laat ze de Job staan: een herstel dat nog schrijft verdwijnt niet halverwege.

De Job sluit af met het aantal rijen per tabel in de draaiende en in de herstelde database
naast elkaar, zodat het resultaat te beoordelen is voordat er iets omgezet wordt. Tabelnamen
en aantallen, geen inhoud. Staat een tabel maar aan een kant, dan is het aantal daar `absent`,
en zo valt een gat in het herstel op.

Het tellen gebeurt in de server: tabelnamen uit de herstelde database bereiken nooit de SQL
die de shell bouwt. Direct na `createdb` haalt de Job CONNECT en TEMPORARY van `PUBLIC` af.
PostgreSQL geeft een nieuwe database CONNECT aan `PUBLIC`, en zonder die REVOKE kan elke
loginrol op `rig-db` erbij tot OPI opnieuw start en `restrict_tenant_databases` hem afsluit.

De geheimen gaan alleen via `secretKeyRef` en nooit door argv: het Kopia-wachtwoord uit
`platform-backup-credentials`, de S3-sleutels uit `operations-manager-env-secrets` en de
adminrol uit `postgres-admin-credentials`. De pod draagt hetzelfde
`app.kubernetes.io/name`-label als de CronJob, zodat de bestaande netwerkregel naar de
back-upbestemming hem toelaat; `app.kubernetes.io/component: restore-job` onderscheidt de
twee.

**Niet OPI's eigen restore** (`manifests/restore-database-pod.yaml.jinja`): die hoort bij een
projectdatabase en loopt via OPI, en `operations_manager` is juist een van de databases die
je terugzet als OPI niet start.

### Een wegwerp-Keycloak op de herstelde data

Wil je bewijzen dat Keycloak op `keycloak_restore` opkomt, zet dan een Deployment naast de
draaiende met dezelfde image en `KC_DB_URL` naar `keycloak_restore`, zonder Service en zonder
Ingress. Twee dingen moeten daarbij goed:

- **Laat `--optimized` staan.** Zonder die vlag bouwt de pod bij het starten zijn image om, en
  op de sandbox haalt hij dat niet binnen tien minuten. `KC_CACHE` zetten kan daarom ook niet:
  cache is een bouwoptie, en met `--optimized` weigert Keycloak dan te starten.
- **Leeg eerst de tabel `jgroupsping` in `keycloak_restore`, als die er is.** Keycloak 26 vindt
  zijn clusterleden via die tabel, en een herstel neemt de rij van de draaiende pod mee. Op de
  sandbox bestond de tabel niet (Keycloak maakt hem bij het starten aan) en kwam de wegwerp-pod
  ook zonder die stap op; op een cluster waar hij wel in de dump zit, is hij nodig.

`tests/e2e/test_sandbox_platform_backup_restore.py` doet deze stap met de sandbox-marker, en
ruimt de Deployment daarna op.

## Niet ingericht

Ontbreekt `platform-backup-credentials` of een van de `BACKUP_S3_*`-sleutels (een nieuw
cluster, een secrets-repo zonder het bestand), dan faalt de run meteen en zegt hij welke
variabelen leeg zijn:

```
Platform backup not configured, missing: PGUSER PGPASSWORD KOPIA_PASSWORD
```

Alleen namen, nooit een waarde. De run stopt voor `create_bucket`, dus er komt geen bucket,
geen Kopia-repository en geen dump, en hij eindigt met exitcode 2. Niet 0: een cluster zonder
platformback-up hoort rood te staan in de bewaking en niet stil uit te gaan. Die melding komt
de volgende ochtend uit de regel "laatste run mislukt" hierboven; de oorzaak staat in de
podlog.

Alle zes de `secretKeyRef`s staan daarom op `optional: true`. Zonder dat blijft de pod in
`CreateContainerConfigError` hangen tot `activeDeadlineSeconds` (een uur), en al die tijd is
`status.active` gevuld en leest de bewaking een run die nog loopt.

Zet je het geheim alsnog, dan is er verder niets te doen: de volgende run leest het.

## Wat er niet in zit

- **Point in time recovery.** Dit is een dump per nacht, dus je verliest in het slechtste
  geval een dag. WAL-archivering via CNPG (`barmanObjectStore` of de Barman Cloud-plugin)
  hangt aan de CNPG-versie op ODCN en staat niet in deze repo; afgewogen en voor nu niet
  gedaan, omdat een logische dump per database onafhankelijk van de operator werkt en per
  database terug te zetten is.
- **De bestemming zelf.** Die staat vandaag op dezelfde opslaglaag als de productiedata; zie
  `docs/operations/backup-architectuur-overzicht.md`. Verhuist de bestemming, dan verhuist deze dump
  mee, want hij leest het endpoint uit hetzelfde geheim als OPI.
- **De projectdatabases op `rig-db`.** Die staan alleen in een back-up als het project zelf
  een `backup.schedule` heeft (`features/scheduled-backups.md`), en dan via OPI. Ze delen de
  server met de platformdatabases, maar niet deze dump.
- **WAL-back-up via CNPG.** Issue #203 noemde een `ScheduledBackup` met
  `firstRecoverabilityPoint` als verificatie; die weg is bewust niet gekozen, zie het punt
  hierboven over point in time recovery. De verificatie van dit mechanisme is dus een
  geslaagde run plus een herstel met de taak, niet een CNPG-`Backup`-object.
- **De rollen en wachtwoorden van PostgreSQL zelf.** Een logische dump per database bevat de
  globale objecten niet. De rollen komen declaratief uit `cluster.yaml` en hun wachtwoorden
  uit de SOPS-geheimen, dus die zijn uit git terug te zetten.

## Afhankelijkheden

- `rig-db` (CloudNativePG) met de managed role `platform_backup`
- `platform-backup-credentials` in de namespace van het platform
- `operations-manager-env-secrets` voor het endpoint en de sleutels van de bestemming
- de back-upbestemming (MinIO) met een bucket `rig-platform-db`, die de run zelf aanmaakt met object lock
- `ghcr.io/minbzk/base-images/rig-backup` (kopia, mc, PostgreSQL 18-client)

## Gemeten

Op de sandbox doorlopen op 16 oktober 2026, met de echte databases van dat cluster.

| Wat | Uitkomst |
|---|---|
| Een hele run, vier databases | 13 tot 15 seconden |
| De dumps | keycloak 12,9 MB, mailrelay 2,8 MB, forgejo 0,9 MB, operations_manager 250 KB |
| Twee runs achter elkaar | twee snapshots per database, de bewaarregel zoals bedoeld |
| Herstel van `operations_manager` | 2 seconden van snapshotkeuze tot `pg_restore` klaar |
| De herstelde database | dezelfde zeven tabellen met dezelfde rijaantallen als de draaiende |
| OPI op de herstelde database | start, alembic loopt schoon door, en `/api/v2/admin/marked-for-deletion` geeft dezelfde acht markeringen |

Op 15 december 2026 opnieuw doorlopen, met de taak en de Job uit dit document:

| Wat | Uitkomst |
|---|---|
| Een run uit de CronJob | 46 seconden, gereed-regel voor elke database |
| Herstel van `operations_manager` | 11 seconden, elke tabel gelijk aan de draaiende |
| Herstel van `keycloak` | 43 seconden, elke tabel gelijk aan de draaiende |
| Een tweede herstel van dezelfde database | geweigerd, `<db>_restore` bleef zoals hij was |
| `DB=postgres` | geweigerd, geen platformdatabase |
| Een run zonder het geheim | `Failed` na 17 seconden, met de namen in de log en zonder waarde |
| Keycloak op `keycloak_restore` | komt op met `--optimized`, `/realms/master` en de discovery van elke realm uit de herstelde database geven 200 |

Een tabel kan tussen de dump en het herstel een rij verschillen: op de sandbox was
`public.event_entity` 323123 rijen in de draaiende en 323122 in de herstelde database, een
inlogevent van na de dump. De e2e-toets laat dat verschil alleen toe op tabellen waar het
platform aan toevoegt, en alleen als de herstelde achterloopt.

De run doet er zo weinig over dat de 3600 seconden van `activeDeadlineSeconds` ruim staan;
productie heeft meer data, maar niet in die orde.

De bucket met object lock is daarna apart nagemeten, tegen een MinIO in docker met dezelfde
mc-binary als in de image (sha256 `01f866e9...`, de som uit `images/mc/Dockerfile`):

| Wat | Uitkomst |
|---|---|
| `create_bucket` uit de CronJob, twee keer gedraaid | de bucket en de regel komen er een keer, de tweede keer verandert niets |
| De nieuwe bucket | versioning aan, een lifecycle-regel van 210 dagen, geen default retention |
| Een bucket zonder lock | "Object Lock configuration cannot be enabled on existing buckets", en ongeversioneerd |
| Kopia op de bucket met lock | repository aanmaken, snapshotten, `snapshot expire` en `maintenance run --full` lopen alle vier door |

De sandboxrun hierboven is van voor deze wijziging, dus de bucket die daar staat heeft nog
geen lock.
