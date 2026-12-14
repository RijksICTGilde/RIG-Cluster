# E2E + API tests (Playwright)

End-to-end tests that drive the real ZAD portal (wizard, API, delete flow) in a browser and
verify the outcome. There is a **ready-made base to build on** - fixtures already handle the
browser, authentication, screenshots and tracing. **Do not write your own browser launch or login
code**; take the fixtures below and go.

## TL;DR for adding a test

```python
# tests/e2e/test_my_thing.py
import pytest

pytestmark = [pytest.mark.e2e, pytest.mark.sandbox]   # or just [pytest.mark.e2e] for local mode

def test_dashboard_loads(sandbox_url, sandbox_page, capture):
    sandbox_page.goto(f"{sandbox_url}/dashboard")     # already logged in - no auth code needed
    sandbox_page.wait_for_load_state("networkidle")
    capture(sandbox_page, "dashboard")                # screenshot -> tests/e2e/artifacts/
    assert "Dashboard" in (sandbox_page.text_content("body") or "")
```

That's the whole setup. `sandbox_page` is an authenticated, traced, screenshot-on-failure browser
page. Run it with `task test-e2e-sandbox`.

## Two modes (pick the cheaper one that proves your point)

| Mode | Marker | Auth | Externals | Run | Use when |
|---|---|---|---|---|---|
| **Local (in-process)** | `pytest.mark.e2e` | pre-signed cookie for `test@example.com` (`auth_page`) | mocked (no DB/Keycloak/git/k8s) | `task test-e2e` | UI/form/wizard *flow* logic - fast, deterministic, no sandbox |
| **Sandbox (live)** | `pytest.mark.e2e` + `pytest.mark.sandbox` | pre-signed cookie for `admin@sandbox.rijksapp.dev` (`sandbox_page`) | the real running sandbox | `task test-e2e-sandbox` | proving a change actually works end-to-end + lands in Forgejo |

Twee sandboxsuites staan daarnaast nog een marker verder weg, omdat ze te lang duren voor
een gewone sandboxrun:

| Marker | Bestand | Wat het doet | Duur |
|---|---|---|---|
| `reallife` | `test_sandbox_reallife.py` | vijf projecten, semi-gelijktijdige mutaties via UI en API op hetzelfde projectbestand | ~15 min |
| `punt14` | `test_sandbox_punt14.py` | gerichte jacht op de intermitterende `deployment_not_found` uit de zad-cli (punt 14) | 9-25 min |

Elk heeft een eigen taak: `task test-e2e-sandbox-reallife` en `task test-e2e-sandbox-punt14`.
`task test-e2e-sandbox` sluit beide markers uit.

De punt-14-jacht is regelbaar met `PUNT14_RONDES` (rondes met `rollout=false`),
`PUNT14_RONDES_UITROL` (rondes met uitrol aan, minuten per stuk) en `PUNT14_METINGEN` (een
bestand waarin hij per ronde een meetregel schrijft -- pytest toont die van een geslaagde
test niet). Uitkomst van de laatste doorloop: `docs/reallife-run-2026-08-14-rc112.md`.

Both are excluded from the default `pytest` run (`addopts = ... -m 'not ... and not e2e'`), so they
only run when you select the marker. Prefer **local** unless you specifically need the live cluster.

Local interactive dev server (auth disabled, port 8111) for poking by hand:
`cd operations-manager/python && uv run python -m tests.e2e.testserver`.

## Reusable building blocks - use these, don't rebuild

All in `tests/e2e/conftest.py` (fixtures) and `tests/e2e/helpers/` (page objects / clients).

**Fixtures (just add them as test arguments):**

| Fixture | Gives you | Mode |
|---|---|---|
| `auth_page` | authenticated Playwright `Page` (local in-process app) | local |
| `app_server` | base URL of the in-process app | local |
| `sandbox_url` | live sandbox base URL (skips the test if `E2E_BASE_URL` unset) | sandbox |
| `sandbox_page` | authenticated `Page` on the live sandbox, **with per-test trace + on-failure screenshot** | sandbox |
| `sandbox_context` | the authenticated browser context (session-scoped) if you need your own page | sandbox |
| `forgejo` | read-only `ForgejoClient` to verify `projects/{name}.yaml` | sandbox |
| `shared_project` | het gedeelde project van deze run (`CreatedProject`), zie "Een project delen of een eigen project" | sandbox |
| `capture` | `capture(page, "label")` -> saves a named screenshot to the artifact dir | either |
| `artifact_dir` / `screenshot_dir` | output dirs for traces/screenshots | either |

