"""De connectielimiet van de databaserollen is instelbaar (RC-201).

Gemeten op de drie plekken waar hij iets doet: de samenvoeging (deployment boven project
boven de dienststandaard), de connector (alleen een ALTER ROLE bij een verschil) en de
manager (beide rollen van een deployment, ook als de inloggegevens al kloppen).
"""

from __future__ import annotations

import copy
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import asyncpg
import pytest
from opi.connectors.postgres import PostgresConnector, PostgresExecutionError, PostgresValidationError
from opi.forms.visualizers.bridge import editable_to_form_field
from opi.forms.visualizers.providers import ConnectionLimitOptionsProvider
from opi.manager.database_manager import DatabaseManager
from opi.services.catalog.config_settings import SettingError
from opi.services.catalog.postgresql_database.actions import postgresql_database_actions
from opi.services.catalog.postgresql_database.connection_limit import (
    CONNECTION_LIMIT,
    deployment_connection_limit,
)
from opi.services.catalog.postgresql_database.visualizers import (
    CONNECTION_LIMIT_FIELD,
    DEPLOYMENT_CONNECTION_LIMIT_FIELD,
)
from opi.services.project_schema import ProjectIntegrityError
from opi.services.project_validation import validate_service_configs
from opi.services.registry import get_service
from opi.services.services import deployment_index, service_entry_name
from opi.services.services_enums import ServiceType

from forms.test_modal_noop_roundtrip import _project as _sweep_project  # type: ignore[import-not-found]
from forms.test_modal_noop_roundtrip import _roundtrip  # type: ignore[import-not-found]

_PG = ServiceType.POSTGRESQL_DATABASE.value


def _project(project_config: dict[str, Any] | None = None, **deployment_configs: dict[str, Any]) -> dict[str, Any]:
    pg: Any = {"name": _PG, "config": project_config} if project_config is not None else _PG
    return {
        "name": "proj",
        "services": [pg],
        "deployments": [
            {
                "name": name,
                "cluster": "local",
                "services": [{"reference": _PG, "config": config}] if config is not None else [_PG],
            }
            for name, config in (deployment_configs or {"test": None}).items()
        ],
    }


# --- samenvoegen ------------------------------------------------------------------


def test_zonder_waarde_blijft_het_twintig() -> None:
    assert deployment_connection_limit(_project(), "test") == 20
    assert deployment_connection_limit(_project({}, test={}), "test") == 20


def test_de_projectwaarde_geldt_voor_elke_deployment() -> None:
    project = _project({"connection-limit": 30}, test=None, productie={})
    assert deployment_connection_limit(project, "test") == 30
    assert deployment_connection_limit(project, "productie") == 30


def test_een_deployment_overschrijft_alleen_zichzelf() -> None:
    project = _project({"connection-limit": 30}, test=None, pr_250={"connection-limit": 80})
    assert deployment_connection_limit(project, "pr_250") == 80
    assert deployment_connection_limit(project, "test") == 30


# --- de speelruimte ---------------------------------------------------------------


@pytest.mark.parametrize("waarde", [0, 501, True])
@pytest.mark.parametrize("laag", ["project", "deployment"])
def test_buiten_de_speelruimte_wordt_geweigerd_met_de_melding_van_check(waarde: object, laag: str) -> None:
    config = {"connection-limit": waarde}
    project = _project(config) if laag == "project" else _project({}, test=config)
    with pytest.raises(SettingError) as verwacht:
        CONNECTION_LIMIT.check(waarde)
    with pytest.raises(ProjectIntegrityError) as geweigerd:
        validate_service_configs(project)
    assert str(verwacht.value) in str(geweigerd.value)


def test_elke_waarde_binnen_de_speelruimte_is_geldig() -> None:
    validate_service_configs(_project({"connection-limit": 500}, test={"connection-limit": 37}))
    validate_service_configs(_project({"scope": "project", "connection-limit": 1}))


