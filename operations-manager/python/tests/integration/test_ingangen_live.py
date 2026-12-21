"""Every project-file entrance without a live measurement, end to end (RC-544).

``tests/integration/test_tasks_live.py`` covers the API routes that carry the change in the
request body: components, upsert, image, services, values, schemas, attachments, clones and
rotations. RC-530 routed every OTHER entrance through the same editables engine and
``update_project`` as well, and a large part of those entrances is touched by no series with
real dependencies: members and tokens over both the API and the portal, the approval
decision, the portal deletions, releasing a resource wish, the edit modal, the config PATCH
and DELETE, the API refresh, the portal wizard, and a task of an old type still in the
queue.

This file measures those, in the same group and with the same setup as its neighbour:
``task test-taken`` runs both. The chain runs on a project of its OWN, created through
``POST /api/v2/projects`` and given REAL members: a second person, a service account with a
token, and a role that is not admin. That is the case the unit fixtures of RC-530 missed, so
every scenario that does not change the member list asserts afterwards that the list is
byte-identical, token hashes included.

Per scenario: the route with its real authorisation, the status code and the shape of the
answer, then the file in Forgejo, then what the cluster has to show when the change rolls
anything out. Every refusal is measured too, and after a refusal the file is unchanged.
"""

from __future__ import annotations

import asyncio
import copy
import re
import time
from typing import TYPE_CHECKING, Any

import httpx
import pytest
import pytest_asyncio
from opi.core.cluster_config import get_ingress_postfix
from opi.core.config import settings
from opi.core.database_pools import close_database_pools
from opi.services.approvals import collect_approval_items
from opi.services.project_environment import Omgeving
from opi.services.project_store import reset_project_store
from opi.services.schema_migration import PROJECT_API_ACCOUNT
from opi.services.tasks.async_task_service import TaskType
from tests.integration import forgejo_live, kubernetes_live, startup_live, tasks_live
from tests.integration.tasks_live import PREFIX, AppUnderTest

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Iterator

# One loop for the module, for the same reason as the neighbouring file: the server and its
# pools live in the loop of the tests.
pytestmark = [
    pytest.mark.requires_infra,
    pytest.mark.tasks_live,
    pytest.mark.serial,
    pytest.mark.asyncio(loop_scope="module"),
]

#: How long a task may take. A safety net, not a waiting mechanism.
TASK_TIMEOUT = 900.0

#: How long a state in the cluster may take after the task is done.
CLUSTER_TIMEOUT = 300.0

#: The password of the throwaway roles of the setup. Placeholder shape, and it only reaches
#: the containers of this group.
SETUP_PASSWORD = "example-Wachtwoord-1234"

#: The project of this chain. Its own postfix, because ``FIXED_PROJECT_POSTFIX`` makes the
#: derived name predictable and the neighbouring file already owns ``zadta-tsk``. The prefix
#: stays ``zadta``, so the cleanup of the group finds it.
POSTFIX = "ing"
DISPLAY_NAME = "zadtaingang"
PROJECT = f"{PREFIX}-{POSTFIX}"

#: The project the portal wizard creates, in its own scenario. Another postfix for the same
#: reason, and still under the prefix the cleanup sweeps.
WIZARD_POSTFIX = "wiz"
WIZARD_DISPLAY_NAME = "zadtawizard"
WIZARD_PROJECT = f"{PREFIX}-{WIZARD_POSTFIX}"

#: The second person of the project: a member with a role that is not admin. Added through
#: the team modal, because adding a PERSON goes along the Team tab and not along the API.
DEVELOPER_EMAIL = "dev@sandbox.rijksapp.dev"

#: The service accounts and tokens the member scenarios work with.
API_ACCOUNT = "meting-api"
PORTAL_ACCOUNT = "meting-portaal"
TOKEN_NAME = "meting"
TOKEN_DAYS = 1

#: The component and the deployment that give the chain something to delete and to roll out.
COMPONENT = "web"
SECOND_COMPONENT = "api"
DEPLOYMENT = "main"
SECOND_DEPLOYMENT = "tweede"

#: The marking that makes a component weigh as production, as it stands in the file.
PRODUCTION = Omgeving.PRODUCTIE.value

#: The services of this project. Only what these entrances need: a published component for
#: the ingress, storage for the config PATCH and its size approval, attachments for the
#: portal removal, and env vars for the old values task. No Keycloak and no database: the
#: realm and the database are measured by the neighbouring file, and every service here
#: costs a round against the real dependency.
SERVICES = ("publish-on-web", "persistent-storage", "attachments", "user-env-vars")

#: The storage mounts the config PATCH adds and removes.
MOUNT = {"name": "data", "size": "100Mi", "mount-path": "/data"}
SECOND_MOUNT = {"name": "extra", "size": "100Mi", "mount-path": "/extra"}

#: A size above the free ceiling (2Gi), so the write asks for an approval of its own.
BIG_MOUNT = {"name": "groot", "size": "5Gi", "mount-path": "/groot"}

#: The attachment the portal removal works on.
ATTACHMENT_ID = f"{PREFIX}-ing-bijlage"
ATTACHMENT_PATH = "/etc/meting/bijlage.txt"
ATTACHMENT_CONTENT = b"inhoud van de ingangsmeting\n"

#: The resource field the portal hands back to the tuner, and the limit that pins it.
PINNED_FIELD = "limits_memory"
PINNED_LIMIT = "192Mi"

#: How long a step-up of the API is reused before this file activates a new one. Below the
#: five-minute window of ``STEP_UP_WINDOW_MINUTES`` and above the thirty seconds of one TOTP
#: step, so two activations never offer the same code twice (the replay guard refuses that).
STEP_UP_REUSE_SECONDS = 120.0


@pytest.fixture(autouse=True)
def no_api_step_up() -> None:
    """Overrides the root conftest, which mocks ``is_fresh`` to False for every test.

    This group measures the real step-up: the code goes in through ``POST /api/v2/step-up``
    and the table it lands in is what the next call reads.
    """


@pytest.fixture(scope="module")
def forgejo() -> Iterator[forgejo_live.ForgejoApi]:
    tasks_live.assert_local()
    api = forgejo_live.ForgejoApi()
    yield api
    api.drop_token()


@pytest.fixture(scope="module")
def kubectl() -> kubernetes_live.Kubectl:
    return kubernetes_live.Kubectl()


class World:
    """What the scenarios hand each other: the server, and what legitimates the project.

    An object instead of a fixture per value, because the key of the project exists only
    after the first scenario: it comes out of the creation answer once.
    """

    def __init__(self, app: AppUnderTest, otp_secret: str) -> None:
        self.app = app
        self.otp_secret = otp_secret
        self.api_key = ""
        self.api_token = ""
        self.bearer = ""
        self.stepped_up_at = 0.0

    @property
    def base_url(self) -> str:
        return self.app.base_url


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def world(
    forgejo: forgejo_live.ForgejoApi,
    kubectl: kubernetes_live.Kubectl,
    tmp_path_factory: pytest.TempPathFactory,
) -> AsyncIterator[World]:
    """The world as OPI meets it, and the cleanup afterwards.

    The same setup as the neighbouring file, with two things of its own: the postfix that
    makes this project's name predictable, and the second factor of the admin, set up the
    way a user does it so the API member routes can activate a step-up.
    """
    private_key, public_key = tasks_live.platform_keys(kubectl)
    with pytest.MonkeyPatch.context() as patch:
        tasks_live.patch_settings(
            patch,
            forgejo,
            platform_private_key=private_key,
            platform_public_key=public_key,
            temp_dir=tmp_path_factory.mktemp("temp"),
        )
        tasks_live.enable_background_tasks(patch)
        tasks_live.resolve_platform_names(patch)
        patch.setattr(settings, "FIXED_PROJECT_POSTFIX", POSTFIX)
        # An empty disk belongs to an empty cluster: a warm copy of an earlier run carries
        # the history of a repository this fixture has just recreated.
        patch.setattr("opi.connectors.git_repo.GIT_REPOS_DIR", str(tmp_path_factory.mktemp("git-repos")))
        tasks_live.route_deployments_repo_through_host(patch, forgejo, tmp_path_factory.mktemp("git-config"))

        await tasks_live.drop_everything(kubectl, forgejo)
        tasks_live.fresh_platform_repos(forgejo)
        await tasks_live.wait_for_mounted_platform_key(kubectl, private_key)
        tasks_live.install_app_of_apps(kubectl)
        await tasks_live.prepare_platform_databases(SETUP_PASSWORD)

        app = AppUnderTest()
        await app.start()
        tasks_live.assert_warm_worktree_is_the_setup()
        try:
            secret = await asyncio.to_thread(
                tasks_live.enroll_admin_otp, app.base_url, await tasks_live.admin_session_cookie()
            )
            yield World(app, secret)
        finally:
            await app.stop()
            await close_database_pools()
            reset_project_store()
            startup_live.forget_collectors()
            await tasks_live.drop_everything(kubectl, forgejo)
            await tasks_live.drop_platform_databases()


# ==================== How a call reaches a route ====================


