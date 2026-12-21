"""RC-515: a project picks PostgreSQL 17 or 18 when it adds the shared database.

What is measured here: the four guards (allowed set, availability per cluster, fixed once
set, not on a dedicated cluster), which server the version points at, the tenant egress
rule, and the sweep over both servers.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from opi.core.cluster_config import (
    CLUSTER_CONFIG,
    get_database_server,
    get_ops_egress,
    postgres_versions_on_cluster,
)
from opi.forms.visualizers.bridge import editable_to_form_field
from opi.forms.visualizers.providers import PostgresVersionOptionsProvider
from opi.services.catalog.config_settings import SettingError, check_setting_changes
from opi.services.catalog.postgresql_database.config_model import PostgresqlDatabaseProjectConfig
from opi.services.catalog.postgresql_database.version import (
    POSTGRES_VERSION,
    validate_dedicated_postgres_image,
    validate_postgres_version,
)
from opi.services.catalog.postgresql_database.visualizers import POSTGRES_VERSION_FIELD
from opi.services.postgres_scope import postgres_version
from opi.services.project_schema import ProjectIntegrityError
from opi.services.project_validation import validate_service_setting_changes
from opi.services.services import service_entry_name

from forms.test_modal_noop_roundtrip import _project as _sweep_project
from forms.test_modal_noop_roundtrip import _roundtrip

DATABASE = "postgresql-database"
CLUSTER = "odcn-production"
PG17_HOST = "rig-db-rw.rig-prd-operations.svc.cluster.local"
PG18_HOST = "rig-db18-rw.rig-prd-operations.svc.cluster.local"


def _project(config: dict[str, Any] | None = None, *, service: bool = True, cluster: str = CLUSTER) -> dict[str, Any]:
    """A project with the database service, bare when ``config`` is None."""
    if not service:
        entries: list[Any] = []
    elif config is None:
        entries = [DATABASE]
    else:
        entries = [{DATABASE: {"config": config}}]
    return {
        "name": "proj",
        "clusters": [cluster],
        "services": entries,
        "deployments": [{"name": "test", "cluster": cluster}],
    }


class TestTheModel:
    def test_a_project_without_the_field_is_on_17(self) -> None:
        assert PostgresqlDatabaseProjectConfig.model_validate({}).root.version == "17"
        assert postgres_version(_project()) == "17"

    def test_18_is_a_valid_value(self) -> None:
        assert postgres_version(_project({"version": "18"})) == "18"

    def test_an_unknown_version_is_refused(self) -> None:
        with pytest.raises(ValueError, match="version"):
            PostgresqlDatabaseProjectConfig.model_validate({"version": "16"})

    def test_a_dedicated_cluster_takes_a_version_too(self) -> None:
        """It decides the image of that cluster (RC-550)."""
        model = PostgresqlDatabaseProjectConfig.model_validate({"scope": "project", "version": "18"})
        assert model.root.version == "18"

    def test_a_project_without_the_service_answers_the_default(self) -> None:
        assert postgres_version(_project(service=False)) == "17"


class TestTheVersionIsFixedOnceSet:
    """``POSTGRES_VERSION.locked``, judged by ``check_setting_changes`` on every write road."""

    def _change(self, previous: dict[str, Any] | None, new: dict[str, Any] | None, **kwargs: bool) -> None:
        validate_service_setting_changes(_project(previous, **kwargs), _project(new))

    def test_17_to_18_is_refused(self) -> None:
        with pytest.raises(ProjectIntegrityError, match="ligt vast"):
            self._change({"version": "17"}, {"version": "18"})

    def test_a_file_without_the_field_may_spell_out_17(self) -> None:
        """Absent means 17 on both sides, so writing it out changes nothing."""
        self._change(None, {"version": "17"})

    def test_a_file_without_the_field_may_not_become_18(self) -> None:
        with pytest.raises(ProjectIntegrityError, match="ligt vast"):
            self._change(None, {"version": "18"})

    def test_dropping_the_field_off_an_18_project_is_refused(self) -> None:
        """Leaving it out would move the project back to 17, onto an empty database."""
        with pytest.raises(ProjectIntegrityError, match="ligt vast"):
            self._change({"version": "18"}, None)

    def test_the_same_version_is_no_change(self) -> None:
        self._change({"version": "18"}, {"version": "18"})

    def test_a_service_that_was_not_there_may_pick_18(self) -> None:
        """Adding the database is not a change: there is no previous block to judge.

        Removing the service and adding it back in a LATER save therefore picks freshly; in
        one save the entry is on both sides and the lock holds.
        """
        self._change({"version": "18"}, {"version": "18"}, service=False)

    def test_the_lock_rides_on_the_declaration_and_not_on_the_type(self) -> None:
        """Any ConfigSetting can carry it, so ``judges_changes`` sees it for all of them."""
        assert POSTGRES_VERSION.locked
        assert POSTGRES_VERSION.judges_changes
        assert POSTGRES_VERSION.locked in POSTGRES_VERSION.latitude()
        with pytest.raises(SettingError, match="ligt vast"):
            check_setting_changes([POSTGRES_VERSION], {"version": "17"}, {"version": "18"}, POSTGRES_VERSION.layers[0])


def _drop_18(monkeypatch: pytest.MonkeyPatch) -> str:
    """Take PostgreSQL 18 out of the test cluster's server list, as a cluster without one."""
    servers = {k: v for k, v in CLUSTER_CONFIG[CLUSTER]["postgres_servers"].items() if k != "18"}
    monkeypatch.setitem(CLUSTER_CONFIG, CLUSTER, CLUSTER_CONFIG[CLUSTER] | {"postgres_servers": servers})
    return CLUSTER


