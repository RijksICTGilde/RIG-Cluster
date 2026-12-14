"""Creating and updating a deployment in the project file."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Protocol

from opi.core.config import settings
from opi.forms.editables.enforcers import DomainConfigEnforcer, FieldWarning
from opi.manager.project.errors import ProjectChangeError, result_from_error
from opi.manager.project.notices import approval_notices, certificate_warnings
from opi.services.approvals import ensure_approval_requests
from opi.services.catalog.base import ConfigLayer
from opi.services.catalog.image_registries.resolution import set_deployment_component_registry
from opi.services.catalog.publish_on_web.domain_config import DomainSetting, set_domain_setting
from opi.services.clone_validation import derive_deployment_from_source, resolve_clone_source_deployment
from opi.services.component_values import (
    ComponentValuesError,
    ValuesOperation,
    apply_operation,
    decode,
    encode,
    locate,
)
from opi.services.project import Project
from opi.services.project_environment import Omgeving, environment_markings, log_production_downgrades
from opi.services.project_file_handler import ProjectFileHandler
from opi.services.project_store import ConcurrencyError, ConflictError
from opi.services.project_utils import normalize_container_image
from opi.services.project_validation import validate_component_references
from opi.services.redeploy import run_redeploy_hooks
from opi.services.registry import get_service
from opi.services.services import deployment_index
from opi.services.services_enums import ServiceType

if TYPE_CHECKING:
    from opi.manager.project.access import ProjectFileAccess

logger = logging.getLogger(__name__)

# Matches the store's MAX_MUTATION_ATTEMPTS.
_UPSERT_CONFLICT_RETRIES = 5


class ComponentReference(Protocol):
    """What an upsert needs of the router's ComponentReference: component, image, env vars."""

    reference: str
    image: str
    env_vars: dict[str, str] | None


@dataclass(frozen=True)
class DeploymentUpsertRequest:
    """What one upsert call asks for."""

    deployment_name: str
    components: list[ComponentReference]
    clone_from: str | None = None
    force_clone: bool = False
    domain_format: str | None = None
    subdomain: str | None = None
    base_domain: str | None = None
    environment: str | None = None
    actor: str | None = None

    @property
    def changes_domain_settings(self) -> bool:
        """Whether this call sets any domain field, and so has to pass the domain enforcer."""
        return self.domain_format is not None or self.base_domain is not None or self.subdomain is not None


def _normalize_component_image(component: ComponentReference) -> tuple[str, str | None]:
    """The image as the OCI spec requires it (lowercase), plus a warning when that changed it."""
    normalized, was_normalized = normalize_container_image(component.image)
    if not was_normalized:
        return normalized, None
    return normalized, (
        f"Image for component '{component.reference}' was normalized to lowercase: "
        f"'{component.image}' -> '{normalized}'"
    )


def _apply_component_images(
    request: DeploymentUpsertRequest, deployment: dict[str, Any], change_parts: list[str]
) -> list[str]:
    """Point the deployment's components at the requested images; returns the warnings.

    ``change_parts`` is appended to while mutating, not compared afterwards: by then the
    old image is gone from the deployment and every comparison says "no change".
    """
    existing_components = {c["reference"]: c for c in deployment.get("components", [])}
    warnings: list[str] = []

    for component in request.components:
        normalized_image, warning = _normalize_component_image(component)
        if warning:
            warnings.append(warning)

        if component.reference in existing_components:
            old_image = existing_components[component.reference].get("image", "")
            existing_components[component.reference]["image"] = normalized_image
            if old_image != normalized_image:
                change_parts.append(f"{component.reference} image to {normalized_image}")
            logger.info(f"Updated image for component '{component.reference}' to '{normalized_image}'")
        else:
            deployment["components"].append({"reference": component.reference, "image": normalized_image})
            change_parts.append(f"add component {component.reference}")
            logger.info(f"Added new component '{component.reference}' with image '{normalized_image}'")

    return warnings


