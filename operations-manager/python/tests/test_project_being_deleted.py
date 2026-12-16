"""A project or deployment on its way out does not look broken (RC-592).

A delete removes the ArgoCD applications and the namespace first and the project file
last. In that window the page reported "Niet in ArgoCD" and "Application not found in
ArgoCD", and offered buttons for a project that is going away. What is measured here is
the HTML a second browser tab gets inside that window, plus the redirect to the project
list once the project is really gone.
"""

from __future__ import annotations

import uuid
from contextlib import contextmanager
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from opi.core.db import session_scope
from opi.http.render.lotc_switch import build_deployment_status_column, deployment_status_tags
from opi.services.persistence.async_tasks import AsyncTask
from opi.services.project_service import ProjectSummary, ProjectUser
from opi.web.deleted_project import ProjectDeletedRedirect, redirect_a_deleted_project
from sqlalchemy import update
from sqlalchemy.exc import OperationalError
from starlette.requests import Request

if TYPE_CHECKING:
    from collections.abc import Iterator

PROJECT = "deletetest"
MEMBER = "baas@rijksoverheid.nl"


def _project_file() -> dict[str, Any]:
    return {
        "schema-version": 2,
        "name": PROJECT,
        "display-name": "Delete test",
        "clusters": ["odcn-production"],
        "users": [{"email": MEMBER, "roles": ["admin", "ops"]}],
        "config": {"age-public-key": "age1public", "age-private-key": "encrypted"},
        "components": [{"name": "web", "type": "single", "ports": {"inbound": [8000]}}],
        "deployments": [
            {
                "name": "main",
                "cluster": "odcn-production",
                "namespace": PROJECT,
                "components": [{"reference": "web", "image": "nginx:1"}],
            },
            {
                "name": "pr-1",
                "cluster": "odcn-production",
                "namespace": PROJECT,
                "components": [{"reference": "web", "image": "nginx:1"}],
            },
        ],
    }


class _Store:
    """The project store with this one project, or with no project at all."""

    def __init__(self, project: ProjectSummary | None) -> None:
        self._project = project

    def get(self, name: str) -> ProjectSummary | None:
        if self._project is None or name != self._project.name:
            return None
        return self._project


class _Tasks:
    """A task service that knows exactly these delete tasks."""

    def __init__(
        self,
        *,
        delete_project: str | None = None,
        delete_deployments: dict[str, str] | None = None,
        completed_by: str | None = None,
        broken: bool = False,
    ) -> None:
        self._delete_project = delete_project
        self._delete_deployments = delete_deployments or {}
        self._completed_by = completed_by
        self._broken = broken

    def _maybe_break(self) -> None:
        if self._broken:
            raise OperationalError("select", {}, Exception("database gone"))

    async def find_open_delete_project(self, project_name: str) -> str | None:
        self._maybe_break()
        return self._delete_project

    async def find_open_delete_deployments(self, project_name: str) -> dict[str, str]:
        self._maybe_break()
        return dict(self._delete_deployments)

    async def get_last_completed_task(self, task_type: str, project_name: str) -> dict | None:
        self._maybe_break()
        if self._completed_by is None:
            return None
        # As the retention sweep leaves it behind: the details are purged, the header stays.
        return {"task_id": "done", "task_type": task_type, "created_by": self._completed_by, "payload": {}}

    async def get_deferred_rollouts(self, project_name: str) -> dict[str, Any]:
        self._maybe_break()
        return {"count": 2, "since": None, "task_types": ["upsert_deployment"], "rollout_in_progress": False}


async def _no_project_key(*_: Any, **__: Any) -> str:
    return ""


