"""A sync that failed on the current revision is re-synced by OPI, not by a human.

ArgoCD stops auto-syncing after a failed sync attempt until the render changes, and the
``retry`` in our Application template is spent by then. The case that proved it: a wake
whose application took 35 minutes to become Ready, so the controller broke the sync off on
its ``--sync-timeout``. The prune of the waker sits in the ``PruneLast`` phase, which never
ran, and the deployment stayed on a failed sync until someone synced it by hand.
"""

from __future__ import annotations

import ast
import inspect
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest
from opi import server
from opi.connectors.argo import ArgoConnector
from opi.core.metrics import resync_after_failed_sync_total
from opi.services.argocd_resync import (
    FIRST_BACKOFF_SECONDS,
    MAX_BACKOFF_SECONDS,
    MAX_RESYNCS_PER_TICK,
    OPI_SOURCE_PLUGIN_NAME,
    FailedSync,
    ResyncBackoff,
    is_opi_rendered_application,
    read_failed_sync,
    resync_after_failed_sync,
)

NOW = datetime(2026, 12, 12, 10, 0, tzinfo=UTC)


def _application(
    *,
    phase: str = "Failed",
    result_revision: str = "abc",
    sync_revision: str = "abc",
    operation: bool = False,
    automated_prune: bool = True,
) -> dict[str, Any]:
    application: dict[str, Any] = {
        "metadata": {"name": "proj-pr-1", "labels": {"project": "proj"}},
        "spec": {
            "source": {"plugin": {"name": OPI_SOURCE_PLUGIN_NAME}},
            "syncPolicy": {"automated": {"prune": automated_prune, "selfHeal": True, "allowEmpty": False}},
        },
        "status": {
            "resources": [{"kind": "Deployment", "name": "web"}],
            "sync": {"revision": sync_revision, "status": "OutOfSync"},
            "operationState": {
                "phase": phase,
                "message": "Operation terminated, triggered by controller sync timeout",
                "syncResult": {"revision": result_revision},
            },
        },
    }
    if operation:
        application["operation"] = {"sync": {}}
    return application


def _platform_application() -> dict[str, Any]:
    """A platform Application, as the overlays in bootstrap/rig-system render it."""
    application = _application()
    application["metadata"] = {"name": "production-infrastructure"}
    application["spec"]["source"]["plugin"]["name"] = "kustomize-sops-platform-v1.0"
    application["spec"]["project"] = "zad-platform"
    return application


class TestWhichApplicationsAreOpis:
    def test_the_rendered_application_is(self) -> None:
        assert is_opi_rendered_application(_application())

    def test_a_platform_application_is_not(self) -> None:
        assert not is_opi_rendered_application(_platform_application())

    def test_the_project_label_alone_is_not_enough(self) -> None:
        application = _application()
        application["spec"]["source"]["plugin"]["name"] = "kustomize-sops-platform-v1.0"
        assert not is_opi_rendered_application(application)

    def test_the_plugin_alone_is_not_enough(self) -> None:
        application = _application()
        application["metadata"]["labels"] = {}
        assert not is_opi_rendered_application(application)

    def test_an_empty_payload_is_not(self) -> None:
        assert not is_opi_rendered_application(None)
        assert not is_opi_rendered_application({})


class TestASyncThatWouldWipeOutEverything:
    def test_it_is_not_recoverable_while_allow_empty_is_off(self) -> None:
        application = _application()
        application["status"]["resources"] = [{"kind": "Deployment", "requiresPruning": True}]
        assert read_failed_sync(application) is None

    def test_one_resource_that_stays_makes_it_recoverable(self) -> None:
        application = _application()
        application["status"]["resources"] = [
            {"kind": "Deployment", "requiresPruning": True},
            {"kind": "Service"},
        ]
        assert read_failed_sync(application) is not None

    def test_without_prune_the_render_cannot_wipe_anything(self) -> None:
        application = _application(automated_prune=False)
        application["status"]["resources"] = [{"kind": "Deployment", "requiresPruning": True}]
        assert read_failed_sync(application) is not None

    def test_allow_empty_leaves_the_choice_to_argocd(self) -> None:
        application = _application()
        application["spec"]["syncPolicy"]["automated"]["allowEmpty"] = True
        application["status"]["resources"] = [{"kind": "Deployment", "requiresPruning": True}]
        assert read_failed_sync(application) is not None

    def test_an_application_without_compared_resources_is_recoverable(self) -> None:
        application = _application()
        application["status"].pop("resources")
        assert read_failed_sync(application) is not None


