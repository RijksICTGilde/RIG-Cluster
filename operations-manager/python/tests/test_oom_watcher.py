"""Tests for the deployment health watcher (formerly OOM watcher)."""

import asyncio
import json
import logging
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from opi.services.catalog.base import APPLICATION_CONTAINER_NAME
from opi.services.oom_watcher import (
    ComponentFailure,
    DeploymentHealthError,
    PodHealthResult,
    _describe_pod_waiting,
    _queue_refresh_task,
    _run_oom_check,
    apply_oom_tune,
    check_all_components_health,
    check_pod_health,
    component_health_from_oom_failures,
    create_health_check_callback,
    record_oom_tune_generation,
    schedule_oom_check,
)
from opi.utils.naming import generate_unique_name

# ---------------------------------------------------------------------------
# Helper: build pod JSON
# ---------------------------------------------------------------------------


def _make_pods_json(
    *,
    oom: bool = False,
    image_pull: str | None = None,
    crash_loop: bool = False,
    pod_name: str = "prod-api-abc",
    container_name: str = "app",
    pod_created: str = "",
    oom_finished: str = "",
    terminating: bool = False,
) -> str:
    container_statuses = []
    cs: dict = {"name": container_name, "lastState": {}, "state": {}}

    if oom:
        terminated = {"reason": "OOMKilled"}
        if oom_finished:
            terminated["finishedAt"] = oom_finished
        cs["lastState"] = {"terminated": terminated}

    if image_pull:
        cs["state"] = {"waiting": {"reason": image_pull, "message": "Back-off pulling image"}}
    elif crash_loop:
        cs["state"] = {"waiting": {"reason": "CrashLoopBackOff", "message": "back-off 5m0s"}}

    container_statuses.append(cs)

    metadata: dict = {"name": pod_name}
    if pod_created:
        metadata["creationTimestamp"] = pod_created
    if terminating:
        metadata["deletionTimestamp"] = "2026-07-09T22:00:00Z"

    pod = {"metadata": metadata, "status": {"containerStatuses": container_statuses}}
    return json.dumps({"items": [pod]})


# ---------------------------------------------------------------------------
# Helper: pods and replicasets across generations
# ---------------------------------------------------------------------------


def _generation_pod(*, pod_name: str, pod_template_hash: str, crash_loop: bool, ready_condition: bool = False) -> dict:
    """One pod of a given generation, either crash-looping or healthy and Ready.

    ``ready_condition`` sets the pod-level ``Ready`` condition the unplaceable-replica
    check reads (``_pod_is_ready``); the existing scenarios never needed it, since none
    counted serving pods, so it defaults off.
    """
    state = {"waiting": {"reason": "CrashLoopBackOff", "message": "back-off 5m0s"}} if crash_loop else {"running": {}}
    status: dict = {"containerStatuses": [{"name": "app", "ready": not crash_loop, "lastState": {}, "state": state}]}
    if ready_condition:
        status["conditions"] = [{"type": "Ready", "status": "True"}]
    return {
        "metadata": {"name": pod_name, "labels": {"app": "prod-api", "pod-template-hash": pod_template_hash}},
        "status": status,
    }


def _unschedulable_pod(
    *, pod_name: str, pod_template_hash: str = "6c444ccf9c", message: str = "0/3 nodes are available"
) -> dict:
    """A pod that exists but has no node, and so no containerStatuses either.

    Of the CURRENT generation by default: a genuinely pending replica of a rollout that
    already has a ReplicaSet carries that ReplicaSet's own pod-template-hash label.
    """
    return {
        "metadata": {"name": pod_name, "labels": {"app": "prod-api", "pod-template-hash": pod_template_hash}},
        "status": {
            "conditions": [{"type": "PodScheduled", "reason": "Unschedulable", "message": message}],
        },
    }


def _replicaset(
    *, pod_template_hash: str, revision: str, deployment_name: str = "prod-api", conditions: list[dict] | None = None
) -> dict:
    metadata = {
        "name": f"{deployment_name}-{pod_template_hash}",
        "labels": {"app": deployment_name, "pod-template-hash": pod_template_hash},
        "annotations": {"deployment.kubernetes.io/revision": revision},
        "ownerReferences": [{"kind": "Deployment", "name": deployment_name}],
    }
    replica_set: dict = {"metadata": metadata}
    if conditions is not None:
        replica_set["status"] = {"conditions": conditions}
    return replica_set


def _kubectl_returning(pods: list[dict], replicasets: list[dict] | None) -> AsyncMock:
    """kubectl mock that answers 'get pods' and 'get replicasets' separately.

    ``replicasets=None`` simulates a cluster where the replicaset lookup fails,
    which must trigger the fallback path.
    """

    async def _run(args, *_a, **_kw):
        if args[1] == "replicasets":
            if replicasets is None:
                return "", "the server could not find the requested resource", 1
            return json.dumps({"items": replicasets}), "", 0
        return json.dumps({"items": pods}), "", 0

    return AsyncMock(side_effect=_run)


# ---------------------------------------------------------------------------
# Module state
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _clean_oom_watcher_state():
    """Wipe the watcher's module dicts around every test in this file.

    Both dicts are deliberately NOT reset by the code under test (a counter that
    resets per round is no brake at all), so without this they leak from one test
    into the next and make the file order-dependent -- exactly what the
    ``pytest-randomly`` plugin in ``pyproject.toml`` is there to expose. Module-wide
    and autouse rather than per class: every class here shares the key
    ``myproject/production``.
    """
    from opi.services.oom_watcher import _last_tuned_pod_template_hash, _oom_tune_attempts

    _oom_tune_attempts.clear()
    _last_tuned_pod_template_hash.clear()
    yield
    _oom_tune_attempts.clear()
    _last_tuned_pod_template_hash.clear()


# ---------------------------------------------------------------------------
# check_pod_health
# ---------------------------------------------------------------------------


