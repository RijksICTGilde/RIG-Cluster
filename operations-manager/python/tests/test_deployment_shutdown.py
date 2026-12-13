"""Switching a deployment off on purpose, and the guards that keep it off (RC-524).

``deployments[].shutdown`` is the one field that means "this deployment is off and stays
off". The point of the feature is everything that must NOT lift it: a rollout, an image
update, the sleep-mode sweeper, a wake token, a job. Those are the tests that matter here;
the render itself is pinned by the golden scenario ``tests/golden/pipeline/uitgezet``.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from opi.api.v2.router import v2_router
from opi.core.authz.actions import Action, action_of
from opi.core.authz.engine import Principal, PrincipalKind, Resource, Role, decide
from opi.manager.project.manifests.application import ApplicationManifests
from opi.manager.project_manager import ProjectManager
from opi.services.catalog.deployment_shutdown import state as shutdown_state
from opi.services.catalog.deployment_shutdown.actions import shutdown_actions
from opi.services.catalog.deployment_shutdown.state import (
    MAX_REASON_LENGTH,
    ShutdownReasonError,
    is_shut_down,
    read,
    shut_down,
    start,
    validate_reason,
)
from opi.services.catalog.deployment_shutdown.web import (
    shutdown_deployment_web,
    shutdown_modal,
    start_deployment_web,
)
from opi.services.catalog.sleep_mode import flow as sleep_flow
from opi.services.catalog.sleep_mode import scheduler as sleep_scheduler
from opi.services.catalog.sleep_mode.state import STATE_SLEEPING, SleepState, write
from opi.services.deployment_state import collect_deployment_state, stays_switched_off
from opi.services.project_file_handler import ProjectFileHandler
from opi.services.project_schema import ProjectSchemaError, validate_project_schema
from opi.services.schema_migration import migrate_to_latest
from opi.web.router import _dashboard_health_banner, _deployment_inactivity

PROJECT = "demo"
DEPLOYMENT = "pr-1"
REASON = "Kwetsbaarheid in de huidige image"


def _project(*, sleeping: bool = False, shut: bool = False, web: bool = True) -> dict:
    components = [{"name": "frontend", "services": ["publish-on-web"] if web else []}]
    deployment: dict = {
        "name": DEPLOYMENT,
        "cluster": "local",
        "namespace": "demo",
        "components": [{"reference": "frontend", "image": "nginx:1.27"}],
    }
    project_data: dict = {
        "name": PROJECT,
        "services": [{"name": "sleep-mode", "config": {"enabled": True, "waker": True, "match": ["pr-*"]}}],
        "components": components,
        "deployments": [deployment],
    }
    if sleeping:
        write(project_data, DEPLOYMENT, SleepState(state=STATE_SLEEPING, wake_token="enc"))
    if shut:
        shut_down(project_data, DEPLOYMENT, REASON, "boss@example.com")
    return project_data


# --- Step 1: the field itself ---------------------------------------------------------


class TestReadingAndWriting:
    def test_a_fresh_deployment_is_on(self) -> None:
        assert is_shut_down(_project(), DEPLOYMENT) is False
        assert read(_project(), DEPLOYMENT) is None

    def test_switching_off_records_reason_actor_and_time(self) -> None:
        project_data = _project()
        assert shut_down(project_data, DEPLOYMENT, REASON, "boss@example.com") is True

        state = read(project_data, DEPLOYMENT)
        assert state is not None
        assert state.reason == REASON
        assert state.by == "boss@example.com"
        assert datetime.fromisoformat(state.at or "").tzinfo is not None

    def test_switching_off_twice_keeps_the_first_record(self) -> None:
        """Idempotent, so a second click does not overwrite who switched it off and why."""
        project_data = _project(shut=True)
        assert shut_down(project_data, DEPLOYMENT, "een andere reden", "someone@example.com") is False
        state = read(project_data, DEPLOYMENT)
        assert state is not None
        assert state.reason == REASON

    def test_starting_removes_the_whole_block(self) -> None:
        project_data = _project(shut=True)
        assert start(project_data, DEPLOYMENT) is True
        assert "shutdown" not in project_data["deployments"][0]
        assert start(project_data, DEPLOYMENT) is False

    def test_an_unknown_deployment_changes_nothing(self) -> None:
        project_data = _project()
        assert shut_down(project_data, "bestaat-niet", REASON, "boss@example.com") is False
        assert start(project_data, "bestaat-niet") is False


class TestTheReasonRule:
    @pytest.mark.parametrize("value", [None, "", "   ", "\n"])
    def test_an_empty_reason_is_refused(self, value: str | None) -> None:
        with pytest.raises(ShutdownReasonError):
            validate_reason(value)

    def test_a_reason_over_the_bound_is_refused(self) -> None:
        with pytest.raises(ShutdownReasonError):
            validate_reason("x" * (MAX_REASON_LENGTH + 1))

    def test_the_reason_is_stripped(self) -> None:
        assert validate_reason("  security  ") == "security"


class TestTheSchema:
    """The field may be written by hand or by the YAML editor, so the schema has to hold it."""

    def _file(self, shutdown: dict | None) -> dict:
        project_data = _project()
        project_data["schema-version"] = "2.19"
        project_data["clusters"] = ["local"]
        project_data["users"] = [{"email": "boss@example.com", "roles": ["admin"]}]
        if shutdown is not None:
            project_data["deployments"][0]["shutdown"] = shutdown
        return project_data

    def _validate(self, shutdown: dict | None) -> None:
        """Validated AFTER the migration, which is where every write path validates."""
        migrated, _ = migrate_to_latest(self._file(shutdown))
        validate_project_schema(migrated)

    def test_a_full_block_validates(self) -> None:
        self._validate({"reason": REASON, "by": "boss@example.com", "at": "2026-01-02T03:04:05+00:00"})

    def test_the_reason_alone_validates(self) -> None:
        self._validate({"reason": REASON})

    @pytest.mark.parametrize(
        "block",
        [
            pytest.param({"by": "boss@example.com"}, id="geen-reden"),
            pytest.param({"reason": "x" * (MAX_REASON_LENGTH + 1)}, id="reden-te-lang"),
            pytest.param({"reason": REASON, "forever": True}, id="onbekend-veld"),
        ],
    )
    def test_a_malformed_block_is_refused(self, block: dict) -> None:
        with pytest.raises(ProjectSchemaError):
            self._validate(block)


def test_a_clone_inherits_the_switch() -> None:
    """Deliberately NOT a runtime key: a PR preview of a deployment that is off for a
    security reason must not put that code back online."""
    from opi.services.registry import deployment_runtime_keys

    assert shutdown_state.DEPLOYMENT_KEY not in deployment_runtime_keys()


# --- Step 2: the render ---------------------------------------------------------------


async def _emit(project_data: dict, *, web: bool = True) -> tuple[list[str], list[str]]:
    """Both emitters over one component, as the component loop runs them.

    Returns (waker files, switched-off files) so a test can see which pod was generated.
    """
    from opi.services.catalog.sleep_mode import token as sleep_token

    async def fake_decrypt(encrypted: str, data: dict) -> str:
        return "plaintoken"

    manager = ProjectManager.__new__(ProjectManager)
    manager._manifest_generator = MagicMock()
    manager._manifest_generator.create_manifest_file.return_value = "/tmp/x.yaml"
    manager._project_file_handler = ProjectFileHandler()
    manifests = ApplicationManifests(manager)

    common = {
        "project_data": project_data,
        "deployment": project_data["deployments"][0],
        "component_name": "frontend",
        "component_reference": "frontend",
        "unique_name": f"{DEPLOYMENT}-frontend",
        "namespace": "rig-demo",
        "cluster": "local",
        "project_name": PROJECT,
        "service_port": 8080 if web else None,
        "output_dir": "/tmp/out",
    }
    waker: list[str] = []
    switched_off: list[str] = []
    with patch.object(sleep_token, "decrypt", fake_decrypt):
        await manifests.emit_waker_manifests(created_files=waker, private_key=None, **common)
        await manifests.emit_shutdown_manifests(created_files=switched_off, **common)
    return waker, switched_off


def test_the_switched_off_pod_stays_in_the_applications_health() -> None:
    """The waker is kept out of it because it stands next to a running app; this pod is
    the only pod the deployment has while it is off, so a pod that cannot start has to
    show up on the Application."""
    from opi.services.catalog.deployment_shutdown.manifests import ShutdownPod, build_shutdown_deployment_values

    values = build_shutdown_deployment_values(
        ShutdownPod(
            app_name="productie-web",
            namespace="rig-demo",
            project_name=PROJECT,
            deployment_name=DEPLOYMENT,
            cluster="local",
            port=8080,
        )
    )

    assert values["object_annotations"] == {}


@pytest.mark.asyncio
async def test_switched_off_replaces_the_waker() -> None:
    """Sleeping AND switched off: no waker, because there is no wake to offer."""
    waker, switched_off = await _emit(_project(sleeping=True, shut=True))

    assert waker == []
    assert any("shutdown-deployment" in name for name in switched_off)
    assert any("shutdown-config" in name for name in switched_off)
    assert not any("secret" in name for name in switched_off), "the switched-off page needs no wake token"


@pytest.mark.asyncio
async def test_switched_off_without_sleep_mode_still_gets_the_page() -> None:
    project_data = _project(shut=True)
    del project_data["services"]
    _, switched_off = await _emit(project_data)

    assert len(switched_off) == 2


@pytest.mark.asyncio
async def test_a_deployment_without_a_web_component_gets_no_page() -> None:
    """Nothing to sit behind, so only the zero replicas the golden scenario pins."""
    _, switched_off = await _emit(_project(shut=True, web=False), web=False)

    assert switched_off == []


@pytest.mark.asyncio
async def test_a_running_deployment_gets_no_page() -> None:
    _, switched_off = await _emit(_project())

    assert switched_off == []


# --- The write path: flow.py commits via git, task.py drives it as a task -------------


def _wired_git(monkeypatch: pytest.MonkeyPatch, project_data: dict) -> tuple[AsyncMock, AsyncMock]:
    """Stub ProjectManager, the store and the reprocess call; return (manager, reprocess)."""
    manager = AsyncMock()
    manager.get_contents = AsyncMock(return_value=project_data)
    manager.save_and_commit_project = AsyncMock(return_value=None)
    manager.close = AsyncMock(return_value=None)
    monkeypatch.setattr("opi.manager.project_manager.ProjectManager", lambda **kwargs: manager)

    project = MagicMock()
    project.filename = "demo.yaml"
    store = MagicMock()
    store.get.return_value = project
    monkeypatch.setattr("opi.services.project_store.get_project_store", lambda: store)

    reprocess = AsyncMock(return_value=True)
    monkeypatch.setattr("opi.services.resource_tuning_service.trigger_reprocessing", reprocess)
    return manager, reprocess


class TestTheFlow:
    """``flow.py``: the one path that writes ``shutdown`` via git and reprocesses."""

    @pytest.mark.asyncio
    async def test_shutting_down_commits_and_reprocesses_only_this_deployment(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from opi.services.catalog.deployment_shutdown import flow as shutdown_flow

        project_data = _project()
        manager, reprocess = _wired_git(monkeypatch, project_data)

        result = await shutdown_flow.shut_down(
            PROJECT, DEPLOYMENT, shutdown_flow.Shutdown(reason=REASON, by="boss@example.com")
        )

        assert result == shutdown_flow.ShutdownResult(changed=True, is_shut_down=True)
        assert is_shut_down(project_data, DEPLOYMENT) is True
        manager.save_and_commit_project.assert_awaited_once()
        committed_data, message = manager.save_and_commit_project.await_args.args
        assert committed_data is project_data
        assert DEPLOYMENT in message
        reprocess.assert_awaited_once()
        assert reprocess.await_args.args == (PROJECT, "demo.yaml", DEPLOYMENT)
        assert reprocess.await_args.kwargs["argocd_resources_changed"] is False
        manager.close.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_switching_off_twice_is_a_noop_with_no_commit_or_reprocess(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from opi.services.catalog.deployment_shutdown import flow as shutdown_flow

        project_data = _project(shut=True)
        manager, reprocess = _wired_git(monkeypatch, project_data)

        result = await shutdown_flow.shut_down(
            PROJECT, DEPLOYMENT, shutdown_flow.Shutdown(reason="een andere reden", by="iemand-anders")
        )

        assert result == shutdown_flow.ShutdownResult(changed=False, is_shut_down=True)
        assert read(project_data, DEPLOYMENT).reason == REASON
        manager.save_and_commit_project.assert_not_awaited()
        reprocess.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_starting_commits_and_reprocesses(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from opi.services.catalog.deployment_shutdown import flow as shutdown_flow

        project_data = _project(shut=True)
        manager, reprocess = _wired_git(monkeypatch, project_data)

        result = await shutdown_flow.start(PROJECT, DEPLOYMENT)

        assert result == shutdown_flow.ShutdownResult(changed=True, is_shut_down=False)
        assert is_shut_down(project_data, DEPLOYMENT) is False
        manager.save_and_commit_project.assert_awaited_once()
        reprocess.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_starting_an_already_running_deployment_is_a_noop(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from opi.services.catalog.deployment_shutdown import flow as shutdown_flow

        project_data = _project()
        manager, reprocess = _wired_git(monkeypatch, project_data)

        result = await shutdown_flow.start(PROJECT, DEPLOYMENT)

        assert result == shutdown_flow.ShutdownResult(changed=False, is_shut_down=False)
        manager.save_and_commit_project.assert_not_awaited()
        reprocess.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_an_unknown_project_raises(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from opi.services.catalog.deployment_shutdown import flow as shutdown_flow

        store = MagicMock()
        store.get.return_value = None
        monkeypatch.setattr("opi.services.project_store.get_project_store", lambda: store)

        with pytest.raises(shutdown_flow.DeploymentNotFoundError):
            await shutdown_flow.start("bestaat-niet", DEPLOYMENT)

    @pytest.mark.asyncio
    async def test_an_unknown_deployment_raises_and_still_closes_the_manager(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from opi.services.catalog.deployment_shutdown import flow as shutdown_flow

        project_data = _project()
        manager, reprocess = _wired_git(monkeypatch, project_data)

        with pytest.raises(shutdown_flow.DeploymentNotFoundError):
            await shutdown_flow.start(PROJECT, "bestaat-niet")

        manager.close.assert_awaited_once()
        manager.save_and_commit_project.assert_not_awaited()
        reprocess.assert_not_awaited()


class TestTheTaskHandler:
    """``task.py``: the followable task both web and v2 routes hand off to."""

    @pytest.mark.asyncio
    async def test_a_shutdown_reports_progress_and_the_heading_for_shutdown(self) -> None:
        from opi.services.catalog.deployment_shutdown import flow as shutdown_flow
        from opi.services.catalog.deployment_shutdown.task import handle_shutdown_transition
        from opi.services.tasks import progress_steps as steps

        progress = MagicMock()
        progress.add_task.return_value = "heading-id"
        result_obj = shutdown_flow.ShutdownResult(changed=True, is_shut_down=True)

        with patch.object(shutdown_flow, "shut_down", AsyncMock(return_value=result_obj)) as shut_down_call:
            result = await handle_shutdown_transition(
                {
                    "project_name": PROJECT,
                    "deployment_name": DEPLOYMENT,
                    "direction": "shut-down",
                    "reason": REASON,
                    "by": "boss@example.com",
                },
                progress,
            )

        shut_down_call.assert_awaited_once()
        assert shut_down_call.await_args.args[2] == shutdown_flow.Shutdown(reason=REASON, by="boss@example.com")
        progress.add_task.assert_called_once_with(steps.SHUTDOWN_HEADING, subject=DEPLOYMENT)
        progress.complete_task.assert_called_once_with("heading-id")
        progress.update_current_step.assert_called_once_with(steps.SHUTDOWN_DONE)
        assert result == {"status": "success", "message": steps.SHUTDOWN_DONE, "changed": True, "shut_down": True}

    @pytest.mark.asyncio
    async def test_a_start_uses_the_start_heading_and_flow_start(self) -> None:
        from opi.services.catalog.deployment_shutdown import flow as shutdown_flow
        from opi.services.catalog.deployment_shutdown.task import handle_shutdown_transition
        from opi.services.tasks import progress_steps as steps

        progress = MagicMock()
        progress.add_task.return_value = "heading-id"
        result_obj = shutdown_flow.ShutdownResult(changed=True, is_shut_down=False)

        with patch.object(shutdown_flow, "start", AsyncMock(return_value=result_obj)) as start_call:
            result = await handle_shutdown_transition(
                {"project_name": PROJECT, "deployment_name": DEPLOYMENT, "direction": "start"}, progress
            )

        start_call.assert_awaited_once_with(PROJECT, DEPLOYMENT, progress)
        progress.add_task.assert_called_once_with(steps.START_HEADING, subject=DEPLOYMENT)
        progress.update_current_step.assert_called_once_with(steps.START_DONE)
        assert result["shut_down"] is False

    @pytest.mark.asyncio
    async def test_a_noop_reports_the_already_state_instead_of_the_done_message(self) -> None:
        from opi.services.catalog.deployment_shutdown import flow as shutdown_flow
        from opi.services.catalog.deployment_shutdown.task import handle_shutdown_transition

        progress = MagicMock()
        progress.add_task.return_value = "heading-id"
        result_obj = shutdown_flow.ShutdownResult(changed=False, is_shut_down=True)

        with patch.object(shutdown_flow, "shut_down", AsyncMock(return_value=result_obj)):
            result = await handle_shutdown_transition(
                {"project_name": PROJECT, "deployment_name": DEPLOYMENT, "direction": "shut-down", "reason": REASON},
                progress,
            )

        progress.update_current_step.assert_called_once_with("De deployment stond al uit")
        assert result["changed"] is False

    @pytest.mark.asyncio
    async def test_a_failure_marks_the_task_and_the_project_failed_and_reraises(self) -> None:
        from opi.services.catalog.deployment_shutdown import flow as shutdown_flow
        from opi.services.catalog.deployment_shutdown.task import handle_shutdown_transition

        progress = MagicMock()
        progress.add_task.return_value = "heading-id"

        with (
            patch.object(
                shutdown_flow, "shut_down", AsyncMock(side_effect=shutdown_flow.DeploymentNotFoundError("weg"))
            ),
            pytest.raises(shutdown_flow.DeploymentNotFoundError),
        ):
            await handle_shutdown_transition(
                {"project_name": PROJECT, "deployment_name": DEPLOYMENT, "direction": "shut-down", "reason": REASON},
                progress,
            )

        progress.fail_task.assert_called_once_with("heading-id", "weg")
        progress.fail_project.assert_called_once_with("weg")
        progress.complete_task.assert_not_called()


# --- Step 4: nothing switches it back on ----------------------------------------------


@pytest.mark.asyncio
async def test_waking_is_refused() -> None:
    """A leaked wake token, the waker page or the project key must not undo this."""
    project = MagicMock()
    project.filename = "demo.yaml"
    manager = MagicMock()
    manager.get_contents = AsyncMock(return_value=_project(sleeping=True, shut=True))
    manager.save_and_commit_project = AsyncMock()
    manager.close = AsyncMock()

    with (
        patch("opi.services.project_store.get_project_store", return_value=MagicMock(get=lambda _: project)),
        patch("opi.manager.project_manager.ProjectManager", return_value=manager),
        pytest.raises(sleep_flow.DeploymentShutDownError),
    ):
        await sleep_flow.wake(PROJECT, DEPLOYMENT)

    manager.save_and_commit_project.assert_not_awaited()


def test_the_wake_endpoint_answers_409() -> None:
    app = FastAPI()
    from opi.services.catalog.sleep_mode.router import sleep_mode_router

    app.include_router(sleep_mode_router)
    client = TestClient(app)

    with patch.object(sleep_flow, "wake", AsyncMock(side_effect=sleep_flow.DeploymentShutDownError("staat uit"))):
        response = client.post(f"/api/sleep-mode/{PROJECT}/{DEPLOYMENT}/wake", headers={"X-Wake-Token": "presented"})

    assert response.status_code == 409


def test_the_sweeper_leaves_it_alone() -> None:
    """No deadline stamped and no stuck wake reverted on a deployment nobody may wake."""
    now = datetime.now(UTC)
    assert sleep_scheduler.plan_sweep(_project(), "local", now) == [(DEPLOYMENT, sleep_scheduler.STAMP)]
    assert sleep_scheduler.plan_sweep(_project(shut=True), "local", now) == []

    waking = _project(shut=True)
    write(waking, DEPLOYMENT, SleepState(state="waking", expires_at=(now - timedelta(hours=1)).isoformat()))
    shut_down(waking, DEPLOYMENT, REASON, "boss@example.com")
    assert sleep_scheduler.plan_sweep(waking, "local", now) == []


@pytest.mark.asyncio
async def test_a_job_refuses_to_start() -> None:
    from opi.manager.job_manager import JobError, JobManager

    project = MagicMock()
    project.data = _project(shut=True)
    manager = JobManager.__new__(JobManager)

    with (
        patch("opi.manager.job_manager.get_project_store", return_value=MagicMock(get=lambda _: project)),
        pytest.raises(JobError, match="staat uit"),
    ):
        await manager.begin(PROJECT, DEPLOYMENT, "nginx:1.27", "echo hoi", "boss@example.com")


@pytest.mark.asyncio
async def test_a_rollout_leaves_the_switch_alone() -> None:
    """The three paths that clear ``disabled`` do not know this field, and must not."""
    from opi.services.catalog.base import RedeployContext
    from opi.services.registry import listeners
    from opi.services.services_enums import ActionEvent

    project_data = _project(sleeping=True, shut=True)
    ctx = RedeployContext(
        project_name=PROJECT,
        project_data=project_data,
        deployment=project_data["deployments"][0],
        component_names=["frontend"],
    )
    for service in listeners(ActionEvent.REDEPLOY):
        await service.handle_action(ActionEvent.REDEPLOY, ctx)

    assert is_shut_down(project_data, DEPLOYMENT) is True


@pytest.mark.asyncio
async def test_the_disable_sweep_finds_nothing_to_disable() -> None:
    """The sanitize sweep reads the cluster, where a switched-off deployment has no pods.

    It must not then disable every component on "0 pods ready": that would write a second
    reason over a decision somebody already made, and the next rollout would clear it.
    """
    import json

    from opi.api.resource_router import sanitize_deployment

    project_data = _project(shut=True)
    project = MagicMock()
    project.data = project_data
    project.filename = "demo.yaml"
    manager = MagicMock()
    manager.get_contents = AsyncMock(return_value=project_data)
    manager.save_and_commit_project = AsyncMock()
    manager.close = AsyncMock()
    kubectl = AsyncMock()
    kubectl.get_deployment_status.return_value = [{"ready": "0/0", "replicas": "0"}]

    with (
        patch("opi.api.resource_router.get_project_store", return_value=MagicMock(get=lambda _: project)),
        patch("opi.api.resource_router.ProjectManager", return_value=manager),
        patch("opi.api.resource_router.KubectlConnector", return_value=kubectl),
        patch(
            "opi.api.resource_router.get_metrics_connector",
            AsyncMock(return_value=MagicMock(is_connected=False)),
        ),
        patch("opi.api.resource_router.get_prefixed_namespace", return_value="rig-demo"),
    ):
        response = await sanitize_deployment.__wrapped__(MagicMock(), PROJECT, deployment=None)

    assert json.loads(response.body)["disabled"] == []
    manager.save_and_commit_project.assert_not_awaited()


# --- Step 5: the state, the displays and the routes -----------------------------------


class TestWhatTheDisplaysSay:
    def test_the_fact_carries_the_badge_and_the_reason(self) -> None:
        state = collect_deployment_state(_project(shut=True), DEPLOYMENT)

        assert state.expects_no_application_pods is True
        assert state.replacing_badges == ["Uitgezet"]
        assert REASON in state.summaries[0]

    def test_it_counts_as_switched_off_and_not_as_parked(self) -> None:
        assert stays_switched_off(_project(shut=True), DEPLOYMENT) is True
        assert stays_switched_off(_project(sleeping=True), DEPLOYMENT) is False
        assert _deployment_inactivity(_project(shut=True), DEPLOYMENT) == "Disabled"
        assert _deployment_inactivity(_project(sleeping=True), DEPLOYMENT) == "Inactive"

    def test_the_banner_names_it_as_switched_off(self) -> None:
        counts = {"Healthy": 2, "Progressing": 0, "Degraded": 0, "Disabled": 1, "Inactive": 0, "Unknown": 0}
        banner = _dashboard_health_banner(counts)

        assert banner is not None
        assert banner["lines"] == ["1 project heeft een uitgeschakelde deployment"]

    def test_the_v2_status_is_disabled_instead_of_healthy(self) -> None:
        from opi.api.v2.models import DeploymentStatus
        from opi.api.v2.router import _collapse_argo_status

        assert _collapse_argo_status("Synced", "Healthy", fully_disabled=True) is DeploymentStatus.Disabled
        assert _collapse_argo_status("Synced", "Degraded", fully_disabled=True) is DeploymentStatus.Degraded


class TestTheButtons:
    def test_a_running_deployment_offers_the_reason_dialog(self) -> None:
        actions = shutdown_actions(_project(), DEPLOYMENT)

        assert [action.label for action in actions] == ["Uitzetten"]
        assert actions[0].modal_endpoint == f"/projects/{PROJECT}/deployments/{DEPLOYMENT}/shutdown/modal"

    def test_a_switched_off_deployment_offers_only_the_way_back(self) -> None:
        actions = shutdown_actions(_project(shut=True), DEPLOYMENT)

        assert [action.label for action in actions] == ["Aanzetten"]
        assert actions[0].endpoint == f"/projects/{PROJECT}/deployments/{DEPLOYMENT}/start"

    def test_the_sleep_buttons_are_gone_while_it_is_switched_off(self) -> None:
        from opi.services.catalog.sleep_mode.actions import sleep_actions

        assert sleep_actions(_project(), DEPLOYMENT) != []
        assert sleep_actions(_project(shut=True), DEPLOYMENT) == []


class TestTheRights:
    """Both halves of the toggle ask the same right; there is no separate admin level."""

    @pytest.mark.parametrize("endpoint", [shutdown_modal, shutdown_deployment_web, start_deployment_web])
    def test_every_route_names_deployment_write(self, endpoint: object) -> None:
        assert action_of(endpoint) is Action.DEPLOYMENT_WRITE

    @pytest.mark.parametrize(
        ("roles", "allowed"),
        [([], False), (["viewer"], False), (["developer"], True), (["ops"], True)],
    )
    def test_reading_a_project_is_not_enough(self, roles: list[str], allowed: bool) -> None:
        principal = Principal(
            kind=PrincipalKind.HUMAN,
            name="user@example.com",
            project=PROJECT,
            roles=frozenset(Role(role) for role in roles),
        )
        resource = Resource(project=PROJECT, path=f"project/{PROJECT}/deployment/{DEPLOYMENT}", deployment=DEPLOYMENT)
        decision = decide(principal, Action.DEPLOYMENT_WRITE, resource, step_up_fresh=True)
        assert decision.allowed is allowed


def _store(project_data: dict) -> MagicMock:
    project = MagicMock()
    project.data = project_data
    project.filename = "demo.yaml"
    store = MagicMock()
    store.get.return_value = project
    return store


class TestTheWebRoutes:
    def _request(self, reason: str | None = None) -> MagicMock:
        request = MagicMock()
        request.form = AsyncMock(return_value={} if reason is None else {"reason": reason})
        return request

    @pytest.mark.asyncio
    async def test_a_missing_reason_does_not_start_a_task(self) -> None:
        with (
            patch("opi.services.catalog.deployment_shutdown.web.get_project_store", return_value=_store(_project())),
            patch("opi.services.catalog.deployment_shutdown.web.create_task_and_render_progress", AsyncMock()) as task,
            patch("opi.services.catalog.deployment_shutdown.web.render", MagicMock()) as render,
        ):
            await shutdown_deployment_web(self._request(""), PROJECT, DEPLOYMENT)

        task.assert_not_awaited()
        assert render.call_args.kwargs["context"]["error"]

    @pytest.mark.asyncio
    async def test_a_reason_starts_the_task_with_the_server_s_own_actor(self) -> None:
        with (
            patch("opi.services.catalog.deployment_shutdown.web.get_project_store", return_value=_store(_project())),
            patch("opi.services.catalog.deployment_shutdown.web.create_task_and_render_progress", AsyncMock()) as task,
        ):
            await shutdown_deployment_web(self._request(f"  {REASON}  "), PROJECT, DEPLOYMENT)

        payload = task.await_args.kwargs["payload"]
        assert payload["task_type" if "task_type" in payload else "direction"] == "shut-down"
        assert payload["reason"] == REASON
        assert payload["by"]

    @pytest.mark.asyncio
    async def test_starting_runs_as_a_task(self) -> None:
        with (
            patch(
                "opi.services.catalog.deployment_shutdown.web.get_project_store",
                return_value=_store(_project(shut=True)),
            ),
            patch("opi.services.catalog.deployment_shutdown.web.create_task_and_render_progress", AsyncMock()) as task,
        ):
            await start_deployment_web(self._request(), PROJECT, DEPLOYMENT)

        assert task.await_args.kwargs["task_type"] == "start_deployment"

    @pytest.mark.asyncio
    async def test_an_unknown_deployment_is_a_404(self) -> None:
        with (
            patch("opi.services.catalog.deployment_shutdown.web.get_project_store", return_value=_store(_project())),
            pytest.raises(HTTPException) as exc,
        ):
            await start_deployment_web(self._request(), PROJECT, "bestaat-niet")

        assert exc.value.status_code == 404


class TestTheV2Routes:
    """The endpoint boundary: the reason gate and the project the key belongs to."""

    @pytest.fixture
    def client(self) -> TestClient:
        app = FastAPI()
        app.include_router(v2_router)
        return TestClient(app)

    @pytest.fixture(autouse=True)
    def _authorised_project(self):
        project = MagicMock()
        project.name = PROJECT
        project.api_key = "sleutel-van-demo"
        project.data = _project()
        project.filename = "demo.yaml"
        store = MagicMock()
        store.get.return_value = project
        with (
            patch("opi.http.auth.endpoint_util.get_project_store", return_value=store),
            patch("opi.api.v2.router.get_project_store", return_value=store),
        ):
            yield store

    @pytest.fixture(autouse=True)
    def created_task(self):
        with patch("opi.api.v2.router.create_async_task", new=AsyncMock(return_value={"task_id": "t-1"})) as mock:
            yield mock

    def test_a_reason_starts_the_task(self, client: TestClient, created_task: AsyncMock) -> None:
        response = client.post(
            f"/api/v2/projects/{PROJECT}/deployments/{DEPLOYMENT}/:shut-down",
            json={"reason": REASON},
            headers={"X-API-Key": "sleutel-van-demo"},
        )

        assert response.status_code == 202
        payload = created_task.await_args.kwargs["payload"]
        assert payload["reason"] == REASON
        assert payload["direction"] == "shut-down"

    def test_no_reason_is_a_400(self, client: TestClient, created_task: AsyncMock) -> None:
        response = client.post(
            f"/api/v2/projects/{PROJECT}/deployments/{DEPLOYMENT}/:shut-down",
            json={"reason": "   "},
            headers={"X-API-Key": "sleutel-van-demo"},
        )

        assert response.status_code == 400
        created_task.assert_not_awaited()

    def test_starting_needs_no_body(self, client: TestClient, created_task: AsyncMock) -> None:
        response = client.post(
            f"/api/v2/projects/{PROJECT}/deployments/{DEPLOYMENT}/:start",
            headers={"X-API-Key": "sleutel-van-demo"},
        )

        assert response.status_code == 202
        assert created_task.await_args.kwargs["payload"]["direction"] == "start"

    def test_an_unknown_deployment_is_a_404(self, client: TestClient, created_task: AsyncMock) -> None:
        response = client.post(
            f"/api/v2/projects/{PROJECT}/deployments/bestaat-niet/:start",
            headers={"X-API-Key": "sleutel-van-demo"},
        )

        assert response.status_code == 404
        created_task.assert_not_awaited()

    @pytest.mark.parametrize("key", [None, "sleutel-van-een-ander-project"])
    def test_without_the_project_s_own_key_nothing_happens(
        self, client: TestClient, created_task: AsyncMock, key: str | None
    ) -> None:
        """The key belongs to the project in the URL, or it does not belong here."""
        response = client.post(
            f"/api/v2/projects/{PROJECT}/deployments/{DEPLOYMENT}/:start",
            headers={} if key is None else {"X-API-Key": key},
        )

        assert response.status_code == 401
        created_task.assert_not_awaited()
