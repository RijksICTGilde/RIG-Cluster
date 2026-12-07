# Eén weg waarlangs een wizard met velden omgaat

## Wat het is

Een flow mag precies die paden in het projectbestand schrijven die zijn eigen
editables noemen. Alles daarbuiten wordt niet aangeraakt - niet overschreven, niet
hersteld, niet "behouden": het komt gewoon niet langs. Dat heet hier de
**schrijfverzameling** van een flow, en hij wordt afgeleid, niet onderhouden.

Twee dingen maken dat mogelijk:

1. **De flow verklaart waar hij schrijft.** `FormFlow.target` zegt welk lijstitem
   een flow bewerkt (`FlowTarget("components", 3)`), in plaats van dat de index uit
   de tekst van de `flow_id` wordt teruggerekend.
2. **De editables verklaren welke velden dat zijn.** Elke `Editable` draagt al een
   `yaml_path`. De verzameling paden van de actieve secties ís daarmee de
   schrijfverzameling.

## Waarom

De opslag keek niet naar de editables. Hij nam alles mee wat in de wizard-sessie
zat en zocht achteraf uit wat er weer af moest. Daar zijn vier lekken door
ontstaan, elk apart gevonden en apart gedicht: een leeggemaakt veld dat terugkwam,
elke serviceconfig-wijziging op projectniveau die verdween, een tweede
serviceconfig-wijziging die verdween, en versleutelde waarden die hun blokopmaak
verloren. De velden een voor een benoemen houdt geen stand; default-deny vanuit de
flow zelf wel.

## Hoe het werkt

`opi/forms/editables/engine.py` is de hele weg van "gebruiker drukt op opslaan" naar
"dit gaat naar schijf", en sinds RC-530 ook die van een API-body. Geen I/O: de router
leest uit git en schrijft terug, de samenvoeging zelf is op gewone dicts te testen.
`opi/forms/wizard/save.py` is nog de portaalkant ervan: hij zet een `FormFlow` plus een
`WizardState` om in de `EditFlow` en `EditContext` die de engine neemt.

```
apply_edit(existing_data, submission, flow=EditFlow(...), context=EditContext(...))
  |
  +-- versleutelde waarden terug, platform-velden terug, verborgen leden terug
  +-- nieuw lijstitem?  -> in zijn geheel toevoegen (er was nog niets te beschermen)
  +-- schrijfverzameling ophalen: flow.write_paths  (flow_write_paths op de editables)
  +-- alleen die paden schrijven: apply_write_paths(...)
  +-- grafstenen weg, post_merge-haken, afgeleide waarden, PRE_SAVE-haken
  +-- transients strippen, AGE-waarden als blok, resultaat terug
```

Twee vlaggen op de `EditFlow` zeggen wat een ingang zelf bezit:

- **`owns_users`** (afgeleid uit de verklaarde paden): de ledenlijst mag in zijn geheel
  worden herschreven. Een flow die `users` niet verklaart schrijft hem nooit: draagt zijn
  submissie de sleutel `users` toch, en wijkt die af van het bestand, dan weigert
  `guard_member_list`. Draagt de submissie `users` niet, dan wijzigt hij geen lid, ongeacht
  wat er in het bestand staat; een API-ingang stuurt alleen de velden die hij schrijft.
- **`writes_hidden_members`**: deze ingang schrijft de verborgen ledenvelden zelf (de
  service accounts en de tokenhashes), dus `restore_hidden_members` blijft achterwege; die
  zou de wijziging precies ongedaan maken. Alleen de leden- en tokeningang zet hem aan; een
  formulier dat die velden niet draagt krijgt de restore wel, want anders gooit het ze weg.

### De schrijfverzameling (`opi/forms/wizard/write_set.py`)

| Regel | Betekenis |
|---|---|
| Pad per editable | `yaml_path`, inclusief kinderen van groepen en sequences (`walk_editables`) |
| Afgekapt bij de eerste `[*]` | `components[*]/name` schrijft de hele lijst `components` |
| Genest pad valt weg | Staat een pad al binnen een ander pad, dan schrijft de buitenste het al |
| Ondiep eerst | De lijst wordt geschreven voordat een veld erbinnen wordt gezet |

Bij het schrijven zijn er drie gevallen per pad:

- **Waarde aanwezig** in de ingestuurde data: schrijven.
- **Grafsteen** (`CLEARED_FIELD`): de gebruiker heeft het veld leeggemaakt, dus
  wissen. Een grafsteen blijft nodig - een ontbrekende sleutel kan een verwijdering
  niet uitdrukken.
- **Afwezig terwijl een container erboven wél is ingestuurd**: ook leeggemaakt, dus
  wissen. Zonder dat onderscheid komt een gewiste waarde bij de volgende opslag
  terug.

Wat níét wordt gewist: een top-level sleutel die de flow deze keer niet draagt (een
flow die geen `services` meebrengt mag de services van het project niet laten
vallen), en een service-pad zonder subpad (dat zou de hele dienst deselecteren, een
andere beslissing dan het legen van één configveld).

### Geheimen die de sessie niet mag dragen (`opi/forms/wizard/secrets.py`)

De wizardsessie staat als JSON op schijf. Elke versleutelde waarde die geen editable
van de flow kan bereiken wordt daarom bij het openen vervangen door een plaatshouder
(`redact_unreachable_secrets`) en bij het opslaan teruggezet uit het projectbestand
zoals dat net uit git is gelezen (`restore_redacted_secrets`). Een plaatshouder komt
zo nooit in het projectbestand, en een geheim dat niemand bewerkt gaat er ongewijzigd
weer in - byte voor byte hetzelfde AGE-blok.