def _apply_component_env_vars(
    request: DeploymentUpsertRequest, project_data: dict[str, Any], change_parts: list[str]
) -> None:
    """Set the environment variables the request carries on this deployment's components.

    The stored set is left alone when the names already hold these values: AGE encrypts
    differently every time, so re-encrypting an unchanged set would commit on every call.

    Raises:
        ProjectChangeError: when the stored values cannot be read or the new ones not
            encrypted, with ``error_type`` ``invalid_values``.
    """
    owned_property = get_service(ServiceType.USER_ENV_VARS).owned_property
    if owned_property is None:  # pragma: no cover - the service declares it, a registry test holds that
        return
    for component in request.components:
        if not component.env_vars:
            continue
        node = locate(project_data, ConfigLayer.DEPLOYMENT_COMPONENT, component.reference, request.deployment_name)
        if node is None:
            raise ProjectChangeError(
                f"Component '{component.reference}' not found in deployment '{request.deployment_name}'",
                "component_not_found",
            )
        try:
            current = decode(node.get(owned_property), project_data)
            updated = apply_operation(current, ValuesOperation.SET, values=component.env_vars)
            if updated == current:
                continue
            node[owned_property] = encode(updated, project_data)
        except ComponentValuesError as error:
            logger.warning(
                "Env vars for component '%s' in deployment '%s' were refused",
                component.reference,
                request.deployment_name,
            )
            raise ProjectChangeError(str(error), "invalid_values") from error
        change_parts.append(f"{component.reference} env vars")


def _update_commit_message(request: DeploymentUpsertRequest, project_name: str, change_parts: list[str]) -> str:
    """Name in the commit what this update changed, or "configuration" when nothing shows."""
    if request.domain_format is not None:
        change_parts.append(f"domain-format to {request.domain_format}")
    if request.subdomain is not None:
        change_parts.append(f"subdomain to {request.subdomain}")
    if request.base_domain is not None:
        change_parts.append(f"base-domain to {request.base_domain}")
    if request.environment is not None:
        change_parts.append(f"environment to {request.environment}")
    if request.clone_from and request.force_clone:
        change_parts.append(f"clone-from {request.clone_from}")

    details = ", ".join(change_parts) if change_parts else "configuration"
    return f"Update deployment '{request.deployment_name}' in project '{project_name}': {details}"


@dataclass
class _DeploymentDraft:
    """A deployment under construction, before it joins the project file.

    The clone path writes ``requested_domain_settings`` a second time: the copy from the
    source lands on the same service block they go into.
    """

    deployment: dict[str, Any]
    requested_domain_settings: dict[DomainSetting, str]
    warnings: list[str]


def _build_new_deployment(request: DeploymentUpsertRequest) -> _DeploymentDraft:
    """The deployment a create starts from: name, components, environment, domain settings."""
    new_deployment: dict[str, Any] = {"name": request.deployment_name, "components": []}
    if request.environment is not None:
        new_deployment["environment"] = Omgeving(request.environment).value

    requested_domain_settings: dict[DomainSetting, str] = {}
    if request.domain_format:
        requested_domain_settings[DomainSetting.DOMAIN_FORMAT] = request.domain_format
    if request.subdomain:
        requested_domain_settings[DomainSetting.SUBDOMAIN] = request.subdomain
    if request.base_domain:
        requested_domain_settings[DomainSetting.BASE_DOMAIN] = request.base_domain
    for setting, setting_value in requested_domain_settings.items():
        set_domain_setting(new_deployment, setting, setting_value)

    warnings: list[str] = []
    for component in request.components:
        normalized_image, warning = _normalize_component_image(component)
        if warning:
            warnings.append(warning)
        new_deployment["components"].append({"reference": component.reference, "image": normalized_image})

    return _DeploymentDraft(new_deployment, requested_domain_settings, warnings)


def _clone_onto_new_deployment(
    request: DeploymentUpsertRequest, project_data: dict[str, Any], project_name: str, draft: _DeploymentDraft
) -> None:
    """Copy the source deployment's config onto the new one, and record the clone."""
    # Exact name match, not a jsonpath filter built from the reference: such a filter also
    # matches crafted values.
    source_deployment = Project(project_data).find("deployments", name=request.clone_from)
    if not source_deployment:
        raise ValueError(f"Source deployment '{request.clone_from}' not found in project '{project_name}'")

    logger.info(f"Cloning deployment configuration from '{request.clone_from}'")

    # Images come from the request, so components stay out of the derivation.
    draft.deployment.update(
        derive_deployment_from_source(source_deployment, request.deployment_name, draft.requested_domain_settings)
    )
    draft.deployment["clone-from"] = {"type": "deployment", "reference": request.clone_from, "mode": "once"}


