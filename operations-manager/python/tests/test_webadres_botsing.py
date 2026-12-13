"""Two deployments of one project may not share a hostname (RC-591, RijksICTGilde/RIG-Cluster#354).

The ``domain-format`` templates without ``{deployment}`` compose the same hostname for
every deployment that carries the same subdomain, and so do the legacy dispatch, the root
address of a dotted format and the bare domain. Two Ingresses then stand on one host and
ingress-nginx decides which deployment answers.

The guard sits in ``validate_project_structure``, the node every write passes (the API
upsert, the wizard, the config PUT, a three-way merge and processing). It judges the
REQUESTED hostnames, not the published ones: a pair awaiting approval sits on the safe
format for now and would collide the moment the approval lands, with nothing checking any
more. A collision that is already stored stays saveable, with a warning, so a project is
never locked out of its own file.
"""

from __future__ import annotations

import logging
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from opi.forms.editables.enforcers import DomainConfigEnforcer
from opi.services.catalog.publish_on_web.domain_config import DomainSetting
from opi.services.catalog.publish_on_web.hostnames import get_component_ingress_map
from opi.services.clone_validation import derive_deployment_from_source
from opi.services.project_schema import ProjectIntegrityError
from opi.services.project_validation import validate_project_structure

#: The project owns this domain, approved, so the requested shape is also the published one.
_OWNED = [{"domain": "mijn-app.nl", "status": "approved"}]

#: The same domain, with the dot-separated hostnames the dotted formats need.
_OWNED_WITH_DOTS = [{"domain": "mijn-app.nl", "status": "approved", "supports-dots": True}]


