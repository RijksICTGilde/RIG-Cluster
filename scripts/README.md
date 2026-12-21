# scripts/ (repo-root)

Gereedschap dat op de REPOSITORY werkt en niet op een draaiende OPI. Dat is het verschil met
`operations-manager/python/scripts/`: die tools praten met een cluster, met Keycloak of met een
projectbestand in de zad-projects-repo, en draaien vanuit `operations-manager/python`. Deze staan
hier omdat ze paden in de repo-root aanraken (`bootstrap/`, `infrastructure/`, `security/`,
`projects/`, de historie) en dus vanaf de root horen te worden aangeroepen.

## De sleutelrotatie

Zie `features/sops-sleutel-roteren.md` voor het hele verhaal, inclusief de metingen.

| ingang | doet |
|---|---|
| `rotate-sops-key.py` | de SOPS-bestanden, de losse versleutelde waarden en `projects/` in deze repo, plus met `--argo-applications` de ArgoCD repository-secrets in een clone van zad-argo-user-applications; `--verify` en `--assert-old-key-dead`, die laatste met `--pat-new-file` ook over de TOKEN en met `--pat-current-file` over de vraag of de vervangen token nog ergens ontsleutelt |
| `rotate-project-keys.py` | de projectbestanden in een clone van de projects-repo, commit per project |
| `replace-git-pat.py` | de PAT-ronde, en die is even breed als de sleutelronde: de projectbestanden, de losse waarden die de token DRAGEN, en de ArgoCD repository-secrets (`--argo-applications`, verplicht). Neemt TWEE tokenbestanden (`security/pat_current.txt` en `security/pat_new.txt`) en vervangt alleen waar de waarde de huidige token IS |
| `set-sops-key-secret.py` | het k8s-secret `sops-age-key` wisselen en de operations-manager herstarten; met `--target project-kek` de project-KEK van het gekozen cluster plaatsen in de OPI-namespace van dat cluster |
| `rewrap-project-keys.py` | `config.age-private-key` per projectbestand, en de `age-key.txt.age`-back-ups in een clone van zad-deployments, van de platformsleutel naar de project-KEK (RC-334) |
| `rotate-project-keys-to-pq.py` | bestaande projecten in porties naar een post-quantum sleutel, door de route `:rotate-project-key` per project aan te roepen. Geen eigen rotatielogica; `--limit` is verplicht en in de praktijk 1, want de portie moet binnen een step-up venster van vijf minuten passen (`features/age-post-quantum.md`) |

Bestaande projecten naar een post-quantum sleutel, per portie (`features/age-post-quantum.md`).
Eerst kijken wat er nog op een klassieke sleutel staat, dan die portie echt; `ZAD_TOKEN` is het
token van een platformbeheerder:

```bash
uv run --project operations-manager/python python scripts/rotate-project-keys-to-pq.py --projects <clone>/projects --limit 1 --dry-run
```

De KEK-ronde, in die orde: eerst het secret, dan de bestanden. Een projectbestand dat op een
KEK staat die niet in de pod zit kan OPI niet lezen. De KEK is per cluster een andere sleutel, dus
beide ingangen willen weten welk cluster het is: uit `--cluster`, of uit `CLUSTER_TYPE` die
`task select-cluster` zet.

```bash
uv run --project operations-manager/python python scripts/set-sops-key-secret.py --target project-kek --cluster odcn-production --dry-run
uv run --project operations-manager/python python scripts/rewrap-project-keys.py --cluster odcn-production --projects <projects-clone>/projects --deployments <deployments-clone> --dry-run
```


De logica zit in modules ernaast, want een streepje in een bestandsnaam is niet importeerbaar en
de toetsen moeten bij de logica kunnen:

