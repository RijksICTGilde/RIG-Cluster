"""Tests for the report-first service-orphan sweep.

The sweep must never offer anything actively used for deletion:
- expected/system/unknown are never confirmable
- orphan candidates with active connections become in_use_anomaly
"""

from types import SimpleNamespace
from typing import Any, ClassVar
from unittest.mock import ANY, AsyncMock, MagicMock, patch

import pytest
from opi.jobs.service_orphan_sweep import (
    CONFIRMABLE,
    SKIPPED_REALMS,
    SYSTEM_REALMS,
    _classify_database,
    _classify_mail_account,
    _classify_project_realm_client,
    _live_deployments,
    _realm_project_name,
    sweep,
)
from opi.jobs.shared_postgres import SharedPostgresServers


@pytest.fixture(autouse=True)
def _no_real_inventory(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every source of sweep() fails at once, unless a test patches it itself.

    Without this, sweep() talked to PostgreSQL, Keycloak, MinIO and GitHub, and each test
    waited a minute for the timeout. sweep() catches every error per source, so the report
    is the same.
    """
    error = ConnectionError("no real inventory in a unit test")
    for name in ("shared_postgres_servers", "create_minio_connector"):
        monkeypatch.setattr(f"opi.jobs.service_orphan_sweep.{name}", MagicMock(side_effect=error))
    for name in ("create_keycloak_connector", "create_mail_connector"):
        monkeypatch.setattr(f"opi.jobs.service_orphan_sweep.{name}", AsyncMock(side_effect=error))
    monkeypatch.setattr("opi.jobs.service_orphan_sweep.get_git_repo", MagicMock(side_effect=error))


PROJECTS = {"regel-k4c": ["regelrecht", "pr781"], "waggl-9et": ["productie"]}
EXPECTED = {
    "postgresql_database": {
        ("regel_k4c_regelrecht", "odcn-production"),
        ("regel_k4c_pr781", "odcn-production"),
        ("waggl_9et_productie", "odcn-production"),
    },
}


class TestClassifyDatabase:
    def test_system_database(self) -> None:
        classification, _ = _classify_database("keycloak", "odcn-production", EXPECTED, PROJECTS)
        assert classification == "system"

    def test_expected_database(self) -> None:
        classification, _ = _classify_database("waggl_9et_productie", "odcn-production", EXPECTED, PROJECTS)
        assert classification == "expected"

    def test_dead_pr_database_is_orphan_candidate(self) -> None:
        classification, reason = _classify_database("regel_k4c_pr104", "odcn-production", EXPECTED, PROJECTS)
        assert classification == CONFIRMABLE
        assert "regel-k4c" in reason

    def test_clone_generation_remnant_is_orphan_candidate(self) -> None:
        classification, _ = _classify_database("regel_k4c_pr748_v1", "odcn-production", EXPECTED, PROJECTS)
        assert classification == CONFIRMABLE

    def test_unrecognized_name_is_unknown(self) -> None:
        classification, _ = _classify_database("some_random_db", "odcn-production", EXPECTED, PROJECTS)
        assert classification == "unknown"

    def test_expected_on_other_cluster_is_not_expected_here(self) -> None:
        """Cluster dimension must hold: same name on another cluster stays candidate."""
        classification, _ = _classify_database("waggl_9et_productie", "other-cluster", EXPECTED, PROJECTS)
        assert classification == CONFIRMABLE


def _pg_server(
    version: str,
    names: tuple[str, ...],
    *,
    active: int = 0,
    role_connections: int = 0,
    count_error: Exception | None = None,
) -> Any:
    """A server whose inventory is both pre-set AND backed by a connector, so it survives
    the ``load_inventory()`` call ``sweep()`` makes on it."""
    from opi.jobs.shared_postgres import SharedPostgresServer

    connector = AsyncMock()
    connector.list_databases = AsyncMock(return_value=[{"name": n} for n in names])
    connector.list_users = AsyncMock(return_value=[{"username": n} for n in names])
    if count_error is not None:
        connector.count_active_connections = AsyncMock(side_effect=count_error)
    else:
        connector.count_active_connections = AsyncMock(return_value=active)
    connector.count_role_connections = AsyncMock(return_value=role_connections)
    return SharedPostgresServer(version=version, host=f"host-{version}", connector=connector, databases=set(names))


class TestSweepDatabaseInventory:
    """``sweep()``'s PostgreSQL section: both shared servers, and the liveness gate (RC-515)."""

    @pytest.mark.asyncio
    async def test_a_database_on_either_server_is_reported_with_its_version(self) -> None:
        from opi.jobs.shared_postgres import SharedPostgresServers

        servers = SharedPostgresServers(
            servers=[_pg_server("17", ("waggl_9et_productie",)), _pg_server("18", ("regel_k4c_regelrecht",))]
        )
        with patch("opi.jobs.service_orphan_sweep.shared_postgres_servers", MagicMock(return_value=servers)):
            report = await sweep(
                [{"name": "waggl-9et", "deployments": [{"name": "productie", "cluster": "odcn-production"}]}],
                cluster="odcn-production",
            )

        by_name = {entry["name"]: entry for entry in report["databases"]}
        assert by_name["waggl_9et_productie"]["postgres_version"] == "17"
        assert by_name["regel_k4c_regelrecht"]["postgres_version"] == "18"

    @pytest.mark.asyncio
    async def test_a_candidate_whose_liveness_cannot_be_measured_is_not_offered_for_deletion(self) -> None:
        """Fails closed: an unreadable connection count must not silently pass as 0."""
        from opi.jobs.shared_postgres import SharedPostgresServers

        servers = SharedPostgresServers(
            servers=[_pg_server("18", ("regel_k4c_pr104",), count_error=ConnectionError("geen antwoord"))]
        )
        dead_pr_yaml = [{"name": "regel-k4c", "deployments": [{"name": "regelrecht", "cluster": "odcn-production"}]}]
        with patch("opi.jobs.service_orphan_sweep.shared_postgres_servers", MagicMock(return_value=servers)):
            report = await sweep(dead_pr_yaml, cluster="odcn-production")

        entry = next(e for e in report["databases"] if e["name"] == "regel_k4c_pr104")
        assert entry["classification"] == "in_use_anomaly"
        assert "LIVENESS UNKNOWN" in entry["reason"]
        assert any("connection count" in error for error in report["errors"])

    @pytest.mark.asyncio
    async def test_a_candidate_with_open_connections_is_an_anomaly_not_a_candidate(self) -> None:
        from opi.jobs.shared_postgres import SharedPostgresServers

        servers = SharedPostgresServers(servers=[_pg_server("18", ("regel_k4c_pr104",), active=3)])
        dead_pr_yaml = [{"name": "regel-k4c", "deployments": [{"name": "regelrecht", "cluster": "odcn-production"}]}]
        with patch("opi.jobs.service_orphan_sweep.shared_postgres_servers", MagicMock(return_value=servers)):
            report = await sweep(dead_pr_yaml, cluster="odcn-production")

        entry = next(e for e in report["databases"] if e["name"] == "regel_k4c_pr104")
        assert entry["classification"] == "in_use_anomaly"
        assert entry["active_connections"] == 3


class TestSweepReadonlyRoleInventory:
    """The ``_ro`` roles that stayed behind when their owner was purged."""

    @pytest.mark.asyncio
    async def test_a_role_without_its_owner_is_a_candidate(self) -> None:
        from opi.jobs.shared_postgres import SharedPostgresServers

        servers = SharedPostgresServers(servers=[_pg_server("17", ("regel_k4c_pr104_ro",))])
        with patch("opi.jobs.service_orphan_sweep.shared_postgres_servers", MagicMock(return_value=servers)):
            report = await sweep([{"name": "regel-k4c", "deployments": []}], cluster="odcn-production")

        entry = next(e for e in report["postgresql_roles"] if e["name"] == "regel_k4c_pr104_ro")
        assert entry["classification"] == CONFIRMABLE
        assert entry["readonly_of"] == "regel_k4c_pr104"
        assert entry["active_connections"] == 0

    @pytest.mark.asyncio
    async def test_a_role_whose_owner_still_exists_is_expected(self) -> None:
        from opi.jobs.shared_postgres import SharedPostgresServers

        servers = SharedPostgresServers(servers=[_pg_server("17", ("regel_k4c_pr104", "regel_k4c_pr104_ro"))])
        with patch("opi.jobs.service_orphan_sweep.shared_postgres_servers", MagicMock(return_value=servers)):
            report = await sweep([{"name": "regel-k4c", "deployments": []}], cluster="odcn-production")

        entry = next(e for e in report["postgresql_roles"] if e["name"] == "regel_k4c_pr104_ro")
        assert entry["classification"] == "expected"

    @pytest.mark.asyncio
    async def test_a_deployment_named_ro_is_its_own_user_not_a_companion_role(self) -> None:
        """``<project>_x_ro`` is the ordinary user of a deployment named ``x-ro``."""
        from opi.jobs.shared_postgres import SharedPostgresServers

        servers = SharedPostgresServers(servers=[_pg_server("17", ("regel_k4c_x_ro",))])
        yamls = [
            {
                "name": "regel-k4c",
                "deployments": [
                    {
                        "name": "x-ro",
                        "cluster": "odcn-production",
                        "namespace": "regel-k4c",
                        "services": [{"reference": "database"}],
                    }
                ],
            }
        ]
        with patch("opi.jobs.service_orphan_sweep.shared_postgres_servers", MagicMock(return_value=servers)):
            report = await sweep(yamls, cluster="odcn-production")

        entry = next(e for e in report["postgresql_roles"] if e["name"] == "regel_k4c_x_ro")
        assert entry["classification"] == "expected"

    @pytest.mark.asyncio
    async def test_a_role_that_owns_a_database_is_not_a_companion_role(self) -> None:
        from opi.jobs.shared_postgres import SharedPostgresServer, SharedPostgresServers

        connector = AsyncMock()
        connector.list_databases = AsyncMock(return_value=[{"name": "regel_k4c_pr104", "owner": "regel_k4c_pr104_ro"}])
        connector.list_users = AsyncMock(return_value=[{"username": "regel_k4c_pr104_ro"}])
        connector.count_active_connections = AsyncMock(return_value=0)
        connector.count_role_connections = AsyncMock(return_value=0)
        servers = SharedPostgresServers(
            servers=[SharedPostgresServer(version="17", host="host-17", connector=connector)]
        )
        with patch("opi.jobs.service_orphan_sweep.shared_postgres_servers", MagicMock(return_value=servers)):
            report = await sweep([{"name": "regel-k4c", "deployments": []}], cluster="odcn-production")

        entry = next(e for e in report["postgresql_roles"] if e["name"] == "regel_k4c_pr104_ro")
        assert entry["classification"] == "unknown"

    @pytest.mark.asyncio
    async def test_a_role_with_an_open_connection_is_an_anomaly(self) -> None:
        from opi.jobs.shared_postgres import SharedPostgresServers

        servers = SharedPostgresServers(servers=[_pg_server("17", ("regel_k4c_pr104_ro",), role_connections=1)])
        with patch("opi.jobs.service_orphan_sweep.shared_postgres_servers", MagicMock(return_value=servers)):
            report = await sweep([{"name": "regel-k4c", "deployments": []}], cluster="odcn-production")

        entry = next(e for e in report["postgresql_roles"] if e["name"] == "regel_k4c_pr104_ro")
        assert entry["classification"] == "in_use_anomaly"
        assert entry["active_connections"] == 1

    @pytest.mark.asyncio
    async def test_a_mark_on_an_existing_role_is_not_stale(self) -> None:
        from opi.jobs.shared_postgres import SharedPostgresServers

        servers = SharedPostgresServers(servers=[_pg_server("17", ("regel_k4c_pr104_ro",))])
        service = AsyncMock()
        service.get_all_marks = AsyncMock(
            return_value=[
                {
                    "resource_type": "postgresql_user",
                    "resource_name": "regel_k4c_pr104_ro",
                    "cluster": "odcn-production",
                }
            ]
        )
        with (
            patch("opi.jobs.service_orphan_sweep.shared_postgres_servers", MagicMock(return_value=servers)),
            patch("opi.jobs.service_orphan_sweep.MarkedForDeletionService", MagicMock(return_value=service)),
        ):
            report = await sweep([{"name": "regel-k4c", "deployments": []}], cluster="odcn-production")

        assert report["stale_marks"] == []


class TestSweepStaleMarks:
    """A mark is only stale when the inventory proves the resource is gone."""

    @staticmethod
    def _marks() -> AsyncMock:
        service = AsyncMock()
        service.get_all_marks = AsyncMock(
            return_value=[
                {
                    "resource_type": "postgresql_database",
                    "resource_name": "regel_k4c_pr104",
                    "cluster": "odcn-production",
                },
                {
                    "resource_type": "postgresql_user",
                    "resource_name": "regel_k4c_pr104",
                    "cluster": "odcn-production",
                },
            ]
        )
        return service

    @pytest.mark.asyncio
    async def test_a_silent_server_makes_no_mark_stale(self) -> None:
        silent = _pg_server("18", ())
        silent.connector.list_databases = AsyncMock(side_effect=ConnectionError("geen antwoord"))
        silent.databases = None
        servers = SharedPostgresServers(servers=[_pg_server("17", ("waggl_9et_productie",)), silent])
        with (
            patch("opi.jobs.service_orphan_sweep.shared_postgres_servers", MagicMock(return_value=servers)),
            patch("opi.jobs.service_orphan_sweep.MarkedForDeletionService", MagicMock(return_value=self._marks())),
        ):
            report = await sweep([{"name": "regel-k4c", "deployments": []}], cluster="odcn-production")

        assert report["stale_marks"] == []
        assert any("geen antwoord" in error for error in report["errors"])

    @pytest.mark.asyncio
    async def test_a_mark_is_stale_only_when_every_server_answered(self) -> None:
        servers = SharedPostgresServers(
            servers=[_pg_server("17", ("waggl_9et_productie",)), _pg_server("18", ("other_db",))]
        )
        with (
            patch("opi.jobs.service_orphan_sweep.shared_postgres_servers", MagicMock(return_value=servers)),
            patch("opi.jobs.service_orphan_sweep.MarkedForDeletionService", MagicMock(return_value=self._marks())),
        ):
            report = await sweep([{"name": "regel-k4c", "deployments": []}], cluster="odcn-production")

        assert {(mark["type"], mark["name"]) for mark in report["stale_marks"]} == {
            ("postgresql_database", "regel_k4c_pr104"),
            ("postgresql_user", "regel_k4c_pr104"),
        }

    @pytest.mark.asyncio
    async def test_a_failed_inventory_makes_no_mark_stale(self) -> None:
        with patch("opi.jobs.service_orphan_sweep.MarkedForDeletionService", MagicMock(return_value=self._marks())):
            report = await sweep([{"name": "regel-k4c", "deployments": []}], cluster="odcn-production")

        assert report["stale_marks"] == []


class TestClassifyProjectRealmClient:
    def test_builtin_client_is_system(self) -> None:
        classification, _ = _classify_project_realm_client("realm-management", "regel-k4c", ["regelrecht"])
        assert classification == "system"

    def test_invites_client_is_system(self) -> None:
        classification, _ = _classify_project_realm_client("operations-manager-invites", "regel-k4c", ["regelrecht"])
        assert classification == "system"

    def test_live_deployment_client_is_expected(self) -> None:
        classification, _ = _classify_project_realm_client("regel-k4c-regelrecht", "regel-k4c", ["regelrecht"])
        assert classification == "expected"

    def test_live_deployment_public_client_is_expected(self) -> None:
        classification, _ = _classify_project_realm_client("regel-k4c-regelrecht-public", "regel-k4c", ["regelrecht"])
        assert classification == "expected"

    def test_dead_pr_client_is_orphan_candidate(self) -> None:
        classification, _ = _classify_project_realm_client("regel-k4c-pr250-public", "regel-k4c", ["regelrecht"])
        assert classification == CONFIRMABLE

    def test_foreign_client_is_unknown(self) -> None:
        classification, _ = _classify_project_realm_client("custom-integration", "regel-k4c", ["regelrecht"])
        assert classification == "unknown"


class TestRealmProjectName:
    """RC-552 C8: only a realm shaped like {project}-{cluster} is ours to propose."""

    def test_dead_project_realm_decodes_to_its_project(self) -> None:
        assert _realm_project_name("regel-k4c-odcn-production", "odcn-production") == "regel-k4c"

    def test_hand_made_realm_without_the_cluster_suffix_is_not_decoded(self) -> None:
        assert _realm_project_name("amt-test", "odcn-production") == ""

    def test_realm_that_is_only_the_cluster_suffix_is_not_decoded(self) -> None:
        """Nothing stands in front of the suffix, so there is no project to blame it on."""
        assert _realm_project_name("odcn-production", "odcn-production") == ""

    def test_decoded_name_must_round_trip_through_the_generator(self) -> None:
        """A project name that contains hyphens itself still decodes, because the decoded
        name is checked by feeding it back through the generator."""
        assert _realm_project_name("foo-bar-odcn-production", "odcn-production") == "foo-bar"

    def test_a_name_the_generator_would_not_produce_is_not_decoded(self) -> None:
        """The round-trip is what rejects a realm that merely ends in the suffix string."""
        assert _realm_project_name("Foo-odcn-production", "odcn-production") == ""

    def test_a_name_no_project_may_carry_is_not_decoded(self) -> None:
        """The round-trip alone accepts names a project can never have, because the realm
        generator only lowercases. The project-name rule is what rejects them."""
        for realm in ("a_b-odcn-production", "foo$bar-odcn-production", "1-odcn-production"):
            assert _realm_project_name(realm, "odcn-production") == ""

    def test_underscore_realm_cannot_borrow_the_admin_of_a_hyphen_project(self) -> None:
        """A realm 'a_b-{cluster}' would decode to project 'a_b', whose master-realm admin
        is byte-identical to that of live project 'a-b': the purge would delete a live
        project's realm admin."""
        from opi.utils.naming import generate_project_admin_username

        assert generate_project_admin_username("a_b", "odcn-production") == generate_project_admin_username(
            "a-b", "odcn-production"
        )
        assert _realm_project_name("a_b-odcn-production", "odcn-production") == ""


class TestSweepKeycloakRealms:
    """RC-552 C8: the sweep's realm section classifies by the {project}-{cluster} shape."""

    def _keycloak(self, realms: list[str]) -> AsyncMock:
        keycloak = AsyncMock()
        keycloak.list_realms = AsyncMock(return_value=realms)
        keycloak.list_clients = AsyncMock(return_value=[])
        return keycloak

    @pytest.mark.asyncio
    async def test_dead_project_realm_is_orphan_candidate(self) -> None:
        keycloak = self._keycloak(["regel-k4c-odcn-production"])
        with patch("opi.jobs.service_orphan_sweep.create_keycloak_connector", AsyncMock(return_value=keycloak)):
            report = await sweep([], cluster="odcn-production")

        entry = next(e for e in report["keycloak_realms"] if e["name"] == "regel-k4c-odcn-production")
        assert entry["classification"] == CONFIRMABLE
        assert entry["project"] == "regel-k4c"

    @pytest.mark.asyncio
    async def test_hand_made_realm_is_unknown_not_confirmable(self) -> None:
        """RC-552: amt-test on production has no cluster-suffix shape, so it must never be
        offered for confirmation, unlike before this task."""
        keycloak = self._keycloak(["amt-test"])
        with patch("opi.jobs.service_orphan_sweep.create_keycloak_connector", AsyncMock(return_value=keycloak)):
            report = await sweep([], cluster="odcn-production")

        entry = next(e for e in report["keycloak_realms"] if e["name"] == "amt-test")
        assert entry["classification"] == "unknown"

    @pytest.mark.asyncio
    async def test_live_project_realm_is_expected(self) -> None:
        yamls = [{"name": "regel-k4c", "deployments": [{"name": "regelrecht", "cluster": "odcn-production"}]}]
        keycloak = self._keycloak(["regel-k4c-odcn-production"])
        with patch("opi.jobs.service_orphan_sweep.create_keycloak_connector", AsyncMock(return_value=keycloak)):
            report = await sweep(yamls, cluster="odcn-production")

        entry = next(e for e in report["keycloak_realms"] if e["name"] == "regel-k4c-odcn-production")
        assert entry["classification"] == "expected"

    @pytest.mark.asyncio
    async def test_master_and_system_realms_stay_untouched(self) -> None:
        keycloak = self._keycloak(["master", *SYSTEM_REALMS])
        with patch("opi.jobs.service_orphan_sweep.create_keycloak_connector", AsyncMock(return_value=keycloak)):
            report = await sweep([], cluster="odcn-production")

        names = {e["name"] for e in report["keycloak_realms"]}
        assert "master" not in names
        for system_realm in SYSTEM_REALMS:
            entry = next(e for e in report["keycloak_realms"] if e["name"] == system_realm)
            assert entry["classification"] == "system"
        assert "master" in SKIPPED_REALMS


class TestClassifyMailAccount:
    """RC-401: een account hoort nu bij een DEPLOYMENT, dus de verwachte naam is er een
    per live deployment. Het pre-RC-401 projectaccount is pas een wees als geen enkele
    deployment het meer gebruikt (dat bewaakt ``MailManager._remove_legacy_project_account``
    zelf al; de sweep is het vangnet daaronder)."""

    PROJECTS: ClassVar[dict[str, list[str]]] = {"myproject": ["prod", "acceptatie"]}

    def test_platform_account_is_system(self) -> None:
        from opi.core.config import settings

        classification, _ = _classify_mail_account(settings.MAIL_PLATFORM_ACCOUNT, self.PROJECTS)
        assert classification == "system"

    def test_keycloak_account_is_system(self) -> None:
        from opi.core.config import settings

        classification, _ = _classify_mail_account(settings.MAIL_KEYCLOAK_ACCOUNT, self.PROJECTS)
        assert classification == "system"

    def test_live_deployment_account_is_expected(self) -> None:
        from opi.utils.naming import generate_deployment_mail_account_name

        naam = generate_deployment_mail_account_name("myproject", "prod")
        classification, _ = _classify_mail_account(naam, self.PROJECTS)
        assert classification == "expected"

    def test_the_pre_rc401_project_account_is_an_orphan_candidate(self) -> None:
        from opi.utils.naming import generate_mail_account_name

        naam = generate_mail_account_name("myproject")
        classification, reason = _classify_mail_account(naam, self.PROJECTS)
        assert classification == CONFIRMABLE
        assert "myproject" in reason

    def test_a_dead_deployment_account_is_an_orphan_candidate(self) -> None:
        from opi.utils.naming import generate_deployment_mail_account_name

        naam = generate_deployment_mail_account_name("myproject", "oude-deployment")
        classification, _ = _classify_mail_account(naam, self.PROJECTS)
        assert classification == CONFIRMABLE

    def test_an_account_without_the_project_prefix_is_unknown(self) -> None:
        classification, _ = _classify_mail_account("door-een-beheerder-gemaakt", self.PROJECTS)
        assert classification == "unknown"


class TestMailAccountInventory:
    """De sweep-kant: het principal-bestand van de relay in het rapport, en een
    onvolledige inventaris als FOUT gemeld en niet als een lege lijst."""

    @pytest.mark.asyncio
    async def test_accounts_land_in_het_rapport_met_hun_classificatie(self) -> None:
        from opi.utils.naming import generate_deployment_mail_account_name, generate_mail_account_name

        connector = AsyncMock()
        connector.list_principals = AsyncMock(
            return_value=[
                "zad-platform",
                generate_deployment_mail_account_name("myproject", "prod"),
                generate_mail_account_name("myproject"),
            ]
        )

        with patch("opi.jobs.service_orphan_sweep.create_mail_connector", AsyncMock(return_value=connector)):
            report = await sweep(
                [{"name": "myproject", "deployments": [{"name": "prod", "cluster": "odcn-production"}]}],
                cluster="odcn-production",
            )

        classificaties = {entry["name"]: entry["classification"] for entry in report["mail_accounts"]}
        assert classificaties["zad-platform"] == "system"
        assert classificaties[generate_deployment_mail_account_name("myproject", "prod")] == "expected"
        assert classificaties[generate_mail_account_name("myproject")] == CONFIRMABLE
        assert report["summary"]["expected"] >= 1
        assert report["summary"][CONFIRMABLE] >= 1

    @pytest.mark.asyncio
    async def test_een_onleesbare_inventaris_is_een_fout_en_geen_lege_lijst(self) -> None:
        """Zonder dit onderscheid lijkt elk bestaand account een wees: de inventaris MOET
        bij een fout stoppen in plaats van terugvallen op een lege lijst."""
        from opi.connectors.mail import MailRelayError

        connector = AsyncMock()
        connector.list_principals = AsyncMock(side_effect=MailRelayError("relay antwoordt niet"))

        with patch("opi.jobs.service_orphan_sweep.create_mail_connector", AsyncMock(return_value=connector)):
            report = await sweep([{"name": "myproject", "deployments": [{"name": "prod"}]}], cluster="odcn-production")

        assert report["mail_accounts"] == []
        assert any("mail inventory failed" in fout for fout in report["errors"])

    @pytest.mark.asyncio
    async def test_geen_relay_op_dit_cluster_is_geen_fout(self) -> None:
        """Een cluster zonder mailrelay heeft gewoon geen mailaccounts, en dat is geen
        probleem om in ``errors`` te melden."""
        from opi.connectors.mail import MailRelayNotConfiguredError

        with patch(
            "opi.jobs.service_orphan_sweep.create_mail_connector",
            AsyncMock(side_effect=MailRelayNotConfiguredError("geen relay")),
        ):
            report = await sweep([{"name": "myproject", "deployments": [{"name": "prod"}]}], cluster="odcn-production")

        assert report["mail_accounts"] == []
        assert report["errors"] == [] or all("mail" not in fout for fout in report["errors"])


class TestLiveDeployments:
    def test_filters_by_cluster(self) -> None:
        yamls = [
            {
                "name": "proj",
                "deployments": [
                    {"name": "prod", "cluster": "odcn-production"},
                    {"name": "dev", "cluster": "sandboxed-local"},
                ],
            }
        ]
        result = _live_deployments(yamls, "odcn-production")
        assert result == {"proj": ["prod"]}


class TestPurgeKeycloakClient:
    @pytest.mark.asyncio
    async def test_purges_client_and_mark(self) -> None:
        from opi.jobs.reconciliation import _purge_keycloak_client

        mark = {
            "id": "mark-1",
            "resource_type": "keycloak_client",
            "resource_name": "regel-k4c-pr250-public",
            "metadata": {"realm": "regel-k4c-odcn-production"},
        }
        mock_service = AsyncMock()
        mock_keycloak = AsyncMock()
        mock_keycloak.delete_client_by_client_id = AsyncMock(return_value=True)
        results: dict = {"purged": [], "errors": []}

        with patch(
            "opi.connectors.keycloak.create_keycloak_connector",
            AsyncMock(return_value=mock_keycloak),
        ):
            await _purge_keycloak_client(mark, mock_service, results, dry_run=False)

        mock_keycloak.delete_client_by_client_id.assert_awaited_once_with(
            "regel-k4c-odcn-production", "regel-k4c-pr250-public"
        )
        mock_service.delete_mark.assert_awaited_once_with("mark-1")
        assert results["purged"] == [
            {"type": "keycloak_client", "name": "regel-k4c-pr250-public", "realm": "regel-k4c-odcn-production"}
        ]

    @pytest.mark.asyncio
    async def test_missing_realm_keeps_mark(self) -> None:
        from opi.jobs.reconciliation import _purge_keycloak_client

        mark = {
            "id": "mark-2",
            "resource_type": "keycloak_client",
            "resource_name": "some-client",
            "metadata": {},
        }
        mock_service = AsyncMock()
        results: dict = {"purged": [], "errors": []}

        await _purge_keycloak_client(mark, mock_service, results, dry_run=False)

        mock_service.delete_mark.assert_not_called()
        assert results["purged"] == []
        assert len(results["errors"]) == 1

    @pytest.mark.asyncio
    async def test_dry_run_does_not_touch_keycloak(self) -> None:
        from opi.jobs.reconciliation import _purge_keycloak_client

        mark = {
            "id": "mark-3",
            "resource_type": "keycloak_client",
            "resource_name": "regel-k4c-pr250",
            "metadata": {"realm": "regel-k4c-odcn-production"},
        }
        mock_service = AsyncMock()
        results: dict = {"purged": [], "errors": []}

        await _purge_keycloak_client(mark, mock_service, results, dry_run=True)

        mock_service.delete_mark.assert_not_called()
        assert len(results["purged"]) == 1


class TestPurgeKeycloakRealm:
    """RC-552 C10-C11: the reconciliation purge of a confirmed orphan realm."""

    def _mark(self, realm: str = "regel-k4c-odcn-production", project: str = "regel-k4c") -> dict:
        return {
            "id": "mark-realm-1",
            "resource_type": "keycloak_realm",
            "resource_name": realm,
            "project_name": project,
            "cluster": "odcn-production",
        }

    @pytest.mark.asyncio
    async def test_dry_run_does_not_touch_keycloak_or_the_mark(self) -> None:
        from opi.jobs.reconciliation import _purge_keycloak_realm

        mock_service = AsyncMock()
        results: dict = {"purged": [], "errors": []}

        with patch("opi.manager.keycloak_manager.delete_project_realm_resources") as delete_mock:
            await _purge_keycloak_realm(self._mark(), mock_service, results, dry_run=True)

        delete_mock.assert_not_called()
        mock_service.delete_mark.assert_not_called()
        assert results["purged"] == [{"type": "keycloak_realm", "name": "regel-k4c-odcn-production"}]

    @pytest.mark.asyncio
    async def test_real_purge_deletes_realm_resources_and_the_mark(self) -> None:
        from opi.jobs.reconciliation import _purge_keycloak_realm
        from opi.manager.keycloak_manager import RealmCleanupResult
        from opi.utils.naming import generate_project_admin_username

        mock_service = AsyncMock()
        results: dict = {"purged": [], "errors": []}
        clean_result = RealmCleanupResult(ran=True)

        with patch(
            "opi.manager.keycloak_manager.delete_project_realm_resources",
            AsyncMock(return_value=clean_result),
        ) as delete_mock:
            await _purge_keycloak_realm(self._mark(), mock_service, results, dry_run=False)

        delete_mock.assert_awaited_once_with(
            project_name="regel-k4c",
            cluster="odcn-production",
            realm_name="regel-k4c-odcn-production",
            admin_username=generate_project_admin_username("regel-k4c", "odcn-production"),
            keycloak_host=ANY,
        )
        mock_service.delete_mark.assert_awaited_once_with("mark-realm-1")
        assert results["purged"] == [{"type": "keycloak_realm", "name": "regel-k4c-odcn-production"}]
        assert results["errors"] == []

    @pytest.mark.asyncio
    async def test_a_failed_step_keeps_the_mark_and_is_reported(self) -> None:
        from opi.jobs.reconciliation import _purge_keycloak_realm
        from opi.manager.keycloak_manager import RealmCleanupResult

        mock_service = AsyncMock()
        results: dict = {"purged": [], "errors": []}
        failed_result = RealmCleanupResult(ran=True, errors=["Realm deletion: boom"])

        with patch(
            "opi.manager.keycloak_manager.delete_project_realm_resources",
            AsyncMock(return_value=failed_result),
        ):
            await _purge_keycloak_realm(self._mark(), mock_service, results, dry_run=False)

        mock_service.delete_mark.assert_not_called()
        assert results["purged"] == []
        assert "Realm deletion: boom" in results["errors"]

    @pytest.mark.asyncio
    async def test_master_is_refused_even_with_a_mark(self) -> None:
        from opi.jobs.reconciliation import _purge_keycloak_realm

        mock_service = AsyncMock()
        results: dict = {"purged": [], "errors": []}

        with patch("opi.manager.keycloak_manager.delete_project_realm_resources") as delete_mock:
            await _purge_keycloak_realm(self._mark(realm="master", project=""), mock_service, results, dry_run=False)

        delete_mock.assert_not_called()
        mock_service.delete_mark.assert_not_called()
        assert results["purged"] == []
        assert results["refused"][0]["name"] == "master"

    @pytest.mark.asyncio
    async def test_system_realm_is_refused_even_with_a_mark(self) -> None:
        from opi.jobs.reconciliation import _purge_keycloak_realm

        system_realm = next(iter(SYSTEM_REALMS))
        mock_service = AsyncMock()
        results: dict = {"purged": [], "errors": []}

        with patch("opi.manager.keycloak_manager.delete_project_realm_resources") as delete_mock:
            await _purge_keycloak_realm(
                self._mark(realm=system_realm, project=""), mock_service, results, dry_run=False
            )

        delete_mock.assert_not_called()
        mock_service.delete_mark.assert_not_called()
        assert results["refused"][0]["name"] == system_realm

    @pytest.mark.asyncio
    async def test_platform_realm_is_refused_even_with_a_mark(self) -> None:
        from opi.core.config import settings
        from opi.jobs.reconciliation import _purge_keycloak_realm

        mock_service = AsyncMock()
        results: dict = {"purged": [], "errors": []}

        with patch("opi.manager.keycloak_manager.delete_project_realm_resources") as delete_mock:
            await _purge_keycloak_realm(
                self._mark(realm=settings.KEYCLOAK_DEFAULT_REALM, project=""), mock_service, results, dry_run=False
            )

        delete_mock.assert_not_called()
        mock_service.delete_mark.assert_not_called()
        assert results["refused"][0]["name"] == settings.KEYCLOAK_DEFAULT_REALM

    @pytest.mark.asyncio
    async def test_a_realm_already_gone_clears_the_mark(self) -> None:
        """A realm that is already gone has reached the goal state, so the mark goes with it
        rather than staying forever."""
        from opi.jobs.reconciliation import _purge_keycloak_realm
        from opi.manager.keycloak_manager import RealmCleanupResult

        mock_service = AsyncMock()
        results: dict = {"purged": [], "errors": []}
        absent_result = RealmCleanupResult(
            ran=True,
            operations=[
                {"type": "keycloak_realm_deletion", "target": "regel-k4c-odcn-production", "status": "not_found"}
            ],
        )

        with patch(
            "opi.manager.keycloak_manager.delete_project_realm_resources",
            AsyncMock(return_value=absent_result),
        ):
            await _purge_keycloak_realm(self._mark(), mock_service, results, dry_run=False)

        mock_service.delete_mark.assert_awaited_once_with("mark-realm-1")
        assert results["purged"] == [{"type": "keycloak_realm", "name": "regel-k4c-odcn-production"}]


class TestStaleMarks:
    """RC-552 A4: now that namespace, deployment_manifests and keycloak_realm are in the
    expected set, a mark on one of them that is back in use is reported as wrong too."""

    @pytest.mark.asyncio
    async def test_namespace_mark_on_a_live_namespace_is_reported(self) -> None:
        from opi.services.marked_for_deletion_service import MarkedForDeletionService

        yamls = [
            {
                "name": "myproject",
                "deployments": [
                    {"name": "main", "cluster": "odcn-production", "namespace": "myproject", "services": []},
                ],
            }
        ]
        mock_marks_service = AsyncMock(spec=MarkedForDeletionService)
        mock_marks_service.get_all_marks = AsyncMock(
            return_value=[
                {"resource_type": "namespace", "resource_name": "rig-prd-myproject", "cluster": "odcn-production"}
            ]
        )

        with (
            patch("opi.services.expected_resources.get_prefixed_namespace", side_effect=lambda c, ns: f"rig-prd-{ns}"),
            patch("opi.jobs.service_orphan_sweep.MarkedForDeletionService", return_value=mock_marks_service),
        ):
            report = await sweep(yamls, cluster="odcn-production")

        stale = next(m for m in report["stale_marks"] if m["type"] == "namespace")
        assert stale["name"] == "rig-prd-myproject"
        assert "expected set" in stale["reason"]


class TestConfirmEndpointSafety:
    """POST /orphans/confirm must reject everything that is not currently
    an orphan_candidate in a fresh sweep."""

    def _canned_report(self) -> dict:
        return {
            "databases": [
                {"name": "regel_k4c_pr104", "classification": "orphan_candidate", "reason": "dead PR"},
                {"name": "waggl_9et_productie", "classification": "expected", "reason": "live"},
                {"name": "ghost_db", "classification": "in_use_anomaly", "reason": "has connections"},
            ],
            "postgresql_roles": [
                {
                    "name": "regel_k4c_pr104_ro",
                    "classification": "orphan_candidate",
                    "reason": "owner is gone",
                    "readonly_of": "regel_k4c_pr104",
                },
            ],
            "minio_buckets": [],
            "keycloak_realms": [
                {
                    "name": "regel-k4c-odcn-production",
                    "project": "regel-k4c",
                    "classification": "orphan_candidate",
                    "reason": "project realm naming but no live project claims it",
                },
                {"name": "amt-test", "classification": "unknown", "reason": "does not match"},
                {"name": "waggl-9et-odcn-production", "classification": "expected", "reason": "live"},
                {"name": "operations-manager", "classification": "system", "reason": "platform-owned realm"},
            ],
            "keycloak_clients": [
                {
                    "realm": "regel-k4c-odcn-production",
                    "client_id": "regel-k4c-pr250-public",
                    "public": True,
                    "classification": "orphan_candidate",
                    "reason": "dead PR",
                },
            ],
            "argocd_applications": [
                {
                    "name": "kalis-orb-project",
                    "project": "kalis-orb",
                    "path": "odcn-staging/kalis-orb/kalis-orb-project-argocd-application.yaml",
                    "classification": "orphan_candidate",
                    "reason": "no live deployment claims it",
                },
                {
                    "name": "leeft-abc-productie",
                    "project": "leeft-abc",
                    "path": "odcn-staging/leeft-abc/leeft-abc-productie-argocd-application.yaml",
                    "classification": "expected",
                    "reason": "live",
                },
            ],
        }

    @pytest.mark.asyncio
    async def test_only_current_orphan_candidates_accepted(
        self, monkeypatch, platformbeheerder_token, verse_otp
    ) -> None:
        import opi.core.config
        from opi.api import admin_router as admin_module
        from opi.api.admin_router import confirm_orphans

        # admin_router binds ``settings`` by reference at import time. In the full
        # suite it may have been first-imported while another test had
        # opi.core.config.settings patched (mock_settings) or reloaded
        # (test_secret_key_failclosed), leaving its module-level reference pointing
        # at a stale mock object -- which then surfaces as a MagicMock in the JSON
        # response (DELETION_GRACE_PERIOD_DAYS). Re-point it to the live settings,
        # then patch the attributes the endpoint reads.
        real_settings = opi.core.config.settings
        monkeypatch.setattr(admin_module, "settings", real_settings)
        monkeypatch.setattr(real_settings, "CLUSTER_MANAGER", "odcn-production")

        mock_request = AsyncMock()
        mock_request.headers = platformbeheerder_token["headers"] | verse_otp["headers"]
        mock_request.url = SimpleNamespace(path="/api/v2/admin/orphans/confirm")
        mock_request.method = "POST"
        mock_request.scope = {"endpoint": confirm_orphans}
        mock_request.json = AsyncMock(
            return_value={
                "items": [
                    {"type": "postgresql_database", "name": "regel_k4c_pr104"},
                    {"type": "postgresql_user", "name": "regel_k4c_pr104_ro"},
                    {"type": "postgresql_database", "name": "waggl_9et_productie"},
                    {"type": "postgresql_database", "name": "ghost_db"},
                    {"type": "postgresql_database", "name": "not_in_report"},
                    {
                        "type": "keycloak_client",
                        "name": "regel-k4c-pr250-public",
                        "realm": "regel-k4c-odcn-production",
                    },
                    {"type": "keycloak_realm", "name": "regel-k4c-odcn-production"},
                    {"type": "keycloak_realm", "name": "amt-test"},
                    {"type": "keycloak_realm", "name": "waggl-9et-odcn-production"},
                    {"type": "keycloak_realm", "name": "operations-manager"},
                    {"type": "argocd_application", "name": "kalis-orb-project"},
                    {"type": "argocd_application", "name": "leeft-abc-productie"},
                ]
            }
        )

        mock_service = AsyncMock()
        mock_project_service = AsyncMock()
        mock_project_service.get_all_projects = dict

        with (
            patch("opi.jobs.service_orphan_sweep.sweep", AsyncMock(return_value=self._canned_report())),
            patch("opi.services.project_service.get_project_service", return_value=mock_project_service),
            patch.object(admin_module, "_get_marked_for_deletion_service", return_value=mock_service),
        ):
            response = await confirm_orphans(request=mock_request)

        import json

        body = json.loads(response.body)
        accepted_names = {a["name"] for a in body["accepted"]}
        rejected_names = {r["name"] for r in body["rejected"]}

        assert accepted_names == {
            "regel_k4c_pr104",
            "regel_k4c_pr104_ro",
            "regel-k4c-pr250-public",
            "regel-k4c-odcn-production",
            "kalis-orb-project",
        }
        assert rejected_names == {
            "waggl_9et_productie",
            "ghost_db",
            "not_in_report",
            "amt-test",
            "waggl-9et-odcn-production",
            "operations-manager",
            "leeft-abc-productie",
        }
        assert mock_service.mark_resource.await_count == 5

        # The read-only role carries its owner, so the purge can order it after that owner.
        role_call = next(
            c for c in mock_service.mark_resource.await_args_list if c.kwargs["resource_name"].endswith("_ro")
        )
        assert role_call.kwargs["metadata"]["readonly_of"] == "regel_k4c_pr104"

        # Keycloak client mark must carry the realm in metadata
        keycloak_call = next(
            c for c in mock_service.mark_resource.await_args_list if c.kwargs["resource_type"] == "keycloak_client"
        )
        assert keycloak_call.kwargs["metadata"]["realm"] == "regel-k4c-odcn-production"

        # The realm mark carries the project name the sweep decoded from the realm, so the
        # purge can derive the admin and platform-client names from it.
        realm_call = next(
            c for c in mock_service.mark_resource.await_args_list if c.kwargs["resource_type"] == "keycloak_realm"
        )
        assert realm_call.kwargs["project_name"] == "regel-k4c"

        # The Application purge has to find the file, so the mark carries the project whose
        # argo folder holds it and the path the sweep read it at.
        application_call = next(
            c for c in mock_service.mark_resource.await_args_list if c.kwargs["resource_type"] == "argocd_application"
        )
        assert application_call.kwargs["project_name"] == "kalis-orb"
        assert application_call.kwargs["metadata"]["path"].endswith("kalis-orb-project-argocd-application.yaml")


class TestGitopsFolderInventory:
    """De GitOps-mappen horen in het rapport.

    Deze categorie ontbrak, en daardoor meldde niets dat er vijf verwijderde projecten
    hun map in zad-argo-user-applications hadden laten staan. De root-application maakte
    hun Application telkens opnieuw aan, die faalde op 'app path does not exist', en met
    retry limit -1 herhaalde dat zich elke 30 seconden - eindeloos, en met kubectl niet
    weg te krijgen omdat de app-of-apps hem meteen terugzette.
    """

    @pytest.mark.asyncio
    async def test_folder_without_project_is_an_orphan_candidate(self, tmp_path) -> None:
        cluster = "sandboxed-local"
        repo = AsyncMock()
        repo.list_tree = AsyncMock(
            return_value=[f"{cluster}/leeft-abc/kustomization.yaml", f"{cluster}/weg-xyz/kustomization.yaml"]
        )

        with (
            patch("opi.jobs.service_orphan_sweep.get_git_repo", MagicMock(return_value=repo)),
            patch("opi.jobs.service_orphan_sweep.credentials_from_repo_config", MagicMock()),
        ):
            report = await sweep([{"name": "leeft-abc", "deployments": []}], cluster=cluster)

        mappen = {entry["project"]: entry for entry in report["gitops_folders"]}
        assert mappen["leeft-abc"]["classification"] == "expected"
        assert mappen["weg-xyz"]["classification"] == CONFIRMABLE
        assert mappen["weg-xyz"]["path"] == f"{cluster}/weg-xyz"

    @pytest.mark.asyncio
    async def test_the_infrastructure_folder_follows_its_project(self, tmp_path) -> None:
        """``<project>-infrastructure`` holds the project's database cluster Application."""
        cluster = "sandboxed-local"
        repo = AsyncMock()
        repo.list_tree = AsyncMock(
            return_value=[
                f"{cluster}/leeft-abc-infrastructure/kustomization.yaml",
                f"{cluster}/weg-xyz-infrastructure/kustomization.yaml",
            ]
        )

        with (
            patch("opi.jobs.service_orphan_sweep.get_git_repo", MagicMock(return_value=repo)),
            patch("opi.jobs.service_orphan_sweep.credentials_from_repo_config", MagicMock()),
        ):
            report = await sweep([{"name": "leeft-abc", "deployments": []}], cluster=cluster)

        mappen = {entry["path"]: entry for entry in report["gitops_folders"]}
        assert mappen[f"{cluster}/leeft-abc-infrastructure"]["classification"] == "expected"
        assert mappen[f"{cluster}/weg-xyz-infrastructure"]["classification"] == CONFIRMABLE

    @pytest.mark.asyncio
    async def test_the_bootstrap_folder_is_expected(self, tmp_path) -> None:
        """``_bootstrap`` keeps user-applications from rendering empty; removing it undoes that."""
        cluster = "sandboxed-local"
        repo = AsyncMock()
        repo.list_tree = AsyncMock(return_value=[f"{cluster}/_bootstrap/kustomization.yaml"])

        with (
            patch("opi.jobs.service_orphan_sweep.get_git_repo", MagicMock(return_value=repo)),
            patch("opi.jobs.service_orphan_sweep.credentials_from_repo_config", MagicMock()),
        ):
            report = await sweep([], cluster=cluster)

        assert report["gitops_folders"][0]["classification"] == "expected"

    @pytest.mark.asyncio
    async def test_de_inventaris_leest_de_laatste_stand(self, tmp_path) -> None:
        """Zonder een sync wordt er geoordeeld op een stand die willekeurig oud kan zijn."""
        repo = AsyncMock()
        repo.list_tree = AsyncMock(return_value=[])

        with (
            patch("opi.jobs.service_orphan_sweep.get_git_repo", MagicMock(return_value=repo)),
            patch("opi.jobs.service_orphan_sweep.credentials_from_repo_config", MagicMock()),
        ):
            await sweep([], cluster="sandboxed-local")

        repo.sync.assert_awaited()
        assert repo.list_tree.await_args is not None
        assert repo.list_tree.await_args.args[1] == repo.sync.return_value


class TestArgocdApplicationInventory:
    """The Applications INSIDE a project folder have to be weighed too (#600).

    The folder itself is `expected` as long as the project exists, so nothing looked at
    what was in it: the project application of kalis-orb stayed behind on staging without
    a deployment on that cluster, pointed at a namespace that was gone, and stood on
    Unknown forever.
    """

    @staticmethod
    def _repo(paths: list[str]) -> AsyncMock:
        repo = AsyncMock()
        repo.list_tree = AsyncMock(return_value=paths)
        return repo

    @staticmethod
    async def _sweep(repo: AsyncMock, project_yamls: list[dict], cluster: str = "odcn-staging") -> dict:
        with (
            patch("opi.jobs.service_orphan_sweep.get_git_repo", MagicMock(return_value=repo)),
            patch("opi.jobs.service_orphan_sweep.credentials_from_repo_config", MagicMock()),
        ):
            return await sweep(project_yamls, cluster=cluster)

    @pytest.mark.asyncio
    async def test_the_project_application_without_a_deployment_here_is_an_orphan_candidate(self) -> None:
        repo = self._repo(["odcn-staging/kalis-orb/kalis-orb-project-argocd-application.yaml"])

        report = await self._sweep(repo, [{"name": "kalis-orb", "deployments": []}])

        entry = report["argocd_applications"][0]
        assert entry["name"] == "kalis-orb-project"
        assert entry["project"] == "kalis-orb"
        assert entry["path"] == "odcn-staging/kalis-orb/kalis-orb-project-argocd-application.yaml"
        assert entry["classification"] == CONFIRMABLE
        assert report["summary"][CONFIRMABLE] == 1

    @pytest.mark.asyncio
    async def test_the_project_application_with_a_deployment_here_is_expected(self) -> None:
        repo = self._repo(
            [
                "odcn-staging/kalis-orb/kalis-orb-project-argocd-application.yaml",
                "odcn-staging/kalis-orb/kalis-orb-test-argocd-application.yaml",
            ]
        )
        project = {"name": "kalis-orb", "deployments": [{"name": "test", "cluster": "odcn-staging"}]}

        report = await self._sweep(repo, [project])

        assert {entry["classification"] for entry in report["argocd_applications"]} == {"expected"}

    @pytest.mark.asyncio
    async def test_a_left_behind_deployment_application_is_an_orphan_candidate(self) -> None:
        repo = self._repo(
            [
                "odcn-staging/kalis-orb/kalis-orb-project-argocd-application.yaml",
                "odcn-staging/kalis-orb/kalis-orb-test-argocd-application.yaml",
                "odcn-staging/kalis-orb/kalis-orb-weg-argocd-application.yaml",
            ]
        )
        project = {"name": "kalis-orb", "deployments": [{"name": "test", "cluster": "odcn-staging"}]}

        report = await self._sweep(repo, [project])

        classifications = {entry["name"]: entry["classification"] for entry in report["argocd_applications"]}
        assert classifications == {
            "kalis-orb-project": "expected",
            "kalis-orb-test": "expected",
            "kalis-orb-weg": CONFIRMABLE,
        }

    @pytest.mark.asyncio
    async def test_the_bootstrap_and_infrastructure_folders_are_left_to_the_folder_section(self) -> None:
        """Those two have no project file naming their Applications; the folder is the subject."""
        repo = self._repo(
            [
                "odcn-staging/_bootstrap/bootstrap-argocd-application.yaml",
                "odcn-staging/kalis-orb-infrastructure/kalis-orb-db-argocd-application.yaml",
            ]
        )

        report = await self._sweep(repo, [{"name": "kalis-orb", "deployments": []}])

        assert report["argocd_applications"] == []

    @pytest.mark.asyncio
    async def test_a_failing_tree_reports_an_error_and_no_entries(self) -> None:
        """An empty list from a broken inventory would call every Application an orphan."""
        repo = self._repo([])
        repo.list_tree = AsyncMock(side_effect=ConnectionError("forgejo weg"))

        report = await self._sweep(repo, [{"name": "kalis-orb", "deployments": []}])

        assert report["argocd_applications"] == []
        assert any("gitops folder inventory failed" in error for error in report["errors"]), report["errors"]
