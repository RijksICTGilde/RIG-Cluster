"""An upsert sets the env vars of a deployment component in the same call (RC-624).

A pipeline that rolls out a new image with the configuration it needs used to make two
calls: two commits in ``zad-projects``, two rollouts, and in between a pod running the new
image on the old configuration. ``env_vars`` on a component of
``POST /api/v2/projects/{project}/:upsert-deployment`` does both in one.

Measured through the real route against a real AGE keypair: the storage is the point here,
so a mocked cipher would prove nothing. What the named values do to the set is in
``tests/test_component_values.py``, and who may send them in
``tests/test_upsert_body_doelwitten.py``.
"""

from __future__ import annotations

import json
import logging
import shutil
import subprocess
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from fastapi import HTTPException
from opi.api.router import UpsertDeploymentRequest
from opi.api.v2.router import upsert_deployment_v2
from opi.http.auth.otp_step_up import StepUpRequired
from opi.services.component_values import decode
from opi.services.members import MemberKind
from opi.services.project_members import hash_of
from opi.services.project_service import ProjectSummary, ProjectToken, ProjectUser
from opi.services.user_service import get_user_service
from opi.utils.age import encrypt_age_content_sync, is_age_encrypted
from starlette.requests import Request

pytestmark = pytest.mark.skipif(
    shutil.which("age") is None or shutil.which("age-keygen") is None,
    reason="age/age-keygen binary not available",
)

TOKEN = "zad_beheer"
SECRET = "rc624-only-in-the-block"


def _keypair() -> tuple[str, str]:
    result = subprocess.run(["age-keygen"], capture_output=True, text=True, check=True)
    lines = result.stdout.splitlines() + result.stderr.splitlines()
    private_key = next(line for line in lines if line.startswith("AGE-SECRET-KEY"))
    public_key = next(line.split(": ", 1)[1].strip() for line in lines if "public key:" in line.lower())
    return public_key, private_key


@pytest.fixture(autouse=True)
def _everyone_may_enter(monkeypatch: pytest.MonkeyPatch) -> None:
    """Platform access is a check of its own; these tests are about the values."""
    monkeypatch.setattr(get_user_service(), "is_email_allowed", lambda email: True)