def _infer_missing_deployment_fields(
    new_deployment: dict[str, Any], project_data: dict[str, Any], project_name: str
) -> dict[str, Any] | None:
    """Fill cluster, namespace and repository from the project. Returns an error, or None.

    A project with more than one cluster or repository cannot be guessed for: picking the
    first would roll out somewhere the caller did not ask for.
    """
    if not new_deployment.get("cluster"):
        project_clusters = project_data.get("clusters", [])
        if len(project_clusters) == 1:
            new_deployment["cluster"] = project_clusters[0]
        elif len(project_clusters) > 1:
            logger.error(
                f"Multiple clusters defined in project '{project_name}': {project_clusters}. Cluster must be specified explicitly for new deployment."
            )
            return {
                "success": False,
                "created": False,
                "error": "Multiple clusters defined, cluster must be specified explicitly",
                "error_type": "ambiguous_cluster",
            }

    if not new_deployment.get("namespace"):
        new_deployment["namespace"] = project_name

    if not new_deployment.get("repository"):
        repositories = project_data.get("repositories", [])
        if len(repositories) == 1:
            new_deployment["repository"] = repositories[0]["name"]
        elif len(repositories) > 1:
            repo_names = [repo["name"] for repo in repositories]
            error_msg = f"Multiple repositories defined in project '{project_name}': {repo_names}. Repository must be specified explicitly for new deployment."
            logger.error(error_msg)
            return {
                "success": False,
                "created": False,
                "error": error_msg,
                "error_type": "ambiguous_repository",
            }
        else:
            error_msg = "No repositories found in project configuration"
            logger.error(error_msg)
            return {"success": False, "created": False, "error": error_msg, "error_type": "no_repositories"}

    return None


class DeploymentMutations:
    """The deployment writers of ``ProjectManager``, built per call around its host."""

    def __init__(self, host: ProjectFileAccess) -> None:
        self._host = host

    async def upsert_deployment(
        self,
        deployment_name: str,
        components: list,  # ComponentReference objects from router
        clone_from: str | None = None,
        force_clone: bool = False,
        domain_format: str | None = None,
        subdomain: str | None = None,
        base_domain: str | None = None,
        environment: str | None = None,
        actor: str | None = None,
    ) -> dict[str, Any]:
        """Create or update a deployment, retrying a concurrent-edit conflict.

        Every attempt re-reads the project through ``get_contents()`` and re-applies the
        change on top. Only a concurrent-edit conflict is retried; every other outcome
        returns to the caller.
        """
        request = DeploymentUpsertRequest(
            deployment_name=deployment_name,
            components=components,
            clone_from=clone_from,
            force_clone=force_clone,
            domain_format=domain_format,
            subdomain=subdomain,
            base_domain=base_domain,
            environment=environment,
            actor=actor,
        )
        for attempt in range(_UPSERT_CONFLICT_RETRIES):
            try:
                return await self._upsert_deployment_once(request)
            except (ConflictError, ConcurrencyError) as e:
                if attempt == _UPSERT_CONFLICT_RETRIES - 1:
                    logger.warning(
                        "Upsert of '%s' still conflicts after %d attempts; giving up",
                        deployment_name,
                        _UPSERT_CONFLICT_RETRIES,
                    )
                    return {
                        "success": False,
                        "created": False,
                        "error": f"Error upserting deployment '{deployment_name}': {e}",
                        "error_type": "conflict",
                    }
                logger.info(
                    "Upsert of '%s' hit a concurrent edit (attempt %d/%d); re-reading and retrying",
                    deployment_name,
                    attempt + 1,
                    _UPSERT_CONFLICT_RETRIES,
                )
        # Unreachable: the loop either returns a result or the final-attempt error.
        return {"success": False, "created": False, "error": "upsert retry loop exhausted", "error_type": "conflict"}

    async def _upsert_deployment_once(self, request: DeploymentUpsertRequest) -> dict[str, Any]:
        """One attempt at creating or updating a deployment; ``upsert_deployment`` retries.

        The change itself is ``apply_upsert_deployment``, the same function the API entrance
        runs, so a task that was already queued when this version started applies exactly
        what a fresh request would.
        """
        try:
            project_data = await self._host.get_contents()
            project_name = await self._host.get_name()

            # The markings from BEFORE this change, so a downgrade away from production can
            # be reported once the new state is there.
            environment_before = environment_markings(project_data)

            written = await apply_upsert_deployment(project_data, project_name, request)
            # The whole catalog walk and not publish-on-web alone: send-email declares two
            # approvals at deployment level, which an upsert can introduce directly or copy
            # in with a clone-from. The entrance gets this from the guard in update_project;
            # this path writes the whole file itself, so it asks here.
            ensure_approval_requests(project_data)
            await self._host.save_and_commit_project(
                project_data, upsert_commit_message(request, project_name, written)
            )

            # After the save: if it refused the change, nothing was downgraded.
            log_production_downgrades(
                environment_before,
                environment_markings(project_data),
                project_name=project_name,
                actor=request.actor or "de API",
            )

            result: dict[str, Any] = {
                "success": True,
                "created": written.created,
                "error": None,
                "error_type": None,
                "approvals": approval_notices(project_data, request.deployment_name),
            }
            if written.warnings:
                result["warnings"] = written.warnings
            if written.state_cleared:
                result["state_cleared"] = written.state_cleared
            return result

        except ProjectChangeError as refusal:
            return {"created": False, **result_from_error(refusal)}
        except ConflictError, ConcurrencyError:
            # Retried by upsert_deployment on a fresh read. Must propagate, not become a
            # generic error dict, or the retry never sees it.
            raise
        except Exception as e:
            error_msg = f"Error upserting deployment '{request.deployment_name}': {e}"
            logger.exception(error_msg)
            return {"success": False, "created": False, "error": error_msg, "error_type": "internal_error"}