**Helpers (`tests/e2e/helpers/`):**

- `wizard.py::WizardHelper` - create-project wizard page object (`open_create_wizard`,
  `fill_identity`, `fill_team`, `fill_component`, `click_next`, `submit_wizard`, ...). Also
  `_unique_project_name()` for collision-free names.
- `edit_modal.py::EditModalHelper` - drives detail-page modal edits.
- `project_actions.py::delete_project_via_ui` - drives the danger-zone delete modal.
- `forgejo.py::ForgejoClient` - `project_file_exists`, `get_project_yaml`, `wait_for_component`,
  `wait_for_project_gone`.
- `sandbox_api.py` - `read_api_key` (scrapes the per-project key from the details page),
  `add_component` (calls the v2 endpoint + polls the task, surfacing real failures),
  `delete_project_via_api` (force teardown / cleanup safety net).
- `step_up.py` - `fresh_step_up_session()` en `context_with_fresh_step_up(browser, sandbox_url)`:
  een ondertekende sessie of eigen browsercontext met een VERSE step-up-stempel, voor
  handelingen die er een vragen (een token uitgeven, het omgevingsvariabelen-venster). De
  gedeelde sandbox-context draagt die stempel niet, dus zonder deze helper strandt zo'n
  handeling in de OTP-dialoog. Maak de context vlak voor de handeling aan: de stempel
  veroudert na vijf minuten.
- `weesprojecten.py` - haalt een achtergebleven testproject weg zonder browser, over de
  webroute. Ook als `task sandbox:verwijder-weesproject NAAM=...`; zie "Een aanmaak die
  halverwege omvalt" hieronder.
- `sweep.py` - ruimt de testprojecten op die ouder zijn dan de drempel (standaard 24 uur) en
  de resten zonder projectbestand. Ook als `task sandbox:sweep-testprojecten`; zie "De sweep"
  hieronder.
- `cluster.py` - kubectl-wrappers om te meten wat er ECHT in het cluster staat
  (`secret_values`, `get_json_strict`, `resource_names`, `probe_in_pod`, ...) plus
  `run_psql` voor SQL tegen een databaseserver op het cluster, in een eigen pod. Het
  wachtwoord en het statement gaan daar over STDIN naar een `sh -s` in die pod, en niet als
  `--env`/argument; `_run_psql_once` schrijft op waar die argv allemaal terechtkomt.
- `zad_cli.py::ZadCli` - roept de zad-cli aan tegen de sandbox met een projectsleutel en
  geeft exitcode, stdout en stderr terug (`run(...)`, `assert_ok()`, `assert_faalt()`,
  `json()`). De CLI woont in een eigen repository en wordt hier niet meegeleverd:
  `skip_zonder_cli()` slaat over als hij niet op het PATH staat (`zad`, of `zadctl`, of het
  pad in `ZAD_CLI`), net zoals een sandboxtoets overslaat zonder `E2E_BASE_URL`. De modules die
  niet zonder hem kunnen zetten die skip op de MODULE (`skipif(cli_pad() is None, reason=GEEN_CLI)`),
  want een skip in een fixture die aan het project hangt maakt eerst een project op het cluster
  aan om daarna alles over te slaan.

## Een project delen of een eigen project

Een project aanmaken via de wizard kost minuten echte provisioning op de gedeelde sandbox
(namespace, realm, ArgoCD-applicatie, soms een database), en dat was het grootste deel van
de looptijd van de sandboxsuite. Daarom is er één gedeeld project per run: de
session-fixture `shared_project` in `tests/e2e/conftest.py`, met de prefix `e2edeel`,
aangemaakt bij het eerste gebruik en aan het eind van de sessie verwijderd.

Een module mag `shared_project` nemen als dit allemaal geldt:

