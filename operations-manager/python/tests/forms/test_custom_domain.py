"""Tests for custom domain support: defers_to pattern, conditions, converters, validators."""

from __future__ import annotations

import pytest
from opi.forms.editables.conditions import SentinelValueCondition
from opi.forms.editables.converters import CustomDomainSelectConverter
from opi.forms.editables.editable import Editable, WidgetType
from opi.forms.editables.processor import EditableFormProcessor
from opi.forms.editables.validators import BaseDomainValidator, CustomDomainValidator
from opi.forms.visualizers.visualizer import EditableVisualizer
from opi.services.catalog.publish_on_web.domain_config import DomainSetting, domain_setting_path, get_domain_setting

# ---------------------------------------------------------------------------
# SentinelValueCondition
# ---------------------------------------------------------------------------


class TestSentinelValueCondition:
    def test_matches_default_sentinel(self):
        cond = SentinelValueCondition()
        assert cond.check("__custom__") is True

    def test_no_match_regular_value(self):
        cond = SentinelValueCondition()
        assert cond.check("rijksapp.nl") is False

    def test_no_match_empty(self):
        cond = SentinelValueCondition()
        assert cond.check("") is False
        assert cond.check(None) is False

    def test_custom_sentinel(self):
        cond = SentinelValueCondition(sentinel="__other__")
        assert cond.check("__other__") is True
        assert cond.check("__custom__") is False


# ---------------------------------------------------------------------------
# CustomDomainSelectConverter
# ---------------------------------------------------------------------------


class TestCustomDomainSelectConverter:
    def setup_method(self):
        self.converter = CustomDomainSelectConverter()

    def test_view_supported_domain_passes_through(self):
        # Supported domains should pass through unchanged (uses current cluster)
        from opi.core.config import settings
        from opi.services.catalog.publish_on_web.subdomain import get_supported_base_domains

        supported = get_supported_base_domains(cluster=settings.CLUSTER_MANAGER)
        if supported:
            domain = next(iter(supported))
            assert self.converter.view(domain) == domain

    def test_view_custom_domain_returns_sentinel(self):
        assert self.converter.view("mijnorganisatie.nl") == "__custom__"

    def test_view_empty_passes_through(self):
        assert self.converter.view("") == ""
        assert self.converter.view(None) is None

    def test_read_delegates_to_view(self):
        assert self.converter.read("mijnorganisatie.nl") == "__custom__"

    def test_write_passes_through(self):
        assert self.converter.write("__custom__") == "__custom__"
        assert self.converter.write("mijnapp.nl") == "mijnapp.nl"


# ---------------------------------------------------------------------------
# CustomDomainValidator
# ---------------------------------------------------------------------------


class TestCustomDomainValidator:
    def setup_method(self):
        self.validator = CustomDomainValidator()

    def test_valid_domain(self):
        assert self.validator.validate("voorbeeld.nl") == []
        assert self.validator.validate("mijn-app.example.com") == []
        assert self.validator.validate("sub.domain.co.uk") == []

    def test_invalid_domain(self):
        assert len(self.validator.validate("niet geldig")) > 0
        assert len(self.validator.validate("-start-hyphen.nl")) > 0
        assert len(self.validator.validate("enkel")) > 0  # no TLD

    def test_empty_is_valid(self):
        assert self.validator.validate("") == []
        assert self.validator.validate(None) == []


# ---------------------------------------------------------------------------
# BaseDomainValidator with __custom__ sentinel
# ---------------------------------------------------------------------------


class TestBaseDomainValidatorSentinel:
    def setup_method(self):
        self.validator = BaseDomainValidator()

    def test_sentinel_value_accepted(self):
        assert self.validator.validate("__custom__") == []


# ---------------------------------------------------------------------------
# Processor: defers_to and transient handling
# ---------------------------------------------------------------------------