| module | wat erin staat |
|---|---|
| `key_rotation.py` | de motor: de ene lees-ontsleutel-versleutel-schrijf-lus, de vindplaatsen, de vingerafdruk, de eindtoets, en de inventaris waar de dekkings-guard op hangt |
| `sops_rotation.py` | de ronde over deze repo |
| `project_rotation.py` | de ronde over de projectbestanden, met beide ingangen (sleutel en PAT), en de twee plekken die de PAT-ronde er verder bij heeft |
| `argo_rotation.py` | de ArgoCD repository-secrets: ze lezen, aan hun projectbestand koppelen, en terugschrijven zoals `argo_manager` dat doet |
| `sops_key_secret.py` | het cluster-secret |
| `database_rotation.py` | de vijfde plek van de platformsleutel: de drie versleutelde kolommen in de eigen database van OPI, achter `--database` |
| `pq_rotation.py` | de lus van `rotate-project-keys-to-pq.py`: welke projecten nog klassiek zijn, en wachten op de taak per project |

Toetsen: `operations-manager/python/tests/test_key_rotation_*.py`,
`test_sops_rotation_round.py`, `test_argo_repository_secrets.py`, `test_pat_loose_values.py`,
`test_set_sops_key_secret.py`.

## De checksums bij een versie-ophoging

`renovate_checksums.py` zet elke `ARG <TOOL>_SHA256_<ARCH>` in de Dockerfiles gelijk aan de versie
die ernaast staat, zodat een PR die een binary ophoogt niet omvalt op `sha256sum -c`. Renovate
draait het als `postUpgradeTasks`; met de hand kan ook. Het raakt alleen de sommen van een
versie die in deze werkboom wijzigt, `--alles` rekent alles door. Zie `features/renovate.md` en
`images/README.md`. Alleen de standaardbibliotheek, want op de Renovate-runner draait het als
`python3`. Toets: `operations-manager/python/tests/test_renovate_checksums.py`.

## Een wachtwoord in een secret vervangen

`task edit-secret`, of rechtstreeks:

```bash
uv run --project operations-manager/python python scripts/edit-secret.py
```

Het loopt de templates in `infrastructure/.../secrets/templates/` en
`bootstrap/rig-system/kustomize/secrets/templates/` af, vraagt welk secret je wilt aanpassen, en
per veld of de waarde blijft staan, opnieuw gegenereerd wordt volgens zijn `@secret-gen`-annotatie
of door jou wordt opgegeven. Daarna schrijft het het secret opnieuw en versleutelt het met SOPS.

### Roteren: de categorie bepaalt de stappen

Dezelfde ingang heeft een rotatiemodus (`--component <naam>` of `--all`, of via het menu).
Roteren is méér dan het bestand bijwerken: een wachtwoord dat in git wijzigt maar niet in de
applicatie is gewoon drift. Daarom bepaalt de categorie van een component de stapvolgorde, en
is elke stap meetbaar (geen "Argo heeft vast wel gesynct"):

| categorie | componenten | volgorde |
|---|---|---|
| `cnpg-secret` | postgresql, keycloak-db, mail-db, forgejo-db | check → SOPS-bestand → git-poort → Argo-sync (afwachten én bewijzen) → operator-gate (nieuwe login werkt, oude faalt) → consumers herstarten |
| `live-app` | redis, mail-relay, keycloak-mail, keycloak-admin | check → app-call met huidige waarde (ACL SETUSER / relay-API / kcadm) → verify nieuw → bestand → git-poort → sync → herstart |
| `env-restart` | minio, prometheus, pgadmin | drift-check → bestand → git-poort → sync → herstart → app-verify |
| `external` | transip, grafana | check tegen de buiten-API → handmatige stap buiten het cluster (tool toont hem) → verify nieuwe waarde → bestand/env |

Drie gates zijn geen vragen maar metingen: de sync-toestand uit `.status.operationState`,
het cluster-secret dat de nieuwe waarde draagt (poll, met timeout), en bij cnpg de
operator-reconcile zelf. Heeft een secret geen Argo-eigenaar (bootstrap), dan stopt de
sync-stap met die melding in plaats van te wachten op een sync die nooit komt. De enige
bewuste mensenstap in een ronde is de git commit+push zelf, als reviewpoort op een
security-diff; TransIP en de Grafana-token bij ODCN zijn de enige twee plekken buiten het
cluster.

