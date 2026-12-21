"""De OTAP-markering zetten gaat langs ``environment.set``, op de schrijfweg (RC-392).

De markering is in het portaal te zetten vanuit elke modal-wizard-stroom die het veld
rendert: de bewerk-, de toevoeg- EN de restore-stroom. Die stromen vallen in
``FLOW_ACTIONS`` terug op ``project.edit``, en dat recht heeft een developer op een
project zonder productie. De poort hangt daarom aan de OPSLAG en niet aan de route, en
deze toets loopt die opslag echt door in plaats van ``may()`` te vragen.
"""

from __future__ import annotations

import copy
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException
from opi.services.members import MemberKind
from opi.services.project_service import ProjectSummary, ProjectUser
from opi.web.router_detail_edit import _process_and_save_modal_edit

PROJECT = "bouwput"
BEHEERDER = "beheerder@rijksoverheid.nl"
DEV = "dev@rijksoverheid.nl"

#: Een project zonder productie: daar opent ``project.edit`` voor een developer, dus de
#: stroom zelf houdt hem niet tegen.
VOOR = {
    "name": PROJECT,
    "deployments": [{"name": "acc", "environment": "acceptatie"}],
}
NA_PRODUCTIE = {
    "name": PROJECT,
    "deployments": [{"name": "acc", "environment": "productie"}],
}
AFTER_TEST = {
    "name": PROJECT,
    "deployments": [{"name": "acc", "environment": "test"}],
}


def _project(data: dict[str, Any]) -> ProjectSummary:
    return ProjectSummary(
        name=PROJECT,
        filename=f"{PROJECT}.yaml",
        data=data,
        users=[
            ProjectUser(email=BEHEERDER, roles=["admin", "ops"], type=MemberKind.PERSON),
            ProjectUser(email=DEV, roles=["developer"], type=MemberKind.PERSON),
        ],
    )


def _verzoek(email: str, *, verse_step_up: bool = False) -> Any:
    sessie: dict[str, Any] = {}
    if verse_step_up:
        from datetime import UTC, datetime

        sessie["step_up_at"] = datetime.now(UTC).isoformat()
    return SimpleNamespace(
        state=SimpleNamespace(user={"email": email}),
        session=sessie,
        headers={},
        method="POST",
        url=SimpleNamespace(path=f"/projects/{PROJECT}/modal-wizard/modal-edit-deployment/confirm"),
        path_params={"project_name": PROJECT},
    )


#: A blob SHA as ``read_for_edit`` hands it back: the modal saves against the version it was
#: opened at, so that is the route these tests run through.
OPENED_VERSION = "a" * 40


async def _opslaan(
    email: str,
    *,
    na: dict[str, Any],
    verse_step_up: bool = False,
    before: dict[str, Any] = VOOR,
    current: dict[str, Any] | None = None,
):
    """Laat de modal-opslag deze wijziging doen. Geeft de project_manager terug.

    *before* is the version the session was opened at, *current* the state of the file at save
    time; without *current* the two are the same.
    """
    manager = MagicMock()
    manager.get_contents = AsyncMock(return_value=copy.deepcopy(current if current is not None else before))
    manager.save_and_commit_project = AsyncMock(return_value=None)

    versions = MagicMock()
    versions.read_version = AsyncMock(return_value=copy.deepcopy(before))

    store = MagicMock()
    store.get.return_value = _project(current if current is not None else before)
    gebruikers = MagicMock()
    gebruikers.is_platform_admin.return_value = False

    flow = SimpleNamespace(flow_id="modal-edit-deployment", sections=[])
    with (
        patch("opi.http.auth.authz.get_project_store", return_value=store),
        patch("opi.http.auth.authz.get_user_service", return_value=gebruikers),
        patch("opi.web.router_detail_edit.apply_modal_edit", new=AsyncMock(return_value=copy.deepcopy(na))),
        patch("opi.manager.project.update.ensure_approval_requests"),
        patch("opi.web.router_detail_edit.render_step_up_dialog", new=AsyncMock(return_value="<dialoog>")),
        patch("opi.manager.project.update.get_project_store", return_value=versions),
    ):
        await _process_and_save_modal_edit(
            _verzoek(email, verse_step_up=verse_step_up),
            manager,
            PROJECT,
            flow,
            None,
            {},
            [],
            SimpleNamespace(opened_version=OPENED_VERSION),
        )
    return manager


@pytest.mark.asyncio
async def test_een_developer_zet_de_markering_niet_via_de_opslag() -> None:
    """403, en het bestand wordt niet weggeschreven."""
    with pytest.raises(HTTPException) as fout:
        await _opslaan(DEV, na=NA_PRODUCTIE)
    assert fout.value.status_code == 403


