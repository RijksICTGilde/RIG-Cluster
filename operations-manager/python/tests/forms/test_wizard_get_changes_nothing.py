"""Not one GET of the wizard touches an existing wizard state (RC-609).

The CSRF middleware does not check GET, HEAD, OPTIONS or TRACE (``SAFE_METHODS`` in
``opi/utils/csrf.py``), so a GET that writes is a CSRF route: a link or an ``<img src>`` on
another page could make the wizard of a signed-in user jump a step, change a selection in a
dialog, or wipe a wizard halfway through.

The gate is the table below plus two measurements: every GET route under the wizard prefixes
has a row, and calling it leaves the state files and the session cookie exactly as they were.
Measured on the FILES in ``wizard-sessions/``, not on a spy on ``save_wizard_state``, so a
write road that later runs through another function is caught as well.
"""

from __future__ import annotations

import base64
import copy
import json
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import Depends, FastAPI, Request
from fastapi.testclient import TestClient
from itsdangerous import TimestampSigner
from opi.core.config import settings
from opi.forms.wizard import session as wizard_session
from opi.forms.wizard.session import SESSION_KEY, init_modal_state_tokenized
from opi.http.auth.authz import enforce_route_action
from opi.services.members import MemberKind
from opi.services.project_service import ProjectSummary, ProjectUser
from opi.utils.age import generate_age_key_pair
from opi.web import router_detail_edit
from opi.web.router_approvals import approvals_router
from opi.web.router_detail_edit import detail_edit_router
from opi.web.router_wizard import wizard_router
from opi.web.router_wizard_attachments import wizard_attachments_router
from starlette.middleware.sessions import SessionMiddleware

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

USER_EMAIL = "dev@example.com"
PROJECT = "demo"
SESSION_SECRET = "test"
FLOW = "create-project"

#: The GET routes under the wizard prefixes, and whether one may create a NEW state. A route
#: that is not in this table fails the first test, so a new one gets a row and a judgement.
#: The value is the reason it may create a state, or None when it may not change anything.
WIZARD_GET_ROUTES: dict[str, str | None] = {
    "/forms/wizard/start": None,
    "/forms/wizard/restart": None,
    "/forms/wizard/help/{template_name:path}": None,
    "/forms/wizard/{flow_id}": None,
    "/forms/wizard/{flow_id}/review": None,
    "/forms/wizard/{flow_id}/step/{section_id}": None,
    "/forms/wizard/{flow_id}/attachments/list": None,
    "/projects/{project_name}/modal-wizard/progress/{task_id}": None,
    "/projects/{project_name}/modal-wizard/{flow_id}/step/{section_id}": None,
    "/projects/{project_name}/modal-wizard/{flow_id}": (
        "opens a dialog under a fresh token; no existing state is touched"
    ),
    "/admin/approvals/{project_name}/modal-wizard/{flow_id}": (
        "opens a dialog under a fresh token; no existing state is touched"
    ),
}

#: How the page-wizard routes of the table are called, path -> (url, extra headers).
PAGE_CALLS: dict[str, tuple[str, dict[str, str]]] = {
    "/forms/wizard/start": ("/forms/wizard/start", {}),
    "/forms/wizard/restart": ("/forms/wizard/restart", {}),
    "/forms/wizard/help/{template_name:path}": ("/forms/wizard/help/keycloak", {}),
    "/forms/wizard/{flow_id}": (f"/forms/wizard/{FLOW}", {}),
    "/forms/wizard/{flow_id}/review": (f"/forms/wizard/{FLOW}/review", {}),
    # Another step than the stored one, so a write of ``current_step`` shows up in the file.
    "/forms/wizard/{flow_id}/step/{section_id}": (f"/forms/wizard/{FLOW}/step/identity", {}),
    "/forms/wizard/{flow_id}/attachments/list": (f"/forms/wizard/{FLOW}/attachments/list", {}),
}

#: The same step route over HTMX, which renders the fragment instead of the whole page.
HTMX_STEP = (f"/forms/wizard/{FLOW}/step/identity", {"HX-Request": "true"})