def _make_editable_pair() -> tuple[Editable, Editable, list[EditableVisualizer]]:
    """Create a parent editable with defers_to and a transient child."""
    parent_ed = Editable(
        yaml_path="items[0]/domain",
        converter=CustomDomainSelectConverter(),
        defers_to="items[0]/domain:custom",
        defer_when=SentinelValueCondition(),
    )
    child_ed = Editable(
        yaml_path="items[0]/domain:custom",
        transient=True,
    )
    parent_vis = EditableVisualizer(editable=parent_ed, widget=WidgetType.TEXT, label="Domain")
    child_vis = EditableVisualizer(editable=child_ed, widget=WidgetType.TEXT, label="Custom")
    return parent_ed, child_ed, [parent_vis, child_vis]


class TestProcessorDeferral:
    async def test_defers_when_sentinel(self):
        """When parent has sentinel value, transient value replaces it."""
        _parent_ed, _child_ed, editables = _make_editable_pair()
        processor = EditableFormProcessor()
        data = {"items": [{"domain": "__custom__", "domain:custom": "mijnapp.nl"}]}
        result, _errors = await processor.process_json_submission(
            data,
            editables,
            data,
            strip_transients=True,
        )
        assert result["items"][0]["domain"] == "mijnapp.nl"
        assert "domain:custom" not in result["items"][0]

    async def test_no_defer_when_regular_value(self):
        """When parent has a regular value, no deferral happens."""
        _parent_ed, _child_ed, editables = _make_editable_pair()
        processor = EditableFormProcessor()
        data = {"items": [{"domain": "rijksapp.nl"}]}
        result, _errors = await processor.process_json_submission(
            data,
            editables,
            data,
            strip_transients=True,
        )
        assert result["items"][0]["domain"] == "rijksapp.nl"
        assert "domain:custom" not in result["items"][0]

    async def test_transient_always_stripped(self):
        """Transient fields are stripped even when deferral doesn't trigger."""
        _parent_ed, _child_ed, editables = _make_editable_pair()
        processor = EditableFormProcessor()
        data = {"items": [{"domain": "rijksapp.nl", "domain:custom": "leftover"}]}
        result, _errors = await processor.process_json_submission(
            data,
            editables,
            data,
            strip_transients=True,
        )
        assert "domain:custom" not in result["items"][0]


class TestProcessorPopulateDeferred:
    def test_populates_transient_for_custom_domain(self):
        """When stored value triggers defer condition (via converter), populate transient."""
        _parent_ed, _child_ed, editables = _make_editable_pair()
        processor = EditableFormProcessor()
        # Stored data has a custom domain (not in supported list)
        data = {"items": [{"domain": "mijnapp.nl"}]}

        processor.populate_deferred_fields(data, editables)

        # Transient field should now have the stored value
        assert data["items"][0]["domain:custom"] == "mijnapp.nl"

    def test_no_populate_for_supported_domain(self):
        """When stored value is a supported domain, no transient population."""
        _parent_ed, _child_ed, editables = _make_editable_pair()
        processor = EditableFormProcessor()

        from opi.core.config import settings
        from opi.services.catalog.publish_on_web.subdomain import get_supported_base_domains

        supported = get_supported_base_domains(cluster=settings.CLUSTER_MANAGER)
        if not supported:
            pytest.skip("No supported domains configured")

        domain = next(iter(supported))
        data = {"items": [{"domain": domain}]}

        processor.populate_deferred_fields(data, editables)

        assert "domain:custom" not in data["items"][0]


# ---------------------------------------------------------------------------
# Sequence-level defers_to (wildcard paths)
# ---------------------------------------------------------------------------


