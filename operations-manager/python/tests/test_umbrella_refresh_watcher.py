"""De bewaker die `user-applications` blijft verversen tot onze commit vergeleken is.

Een refresh op de app-of-apps is een vlaggetje, geen opdracht in een wachtrij: een al
lopende reconcile wist het als hij klaar is, terwijl die zijn revisie ophaalde voordat wij
pushten. Dan wacht OPI 360 seconden op een applicatie die pas bij de volgende reconcile
(op productie een kwartier later) aangemaakt wordt. Het enige harde bewijs dat de umbrella
onze wijziging gezien heeft is de revisie; `reconciledAt` kan nieuw zijn terwijl de
vergeleken revisie oud is. `user-applications` is in alle drie de overlays een
multi-source Application, dus die revisie staat in `status.sync.revisions` en niet in
`status.sync.revision`.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from opi.core.metrics import umbrella_refresh_lost_total
from opi.manager.argo_manager import (
    UMBRELLA_REFRESH_MAX_ATTEMPTS,
    UMBRELLA_REFRESH_MIN_INTERVAL_SECONDS,
    ArgoManager,
)
from opi.manager.project.argocd_sync import ArgoCDSync

if TYPE_CHECKING:
    from collections.abc import Callable

RECONCILED_AT = "2026-08-19T12:00:00Z"


class FakeArgoConnector:
    """Counts refresh requests and serves a sequence of revisions.

    The ``shape`` parameter controls whether the returned status has ``revision`` (single-source)
    or ``revisions`` (multi-source) format.
    """

    def __init__(self, revisions: list[str | None], shape: str = "revision") -> None:
        self._revisions = list(revisions)
        self._shape = shape
        self.refreshes = 0
        self.hard_refreshes = 0
        self.status_calls = 0

    async def refresh_application(self, app_name: str, hard_refresh: bool = False) -> str | None:
        assert app_name == "user-applications"
        self.refreshes += 1
        self.hard_refreshes += hard_refresh
        return RECONCILED_AT

    async def get_application_status(self, app_name: str) -> dict:
        self.status_calls += 1
        revision = self._revisions.pop(0) if len(self._revisions) > 1 else self._revisions[0]
        sync = {"revisions": [revision] if revision else []} if self._shape == "revisions" else {"revision": revision}
        return {"status": {"sync": sync, "reconciledAt": RECONCILED_AT}}


@pytest.fixture(params=["revision", "revisions"])
def make_connector(request: pytest.FixtureRequest) -> Callable[[list[str | None]], FakeArgoConnector]:
    """The same test against both shapes of an Application status."""

    def _make(revisions: list[str | None]) -> FakeArgoConnector:
        return FakeArgoConnector(revisions, shape=request.param)

    return _make


def _watcher_self() -> SimpleNamespace:
    """The minimum mocks the watcher reads from ProjectManager."""
    return SimpleNamespace(_argo_manager=SimpleNamespace(last_umbrella_revision=None, last_umbrella_reconciled_at=None))


async def test_ververst_opnieuw_tot_de_revisie_de_onze_is(
    sleeps: list[float], make_connector: Callable[[list[str | None]], FakeArgoConnector]
) -> None:
    connector = make_connector(["oude-revisie", "oude-revisie", "onze-commit"])
    zelf = _watcher_self()

    await ArgoCDSync(zelf)._keep_umbrella_refreshed(connector, "onze-commit")  # type: ignore[arg-type]

    # Eerste ronde plus twee herhalingen; daarna stopt hij, want de umbrella heeft onze
    # commit vergeleken en nog een refresh zou circa 90 child-apps hertekenen.
    assert connector.refreshes == 3
    assert zelf._argo_manager.last_umbrella_revision == "onze-commit"
    assert zelf._argo_manager.last_umbrella_reconciled_at == RECONCILED_AT


async def test_every_round_asks_for_a_hard_refresh(
    sleeps: list[float], make_connector: Callable[[list[str | None]], FakeArgoConnector]
) -> None:
    """Een normale refresh lost HEAD op uit de revision cache van de repo-server, waar onze
    commit nog niet in staat: opnieuw prikken loopt dan tegen dezelfde cache aan (RC-577)."""
    connector = make_connector(["oude-revisie", "oude-revisie", "onze-commit"])

    await ArgoCDSync(_watcher_self())._keep_umbrella_refreshed(connector, "onze-commit")  # type: ignore[arg-type]

    assert (connector.refreshes, connector.hard_refreshes) == (3, 3)


async def test_ververst_niet_opnieuw_als_de_umbrella_al_bij_is(
    sleeps: list[float], make_connector: Callable[[list[str | None]], FakeArgoConnector]
) -> None:
    connector = make_connector(["onze-commit"])

    await ArgoCDSync(_watcher_self())._keep_umbrella_refreshed(connector, "onze-commit")  # type: ignore[arg-type]

    assert connector.refreshes == 1, "alleen de eerste ronde"


async def test_wacht_hoogstens_de_ondergrens_tussen_twee_refreshes(
    sleeps: list[float], make_connector: Callable[[list[str | None]], FakeArgoConnector]
) -> None:
    """De lus loopt op het antwoord van de refresh; de ondergrens is alleen een rem."""
    connector = make_connector(["oude-revisie", "oude-revisie", "onze-commit"])

    await ArgoCDSync(_watcher_self())._keep_umbrella_refreshed(connector, "onze-commit")  # type: ignore[arg-type]

    assert len(sleeps) == connector.refreshes - 1, "alleen tússen twee refreshes wordt gewacht"
    assert all(0 < wachttijd <= UMBRELLA_REFRESH_MIN_INTERVAL_SECONDS for wachttijd in sleeps), (
        "nooit langer dan de ondergrens, want de refresh wachtte zelf al op een reconcile"
    )


async def test_stopt_na_het_maximum_aantal_pogingen(
    sleeps: list[float], make_connector: Callable[[list[str | None]], FakeArgoConnector]
) -> None:
    """Blijft de revisie verkeerd, dan is er iets anders aan de hand dan een verloren wekker."""
    connector = make_connector(["oude-revisie"])

    await ArgoCDSync(_watcher_self())._keep_umbrella_refreshed(connector, "onze-commit")  # type: ignore[arg-type]

    assert connector.refreshes == UMBRELLA_REFRESH_MAX_ATTEMPTS, "niet eindeloos doorprikken"


async def test_zonder_bekende_commit_blijft_het_bij_een_refresh(
    sleeps: list[float], make_connector: Callable[[list[str | None]], FakeArgoConnector]
) -> None:
    connector = make_connector(["oude-revisie"])

    await ArgoCDSync(_watcher_self())._keep_umbrella_refreshed(connector, None)  # type: ignore[arg-type]

    assert connector.refreshes == 1
    assert connector.status_calls == 0, "zonder bewijs niet gokken"


async def test_drie_wachtende_applicaties_delen_een_bewaker(
    sleeps: list[float], make_connector: Callable[[list[str | None]], FakeArgoConnector]
) -> None:
    """Eén bewaker naast de wachters, niet één per applicatie."""
    connector = make_connector(["oude-revisie", "oude-revisie", "onze-commit"])
    watcher = asyncio.create_task(
        ArgoCDSync(_watcher_self())._keep_umbrella_refreshed(connector, "onze-commit")  # type: ignore[arg-type]
    )

    async def _wacht_op_applicatie(_naam: str) -> None:
        # Drie wachters die tegelijk pollen; geen van hen prikt zelf de umbrella.
        while not watcher.done():
            await asyncio.sleep(1)

    await asyncio.gather(*(_wacht_op_applicatie(naam) for naam in ("app-1", "app-2", "app-3")))
    await watcher

    assert connector.refreshes == 3, "drie rondes, geen drie refreshes per ronde"


async def test_a_multi_source_umbrella_counts_as_seen_after_one_refresh(sleeps: list[float]) -> None:
    """`user-applications` reports its compared revision in `revisions`, not in `revision`."""
    connector = FakeArgoConnector(["onze-commit"], shape="revisions")
    lost_before = umbrella_refresh_lost_total._value.get()

    await ArgoCDSync(_watcher_self())._keep_umbrella_refreshed(connector, "onze-commit")  # type: ignore[arg-type]

    assert connector.refreshes == 1, "only the first round"
    assert umbrella_refresh_lost_total._value.get() == lost_before, "no lost refresh to count"


async def test_the_compared_revision_is_recorded_from_either_shape(
    sleeps: list[float], make_connector: Callable[[list[str | None]], FakeArgoConnector]
) -> None:
    """The timeout message names what the umbrella compared, also when it lags behind."""
    connector = make_connector(["oude-revisie"])
    host = _watcher_self()

    await ArgoCDSync(host)._keep_umbrella_refreshed(connector, "onze-commit")  # type: ignore[arg-type]

    assert host._argo_manager.last_umbrella_revision == "oude-revisie"


async def test_the_production_status_shape_of_user_applications(sleeps: list[float]) -> None:
    """The shape odcn-production serves: `revisions` plus `status`, and no `revision`."""

    class ProductionShapeConnector(FakeArgoConnector):
        async def get_application_status(self, app_name: str) -> dict:
            self.status_calls += 1
            return {
                "status": {
                    "sync": {"revisions": ["onze-commit"], "status": "Synced"},
                    "reconciledAt": RECONCILED_AT,
                }
            }

    connector = ProductionShapeConnector(["onze-commit"])
    host = _watcher_self()

    await ArgoCDSync(host)._keep_umbrella_refreshed(connector, "onze-commit")  # type: ignore[arg-type]

    assert connector.refreshes == 1
    assert host._argo_manager.last_umbrella_revision == "onze-commit"


async def test_timeoutmelding_noemt_de_commit_en_de_gelezen_revisie() -> None:
    manager = ArgoManager(MagicMock())
    manager.last_pushed_argo_commit = "abc123def456"
    manager.last_umbrella_revision = "oude-revisie"
    manager.last_umbrella_reconciled_at = RECONCILED_AT

    connector = AsyncMock()
    connector.login = AsyncMock(return_value=True)
    connector.application_exists = AsyncMock(return_value=False)

    with patch("opi.connectors.argo.ArgoConnector", return_value=connector), pytest.raises(TimeoutError) as excinfo:
        await manager.wait_for_application_created("rig-x-main", timeout=0, poll_interval=1)

    melding = str(excinfo.value)
    assert "rig-x-main" in melding
    assert "abc123def456" in melding
    assert "oude-revisie" in melding
    assert RECONCILED_AT in melding


async def test_a_runtime_error_while_polling_is_retried() -> None:
    """A 401 from ``application_exists`` is a RuntimeError; one of them must not end the wait."""
    manager = ArgoManager(MagicMock())

    connector = AsyncMock()
    connector.login = AsyncMock(return_value=True)
    connector.application_exists = AsyncMock(
        side_effect=[RuntimeError("Failed to get application status: HTTP 401"), True]
    )

    with patch("opi.connectors.argo.ArgoConnector", return_value=connector), patch("asyncio.sleep", AsyncMock()):
        assert await manager.wait_for_application_created("rig-x-main", timeout=10, poll_interval=1) is True

    assert connector.application_exists.await_count == 2
