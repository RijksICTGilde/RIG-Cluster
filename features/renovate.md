# Renovate: dagelijkse afhankelijkheidsupdates

Renovate draait als GitHub Action in `RijksICTGilde/RIG-Cluster` en maakt elke
ochtend PR's voor nieuwe versies van alles wat deze repo vastpint: Python, Go,
Maven, npm, Dockerfiles, Kubernetes-manifesten, remote kustomize-resources, de Taskfile
en `.tool-versions`.

## Wat er draait

| Onderdeel | Waar |
|---|---|
| Configuratie | `renovate.json` op de root |
| Workflow | `.github/workflows/renovate.yml` |
| Schema | dagelijks 6:00 UTC (per run maximaal 20 nieuwe PR's door `prHourlyLimit`, met `prConcurrentLimit` van 10 als echte rem), plus `workflow_dispatch`. Alleen de cron: GitHub start hem soms uren later, en een `schedule` in `renovate.json` zou dan elke branch tegenhouden |
| Token | repository secret `RENOVATE_TOKEN` |
| Dashboard | GitHub-issue "Dependency Dashboard" in `RijksICTGilde/RIG-Cluster` |

Het token is bewust niet `GITHUB_TOKEN`: PR's die daarmee worden gemaakt starten geen
andere workflows, waardoor `ci.yml` niet op de Renovate-PR's zou draaien.

## Dekking

| Bron | Waar | Manager |
|---|---|---|
| Python | `operations-manager/python/pyproject.toml` + `uv.lock` | `pep621` |
| Go | `images/e2e-allservices/go.mod`, `images/zad-waker/go.mod` | `gomod` |
| Maven | `images/keycloak-zad/extensions/*/pom.xml` | `maven` |
| npm | `operations-manager/python/static/js/package.json`, `presentation/reveal/package.json` | `npm` |
| Dockerfiles | 15 stuks in `images/`, `operations-manager/` | `dockerfile` |
| docker compose | `docker-compose.dev.yaml` | `docker-compose` |
| Kubernetes-manifesten | `image:` in `infrastructure/`, `bootstrap/` | `kubernetes` |
| Kustomize-overlays | `newName` + `newTag` in `infrastructure/`, `bootstrap/` | `kustomize` |
| GitHub Actions | `.github/workflows/*.yml` | `github-actions` |
| Tools | `.tool-versions` | `asdf`, plus de generieke annotatie voor wat `asdf` niet kent (`age`, `task`, `mc`) |
| Gereedschap in CI | `.github/actions/install-tools` installeert uit `.tool-versions` | zie "CI installeert uit `.tool-versions`" |
| Images die OPI uitrolt | `opi/services/catalog/<dienst>/images.yaml` | custom manager |
| Gevendorde frontend-JS | `operations-manager/python/static/js/package.json` | `npm` |
| Remote kustomize-resources | versies in de raw.githubusercontent-URL's | custom manager |
| Taskfile | de CNPG-URL (patch en het `release-X.Y`-segment), de snapshot-CRD-URL, de argocd-operator-versie | custom manager |
| kind-node | `bootstrap/sandbox/kind-config.yaml` en `vars.KIND_VERSION` in de Taskfile | custom manager + annotatie |
| Alles met een `# renovate:`-annotatie | elk yaml-bestand, de Taskfiles, `scripts/*.sh` | generieke custom manager |
| Versies in een Dockerfile-ARG | `ARG <NAAM>_VERSION` met een `# renovate:`-annotatie | preset `customManagers:dockerfileVersions` |
| De themajar van keycloak-zad | de versie in de download-URL | custom manager |

Een nieuwe meting doe je met een dry-run, zie onderaan.

De actions staan op een commit-SHA met de versie als commentaar erachter
(`uses: actions/checkout@11d5960... # v4`). Renovate leest dat commentaar als de huidige
versie en schrijft bij een update zowel de SHA als het commentaar mee.

## Hoe een update binnenkomt

Een net gepubliceerde versie wacht eerst zeven dagen (`minimumReleaseAge`), zodat een
ingetrokken of gecompromitteerde release de kans krijgt om op te vallen voordat wij hem
binnenhalen.

Dat wachten is sinds RC-486 onvoorwaardelijk: `internalChecksFilter` staat op `strict`, de
standaard van Renovate zelf. Onder de `flexible` die hier stond koos Renovate alsnog de
nieuwste versie als ELKE kandidaat te jong was, en maakte hij daar een branch zonder
`pendingChecks` voor. De auto-merge-groepen hieronder mergen zo'n branch dan zonder dat er
iemand aan te pas komt, en dan heeft de cooldown precies in het geval waarvoor hij bedoeld
is niets gedaan.

Patch en minor komen gegroepeerd per ecosysteem: een eigen PR voor python, go, maven,
npm, dockerfile, kubernetes, github actions, tool-versions en remote manifests. Dat is
met opzet geen enkele grote PR, want dan blokkeert een rode Python-update een
Dockerfile-update.

Een major wordt geen PR. Die staat op het Dependency Dashboard onder "Pending
Approval" met een checkbox. Zet je dat vinkje, dan maakt Renovate bij de volgende run de
PR. Dat is de goedkeuringsstap: een major vraagt om een migratie, en die hoort een mens
te plannen.

Auto-merge geldt sinds RC-369 alleen voor het bouwgereedschap: patch en minor op de GitHub
Actions, op `.tool-versions` en op de tools die een Dockerfile via een ARG pint, en pas nadat de
required checks groen zijn. Dat is laag B van
de patchstrategie in `features/security-scanning-pipeline.md`. Een digest-update is een verplaatste tag en gaat niet
mee. Al het andere, en elke major, blijft een merge die een mens doet.

## Een versie in een Dockerfile-ARG

Een `ARG SOPS_VERSION=v3.13.2` die daarna in een `curl`-URL belandt, ziet Renovate niet:
hij kent `FROM`, `image:` en lockfiles. De annotatie erboven maakt hem wel zichtbaar.

```dockerfile
# renovate: datasource=github-releases depName=getsops/sops
ARG SOPS_VERSION=v3.13.2
```

De vorm komt van de preset `customManagers:dockerfileVersions`, die in `extends` staat:

```
# renovate: datasource=<ds> depName=<naam> [versioning=<v>] [extractVersion=<regex>]
ARG <NAAM>_VERSION=<versie>
```

- `extractVersion` haalt de versie uit een tag met een voorvoegsel, zoals
  `^kustomize/v(?<version>.+)$` of `^v(?<version>.+)$` als de ARG de `v` niet meeschrijft.
- `versioning` is nodig als de versie geen semver is. `minio/mc` tagt met
  `RELEASE.<datum>`, dus daar staat een `regex:`-versioning op de regel.

Een tool dat in meer dan een bestand staat (sops, kustomize, kubectl, yq, kopia, mc,
oauth2-proxy, openbao, rig-backup, trivy, de kind-node) gaat via `packageRules` in een
enkele PR, want een halve ophoging laat de checksumcontrole of een gelijkheidstest in het
andere bestand omvallen.

## Dezelfde annotatie buiten een Dockerfile

Sinds RC-566 geldt die annotatie overal: in elk yaml-bestand, in de Taskfiles en in
`scripts/*.sh`. Een generieke custom manager leest hem, en de regel ERONDER draagt de
versie. Waar op die regel de versie staat maakt niet uit: in een image-ref, achter een
`=`, of in een Task-default.

```yaml
  # renovate: datasource=docker depName=ghcr.io/cloudnative-pg/postgresql
  imageName: ghcr.io/cloudnative-pg/postgresql:17.11
```

```yaml
      # renovate: datasource=github-tags depName=projectcalico/calico
      CALICO_VERSION: '{{default "v3.28.2" .CALICO_VERSION}}'
```

De annotatie is de poort: zonder annotatie leest de manager de regel niet, dus een losse
regex per bestand is niet meer nodig. Dat vervangt de drie custom managers die er apart
waren voor `.tool-versions`, voor de scanners in `security.yml`/`aanvalsproef.yml` en voor
`task`.

`extractVersion` hoort erbij zodra de upstream een `v` in zijn tag heeft en de regel niet:
de generieke manager heeft geen `extractVersionTemplate` van zichzelf, want die zou voor de
helft van de annotaties verkeerd zijn.

## CI installeert uit `.tool-versions`

Een `curl` met een versie in zijn URL leest geen enkele manager. Daardoor liepen `kind` en
`kubectl` in de workflows maanden op 0.24.0 en 1.32.0 terwijl `.tool-versions` al op 0.27.0
en 1.32.3 stond.

`.github/actions/install-tools` is nu de enige weg:

```yaml
      - uses: ./.github/actions/install-tools
        with:
          tools: 'age sops kustomize'
```

De action draait `scripts/install_tools.py`, dat de versie uit `.tool-versions` leest, het
artefact ophaalt en de sha256 toetst tegen `.tool-checksums`. Een tool zonder som voor deze
architectuur wordt geweigerd, dus een ontbrekende regel kan nooit stil een ongetoetste
download worden. Waar de artefacten staan, staat in `scripts/tool_releases.py`: dezelfde
tabel die `renovate_checksums.py` gebruikt.

`operations-manager/python/tests/test_workflow_tool_pins.py` weigert een download-URL met
een literale versie in `.github/`, en toetst dat elk gereedschap dat de action kan
installeren een pin en een som heeft.

De scanners (gitleaks, kube-linter, nuclei, kyverno) blijven een `curl`, want hun versie
staat als geannoteerde env-pin in de workflow en de URL noemt alleen `${VAR}`. Die vorm
leest de generieke manager wel.

## De images die OPI uitrolt

Een image-verwijzing in een manifestsjabloon of in `opi/core/config.py` ziet Renovate niet:
de kubernetes-manager leest alleen `infrastructure/` en `bootstrap/`. Daarop bleef
oauth2-proxy in de authorization wall op v7.7.1 staan terwijl CVE-2026-40575 voorbij kwam.

Elke dienst declareert zijn images nu in een `images.yaml` in zijn eigen pakket:

```yaml
oauth2-proxy: quay.io/oauth2-proxy/oauth2-proxy:v7.15.6
```

Een tweede generieke manager leest die bestanden; de naam komt uit de regel zelf, dus er
hoeft geen annotatie bij. De sjablonen halen het image via de Jinja-global
`{{ image('oauth2-proxy') }}`, de code via `platform_image()`, en de settings
`OPENBAO_IMAGE`, `BACKUP_IMAGE`, `SLEEP_MODE_WAKER_IMAGE`, `DB_CONSOLE_PGWEB_IMAGE` en
`DB_CONSOLE_DBGATE_IMAGE` nemen hun default daaruit en houden hun env-override.

Een override in een overlay die alleen de default herhaalt hoort weg: anders hoogt Renovate
de default op en blijft het cluster op de oude versie staan. Het rcr-pad is geen reden om
hem te laten staan, want de image-rewrite zet dat pad zelf.

`TestPlatformImages` in `test_image_layer_guard.py` weigert een image-ref als literal in
`manifests/**/*.jinja` of `opi/**/*.py`, op een korte lijst voorbeelden na.

Een autouse-fixture (`tests/platform_image_fixtures.py`) rendert vaste testversies, zodat
een ophoging in een `images.yaml` geen golden file en geen assert raakt.

## De gevendorde frontend-bibliotheken

chart.js, chartjs-plugin-annotation, mermaid, htmx, idiomorph, swagger-ui-dist en redoc
staan in eigen beheer onder `operations-manager/python/static/`, zodat de CSP geen externe
host hoeft toe te staan. Hun versies stonden alleen als tabel in `static/HERKOMST.md`.

Ze staan nu exact gepind in `static/js/package.json` met de lockfile, dus de `npm`-manager
vindt ze. `scripts/vendor_static.py` haalt per bibliotheek het bestand uit het npm-tarball
van de versie die de lockfile oploste, toetst het tarball tegen de `integrity` daarvan en
legt in `.vendored-checksums` vast wat het schreef. Een bestand waarvan de vastgelegde
versie al de gepinde is, wordt niet opnieuw opgehaald.

`tests/test_vendored_static.py` weigert een bestand dat van die vastlegging afwijkt, en een
vastlegging die van de lockfile afwijkt.

Mermaid blijft bewust op 10, met `allowedVersions` in `renovate.json`.

`operations-manager/python/tests/test_dockerfile_downloads_hebben_een_checksum.py` bewaakt
dat elke `ARG <NAAM>_VERSION` een annotatie heeft, in een `FROM` wordt gebruikt, of met een
reden in de uitzonderingslijst staat.

## De sommen gaan in dezelfde PR mee

Sinds RC-294 staat naast elke binary-download een literale sha256 per architectuur.
Renovate werkt die niet bij, dus een PR die alleen de versie ophoogt zou falen op
`sha256sum -c`. `scripts/renovate_checksums.py` schrijft ze mee: Renovate draait het als
`postUpgradeTasks` over de branch, en `RENOVATE_ALLOWED_COMMANDS` in `renovate.yml` laat
precies die commando's toe (dat script en `vendor_static.py`, elk op een exacte regex).
Hetzelfde script houdt `.tool-checksums` gelijk aan `.tool-versions`.

Het script leest per gereedschap het checksumbestand dat het project zelf bij de release
publiceert (`checksums.txt`, `<artefact>.sha256sum`, een `.sha256` met alleen de som, of de
hashtabel van yq). Publiceert een project niets (helm-diff, code-server, de themajar van
keycloak-zad), dan rekent het de som uit over het artefact en zegt dat in zijn uitvoer. De
bronnen staan in de tabel `RELEASES` bovenin het script; een nieuw gereedschap met een
checksum-ARG hoort daar een regel te krijgen.

### Alleen de som van een gewijzigde versie

Het script raakt alleen de sommen aan van een gereedschap waarvan de `ARG <NAAM>_VERSION`
in deze werkboom wijzigt, gemeten met `git diff HEAD`. Renovate schrijft de ophoging in de
werkboom voordat het de postUpgradeTasks draait en commit pas daarna, dus dat is precies
wat deze branch ophoogt.

Die afbakening is er om de grendel van RC-294 niet te ontwapenen. Voor helm-diff,
code-server en de themajar is er geen tweede bron, dus rekent het script de som uit over de
bytes die het downloadt. Zou het dat op elke branch voor elk gereedschap doen, dan werd een
upstream dat zijn artefact onder een bestaande tag vervangt stil opnieuw gepind in plaats
van luid gestopt door `sha256sum -c`. Het scheelt ook de honderden MB's die het anders op
elke branch zou downloaden.

`vendor_static.py` werkt op dezelfde manier: wat al op de vastgelegde versie staat haalt
het niet opnieuw op, dus een branch die geen van die pakketten raakt kost niets.

`postUpgradeTasks` staat daarom bewust op het hoogste niveau en niet in een
`packageRules`-regel met `matchFileNames`. Dat laatste zou de poort op de verkeerde plek
leggen: Renovate neemt de branch-config uit `upgrades[0]`
(`workers/repository/updates/generate.js`), dus in een gegroepeerde branch zoals die van
`minio/mc` (`.tool-versions` plus `images/mc/Dockerfile`) hangt het van de sorteerorde af of
de regel meekomt, en dan blijven de sommen stil achter. Bovendien dekt het niets binnen een
Dockerfile-branch: een sops-ophoging zou de som van code-server nog steeds herpinnen.

Met de hand draaien kan ook, en is de snelste controle na een ophoging:

```bash
python3 scripts/renovate_checksums.py images/mc/Dockerfile # na je eigen wijziging
python3 scripts/renovate_checksums.py --alles              # alles doorrekenen
```

Het script toetst geen handtekening bij de release. Dat blijft handwerk, zie
`images/README.md`.

## De rcr-paden

De odcn-overlays verwijzen naar `rcr.rijksapps.nl/<proxy>/...` in plaats van naar de
upstream registry. Dat moet zo blijven: de admission rewrite op ODCN vraagt dat pad,
anders blijft ArgoCD eeuwig OutOfSync.

Renovate zoekt de versie daarom op bij de echte bron en laat het rcr-pad in de PR staan.
De mapping staat in `renovate.json` als `overridePackageName`:

| rcr-proxy | echte bron |
|---|---|
| `rcr.rijksapps.nl/ghcr-rig/X` | `ghcr.io/X` |
| `rcr.rijksapps.nl/dockerhub-rig/X` | `docker.io/X` |
| `rcr.rijksapps.nl/k8s-rig/X` | `registry.k8s.io/X` |
| `rcr.rijksapps.nl/quay-rig/X` | `quay.io/X` |

Komt er een nieuwe proxy bij, voeg dan een `packageRules`-regel toe volgens hetzelfde
patroon. Zonder die regel zoekt Renovate de tags op bij `rcr.rijksapps.nl` zelf, en dat
levert niets op.

## Wat Renovate met opzet niet bijwerkt

- **Eigen images met een CalVer-tag** (`operations-manager`, `keycloak-zad`,
  `web-application-firewall`). De pin in de odcn-overlay is een deploybeslissing in git, die
  neemt een mens.
- **Eigen images zonder upstream-versiereeks** (`argocd-rig`, `zad-waker`,
  `rig-cmp-argo-kustomize-sops`, `kopia`). De sidecar staat sinds RC-348 op een digest; ophogen
  gaat met `task pin-cmp-image` en is een deploybeslissing, dus ook de digest-update blijft
  uit. `zad-waker` staat sinds RC-626 op een digest, met dezelfde reden: ophogen betekent
  publiceren, de digest zetten en OPI uitrollen. De Go- en npm-afhankelijkheden binnen
  `images/zad-waker/` volgt Renovate wel, via `gomod` en `npm`.
- **Lokale sandboxverwijzingen** (`localhost:5001/...`, `operations-manager:latest`): er
  is geen registry om een versie bij op te zoeken.
- **De policy-fixtures in `.github/aanvalsproef/`** en de gevendorde fork
  `operations-manager/python/vendor/pyrage`.
- **De Flux-HelmRelease `vault`** (`infrastructure/bootstrap/infrastructure/vault/controller`)
  op chart 0.24.1. Die staat in alle drie de clusterkustomizations uitgecommentarieerd en
  draait dus nergens; hij is daarom niet geannoteerd.
- **`archive/`**, de testmappen en `self-service-portal/` (een schets, geen app).

## Zwevende tags: gedekt

Geen image van derden onder `infrastructure/`, `bootstrap/`, `images/` of `scripts/` staat
nog op een tag die meebeweegt, en sinds RC-566 stelt Renovate er overal gewone patch- en
minor-PR's voor: `scripts/setup-kind-registry.sh` en de `imageName` van de platformdatabase
hebben nu een `# renovate:`-annotatie, die de generieke manager leest.
RC-348 pinde `rig-cmp-argo-kustomize-sops` en `rig-backup`, RC-353 de images van derden.
`TestVasteVersies` in `operations-manager/python/tests/test_image_layer_guard.py` houdt dit
vast en noemt per uitzondering de reden.

De kale major-tags van een eigen database (`postgres-17`, `postgres-18`) staan sinds RC-638
in de `images.yaml` van het platform, zodat de scan ze ziet en Renovate ze leest. Renovate
zet daar de update op uit (`matchCurrentValue` op een kale major, `enabled: false`): de
major kiest de klant, en vastpinnen op een minor laat elke eigen database zonder eigen
image herstarten. Dat is een apart besluit.

## Wat nog niet gedekt is

Renovate kan hier niets zinnigs voorstellen; elk van deze punten is een eigen vervolgtaak:

- De twee VS Code-extensies in `images/jupyterhub-user/Dockerfile`
  (`PYTHON_EXTENSION_VERSION`, `BASEDPYRIGHT_VERSION`). Renovate heeft geen datasource voor
  de extensiemarktplaats, dus die blijven handwerk. Ze staan met die reden in de
  uitzonderingslijst van de test.
- `mc` in `.tool-versions`: volgt `MC_VERSION` uit `images/mc/Dockerfile`, en dat is een
  MinIO RELEASE-datum.
- `aquasecurity/trivy-action` in `security.yml` is op een kale SHA gepind, zonder
  `# vX.Y.Z` erachter. Renovate meldt `unversioned-reference` en laat hem staan. Zet de
  versie in een commentaar achter de SHA en hij gaat wel mee. De trivy-VERSIE die die
  action gebruikt is wel gedekt, via de annotatie op `TRIVY_SCANNER_VERSION`.
- **external-dns staat met een `allowedVersions` op `<v0.22.0`.** Versie 0.22 haalde de
  ingebouwde transip-provider eruit, en `--provider=transip` geeft op v0.23.0 een fatal bij
  het parsen van de vlaggen. Verder dan 0.21 vraagt dus een migratie naar de
  webhook-provider: een eigen taak. external-dns staat alleen in de odcn-overlay, dus de
  sandbox vangt dit niet.
- **byte-buddy staat op de mainline-versielijn** (`allowedVersions` op drie cijfers). Naast
  1.17.7 bestaat een 1.18.15-jdk5, de JDK5-compatibele artefactlijn, en die leest als
  nieuwer.

## Van GitHub naar de ontwikkeling

Ontwikkeling gebeurt op Forgejo main; GitHub main krijgt de releases. Een Renovate-PR
wordt op GitHub gemerged en komt met de eerstvolgende terugmerge van GitHub main naar
Forgejo in de ontwikkeling terecht. Renovate opent dus geen PR's op Forgejo.

## Handstap bij het inrichten

Een beheerder van `RijksICTGilde/RIG-Cluster`:

1. maakt een token aan, bij voorkeur een GitHub App, anders een fine-grained PAT met
   resource owner `RijksICTGilde`, alleen voor deze repo, met deze rechten:

   | Recht | Niveau | Waarvoor |
   |---|---|---|
   | Contents | read and write | branches pushen |
   | Pull requests | read and write | PR's openen en bijwerken |
   | Issues | read and write | het Dependency Dashboard |
   | Workflows | read and write | updates in `.github/workflows/` |
   | Commit statuses | read and write | de status check op een Renovate-branch |
   | Dependabot alerts | read | versnelde PR's bij een kwetsbaarheid |
   | Administration | read | branch protection lezen (optioneel) |

2. zet dat als repository secret `RENOVATE_TOKEN`;
3. start de workflow één keer met `workflow_dispatch`.

Daarna verschijnt het Dependency Dashboard als issue.

Verloopt een fine-grained PAT, dan meldt de workflow dat als issue op de repo; zie "Als
Renovate stilvalt" hieronder.

Ontbreekt Commit statuses, dan pusht Renovate de eerste branch, krijgt een 403 op de
status check en breekt de hele run af met "Repository has changed during renovation".
De run is dan toch groen. Er komt geen PR en het dashboard blijft op de vorige stand
staan. Dat is de stille groene run die buiten de melding hieronder valt: de job faalt niet,
dus de `if: failure()`-stap komt niet aan de beurt.

## Als Renovate stilvalt

Een run die faalt laat een issue achter in `RijksICTGilde/RIG-Cluster`, met het label
`renovate-watch` en de link naar de run. De workflow doet dat met
`scripts/renovate_watch.py` in een stap met `if: failure()`, dus elke oorzaak telt mee, niet
alleen een verlopen token. Bestaat het issue al, dan komt er een commentaar bij in plaats van
een tweede issue.

Voor de Renovate-action draait hetzelfde script één controle: het leest de header
`github-authentication-token-expiration` uit `GET https://api.github.com/rate_limit` met
`RENOVATE_TOKEN`. Verloopt het token over minder dan 14 dagen, dan opent of werkt het script
hetzelfde issue bij met de verloopdatum. Een 401 op die aanroep is zelf een melding: het
script meldt het ongeldige token op het issue en laat de stap falen.

Die verloopcontrole geldt alleen voor een fine-grained PAT. Een classic token en een GitHub
App-token sturen de header niet mee, en dan doet het script niets. Zodra `RENOVATE_TOKEN` een
App-token is (zie de handstap), vervalt deze controle en blijft alleen de `if: failure()`-stap
over.

Het issue komt op de repo, niet automatisch op het ZAD-bord: `GITHUB_TOKEN` mag een issue niet
aan een org-project hangen. Het label `renovate-watch` maakt het vindbaar; staat er geen
auto-add op het bord, dan is toevoegen een handstap.

## De configuratie toetsen

```bash
npx --yes --package renovate renovate-config-validator --strict renovate.json

# Wat Renovate vindt, per bestand en per manager. Dit werkt zonder token.
npx --yes --package renovate renovate --platform=local --dry-run=extract

# Wat Renovate in deze repo vindt, zonder iets te schrijven.
# Zonder GITHUB_COM_TOKEN lopen de github-tags-lookups tegen de rate limit aan.
GITHUB_COM_TOKEN=<pat> LOG_LEVEL=debug npx --yes renovate --platform=local --dry-run=lookup
```

Elke rij uit de dekkingstabel moet minstens één afhankelijkheid opleveren. Een rij die
nul oplevert is een gat in de config, geen gegeven.