def _make_sequence_pair() -> list[EditableVisualizer]:
    """Create a sequence with parent + transient child using [*] paths."""
    parent_ed = Editable(
        yaml_path="deployments[*]/base-domain",
        converter=CustomDomainSelectConverter(),
        defers_to="deployments[*]/base-domain:custom",
        defer_when=SentinelValueCondition(),
    )
    child_ed = Editable(
        yaml_path="deployments[*]/base-domain:custom",
        transient=True,
    )
    seq_ed = Editable(yaml_path="deployments", children=[parent_ed, child_ed])

    parent_vis = EditableVisualizer(editable=parent_ed, widget=WidgetType.TEXT, label="Domain")
    child_vis = EditableVisualizer(editable=child_ed, widget=WidgetType.TEXT, label="Custom")
    seq_vis = EditableVisualizer(
        editable=seq_ed,
        widget=WidgetType.SEQUENCE,
        label="Deployments",
        children=[parent_vis, child_vis],
    )
    return [seq_vis]


class TestSequenceDeferral:
    async def test_defers_within_sequence_items(self):
        """Deferral works per-item in a sequence."""
        editables = _make_sequence_pair()
        processor = EditableFormProcessor()
        data = {
            "deployments": [
                {"base-domain": "__custom__", "base-domain:custom": "custom1.nl"},
                {"base-domain": "rijksapp.nl"},
            ]
        }
        result, _errors = await processor.process_json_submission(
            data,
            editables,
            data,
            strip_transients=True,
        )
        assert result["deployments"][0]["base-domain"] == "custom1.nl"
        assert "base-domain:custom" not in result["deployments"][0]
        assert result["deployments"][1]["base-domain"] == "rijksapp.nl"
        assert "base-domain:custom" not in result["deployments"][1]

    def test_populate_deferred_in_sequence(self):
        """Populate works per-item in a sequence."""
        from opi.core.config import settings
        from opi.services.catalog.publish_on_web.subdomain import get_supported_base_domains

        supported = get_supported_base_domains(cluster=settings.CLUSTER_MANAGER)
        if not supported:
            pytest.skip("No supported domains configured")
        supported_domain = next(iter(supported))

        editables = _make_sequence_pair()
        processor = EditableFormProcessor()
        data = {
            "deployments": [
                {"base-domain": "custom1.nl"},
                {"base-domain": supported_domain},
            ]
        }

        processor.populate_deferred_fields(data, editables)

        # First deployment has custom domain - should be populated
        assert data["deployments"][0].get("base-domain:custom") == "custom1.nl"
        # Second has supported domain - no population
        assert "base-domain:custom" not in data["deployments"][1]


# ---------------------------------------------------------------------------
# Editable field definitions
# ---------------------------------------------------------------------------


class TestDomainEditableDefinitions:
    def test_create_wizard_base_domain_has_defers_to(self):
        from opi.forms.editables.fields.domains import DOMAIN_BASE_DOMAIN_EDITABLE

        assert DOMAIN_BASE_DOMAIN_EDITABLE.defers_to == "deployments[*]/base-domain:custom"
        assert DOMAIN_BASE_DOMAIN_EDITABLE.defer_when is not None

    def test_create_wizard_custom_field_is_transient(self):
        from opi.forms.editables.fields.domains import DOMAIN_CUSTOM_BASE_DOMAIN_EDITABLE

        assert DOMAIN_CUSTOM_BASE_DOMAIN_EDITABLE.transient is True
        assert DOMAIN_CUSTOM_BASE_DOMAIN_EDITABLE.yaml_path == "deployments[*]/base-domain:custom"

    def test_edit_wizard_base_domain_has_defers_to(self):
        from opi.forms.editables.fields.deployments import DEPLOYMENT_BASE_DOMAIN_EDITABLE

        assert DEPLOYMENT_BASE_DOMAIN_EDITABLE.defers_to == "deployments[*]/base-domain:custom"
        assert DEPLOYMENT_BASE_DOMAIN_EDITABLE.defer_when is not None

    def test_edit_wizard_custom_field_is_transient(self):
        from opi.forms.editables.fields.deployments import DEPLOYMENT_CUSTOM_BASE_DOMAIN_EDITABLE

        assert DEPLOYMENT_CUSTOM_BASE_DOMAIN_EDITABLE.transient is True
        assert DEPLOYMENT_CUSTOM_BASE_DOMAIN_EDITABLE.yaml_path == "deployments[*]/base-domain:custom"

    def test_custom_field_in_deployments_sequence_children(self):
        from opi.forms.editables.fields.deployments import (
            DEPLOYMENT_CUSTOM_BASE_DOMAIN_EDITABLE,
            DEPLOYMENTS_SEQUENCE_EDITABLE,
        )

        assert DEPLOYMENT_CUSTOM_BASE_DOMAIN_EDITABLE in DEPLOYMENTS_SEQUENCE_EDITABLE.children


