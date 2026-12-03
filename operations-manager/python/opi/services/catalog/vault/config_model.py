"""Config model for the ``vault`` service.

One field, on the DEPLOYMENT layer: which keys out of the project's vault the pods of this
deployment get as files. The vault's CONTENT is never in here, and neither is a value: the
team puts those in the vault itself, through the OpenBao UI.
"""

from __future__ import annotations

from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from opi.utils.env_vars import UPPERCASE_ENV_VAR_NAME_PATTERN

#: How many keys one deployment may mount. A bound because every key is a file in a tmpfs
#: volume and a call the init container makes before the pod can serve.
MAX_KEYS = 25

#: How long a key name may be. The form judges a name by the same bound as the model.
MAX_KEY_LENGTH = 63

#: An environment-variable name in capitals: the app finds the key under that name as a
#: file, and the name is also safe as a vault path segment (no dot, no slash).
VaultKey = Annotated[str, StringConstraints(pattern=UPPERCASE_ENV_VAR_NAME_PATTERN, max_length=MAX_KEY_LENGTH)]


class VaultDeploymentConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    keys: list[VaultKey] = Field(
        default_factory=list,
        max_length=MAX_KEYS,
        description=(
            "Names of the keys from this project's vault that the pods of this deployment read as "
            "files. One file per key, read-only, under the platform's secrets directory. A name is an "
            "environment-variable name in capitals: it starts with a capital or an underscore and holds "
            "only capitals, digits and underscores, so it is a safe path segment and a safe filename. A "
            "key that is not in the vault does not block saving; the init container reports it at startup."
        ),
    )

    @model_validator(mode="after")
    def _keys_are_unique(self) -> VaultDeploymentConfig:
        # Every key becomes a mount of its own, so a repeated name gives two mounts on the
        # same mountPath and the API server refuses the pod spec.
        seen: set[str] = set()
        for key in self.keys:
            if key in seen:
                raise ValueError(f"sleutelnaam '{key}' komt meerdere keren voor")
            seen.add(key)
        return self
