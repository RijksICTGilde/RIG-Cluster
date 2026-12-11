"""The "Componenten" step of the services modal, in a real browser.

Adding a service used to leave the per-component tick for later: you saved the service,
then opened every component to tick it. The step under test offers that tick right after
the service choice, with the fields the ticked services hook into the component form.

Measured on the local test server with its own store, so the assertion of record is the
project file the save produced, not the page. The live-sandbox counterpart (the rollout and
the mounted volume) is ``test_sandbox_services_component_step.py``.
"""

from __future__ import annotations

from copy import deepcopy
from typing import TYPE_CHECKING, Any

import pytest
from tests.e2e.helpers.edit_modal import EditModalHelper
from tests.e2e.helpers.htmx import wait_for_htmx_quiet
from tests.e2e.helpers.wizard import staat_aan, veldbesturing, zet_aan

if TYPE_CHECKING:
    from collections.abc import Iterator

    from playwright.sync_api import Page

pytestmark = pytest.mark.e2e

PROJECT_NAME = "test-project-detail"
STORAGE = "persistent-storage"
COMPONENT_STEP = "Componenten"
#: The health-check config on the first component, which no step of this flow may touch.
HEALTH_CHECK = {"name": "health-check", "config": {"port": 8080, "liveness-path": "/"}}


def _stored() -> dict[str, Any]:
    from opi.services.project_service import get_project_service

    return get_project_service().get_project(PROJECT_NAME).data


def _service_names(entries: list[Any]) -> list[str | None]:
    from opi.services.services import service_entry_name

    return [service_entry_name(entry) for entry in entries]


def _component(name: str) -> dict[str, Any]:
    return next(item for item in _stored()["components"] if item["name"] == name)


def _rewrite_project(services: list[Any], per_component: dict[str, list[Any]]) -> Iterator[None]:
    """Put the project in a known service state, and restore it afterwards.

    The project and its store are session-wide, so what a test leaves behind is what the
    next one opens.
    """
    from opi.services.project_service import get_project_service

    service = get_project_service()
    stored = service.get_project(PROJECT_NAME)
    original, filename = deepcopy(stored.data), stored.filename

    data = deepcopy(stored.data)
    data["services"] = deepcopy(services)
    for component in data["components"]:
        component["services"] = deepcopy(per_component.get(component["name"], []))
    service.load_project_from_data(data, filename)
    try:
        yield
    finally:
        service.load_project_from_data(deepcopy(original), filename)


@pytest.fixture
def _project_without_storage(app_server: str) -> Iterator[None]:
    """Two components, health-check configured on the first one, no storage anywhere."""
    yield from _rewrite_project(
        ["publish-on-web", "health-check"],
        {"web-app": ["publish-on-web", deepcopy(HEALTH_CHECK)], "worker": ["health-check"]},
    )


@pytest.fixture
def _project_with_storage_on_the_worker(app_server: str) -> Iterator[None]:
    yield from _rewrite_project(
        ["publish-on-web", "health-check", STORAGE],
        {
            "web-app": ["publish-on-web", deepcopy(HEALTH_CHECK)],
            "worker": [
                "health-check",
                {"reference": STORAGE, "config": [{"name": "uploads", "mount-path": "/uploads"}]},
            ],
        },
    )


@pytest.fixture
def _project_without_per_component_services(app_server: str) -> Iterator[None]:
    yield from _rewrite_project([], {"web-app": [], "worker": []})


def _checkbox(modal: EditModalHelper, index: int, service: str):  # a Playwright locator
    return modal.page.locator(f"[id='components[{index}]/services-{service}']")


def _fill(modal: EditModalHelper, path: str, value: str) -> None:
    """Fill a field and check the value stuck: a late re-render empties it again."""
    field = veldbesturing(modal.page, path).first
    for _ in range(5):
        wait_for_htmx_quiet(modal.page)
        field.fill(value)
        if field.input_value() == value:
            return
    raise AssertionError(f"'{path}' did not keep {value!r}; something keeps re-rendering the step")


def _open_component_step(modal: EditModalHelper, *, tick: str | None = None) -> None:
    """Open the services modal, optionally tick a service, and advance one step."""
    modal.open_detail_page()
    modal.open_edit_modal("modal-edit-services", "Services beheren")
    if tick is not None:
        modal.toggle_service(tick)
        assert modal.is_service_selected(tick), f"the click did not land on the '{tick}' card"
    modal.submit_step()


def _tick_with_rerender(modal: EditModalHelper, index: int, service: str) -> None:
    """Tick a per-component service and wait for the step to come back re-rendered."""
    box = _checkbox(modal, index, service).first
    with modal.page.expect_response(lambda response: "/step/" in response.url):
        box.click()
    modal.page.wait_for_load_state("networkidle")