# ---------------------------------------------------------------------------
# Provider __custom__ options
# ---------------------------------------------------------------------------


class TestProviderCustomOption:
    def test_cluster_base_domain_provider_has_custom_option(self):
        from opi.forms.visualizers.providers import ClusterBaseDomainOptionsProvider

        provider = ClusterBaseDomainOptionsProvider()
        options = provider.get_options()
        values = [o["value"] for o in options]
        assert "__custom__" in values

    def test_base_domain_provider_has_custom_option(self):
        from opi.forms.visualizers.providers import BaseDomainOptionsProvider

        provider = BaseDomainOptionsProvider()
        options = provider.get_options()
        values = [o["value"] for o in options]
        assert "__custom__" in values

    def test_domain_format_provider_supports_dots_for_custom(self):
        from opi.forms.visualizers.providers import DomainFormatOptionsProvider

        provider = DomainFormatOptionsProvider(base_domain="__custom__")
        options = provider.get_options()
        # Custom domains get dot-separated options (more than just dash variants)
        assert len(options) > 4  # 4 dash + 4 dot options


# ---------------------------------------------------------------------------
# validate_base_domain accepts custom domains
# ---------------------------------------------------------------------------


class TestValidateBaseDomainCustom:
    def test_accepts_valid_custom_domain(self):
        from opi.services.catalog.publish_on_web.subdomain import validate_base_domain

        is_valid, error = validate_base_domain("mijnapp.nl")
        assert is_valid is True
        assert error is None

    def test_rejects_invalid_domain(self):
        from opi.services.catalog.publish_on_web.subdomain import validate_base_domain

        is_valid, _error = validate_base_domain("not a domain")
        assert is_valid is False

    def test_rejects_single_label(self):
        from opi.services.catalog.publish_on_web.subdomain import validate_base_domain

        is_valid, _error = validate_base_domain("nodots")
        assert is_valid is False


# ---------------------------------------------------------------------------
# Issuer generator via apply_dependent_generators
# ---------------------------------------------------------------------------


