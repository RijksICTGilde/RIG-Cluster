"""Tests for ArgoManager.wait_for_application_synced and ArgoConnector.refresh_application."""

import json
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import pytest
from opi.connectors.argo import ArgoConnector
from opi.manager.argo_manager import ApplicationGoneError, ApplicationNotReadyError, ArgoManager

#: De wacht-lus telt de verstreken tijd op de wandklok, dus een budget van seconden kost
#: ook echt seconden. Tests die de time-out moeten halen krijgen een kort budget en een
#: echte pauze; een gemockte sleep zou er een hete lus van maken.
_KORT_BUDGET = 0.3
_KORTE_POLL = 0.01


def _make_status(
    sync: str,
    health: str,
    operation_phase: str | None = None,
    operation_message: str = "",
    reconciled_at: str | None = None,
) -> dict:
    """Build a minimal ArgoCD application status dict."""
    status: dict = {
        "status": {
            "sync": {"status": sync},
            "health": {"status": health},
        }
    }
    if operation_phase:
        status["status"]["operationState"] = {
            "phase": operation_phase,
            "message": operation_message,
        }
    if reconciled_at:
        status["status"]["reconciledAt"] = reconciled_at
    return status


def _status_with_condition(
    sync: str,
    health: str,
    condition_type: str,
    condition_message: str,
    reconciled_at: str | None = None,
) -> dict:
    """Build a status dict carrying a single app-level condition."""
    status = _make_status(sync, health, reconciled_at=reconciled_at)
    status["status"]["conditions"] = [{"type": condition_type, "message": condition_message}]
    return status


_KUSTOMIZE_RENDER_ERROR = (
    "Failed to load target state: failed to generate manifests in 'prd/x/deploy-1': "
    "rpc error: code = Unknown desc = `kustomize build ...` failed exit status 1: "
    "may not add resource with an already registered id: PersistentVolumeClaim.v1.[noGrp]/web-data.rig-prd-x"
)


@pytest.fixture
def argo_manager() -> ArgoManager:
    project_manager = MagicMock()
    return ArgoManager(project_manager)


@pytest.fixture
def mock_connector() -> AsyncMock:
    connector = AsyncMock()
    connector.login = AsyncMock(return_value=True)
    return connector


