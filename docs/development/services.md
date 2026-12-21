# The service system

A **service** is a user-facing building block a project switches on in its project file:
`keycloak`, `postgresql-database`, `publish-on-web`, `persistent-storage`, ... Each one is
a self-contained package that declares everything about itself. Generic code iterates the
registry; it never branches per service.

All paths below are relative to `operations-manager/python/`.

## Service, manager, connector

Three layers, and mixing them up is the most common mistake.

| Layer | Where | Owns | May import |
|---|---|---|---|
| **Service** | `opi/services/catalog/<name>/` | The declaration: config shape, form fields, what to provision, what to add to manifests, what needs approval | Nothing heavy. No managers, no forms at module scope |
| **Manager** | `opi/manager/*.py` | Orchestration of one subsystem: create a realm and its clients, provision a database plus users and grants | Connectors, other managers |
| **Connector** | `opi/connectors/*.py` | The only place that talks to the outside world: kubectl, git, HTTP APIs, psql, subprocess | External libraries |

Two rules follow from this:

- **A service never imports a manager.** It receives the managers it needs on the context
  object (`ctx.keycloak_manager`, `ctx.get_manager("postgres")`). That keeps the catalog
  dependency-light and free of import cycles, which matters because the forms layer imports
  the catalog and the catalog would otherwise import the forms layer back.
- **A service never calls an external system directly.** No `subprocess`, no `httpx`, no
  `kubectl`. It delegates to a manager, which delegates to a connector.

A service is a *configuration-as-code unit*. A connector is *how OPI talks to a system*.
Redis the service and Redis the connector are different things and live in different layers.

## What a service package looks like

```
opi/services/catalog/keycloak/
├── __init__.py            the Service subclass: its ServiceDefinition, all hooks and declarations
├── config_model.py        Pydantic model for its config block
├── editables.py           Editable definitions (yaml paths, validators, converters)
├── variables.py           the env variables it hands to a deployment
├── visualizers.py         EditableVisualizer definitions (widgets, labels, help texts)
├── help.md                the long explanation behind the question mark (markdown)
├── images.yaml            the container images this service deploys, one per line
├── section-detail.html.j2 its block on the project page
└── keycloak.v1.0.json     generated JSON-schema fragment, committed and drift-locked
```

Everything a service *is* lives here (RC-36): its metadata, its variables and its
explanation used to sit in shared files, so taking a service over meant editing three of
them. `tests/test_service_package_is_self_contained.py` fails if any of it creeps back
out. The measure is literal: copy the directory, rename it, and it works.

Only `__init__.py` is required. A behaviour-only service is a few lines
(`opi/services/catalog/redis/__init__.py`); keycloak and namespace-postgres use every file.
A service that deploys a container image of its own declares it in `images.yaml`, a flat
map of a short name to a full reference:

```yaml
oauth2-proxy: quay.io/oauth2-proxy/oauth2-proxy:v7.15.6
```

That file is the ONE place the version lives. A manifest template reads it through the
Jinja global `{{ image('oauth2-proxy') }}`, Python through `platform_image()`
(`opi/core/platform_images.py`), and a setting that an overlay must be able to override
takes its default from it (`OPENBAO_IMAGE` and friends in `opi/core/config.py`). A literal
reference anywhere else is invisible to Renovate, and `TestPlatformImages` in
`tests/test_image_layer_guard.py` refuses one. Images the platform deploys outside a
service (the backup chain, the database console) sit in `catalog/platform/images.yaml`.
So do the CNPG images an own database cluster runs per major (`postgres-17`, `postgres-18`):
`postgres_image_for_version` reads the tag from there. See `features/renovate.md`.

Shared building blocks live in `catalog/shared/` (e.g. `storage.py` for the config shape of
the two storage services, and `storage_service.py` for the hooks that carry their size rule:
a mixin both services bring in, like `BackupsPageMixin`).

`editables.py` and `visualizers.py` are the service's user interface. A package without them
has no wizard screens, which is fine for a service the platform switches on itself and wrong
for one a user is supposed to configure. See "Forms and wizard screens".

## Identity and registration

Adding a service touches exactly three places:

1. `opi/services/services_enums.py` - a `ServiceType` member. This is the typed identity,
   used with Pyright coverage across the codebase.
2. `catalog/<name>/__init__.py` - a `ServiceDefinition` as the class attribute
   `definition`: display name, description, icon, colour, the variables it exposes
   to an app, and optionally `requires`, `backup_label`, `cleanup_strategy`. This is what the
   `/services` page renders. `ServiceAdapter.SERVICE_DEFINITIONS` is assembled from what the
   services declare, in `ServiceType` order; there is no shared list to add to. A subclass
   that sets `service_type` without a `definition` is refused at class-creation time.
3. `opi/services/registry.py` - one line in `SERVICES`.

`tests/test_service_providers.py` fails CI if a `ServiceType` has no entry, so you cannot
forget step 3. Why the enum is hand-maintained rather than auto-discovered is argued in
`features/service-provider-registry.md`.

**Registration alone yields no UI.** Steps 1-3 make a service *exist* and be dispatchable;
they do not put it on any screen. A user-selectable service must NOT set `hidden=True` on its
`ServiceDefinition` -- `hidden` drops the service card from the wizard's services step, so the
service is fully wired yet invisible and unselectable. That is the intended state for
internal, always-on or namespace-variant services (`platform`, `namespace-redis`), and it is
exactly what once left `sleep-mode` working end to end while never appearing in the wizard.
If your service is meant to be chosen by a user, leave `hidden` off and give it its form
section (below).

## Reading a service entry from a project file

The `services:` list is a *selection set keyed by service name*, and an entry has three
historical forms:

```yaml
services:
  - publish-on-web                      # bare string
  - name: keycloak                      # uniform record (project level)
    config: {...}
  - attachments:                        # legacy single-key dict
      data: [...]
```

Component and deployment references use `reference:` instead of `name:`.

**Always resolve the identity with `service_entry_name(entry)`** (`opi/services/services.py`),
never by reading the dict's keys. A record's raw keys are `name` and `config`, so key-reading
code silently drops every service that carries config. That exact bug has appeared in the
wizard merge, the component services picker and the approval lookup. Siblings:
`service_entry_config(entry)` and `service_entry_schema_version(entry)`.

For paths into a service's config use `smart_get_value` / `smart_set_value`
(`opi/forms/editables/service_path.py`); they navigate the mixed list correctly.

## Config

`config_model` is a Pydantic model and doubles as the guardrail and the schema source.

- `config_schema_version` is a quoted `major.minor` string, stored next to `config` in the
  file. MINOR counts up as a whole number, so the version after `1.9` is `1.10`, and every
  comparison runs through `SchemaVersion` (`opi/services/project_schema.py`): as text or as a
  float `1.10` would land before `1.9`.
- `migrate_config(config, from_version)` is forward-only: an old file is migrated to the
  current version before validation, because ZAD only ever reads a possibly-old file and
  writes the current one. Declare the steps in `config_migration_steps`, in order, each
  stamped with the version it brings the config TO; the base class applies the ones the
  stored version has not had yet and `__init_subclass__` rejects a wrong order.
- The global `opi/schemas/project_v2.json` validates only the entry envelope
  (`{name|reference, schema-version?, config?}`). Per-service config is validated against the
  model, and the committed fragment `catalog/<name>/<name>.v<version>.json` is drift-locked by
  `tests/test_service_config_schema.py`. Regenerate with
  `uv run python -m opi.services.config_schema`.
- Managers validate through `provider.validate_config(...)`, not raw `dict.get()`.

### Three kinds of config: define, use, bind

"Service config" is one word for three different things, and until RC-38 nothing said
which one a layer meant. `ConfigRole` (`catalog/base.py`) names them, and a service
answers per layer through `config_roles(layer)`:

| Role | Means | Where it lives |
|---|---|---|
| `DEFINE` | put something into the project that nothing uses yet | under `data` on the project-level service entry |
| `USE` | this component/deployment uses this service, this thing | under `config` |
| `BIND` | *how* the used thing reaches the workload | under `config`, next to the use |

For nearly the whole catalog the answer is `USE` at every layer it carries config on, and
that is the default -- there is nothing to define, and the binding is implied by the
service itself. Attachments is the first service where the three come apart: it defines a
catalog at project level, and a component both uses one (`reference`) and binds it
(`provide-as` / `path` / `env-name`).

A DEFINE layer needs a model of its own, because a definition is not a config block:
`data_model_for(layer)` returns it, and `validate_service_configs` walks the `data` block
through it. That walk is why the attachments catalog is validated at all -- it sat under
`data`, the config walk only looked at `config`, and the shape was guarded by nothing.

The roles also answer whether a layer deserves an endpoint. "Config on a layer, so an
endpoint" is the right direction but not a law: check per service that the endpoint would
mean something. Attachments has no project-level *config* route (there is no config block
there) and instead declares an upload action for its DEFINE side.

`tests/test_service_config_roles.py` holds every service to naming a role for each layer
it carries config on.

### Config layers

The same service can carry config at four levels, each with its own yaml-path shape.
Never hardcode those paths; build them with `config_path` (`catalog/base.py`):

```python
config_path(ConfigLayer.PROJECT,   ServiceType.KEYCLOAK, "config", "template")
# services/keycloak/config/template

config_path(ConfigLayer.COMPONENT, ServiceType.PUBLISH_ON_WEB, "config", "tls")
# components[*]/services{publish-on-web}/config/tls
```

| Layer | Shape | Typical use |
|---|---|---|
| `PROJECT` | `services/<svc>` | The service definition and its project-wide settings |
| `COMPONENT` | `components[*]/services{<svc>}` | Per-component settings (TLS mode, scrape port, storage mounts) |
| `DEPLOYMENT` | `deployments[*]/services{<svc>}` | Per-deployment state, usually OPI-managed |
| `DEPLOYMENT_COMPONENT` | `deployments[*]/components[*]/services{<svc>}` | Per-deployment override of a component setting |

### Selection is not a config layer

`ServiceDefinition.selectable_per_component` and `ConfigLayer` look like the same question
and are not:

| | Answers | Read it for |
|---|---|---|
| `selectable_per_component` | Does an individual component switch this service on and off for itself, or does the project's own choice settle it | Selection: the per-component services checkbox group, and where the manifest contribution reads its selection |
| `config_layers()` | At which levels of the project file this service carries settings | Configuration: which screen a setting is edited on |

They genuinely disagree, so neither is a stand-in for the other. keycloak is ticked per
component (each component decides whether it sits behind login) while its configuration is
one realm for the whole project, so its config lives at `ConfigLayer.PROJECT` and nowhere
else. The field was called `scope` until RC-33, which read like an answer to "where do I
configure this" -- and the project-details card rendered it as literally "Component scope",
which is how a user came to expect a keycloak settings screen per component.

It is a *default*, `True`, and the exceptions declare themselves (RC-213). `False` means
the service decides for itself where it works, the way sleep-mode picks its deployments
with `match:`. Which services declare it and why, and what its required predecessor
`binding` drifted into, is `features/dienst-per-component-aanvinken.md`.