class TestIssuerGenerator:
    """Verify the issuer is computed from editable children (no visualizer needed)."""

    def test_issuer_set_for_configured_domain(self, monkeypatch):
        """Issuer is written when base-domain matches a cluster config entry."""
        from opi.forms.editables.processor import EditableFormProcessor
        from opi.forms.visualizers.flows import build_domain_edit_flow

        monkeypatch.setattr(
            "opi.core.config.settings.CLUSTER_MANAGER",
            "sandboxed-local",
        )

        flow = build_domain_edit_flow(0)
        yaml_data = {
            "deployments": [{"base-domain": "robbertuittenbroek.nl", "domain-format": "component.subdomain.domain"}],
        }

        processor = EditableFormProcessor()
        for section in flow.sections:
            processor.apply_dependent_generators(section.editables, yaml_data)

        assert get_domain_setting(yaml_data["deployments"][0], DomainSetting.ISSUER) == "letsencrypt"

    def test_issuer_removed_for_domain_without_issuer(self, monkeypatch):
        """No issuer key when the domain has no issuer configured."""
        from opi.forms.editables.processor import EditableFormProcessor
        from opi.forms.visualizers.flows import build_domain_edit_flow

        monkeypatch.setattr(
            "opi.core.config.settings.CLUSTER_MANAGER",
            "sandboxed-local",
        )

        flow = build_domain_edit_flow(0)
        # The migrated shape: settings under the service, which is what reaches a form
        # (migrate_to_latest runs on load). A stale issuer here must be cleared.
        yaml_data = {
            "deployments": [
                {
                    "services": [
                        {
                            "reference": "publish-on-web",
                            "config": {
                                "base-domain": "sandbox.rijksapp.dev",
                                "domain-format": "component.subdomain.domain",
                                "issuer": "old",
                            },
                        }
                    ]
                }
            ],
        }

        processor = EditableFormProcessor()
        for section in flow.sections:
            processor.apply_dependent_generators(section.editables, yaml_data)

        assert get_domain_setting(yaml_data["deployments"][0], DomainSetting.ISSUER) is None

    def test_issuer_set_for_second_deployment(self, monkeypatch):
        """Issuer works correctly when editing deployment index 1."""
        from opi.forms.editables.processor import EditableFormProcessor
        from opi.forms.visualizers.flows import build_domain_edit_flow

        monkeypatch.setattr(
            "opi.core.config.settings.CLUSTER_MANAGER",
            "sandboxed-local",
        )

        flow = build_domain_edit_flow(1)
        yaml_data = {
            "deployments": [
                {"base-domain": "sandbox.rijksapp.dev"},
                {"base-domain": "robbertuittenbroek.nl", "domain-format": "component.subdomain.domain"},
            ],
        }

        processor = EditableFormProcessor()
        for section in flow.sections:
            processor.apply_dependent_generators(section.editables, yaml_data)

        # Deployment 0 should be untouched
        assert get_domain_setting(yaml_data["deployments"][0], DomainSetting.ISSUER) is None
        # Deployment 1 should have issuer
        assert get_domain_setting(yaml_data["deployments"][1], DomainSetting.ISSUER) == "letsencrypt"


# ---------------------------------------------------------------------------
# Bare domain component editable and provider
# ---------------------------------------------------------------------------


class TestBareDomainComponentEditable:
    def test_editable_yaml_path(self):
        from opi.forms.editables.fields.domains import DOMAIN_BARE_DOMAIN_COMPONENT_EDITABLE

        assert DOMAIN_BARE_DOMAIN_COMPONENT_EDITABLE.yaml_path == domain_setting_path(
            DomainSetting.BARE_DOMAIN_COMPONENT
        )

    def test_editable_depends_on_base_domain(self):
        from opi.forms.editables.fields.domains import DOMAIN_BARE_DOMAIN_COMPONENT_EDITABLE

        assert DOMAIN_BARE_DOMAIN_COMPONENT_EDITABLE.depends_on == domain_setting_path(DomainSetting.BASE_DOMAIN)

    def test_editable_show_when_custom(self):
        from opi.forms.editables.fields.domains import DOMAIN_BARE_DOMAIN_COMPONENT_EDITABLE

        assert DOMAIN_BARE_DOMAIN_COMPONENT_EDITABLE.show_when == {"value": ["__custom__"]}

    def test_editable_in_domain_config_children(self):
        from opi.forms.editables.fields.domains import (
            DOMAIN_BARE_DOMAIN_COMPONENT_EDITABLE,
            DOMAIN_CONFIG_EDITABLE,
        )

        assert DOMAIN_BARE_DOMAIN_COMPONENT_EDITABLE in DOMAIN_CONFIG_EDITABLE.children

    def test_editable_remove_when_none(self):
        from opi.forms.editables.fields.domains import DOMAIN_BARE_DOMAIN_COMPONENT_EDITABLE

        assert DOMAIN_BARE_DOMAIN_COMPONENT_EDITABLE.remove_when_none is True


