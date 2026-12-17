"""De naamvalidatie van de MinIO-connector, en ``put_object``.

Wat de connector tegen een echte MinIO doet, meet de groep ``minio_live``
(``tests/integration/test_minio_live.py``). Hier blijft alleen wat zonder server te meten
is: een naam die MinIO zou weigeren, weigert de connector zelf, voordat er een bucket of
gebruiker van komt. ``put_object`` krijgt zijn eigen klasse: het stuurt zijn inhoud via
stdin en nooit via argv, omdat de enige aanroeper (RC-528) een export van een project-vault
wegschrijft.
"""

from unittest.mock import AsyncMock, patch

import pytest
from opi.connectors.minio_mc import MinioConnector, MinioExecutionError, MinioValidationError


@pytest.mark.parametrize("name", ["test-bucket", "my-test-bucket-123"])
def test_a_valid_bucket_name_passes_unchanged(name: str) -> None:
    assert MinioConnector._validate_bucket_name(name) == name


@pytest.mark.parametrize("name", ["", "Test-Bucket", "test--bucket"])
def test_an_invalid_bucket_name_is_refused(name: str) -> None:
    with pytest.raises(MinioValidationError):
        MinioConnector._validate_bucket_name(name)


@pytest.mark.parametrize("name", ["testuser", "test_user_123"])
def test_a_valid_username_passes_unchanged(name: str) -> None:
    assert MinioConnector._validate_username(name) == name


def test_a_username_that_starts_with_a_digit_is_refused() -> None:
    with pytest.raises(MinioValidationError):
        MinioConnector._validate_username("123user")


class TestPutObject:
    async def test_the_content_travels_through_stdin_and_not_argv(self) -> None:
        """The one caller writes a vault export; the content must never reach a process
        argument where it would show up in the process table."""
        connector = MinioConnector()
        with patch.object(connector, "_run_mc_command", new_callable=AsyncMock) as mock_run:
            mock_run.return_value = ("", "", 0)

            await connector.put_object("backup", "test-bucket", "vault-export/sample/x.json", '{"a": 1}')

        args, kwargs = mock_run.call_args
        assert args[0] == ["pipe", "backup/test-bucket/vault-export/sample/x.json"]
        assert kwargs["stdin_input"] == '{"a": 1}'

    async def test_an_invalid_bucket_name_is_refused_before_any_command_runs(self) -> None:
        connector = MinioConnector()
        with (
            patch.object(connector, "_run_mc_command", new_callable=AsyncMock) as mock_run,
            pytest.raises(MinioValidationError),
        ):
            await connector.put_object("backup", "Not-Valid", "x.json", "{}")

        mock_run.assert_not_called()

    @pytest.mark.parametrize("key", ["", "/abs", "../x", "a/../b"])
    async def test_an_object_key_that_escapes_the_bucket_is_refused(self, key: str) -> None:
        connector = MinioConnector()
        with pytest.raises(MinioValidationError):
            await connector.put_object("backup", "test-bucket", key, "{}")

    async def test_a_failing_pipe_raises_execution_error(self) -> None:
        connector = MinioConnector()
        with patch.object(connector, "_run_mc_command", new_callable=AsyncMock) as mock_run:
            mock_run.return_value = ("", "disk full", 1)
            with pytest.raises(MinioExecutionError, match="disk full"):
                await connector.put_object("backup", "test-bucket", "x.json", "{}")


class TestRemovePrefix:
    """Removes the objects under a prefix, not the bucket: one bucket holds every project."""

    async def test_removes_the_prefix_with_recursive_force(self) -> None:
        connector = MinioConnector()
        with patch.object(connector, "_run_mc_command", new_callable=AsyncMock) as mock_run:
            mock_run.return_value = ("", "", 0)

            result = await connector.remove_prefix("offsite", "test-bucket", "cluster-a/ns-1")

        mock_run.assert_awaited_once_with(["rm", "--recursive", "--force", "offsite/test-bucket/cluster-a/ns-1/"])
        assert result == {"status": "removed", "message": "Prefix cluster-a/ns-1 removed"}

    async def test_strips_leading_and_trailing_slashes_from_the_prefix(self) -> None:
        connector = MinioConnector()
        with patch.object(connector, "_run_mc_command", new_callable=AsyncMock) as mock_run:
            mock_run.return_value = ("", "", 0)

            await connector.remove_prefix("offsite", "test-bucket", "/cluster-a/ns-1/")

        mock_run.assert_awaited_once_with(["rm", "--recursive", "--force", "offsite/test-bucket/cluster-a/ns-1/"])

    async def test_a_missing_prefix_is_not_an_error(self) -> None:
        connector = MinioConnector()
        with patch.object(connector, "_run_mc_command", new_callable=AsyncMock) as mock_run:
            mock_run.return_value = ("", "mc: <ERROR> Unable to list. Object does not exist.", 1)

            result = await connector.remove_prefix("offsite", "test-bucket", "cluster-a/ns-1")

        assert result == {"status": "not_found", "message": "Prefix cluster-a/ns-1 does not exist"}

    async def test_a_real_failure_raises_execution_error(self) -> None:
        connector = MinioConnector()
        with patch.object(connector, "_run_mc_command", new_callable=AsyncMock) as mock_run:
            mock_run.return_value = ("", "connection refused", 1)
            with pytest.raises(MinioExecutionError, match="connection refused"):
                await connector.remove_prefix("offsite", "test-bucket", "cluster-a/ns-1")

    async def test_an_invalid_bucket_name_is_refused_before_any_command_runs(self) -> None:
        connector = MinioConnector()
        with (
            patch.object(connector, "_run_mc_command", new_callable=AsyncMock) as mock_run,
            pytest.raises(MinioValidationError),
        ):
            await connector.remove_prefix("offsite", "Not-Valid", "cluster-a/ns-1")

        mock_run.assert_not_called()