class TestWaitForApplicationSynced:
    """Tests for ArgoManager.wait_for_application_synced."""

    @pytest.mark.asyncio
    async def test_immediately_synced_and_healthy(self, argo_manager: ArgoManager, mock_connector: AsyncMock):
        """Should return True when app is already synced and healthy."""
        mock_connector.get_application_status = AsyncMock(return_value=_make_status("Synced", "Healthy"))

        with patch("opi.connectors.argo.create_argo_connector", return_value=mock_connector):
            result = await argo_manager.wait_for_application_synced("my-app", timeout=10, poll_interval=1)

        assert result is True
        mock_connector.get_application_status.assert_called_once_with("my-app")

    @pytest.mark.asyncio
    async def test_becomes_synced_after_polling(self, argo_manager: ArgoManager, mock_connector: AsyncMock):
        """Should return True after a few polls when app transitions to synced+healthy."""
        mock_connector.get_application_status = AsyncMock(
            side_effect=[
                _make_status("OutOfSync", "Progressing"),
                _make_status("Synced", "Progressing"),
                _make_status("Synced", "Healthy"),
            ]
        )

        with (
            patch("opi.connectors.argo.create_argo_connector", return_value=mock_connector),
            patch("asyncio.sleep", new_callable=AsyncMock) as mock_sleep,
        ):
            result = await argo_manager.wait_for_application_synced("my-app", timeout=30, poll_interval=2)

        assert result is True
        assert mock_connector.get_application_status.call_count == 3
        assert mock_sleep.call_count == 2

    @pytest.mark.asyncio
    async def test_sync_failed_raises_runtime_error(self, argo_manager: ArgoManager, mock_connector: AsyncMock):
        """Should raise RuntimeError when operationState.phase is Failed."""
        mock_connector.get_application_status = AsyncMock(
            return_value=_make_status(
                "OutOfSync", "Progressing", operation_phase="Failed", operation_message="ComparisonError"
            )
        )

        with (
            patch("opi.connectors.argo.create_argo_connector", return_value=mock_connector),
            pytest.raises(RuntimeError, match="sync failed: Failed - ComparisonError"),
        ):
            await argo_manager.wait_for_application_synced("my-app", timeout=10, poll_interval=1)

    @pytest.mark.asyncio
    async def test_sync_error_raises_runtime_error(self, argo_manager: ArgoManager, mock_connector: AsyncMock):
        """Should raise RuntimeError when operationState.phase is Error."""
        mock_connector.get_application_status = AsyncMock(
            return_value=_make_status("OutOfSync", "Missing", operation_phase="Error")
        )

        with (
            patch("opi.connectors.argo.create_argo_connector", return_value=mock_connector),
            pytest.raises(RuntimeError, match="sync failed: Error"),
        ):
            await argo_manager.wait_for_application_synced("my-app", timeout=10, poll_interval=1)

    @pytest.mark.asyncio
    async def test_health_degraded_raises_runtime_error(self, argo_manager: ArgoManager, mock_connector: AsyncMock):
        """Should raise RuntimeError when health status is Degraded."""
        mock_connector.get_application_status = AsyncMock(return_value=_make_status("Synced", "Degraded"))

        with (
            patch("opi.connectors.argo.create_argo_connector", return_value=mock_connector),
            pytest.raises(RuntimeError, match="is degraded"),
        ):
            await argo_manager.wait_for_application_synced("my-app", timeout=10, poll_interval=1)

    @pytest.mark.asyncio
    async def test_comparison_error_condition_raises_immediately(
        self, argo_manager: ArgoManager, mock_connector: AsyncMock
    ):
        """A ComparisonError condition (broken render) must fail fast with the real message.

        Sync goes to Unknown with no sync operation, so the old code polled to the timeout.
        The condition is read on the first fresh poll and raised - no long wait.
        """
        mock_connector.get_application_status = AsyncMock(
            return_value=_status_with_condition("Unknown", "Missing", "ComparisonError", _KUSTOMIZE_RENDER_ERROR)
        )

        with (
            patch("opi.connectors.argo.create_argo_connector", return_value=mock_connector),
            patch("asyncio.sleep", new_callable=AsyncMock) as mock_sleep,
            pytest.raises(RuntimeError, match="cannot be rendered/compared"),
        ):
            await argo_manager.wait_for_application_synced("my-app", timeout=300, poll_interval=5)

        # Raised on the first poll: the kustomize error is in the message, and there was no wait.
        mock_connector.get_application_status.assert_called_once_with("my-app")
        mock_sleep.assert_not_called()

    @pytest.mark.asyncio
    async def test_comparison_error_message_includes_kustomize_error(
        self, argo_manager: ArgoManager, mock_connector: AsyncMock
    ):
        """The raised message carries the plugin stderr so the user sees the real cause."""
        mock_connector.get_application_status = AsyncMock(
            return_value=_status_with_condition("Unknown", "Missing", "ComparisonError", _KUSTOMIZE_RENDER_ERROR)
        )

        with (
            patch("opi.connectors.argo.create_argo_connector", return_value=mock_connector),
            pytest.raises(RuntimeError, match="already registered id"),
        ):
            await argo_manager.wait_for_application_synced("my-app", timeout=10, poll_interval=1)

    @pytest.mark.asyncio
    async def test_timeout_raises_timeout_error(self, argo_manager: ArgoManager, mock_connector: AsyncMock):
        """Should raise TimeoutError when app never becomes synced within timeout."""
        mock_connector.get_application_status = AsyncMock(return_value=_make_status("OutOfSync", "Progressing"))

        with (
            patch("opi.connectors.argo.create_argo_connector", return_value=mock_connector),
            pytest.raises(TimeoutError, match="Timeout waiting for application"),
        ):
            await argo_manager.wait_for_application_synced("my-app", timeout=_KORT_BUDGET, poll_interval=_KORTE_POLL)

    @pytest.mark.asyncio
    async def test_permission_error_retried_then_succeeds(self, argo_manager: ArgoManager, mock_connector: AsyncMock):
        """Should retry on PermissionError and return True once synced."""
        mock_connector.get_application_status = AsyncMock(
            side_effect=[
                PermissionError("forbidden"),
                PermissionError("forbidden"),
                _make_status("Synced", "Healthy"),
            ]
        )

        with (
            patch("opi.connectors.argo.create_argo_connector", return_value=mock_connector),
            patch("asyncio.sleep", new_callable=AsyncMock) as mock_sleep,
        ):
            result = await argo_manager.wait_for_application_synced("my-app", timeout=30, poll_interval=2)

        assert result is True
        assert mock_connector.get_application_status.call_count == 3
        assert mock_sleep.call_count == 2

    @pytest.mark.asyncio
    async def test_login_failure_raises_runtime_error(self, argo_manager: ArgoManager, mock_connector: AsyncMock):
        """Should raise RuntimeError when ArgoCD login fails."""
        mock_connector.login = AsyncMock(return_value=False)

        with (
            patch("opi.connectors.argo.create_argo_connector", return_value=mock_connector),
            pytest.raises(RuntimeError, match="Failed to login to ArgoCD"),
        ):
            await argo_manager.wait_for_application_synced("my-app", timeout=10, poll_interval=1)

        mock_connector.get_application_status.assert_not_called()

    @pytest.mark.asyncio
    async def test_on_progressing_called_when_progressing_and_fresh(
        self, argo_manager: ArgoManager, mock_connector: AsyncMock
    ):
        """Should call on_progressing callback when health is Progressing and status is fresh."""
        mock_connector.get_application_status = AsyncMock(
            side_effect=[
                _make_status("Synced", "Progressing", reconciled_at="2026-03-17T10:01:00Z"),
                _make_status("Synced", "Healthy", reconciled_at="2026-03-17T10:01:00Z"),
            ]
        )
        callback = AsyncMock()

        with (
            patch("opi.connectors.argo.create_argo_connector", return_value=mock_connector),
            patch("asyncio.sleep", new_callable=AsyncMock),
        ):
            result = await argo_manager.wait_for_application_synced(
                "my-app",
                timeout=30,
                poll_interval=2,
                refreshed_after="2026-03-17T10:00:00Z",
                on_progressing=callback,
            )

        assert result is True
        # De waarde is de verstreken wandkloktijd, niet een optelling van poll_interval,
        # dus met een gemockte sleep is hij 0. Dat de callback precies een keer vuurt is
        # wat deze test bewaakt.
        callback.assert_called_once()

    @pytest.mark.asyncio
    async def test_on_progressing_called_even_when_stale(self, argo_manager: ArgoManager, mock_connector: AsyncMock):
        """Should call on_progressing even when status is stale.

        The callback uses kubectl to check pod health directly, so it
        does not depend on ArgoCD's reconciliation freshness.
        """
        mock_connector.get_application_status = AsyncMock(
            side_effect=[
                # Stale Progressing — callback should still fire
                _make_status("Synced", "Progressing", reconciled_at="2026-03-17T09:59:00Z"),
                # Fresh and healthy
                _make_status("Synced", "Healthy", reconciled_at="2026-03-17T10:01:00Z"),
            ]
        )
        callback = AsyncMock()

        with (
            patch("opi.connectors.argo.create_argo_connector", return_value=mock_connector),
            patch("asyncio.sleep", new_callable=AsyncMock),
        ):
            result = await argo_manager.wait_for_application_synced(
                "my-app",
                timeout=30,
                poll_interval=2,
                refreshed_after="2026-03-17T10:00:00Z",
                on_progressing=callback,
            )

        assert result is True
        callback.assert_called_once()

    @pytest.mark.asyncio
    async def test_on_progressing_exception_propagates(self, argo_manager: ArgoManager, mock_connector: AsyncMock):
        """Exceptions from on_progressing should propagate to caller."""
        mock_connector.get_application_status = AsyncMock(
            return_value=_make_status("Synced", "Progressing", reconciled_at="2026-03-17T10:01:00Z"),
        )

        class CustomError(Exception):
            pass

        callback = AsyncMock(side_effect=CustomError("OOM detected"))

        with (
            patch("opi.connectors.argo.create_argo_connector", return_value=mock_connector),
            patch("asyncio.sleep", new_callable=AsyncMock),
            pytest.raises(CustomError, match="OOM detected"),
        ):
            await argo_manager.wait_for_application_synced(
                "my-app",
                timeout=30,
                poll_interval=2,
                refreshed_after="2026-03-17T10:00:00Z",
                on_progressing=callback,
            )

    @pytest.mark.asyncio
    async def test_on_poll_reports_a_sync_that_hangs_while_healthy(
        self, argo_manager: ArgoManager, mock_connector: AsyncMock
    ):
        """on_poll fires while the sync is open even though health is Healthy; on_progressing does not.

        Only calling back on Progressing/Degraded froze the progress line on the last pod
        reason while ArgoCD itself was still busy.
        """
        hanging = _make_status("OutOfSync", "Healthy", operation_phase="Running", reconciled_at="2026-03-17T10:01:00Z")
        mock_connector.get_application_status = AsyncMock(
            side_effect=[hanging, _make_status("Synced", "Healthy", reconciled_at="2026-03-17T10:01:00Z")]
        )
        on_poll = AsyncMock()
        on_progressing = AsyncMock()

        with (
            patch("opi.connectors.argo.create_argo_connector", return_value=mock_connector),
            patch("asyncio.sleep", new_callable=AsyncMock),
        ):
            result = await argo_manager.wait_for_application_synced(
                "my-app",
                timeout=30,
                poll_interval=2,
                refreshed_after="2026-03-17T10:00:00Z",
                on_progressing=on_progressing,
                on_poll=on_poll,
            )

        assert result is True
        on_poll.assert_called_once()
        _, status, fresh = on_poll.call_args.args
        assert status is hanging
        assert fresh is True
        on_progressing.assert_not_called()


