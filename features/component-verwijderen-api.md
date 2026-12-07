# Een component verwijderen via de API

> Het geheel van de verwijderpaden, met de invarianten en de gevallen van oktober 2026, staat in [`features/futures/verwijderpaden-in-kaart.md`](futures/verwijderpaden-in-kaart.md).

Een component kan via de REST-API weer weg. `DELETE` op hetzelfde pad waar `PATCH` al
zat:

```
DELETE /api/v2/projects/{project}/components/{component}
```

## Waarom dit er niet al was

De route ontbrak; de rest lag er al. De zad-cli meldde dat zo:

```
Error: This platform has no way to delete a component, so 'web' was left alone.
  why: The API offers only PATCH on /v2/projects/{project}/components/{component}.
```

Die melding klopt niet meer.

## Wat er gebeurt met een component dat in gebruik is

Een component kan door meerdere deployments gedeployd worden en door andere componenten
als afhankelijkheid genoemd worden (`uses-components`). Dezelfde afweging als bij het
verwijderen van een bijlage (RC-52), en dezelfde uitkomst:

| situatie | antwoord |
|---|---|
| niets verwijst ernaar | 202, de taak verwijdert het |
| iets verwijst ernaar | **409** met `used_by`: elke plek bij naam |
| iets verwijst ernaar, `confirm_in_use=true` | 202; de verwijzingen gaan in dezelfde opslag mee |
| het webadres van een deployment is eromheen gebouwd | **409**, ook mét `confirm_in_use` |
| het component bestaat niet | **404** |

```bash
# weigert, en zegt waar
curl -X DELETE -H "X-API-Key: $KEY" \
  https://zad.example/api/v2/projects/demo/components/web
# 409
# {"detail": {"detail": "Component 'web' is in gebruik door: deployment 'staging'. Set
#             confirm_in_use=true to remove those references along with it.",
#             "used_by": [{"deployment": "staging", "component": null,
#                          "kind": "deployment", "label": "deployment 'staging'"}]}}

# met de bevestiging: het component en de verwijzingen gaan samen weg
curl -X DELETE -H "X-API-Key: $KEY" \
  "https://zad.example/api/v2/projects/demo/components/web?confirm_in_use=true"
# 202 {"task_id": "..."}
```

`confirm_in_use` is genoemd naar wat de aanroeper *verklaart*, niet naar wat het
overrulet: dat hij de lijst uit de 409 gezien heeft. Het opruimen is één opslag, nooit
twee die half kunnen slagen. Een verwijzing naar een component dat niet meer bestaat
maakt het projectbestand ongeldig.

### De ene uitzondering

Een component waar het webadres van een deployment omheen gebouwd is (`root-component` of
`expose-component-on-bare-domain`) wordt ook mét bevestiging geweigerd. Die verwijzing
weghalen zonder te beslissen hoe de site dan wél bediend wordt, is geen beslissing die een
verwijderactie mag nemen. Wijzig eerst het webadres daar. Dit is precies de regel die een
publish-on-web-certificaat bij bijlagen krijgt.

## Uitrol

Sinds RC-530 gaat het verwijderen door de editables-engine: het projectbestand wordt al
in het verzoek aangepast, en de taak is alleen de uitrol (`rollout_project`). Het antwoord
is altijd 202 met een taak-id. `rollout=false` wordt met 422 geweigerd: verwijderen hoort
altijd de cluster te bereiken, en zonder uitrol zou het component nog draaien.

## Resultaat van de taak

Poll `/api/tasks/{task_id}`:

```json
{
  "status": "completed",
  "message": "Component 'web' succesvol verwijderd",
  "project": "demo",
  "component": "web",
  "uncoupled_from": [{"deployment": "staging", "component": null,
                      "kind": "deployment", "label": "deployment 'staging'"}],
  "processing": {"status": "completed"}
}
```

`uncoupled_from` is leeg tenzij `confirm_in_use` nodig was: dan staat er wat er mee
veranderd is.

## In het portaal

Het bevestigingsvenster noemt de deployments en componenten die meeveranderen, en post
daarna mét de bevestiging: de gebruiker heeft de lijst immers gezien. Voor een component
waar een webadres omheen gebouwd is toont het venster de reden en geen knop, zoals het dat
voor een bijlage in gebruik al deed.

## Dezelfde regel in de componentenmodal

Een component uit de lijst halen in de modal "Components beheren" loopt sinds RC-378 door
dezelfde functie, `remove_component`. Het opslaan haalt dus ook daar elke verwijzing in
een deployment en elke `uses-components`-vermelding mee weg. Daarvoor bleven die staan en
ketste het opslaan af op `Invalid component references in deployment`, waardoor een
component dat in een deployment zat via de UI niet te verwijderen was.

Het item uit de lijst halen is daar de bevestiging, net als de verwijderknop op de
componentkaart: de modal slaat op met `confirm_in_use`. De ene uitzondering hieronder
geldt ook daar, en de weigering komt in de modal terug als melding bij het opslaan. Staat
het component op productie, dan vraagt de opslag bovendien een verse OTP
(`save_requires_step_up`).

## Waar het staat

| | |
|---|---|
| route | `opi/api/v2/router.py`: `delete_component_v2` |
| de verwijderregel | `remove_component` in `opi/services/project_file_handler.py` |
| editables | `opi/forms/editables/component.py` |
| engine + opslaan | editables-engine + `update_project` in `opi/manager/project/update.py` |
| de wandeling | `component_usage_sites` / `remove_component_references` in `opi/services/project_file_handler.py` |
| dezelfde regel in de modal | `_apply_component_removals` in `opi/forms/wizard/save.py` |
| welke rij de modal weghaalt | `reeksrij-sleutel-in-de-inzending.md` |
| taak | `rollout_project` in `opi/runtime/tasks/task_handlers_rollout.py` |
| bevestigingsvenster | `opi/web/project_actions.py` |
