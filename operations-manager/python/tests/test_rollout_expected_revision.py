"""The commit ``DeploymentRollout`` expects ArgoCD to apply this round (RC-584).

Without a workspace, or without a commit to point at, the wait falls back to judging pods
regardless of revision freshness, exactly as before RC-584.
"""

from __future__ import annotations

from unittest.mock import MagicMock

from opi.connectors.git_repo import WriteResult
from opi.manager.argo_manager import ExpectedRevision
from opi.manager.project.rollout import DeploymentRollout

DEPLOYMENT = {"repository": "main-repo"}


def _workspace(*, last_write: WriteResult | None, base_ref: str) -> MagicMock:
    workspace = MagicMock()
    workspace.last_write = last_write
    workspace.base_ref = base_ref
    return workspace


def test_none_without_an_opened_workspace() -> None:
    """A deployment path that never wrote to the deployments repo gets the old behaviour."""
    host = MagicMock()
    host.get_existing_deployment_workspace.return_value = None
    rollout = DeploymentRollout(host=host)

    assert rollout._expected_revision(DEPLOYMENT) is None
    host.get_existing_deployment_workspace.assert_called_once_with("main-repo")


def test_uses_the_committed_write_when_there_is_one() -> None:
    """A write that actually committed is the commit to wait for, not the stale base_ref."""
    workspace = _workspace(last_write=WriteResult(ref="cccccc", committed=True), base_ref="aaaaaa")
    host = MagicMock()
    host.get_existing_deployment_workspace.return_value = workspace
    rollout = DeploymentRollout(host=host)

    expected = rollout._expected_revision(DEPLOYMENT)

    assert expected is not None
    assert expected.commit == "cccccc"
    assert expected.repo is workspace.repo
    assert expected.credentials is workspace.credentials


def test_falls_back_to_base_ref_when_the_write_changed_nothing() -> None:
    """Nothing to commit (``committed=False``) means HEAD never moved: wait for base_ref.

    ``WriteResult.ref`` on an uncommitted write is the parent commit, not a new one, so it
    must not be the one judged: that is why ``base_ref`` differs from it here.
    """
    workspace = _workspace(last_write=WriteResult(ref="aaaaaa", committed=False), base_ref="bbbbbb")
    host = MagicMock()
    host.get_existing_deployment_workspace.return_value = workspace
    rollout = DeploymentRollout(host=host)

    expected = rollout._expected_revision(DEPLOYMENT)

    assert expected is not None
    assert expected.commit == "bbbbbb"


def test_falls_back_to_base_ref_before_any_write_happened() -> None:
    """A workspace that is open but has not written yet has no ``last_write``."""
    workspace = _workspace(last_write=None, base_ref="aaaaaa")
    host = MagicMock()
    host.get_existing_deployment_workspace.return_value = workspace
    rollout = DeploymentRollout(host=host)

    expected = rollout._expected_revision(DEPLOYMENT)

    assert expected is not None
    assert expected.commit == "aaaaaa"


def test_none_when_there_is_no_commit_to_point_at() -> None:
    """A workspace that never resolved a base_ref (and never wrote) proves nothing."""
    workspace = _workspace(last_write=None, base_ref="")
    host = MagicMock()
    host.get_existing_deployment_workspace.return_value = workspace
    rollout = DeploymentRollout(host=host)

    assert rollout._expected_revision(DEPLOYMENT) is None


def test_none_when_the_deployment_has_no_repository() -> None:
    host = MagicMock()
    host.get_existing_deployment_workspace.return_value = None
    rollout = DeploymentRollout(host=host)

    assert rollout._expected_revision({}) is None
    host.get_existing_deployment_workspace.assert_called_once_with("")


def test_returns_an_expected_revision_instance() -> None:
    workspace = _workspace(last_write=WriteResult(ref="cccccc", committed=True), base_ref="aaaaaa")
    host = MagicMock()
    host.get_existing_deployment_workspace.return_value = workspace
    rollout = DeploymentRollout(host=host)

    assert isinstance(rollout._expected_revision(DEPLOYMENT), ExpectedRevision)