def test_de_grenzen_staan_alleen_in_de_declaratie() -> None:
    assert (CONNECTION_LIMIT.minimum, CONNECTION_LIMIT.maximum, CONNECTION_LIMIT.default) == (1, 500, 20)
    # Sinds RC-327 declareert deze dienst ook de CNPG-velden van scope: project; die
    # staan hier niet herhaald, want dat zou de grenzen op een tweede plek vastleggen.
    assert CONNECTION_LIMIT in get_service(ServiceType.POSTGRESQL_DATABASE).config_settings()


# --- de connector -----------------------------------------------------------------


def _connector(rolconnlimit: int | None) -> tuple[PostgresConnector, AsyncMock]:
    connector = PostgresConnector("h", "admin", "pw")
    conn = AsyncMock()
    conn.fetchval.return_value = rolconnlimit
    connector._get_or_create_connection = AsyncMock(return_value=conn)  # type: ignore[method-assign]
    return connector, conn


@pytest.mark.asyncio
async def test_een_nieuwe_rol_krijgt_de_meegegeven_limiet() -> None:
    connector, conn = _connector(None)
    await connector.create_user("proj_test", "DummyWachtwoord123abc", connection_limit=37)
    (sql,) = [call.args[0] for call in conn.execute.await_args_list]
    assert sql.endswith("CONNECTION LIMIT 37")


@pytest.mark.asyncio
async def test_een_bestaande_rol_volgt_een_gewijzigde_waarde() -> None:
    connector, conn = _connector(20)
    result = await connector.set_connection_limit("proj_test", 80)
    assert result == {"status": "updated", "previous": 20, "connection_limit": 80}
    conn.fetchval.assert_awaited_once_with("SELECT rolconnlimit FROM pg_roles WHERE rolname = $1", "proj_test")
    conn.execute.assert_awaited_once_with('ALTER ROLE "proj_test" CONNECTION LIMIT 80')


@pytest.mark.asyncio
async def test_zonder_wijziging_geen_alter_role() -> None:
    connector, conn = _connector(20)
    result = await connector.set_connection_limit("proj_test", 20)
    assert result["status"] == "unchanged"
    conn.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_een_ontbrekende_rol_wordt_gemeld_zonder_alter() -> None:
    connector, conn = _connector(None)
    result = await connector.set_connection_limit("proj_test", 80)
    assert result == {"status": "not_found", "previous": None, "connection_limit": 80}
    conn.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_een_databasefout_bij_het_zetten_wordt_een_connectorfout() -> None:
    connector, conn = _connector(20)
    conn.execute.side_effect = asyncpg.InsufficientPrivilegeError("permission denied to alter role")
    with pytest.raises(PostgresExecutionError, match="permission denied to alter role"):
        await connector.set_connection_limit("proj_test", 80)


@pytest.mark.parametrize("waarde", [0, -1, True, "20"])
@pytest.mark.asyncio
async def test_de_connector_zet_alleen_een_positief_getal_in_ddl(waarde: Any) -> None:
    connector, conn = _connector(20)
    with pytest.raises(PostgresValidationError):
        await connector.set_connection_limit("proj_test", waarde)
    with pytest.raises(PostgresValidationError):
        await connector.create_user("proj_test", "DummyWachtwoord123abc", connection_limit=waarde)
    conn.execute.assert_not_awaited()


# --- de manager -------------------------------------------------------------------


class _Rollen:
    """Een server met rollen en hun limiet, achter de connectoraanroepen die de manager doet."""

    def __init__(self, **limieten: int) -> None:
        self.limieten = dict(limieten)
        self.alters: list[tuple[str, int]] = []
        self.wachtwoorden: list[str] = []

    async def create_user(
        self, username: str, password: str, database_privileges: Any = None, *, connection_limit: int
    ) -> dict[str, str]:
        if username in self.limieten:
            return {"status": "exists"}
        self.limieten[username] = connection_limit
        return {"status": "created"}

    async def set_connection_limit(self, username: str, connection_limit: int) -> dict[str, Any]:
        vorige = self.limieten[username]
        if vorige == connection_limit:
            return {"status": "unchanged", "previous": vorige, "connection_limit": connection_limit}
        self.limieten[username] = connection_limit
        self.alters.append((username, connection_limit))
        return {"status": "updated", "previous": vorige, "connection_limit": connection_limit}

    async def update_user_password(self, username: str, new_password: str) -> dict[str, str]:
        self.wachtwoorden.append(username)
        return {"status": "success"}

    async def noop(self, *args: Any, **kwargs: Any) -> dict[str, str]:
        return {"status": "success"}

    async def no_own_schemas(self, *args: Any, **kwargs: Any) -> list[str]:
        """The application creates no schemas of its own in these tests (RC-541)."""
        return []


