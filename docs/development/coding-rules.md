# Coding rules

De regels waar code in deze repo aan voldoet. Ze gelden voor nieuw werk vanaf nu, en ze zijn de maatlat voor de opruimrondes die de bestaande code ernaartoe brengen. Waar een regel een getal heeft, is dat getal ook de drempel die een gate later afdwingt.

Eén principe gaat boven alle andere: **code wordt veel vaker gelezen dan geschreven.** Leesbaarheid gaat voor slimheid, eenvoud voor flexibiliteit, minder voor meer.

## 1. De principes

| Principe | Wat het hier betekent |
|---|---|
| **KISS** | De simpelste oplossing die het probleem oplost. Een lezer moet een functie begrijpen zonder drie andere bestanden te openen. |
| **YAGNI** | Geen parameter, hook, abstractie of configuratie voor een toekomst die nog niet bestaat. |
| **DRY** | Eén kennisfeit staat op één plek. Zoek eerst of iets al bestaat (zie "Zoek eerst, schrijf daarna" in `CLAUDE.md`). Twee stukken code die toevallig op elkaar lijken maar om verschillende redenen veranderen, zijn geen duplicatie: voeg die niet samen. |
| **Single Responsibility** | Een module, class of functie heeft één reden om te veranderen. Kun je niet in één zin zonder "en" zeggen wat hij doet, dan doet hij te veel. |
| **Open/Closed** | Een nieuwe service of een nieuw veldtype voeg je toe door iets nieuws te registreren, niet door een bestaande `if/elif`-keten te verlengen. |
| **Liskov** | Een subclass houdt zich aan het contract van zijn basis. Gooit hij `NotImplementedError` voor de helft van de methodes, dan hoort hij er niet onder. |
| **Interface Segregation** | Geef een functie wat hij nodig heeft, niet het hele object. `deploy(namespace, manifests)` in plaats van `deploy(project_manager)`. |
| **Dependency Inversion** | Hoge lagen hangen niet aan de details van lage lagen. Een connector wordt meegegeven, niet binnen een functie aangemaakt. |
| **Law of Demeter** | Praat met je buren, niet met de buren van je buren. `project.config.services[0].settings.database.name` is een signaal dat een functie op de verkeerde plek staat. |
| **Least surprise** | Een functie doet wat zijn naam zegt, en niets anders. `get_` schrijft niet, `validate_` verandert niets. |

## 2. Naamgeving

Een goede naam maakt commentaar overbodig. Neem de tijd voor een naam: hij wordt duizend keer gelezen.

- **Alles in het Engels**: modules, classes, functies, variabelen, testnamen, logberichten, exceptions. Nederlandse tekst mag alleen in wat de gebruiker ziet: een label, `help_text`, de `description` van een veld, het `detail` van een `HTTPException`, en de templates. Welk i18n-mechanisme die teksten uiteindelijk draagt is een eigen kaartje; tot dan staan ze waar ze staan.
- **Python-conventies (PEP 8)**: `snake_case` voor modules, functies en variabelen; `PascalCase` voor classes; `UPPER_SNAKE_CASE` voor constanten.
- **Functies zijn werkwoorden**, wat ze teruggeven of doen: `render_manifests`, `create_bucket`, `is_expired`. Classes en variabelen zijn zelfstandige naamwoorden.
- **Booleans lezen als een vraag**: `is_enabled`, `has_backup`, `should_retry`. Nooit `flag`, `check` of `status` voor een bool.
- **Vaste werkwoorden, één betekenis**:

  | Werkwoord | Betekent | Doet nooit |
  |---|---|---|
  | `get_` | Geeft iets terug dat er al is, goedkoop | Netwerk, schrijven |
  | `fetch_` / `load_` | Haalt op van een extern systeem of de schijf | Schrijven |
  | `find_` | Zoekt, mag `None` teruggeven | Exception bij niet gevonden |
  | `build_` / `render_` | Maakt een nieuwe waarde, puur | Bijwerkingen |
  | `create_` / `update_` / `delete_` | Verandert de toestand van een extern systeem | Stil slagen als het mislukt |
  | `ensure_` | Idempotent: maakt aan of laat staan | Overschrijven wat goed staat |
  | `validate_` | Gooit bij een fout, geeft niets terug | Corrigeren |
  | `parse_` / `to_` | Zet het ene formaat om in het andere | Bijwerkingen |

