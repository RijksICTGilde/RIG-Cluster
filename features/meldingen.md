# Meldingen: de bel in de kopbalk en het postvak per lid

## Wat het is

Een lid van een project ziet wat er in dat project is gebeurd zonder de audit te hoeven
doorzoeken. De bel in de kopbalk toont het aantal ongelezen meldingen; `/meldingen` toont
ze als lijst. Openen zet een melding op gelezen en brengt je naar het onderwerp: de
voortgang van de mislukte taak, of de projectpagina van het besluit.

De meldingen komen uit dezelfde gebeurtenissentabel als de audit
(`notification_events`). De audit schrijft elke handeling en weigering; dit postvak
schrijft alleen de vier soorten die een lid moet weten, en legt per ontvanger een eigen
rij vast in `notification_deliveries`. Zo heeft iedereen zijn eigen gelezen-stand en kan
hetzelfde feit nooit dubbel bij dezelfde persoon staan.

## Wie krijgt wat

Ontvangers zijn de menselijke leden van het project op het moment van schrijven. Bij een
goedkeuringsbesluit krijgt de beslisser zelf geen melding. Een serviceaccount krijgt geen
postvak.

| gebeurtenis | wanneer | categorie | ernst |
|---|---|---|---|
| `nl.rig.zad.approval.approved.v1` | een aanvraag is goedgekeurd | `aanvraag-besloten` | `informational` |
| `nl.rig.zad.approval.denied.v1` | een aanvraag is afgewezen | `aanvraag-besloten` | `actionable` |
| `nl.rig.zad.rollout.failed.v1` | een uitroltaak is mislukt | `uitrol` | `outage` |
| `nl.rig.zad.backup.failed.v1` | een back-uptaak is mislukt | `gegevens` | `outage` |

Een mislukte taak wordt in dezelfde transactie vastgelegd als de taak zelf op `failed`
gaat. Lukt dat schrijven niet, dan blijft de taak `failed` en telt de teller
`opi_notification_write_failures_total` op. Een besluit wordt na het opslaan van het
projectbestand vastgelegd, in een eigen transactie, en laat de beslissing nooit mislukken.

De samenvatting is Nederlands en bevat geen e-mailadres en geen fouttekst.

## De bel en de pagina

- De bel staat in de kopbalk van elke pagina, vlak voor het accountmenu, en laadt alleen
  het aantal via `/meldingen/teller`. `static/js/meldingen-teller.js` ververst dat elke
  minuut zolang het tabblad zichtbaar is, en meteen bij terugkeer.
- `/meldingen` toont de meldingen van de projecten waar je nu lid van bent, nieuwste
  eerst, met "Oudere meldingen" als er meer zijn. Verlaat je een project, dan verdwijnen
  zijn meldingen uit je lijst en uit je teller.
- "Alles gelezen" markeert je ongelezen meldingen in een keer.

## API

Naast de webpagina zijn er endpoints onder `/api/v2` met dezelfde gegevens:

| endpoint | credential | wat |
|---|---|---|
| `GET /api/v2/notifications` | persoonlijke bearer-token | je eigen postvak |
| `GET /api/v2/notifications/unread-count` | persoonlijke bearer-token | het aantal voor de bel |
| `POST /api/v2/notifications/read` | persoonlijke bearer-token | markeer opgegeven of alle meldingen gelezen |
| `GET /api/v2/projects/{project}/notifications` | projecttoken | de gebeurtenissen van het project; een mens ziet zijn gelezen-stand, een serviceaccount `read: null` |
| `POST /api/v2/projects/{project}/notifications/read` | projecttoken van een mens | markeer je eigen meldingen van dat project gelezen |

`before` bladert naar oudere rijen, `since` volgt nieuwere en antwoordt oudste eerst. Op je
eigen postvak beperkt `unread=true` tot ongelezen. De API zet `Cache-Control: no-store`.
Een cursor bevat een `+` uit de tijdzone, dus URL-encode hem als je hem in de
querystring terugstuurt (`%2B`); anders leest de server hem als een spatie en valt hij weg.

Een pagina eigen meldingen met een bearer-token (nieuwste eerst):