def _manager(rollen: _Rollen, stappen: list[tuple[str, str | None]]) -> DatabaseManager:
    progress = SimpleNamespace(
        add_task=lambda name, subject=None: stappen.append((name, subject)) or str(len(stappen)),
        complete_task=lambda task_id: None,
    )
    project_manager = SimpleNamespace(
        get_name=AsyncMock(return_value="proj"),
        get_progress_manager=lambda: progress,
        _add_secret_to_create=lambda *args: None,
    )
    mgr = DatabaseManager(project_manager=project_manager, db_host="h", admin_username="a", admin_password="p")
    connector = SimpleNamespace(
        create_user=rollen.create_user,
        set_connection_limit=rollen.set_connection_limit,
        update_user_password=rollen.update_user_password,
        update_user_privileges=rollen.noop,
        create_schema=rollen.noop,
        set_role_search_path=rollen.noop,
        set_role_setting=rollen.noop,
        grant_readonly_on_schema=rollen.noop,
        list_schemas_owned_by=rollen.no_own_schemas,
        restrict_database_to_roles=rollen.noop,
    )
    mgr._postgres_connector = connector  # type: ignore[assignment]
    return mgr


async def _verwerk(mgr: DatabaseManager, project: dict[str, Any], deployment: str) -> None:
    """Een herverwerking van een deployment waarvan de inloggegevens al kloppen."""
    bestaand = SimpleNamespace(password="DummyWachtwoord123abc", ro_password="DummyWachtwoord123ro")
    state = SimpleNamespace(database="proj_test", schema="proj_test", password="DummyWachtwoord123abc")
    deployment_dict = next(d for d in project["deployments"] if d["name"] == deployment)
    with (
        patch.object(DatabaseManager, "_deployment_uses_postgresql", AsyncMock(return_value=True)),
        patch.object(DatabaseManager, "_ensure_connection", lambda self: None),
        patch.object(DatabaseManager, "_get_existing_database_credentials_from_k8s", AsyncMock(return_value=bestaand)),
        patch.object(DatabaseManager, "_test_database_connection", AsyncMock(return_value=True)),
        patch.object(DatabaseManager, "_ensure_database_state", AsyncMock(return_value=state)),
        patch.object(DatabaseManager, "_get_deployment_database_generation", lambda self, *args: None),
        patch("opi.manager.database_manager.get_database_server", return_value="h"),
    ):
        await mgr.create_resources_for_deployment(project, deployment_dict, False)


@pytest.mark.asyncio
async def test_herverwerken_zet_beide_rollen_op_de_nieuwe_waarde() -> None:
    rollen = _Rollen(proj_test=20, proj_test_ro=20)
    stappen: list[tuple[str, str | None]] = []
    await _verwerk(_manager(rollen, stappen), _project({}, test={"connection-limit": 80}), "test")

    assert rollen.limieten == {"proj_test": 80, "proj_test_ro": 80}
    assert ("Connectielimiet", "proj_test: van 20 naar 80") in stappen
    assert ("Connectielimiet", "proj_test_ro: van 20 naar 80") in stappen
    # De limiet lift niet mee op de wachtwoordtak: de rw-rol houdt zijn wachtwoord.
    assert "proj_test" not in rollen.wachtwoorden


@pytest.mark.asyncio
async def test_herverwerken_zonder_wijziging_stuurt_geen_alter() -> None:
    rollen = _Rollen(proj_test=30, proj_test_ro=30)
    stappen: list[tuple[str, str | None]] = []
    await _verwerk(_manager(rollen, stappen), _project({"connection-limit": 30}), "test")

    assert rollen.alters == []
    assert ("Connectielimiet", "proj_test: 30, ongewijzigd") in stappen