class TestCheckPodHealth:
    """Tests for the unified pod health check."""

    @patch("opi.services.oom_watcher.KubectlConnector")
    @pytest.mark.asyncio
    async def test_no_issues_detected(self, mock_kubectl_cls):
        mock_kubectl = MagicMock()
        mock_kubectl_cls.return_value = mock_kubectl
        mock_kubectl_cls.is_connected = True
        mock_kubectl.run_command = AsyncMock(return_value=(_make_pods_json(), "", 0))

        result = await check_pod_health("rig-prd-ns", "prod-api")

        assert result.component_name == "prod-api"
        assert result.oom_detected is False
        assert result.image_pull_error is None
        assert result.crash_loop_detected is False

    @patch("opi.services.oom_watcher.KubectlConnector")
    @pytest.mark.asyncio
    async def test_oom_detected(self, mock_kubectl_cls):
        mock_kubectl = MagicMock()
        mock_kubectl_cls.return_value = mock_kubectl
        mock_kubectl_cls.is_connected = True
        mock_kubectl.run_command = AsyncMock(return_value=(_make_pods_json(oom=True), "", 0))

        result = await check_pod_health("rig-prd-ns", "prod-api")

        assert result.oom_detected is True
        assert result.image_pull_error is None
        assert result.crash_loop_detected is False

    @patch("opi.services.oom_watcher.KubectlConnector")
    @pytest.mark.asyncio
    async def test_oom_on_terminating_pod_is_ignored(self, mock_kubectl_cls):
        # A pod being replaced during a rollout carries a stale OOM lastState; it must
        # not be treated as a live OOM (which would fail the deploy for a phantom).
        mock_kubectl = MagicMock()
        mock_kubectl_cls.return_value = mock_kubectl
        mock_kubectl_cls.is_connected = True
        mock_kubectl.run_command = AsyncMock(return_value=(_make_pods_json(oom=True, terminating=True), "", 0))

        result = await check_pod_health("rig-prd-ns", "prod-api")

        assert result.oom_detected is False

    @patch("opi.services.oom_watcher.KubectlConnector")
    @pytest.mark.asyncio
    async def test_crash_loop_on_superseded_generation_is_ignored(self, mock_kubectl_cls):
        # Production case: after a config fix the new ReplicaSet's pod runs 1/1, while
        # the old ReplicaSet's crash-looping pod is not yet reaped. It has NO
        # deletionTimestamp, so only the pod-template-hash tells the generations apart.
        mock_kubectl = MagicMock()
        mock_kubectl_cls.return_value = mock_kubectl
        mock_kubectl_cls.is_connected = True
        mock_kubectl.run_command = _kubectl_returning(
            pods=[
                _generation_pod(pod_name="prod-api-54475c7986-xcw7r", pod_template_hash="54475c7986", crash_loop=True),
                _generation_pod(pod_name="prod-api-6c444ccf9c-kl7l8", pod_template_hash="6c444ccf9c", crash_loop=False),
            ],
            replicasets=[
                _replicaset(pod_template_hash="54475c7986", revision="7"),
                _replicaset(pod_template_hash="6c444ccf9c", revision="8"),
            ],
        )

        result = await check_pod_health("rig-prd-ns", "prod-api")

        assert result.crash_loop_detected is False
        assert result.oom_detected is False
        assert result.image_pull_error is None

    @patch("opi.services.oom_watcher.KubectlConnector")
    @pytest.mark.asyncio
    async def test_crash_loop_on_current_generation_is_reported(self, mock_kubectl_cls):
        # The generation filter must not blind the detection: a pod of the current
        # ReplicaSet that crash-loops is a real failure.
        mock_kubectl = MagicMock()
        mock_kubectl_cls.return_value = mock_kubectl
        mock_kubectl_cls.is_connected = True
        mock_kubectl.run_command = _kubectl_returning(
            pods=[
                _generation_pod(pod_name="prod-api-54475c7986-xcw7r", pod_template_hash="54475c7986", crash_loop=False),
                _generation_pod(pod_name="prod-api-6c444ccf9c-kl7l8", pod_template_hash="6c444ccf9c", crash_loop=True),
            ],
            replicasets=[
                _replicaset(pod_template_hash="54475c7986", revision="7"),
                _replicaset(pod_template_hash="6c444ccf9c", revision="8"),
            ],
        )

        result = await check_pod_health("rig-prd-ns", "prod-api")

        assert result.crash_loop_detected is True
        assert result.crash_loop_message is not None
        assert "CrashLoopBackOff" in result.crash_loop_message

    @patch("opi.services.oom_watcher.KubectlConnector")
    @pytest.mark.asyncio
    async def test_falls_back_to_all_pods_when_hash_undeterminable(self, mock_kubectl_cls, caplog):
        # No determinable current generation (kubectl error, no Deployment-owned
        # ReplicaSet, ...): keep the previous behaviour and say so at WARNING.
        mock_kubectl = MagicMock()
        mock_kubectl_cls.return_value = mock_kubectl
        mock_kubectl_cls.is_connected = True
        mock_kubectl.run_command = _kubectl_returning(
            pods=[
                _generation_pod(pod_name="prod-api-54475c7986-xcw7r", pod_template_hash="54475c7986", crash_loop=True),
                _generation_pod(pod_name="prod-api-6c444ccf9c-kl7l8", pod_template_hash="6c444ccf9c", crash_loop=False),
            ],
            replicasets=None,
        )

        with caplog.at_level(logging.WARNING, logger="opi.services.oom_watcher"):
            result = await check_pod_health("rig-prd-ns", "prod-api")

        assert result.crash_loop_detected is True
        assert "pod-template-hash" in caplog.text

    @patch("opi.services.oom_watcher.KubectlConnector")
    @pytest.mark.asyncio
    async def test_image_pull_backoff_detected(self, mock_kubectl_cls):
        mock_kubectl = MagicMock()
        mock_kubectl_cls.return_value = mock_kubectl
        mock_kubectl_cls.is_connected = True
        mock_kubectl.run_command = AsyncMock(return_value=(_make_pods_json(image_pull="ImagePullBackOff"), "", 0))

        result = await check_pod_health("rig-prd-ns", "prod-api")

        assert result.oom_detected is False
        assert result.image_pull_error is not None
        assert "ImagePullBackOff" in result.image_pull_error

    @patch("opi.services.oom_watcher.KubectlConnector")
    @pytest.mark.asyncio
    async def test_err_image_pull_detected(self, mock_kubectl_cls):
        mock_kubectl = MagicMock()
        mock_kubectl_cls.return_value = mock_kubectl
        mock_kubectl_cls.is_connected = True
        mock_kubectl.run_command = AsyncMock(return_value=(_make_pods_json(image_pull="ErrImagePull"), "", 0))

        result = await check_pod_health("rig-prd-ns", "prod-api")
        assert result.image_pull_error is not None
        assert "ErrImagePull" in result.image_pull_error

    @patch("opi.services.oom_watcher.KubectlConnector")
    @pytest.mark.asyncio
    async def test_err_image_never_pull_detected(self, mock_kubectl_cls):
        # imagePullPolicy: Never + image not on node (kind/sandbox). Same user-facing
        # outcome as ImagePullBackOff and terminal, so it must be detected too.
        mock_kubectl = MagicMock()
        mock_kubectl_cls.return_value = mock_kubectl
        mock_kubectl_cls.is_connected = True
        mock_kubectl.run_command = AsyncMock(return_value=(_make_pods_json(image_pull="ErrImageNeverPull"), "", 0))

        result = await check_pod_health("rig-prd-ns", "prod-api")
        assert result.oom_detected is False
        assert result.image_pull_error is not None
        assert "ErrImageNeverPull" in result.image_pull_error

    @staticmethod
    def _two_container_pod(app_waiting: dict | None, sidecar_waiting: dict | None) -> str:
        """Pod with the component's own 'app' container plus an injected sidecar."""

        def cs(name: str, image: str, waiting: dict | None) -> dict:
            return {"name": name, "image": image, "lastState": {}, "state": {"waiting": waiting} if waiting else {}}

        pod = {
            "metadata": {"name": "prod-api-abc"},
            "status": {
                "containerStatuses": [
                    cs("app", "registry.example/prod-api:1.0", app_waiting),
                    cs("authorization-wall", "quay.io/oauth2-proxy/oauth2-proxy:v7.7.1", sidecar_waiting),
                ]
            },
        }
        return json.dumps({"items": [pod]})

    @patch("opi.services.oom_watcher.KubectlConnector")
    @pytest.mark.asyncio
    async def test_sidecar_image_pull_attributed_to_sidecar_not_main(self, mock_kubectl_cls):
        # Regression: a sidecar (authorization-wall) that cannot pull its image must
        # be attributed to that sidecar container and image, NOT the component's own
        # 'app' image (which is healthy here).
        mock_kubectl = MagicMock()
        mock_kubectl_cls.return_value = mock_kubectl
        mock_kubectl_cls.is_connected = True
        pods_json = self._two_container_pod(
            app_waiting=None,
            sidecar_waiting={"reason": "ImagePullBackOff", "message": "Back-off pulling image"},
        )
        mock_kubectl.run_command = AsyncMock(return_value=(pods_json, "", 0))

        result = await check_pod_health("rig-prd-ns", "prod-api")

        assert result.image_pull_error is not None
        assert result.image_pull_container == "authorization-wall"
        assert result.image_pull_image == "quay.io/oauth2-proxy/oauth2-proxy:v7.7.1"

    @patch("opi.services.oom_watcher.KubectlConnector")
    @pytest.mark.asyncio
    async def test_main_container_takes_precedence_over_sidecar(self, mock_kubectl_cls):
        # When both the main 'app' image and a sidecar fail, the component's own
        # image wins: it drives auto-disable and is the user's actual problem.
        mock_kubectl = MagicMock()
        mock_kubectl_cls.return_value = mock_kubectl
        mock_kubectl_cls.is_connected = True
        pods_json = self._two_container_pod(
            app_waiting={"reason": "ImagePullBackOff", "message": "Back-off pulling image"},
            sidecar_waiting={"reason": "ImagePullBackOff", "message": "Back-off pulling image"},
        )
        mock_kubectl.run_command = AsyncMock(return_value=(pods_json, "", 0))

        result = await check_pod_health("rig-prd-ns", "prod-api")

        assert result.image_pull_container == "app"
        assert result.image_pull_image == "registry.example/prod-api:1.0"

    @staticmethod
    def _pod_failing_on(pod_name: str, container: str, image: str) -> dict:
        """One pod whose only failing container is the given one."""
        return {
            "metadata": {"name": pod_name},
            "status": {
                "containerStatuses": [
                    {
                        "name": container,
                        "image": image,
                        "lastState": {},
                        "state": {"waiting": {"reason": "ImagePullBackOff", "message": "Back-off pulling image"}},
                    }
                ]
            },
        }

    @patch("opi.services.oom_watcher.KubectlConnector")
    @pytest.mark.parametrize("app_pod_first", [True, False])
    @pytest.mark.asyncio
    async def test_across_replicas_the_components_own_image_still_wins(self, mock_kubectl_cls, app_pod_first):
        """Replica A fails on its sidecar, replica B on the component's own image: report B.

        The shared reader settles the precedence WITHIN a pod; this is the other half, the
        one check_pod_health keeps for itself, and it decides which image the deploy reports
        and which one the deployment card names. Both orders are here because the guard has
        a branch each way: hold on to a main-container finding, and let one overwrite a
        sidecar that was found first.

        The name is taken from APPLICATION_CONTAINER_NAME and not spelled out again, because
        MAIN_CONTAINER_NAME is an alias of it: a second literal that drifts would stop this
        comparison from ever matching, and then a sidecar decides what the user is told.
        """
        mock_kubectl = MagicMock()
        mock_kubectl_cls.return_value = mock_kubectl
        mock_kubectl_cls.is_connected = True
        sidecar_pod = self._pod_failing_on(
            "prod-api-aaa", "authorization-wall", "quay.io/oauth2-proxy/oauth2-proxy:v7.7.1"
        )
        app_pod = self._pod_failing_on("prod-api-bbb", APPLICATION_CONTAINER_NAME, "registry.example/prod-api:1.0")
        pods = [app_pod, sidecar_pod] if app_pod_first else [sidecar_pod, app_pod]
        mock_kubectl.run_command = AsyncMock(return_value=(json.dumps({"items": pods}), "", 0))

        result = await check_pod_health("rig-prd-ns", "prod-api")

        assert result.image_pull_container == APPLICATION_CONTAINER_NAME
        assert result.image_pull_image == "registry.example/prod-api:1.0"

    @patch("opi.services.oom_watcher.KubectlConnector")
    @pytest.mark.asyncio
    async def test_crash_loop_detected(self, mock_kubectl_cls):
        mock_kubectl = MagicMock()
        mock_kubectl_cls.return_value = mock_kubectl
        mock_kubectl_cls.is_connected = True
        mock_kubectl.run_command = AsyncMock(return_value=(_make_pods_json(crash_loop=True), "", 0))

        result = await check_pod_health("rig-prd-ns", "prod-api")

        assert result.oom_detected is False
        assert result.image_pull_error is None
        assert result.crash_loop_detected is True
        assert result.crash_loop_message is not None
        assert "CrashLoopBackOff" in result.crash_loop_message

    @patch("opi.services.oom_watcher.KubectlConnector")
    @pytest.mark.asyncio
    async def test_kubectl_not_connected(self, mock_kubectl_cls):
        mock_kubectl_cls.is_connected = False

        result = await check_pod_health("rig-prd-ns", "prod-api")

        assert result.oom_detected is False
        assert result.image_pull_error is None
        assert result.crash_loop_detected is False

    @patch("opi.services.oom_watcher.KubectlConnector")
    @pytest.mark.asyncio
    async def test_kubectl_command_fails(self, mock_kubectl_cls):
        mock_kubectl = MagicMock()
        mock_kubectl_cls.return_value = mock_kubectl
        mock_kubectl_cls.is_connected = True
        mock_kubectl.run_command = AsyncMock(return_value=("", "error", 1))

        result = await check_pod_health("rig-prd-ns", "prod-api")
        assert result.oom_detected is False

    @patch("opi.services.oom_watcher.KubectlConnector")
    @pytest.mark.asyncio
    async def test_no_pods_found(self, mock_kubectl_cls):
        mock_kubectl = MagicMock()
        mock_kubectl_cls.return_value = mock_kubectl
        mock_kubectl_cls.is_connected = True
        mock_kubectl.run_command = AsyncMock(return_value=('{"items": []}', "", 0))

        result = await check_pod_health("rig-prd-ns", "prod-api")
        assert result.oom_detected is False

    @patch("opi.services.oom_watcher.KubectlConnector")
    @pytest.mark.asyncio
    async def test_stale_oom_ignored(self, mock_kubectl_cls):
        """OOM from before pod creation should be ignored."""
        mock_kubectl = MagicMock()
        mock_kubectl_cls.return_value = mock_kubectl
        mock_kubectl_cls.is_connected = True
        mock_kubectl.run_command = AsyncMock(
            return_value=(
                _make_pods_json(
                    oom=True,
                    pod_created="2026-01-02T00:00:00Z",
                    oom_finished="2026-01-01T00:00:00Z",
                ),
                "",
                0,
            )
        )

        result = await check_pod_health("rig-prd-ns", "prod-api")
        assert result.oom_detected is False

    @patch("opi.services.oom_watcher.KubectlConnector")
    @pytest.mark.asyncio
    async def test_non_oom_termination_ignored(self, mock_kubectl_cls):
        """Terminated with a non-OOM reason should not set oom_detected."""
        mock_kubectl = MagicMock()
        mock_kubectl_cls.return_value = mock_kubectl
        mock_kubectl_cls.is_connected = True

        pods_json = json.dumps(
            {
                "items": [
                    {
                        "metadata": {"name": "prod-api-abc"},
                        "status": {
                            "containerStatuses": [
                                {
                                    "name": "app",
                                    "lastState": {"terminated": {"reason": "Error"}},
                                    "state": {},
                                }
                            ]
                        },
                    }
                ]
            }
        )
        mock_kubectl.run_command = AsyncMock(return_value=(pods_json, "", 0))

        result = await check_pod_health("rig-prd-ns", "prod-api")
        assert result.oom_detected is False

    @patch("opi.services.oom_watcher.KubectlConnector")
    @pytest.mark.asyncio
    async def test_exit_137_without_oomkilled_not_oom(self, mock_kubectl_cls):
        """exit code 137 with reason!=OOMKilled (e.g. a startup-probe SIGKILL)
        must NOT be flagged as OOM. 137 is 128+SIGKILL and is produced by probe
        kills and evictions too, so the cgroup OOMKilled reason is required."""
        mock_kubectl = MagicMock()
        mock_kubectl_cls.return_value = mock_kubectl
        mock_kubectl_cls.is_connected = True

        pods_json = json.dumps(
            {
                "items": [
                    {
                        "metadata": {"name": "prod-api-abc"},
                        "status": {
                            "containerStatuses": [
                                {
                                    "name": "app",
                                    "lastState": {"terminated": {"reason": "Error", "exitCode": 137}},
                                    "state": {},
                                }
                            ]
                        },
                    }
                ]
            }
        )
        mock_kubectl.run_command = AsyncMock(return_value=(pods_json, "", 0))

        result = await check_pod_health("rig-prd-ns", "prod-api")
        assert result.oom_detected is False