@dataclass(frozen=True)
class ImageReplacement:
    """One image replacement as its entrance states it."""

    deployment_name: str
    component_name: str
    image: str
    registry: str | None = None
    #: Service-specific actions, today only ``persistent-storage`` asking for a recreate.
    service_actions: dict[str, Any] | None = None


@dataclass
class ImageWritten:
    """What the replacement produced, for the answer of the entrance."""

    old_image: str | None = None
    image: str = ""
    normalized: bool = False
    storage_generations: dict[str, dict[str, int]] = field(default_factory=dict)
    state_cleared: list[str] = field(default_factory=list)


async def apply_update_image(
    project_data: dict[str, Any], project_name: str, replacement: ImageReplacement
) -> ImageWritten:
    """Replace the image of one component inside one deployment of *project_data*.

    Pure data: no read and no save, so the route that writes in the request and the task that
    still carries an old payload apply the same change.
    """
    handler = ProjectFileHandler()
    image, was_normalized = normalize_container_image(replacement.image)

    if replacement.registry:
        names = [entry.get("name") for entry in handler.extract_registries(project_data)]
        if replacement.registry not in names:
            raise ProjectChangeError(
                f"Registry '{replacement.registry}' not found in project '{project_name}'. "
                f"Available registries: {names or 'none'}",
                "registry_not_found",
            )

    deployment = Project(project_data).find(
        "deployments", name=replacement.deployment_name, cluster=settings.CLUSTER_MANAGER
    )
    if not deployment:
        raise ProjectChangeError(
            f"Deployment '{replacement.deployment_name}' not found in project '{project_name}'",
            "deployment_not_found",
        )

    written = ImageWritten(image=image, normalized=was_normalized)
    for entry in deployment.get("components", []):
        if entry.get("reference") != replacement.component_name:
            continue
        written.old_image = entry.get("image")
        entry["image"] = image
        if replacement.registry:
            set_deployment_component_registry(entry, replacement.registry)
        break
    else:
        raise ProjectChangeError(
            f"Component '{replacement.component_name}' not found in deployment "
            f"'{replacement.deployment_name}' of project '{project_name}'",
            "component_not_found",
        )

    # New content replaces what ran here, so every state a service recorded about the old
    # content is cleared, by the services themselves (RC-37).
    written.state_cleared = await run_redeploy_hooks(
        project_name, project_data, deployment, [replacement.component_name]
    )

    storage = (replacement.service_actions or {}).get("persistent-storage", {}).get("reference", {})
    for storage_name, wish in storage.items():
        if wish.get("action") != "recreate":
            continue
        current = int(
            handler.get_storage_generation(
                project_data, replacement.deployment_name, replacement.component_name, storage_name
            )
            or 0
        )
        handler.set_storage_generation(
            project_data, replacement.deployment_name, replacement.component_name, storage_name, current + 1
        )
        written.storage_generations[storage_name] = {"old": current, "new": current + 1}
    return written