De sleutel kant komt uit de keyring (`age_keyring.py`): het SOPS-bestand noemt zijn
recipients, en de bijpassende private helft wordt gezocht in `SOPS_AGE_KEY[_FILE]`, dan
`~/.config/sops/age/keys.txt`, dan `security/*.txt` -- met bronvermelding in de uitvoer.
Schrijven bewaart de bestaande recipient-set en wordt bewezen met een decrypt-proef.

```bash
uv run --project operations-manager/python python scripts/edit-secret.py --check --all
uv run --project operations-manager/python python scripts/edit-secret.py --component postgresql
uv run --project operations-manager/python python scripts/edit-secret.py --component keycloak-db --apply
```

Ontbreekt de secrets-overlay van het cluster helemaal in deze repo (zoals bij sandboxed-local,
waarvan de secrets alleen in de Forgejo-mirror bestonden), dan is `--seed-overlay` de eerste
stap: die schrijft de overlay kanoniek weg, gevoed met de live cluster-waarden en versleuteld
met de sleutel van dat cluster, zodat Argo daarna weer uit git rendert.

```bash
uv run --project operations-manager/python python scripts/edit-secret.py --seed-overlay --dry-run --context kind-rig-sandbox   # plan tonen
uv run --project operations-manager/python python scripts/edit-secret.py --seed-overlay --apply --context kind-rig-sandbox    # schrijven
```

De eerste rotatie van een component dat in de overlay nog als plaintext template ligt (het
geval `keycloak-db-credentials.yaml` op odcn) is tevens de migratie: het script schrijft het
canonieke versleutelde bestand, verbindt het in `decrypt-sops.yaml` en `kustomization.yaml`
en verwijdert het plaintext bestand -- in dezelfde wijziging als de waarde-rotatie.

Twee guards: zonder `--apply` verandert er niets, en `--apply` op een productiecluster vraagt de
clusternaam over te typen. `--all` draait in de vaste volgorde van de tabel: de
database-superuser voorop, keycloak-admin als allerlaatste (dat is het enige wachtwoord
waarmee je jezelf buitensluit), en keycloak-mail na mail-relay, want die gebruikt het
relay-adminaccount.

De logica zit in `secret_rotate.py`; de cluster-commando's lopen via `kubectl exec` in de pods
van de componenten (psql, redis-cli, kcadm), behalve MinIO: die image heeft geen `mc`, dus die
verificatie draait in de OPI-pod. Tests: `tests/test_secret_rotate.py` en, voor de sleutelkant,
`tests/test_age_keyring.py`.


**De template is het uitgangspunt, het bestaande secret is de controle.** De template zegt welke
velden er zijn en hoe ze gemaakt worden; het versleutelde bestand zegt welke waarden er nu staan.
Die twee lopen uiteen, en dat is de normale toestand: het odcn-keycloak-secret kent twee van de zes
velden van zijn template, want `KEYCLOAK_ADMIN_CLIENT_SECRET` en de drie OTP-velden zijn later aan
de template toegevoegd (4c1d09228, 09edef8c2) terwijl `_generate-secrets-shared` een bestaand
secret overslaat. Daarom is de standaardkeuze per veld altijd de keuze die niets verandert:
"laat staan" voor een veld dat er is, "laat weg" voor een veld dat alleen de template kent. Wie
één wachtwoord roteert zet er zo geen vier velden bij, en wie de achterstand wel wil inlopen kan
dat per veld alsnog kiezen.

Een veld dat je weglaat gaat ook echt uit het secret. Het alternatief, de template-waarde laten
staan, zou `changeMe123!` in een uitgerold secret zetten; `test_secret_edit.py` pint dat vast.

De controle gaat tegen het secret in **git**, niet tegen het cluster: dat is de laag waar ArgoCD
van uitrolt. Loopt het cluster daarvan af, dan is dat drift die je apart moet vaststellen.