# ---------------------------------------------------------------------------
# check_pod_health: the missing-replica report (RC-587)
# ---------------------------------------------------------------------------


class TestUnplaceableReplica:
    """A second instance that cannot be created or placed, while the first keeps serving."""

    @patch("opi.services.oom_watcher.KubectlConnector")
    @pytest.mark.asyncio
    async def test_a_quota_refusal_on_the_replicaset_is_reported_next_to_a_serving_pod(self, mock_kubectl_cls):
        mock_kubectl = MagicMock()
        mock_kubectl_cls.return_value = mock_kubectl
        mock_kubectl_cls.is_connected = True
        mock_kubectl.run_command = _kubectl_returning(
            pods=[
                _generation_pod(
                    pod_name="prod-api-6c444ccf9c-kl7l8",
                    pod_template_hash="6c444ccf9c",
                    crash_loop=False,
                    ready_condition=True,
                )
            ],
            replicasets=[
                _replicaset(
                    pod_template_hash="6c444ccf9c",
                    revision="8",
                    conditions=[
                        {
                            "type": "ReplicaFailure",
                            "status": "True",
                            "reason": "FailedCreate",
                            "message": "exceeded quota: rig-myproject, requested: requests.memory=512Mi",
                        }
                    ],
                )
            ],
        )

        result = await check_pod_health("rig-prd-ns", "prod-api")

        assert result.unplaceable_replica is not None
        assert "exceeded quota" in result.unplaceable_replica

    @patch("opi.services.oom_watcher.KubectlConnector")
    @pytest.mark.asyncio
    async def test_an_unschedulable_second_pod_is_reported_next_to_a_serving_pod(self, mock_kubectl_cls):
        mock_kubectl = MagicMock()
        mock_kubectl_cls.return_value = mock_kubectl
        mock_kubectl_cls.is_connected = True
        mock_kubectl.run_command = _kubectl_returning(
            pods=[
                _generation_pod(
                    pod_name="prod-api-6c444ccf9c-kl7l8",
                    pod_template_hash="6c444ccf9c",
                    crash_loop=False,
                    ready_condition=True,
                ),
                _unschedulable_pod(pod_name="prod-api-6c444ccf9c-second", message="0/2 nodes are available"),
            ],
            replicasets=[_replicaset(pod_template_hash="6c444ccf9c", revision="8")],
        )

        result = await check_pod_health("rig-prd-ns", "prod-api")

        assert result.unplaceable_replica is not None
        assert "0/2 nodes are available" in result.unplaceable_replica

    @patch("opi.services.oom_watcher.KubectlConnector")
    @pytest.mark.asyncio
    async def test_no_serving_pod_yet_is_an_ordinary_rollout_not_a_missing_replica(self, mock_kubectl_cls):
        """A component that has nothing running yet is a rollout in progress: its own
        reporting (ProgressDeadlineExceeded) applies, not the missing-replica message."""
        mock_kubectl = MagicMock()
        mock_kubectl_cls.return_value = mock_kubectl
        mock_kubectl_cls.is_connected = True
        mock_kubectl.run_command = _kubectl_returning(
            pods=[_unschedulable_pod(pod_name="prod-api-6c444ccf9c-first")],
            replicasets=[_replicaset(pod_template_hash="6c444ccf9c", revision="8")],
        )

        result = await check_pod_health("rig-prd-ns", "prod-api")

        assert result.unplaceable_replica is None


# ---------------------------------------------------------------------------
# check_all_components_health
# ---------------------------------------------------------------------------


class TestCheckAllComponentsHealth:
    """Tests for multi-component health check."""

    @patch("opi.services.oom_watcher.check_pod_health", new_callable=AsyncMock)
    @pytest.mark.asyncio
    async def test_returns_only_unhealthy(self, mock_check):
        mock_check.side_effect = [
            PodHealthResult("comp-a", oom_detected=True),
            PodHealthResult("comp-b"),  # healthy
            PodHealthResult("comp-c", crash_loop_detected=True, crash_loop_message="CrashLoopBackOff"),
        ]

        results = await check_all_components_health("rig-prd-ns", ["comp-a", "comp-b", "comp-c"])

        assert len(results) == 2
        assert results[0].component_name == "comp-a"
        assert results[1].component_name == "comp-c"

    @patch("opi.services.oom_watcher.check_pod_health", new_callable=AsyncMock)
    @pytest.mark.asyncio
    async def test_returns_empty_when_all_healthy(self, mock_check):
        mock_check.return_value = PodHealthResult("comp-a")

        results = await check_all_components_health("rig-prd-ns", ["comp-a", "comp-b"])
        assert results == []


# ---------------------------------------------------------------------------
# create_health_check_callback
# ---------------------------------------------------------------------------


def _applied(*component_names: str) -> dict:
    """An application status in which ArgoCD applied these components' Deployments."""
    return {
        "status": {"resources": [{"kind": "Deployment", "name": name, "status": "Synced"} for name in component_names]}
    }


