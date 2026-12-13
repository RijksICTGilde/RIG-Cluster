"""Config model for the ``high-availability`` service (deployment-component layer)."""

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
