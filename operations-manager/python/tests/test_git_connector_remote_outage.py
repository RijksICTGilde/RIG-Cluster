"""The clone of GitConnector against an unreachable or refusing git server (RC-608).

The fallback strategies only make sense for a branch that is not there: against a server
that cannot be reached they run into the same wall, and they used to clone into the working
directory the failed attempt had already filled.
"""

from unittest.mock import AsyncMock, patch

import pytest
from opi.connectors.git import GitConnector, GitRemoteUnavailableError

_DNS_FAILURE = (
    "Cloning into '.'...\n"
    "fatal: unable to access 'https://github.com/RijksICTGilde/zad-projects.git/': "
    "Could not resolve host: github.com"
)
_AUTH_FAILURE = "fatal: Authentication failed for 'https://github.com/RijksICTGilde/zad-projects.git/'"
_MISSING_BRANCH = "fatal: Remote branch main not found in upstream origin"


def _connector(working_dir: str) -> GitConnector:
    return GitConnector(
        repo_url="https://github.com/RijksICTGilde/zad-projects.git",
        branch="main",
        working_dir=working_dir,
    )


@pytest.mark.asyncio
async def test_a_half_clone_does_not_block_the_next_strategy(tmp_path) -> None:
    """Strategy 1 leaves files behind; strategy 3 still gets an empty directory."""
    connector = _connector(str(tmp_path))
    empty_on_entry: list[bool] = []

    async def clone(cmd: list[str], cwd: str | None = None) -> tuple[str, str, int]:
        empty_on_entry.append(not any(tmp_path.iterdir()))
        (tmp_path / ".git").mkdir(exist_ok=True)
        if len(empty_on_entry) == 1:
            return "", _MISSING_BRANCH, 128
        return "", "", 0

    with (
        patch.object(connector, "_get_remote_default_branch", new=AsyncMock(return_value="main")),
        patch.object(connector, "_ensure_correct_branch", new=AsyncMock()),
        patch.object(connector, "_run_git_command", new=clone),
    ):
        await connector.ensure_repo_cloned()

    assert empty_on_entry == [True, True], "every strategy starts in an empty directory"


@pytest.mark.asyncio
async def test_an_unreachable_server_skips_the_fallbacks_and_is_retried(tmp_path) -> None:
    connector = _connector(str(tmp_path))
    clone = AsyncMock(return_value=("", _DNS_FAILURE, 128))

    with (
        patch.object(connector, "_get_remote_default_branch", new=AsyncMock(return_value="main")),
        patch.object(connector, "_run_git_command", new=clone),
        patch("opi.connectors.git.GIT_RETRY_BUDGET_SECONDS", 0.01),
        pytest.raises(GitRemoteUnavailableError) as caught,
    ):
        await connector.ensure_repo_cloned()

    assert clone.await_count == 2, "one retry inside the budget, and no fallback strategies"
    message = str(caught.value)
    assert "is niet bereikbaar, ook niet na herhalen" in message
    assert "Could not resolve host: github.com" in message
    assert "\n" not in message


@pytest.mark.asyncio
async def test_refused_credentials_are_not_retried(tmp_path) -> None:
    """Repeating a refusal changes nothing, and the fallbacks are refused just the same."""
    connector = _connector(str(tmp_path))
    clone = AsyncMock(return_value=("", _AUTH_FAILURE, 128))

    with (
        patch.object(connector, "_get_remote_default_branch", new=AsyncMock(return_value="main")),
        patch.object(connector, "_run_git_command", new=clone),
        pytest.raises(RuntimeError) as caught,
    ):
        await connector.ensure_repo_cloned()

    assert not isinstance(caught.value, GitRemoteUnavailableError)
    assert clone.await_count == 1
    assert "weigert de inloggegevens van OPI" in str(caught.value)