class TestAvailabilityPerCluster:
    @pytest.fixture
    def cluster_without_18(self, monkeypatch: pytest.MonkeyPatch) -> str:
        return _drop_18(monkeypatch)

    def test_every_configured_cluster_offers_18_today(self) -> None:
        assert all("18" in postgres_versions_on_cluster(name) for name in CLUSTER_CONFIG)

    def test_18_on_a_cluster_without_it_is_refused(self, cluster_without_18: str) -> None:
        assert postgres_versions_on_cluster(cluster_without_18) == ("17",)
        assert validate_postgres_version(_project({"version": "18"})) == [
            f"PostgreSQL 18 is op cluster '{cluster_without_18}' nog niet beschikbaar"
        ]

    def test_17_stays_available_there(self, cluster_without_18: str) -> None:
        assert validate_postgres_version(_project({"version": "17"})) == []
        assert validate_postgres_version(_project()) == []

    def test_the_wizard_does_not_offer_it_there(self, cluster_without_18: str) -> None:
        options = PostgresVersionOptionsProvider(yaml_data=_project()).get_options()
        assert [option["value"] for option in options] == ["17"]

    def test_an_unknown_cluster_name_is_another_check(self) -> None:
        assert validate_postgres_version(_project({"version": "18"}, cluster="geen-cluster")) == []

    def test_the_service_itself_reports_it(self, cluster_without_18: str) -> None:
        """The hook the wizard, the API and a hand-edited file all reach at the save."""
        from opi.services.registry import get_service
        from opi.services.services_enums import ServiceType

        errors = get_service(ServiceType.POSTGRESQL_DATABASE).validate_project(_project({"version": "18"}))
        assert errors == [f"PostgreSQL 18 is op cluster '{cluster_without_18}' nog niet beschikbaar"]


class TestTheWizardFieldReachesTheRenderContext:
    """``existing_services`` has to travel from ``editable_to_form_field`` into both the
    provider (``bridge.py``'s ``option_context``) and the readonly rule, not only work when
    the provider is called directly. Every modal route renders with ``edit_mode=True``, the
    flow that ADDS the service included, so edit_mode may not decide this."""

    def test_a_standing_database_renders_only_the_version_it_has(self) -> None:
        standing = _project({"version": "18"}) | {"existing_services": [DATABASE]}
        field = editable_to_form_field(POSTGRES_VERSION_FIELD, standing, edit_mode=True)

        assert [o["value"] for o in field.options] == ["18"]
        assert field.readonly is True

    def test_an_existing_project_that_adds_the_database_picks_freely(self) -> None:
        """The modal-edit-services flow: edit_mode is True, but the database is new."""
        adding = _project() | {"existing_services": ["publish-on-web"]}
        field = editable_to_form_field(POSTGRES_VERSION_FIELD, adding, edit_mode=True)

        assert [o["value"] for o in field.options] == ["18", "17"]
        assert field.readonly is False

    def test_the_create_wizard_picks_freely(self) -> None:
        field = editable_to_form_field(POSTGRES_VERSION_FIELD, _project(), edit_mode=False)

        assert [o["value"] for o in field.options] == ["18", "17"]
        assert field.readonly is False


