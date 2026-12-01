# Een applicatie uitzetten en weer aanzetten

## Wat het is

Een deployment bewust offline zetten, bijvoorbeeld omdat er een kwetsbaarheid in zit, en
later weer aanzetten. Alle componenten gaan naar `replicas: 0` en blijven daar. Er is
precies een weg terug: de knop **Aanzetten**.

Dat is het verschil met de twee andere manieren waarop een deployment niets draait:

| | Wie zet het | Bereik | Wat het weer opheft |
|---|---|---|---|
| `shutdown` | een mens | de hele deployment | alleen "Aanzetten" |
| `disabled` | het platform zelf (OOM, image-pull, crash loop) | een component | de eerstvolgende uitrol, een image-wijziging, de tuner |
| `sleep` | de slaapstand-sweeper, of de knop | de hele deployment | het eerste bezoek, een uitrol, de wekker |

## Gebruik

Op de deploymentpagina, in het blok **Acties**:

- **Uitzetten** opent een dialoog die om een reden vraagt. De reden is verplicht, maximaal
  500 tekens, en komt op de deploymentpagina te staan.
- **Aanzetten** staat er in plaats daarvan zodra de deployment uit staat, met een
  bevestiging.

Beide knoppen vragen hetzelfde recht, `deployment.write`: er is geen apart
beheerdersniveau, dus wie de deployment mag wijzigen kan hem uit en aan zetten.

Via de API:

```bash
curl -X POST -H "X-API-Key: $KEY" -H 'Content-Type: application/json' \
  -d '{"reason": "Kwetsbaarheid in de huidige image"}' \
  https://zad.rijksapps.nl/api/v2/projects/mijn-project/deployments/productie/:shut-down

curl -X POST -H "X-API-Key: $KEY" \
  https://zad.rijksapps.nl/api/v2/projects/mijn-project/deployments/productie/:start
```

Beide zijn asynchroon: je krijgt een task-id terug en polt `/api/tasks/{task_id}`. De
projectsleutel werkt alleen voor het eigen project. Een tweede keer uitzetten is een
no-op: de eerste reden en degene die het deed blijven staan.

In het projectbestand (en dus ook in de YAML-editor) is het dit blok:

```yaml
deployments:
  - name: productie
    shutdown:
      reason: Kwetsbaarheid in de huidige image
      by: beheerder@rijksoverheid.nl
      at: '2026-11-25T09:00:00+00:00'
```

`by` en `at` zet de server; alleen `reason` komt van de aanroeper. Het blok weghalen zet de
deployment weer aan, net als de knop.

## Wat uitgezet betekent

- Alle componenten van de deployment renderen op `replicas: 0`, ongeacht `disabled` en de
  slaapstand.
- Er komt geen wekker, ook niet als de slaapstand er een zou geven. Wekken wordt geweigerd:
  de API antwoordt 409, en de slaapstand-sweeper laat de deployment met rust.
- De slaapknoppen verdwijnen uit het actiesblok; "Aanzetten" staat er in de plaats.
- Een rollout, een image-update, een upsert en een heruitrol laten het blok staan. Nieuwe
  inhoud wordt wel weggeschreven, maar draait niet.
- Een job start niet: `Deployment '<naam>' staat uit`.
- Een kloon (de PR-preview van deze deployment) erft de uitschakeling. `shutdown` is
  daarom bewust geen `deployment_runtime_keys`-sleutel: anders zet zo'n preview dezelfde
  code weer online.

**Wat blijft staan:** databases, opslag, secrets, Keycloak en de Route. Uitzetten is
omkeerbaar zonder dataverlies.

## Wat de bezoeker ziet

Achter de Service van de web-component komt een pod met een vaste pagina en **HTTP 503**:
"<deployment> staat uit", met de mededeling dat de gegevens bewaard blijven. Er staat geen
knop op en de pagina doet geen enkele aanroep naar OPI.

Dat is hetzelfde image als de slaapstandwekker (`images/zad-waker/`), in een eigen modus:
`ZAD_WAKE_MODE=disabled`. Die modus heeft geen token nodig, polt niets en wekt niets. Een
deployment zonder web-component krijgt alleen de nul replicas.

Een wijziging in dat image is een eigen uitrolstap (`task publish-waker`), zie
`features/sleep-mode.md`.

## Wat de portal laat zien

Een uitgezette deployment meldt via `UIEvent.DEPLOYMENT_STATE` een feit met de badge
**Uitgezet** en de reden erbij. Dat feit zegt `expects_no_application_pods=True`, dus
afwezige pods zijn de bedoeling en geen storing.

In de dashboardbanner en de projecthealth telt uitgezet als `Disabled`, net als een
deployment waarvan alle componenten uit staan: niet gezond, maar ook niet degraded. In de
v2 API wordt de status `Disabled` in plaats van `Healthy`; elke echt waargenomen uitkomst
(`Degraded`, `OutOfSync`, ...) blijft staan. De gedeelde definitie daarvoor is
`stays_switched_off` in `opi/services/deployment_state.py`.

## Afhankelijkheden

- `opi/services/catalog/deployment_shutdown/` - de systeemdienst: de toestand, de
  overgangen, de taak, de pod, de knoppen en de webroutes
- `opi/api/v2/router.py` - `:shut-down` en `:start`
- `opi/manager/project/manifests/application.py` - de nul replicas en de uitgezet-pod
- `images/zad-waker/` - `ZAD_WAKE_MODE=disabled`
- `opi/schemas/project_v2.json` - het `shutdown`-blok (schema 2.20)
- `tests/golden/pipeline/uitgezet/` - de gerenderde uitkomst

## Zie ook

- `features/sleep-mode.md` - de slaapstand, die juist vanzelf terugkomt
- `features/uitgeschakeld-is-niet-gezond.md` - `disabled` per component, automatisch
- `features/deployment-state-and-health.md` - het haakpunt en de badge-regels
