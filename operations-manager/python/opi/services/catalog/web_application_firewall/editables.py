"""Editable definitions for the web-application-firewall service (component-level config)."""

from __future__ import annotations

from opi.forms.editables.converters import IntegerConverter, IntegerListConverter
from opi.forms.editables.editable import SERVICE_VIRTUALIZE, Editable
from opi.forms.editables.validators import ModelFieldValidator
from opi.services.catalog.web_application_firewall.config_model import (
    ALLOWED_RULE_RANGES,
    PROTECTED_RULE_RANGES,
    RATE_LIMIT_CHOICES,
    WebApplicationFirewallConfig,
)

_RULE_RANGES_TEXT = " of ".join(f"{low} tot en met {high}" for low, high in ALLOWED_RULE_RANGES)
_PROTECTED_RANGES_TEXT = ", ".join(f"{low}-{high}" for low, high in PROTECTED_RULE_RANGES)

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
        f"Geef regelnummers in het bereik {_RULE_RANGES_TEXT}. De blokkeringsregels "
        f"({_PROTECTED_RANGES_TEXT}) kun je niet uitzetten; zet de regel uit die de treffer gaf.",
    ),
    remove_when_none=True,
    depends_on="components[*]/services",
    show_when={"contains": "web-application-firewall"},
    virtualize=SERVICE_VIRTUALIZE,
)

WAF_RATE_LIMIT_EDITABLE = Editable(
    yaml_path="components[*]/services{web-application-firewall}/config/rate-limit",
    values_provider="WafRateLimitOptionsProvider",
    converter=IntegerConverter(),
    validator=ModelFieldValidator(
        WebApplicationFirewallConfig,
        "rate_limit",
        f"Geef een geheel getal van 0 tot en met {RATE_LIMIT_CHOICES[-1]}.",
    ),
    remove_when_none=True,
    depends_on="components[*]/services",
    show_when={"contains": "web-application-firewall"},
    virtualize=SERVICE_VIRTUALIZE,
)
