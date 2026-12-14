"""Unit tests for the ephemeral database console feature."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import unquote

import pytest
import yaml
from opi.core.authz.actions import Action
from opi.core.cluster_config import CLUSTER_CONFIG, RoutingApi
from opi.generation.manifests import render_template
from opi.http.render.templates_lotc import templates_lotc
from opi.manager.db_console_manager import (
    ANNOT_ACCESS,
    ANNOT_OPENED_BY,
    ANNOT_TOOL,
    AUTH_WALL_SIDECAR,
    DbConsoleAccess,
    DbConsoleError,
    DbConsoleManager,
    DbConsoleSession,
    DbConsoleTool,
)
from opi.runtime.periodic.db_console_reaper import DbConsoleReaper
from opi.services.secrets import DatabaseSecret
from opi.services.sidecars import declared_sidecar_resources
from opi.utils import naming

# --------------------------------------------------------------------- naming


def test_db_console_naming_helpers():
    name = naming.generate_db_console_name("My-Proj", "Prod", "abcd1234")
    assert name == "dbconsole-my-proj-prod-abcd1234"
    assert len(name) <= 63

    assert naming.generate_db_console_client_id("abcd1234") == "dbconsole-abcd1234"

    host = naming.generate_db_console_hostname("My-Proj", "abcd1234", ".sandbox.rijksapp.dev")
    assert host == "dbconsole-my-proj-abcd1234.sandbox.rijksapp.dev"


# ----------------------------------------------------------- auth-wall template


def test_sidecar_uses_email_file_when_configured():
    """With an emails configmap the wall switches to --authenticated-emails-file."""
    out = render_template(
        "sidecar-authorization-wall.yaml.jinja",
        {
            "section": "container",
            "sidecar_resources": declared_sidecar_resources(AUTH_WALL_SIDECAR),
            "name": "dbconsole-x",
            "namespace": "rig-proj",
            "project": {"name": "proj"},
            "application_port": 8081,
            "hostname": "dbconsole-x.example.com",
            "authorization_wall": {
                "issuer_url": "https://kc/realms/operations-manager",
                "client_id": "dbconsole-x",
                "keycloak_secret_name": "dbconsole-x",
                "cookie_secret_name": "dbconsole-x",
                "authenticated_emails_configmap": "dbconsole-x-emails",
            },
        },
    )
    assert "--authenticated-emails-file=/etc/oauth2-proxy/authenticated-emails/emails.txt" in out
    assert "--email-domain=*" not in out


def test_sidecar_falls_back_to_email_domain_for_normal_deployments():
    """Without the emails configmap var, behaviour is unchanged (backward compatible)."""
    out = render_template(
        "sidecar-authorization-wall.yaml.jinja",
        {
            "section": "container",
            "sidecar_resources": declared_sidecar_resources(AUTH_WALL_SIDECAR),
            "name": "app",
            "namespace": "rig-proj",
            "project": {"name": "proj"},
            "application_port": 8080,
            "hostname": "app.example.com",
            "authorization_wall": {
                "issuer_url": "https://kc/realms/proj",
                "client_id": "proj-app",
                "keycloak_secret_name": "app-keycloak",
                "cookie_secret_name": "app-oauth2-cookie",
            },
        },
    )
    assert "--email-domain=*" in out
    assert "--authenticated-emails-file" not in out


# ----------------------------------------------------------------- pod template


def _render_pod(tool: str, port: int, args: list[str]) -> dict:
    aw = {
        "issuer_url": "https://kc/realms/operations-manager",
        "client_id": "dbconsole-abcd1234",
        "keycloak_secret_name": "dbconsole-proj-dep-abcd1234",
        "cookie_secret_name": "dbconsole-proj-dep-abcd1234",
        "authenticated_emails_configmap": "dbconsole-proj-dep-abcd1234-emails",
    }
    out = render_template(
        "db-console-pod.yaml.jinja",
        {
            "name": "dbconsole-proj-dep-abcd1234",
            "namespace": "rig-proj",
            "project": {"name": "proj"},
            "cluster": "odcn-production",
            "extra_labels": {"rig.zad/db-console": "abcd1234"},
            "extra_annotations": {"rig.zad/expires-at": "2026-06-26T22:00:00+00:00"},
            "target_deployment": "dep",
            "ttl_seconds": 3600,
            "tool_image": f"image:{tool}",
            "application_port": port,
            "tool_args": args,
            "secret_name": "dbconsole-proj-dep-abcd1234",
            "hostname": "dbconsole-abcd1234.example.com",
            "authorization_wall": aw,
            "sidecar_resources": declared_sidecar_resources(AUTH_WALL_SIDECAR),
        },
    )
    return yaml.safe_load(out)


def test_pod_renders_valid_yaml_with_auth_wall_and_target_label():
    doc = _render_pod("pgweb", 8081, ["--bind=0.0.0.0", "--listen=8081", "--readonly"])
    assert doc["kind"] == "Pod"
    assert doc["spec"]["restartPolicy"] == "Never"
    assert doc["spec"]["activeDeadlineSeconds"] == 3600
    # Load-bearing: deployment label must be the TARGET deployment for the NetworkPolicy.
    assert doc["spec"]["template"]["metadata"]["labels"] if False else doc["metadata"]["labels"]["deployment"] == "dep"
    # app label stays the console's own name so its Service selects only this pod.
    assert doc["metadata"]["labels"]["app"] == "dbconsole-proj-dep-abcd1234"
    names = [c["name"] for c in doc["spec"]["containers"]]
    assert names == ["console", "authorization-wall"]


@pytest.mark.parametrize(("tool", "port"), [("pgweb", 8081), ("dbgate", 3000)])
def test_pod_oauth2_upstream_matches_tool_port(tool, port):
    doc = _render_pod(tool, port, [])
    wall = next(c for c in doc["spec"]["containers"] if c["name"] == "authorization-wall")
    assert f"--upstream=http://localhost:{port}" in wall["args"]


# ----------------------------------------------------------- bundle: route per routing API


@pytest.fixture
def gateway_routing_cluster(monkeypatch: pytest.MonkeyPatch) -> str:
    """Put the sandbox cluster in gateway routing for the duration of one test."""
    ingress = {**CLUSTER_CONFIG["sandboxed-local"]["ingress"], "routing": RoutingApi.GATEWAY}
    monkeypatch.setitem(CLUSTER_CONFIG["sandboxed-local"], "ingress", ingress)
    return "sandboxed-local"


def _bundle_kwargs(cluster: str) -> dict:
    return {
        "namespace": "rig-proj",
        "common": {
            "name": "dbconsole-proj-dep-abcd1234",
            "namespace": "rig-proj",
            "project": {"name": "proj"},
            "cluster": cluster,
            "extra_labels": {"rig.zad/db-console": "abcd1234"},
            "extra_annotations": {"rig.zad/expires-at": "2026-06-26T22:00:00+00:00"},
            "service_account_name": "proj-serviceaccount",
        },
        "secret_data": {"cookie-secret": "x"},
        "emails": ["a@b.nl"],
        "authorization_wall": {
            "issuer_url": "https://kc/realms/operations-manager",
            "client_id": "dbconsole-abcd1234",
            "keycloak_secret_name": "dbconsole-proj-dep-abcd1234",
            "cookie_secret_name": "dbconsole-proj-dep-abcd1234",
            "authenticated_emails_configmap": "dbconsole-proj-dep-abcd1234-emails",
            "banner": "Tijdelijke databaseconsole",
        },
        "target_deployment": "dep",
        "tool_image": "image:pgweb",
        "image_pull_policy": "IfNotPresent",
        "application_port": 8081,
        "tool_args": [],
        "hostname": "dbconsole-abcd1234.sandbox.rijksapp.dev",
        "cluster": cluster,
    }


async def _render_bundle(cluster: str) -> dict:
    """Render the full bundle through the real code path and return the route document.

    ``apply_bundle`` is the only thing stubbed out: it is the kubectl call, and everything
    up to it (the template choice included) runs for real.
    """
    with patch("opi.manager.db_console_manager.create_kubectl_connector", return_value=MagicMock()):
        manager = DbConsoleManager()
    with patch("opi.manager.db_console_manager.apply_bundle", new=AsyncMock(return_value=(True, ""))) as apply_mock:
        await manager._apply_bundle(**_bundle_kwargs(cluster))
    manifests = apply_mock.call_args[0][2]
    return yaml.safe_load(manifests[-1])  # "route" is the last entry of `order`


@pytest.mark.asyncio
async def test_the_bundle_pod_gives_the_wall_sidecar_its_declared_resources() -> None:
    """A console pod has no project file and is never tuned, so the wall sidecar has to
    render on exactly what the service declares, not on an empty or missing block."""
    with patch("opi.manager.db_console_manager.create_kubectl_connector", return_value=MagicMock()):
        manager = DbConsoleManager()
    with patch("opi.manager.db_console_manager.apply_bundle", new=AsyncMock(return_value=(True, ""))) as apply_mock:
        await manager._apply_bundle(**_bundle_kwargs("sandboxed-local"))
    manifests = apply_mock.call_args[0][2]
    pod = yaml.safe_load(manifests[4])  # "pod" is the fifth entry of `order`

    declared = declared_sidecar_resources(AUTH_WALL_SIDECAR)[AUTH_WALL_SIDECAR]
    wall = next(c for c in pod["spec"]["containers"] if c["name"] == AUTH_WALL_SIDECAR)
    assert wall["resources"] == {
        "requests": {"memory": declared["requests_memory"], "cpu": declared["requests_cpu"]},
        "limits": {"memory": declared["limits_memory"], "cpu": declared["limits_cpu"]},
    }


@pytest.mark.asyncio
async def test_the_bundle_route_is_an_ingress_in_ingress_routing() -> None:
    route = await _render_bundle("sandboxed-local")
    assert route["kind"] == "Ingress"
    assert route["spec"]["rules"][0]["host"] == "dbconsole-abcd1234.sandbox.rijksapp.dev"


@pytest.mark.asyncio
async def test_the_bundle_route_is_an_httproute_on_the_shared_listener_in_gateway_routing(
    gateway_routing_cluster: str,
) -> None:
    """The console hostname sits in the cluster zone, so it rides the Gateway's own
    certificate and claims no ListenerSet of its own."""
    route = await _render_bundle(gateway_routing_cluster)
    assert route["kind"] == "HTTPRoute"
    assert route["spec"]["parentRefs"][0] == {
        "group": "gateway.networking.k8s.io",
        "kind": "Gateway",
        "name": "rig-gateway",
        "namespace": "rig-gateway",
        "sectionName": "https",
    }


# ------------------------------------------------------------------ tool config


def _db_secret(**kw) -> DatabaseSecret:
    base = {
        "host": "rig-db-rw",
        "port": 5432,
        "username": "proj_dep",
        "password": "secretpw1",
        "database": "proj_dep",
        "schema": "proj_dep",
        "ro_username": "proj_dep_ro",
        "ro_password": "readpw1",
    }
    return DatabaseSecret(**{**base, **kw})


def test_tool_config_pgweb_builds_database_url():
    _image, port, args, secret = DbConsoleManager._tool_config(
        DbConsoleTool.PGWEB, _db_secret(), "app_user", "app_pw", DbConsoleAccess.READ
    )
    assert port == 8081
    assert "--lock-session" in args  # pins to the single connection; no host switching
    assert secret["DATABASE_URL"].startswith("postgresql://app_user:app_pw@rig-db-rw:5432/proj_dep")


def test_tool_config_pgweb_sets_no_search_path():
    """The role's own default search_path holds, so the console sees every schema it may read."""
    _image, _port, _args, secret = DbConsoleManager._tool_config(
        DbConsoleTool.PGWEB, _db_secret(), "proj_dep_ro", "readpw1", DbConsoleAccess.READ
    )
    assert "search_path" not in secret["DATABASE_URL"]


