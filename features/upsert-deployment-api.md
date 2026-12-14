# Upsert Deployment API

The upsert deployment API (`POST /api/v2/projects/{project_name}/:upsert-deployment`) creates or updates deployments within an existing project. It is the primary mechanism used by CI/CD pipelines to deploy preview environments and update running deployments.

## How It Works

The API has two modes depending on whether the deployment already exists:

### Create (deployment does not exist)

When the deployment name is new, a deployment entry is added to the project YAML. The caller provides:

- `deploymentName` - name for the new deployment
- `components` - list of `{reference, image}` pairs, each optionally with `env_vars`
- `cloneFrom` (optional) - source deployment to clone configuration from

**Only the provided components are included.** If the source deployment has 3 components but the API call only sends 1, the new deployment will only contain that 1 component. This is by design: CI/CD pipelines typically only build one component per PR.

### Update (deployment already exists)

When the deployment exists, component images are updated in place:

- **Existing component**: image is updated to the new value
- **New component**: if a component reference is sent that doesn't exist in the deployment yet, it is **added** to the deployment
- Components not mentioned in the request are left unchanged
- **`env_vars`**: the names sent are set on that component inside this deployment, the rest stay

This means you can incrementally add components to a deployment by sending updates for them.

### Env vars in the same call

A component may carry `env_vars`, a map of name to value. Those variables are set on the
component inside this deployment, so a new image and the configuration it needs travel in
one call: one commit in `zad-projects`, one rollout, and never a pod running the new image
on the old configuration.

- **Setting, not replacing.** The names sent are set or replaced; the names already there
  stay. A pipeline that sends one variable does not empty the rest, which would not show in
  an encrypted diff.
- **Removing goes elsewhere.** An empty value is a valid env var, so there is no way to
  remove one here. Use `DELETE .../services/user-env-vars/values/deployment/{deployment_name}/component/{component_name}`
  (see [component-values-api.md](component-values-api.md)).
- **Stored encrypted, never read back.** The whole set is one AGE block under
  `user-env-vars` on the deployment component. A `GET` on the values endpoint shows the
  names, with `***` as the value.
- **Only the deployment-component layer.** The component catalogue keeps its own values,
  which the values endpoints and the portal window write.
- **Idempotent.** The same call twice gives the same result, and the second time
  `changed: false` and no commit: the stored set is compared after decryption, because AGE
  encrypts differently every time.
- **Rights.** On top of writing the deployment this asks for `service.write-values`, the
  right the values endpoints ask for, and on a production deployment for a fresh second
  factor. A pipeline with `ops-ci` may therefore replace an image on production, but not
  send `env_vars` along; those go through `ops`.
- **Refused up front.** A name that cannot be an environment variable, or a value with a
  newline, a null byte, edge whitespace or surrounding quotes, is a 422 before anything is
  written. The message names the key, never the value.

## Clone-From Behavior

When `cloneFrom` is specified on create, the following properties are copied from the source deployment:

| Copied | Not Copied |
|---|---|
| `cluster` | `name` |
| `namespace` | `components` |
| `repository` | `subdomain` |
| `configuration` | `base-domain` |
| `services` (incl. `domain-format`) | `domain-mode` |
| (other custom fields) | `issuer`, `root-component`, `expose-component-on-bare-domain` |

### Why custom domain fields are excluded

The `base-domain`, `domain-mode`, and `issuer` fields configure a custom domain with DNS and TLS certificates. Cloned deployments (typically PR previews) should use the default cluster domain instead of inheriting the source's custom domain setup. This avoids:

- DNS conflicts between source and clone
- Unnecessary Let's Encrypt certificate issuance for temporary deployments
- Coupling preview deployments to production domain configuration

### Why domain-format is not excluded

`domain-format` names no hostname, so it cannot collide: it is inherited, except for the formats that need the name that was just dropped (dotted ones, and the ones that interpolate `{subdomain}`). See `features/kloon-erft-de-vorm-van-het-webadres.md`.