def _request(path: str, path_params: dict[str, str], endpoint: Any = None) -> Request:
    from opi.server import app
    from opi.web import router

    scope = {
        "type": "http",
        "method": "GET",
        "path": path,
        "path_params": path_params,
        "raw_path": path.encode(),
        "query_string": b"",
        "headers": [],
        "app": app,
        "router": app.router,
        "session": {},
        "state": {},
        "route": SimpleNamespace(endpoint=endpoint or router.project_details),
    }
    request = Request(scope)
    request.state.user = {"email": MEMBER, "name": "Baas"}
    request.state.csrf_token = "csrf-of-the-test"
    return request


def _setup(monkeypatch: pytest.MonkeyPatch, tasks: _Tasks, *, project_exists: bool = True) -> None:
    from opi.http.auth import authz
    from opi.server import app
    from opi.services import project_authorization
    from opi.web import deleted_project, router

    summary = ProjectSummary(
        name=PROJECT,
        api_key="unused",
        filename=f"{PROJECT}.yaml",
        users=[ProjectUser(email=MEMBER, role="admin")],
        data=_project_file(),
    )
    store = _Store(summary if project_exists else None)
    monkeypatch.setattr(router, "get_project_store", lambda: store)
    monkeypatch.setattr(authz, "get_project_store", lambda: store)
    monkeypatch.setattr(project_authorization, "get_project_store", lambda: store)
    monkeypatch.setattr(deleted_project, "get_project_store", lambda: store)
    # The project key normally comes out of the file with the KEK, which is not what this
    # measures.
    monkeypatch.setattr(router, "get_decoded_project_private_key", _no_project_key)
    monkeypatch.setattr(app.state, "task_service", tasks, raising=False)


async def _page(monkeypatch: pytest.MonkeyPatch, tasks: _Tasks, deployment: str = "") -> str:
    """The project page as HTML: the overview, or the tab of one deployment."""
    from opi.web import router

    _setup(monkeypatch, tasks)
    if deployment:
        path = f"/projects/{PROJECT}/deployments/{deployment}"
        response = await router.project_deployment_details(
            _request(path, {"project_name": PROJECT, "deployment_name": deployment}), PROJECT, deployment
        )
    else:
        path = f"/projects/{PROJECT}/details"
        response = await router.project_details(_request(path, {"project_name": PROJECT}), PROJECT)
    assert response.status_code == 200
    return response.body.decode()


# ------------------------------------------------------------- the notice and the buttons


async def test_the_project_is_being_deleted(monkeypatch: pytest.MonkeyPatch) -> None:
    html = await _page(monkeypatch, _Tasks(delete_project="task-1"))

    assert "Dit project wordt verwijderd" in html
    assert "Volg de voortgang op het tabblad Taken" in html
    assert "nog niet uitgerold" not in html, "a 'Nu verwerken' button does not belong here"
    assert "Project herverwerken" not in html
    assert "Projectgegevens bewerken" not in html
    assert "Deployment toevoegen" not in html
    assert "Project verwijderen" not in html
    assert "Wordt verwijderd" in html, "the status column of the deployment table"
    assert "Niet in ArgoCD" not in html


async def test_without_a_delete_task_nothing_changes(monkeypatch: pytest.MonkeyPatch) -> None:
    """The ordinary case loses nothing: the same notice and the same buttons."""
    html = await _page(monkeypatch, _Tasks())

    assert "Dit project wordt verwijderd" not in html
    assert "nog niet uitgerold" in html
    assert "Project herverwerken" in html
    assert "Projectgegevens bewerken" in html
    assert "Project verwijderen" in html


async def test_one_deployment_is_being_deleted(monkeypatch: pytest.MonkeyPatch) -> None:
    html = await _page(monkeypatch, _Tasks(delete_deployments={"pr-1": "task-2"}), deployment="pr-1")

    assert "Deze deployment wordt verwijderd" in html
    assert "Deployment herstarten" not in html
    assert "Deployment verwijderen" not in html
    assert "Images bewerken" not in html
    assert "Bekijken en bewerken" not in html, "the env-vars button in the deployment panel"