class TestWhatCountsAsRecoverable:
    def test_a_failed_sync_on_the_current_revision(self) -> None:
        failed = read_failed_sync(_application())

        assert failed == FailedSync(
            revision="abc", message="Operation terminated, triggered by controller sync timeout", prune=True
        )

    def test_an_error_counts_too(self) -> None:
        assert read_failed_sync(_application(phase="Error")) is not None

    def test_a_succeeded_sync_is_nothing_to_repair(self) -> None:
        assert read_failed_sync(_application(phase="Succeeded")) is None

    def test_a_running_sync_is_left_alone(self) -> None:
        assert read_failed_sync(_application(phase="Running")) is None

    def test_an_attached_operation_is_left_alone(self) -> None:
        """``.operation`` still on the Application means the controller has one in hand; a
        second sync would fight it."""
        assert read_failed_sync(_application(operation=True)) is None

    def test_a_failure_on_an_older_revision_is_not_repeated(self) -> None:
        """Git has moved on, so the render that failed is not the render that counts."""
        assert read_failed_sync(_application(result_revision="old", sync_revision="abc")) is None

    def test_without_a_revision_there_is_nothing_to_sync_to(self) -> None:
        assert read_failed_sync(_application(sync_revision="")) is None

    def test_the_sync_policy_decides_whether_the_recovery_prunes(self) -> None:
        assert read_failed_sync(_application(automated_prune=False)).prune is False  # type: ignore[union-attr]
        assert read_failed_sync(_application()).prune is True  # type: ignore[union-attr]

    def test_without_auto_sync_opi_leaves_the_application_alone(self) -> None:
        """Auto-sync would not have synced this revision either, so a recovery sync would
        overrule whoever switched it off."""
        application = _application()
        application["spec"]["syncPolicy"] = {}
        assert read_failed_sync(application) is None

    def test_an_empty_application(self) -> None:
        assert read_failed_sync(None) is None
        assert read_failed_sync({}) is None


class TestTheRecoverySync:
    @pytest.mark.asyncio
    async def test_it_notes_the_attempt_so_the_next_one_waits(self) -> None:
        connector = AsyncMock()
        connector.sync_application.return_value = True
        backoff = ResyncBackoff()
        failed = FailedSync(revision="abc", message=None, prune=True)

        await resync_after_failed_sync(connector, "proj-pr-1", failed, backoff)

        assert not backoff.due("proj-pr-1", "abc")
        assert backoff.recovery_note("proj-pr-1") is not None

    @pytest.mark.asyncio
    async def test_it_prunes_like_auto_sync_would(self) -> None:
        connector = AsyncMock()
        connector.sync_application.return_value = True

        assert await resync_after_failed_sync(
            connector, "proj-pr-1", FailedSync(revision="abc", message=None, prune=True), ResyncBackoff()
        )

        connector.sync_application.assert_awaited_once_with("proj-pr-1", prune=True)

    @pytest.mark.asyncio
    async def test_the_body_names_no_revision(self) -> None:
        """ArgoCD answers 400 "Cannot sync to <sha>: auto-sync currently set to <branch>" for
        a sync to an explicit revision while auto-sync is on, which is every ZAD Application."""
        connector = ArgoConnector(server_host="argocd-server", token="t")
        sent: dict[str, Any] = {}

        async def record(method: str, url: str, json_data: Any = None, *args: Any, **kwargs: Any) -> tuple[int, str]:
            sent["body"] = json_data
            return 200, "{}"

        connector._make_authenticated_request = record  # type: ignore[method-assign]

        assert await connector.sync_application("proj-pr-1", prune=True)
        assert sent["body"] == {"prune": True}

    @pytest.mark.asyncio
    async def test_it_never_prunes_more_than_the_sync_policy_does(self) -> None:
        """Without ``automated.prune`` ArgoCD leaves what git dropped standing, and a
        recovery sync that pruned anyway would delete what nobody asked it to."""
        connector = AsyncMock()
        connector.sync_application.return_value = True

        await resync_after_failed_sync(
            connector, "infra", FailedSync(revision="abc", message=None, prune=False), ResyncBackoff()
        )

        connector.sync_application.assert_awaited_once_with("infra", prune=False)

    @pytest.mark.asyncio
    async def test_a_refused_sync_is_reported(self) -> None:
        connector = AsyncMock()
        connector.sync_application.return_value = False

        assert not await resync_after_failed_sync(
            connector, "proj-pr-1", FailedSync(revision="abc", message=None, prune=True), ResyncBackoff()
        )

    @pytest.mark.asyncio
    async def test_an_accepted_sync_counts_on_the_metric(self) -> None:
        before = resync_after_failed_sync_total.labels("accepted")._value.get()
        connector = AsyncMock()
        connector.sync_application.return_value = True

        await resync_after_failed_sync(
            connector, "proj-pr-1", FailedSync(revision="abc", message=None, prune=True), ResyncBackoff()
        )

        assert resync_after_failed_sync_total.labels("accepted")._value.get() == before + 1

    @pytest.mark.asyncio
    async def test_a_rejected_sync_counts_on_its_own_outcome(self) -> None:
        before = resync_after_failed_sync_total.labels("rejected")._value.get()
        connector = AsyncMock()
        connector.sync_application.return_value = False

        await resync_after_failed_sync(
            connector, "proj-pr-1", FailedSync(revision="abc", message=None, prune=True), ResyncBackoff()
        )

        assert resync_after_failed_sync_total.labels("rejected")._value.get() == before + 1


