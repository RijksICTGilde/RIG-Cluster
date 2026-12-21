"""Which revision of an Application each wait judges against.

R3 of ``docs/development/wanneer-een-wijziging-live-is.md`` wants one rule: our commit or a
descendant of it, on the rolled-out revision. Three places answer it differently today.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from opi.manager.argo_manager import ExpectedRevision
from opi.manager.project.argocd_sync import ArgoCDSync
from opi.services.argocd_operation import read_sync_operation
from tests.rollout_contract.conftest import argo_application

OUR_COMMIT = "a" * 40
LATER_COMMIT = "b" * 40


def _sync_host() -> MagicMock:
    """A ProjectManager stand-in with only what the ArgoCD waits reach for."""
    host = MagicMock()
    host.get_name = AsyncMock(return_value="wies")
    return host


@pytest.mark.contract_deviation("D3")
async def test_umbrella_watcher_needs_our_exact_commit_and_refreshes_again_on_a_descendant(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A commit of another task after ours leaves the watcher poking until it runs out."""
    monkeypatch.setattr("opi.manager.project.argocd_sync.UMBRELLA_REFRESH_MAX_ATTEMPTS", 3)
    monkeypatch.setattr("opi.manager.project.argocd_sync.UMBRELLA_REFRESH_MIN_INTERVAL_SECONDS", 0)
    connector = AsyncMock()
    connector.refresh_application = AsyncMock(return_value="2026-12-18T12:00:00Z")
    connector.get_application_status = AsyncMock(
        return_value=argo_application(name="user-applications", compared_revisions=[LATER_COMMIT])
    )

    await ArgoCDSync(_sync_host())._keep_umbrella_refreshed(connector, OUR_COMMIT)

    assert connector.refresh_application.await_count == 3, "a descendant never stops the watcher"


async def test_the_umbrella_watcher_stops_on_our_own_commit() -> None:
    """One refresh is enough once the compared revision IS ours."""
    connector = AsyncMock()
    connector.refresh_application = AsyncMock(return_value="2026-12-18T12:00:00Z")
    connector.get_application_status = AsyncMock(
        return_value=argo_application(name="user-applications", compared_revisions=[OUR_COMMIT])
    )

    await ArgoCDSync(_sync_host())._keep_umbrella_refreshed(connector, OUR_COMMIT)

    assert connector.refresh_application.await_count == 1


async def test_expected_revision_accepts_a_descendant_of_our_commit() -> None:
    """The deployments repository is shared, so a later commit counts as applied."""
    repo = MagicMock()
    repo.is_ancestor = AsyncMock(return_value=True)
    expected = ExpectedRevision(commit=OUR_COMMIT, repo=repo, credentials=MagicMock())

    assert await expected.is_applied(argo_application(compared_revision=LATER_COMMIT)) is True
    repo.is_ancestor.assert_awaited_once()


@pytest.mark.contract_deviation("D3")
async def test_expected_revision_reads_the_compared_and_not_the_rolled_out_revision() -> None:
    """Compared is not rolled out: ArgoCD can compare a revision it never applied."""
    repo = MagicMock()
    repo.is_ancestor = AsyncMock(return_value=False)
    expected = ExpectedRevision(commit=OUR_COMMIT, repo=repo, credentials=MagicMock())
    application = argo_application(compared_revision=LATER_COMMIT, rolled_out_revision=OUR_COMMIT)

    assert read_sync_operation(application).revision == OUR_COMMIT
    assert await expected.is_applied(application) is False, "our commit is rolled out and still not applied"


@pytest.mark.contract_deviation("D3")
async def test_project_level_skip_reads_sync_revision_and_ignores_revisions() -> None:
    """A multi-source Application reports its revisions in ``revisions``; the skip misses them."""
    workspace = MagicMock()
    workspace.path_unchanged_since = AsyncMock(return_value=True)
    host = _sync_host()
    host._project_level_manifests_changed = False
    host._project_level_repo = "deployments"
    host._project_level_path = "wies/project"
    host.get_existing_deployment_workspace = MagicMock(return_value=workspace)
    connector = AsyncMock()
    connector.get_application_status = AsyncMock(
        return_value=argo_application(name="wies-project", compared_revisions=[OUR_COMMIT])
    )

    with patch("opi.manager.project.argocd_sync.create_argo_connector", return_value=connector):
        assert await ArgoCDSync(host)._project_level_already_applied("wies-project") is True

    workspace.path_unchanged_since.assert_awaited_once_with("", "wies/project")
