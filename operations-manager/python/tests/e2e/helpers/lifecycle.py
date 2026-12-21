"""
Shared project-lifecycle helpers for sandbox E2E tests.

Creating a project through the real wizard (and discovering its technical name,
API key and first deployment) is needed by both the lifecycle suite
(test_sandbox_flows.py) and the real-life suite (test_sandbox_reallife.py), so
the logic lives here instead of in one test module.
"""

from __future__ import annotations

import contextlib
import logging
import os
import re
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING

from playwright.sync_api import expect
from tests.e2e.helpers import cluster, sandbox_api
from tests.e2e.helpers import wizard as wizard_helpers
from tests.e2e.helpers.step_up import fresh_step_up_session
from tests.e2e.helpers.wizard import WizardHelper

if TYPE_CHECKING:
    from collections.abc import Generator

    from playwright.sync_api import Page
    from tests.e2e.helpers.forgejo import ForgejoClient

logger = logging.getLogger(__name__)

#: Dezelfde omgevingsvariabele die de sandboxmodules voor hun eigen opruiming lezen, zodat
#: een cluster met een eigen certificaat niet juist in het foutpad onbereikbaar wordt.
API_VERIFY_SSL = os.environ.get("E2E_API_VERIFY_SSL", "false").lower() in ("1", "true", "yes")

# The E2E test workload image. The platform forces a hard non-root securityContext on
# every component pod: runAsUser: 1001, runAsNonRoot, drop ALL capabilities, and the
# generated probe is a tcpSocket on port 8080. So the image MUST run cleanly as an
# ARBITRARY UID (1001) and listen on TCP 8080, or the pod CrashLoopBackOffs and never
# becomes Healthy -- which makes create tests wait out wait_for_project_apps_healthy
# (~4 min) and the non-force UI delete drag on ArgoCD teardown.
#
# Use the purpose-built e2e-allservices workload: a tiny static Go binary built to
# exactly this contract -- distroless-static, holds no writable state, runs fine as an
# arbitrary UID (1001) and binds :8080 immediately, so the tcpSocket probe passes at
# once. Beyond starting, it round-trips every platform service the project binds it to
# and exposes the verdict at /status, which the all-services suite asserts on. It skips
# absent services, so it is a safe drop-in for the service-less lifecycle tests too. Do
# NOT switch to a stock nginx image like nginxinc/nginx-unprivileged: that one pins UID
# 101 and CrashLoopBackOffs when forced to 1001 (cannot write /var/cache/nginx). Source,
# design and the securityContext contract: images/e2e-allservices/ and
# features/e2e-allservices-image.md. Publish it with `task publish-e2e-allservices`.
RUNNABLE_IMAGE = "ghcr.io/minbzk/base-images/e2e-allservices:latest"

REVIEW_SUBMIT_SELECTOR = "button:has-text('Project aanmaken'), button:has-text('Indienen')"


@dataclass
class CreatedProject:
    name: str  # technical name, e.g. "e2e97-llv" (derived from display name, random postfix)
    display_name: str  # what was typed in the wizard, e.g. "e2e-97838-jdwm"
    api_key: str
    deployment_name: str


def on_review(page: Page) -> bool:
    """The review page is reached when the final submit button is present."""
    return page.locator(REVIEW_SUBMIT_SELECTOR).count() > 0


def walk_create_wizard(
    page: Page,
    base_url: str,
    project_name: str,
    *,
    user_email: str,
    component_name: str = "web",
    image: str = RUNNABLE_IMAGE,
) -> None:
    """Drive the create-project wizard through to the review page and submit it.

    Fills the required fields (identity, team, component) as their steps appear,
    then advances with defaults through the remaining steps (services, deployment,
    domains) until the review page is reached. The step count varies with the
    selected services, so we loop until the final submit button appears rather
    than hard-coding the number of steps.
    """
    wizard = WizardHelper(page, base_url)
    wizard.open_create_wizard()

    wizard.fill_identity(display_name=project_name, description=f"E2E lifecycle {project_name}")
    wizard.click_next()  # identity -> services
    wizard.click_next()  # services (none selected) -> team
    wizard.fill_team(email=user_email)
    wizard.click_next()  # team -> components
    wizard.fill_component(name=component_name, image=image)

    # Advance through the remaining default steps (deployment, domains, ...) until review.
    for _ in range(8):
        if on_review(page):
            break
        wizard.click_next()
    assert on_review(page), f"Did not reach the review page (stuck at {page.url})"

    body_text = page.text_content("body") or ""
    assert project_name in body_text, f"Project '{project_name}' not visible on review page"
    wizard.submit_wizard()
    assert_progress_page_is_server_rendered(page)


