"""What a change asks of the caller, read off the difference it makes (RC-530).

Covers ``opi/manager/project/weighing.py``: :func:`required_actions` reads per area
(component, deployment, service, marking, identity) which ``Action`` a change asks for,
from the difference between before and after. This is the weighing ``update_project``
applies on every path, so a misweighing here is a gap that hits every entrance.
"""

from __future__ import annotations

from typing import Any

from opi.core.authz.actions import Action
from opi.manager.project.weighing import Weighed, required_actions


def _project(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {"name": "demo", "display-name": "Demo", "components": [], "deployments": [], "services": []}
    base.update(overrides)
    return base


def test_no_change_asks_nothing() -> None:
    project = _project(components=[{"name": "web"}])
    assert required_actions(project, dict(project)) == []


# ---------------------------------------------------------------------------
# componenten
# ---------------------------------------------------------------------------


def test_adding_a_component_asks_component_add() -> None:
    before = _project()
    after = _project(components=[{"name": "web"}])
    assert required_actions(before, after) == [Weighed(Action.COMPONENT_ADD)]


def test_deleting_a_component_asks_component_delete_on_it() -> None:
    before = _project(components=[{"name": "web"}])
    after = _project()
    assert required_actions(before, after) == [Weighed(Action.COMPONENT_DELETE, component="web")]


def test_updating_a_component_asks_component_update() -> None:
    before = _project(components=[{"name": "web", "ports": {"inbound": [8000]}}])
    after = _project(components=[{"name": "web", "ports": {"inbound": [9000]}}])
    assert required_actions(before, after) == [Weighed(Action.COMPONENT_UPDATE)]


def test_only_the_values_of_a_component_changing_asks_write_values_not_update() -> None:
    """``user-env-vars``/``aliases`` are owned by the values service, not by component.update."""
    before = _project(components=[{"name": "web", "user-env-vars": "old"}])
    after = _project(components=[{"name": "web", "user-env-vars": "new"}])
    assert required_actions(before, after) == [Weighed(Action.SERVICE_WRITE_VALUES)]


def test_values_and_structure_changing_together_asks_update_not_write_values() -> None:
    before = _project(components=[{"name": "web", "user-env-vars": "old", "ports": {"inbound": [8000]}}])
    after = _project(components=[{"name": "web", "user-env-vars": "new", "ports": {"inbound": [9000]}}])
    assert required_actions(before, after) == [Weighed(Action.COMPONENT_UPDATE)]


# ---------------------------------------------------------------------------
# deployments
# ---------------------------------------------------------------------------


def test_adding_a_deployment_asks_deployment_write_on_it() -> None:
    before = _project()
    after = _project(deployments=[{"name": "prod", "namespace": "demo"}])
    assert required_actions(before, after) == [Weighed(Action.DEPLOYMENT_WRITE, "prod")]


def test_deleting_a_deployment_asks_deployment_delete_on_it() -> None:
    before = _project(deployments=[{"name": "prod", "namespace": "demo"}])
    after = _project()
    assert required_actions(before, after) == [Weighed(Action.DEPLOYMENT_DELETE, "prod")]


def test_only_the_image_changing_asks_image_replace_not_write() -> None:
    before = _project(
        deployments=[{"name": "prod", "components": [{"reference": "web", "image": "v1"}]}],
    )
    after = _project(
        deployments=[{"name": "prod", "components": [{"reference": "web", "image": "v2"}]}],
    )
    assert required_actions(before, after) == [Weighed(Action.DEPLOYMENT_IMAGE_REPLACE, "prod")]


def test_the_state_a_rollout_clears_itself_keeps_it_an_image_replace() -> None:
    """What ``apply_update_image`` writes itself does not make it a deployment write.

    The redeploy hooks switch a disabled component back on and wake a sleeping deployment
    (RC-37), and a storage recreate writes the revision map. Weighing that as
    ``deployment.write`` refuses an ops-ci pipeline the very repair those hooks exist for:
    that role has no write grant.
    """
    before = _project(
        deployments=[
            {
                "name": "prod",
                "sleep": {"state": "sleeping", "expires-at": "2026-01-01T00:00:00+00:00"},
                "components": [
                    {
                        "reference": "web",
                        "image": "v1",
                        "disabled": True,
                        "disabled-reason": "ImagePullBackOff",
                        "disabled-image": "v1",
                    }
                ],
            }
        ],
    )
    after = _project(
        deployments=[
            {
                "name": "prod",
                "components": [
                    {
                        "reference": "web",
                        "image": "v2",
                        "disabled": False,
                        "services": {"persistent-storage": [{"reference": "data", "config": {"generation": 1}}]},
                    }
                ],
            }
        ],
    )
    assert required_actions(before, after) == [Weighed(Action.DEPLOYMENT_IMAGE_REPLACE, "prod")]


def test_a_bumped_storage_generation_keeps_it_an_image_replace() -> None:
    """The recreate the image route accepts in the same call, on a storage that had one."""
    before = _project(
        deployments=[
            {
                "name": "prod",
                "components": [
                    {
                        "reference": "web",
                        "image": "v1",
                        "services": {"persistent-storage": [{"reference": "data", "config": {"generation": 1}}]},
                    }
                ],
            }
        ],
    )
    after = _project(
        deployments=[
            {
                "name": "prod",
                "components": [
                    {
                        "reference": "web",
                        "image": "v2",
                        "services": {"persistent-storage": [{"reference": "data", "config": {"generation": 2}}]},
                    }
                ],
            }
        ],
    )
    assert required_actions(before, after) == [Weighed(Action.DEPLOYMENT_IMAGE_REPLACE, "prod")]


def test_the_registry_the_new_image_comes_from_keeps_it_an_image_replace() -> None:
    """``registry`` is a documented field of the image route, so the merge writes it too.

    ``apply_update_image`` puts it in the deployment component's ``image-registries`` block.
    Weighing that as ``deployment.write`` refuses an ops-ci pipeline a deploy from its own
    private registry, which is the path the route exists for.
    """
    before = _project(
        deployments=[{"name": "prod", "components": [{"reference": "web", "image": "v1"}]}],
    )
    after = _project(
        deployments=[
            {
                "name": "prod",
                "components": [
                    {
                        "reference": "web",
                        "image": "v2",
                        "services": {"image-registries": {"config": {"registry": "ghcr"}}},
                    }
                ],
            }
        ],
    )
    assert required_actions(before, after) == [Weighed(Action.DEPLOYMENT_IMAGE_REPLACE, "prod")]


def test_a_changed_storage_size_asks_write_not_image_replace() -> None:
    """The per-mount state falls out of the comparison, the caller's own size next to it not.

    ``StorageCloneState`` carries the generation and the revisions the platform writes AND
    this deployment's ``size`` override, which is a caller's setting with a route of its own.
    """

    def _with_size(size: str) -> dict[str, Any]:
        return _project(
            deployments=[
                {
                    "name": "prod",
                    "components": [
                        {
                            "reference": "web",
                            "image": "v1",
                            "services": {
                                "persistent-storage": [{"reference": "data", "config": {"generation": 1, "size": size}}]
                            },
                        }
                    ],
                }
            ],
        )

    assert required_actions(_with_size("1Gi"), _with_size("50Gi")) == [Weighed(Action.DEPLOYMENT_WRITE, "prod")]


def test_a_non_image_change_on_a_component_entry_asks_write_not_image_replace() -> None:
    before = _project(
        deployments=[{"name": "prod", "components": [{"reference": "web", "image": "v1"}]}],
    )
    after = _project(
        deployments=[
            {"name": "prod", "components": [{"reference": "web", "image": "v1", "imagePullPolicy": "Always"}]}
        ],
    )
    assert required_actions(before, after) == [Weighed(Action.DEPLOYMENT_WRITE, "prod")]


def test_linking_a_new_component_into_a_deployment_asks_link_too() -> None:
    before = _project(deployments=[{"name": "prod", "components": [{"reference": "web", "image": "v1"}]}])
    after = _project(
        deployments=[
            {
                "name": "prod",
                "components": [{"reference": "web", "image": "v1"}, {"reference": "worker", "image": "v1"}],
            }
        ]
    )
    assert required_actions(before, after) == [
        Weighed(Action.DEPLOYMENT_WRITE, "prod"),
        Weighed(Action.COMPONENT_LINK, "prod"),
    ]


def test_a_new_deployment_with_components_asks_only_the_deployment_write() -> None:
    """The components a create brings with it are part of writing that deployment.

    Asking for the link right on top would refuse a pipeline its own preview: the upsert
    carries the name and the components in one body, so there is no moment at which the
    deployment exists without them.
    """
    before = _project(deployments=[])
    after = _project(deployments=[{"name": "pr-349", "components": [{"reference": "web", "image": "v1"}]}])

    assert required_actions(before, after) == [Weighed(Action.DEPLOYMENT_WRITE, "pr-349")]


def test_clone_from_added_asks_clone_from_on_the_source() -> None:
    before = _project(deployments=[{"name": "prod"}, {"name": "acc"}])
    after = _project(
        deployments=[
            {"name": "prod"},
            {"name": "acc", "clone-from": {"type": "deployment", "reference": "prod"}},
        ]
    )
    weighed = required_actions(before, after)
    assert Weighed(Action.DEPLOYMENT_CLONE_FROM, "prod") in weighed


# ---------------------------------------------------------------------------
# services
# ---------------------------------------------------------------------------


def test_adding_a_service_asks_service_add() -> None:
    before = _project(services=[])
    after = _project(services=["publish-on-web"])
    assert required_actions(before, after) == [Weighed(Action.SERVICE_ADD)]


def test_configuring_a_service_asks_service_configure() -> None:
    before = _project(services=[{"keycloak": {"config": {"template": "a"}}}])
    after = _project(services=[{"keycloak": {"config": {"template": "b"}}}])
    assert required_actions(before, after) == [Weighed(Action.SERVICE_CONFIGURE)]


def test_only_the_schema_list_changing_asks_database_schema_manage() -> None:
    before = _project(services=[{"postgresql-database": {"config": {"instances": 1, "schemas": []}}}])
    after = _project(services=[{"postgresql-database": {"config": {"instances": 1, "schemas": [{"postfix": "x"}]}}}])
    assert required_actions(before, after) == [Weighed(Action.DATABASE_SCHEMA_MANAGE)]


def test_a_non_schema_change_to_the_database_config_asks_service_configure() -> None:
    before = _project(services=[{"postgresql-database": {"config": {"instances": 1, "schemas": []}}}])
    after = _project(services=[{"postgresql-database": {"config": {"instances": 2, "schemas": []}}}])
    assert required_actions(before, after) == [Weighed(Action.SERVICE_CONFIGURE)]


def test_image_registries_changing_asks_registry_add_not_service_configure() -> None:
    before = _project(services=[{"image-registries": {"config": {"registries": []}}}])
    after = _project(services=[{"image-registries": {"config": {"registries": [{"name": "r1"}]}}}])
    assert required_actions(before, after) == [Weighed(Action.REGISTRY_ADD)]


def test_attachments_catalog_changing_asks_attachment_manage() -> None:
    """The catalog sits under ``data``, which is the shape the product writes."""
    before = _project(services=[{"attachments": {"data": []}}])
    after = _project(services=[{"attachments": {"data": [{"id": "doc", "filename": "d.pem"}]}}])
    assert required_actions(before, after) == [Weighed(Action.ATTACHMENT_MANAGE)]


def test_attachments_catalog_changing_in_the_record_shape_asks_attachment_manage() -> None:
    before = _project(services=[{"name": "attachments", "data": []}])
    after = _project(services=[{"name": "attachments", "data": [{"id": "doc", "filename": "d.pem"}]}])
    assert required_actions(before, after) == [Weighed(Action.ATTACHMENT_MANAGE)]


def test_removing_an_attachment_asks_attachment_manage() -> None:
    before = _project(services=[{"attachments": {"data": [{"id": "doc", "filename": "d.pem"}]}}])
    after = _project(services=[{"attachments": {"data": []}}])
    assert required_actions(before, after) == [Weighed(Action.ATTACHMENT_MANAGE)]


def test_a_legacy_entry_with_a_schema_version_sibling_is_still_weighed() -> None:
    """``len(entry) != 1`` used to drop this shape silently, so the change asked nothing."""
    before = _project(services=[{"keycloak": {"config": {"template": "a"}}, "schema-version": "2.10"}])
    after = _project(services=[{"keycloak": {"config": {"template": "b"}}, "schema-version": "2.10"}])
    assert required_actions(before, after) == [Weighed(Action.SERVICE_CONFIGURE)]


# ---------------------------------------------------------------------------
# markering en identiteit
# ---------------------------------------------------------------------------


def test_putting_a_deployment_on_production_asks_environment_set() -> None:
    before = _project(deployments=[{"name": "d1", "environment": "acceptatie"}])
    after = _project(deployments=[{"name": "d1", "environment": "productie"}])
    weighed = required_actions(before, after)
    assert Weighed(Action.ENVIRONMENT_SET) in weighed


def test_identity_field_change_asks_project_edit() -> None:
    before = _project(description="oud")
    after = _project(description="nieuw")
    assert required_actions(before, after) == [Weighed(Action.PROJECT_EDIT)]


def test_member_list_change_asks_member_manage() -> None:
    """``users`` is also an identity field, so this asks project.edit too: both gate the save."""
    before = _project(users=[{"email": "a@example.com", "role": "admin"}])
    after = _project(
        users=[{"email": "a@example.com", "role": "admin"}, {"email": "b@example.com", "role": "developer"}]
    )
    assert required_actions(before, after) == [Weighed(Action.PROJECT_EDIT), Weighed(Action.MEMBER_MANAGE)]


def test_required_actions_deduplicates_identical_weighings() -> None:
    """Two components gaining values asks service.write-values once, not twice."""
    before = _project(components=[{"name": "a", "user-env-vars": "x"}, {"name": "b", "user-env-vars": "x"}])
    after = _project(components=[{"name": "a", "user-env-vars": "y"}, {"name": "b", "user-env-vars": "y"}])
    assert required_actions(before, after) == [Weighed(Action.SERVICE_WRITE_VALUES)]
