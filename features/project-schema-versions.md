# Eén schema per schemaversie

Een projectbestand declareert zijn `schema-version` en wordt gevalideerd tegen het schema
van díe versie. Een migratie levert een nieuwe schemaversie op; de oude blijft bestaan voor
bestanden die nog niet mee zijn. Daardoor kan een migratie afgerond worden: de oude vorm
verhuist naar het schema van de versie die hem droeg en verdwijnt uit het nieuwste schema.

- Nieuwste schema: `operations-manager/python/opi/schemas/project_v2.json`
- Oudere versies: `operations-manager/python/opi/schemas/project_legacy/v<versie>.json`
- Code: `opi/services/project_schema.py`, migratieketen in `opi/services/schema_migration.py`
- Tests: `operations-manager/python/tests/test_project_schema_versions.py`

## Waarom

Het projectschema was één bestand voor de hele 2.x-reeks, en de poort op een bestand
rechtstreeks uit git (`validate_declared_project_schema`) valideert **vóór** enige migratie. Dat laatste is een
beveiligingsmaatregel (zie hieronder), maar het had een gevolg dat niemand bedoeld had:
zolang er één bestand op schijf stond dat nog een oude vorm droeg, moest het schema die vorm
blijven accepteren. Een migratie kon dus wel geschreven worden, maar nooit afgesloten.

Gemeten op 6 augustus 2026 over de 47 productiebestanden, vóór deze wijziging:

| | aantal |
|---|---|
| bestanden met de root-`domains:` van vóór v2.5 | 30 |
| bestanden met het `config.keycloak`-restant van vóór v2.3 | 21 |
| bestanden die de rauwe schemavalidatie niet haalden | 22 |
| bestanden die ná migratie de validatie niet haalden | 0 |

Die 22 werden door de poort geweigerd en dus **niet verwerkt**, en dat werd nergens gemeld.
Bestanden herschrijven zichzelf namelijk pas bij verwerking (`project_manager` slaat op zodra
`was_migrated`), dus een project dat een half jaar met rust gelaten wordt blijft een half jaar oud.

Na deze wijziging: alle 47 valideren tegen hun eigen versie, en nog steeds alle 47 tegen het
nieuwste schema ná migratie.

## Het formaat: MAJOR.MINOR, geen getal

Een schemaversie is `MAJOR.MINOR` en wordt per deel vergeleken: **2.10 is nieuwer dan 2.9**. De
minor loopt dus door: na 2.9 komt 2.10 en daarna 2.11, niet 3.0. Een nieuwe major is voor een
echte breuk, niet voor de tiende kleine toevoeging.

Als getal zou dat niet werken: `2.10` is als float gelijk aan `2.1`, en dus kleiner dan `2.9`.
Daarom:

- `SchemaVersion` in `opi/services/project_schema.py` is het ene versietype. Het leest `2`, `2.9`,
  `"2.9"` en `"2.10"` als `(major, minor)` en vergelijkt daarop. `parse_schema_version` leest een
  waarde, `version_key` geeft de canonieke tekstvorm (`"2"`, `"2.9"`, `"2.10"`), en dat is ook de
  naam van het patchbestand.
- Een float wordt via zijn tekstvorm gelezen, zodat er geen verwarring kan ontstaan: de float
  `2.1` is altijd `(2, 1)`, en alleen de string `"2.10"` is `(2, 10)`.
- OPI schrijft een versie als **string** weg (`schema-version: "2.10"`), want als getal zou YAML
  er weer 2.1 van maken. Het schema accepteert allebei: bestaande bestanden met `2.9`, `2.2` of
  `2` blijven ongewijzigd geldig en worden niet herschreven om hun type. De eerstvolgende
  migratie van zo'n bestand zet het nieuwe versienummer, als string.
- Een met de hand getypte versie zonder aanhalingstekens, zoals `schema-version: 2.10`, is voor
  YAML het getal 2.1. `parse_schema_version` leest daarom de breedte die ruamel van het getal
  onthoudt, zodat het weer 2.10 is en niet 2.1. Zonder die stap zou de git-poort het bestand als
  2.1 doorlaten en de migratieketen er opnieuw overheen draaien. OPI schrijft de versie zelf
  altijd als string.

## Hoe het werkt

`project_v2.json` beschrijft alleen de **nieuwste** versie. Het draagt één annotatie die zegt
welke dat is:

```json
"x-zad-schema-version": "2.24"
```

