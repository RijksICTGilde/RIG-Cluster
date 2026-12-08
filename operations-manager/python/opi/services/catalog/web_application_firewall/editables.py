"""Editable definitions for the web-application-firewall service (component-level config)."""

from __future__ import annotations

from opi.forms.editables.converters import IntegerConverter, IntegerListConverter
from opi.forms.editables.editable import SERVICE_VIRTUALIZE, Editable
from opi.forms.editables.validators import ModelFieldValidator
from opi.services.catalog.web_application_firewall.config_model import (
    ALLOWED_RULE_RANGES,
    WebApplicationFirewallConfig,
)

_RULE_RANGES_TEXT = " of ".join(f"{low} tot en met {high}" for low, high in ALLOWED_RULE_RANGES)

WAF_MODE_EDITABLE = Editable(
    yaml_path="components[*]/services{web-application-firewall}/config/mode",
    values_provider="WafModeOptionsProvider",
    remove_when_none=True,
    depends_on="components[*]/services",
    show_when={"contains": "web-application-firewall"},
    virtualize=SERVICE_VIRTUALIZE,
)

WAF_DISABLED_RULES_EDITABLE = Editable(
    yaml_path="components[*]/services{web-application-firewall}/config/disabled-rules",
    converter=IntegerListConverter(),
    validator=ModelFieldValidator(
        WebApplicationFirewallConfig,
        "disabled_rules",
        f"Geef regelnummers in het bereik {_RULE_RANGES_TEXT}, gescheiden door komma's.",
    ),
    remove_when_none=True,
    depends_on="components[*]/services",
    show_when={"contains": "web-application-firewall"},
    virtualize=SERVICE_VIRTUALIZE,
)

WAF_RATE_LIMIT_EDITABLE = Editable(
    yaml_path="components[*]/services{web-application-firewall}/config/rate-limit",
    converter=IntegerConverter(),
    validator=ModelFieldValidator(
        WebApplicationFirewallConfig,
        "rate_limit",
        "Geef een geheel getal van 0 tot en met 10000.",
    ),
    remove_when_none=True,
    depends_on="components[*]/services",
    show_when={"contains": "web-application-firewall"},
    virtualize=SERVICE_VIRTUALIZE,
)