- **Doorzoekbaar en uitspreekbaar**: geen afkortingen behalve vaste vaktermen (`k8s`, `db`, `url`, `opi`, `pvc`). Geen `tmp`, `res`, `obj`, `d`, `x` buiten een comprehension van één regel.
- **Geen magische waarden**: een getal of string met betekenis krijgt een naam als constante, dicht bij waar hij gebruikt wordt.
- **Geen type in de naam**: `projects`, niet `project_list` of `projects_dict`. De type hint zegt het type.
- **Geen rommelnamen voor modules**: `utils`, `helpers`, `common`, `misc`, `manager` en `handler` zeggen niet wat erin zit. Een nieuwe module heet naar zijn inhoud: `naming.py`, `retry.py`, `sops.py`. De bestaande `utils/` en `manager/` blijven tot een ronde ze opdeelt.
- **Eén begrip, één woord**: kies `project` of `application`, `delete` of `remove`, `cluster` of `environment`, en gebruik dat overal. De woordenlijst van het domein staat in `CLAUDE.md`; een nieuw begrip komt daar bij.

## 3. Functies

- **Klein.** Richtwaarde 20 regels, signaal boven 40, splitsen boven 60. De body van een functie past op één scherm.
- **Doet één ding, op één abstractieniveau.** Een orchestratiefunctie leest als een inhoudsopgave: `validate`, `provision`, `render`, `commit`, `sync`. Het detailwerk staat in de functies die hij aanroept, niet ertussen.
- **Leest van boven naar beneden.** De publieke functie bovenaan, de functies die hij aanroept eronder, in volgorde van aanroep.
- **Hooguit vier parameters.** Meer is een signaal dat ze bij elkaar horen: maak er een `dataclass` of Pydantic-model van. Een FastAPI-route is hiervan uitgezonderd: FastAPI injecteert zijn dependencies als parameters, dus het aantal zegt daar niets over de functie. De logica in die route blijft dun.
- **Geen flag-argumenten.** `render(project, include_secrets=True)` is twee functies: `render_manifests` en `render_secrets`.
- **Diepte hooguit drie niveaus.** Gebruik guard clauses en `return` vroeg in plaats van geneste `if`-blokken.
- **Cyclomatische complexiteit hooguit 10.**
- **Command-query separation.** Een functie verandert iets of geeft iets terug, niet allebei. Uitzondering: een `create_` die het gemaakte object teruggeeft.
- **Geen verborgen bijwerkingen.** Een functie wijzigt zijn argumenten niet, tenzij zijn naam dat zegt.
- **Async blijft async.** Geen blokkerende IO (`subprocess.run`, `requests`, `time.sleep`) in een `async def`: dat legt de event loop stil.

## 4. Classes en modules

- **Een module heeft één onderwerp.** Richtwaarde 300 regels, signaal boven 500, splitsen boven 800.
- **Een class heeft één verantwoordelijkheid.** Richtwaarde 200 regels, splitsen boven 500. Veel instance-attributen of methodes die elk maar een paar attributen gebruiken, betekent dat er meerdere classes in zitten.
- **Geen class waar een functie volstaat.** Een class zonder toestand met één publieke methode is een functie.
- **Data en gedrag bij elkaar.** Een functie die vooral de velden van een ander object leest (feature envy), hoort bij dat object.
- **Compositie boven overerving.** Overerving alleen voor een echt "is een"-verband met een klein contract.
- **Expliciete publieke interface.** Wat een package naar buiten aanbiedt, staat in zijn `__init__.py`. Namen met `_` zijn privé en worden van buiten de module niet geïmporteerd.

## 5. Structuur en koppeling

Het belangrijkste hoofdstuk voor deze repo. Code staat op de plek waar hij hoort, en lagen weten zo min mogelijk van elkaar.

### Lagen

De packages onder `opi/` vormen lagen. Een laag importeert alleen uit de lagen **onder** zich, nooit uit een laag erboven. Staan er meerdere packages in één laag, dan zegt het contract per laag of ze elkaar mogen importeren: `api`, `web` en `middleware` niet, `runtime` en `jobs` wel, en `services`, `forms` en `generation` ook.

