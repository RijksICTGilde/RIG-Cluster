"""RC-24: services deliver their own PER-DEPLOYMENT project-details blocks.

``detail_page_sections`` covers the project level; backups, metrics and the deployment
action buttons describe ONE deployment, so they get their own hook
(``Service.deployment_page_sections`` / ``registry.collect_deployment_page_sections``).

Every block moved here gets the same two guards, because the failure mode is silent: a
block that stops rendering looks exactly like a project that does not use the service.
So each service asserts BOTH that its section appears for a project that uses it and
that it stays away from a project that does not.
"""

from __future__ import annotations

import re
from typing import Any

import pytest
from opi.http.render.templates_lotc import templates_lotc as templates
from opi.services.catalog.base import DeploymentPageContext
from opi.services.catalog.shared.backups import collect_backups_sections
from opi.services.registry import collect_deployment_page_sections
from opi.services.services_enums import ServiceType

DEPLOYMENT = {"name": "dep-1", "cluster": "test-cluster", "namespace": "proj"}


def _ctx(
    services: list[Any],
    *,
    components: list[dict[str, Any]] | None = None,
    prometheus: bool = True,
    cluster: str = "test-cluster",
    user_roles: list[str] | None = None,
) -> DeploymentPageContext:
    return DeploymentPageContext(
        project_data={
            "name": "proj",
            "services": services,
            "components": components or [],
            "deployments": [DEPLOYMENT],
        },
        deployment=dict(DEPLOYMENT, cluster=cluster),
        user_roles=user_roles,
        current_cluster="test-cluster",
        backend_available={"prometheus": prometheus, "backups": True},
    )


def _templates(ctx: DeploymentPageContext) -> list[str]:
    return [section.template for section in collect_deployment_page_sections(ctx)]


class TestMetricsScraper:
    """The Resource Metrics block moved to the Metrics TAB and is no longer a section.

    It used to hang here, and it fetched exactly the fragment the Metrics tab fetches
    (``/projects/details/<p>/metrics/<d>``, id ``metrics-content-<name>``): the same charts,
    twice, on two tabs. The block predates the tab and stayed behind when the tab arrived.

    Same call as for backups above, and for the same reason: two views of the same data
    drift apart. The tab is the wider one -- it renders for every project with deployments,
    service or no service, because resource usage is not a per-service extra.
    """

    def test_the_block_is_no_longer_a_deployment_page_section(self) -> None:
        ctx = _ctx([], components=[{"name": "c1", "services": [{"reference": "metrics-scraper"}]}])
        assert _templates(ctx) == [], "the metrics block is back on the per-deployment hook"

    def test_no_section_without_the_service_either(self) -> None:
        assert _templates(_ctx(["publish-on-web"])) == []


BACKUPS_TEMPLATE = "shared/section-backups.html.j2"