@pytest.mark.parametrize(("access", "lock_timeout"), [(DbConsoleAccess.READ, False), (DbConsoleAccess.WRITE, True)])
def test_the_session_timeouts_travel_in_the_connection_options(access, lock_timeout):
    """An abandoned transaction ends by itself; only a write console carries a lock_timeout."""
    _image, _port, _args, secret = DbConsoleManager._tool_config(
        DbConsoleTool.PGWEB, _db_secret(), "proj_dep", "secretpw1", access
    )
    options = unquote(secret["DATABASE_URL"].split("?options=", 1)[1])
    assert "-c idle_in_transaction_session_timeout=60s" in options
    assert "-c statement_timeout=60s" in options
    assert ("-c lock_timeout=5s" in options) is lock_timeout


def test_tool_config_dbgate_single_connection_env():
    _image, port, _args, secret = DbConsoleManager._tool_config(
        DbConsoleTool.DBGATE, _db_secret(), "proj_dep", "secretpw1", DbConsoleAccess.READ
    )
    assert port == 3000
    assert secret["CONNECTIONS"] == "con1"
    assert secret["SERVER_con1"] == "rig-db-rw"
    assert secret["USER_con1"] == "proj_dep"
    assert secret["ENGINE_con1"] == "postgres@dbgate-plugin-postgres"
    assert secret["DISABLE_VOLATILE_CONNECTIONS"] == "1"  # no ad-hoc connections


