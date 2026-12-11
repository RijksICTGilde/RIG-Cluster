# Ephemeral Database Console

On-request, auto-expiring web database client (pgweb or dbgate) for a single
deployment's PostgreSQL database. A project member opens it from the project
page, works for up to an hour, and OPI tears it down automatically. It is a
temporary, self-service alternative to port-forwarding or handing out database
credentials.

## What it is

When a member starts a console, OPI provisions a small bundle in the project's
namespace, **directly via kubectl (outside git/ArgoCD)**:

- a **Pod** running the chosen tool (pgweb or dbgate), fronted by the existing
  oauth2-proxy "auth wall" sidecar;
- a **Service** + **Ingress** on a temporary hostname `dbconsole-<id>.<base>`;
- a **Secret** (DB connection + OIDC client secret + cookie secret) and a
  **ConfigMap** holding the allowed-email list and the sign-in page;
- a dedicated **Keycloak OIDC client** in the ZAD realm.

Access control matches the platform model: Keycloak only authenticates (any ZAD
user can log in); the auth wall's `--authenticated-emails-file` restricts access
to the members who may START this console themselves. The list is the outcome of
the same weighing as the start button (`members_allowed` in
`opi/services/project_roles.py`): `database.console` for a read console,
`database.console.write` for a write console, both on THIS deployment, plus the
person who started it. oauth2-proxy and the tool have no roles of their own, so a
member who may not start a console does not reach a running one either: a `viewer`
is on no list, and on a production deployment a `developer` is on neither.

A grant that asks for a fresh step-up puts nobody on the list: the step-up of the
member who started a write console on production authorises that member, not a
second ops member who would otherwise walk into the running console without a
second factor. So that list holds exactly its opener, for the TTL. The link
"Console openen" in the modal weighs the same list, so it never promises access
that oauth2-proxy then refuses.

In production the ingress also inherits the VPN-only `ip_whitelist`, so the console is
VPN-gated **and** oauth2-gated **and** email-list-gated.

The console pod carries the **target deployment's `deployment` label**, so the
existing tenant NetworkPolicy already permits its egress to PostgreSQL; no new
network policy is created.

## How to use it

1. Open a project, select a deployment, scroll to the **Acties** section.
2. In the **Databaseconsole** card pick a tool and then the button for what you
   need: **Alleen lezen** or **Lezen en schrijven**. Each button only shows when
   your roles open it on THIS deployment.
3. Click **Console openen** to open the tool in a new tab and log in via Keycloak.
   The link only shows for a role that may start this kind of console itself.
4. The console disappears automatically at expiry, or click **Console stoppen**.

Only one console can be active per deployment at a time.

## Alleen lezen vs lezen en schrijven

- **Alleen lezen** connects as the deployment's persistent read-only role
  (`<user>_ro`): `CONNECT` + `USAGE` + `SELECT` only. That is the real boundary;
  the tool's own read-only flag is only a convenience hint. Without that role the
  console refuses to open rather than falling back to the read-write user; a
  deployment provisioned before RC-426 gets the role at its next reprocess.
- **Lezen en schrijven** connects as the deployment's own database user, so it can
  do whatever the application can do. Only pgweb offers it: dbgate reads its
  connection out of separate environment variables, and those carry no session
  settings.
- A query in read-only mode is also bounded by the role's own `statement_timeout`
  of 5 minutes, because an ad-hoc query in the console is the classic noisy
  neighbour on the shared server. See `features/postgresql-connection-limits.md`.

### Who may open which

Weighed per DEPLOYMENT, not against the project's highest marking, so a developer
in a project that has production can still open a console on a deployment that is
not production.

| | niet-productie | productie |
|---|---|---|
| `database.console` (lezen) | developer | ops |
| `database.console.write` (schrijven) | developer | ops, met een verse step-up |

## Session settings and what you notice

Every console connection carries these as PostgreSQL `options`, not as a role
setting: both roles are used by the application too, and that may notice nothing
of this.

| Setting | Value | Why |
|---|---|---|
| `idle_in_transaction_session_timeout` | 60s | A forgotten `BEGIN` releases its locks by itself. |
| `statement_timeout` | 60s | A query in the console does not run for minutes. |
| `lock_timeout` | 5s (writing only) | A write console never blocks the application for long. |

pgweb runs every query over one `database/sql` pool, and Go does not notice that a
connection came back from a failed transaction. So after a statement that aborts a
transaction (`BEGIN`, then a statement PostgreSQL refuses), every following query
fails with `25P02 current transaction is aborted`.