Twee regels horen daarbij:

- **Beide kanten moeten een dienst hetzelfde spellen.** Het herstellen loopt de twee
  structuren sleutel voor sleutel langs. De editables schrijven de oude vorm met de
  naam als sleutel (`{keycloak: {config: ...}}`), het opgeslagen bestand draagt het
  uniforme record (`{name: keycloak, config: ...}`). Tegen elkaar gelegd sluit onder
  een serviceconfig niets meer aan en valt elk geredigeerd geheim daar weg in plaats
  van terug te komen - zo verdween het realm-wachtwoord van Keycloak, en het
  optionele `totp_secret` ernaast in stilte. `apply_modal_edit` normaliseert de
  ingestuurde data daarom vóór het herstellen, met dezelfde idempotente
  `normalize_service_entries` die aan het eind toch al draait.
- **Een plaatshouder zonder bron laat zijn sleutel vallen**, en dat wordt gelogd. Bij
  een lijstitem dat het formulier zelf toevoegde is dat juist; bij een paringsfout is
  het gegevensverlies, en hier zien die twee er hetzelfde uit. Het waarschuwingsregel
  met het pad is achteraf het enige verschil.

### Het doelwit van een flow (`opi/forms/visualizers/flows.py`)

```python
FormFlow(flow_id="modal-edit-component-3", ..., target=FlowTarget("components", 3))
```

`INDEXED_FLOWS` beschrijft per flow-familie één keer wat de rest nodig heeft: het
prefix, de lijst waarin hij schrijft, hoe je hem bouwt voor een index, of hij een
nieuw item toevoegt, en wat de bouwer uit de wizard-sessie nodig heeft
(`component_count`, `is_new`). `get_flow`, het bijvullen van dunne formulierdata,
het aanmaken van een lege plek en het bepalen van de doel-deployment lezen die
verklaring in plaats van de tekst van de `flow_id`.

### De API valideert uit dezelfde editables

`opi/api/validation.py` wijst per veld naar de gedeelde editable, niet naar een
eigen kopie. Alleen "verplicht" is per endpoint (`_required` / `_optional`): of een
veld weggelaten mag worden is de vraag van het endpoint, hoe de waarde eruit moet
zien die van het veld.

## Een nieuwe flow toevoegen

1. Bewerkt hij één lijstitem? Zet dan `target=FlowTarget(<lijst>, <index>)` op de
   `FormFlow`, en zet de familie in `INDEXED_FLOWS`.
2. Verder niets. De schrijfverzameling volgt uit de secties die je meegeeft.
3. Moet een veld geschreven worden dat je niet toont? Dan hoort daar een editable
   bij (eventueel `readonly`), of een hook die na de samenvoeging schrijft. Een
   veld dat nergens verklaard is, wordt niet geschreven - dat is de bedoeling.

## Waar het door bewaakt wordt

`tests/forms/test_flow_write_isolation.py` doet per flow twee dingen op een
realistisch projectbestand:

- **Eén veld wijzigen**: de gedumpte YAML moet gelijk zijn aan hetzelfde bestand
  waarin alleen dat veld met de hand is aangepast. Byte voor byte, dus ook de
  sleutelvolgorde.
- **Niets wijzigen**: door de flow lopen en opslaan moet het bestand exact laten
  zoals het was. Dat is de terugreis van elk veld dat wél getoond maar niet
  getypt mag worden.

`tests/test_modal_edit_nondestructive.py` draait daarnaast een
backup-schema- en domeinbewerking over alle echte projectbestanden in de repo.

Voor de geheimen die de sessie niet draagt zijn er twee poorten. In de harnas
hierboven zat de redactiestap niet, en daardoor bleef het verlies daar onzichtbaar:
`test_a_service_config_edit_keeps_the_secrets_opi_wrote_there` voegt hem toe.
`tests/e2e/test_realm_secrets_survive_edit.py` meet hetzelfde van buitenaf, door de
echte modal, omdat de vorm die het misging pas ontstaat in wat de editables
teruggeven.

## Belangrijke bestanden

| Bestand | Rol |
|---|---|
| `opi/forms/editables/engine.py` | `apply_edit` - de hele opslagweg, zonder I/O, UI of request |
| `opi/forms/wizard/save.py` | `apply_modal_edit` - de portaalkant: flow en sessie naar de engine |
| `opi/forms/wizard/write_set.py` | `flow_write_paths` / `apply_write_paths`, op editables |
| `opi/forms/editables/tree.py` | `walk_editables` - één boomwandeling voor visualizer en editable |
| `opi/forms/editables/flow_target.py` | `FlowTarget`, `ListSelectable` |
| `opi/forms/visualizers/flows.py` | `INDEXED_FLOWS`, `get_flow` |
| `opi/http/project_edit.py` | `ApiEntrance` / `edit_project_file` - de API-kant |
| `opi/forms/editables/merge.py` | de enige diepe samenvoeging van het formulierpad |
| `opi/api/validation.py` | API-profielen, afgeleid van dezelfde editables |
| `opi/web/router_detail_edit.py` | routes; leest en schrijft git rond `apply_modal_edit` |

Zie ook [edit-modal-config-chaining.md](edit-modal-config-chaining.md) voor de
stapnavigatie van de modal en [editables-framework.md](editables-framework.md) voor
de editables zelf.