def assert_progress_page_is_server_rendered(page: Page) -> None:
    """The page the wizard lands on shows the task, from the server.

    This is the first thing a user sees after creating a project. It used to build its
    own HTML in JavaScript from a JSON endpoint; it now renders the shared progress
    fragment and lets htmx poll it. Skipped when the wizard did not redirect here (an
    edit flow reuses this walker), so it only measures the create landing.
    """
    if "/projects/progress/" not in page.url:
        return

    container = page.locator("#project-progress")
    container.first.wait_for(state="attached", timeout=30000)
    assert container.count() == 1, f"No server-rendered progress fragment on {page.url}"
    poll_url = container.get_attribute("hx-get") or ""
    assert poll_url.startswith("/projects/progress/"), f"Progress fragment polls elsewhere: {poll_url!r}"
    assert poll_url.endswith("/fragment"), f"Progress fragment polls elsewhere: {poll_url!r}"
    # De stapregel hoort bij de eerste paint en wordt niet later door JavaScript gevuld.
    #
    # Op de KLASSE ".edit-progress-step" zoeken kan niet meer: die hoorde bij het oude
    # fragment. De hertekende pagina (bg/_task-progress.html.j2) zet de stap in een
    # <c-paragraph> en de voortgang in een <c-progress-bar>, dus deze regel wachtte 30
    # seconden op een element dat niet meer bestaat - twintig keer in een sandboxrun, en
    # elke keer nadat het project gewoon was aangemaakt. Wat de poort moet bewaken is
    # ongewijzigd: er staat een voortgangsbalk mét een waarde, van de server.
    balk = container.locator("[data-lotc-component='progress-bar'], progress, nldd-progress-bar").first
    balk.wait_for(state="attached", timeout=30000)
    tekst = (container.text_content() or "").strip()
    assert tekst, "Progress page rendered without any progress text"


# The services a user can select in the CREATE wizard (hidden types -
# namespace-postgresql-database, namespace-redis, platform - are added via the
# edit flow instead). authorization-wall auto-pulls publish-on-web + keycloak.
ALL_CREATE_WIZARD_SERVICES = [
    "publish-on-web",
    "keycloak",
    "authorization-wall",
    "metrics-scraper",
    "persistent-storage",
    "temp-storage",
    "postgresql-database",
    # seaweedfs-storage en niet minio-storage: MinIO is op een cluster met SeaweedFS
    # vervangen (RC-382), dus zijn kaart staat er niet meer voor een nieuw project.
    "seaweedfs-storage",
    "redis",
    "attachments",
]


def _check_service_cards(page: Page, services: list[str]) -> None:
    """Tick each service card on the SERVICES step, idempotently.

    Dependency cards (publish-on-web/keycloak pulled in by authorization-wall)
    render locked+checked; those are left as-is. A card is only clicked when its
    checkbox is not already checked, so a locked-checked card is never toggled off.
    """
    for service in services:
        checkbox = page.locator(f"input[name='services[]'][value='{service}']").first
        assert checkbox.count() > 0, f"Service card '{service}' not found on the services step"
        try:
            already = checkbox.is_checked()
        except Exception:
            already = False
        if not already:
            page.locator(f"[data-service='{service}']").first.click()


