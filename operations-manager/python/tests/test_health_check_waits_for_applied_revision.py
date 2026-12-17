"""RC-584: a component is only judged once ArgoCD applied its new spec.

The case this guards is production, algor-odc, 16 November 2026: the task failed with
``ImagePullBackOff`` on the image of the PREVIOUS rollout, while the one it had just pushed
rolled out healthily a minute later. Three things have to hold before the pods of a
component say anything about this round: the Application compared our commit (or a
descendant of it), it reports that component's Deployment as Synced, and the Deployment
controller processed the spec that is in the cluster.
"""

import json
import logging
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from opi.connectors.git_repo import GitCredentials
from opi.manager.argo_manager import ArgoManager, ExpectedRevision
from opi.services.oom_watcher import (
    DeploymentHealthError,
    PodHealthResult,
    check_pod_health,
    create_health_check_callback,
)

OUR_COMMIT = "7f1c0d9e6a4b3c2d1e0f9a8b7c6d5e4f3a2b1c0d"
PREVIOUS_COMMIT = "1111111111111111111111111111111111111111"
LATER_COMMIT = "2222222222222222222222222222222222222222"

COMPONENT = "deployment-1-component-2"
NAMESPACE = "rig-prd-algor-odc"


def _status(
    *,
    revision: str,
    health: str = "Progressing",
    sync: str = "Synced",
    resource_status: str | None = "Synced",
) -> dict:
    """An application status as ArgoCD reports it, with one Deployment in its resources."""
    status: dict = {
        "status": {
            "sync": {"status": sync, "revision": revision},
            "health": {"status": health},
            "reconciledAt": "2026-11-16T14:41:00Z",
            "resources": [],
        }
    }
    if resource_status is not None:
        status["status"]["resources"] = [
            {"kind": "Deployment", "name": COMPONENT, "namespace": NAMESPACE, "status": resource_status}
        ]
    return status


def _expected_revision(*, descendant: bool = False) -> ExpectedRevision:
    """Our commit, with a repository that answers the descent question as told."""
    repo = MagicMock()
    repo.is_ancestor = AsyncMock(return_value=descendant)
    return ExpectedRevision(commit=OUR_COMMIT, repo=repo, credentials=GitCredentials())


def _deployment(*, generation: int, observed: int) -> str:
    return json.dumps({"metadata": {"generation": generation}, "status": {"observedGeneration": observed}})


def _kubectl_for(deployment_json: str, pods_json: str, replicasets_json: str) -> AsyncMock:
    """kubectl mock that answers the three reads of a pod-health check separately."""

    async def _run(args, *_a, **_kw):
        if args[1] == "deployment":
            return deployment_json, "", 0
        if args[1] == "replicasets":
            return replicasets_json, "", 0
        return pods_json, "", 0

    return AsyncMock(side_effect=_run)