def test_reading_connects_as_the_read_only_role():
    assert DbConsoleManager._credentials(_db_secret(), DbConsoleAccess.READ) == ("proj_dep_ro", "readpw1")


def test_writing_connects_as_the_deployments_own_user():
    assert DbConsoleManager._credentials(_db_secret(), DbConsoleAccess.WRITE) == ("proj_dep", "secretpw1")


def test_reading_without_a_read_only_role_refuses():
    """No fallback to the read-write user: a console that says read-only may not write."""
    with pytest.raises(DbConsoleError, match="read-only databaserol"):
        DbConsoleManager._credentials(_db_secret(ro_username="", ro_password=""), DbConsoleAccess.READ)


def test_writing_is_pgweb_only():
    """dbgate reads its connection out of separate env vars, which carry no session settings."""
    DbConsoleManager._check_tool_supports(DbConsoleTool.PGWEB, DbConsoleAccess.WRITE)
    DbConsoleManager._check_tool_supports(DbConsoleTool.DBGATE, DbConsoleAccess.READ)
    with pytest.raises(DbConsoleError, match="alleen met pgweb"):
        DbConsoleManager._check_tool_supports(DbConsoleTool.DBGATE, DbConsoleAccess.WRITE)


# ------------------------------------------------------- the access level on the pod


def _pod(annotations: dict[str, str]) -> dict:
    return {
        "metadata": {
            "name": "dbconsole-proj-dep-abcd1234",
            "labels": {"rig.zad/run": "abcd1234", "deployment": "dep"},
            "annotations": annotations,
        }
    }


def test_the_access_level_travels_in_a_pod_annotation():
    session = DbConsoleManager._session_from_pod(
        _pod({ANNOT_TOOL: "pgweb", ANNOT_ACCESS: "write", ANNOT_OPENED_BY: "u@x.nl"}), "rig-proj", "proj"
    )
    assert session.access is DbConsoleAccess.WRITE


def test_a_pod_without_the_annotation_reads_as_read_only():
    """A console from before RC-541 has no annotation, and read-only is the safe answer."""
    session = DbConsoleManager._session_from_pod(_pod({ANNOT_TOOL: "pgweb"}), "rig-proj", "proj")
    assert session.access is DbConsoleAccess.READ


# --------------------------------------------------------------- realm parsing


def test_zad_realm_parsed_from_discovery_url(monkeypatch):
    monkeypatch.setattr(
        "opi.manager.db_console_manager.settings.OIDC_DISCOVERY_URL",
        "https://keycloak.example/realms/operations-manager/.well-known/openid-configuration",
    )
    assert DbConsoleManager._zad_realm() == "operations-manager"
    assert DbConsoleManager._issuer_url() == "https://keycloak.example/realms/operations-manager"


