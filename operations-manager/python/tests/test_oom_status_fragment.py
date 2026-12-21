"""Geheugengebrek blijft zichtbaar nadat de auto-tuner het heeft rechtgezet.

Tot 30 juni 2026 (commit 2df6b507) stond er een kaart die een OOM meldde. Die is weggehaald
met de aanname dat de ArgoCD-badge het overneemt. Dat doet hij niet: die badge toont een OOM
alleen zolang de deployment ongezond is, en de auto-tuner maakt hem juist zo snel mogelijk
weer gezond. Op rig-prd-dd-mco viel op 1 september 2026 twee keer een component om; een half
uur later stond alles groen en was er in het hele scherm geen spoor meer van.

Deze tests leggen de twee eigenschappen vast waar dat op hing.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from fastapi import HTTPException
from fastapi.responses import HTMLResponse
from opi.http.render.templates_lotc import templates_lotc as templates
from opi.services import resource_tuning_service
from opi.services.resource_tuning_service import ResourceTune, latest_resource_tunes, observe_recent_oom_kills
from opi.web.router import oom_status_fragment

TEMPLATE = "bg/_oom-status.html.j2"


class _FakeConnector:
    """Metriekbron die de query opvangt en een vast antwoord teruggeeft."""

    is_connected = True

    def __init__(self, pods: list[str]) -> None:
        self.pods = pods
        self.queries: list[str] = []

    async def query(self, query: str) -> list[dict[str, Any]]:
        self.queries.append(query)
        return [{"metric": {"pod": pod}, "value": [0, "1"]} for pod in self.pods]


def _project(components: list[str]) -> dict[str, Any]:
    return {
        "name": "dd-mco",
        "deployments": [
            {
                "name": "preview",
                "cluster": "odcn-production",
                "namespace": "dd-mco",
                "components": [{"reference": ref} for ref in components],
            }
        ],
    }


def _render(**context: Any) -> str:
    context.setdefault("oom_components", [])
    context.setdefault("resource_tunes", [])
    context.setdefault("oom_window_hours", 24)
    context.setdefault("deployment", {"name": "preview"})
    context.setdefault("project", {"name": "dd-mco"})
    return templates.env.get_template(TEMPLATE).render(**context)


@pytest.mark.asyncio
async def test_kijkt_over_een_bereik_en_niet_naar_een_moment(monkeypatch: pytest.MonkeyPatch) -> None:
    """De kale selector leest leeg juist NADAT de tuner de pod heeft vervangen.

    Gemeten tegen mimir-prd op 1 september 2026: de momentopname gaf niets terug, terwijl
    max_over_time over 24 uur de twee gestopte pods gaf. Zonder het bereik meldt dit
    fragment dus precies niets op het moment dat het iets te melden heeft.
    """
    fake = _FakeConnector(["preview-placeholder-5c678f6688-cwdt6"])
    monkeypatch.setattr(resource_tuning_service, "get_metrics_connector", lambda: _async(fake))

    await observe_recent_oom_kills(_project(["placeholder"]), "preview")

    assert len(fake.queries) == 1
    query = fake.queries[0]
    assert "max_over_time(" in query
    assert "[24h]" in query
    assert 'reason="OOMKilled"' in query
    assert 'namespace="rig-prd-dd-mco"' in query


@pytest.mark.asyncio
async def test_pod_hoort_bij_het_langst_passende_component(monkeypatch: pytest.MonkeyPatch) -> None:
    """ "web" en "web-api" naast elkaar: een pod van web-api is geen pod van web."""
    fake = _FakeConnector(["preview-web-api-6d4b7c9f8d-abcde"])
    monkeypatch.setattr(resource_tuning_service, "get_metrics_connector", lambda: _async(fake))

    observations = await observe_recent_oom_kills(_project(["web", "web-api"]), "preview")

    assert [o.component for o in observations] == ["web-api"]


@pytest.mark.asyncio
async def test_onbereikbare_metriekbron_meldt_niets(monkeypatch: pytest.MonkeyPatch) -> None:
    """Een kapotte metriekbron is geen storing om te melden, en zeker geen valse rust."""

    class _Down(_FakeConnector):
        is_connected = False

    monkeypatch.setattr(resource_tuning_service, "get_metrics_connector", lambda: _async(_Down([])))

    assert await observe_recent_oom_kills(_project(["placeholder"]), "preview") == []


def test_gezonde_deployment_krijgt_geen_leeg_kader() -> None:
    """Niets te melden is niets renderen, geen lege kop."""
    assert _render().strip() == ""


def test_meting_noemt_het_component_en_het_venster() -> None:
    uitvoer = _render(oom_components=["placeholder"])

    assert "gestopt wegens geheugengebrek" in uitvoer
    assert "placeholder" in uitvoer
    assert "24 uur" in uitvoer


def test_wat_de_tuner_deed_blijft_staan_zonder_meting() -> None:
    """Het duurzame spoor: dit overleeft de metriekvensters, de events en de pod.

    Dit is de stand een dag na een incident. De meting is dan leeg en de deployment is
    groen, en juist dan is dit het enige dat nog vertelt dat er iets gebeurd is.
    """
    uitvoer = _render(
        resource_tunes=[
            ResourceTune(
                component="placeholder",
                timestamp="2026-09-01T17:05:09.031078+00:00",
                source="oom-watcher",
                requests={"memory": "192Mi"},
                limits={"memory": "192Mi"},
                oom_count=2,
            )
        ]
    )

    assert "192Mi" in uitvoer
    assert "placeholder" in uitvoer
    assert "(2 keer)" in uitvoer


def test_a_nightly_tune_without_an_oom_is_on_the_screen() -> None:
    """A lowering or a CPU change carries no OOM, so it was visible nowhere."""
    output = _render(
        resource_tunes=[
            ResourceTune(
                component="web",
                timestamp="2026-12-14T03:11:00+00:00",
                source="auto-tune",
                requests={"memory": "128Mi", "cpu": "50m"},
                limits={"memory": "160Mi", "cpu": "1"},
                oom_count=0,
            )
        ]
    )

    assert "web" in output
    assert "14 december 2026" in output
    assert "bijgesteld op het gemeten gebruik" in output
    assert "geheugen request 128Mi en limit 160Mi" in output
    assert "CPU request 50m en limit 1" in output
    assert "auto-tune-resources: false" in output


def test_an_auto_tune_after_ooms_names_what_the_count_counts() -> None:
    """The count is of oom-watcher entries, so behind "bijgesteld op het gemeten gebruik"
    a bare "(2 keer)" would read as two adjustments on measured usage."""
    output = _render(
        resource_tunes=[
            ResourceTune(
                component="web",
                timestamp="2026-12-14T03:11:00+00:00",
                source="auto-tune",
                requests={"memory": "128Mi"},
                limits={"memory": "160Mi"},
                oom_count=2,
            )
        ]
    )

    assert "(2 keer verhoogd na geheugengebrek)" in output


def _deployment(components: list[dict[str, Any]]) -> dict[str, Any]:
    return {"name": "preview", "components": components}


def test_a_container_without_history_yields_nothing() -> None:
    assert latest_resource_tunes(_deployment([{"reference": "web"}])) == []


def test_the_newest_entry_counts_even_without_an_oom() -> None:
    """An auto-tune after an oom-watcher is the last act; the OOM stays counted."""
    tunes = latest_resource_tunes(
        _deployment(
            [
                {
                    "reference": "web",
                    "resources": {
                        "history": [
                            {"timestamp": "2026-12-14T03:00:00+00:00", "limits": {"cpu": "1"}, "source": "auto-tune"},
                            {
                                "timestamp": "2026-12-01T03:00:00+00:00",
                                "limits": {"memory": "320Mi"},
                                "source": "oom-watcher",
                            },
                        ]
                    },
                }
            ]
        )
    )

    assert [(t.component, t.source, t.limits, t.oom_count) for t in tunes] == [("web", "auto-tune", {"cpu": "1"}, 1)]


def test_a_sidecar_gets_a_line_of_its_own() -> None:
    tunes = latest_resource_tunes(
        _deployment(
            [
                {
                    "reference": "web",
                    "resources": {
                        "history": [
                            {"timestamp": "2026-12-14T03:00:00+00:00", "limits": {"cpu": "1"}, "source": "auto-tune"}
                        ]
                    },
                    "sidecar-resources": {
                        "web-application-firewall": {
                            "history": [
                                {
                                    "timestamp": "2026-12-14T03:00:00+00:00",
                                    "limits": {"memory": "320Mi"},
                                    "source": "auto-tune",
                                }
                            ]
                        }
                    },
                }
            ]
        )
    )

    assert [t.component for t in tunes] == ["web", "web (web-application-firewall)"]


def test_an_unexpected_history_does_not_break_the_page() -> None:
    """A history that is not a list, or entries that are not dicts, come from a
    hand-edited project file and must not give a 500."""
    deployment = _deployment(
        [
            {"reference": "web", "resources": {"history": "kapot"}},
            {"reference": "api", "resources": {"history": ["kapot"]}},
            {"reference": "db", "resources": "kapot"},
        ]
    )

    assert latest_resource_tunes(deployment) == []


def test_unexpected_requests_and_limits_stay_empty() -> None:
    """The template reads both as a mapping, so a hand-edited string there would give a 500."""
    tunes = latest_resource_tunes(
        _deployment(
            [
                {
                    "reference": "web",
                    "resources": {"history": [{"source": "auto-tune", "requests": "kapot", "limits": "kapot"}]},
                }
            ]
        )
    )

    assert [(t.requests, t.limits) for t in tunes] == [({}, {})]
    assert "web" in _render(resource_tunes=tunes)


def _store_with(project_data: dict[str, Any]) -> Any:
    store = MagicMock()
    store.get.return_value = SimpleNamespace(data=project_data)
    return store


@pytest.mark.asyncio
async def test_unknown_deployment_returns_404() -> None:
    """A name not in the project file is "not found", not a crash."""
    with (
        patch("opi.web.router.get_current_user", MagicMock(return_value={"email": "u@example.com"})),
        patch("opi.web.router.is_user_authorized_for_project", MagicMock(return_value=True)),
        patch("opi.web.router.get_project_store", MagicMock(return_value=_store_with(_project(["placeholder"])))),
        pytest.raises(HTTPException) as exc_info,
    ):
        await oom_status_fragment(MagicMock(), "dd-mco", "ghost")

    assert exc_info.value.status_code == 404


@pytest.mark.asyncio
async def test_known_deployment_renders_the_fragment(monkeypatch: pytest.MonkeyPatch) -> None:
    """The normal path: the deployment named in the path is found and passed through."""
    monkeypatch.setattr(resource_tuning_service, "get_metrics_connector", lambda: _async(_FakeConnector([])))

    with (
        patch("opi.web.router.get_current_user", MagicMock(return_value={"email": "u@example.com"})),
        patch("opi.web.router.is_user_authorized_for_project", MagicMock(return_value=True)),
        patch("opi.web.router.get_project_store", MagicMock(return_value=_store_with(_project(["placeholder"])))),
        patch("opi.web.router.render", MagicMock(return_value=HTMLResponse("ok"))) as render_mock,
    ):
        await oom_status_fragment(MagicMock(), "dd-mco", "preview")

    context = render_mock.call_args.kwargs["context"]
    assert context["deployment"]["name"] == "preview"


@pytest.mark.asyncio
async def test_a_sidecars_oom_names_the_sidecar_not_the_component_alone() -> None:
    """``oom_components`` renders ``OomObservation.label``, which has to carry the
    container along for a sidecar, or the screen points at the wrong container when the
    reader goes to look at it."""
    from opi.services.resource_tuning_service import OomObservation

    sidecar_observation = OomObservation(component="web", pod="preview-web-abc", container="web-application-firewall")

    with (
        patch("opi.web.router.get_current_user", MagicMock(return_value={"email": "u@example.com"})),
        patch("opi.web.router.is_user_authorized_for_project", MagicMock(return_value=True)),
        patch("opi.web.router.get_project_store", MagicMock(return_value=_store_with(_project(["web"])))),
        patch("opi.web.router.render", MagicMock(return_value=HTMLResponse("ok"))) as render_mock,
        patch(
            "opi.services.resource_tuning_service.observe_recent_oom_kills",
            MagicMock(return_value=_async([sidecar_observation])),
        ),
    ):
        await oom_status_fragment(MagicMock(), "dd-mco", "preview")

    assert render_mock.call_args.kwargs["context"]["oom_components"] == ["web (web-application-firewall)"]


@pytest.mark.asyncio
async def test_a_sidecars_tune_is_listed_under_its_own_name() -> None:
    """A sidecar keeps its own history under ``sidecar-resources``. Reading only the
    component's own history left its adjustment nowhere on the screen."""
    project_data = _project(["web"])
    project_data["deployments"][0]["components"][0]["sidecar-resources"] = {
        "web-application-firewall": {
            "limits": {"memory": "320Mi"},
            "history": [
                {
                    "timestamp": "2026-12-01T03:11:00+00:00",
                    "limits": {"memory": "320Mi"},
                    "source": "oom-watcher",
                }
            ],
        }
    }

    with (
        patch("opi.web.router.get_current_user", MagicMock(return_value={"email": "u@example.com"})),
        patch("opi.web.router.is_user_authorized_for_project", MagicMock(return_value=True)),
        patch("opi.web.router.get_project_store", MagicMock(return_value=_store_with(project_data))),
        patch("opi.web.router.render", MagicMock(return_value=HTMLResponse("ok"))) as render_mock,
        patch(
            "opi.services.resource_tuning_service.observe_recent_oom_kills",
            MagicMock(return_value=_async([])),
        ),
    ):
        await oom_status_fragment(MagicMock(), "dd-mco", "preview")

    assert render_mock.call_args.kwargs["context"]["resource_tunes"] == [
        ResourceTune(
            component="web (web-application-firewall)",
            timestamp="2026-12-01T03:11:00+00:00",
            source="oom-watcher",
            requests={},
            limits={"memory": "320Mi"},
            oom_count=1,
        )
    ]


async def _async(value: Any) -> Any:
    return value