class TestRootComponentEditable:
    def test_editable_yaml_path(self):
        from opi.forms.editables.fields.domains import DOMAIN_ROOT_COMPONENT_EDITABLE

        assert DOMAIN_ROOT_COMPONENT_EDITABLE.yaml_path == domain_setting_path(DomainSetting.ROOT_COMPONENT)

    def test_editable_remove_when_none(self):
        from opi.forms.editables.fields.domains import DOMAIN_ROOT_COMPONENT_EDITABLE

        assert DOMAIN_ROOT_COMPONENT_EDITABLE.remove_when_none is True

    async def test_empty_root_component_key_is_removed(self):
        """Clearing the root-component must delete the key, not write an empty value."""
        from opi.forms.editables.fields.domains import DOMAIN_ROOT_COMPONENT_EDITABLE

        seq_ed = Editable(yaml_path="deployments", children=[DOMAIN_ROOT_COMPONENT_EDITABLE])
        item_vis = EditableVisualizer(editable=DOMAIN_ROOT_COMPONENT_EDITABLE, widget=WidgetType.SELECT, label="Root")
        seq_vis = EditableVisualizer(
            editable=seq_ed, widget=WidgetType.SEQUENCE, label="Deployments", children=[item_vis]
        )
        processor = EditableFormProcessor()
        # domain-format must be a root-component format so the field renders.
        data = {
            "deployments": [
                {
                    "name": "prod",
                    "services": [
                        {
                            "reference": "publish-on-web",
                            "config": {"domain-format": "component.subdomain", "root-component": ""},
                        }
                    ],
                }
            ]
        }

        result, _errors = await processor.process_json_submission(data, [seq_vis], data)

        assert get_domain_setting(result["deployments"][0], DomainSetting.ROOT_COMPONENT) is None


class TestBareDomainComponentProvider:
    def test_provider_has_empty_option(self):
        from opi.forms.visualizers.providers import BareDomainComponentOptionsProvider

        provider = BareDomainComponentOptionsProvider(component_names=["frontend", "api"])
        options = provider.get_options()
        values = [o["value"] for o in options]
        assert "" in values  # Empty option for "not on bare domain"

    def test_provider_lists_components(self):
        from opi.forms.visualizers.providers import BareDomainComponentOptionsProvider

        provider = BareDomainComponentOptionsProvider(component_names=["frontend", "api"])
        options = provider.get_options()
        values = [o["value"] for o in options]
        assert "frontend" in values
        assert "api" in values

    def test_provider_empty_label(self):
        from opi.forms.visualizers.providers import BareDomainComponentOptionsProvider

        provider = BareDomainComponentOptionsProvider(component_names=[])
        options = provider.get_options()
        assert options[0]["label"] == "Niet bereikbaar op kaal domein"

    def test_provider_registered_in_registry(self):
        from opi.forms.visualizers.providers import PROVIDER_REGISTRY

        assert "BareDomainComponentOptionsProvider" in PROVIDER_REGISTRY


# ---------------------------------------------------------------------------
# URL preview with bare domain
# ---------------------------------------------------------------------------