- hij gebruikt de standaardvorm van `create_project_via_wizard` (één component `web`, geen
  extra services);
- zijn toetsen lezen alleen, of schrijven onder een naam die de module zelf uniek maakt, en
  zetten geen projectbrede instelling om;
- ze verwijderen niets, zetten niets in slaapstand, wekken niet, doen geen restore, kloon,
  rename of uitzetten;
- de module toetst niet de wizard zelf en meet niets dat een schoon project vraagt;
- geen toets telt iets in het project dat een andere module kan veranderen (aantal
  deployments, aantal leden, de inhoud van de AGE-blokken).

Twijfel is een eigen project. Houdt een module een eigen project, dan zegt hij dat met een
reden: `pytest.mark.own_project(reason="deletes the project")` in zijn `pytestmark`. Een
module mag beide doen (`test_sandbox_registry_ownership.py` deelt het ene project en maakt
het tweede zelf aan).

`tests/test_e2e_project_sharing.py` grendelt dit, als gewone unittest in de standaardrun:
een module die een aanmaakhelper aanroept zonder `own_project` met niet-lege reden is rood,
en een module die `shared_project` neemt zonder zelf aan te maken mag niet verwijderen. De
lijst met aanmaakhelpers staat daar op één plek, en een nieuwe helper in `helpers/` die de
wizardgang loopt en niet in die lijst staat is ook rood.

There is deliberately no separate cleanup registry: a suite that creates projects owns
their teardown in a module fixture's `finally`, calling `delete_project_via_api`. That
keeps the cleanup next to the thing that created it, and it runs even when the test
fails halfway.

### Een aanmaak die halverwege omvalt

Die `finally` heeft alleen de `CreatedProject` die de wizardhelper teruggeeft, en die komt
er pas bij SUCCES. Valt de aanmaak halverwege om, dan krijgt hij niets, terwijl het
PROJECTBESTAND er dan al staat: de aanmaaktaak schrijft het vroeg en valt pas later om, op
zijn eigen wacht tot de applicaties gezond zijn.

Dat bestand is de bron. De app-of-apps leest het en maakt de ArgoCD-applicaties er steeds
opnieuw uit aan, dus wat je op het CLUSTER weghaalt komt terug, `cluster.force_cleanup_project`
inbegrepen: die ruimt het cluster op en niet het bestand. Zo bleven er achterblijvers uit
augustus en september staan.

`lifecycle.py` ruimt dit nu zelf op. De naam wordt van de voortgangspagina gelezen VOORDAT
de uitkomst wordt beoordeeld (`naam_van_de_voortgangspagina` naast `assert_aanmaak_geslaagd`),
en valt er daarna iets om, dan verwijdert `ruim_mislukte_aanmaak_op` het project alsnog. Die
opruiming gooit zelf niets: ze loopt in een `finally` en mag de fout die de toets moet lezen
niet vervangen. Lukt ze niet (geen API-sleutel op de detailpagina), dan zegt het logboek welk
project blijft staan.

De vijf modules die hun eigen wizardgang lopen (`test_sandbox_invite_ui.py` en zijn
zusters) hadden hetzelfde gat en gaan nu door `naam_en_sleutel_na_de_wizard`, dezelfde
opruiming zonder het `CreatedProject` eromheen. Een toets in `tests/test_e2e_helpers.py`
grendelt dat: roept een e2e-module de losse stappen weer zelf aan, dan is het gat terug. De
meetbank `scripts/doorloop_rc108.py` doet dat wel, en met opzet: die wil het oordeel over de
uitkomst, maar laat een mislukt project juist STAAN om het te kunnen bekijken.

Het venster daarvoor, waarin de voortgangspagina de naam nog niet toont, is sinds RC-611
dicht: `lifecycle.cleanup_nameless_leftovers` onthoudt de listing van `zad-projects` voor de
wizardgang en verwijdert bij een fout wat erbij kwam. Daar hoeft dus geen naam voor bekend te
zijn. Dat dekt ook een Ctrl-C (de helper vangt `BaseException`, geen `Exception`). Vijf
`enval-`-wezen op 13 december kwamen hier vandaan: de modules die hun eigen wizardgang lopen
proberen het drie keer, en elke mislukte poging na de submit liet een project achter.

