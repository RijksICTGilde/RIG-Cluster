"""Unit tests for the ad-hoc job run feature."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import yaml
from opi.generation.manifests import render_template
from opi.http.render.templates_lotc import templates_lotc
from opi.manager.job_manager import ANNOT_COMMAND, ANNOT_IMAGE, JobError, JobManager, JobRun
from opi.manager.run_support import ANNOT_EXPIRES, ANNOT_OPENED_BY, LABEL_RUN, LABEL_RUN_DEPLOYMENT
from opi.services.catalog.image_registries.naming import organization_name
from opi.utils import naming


def test_resolve_image_local_and_remote():
    from opi.manager.run_support import resolve_image

    # local/ -> strip prefix + never pull (Kind-loaded image)
    assert resolve_image("local/job-test:latest") == ("job-test:latest", "Never")
    # remote image -> unchanged + default pull policy
    assert resolve_image("ghcr.io/org/app:1") == ("ghcr.io/org/app:1", "IfNotPresent")
    assert resolve_image("ghcr.io/org/app:1", "Always") == ("ghcr.io/org/app:1", "Always")


def test_generate_job_name():
    name = naming.generate_job_name("My-Proj", "Prod", "ab12cd34")
    assert name == "job-my-proj-prod-ab12cd34"
    assert len(name) <= 63


def _render_tasks(items) -> str:
    req = SimpleNamespace(scope={"type": "http"}, headers={}, state=SimpleNamespace())
    tmpl = templates_lotc.get_template("bg/_tasks.html.j2")
    return tmpl.render(request=req, project_name="proj", items=items)


def test_tasks_tab_empty():
    html = _render_tasks([])
    assert "nog geen taken" in html.lower()


def test_tasks_tab_lists_runs_and_tasks():
    # Unified rows as produced by router_tasks._normalize_run / _normalize_task.
    items = [
        {
            "soort": "Project verversen",
            "deployment": None,
            "status": "Bezig",
            "active": True,
            "step": "Deployments aanmaken",
            "progress": 45,
            "door": "u@x.nl",
            "gestart": "2026-06-28T10:00:00+00:00",
            "beeindigd": None,
        },
        {
            "soort": "Job",
            "deployment": "dep",
            "status": "Voltooid",
            "active": False,
            "step": None,
            "progress": None,
            "door": "u@x.nl",
            "gestart": "2026-06-28T09:00:00+00:00",
            "beeindigd": "2026-06-28T09:01:00+00:00",
        },
    ]
    html = _render_tasks(items)
    assert "Job" in html
    assert "Project verversen" in html  # background task from the other table
    assert "Voltooid" in html
    assert "Bezig" in html
    # A running task shows its live step + progress.
    assert "Deployments aanmaken" in html
    assert "45%" in html
    # Sinds RC-133 gaat de datum door het gedeelde datumfilter: leesbaar, compacte maand,
    # en in onze eigen tijdzone. 09:00 UTC is in juni 11:00 in Amsterdam.
    assert "28 jun 2026 11:00" in html


def test_normalize_run_and_task():
    from opi.web.router_tasks import _normalize_run, _normalize_task

    run = _normalize_run({"kind": "db-console", "deployment": "dep", "status": "running", "started_by": "a@b.nl"})
    assert run["soort"] == "Databaseconsole"
    assert run["door"] == "a@b.nl"
    assert run["active"] is True
    assert run["status"] == "Bezig"  # status shown in Dutch
    assert run["step"] is None  # runs have no sub-step

    task = _normalize_task(
        {
            "task_type": "refresh_project",
            "status": "running",
            "created_by": "a@b.nl",
            "current_step": "Manifests genereren",
            "progress_percent": 30,
        }
    )
    assert task["soort"] == "Project verversen"
    assert task["active"] is True
    assert task["status"] == "Bezig"
    assert task["step"] == "Manifests genereren"
    assert task["progress"] == 30

    # A completed task is not active and reads as Voltooid.
    done = _normalize_task({"task_type": "refresh_project", "status": "completed"})
    assert done["active"] is False
    assert done["status"] == "Voltooid"
    # Unmapped types fall back to a humanized label.
    assert _normalize_task({"task_type": "some_new_type"})["soort"] == "Some new type"


def test_job_pod_renders_valid_yaml():
    doc = yaml.safe_load(
        render_template(
            "job-pod.yaml.jinja",
            {
                "name": "job-proj-dep-ab12",
                "namespace": "rig-proj",
                "project": {"name": "proj"},
                "cluster": "odcn-production",
                "extra_labels": {"rig.zad/run": "ab12", "rig.zad/run-kind": "job"},
                "extra_annotations": {"rig.zad/job-image": "img"},
                "target_deployment": "dep",
                "ttl_seconds": 3600,
                "image": "ghcr.io/x:1",
                "command": "alembic upgrade head",
                "db_secret_name": "dep-database",
            },
        )
    )
    assert doc["kind"] == "Pod"
    assert doc["spec"]["restartPolicy"] == "Never"
    assert doc["spec"]["activeDeadlineSeconds"] == 3600
    # deployment label = NetworkPolicy egress; app label = log stream target.
    assert doc["metadata"]["labels"]["deployment"] == "dep"
    assert doc["metadata"]["labels"]["app"] == "job-proj-dep-ab12"
    container = doc["spec"]["containers"][0]
    assert container["command"] == ["/bin/sh", "-c", "alembic upgrade head"]
    assert container["envFrom"] == [{"secretRef": {"name": "dep-database"}}]


def test_job_pod_without_command_runs_image_default():
    doc = yaml.safe_load(
        render_template(
            "job-pod.yaml.jinja",
            {
                "name": "job-proj-dep-ab12",
                "namespace": "rig-proj",
                "project": {"name": "proj"},
                "cluster": "local",
                "extra_labels": {},
                "extra_annotations": {},
                "target_deployment": "dep",
                "ttl_seconds": 3600,
                "image": "job-test",
                "command": "",
                "db_secret_name": None,
            },
        )
    )
    # No command override -> the image's own entrypoint/cmd runs.
    assert "command" not in doc["spec"]["containers"][0]


def test_job_pod_without_db_has_no_envfrom():
    doc = yaml.safe_load(
        render_template(
            "job-pod.yaml.jinja",
            {
                "name": "job-proj-dep-ab12",
                "namespace": "rig-proj",
                "project": {"name": "proj"},
                "cluster": "local",
                "extra_labels": {},
                "extra_annotations": {},
                "target_deployment": "dep",
                "ttl_seconds": 3600,
                "image": "busybox",
                "command": "echo hi",
                "db_secret_name": None,
            },
        )
    )
    assert "envFrom" not in doc["spec"]["containers"][0]


def _pod(phase: str) -> dict:
    return {
        "metadata": {
            "name": "job-proj-dep-ab12",
            "labels": {LABEL_RUN: "ab12", LABEL_RUN_DEPLOYMENT: "dep"},
            "annotations": {
                ANNOT_EXPIRES: "2026-06-27T22:00:00+00:00",
                ANNOT_OPENED_BY: "u@x.nl",
                ANNOT_IMAGE: "img:1",
                ANNOT_COMMAND: "alembic upgrade head",
            },
        },
        "status": {"phase": phase},
    }


def test_job_from_pod_maps_phase_to_state():
    assert JobManager._job_from_pod(_pod("Pending"), "rig-proj", "proj").state == "starting"
    assert JobManager._job_from_pod(_pod("Running"), "rig-proj", "proj").state == "running"
    assert JobManager._job_from_pod(_pod("Succeeded"), "rig-proj", "proj").state == "succeeded"
    assert JobManager._job_from_pod(_pod("Failed"), "rig-proj", "proj").state == "failed"
    run = JobManager._job_from_pod(_pod("Running"), "rig-proj", "proj")
    assert run.image == "img:1"
    assert run.command == "alembic upgrade head"


# ----------------------------------------------------- modal renders via ROOS


def _fake_request():
    return SimpleNamespace(state=SimpleNamespace(csrf_token="tok"), scope={"type": "http"}, headers={})


def _render_modal(**ctx) -> str:
    tmpl = templates_lotc.get_template("bg/_job-modal.html.j2")
    # Een job starten of stoppen vraagt een operationele rol (RC-323). Deze renders
    # meten het aanzicht van wie dat mag; de leesrol heeft zijn eigen test.
    ctx.setdefault("mag_uitvoeren", True)
    return tmpl.render(request=_fake_request(), **ctx)


def test_job_modal_form_renders():
    html = _render_modal(
        project_name="proj",
        deployment_name="dep",
        job=None,
        state="none",
        error=None,
        errors=None,
        form_image="",
        form_command="",
        ttl_seconds=3600,
        enabled=True,
    )
    assert "Job uitvoeren" in html
    assert 'name="image"' in html
    assert 'name="command"' in html


def test_job_modal_starting_without_job_shows_spinner_not_form():
    # Background provisioning: state=starting but the pod (job) isn't visible yet.
    # Must show the spinner + keep polling, NOT fall back to the form.
    html = _render_modal(
        project_name="proj",
        deployment_name="dep",
        job=None,
        state="starting",
        error=None,
        errors=None,
        form_image="",
        form_command="",
        ttl_seconds=3600,
        enabled=True,
    )
    assert "Job wordt gestart" in html
    assert "/projects/proj/jobs/dep/status" in html  # self-polls
    assert 'name="image"' not in html  # not the form


def test_job_modal_shows_field_error_inline():
    html = _render_modal(
        project_name="proj",
        deployment_name="dep",
        job=None,
        state="none",
        error=None,
        errors={"image": "Image is verplicht"},
        form_image="",
        form_command="",
        ttl_seconds=3600,
        enabled=True,
    )
    assert "Image is verplicht" in html  # inline field error, not an alert


def test_job_modal_running_renders_with_logs_and_stop():
    job = JobRun(
        session_id="ab12",
        name="job-proj-dep-ab12",
        namespace="rig-proj",
        project="proj",
        deployment="dep",
        image="img:1",
        command="alembic upgrade head",
        opened_by="u@x.nl",
        expires_at=datetime(2026, 6, 27, 22, 0, tzinfo=UTC),
        state="running",
    )
    html = _render_modal(
        project_name="proj", deployment_name="dep", job=job, state="running", error=None, ttl_seconds=3600, enabled=True
    )
    assert "Logs bekijken" in html
    assert "openLogViewer" in html
    assert "/projects/proj/jobs/ab12/stop" in html
    assert "/projects/proj/jobs/dep/status" in html  # self-polls while running


def test_job_modal_running_hides_stop_for_the_read_role():
    """A job keeps running regardless of who is looking, but member may not stop it."""
    job = JobRun(
        session_id="ab12",
        name="job-proj-dep-ab12",
        namespace="rig-proj",
        project="proj",
        deployment="dep",
        image="img:1",
        command="alembic upgrade head",
        opened_by="u@x.nl",
        expires_at=datetime(2026, 6, 27, 22, 0, tzinfo=UTC),
        state="running",
    )
    html = _render_modal(
        project_name="proj",
        deployment_name="dep",
        job=job,
        state="running",
        error=None,
        ttl_seconds=3600,
        enabled=True,
        mag_uitvoeren=False,
    )
    assert "Logs bekijken" in html  # viewing logs is membership-level, still shown
    assert "/projects/proj/jobs/ab12/stop" not in html


def test_job_modal_new_shows_explanation_for_the_read_role():
    html = _render_modal(
        project_name="proj",
        deployment_name="dep",
        job=None,
        state="none",
        error=None,
        ttl_seconds=3600,
        enabled=True,
        mag_uitvoeren=False,
    )
    assert "Je rol in dit project is alleen-lezen" in html
    assert "/projects/proj/jobs" not in html  # no start form


def test_job_modal_succeeded_renders():
    job = JobRun(
        session_id="ab12",
        name="job-proj-dep-ab12",
        namespace="rig-proj",
        project="proj",
        deployment="dep",
        image="img:1",
        command="echo hi",
        opened_by="u@x.nl",
        expires_at=datetime(2026, 6, 27, 22, 0, tzinfo=UTC),
        state="succeeded",
    )
    html = _render_modal(
        project_name="proj",
        deployment_name="dep",
        job=job,
        state="succeeded",
        error=None,
        ttl_seconds=3600,
        enabled=True,
    )
    assert "voltooid" in html.lower()


# ----------------------------------------------------- role gate on start/stop (RC-323)
#
# Jobs run code with the deployment's database credentials, so starting/stopping one
# needs an operational role (developer/owner/admin), not plain project membership.

PROJECT_NAME = "job-role-target"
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
def test_een_job_starten_hangt_aan_job_run(rollen: list[str], mag: bool) -> None:
    """De rolpoort staat sinds RC-392 op de route en niet in de handler.

    ``job_start`` draagt ``job.run``; de dependency op de web-router beslist daarop
    voordat de handler draait. Wat hier vast moet staan is welk recht de route noemt en
    wat dat opent: een viewer niet, een developer buiten productie wel.
    """
    from opi.core.authz.actions import Action, action_of
    from opi.core.authz.engine import Principal, PrincipalKind, Resource, Role, decide
    from opi.web.router_jobs import job_start, job_stop

    assert action_of(job_start) is Action.JOB_RUN
    assert action_of(job_stop) is Action.JOB_RUN

    principal = Principal(
        kind=PrincipalKind.HUMAN,
        name=MEMBER_EMAIL,
        project=PROJECT_NAME,
        roles=frozenset(Role(rol) for rol in rollen),
    )
    resource = Resource(project=PROJECT_NAME, path=f"project/{PROJECT_NAME}/deployment/dep1", deployment="dep1")
    assert decide(principal, Action.JOB_RUN, resource, step_up_fresh=True).allowed is mag


@pytest.mark.asyncio
async def test_job_start_allows_developer(project_with_roles) -> None:
    from opi.web.router_jobs import job_start

    manager = MagicMock()
    manager.begin = AsyncMock(return_value=SimpleNamespace(session_id="run1"))

    with (
        patch("opi.web.router_jobs.get_job_manager", return_value=manager),
        patch("opi.web.router_jobs.spawn", lambda coro: coro.close()),
        patch("opi.web.router_jobs._render", new=AsyncMock(return_value="rendered")),
    ):
        result = await job_start(
            request=_role_request(DEVELOPER_EMAIL, {"deployment": "dep1", "image": "img", "command": "echo hi"}),
            project_name=PROJECT_NAME,
        )

    manager.begin.assert_called_once_with(
        project_name=PROJECT_NAME,
        deployment_name="dep1",
        image="img",
        command="echo hi",
        started_by=DEVELOPER_EMAIL,
    )
    assert result == "rendered"


@pytest.mark.asyncio
async def test_job_stop_allows_developer(project_with_roles) -> None:
    from opi.web.router_jobs import job_stop

    manager = MagicMock()
    manager.teardown_session = AsyncMock(return_value="dep1")

    with (
        patch("opi.web.router_jobs.get_job_manager", return_value=manager),
        patch("opi.web.router_jobs._render", new=AsyncMock(return_value="rendered")),
    ):
        result = await job_stop(
            request=_role_request(DEVELOPER_EMAIL, {"deployment": "dep1"}),
            project_name=PROJECT_NAME,
            session_id="run1",
        )

    manager.teardown_session.assert_called_once_with(PROJECT_NAME, "run1", ended_by=DEVELOPER_EMAIL)
    assert result == "rendered"


class TestDeJobImageIsGeenVrijeKeuze:
    """De tweede blokkerende vondst uit de securityreview, op de route die geen
    projectbestand kent.

    ``apply_bundle`` krijgt sinds deze branch ``project_data`` mee, dus de PROJECTregels
    gelden ook voor de door een gebruiker INGETYPTE job-image: een image onder andermans
    proxy-organisatie krijgt het pull-secret van dat project aangehangen en elk projectlid
    mag zo'n job starten. De validators bij het opslaan zien deze image nooit, want die lopen
    over ``deployments[].components[].image`` in het projectbestand.
    """

    ODCN = "odcn-production"

    def _manager(self, kubectl: Any) -> Any:
        with patch("opi.manager.job_manager.create_kubectl_connector", return_value=kubectl):
            return JobManager()

    def _project(self, name: str) -> Any:
        return SimpleNamespace(
            name=name,
            data={
                "name": name,
                "deployments": [{"name": "prod", "cluster": self.ODCN, "namespace": name, "components": []}],
            },
        )

    def _store(self, *project_names: str):
        projects = {name: self._project(name) for name in project_names}
        store = MagicMock()
        store.get.side_effect = projects.get
        store.get_all.return_value = list(projects.values())
        return patch("opi.manager.job_manager.get_project_store", return_value=store), patch(
            "opi.services.project_store.get_project_store", return_value=store
        )

    async def _begin(self, image: str) -> str | None:
        """De foutmelding van ``begin()``, of None als hij de image accepteert."""
        kubectl = MagicMock()
        kubectl.get_resources_by_label = AsyncMock(return_value=[])
        runs = MagicMock()
        runs.get_latest_run = AsyncMock(return_value=None)
        runs.create_run = AsyncMock(return_value=None)
        job_store, validation_store = self._store("eigen", "slachtoffer")
        with (
            job_store,
            validation_store,
            patch("opi.core.config.settings.CLUSTER_MANAGER", self.ODCN),
            patch("opi.manager.job_manager.get_runs_service", return_value=runs),
        ):
            manager = self._manager(kubectl)
            try:
                await manager.begin("eigen", "prod", image, "sh -c id", "u@x.nl")
            except JobError as error:
                return str(error)
        return None

    @pytest.mark.asyncio
    async def test_andermans_proxy_organisatie_wordt_geweigerd(self) -> None:
        organisatie = organization_name("ghcr.io/team", "rig", "slachtoffer")
        melding = await self._begin(f"rcr.rijksapps.nl/{organisatie}/geheime-app:1")
        assert melding is not None
        assert "slachtoffer" in melding

    @pytest.mark.asyncio
    async def test_de_eigen_proxy_organisatie_mag(self) -> None:
        """De tegenproef op de toegestane kant: zonder deze had de weigering ook op een
        te brede grendel kunnen slaan."""
        organisatie = organization_name("ghcr.io/team", "rig", "eigen")
        assert await self._begin(f"rcr.rijksapps.nl/{organisatie}/eigen-app:1") is None

    @pytest.mark.asyncio
    async def test_een_gedeelde_proxy_en_een_gewone_image_mogen(self) -> None:
        assert await self._begin("rcr.rijksapps.nl/ghcr-rig/library/alpine:3") is None
        assert await self._begin("ghcr.io/eigen/app:1") is None


def test_the_block_routes_are_mounted_on_the_web_router() -> None:
    """Every deployment has this action, so the routes hang on the web router itself and
    not on a service; forget to mount them and the modal asks for a path that does not
    exist."""
    from opi.web.router import web_router

    paths = {getattr(route, "path", "") for route in web_router.routes}
    for path in (
        "/projects/{project_name}/jobs",
        "/projects/{project_name}/jobs/{deployment_name}/modal",
        "/projects/{project_name}/jobs/{deployment_name}/status",
        "/projects/{project_name}/jobs/{session_id}/stop",
    ):
        assert path in paths, f"{path} is not mounted"


class TestTheButtonOnEveryDeployment:
    """The "Job uitvoeren" button sits with the fixed buttons on
    _deployment-actions.html.j2, not behind a service: it must appear for a project
    without a database (RC-520), and disappear when JOB_ENABLED is off or the role has
    no ``job.run``."""

    PROJECT = "no-database"
    DEPLOYMENT = "production"

    def _render(self, *, jobs_enabled: bool, allowed: bool) -> str:
        template = templates_lotc.get_template("bg/_deployment-actions.html.j2")
        req = SimpleNamespace(scope={"type": "http"}, headers={}, state=SimpleNamespace())
        return template.render(
            request=req,
            project={"name": self.PROJECT, "deployments": [{"name": self.DEPLOYMENT}]},
            deployment_geopend={"name": self.DEPLOYMENT},
            jobs_enabled=jobs_enabled,
            can=lambda *_args, **_kwargs: allowed,
        )

    def test_the_button_appears_without_a_database(self) -> None:
        """The whole point of RC-520: no service is needed, only JOB_ENABLED and the right."""
        html = self._render(jobs_enabled=True, allowed=True)

        assert "Job uitvoeren" in html
        assert f"openServiceModal(&#39;/projects/{self.PROJECT}/jobs/{self.DEPLOYMENT}/modal" in html

    def test_no_button_when_jobs_are_disabled(self) -> None:
        html = self._render(jobs_enabled=False, allowed=True)

        assert "Job uitvoeren" not in html

    def test_no_button_without_the_right(self) -> None:
        """A viewer's ``can`` returns False; the button must not show even with jobs on."""
        html = self._render(jobs_enabled=True, allowed=False)

        assert "Job uitvoeren" not in html

    def test_a_missing_jobs_enabled_in_the_context_is_treated_as_off(self) -> None:
        """``jobs_enabled`` comes from ``settings.JOB_ENABLED`` via the route; a render
        without that key (an old or incomplete context) must not silently show the
        button."""
        template = templates_lotc.get_template("bg/_deployment-actions.html.j2")
        req = SimpleNamespace(scope={"type": "http"}, headers={}, state=SimpleNamespace())
        html = template.render(
            request=req,
            project={"name": self.PROJECT, "deployments": [{"name": self.DEPLOYMENT}]},
            deployment_geopend={"name": self.DEPLOYMENT},
            can=lambda *_args, **_kwargs: True,
        )

        assert "Job uitvoeren" not in html