@pytest.mark.asyncio
async def test_een_nieuwe_deployment_maakt_beide_rollen_met_de_limiet() -> None:
    rollen = _Rollen()
    mgr = _manager(rollen, [])
    with patch.object(DatabaseManager, "_get_existing_database_credentials_from_k8s", AsyncMock(return_value=None)):
        await mgr._resolve_database_credentials(
            "proj",
            "test",
            {"name": "test"},
            "proj_test",
            "proj_test",
            "proj_test",
            db_host="h",
            admin_username="a",
            admin_password="p",
            connection_limit=40,
        )
        await mgr._ensure_readonly_user(
            "test", {"name": "test"}, "proj_test", "proj_test", ["proj_test"], 40, db_host="h"
        )

    assert rollen.limieten == {"proj_test": 40, "proj_test_ro": 40}
    assert rollen.alters == []


@pytest.mark.asyncio
async def test_een_rol_die_er_niet_is_breekt_de_verwerking_af() -> None:
    """Een limiet op een rol die niet bestaat is geen "ongewijzigd": dan klopt er iets niet."""
    stappen: list[tuple[str, str | None]] = []
    mgr = _manager(_Rollen(), stappen)
    mgr._postgres_connector.set_connection_limit = AsyncMock(  # type: ignore[union-attr]
        return_value={"status": "not_found", "previous": None, "connection_limit": 80}
    )
    with pytest.raises(ValueError, match="proj_test does not exist"):
        await mgr._reconcile_connection_limit("proj_test", 80)
    assert stappen == []


@pytest.mark.asyncio
async def test_een_externe_kloon_zet_de_limiet_van_de_doelrol() -> None:
    """De kloonroute lost de inloggegevens zelf op, buiten ``create_resources_for_deployment``."""
    rollen = _Rollen(proj_test=20)
    mgr = _manager(rollen, [])
    project = _project({"connection-limit": 30}, test={"connection-limit": 80})
    mgr.project_manager.get_contents = AsyncMock(return_value=project)  # type: ignore[attr-defined]
    with (
        patch.object(DatabaseManager, "_ensure_connection", lambda self: None),
        patch.object(DatabaseManager, "_validate_external_source", AsyncMock(return_value={"table_count": 1})),
        patch.object(DatabaseManager, "_deployment_uses_postgresql", AsyncMock(return_value=True)),
        patch.object(DatabaseManager, "_get_database_config_for_deployment", AsyncMock(return_value=("h", "a", "p"))),
        patch.object(DatabaseManager, "_resolve_database_credentials", AsyncMock(return_value="DummyWachtwoord123abc")),
        patch.object(DatabaseManager, "_get_deployment_database_generation", lambda self, *args: None),
    ):
        result = await mgr._execute_external_clone("proj", "test", "bron", 5432, "u", "p", "db", "public", False)

    assert {"type": "credentials_resolved", "status": "success"} in result["operations"]
    assert rollen.alters == [("proj_test", 80)]


# --- de wizard --------------------------------------------------------------------


def test_de_keuzelijst_toont_de_tien_stappen() -> None:
    opties = ConnectionLimitOptionsProvider().get_options()
    assert [o["value"] for o in opties] == ["", "10", "20", "40", "50", "75", "100", "150", "200", "250", "500"]
    assert opties[0]["label"] == "Standaard van het platform (20)"


def test_een_bestaande_stap_komt_niet_dubbel_in_de_lijst() -> None:
    opties = ConnectionLimitOptionsProvider(current_value="20").get_options()
    assert [o for o in opties if o["value"] == "20"] == [{"value": "20", "label": "20"}]
    assert len(opties) == 11


def test_een_eigen_waarde_staat_op_zijn_plek_in_de_lijst() -> None:
    project = _project({"connection-limit": 37})
    veld = editable_to_form_field(CONNECTION_LIMIT_FIELD, project, edit_mode=True)
    assert veld.value == "37"
    waarden = [o["value"] for o in veld.options]
    assert waarden.index("37") == waarden.index("20") + 1
    assert {"value": "37", "label": "37 (eigen waarde)"} in veld.options