def _fill_service_config_step(page: Page, *, banner: str) -> None:
    """Fill required/desired fields on whichever service-config step is showing.

    Detects the step by the presence of its fields, so it is order-independent:
    - keycloak config: enable restrict-access (auth-wall submit requires it) and
      choose the template, which has no default and is required.
    - authorization-wall config: set the banner text.
    """
    # Op het VAKJE en op het EINDE van het pad. Hier stond het oude, niet-virtuele pad
    # ("services/keycloak/config/...") en dat matcht niets meer sinds de dienstconfig onder
    # "_services-config/" wordt verstuurd, dus deze stap werd stilzwijgend overgeslagen -
    # terwijl de auth-wall-stap juist eist dat hij aanstaat. En op het vakje, want
    # is_checked() op het custom element is een harde fout.
    restrict = wizard_helpers.aanvinkvakje_eindigend_op(page, "restrict-access/enabled")
    if restrict.count() > 0:
        wizard_helpers.zet_aan(restrict.first, True)

    banner_field = wizard_helpers.veldbesturing_eindigend_op(page, "authorization-wall/config/banner")
    if banner_field.count() > 0:
        banner_field.first.fill(banner)

    # De keycloak-template heeft geen default meer en is verplicht, dus zonder een keuze
    # weigert "Volgende" en blijft de wandeling op deze stap staan.
    wizard_helpers.kies_verplichte_keuzelijsten(page)


def _fill_component_identity(page: Page, component_name: str, image: str) -> None:
    """Fill component 0's required name + image, surviving the step's late re-render.

    The components step finishes initializing a moment AFTER htmx:afterSettle (it is
    a large services-heavy form). Filling too early gets clobbered by that init
    render, which also leaves the "Volgende" button disabled. So we wait for the
    network to settle, then fill and re-fill until both values stick, targeting the
    exact fields (the fuzzy `[name*='name']` selector also matches storage sub-fields).
    """
    # Via veldbesturing() en niet via [name='...']: onder NLDD pakt een naam-selector de
    # web-component-WIKKEL, en fill() daarop is een harde fout ("Element is not an
    # <input>") in plaats van een veld dat niet gevuld raakt.
    name_field = wizard_helpers.veldbesturing(page, "components[0]/name").first
    image_field = wizard_helpers.veldbesturing(page, "components[0]/image").first
    next_button = page.locator(
        ".wizard-step__actions button[type='submit'], .lotc-action-group button[type='submit']"
    ).first
    name_field.wait_for(state="visible", timeout=10000)
    page.wait_for_load_state("networkidle")
    # Loop until BOTH the values stick AND the Next button is enabled. The button is
    # disabled until client-side validation accepts the required fields; clicking it
    # early leaves the wizard on the components step. Each iteration waits on an EVENT
    # (the button becoming enabled) rather than a fixed sleep: a late re-render that
    # clobbers the fields also disables the button, so to_be_enabled times out and we
    # refill and retry.
    for _ in range(6):
        name_field.fill(component_name)
        image_field.fill(image)
        try:
            expect(next_button).to_be_enabled(timeout=3000)
        except AssertionError:
            continue  # re-render clobbered the values / disabled Next -> refill
        if (name_field.input_value() or "") == component_name and (image_field.input_value() or "") == image:
            return
    raise AssertionError("component name/image did not settle (values stuck / Next enabled) on the components step")


def walk_create_wizard_with_services(
    page: Page,
    base_url: str,
    project_name: str,
    *,
    user_email: str,
    services: list[str],
    component_name: str = "web",
    image: str = RUNNABLE_IMAGE,
    banner: str = "E2E all-services access banner",
) -> None:
    """Drive the create wizard with a set of services selected, through to submit.

    Extends the plain walk with service selection plus the conditional service
    config steps (keycloak, auth-wall) and the attachments step. Fills each step's
    known fields as it appears and advances until the review page, so it tolerates
    the variable step count that the selected services produce. Component-level
    service config (storage name/mount-path) keeps its pre-filled defaults.
    """
    wizard = WizardHelper(page, base_url)
    wizard.open_create_wizard()

    wizard.fill_identity(display_name=project_name, description=f"E2E all-services {project_name}")
    wizard.click_next()  # identity -> services

    _check_service_cards(page, services)
    wizard.click_next()  # services -> first config/team step

    for _ in range(12):
        if on_review(page):
            break
        _fill_service_config_step(page, banner=banner)
        # Fill the team email if this is the team step and it is still empty.
        #
        # Via wizard.field() en niet via een eigen [name='...']-locator: onder NLDD is een
        # veld een web-component (<nldd-text-field name="users[0]/email">) met het echte
        # <input> erbinnen. Een selector op alleen de naam pakt dan de WIKKEL, en
        # input_value() daarop is geen leeg veld maar een harde fout ("Node is not an
        # <input>"), waarna de wizard nooit voorbij de teamstap komt. wizard.field() zoekt
        # de besturing zelf op, en het is dezelfde locator die fill_team() gebruikt - lezen
        # en schrijven horen naar hetzelfde element te wijzen.
        email_field = wizard.field("users[0]/email")
        if email_field.count() > 0 and (email_field.first.input_value() or "") == "":
            wizard.fill_team(email=user_email)
        # The components step is a large HTMX-swapped form; its required name/image
        # fields must be filled (and verified) before advancing, else the step
        # re-renders with a "field required" error and never progresses.
        if page.locator("[name='components[0]/name']").count() > 0:
            _fill_component_identity(page, component_name, image)
        wizard.click_next()

    assert on_review(page), f"Did not reach the review page (stuck at {page.url})"
    body_text = page.text_content("body") or ""
    assert project_name in body_text, f"Project '{project_name}' not visible on review page"
    wizard.submit_wizard()


