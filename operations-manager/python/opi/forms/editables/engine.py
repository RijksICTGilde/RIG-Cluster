"""The one engine behind every change to a project file, from the portal or from the API.

An entrance does two things: it turns its own input into a submission shaped like a project
file, and it names the editables it is allowed to write. Everything between that and the dict
that goes to the store happens here: the field validators, the converters, the enforcers, the
merge that honours "absent is unchanged", the write set that writes nothing else, the
generators, the lifecycle hooks and the normalizations.

Data only. No request, no git, no HTTP, so a change is testable on plain dicts and a UI form
and an API body cannot answer the same request differently.
"""

from __future__ import annotations

import copy
import logging
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, cast

from opi.forms.editables.editable import Editable, FormState, value_is_empty
from opi.forms.editables.flow_target import COMPONENTS_SELECTABLE
from opi.forms.editables.hooks import (
    PreserveAttachmentContentHook,
    ResolveAttachmentsHook,
    StripTransientsHook,
)
from opi.forms.editables.lifecycle import run_hooks
from opi.forms.editables.resolvers import build_resolver_map
from opi.forms.editables.service_path import smart_delete_value, smart_set_value
from opi.forms.editables.transients import strip_transients
from opi.forms.editables.tree import walk_editables
from opi.forms.editables.validators import RequiredValidator, validator_accepts_context
from opi.forms.wizard.members import guard_member_list, restore_hidden_members
from opi.forms.wizard.secrets import restore_redacted_secrets
from opi.forms.wizard.selection import selectable_names, splice_selection
from opi.forms.wizard.state import _strip_cleared_fields
from opi.forms.wizard.write_set import apply_write_paths, flow_write_paths
from opi.services.project_file_handler import (
    ComponentInUseError,
    ProjectFileHandler,
    _parse_resources_block_partial,
    remove_component,
)
from opi.services.project_schema import ProjectIntegrityError
from opi.services.project_utils import apply_literal_scalars
from opi.services.schema_migration import normalize_service_entries
from opi.services.services import ServiceAdapter

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from opi.forms.editables.editable import ContextAwareEditableValidator, EditableEnforcer
    from opi.forms.editables.flow_target import FlowTarget, ListSelectable
    from opi.forms.editables.tree import EditableNode

logger = logging.getLogger(__name__)

#: Top-level fields no entrance may submit. name=on-disk filename;
#: clusters=not yet editable (see RIG-Cluster-Legacy features/futures/cluster-editing.md).
IMMUTABLE_PROJECT_FIELDS: tuple[str, ...] = ("name", "clusters")

#: A step an entrance may run on the merged result, after the write set and before the hooks.
type PostMerge = Callable[[dict[str, Any], dict[str, Any]], None]


class ImmutableFlowError(Exception):
    """A flow declares a field no entrance may write. A bug in the flow, not in the input."""


@dataclass(frozen=True)
class EditFlow:
    """The editables one entrance may write, plus where in the file it writes them.

    ``editables`` is what this request actually carries, which for a wizard is the active
    sections and for an API route its whole profile. ``declared`` is the entrance's full
    declaration; it differs only while a wizard shows part of its sections, and is what says
    whether the entrance OWNS a list such as the member list.
    """

    editables: Sequence[EditableNode]
    declared: Sequence[EditableNode] | None = None
    target: FlowTarget | None = None
    selectable: ListSelectable | None = None
    post_merge: tuple[PostMerge, ...] = ()
    #: Whether this entrance writes the hidden member fields itself (the service accounts and
    #: the token hashes). The team form does not: it renders a person's address and roles, so
    #: what it leaves out is put back from the stored state. A member or token entrance does,
    #: and putting them back there would undo the very change.
    writes_hidden_members: bool = False

    @property
    def write_paths(self) -> list[str]:
        """The paths this request may write, shallowest first."""
        return flow_write_paths(self.editables)

    @property
    def owns_users(self) -> bool:
        """Whether this entrance owns the member list, and may therefore rewrite it whole."""
        return "users" in flow_write_paths(self.declared if self.declared is not None else self.editables)


@dataclass(frozen=True)
class EditContext:
    """What this one request knows beyond its own fields."""

    project_name: str
    #: The item names a list entrance narrowed itself to, empty when it showed the whole list.
    selection: list[str] = field(default_factory=list)
    #: The lists as the entrance showed them, for the target-shift guard. None when it has none.
    shown_lists: dict[str, Any] | None = None
    staged_attachments: dict[str, Any] = field(default_factory=dict)
    original_attachment_content: dict[str, Any] = field(default_factory=dict)