class TestTheWizardField:
    def test_the_newest_available_version_comes_first(self) -> None:
        options = PostgresVersionOptionsProvider(yaml_data=_project()).get_options()
        assert [option["value"] for option in options] == ["18", "17"]

    def test_a_standing_database_offers_only_the_version_it_has(self) -> None:
        options = PostgresVersionOptionsProvider(
            yaml_data=_project({"version": "18"}) | {"existing_services": [DATABASE]}, current_value="18"
        ).get_options()
        assert [option["value"] for option in options] == ["18"]

    def test_a_standing_database_without_the_field_shows_17(self) -> None:
        """Else the read-only field would show 18 and a save would hit the lock."""
        options = PostgresVersionOptionsProvider(yaml_data=_project() | {"existing_services": [DATABASE]}).get_options()
        assert [option["value"] for option in options] == ["17"]

    def test_a_dedicated_cluster_gets_every_platform_version(self) -> None:
        """Its own cluster needs no shared server, so the availability per cluster says nothing."""
        dedicated = _project({"scope": "project"})
        options = PostgresVersionOptionsProvider(yaml_data=dedicated).get_options()
        assert [option["value"] for option in options] == ["18", "17"]


class TestTheImageMustAgreeWithTheVersion:
    """``validate_dedicated_postgres_image`` (RC-550 besluit 3): only for a cluster of its
    own, and only when the project file names both ``image`` and ``version``."""

    def test_no_image_has_nothing_to_contradict(self) -> None:
        assert validate_dedicated_postgres_image(_project({"scope": "project", "version": "18"})) == []

    def test_an_image_without_a_version_has_nothing_to_contradict(self) -> None:
        assert validate_dedicated_postgres_image(_project({"scope": "project", "image": "ghcr.io/x/custom:1"})) == []

    def test_a_matching_image_passes(self) -> None:
        config = {"scope": "project", "version": "18", "image": "ghcr.io/cloudnative-pg/postgresql:18"}
        assert validate_dedicated_postgres_image(_project(config)) == []

    def test_a_contradicting_image_is_refused(self) -> None:
        config = {"scope": "project", "version": "18", "image": "ghcr.io/cloudnative-pg/postgresql:17"}
        errors = validate_dedicated_postgres_image(_project(config))
        assert len(errors) == 1
        assert "18" in errors[0]
        assert "17" in errors[0]

    def test_an_unreadable_tag_wins_without_being_judged(self) -> None:
        config = {"scope": "project", "version": "18", "image": "myregistry.example/custom-pg:stable"}
        assert validate_dedicated_postgres_image(_project(config)) == []

    def test_a_shared_database_is_never_judged(self) -> None:
        """A shared database has no ``image`` field, but the function must not assume that."""
        assert validate_dedicated_postgres_image(_project({"version": "18"})) == []


class TestWhichServer:
    def test_the_version_decides_the_host(self) -> None:
        assert get_database_server(CLUSTER) == PG17_HOST
        assert get_database_server(CLUSTER, "17") == PG17_HOST
        assert get_database_server(CLUSTER, "18") == PG18_HOST

    def test_18_on_a_cluster_without_it_fails_loudly(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _drop_18(monkeypatch)
        with pytest.raises(ValueError, match="geen PostgreSQL 18-server"):
            get_database_server(CLUSTER, "18")

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("config", "expected"),
        [
            (None, PG17_HOST),
            ({"version": "17"}, PG17_HOST),
            ({"version": "18"}, PG18_HOST),
        ],
    )
    async def test_the_deployment_secret_carries_that_host(self, config: dict[str, Any] | None, expected: str) -> None:
        """``_get_database_config_for_deployment`` is what fills DATABASE_SERVER_HOST."""
        from opi.manager.database_manager import DatabaseManager

        manager = DatabaseManager(
            project_manager=SimpleNamespace(get_name=AsyncMock(return_value="proj")),  # type: ignore[arg-type]
            db_host="unused",
            admin_username="a",
            admin_password="p",  # a test value, not a secret
        )
        project = _project(config)
        host, _, _ = await manager._get_database_config_for_deployment(project, project["deployments"][0])
        assert host == expected


