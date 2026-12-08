"""Tests for opi.manager.project_manager module.

Focuses on: async correctness, command construction, edge cases in deployment processing.
"""

import ast
import inspect
import pathlib
from typing import ClassVar
from unittest.mock import AsyncMock, patch

import pytest
from opi.manager.project.aliases import generate_storage_env_vars_from_services, get_service_category_name
from opi.manager.project.argocd_sync import ArgoCDSync
from opi.manager.project_manager import ProjectManager
from opi.services.services_enums import ManagerKey
from tests import project_manager_sources


class TestGetManager:
    """The one resolver ``provision`` and the removal path both go through (RC-528): a
    service names its manager by key, not by a field of its own on the context, so this
    dict is the whole contract between a key and the instance a service actually reaches.
    """

    @pytest.mark.parametrize(
        ("manager_key", "attribute"),
        [
            (ManagerKey.MINIO, "_minio_manager"),
            (ManagerKey.SEAWEEDFS, "_seaweedfs_manager"),
            (ManagerKey.REDIS, "_redis_manager"),
            (ManagerKey.KEYCLOAK, "_keycloak_manager"),
            (ManagerKey.PVC, "_pvc_manager"),
            (ManagerKey.MAIL, "_mail_manager"),
            (ManagerKey.VAULT, "_vault_manager"),
        ],
    )
    async def test_every_plain_key_resolves_to_its_own_attribute(self, manager_key, attribute) -> None:
        manager = ProjectManager()
        assert await manager.get_manager(manager_key) is getattr(manager, attribute)

    async def test_the_database_key_goes_through_the_async_ensure(self) -> None:
        """Database is special: it is lazily built on first access rather than a plain
        attribute set in __init__, so it cannot sit in the dict with the rest."""
        manager = ProjectManager()
        db_manager = object()
        with patch.object(manager, "_ensure_database_manager", AsyncMock(return_value=db_manager)) as ensure:
            assert await manager.get_manager(ManagerKey.DATABASE) is db_manager
        ensure.assert_awaited_once_with()


class TestLooksLikeRenderFailure:
    """The manifests-endpoint body classifier that decides whether to block the deploy."""

    def test_generation_error_is_render_failure(self):
        from opi.manager.project.rollout import looks_like_render_failure

        body = (
            "Failed to load target state: failed to generate manifests in 'x': rpc error: "
            "code = Unknown desc = kustomize build failed exit status 1: may not add resource ..."
        )
        assert looks_like_render_failure(body) is True

    def test_real_manifests_endpoint_body_is_render_failure(self):
        # Exact shape from a live sandbox 500 manifests-endpoint response.
        from opi.manager.project.rollout import looks_like_render_failure

        body = (
            '{"error":"plugin sidecar failed. error generating manifests in cmp: rpc error: '
            "code = Unknown desc = error generating manifests: `/bin/bash -c ...` failed exit status 1: "
            "ERROR: Namespace 'rig-x' does not exist\"}"
        )
        assert looks_like_render_failure(body) is True

    def test_auth_or_network_error_is_not_render_failure(self):
        from opi.manager.project.rollout import looks_like_render_failure

        assert looks_like_render_failure("401 Unauthorized") is False
        assert looks_like_render_failure("connection refused") is False
        assert looks_like_render_failure("") is False
        assert looks_like_render_failure(None) is False


class TestAsyncCorrectness:
    """All calls to async functions must use await - missing await silently returns a coroutine object."""

    def test_decrypt_age_content_calls_are_awaited(self):
        """Every call to decrypt_age_content must be awaited, in project_manager and in the
        groups split out of it.

        Missing await causes the coroutine to be stringified as '<coroutine object ...>'
        instead of the actual decrypted value.
        """
        for path, source in project_manager_sources.sources():
            for i, line in enumerate(source.split("\n"), 1):
                stripped = line.strip()
                if "decrypt_age_content(" in stripped and not stripped.startswith("#"):
                    # Skip import lines
                    if "import" in stripped:
                        continue
                    assert "await" in stripped, (
                        f"{path.name} line {i}: decrypt_age_content() is async but called without await: {stripped}"
                    )