async def _api(
    world: World, method: str, path: str, body: dict[str, Any] | None = None, *, key: str | None = None
) -> httpx.Response:
    """One API call with the project key, as the raw answer.

    Not ``sandbox_api.start_task``: that one asserts a 202 and hands back only the task id,
    and half of the scenarios here measure a refusal.
    """
    async with httpx.AsyncClient(base_url=world.base_url, timeout=180.0) as client:
        return await client.request(method, path, json=body, headers={"X-API-Key": key or world.api_key})


async def _api_task(world: World, method: str, path: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
    """One API call that starts a rollout, awaited through the queue."""
    answer = await _api(world, method, path, body)
    assert answer.status_code == 202, f"{method} {path} gave {answer.status_code}: {answer.text[:600]}"
    task_id = answer.headers.get("Location", "").rsplit("/", 1)[-1] or answer.json().get("task_id")
    assert task_id, f"{method} {path} answered 202 without a task to poll: {answer.text[:600]}"
    return await tasks_live.await_task_in_queue(task_id, timeout=TASK_TIMEOUT)


async def _admin_bearer(world: World) -> dict[str, str]:
    """A bearer token of the admin with a fresh step-up, reused inside the window.

    The member routes of the API want an SSO token (a project key belongs to nobody, and a
    machine has no second factor) plus a step-up on top of it. The activation is bound to the
    login session of the token, so a new login would throw the step-up away.
    """
    if world.bearer and time.monotonic() - world.stepped_up_at < STEP_UP_REUSE_SECONDS:
        return {"Authorization": f"Bearer {world.bearer}"}
    token = await asyncio.to_thread(tasks_live.bearer_token)
    headers = {"Authorization": f"Bearer {token}"}
    async with httpx.AsyncClient(base_url=world.base_url, timeout=120.0) as client:
        answer = await client.post(
            "/api/v2/step-up", json={"code": tasks_live.next_otp_code(world.otp_secret)}, headers=headers
        )
    assert answer.status_code == 200, f"the step-up gave {answer.status_code}: {answer.text[:600]}"
    world.bearer = token
    world.stepped_up_at = time.monotonic()
    return headers


async def _bearer_call(world: World, method: str, path: str, body: dict[str, Any] | None = None) -> httpx.Response:
    """One member call over the API: SSO token plus a fresh step-up."""
    headers = await _admin_bearer(world)
    async with httpx.AsyncClient(base_url=world.base_url, timeout=180.0) as client:
        return await client.request(method, path, json=body, headers=headers)


async def _portal(world: World, *, step_up: bool = True, email: str = tasks_live.ADMIN_EMAIL) -> tasks_live.WebRoutes:
    """The portal routes with a session of *email*, and the step-up stamp it asks for."""
    return tasks_live.WebRoutes(world.base_url, await tasks_live.session_cookie(step_up=step_up, email=email))


def _modal_progress_task(answer: httpx.Response) -> str | None:
    """The task a modal wizard handed over, or None when it decided nothing had to roll out.

    The dialog answers with the fragment that polls ``modal-wizard/progress/<task_id>``, and
    with the success fragment when there is nothing to reconcile.
    """
    found = re.search(r"/modal-wizard/progress/([0-9a-fA-F-]{36})", answer.text)
    return found.group(1) if found else None


def _task_id_from_fragment(answer: httpx.Response) -> str:
    """The task id out of the progress fragment a portal route answers with."""
    assert answer.status_code == 200, f"the portal route refused the request: {answer.status_code} {answer.text[:500]}"
    assert "data-step-up" not in answer.text, "the portal asked for a step-up instead of starting the task"
    found = re.search(r"/task-progress/([0-9a-fA-F-]{36})", answer.text)
    assert found is not None, f"no task id in the progress fragment: {answer.text[:800]}"
    return found.group(1)


# ==================== The read-back channels of this file ====================


def _file(forgejo: forgejo_live.ForgejoApi, project: str = PROJECT) -> dict[str, Any]:
    """The committed project file. Absent is a failed test: every scenario has one."""
    data = tasks_live.project_file(forgejo, project)
    assert data is not None, f"the project file of '{project}' is not in the zad-projects repo"
    return data


def _members(forgejo: forgejo_live.ForgejoApi, project: str = PROJECT) -> list[dict[str, Any]]:
    """The member list exactly as it stands, token hashes included."""
    return copy.deepcopy(_file(forgejo, project).get("users") or [])


def _member(forgejo: forgejo_live.ForgejoApi, name: str, project: str = PROJECT) -> dict[str, Any] | None:
    for member in _members(forgejo, project):
        if str(member.get("email", "")).lower() == name.lower() or member.get("name") == name:
            return member
    return None


def _token_hashes(member: dict[str, Any] | None) -> dict[str, str]:
    """The token hashes of one member, keyed on the token name."""
    if member is None:
        return {}
    return {entry["name"]: entry.get("hash", "") for entry in member.get("tokens") or [] if isinstance(entry, dict)}


def _people(forgejo: forgejo_live.ForgejoApi, project: str = PROJECT) -> list[dict[str, Any]]:
    """The people in the member list with the roles they have, as the Team form shows them.

    A service account has a ``name`` and no address; a person is an entry with an ``email``.
    """
    return [
        {"email": str(member["email"]).lower(), "roles": list(member.get("roles") or [])}
        for member in _members(forgejo, project)
        if member.get("email")
    ]


def _component(data: dict[str, Any], name: str) -> dict[str, Any] | None:
    for entry in data.get("components") or []:
        if isinstance(entry, dict) and entry.get("name") == name:
            return entry
    return None


def _deployment_index(data: dict[str, Any], name: str) -> int:
    """Where this deployment stands in the list. The edit modal of a deployment is indexed."""
    for index, entry in enumerate(data.get("deployments") or []):
        if isinstance(entry, dict) and entry.get("name") == name:
            return index
    raise AssertionError(f"deployment '{name}' is not in the project file")


def _deployment_fields(data: dict[str, Any], index: int) -> dict[str, Any]:
    """The fields of a deployment the edit modal carries, as they stand in the file.

    The modal posts a whole section, which is how the browser does it: the form renders the
    stored components and sends them back along with the field that changed.
    """
    entry = (data.get("deployments") or [])[index]
    return {"components": copy.deepcopy(entry.get("components") or [])}


def _service_config(
    data: dict[str, Any], service: str, *, component: str | None = None
) -> Any:  # a stored config block
    """The config block of one service, at the project layer or on a component.

    Whatever shape the entry carries: a project-level ``{name, config}`` entry, a component
    or deployment entry, which names its service in ``reference`` instead, or the old
    single-choice ``{service: {config: ...}}``. The block itself is a dict for most services
    and a list for the storage pair, so this hands it back as it stands.
    """
    entries = (_component(data, component) or {}).get("services") if component else data.get("services")
    for entry in entries or []:
        if not isinstance(entry, dict):
            continue
        if service in (entry.get("name"), entry.get("reference")):
            return entry.get("config")
        if len(entry) == 1 and service in entry:
            return (entry[service] or {}).get("config")
    return None


def _mounts(data: dict[str, Any], component: str) -> list[dict[str, Any]]:
    """The storage mounts of a component: its config IS the list of mount specs."""
    config = _service_config(data, "persistent-storage", component=component)
    return list(config) if isinstance(config, list) else []


def _ceiling(data: dict[str, Any]) -> dict[str, Any]:
    """The size-ceiling approval of persistent-storage at the project layer."""
    config = _service_config(data, "persistent-storage")
    approval = config.get("size-approval") if isinstance(config, dict) else None
    return approval if isinstance(approval, dict) else {}


# ==================== The chain: a project with real members ====================


async def test_create_project_opens_the_chain(world: World, forgejo: forgejo_live.ForgejoApi) -> None:
    """The project this chain runs on, over the route that asks for an SSO token.

    The opening of the chain and not a second measurement of the creation: what the create
    task does in all seven dependencies is measured by the neighbouring file. What has to
    hold here is that the project exists with its creator as a member and that its key opens
    the API, because every scenario after this one depends on both.
    """
    token = await asyncio.to_thread(tasks_live.bearer_token)
    async with httpx.AsyncClient(base_url=world.base_url, timeout=120.0) as client:
        answer = await client.post(
            "/api/v2/projects",
            json={"display_name": DISPLAY_NAME, "description": "Project van de groep tasks_live, ingangen"},
            headers={"Authorization": f"Bearer {token}"},
        )
    assert answer.status_code == 202, f"creating gave {answer.status_code}: {answer.text[:800]}"
    accepted = answer.json()
    assert accepted["project_name"] == PROJECT, (
        f"the derived name is '{accepted['project_name']}' and not '{PROJECT}'; is FIXED_PROJECT_POSTFIX right?"
    )
    world.api_key = accepted["api_key"]
    await tasks_live.await_task_in_queue(accepted["task_id"], timeout=TASK_TIMEOUT)

    data = _file(forgejo)
    assert data["name"] == PROJECT
    assert [person["email"] for person in _people(forgejo)] == [tasks_live.ADMIN_EMAIL], (
        f"the creator is not the only person in the project: {data.get('users')}"
    )
    # Creating over the API hands back the first credential of the project, and that value IS
    # a token of the ``project-api`` service account: the account belongs to the creation.
    assert sorted(_token_hashes(_member(forgejo, PROJECT_API_ACCOUNT))) == ["eerste"], (
        f"the project key is not a token of '{PROJECT_API_ACCOUNT}': {data.get('users')}"
    )

    listing = await _api(world, "GET", f"/api/v2/projects/{PROJECT}/deployments")
    assert listing.status_code == 200, f"the project key does not open the API: {listing.status_code}"


async def test_the_team_modal_adds_a_second_person(world: World, forgejo: forgejo_live.ForgejoApi) -> None:
    """The team modal of the portal puts a second person in the project, as a developer.

    Adding a PERSON goes along this entrance and not along the API: the API adds service
    accounts.
    """
    before = {person["email"]: person["roles"] for person in _people(forgejo)}
    await _save_the_team(world, [*_people(forgejo), {"email": DEVELOPER_EMAIL, "roles": ["developer"]}])

    members = {str(member.get("email", "")).lower(): member for member in _members(forgejo)}
    assert DEVELOPER_EMAIL in members, f"the second person is not in the member list: {sorted(members)}"
    assert members[DEVELOPER_EMAIL].get("roles") == ["developer"], (
        f"the second person did not get the developer role: {members[DEVELOPER_EMAIL]}"
    )
    # The creator holds admin, developer and ops; a save that leaves one of those behind
    # would take rights away from the session every portal scenario after this one uses.
    assert members[tasks_live.ADMIN_EMAIL].get("roles") == before[tasks_live.ADMIN_EMAIL], (
        f"the creator's roles changed: {members[tasks_live.ADMIN_EMAIL]}"
    )


async def _save_the_team(world: World, users: list[dict[str, Any]]) -> httpx.Response:
    """Save a member list through the team modal of the portal.

    The whole list travels, with the roles every person already has: the form shows those
    and sends them back, and one role for somebody who has three would take the other two
    away. The creator of a project has three.
    """
    return await _save_modal_step(world, "modal-edit-team", "team", {"users": users})


async def _save_modal_step(world: World, flow_id: str, section_id: str, body: dict[str, Any]) -> httpx.Response:
    """Save one step of an edit modal of the portal, with the token the dialog minted."""
    routes = await _portal(world)
    token = await _modal_token(routes, f"/projects/{PROJECT}/modal-wizard/{flow_id}")
    answer = await asyncio.to_thread(
        routes.post_json,
        f"/projects/{PROJECT}/modal-wizard/{flow_id}/step/{section_id}?_wizard_token={token}",
        body,
    )
    assert answer.status_code == 200, f"{flow_id} refused the save: {answer.status_code} {answer.text[:800]}"
    assert "data-step-up" not in answer.text, "the portal asked for a step-up instead of saving"
    # One section without a review saves on the step itself. When the answer offers a
    # confirm, this flow does show a review and the save is one press further.
    if f"{flow_id}/confirm" in answer.text:
        answer = await asyncio.to_thread(
            routes.post_json, f"/projects/{PROJECT}/modal-wizard/{flow_id}/confirm", {"_wizard_token": token}
        )
        assert answer.status_code == 200, f"the confirm gave {answer.status_code}: {answer.text[:800]}"
    return answer


async def _modal_token(routes: tasks_live.WebRoutes, path: str) -> str:
    """Open a modal wizard and extract its _wizard_token from the rendered buttons.

    Via asyncio.to_thread: OPI serves on this test's event loop, so a sync request from a
    coroutine must not block it.
    """
    opened = await asyncio.to_thread(routes.get, path)
    assert opened.status_code == 200, f"GET {path} gave {opened.status_code}: {opened.text[:500]}"
    found = re.search(r"_wizard_token=([A-Za-z0-9_.\-]+)", opened.text)
    assert found is not None, f"no wizard token in the opened dialog: {opened.text[:1200]}"
    return found.group(1)


# ==================== Members and tokens over the API ====================


async def test_the_api_adds_a_service_account_with_a_token(world: World, forgejo: forgejo_live.ForgejoApi) -> None:
    """Adding a service account and issuing it a token: both land in the project file.

    The issued value stands once, in the answer, and only its hash lands in the file. That
    hash is what makes the token work, so the measurement is the call it legitimates.
    """
    added = await _bearer_call(
        world, "POST", f"/api/v2/projects/{PROJECT}/leden", {"naam": API_ACCOUNT, "roles": ["developer"]}
    )
    assert added.status_code == 201, f"adding gave {added.status_code}: {added.text[:600]}"

    issued = await _bearer_call(
        world,
        "POST",
        f"/api/v2/projects/{PROJECT}/leden/{API_ACCOUNT}/tokens",
        {"naam": TOKEN_NAME, "dagen": TOKEN_DAYS},
    )
    assert issued.status_code == 201, f"issuing gave {issued.status_code}: {issued.text[:600]}"
    value = issued.json()["token"]
    assert value.startswith("zad_"), f"the issued value does not have the token shape: {value[:12]}"
    world.api_token = value

    member = _member(forgejo, API_ACCOUNT)
    assert member is not None, f"the service account is not in the member list: {_members(forgejo)}"
    assert member.get("roles") == ["developer"]
    hashes = _token_hashes(member)
    assert hashes.get(TOKEN_NAME), f"the token has no hash in the file: {member}"
    assert value not in str(_file(forgejo)), "the issued value itself is in the project file"

    listing = await _api(world, "GET", f"/api/v2/projects/{PROJECT}/deployments", key=value)
    assert listing.status_code == 200, f"the issued token does not open the API: {listing.status_code}"


async def test_the_api_rotates_and_revokes_that_token(world: World, forgejo: forgejo_live.ForgejoApi) -> None:
    """The rotation replaces the hash and the revocation takes it out, both as a commit."""
    before = _token_hashes(_member(forgejo, API_ACCOUNT))[TOKEN_NAME]

    rotated = await _bearer_call(
        world,
        "POST",
        f"/api/v2/projects/{PROJECT}/leden/{API_ACCOUNT}/tokens/{TOKEN_NAME}/:roteer",
        {"naam": TOKEN_NAME, "dagen": TOKEN_DAYS},
    )
    assert rotated.status_code == 200, f"rotating gave {rotated.status_code}: {rotated.text[:600]}"
    fresh = rotated.json()["token"]
    assert fresh != world.api_token, "the rotation handed back the same value"
    assert _token_hashes(_member(forgejo, API_ACCOUNT))[TOKEN_NAME] != before, (
        "the hash in the project file is the one from before the rotation"
    )

    old = await _api(world, "GET", f"/api/v2/projects/{PROJECT}/deployments", key=world.api_token)
    assert old.status_code == 401, f"the rotated-away token still opens the API: {old.status_code}"
    new = await _api(world, "GET", f"/api/v2/projects/{PROJECT}/deployments", key=fresh)
    assert new.status_code == 200, f"the fresh token does not open the API: {new.status_code}"

    revoked = await _bearer_call(world, "DELETE", f"/api/v2/projects/{PROJECT}/leden/{API_ACCOUNT}/tokens/{TOKEN_NAME}")
    assert revoked.status_code == 200, f"revoking gave {revoked.status_code}: {revoked.text[:600]}"
    assert TOKEN_NAME not in _token_hashes(_member(forgejo, API_ACCOUNT)), "the revoked token is still in the file"
    after = await _api(world, "GET", f"/api/v2/projects/{PROJECT}/deployments", key=fresh)
    assert after.status_code == 401, f"the revoked token still opens the API: {after.status_code}"


async def test_the_api_changes_the_roles_of_a_member(world: World, forgejo: forgejo_live.ForgejoApi) -> None:
    """Changing the roles of a member: the complete new list, and nothing else in the file."""
    before = _file(forgejo)
    answer = await _bearer_call(
        world, "PUT", f"/api/v2/projects/{PROJECT}/leden/{API_ACCOUNT}/rol", {"roles": ["developer-ci"]}
    )
    assert answer.status_code == 200, f"the role change gave {answer.status_code}: {answer.text[:600]}"

    after = _file(forgejo)
    assert (_member(forgejo, API_ACCOUNT) or {}).get("roles") == ["developer-ci"]
    assert {key: value for key, value in after.items() if key != "users"} == {
        key: value for key, value in before.items() if key != "users"
    }, "a role change wrote something outside the member list"


async def test_the_api_removes_the_service_account(world: World, forgejo: forgejo_live.ForgejoApi) -> None:
    """Removing a service account: it is gone and the other members stay."""
    answer = await _bearer_call(world, "DELETE", f"/api/v2/projects/{PROJECT}/leden/{API_ACCOUNT}")
    assert answer.status_code == 200, f"removing gave {answer.status_code}: {answer.text[:600]}"

    assert _member(forgejo, API_ACCOUNT) is None, "the service account is still in the member list"
    remaining = {person["email"] for person in _people(forgejo)}
    assert {tasks_live.ADMIN_EMAIL, DEVELOPER_EMAIL} <= remaining, f"a person went with it: {remaining}"
    assert _member(forgejo, PROJECT_API_ACCOUNT) is not None, "the project-api account went with it"


async def test_the_api_refuses_a_member_change_without_a_fresh_step_up(
    world: World, forgejo: forgejo_live.ForgejoApi
) -> None:
    """Every writing member route asks for a second factor of the caller themselves.

    The window is ended through its own route, so what is measured is the real refusal and
    not a mocked one.
    """
    headers = await _admin_bearer(world)
    before = _members(forgejo)
    async with httpx.AsyncClient(base_url=world.base_url, timeout=120.0) as client:
        ended = await client.delete("/api/v2/step-up", headers=headers)
        assert ended.status_code == 204, f"ending the step-up gave {ended.status_code}: {ended.text[:400]}"
        answer = await client.post(
            f"/api/v2/projects/{PROJECT}/leden", json={"naam": "mag-niet", "roles": ["developer"]}, headers=headers
        )
    world.stepped_up_at = 0.0
    assert answer.status_code == 403, f"a member change without a step-up gave {answer.status_code}"
    assert answer.json().get("cause"), f"the refusal is not a step-up problem: {answer.text[:600]}"
    assert _members(forgejo) == before, "the refused change still reached the member list"


async def test_the_api_refuses_a_member_change_from_the_project_key(
    world: World, forgejo: forgejo_live.ForgejoApi
) -> None:
    """The project key belongs to nobody, so it can never hand out a credential."""
    before = _members(forgejo)
    answer = await _api(
        world, "POST", f"/api/v2/projects/{PROJECT}/leden", {"naam": "mag-niet", "roles": ["developer"]}
    )
    assert answer.status_code in (401, 403), f"the project key added a member: {answer.status_code}"
    assert _members(forgejo) == before, "the refused change still reached the member list"


# ==================== Members and tokens over the portal ====================


async def test_the_portal_adds_a_service_account_and_issues_a_token(
    world: World, forgejo: forgejo_live.ForgejoApi
) -> None:
    """The Team tab is a form: a session, the CSRF token, and the step-up stamp.

    The issued value never reaches the project file and never the session either; the form
    shows it once. What is measurable here is what landed in the file: the account, its role
    and the hash.
    """
    routes = await _portal(world)
    added = await asyncio.to_thread(
        routes.post, f"/projects/{PROJECT}/leden/toevoegen", {"naam": PORTAL_ACCOUNT, "roles": "developer"}
    )
    assert added.status_code == 303, f"adding gave {added.status_code}: {added.text[:600]}"
    member = _member(forgejo, PORTAL_ACCOUNT)
    assert member is not None, f"the service account is not in the member list: {_members(forgejo)}"
    assert member.get("roles") == ["developer"]

    issued = await asyncio.to_thread(
        routes.post, f"/projects/{PROJECT}/leden/{PORTAL_ACCOUNT}/tokens", {"tokennaam": TOKEN_NAME, "dagen": "1"}
    )
    assert issued.status_code == 303, f"issuing gave {issued.status_code}: {issued.text[:600]}"
    assert _token_hashes(_member(forgejo, PORTAL_ACCOUNT)).get(TOKEN_NAME), (
        f"the token has no hash in the file: {_member(forgejo, PORTAL_ACCOUNT)}"
    )


async def test_the_portal_rotates_and_revokes_a_token(world: World, forgejo: forgejo_live.ForgejoApi) -> None:
    """The rotation replaces the hash in the file, the revocation takes it out."""
    before = _token_hashes(_member(forgejo, PORTAL_ACCOUNT))[TOKEN_NAME]
    routes = await _portal(world)

    rotated = await asyncio.to_thread(
        routes.post, f"/projects/{PROJECT}/leden/{PORTAL_ACCOUNT}/tokens/{TOKEN_NAME}/roteren", {"dagen": "1"}
    )
    assert rotated.status_code == 303, f"rotating gave {rotated.status_code}: {rotated.text[:600]}"
    assert _token_hashes(_member(forgejo, PORTAL_ACCOUNT))[TOKEN_NAME] != before, (
        "the hash in the project file is the one from before the rotation"
    )

    revoked = await asyncio.to_thread(
        routes.post, f"/projects/{PROJECT}/leden/{PORTAL_ACCOUNT}/tokens/{TOKEN_NAME}/intrekken"
    )
    assert revoked.status_code == 303, f"revoking gave {revoked.status_code}: {revoked.text[:600]}"
    assert TOKEN_NAME not in _token_hashes(_member(forgejo, PORTAL_ACCOUNT)), "the revoked token is still in the file"


async def test_the_team_modal_keeps_the_service_accounts_it_does_not_carry(
    world: World, forgejo: forgejo_live.ForgejoApi
) -> None:
    """A form that does not carry the service accounts does not remove them either.

    The team form shows people and no service accounts, and it never shows a token hash, so a
    save off that form submits a member list that is missing both. Writing it as it stands
    would revoke every token in the project; the guard puts back what the form cannot carry.
    This is the case the unit fixtures of RC-530 could not see, because they had no members.
    """
    routes = await _portal(world)
    issued = await asyncio.to_thread(
        routes.post, f"/projects/{PROJECT}/leden/{PORTAL_ACCOUNT}/tokens", {"tokennaam": TOKEN_NAME, "dagen": "1"}
    )
    assert issued.status_code == 303, f"issuing gave {issued.status_code}: {issued.text[:600]}"
    hashes = _token_hashes(_member(forgejo, PORTAL_ACCOUNT))
    assert hashes.get(TOKEN_NAME), "there is no token to protect"

    await _save_the_team(world, _people(forgejo))

    assert _member(forgejo, PORTAL_ACCOUNT) is not None, "the save removed the service account the form never showed"
    assert _token_hashes(_member(forgejo, PORTAL_ACCOUNT)) == hashes, "the save changed the token hashes"


async def test_the_portal_changes_a_role_and_removes_the_account(
    world: World, forgejo: forgejo_live.ForgejoApi
) -> None:
    """The role change and the removal of a service account, both as a commit."""
    routes = await _portal(world)
    changed = await asyncio.to_thread(
        routes.post, f"/projects/{PROJECT}/leden/{PORTAL_ACCOUNT}/rol", {"roles": "developer-ci"}
    )
    assert changed.status_code == 303, f"the role change gave {changed.status_code}: {changed.text[:600]}"
    assert (_member(forgejo, PORTAL_ACCOUNT) or {}).get("roles") == ["developer-ci"]

    removed = await asyncio.to_thread(routes.post, f"/projects/{PROJECT}/leden/{PORTAL_ACCOUNT}/verwijderen")
    assert removed.status_code == 303, f"removing gave {removed.status_code}: {removed.text[:600]}"
    assert _member(forgejo, PORTAL_ACCOUNT) is None, "the service account is still in the member list"


async def test_the_portal_refuses_a_role_change_by_a_member_without_member_manage(
    world: World, forgejo: forgejo_live.ForgejoApi
) -> None:
    """``member.manage`` is granted to an admin only, so the developer of this project may not.

    The second person of the project does the asking, with their own session: the right is
    weighed on the role in the project file and not on who signed the cookie.
    """
    before = _members(forgejo)
    routes = await _portal(world, email=DEVELOPER_EMAIL)
    answer = await asyncio.to_thread(
        routes.post, f"/projects/{PROJECT}/leden/{tasks_live.ADMIN_EMAIL}/rol", {"roles": "developer"}
    )
    assert answer.status_code == 403, f"a developer changed a role: {answer.status_code} {answer.text[:600]}"
    assert _members(forgejo) == before, "the refused change still reached the member list"


async def test_the_portal_refuses_a_member_change_without_a_fresh_step_up(
    world: World, forgejo: forgejo_live.ForgejoApi
) -> None:
    """Without the stamp the portal answers with the dialog instead of the change."""
    before = _members(forgejo)
    routes = await _portal(world, step_up=False)
    answer = await asyncio.to_thread(
        routes.post, f"/projects/{PROJECT}/leden/toevoegen", {"naam": "mag-niet", "roles": "developer"}, htmx=True
    )
    assert "data-step-up" in answer.text, (
        f"the portal did not ask for a step-up: {answer.status_code} {answer.text[:600]}"
    )
    assert _members(forgejo) == before, "the refused change still reached the member list"


# ==================== A component and a deployment, so there is a cluster ====================


async def test_a_component_and_a_deployment_give_the_chain_a_cluster(
    world: World, forgejo: forgejo_live.ForgejoApi, kubectl: kubernetes_live.Kubectl
) -> None:
    """The ground the entrances after this one stand on: two components, the services, one deployment.

    Over the routes the neighbouring file already measures, so this is setup and not a second
    measurement of them. What has to hold is the namespace and the Application, because the
    portal removals and the config writes measure their effect there.
    """
    before = _members(forgejo)
    for name in (COMPONENT, SECOND_COMPONENT):
        await _api_task(
            world,
            "POST",
            f"/api/v2/projects/{PROJECT}/components?rollout=false",
            {
                "name": name,
                "image": tasks_live.WORKLOAD_IMAGE,
                "port": tasks_live.WORKLOAD_PORT,
                "deployment_names": [],
            },
        )

    for service in SERVICES:
        await _api_task(
            world,
            "POST",
            f"/api/v2/projects/{PROJECT}/services?rollout=false",
            {"service": service, "components": [COMPONENT]},
        )

    await _api_task(
        world,
        "POST",
        f"/api/v2/projects/{PROJECT}/:upsert-deployment",
        {
            "deploymentName": DEPLOYMENT,
            "components": [
                {"reference": COMPONENT, "image": tasks_live.WORKLOAD_IMAGE},
                {"reference": SECOND_COMPONENT, "image": tasks_live.WORKLOAD_IMAGE},
            ],
        },
    )

    namespaces = tasks_live.project_namespaces(kubectl, PROJECT)
    assert namespaces, "OPI made no namespace for this project"
    assert tasks_live.argo_names(kubectl, "application", PROJECT), "OPI made no ArgoCD Application"
    assert _members(forgejo) == before, "the setup of the cluster changed the member list"


# ==================== The service config: PATCH and DELETE ====================


async def test_the_config_patch_adds_and_removes_one_storage_entry(
    world: World, forgejo: forgejo_live.ForgejoApi
) -> None:
    """PATCH on a config list: one entry at a time, the rest of the config untouched.

    ``rollout=false``: what a mount does in the cluster is measured by the add-service
    scenario of the neighbouring file, and what has to hold here is that this entrance writes
    exactly the one entry it was given.
    """
    members = _members(forgejo)
    path = f"/api/v2/projects/{PROJECT}/services/persistent-storage/config/component/{COMPONENT}?rollout=false"

    await _api_task(world, "PATCH", path, {"add": [MOUNT, SECOND_MOUNT]})
    names = {mount["name"] for mount in _mounts(_file(forgejo), COMPONENT)}
    assert {MOUNT["name"], SECOND_MOUNT["name"]} <= names, f"the mounts did not land: {names}"

    await _api_task(world, "PATCH", path, {"remove": [SECOND_MOUNT["name"]]})
    names = {mount["name"] for mount in _mounts(_file(forgejo), COMPONENT)}
    assert MOUNT["name"] in names, f"the removal took the other mount with it: {names}"
    assert SECOND_MOUNT["name"] not in names, f"the mount is still there: {names}"

    empty = await _api(world, "PATCH", path, {})
    assert empty.status_code == 422, f"a patch without an operation gave {empty.status_code}"
    assert _members(forgejo) == members, "a config write changed the member list"


async def test_a_storage_size_above_the_free_size_asks_an_approval(
    world: World, forgejo: forgejo_live.ForgejoApi
) -> None:
    """A write that asks for more than the project may have, records the request itself.

    Setting the value IS the request: the same entry the portal's checkbox creates, in the
    same block, in the same approver interface.
    """
    path = f"/api/v2/projects/{PROJECT}/services/persistent-storage/config/component/{COMPONENT}?rollout=false"
    await _api_task(world, "PATCH", path, {"add": [BIG_MOUNT]})

    ceiling = _ceiling(_file(forgejo))
    assert ceiling.get("status") == "requested", f"no request for the size ceiling: {ceiling}"
    assert ceiling.get("value") == BIG_MOUNT["size"], f"the request is not about the asked size: {ceiling}"


async def test_the_approval_route_refuses_someone_who_is_not_a_platform_admin(
    world: World, forgejo: forgejo_live.ForgejoApi
) -> None:
    """The decision is a platform administration, so an admin of the project may not take it."""
    before = _file(forgejo)
    routes = await _portal(world, email=DEVELOPER_EMAIL)
    opened = await asyncio.to_thread(routes.get, f"/admin/approvals/{PROJECT}/modal-wizard/admin-approval")
    assert opened.status_code == 403, f"a project member opened the approval dialog: {opened.status_code}"

    answer = await asyncio.to_thread(
        routes.post_json,
        f"/admin/approvals/{PROJECT}/modal-wizard/admin-approval/step/domain-approval",
        {"_approval_items": []},
    )
    assert answer.status_code == 403, f"a project member reached the decision: {answer.status_code}"
    assert _file(forgejo) == before, "the refused decision still reached the project file"


async def test_a_platform_admin_decides_the_approval_through_the_portal(
    world: World, forgejo: forgejo_live.ForgejoApi, kubectl: kubernetes_live.Kubectl
) -> None:
    """The decision through the portal route, and the verdict with its history in the file.

    The one write that may set an approval status, so this is the only entrance where that
    value can appear at all.
    """
    members = _members(forgejo)
    items = collect_approval_items(_file(forgejo))
    assert items, "there is no approval request to decide on"
    decided = [{**item, "status": "approved", "message": ""} for item in items]

    routes = await _portal(world)
    token = await _modal_token(routes, f"/admin/approvals/{PROJECT}/modal-wizard/admin-approval")
    answer = await asyncio.to_thread(
        routes.post_json,
        f"/admin/approvals/{PROJECT}/modal-wizard/admin-approval/step/domain-approval?_wizard_token={token}",
        {"_approval_items": decided},
    )
    assert answer.status_code == 200, f"the decision gave {answer.status_code}: {answer.text[:800]}"

    ceiling = _ceiling(_file(forgejo))
    assert ceiling.get("status") == "approved", f"the verdict is not in the project file: {ceiling}"
    assert ceiling.get("approved-value") == BIG_MOUNT["size"], f"the approved value is not the asked one: {ceiling}"
    assert any(entry.get("by") == tasks_live.ADMIN_EMAIL for entry in ceiling.get("history") or []), (
        f"the history does not name who decided: {ceiling.get('history')}"
    )
    assert _members(forgejo) == members, "the decision changed the member list"

    # A decision that grants something starts a round, so the Applications have to be synced
    # again afterwards: the ceiling is what the manifests resolve the volume size against.
    task_id = _modal_progress_task(answer)
    if task_id:
        await tasks_live.await_task_in_queue(task_id, timeout=TASK_TIMEOUT)


async def test_an_ordinary_write_cannot_set_an_approval_status(world: World, forgejo: forgejo_live.ForgejoApi) -> None:
    """The verdict is a field OPI owns, so no ordinary entrance may carry it.

    The project layer of this service holds nothing but the verdict, so it gets no write
    route at all (``_accepts_config_at``): the refusal is the absence of the entrance, and
    the approval route measured above stays the only way in.
    """
    before = _file(forgejo)
    answer = await _api(
        world,
        "PUT",
        f"/api/v2/projects/{PROJECT}/services/persistent-storage/config/project",
        {"size-approval": {"status": "approved", "value": "50Gi"}},
    )
    assert answer.status_code == 404, f"there is an ordinary entrance to the verdict: {answer.status_code}"
    assert _file(forgejo) == before, "the refused write still reached the project file"


async def test_the_config_delete_clears_the_block_and_keeps_the_service(
    world: World, forgejo: forgejo_live.ForgejoApi
) -> None:
    """DELETE on a config: the block goes, the service stays selected on the component."""
    members = _members(forgejo)
    path = f"/api/v2/projects/{PROJECT}/services/persistent-storage/config/component/{COMPONENT}?rollout=false"
    await _api_task(world, "DELETE", path)

    data = _file(forgejo)
    assert not _mounts(data, COMPONENT), f"the mounts are still in the file: {_mounts(data, COMPONENT)}"
    component_services = {
        entry if isinstance(entry, str) else entry.get("name") or next(iter(entry), None)
        for entry in (_component(data, COMPONENT) or {}).get("services") or []
    }
    assert "persistent-storage" in component_services, (
        f"clearing the config deselected the service: {component_services}"
    )
    assert _members(forgejo) == members, "clearing a config changed the member list"


# ==================== Releasing a resource wish ====================


async def test_the_portal_releases_a_pinned_resource(world: World, forgejo: forgejo_live.ForgejoApi) -> None:
    """A pinned field goes back to the tuner, and the value itself stays as it is.

    Only who may change it from now on changes, so there is no rollout: the commit is the
    record, as it is for every other change to a project file.
    """
    members = _members(forgejo)
    await _api_task(
        world,
        "PATCH",
        f"/api/v2/projects/{PROJECT}/components/{SECOND_COMPONENT}?rollout=false",
        {"memory_limit": PINNED_LIMIT},
    )
    pinned = _component(_file(forgejo), SECOND_COMPONENT) or {}
    assert ((pinned.get("resources") or {}).get("limits") or {}).get("memory") == PINNED_LIMIT, (
        f"the limit was not pinned: {pinned.get('resources')}"
    )

    routes = await _portal(world)
    answer = await asyncio.to_thread(
        routes.post, f"/projects/{PROJECT}/componenten/{SECOND_COMPONENT}/resources/{PINNED_FIELD}/loslaten"
    )
    assert answer.status_code == 303, f"releasing gave {answer.status_code}: {answer.text[:600]}"

    released = _component(_file(forgejo), SECOND_COMPONENT) or {}
    assert ((released.get("resources") or {}).get("limits") or {}).get("memory") == PINNED_LIMIT, (
        "releasing changed the value itself, and it may only change who manages it"
    )
    # History is newest-first, and an entry naming a deployment is about that one
    # deployment; the standing wish is the first component-wide ``manual`` entry.
    standing = next(
        (
            entry
            for entry in (released.get("resources") or {}).get("history") or []
            if isinstance(entry, dict) and entry.get("source") == "manual" and entry.get("deployment") is None
        ),
        None,
    )
    assert standing is not None, f"releasing wrote no manual entry: {released.get('resources')}"
    assert "memory" not in ((standing.get("limits")) or {}), (
        f"the standing wish still pins the released field: {standing}"
    )
    assert _members(forgejo) == members, "releasing a resource wish changed the member list"


async def test_the_portal_refuses_an_unknown_resource_field(world: World, forgejo: forgejo_live.ForgejoApi) -> None:
    """A field the portal does not show is a 404 and not a write."""
    before = _file(forgejo)
    routes = await _portal(world)
    answer = await asyncio.to_thread(
        routes.post, f"/projects/{PROJECT}/componenten/{SECOND_COMPONENT}/resources/bestaat-niet/loslaten"
    )
    assert answer.status_code == 404, f"an unknown resource field gave {answer.status_code}"
    assert _file(forgejo) == before, "the refused release still reached the project file"


# ==================== Removing an attachment from the portal ====================


async def test_the_portal_removes_an_attachment(
    world: World, forgejo: forgejo_live.ForgejoApi, kubectl: kubernetes_live.Kubectl
) -> None:
    """The removal happens in the request, the round that takes it out of the cluster is the task.

    The attachment is put there over the API route the neighbouring file measures, so what is
    measured here is the removal: gone from the file, and gone from the Secret in the namespace.
    """
    members = _members(forgejo)
    async with httpx.AsyncClient(base_url=world.base_url, timeout=180.0) as client:
        uploaded = await client.post(
            f"/api/v2/projects/{PROJECT}/services/attachments/component/{COMPONENT}/attachment",
            headers={"X-API-Key": world.api_key},
            data={"attachment_id": ATTACHMENT_ID, "provide-as": "file", "path": ATTACHMENT_PATH},
            files={"file": ("meting.txt", ATTACHMENT_CONTENT, "text/plain")},
        )
    assert uploaded.status_code == 202, f"the attachment was not accepted: {uploaded.status_code}"
    task_id = uploaded.headers.get("Location", "").rsplit("/", 1)[-1] or uploaded.json().get("task_id")
    await tasks_live.await_task_in_queue(task_id, timeout=TASK_TIMEOUT)

    namespace = next(iter(tasks_live.project_namespaces(kubectl, PROJECT)))
    assert await tasks_live.wait_until(
        lambda: tasks_live.secret_holds(kubectl, namespace, None, ATTACHMENT_CONTENT.decode()),
        timeout=CLUSTER_TIMEOUT,
    ), f"no Secret in {namespace} carries the attachment"

    # An attachment a component still uses cannot be removed: the portal route carries no
    # confirmation (``confirm_in_use=False``), so the coupling goes first and the catalog
    # entry after it. Without a rollout, so the round that empties the Secret is the removal.
    routes = await _portal(world)
    refused = await asyncio.to_thread(routes.post, f"/projects/{PROJECT}/attachments/{ATTACHMENT_ID}/delete")
    assert refused.status_code == 409, f"a coupled attachment was removed: {refused.status_code}"
    assert ATTACHMENT_ID in str(_file(forgejo)), "the refused removal still reached the project file"

    await _api_task(
        world,
        "PATCH",
        f"/api/v2/projects/{PROJECT}/services/attachments/config/component/{COMPONENT}?rollout=false",
        {"remove": [ATTACHMENT_ID]},
    )

    answer = await asyncio.to_thread(routes.post, f"/projects/{PROJECT}/attachments/{ATTACHMENT_ID}/delete")
    await tasks_live.await_task_in_queue(_task_id_from_fragment(answer), timeout=TASK_TIMEOUT)

    assert ATTACHMENT_ID not in str(_file(forgejo)), "the attachment is still in the project file"
    assert await tasks_live.wait_until(
        lambda: not tasks_live.secret_holds(kubectl, namespace, None, ATTACHMENT_CONTENT.decode()),
        timeout=CLUSTER_TIMEOUT,
    ), f"a Secret in {namespace} still carries the attachment"
    assert _members(forgejo) == members, "removing an attachment changed the member list"


async def test_the_portal_refuses_an_unknown_attachment(world: World, forgejo: forgejo_live.ForgejoApi) -> None:
    """An id that is not in the catalog is a 404 and not a write."""
    before = _file(forgejo)
    routes = await _portal(world)
    answer = await asyncio.to_thread(routes.post, f"/projects/{PROJECT}/attachments/bestaat-niet/delete")
    assert answer.status_code == 404, f"an unknown attachment gave {answer.status_code}"
    assert _file(forgejo) == before, "the refused removal still reached the project file"


# ==================== Removing a component and a deployment from the portal ====================


async def test_the_deployment_modal_marks_the_deployment_as_production(
    world: World, forgejo: forgejo_live.ForgejoApi
) -> None:
    """The marking of a deployment, set through the modal that owns it.

    The ground for the refusal after this one: a component only weighs as production when a
    deployment in production uses it (``component_in_production``). Setting the marking is a
    right of its own (``ENVIRONMENT_SET``, ops with a step-up), so the session carries the
    stamp. Over the portal and not over ``:upsert-deployment``, because the API asks for a
    step-up on the credential and a project key has none.
    """
    members = _members(forgejo)
    index = _deployment_index(_file(forgejo), DEPLOYMENT)
    answer = await _save_modal_step(
        world,
        f"modal-edit-deployment-{index}",
        f"deployment-edit-{index}",
        {"deployments": [{**_deployment_fields(_file(forgejo), index), "environment": PRODUCTION}]},
    )

    entry = tasks_live.deployment_entry(_file(forgejo), DEPLOYMENT) or {}
    assert entry.get("environment") == PRODUCTION, f"the marking is not in the project file: {entry}"
    assert sorted(tasks_live.component_images(_file(forgejo), DEPLOYMENT)) == sorted([COMPONENT, SECOND_COMPONENT]), (
        "setting the marking changed which components the deployment carries"
    )
    assert _members(forgejo) == members, "setting the marking changed the member list"

    task_id = _modal_progress_task(answer)
    if task_id:
        await tasks_live.await_task_in_queue(task_id, timeout=TASK_TIMEOUT)


async def test_the_portal_refuses_a_component_removal_without_a_step_up(
    world: World, forgejo: forgejo_live.ForgejoApi
) -> None:
    """Removing a component a PRODUCTION deployment uses asks for a second factor (B4, B6).

    The creator holds ops, so the role opens the removal; what is measured is that the grant
    which carries it (``ops@component-in-production``) demands a fresh step-up, and that the
    portal answers with the dialog instead of with the removal.
    """
    before = _file(forgejo)
    routes = await _portal(world, step_up=False)
    answer = await asyncio.to_thread(routes.post, f"/projects/{PROJECT}/delete-component/{SECOND_COMPONENT}", htmx=True)
    assert "data-step-up" in answer.text, (
        f"the portal did not ask for a step-up: {answer.status_code} {answer.text[:600]}"
    )
    assert _file(forgejo) == before, "the refused removal still reached the project file"


async def test_the_deployment_modal_puts_the_marking_back(world: World, forgejo: forgejo_live.ForgejoApi) -> None:
    """An empty choice is the default again, and then the key is GONE from the file.

    Leaving the marking standing with an empty value says nothing and breaks nothing
    visibly, which is why it is measured. The rest of the chain stands outside production
    from here on, as it did before the two scenarios above.
    """
    members = _members(forgejo)
    index = _deployment_index(_file(forgejo), DEPLOYMENT)
    answer = await _save_modal_step(
        world,
        f"modal-edit-deployment-{index}",
        f"deployment-edit-{index}",
        {"deployments": [{**_deployment_fields(_file(forgejo), index), "environment": ""}]},
    )

    entry = tasks_live.deployment_entry(_file(forgejo), DEPLOYMENT) or {}
    assert "environment" not in entry, f"the marking is still in the project file: {entry}"
    assert _members(forgejo) == members, "clearing the marking changed the member list"

    task_id = _modal_progress_task(answer)
    if task_id:
        await tasks_live.await_task_in_queue(task_id, timeout=TASK_TIMEOUT)


async def test_the_portal_removes_a_component(world: World, forgejo: forgejo_live.ForgejoApi) -> None:
    """The component is gone from the file and from the deployment, in this request.

    The dialog names every reference that goes with it, so the removal itself is not a task;
    what the dialog follows is the round that takes it out of the cluster.
    """
    members = _members(forgejo)
    routes = await _portal(world)
    answer = await asyncio.to_thread(routes.post, f"/projects/{PROJECT}/delete-component/{SECOND_COMPONENT}")
    await tasks_live.await_task_in_queue(_task_id_from_fragment(answer), timeout=TASK_TIMEOUT)

    data = _file(forgejo)
    assert _component(data, SECOND_COMPONENT) is None, "the component is still in the project file"
    assert SECOND_COMPONENT not in tasks_live.component_images(data, DEPLOYMENT), (
        "the component is still referenced by the deployment"
    )
    assert _component(data, COMPONENT) is not None, "the other component went with it"
    assert _members(forgejo) == members, "removing a component changed the member list"


async def test_the_portal_refuses_a_deployment_of_another_cluster(
    world: World, forgejo: forgejo_live.ForgejoApi
) -> None:
    """A name this instance does not manage is a 404, not a task that reports nothing."""
    before = _file(forgejo)
    routes = await _portal(world)
    answer = await asyncio.to_thread(routes.post, f"/projects/{PROJECT}/delete-deployment/bestaat-niet")
    assert answer.status_code == 404, f"an unknown deployment gave {answer.status_code}"
    assert _file(forgejo) == before, "the refused removal still reached the project file"


async def test_the_portal_removes_a_deployment(
    world: World, forgejo: forgejo_live.ForgejoApi, kubectl: kubernetes_live.Kubectl
) -> None:
    """A second deployment goes, and its ArgoCD Application goes with it.

    A second one, so the measurement can also show that the first stays: a removal that
    cleans up too widely takes the neighbour along.
    """
    members = _members(forgejo)
    await _api_task(
        world,
        "POST",
        f"/api/v2/projects/{PROJECT}/:upsert-deployment",
        {
            "deploymentName": SECOND_DEPLOYMENT,
            "components": [{"reference": COMPONENT, "image": tasks_live.WORKLOAD_IMAGE}],
        },
    )
    assert await tasks_live.wait_until(
        lambda: bool(tasks_live.argo_names_for(kubectl, "application", SECOND_DEPLOYMENT, PROJECT)),
        timeout=CLUSTER_TIMEOUT,
    ), "the second deployment has no ArgoCD Application to remove"

    routes = await _portal(world)
    answer = await asyncio.to_thread(routes.post, f"/projects/{PROJECT}/delete-deployment/{SECOND_DEPLOYMENT}")
    await tasks_live.await_task_in_queue(_task_id_from_fragment(answer), timeout=TASK_TIMEOUT)

    data = _file(forgejo)
    assert tasks_live.deployment_entry(data, SECOND_DEPLOYMENT) is None, "the deployment is still in the file"
    assert tasks_live.deployment_entry(data, DEPLOYMENT) is not None, "the other deployment went with it"
    assert await tasks_live.wait_until(
        lambda: not tasks_live.argo_names_for(kubectl, "application", SECOND_DEPLOYMENT, PROJECT),
        timeout=CLUSTER_TIMEOUT,
    ), "the ArgoCD Application of the removed deployment is still there"
    assert tasks_live.project_namespaces(kubectl, PROJECT), "the namespace of the project went with the deployment"
    assert _members(forgejo) == members, "removing a deployment changed the member list"


# ==================== Refreshing the project over the API ====================


async def test_the_api_refreshes_the_project(
    world: World, forgejo: forgejo_live.ForgejoApi, kubectl: kubernetes_live.Kubectl
) -> None:
    """POST /:refresh reconciles the whole project without changing the file."""
    before = _file(forgejo)
    await _api_task(world, "POST", f"/api/v2/projects/{PROJECT}/:refresh")

    assert _file(forgejo) == before, "reconciling changed the project file"
    applications = tasks_live.argo_names(kubectl, "application", PROJECT)
    assert applications, "there is no ArgoCD Application for this project"
    for application in applications:
        status = (kubectl.get("application", application, "rig-system") or {}).get("status") or {}
        assert (status.get("sync") or {}).get("status") == "Synced", f"{application} is not Synced: {status}"


async def test_the_api_refuses_a_deferred_refresh(world: World, forgejo: forgejo_live.ForgejoApi) -> None:
    """``rollout=false`` has no meaning here: the round IS what this entrance does.

    The refusal is a 422 in this request and not a task that reports nothing, and it writes
    nothing either (``_reject_deferred_rollout``).
    """
    before = _file(forgejo)
    answer = await _api(world, "POST", f"/api/v2/projects/{PROJECT}/:refresh?rollout=false")
    assert answer.status_code == 422, f"a deferred refresh gave {answer.status_code}: {answer.text[:600]}"
    assert _file(forgejo) == before, "the refused refresh still reached the project file"


# ==================== The edit modal: the sequence route and skipping ====================


async def test_the_sequence_route_renders_a_row_and_writes_nothing(
    world: World, forgejo: forgejo_live.ForgejoApi
) -> None:
    """Adding a row in a sequence is a render and not a save.

    The route exists so the form can grow a row while the user is typing; the project file
    only changes on the save at the end. That it writes nothing is the half that is worth a
    live measurement, because this route holds the whole submitted section in its hands.
    """
    before = _file(forgejo)
    routes = await _portal(world)
    answer = await asyncio.to_thread(
        routes.post_json,
        f"/projects/{PROJECT}/edit/team-edit/sequence",
        {
            "_seq_action": "add",
            "_seq_path": "users",
            "users": [
                {"email": tasks_live.ADMIN_EMAIL, "roles": ["admin"]},
                {"email": DEVELOPER_EMAIL, "roles": ["developer"]},
            ],
        },
    )
    assert answer.status_code == 200, f"the sequence route gave {answer.status_code}: {answer.text[:600]}"
    assert DEVELOPER_EMAIL in answer.text, f"the answer does not carry the submitted rows: {answer.text[:800]}"
    assert _file(forgejo) == before, "the sequence route wrote to the project file"


async def test_the_modal_skip_saves_what_was_entered(world: World, forgejo: forgejo_live.ForgejoApi) -> None:
    """ "Later configureren" saves the steps that were filled in and skips the rest.

    Measured on the services flow, which has a config step per service: the first step
    selects a service and the skip saves that choice without configuring it. That is the
    path this route exists for.
    """
    members = _members(forgejo)
    wanted = [*SERVICES, "temp-storage"]
    routes = await _portal(world)
    token = await _modal_token(routes, f"/projects/{PROJECT}/modal-wizard/modal-edit-services")

    stepped = await asyncio.to_thread(
        routes.post_json,
        f"/projects/{PROJECT}/modal-wizard/modal-edit-services/step/services-edit?_wizard_token={token}",
        {"services": wanted},
    )
    assert stepped.status_code == 200, f"the services step gave {stepped.status_code}: {stepped.text[:800]}"

    skipped = await asyncio.to_thread(
        routes.post_json, f"/projects/{PROJECT}/modal-wizard/modal-edit-services/skip", {"_wizard_token": token}
    )
    assert skipped.status_code == 200, f"skipping gave {skipped.status_code}: {skipped.text[:800]}"

    selected = tasks_live.project_services(_file(forgejo))
    assert "temp-storage" in selected, f"the selected service did not land in the file: {sorted(selected)}"
    missing = sorted(set(SERVICES) - selected)
    assert not missing, f"skipping dropped services that were already there: {missing}"
    assert _members(forgejo) == members, "skipping changed the member list"

    task_id = _modal_progress_task(skipped)
    if task_id:
        await tasks_live.await_task_in_queue(task_id, timeout=TASK_TIMEOUT)


async def test_a_modal_save_writes_nothing_outside_its_own_write_set(
    world: World, forgejo: forgejo_live.ForgejoApi
) -> None:
    """A body that carries more than the flow declares, writes only what the flow declares.

    The modal steps take whole nested data, so a manipulated submission can carry any section
    of the project file. The member list is the one to measure it on: a forged admin in there
    would hand somebody every right this project has.
    """
    members = _members(forgejo)
    routes = await _portal(world)
    token = await _modal_token(routes, f"/projects/{PROJECT}/modal-wizard/modal-edit-identity")
    answer = await asyncio.to_thread(
        routes.post_json,
        f"/projects/{PROJECT}/modal-wizard/modal-edit-identity/step/identity-edit?_wizard_token={token}",
        {
            "display-name": DISPLAY_NAME,
            "description": "Beschrijving uit de bewerkmodal",
            "users": [{"email": "indringer@example.invalid", "roles": ["admin"]}],
        },
    )
    assert answer.status_code == 200, f"the identity modal refused the save: {answer.status_code} {answer.text[:800]}"
    assert _file(forgejo).get("description") == "Beschrijving uit de bewerkmodal", (
        "the save did not write what the flow does declare"
    )
    assert _members(forgejo) == members, "a submission outside the write set reached the member list"


# ==================== A task of an old type still in the queue ====================

#: The tasks that wrote the project file in the worker before RC-530, with the payload the
#: previous version wrote. They are still handled, because one can be in the queue when the
#: new version starts (RC-530, B7); no entrance queues them any more.
#:
#: ``manage_database_schemas`` is not here: it asks for the postgresql-database service, and
#: this project deliberately has none. The neighbouring file measures that task over its
#: route on a project that does.
OLD_TASKS: tuple[tuple[str, dict[str, Any], str], ...] = (
    (
        "add_component",
        {
            "name": "oud-component",
            "image": tasks_live.WORKLOAD_IMAGE,
            "port": tasks_live.WORKLOAD_PORT,
            "deployment_names": [],
            "rollout": False,
        },
        "components",
    ),
    (
        "update_component",
        {"name": "oud-component", "memory_limit": "128Mi", "rollout": False},
        "components",
    ),
    (
        "add_component_to_deployment",
        {"deployment_name": DEPLOYMENT, "component_name": "oud-component", "image": tasks_live.WORKLOAD_IMAGE},
        "deployments",
    ),
    (
        "configure_service",
        {
            "service": "persistent-storage",
            "target": "component",
            "operation": "upsert",
            "component": COMPONENT,
            "config": [MOUNT],
            "rollout": False,
        },
        "components",
    ),
    (
        "configure_service_values",
        {
            "service": "user-env-vars",
            "target": "component",
            "operation": "add",
            "component": COMPONENT,
            "values": {"OUDE_TAAK": "waarde"},
            "rollout": False,
        },
        "components",
    ),
    (
        "update_image",
        {
            "deployment_name": DEPLOYMENT,
            "component_name": COMPONENT,
            "image": tasks_live.UPDATED_IMAGE,
            "rollout": False,
        },
        "deployments",
    ),
)


@pytest.mark.parametrize(("task_type", "payload", "section"), OLD_TASKS, ids=[entry[0] for entry in OLD_TASKS])
async def test_an_old_task_in_the_queue_still_writes_the_file(
    world: World,
    forgejo: forgejo_live.ForgejoApi,
    task_type: str,
    payload: dict[str, Any],
    section: str,
) -> None:
    """A task of an old type is handled, writes its own section, and leaves the members alone.

    These handlers write the file themselves, outside the engine: that is what the allowlist
    of the write gate records them for. So what has to hold is that the task still completes,
    that the section it is about changed, and that nothing else did. The member list is the
    sharpest of those: it is the one the engine protects with a guard this path does not run.
    """
    members = _members(forgejo)
    before = _file(forgejo)
    actor = f"oude-taak-{task_type}@sandbox.rijksapp.dev"
    task_id = await tasks_live.create_task_directly(
        TaskType(task_type),
        deployment=payload.get("deployment_name"),
        payload={"project_name": PROJECT, "actor": actor, **payload},
        project=PROJECT,
    )
    await tasks_live.await_task_in_queue(task_id, timeout=TASK_TIMEOUT)

    after = _file(forgejo)
    assert after.get(section) != before.get(section), f"the {task_type} task changed nothing in '{section}'"
    assert after.get("users") == members, f"the {task_type} task changed the member list"
    untouched = {"name", "display-name", "clusters", "config", "schema-version"}
    assert {key: after.get(key) for key in untouched} == {key: before.get(key) for key in untouched}, (
        f"the {task_type} task wrote outside its own section"
    )


async def test_an_old_task_names_its_actor_in_the_commit(world: World, forgejo: forgejo_live.ForgejoApi) -> None:
    """The actor of the queued task stands in the commit of the write the task did.

    The trailer is how the history says who asked for a change; a task that was queued by
    somebody carries that person along, and this is where that shows. It travels in
    ``created_by``, the column the worker reads, as the entrance fills it
    (``task_helpers.create_async_task``); the ``actor`` in the payload is what the old
    handlers read for their own log and never reaches the trailer.

    The image of the component is the one the old update_image task left behind, so this
    upsert really does change the file and really does commit.
    """
    actor = "oude-taak-actor@sandbox.rijksapp.dev"
    task_id = await tasks_live.create_task_directly(
        TaskType("upsert_deployment"),
        deployment=DEPLOYMENT,
        payload={
            "project_name": PROJECT,
            "deployment_name": DEPLOYMENT,
            "components": [{"reference": COMPONENT, "image": tasks_live.WORKLOAD_IMAGE}],
            "actor": actor,
            "rollout": False,
        },
        project=PROJECT,
        created_by=actor,
    )
    await tasks_live.await_task_in_queue(task_id, timeout=TASK_TIMEOUT)

    messages = await asyncio.to_thread(forgejo.commit_messages, "zad-projects")
    assert any(actor in message for message in messages[:5]), (
        f"no recent commit names the actor of the queued task: {messages[:5]}"
    )


# ==================== Creating a project through the portal wizard ====================

#: The steps of the create wizard, in the order the browser posts them, with the data of each
#: section. Copied from the shape ``tests/test_wizard_secret_encryption.py`` drives, so one
#: description says what the wizard is sent.
WIZARD_STEPS: tuple[tuple[str, dict[str, Any]], ...] = (
    (
        "identity",
        {
            "display-name": WIZARD_DISPLAY_NAME,
            "description": "Project uit de portaalwizard",
            "clusters": tasks_live.CLUSTER,
        },
    ),
    ("services", {"services": ["publish-on-web"]}),
    ("team", {"users": [{"email": tasks_live.ADMIN_EMAIL, "roles": ["admin"]}]}),
    (
        "components",
        {
            "components": [
                {
                    "name": COMPONENT,
                    "path": [{"match": "/"}],
                    "ports": {"inbound": [str(tasks_live.WORKLOAD_PORT)], "outbound": ["80", "443"]},
                    "services": ["publish-on-web"],
                }
            ]
        },
    ),
    ("deployment", {"deployments": [{"name": DEPLOYMENT}]}),
    (
        "domains",
        {
            "deployments": [
                {
                    "services": {
                        "publish-on-web": {
                            "config": {
                                # The domain of the cluster itself, so this creation asks for
                                # no approval: another base domain would.
                                "base-domain": get_ingress_postfix(tasks_live.CLUSTER).lstrip("."),
                                "domain-format": "component-deployment-project",
                            }
                        }
                    }
                }
            ]
        },
    ),
)


async def test_the_portal_wizard_refuses_an_unfinished_submit(world: World, forgejo: forgejo_live.ForgejoApi) -> None:
    """A submit before the steps are filled in re-renders the wizard and creates nothing.

    The whole flow is validated at the submit, so this is the refusal of this entrance: the
    answer carries no handover to a creation, and the projects repo gets no commit.
    """
    tip = await asyncio.to_thread(forgejo.tip, "zad-projects")
    routes = await _portal(world)
    restarted = await asyncio.to_thread(routes.get, "/forms/wizard/restart")
    assert restarted.status_code == 302, f"the restart gave {restarted.status_code}"
    assert restarted.headers.get("Location") == "/forms/wizard/start"
    started = await asyncio.to_thread(routes.post, "/forms/wizard/create-project/new")
    assert started.status_code == 303, f"the start gave {started.status_code}"
    assert (await asyncio.to_thread(routes.get, "/forms/wizard/create-project")).status_code == 200

    submitted = await asyncio.to_thread(routes.post_json, "/forms/wizard/create-project/submit", {})
    assert submitted.status_code == 200, f"the submit gave {submitted.status_code}: {submitted.text[:800]}"
    assert "HX-Redirect" not in submitted.headers, (
        f"the empty submit still handed over a creation: {dict(submitted.headers)}"
    )
    assert await asyncio.to_thread(forgejo.tip, "zad-projects") == tip, "the refused submit still wrote a commit"


async def test_the_portal_wizard_creates_a_project(
    world: World, forgejo: forgejo_live.ForgejoApi, kubectl: kubernetes_live.Kubectl
) -> None:
    """The create wizard of the portal, step by step, with the project it leaves behind.

    Without a browser: the wizard is a session, a CSRF token and a POST per section, and the
    submit hands the creation to the task worker. The browser round itself is measured by the
    e2e suite; what is measured here is what the entrance writes.
    """
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(settings, "FIXED_PROJECT_POSTFIX", WIZARD_POSTFIX)
        routes = await _portal(world)
        restarted = await asyncio.to_thread(routes.get, "/forms/wizard/restart")
        assert restarted.status_code == 302, f"the restart gave {restarted.status_code}"
        assert restarted.headers.get("Location") == "/forms/wizard/start"
        started = await asyncio.to_thread(routes.post, "/forms/wizard/create-project/new")
        assert started.status_code == 303, f"the start gave {started.status_code}"
        assert (await asyncio.to_thread(routes.get, "/forms/wizard/create-project")).status_code == 200

        for section_id, data in WIZARD_STEPS:
            answer = await asyncio.to_thread(
                routes.post_json, f"/forms/wizard/create-project/step/{section_id}", {**data, "_goto": "next"}
            )
            assert answer.status_code == 200, f"step {section_id} gave {answer.status_code}: {answer.text[:800]}"

        submitted = await asyncio.to_thread(routes.post_json, "/forms/wizard/create-project/submit", {})
        assert submitted.status_code == 200, f"the submit gave {submitted.status_code}: {submitted.text[:800]}"
        target = submitted.headers.get("HX-Redirect", "")
        assert "/projects/progress/" in target, f"the submit did not hand over a creation: {dict(submitted.headers)}"
        await tasks_live.await_task_in_queue(target.rsplit("/", 1)[-1], timeout=TASK_TIMEOUT)

    data = _file(forgejo, WIZARD_PROJECT)
    assert data["name"] == WIZARD_PROJECT
    assert [person["email"] for person in _people(forgejo, WIZARD_PROJECT)] == [tasks_live.ADMIN_EMAIL]
    # The wizard receives no credential, so the account is there without a token.
    account = _member(forgejo, PROJECT_API_ACCOUNT, WIZARD_PROJECT)
    assert account is not None, f"the creation made no '{PROJECT_API_ACCOUNT}' account"
    assert _token_hashes(account) == {}
    assert tasks_live.project_namespaces(kubectl, WIZARD_PROJECT), "the creation made no namespace"
    assert tasks_live.argo_names(kubectl, "application", WIZARD_PROJECT), "the creation made no ArgoCD Application"

    routes = await _portal(world)
    removed = await asyncio.to_thread(routes.post, f"/projects/delete/{WIZARD_PROJECT}")
    await tasks_live.await_task_in_queue(_task_id_from_fragment(removed), timeout=TASK_TIMEOUT)
    assert await tasks_live.wait_until(
        lambda: not tasks_live.project_namespaces(kubectl, WIZARD_PROJECT), timeout=CLUSTER_TIMEOUT
    ), "the namespace of the wizard project is still there"
