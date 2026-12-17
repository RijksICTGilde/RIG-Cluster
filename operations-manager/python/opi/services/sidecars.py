"""Which services a component uses, and which sidecars that puts in its pod.

Here and not with the manifest build, because two layers ask the same questions: the
manifest build renders the sidecars (``opi/manager/project/manifests/contributions.py``)
and the resource tuner measures and sizes each of them. One answer for both, so a new
service with a sidecar is rendered and tuned without being named anywhere.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from opi.services import ServiceAdapter
from opi.services.project import Project
from opi.services.project_file_handler import extract_service_names_from_component
from opi.services.registry import manifest_services

if TYPE_CHECKING:
    from opi.services.catalog.base import Service, SidecarSpec


def contributing_services(*, component_services: list[str], project_services: list[str]) -> list[Service]:
    """The providers that contribute to this component, in ``manifest_order``.

    Split out so a caller that needs only a declaration of theirs, such as the resource
    tuner asking which sidecars a component carries, selects the same services the
    manifest build does without having to build a ``ManifestContext`` first.
    """
    return [
        provider
        for provider in manifest_services()
        if any(
            service_type.value
            in (component_services if provider.definition.selectable_per_component else project_services)
            for service_type in provider.manifest_activation_types()
        )
    ]


def sidecar_spec(name: str) -> SidecarSpec | None:
    """The declaration of the sidecar by this name, from whichever service owns it."""
    return next((spec for service in manifest_services() for spec in service.sidecars if spec.name == name), None)


def declared_sidecar_resources(name: str) -> dict[str, dict[str, str]]:
    """The ``sidecar_resources`` map for one sidecar, as its service declares it.

    For a caller that renders a sidecar outside a component's manifests (the database
    console pod), where there is no project file to hold a tuned override.
    """
    spec = sidecar_spec(name)
    return {name: dict(spec.resources)} if spec is not None else {}


def component_sidecars(project_data: dict[str, Any], component_reference: str) -> list[SidecarSpec]:
    """The sidecars one component's pod carries, with the resources they default to.

    The one answer for both readers: the manifest build renders these resources and the
    resource tuner measures and tunes each sidecar as a container of its own. Which
    sidecars a component has follows from the services that are on for it, so a new
    service with a sidecar is covered without being named anywhere.
    """
    component_def = Project(project_data).find("components", name=component_reference) or {}
    providers = contributing_services(
        component_services=extract_service_names_from_component(component_def),
        project_services=ServiceAdapter.extract_service_names_from_project_services(
            project_data.get("services", []) or []
        ),
    )
    return [spec for provider in providers for spec in provider.sidecars]