class TestCreateHealthCheckCallback:
    """Tests for the on_progressing callback factory."""

    @patch("opi.services.oom_watcher.check_all_components_health", new_callable=AsyncMock)
    @pytest.mark.asyncio
    async def test_checks_crashloop_before_grace_but_skips_oom(self, mock_check):
        """CrashLoop/ImagePull are checked immediately, OOM waits for grace period."""
        # Return OOM only — should be skipped before grace
        mock_check.return_value = [PodHealthResult("comp-a", oom_detected=True)]
        callback = create_health_check_callback("myproject", "production", "rig-prd-ns", ["comp-a"], grace_seconds=30)

        # Should check but not raise (OOM ignored before grace)
        await callback(10, _applied("comp-a", "comp-b"))
        mock_check.assert_called_once()

    @patch("opi.services.oom_watcher.check_all_components_health", new_callable=AsyncMock)
    @pytest.mark.asyncio
    async def test_raises_crashloop_before_grace(self, mock_check):
        """CrashLoopBackOff should raise immediately, no grace period needed."""
        mock_check.return_value = [
            PodHealthResult("comp-a", crash_loop_detected=True, crash_loop_message="CrashLoopBackOff")
        ]
        callback = create_health_check_callback("myproject", "production", "rig-prd-ns", ["comp-a"], grace_seconds=30)

        with pytest.raises(DeploymentHealthError) as exc_info:
            await callback(10, _applied("comp-a", "comp-b"))

        assert exc_info.value.failures[0].failure_type == "crash_loop"

    @patch("opi.services.oom_watcher.KubectlConnector")
    @patch("opi.services.oom_watcher.check_all_components_health", new_callable=AsyncMock)
    @pytest.mark.asyncio
    async def test_the_captured_logs_name_the_main_container(self, mock_check, mock_kubectl_cls):
        """RC-565: ``get_deployment_logs`` requires a container now. A failure here would be
        swallowed by the except clause around this call and leave ``logs`` empty, so this
        checks the kwarg AND that the lines actually reach the failure."""
        mock_check.return_value = [
            PodHealthResult("comp-a", crash_loop_detected=True, crash_loop_message="CrashLoopBackOff")
        ]
        mock_kubectl = MagicMock()
        mock_kubectl.get_deployment_logs = AsyncMock(return_value=["FATAL out of memory"])
        mock_kubectl_cls.return_value = mock_kubectl

        callback = create_health_check_callback("myproject", "production", "rig-prd-ns", ["comp-a"], grace_seconds=30)

        with pytest.raises(DeploymentHealthError) as exc_info:
            await callback(10, _applied("comp-a", "comp-b"))

        assert exc_info.value.failures[0].logs == ["FATAL out of memory"]
        mock_kubectl.get_deployment_logs.assert_awaited_once_with("comp-a", "rig-prd-ns", container="app", lines=20)

    @patch("opi.services.oom_watcher.check_all_components_health", new_callable=AsyncMock)
    @pytest.mark.asyncio
    async def test_raises_on_oom_after_grace(self, mock_check):
        mock_check.return_value = [PodHealthResult("comp-a", oom_detected=True)]
        callback = create_health_check_callback("myproject", "production", "rig-prd-ns", ["comp-a"], grace_seconds=5)

        # The grace counts from the moment ArgoCD applied the component, which this first
        # poll is what establishes.
        await callback(0, _applied("comp-a"))
        with pytest.raises(DeploymentHealthError) as exc_info:
            await callback(10, _applied("comp-a", "comp-b"))

        assert len(exc_info.value.failures) == 1
        assert exc_info.value.failures[0].failure_type == "oom"
        assert exc_info.value.failures[0].component_name == "comp-a"

    @patch("opi.services.oom_watcher.check_all_components_health", new_callable=AsyncMock)
    @pytest.mark.asyncio
    async def test_an_oom_naming_two_containers_raises_a_failure_for_each(self, mock_check):
        """The application container and a sidecar OOM'd together: both must be reported,
        each with its own container name, so the tune that follows raises both and
        neither hides behind the other."""
        mock_check.return_value = [
            PodHealthResult("comp-a", oom_detected=True, oom_containers=[APPLICATION_CONTAINER_NAME, "waf"])
        ]
        callback = create_health_check_callback("myproject", "production", "rig-prd-ns", ["comp-a"], grace_seconds=5)

        await callback(0, _applied("comp-a"))
        with pytest.raises(DeploymentHealthError) as exc_info:
            await callback(10, _applied("comp-a", "comp-b"))

        oom_failures = [f for f in exc_info.value.failures if f.failure_type == "oom"]
        assert {f.container_name for f in oom_failures} == {APPLICATION_CONTAINER_NAME, "waf"}, (
            f"not every OOM'd container got its own failure: {oom_failures}"
        )

    @patch("opi.services.oom_watcher.check_all_components_health", new_callable=AsyncMock)
    @pytest.mark.asyncio
    async def test_raises_on_crash_loop_after_grace(self, mock_check):
        mock_check.return_value = [
            PodHealthResult("comp-a", crash_loop_detected=True, crash_loop_message="CrashLoopBackOff: back-off")
        ]
        callback = create_health_check_callback("myproject", "production", "rig-prd-ns", ["comp-a"], grace_seconds=5)

        with pytest.raises(DeploymentHealthError) as exc_info:
            await callback(10, _applied("comp-a", "comp-b"))

        assert exc_info.value.failures[0].failure_type == "crash_loop"

    @patch("opi.services.oom_watcher.check_all_components_health", new_callable=AsyncMock)
    @pytest.mark.asyncio
    async def test_raises_on_image_pull_after_grace(self, mock_check):
        mock_check.return_value = [
            PodHealthResult("comp-a", image_pull_error="ImagePullBackOff: Back-off pulling image")
        ]
        callback = create_health_check_callback("myproject", "production", "rig-prd-ns", ["comp-a"], grace_seconds=5)

        with pytest.raises(DeploymentHealthError) as exc_info:
            await callback(10, _applied("comp-a", "comp-b"))

        assert exc_info.value.failures[0].failure_type == "image_pull"

    @patch("opi.services.oom_watcher.check_all_components_health", new_callable=AsyncMock)
    @pytest.mark.asyncio
    async def test_raises_on_unplaceable_replica_with_no_grace_period(self, mock_check):
        """Like crash_loop and image_pull: a replica that cannot start is reported right
        away, not held back for a grace period meant for stale OOM evidence."""
        mock_check.return_value = [
            PodHealthResult("comp-a", unplaceable_replica="FailedCreate: exceeded quota: rig-myproject")
        ]
        callback = create_health_check_callback("myproject", "production", "rig-prd-ns", ["comp-a"], grace_seconds=999)

        with pytest.raises(DeploymentHealthError) as exc_info:
            await callback(10, _applied("comp-a"))

        assert exc_info.value.failures[0].failure_type == "unplaceable_replica"
        assert "exceeded quota" in exc_info.value.failures[0].message

    @patch("opi.services.oom_watcher.check_all_components_health", new_callable=AsyncMock)
    @pytest.mark.asyncio
    async def test_multiple_failure_types_in_one_error(self, mock_check):
        """Different components with different failures should all be in one error."""
        callback = create_health_check_callback(
            "myproject", "production", "rig-prd-ns", ["comp-a", "comp-b"], grace_seconds=5
        )

        # First poll: nothing wrong yet, and the grace starts here for both components.
        mock_check.return_value = []
        await callback(0, _applied("comp-a", "comp-b"))
        mock_check.return_value = [
            PodHealthResult("comp-a", oom_detected=True),
            PodHealthResult("comp-b", image_pull_error="ImagePullBackOff: bad image"),
        ]

        with pytest.raises(DeploymentHealthError) as exc_info:
            await callback(10, _applied("comp-a", "comp-b"))

        failures = exc_info.value.failures
        assert len(failures) == 2
        types = {f.failure_type for f in failures}
        assert types == {"oom", "image_pull"}

    @patch("opi.services.oom_watcher.check_all_components_health", new_callable=AsyncMock)
    @pytest.mark.asyncio
    async def test_oom_with_crashloop_pre_grace_emits_oom_failure(self, mock_check):
        """When OOM and CrashLoopBackOff are co-detected, emit the OOM failure even
        before the grace period. The crash loop proves the lastState.terminated data
        is current, so the grace period's stale-data concern doesn't apply. Without
        this, pods that OOM on boot (tiny memory limit) get reported only as
        CrashLoopBackOff and auto-tune never runs.
        """
        mock_check.return_value = [
            PodHealthResult(
                "comp-a",
                oom_detected=True,
                crash_loop_detected=True,
                crash_loop_message="CrashLoopBackOff: back-off 5m",
            )
        ]
        callback = create_health_check_callback("myproject", "production", "rig-prd-ns", ["comp-a"], grace_seconds=30)

        with pytest.raises(DeploymentHealthError) as exc_info:
            await callback(5, _applied("comp-a", "comp-b"))  # well under grace period

        types = {f.failure_type for f in exc_info.value.failures}
        assert "oom" in types, "OOM must be reported so auto-tune runs"
        assert "crash_loop" in types

    @patch("opi.services.oom_watcher.check_all_components_health", new_callable=AsyncMock)
    @pytest.mark.asyncio
    async def test_no_raise_when_healthy(self, mock_check):
        mock_check.return_value = []
        callback = create_health_check_callback("myproject", "production", "rig-prd-ns", ["comp-a"], grace_seconds=5)

        # Should not raise
        await callback(10, _applied("comp-a", "comp-b"))

    @patch("opi.services.oom_watcher.check_all_components_health", new_callable=AsyncMock)
    @pytest.mark.asyncio
    async def test_checks_every_poll_after_grace(self, mock_check):
        mock_check.return_value = []
        callback = create_health_check_callback("myproject", "production", "rig-prd-ns", ["comp-a"], grace_seconds=5)

        await callback(10, _applied("comp-a", "comp-b"))
        await callback(15, _applied("comp-a", "comp-b"))
        await callback(20, _applied("comp-a", "comp-b"))

        assert mock_check.call_count == 3

    @patch("opi.services.oom_watcher.check_all_components_health", new_callable=AsyncMock)
    @pytest.mark.asyncio
    async def test_stops_after_max_elapsed(self, mock_check):
        mock_check.return_value = []
        callback = create_health_check_callback("myproject", "production", "rig-prd-ns", ["comp-a"], grace_seconds=5)

        await callback(10, _applied("comp-a", "comp-b"))  # check
        await callback(140, _applied("comp-a", "comp-b"))  # > 120s after it was applied, should skip

        mock_check.assert_called_once()

    @patch("opi.services.oom_watcher.check_all_components_health", new_callable=AsyncMock)
    @pytest.mark.asyncio
    async def test_image_pull_still_detected_when_oom_budget_exhausted(self, mock_check):
        """Regression: at the OOM cap the callback must stay non-None and still
        raise on ImagePullBackOff. Previously it returned None, blinding all
        inline detection (production symptom: broken image hung in Progressing).
        """
        from opi.services.oom_watcher import OOM_MAX_TUNE_ATTEMPTS, _oom_tune_attempts

        _oom_tune_attempts["myproject/production"] = OOM_MAX_TUNE_ATTEMPTS
        mock_check.return_value = [
            PodHealthResult("comp-a", image_pull_error="ImagePullBackOff: Back-off pulling image")
        ]

        callback = create_health_check_callback("myproject", "production", "rig-prd-ns", ["comp-a"], grace_seconds=5)
        assert callback is not None

        with pytest.raises(DeploymentHealthError) as exc_info:
            await callback(10, _applied("comp-a", "comp-b"))

        assert exc_info.value.failures[0].failure_type == "image_pull"

    @patch("opi.services.oom_watcher.check_all_components_health", new_callable=AsyncMock)
    @pytest.mark.asyncio
    async def test_crash_loop_still_detected_when_oom_budget_exhausted(self, mock_check):
        """At the OOM cap, CrashLoopBackOff must still raise."""
        from opi.services.oom_watcher import OOM_MAX_TUNE_ATTEMPTS, _oom_tune_attempts

        _oom_tune_attempts["myproject/production"] = OOM_MAX_TUNE_ATTEMPTS
        mock_check.return_value = [
            PodHealthResult("comp-a", crash_loop_detected=True, crash_loop_message="CrashLoopBackOff")
        ]

        callback = create_health_check_callback("myproject", "production", "rig-prd-ns", ["comp-a"], grace_seconds=5)
        assert callback is not None

        with pytest.raises(DeploymentHealthError) as exc_info:
            await callback(10, _applied("comp-a", "comp-b"))

        assert exc_info.value.failures[0].failure_type == "crash_loop"

    @patch("opi.services.oom_watcher.check_all_components_health", new_callable=AsyncMock)
    @pytest.mark.asyncio
    async def test_oom_only_suppressed_when_budget_exhausted(self, mock_check):
        """At the OOM cap, an OOM-only condition does not raise and does not
        increment the counter further (OOM auto-tune is suppressed)."""
        from opi.services.oom_watcher import OOM_MAX_TUNE_ATTEMPTS, _oom_tune_attempts

        _oom_tune_attempts["myproject/production"] = OOM_MAX_TUNE_ATTEMPTS
        mock_check.return_value = [PodHealthResult("comp-a", oom_detected=True)]

        callback = create_health_check_callback("myproject", "production", "rig-prd-ns", ["comp-a"], grace_seconds=0)
        assert callback is not None

        # OOM-only: must not raise now that the budget is spent
        await callback(10, _applied("comp-a", "comp-b"))

        # No OOM increment happened: the counter still sits exactly at the cap. It is
        # no longer popped at creation, so "absent" would hide a reset instead of
        # proving the budget held.
        assert _oom_tune_attempts["myproject/production"] == OOM_MAX_TUNE_ATTEMPTS

    @patch("opi.services.oom_watcher.check_all_components_health", new_callable=AsyncMock)
    @pytest.mark.asyncio
    async def test_image_pull_raises_but_oom_suppressed_in_same_batch(self, mock_check):
        """At the OOM cap, an image-pull failure in the same batch as an OOM
        component still raises — but the error carries only the image_pull
        failure, not the suppressed OOM."""
        from opi.services.oom_watcher import OOM_MAX_TUNE_ATTEMPTS, _oom_tune_attempts

        _oom_tune_attempts["myproject/production"] = OOM_MAX_TUNE_ATTEMPTS
        mock_check.return_value = [
            PodHealthResult("comp-a", oom_detected=True),
            PodHealthResult("comp-b", image_pull_error="ImagePullBackOff: bad image"),
        ]

        callback = create_health_check_callback(
            "myproject", "production", "rig-prd-ns", ["comp-a", "comp-b"], grace_seconds=5
        )
        assert callback is not None

        with pytest.raises(DeploymentHealthError) as exc_info:
            await callback(10, _applied("comp-a", "comp-b"))

        types = {f.failure_type for f in exc_info.value.failures}
        assert types == {"image_pull"}
        # OOM suppressed: no OOM increment, counter still exactly at the cap.
        assert _oom_tune_attempts["myproject/production"] == OOM_MAX_TUNE_ATTEMPTS

    @patch("opi.services.oom_watcher.check_all_components_health", new_callable=AsyncMock)
    @pytest.mark.asyncio
    async def test_oom_cap_bounds_tuning_across_rounds(self, mock_check):
        """The OOM cap bounds auto-tune ACROSS rounds, not within one round.

        Each OOM->tune->refresh round re-creates the callback. The counter carries
        over those rounds (creating a callback no longer clears it), so the cap is
        reached after OOM_MAX_TUNE_ATTEMPTS rounds and stays reached: the OOM raise
        path stops while the callback stays alive for other failure types.
        """
        from opi.services.oom_watcher import OOM_MAX_TUNE_ATTEMPTS, _oom_tune_attempts

        mock_check.return_value = [PodHealthResult("comp-a", oom_detected=True)]

        # First OOM_MAX_TUNE_ATTEMPTS rounds each raise and bump the counter.
        for expected in range(1, OOM_MAX_TUNE_ATTEMPTS + 1):
            callback = create_health_check_callback(
                "myproject", "production", "rig-prd-ns", ["comp-a"], grace_seconds=0
            )
            with pytest.raises(DeploymentHealthError):
                await callback(5, _applied("comp-a", "comp-b"))
            assert _oom_tune_attempts["myproject/production"] == expected

        # Next round: budget exhausted -> OOM no longer raises, no further bump.
        callback = create_health_check_callback("myproject", "production", "rig-prd-ns", ["comp-a"], grace_seconds=0)
        await callback(5, _applied("comp-a", "comp-b"))
        assert _oom_tune_attempts["myproject/production"] == OOM_MAX_TUNE_ATTEMPTS

    @patch("opi.services.oom_watcher.check_all_components_health", new_callable=AsyncMock)
    @pytest.mark.asyncio
    async def test_fresh_deploy_resets_oom_budget(self, mock_check):
        """A genuinely fresh deploy (explicit counter reset) lets a later
        legitimate OOM auto-tune again."""
        from opi.services.oom_watcher import (
            OOM_MAX_TUNE_ATTEMPTS,
            _oom_tune_attempts,
            reset_oom_tune_attempts,
        )

        _oom_tune_attempts["myproject/production"] = OOM_MAX_TUNE_ATTEMPTS
        reset_oom_tune_attempts("myproject", "production")

        mock_check.return_value = [PodHealthResult("comp-a", oom_detected=True)]
        callback = create_health_check_callback("myproject", "production", "rig-prd-ns", ["comp-a"], grace_seconds=0)

        with pytest.raises(DeploymentHealthError) as exc_info:
            await callback(5, _applied("comp-a", "comp-b"))

        assert exc_info.value.failures[0].failure_type == "oom"
        assert _oom_tune_attempts["myproject/production"] == 1

    @patch("opi.services.oom_watcher.check_all_components_health", new_callable=AsyncMock)
    @pytest.mark.asyncio
    async def test_increments_oom_attempt_counter(self, mock_check):
        from opi.services.oom_watcher import _oom_tune_attempts

        mock_check.return_value = [PodHealthResult("comp-a", oom_detected=True)]
        callback = create_health_check_callback("myproject", "production", "rig-prd-ns", ["comp-a"], grace_seconds=0)

        with pytest.raises(DeploymentHealthError):
            await callback(5, _applied("comp-a", "comp-b"))

        assert _oom_tune_attempts["myproject/production"] == 1

    @patch("opi.services.oom_watcher.check_all_components_health", new_callable=AsyncMock)
    @pytest.mark.asyncio
    async def test_crash_loop_does_not_increment_oom_counter(self, mock_check):
        """CrashLoopBackOff should not count as an OOM attempt."""
        from opi.services.oom_watcher import _oom_tune_attempts

        mock_check.return_value = [
            PodHealthResult("comp-a", crash_loop_detected=True, crash_loop_message="CrashLoopBackOff")
        ]
        callback = create_health_check_callback("myproject", "production", "rig-prd-ns", ["comp-a"], grace_seconds=0)

        with pytest.raises(DeploymentHealthError):
            await callback(5, _applied("comp-a", "comp-b"))

        assert "myproject/production" not in _oom_tune_attempts

    @patch("opi.services.oom_watcher.check_all_components_health", new_callable=AsyncMock)
    @pytest.mark.asyncio
    async def test_two_callbacks_share_one_budget(self, mock_check):
        """Two callbacks built for the same deployment share one live budget.

        The production loop builds a callback per sync wait, and several can be alive
        at once (six tasks worked on pr-494 simultaneously). When each carries its own
        snapshot of the counter, every one of them starts at zero and the cap never
        binds. Reading the shared dict on every call is what makes the brake real.
        """
        from opi.services.oom_watcher import OOM_MAX_TUNE_ATTEMPTS, _oom_tune_attempts

        assert OOM_MAX_TUNE_ATTEMPTS == 3, "this test spreads exactly 3 detections over two callbacks"
        mock_check.return_value = [PodHealthResult("comp-a", oom_detected=True)]

        # Both callbacks are built BEFORE anything is detected: with a snapshot both
        # would carry current_attempts=0 for their whole lifetime.
        first = create_health_check_callback("myproject", "production", "rig-prd-ns", ["comp-a"], grace_seconds=0)
        second = create_health_check_callback("myproject", "production", "rig-prd-ns", ["comp-a"], grace_seconds=0)

        for callback in (first, second, first):
            with pytest.raises(DeploymentHealthError):
                await callback(5, _applied("comp-a", "comp-b"))

        assert _oom_tune_attempts["myproject/production"] == OOM_MAX_TUNE_ATTEMPTS

        # The fourth detection, on either callback, must no longer report an OOM.
        await second(5, _applied("comp-a"))
        await first(5, _applied("comp-a"))
        assert _oom_tune_attempts["myproject/production"] == OOM_MAX_TUNE_ATTEMPTS

    @patch("opi.services.oom_watcher.check_all_components_health", new_callable=AsyncMock)
    @pytest.mark.asyncio
    async def test_warns_when_the_brake_closes(self, mock_check, caplog):
        """The exhaustion warning is logged when the brake actually closes.

        It used to be logged while BUILDING the callback. Now that the budget is read
        live, that moment no longer coincides with the brake closing, so the warning
        moved into the callback -- otherwise it would disappear from the logs of
        exactly the deployment that needs manual attention.
        """
        from opi.services.oom_watcher import OOM_MAX_TUNE_ATTEMPTS, _oom_tune_attempts

        mock_check.return_value = [PodHealthResult("comp-a", oom_detected=True)]
        callback = create_health_check_callback("myproject", "production", "rig-prd-ns", ["comp-a"], grace_seconds=0)

        with caplog.at_level(logging.WARNING, logger="opi.services.oom_watcher"):
            for _ in range(OOM_MAX_TUNE_ATTEMPTS):
                with pytest.raises(DeploymentHealthError):
                    await callback(5, _applied("comp-a", "comp-b"))
            assert "max OOM tune attempts" not in caplog.text, "not spent yet, nothing to warn about"

            await callback(5, _applied("comp-a", "comp-b"))
            assert "max OOM tune attempts" in caplog.text
            assert "myproject/production" in caplog.text

        assert _oom_tune_attempts["myproject/production"] == OOM_MAX_TUNE_ATTEMPTS

    def test_creation_does_not_reset_counter(self):
        """Building a callback must NOT clear the budget.

        Creating a callback is no proof of a fresh deploy: the automated refresh a
        tune queues for itself builds one too, so resetting here wiped the brake once
        per escalation round. Only an explicit reset clears the counter.
        """
        from opi.services.oom_watcher import _oom_tune_attempts

        _oom_tune_attempts["myproject/production"] = 2

        create_health_check_callback("myproject", "production", "rig-prd-ns", ["comp-a"], grace_seconds=0)

        assert _oom_tune_attempts["myproject/production"] == 2