Dit is wat `task generate-infrastructure-secrets-for-cluster` niet kan. Die slaat een secret dat er
al staat over, en dat is opzet: overschrijven zou élk veld erin roteren. Het enige alternatief was
het `.sops.yaml`-bestand weggooien en alles opnieuw laten genereren, en dat roteert Keycloak, MinIO
en PostgreSQL tegelijk. Daarom kent dit script per veld ook "laat staan".

Twee dingen die het anders doet dan `task decrypt-secret` en `task encrypt-secret`:

- **De sleutel komt uit het bestand.** Staat er al een versleutelde versie, dan wordt de recipient
  uit zijn SOPS-metadata gelezen en het bijbehorende sleutelbestand in `security/` gezocht.
  `task encrypt-secret` las `security/key.txt` hard, en versleutelde een sandbox-secret dus op de
  productiesleutel zonder dat iemand het zag.
- **De leesbare versie raakt de schijf niet.** Het gevulde secret gaat via stdin naar `sops`.
  `task decrypt-secret` schrijft hem uit, en laat hem staan als de stap erna faalt.

De logica zit in `secret_edit.py`; de sleutels, de recipients en het ontsleutelen komen uit
`key_rotation.py`, zodat er geen tweede set naast de rotatiemotor ontstaat.

## De geheimenscan

| bestand | doet |
|---|---|
| `scan-secrets.py` | de ingang: een boom, een lijst bestanden, of de hele historie |
| `secret_scan.py` | de regels, en waarom een AGE-kandidaat pas telt als `age-keygen` hem accepteert |
| `secret-scan-baseline.json` | de historietreffers waarvan het materiaal is ingetrokken: per regel de blob-SHA en de soort |

Hangt aan vier plekken: de `secret-scan`-hook in `.pre-commit-config.yaml`, de jobs `secret-scan`
en `secret-scan-history` in `.github/workflows/security.yml`, en `tests/test_secret_scan.py` (die
de boomscan ook draait, zodat elke omgeving die de suite draait de guard heeft).

De hele historie nalopen is een eigen gang, en die duurt minuten:

```bash
python3 scripts/scan-secrets.py --history                       # deze repo
python3 scripts/scan-secrets.py --history --tree <andere repo>  # een andere clone
```

Een volledige clone is daarvoor nodig; een shallow clone heeft geen historie om te lezen en meldt
CLEAN over bijna niets. De job `secret-scan-history` draait dit wekelijks en op aanvraag, met
`fetch-depth: 0`.

**De baseline.** De geschiedenis wordt niet herschreven, dus een ingetrokken sleutel blijft leesbaar. `secret-scan-baseline.json` trekt die treffers af, zodat de wekelijkse job groen kan zijn. Een regel erbij zetten is een beslissing: alleen als het materiaal is ingetrokken en de reden staat in het bestand. Twijfel hoort bij de beheerder.

Entries die niet meer voorkomen worden gemeld: ze kunnen weg. Dit faalt de run niet, het is huishouden.

**De bevindingen van de scanner gaan nooit naar git.** Niet als document, niet als bijlage,
ook niet samengevat tot aantallen en paden: dat is een routekaart naar geheimen die nog geldig
zijn zolang de opruiming loopt, en deze repo gaat naar GitHub. Ze horen op een intern kanaal.

Het script dwingt dat af door niets anders te kunnen: `report()` schrijft naar stdout en er is
geen vlag die de uitkomst in een bestand zet. Wil je hem bewaren, leid hem dan zelf om naar een
pad BUITEN de repo. `tests/test_secret_scan.py` pint dat vast, zodat zo'n vlag er niet ongemerkt
bij komt.

Dit gaat alleen over de bevindingen. De inventaris van WAAR cryptografie wordt toegepast --
de vindplaatsenlijst in `features/sops-sleutel-roteren.md` die de rotatieronde omzet --
hoort juist wel in git: BIO2 8.24.01 vraagt om die registratie.

## De gates op de coding rules

`docs/development/coding-rules.md` is de maatlat. Drie gates houden nieuwe overtredingen tegen
zonder dat bestaande code rood wordt, elk met een baseline die alleen kan krimpen. Twee ervan
staan hier als script; de derde, het layers-contract van import-linter, is configuratie in
`operations-manager/python/pyproject.toml` en draait met `task lint-imports`.

