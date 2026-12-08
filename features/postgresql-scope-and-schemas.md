# PostgreSQL: scope-keuze en meerdere schema's

De `postgresql-database`-service kan sinds RC-17 twee dingen die daarvoor niet konden:
een **plaatsingskeuze** (`scope`) en **extra schema's** binnen dezelfde database.

## Scope: gedeeld of eigen cluster

De service heeft een veld `scope` in zijn projectconfig. Sinds RC-550 kies je het in de
wizard bij het toevoegen van de database, onder "Soort database", en ligt het daarna vast:

| Waarde | Betekenis |
|---|---|
| `shared` (default) | Een database op de gedeelde clusterinstantie. Dit is het gedrag van voorheen; een project dat niets zet valt hierop terug. |
| `project` | Een eigen CNPG-cluster per project in de infrastructuurnamespace, gedeeld door alle deployments. Dit is wat de aparte `namespace-postgresql-database`-service ook doet. |

De config is een Pydantic *discriminated union* op `scope`: een veld dat alleen bij
een eigen cluster hoort (`storage`, `instances`, `image`, `registry`, `privileges`,
`postInitSQL`, `resources`) faalt op `scope: shared` met een leesbare fout in plaats van
stil genegeerd te worden.

```yaml
services:
  - postgresql-database:
      config:
        scope: project        # eigen CNPG-cluster
        version: '18'         # bepaalt het image van dat cluster
        storage: 20Gi
        instances: 1
```

### De keuze ligt vast

`scope` is `locked`: zodra de database in het projectbestand staat, wordt een wisseling
tussen gedeeld en eigen cluster geweigerd, op elke schrijfweg (wizard, modal, API,
handgeschreven bestand). Overstappen is een migratie, niet een bewerking. Hetzelfde geldt
voor `version`.

`namespace-postgresql-database` blijft voorlopig bestaan en werken; `scope: project`
levert hetzelfde resultaat. De plaatsingskeuze wordt centraal bepaald in
`opi/services/postgres_scope.py` (`project_uses_dedicated_postgres`,
`get_dedicated_postgres_config`); alle poorten (provisioning, infrastructuurnamespace,
superuser-credentials, backup-brontype, delete-opruiming) routeren daardoorheen.

> Scope `deployment` (een eigen cluster per deployment) en het verplaatsen van de
> toegewijde database naar de projectnamespace zijn bewust **niet** in deze ronde
> gebouwd.

Het project kiest ook een **versie** (17 of 18), bij beide soorten. Bij `scope: shared`
wijst die de gedeelde cluster aan; bij `scope: project` bepaalt hij het image van het eigen
cluster (`ghcr.io/cloudnative-pg/postgresql:<versie>`). Zie
`features/postgresql-versie-kiezen.md`.

## Meerdere schema's

Naast het standaardschema kan een project extra schema's declareren. Ze zijn
**project-breed**: elke deployment krijgt dezelfde schema's, elk in zijn eigen database.

```yaml
services:
  - postgresql-database:
      config:
        schemas:
          - postfix: rapportage
            description: Rapportagetabellen
          - postfix: audit
            description: Auditlog
```

Per deployment wordt de volledige schemanaam `{project}_{deployment}_{postfix}`. Het
standaardschema en zijn variabele `DATABASE_SCHEMA` blijven ongewijzigd, dus een project
zonder extra schema's verandert niet.

### Variabelen in de pod

Per extra schema komt er één variabele bij, met een `APP_`-alias:

| Variabele | Waarde |
|---|---|
| `DATABASE_SCHEMA` | Het standaardschema (ongewijzigd) |
| `DATABASE_SCHEMA_{POSTFIX}` | De volledige naam van het extra schema (postfix in hoofdletters) |

De `search_path` van de databaserol staat op `[standaardschema, extra schema's..., public]`
(standaardschema voorop), dus een applicatie die niets instelt werkt door, en een die een
extra schema wil gebruiken kan een gekwalificeerde naam of `SET search_path` gebruiken.
Er komt bewust **geen** aparte connectiestring per schema.

De deployment-brede read-only rol (`_ro`, gebruikt door de database-console) krijgt SELECT
op elk schema, zodat de console alle schema's kan tonen.

### Naamgeving faalt luid

Bij het opslaan (wizard of API) worden drie dingen streng gecontroleerd, met een fout op
het schema-veld zelf:

- een dubbele postfix;
- een volledige schemanaam die voor een bestaande deployment boven de 63 tekens uitkomt
  (twee lange postfixen mogen na afkappen niet samenvallen, dus de volledige naam wordt
  gecontroleerd, niet de postfix alleen);