def _project(
    deployment_configs: dict[str, dict[str, Any]],
    allowed_domains: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """A project with one published component and a publish-on-web config per deployment."""
    return {
        "name": "demo",
        "services": [
            {"reference": "publish-on-web", "config": {"domains": {"allowed-domains": allowed_domains or []}}}
        ],
        "components": [{"name": "frontend", "type": "single", "services": ["publish-on-web"]}],
        "deployments": [
            {
                "name": name,
                "cluster": "local",
                "namespace": "demo",
                "services": [{"reference": "publish-on-web", "config": config}],
                "components": [{"reference": "frontend", "image": "ghcr.io/org/app:v1"}],
            }
            for name, config in deployment_configs.items()
        ],
    }


@pytest.fixture(autouse=True)
def _no_subdomain_database_check():
    """The availability checks of the enforcer talk to the database; the guard does not."""
    with (
        patch.object(DomainConfigEnforcer, "_check_subdomain_availability", new=AsyncMock()),
        patch.object(DomainConfigEnforcer, "_check_bare_domain_availability", new=AsyncMock()),
    ):
        yield


async def _refusal(project_data: dict[str, Any], previous: dict[str, Any] | None = None) -> str:
    with pytest.raises(ProjectIntegrityError) as exc_info:
        await validate_project_structure(project_data, previous=previous)
    return str(exc_info.value)


class TestFormatsWithoutTheDeploymentName:
    async def test_subdomain(self):
        project = _project(
            {
                "a": {"domain-format": "subdomain", "subdomain": "proef", "base-domain": "mijn-app.nl"},
                "b": {"domain-format": "subdomain", "subdomain": "proef", "base-domain": "mijn-app.nl"},
            },
            _OWNED,
        )

        message = await _refusal(project)

        assert "proef.mijn-app.nl" in message
        assert "'a'" in message
        assert "'b'" in message

    @pytest.mark.parametrize(
        ("domain_format", "hostname"),
        [
            ("component-subdomain", "frontend-proef.mijn-app.nl"),
            ("component.subdomain", "frontend.proef.mijn-app.nl"),
        ],
    )
    async def test_the_other_formats_without_a_deployment(self, domain_format: str, hostname: str):
        project = _project(
            {
                "a": {"domain-format": domain_format, "subdomain": "proef", "base-domain": "mijn-app.nl"},
                "b": {"domain-format": domain_format, "subdomain": "proef", "base-domain": "mijn-app.nl"},
            },
            _OWNED_WITH_DOTS,
        )

        assert hostname in await _refusal(project)

    async def test_the_legacy_dispatch_without_a_format(self):
        """Only a subdomain and a base-domain: ``subdomain.base-domain`` for both."""
        project = _project(
            {
                "a": {"subdomain": "proef", "base-domain": "mijn-app.nl"},
                "b": {"subdomain": "proef", "base-domain": "mijn-app.nl"},
            },
            _OWNED,
        )

        assert "proef.mijn-app.nl" in await _refusal(project)

    async def test_the_root_address_of_a_dotted_format(self):
        """The components differ here; the root address ``subdomain.base-domain`` does not."""
        config = {
            "domain-format": "component.deployment.subdomain",
            "subdomain": "proef",
            "base-domain": "mijn-app.nl",
            "root-component": "frontend",
        }
        project = _project({"a": dict(config), "b": dict(config)}, _OWNED_WITH_DOTS)

        assert "proef.mijn-app.nl" in await _refusal(project)

    async def test_the_bare_domain(self):
        config = {
            "domain-format": "component-deployment-subdomain",
            "subdomain": "proef",
            "base-domain": "mijn-app.nl",
            "expose-component-on-bare-domain": "frontend",
        }
        project = _project({"a": dict(config), "b": dict(config)}, _OWNED)

        assert "mijn-app.nl" in await _refusal(project)

    async def test_a_format_with_the_deployment_name_is_free(self):
        """``deployment-subdomain`` is the preview format of zad-actions: one per PR."""
        project = _project(
            {
                "a": {"domain-format": "deployment-subdomain", "subdomain": "proef", "base-domain": "mijn-app.nl"},
                "b": {"domain-format": "deployment-subdomain", "subdomain": "proef", "base-domain": "mijn-app.nl"},
            },
            _OWNED,
        )

        await validate_project_structure(project)

    async def test_a_subdomain_awaiting_approval_still_collides(self):
        """Both sit on the safe format until the approval lands, and would collide after it."""
        project = _project(
            {
                "a": {"domain-format": "subdomain", "subdomain": "proef", "base-domain": "mijn-app.nl"},
                "b": {"domain-format": "subdomain", "subdomain": "proef", "base-domain": "mijn-app.nl"},
            },
            [{"domain": "mijn-app.nl", "status": "requested"}],
        )

        assert "proef.mijn-app.nl" in await _refusal(project)

    async def test_case_differs_but_the_hostname_still_collides(self):
        """The legacy dispatch does not lowercase; the guard must, or a cased base-domain hides the collision."""
        project = _project(
            {
                "a": {"subdomain": "proef", "base-domain": "mijn-app.nl"},
                "b": {"subdomain": "proef", "base-domain": "MIJN-APP.NL"},
            },
            _OWNED,
        )

        assert "proef.mijn-app.nl" in (await _refusal(project)).lower()

    async def test_a_deployment_on_an_unconfigured_cluster_is_skipped(self):
        """No hostname can be composed for it, so it neither collides nor breaks the save."""
        project = _project(
            {
                "a": {"domain-format": "subdomain", "subdomain": "proef", "base-domain": "mijn-app.nl"},
            },
            _OWNED,
        )
        project["deployments"].append(
            {
                "name": "b",
                "cluster": "een-onbekend-cluster",
                "namespace": "demo",
                "services": [
                    {
                        "reference": "publish-on-web",
                        "config": {"domain-format": "subdomain", "subdomain": "proef", "base-domain": "mijn-app.nl"},
                    }
                ],
                "components": [{"reference": "frontend", "image": "ghcr.io/org/app:v1"}],
            }
        )

        await validate_project_structure(project)


class TestOnlyNewCollisions:
    def _colliding_project(self) -> dict[str, Any]:
        return _project(
            {
                "a": {"domain-format": "subdomain", "subdomain": "proef", "base-domain": "mijn-app.nl"},
                "b": {"domain-format": "subdomain", "subdomain": "proef", "base-domain": "mijn-app.nl"},
            },
            _OWNED,
        )

    async def test_a_stored_collision_stays_saveable(self, caplog):
        stored = self._colliding_project()

        with caplog.at_level(logging.WARNING):
            await validate_project_structure(stored, previous=stored)

        assert "proef.mijn-app.nl" in caplog.text
        assert "a, b" in caplog.text

    async def test_a_third_deployment_on_that_address_is_refused(self):
        stored = self._colliding_project()
        project = self._colliding_project()
        project["deployments"].append(
            {
                "name": "c",
                "cluster": "local",
                "namespace": "demo",
                "services": [
                    {
                        "reference": "publish-on-web",
                        "config": {"domain-format": "subdomain", "subdomain": "proef", "base-domain": "mijn-app.nl"},
                    }
                ],
                "components": [{"reference": "frontend", "image": "ghcr.io/org/app:v1"}],
            }
        )

        message = await _refusal(project, previous=stored)

        assert "'c'" in message

    async def test_repeating_a_deployments_own_address_is_free(self):
        """The upsert path: the same deployment saved again with the same web address."""
        stored = _project(
            {"a": {"domain-format": "subdomain", "subdomain": "proef", "base-domain": "mijn-app.nl"}}, _OWNED
        )

        await validate_project_structure(dict(stored), previous=stored)

    async def test_a_clone_without_domain_fields_is_free(self):
        """``derive_deployment_from_source`` clears the name fields, so the clone gets its own."""
        stored = _project(
            {"a": {"domain-format": "subdomain", "subdomain": "proef", "base-domain": "mijn-app.nl"}}, _OWNED
        )
        clone = derive_deployment_from_source(stored["deployments"][0], "b", include_components=True)
        clone["name"] = "b"
        project = {**stored, "deployments": [*stored["deployments"], clone]}

        await validate_project_structure(project, previous=stored)


class TestTheExtractedDispatch:
    """``get_component_ingress_map`` is what the portal and the API read; it may not shift."""

    @pytest.mark.parametrize(
        ("kwargs", "expected"),
        [
            ({"subdomain": "myapp", "base_domain": "custom.nl"}, {"prod-frontend": "myapp.custom.nl"}),
            ({}, {"prod-frontend": "frontend-prod-myapp.kind"}),
            ({"subdomain": "prod"}, {"prod-frontend": "prod-myapp.kind"}),
            (
                {"subdomain": "moza", "base_domain": "rijksapp.dev", "domain_format": "deployment.subdomain"},
                {"prod-frontend": "prod.moza.rijksapp.dev"},
            ),
        ],
    )
    def test_every_shape_keeps_its_hostname(self, kwargs: dict[str, Any], expected: dict[str, str]):
        project_data = {"name": "myapp", "services": [{"reference": "publish-on-web", "config": {}}]}

        with patch("opi.services.catalog.publish_on_web.hostnames.is_deployment_domain_approved", return_value=True):
            result = get_component_ingress_map(
                "frontend", "prod", "myapp", ".kind", project_data=project_data, cluster="local", **kwargs
            )

        assert result == expected


def test_the_domain_setting_keys_the_guard_reads_exist():
    """The guard reads five settings by enum member; a rename must break here, not silently."""
    assert {
        DomainSetting.SUBDOMAIN,
        DomainSetting.BASE_DOMAIN,
        DomainSetting.DOMAIN_FORMAT,
        DomainSetting.ROOT_COMPONENT,
        DomainSetting.BARE_DOMAIN_COMPONENT,
    } <= set(DomainSetting)