PROJECT_DATA: dict[str, Any] = {
    "name": PROJECT,
    "display-name": "Demo",
    "description": "Demo-project",
    "deployments": [{"name": "live", "cluster": "local", "environment": "acceptatie"}],
}


def _project() -> ProjectSummary:
    return ProjectSummary(
        name=PROJECT,
        filename=f"{PROJECT}.yaml",
        data=copy.deepcopy(PROJECT_DATA),
        users=[ProjectUser(email=USER_EMAIL, roles=["admin", "ops"], type=MemberKind.PERSON)],
    )


@pytest.fixture
def platform_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """A throwaway platform key: the first step generates the project key and wraps it."""
    private_key, public_key = generate_age_key_pair()
    monkeypatch.setattr(settings, "SOPS_AGE_PRIVATE_KEY", private_key)
    monkeypatch.setattr(settings, "SOPS_AGE_PUBLIC_KEY", public_key)
    monkeypatch.setattr(settings, "PROJECT_KEK_PRIVATE_KEY", "")
    monkeypatch.setattr(settings, "PROJECT_KEK_PUBLIC_KEY", "")


@pytest.fixture
def store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, platform_key: None) -> Path:  # setup
    """An empty wizard-session store of its own, and the directory it writes into."""
    monkeypatch.setattr(settings, "TEMP_DIR", str(tmp_path))
    monkeypatch.setattr(settings, "PROJECT_REPO_PASSWORD", "plain:guard-test-password")
    monkeypatch.setattr(wizard_session, "_STORE_DIR", None)
    return tmp_path / "wizard-sessions"


@pytest.fixture
def client(store: Path) -> TestClient:
    """A browser on the page wizard, standing on the second step with data filled in."""
    app = FastAPI()

    @app.middleware("http")
    async def seed_request_state(request: Request, call_next: Any) -> Any:
        request.state.user = {"email": USER_EMAIL, "roles": ["admin"]}
        request.state.csrf_token = "test-csrf-token"
        return await call_next(request)

    app.include_router(wizard_router, dependencies=[Depends(enforce_route_action)])
    app.include_router(wizard_attachments_router, dependencies=[Depends(enforce_route_action)])
    app.add_middleware(SessionMiddleware, secret_key=SESSION_SECRET)

    client = TestClient(app)
    assert client.post(f"/forms/wizard/{FLOW}/new").status_code == 200
    answer = client.post(
        f"/forms/wizard/{FLOW}/step/identity",
        json={"display-name": "Guard", "description": "beschrijving", "clusters": "local", "_goto": "next"},
    )
    assert answer.status_code == 200, answer.text
    return client


@pytest.fixture
def modal_environment() -> Iterator[None]:
    """The store, the user service and the rendering behind the modal routes, but not the gate."""
    store = MagicMock()
    store.get.return_value = _project()
    # The modal seeds its session from one read of the store: data plus the version it came
    # from (RC-614).
    store.read_for_edit = AsyncMock(return_value=(_project().data, "a" * 40))
    users = MagicMock()
    users.is_platform_admin.return_value = False
    patches = [
        patch("opi.http.auth.authz.get_project_store", return_value=store),
        patch("opi.http.auth.authz.get_user_service", return_value=users),
        patch.object(router_detail_edit, "get_project_store", return_value=store),
        patch.object(
            router_detail_edit,
            "_build_backup_restore_context_async",
            new=AsyncMock(return_value={"_cluster_deployments": [{"name": "live"}], "_backup_runs": []}),
        ),
    ]
    for one in patches:
        one.start()
    yield
    for one in reversed(patches):
        one.stop()


@pytest.fixture
def modal_client(store: Path, modal_environment: None) -> TestClient:  # the environment is the setup
    """A browser on the modal wizard of a project."""
    app = FastAPI()

    @app.middleware("http")
    async def seed_request_state(request: Request, call_next: Any) -> Any:
        request.state.user = {"email": USER_EMAIL, "roles": ["admin"]}
        request.state.csrf_token = "test-csrf-token"
        return await call_next(request)

    app.include_router(detail_edit_router, dependencies=[Depends(enforce_route_action)])
    app.include_router(approvals_router, dependencies=[Depends(enforce_route_action)])
    app.add_middleware(SessionMiddleware, secret_key=SESSION_SECRET)
    return TestClient(app)