class TestTheBackoff:
    def test_the_first_attempt_goes_immediately(self) -> None:
        assert ResyncBackoff().due("app", "abc", now=NOW)

    def test_the_delay_doubles_up_to_the_ceiling(self) -> None:
        backoff = ResyncBackoff()
        delays = []
        now = NOW
        for _ in range(10):
            backoff.record_attempt("app", "abc", now=now)
            delay = 0
            while not backoff.due("app", "abc", now=now + timedelta(seconds=delay)):
                delay += 60
            delays.append(delay)
            now += timedelta(seconds=delay)

        assert delays[:6] == [60, 120, 240, 480, 960, 1800]
        assert delays[6:] == [MAX_BACKOFF_SECONDS] * 4
        assert delays[0] == FIRST_BACKOFF_SECONDS

    def test_an_attempt_is_not_due_before_its_moment(self) -> None:
        backoff = ResyncBackoff()
        backoff.record_attempt("app", "abc", now=NOW)

        assert not backoff.due("app", "abc", now=NOW + timedelta(seconds=59))
        assert backoff.due("app", "abc", now=NOW + timedelta(seconds=60))

    def test_a_new_revision_resets_the_counter(self) -> None:
        backoff = ResyncBackoff()
        for _ in range(5):
            backoff.record_attempt("app", "abc", now=NOW)

        assert backoff.due("app", "def", now=NOW)
        backoff.record_attempt("app", "def", now=NOW)
        assert backoff.due("app", "def", now=NOW + timedelta(seconds=FIRST_BACKOFF_SECONDS))

    def test_an_application_that_is_no_longer_failing_is_forgotten(self) -> None:
        backoff = ResyncBackoff()
        backoff.record_attempt("app", "abc", now=NOW)
        backoff.record_attempt("other", "abc", now=NOW)

        backoff.forget_all_except({"other"})

        assert backoff.due("app", "abc", now=NOW)
        assert backoff.recovery_note("app") is None
        assert backoff.recovery_note("other") is not None

    def test_the_note_names_the_attempt_and_the_next_moment(self) -> None:
        backoff = ResyncBackoff()
        backoff.record_attempt("app", "abc", now=NOW)

        note = backoff.recovery_note("app")

        assert note is not None
        assert "1 keer" in note
        local = (NOW + timedelta(seconds=FIRST_BACKOFF_SECONDS)).astimezone(ZoneInfo("Europe/Amsterdam"))
        assert local.strftime("%H:%M") in note


