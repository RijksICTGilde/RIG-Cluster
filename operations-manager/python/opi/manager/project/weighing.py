"""What a change asks of the caller, read off the difference it makes.

An entrance does not know what its merge touched, and must not have to: whoever says in
their own words what they are doing can say it too narrowly. So every area of the project
file names its own action here, and :func:`required_actions` reads the areas a change moved
out of the two states.

This is also where rights on paths can hook in later: the areas below are already named per
path, so a rule about a path has a place to land.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, NamedTuple

from opi.core.authz.actions import Action
from opi.services.catalog.shared.storage import StorageCloneState
from opi.services.clone_validation import new_or_changed_clone_sources
from opi.services.config_managed import platform_managed_keys
from opi.services.members import member_list_changed
from opi.services.project_environment import environment_markings
from opi.services.project_lists import entries_by_name
from opi.services.registry import deployment_runtime_keys
from opi.services.services import service_entry_config, service_entry_data, service_entry_name
from opi.services.services_enums import ServiceType
from opi.services.step_up import production_marking_change

if TYPE_CHECKING:
    from collections.abc import Iterator

#: The project-level fields a change to which is plain editing of the project file.
#: ``source-code`` is compared here and nowhere else in an executing layer; the guard in
#: tests/test_source_code_links.py names this module for that reason.
IDENTITY_FIELDS: tuple[str, ...] = ("display-name", "description", "source-code", "domains", "users")

#: The two database services whose config carries the schema list.
_DATABASE_SERVICES = (ServiceType.POSTGRESQL_DATABASE.value, ServiceType.NAMESPACE_POSTGRESQL_DATABASE.value)

#: The component fields that hold values rather than structure: who may write them is
#: ``service.write-values`` and not ``component.update``.
VALUE_FIELDS: tuple[str, ...] = ("user-env-vars", "aliases")

#: The disable a redeploy lifts (RC-37), on a deployment component. Written by the rollout
#: itself, not by the caller, so it does not make an image replace more than that.
_DISABLE_FIELDS: tuple[str, ...] = ("disabled", "disabled-reason", "disabled-image")

#: Per service, the keys ``apply_update_image`` writes inside a deployment component: the
#: registry it pulls the new image from, and the per-mount state a storage recreate bumps.
#: The caller's own setting next to that state (``size``) is not in here.
_IMAGE_REPLACE_KEYS: dict[str, frozenset[str]] = {
    ServiceType.IMAGE_REGISTRIES.value: frozenset({"registry"}),
    ServiceType.PERSISTENT_STORAGE.value: platform_managed_keys(StorageCloneState),
}


class Weighed(NamedTuple):
    """One action a change asks for, narrowed to the deployment or component it works on."""

    action: Action
    deployment: str | None = None
    component: str | None = None


def required_actions(before: dict[str, Any], after: dict[str, Any]) -> list[Weighed]:
    """Every action this change asks of the caller, in a stable order.

    An area the change did not touch asks nothing. An area no rule below covers is left to
    the route that offered the change; see the PR of RC-530.
    """
    weighed: list[Weighed] = []
    weighed.extend(_identity(before, after))
    weighed.extend(_components(before, after))
    weighed.extend(_deployments(before, after))
    weighed.extend(_services(before, after))
    weighed.extend(_markings(before, after))
    return list(dict.fromkeys(weighed))


def _markings(before: dict[str, Any], after: dict[str, Any]) -> Iterator[Weighed]:
    """Putting a deployment on production, or taking it off."""
    if production_marking_change(environment_markings(before), environment_markings(after)):
        yield Weighed(Action.ENVIRONMENT_SET)


def _identity(before: dict[str, Any], after: dict[str, Any]) -> Iterator[Weighed]:
    """Editing the project's own fields, and changing who is a member."""
    if any(before.get(field) != after.get(field) for field in IDENTITY_FIELDS):
        yield Weighed(Action.PROJECT_EDIT)
    if member_list_changed(before, after):
        yield Weighed(Action.MEMBER_MANAGE)


def _components(before: dict[str, Any], after: dict[str, Any]) -> Iterator[Weighed]:
    """Adding, changing and removing a component, and writing its values."""
    old = entries_by_name(before.get("components"))
    new = entries_by_name(after.get("components"))
    if set(new) - set(old):
        yield Weighed(Action.COMPONENT_ADD)
    for name in sorted(set(old) - set(new)):
        yield Weighed(Action.COMPONENT_DELETE, component=name)
    for name in sorted(set(old) & set(new)):
        if old[name] == new[name]:
            continue
        if _only_values_changed(old[name], new[name]):
            yield Weighed(Action.SERVICE_WRITE_VALUES)
        else:
            yield Weighed(Action.COMPONENT_UPDATE)


def _only_values_changed(old: dict[str, Any], new: dict[str, Any]) -> bool:
    """Whether a component's change is limited to the fields that hold values."""
    return {key: value for key, value in old.items() if key not in VALUE_FIELDS} == {
        key: value for key, value in new.items() if key not in VALUE_FIELDS
    }


def _deployments(before: dict[str, Any], after: dict[str, Any]) -> Iterator[Weighed]:
    """Writing, removing and linking into a deployment, and replacing only its images."""
    old = entries_by_name(before.get("deployments"))
    new = entries_by_name(after.get("deployments"))
    for name in sorted(set(old) - set(new)):
        yield Weighed(Action.DEPLOYMENT_DELETE, name)
    for name in sorted(new):
        block = new[name]
        stored = old.get(name)
        if stored == block:
            continue
        if stored is not None and _only_images_changed(stored, block):
            yield Weighed(Action.DEPLOYMENT_IMAGE_REPLACE, name)
            continue
        yield Weighed(Action.DEPLOYMENT_WRITE, name)
        # Only on a deployment that was already there: the components a CREATE brings with
        # it are part of writing that deployment, and asking for the link right on top would
        # refuse a pipeline its own preview (the upsert carries name and components in one
        # body). Adding one to a deployment that stands is the separate right.
        if stored is not None and _references(block) - _references(stored):
            yield Weighed(Action.COMPONENT_LINK, name)
    for source in new_or_changed_clone_sources(before, after):
        yield Weighed(Action.DEPLOYMENT_CLONE_FROM, source)