class TestStaleStatusProtection:
    """Tests for the refreshed_after parameter that prevents acting on stale status."""

    @pytest.mark.asyncio
    async def test_degraded_ignored_while_status_is_stale(self, argo_manager: ArgoManager, mock_connector: AsyncMock):
        """Should not raise on Degraded when reconciledAt hasn't moved past refreshed_after."""
        mock_connector.get_application_status = AsyncMock(
            side_effect=[
                # First poll: stale Degraded (reconciledAt before refreshed_after)
                _make_status("Synced", "Degraded", reconciled_at="2026-03-17T09:59:00Z"),
                # Second poll: fresh and healthy
                _make_status("Synced", "Healthy", reconciled_at="2026-03-17T10:01:00Z"),
            ]
        )

        with (
            patch("opi.connectors.argo.create_argo_connector", return_value=mock_connector),
            patch("asyncio.sleep", new_callable=AsyncMock),
        ):
            result = await argo_manager.wait_for_application_synced(
                "my-app", timeout=30, poll_interval=2, refreshed_after="2026-03-17T10:00:00Z"
            )

        assert result is True
        assert mock_connector.get_application_status.call_count == 2

    @pytest.mark.asyncio
    async def test_comparison_error_ignored_while_stale(self, argo_manager: ArgoManager, mock_connector: AsyncMock):
        """A ComparisonError from a previous reconciliation must not be treated as terminal.

        While the status is stale (reconciledAt < refreshed_after) the condition belongs to
        the old state, so the loop keeps polling until a fresh status arrives.
        """
        mock_connector.get_application_status = AsyncMock(
            side_effect=[
                # Stale ComparisonError (reconciledAt before refreshed_after) -> ignored
                _status_with_condition(
                    "Unknown", "Missing", "ComparisonError", "old render error", reconciled_at="2026-03-17T09:59:00Z"
                ),
                # Fresh and healthy
                _make_status("Synced", "Healthy", reconciled_at="2026-03-17T10:01:00Z"),
            ]
        )

        with (
            patch("opi.connectors.argo.create_argo_connector", return_value=mock_connector),
            patch("asyncio.sleep", new_callable=AsyncMock),
        ):
            result = await argo_manager.wait_for_application_synced(
                "my-app", timeout=30, poll_interval=2, refreshed_after="2026-03-17T10:00:00Z"
            )

        assert result is True
        assert mock_connector.get_application_status.call_count == 2

    @pytest.mark.asyncio
    async def test_degraded_raised_once_status_is_fresh(self, argo_manager: ArgoManager, mock_connector: AsyncMock):
        """Should raise on Degraded once reconciledAt has moved past refreshed_after."""
        mock_connector.get_application_status = AsyncMock(
            return_value=_make_status("Synced", "Degraded", reconciled_at="2026-03-17T10:02:00Z"),
        )

        with (
            patch("opi.connectors.argo.create_argo_connector", return_value=mock_connector),
            pytest.raises(RuntimeError, match="is degraded"),
        ):
            await argo_manager.wait_for_application_synced(
                "my-app", timeout=10, poll_interval=1, refreshed_after="2026-03-17T10:00:00Z"
            )

    @pytest.mark.asyncio
    async def test_sync_failed_ignored_while_stale(self, argo_manager: ArgoManager, mock_connector: AsyncMock):
        """Should not raise on Failed operationState when status is stale."""
        mock_connector.get_application_status = AsyncMock(
            side_effect=[
                # Stale Failed status
                _make_status(
                    "OutOfSync",
                    "Progressing",
                    operation_phase="Failed",
                    operation_message="old error",
                    reconciled_at="2026-03-17T09:59:00Z",
                ),
                # Fresh and healthy
                _make_status("Synced", "Healthy", reconciled_at="2026-03-17T10:01:00Z"),
            ]
        )

        with (
            patch("opi.connectors.argo.create_argo_connector", return_value=mock_connector),
            patch("asyncio.sleep", new_callable=AsyncMock),
        ):
            result = await argo_manager.wait_for_application_synced(
                "my-app", timeout=30, poll_interval=2, refreshed_after="2026-03-17T10:00:00Z"
            )

        assert result is True

    @pytest.mark.asyncio
    async def test_no_refreshed_after_preserves_existing_behavior(
        self, argo_manager: ArgoManager, mock_connector: AsyncMock
    ):
        """Without refreshed_after, Degraded should raise immediately (backwards compat)."""
        mock_connector.get_application_status = AsyncMock(
            return_value=_make_status("Synced", "Degraded"),
        )

        with (
            patch("opi.connectors.argo.create_argo_connector", return_value=mock_connector),
            pytest.raises(RuntimeError, match="is degraded"),
        ):
            await argo_manager.wait_for_application_synced("my-app", timeout=10, poll_interval=1)

    @pytest.mark.asyncio
    async def test_stale_then_fresh_degraded(self, argo_manager: ArgoManager, mock_connector: AsyncMock):
        """Should skip stale Degraded, then raise once fresh Degraded arrives."""
        mock_connector.get_application_status = AsyncMock(
            side_effect=[
                # Stale Degraded
                _make_status("Synced", "Degraded", reconciled_at="2026-03-17T09:59:00Z"),
                # Fresh but still Degraded
                _make_status("Synced", "Degraded", reconciled_at="2026-03-17T10:01:00Z"),
            ]
        )

        with (
            patch("opi.connectors.argo.create_argo_connector", return_value=mock_connector),
            patch("asyncio.sleep", new_callable=AsyncMock),
            pytest.raises(RuntimeError, match="is degraded"),
        ):
            await argo_manager.wait_for_application_synced(
                "my-app", timeout=30, poll_interval=2, refreshed_after="2026-03-17T10:00:00Z"
            )