# ---------------------------------------------------------------------------
# _run_oom_check
# ---------------------------------------------------------------------------


class TestRunOomCheck:
    """Tests for the internal health check coroutine."""

    @patch("opi.services.oom_watcher._queue_refresh_task", new_callable=AsyncMock)
    @patch("opi.services.deployment_observation.run_after_sync_observation", new_callable=AsyncMock)
    @patch("opi.services.oom_watcher.check_pod_health", new_callable=AsyncMock)
    @patch("opi.services.oom_watcher.get_project_data")
    @patch("opi.services.oom_watcher.get_prefixed_namespace", return_value="rig-prd-myproject")
    @pytest.mark.asyncio
    async def test_no_issues_does_not_tune(self, mock_prefix, mock_get_data, mock_check, mock_tune, mock_queue):
        mock_get_data.return_value = (
            {
                "deployments": [
                    {
                        "name": "production",
                        "namespace": "myproject",
                        "cluster": "local",
                        "components": [{"reference": "api"}],
                    }
                ]
            },
            "myproject.yaml",
        )
        mock_check.return_value = PodHealthResult("production-api")

        await _run_oom_check("myproject", "production", attempt=1, max_attempts=3, delay_seconds=0)

        mock_tune.assert_not_called()
        mock_queue.assert_not_called()

    @patch("opi.services.oom_watcher._queue_refresh_task", new_callable=AsyncMock)
    @patch("opi.services.deployment_observation.run_after_sync_observation", new_callable=AsyncMock)
    @patch("opi.services.oom_watcher.check_pod_health", new_callable=AsyncMock)
    @patch("opi.services.oom_watcher.get_project_data")
    @patch("opi.services.oom_watcher.get_prefixed_namespace", return_value="rig-prd-myproject")
    @pytest.mark.asyncio
    async def test_oom_detected_triggers_tune(self, mock_prefix, mock_get_data, mock_check, mock_tune, mock_queue):
        mock_get_data.return_value = (
            {
                "deployments": [
                    {
                        "name": "production",
                        "namespace": "myproject",
                        "cluster": "local",
                        "components": [{"reference": "api"}],
                    }
                ]
            },
            "myproject.yaml",
        )
        mock_check.return_value = PodHealthResult("production-api", oom_detected=True)
        mock_tune.return_value = MagicMock(requeue_refresh=True, failures=[])

        await _run_oom_check("myproject", "production", attempt=1, max_attempts=3, delay_seconds=0)

        # Routed through the generic after-sync scan with the OOM'd component's health.
        mock_tune.assert_called_once()
        args = mock_tune.call_args.args
        assert args[0] == "myproject"
        assert args[1] == "production"
        assert set(args[2]) == {"api"}
        assert args[2]["api"].oom_detected is True
        mock_queue.assert_called_once_with("myproject", "production")

    @patch("opi.services.oom_watcher._queue_refresh_task", new_callable=AsyncMock)
    @patch("opi.services.oom_watcher.check_pod_health", new_callable=AsyncMock)
    @patch("opi.services.oom_watcher.get_project_data")
    @patch("opi.services.oom_watcher.get_prefixed_namespace", return_value="rig-prd-myproject")
    @pytest.mark.asyncio
    async def test_image_pull_is_reported_and_nothing_is_written(
        self, mock_prefix, mock_get_data, mock_check, mock_queue, caplog
    ):
        """Even "manifest unknown", the most explicit answer a registry gives, writes
        nothing: the pod that is retrying the pull has to stay (RC-243)."""
        mock_get_data.return_value = (
            {
                "deployments": [
                    {
                        "name": "production",
                        "namespace": "myproject",
                        "cluster": "local",
                        "components": [{"reference": "api"}],
                    }
                ]
            },
            "myproject.yaml",
        )
        pull_error = "ImagePullBackOff: Back-off pulling image: ErrImagePull: manifest unknown"
        mock_check.return_value = PodHealthResult("production-api", image_pull_error=pull_error)

        with caplog.at_level(logging.WARNING, logger="opi.services.oom_watcher"):
            await _run_oom_check("myproject", "production", attempt=1, max_attempts=3, delay_seconds=0)

        # No refresh either: a refresh exists to roll out a write, and there is none.
        mock_queue.assert_not_called()
        # The full kubelet message stays in the log -- that is the line the 2026-09-30
        # outage was reconstructed from -- with the class that chose the wording.
        logged = "\n".join(caplog.messages)
        assert pull_error in logged
        assert "absent" in logged
        # And it is NOT the "no issues detected" line: something was wrong.
        assert "no issues detected" not in logged

    @patch("opi.services.oom_watcher._queue_refresh_task", new_callable=AsyncMock)
    @patch("opi.services.oom_watcher.check_pod_health", new_callable=AsyncMock)
    @patch("opi.services.oom_watcher.get_project_data")
    @patch("opi.services.oom_watcher.get_prefixed_namespace", return_value="rig-prd-myproject")
    @pytest.mark.asyncio
    async def test_unreachable_registry_leaves_the_component_alone(
        self, mock_prefix, mock_get_data, mock_check, mock_queue, caplog
    ):
        """The 2026-09-10 mirror outage: the pull never reached a registry that could
        answer, so nothing is known about the image and nothing may be written."""
        mock_get_data.return_value = (
            {
                "deployments": [
                    {
                        "name": "production",
                        "namespace": "myproject",
                        "cluster": "local",
                        "components": [{"reference": "api"}],
                    }
                ]
            },
            "myproject.yaml",
        )
        mock_check.return_value = PodHealthResult(
            "production-api",
            image_pull_error=(
                "ErrImagePull: unable to pull image or OCI artifact: pull image err: pinging "
                'container registry rcr.rijksapps.nl: Get "https://rcr.rijksapps.nl/v2/": EOF'
            ),
        )

        with caplog.at_level(logging.WARNING, logger="opi.services.oom_watcher"):
            await _run_oom_check("myproject", "production", attempt=1, max_attempts=3, delay_seconds=0)

        mock_queue.assert_not_called()
        assert "undiagnosed" in "\n".join(caplog.messages)

    @patch("opi.services.deployment_observation.run_after_sync_observation", new_callable=AsyncMock)
    @patch("opi.services.oom_watcher.check_pod_health", new_callable=AsyncMock)
    @patch("opi.services.oom_watcher.get_project_data")
    @pytest.mark.asyncio
    async def test_project_not_found_graceful(self, mock_get_data, mock_check, mock_tune):
        mock_get_data.side_effect = ValueError("Project not found")

        await _run_oom_check("missing-project", "production", attempt=1, max_attempts=3, delay_seconds=0)

        mock_check.assert_not_called()
        mock_tune.assert_not_called()

    @patch("opi.services.oom_watcher.check_pod_health", new_callable=AsyncMock)
    @patch("opi.services.oom_watcher.get_project_data")
    @patch("opi.services.oom_watcher.get_prefixed_namespace", return_value="rig-prd-myproject")
    @pytest.mark.asyncio
    async def test_disabled_components_skipped(self, mock_prefix, mock_get_data, mock_check):
        mock_get_data.return_value = (
            {
                "deployments": [
                    {
                        "name": "production",
                        "namespace": "myproject",
                        "cluster": "local",
                        "components": [{"reference": "api", "disabled": True, "disabled-reason": "ImagePullBackOff"}],
                    }
                ]
            },
            "myproject.yaml",
        )

        await _run_oom_check("myproject", "production", attempt=1, max_attempts=3, delay_seconds=0)

        mock_check.assert_not_called()