def create_project_with_services(
    page: Page,
    base_url: str,
    forgejo: ForgejoClient,
    display_name: str,
    *,
    user_email: str,
    services: list[str],
    component_name: str = "web",
    image: str = RUNNABLE_IMAGE,
    create_timeout: float = 240.0,
) -> CreatedProject:
    """Create a project through the wizard with `services` selected; resolve its identity."""
    with cleanup_nameless_leftovers(base_url, forgejo):
        walk_create_wizard_with_services(
            page,
            base_url,
            display_name,
            user_email=user_email,
            services=services,
            component_name=component_name,
            image=image,
        )
    return _project_na_de_wizard(page, base_url, forgejo, display_name, create_timeout=create_timeout)


def naam_van_de_voortgangspagina(page: Page, *, timeout: float = 600.0) -> str:
    """Wacht tot de aanmaaktaak KLAAR is en lees de projectnaam waar de app hem zet.

    DIT VERVANGT HET AFVISSEN VAN DE GIT-LISTING. De wizard leverde een taak op die zowel
    de UITKOMST als de NAAM kent, en dat antwoord werd weggegooid; daarna polde de oude
    helper ``ForgejoClient.wait_for_new_project`` tot 240 seconden lang de listing tot er een bestand
    opdook dat er eerst niet was, om de naam daaruit te RADEN. Dat is twee keer gokken -
    over de tijd en over de uitkomst - en het faalt op de verkeerde manier: bij RC-108
    meldde het "No new project file appeared" terwijl het project gewoon was aangemaakt,
    in 47 seconden. Een time-out werd zo een verzonnen mislukking.

    De wizard komt uit op ``/projects/progress/<task_id>``. Die pagina toont pas bij een
    afgeronde OF gefaalde taak de knop naar ``/projects/<naam>/details``
    (``_task-progress.html.j2``: ``status in ("completed", "failed")``). Daarop wachten is
    wachten op de TOESTAND: hij verschijnt precies wanneer de taak klaar is en draagt de
    naam. De ``timeout`` hier is dus een vangnet ("er is iets mis als het zo lang duurt")
    en geen wachtmechanisme.

    Het OORDEEL over de uitkomst staat los in ``assert_aanmaak_geslaagd``: de naam is juist
    bij een mislukte aanmaak nodig, want het projectbestand staat er dan al.
    """
    knop = page.locator("a[href*='/details'], [onclick*='/details']").first
    knop.wait_for(state="attached", timeout=timeout * 1000)
    doel = knop.get_attribute("href") or knop.get_attribute("onclick") or ""
    treffer = re.search(r"/projects/([^/'\"]+)/details", doel)
    assert treffer, f"de voortgangspagina wijst niet naar een project: {doel!r}"
    return treffer.group(1)