class TestRefreshApplicationReturnsReconciledAt:
    """Tests for ArgoConnector.refresh_application returning reconciledAt."""

    @pytest.fixture
    def connector(self) -> ArgoConnector:
        return ArgoConnector(server_host="localhost", server_port=8080, username="admin", password="admin")

    @pytest.mark.asyncio
    async def test_returns_reconciled_at_on_success(self, connector: ArgoConnector):
        """Should parse and return reconciledAt from the refresh response."""
        response_body = json.dumps(
            {
                "status": {
                    "reconciledAt": "2026-03-17T10:54:33Z",
                    "sync": {"status": "Synced"},
                    "health": {"status": "Healthy"},
                }
            }
        )

        with patch.object(
            connector, "_make_authenticated_request", new_callable=AsyncMock, return_value=(200, response_body)
        ):
            result = await connector.refresh_application("my-app")

        assert result == "2026-03-17T10:54:33Z"

    @pytest.mark.asyncio
    async def test_returns_none_on_failure(self, connector: ArgoConnector):
        """Should return None when the refresh API call fails."""
        with patch.object(
            connector, "_make_authenticated_request", new_callable=AsyncMock, return_value=(500, "error")
        ):
            result = await connector.refresh_application("my-app")

        assert result is None

    @pytest.mark.asyncio
    async def test_returns_none_on_exception(self, connector: ArgoConnector):
        """Should return None when the request raises an exception."""
        with patch.object(
            connector,
            "_make_authenticated_request",
            new_callable=AsyncMock,
            side_effect=aiohttp.ClientError("connection error"),
        ):
            result = await connector.refresh_application("my-app")

        assert result is None

    @pytest.mark.asyncio
    async def test_returns_none_when_reconciled_at_missing(self, connector: ArgoConnector):
        """Should return None when the response has no reconciledAt field."""
        response_body = json.dumps({"status": {"sync": {"status": "Synced"}}})

        with patch.object(
            connector, "_make_authenticated_request", new_callable=AsyncMock, return_value=(200, response_body)
        ):
            result = await connector.refresh_application("my-app")

        assert result is None

    @pytest.mark.asyncio
    async def test_truthiness_for_existing_callers(self, connector: ArgoConnector):
        """Callers that do `if not await refresh_application(...)` should still work."""
        response_body = json.dumps({"status": {"reconciledAt": "2026-03-17T10:00:00Z"}})

        with patch.object(
            connector, "_make_authenticated_request", new_callable=AsyncMock, return_value=(200, response_body)
        ):
            result = await connector.refresh_application("my-app")

        # String is truthy, so `if not result` is False — same as old `True` return
        assert result
        assert result

    @pytest.mark.asyncio
    async def test_logs_warning_on_error_condition(self, connector: ArgoConnector, caplog):
        """A render/compare error condition in the refresh response is logged at WARNING."""
        response_body = json.dumps(
            {
                "status": {
                    "reconciledAt": "2026-03-17T10:00:00Z",
                    "conditions": [{"type": "ComparisonError", "message": _KUSTOMIZE_RENDER_ERROR}],
                }
            }
        )

        import logging

        with (
            patch.object(
                connector, "_make_authenticated_request", new_callable=AsyncMock, return_value=(200, response_body)
            ),
            caplog.at_level(logging.WARNING),
        ):
            result = await connector.refresh_application("my-app")

        # The reconciledAt is still returned, and the error surfaced in the logs.
        assert result == "2026-03-17T10:00:00Z"
        assert any("ComparisonError" in rec.message for rec in caplog.records)

    @pytest.mark.asyncio
    async def test_logs_warning_on_excluded_resource_condition(self, connector: ArgoConnector, caplog):
        """A resource ArgoCD leaves out of the rollout (RC-501) is logged at WARNING too,
        not only an *Error condition -- the app stays Synced/Healthy and nothing else
        would put this in the OPI logs."""
        response_body = json.dumps(
            {
                "status": {
                    "reconciledAt": "2026-03-17T10:00:00Z",
                    "conditions": [
                        {
                            "type": "ExcludedResourceWarning",
                            "message": "Resource gateway.networking.k8s.io/HTTPRoute web is excluded in the settings",
                        }
                    ],
                }
            }
        )

        import logging

        with (
            patch.object(
                connector, "_make_authenticated_request", new_callable=AsyncMock, return_value=(200, response_body)
            ),
            caplog.at_level(logging.WARNING),
        ):
            result = await connector.refresh_application("my-app")

        assert result == "2026-03-17T10:00:00Z"
        assert any("ExcludedResourceWarning" in rec.message for rec in caplog.records)

    @pytest.mark.asyncio
    async def test_a_condition_that_is_neither_error_nor_warning_is_not_logged(self, connector: ArgoConnector, caplog):
        """Only a type ending in Error or Warning is logged; anything else (e.g. a plain
        informational condition) would be noise."""
        response_body = json.dumps(
            {
                "status": {
                    "reconciledAt": "2026-03-17T10:00:00Z",
                    "conditions": [{"type": "SomeOtherCondition", "message": "just fyi"}],
                }
            }
        )

        import logging

        with (
            patch.object(
                connector, "_make_authenticated_request", new_callable=AsyncMock, return_value=(200, response_body)
            ),
            caplog.at_level(logging.WARNING),
        ):
            await connector.refresh_application("my-app")

        assert not any("SomeOtherCondition" in rec.message for rec in caplog.records)