class TestFireAndForgetChain:
    """A committed tune queues its own refresh AND the next check in the chain.

    Both moved into ``apply_oom_tune`` / its caller when the pod watch started sharing
    the remediation. The chain is what carries the fire-and-forget path over rounds, so
    it needs its own hold: nothing else in this file fails when it disappears.
    """

    @staticmethod
    def _project_data():
        return (
            {
                "deployments": [
                    {
                        "name": "production",
                        "namespace": "myproject",
                        "cluster": "local",
                        "components": [{"reference": "api"}],
                    }
                ]
            },
            "myproject.yaml",
        )

    @patch("opi.services.deployment_observation.run_after_sync_observation", new_callable=AsyncMock)
    @patch("opi.services.oom_watcher._queue_refresh_task", new_callable=AsyncMock)
    @patch("opi.services.oom_watcher.check_pod_health", new_callable=AsyncMock)
    @patch("opi.services.oom_watcher.get_project_data")
    @patch("opi.services.oom_watcher.get_prefixed_namespace", return_value="rig-prd-myproject")
    @patch("opi.services.oom_watcher.schedule_oom_check")
    @pytest.mark.asyncio
    async def test_a_committed_tune_queues_a_refresh_and_the_next_check(
        self, mock_schedule, mock_prefix, mock_get_data, mock_check, mock_queue, mock_observe
    ):
        mock_get_data.side_effect = lambda _name: self._project_data()
        mock_check.return_value = PodHealthResult("production-api", oom_detected=True, oom_pod_template_hash="gen-1")
        mock_observe.return_value = MagicMock(requeue_refresh=True, failures=[])

        await _run_oom_check("myproject", "production", attempt=1, max_attempts=3, delay_seconds=0)

        mock_queue.assert_awaited_once_with("myproject", "production")
        mock_schedule.assert_called_once()
        assert mock_schedule.call_args.kwargs["attempt"] == 2
        assert mock_schedule.call_args.kwargs["max_attempts"] == 3

    @patch("opi.services.deployment_observation.run_after_sync_observation", new_callable=AsyncMock)
    @patch("opi.services.oom_watcher._queue_refresh_task", new_callable=AsyncMock)
    @patch("opi.services.oom_watcher.check_pod_health", new_callable=AsyncMock)
    @patch("opi.services.oom_watcher.get_project_data")
    @patch("opi.services.oom_watcher.get_prefixed_namespace", return_value="rig-prd-myproject")
    @patch("opi.services.oom_watcher.schedule_oom_check")
    @pytest.mark.asyncio
    async def test_a_tune_that_commits_nothing_ends_the_chain(
        self, mock_schedule, mock_prefix, mock_get_data, mock_check, mock_queue, mock_observe
    ):
        """No commit means no refresh and no follow-up: the chain ends by itself, which
        is exactly why the fire-and-forget path may charge the budget late."""
        mock_get_data.side_effect = lambda _name: self._project_data()
        mock_check.return_value = PodHealthResult("production-api", oom_detected=True, oom_pod_template_hash="gen-1")
        mock_observe.return_value = MagicMock(requeue_refresh=False, failures=[])

        await _run_oom_check("myproject", "production", attempt=1, max_attempts=3, delay_seconds=0)

        mock_queue.assert_not_awaited()
        mock_schedule.assert_not_called()


# ---------------------------------------------------------------------------
# The shared OOM tune budget across rounds
# ---------------------------------------------------------------------------