| bestand | doet |
|---|---|
| `lint_baseline.py` | regenereert `operations-manager/python/ruff-baseline.toml`: per bestand de ruff-regels die het nog overtreedt. Een default run haalt alleen weg; `--check` meldt verouderde regels; `--initial` schrijft een nieuwe baseline en weigert zodra er een staat |
| `check-code-conventions.py` | de ingang van de conventiecheck: de gate, `--update-baseline`, `--initial` en `--report` |
| `code_conventions.py` | de meting en de ratchet: Nederlandse identifiers, Nederlands commentaar en docstrings, functies met meer commentaar dan code, en commentaar dat geschiedenis draagt |
| `code-conventions-baseline.json` | per bestand de vier aantallen zoals ze waren |

```bash
task lint-baseline                  # een regel die een bestand niet meer overtreedt verdwijnt
task lint-baseline-check            # faalt op een verouderde regel
task code-conventions               # de conventiecheck (~17s over 1663 bestanden)
task code-conventions-baseline      # verlaagt de aantallen naar wat de code nu is
```

`check-code-conventions.py` importeert `opi` niet en draait, net als `scan-secrets.py`, op een
kale Python 3, dus die heeft de shebang en het x-bit wel:

```bash
python3 scripts/check-code-conventions.py
```

De conventiecheck herkent Nederlands met een woordenlijst en niets anders: een taaldetector zou
een afhankelijkheid en een kans zijn waar een reviewer een reden nodig heeft. De lijst bevat
alleen woorden die niet als Engels te lezen zijn, en een woord dat beide kan (`met`, `op`, `na`,
`pad`, `basis`) staat er niet in. Dat maakt de telling een ondertelling, en dat is voor een
ratchet de goede kant op. Andere strings dan commentaar en docstrings worden niet gemeten: de
tekst die een gebruiker ziet mag Nederlands zijn.

Geschiedenis in commentaar werkt net zo: een vormenlijst met "used to", "previously",
"formerly", "anymore", "was changed", een taakverwijzing `RC-<getal>` en een issueverwijzing
`#<2 tot 4 cijfers>`. "The old" en "no longer" staan er niet in; die zijn hier vaker domein dan
geschiedenis.

Een regel TOEVOEGEN kan alleen met de hand, en dat staat dan in de diff. `pyproject.toml` haalt
de baseline binnen met `extend`, dus de handgeschreven uitzonderingen staan daar in
`extend-per-file-ignores`: anders zou de een de ander overschrijven.
`tests/test_lint_baseline.py` faalt als de baseline een regel bevat die een bestand niet meer
overtreedt, zodat een opgeruimd bestand ook echt van de lijst gaat, en
`tests/test_code_conventions.py` pint de herkenning en de ratchet vast.

### Aantonen dat een opruimronde alleen tekst veranderde

`ast_equivalence.py` vergelijkt per bestand de AST tussen twee commits, met docstrings
weggelaten. Commentaar staat niet in de AST, dus een bestand waarvan alleen commentaar en
docstrings zijn herschreven komt als `SAME` uit de vergelijking; een gewijzigde string literal,
een verschoven statement of een hernoemde naam als `DIFFER`, met de functie erbij waarin het
verschil zit.

```bash
python3 scripts/ast_equivalence.py --base <ref> operations-manager/python/opi/utils/qr.py
python3 scripts/ast_equivalence.py --base <ref> --rename oud=nieuw <pad>...
```

`--rename old=new` hernoemt identifiers in de BASE-boom voordat hij vergelijkt, zodat een module
met vertaalde Nederlandse namen alsnog aantoonbaar verder onaangeroerd is: wat de tabel niet dekt,
blijft als verschil zichtbaar. Geef zo'n tabel per module mee, niet een tabel voor alle modules
samen: twee modules kunnen dezelfde oude naam naar een andere nieuwe hebben gezet.
`--head` staat default op de werkboom. `tests/test_ast_equivalence.py` pint het vast.