class TestTerminalConditionMessage:
    """Tests for the module-level terminal_condition_message helper."""

    def test_returns_message_for_comparison_error(self):
        from opi.manager.argo_manager import terminal_condition_message

        status_data = {"status": {"conditions": [{"type": "ComparisonError", "message": _KUSTOMIZE_RENDER_ERROR}]}}
        message = terminal_condition_message(status_data)
        assert message is not None
        assert "ComparisonError" in message
        assert "already registered id" in message

    def test_returns_none_without_terminal_condition(self):
        from opi.manager.argo_manager import terminal_condition_message

        # OrphanedResourceWarning is not terminal; a bare healthy status has no conditions.
        status_data = {"status": {"conditions": [{"type": "OrphanedResourceWarning", "message": "an orphan"}]}}
        assert terminal_condition_message(status_data) is None
        assert terminal_condition_message({"status": {}}) is None


class TestGetApplicationManifests:
    """Tests for ArgoConnector.get_application_manifests (active render check)."""

    @pytest.fixture
    def connector(self) -> ArgoConnector:
        return ArgoConnector(server_host="localhost", server_port=8080, username="admin", password="admin")

    @pytest.mark.asyncio
    async def test_ok_on_200(self, connector: ArgoConnector):
        body = json.dumps({"manifests": ["{}"]})
        with patch.object(
            connector, "_make_authenticated_request", new_callable=AsyncMock, return_value=(200, body)
        ) as req:
            ok, detail = await connector.get_application_manifests("my-app")

        assert ok is True
        assert detail == body
        # No revision -> plain manifests URL.
        assert req.call_args.args[1].endswith("/applications/my-app/manifests")

    @pytest.mark.asyncio
    async def test_returns_body_on_generation_error(self, connector: ArgoConnector):
        with patch.object(
            connector,
            "_make_authenticated_request",
            new_callable=AsyncMock,
            return_value=(500, _KUSTOMIZE_RENDER_ERROR),
        ):
            ok, detail = await connector.get_application_manifests("my-app")

        assert ok is False
        assert "already registered id" in detail

    @pytest.mark.asyncio
    async def test_revision_is_passed_as_query(self, connector: ArgoConnector):
        with patch.object(
            connector, "_make_authenticated_request", new_callable=AsyncMock, return_value=(200, "{}")
        ) as req:
            await connector.get_application_manifests("my-app", revision="abc123")

        assert "revision=abc123" in req.call_args.args[1]

    @pytest.mark.asyncio
    async def test_transport_error_is_not_ok(self, connector: ArgoConnector):
        with patch.object(
            connector, "_make_authenticated_request", new_callable=AsyncMock, side_effect=aiohttp.ClientError("boom")
        ):
            ok, detail = await connector.get_application_manifests("my-app")

        assert ok is False
        assert "boom" in detail