class TestBackups:
    """Backups are not a service of their own: the block belongs to every service with a
    ``backup_label``. It used to render for any project with a deployment.

    Since RC-100 the block has a TAB of its own, so it is collected by name
    (``collect_backups_sections``) instead of on the generic per-deployment hook. Same
    ownership rule, same two guards: it appears for a project that uses a backupable
    service and stays away from one that does not.
    """

    def test_the_block_is_no_longer_a_deployment_page_section(self) -> None:
        """It moved to its own tab; leaving it on the hook too would put the same block on
        two pages, and two views of the same data drift apart."""
        assert BACKUPS_TEMPLATE not in _templates(_ctx(["postgresql-database"]))

    def test_section_for_a_project_that_can_back_something_up(self) -> None:
        section = collect_backups_sections(_ctx(["postgresql-database"]))[0]
        assert section.template == BACKUPS_TEMPLATE
        assert section.context["available"] is True
        assert section.context["deployment_name"] == "dep-1"

    def test_no_section_for_a_project_with_nothing_to_back_up(self) -> None:
        assert collect_backups_sections(_ctx(["publish-on-web", "redis"])) == []

    def test_every_backupable_service_is_an_owner(self) -> None:
        for service_name in ("persistent-storage", "postgresql-database", "minio-storage"):
            sections = collect_backups_sections(_ctx([service_name]))
            assert [s.template for s in sections] == [BACKUPS_TEMPLATE], service_name

    def test_several_owners_still_render_one_block(self) -> None:
        sections = collect_backups_sections(_ctx(["persistent-storage", "postgresql-database", "minio-storage"]))
        assert [s.template for s in sections] == [BACKUPS_TEMPLATE]

    def test_a_service_referenced_by_a_component_counts_too(self) -> None:
        """The tab reads the project's services the same way every other collector does,
        so a service picked at component level must not go missing."""
        ctx = _ctx([], components=[{"name": "c1", "services": [{"reference": "persistent-storage"}]}])
        assert [s.template for s in collect_backups_sections(ctx)] == [BACKUPS_TEMPLATE]

    def test_no_section_for_a_deployment_on_another_cluster(self) -> None:
        assert collect_backups_sections(_ctx(["postgresql-database"], cluster="other-cluster")) == []

    def test_the_block_on_the_page_carries_the_single_loader(self) -> None:
        """One request per PAGE, and the page carries one deployment (RC-100).

        The rule used to be "only the first deployment of the project", because every
        deployment had a block on the same page and eighteen loaders opened eighteen Kopia
        connects, which OOM-killed the pod. On a page with one block that rule would mean
        the second deployment's page loads nothing at all.
        """
        ctx = _ctx(["postgresql-database"])
        ctx.project_data["deployments"] = [
            {"name": "b-dep", "cluster": "test-cluster", "namespace": "proj"},
            {"name": "a-dep", "cluster": "test-cluster", "namespace": "proj"},
        ]
        loaders = {}
        for deployment in ctx.project_data["deployments"]:
            ctx.deployment = deployment
            loaders[deployment["name"]] = collect_backups_sections(ctx)[0].context["loads_snapshots"]
        assert loaders == {"a-dep": True, "b-dep": True}

    def test_an_unavailable_backend_gives_a_notice_on_every_deployments_page(self) -> None:
        """Each deployment has its own page now, so each must say why it shows nothing."""
        ctx = _ctx(["postgresql-database"])
        ctx.backend_available["backups"] = False
        ctx.project_data["deployments"] = [
            {"name": "a-dep", "cluster": "test-cluster", "namespace": "proj"},
            {"name": "b-dep", "cluster": "test-cluster", "namespace": "proj"},
        ]
        for deployment in ctx.project_data["deployments"]:
            ctx.deployment = deployment
            assert [s.context["available"] for s in collect_backups_sections(ctx)] == [False], deployment["name"]

    def test_template_renders_through_the_app_env(self) -> None:
        ctx = _ctx(["postgresql-database"])
        ctx.deployment["backup"] = {"schedule": "FREQ=DAILY"}
        section = collect_backups_sections(ctx)[0]
        html = templates.env.get_template(section.template).render(section=section)
        assert "/projects/details/proj/backups" in html
        assert "backups-snapshots-dep-1" in html
        assert "Backups" in html


SERVICE_ROUTES = (
    "/projects/details/{project_name}/backups",
    "/projects/{project_name}/db-console/{deployment_name}/modal",
)


def test_service_owned_routes_are_mounted_exactly_once() -> None:
    """A block that lazy-loads or opens a modal must be able to reach the route that fills
    it, and exactly once: a second registration would answer the same path twice."""
    from opi.web.router import web_router

    paths = [route.path for route in web_router.routes]
    for path in SERVICE_ROUTES:
        assert paths.count(path) == 1, path


#: Places in the general layer that still name a SYSTEM service, with the move not yet done.
#:
#: A USER service is chosen per project, so the general layer must never know it: that is
#: what this guard is for. A SYSTEM service is always there (ServiceKind.SYSTEM, "always
#: runs, never in the list"), so a generic component card showing "3 omgevingsvariabelen"
#: is not the same mistake. It is still debt though, and the plan has it moving into the
#: service, so the exemption is a named list rather than a blanket rule: a NEW occurrence
#: fails, and this list shrinks to nothing when step 3 of
#: plans/env-vars-en-aliassen-als-systeemdienst.md lands.
#: RC-97: de map project-details/ is weg (de pagina die hem rendeerde bestond niet meer).
#: Deze poort meet nu op bg/, waar dezelfde markup staat; de schuld verhuisde mee en werd
#: niet ingelost, dus de regels blijven staan onder hun nieuwe bestandsnaam.
#: RC-106: de componentkaart toont sinds 1ba48f18 ook de aliassen, naast de
#: omgevingsvariabelen die er al stonden. Diezelfde schuld, dezelfde reden dat het er een
#: is, en hij is met dat blok meegekomen zonder hier te worden opgeschreven -- waardoor
#: deze poort rood stond. Hij hoort in dezelfde beweging weg als de regels hierboven.
#: RC-388: de drie user-env-vars-regels zijn vervallen - de waarden staan niet meer in de
#: generieke sjablonen (alleen namen en tellers), dus de schuld is daar ingelost.
_SYSTEM_SERVICE_DEBT = {
    ("project-tabs.html.j2", "aliases"),
}