def _references(deployment: dict[str, Any]) -> set[str]:
    """The components this deployment runs."""
    return {
        str(entry["reference"])
        for entry in deployment.get("components") or []
        if isinstance(entry, dict) and entry.get("reference")
    }


def _only_images_changed(old: dict[str, Any], new: dict[str, Any]) -> bool:
    """Whether the only difference between two deployment blocks is the images it runs.

    The same rule as the upsert's ``image_only_upsert``, but read off the difference instead
    of off the body: this is what a pipeline with ``ops-ci`` may do on production.
    """
    if _references(old) != _references(new) or _comparable_deployment(old) != _comparable_deployment(new):
        return False
    old_by_reference = {str(entry["reference"]): entry for entry in old.get("components") or []}
    return all(
        _comparable_entry(entry) == _comparable_entry(old_by_reference.get(str(entry.get("reference")), {}))
        for entry in new.get("components") or []
        if isinstance(entry, dict)
    )


def _comparable_deployment(deployment: dict[str, Any]) -> dict[str, Any]:
    """The deployment block itself, without the runtime state a rollout writes on it."""
    runtime = set(deployment_runtime_keys())
    return {key: value for key, value in deployment.items() if key != "components" and key not in runtime}


def _comparable_entry(entry: dict[str, Any]) -> dict[str, Any]:
    """One deployment component without what an image replace is allowed to write.

    The image, the disable the redeploy hooks lift, and the service state of
    ``_IMAGE_REPLACE_KEYS``: all of it is what ``apply_update_image`` writes, so a difference
    in them does not turn an image replace into writing the deployment.
    """
    result = {key: value for key, value in entry.items() if key != "image" and key not in _DISABLE_FIELDS}
    services = result.get("services")
    if isinstance(services, dict):
        kept = {
            name: block
            for name, raw in services.items()
            if (block := _without_image_replace_state(raw, _IMAGE_REPLACE_KEYS.get(name, frozenset()))) is not None
        }
        if kept:
            result["services"] = kept
        else:
            del result["services"]
    return result


def _without_image_replace_state(
    block: Any,  # noqa: ANN401  # a project-file value
    keys: frozenset[str],
) -> Any | None:  # noqa: ANN401  # a project-file value
    """One service entry of a deployment component without *keys* in its config.

    ``None`` when nothing but a reference is left, so a FIRST recreate -- which creates the
    whole entry -- compares equal to the entry that did not have one.
    """
    if not keys:
        return block
    if isinstance(block, list):
        return [item for raw in block if (item := _without_image_replace_state(raw, keys)) is not None] or None
    if not isinstance(block, dict):
        return block
    result = dict(block)
    config = result.get("config")
    if isinstance(config, dict):
        remaining = {key: value for key, value in config.items() if key not in keys}
        if remaining:
            result["config"] = remaining
        else:
            del result["config"]
    return result if set(result) - {"reference"} else None


class _ServiceEntry(NamedTuple):
    """What a service entry carries: its configuration, and what it defines."""

    config: Any
    data: Any


def _service_entries(project: dict[str, Any]) -> dict[str, _ServiceEntry]:
    """The project's services, keyed by name, whatever shape they are written in.

    ``data`` is read next to ``config`` because a definition (the attachment catalog) sits
    there and nowhere else.
    """
    return {
        str(name): _ServiceEntry(service_entry_config(entry), service_entry_data(entry))
        for entry in project.get("services") or []
        if (name := service_entry_name(entry)) is not None
    }


def _services(before: dict[str, Any], after: dict[str, Any]) -> Iterator[Weighed]:
    """Selecting a service, configuring it, and the two configs with their own action."""
    old = _service_entries(before)
    new = _service_entries(after)
    if set(new) - set(old):
        yield Weighed(Action.SERVICE_ADD)
    for name in sorted(set(old) & set(new)):
        if old[name] == new[name]:
            continue
        if name == ServiceType.ATTACHMENTS.value:
            continue  # weighed below, which also covers selecting the service
        if name in _DATABASE_SERVICES and _only_schemas_changed(old[name].config, new[name].config):
            yield Weighed(Action.DATABASE_SCHEMA_MANAGE)
        elif name == ServiceType.IMAGE_REGISTRIES.value:
            yield Weighed(Action.REGISTRY_ADD)
        else:
            yield Weighed(Action.SERVICE_CONFIGURE)
    if _attachments_changed(old, new):
        yield Weighed(Action.ATTACHMENT_MANAGE)


def _only_schemas_changed(old: Any, new: Any) -> bool:  # noqa: ANN401  # a project-file value
    """Whether a database config change is limited to its schema list."""
    if not isinstance(old, dict) or not isinstance(new, dict):
        return False
    return {key: value for key, value in old.items() if key != "schemas"} == {
        key: value for key, value in new.items() if key != "schemas"
    }


def _attachments_changed(old: dict[str, _ServiceEntry], new: dict[str, _ServiceEntry]) -> bool:
    """Whether the attachment catalog moved."""
    key = ServiceType.ATTACHMENTS.value
    return key in old | new and old.get(key) != new.get(key)
