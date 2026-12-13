"""Config model for the ``web-application-firewall`` service.

Component-level config under a ``config:`` wrapper (like health-check), because a false
positive is a property of one application and not of a project. Every field is optional;
the default named in each description is what the sidecar template renders when the key
is absent.
"""

from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import AfterValidator, BaseModel, BeforeValidator, ConfigDict, Field

from opi.utils.integers import integers_in

#: The id range the CRS reserves for its own rules, so also the range a snapshot of the CRS
#: rule ids is read from (``opi.tools.crs_rule_ids``).
CRS_RULE_RANGE = (900000, 999999)

#: The rule ids that may be switched off: CRS rules and request-limit rules of the image.
ALLOWED_RULE_RANGES = (CRS_RULE_RANGE, (200000, 200099))

#: The CRS files that carry the blocking decision or set the CRS up. Switching one off
#: silently switches ``block`` off, so these ids are refused.
PROTECTED_RULE_RANGES = ((900000, 901999), (949000, 949999), (959000, 959999), (980000, 980999))


def _in_rule_range(rule_id: int) -> int:
    if not any(low <= rule_id <= high for low, high in ALLOWED_RULE_RANGES):
        ranges = ", ".join(f"{low}-{high}" for low, high in ALLOWED_RULE_RANGES)
        msg = f"rule id {rule_id} is outside the allowed ranges ({ranges})"
        raise ValueError(msg)
    if any(low <= rule_id <= high for low, high in PROTECTED_RULE_RANGES):
        msg = (
            f"rule id {rule_id} carries the blocking decision or sets the CRS up and cannot be "
            "switched off; switch off the rule that gave the hit instead (in the audit log of the "
            "web-application-firewall container)"
        )
        raise ValueError(msg)
    return rule_id


CrsRuleId = Annotated[int, AfterValidator(_in_rule_range)]

#: The choices the form offers for ``rate-limit``; the API takes any whole number up to the last.
RATE_LIMIT_CHOICES = (0, 20, 50, 100)


def _rule_ids_from_text(value: Any) -> Any:  # noqa: ANN401  # typed text or a JSON list
    """Every number in the input, however it is separated; input without one fails as it is."""
    return integers_in(value) or value


class WebApplicationFirewallConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    mode: Literal["detect", "block"] | None = Field(
        default=None,
        description=(
            "'detect' logs a rule hit and lets the request through, 'block' answers it with a 403. "
            "Left out means block."
        ),
    )
    disabled_rules: Annotated[list[CrsRuleId] | None, BeforeValidator(_rule_ids_from_text)] = Field(
        default=None,
        alias="disabled-rules",
        description=(
            "CRS rule ids switched off for this component, the way out of a false positive: every hit "
            "names its rule id in the audit log. Only the CRS range (900000-999999) and the "
            "request-limit rules of the image (200000-200099), because the numbers are rendered into "
            "SecRuleRemoveById. The rules that carry the blocking decision or set the CRS up "
            "(900000-901999, 949000-949999, 959000-959999, 980000-980999) cannot be switched off: "
            "switch off the rule that gave the hit. A rule id may be sent as a string, and the list "
            "as one string separated by commas or spaces."
        ),
    )
    rate_limit: int | None = Field(
        default=None,
        ge=0,
        le=RATE_LIMIT_CHOICES[-1],
        alias="rate-limit",
        description=(
            "Requests per second per client IP, 0 to 100, 20 when left out; 0 switches rate limiting off. "
            "In detect mode an exceeded limit is only logged."
        ),
    )