### Subdomain heuristic

While `subdomain` is excluded from the general clone, there is one exception: if the source deployment's `subdomain` matches its `name` (e.g., deployment `regelrecht` with `subdomain: regelrecht`), the clone automatically gets `subdomain` set to the new deployment name. This preserves the shared-hostname pattern where components use paths to differentiate (e.g., `pr129.cluster.domain/editor` and `pr129.cluster.domain/upload`) instead of each getting a separate hostname.

## API Request

```bash
curl -X POST "https://operations-manager/api/v2/projects/my-project/:upsert-deployment" \
  -H "Content-Type: application/json" \
  -H "X-API-Key: <project-api-key>" \
  -d '{
    "deploymentName": "pr-123",
    "components": [
      {"reference": "frontend", "image": "ghcr.io/org/app:pr-123"}
    ],
    "cloneFrom": "production",
    "forceClone": false
  }'
```

### Parameters

| Field | Type | Required | Description |
|---|---|---|---|
| `deploymentName` | string | yes | Name of the deployment (lowercase, hyphens allowed; `project` is reserved) |
| `components` | list | yes | Components with their image references, each optionally with `env_vars` |
| `components[].env_vars` | object | null | Name to value, set on this component inside this deployment; stored encrypted, not readable back |
| `cloneFrom` | string | null | Source deployment to clone config from (only on create, or if `forceClone` is true) |
| `forceClone` | boolean | false | Re-clone even if the deployment already exists |

### Response

- `201` - deployment was created
- `200` - deployment was updated
- `422` - the deployment could not be saved; the body holds `{"errors": [...]}`
- Response includes deployment URLs and processing status

#### 422: het webadres is al van een andere deployment

Twee deployments van een project kunnen geen hostnaam delen. Een upsert die een deployment
op het webadres van een andere deployment zet, wordt geweigerd:

```json
{
  "errors": [
    "Project 'demo': Deployment 'b' krijgt het webadres 'proef.mijn-app.nl', en dat heeft deployment 'a' van dit project al. Twee deployments kunnen geen webadres delen: kies een domeinvorm met de deploymentnaam erin, of een ander subdomein."
  ]
}
```

Een preview-deployment per PR gebruikt daarom een vorm met de deploymentnaam erin, zoals
`deployment-subdomain`. Zie `features/domain-format.md`.

## Examples

### PR preview with single component

A CI pipeline building only the frontend:

```json
{
  "deploymentName": "pr-42",
  "components": [
    {"reference": "frontend", "image": "ghcr.io/org/frontend:pr-42"}
  ],
  "cloneFrom": "production"
}
```

Result: deployment `pr-42` is created with only `frontend`. Other components from `production` (e.g., `backend`, `worker`) are **not** included.

### Adding a missing component later

To add the backend component to the existing `pr-42` deployment:

```json
{
  "deploymentName": "pr-42",
  "components": [
    {"reference": "backend", "image": "ghcr.io/org/backend:pr-42"}
  ]
}
```

Result: `backend` is added to the existing deployment. The `frontend` component remains unchanged.

### Updating an image

```json
{
  "deploymentName": "pr-42",
  "components": [
    {"reference": "frontend", "image": "ghcr.io/org/frontend:pr-42-v2"}
  ]
}
```

Result: only the `frontend` image is updated. All other components and configuration remain unchanged.

### A new image with the configuration it needs

```json
{
  "deploymentName": "pr-42",
  "components": [
    {
      "reference": "frontend",
      "image": "ghcr.io/org/frontend:pr-42-v3",
      "env_vars": {"FEATURE_X": "on", "API_TIMEOUT": "30"}
    }
  ]
}
```

Result: the image and both variables are written in one commit and rolled out together.
A later call sending only `{"API_TIMEOUT": "60"}` leaves `FEATURE_X` as it is.