async def test_another_deployment_keeps_its_buttons(monkeypatch: pytest.MonkeyPatch) -> None:
    html = await _page(monkeypatch, _Tasks(delete_deployments={"pr-1": "task-2"}), deployment="main")

    assert "Deze deployment wordt verwijderd" not in html
    assert "Deployment verwijderen" in html
    assert "Images bewerken" in html
    assert "Bekijken en bewerken" in html


async def test_a_database_that_says_nothing_gives_no_notice(monkeypatch: pytest.MonkeyPatch) -> None:
    """A task service that falls over must not take the page with it: nothing is deleted then."""
    html = await _page(monkeypatch, _Tasks(delete_project="task-1", broken=True))

    assert "Dit project wordt verwijderd" not in html
    assert "Project herverwerken" in html


# ----------------------------------------------------------------------- the ArgoCD card


async def test_the_argocd_card_asks_argocd_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    from opi.web import router

    _setup(monkeypatch, _Tasks(delete_deployments={"pr-1": "task-2"}))

    def _never(*_: Any, **__: Any) -> Any:
        raise AssertionError("ArgoCD must not be asked about what is being deleted")

    monkeypatch.setattr("opi.connectors.argo.create_argo_connector", _never)

    path = f"/projects/details/{PROJECT}/argocd-status/pr-1"
    response = await router.argocd_status_fragment(
        _request(path, {"project_name": PROJECT, "deployment_name": "pr-1"}), PROJECT, "pr-1"
    )

    html = response.body.decode()
    assert "Wordt verwijderd" in html
    assert "probleem gevonden" not in html


# ---------------------------------------------------------------------- the status column


def test_the_status_column_only_says_it_is_going() -> None:
    tags = deployment_status_tags(
        replacing_badges=["slaapstand"],
        accompanying_badges=[],
        argocd={"available": True, "health": "Degraded", "sync": "OutOfSync"},
        being_deleted=True,
    )

    assert tags == [{"label": "Wordt verwijderd", "type": "info"}]


def test_the_column_follows_the_delete_task_of_the_project() -> None:
    deployments = [{"name": "main"}, {"name": "pr-1"}]
    argocd = {deployment["name"]: {"available": False} for deployment in deployments}

    whole_project = build_deployment_status_column(deployments, {}, argocd, {"project": "task-1", "deployments": {}})
    one_deployment = build_deployment_status_column(
        deployments, {}, argocd, {"project": None, "deployments": {"pr-1": "task-2"}}
    )

    assert whole_project["main"] == [{"label": "Wordt verwijderd", "type": "info"}]
    assert whole_project["pr-1"] == [{"label": "Wordt verwijderd", "type": "info"}]
    assert one_deployment["pr-1"] == [{"label": "Wordt verwijderd", "type": "info"}]
    assert one_deployment["main"] == [{"label": "Niet in ArgoCD", "type": "default"}]


# --------------------------------------------------------- afterwards: the project list


async def test_a_deleted_project_leads_to_the_project_list(monkeypatch: pytest.MonkeyPatch) -> None:
    _setup(monkeypatch, _Tasks(completed_by=MEMBER), project_exists=False)

    with pytest.raises(ProjectDeletedRedirect):
        await redirect_a_deleted_project(_request(f"/projects/{PROJECT}/details", {"project_name": PROJECT}))


async def test_the_redirect_answers_with_the_project_list() -> None:
    """What the handler of that exception puts on the wire."""
    from opi.server import app

    handler = app.exception_handlers[ProjectDeletedRedirect]
    response = await handler(_request("/projects/x/details", {"project_name": "x"}), ProjectDeletedRedirect())

    assert response.status_code == 302
    assert response.headers["location"] == "/projects"


async def test_without_a_delete_task_the_answer_stays_as_it_was(monkeypatch: pytest.MonkeyPatch) -> None:
    _setup(monkeypatch, _Tasks(), project_exists=False)

    await redirect_a_deleted_project(_request(f"/projects/{PROJECT}/details", {"project_name": PROJECT}))