def validate_field(editable: Editable, value: Any, context: dict[str, Any] | None = None) -> list[str]:  # noqa: ANN401  # a project-file value
    """The error messages for one value, empty when it is valid.

    ``context`` carries what a validator cannot know from the value alone, such as the ids
    already in use for a uniqueness check, and is passed on only when both given and accepted,
    the same convention as ``EditableFormProcessor._validate_field``.
    """
    errors: list[str] = []

    if editable.required:
        req_errors = RequiredValidator().validate(value)
        if req_errors:
            return req_errors

    if editable.validator and value is not None and value != "":
        # Which call form applies is a property of the validator, not something to discover
        # from a TypeError: that also catches a TypeError raised BY the validator and then
        # silently re-runs it without context. Same shape as FormProcessor.
        if context is not None and validator_accepts_context(type(editable.validator)):
            errors.extend(cast("ContextAwareEditableValidator", editable.validator).validate(value, context))
        else:
            errors.extend(editable.validator.validate(value))

    return errors


def validate_fields(field_map: dict[str, Any], editables: dict[str, Editable]) -> dict[str, list[str]]:
    """The errors per field name; a field without errors is left out.

    A required editable missing from ``field_map`` is checked too.
    """
    errors: dict[str, list[str]] = {}
    for field_name, editable in editables.items():
        field_errors = validate_field(editable, field_map.get(field_name))
        if field_errors:
            errors[field_name] = field_errors
    return errors


