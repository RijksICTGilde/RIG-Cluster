"""Typed config model for the ``sleep-mode`` service.

The project-level ``services/sleep-mode/config`` block is validated against this
model (convert-then-validate, like every other service). The cluster-wide default
is merged in *before* validation by ``config.load`` -- the service owns that default
itself (see ``config._CLUSTER_DEFAULTS``), it is not scattered into
``core/cluster_config.py``.
"""

from __future__ import annotations

import re
from datetime import timedelta
from typing import ClassVar, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

#: Accepted wake modes. ``auto`` wakes on the first browser GET, ``confirm`` shows a
#: button, ``manual`` only informs (an admin wakes via the UI/API).
WakeMode = Literal["auto", "confirm", "manual"]

_DURATION_RE = re.compile(r"^\s*(\d+)\s*([smhd])\s*$")
_DURATION_UNIT_SECONDS = {"s": 1, "m": 60, "h": 3600, "d": 86400}


def parse_duration(value: str) -> timedelta:
    """Parse a compact duration (``48h``, ``90m``, ``30s``, ``2d``) to a timedelta.

    Raises ``ValueError`` on anything else, so a typo in the project file fails loud
    at config load rather than silently disabling the deadline.
    """
    match = _DURATION_RE.match(value)
    if not match:
        raise ValueError(f"Invalid duration '{value}': expected a number followed by s, m, h or d (e.g. 48h)")
    amount, unit = int(match.group(1)), match.group(2)
    return timedelta(seconds=amount * _DURATION_UNIT_SECONDS[unit])


def validate_match_pattern(pattern: str) -> str:
    """Validate a single match pattern, kept deliberately simple: an exact name, or a
    single ``*`` at the start ("ends with") or end ("starts with"). No mid-string ``*``,
    no ``?`` or character classes. Returns the trimmed pattern, or raises ``ValueError``.
    """
    p = pattern.strip()
    if not p:
        raise ValueError("A match pattern may not be empty")
    if any(c in p for c in "?[]"):
        raise ValueError(f"Invalid match pattern '{p}': ? and [ ] are not allowed")
    if p.count("*") > 1 or (p.count("*") == 1 and not (p.startswith("*") or p.endswith("*"))):
        raise ValueError(
            f"Invalid match pattern '{p}': use 'prefix*' (starts with), '*suffix' (ends with) or an exact name"
        )
    return p


class SleepModeConfig(BaseModel):
    """Sleep-mode config for a project, after the cluster default is merged in.

    This doubles as the runtime object callers use: ``matches(name)`` answers whether a
    deployment is scheduled to sleep, and the parsed durations drive the deadlines.

    ``enabled`` and ``match`` answer different questions, and conflating them is what
    made switching this service on look like it did nothing. ``enabled`` says sleep-mode
    applies to this project at all -- it is what the manual sleep/wake buttons hang on.
    ``match`` says which deployments the sweeper puts to sleep on a deadline, and it is
    empty by default, so an ``enabled`` project with no patterns sleeps nothing by itself
    and can still be slept by hand.
    """

    # extra="forbid" turns a config typo into a loud failure; populate_by_name lets
    # tests build it with the Python field names while the file uses hyphens.
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    #: ``match`` is patchable entry by entry. Its entries are plain glob patterns, so
    #: there is no key field to identify one by: the pattern IS its identity, add is a
    #: set union and remove takes patterns. Mapped to ``None`` for exactly that reason.
    #: See ``opi/services/config_lists.py``.
    ITEM_KEYS: ClassVar[dict[str, str | None]] = {"match": None}

    enabled: bool = Field(default=False, description="Whether sleep-mode is active for this project.")
    match: list[str] = Field(
        default_factory=list,
        description=(
            "Which deployments the sweeper puts to sleep on a deadline, by name: an exact name, "
            "'prefix*' (starts with) or '*suffix' (ends with). Anything else is refused. Empty means "
            "nothing sleeps automatically; the manual sleep/wake buttons are governed by 'enabled', "
            "not by this."
        ),
    )
    sleep_after_deploy: str = Field(
        default="48h",
        alias="sleep-after-deploy",
        description=(
            "How long a deployment stays awake after being deployed before it is put to sleep, as a "
            "compact duration (48h, 90m, 30s, 2d)."
        ),
    )
    sleep_after_wake: str = Field(
        default="1h",
        alias="sleep-after-wake",
        description="How long a deployment stays awake after being woken, same duration format.",
    )
    waker: bool = Field(
        default=True,
        description=(
            "Run a small waker pod in front of a sleeping deployment so a visitor can wake it. "
            "Off means only an admin can wake it, via the portal or the API."
        ),
    )
    waker_component: str | None = Field(
        default=None,
        alias="waker-component",
        description=(
            "Which component the waker answers for. Left empty, a deployment only gets a waker when exactly "
            "one of its components is published on the web. With more than one, name the component here."
        ),
    )
    wake_mode: WakeMode = Field(
        # 'confirm' and not 'auto': waking takes half a minute, and with 'auto' that happens
        # on every browser request that comes past, including from a crawler or a monitor. With
        # 'confirm' a human decides: the visitor sees a button and can start it themselves,
        # without needing an administrator as with 'manual'.
        default="confirm",
        alias="wake-mode",
        description=(
            "What the waker does with a visitor: 'auto' wakes on the first browser GET, 'confirm' "
            "shows a button first, 'manual' only informs."
        ),
    )
    title: str | None = Field(default=None, description="Heading on the waker page; the deployment name when left out.")
    description: str = Field(default="", description="Explanatory text shown on the waker page.")

    @field_validator("sleep_after_deploy", "sleep_after_wake")
    @classmethod
    def _validate_duration(cls, value: str) -> str:
        # Validate but keep the original string; callers parse on demand.
        parse_duration(value)
        return value

    @field_validator("match")
    @classmethod
    def _validate_match(cls, value: list[str]) -> list[str]:
        # Keep matching simple (starts-with / ends-with / exact); fail loud on fancy globs.
        return [validate_match_pattern(pattern) for pattern in value]

    def matches(self, deployment_name: str) -> bool:
        """Whether the sweeper schedules ``deployment_name``, per the ``match`` globs
        (case-sensitive). Not a gate on the service: see the class docstring."""
        import fnmatch

        return any(fnmatch.fnmatchcase(deployment_name, pattern) for pattern in self.match)

    @property
    def sleep_after_deploy_delta(self) -> timedelta:
        return parse_duration(self.sleep_after_deploy)

    @property
    def sleep_after_wake_delta(self) -> timedelta:
        return parse_duration(self.sleep_after_wake)