**Anything that tells a user where to configure something reads the layers**, via
`service.config_layers()` / `service.config_form_section(layer)`, never the selection.
`opi/services/config_location.py` holds the derived, user-facing phrasing
(`project_step_config_hint`, `selection_labels`); `tests/test_service_config_location.py`
locks which of the two is the source of truth, with keycloak as the counterexample.

### The two declarations that take the checkbox away

Two different facts both remove a service's checkbox from the per-component picker, and
they must not be folded together:

| declaration | means | example |
|---|---|---|
| `component_selection_follows_config` | there IS a per-component choice, but it lives in the service's own config field with its "none" option | image-registries |
| `selectable_per_component = False` | there is no per-component choice; the service decides for itself where it works | sleep-mode |

Their consequences elsewhere differ, which is why they stay apart. The first also drives
the emptying (`_prune_service_map_entry`, `ServiceAdapter.remove_service_config`) and the
skip in `_strip_removed_services_from_components`; the second decides where the manifest
contribution reads its selection. The picker asks one derived question,
`offers_component_checkbox(service)` (`catalog/base.py`), so there is one place where the
two meet. `tests/test_dienst_kiest_zijn_componentvinkje.py` holds the catalogue to it:
`selectable_per_component = False` means no config on the component layers, and a service
that carries such config keeps the default. image-registries does, and loses its checkbox
to the other declaration.

A third, separate fact is `shared_per_deployment`: one provision serves a whole deployment.
It says nothing about who ticks the service, and a service can carry both
(`features/dienst-per-component-aanvinken.md`).

