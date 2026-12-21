"""``KopiaConnector.sync_to_s3``: connect on the source, sync-to on the destination.

Same style as the ``change_repository_password`` tests in test_projectsleutel_vervangen.py:
only ``_run_kopia_command`` is mocked, so the real argument building and the connect/sync/
disconnect sequencing run for real.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest
from opi.connectors.kopia import KopiaConnectionError, KopiaConnector, KopiaExecutionError, KopiaRepositoryConfig


def _source() -> KopiaRepositoryConfig:
    return KopiaRepositoryConfig(
        s3_endpoint="https://minio.local",
        s3_bucket="backup-bucket",
        s3_access_key="source-access",
        s3_secret_key="source-secret",
        s3_prefix="odcn-production/demo",
        password="het-wachtwoord",
    )


def _destination(use_tls: bool = True) -> KopiaRepositoryConfig:
    return KopiaRepositoryConfig(
        s3_endpoint="https://offsite.example",
        s3_bucket="offsite-bucket",
        s3_access_key="dest-access",
        s3_secret_key="dest-secret",
        s3_prefix="odcn-production/demo",
        password="",
        use_tls=use_tls,
    )


def _outcomes(outcomes: dict[str, tuple[str, int]]) -> AsyncMock:
    """A ``_run_kopia_command`` mock that answers per subcommand; anything else succeeds."""

    async def respond(args: list[str], **_kwargs: object) -> tuple[str, str, int]:
        subcommand = args[1] if len(args) > 1 else args[0]
        stderr, code = outcomes.get(subcommand, ("", 0))
        return "", stderr, code

    return AsyncMock(side_effect=respond)


@pytest.mark.asyncio
async def test_no_repository_at_source_returns_false_without_syncing() -> None:
    run_command = _outcomes({"connect": ("repository not found", 1)})

    with patch.object(KopiaConnector, "_run_kopia_command", run_command):
        result = await KopiaConnector().sync_to_s3(_source(), _destination())

    assert result is False
    subcommands = [call.args[0][1] for call in run_command.await_args_list]
    assert subcommands == ["connect"]


@pytest.mark.asyncio
async def test_a_real_connection_error_raises_instead_of_false() -> None:
    run_command = _outcomes({"connect": ("connection refused", 1)})

    with (
        patch.object(KopiaConnector, "_run_kopia_command", run_command),
        pytest.raises(KopiaConnectionError, match="connection refused"),
    ):
        await KopiaConnector().sync_to_s3(_source(), _destination())


@pytest.mark.asyncio
async def test_a_failed_sync_raises_but_disconnects_first() -> None:
    run_command = _outcomes({"sync-to": ("disk full", 1)})

    with (
        patch.object(KopiaConnector, "_run_kopia_command", run_command),
        pytest.raises(KopiaExecutionError, match="disk full"),
    ):
        await KopiaConnector().sync_to_s3(_source(), _destination())

    subcommands = [call.args[0][1] for call in run_command.await_args_list]
    assert subcommands == ["connect", "sync-to", "disconnect"]


@pytest.mark.asyncio
async def test_a_successful_sync_runs_connect_sync_to_disconnect_without_delete() -> None:
    run_command = _outcomes({})

    with patch.object(KopiaConnector, "_run_kopia_command", run_command):
        result = await KopiaConnector().sync_to_s3(_source(), _destination())

    assert result is True
    subcommands = [call.args[0][1] for call in run_command.await_args_list]
    assert subcommands == ["connect", "sync-to", "disconnect"]

    sync_call = next(call for call in run_command.await_args_list if call.args[0][1] == "sync-to")
    sync_args = sync_call.args[0]
    assert "--delete" not in sync_args
    assert sync_args[2:] == [
        "s3",
        "--bucket",
        "offsite-bucket",
        "--prefix",
        "odcn-production/demo/",
        "--endpoint",
        "https://offsite.example",
    ]


@pytest.mark.asyncio
async def test_a_destination_without_tls_adds_disable_tls() -> None:
    run_command = _outcomes({})

    with patch.object(KopiaConnector, "_run_kopia_command", run_command):
        await KopiaConnector().sync_to_s3(_source(), _destination(use_tls=False))

    sync_call = next(call for call in run_command.await_args_list if call.args[0][1] == "sync-to")
    assert sync_call.args[0][-1] == "--disable-tls"


@pytest.mark.asyncio
async def test_the_destination_keys_reach_kopia_through_the_environment_not_argv() -> None:
    """The source connects with its own keys; the destination's travel via extra_env."""
    run_command = _outcomes({})

    with patch.object(KopiaConnector, "_run_kopia_command", run_command):
        await KopiaConnector().sync_to_s3(_source(), _destination())

    sync_call = next(call for call in run_command.await_args_list if call.args[0][1] == "sync-to")
    assert "dest-access" not in sync_call.args[0]
    assert "dest-secret" not in sync_call.args[0]
    assert sync_call.kwargs["credentials"] == _source()
    assert sync_call.kwargs["extra_env"] == {
        "AWS_ACCESS_KEY_ID": "dest-access",
        "AWS_SECRET_ACCESS_KEY": "dest-secret",
    }