def assert_aanmaak_geslaagd(page: Page, naam: str) -> None:
    """Valt om als de aanmaaktaak van 'naam' niet als geslaagd op de pagina staat.

    Publiek en niet ``_``-privé omdat ``scripts/doorloop_rc108.py`` precies deze twee
    stappen los nodig heeft: die meetbank wil het oordeel wel, maar de opruiming die
    ``naam_en_sleutel_na_de_wizard`` eraan hangt juist niet.
    """
    # De uitkomst staat in een ATTRIBUUT en niet in de tekst van de pagina. Het sjabloon zet
    # bij status "completed" een success-alert en bij "failed" een error-alert, maar LOTC
    # rendert dat als <nldd-banner variant="..." text="...">: de melding staat in de
    # shadow DOM, dus ``inner_text`` levert er niets van op. Een eerste versie toetste op de
    # woorden "mislukt"/"succesvol" in de paginatekst en sloeg daardoor alarm op een
    # geslaagde aanmaak - gemeten: OPI meldde "completed successfully (50.50s)" terwijl de
    # test zei dat het faalde. Vandaar het attribuut, en dat is meteen de nauwkeurige bron:
    # een mislukking komt eruit als een MISLUKKING met zijn eigen melding, niet als een
    # uitgelopen wachttijd.
    alert = page.locator("#project-progress [data-lotc-component='alert']").first
    variant = (alert.get_attribute("variant") or "") if alert.count() else ""
    melding = (alert.get_attribute("text") or "") if alert.count() else ""
    assert variant == "success", f"het aanmaken van '{naam}' is niet geslaagd (variant={variant!r}): {melding}"


def _project_na_de_wizard(
    page: Page,
    base_url: str,
    forgejo: ForgejoClient,
    display_name: str,
    *,
    create_timeout: float,
) -> CreatedProject:
    """De gedeelde afronding van beide wizardhelpers: naam, sleutel, deployment, gezondheid."""
    naam, api_key = naam_en_sleutel_na_de_wizard(page, base_url, forgejo, timeout=create_timeout)
    with opruimen_als_het_misgaat(base_url, naam):
        deployment_name = forgejo.get_first_deployment_name(naam)
        # The project file appears early in the create_project task, but the task then
        # keeps running (app-of-apps refresh, waiting for the app to go Healthy). Wait
        # for that to finish before handing the project to the test: otherwise a fast
        # test that adds/deletes and tears down would delete the app mid-provision,
        # leaving create_project hung on a now-missing app and jamming the worker.
        cluster.wait_for_project_apps_healthy(naam, timeout=create_timeout)
        return CreatedProject(name=naam, display_name=display_name, api_key=api_key, deployment_name=deployment_name)


def naam_en_sleutel_na_de_wizard(
    page: Page,
    base_url: str,
    forgejo: ForgejoClient,
    *,
    timeout: float = 600.0,
) -> tuple[str, str]:
    """De naam en de API-sleutel van het zojuist aangemaakte project, of ruim het op.

    Ook voor de modules die hun eigen wizardgang lopen en geen ``CreatedProject`` nodig
    hebben: die deden deze drie stappen zelf, en liepen daarmee tegen hetzelfde op.
    """
    with cleanup_nameless_leftovers(base_url, forgejo):
        naam = naam_van_de_voortgangspagina(page, timeout=timeout)
    with opruimen_als_het_misgaat(base_url, naam):
        assert_aanmaak_geslaagd(page, naam)
        # Het BESTAND blijft een aparte controle: dat de wizard iets aanmaakte zegt nog niet
        # dat het in zad-projects staat, en dat is wat deze suite bewaakt.
        assert naam in forgejo.list_project_names(), f"'{naam}' staat niet in zad-projects"
        return naam, projecttoken_met_retry(base_url, naam)


@contextlib.contextmanager
def cleanup_nameless_leftovers(base_url: str, forgejo: ForgejoClient) -> Generator[None]:
    """When the create inside this block falls over, remove every project file it added.

    This is the window ``opruimen_als_het_misgaat`` below does not cover: a create that falls
    over BEFORE the progress page gives up the name (a browser that does not come back, a page
    crash, an interrupt) leaves the caller with nothing to clean up while the project file is
    already there. The five ``enval-`` orphans of 13 december came from here: those modules
    retry the wizard three times, and every attempt that failed after the submit left a project.

    The ``zad-projects`` listing is the measure, not the browser: whatever appeared between the
    start and the end of this block belongs to this attempt. That holds because the suite
    creates projects one at a time, in one process. ``BaseException`` and not ``Exception``,
    because a Ctrl-C during a create leaves a project just as well.
    """
    before = forgejo.list_project_names()
    try:
        yield
    except BaseException:
        for name in sorted(forgejo.list_project_names() - before):
            ruim_mislukte_aanmaak_op(base_url, name)
        raise