class TestApplicationDisappearsDuringWait:
    """Een verdwenen Application is iets anders dan een onbereikbare ArgoCD.

    Op 31 augustus 2026 verwijderde een ``delete_deployment`` voor ``mpfb-8wh/pr-244``
    de Application waar een gelijktijdige projectbrede taak net op was gaan wachten.
    ``get_application_status`` gaf daarna None (403: bestaat niet), en de wachtlus las
    dat als een tijdelijke leesfout: 144 keer opnieuw vragen en na 300 seconden
    "Timed out after 300s waiting for sync" - een uitrolfout die geen uitrolfout was.
    """

    @pytest.mark.asyncio
    async def test_disappearing_app_raises_immediately(self, argo_manager: ArgoManager, mock_connector: AsyncMock):
        """Eerst zichtbaar, dan weg: ApplicationGoneError binnen een pollinterval, geen 300s."""
        mock_connector.get_application_status = AsyncMock(side_effect=[_make_status("Synced", "Progressing"), None])

        with (
            patch("opi.connectors.argo.create_argo_connector", return_value=mock_connector),
            patch("asyncio.sleep", new_callable=AsyncMock) as mock_sleep,
            pytest.raises(ApplicationGoneError, match="verdween tijdens het wachten"),
        ):
            await argo_manager.wait_for_application_synced("my-app", timeout=300, poll_interval=2)

        assert mock_connector.get_application_status.call_count == 2
        assert mock_sleep.call_count == 1, "niet doorpollen tot de time-out"

    @pytest.mark.asyncio
    async def test_app_that_still_has_to_appear_is_not_gone(self, argo_manager: ArgoManager, mock_connector: AsyncMock):
        """Nooit gezien betekent 'moet nog verschijnen', en dan is doorpollen juist goed."""
        mock_connector.get_application_status = AsyncMock(
            side_effect=[None, None, _make_status("Synced", "Progressing"), _make_status("Synced", "Healthy")]
        )

        with (
            patch("opi.connectors.argo.create_argo_connector", return_value=mock_connector),
            patch("asyncio.sleep", new_callable=AsyncMock),
        ):
            result = await argo_manager.wait_for_application_synced("my-app", timeout=300, poll_interval=2)

        assert result is True
        assert mock_connector.get_application_status.call_count == 4