def test_zad_realm_raises_without_discovery_url(monkeypatch):
    from opi.manager.db_console_manager import DbConsoleError

    monkeypatch.setattr("opi.manager.db_console_manager.settings.OIDC_DISCOVERY_URL", None)
    with pytest.raises(DbConsoleError):
        DbConsoleManager._zad_realm()


# --------------------------------------------- modal body renders via ROOS engine


def _fake_request():
    return SimpleNamespace(state=SimpleNamespace(csrf_token="tok"), scope={"type": "http"}, headers={})


def _render_modal_html(**ctx) -> str:
    tmpl = templates_lotc.get_template("shared/_db-console-modal.html.j2")
    # Een console starten of stoppen vraagt een operationele rol (RC-323). Deze renders
    # meten het aanzicht van wie dat mag; de leesrol heeft zijn eigen test.
    ctx.setdefault("mag_lezen", True)
    ctx.setdefault("mag_schrijven", True)
    ctx.setdefault("mag_openen", True)
    return tmpl.render(request=_fake_request(), **ctx)


def _session(access: DbConsoleAccess = DbConsoleAccess.READ) -> DbConsoleSession:
    return DbConsoleSession(
        session_id="abcd1234",
        name="dbconsole-proj-dep-abcd1234",
        namespace="rig-proj",
        project="proj",
        deployment="dep",
        tool=DbConsoleTool.PGWEB,
        access=access,
        opened_by="u@x.nl",
        hostname="dbconsole-abcd1234.example.com",
        url="https://dbconsole-abcd1234.example.com/",
        expires_at=datetime(2026, 6, 26, 22, 0, tzinfo=UTC),
    )


def test_modal_start_form_renders_through_roos():
    html = _render_modal_html(
        project_name="proj",
        deployment_name="dep",
        session=None,
        state="none",
        error=None,
        ttl_seconds=3600,
        enabled=True,
    )
    assert "Alleen lezen" in html
    assert "Lezen en schrijven" in html
    assert "/projects/proj/db-console/dep" in html
    assert "/projects/proj/db-console/dep/write" in html


def test_modal_starting_state_polls_status():
    html = _render_modal_html(
        project_name="proj",
        deployment_name="dep",
        session=None,
        state="starting",
        error=None,
        ttl_seconds=3600,
        enabled=True,
    )
    assert "opgestart" in html.lower()
    assert "/projects/proj/db-console/dep/status" in html  # self-polls while starting


def test_modal_running_state_renders_through_roos():
    html = _render_modal_html(
        project_name="proj",
        deployment_name="dep",
        session=_session(),
        state="running",
        error=None,
        ttl_seconds=3600,
        enabled=True,
    )
    assert "Console openen" in html
    assert "Console stoppen" in html


def test_modal_running_names_the_access_level():
    """Visible on a running console, so a reader knows whether it can write."""
    html = _render_modal_html(
        project_name="proj",
        deployment_name="dep",
        session=_session(DbConsoleAccess.WRITE),
        state="running",
        error=None,
        ttl_seconds=3600,
        enabled=True,
    )
    assert "lezen en schrijven" in html


def test_modal_running_hides_the_console_for_the_read_role():
    """A role that may not start this console may not use a running one either (RC-541)."""
    html = _render_modal_html(
        project_name="proj",
        deployment_name="dep",
        session=_session(),
        state="running",
        error=None,
        ttl_seconds=3600,
        enabled=True,
        mag_lezen=False,
        mag_schrijven=False,
        mag_openen=False,
    )
    assert "Console openen" not in html
    assert "https://dbconsole-abcd1234.example.com/" not in html
    assert "Console stoppen" not in html


def test_modal_running_hides_the_link_for_whoever_the_auth_wall_refuses():
    """mag_openen is the emails file of this console, so the link never outruns it (RC-541)."""
    html = _render_modal_html(
        project_name="proj",
        deployment_name="dep",
        session=_session(DbConsoleAccess.WRITE),
        state="running",
        error=None,
        ttl_seconds=3600,
        enabled=True,
        mag_lezen=True,
        mag_schrijven=True,
        mag_openen=False,
    )
    assert "Console openen" not in html
    assert "https://dbconsole-abcd1234.example.com/" not in html
    assert "Console stoppen" in html


def test_modal_new_shows_explanation_for_the_read_role():
    html = _render_modal_html(
        project_name="proj",
        deployment_name="dep",
        session=None,
        state="none",
        error=None,
        ttl_seconds=3600,
        enabled=True,
        mag_lezen=False,
        mag_schrijven=False,
    )
    assert "Je rol in dit project is alleen-lezen" in html
    assert "/projects/proj/db-console" not in html  # no start form


def test_modal_without_write_rights_offers_only_reading():
    html = _render_modal_html(
        project_name="proj",
        deployment_name="dep",
        session=None,
        state="none",
        error=None,
        ttl_seconds=3600,
        enabled=True,
        mag_schrijven=False,
    )
    assert "Alleen lezen" in html
    assert "Lezen en schrijven" not in html


def test_modal_error_renders_through_roos():
    html = _render_modal_html(
        project_name="proj",
        deployment_name="dep",
        session=None,
        state="none",
        error="Boem",
        ttl_seconds=3600,
        enabled=True,
    )
    assert "Boem" in html