@pytest.fixture
def keyed_project(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Project data whose config carries a real AGE keypair, wired like a real file."""
    system_public, system_private = _keypair()
    project_public, project_private = _keypair()
    monkeypatch.setattr("opi.core.config.settings.SOPS_AGE_PRIVATE_KEY", system_private)
    return {
        "name": "bouwput",
        "clusters": ["local"],
        "repositories": [{"name": "main-repo"}],
        "components": [{"name": "web"}],
        "deployments": [
            {"name": "dev1", "environment": "ontwikkel", "components": [{"reference": "web"}]},
        ],
        "config": {
            "age-public-key": project_public,
            "age-private-key": encrypt_age_content_sync(project_private, system_public),
        },
    }


def _summary(data: dict[str, Any]) -> ProjectSummary:
    """The project as the gate reads it: one ops member holding the API token."""
    return ProjectSummary(
        name="bouwput",
        filename="projects/bouwput.yaml",
        users=[
            ProjectUser(
                email="beheer@rijksoverheid.nl",
                roles=["ops"],
                tokens=[ProjectToken(name="cli", expires=datetime.now(UTC) + timedelta(days=30), hash=hash_of(TOKEN))],
            ),
            ProjectUser(
                type=MemberKind.SERVICE_ACCOUNT,
                name="pijplijn",
                roles=["developer-ci"],
                tokens=[ProjectToken(name="ci", expires=datetime.now(UTC) + timedelta(days=30), hash=hash_of("ci"))],
            ),
        ],
        data=data,
    )


def _request(token: str = TOKEN) -> Request:
    return Request(
        {
            "type": "http",
            "method": "POST",
            "scheme": "http",
            "server": ("test", 80),
            "root_path": "",
            "path": "/api/v2/projects/bouwput/:upsert-deployment",
            "query_string": b"",
            "headers": [(b"x-api-key", token.encode())],
            "path_params": {},
            "state": {},
        }
    )


class _Upsert:
    """The route with its boundaries mocked: the store, the save and the rollout."""

    def __init__(self, data: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
        self.data = data
        self.commits: list[tuple[dict[str, Any], str]] = []
        self._monkeypatch = monkeypatch

    async def __call__(self, body: dict[str, Any], *, token: str = TOKEN) -> tuple[int, Any]:
        """Run one upsert; returns the status and the body or the refusal detail."""
        summary = _summary(self.data)
        store = MagicMock()
        store.get.return_value = summary

        async def _task(**_: Any) -> dict[str, Any]:
            return {"task_id": "t-1", "status": "pending", "task_type": "rollout_project"}

        self._monkeypatch.setattr("opi.http.task_helpers.create_async_task", _task)

        async def _contents(**_: Any) -> dict[str, Any]:
            return self.data

        async def _save(data: dict[str, Any], message: str = "", *_args: Any, **_kwargs: Any) -> None:
            # The store commits only what differs from what is on disk, and the project file
            # is what a later call in this test reads, which is how a second upsert meets the
            # values of the first.
            if json.dumps(data, sort_keys=True) != json.dumps(self.data, sort_keys=True):
                self.commits.append((data, message))
            self.data = data

        manager = MagicMock()
        manager.get_contents = _contents
        manager.save_and_commit_project = _save
        manager.close = AsyncNone()
        with (
            patch("opi.http.auth.endpoint_util.get_project_store", return_value=store),
            patch("opi.api.v2.router.get_project_store", return_value=store),
            patch("opi.http.auth.step_up_conditions.get_project_store", return_value=store),
            patch("opi.http.project_edit.ProjectManager", return_value=manager),
        ):
            try:
                answer = await upsert_deployment_v2(
                    request=_request(token),
                    project_name="bouwput",
                    deployment_data=UpsertDeploymentRequest(**{"components": [], **body}),
                    rollout=True,
                )
            except HTTPException as refusal:
                return refusal.status_code, refusal.detail
            return answer.status_code, json.loads(answer.body)

    def stored_env_vars(self, deployment: str = "dev1", reference: str = "web") -> dict[str, str]:
        """The decrypted values of one component inside one deployment."""
        entry = self.component(deployment, reference)
        stored = entry.get("user-env-vars")
        assert stored is None or is_age_encrypted(str(stored)), "values are stored as one AGE block"
        return decode(stored, self.data)

    def component(self, deployment: str, reference: str) -> dict[str, Any]:
        block = next(d for d in self.data["deployments"] if d["name"] == deployment)
        return next(c for c in block["components"] if c["reference"] == reference)


class AsyncNone:
    """An awaitable no-op, for the boundaries that only get closed."""

    async def __call__(self, *_args: Any, **_kwargs: Any) -> None:
        return None


def _body(env_vars: dict[str, str] | None, *, deployment: str = "dev1", image: str = "ghcr.io/org/web:1") -> dict:
    component: dict[str, Any] = {"reference": "web", "image": image}
    if env_vars is not None:
        component["env_vars"] = env_vars
    return {"deploymentName": deployment, "components": [component]}


@pytest.mark.asyncio
class TestOneCallOneCommit:
    async def test_an_image_with_env_vars_is_one_commit(
        self, keyed_project: dict[str, Any], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        upsert = _Upsert(keyed_project, monkeypatch)

        status, answer = await upsert(_body({"A_ONE": "1", "A_TWO": "twee"}))

        assert status == 202, answer
        assert len(upsert.commits) == 1, "one image plus its configuration is one commit"
        assert upsert.stored_env_vars() == {"A_ONE": "1", "A_TWO": "twee"}
        assert upsert.component("dev1", "web")["image"] == "ghcr.io/org/web:1"

    async def test_a_second_upsert_sets_one_name_and_leaves_the_others(
        self, keyed_project: dict[str, Any], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        upsert = _Upsert(keyed_project, monkeypatch)
        await upsert(_body({"A_ONE": "1", "A_TWO": "twee"}))

        status, answer = await upsert(_body({"A_TWO": "2"}, image="ghcr.io/org/web:2"))

        assert status == 202, answer
        assert upsert.stored_env_vars() == {"A_ONE": "1", "A_TWO": "2"}

    async def test_the_same_upsert_again_changes_nothing_and_commits_nothing(
        self, keyed_project: dict[str, Any], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """AGE encrypts differently every time, so only a decrypted comparison sees this."""
        upsert = _Upsert(keyed_project, monkeypatch)
        await upsert(_body({"A_ONE": "1"}))

        status, answer = await upsert(_body({"A_ONE": "1"}))

        assert answer["changed"] is False, answer
        assert len(upsert.commits) == 1, "nothing moved, so nothing was committed"

    async def test_a_new_deployment_gets_its_env_vars_at_creation(
        self, keyed_project: dict[str, Any], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        upsert = _Upsert(keyed_project, monkeypatch)

        status, answer = await upsert(_body({"A_ONE": "1"}, deployment="pr-624"))

        assert status == 202, answer
        assert answer["created"] is True
        assert upsert.stored_env_vars("pr-624") == {"A_ONE": "1"}

    async def test_the_component_layer_stays_untouched(
        self, keyed_project: dict[str, Any], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The upsert writes the deployment layer; the catalogue is the values endpoints'."""
        upsert = _Upsert(keyed_project, monkeypatch)

        await upsert(_body({"A_ONE": "1"}))

        assert "user-env-vars" not in upsert.data["components"][0]


@pytest.mark.asyncio
class TestRefusals:
    @pytest.mark.parametrize(
        "env_vars",
        [
            {"1_NOPE": "1"},
            {"WITH-DASH": "1"},
            {"A_ONE": f"two\nlines {SECRET}"},
        ],
    )
    async def test_a_name_or_a_value_that_cannot_travel_is_refused(
        self, env_vars: dict[str, str], keyed_project: dict[str, Any], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Refused by the model, so nothing reaches the project file."""
        upsert = _Upsert(keyed_project, monkeypatch)

        with pytest.raises(ValueError, match=r"naam|waarde"):
            await upsert(_body(env_vars))

        assert upsert.commits == []

    @pytest.mark.parametrize("value", [f" {SECRET} ", f'"{SECRET}"'])
    async def test_a_value_that_would_not_read_back_is_refused(
        self, value: str, keyed_project: dict[str, Any], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Edge whitespace and surrounding quotes do not survive the storage form."""
        upsert = _Upsert(keyed_project, monkeypatch)

        status, detail = await upsert(_body({"A_ONE": value}))

        assert status == 422, detail
        assert "A_ONE" in str(detail)
        assert upsert.commits == []

    async def test_a_project_without_a_public_key_writes_nothing(
        self, keyed_project: dict[str, Any], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Fail-closed: no key means no write, never a plaintext value in the file."""
        keyed_project["config"].pop("age-public-key")
        upsert = _Upsert(keyed_project, monkeypatch)

        status, detail = await upsert(_body({"A_ONE": SECRET}))

        assert status == 422, detail
        assert upsert.commits == []
        assert SECRET not in json.dumps(upsert.data)

    async def test_no_answer_and_no_log_line_carries_the_value(
        self,
        keyed_project: dict[str, Any],
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """A value may be a secret, so a refusal names the key and nothing else."""
        upsert = _Upsert(keyed_project, monkeypatch)

        with caplog.at_level(logging.DEBUG):
            status, detail = await upsert(_body({"A_ONE": f" {SECRET} "}))

        assert status == 422
        assert SECRET not in str(detail)
        assert SECRET not in caplog.text


@pytest.mark.asyncio
async def test_env_vars_on_production_ask_for_a_fresh_second_factor(
    keyed_project: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The same demand every entrance makes on production values, now on the upsert too."""
    keyed_project["deployments"][0]["environment"] = "productie"
    upsert = _Upsert(keyed_project, monkeypatch)

    with pytest.raises(StepUpRequired, match="step-up") as refusal:
        await upsert(_body({"A_ONE": SECRET}))

    assert upsert.commits == [], "nothing was written without the second factor"
    assert SECRET not in str(refusal.value)


@pytest.mark.asyncio
async def test_an_image_without_env_vars_on_production_needs_no_second_factor(
    keyed_project: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The control: replacing an image on production is what it was before this change."""
    keyed_project["deployments"][0]["environment"] = "productie"
    upsert = _Upsert(keyed_project, monkeypatch)

    status, answer = await upsert(_body(None))

    assert status == 202, answer