Voor een wees die er toch staat, bijvoorbeeld omdat de run hard is afgebroken:

```bash
task sandbox:verwijder-weesproject NAAM=test-ej1
task sandbox:verwijder-weesproject NAAM="test-ej1 test-vim"
```

Dat haalt het projectbestand weg en wacht tot het echt uit `zad-projects` verdwenen is: dat
bestand is de maat, niet het antwoord op de POST. Het volgt daarvoor de TAAK (het
voortgangsfragment ververst zichzelf alleen zolang die loopt), dus een weigering komt eruit
als de melding van OPI en niet als een wachttijd die afliep. Dat is hoe `rest4-dqp` zich
liet zien: zijn verwijdering strandde op een MinIO-gebruiker die niet meer bestond
("Policy detachment failed ... The specified user does not exist"), waarna een tweede gang
hem wel weghaalde.

Het gaat over de WEBroute `POST /projects/delete/{naam}`, en die is sinds RC-530 ook de
enige: de API-weg `DELETE /api/projects/{naam}` is weg. Wat die webroute eist
(sessiecookie, csrf-header uit de cookie, `Origin` op de host) staat in
`weesprojecten.py`.

### De sweep: alles ouder dan 24 uur

Het vangnet onder dit alles. Een delete die het portaal weigerde, een run die is afgebroken
en een ArgoCD-resource die nooit is opgeruimd blijven staan, en dat stapelt zich op: op 13
december stonden er 24 testprojecten en 46 ArgoCD-applicaties op de sandbox, de oudste 58
dagen, goed voor 5,6 GB van de 16 GB van de server.

```bash
task sandbox:sweep-testprojecten              # drempel 24 uur
task sandbox:sweep-testprojecten DROOG=1      # zeg wat er zou gebeuren, verander niets
task sandbox:sweep-testprojecten UREN=48      # andere drempel
```

`task test-e2e-sandbox` begint er zelf mee, want wat een vorige run achterliet vult de node
en dan stranden de tests van deze run op `Insufficient cpu`. Faalt de sweep, dan gaat de
suite toch door: hij is een vangnet en geen poort.

Vier regels houden hem weg van alles wat ertoe doet:

1. **Alleen een testproject.** Het projectbestand moet `E2E_PROJECT_MARKER` (`[zad-e2e]`) in
   zijn `description` dragen. `WizardHelper.fill_identity` zet dat merk erin, dus elk project
   van deze suite heeft het. De naamvorm `<voorvoegsel>-<3 tekens>` is géén kenmerk: die
   heeft elk project op het platform. Vervangt een toets een beschrijving, dan neemt hij het
   merk mee (`test_sandbox_reallife.py`).
2. **Alleen oud en ongebruikt.** De leeftijd komt uit het EERSTE commit van het projectbestand
   in `zad-projects` en moet boven de drempel liggen; is het bestand binnen die drempel nog
   gewijzigd, dan is het in gebruik en blijft het staan. Een project van de run die nu loopt
   gaat er dus nooit aan.
3. **Nooit een platformonderdeel.** Op het cluster tellen alleen namespaces met het label
   `created-by=operations-manager` en alleen ArgoCD-resources met een `project`-label mee, en
   `is_platform_namespace()` sluit `rig-system`, `rig-ron` en `rig-backup-destination`
   bovendien uit. Wat geen `project`-label draagt, zoals de `zad-*`-AppProjects, wordt nooit
   aangeraakt.
4. **Nooit een ander cluster.** De taak geeft `--kube-context kind-rig-sandbox` mee, zodat
   kubectl niet leunt op de huidige context, die een parallelle sessie kan omzetten (op 3
   december 2026 ging een apply daardoor naar de productie-API). Zonder die vlag, en ook bij
   een lege projectlijst, raakt de sweep het cluster niet aan: elke tenant-namespace van een
   ander cluster draagt hetzelfde label en zou dan een rest lijken.