def test_the_general_templates_name_no_service() -> None:
    """The point of the move: a service name in the general project-page layer is
    knowledge that belongs to the service, and it goes stale silently when the service
    changes. Comments are allowed to explain who owns what; code is not.

    System services are exempt only where _SYSTEM_SERVICE_DEBT says so, so the
    remaining spots stay visible and cannot quietly multiply."""
    from pathlib import Path

    import opi
    from opi.services.registry import SERVICES
    from opi.services.services_enums import ServiceKind

    def is_system(name: str) -> bool:
        service = SERVICES.get(ServiceType(name))
        definition = getattr(service, "definition", None)
        return getattr(definition, "kind", None) is ServiceKind.SYSTEM

    service_names = [service_type.value for service_type in ServiceType]
    offenders: list[str] = []
    for path in (Path(opi.__file__).parent / "templates_lotc" / "bg").glob("*.j2"):
        source = re.sub(r"\{#.*?#\}", "", path.read_text(), flags=re.DOTALL)
        for name in service_names:
            if f"'{name}'" not in source and f'"{name}"' not in source:
                continue
            if is_system(name) and (path.name, name) in _SYSTEM_SERVICE_DEBT:
                continue
            offenders.append(f"{path.name}: {name}")
    assert offenders == []


def test_the_debt_list_has_no_stale_entries() -> None:
    """An entry that no longer occurs means the move happened; drop it, so the list keeps
    telling the truth about what is left."""
    from pathlib import Path

    import opi

    stale = []
    for template_name, service_name in _SYSTEM_SERVICE_DEBT:
        path = Path(opi.__file__).parent / "templates_lotc" / "bg" / template_name
        source = re.sub(r"\{#.*?#\}", "", path.read_text(), flags=re.DOTALL) if path.exists() else ""
        if f"'{service_name}'" not in source and f'"{service_name}"' not in source:
            stale.append(f"{template_name}: {service_name}")
    assert stale == [], f"remove these from _SYSTEM_SERVICE_DEBT: {stale}"


class TestDatabaseModalActions:
    """The database console is the PostgreSQL services' button. The page used to render it
    itself, behind its own hardcoded service-name check. The job runner is NOT a service
    button: every deployment has that action, so it sits with the fixed buttons."""

    def _actions(self, services: list[Any]) -> list[Any]:
        from opi.services.registry import collect_deployment_actions

        return collect_deployment_actions({"name": "proj", "services": services}, "dep-1")

    def test_buttons_for_a_project_with_a_database(self) -> None:
        actions = self._actions(["postgresql-database"])
        assert [a.label for a in actions] == ["Databaseconsole"]
        assert actions[0].modal_endpoint == "/projects/proj/db-console/dep-1/modal"
        assert all(a.modal_title for a in actions)

    def test_the_job_button_is_not_a_service_button(self) -> None:
        """It would otherwise stand twice on a project with a database: once as a fixed
        button and once from the service."""
        assert "Job uitvoeren" not in [a.label for a in self._actions(["postgresql-database"])]

    def test_no_buttons_without_a_database(self) -> None:
        assert self._actions(["publish-on-web"]) == []

    def test_the_namespace_variant_is_an_owner_too(self) -> None:
        assert [a.label for a in self._actions(["namespace-postgresql-database"])] == ["Databaseconsole"]

    def test_both_database_services_still_give_one_button(self) -> None:
        labels = [a.label for a in self._actions(["postgresql-database", "namespace-postgresql-database"])]
        assert labels == ["Databaseconsole"]

    def test_an_action_cannot_be_both_a_post_and_a_modal(self) -> None:
        from opi.services.services import DeploymentAction

        with pytest.raises(ValueError, match="exactly one"):
            DeploymentAction(label="x", icon="i", kind="secondary", endpoint="/a", modal_endpoint="/b")
        with pytest.raises(ValueError, match="exactly one"):
            DeploymentAction(label="x", icon="i", kind="secondary")
