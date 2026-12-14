"""De poort van de upsert weegt elk doelwit dat de BODY aanwijst, niet alleen het pad.

Eén body wijst vier dingen aan die ergens anders staan dan de route laat zien: de
deployment die geschreven wordt (``deploymentName``), de deployment waarvan de database
gekopieerd wordt (``cloneFrom``), de kloon die al op de deployment staat en opnieuw gaat
lopen (``forceClone``) en de hostnaam (``domain_format``, ``subdomain``,
``base_domain``). Zonder deze toetsen kon een pijplijntoken met ``developer-ci`` de
productiedatabase naar een eigen deployment klonen en die op de productiehostnaam zetten
(RC-392 securityreview). Klonen vanaf productie is nu ops, ook als de kloon al op de
deployment staat en alleen opnieuw gaat lopen, en de hostnaam van een BESTAANDE
deployment verzetten ook.

De terugval hoort er ook bij: een naam die geen bestaande deployment is weegt tegen de
HOOGSTE markering van het project, nooit tegen de laagste.
"""

from __future__ import annotations

from copy import deepcopy
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from fastapi import HTTPException
from opi.api.router import UpdateImageRequest, UpsertDeploymentRequest
from opi.api.v2.router import update_image_v2, upsert_deployment_v2
from opi.core.authz.actions import Action, action, deployment_from, deployment_of, marking_if_absent
from opi.core.config import settings
from opi.http.auth.endpoint_util import default_marking, deployment_in_body, enforce, image_only_upsert
from opi.services.members import MemberKind
from opi.services.project_members import hash_of
from opi.services.project_roles import build_resource, resource_path
from opi.services.project_service import ProjectSummary, ProjectToken, ProjectUser
from opi.services.user_service import get_user_service
from starlette.requests import Request

TOKEN_CI = "zad_pijplijn"
TOKEN_OPS = "zad_beheer"
TOKEN_OPS_CI = "zad_uitrol"


def _afgeronde_kloon(bron: str, soort: str = "deployment") -> dict[str, Any]:
    """Een ``clone-from`` dat al een keer gelopen heeft: de normale eindtoestand."""
    return {
        "type": soort,
        "reference": bron,
        "mode": "once",
        "status": {"completed": True, "timestamp": "2026-01-01T00:00:00Z"},
    }


def _project(
    *,
    met_productie: bool = True,
    kloon_op_dev1: dict[str, Any] | None = None,
    domain_on_dev1: dict[str, Any] | None = None,
) -> ProjectSummary:
    """Een project met twee ontwikkeldeployments en, desgewenst, een productiedeployment."""
    dev1: dict[str, Any] = {"name": "dev1", "environment": "ontwikkel", "components": [{"reference": "web"}]}
    if kloon_op_dev1 is not None:
        dev1["clone-from"] = kloon_op_dev1
    if domain_on_dev1 is not None:
        dev1["services"] = [{"reference": "publish-on-web", "config": domain_on_dev1}]
    data: dict[str, Any] = {
        "name": "bouwput",
        "components": [{"name": "web"}],
        "deployments": [
            dev1,
            {"name": "dev2", "environment": "ontwikkel", "components": [{"reference": "web"}]},
            {
                "name": "prod1",
                "environment": "productie" if met_productie else "acceptatie",
                "components": [{"reference": "web"}],
            },
        ],
    }
    verloopt = datetime.now(UTC) + timedelta(days=30)
    return ProjectSummary(
        name="bouwput",
        filename="projects/bouwput.yaml",
        users=[
            ProjectUser(
                type=MemberKind.SERVICE_ACCOUNT,
                name="pijplijn",
                roles=["developer-ci"],
                tokens=[ProjectToken(name="ci", expires=verloopt, hash=hash_of(TOKEN_CI))],
            ),
            ProjectUser(
                type=MemberKind.SERVICE_ACCOUNT,
                name="uitrol",
                roles=["ops-ci"],
                tokens=[ProjectToken(name="ci", expires=verloopt, hash=hash_of(TOKEN_OPS_CI))],
            ),
            ProjectUser(
                email="beheer@rijksoverheid.nl",
                roles=["ops"],
                tokens=[ProjectToken(name="cli", expires=verloopt, hash=hash_of(TOKEN_OPS))],
            ),
        ],
        data=data,
    )