```
GET /api/v2/notifications?limit=2
{
  "notifications": [
    {"id": "…", "type": "nl.rig.zad.rollout.failed.v1", "category": "uitrol",
     "severity": "outage", "time": "2026-12-15T20:01:00+00:00", "project": "demo",
     "deployment": "live", "summary": "demo/live: uitrol mislukt",
     "link": "/projects/progress/…", "read": false},
    {"id": "…", "type": "nl.rig.zad.approval.approved.v1", "category": "aanvraag-besloten",
     "severity": "informational", "time": "2026-12-15T19:40:00+00:00", "project": "demo",
     "deployment": null, "summary": "demo: eigen-domein goedgekeurd",
     "link": "/projects/demo/details", "read": true}
  ],
  "next_before": "2026-12-15T19:40:00+00:00_…",
  "next_since": "2026-12-15T20:01:00+00:00_…"
}
```

`next_before` zet je in de volgende vraag als `before` om verder terug te bladeren; is er
niets ouder, dan is hij `null`. `next_since` is de nieuwste rij van de pagina, om van daar
verder te volgen met `since`. Bij een `since`-vraag antwoordt de lijst oudste eerst en
draaien de twee cursors om.

Markeren: `POST /api/v2/notifications/read` met `{"ids": ["…"]}` of `{"all": true}`
antwoordt `{"marked": <aantal>}`. De projectroute antwoordt in dezelfde vorm; bij een
serviceaccount is `read` voor elke rij `null`.

## Bewaartermijn

De vier soorten leven een jaar in `notification_events`; hun actor wordt na 90 dagen
leeggemaakt. Een gelezen melding verdwijnt 90 dagen na het lezen, een ongelezen melding
blijft zolang de gebeurtenis bestaat. De dagelijkse retentieronde van de audit
(`AuditRetentionScheduler`) draait deze ronde mee. Verwijder je een gebruiker, dan gaan
zijn meldingen in dezelfde transactie mee.

## Configuratie en afhankelijkheden

Geen eigen instellingen: de retentie gebruikt dezelfde nachtelijke ronde als de audit.
Nodig zijn migratie 017 (`notification_deliveries`), de NLDD-componenten (de bel met
`nldd-icon-button` en `nldd-badge`, de pagina met `nldd-table`, `nldd-tag` en
`nldd-banner`), en htmx (al geladen door de schil).

## Wat uitgesteld is

Deze versie is een postvak per persoon en een lees-API. Nog niet gebouwd:

- **Kanalen:** geen e-mail, geen Mattermost. De tabel `notification_channel_deliveries`
  (de outbox daarvoor) komt pas als een kanaal meedoet.
- **Voorkeuren:** geen scherm om per persoon of per soort in te stellen; iedereen krijgt
  de vier soorten van zijn projecten.
- **Archief en dedup-venster:** de ontvangerrij heeft nog geen `archived_at`,
  `occurrences`, `last_seen_at` en geen kopie van `dedup_key`; `dedup_key` staat op de
  gebeurtenis.
- **Beheerderspostvak:** een platformbeheerder krijgt niet de meldingen van alle projecten;
  `/beheer` volgt later. Hij krijgt alleen wat binnen zijn eigen lidmaatschappen valt.
- **Filters en menu-item:** de bel is de enige ingang; de pagina heeft geen filters.
- **Een uitgebleven geplande back-up:** een back-up die had moeten lopen maar niet liep,
  meldt nog niets (`_log_overdue_backups` blijft loggen).

Elk van deze punten is later een additieve migratie of een eigen scherm, zonder herbouw van
de bestaande tabellen.

## Tests

- `tests/test_notifications.py`: schrijvers, ontvangers, leesacties, cursors en retentie.
- `tests/test_notifications_api.py`: het persoonlijke postvak, de projectfeed, de cursors en
  de weigering van een serviceaccount.
- `tests/test_notifications_web.py`: de bel, het fragment, openen met de guard op de
  bestemming (een pad op deze site, geen andere host) en de CSRF-weigering.
- `tests/test_migration_017_notification_deliveries.py`: op en neer van de migratie.
- `tests/test_actions.py` en `tests/test_rolmatrix_tegen_het_ontwerp.py`: de vier nieuwe
  acties, hun routes en hun rechten in de rolmatrix; `tests/test_authz_opstartcontroles.py`
  controleert bij de start dat elke route een action met een regel heeft.
- `tests/e2e/test_sandbox_notifications.py`: een beslist goedkeuringsverzoek landt als
  gebeurtenis op de sandbox, de projectfeed levert `read: null` voor een serviceaccount, de
  pagina rendert uit de NLDD-template, en de bel laadt zijn telling bij het openen en
  ververst bij terugkeer naar het tabblad.
