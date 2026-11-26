# Job uitvoeren op een deployment

Een job is een eenmalige pod op een deployment: een image met een commando, een keer
uitgevoerd in de namespace van het project. Het klassieke gebruik is een databasemigratie
(`alembic upgrade head`), maar de actie staat op elke deployment, ook op een zonder
database.

## Hoe je het gebruikt

1. Open een project, kies een deployment en ga naar het blok **Acties**.
2. Klik **Job uitvoeren**. De dialoog vraagt een **image** (verplicht) en een **commando**
   (optioneel; leeg laten betekent het standaardcommando van de image).
3. Na het starten polt de dialoog de toestand: `wordt gestart` naar `draait` naar
   `voltooid` of `mislukt`. **Logs bekijken** opent de bestaande logviewer op de pod.
4. **Nu stoppen** ruimt een draaiende job meteen op, **Opruimen** een afgeronde. Gebeurt
   dat niet, dan ruimt de reaper de pod op als zijn TTL verlopen is.

Per deployment draait er een job tegelijk. Een image uit de registry-organisatie van een
ander project wordt geweigerd.

## Wie het mag

Het recht is `job.run` (`opi/core/authz/rules.py`): `developer` buiten productie, `ops` op
productie. De knop staat in het actiesblok van de deploymentpagina, dat als geheel achter
`deployment.write` zit; daarbinnen weegt de knop `job.run` op de deployment die de pagina
toont. Een `viewer` ziet de knop niet, en opent hij de dialoog alsnog, dan toont die een
uitleg in plaats van het startformulier. De statusroutes zijn `service.read`: meekijken mag
elk projectlid. Zie `features/rollen-voor-operationele-handelingen.md`.

## De databaseverbinding

`JobManager.provision` leest het databasesecret van de deployment. Is er een, dan krijgt de
pod dat secret als `envFrom` mee (`manifests/job-pod.yaml.jinja`) en kan de job dus
migreren. Heeft de deployment geen database, dan draait dezelfde pod zonder die variabelen.

De pod draagt het label `deployment` van de doel-deployment en
`network-policy: allow-db-access`, zodat de bestaande tenant-NetworkPolicy zijn verkeer
naar PostgreSQL al toestaat; er komt geen nieuwe netwerkregel bij.

## Configuratie

| Instelling | Standaard | Wat het doet |
|---|---|---|
| `JOB_ENABLED` | `true` | Staat dit uit, dan is er geen knop en weigert het starten. |
| `JOB_TTL_SECONDS` | `3600` | Maximale levensduur. De pod blijft tot dan staan zodat de logs leesbaar blijven, en `activeDeadlineSeconds` stopt hem ook als de reaper plat ligt. |

## Waar het zit

| Onderdeel | Plek |
|---|---|
| Routes en dialoog | `opi/web/router_jobs.py`, `opi/templates_lotc/bg/_job-modal.html.j2` |
| De knop | `opi/templates_lotc/bg/_deployment-actions.html.j2` |
| Het werk | `opi/manager/job_manager.py`, `manifests/job-pod.yaml.jinja` |
| Historie en opruimen | `opi/services/runs_service.py`, `opi/runtime/periodic/db_console_reaper.py` |

De routes hangen op de web-router zelf en niet op een dienst: elke deployment heeft deze
actie. De databaseconsole is wel van de PostgreSQL-diensten
(`features/database-console.md`), want die bestaat alleen bij een database.

Op een deployment die bewust uit staat (`features/applicatie-uitzetten.md`) start geen job:
`JobManager.begin` weigert met "Deployment '<naam>' staat uit". Een job voert code uit in de
namespace van de deployment, met de credentials die daar staan, en dat is precies wat
uitzetten tegenhoudt.