@pytest.fixture(autouse=True)
def _iedereen_mag_het_platform_op(monkeypatch: pytest.MonkeyPatch) -> None:
    """De platformtoegang is een eigen controle; hier gaat het om de rollen."""
    monkeypatch.setattr(get_user_service(), "is_email_allowed", lambda email: True)


class _Body:
    """Zo veel van ``UpsertDeploymentRequest`` als de poort leest."""

    def __init__(self, deploymentName: str) -> None:
        self.deploymentName = deploymentName


def _request(token: str = "") -> Request:
    """Een echt verzoek: de poort leest headers, path_params en state."""
    return Request(
        {
            "type": "http",
            "method": "POST",
            "scheme": "http",
            "server": ("test", 80),
            "root_path": "",
            "path": "/api/v2/projects/bouwput/:upsert-deployment",
            "query_string": b"",
            "headers": [(b"x-api-key", token.encode())] if token else [],
            "path_params": {},
            "state": {},
        }
    )


@action(Action.DEPLOYMENT_WRITE)
@deployment_from(deployment_in_body)
async def _route(request: Request, project_name: str, deployment_data: Any) -> None:
    """Een route met dezelfde verklaring als de upsert."""


async def _laat_toe(token: str, deployment_naam: str) -> Request:
    """Draai de routepoort voor dit token op deze deployment, en geef het verzoek terug."""
    project = _project()
    verzoek = _request()
    store = MagicMock()
    store.get.return_value = project
    with patch("opi.http.auth.endpoint_util.get_project_store", return_value=store):
        await enforce(
            verzoek,
            token,
            _route,
            project,
            route_kwargs={"project_name": project.name, "deployment_data": _Body(deployment_naam)},
        )
    return verzoek


def test_deployment_in_body_leest_de_naam_uit_het_veld() -> None:
    assert deployment_in_body(deployment_data=_Body("dev1")) == "dev1"
    assert deployment_in_body(deployment_data=_Body("")) is None
    assert deployment_in_body(deployment_data=None) is None


def test_deployment_of_leest_de_verklaring_van_de_route() -> None:
    """Een route zonder verklaring wijst geen deployment aan; met wel."""

    async def kaal(request: Request) -> None: ...

    assert deployment_of(kaal, {}) is None
    assert deployment_of(_route, {"project_name": "bouwput", "deployment_data": _Body("prod1")}) == "prod1"


def test_een_onbekende_naam_valt_terug_op_de_hoogste_markering() -> None:
    """De terugval kan alleen strenger uitvallen, nooit ruimer."""
    project = _project()
    for naam in ("PROD1", "nieuw", None):
        doel = build_resource(
            project,
            project_name=project.name,
            path=resource_path(project.name, naam),
            deployment=naam,
        )
        assert doel.environment == "productie", naam


@pytest.mark.asyncio
async def test_de_pijplijn_mag_zijn_eigen_ontwikkeldeployment_schrijven() -> None:
    await _laat_toe(TOKEN_CI, "dev1")