class TestFrozenProgressingIsRefreshed:
    """Een status die blijft staan trekken we zelf los.

    ``asses-k2n/pr-537`` stond op 30 augustus 2026 de volle 300 seconden op
    ``health=Progressing`` terwijl de resourceVersion 285 van die 300 seconden stilstond:
    het vervolg-watch-event kwam niet aan en ArgoCD hertoetst uit zichzelf pas na
    ``timeout.reconciliation`` (15 minuten). Wij wachten korter dan dat, dus elk gemist
    event werd automatisch een gebruikerszichtbare fout.
    """

    @pytest.mark.asyncio
    async def test_refresh_after_a_minute_and_the_status_stays_fresh(
        self, argo_manager: ArgoManager, mock_connector: AsyncMock
    ):
        """After 60s of Progressing a refresh follows, and the status stays fresh after it.

        The mock does what ArgoCD does: ``refresh_application`` returns the ``reconciledAt``
        of the reconcile that processed OUR refresh, and every status after it carries that
        same timestamp until something changes. The threshold moving along with it may
        therefore not take the freshness away, which would cost the progress line the reason
        of the component.
        """
        mock_connector.refresh_application = AsyncMock(return_value="2026-08-30T21:12:00Z")

        def _status(_app_name: str) -> dict:
            if mock_connector.refresh_application.await_count:
                return _make_status("Synced", "Progressing", reconciled_at="2026-08-30T21:12:00Z")
            return _make_status("Synced", "Progressing", reconciled_at="2026-08-30T21:07:00Z")

        mock_connector.get_application_status = AsyncMock(side_effect=_status)
        freshness: list[bool] = []

        async def _on_poll(_elapsed: int, _status_data: dict, fresh: bool) -> None:
            freshness.append(fresh)

        # De lus telt de verstreken tijd op de wandklok, dus de drempel wordt verkleind in
        # plaats van pollen te tellen.
        with (
            patch("opi.connectors.argo.create_argo_connector", return_value=mock_connector),
            patch("opi.manager.argo_manager.REFRESH_EVERY_SECONDS", _KORTE_POLL),
            pytest.raises(TimeoutError),
        ):
            await argo_manager.wait_for_application_synced(
                "my-app",
                timeout=_KORT_BUDGET,
                poll_interval=_KORTE_POLL,
                refreshed_after="2026-08-30T21:07:00Z",
                on_poll=_on_poll,
            )

        mock_connector.refresh_application.assert_awaited_with("my-app")
        assert freshness, "the loop reported no poll at all"
        assert all(freshness), f"the loop saw the status as stale: {freshness}"

    @pytest.mark.asyncio
    async def test_no_refresh_while_degraded(self, argo_manager: ArgoManager, mock_connector: AsyncMock):
        """Degraded heeft zijn eigen afhandeling; die mag een refresh niet uitstellen."""
        mock_connector.get_application_status = AsyncMock(
            return_value=_make_status("Synced", "Degraded", reconciled_at="2026-08-30T21:07:00Z")
        )
        mock_connector.refresh_application = AsyncMock(return_value="2026-08-30T21:12:00Z")

        with (
            patch("opi.connectors.argo.create_argo_connector", return_value=mock_connector),
            patch("asyncio.sleep", new_callable=AsyncMock),
            pytest.raises(RuntimeError, match="is degraded"),
        ):
            await argo_manager.wait_for_application_synced(
                "my-app", timeout=80, poll_interval=2, refreshed_after="2026-08-30T21:00:00Z"
            )

        mock_connector.refresh_application.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_de_refresh_volgt_niet_elke_poll(self, argo_manager: ArgoManager, mock_connector: AsyncMock):
        """Een refresh per ``REFRESH_EVERY_SECONDS``, niet een per poll.

        De drempel zat in ``elapsed_time % REFRESH_EVERY_SECONDS == 0`` en is sinds de
        wandklok eigen toestand (``last_refresh``). Zonder die toestand vraagt de
        lus een refresh bij elke poll zolang de status Progressing blijft, en dat is een
        aanroep naar ArgoCD per poll-interval per wachtende deployment.
        """
        mock_connector.get_application_status = AsyncMock(
            return_value=_make_status("Synced", "Progressing", reconciled_at="2026-08-30T21:07:00Z")
        )
        mock_connector.refresh_application = AsyncMock(return_value="2026-08-30T21:07:00Z")
        drempel = 0.1

        with (
            patch("opi.connectors.argo.create_argo_connector", return_value=mock_connector),
            patch("opi.manager.argo_manager.REFRESH_EVERY_SECONDS", drempel),
            pytest.raises(TimeoutError),
        ):
            await argo_manager.wait_for_application_synced(
                "my-app", timeout=_KORT_BUDGET, poll_interval=0.001, refreshed_after="2026-08-30T21:00:00Z"
            )

        pollen = mock_connector.get_application_status.call_count
        herverversingen = mock_connector.refresh_application.await_count
        assert pollen >= 10, f"de lus polde maar {pollen} keer, te weinig om een smoring aan te tonen"
        assert 1 <= herverversingen <= 1 + _KORT_BUDGET / drempel, (
            f"{herverversingen} refreshes op {pollen} pollen; vraagt de lus er weer een per poll?"
        )


class TestReconcileOfOurOwnRefreshIsFresh:
    """The reconcile that processed our own refresh counts as fresh.

    On 1 December 2026 ten rollouts ran into a time-out whose last state was "ArgoCD heeft de
    wijziging nog niet verwerkt", while ArgoCD was done already. The threshold demanded a
    reconcile AFTER ``refreshed_after``, but ``refresh_application`` returns the timestamp of
    the reconcile that processed our refresh: argocd-server answers only once the controller
    has removed the refresh annotation, and it removes that in the same patch that writes
    ``reconciledAt``. When nothing changes after that, no newer reconcile arrives and the
    status is never fresh.
    """

    def test_the_reconcile_of_our_refresh_counts(self) -> None:
        assert ArgoManager.status_reflects_refresh(
            _make_status("Synced", "Progressing", reconciled_at="2026-12-01T13:14:23Z"), "2026-12-01T13:14:23Z"
        )

    def test_a_later_reconcile_counts(self) -> None:
        assert ArgoManager.status_reflects_refresh(
            _make_status("Synced", "Healthy", reconciled_at="2026-12-01T13:15:28Z"), "2026-12-01T13:14:23Z"
        )

    def test_a_reconcile_from_before_our_refresh_does_not(self) -> None:
        assert not ArgoManager.status_reflects_refresh(
            _make_status("Synced", "Degraded", reconciled_at="2026-12-01T13:13:00Z"), "2026-12-01T13:14:23Z"
        )

    @pytest.mark.asyncio
    async def test_the_series_of_task_86c37dba(self, argo_manager: ArgoManager, mock_connector: AsyncMock):
        """A refresh inside the loop, after which Degraded is a terminal state again.

        ``mpfb-8wh-pr-507`` at 13:14 UTC: our refresh gave T1, the statuses after it carried
        T1, and after a minute a second refresh gave T2 after which every status carried T2.
        The controller did nothing else, so under the strict threshold no status was ever
        fresh and the wait ran its 300s out into a "Sync failures".
        """
        t1 = "2026-12-01T13:14:23Z"
        t2 = "2026-12-01T13:15:28Z"
        mock_connector.refresh_application = AsyncMock(return_value=t2)
        progressing_left = {"polls": 2}

        def _status(_app_name: str) -> dict:
            if not mock_connector.refresh_application.await_count:
                return _make_status("Synced", "Progressing", reconciled_at=t1)
            if progressing_left["polls"] > 0:
                progressing_left["polls"] -= 1
                return _make_status("Synced", "Progressing", reconciled_at=t2)
            return _make_status("Synced", "Degraded", reconciled_at=t2)

        mock_connector.get_application_status = AsyncMock(side_effect=_status)
        freshness: list[bool] = []

        async def _on_poll(_elapsed: int, _status_data: dict, fresh: bool) -> None:
            freshness.append(fresh)

        with (
            patch("opi.connectors.argo.create_argo_connector", return_value=mock_connector),
            patch("opi.manager.argo_manager.REFRESH_EVERY_SECONDS", _KORTE_POLL),
            pytest.raises(RuntimeError, match="is degraded"),
        ):
            await argo_manager.wait_for_application_synced(
                "my-app",
                timeout=30,
                poll_interval=_KORTE_POLL,
                refreshed_after=t1,
                on_poll=_on_poll,
            )

        assert freshness, "the loop reported no poll at all"
        assert all(freshness), f"the loop saw the status as stale: {freshness}"

    @pytest.mark.asyncio
    async def test_the_series_of_task_b099bccf(self, argo_manager: ArgoManager, mock_connector: AsyncMock):
        """Without a change the controller does exactly one reconcile: that of our refresh.

        ``mpfb-8wh-pr-507`` at 13:49 UTC was on the same manifests already. Every status
        carried the timestamp of our refresh, so under the strict threshold the status was
        stale for 300s and the Degraded never counted as a terminal state.
        """
        t = "2026-12-01T13:49:44Z"
        mock_connector.get_application_status = AsyncMock(
            return_value=_make_status("Synced", "Degraded", reconciled_at=t)
        )

        with (
            patch("opi.connectors.argo.create_argo_connector", return_value=mock_connector),
            patch("asyncio.sleep", new_callable=AsyncMock),
            pytest.raises(RuntimeError, match="is degraded"),
        ):
            await argo_manager.wait_for_application_synced("my-app", timeout=30, poll_interval=2, refreshed_after=t)

        assert mock_connector.get_application_status.call_count == 1, "the Degraded took more than one poll"