@pytest.mark.parametrize(
    ("project_config", "label"), [({"connection-limit": 30}, "Volg het project (30)"), ({}, "Volg het project (20)")]
)
def test_de_deployment_toont_wat_er_geldt_zonder_eigen_waarde(project_config: dict[str, Any], label: str) -> None:
    project = _project(project_config)
    veld = editable_to_form_field(
        get_service(ServiceType.POSTGRESQL_DATABASE).deployment_form_section(0).editables[0], project, edit_mode=True
    )
    assert veld.value == ""
    assert veld.options[0] == {"value": "", "label": label}


def test_een_leeg_veld_schrijft_geen_standaard_weg() -> None:
    assert CONNECTION_LIMIT_FIELD.editable.default is None
    assert DEPLOYMENT_CONNECTION_LIMIT_FIELD.editable.default is None
    assert DEPLOYMENT_CONNECTION_LIMIT_FIELD.editable.remove_when_none


def _met_limieten(project: dict[str, Any], deployment_waarde: int | None) -> dict[str, Any]:
    project = copy.deepcopy(project)
    for entry in project["services"]:
        if service_entry_name(entry) == _PG:
            entry["config"]["connection-limit"] = 37
    if deployment_waarde is not None:
        project["deployments"][0]["services"].append(
            {"reference": _PG, "config": {"connection-limit": deployment_waarde}}
        )
    return project


@pytest.mark.asyncio
@pytest.mark.parametrize("flow_id", ["modal-edit-postgresql-schemas", "modal-edit-postgresql-deployment-0"])
async def test_een_waarde_van_37_overleeft_de_wizard(flow_id: str) -> None:
    with patch("forms.test_modal_noop_roundtrip._project", side_effect=lambda: _met_limieten(_sweep_project(), 37)):
        _expected, result = await _roundtrip(flow_id)
    project_entry = next(e for e in result["services"] if service_entry_name(e) == _PG)
    assert project_entry["config"]["connection-limit"] == 37
    deployment_entry = next(e for e in result["deployments"][0]["services"] if service_entry_name(e) == _PG)
    assert deployment_entry["config"]["connection-limit"] == 37


@pytest.mark.asyncio
@pytest.mark.parametrize("flow_id", ["modal-edit-postgresql-schemas", "modal-edit-postgresql-deployment-0"])
async def test_een_leeg_veld_krijgt_er_geen_waarde_bij(flow_id: str) -> None:
    """De sweep staat toevoegingen toe; een weggeschreven 20 zou de projectwaarde overschaduwen."""
    _expected, result = await _roundtrip(flow_id)
    project_entry = next(e for e in result["services"] if service_entry_name(e) == _PG)
    assert "connection-limit" not in (project_entry.get("config") or {})
    for entry in result["deployments"][0].get("services", []):
        if service_entry_name(entry) == _PG:
            assert "connection-limit" not in (entry.get("config") or {})


# --- de knop ----------------------------------------------------------------------


def test_de_deploymentkaart_krijgt_een_knop_naar_de_limiet() -> None:
    project = _project({}, test=None, productie=None)
    (knop,) = [a for a in postgresql_database_actions(project, "productie") if a.label == "Connectielimiet"]
    assert knop.modal_endpoint == "/projects/proj/modal-wizard/modal-edit-postgresql-deployment-1"
    assert knop.modal_title == "Connectielimiet - productie"
    assert knop.visible


@pytest.mark.parametrize(
    ("project", "expected"),
    [
        ({"deployments": ["kapot", {"name": "a"}, {"name": "b"}]}, 2),
        ({"deployments": [{"name": "a"}]}, None),
        ({"deployments": None}, None),
        ({}, None),
    ],
)
def test_deployment_index(project: dict[str, Any], expected: int | None) -> None:
    assert deployment_index(project, "b") == expected


@pytest.mark.parametrize(
    ("project", "deployment"),
    [
        ({**_project({}), "services": ["minio-storage"]}, "test"),
        (_project({}), "bestaat-niet"),
    ],
)
def test_geen_knop_zonder_database_of_zonder_deployment(project: dict[str, Any], deployment: str) -> None:
    assert [a for a in postgresql_database_actions(project, deployment) if a.label == "Connectielimiet"] == []