## De rest

| bestand | doet |
|---|---|
| `project_decrypt.py` | schrijft een projectbestand uit met alles ontsleuteld, om te kunnen nagaan hoe een project is ingericht |
| `generate_probe_spec.py` | genereert de probe-spec die `test_probe_spec_drift.py` vastpint |
| `orphan_deployments.py` | vindt deployments zonder project |
| `zad_map_platform.py` | schrijft `platform.json` voor de platformkaart uit de bestanden die git volgt, vóór elke image-build (`task zad-map`). Alleen de standaardbibliotheek, want CI draait hem als `python3`. Zie `docs/instructions/platform-json.md` |
| `build-preflight.sh` | weigert een bouw te starten met te weinig vrij geheugen |
| `bron-tag.sh` | de image-tag voor gegeven paden: de korte commit, met `-dirty-<hash>` bij ongecommit werk. Vult `SANDBOX_OM_TAG` in `Taskfile.yaml` |
| `calver-tag.sh` | de CalVer-tag voor gegeven paden: `{YYYY}.{MM}.{DD}.{HHMM}-{commit}` met `-dirty` bij ongecommit werk in die paden. Vult `IMAGE_VERSION` van `image-version`, `publish-operations-manager` en `publish-keycloak-image` |
| `pod-resources.sh`, `resourcequota-compare.sh` | resourceoverzichten uit het cluster |
| `renew-sandbox-cert.sh`, `certbot/` | het wildcard-certificaat voor de sandbox vernieuwen |
| `sandbox-forward.sh`, `traffic-generator.sh` | hulpjes rond een lopende sandbox |

## Aanroepen

Vanaf de repo-root, en dat is niet vrijblijvend: de vier rotatie-ingangen importeren `opi`, dus
ze draaien alleen in de omgeving van OPI. `python3 scripts/rotate-sops-key.py` stopt op
`ModuleNotFoundError: No module named 'pydantic'`. `uv run --project` zet die omgeving eromheen
zonder de werkmap te verplaatsen, zodat de paden in het commando paden vanaf de root blijven:

```bash
uv run --project operations-manager/python python scripts/rotate-sops-key.py --dry-run
```

Daarom dragen ze geen shebang en geen x-bit: er is geen interpreter die het alleen af kan, en een
`./scripts/rotate-sops-key.py` die dat wel belooft zou stranden.

`scan-secrets.py` is de uitzondering. Die importeert `opi` niet en draait op een kale Python 3
(dat is wat de CI-job en de pre-commit hook doen), dus die heeft de shebang wel:

```bash
python3 scripts/scan-secrets.py
```

Dat "kale" is de reden dat hier een eigen `.ruff.toml` staat. De config van OPI staat op
`target-version = "py314"`, en met die stand SCHRIJFT `ruff format` een `except (A, B):` om naar
de PEP 758-vorm `except A, B:`. In `opi/` is dat prima -- daar is de interpreter gepind -- maar
`scan-secrets.py` draait op de `python3` die de ontwikkelaar toevallig heeft, en op 3.13 en ouder
is die vorm een SyntaxError die elke commit weigert. `scripts/.ruff.toml` neemt daarom de hele
OPI-config over en zet alleen de target-version omlaag, zodat de formatter de haakjes laat staan.

Let op wat "de hele OPI-config" betekent: die geldt voor de HELE map en niet alleen voor
`scan-secrets.py`. Elk bestand hier wordt dus beoordeeld met de strenge regelset van OPI, ook een
script dat er al stond. Dat is waarom `orphan_deployments.py` een `# noqa: S603`/`S607` draagt op
zijn git-aanroep, net als de rotatiemodules hiernaast. Geen enkele poort draait `ruff` over deze
map -- de pre-commit hook staat op `^operations-manager/python/`, en de ruff-stap in CI op `opi/`
en `tests/` -- dus draai hem hier met de hand:
`cd operations-manager/python && uv run ruff check ../../scripts/`.
