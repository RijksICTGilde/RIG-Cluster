# YAML Diff-Driven Deletion & Resource Cleanup

> The whole of the deletion paths, with the invariants and the October 2026 cases, is mapped in [`features/futures/verwijderpaden-in-kaart.md`](futures/verwijderpaden-in-kaart.md).

## What It Is

When a user removes a deployment or a service from their project YAML file, the system automatically detects the change and cleans up the associated infrastructure resources. Persistent data resources (databases, MinIO buckets) are protected by a two-phase deletion process with a configurable grace period, allowing accident recovery via git revert.

## How It Works

### Change Detection

The existing `ProjectFileHandler.analyze_project_changes()` pipeline uses DeepDiff to compare previous and current YAML versions. The `_analyze_deployment_changes()` method categorizes changes into added/changed/deleted buckets.

**Bug fix**: A regex bug in `_parse_deepdiff_path()` previously caused all list-based deletions to be silently dropped because DeepDiff reports list removals as `root['deployments'][1]` which was not being converted to `deployments.1` dot notation.

### Two-Phase Deletion

When a deployment is removed from YAML:

1. **Immediate deletion** (ephemeral resources):
   - ArgoCD application files and AppProject files
   - Repository secret files
   - Keycloak clients
   - Redis ACL users
   - Deployment manifests from git repositories
   - Subdomain registrations

2. **Mark for deferred deletion** (persistent data resources):
   - PostgreSQL databases and users
   - MinIO buckets, users, and policies
   - Backup data (Kopia snapshots for the deployment)
   - Namespaces containing persistent resources

### Service-Level Change Detection