# ----------------------------------------- role gate on start/stop (RC-323)
#
# A database console gives interactive access to the deployment's database, so
# starting/stopping one needs an operational role (developer/owner/admin), not
# plain project membership.

PROJECT_NAME = "db-console-role-target"
MEMBER_EMAIL = "member@example.com"
DEVELOPER_EMAIL = "developer@example.com"


@pytest.fixture
def project_with_roles():
    from opi.services.project_service import ProjectUser, get_project_service
    from opi.services.user_service import get_user_service

    service = get_project_service()
    saved_projects = dict(service._projects)
    service._projects.clear()
    service.register(
        project_name=PROJECT_NAME,
        api_key="k",
        filename=f"{PROJECT_NAME}.yaml",
        users=[
            ProjectUser(email=MEMBER_EMAIL, role="member"),
            ProjectUser(email=DEVELOPER_EMAIL, role="developer"),
        ],
    )
    yield service
    service._projects.clear()
    service._projects.update(saved_projects)
    get_user_service()._platform_admin_emails.discard(MEMBER_EMAIL)


def _role_request(email: str, form: dict[str, str]):
    return SimpleNamespace(
        state=SimpleNamespace(csrf_token="tok", user={"email": email}),
        scope={"type": "http"},
        headers={},
        form=AsyncMock(return_value=form),
    )


@pytest.mark.parametrize(("rollen", "mag"), [(["viewer"], False), (["developer"], True), (["ops"], True)])
def test_de_databaseconsole_hangt_aan_database_console(rollen: list[str], mag: bool) -> None:
    """De rolpoort staat sinds RC-392 op de route en niet in de handler.

    ``db_console_start`` en ``db_console_stop`` dragen ``database.console``; de dependency
    op de web-router beslist daarop voordat de handler draait.
    """
    from opi.core.authz.actions import Action, action_of
    from opi.core.authz.engine import Principal, PrincipalKind, Resource, Role, decide
    from opi.services.catalog.shared.db_console import db_console_start, db_console_stop

    assert action_of(db_console_start) is Action.DATABASE_CONSOLE
    assert action_of(db_console_stop) is Action.DATABASE_CONSOLE

    principal = Principal(
        kind=PrincipalKind.HUMAN,
        name=MEMBER_EMAIL,
        project=PROJECT_NAME,
        roles=frozenset(Role(rol) for rol in rollen),
    )
    resource = Resource(project=PROJECT_NAME, path=f"project/{PROJECT_NAME}/deployment/dep1", deployment="dep1")
    assert decide(principal, Action.DATABASE_CONSOLE, resource, step_up_fresh=True).allowed is mag


@pytest.mark.asyncio
async def test_db_console_start_allows_developer(project_with_roles) -> None:
    from opi.manager.db_console_manager import DbConsoleAccess as Access
    from opi.services.catalog.shared.db_console import db_console_start

    manager = MagicMock()
    manager.begin = AsyncMock(return_value=SimpleNamespace(session_id="run1"))

    with (
        patch("opi.services.catalog.shared.db_console.get_db_console_manager", return_value=manager),
        patch("opi.services.catalog.shared.db_console.spawn", lambda coro: coro.close()),
        patch("opi.services.catalog.shared.db_console._render", new=AsyncMock(return_value="rendered")),
    ):
        result = await db_console_start(
            request=_role_request(DEVELOPER_EMAIL, {"tool": "pgweb"}),
            project_name=PROJECT_NAME,
            deployment_name="dep1",
        )

    manager.begin.assert_called_once()
    args, kwargs = manager.begin.call_args
    assert args[:4] == (PROJECT_NAME, "dep1", DbConsoleTool.PGWEB, Access.READ)
    assert kwargs["opened_by"] == DEVELOPER_EMAIL
    assert result == "rendered"


@pytest.mark.asyncio
async def test_db_console_stop_allows_developer(project_with_roles) -> None:
    from opi.services.catalog.shared.db_console import db_console_stop

    manager = MagicMock()
    manager.teardown_session = AsyncMock(return_value="dep1")

    with (
        patch("opi.services.catalog.shared.db_console.get_db_console_manager", return_value=manager),
        patch("opi.services.catalog.shared.db_console._render", new=AsyncMock(return_value="rendered")),
    ):
        result = await db_console_stop(
            request=_role_request(DEVELOPER_EMAIL, {}),
            project_name=PROJECT_NAME,
            deployment_name="dep1",
            session_id="run1",
        )

    manager.teardown_session.assert_called_once_with(PROJECT_NAME, "dep1", "run1", ended_by=DEVELOPER_EMAIL)
    assert result == "rendered"


# ------------------------------------------------------------------ reaper TTL


def test_reaper_expiry_detection():
    now = datetime.now(UTC)
    assert DbConsoleReaper._is_expired((now - timedelta(minutes=1)).isoformat(), now) is True
    assert DbConsoleReaper._is_expired((now + timedelta(minutes=1)).isoformat(), now) is False
    assert DbConsoleReaper._is_expired(None, now) is False
    assert DbConsoleReaper._is_expired("not-a-date", now) is False


# ------------------------------------------------------------- runs registry


