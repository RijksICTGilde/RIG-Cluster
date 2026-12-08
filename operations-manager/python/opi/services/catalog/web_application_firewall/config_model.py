"""Config model for the ``web-application-firewall`` service.

Component-level config under a ``config:`` wrapper (like health-check), because a false
positive is a property of one application and not of a project. Every field is optional;
the default named in each description is what the sidecar template renders when the key
is absent.
"""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field

#: The rule ids that may be switched off: the CRS rules, plus the request-limit rules of
#: the image itself. The bound is the guard that keeps ``disabled-rules`` from carrying
#: arbitrary ModSecurity configuration into the pod, so it lives on the type and not in a
#: second validator next to it.
ALLOWED_RULE_RANGES = ((900000, 999999), (200000, 200099))


def _in_rule_range(rule_id: int) -> int:
    if not any(low <= rule_id <= high for low, high in ALLOWED_RULE_RANGES):
        ranges = ", ".join(f"{low}-{high}" for low, high in ALLOWED_RULE_RANGES)
        msg = f"rule id {rule_id} is outside the allowed ranges ({ranges})"
        raise ValueError(msg)
    return rule_id


CrsRuleId = Annotated[int, AfterValidator(_in_rule_range)]


class WebApplicationFirewallConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    mode: Literal["detect", "block"] | None = Field(
        default=None,
        description=(
            "'detect' logs a rule hit and lets the request through, 'block' answers it with a 403. "
            "Left out means detect: a new firewall must not refuse traffic before its hits have been read."
        ),
    )
    disabled_rules: list[CrsRuleId] | None = Field(
        default=None,
        alias="disabled-rules",
        description=(
            "CRS rule ids switched off for this component, the way out of a false positive: every hit "
            "names its rule id in the audit log. Only the CRS range (900000-999999) and the "
            "request-limit rules of the image (200000-200099), because the numbers are rendered into "
            "SecRuleRemoveById."
        ),
    )
    rate_limit: int | None = Field(
        default=None,
        ge=0,
        le=10000,
        alias="rate-limit",
        description=(
            "Requests per second per client IP, 20 when left out; 0 switches rate limiting off. "
            "In detect mode an exceeded limit is only logged."
        ),
    )