| Laag | Packages | Rol |
|---|---|---|
| 1. Composition | `server.py`, `worker_main.py`, `__main__.py`, `tools` | Zet de applicatie in elkaar |
| 2. Ingang | `api`, `web`, `middleware` | HTTP en UI, dunne adapters (zie "Eén pad per handeling") |
| 3. HTTP-gedeeld | `http`: auth-decorators, session guard, step-up, template-helpers, rate limiter | Wat alle ingangen delen |
| 4. Runtime | `runtime`: opstart, schedulers, task worker en task handlers, watchers, reconcilers, plus `jobs` | Ingangen die niet uit HTTP komen |
| 5. Orchestratie | `manager` | Eén use case per handeling |
| 6. Domein | `services`, `forms`, `generation` | De regels van ZAD; vandaag één laag, later sublagen |
| 7. Integratie | `connectors` | Eén extern systeem per module, geen ZAD-begrippen |
| 8. Fundament-hulp | `utils` | Generieke hulpmiddelen, leest `core.config` |
| 9. Fundament | `core`: configuratie, logging, metrics-registratie, database-infrastructuur en request-context | Importeert niets uit `opi` buiten zichzelf |

`handlers` is als package verdwenen: elke module daaruit staat nu in het domein, de orchestratie of bij een connector.

Dit is de indeling, en `import-linter` dwingt hem af: het contract staat in `operations-manager/python/pyproject.toml` en draait als gate (hoofdstuk 11). De pijlen omhoog die nog staan zijn uitzonderingen in dat contract, per oorzaak gegroepeerd, en het commentaar bij elke groep noemt de keuze. Buiten de uitzondering hieronder kan die lijst alleen krimpen.

**De uitzondering op de lagen: een catalogusservice draagt zijn eigen ingangen.** Een service onder `opi/services/catalog/<service>/` is een eigen pakketje, en alles van die service staat in die map: zijn provisioning en manifests, maar ook zijn routes, taakhandlers, scheduler en flow. Die ingangen staan boven de manager (ze roepen een use case aan) en gebruiken de auth-decorators en de renderer uit `opi/http`, dus ze wijzen omhoog. Dat is gewild: samenhang gaat voor (het lagencontract is een hulpmiddel, geen doel). Daarom is dit de ene plek waar het contract met een wildcard werkt, zodat een nieuwe service er geen regel voor hoeft toe te voegen. Zie `docs/development/services.md` voor de haken. De ENE LOTC-sjabloonomgeving die in de ingangslaag staat terwijl de domeinlaag componenten-markup oplevert is een losse, nog open keuze.

### Eén pad per handeling

Een handeling die op meerdere plekken begint, zoals een project aanmaken via de API, de UI, een job of de wizard, heeft per ingang een eigen dunne laag en daaronder precies één pad.

- **De ingang vertaalt, meer niet.** Een route of job leest de invoer, controleert of de aanroeper het mag, roept de ene use case aan en zet het resultaat om naar JSON, HTML of een taakstatus. Validatie, beslissingen, volgorde van stappen en foutafhandeling staan niet in de ingang.
- **Elke handeling heeft één use case-functie** in de orchestratielaag, en alle ingangen roepen die aan. Een tweede route naar dezelfde handeling roept dezelfde functie aan; hij bouwt hem niet na.
- **Dezelfde invoer, hetzelfde resultaat.** Of een verzoek nu uit de API of de UI komt: het loopt door dezelfde validatie, dezelfde stappen en dezelfde fouten. Een verschil in uitkomst tussen twee ingangen is een bug.
- **Wat een ingang extra wil, gaat als parameter mee, niet als kopie.** Heeft de UI een dry-run nodig of de API een andere foutvorm, dan krijgt de use case daar een expliciete optie voor, of de ingang zet de uitkomst anders om. Er komt geen tweede versie van de flow.
- **Convergeren boven naast elkaar bestaan.** Vind je twee paden voor dezelfde handeling, dan is dat een bevinding: één wordt het pad, de andere ingang gaat erdoorheen, en het overbodige pad verdwijnt.

### Regels