@pytest.mark.asyncio
async def test_runs_service_create_and_end(orm_db):
    from opi.services.runs_service import RunKind, RunsService, RunStatus

    svc = RunsService()
    result = await svc.create_run(
        kind=RunKind.DB_CONSOLE,
        session_id="abcd1234",
        cluster="sandboxed-local",
        project="proj",
        deployment="dep",
        namespace="rig-proj",
        name="dbconsole-proj-dep-abcd1234",
        spec={"tool": "pgweb", "mode": "ro"},
        url="https://x/",
        started_by="u@x.nl",
        expires_at=None,
    )
    assert result["session_id"] == "abcd1234"
    assert result["spec"] == {"tool": "pgweb", "mode": "ro"}
    assert result["status"] == "starting"

    await svc.mark_ended("abcd1234", RunStatus.EXPIRED, ended_by="reaper")
    latest = await svc.get_latest_run("proj", "dep", RunKind.DB_CONSOLE)
    assert latest["status"] == "expired"
    assert latest["ended_by"] == "reaper"


@pytest.mark.asyncio
async def test_get_latest_run_queries_newest(orm_db):
    from opi.services.runs_service import RunKind, RunsService

    svc = RunsService()
    for sid, nm in (("s1", "n1"), ("s2", "n2")):
        await svc.create_run(
            kind=RunKind.DB_CONSOLE,
            session_id=sid,
            cluster="c",
            project="proj",
            deployment="dep",
            namespace="ns",
            name=nm,
            spec={},
            url=None,
            started_by=None,
            expires_at=None,
        )
    latest = await svc.get_latest_run("proj", "dep", RunKind.DB_CONSOLE)
    assert latest["session_id"] == "s2"  # newest by started_at


def test_is_stale_starting():
    """A pod-less 'starting' run older than the window is reconcilable (so begin() can
    clear it instead of wedging forever); a fresh one, a terminal one, or None is not."""
    from opi.services.runs_support import is_stale_starting

    fresh = {"status": "starting", "started_at": datetime.now(UTC).isoformat()}
    stale = {"status": "starting", "started_at": (datetime.now(UTC) - timedelta(seconds=600)).isoformat()}
    assert is_stale_starting(fresh) is False
    assert is_stale_starting(stale) is True
    assert is_stale_starting({"status": "running", "started_at": stale["started_at"]}) is False
    assert is_stale_starting(None) is False


@pytest.mark.asyncio
async def test_pending_state_maps_registry(monkeypatch):
    """The status poll derives starting/failed/stale/none from the runs registry.

    pending_state is the shared runs_support helper used by both the db-console and
    job routers; here it is exercised for the db-console kind.
    """
    from opi.services import runs_support as r
    from opi.services.runs_service import RunKind

    class _FakeRuns:
        def __init__(self, run):
            self._run = run

        async def get_latest_run(self, *a, **k):
            return self._run

    async def call():
        return await r.pending_state("p", "d", RunKind.DB_CONSOLE, "console")

    # in-flight start -> 'starting'
    monkeypatch.setattr(
        r, "get_runs_service", lambda: _FakeRuns({"status": "starting", "started_at": datetime.now(UTC).isoformat()})
    )
    assert (await call())[0] == "starting"

    # failed start -> form + the recorded error
    monkeypatch.setattr(r, "get_runs_service", lambda: _FakeRuns({"status": "failed", "error_message": "boom"}))
    assert await call() == ("none", "boom")

    # no run -> 'none'
    monkeypatch.setattr(r, "get_runs_service", lambda: _FakeRuns(None))
    assert (await call())[0] == "none"

    # stale 'starting' (provisioning died) -> none + time-out message
    old = (datetime.now(UTC) - timedelta(seconds=600)).isoformat()
    monkeypatch.setattr(r, "get_runs_service", lambda: _FakeRuns({"status": "starting", "started_at": old}))
    state, err = await call()
    assert state == "none"
    assert err is not None
    assert "time-out" in err


def test_the_block_routes_are_mounted_on_the_web_router() -> None:
    """The service offers them through ``web_routers()``; forget that and the modal asks
    for a path that does not exist."""
    from opi.web.router import web_router

    paths = {getattr(route, "path", "") for route in web_router.routes}
    for path in (
        "/projects/{project_name}/db-console/{deployment_name}",
        "/projects/{project_name}/db-console/{deployment_name}/write",
        "/projects/{project_name}/db-console/{deployment_name}/modal",
        "/projects/{project_name}/db-console/{deployment_name}/status",
        "/projects/{project_name}/db-console/{deployment_name}/{session_id}/stop",
    ):
        assert path in paths, f"{path} is not mounted"


# ------------------- the gate and the step-up on the start routes (RC-541)
#
# The route carries the deployment in its PATH, so ``enforce_route_action`` weighs on THAT
# deployment and not on the project's highest marking. Every test runs the whole chain,
# first the gate and then the route, because the step-up comes out of the gate's decision.

CONSOLE_PROJECT = "db-console-deployment-weighing"
DEV_EMAIL = "dev@example.org"
OPS_EMAIL = "ops@example.org"
CONSOLE_PROJECT_DATA = {
    "name": CONSOLE_PROJECT,
    "deployments": [
        {"name": "prod", "cluster": "local", "environment": "productie", "components": [{"reference": "web"}]},
        {"name": "acc", "cluster": "local", "environment": "acceptatie", "components": [{"reference": "web"}]},
    ],
    "components": [{"name": "web"}],
}