class TestUrlPreviewBareDomain:
    def test_bare_domain_shown_when_component_selected(self):
        from opi.forms.visualizers.display_blocks import compute_url_preview

        yaml_data = {
            "name": "myproject",
            "components": [{"name": "frontend", "services": ["publish-on-web"]}],
            "deployments": [
                {
                    "name": "productie",
                    "domain-format": "subdomain",
                    "subdomain": "www",
                    "base-domain": "__custom__",
                    "base-domain:custom": "voorbeeld.nl",
                    "expose-component-on-bare-domain": "frontend",
                }
            ],
        }
        result = compute_url_preview(yaml_data, {"deployment_index": 0})
        urls = result["urls"]
        bare_urls = [u for u in urls if "kaal domein" in u["component"]]
        assert len(bare_urls) == 1
        assert bare_urls[0]["url"] == "voorbeeld.nl"
        assert "frontend" in bare_urls[0]["component"]

    def test_bare_domain_hidden_when_no_component_selected(self):
        from opi.forms.visualizers.display_blocks import compute_url_preview

        yaml_data = {
            "name": "myproject",
            "components": [{"name": "frontend", "services": ["publish-on-web"]}],
            "deployments": [
                {
                    "name": "productie",
                    "domain-format": "subdomain",
                    "subdomain": "www",
                    "base-domain": "__custom__",
                    "base-domain:custom": "voorbeeld.nl",
                }
            ],
        }
        result = compute_url_preview(yaml_data, {"deployment_index": 0})
        urls = result["urls"]
        bare_urls = [u for u in urls if "kaal domein" in u["component"]]
        assert len(bare_urls) == 0

    def test_bare_domain_hidden_when_empty_string(self):
        from opi.forms.visualizers.display_blocks import compute_url_preview

        yaml_data = {
            "name": "myproject",
            "components": [{"name": "frontend", "services": ["publish-on-web"]}],
            "deployments": [
                {
                    "name": "productie",
                    "domain-format": "subdomain",
                    "subdomain": "www",
                    "base-domain": "__custom__",
                    "base-domain:custom": "voorbeeld.nl",
                    "expose-component-on-bare-domain": "",
                }
            ],
        }
        result = compute_url_preview(yaml_data, {"deployment_index": 0})
        urls = result["urls"]
        bare_urls = [u for u in urls if "kaal domein" in u["component"]]
        assert len(bare_urls) == 0


class TestUrlPreviewComponentFiltering:
    """URL preview only shows components in the deployment with publish-on-web."""

    def test_only_deployment_components_shown(self):
        from opi.forms.visualizers.display_blocks import compute_url_preview

        yaml_data = {
            "name": "myproject",
            "components": [
                {"name": "frontend", "services": ["publish-on-web"]},
                {"name": "backend", "services": ["publish-on-web"]},
                {"name": "worker", "services": ["publish-on-web"]},
            ],
            "deployments": [
                {
                    "name": "productie",
                    "domain-format": "component-deployment-project",
                    "components": [
                        {"reference": "frontend"},
                        {"reference": "backend"},
                    ],
                }
            ],
        }
        result = compute_url_preview(yaml_data, {"deployment_index": 0})
        component_names = [u["component"] for u in result["urls"]]
        assert "frontend" in component_names
        assert "backend" in component_names
        assert "worker" not in component_names

    def test_only_publish_on_web_components_shown(self):
        from opi.forms.visualizers.display_blocks import compute_url_preview

        yaml_data = {
            "name": "myproject",
            "components": [
                {"name": "frontend", "services": ["publish-on-web"]},
                {"name": "worker", "services": ["postgresql"]},
            ],
            "deployments": [
                {
                    "name": "productie",
                    "domain-format": "component-deployment-project",
                    "components": [
                        {"reference": "frontend"},
                        {"reference": "worker"},
                    ],
                }
            ],
        }
        result = compute_url_preview(yaml_data, {"deployment_index": 0})
        component_names = [u["component"] for u in result["urls"]]
        assert "frontend" in component_names
        assert "worker" not in component_names

    def test_fallback_placeholder_when_no_web_components(self):
        from opi.forms.visualizers.display_blocks import compute_url_preview

        yaml_data = {
            "name": "myproject",
            "components": [{"name": "worker", "services": ["postgresql"]}],
            "deployments": [
                {
                    "name": "productie",
                    "domain-format": "component-deployment-project",
                }
            ],
        }
        result = compute_url_preview(yaml_data, {"deployment_index": 0})
        assert result["has_urls"]
        assert result["urls"][0]["component"] == "component"

    def test_create_wizard_shows_all_components_without_services(self):
        """During creation, components have no services yet — show all names."""
        from opi.forms.visualizers.display_blocks import compute_url_preview

        yaml_data = {
            "name": "myproject",
            "components": [
                {"name": "frontend"},
                {"name": "api"},
            ],
            "deployments": [
                {
                    "name": "productie",
                    "domain-format": "component-deployment-project",
                }
            ],
        }
        result = compute_url_preview(yaml_data, {"deployment_index": 0})
        component_names = [u["component"] for u in result["urls"]]
        assert "frontend" in component_names
        assert "api" in component_names


