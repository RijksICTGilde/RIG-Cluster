"""De API-weg voor het verwijderen van een deployment draagt de step-up (RC-332).

Eén route, end-to-end door ``validate_api_token`` en ``requires_step_up`` heen. Een
projectsleutel hoort bij geen gebruiker: zo'n handeling kan daar dus niet, ook niet met een
code erbij. De andere API-routes uit de tabel dragen dezelfde twee decorators in dezelfde
volgorde (bewaakt door ``test_step_up_routes.py``) en roepen dezelfde
``verify_api_step_up``- en conditiefuncties aan, die in ``test_otp_step_up.py`` en
``test_step_up_conditions.py`` los staan getoetst; dit bestand bewijst dat de twee lagen ook
ECHT op elkaar aansluiten, niet dat elke route dat apart nog eens doet.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException
from opi.api.v2.router import delete_deployment_v2
from opi.core.config import settings
from opi.http.auth.otp_step_up import STEP_UP_PROBLEM_TYPE, StepUpCause
from opi.services.step_up import StepUpAction

API_KEY = "sleutel-123"
LID = "lid@example.org"


def _project_record(data: dict[str, Any]) -> MagicMock:
    record = MagicMock()
    record.data = data
    record.api_key = API_KEY
    record.name = data["name"]
    return record


def _request(headers: dict[str, str]) -> SimpleNamespace:
    return SimpleNamespace(
        headers=headers,
        scope={"endpoint": delete_deployment_v2},
        state=SimpleNamespace(),
        url=SimpleNamespace(path="/api/v2/projects/demo/prod"),
        path_params={"project_name": "demo", "deployment_name": DEPLOYMENT},
    )


def _patches(data: dict[str, Any]):
    record = _project_record(data)
    queued = MagicMock()
    store = MagicMock(get=MagicMock(return_value=record))
    return (
        patch("opi.http.auth.endpoint_util.get_project_store", return_value=store),
        patch("opi.http.task_helpers.get_project_store", return_value=store),
        patch("opi.api.v2.router.create_async_task", new=AsyncMock(return_value={"task_id": "t-1"})),
        queued,
    )


#: The deployment being removed, in both projects below.
DEPLOYMENT = "prod"


def _project(environment: str) -> dict[str, Any]:
    """A project with one deployment on this cluster (required for deletion)."""
    return {
        "name": "demo",
        "deployments": [{"name": DEPLOYMENT, "cluster": settings.CLUSTER_MANAGER, "environment": environment}],
    }


NIET_PRODUCTIE = _project("acceptatie")
PRODUCTIE = _project("productie")


@pytest.mark.asyncio
async def test_niet_productie_met_de_projectsleutel_gaat_door() -> None:
    """``deployment.delete`` vraagt pas een tweede factor als de deployment op productie staat.

    De poort weegt het DOELWIT: buiten productie hoort een pijplijn een deployment te kunnen
    opruimen, en daar hoort geen code bij.
    """
    p1, p2, p3, _ = _patches(NIET_PRODUCTIE)
    with p1, p2, p3 as queued:
        response = await delete_deployment_v2(
            request=_request({"X-API-Key": API_KEY}), project_name="demo", deployment_name=DEPLOYMENT
        )

    assert response.status_code == 202
    queued.assert_awaited_once()


@pytest.mark.asyncio
async def test_productie_met_de_projectsleutel_zonder_otp_weigert_en_verwijdert_niets() -> None:
    p1, p2, p3, _ = _patches(PRODUCTIE)
    with p1, p2, p3 as queued:
        response = await delete_deployment_v2(
            request=_request({"X-API-Key": API_KEY}), project_name="demo", deployment_name=DEPLOYMENT
        )

    assert response.status_code == 403
    assert response.media_type == "application/problem+json"
    probleem = json.loads(response.body)
    assert probleem["type"] == STEP_UP_PROBLEM_TYPE
    assert probleem["cause"] == StepUpCause.PRINCIPAL_KIND_NOT_ALLOWED.value
    assert probleem["action"] == StepUpAction.DEPLOYMENT_DELETE.value
    queued.assert_not_awaited()


@pytest.mark.asyncio
async def test_production_with_a_fresh_step_up_of_the_owner_succeeds() -> None:
    p1, p2, p3, _ = _patches(PRODUCTIE)
    request = _request({"X-API-Key": API_KEY})
    request.state.user = {"email": LID}
    request.state.step_up_fresh = True
    with p1, p2, p3 as queued:
        response = await delete_deployment_v2(request=request, project_name="demo", deployment_name=DEPLOYMENT)

    assert response.status_code == 202
    queued.assert_awaited_once()


@pytest.mark.asyncio
async def test_zonder_projectsleutel_komt_niet_tot_de_step_up() -> None:
    """``validate_api_token`` gaat voor: geen sleutel, geen poging tot step-up."""
    p1, p2, p3, _ = _patches(PRODUCTIE)
    with p1, p2, p3 as queued, pytest.raises(HTTPException) as excinfo:
        await delete_deployment_v2(request=_request({}), project_name="demo", deployment_name=DEPLOYMENT)

    assert excinfo.value.status_code == 401
    queued.assert_not_awaited()