def _console_project():
    from opi.services.members import MemberKind
    from opi.services.project_service import ProjectSummary, ProjectUser

    return ProjectSummary(
        name=CONSOLE_PROJECT,
        filename=f"{CONSOLE_PROJECT}.yaml",
        data=CONSOLE_PROJECT_DATA,
        users=[
            ProjectUser(email=DEV_EMAIL, roles=["developer"], type=MemberKind.PERSON),
            ProjectUser(email=OPS_EMAIL, roles=["ops"], type=MemberKind.PERSON),
        ],
    )


def _console_start_request(endpoint, email: str, deployment: str, *, verse_step_up: bool):
    from opi.services.step_up import STEP_UP_SESSION_KEY

    session = {STEP_UP_SESSION_KEY: datetime.now(UTC).isoformat()} if verse_step_up else {}
    return SimpleNamespace(
        state=SimpleNamespace(user={"email": email}, csrf_token="tok"),
        session=session,
        headers={},
        method="POST",
        url=SimpleNamespace(path=f"/projects/{CONSOLE_PROJECT}/db-console/{deployment}", query=""),
        scope={"route": SimpleNamespace(endpoint=endpoint), "type": "http"},
        path_params={"project_name": CONSOLE_PROJECT, "deployment_name": deployment},
        form=AsyncMock(return_value={"tool": "pgweb"}),
    )


async def _start_console(endpoint, email: str, deployment: str, *, verse_step_up: bool = False):
    """Run the route gate and then the route itself, and give back the manager it used."""
    from opi.http.auth.authz import enforce_route_action

    store = MagicMock()
    store.get.return_value = _console_project()
    users = MagicMock()
    users.is_platform_admin.return_value = False
    manager = MagicMock()
    manager.begin = AsyncMock(return_value=SimpleNamespace(session_id="run1"))
    request = _console_start_request(endpoint, email, deployment, verse_step_up=verse_step_up)

    with (
        patch("opi.http.auth.authz.get_project_store", return_value=store),
        patch("opi.http.auth.authz.get_user_service", return_value=users),
        patch("opi.services.catalog.shared.db_console.get_db_console_manager", return_value=manager),
        patch("opi.services.catalog.shared.db_console.spawn", lambda coro: coro.close()),
        patch("opi.services.catalog.shared.db_console._render", new=AsyncMock(return_value="rendered")),
    ):
        await enforce_route_action(request)
        result = await endpoint(request=request, project_name=CONSOLE_PROJECT, deployment_name=deployment)
    return result, manager


def _start_routes():
    from opi.services.catalog.shared.db_console import db_console_start, db_console_start_write

    return db_console_start, db_console_start_write


@pytest.mark.asyncio
@pytest.mark.parametrize("route_index", [0, 1])
async def test_a_developer_may_open_no_console_on_production(route_index: int) -> None:
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as excinfo:
        await _start_console(_start_routes()[route_index], DEV_EMAIL, "prod", verse_step_up=True)
    assert excinfo.value.status_code == 403


@pytest.mark.asyncio
async def test_a_developer_may_read_and_write_on_a_deployment_outside_production() -> None:
    """The project HAS production; the weighing is about the deployment you pick."""
    from opi.manager.db_console_manager import DbConsoleAccess as Access

    for endpoint, access in zip(_start_routes(), (Access.READ, Access.WRITE), strict=True):
        result, manager = await _start_console(endpoint, DEV_EMAIL, "acc")
        assert result == "rendered"
        assert manager.begin.call_args[0][3] is access


@pytest.mark.asyncio
async def test_a_developer_may_stop_a_console_outside_production() -> None:
    """The stop route carries the deployment too, so whoever may start may also stop."""
    from opi.http.auth.authz import enforce_route_action
    from opi.services.catalog.shared.db_console import db_console_stop

    store = MagicMock()
    store.get.return_value = _console_project()
    users = MagicMock()
    users.is_platform_admin.return_value = False
    manager = MagicMock()
    manager.teardown_session = AsyncMock(return_value="acc")
    request = SimpleNamespace(
        state=SimpleNamespace(user={"email": DEV_EMAIL}, csrf_token="tok"),
        session={},
        headers={},
        method="POST",
        url=SimpleNamespace(path=f"/projects/{CONSOLE_PROJECT}/db-console/acc/run1/stop", query=""),
        scope={"route": SimpleNamespace(endpoint=db_console_stop), "type": "http"},
        path_params={"project_name": CONSOLE_PROJECT, "deployment_name": "acc", "session_id": "run1"},
        form=AsyncMock(return_value={}),
    )

    with (
        patch("opi.http.auth.authz.get_project_store", return_value=store),
        patch("opi.http.auth.authz.get_user_service", return_value=users),
        patch("opi.services.catalog.shared.db_console.get_db_console_manager", return_value=manager),
        patch("opi.services.catalog.shared.db_console._render", new=AsyncMock(return_value="rendered")),
    ):
        await enforce_route_action(request)
        result = await db_console_stop(
            request=request, project_name=CONSOLE_PROJECT, deployment_name="acc", session_id="run1"
        )

    assert result == "rendered"
    manager.teardown_session.assert_called_once_with(CONSOLE_PROJECT, "acc", "run1", ended_by=DEV_EMAIL)