That module is also the answer to a service that carries no project-level config at all.
The project-wide services step can only show sections for `ConfigLayer.PROJECT`, so ticking
a component-only service there used to produce nothing and explain nothing. The card now
carries one derived line ("Geen projectbrede instellingen; u stelt deze dienst per
component, bij Componenten in."). A new service needs no template change to get it: the
sentence is built from the layers the service declares.

### How far may a project go: the declared latitude

A bound on a user-settable field belongs to the *service*, not to whoever writes the
project file. `config_settings()` is where a service says it, per field: the minimum, the
maximum (or the allowed set), the default, and the layers a project may set it on.

```python
def config_settings(self):
    return (
        IntegerSetting(path="connection-limit", layers=(ConfigLayer.PROJECT, ConfigLayer.DEPLOYMENT),
                       default=20, minimum=1, maximum=500, label="Connectielimiet"),
        QuantitySetting(path="storage", layers=(ConfigLayer.PROJECT,), default="1Gi",
                        minimum="1Gi", maximum="100Gi", kind=QuantityKind.MEMORY,
                        grow_only=True, label="Opslag"),
    )
```

Three consumers read that one declaration, which is the whole reason it exists: the merge
across layers (`resolve_setting`, "more specific wins" -- deployment over project over the
service default), the project-file validation (`project_validation`, so the wizard, the
API and a hand-edited file are judged alike), and the wizard field
(`setting_field(...)`, which takes its yaml path, its input check, its help text and its
prefill from here). A bound restated as `le=100` next to it is a second rule that drifts.

Three kinds and no fourth: `IntegerSetting`, `QuantitySetting` (parsed and compared as a
number -- `1Gi` is larger than `512Mi`, `2` larger than `100m`) and `ChoiceSetting`.
`grow_only=True` marks a field that can only move up; that is a rule about a *change*, so
it runs where both versions are in hand (`ProjectStore` hands the previous one to
`validate_project_structure`). Both versions are read the same way -- the value if it is
there, the service default if it is not -- so leaving the field, or the whole config block,
out is the same reduction as writing a smaller number.

A `grow_only` field may name **exactly one layer**, and any other declaration is refused
at import time. The change is compared per config block, while the effective value comes
from the most specific layer that says something: spread the same field over two layers
and a reduction can be written on the layer that wins without any block getting smaller.
One layer makes "this block did not shrink" and "this value did not shrink" the same
sentence. Which layer it is does not matter.

That pairing is per *place*, and a place goes finer than a layer: where a service keeps a
record per mount (the storage services, on the deployment-component layer), each mount is
its own effective value, so the walk names the mount in the location. Give a place more
than one block of the same service without saying which is which and the comparison runs
between unrelated values.

What a service does not declare is not settable, and a layer it does not name is refused.
A service that declares nothing behaves exactly as before; `postgresql-database`
(`connection_limit.py`) is the working example.
See `features/speelruimte-van-een-dienst.md`.

## Forms and wizard screens

**Registering a service gives it no UI at all.** The enum, the `ServiceDefinition` and the
registry line make it exist, provision, and contribute manifests. They do not put a checkbox
in the wizard and they do not create a single input field. Every screen is something you
declare on the service, and for the project level you also wire it into the forms layer by
hand. Skipping this is the most common way a new service lands "finished" but unreachable
for a user: sleep-mode shipped that way, fully working, with no wizard presence whatsoever.

A service therefore has two independent UI questions, and you must answer both.

**One path for the form and the API.** Whatever a user can configure, the form and the REST
API reach through the *same* declarations: the editables define the yaml path and the
validators, the `config_model` defines the shape, and `validate_service_configs` is the one
gate both go through. So: no endpoint written by hand for a service that has a config model,
no validator that only the form runs, no second place where a value is normalised, and no
field the API accepts that the form silently drops. Where the two genuinely differ, that
difference is declared and lives with the service (`api_actions()`, see "When editables are
not enough"), never improvised on one side. The two failure modes this rules out are a form
that writes a shape the API rejects, and an API that writes a shape the form cannot show.
Start from the editables; the rest follows from them.

### 1. Does the user pick the service? The selection card

The services step renders one card per service (`SERVICES_EDITABLE` in
`forms/editables/fields/services.py`, the `SERVICE_CARDS` visualizer in
`forms/visualizers/fields/services.py`). Its options come from `ServiceOptionsProvider`
(`forms/visualizers/providers.py:83`), which iterates `ServiceType` and **skips every
definition with `hidden=True`** (`providers.py:116`). So:

- `hidden=False` (the default): the service appears as a card in the create wizard
  (`SERVICES_SECTION`) and in the detail-page modal `modal-edit-services`
  (`SERVICES_EDIT_SECTION`). A user can switch it on and off.
- `hidden=True`: no card anywhere. The service can only be switched on by editing the project
  file, by an API call, or by a cluster-wide default the service owns itself.

`hidden=True` is a legitimate choice (`namespace-postgresql-database` and `namespace-redis`
are variants picked by policy), but it is a *decision*, not a default you inherit. If a user
is supposed to enable your service, `hidden` must stay `False` and you owe the user a
configuration screen as well.

The card itself is rendered by the `service_block` macro in
`opi/templates_lotc/widgets/_macros.html.j2` - icon, name, description and help button - and the
services overview page (`services-overview.html.j2`) renders the same macro, so both places
show the same thing. Do not build a second service block; `tests/test_service_help.py`
fails if either template starts rendering its own.

Every definition carries a `help_template`: `"<package>/help.md"`, the markdown file in
the service's own package with the long explanation shown when the user clicks the question
mark. It is markdown, and it is the ONE source: the portal renders it into components
and `GET /api/v2/services/{name}` returns it as-is in `explanation`, so an API client and a
user read the same text (RC-59; `opi/services/help_text.py`). Do not add a `help.html.j2`
next to it. (`opi/templates_lotc/help/` still holds the few explanations that belong to no single
service, such as the container-image note; those are still Jinja templates.) The one-line `description` is
too short to choose on, so the long text is where a user actually decides. The same test
fails when a service has no `help_template` or points at a file that does not exist - both of
which fail silently in the UI (no button, or an error inside the modal).

Component-level selection is a second, separate list: the per-component `services` checkbox
group uses `FilteredServiceOptionsProvider`, which shows only services the *project* already
selected. A component-scoped service that is not selected at project level can never be
ticked on a component.

### 2. Where does its config live? One mechanism per layer

The four `ConfigLayer`s are not interchangeable, and only one of them is wired end to end
for you. Pick the layer from where the value belongs, then implement that row:

| Layer | Where the user sees it | What you implement | Wiring you must still do by hand |
|---|---|---|---|
| `PROJECT` | Its own wizard step / modal, shown when the service is selected | `config_editables(PROJECT)`, `config_form_section(PROJECT)`, `config_section_id`, optionally `modal_flow_id` | Register the section and add it to the flows, see below |
| `COMPONENT` | A fieldset inside the per-component form | `config_editables(COMPONENT)`, `config_component_visualizers()`, `config_component_layout()`, `config_component_order` | **None.** The registry collects it automatically |
| `DEPLOYMENT` | A fieldset in **Deployment bewerken**, or a per-deployment modal behind a button on the deployment card | A field or two in the form the user is already in: `config_editables(DEPLOYMENT)`, `config_deployment_visualizers()`, `config_deployment_layout()` (RC-629, high-availability). A block of its own: also `config_form_section(DEPLOYMENT)`, a `deployment_form_section(index)` and an `actions_provider` button built with `deployment_modal_action` | **None** for the fieldset, the registry collects it like the component layer. For a modal: an `IndexedFlow` in `flows.py` (cross-domain-access and postgresql-database are the examples). Deployment-level config is often OPI-managed state; exempt such a layer with `form_exempt_layers` |
| `DEPLOYMENT_COMPONENT` | A fieldset inside the per-deployment component form | `config_editables(DEPLOYMENT_COMPONENT)`, `config_deployment_component_visualizers()`, `config_deployment_component_layout()` | **None.** The registry collects it, like the component layer (RC-25) |

**De config-route van de API is er voor drie lagen, en de vierde is opt-in.** Project,
component en deployment krijgen hun `PUT`/`DELETE`/`PATCH` automatisch zodra je een
configmodel op die laag hebt (`_CONFIG_WRITE_LAYERS` in `opi/api/v2/router.py`). Voor
`DEPLOYMENT_COMPONENT` moet je erom vragen, met
`config_api_write_layers = frozenset({ConfigLayer.DEPLOYMENT_COMPONENT})` op je dienst: wat
daar staat is meestal toestand die OPI zelf schrijft, en `user-env-vars` mag alleen via het
step-up-venster (RC-388). Het pad is
`/config/deployment/{deployment_name}/component/{component_name}`.

Is wat een client daar schrijft niet de opgeslagen vorm, geef dan een eigen body-model terug
uit `config_api_body_model(layer)`. De opslagdiensten doen dat: hun records op die laag dragen
ook de PVC-generatie en het goedkeuringsblok, en een client zet alleen de grootte. Een regel
die het model niet uit de body alleen kan beoordelen hoort in `validate_config_write(write)`;
die meldingen worden een 422 voordat er iets in de wachtrij komt.

**Every layer you carry config on needs an answer to "where do I edit this".** That answer
is `config_form_section(layer)`, or an entry in `form_exempt_layers` naming the reason
there is no form (OPI-written state, API-only on purpose).
`tests/test_service_config_layers.py` fails if a layer has neither, in both directions --
an unanswered layer and a stale exemption for a layer that no longer carries config. Before
RC-25 half the catalog had config nobody could reach, which is what that test now prevents.

For the component, deployment and deployment-component layers you get the section for free:
the base class builds it from the visualizers and layout nodes you already declare, so it can
never show a different field set than the form does. Only the project layer needs a
hand-built section (and the flow wiring below), and so does a deployment-level service that
wants its own modal: it fills `config_form_section(DEPLOYMENT)` itself and contributes no
visualizers to the deployment-edit form.

`config_api_fields(layer)` is separate from all of this: it tells the API/YAML validator which
field names the layer accepts, so an error message can name them. Declare it per layer, even
when the layer has no form.

### A service that owns a plain project-file property

A SYSTEM service can own a *property of the component* rather than a block in a `services:`
list -- `user-env-vars` and `aliases` do (RC-25). Declare it with `owned_property`; then
`validate_service_configs` walks that property on every layer the service declares editables
for, and the generic config API generates no route for the service (there is no config block
for that endpoint to address). Everything else -- config model, schema fragment, editables,
form sections -- is identical to any other service. See
`features/system-services-with-a-ui.md`.

When that property is a key/value map the API should manage entry by entry, add
`owned_values_map = True`. That generates the `/values/...` routes, for the layers the
service already declares and no others. There is exactly one storage shape for such a map:
ONE AGE block whose plaintext is `KEY=value` lines, implemented once in
`opi/services/component_values.py`. `aliases` was stored per value until RC-106, which is
why this used to name a shape (`owned_values_storage = ValueStorage.PER_VALUE`); that enum
is gone, because a second shape only meant every reader needed a decrypt step of its own to
forget. See `features/component-values-api.md`.

Whether such a value comes back out of a read is the service's own call
(`owned_value_is_secret`), default yes, and **the request never gets a say in it**. There
is no flag, no query parameter and no per-value marking that lifts the mask on a
`user-env-vars` value: those values can hold secrets, and a read path is exactly as easy
to reach for an automated client that was talked into asking as it is for the project's
owner. Set and change, yes; read back, no. A per-value marking was built for this and
withdrawn by the owner, so if the idea comes up again, that is the answer and the reason.

`aliases` is the exception and stays it, because its values are not secrets: an alias
value is a reference to a platform variable, the reference IS the coupling, and masking it
hides the only thing the reader asked about. Do not "make the two consistent" by opening
up the env-var side. The reasoning lives at `Service.owned_value_is_secret` and at
`_make_values_read_endpoint`, the two places someone would go to undo it.

### Project-level config: what "declarative" does and does not cover

The service builds the whole `FormSection` itself (auth-wall is the smallest complete
example, `catalog/authorization_wall/__init__.py:61`):

```python
class AuthorizationWallService(Service):
    config_section_id = "auth-wall-config"                  # names the section
    modal_flow_id = "modal-edit-auth-wall-config"           # names its modal flow

    def config_editables(self, layer: ConfigLayer):
        if layer is not ConfigLayer.PROJECT:
            return []
        from opi.services.catalog.authorization_wall.editables import AUTH_WALL_BANNER_EDITABLE
        return [AUTH_WALL_BANNER_EDITABLE]

    def config_form_section(self, layer: ConfigLayer):
        if layer is not ConfigLayer.PROJECT:
            return None
        ...
        return FormSection(
            section_id="auth-wall-config",
            title="Authorization wall configuratie",
            visible=self._config_selected,               # only when the service is selected
            post_save_action="process_project",
            editables=[AUTH_WALL_BANNER],                # visualizers, not editables
            layout=[config_path(ConfigLayer.PROJECT, self.service_type, "config", "banner")],
        )
```

Cache the built section on the instance: consumers compare section *identity*
(`EDIT_SECTIONS[...] is AUTH_WALL_CONFIG_SECTION`), so rebuilding it per call breaks them.

`config_section_id` and `modal_flow_id` are only *links*. The forms layer still has to be
told the object exists, in four places:

1. `forms/visualizers/wizard_sections.py`: re-export the section
   (`AUTH_WALL_CONFIG_SECTION = get_service(...).config_form_section(ConfigLayer.PROJECT)`)
   and add it to `_CONFIG_SECTIONS_BY_ID`. `SERVICE_CONFIG_SECTIONS` and `EDIT_SECTIONS`
   derive from there.
2. `forms/visualizers/flows.py`: add the section to `CREATE_FLOW` and `EDIT_FLOW` (a section
   with a `visible=` predicate is listed unconditionally and hides itself), and to
   `MODAL_EDIT_SERVICES_FLOW` so the detail-page "Services beheren" modal walks the user
   through the config right after switching the service on.
3. `forms/visualizers/flows.py`: if you declared `modal_flow_id`, add the matching
   `FormFlow` and its `FLOW_REGISTRY` entry, otherwise the per-service config button on the
   project page points at a flow that does not exist. `SERVICE_CONFIG_MODAL_FLOWS` is derived,
   the flow object is not.
4. `tests/golden/flow_registry.json`: regenerate, the added section and flow are locked
   (`UPDATE_GOLDEN=1 uv run pytest tests/test_flow_registry_snapshot.py -q`).

Yes, that is generic code you touch for a project-level screen. It is the one place the
declarative story is not finished; do not conclude from it that a component-level service
needs the same, and do not invent a new mechanism to avoid it.

### Component-level config: fully automatic

Declare the three hooks and you are done. metrics-scraper
(`catalog/metrics_scraper/__init__.py`) is the reference:

```python
def config_editables(self, layer):            # data: paths, converters, validators
    return [METRICS_PORT_EDITABLE, METRICS_PATH_EDITABLE] if layer is ConfigLayer.COMPONENT else []

def config_component_visualizers(self):       # presentation: widget, label, help text
    return [METRICS_PORT, METRICS_PATH]

def config_component_layout(self):            # placement inside the component form
    return [Fieldset(legend="...", depends_on="services",
                     show_when={"contains": svc}, children=[...])]
```

`registry.component_service_editables()` and `component_service_visualizers()` flatten these
across all services in `config_component_order`, and
`wizard_sections._service_component_layouts()` appends the layout nodes to the component
form. No section, no flow, no snapshot edit.

#### A field that belongs next to one of the form's own fields

Appending is the default and the right one for a fieldset of its own. A field that is ABOUT
one of the hand-authored fields belongs beside it, and for that the component form names a
place: `COMPONENT_IMAGE_SLOT` (`opi/forms/layout.py`), directly after `image`. A service
lands there by putting `slot=COMPONENT_IMAGE_SLOT` on its layout node; without a slot
nothing changes.

The form names the place, the service fills it, not the other way round. An anchor on the
node (`after="image"`) would let a service decide the order of a form it does not own, and
two services choosing the same anchor would fight over one spot. `image-registries` is the
first inhabitant.

#### A service whose config IS its selection

`component_selection_follows_config` (default False) says a component does not tick this
service separately: its own field, with an explicit "none" option, is the choice.
`image-registries` is the first and so far only one. Three consequences follow from that one
declaration: the service gets no checkbox in the per-component picker; clearing its config
removes the ENTRY instead of demoting it to a bare string, on the form path
(`_prune_service_map_entry`) and on the API path (`ServiceAdapter.remove_service_config`); and
`_strip_removed_services_from_components` (the `post_merge` of the services section) leaves its
component entries alone. That last one is what lets a `validate_project` guard still SEE the
reference when the project-level service is deselected: without it the hook, which runs first,
has already thrown the entry away, and a removal that should be refused happens silently
instead.

Only declare it where the config has an explicit "none" value, otherwise there is no way
left to say "not this one". And note it INVERTS the default-seeding trap below: here a
chosen value materialising the service is exactly what is wanted, but only in that one
direction, so cover each direction with its own test.

#### A field that is only there when there is something to choose

`Editable.hidden_without_options` drops a field when its own `values_provider` offers
nothing. Use it where the list IS the field's reason to exist; the point is that there is
ONE source. A `depends_on` next to the provider states the same condition twice and lets the
two drift: a field showing while its own list is empty, or hiding while it has something to
offer.

### Editable versus visualizer

Two objects, deliberately split, and mixing them up produces a field that saves nothing or
renders nothing:

- **`Editable`** (`<service>/editables.py`) is the *data* contract: `yaml_path` (always built
  with `config_path(...)`, never a hand-typed string), `converter`, `validator`, `required`,
  `default`, `depends_on` + `show_when` for conditional display, `children` for a repeating
  `Sequence`, `remove_when_none` to drop an emptied key.
- **`EditableVisualizer`** (`<service>/visualizers.py`) wraps that same editable with `widget`,
  `label` and `description`. A `FormSection.editables` list holds *visualizers*; the field
  name in `layout=[...]` is the editable's yaml path.

Editables that write into the `services` list use `virtualize=("services", "_services-config")`.
The form posts under the virtual key so per-service config cannot collide with the service
*selection* list, and `WizardState.get_merged_data` folds it back onto the real `services`
list. Leaving `virtualize` off is how a config field silently overwrites the selection.

A project-level config section reaches the user through three places, and all three must be
wired: the create/edit wizard (`CREATE_FLOW`/`EDIT_FLOW` in `flows.py`), the "Services
beheren" modal (`MODAL_EDIT_SERVICES_FLOW`, so add-then-configure works), and its own
`modal_flow_id` flow behind the service card's "Configureer" button. If a step needs data
from an earlier step (e.g. a component-name select), place its section *after* that step in
the flow. Cover the three flows with a **user-based** sandbox E2E test -- real button
clicks and field fills, no `page.evaluate` shortcuts and no direct modal-fragment URLs.
`tests/e2e/test_sandbox_sleep_mode_ui.py` + `tests/e2e/helpers/service_config.py` are the
pattern to copy.

### Editables: validators, enforcers and closed sets

An `Editable` declares three things: **where** the value lives (`yaml_path`, built with
`config_path` so the layer and service are enums, not a literal), **which** values are valid
(`validator`), and **how** a submitted string becomes a stored value (`converter`). A field
with no validator leans on the JSON schema, which fires at *process* time, not at *save*
time -- exactly how a project once got silently blocked (a value the schema forbade sailed
through the form and only failed later, invisibly).

1. **Pick a select when the set of valid values is known and closed** (cluster, template,
   probe scheme, duration, role); pick free text when the value is genuinely open (a name, a
   glob, a URL, a message). `opi/services/catalog/sleep_mode/editables.py` is the model: eight
   of nine fields are selects, only `match` is free text (it holds glob patterns for
   deployments that do not exist yet).
2. **Every select has an `OptionsProvider`** registered in
   `PROVIDER_REGISTRY` (`opi/forms/visualizers/providers.py`). A provider that depends on the
   surrounding form data takes `yaml_data` in its constructor -- the bridge injects it (and
   `current_value`) by matching the provider's `__init__` params.
   `WakerComponentOptionsProvider` and `InviteRealmRoleOptionsProvider` are the examples.
3. **A select is not validation.** The browser can post anything, and the API and YAML paths
   never go through the form at all. Behind a closed set put *either* an `AllowedValuesValidator`
   (`validators.py`) *or* a `Literal` in the config model (`WakeMode` in
   `sleep_mode/config_model.py`, `AuthMethod` in `invite/config_model.py`). A value's
   membership must be checked regardless of which widget the user saw.
4. **A select must never silently drop a value it does not recognise.** If the stored value is
   not in the current options (a role removed from the keycloak config, a renamed component),
   add it back as a flagged option; otherwise the next save falls back to the first option and
   the configuration changes with nobody touching it. `InviteRealmRoleOptionsProvider` keeps
   the stored value, marked "(bestaat niet meer)".
5. **Validator vs enforcer.** A `validator` is per-field, synchronous, and returns messages
   (`EditableValidator`, `opi/forms/editables/editable.py`). An enforcer is for rules across
   fields or with I/O, is async, and raises `ValueError`, `FieldError` or `FieldWarning`
   (`AsyncEditableEnforcer`). It hangs off the `FormSection` (`section.enforcer`), gets the
   merged data, and receives `enforcer_context` (e.g. `project_name`). Always tie a
   `FieldError` to a field the user actually sees -- an error on an invisible path arrives as
   a step that will not advance with no explanation. `UniqueInviteKeyEnforcer` is the model:
   cross-project, async, `FieldError` on the key field.
6. **Optional fields** carry `remove_when_none=True` so an emptied field drops the key instead
   of writing `null` (`KEYCLOAK_RESTRICT_ACCESS_EDITABLE`). Keep an editable `default=` equal
   to the model default; the model is the guardrail, the default is only what the empty form
   shows, and a default must never be sown into a project that did not select the service.

Existing building blocks, so nobody writes a fifth name validator:

| Need | Use | Where (`opi/forms/editables/`) |
|---|---|---|
| Kubernetes-resource name | `KubernetesNameValidator` | `validators.py` |
| Component name (incl. uniqueness) | `ComponentNameValidator` | `validators.py` |
| Keycloak realm-role name | `RealmRoleValidator` | `validators.py` |
| URL | `UrlValidator` | `validators.py` |
| Relative path on the deployment's own host | `LogoutPathValidator` | `validators.py` |
| Email | `EmailValidator` | `validators.py` |
| Closed value set | `AllowedValuesValidator` | `validators.py` |
| Required field | `required=True` + `RequiredValidator` | `validators.py` |
| Uniqueness within a sequence | `UniqueNamesEnforcer` | `enforcers.py` |
| Cross-field rule with I/O | `DomainConfigEnforcer` (example) | `enforcers.py` |

**Checklist for a new field:** a `yaml_path` built with `config_path`, a field in the config
model, a validator or a closed select with `AllowedValues`/`Literal`, a visualizer with a
label and help text, and a line in the section layout.

### A field that another service's setting makes necessary

`ServiceDefinition.requires` is the unconditional dependency: the auth wall cannot work
without keycloak, so binding it without keycloak is refused. Some dependencies are
*conditional*, and for those a refusal is wrong. An invite without a `realm-roles` entry is
a perfectly good invitation -- it hands out a bare account -- right up to the moment
keycloak's `restrict-access` is switched on, because from then on only a role holder gets
in. The same file is correct or useless depending on a value in another service's config,
and nobody found out until someone tried the link.

`ServiceDefinition.config_advice` declares that, as a **warning, never a refusal**:

```python
config_advice=[
    ConfigAdvice(
        when=config_path(ConfigLayer.PROJECT, ServiceType.KEYCLOAK, "config", "restrict-access", "enabled"),
        expects=config_path(ConfigLayer.PROJECT, ServiceType.INVITE, "config", "active[*]", "realm-roles"),
        message="Keycloak beperkt de toegang tot houders van een rol; een uitnodiging "
                "zonder realm-rol geeft dus geen toegang.",
    )
]
```

Three properties hold it together, and none of them is optional:

- **It lives on the service that owns the FIELD**, not on the one that owns the condition.
  That is what makes the advice discoverable from the thing you are editing, and it keeps
  keycloak from having to know that invites exist.
- **Both halves are yaml paths**, built with `config_path` exactly as `requires` and every
  editable are. `when` applies while the path holds a *truthy* value, so `enabled: false`
  correctly says nothing; a `when` of just `services/<name>` asks instead whether that
  service is *selected*, the reading `requires` gives that same shape (a service without
  config is a plain string in the list, so it has no value to read). `expects` is the field
  that should then carry a value, and one `[*]` per list level is expanded so the warning
  names the entry it is about (`services/invite/config/active[0]/realm-roles`). Both are
  read with `smart_get_value`, so they resolve against the project file and against the
  wizard's virtual `_services-config` root alike.
- **Generic code knows no service names.** `collect_config_advice(project_data)`
  (`opi/services/services.py`) walks the catalog and evaluates what is declared. A service
  the project has not selected needs no special case: its `expects` path resolves to
  nothing.

One evaluator, two existing exits -- do **not** add a third:

| Exit | Where | What it looks like |
|---|---|---|
| Field warning | `EditableFormProcessor._add_config_advice` merges into `field_warnings` | the same dict a `FieldWarning` from an enforcer lands in, keyed by field path |
| `warnings` on the write | `ProjectManager._config_advice_warnings`, on `configure_service` and `patch_service_config_list` | `ConfigureServiceResult.warnings`, each line prefixed with the yaml path |

It sits in `process_json_submission` rather than in `enforce_sections` on purpose: the
advice is about the whole project, not about one section, and `enforce_sections` only runs
for a section that *has* an enforcer -- so a service without one (invite) would never be
asked. Running it on every submission and re-render also means the warning appears while
the user is still on the step.

The API judges the whole project, not only the block just written: the two halves sit in
two services, and either write can be the one that makes the advice true. Switching
`restrict-access` on is as much the moment as saving a roleless invite is.

`expects_true=True` reads `expects` as a toggle that should be ON, so a missing key and an
explicit `false` both warn. Keycloak uses it for the authorization wall: a wall without
`restrict-access` lets every account in the realm through, which is a valid stand and
therefore a warning, never a refusal.

```python
config_advice=[
    ConfigAdvice(
        when=config_path(ConfigLayer.PROJECT, ServiceType.AUTHORIZATION_WALL),
        expects=config_path(
            ConfigLayer.PROJECT, ServiceType.KEYCLOAK, "config", "restrict-access", "enabled"
        ),
        expects_true=True,
        message="Zonder toegangsbeperking kan iedereen met een SSO Rijk-account inloggen ...",
    )
]
```

Warnings are drawn for every field that carries one: the widget adapter renders them after
the widget (`WidgetAdapter.render_field`), so a checkbox gets them as readily as a text
field or a sequence. Do not add the `render_warnings` macro to a widget template again;
that is what left a warning on a checkbox undrawn.

Both render paths derive the advice themselves, so it also shows on a GET and on a
re-render: `router_wizard._render_step_html` for the create wizard and
`router_detail_edit._render_section_html` for the modal on the project page.

`tests/test_config_advice.py` covers both directions, including the one that matters most:
without `restrict-access`, a roleless invite produces no warning at all.

### A value that must exist: `values_must_exist`

`config_advice` asks whether a field is *filled* and warns. Whether the value that IS
there exists is a different question with a different verdict: a realm role no keycloak
config defines is not a choice with a downside, it is a typo. Keycloak skips it on
redemption (`assign_realm_roles_to_user` reports it under `not_found` and moves on), so
the invited user arrives without the role -- and under `restrict-access`, without access.

That is `Editable.values_must_exist`, set on the field next to its `values_provider`:

```python
INVITE_REALM_ROLE_ITEM_EDITABLE = Editable(
    yaml_path=_cp("active[*]", "realm-roles[*]"),
    values_provider="InviteRealmRoleOptionsProvider",
    values_must_exist=True,
    ...
)
```

- **The valid set is never restated.** It comes from the field's own provider -- the same
  one that fills the form's select and the same one `x-choices-source` publishes in the
  OpenAPI document, so a caller is judged against exactly the list they were told to read.
  The provider is instantiated **without** `current_value`: with one it deliberately keeps
  an unknown stored value as an option flagged "(bestaat niet meer)", which is right for a
  widget and would make every value valid here.
- **Opt-in, and it stays opt-in.** An options list is usually a MENU rather than a closed
  set (`sleep-after-deploy` offers 4h..168h and accepts `90m`), so turning this into a
  default would reject values the API legitimately takes. Set it only where the value is a
  *reference into this project*, i.e. on a provider that declares an `OptionsSource`.
- **Enforced at the save chokepoint**, `validate_declared_choices` in
  `opi/services/project_validation.py`, as a `ProjectIntegrityError`. Not in the widget: a
  select can only show what it offers, while the API and hand-written YAML never pass one.
- **An empty source is skipped**, on purpose. It means the project's values come from
  somewhere the provider cannot see (the four pre-service invite files name roles of a
  realm nobody configured through ZAD), and refusing there would block the next edit of a
  project over a value this release did not introduce. The case that matters is never
  empty: with `restrict-access` on there is always at least the wall role.

## API (configuring via REST)

A service that owns a `config_model` is configurable through the REST API for free --
you do not write an endpoint. At startup `opi/api/v2/router.py`
(`_register_service_config_routes`) walks the registry and, for every
`(service, target)` the service accepts config on, generates a typed route whose
**request body is that service's own `config_model_for(target)`**:

```
PUT/DELETE /api/v2/projects/{project}/services/<service>/config/<target>[/{name}]
GET        /api/v2/projects/{project}/services/{service}/config      # read
GET        /api/v2/services                                          # catalog + targets
```

Because the body is the typed model, the OpenAPI spec documents the fields and enum
values per service, so a client can be generated from it. There is deliberately **no
per-service endpoint file** -- every service's endpoint is identical apart from its
model, so one generator beats 13 copies. What a service owns is the *contract* (the
model + the layer hooks); the router owns the uniform *exposure*.

- Which targets a service exposes is measured from its own declarations: the layer is
  in `config_layers()` (editables, API fields, layout nodes or a modelled payload) **and**
  `config_model_for(layer)` gives something to validate a write against. A sequence-config
  service (storage is a `RootModel[list]`) has no flat `config_api_fields` but is still
  reached through its editables. Before RC-38 this re-derived the same hooks separately,
  so the target list and the generated routes could come apart.
- **Every config field carries a `description`.** It is what the schema fragment and the
  OpenAPI document show a caller, and `tests/test_service_config_field_descriptions.py`
  fails on a field without one -- nested value objects included.
- Validation is the model itself (the same one the wizard's save runs through
  `validate_service_configs`), so there is no second validation path. The typed body
  also rejects a bad value synchronously (422) before the async task is enqueued.
- Configuring on a component/deployment implicitly selects the service at the project
  level (a bare entry in the root `services` list), so a component-only write does not
  require the caller to add it there first.
- A service may declare `api_singular_lists`: config keys that are a list in the file but
  ONE entry over the API. A **temporary facade** for a list that is always exactly one
  (`invite.active`) and never a redesign -- the storage, the model and the schema keep the
  list, emptying the set gives the list surface back, and a file that holds more than one is
  refused with a 409 on read and write rather than shown as one or replaced by one. The
  PATCH on that list is the documented way past it.

Full reference: `features/service-config-api.md`. So a new service needs to do
nothing beyond declaring its `config_model` (and layer hooks) to be API-configurable.

### How a service offers a change: declare, never save

A service declares what may be written -- its config model, its `config_editables(layer)`
and `config_api_fields(layer)` per layer, and the fields of an action
(`ServiceAction.editables_for(verb)`). It never saves a project file itself. Since RC-530
every one of those writes goes through one engine:

```
the generated config route / the action route
   -> an ApiEntrance: the fields it accepts, and the paths it may write
   -> edit_project_file (opi/http/project_edit.py)
   -> apply_edit (the engine) -> update_project (weighing, step-up, save)
   -> the rollout as a task
```

What that means for a service package:

- **No `save_and_commit_project` and no `store.mutate` in a service.** A change is a
  function that mutates the project data it is given; the engine reads, merges, weighs and
  saves around it. `tests/test_projectbestand_schrijvers.py` is the ratchet on that, and
  every exception in its baseline names why it is one.
- **The write set is the declaration.** A config write may touch the services list of its
  target layer and the project-level one, and nothing else; an action declares its own
  paths. What no editable names is never written, so a platform-managed field or a hidden
  member needs no separate protection.
- **The weighing comes from the difference**, not from what the route says it is doing
  (`opi/manager/project/weighing.py`): a config change asks `service.configure`, the
  schema list `database.schema-manage`, the attachment catalog `attachment.manage`. A new
  area that deserves its own action gets a row there, not a gate on the route.
- **An action handler that writes** takes the request off its `ActionContext` and hands its
  entrance to `edit_project_file`; it returns an `ActionResult` for the outcome, as before.
  That is why `ActionContext` carries a request: so a service can have its change weighed
  without importing a web framework itself.

### When editables are not enough: declared actions

Editables stay the starting point, and editables and the API will never coincide exactly
-- that is fine, as long as the difference is deliberate and both live with the service.
Where a service can do something the form has no field for, it declares an **action**
(`catalog/actions.py`, `api_actions()`), in its own package's `api.py`.

The declaration says once: the layer and its `ConfigRole`s, the fields and what each one
means (that text lands in the OpenAPI document), the verbs, the field rules with a dotted
pointer to where each is *already* enforced, and a worked example. Route, multipart
signature and documentation are generated from it.

Two kinds of field rule, both documentation with a pointer and neither a second
implementation: a `FieldCombination` is an implication (*if* `provide-as=file`, *then*
`path`), a `FieldDisjunction` is an either/or (`file` **or** `reference`, never both and
never neither) and reaches the spec as `oneOf`. An either/or written as two implications
is two rules with nothing holding them together, which is why it has a declaration of its
own.

**A field points at the shared `Editable`; it never restates a rule.** Same move as
`opi/api/validation.py` (RC-26): reference the object the wizard renders, wrap it in
"required here" or "optional here" and nothing else. A field with genuinely no editable
(a file's bytes) sets `no_editable_reason` -- a written exception, not a second validator.

The verbs are a contract, not a style choice:

| Verb | HTTP | Id already exists | Id absent |
|---|---|---|---|
| create | `POST` | 409, refuse | create |
| update | `PUT` | replace | 404, refuse |
| upsert | `PUT ?upsert=true` | replace, without asking | create |

Replacing on id without warning is only ever the upsert, and the caller has to ask for it:
a `POST` that quietly overwrites lies about what it did.

Attachments is the first inhabitant: uploading a file into the catalog (project level) and
uploading plus coupling in one request (component level). See
`features/service-api-actions.md`.

## Detail page (read-only presentation)

A service owns not only its *input* (`config_form_section`) but also its read-only
*presentation* on the project-details page. Without this, a service's block sits hardcoded
in the general template and drifts away from its config on every move -- exactly what
happened to the Keycloak realm block when RC-5 relocated the realms into the service.

| Hook | Returns | Collected by |
|---|---|---|
| `@on(UIEvent.PROJECT_SECTIONS)` on a method taking `ProjectPageContext` | `DetailPageSection`s (a template + its context) | `registry.collect_detail_page_sections()` |
| `@on(UIEvent.DEPLOYMENT_SECTIONS)` on a method taking `DeploymentPageContext` | the same, for ONE deployment | `registry.collect_deployment_page_sections()` |
| `definition.actions_provider(project_data, deployment_name)` | `DeploymentAction`s (buttons) | `registry.collect_deployment_actions()` |
| `web_routers()` | the `APIRouter`s that serve this service's own fragments/modals | `registry.collect_service_routers()` |

- `ctx.project_data` is the **decrypted** project dict, so a service can surface managed
  credentials; `ctx.user_role` lets the service gate on the viewer (return `[]` to omit).
- Only services the project actually uses (project-level or referenced by a component)
  are asked; sections render in registry order, in place of a hardcoded `{% include %}`.
- Put the template **next to the service** under `opi/services/catalog/<svc>/` and address
  it as `<svc>/<file>` -- the catalog directory is on the Jinja search path (see
  `opi/http/render/templates_lotc.py`). The include gets the `DetailPageSection` as `section`, so the
  template reads its data from `section.context`.
- `section.help_template` is the service's own `help_template`, filled by the collector. Put
  `service_help_button(section.help_template, "<title>")` from `widgets/_macros.html.j2` in the
  head of the block, so the question mark from `/services` is there too.

### Which of the two section events

`UIEvent.PROJECT_SECTIONS` is about the project (the Keycloak realms, the invite links, the
attachment catalog). `UIEvent.DEPLOYMENT_SECTIONS` is about ONE deployment (its metrics, its
backups) and is asked once per deployment on the Deployments tab. Its `ctx`
(`DeploymentPageContext`) adds the deployment, the managed cluster, and
`backend_available` -- the availability of optional back-ends (`prometheus`, `backups`)
that the view probed, because a service must not call a connector itself.

### A block a service does not own alone

Backups belong to every service with a `backup_label`; the two modals belong to both
PostgreSQL services. Such a block is delivered by each owner (through a shared mixin in
`catalog/shared/`), and the collectors keep one copy: sections dedupe on template name,
actions on (label, endpoint), routers on object identity -- so return the SAME router
object from every owner. Page mixins do NOT have to cooperate through `super()` (RC-39):
a service carries every handler it inherits, and the dispatch concatenates what they
return. A mixin that forgot to chain used to swallow the other one's block silently.

### Endpoints belong with the block

**Een service houdt bij elkaar wat bij hem hoort, ook als dat over lagen heen gaat.** Een
catalogusservice is een eigen pakketje: wie hem leest of wijzigt vindt alles van die service
in zijn map, inclusief zijn routes, taakhandlers en scheduler. Dat die ingangen boven de
manager staan en `opi/http` gebruiken, is een bekende uitzondering op de lagen (hoofdstuk 5
van `coding-rules.md`): het lagencontract is een hulpmiddel voor samenhang, geen doel, en
waar het ermee botst wint samenhang.

A block that lazy-loads (backups) or is a modal (the database console) needs routes.
Declare them on the service via `web_routers()` and they are mounted onto
the web app, so the block and the endpoints that fill it travel together. Import the
route module **inside** `web_routers()`: those modules import managers, which the catalog
itself must not do.

| Blok | Route | Waar hij hangt |
|---|---|---|
| backups | `catalog/shared/backups.py` | `BackupsPageMixin.web_routers()` |
| image-registries | `catalog/image_registries/web.py` | `ImageRegistriesService.web_routers()` |
| db-console | `catalog/shared/db_console.py` | `DatabasePagesMixin.web_routers()` |

`backups.py` is de ene uitzondering op de lazy import: het draagt ook `BackupsPageMixin`,
dat de catalogus bij het importeren al nodig heeft, dus daar staan de zware imports IN de
handler. Naast de hook staat per blok een toets die het pad op de gemonteerde `web_router`
opzoekt: een blok mag de route die hem vult niet kwijtraken.

A modal button is a `DeploymentAction` with `modal_endpoint` + `modal_title` instead of
`endpoint`; the shared modal shell loads that URL (`openServiceModal`). One or the other,
never both.

`KeycloakService.realm_block` is the reference implementation for the project level,
`MetricsScraperService.metrics_block` for the deployment level, and
`catalog/shared/backups.py` for a jointly-owned block with its own route.

## Hooks at a glance

Every hook a service may implement, so a new service knows what it can own:

| Hook | Purpose |
|---|---|
| `config_editables(layer)` / `config_api_fields(layer)` | config data + accepted API fields; also determine which API config targets the service exposes |
| `config_roles(layer)` | what the config at a layer is: define, use and/or bind |
| `data_model_for(layer)` | model for the DEFINE-side payload (under `data`), for a service that defines something |
| `api_actions()` | extra API actions the service declares (fields, verbs, example) beyond the generic config endpoints |
| `config_form_section(layer)` | project-level wizard/edit config step |
| `config_component_layout()` / `config_component_visualizers()` | per-component form fields |
| `web_routers()` | the endpoints those blocks need (fragments, modals) |
| `api_singular_lists` | config lists this service shows the API as ONE entry (a temporary facade; today only `invite.active`, see `features/service-config-api.md`) |
| `config_approvals(layer)` | values that need approval before taking effect |
| `allows_implicit_project_selection` / `implicit_project_config()` | whether binding the service to a component/deployment may also select it at project level, and with what project-level config (RC-84, `features/impliciete-dienstselectie.md`) |
| `available_on_cluster(cluster)` | whether a cluster can deliver this service at all; read by the wizard's card list AND by `validate_service_availability` at save time |
| `replaced_by` / `replaced_on_cluster(cluster)` | whether this service has a SUCCESSOR on that cluster. Same two readers as `available_on_cluster`, with a softer verdict: the card goes only for a project that does not have the service yet, and the save is refused only for a project that would GET it. See `features/dienst-vervangen-door-een-opvolger.md` |
| `provision(ctx)` / `handle_service_removal(ctx)` | server-side resources |
| `validate_project(project_data)` | this service's rules on a WHOLE project, as messages, for what `validate_config` cannot judge from one config block. `validate_project_structure` refuses the write when any service returns one. Runs for EVERY project, also one that does not declare the service |
| `validate_project_change(previous, project_data, *, approval_decision)` | the sibling of `validate_project` for a rule that needs the version the save REPLACES: a stricter bound on a NEW value, where a value already in the project file has to keep validating (the invite key's minimum length). `previous` is `{}` on a create. `approval_decision` marks an approver's verdict, and a rule that bounds what a PROJECT may change has to yield to it where the verdict itself is the change, otherwise a standing approval can no longer be withdrawn (`refused_shrinks` in `catalog/shared/storage_size.py`). For a scalar with a numeric bound, `ConfigSetting`'s `grow_only` already covers it |
| `contribute_manifest_context(ctx)` / `build_secret_files(ctx)` | manifest + secret contributions (per component) |
| `contribute_deployment_manifests(ctx)` | deployment-wide manifests (once per deployment, e.g. a NetworkPolicy) |
| `pod_shape(ctx)` | how many pods one component runs and how they are replaced: a minimum count, or a single pod with its reason. Called for EVERY project, like `validate_project`. See "The shape of a component's pods" below |
| `contribute_project_manifests(ctx)` | project-wide manifests, written once per project into `<cluster>/<project>/_project/` in the deployments repo (e.g. a registry pull-secret, a ServiceAccount). The filename MUST start with the service name, so the symmetric prune removes it again when the service goes away. See `features/image-registries.md` |
| `event_sources()` | the sources through which another system may report a change, with the handler that turns one message into restarts (`translate`) or into rows of its own (`record`). See "Connecting an event source" below |
| `retention()` | what this service drops past a retention term of its own, as counts per table. The nightly audit retention run (`opi/runtime/periodic/audit_retention_scheduler.py`) calls it after its own two passes, so a second term needs no scheduler of its own; the caller logs the counts and names no service |

### Events: the one way to hook into a moment

Everything above is the *shape* of a service (its config, its manifests, its resources).
What a service does at a *moment* -- when a page renders, when something happened -- is an
event, and there is exactly one way to hook into one (RC-39): put `@on(event)` on the
method that does the work. The method name is free. `registry.listeners(event)` is the
only index of who listens, so a new event costs an enum member plus a payload type, never
a method on the base class and never a new scan.

Read `features/service-event-hooks.md` before adding one. Two families, because the
contracts genuinely differ:

| `UIEvent` (sync, mutates nothing) | Payload | Contributes |
|---|---|---|
| `PROJECT_SECTIONS` | `ProjectPageContext` | read-only detail-page block (project level) |
| `DEPLOYMENT_SECTIONS` | `DeploymentPageContext` | read-only detail-page block for one deployment |
| `DEPLOYMENT_STATE` | `DeploymentStateContext` | what this service knows about a deployment |

| `ActionEvent` (async, changes state, NEVER commits) | Payload | Contributes |
|---|---|---|
| `AFTER_SYNC` | `DeploymentObservationContext` | act on a just-synced deployment |
| `REDEPLOY` | `RedeployContext` | clear the state you recorded about content that was just replaced |
| `PLATFORM_STARTUP` | `PlatformStartupContext` | install the platform side of this service on the cluster, at every boot |

```python
class SleepModeService(Service):
    @on(UIEvent.DEPLOYMENT_STATE)
    def report_sleep_state(self, ctx: DeploymentStateContext) -> list[DeploymentStateFact]:
        ...

    @on(ActionEvent.REDEPLOY)
    async def wake_on_rollout(self, ctx: RedeployContext) -> list[str]:
        ...
```

Three rules hold the mechanism together: a handler always returns a LIST of contributions
(so two handlers on one service both count); participation is DERIVED from the declaration
(never a second list to keep in sync); and the payload is ONE object per event, paired with
that event through `@overload` on `Service.handle_ui` / `handle_action`.

**An `ActionEvent` handler mutates `ctx.project_data` in place and never commits.** The
caller commits once for the whole scan; two services committing means two commits and a
lost-update race. That contract belongs to the family, not to one hook.

### Contributing state about a deployment

A service that puts a deployment in a particular situation -- sleep-mode scaling it to
zero and parking a waker in front of it -- reports that through a
`@on(UIEvent.DEPLOYMENT_STATE)` handler. Generic code
(`collect_deployment_state`, the health check, the deployment page) then
learns the situation from the service that caused it instead of inferring it from what
the cluster happens to show. Read `features/deployment-state-and-health.md` before adding
one.

Two rules, both load-bearing:

- **Return facts, never a health verdict.** `DeploymentStateFact` deliberately has no
  "healthy" field. If "I am asleep" could be phrased as "and therefore fine", a service
  with a stale state would hide a real outage. `expects_no_application_pods` is the one
  operational consequence a service may state, and it excuses only the ABSENCE of the
  application's pods -- never a problem observed on a pod that is there.
- **Answer from the project file, not the cluster.** That is where a service records what
  it did, and it keeps the hook synchronous and connector-free, so a page render can ask
  it as cheaply as the health check does.

### Connecting an event source

An event fires inside OPI; an event SOURCE is the other way around: a system outside ZAD
reports that something changed there, and the service translates that message into what ZAD
must do. `event_sources()` is the declaration, next to the other hooks and not an `@on`
handler, because it is the SHAPE of a way in and not a moment. Read
`features/inkomende-events.md` before adding one.

```python
class VaultService(Service):
    def event_sources(self) -> list[EventSource]:
        return [EventSource(name="vault", translate=translate_audit_line, socket_port=..., socket_sender=...)]
```

Four rules:

- **A source owns the translation, the generic layer owns the execution.** The handler
  returns `RestartRequest` objects and nothing else; generic code names no source.
- **A cause is plain language, never a value out of the message.** It lands in the audit
  row, so "key gewijzigd in de vault" is the whole of what a restart may say about itself.
- **Declare the guard with the way in.** `service_accounts` is what the TokenReview on the
  HTTP way in weighs; `signature_key` is the shared key of the HMAC guard, for a sender
  without a token of its own; `socket_sender` is the sender the NetworkPolicy must admit,
  and a socket source without one does not open its port.
- **One outcome per source.** `translate` leads to a restart, `record` to rows the service
  writes itself (`send_email` does, for refused mail); a source that declares both or
  neither is refused.

### Clearing state when new content is rolled out

`UIEvent.DEPLOYMENT_STATE` reports what a service did to a deployment;
`ActionEvent.REDEPLOY` is where it undoes it. The event fires when a deliberate action puts
new content on a deployment -- an image update, an upsert of an existing deployment -- and
every state a service recorded about the previous content stops holding at that moment. Read
`features/redeploy-clears-recorded-state.md` before adding one.

Three rules:

- **Named after the action, not after the trigger.** An image update and an upsert are the
  same event as far as recorded state is concerned. The hook this replaced was a hardcoded
  `if` on one disable reason in `project_manager`, and every further case would have been
  another exception beside it.
- **Clear unconditionally; do not reason about the new content.** Whatever the recorded
  reason said, it was about content that is gone. If the new content has the same problem,
  the observing path records it again -- against the thing that actually caused it.
- **Say what you cleared.** Return one line per cleared item, in the user's language. State
  that disappears silently leaves a component switched back on with nobody able to see why
  it was off.

Mutate `ctx.project_data` in place and never commit: the caller commits the rollout and
every cleanup in one commit, so two services cannot race to two commits.

### Installing the platform side of a service

`provision` runs for a project. What a service needs on the cluster ITSELF, before and
without any project, is `@on(ActionEvent.PLATFORM_STARTUP)`: it fires once per boot, for
the cluster this OPI manages, and only for a service whose `available_on_cluster` says
that cluster can deliver it. The vault installs its human side there (the Keycloak clients
of its login and of its authorization wall, plus the Secret the wall reads); before RC-556
only the project path did that, so the vault stood half installed, with a 503 on its URL,
until somebody happened to process a project that used it.

Three rules:

- **Idempotent.** Every restart fires it again, so a handler creates what is missing and
  leaves the rest alone.
- **It may not hold up or fail the boot.** The runner
  (`opi/services/platform_startup.py`) lives in a background task, retries each service
  with backoff while it fails, and logs a lasting failure instead of raising it.
- **A dependency that does not answer yet is not an answer.** Keycloak that is still
  starting, a vault that is still sealed: retried, never read as "nothing to do here" and
  never skipped silently.

A service that keeps its own cache of "already done" for the project path keeps it (the
project path stays a safety net), but the startup is where it normally happens.

## Provisioning and cleanup

```python
async def provision(self, ctx: ProvisionContext) -> None:
    await ctx.keycloak_manager.create_resources_for_deployment(ctx.project_data, ctx.deployment)
```

- `provisioning_services()` runs every service that overrides `provision`, ordered by
  `provision_order`. The default is a no-op, so a service without server-side resources
  declares nothing.
- Provisioning must be **replay-safe**. It runs again on every process of the project;
  "already exists" is a normal outcome, not an error.
- Cleanup on removal: set `cleanup_manager_key` and the generic dispatch reaches your
  manager through `ctx.get_manager(key)`. Override `handle_service_removal` only for
  behaviour the manager cannot express.
- `cleanup_strategy` on the `ServiceDefinition` decides whether removal acts immediately or
  is deferred (a PVC is marked, not deleted).
- Resources that belong to the PROJECT and outlive its deployments: set
  `project_cleanup_manager_key`. `delete_project` then calls your manager's
  `delete_resources_for_project(project_data)`, before it takes the deployments, and a
  failure there stops the deletion (unless force) so the project file stays. The vault uses
  it: its keys, policies and groups hang off the project, not off a deployment.
- `handle_service_removal` runs per deployment. A resource that belongs to the PROJECT needs
  the step after it: Keycloak cleans up its realm, admin user and platform client once no
  deployment on this cluster uses the service any more
  (`DeleteProjectManager._cleanup_project_realm_if_keycloak_unused`, see
  `features/keycloak-weghalen-ruimt-de-realm-op.md`).

## Manifests

A service does not touch the manifest generator. It returns a declarative contribution and
the generic component loop merges it (`ApplicationManifests._emit_component` in
`opi/manager/project/manifests/application.py`).

```python
def contribute_manifest_context(self, ctx: ManifestContext) -> ManifestContribution:
    return ManifestContribution(
        env_from_secrets=[KeycloakSecret.get_secret_name(ctx.deployment_name)],
    )
```

`ManifestContribution` has six fields with three different merge semantics:

| Field | Semantics |
|---|---|
| `env_from_secrets` | **Additive**, appended in `manifest_order` |
| `env_vars` | **Additive** plain (non-secret) env vars, merged into the component's own set in `manifest_order` |
| `sidecars` | **Additive**, appended in `manifest_order` |
| `template_vars` | **Override**, `dict.update` on the template context (health-check moves `probe_scheme` from tcp to http) |
| `front_port` | **Chains**: the `service_port` found becomes this sidecar's upstream in `sidecar_upstreams` and `service_port` moves to the front port, so several fronting sidecars (auth wall 4180, WAF 8095) stack in `manifest_order` with the highest outermost |
| `secret_files` | `SecretFileSpec`s the shared writer turns into SOPS secret manifests |

`env_vars` is a field of its own rather than a `template_vars` entry precisely because
`template_vars` overrides: a service handing out one variable through it would wipe every
variable the component itself declared. Use it for a value the reader of a manifest should
be able to see (vlam's in-cluster address); a value that IS a secret goes through
`secret_files` + `env_from_secrets`, because encrypting a public address only makes it
harder for its owner to see what the pod was told.

**Who switches the contribution on.** By default the COMPONENT's own `services` list: each
component decides whether it sits behind login, gets database credentials, is scraped. A
service that declares `selectable_per_component = False` has no per-component choice to
make and is switched on by the PROJECT's selection instead -- without that such a service
never contributes at all, because no component ever ticks it. The two halves of that rule
live in `collect_manifest_contributions` / `apply_manifest_contributions`
(`opi/manager/project/manifests/contributions.py`), module-level so they can be measured
without building a whole deployment.

What you get in `ManifestContext`: `deployment_name`, `project_data`, `unique_name`,
`cluster`, `component_def` (the resolved component, for component-level config) and
`get_secret(deployment_name, secret_type, secret_class)` to reach an already-provisioned
secret without importing the manager.

Two shortcuts for the common cases:

- Only need an `envFrom` secret? Set `manifest_secret_class` and `manifest_order`; the base
  class builds the contribution for you.
- Contribute on behalf of another service? `manifest_activated_by` says which service types
  switch you on, so exactly one provider contributes per manager.

`SecretFileSpec` declares *what* secret is needed; `ApplicationManifests.write_secret_file`
(`opi/manager/project/manifests/application.py`) does the writing, alias resolution and
prune bookkeeping. A random value that must survive a deploy sets
`keep_existing_values=True`: the writer then takes it from the previous ciphertext
(auth-wall's cookie secret, see `features/sops-skip-unchanged-reencryption.md`). Keep that
writer service-agnostic.

**Een `envFrom` wijst altijd naar een secret dat in dezelfde render staat.** De envFrom en het
secret zijn twee losse bijdragen van dezelfde service, dus een `build_secret_files` die `[]`
teruggeeft laat de envFrom staan en de container blijft op `CreateContainerConfigError`
hangen. `ensure_env_from_secrets_exist` (`opi/manager/project/manifests/env_from.py`) leest na
de prune en voor de commit beide kanten uit de geschreven manifesten en laat de verwerking
falen met een melding die het component, het secret en de service noemt. Hangt je service van
een instelling van het cluster af, zeg dat dan via `available_on_cluster`: dan laat de wizard de
kaart weg en weigert `validate_service_availability` een project dat hem toch kiest, in plaats
van dat de guard het pas bij de uitrol ziet.

Rendered output is byte-locked by `tests/test_golden_manifests.py`. An intentional change is
regenerated with `UPDATE_GOLDEN=1`, and the diff is part of the review.

**Elke waarde uit het projectbestand of een service-config gaat door `| yaml_scalar`**
(`opi/generation/manifests.py`) of `| tojson`: zonder dit kunnen regeleinden en aanhalingstekens
een sleutel of een tweede YAML-document injecteren. `tests/test_template_injection_sweep.py`
dwingt dit af; een nieuw sjabloon dat niet in die test staat faalt. Waarden die OPI zelf
genereert hoeven dit niet.

`yaml_scalar` weigert non-string-waarden. Een optionele waarde hoort dus altijd achter
`{% if %}` (bijvoorbeeld `source_pvc_name` in `pvc.yaml.jinja`), anders geeft `None` een
`TypeError` in plaats van `!!null`.

### Deployment-wide manifests

`contribute_manifest_context` runs once per component. For a resource that belongs to the
*whole deployment* (a NetworkPolicy that references the deployment's cross-project peers,
say), override `contribute_deployment_manifests(ctx: DeploymentManifestContext) ->
list[DeploymentManifestSpec]` instead. It runs once per deployment, after the component loop.
Each `DeploymentManifestSpec` names a template + values + a `filename` that **must** start
with `f"{deployment}-{service_type.value}-"` -- the symmetric prune
(`manifests.pruning.prune_obsolete_service_manifests`) keys on that prefix to remove a
service's deployment manifests when it stops contributing (switched off, last rule removed,
target gone). `registry.deployment_manifest_services()` collects the overriding services in
`manifest_order`; the generic emitter in `create_application_manifests` writes the specs and
the on-disk-glob kustomization picks them up. cross-domain-access is the reference user.

### The shape of a component's pods

How many pods a component runs and how Kubernetes replaces them is one question, so there
is one hook with one return type: `pod_shape(ctx: PodShapeContext) -> list[PodShapeAnswer]`.
Not a hook per field and no numeric priorities -- a second pod and a rolling replacement
are the same question asked twice, and two hooks would let a service answer them
inconsistently.

A service gives one of exactly two answers, and it gives them from the project file (the
hook is synchronous and gets no connector, because it also runs while a save is judged):

```python
PodShapeAnswer.at_least(self.service_type, instances)      # I need at least this many pods
PodShapeAnswer.preferably(self.service_type, instances)    # ... unless another service allows one
PodShapeAnswer.single_pod(self.service_type, "<reason>")   # my option cannot have a second
```

`preferably` is the soft form of the minimum, for a wish about every component of a
deployment at once: a component that cannot have a second pod is an ANSWER to such a wish and
not a mistake, so it renders with the single pod, silently, and the save is not refused.
high-availability uses it for the switch per deployment and `at_least` for a count a user put
on one component.

Like `validate_project`, the hook is asked of EVERY service and not only of the ones the
project selected: a rule about what may NOT get a second pod would otherwise be avoidable
by leaving the service out of the file.

The derivations live in `opi/services/pod_shape.py`, one function for both callers (the
manifest build and the save check):

- **replicas** -- 0 when the component is `disabled` or when
  `collect_deployment_state(...).expects_no_application_pods` says a service deliberately
  scaled the application to zero (sleeping, switched off); otherwise the highest minimum
  any service asks for, and at least 1. The manifest build names no service: `replicas: 0`
  for a sleeping deployment comes out of that one fact, not out of an import of sleep-mode.
- **strategy** -- `Recreate` when a service answered `single_pod`, else `RollingUpdate`.
  It does not depend on the count: a component held at zero still has to come back the way
  its volumes allow.
- **the conflict** -- `at_least(n > 1)` next to a `single_pod` is one generic refusal in
  `validate_project_structure`, with the reasons of both sides. Neither service names the
  other, so the refusal holds in both directions. A project file that already carries the
  conflict renders with the single pod, with a log. A `preferably` is no conflict and gets
  no log: it yields.

high-availability and persistent-storage are the two users; see
`features/high-availability.md`.

## Approvals

A service can declare that a value it manages needs someone's approval before it takes
effect (`opi/services/catalog/approval.py`). publish-on-web uses it for domains and
subdomains, send-email for the use of the service itself; the mechanism is generic and the
approver UI needs no change to pick up a new one.

`ApprovalSpec` has these callbacks:

| Callback | Question | Consumed by |
|---|---|---|
| `status_of` | Is this value approved? | enforcers, gating |
| `list_items` | What is open for the approver? | `collect_approval_items` → the admin approvals page |
| `record` | Write down this verdict | `apply_approval_verdicts`, which builds the uniform history entry |
| `notices_for` | What does an ungranted approval mean for this deployment? | `collect_deployment_approval_notices` → the project page |

Each item `list_items` returns carries a `subject`: WHAT is being asked for, in words the
approver reads (`example.nl`, `foo.example.nl`, "Gebruik van de dienst"). Write it. The
service is the only thing that knows how to say it. Without one, generic code has to
assemble the sentence from the fields it happens to know, and that is exactly how a service
request ended up on the approver page as an empty domain column. `collect_approval_items`
falls back to `domain` / `name` so an in-flight modal session does not break.

The verdict history (`{date, status, by, message}`) is appended by the spec's `record`; the
last status wins and the file is the audit trail. The *consequence* of a verdict is service
knowledge: publish-on-web writes the sentence itself, because only it knows that an
unapproved domain does not block the deployment but moves it to the cluster address
(`apply_domain_approval_fallback` in `opi/services/catalog/publish_on_web/hostnames.py`).

**Een besluit komt alleen van de goedkeuringsroute.** De store weigert elke opslag die een
status van je spec op `approved` of `denied` zet of laat ontstaan
(`validate_approval_decisions` in `opi/services/project_validation.py`), tenzij de opslag
zich als besluit meldt met `save_and_commit_project(..., approval_decision=True)`. Die
markering staat op precies een plek, `opi/web/router_approvals.py`, en hoort daar te
blijven. Je service hoeft er niets voor te doen: de regel leest je `list_items`, dus hij
geldt voor je spec zodra je hem declareert. Een aanvraag (`requested`) mag elke schrijfweg
vastleggen, en dat is wat `ensure_approval_requests` doet.

Alongside the spec, the service itself answers one more question:

| Method | Question | Consumed by |
|---|---|---|
| `ensure_approval_requests(project_data)` | What does this project ask for that nobody has judged yet? | `opi/services/approvals.ensure_approval_requests`, called after a write that can introduce such a value |

Elke formulier-schrijfweg draait hem, en dat is de voorwaarde om aan te sluiten: de
bewerkwizard (`_save_existing_project`), het aanmaken (`_start_project_creation`), het
opslaan van een bewerkdialoog (`_process_and_save_modal_edit`) en de API-configschrijf
(`project_manager`). Sluit een nieuwe schrijfweg erop aan, anders ziet de beheerder een
aanvraag die daar wordt gezet nooit, en blijft een oud besluit staan voor een stand die
intussen veranderde.

It sits on the service and not on the spec because one pass over the project can produce
several kinds of request at once (publish-on-web reads a deployment's domain and its
subdomain together). Write it **state-shaped, not event-shaped**: read the project as it
stands and add the entries that are missing. Then it is idempotent, and every writer can
call it without knowing which fields it touched. This is what makes asking through the API
land on the same request the portal's checkbox creates, instead of a second mechanism.

Report the pending state back where a caller can see it: `collect_deployment_approval_notices`
already turns it into the `approvals` field on the deployment read endpoints and on the
task result of a config write (`features/domain-configuration.md`). A value that quietly
does not take effect is worse than one that is refused.

### "May this project use this service at all?"

That yes/no is a shape, not a one-off: state under `services/[<service>]/config/approval`
with a `status` and a `history`, one decision per project. It is written once, as
`service_use_approval()` in `opi/services/catalog/approval.py`, and a service that needs it
declares only what is being approved and what it means while it is not:

```python
APPROVAL = service_use_approval(
    ServiceType.SEND_EMAIL,
    label="E-mail versturen",
    activity="Het versturen van e-mail",
    consequence="Er is nog geen SMTP-account, geen netwerktoegang naar de relay en geen SMTP_-variabelen in deze deployment.",
)
```

It returns three things: `spec` for `config_approvals()`, `is_approved(project_data)` and
`ensure_requested(project_data)`. Hang **everything** the service switches on off that one
`is_approved`, so the parts can never disagree: send-email gates its account, its network
policy, its envFrom secret and its secret file on it. And keep the `consequence`: a service
that is switched on and silently does nothing is the fault this shape exists to prevent.

Note the split between blocking and enforcing: a user picking a rejected domain is stopped
at the form field, but the save gate accepts the state, otherwise an approver could not
record a revocation on a domain that is already in use. Enforcement happens at publication.

### "May this project set this value?"

De tweede vorm, `config_value_approval()` in hetzelfde bestand. Het besluit gaat niet over
de dienst maar over een WAARDE in zijn projectconfig, en een goedkeuring geldt voor de
waarde die is goedgekeurd: verandert die, dan ontstaat een nieuwe aanvraag. De toestand
staat onder de dienst, op `services/[<dienst>]/config/<veld>-approval`, met `status`, de
goedgekeurde `value` en `history`.

```python
APPROVAL = config_value_approval(
    ServiceType.REDIS,
    field="acl-key-prefix",
    label="Redis zonder sleutelprefix",
    activity="Redis gebruiken zonder sleutelprefix",
    consequence="De Redis-gebruiker houdt het prefix {deployment}-{project}: zolang er geen goedkeuring is.",
    required_when=lambda config: config.get("acl-key-prefix", True) is False,
)
```

Hij geeft dezelfde drie dingen terug als `service_use_approval`, en `is_approved` is ook
hier DE POORT: hij zegt of het veld in een stand staat die een besluit vraagt EN dat
besluit er is. Drie dingen horen erbij:

* zet het goedkeuringsveld op `PLATFORM_MANAGED` in je configmodel. Een project dat zijn
  eigen status mag schrijven heeft geen goedkeuring;
* `required_when` is ook wat de impliciete aanmelding leest (`requires_approval`), dus een
  dienst met deze vorm mag zich nog aanmelden zolang zijn standaardconfig de smalle stand
  is. Zie `features/impliciete-dienstselectie.md`;
* de dienstkaart in de wizard en de banner boven de popup-uitleg vragen
  `Service.enabling_needs_approval()`, niet of er een spec is: ze gaan over het AANZETTEN
  van de dienst, en een besluit over een configwaarde geldt pas bij die waarde. Een dienst
  met alleen deze vorm draagt dus geen "vereist goedkeuring" op zijn kaart.

Gaat het veld terug naar een stand die geen besluit vraagt, dan ruimt `ensure_requested`
het blok op. Een oordeel geldt alleen voor de stand waarvoor het gold: bleef het staan, dan
gold een oude goedkeuring opnieuw zodra het veld terugkwam, en weigerde
`validate_approval_decisions` daarna het opslaan omdat een `approved` die in de vorige
versie niet bestond niet van de goedkeuringsroute kan komen.

Bestaande bestanden die de waarde al droegen zijn een migratiestap, geen uitzondering in de
code: `approve_existing_acl_key_prefix_optout` (schemaversie 2.10) neemt zo'n stand over als
goedgekeurd, met `by: schema-migration` in de history.

### Dezelfde waarde, maar per deployment of per item

`config_value_approval` geldt voor het project als geheel. Staat dezelfde waarde op meer dan
een plek, dan is er per plek een besluit nodig, en daar zijn twee varianten voor. Alle drie
delen de regels (`_status_of_value`, `_record_value`, `_ensure_value_requested`): alleen de
plek van het blok verschilt, en elke variant heeft een eigen spec-key, want
`approval_specs()` dedupt op key.

| Functie | Het besluit gaat over | Waar het blok staat |
|---|---|---|
| `config_value_approval` | het project | `services/[<dienst>]/config/<veld>-approval` |
| `deployment_value_approval` | een deployment | `deployments[*]/services/[<dienst>]/config/<veld>-approval` |
| `config_item_value_approval` | een item uit een lijst in de projectconfig | `services/[<dienst>]/config/<veld>-approval/<item>` |

Bij `config_item_value_approval` staat het blok onder een map per itemnaam en niet op het
item zelf: `PLATFORM_MANAGED` dekt alleen een veld op het hoogste niveau van een configblok,
dus op het item zou een project zijn eigen verdict kunnen schrijven. De identiteit op de
aanvragenpagina is daar `<project>/<item>`; een itemnaam kan geen `/` bevatten, dus die
identiteit is eenduidig.

Send-email en de opslagdiensten gebruiken de eerste twee samen: het project zet een waarde
voor al zijn deployments, en een deployment die meer nodig heeft vraagt een eigen besluit dat
blijft staan als de projectwaarde later omlaag gaat. Zie `features/opslag-op-aanvraag.md` en
`opi/services/catalog/shared/storage_size.py`.

Een waarde-approval zet `requires_approval_for` op "nee": het AANZETTEN van de dienst vraagt
niets, alleen een waarde doet dat. Zonder dat zou `enabling_needs_approval()` True zijn en
zou een dienst zich niet meer impliciet kunnen inschrijven.

### De sleutel van een volume

Een opslagvolume heeft twee namen in omloop. Het renderpad sleutelt de PVC-naam en de
generatie op `generate_storage_name(mount-pad, index)`, waarbij de index de plek in de
VOLLEDIGE opslaglijst van het component is (beide diensten door elkaar). Backup en restore
gebruiken het `name`-veld uit de componentconfig. Alles rond de grootte gebruikt de eerste,
via `storage_size.mount_key()`, want de override staat in hetzelfde blok als de
clone-toestand. Dat die twee sleutels naast elkaar bestaan is bekend en staat op een eigen
kaartje. Een pad dat een volume bij zijn `name` kent en de grootte nodig heeft, vertaalt
die naam met `storage_size.mount_key_for_name()` en rekent niet zelf; backup en restore gaan
via `effective_persistent_size_by_name()`, dat die vertaling en de resolver in één doet.

## Adding a service

1. `ServiceType` member.
2. `catalog/<name>/__init__.py` with a `Service` subclass carrying its own `definition`, and
   one line in `SERVICES`. Variables it exposes go in `variables.py` in the same package.
3. Config? Add `config_model.py`, set `config_model` + `config_schema_version`, run
   `uv run python -m opi.services.config_schema`, commit the fragment. That model plus the
   editables are what BOTH the form and the API use; you write no endpoint and no second
   validator. See "One path for the form and the API".
4. **Decide the UI, explicitly, and write down the decision.** Two questions:
   - *May a user switch this on?* Then `hidden` stays `False` and the service gets a card in
     the services step. If not, set `hidden=True` **and say in the definition why**, so the
     next reader sees a choice instead of an oversight.
   - *Does it have settings a user should reach?* Then add `editables.py` + `visualizers.py`
     and implement the row for its layer: `config_component_layout()` for a component-level
     service (automatic), or a `FormSection` + `config_section_id` plus the four wiring steps
     for a project-level one. A user-selectable service without a config screen only works if
     it genuinely has nothing to configure.
5. **Write the explanation.** Add `catalog/<name>/help.md` and point `help_template` at
   `"<name>/help.md"`. Follow the shape of the existing ones: one paragraph *what is it*
   in plain language, *Wanneer gebruik je dit?* as a list of recognisable situations, and
   *Wat wordt er ingesteld?* with what happens technically and which other services come
   along. A system service has no "when do you use this" - explain instead that it always
   runs and what it does for the user. The icon and colour come from the definition, not
   from the text. The markdown supported is `#`, `##`, paragraphs, `- ` bullets and
   `**bold**`, and nothing else.
6. Provisions resources? Override `provision`, set `provision_order`, delegate to a manager.
7. Server-side resources to clean up? Set `cleanup_manager_key`, and
   `project_cleanup_manager_key` when something of yours outlives the deployments.
8. Manifest contribution? `manifest_secret_class` for the simple case, otherwise override
   `contribute_manifest_context` / `build_secret_files` and set `manifest_order`.
9. Needs approval? Add `ApprovalSpec`s from `config_approvals(layer)`.
9b. **Decide whether it may enrol itself.** Someone binding your service to a component
   without having selected it at project level gets an error by default. If the service has
   nothing to decide at project level, set `allows_implicit_project_selection = True` (and
   `implicit_project_config()` if a bare selection is not enough) and record the reason in
   the table in `features/impliciete-dienstselectie.md`. If it does need a decision, leave
   it alone and record *that* -- a service that enrols itself with an invented default is
   worse than an error message.
10. Walk the UI you claim to have built: open `/projects/<name>/modal-wizard/modal-edit-services`
   and the create wizard, and check the card, the config step and the modal button are really
   there. "The code is complete" and "a user can reach it" are two different statements.

Behaviour, component-level fields and the global schema `$defs` need no generic-code edits: if
you find yourself special-casing your service there, the hook you need is probably missing and
adding it beats the special case. A **project-level** config screen is today's exception, and
its four wiring points are listed under "Forms and wizard screens".

## Traps

- **A filtered card is not validation.** A service that only some clusters can deliver
  answers `available_on_cluster`, and BOTH consumers matter: the wizard leaves the card
  out, and `validate_service_availability` (`opi/services/project_validation.py`) refuses
  the save. The API and a hand-written project file never pass a card at all. vlam is the
  first inhabitant.
- **A replaced service is not an unavailable one.** `available_on_cluster` is all-or-nothing
  and refuses a project that already exists; a service that is merely SUPERSEDED declares
  `replaced_by` instead, and then the two readers above are softer: the card goes only for a
  project that does not have it yet, and the refusal hits only a project that is getting
  it new (measured against `previous`; a new deployment in a project that has it is fine). `minio-storage` to `seaweedfs-storage` is the first
  inhabitant. Do not reach for `superseded_by_component_details` for this: that is a fact on
  the deployment card about a component, not about the catalog.
- **A registered service has no UI.** The registry drives behaviour, not screens. A service
  without form hooks is invisible in the wizard, and `hidden=True` removes even its card.
  Neither is reported by any test, because "no UI" is a valid configuration for some services.
- **The four config layers each have their own wiring.** Only the component layer is collected
  automatically. A project-level section also needs registering in `wizard_sections.py`, adding
  to the flows in `flows.py`, a modal `FormFlow` when you declared `modal_flow_id`, and a
  regenerated flow snapshot.
- **The form and the API are one path, and it is easy to fork by accident.** Writing a
  small endpoint "just for this service", or a check that only the form runs, gives two
  behaviours that drift silently: a form that writes what the API rejects, or an API that
  writes what the form cannot show. The declarations (editables + `config_model`) are the
  single source; a deliberate difference is declared with `api_actions()`.
- **Identity via `service_entry_name`, always.** See the entry forms above.
- **A services list is a selection set.** A name may appear at most once, at every level.
  `validate_project_structure` rejects a duplicate; the wizard merge folds entries so one
  cannot arise.
- **Do not seed a service's config defaults onto something that has not selected it.** The
  `{K}` path filter materialises the service into the list as a side effect, so a default
  quietly turns into a selection. The one service that WANTS this says so with
  `component_selection_follows_config`, and then only in one direction (see above).
- **Provisioning is replay-safe by contract**, and so is manifest generation.
- **Keep the catalog import-light.** Import forms, managers and connectors inside the method
  that needs them, not at module scope.

## Guardrails

```bash
cd operations-manager/python
uv run pytest tests/test_service_providers.py tests/test_service_config_schema.py \
              tests/test_service_help.py \
              tests/test_golden_manifests.py tests/test_flow_registry_snapshot.py -q
uv run ruff check . --fix && uv run ruff format . && task typecheck
```

| Test | Fails when |
|---|---|
| `test_service_providers.py` | A `ServiceType` has no service, the registry has extras, a definition drifted, or the provisioning/cleanup/manifest contract changed |
| `test_service_config_schema.py` | A config model and its committed schema fragment diverge |
| `test_service_help.py` | A service has no `help_template`, its file is missing or does not render, or a template stopped using the `service_block` macro |
| `test_golden_manifests.py` | Rendered manifests changed |
| `test_flow_registry_snapshot.py` | The registry-derived flow and section dicts changed |

## Related

- `features/service-provider-registry.md` - why the registry exists and what it replaced
- `features/components-services-deployments.md` - the Project / Service / Component / Deployment model
- `features/image-registries.md` - how an image gets its registry and pull-secret (this replaced the manifest-extension pipeline; the old doc is in `archive/manifest-extension-pipeline.md`)
- `operations-manager/CLAUDE.md` - module map and code style
