# API Editable Validation

## What it is

Reuses the editable validation system (`opi/forms/editables/`) for API endpoint input validation. This ensures that API endpoints enforce the same business rules (field patterns, allowed values, data conversion) as the web form pipeline.

## How it works

### Data-only pipeline (`opi/forms/editables/engine.py`)

Operates on raw `Editable` objects without any UI dependency:

- **`validate_field(editable, value)`** - runs required check + validator for a single field
- **`validate_fields(field_map, editables)`** - validates a dict of `{field_name: value}` against matching editables
- **`convert_fields(field_map, editables)`** - applies `converter.write()` to each value
- **`enforce_rules(data, enforcers, context)`** - runs business rule enforcers

Since RC-530 these four functions live in the engine, next to the merge they feed. The
engine is the whole road from a submission to the dict that goes to the store, and an API
route reaches it through `opi/http/project_edit.py`:
`ApiEntrance` names the fields, the flow and the commit message, and `edit_project_file`
validates, converts, merges, weighs and saves. See `features/project-wijzigen-een-pad.md`.

### API validation profiles (`opi/api/validation.py`)

Maps API operations to their relevant editables. A route that moved to an `ApiEntrance`
hands its profile to the entrance as its `fields` map, so the same table is now the field
map of the engine rather than a validation layer beside it:

| Profile | Fields Validated | Used as |
|---------|-----------------|---------|
| `ADD_COMPONENT_VALIDATORS` | name, description, image, path, rewrite, cpu_limit, memory_limit, env_vars | the entrance's field map |
| `UPDATE_COMPONENT_VALIDATORS` | description, path, rewrite, cpu_limit, memory_limit | the entrance's field map |
| `ADD_COMPONENT_TO_DEPLOYMENT_VALIDATORS` | component_name, image | the entrance's field map |
| `UPDATE_IMAGE_VALIDATORS` | newImageUrl | `validate_api_payload` on the route |
| `UPSERT_DEPLOYMENT_VALIDATORS` | deploymentName | `validate_api_payload` on the route |
| `CREATE_PROJECT_DOMAIN_VALIDATORS` | domain_format, subdomain, base_domain, deployment_name | `validate_api_payload` on the route |

The `validate_api_payload()` helper validates a Pydantic model dict and raises `HTTPException(422)` with structured field errors on failure. It stays for the routes that still write their own way; the error shape is the same either way, because `edit_project_file` builds it from the same three engine functions.

### Error Response Format

```json
{
  "detail": {
    "field_errors": {
      "name": ["Moet beginnen met een kleine letter en mag alleen kleine letters en cijfers bevatten"],
      "image": ["Container image moet volledig in kleine letters zijn"]
    },
    "errors": ["Business rule violated"]
  }
}
```

## Integrated Endpoints

Validation is applied on the v2 routes (`/api/v2/`); the mutating v1 routes are gone since RC-530:

- `POST /projects/{name}/components` - add_component, through its `ApiEntrance`
- `PATCH /projects/{name}/components/{component}` - update_component, through its `ApiEntrance`
- `POST /projects/{name}/deployments/{dep}/components` - add_component_to_deployment, through its `ApiEntrance`
- `POST /projects/{name}/:upsert-deployment` - upsert_deployment, through its `ApiEntrance`.
  The image of every component stays on the route: those sit in a list, which has no field
  of its own in a field map.
- `PUT /projects/{name}/deployments/{dep}/image` - update_image, through its `ApiEntrance`
- `POST /api/v1/projects/{name}/images/push` - the same entrance for the image it pushed

The generated service-config, values and attachment-action routes validate through their
own declarations (the service's config model, `config_editables(layer)` and
`ServiceAction.editables_for(verb)`), not through a profile here.

## What it validates that Pydantic alone does not

| Field | Pydantic | Editable Validator |
|-------|----------|-------------------|
| Component name | max_length=63 | Max 63 chars, lowercase letters + digits + hyphens, starts with a letter, does not end with a hyphen |
| Image URL | max_length=512 | Must be fully lowercase, no spaces |
| Path | max_length=256 | Must start with `/`, no spaces |
| CPU limit | max_length=16 | Must be one of `500m`, `1` |
| Memory limit | max_length=16 | Must be one of `512Mi`, `768Mi`, `1Gi` |
| Deployment name | max_length=63 | Must be valid slug format |
| Env vars | max_length=65536 | Must be valid `KEY=value` format |