def convert_fields(
    field_map: dict[str, Any],
    editables: dict[str, Editable],
    context_data: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Apply ``converter.write()`` to each value, in a new dict.

    A field without a converter, or without an editable, passes through unchanged.
    """
    result: dict[str, Any] = {}
    for field_name, value in field_map.items():
        editable = editables.get(field_name)
        if editable and editable.converter and value is not None:
            result[field_name] = editable.converter.write(value, context_data=context_data)
        else:
            result[field_name] = value
    return result


async def enforce_rules(
    data: dict[str, Any],
    enforcers: list[EditableEnforcer],
    context: dict[str, Any] | None = None,
) -> list[str]:
    """Run every enforcer against the full *data*, and collect the violations they raise."""
    errors: list[str] = []
    ctx = context or {}
    for enforcer in enforcers:
        try:
            await enforcer.enforce(data, ctx)
        except ValueError as e:
            errors.append(str(e))
    return errors


def build_submission(values: dict[str, Any], editables: dict[str, Editable]) -> dict[str, Any]:
    """A project-shaped submission from a flat field map, each value at its ``yaml_path``.

    What an API body carries becomes exactly what a form posts, so both reach
    :func:`apply_edit` in one shape. A value None is left out: absent is unchanged, and
    ``CLEARED_FIELD`` is how an entrance says "the user emptied this".
    """
    submission: dict[str, Any] = {}
    for field_name, value in values.items():
        editable = editables.get(field_name)
        if editable is None or value is None:
            continue
        smart_set_value(submission, editable.yaml_path, value)
    return submission


def guard_immutable_paths(write_paths: list[str]) -> None:
    """Refuse the save when a flow declares a field no entrance may write.

    ``name`` is the on-disk filename and ``clusters`` is not editable yet. A flow declaring
    either is a bug in the flow, not something a caller did, so fail loud rather than
    silently dropping the value.
    """
    offending = sorted({path for path in write_paths if path.split("/")[0].split("[")[0] in IMMUTABLE_PROJECT_FIELDS})
    if offending:
        raise ImmutableFlowError(f"Flow declares immutable project fields: {', '.join(offending)}")


def guard_target_still_points_at_the_same_item(
    existing_data: dict[str, Any],
    shown_lists: dict[str, Any] | None,
    target: FlowTarget | None,
) -> None:
    """Refuse the save when the flow's INDEX now names a different item.

    An indexed flow writes to ``deployments[3]``: the index is fixed when the dialog opens,
    and the save merges into the project as it is read from git at that moment. Those are two
    moments, and between them the list can change, since a project whose deployments are per
    pull request has items appearing and disappearing without anyone pressing anything. One
    removal earlier in the list shifts every index behind it, and the write then lands on the
    neighbour: the deployment you were not editing gets your setting, silently.

    So the name the entrance showed is checked against the name that now sits at that
    index. A mismatch is a refusal with the reason, not a write; reopening the dialog
    rebuilds the flow on the current list.

    Best effort by design: the check is skipped when the entrance does not carry the item (an
    add flow, or a list an editable fully owns) and when either side has no name. Not knowing
    is a reason to stay out of the way, not to guess: the point is to catch the shift, not to
    invent one.
    """
    if target is None or target.is_new:
        return
    stored = existing_data.get(target.list_key)
    shown = (shown_lists or {}).get(target.list_key)
    if not isinstance(stored, list) or not isinstance(shown, list):
        return
    if target.index >= len(shown):
        return

    expected = shown[target.index].get("name") if isinstance(shown[target.index], dict) else None
    actual = (
        stored[target.index].get("name")
        if target.index < len(stored) and isinstance(stored[target.index], dict)
        else None
    )
    if not expected or expected == actual:
        return

    logger.warning(
        "Edit target shifted: %s[%d] was %r and is now %r; refusing the write",
        target.list_key,
        target.index,
        expected,
        actual,
    )
    raise ProjectIntegrityError(
        f"'{expected}' staat niet meer op dezelfde plek in de lijst"
        f"{f' (daar staat nu {actual!r})' if actual else ''}: er is iets aan dit project gewijzigd terwijl je "
        f"aan het bewerken was. Sluit dit scherm en open het opnieuw, dan werk je weer op de huidige lijst."
    )


def apply_list_item_merge(
    existing_data: dict[str, Any],
    merged_data: dict[str, Any],
    target: FlowTarget,
) -> None:
    """Merge the single list item *target* names into the existing project data.

    An add appends the new item; an edit updates the item at the given index in place, keeping
    the fields the form did not touch (a readonly ``name``).

    A plain ``dict.update`` cannot express a deleted key, so a field the user cleared, and
    which is therefore dropped from *item_data*, would be resurrected from the existing item.
    *item_data* carries a ``CLEARED_FIELD`` tombstone for such a field, and the tombstoned
    keys are dropped after the merge.
    """
    idx = target.index
    source_list = merged_data.get(target.list_key)
    if not isinstance(source_list, list) or idx >= len(source_list):
        return

    item_data = copy.deepcopy(source_list[idx])
    existing_list = existing_data.setdefault(target.list_key, [])

    if target.is_new:
        _strip_cleared_fields(item_data)
        existing_list.append(item_data)
    elif idx < len(existing_list) and isinstance(existing_list[idx], dict):
        existing_list[idx].update(item_data)
        _strip_cleared_fields(existing_list[idx])
    elif idx < len(existing_list):
        _strip_cleared_fields(item_data)
        existing_list[idx] = item_data


def _system_fields_for_new_deployment(existing_data: dict[str, Any], project_name: str) -> None:
    """Fill in the fields a new deployment needs but no form collects.

    Copies cluster/repository from an existing deployment, falls back to the project's
    own declaration, and defaults the namespace to the project name.

    That fallback is for the FIRST deployment of a project: copying from a sibling only works
    from the second one on, and a project created through the API has no deployments at all.
    Without it the deployment added to such a project carries neither cluster nor repository,
    which surfaces much later as "Repository configuration not found: None" when the project
    is processed, nowhere near the save that caused it.

    Only when the project leaves no choice. With several repositories or clusters,
    picking one here would be a guess; validation refuses the file instead, and that
    says more than an arbitrary pick.
    """
    deployments = existing_data.get("deployments", [])
    if not deployments or not isinstance(deployments[-1], dict):
        return
    new_dep = deployments[-1]
    existing_dep = next((d for d in deployments[:-1] if isinstance(d, dict)), None)
    new_dep.setdefault("namespace", project_name)

    for field_name in ("cluster", "repository"):
        if field_name in new_dep:
            continue
        if existing_dep and field_name in existing_dep:
            new_dep[field_name] = existing_dep[field_name]
            continue
        fallback = _only_project_choice(existing_data, field_name)
        if fallback is not None:
            new_dep[field_name] = fallback


def _only_project_choice(project_data: dict[str, Any], field_name: str) -> Any | None:  # noqa: ANN401  # a project-file value
    """The project's single cluster or repository, or None when it is not a single one.

    ``clusters`` is a list of names; ``repositories`` a list of blocks with a ``name``.
    """
    key = "clusters" if field_name == "cluster" else "repositories"
    entries = project_data.get(key) or []
    if len(entries) != 1:
        return None
    entry = entries[0]
    return entry.get("name") if isinstance(entry, dict) else entry


def system_hook_editables(all_editables: Sequence[Editable]) -> list[Editable]:
    """The three system hooks every change runs, as editables.

    They are editables so ``run_hooks`` can treat them like any other: strip transients,
    resolve files staged this session into the encrypted catalog (the project AGE key is
    present by now), and re-attach the attachment content the session stripped.
    """
    return [
        Editable(yaml_path="_system/resolve-attachments", hooks={FormState.PRE_SAVE: ResolveAttachmentsHook()}),
        Editable(
            yaml_path="_system/preserve-attachment-content",
            hooks={FormState.PRE_SAVE: PreserveAttachmentContentHook()},
        ),
        Editable(yaml_path="_system/strip-transients", hooks={FormState.PRE_SAVE: StripTransientsHook(all_editables)}),
    ]


def _component_resources(existing_data: dict[str, Any], target: FlowTarget | None) -> dict[str, str] | None:
    """The stored resource values of the component this flow edits, or None.

    None means "this flow is not a component edit", a new component included: it has no
    stored values to compare against and no override to clear.
    """
    if target is None or target.is_new or target.list_key != "components":
        return None
    components = existing_data.get("components") or []
    if not 0 <= target.index < len(components):
        return None
    return _parse_resources_block_partial(components[target.index].get("resources"))


def _record_user_resource_intent(
    existing_data: dict[str, Any],
    target: FlowTarget | None,
    resources_before: dict[str, str] | None,
) -> None:
    """Put a resource change from the component modal through the shared user-intent path.

    The merge above already wrote the new values into the catalog component, which is half the
    job: manifest generation merges the deployment-level override on top of the catalog, so a
    value the tuner once wrote there keeps winning and the edit is a silent no-op. The shared
    path clears exactly the edited fields from those overrides and records what the user set,
    so the tuner leaves those fields alone.

    *resources_before* is what makes the diff possible: the modal posts all four resource
    fields on every save, so without it every component edit would pin all four.
    """
    if resources_before is None or target is None:
        return
    components = existing_data.get("components") or []
    if not 0 <= target.index < len(components):
        return
    component = components[target.index]
    name = component.get("name")
    if not name:
        return
    ProjectFileHandler().apply_user_resource_intent(
        existing_data,
        name,
        _parse_resources_block_partial(component.get("resources")),
        origin="portal",
        previous=resources_before,
    )


def _apply_component_removals(existing_data: dict[str, Any], names_before: list[str]) -> None:
    """Also remove the references to every component this save took out of the list.

    The merge only takes the DEFINITION out of ``components``, and a deployment that still
    names the component makes the file invalid. The same function as the API delete route, so
    there is one rule for "a component goes away".

    ``confirm_in_use=True``, like the delete button in the portal: taking the item out of the
    list is the confirmation. A component with a web address built around it is refused here
    too, with the same explanation.
    """
    remaining = set(selectable_names(existing_data, COMPONENTS_SELECTABLE))
    for name in names_before:
        if name in remaining:
            continue
        try:
            remove_component(existing_data, name, confirm_in_use=True)
        except ComponentInUseError as e:
            raise ProjectIntegrityError(str(e)) from e


def apply_dependent_generators(editables: Sequence[EditableNode], yaml_data: dict[str, Any]) -> None:
    """Run the generators of editables that have both ``depends_on`` and a generator.

    These are computed fields derived from another field (the issuer from the base domain).
    Mutates *yaml_data* in place; an empty value with ``remove_when_none`` removes the key.
    """
    for editable in walk_editables(editables):
        if not editable.generator or not editable.depends_on:
            continue
        value = editable.generator.generate(yaml_data)
        if value_is_empty(value) and editable.remove_when_none:
            smart_delete_value(yaml_data, editable.yaml_path)
        elif value is not None:
            smart_set_value(yaml_data, editable.yaml_path, value)


async def apply_edit(
    existing_data: dict[str, Any],
    submitted: dict[str, Any],
    *,
    flow: EditFlow,
    context: EditContext,
) -> dict[str, Any]:
    """Merge one entrance's submission into *existing_data* and return the result.

    *submitted* is shaped like a project file and carries the fields this request changes,
    with ``CLEARED_FIELD`` where the caller emptied one. What it does not carry is unchanged,
    and what *flow* does not declare is never written.
    """
    # The restore below pairs the two structures key by key, so both sides have to spell a
    # service entry the same way. The editables write the legacy name-as-key shape
    # ({keycloak: {config: ...}}) while the stored project carries the uniform record
    # ({name: keycloak, config: ...}); walked against each other nothing under a service
    # config lines up, and every redacted secret there is dropped instead of restored, the
    # realm admin password among them. The same idempotent normalizer that runs at the end of
    # this function puts both sides in one shape first.
    normalize_service_entries(submitted)

    # Put back the encrypted values the entrance was not allowed to carry, from the project as
    # just read from git. The write-path merge below already leaves them alone (nothing names
    # them, so nothing writes them), but the new-list-item branch right after this appends an
    # item *whole*, outside that discipline. Restoring here means a redaction placeholder
    # cannot reach the project file by any route.
    submitted = restore_redacted_secrets(submitted, existing_data)

    # Platform-managed fields are not an entrance's to set, whichever entrance it is.
    ServiceAdapter.enforce_platform_managed_fields(submitted, existing_data)

    # The same for the member list: the team form renders only a person's address and roles
    # while owning the path ``users`` as a whole. Without this step, editing the Team block
    # throws away every API token and every service account of the project. An entrance that
    # does not own the member list does not write it; one that does owns the roles too, and
    # the requirement that an admin is left.
    guard_member_list(submitted, existing_data, owns_users=flow.owns_users)
    if not flow.writes_hidden_members:
        restore_hidden_members(submitted, existing_data)

    # A new list item has no stored version to protect, so it is appended whole: the empty
    # slot the entrance was seeded with carries fields no form collects (the cluster of a new
    # deployment) and they must come along.
    target = flow.target
    guard_target_still_points_at_the_same_item(existing_data, context.shown_lists, target)

    # The resource values of the component being edited, as they are BEFORE this merge. The
    # merge below writes the new ones straight into the catalog, so this is the only moment
    # the previous values still exist, and without them there is no way to see which fields
    # the user actually moved: the modal posts all four on every save.
    resources_before = _component_resources(existing_data, target)

    if target is not None and target.is_new:
        apply_list_item_merge(existing_data, submitted, target)
        submitted.pop(target.list_key, None)

        if target.list_key == "deployments":
            _system_fields_for_new_deployment(existing_data, context.project_name)

    # An entrance opened on a selection carried only those items. They go back between the
    # items it did not show, so the write below writes the whole list and not just the shown
    # part.
    if flow.selectable is not None and context.selection:
        splice_selection(existing_data, submitted, flow.selectable, context.selection)

    components_before = selectable_names(existing_data, COMPONENTS_SELECTABLE)

    # Everything else: write only what this flow's editables declare. What no editable names
    # is not written, and therefore needs no saving from being overwritten either.
    write_paths = flow.write_paths
    guard_immutable_paths(write_paths)
    existing_data = apply_write_paths(existing_data, submitted, write_paths)

    # Drop tombstones before anything downstream reads the data: a PRE_SAVE hook seeing the
    # marker sitting in a field would take it for a value.
    _strip_cleared_fields(existing_data)

    _apply_component_removals(existing_data, components_before)

    for step in flow.post_merge:
        step(existing_data, submitted)

    apply_dependent_generators(flow.editables, existing_data)

    # PRE_SAVE hooks: run while transients are still available so that hooks such as
    # SubdomainRequestHook can read ``_request-subdomain`` and append the corresponding entry
    # to ``domains.allowed-subdomains``.
    all_editables = list(walk_editables(flow.editables))
    hook_context = {
        "project_name": context.project_name,
        "resolvers": build_resolver_map(all_editables),
        "staged_attachments": context.staged_attachments,
        "original_attachment_content": context.original_attachment_content,
    }
    await run_hooks(
        FormState.PRE_SAVE,
        [*flow.editables, *system_hook_editables(all_editables)],
        existing_data,
        hook_context,
    )

    # Defensive: a transient the PRE_SAVE chain did not strip must still not be saved.
    strip_transients(existing_data, flow.editables)

    # The editables write service config in the legacy name-as-key shape
    # ({cross-domain-access: {config: ...}}), which the schema's component and deployment
    # service envelopes reject.
    normalize_service_entries(existing_data)

    # Ensure AGE-encrypted multiline values use literal block scalars
    apply_literal_scalars(existing_data)

    # Defensive: drop any CLEARED_FIELD tombstones that survived the merges above, so they
    # never reach the saved project file.
    _strip_cleared_fields(existing_data)

    _record_user_resource_intent(existing_data, target, resources_before)

    return existing_data