class TestOomTuneBudgetAcrossRounds:
    """One budget per deployment, and it survives the refresh a tune queues itself."""

    @staticmethod
    def _project_data():
        return (
            {
                "deployments": [
                    {
                        "name": "production",
                        "namespace": "myproject",
                        "cluster": "local",
                        "components": [{"reference": "api"}],
                    }
                ]
            },
            "myproject.yaml",
        )

    @patch("opi.services.deployment_observation.run_after_sync_observation", new_callable=AsyncMock)
    @patch("opi.services.oom_watcher.check_pod_health", new_callable=AsyncMock)
    @patch("opi.services.oom_watcher.get_project_data")
    @patch("opi.services.oom_watcher.get_prefixed_namespace", return_value="rig-prd-myproject")
    @patch("opi.services.oom_watcher.schedule_oom_check")
    @pytest.mark.asyncio
    async def test_budget_runs_out_over_automated_rounds(
        self, mock_schedule, mock_prefix, mock_get_data, mock_check, mock_observe
    ):
        """Four full OOM -> tune -> automated refresh rounds: only three may tune.

        Each round is what production did: the watcher detects an OOM, the tune
        commits, ``_queue_refresh_task`` queues a refresh carrying
        ``automated_remediation: True``, and the handler for that refresh schedules a
        new check starting at ``attempt=1``. The old code gated on that ``attempt``
        parameter, so every round handed itself a fresh budget and the ladder ran to
        the cluster ceiling. The budget must instead carry over the rounds.
        """
        from opi.services.oom_watcher import OOM_MAX_TUNE_ATTEMPTS, _oom_tune_attempts

        mock_get_data.side_effect = lambda _name: self._project_data()
        mock_observe.return_value = MagicMock(requeue_refresh=True, failures=[])

        task_service = AsyncMock()
        with patch("opi.services.oom_watcher._task_service_ref", task_service):
            for round_number in range(1, OOM_MAX_TUNE_ATTEMPTS + 2):
                # Each round the previous increase DID roll out, so the OOM comes from
                # a new pod generation. Only the budget may stop this loop here.
                mock_check.return_value = PodHealthResult(
                    "production-api", oom_detected=True, oom_pod_template_hash=f"gen-{round_number}"
                )
                # Every round starts a fresh chain at attempt=1, exactly as the
                # refresh handler does.
                await _run_oom_check("myproject", "production", attempt=1, max_attempts=3, delay_seconds=0)

                if round_number <= OOM_MAX_TUNE_ATTEMPTS:
                    assert mock_observe.call_count == round_number, f"round {round_number} must tune"
                    assert _oom_tune_attempts["myproject/production"] == round_number
                    payload = task_service.create_task.call_args.kwargs["payload"]
                    assert payload["automated_remediation"] is True, (
                        "the refresh a tune queues must be marked automated, so the handler "
                        "knows not to clear the budget"
                    )
                else:
                    assert mock_observe.call_count == OOM_MAX_TUNE_ATTEMPTS, (
                        "the round after the budget is spent must not tune"
                    )
                    assert _oom_tune_attempts["myproject/production"] == OOM_MAX_TUNE_ATTEMPTS

    @patch("opi.services.deployment_observation.run_after_sync_observation", new_callable=AsyncMock)
    @patch("opi.services.oom_watcher.check_pod_health", new_callable=AsyncMock)
    @patch("opi.services.oom_watcher.get_project_data")
    @patch("opi.services.oom_watcher.get_prefixed_namespace", return_value="rig-prd-myproject")
    @patch("opi.services.oom_watcher.schedule_oom_check")
    @pytest.mark.asyncio
    async def test_explicit_reset_gives_a_new_budget(
        self, mock_schedule, mock_prefix, mock_get_data, mock_check, mock_observe
    ):
        """A real new deploy resets the budget, so a later genuine OOM tunes again."""
        from opi.services.oom_watcher import OOM_MAX_TUNE_ATTEMPTS, _oom_tune_attempts, reset_oom_tune_attempts

        mock_get_data.side_effect = lambda _name: self._project_data()
        mock_check.return_value = PodHealthResult("production-api", oom_detected=True, oom_pod_template_hash="gen-1")
        mock_observe.return_value = MagicMock(requeue_refresh=True, failures=[])
        _oom_tune_attempts["myproject/production"] = OOM_MAX_TUNE_ATTEMPTS

        task_service = AsyncMock()
        with patch("opi.services.oom_watcher._task_service_ref", task_service):
            await _run_oom_check("myproject", "production", attempt=1, max_attempts=3, delay_seconds=0)
            mock_observe.assert_not_called()

            reset_oom_tune_attempts("myproject", "production")
            await _run_oom_check("myproject", "production", attempt=1, max_attempts=3, delay_seconds=0)

        mock_observe.assert_called_once()
        assert _oom_tune_attempts["myproject/production"] == 1


# ---------------------------------------------------------------------------
# The pod-template-hash lock
# ---------------------------------------------------------------------------


class TestPodGenerationLock:
    """An OOM on the pod generation a previous tune already answered is not new evidence.

    All twelve detections in the incident came from ONE pod
    (``pr-494-api-fb654fcc5-rcf6g``): the health error broke off the ArgoCD sync wait
    before the previous increase had rolled out, so the watcher kept re-reading the
    same unchanged pod. This lock is the net that would have stopped the escalation on
    its own, even without the counter fixes.
    """

    @staticmethod
    def _project_data():
        return (
            {
                "deployments": [
                    {
                        "name": "production",
                        "namespace": "myproject",
                        "cluster": "local",
                        "components": [{"reference": "api"}],
                    }
                ]
            },
            "myproject.yaml",
        )

    async def _two_detections(self, mock_get_data, mock_check, mock_observe, first_hash, second_hash):
        mock_get_data.side_effect = lambda _name: self._project_data()

        # The runner records the generation after its commit, so the fake must too or the
        # filter reads empty.
        async def _observe(project_name, deployment_name, component_health):
            for ref, health in component_health.items():
                record_oom_tune_generation(
                    project_name,
                    deployment_name,
                    generate_unique_name(deployment_name, ref),
                    health.oom_pod_template_hash,
                )
            return MagicMock(requeue_refresh=True, failures=[])

        mock_observe.side_effect = _observe

        task_service = AsyncMock()
        with patch("opi.services.oom_watcher._task_service_ref", task_service):
            for pod_hash in (first_hash, second_hash):
                mock_check.return_value = PodHealthResult(
                    "production-api", oom_detected=True, oom_pod_template_hash=pod_hash
                )
                await _run_oom_check("myproject", "production", attempt=1, max_attempts=3, delay_seconds=0)
        return mock_observe.call_count

    @patch("opi.services.deployment_observation.run_after_sync_observation", new_callable=AsyncMock)
    @patch("opi.services.oom_watcher.check_pod_health", new_callable=AsyncMock)
    @patch("opi.services.oom_watcher.get_project_data")
    @patch("opi.services.oom_watcher.get_prefixed_namespace", return_value="rig-prd-myproject")
    @patch("opi.services.oom_watcher.schedule_oom_check")
    @pytest.mark.asyncio
    async def test_same_generation_tunes_once(self, mock_sched, mock_prefix, mock_get_data, mock_check, mock_observe):
        """Twice the same pod-template-hash: exactly one tune, then wait for the rollout."""
        tunes = await self._two_detections(mock_get_data, mock_check, mock_observe, "fb654fcc5", "fb654fcc5")
        assert tunes == 1

    @patch("opi.services.deployment_observation.run_after_sync_observation", new_callable=AsyncMock)
    @patch("opi.services.oom_watcher.check_pod_health", new_callable=AsyncMock)
    @patch("opi.services.oom_watcher.get_project_data")
    @patch("opi.services.oom_watcher.get_prefixed_namespace", return_value="rig-prd-myproject")
    @patch("opi.services.oom_watcher.schedule_oom_check")
    @pytest.mark.asyncio
    async def test_new_generation_tunes_again(self, mock_sched, mock_prefix, mock_get_data, mock_check, mock_observe):
        """A changed hash means the increase rolled out and still OOMs: tune again."""
        tunes = await self._two_detections(mock_get_data, mock_check, mock_observe, "fb654fcc5", "7d9c1a2b4")
        assert tunes == 2

    @patch("opi.services.deployment_observation.run_after_sync_observation", new_callable=AsyncMock)
    @patch("opi.services.oom_watcher.check_pod_health", new_callable=AsyncMock)
    @patch("opi.services.oom_watcher.get_project_data")
    @patch("opi.services.oom_watcher.get_prefixed_namespace", return_value="rig-prd-myproject")
    @patch("opi.services.oom_watcher.schedule_oom_check")
    @pytest.mark.asyncio
    async def test_unknown_hash_does_not_block(self, mock_sched, mock_prefix, mock_get_data, mock_check, mock_observe):
        """A hash that cannot be determined must NOT block the tune.

        Deliberate choice: blocking on an unknown hash would silence the auto-tune the
        moment kubectl hiccups, which is worse than one tune too many.
        """
        tunes = await self._two_detections(mock_get_data, mock_check, mock_observe, None, None)
        assert tunes == 2

    @patch("opi.services.oom_watcher.check_all_components_health", new_callable=AsyncMock)
    @pytest.mark.asyncio
    async def test_inline_path_uses_the_same_lock(self, mock_check):
        """The inline callback observes the same rule, and hands the generation along.

        It does not record: the tune happens in the after-sync hook this failure lands
        in, and the runner records the generation after its commit. So the generation has
        to travel on the failure, or the hook cannot tell this evidence from the next pod's.
        """
        mock_check.return_value = [PodHealthResult("comp-a", oom_detected=True, oom_pod_template_hash="fb654fcc5")]
        callback = create_health_check_callback("myproject", "production", "rig-prd-ns", ["comp-a"], grace_seconds=0)

        with pytest.raises(DeploymentHealthError) as exc_info:
            await callback(5, _applied("comp-a", "comp-b"))
        assert exc_info.value.failures[0].failure_type == "oom"
        assert exc_info.value.failures[0].pod_template_hash == "fb654fcc5"

        # Once the hook has answered that generation, the callback stops reporting it.
        record_oom_tune_generation("myproject", "production", "comp-a", "fb654fcc5")
        await callback(10, _applied("comp-a", "comp-b"))

    def test_the_failure_translates_into_the_hook_input(self):
        """Keyed by reference, with the generation still attached.

        This mapping is the whole inline path: ``project_manager`` hands these to the
        after-sync hook, and the hook brakes on the generation. Dropping it here was
        the silent half of the escalation, because an unknown generation tunes.
        """
        health = component_health_from_oom_failures(
            [
                ComponentFailure(
                    component_name="pr-103-frontend",
                    failure_type="oom",
                    message="OOM kill detected",
                    component_reference="frontend",
                    pod_template_hash="6694c99686",
                ),
                ComponentFailure(
                    component_name="pr-103-api",
                    failure_type="oom",
                    message="OOM kill detected",
                    component_reference="api",
                ),
            ]
        )

        assert health["frontend"].oom_pod_template_hash == "6694c99686"
        assert health["api"].oom_pod_template_hash is None, "an unknown generation stays unknown"

    @patch("opi.services.deployment_observation.run_after_sync_observation", new_callable=AsyncMock)
    @pytest.mark.asyncio
    async def test_the_watcher_path_hands_the_generation_to_the_hook(self, mock_observe):
        """The background paths feed the same brake, keyed per component."""
        mock_observe.return_value = MagicMock(requeue_refresh=False, failures=[])

        await apply_oom_tune(
            "myproject",
            "production",
            ["api", "web"],
            {
                generate_unique_name("production", "api"): "fb654fcc5",
                generate_unique_name("production", "web"): None,
            },
            source="test",
        )

        health = mock_observe.call_args.args[2]
        assert health["api"].oom_pod_template_hash == "fb654fcc5"
        assert health["web"].oom_pod_template_hash is None

    @patch("opi.services.oom_watcher.KubectlConnector")
    @pytest.mark.asyncio
    async def test_check_pod_health_reports_the_generation(self, mock_kubectl_cls):
        """The hash comes off the pod the OOM was actually observed on."""
        mock_kubectl = MagicMock()
        mock_kubectl_cls.return_value = mock_kubectl
        mock_kubectl_cls.is_connected = True
        oom_pod = {
            "metadata": {
                "name": "prod-api-fb654fcc5-rcf6g",
                "labels": {"app": "prod-api", "pod-template-hash": "fb654fcc5"},
            },
            "status": {
                "containerStatuses": [
                    {"name": "app", "lastState": {"terminated": {"reason": "OOMKilled", "exitCode": 137}}, "state": {}}
                ]
            },
        }
        mock_kubectl.run_command = _kubectl_returning(
            pods=[oom_pod], replicasets=[_replicaset(pod_template_hash="fb654fcc5", revision="3")]
        )

        result = await check_pod_health("rig-prd-ns", "prod-api")

        assert result.oom_detected is True
        assert result.oom_pod_template_hash == "fb654fcc5"