- een variabelenaam die botst met een bestaande databasevariabele.

### Verwijderen is markeren

Een schema uit de lijst halen zou data weggooien. In plaats daarvan is er per schema een
**markeer voor verwijdering**-optie: het schema stopt met beheerd worden en zijn variabele
verdwijnt, maar het schema en zijn data blijven in de database staan. Verwijderen gebeurt
nooit automatisch.

#### Waarom dat vinkje in de wizard staat

De vraag is terecht: als markeren de manier is waarop het systeem een verwijdering veilig
afhandelt, dan is het een gevolg van een handeling en geen keuze die je aanvinkt. Voor de
API klopt dat ook - `DELETE .../schemas/{postfix}` MARKEERT, de client hoeft het veld niet
te kennen, en `manage_database_schemas` in `project_manager.py` legt uit waarom die
bescherming daar zit en niet bij de client.

In de wizard ligt het andersom, en dat is gemeten aan de verwerker: de reeksverwerker
(`_process_sequence_json`) schrijft de INGEDIENDE lijst weg. Een rij die de gebruiker uit
het formulier haalt is daarmee echt weg uit het projectbestand - niet gemarkeerd. Het
vinkje is dus de enige manier waarop een wizardgebruiker een schema kan markeren, en
daarmee een keuze die hij zelf maakt. Het weghalen ervan zou "de rij weggooien" de enige
overgebleven weg maken, en dat is precies de weg die RC-17 wilde vermijden.

Dat een rij uit het bestand verdwijnt is overigens iets anders dan dat een schema
verdwijnt: het projectbestand weet er dan alleen niets meer van (hetzelfde als wat
`DELETE ...?forget=true` doet). De enige plek waar de code een extra schema dropt is de
opruiming na een mislukte kloon, en die raakt alleen de schema's die diezelfde poging zelf
aanmaakte (`features/kloonpoging.md`).

En één ding dat er echt fout was: het vinkje stond AAN bij een schema dat niet gemarkeerd
is. De oorzaak zat niet in dit model maar in de formulierbrug, die voor een aanvinkvakje
de MENSELIJKE weergave van de waarde pakte ("Nee") in plaats van de waarde zelf - en "Nee"
is een niet-lege tekst, dus waar. Zie `features/aanvinkvakje.md` en
`tests/forms/test_aanvinkvakje_stand.py`.

## Generaties, klonen en backups

Extra schema's leven in dezelfde database als het standaardschema. De generatie zit in de
*databasenaam* (`proj_dep_v2`), niet in de schemanaam, dus een kloon neemt alle schema's
mee. De kloonweg (`clone_schema`) herstelt ze in één `pg_dump` met een `-n` per schema,
samen met de schema's die de applicatie zelf aanmaakte: zie
`features/kloon-alle-schemas.md`. Backups dumpen de hele database, dus extra schema's
zaten daar al in.

Bij een **restore naar een nieuwe generatie** moet daarom precies één schema worden
hernoemd: het standaardschema, want dat draagt de generatie in zijn naam. De extra
schema's dragen die niet en houden hun naam. Welk schema dat is, zegt het platform
(`generate_database_name`), niet de dump: `pg_restore --list` sorteert schema's
ALFABETISCH, en het eerste pakken hernoemde het extra schema zodra dat alfabetisch
vooraan stond (`rapportage` < `v2`). Zie "Welk schema een database-restore hernoemt" in
`features/backup-system.md`.

## Waar het zit

| Onderdeel | Bestand |
|---|---|
| Configmodel (scope + schemas) | `opi/services/catalog/postgresql_database/config_model.py` |
| Gedeelde CNPG-velden | `opi/services/catalog/shared/postgres.py` |
| Plaatsing + schema-lezer | `opi/services/postgres_scope.py` |
| Naamgeving | `opi/utils/naming.py` (`generate_extra_database_schema`, `generate_schema_variable_name`) |
| Provisioning | `opi/manager/database_manager.py` |
| Kloon | `opi/connectors/postgres.py` (`clone_schema`) |
| Secret/variabelen | `opi/services/secrets.py` (`DatabaseSecret`) |
| UI | `opi/services/catalog/postgresql_database/{editables,visualizers}.py` + `config_form_section` |
| Save-validatie | `opi/forms/editables/validators.py` (`SchemaPostfixValidator`), `opi/forms/editables/enforcers.py` (`UniqueSchemaEnforcer`) |
| Projectbrede naamcontrole | `opi/services/catalog/postgresql_database/schema_names.py`, aan de haak `validate_project` |
