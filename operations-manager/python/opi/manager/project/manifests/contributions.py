"""Which services contribute to a component's template context, and how that merges."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from opi.services.sidecars import contributing_services, sidecar_spec

if TYPE_CHECKING:
    from opi.services.catalog.base import ManifestContext, ManifestContribution


def collect_manifest_contributions(
    ctx: ManifestContext, *, component_services: list[str], project_services: list[str]
) -> list[ManifestContribution]:
    """Every contributing service's ``ManifestContribution`` for one component.

    Which services are asked depends on where their selection lives. Most read the
    COMPONENT's own ``services`` list -- each component decides whether it sits behind
    login, gets database credentials, is scraped. A service that declares
    ``selectable_per_component=False`` has no per-component choice to make and reads the
    PROJECT's list instead; no component ever ticks such a service, so a
    component-scoped question would answer "no" for every component forever.

    Module-level so both halves of that rule can be measured without building a whole
    deployment first.
    """
    return [
        provider.contribute_manifest_context(ctx)
        for provider in contributing_services(component_services=component_services, project_services=project_services)
    ]


def apply_manifest_contributions(variables: dict[str, Any], contributions: list[ManifestContribution]) -> None:
    """Merge the contributions into a component's template context, in ``manifest_order``.

    Three merge semantics, and the difference is load-bearing:

    * ``template_vars`` OVERRIDE a base key (health-check moves ``probe_scheme`` from tcp
      to http).
    * ``env_vars`` are ADDITIVE: they join the component's own variables instead of
      replacing them. That is why they are a field of their own rather than a
      ``template_vars`` entry -- as an override, one service handing out one variable
      would wipe every variable the component itself declared.
    * ``sidecars``, ``init_containers`` and ``volume_mounts`` are additive too. A sidecar
      also brings the resources its service declares, under ``sidecar_resources``, unless
      the caller already put a tuned override there.

    A ``front_port`` CHAINS instead of overriding: the ``service_port`` found is recorded as
    that sidecar's upstream in ``sidecar_upstreams`` and ``service_port`` moves to the front
    port. Several fronting sidecars (auth wall, WAF) then stack in ``manifest_order``, with
    the highest order outermost and each one pointing at the one before it.
    """
    for contribution in contributions:
        variables.update(contribution.template_vars)
        if contribution.front_port is not None:
            upstream = variables.get("service_port") or variables.get("application_port")
            upstreams = variables.setdefault("sidecar_upstreams", {})
            for sidecar_name in contribution.sidecars:
                upstreams[sidecar_name] = upstream
            variables["service_port"] = contribution.front_port
        if contribution.env_vars:
            variables["env_vars"] = {**variables.get("env_vars", {}), **contribution.env_vars}
        if contribution.sidecars:
            variables.setdefault("sidecars", []).extend(contribution.sidecars)
            # Every sidecar renders with the resources its service declares. An entry that
            # is already there is the tuned override of this deployment and stays.
            declared = variables.setdefault("sidecar_resources", {})
            for name in contribution.sidecars:
                spec = sidecar_spec(name)
                if spec is not None:
                    declared.setdefault(name, dict(spec.resources))
        if contribution.init_containers:
            variables.setdefault("init_containers", []).extend(contribution.init_containers)
        if contribution.volume_mounts:
            variables.setdefault("extra_volume_mounts", []).extend(contribution.volume_mounts)