class TestTestsImportNamesWhereTheyLive:
    """No test may import a name from ``project_manager`` that only passes through it.

    ``project_manager`` imports plenty from elsewhere, and a test that takes such a name from
    there breaks the day the import goes. The name has a home module; the test imports it
    from that home.
    """

    def test_no_test_borrows_a_name_from_project_manager(self):
        defined = project_manager_sources.defined_in_project_manager()
        elsewhere = project_manager_sources.borrowed_by_project_manager()

        borrowed: list[str] = []
        for path in sorted(pathlib.Path(__file__).parent.rglob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                if not isinstance(node, ast.ImportFrom) or node.module != "opi.manager.project_manager":
                    continue
                for alias in node.names:
                    if alias.name not in defined:
                        home = elsewhere.get(alias.name, "an unknown module")
                        borrowed.append(f"{path.name} imports {alias.name}, which lives in {home}")

        assert borrowed == []


class TestExistingDeploymentWorkspace:
    """The accessor that reaches the already-opened workspaces without name mangling.

    ``_project_level_already_applied`` needs that map. Reading it as ``self.__deployment_workspaces``
    only works inside ``ProjectManager``: from another class the mangled name is a different
    attribute, and on a MagicMock host it silently answers with a mock.
    """

    def test_returns_the_opened_workspace_and_none_for_an_unknown_name(self):
        manager = ProjectManager.__new__(ProjectManager)
        workspace = object()
        manager._ProjectManager__deployment_workspaces = {"main-repo": workspace}

        assert manager.get_existing_deployment_workspace("main-repo") is workspace
        assert manager.get_existing_deployment_workspace("other-repo") is None

    @pytest.mark.asyncio
    async def test_already_applied_is_false_without_an_opened_workspace(self):
        """Without a workspace there is nothing to compare the applied revision against."""
        manager = ProjectManager.__new__(ProjectManager)
        manager._ProjectManager__deployment_workspaces = {}
        manager._project_level_manifests_changed = False
        manager._project_level_repo = "main-repo"
        manager._project_level_path = "sandboxed-local/demo/project"

        assert await ArgoCDSync(manager)._project_level_already_applied("demo-project") is False


class TestResolveDeploymentFilter:
    """The single/plural deployment-filter normalizer underpins scoped redeploys."""

    def test_none_when_both_absent(self):
        from opi.services.project_utils import resolve_deployment_filter

        assert resolve_deployment_filter(None, None) is None

    def test_single_name_wraps_to_list(self):
        from opi.services.project_utils import resolve_deployment_filter

        assert resolve_deployment_filter("dev", None) == ["dev"]

    def test_list_takes_precedence_over_single(self):
        from opi.services.project_utils import resolve_deployment_filter

        assert resolve_deployment_filter("dev", ["a", "b"]) == ["a", "b"]

    def test_empty_list_preserved_not_collapsed_to_none(self):
        """Empty list means 'zero deployments', must not become None ('all')."""
        from opi.services.project_utils import resolve_deployment_filter

        assert resolve_deployment_filter("dev", []) == []


class TestGetDeploymentsListFilter:
    """get_deployments honors an explicit list, with empty = zero (not all)."""

    @staticmethod
    def _deps():
        from opi.core.config import settings

        return [{"name": n, "namespace": "p", "cluster": settings.CLUSTER_MANAGER} for n in ("a", "b", "c")]

    @pytest.mark.asyncio
    async def test_list_filters_to_subset(self):
        from unittest.mock import AsyncMock, patch

        pm = ProjectManager.__new__(ProjectManager)
        with patch.object(
            ProjectManager, "get_contents", new=AsyncMock(return_value={"name": "p", "deployments": self._deps()})
        ):
            result = await pm.get_deployments(deployment_names=["a", "c"])
        assert [d["name"] for d in result] == ["a", "c"]

    @pytest.mark.asyncio
    async def test_empty_list_yields_zero(self):
        from unittest.mock import AsyncMock, patch

        pm = ProjectManager.__new__(ProjectManager)
        with patch.object(
            ProjectManager, "get_contents", new=AsyncMock(return_value={"name": "p", "deployments": self._deps()})
        ):
            result = await pm.get_deployments(deployment_names=[])
        assert result == []

    @pytest.mark.asyncio
    async def test_none_yields_all(self):
        from unittest.mock import AsyncMock, patch

        pm = ProjectManager.__new__(ProjectManager)
        with patch.object(
            ProjectManager, "get_contents", new=AsyncMock(return_value={"name": "p", "deployments": self._deps()})
        ):
            result = await pm.get_deployments()
        assert [d["name"] for d in result] == ["a", "b", "c"]


class TestMissingFStrings:
    """Strings with {var} placeholders must be f-strings, otherwise the variable is not interpolated."""

    def test_storage_type_error_includes_actual_type(self):
        """ValueError for unknown storage type must include the actual type value, not literal '{storage_type}'."""
        with pytest.raises(ValueError, match="bogus_type"):
            generate_storage_env_vars_from_services([{"mount-path": "/data", "type": "bogus_type"}])

    def test_no_deployments_warning_includes_project_name(self):
        """Log strings with {var} placeholders must use f-string prefix to interpolate variables."""
        source = inspect.getsource(ProjectManager.check_and_create_sops_secrets_in_namespaces)
        # Find the warning log line about no deployments
        for line in source.split("\n"):
            stripped = line.strip()
            if "No deployments found in project" in stripped and "logger" in stripped:
                # The string should be an f-string so {project_name} gets interpolated
                assert 'f"' in stripped or "f'" in stripped, (
                    f"Missing f-prefix on string with {{project_name}} placeholder: {stripped}"
                )


class TestServiceCategoryMapping:
    """Regression tests for get_service_category_name.

    The category map is consumed by alias categorisation
    (``aliases.categorize_alias``). Because RedisVariables / DatabaseVariables
    are shared between the regular and NAMESPACE_* service definitions, the
    var_to_service lookup ends up keyed by whichever variant comes last in
    SERVICE_DEFINITIONS dict iteration order. If both variants don't collapse
    to the same category name, aliases referencing those vars silently route
    to a bucket no project consumes (e.g. "namespace-redis") and are dropped.
    """

    def test_redis_and_namespace_redis_collapse_to_redis_category(self):
        from opi.services.services_enums import ServiceType

        assert get_service_category_name(ServiceType.REDIS) == "redis"
        assert get_service_category_name(ServiceType.NAMESPACE_REDIS) == "redis"

    def test_postgresql_and_namespace_postgresql_collapse_to_database_category(self):
        from opi.services.services_enums import ServiceType

        assert get_service_category_name(ServiceType.POSTGRESQL_DATABASE) == "database"
        assert get_service_category_name(ServiceType.NAMESPACE_POSTGRESQL_DATABASE) == "database"

    def test_minio_and_seaweedfs_collapse_to_minio_category(self):
        """seaweedfs-storage hergebruikt MinIOVariables, dus dezelfde val als redis.

        Zonder de collapse routeert een alias op $OBJECT_STORE_HOST naar de bucket
        "seaweedfs-storage" en verdwijnt hij stil uit het minio-secret, ook bij een
        bestaand project dat seaweedfs niet eens gebruikt.
        """
        from opi.services.services_enums import ServiceType

        assert get_service_category_name(ServiceType.MINIO_STORAGE) == "minio"
        assert get_service_category_name(ServiceType.SEAWEEDFS_STORAGE) == "minio"


def _valid_project_for_save() -> dict:
    """A minimal schema-valid project used by the central-save tests."""
    return {
        "name": "valid-project",
        "description": "A valid project",
        "clusters": ["local", "odcn-production"],
        "users": [{"email": "admin@rijksoverheid.nl", "roles": ["admin", "ops"]}],
        "repositories": [
            {
                "name": "main-repo",
                "url": "ssh://git@host.docker.internal:2222/srv/git/valid.git",
                "branch": "main",
                "path": "infra",
            }
        ],
        "components": [
            {
                "name": "frontend",
                "type": "deployment",
                "ports": {"inbound": [8080], "outbound": [443]},
                # No v1 `storage:` block: that form only lives in the v1 schema now
                # (RC-32), and this fixture is meant to be valid at the latest version.
                "services": [
                    {
                        "reference": "persistent-storage",
                        "config": [{"name": "data", "mount-path": "/data", "size": "10Gi"}],
                    }
                ],
            }
        ],
        "deployments": [
            {
                "name": "productie",
                "cluster": "odcn-production",
                "namespace": "valid-project",
                "repository": "main-repo",
                "components": [{"reference": "frontend", "image": "nginx:latest"}],
            }
        ],
    }


class TestSaveAndCommitProjectValidation:
    """save_and_commit_project must validate schema + structural integrity BEFORE any write/commit.

    The persist path now runs inside GitProjectStore, so these tests drive a real
    store wired to a fake git connector: the validate-before-write ordering, the
    single commit, and the cache write-through are all exercised for real rather
    than asserted against a mock of the thing under test.
    """

    @staticmethod
    def _store_with(git, tmp_path):
        """A real GitProjectStore whose only fake part is the git connector."""
        from opi.services.project_store import GitProjectStore

        store = GitProjectStore(working_dir=str(tmp_path))

        async def _get_connector():
            return git

        store.get_connector = _get_connector
        return store

    @staticmethod
    def _fake_git():
        from unittest.mock import AsyncMock

        git = AsyncMock()
        # No prior committed version: `before` is None and nothing is migrated.
        git.show_file_at = AsyncMock(return_value=None)
        git.get_local_commit_hash = AsyncMock(return_value="deadbeef")
        # The store builds a commit from git objects instead of writing into a working
        # tree, so build_commit is the thing that must (not) happen.
        git.build_commit = AsyncMock(return_value="newcommit")
        return git

    @pytest.mark.asyncio
    async def test_schema_invalid_dict_raises_and_never_commits(self, tmp_path):
        """A schema violation must abort before the file write and the commit run."""
        from unittest.mock import patch

        from opi.services.project_schema import ProjectSchemaError

        pm = ProjectManager.__new__(ProjectManager)
        pm._project_file_relative_path = "projects/valid-project.yaml"

        git = self._fake_git()
        invalid = _valid_project_for_save()
        invalid["name"] = 123  # schema requires a string

        with (
            patch("opi.manager.project_manager.get_project_store", return_value=self._store_with(git, tmp_path)),
            patch("opi.services.project_store.get_project_service") as svc_mock,
            pytest.raises(ProjectSchemaError),
        ):
            await pm.save_and_commit_project(invalid, "msg")

        git.build_commit.assert_not_awaited()
        git.push_changes.assert_not_awaited()
        svc_mock.return_value.load_project_from_data.assert_not_called()

    @pytest.mark.asyncio
    async def test_structural_dangling_reference_raises(self):
        """A deployment referencing an undefined component is a structural rejection."""
        from opi.services.project_schema import ProjectIntegrityError

        pm = ProjectManager.__new__(ProjectManager)
        project = _valid_project_for_save()
        project["deployments"][0]["components"] = [{"reference": "ghost", "image": "nginx:latest"}]

        with pytest.raises(ProjectIntegrityError):
            await pm._validate_structural_integrity(project)

    @pytest.mark.asyncio
    async def test_structural_duplicate_component_raises(self):
        """Two components with the same name is a structural rejection."""
        from opi.services.project_schema import ProjectIntegrityError

        pm = ProjectManager.__new__(ProjectManager)
        project = _valid_project_for_save()
        project["components"].append({"name": "frontend", "type": "deployment"})

        with pytest.raises(ProjectIntegrityError):
            await pm._validate_structural_integrity(project)

    @pytest.mark.asyncio
    async def test_valid_dict_commits_once_and_refreshes_cache(self, tmp_path):
        """A valid dict is written once, committed once, and refreshes the read-only cache."""
        from unittest.mock import AsyncMock, patch

        pm = ProjectManager.__new__(ProjectManager)
        pm._project_file_relative_path = "projects/valid-project.yaml"

        git = self._fake_git()
        valid = _valid_project_for_save()

        with (
            patch("opi.services.project_store.validate_project_structure", new=AsyncMock()),
            patch("opi.manager.project_manager.get_project_store", return_value=self._store_with(git, tmp_path)),
            patch("opi.services.project_store.get_project_service") as svc_mock,
        ):
            await pm.save_and_commit_project(valid, "Add component")

        git.build_commit.assert_awaited_once()
        assert git.build_commit.await_args.args[1] == "Add component"
        git.push_changes.assert_awaited_once()
        svc_mock.return_value.load_project_from_data.assert_called_once()

    @pytest.mark.asyncio
    async def test_validation_happens_before_the_commit_is_built(self, tmp_path):
        """Ordering guard: nothing is committed until validation has passed.

        The write and the commit are one operation now (the content goes straight into a
        git object), so the ordering that still carries meaning is validate -> build ->
        push: an invalid project must never reach an object, let alone the remote.
        """
        from unittest.mock import AsyncMock, patch

        pm = ProjectManager.__new__(ProjectManager)
        pm._project_file_relative_path = "projects/valid-project.yaml"

        order: list[str] = []
        git = self._fake_git()
        git.build_commit = AsyncMock(side_effect=lambda *a, **k: (order.append("build"), "newcommit")[1])
        git.push_changes = AsyncMock(side_effect=lambda *a, **k: order.append("push"))
        valid = _valid_project_for_save()

        with (
            patch(
                "opi.services.project_store.validate_project_structure",
                new=AsyncMock(side_effect=lambda *a, **k: order.append("validate")),
            ),
            patch("opi.manager.project_manager.get_project_store", return_value=self._store_with(git, tmp_path)),
            patch("opi.services.project_store.get_project_service"),
        ):
            await pm.save_and_commit_project(valid, "Add component")

        assert order == ["validate", "build", "push"]

    @pytest.mark.asyncio
    async def test_refresh_cache_false_skips_cache_load(self, tmp_path):
        """refresh_cache=False still commits but does not touch the in-memory cache."""
        from unittest.mock import AsyncMock, patch

        pm = ProjectManager.__new__(ProjectManager)
        pm._project_file_relative_path = "projects/valid-project.yaml"

        git = self._fake_git()
        valid = _valid_project_for_save()

        with (
            patch("opi.services.project_store.validate_project_structure", new=AsyncMock()),
            patch("opi.manager.project_manager.get_project_store", return_value=self._store_with(git, tmp_path)),
            patch("opi.services.project_store.get_project_service") as svc_mock,
        ):
            await pm.save_and_commit_project(valid, "Add component", refresh_cache=False)

        git.build_commit.assert_awaited_once()
        svc_mock.return_value.load_project_from_data.assert_not_called()

    @pytest.mark.asyncio
    async def test_enforce_validation_false_commits_despite_structural_failure(self, tmp_path):
        """Trusted background mutators (enforce_validation=False) persist even when the
        project has pre-existing structural drift; validation runs but only warns."""
        from unittest.mock import AsyncMock, patch

        from opi.services.project_schema import ProjectIntegrityError

        pm = ProjectManager.__new__(ProjectManager)
        pm._project_file_relative_path = "projects/valid-project.yaml"

        git = self._fake_git()
        valid = _valid_project_for_save()

        with (
            patch(
                "opi.services.project_store.validate_project_structure",
                new=AsyncMock(side_effect=ProjectIntegrityError("pre-existing drift")),
            ),
            patch("opi.manager.project_manager.get_project_store", return_value=self._store_with(git, tmp_path)),
            patch("opi.services.project_store.get_project_service"),
        ):
            await pm.save_and_commit_project(valid, "auto-tune", enforce_validation=False)

        git.build_commit.assert_awaited_once()
        git.push_changes.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_enforce_validation_true_aborts_on_structural_failure(self, tmp_path):
        """A user-driven edit that introduces drift is rejected before any write."""
        from unittest.mock import AsyncMock, patch

        from opi.services.project_schema import ProjectIntegrityError

        pm = ProjectManager.__new__(ProjectManager)
        pm._project_file_relative_path = "projects/valid-project.yaml"

        git = self._fake_git()
        valid = _valid_project_for_save()

        with (
            patch(
                "opi.services.project_store.validate_project_structure",
                new=AsyncMock(side_effect=ProjectIntegrityError("introduced drift")),
            ),
            patch("opi.manager.project_manager.get_project_store", return_value=self._store_with(git, tmp_path)),
            patch("opi.services.project_store.get_project_service"),
            pytest.raises(ProjectIntegrityError),
        ):
            await pm.save_and_commit_project(valid, "user edit")

        git.build_commit.assert_not_awaited()
        git.push_changes.assert_not_awaited()


class TestUnmarkProvisionedDeployment:
    """RC-552 B6-B7: a deployment that is provisioned again drops its own marks, and only
    the ones whose resource this project file claims again."""

    PROJECT: ClassVar[dict] = {
        "name": "myproject",
        "deployments": [
            {"name": "main", "cluster": "local", "namespace": "myproject", "services": []},
        ],
    }
    DEPLOYMENT: ClassVar[dict] = PROJECT["deployments"][0]

    def _mark(self, resource_type: str, resource_name: str) -> dict:
        return {"resource_type": resource_type, "resource_name": resource_name}

    @pytest.mark.asyncio
    async def test_a_mark_whose_resource_is_expected_again_is_unmarked(self) -> None:
        pm = ProjectManager.__new__(ProjectManager)
        service = AsyncMock()
        service.get_marks_for_deployment = AsyncMock(return_value=[self._mark("namespace", "local-myproject")])

        with (
            patch("opi.manager.project_manager.marking_service", AsyncMock(return_value=service)),
            patch(
                "opi.manager.project_manager.build_expected_resources",
                return_value={"namespace": {("local-myproject", "local")}},
            ),
        ):
            await pm._unmark_provisioned_deployment(self.PROJECT, self.DEPLOYMENT)

        service.unmark_resource.assert_awaited_once_with("namespace", "local-myproject", "local")

    @pytest.mark.asyncio
    async def test_a_mark_not_in_the_expected_set_is_left(self) -> None:
        """A mark whose resource this project file does not claim (anymore) is left for the
        reconciliation, not dropped here."""
        pm = ProjectManager.__new__(ProjectManager)
        service = AsyncMock()
        service.get_marks_for_deployment = AsyncMock(return_value=[self._mark("namespace", "local-myproject")])

        with (
            patch("opi.manager.project_manager.marking_service", AsyncMock(return_value=service)),
            patch("opi.manager.project_manager.build_expected_resources", return_value={"namespace": set()}),
        ):
            await pm._unmark_provisioned_deployment(self.PROJECT, self.DEPLOYMENT)

        service.unmark_resource.assert_not_called()

    @pytest.mark.asyncio
    async def test_marks_are_scoped_to_this_deployment(self) -> None:
        """Only the marks of this (project, deployment, cluster) are even fetched - a mark
        of another deployment is never touched here."""
        pm = ProjectManager.__new__(ProjectManager)
        service = AsyncMock()
        service.get_marks_for_deployment = AsyncMock(return_value=[])

        with (
            patch("opi.manager.project_manager.marking_service", AsyncMock(return_value=service)),
            patch("opi.manager.project_manager.build_expected_resources", return_value={}),
        ):
            await pm._unmark_provisioned_deployment(self.PROJECT, self.DEPLOYMENT)

        service.get_marks_for_deployment.assert_awaited_once_with("myproject", "main", "local")
        service.unmark_resource.assert_not_called()

    @pytest.mark.asyncio
    async def test_no_marking_service_does_nothing(self) -> None:
        pm = ProjectManager.__new__(ProjectManager)

        with patch("opi.manager.project_manager.marking_service", AsyncMock(return_value=None)):
            await pm._unmark_provisioned_deployment(self.PROJECT, self.DEPLOYMENT)

    @pytest.mark.asyncio
    async def test_an_unmarked_resource_gets_an_audit_row(self) -> None:
        """RC-554: the unmark during provisioning gets the same audit row as the
        reconciliation's own unmark, with the actor of this provisioning run."""
        pm = ProjectManager.__new__(ProjectManager)
        service = AsyncMock()
        mark = self._mark("namespace", "local-myproject")
        service.get_marks_for_deployment = AsyncMock(return_value=[mark])

        with (
            patch("opi.manager.project_manager.marking_service", AsyncMock(return_value=service)),
            patch(
                "opi.manager.project_manager.build_expected_resources",
                return_value={"namespace": {("local-myproject", "local")}},
            ),
            patch("opi.manager.project_manager.record_mark_outcome", AsyncMock()) as record_mock,
        ):
            await pm._unmark_provisioned_deployment(self.PROJECT, self.DEPLOYMENT)

        record_mock.assert_awaited_once_with(mark, "unmarked")

    @pytest.mark.asyncio
    async def test_an_unreachable_marks_database_does_not_raise(self) -> None:
        """Provisioning must not fail because the marks database is down; the reconciliation
        drops the mark later instead."""
        from sqlalchemy.exc import SQLAlchemyError

        pm = ProjectManager.__new__(ProjectManager)
        service = AsyncMock()
        service.get_marks_for_deployment = AsyncMock(side_effect=SQLAlchemyError("no connection"))

        with patch("opi.manager.project_manager.marking_service", AsyncMock(return_value=service)):
            await pm._unmark_provisioned_deployment(self.PROJECT, self.DEPLOYMENT)

        service.unmark_resource.assert_not_called()