def _files(store: Path) -> dict[str, str]:
    """Every state file with its content, so a comparison sees exactly what is on disk."""
    return {path.name: path.read_text() for path in sorted(store.glob("*.json"))}


def _token_in_cookie(client: TestClient) -> str | None:
    """The wizard token the session cookie points at.

    The cookie is re-signed on every response, so its VALUE changes without the session
    changing; what matters is the token inside it.
    """
    cookie = client.cookies.get("session")
    if cookie is None:
        return None
    unsigned = TimestampSigner(SESSION_SECRET).unsign(cookie)
    data: dict[str, Any] = json.loads(base64.b64decode(unsigned))
    return data.get(SESSION_KEY)


def test_the_table_names_every_get_route_of_the_wizard() -> None:
    """A new GET route under the wizard prefixes gets a row, and with it a judgement."""
    from opi.server import app

    registered = {
        route.path
        for route in app.routes
        if "GET" in getattr(route, "methods", set())
        and (route.path.startswith("/forms/wizard") or "/modal-wizard" in route.path)
    }

    assert registered == set(WIZARD_GET_ROUTES), (
        "deze GET-routes staan niet in WIZARD_GET_ROUTES (of andersom):\n  "
        + "\n  ".join(sorted(registered ^ set(WIZARD_GET_ROUTES)))
    )


@pytest.mark.parametrize("route", sorted(PAGE_CALLS))
def test_a_page_wizard_get_changes_nothing(client: TestClient, store: Path, route: str) -> None:
    """Every GET of the page wizard leaves the state files and the session token alone."""
    before = _files(store)
    token = _token_in_cookie(client)
    assert before, "the fixture left no wizard state to measure against"
    assert token, "the fixture left no session token to measure against"

    url, headers = PAGE_CALLS[route]
    answer = client.get(url, headers=headers, follow_redirects=False)

    assert answer.status_code < 500, f"{url} answered {answer.status_code}"
    assert _files(store) == before, f"{url} changed the wizard state"
    assert _token_in_cookie(client) == token, f"{url} moved the session to another wizard state"


def test_a_page_wizard_step_over_htmx_changes_nothing(client: TestClient, store: Path) -> None:
    """The same route over HTMX; that is the one navigating used to write through."""
    before = _files(store)
    token = _token_in_cookie(client)

    url, headers = HTMX_STEP
    assert client.get(url, headers=headers).status_code == 200

    assert _files(store) == before, f"{url} changed the wizard state"
    assert _token_in_cookie(client) == token


def test_loading_another_step_does_not_move_the_stored_step(client: TestClient, store: Path) -> None:
    """Rendering step B while the stored step is A: the answer shows B, the state keeps A."""
    stored = json.loads(next(iter(_files(store).values())))
    assert stored["current_step"] == "services"

    answer = client.get(f"/forms/wizard/{FLOW}/step/identity", headers={"HX-Request": "true"})

    assert answer.status_code == 200
    assert answer.headers.get("HX-Push-Url") == f"/forms/wizard/{FLOW}/step/identity"
    assert json.loads(next(iter(_files(store).values())))["current_step"] == "services"


def test_a_jump_from_the_step_bar_lands_on_the_step_it_asks_for(client: TestClient) -> None:
    """A POST with ``_goto`` navigates, whatever the stored step is: the two-tab case."""
    answer = client.post(
        f"/forms/wizard/{FLOW}/step/services",
        json={"_goto": "identity"},
        headers={"HX-Request": "true"},
    )

    assert answer.status_code == 200
    assert answer.headers.get("HX-Push-Url") == f"/forms/wizard/{FLOW}/step/identity"


def test_restart_leaves_a_wizard_in_progress_standing(client: TestClient, store: Path) -> None:
    """``/restart`` only redirects now; wiping a wizard is what ``POST /{flow_id}/new`` does."""
    before = _files(store)

    answer = client.get("/forms/wizard/restart", follow_redirects=False)

    assert answer.status_code == 302
    assert answer.headers["location"] == "/forms/wizard/start"
    assert _files(store) == before