- **Afhankelijkheden wijzen naar beneden.** Heeft een lage laag iets van een hoge nodig, dan geeft de hoge laag het mee (een parameter, een callback, een protocol), of het hoort zelf in de lage laag.
- **Geen import-cycli.** Een import binnen een functie om een cyclus te ontwijken is verboden: los de cyclus op.
- **Een package heeft één onderwerp.** `connectors/keycloak.py` praat met Keycloak; wat ZAD met een realm wil, staat in de domein- of orchestratielaag.
- **Hoge cohesie, lage koppeling.** Wat samen verandert, staat samen. Wat los verandert, staat los. Een feature die tien packages raakt, is een signaal dat de grenzen verkeerd liggen.
- **Feature folders binnen een laag.** Groeit een package boven de tien modules, deel het dan op naar onderwerp (`manager/project/`, `manager/backup/`), niet naar soort (`manager/models/`, `manager/helpers/`).
- **Geen globale toestand.** Configuratie komt uit `core.config`, één keer gelezen. Geen module-level mutable state buiten caches met een duidelijke eigenaar.
- **Eén manier om iets te doen.** Eén HTTP-client, één manier van loggen, één manier om een secret te ontsleutelen, één manier om een naam samen te stellen. Vind je een tweede, dan is dat een bevinding.

## 6. Commentaar en docstrings

Goede code heeft geen commentaar nodig. Commentaar is een eerlijke bekentenis dat de code het niet zelf kon zeggen.

- **Eerst de code verbeteren.** Wil je uitleggen wat een blok doet, haal het dan uit in een functie met een naam die dat zegt.
- **Commentaar zegt wat een lezer nodig heeft om de code nu veilig te wijzigen, nooit hoe hij zo geworden is.** Wel: een randvoorwaarde die niet uit de code blijkt (een volgorde die ertoe doet, een externe API die zich vreemd gedraagt, een eis), een afwijking van een afspraak, een verwijzing naar een externe bug. Niet: wat de volgende regel doet, waarom een class of opzet gekozen is, welke alternatieven zijn afgewogen, wat de vorige versie deed, hoeveel parameters een opzet scheelt. Die afweging hoort in het commitbericht of op de PR, bij de wijziging die hem nodig had.
- **De toets**: helpt deze zin iemand die de code morgen wijzigt en de geschiedenis niet kent? Zo niet, dan hoort hij in het commitbericht.

  ```python
  # Niet: verantwoordt de opzet, zegt niets over het gebruik
  class DeploymentUpsertRequest:
      """What one upsert call asks for.

      Nine values that travel together through every step of an attempt. As parameters they
      gave each step more arguments than it had of its own, and a step that needed one more
      of them meant touching every call in the chain.
      """

  # Wel: een valkuil die nu nog geldt
  def _apply_component_images(...) -> list[str]:
      """Point the deployment's components at the requested images; returns the warnings.

      ``change_parts`` is appended to while mutating, not compared afterwards: by then the
      old image is gone from the deployment and every comparison says "no change".
      """
  ```

- **Docstrings beschrijven het contract**, niet de reden waarom het object bestaat: wat erin gaat, wat eruit komt, wat hij gooit, wat de aanroeper moet weten. Alleen waar naam en type hints tekortschieten. Een docstring die de naam herhaalt, verdwijnt.
- **Nooit meer commentaar dan code.** Een functie met meer commentaarregels dan coderegels legt iets uit dat de code zelf had moeten zeggen.
- De conventiecheck meet dit hoofdstuk op twee punten: de commentaardichtheid per functie, en commentaar dat geschiedenis draagt ("used to", "previously", een taak- of issueverwijzing). Zie "Gates die de regels afdwingen" in hoofdstuk 11.
- **Geen uitgecommentarieerde code.** Git onthoudt hem.
- **Geen `TODO` in code.** Open werk is een kaartje op het ZAD-bord.
- **Geen sectiekoppen** (`# ---- Helpers ----`) in een bestand. Heeft een bestand ze nodig, dan zijn het meerdere bestanden.
- **Een `# noqa` noemt zijn reden.** `# noqa: S608  # de query is opgebouwd uit vaste namen`, zoals de bestaande code het al doet. Een kale `# noqa` is niet te beoordelen en verdwijnt nooit meer.
- **Geen em dashes**, ook niet in commentaar.

## 7. Fouten