class TestTheReconciler:
    """The background round, so recovery does not depend on someone pressing refresh."""

    @staticmethod
    def _reconciler(monkeypatch, applications: list[dict[str, Any]]) -> tuple[Any, AsyncMock]:
        from opi.runtime.periodic import failed_sync_reconciler as module

        kubectl = AsyncMock()
        kubectl.list_argocd_applications.return_value = applications
        monkeypatch.setattr(module, "create_kubectl_connector", lambda: kubectl)

        connector = AsyncMock()
        connector.login.return_value = True
        connector.sync_application.return_value = True
        monkeypatch.setattr(module, "create_argo_connector", lambda: connector)

        reconciler = module.FailedSyncReconciler()
        reconciler._backoff = ResyncBackoff()
        return reconciler, connector

    @pytest.mark.asyncio
    async def test_it_syncs_only_what_failed_on_the_current_revision(self, monkeypatch) -> None:
        healthy = _application(phase="Succeeded")
        healthy["metadata"]["name"] = "healthy"
        stale = _application(result_revision="old")
        stale["metadata"]["name"] = "stale"
        reconciler, connector = self._reconciler(monkeypatch, [healthy, stale, _application()])

        await reconciler.tick()

        connector.sync_application.assert_awaited_once_with("proj-pr-1", prune=True)

    @pytest.mark.asyncio
    async def test_a_platform_application_is_left_alone(self, monkeypatch) -> None:
        """Their render comes from RIG-Cluster.git, not from OPI, so the brake ArgoCD put on
        them is not OPI's to lift."""
        reconciler, connector = self._reconciler(monkeypatch, [_platform_application()])

        await reconciler.tick()

        connector.sync_application.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_nothing_failing_means_no_login_at_all(self, monkeypatch) -> None:
        reconciler, connector = self._reconciler(monkeypatch, [_application(phase="Succeeded")])

        await reconciler.tick()

        connector.login.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_second_round_waits_for_the_backoff(self, monkeypatch) -> None:
        reconciler, connector = self._reconciler(monkeypatch, [_application()])

        await reconciler.tick()
        await reconciler.tick()

        assert connector.sync_application.await_count == 1

    @pytest.mark.asyncio
    async def test_one_round_syncs_at_most_the_maximum(self, monkeypatch) -> None:
        applications = []
        for index in range(MAX_RESYNCS_PER_TICK + 3):
            application = _application()
            application["metadata"]["name"] = f"app-{index}"
            applications.append(application)
        reconciler, connector = self._reconciler(monkeypatch, applications)

        await reconciler.tick()

        assert connector.sync_application.await_count == MAX_RESYNCS_PER_TICK

    @pytest.mark.asyncio
    async def test_an_unreachable_cluster_skips_the_round(self, monkeypatch) -> None:
        """A kubectl that fell over says nothing about the Applications; reading again next
        round beats a stack trace every minute."""
        from opi.connectors.kubectl import KubectlConnectionError
        from opi.runtime.periodic import failed_sync_reconciler as module

        reconciler, connector = self._reconciler(monkeypatch, [_application()])
        kubectl = module.create_kubectl_connector()
        kubectl.list_argocd_applications.side_effect = KubectlConnectionError("refused")

        await reconciler.tick()

        connector.sync_application.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_an_unreachable_cluster_keeps_the_backoff(self, monkeypatch) -> None:
        """Not read is not the same as nothing failing: dropping the state here would start
        the ladder over at a minute on every failed read."""
        from opi.connectors.kubectl import KubectlConnectionError
        from opi.runtime.periodic import failed_sync_reconciler as module

        reconciler, _ = self._reconciler(monkeypatch, [_application()])
        reconciler._backoff.record_attempt("proj-pr-1", "abc", now=NOW)
        kubectl = module.create_kubectl_connector()
        kubectl.list_argocd_applications.side_effect = KubectlConnectionError("refused")

        await reconciler.tick()

        assert not reconciler._backoff.due("proj-pr-1", "abc", now=NOW)

    @pytest.mark.asyncio
    async def test_a_failed_read_without_a_raise_keeps_the_backoff(self, monkeypatch) -> None:
        """The other door: a kubectl timeout, any other non-zero exit and unparseable JSON
        return instead of raising. Read as 'nothing fails', every ladder would restart at a
        minute after each failed read, so the backoff would be a minute forever."""
        from opi.runtime.periodic import failed_sync_reconciler as module

        reconciler, connector = self._reconciler(monkeypatch, [_application()])
        reconciler._backoff.record_attempt("proj-pr-1", "abc", now=NOW)
        kubectl = module.create_kubectl_connector()
        kubectl.list_argocd_applications.return_value = None

        await reconciler.tick()

        assert not reconciler._backoff.due("proj-pr-1", "abc", now=NOW)
        connector.sync_application.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_cluster_without_applications_clears_the_backoff(self, monkeypatch) -> None:
        """An empty list is a measurement now, so the state of apps that are gone goes too."""
        reconciler, _ = self._reconciler(monkeypatch, [])
        reconciler._backoff.record_attempt("proj-pr-1", "abc", now=NOW)

        await reconciler.tick()

        assert reconciler._backoff.recovery_note("proj-pr-1") is None

    @pytest.mark.asyncio
    async def test_without_a_login_nothing_is_synced(self, monkeypatch) -> None:
        reconciler, connector = self._reconciler(monkeypatch, [_application()])
        connector.login.return_value = False

        await reconciler.tick()

        connector.sync_application.assert_not_awaited()


class TestTheSettingGatesTheBackgroundTask:
    def test_switching_it_off_keeps_the_reconciler_from_starting(self) -> None:
        """Switched off means it does nothing: the reconciler itself never reads the
        setting, so the kill switch only works if ``lifespan`` never constructs it."""
        tree = ast.parse(inspect.getsource(server))
        lifespan = next(
            node for node in ast.walk(tree) if isinstance(node, ast.AsyncFunctionDef) and node.name == "lifespan"
        )
        gates = [
            node
            for node in ast.walk(lifespan)
            if isinstance(node, ast.If)
            and any(
                isinstance(sub, ast.Attribute) and sub.attr == "ARGOCD_RESYNC_AFTER_FAILED_SYNC"
                for sub in ast.walk(node.test)
            )
        ]
        assert gates, "lifespan no longer guards on settings.ARGOCD_RESYNC_AFTER_FAILED_SYNC"

        starts = [
            call
            for gate in gates
            for call in ast.walk(gate)
            if isinstance(call, ast.Call) and isinstance(call.func, ast.Name) and call.func.id == "FailedSyncReconciler"
        ]
        assert starts, "FailedSyncReconciler() is constructed outside the setting's guard"
