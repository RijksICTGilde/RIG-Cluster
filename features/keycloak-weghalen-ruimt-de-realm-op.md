# Keycloak weghalen ruimt de realm op

## Wat het is

Haal je de dienst `keycloak` weg uit een project, dan verwijdert OPI bij het verwerken van
die wijziging ook de realm van het project in Keycloak, de admin-user van dat realm in de
master-realm en de platform-client in de RIG Platform-realm. Er wordt niets gemarkeerd en
niets uitgesteld: na de verwerking is het realm weg, met alle gebruikers, rollen en
sessies erin, en dat is niet terug te halen.

## Wanneer het gebeurt

Het realm is er een per project per cluster, en OPI ruimt alleen op het cluster op dat het
zelf beheert (`CLUSTER_MANAGER`).

| Wijziging | Wat er gebeurt |
|---|---|
| Keycloak weg bij het hele project | de clients van de deployments, en daarna realm, admin-user en platform-client |
| Keycloak weg bij een van twee deployments | alleen de clients van die deployment; de andere deployment houdt het realm |
| De laatste deployment die Keycloak gebruikte wordt helemaal verwijderd | de clients van die deployment, en daarna realm, admin-user en platform-client |
| Keycloak ongewijzigd | niets |
| Dezelfde wijziging nog een keer verwerkt | niets nieuws; een realm, admin-user of client die al weg is levert geen fout op |
| De vorige versie van het projectbestand is niet te lezen | niets |

De vergelijking van de vorige en de nieuwe versie van het projectbestand is de enige
aanleiding: de vorige moet Keycloak hebben gebruikt op dit cluster en de nieuwe niet. Dat
geldt ook als de deployment zijn dienst niet uitvinkte maar zelf uit het projectbestand
verdween. Een leesfout of een ontbrekend bestand is nooit een reden om op te ruimen.

## Weer aanzetten

Zet je Keycloak later weer aan, dan maakt OPI een nieuw realm, een nieuwe admin-user en een
nieuw `realms`-entry in het projectbestand aan, zonder handstap. Het realm is dan leeg: de
gebruikers en rollen van het vorige realm zijn weg.

Mislukt het opruimen half (het realm weg, de admin-user niet), dan weigert OPI bij het
opnieuw aanzetten om een realm te maken waarvan het wachtwoord van de admin-user niet meer
te herleiden is. Die weigering noemt de handstap die het oplost.

## Waar het zit

| Onderdeel | Plek |
|---|---|
| Detectie van een weggehaalde dienst | `DeleteProjectManager.cleanup_removed_services_from_yaml_change` |
| De vraag of het realm nog in gebruik is | `DeleteProjectManager._cleanup_project_realm_if_keycloak_unused` |
| Het opruimen zelf, gedeeld met projectverwijdering | `DeleteProjectManager.cleanup_project_keycloak_realm_for_cluster` |
| De naamgrendel op realm en admin-user | `DeleteProjectManager._cleanup_project_keycloak_realm` |
| Het realm-entry van dit cluster in het projectbestand | `find_realm_entry_for_cluster` in `opi/manager/keycloak_manager.py` |

De credentials komen uit de VORIGE versie van het projectbestand, want in de nieuwe is het
hele `services[keycloak]`-blok weg. Is dat entry er niet (meer), dan vallen realm- en
gebruikersnaam terug op `generate_project_realm_name` en `generate_project_admin_username`,
en gebeurt er alleen iets als het realm er echt staat. Een entry dat een ander realm noemt
dan bij dit project en dit cluster hoort, wordt geweigerd en gelogd.

## Achtergrond

Op funda-xeq (24 november 2026, kaartje #473) haalde een gebruiker Keycloak weg. Het hele
`services[keycloak]`-blok verdween uit het projectbestand, inclusief de versleutelde
credentials van de realm-admin, terwijl realm en master-user in Keycloak bleven staan. Een
uur later Keycloak weer aanzetten liep tegen de weigering aan, en herstel was een handstap:
het realm-entry terugzetten uit de git-historie.

## Meten

De groep `keycloak_live` meet dit tegen een echte Keycloak:
`task test-keycloak` (test `test_removing_the_keycloak_service_removes_the_realm_and_its_admin`
in `tests/integration/test_keycloak_scenarios.py`). De unittests staan in
`tests/test_keycloak_service_removal_realm.py`.