Verwijderen gaat dezelfde weg als `weesprojecten`: via het portaal, met het projectBESTAND
als maat. Daarna ruimt de sweep de halve resten op, de namespaces en ArgoCD-resources waarvan
het projectbestand weg is (op 13 december: namespace `rig-rl437-56m` zonder app of
AppProject, en app `enval-33q-project` zonder namespace of AppProject). Elke run logt wat hij
verwijderde en wat bleef staan, met de reden.

De selectie zelf staat los van alle IO (`sweep.select_projects` en
`sweep.select_cluster_leftovers`) en wordt in `tests/test_e2e_helpers.py` getoetst, in de
gewone run: een sweep die op de sandbox het verkeerde kiest, verwijdert iets dat iemand nog
nodig had.

## Do / Don't

- **Do** take `sandbox_page` / `auth_page` - they are already logged in. **Don't** call
  `browser.new_context()`, add cookies, or script a Keycloak login in a test.
- **Do** verify against Forgejo (`forgejo` fixture) - the committed project file is the source of
  truth. **Don't** assert on deployment/pod health unless that's the point of the test.
- **Do** reuse `WizardHelper` / helpers. **Don't** hard-code DOM selectors in the test if a helper
  already encapsulates them.
- **Do** reach a form control with `veldbesturing(page, pad)` (or `veldbesturing_eindigend_op`
  for a service-config field, whose path carries a `_services-config/...` prefix).
  **Don't** write `page.locator("[name='...']")` and `fill()` it: under NLDD that resolves to
  the custom element (`<nldd-text-field>`), and `fill()`/`input_value()` on it is a hard error
  ("Element is not an `<input>`"), not an empty field. This cost a whole suite its setup.
- **Don't** wait for `networkidle` after an action that lands on a page which polls itself
  (the progress page after creating a project polls with htmx, so the network never goes
  idle and the wait always times out). Wait for the landing itself - `submit_wizard()` does.
- **Do** name projects with `_unique_project_name()` and register cleanup. **Don't** leave test
  projects on the sandbox.
- **Do** keep new tests behind the right marker(s) so they never run in the default suite.
- **Do** geef een wachtwoord of token over stdin mee, nooit als argument: `run_psql` doet dat
  met zijn script, `docker login` met `--password-stdin`. En zet de waarde van zo'n vlag niet
  in de tekst van een assertie (`ZadCli` maskeert hem, zie `leesbare_argv`), want die tekst
  komt in het pytest-verslag en in de uitvoer van de CI-stap.
- **Do** zet `pytest.mark.timeout(...)` in de `pytestmark` van een module die langer dan
  vijf minuten kan doen over een toets OF over het opzetten van zijn fixtures.
  `task test-e2e-sandbox` draait met `--timeout=300`, en dat budget geldt ook voor de SETUP
  van een module-fixture: zonder eigen marker eindigt een aanmaakwacht van 600s op
  "Timeout (>300.0s) from pytest-timeout" en wordt de hele module ERROR.
- **Do** weet wat een ruimere `create_timeout` wel en niet koopt, want de knop staat aan de
  CLIENT-kant. In beide wizardhelpers (`create_project_with_services` en
  `create_project_via_wizard`) gaat hij naar twee wachten: de wacht tot de AANMAAKTAAK klaar is,
  en daarna de wacht tot de applicaties gezond zijn. Die eerste is begrensd door de server en
  niet door jou: de taak geeft per ArgoCD-applicatie na 300s op
  (`opi/manager/project_manager.py:3525`) en legt zichzelf dan als mislukt vast. Wat het WEL
  koopt is dat de fout die de toets leest de REDEN van de server is en niet je eigen time-out,
  en zo is de vertraagde ServiceAccount van RC-229 gevonden.
  **Don't** gebruik hem dus om een storing weg te wachten.

## Reference example

`tests/e2e/test_sandbox_flows.py` is the canonical lifecycle: create via UI -> add component via
API -> delete via UI, each verified against Forgejo, plus `test_version_endpoint`. Copy its shape.

### When the project file is not the whole answer

`tests/e2e/test_sandbox_repetitie.py` covers the two things the second dress rehearsal
(`docs/generale-repetitie-2026-08-13.md`) had to prove, and both need an assertion that Forgejo
cannot give:

- **A refused action must report itself in the task's own `status`.** The refusal happens in the
  work, not in the HTTP response (that is a plain `202`), so the outcome is only readable from
  `GET /api/tasks/{id}`. Polling the *file* would show nothing changed and call that success -
  which is exactly how the fault this guards against stayed invisible.
- **A setting that only exists once it is rendered.** The TLS override per deployment-component
  is stored on the deployment-component layer *and* has to come out as an annotation on one
  deployment's ingress and not the other's. The file proves where it is stored; only
  `kubectl get ingress` proves what it produced. The helper there degrades to a `skip` when
  kubectl is absent, so the file-level assertions still run.

The rule of thumb: assert against Forgejo for *what was stored*, against the task endpoint for
*how it ended*, and against the cluster for *what it rendered*. Reaching for a `sleep` in place
of any of the three is what makes a test green through a broken run.

### When the cluster object is still not the answer

`tests/e2e/test_sandbox_tls_override.py` (RC-96) goes one step further than the ingress
annotation above: for a *certificate*, neither the project file nor the ingress is the
proof -- the proof is the certificate a client is handed on the connection. It walks the
whole chain per deployment (file -> ingress -> `kubernetes.io/tls` secret -> a real TLS
handshake with SNI via `openssl s_client`) and compares a self-signed certificate against
the platform's Let's Encrypt wildcard.

The trap it encodes: **pick the port the ingress listens on**. On the dev server Caddy owns
443 and Kind publishes the ingress on 8843, and Caddy terminates TLS with that same
wildcard -- so a handshake on 443 reports the platform certificate for every host, and the
first run of that suite failed on a deployment whose file, ingress and secret were all
correct. The module probes the Kind ports first (`E2E_TLS_ENDPOINT` overrides).

### When only an outside caller can see the fault

`tests/e2e/test_sandbox_restore_van_buiten.py` walks the whole restore road the way the
zad-cli walks it: create a project with a database and a bucket, back it up, take the
reference name **out of the read endpoint**, and restore with it. Two rounds of fixes
(RC-81, RC-82) were unit-tested green while the road stayed impassable, because the
read side and the write side were each tested against their own idea of the name and
never against each other. The suite asserts the handover: the name a caller can read is
a name the restore route accepts, for both kinds, plus the failure classification
(`InvalidTarget`) that only appears once the restore gets far enough to reach the
destination gate.

### When the same wall stands on three roads

`tests/e2e/test_sandbox_publish_on_web.py` (RC-103) guards the regression that stopped the
zad-cli: `publish-on-web` could not be enabled through any of the three write routes
(`PUT .../services/publish-on-web/config/component/{name}`, `PATCH .../components/{name}`,
`POST .../components`), because the gate for implicit service selection sent the caller to a
project layer the service does not have.

The shape worth copying: **one fresh project per route.** All three roads pass through the
same gate, and the first one that succeeds enrols the service at project level - after which
the other two never reach the gate again and would be green on the broken build too. Three
projects cost three creates (~6 minutes for the module), and that is the price of measuring
what the test claims to measure.

### Een onleesbaar secret is geen ontbrekend secret

`tests/e2e/test_sandbox_unreadable_secret.py` (RC-583) neemt `get` op secrets weg uit de
ClusterRole `namespace-manager` en ververst dan een project: de taak moet FALEN, en er mag
geen nieuwe commit op het database-secret in `zad-deployments` komen. Een unittest bewijst
dat de connector gooit; alleen een cluster bewijst dat de verwerking daarna stopt in plaats
van een nieuw wachtwoord vast te leggen.

De vorm om over te nemen: het recht gaat in de teardown van een fixture terug, want de hele
sandbox hangt eraan. De toets staat daarom ook op `serial`.

## How to run

```bash
task test-e2e            # local in-process, no sandbox needed
task test-e2e-sandbox    # against the live sandbox (sets the env vars below)

# Direct (sandbox):
cd operations-manager/python
E2E_BASE_URL=https://zad.sandbox.rijksapp.dev \
E2E_SECRET_KEY=sandbox-dev-secret-key-fixed-for-stable-sessions-32min \
FORGEJO_URL=https://forgejo.sandbox.rijksapp.dev \
uv run pytest tests/e2e/test_sandbox_flows.py -m "e2e and sandbox" -v
```

