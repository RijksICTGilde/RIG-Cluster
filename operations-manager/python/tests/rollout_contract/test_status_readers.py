"""The same Application, read by the four places that show a status to a user.

R5 of ``docs/development/wanneer-een-wijziging-live-is.md`` wants one derived state. Today
the API, the dashboard tile, the project page card and the overview panel each read the
payload themselves, and they disagree. Every test here holds one payload against two of them
at once, because the disagreement IS the deviation.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest
from opi.api.v2.router import _extract_live_status
from opi.services.argocd_overview import _summarize
from opi.web.router import _deployment_dashboard_status, _fetch_argocd_deployment_status
from tests.rollout_contract.conftest import argo_application, terminal_condition

#: Long enough ago to be past ``STUCK_OPERATION_THRESHOLD_SECONDS``.
LONG_AGO = "2020-01-01T00:00:00Z"
RECONCILED_AT = "2026-12-18T12:00:00Z"

DEPLOYMENT = {"name": "d1", "namespace": "wies", "cluster": "local", "components": [{"reference": "web"}]}


async def _card(application: dict) -> dict:
    """What the project page builds out of one Application."""
    argo = MagicMock()
    argo.get_application_status = AsyncMock(return_value=application)
    argo.get_application_resource_tree = AsyncMock(return_value=[])
    return await _fetch_argocd_deployment_status("wies", DEPLOYMENT, argo, MagicMock())


@pytest.mark.contract_deviation("D6")
def test_ten_minutes_progressing_is_degraded_on_the_dashboard_and_progressing_in_the_api() -> None:
    application = argo_application(
        sync="Synced", health="Progressing", reconciled_at=RECONCILED_AT, health_transitioned_at=LONG_AGO
    )

    assert _deployment_dashboard_status(application) == "Degraded"
    assert _extract_live_status(application).status.value == "Progressing"


@pytest.mark.contract_deviation("D6")
def test_a_terminal_condition_is_degraded_on_the_dashboard_and_healthy_in_the_api() -> None:
    application = argo_application(
        sync="Unknown", health="Healthy", reconciled_at=RECONCILED_AT, conditions=[terminal_condition()]
    )

    assert _deployment_dashboard_status(application) == "Degraded"
    assert _extract_live_status(application).status.value == "Healthy"


@pytest.mark.contract_deviation("D6")
async def test_last_sync_falls_back_on_reconciled_at_on_the_card_and_the_panel_but_not_in_the_api() -> None:
    """A Synced application whose operation has no ``finishedAt``, after a controller restart."""
    application = argo_application(sync="Synced", health="Healthy", reconciled_at=RECONCILED_AT)

    assert _summarize(application)["last_sync"] == RECONCILED_AT
    assert (await _card(application))["last_sync"] == RECONCILED_AT
    assert _extract_live_status(application).last_synced_at is None


@pytest.mark.contract_deviation("D6")
def test_api_sync_revision_is_empty_for_a_multi_source_application() -> None:
    """``user-applications`` reports its revisions in ``revisions``; the API reads only one."""
    application = argo_application(
        name="user-applications", sync="Synced", health="Healthy", compared_revisions=["a" * 40, "b" * 40]
    )

    assert _extract_live_status(application).revision is None
    assert _summarize(application)["revision"] is None