When a deployment *survives* a YAML change but one or more services are removed from it (e.g., `postgresql-database` dropped from a component's `uses-services`), the system detects the removal and triggers the same cleanup flow.

Each `ServiceDefinition` declares a `cleanup_strategy`:

| Strategy | Services | Behavior |
|----------|----------|----------|
| `deferred` | postgresql-database, namespace-postgresql-database, minio-storage, persistent-storage | Mark for deferred deletion (data is precious) |
| `immediate` | redis, namespace-redis, keycloak | Delete right away (ephemeral/recreatable) |
| `none` | publish-on-web, authorization-wall, temp-storage | No server-side resources to clean up |

Each service manager owns its cleanup logic via `handle_service_removal()`, which decides internally whether to mark or delete based on the availability of a `MarkedForDeletionService`. The orchestrator (`cleanup_removed_services_from_yaml_change`) iterates cleanable services, detects removals using `deployment_uses_service()`, and delegates to the appropriate manager.

### PVC Deferred Deletion (GitOps-based)

PVCs require special handling because they are managed by ArgoCD through manifest files in git. Unlike databases and buckets (which are external resources deleted via connectors), PVCs are deleted by removing their manifest - ArgoCD then prunes the Kubernetes resource.

**Mark phase** (`PVCManager.handle_service_removal`):
1. The PVC manifest file is **renamed** with a `.marked-for-deletion.yaml` suffix (e.g., `webapp-data-pvc.yaml` → `webapp-data-pvc.marked-for-deletion.yaml`)
2. The renamed file stays in the kustomize directory - ArgoCD keeps syncing it, so the PVC stays alive
3. Normal manifest generation won't touch the renamed file (it uses different filenames)
4. A record is inserted into `marked_for_deletion` with the exact filename and deployment path in metadata

**Recovery phase** (`PVCManager.create_pvc_manifests_for_component`):

If the same storage is re-added before the purge, the PVC comes back. When OPI regenerates
the PVC manifest it would write `webapp-data-pvc.yaml` next to the leftover
`webapp-data-pvc.marked-for-deletion.yaml`, leaving two files with the **same** PVC resource
identity in `kustomization.yaml` - which makes kustomize refuse to render the whole
deployment. So the marked twin is cancelled at recreation time:

1. The `.marked-for-deletion.yaml` twin of the manifest being written is removed (this is the
   hard requirement that repairs the render). The live volume is unaffected: ArgoCD re-adopts
   the existing PVC through the restored plain manifest, so nothing is pruned.
2. The `marked_for_deletion` rows are reconciled against the files on disk. The **file is the
   source of truth**: any `pvc` mark for this `(project, deployment, cluster)` whose
   `.marked-for-deletion.yaml` no longer exists is deleted. A sibling storage that is still
   genuinely marked (its file is still present) is left untouched.

As a failsafe against any leftover duplicate identity from other sources, `create_
kustomization_files` scans the on-disk manifests and raises before commit/push if two files
declare the same `(apiVersion, kind, namespace, name)`.

**Purge phase** (reconciliation `_purge_pvc`):
1. After the grace period, the reconciliation job loads the project via `ProjectManager`
2. Checks out the deployment git repo
3. Deletes the `.marked-for-deletion.yaml` file
4. Regenerates `kustomization.yaml` (so the file is no longer listed as a resource)
5. Commits and pushes - ArgoCD syncs and prunes the PVC

> Note: the reconciliation job is only run on demand via the admin API (see below); it is not
> scheduled. A marked PVC therefore stays until the storage is re-added (recovery phase above)
> or the mark/file is cleaned up by hand or a manual reconciliation run.

### Reconciliation

A reconciliation job can be triggered via the admin API:
- Compares expected resources (from project YAMLs) against marked resources
- Purges resources that are both marked AND past the grace period
- Unmarks resources that reappear in project YAMLs (git revert recovery)

### Admin API

The admin router (`/api/v2/admin/`) provides manual control over the cleanup lifecycle. Authenticated with the bearer token of a platform admin, and all of them want a fresh step-up (`POST /api/v2/step-up`); see `features/platformbeheer-via-de-api.md`.

| Endpoint | Method | Description | step-up |
|----------|--------|-------------|-----|
| `/api/v2/admin/marked-for-deletion` | GET | List marked resources (filterable by `project_name`) | yes |
| `/api/v2/admin/cleanup/trigger` | POST | Purge expired marks for a specific project | yes |
| `/api/v2/admin/reconciliation/trigger` | POST | Run full reconciliation cycle | yes |
| `/api/v2/admin/marked-for-deletion/{mark_id}` | DELETE | Cancel a specific scheduled deletion | yes |

Both trigger endpoints default to `dry_run=true` for safety. The cleanup endpoint works by `project_name` from the database, so it can clean up resources even after a project has been removed.

## Configuration

| Setting | Default | Description |
|---------|---------|-------------|
| `DELETION_GRACE_PERIOD_DAYS` | `7` | Days before marked resources are eligible for purging |

## Database Schema

The `marked_for_deletion` table tracks resources awaiting deferred deletion:

| Column | Type | Description |
|--------|------|-------------|
| `id` | UUID | Primary key |
| `resource_type` | VARCHAR(50) | e.g., `postgresql_database`, `minio_bucket`, `namespace` |
| `resource_name` | VARCHAR(255) | Name of the resource |
| `project_name` | VARCHAR(255) | Owning project |
| `deployment_name` | VARCHAR(255) | Owning deployment |
| `cluster` | VARCHAR(100) | Target cluster |
| `marked_at` | TIMESTAMPTZ | When the resource was first marked |
| `metadata` | JSONB | Additional info needed for deletion (server, namespace, etc.) |

A unique index on `(resource_type, resource_name, cluster)` prevents duplicate marks.

## Resource Types

| Type | Example Name | Metadata |
|------|-------------|----------|
| `postgresql_database` | `myproject_staging` | `{"server": "postgresql.kind"}` |
| `postgresql_database` (kloongeneratie) | `myproject_staging_v1` | `{"server": "postgresql.kind"}` |
| `postgresql_user` | `myproject_staging` | `{"server": "postgresql.kind"}` |
| `postgresql_user` (read-only rol) | `myproject_staging_ro` | `{"server": "postgresql.kind", "readonly_of": "myproject_staging"}` |
| `minio_bucket` | `myproject-staging` | `{"server_alias": "minio"}` |
| `minio_user` | `myproject_staging` | `{"server_alias": "minio"}` |
| `minio_policy` | `myproject_staging-myproject-staging-policy` | `{"server_alias": "minio"}` |
| `backup_data` | `backup-rig-myproject-local/local/rig-myproject` | `{"s3_bucket": "...", "s3_prefix": "...", "kopia_password": "...", "namespace": "..."}` |
| `namespace` | `rig-myproject` | `{"has_marked_pvcs": true}` |

## Kloondatabases en hun gebruiker

Een `forceClone` of een half afgebroken kloon laat een generatie achter
(`myproject_staging_v1`, `_v2`). Die databases horen bij dezelfde deployment, dus het
markeerpad markeert elke generatie die op de server staat, naast de basisnaam en de
gebruiker.

PostgreSQL weigert `DROP USER` zolang de rol nog een database bezit, dus een gebruiker gaat
pas weg als al zijn databases weg zijn. Vindt de nachtrun bij een verlopen gebruikersmark nog
databases van die gebruiker, dan markeert hij ze zelf, mits ze aan alle eisen voldoen: de
gebruiker is de eigenaar, de naam is de gebruikersnaam zelf of `<gebruikersnaam>_v<cijfers>`,
de database staat niet in de expected set en heeft nog geen mark. Zo'n mark krijgt zijn eigen
grace period en is dus terug te halen. De gebruiker blijft die run staan, zonder fout, onder
`waiting` in de samenvatting. Een database die niet aan de eisen voldoet wordt nooit
aangeraakt: de gebruiker blijft dan met een waarschuwing wachten tot een mens kijkt.

Naast de gebruiker heeft elke deployment een read-only rol, `<gebruikersnaam>_ro`. Het
markeerpad markeert die altijd mee, als `postgresql_user` met `readonly_of` in de metadata.
Zijn SELECT-rechten staan in de databases van de eigenaar, dus de purge zet hem achter de
eigenaar: bestaat die rol nog en is hij deze run niet gepurged, dan blijft de read-only rol
staan onder `waiting` met `waiting_for: owner`, zonder fout. Heeft de rol nog actieve
verbindingen, dan weigert de purge hem net als bij een database: de mark blijft staan, de
rol komt onder `refused` en een mens kijkt ernaar.

## Accident Recovery

If a deployment is accidentally removed from YAML and the user reverts the git commit:
- For database/MinIO resources, the reconciliation job detects the resource is back in the
  expected set and automatically unmarks it, preserving all data.
- For PVCs, recovery happens at manifest regeneration instead of via the reconciliation job
  (PVCs are not in the expected-set builder): re-adding the storage removes the marked twin
  and clears the stale mark (see the recovery phase above).
- No data is lost as long as the revert happens within the grace period.

## Dependencies

- PostgreSQL database (same instance as `async_tasks` and `subdomain_registry`)
- Alembic migration `002_add_marked_for_deletion`
- DeepDiff for YAML change detection

## Files

| File | Purpose |
|------|---------|
| `opi/services/project_file_handler.py` | Fixed path parsing for numeric indices |
| `opi/core/marked_for_deletion_schema.py` | SQL schema for the table |
| `opi/services/marked_for_deletion_service.py` | CRUD service layer |
| `opi/migrations/versions/002_add_marked_for_deletion.py` | Alembic migration |
| `opi/services/services.py` | `cleanup_strategy` on `ServiceDefinition` |
| `opi/manager/database_manager.py` | `handle_service_removal()` for PostgreSQL |
| `opi/manager/minio_manager.py` | `handle_service_removal()` for MinIO |
| `opi/manager/redis_manager.py` | `handle_service_removal()` for Redis |
| `opi/manager/keycloak_manager.py` | `handle_service_removal()` for Keycloak |
| `opi/manager/project/deployment_removal.py` | `remove_deployment()`, the one removal path; the YAML edit is `RemovalTrigger.PROJECT_FILE_EDIT` |
| `opi/manager/delete_project_manager.py` | `cleanup_removed_services_from_yaml_change()` |
| `opi/jobs/reconciliation.py` | Reconciliation job: compares expected vs marked resources |
| `opi/api/admin_router.py` | Admin API endpoints for cleanup and reconciliation |
| `opi/manager/project_manager.py` | Wired deletion + service removal into `process_project_from_git()` |
| `opi/jobs/reconciliation.py` | Reconciliation job with backup purge support |
| `opi/api/admin_router.py` | Admin API endpoints for cleanup and reconciliation |
| `opi/http/auth/user_token_auth.py` | `validate_platform_admin_token` decorator |
| `opi/core/config.py` | `DELETION_GRACE_PERIOD_DAYS` setting |