Measured on the sandbox (RC-541): the console heals itself, but only after a full
minute in which the user tries NOTHING. `idle_in_transaction_session_timeout`
measures the time since the last statement, so every retry restarts it; polling
every 10 seconds kept the console broken for two and a half minutes, while the
first query after 75 seconds of silence succeeded. A `ROLLBACK` through pgweb's
query API does not clear it either. So the advice, and what the modal says: close a
transaction with `COMMIT` or `ROLLBACK`, and if it went wrong, wait a minute without
trying anything; if it stays stuck, stop the console and start a new one.

## The schemas the console sees

No `search_path` is set on the console connection, so the role's own default
search_path holds: the schemas from the project file, in their order, with
`public` last. On top of that, at every processing round the read-only role gets
`SELECT` on:

- every schema from the project file (the default one plus the extra schemas);
- every schema in the database that the deployment's own database user OWNS, so a
  schema the application created itself is readable too (`list_schemas_owned_by`);
- whatever the application creates LATER in those schemas, through
  `ALTER DEFAULT PRIVILEGES FOR ROLE <app user>`. Without `FOR ROLE` the default
  privileges only cover what ZAD's own connection creates, which left a table the
  application made itself unreadable until the next processing round.

## Lifecycle

- A background **reaper** (in the OPI lifespan) sweeps every
  `DB_CONSOLE_REAP_INTERVAL_SECONDS` and tears down expired bundles (Pod,
  Service, Ingress, Secret, ConfigMaps and the Keycloak client; the read-only role
  is persistent and stays). It reads all state from cluster labels/annotations, so it is
  restart-safe and also garbage-collects orphaned `dbconsole-*` OIDC clients.
- Each Pod additionally sets `activeDeadlineSeconds` to the TTL as a hard
  self-terminate backstop if the reaper is ever down.

## Configuration (`opi/core/config.py`)

| Setting | Default | Purpose |
|---|---|---|
| `DB_CONSOLE_ENABLED` | `true` | Master switch (gates the reaper and the routes). |
| `DB_CONSOLE_TTL_SECONDS` | `3600` | Session lifetime. |
| `DB_CONSOLE_REAP_INTERVAL_SECONDS` | `60` | Reaper sweep interval. |
| `DB_CONSOLE_PGWEB_IMAGE` | `sosedoff/pgweb:0.16.2` | pgweb image. |
| `DB_CONSOLE_DBGATE_IMAGE` | `dbgate/dbgate:6.6.1` | dbgate image. |

> **Production**: override the image settings with a mirror reachable on the
> cluster (e.g. `rcr.rijksapps.nl/...`); docker.io/ghcr are blocked on ODCN.

TLS uses the cluster's default/wildcard ingress certificate (the ingress emits
`tls: - {}`), so ephemeral hostnames do not issue per-host certificates.

## Dependencies / requirements

- The platform OIDC discovery URL (`OIDC_DISCOVERY_URL`) must be configured; the
  console authenticates against that (ZAD) realm.
- The target deployment must have a PostgreSQL database (a `<deployment>-database`
  secret). Namespace-dedicated databases use the `<project>-postgres-superuser`
  secret to provision the read-only role.
- The cluster's default ingress certificate must cover the app base domain.

## Key files

- `opi/manager/db_console_manager.py` - provisioning + teardown orchestration.
- `opi/runtime/periodic/db_console_reaper.py` - TTL reaper + orphan-client GC (lifespan).
- `opi/services/catalog/shared/db_console.py` - the start (read and write), status and
  stop routes behind the role gate,
  mounted through `DatabasePagesMixin.web_routers()`; the modal template sits next to it.
- `manifests/db-console-pod.yaml.jinja`, `db-console-secret.yaml.jinja`,
  `db-console-emails-configmap.yaml.jinja` - the bundle.
- `manifests/sidecar-authorization-wall.yaml.jinja` - now switches to
  `--authenticated-emails-file` when an emails ConfigMap is provided (backward
  compatible: normal deployments keep `--email-domain=*`).
- `opi/connectors/postgres.py` - `grant_readonly_on_schema`, `list_schemas_owned_by`.
- `opi/connectors/keycloak.py` - `delete_oidc_client`, `list_client_ids_by_prefix`.
- `opi/core/authz/rules.py` - `database.console` and `database.console.write`.
