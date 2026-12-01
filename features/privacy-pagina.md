# De privacyverklaring in het portaal

`PRIVACY.md` uit de root van de repo staat als pagina op `/privacy`, met een link "Privacy" in de zijbalk direct onder "Beveiligingsbeleid".

## Wat het doet

- De pagina vertelt gebruikers welke persoonsgegevens ZAD vastlegt, waarom, en hoe lang. Wie zelf een applicatie op ZAD bouwt, leest er dat hij zelf verantwoordelijk is voor de AVG in die applicatie.
- De pagina is publiek, zonder inloggen: je hoort te kunnen lezen wat er wordt vastgelegd voordat je inlogt.
- De omzetting naar HTML is dezelfde als die van het beveiligingsbeleid (`opi/web/security_policy.py`, zie `beveiligingsbeleid-pagina.md`).

## Bewaartermijnen bijhouden

De termijnen in `PRIVACY.md` volgen uit de code en de infrastructuur. Verander je er een, pas dan ook de pagina aan:

| Termijn | Bron |
|---|---|
| Audit log: na 90 dagen zonder e-mailadres en IP-adres, na 1 jaar verwijderd | `opi/services/audit.py` (`PSEUDONYMIZE_AFTER`, `DELETE_AFTER`) |
| Keycloak login-events: 90 dagen | `eventsExpiration` in `opi/configs/keycloak/*.yaml` |
| Sessie: maximaal 12 uur | `SESSION_ABSOLUTE_MAX_SECONDS` in `opi/core/config.py` |
| Taken: 90 dagen | `TASK_WORKER_HEADER_RETENTION_DAYS` in `opi/core/config.py` |
| Logs: een half jaar | ODCN Platform (Loki), buiten deze repo |
| Platformback-ups: 6 maanden, uiterlijk 13 maanden in de opslag | `platform-backup-cronjob.yaml`, zie `platformdatabase-back-up.md` |
| Projectback-ups: tot 12 maanden, handmatige blijven staan | `BACKUP_RETENTION_*` in `opi/core/config.py`, zie `backup-system.md` |

## Configuratie

Geen. De Dockerfile kopieert `PRIVACY.md` naast `SECURITY.md` naar `/app`; `.dockerignore` maakt voor beide een uitzondering.

## Tests

`operations-manager/python/tests/test_privacy_page.py`.