def image_commit_message(replacement: ImageReplacement) -> str:
    """The commit message of an image replacement, the PVCs it recreates named.

    Read off the request and not off the result, because the message is fixed before the
    merge runs. The recreates are what the caller asked for, which is what a reader of the
    history wants to know.
    """
    image, _ = normalize_container_image(replacement.image)
    message = f"Update {replacement.component_name} image to {image}"
    recreated = sorted(
        name
        for name, wish in (
            (replacement.service_actions or {}).get("persistent-storage", {}).get("reference", {})
        ).items()
        if wish.get("action") == "recreate"
    )
    if recreated:
        message += f" and recreate PVCs: {', '.join(recreated)}"
    return message


@dataclass
class UpsertWritten:
    """What one upsert produced, for the answer of the entrance that asked for it.

    No approvals: a request is recorded by ``EditGuard.APPROVAL_REQUESTS`` after the merge,
    so the entrance reads them off the saved state (``approval_notices(result.after, ...)``)
    like every other route does.
    """

    created: bool = False
    warnings: list[str] = field(default_factory=list)
    state_cleared: list[str] = field(default_factory=list)
    change_parts: list[str] = field(default_factory=list)


async def apply_upsert_deployment(
    project_data: dict[str, Any], project_name: str, request: DeploymentUpsertRequest
) -> UpsertWritten:
    """Create or update one deployment in *project_data*, with everything that belongs to it.

    Pure data: no read and no save, so the route that writes in the request and the task that
    still carries an old payload apply the same change. An absent deployment is created, an
    existing one has its component images and its settings written.

    Raises:
        ProjectChangeError: when the upsert cannot be made; ``error_type`` says why.
    """
    refusal = validate_component_references(project_data, request.components, "deployment")
    if not refusal["success"]:
        raise ProjectChangeError(refusal["error"], "invalid_component_references")

    exists = any(
        entry.get("name") == request.deployment_name
        for entry in project_data.get("deployments") or []
        if isinstance(entry, dict)
    )
    written = UpsertWritten(created=not exists)
    if exists:
        await _write_existing_deployment(project_data, project_name, request, written)
    else:
        await _write_new_deployment(project_data, project_name, request, written)

    return written


async def _write_existing_deployment(
    project_data: dict[str, Any], project_name: str, request: DeploymentUpsertRequest, written: UpsertWritten
) -> None:
    """Apply the request to the deployment that is already there."""
    deployment = Project(project_data).find("deployments", name=request.deployment_name)
    if deployment is not None:
        written.warnings.extend(_apply_component_images(request, deployment, written.change_parts))
        _apply_component_env_vars(request, project_data, written.change_parts)
        _apply_deployment_settings(request, deployment, project_data)
    await _refuse_invalid_domain_config(project_data, project_name, request)
    written.warnings.extend(certificate_warnings(project_data, request.deployment_name))
    if deployment is not None:
        # The services clear what they recorded about the old content, for the components
        # this call names (RC-37).
        written.state_cleared = await run_redeploy_hooks(
            project_name, project_data, deployment, [component.reference for component in request.components]
        )