def _save(modal: EditModalHelper) -> None:
    """Advance to the review and confirm; the flow answers with a rollout progress panel."""
    modal.advance_to_review()
    confirm = modal.page.locator(
        ".wizard-review button[type='submit'], button:has-text('Bevestigen'), button:has-text('Opslaan')"
    ).first
    with modal.page.expect_response(
        lambda response: response.request.method == "POST" and response.url.split("?")[0].endswith("/confirm")
    ):
        confirm.click()


@pytest.mark.usefixtures("_project_without_storage")
def test_the_step_offers_the_new_service_on_every_component_ticked_on_none(
    app_server: str, auth_page: Page, screenshot_dir
) -> None:
    modal = EditModalHelper(auth_page, app_server, PROJECT_NAME)
    _open_component_step(modal, tick=STORAGE)

    assert COMPONENT_STEP in modal.get_step_labels(), f"steps: {modal.get_step_labels()}"
    names = [veldbesturing(auth_page, f"components[{index}]/name").first.input_value() for index in (0, 1)]
    assert names == ["web-app", "worker"], f"not every component is on the step: {names}"
    modal.screenshot("services-component-step", screenshot_dir)

    for index in (0, 1):
        assert not staat_aan(_checkbox(modal, index, STORAGE).first), (
            f"the newly added service is already ticked on component {index}"
        )
    # The configuration of a service that WAS ticked comes along, pre-filled.
    port = veldbesturing(auth_page, "components[0]/_services-config{health-check}/config/port").first
    assert port.input_value() == "8080", f"the health check of web-app is not pre-filled: {port.input_value()!r}"


@pytest.mark.usefixtures("_project_without_storage")
def test_ticking_the_new_service_on_one_component_saves_its_volume_there(app_server: str, auth_page: Page) -> None:
    modal = EditModalHelper(auth_page, app_server, PROJECT_NAME)
    _open_component_step(modal, tick=STORAGE)

    _tick_with_rerender(modal, 1, STORAGE)
    volume = "components[1]/_services-config{" + STORAGE + "}/config"
    assert veldbesturing(auth_page, f"{volume}[0]/name").count() > 0, (
        "ticking the service did not bring in its volume fields"
    )
    _fill(modal, f"{volume}[0]/name", "uploads")
    _fill(modal, f"{volume}[0]/mount-path", "/uploads")

    # A row added and removed again leaves the first one alone.
    modal.sequence_add(volume)
    assert modal.page.locator(f"[id='{volume}[1]/name']").count() > 0, "the second row did not appear"
    modal.sequence_remove(volume, 1)
    assert modal.page.locator(f"[id='{volume}[1]/name']").count() == 0, "the second row did not go"

    _save(modal)

    assert STORAGE in _service_names(_stored()["services"]), "the service is not on the project"
    worker = _component("worker")["services"]
    by_name = dict(zip(_service_names(worker), worker, strict=True))
    volumes = by_name[STORAGE]["config"]
    assert len(volumes) == 1, f"the removed row is still there: {volumes}"
    assert volumes[0]["name"] == "uploads", volumes
    assert volumes[0]["mount-path"] == "/uploads", volumes
    assert STORAGE not in _service_names(_component("web-app")["services"]), "the service landed on the wrong component"
    assert deepcopy(HEALTH_CHECK) in [
        {"name": "health-check", "config": entry.get("config")}
        for entry in _component("web-app")["services"]
        if isinstance(entry, dict)
    ], f"the health-check config of web-app changed: {_component('web-app')['services']}"


@pytest.mark.usefixtures("_project_with_storage_on_the_worker")
def test_unticking_the_service_takes_it_off_that_component(app_server: str, auth_page: Page) -> None:
    modal = EditModalHelper(auth_page, app_server, PROJECT_NAME)
    _open_component_step(modal)

    box = _checkbox(modal, 1, STORAGE).first
    assert staat_aan(box), "the fixture did not tick the service on the worker"
    zet_aan(box, False)
    _save(modal)

    assert STORAGE not in _service_names(_component("worker")["services"]), "the service is still on the worker"
    assert STORAGE in _service_names(_stored()["services"]), "the project lost the service itself"


@pytest.mark.usefixtures("_project_without_per_component_services")
def test_no_step_for_a_service_that_is_not_ticked_per_component(app_server: str, auth_page: Page) -> None:
    """``sleep-mode`` is a project-wide switch, so there is nothing to tick per component."""
    modal = EditModalHelper(auth_page, app_server, PROJECT_NAME)
    _open_component_step(modal, tick="sleep-mode")

    assert COMPONENT_STEP not in modal.get_step_labels(), f"steps: {modal.get_step_labels()}"