class TestNotReadyIsNotASyncFailure:
    """A time-out after a succeeded sync is an outcome of its own.

    ArgoCD was done (Synced, no running operation) and the application did not become ready.
    That is not a sync failure, so the wait raises ``ApplicationNotReadyError``; a time-out
    from before the sync was done stays a plain ``TimeoutError``.
    """

    @pytest.mark.asyncio
    async def test_synced_but_progressing_until_the_timeout(self, argo_manager: ArgoManager, mock_connector: AsyncMock):
        mock_connector.get_application_status = AsyncMock(
            return_value=_make_status("Synced", "Progressing", reconciled_at="2026-12-01T13:14:23Z")
        )

        with (
            patch("opi.connectors.argo.create_argo_connector", return_value=mock_connector),
            pytest.raises(ApplicationNotReadyError, match="was not ready"),
        ):
            await argo_manager.wait_for_application_synced(
                "my-app", timeout=_KORT_BUDGET, poll_interval=_KORTE_POLL, refreshed_after="2026-12-01T13:14:23Z"
            )

    @pytest.mark.asyncio
    async def test_out_of_sync_until_the_timeout_stays_a_sync_failure(
        self, argo_manager: ArgoManager, mock_connector: AsyncMock
    ):
        mock_connector.get_application_status = AsyncMock(
            return_value=_make_status("OutOfSync", "Progressing", reconciled_at="2026-12-01T13:14:23Z")
        )

        with (
            patch("opi.connectors.argo.create_argo_connector", return_value=mock_connector),
            pytest.raises(TimeoutError) as excinfo,
        ):
            await argo_manager.wait_for_application_synced(
                "my-app", timeout=_KORT_BUDGET, poll_interval=_KORTE_POLL, refreshed_after="2026-12-01T13:14:23Z"
            )

        assert not isinstance(excinfo.value, ApplicationNotReadyError)

    @pytest.mark.asyncio
    async def test_a_sync_that_keeps_running_stays_a_sync_failure(
        self, argo_manager: ArgoManager, mock_connector: AsyncMock
    ):
        """Synced, but the operation is still running: ArgoCD is not done, so no own outcome."""
        mock_connector.get_application_status = AsyncMock(
            return_value=_make_status(
                "Synced", "Progressing", operation_phase="Running", reconciled_at="2026-12-01T13:14:23Z"
            )
        )

        with (
            patch("opi.connectors.argo.create_argo_connector", return_value=mock_connector),
            pytest.raises(TimeoutError) as excinfo,
        ):
            await argo_manager.wait_for_application_synced(
                "my-app", timeout=_KORT_BUDGET, poll_interval=_KORTE_POLL, refreshed_after="2026-12-01T13:14:23Z"
            )

        assert not isinstance(excinfo.value, ApplicationNotReadyError)

    @pytest.mark.asyncio
    async def test_without_a_single_fresh_status_it_stays_a_sync_failure(
        self, argo_manager: ArgoManager, mock_connector: AsyncMock
    ):
        """Without a fresh status there is no proof ArgoCD got that far."""
        mock_connector.get_application_status = AsyncMock(
            return_value=_make_status("Synced", "Progressing", reconciled_at="2026-12-01T13:10:00Z")
        )

        with (
            patch("opi.connectors.argo.create_argo_connector", return_value=mock_connector),
            pytest.raises(TimeoutError) as excinfo,
        ):
            await argo_manager.wait_for_application_synced(
                "my-app", timeout=_KORT_BUDGET, poll_interval=_KORTE_POLL, refreshed_after="2026-12-01T13:14:23Z"
            )

        assert not isinstance(excinfo.value, ApplicationNotReadyError)