async def _write_new_deployment(
    project_data: dict[str, Any], project_name: str, request: DeploymentUpsertRequest, written: UpsertWritten
) -> None:
    """Build the deployment the request asks for and add it to the project."""
    draft = _build_new_deployment(request)
    if request.clone_from:
        try:
            _clone_onto_new_deployment(request, project_data, project_name, draft)
        except ValueError as error:
            raise ProjectChangeError(str(error), "clone_source_not_found") from error
    new_deployment = draft.deployment
    written.warnings.extend(draft.warnings)

    inference_error = _infer_missing_deployment_fields(new_deployment, project_data, project_name)
    if inference_error:
        raise ProjectChangeError(str(inference_error["error"]), str(inference_error["error_type"]))

    # A project created through POST /api/v2/projects has no `deployments` key, so the first
    # deployment added to it creates the list (RC-66).
    project_data.setdefault("deployments", []).append(new_deployment)
    _apply_component_env_vars(request, project_data, written.change_parts)

    await _refuse_invalid_domain_config(project_data, project_name, request)
    written.warnings.extend(certificate_warnings(project_data, request.deployment_name))

    # Run on a create as well: there is no earlier state to clear, but a service also sets
    # here what a rollout implies, such as sleep-mode starting its clock (RC-37).
    written.state_cleared = await run_redeploy_hooks(
        project_name, project_data, new_deployment, [component.reference for component in request.components]
    )


def _apply_deployment_settings(
    request: DeploymentUpsertRequest, deployment: dict[str, Any], project_data: dict[str, Any]
) -> None:
    """Write the requested environment, domain and clone settings onto the deployment."""
    if request.environment is not None:
        # .value: an entrance may pass an enum member, and the YAML dumper knows plain
        # strings only.
        deployment["environment"] = Omgeving(request.environment).value

    for setting, value in (
        (DomainSetting.DOMAIN_FORMAT, request.domain_format),
        (DomainSetting.SUBDOMAIN, request.subdomain),
        (DomainSetting.BASE_DOMAIN, request.base_domain),
    ):
        if value is not None:
            set_domain_setting(deployment, setting, value)

    if request.clone_from and request.force_clone:
        resolve_clone_source_deployment(project_data, request.clone_from, request.deployment_name)
        deployment["clone-from"] = {"type": "deployment", "reference": request.clone_from, "mode": "once"}
        logger.info(f"Setting clone-from to deployment '{request.clone_from}' (force_clone=true)")


async def domain_config_error(project_data: dict[str, Any], project_name: str, deployment_name: str) -> str | None:
    """Why the domain config of this deployment is invalid, or None when it is valid.

    The wizard's own ``DomainConfigEnforcer``, so the API enforces the same cross-field
    rules, notably that a dot-separated URL format needs a domain that supports dots (a
    dash-only ODCN domain with a dot format produces an unreachable multi-label hostname).

    A ``FieldWarning`` is not a violation: the enforcer raises it for a domain or subdomain
    that is on request, which ``ensure_approval_requests`` then records.
    """
    index = deployment_index(project_data, deployment_name)
    if index is None:
        return None
    try:
        await DomainConfigEnforcer(deployment_index=index).enforce(project_data, {"project_name": project_name})
    except FieldWarning as warning:
        logger.info("Domain on request for deployment '%s': %s", deployment_name, warning)
    except ValueError as error:  # FieldError is a ValueError subclass
        return str(error)
    return None


async def _refuse_invalid_domain_config(
    project_data: dict[str, Any], project_name: str, request: DeploymentUpsertRequest
) -> None:
    """Refuse a domain config the shared enforcer rejects, when this call sets one.

    Gated on the request actually setting a domain field, so an image-only update never fails
    on a deployment whose domain config predates this check.
    """
    if not request.changes_domain_settings:
        return
    error = await domain_config_error(project_data, project_name, request.deployment_name)
    if error:
        raise ProjectChangeError(error, "domain_validation")


def upsert_commit_message(request: DeploymentUpsertRequest, project_name: str, written: UpsertWritten) -> str:
    """The commit message of an upsert: a create names its source, an update its fields."""
    if written.created:
        message = f"Add deployment '{request.deployment_name}' to project '{project_name}'"
        return message + (f" (cloned from '{request.clone_from}')" if request.clone_from else "")
    return _update_commit_message(request, project_name, written.change_parts)