class TestWaitDoesNotJudgeBeforeOurRevisionIsApplied:
    """The wait itself: ``on_progressing`` only runs once our commit is applied."""

    @pytest.fixture
    def connector(self) -> AsyncMock:
        connector = AsyncMock()
        connector.login = AsyncMock(return_value=True)
        return connector

    @pytest.mark.asyncio
    async def test_the_previous_rollouts_failure_is_not_reported(self, connector: AsyncMock) -> None:
        """algor-odc: the old ReplicaSet cannot pull its image, our revision is not compared yet."""
        connector.get_application_status = AsyncMock(
            side_effect=[
                _status(revision=PREVIOUS_COMMIT, health="Degraded"),
                _status(revision=OUR_COMMIT, health="Healthy"),
            ]
        )
        callback = AsyncMock(side_effect=DeploymentHealthError([], NAMESPACE))

        with (
            patch("opi.connectors.argo.create_argo_connector", return_value=connector),
            patch("asyncio.sleep", new_callable=AsyncMock),
        ):
            result = await ArgoManager(MagicMock()).wait_for_application_synced(
                "algor-odc-deployment-1",
                timeout=30,
                poll_interval=1,
                refreshed_after="2026-11-16T14:40:00Z",
                expected_revision=_expected_revision(),
                on_progressing=callback,
            )

        assert result is True
        callback.assert_not_called()

    @pytest.mark.asyncio
    async def test_a_descendant_revision_counts_as_applied(self, connector: AsyncMock) -> None:
        """Another project committed after us, so the compared revision is not ours."""
        connector.get_application_status = AsyncMock(
            side_effect=[
                _status(revision=LATER_COMMIT, health="Progressing"),
                _status(revision=LATER_COMMIT, health="Healthy"),
            ]
        )
        callback = AsyncMock()

        with (
            patch("opi.connectors.argo.create_argo_connector", return_value=connector),
            patch("asyncio.sleep", new_callable=AsyncMock),
        ):
            result = await ArgoManager(MagicMock()).wait_for_application_synced(
                "algor-odc-deployment-1",
                timeout=30,
                poll_interval=1,
                refreshed_after="2026-11-16T14:40:00Z",
                expected_revision=_expected_revision(descendant=True),
                on_progressing=callback,
            )

        assert result is True
        callback.assert_called_once()

    @pytest.mark.asyncio
    async def test_a_degraded_application_still_waits_instead_of_failing(self, connector: AsyncMock) -> None:
        """A Degraded status from before our revision may not end the wait either."""
        connector.get_application_status = AsyncMock(return_value=_status(revision=PREVIOUS_COMMIT, health="Degraded"))

        with (
            patch("opi.connectors.argo.create_argo_connector", return_value=connector),
            patch("asyncio.sleep", new_callable=AsyncMock),
            pytest.raises(TimeoutError),
        ):
            await ArgoManager(MagicMock()).wait_for_application_synced(
                "algor-odc-deployment-1",
                timeout=0.2,
                poll_interval=0.01,
                refreshed_after="2026-11-16T14:40:00Z",
                expected_revision=_expected_revision(),
                on_progressing=AsyncMock(side_effect=DeploymentHealthError([], NAMESPACE)),
            )


class TestCallbackJudgesPerComponent:
    """The callback: the Deployment of a component has to be Synced before it is judged."""

    @patch("opi.services.oom_watcher.check_all_components_health", new_callable=AsyncMock)
    @pytest.mark.asyncio
    async def test_an_out_of_sync_deployment_is_not_judged(self, check_all: AsyncMock) -> None:
        check_all.return_value = [PodHealthResult(COMPONENT, image_pull_error="ImagePullBackOff: manifest unknown")]
        callback = create_health_check_callback("algor-odc", "deployment-1", NAMESPACE, [COMPONENT])

        await callback(10, _status(revision=OUR_COMMIT, resource_status="OutOfSync"))

        check_all.assert_not_called()

    @patch("opi.services.oom_watcher.check_all_components_health", new_callable=AsyncMock)
    @pytest.mark.asyncio
    async def test_an_application_without_resources_is_not_judged(self, check_all: AsyncMock) -> None:
        """An old ArgoCD, or an Application that holds nothing yet, reports no resources."""
        check_all.return_value = [PodHealthResult(COMPONENT, image_pull_error="ImagePullBackOff: manifest unknown")]
        callback = create_health_check_callback("algor-odc", "deployment-1", NAMESPACE, [COMPONENT])

        await callback(10, _status(revision=OUR_COMMIT, resource_status=None))

        check_all.assert_not_called()

    @patch("opi.services.oom_watcher.check_all_components_health", new_callable=AsyncMock)
    @pytest.mark.asyncio
    async def test_a_real_failure_in_the_new_revision_is_reported(self, check_all: AsyncMock) -> None:
        check_all.return_value = [PodHealthResult(COMPONENT, image_pull_error="ImagePullBackOff: manifest unknown")]
        callback = create_health_check_callback("algor-odc", "deployment-1", NAMESPACE, [COMPONENT])

        with pytest.raises(DeploymentHealthError) as failed:
            await callback(10, _status(revision=OUR_COMMIT))

        assert failed.value.failures[0].failure_type == "image_pull"

    @patch("opi.services.oom_watcher.check_all_components_health", new_callable=AsyncMock)
    @pytest.mark.asyncio
    async def test_the_time_limit_counts_from_the_moment_it_was_applied(self, check_all: AsyncMock) -> None:
        """A component applied after 150s, crashing right after, is still reported."""
        check_all.return_value = []
        callback = create_health_check_callback("algor-odc", "deployment-1", NAMESPACE, [COMPONENT])

        await callback(150, _status(revision=OUR_COMMIT))
        check_all.return_value = [
            PodHealthResult(COMPONENT, crash_loop_detected=True, crash_loop_message="CrashLoopBackOff")
        ]

        with pytest.raises(DeploymentHealthError) as failed:
            await callback(160, _status(revision=OUR_COMMIT))

        assert failed.value.failures[0].failure_type == "crash_loop"