# ---------------------------------------------------------------------------
# URL preview approval flag (needs_approval)
# ---------------------------------------------------------------------------


class TestUrlPreviewNeedsApproval:
    """The test cluster's own domain (``kind``) is itself a restricted domain.

    So a chosen subdomain on the cluster default needs an approval here too, the same
    rule ``is_deployment_domain_approved`` applies at publish time.
    """

    def test_unapproved_subdomain_on_cluster_default_needs_approval(self):
        from opi.forms.visualizers.display_blocks import compute_url_preview

        yaml_data = {
            "name": "myproject",
            "components": [{"name": "frontend", "services": ["publish-on-web"]}],
            "deployments": [{"name": "productie", "domain-format": "subdomain", "subdomain": "nginx"}],
        }
        result = compute_url_preview(yaml_data, {"deployment_index": 0})
        assert result["needs_approval"] is True

    def test_approved_subdomain_on_cluster_default_needs_no_approval(self):
        from opi.forms.visualizers.display_blocks import compute_url_preview

        yaml_data = {
            "name": "myproject",
            "components": [{"name": "frontend", "services": ["publish-on-web"]}],
            "deployments": [{"name": "productie", "domain-format": "subdomain", "subdomain": "nginx"}],
            "services": [
                {
                    "name": "publish-on-web",
                    "config": {
                        "domains": {
                            "allowed-subdomains": [
                                {"domain": "kind", "subdomains": [{"name": "nginx", "status": "approved"}]}
                            ]
                        }
                    },
                }
            ],
        }
        result = compute_url_preview(yaml_data, {"deployment_index": 0})
        assert result["needs_approval"] is False

    def test_stored_subdomain_the_format_does_not_use_needs_no_approval(self):
        """``deployment-project`` renders no subdomain, so a leftover value asks nothing."""
        from opi.forms.visualizers.display_blocks import compute_url_preview

        yaml_data = {
            "name": "myproject",
            "components": [{"name": "frontend", "services": ["publish-on-web"]}],
            "deployments": [{"name": "productie", "domain-format": "deployment-project", "subdomain": "nginx"}],
        }
        result = compute_url_preview(yaml_data, {"deployment_index": 0})
        assert result["needs_approval"] is False


class TestDependentGeneratorsReachEveryEditable:
    """One ``apply_dependent_generators``: the processor runs the engine's.

    The processor used to recurse only inside a ``WidgetType.GROUP`` and to skip the group's
    own editable, so a generator hanging under a non-group binding never ran. In the
    edit-project flow that was the issuer, which the engine's full walk does reach.
    """

    def test_the_issuer_generator_runs_in_the_edit_project_flow(self, monkeypatch):
        from opi.forms.editables.processor import EditableFormProcessor
        from opi.forms.visualizers.flows import get_flow

        seen: list[dict] = []

        def _record(self, yaml_data):
            seen.append(yaml_data)
            return None

        monkeypatch.setattr("opi.forms.editables.generators.IssuerGenerator.generate", _record)

        editables = [e for section in get_flow("edit-project").sections for e in section.editables]
        yaml_data = {"deployments": [{"base-domain": "example.nl"}]}
        EditableFormProcessor().apply_dependent_generators(editables, yaml_data)

        assert seen, "the issuer generator was not reached in the edit-project flow"