def test_starting_a_new_wizard_replaces_the_old_state(client: TestClient, store: Path) -> None:
    before = _files(store)

    answer = client.post(f"/forms/wizard/{FLOW}/new", follow_redirects=False)

    assert answer.status_code == 303
    assert answer.headers["location"] == f"/forms/wizard/{FLOW}"
    after = _files(store)
    assert len(after) == 1
    assert after != before
    assert json.loads(next(iter(after.values())))["current_step"] == "identity"


def test_the_page_without_a_state_sends_the_user_to_the_start(store: Path) -> None:  # an empty store
    """No state: the GET does not create one, it points at the page that can."""
    app = FastAPI()

    @app.middleware("http")
    async def seed_request_state(request: Request, call_next: Any) -> Any:
        request.state.user = {"email": USER_EMAIL, "roles": ["admin"]}
        request.state.csrf_token = "test-csrf-token"
        return await call_next(request)

    app.include_router(wizard_router, dependencies=[Depends(enforce_route_action)])
    app.add_middleware(SessionMiddleware, secret_key=SESSION_SECRET)

    with TestClient(app) as client:
        answer = client.get(f"/forms/wizard/{FLOW}", follow_redirects=False)

    assert answer.status_code == 303
    assert answer.headers["location"] == "/forms/wizard/start"
    assert not list(store.glob("*.json")) if store.exists() else True


def test_a_modal_wizard_get_changes_nothing(modal_client: TestClient, store: Path) -> None:
    """Loading a modal step (the back button) renders only."""
    token, _state = init_modal_state_tokenized(
        flow_id="modal-edit-identity",
        first_step="identity-edit",
        active_sections=["identity-edit"],
        project_name=PROJECT,
        owner_email=USER_EMAIL,
    )
    before = _files(store)
    assert before

    answer = modal_client.get(
        f"/projects/{PROJECT}/modal-wizard/modal-edit-identity/step/identity-edit",
        params={"_wizard_token": token},
    )

    assert answer.status_code == 200, answer.text
    assert _files(store) == before, "loading a modal step changed the wizard state"


def test_opening_a_modal_leaves_an_existing_state_standing(modal_client: TestClient, store: Path) -> None:
    """``modal_wizard_init`` may create a state, under its OWN token, and no other."""
    token, _state = init_modal_state_tokenized(
        flow_id="modal-edit-identity",
        first_step="identity-edit",
        active_sections=["identity-edit"],
        project_name=PROJECT,
        owner_email=USER_EMAIL,
    )
    before = _files(store)

    answer = modal_client.get(f"/projects/{PROJECT}/modal-wizard/modal-edit-identity")

    assert answer.status_code == 200, answer.text
    after = _files(store)
    assert after[f"{token}.json"] == before[f"{token}.json"], "opening a dialog changed the state that was there"
    assert len(after) == len(before) + 1, "opening a dialog made no state of its own"


def test_the_restore_mode_is_chosen_with_a_post(modal_client: TestClient, store: Path) -> None:
    """The mode selection writes, so it is a POST; the GET is gone (405)."""
    token, state = init_modal_state_tokenized(
        flow_id="modal-restore",
        first_step="restore-target",
        active_sections=["restore-select", "restore-target"],
        project_name=PROJECT,
        owner_email=USER_EMAIL,
    )
    state.base_data = {"_cluster_deployments": [{"name": "live", "namespace": "rig-demo"}]}
    wizard_session.save_modal_state_by_token(token, state)

    url = f"/projects/{PROJECT}/modal-wizard/modal-restore/select-restore-mode"
    assert modal_client.get(url, params={"_wizard_token": token, "restore_mode": "new"}).status_code == 405

    answer = modal_client.post(url, params={"_wizard_token": token, "restore_mode": "new"})

    assert answer.status_code == 200, answer.text
    stored = json.loads(_files(store)[f"{token}.json"])
    assert stored["base_data"]["_restore_mode"] == "new"