- **Specifieke exceptions.** Geen kale `except Exception` of `except:`, behalve op de buitenste grens (een request-handler, een job-runner), en daar altijd gelogd met traceback.
- **Nooit stil slikken.** Een `except` die niets doet of alleen `pass` bevat, legt in een commentaar uit waarom dat veilig is.
- **`raise ... from err`** bij het vertalen van een exception, zodat de oorzaak niet verloren gaat.
- **Fail fast aan de rand.** Valideer invoer bij binnenkomst (Pydantic, de form-validatie), en vertrouw daarna op de types. Geen defensieve `if x is None` diep in de domeinlaag voor iets dat niet `None` kan zijn.
- **Eigen exceptions per laag waar de aanroeper er iets mee doet.** Een connector vertaalt de fout van zijn library naar een eigen exception, zodat hogere lagen niet aan `httpx` of `asyncpg` vastzitten.
- **Geen `None` of `False` als foutcode.** Een mislukte `create_` gooit.

## 8. Types

- **Volledige annotaties** op elke functie: parameters en returntype. Moderne syntax: `list[str]`, `str | None`.
- **`Any` alleen met reden**, en die reden staat erbij.
- **Gestructureerde data is getypeerd**: een `dataclass`, `TypedDict` of Pydantic-model, geen `dict[str, Any]` die door vijf functies reist.
- **Enums of `Literal` voor vaste waardesets**, geen losse strings.
- **pyright** gaat ronde voor ronde van `basic` naar `standard`.

## 9. Tests

- **Testen gedrag, niet implementatie.** Een refactor die het gedrag gelijk laat, breekt geen test. Doet hij dat wel, dan test de test de verkeerde dingen.
- **De teststructuur spiegelt de code**: `opi/manager/backup/restore.py` heeft `tests/manager/backup/test_restore.py`. Dat geldt voor nieuwe tests; de bestaande tests, die bijna allemaal plat in `tests/` staan, worden in een eigen latere ronde herschikt.
- **De naam zegt het gedrag**: `test_restore_fails_when_snapshot_is_missing`, niet `test_restore_2`.
- **Arrange, act, assert**, één gedrag per test.
- **Snel en onafhankelijk.** Geen volgorde-afhankelijkheid, geen gedeelde toestand tussen tests. De lagen en de live groepen staan in [toetsen.md](toetsen.md).
- **Eerst een vangnet, dan verbouwen.** Voor code zonder tests schrijf je karakteriseringstests die het huidige gedrag vastleggen, voordat je hem opsplitst.

## 10. Stijl buiten Python

- **Jinja2-templates**: één component of pagina per bestand, logica in Python en niet in de template, NLDD-componenten (zie `features/nldd-app-shell.md`).
- **YAML en Kustomize**: `base/` plus `overlays/`, één resource per bestand, bestandsnaam naar `kind` en naam.
- **Taskfile** voor elke handeling, geen losse shellscripts.
- **Markdown**: Nederlandse prose met Engelse vaktermen, geen harde regelafbrekingen, geen em dashes.
- **Meldingen op een pagina komen uit de code, nooit uit de URL.** Een bevestiging gaat via `flash` en `pop_notice` uit `opi/http/flash.py`: de sessie houdt de code, de tekst hoort bij het `Notice`-lid. Zet geen vrije tekst in een querystring - zo'n link is spoofbaar en blijft in de adresbalk en logs. `tests/test_no_message_in_a_querystring.py` weigert een terugkeer.

## 11. Hoe we ombouwen

De repo in één keer omzetten is gevaarlijk. Een ronde volgt deze regels:

1. **Inventariseren voor plannen.** Eerst meten wat er is (lengte, complexiteit, import-pijlen, naamgeving, taal), dan pas kiezen wat eerst gaat.
2. **Gedrag blijft gelijk.** Een refactor-PR verandert geen gedrag, en een feature-PR refactort niet. Nooit allebei in één PR.
3. **Kleine stappen, elk groen.** Eén verplaatsing of één splitsing per PR. Na elke stap draaien de tests, ruff en pyright groen.
4. **Eerst verplaatsen, dan veranderen.** Een functie die naar een andere module gaat, verhuist eerst ongewijzigd. Verbeteren gebeurt in de volgende PR, zodat de diff leesbaar blijft.
5. **Strangler fig voor de grote bestanden.** `project_manager.py` en zijn soortgenoten worden niet herschreven. Er komt een nieuwe module naast, één verantwoordelijkheid verhuist, de oude plek roept de nieuwe aan, de aanroepers verhuizen mee, en de oude code verdwijnt als niemand hem meer gebruikt.
6. **Ratchet.** Is een regel na een ronde in een deel van de code gehaald, dan gaat de gate voor dat deel aan (een ruff-regel, een import-linter-contract, een lengtecheck). Vanaf dan kan het niet meer terugzakken.
7. **Elke stap is een commit.** Tests, `ruff check`, `ruff format --check` en `pyright` staan groen op die commit, niet pas op een verzamelcommit aan het eind.
8. **Buiten een ronde geldt "Surgical changes"** uit `CLAUDE.md`: raak alleen aan wat je taak vraagt. Opruimen gebeurt in een ronde, niet terloops.