Chromium is installed on demand by the Taskfile targets (`uv run playwright install chromium`).

## Configuration (env vars)

| Var | Default | Purpose |
|---|---|---|
| `E2E_BASE_URL` | (unset - sandbox tests skip) | Portal base URL. Set to the sandbox URL to run sandbox tests. |
| `E2E_SECRET_KEY` | `sandbox-e2e-test-secret-key-min32chars` | **Must** equal the sandbox's real `SECRET_KEY` (`sandbox-dev-secret-key-fixed-for-stable-sessions-32min`) so the pre-signed cookie validates. The Taskfile sets this. |
| `FORGEJO_URL` | `https://forgejo.sandbox.rijksapp.dev` | Forgejo host for verifying project files. |
| `FORGEJO_USER` / `FORGEJO_PASSWORD` | `rig-admin` / `admin1234` | Forgejo basic-auth. |
| `FORGEJO_PROJECTS_REPO` | `rig-admin/zad-projects` | Repo holding `projects/{name}.yaml`. |
| `FORGEJO_VERIFY_SSL` | `true` | Set `false` to skip TLS verification. |
| `E2E_ARTIFACT_DIR` | `tests/e2e/artifacts` | Where traces + event screenshots are written. |
| `E2E_TRACE` | `1` | Playwright tracing (screenshots of every action). Set `0` to disable. |

## Authentication (why there is no login code)

Tests authenticate with a **server-side session** (see `server-side-sessies.md`). The
fixture creates the session content server-side - locally in the test server's in-memory store,
on the sandbox as a row in the `sessions` table (`make_session_cookie` in
`tests/e2e/helpers/sandbox_api.py` writes it via a psql pod) - and injects a cookie carrying only
the signed session id into the browser context. No Keycloak round-trip, no login form. This is why
tests never contain auth code: it lives once, in the `auth_page` / `sandbox_page` fixtures.

Trade-off: sandbox mode depends on `E2E_SECRET_KEY` matching the running sandbox `SECRET_KEY`. A
future **real-login fixture** (admin/admin1234 against the Keycloak form, which the `sso-support`
realm shows) would remove that dependency and enable a dedicated test user - see "Adding a test
user" below.

## Screenshots and traces of events

Three layers, all under `E2E_ARTIFACT_DIR` (sandbox mode):

- **Per-test trace** (`trace-<test>.zip`): screenshot of every action.
  View: `uv run playwright show-trace tests/e2e/artifacts/trace-<test>.zip`.
- **Named event screenshots**: `capture(page, "label")` -> `<test>-<label>.png`.
- **On-failure screenshot** (`FAILED-<test>.png`): automatic when a sandbox test fails.

## Adding a test user (future)

Add a second Keycloak user to the sandbox realm config, add its email to `ALLOWED_EMAILS` in the
sandbox configmap, then either add a `SANDBOX_TEST_USER`-style constant and create its session with
`make_session_cookie` (the server-side session, not just a signed cookie), or
implement the real-login fixture mentioned above.

## Known constraints on the current sandbox

- **Component-add requires current OPI code on the sandbox.** Older builds wrote `components[].path`
  as the string `"/"`, which the v2 schema rejects (`path` must be an array). Fix is in
  `opi/services/project_utils.py` (`build_component_config` emits `[{"match": path}]`). A stale pod
  fails `test_add_component_via_api` with "components/N/path: '/' is not of type 'array'". Check
  `curl <sandbox>/version` to confirm the running build.
- **UI delete of an unhealthy project is slow.** The web delete is synchronous and force-less; it
  removes the project file only once ArgoCD teardown succeeds. The test uses
  `nginxinc/nginx-unprivileged:stable-alpine` (listens on 8080, non-root) so the pod is healthy and
  teardown is quick. Change `_RUNNABLE_IMAGE` in `test_sandbox_flows.py` if needed.

## See also

- `features/version-endpoint.md` - the `/version` endpoint used to confirm which build is running.