@contextlib.contextmanager
def opruimen_als_het_misgaat(base_url: str, naam: str) -> Generator[None]:
    """Valt er binnen dit blok iets om, verwijder dan project ``naam``.

    WAAROM DE AANROEPER DIT NIET ZELF KAN. Een sandboxmodule maakt zijn project aan in een
    fixture en ruimt het op in de ``finally`` daarvan, met de naam die de wizardhelper
    alleen bij SUCCES teruggeeft. Valt de aanmaak halverwege om, dan krijgt die ``finally``
    niets terwijl het projectbestand er al staat: de aanmaaktaak schrijft het vroeg en valt
    pas later om, op zijn eigen wacht tot de applicaties gezond zijn.

    Opruimen op het CLUSTER helpt niet, ook ``cluster.force_cleanup_project`` niet (zie daar):
    alles wat na het schrijven van het bestand komt hoort dus hierbinnen.
    """
    gelukt = False
    try:
        yield
        gelukt = True
    finally:
        if not gelukt:
            ruim_mislukte_aanmaak_op(base_url, naam)


def ruim_mislukte_aanmaak_op(base_url: str, naam: str) -> None:
    """Verwijder een project waarvan de aanmaak omviel nadat het bestand geschreven was.

    Best-effort en gooit zelf niets: dit loopt tijdens de afhandeling van een andere fout,
    en die fout hoort de toets te bereiken. Lukt het opruimen niet, dan zegt het logboek
    welk project blijft staan en hoe je het alsnog weghaalt.
    """
    logger.warning("De aanmaak van '%s' is omgevallen; het project wordt opgeruimd", naam)
    try:
        # Minder pogingen dan de gewone lezing: dit is een opruiming in een foutpad.
        api_key = projecttoken_met_retry(base_url, naam, attempts=3)
    except AssertionError as fout:
        logger.error(
            "Geen API-token voor '%s' (%s): het projectbestand blijft in zad-projects staan. "
            "Haal het weg met `task sandbox:verwijder-weesproject NAAM=%s`.",
            naam,
            fout,
            naam,
        )
        return
    sandbox_api.delete_project_via_api(base_url, naam, api_key, verify_ssl=API_VERIFY_SSL)


def projecttoken_met_retry(base_url: str, project_name: str, *, attempts: int = 20) -> str:
    """Geef een API-token uit voor dit project, met herhalingen zolang het nog inleest.

    Sinds schemaversie 2.12 is er geen sleutel meer te LEZEN: het bewijsmiddel van een
    project is een token van ``project-api`` en daarvan staat alleen de hash in het
    bestand. De herhaling blijft nodig om dezelfde reden als bij de oude lezing: het
    bestand staat er net, maar de store heeft het nog niet gelezen en kent het lid dus nog
    niet.
    """
    # Met een verse step-up erin: uitgeven vraagt er een (RC-387), en deze weg heeft geen
    # browser om een code in te typen. De sessie zelf is hier al ondertekend met de
    # SECRET_KEY van het cluster, dus de stempel geeft geen bevoegdheid die er niet was.
    sessie = fresh_step_up_session()
    last_error: Exception | None = None
    for _ in range(attempts):
        try:
            return sandbox_api.geef_projecttoken(
                base_url, project_name, sessie_cookie=sessie, verify_ssl=API_VERIFY_SSL
            )
        except Exception as exc:
            last_error = exc
            time.sleep(3.0)
    raise AssertionError(f"Kon geen API-token uitgeven voor '{project_name}': {last_error}")


def create_project_via_wizard(
    page: Page,
    base_url: str,
    forgejo: ForgejoClient,
    display_name: str,
    *,
    user_email: str,
    component_name: str = "web",
    image: str = RUNNABLE_IMAGE,
    create_timeout: float = 240.0,
) -> CreatedProject:
    """Create one project through the real wizard; returns it with API key and deployment name."""
    with cleanup_nameless_leftovers(base_url, forgejo):
        walk_create_wizard(
            page, base_url, display_name, user_email=user_email, component_name=component_name, image=image
        )

    return _project_na_de_wizard(page, base_url, forgejo, display_name, create_timeout=create_timeout)
