"""Refusing a deployment whose pods read a Secret that is not there.

A service contributes an ``envFrom`` to the pod and its Secret separately, and a service
that cannot build its Secret (no provisioned credentials, a cluster setting missing)
returns no secret file while the ``envFrom`` stays. The container then hangs on
``CreateContainerConfigError`` until the sync times out, with nothing in the portal that
says why, so the round is refused before the commit instead.
"""

from __future__ import annotations

import glob
import logging
import os
import re
from dataclasses import dataclass
from typing import Any

from opi.manager.project.errors import ProjectChangeError
from opi.services.registry import manifest_services
from opi.utils.sops import SOPS_SUFFIX, TO_SOPS_SUFFIX
from opi.utils.yaml_util import YAMLError, load_yaml_documents_safe

logger = logging.getLogger(__name__)

#: Extensions of the manifests a deployment round leaves behind, both SOPS stages
#: included: a secret written this round is still plaintext here (the encryption runs
#: after this check), one from an earlier round is ciphertext.
_MANIFEST_EXTENSIONS: tuple[str, ...] = (SOPS_SUFFIX, TO_SOPS_SUFFIX, ".yaml", ".yml")

#: SOPS encrypts every value, ``kind`` and ``metadata.name`` included, so the Secret
#: behind an earlier round's ciphertext is read from its filename: ``write_secret_file``
#: names each one ``<secret name>-secret`` (manifests/application.py).
_ENCRYPTED_SECRET_FILE = re.compile(rf"^(?P<name>.+)-secret{re.escape(SOPS_SUFFIX)}$")


@dataclass(frozen=True)
class EnvFromRequirement:
    """One ``envFrom`` of one workload: the Secret it reads and who reads it."""

    secret_name: str
    workload_name: str


def _secret_ref_names(node: Any) -> list[str]:  # noqa: ANN401  # a YAML tree, any scalar or mapping
    """Every ``envFrom[].secretRef.name`` anywhere in one manifest document.

    Walks the whole document rather than the container lists of one kind, so a sidecar,
    an init container and a pod template are all covered by the same read.
    """
    names: list[str] = []
    if isinstance(node, dict):
        for entry in node.get("envFrom") or []:
            if isinstance(entry, dict):
                secret_ref = entry.get("secretRef")
                if isinstance(secret_ref, dict) and secret_ref.get("name"):
                    names.append(str(secret_ref["name"]))
        for value in node.values():
            names.extend(_secret_ref_names(value))
    elif isinstance(node, list):
        for value in node:
            names.extend(_secret_ref_names(value))
    return names


def _service_asking_for(secret_name: str, deployment_name: str) -> str | None:
    """The service whose manifest secret carries this name, if one does."""
    for provider in manifest_services():
        secret_class = provider.manifest_secret_class
        if secret_class is not None and secret_class.get_secret_name(deployment_name) == secret_name:
            return provider.service_type.value
    return None


def read_manifest_directory(directory: str) -> tuple[set[str], list[EnvFromRequirement]]:
    """The Secret names and the ``envFrom`` requirements of one manifest directory.

    A plaintext manifest gives its name from ``metadata.name``; an encrypted secret of an
    earlier round gives it from its filename, which is all SOPS leaves readable.
    """
    secret_names: set[str] = set()
    requirements: list[EnvFromRequirement] = []
    for path in sorted(glob.glob(os.path.join(directory, "*"))):
        if not os.path.isfile(path) or not path.endswith(_MANIFEST_EXTENSIONS):
            continue
        encrypted = _ENCRYPTED_SECRET_FILE.match(os.path.basename(path))
        if encrypted:
            secret_names.add(encrypted.group("name"))
        try:
            with open(path, encoding="utf-8") as handle:
                documents = load_yaml_documents_safe(handle.read())
        except YAMLError, UnicodeDecodeError:
            logger.info(f"Could not parse {os.path.basename(path)} while checking envFrom secrets")
            continue
        for document in documents:
            if not isinstance(document, dict):
                continue
            name = (document.get("metadata") or {}).get("name")
            if document.get("kind") == "Secret" and name:
                secret_names.add(str(name))
            requirements.extend(
                EnvFromRequirement(secret_name=secret, workload_name=str(name or os.path.basename(path)))
                for secret in _secret_ref_names(document)
            )
    return secret_names, requirements


def ensure_env_from_secrets_exist(directory: str, deployment_name: str) -> None:
    """Refuse the round when a pod reads a Secret this deployment does not have.

    Reads both sides from the manifests themselves, after the prune and before the
    commit, so every Secret that ends up in git counts: the ones of this round and the
    ones an earlier round left behind.

    Raises:
        ProjectChangeError: naming the component, the secret and the service that asked.
    """
    secret_names, requirements = read_manifest_directory(directory)
    missing = [requirement for requirement in requirements if requirement.secret_name not in secret_names]
    if not missing:
        return

    first = missing[0]
    component = first.workload_name.removeprefix(f"{deployment_name}-")
    service = _service_asking_for(first.secret_name, deployment_name)
    logger.error(
        f"Deployment '{deployment_name}' reads {len(missing)} missing secret(s): "
        f"{', '.join(sorted({requirement.secret_name for requirement in missing}))}"
    )
    uses = f" gebruikt {service}, maar ZAD" if service else " verwacht gegevens, maar ZAD"
    raise ProjectChangeError(
        f"Component '{component}' van deployment '{deployment_name}'{uses} heeft het secret "
        f"'{first.secret_name}' niet kunnen schrijven. Verwerk het project opnieuw; blijft dit, "
        f"neem dan contact op met het platformteam."
    )