@pytest.mark.asyncio
async def test_developer_cannot_take_a_deployment_off_production() -> None:
    """Terug van productie is ook de markering zetten: wie dat mag, schakelt elke
    productieregel uit."""
    with pytest.raises(HTTPException) as refused:
        await _opslaan(DEV, before=NA_PRODUCTIE, na=AFTER_TEST, verse_step_up=True)
    assert refused.value.status_code == 403


@pytest.mark.asyncio
async def test_developer_may_switch_between_the_other_stages() -> None:
    """Van acceptatie naar test is een deployment schrijven, geen markering zetten."""
    manager = await _opslaan(DEV, na=AFTER_TEST)
    manager.save_and_commit_project.assert_awaited_once()


@pytest.mark.asyncio
async def test_een_developer_mag_wel_opslaan_zonder_de_markering_te_raken() -> None:
    """De poort staat op de markering, niet op de stroom: de rest van de bewerking blijft open."""
    anders = {**copy.deepcopy(VOOR), "description": "iets anders"}
    manager = await _opslaan(DEV, na=anders)
    manager.save_and_commit_project.assert_awaited_once()


@pytest.mark.asyncio
async def test_ops_zonder_verse_step_up_krijgt_de_dialoog_en_schrijft_niet() -> None:
    manager = await _opslaan(BEHEERDER, na=NA_PRODUCTIE)
    manager.save_and_commit_project.assert_not_awaited()


@pytest.mark.asyncio
async def test_ops_met_een_verse_step_up_zet_de_markering() -> None:
    manager = await _opslaan(BEHEERDER, na=NA_PRODUCTIE, verse_step_up=True)
    manager.save_and_commit_project.assert_awaited_once()


# ---------------------------------------------------------------------------
# A marking set WHILE the session was open (RC-614)
#
# The edit lands on the version the session was opened at, and the three-way merge in the
# store keeps the other writer's production marking. What gets saved is then a change IN
# production, so the gate and the step-up have to weigh on the CURRENT state and not on the
# version the session opened at.
# ---------------------------------------------------------------------------

WITH_COMPONENT = {
    "name": PROJECT,
    "deployments": [{"name": "acc", "environment": "acceptatie", "components": [{"reference": "web"}]}],
    "components": [{"name": "web"}],
}
WITHOUT_COMPONENT = {
    "name": PROJECT,
    "deployments": [{"name": "acc", "environment": "acceptatie", "components": []}],
    "components": [],
}
COMPONENT_IN_PRODUCTION = {
    "name": PROJECT,
    "deployments": [{"name": "acc", "environment": "productie", "components": [{"reference": "web"}]}],
    "components": [{"name": "web"}],
}


@pytest.mark.asyncio
async def test_a_component_delete_outside_production_still_saves() -> None:
    """The control: with nothing landing in between, this save is unchanged."""
    manager = await _opslaan(BEHEERDER, before=WITH_COMPONENT, na=WITHOUT_COMPONENT)
    manager.save_and_commit_project.assert_awaited_once()


@pytest.mark.asyncio
async def test_a_component_delete_weighs_the_marking_set_since_the_session_opened() -> None:
    """Put on production in between: the step-up comes from the current state, and nothing is
    written while it is missing."""
    manager = await _opslaan(BEHEERDER, before=WITH_COMPONENT, current=COMPONENT_IN_PRODUCTION, na=WITHOUT_COMPONENT)
    manager.save_and_commit_project.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_developer_cannot_delete_a_component_that_went_to_production_since() -> None:
    """A developer has no right to a component in production, not even while their session
    still carries the acceptance state."""
    with pytest.raises(HTTPException) as refused:
        await _opslaan(
            DEV, before=WITH_COMPONENT, current=COMPONENT_IN_PRODUCTION, na=WITHOUT_COMPONENT, verse_step_up=True
        )
    assert refused.value.status_code == 403


# ---------------------------------------------------------------------------
# Adding a deployment to a project that already runs production (RC-614)
# ---------------------------------------------------------------------------

WITH_PRODUCTION = {
    "name": PROJECT,
    "deployments": [{"name": "prd", "environment": "productie"}],
}
PRODUCTION_PLUS_NEW_DEVELOPMENT = {
    "name": PROJECT,
    "deployments": [
        {"name": "prd", "environment": "productie"},
        {"name": "test", "environment": "ontwikkeling"},
    ],
}


@pytest.mark.asyncio
async def test_a_developer_adds_a_non_production_deployment_next_to_production() -> None:
    """The added deployment is not in the current state, so it is weighed on its own marking
    and not on the strictest one in the project."""
    manager = await _opslaan(DEV, before=WITH_PRODUCTION, na=PRODUCTION_PLUS_NEW_DEVELOPMENT)
    manager.save_and_commit_project.assert_awaited_once()