class TestCheckPodHealthWaitsForTheController:
    """The third condition: the Deployment controller processed the spec in the cluster."""

    @patch("opi.services.oom_watcher.KubectlConnector")
    @pytest.mark.asyncio
    async def test_a_pending_generation_reports_the_flag_and_no_finding(self, kubectl_cls: MagicMock) -> None:
        kubectl = MagicMock()
        kubectl_cls.return_value = kubectl
        kubectl_cls.is_connected = True
        pods = json.dumps(
            {
                "items": [
                    {
                        "metadata": {"name": "old-pod", "labels": {"pod-template-hash": "oldhash"}},
                        "status": {
                            "containerStatuses": [
                                {
                                    "name": "app",
                                    "lastState": {},
                                    "state": {"waiting": {"reason": "ImagePullBackOff", "message": "back-off"}},
                                }
                            ]
                        },
                    }
                ]
            }
        )
        kubectl.run_command = _kubectl_for(_deployment(generation=5, observed=4), pods, json.dumps({"items": []}))

        result = await check_pod_health(NAMESPACE, COMPONENT)

        assert result.generation_pending is True
        assert result.image_pull_error is None

    @patch("opi.services.oom_watcher.KubectlConnector")
    @pytest.mark.asyncio
    async def test_an_applied_generation_is_judged_as_before(self, kubectl_cls: MagicMock) -> None:
        kubectl = MagicMock()
        kubectl_cls.return_value = kubectl
        kubectl_cls.is_connected = True
        pods = json.dumps(
            {
                "items": [
                    {
                        "metadata": {"name": "new-pod", "labels": {"pod-template-hash": "newhash"}},
                        "status": {
                            "containerStatuses": [
                                {
                                    "name": "app",
                                    "lastState": {},
                                    "state": {"waiting": {"reason": "ImagePullBackOff", "message": "back-off"}},
                                }
                            ]
                        },
                    }
                ]
            }
        )
        replicasets = json.dumps(
            {
                "items": [
                    {
                        "metadata": {
                            "name": f"{COMPONENT}-newhash",
                            "labels": {"pod-template-hash": "newhash"},
                            "annotations": {"deployment.kubernetes.io/revision": "9"},
                            "ownerReferences": [{"kind": "Deployment", "name": COMPONENT}],
                        }
                    }
                ]
            }
        )
        kubectl.run_command = _kubectl_for(_deployment(generation=5, observed=5), pods, replicasets)

        result = await check_pod_health(NAMESPACE, COMPONENT)

        assert result.generation_pending is False
        assert result.image_pull_error is not None

    @patch("opi.services.oom_watcher.KubectlConnector")
    @pytest.mark.asyncio
    async def test_an_unreadable_deployment_falls_back_to_the_old_behaviour(
        self, kubectl_cls: MagicMock, caplog: pytest.LogCaptureFixture
    ) -> None:
        kubectl = MagicMock()
        kubectl_cls.return_value = kubectl
        kubectl_cls.is_connected = True
        pods = json.dumps({"items": []})

        async def _run(args, *_a, **_kw):
            if args[1] == "deployment":
                return "", "Error from server (NotFound)", 1
            return pods, "", 0

        kubectl.run_command = AsyncMock(side_effect=_run)

        with caplog.at_level(logging.WARNING, logger="opi.services.oom_watcher"):
            result = await check_pod_health(NAMESPACE, COMPONENT)

        assert result.generation_pending is False
        assert "Failed to read deployment" in caplog.text