async def test_somebody_elses_delete_task_does_not_redirect(monkeypatch: pytest.MonkeyPatch) -> None:
    """Otherwise the page tells everyone that a project under this name existed."""
    _setup(monkeypatch, _Tasks(completed_by="somebody-else@rijksoverheid.nl"), project_exists=False)

    await redirect_a_deleted_project(_request(f"/projects/{PROJECT}/details", {"project_name": PROJECT}))


async def test_an_anonymous_visitor_is_not_redirected(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without a user the task table is not even read: the redirect says a project existed.

    The dependency runs BEFORE the authentication of the route, so this is the only thing
    keeping that answer away from a passer-by.
    """
    tasks = _Tasks(completed_by=MEMBER)

    def _never(*_: Any, **__: Any) -> Any:
        raise AssertionError("an anonymous request must not reach the task table")

    monkeypatch.setattr(tasks, "get_last_completed_task", _never)
    _setup(monkeypatch, tasks, project_exists=False)
    request = _request(f"/projects/{PROJECT}/details", {"project_name": PROJECT})
    request.state.user = None

    await redirect_a_deleted_project(request)


async def test_an_empty_address_matches_no_delete_task(monkeypatch: pytest.MonkeyPatch) -> None:
    """A user without an email and a task without a ``created_by`` are not the same person."""
    tasks = _Tasks(completed_by="")

    def _never(*_: Any, **__: Any) -> Any:
        raise AssertionError("an empty address must not reach the task table")

    monkeypatch.setattr(tasks, "get_last_completed_task", _never)
    _setup(monkeypatch, tasks, project_exists=False)
    request = _request(f"/projects/{PROJECT}/details", {"project_name": PROJECT})
    request.state.user = {"email": "", "name": "Niemand"}

    await redirect_a_deleted_project(request)


async def test_an_existing_project_is_not_redirected(monkeypatch: pytest.MonkeyPatch) -> None:
    """A project that is simply there keeps its page, refusal and all."""
    _setup(monkeypatch, _Tasks(completed_by=MEMBER))

    await redirect_a_deleted_project(_request(f"/projects/{PROJECT}/details", {"project_name": PROJECT}))


async def test_the_progress_fragment_of_the_delete_keeps_answering(monkeypatch: pytest.MonkeyPatch) -> None:
    """The poll of the dialog that deletes carries PORTAL_READ, so it is not a project page.

    Redirecting it would break the very progress dialog of whoever started the delete.
    """
    from opi.web import router

    _setup(monkeypatch, _Tasks(completed_by=MEMBER), project_exists=False)

    await redirect_a_deleted_project(
        _request(
            f"/projects/{PROJECT}/task-progress/task-1",
            {"project_name": PROJECT, "task_id": "task-1"},
            endpoint=router.task_progress_fragment,
        )
    )


@contextmanager
def _router_as_the_member(monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    """The real ``web_router`` on a bare app, signed in as the member, project gone."""
    from opi.server import app as real_app
    from opi.web.router import web_router

    _setup(monkeypatch, _Tasks(completed_by=MEMBER), project_exists=False)

    app = FastAPI()
    app.include_router(web_router)
    app.add_exception_handler(ProjectDeletedRedirect, real_app.exception_handlers[ProjectDeletedRedirect])
    app.state.task_service = real_app.state.task_service

    @app.middleware("http")
    async def _as_the_member(request: Request, call_next):  # a test middleware
        request.state.user = {"email": MEMBER, "name": "Baas"}
        return await call_next(request)

    with TestClient(app) as client:
        yield client


async def test_a_fragment_of_a_deleted_project_is_not_redirected(monkeypatch: pytest.MonkeyPatch) -> None:
    """Through the REAL router: only a whole page redirects, never a fragment or JSON.

    htmx follows a 302 and would swap the project list into the card it polls, and
    ``kaart.json`` would get HTML instead of JSON.
    """
    with _router_as_the_member(monkeypatch) as client:
        for path in (
            f"/projects/details/{PROJECT}/argocd-status/main",
            f"/projects/details/{PROJECT}/resource-usage",
            f"/projects/{PROJECT}/kaart.json",
        ):
            assert client.get(path, follow_redirects=False).status_code == 404, path


async def test_a_write_to_a_deleted_project_is_not_redirected(monkeypatch: pytest.MonkeyPatch) -> None:
    """Only a reload lands here; a POST keeps the refusal it gets today."""
    _setup(monkeypatch, _Tasks(completed_by=MEMBER), project_exists=False)
    request = _request(f"/projects/delete/{PROJECT}", {"project_name": PROJECT})
    request.scope["method"] = "POST"

    await redirect_a_deleted_project(request)


async def test_an_existing_project_without_access_stays_403(monkeypatch: pytest.MonkeyPatch) -> None:
    from opi.web import router

    _setup(monkeypatch, _Tasks(completed_by=MEMBER))
    monkeypatch.setattr(router, "is_user_authorized_for_project", lambda *_, **__: False)

    with pytest.raises(HTTPException) as refusal:
        await router.project_details(_request(f"/projects/{PROJECT}/details", {"project_name": PROJECT}), PROJECT)

    assert refusal.value.status_code == 403


# ------------------------------------------------------ the query against a real database


async def _set_status(task_id: str, status: str) -> None:
    """Put a task in the status under test; nothing in production writes a status this way."""
    async with session_scope() as session:
        await session.execute(update(AsyncTask).where(AsyncTask.id == uuid.UUID(task_id)).values(status=status))


@pytest.mark.parametrize("status", ["pending", "claimed", "running"])
async def test_an_open_delete_project_gives_its_id(orm_db, status: str) -> None:
    from opi.services.tasks.async_task_service import AsyncTaskService

    service = AsyncTaskService(cluster="c1")
    row = await service.create_task(
        task_type="delete_project",
        project_name="demo",
        deployment_name=None,
        cluster="c1",
        payload={"project_name": "demo"},
    )
    await _set_status(row["task_id"], status)

    assert await service.find_open_delete_project("demo") == row["task_id"]
    assert await service.find_open_delete_project("other-project") is None


@pytest.mark.parametrize("status", ["completed", "failed"])
async def test_a_finished_delete_project_no_longer_counts(orm_db, status: str) -> None:
    from opi.services.tasks.async_task_service import AsyncTaskService

    service = AsyncTaskService(cluster="c1")
    row = await service.create_task(
        task_type="delete_project",
        project_name="demo",
        deployment_name=None,
        cluster="c1",
        payload={"project_name": "demo"},
    )
    await _set_status(row["task_id"], status)

    assert await service.find_open_delete_project("demo") is None


async def test_a_delete_deployment_is_not_a_delete_project(orm_db) -> None:
    from opi.services.tasks.async_task_service import AsyncTaskService

    service = AsyncTaskService(cluster="c1")
    await service.create_task(
        task_type="delete_deployment",
        project_name="demo",
        deployment_name="pr-1",
        cluster="c1",
        payload={"project_name": "demo", "deployment_name": "pr-1"},
    )

    assert await service.find_open_delete_project("demo") is None


async def test_the_gate_does_not_answer_404_before_the_redirect(monkeypatch: pytest.MonkeyPatch) -> None:
    """Through the REAL router, because that ordering is what went wrong.

    ``enforce_route_action`` is a dependency on ``web_router`` and answers 404 for a project
    that is gone, so the same check inside the page never ran.
    """
    with _router_as_the_member(monkeypatch) as client:
        answer = client.get(f"/projects/{PROJECT}/details", follow_redirects=False)

    assert answer.status_code == 302
    assert answer.headers["location"] == "/projects"