### Hoe je meet

`task code-metrics` meet `opi/` tegen de getallen hierboven: per module, functie en class de maat, het aantal dat boven elke drempel van hoofdstuk 3 en 4 zit, de langste en meest complexe functies, en per package de import-pijlen uit hoofdstuk 5 (apart geteld voor een import bovenaan, een import in een functie en een import onder `TYPE_CHECKING`). Met `CSV=<map>` komen de vier tabellen in die map, zodat een ronde zijn cijfers tegen een eerdere run kan leggen.

De telwijze staat vast in `operations-manager/python/scripts/measure_code.py` en zijn toetsen: een ronde vergelijkt met een vorige meting, dus een wijziging in hoe geteld wordt maakt die vergelijking stuk.

### Gates die de regels afdwingen

Een gate staat voor de hele `operations-manager` aan, niet per package. Wat bestond toen hij
aanging, staat in een **baseline**, en die kan alleen krimpen: nieuwe code valt er meteen onder,
bestaande code wordt niet rood, en een opruimronde kan de lijst alleen korter maken. Een regel
toevoegen aan een baseline kan niet met gereedschap; dat is een handmatige wijziging die in de
diff staat en op de PR verdedigd wordt.

**Aan, met een baseline:**

| Regel | Gate | In de baseline |
|---|---|---|
| Complexiteit ≤ 10 | ruff `C901`, `max-complexity = 10` | 206 |
| Functielengte, takken | ruff `PLR0915`, `PLR0912` | 99 en 122 |
| Hooguit vier parameters | ruff `PLR0913`, `max-args = 4` (uit in `opi/api`, `opi/web` en de catalogusrouters) | 310 |
| Naamgeving | ruff `N` | 57 |
| Geen uitgecommentarieerde code | ruff `ERA001`, in `unfixable` zodat `--fix` het niet stil weghaalt | 62 |
| `raise ... from` | ruff `B904` | 17 |
| Geen kale `except Exception` | ruff `BLE001` | 303 |
| Annotaties | ruff `ANN001`, `ANN201`, `ANN202`, `ANN204`, `ANN401` | 892 |
| Taal in identifiers | conventiecheck | 10907 regels in 768 bestanden |
| Taal in commentaar en docstrings | conventiecheck | 16087 regels in 1181 bestanden |
| Niet meer commentaar dan code | conventiecheck | 80 functies in 65 bestanden |
| Geen geschiedenis in commentaar | conventiecheck | 2026 regels in 890 bestanden |
| Lagen, en geen cycli tussen lagen | `import-linter`, het `layers`-contract in `pyproject.toml` | 57 import-paren |

De aantallen zijn de meting van opschoonronde 1, op de import-paren na: die zijn de meting van
opschoonronde 6, die ze van 183 naar 57 bracht. De telling op geschiedenis is de meting
van RC-655. De ruff-getallen zijn de overtredingen in `opi/`
zonder `migrations`; de baseline noteert per bestand welke regel, en dat zijn 700 regels in 315
bestanden. De conventiecheck meet `opi/` en `tests/`, en zijn baseline telt 22549 regels in 1221
bestanden. `task test-changed` en `task test` draaien hem als eerste stap, zodat
elke fase van de pijplijn en de merge hem toetsen.

```bash
task lint-baseline                  # ruff: een regel die een bestand niet meer overtreedt verdwijnt
task lint-baseline-check            # ruff: faalt op een verouderde regel
task code-conventions               # de conventiecheck zoals de hook hem draait
task code-conventions-baseline      # conventies: verlaagt de aantallen naar wat de code nu is
task lint-imports                   # het layers-contract; faalt op een nieuwe pijl omhoog en op een overbodige uitzondering
```