Een oudere versie wordt samengesteld uit dat schema plus een keten van patches. Elke patch is
een [RFC 7386 JSON Merge Patch](https://www.rfc-editor.org/rfc/rfc7386) die van het schema van
de eerstvolgende versie dat van die versie maakt:

```
project_v2.json                 (2.24)
  + project_legacy/v2.23.json -> 2.23  (`backup.offsite`: 2.24 voegde de schakelaar toe voor offsite-kopie)
  + project_legacy/v2.22.json -> 2.22  (`sidecar-resources`: 2.23 voegde het veld toe)
  + project_legacy/v2.21.json -> 2.21  (`keys` in de vault-config: 2.22 haalde het veld weg)
  + project_legacy/v2.20.json -> 2.20  (leeg: 2.21 gaf de vault een vinkje per component zonder de vorm te versmallen)
  + project_legacy/v2.19.json -> 2.19  (`shutdown` op een deployment: 2.20 voegde het blok toe)
  + project_legacy/v2.18.json -> 2.18  (opslagvolume boven 2Gi op aanvraag: 2.19 voegde de plafondvelden toe)
  + project_legacy/v2.17.json -> 2.17  (`plain:` op vijf geheime velden: 2.18 laat alleen de versleutelde vormen toe)
  + project_legacy/v2.16.json -> 2.16  (`source-code`: 2.17 voegt het root-veld toe voor broncodelinks)
  + project_legacy/v2.15.json -> 2.15  (`clone-from.run`: 2.16 voegt het veld toe voor backup-restore)
  + project_legacy/v2.14.json -> 2.14  (component-`description`: 2.15 voegde het veld toe)
  + project_legacy/v2.13.json -> 2.13  (`accounts` in send-email: 2.14 haalt het blok weg)
  + project_legacy/v2.12.json -> 2.12  (`users[].role` in plaats van `users[].roles`: 2.13 maakte het een lijst)
  + project_legacy/v2.11.json -> 2.11  (`api-key` op root: 2.12 verhuisde het naar `users[...].service-account`)
  + project_legacy/v2.10.json -> 2.10  (geen `environment` op een deployment: 2.11 voegde hem toe)
  + project_legacy/v2.9.json  -> 2.9   (leeg: die migratie versmalde de vorm niet)
  + project_legacy/v2.8.json  -> 2.8   (registries op root)
  + project_legacy/v2.7.json  -> 2.7   (leeg: die migratie versmalde de vorm niet)
  + project_legacy/v2.6.json  -> 2.6   (webadresvelden op de deployment terug)
  + project_legacy/v2.5.json  -> 2.5   (root `invites:` terug)
  + project_legacy/v2.4.json  -> 2.4   (root `domains:` terug)
  + project_legacy/v2.3.json  -> 2.3   (leeg: die migratie versmalde de vorm niet)
  + project_legacy/v2.2.json  -> 2.2   (`config.keycloak` terug)
  + project_legacy/v2.1.json  -> 2.1   (`path` als string, `rewrite-path`, `paths`)
  + project_legacy/v2.json    -> 2     (component-`root: true`)
  + project_legacy/v1.json    -> 1     (`uses-services`, `storage`, v0 `publish-on-web`)
```

Een patch is daarmee de schemakant van precies één migratie. `null` als waarde verwijdert een
sleutel, wat nodig is als de nieuwere versie een vorm versmalde in plaats van hem toe te voegen
(zie `v2.1.json`, dat `"type": null` gebruikt om de array-only-eis van 2.2 los te maken voordat
hij hem verbreedt).

## De stamp volgt de versie, niet de wijziging

`migrate_to_latest` zet `schema-version` op de nieuwste versie zodra het bestand een oudere
versie draagt, ook als elke stap in de keten niets te doen had. De stamp zegt "dit bestand
voldoet aan versie X", niet "er is iets veranderd", en na de keten voldoet het bestand aan de
nieuwste versie. Vroeger werd hij alleen opgehoogd als een stap echt iets wijzigde; een
project zonder root-`registries` bleef zo op 2.7 staan, terwijl de 2.8- en 2.9-stap er al
overheen waren gegaan. Een ophoging telt als `was_migrated`, dus het bestand wordt bij die verwerking ook
teruggeschreven.

## Een migratie toevoegen

1. Voeg de migratiestap toe aan `MIGRATION_STEPS` in `opi/services/schema_migration.py` en de
   nieuwe versie aan `SCHEMA_VERSIONS`. De minor loopt door: na 2.9 komt `2.10`, daarna `2.11`.
   De keten hoeft niet aansluitend te zijn: claimt een ander plan hetzelfde nummer, dan neemt
   wie als tweede merget het volgende.
2. Pas `project_v2.json` aan naar de nieuwe vorm en zet `x-zad-schema-version` op de nieuwe versie,
   als string.
3. Voeg `opi/schemas/project_legacy/v<vorige versie>.json` toe met een patch die de oude vorm
   terugzet. Is er niets versmald, dan is een patch met alleen een `$comment` het juiste antwoord.

Vergeet je stap 3, dan **stopt het opstarten**: `check_schema_versions(SCHEMA_VERSIONS)` in
`opi/runtime/startup/startup.py` vergelijkt de keten met de schema's op schijf en weigert te booten als ze
niet overeenkomen — in beide richtingen (een migratie zonder schema, én een schema zonder migratie).
Zonder die controle zou het gevolg zijn dat bestanden die de nieuwe versie declareren stil door
de poort geweigerd worden, maanden later en zonder aanwijsbare oorzaak.

## De poort is een beveiligingsmaatregel

`validate_declared_project_schema` valideert **vóór** de migratie. Dat is bewust: een vijandig
bestand dat toevallig schoon migreert zou anders onder de identiteit van de operations manager
teruggeschreven worden naar `zad-projects` voordat de validatie het afkeurt.

Sinds RC-483 heeft deze poort geen aanroeper in de applicatie meer: `git_monitor` was de enige,
en die is weg (hij stond in elke overlay uit). De poort en de legacy-schema's blijven staan,
want ze weghalen is een besluit over de hele legacy-schemaketen en niet over het bewerken van
een project. Het staat op de PR van RC-483.

De versiedeclaratie komt uit hetzelfde onvertrouwde bestand als de rest, en wordt dus als invoer
behandeld:

- ontbrekende `schema-version` → weigeren
- een waarde die geen `MAJOR` of `MAJOR.MINOR` is (`"2.x"`, `true`, `-1`) → weigeren
- onbekende versie (99) → weigeren

Een getal (`2.9`) en de tekstvorm (`"2.9"`) zijn hier dezelfde versie: de tekstvorm is de vorm
waarin OPI zelf schrijft.

Er is geen terugval op "dan maar het nieuwste" (dan zou een oud bestand afgerekend worden op regels
die het nooit had) en geen op "dan maar het soepelste" (dan komt alles binnen door versie 1 te
declareren). Een oude versie is een ánder schema, geen slappere poort: de veiligheidsregels die er
altijd al waren — namespace-patronen, AGE-versleutelde velden, gesloten objecten — staan in elke
versie.

Een afkeur is nu een `ERROR` met de tekst "en NIET verwerkt". Vroeger was het een `WARNING`, met
als redenering dat een afkeur normale invoerafhandeling is. Dat is niet meer waar: elke versie die
een bestand mag declareren heeft een schema, dus een weigering betekent dat er echt iets stuk is.

## Bestanden die nooit verwerkt worden

Bewuste keuze: **er komt geen sweep die alle bestanden migreert.** Oude versies mogen blijven
bestaan, want hun schema bestaat.

- De schade die dit urgent maakte, was niet de oude vorm zelf maar dat 22 bestanden stil door de
  poort geweigerd werden. Dat is nu weg: ze valideren tegen hun eigen versie, en een afkeur is luid.
- Een bestand migreert vanzelf bij zijn eerstvolgende verwerking. Alles in één keer herschrijven
  betekent 30+ commits in `zad-projects` en de bijbehorende ArgoCD-beweging, zonder functionele winst.
- De prijs is één klein, bevroren patchbestand per migratie. Dat is een begrensde prijs, in
  tegenstelling tot de oude situatie waarin het *nieuwste* schema oneindig bleef groeien.

Wil je ooit een versie helemaal laten vallen, dan moet eerst vaststaan dat geen enkel bestand hem
nog declareert. Dat is meetbaar met de replay uit `features/upgrade-safety-test.md`
(`RIG_PROJECTS_DIR=<checkout> uv run pytest tests/test_upgrade_safety_replay.py`).

## Wat er niet verandert

`validate_project_schema(data)` zonder `schema_version` valideert nog steeds tegen het nieuwste
schema. Dat is wat elke schrijfroute wil: die valideert de **eindtoestand**, en die is gemigreerd.
Alleen `validate_declared_project_schema` kijkt naar de gedeclareerde versie, want alleen die
kijkt naar een bestand dat nog niet gemigreerd is.
