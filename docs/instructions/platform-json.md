# platform.json

Instructie voor wie (mens of LLM) `operations-manager/python/opi/services/zad_map/platform.json` tegenkomt: in een diff, in een merge of op een lege platformkaart.

## Wat het is

De data achter de platformkaart van ZAD (`features/zad-kaart.md`): per systeem (Kubernetes, Keycloak, MinIO, Prometheus, ...) wat het is, in welk cluster het draait, welke OPI-connector ermee praat, welke catalogus-services erop leunen en welke feature-docs erover gaan. `opi/services/zad_map/platform.py` leest het en bouwt er de graaf van; de route staat in `opi/web/router.py` (`platform_graph()`).

Het is een **bouwsel van de image-build** en staat niet in git. De bronnen (`infrastructure/` en `features/`) worden niet in het image gekopieerd (zie de Dockerfile), dus de draaiende OPI kan het niet zelf opbouwen; daarom maakt elke bouwplek het vooraf, uit precies de commit die gebouwd wordt. De generator leest alleen bestanden die git volgt, zodat een bestand dat git negeert de kaart nooit verandert.

## Regels

- **Nooit committen.** Het pad staat in `.gitignore`, en een guard in `tests/test_image_layer_guard.py` controleert dat het buiten git blijft. Komt het in een merge terug als modify/delete-conflict, dan is de oplossing altijd: het bestand weg laten.
- **Nooit met de hand bewerken.** Lokaal maken:
  ```bash
  cd operations-manager/python
  uv run python -m opi.tools.zad_map_platform    # of, vanaf de wortel: task zad-map
  ```
- **Vergeten faalt luid.** De Dockerfile controleert met `RUN test -s` dat het bestand er is, dus een bouwplek zonder de generatiestap breekt in plaats van een lege kaart te leveren. Welke bouwplekken dat zijn bewaakt `tests/test_image_layer_guard.py::TestPlatformMap`.
- **`docker-compose.dev.yaml` heeft zelf geen generatiestap.** `task dev-full` roept hem wel aan; roep je compose rechtstreeks aan, maak het bestand dan eerst met het commando hierboven, anders breekt de build op de controle.
- **Een lege kaart is geen fout.** Ontbreekt het bestand tijdens het draaien (lokaal met `docker-compose.dev.yaml`, dat `opi` over `/app/opi` mount), dan toont de kaart alleen de hub en logt OPI een waarschuwing met het commando hierboven.

## Waar de inhoud vandaan komt

De generator is `opi/tools/zad_map_platform.py`. Vier bronnen lezen het automatisch:

| Bron | Wat eruit komt | Wat het bestand dus verandert |
|---|---|---|
| `infrastructure/bootstrap/clusters/<cluster>/kustomization.yaml` voor `odcn`, `odcn-staging`, `sandboxed-local` | per systeem `aan`, `uit` (regel met `#` ervoor), `elders`, `afwezig`, `cluster` of `extern` | een component aan- of uitzetten of toevoegen in een cluster |
| `opi/**/*.py`, regex `from opi\.connectors\.<naam>` | per connector het aantal imports (`uses`), buiten `opi/connectors/` zelf | **elke** import van een connector die erbij komt of verdwijnt, ook in een wijziging die niets met het platform te maken heeft |
| `opi/services/catalog/<dir>/help.md` | de titel (eerste `# `-regel) van een catalogus-service | de kop van een `help.md` wijzigen |
| `features/*.md` | per systeem de docs waarvan de bestandsnaam met een voorvoegsel uit `DOC_PREFIX` begint, met hun titel, maximaal 8 | een feature-doc toevoegen, hernoemen of zijn kop wijzigen |

Het `uses`-getal beweegt bij bijna elke PR die een connector importeert, ook een die niets met het platform te maken heeft. Dat kost niets meer, want het bestand wordt per build opnieuw gemaakt; de kaart toont het alleen als "(Nx geimporteerd)" in het infopaneel.

## De handtabellen

Bovenin de generator staan tabellen die niet uit de code volgen. Ze worden niet gecontroleerd: wat er niet in staat, staat niet op de kaart.

| Tabel | Bijwerken als je ... |
|---|---|
| `SYSTEMS` (titel, groep, omschrijving) en `LAYER` | een systeem toevoegt. Beide nodig: ontbreekt het in `LAYER`, dan crasht de generator met een `KeyError`. De id is de mapnaam onder `infrastructure/bootstrap/infrastructure/` |
| `CONNECTOR_SYSTEM` | een connector toevoegt in `opi/connectors/` die met een systeem praat. Interne connectors (`http`, `opi`, `subdomain`, `git_repo`) staan er bewust niet in |
| `SERVICE_SYSTEM` | een catalogus-service toevoegt |
| `CATALOG_DIR` | een service toevoegt waarvan de map in `opi/services/catalog/` niet gelijk is aan de naam met `-` vervangen door `_` |
| `DOC_PREFIX` | een feature-doc schrijft over een systeem met een bestandsnaam die bij geen bestaand voorvoegsel past |
| `CLUSTERS` | een clustermap toevoegt die op de kaart moet |

Na het bijwerken van een tabel: lokaal maken, en controleren dat precies het verwachte systeem, de connector, de service of de doc erbij kwam.