De ruff-baseline is `operations-manager/python/ruff-baseline.toml`, binnengehaald met `extend`;
de handgeschreven uitzonderingen staan daarom in `extend-per-file-ignores`, zodat ze samenvoegen
in plaats van elkaar overschrijven. De conventiebaseline is
`scripts/code-conventions-baseline.json`. Beide hangen in `.pre-commit-config.yaml`, en CI draait
pre-commit. `tests/test_lint_baseline.py` faalt als de ruff-baseline een regel bevat die een
bestand niet meer overtreedt, zodat een opgeruimd bestand ook echt van de lijst gaat.

Het layers-contract staat in `operations-manager/python/pyproject.toml`, met de lagen uit
hoofdstuk 5 en de 57 pijlen omhoog als `ignore_imports`, per oorzaak gegroepeerd en met exacte
paren in plaats van wildcards. De ratchet zit in `unmatched_ignore_imports_alerting = "error"`:
een uitzondering die niet meer nodig is maakt de gate rood, net als een nieuwe pijl omhoog. De
lijst kan daarmee alleen krimpen, en wie een pijl oplost haalt zijn regel in dezelfde PR weg. De
gate hangt als hook `lint-imports` in `.pre-commit-config.yaml`, dus hij draait ook in CI. Een
`independence`-contract hoeft er niet naast: de lagen die elkaar niet mogen importeren staan in
het contract met `|` gescheiden, die het wel mogen met `:`. Wat het contract niet ziet is een
cyclus BINNEN een laag, zoals twee modules in `services` die elkaar importeren, en een package
onder `opi/` dat in geen laag staat: `opi.migrations` valt er bewust buiten, maar een nieuw
package valt er ook buiten tot iemand het in de lijst zet. Een import die alleen onder
`TYPE_CHECKING` staat ziet hij ook niet: `exclude_type_checking_imports = true` laat hem buiten
beschouwing, want hij is geen koppeling op looptijd.

De telling op geschiedenis is een vormenlijst: de zinswendingen "used to", "previously",
"formerly", "anymore" en "was changed", een taakverwijzing `RC-<getal>` en een issueverwijzing
`#<2 tot 4 cijfers>`, in een `#`-commentaar en in een docstring. Wat hij NIET meet: een string,
dus een melding aan de gebruiker mag zeggen dat iets er niet meer is; en een zin die de
geschiedenis in andere woorden vertelt, want de lijst houdt alleen vormen die zelden iets anders
betekenen. "The old" en "no longer" staan er bewust niet in: in deze codebase zijn dat het domein
(de oude sleutel van een rotatie, een bestand dat niet meer bestaat) en zelden geschiedenis.

Wat de ruff-ratchet niet ziet: hij zet een regel per BESTAND stil, dus een tweede `C901` in een
bestand dat al voor `C901` op de lijst staat valt er niet door. Elke andere regel in dat bestand
wel, en de conventiecheck telt wel per regel. Fijner dan per bestand zou een `noqa` per regel in
876 functies betekenen, en dat is de prijs niet waard.

**Nog niet aan:**

| Regel | Gate | Wanneer |
|---|---|---|
| Modulelengte | een check in de Taskfile op het aantal regels per bestand | als de grote bestanden zijn opgesplitst; nu zou de baseline de hele lijst zijn |
| pyright `standard` | `typeCheckingMode` in `pyproject.toml` | ronde voor ronde, zie hoofdstuk 8 |

## Bronnen

- Robert C. Martin, *Clean Code* (2008), de hoofdstukken over namen, functies, commentaar en classes; samengevat in [deze gist](https://gist.github.com/wojteklu/73c6914cc446146b8b533c0988cf8d29) en [deze samenvatting](https://medium.com/thedevproject/summary-of-clean-code-by-robert-c-martin-7117b3947cb8).
- Robert C. Martin, de SOLID-principes en de package-principes (cohesie en koppeling).
- Martin Fowler, *Refactoring* (2e druk, 2018): de code smells (long method, large class, feature envy, divergent change, shotgun surgery) en de refactorings die ze oplossen.
- Martin Fowler, [Strangler Fig](https://en.wikipedia.org/wiki/Strangler_fig_pattern) en Branch by Abstraction, voor stapsgewijs vervangen.
- [PEP 8](https://peps.python.org/pep-0008/) en [PEP 20](https://peps.python.org/pep-0020/) (*The Zen of Python*).
- [import-linter](https://import-linter.readthedocs.io/en/stable/contract_types/layers/) voor het afdwingen van lagen.
