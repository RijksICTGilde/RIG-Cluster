"""Config models for the ``high-availability`` service.

Two shapes, one per layer: the instance count a deployment sets on one of its components,
and the switch that asks every component of a deployment for a second instance.
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field

from opi.services.catalog.high_availability.instances import INSTANCES


class HighAvailabilityConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # The bound is judged by the declaration (``check_settings``), not by ge/le here; the
    # model only names it, so the number lives in one place.
    instances: int | None = Field(
        default=None,
        description=(
            f"Number of instances of this component in this deployment, between {INSTANCES.minimum} and "
            f"{INSTANCES.maximum}; {INSTANCES.default} when left out."
        ),
    )


class HighAvailabilityDeploymentConfig(BaseModel):
    """Config model for the ``high-availability`` service on the deployment layer."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool | None = Field(
        default=None,
        description=(
            "Whether every component of this deployment that can runs two instances; a component with "
            "its own instance count keeps that count, and one with persistent storage stays on one."
        ),
    )