@pytest.mark.asyncio
async def test_stopping_a_session_of_another_deployment_finds_no_console() -> None:
    """The path deployment is the authorisation subject, so the session must belong to it."""
    with patch("opi.manager.db_console_manager.create_kubectl_connector", return_value=MagicMock()):
        manager = DbConsoleManager()
    manager._kubectl.get_resources_by_label = AsyncMock(return_value=[])
    manager.teardown = AsyncMock()

    result = await manager.teardown_session(CONSOLE_PROJECT, "acc", "run-of-prod", ended_by=DEV_EMAIL)

    assert result is None
    manager.teardown.assert_not_called()
    selector = manager._kubectl.get_resources_by_label.call_args[0][2]
    assert "rig.zad/run=run-of-prod" in selector
    assert "rig.zad/run-deployment=acc" in selector


@pytest.mark.asyncio
async def test_ops_reads_on_production_without_a_step_up() -> None:
    result, manager = await _start_console(_start_routes()[0], OPS_EMAIL, "prod")
    assert result == "rendered"
    manager.begin.assert_called_once()


@pytest.mark.asyncio
async def test_ops_writes_on_production_only_with_a_fresh_step_up() -> None:
    from fastapi import HTTPException
    from opi.manager.db_console_manager import DbConsoleAccess as Access

    _read, write_route = _start_routes()
    with pytest.raises(HTTPException) as excinfo:
        await _start_console(write_route, OPS_EMAIL, "prod")
    assert excinfo.value.status_code == 403
    assert "2-factor" in str(excinfo.value.detail)

    result, manager = await _start_console(write_route, OPS_EMAIL, "prod", verse_step_up=True)
    assert result == "rendered"
    assert manager.begin.call_args[0][3] is Access.WRITE


# ------------------------------------------------- the auth wall's list of addresses
# oauth2-proxy has no roles of its own, so whoever is on the list may use the console.
# The list therefore holds the members who may START this console (RC-541).

VIEWER_EMAIL = "viewer@example.org"
SERVICE_ACCOUNT_NAME = "project-api"


def _console_project_with_a_viewer():
    from opi.services.members import MemberKind
    from opi.services.project_service import ProjectSummary, ProjectUser

    return ProjectSummary(
        name=CONSOLE_PROJECT,
        filename=f"{CONSOLE_PROJECT}.yaml",
        data=CONSOLE_PROJECT_DATA,
        users=[
            ProjectUser(email=DEV_EMAIL, roles=["developer"], type=MemberKind.PERSON),
            ProjectUser(email=OPS_EMAIL, roles=["ops"], type=MemberKind.PERSON),
            ProjectUser(email=VIEWER_EMAIL, roles=["viewer"], type=MemberKind.PERSON),
            ProjectUser(name=SERVICE_ACCOUNT_NAME, roles=["ops"], type=MemberKind.SERVICE_ACCOUNT),
        ],
    )


def _allowed(action, deployment: str) -> list[str]:
    from opi.services.project_roles import members_allowed

    return members_allowed(_console_project_with_a_viewer(), action, deployment=deployment)


def test_the_read_console_leaves_out_a_viewer():
    assert _allowed(Action.DATABASE_CONSOLE, "acc") == [DEV_EMAIL, OPS_EMAIL]


def test_the_write_console_leaves_out_a_developer_on_production():
    assert _allowed(Action.DATABASE_CONSOLE_WRITE, "acc") == [DEV_EMAIL, OPS_EMAIL]


def test_a_step_up_grant_puts_nobody_on_the_list():
    """A list cannot carry a fresh step-up, so on production only the opener gets in.

    The manager adds the opener, whose step-up the gate just weighed (RC-541).
    """
    assert _allowed(Action.DATABASE_CONSOLE_WRITE, "prod") == []
    assert _allowed(Action.DATABASE_CONSOLE, "prod") == [OPS_EMAIL]


def test_a_service_account_is_never_on_the_list():
    assert SERVICE_ACCOUNT_NAME not in _allowed(Action.DATABASE_CONSOLE, "acc")


# ---------------------------------- the link weighs the same list as the auth wall


def _may_open(email: str, access: DbConsoleAccess, deployment: str, opened_by: str) -> bool:
    from opi.services.catalog.shared import db_console as module

    project = _console_project_with_a_viewer()
    session = SimpleNamespace(project=CONSOLE_PROJECT, deployment=deployment, access=access, opened_by=opened_by)
    with (
        patch.object(module, "get_current_user", return_value={"email": email}),
        patch.object(module, "get_project_store", return_value=SimpleNamespace(get=lambda _name: project)),
    ):
        return module._may_open(cast("Any", None), cast("Any", session))


def test_a_second_ops_member_sees_no_link_to_a_write_console_on_production():
    """The step-up of the opener authorises the opener, not a second ops member (RC-541)."""
    assert _may_open(OPS_EMAIL, DbConsoleAccess.WRITE, "prod", opened_by="first@example.org") is False
    assert _may_open(OPS_EMAIL, DbConsoleAccess.WRITE, "prod", opened_by=OPS_EMAIL) is True


def test_the_read_console_on_production_stays_open_for_every_ops_member():
    assert _may_open(OPS_EMAIL, DbConsoleAccess.READ, "prod", opened_by="first@example.org") is True
    assert _may_open(VIEWER_EMAIL, DbConsoleAccess.READ, "prod", opened_by="first@example.org") is False