# ---------------------------------------------------------------------------
# schedule_oom_check
# ---------------------------------------------------------------------------


class TestScheduleOomCheck:
    """Tests for the public schedule_oom_check function."""

    @patch("opi.services.oom_watcher.settings")
    def test_disabled_returns_none(self, mock_settings):
        mock_settings.OOM_WATCHER_ENABLED = False

        result = schedule_oom_check("myproject", "production")
        assert result is None

    @patch("opi.services.oom_watcher.settings")
    def test_max_attempts_exceeded_returns_none(self, mock_settings):
        mock_settings.OOM_WATCHER_ENABLED = True
        mock_settings.OOM_WATCHER_DELAY_SECONDS = 10
        mock_settings.OOM_WATCHER_MAX_ATTEMPTS = 3

        result = schedule_oom_check("myproject", "production", attempt=4)
        assert result is None

    @patch("opi.services.oom_watcher.settings")
    @pytest.mark.asyncio
    async def test_schedules_task(self, mock_settings):
        mock_settings.OOM_WATCHER_ENABLED = True
        mock_settings.OOM_WATCHER_DELAY_SECONDS = 0
        mock_settings.OOM_WATCHER_MAX_ATTEMPTS = 3

        with patch("opi.services.oom_watcher._run_oom_check", new_callable=AsyncMock) as mock_run:
            task = schedule_oom_check("myproject", "production", delay_seconds=0, attempt=1)
            assert task is not None
            assert isinstance(task, asyncio.Task)

            await task

            mock_run.assert_called_once_with("myproject", "production", 1, 3, 0)


# ---------------------------------------------------------------------------
# DeploymentHealthError
# ---------------------------------------------------------------------------


class TestDeploymentHealthError:
    """Tests for the unified error type."""

    def test_contains_failures(self):
        failures = [
            ComponentFailure("comp-a", "oom", "OOM kill detected"),
            ComponentFailure("comp-b", "crash_loop", "CrashLoopBackOff"),
        ]
        error = DeploymentHealthError(failures, "rig-prd-ns")

        assert len(error.failures) == 2
        assert error.namespace == "rig-prd-ns"
        assert "comp-a: oom" in str(error)
        assert "comp-b: crash_loop" in str(error)


# ---------------------------------------------------------------------------
# _queue_refresh_task
# ---------------------------------------------------------------------------


class TestQueueRefreshTask:
    """Tests for the task queue helper."""

    @pytest.mark.asyncio
    async def test_queues_task_when_service_available(self):
        mock_service = AsyncMock()
        with patch("opi.services.oom_watcher._task_service_ref", mock_service):
            await _queue_refresh_task("myproject", "production")

        mock_service.create_task.assert_called_once()
        call_kwargs = mock_service.create_task.call_args
        assert call_kwargs.kwargs["task_type"] == "refresh_deployment"
        assert call_kwargs.kwargs["project_name"] == "myproject"
        assert call_kwargs.kwargs["deployment_name"] == "production"

    @pytest.mark.asyncio
    async def test_logs_warning_when_service_unavailable(self):
        with patch("opi.services.oom_watcher._task_service_ref", None):
            # Should not raise
            await _queue_refresh_task("myproject", "production")


# ---------------------------------------------------------------------------
# _run_oom_check — tune failure error path
# ---------------------------------------------------------------------------


class TestRunOomCheckTuneFailure:
    """Tests for error handling when tune_deployment_resources raises."""

    @patch("opi.services.oom_watcher._queue_refresh_task", new_callable=AsyncMock)
    @patch("opi.services.deployment_observation.run_after_sync_observation", new_callable=AsyncMock)
    @patch("opi.services.oom_watcher.check_pod_health", new_callable=AsyncMock)
    @patch("opi.services.oom_watcher.get_project_data")
    @patch("opi.services.oom_watcher.get_prefixed_namespace", return_value="rig-prd-myproject")
    @pytest.mark.asyncio
    async def test_tune_failure_does_not_crash(self, mock_prefix, mock_get_data, mock_check, mock_tune, mock_queue):
        """When tune raises an exception, the watcher should not crash."""
        mock_get_data.return_value = (
            {
                "deployments": [
                    {
                        "name": "production",
                        "namespace": "myproject",
                        "cluster": "local",
                        "components": [{"reference": "api"}],
                    }
                ]
            },
            "myproject.yaml",
        )
        mock_check.return_value = PodHealthResult("production-api", oom_detected=True)
        mock_tune.side_effect = RuntimeError("Metrics unavailable")

        # Should not raise
        await _run_oom_check("myproject", "production", attempt=1, max_attempts=3, delay_seconds=0)

        mock_queue.assert_not_called()


# ---------------------------------------------------------------------------
# _describe_pod_waiting: plain-language "what are we waiting on" reasons
# ---------------------------------------------------------------------------


def _pod(*, phase="Running", conditions=None, container_statuses=None) -> dict:
    return {
        "status": {
            "phase": phase,
            "conditions": conditions or [],
            "containerStatuses": container_statuses or [],
        }
    }


class TestDescribePodWaiting:
    def test_unschedulable_pending_pod(self):
        pod = _pod(
            phase="Pending",
            conditions=[{"type": "PodScheduled", "status": "False", "message": "Insufficient memory"}],
        )
        reason = _describe_pod_waiting(pod)
        assert reason is not None
        assert "kan niet worden ingepland" in reason
        assert "Insufficient memory" in reason

    def test_image_pull_keeps_the_reason_but_drops_the_registry_message(self):
        """Dit heette "passes_raw_reason_and_message" en borgde de vorige keuze: de rauwe
        kubelet-message erachteraan. Op productie is die message 762 tekens, met dezelfde
        fout er twee keer in, en dit is de TITEL van een regel in de voortgangslijst. De
        Kubernetes-reason blijft staan (daar kun je op zoeken), de message niet: welk image
        het is en wat eraan te doen valt staat in component_failures."""
        pod = _pod(
            container_statuses=[
                {"name": "app", "state": {"waiting": {"reason": "ImagePullBackOff", "message": "not found"}}}
            ]
        )
        reason = _describe_pod_waiting(pod)
        assert reason is not None
        assert "image ophalen mislukt" in reason
        assert "ImagePullBackOff" in reason
        assert "not found" not in reason

    def test_crash_loop(self):
        pod = _pod(
            container_statuses=[
                {"name": "app", "state": {"waiting": {"reason": "CrashLoopBackOff", "message": "back-off 5m"}}}
            ]
        )
        reason = _describe_pod_waiting(pod)
        assert reason is not None
        assert "blijft herstarten" in reason

    def test_container_creating(self):
        pod = _pod(container_statuses=[{"name": "app", "state": {"waiting": {"reason": "ContainerCreating"}}}])
        assert _describe_pod_waiting(pod) == "container wordt aangemaakt"

    def test_unknown_waiting_reason_is_passed_through(self):
        pod = _pod(
            container_statuses=[
                {
                    "name": "app",
                    "state": {"waiting": {"reason": "CreateContainerConfigError", "message": "secret missing"}},
                }
            ]
        )
        reason = _describe_pod_waiting(pod)
        assert reason == "CreateContainerConfigError: secret missing"

    def test_running_but_not_ready(self):
        pod = _pod(container_statuses=[{"name": "app", "ready": False, "state": {"running": {}}}])
        reason = _describe_pod_waiting(pod)
        assert reason is not None
        assert "readiness-check" in reason

    def test_no_container_statuses_yet(self):
        pod = _pod(container_statuses=[])
        assert _describe_pod_waiting(pod) == "bezig met opstarten"

    def test_ready_pod_returns_none(self):
        pod = _pod(container_statuses=[{"name": "app", "ready": True, "state": {"running": {}}}])
        assert _describe_pod_waiting(pod) is None