class TestProjectManagerSharedHost:
    """``ProjectManager._ensure_database_manager``'s shared-database branch.

    Not exercised by any other test: every existing caller mocks
    ``_ensure_database_manager`` away entirely (RC-515 PR review).
    """

    def _host(self, project_data: dict[str, Any]) -> Any:
        from opi.manager.project_manager import ProjectManager

        host = ProjectManager.__new__(ProjectManager)
        host._database_manager = None
        host.get_contents = AsyncMock(return_value=project_data)  # type: ignore[method-assign]
        return host

    @pytest.mark.asyncio
    async def test_17_goes_to_the_17_server_of_the_cluster(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Not DATABASE_HOST: that is OPI's own database, which is the 17 server today."""
        from opi.core.config import settings

        monkeypatch.setattr(settings, "CLUSTER_MANAGER", CLUSTER)
        monkeypatch.setattr(settings, "DATABASE_HOST", "opi-eigen-database")
        manager = await self._host(_project())._ensure_database_manager()
        assert manager._db_host == PG17_HOST

    @pytest.mark.asyncio
    async def test_18_goes_to_the_pg18_cluster(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from opi.core.config import settings

        monkeypatch.setattr(settings, "CLUSTER_MANAGER", CLUSTER)
        manager = await self._host(_project({"version": "18"}))._ensure_database_manager()
        assert manager._db_host == PG18_HOST


class TestTheMarkRecordsItsOwnServer:
    """``DatabaseManager.handle_service_removal``'s mark metadata: the server it was marked
    against, so a human reading the mark sees the right one for an 18 project too."""

    @pytest.mark.asyncio
    async def test_the_mark_names_the_server_this_manager_is_bound_to(self) -> None:
        from opi.manager.database_manager import DatabaseManager

        manager = DatabaseManager(
            project_manager=SimpleNamespace(),  # type: ignore[arg-type]
            db_host=PG18_HOST,
            admin_username="a",
            admin_password="p",  # a test value, not a secret
        )
        # The marking path asks the server which generations exist; this project has none.
        manager._existing_databases_to_mark = AsyncMock(return_value=["proj_dep"])  # type: ignore[method-assign]
        service = AsyncMock()

        await manager.handle_service_removal(
            project_name="proj",
            deployment_name="dep",
            deployment_data={"cluster": CLUSTER},
            project_data=_project({"version": "18"}),
            marked_for_deletion_service=service,
        )

        hosts = {call.kwargs["metadata"]["server"] for call in service.mark_resource.await_args_list}
        assert hosts == {PG18_HOST}


class TestTheTenantEgressRule:
    def test_every_server_in_the_list_gets_a_rule(self) -> None:
        rules = {r["endpoint"]: r for r in get_ops_egress(CLUSTER)}
        assert rules["postgres_17"]["pod_labels"] == {"cnpg.io/cluster": "rig-db"}
        assert rules["postgres_18"]["pod_labels"] == {"cnpg.io/cluster": "rig-db18"}
        assert rules["postgres_18"]["ports"] == [5432]

    def test_a_cluster_without_18_does_not(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _drop_18(monkeypatch)
        endpoints = {r["endpoint"] for r in get_ops_egress(CLUSTER)}
        assert "postgres_17" in endpoints
        assert "postgres_18" not in endpoints


def _server(version: str, host: str, databases: set[str] | None, error: str | None = None) -> Any:
    from opi.jobs.shared_postgres import SharedPostgresServer

    return SharedPostgresServer(
        version=version,
        host=host,
        connector=SimpleNamespace(),  # type: ignore[arg-type]
        databases=databases,
        roles=databases,
        error=error,
    )


class TestTheSweepWalksBothServers:
    def test_both_shared_servers_are_consulted(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from opi.jobs.shared_postgres import shared_postgres_servers

        monkeypatch.setattr("opi.core.config.settings.CLUSTER_MANAGER", CLUSTER)
        with patch("opi.jobs.shared_postgres.create_postgres_connector", lambda **kw: SimpleNamespace(**kw)):
            servers = shared_postgres_servers()
        # Hosts from cluster config, not DATABASE_HOST (OPI's own db).
        assert [(server.version, server.host) for server in servers.servers] == [
            ("17", PG17_HOST),
            ("18", PG18_HOST),
        ]

    def test_an_unknown_managed_cluster_fails_loudly(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Both callers record that as a failed inventory; sweeping a guessed host is worse."""
        from opi.jobs.shared_postgres import shared_postgres_servers

        monkeypatch.setattr("opi.core.config.settings.CLUSTER_MANAGER", "geen-cluster")
        with pytest.raises(ValueError, match="geen-cluster"):
            shared_postgres_servers()

    def test_only_17_on_a_cluster_without_18(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from opi.jobs.shared_postgres import shared_postgres_servers

        _drop_18(monkeypatch)
        monkeypatch.setattr("opi.core.config.settings.CLUSTER_MANAGER", CLUSTER)
        with patch("opi.jobs.shared_postgres.create_postgres_connector", lambda **kw: SimpleNamespace(**kw)):
            servers = shared_postgres_servers()
        assert [server.version for server in servers.servers] == ["17"]

    def test_the_holder_of_a_database_is_the_server_that_has_it(self) -> None:
        from opi.jobs.shared_postgres import SharedPostgresServers

        servers = SharedPostgresServers(
            servers=[_server("17", PG17_HOST, {"oud_db"}), _server("18", PG18_HOST, {"nieuw_db"})]
        )
        assert servers.holder("nieuw_db").version == "18"  # type: ignore[union-attr]
        assert servers.holder("oud_db").version == "17"  # type: ignore[union-attr]

    def test_a_database_nowhere_is_purged_against_the_default_server(self) -> None:
        """So a mark of a database that is really gone is still cleaned up."""
        from opi.jobs.shared_postgres import SharedPostgresServers

        servers = SharedPostgresServers(servers=[_server("17", PG17_HOST, set()), _server("18", PG18_HOST, set())])
        assert servers.holder("weg_db").version == "17"  # type: ignore[union-attr]

    def test_a_silent_server_makes_the_holder_unknown(self) -> None:
        """Not 'it is not there': purging elsewhere would orphan a live database."""
        from opi.jobs.shared_postgres import SharedPostgresServers

        servers = SharedPostgresServers(
            servers=[_server("17", PG17_HOST, {"oud_db"}), _server("18", PG18_HOST, None, error="geen antwoord")]
        )
        assert servers.holder("weg_db") is None
        # The server that DID answer still holds what it has, so 17 keeps being purged.
        assert servers.holder("oud_db").version == "17"  # type: ignore[union-attr]
        assert servers.errors == ["geen antwoord"]


class TestTheRealFormPath:
    """The whole modal road (init, a submit per section, merge, save), not just the field.

    ``modal-edit-services`` is the flow an EXISTING project adds the service through, and it
    renders with ``edit_mode=True``. Were the version choice to go by that, the chosen 18
    would vanish silently in the readonly skip and the project would land on 17.
    """

    @staticmethod
    def _without_database() -> dict[str, Any]:
        project = _sweep_project()
        project["services"] = [e for e in project["services"] if service_entry_name(e) != DATABASE]
        for component in project["components"]:
            component["services"] = [e for e in component["services"] if service_entry_name(e) != DATABASE]
        for deployment in project["deployments"]:
            if isinstance(deployment.get("services"), list):
                deployment["services"] = [e for e in deployment["services"] if service_entry_name(e) != DATABASE]
        return project

    @staticmethod
    def _tick_the_database(section_id: str, body: dict[str, Any]) -> None:
        """What the form posts: the service ticked, and the preselected 18."""
        if section_id == "services-edit":
            body["services"].append(DATABASE)
        if section_id == "postgresql-schemas-config":
            body["_services-config"][0]["config"]["version"] = "18"

    @staticmethod
    def _config_of(result: dict[str, Any]) -> dict[str, Any]:
        entry = next(e for e in result["services"] if service_entry_name(e) == DATABASE)
        return entry.get("config") or {}

    @pytest.mark.asyncio
    async def test_an_existing_project_that_adds_the_database_lands_on_18(self) -> None:
        with patch("forms.test_modal_noop_roundtrip._project", side_effect=self._without_database):
            _expected, result = await _roundtrip("modal-edit-services", tweak=self._tick_the_database)

        assert self._config_of(result)["version"] == "18"
        assert postgres_version(result) == "18"
        # Render-only context stays out of the project file.
        assert "existing_services" not in result

    @pytest.mark.asyncio
    async def test_a_standing_database_keeps_its_version_whatever_is_posted(self) -> None:
        """The readonly skip is the counterpart: on a standing database the field is not
        processed, so even a forged 18 leaves the 17 alone."""
        _expected, result = await _roundtrip("modal-edit-services", tweak=self._tick_the_database)

        assert "version" not in self._config_of(result)
        assert postgres_version(result) == "17"