@pytest.mark.asyncio
async def test_de_pijplijn_mag_de_productiedeployment_niet_schrijven() -> None:
    with pytest.raises(HTTPException) as fout:
        await _laat_toe(TOKEN_CI, "prod1")
    assert fout.value.status_code == 403


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("token", "body", "verwacht"),
    [
        (TOKEN_CI, {"deploymentName": "dev1"}, 202),
        (TOKEN_CI, {"deploymentName": "prod1"}, 403),
        (TOKEN_CI, {"deploymentName": "dev1", "cloneFrom": "prod1", "forceClone": True}, 403),
        (TOKEN_CI, {"deploymentName": "dev1", "cloneFrom": "dev2"}, 202),
        (TOKEN_CI, {"deploymentName": "dev1", "subdomain": "wies"}, 403),
        (TOKEN_OPS, {"deploymentName": "dev1", "cloneFrom": "prod1", "forceClone": True}, 202),
        (TOKEN_OPS, {"deploymentName": "dev1", "subdomain": "wies"}, 202),
    ],
)
async def test_de_upsert_weegt_elk_doelwit_in_de_body(
    token: str, body: dict[str, Any], verwacht: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """De hele route, zoals een pijplijn hem aanroept."""
    await _roep_de_upsert_aan(token, body, verwacht, monkeypatch, _project())


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("body", "verwacht"),
    [
        ({"deploymentName": "nieuw", "subdomain": "wies"}, 202),
        ({"deploymentName": "dev1", "subdomain": "wies"}, 403),
    ],
)
async def test_het_domeindrietal_weegt_alleen_op_een_bestaande_deployment(
    body: dict[str, Any], verwacht: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Een NIEUWE deployment krijgt zijn hostnaam mee uit deployment.write; verzetten is ops."""
    await _roep_de_upsert_aan(TOKEN_CI, body, verwacht, monkeypatch, _project(met_productie=False))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("body", "verwacht"),
    [
        ({"deploymentName": "dev1", "subdomain": "wies"}, 202),
        ({"deploymentName": "dev1", "subdomain": "wies", "domain_format": "subdomain"}, 202),
        ({"deploymentName": "dev1", "subdomain": "tad"}, 403),
        ({"deploymentName": "dev1", "subdomain": "wies", "domain_format": "component-subdomain"}, 403),
        ({"deploymentName": "dev1", "base_domain": "rijksapp.nl"}, 403),
    ],
)
async def test_only_a_changed_domain_field_needs_ops(
    body: dict[str, Any], verwacht: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A repeated deploy that sends the stored hostname moves nothing.

    Also the test on the order inside ``update_project``: a subdomain on request makes the
    approval guard create a publish-on-web block at project level. Recorded BEFORE the
    weighing, the difference read that as "a service was selected" (``service.add``) and
    refused a pipeline token the web address of its own deployment.
    """
    domain = {"domain-format": "subdomain", "subdomain": "wies"}
    await _roep_de_upsert_aan(
        TOKEN_CI, body, verwacht, monkeypatch, _project(met_productie=False, domain_on_dev1=domain)
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("token", "body", "kloon", "verwacht"),
    [
        # forceClone zonder cloneFrom laat de kloon lopen die AL op dev1 staat: de bron
        # daarvan weegt, want de aanroeper kiest hier het moment en niet de bron.
        (TOKEN_CI, {"deploymentName": "dev1", "forceClone": True}, _afgeronde_kloon("prod1"), 403),
        (TOKEN_CI, {"deploymentName": "dev1", "forceClone": True}, _afgeronde_kloon("dev2"), 202),
        (TOKEN_OPS, {"deploymentName": "dev1", "forceClone": True}, _afgeronde_kloon("prod1"), 202),
        # Zonder forceClone verzet deze aanroep de kloon niet, dus er is niets te wegen.
        (TOKEN_CI, {"deploymentName": "dev1"}, _afgeronde_kloon("prod1"), 202),
        # Niets opgeslagen: forceClone kloont dan nergens vandaan.
        (TOKEN_CI, {"deploymentName": "dev1", "forceClone": True}, None, 202),
        # Een cloneFrom in de body VERVANGT de opgeslagen bron, dus die weegt en de oude niet.
        (TOKEN_CI, {"deploymentName": "dev1", "cloneFrom": "dev2", "forceClone": True}, _afgeronde_kloon("prod1"), 202),
        # Een bron die geen deployment van dit project is weegt op projectniveau, en dus
        # tegen de hoogste markering: in een project met productie is dat ops.
        (TOKEN_CI, {"deploymentName": "dev1", "forceClone": True}, _afgeronde_kloon("nacht", "backup"), 403),
    ],
)
async def test_forceclone_weegt_de_kloon_die_al_op_de_deployment_staat(
    token: str, body: dict[str, Any], kloon: dict[str, Any] | None, verwacht: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """De overslag op "once en afgerond" wijkt voor force_clone, dus dit kloont echt opnieuw."""
    await _roep_de_upsert_aan(token, body, verwacht, monkeypatch, _project(kloon_op_dev1=kloon))


async def _no_save(*_args: Any, **_kwargs: Any) -> None:
    """The write boundary: these tests measure the gate, not what gets written."""
    return None


async def _roep_de_upsert_aan(
    token: str, body: dict[str, Any], verwacht: int, monkeypatch: pytest.MonkeyPatch, project: ProjectSummary
) -> None:
    verzoek = _request(token)
    store = MagicMock()
    store.get.return_value = project

    async def _taak(**_: Any) -> dict[str, Any]:
        return {"task_id": "t-1", "status": "pending", "task_type": "rollout_project"}

    monkeypatch.setattr("opi.http.task_helpers.create_async_task", _taak)

    # Since RC-530 the write happens in the request; what is measured here is the gate in
    # front of it, so the save is mocked. The project carries a cluster and a repository,
    # because a create fills those in from it.
    async def _contents(**_: Any) -> dict[str, Any]:
        data = dict(project.data or {})
        data.setdefault("clusters", ["local"])
        data.setdefault("repositories", [{"name": "main-repo"}])
        return data

    manager = MagicMock()
    manager.get_contents = _contents
    manager.save_and_commit_project = _no_save
    manager.close = _no_save
    with (
        patch("opi.http.auth.endpoint_util.get_project_store", return_value=store),
        patch("opi.api.v2.router.get_project_store", return_value=store),
        patch("opi.http.auth.step_up_conditions.get_project_store", return_value=store),
        patch("opi.http.project_edit.ProjectManager", return_value=manager),
    ):
        try:
            antwoord = await upsert_deployment_v2(
                request=verzoek,
                project_name=project.name,
                deployment_data=UpsertDeploymentRequest(**{"components": [], **body}),
                rollout=True,
            )
        except HTTPException as fout:
            gekregen, reden = fout.status_code, fout.detail
        else:
            gekregen, reden = antwoord.status_code, antwoord.body

    # 202 in the expectation means "the gate lets it through". Since RC-530 the route writes
    # in the request, so a request that is allowed and changes nothing answers 200: there is
    # no rollout task to point at. What is measured here is the gate.
    if verwacht == 202:
        assert gekregen in (200, 202), reden
    else:
        assert gekregen == verwacht, reden


_IMAGE = [{"reference": "web", "image": "ghcr.io/minbzk/web:2"}]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("token", "body", "expected"),
    [
        # A new deployment weighs as the marking it gets, not as production.
        (TOKEN_CI, {"deploymentName": "pr-349", "components": _IMAGE}, 202),
        (TOKEN_CI, {"deploymentName": "pr-349", "environment": "test"}, 202),
        (TOKEN_CI, {"deploymentName": "pr-349", "environment": "productie"}, 403),
        (TOKEN_CI, {"deploymentName": "pr-349", "cloneFrom": "prod1"}, 403),
        (TOKEN_OPS_CI, {"deploymentName": "pr-349", "components": _IMAGE}, 403),
    ],
)
async def test_a_new_deployment_weighs_as_its_own_marking(
    token: str, body: dict[str, Any], expected: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """In a project with production, creating a preview is not a production write."""
    await _roep_de_upsert_aan(token, body, expected, monkeypatch, _project())


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("token", "body", "expected"),
    [
        # Only images move: that is image-replace, which ops-ci may do on production.
        (TOKEN_OPS_CI, {"deploymentName": "prod1", "components": _IMAGE}, 202),
        (TOKEN_OPS_CI, {"deploymentName": "prod1", "components": _IMAGE, "environment": "productie"}, 202),
        (TOKEN_OPS_CI, {"deploymentName": "dev1", "components": _IMAGE}, 202),
        # Anything beyond images stays deployment.write, which ops-ci does not hold.
        (TOKEN_OPS_CI, {"deploymentName": "prod1", "components": [{"reference": "api", "image": "ghcr.io/a:1"}]}, 403),
        (TOKEN_OPS_CI, {"deploymentName": "prod1", "components": _IMAGE, "subdomain": "wies"}, 403),
        (TOKEN_OPS_CI, {"deploymentName": "prod1", "components": _IMAGE, "cloneFrom": "dev1"}, 403),
        (TOKEN_OPS_CI, {"deploymentName": "dev1", "components": _IMAGE, "environment": "test"}, 403),
        # image-replace on production is still not developer-ci's.
        (TOKEN_CI, {"deploymentName": "prod1", "components": _IMAGE}, 403),
    ],
)
async def test_an_image_only_upsert_weighs_as_image_replace(
    token: str, body: dict[str, Any], expected: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The deploy action always upserts, so this is how ops-ci deploys to production."""
    await _roep_de_upsert_aan(token, body, expected, monkeypatch, _project())


@action(Action.DEPLOYMENT_DELETE)
@marking_if_absent(default_marking)
async def _delete_route(request: Request, project_name: str, deployment_name: str) -> None:
    """A route with the same declaration as the deployment delete."""


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("deployment_name", "allowed"),
    [("pr-349", True), ("dev1", True), ("prod1", False)],
)
async def test_developer_ci_deletes_any_deployment_that_is_not_production(deployment_name: str, allowed: bool) -> None:
    """A deployment that is already gone weighs as the default, so the route can answer 404."""
    project = _project()
    request = _request()
    request.scope["path_params"] = {"project_name": project.name, "deployment_name": deployment_name}
    store = MagicMock()
    store.get.return_value = project
    with patch("opi.http.auth.endpoint_util.get_project_store", return_value=store):
        if allowed:
            await enforce(request, TOKEN_CI, _delete_route, project)
        else:
            with pytest.raises(HTTPException) as refused:
                await enforce(request, TOKEN_CI, _delete_route, project)
            assert refused.value.status_code == 403


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ({"componentName": "web", "newImageUrl": "ghcr.io/minbzk/web:2"}, 202),
        # ``registry`` is a documented field of this route: the merge writes it into the
        # deployment component, so it has to weigh as image-replace too.
        ({"componentName": "web", "newImageUrl": "ghcr.io/minbzk/web:2", "registry": "ghcr"}, 202),
    ],
)
async def test_the_image_route_on_production_is_image_replace_registry_and_all(
    body: dict[str, Any], expected: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """This is how an ops-ci pipeline deploys to production, also from a private registry."""
    project = _project()
    assert project.data is not None
    project.data["services"] = [{"image-registries": {"config": {"registries": [{"name": "ghcr"}]}}}]
    for deployment in project.data["deployments"]:
        deployment["cluster"] = settings.CLUSTER_MANAGER
    request = _request(TOKEN_OPS_CI)
    store = MagicMock()
    store.get.return_value = project

    async def _task(**_: Any) -> dict[str, Any]:
        return {"task_id": "t-1", "status": "pending", "task_type": "rollout_project"}

    monkeypatch.setattr("opi.http.task_helpers.create_async_task", _task)

    async def _contents(**_: Any) -> dict[str, Any]:
        return deepcopy(project.data or {})

    manager = MagicMock()
    manager.get_contents = _contents
    manager.save_and_commit_project = _no_save
    manager.close = _no_save
    with (
        patch("opi.http.auth.endpoint_util.get_project_store", return_value=store),
        patch("opi.api.v2.router.get_project_store", return_value=store),
        patch("opi.http.project_edit.ProjectManager", return_value=manager),
    ):
        try:
            answer = await update_image_v2(
                request=request,
                project_name=project.name,
                deployment_name="prod1",
                image_data=UpdateImageRequest(**body),
                rollout=True,
            )
        except HTTPException as refusal:
            got, reason = refusal.status_code, refusal.detail
        else:
            got, reason = answer.status_code, answer.body
    assert got == expected, reason


_IMAGE_WITH_ENV_VARS = [{"reference": "web", "image": "ghcr.io/minbzk/web:2", "env_vars": {"A_ONE": "1"}}]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("token", "deployment"),
    [(TOKEN_CI, "dev1"), (TOKEN_OPS_CI, "prod1"), (TOKEN_OPS_CI, "dev1")],
)
async def test_env_vars_in_the_body_ask_for_service_write_values(
    token: str, deployment: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An upsert that sets values asks for the right the values endpoints ask for (RC-624).

    Neither pipeline role holds it, so a pipeline deploys an image and leaves the values to
    ``ops``, on production with a second factor.
    """
    body = {"deploymentName": deployment, "components": _IMAGE_WITH_ENV_VARS}
    await _roep_de_upsert_aan(token, body, 403, monkeypatch, _project())


def test_image_only_upsert_is_not_image_only_with_env_vars() -> None:
    """With values in the body the upsert replaces more than images, so the shortcut is off."""
    project = _project()
    store = MagicMock()
    store.get.return_value = project
    with patch("opi.http.auth.endpoint_util.get_project_store", return_value=store):
        images = UpsertDeploymentRequest(deploymentName="dev1", components=_IMAGE)
        with_values = UpsertDeploymentRequest(deploymentName="dev1", components=_IMAGE_WITH_ENV_VARS)
        empty_values = UpsertDeploymentRequest(
            deploymentName="dev1", components=[{"reference": "web", "image": "ghcr.io/minbzk/web:2", "env_vars": {}}]
        )

        assert image_only_upsert(project_name=project.name, deployment_data=images) is Action.DEPLOYMENT_IMAGE_REPLACE
        assert image_only_upsert(project_name=project.name, deployment_data=with_values) is None
        # An empty map sets nothing, so it stays an image replace.
        assert (
            image_only_upsert(project_name=project.name, deployment_data=empty_values)
            is Action.DEPLOYMENT_IMAGE_REPLACE
        )
